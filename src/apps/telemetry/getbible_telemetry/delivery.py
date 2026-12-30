"""Persist the exact body of an unconfirmed conditional PUT across upgrades."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat

from .parquet import encode


def sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def stage(path: Path, data: bytes) -> dict:
    """One writer per state directory. Make bytes durable before publishing a receipt."""
    if not path.parent.exists():
        path.parent.mkdir(mode=0o700)
        sync_directory(path.parent.parent)
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    sync_directory(path.parent)
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def load_staged(path: Path, payload: dict) -> bytes:
    """A changed or missing payload must never be regenerated after a possible PUT."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise ValueError("Missing pending upload") from None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not isinstance(payload, dict)
                or info.st_size != payload.get("size")):
            raise ValueError("Invalid pending upload")
        data = stream.read(info.st_size + 1)
    if len(data) != info.st_size or hashlib.sha256(data).hexdigest() != payload.get("sha256"):
        raise ValueError("Changed pending upload")
    return data


def discard(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return
    sync_directory(path.parent)


def destination(client) -> str:
    """Bind pending sends to the endpoint, bucket and producer prefix, never credentials."""
    meta = getattr(getattr(client, "s3", None), "meta", None)
    fields = (getattr(meta, "endpoint_url", ""), getattr(client, "bucket", ""), client.prefix)
    return hashlib.sha256("\0".join(fields).encode()).hexdigest()


def checkpoint_checksum(receipt):
    # Bind the local cursor and byte boundaries to the staged content. A torn
    # or edited checkpoint must never skip an hour or send a partial Parquet.
    fields = {k: v for k, v in receipt.items() if k != "checksum"}
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def stage_parts(path, batch, client, name, **details):
    """One local file per source range. Each UTC hour gets an independent PUT."""
    source = client.prefix.rsplit("/", 1)[-1]
    body = bytearray()
    layout = []
    for folder, lines in batch.groups.items():
        body.extend(encode(lines, source, f"{folder}/{name}"))
        layout.append([folder, len(body)])
    receipt = dict(key=name, payload=stage(path, body), parts=layout, sent=0, **details)
    receipt["checksum"] = checkpoint_checksum(receipt)
    return receipt, body


def pending_parts(receipt, body, save):
    """Resume with exact bytes. Advance only when the caller returns from a successful PUT."""
    if receipt.get("checksum") != checkpoint_checksum(receipt):
        raise ValueError("Changed partition checkpoint")
    parts, sent = receipt["parts"], receipt["sent"]
    if not 0 <= sent < len(parts) or parts[-1][1] != len(body):
        raise ValueError("Invalid partition checkpoint")
    for index in range(sent, len(parts)):
        folder, end = parts[index]
        start = parts[index - 1][1] if index else 0
        yield f"{folder}/{receipt['key']}", bytes(memoryview(body)[start:end])
        # The caller commits the last acknowledgement with the source cursor.
        if index + 1 < len(parts):
            receipt["sent"] = index + 1
            receipt["checksum"] = checkpoint_checksum(receipt)
            save()
