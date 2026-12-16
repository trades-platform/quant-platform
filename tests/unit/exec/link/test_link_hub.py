"""Exec-side qp-link/1 hub: exec-initiated handshake, hello verification, leases, target round trip, fencing."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from qp_contracts.enums import ExecState, HostState
from qp_contracts.link.connection import (
    ConnectionClosed,
    Established,
    InitReceived,
    LinkConnection,
    LinkEvent,
    MessageReceived,
    Rejected,
)
from qp_contracts.link.errors import LinkCode
from qp_contracts.link.lease import LeaseTable
from qp_contracts.link.messages import (
    Bye,
    FeedChanged,
    FeedEndpoint,
    Hello,
    HostHeartbeat,
    Reject,
    Withdraw,
)
from qp_contracts.model.target import StrategyTarget, TargetAck, TargetLeg
from qp_contracts.wire.frame import encode_frame
from qp_exec.link import LinkHub, LinkHubConfig, LinkSessionInfo, SpawnRegistration, WelcomeState

SPEC = "c" * 64
REG = SpawnRegistration(
    boot_seq=3,
    strategy_id="s1",
    book="main",
    generation=2,
    run_id="3:1",
    entry_point="demo:Strategy",
    params_canonical="{}",
    params_hash="d" * 64,
    spec_hash=SPEC,
)


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000_000

    def __call__(self) -> int:
        self.now += 1000
        return self.now


@dataclass
class Handler:
    targets: list[StrategyTarget] = field(default_factory=list)
    withdraws: list[Withdraw] = field(default_factory=list)
    disconnects: list[tuple[LinkSessionInfo, LinkCode]] = field(default_factory=list)
    established: list[LinkSessionInfo] = field(default_factory=list)

    def welcome_state(self, reg: SpawnRegistration) -> WelcomeState:
        return WelcomeState(active_generation=reg.generation, last_target_id=7, book_ver=4, exec_state=ExecState.READY)

    def exec_state(self) -> ExecState:
        return ExecState.READY

    async def on_target(self, info: LinkSessionInfo, target: StrategyTarget) -> TargetAck:
        self.targets.append(target)
        return TargetAck(target_id=target.target_id, status="ACCEPTED", payload_sha256="f" * 64, book_ver=4)

    async def on_withdraw(self, info: LinkSessionInfo, withdraw: Withdraw) -> None:
        self.withdraws.append(withdraw)

    async def on_disconnect(self, info: LinkSessionInfo, code: LinkCode, detail: str) -> None:
        self.disconnects.append((info, code))

    def on_established(self, info: LinkSessionInfo) -> None:
        self.established.append(info)


class Host:
    """Test-side strategy host speaking qp-link/1 over the other end of a socketpair."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, clock: Clock) -> None:
        self.reader = reader
        self.writer = writer
        self.clock = clock
        self.conn = LinkConnection("host", now_us=clock())
        self.events: list[LinkEvent] = []

    async def flush(self) -> None:
        out = self.conn.data_to_send()
        if out:
            self.writer.write(out)
            await self.writer.drain()

    async def raw(self, data: bytes) -> None:
        self.writer.write(data)
        await self.writer.drain()

    async def until(self, pred: Callable[[LinkEvent], bool], timeout: float = 3.0) -> LinkEvent:
        async def loop() -> LinkEvent:
            while True:
                for i, ev in enumerate(self.events):
                    if pred(ev):
                        return self.events.pop(i)
                chunk = await self.reader.read(65536)
                now = self.clock()
                self.events.extend(
                    self.conn.receive_data(chunk, now_us=now) if chunk else self.conn.receive_eof(now_us=now)
                )
                if not chunk and not any(pred(e) for e in self.events):
                    raise EOFError("link closed")

        return await asyncio.wait_for(loop(), timeout)

    async def handshake(self, hello: Hello) -> LinkEvent:
        init = await self.until(lambda e: isinstance(e, InitReceived))
        assert isinstance(init, InitReceived)
        self.conn.send_hello(hello, now_us=self.clock())
        await self.flush()
        return await self.until(lambda e: isinstance(e, Established | Rejected))

    def close(self) -> None:
        self.writer.close()


def _hello(**overrides: object) -> Hello:
    base: dict[str, object] = {
        "strategy_id": "s1",
        "book": "main",
        "run_id": "3:1",
        "generation": 2,
        "spec_hash": SPEC,
        "host_ver": "test",
    }
    base.update(overrides)
    return Hello(**base)  # type: ignore[arg-type]


