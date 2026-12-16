"""qp-ctl/1 error codes and WireError mapping (doc/02 §9)."""

from __future__ import annotations

from enum import StrEnum

from qp_contracts.wire.errors import WireCode


class CtlCode(StrEnum):
    E_PROTOCOL = "E_PROTOCOL"
    E_BAD_FRAME = "E_BAD_FRAME"
    E_FRAME_TOO_LARGE = "E_FRAME_TOO_LARGE"
    E_MISMATCH = "E_MISMATCH"
    E_STALE_CONTEXT = "E_STALE_CONTEXT"
    E_UNSUPPORTED = "E_UNSUPPORTED"
    E_INVALID_PARAMS = "E_INVALID_PARAMS"
    E_SCOPE = "E_SCOPE"
    E_CONFLICT = "E_CONFLICT"
    E_STALE = "E_STALE"
    E_NOT_FOUND = "E_NOT_FOUND"
    E_BUSY = "E_BUSY"
    E_STOPPING = "E_STOPPING"
    E_RATE = "E_RATE"
    E_BACKPRESSURE = "E_BACKPRESSURE"
    E_INTERNAL = "E_INTERNAL"
    E_NORMAL = "E_NORMAL"


_WIRE_TO_CTL: dict[WireCode, CtlCode] = {
    WireCode.E_BAD_FRAME: CtlCode.E_BAD_FRAME,
    WireCode.E_FRAME_TOO_LARGE: CtlCode.E_FRAME_TOO_LARGE,
    WireCode.E_PROTOCOL: CtlCode.E_PROTOCOL,
}


def from_wire_code(code: WireCode) -> CtlCode:
    return _WIRE_TO_CTL[code]
