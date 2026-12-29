"""Remove credentials while retaining the producer's request and diagnostic fields."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import unquote_plus, urlsplit, urlunsplit

_SECRET_KEYS = frozenset({
    "authorization", "proxy_authorization", "password", "passwd", "otp",
    "challenge", "challenge_code", "session", "session_id", "session_token",
    "cookie", "set_cookie", "secret", "api_key", "apikey", "access_token", "refresh_token",
    "bearer", "bot_token", "telegram_token", "telegram_bot_token", "x_api_key",
    "secret_key", "access_key", "x_amz_signature", "x_amz_credential", "x_amz_security_token",
})
_MASK = "[REDACTED]"
_BEARER = re.compile(r"(?i)\bbearer(?:\s|%20|\+)+[A-Za-z0-9._~+/=%-]+")
_ASSIGN = re.compile(r"""(?i)\b(""" + "|".join(s.replace("_", "[-_]") for s in sorted(_SECRET_KEYS | {"token"}))
                     + r""")(["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s&"',]+)""")
_TELEGRAM_BOT = re.compile(r"\bbot\d{5,}:[A-Za-z0-9_-]{20,}")
_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,24}://)[^\s/\?#@]+@")
_HEADERS = re.compile(r"""(?i)\b((?:proxy-)?authorization|cookie|set-cookie)\s*:\s*[^"\r\n]+""")


def _name(key: str) -> str:
    return key.lower().replace("-", "_")


def _scrub(value: str) -> str:
    value = _USERINFO.sub(r"\1", value)
    value = _HEADERS.sub(lambda m: m[1] + ": " + _MASK, value)
    value = _BEARER.sub("Bearer " + _MASK, value)
    value = _ASSIGN.sub(lambda m: m[1] + m[2] + _MASK, value)
    return _TELEGRAM_BOT.sub("bot" + _MASK, value)


def _query(text: str) -> str:
    segments = []
    for part in re.split(r"([&;])", text):
        raw, sep, value = part.partition("=")
        key = _name(unquote_plus(raw))
        if sep and (key == "token" or key in _SECRET_KEYS or _scrub(unquote_plus(value)) != unquote_plus(value)):
            part = raw + "=" + _MASK
        segments.append(part)
    return "".join(segments)


def redact_url(value: str, *, query_only: bool = False) -> str:
    if query_only:
        return _scrub(_query(value))
    try:
        parts = urlsplit(value)
        return _scrub(urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path,
                                  _query(parts.query), _query(parts.fragment))))
    except ValueError:
        return "[INVALID URL]"


def redact(value: Any, *, field: str = "") -> Any:
    key = _name(field)
    if key in _SECRET_KEYS:
        return _MASK
    if isinstance(value, dict):
        return {str(k): redact(v, field=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        if key in {"uri", "query", "referer", "referrer", "url", "mcp_resource"}:
            return redact_url(value, query_only=key == "query")
        # The API's token field is nginx's internal token ID. Keep that identifier for analysis.
        if key == "token" and value and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
            return _MASK
        return _scrub(value)
    return value


def event_line(endpoint: str, source: str, filename: str, offset: int, raw: bytes) -> bytes:
    """The same envelope is used for current and imported producer logs."""
    try:
        record = json.loads(raw)
        if not isinstance(record, dict):
            raise ValueError("Not a structured log")
    except (ValueError, UnicodeError, RecursionError):
        record = {"event": "unstructured_log", "message": raw.rstrip(b"\r\n").decode("utf-8", "backslashreplace")}
    event = {"schema": 1, "endpoint": endpoint, "source": source, "file": filename,
             "offset": offset, "record": redact(record)}
    return (json.dumps(event, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")
