"""Rotate active producers and deliver immutable, acknowledged RustFS objects.

Producers only append to their regular files. The shipper never truncates a file
or removes a legacy archive. Local queue names carry the stable upload identity.
"""

from __future__ import annotations

from collections import Counter
import ctypes
import fcntl
import hashlib
import heapq
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import time
import uuid

from .delivery import (checkpoint_checksum, destination, discard, load_staged, pending_parts,
                       stage_parts, sync_directory as _sync_dir)
from .redaction import event_line
from .parquet import EventBatch
from .rustfs import DeliveryError, RustFS
from .spools import LIVE, MAX_RECORD_BYTES, MAX_SPOOLS, inspect_spools, legacy_archive, producer_name


_MIB = 1024 * 1024
_LIMIT = MAX_RECORD_BYTES
_SOURCE = {"access.log": "edge", "error.log": "diagnostic"}


class BatchMismatch(ValueError):
    """The recorded batch can no longer be reproduced safely."""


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


def _swap(path: Path, archive: Path, info: os.stat_result, legacy: bool) -> Path:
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
    return dest


def _active(domain: Path, errors: set):
    for folder, names in ((domain, _SOURCE), (domain / "app", None)):
        if folder.is_symlink():
            errors.add("unsafe_producer")
            continue
        if not folder.is_dir():
            continue
        with os.scandir(folder) as entries:
            for entry in entries:
                if not (entry.name in names if names else producer_name(entry.name)):
                    continue
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    # A broken path on one domain must not stop other producers.
                    errors.add("unsafe_producer")
                    continue
                if info.st_size:
                    yield Path(entry.path), info


def _part(stream, endpoint: str, filename: str) -> EventBatch:
    """Bound expansion independently of the size of a queue file."""
    source = _SOURCE.get(filename, "runtime")
    batch = EventBatch()
    while not batch.full(_LIMIT):
        offset = stream.tell()
        raw = stream.readline(_LIMIT + 1)
        if not raw:
            break
        if len(raw) > _LIMIT:
            raise ValueError("Oversize record, preserving the spool")
        batch.append(event_line(endpoint, source, filename, offset, raw))
    return batch


def _retain(heap, item, limit):
    """Keep only the highest-ranked entries as the directory streams past."""
    if len(heap) < limit:
        heapq.heappush(heap, item)
    elif item > heap[0]:
        heapq.heapreplace(heap, item)


