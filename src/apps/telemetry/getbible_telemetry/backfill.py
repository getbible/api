"""Explicit read-only 3.x import. No database dependency in the live shipper."""
from __future__ import annotations

from contextlib import ExitStack, closing
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import signal
import stat
import threading
import time

from .redaction import event_line, redact
from .rustfs import pack
from .shipper import _snapshot
from .spools import LIVE, inspect_spool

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
    return [info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino]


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

    def _report(self, state, **details):
        _snapshot(self.status, dict(self.total, heartbeat=time.time(), state=state, **details), durable=True)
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
        for domain in sorted(self.logs.iterdir()):
            folder = domain / 'archive'
            if domain.is_symlink() or folder.is_symlink():
                raise ValueError('Unexpected link in log directory')
            if not folder.is_dir():
                continue
            for path in sorted(folder.iterdir()):
                if LIVE.fullmatch(path.name):
                    continue
                if '.log-' in path.name or path.name.endswith(('.gz', '.spool')):
                    yield path

    def _inventory(self):
        # Preserve the original source set across process restarts.
        inputs = {str(p.relative_to(self.logs)): _signature(p) for p in self._archives()}
        wal = Path(str(self.db) + "-wal")
        if self.db.exists() or self.db.is_symlink():
            inputs["database"] = _signature(self.db)
        if wal.exists() and wal.stat().st_size:
            if "database" not in inputs:
                raise RuntimeError("Legacy database missing beside a nonempty WAL")
            inputs["wal"] = _signature(wal)
        return inputs

    def _seal_inputs(self, source_list):
        initial = self._inventory()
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
        if progress.get('complete'):
            return
        self._began, self._cost = time.monotonic(), 0
        stream = iter(records(progress['next']))
        while True:
            payload = bytearray()
            count = 0
            start = progress['next']
            while len(payload) < self.batch:
                self._check(label)
                try:
                    end, line = next(stream)
                except StopIteration:
                    break
                payload.extend(line)
                count += 1
            if not count:
                self._pace(0, label, flush=True)
                return checkpoint, progress
            key = f'backfill/{self.job}/{label}/{start:020d}-{end:020d}.ndjson.gz'
            data = pack(bytes(payload))
            self._check(label)
            self.client.put_once(key, data)
            progress['next'] = end
            for name, increment in [('parts', 1), ('rows', count)]:
                progress[name] += increment
                self.total[name] += increment
            _snapshot(checkpoint, progress, durable=True)
            self._report('running', current=label)
            self._pace(len(payload), label, flush=True)

    @staticmethod
    def _complete(result):
        if result:
            path, progress = result
            _snapshot(path, dict(progress, complete=True), durable=True)

    def _spool(self, path, db=None):
        signature = _signature(path)
        if inspect_spool(path, path.stat()) != 'ok':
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
            if req and (kind == "edge" or (kind == "runtime" and record.get("event") == "request")):
                column = "edge_json" if kind == "edge" else "runtime_json"
                old = db.execute(f"SELECT {column} FROM requests WHERE endpoint=? AND request_id=?",
                                 (endpoint, str(req))).fetchone()
            else:
                key = hashlib.sha256(b"\0".join((endpoint.encode(), name.encode(), str(offset).encode(), raw))).hexdigest()
                old = db.execute("SELECT payload FROM events WHERE record_key=?", (key,)).fetchone()
            if old and old[0]:
                try:
                    return redact(json.loads(old[0])) == record
                except ValueError:
                    pass
            return False

        def lines(offset):
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as raw:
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

    def _database(self):
        # The legacy database and its WAL are a sealed source, never a scratch area.
        import sqlite3
        wal = Path(str(self.db) + '-wal')

        def signature():
            return [_signature(self.db), _signature(wal) if wal.exists() and wal.stat().st_size else None]

        before = signature()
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
            for table in TABLES:
                def rows(after):
                    for row in db.execute(f'SELECT * FROM {table} WHERE id > ? ORDER BY id', (after,)):
                        yield row['id'], _history_line(table, row)
                result = self._chunks(table, 'tables/' + table, before, rows)
                if before != signature():
                    raise RuntimeError('Historical database changed while reading')
                self._complete(result)
            self.total['database'] = True
            for path in self._archives():
                self._spool(path, db)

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
                self.job = _hash(['v1', cutover['time']])[:24]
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
                initial = self._seal_inputs(self.work / 'inputs.json')
                if 'database' in initial:
                    self._database()
                else:
                    for path in self._archives():
                        self._spool(path)
                if self._inventory() != initial:
                    raise RuntimeError('Legacy inputs changed')
                self._check('manifest')
                manifest = json.dumps({'schema': 1, **self.total}, sort_keys=True).encode() + b'\n'
                self.client.put_once(f'backfill/{self.job}/_complete.ndjson.gz', pack(manifest))
                self._report('complete')
            except _Stopped:
                self._report('stopped')
            except Exception as exc:
                if self._stopping:
                    self._report('stopped')
                    return
                self._report('incomplete', error=type(exc).__name__,
                             reason=str(exc) if type(exc) is RuntimeError else 'Inspect input availability, permissions and delivery')
                raise RuntimeError('Historical import incomplete') from None
