"""Iterative, table-driven strict msgpack prescanner (doc/02 §7).

Rejects: depth > max_depth (default 32), non-string map keys, duplicate map keys,
float32/float64, bin, ext, 0xC1, uint64 > INT64_MAX, invalid UTF-8, ASCII control
characters (U+0000..U+001F, U+007F), truncated inputs, and trailing bytes.
"""

from __future__ import annotations

import struct
from collections.abc import Callable
from dataclasses import dataclass

from qp_contracts.ids import INT64_MAX
from qp_contracts.wire.errors import WireCode, WireError

MAX_DEPTH: int = 32


@dataclass(slots=True)
class _ContainerFrame:
    is_map: bool
    remaining: int
    expect_key: bool
    seen_keys: set[str] | None


@dataclass(slots=True)
class _ScanState:
    buf: bytes
    pos: int
    end: int
    max_depth: int
    stack: list[_ContainerFrame]


def _fail(detail: str) -> WireError:
    return WireError(WireCode.E_BAD_FRAME, detail)


def _need(st: _ScanState, n: int) -> None:
    if st.pos + n > st.end:
        raise _fail("truncated msgpack payload")


def _read_u8(st: _ScanState) -> int:
    _need(st, 1)
    val = st.buf[st.pos]
    st.pos += 1
    return val


def _read_u16(st: _ScanState) -> int:
    _need(st, 2)
    val: int = struct.unpack_from(">H", st.buf, st.pos)[0]
    st.pos += 2
    return val


def _read_u32(st: _ScanState) -> int:
    _need(st, 4)
    val: int = struct.unpack_from(">I", st.buf, st.pos)[0]
    st.pos += 4
    return val


def _read_u64(st: _ScanState) -> int:
    _need(st, 8)
    val: int = struct.unpack_from(">Q", st.buf, st.pos)[0]
    st.pos += 8
    return val


def _expect_not_map_key(st: _ScanState) -> None:
    if st.stack and st.stack[-1].expect_key:
        raise _fail("map key must be a string")


def _consume_value_slot(st: _ScanState) -> None:
    while st.stack:
        top = st.stack[-1]
        if top.is_map:
            top.remaining -= 1
            if top.remaining == 0:
                st.stack.pop()
                continue
            top.expect_key = True
            return
        top.remaining -= 1
        if top.remaining == 0:
            st.stack.pop()
            continue
        return


def _scan_str_bytes(st: _ScanState, length: int) -> None:
    _need(st, length)
    raw = st.buf[st.pos : st.pos + length]
    st.pos += length
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _fail("invalid UTF-8 string") from exc
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        raise _fail("control character forbidden in string")

    if st.stack and st.stack[-1].expect_key:
        top = st.stack[-1]
        if top.seen_keys is None:
            raise _fail("internal map key state missing")
        if text in top.seen_keys:
            raise _fail(f"duplicate map key: {text!r}")
        top.seen_keys.add(text)
        top.expect_key = False
        return
    _consume_value_slot(st)


def _push_container(st: _ScanState, *, is_map: bool, count: int) -> None:
    _expect_not_map_key(st)
    if len(st.stack) + 1 > st.max_depth:
        raise _fail(f"nesting depth exceeds {st.max_depth}")
    if count == 0:
        _consume_value_slot(st)
        return
    st.stack.append(
        _ContainerFrame(
            is_map=is_map,
            remaining=count,
            expect_key=is_map,
            seen_keys=set() if is_map else None,
        )
    )


def _h_scalar_0(st: _ScanState, _b: int) -> None:
    _expect_not_map_key(st)
    _consume_value_slot(st)


def _h_skip(n: int) -> Callable[[_ScanState, int], None]:
    def _handler(st: _ScanState, _b: int) -> None:
        _expect_not_map_key(st)
        _need(st, n)
        st.pos += n
        _consume_value_slot(st)

    return _handler


def _h_uint64(st: _ScanState, _b: int) -> None:
    _expect_not_map_key(st)
    val = _read_u64(st)
    if val > INT64_MAX:
        raise _fail("uint64 exceeds int64 range")
    _consume_value_slot(st)


