"""Append-only JSON transport spools for asynchronous RustFS delivery."""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any

# Fields copied from a LogRecord's extra attributes when present.
EXTRA_FIELDS = (
    "event", "request_id", "method", "path", "query", "status", "duration_ms", "remote_addr",
    "token", "user_agent", "response_bytes", "operation", "version", "translation", "reference",
    "references", "verses", "search", "criteria", "kind", "total", "returned", "expensive",
    "cache_stale", "error_type", "problem", "dropped",
    "auth_state", "worker_pid", "in_flight", "source_generation", "resident_bytes_estimate",
    "books", "matched_books", "referrer", "endpoint_kind",
    "mcp_method", "mcp_tool", "mcp_client_name", "mcp_client_version", "mcp_outcome",
    "mcp_resource", "mcp_prompt", "upstream_service", "upstream_api_version", "upstream_operation",
)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in EXTRA_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class ShortWriteError(OSError):
    """A runtime log append stopped before the record terminator."""


class AppendHandler(logging.Handler):
    """One append per event. Idle workers never hold rotated segments open."""

    def __init__(self, path: str):
        super().__init__()
        self.path = os.path.abspath(path)
        self._warn_after = 0.0

    def handle(self, record: logging.LogRecord) -> bool | logging.LogRecord:
        # Handler.handle serializes access to a shared stream. Each call here
        # owns its descriptor and issues one O_APPEND write, just as separate
        # Gunicorn processes do. A stalled write must not queue other threads.
        accepted = self.filter(record)
        if accepted:
            self.emit(accepted if isinstance(accepted, logging.LogRecord) else record)
        return accepted

    def emit(self, record: logging.LogRecord) -> None:
        try:
            # A leading tab is valid JSON whitespace and never occurs literally
            # inside our compact JSON. It lets the shipper find a fresh record
            # even when a previous worker left an unterminated prefix.
            data = f"\t{self.format(record)}\n".encode("utf-8", "backslashreplace")
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o640)
            try:
                # O_APPEND protects just one write. Retrying a suffix can
                # corrupt the next worker's record or expose part of a secret.
                if os.write(fd, data) != len(data):
                    raise ShortWriteError
            finally:
                os.close(fd)
        except Exception as exc:
            # Logging runs inside the response hook. Even a late close error
            # must not fail it. Handler.handleError dumps the original record.
            record._spool_failed = True
            now = time.monotonic()
            with self.lock:
                if now < self._warn_after:
                    return
                self._warn_after = now + 60
            try:
                sys.stderr.write(f"getBible log append failed ({type(exc).__name__}). Check spool storage.\n")
            except (OSError, ValueError, AttributeError):
                pass


def configure_logging(name: str, level: str, path: str = "") -> logging.Logger:
    """Append JSON for asynchronous collection; reopen after spool rotation.

    Warnings also reach journald as an emergency diagnostic channel when the
    log filesystem is unavailable. Remote uploads never run in a worker.
    """
    logger = logging.getLogger(name)
    for handler in tuple(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    formatter = JsonFormatter()
    if path:
        handler: logging.Handler = AppendHandler(path)
        handler.setFormatter(formatter)
        logger.addHandler(handler)
        stderr = logging.StreamHandler()
        stderr.setFormatter(formatter)
        stderr.setLevel(logging.WARNING)
        stderr.addFilter(lambda record: not getattr(record, "_spool_failed", False))
        logger.addHandler(stderr)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False
    return logger
