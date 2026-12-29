"""Remove credentials while retaining the producer's request and diagnostic fields."""

from __future__ import annotations

import json
import math
import re
from typing import Any
from urllib.parse import unquote_plus, urlsplit, urlunsplit

_SECRET_KEYS = frozenset({
    "authorization", "proxy_authorization", "password", "passwd", "otp",
    "challenge", "challenge_code", "session", "session_id", "session_token",
    "cookie", "set_cookie", "secret", "api_key", "apikey", "access_token", "refresh_token",
    "bearer", "bot_token", "telegram_token", "telegram_bot_token", "x_api_key",
    "secret_key", "access_key", "x_amz_signature", "x_amz_credential", "x_amz_security_token",
    "aws_secret_access_key", "aws_access_key_id", "aws_session_token", "client_secret",
    "getbible_rustfs_secret_key", "getbible_rustfs_access_key", "getbible_telegram_bot_token",
})
_MASK = "[REDACTED]"
_BEARER = re.compile(r"(?i)\bbearer(?:\s|%20|\+)+[A-Za-z0-9._~+/=%-]+")
_ASSIGN = re.compile(r"""(?i)\b(""" + "|".join(s.replace("_", "[-_]") for s in sorted(_SECRET_KEYS | {"token"}))
                     + r""")(["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s&"',]+)""")
_TELEGRAM_BOT = re.compile(r"\bbot\d{5,}:[A-Za-z0-9_-]{20,}")
_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,24}://)[^\s/\?#@]+@")
_HEADERS = re.compile(r"""(?i)\b((?:proxy-)?authorization|cookie|set-cookie)\s*[:=]\s*[^"&\r\n]+""")
_TOKEN_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ENCODED_NAME = re.compile(r"(?i)(?<![%\w-])([%\w-]{1,128})(?:[:=]|%3[da]|%253[da])")


def _name(key: str) -> str:
    if "%" in key:
        key = unquote_plus(unquote_plus(key))
    return key.lower().replace("-", "_")


def _plain(value: str) -> str:
    value = _USERINFO.sub(r"\1", value)
    value = _HEADERS.sub(lambda m: m[1] + ": " + _MASK, value)
    value = _BEARER.sub("Bearer " + _MASK, value)
    value = _ASSIGN.sub(lambda m: m[1] + m[2] + _MASK, value)
    return _TELEGRAM_BOT.sub("bot" + _MASK, value)


def _assignment(match: re.Match) -> str:
    key = _name(match[1])
    # Decode the name only. An encoded space or ampersand is still part of
    # the secret, not a delimiter that can safely precede visible text.
    return key + "=" if key == "token" or key in _SECRET_KEYS else match[0]


def _scrub(value: str) -> str:
    """Catch encoded assignments inside free-form diagnostics and nested URLs."""
    if "%" not in value:
        return _plain(value)
    cleaned = _plain(_ENCODED_NAME.sub(_assignment, value))
    decoded = cleaned
    # Never emit decoded bytes. If decoding a nested value reveals more
    # credentials, withhold that component rather than guessing boundaries.
    for _ in range(2):
        if "%" not in decoded:
            break
        decoded = unquote_plus(decoded)
        if _plain(decoded) != decoded:
            return _MASK
    return cleaned


def _query(text: str) -> str:
    segments = []
    for part in re.split(r"([&;])", text):
        raw, sep, value = part.partition("=")
        key = _name(raw)
        if sep and (key == "token" or key in _SECRET_KEYS or _scrub(value) != value):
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


def redact(value: Any, *, field: str = "", _depth: int = 0) -> Any:
    key = _name(field)
    if key in _SECRET_KEYS or key == "token":
        return _MASK
    if isinstance(value, dict):
        # Only the API's own request envelope contains a public token ID.
        # Nested credentials and other diagnostics may include real tokens.
        request = ((_depth == 0 or (_depth == 1 and key in {"edge_json", "runtime_json"}))
                   and "request_id" in value
                   and ("remote_addr" in value or "auth_state" in value or value.get("event") == "request"))
        result = {}
        for name, item in value.items():
            if request and name == "token" and (item is None or isinstance(item, str) and (not item or _TOKEN_ID.fullmatch(item))):
                result[name] = item
            else:
                result[str(name)] = redact(item, field=str(name), _depth=_depth + 1)
        return result
    if isinstance(value, list):
        return [redact(v, _depth=_depth + 1) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, str):
        if key in {"uri", "query", "referer", "referrer", "url", "mcp_resource"}:
            return redact_url(value, query_only=key == "query")
        return _scrub(value)
    return value


def _number(text: str) -> float | str:
    value = float(text)
    return value if math.isfinite(value) else text


def _parse(raw: bytes, event: dict) -> Any:
    try:
        return json.loads(raw, parse_constant=str, parse_float=_number)
    except UnicodeDecodeError:
        # nginx JSON escaping preserves non-UTF-8 bytes in request headers.
        record = json.loads(raw.decode("utf-8", "replace"), parse_constant=str, parse_float=_number)
        event["encoding_error"] = "invalid_utf8"
        return record


_APP_START = b'\t{"time":"'


def _runtime_record(raw: bytes, event: dict) -> Any:
    try:
        return _parse(raw, event)
    except json.JSONDecodeError:
        # Only recover a torn AppendHandler frame. Valid old JSON (including
        # tabs) is parsed above, and unrelated diagnostic text stays intact.
        first = raw.find(b"\t", 1)
        if not raw.startswith(_APP_START[:first if first >= 0 else len(raw)]):
            raise
        start = raw.rfind(b"\t")
        if start > 0 and raw.startswith(_APP_START, start):
            try:
                record = _parse(raw[start:], event)
            except json.JSONDecodeError:
                if raw.endswith(b"\n"):
                    raise
            else:
                event["incomplete_appends"] = raw.count(b"\t", 0, start)
                event["offset"] += start
                return record
        if raw.endswith(b"\n") or not raw.startswith(_APP_START[:len(raw) - start], start):
            raise
        # A rotated file can end in a fragment. Never archive its contents
        # as free text because redaction cannot rely on complete fields.
        event["incomplete_appends"] = raw.count(b"\t")
        return {"event": "incomplete_append"}


def event_line(endpoint: str, source: str, filename: str, offset: int, raw: bytes) -> bytes:
    """The same envelope is used for current and imported producer logs."""
    event = {"schema": 1, "endpoint": endpoint, "source": source, "file": filename, "offset": offset}
    try:
        record = _runtime_record(raw, event) if source == "runtime" and raw.startswith(b"\t") else _parse(raw, event)
        if not isinstance(record, dict):
            raise ValueError("Not a structured log")
        record = redact(record)
    except (ValueError, UnicodeError, RecursionError):
        record = {"event": "unstructured_log", "message": _scrub(raw.rstrip(b"\r\n").decode("utf-8", "backslashreplace"))}
    event["record"] = record
    return (json.dumps(event, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")
