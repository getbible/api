"""Small, write-once S3 client. Only the shipper and explicit imports use it."""

from __future__ import annotations

import gzip
import hashlib
import io
import os
from pathlib import Path
import re
from typing import Mapping
from urllib.parse import urlsplit
import uuid


class DeliveryError(RuntimeError):
    """Safe to report. Never include HTTP bodies, request headers or credentials."""


def pack(data: bytes) -> bytes:
    """Recreate identical gzip streams after a restart, without host or timestamp metadata."""
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb", compresslevel=3, mtime=0) as stream:
        stream.write(data)
    return out.getvalue()


def _component(value: str) -> bool:
    return bool(re.fullmatch(r"[a-zA-Z0-9_.=-]+", value)) and value not in (".", "..")


def _credential(env: Mapping[str, str], name: str) -> str:
    direct, path = env.get(name, ""), env.get(name + "_FILE", "")
    if bool(direct) == bool(path):
        raise ValueError("Supply exactly one of " + name + " or " + name + "_FILE")
    if path:
        secret = Path(path)
        if not secret.is_absolute() or not secret.is_file():
            raise ValueError("Invalid secret file for " + name)
        with secret.open("r", encoding="utf-8") as stream:
            direct = stream.read(4097).rstrip("\r\n")
    if not re.fullmatch(r"[!-~]{1,4096}", direct):
        raise ValueError("Invalid secret for " + name)
    return direct


def _create_only(request, **_kwargs) -> None:
    # Older distribution botocore packages lack a modeled IfNoneMatch parameter.
    # Apply it to every PUT (including SDK retries) before SigV4 signs the headers.
    request.headers["If-None-Match"] = "*"


def _put_only(request, **_kwargs) -> None:
    # Even SDK region discovery on redirects must not issue HEAD/GET requests.
    if request.method != "PUT":
        raise DeliveryError("unexpected_method")


class RustFS:
    def __init__(self, s3, bucket: str, prefix: str):
        self.s3, self.bucket, self.prefix = s3, bucket, prefix
        s3.meta.events.register("before-sign.s3.PutObject", _create_only)
        s3.meta.events.register("before-send.s3", _put_only)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> RustFS:
        if env is None:
            env = os.environ

        def setting(name: str, default: str = "") -> str:
            return env.get("GETBIBLE_RUSTFS_" + name) or default

        endpoint = setting("ENDPOINT")
        address = urlsplit(endpoint)
        allow_http = setting("ALLOW_HTTP", "false")
        if (allow_http not in ("true", "false") or not address.hostname
                or address.scheme not in (("https", "http") if allow_http == "true" else ("https",))
                or address.username is not None or address.password is not None
                or address.path not in ("", "/") or address.query or address.fragment
                or not re.fullmatch(r"https?://[a-zA-Z0-9.\[\]:_-]+/?", endpoint)
                or address.port == 0):
            raise ValueError("Invalid RustFS endpoint. Use HTTPS and a hostname without credentials or a path")
        bucket, region = setting("BUCKET"), setting("REGION", "us-east-1")
        if (not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket)
                or ".." in bucket or not re.fullmatch(r"[a-z0-9-]{1,64}", region)):
            raise ValueError("Invalid RustFS bucket or region")
        source, prefix = setting("SOURCE_ID"), setting("PREFIX", "getbible").strip("/")
        if (not _component(source) or not all(map(_component, prefix.split("/")))
                or len(source) > 128 or len(prefix) > 256):
            raise ValueError("Invalid RustFS source ID or prefix")
        ca = setting("CA_FILE")
        if ca and not (Path(ca).is_absolute() and Path(ca).is_file()):
            raise ValueError("Invalid RustFS CA file")
        access = _credential(env, "GETBIBLE_RUSTFS_ACCESS_KEY")
        secret = _credential(env, "GETBIBLE_RUSTFS_SECRET_KEY")
        import boto3
        from botocore.config import Config

        # Request a normal signed, fixed-length body even with new SDK defaults.
        options = {}
        if "request_checksum_calculation" in Config.OPTION_DEFAULTS:
            options["request_checksum_calculation"] = "when_required"
        config = Config(signature_version="s3v4", s3={"addressing_style": "path",
                        "payload_signing_enabled": True}, connect_timeout=3, read_timeout=10,
                        retries={"max_attempts": 1, "mode": "standard"}, **options)
        client = boto3.client("s3", endpoint_url=endpoint.rstrip("/"), region_name=region,
                              aws_access_key_id=access, aws_secret_access_key=secret,
                              verify=ca or True, config=config)
        return cls(client, bucket, prefix + "/" + source)

    def put_once(self, key: str, data: bytes, *, allow_duplicate: bool = True) -> str:
        """Accept only successful PUT or a duplicate of this exact content-addressed key."""
        suffix = ".ndjson.gz"
        if not key.endswith(suffix) or not all(map(_component, key.split("/"))):
            raise ValueError("Invalid object key")
        digest = hashlib.sha256(data).hexdigest()
        qualified = f"{self.prefix}/{key.removesuffix(suffix)}-{digest}{suffix}"
        if len(qualified.encode()) > 1024:
            raise ValueError("Object key too long")
        try:
            response = self.s3.put_object(Bucket=self.bucket, Key=qualified, Body=data,
                                          ContentType="application/x-ndjson", ContentEncoding="gzip",
                                          Metadata={"sha256": digest})
        except Exception as exc:
            # A previous attempt might have committed before the connection failed.
            # A different body would have a different key. 409s and timeouts retry.
            # A generic HTTP 412 from an intermediary is not an S3 acknowledgement.
            error = getattr(exc, "response", None) or {}
            status = error.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if not (allow_duplicate and status == 412 and error.get("Error", {}).get("Code") == "PreconditionFailed"):
                raise DeliveryError("put_failed" + (f"_{status}" if isinstance(status, int) else "")) from None
        else:
            if response.get("ResponseMetadata", {}).get("HTTPStatusCode") not in (200, 201, 204):
                raise DeliveryError("put_unacknowledged")
        return qualified

    def probe(self) -> str:
        """Exercise a fresh conditional write, without any read, list or delete."""
        data = pack(b'{"schema":1,"event":"getbible_probe"}\n')
        return self.put_once(f"_probe/{uuid.uuid4().hex}.ndjson.gz", data, allow_duplicate=False)
