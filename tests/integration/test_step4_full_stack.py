"""Full-stack simulation E2E: real qp-exec (`qp exec run` assembly: SimBrokerPort + SimClock + RefCache + qp_monitor
reconciler/watchdog + qp-data child) + a real `qp_cli.host` strategy child + qp-web served by uvicorn over real
HTTP/SSE against the live qp-ctl port + the `qp admin` CLI as a subprocess.

(a) strategy target -> sim fill -> qp-web view + SSE `upd` -> qp-web pause -> resume_preview -> MANUAL resume ->
    drained shutdown (STOPPED_CLEAN);
(b) qp_monitor sees an unauthorized owner -> freeze -> qp-web shows MANUAL_HOLD -> `qp admin barrier-close` with
    a multi-line CSV evidence file clears it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from qp_broker_sim import SimBrokerPort
from qp_cli import exitcodes
from qp_cli.commands.exec import init_db, run_exec
from qp_cli.config import PlatformConfig, load_config
from qp_cli.runstate import ExecStatusFile
from qp_contracts.ctl.actions import AccountReqParams, ActivityParams, StrategyOptParams
from qp_contracts.enums import OrderBiz
from qp_contracts.model.market import Bar
from qp_contracts.model.target import (
    BookConfig,
    DirectLimitParams,
    ExecProfile,
    ProfileBounds,
    RouteEntry,
    UniverseConfig,
)
from qp_contracts.money import E4, E8
from qp_exec.app import ExecRuntime, LaunchSpec
from qp_exec.ctl import book_config_body
from qp_exec.journal import strategies
from qp_exec.link import SpawnRegistration

uvicorn = pytest.importorskip("uvicorn")
from qp_web.meta import Expected  # noqa: E402 - only importable with the server extra
from qp_web.runtime import WebConfig  # noqa: E402
from qp_web.server import create_app  # noqa: E402
from qp_web.views import canonical_key  # noqa: E402

SYM = "600519.SH"
CAP = 500_000 * E4
# qp-web answers a view whose first read-through is still in flight with `503 E_VIEW_PENDING` (Retry-After: 1).
VIEW_PENDING_WAIT_S = 20.0

STRATEGY = r"""
import json
import msgspec
from qp_contracts.model.target import StrategyTarget, TargetLeg
from qp_contracts.model.trigger import TriggerPlan


class Params(msgspec.Struct, frozen=True, kw_only=True):
    out: str = ""
    qty: int = 200


def _log(ctx, kind, **fields):
    with open(ctx.params.out, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"kind": kind, **fields}, sort_keys=True) + "\n")


class Strat:
    async def on_start(self, ctx):
        _log(ctx, "start")
        ack = await ctx.submit(StrategyTarget(
            strategy_id=ctx.strategy_id, book=ctx.book, generation=ctx.generation,
            target_id=ctx.next_target_id(), mode="FULL",
            legs=(TargetLeg(symbol="600519.SH", qty=ctx.params.qty, limit_px_e4=100_000),),
            asof_us=ctx.clock.now_us(), ttl_ms=120_000))
        _log(ctx, "ack", status=ack.status, code=ack.code)

    async def on_target_status(self, ctx, status):
        _log(ctx, "status", target_id=status.target_id, state=status.state)

    async def on_stop(self, ctx):
        _log(ctx, "stop")


class Entry:
    Params = Params

    def create(self):
        return Strat()

    def trigger_plan(self, params):
        return TriggerPlan()


ENTRY = Entry()
"""

TOML = """
[platform]
env = "sim"
execution_group = "g1"
home = "."
trading_day = "{day}"

[exec]
db = "data/exec.db"
broker_id = "sim"
gateway_id = "gw1"
identity = "qpx-g1"
monitor_identity = "qpm-g1"
ctl_port = 0

[[exec.accounts]]
account_id = "a1"
account_type = "STOCK"
entity_id = "E1"
capital_cap_e4 = 5000000000

[exec.fees]
schedule_id = "cn_a"
[[exec.fees.components]]
name = "COMMISSION"
side = "BOTH"
rate_e8 = 25000
min_e4 = 50000

[data]
enabled = true

[sim]
calendar = ["{day}"]
start = "{start}"
[[sim.instruments]]
symbol = "600519.SH"
exchange = "SH"
inst_class = "MAIN"
tick_e4 = 100
up_limit_e4 = 110000
down_limit_e4 = 90000
lot = 100
ref_px_e4 = 100000

