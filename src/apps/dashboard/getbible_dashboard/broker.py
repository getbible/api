"""Bounded typed management RPC; the dashboard never executes shell commands."""

import json
import secrets
import socket
import time


class BrokerError(Exception):
    def __init__(self, message, code="broker_unavailable"):
        super().__init__(message)
        self.code = code


class BrokerClient:
    def __init__(self, path, timeout=10):
        self.path = path
        self.timeout = timeout

    def call(self, method, params=None):
        if method not in {"release", "capacity", "upgrades", "state", "operations", "submit", "job", "jobs", "endpoints", "storage", "translations"}:
            raise BrokerError("Unsupported management request", "invalid_method")
        request_id = secrets.token_hex(16)
        encoded = json.dumps({"id": request_id, "method": method, "params": params or {}},
                             separators=(",", ":")).encode() + b"\n"
        maximum = 2 * 1024 * 1024 if method == "submit" else 16384
        if len(encoded) > maximum:
            raise BrokerError("Management request is too large", "invalid_request")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                inspection = method in {"state", "release"}
                timeout = min(self.timeout, 1) if inspection else max(self.timeout, 50) if method == "upgrades" else self.timeout
                limit = 8192 if inspection else 4 * 1024 * 1024
                deadline = time.monotonic() + timeout
                connection.settimeout(timeout)
                connection.connect(self.path)
                connection.sendall(encoded)
                response = bytearray()
                while len(response) <= limit and not response.endswith(b"\n"):
                    # An idle timeout alone would let a trickling reply pin a
                    # readiness check. Bound the entire read, including chunks.
                    connection.settimeout(max(0, deadline - time.monotonic()))
                    chunk = connection.recv(min(65536, limit + 1 - len(response)))
                    if not chunk:
                        break
                    response.extend(chunk)
            if len(response) > limit or not response.endswith(b"\n"):
                raise BrokerError("Invalid management response")
            data = json.loads(response)
            if not isinstance(data, dict) or data.get("id") != request_id:
                raise BrokerError("Invalid management response")
            if "error" in data:
                error = data["error"]
                if not isinstance(error, dict):
                    raise BrokerError("Invalid management response")
                raise BrokerError(str(error.get("message", "Management request failed")),
                                  str(error.get("code", "operation_failed")))
            return data["result"]
        except (OSError, ValueError, KeyError, TypeError):
            raise BrokerError("The management service is unavailable") from None
