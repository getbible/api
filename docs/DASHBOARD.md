# Moving from the 3.x dashboard

Version 4.0 retires the private web interface and its privileged broker.
Use `getbible` for the interactive menu, `getbible --help` for commands and
`getbible update --plan` to review pending targets. Remove obsolete proxy
and DNS entries separately. Do not expose another service on the retired host.

The upgrade leaves existing history on disk. Follow [Logging](LOGGING.md)
to confirm live delivery and import historical records. A future analytics
application can use separate read-only credentials with no control of the API.
The 3.x instructions remain in the corresponding Git release.
