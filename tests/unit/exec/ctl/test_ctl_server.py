"""qp-ctl/1 loopback server: handshake guard, serial write pipeline, idempotency, lifecycle gate, watch."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
from collections.abc import Awaitable, Callable
from typing import Any

import msgspec
import pytest

from qp_contracts.ctl.actions import (
    AccountOptParams,
    AccountReqParams,
    ActivityParams,
    AuditTailParams,
    BarrierCloseParams,
    DataRestartParams,
    DataSubscribersParams,
    EmptyParams,
    EnvRefsParams,
    FreezeParams,
    OperationQueryParams,
    OperationsParams,
    PauseParams,
    ResumeParams,
    ShutdownAbortParams,
    ShutdownParams,
    ShutdownVerifyParams,
    StratDeployParams,
    StrategyOptParams,
    StratSwitchParams,
    StratValidateParams,
    TargetDetailParams,
    WatchParams,
)
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.enums import FreezeReason, OrderBiz, PauseKind
from qp_contracts.model.ctl_views import EvidenceBlob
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
from qp_exec.ctl import book_config_body, require_loopback
from qp_exec.journal import lifecycle
from qp_exec.ledger import init_book_cash

CAP = 1_000_000 * E4
PARAMS = '{"lookback":5}'


def _book(account: str = "a1") -> BookConfig:
    return BookConfig(
        book="main",
        capital_e4=CAP,
        routes=(RouteEntry(account_id=account, share_e8=E8, allocation_e4=CAP),),
        universe=UniverseConfig(),
        enabled_biz=(OrderBiz.BUY, OrderBiz.SELL),
        exec_default=ExecProfile(name="dl", params=DirectLimitParams()),
        exec_allowed={"dl": ProfileBounds(algo="DirectLimit")},
        max_gross_e4=CAP,
        max_name_e4=CAP,
        max_daily_buy_e4=CAP,
        max_orders_per_min=60,
        max_open_orders=20,
        max_cancels_per_min=60,
        max_signal_age_ms=5000,
        max_ttl_ms=60_000,
    )


def _spec(book: BookConfig, params: str = PARAMS) -> GenerationSpec:
    return GenerationSpec(
        wheel_sha256="a" * 64,
        entry_point="demo:Strategy",
        env_id="e" * 64,
        params_hash=hashlib.sha256(params.encode()).hexdigest(),
        book_cfg_hash=hashlib.sha256(book_config_body(book).encode()).hexdigest(),
    )


def _run(ctl_env: Callable[[], Any], body: Callable[[Any], Awaitable[None]]) -> None:
    async def main() -> None:
        env = ctl_env()
        await env.server.start()
        try:
            await body(env)
        finally:
            await env.server.close()

    asyncio.run(main())


@pytest.mark.parametrize("host", [str(ipaddress.IPv4Address(0)), "192.168.1.10", "::1", "localhost"])
def test_ctl_refuses_non_loopback_ipv4_bind(host: str) -> None:
    with pytest.raises(ValueError, match="qp-ctl must bind"):
        require_loopback(host)


def test_handshake_mismatch_rejected_and_missing_target_is_not_found(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any) -> None:
        wrong = await env.connect(env="live")
        assert wrong.cc.state == "CLOSED" and wrong.cc.welcome is None
        await wrong.close()
        cli = await env.connect()
        assert cli.ctx.boot_seq == env.journal.boot_seq and cli.ctx.db_id == env.journal.db_id
        ping = env.result(await cli.call("ping", EmptyParams()), "ping")
        assert ping.boot_seq == env.journal.boot_seq
        resp = await cli.call(
            "target_detail", TargetDetailParams(strategy_id="s1", book="main", generation=1, target_id=1)
        )
        assert resp.status == "ERR" and resp.code is CtlCode.E_NOT_FOUND
        assert env.result(await cli.call("operations", OperationsParams()), "operations").items == ()
        await cli.close()

    _run(ctl_env, body)


def test_pause_is_replayed_by_request_key_and_conflicts_on_new_digest(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any) -> None:
        watcher = await env.connect()
        cli = await env.connect()
        watch = env.result(await watcher.call("watch", WatchParams(topics=("pause_changed",))), "watch")
        assert watch.topic_vers == {"pause_changed": 0}

        first = env.result(await cli.call("pause", PauseParams(reason="ops"), key="k1"), "pause")
        assert first.pause_ver == 1
        ev = await watcher.event()
        assert ev.topic == "pause_changed" and ev.topic_ver == 1 and ev.sub_id == watch.sub_id

        again = env.result(await cli.call("pause", PauseParams(reason="ops"), key="k1"), "pause")
        assert (again.pause_id, again.audit_id) == (first.pause_id, first.audit_id)
        assert [c.action for c in env.hooks.committed] == ["pause"]

        conflict = await cli.call("pause", PauseParams(reason="other"), key="k1")
        assert conflict.code is CtlCode.E_CONFLICT
        old_ctx = msgspec.structs.replace(cli.ctx, boot_seq=cli.ctx.boot_seq + 1)
        stale = await cli.call("pause", PauseParams(reason="ops"), ctx=old_ctx)
        assert stale.code is CtlCode.E_STALE_CONTEXT

        bumped = env.result(await cli.call("pause", PauseParams(reason="ops", cancel_open=True)), "pause")
        assert (bumped.pause_id, bumped.pause_ver) == (first.pause_id, 2)
        risk = env.result(await cli.call("risk_and_queues", EmptyParams()), "risk_and_queues")
        assert [(p.pause_id, p.pause_ver, p.kind) for p in risk.pauses] == [(first.pause_id, 2, PauseKind.MANUAL)]

        web = await env.connect(name="qp-web")
        denied = await web.call(
            "resume", ResumeParams(pause_id=first.pause_id, pause_ver=2, reason="x", require_kind=PauseKind.SHUTDOWN)
        )
        assert denied.code is CtlCode.E_UNSUPPORTED
        resumed = env.result(
            await web.call("resume", ResumeParams(pause_id=first.pause_id, pause_ver=2, reason="done")), "resume"
        )
        assert resumed.pause_ver == 3
        audit = env.result(await cli.call("audit_tail", AuditTailParams(limit=10)), "audit_tail")
        assert [a.action for a in audit.items][:2] == ["resume", "pause"]
        for c in (watcher, cli, web):
            await c.close()

    _run(ctl_env, body)


def test_draining_gate_allows_only_current_attempt_abort(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any) -> None:
        cli = await env.connect()
        acc = env.result(await cli.call("shutdown", ShutdownParams(reason="eod")), "shutdown")
        assert acc.status == "ACCEPTED" and acc.operation_id
        assert lifecycle.lifecycle_state(env.journal.conn) == "DRAINING"
        assert (await cli.call("pause", PauseParams(reason="x"))).code is CtlCode.E_STOPPING
        wrong = await cli.call("shutdown_abort", ShutdownAbortParams(shutdown_attempt=2, reason="oops"))
        assert wrong.code is CtlCode.E_STOPPING
        assert (await cli.call("shutdown_abort", ShutdownAbortParams(shutdown_attempt=1, reason="oops"))).status == "OK"
        assert lifecycle.lifecycle_state(env.journal.conn) == "RUNNING"
        assert [c.action for c in env.hooks.committed] == ["shutdown", "shutdown_abort"]
        assert env.hooks.committed[0].result.result["shutdown_attempt"] == 1
        await cli.close()

    _run(ctl_env, body)


ACCT = "ACCOUNT:a1"


def test_freeze_closes_gate_and_cli_barrier_close_reopens_it(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any) -> None:
        cli = await env.connect()
        frz = env.result(
            await cli.call("freeze", FreezeParams(account_id="a1", reason=FreezeReason.OPERATOR), scope=ACCT), "freeze"
        )
        same = env.result(
            await cli.call("freeze", FreezeParams(account_id="a1", reason=FreezeReason.OPERATOR), scope=ACCT), "freeze"
        )
        assert (same.barrier_id, same.barrier_state_ver) == (frz.barrier_id, 1)
        missing = await cli.call(
            "freeze", FreezeParams(account_id="zz", reason=FreezeReason.OPERATOR), scope="ACCOUNT:zz"
        )
        assert missing.code is CtlCode.E_NOT_FOUND

        gates = env.result(await cli.call("account_gates", AccountOptParams(account_id="a1")), "account_gates").items
        assert len(gates) == 1 and not gates[0].gate_open and gates[0].open_barriers == 1
        view = env.result(await cli.call("barriers", EmptyParams()), "barriers")
        assert [(b.barrier_id, b.reason, b.state) for b in view.barriers] == [(frz.barrier_id, "manual", "MANUAL_HOLD")]

        evidence = EvidenceBlob(
            media_type="text/csv", content="acct=a1;verified=1", captured_us=1, source_ref="file:ev"
        )
        close = BarrierCloseParams(barrier_id=frz.barrier_id, barrier_state_ver=1, evidence=evidence, reason="checked")
        web = await env.connect(name="qp-web")
        assert (await web.call("barrier_close", close, scope=ACCT)).code is CtlCode.E_UNSUPPORTED
        closed = env.result(await cli.call("barrier_close", close, scope=ACCT), "barrier_close")
        assert closed.barrier_state_ver == 2 and closed.baseline_id
        gates = env.result(await cli.call("account_gates", AccountOptParams(account_id="a1")), "account_gates").items
        assert gates[0].gate_open
        await cli.close()
        await web.close()

    _run(ctl_env, body)


def test_deploy_validates_hashes_and_long_op_is_busy_per_strategy(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any) -> None:
        cli = await env.connect()
        book = _book()
        bad = StratDeployParams(strategy_id="s1", spec=_spec(book, "{}"), params_canonical=PARAMS, book_config=book)
        assert (await cli.call("strat_deploy", bad, scope="STRATEGY:s1")).code is CtlCode.E_INVALID_PARAMS

        good = StratDeployParams(strategy_id="s1", spec=_spec(book), params_canonical=PARAMS, book_config=book)
        dep = env.result(await cli.call("strat_deploy", good, key="dep1", scope="STRATEGY:s1"), "strat_deploy")
        assert dep.generation == 1
        assert (
            env.result(await cli.call("strat_deploy", good, key="dep1", scope="STRATEGY:s1"), "strat_deploy").audit_id
            == dep.audit_id
        )
        cat = env.result(await cli.call("strategy_catalog", StrategyOptParams(strategy_id="s1")), "strategy_catalog")
        assert cat.items[0].latest_generation == 1 and cat.items[0].active_generation is None

        other = _book("zz")
        val = StratValidateParams(strategy_id="s1", spec=_spec(other), params_canonical=PARAMS, book_config=other)
        verdict = env.result(await cli.call("strat_validate", val), "strat_validate")
        assert not verdict.valid and any("unknown account zz" in e for e in verdict.errors)

        sw = StratSwitchParams(strategy_id="s1", target_generation=1)
        op = env.result(await cli.call("strat_switch", sw, scope="STRATEGY:s1"), "strat_switch")
        busy = await cli.call("strat_switch", sw, scope="STRATEGY:s1")
        assert busy.code is CtlCode.E_BUSY and busy.field == op.operation_id
        wrong_scope = await cli.call("strat_switch", sw, scope="STRATEGY:s2")
        assert wrong_scope.code is CtlCode.E_SCOPE
        got = env.result(await cli.call("operation", OperationQueryParams(operation_id=op.operation_id)), "operation")
        assert (got.action, got.state, got.strategy_id) == ("strat_switch", "ACCEPTED", "s1")
        assert [c.action for c in env.hooks.committed] == ["strat_deploy", "strat_switch"]
        await cli.close()

    _run(ctl_env, body)


def test_shutdown_verify_requires_quiet_broker_scans_and_cli_resume_uses_db_kind(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any) -> None:
        cli = await env.connect()
        await cli.call("shutdown", ShutdownParams(reason="eod"))
        assert (await cli.call("shutdown_abort", ShutdownAbortParams(shutdown_attempt=1, reason="x"))).status == "OK"
        risk = env.result(await cli.call("risk_and_queues", EmptyParams()), "risk_and_queues")
        (sd,) = [p for p in risk.pauses if p.kind is PauseKind.SHUTDOWN]

        env.hooks.quiet_blockers = ["a1/20261216: own order not broker-terminal (ACCEPTED)"]
        verify = ShutdownVerifyParams(pause_id=sd.pause_id, pause_ver=sd.pause_ver, reason="checked")
        denied = await cli.call("shutdown_verify", verify, key="sv1")
        assert (denied.code, denied.field) == (CtlCode.E_CONFLICT, "broker_scan")
        env.hooks.quiet_blockers = []
        assert (await cli.call("shutdown_verify", verify, key="sv2")).status == "OK"
        env.hooks.quiet_blockers = ["moved"]
        scans = env.hooks.scans
        assert (await cli.call("shutdown_verify", verify, key="sv2")).status == "OK"  # replay: no new scan
        assert env.hooks.scans == scans

        resumed = env.result(
            await cli.call("resume", ResumeParams(pause_id=sd.pause_id, pause_ver=sd.pause_ver + 1, reason="ok")),
            "resume",
        )
        assert resumed.pause_ver == sd.pause_ver + 2
        await cli.close()

    _run(ctl_env, body)


def test_data_restart_replays_by_request_key_and_gates_lifecycle_before_run_id(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any) -> None:
        cli = await env.connect()
        env.hooks.data_run = "1:1"
        assert (await cli.call("data_restart", DataRestartParams(run_id="1:1", reason="swap"), key="dr")).status == "OK"
        env.hooks.data_run = "1:2"
        again = await cli.call("data_restart", DataRestartParams(run_id="1:1", reason="swap"), key="dr")
        assert again.status == "OK" and [c.action for c in env.hooks.committed] == ["data_restart"]
        stale = await cli.call("data_restart", DataRestartParams(run_id="1:1", reason="swap"))
        assert (stale.code, stale.field) == (CtlCode.E_CONFLICT, "run_id")
        await cli.call("shutdown", ShutdownParams(reason="eod"))
        gated = await cli.call("data_restart", DataRestartParams(run_id="9:9", reason="swap"))
        assert gated.code is CtlCode.E_STOPPING
        await cli.close()

    _run(ctl_env, body)


def test_all_ledger_and_history_views_are_served(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any) -> None:
        with env.journal.transaction() as uow:
            init_book_cash(uow, "a1", "s1", "main", CAP)
        cli = await env.connect()
        led = env.result(await cli.call("book_ledger", AccountReqParams(account_id="a1")), "book_ledger")
        assert [(r.strategy_id, r.budget_cap_e4) for r in led.cash_rows] == [("s1", CAP)]
        assert (await cli.call("book_ledger", AccountReqParams(account_id="zz"))).code is CtlCode.E_NOT_FOUND
        assert env.result(await cli.call("open_intents", AccountReqParams(account_id="a1")), "open_intents").items == ()
        detail = env.result(await cli.call("ledger_detail", StrategyOptParams(strategy_id="s1")), "ledger_detail")
        assert len(detail.cash_rows) == 1 and detail.position_rows == ()
        base = env.result(await cli.call("baselines", EmptyParams()), "baselines")
        assert base.manual_baselines == () and base.open_anomalies == ()
        for kind in ("targets", "orders", "trades"):
            page = env.result(await cli.call("activity", ActivityParams(kind=kind)), "activity")
            assert page.items == () and page.next_before is None
        subs = env.result(await cli.call("data_subscribers", DataSubscribersParams()), "data_subscribers")
        assert subs.items == ()

        book = _book()
        dep = StratDeployParams(strategy_id="s1", spec=_spec(book), params_canonical=PARAMS, book_config=book)
        await cli.call("strat_deploy", dep, scope="STRATEGY:s1")
        refs = env.result(await cli.call("env_refs", EnvRefsParams()), "env_refs")
        assert refs.catalog_ver == 1 and [(i.env_id, i.refs) for i in refs.items] == [("e" * 64, ("s1@1",))]
        await cli.close()

    _run(ctl_env, body)
