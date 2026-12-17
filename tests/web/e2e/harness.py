"""Real qp-web + FakeExec (qp-ctl/1 TCP) preview harness for visual inspection and Playwright E2E.

Usage:
    uv run python -m tests.web.e2e.harness --port 8790 --scenario healthy
    uv run python -m tests.web.e2e.harness --port 8790 --scenario hold-stale
"""

from __future__ import annotations

import argparse
import asyncio
import time
from typing import Any

import uvicorn
from tests.unit.web.webkit import BOOT_ID, DB_ID, FakeExec

from qp_contracts.ctl.actions import AccountGatesResult, OpenIntentsResult
from qp_contracts.ctl.canonical import with_resume_preview_digest
from qp_contracts.enums import (
    AccountType,
    BlockedReason,
    CancelState,
    DispatchState,
    ExecLifecycleState,
    ExecState,
    HostState,
    InstrumentClass,
    OrderBiz,
    OrderState,
    PauseKind,
    PriceType,
    Readiness,
    Side,
    TargetState,
)
from qp_contracts.model.common import ExecDomain
from qp_contracts.model.ctl_views import (
    AccountCapsView,
    AccountGateView,
    AccountStaticView,
    ActivityPage,
    ActivityRecordView,
    ActorRuntimeView,
    AnomalyRowView,
    AuditEntryView,
    AuditTailPage,
    BarrierRowView,
    BarriersView,
    BaselinesView,
    BookCashRowView,
    BookLedgerView,
    BookPositionRowView,
    ChildProcRuntimeView,
    CurrentTargetRef,
    DataSourceHealthView,
    DataSubscribersPage,
    DataSubscriberView,
    DirectionLockView,
    EnvRefItem,
    EnvRefsView,
    LedgerDetailView,
    LongOperationsView,
    LongOperationView,
    ObsStatus,
    OpenIntentView,
    PauseRowView,
    PlatformConfigView,
    PreviewAccount,
    PreviewLeg,
    PreviewPath,
    PreviewPause,
    QueueDepthView,
    ResumePreviewView,
    RiskQueuesView,
    RuntimeAlertView,
    RuntimeConfigView,
    RuntimeCtlView,
    RuntimeDataView,
    RuntimeGatewayView,
    RuntimeInfoView,
    RuntimeJournalView,
    RuntimeLifecycleView,
    RuntimeLoopView,
    RuntimeReconView,
    RuntimeRefView,
    StrategyProcessView,
    StrategySessionsView,
    StrategySessionView,
    UnallocatedView,
)
from qp_contracts.model.facts import ReadinessFact, SessionFact
from qp_web.meta import Expected
from qp_web.runtime import Timing, WebConfig
from qp_web.server import create_app

DOMAIN_MAIN = ExecDomain(broker_id="sim", gateway_id="gw_sh_01", identity="qpx-cn-a")
DOMAIN_BACKUP = ExecDomain(broker_id="sim", gateway_id="gw_sz_02", identity="qpx-cn-b")
ACCOUNTS = ("acc_alpha", "acc_beta", "acc_gamma")
HEAD_CURSOR = (1 << 63) - 1
CAPS = tuple(
    AccountCapsView(
        account_id=acc,
        biz=(OrderBiz.BUY, OrderBiz.SELL)
        if acc != "acc_gamma"
        else (OrderBiz.COLLATERAL_BUY, OrderBiz.COLLATERAL_SELL, OrderBiz.MARGIN_BUY),
        price_types=(PriceType.LIMIT, PriceType.SH_BEST5_IOC, PriceType.SZ_IOC),
        markets=("SH", "SZ"),
        instrument_classes=(InstrumentClass.MAIN, InstrumentClass.ETF),
        orders_per_min=120,
        cancels_per_min=60,
    )
    for acc in ACCOUNTS
)


def _now_us() -> int:
    return time.time_ns() // 1000


