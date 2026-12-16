"""Length-prefixed Envelope framing and incremental FrameDecoder (doc/02 §7)."""

from __future__ import annotations

import struct
from typing import Literal

import msgspec

from qp_contracts.ids import Int64, PosI64
from qp_contracts.model.base import QpStruct
from qp_contracts.wire.errors import WireCode, WireError
from qp_contracts.wire.prescan import MAX_DEPTH
from qp_contracts.wire.prescan import check as prescan_check

MAX_FRAME_BYTES: int = 4 * 1024 * 1024  # 4 MiB body length
_HEADER_STRUCT = struct.Struct(">I")


class Envelope(QpStruct, frozen=True, kw_only=True):
    """Wire envelope shared by qp-link/1 and qp-ctl/1 (exact field order: v, t, id, ts_us, p)."""

    v: Literal[1]
    t: str
    id: PosI64 | None = None
    ts_us: Int64
    p: msgspec.Raw


class _EnvelopeProbe(QpStruct, frozen=True, kw_only=True):
    v: int
    t: str
    id: PosI64 | None = None
    ts_us: Int64
    p: msgspec.Raw


_MSGPACK_ENC = msgspec.msgpack.Encoder()
_PROBE_DEC = msgspec.msgpack.Decoder(_EnvelopeProbe)


def encode_frame(
    t: str,
    payload: QpStruct,
    *,
    ts_us: int,
    frame_id: int | None = None,
    max_frame_bytes: int = MAX_FRAME_BYTES,
) -> bytes:
    """Encode payload inside a v=1 Envelope with a 4-byte big-endian body length header."""
    payload_bytes = _MSGPACK_ENC.encode(payload)
    env = Envelope(v=1, t=t, id=frame_id, ts_us=ts_us, p=msgspec.Raw(payload_bytes))
    body = _MSGPACK_ENC.encode(env)
    if len(body) > max_frame_bytes:
        raise WireError(WireCode.E_FRAME_TOO_LARGE, f"encoded frame {len(body)} > {max_frame_bytes}")
    return _HEADER_STRUCT.pack(len(body)) + body


def decode_envelope(body: bytes, *, max_depth: int = MAX_DEPTH) -> Envelope:
    """Strictly prescan and decode a raw msgpack body into a v=1 Envelope."""
    prescan_check(body, max_depth=max_depth)
    try:
        probe = _PROBE_DEC.decode(body)
    except (msgspec.DecodeError, msgspec.ValidationError) as exc:
        raise WireError(WireCode.E_BAD_FRAME, f"invalid envelope: {exc}") from exc
    if probe.v != 1:
        raise WireError(WireCode.E_PROTOCOL, f"unsupported envelope version: {probe.v}")
    return Envelope(v=1, t=probe.t, id=probe.id, ts_us=probe.ts_us, p=probe.p)


class FrameDecoder:
    """Incremental 4B big-endian length-prefixed decoder (rejects oversize headers before buffering body)."""

    __slots__ = ("_buf", "_expected_len", "_max_frame_bytes")

    def __init__(self, max_frame_bytes: int = MAX_FRAME_BYTES) -> None:
        if max_frame_bytes < 1:
            raise ValueError("max_frame_bytes must be >= 1")
        self._max_frame_bytes = max_frame_bytes
        self._buf = bytearray()
        self._expected_len: int | None = None

    @property
    def buffered_bytes(self) -> int:
        return len(self._buf)

    def feed(self, data: bytes) -> list[bytes]:
        frames: list[bytes] = []
        offset = 0
        total = len(data)
        while offset < total:
            if self._expected_len is None:
                need = 4 - len(self._buf)
                take = min(need, total - offset)
                self._buf.extend(data[offset : offset + take])
                offset += take
                if len(self._buf) < 4:
                    break
                body_len: int = _HEADER_STRUCT.unpack_from(self._buf, 0)[0]
                self._buf.clear()
                if body_len == 0:
                    raise WireError(WireCode.E_BAD_FRAME, "zero-length frame")
                if body_len > self._max_frame_bytes:
                    raise WireError(
                        WireCode.E_FRAME_TOO_LARGE,
                        f"frame length {body_len} exceeds limit {self._max_frame_bytes}",
                    )
                self._expected_len = body_len
            else:
                need = self._expected_len - len(self._buf)
                take = min(need, total - offset)
                self._buf.extend(data[offset : offset + take])
                offset += take
                if len(self._buf) == self._expected_len:
                    frames.append(bytes(self._buf))
                    self._buf.clear()
                    self._expected_len = None
        return frames
