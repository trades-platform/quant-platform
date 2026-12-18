"""Strategy host: handshake, callbacks, submit/ack, triggers, feed changes and real stdio isolation."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from qp_cli import exitcodes
from qp_cli.host.runtime import HostOptions, StrategyHost
from qp_cli.host.transport import StreamTransport
from qp_cli.host.triggers import Counters, ScheduleBook
from qp_contracts.canonical import sha256_hex
from qp_contracts.enums import ExecState, TargetState
from qp_contracts.link.connection import (
    ConnectionClosed,
    HelloReceived,
    LinkConfig,
    LinkConnection,
    LinkEvent,
    MessageReceived,
    PeerBye,
)
from qp_contracts.link.errors import LinkCode
from qp_contracts.link.messages import FeedChanged, Init, LinkLimits, ServerHeartbeat, Welcome, WelcomeBook
from qp_contracts.model.market import HistoryRequest, TradingCalendar
from qp_contracts.model.target import StrategyTarget, TargetAck, TargetStatus
from qp_contracts.model.trigger import Missing, PeriodSlice, ScheduleSpec, WindowClose, WindowSubscribeAck
from qp_contracts.rules import at_us
from qp_data.client import FeedSessionCalendar
from qp_data.client.errors import DataClientError

DAY = "20260401"
SPEC = "c" * 64


def _now() -> int:
    import time

    return time.time_ns() // 1000


def make_init(params: dict[str, Any], *, entry: str = "demo", feed: str = "none", bad_hash: bool = False) -> Init:
    canon = json.dumps(params, sort_keys=True, separators=(",", ":"))
    from qp_contracts.link.messages import FeedEndpoint

    return Init(
        strategy_id="s1",
        book="main",
        generation=1,
        run_id="1:1",
        entry_point=entry,
        params_canonical=canon,
        params_hash="0" * 64 if bad_hash else sha256_hex(canon.encode()),
        spec_hash=SPEC,
        feed=FeedEndpoint(addr=feed, instance="i1" if feed != "none" else "none"),
    )


WELCOME = Welcome(
    session_id="sess",
    conn_gen="b:1",
    active_generation=1,
    book=WelcomeBook(book="main", last_target_id=4, book_ver=0),
    hb_interval_ms=1000,
    hb_timeout_ms=60_000,
    limits=LinkLimits(),
    exec_state=ExecState.READY,
)


class FakeServer:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer = reader, writer
        self.conn = LinkConnection("server", now_us=_now(), config=LinkConfig(hb_timeout_ms=60_000))
        self.events: list[LinkEvent] = []

    async def flush(self) -> None:
        out = self.conn.data_to_send()
        if out:
            self.writer.write(out)
            await self.writer.drain()

    async def until(self, pred: Callable[[LinkEvent], bool], timeout: float = 10.0) -> LinkEvent:
        async def loop() -> LinkEvent:
            while True:
                for i, ev in enumerate(self.events):
                    if pred(ev):
                        return self.events.pop(i)
                data = await self.reader.read(65536)
                self.events.extend(self.conn.receive_data(data, now_us=_now()) if data else self.conn.receive_eof(
                    now_us=_now()))
                if not data and not any(pred(e) for e in self.events):
                    raise EOFError("host closed the link")

        return await asyncio.wait_for(loop(), timeout)

    async def start(self, init: Init) -> Any:
        self.conn.start_init(init, now_us=_now())
        await self.flush()
        return await self.until(lambda e: isinstance(e, HelloReceived | ConnectionClosed | PeerBye))

    async def welcome(self) -> None:
        self.conn.accept(WELCOME, now_us=_now())
        await self.flush()

    async def send(self, msg: Any) -> None:
        self.conn.send(msg, now_us=_now())
        await self.flush()


Body = Callable[[FakeServer, StrategyHost], Awaitable[None]]


def run_host(body: Body, **host_kw: Any) -> tuple[int, StrategyHost]:
    async def main() -> tuple[int, StrategyHost]:
        a, b = socket.socketpair()
        hr, hw = await asyncio.open_connection(sock=a)
        sr, sw = await asyncio.open_connection(sock=b)
        host = StrategyHost(StreamTransport(hr, hw), options=HostOptions(tick_ms=20, stop_timeout_s=2), **host_kw)
        task = asyncio.get_running_loop().create_task(host.run())
        server = FakeServer(sr, sw)
        try:
            await body(server, host)
        finally:
            sw.close()
        return await asyncio.wait_for(task, 10), host

    return asyncio.run(main())


def _log(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


async def _wait_log(path: Path, kind: str, timeout: float = 10.0) -> dict[str, Any]:
    async def loop() -> dict[str, Any]:
        while True:
            for rec in _log(path):
                if rec["kind"] == kind:
                    return rec
            await asyncio.sleep(0.01)

    return await asyncio.wait_for(loop(), timeout)


def test_handshake_submit_ack_status_and_fenced_stop(strategy_site: Any, tmp_path: Path) -> None:
    out = tmp_path / "out.jsonl"

    async def body(srv: FakeServer, host: StrategyHost) -> None:
        hello = await srv.start(make_init({"out": str(out), "submit_on_start": True}))
        assert isinstance(hello, HelloReceived)
        assert (hello.hello.run_id, hello.hello.spec_hash, hello.hello.api_version) == ("1:1", SPEC, 1)
        assert hello.hello.plan_hash is not None and hello.hello.plan_summary is not None
        await srv.welcome()
        ev = await srv.until(lambda e: isinstance(e, MessageReceived) and e.t == "target")
        assert isinstance(ev, MessageReceived) and isinstance(ev.payload, StrategyTarget)
        assert ev.payload.target_id == 5 and ev.frame_id == 1
        await srv.send(TargetAck(target_id=5, status="ACCEPTED", payload_sha256="d" * 64, book_ver=1))
        assert (await _wait_log(out, "ack"))["status"] == "ACCEPTED"
        await srv.send(TargetStatus(target_id=5, state=TargetState.WORKING, state_ver=1, blocked=(), legs=()))
        assert (await _wait_log(out, "status"))["state"] == "WORKING"
        hb = await srv.until(lambda e: isinstance(e, MessageReceived) and e.t == "hb", timeout=5)
        assert isinstance(hb, MessageReceived)
        srv.conn.close(LinkCode.E_FENCED, "stop", now_us=_now())
        await srv.flush()

    rc, _host = run_host(body)
    assert rc == exitcodes.OK
    assert [r["kind"] for r in _log(out)] == ["start", "ack", "status", "stop"]


@pytest.mark.parametrize(
    ("init_kw", "code"),
    [({"bad_hash": True}, LinkCode.E_CONFLICT), ({"entry": "missing"}, LinkCode.E_UNREGISTERED)],
)
def test_init_verification_failures_close_with_bye(
    strategy_site: Any, tmp_path: Path, init_kw: dict[str, Any], code: LinkCode
) -> None:
    async def body(srv: FakeServer, host: StrategyHost) -> None:
        ev = await srv.start(make_init({}, **init_kw))
        assert isinstance(ev, PeerBye) and ev.bye.code == code

    rc, host = run_host(body)
    assert rc == exitcodes.HOST_PROTOCOL and host.failure is not None


def test_capability_check_rejects_window_plan_without_feed_but_on_stop_runs(
    strategy_site: Any, tmp_path: Path
) -> None:
    out = tmp_path / "out.jsonl"

    async def body(srv: FakeServer, host: StrategyHost) -> None:
        await srv.start(make_init({"out": str(out), "window_symbols": ["600519.SH"]}))
        await srv.welcome()
        await _wait_log(out, "start")
        await srv.send(ServerHeartbeat(server_us=_now(), exec_state=ExecState.READY, active_generation=1))
        await asyncio.sleep(0.1)
        assert host.state.value == "DEGRADED"
        srv.conn.close(LinkCode.E_NORMAL, "bye", now_us=_now())
        await srv.flush()

    rc, _ = run_host(body)
    assert rc == exitcodes.OK and _log(out)[-1]["kind"] == "stop"


class RealtimeClock:
    def __init__(self, start_us: int) -> None:
        self._start = start_us
        self._t0 = _now()

    def now_us(self) -> int:
        return self._start + (_now() - self._t0)


def test_fixed_time_schedule_dispatches_once_within_delay(strategy_site: Any, tmp_path: Path) -> None:
    out = tmp_path / "out.jsonl"
    clock = RealtimeClock(at_us(DAY, "10:00:00") - 300_000)
    cal = FeedSessionCalendar(TradingCalendar(market="CN_A", days=(DAY,)), clock)

    async def body(srv: FakeServer, host: StrategyHost) -> None:
        await srv.start(make_init({"out": str(out), "schedule_at": "10:00:00"}))
        await srv.welcome()
        rec = await _wait_log(out, "schedule", timeout=5)
        assert rec["scheduled_us"] == at_us(DAY, "10:00:00")
        assert host.triggers.slot("s1") == "DONE" and host.counters.dispatched == 1
        srv.conn.close(LinkCode.E_NORMAL, "bye", now_us=_now())
        await srv.flush()

    rc, _ = run_host(body, clock=clock, calendar=cal)
    assert rc == exitcodes.OK


def test_schedule_book_skips_missed_start_and_late_slots() -> None:
    clock = RealtimeClock(at_us(DAY, "10:00:00"))
    cal = FeedSessionCalendar(TradingCalendar(market="CN_A", days=(DAY,)), clock)
    counters = Counters()
    book = ScheduleBook(
        (ScheduleSpec(id="early", at="09:31:00"), ScheduleSpec(id="late", at="10:30:00", max_delay_ms=1000)), counters
    )
    book.open_day(DAY, now_us=at_us(DAY, "10:00:00"), calendar=cal)
    assert book.status("early") == "MISSED_START" and book.status("late") == "PENDING"
    (slot,) = book.due(at_us(DAY, "10:30:05"))
    assert book.claim(slot, at_us(DAY, "10:30:05")) is False
    assert book.status("late") == "MISSED_LATE" and (counters.missed_start, counters.missed_late) == (1, 1)
    book.open_day(DAY, now_us=at_us(DAY, "09:00:00"), calendar=cal)
    assert book.status("late") == "CONSUMED"


class FakeFeed:
    def __init__(self, visible_seq: int) -> None:
        self.visible_seq = visible_seq

    async def bars(self, **kw: Any) -> Any:
        raise NotImplementedError

    async def history(self, req: Any) -> Any:
        raise NotImplementedError


class FakeSub:
    def __init__(self, ack: WindowSubscribeAck) -> None:
        self.ack = ack
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakeDataClient:
    def __init__(self, clock: Any) -> None:
        self.clock = clock
        self.feed_instance: str | None = None
        self.delivered_upto = 0
        self.subs: list[tuple[Any, Any, FakeSub]] = []
        self.changed: list[tuple[str, str]] = []
        self.snapshots: list[int | None] = []

    async def connect(self, addr: str, *, expected_instance: str | None = None) -> None:
        self.feed_instance = expected_instance

    async def handle_feed_changed(self, *, addr: str, instance: str) -> None:
        self.changed.append((addr, instance))
        self.feed_instance = instance

    def snapshot(self, visible_seq: int | None = None) -> FakeFeed:
        self.snapshots.append(visible_seq)
        return FakeFeed(self.delivered_upto if visible_seq is None else visible_seq)

    async def session_calendar(self, clock: Any) -> Any:
        return FeedSessionCalendar(TradingCalendar(market="CN_A", days=(DAY,)), clock)

    async def subscribe_windows(
        self, *, group_id: str, symbols: Any, periods: Any, on_close: Any, on_status: Any
    ) -> Any:
        ack = WindowSubscribeAck(
            subscription_id="sub1",
            feed_instance=self.feed_instance or "i1",
            base_feed_seq=0,
            symbols=tuple(symbols),
            periods=tuple(periods),
            session_template_ver="t",
            effective_from_us=0,
        )
        sub = FakeSub(ack)
        self.subs.append((on_close, on_status, sub))
        return sub

    async def close(self) -> None:
        return None


def test_incomplete_window_full_target_is_blocked_and_feed_changed_is_forwarded(
    strategy_site: Any, tmp_path: Path
) -> None:
    out = tmp_path / "out.jsonl"
    clients: list[FakeDataClient] = []

    def factory(client_id: str, clock: Any) -> FakeDataClient:
        c = FakeDataClient(clock)
        clients.append(c)
        return c

    async def body(srv: FakeServer, host: StrategyHost) -> None:
        await srv.start(make_init({"out": str(out), "window_symbols": ["600519.SH"]}, feed="127.0.0.1:1"))
        await srv.welcome()
        await _wait_log(out, "start")
        for _ in range(200):
            if clients and clients[0].subs:
                break
            await asyncio.sleep(0.01)
        on_close, _on_status, sub = clients[0].subs[0]
        end = at_us(DAY, "10:05:00")
        sl = PeriodSlice(
            period="5m",
            start_us=end - 300_000_000,
            end_us=end,
            bars=(),
            missing=(Missing(symbol="600519.SH", reason="GAP"),),
            complete=False,
            seal_reason="DEADLINE",
        )
        wc = WindowClose(
            subscription_id="sub1",
            feed_instance="i1",
            feed_seq=7,
            delivered_upto=7,
            group_id="w1",
            trading_day=DAY,
            end_us=end,
            released_us=end + 3_000_000,
            slices=(sl,),
            complete=False,
        )
        await on_close(wc)
        assert (await _wait_log(out, "submit_error"))["error"] == "IncompleteWindowError"
        assert 7 in clients[0].snapshots and host.triggers.last_released_end_us("w1") == end
        await srv.send(FeedChanged(addr="127.0.0.1:2", instance="i2"))
        for _ in range(200):
            if clients[0].changed:
                break
            await asyncio.sleep(0.01)
        assert clients[0].changed == [("127.0.0.1:2", "i2")]
        srv.conn.close(LinkCode.E_FENCED, "stop", now_us=_now())
        await srv.flush()
        await asyncio.sleep(0.2)
        assert sub.closed

    rc, _ = run_host(body, data_client_factory=factory, clock=RealtimeClock(at_us(DAY, "10:00:00")))
    assert rc == exitcodes.OK


NEXT = "20260402"


class JumpClock(RealtimeClock):
    def jump_to(self, start_us: int) -> None:
        self._start, self._t0 = start_us, _now()


class SwitchingDataClient(FakeDataClient):
    """Each qp-data instance serves its own trusted calendar (i2 is the refreshed one that covers NEXT)."""

    CALENDARS = {"i1": (DAY,), "i2": (DAY, NEXT)}

    async def session_calendar(self, clock: Any) -> Any:
        days = self.CALENDARS[self.feed_instance or "i1"]
        return FeedSessionCalendar(TradingCalendar(market="CN_A", days=days), clock)


async def _wait_logs(path: Path, kind: str, count: int, timeout: float = 10.0) -> list[dict[str, Any]]:
    async def loop() -> list[dict[str, Any]]:
        while len(recs := [r for r in _log(path) if r["kind"] == kind]) < count:
            await asyncio.sleep(0.01)
        return recs

    return await asyncio.wait_for(loop(), timeout)


def test_feed_changed_refreshes_calendar_and_schedule_book_across_days(strategy_site: Any, tmp_path: Path) -> None:
    out = tmp_path / "out.jsonl"
    clock = JumpClock(at_us(DAY, "10:00:00") - 300_000)
    clients: list[SwitchingDataClient] = []

    def factory(client_id: str, clk: Any) -> SwitchingDataClient:
        clients.append(SwitchingDataClient(clk))
        return clients[-1]

    async def body(srv: FakeServer, host: StrategyHost) -> None:
        await srv.start(make_init({"out": str(out), "schedule_at": "10:00:00"}, feed="127.0.0.1:1"))
        await srv.welcome()
        (first,) = await _wait_logs(out, "schedule", 1)
        assert first["scheduled_us"] == at_us(DAY, "10:00:00")
        assert host.calendar is not None and host.calendar.next_trading_day(DAY) is None

        # The old calendar is exhausted; the day rolls over and the switched feed brings a calendar covering NEXT.
        clock.jump_to(at_us(NEXT, "10:00:00") - 300_000)
        await srv.send(FeedChanged(addr="127.0.0.1:2", instance="i2"))
        recs = await _wait_logs(out, "schedule", 2)
        assert recs[1]["scheduled_us"] == at_us(NEXT, "10:00:00")
        assert clients[0].changed == [("127.0.0.1:2", "i2")]
        assert host.calendar.is_trading_day(NEXT) and host.triggers.book.day == NEXT
        assert host.triggers.slot("s1") == "DONE" and host.counters.dispatched == 2
        srv.conn.close(LinkCode.E_NORMAL, "bye", now_us=_now())
        await srv.flush()

    rc, _ = run_host(body, data_client_factory=factory, clock=clock)
    assert rc == exitcodes.OK


def test_halted_schedules_resume_once_feed_changed_attaches_a_calendar(strategy_site: Any, tmp_path: Path) -> None:
    out = tmp_path / "out.jsonl"
    clock = RealtimeClock(at_us(DAY, "10:00:00") - 1_500_000)

    async def body(srv: FakeServer, host: StrategyHost) -> None:
        await srv.start(make_init({"out": str(out), "schedule_at": "10:00:00"}))
        await srv.welcome()
        for _ in range(200):
            if host.triggers.slot("s1") == "HALTED":
                break
            await asyncio.sleep(0.01)
        assert host.triggers.slot("s1") == "HALTED" and host.calendar is None
        await srv.send(FeedChanged(addr="127.0.0.1:2", instance="i1"))
        (rec,) = await _wait_logs(out, "schedule", 1)
        assert rec["scheduled_us"] == at_us(DAY, "10:00:00") and host.triggers.slot("s1") == "DONE"
        srv.conn.close(LinkCode.E_NORMAL, "bye", now_us=_now())
        await srv.flush()

    rc, _ = run_host(body, data_client_factory=lambda _cid, clk: SwitchingDataClient(clk), clock=clock)
    assert rc == exitcodes.OK


class RecordingFeed(FakeFeed):
    """Snapshot feed that records every pull exactly as the strategy issued it, then answers or raises."""

    def __init__(self, visible_seq: int, calls: list[tuple[str, dict[str, Any]]], error: Exception | None) -> None:
        super().__init__(visible_seq)
        self.calls = calls
        self.error = error

    async def bars(self, **kw: Any) -> Any:
        self.calls.append(("bars", kw))
        if self.error is not None:
            raise self.error
        return None

    async def history(self, req: Any) -> Any:
        self.calls.append(("history", {"req": req}))
        return None


class RecordingDataClient(FakeDataClient):
    def __init__(self, clock: Any, error: Exception | None) -> None:
        super().__init__(clock)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.error = error

    def snapshot(self, visible_seq: int | None = None) -> RecordingFeed:
        self.snapshots.append(visible_seq)
        return RecordingFeed(self.delivered_upto if visible_seq is None else visible_seq, self.calls, self.error)


def _complete_close(end: int) -> WindowClose:
    sl = PeriodSlice(
        period="5m", start_us=end - 300_000_000, end_us=end, bars=(), missing=(), complete=True, seal_reason="ALL"
    )
    return WindowClose(
        subscription_id="sub1",
        feed_instance="i1",
        feed_seq=9,
        delivered_upto=9,
        group_id="w1",
        trading_day=DAY,
        end_us=end,
        released_us=end + 3_000_000,
        slices=(sl,),
        complete=True,
    )


@pytest.mark.parametrize(
    "error",
    [None, DataClientError("E_HISTORY_UNAVAILABLE", "upstream history fetch failed")],
    ids=["served", "error-code"],
)
def test_ctx_data_forwards_adjust_mode_and_hands_data_errors_through(
    strategy_site: Any, tmp_path: Path, error: Exception | None
) -> None:
    out = tmp_path / "out.jsonl"
    clients: list[RecordingDataClient] = []

    def factory(client_id: str, clock: Any) -> RecordingDataClient:
        c = RecordingDataClient(clock, error)
        clients.append(c)
        return c

    async def body(srv: FakeServer, host: StrategyHost) -> None:
        params = {"out": str(out), "window_symbols": ["600519.SH"], "pull_mode": "FRONT_RATIO"}
        await srv.start(make_init(params, feed="127.0.0.1:1"))
        await srv.welcome()
        await _wait_log(out, "start")
        for _ in range(200):
            if clients and clients[0].subs:
                break
            await asyncio.sleep(0.01)
        on_close, _on_status, _sub = clients[0].subs[0]
        await on_close(_complete_close(at_us(DAY, "10:05:00")))
        await _wait_log(out, "pull_error" if error is not None else "pull_ok")
        srv.conn.close(LinkCode.E_FENCED, "stop", now_us=_now())
        await srv.flush()

    rc, _ = run_host(body, data_client_factory=factory, clock=RealtimeClock(at_us(DAY, "10:00:00")))
    assert rc == exitcodes.OK
    calls = clients[0].calls
    assert calls[0] == (
        "bars",
        {"symbol": "600519.SH", "period": "1d", "count": 5, "adjust_mode": "FRONT_RATIO"},
    )
    if error is None:
        req = HistoryRequest(symbols=("600519.SH",), period="1d", start_us=0, end_us=1, adjust_mode="FRONT_RATIO")
        assert calls[1] == ("history", {"req": req})
        assert [r["kind"] for r in _log(out) if r["kind"].startswith("pull")] == ["pull_ok"]
    else:
        # The structured read error reaches the strategy as raised by qp-data: same type, code and text.
        (rec,) = [r for r in _log(out) if r["kind"] == "pull_error"]
        assert (rec["error"], rec["code"], rec["msg"]) == (
            "DataClientError",
            "E_HISTORY_UNAVAILABLE",
            "E_HISTORY_UNAVAILABLE: upstream history fetch failed",
        )
        assert len(calls) == 1


def test_no_feed_accepts_adjust_mode_and_fails_loudly(strategy_site: Any, tmp_path: Path) -> None:
    out = tmp_path / "out.jsonl"

    async def body(srv: FakeServer, host: StrategyHost) -> None:
        await srv.start(make_init({"out": str(out), "pull_mode": "FRONT_RATIO"}))
        await srv.welcome()
        rec = await _wait_log(out, "pull_error")
        assert (rec["error"], rec["code"]) == ("RuntimeError", None)
        assert "no qp-data feed is attached" in rec["msg"]
        srv.conn.close(LinkCode.E_FENCED, "stop", now_us=_now())
        await srv.flush()

    rc, _ = run_host(body)
    assert rc == exitcodes.OK


def test_real_subprocess_isolates_stdio_before_strategy_import(strategy_site: Any, tmp_path: Path) -> None:
    log = tmp_path / "host.log"
    out = tmp_path / "out.jsonl"

    async def main() -> int:
        env = dict(os.environ, PYTHONPATH=str(strategy_site.site))
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "qp_cli.host", "--log-file", str(log),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, env=env,
        )
        assert proc.stdin is not None and proc.stdout is not None
        conn = LinkConnection("server", now_us=_now(), config=LinkConfig(hb_timeout_ms=60_000))
        conn.start_init(make_init({"out": str(out)}), now_us=_now())
        proc.stdin.write(conn.data_to_send())
        await proc.stdin.drain()
        events: list[LinkEvent] = []
        while not any(isinstance(e, HelloReceived) for e in events):
            data = await asyncio.wait_for(proc.stdout.read(65536), 20)
            assert data, "host closed before hello"
            events.extend(conn.receive_data(data, now_us=_now()))
            assert not any(isinstance(e, ConnectionClosed) for e in events), events
        conn.accept(WELCOME, now_us=_now())
        proc.stdin.write(conn.data_to_send())
        await proc.stdin.drain()
        for _ in range(500):
            if out.exists():
                break
            await asyncio.sleep(0.02)
        conn.close(LinkCode.E_FENCED, "stop", now_us=_now())
        proc.stdin.write(conn.data_to_send())
        await proc.stdin.drain()
        proc.stdin.close()
        return await asyncio.wait_for(proc.wait(), 20)

    assert asyncio.run(main()) == exitcodes.OK
    assert "import-time noise" in log.read_text()
    assert [r["kind"] for r in _log(out)] == ["start", "stop"]
