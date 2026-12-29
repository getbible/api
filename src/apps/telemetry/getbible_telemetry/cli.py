"""Deliver origin traffic and import retained history without serving analytics."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time

from .settings import numeric_setting


def settings(path):
    env = {}
    for line in path.read_text(encoding='utf8').splitlines():
        key, sep, value = line.partition('=')
        if sep and key.startswith(('GETBIBLE_RUSTFS_', 'GETBIBLE_ALERT_')):
            env[key] = value
    return env


def report(path):
    try:
        value = json.loads(path.read_bytes())
        if isinstance(value, dict):
            return value
    except FileNotFoundError:
        return {'state': 'no_sample'}
    except (ValueError, OSError):
        pass
    return {'state': 'unreadable'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['status', 'redact', 'check', 'run', 'backfill'])
    parser.add_argument('--settings', type=Path, default=Path('/run/getbible/shipper.env'))
    parser.add_argument('--state', type=Path, default=Path('/var/lib/getbible/shipper'))
    parser.add_argument('--log-root', type=Path, default=Path('/var/log/getbible'))
    parser.add_argument('--notify', default='/usr/local/lib/getbible/getbible-notify')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    if args.action == 'redact':
        from .redaction import event_line
        for line in sys.stdin.buffer:
            print(json.dumps(json.loads(event_line('', 'diagnostic', '', 0, line))['record'], ensure_ascii=False))
        return 0
    if args.action == 'status':
        live = report(args.state / 'status.json')
        when = live.get('heartbeat')
        if when is not None and not 0 <= time.time() - when <= 90:
            live.update(healthy=False, state='stale')
        job = report(args.state.parent / 'shipper-backfill/status.json')
        if job.get('state') in ('running', 'cleaning') and not 0 <= time.time() - job.get('heartbeat', 0) <= 120:
            job['state'] = 'stale'
        data = {'live': live, 'backfill': job}
        print(json.dumps(data, indent=None if args.json else 2))
        return 0
    from .rustfs import RustFS, DeliveryError
    try:
        env = settings(args.settings)
        try:
            client = RustFS.from_env(env)
        except (ValueError, OSError, ImportError):
            if args.action != 'run':
                raise
            print('RustFS unavailable. Check the endpoint, bucket, source ID, key files and SDK. Queuing locally.', file=sys.stderr)
            client = None
        if args.action == 'check':
            print(json.dumps({'acknowledged': client.probe()}))
            return 0
        def number(name, default):
            return numeric_setting(name, env.get('GETBIBLE_' + name, default))
        if args.action == 'backfill':
            from .backfill import Backfill
            job = Backfill(client, args.log_root, args.state, number('RUSTFS_BACKFILL_MIB_PER_SECOND', 4))
            job.run()
            return 0
        from .shipper import Shipper
        from .monitor import Monitor
        ship = Shipper(client, args.log_root, args.state, rotate_mib=number('RUSTFS_ROTATE_MIB', 8),
                       rotate_seconds=number('RUSTFS_ROTATE_SECONDS', 120))
        monitor = Monitor(args.state, args.log_root, env, args.notify)
        ship.on_status = monitor
        return ship.run(once=args.once)
    except (ValueError, OSError, RuntimeError, ImportError) as exc:
        reason = str(exc) if isinstance(exc, DeliveryError) else type(exc).__name__
        print(f'RustFS {args.action} failed ({reason}). Inspect settings, local paths and service status.', file=sys.stderr)
        return 1
