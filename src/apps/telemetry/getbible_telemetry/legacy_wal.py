"""Check the sealed 3.x WAL against its original index before SQLite recovery.

SQLite can rebuild a readable, older snapshot by silently stopping at the
first damaged frame. Validate the original evidence before opening SQLite.
See sqlite.org/fileformat2.html#walformat and sqlite.org/walformat.html.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import stat
import struct


_NATIVE = struct.Struct("=II")
_BIG = struct.Struct(">II")
_LITTLE = struct.Struct("<II")
_VERSION = 3007000


def _checksum(data, words, previous=(0, 0)):
    # SQLite WAL checksum, including both halves of each input word pair.
    first, second = previous
    for a, b in words.iter_unpack(data):
        first = (first + a + second) & 0xffffffff
        second = (second + b + first) & 0xffffffff
    return first, second


def _open(path):
    file = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
    if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
        file.close()
        raise RuntimeError("Expected a regular legacy sidecar")
    return file


@dataclass(frozen=True)
class Index:
    frames: int
    pages: int
    page_size: int
    big_endian: int
    salts: bytes
    checksum: tuple[int, int]


def read_index(path: Path) -> Index:
    # The two headers use native byte order, except for the raw WAL salts.
    # Read marks, lock bytes and the checkpoint cursor may change on recovery.
    with _open(path) as source:
        data = source.read(136)
    if (len(data) != 136 or data[:48] != data[48:96]
            or _checksum(data[:40], _NATIVE) != _NATIVE.unpack_from(data, 40)):
        raise RuntimeError("Inconsistent legacy WAL index headers")
    version, _, _, initialized, big, size, frames, pages = struct.unpack_from("=IIIBBHII", data)
    if (version != _VERSION or initialized != 1 or big not in (0, 1)
            or struct.unpack_from("=I", data, 96)[0] > frames):
        raise RuntimeError("Invalid legacy WAL index")
    return Index(frames, pages, 65536 if size == 1 else size, big, data[32:40], _NATIVE.unpack_from(data, 24))


def validate(wal: Path, shm: Path, nonempty: bool, progress) -> Index | None:
    if not nonempty:
        if shm.exists() and shm.stat().st_size and read_index(shm).frames:
            raise RuntimeError("Legacy WAL missing committed frames")
        return None
    index = read_index(shm)
    with _open(wal) as source:
        header = source.read(32)
        if len(header) != 32:
            raise RuntimeError("Truncated legacy WAL header")
        magic, version, size = struct.unpack_from(">III", header)
        words = _BIG if index.big_endian else _LITTLE
        running = _checksum(header[:24], words)
        if (magic != 0x377f0682 + index.big_endian or version != _VERSION
                or not 512 <= size <= 65536 or size & (size - 1)
                or size != index.page_size or header[16:24] != index.salts
                or running != _BIG.unpack_from(header, 24)):
            raise RuntimeError("Legacy WAL and index headers disagree")
        frame_size = 24 + size
        if os.fstat(source.fileno()).st_size < 32 + index.frames * frame_size:
            raise RuntimeError("Truncated committed legacy WAL")
        frame_number = committed = 0
        while frame := source.read(frame_size):
            progress(len(frame))
            # WAL reuse can leave stale frames beyond the last commit. Like
            # SQLite, stop at the first invalid frame and ignore uncommitted
            # tail bytes. Neither an earlier nor a later commit is acceptable.
            if len(frame) < frame_size or frame[8:16] != index.salts:
                break
            page, pages = _BIG.unpack_from(frame)
            running = _checksum(memoryview(frame)[24:], words, _checksum(frame[:8], words, running))
            if not page or running != _BIG.unpack_from(frame, 16):
                break
            frame_number += 1
            if pages:
                committed = frame_number
                if committed == index.frames and (pages != index.pages or running != index.checksum):
                    raise RuntimeError("Legacy WAL commit differs from the original index")
        if committed != index.frames:
            raise RuntimeError("Legacy WAL committed prefix differs from the original index")
    return index