[web]
argv = ["/nonexistent/qp-web"]
"""


def _book() -> BookConfig:
    return BookConfig(
        book="main",
        capital_e4=CAP,
        routes=(RouteEntry(account_id="a1", share_e8=E8, allocation_e4=CAP),),
        universe=UniverseConfig(),
        enabled_biz=(OrderBiz.BUY, OrderBiz.SELL),
        exec_default=ExecProfile(name="dl", params=DirectLimitParams(price_anchor="LIMIT")),
        exec_allowed={"dl": ProfileBounds(algo="DirectLimit")},
        max_gross_e4=CAP,
        max_name_e4=CAP,
        max_daily_buy_e4=CAP,
        max_orders_per_min=60,
        max_open_orders=20,
        max_cancels_per_min=60,
        max_signal_age_ms=30_000,
        max_ttl_ms=120_000,
    )


@dataclass
class HostLauncher:
    site: Path
    logs: Path

    def launch_spec(self, reg: SpawnRegistration) -> LaunchSpec:
        return LaunchSpec(
            argv=(sys.executable, "-m", "qp_cli.host", "--log-file", str(self.logs / f"{reg.strategy_id}.log")),
            env=dict(os.environ, PYTHONPATH=str(self.site)),
            crash_log=self.logs / f"{reg.strategy_id}.crash.log",
        )


async def until(pred: Callable[[], Any], what: str, timeout: float = 30.0) -> Any:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        got = pred()
        if isinstance(got, Awaitable):
            got = await got
        if got:
            return got
        if loop.time() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.05)


# ---------------------------------------------------------------------------- minimal HTTP/1.1 + SSE client


async def _read_head(reader: asyncio.StreamReader) -> tuple[int, dict[str, str]]:
    head = await reader.readuntil(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status, headers


async def _chunks(reader: asyncio.StreamReader) -> AsyncIterator[bytes]:
    while True:
        size = int((await reader.readuntil(b"\r\n")).strip(), 16)
        if size == 0:
            return
        data = await reader.readexactly(size)
        await reader.readexactly(2)
        yield data


@dataclass
class Web:
    port: int

    def _req(self, method: str, path: str, body: bytes, extra: dict[str, str]) -> bytes:
        hdrs = {"Host": f"127.0.0.1:{self.port}", "Connection": "close", **extra}
        if method == "POST":
            hdrs.update({"Content-Type": "application/json", "X-QP-Web": "1", "Content-Length": str(len(body))})
        head = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items()) + "\r\n"
        return head.encode("latin-1") + body

    async def call(
        self, method: str, path: str, body: Any = None, headers: dict[str, str] | None = None
    ) -> tuple[int, Any]:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            raw = b"" if body is None else json.dumps(body).encode()
            writer.write(self._req(method, path, raw, headers or {}))
            await writer.drain()
            status, hdrs = await _read_head(reader)
            if hdrs.get("transfer-encoding") == "chunked":
                payload = b"".join([c async for c in _chunks(reader)])
            else:
                payload = await reader.readexactly(int(hdrs.get("content-length", "0")))
            return status, (json.loads(payload) if payload else None)
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def get(self, path: str, **headers: str) -> Any:
        status, body = await self.call("GET", path, headers={k.replace("_", "-"): v for k, v in headers.items()})
        assert status == 200, (path, status, body)
        return body

    async def view(self, name: str, params: Any = None, **headers: str) -> Any:
        """GET a view; only qp-web's transient `503 E_VIEW_PENDING` (first read still in flight) is retried."""
        key = name if params is None else canonical_key(name, params)
        path = f"/api/views/{key}"
        hdrs = {k.replace("_", "-"): v for k, v in headers.items()}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + VIEW_PENDING_WAIT_S
        while True:
            status, body = await self.call("GET", path, headers=hdrs)
            pending = status == 503 and isinstance(body, dict) and body.get("code") == "E_VIEW_PENDING"
            if not pending or loop.time() > deadline:
                assert status == 200, (path, status, body)
                return body["data"]
            await asyncio.sleep(0.2)

    async def ctx(self) -> dict[str, str]:
        c = (await self.get("/api/meta"))["exec"]["connected"]
        return {k: c[k] for k in ("env", "execution_group", "db_id", "boot_seq")}

    async def write(self, route: str, key: str, scope: str, params: dict[str, Any]) -> tuple[int, Any]:
        body = {"ctx": await self.ctx(), "request_key": key, "scope_key": scope, "params": params}
        return await self.call("POST", f"/api/actions/{route}", body)


