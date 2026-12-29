"""Resolve the isolated encoder for this exact management release and Python ABI."""

from pathlib import Path
import re
import sys


REQUIREMENTS = Path(__file__).resolve().parents[1] / "requirements.txt"


def locked_version(path: Path) -> str:
    lines = path.read_text(encoding="utf-8").splitlines()
    pins = [line.split()[0] for line in lines if re.match(r"^\s*pyarrow\b", line, re.I)]
    if len(pins) != 1 or not re.fullmatch(r"pyarrow==[0-9]+\.[0-9]+\.[0-9]+", pins[0]):
        raise ValueError(f"Expected one exact PyArrow version in {path}")
    return pins[0].removeprefix("pyarrow==")


VERSION = locked_version(REQUIREMENTS)
ROOT = Path("/usr/lib/getbible-logs") / ("pyarrow-" + VERSION)
TARGET = ROOT / sys.implementation.cache_tag
