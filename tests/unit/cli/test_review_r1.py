"""Regression tests for review round 1: option placement, evidence encoding, host clock sync, feed races."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

from qp_cli import exitcodes
from qp_cli.commands.admin import load_evidence
from qp_cli.commands.exec import data_launch_spec, init_db, run_exec
from qp_cli.commands.up import exec_argv, request_exec_start, run_down
from qp_cli.config import load_config
from qp_cli.ctlclient import CtlSession
from qp_cli.host.runtime import HostOptions, StrategyHost
from qp_cli.host.transport import StreamTransport
from qp_cli.main import build_parser, main
from qp_cli.runstate import ExecStatusFile
from qp_contracts.canonical import sha256_hex
from qp_contracts.enums import ExecState
from qp_contracts.link.connection import HelloReceived, LinkConfig, LinkConnection, LinkEvent, MessageReceived
from qp_contracts.link.errors import LinkCode
from qp_contracts.link.messages import (
    FeedChanged,
    FeedEndpoint,
    Init,
    LinkLimits,
    ServerHeartbeat,
    Welcome,
    WelcomeBook,
)
from qp_contracts.model.market import TradingCalendar
from qp_contracts.model.trigger import PeriodSlice, WindowClose, WindowSubscribeAck
from qp_contracts.rules import at_us
from qp_contracts.wire.prescan import check as prescan_check
from qp_data.client import FeedSessionCalendar

DAY = "20260401"
DATA_TOML = '\n[data]\nenabled = true\nsource = "none"\ncalendar = ["{day}"]\n'


def _wall() -> int:
    return time.time_ns() // 1000


# ---------------------------------------------------------------------------- options on leaf subcommands


def test_options_parse_at_leaf_level_including_internal_launch_argv(tmp_path: Path, write_sim_config: Any) -> None:
    cfg = load_config(write_sim_config(tmp_path))
    parser = build_parser()
    for argv in (exec_argv(cfg), list(data_launch_spec(cfg).argv)):
        ns = parser.parse_args(argv[argv.index("qp_cli") + 1 :])
        assert ns.config == cfg.path
    ns = parser.parse_args(["admin", "operation", "--request-key", "cli-k", "--ctl", "127.0.0.1:9", "--config", "c"])
    assert (ns.request_key, ns.ctl, str(ns.config)) == ("cli-k", "127.0.0.1:9", "c")
    ns = parser.parse_args(["admin", "--config", "p", "--request-key", "k2", "pause", "--scope", "GLOBAL",
                            "--reason", "r"])
    assert (str(ns.config), ns.request_key) == ("p", "k2")
    assert str(parser.parse_args(["exec", "init"]).config) == "qp.toml"
    assert str(parser.parse_args(["deploy", "gc", "--list", "--config", "g"]).config) == "g"


def test_qp_up_launches_exec_which_launches_qp_data_then_down_stops_clean(
    tmp_path: Path, write_sim_config: Any
) -> None:
    path = write_sim_config(tmp_path / "home")
    path.write_text(path.read_text() + DATA_TOML.format(day=DAY))
    cfg = load_config(path)
    assert init_db(cfg) == exitcodes.OK
    assert request_exec_start(cfg, wait_s=30) == exitcodes.OK
    status = ExecStatusFile.load(cfg.status_path)
    assert status is not None and status.ctl_addr is not None

    async def data_live() -> Any:
        sess = await CtlSession.connect(status.ctl_addr, env="sim", execution_group="g1")  # type: ignore[arg-type]
        try:
            from qp_contracts.ctl.actions import EmptyParams

            for _ in range(300):
                info = await sess.read("runtime_info", EmptyParams())
                if info.data.proc_state == "LIVE" and info.data.feed_addr:
                    return info.data
                await asyncio.sleep(0.05)
            return info.data
        finally:
            await sess.close()

    try:
        data = asyncio.run(data_live())
        assert data.proc_state == "LIVE" and data.feed_addr.startswith("127.0.0.1:")
    finally:
        import argparse

        rc = run_down(cfg, argparse.Namespace(web=False, web_only=False, wait=30.0, reason="test"))
    assert rc == exitcodes.OK
    final = ExecStatusFile.load(cfg.status_path)
    assert final is not None and final.lifecycle_state == "STOPPED_CLEAN"


# ---------------------------------------------------------------------------- evidence over a live qp-ctl


def test_multiline_csv_and_formatted_json_evidence_close_barriers_on_live_exec(
    tmp_path: Path, write_sim_config: Any, capsys: Any
) -> None:
    cfg_path = write_sim_config(tmp_path / "home")
    cfg = load_config(cfg_path)
    assert init_db(cfg) == exitcodes.OK
    csv_ev = tmp_path / "positions.csv"
    csv_ev.write_text("symbol,qty,note\r\n600519.SH,0,\"flat\tok\"\r\n000001.SZ,0,\"two\nlines\"\r\n")
    json_ev = tmp_path / "positions.json"
    json_ev.write_text(json.dumps({"positions": [{"symbol": "600519.SH", "qty": 0}], "cash_e4": 1}, indent=2))
    for p in (csv_ev, json_ev):
        blob = load_evidence(p)
        assert not any(ord(c) < 0x20 or ord(c) == 0x7F for c in blob.content)
        assert blob.media_type == "application/json" and json.loads(blob.content)

    ready = threading.Event()
    stop: list[Any] = []
    result: list[int] = []

    def exec_thread() -> None:
        async def run() -> None:
            ev = asyncio.Event()
            stop.append((asyncio.get_running_loop(), ev))
            result.append(await run_exec(cfg, stop=ev, on_started=lambda rt: ready.set()))

        asyncio.run(run())

    th = threading.Thread(target=exec_thread, daemon=True)
    th.start()
    assert ready.wait(30)

    def qp(*argv: str) -> tuple[int, dict[str, Any]]:
        capsys.readouterr()
        rc = main([*argv, "--config", str(cfg_path)])
        lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
        return rc, json.loads(lines[-1]) if lines else {}

    try:
        for evidence in (csv_ev, json_ev):
            rc, frozen = qp("admin", "freeze", "--account", "a1")
            assert rc == exitcodes.OK and frozen["ok"], frozen
            bid, ver = frozen["result"]["barrier_id"], frozen["result"]["barrier_state_ver"]
            rc, closed = qp("admin", "barrier-close", "--account", "a1", "--barrier-id", str(bid),
                            "--barrier-ver", str(ver), "--evidence", str(evidence), "--reason", "verified")
            assert rc == exitcodes.OK and closed["ok"], closed
            rk = closed["request_key"]
            rc, op = qp("admin", "operation", "--request-key", rk)
            assert rc in (exitcodes.OK, exitcodes.REFUSED)
    finally:
        loop, ev = stop[0]
        loop.call_soon_threadsafe(ev.set)
        th.join(30)
    assert result == [exitcodes.FAILED]


def test_compacted_evidence_passes_wire_prescan(tmp_path: Path) -> None:
    import msgspec

    p = tmp_path / "e.json"
    p.write_text('{\n\t"a": "x\\ty\x7f",\n  "n": 1.10\n}\n')
    blob = load_evidence(p)
    assert blob.content == '{"a":"x\\ty\\u007f","n":1.10}'
    prescan_check(msgspec.msgpack.encode({"content": blob.content}))


# ---------------------------------------------------------------------------- host clock + feed race


class Server:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer = reader, writer
        self.conn = LinkConnection("server", now_us=_wall(), config=LinkConfig(hb_timeout_ms=60_000))
        self.events: list[LinkEvent] = []

    async def flush(self) -> None:
        out = self.conn.data_to_send()
        if out:
            self.writer.write(out)
            await self.writer.drain()

    async def pump(self, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._read_forever(), seconds)

    async def _read_forever(self) -> None:
        while data := await self.reader.read(65536):
            self.events.extend(self.conn.receive_data(data, now_us=_wall()))

    async def until_hello(self) -> None:
        while not any(isinstance(e, HelloReceived) for e in self.events):
            data = await asyncio.wait_for(self.reader.read(65536), 10)
            self.events.extend(self.conn.receive_data(data, now_us=_wall()))


def _init(params: dict[str, Any]) -> Init:
    canon = json.dumps(params, sort_keys=True, separators=(",", ":"))
    return Init(strategy_id="s1", book="main", generation=1, run_id="1:1", entry_point="demo",
                params_canonical=canon, params_hash=sha256_hex(canon.encode()), spec_hash="c" * 64,
                feed=FeedEndpoint(addr="none", instance="none"))


def _welcome(hb_ms: int) -> Welcome:
    return Welcome(session_id="s", conn_gen="b:1", active_generation=1,
                   book=WelcomeBook(book="main", last_target_id=0, book_ver=0), hb_interval_ms=hb_ms,
                   hb_timeout_ms=60_000, limits=LinkLimits(), exec_state=ExecState.READY)


async def _pair(**host_kw: Any) -> tuple[StrategyHost, asyncio.Task[int], Server, asyncio.StreamWriter]:
    a, b = socket.socketpair()
    hr, hw = await asyncio.open_connection(sock=a)
    sr, sw = await asyncio.open_connection(sock=b)
    host = StrategyHost(StreamTransport(hr, hw), options=HostOptions(tick_ms=20, stop_timeout_s=2), **host_kw)
    return host, asyncio.get_running_loop().create_task(host.run()), Server(sr, sw), sw


def _records(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def test_host_clock_follows_historical_exec_time_and_keeps_heartbeating(strategy_site: Any, tmp_path: Path) -> None:
    out = tmp_path / "out.jsonl"
    sim0 = at_us(DAY, "09:30:00")

    async def main_() -> tuple[int, int, int, list[dict[str, Any]]]:
        host, task, srv, sw = await _pair()
        wall0 = _wall()

        def sim_now() -> int:
            return sim0 + (_wall() - wall0)

        srv.conn.start_init(_init({"out": str(out)}), now_us=_wall())
        await srv.flush()
        await srv.until_hello()
        srv.conn.accept(_welcome(200), now_us=_wall())
        await srv.flush()

        async def heartbeats() -> None:
            while True:
                srv.conn.send(ServerHeartbeat(server_us=sim_now(), exec_state=ExecState.READY, active_generation=1),
                              now_us=_wall())
                await srv.flush()
                await asyncio.sleep(0.1)

        hb_task = asyncio.get_running_loop().create_task(heartbeats())
        await srv.pump(1.5)
        clock_a = host.clock.now_us()
        await asyncio.sleep(0.2)
        clock_b = host.clock.now_us()
        hb_task.cancel()
        hbs = sum(1 for e in srv.events if isinstance(e, MessageReceived) and e.t == "hb")
        srv.conn.close(LinkCode.E_FENCED, "stop", now_us=_wall())
        await srv.flush()
        rc = await asyncio.wait_for(task, 10)
        sw.close()
        assert abs(clock_a - sim_now()) < 2_000_000 and clock_b > clock_a
        return rc, hbs, clock_a, _records(out)

    rc, hbs, clock, recs = asyncio.run(main_())
    assert rc == exitcodes.OK and hbs >= 3
    assert recs[0]["kind"] == "start" and abs(recs[0]["now_us"] - sim0) < 5_000_000
    assert clock < at_us("20260402", "00:00:00")


class SlowFakeClient:
    def __init__(self) -> None:
        self.feed_instance: str | None = None
        self.delivered_upto = 0
        self.subs: list[tuple[Any, Any]] = []

    async def connect(self, addr: str, *, expected_instance: str | None = None) -> None:
        await asyncio.sleep(0.02)
        self.feed_instance = expected_instance

    async def handle_feed_changed(self, *, addr: str, instance: str) -> None:
        self.feed_instance = instance

    def snapshot(self, visible_seq: int | None = None) -> Any:
        return type("F", (), {"visible_seq": visible_seq or 0})()

    async def session_calendar(self, clock: Any) -> Any:
        return FeedSessionCalendar(TradingCalendar(market="CN_A", days=(DAY,)), clock)

    async def subscribe_windows(self, *, group_id: str, symbols: Any, periods: Any, on_close: Any,
                                on_status: Any) -> Any:
        await asyncio.sleep(0.05)
        self.subs.append((on_close, on_status))
        ack = WindowSubscribeAck(subscription_id=f"sub{len(self.subs)}", feed_instance=self.feed_instance or "x",
                                 base_feed_seq=0, symbols=tuple(symbols), periods=tuple(periods),
                                 session_template_ver="t", effective_from_us=0)

        class Sub:
            def __init__(self) -> None:
                self.ack = ack

            async def close(self) -> None:
                return None

        return Sub()

    async def close(self) -> None:
        return None


def test_feed_changed_right_after_welcome_attaches_each_window_once(strategy_site: Any, tmp_path: Path) -> None:
    out = tmp_path / "out.jsonl"
    clients: list[SlowFakeClient] = []

    def factory(client_id: str, clock: Any) -> SlowFakeClient:
        clients.append(SlowFakeClient())
        return clients[-1]

    class Clock:
        def now_us(self) -> int:
            return at_us(DAY, "10:00:00") + _wall() % 1_000_000

    async def main_() -> tuple[int, int, list[dict[str, Any]], Any]:
        host, task, srv, sw = await _pair(data_client_factory=factory, clock=Clock())
        params = {"out": str(out), "window_symbols": ["600519.SH"], "start_delay_ms": 300}
        srv.conn.start_init(_init(params), now_us=_wall())
        await srv.flush()
        await srv.until_hello()
        srv.conn.accept(_welcome(1000), now_us=_wall())
        srv.conn.send(FeedChanged(addr="127.0.0.1:9999", instance="i2"), now_us=_wall())
        await srv.flush()
        await srv.pump(1.0)
        on_close = clients[0].subs[0][0]
        end = at_us(DAY, "10:05:00")
        sl = PeriodSlice(period="5m", start_us=end - 300_000_000, end_us=end, bars=(), missing=(), complete=True,
                         seal_reason="DEADLINE")
        await on_close(WindowClose(subscription_id="sub1", feed_instance="i2", feed_seq=1, delivered_upto=1,
                                   group_id="w1", trading_day=DAY, end_us=end, released_us=end + 1, slices=(sl,),
                                   complete=True))
        await srv.pump(0.3)
        srv.conn.close(LinkCode.E_FENCED, "stop", now_us=_wall())
        await srv.flush()
        rc = await asyncio.wait_for(task, 10)
        sw.close()
        return rc, sum(len(c.subs) for c in clients), _records(out), host.calendar

    rc, n_subs, recs, calendar = asyncio.run(main_())
    assert rc == exitcodes.OK and len(clients) == 1 and n_subs == 1
    assert [r["kind"] for r in recs].count("bar_close") == 1 and calendar is not None
