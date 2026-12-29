"""Check or reclaim closed transport spools without inspecting other processes.

A Linux read lease fails while *any* writable descriptor exists. This is a
kernel-enforced check, unlike a /proc walk which a rootful Docker container may
not be permitted to perform. Unsupported filesystems fail closed. This helper
runs in a separate, single-threaded process so adopting a file owner's effective
UID for the lease cannot change the shipper's credentials.
"""
from __future__ import annotations

import fcntl
import errno
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
from typing import Any

LIVE = re.compile(r"(.+\.log)-rustfs-(\d{8}T\d{6}Z)-([0-9a-f]{32})\.spool")


def legacy_archive(name: str) -> bool:
    """3.x identifies rotated files by .log-. Never adopt other files in archive/."""
    return ".log-" in name and ".log-rustfs-" not in name and not LIVE.fullmatch(name)


def inspect_spool(path: Path, info: os.stat_result, *, remove: bool = False, historical: bool = False) -> str:
    """Probe the lease before upload and require it again after PUT acknowledgement."""
    item = {"path": str(path), "identity": f"{info.st_dev}:{info.st_ino}",
            "size": info.st_size, "mtime_ns": info.st_mtime_ns, "remove": remove,
            "historical": historical, "ctime_ns": info.st_ctime_ns}
    result = subprocess.run([sys.executable, "-IB", str(Path(__file__).absolute())],
                            input=json.dumps([item]), capture_output=True, text=True, timeout=5, check=True)
    answer, = json.loads(result.stdout)
    if answer.get("identity") != item["identity"] or answer.get("path") != item["path"]:
        return "helper_failed"
    if answer.get("removed" if remove else "closed"):
        return "ok"
    reason = answer.get("reason", "helper_failed")
    if reason == "permission_denied":
        return f"{reason}_{answer['operation']}"
    return reason


def reclaim(item: dict[str, Any]) -> dict[str, Any]:
    path = Path(item["path"])
    result = {"path": str(path), "identity": item["identity"], "removed": False}
    allowed = path.parent.name == "archive" and (not item.get("remove") or LIVE.fullmatch(path.name))
    if item.get("historical"):
        allowed = ((path.parent.name == "archive" and legacy_archive(path.name)) or
                   (path.parent.name == "telemetry" and path.name in
                    ("traffic.sqlite3", "traffic.sqlite3-wal", "traffic.sqlite3-shm")))
    if not allowed:
        return {**result, "reason": "not_a_transport_spool"}
    fd = archive = None
    original_uid = os.geteuid()
    broken = False
    operation = "open"

    def on_break(_signum: int, _frame: object) -> None:
        nonlocal broken
        broken = True

    previous_handler = signal.signal(signal.SIGIO, on_break)
    try:
        # Pin the directory as well as the inode. Replacing an archive with a
        # symlink must never redirect validation or removal into another tree.
        archive = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=archive)
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                or f"{before.st_dev}:{before.st_ino}" != item["identity"]
                or before.st_ctime_ns != item.get("ctime_ns", before.st_ctime_ns)
                or before.st_size != item["size"] or before.st_mtime_ns != item["mtime_ns"]):
            return {**result, "reason": "source_changed"}
        # Acquiring a lease requires ownership or CAP_LEASE. Use the existing
        # root privilege to adopt only this file's owner; no container capability
        # such as SYS_PTRACE or LEASE needs to be granted. Restore it immediately.
        try:
            operation = "set_owner"
            if original_uid != before.st_uid:
                os.seteuid(before.st_uid)
            operation = "lease"
            fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
        finally:
            previous_operation = operation
            if os.geteuid() != original_uid:
                operation = "restore_owner"
                os.seteuid(original_uid)
            operation = previous_operation
        operation = "verify"
        current = os.stat(path.name, dir_fd=archive, follow_symlinks=False)
        if (broken or current.st_nlink != 1 or current.st_ctime_ns != before.st_ctime_ns
                or fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_RDLCK
                or (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns)
                != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)):
            return {**result, "reason": "source_changed_or_opening"}
        if not item.get("remove"):
            return {**result, "closed": True}
        # Producers open their active .log path, never a closed archive name.
        # Keep the lease until after unlink so no existing writer is overlooked.
        operation = "unlink"
        os.unlink(path.name, dir_fd=archive)
        os.fsync(archive)
        return {**result, "removed": True}
    except FileNotFoundError:
        return {**result, "reason": "source_missing"}
    except (OSError, AttributeError) as exc:
        code = getattr(exc, "errno", None)
        if operation == "lease" and code in {errno.EAGAIN, errno.EWOULDBLOCK}:
            reason = "writer_open"
        elif operation == "lease" and (isinstance(exc, AttributeError)
                or code in {errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP}):
            reason = "lease_unsupported"
        elif code in {errno.EPERM, errno.EACCES}:
            reason = "permission_denied"
        else:
            reason = "filesystem_error"
        return {**result, "reason": reason, "errno": code, "operation": operation,
                "error": str(exc)[:512]}
    finally:
        if os.geteuid() != original_uid:
            os.seteuid(original_uid)
        if fd is not None:
            os.close(fd)
        if archive is not None:
            os.close(archive)
        signal.signal(signal.SIGIO, previous_handler)


def main() -> int:
    # Input comes only from the shipper's bounded lease checks.
    items = json.loads(sys.stdin.buffer.read(256 * 1024))
    if not isinstance(items, list) or len(items) > 32:
        raise ValueError("Expected at most 32 committed transport spools")
    print(json.dumps([reclaim(item) for item in items]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