def _target(target_id: int, strategy_id: str = "s1") -> StrategyTarget:
    return StrategyTarget(
        strategy_id=strategy_id,
        book="main",
        generation=2,
        target_id=target_id,
        mode="FULL",
        legs=(TargetLeg(symbol="600519.SH", qty=100),),
        asof_us=1,
        ttl_ms=5000,
    )


Scenario = Callable[[LinkHub, Handler, Host, Clock], Awaitable[None]]


def _run(scenario: Scenario, *, config: LinkHubConfig | None = None) -> tuple[LinkCode, Handler, LinkHub]:
    async def main() -> tuple[LinkCode, Handler, LinkHub]:
        clock = Clock()
        handler = Handler()
        hub = LinkHub(
            handler,
            LeaseTable("a" * 32),
            clock=clock,
            feed=FeedEndpoint(addr="127.0.0.1:7001", instance="d1"),
            config=config or LinkHubConfig(tick_ms=10),
        )
        a, b = socket.socketpair()
        exec_reader, exec_writer = await asyncio.open_connection(sock=a)
        h_reader, h_writer = await asyncio.open_connection(sock=b)
        host = Host(h_reader, h_writer, clock)
        serve = asyncio.ensure_future(hub.serve(REG, exec_reader, exec_writer))
        try:
            await scenario(hub, handler, host, clock)
            code = await asyncio.wait_for(serve, 3.0)
        finally:
            host.close()
            if not serve.done():
                serve.cancel()
        return code, handler, hub

    return asyncio.run(main())


def test_handshake_target_roundtrip_and_disconnect_releases_lease() -> None:
    async def scenario(hub: LinkHub, handler: Handler, host: Host, clock: Clock) -> None:
        est = await host.handshake(_hello())
        assert isinstance(est, Established)
        assert est.welcome.conn_gen == hub.lease_lookup("s1") == "a" * 32 + ":1"
        assert (est.welcome.book.last_target_id, est.welcome.book.book_ver) == (7, 4)
        assert [i.conn_gen for i in handler.established] == [est.welcome.conn_gen]

        host.conn.send(_target(8), now_us=clock(), frame_id=1)
        host.conn.send(HostHeartbeat(state=HostState.READY, loop_lag_ms=1, data_lag_ms=2), now_us=clock())
        await host.flush()
        ack = await host.until(lambda e: isinstance(e, MessageReceived) and e.t == "target_ack")
        assert isinstance(ack, MessageReceived) and isinstance(ack.payload, TargetAck)
        assert ack.payload.target_id == 8 and [t.target_id for t in handler.targets] == [8]
        assert hub.snapshots()[0].stats.host_state is HostState.READY

        host.conn.close(LinkCode.E_NORMAL, "done", now_us=clock())
        await host.flush()

    code, handler, hub = _run(scenario)
    assert code is LinkCode.E_NORMAL
    assert [(i.strategy_id, c) for i, c in handler.disconnects] == [("s1", LinkCode.E_NORMAL)]
    assert hub.lease_lookup("s1") is None and hub.snapshots() == []


def test_hello_mismatch_is_rejected_without_lease() -> None:
    async def scenario(hub: LinkHub, handler: Handler, host: Host, clock: Clock) -> None:
        rej = await host.handshake(_hello(spec_hash="e" * 64))
        assert isinstance(rej, Rejected)
        assert (rej.reject.code, rej.reject.field) == (LinkCode.E_UNREGISTERED, "spec_hash")
        assert hub.lease_lookup("s1") is None

    code, handler, _ = _run(scenario)
    assert code is LinkCode.E_UNREGISTERED and handler.established == [] and handler.disconnects == []


