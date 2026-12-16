"""Async loopback qp-ctl/1 session used by `qp admin`, `qp down` and `qp deploy` (doc/02 §9)."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
from typing import Any

import msgspec

from qp_contracts.ctl.actions import ACTIONS, InstanceCtx
from qp_contracts.ctl.client import (
    CtlClient,
    CtlClientEvent,
    CtlClosed,
    CtlConnected,
    CtlRejected,
    CtlRequestMeta,
    CtlResponseReceived,
)
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.ctl.messages import CtlResp, CtlWelcome

CLIENT_NAME = "qp-cli"


def _now_us() -> int:
    return time.time_ns() // 1000


def new_request_key() -> str:
    """One key per human confirmation (persisted server-side in `audit_log.request_key`)."""
    return f"cli-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{secrets.token_hex(8)}"


def parse_addr(addr: str) -> tuple[str, int]:
    host, sep, port = addr.rpartition(":")
    if not sep or host not in ("127.0.0.1", "localhost") or not port.isdigit():
        raise ValueError(f"qp-ctl address must be 127.0.0.1:<port>, got {addr!r}")
    return "127.0.0.1", int(port)


class CtlUnavailable(ConnectionError):
    pass


class CtlCallError(RuntimeError):
    def __init__(self, action: str, code: CtlCode | None, field: str | None) -> None:
        super().__init__(f"{action}: {code.value if code else 'ERR'}" + (f" ({field})" if field else ""))
        self.action = action
        self.code = code
        self.field = field


class CtlTimeout(TimeoutError):
    def __init__(self, action: str, request_key: str | None) -> None:
        super().__init__(f"{action}: no response" + (f" (request_key={request_key})" if request_key else ""))
        self.action = action
        self.request_key = request_key


class CtlSession:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, client: CtlClient) -> None:
        self._reader = reader
        self._writer = writer
        self._cc = client
        self._events: list[CtlClientEvent] = []

    @classmethod
    async def connect(
        cls,
        addr: str,
        *,
        env: str,
        execution_group: str,
        db_id: str | None = None,
        timeout_s: float = 5.0,
        client_name: str = CLIENT_NAME,
    ) -> CtlSession:
        host, port = parse_addr(addr)
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout_s)
        except (OSError, TimeoutError) as exc:
            raise CtlUnavailable(f"qp-ctl {addr} unreachable: {type(exc).__name__}") from None
        cc = CtlClient(
            client_name=client_name, expected_env=env, expected_execution_group=execution_group, expected_db_id=db_id
        )
        sess = cls(reader, writer, cc)
        cc.start(now_us=_now_us())
        try:
            await sess._flush()
            ev = await sess._until(lambda e: isinstance(e, CtlConnected | CtlRejected | CtlClosed), timeout_s)
        except BaseException:
            await sess.close()
            raise
        if not isinstance(ev, CtlConnected):
            await sess.close()
            detail = ev.reject.code.value if isinstance(ev, CtlRejected) else getattr(ev, "detail", "closed")
            raise CtlUnavailable(f"qp-ctl handshake refused: {detail}")
        return sess

    @property
    def welcome(self) -> CtlWelcome:
        w = self._cc.welcome
        if w is None:
            raise RuntimeError("not connected")
        return w

    def ctx(self) -> InstanceCtx:
        w = self.welcome
        return InstanceCtx(env=w.env, execution_group=w.execution_group, db_id=w.db_id, boot_seq=w.boot_seq)

    async def _flush(self) -> None:
        out = self._cc.data_to_send()
        if out:
            self._writer.write(out)
            await self._writer.drain()

    async def _until(self, pred: Any, timeout_s: float) -> CtlClientEvent:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while True:
            for i, ev in enumerate(self._events):
                if pred(ev):
                    return self._events.pop(i)
            for ev in self._events:
                if isinstance(ev, CtlClosed):
                    raise CtlUnavailable(f"qp-ctl connection closed: {ev.code.value}")
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError
            chunk = await asyncio.wait_for(self._reader.read(65536), remaining)
            if not chunk:
                raise CtlUnavailable("qp-ctl connection closed by peer")
            self._events.extend(self._cc.receive_data(chunk, now_us=_now_us()))

    async def call(
        self,
        action: str,
        params: msgspec.Struct,
        *,
        scope_key: str = "GLOBAL",
        request_key: str | None = None,
        ctx: InstanceCtx | None = None,
        timeout_s: float = 15.0,
    ) -> CtlResp:
        spec = ACTIONS[action]
        if spec.kind == "write":
            meta = CtlRequestMeta(scope_key=scope_key, ctx=ctx or self.ctx(), request_key=request_key)
        else:
            meta = CtlRequestMeta(scope_key=scope_key)
        rid = self._cc.request(action, params, now_us=_now_us(), meta=meta)
        await self._flush()
        try:
            ev = await self._until(
                lambda e: isinstance(e, CtlResponseReceived) and e.resp.req_id == rid, timeout_s
            )
        except TimeoutError:
            raise CtlTimeout(action, request_key) from None
        if not isinstance(ev, CtlResponseReceived):
            raise CtlUnavailable("unexpected event")
        return ev.resp

    async def result(self, action: str, params: msgspec.Struct, **kw: Any) -> Any:
        resp = await self.call(action, params, **kw)
        if resp.status != "OK" or not isinstance(resp.result, msgspec.Raw):
            raise CtlCallError(action, resp.code, resp.field)
        return msgspec.msgpack.decode(resp.result, type=ACTIONS[action].result_type)

    async def read(self, action: str, params: msgspec.Struct, *, scope_key: str = "GLOBAL") -> Any:
        return await self.result(action, params, scope_key=scope_key)

    async def write(
        self,
        action: str,
        params: msgspec.Struct,
        *,
        scope_key: str = "GLOBAL",
        request_key: str,
        ctx: InstanceCtx | None = None,
        timeout_s: float = 15.0,
    ) -> Any:
        return await self.result(
            action, params, scope_key=scope_key, request_key=request_key, ctx=ctx, timeout_s=timeout_s
        )

    async def wait_closed(self, timeout_s: float) -> bool:
        """True once the server closes the connection (e.g. qp-exec finished a clean shutdown)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while loop.time() < deadline:
            try:
                chunk = await asyncio.wait_for(self._reader.read(65536), max(0.0, deadline - loop.time()))
            except TimeoutError:
                return False
            except OSError:
                return True
            if not chunk:
                return True
            self._events.extend(self._cc.receive_data(chunk, now_us=_now_us()))
            if any(isinstance(e, CtlClosed) for e in self._events):
                return True
        return False

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            self._cc.close(now_us=_now_us())
            await self._flush()
        self._writer.close()
        with contextlib.suppress(Exception):
            await self._writer.wait_closed()
