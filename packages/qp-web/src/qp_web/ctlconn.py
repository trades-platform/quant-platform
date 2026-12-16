"""Asyncio transport around the sans-IO qp-ctl/1 client from qp_contracts.ctl."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass

import msgspec

from qp_contracts.ctl.client import (
    CtlClient,
    CtlClientEvent,
    CtlClosed,
    CtlConnected,
    CtlEventReceived,
    CtlRejected,
    CtlRequestMeta,
    CtlResponseReceived,
)
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.ctl.messages import CtlEvent, CtlResp, CtlWelcome


def now_us() -> int:
    return time.time_ns() // 1000


class CtlConnectError(Exception):
    """Handshake failed (refused, rejected, identity or protocol mismatch)."""


class CtlDisconnected(Exception):
    """The connection closed before the request got an answer (delivery state unknown for writes)."""


@dataclass(frozen=True, slots=True)
class CtlAnswer:
    resp: CtlResp
    ts_us: int | None


class CtlConn:
    """One qp-ctl/1 connection: handshake, request/response correlation, event fan-out and liveness tracking."""

    def __init__(
        self,
        *,
        client_name: str,
        expected_env: str,
        expected_execution_group: str,
        expected_db_id: str | None,
        capabilities: tuple[str, ...],
        on_event: Callable[[CtlEvent], None] | None = None,
        on_frame: Callable[[int], None] | None = None,
    ) -> None:
        self._client = CtlClient(
            client_name=client_name,
            expected_env=expected_env,
            expected_execution_group=expected_execution_group,
            expected_db_id=expected_db_id,
            capabilities=capabilities,
        )
        self._on_event = on_event
        self._on_frame = on_frame
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._pending: dict[int, asyncio.Future[CtlAnswer]] = {}
        self._pump: asyncio.Task[None] | None = None
        self.welcome: CtlWelcome | None = None
        self.closed = asyncio.Event()
        self.close_reason: str | None = None

    @property
    def capabilities(self) -> frozenset[str]:
        return self._client.capabilities

    @property
    def is_open(self) -> bool:
        return self.welcome is not None and not self.closed.is_set()

    async def connect(self, host: str, port: int, *, timeout_s: float = 3.0) -> CtlWelcome:
        try:
            self._reader, self._writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout_s)
        except (OSError, TimeoutError) as exc:
            raise CtlConnectError(f"connect failed: {exc}") from exc
        self._client.start(now_us=now_us())
        await self._flush()
        try:
            welcome = await asyncio.wait_for(self._await_welcome(), timeout_s)
        except TimeoutError as exc:
            await self.aclose("handshake timeout")
            raise CtlConnectError("handshake timeout") from exc
        self.welcome = welcome
        self._pump = asyncio.create_task(self._read_loop(), name="qp-web-ctl-pump")
        return welcome

    async def _await_welcome(self) -> CtlWelcome:
        assert self._reader is not None  # noqa: S101 - set by connect()
        while True:
            data = await self._reader.read(65536)
            if not data:
                raise CtlConnectError("connection closed during handshake")
            for ev in self._client.receive_data(data, now_us=now_us()):
                if isinstance(ev, CtlConnected):
                    self._frame_seen()
                    return ev.welcome
                if isinstance(ev, CtlRejected):
                    raise CtlConnectError(f"rejected: {ev.reject.code}")
                if isinstance(ev, CtlClosed):
                    await self._flush()
                    raise CtlConnectError(f"closed: {ev.code} {ev.detail}")

    def _frame_seen(self) -> None:
        if self._on_frame is not None:
            self._on_frame(now_us())

    async def _flush(self) -> None:
        data = self._client.data_to_send()
        if data and self._writer is not None:
            self._writer.write(data)
            with contextlib.suppress(ConnectionError):
                await self._writer.drain()

    def _dispatch(self, events: list[CtlClientEvent]) -> None:
        if events:
            self._frame_seen()
        for ev in events:
            if isinstance(ev, CtlResponseReceived):
                fut = self._pending.pop(ev.resp.req_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(CtlAnswer(ev.resp, ev.ts_us))
            elif isinstance(ev, CtlEventReceived):
                if self._on_event is not None:
                    self._on_event(ev.event)
            elif isinstance(ev, CtlClosed):
                self._mark_closed(f"{ev.code} {ev.detail}")

    async def _read_loop(self) -> None:
        assert self._reader is not None  # noqa: S101 - set by connect()
        try:
            while not self.closed.is_set():
                data = await self._reader.read(65536)
                if not data:
                    self._mark_closed("eof")
                    break
                self._dispatch(self._client.receive_data(data, now_us=now_us()))
                await self._flush()
        except (ConnectionError, OSError) as exc:
            self._mark_closed(f"io error: {exc}")
        finally:
            self._mark_closed(self.close_reason or "pump ended")

    def _mark_closed(self, reason: str) -> None:
        if self.closed.is_set():
            return
        self.close_reason = reason
        self.closed.set()
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(CtlDisconnected(reason))
        self._pending.clear()

    async def request(
        self,
        action: str,
        params: msgspec.Struct,
        *,
        meta: CtlRequestMeta | None = None,
        timeout_s: float = 5.0,
    ) -> CtlAnswer:
        if not self.is_open:
            raise CtlDisconnected(self.close_reason or "not connected")
        req_id = self._client.request(action, params, now_us=now_us(), meta=meta)
        fut: asyncio.Future[CtlAnswer] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        await self._flush()
        try:
            return await asyncio.wait_for(fut, timeout_s)
        finally:
            self._pending.pop(req_id, None)

    async def aclose(self, reason: str = "closed") -> None:
        if self._writer is not None and not self.closed.is_set():
            self._client.close(CtlCode.E_NORMAL, reason, now_us=now_us())
            await self._flush()
        self._mark_closed(reason)
        if self._pump is not None:
            self._pump.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._pump
        if self._writer is not None:
            self._writer.close()
            with contextlib.suppress(Exception):
                await self._writer.wait_closed()