class _Queue:
    """Count every live segment, retaining only a bounded scheduling window."""

    def __init__(self, select, excluded, resumed, reserved=None):
        self.select = select
        self.excluded = excluded
        self.resumed = resumed
        self.reserved = reserved
        self.rotated = set()
        self.files = self.bytes = self.unknown = 0
        self.legacy_files = self.legacy_bytes = 0
        self._small = ([], [])
        self._large = ([], [])
        self._empty = []
        self._ages = []
        self._removed = set()

    def add(self, name, info):
        self.files += 1
        self.bytes += info.st_size
        # At most one live window and one previously acknowledged cleanup can
        # be removed per pass. Count blocked and held files even during backoff.
        stamp = info.st_mtime_ns
        _retain(self._ages, (-stamp, name), 2 * MAX_SPOOLS + 1 if self.select else 1)
        if not self.select or name in self.excluded:
            return
        if not info.st_size:
            # An interrupted exchange can leave an empty replacement file.
            item = (-stamp, name, info)
            if ((len(self._empty) < MAX_SPOOLS or item > self._empty[0])
                    and (not self.reserved or not self.reserved(name))):
                _retain(self._empty, item, MAX_SPOOLS)
            return
        small = info.st_size <= _LIMIT // 2 and name not in self.resumed
        oldest, newest = self._small if small else self._large
        first, last = (-stamp, -self.files, name, info), (stamp, self.files, name, info)
        limit = MAX_SPOOLS // 2
        # Only a contender for one of the two windows needs a reservation lookup.
        if len(oldest) == limit and first <= oldest[0] and last <= newest[0]:
            return
        if not self.reserved or not self.reserved(name):
            _retain(oldest, first, limit)
            _retain(newest, last, limit)

    def remove(self, path, info):
        self.files -= 1
        self.bytes -= info.st_size
        self._removed.add(str(path))

    def oldest(self):
        return min((-stamp / 1e9 for stamp, name in self._ages if name not in self._removed), default=None)

    @staticmethod
    def _alternate(heaps, old_first):
        first, second = heaps if old_first else reversed(heaps)
        # Small queues appear in both heaps. Keep each candidate only once.
        order = {}
        for pair in zip(sorted(first, reverse=True), sorted(second, reverse=True)):
            for _, _, name, info in pair:
                order[Path(name)] = info
        return list(order.items())

    def candidates(self, small_old_first, large_old_first):
        small = self._alternate(self._small, small_old_first)
        large = self._alternate(self._large, large_old_first)
        # Reserve space for each size class even when the other fills its window.
        small = small[:max(MAX_SPOOLS // 2, MAX_SPOOLS - len(large))]
        large = large[:MAX_SPOOLS - len(small)]
        remaining = MAX_SPOOLS - len(small) - len(large)
        empty = sorted(self._empty, reverse=True)[:remaining]
        return small, large, [(Path(name), info) for _, name, info in empty]


class Shipper:
    def __init__(self, client: RustFS | None, log_root: str | Path, state_dir: str | Path,
                 *, rotate_mib: int = 8, rotate_seconds: int = 120,
                 nginx_pid: str | Path = "/run/nginx.pid"):
        if rotate_mib <= 0 or rotate_seconds <= 0:
            raise ValueError("Rotation settings must be positive")
        self.client = client
        self.root, self.state = Path(log_root), Path(state_dir)
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._reservations = self.state / "reserved"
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
        self._large_first = False
        self._large_oldest_first = True
        self._cutover_path = self.state / "cutover.json"
        self._cutover = (json.loads(self._cutover_path.read_text(encoding="utf-8"))
                         if self._cutover_path.exists() else None)

    def _scan(self, errors, queue, inventory=None):
        active = []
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
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue  # A concurrent historical cleanup may have completed.
                    if LIVE.fullmatch(entry.name):
                        queue.add(entry.path, info)
                    elif legacy_archive(entry.name):
                        queue.legacy_files += 1
                        queue.legacy_bytes += info.st_size
                        if inventory is not None:
                            inventory[str(Path(entry.path).relative_to(self.root))] = _legacy_signature(info)
                    else:
                        queue.unknown += 1
        return active

    def _rotate(self, active, inventory, errors, queue):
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
        for index, (domain, path, info) in enumerate(active):
            identity = (info.st_dev, info.st_ino)
            first = self._seen.get(identity, min(now, info.st_mtime))
            legacy = pending.get(str(path)) == list(identity)
            if not legacy and not flush and info.st_size < self.threshold and now - first < self.interval:
                seen[identity] = first
                continue
            try:
                if path.parent == domain and not self._reopen.exists():
                    _snapshot(self._reopen, {"time": now}, durable=True)
                dest = _swap(path, domain / "archive", info, legacy)
                rotated += 1
            except (OSError, AttributeError):
                errors.add("rotation_failed")
                if legacy:
                    remaining[str(path)] = list(identity)
                continue
            # Exchange changes ctime. Inspect just the two affected inodes,
            # never enumerate the entire outage backlog a second time.
            active[index] = (domain, path, path.lstat())
            closed = dest.lstat()
            if legacy:
                queue.legacy_files += 1
                queue.legacy_bytes += closed.st_size
            else:
                queue.rotated.add(dest)
                queue.add(str(dest), closed)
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

    def _checked(self, members, *, remove=False, rotated=()):
        """Verify all replies before admitting a single file to delivery."""
        accepted = {}
        for (path, info), check in zip(members, inspect_spools(members, remove=remove), strict=True):
            if check.reason == "ok":
                self._blocked.pop(path, None)
                accepted[path] = info
                continue
            if check.reason in ("source_changed", "source_changed_or_opening") and path in rotated:
                # nginx may flush its final buffer on USR1 after the exchange.
                # Only a brand-new segment can take this path. Defer to a new
                # scan and lease check without accepting stale metadata.
                current = path.lstat()
                if os.path.samestat(info, current) and current.st_size > info.st_size:
                    continue
            if (check.reason == "writer_open" and LIVE.fullmatch(path.name)[1] in _SOURCE
                    and time.monotonic() - self._sent_at >= 5):
                self._reopen.touch()
            self._block(path, info, check.reason, check.operation, check.errno)
        return accepted

    def _cleanup(self, ready, queue, *, segmented=False):
        """Recheck leases after ACK. Retain failed members for another pass."""
        removed = self._checked(list(ready.items()), remove=True)
        for path, info in removed.items():
            self._uploaded += 1
            self._bytes += info.st_size
            self._resume.pop(path, None)
            queue.remove(path, info)
            if segmented:
                self._forget_parts(path)
        return removed

    def _marker(self, member):
        # The full relative name disambiguates identical spool names on
        # different domains and never becomes a path in the worker state.
        return self._reservations / hashlib.sha256(os.fsencode(member)).hexdigest()

    def _reserved(self, name):
        try:
            self._marker(os.sep.join(name.rsplit(os.sep, 3)[-3:])).lstat()
            return True
        except FileNotFoundError:
            return False

    def _park(self, receipt, suffix, saved=None):
        if not receipt.name.startswith("batch-p"):
            # Finish indexing all members before the active name disappears.
            # After a crash the original receipt replays this step idempotently.
            if saved is None:
                saved = json.loads(receipt.read_bytes())
            if not 0 < len(saved["files"]) <= MAX_SPOOLS:
                raise ValueError("Invalid reservation count")
            if not self._reservations.exists():
                self._reservations.mkdir(mode=0o700)
                _sync_dir(self.state)
            for member in saved["files"]:
                self._marker(member).touch(mode=0o600)
            _sync_dir(self._reservations)
        # Selecting the oldest name needs neither stat nor JSON per receipt.
        target = self.state / f"batch-p{time.time_ns():020d}-{uuid.uuid4().hex}.{suffix}"
        os.replace(receipt, target)
        _sync_dir(self.state)
        return target

    def _cleanup_batch(self, receipt, ready, queue):
        """A completed PUT must never occupy the active upload slot on a retry."""
        removed = {}
        try:
            removed = self._cleanup(ready, queue)
        finally:
            if receipt.name == "batch.json" and len(removed) == len(ready):
                receipt.unlink()
                _sync_dir(self.state)
            else:
                saved = json.loads(receipt.read_bytes())
                keep = {str(path.relative_to(self.root)) for path in ready if path not in removed}
                # Release markers only after durable unlink. If interrupted,
                # _saved_members also skips already absent acknowledged files.
                released = saved["files"].keys() - keep
                if released and receipt.name != "batch.json":
                    for name in released:
                        self._marker(name).unlink(missing_ok=True)
                    _sync_dir(self._reservations)
                if not keep:
                    receipt.unlink()
                    _sync_dir(self.state)
                else:
                    if released:
                        saved["files"] = {name: saved["files"][name] for name in keep}
                        saved["checksum"] = checkpoint_checksum(saved)
                        _snapshot(receipt, saved, durable=True)
                    self._park(receipt, "cleanup", saved)

    def _pending_batches(self, errors):
        """Inspect names only, reading at most one retry and cleanup receipt."""
        self._finish_staging()
        active = self.state / "batch.json"
        if active.exists():
            saved = json.loads(active.read_bytes())
            self._park(active, "cleanup" if saved["ack"] is True else "retry", saved)
        oldest = {}
        unindexed = []
        with os.scandir(self.state) as entries:
            for entry in entries:
                name = entry.name
                if not (name.startswith("batch-") and name.endswith((".held", ".cleanup", ".retry"))):
                    continue
                kind = name.rsplit(".", 1)[1]
                if kind == "held":
                    errors.add("batch_held")
                if not name.startswith("batch-p"):
                    if len(unindexed) == MAX_SPOOLS:
                        errors.add("indexing_receipts")
                    else:
                        unindexed.append((Path(entry.path), kind))
                elif kind != "held" and (kind not in oldest or name < oldest[kind]):
                    oldest[kind] = name
        # Never rename while iterating the directory. Older development
        # receipts get indexed in bounded pages before live regrouping.
        for receipt, kind in unindexed:
            moved = self._park(receipt, kind)
            if kind != "held":
                oldest.setdefault(kind, moved.name)
        parked = bool(oldest or "batch_held" in errors)
        if parked and not self._reservations.is_dir():
            raise ValueError("Missing reservations")
        selected = {}
        for kind, name in oldest.items():
            receipt = self.state / name
            saved = json.loads(receipt.read_bytes())
            if saved.get("checksum") != checkpoint_checksum(saved):
                errors.add("batch_held")
                self._park(receipt, "held")
                continue
            ack = saved["ack"]
            if type(ack) is not bool or (kind == "cleanup" and not ack):
                raise ValueError("Invalid delivery receipt")
            if ack:
                self._discard_payload(saved)
                if kind == "retry":
                    # Crash after persisting the ACK but before cleanup.
                    receipt = self._park(receipt, "cleanup")
                    if "cleanup" in oldest:
                        continue
            selected[ack] = (name, receipt, saved)
        return selected.get(False), selected.get(True), parked

    def _saved_members(self, saved):
        """Replay the exact persisted batch even when it left both scan windows."""
        if not 0 < len(saved["files"]) <= MAX_SPOOLS:
            raise BatchMismatch("Invalid batch size")
        members = []
        for name, signature in saved["files"].items():
            member = Path(name)
            if (member.is_absolute() or len(member.parts) != 3 or ".." in member.parts
                    or member.parent.name != "archive" or not LIVE.fullmatch(member.name)):
                raise BatchMismatch("Invalid batch member")
            path = self.root / member
            if path.parent.is_symlink() or path.parent.parent.is_symlink():
                raise BatchMismatch("Changed batch directory")
            try:
                info = path.lstat()
            except FileNotFoundError:
                if saved["ack"] and path.parent.is_dir():
                    continue  # Removed after durable acknowledgement, before restart.
                raise BatchMismatch("Missing batch member") from None
            if not stat.S_ISREG(info.st_mode) or list(_signature(info)) != signature:
                raise BatchMismatch("Changed batch member")
            members.append((path, info))
        return members

    def _payload_path(self, saved):
        name = Path(saved["key"]).name
        if not name.endswith(".parquet") or uuid.UUID(name[:-8]).hex + ".parquet" != name:
            raise BatchMismatch("Invalid staged object name")
        return self.state / "payloads" / name

    def _discard_payload(self, saved):
        if saved.get("payload") and saved["ack"] is True:
            discard(self._payload_path(saved))

    def _finish_staging(self):
        """Recover a crash between recording the membership and naming its payload."""
        preparing = self.state / "payloads" / "preparing"
        if not preparing.exists():
            return
        receipt = self.state / "batch.json"
        if not receipt.exists():
            # No PUT is allowed before the durable membership is recorded.
            discard(preparing)
            return
        saved = json.loads(receipt.read_bytes())
        # The normal retry path validates the body and isolates damage to
        # this batch. A bad payload must not prevent other domains rotating.
        target = self._payload_path(saved)
        if target.exists():
            raise BatchMismatch("Conflicting staged payloads")
        os.replace(preparing, target)
        _sync_dir(preparing.parent)

    def _send_partitions(self, part, body, checkpoint, progress, deadline):
        def save():
            _snapshot(checkpoint, progress, durable=True)

        for index, (key, data) in enumerate(pending_parts(part, body, save)):
            if not self.running or (index and time.monotonic() >= deadline):
                return False
            self.client.put_once(key, data)
            self._last_success = time.time()
        return True

    def _send_small(self, order, queue, deadline, segmented, *, retry=None):
        """Retry exact Parquet bytes even after replacing the worker or encoder."""
        if retry:
            receipt, saved = retry
            if saved.get("destination") != destination(self.client):
                raise BatchMismatch("Pending delivery destination changed or unknown")
            try:
                body = load_staged(self._payload_path(saved), saved["payload"])
            except (KeyError, ValueError) as exc:
                raise BatchMismatch("Cannot restore original PUT") from exc
            ready = dict(order)
        else:
            receipt = self.state / "batch.json"
            ready, payload, seen = {}, EventBatch(), set()
            for path, info in order:
                filename = LIVE.fullmatch(path.name).group(1)
                endpoint = path.parent.parent.name
                if time.monotonic() >= deadline or not self.running:
                    break
                if (endpoint, filename) in seen:
                    continue
                with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                    if _signature(os.fstat(stream.fileno())) != _signature(info):
                        raise ValueError("Replaced batch file")
                    data = _part(stream, endpoint, filename)
                    if _signature(os.fstat(stream.fileno())) != _signature(info):
                        raise ValueError("Changed batch bytes")
                    if stream.tell() != info.st_size:
                        segmented.append((path, info))
                        self._remember_offset(path, info, 0)
                        continue
                if not payload.include(data, _LIMIT):
                    break
                ready[path] = info
                seen.add((endpoint, filename))
            if not ready or not self.running:
                return
            key = f"{uuid.uuid4().hex}.parquet"
            preparing = self.state / "payloads" / "preparing"
            files = {str(p.relative_to(self.root)): list(_signature(i)) for p, i in ready.items()}
            saved, body = stage_parts(preparing, payload, self.client, key, files=files,
                                      ack=False, destination=destination(self.client))
            _snapshot(receipt, saved, durable=True)
            os.replace(preparing, self._payload_path(saved))
            _sync_dir(preparing.parent)
        if not self._send_partitions(saved, body, receipt, saved, deadline):
            return
        saved["ack"] = True
        saved["checksum"] = checkpoint_checksum(saved)
        _snapshot(receipt, saved, durable=True)
        self._deadline = self._failures = 0
        self._error = None
        self._discard_payload(saved)
        self._cleanup_batch(receipt, ready, queue)

    def _parts_path(self, path):
        identity = hashlib.sha256(os.fsencode(path.relative_to(self.root))).hexdigest()
        return self.state / "parts" / (identity + ".json")

    def _has_parts(self, path):
        return self._parts_path(path).is_file()

    def _forget_parts(self, path):
        progress = self._parts_path(path)
        discard(progress.with_suffix(".parquet"))
        discard(progress)

    def _remember_offset(self, path, info, offset):
        # Hint for scheduling expanded small files. The durable cursor is the
        # authority even if the in-memory hint has already been evicted.
        self._resume.pop(path, None)
        if len(self._resume) >= MAX_SPOOLS:
            self._resume.pop(next(iter(self._resume)))
        self._resume[path] = (_signature(info), offset)

    def _send(self, path, info, deadline):
        match = LIVE.fullmatch(path.name)
        if not match:
            raise ValueError("Unexpected archive")
        filename, _, base = match.groups()
        endpoint = path.parent.parent.name
        checkpoint = self._parts_path(path)
        staged = checkpoint.with_suffix(".parquet")
        expected = {"file": list(_signature(info)), "destination": destination(self.client)}
        progress = dict(expected, next=0)
        if checkpoint.exists():
            progress = json.loads(checkpoint.read_bytes())
            if not isinstance(progress, dict) or any(progress.get(k) != v for k, v in expected.items()):
                return "part_changed"
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            if _signature(os.fstat(stream.fileno())) != _signature(info):
                return "source_changed"
            if type(progress.get("next")) is not int or not 0 <= progress["next"] <= info.st_size:
                return "part_changed"
            if "pending" in progress and progress["next"] == info.st_size:
                return "part_changed"
            while progress["next"] < info.st_size:
                if not self.running:
                    return "pending"
                start = progress["next"]
                if "pending" in progress:
                    part = progress["pending"]
                    end = part.get("end") if isinstance(part, dict) else None
                    if (type(end) is not int or not start < end <= info.st_size
                            or part.get("key") != f"{base}-{start:020d}-{end:020d}.parquet"):
                        return "part_changed"
                    body = load_staged(staged, part.get("payload"))
                else:
                    stream.seek(start)
                    data = _part(stream, endpoint, filename)
                    end = stream.tell()
                    if end <= start or _signature(os.fstat(stream.fileno())) != _signature(info):
                        return "source_changed"
                    key = f"{base}-{start:020d}-{end:020d}.parquet"
                    part, body = stage_parts(staged, data, self.client, key, end=end)
                    progress["pending"] = part
                    _snapshot(checkpoint, progress, durable=True)
                if not self._send_partitions(part, body, checkpoint, progress, deadline):
                    return "pending"
                progress["next"] = part["end"]
                del progress["pending"]
                _snapshot(checkpoint, progress, durable=True)
                discard(staged)
                self._remember_offset(path, info, part["end"])
                if time.monotonic() >= deadline and part["end"] < info.st_size:
                    return "pending"
        return "ok"

    def _backoff(self, exc):
        self._failures += 1
        self._error = str(exc)
        self._deadline = time.monotonic() + min(60, 2 ** min(self._failures, 6))

    def _block(self, path, info, reason, operation=None, code=None):
        retry = time.monotonic() + (2 if reason == "writer_open" else 30)
        self._blocked[path] = (retry, reason, info.st_mtime, operation, code)

    def _failures_by_operation(self):
        # Never publish filenames, endpoint names, object keys or exception text.
        counts = Counter()
        for path, (_, _, _, operation, code) in self._blocked.items():
            if operation is not None:
                filename = LIVE.fullmatch(path.name)[1]
                producer = ("management" if path.parent.parent.name == "management"
                            else _SOURCE.get(filename, "runtime"))
                counts[producer, operation, code] += 1
        return [dict(producer=producer, operation=operation, errno=code, count=count)
                for (producer, operation, code), count in counts.items()]

    def _deliver_parts(self, order, queue, deadline):
        ready = {}
        for path, info in order:
            now = time.monotonic()
            if not self.running or now < self._deadline or now >= deadline:
                break
            try:
                reason = self._send(path, info, deadline)
            except DeliveryError as exc:
                self._backoff(exc)
                break
            except (ImportError, OSError, ValueError, OverflowError, RecursionError, subprocess.SubprocessError):
                reason = "spool_delivery_failed"
            if reason == "ok":
                ready[path] = info
            elif reason != "pending":
                self._block(path, info, reason)
                continue
            self._blocked.pop(path, None)
            self._deadline = self._failures = 0
            self._error = None
        if ready:
            self._cleanup(ready, queue, segmented=True)

    def _retry_batch(self, retry, queue, errors):
        """Return False when a local block leaves the upload slot available."""
        _, receipt, saved = retry
        try:
            members = self._saved_members(saved)
            if (not any(path in self._blocked for path, _ in members)
                    and len(self._checked(members)) == len(members)):
                self._send_small(members, queue, time.monotonic() + 2, None, retry=(receipt, saved))
                return True
        except DeliveryError as exc:
            self._backoff(exc)
            return True  # Destination failure applies to every batch.
        except BatchMismatch:
            errors.add("batch_held")
            self._park(receipt, "held")
            return False
        except (OSError, subprocess.SubprocessError):
            errors.add("spool_check_failed")
        except (ImportError, ValueError, OverflowError, RecursionError):
            errors.add("batch_delivery_failed")
        if receipt.exists():
            self._park(receipt, "retry")  # Give the next retry a turn.
        return False

    def _deliver(self, queue, errors, retry):
        if retry and self._retry_batch(retry, queue, errors):
            return
        if not self.running:
            return
        small, large, empty = queue.candidates(self._oldest_first, self._large_oldest_first)
        # An expanded small spool may already have acknowledged segments
        # after a restart. Consult disk only for the bounded candidate list.
        resumed = [item for item in small if self._has_parts(item[0])]
        if resumed:
            small = [item for item in small if item not in resumed]
            large.extend(resumed)
        verified = self._checked(small + large + empty, rotated=queue.rotated)
        # Lease checks have a separate helper timeout. A slow successful
        # preflight must leave time for at least one eligible delivery.
        if not self.running or time.monotonic() < self._deadline:
            return
        deadline = time.monotonic() + 2
        small = [item for item in small if item[0] in verified]
        large = [item for item in large if item[0] in verified]
        empty = [item for item in empty if item[0] in verified]
        # A slow but successful PUT may exhaust the entire work interval.
        # Alternate size classes separately from age. Otherwise a slow
        # small PUT always consumes the newest large file's turn.
        if large:
            take_large = self._large_first or not small
            self._large_first = not take_large
            if take_large:
                self._large_oldest_first = not self._large_oldest_first
                self._deliver_parts(large[:1], queue, deadline)
                large = large[1:]
        if not self.running or time.monotonic() < self._deadline:
            return
        segmented = []
        if small and time.monotonic() < deadline:
            self._oldest_first = not self._oldest_first
            try:
                self._send_small(small, queue, deadline, segmented)
            except DeliveryError as exc:
                self._backoff(exc)
                return
            except (OSError, subprocess.SubprocessError):
                errors.add("spool_check_failed")
            except (ImportError, ValueError, OverflowError, RecursionError):
                errors.add("batch_delivery_failed")
        self._deliver_parts(segmented + large + empty, queue, deadline)

    def tick(self) -> dict:
        """Run one bounded work pass. The caller owns the process lock."""
        errors = set()
        started = time.monotonic()
        self._blocked = {p: block for p, block in self._blocked.items()
                         if block[0] > started and p.exists()}
        self._resume = {p: cursor for p, cursor in self._resume.items() if p.exists()}
        excluded = {str(p) for p in self._blocked}
        select = self.client is not None and self.running and started >= self._deadline
        try:
            retry, cleanup, parked = self._pending_batches(errors) if select else (None, None, False)
            queue = _Queue(select and "indexing_receipts" not in errors, excluded,
                           {str(p) for p in self._resume}, self._reserved if parked else None)
            inventory = {} if self._cutover is None else None
            active = self._scan(errors, queue, inventory)
            rotated = self._rotate(active, inventory, errors, queue)
        except (OSError, ValueError, KeyError, TypeError):
            errors.add("spool_scan_failed")
            active, rotated = [], 0
            queue = _Queue(False, set(), set())
            queue.legacy_files = queue.legacy_bytes = None
        self._signal_nginx(errors)
        if self.client is None:
            errors.add("unconfigured")
        elif select and self.running and "spool_scan_failed" not in errors:
            try:
                self._deliver(queue, errors, retry)
            except (OSError, ValueError, subprocess.SubprocessError):
                errors.add("spool_check_failed")
            if cleanup and self.running:
                _, receipt, saved = cleanup
                try:
                    self._cleanup_batch(receipt, dict(self._saved_members(saved)), queue)
                except BatchMismatch:
                    errors.add("batch_held")
                    self._park(receipt, "held")
                except (OSError, ValueError, subprocess.SubprocessError):
                    errors.add("spool_check_failed")
        if self._error:
            errors.add(self._error)
        now = time.time()
        errors.update(reason for _, reason, modified, _, _ in self._blocked.values()
                      if reason != "writer_open" or now - modified > 60)
        if self._reopen.exists():
            errors.add("nginx_reopen_pending")
        oldest = queue.oldest()
        status = {"heartbeat": now, "healthy": not errors, "errors": sorted(errors),
                  "active_bytes": sum(info.st_size for _, _, info in active),
                  "pending_files": queue.files, "pending_bytes": queue.bytes,
                  "oldest_pending": oldest,
                  "oldest_pending_age_seconds": max(0, now - oldest) if oldest is not None else None,
                  "legacy_files": queue.legacy_files, "legacy_bytes": queue.legacy_bytes,
                  "unknown_files": queue.unknown, "rotated": rotated,
                  "spool_failures": self._failures_by_operation(),
                  "uploaded_files": self._uploaded, "uploaded_bytes": self._bytes, "last_success": self._last_success}
        if self.on_status:
            self.on_status(status)
        _snapshot(self.state / "status.json", status)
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
