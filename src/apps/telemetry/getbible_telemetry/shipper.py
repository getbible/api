"""Rotate active producers and deliver immutable, acknowledged RustFS objects.

Producers only append to their regular files. The shipper never truncates a file
or removes a legacy archive. Local queue names carry the stable upload identity.
"""

from __future__ import annotations

import ctypes
import fcntl
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import time
import uuid

from .redaction import event_line
from .parquet import encode
from .rustfs import DeliveryError, RustFS
from .spools import LIVE, inspect_spool, legacy_archive


_MIB = 1024 * 1024
_LIMIT = 2 * _MIB
_SOURCE = {"access.log": "edge", "error.log": "diagnostic"}


class BatchMismatch(ValueError):
    """The recorded batch can no longer be reproduced safely."""


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _snapshot(path: Path, data: dict, *, durable: bool = False) -> None:
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as stream:
        json.dump(data, stream, separators=(",", ":"))
        stream.flush()
        if durable:
            os.fsync(stream.fileno())
    os.replace(tmp, path)
    if durable:
        _sync_dir(path.parent)


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _legacy_signature(info):
    """Match the importer's on-disk size, mtime and filesystem identity."""
    return [info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino]


def _swap(path: Path, archive: Path, info: os.stat_result, legacy: bool) -> None:
    """Linux atomic exchange, with no absent-path window for runtime appenders."""
    archive.mkdir(mode=0o750, exist_ok=True)
    if archive.is_symlink() or not archive.is_dir() or archive.stat().st_mode & 0o022:
        raise PermissionError("Unsafe archive directory")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    label = "legacy" if legacy else "rustfs"
    dest = archive / f"{path.name}-{label}-{stamp}-{uuid.uuid4().hex}.spool"
    exchange = ctypes.CDLL(None, use_errno=True).renameat2
    # The empty replacement is safe to leave for recovery if the process dies
    # before exchange. Once exchanged the old file must never be unlinked here.
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchown(fd, info.st_uid, info.st_gid)
        os.fchmod(fd, info.st_mode & 0o777)
        if not os.path.samestat(info, path.lstat()):
            raise OSError("Active producer replaced")
        if exchange(-100, os.fsencode(path), -100, os.fsencode(dest), 2):  # AT_FDCWD, RENAME_EXCHANGE
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
    finally:
        os.close(fd)
    _sync_dir(archive)
    _sync_dir(path.parent)


def _active(domain: Path, errors: set):
    for folder, names in ((domain, _SOURCE), (domain / "app", None)):
        if folder.is_symlink():
            errors.add("unsafe_producer")
            continue
        if not folder.is_dir():
            continue
        with os.scandir(folder) as entries:
            for entry in entries:
                if not (entry.name in names if names else entry.name.endswith(".log")):
                    continue
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    # A broken path on one domain must not stop other producers.
                    errors.add("unsafe_producer")
                    continue
                if info.st_size:
                    yield Path(entry.path), info


def _part(stream, endpoint: str, filename: str) -> bytes:
    """Bound expansion independently of the size of a queue file."""
    source = _SOURCE.get(filename, "runtime")
    batch = bytearray()
    while len(batch) < _LIMIT:
        offset = stream.tell()
        raw = stream.readline(_LIMIT + 1)
        if not raw:
            break
        if len(raw) > _LIMIT:
            raise ValueError("Oversize record, preserving the spool")
        batch.extend(event_line(endpoint, source, filename, offset, raw))
    return bytes(batch)