@dataclass
class Sse:
    """One `/api/events` stream; events are collected by a background reader task."""

    web: Web
    events: list[tuple[str, Any]] = field(default_factory=list)
    _task: asyncio.Task[None] | None = None
    _writer: asyncio.StreamWriter | None = None

    async def open(self) -> str:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.web.port)
        self._writer = writer
        writer.write(self.web._req("GET", "/api/events", b"", {"Accept": "text/event-stream"}))
        await writer.drain()
        status, _ = await _read_head(reader)
        assert status == 200

        async def pump() -> None:
            buf = b""
            async for chunk in _chunks(reader):
                buf += chunk
                while b"\n\n" in buf:
                    frame, buf = buf.split(b"\n\n", 1)
                    lines = dict(line.split(": ", 1) for line in frame.decode().split("\n") if ": " in line)
                    if "event" in lines:
                        self.events.append((lines["event"], json.loads(lines.get("data", "null"))))

        self._task = asyncio.get_running_loop().create_task(pump())
        hello = await until(lambda: next((d for e, d in self.events if e == "hello"), None), "SSE hello")
        return str(hello["client_id"])

    def upd_count(self, key: str) -> int:
        return sum(1 for e, d in self.events if e == "upd" and d["key"] == key)

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(BaseException):
                await self._task
        if self._writer is not None:
            self._writer.close()


# ---------------------------------------------------------------------------- stack


@dataclass
class Stack:
    cfg: PlatformConfig
    rt: ExecRuntime
    exec_task: asyncio.Task[int]
    web: Web
    server: Any
    serve: asyncio.Task[None]
    out: Path

    @property
    def sim(self) -> SimBrokerPort:
        broker = self.rt.broker
        assert isinstance(broker, SimBrokerPort)
        return broker

    def records(self) -> list[dict[str, Any]]:
        return [json.loads(x) for x in self.out.read_text().splitlines()] if self.out.exists() else []

    async def stop_web(self) -> None:
        self.server.should_exit = True
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(self.serve, 10)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextlib.asynccontextmanager
async def full_stack(tmp: Path) -> AsyncIterator[Stack]:
    local = datetime.now(UTC) + timedelta(hours=8)
    home = tmp / "home"
    home.mkdir(parents=True)
    (home / "qp.toml").write_text(
        TOML.format(day=local.strftime("%Y%m%d"), start=local.strftime("%H:%M:%S")), encoding="utf-8"
    )
    cfg = load_config(home / "qp.toml")
    assert init_db(cfg) == exitcodes.OK
    site = tmp / "site"
    pkg = site / "qp_e2e_strat"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(STRATEGY, encoding="utf-8")
    info = site / "qp_e2e_strat-0.1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: qp_e2e_strat\nVersion: 0.1.0\n", encoding="utf-8")
    (info / "entry_points.txt").write_text("[quant_platform.strategies]\ne2e = qp_e2e_strat:ENTRY\n", encoding="utf-8")
    (info / "RECORD").write_text("", encoding="utf-8")
    started: list[ExecRuntime] = []
    exec_task = asyncio.get_running_loop().create_task(
        run_exec(cfg, launcher=HostLauncher(site, tmp / "logs"), stop=asyncio.Event(), on_started=started.append)
    )
    await until(lambda: started or exec_task.done(), "qp-exec start")
    assert started, f"qp-exec exited early rc={exec_task.result() if exec_task.done() else None}"
    rt = started[0]
    status = await until(lambda: ExecStatusFile.load(cfg.status_path), "status file")
    ctl_port = int(str(status.ctl_addr).rsplit(":", 1)[1])
    port = _free_port()
    expected = Expected(env="sim", execution_group="g1", db_id=rt.journal.db_id)
    app = create_app(port=port, expected=expected, config=WebConfig(port=port, expected=expected, ctl_port=ctl_port))
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="on", http="h11", loop="none", log_level="error")
    )
    serve = asyncio.get_running_loop().create_task(server.serve())
    await until(lambda: server.started, "uvicorn")
    st = Stack(cfg, rt, exec_task, Web(port), server, serve, tmp / "strategy.jsonl")
    try:
        await until(_link_live(st.web), "qp-web link live")
        yield st
    finally:
        await st.stop_web()
        if not exec_task.done():
            await rt.close()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(exec_task, 30)


