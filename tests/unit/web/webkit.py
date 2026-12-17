"""Loopback test kit for qp-web: a fake qp-exec speaking real qp-ctl/1 over TCP and an in-loop ASGI driver."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import msgspec

from qp_contracts.ctl.actions import (
    AccountGatesResult,
    AuditReceiptView,
    OkResult,
    PauseResult,
)
from qp_contracts.ctl.canonical import with_resume_preview_digest
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.ctl.messages import CTL_CAPABILITIES, CtlEvent
from qp_contracts.ctl.server import CtlServerConn, CtlServerIdentity, ValidatedCtlRequest
from qp_contracts.enums import AccountType, ExecLifecycleState, ExecState, PauseKind, Readiness
from qp_contracts.model.ctl_views import (
    AccountGateView,
    PreviewAccount,
    PreviewLeg,
    PreviewPath,
    PreviewPause,
    ResumePreviewView,
)

DB_ID = "ab" * 16
BOOT_ID = "cd" * 16
PORT = 18780
HOST = f"127.0.0.1:{PORT}"


def gate_result(n_unknown: int = 0) -> AccountGatesResult:
    return AccountGatesResult(
        items=(
            AccountGateView(
                account_id="acc_a",
                account_type=AccountType.STOCK,
                gate_open=n_unknown == 0,
                readiness=Readiness.READY,
                open_barriers=0,
                unknown_cnt=n_unknown,
            ),
        )
    )


def preview(held: str | None = None, pause_ver: int = 2) -> ResumePreviewView:
    legs = tuple(
        PreviewLeg(symbol=s, barrier_id=11, barrier_state_ver=1) if s == held else PreviewLeg(symbol=s)
        for s in ("000001.SZ", "600519.SH")
    )
    path = PreviewPath(
        strategy_id="alpha_1",
        book="main",
        account_id="acc_a",
        legs=legs,
        legs_total=2,
        partial=("SOME_LEGS_SYMBOL_HELD",) if held else (),
        may_trade=True,
        open_for_new=True,
    )
    return with_resume_preview_digest(
        ResumePreviewView(
            pause=PreviewPause(pause_id="p-1", kind=PauseKind.MANUAL, scope_key="GLOBAL", pause_ver=pause_ver),
            lifecycle_state=ExecLifecycleState.RUNNING,
            exec_state=ExecState.READY,
            as_of_us=1,
            complete=True,
            accounts=(PreviewAccount(account_id="acc_a", readiness=Readiness.READY, unknown_cnt=0),),
            paths=(path,),
            last_gate=True,
            evidence_digest="0" * 64,
        )
    )


Handler = Callable[[ValidatedCtlRequest], Any]

# A simulated hang (answer_pings=False) leaves the liveness ping *and* qp-web's pinned runtime_info reads/retries
# unanswered: any reply frame on the read connection would refresh exec_fresh_us and flip the link back to live.
HANG_ACTIONS = frozenset({"ping", "runtime_info"})


@dataclass
class FakeExec:
    """qp-ctl/1 server on 127.0.0.1:<ephemeral> using the contracts' CtlServerConn state machine."""

    capabilities: tuple[str, ...] = CTL_CAPABILITIES
    boot_seq: int = 7
    handlers: dict[str, Handler] = field(default_factory=dict)
    requests: list[ValidatedCtlRequest] = field(default_factory=list)
    answer_pings: bool = True
    drop_on_write: bool = False
    watch_gate: asyncio.Event | None = None  # when set, the `watch` reply is held until the event fires
    port: int = 0
    topic_vers: dict[str, int] = field(default_factory=dict)
    _server: asyncio.base_events.Server | None = None
    _conns: list[tuple[CtlServerConn, asyncio.StreamWriter]] = field(default_factory=list)

    def identity(self) -> CtlServerIdentity:
        return CtlServerIdentity(
            env="sim",
            execution_group="g1",
            db_id=DB_ID,
            boot_seq=self.boot_seq,
            exec_boot_id=BOOT_ID,
            lifecycle_state=ExecLifecycleState.RUNNING,
            capabilities=self.capabilities,
        )

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        for _, w in list(self._conns):
            w.transport.abort()
        self._conns.clear()
        await asyncio.sleep(0.05)

    def default(self, req: ValidatedCtlRequest) -> Any:
        if req.action == "ping":
            from qp_contracts.ctl.actions import PingResult

            return PingResult(server_us=1, boot_seq=self.boot_seq)
        if req.action == "watch":
            from qp_contracts.ctl.actions import WatchResult

            return WatchResult(sub_id=1, topic_vers=dict(self.topic_vers))  # type: ignore[arg-type]
        if req.action == "account_gates":
            return gate_result()
        if req.action == "resume_preview":
            return preview()
        if req.action == "pause":
            return PauseResult(pause_id="p-9", pause_ver=1, audit_id=3)
        if req.action in ("withdraw", "data_restart", "shutdown_abort"):
            return OkResult()
        if req.action == "audit_receipt":
            return AuditReceiptView(
                request_key=req.params.request_key,  # type: ignore[attr-defined]
                state="NOT_FOUND",
                boot_seq=self.boot_seq,
                as_of_us=1,
            )
        return (CtlCode.E_UNSUPPORTED, None)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = CtlServerConn(self.identity())
        self._conns.append((conn, writer))
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    return
                for ev in conn.receive_data(data, now_us=1_800_000_000_000_000):
                    if not isinstance(ev, ValidatedCtlRequest):
                        continue
                    self.requests.append(ev)
                    if ev.action in HANG_ACTIONS and not self.answer_pings:
                        continue
                    if ev.spec.kind == "write" and self.drop_on_write:
                        return
                    if ev.action == "watch" and self.watch_gate is not None:
                        await self.watch_gate.wait()
                    out = self.handlers.get(ev.action, self.default)(ev)
                    if isinstance(out, tuple):
                        conn.send_error(ev.req_id, out[0], now_us=1_800_000_000_000_000, detail=out[1])
                    else:
                        conn.send_result(ev.req_id, out, now_us=1_800_000_000_000_000)
                writer.write(conn.data_to_send(now_us=1_800_000_000_000_000))
                await writer.drain()
        except (ConnectionError, OSError):
            return
        finally:
            with contextlib.suppress(ValueError):
                self._conns.remove((conn, writer))
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def emit(
        self, topic: str, keys: tuple[str, ...] = (), *, topic_ver: int | None = None, boot_seq: int | None = None
    ) -> None:
        ver = self.topic_vers.get(topic, 0) + 1 if topic_ver is None else topic_ver
        self.topic_vers[topic] = max(self.topic_vers.get(topic, 0), ver)
        boot = self.boot_seq if boot_seq is None else boot_seq
        for conn, writer in list(self._conns):
            conn.queue_event(CtlEvent(sub_id=1, topic=topic, boot_seq=boot, topic_ver=ver, ts_us=1, keys=keys))  # type: ignore[arg-type]
            writer.write(conn.data_to_send(now_us=1_800_000_000_000_000))
            with contextlib.suppress(ConnectionError):
                await writer.drain()

    def writes(self) -> list[ValidatedCtlRequest]:
        return [r for r in self.requests if r.spec.kind == "write"]


