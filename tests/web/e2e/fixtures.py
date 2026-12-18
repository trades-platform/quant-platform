"""Deterministic synthetic fixtures for all 16 qp-web E2E scenarios (§5.2).

Synthetic data lives strictly under tests/web/ and never ships in any package wheel.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Literal

from tests.unit.web.webkit import BOOT_ID, DB_ID, FakeExec

from qp_contracts.ctl.actions import (
    AcceptedOpResult,
    AccountGatesResult,
    AuditReceiptView,
    OkResult,
    OpenIntentsResult,
    PauseResult,
    StratDeployResult,
    StratValidateResult,
)
from qp_contracts.ctl.canonical import ctl_params_digest, with_resume_preview_digest
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.enums import (
    AccountType,
    BlockedReason,
    CancelState,
    DispatchState,
    ExecLifecycleState,
    ExecState,
    HostState,
    OrderBiz,
    OrderState,
    PauseKind,
    Readiness,
    Side,
    TargetState,
)
from qp_contracts.model.common import ExecDomain
from qp_contracts.model.ctl_views import (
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
    ConfigBlobView,
    CurrentTargetRef,
    DataSourceHealthView,
    DataSubscribersPage,
    DataSubscriberView,
    DirectionLockView,
    EnvRefItem,
    EnvRefsView,
    FreezeAck,
    GenerationSummaryView,
    LastRunRef,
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
    PreviewStrategy,
    PreviewTarget,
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
    StrategyCatalogItem,
    StrategyCatalogView,
    StrategyGenerationsPage,
    StrategyProcessView,
    StrategySessionsView,
    StrategySessionView,
    UnallocatedView,
)
from qp_contracts.model.facts import ReadinessFact, SessionFact

SCENARIOS: tuple[str, ...] = (
    "healthy",
    "stale",
    "hold",
    "hold-stale",
    "offline-not-running",
    "offline-lost",
    "stopped-clean",
    "capacity",
    "subs-clipped",
    "unknown",
    "big-int",
    "draining",
    "last-run",
    "resume-manual",
    "wizard",
    "cli-only",
)

OFFLINE_SCENARIOS: frozenset[str] = frozenset({"offline-not-running", "offline-lost", "stopped-clean"})

# Deterministic frozen timestamp: 2025-12-16 16:02:03.456789 UTC+8
FROZEN_NOW_US: int = 1_765_872_123_456_789

BIG_INT_1: int = 9_007_199_254_740_993
BIG_INT_PRICE_E4: int = 9_007_199_254_740_993_000
BIG_INT_PRICE_LOW_E4: int = 9_007_199_254_740_992_000
BIG_INT_PRICE_HIGH_E4: int = 9_007_199_254_740_994_000

DOMAIN_MAIN = ExecDomain(broker_id="sim", gateway_id="gw_sh_01", identity="qpx-cn-a")
DOMAIN_BACKUP = ExecDomain(broker_id="sim", gateway_id="gw_sz_02", identity="qpx-cn-b")

VALID_BOOK_CONFIG_JSON: str = (
    '{"book":"main","capital_e4":"50000000000",'
    '"routes":[{"account_id":"acc_alpha","share_e8":"100000000","allocation_e4":"50000000000"}],'
    '"universe":{"markets":["SH","SZ"],"kinds":["MAIN","ETF"],"allow":[],"deny":[]},'
    '"enabled_biz":["BUY","SELL"],'
    '"exec_default":{"name":"default","params":{"algo":"DirectLimit","price_anchor":"OWN_BEST","offset_ticks":"0"}},'
    '"exec_allowed":{"default":{"algo":"DirectLimit","min_offset_ticks":"-10","max_offset_ticks":"10"}},'
    '"max_gross_e4":"50000000000","max_name_e4":"20000000000","max_daily_buy_e4":"50000000000",'
    '"max_orders_per_min":"60","max_open_orders":"100","max_cancels_per_min":"60",'
    '"max_signal_age_ms":"5000","max_ttl_ms":"60000"}'
)
CANONICAL_BOOK_SHA256: str = "c1" * 32

ReceiptOutcomeMode = Literal["NOT_FOUND", "COMMITTED"]
ValidateMode = Literal["ok", "hash_reask", "error"]


@dataclass
class HarnessState:
    scenario: str = "healthy"
    freeze_clock: bool = False
    boot_seq: int = 105
    start_blocked: bool = False
    resume_digest_mismatch: bool = False
    receipt_mode: ReceiptOutcomeMode = "NOT_FOUND"
    validate_mode: ValidateMode = "ok"
    welcome_lifecycle_state: ExecLifecycleState | None = None
    feed_addr: str | None = None  # a real loopback DataFeed when a test serves one
    feed_instance: str | None = None  # that DataFeed's instance, reported in runtime_info.data
    maint_ops: tuple[str, ...] = ()
    data_maint_writes: list[Any] = field(default_factory=list)
    upd_seq: int = 0
    last_run_starts: list[str] = field(default_factory=list)
    validate_calls: list[str] = field(default_factory=list)
    extra_catalog: dict[str, StrategyCatalogItem] = field(default_factory=dict)
    operations_by_id: dict[str, LongOperationView] = field(default_factory=dict)

    def now_us(self) -> int:
        return FROZEN_NOW_US if self.freeze_clock else time.time_ns() // 1000


def build_fake_exec(state: HarnessState) -> FakeExec:
    """Create a FakeExec instance wired with deterministic handlers for `state.scenario`."""
    sc = state.scenario
    is_hold = sc in {"hold", "hold-stale", "cli-only"}
    is_bigint = sc == "big-int"
    is_draining = sc == "draining"
    is_cli_only = sc == "cli-only"
    is_last_run = sc == "last-run"

    def handle_runtime_info(_req: Any) -> RuntimeInfoView:
        t = state.now_us()
        obs_ok = ObsStatus(state="OK", sampled_us=t)
        obs_data = ObsStatus(state="STALE" if is_hold else "OK", sampled_us=t - 12_000_000)
        lifecycle = (
            RuntimeLifecycleView(
                state=ExecLifecycleState.DRAINING,
                shutdown_attempt=1,
                phase="DRAIN_OPEN_ORDERS",
                open_orders_left=2,
            )
            if is_draining
            else RuntimeLifecycleView(
                state=ExecLifecycleState.RUNNING,
                shutdown_attempt=0,
                phase=None,
                open_orders_left=0,
            )
        )
        lag_ms = BIG_INT_1 if is_bigint else (2 + state.upd_seq if not is_hold else 14)
        commits_60s = (BIG_INT_1 + state.upd_seq) if is_bigint else (428 + state.upd_seq)
        wal_bytes = BIG_INT_PRICE_E4 if is_bigint else 1_048_576
        return RuntimeInfoView(
            env="sim",
            execution_group="FIXTURE",
            db_id=DB_ID,
            boot_seq=state.boot_seq,
            exec_boot_id=BOOT_ID,
            exec_state=ExecState.READY,
            exec_domains=(DOMAIN_MAIN, DOMAIN_BACKUP),
            config=RuntimeConfigView(sha256="a1" * 32, loaded_us=t - 3_600_000_000),
            lifecycle=lifecycle,
            loop=RuntimeLoopView(obs=obs_ok, lag_ms=lag_ms, lag_p99_ms=6 if not is_hold else 42),
            journal=RuntimeJournalView(
                obs=obs_ok,
                synchronous="NORMAL",
                wal_bytes=wal_bytes,
                commits_60s=commits_60s,
                commit_p99_us=380,
                write_errors=0,
            ),
            sessions=(
                SessionFact(domain=DOMAIN_MAIN, session_gen=f"{state.boot_seq}:1", state="LIVE"),
                SessionFact(
                    domain=DOMAIN_BACKUP,
                    session_gen=f"{state.boot_seq}:2",
                    state="AUTHENTICATED" if is_hold else "LIVE",
                ),
            ),
            readiness=(
                ReadinessFact(domain=DOMAIN_MAIN, account_id="acc_alpha", readiness=Readiness.READY, state_ver=12),
                ReadinessFact(domain=DOMAIN_MAIN, account_id="acc_beta", readiness=Readiness.READY, state_ver=9),
                ReadinessFact(domain=DOMAIN_BACKUP, account_id="acc_gamma", readiness=Readiness.READY, state_ver=4),
            ),
            caps=(),
            ref=RuntimeRefView(obs=obs_ok, subscribed_cnt=312, subscribe_cap=1000, ref_gen=8, stale_cnt=0),
            recon=RuntimeReconView(obs=obs_ok, last_verify_us=t - 25_000_000, open_anomalies=1 if is_hold else 0),
            alert=RuntimeAlertView(obs=obs_ok, queue_depth=0, last_heartbeat_us=t - 10_000_000),
            ctl=RuntimeCtlView(obs=obs_ok, conn_count=2, reads_60s=194, read_p99_us=420),
            gateway=RuntimeGatewayView(obs=ObsStatus(state="UNOBSERVED"), known_paused=None),
            data=RuntimeDataView(
                obs=obs_data,
                proc_state="LIVE",
                run_id=f"{state.boot_seq}:10",
                feed_addr=state.feed_addr or "tcp://127.0.0.1:19100",
                feed_instance=state.feed_instance,
                maint_ops=state.maint_ops,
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
        t = state.now_us()
        return StrategySessionsView(
            items=(
                StrategySessionView(
                    strategy_id="alpha_meanrev",
                    active_generation=4,
                    process=StrategyProcessView(pid=14820, run_id=f"{state.boot_seq}:101", proc_state="LIVE"),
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
                    process=StrategyProcessView(pid=14825, run_id=f"{state.boot_seq}:102", proc_state="LIVE"),
                    last_hb_us=t - 700_000,
                    host_state=HostState.READY,
                ),
                StrategySessionView(
                    strategy_id="etf_spread",
                    active_generation=7,
                    process=StrategyProcessView(pid=14831, run_id=f"{state.boot_seq}:103", proc_state="LIVE"),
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

    def handle_catalog(_req: Any) -> StrategyCatalogView:
        t = state.now_us()
        prev_boot = state.boot_seq - 1
        gen_tpl = GenerationSummaryView(
            generation=4,
            state="ACTIVE",
            entry_point="alpha_meanrev:run",
            wheel_sha256="e1" * 32,
            env_id="f1" * 32,
            params_hash="11" * 32,
            book_cfg_hash="22" * 32,
            spec_hash="33" * 32,
            registered_us=t - 7_200_000_000,
            promoted_us=t - 3_600_000_000,
        )
        base_items: list[StrategyCatalogItem] = [
            StrategyCatalogItem(
                strategy_id="alpha_meanrev",
                desired_state="STOPPED" if is_last_run else "RUNNING",
                desired_ver=4,
                cleared=True,
                active_generation=4,
                latest_generation=4,
                last_run=LastRunRef(boot_seq=prev_boot, generation=4, prev_exit="UNCLEAN") if is_last_run else None,
                recent_generations=(gen_tpl,),
                book_ver=3,
            ),
            StrategyCatalogItem(
                strategy_id="csi500_rot",
                desired_state="STOPPED" if is_last_run else "RUNNING",
                desired_ver=2,
                cleared=True,
                active_generation=2,
                latest_generation=2,
                last_run=LastRunRef(boot_seq=prev_boot, generation=2, prev_exit="UNCLEAN") if is_last_run else None,
                book_ver=2,
            ),
            StrategyCatalogItem(
                strategy_id="etf_spread",
                desired_state="STOPPED" if is_last_run else "RUNNING",
                desired_ver=7,
                cleared=True,
                active_generation=7,
                latest_generation=7,
                last_run=LastRunRef(boot_seq=prev_boot, generation=7, prev_exit="UNCLEAN") if is_last_run else None,
                book_ver=5,
            ),
        ]
        by_id: dict[str, StrategyCatalogItem] = {item.strategy_id: item for item in base_items}
        by_id.update(state.extra_catalog)
        return StrategyCatalogView(items=tuple(by_id.values()))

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

    def handle_open_intents(_req: Any) -> OpenIntentsResult:
        t = state.now_us()
        if is_bigint:
            return OpenIntentsResult(
                items=(
                    OpenIntentView(
                        cid="ord_big_1",
                        account_id="acc_alpha",
                        strategy_id="alpha_meanrev",
                        book="main",
                        generation=4,
                        target_id=BIG_INT_1,
                        symbol="600519.SH",
                        biz=OrderBiz.BUY,
                        side=Side.BUY,
                        qty=BIG_INT_1,
                        filled_qty=state.upd_seq,
                        price_e4=BIG_INT_PRICE_E4,
                        dispatch_state=DispatchState.ACKED,
                        gateway_state=OrderState.ACCEPTED,
                        cancel_state=CancelState.NONE,
                        created_us=t - 10_000_000,
                    ),
                    OpenIntentView(
                        cid="ord_big_2",
                        account_id="acc_alpha",
                        strategy_id="alpha_meanrev",
                        book="main",
                        generation=4,
                        target_id=BIG_INT_1 - 1,
                        symbol="000001.SZ",
                        biz=OrderBiz.SELL,
                        side=Side.SELL,
                        qty=BIG_INT_1 - 1,
                        filled_qty=0,
                        price_e4=BIG_INT_PRICE_LOW_E4,
                        dispatch_state=DispatchState.ACKED,
                        gateway_state=OrderState.ACCEPTED,
                        cancel_state=CancelState.NONE,
                        created_us=t - 20_000_000,
                    ),
                    OpenIntentView(
                        cid="ord_big_3",
                        account_id="acc_beta",
                        strategy_id="csi500_rot",
                        book="main",
                        generation=2,
                        target_id=BIG_INT_1 + 1,
                        symbol="510500.SH",
                        biz=OrderBiz.BUY,
                        side=Side.BUY,
                        qty=BIG_INT_1 + 1,
                        filled_qty=0,
                        price_e4=BIG_INT_PRICE_HIGH_E4,
                        dispatch_state=DispatchState.ACKED,
                        gateway_state=OrderState.ACCEPTED,
                        cancel_state=CancelState.NONE,
                        created_us=t - 5_000_000,
                    ),
                )
            )
        return OpenIntentsResult(
            items=(
                OpenIntentView(
                    cid="ord_std_1",
                    account_id="acc_alpha",
                    strategy_id="alpha_meanrev",
                    book="main",
                    generation=4,
                    target_id=1092,
                    symbol="600519.SH",
                    biz=OrderBiz.BUY,
                    side=Side.BUY,
                    qty=100,
                    filled_qty=0,
                    price_e4=16_850_000,
                    dispatch_state=DispatchState.ACKED,
                    gateway_state=OrderState.ACCEPTED,
                    cancel_state=CancelState.NONE,
                    created_us=t - 15_000_000,
                ),
            )
        )

    def handle_book_ledger(_req: Any) -> BookLedgerView:
        return BookLedgerView(
            account_id="acc_alpha",
            cash_rows=(
                BookCashRowView(
                    account_id="acc_alpha",
                    strategy_id="alpha_meanrev",
                    book="main",
                    budget_cap_e4=BIG_INT_PRICE_E4 if is_bigint else 50_000_000_000,
                    settled_cash_e4=BIG_INT_PRICE_E4 if is_bigint else 42_000_000_000,
                    reserved_cash_e4=0,
                    pending_fill_cash_e4=0,
                    fee_est_e4=0,
                    commission_obs_e4=0,
                    commission_obs_missing_cnt=0,
                    fee_settled_e4=0,
                    fee_adj_e4=0,
                    realized_pnl_e4=BIG_INT_1 if is_bigint else 125_000_000,
                ),
            ),
            position_rows=(
                BookPositionRowView(
                    account_id="acc_alpha",
                    strategy_id="alpha_meanrev",
                    book="main",
                    symbol="600519.SH",
                    total_qty=BIG_INT_1 if is_bigint else 200,
                    yesterday_sellable_qty=200,
                    today_bought_qty=0,
                    reserved_sell_qty=0,
                    pending_fill_signed_qty=0,
                    avg_cost_e4=16_500_000,
                ),
            ),
        )

    def handle_barriers(_req: Any) -> BarriersView:
        t = state.now_us()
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
        t = state.now_us()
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
        t = state.now_us()
        pauses: list[PauseRowView] = [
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
        ]
        if is_cli_only:
            pauses = [
                PauseRowView(
                    pause_id="p-shutdown-01",
                    scope_type="GLOBAL",
                    scope_key="GLOBAL",
                    kind=PauseKind.SHUTDOWN,
                    pause_ver=1,
                    state="ACTIVE",
                    reason="eod-shutdown",
                    verify_audit_id=9007199254740993,
                    created_us=t - 180_000_000,
                ),
            ]
        return RiskQueuesView(
            pauses=tuple(pauses),
            queues=(
                QueueDepthView(account_id="acc_alpha", p0=0, p1=1, p2=0, p3=0, tokens_e4=180_000),
                QueueDepthView(account_id="acc_beta", p0=0, p1=0, p2=0, p3=0, tokens_e4=200_000),
            ),
        )

    def handle_operations(_req: Any) -> LongOperationsView:
        t = state.now_us()
        if is_last_run:
            return LongOperationsView(items=())
        return LongOperationsView(
            items=(
                LongOperationView(
                    operation_id=f"op-switch-{state.boot_seq}",
                    request_key="web.00000000-0000-4000-8000-000000000105",
                    action="strat_switch",
                    strategy_id="etf_spread",
                    scope_key="STRATEGY:etf_spread",
                    boot_seq=state.boot_seq,
                    phase="VERIFY",
                    state="RUNNING",
                    reason=None,
                    created_us=t - 15_000_000,
                    updated_us=t - 2_000_000,
                ),
                *(op for op in state.operations_by_id.values() if op.action == "data_maint"),
            )
        )

    def handle_audit(_req: Any) -> AuditTailPage:
        t = state.now_us()
        return AuditTailPage(
            items=(
                AuditEntryView(
                    audit_id=BIG_INT_1,
                    request_key="web.a8f2c100-7d3a-4b11-9012-000000000001",
                    action="pause",
                    scope_key="ACCOUNT:acc_beta",
                    os_user="trader",
                    peer_pid=14800,
                    result_code="OK",
                    ts_us=t - 320_000_000,
                ),
                AuditEntryView(
                    audit_id=BIG_INT_1 - 1,
                    request_key="web.a8f2c100-7d3a-4b11-9012-000000000002",
                    action="strat_start",
                    scope_key="STRATEGY:alpha_meanrev",
                    os_user="trader",
                    peer_pid=14800,
                    result_code="ACCEPTED",
                    ts_us=t - 900_000_000,
                ),
                AuditEntryView(
                    audit_id=BIG_INT_1 - 2,
                    request_key="cli.99f00112-4c1b-4a88-9012-000000000003",
                    action="strat_switch",
                    scope_key="STRATEGY:etf_spread",
                    os_user="ops",
                    peer_pid=14712,
                    result_code="ACCEPTED",
                    ts_us=t - 1_450_000_000,
                ),
                AuditEntryView(
                    audit_id=BIG_INT_1 - 3,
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

    def handle_platform_config(_req: Any) -> PlatformConfigView:
        return PlatformConfigView(
            config_sha256="a1" * 32,
            accounts=(
                AccountStaticView(
                    account_id="acc_alpha",
                    account_type=AccountType.STOCK,
                    entity_id="ent_cn_1",
                    enabled_biz=(OrderBiz.BUY, OrderBiz.SELL),
                    capital_cap_e4=100_000_000_000,
                ),
            ),
            enabled_algos=("TwapFixed",),
            max_legs=256,
            max_strategies=32,
        )

    def handle_env_refs(_req: Any) -> EnvRefsView:
        return EnvRefsView(
            catalog_ver=4,
            items=(EnvRefItem(env_id="f1" * 32, refs=("alpha_meanrev#4",)),),
        )

    def handle_resume_preview(_req: Any) -> ResumePreviewView:
        t = state.now_us()
        extra_leg = (
            (PreviewLeg(symbol="000001.SZ"), PreviewLeg(symbol="600519.SH", barrier_id=42, barrier_state_ver=3))
            if not state.resume_digest_mismatch
            else (PreviewLeg(symbol="000001.SZ"), PreviewLeg(symbol="600519.SH"))
        )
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
                strategies=(
                    PreviewStrategy(
                        strategy_id="alpha_meanrev",
                        active_generation=4,
                        desired_state="RUNNING",
                        proc_state="LIVE",
                        lease_live=True,
                        target=PreviewTarget(
                            book="main",
                            generation=4,
                            target_id=1092,
                            state=TargetState.WORKING,
                            state_ver=5,
                            abs_deadline_us=t + 3_600_000_000,
                        ),
                    ),
                ),
                paths=(
                    PreviewPath(
                        strategy_id="alpha_meanrev",
                        book="main",
                        account_id="acc_beta",
                        legs=extra_leg,
                        legs_total=2,
                        partial=("SOME_LEGS_SYMBOL_HELD",) if not state.resume_digest_mismatch else (),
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

    def _emit_topic(topic: str) -> None:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(fx.emit(topic))
        except RuntimeError:
            pass

    def handle_strat_start(req: Any) -> AcceptedOpResult | tuple[CtlCode, None]:
        t = state.now_us()
        sid = str(getattr(req.params, "strategy_id", ""))
        state.last_run_starts.append(sid)
        if is_last_run and len(state.last_run_starts) == 2:
            return (CtlCode.E_BUSY, None)
        op_id = f"op-start-{sid}-{len(state.last_run_starts)}"
        rk = getattr(req, "request_key", None) or f"web.start-{sid}"
        state.operations_by_id[op_id] = LongOperationView(
            operation_id=op_id,
            request_key=rk,
            action="strat_start",
            strategy_id=sid,
            scope_key=f"STRATEGY:{sid}",
            boot_seq=state.boot_seq,
            phase="DONE",
            state="SUCCEEDED",
            reason=None,
            created_us=t - 100_000,
            updated_us=t,
            finished_us=t,
        )
        if sid in state.extra_catalog:
            cur = state.extra_catalog[sid]
            state.extra_catalog[sid] = StrategyCatalogItem(
                strategy_id=cur.strategy_id,
                desired_state="RUNNING",
                desired_ver=cur.desired_ver + 1,
                cleared=cur.cleared,
                active_generation=cur.active_generation,
                latest_generation=cur.latest_generation,
                last_run=cur.last_run,
                recent_generations=cur.recent_generations,
                book_ver=cur.book_ver,
            )
            _emit_topic("strategy_changed")
        return AcceptedOpResult(operation_id=op_id, audit_id=BIG_INT_1 + len(state.last_run_starts))

    def handle_data_maint(req: Any) -> AcceptedOpResult:
        t = state.now_us()
        state.data_maint_writes.append(req.params)
        op_id = f"dm-{len(state.data_maint_writes):024x}"
        state.operations_by_id[op_id] = LongOperationView(
            operation_id=op_id,
            request_key=str(getattr(req, "request_key", None) or "web.maint"),
            action="data_maint",
            strategy_id=None,
            scope_key="GLOBAL",
            boot_seq=state.boot_seq,
            phase="QUEUED",
            state="ACCEPTED",
            reason=None,
            created_us=t,
            updated_us=t,
        )
        _emit_topic("operation_changed")
        return AcceptedOpResult(operation_id=op_id, audit_id=BIG_INT_1 + 30 + len(state.data_maint_writes))

    def handle_operation(req: Any) -> LongOperationView:
        t = state.now_us()
        op_id = str(getattr(req.params, "operation_id", "op-unknown"))
        if op_id in state.operations_by_id:
            return state.operations_by_id[op_id]
        return LongOperationView(
            operation_id=op_id,
            request_key="web.00000000-0000-4000-8000-000000000105",
            action="strat_start",
            strategy_id="alpha_meanrev",
            scope_key="STRATEGY:alpha_meanrev",
            boot_seq=state.boot_seq,
            phase="DONE",
            state="SUCCEEDED",
            reason=None,
            created_us=t - 100_000,
            updated_us=t,
            finished_us=t,
        )

    def handle_freeze(_req: Any) -> FreezeAck:
        return FreezeAck(barrier_id=99, barrier_state_ver=1, audit_id=BIG_INT_1 + 10)

    def handle_resume(req: Any) -> PauseResult:
        pid = str(getattr(req.params, "pause_id", "p-manual-01"))
        pver = int(getattr(req.params, "pause_ver", 2))
        return PauseResult(pause_id=pid, pause_ver=pver + 1, audit_id=BIG_INT_1 + 11)

    def handle_shutdown(_req: Any) -> AcceptedOpResult:
        return AcceptedOpResult(operation_id="op-shutdown-1", audit_id=BIG_INT_1 + 12)

    def handle_strat_deploy(req: Any) -> StratDeployResult:
        t = state.now_us()
        p = req.params
        sid = str(p.strategy_id)
        existing = state.extra_catalog.get(sid)
        prev_gen = int(
            (existing.latest_generation or 0) if existing is not None else (p.expected_latest_generation or 0)
        )
        new_gen = prev_gen + 1
        gen_row = GenerationSummaryView(
            generation=new_gen,
            state="REGISTERED",
            entry_point=p.spec.entry_point,
            wheel_sha256=p.spec.wheel_sha256,
            env_id=p.spec.env_id,
            params_hash=p.spec.params_hash,
            book_cfg_hash=p.spec.book_cfg_hash,
            spec_hash="33" * 32,
            registered_us=t,
            promoted_us=None,
        )
        prior_gens = existing.recent_generations if existing is not None else ()
        state.extra_catalog[sid] = StrategyCatalogItem(
            strategy_id=sid,
            desired_state=existing.desired_state if existing is not None else "STOPPED",
            desired_ver=existing.desired_ver if existing is not None else 1,
            cleared=True,
            active_generation=existing.active_generation if existing is not None else None,
            latest_generation=new_gen,
            last_run=existing.last_run if existing is not None else None,
            recent_generations=(*prior_gens, gen_row),
            book_ver=existing.book_ver if existing is not None else 1,
        )
        _emit_topic("strategy_changed")
        return StratDeployResult(strategy_id=sid, generation=new_gen, spec_hash="33" * 32, audit_id=BIG_INT_1 + 20)

    def handle_strat_switch(req: Any) -> AcceptedOpResult:
        t = state.now_us()
        p = req.params
        sid = str(p.strategy_id)
        target_gen = int(p.target_generation)
        existing = state.extra_catalog.get(sid)
        if existing is not None:
            updated_gens = tuple(
                GenerationSummaryView(
                    generation=g.generation,
                    state="ACTIVE" if g.generation == target_gen else g.state,
                    entry_point=g.entry_point,
                    wheel_sha256=g.wheel_sha256,
                    env_id=g.env_id,
                    params_hash=g.params_hash,
                    book_cfg_hash=g.book_cfg_hash,
                    spec_hash=g.spec_hash,
                    registered_us=g.registered_us,
                    promoted_us=t if g.generation == target_gen else g.promoted_us,
                )
                for g in existing.recent_generations
            )
            state.extra_catalog[sid] = StrategyCatalogItem(
                strategy_id=sid,
                desired_state=existing.desired_state,
                desired_ver=existing.desired_ver + 1,
                cleared=True,
                active_generation=target_gen,
                latest_generation=existing.latest_generation,
                last_run=existing.last_run,
                recent_generations=updated_gens,
                book_ver=(existing.book_ver or 0) + 1,
            )
        op_id = f"op-switch-{sid}-{target_gen}"
        rk = getattr(req, "request_key", None) or f"web.switch-{sid}"
        state.operations_by_id[op_id] = LongOperationView(
            operation_id=op_id,
            request_key=rk,
            action="strat_switch",
            strategy_id=sid,
            scope_key=f"STRATEGY:{sid}",
            boot_seq=state.boot_seq,
            phase="DONE",
            state="SUCCEEDED",
            reason=None,
            created_us=t - 100_000,
            updated_us=t,
            finished_us=t,
        )
        _emit_topic("strategy_changed")
        return AcceptedOpResult(operation_id=op_id, audit_id=BIG_INT_1 + 21)

    def handle_audit_receipt(req: Any) -> AuditReceiptView:
        rk = str(getattr(req.params, "request_key", ""))
        t = state.now_us()
        if state.receipt_mode == "COMMITTED":
            matched = next(
                (r for r in reversed(fx.requests) if r.request_key == rk),
                None,
            )
            action = matched.action if matched is not None else "freeze"
            scope_key = (matched.scope_key or "GLOBAL") if matched is not None else "ACCOUNT:acc_alpha"
            if matched is not None and matched.digest:
                digest = matched.digest
            elif matched is not None:
                _, digest = ctl_params_digest(action, scope_key, matched.params)
            else:
                digest = "0" * 64
            entry = AuditEntryView(
                audit_id=BIG_INT_1 + 50,
                request_key=rk,
                action=action,
                scope_key=scope_key,
                os_user="trader",
                peer_pid=14800,
                result_code="OK",
                ts_us=t,
            )
            result_kwargs: dict[str, Any] = {}
            if action == "freeze":
                result_kwargs["freeze"] = FreezeAck(barrier_id=99, barrier_state_ver=1, audit_id=BIG_INT_1 + 50)
            elif action in ("pause", "resume"):
                result_kwargs["pause"] = PauseResult(pause_id="p-9", pause_ver=1, audit_id=BIG_INT_1 + 50)
            elif action == "strat_deploy":
                result_kwargs["deploy"] = StratDeployResult(
                    strategy_id="beta_trend", generation=1, spec_hash="33" * 32, audit_id=BIG_INT_1 + 50
                )
            elif action in ("strat_switch", "strat_start", "strat_stop", "strat_restart", "shutdown", "data_maint"):
                result_kwargs["accepted"] = AcceptedOpResult(operation_id="op-receipt-1", audit_id=BIG_INT_1 + 50)
            else:
                result_kwargs["ok"] = OkResult()
            return AuditReceiptView(
                request_key=rk,
                state="COMMITTED",
                boot_seq=state.boot_seq,
                as_of_us=t,
                same_boot=True,
                entry=entry,
                digest=digest,
                **result_kwargs,
            )
        return AuditReceiptView(
            request_key=rk,
            state="NOT_FOUND",
            boot_seq=state.boot_seq,
            as_of_us=t,
        )

    def handle_strat_validate(req: Any) -> StratValidateResult:
        req_hash = str(req.params.spec.book_cfg_hash) if req is not None else CANONICAL_BOOK_SHA256
        state.validate_calls.append(req_hash)
        if state.validate_mode == "error":
            return StratValidateResult(
                valid=False,
                config_sha256=CANONICAL_BOOK_SHA256,
                errors=("book_config.routes: share_e8 sum must equal 100000000",),
                warnings=(),
            )
        if state.validate_mode == "hash_reask" and req_hash != CANONICAL_BOOK_SHA256:
            return StratValidateResult(
                valid=False,
                config_sha256=CANONICAL_BOOK_SHA256,
                errors=("spec.book_cfg_hash: mismatch with canonical book_config",),
                warnings=(),
            )
        return StratValidateResult(valid=True, config_sha256=CANONICAL_BOOK_SHA256, errors=(), warnings=())

    def handle_ledger_detail(req: Any) -> LedgerDetailView:
        bl = handle_book_ledger(req)
        return LedgerDetailView(
            cash_rows=bl.cash_rows,
            position_rows=bl.position_rows,
            direction_locks=(
                DirectionLockView(
                    entity_id="ent_alpha", symbol="600519.SH", side="BUY", account_id="acc_alpha", local_order_id=77
                ),
            ),
            unallocated=(UnallocatedView(account_id="acc_alpha", cash_delta_e4=-5_000, positions=()),),
        )

    def handle_activity(req: Any) -> ActivityPage:
        t = state.now_us()
        raw_kind = getattr(req.params, "kind", "orders")
        kind: Literal["targets", "orders", "trades"]
        if raw_kind == "targets":
            kind = "targets"
        elif raw_kind == "trades":
            kind = "trades"
        else:
            kind = "orders"
        before = getattr(req.params, "before", None)
        older = before is not None and before < ((1 << 63) - 1)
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

    def handle_subscribers(_req: Any) -> DataSubscribersPage:
        t = state.now_us()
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

    def handle_strategy_generations(req: Any) -> StrategyGenerationsPage:
        t = state.now_us()
        sid = getattr(req.params, "strategy_id", "alpha_meanrev")
        return StrategyGenerationsPage(
            strategy_id=sid,
            items=(
                GenerationSummaryView(
                    generation=4,
                    state="ACTIVE",
                    entry_point=f"{sid}:run",
                    wheel_sha256="e1" * 32,
                    env_id="f1" * 32,
                    params_hash="11" * 32,
                    book_cfg_hash="22" * 32,
                    spec_hash="33" * 32,
                    registered_us=t - 7_200_000_000,
                    promoted_us=t - 3_600_000_000,
                ),
            ),
            next_before=None,
        )

    def handle_config_blob(req: Any) -> ConfigBlobView:
        t = state.now_us()
        raw_kind = getattr(req.params, "kind", "PARAMS")
        kind: Literal["PARAMS", "BOOK_CONFIG"] = "BOOK_CONFIG" if raw_kind == "BOOK_CONFIG" else "PARAMS"
        sha = getattr(req.params, "sha256", "11" * 32)
        body = VALID_BOOK_CONFIG_JSON if kind == "BOOK_CONFIG" else '{"lookback":20,"threshold":1.5}'
        return ConfigBlobView(kind=kind, sha256=sha, body=body, created_us=t - 7_200_000_000)

    fx = FakeExec(boot_seq=state.boot_seq, drop_on_write=(sc == "unknown"))
    fx.handlers = {
        "runtime_info": handle_runtime_info,
        "strategy_sessions": handle_sessions,
        "strategy_catalog": handle_catalog,
        "strategy_generations": handle_strategy_generations,
        "config_blob": handle_config_blob,
        "account_gates": handle_gates,
        "open_intents": handle_open_intents,
        "book_ledger": handle_book_ledger,
        "ledger_detail": handle_ledger_detail,
        "activity": handle_activity,
        "data_subscribers": handle_subscribers,
        "barriers": handle_barriers,
        "baselines": handle_baselines,
        "risk_and_queues": handle_risk_queues,
        "operation": handle_operation,
        "operations": handle_operations,
        "audit_tail": handle_audit,
        "platform_config": handle_platform_config,
        "env_refs": handle_env_refs,
        "resume_preview": handle_resume_preview,
        "freeze": handle_freeze,
        "resume": handle_resume,
        "shutdown": handle_shutdown,
        "strat_deploy": handle_strat_deploy,
        "strat_switch": handle_strat_switch,
        "strat_start": handle_strat_start,
        "data_maint": handle_data_maint,
        "audit_receipt": handle_audit_receipt,
        "strat_validate": handle_strat_validate,
    }
    return fx
