"""Shared fixtures for qp_cli tests: a synthetic strategy distribution, synthetic wheels and a sim qp.toml.

Tests run with `--import-mode=importlib`, so helpers are exposed as fixtures rather than imported.
"""

from __future__ import annotations

import base64
import hashlib
import importlib
import sys
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

STRATEGY_MODULE = r'''
import asyncio
import json
import msgspec
from qp_contracts.model.market import HistoryRequest
from qp_contracts.model.target import StrategyTarget, TargetLeg
from qp_contracts.model.trigger import ScheduleSpec, TriggerPlan, WindowSpec

print("import-time noise that must never reach the protocol channel")


class Params(msgspec.Struct, frozen=True, kw_only=True):
    qty: int = 200
    out: str = ""
    submit_on_start: bool = False
    schedule_at: str = ""
    window_symbols: tuple[str, ...] = ()
    start_delay_ms: int = 0
    pull_mode: str = ""


def _log(ctx, kind, **fields):
    if ctx.params.out:
        with open(ctx.params.out, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"kind": kind, **fields}, sort_keys=True) + "\n")


async def _pull(ctx):
    mode = ctx.params.pull_mode
    try:
        await ctx.data.bars(symbol="600519.SH", period="1d", count=5, adjust_mode=mode)
        await ctx.data.history(HistoryRequest(
            symbols=("600519.SH",), period="1d", start_us=0, end_us=1, adjust_mode=mode))
        _log(ctx, "pull_ok", mode=mode)
    except Exception as exc:
        _log(ctx, "pull_error", error=type(exc).__name__, code=getattr(exc, "code", None), msg=str(exc))


class Strat:
    async def on_start(self, ctx):
        if ctx.params.start_delay_ms:
            await asyncio.sleep(ctx.params.start_delay_ms / 1000)
        _log(ctx, "start", strategy_id=ctx.strategy_id, generation=ctx.generation, now_us=ctx.clock.now_us())
        if ctx.params.pull_mode and not ctx.params.window_symbols:
            await _pull(ctx)
        if ctx.params.submit_on_start:
            ack = await ctx.submit(StrategyTarget(
                strategy_id=ctx.strategy_id, book=ctx.book, generation=ctx.generation,
                target_id=ctx.next_target_id(), mode="FULL",
                legs=(TargetLeg(symbol="600519.SH", qty=ctx.params.qty, limit_px_e4=100_000),),
                asof_us=ctx.clock.now_us(), ttl_ms=60_000))
            _log(ctx, "ack", status=ack.status, code=ack.code)

    async def on_target_status(self, ctx, status):
        _log(ctx, "status", target_id=status.target_id, state=status.state)

    async def on_data_status(self, ctx, ev):
        _log(ctx, "data", ev=ev.kind)

    async def on_stop(self, ctx):
        _log(ctx, "stop")

    async def on_schedule(self, ctx, ev):
        _log(ctx, "schedule", id=ev.id, scheduled_us=ev.scheduled_us)

    async def on_bar_close(self, ctx, ev):
        _log(ctx, "bar_close", id=ev.id, complete=ev.complete)
        if ctx.params.pull_mode:
            await _pull(ctx)
        if not ev.complete:
            try:
                await ctx.submit(StrategyTarget(
                    strategy_id=ctx.strategy_id, book=ctx.book, generation=ctx.generation,
                    target_id=ctx.next_target_id(), mode="FULL", legs=(),
                    asof_us=ev.visible_until_us, ttl_ms=60_000))
            except Exception as exc:
                _log(ctx, "submit_error", error=type(exc).__name__)


class Entry:
    Params = Params

    def create(self):
        return Strat()

    def trigger_plan(self, params):
        schedules = (ScheduleSpec(id="s1", at=params.schedule_at),) if params.schedule_at else ()
        windows = ()
        if params.window_symbols:
            windows = (WindowSpec(id="w1", symbols=params.window_symbols, periods=("5m",)),)
        return TriggerPlan(schedules=schedules, windows=windows)


ENTRY = Entry()
'''

DIST = "qp_cli_test_strat"


@dataclass(frozen=True)
class StrategySite:
    site: Path
    dist: str = DIST
    ep_name: str = "demo"
    ep_value: str = f"{DIST}:ENTRY"


def _write_strategy_site(site: Path) -> StrategySite:
    pkg = site / DIST
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(STRATEGY_MODULE, encoding="utf-8")
    info = site / f"{DIST}-0.1.0.dist-info"
    info.mkdir(exist_ok=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {DIST}\nVersion: 0.1.0\n", encoding="utf-8")
    (info / "entry_points.txt").write_text(f"[quant_platform.strategies]\ndemo = {DIST}:ENTRY\n", encoding="utf-8")
    (info / "RECORD").write_text("", encoding="utf-8")
    return StrategySite(site)


@pytest.fixture
def strategy_site(tmp_path: Path) -> Iterator[StrategySite]:
    """The synthetic strategy importable in-process (sys.path) and by children (PYTHONPATH=site)."""
    info = _write_strategy_site(tmp_path / "site")
    sys.path.insert(0, str(info.site))
    importlib.invalidate_caches()
    try:
        yield info
    finally:
        sys.path.remove(str(info.site))
        sys.modules.pop(DIST, None)
        importlib.invalidate_caches()


def _record_line(name: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return f"{name},sha256={digest},{len(data)}"


MakeWheel = Callable[..., Path]


@pytest.fixture
def make_wheel() -> MakeWheel:
    def make(
        out_dir: Path,
        dist: str,
        version: str,
        files: dict[str, str],
        *,
        entry_points: str = "",
        lock: str | None = "",
    ) -> Path:
        """Minimal pure-python wheel (+ `<wheel>.lock.txt` unless `lock=None`)."""
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{dist}-{version}-py3-none-any.whl"
        info = f"{dist}-{version}.dist-info"
        entries = dict(files)
        entries[f"{info}/METADATA"] = f"Metadata-Version: 2.1\nName: {dist}\nVersion: {version}\n"
        entries[f"{info}/WHEEL"] = "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        if entry_points:
            entries[f"{info}/entry_points.txt"] = entry_points
        record = [_record_line(n, d.encode()) for n, d in entries.items()] + [f"{info}/RECORD,,"]
        entries[f"{info}/RECORD"] = "\n".join(record) + "\n"
        with zipfile.ZipFile(path, "w") as zf:
            for name, data in entries.items():
                zf.writestr(name, data)
        if lock is not None:
            path.with_name(path.name + ".lock.txt").write_text(lock, encoding="utf-8")
        return path

    return make


# Live configs must name all three exec factories (load-time fail-closed check); load_config never imports them.
LIVE_FACTORIES = (
    'broker_factory = "tests.fake:broker"\nreference_factory = "tests.fake:reference"\n'
    'monitor_factory = "tests.fake:monitor"\n'
)
LIVE_EDIT = ("ctl_port = 0\n", "ctl_port = 0\n" + LIVE_FACTORIES)

SIM_TOML = """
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
argv = ["{web}"]
"""

WriteConfig = Callable[..., Path]


@pytest.fixture
def write_sim_config() -> WriteConfig:
    def write(home: Path, *, day: str = "20260401", start: str = "09:30:00", web: str = "/nonexistent/qp-web") -> Path:
        home.mkdir(parents=True, exist_ok=True)
        path = home / "qp.toml"
        path.write_text(SIM_TOML.format(day=day, start=start, web=web), encoding="utf-8")
        return path

    return write
