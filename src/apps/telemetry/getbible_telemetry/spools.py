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
from typing import Any, NamedTuple

# Only manager-owned producer names and rotation formats may enter a move.
# Older installations also have root runtimes, dashboard and broker logs.
_APP = r"(?:v[1-9][0-9]{0,2}|root|query|search|mcp|admin|dashboard|manager|journal|metrics)\.log"
_PRODUCER = rf"(?:access\.log|error\.log|{_APP})"
_STAMP = r"[0-9]{8}T[0-9]{6}Z"
LIVE = re.compile(rf"({_PRODUCER})-rustfs-({_STAMP})-([0-9a-f]{{32}})\.spool")
_LEGACY = re.compile(
    rf"{_PRODUCER}-(?:"
    r"[0-9]{8}-[0-9]{6}-[0-9]{1,20}\.spool"  # collector time.time_ns()
    r"|[0-9]{8}(?:-[0-9]{6})?(?:\.gz)?"  # logrotate dateext, delaycompress
    rf"|legacy-{_STAMP}-[0-9a-f]{{32}}\.spool)"  # atomic 4.x cutover
)


def producer_name(name: str) -> bool:
    """Recognize app log filenames, independently of directory ownership."""
    return re.fullmatch(_APP, name) is not None


def legacy_archive(name: str) -> bool:
    """Use the same allowlist for discovery, archival and historical unlink."""
    return _LEGACY.fullmatch(name) is not None


MAX_SPOOLS = 32
MAX_RECORD_BYTES = 2 * 1024 * 1024
_MAX_INPUT = 256 * 1024
_OPERATIONS = {"open", "set_owner", "lease", "restore_owner", "verify", "unlink"}
_REASONS = {"not_a_transport_spool", "source_changed", "source_changed_or_opening", "source_missing",
            "writer_open", "lease_unsupported", "permission_denied", "filesystem_error"}


class SpoolCheck(NamedTuple):
    reason: str
    operation: str | None = None
    errno: int | None = None


def _checked(item, answer):
    if (not isinstance(answer, dict) or answer.get("identity") != item["identity"]
            or answer.get("path") != item["path"]):
        raise ValueError("Unexpected spool helper identity")
    if answer.get("removed") is True or answer.get("closed") is True:
        expected = {"removed": item["remove"], "closed": not item["remove"]}
        if (answer.get("removed") is not expected["removed"] or answer.get("closed", False) is not expected["closed"]
                or any(key in answer for key in ("reason", "operation", "errno"))):
            raise ValueError("Unexpected spool helper action")
        return SpoolCheck("ok")
    reason = answer.get("reason")
    operation, code = answer.get("operation"), answer.get("errno")
    if (answer.get("removed") is not False or reason not in _REASONS
            or (operation is not None and operation not in _OPERATIONS)
            or (code is not None and (type(code) is not int or not 0 < code < 4096))):
        raise ValueError("Unexpected spool helper failure")
    if reason == "permission_denied":
        if operation is None or code not in {errno.EACCES, errno.EPERM}:
            raise ValueError("Incomplete permission error")
        reason += "_" + operation
    return SpoolCheck(reason, operation, code)


def inspect_spools(members, *, remove=False, historical=False) -> list[SpoolCheck]:
    """One isolated lease helper per bounded preflight or acknowledged cleanup."""
    if not members:
        return []
    if len(members) > MAX_SPOOLS:
        raise ValueError("Too many transport spools")
    items = [{"path": str(path), "identity": f"{info.st_dev}:{info.st_ino}",
              "size": info.st_size, "mtime_ns": info.st_mtime_ns, "remove": remove,
              "historical": historical, "ctime_ns": info.st_ctime_ns} for path, info in members]
    payload = json.dumps(items, separators=(",", ":"))
    if len(payload) > _MAX_INPUT:  # json.dumps defaults to ASCII escaping.
        raise ValueError("Oversize transport spool request")
    result = subprocess.run([sys.executable, "-IB", str(Path(__file__).absolute())],
                            input=payload, capture_output=True, text=True, timeout=5, check=True)
    try:
        answers = json.loads(result.stdout)
        if not isinstance(answers, list):
            raise ValueError("Unexpected spool helper output")
        return [_checked(item, answer) for item, answer in zip(items, answers, strict=True)]
    except (ValueError, TypeError):
        # Do not trust even a prefix of a malformed or reordered response.
        return [SpoolCheck("helper_failed")] * len(items)


def inspect_spool(path: Path, info: os.stat_result, *, remove: bool = False, historical: bool = False) -> str:
    """The importer uses the same checked protocol for individual files."""
    return inspect_spools([(path, info)], remove=remove, historical=historical)[0].reason


def reclaim(item: dict[str, Any]) -> dict[str, Any]:
    path = Path(item["path"])
    result = {"path": str(path), "identity": item["identity"], "removed": False}
    allowed = path.parent.name == "archive" and (
        LIVE.fullmatch(path.name) or (not item.get("remove") and legacy_archive(path.name)))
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
    payload = sys.stdin.buffer.read(_MAX_INPUT + 1)
    if len(payload) > _MAX_INPUT:
        raise ValueError("Oversize transport spool request")
    items = json.loads(payload)
    if not isinstance(items, list) or len(items) > MAX_SPOOLS:
        raise ValueError("Expected at most 32 committed transport spools")
    print(json.dumps([reclaim(item) for item in items]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
