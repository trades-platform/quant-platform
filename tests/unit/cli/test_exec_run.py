"""`qp exec run` end to end in sim mode.

Real strategy host child over inherited stdio, qp-ctl start + drained shutdown.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from qp_cli import exitcodes
from qp_cli.commands.exec import init_db, run_exec
from qp_cli.config import load_config
from qp_cli.ctlclient import CtlSession
from qp_cli.runstate import ExecStatusFile
from qp_contracts.ctl.actions import OperationQueryParams, ShutdownParams, StrategyOptParams, StratStartParams
from qp_contracts.enums import OrderBiz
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

CAP = 500_000 * E4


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
    """Test launcher: the real `qp_cli.host` module, with the synthetic strategy on PYTHONPATH."""

    site: Path
    logs: Path

    def launch_spec(self, reg: SpawnRegistration) -> LaunchSpec:
        return LaunchSpec(
            argv=(sys.executable, "-m", "qp_cli.host", "--log-file", str(self.logs / f"{reg.strategy_id}.log")),
            env=dict(os.environ, PYTHONPATH=str(self.site)),
            crash_log=self.logs / f"{reg.strategy_id}.crash.log",
        )


def _deploy(rt: ExecRuntime, params: str) -> None:
    j = rt.journal
    with j.transaction() as uow:
        strategies.ensure_strategy(uow, "s1")
        ph = strategies.put_blob(uow, "PARAMS", params)
        bh = strategies.put_blob(uow, "BOOK_CONFIG", book_config_body(_book()))
        spec = strategies.GenerationSpec("demo", "a" * 64, "e" * 64, ph, bh)
        strategies.register_generation(uow, "s1", spec, None)
        strategies.activate_generation(uow, strategies.ActivationRequest("s1", 1, None, None, {"a1": CAP}))
    rt.c.ops.seed_book_cash("s1", 1)


def _records(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def test_exec_run_starts_strategy_host_and_shuts_down_clean(
    tmp_path: Path, write_sim_config: Any, strategy_site: Any
) -> None:
    local = datetime.now(UTC) + timedelta(hours=8)
    day, start = local.strftime("%Y%m%d"), local.strftime("%H:%M:%S")
    cfg = load_config(write_sim_config(tmp_path / "home", day=day, start=start))
    assert init_db(cfg) == exitcodes.OK
    assert init_db(cfg) == exitcodes.REFUSED
    out = tmp_path / "strategy.jsonl"
    params = json.dumps({"out": str(out), "submit_on_start": True}, sort_keys=True, separators=(",", ":"))
    started: list[ExecRuntime] = []

    async def main() -> tuple[int, int, list[dict[str, Any]]]:
        launcher = HostLauncher(strategy_site.site, tmp_path / "logs")
        exec_task = asyncio.get_running_loop().create_task(
            run_exec(cfg, launcher=launcher, stop=asyncio.Event(), on_started=started.append)
        )
        for _ in range(500):
            if started or exec_task.done():
                break
            await asyncio.sleep(0.02)
        assert started, "qp-exec did not start"
        rt = started[0]
        _deploy(rt, params)
        second = await run_exec(cfg, launcher=launcher, stop=asyncio.Event())
        status = ExecStatusFile.load(cfg.status_path)
        assert status is not None and status.ctl_addr is not None
        sess = await CtlSession.connect(status.ctl_addr, env="sim", execution_group="g1")
        cat = (await sess.read("strategy_catalog", StrategyOptParams(strategy_id="s1"))).items[0]
        start = await sess.write(
            "strat_start",
            StratStartParams(strategy_id="s1", generation=1, expected_desired_ver=cat.desired_ver),
            scope_key="STRATEGY:s1",
            request_key="rk-start-1",
        )
        for _ in range(1000):
            op = await sess.read("operation", OperationQueryParams(operation_id=start.operation_id))
            if op.state not in ("ACCEPTED", "RUNNING"):
                break
            await asyncio.sleep(0.02)
        assert op.state == "SUCCEEDED", op
        for _ in range(1000):
            if any(r["kind"] == "ack" for r in _records(out)):
                break
            await asyncio.sleep(0.02)
        await sess.write("shutdown", ShutdownParams(reason="eod"), request_key="rk-shutdown-1")
        rc = await asyncio.wait_for(exec_task, 60)
        await sess.close()
        return rc, second, _records(out)

    rc, second, recs = asyncio.run(main())
    assert second == exitcodes.LOCK_HELD
    assert rc == exitcodes.OK
    acks = [r for r in recs if r["kind"] == "ack"]
    assert recs[0]["kind"] == "start" and acks and acks[0]["status"] == "ACCEPTED", recs
    assert recs[-1]["kind"] == "stop"
    final = ExecStatusFile.load(cfg.status_path)
    assert final is not None and final.lifecycle_state == "STOPPED_CLEAN"
    assert cfg.exec.db.with_name(cfg.exec.db.name + ".lock").exists()
