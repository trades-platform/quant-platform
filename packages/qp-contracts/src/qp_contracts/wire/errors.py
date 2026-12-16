"""Shared strict wire error codes and exceptions (doc/02 §7)."""

from __future__ import annotations

from enum import StrEnum


class WireCode(StrEnum):
    E_BAD_FRAME = "E_BAD_FRAME"
    E_FRAME_TOO_LARGE = "E_FRAME_TOO_LARGE"
    E_PROTOCOL = "E_PROTOCOL"


class WireError(Exception):
    """Raised on unrecoverable wire framing or strict prescan errors."""

    def __init__(self, code: WireCode, detail: str) -> None:
        super().__init__(f"{code.value}: {detail}")
        self.code: WireCode = code
        self.detail: str = detail
