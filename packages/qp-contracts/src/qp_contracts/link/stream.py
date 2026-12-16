"""Stdlib asyncio stream adapter for qp-link/1 (doc/02 §8)."""

from __future__ import annotations

import asyncio
import struct
from collections.abc import Awaitable, Callable

from qp_contracts.link.connection import LinkConnection, LinkEvent
from qp_contracts.link.errors import FrameError, LinkCode
from qp_contracts.wire.frame import MAX_FRAME_BYTES

_HDR = struct.Struct(">I")


async def read_body(reader: asyncio.StreamReader, max_frame_bytes: int = MAX_FRAME_BYTES) -> bytes | None:
    """Read one length-prefixed frame body; returns None on clean EOF at frame boundary."""
    try:
        hdr = await reader.readexactly(4)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise FrameError(LinkCode.E_BAD_FRAME, "truncated frame header at EOF") from exc

    body_len: int = _HDR.unpack(hdr)[0]
    if body_len == 0:
        raise FrameError(LinkCode.E_BAD_FRAME, "zero-length frame")
    if body_len > max_frame_bytes:
        raise FrameError(LinkCode.E_FRAME_TOO_LARGE, f"frame length {body_len} > {max_frame_bytes}")

    try:
        return await reader.readexactly(body_len)
    except asyncio.IncompleteReadError as exc:
        raise FrameError(LinkCode.E_BAD_FRAME, "truncated frame body at EOF") from exc


async def pump(
    conn: LinkConnection,
    streams: tuple[asyncio.StreamReader, asyncio.StreamWriter],
    *,
    clock: Callable[[], int],
    on_event: Callable[[LinkEvent], Awaitable[None]],
    tick_s: float = 0.25,
) -> None:
    """Drive a LinkConnection over an asyncio (StreamReader, StreamWriter) pair."""
    reader, writer = streams
    while conn.state != "CLOSED":
        out = conn.data_to_send()
        if out:
            writer.write(out)
            await writer.drain()
        try:
            chunk = await asyncio.wait_for(reader.read(65536), timeout=tick_s)
        except TimeoutError:
            for ev in conn.tick(now_us=clock()):
                await on_event(ev)
            continue
        if not chunk:
            for ev in conn.receive_eof(now_us=clock()):
                await on_event(ev)
            break
        for ev in conn.receive_data(chunk, now_us=clock()):
            await on_event(ev)

    tail = conn.data_to_send()
    if tail:
        writer.write(tail)
        await writer.drain()
