"""Sim full-stack acceptance: released wheelhouse -> sealed env -> `sma_cross` trades on the synthetic sim market.

Real `qp exec run` assembly (SimBrokerPort + SimClock + RefCache + monitor + a `qp data run` child serving
`data.source = "sim"` on the sim clock via `--clock-offset-us=<negative>`), a real strategy host launched from an
environment built by `EnvBuilder` out of `tools/release_wheelhouse.py` wheels, and every operator step over qp-ctl:
`strat_deploy` -> `strat_switch` -> `strat_start`, then `shutdown` exactly like `qp down`.

The constants (seed `SEED`, 2 days, 09:29:50 start) were searched once so that `sma_cross(fast=2, slow=3, 1m)` goes
long at a window close W <= 09:33, keeps the same map at W+1m (no superseding target), and the first bar an order sent
after W may fill on -- the first bar with `bar_start >= order time`, i.e. [W+1m, W+2m): two bars of latency -- has a
low at or below the limit (the window close). The first trade is therefore at W+2m (`FIRST_FILL_US`), pinned by the
pure-compute oracle `test_sim_constants_fill_within_two_bars`.

The end-to-end run is opt-in (about 3.5 minutes of wall clock, real subprocesses): set QP_SIM_E2E=1 for an offline
environment install (`uv pip install --offline`: the locked `msgspec` must already be in the local uv cache as an
index download -- `uv sync --locked` alone does not put it there -- its hash still required), or QP_NET_TESTS=1 for
the plain online install. The pure-compute oracle always runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pytest
from typing_extensions import override

from qp_broker_sim import SimBrokerPort
from qp_cli import exitcodes
from qp_cli.commands.exec import init_db, run_exec
from qp_cli.commands.up import _shutdown_exec
from qp_cli.config import PlatformConfig, load_config
from qp_cli.ctlclient import CtlSession
from qp_cli.deploy.builder import BuildRequest, EnvBuilder, InstallPlan, UvInstaller, env_python, install_argv
from qp_cli.deploy.wheelhouse import file_sha256
from qp_cli.runstate import ExecStatusFile
from qp_cli.sim_market import build_market
from qp_contracts.ctl.actions import (
    AccountOptParams,
    AccountReqParams,
    ActivityParams,
    EmptyParams,
    OperationQueryParams,
    StratDeployParams,
    StrategyOptParams,
    StratStartParams,
    StratSwitchParams,
)
from qp_contracts.enums import OrderBiz, Side
from qp_contracts.model.target import (
    BookConfig,
    DirectLimitParams,
    ExecProfile,
    GenerationSpec,
    ProfileBounds,
    RouteEntry,
    UniverseConfig,
)
from qp_contracts.money import E4, E8
from qp_contracts.rules import at_us
from qp_data.sources.synthetic import SyntheticMarket
from qp_exec.app import ExecRuntime
from qp_exec.ctl import book_config_body
from qp_exec.journal.canonical import canonical_json, sha256_hex

REPO_ROOT = Path(__file__).resolve().parents[2]
DAY = "20261216"
PREV_DAY = "20261215"
SH, SZ = "600519.SH", "000001.SZ"
CAP = 500_000 * E4
OPEN_US = at_us(DAY, "09:30:00")
SEED = 17
# First possible trade: two bars after the first long window close, 09:31 (see the module docstring).
FIRST_FILL_US = at_us(DAY, "09:33:00")
DEADLINE_US = at_us(DAY, "09:36:00")
FAST, SLOW, LOTS = 2, 3, 1
PARAMS = {"symbols": [SH, SZ], "period": "1m", "fast": FAST, "slow": SLOW, "lots": LOTS, "ttl_ms": 180_000}

TOML = f"""
[platform]
env = "sim"
execution_group = "g1"
home = "."
trading_day = "{DAY}"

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
capital_cap_e4 = {CAP}

[exec.fees]
schedule_id = "cn_a"
[[exec.fees.components]]
name = "COMMISSION"
side = "BOTH"
rate_e8 = 25000
min_e4 = 50000

[sim]
calendar = ["{PREV_DAY}", "{DAY}"]
start = "09:29:50"

[sim.market]
seed = {SEED}
max_dev_bp = 500

[[sim.instruments]]
symbol = "{SH}"
exchange = "SH"
inst_class = "MAIN"
tick_e4 = 100
up_limit_e4 = 16500000
down_limit_e4 = 13500000
lot = 100
ref_px_e4 = 15000000

[[sim.instruments]]
symbol = "{SZ}"
exchange = "SZ"
inst_class = "MAIN"
tick_e4 = 100
up_limit_e4 = 132000
down_limit_e4 = 108000
lot = 100
ref_px_e4 = 120000