def build_fake_exec(scenario: str) -> FakeExec:
    now = _now_us()
    is_hold = scenario == "hold-stale"
    obs_ok = ObsStatus(state="OK", sampled_us=now)
    obs_stale = ObsStatus(state="STALE" if is_hold else "OK", sampled_us=now - 12_000_000)

    def handle_runtime_info(_req: Any) -> RuntimeInfoView:
        t = now
        return RuntimeInfoView(
            env="sim",
            execution_group="FIXTURE",
            db_id=DB_ID,
            boot_seq=105,
            exec_boot_id=BOOT_ID,
            exec_state=ExecState.READY,
            exec_domains=(DOMAIN_MAIN, DOMAIN_BACKUP),
            config=RuntimeConfigView(sha256="a1" * 32, loaded_us=t - 3_600_000_000),
            lifecycle=RuntimeLifecycleView(
                state=ExecLifecycleState.RUNNING, shutdown_attempt=0, phase=None, open_orders_left=0
            ),
            loop=RuntimeLoopView(obs=obs_ok, lag_ms=2 if not is_hold else 14, lag_p99_ms=6 if not is_hold else 42),
            journal=RuntimeJournalView(
                obs=obs_ok,
                synchronous="NORMAL",
                wal_bytes=1_048_576,
                commits_60s=428,
                commit_p99_us=380,
                write_errors=0,
            ),
            sessions=(
                SessionFact(domain=DOMAIN_MAIN, session_gen="105:1", state="LIVE"),
                SessionFact(
                    domain=DOMAIN_BACKUP,
                    session_gen="105:2",
                    state="AUTHENTICATED" if is_hold else "LIVE",
                ),
            ),
            readiness=(
                ReadinessFact(domain=DOMAIN_MAIN, account_id="acc_alpha", readiness=Readiness.READY, state_ver=12),
                ReadinessFact(domain=DOMAIN_MAIN, account_id="acc_beta", readiness=Readiness.READY, state_ver=9),
                ReadinessFact(domain=DOMAIN_BACKUP, account_id="acc_gamma", readiness=Readiness.READY, state_ver=4),
            ),
            caps=CAPS,
            ref=RuntimeRefView(obs=obs_ok, subscribed_cnt=312, subscribe_cap=1000, ref_gen=8, stale_cnt=0),
            recon=RuntimeReconView(obs=obs_ok, last_verify_us=t - 25_000_000, open_anomalies=1 if is_hold else 0),
            alert=RuntimeAlertView(obs=obs_ok, queue_depth=0, last_heartbeat_us=t - 10_000_000),
            ctl=RuntimeCtlView(obs=obs_ok, conn_count=2, reads_60s=194, read_p99_us=420),
            gateway=RuntimeGatewayView(obs=ObsStatus(state="UNOBSERVED"), known_paused=None),
            data=RuntimeDataView(
                obs=obs_stale,
                proc_state="LIVE",
                run_id="105:10",
                feed_addr="tcp://127.0.0.1:19100",
                sources=(
                    DataSourceHealthView(
                        source_id="tickflow_cn",
                        role="SIGNAL",
                        status="STALE" if is_hold else "OK",
                        src_gen=3,
                        last_recv_us=t - (18_000_000 if is_hold else 400_000),
                        lag_ms=4800 if is_hold else 18,
                    ),
                    DataSourceHealthView(
                        source_id="qpd_ref",
                        role="REFERENCE",
                        status="OK",
                        src_gen=2,
                        last_recv_us=t - 250_000,
                        lag_ms=9,
                    ),
                ),
            ),
            actors=(
                ActorRuntimeView(
                    account_id="acc_alpha",
                    gate_open=not is_hold,
                    readiness=Readiness.READY,
                    mailbox_depth=1,
                    active_intents=6,
                    unknown_cnt=1 if is_hold else 0,
                    unknown_oldest_us=(t - 48_000_000) if is_hold else None,
                    cancel_p0_p3=(0, 1, 0, 0),
                    last_commit_us=t - 800_000,
                ),
                ActorRuntimeView(
                    account_id="acc_beta",
                    gate_open=True,
                    readiness=Readiness.READY,
                    mailbox_depth=0,
                    active_intents=3,
                    unknown_cnt=0,
                    unknown_oldest_us=None,
                    cancel_p0_p3=(0, 0, 0, 0),
                    last_commit_us=t - 1_200_000,
                ),
                ActorRuntimeView(
                    account_id="acc_gamma",
                    gate_open=True,
                    readiness=Readiness.READY,
                    mailbox_depth=0,
                    active_intents=0,
                    unknown_cnt=0,
                    unknown_oldest_us=None,
                    cancel_p0_p3=(0, 0, 0, 0),
                    last_commit_us=t - 4_500_000,
                ),
            ),
            children=(
                ChildProcRuntimeView(
                    kind="strategy", name="alpha_meanrev", pid=14820, proc_state="LIVE", started_us=t - 900_000_000
                ),
                ChildProcRuntimeView(
                    kind="strategy", name="csi500_rot", pid=14825, proc_state="LIVE", started_us=t - 900_000_000
                ),
                ChildProcRuntimeView(
                    kind="strategy", name="etf_spread", pid=14831, proc_state="LIVE", started_us=t - 850_000_000
                ),
                ChildProcRuntimeView(
                    kind="strategy", name="bond_carry", pid=None, proc_state="ABSENT", started_us=None
                ),
            ),
        )

    def handle_sessions(_req: Any) -> StrategySessionsView:
        t = now
        return StrategySessionsView(
            items=(
                StrategySessionView(
                    strategy_id="alpha_meanrev",
                    active_generation=4,
                    process=StrategyProcessView(pid=14820, run_id="105:101", proc_state="LIVE"),
                    last_hb_us=t - 600_000,
                    host_state=HostState.READY,
                    current_targets=(
                        CurrentTargetRef(
                            book="main",
                            generation=4,
                            target_id=1092,
                            state=TargetState.WORKING,
                            state_ver=5,
                            blocked=(BlockedReason.ACCOUNT_GATE_CLOSED,) if is_hold else (),
                        ),
                    ),
                ),
                StrategySessionView(
                    strategy_id="csi500_rot",
                    active_generation=2,
                    process=StrategyProcessView(pid=14825, run_id="105:102", proc_state="LIVE"),
                    last_hb_us=t - 700_000,
                    host_state=HostState.READY,
                ),
                StrategySessionView(
                    strategy_id="etf_spread",
                    active_generation=7,
                    process=StrategyProcessView(pid=14831, run_id="105:103", proc_state="LIVE"),
                    last_hb_us=t - 900_000,
                    host_state=HostState.READY,
                ),
                StrategySessionView(
                    strategy_id="bond_carry",
                    active_generation=1,
                    process=StrategyProcessView(pid=None, run_id=None, proc_state="ABSENT"),
                    last_hb_us=None,
                    host_state=None,
                ),
            )
        )

    def handle_gates(_req: Any) -> AccountGatesResult:
        return AccountGatesResult(
            items=(
                AccountGateView(
                    account_id="acc_alpha",
                    account_type=AccountType.STOCK,
                    gate_open=not is_hold,
                    readiness=Readiness.READY,
                    open_barriers=1 if is_hold else 0,
                    unknown_cnt=1 if is_hold else 0,
                    reasons=("MANUAL_HOLD", "UNKNOWN") if is_hold else (),
                ),
                AccountGateView(
                    account_id="acc_beta",
                    account_type=AccountType.STOCK,
                    gate_open=True,
                    readiness=Readiness.READY,
                    open_barriers=0,
                    unknown_cnt=0,
                ),
                AccountGateView(
                    account_id="acc_gamma",
                    account_type=AccountType.CREDIT,
                    gate_open=True,
                    readiness=Readiness.READY,
                    open_barriers=0,
                    unknown_cnt=0,
                ),
            )
        )

    def handle_barriers(_req: Any) -> BarriersView:
        t = now
        if not is_hold:
            return BarriersView(barriers=(), watermarks=(), replay_marks=())
        return BarriersView(
            barriers=(
                BarrierRowView(
                    barrier_id=42,
                    account_id="acc_alpha",
                    scope_level="SYMBOL",
                    symbol="600519.SH",
                    reason="UNEXPECTED_EXT_ORDER",
                    state="MANUAL_HOLD",
                    state_ver=3,
                    created_us=t - 180_000_000,
                    updated_us=t - 120_000_000,
                    domain=DOMAIN_MAIN,
                    segment=1,
                ),
            ),
            watermarks=(),
            replay_marks=(),
        )

    def handle_baselines(_req: Any) -> BaselinesView:
        t = now
        if not is_hold:
            return BaselinesView(manual_baselines=(), open_anomalies=())
        return BaselinesView(
            manual_baselines=(),
            open_anomalies=(
                AnomalyRowView(
                    anomaly_id=17,
                    account_id="acc_alpha",
                    kind="POSITION_DRIFT",
                    symbol="600519.SH",
                    resolved=False,
                    detected_us=t - 240_000_000,
                ),
            ),
        )

    def handle_risk_queues(_req: Any) -> RiskQueuesView:
        t = now
        return RiskQueuesView(
            pauses=(
                PauseRowView(
                    pause_id="p-manual-01",
                    scope_type="ACCOUNT",
                    scope_key="ACCOUNT:acc_beta",
                    kind=PauseKind.MANUAL,
                    pause_ver=2,
                    state="ACTIVE",
                    reason="risk-check",
                    created_us=t - 320_000_000,
                ),
            ),
            queues=(
                QueueDepthView(account_id="acc_alpha", p0=0, p1=1, p2=0, p3=0, tokens_e4=180_000),
                QueueDepthView(account_id="acc_beta", p0=0, p1=0, p2=0, p3=0, tokens_e4=200_000),
            ),
        )

    def handle_operations(_req: Any) -> LongOperationsView:
        t = now
        return LongOperationsView(
            items=(
                LongOperationView(
                    operation_id="op-switch-105",
                    request_key="web.00000000-0000-4000-8000-000000000105",
                    action="strat_switch",
                    strategy_id="etf_spread",
                    scope_key="STRATEGY:etf_spread",
                    boot_seq=105,
                    phase="VERIFY",
                    state="RUNNING",
                    reason=None,
                    created_us=t - 15_000_000,
                    updated_us=t - 2_000_000,
                ),
            )
        )

    def handle_audit(_req: Any) -> AuditTailPage:
        t = now
        return AuditTailPage(
            items=(
                AuditEntryView(
                    audit_id=9007199254740993,
                    request_key="web.a8f2c100-7d3a-4b11-9012-000000000001",
                    action="pause",
                    scope_key="ACCOUNT:acc_beta",
                    os_user="trader",
                    peer_pid=14800,
                    result_code="OK",
                    ts_us=t - 320_000_000,
                ),
                AuditEntryView(
                    audit_id=9007199254740992,
                    request_key="web.a8f2c100-7d3a-4b11-9012-000000000002",
                    action="strat_start",
                    scope_key="STRATEGY:alpha_meanrev",
                    os_user="trader",
                    peer_pid=14800,
                    result_code="ACCEPTED",
                    ts_us=t - 900_000_000,
                ),
                AuditEntryView(
                    audit_id=9007199254740991,
                    request_key="cli.99f00112-4c1b-4a88-9012-000000000003",
                    action="strat_switch",
                    scope_key="STRATEGY:etf_spread",
                    os_user="ops",
                    peer_pid=14712,
                    result_code="ACCEPTED",
                    ts_us=t - 1_450_000_000,
                ),
                AuditEntryView(
                    audit_id=9007199254740990,
                    request_key="web.a8f2c100-7d3a-4b11-9012-000000000004",
                    action="withdraw",
                    scope_key="BOOK:csi500_rot:main",
                    os_user="trader",
                    peer_pid=14800,
                    result_code="E_CONFLICT",
                    ts_us=t - 2_100_000_000,
                ),
            )
        )

    def handle_resume_preview(_req: Any) -> ResumePreviewView:
        t = now
        return with_resume_preview_digest(
            ResumePreviewView(
                pause=PreviewPause(
                    pause_id="p-manual-01",
                    kind=PauseKind.MANUAL,
                    scope_key="ACCOUNT:acc_beta",
                    pause_ver=2,
                ),
                lifecycle_state=ExecLifecycleState.RUNNING,
                exec_state=ExecState.READY,
                as_of_us=t,
                complete=True,
                accounts=(PreviewAccount(account_id="acc_beta", readiness=Readiness.READY, unknown_cnt=0),),
                paths=(
                    PreviewPath(
                        strategy_id="alpha_meanrev",
                        book="main",
                        account_id="acc_beta",
                        legs=(
                            PreviewLeg(symbol="000001.SZ"),
                            PreviewLeg(symbol="600519.SH", barrier_id=42, barrier_state_ver=3),
                        ),
                        legs_total=2,
                        partial=("SOME_LEGS_SYMBOL_HELD",),
                        may_trade=True,
                        open_for_new=True,
                    ),
                    PreviewPath(
                        strategy_id="csi500_rot",
                        book="hedge",
                        account_id="acc_beta",
                        legs=(PreviewLeg(symbol="510500.SH"),),
                        legs_total=1,
                        may_trade=False,
                        blockers=("NO_ACTIVE_TARGET",),
                        open_for_new=True,
                    ),
                ),
                last_gate=True,
                evidence_digest="0" * 64,
            )
        )

    def handle_open_intents(req: Any) -> OpenIntentsResult:
        acc = req.params.account_id
        t = now
        rows: list[OpenIntentView] = []
        if acc == "acc_alpha":
            rows = [
                OpenIntentView(
                    cid="ae1:105:1092:1",
                    account_id=acc,
                    strategy_id="alpha_meanrev",
                    book="main",
                    generation=4,
                    target_id=1092,
                    symbol="600519.SH",
                    biz=OrderBiz.BUY,
                    side=Side.BUY,
                    qty=9_007_199_254_740_993,
                    filled_qty=200,
                    price_e4=16_889_000,
                    dispatch_state=DispatchState.ACKED,
                    gateway_state=OrderState.PARTIALLY_FILLED,
                    created_us=t - 40_000_000,
                ),
                OpenIntentView(
                    cid="ae1:105:1092:2",
                    account_id=acc,
                    strategy_id="alpha_meanrev",
                    book="main",
                    generation=4,
                    target_id=1092,
                    symbol="510300.SH",
                    biz=OrderBiz.SELL,
                    side=Side.SELL,
                    qty=5_000,
                    price_e4=39_870,
                    dispatch_state=DispatchState.UNKNOWN if is_hold else DispatchState.ACKED,
                    gateway_state=None if is_hold else OrderState.ACCEPTED,
                    cancel_state=CancelState.DEFERRED if is_hold else CancelState.NONE,
                    created_us=t - 25_000_000,
                ),
            ]
        elif acc == "acc_beta":
            rows = [
                OpenIntentView(
                    cid="cr5:105:88:1",
                    account_id=acc,
                    strategy_id="csi500_rot",
                    book="main",
                    generation=2,
                    target_id=88,
                    symbol="000001.SZ",
                    biz=OrderBiz.BUY,
                    side=Side.BUY,
                    qty=1_200,
                    price_e4=118_500,
                    dispatch_state=DispatchState.DISPATCHING,
                    created_us=t - 3_000_000,
                ),
            ]
        return OpenIntentsResult(items=tuple(rows), truncated=False, total=len(rows))

    def cash_rows(acc: str) -> tuple[BookCashRowView, ...]:
        if acc == "acc_gamma":
            return ()
        sid = "alpha_meanrev" if acc == "acc_alpha" else "csi500_rot"
        return (
            BookCashRowView(
                account_id=acc,
                strategy_id=sid,
                book="main",
                budget_cap_e4=20_000_000_000,
                settled_cash_e4=9_007_199_254_740_993 if acc == "acc_alpha" else 8_123_456_700,
                reserved_cash_e4=1_234_500,
                pending_fill_cash_e4=-33_778_000,
                fee_est_e4=4_210,
                commission_obs_e4=3_900,
                commission_obs_missing_cnt=0,
                fee_settled_e4=12_500,
                fee_adj_e4=0,
                realized_pnl_e4=-25_000 if acc == "acc_alpha" else 1_843_300,
            ),
        )

    def position_rows(acc: str) -> tuple[BookPositionRowView, ...]:
        if acc != "acc_alpha":
            return ()
        return (
            BookPositionRowView(
                account_id=acc,
                strategy_id="alpha_meanrev",
                book="main",
                symbol="600519.SH",
                total_qty=300,
                yesterday_sellable_qty=200,
                today_bought_qty=100,
                reserved_sell_qty=0,
                pending_fill_signed_qty=200,
                avg_cost_e4=16_889_000,
            ),
            BookPositionRowView(
                account_id=acc,
                strategy_id="alpha_meanrev",
                book="main",
                symbol="510300.SH",
                total_qty=12_000,
                yesterday_sellable_qty=12_000,
                today_bought_qty=0,
                reserved_sell_qty=5_000,
                pending_fill_signed_qty=0,
                avg_cost_e4=39_125,
            ),
        )

    def handle_book_ledger(req: Any) -> BookLedgerView:
        acc = req.params.account_id
        return BookLedgerView(account_id=acc, cash_rows=cash_rows(acc), position_rows=position_rows(acc))

    def handle_ledger_detail(_req: Any) -> LedgerDetailView:
        return LedgerDetailView(
            cash_rows=tuple(r for a in ACCOUNTS for r in cash_rows(a)),
            position_rows=tuple(r for a in ACCOUNTS for r in position_rows(a)),
            direction_locks=(
                DirectionLockView(
                    entity_id="ent_alpha", symbol="600519.SH", side="BUY", account_id="acc_alpha", local_order_id=77
                ),
            ),
            unallocated=(UnallocatedView(account_id="acc_alpha", cash_delta_e4=-5_000, positions=()),),
        )

    def handle_activity(req: Any) -> ActivityPage:
        t = now
        kind = req.params.kind
        older = req.params.before is not None and req.params.before < HEAD_CURSOR
        base = t - (3_600_000_000 if older else 60_000_000)
        items = tuple(
            ActivityRecordView(
                kind=kind,
                record_id=f"{kind[0]}-{'old' if older else 'new'}-{i}",
                ts_us=base - i * 30_000_000,
                account_id="acc_alpha" if i % 2 == 0 else "acc_beta",
                strategy_id="alpha_meanrev" if i % 2 == 0 else "csi500_rot",
                book="main",
                generation=4 if i % 2 == 0 else 2,
                target_id=1090 - i,
                symbol="600519.SH" if i % 2 == 0 else "000001.SZ",
                summary=f"{kind} {'BUY 100 FILLED' if i % 2 == 0 else 'SELL 200 CANCELLED'}",
            )
            for i in range(3)
        )
        return ActivityPage(items=items, next_before=None if older else base - 3 * 30_000_000)

    def handle_env_refs(_req: Any) -> EnvRefsView:
        return EnvRefsView(
            catalog_ver=3,
            items=(
                EnvRefItem(env_id="c4" * 32, refs=("alpha_meanrev@4", "csi500_rot@2")),
                EnvRefItem(env_id="9e" * 32, refs=()),
            ),
        )

    def handle_subscribers(_req: Any) -> DataSubscribersPage:
        t = now
        return DataSubscribersPage(
            items=(
                DataSubscriberView(
                    strategy_id="alpha_meanrev", queue_depth=0, dropped_cnt=0, last_delivered_us=t - 200_000
                ),
                DataSubscriberView(
                    strategy_id="csi500_rot", queue_depth=3, dropped_cnt=12, last_delivered_us=t - 900_000
                ),
            )
        )

    def handle_platform_config(_req: Any) -> PlatformConfigView:
        return PlatformConfigView(
            config_sha256="a1" * 32,
            accounts=(
                AccountStaticView(
                    account_id="acc_alpha",
                    account_type=AccountType.STOCK,
                    entity_id="ent_alpha",
                    enabled_biz=(OrderBiz.BUY, OrderBiz.SELL),
                    capital_cap_e4=50_000_000_000,
                ),
                AccountStaticView(
                    account_id="acc_beta",
                    account_type=AccountType.STOCK,
                    entity_id="ent_beta",
                    enabled_biz=(OrderBiz.BUY, OrderBiz.SELL),
                    capital_cap_e4=20_000_000_000,
                ),
                AccountStaticView(
                    account_id="acc_gamma",
                    account_type=AccountType.CREDIT,
                    entity_id="ent_gamma",
                    enabled_biz=(OrderBiz.COLLATERAL_BUY, OrderBiz.COLLATERAL_SELL, OrderBiz.MARGIN_BUY),
                    capital_cap_e4=30_000_000_000,
                ),
            ),
            enabled_algos=("twap", "pov"),
            max_legs=8,
            max_strategies=16,
        )

    fx = FakeExec(boot_seq=105)
    fx.handlers = {
        "runtime_info": handle_runtime_info,
        "strategy_sessions": handle_sessions,
        "account_gates": handle_gates,
        "barriers": handle_barriers,
        "baselines": handle_baselines,
        "risk_and_queues": handle_risk_queues,
        "operations": handle_operations,
        "audit_tail": handle_audit,
        "resume_preview": handle_resume_preview,
        "open_intents": handle_open_intents,
        "book_ledger": handle_book_ledger,
        "ledger_detail": handle_ledger_detail,
        "activity": handle_activity,
        "env_refs": handle_env_refs,
        "data_subscribers": handle_subscribers,
        "platform_config": handle_platform_config,
    }
    return fx