def _h_fixstr(st: _ScanState, b: int) -> None:
    _scan_str_bytes(st, b & 0x1F)


def _h_str8(st: _ScanState, _b: int) -> None:
    _scan_str_bytes(st, _read_u8(st))


def _h_str16(st: _ScanState, _b: int) -> None:
    _scan_str_bytes(st, _read_u16(st))


def _h_str32(st: _ScanState, _b: int) -> None:
    _scan_str_bytes(st, _read_u32(st))


def _h_fixarray(st: _ScanState, b: int) -> None:
    _push_container(st, is_map=False, count=b & 0x0F)


def _h_array16(st: _ScanState, _b: int) -> None:
    _push_container(st, is_map=False, count=_read_u16(st))


def _h_array32(st: _ScanState, _b: int) -> None:
    _push_container(st, is_map=False, count=_read_u32(st))


def _h_fixmap(st: _ScanState, b: int) -> None:
    _push_container(st, is_map=True, count=b & 0x0F)


def _h_map16(st: _ScanState, _b: int) -> None:
    _push_container(st, is_map=True, count=_read_u16(st))


def _h_map32(st: _ScanState, _b: int) -> None:
    _push_container(st, is_map=True, count=_read_u32(st))


def _h_forbidden(label: str) -> Callable[[_ScanState, int], None]:
    def _handler(_st: _ScanState, _b: int) -> None:
        raise _fail(f"forbidden msgpack type: {label}")

    return _handler


def _build_dispatch() -> tuple[Callable[[_ScanState, int], None], ...]:
    table: list[Callable[[_ScanState, int], None]] = [_h_forbidden("unknown")] * 256
    for i in range(0x00, 0x80):
        table[i] = _h_scalar_0
    for i in range(0x80, 0x90):
        table[i] = _h_fixmap
    for i in range(0x90, 0xA0):
        table[i] = _h_fixarray
    for i in range(0xA0, 0xC0):
        table[i] = _h_fixstr
    for i in range(0xE0, 0x100):
        table[i] = _h_scalar_0

    table[0xC0] = _h_scalar_0  # nil
    table[0xC1] = _h_forbidden("0xC1 unused")
    table[0xC2] = _h_scalar_0  # false
    table[0xC3] = _h_scalar_0  # true
    for b in (0xC4, 0xC5, 0xC6):
        table[b] = _h_forbidden("bin")
    for b in (0xC7, 0xC8, 0xC9, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8):
        table[b] = _h_forbidden("ext")
    table[0xCA] = _h_forbidden("float32")
    table[0xCB] = _h_forbidden("float64")

    table[0xCC] = _h_skip(1)  # uint8
    table[0xCD] = _h_skip(2)  # uint16
    table[0xCE] = _h_skip(4)  # uint32
    table[0xCF] = _h_uint64  # uint64 (must be <= INT64_MAX)
    table[0xD0] = _h_skip(1)  # int8
    table[0xD1] = _h_skip(2)  # int16
    table[0xD2] = _h_skip(4)  # int32
    table[0xD3] = _h_skip(8)  # int64

    table[0xD9] = _h_str8
    table[0xDA] = _h_str16
    table[0xDB] = _h_str32
    table[0xDC] = _h_array16
    table[0xDD] = _h_array32
    table[0xDE] = _h_map16
    table[0xDF] = _h_map32
    return tuple(table)


_DISPATCH = _build_dispatch()


def check(body: bytes, *, max_depth: int = MAX_DEPTH) -> None:
    """Strictly validate a msgpack frame body before typed msgspec decoding."""
    if not body:
        raise _fail("empty msgpack body")
    st = _ScanState(buf=body, pos=0, end=len(body), max_depth=max_depth, stack=[])
    first = _read_u8(st)
    _DISPATCH[first](st, first)
    while st.stack:
        if st.pos >= st.end:
            raise _fail("truncated container in msgpack payload")
        tag = _read_u8(st)
        _DISPATCH[tag](st, tag)
    if st.pos != st.end:
        raise _fail("trailing bytes after msgpack root value")