[data]
enabled = true
source = "sim"
calendar = ["{PREV_DAY}", "{DAY}"]
symbols = ["{SH}", "{SZ}"]

[web]
argv = ["/nonexistent/qp-web"]
"""


class _CacheInstaller(UvInstaller):
    """`EnvBuilder`'s uv installer; offline (QP_NET_TESTS unset) the locked wheels come from the local uv cache."""

    @override
    def install(self, root: Path, plan: InstallPlan, *, cancelled: Callable[[], bool]) -> None:
        argv = install_argv(self._uv, env_python(root), plan)
        if _offline():
            argv.append("--offline")
        self._run(argv, "INSTALL", cancelled)


def _offline() -> bool:
    return os.environ.get("QP_NET_TESTS") != "1"


def _e2e_enabled() -> bool:
    return os.environ.get("QP_SIM_E2E") == "1" or not _offline()


def _release(out: Path) -> dict[str, Any]:
    # Offline, `uv build` resolves the build backend from the local uv cache only.
    env = {**os.environ, "UV_OFFLINE": "1"} if _offline() else None
    proc = subprocess.run(  # noqa: S603 -- fixed argv
        [sys.executable, str(REPO_ROOT / "tools" / "release_wheelhouse.py"), "--out", str(out), "--no-deps-download"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    summary: dict[str, Any] = json.loads(proc.stdout)
    return summary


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
        max_ttl_ms=300_000,
    )


async def until(pred: Callable[[], Any], what: str, timeout: float = 30.0, every: float = 0.25) -> Any:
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
        await asyncio.sleep(every)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A reaped child is gone; a zombie still answers signal 0, so also look at its state where /proc exists.
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        with contextlib.suppress(OSError):
            return stat.read_text().split(") ", 1)[1][:1] != "Z"
    return True


async def _op_done(sess: CtlSession, op_id: str, what: str) -> None:
    async def done() -> Any:
        op = await sess.read("operation", OperationQueryParams(operation_id=op_id))
        return op if op.state != "RUNNING" else None

    op = await until(done, what, 60)
    assert op.state == "SUCCEEDED", (what, op)


async def _deploy_and_start(sess: CtlSession, spec: GenerationSpec, params_canonical: str) -> None:
    dep = await sess.write(
        "strat_deploy",
        StratDeployParams(strategy_id="s1", spec=spec, params_canonical=params_canonical, book_config=_book()),
        scope_key="STRATEGY:s1",
        request_key="b4-deploy-1",
    )
    assert dep.generation == 1
    sw = await sess.write(
        "strat_switch",
        StratSwitchParams(strategy_id="s1", target_generation=1),
        scope_key="STRATEGY:s1",
        request_key="b4-switch-1",
    )
    await _op_done(sess, sw.operation_id, "strat_switch")
    cat = await sess.read("strategy_catalog", StrategyOptParams(strategy_id="s1"))
    (item,) = cat.items
    assert item.active_generation == 1, item
    st = await sess.write(
        "strat_start",
        StratStartParams(strategy_id="s1", generation=1, expected_desired_ver=item.desired_ver),
        scope_key="STRATEGY:s1",
        request_key="b4-start-1",
    )
    await _op_done(sess, st.operation_id, "strat_start")


@dataclass(frozen=True)
class SimOracle:
    window_end_us: int  # W: the first window close with a long leg
    desired: dict[str, int]
    fill_symbol: str
    first_fill_us: int  # W + 2m


def _sim_market(home: Path, seed: int = SEED) -> SyntheticMarket:
    """The exact `SyntheticMarket` qp-data and the sim exchange build from `TOML` (with `seed`)."""
    home.mkdir(parents=True, exist_ok=True)
    (home / "qp.toml").write_text(TOML.replace(f"seed = {SEED}\n", f"seed = {seed}\n"), encoding="utf-8")
    cfg = load_config(home / "qp.toml")
    assert cfg.sim is not None
    return build_market(cfg, cfg.sim.instruments)


def _sma_view(market: SyntheticMarket, end_us: int) -> tuple[dict[str, int], dict[str, int]]:
    """`sma_cross` at the window closing at `end_us`: the last `slow` closes (previous day included)."""
    fast, slow, lot_qty = FAST, SLOW, LOTS * 100
    desired: dict[str, int] = {}
    last: dict[str, int] = {}
    for sym in (SH, SZ):
        closes = [b.close_e4 for d in (PREV_DAY, DAY) for b in market.minute_bars(sym, d) if b.bar_end_us <= end_us]
        closes = closes[-slow:]
        desired[sym] = lot_qty if sum(closes[-fast:]) * slow > sum(closes) * fast else 0
        last[sym] = closes[-1]
    return desired, last


def sim_oracle(market: SyntheticMarket) -> SimOracle | None:
    """First long window W <= 09:33 whose map is unchanged at W+1m and whose bar [W+1m, W+2m) fills a long leg."""
    minute = 60_000_000
    for hms in ("09:31:00", "09:32:00", "09:33:00"):
        w = at_us(DAY, hms)
        desired, last = _sma_view(market, w)
        if not any(desired.values()):
            continue
        if _sma_view(market, w + minute)[0] != desired:
            return None  # a superseding target would cancel the resting order before it can fill
        for sym in sorted(s for s, q in desired.items() if q > 0):
            bar = next(b for b in market.minute_bars(sym, DAY) if b.bar_start_us == w + minute)
            # Synthetic execution bars are complete; 10% participation must cover one lot.
            if bar.low_e4 <= last[sym] and bar.volume * 1000 // 10_000 >= 100:
                return SimOracle(w, desired, sym, bar.bar_end_us)
        return None
    return None


def test_sim_constants_fill_within_two_bars(tmp_path: Path) -> None:
    oracle = sim_oracle(_sim_market(tmp_path / "home"))
    assert oracle is not None
    assert oracle.window_end_us <= at_us(DAY, "09:33:00")
    assert oracle.first_fill_us == oracle.window_end_us + 120_000_000 == FIRST_FILL_US
    assert FIRST_FILL_US <= at_us(DAY, "09:35:00") < DEADLINE_US


@pytest.mark.skipif(
    not _e2e_enabled(),
    reason="slow sim full-stack e2e: set QP_SIM_E2E=1 (offline, locked wheels in the uv cache) or QP_NET_TESTS=1",
)
def test_sma_cross_trades_on_the_sim_market_end_to_end(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    # 1. Release + sealed environment, before qp-exec starts: the sim clock runs from boot.
    out = home / "wheelhouse"
    summary = _release(out)
    wheel = out / summary["strategy"]["wheel"]
    hosts = tuple(sorted((out / "host").glob("*.whl")))
    built = EnvBuilder(home, installer=_CacheInstaller()).build(
        BuildRequest(strategy_wheel=wheel, host_wheels=hosts, mode="online", wheelhouse=out)
    )
    describe = json.loads((built.path / "describe.json").read_text(encoding="utf-8"))
    assert "sma_cross" in [e["name"] for e in describe["entry_points"]]

    (home / "qp.toml").write_text(TOML, encoding="utf-8")
    cfg = load_config(home / "qp.toml")
    assert init_db(cfg) == exitcodes.OK
    params_canonical = canonical_json(PARAMS)
    spec = GenerationSpec(
        wheel_sha256=file_sha256(wheel),
        entry_point="sma_cross",
        env_id=built.env_id,
        params_hash=sha256_hex(params_canonical),
        book_cfg_hash=sha256_hex(book_config_body(_book())),
    )
    asyncio.run(_run(cfg, spec, params_canonical))


async def _run(cfg: PlatformConfig, spec: GenerationSpec, params_canonical: str) -> None:
    started: list[ExecRuntime] = []
    exec_task = asyncio.get_running_loop().create_task(run_exec(cfg, stop=asyncio.Event(), on_started=started.append))
    await until(lambda: started or exec_task.done(), "qp-exec start", 60)
    assert started, f"qp-exec exited early rc={exec_task.result() if exec_task.done() else None}"
    rt = started[0]
    sess: CtlSession | None = None
    try:
        status = await until(lambda: ExecStatusFile.load(cfg.status_path), "status file")
        assert status.ctl_addr is not None
        sess = await CtlSession.connect(status.ctl_addr, env="sim", execution_group="g1")
        await _accept(cfg, rt, sess, spec, params_canonical)
        await sess.close()
        sess = None
        # 5. Clean shutdown exactly like `qp down` (drain, then the ctl connection closes).
        info = await _runtime_info_children(cfg)
        assert await _shutdown_exec(cfg, status, reason="eod", wait_s=90) == exitcodes.OK
        assert await asyncio.wait_for(exec_task, 60) == exitcodes.OK
        final = ExecStatusFile.load(cfg.status_path)
        assert final is not None and final.lifecycle_state == "STOPPED_CLEAN"
        await until(lambda: not [p for p in info if _pid_alive(p)], "child processes gone", 15)
        others = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        assert not others, others
    finally:
        if sess is not None:
            await sess.close()
        if not exec_task.done():
            await rt.close()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(exec_task, 30)


async def _runtime_info_children(cfg: PlatformConfig) -> list[int]:
    status = ExecStatusFile.load(cfg.status_path)
    assert status is not None and status.ctl_addr is not None
    sess = await CtlSession.connect(status.ctl_addr, env="sim", execution_group="g1")
    try:
        info = await sess.read("runtime_info", EmptyParams())
    finally:
        await sess.close()
    pids = [c.pid for c in info.children if c.pid]
    assert {c.kind for c in info.children if c.pid} == {"data", "strategy"}, info.children
    return pids


async def _accept(
    cfg: PlatformConfig, rt: ExecRuntime, sess: CtlSession, spec: GenerationSpec, params_canonical: str
) -> None:
    # 2. qp-data runs on the sim clock (negative offset: the trading day is in the past) and its source turns OK.
    data_argv = rt.ports.data_launch.argv if rt.ports.data_launch is not None else ()
    assert any(a.startswith("--clock-offset-us=-") for a in data_argv), data_argv
    assert rt.clock() < OPEN_US

    async def data_ok() -> Any:
        info = await sess.read("runtime_info", EmptyParams())
        d = info.data
        ok = d.obs.state == "OK" and d.sources and all(s.status == "OK" for s in d.sources)
        return info if ok else None

    info = await until(data_ok, "qp-data health OK", 60)
    assert [s.source_id for s in info.data.sources] == ["sim_signal"]

    # 3. Operator chain over qp-ctl; the strategy must be up before the first 1m window closes (09:31:00 + lateness).
    await _deploy_and_start(sess, spec, params_canonical)
    assert rt.clock() < at_us(DAY, "09:31:00"), "strategy started too late for the first window"

    # 4. Within ~3 sim minutes of the open: a target, an order and a trade.
    async def activity(kind: Literal["targets", "orders", "trades"]) -> Any:
        return (
            await sess.read("activity", ActivityParams(kind=kind, account_id="a1" if kind != "targets" else None))
        ).items

    def ex_now() -> Any:
        broker = rt.broker
        assert isinstance(broker, SimBrokerPort)
        return broker.exchange

    async def traded() -> Any:
        if rt.clock() > DEADLINE_US:
            orders = [(o.cid, o.symbol, o.price_e4, o.state, o.eligible_from_us) for o in ex_now().orders.values()]
            raise AssertionError(f"no trade by {DEADLINE_US}: targets={await activity('targets')} orders={orders}")
        return await activity("trades")

    trades = await until(traded, "first trade", (DEADLINE_US - rt.clock()) / 1e6 + 30, every=1.0)
    targets = await activity("targets")
    orders = await activity("orders")
    assert targets and orders and trades, (targets, orders, trades)
    assert all(t.symbol in (SH, SZ) for t in trades)
    broker = rt.broker
    assert isinstance(broker, SimBrokerPort)
    ex = broker.exchange
    # Fills happen on the synthetic 1m execution bars, at their bar_end_us, within 3 sim minutes of the open.
    first = min(t.trade_us for t in ex.trades)
    assert OPEN_US < first <= at_us(DAY, "09:35:00") and first % 60_000_000 == 0, first
    assert first == FIRST_FILL_US, (first, FIRST_FILL_US)

    # Ledger: book positions equal the traded quantities; recon has verified with no anomaly; no barrier, no freeze.
    async def reconciled() -> Any:
        info = await sess.read("runtime_info", EmptyParams())
        r = info.recon
        return info if r.obs.state == "OK" and r.last_verify_us is not None and r.last_verify_us > 0 else None

    info = await until(reconciled, "recon verified OK", 60)
    assert info.recon.open_anomalies == 0 and info.data.obs.state == "OK"
    traded_qty: dict[str, int] = {}
    for t in ex.trades:
        sign = 1 if t.order.side is Side.BUY else -1
        traded_qty[t.order.symbol] = traded_qty.get(t.order.symbol, 0) + sign * t.qty
    ledger = await sess.read("book_ledger", AccountReqParams(account_id="a1"))
    held = {p.symbol: p.total_qty for p in ledger.position_rows if p.total_qty}
    at_broker = {sym: p.total for sym, p in ex.accounts["a1"].positions.items() if p.total}
    assert held == at_broker == {s: q for s, q in traded_qty.items() if q}, (held, at_broker, traded_qty)
    barriers = await sess.read("barriers", EmptyParams())
    assert barriers.barriers == ()
    gates = await sess.read("account_gates", AccountOptParams())
    assert all(g.gate_open and g.open_barriers == 0 for g in gates.items), gates