@dataclass(frozen=True)
class Reply:
    status: int
    headers: list[tuple[str, str]]
    body: bytes

    def header(self, name: str) -> str | None:
        return next((v for k, v in self.headers if k == name.lower()), None)

    def json(self) -> Any:
        return json.loads(self.body)


async def asgi(
    app: Any,
    method: str,
    path: str,
    *,
    body: Any = None,
    headers: list[tuple[str, str]] | None = None,
    host: str = HOST,
) -> Reply:
    raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    hdrs = [("host", host), *(headers or [])]
    if method == "POST":
        hdrs += [("content-type", "application/json"), ("x-qp-web", "1"), ("origin", f"http://{host}")]
    raw_path, _, query = path.partition("?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": raw_path,
        "raw_path": raw_path.encode(),
        "query_string": query.encode("latin-1"),
        "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in hdrs],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", PORT),
        "state": {},
    }
    sent: list[dict[str, Any]] = []
    first = True
    gone = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": raw, "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(msg: dict[str, Any]) -> None:
        sent.append(msg)

    try:
        await app(scope, receive, send)
    finally:
        gone.set()
    start = next(m for m in sent if m["type"] == "http.response.start")
    hs = [(k.decode().lower(), v.decode()) for k, v in start["headers"]]
    return Reply(start["status"], hs, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body"))


class SseReader:
    """Consume /api/events through the ASGI app until told to disconnect."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.events: list[tuple[str, Any]] = []
        self.status: int | None = None
        self._gone = asyncio.Event()
        self._buf = b""
        self._new = asyncio.Event()
        self.task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> SseReader:
        self.task = asyncio.create_task(self._run())
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._gone.set()
        if self.task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(self.task, 2)

    async def _run(self) -> None:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/events",
            "raw_path": b"/api/events",
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", HOST.encode())],
            "client": ("127.0.0.1", 50001),
            "server": ("127.0.0.1", PORT),
            "state": {},
        }
        first = True

        async def receive() -> dict[str, Any]:
            nonlocal first
            if first:
                first = False
                return {"type": "http.request", "body": b"", "more_body": False}
            await self._gone.wait()
            return {"type": "http.disconnect"}

        async def send(msg: dict[str, Any]) -> None:
            if msg["type"] == "http.response.start":
                self.status = msg["status"]
            elif msg["type"] == "http.response.body":
                self._buf += msg.get("body", b"")
                while b"\n\n" in self._buf:
                    block, self._buf = self._buf.split(b"\n\n", 1)
                    lines = dict(line.split(": ", 1) for line in block.decode().splitlines() if ": " in line)
                    if "event" in lines:
                        self.events.append((lines["event"], json.loads(lines["data"])))
                        self._new.set()
            if self._gone.is_set():
                raise ConnectionError

        await self.app(scope, receive, send)

    async def wait_for(self, pred: Callable[[str, Any], bool], timeout: float = 3.0) -> tuple[str, Any]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        seen = 0
        while True:
            for ev in self.events[seen:]:
                if pred(*ev):
                    return ev
            seen = len(self.events)
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError(f"no matching event; got {[e for e, _ in self.events]}")
            self._new.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._new.wait(), remaining)

    def first(self, name: str) -> Any:
        return next(d for e, d in self.events if e == name)


@contextlib.asynccontextmanager
async def running(app: Any) -> AsyncIterator[Any]:
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    sent: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def receive() -> dict[str, Any]:
        return await queue.get()

    async def send(msg: dict[str, Any]) -> None:
        await sent.put(msg)

    task = asyncio.create_task(app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, receive, send))
    await queue.put({"type": "lifespan.startup"})
    msg = await asyncio.wait_for(sent.get(), 5)
    assert msg["type"] == "lifespan.startup.complete", msg  # noqa: S101
    try:
        yield app
    finally:
        await queue.put({"type": "lifespan.shutdown"})
        await asyncio.wait_for(sent.get(), 5)
        await asyncio.wait_for(task, 5)


async def until(pred: Callable[[], bool], timeout: float = 3.0, step: float = 0.02) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not pred():
        if loop.time() > deadline:
            raise TimeoutError("condition not reached")
        await asyncio.sleep(step)


def raw_struct(obj: msgspec.Struct) -> Any:
    return msgspec.to_builtins(obj)