class Shipper:
    def __init__(self, client: RustFS | None, log_root: str | Path, state_dir: str | Path,
                 *, rotate_mib: int = 8, rotate_seconds: int = 15,
                 nginx_pid: str | Path = "/run/nginx.pid"):
        if rotate_mib <= 0 or rotate_seconds <= 0:
            raise ValueError("Rotation settings must be positive")
        self.client = client
        self.root, self.state = Path(log_root), Path(state_dir)
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.nginx_pid = Path(nginx_pid)
        self.threshold = rotate_mib * _MIB
        self.interval = rotate_seconds
        self.running = True
        self.on_status = None
        self._seen = {}
        self._resume = {}
        self._blocked = {}
        self._failures = self._uploaded = self._bytes = self._deadline = self._reopen_after = 0
        self._last_success = self._error = None
        self._reopen = self.state / "reopen.requested"
        self._sent_at = float("-inf")
        self._oldest_first = False
        self._cutover_path = self.state / "cutover.json"
        self._cutover = (json.loads(self._cutover_path.read_text(encoding="utf-8"))
                         if self._cutover_path.exists() else None)

    def _scan(self, errors, inventory=None):
        active, queue = [], []
        legacy_count = legacy_bytes = 0
        for domain in self.root.iterdir():
            if domain.is_symlink() or not domain.is_dir():
                continue
            active.extend((domain, path, info) for path, info in _active(domain, errors))
            folder = domain / "archive"
            if folder.is_symlink():
                errors.add("unsafe_archive")
                continue
            if not folder.is_dir():
                continue
            with os.scandir(folder) as entries:
                for entry in entries:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    info = entry.stat(follow_symlinks=False)
                    if LIVE.fullmatch(entry.name):
                        queue.append((Path(entry.path), info))
                    elif legacy_archive(entry.name):
                        legacy_count += 1
                        legacy_bytes += info.st_size
                        if inventory is not None:
                            inventory[str(Path(entry.path).relative_to(self.root))] = _legacy_signature(info)
        return active, queue, legacy_count, legacy_bytes

    def _rotate(self, active, inventory, errors):
        if self._cutover is None:
            # Persist original identities *before* touching any active path.
            # A crash midway can only resume those identities, never newly
            # written traffic in a replacement file with the same name.
            db = self.state.parent / "telemetry/traffic.sqlite3"
            for key, path in (("database", db), ("wal", Path(str(db) + "-wal"))):
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                if key == "database" or info.st_size:
                    inventory[key] = _legacy_signature(info)
            old = bool(inventory)
            pending = {str(path): [info.st_dev, info.st_ino] for _, path, info in active} if old else {}
            # The active files change names during exchange, but their original
            # inodes must still reach the import, including any final writes.
            originals = [_legacy_signature(info) for _, _, info in active] if old else []
            marker = {"time": time.time(), "legacy": old, "files": len(pending), "pending": pending,
                      "inventory": inventory, "originals": originals}
            _snapshot(self._cutover_path, marker, durable=True)
            self._cutover = marker
        pending = self._cutover["pending"]
        remaining, seen = {}, {}
        now = time.time()
        rotated = 0
        # Close small producers together when one reaches the time threshold.
        # One batch amortizes the Parquet footer across quiet domains.
        flush = not pending and any(now - self._seen.get((i.st_dev, i.st_ino), min(now, i.st_mtime))
                                    >= self.interval for _, _, i in active)
        for domain, path, info in active:
            identity = (info.st_dev, info.st_ino)
            first = self._seen.get(identity, min(now, info.st_mtime))
            legacy = pending.get(str(path)) == list(identity)
            if not legacy and not flush and info.st_size < self.threshold and now - first < self.interval:
                seen[identity] = first
                continue
            try:
                if path.parent == domain and not self._reopen.exists():
                    _snapshot(self._reopen, {"time": now}, durable=True)
                _swap(path, domain / "archive", info, legacy)
                rotated += 1
            except (OSError, AttributeError):
                errors.add("rotation_failed")
                if legacy:
                    remaining[str(path)] = list(identity)
        if remaining != pending:
            marker = dict(self._cutover, pending=remaining)
            _snapshot(self._cutover_path, marker, durable=True)
            self._cutover = marker
        self._seen = seen
        return rotated

    def _signal_nginx(self, errors):
        if not self._reopen.exists() or self._reopen_after > time.monotonic():
            return
        try:
            pid = int(self.nginx_pid.read_text(encoding="ascii").strip())
            if pid <= 1 or Path(f"/proc/{pid}/comm").read_text().strip() != "nginx":
                raise ValueError("Unexpected nginx process")
            os.kill(pid, signal.SIGUSR1)
            self._sent_at = time.monotonic()
            self._reopen.unlink()
        except (OSError, ValueError):
            errors.add("nginx_reopen_failed")
            self._reopen_after = time.monotonic() + 5

    def _closed(self, path, info):
        reason = inspect_spool(path, info)
        if (reason == "writer_open" and LIVE.fullmatch(path.name)[1] in _SOURCE
                and time.monotonic() - self._sent_at >= 5):
            self._reopen.touch()
        return reason

    def _send_small(self, order, outstanding, deadline, segmented):
        """One durable batch at a time. A lost reply must retry exactly its original membership."""
        receipt = self.state / "batch.json"
        saved = json.loads(receipt.read_bytes()) if receipt.exists() else None
        ready, payload, seen = {}, bytearray(), set()
        if saved:
            paths = [self.root / name for name in saved["files"]]
        else:
            paths = [path for path, info in order if 0 < info.st_size <= _LIMIT // 2]
        for path in paths:
            info = outstanding.get(path)
            if saved and not info:
                if saved["ack"] and path.parent.is_dir() and not path.is_symlink() and not path.exists():
                    continue
                raise BatchMismatch("Missing batch member")
            if saved and list(_signature(info)) != saved["files"][str(path.relative_to(self.root))]:
                raise BatchMismatch("Changed batch member")
            if saved and saved["ack"]:
                ready[path] = info
                continue
            filename, stamp, _ = LIVE.fullmatch(path.name).groups()
            endpoint = path.parent.parent.name
            if not saved and (endpoint, filename) in seen:
                continue
            if not saved and time.monotonic() >= deadline:
                break
            reason = self._closed(path, info)
            if reason != "ok":
                if saved:
                    raise BatchMismatch("Batch source no longer closed")
                self._blocked[path] = (time.monotonic() + (2 if reason == "writer_open" else 30), reason)
                continue
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                if _signature(os.fstat(stream.fileno())) != _signature(info):
                    raise ValueError("Replaced batch file")
                data = _part(stream, endpoint, filename)
                if stream.tell() != info.st_size or _signature(os.fstat(stream.fileno())) != _signature(info):
                    if saved:
                        raise BatchMismatch("Changed batch bytes")
                    if stream.tell() < info.st_size and _signature(os.fstat(stream.fileno())) == _signature(info):
                        segmented.add(path)
                    continue  # Expanded beyond a single part. Use the segmented path.
            if not saved and ready and len(payload) + len(data) > _LIMIT:
                break
            if not ready:
                day = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}"
                key = f"live/date={day}/hour={stamp[9:11]}/{uuid.uuid4().hex}.parquet"
            ready[path] = info
            seen.add((endpoint, filename))
            payload.extend(data)
        if not saved:
            if not ready:
                return
            saved = {"key": key, "files": {str(p.relative_to(self.root)): list(_signature(i))
                                           for p, i in ready.items()}, "ack": False}
            _snapshot(receipt, saved, durable=True)
        if not saved["ack"]:
            key = saved["key"]
            self.client.put_once(key, encode(bytes(payload), self.client.prefix.rsplit("/", 1)[-1], key))
            self._last_success = time.time()
            saved["ack"] = True
            _snapshot(receipt, saved, durable=True)
        for path, info in ready.items():
            if inspect_spool(path, info, remove=True) != "ok":
                raise ValueError("Changed batch source after acknowledgement")
            self._uploaded += 1
            self._bytes += info.st_size
            self._blocked.pop(path, None)
            outstanding.pop(path)
        receipt.unlink()
        _sync_dir(self.state)
        self._deadline = self._failures = 0
        self._error = None

    def _send(self, path, info, deadline):
        match = LIVE.fullmatch(path.name)
        if not match:
            raise ValueError("Unexpected archive")
        filename, stamp, spool = match.groups()
        endpoint = path.parent.parent.name
        reason = self._closed(path, info)
        if reason != "ok":
            return reason
        identity, offset = self._resume.get(path, (None, 0))
        if identity != _signature(info):
            offset = 0
        source = _SOURCE.get(filename, "runtime")
        day = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}"
        base = f"live/date={day}/hour={stamp[9:11]}/endpoint={endpoint}/source={source}/{spool}"
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            if _signature(os.fstat(stream.fileno())) != _signature(info):
                return "source_changed"
            stream.seek(offset)
            while stream.tell() < info.st_size:
                if not self.running:
                    return "pending"
                start = stream.tell()
                data = _part(stream, endpoint, filename)
                if stream.tell() <= start or _signature(os.fstat(stream.fileno())) != _signature(info):
                    return "source_changed"
                key = f"{base}-{start:020d}-{stream.tell():020d}.parquet"
                self.client.put_once(key, encode(data, self.client.prefix.rsplit("/", 1)[-1], key))
                self._resume[path] = (_signature(info), stream.tell())
                self._last_success = time.time()
                if time.monotonic() >= deadline and stream.tell() < info.st_size:
                    return "pending"
        return inspect_spool(path, info, remove=True)

    def _backoff(self, exc):
        self._failures += 1
        self._error = str(exc)
        self._deadline = time.monotonic() + min(60, 2 ** min(self._failures, 6))

    def tick(self) -> dict:
        """Run one bounded work pass. The caller owns the process lock."""
        errors = set()
        try:
            inventory = {} if self._cutover is None else None
            active, queue, legacy, legacy_bytes = self._scan(errors, inventory)
            rotated = self._rotate(active, inventory, errors)
            if rotated:
                active, queue, legacy, legacy_bytes = self._scan(errors)
        except OSError:
            errors.add("spool_scan_failed")
            active, queue, legacy, legacy_bytes, rotated = [], [], None, None, 0
        self._signal_nginx(errors)
        if self.client is None:
            errors.add("unconfigured")
        outstanding = dict(queue)
        # Never retry an altered source under a new key. Hold only its batch
        # for investigation so independent domains can keep draining.
        held = set()
        for manifest in self.state.glob("batch-*.held"):
            errors.add("batch_held")
            held.update(self.root / name for name in json.loads(manifest.read_bytes())["files"])
        # Alternate recent and old files so an outage backlog cannot block fresh requests.
        # Skip cooling-down files before limiting the work, even if both ends are blocked.
        started = time.monotonic()
        queue = sorted((entry for entry in queue if entry[0] not in held
                        and self._blocked.get(entry[0], (0,))[0] <= started),
                       key=lambda entry: entry[1].st_mtime_ns)
        deadline = started + 2
        order = [queue[step // 2 if step % 2 else -1 - step // 2] for step in range(min(32, len(queue)))]
        if self._oldest_first and len(order) >= 2:
            order[0], order[1] = order[1], order[0]
        if order:
            self._oldest_first = not self._oldest_first
        segmented = set()
        if self.client and self.running and started >= self._deadline and "spool_scan_failed" not in errors:
            try:
                self._send_small(order, outstanding, deadline, segmented)
            except DeliveryError as exc:
                self._backoff(exc)
            except BatchMismatch:
                errors.add("batch_held")
                os.replace(self.state / "batch.json", self.state / f"batch-{uuid.uuid4().hex}.held")
                _sync_dir(self.state)
                order = []
            except (ImportError, OSError, ValueError, OverflowError, RecursionError, subprocess.SubprocessError):
                errors.add("source_changed" if (self.state / "batch.json").exists() else "batch_delivery_failed")
        for path, info in order:
            if path not in outstanding or (0 < info.st_size <= _LIMIT // 2 and path not in segmented):
                continue
            now = time.monotonic()
            if self.client is None or not self.running or now < self._deadline or now > deadline:
                break
            try:
                reason = self._send(path, info, deadline)
            except DeliveryError as exc:
                self._backoff(exc)
                break
            except (ImportError, OSError, ValueError, OverflowError, RecursionError, subprocess.SubprocessError):
                reason = "spool_delivery_failed"
            if reason == "ok":
                self._uploaded += 1
                self._bytes += info.st_size
                outstanding.pop(path)
            elif reason != "pending":
                self._blocked[path] = (now + (2 if reason == "writer_open" else 30), reason)
                continue
            self._blocked.pop(path, None)
            self._deadline = self._failures = 0
            self._error = None
        if self._error:
            errors.add(self._error)
        self._resume = {key: value for key, value in self._resume.items() if key in outstanding}
        self._blocked = {key: value for key, value in self._blocked.items() if key in outstanding}
        errors.update(reason for path, (_, reason) in self._blocked.items()
                      if reason != "writer_open" or time.time() - outstanding[path].st_mtime > 60)
        if self._reopen.exists():
            errors.add("nginx_reopen_pending")
        status = {"heartbeat": time.time(), "healthy": not errors, "errors": sorted(errors),
                  "active_bytes": sum(info.st_size for _, _, info in active),
                  "pending_files": len(outstanding), "pending_bytes": sum(s.st_size for s in outstanding.values()),
                  "oldest_pending": min((s.st_mtime for s in outstanding.values()), default=None),
                  "legacy_files": legacy, "legacy_bytes": legacy_bytes, "rotated": rotated,
                  "uploaded_files": self._uploaded, "uploaded_bytes": self._bytes, "last_success": self._last_success}
        _snapshot(self.state / "status.json", status)
        if self.on_status:
            self.on_status(status)
        return status

    def run(self, *, once=False) -> int:
        with (self.state / "shipper.lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if once:
                return int(not self.tick()["healthy"])

            def stop(_number, _frame):
                self.running = False

            signal.signal(signal.SIGTERM, stop)
            signal.signal(signal.SIGINT, stop)
            previous = None
            while self.running:
                status = self.tick()
                if status["errors"] != previous:
                    print(json.dumps(status), flush=True)
                    previous = status["errors"]
                if self.running:
                    time.sleep(1)
        return 0
