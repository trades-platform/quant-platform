"""Loopback-only asyncio TCP server for qp-ctl/1 (doc/02 §9.1-§9.2, doc/03 §8.1).

- binds `127.0.0.1` only (no auth, single full view); any non-loopback host is refused at construction;
- per connection one sans-IO `CtlServerConn`, requests processed in order, reads never take the write lock;
- every write runs under one server-wide lock (serial pipeline, journal does lifecycle/replay/CAS/commit);
- `watch` events are coalesced per topic in the connection and flushed by a single writer task; a consumer
  whose transport buffer exceeds `slow_consumer_bytes` is disconnected (never back-pressures the Actor).
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
from collections.abc import Callable
from dataclasses import dataclass, field

import msgspec

from qp_contracts.ctl.actions import OkResult, UnwatchParams, WatchParams, WatchResult
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.ctl.messages import CtlEvent
from qp_contracts.ctl.server import (
    CtlClientHello,
    CtlServerClosed,
    CtlServerConn,
    CtlServerIdentity,
    ValidatedCtlRequest,
)
from qp_exec.ctl.errors import CtlError
from qp_exec.ctl.service import CtlService

IdentityProvider = Callable[[], CtlServerIdentity]


def require_loopback(host: str) -> str:
    """Only IPv4 loopback literals are accepted (doc/02 §9.1: listen on 127.0.0.1 only)."""
    try:
        addr = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(f"qp-ctl must bind a loopback IP literal, got {host!r}") from exc
    if addr.version != 4 or not addr.is_loopback:
        raise ValueError(f"qp-ctl must bind 127.0.0.0/8 only, got {host!r}")
    return host


@dataclass(slots=True, eq=False)
class _ConnState:
    conn: CtlServerConn
    writer: asyncio.StreamWriter
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    tokens: float = 0.0
    last_refill_us: int = 0
    closed: bool = False


@dataclass(slots=True)
class CtlServerStats:
    conn_count: int = 0
    accepted_total: int = 0
    reads_total: int = 0
    writes_total: int = 0
    slow_disconnects: int = 0
    rate_limited: int = 0


@dataclass(frozen=True, slots=True)
class CtlServerOptions:
    host: str = "127.0.0.1"
    port: int = 0
    max_conns: int = 32
    slow_consumer_bytes: int = 1 << 20


class CtlServer:
    def __init__(
        self,
        service: CtlService,
        identity: IdentityProvider,
        *,
        clock: Callable[[], int],
        options: CtlServerOptions | None = None,
    ) -> None:
        opts = options or CtlServerOptions()
        self._service = service
        self._identity = identity
        self._clock = clock
        self._host = require_loopback(opts.host)
        self._port = opts.port
        self._max_conns = opts.max_conns
        self._slow_bytes = opts.slow_consumer_bytes
        self._server: asyncio.Server | None = None
        self._write_lock = asyncio.Lock()
        self._conns: set[_ConnState] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self.stats = CtlServerStats()

    @property
    def address(self) -> tuple[str, int]:
        if self._server is None or not self._server.sockets:
            raise RuntimeError("qp-ctl server is not listening")
        sockname = self._server.sockets[0].getsockname()
        return str(sockname[0]), int(sockname[1])

    async def start(self) -> tuple[str, int]:
        self._server = await asyncio.start_server(self._on_client, host=self._host, port=self._port)
        return self.address

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        for st in list(self._conns):
            st.conn.close(CtlCode.E_NORMAL, "server shutdown", now_us=self._clock())
            st.wake.set()
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._server is not None:
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None

    # ------------------------------------------------------------------ per-connection

    def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.get_running_loop().create_task(self._serve(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        identity = self._identity()
        st = _ConnState(CtlServerConn(identity), writer, tokens=float(identity.limits.req_per_s))
        st.last_refill_us = self._clock()
        if len(self._conns) >= self._max_conns:
            st.conn.close(CtlCode.E_BUSY, "too many connections", now_us=self._clock())
            writer.write(st.conn.data_to_send(now_us=self._clock()))
            await self._close_writer(writer)
            return
        self._conns.add(st)
        self.stats.conn_count = len(self._conns)
        self.stats.accepted_total += 1
        flusher = asyncio.get_running_loop().create_task(self._flusher(st))
        try:
            while not st.closed and st.conn.state != "CLOSED":
                chunk = await reader.read(65536)
                if not chunk:
                    break
                for ev in st.conn.receive_data(chunk, now_us=self._clock()):
                    if isinstance(ev, ValidatedCtlRequest):
                        await self._dispatch(st, ev)
                    elif isinstance(ev, CtlServerClosed | CtlClientHello):
                        pass
                st.wake.set()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self._service.bus.drop_owner(st)
            st.closed = True
            st.wake.set()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await flusher
            self._conns.discard(st)
            self.stats.conn_count = len(self._conns)
            await self._close_writer(writer)

    async def _close_writer(self, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(Exception):
            writer.close()
            await writer.wait_closed()

    async def _flusher(self, st: _ConnState) -> None:
        while True:
            await st.wake.wait()
            st.wake.clear()
            data = st.conn.data_to_send(now_us=self._clock())
            if data:
                transport = st.writer.transport
                if transport.is_closing():
                    return
                if transport.get_write_buffer_size() > self._slow_bytes:
                    self.stats.slow_disconnects += 1
                    st.closed = True
                    transport.abort()
                    return
                st.writer.write(data)
            if st.closed or st.conn.state == "CLOSED":
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(st.writer.drain(), timeout=1.0)
                st.writer.transport.close()
                return

    def _take_token(self, st: _ConnState) -> bool:
        rate = float(st.conn.identity.limits.req_per_s)
        now = self._clock()
        st.tokens = min(rate, st.tokens + (now - st.last_refill_us) * rate / 1_000_000)
        st.last_refill_us = now
        if st.tokens < 1.0:
            return False
        st.tokens -= 1.0
        return True

    def _push_event(self, st: _ConnState, ev: CtlEvent) -> None:
        if st.closed:
            return
        st.conn.queue_event(ev)
        st.wake.set()

    async def _dispatch(self, st: _ConnState, req: ValidatedCtlRequest) -> None:
        now = self._clock()
        if not self._take_token(st):
            self.stats.rate_limited += 1
            st.conn.send_error(req.req_id, CtlCode.E_RATE, now_us=now)
            return
        caps = st.conn.capabilities
        try:
            result: msgspec.Struct
            if req.spec.kind == "watch":
                result = self._watch(st, req)
            elif req.spec.kind == "write":
                async with self._write_lock:
                    self.stats.writes_total += 1
                    result = await self._service.handle_write(req, st.conn.client_name or "", caps)
            else:
                self.stats.reads_total += 1
                result = await self._service.handle_read(req, caps)
        except CtlError as err:
            detail = err.wire_detail() if "err_detail" in caps else None
            st.conn.send_error(req.req_id, err.code, now_us=self._clock(), field=err.field, detail=detail)
            return
        st.conn.send_result(req.req_id, result, now_us=self._clock())

    def _watch(self, st: _ConnState, req: ValidatedCtlRequest) -> WatchResult | OkResult:
        bus = self._service.bus
        p = req.params
        if isinstance(p, WatchParams):
            try:
                sub_id, vers = bus.subscribe(st, p.topics, lambda ev: self._push_event(st, ev))
            except ValueError as exc:
                raise CtlError(CtlCode.E_INVALID_PARAMS, "topics") from exc
            return WatchResult(sub_id=sub_id, topic_vers=vers)
        if isinstance(p, UnwatchParams):
            if not bus.unsubscribe(st, p.sub_id):
                raise CtlError(CtlCode.E_NOT_FOUND, "sub_id")
            return OkResult()
        raise CtlError(CtlCode.E_UNSUPPORTED, "action")
