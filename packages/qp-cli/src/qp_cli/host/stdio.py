"""Inherited-stdio isolation for the qp-link/1 protocol channel (doc/01 §4.2 step 2, doc/02 §8.1).

The qp-exec parent speaks qp-link/1 over our inherited binary stdin/stdout. Before any dependency is imported we
duplicate both descriptors into private protocol handles, point fd 0 at the null device and fd 1 at the log
(or stderr), so a stray `print` or an import side effect in a third-party package can never corrupt a frame.

Under `tools/qp_boot.py` the isolation already happened before any site-packages work; qp_boot hands the private
descriptors over with `adopt()` and `isolate_stdio` then returns them without duplicating anything again.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class ProtocolPipes:
    rx_fd: int
    tx_fd: int


_ADOPTED: ProtocolPipes | None = None


def adopt(rx_fd: int, tx_fd: int) -> None:
    """Record protocol descriptors isolated by the launcher (qp_boot); `isolate_stdio` will return them as-is."""
    global _ADOPTED
    _ADOPTED = ProtocolPipes(rx_fd, tx_fd)


def _binary(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        msvcrt.setmode(fd, os.O_BINARY)


def isolate_stdio(log_path: Path | None = None) -> ProtocolPipes:
    """Move the protocol pipe off fds 0/1; returns the private (non-inheritable) protocol descriptors."""
    if _ADOPTED is not None:
        return _ADOPTED
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.flush()
    rx = os.dup(0)
    tx = os.dup(1)
    os.set_inheritable(rx, False)
    os.set_inheritable(tx, False)
    _binary(rx)
    _binary(tx)
    null = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(null, 0)
    finally:
        os.close(null)
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        out = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
    else:
        out = os.dup(2)
    try:
        os.dup2(out, 1)
    finally:
        os.close(out)
    return ProtocolPipes(rx, tx)
