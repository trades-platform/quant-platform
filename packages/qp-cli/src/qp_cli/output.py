"""Console output helpers (ruff T20 forbids print; results are JSON lines on stdout, notes on stderr)."""

from __future__ import annotations

import sys
from typing import Any

import msgspec

_JSON = msgspec.json.Encoder(order="sorted")


def emit(obj: Any) -> None:
    """Write one JSON document (msgspec Structs, dicts, lists) as a single stdout line."""
    sys.stdout.write(_JSON.encode(obj).decode("utf-8") + "\n")
    sys.stdout.flush()


def note(msg: str) -> None:
    sys.stderr.write(msg.rstrip("\n") + "\n")
    sys.stderr.flush()