async def run_server(port: int, scenario: str) -> None:
    fx = build_fake_exec(scenario)
    # Override identity to SIM / FIXTURE
    orig_ident = fx.identity

    def sim_ident() -> Any:
        base = orig_ident()
        return type(base)(
            env="sim",
            execution_group="FIXTURE",
            db_id=base.db_id,
            boot_seq=base.boot_seq,
            exec_boot_id=base.exec_boot_id,
            lifecycle_state=base.lifecycle_state,
            capabilities=base.capabilities,
        )

    fx.identity = sim_ident  # type: ignore[method-assign]
    await fx.start()

    expected = Expected(env="sim", execution_group="FIXTURE", db_id=DB_ID)
    timing = Timing(ping_interval_s=0.5, unresponsive_after_s=1.2) if scenario == "hold-stale" else Timing()
    cfg = WebConfig(port=port, expected=expected, ctl_port=fx.port, timing=timing)
    app = create_app(port=port, expected=expected, config=cfg)

    if scenario == "hold-stale":
        async def flip_stale() -> None:
            rt = app.state.runtime
            for _ in range(50):
                if rt.link.is_live():
                    break
                await asyncio.sleep(0.1)
            from qp_web.views import parse_full_key

            for key in (
                "runtime_info",
                "strategy_sessions",
                "account_gates",
                "barriers",
                "baselines",
                "risk_and_queues",
                "operations?active_only=true",
                "operations",
                "audit_tail",
                "platform_config",
                "ledger_detail",
                "env_refs",
                "data_subscribers",
                *(f"open_intents?account_id={a}" for a in ACCOUNTS),
                *(f"book_ledger?account_id={a}" for a in ACCOUNTS),
                f"activity?before={HEAD_CURSOR}&kind=orders",
            ):
                await rt.cache.read_through(parse_full_key(key))
                await asyncio.sleep(0.2)
            await fx.stop()

        asyncio.create_task(flip_stale())

    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            http="h11",
            loop="asyncio",
            lifespan="on",
            server_header=False,
            access_log=False,
        )
    )
    try:
        await server.serve()
    finally:
        await fx.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run qp-web preview harness with real FakeExec.")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--scenario", choices=["healthy", "hold-stale"], default="healthy")
    args = parser.parse_args()
    asyncio.run(run_server(args.port, args.scenario))


if __name__ == "__main__":
    main()