def _link_live(web: Web) -> Callable[[], Awaitable[bool]]:
    async def check() -> bool:
        meta = await web.get("/api/meta")
        conn = meta["exec"]["connected"]
        return meta["exec"]["state"] == "live" and conn is not None and "resume_preview" in conn["capabilities"]

    return check


def _deploy(st: Stack) -> None:
    params = json.dumps({"out": str(st.out), "qty": 200}, sort_keys=True, separators=(",", ":"))
    with st.rt.journal.transaction() as uow:
        strategies.ensure_strategy(uow, "s1")
        ph = strategies.put_blob(uow, "PARAMS", params)
        bh = strategies.put_blob(uow, "BOOK_CONFIG", book_config_body(_book()))
        spec = strategies.GenerationSpec("e2e", "a" * 64, "e" * 64, ph, bh)
        strategies.register_generation(uow, "s1", spec, None)
        strategies.activate_generation(uow, strategies.ActivationRequest("s1", 1, None, None, {"a1": CAP}))
    st.rt.c.ops.seed_book_cash("s1", 1)


def _fill_bar(st: Stack) -> None:
    """One base execution bar starting at the resting order's eligibility, ending just ahead of sim time."""
    ex = st.sim.exchange
    start = max(o.eligible_from_us for o in ex.orders.values() if o.symbol == SYM)
    end = max(start, ex.now()) + 300_000
    ex.schedule_bars(
        [
            Bar(
                symbol=SYM,
                period="1m",
                bar_start_us=start,
                bar_end_us=end,
                open_e4=100_000,
                high_e4=100_200,
                low_e4=99_800,
                close_e4=100_000,
                volume=100_000,
                amount_e4=100_000 * 100_000,
                source="sim",
                src_gen=0,
                derivation="NATIVE",
                final=True,
                complete=True,
            )
        ]
    )


async def _shutdown_clean(st: Stack) -> None:
    status, body = await st.web.write("shutdown", "e2e-shutdown-1", "GLOBAL", {"reason": "eod"})
    assert status == 200 and body["result"]["status"] == "ACCEPTED", body
    assert await asyncio.wait_for(st.exec_task, 60) == exitcodes.OK
    final = ExecStatusFile.load(st.cfg.status_path)
    assert final is not None and final.lifecycle_state == "STOPPED_CLEAN"


# ---------------------------------------------------------------------------- (a)


def test_strategy_fill_live_view_pause_preview_resume_and_drained_shutdown(tmp_path: Path) -> None:
    async def main() -> None:
        async with full_stack(tmp_path) as st:
            web = st.web
            _deploy(st)
            sse = Sse(web)
            client = await sse.open()
            trades_key = canonical_key("activity", ActivityParams(kind="trades"))
            ledger_key = canonical_key("book_ledger", AccountReqParams(account_id="a1"))
            status, body = await web.call(
                "POST", "/api/subscriptions", {"client_id": client, "rev": "1", "keys": [trades_key, ledger_key]}
            )
            assert status == 200 and body["keys_accepted"] == "2", body

            cat = await web.view("strategy_catalog", StrategyOptParams(strategy_id="s1"))
            desired_ver = cat["items"][0]["desired_ver"]
            status, body = await web.write(
                "strat-start",
                "e2e-start-1",
                "STRATEGY:s1",
                {"strategy_id": "s1", "generation": "1", "expected_desired_ver": desired_ver},
            )
            assert status == 200 and body["origin"] == "exec", body
            await until(lambda: any(r["kind"] == "ack" for r in st.records()), "strategy ack", 60)
            assert [r["status"] for r in st.records() if r["kind"] == "ack"] == ["ACCEPTED"]
            await until(lambda: any(o.symbol == SYM for o in st.sim.exchange.orders.values()), "order at broker")

            seen = sse.upd_count(trades_key)
            _fill_bar(st)

            async def filled() -> bool:
                led = await web.view("book_ledger", AccountReqParams(account_id="a1"))
                return any(r["symbol"] == SYM and r["total_qty"] == "200" for r in led["position_rows"])

            await until(filled, "ledger position 200 in qp-web", 30)
            await until(lambda: sse.upd_count(trades_key) > seen, "SSE upd for trades")
            trades = await web.view("activity", ActivityParams(kind="trades"))
            assert [(t["account_id"], t["symbol"]) for t in trades["items"]] == [("a1", SYM)]
            sessions = await web.view("strategy_sessions")
            (row,) = sessions["items"]
            assert row["strategy_id"] == "s1" and row["loop_lag_ms"] is not None
            assert [t["target_id"] for t in row["current_targets"]] == ["1"]

            # qp-data stdio health frames and the monitor reach runtime_info through qp-web
            async def wired() -> bool:
                info = await web.view("runtime_info")
                return (
                    info["data"]["proc_state"] == "LIVE"
                    and info["data"]["obs"]["state"] == "OK"
                    and (info["recon"]["obs"]["state"] == "OK")
                )

            await until(wired, "runtime_info data + recon wired", 30)
            subs = await web.view("data_subscribers")
            assert [d["strategy_id"] for d in subs["items"]] == ["s1"]

            status, body = await web.write("pause", "e2e-pause-1", "GLOBAL", {"reason": "ops", "cancel_open": False})
            assert status == 200, body
            pause_id, pause_ver = body["result"]["pause_id"], body["result"]["pause_ver"]
            prev_key = f"resume_preview?pause_id={pause_id}&pause_ver={pause_ver}"
            preview = await web.view(prev_key, **{"QP-Read": "fresh"})
            assert preview["complete"] and preview["last_gate"], preview
            assert [(p["strategy_id"], p["account_id"]) for p in preview["paths"]] == [("s1", "a1")]
            assert preview["pause"]["pause_id"] == pause_id
            status, again = await web.call(
                "POST",
                "/api/actions/resume-preview",
                {"pause_id": pause_id, "pause_ver": pause_ver, "expect_digest": preview["evidence_digest"]},
            )
            assert status == 200, again

            status, body = await web.write(
                "resume-manual",
                "e2e-resume-1",
                "GLOBAL",
                {"pause_id": pause_id, "pause_ver": pause_ver, "reason": "ok"},
            )
            assert status == 200 and body["result"]["pause_id"] == pause_id, body
            receipt = await web.get("/api/receipts/e2e-resume-1")
            assert receipt["receipt"]["state"] == "COMMITTED" and receipt["receipt"]["pause"] == body["result"]
            risk = await web.view("risk_and_queues")
            assert all(p["kind"] != "MANUAL" for p in risk["pauses"])

            await sse.close()
            await _shutdown_clean(st)
            assert st.records()[-1]["kind"] == "stop"

    asyncio.run(main())


