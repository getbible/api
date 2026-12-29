# Moving from the 3.x dashboard

Version 4.0 retires the private web interface and its privileged broker.
Use `getbible` for the interactive menu, `getbible --help` for commands and
`getbible update --plan` to review pending targets. Remove obsolete proxy
and DNS entries separately. Do not expose another service on the retired host.

The upgrade leaves existing history on disk. Follow [Logging](LOGGING.md)
to verify live delivery and make an independent recovery backup before moving
the history. **The first `getbible logs backfill start` authorizes automatic
removal of the local historical sources after delivery.** After RustFS
acknowledges all parts and the completion manifest, the importer saves a
durable receipt so cleanup can resume after interruption. It removes only
unchanged inventoried database files, their WAL/SHM sidecars and closed 3.x
log archives. Active logs, separate backups, CLI state and API serving data
remain untouched.

A future analytics application can use separate read-only credentials
with no control of the API.
The 3.x instructions remain in the corresponding Git release.
