"""Move sealed 3.x history after the full export is acknowledged. No database dependency in the live shipper."""
from __future__ import annotations

from contextlib import ExitStack, closing
import fcntl
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import stat
import threading
import time

from . import legacy_wal
from .delivery import discard, load_staged, pending_parts, stage, stage_parts
from .redaction import event_line, redact
from .parquet import EventBatch
from .shipper import _legacy_signature, _snapshot
from .spools import LIVE, inspect_spool, legacy_archive

MIB = 1024 ** 2
TABLES = {'requests': 'legacy_request', 'events': 'legacy_event',
          'metrics': 'legacy_metric', 'retention': 'legacy_retention'}


class _Stopped(Exception):
    """The operator requested a stop between durable checkpoints."""


def _hash(value):
    return hashlib.sha256(json.dumps(value, separators=(',', ':'), sort_keys=True).encode()).hexdigest()


def _signature(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Expected a regular input")
    return [*_legacy_signature(info), info.st_ctime_ns]


def _history_line(table, row):
    record = dict(row)
    for name in ('edge_json', 'runtime_json', 'payload', 'book_names'):
        if isinstance(record.get(name), str):
            try:
                record[name] = json.loads(record[name])
            except ValueError:
                pass  # Retain non-JSON diagnostics as redacted text.
    obj = {'schema': 1, 'endpoint': record.get('endpoint', 'system'),
           'source': TABLES[table], 'file': 'traffic.sqlite3',
           'offset': record['id'], 'record': redact(record)}
    return (json.dumps(obj, allow_nan=False, ensure_ascii=False, separators=(',', ':')) + '\n').encode()


def _retention_archive(db):
    # 3.x folds retention entries older than the last 1,000 into this
    # aggregate. "events" counts retention reports, "diagnostics" lost logs.
    row = db.execute("SELECT value FROM metadata WHERE key='retention_archive'").fetchone()
    if row is None:
        return None
    value = json.loads(row[0])
    counts = ("events", "requests", "diagnostics", "metrics")
    bounds = ("first_stamp", "last_stamp")
    if (not isinstance(value, dict)
            or any(type(value.get(k)) is not int or value[k] < 0 for k in counts)
            or any(k not in value or (value[k] is not None and
                   (type(value[k]) not in (int, float) or not math.isfinite(value[k]))) for k in bounds)):
        raise RuntimeError("Invalid historical retention summary")
    return {k: value[k] for k in counts + bounds}


class Backfill:
    """One acknowledged checkpoint per part. A crash replays the same conditional PUT."""

    def __init__(self, client, log_root, live, rate, *, batch=2*MIB):
        self.client = client
        self.live = Path(live)
        self.logs = Path(log_root)
        self.directory = self.live.parent / 'shipper-backfill'
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = self.live.parent / 'telemetry/traffic.sqlite3'
        self.rate, self.batch = rate*MIB, batch
        self.status = self.directory / 'status.json'
        self.total = {}
        self.unknown_files = 0

    def _report(self, state, **details):
        _snapshot(self.status, dict(self.total, heartbeat=time.time(), state=state,
                                   unknown_files=self.unknown_files, **details), durable=True)
        self._heartbeat = time.monotonic()

    def _stop(self, _number, _frame):
        # Let an in-flight PUT finish or fail. Mark acknowledged parts before exiting.
        self._stopping = True

    def _check(self, label):
        if self._stopping:
            raise _Stopped
        if time.monotonic() - self._heartbeat >= 15:
            self._report('running', current=label)

    def _pace(self, amount, label, *, flush=False):
        # Bound local overlap checks as well as outgoing data. Otherwise a long
        # already-imported prefix could do unbounded random disk reads at full CPU.
        self._cost += amount
        if not flush and self._cost < 128 * 1024:
            return
        wait = self._cost / self.rate - (time.monotonic() - self._began)
        while wait > 0:
            self._check(label)
            pause = min(wait, .25)
            time.sleep(pause)
            wait -= pause
        self._cost = 0
        self._began = time.monotonic()

    def _archives(self):
        self.unknown_files = 0
        for domain in sorted(self.logs.iterdir()):
            folder = domain / 'archive'
            if domain.is_symlink() or folder.is_symlink():
                raise ValueError('Unexpected link in log directory')
            if not folder.is_dir():
                continue
            for path in sorted(folder.iterdir()):
                if legacy_archive(path.name):
                    yield path
                elif not LIVE.fullmatch(path.name):
                    self.unknown_files += 1

    def _inventory(self):
        # Preserve the original source set across process restarts.
        inputs = {str(p.relative_to(self.logs)): _signature(p) for p in self._archives()}
        wal = Path(str(self.db) + "-wal")
        if self.db.exists() or self.db.is_symlink():
            inputs["database"] = _signature(self.db)
        if (wal.exists() or wal.is_symlink()) and _signature(wal)[0]:
            if "database" not in inputs:
                raise RuntimeError("Legacy database missing beside a nonempty WAL")
            shm = Path(str(self.db) + "-shm")
            if not shm.is_file() or shm.is_symlink() or not shm.stat().st_size:
                raise RuntimeError("Nonempty legacy WAL requires its original shared-memory file")
            inputs["wal"] = _signature(wal)
        return inputs

    @staticmethod
    def _check_cutover(initial, cutover):
        # A mount or old source can disappear before the first import attempt.
        # Never certify a smaller set just because it stayed stable during this run.
        if not initial:
            raise RuntimeError("No historical sources available")
        for name, expected in cutover.get("inventory", {}).items():
            actual = initial.get(name)
            if actual and actual[:4] == expected:
                continue
            # A producer with an open descriptor may have finished an append.
            if (name not in ("database", "wal") and actual
                    and actual[2:4] == expected[2:] and actual[0] > expected[0]):
                continue
            raise RuntimeError("Legacy source missing or changed since live cutover")
        archives = {tuple(info[2:4]): info for name, info in initial.items() if name not in ("database", "wal")}
        for expected in cutover.get("originals", []):
            actual = archives.get(tuple(expected[2:]))
            if not actual or (actual[:4] != expected and actual[0] <= expected[0]):
                raise RuntimeError("Original producer file missing or changed since live cutover")

    def _seal_inputs(self, source_list, cutover):
        initial = self._inventory()
        self._check_cutover(initial, cutover)
        if "database" in initial:
            self._began, self._cost = time.monotonic(), 0

            def progress(amount):
                self._check("wal")
                self._pace(amount, "wal")

            self._wal_index = legacy_wal.validate(self._source("wal"), self._source("shm"),
                                                  "wal" in initial, progress)
        if source_list.exists():
            if initial != json.loads(source_list.read_text()):
                raise RuntimeError('Legacy source set changed')
            return initial
        # The live worker has exchanged the active paths, but an nginx worker
        # may still be flushing an old descriptor. Do not persist a moving
        # inventory: a later retry must be able to pick up that final write.
        for name in initial:
            if name in ('database', 'wal'):
                continue
            self._check('inventory')
            path = self.logs / name
            if inspect_spool(path, path.lstat()) != 'ok':
                raise RuntimeError('Legacy file still open or cannot prove closure')
        if self._inventory() != initial:
            raise RuntimeError('Legacy inputs changed during inventory')
        self._check('inventory')
        _snapshot(source_list, initial, durable=True)
        return initial

    def _part_name(self, label, start, end):
        return f"{self.job}-{label.replace('/', '-')}-{start:020d}-{end:020d}.parquet"

    def _put_part(self, checkpoint, progress, label, data):
        """Commit the exact staged range before advancing the source cursor."""
        pending = progress['pending']
        start, end = progress['next'], pending['end']
        key = self._part_name(label, start, end)
        if (end <= start or pending['key'] != key
                or pending['rows'] <= 0 or pending['bytes'] <= 0):
            raise ValueError('Invalid pending historical range')

        def save():
            _snapshot(checkpoint, progress, durable=True)

        for object_key, body in pending_parts(pending, data, save):
            self._check(label)
            self.client.put_once(object_key, body)
        progress.pop('pending')
        progress['next'] = end
        for name, increment in [('parts', len(pending['parts'])), ('rows', pending['rows'])]:
            progress[name] += increment
            self.total[name] += increment
        _snapshot(checkpoint, progress, durable=True)
        discard(checkpoint.with_suffix('.parquet'))
        self._report('running', current=label)
        self._pace(pending['bytes'], label, flush=True)

    def _chunks(self, source, label, signature, records):
        self._check(label)
        checkpoint = self.work / (_hash(source) + '.json')
        progress = {'signature': signature, 'next': 0, 'rows': 0, 'parts': 0}
        if checkpoint.exists():
            previous = json.loads(checkpoint.read_text())
            if previous['signature'] != signature:
                raise RuntimeError('A previously imported source changed')
            progress = previous
        self.total['rows'] += progress['rows']
        self.total['parts'] += progress['parts']
        self._began, self._cost = time.monotonic(), 0
        staged = checkpoint.with_suffix('.parquet')
        if 'pending' in progress:
            # A different worker may now parse or partition the same source
            # differently. Resume from the old end only after its exact PUT.
            data = load_staged(staged, progress['pending']['payload'])
            self._put_part(checkpoint, progress, label, data)
        else:
            # A crash before recording intent or after committing the cursor
            # can leave an unreferenced payload. Neither case needs a PUT.
            discard(staged)
        if progress.get('complete'):
            return
        stream = iter(records(progress['next']))
        while True:
            payload = EventBatch()
            count = 0
            start = progress['next']
            while not payload.full(self.batch):
                self._check(label)
                try:
                    end, line = next(stream)
                except StopIteration:
                    break
                payload.append(line)
                count += 1
            if not count:
                self._pace(0, label, flush=True)
                return checkpoint, progress
            key = self._part_name(label, start, end)
            self._check(label)
            pending, data = stage_parts(staged, payload, self.client, key, end=end,
                                        rows=count, bytes=payload.size)
            progress['pending'] = pending
            _snapshot(checkpoint, progress, durable=True)
            self._put_part(checkpoint, progress, label, data)

    @staticmethod
    def _complete(result):
        if result:
            path, progress = result
            _snapshot(path, dict(progress, complete=True), durable=True)

    def _sealed_spools(self, initial, db=None):
        for name, signature in initial.items():
            if name not in ('database', 'wal'):
                self._spool(self._source(name), signature, db)

    def _spool(self, path, signature, db):
        if _signature(path) != signature or inspect_spool(path, path.lstat()) != 'ok':
            raise RuntimeError('Legacy file still open or cannot prove closure')
        endpoint, name = path.parent.parent.name, path.name.partition('.log-')[0] + '.log'
        kind = {'access.log':'edge', 'error.log':'diagnostic'}.get(name, 'runtime')
        source = str(path.relative_to(self.logs))
        label = 'spools/' + _hash(source)

        consumed = 0
        if db is not None:
            identity = f"{signature[2]}:{signature[3]}"
            row = db.execute("SELECT offset FROM sources WHERE identity=?", (identity,)).fetchone()
            consumed = row[0] if row else 0
            # Budget an index and a data page for each overlap lookup.
            lookup_bytes = 2 * db.execute("PRAGMA page_size").fetchone()[0]

        def duplicate(offset, raw, item):
            # A 3.x cursor alone is insufficient. A previously ingested record
            # can have been pruned. Only skip a matching payload already exported.
            if offset >= consumed or db is None:
                return False
            self._check(label)
            self._pace(max(lookup_bytes, len(raw)), label)
            record = json.loads(item)["record"]
            req = record.get("request_id")
            request = req and (kind == "edge" or (kind == "runtime" and record.get("event") == "request"))
            if request:
                column = "edge_json" if kind == "edge" else "runtime_json"
                old = db.execute(f"SELECT {column} FROM requests WHERE endpoint=? AND request_id=?",
                                 (endpoint, str(req))).fetchone()
            else:
                key = hashlib.sha256(b"\0".join((endpoint.encode(), name.encode(), str(offset).encode(), raw))).hexdigest()
                old = db.execute("SELECT payload FROM events WHERE record_key=?", (key,)).fetchone()
            if old and old[0]:
                try:
                    saved = redact(json.loads(old[0]))
                    if saved == record:
                        return True
                    if not request and record.get("event") == "unstructured_log":
                        # Only after an exact hash match on endpoint, logical
                        # file, byte offset and raw line: reproduce the old
                        # collector's fallback envelope, including CR handling.
                        return saved == redact({
                            "event": "unstructured_log", "message": raw.decode("utf-8", "replace").rstrip("\n"),
                            "source": kind, "level": "ERROR" if kind == "diagnostic" else "WARNING",
                            "malformed": kind != "diagnostic",
                        })
                except ValueError:
                    pass
            return False

        def lines(offset):
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as raw:
                info = os.fstat(raw.fileno())
                if [*_legacy_signature(info), info.st_ctime_ns] != signature:
                    raise RuntimeError('Archive replaced during import')
                with (gzip.GzipFile(fileobj=raw, mode='rb') if path.suffix == '.gz' else raw) as stream:
                    stream.seek(offset)
                    while data := stream.readline(16*MIB + 1):
                        if len(data) > 16*MIB:
                            raise ValueError('Oversize archived line')
                        item = event_line(endpoint, kind, name, offset, data)
                        if not duplicate(offset, data, item):
                            yield stream.tell(), item
                        offset = stream.tell()

        result = self._chunks(source, label, signature, lines)
        if _signature(path) != signature:
            raise RuntimeError('Archive changed while reading')
        self._complete(result)
        self.total['archives'] += 1

    def _database(self, initial):
        # The legacy database and its WAL are a sealed source, never a scratch area.
        import sqlite3
        wal = Path(str(self.db) + '-wal')

        def signature():
            return [_signature(self.db), _signature(wal) if wal.exists() and wal.stat().st_size else None]

        before = [initial['database'], initial.get('wal')]
        if before != signature():
            raise RuntimeError('Database replaced before import')
        uri = self.db.as_uri() + '?mode=ro'
        if before[1] is None:
            uri += '&immutable=1'  # Deliberately never ignore a non-empty WAL.
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA cache_size=-4096')
            db.execute('BEGIN')
            if db.execute('PRAGMA user_version').fetchone()[0] not in (1, 2, 3):
                raise RuntimeError('Unsupported historical schema')
            if self._wal_index and self._wal_index.frames:
                if (legacy_wal.read_index(self._source("shm")) != self._wal_index
                        or db.execute("PRAGMA page_count").fetchone()[0] != self._wal_index.pages):
                    raise RuntimeError("SQLite recovered a different legacy snapshot")
            summary = _retention_archive(db)
            if summary is not None:
                self.total["retention_archive"] = summary
            for table in TABLES:
                first = db.execute(f'SELECT id FROM {table} ORDER BY id LIMIT 1').fetchone()
                if first and first[0] <= 0:
                    raise RuntimeError('Unexpected nonpositive historical row ID')

                def rows(after):
                    for row in db.execute(f'SELECT * FROM {table} WHERE id > ? ORDER BY id', (after,)):
                        yield row['id'], _history_line(table, row)
                result = self._chunks(table, 'tables/' + table, before, rows)
                if before != signature():
                    raise RuntimeError('Historical database changed while reading')
                self._complete(result)
            self.total['database'] = True
            self._sealed_spools(initial, db)

    def _source(self, name):
        # Receipt keys are relative inventory names, never arbitrary deletion paths.
        if name in ('database', 'wal', 'shm'):
            if self.db.parent.is_symlink():
                raise RuntimeError('Unsafe telemetry directory')
            return Path(str(self.db) + {'database': '', 'wal': '-wal', 'shm': '-shm'}[name])
        parts = name.split('/')
        if (len(parts) != 3 or parts[0] in ('', '.', '..') or parts[1] != 'archive'
                or not legacy_archive(parts[2]) or (self.logs / parts[0]).is_symlink()
                or (self.logs / parts[0] / 'archive').is_symlink()):
            raise RuntimeError('Unsafe historical input')
        return self.logs / name

    def _cleanup_plan(self, initial):
        # SQLite has closed. Its transient index is not a source of event data.
        expected = dict(initial)
        if 'database' in expected:
            if Path(str(self.db) + '-journal').exists():
                raise RuntimeError('Unexpected SQLite rollback journal')
            for name in ('wal', 'shm'):
                path = self._source(name)
                if name not in expected and path.exists():
                    info = _signature(path)
                    if name == 'wal' and info[0]:
                        raise RuntimeError('Unexpected new WAL')
                    expected[name] = info
        plan = {}
        for name, signature in expected.items():
            path = self._source(name)
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or [*_legacy_signature(info), info.st_ctime_ns] != signature):
                raise RuntimeError('Legacy input changed before completion')
            if name in ('database', 'wal', 'shm') and inspect_spool(path, info, historical=True) != 'ok':
                raise RuntimeError('Legacy database is still writable by another process')
            plan[name] = signature
        return plan

    def _put_manifest(self, initial, retry):
        """The completion marker also has a content-addressed physical key."""
        pending = self.work / 'manifest.pending'
        staged = self.work / 'manifest.payload'
        if retry:
            manifest = load_staged(staged, json.loads(pending.read_bytes()))
            totals = json.loads(manifest)
            if (totals.pop('schema') != 1 or totals.pop('inventory') != _hash(initial)
                    or totals['job'] != self.job):
                raise ValueError('Unexpected historical manifest')
            self.total = totals
        else:
            manifest = json.dumps({'schema': 1, **self.total, 'inventory': _hash(initial)},
                                  sort_keys=True).encode() + b'\n'
            _snapshot(pending, stage(staged, manifest), durable=True)
        self._check('manifest')
        return self.client.put_once(f'_control/backfill/{self.job}/_complete.json', manifest)

    def _finish_move(self, receipt):
        if receipt['destination'] != self.work.name or receipt['totals']['job'] != self.job:
            raise RuntimeError('Unexpected historical delivery receipt')
        # Only a durable destination-specific delivery receipt permits this.
        discard(self.work / 'manifest.pending')
        discard(self.work / 'manifest.payload')
        self.total = receipt['totals']
        self.unknown_files = receipt.get('unknown_files', 0)
        if receipt.get('cleared'):
            self._report('complete')
            return
        self._report('cleaning')
        plan = receipt['files']
        pending = []
        # Check every remaining source before unlinking any. Never run a fresh
        # glob as a deletion list. Recheck the exact file under a kernel lease.
        for name in sorted(plan, key=lambda k: {'shm': 1, 'wal': 2, 'database': 3}.get(k, 0)):
            path = self._source(name)
            try:
                info = path.lstat()
            except FileNotFoundError:
                if not path.parent.is_dir():
                    raise RuntimeError('Historical mount unavailable')
                continue  # Already unlinked after the recorded acknowledgement.
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or [*_legacy_signature(info), info.st_ctime_ns] != plan[name]):
                raise RuntimeError('Refusing to clear changed historical file')
            pending.append((name, path, info))

        remaining = {name for name, _, _ in pending if name in ('wal', 'shm', 'database')}

        def check_sidecars():
            if 'database' not in plan:
                return
            for member in ('wal', 'shm', 'database'):
                candidate = self._source(member)
                if member not in remaining and (candidate.exists() or candidate.is_symlink()):
                    raise RuntimeError('Unexpected SQLite file during cleanup')
            if Path(str(self.db) + '-journal').exists():
                raise RuntimeError('Unexpected SQLite rollback journal')

        check_sidecars()
        for name, path, info in pending:
            self._check('cleanup')
            if name in remaining:
                # Archive reclamation can take minutes. Check again immediately
                # before each SQLite unlink, including after an interrupted run.
                check_sidecars()
            if inspect_spool(path, info, historical=True, remove=True) != 'ok':
                raise RuntimeError('Historical cleanup blocked by changed or open file')
            remaining.discard(name)
        check_sidecars()
        self.total.update(cleared_files=len(plan), cleared_bytes=sum(sig[0] for sig in plan.values()))
        _snapshot(self.work / 'delivery.json', dict(receipt, cleared=True), durable=True)
        self._report('complete')

    def run(self):
        with (self.directory/'import.lock').open('a') as lock, ExitStack() as guards:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._stopping = False
            if threading.current_thread() is threading.main_thread():
                previous = signal.signal(signal.SIGTERM, self._stop)
                guards.callback(signal.signal, signal.SIGTERM, previous)
            self.total = dict(parts=0, rows=0, archives=0, database=False)
            try:
                cutover = json.loads((self.live/'cutover.json').read_text())
                if cutover.get('pending') or 'time' not in cutover:
                    raise RuntimeError('Wait for live cutover to finish')
                self.job = _hash(['parquet-v1', cutover['time']])[:24]
                # Never skip PUTs based on another destination's checkpoints.
                target = _hash([self.client.s3.meta.endpoint_url, self.client.bucket, self.client.prefix, self.job])
                self.work = self.directory / target
                self.work.mkdir(exist_ok=True)
                self.total['job'] = self.job
                self._report('running', current='inventory')
                old_lock = self.db.with_suffix('.collector.lock')
                if self.db.exists() or old_lock.exists():
                    if not old_lock.is_file() or old_lock.is_symlink():
                        raise RuntimeError('Expected the original 3.x collector lock')
                    handle = guards.enter_context(old_lock.open('rb'))
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                receipt = self.work / 'delivery.json'
                if receipt.is_file():
                    self._finish_move(json.loads(receipt.read_text()))
                    return
                initial = self._seal_inputs(self.work / 'inputs.json', cutover)
                retry = (self.work / 'manifest.pending').exists()
                if not retry:
                    if 'database' in initial:
                        self._database(initial)
                    else:
                        self._sealed_spools(initial)
                if self._inventory() != initial:
                    raise RuntimeError('Legacy inputs changed')
                self._check('manifest')
                plan = self._cleanup_plan(initial)
                key = self._put_manifest(initial, retry)
                delivery = dict(destination=target, key=key, totals=self.total, files=plan,
                                unknown_files=self.unknown_files)
                # No source deletion before the destination-specific ACK is durable.
                _snapshot(receipt, delivery, durable=True)
                self._finish_move(delivery)
            except _Stopped:
                self._report('stopped')
            except Exception as exc:
                if self._stopping:
                    self._report('stopped')
                    return
                self._report('incomplete', error=type(exc).__name__,
                             reason=str(exc) if type(exc) is RuntimeError else 'Inspect input availability, permissions and delivery')
                raise RuntimeError('Historical import incomplete') from None