# ---------------------------------------------------------------------------- (b)


def test_monitor_freeze_shows_manual_hold_and_admin_barrier_close_clears_it(tmp_path: Path) -> None:
    async def main() -> None:
        async with full_stack(tmp_path) as st:
            web = st.web
            await until(lambda: st.rt.monitor is not None, "monitor started")
            st.sim.exchange.inject_unauthorized_owner_event(
                "a1", owner="qpx-intruder", cid="20260401:9:000001", symbol=SYM, qty=100, price_e4=100_000
            )

            async def held() -> Any:
                view = await web.view("barriers")
                return next((b for b in view["barriers"] if b["state"] == "MANUAL_HOLD"), None)

            barrier = await until(held, "MANUAL_HOLD barrier in qp-web", 30)
            assert (barrier["account_id"], barrier["scope_level"], barrier["reason"]) == (
                "a1",
                "ACCOUNT",
                "monitor_freeze",
            )
            assert barrier["domain"]["identity"] == "qpx-g1" and barrier["segment"] is not None
            gates = await web.view("account_gates")
            assert gates["items"][0]["gate_open"] is False

            evidence = tmp_path / "broker-terminal.csv"
            evidence.write_bytes(b"account,symbol,open_orders\r\na1,600519.SH,0\nchecked\tby,ops\x7f\n")
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "qp_cli",
                "admin",
                "barrier-close",
                "--config",
                str(st.cfg.path),
                "--account",
                "a1",
                "--barrier-id",
                barrier["barrier_id"],
                "--barrier-ver",
                barrier["state_ver"],
                "--evidence",
                str(evidence),
                "--reason",
                "intruder order verified cancelled",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(proc.communicate(), 60)
            assert proc.returncode == 0, (out, err)
            assert json.loads(out.decode().strip().splitlines()[-1])["ok"] is True

            async def cleared() -> bool:
                view = await web.view("barriers")
                gate = (await web.view("account_gates"))["items"][0]
                return not view["barriers"] and gate["gate_open"] is True

            await until(cleared, "barrier closed and gate reopened", 30)
            base = await web.view("baselines")
            assert [b["barrier_id"] for b in base["manual_baselines"]] == [barrier["barrier_id"]]
            await _shutdown_clean(st)

    asyncio.run(main())