def test_bad_or_foreign_targets_are_rejected_but_session_stays_open() -> None:
    async def scenario(hub: LinkHub, handler: Handler, host: Host, clock: Clock) -> None:
        await host.handshake(_hello())
        await host.raw(encode_frame("target", Bye(code=LinkCode.E_NORMAL), ts_us=clock(), frame_id=1))
        rej = await host.until(lambda e: isinstance(e, MessageReceived) and e.t == "reject")
        assert isinstance(rej, MessageReceived) and isinstance(rej.payload, Reject)
        assert (rej.payload.code, rej.payload.ref_id) == (LinkCode.E_INVALID_TARGET, 1)

        host.conn.send(_target(9, strategy_id="s2"), now_us=clock(), frame_id=2)
        await host.flush()
        rej2 = await host.until(lambda e: isinstance(e, MessageReceived) and e.t == "reject")
        assert isinstance(rej2, MessageReceived) and isinstance(rej2.payload, Reject)
        assert (rej2.payload.code, rej2.payload.ref_id) == (LinkCode.E_NOT_LEASE_HOLDER, 2)
        assert handler.targets == [] and hub.is_open("s1")

        host.conn.send(Withdraw(book="main", reason="flat"), now_us=clock(), frame_id=3)
        await host.flush()
        for _ in range(50):
            if handler.withdraws:
                break
            await asyncio.sleep(0.01)
        assert [w.reason for w in handler.withdraws] == ["flat"]
        hub.fence("s1")

    code, handler, hub = _run(scenario)
    assert code is LinkCode.E_FENCED and handler.disconnects == []


def test_fence_sends_bye_and_feed_changed_reaches_open_sessions() -> None:
    async def scenario(hub: LinkHub, handler: Handler, host: Host, clock: Clock) -> None:
        await host.handshake(_hello())
        assert hub.broadcast_feed_changed(FeedEndpoint(addr="127.0.0.1:7002", instance="d2")) == 1
        fc = await host.until(lambda e: isinstance(e, MessageReceived) and e.t == "feed_changed")
        assert isinstance(fc, MessageReceived) and isinstance(fc.payload, FeedChanged)
        assert fc.payload.instance == "d2" and hub.feed.instance == "d2"
        assert hub.fence("s1", LinkCode.E_FENCED, "switch")
        closed = await host.until(lambda e: isinstance(e, ConnectionClosed))
        assert isinstance(closed, ConnectionClosed) and closed.code is LinkCode.E_FENCED
        assert hub.lease_lookup("s1") is None

    code, handler, _ = _run(scenario)
    assert code is LinkCode.E_FENCED and handler.disconnects == []


def test_missing_hello_times_out() -> None:
    async def scenario(hub: LinkHub, handler: Handler, host: Host, clock: Clock) -> None:
        await host.until(lambda e: isinstance(e, InitReceived))
        clock.now += 60_000_000

    code, handler, hub = _run(scenario, config=LinkHubConfig(tick_ms=10, hello_timeout_ms=1000))
    assert code is LinkCode.E_HB_TIMEOUT and handler.established == [] and hub.lease_lookup("s1") is None


def test_handler_failure_rejects_target_without_dropping_session() -> None:
    async def scenario(hub: LinkHub, handler: Handler, host: Host, clock: Clock) -> None:
        await host.handshake(_hello())

        async def boom(info: LinkSessionInfo, target: StrategyTarget) -> TargetAck:
            raise RuntimeError("intake crashed")

        handler.on_target = boom  # type: ignore[method-assign]
        host.conn.send(_target(8), now_us=clock(), frame_id=1)
        await host.flush()
        rej = await host.until(lambda e: isinstance(e, MessageReceived) and e.t == "reject")
        assert isinstance(rej, MessageReceived) and isinstance(rej.payload, Reject)
        assert (rej.payload.code, rej.payload.ref_id) == (LinkCode.E_NOT_READY, 1) and hub.is_open("s1")
        hub.fence("s1")

    code, _, _ = _run(scenario)
    assert code is LinkCode.E_FENCED


def test_feed_moved_during_handshake_is_delivered_right_after_welcome() -> None:
    async def scenario(hub: LinkHub, handler: Handler, host: Host, clock: Clock) -> None:
        init = await host.until(lambda e: isinstance(e, InitReceived))
        assert isinstance(init, InitReceived) and init.init.feed.instance == "d1"
        assert hub.broadcast_feed_changed(FeedEndpoint(addr="127.0.0.1:7009", instance="d9")) == 0
        host.conn.send_hello(_hello(), now_us=clock())
        await host.flush()
        assert isinstance(await host.until(lambda e: isinstance(e, Established)), Established)
        fc = await host.until(lambda e: isinstance(e, MessageReceived) and e.t == "feed_changed")
        assert isinstance(fc, MessageReceived) and isinstance(fc.payload, FeedChanged)
        assert (fc.payload.addr, fc.payload.instance) == ("127.0.0.1:7009", "d9")
        hub.fence("s1")

    code, _, _ = _run(scenario)
    assert code is LinkCode.E_FENCED
