"""Strict numeric settings shared by the CLI and delivery services."""

from __future__ import annotations

import re


# Match the manager's public configuration contract, including decimal spelling.
_RULES = {
    "RUSTFS_SPOOL_ALERT_GIB": (r"[1-9][0-9]{0,5}", 1, 999999),
    "RUSTFS_ROTATE_MIB": (r"[1-9][0-9]{0,2}", 1, 256),
    "RUSTFS_ROTATE_SECONDS": (r"[1-9][0-9]{0,3}", 1, 3600),
    "RUSTFS_BACKFILL_MIB_PER_SECOND": (r"[1-9][0-9]{0,2}", 1, 256),
    "ALERT_COOLDOWN_SECONDS": (r"[1-9][0-9]{0,5}", 1, 999999),
    "ALERT_REMINDER_SECONDS": (r"[1-9][0-9]{0,5}", 1, 999999),
    "ALERT_HOLD_SECONDS": (r"[1-9][0-9]{0,5}", 1, 999999),
    "ALERT_SYNC_GRACE_SECONDS": (r"[1-9][0-9]{0,5}", 1, 999999),
    **{name: (r"[0-9]{1,2}", 1, 95) for name in (
        "ALERT_CPU_PERCENT", "ALERT_MEMORY_PERCENT", "ALERT_DISK_PERCENT",
        "ALERT_MEMORY_PRESSURE_PERCENT")},
}


def numeric_setting(name: str, value: str | int) -> int:
    pattern, minimum, maximum = _RULES[name]
    text = str(value)
    if not re.fullmatch(pattern, text) or not minimum <= int(text) <= maximum:
        raise ValueError(f"{name} must be a decimal integer between {minimum} and {maximum}")
    return int(text)


SETTING_NAMES = frozenset(_RULES)
