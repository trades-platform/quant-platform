"""qp-link/1 error codes and WireError mapping (doc/02 §8)."""

from __future__ import annotations

from enum import StrEnum

from qp_contracts.wire.errors import WireCode


class LinkCode(StrEnum):
    E_NOT_LEASE_HOLDER = "E_NOT_LEASE_HOLDER"
    E_LEASE_HELD = "E_LEASE_HELD"
    E_FENCED = "E_FENCED"
    E_UNREGISTERED = "E_UNREGISTERED"
    E_NOT_READY = "E_NOT_READY"
    E_PAUSED = "E_PAUSED"
    E_CONFLICT = "E_CONFLICT"
    E_STALE_TARGET = "E_STALE_TARGET"
    E_TTL_EXPIRED = "E_TTL_EXPIRED"
    E_TTL_INVALID = "E_TTL_INVALID"
    E_STALE_SIGNAL = "E_STALE_SIGNAL"
    E_INVALID_TARGET = "E_INVALID_TARGET"
    E_UNKNOWN_BOOK = "E_UNKNOWN_BOOK"
    E_UNSUPPORTED = "E_UNSUPPORTED"
    E_RATE = "E_RATE"
    # Frame / session level
    E_BAD_FRAME = "E_BAD_FRAME"
    E_FRAME_TOO_LARGE = "E_FRAME_TOO_LARGE"
    E_PROTOCOL = "E_PROTOCOL"
    E_HB_TIMEOUT = "E_HB_TIMEOUT"
    E_BACKPRESSURE = "E_BACKPRESSURE"
    E_SHUTDOWN = "E_SHUTDOWN"
    E_NORMAL = "E_NORMAL"


_WIRE_TO_LINK: dict[WireCode, LinkCode] = {
    WireCode.E_BAD_FRAME: LinkCode.E_BAD_FRAME,
    WireCode.E_FRAME_TOO_LARGE: LinkCode.E_FRAME_TOO_LARGE,
    WireCode.E_PROTOCOL: LinkCode.E_PROTOCOL,
}


def from_wire_code(code: WireCode) -> LinkCode:
    return _WIRE_TO_LINK[code]


class FrameError(Exception):
    def __init__(self, code: LinkCode, detail: str) -> None:
        super().__init__(f"{code.value}: {detail}")
        self.code: LinkCode = code
        self.detail: str = detail
