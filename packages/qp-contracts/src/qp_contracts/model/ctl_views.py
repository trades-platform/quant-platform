"""Single full-view DTOs for qp-ctl/1 and ExecControlPort (doc/02 §9.2, doc/06 §2)."""

from __future__ import annotations

from typing import Literal

from qp_contracts.enums import (
    AccountType,
    BlockedReason,
    CancelState,
    DesiredState,
    DispatchState,
    ExecLifecycleState,
    ExecState,
    FreezeReason,
    GenerationState,
    HostState,
    InstrumentClass,
    LongOpState,
    ObsState,
    OrderBiz,
    OrderState,
    PauseKind,
    PriceType,
    ProcState,
    Readiness,
    Side,
    TargetState,
)
from qp_contracts.ids import (
    AccountId,
    BookId,
    ClientKey,
    Generation,
    Hex16,
    Int64,
    NonNegI64,
    PosI64,
    RequestKey,
    RunId,
    ScopeKeyStr,
    Sha256Hex,
    ShortStr,
    SourceId,
    StrategyId,
    Symbol,
    TargetId,
)
from qp_contracts.model.base import QpStruct
from qp_contracts.model.common import ExecDomain
from qp_contracts.model.facts import ReadinessFact, SessionFact
from qp_contracts.model.trigger import TriggerCounters, TriggerPlanSummary


class ObsStatus(QpStruct, frozen=True, kw_only=True):
    state: ObsState
    sampled_us: Int64 | None = None


class FreezeScope(QpStruct, frozen=True, kw_only=True):
    account_id: AccountId
    symbol: Symbol | None = None


class Evidence(QpStruct, frozen=True, kw_only=True):
    kind: ShortStr
    digest_sha256: Sha256Hex
    summary: ShortStr


class EvidenceBlob(QpStruct, frozen=True, kw_only=True):
    media_type: Literal["text/csv", "application/json"]
    content: str
    captured_us: Int64
    source_ref: ShortStr


class FreezeAck(QpStruct, frozen=True, kw_only=True):
    barrier_id: PosI64
    barrier_state_ver: PosI64
    audit_id: PosI64


class AccountCapsView(QpStruct, frozen=True, kw_only=True):
    account_id: AccountId
    biz: tuple[OrderBiz, ...]
    price_types: tuple[PriceType, ...]
    markets: tuple[Literal["SH", "SZ"], ...]
    instrument_classes: tuple[InstrumentClass, ...]
    orders_per_min: PosI64
    cancels_per_min: PosI64


class RuntimeConfigView(QpStruct, frozen=True, kw_only=True):
    sha256: Sha256Hex
    loaded_us: Int64


class RuntimeLifecycleView(QpStruct, frozen=True, kw_only=True):
    state: ExecLifecycleState
    shutdown_attempt: NonNegI64
    phase: ShortStr | None = None
    open_orders_left: NonNegI64 = 0


class RuntimeLoopView(QpStruct, frozen=True, kw_only=True):
    obs: ObsStatus
    lag_ms: NonNegI64 | None = None
    lag_p99_ms: NonNegI64 | None = None
    lag_max_ms: NonNegI64 | None = None


class RuntimeJournalView(QpStruct, frozen=True, kw_only=True):
    obs: ObsStatus
    synchronous: ShortStr | None = None
    db_bytes: NonNegI64 | None = None
    wal_bytes: NonNegI64 | None = None
    last_checkpoint_us: Int64 | None = None
    commits_60s: NonNegI64 = 0
    commit_p50_us: NonNegI64 | None = None
    commit_p99_us: NonNegI64 | None = None
    commit_max_us: NonNegI64 | None = None
    write_errors: NonNegI64 = 0
    inbox_backlog: NonNegI64 = 0


class RuntimeRefView(QpStruct, frozen=True, kw_only=True):
    obs: ObsStatus
    subscribed_cnt: NonNegI64 = 0
    subscribe_cap: NonNegI64 = 0
    ref_gen: NonNegI64 = 0
    stale_cnt: NonNegI64 = 0
    oldest_age_ms: NonNegI64 | None = None


class RuntimeReconView(QpStruct, frozen=True, kw_only=True):
    obs: ObsStatus
    last_verify_us: Int64 | None = None
    open_anomalies: NonNegI64 = 0


class RuntimeAlertView(QpStruct, frozen=True, kw_only=True):
    obs: ObsStatus
    queue_depth: NonNegI64 = 0
    last_webhook_us: Int64 | None = None
    last_heartbeat_us: Int64 | None = None
    degraded_reason: ShortStr | None = None


class RuntimeCtlView(QpStruct, frozen=True, kw_only=True):
    obs: ObsStatus
    conn_count: NonNegI64 = 0
    reads_60s: NonNegI64 = 0
    read_p99_us: NonNegI64 | None = None
    slow_disconnects: NonNegI64 = 0


class RuntimeGatewayView(QpStruct, frozen=True, kw_only=True):
    obs: ObsStatus
    known_paused: bool | None = None


class DataSourceHealthView(QpStruct, frozen=True, kw_only=True):
    source_id: SourceId
    role: Literal["SIGNAL", "REFERENCE"]
    status: Literal["OK", "STALE", "GAP", "DOWN"]
    src_gen: NonNegI64
    last_recv_us: Int64 | None = None
    lag_ms: NonNegI64 | None = None
    reconnects: NonNegI64 = 0
    subscribed_symbols: NonNegI64 = 0
    last_error: ShortStr | None = None


class DataCacheBriefView(QpStruct, frozen=True, kw_only=True):
    """Fixed-size qp-data cache counters carried on the 1 Hz health frame (the full inventory is a DataFeed read)."""

    history_rows: NonNegI64
    history_max_rows: NonNegI64
    digests: NonNegI64
    max_digests: NonNegI64
    live_series: NonNegI64
    staging_blocks: NonNegI64
    loader_inflight: NonNegI64


class RuntimeDataView(QpStruct, frozen=True, kw_only=True):
    obs: ObsStatus
    proc_state: ProcState
    run_id: RunId | None = None
    feed_addr: ShortStr | None = None
    sources: tuple[DataSourceHealthView, ...] = ()
    # Fingerprint of the data config the reporting qp-data instance runs with (None: not reported / older qp-data).
    config_sha256: Sha256Hex | None = None
    # Optional, absent from older qp-data: the DataFeed instance, cache counters, and the maintenance ops it serves.
    feed_instance: ShortStr | None = None
    cache: DataCacheBriefView | None = None
    maint_ops: tuple[ShortStr, ...] = ()
    # qp-exec's own counters for the qp-data stdio channel this boot: lines it refused (malformed, too long, wrong
    # fields) and well-formed frames of a kind it does not know (skipped). Each refused line is dropped alone.
    stdio_rejected_frames: NonNegI64 = 0
    stdio_unknown_frames: NonNegI64 = 0


class ActorRuntimeView(QpStruct, frozen=True, kw_only=True):
    account_id: AccountId
    gate_open: bool
    readiness: Readiness
    mailbox_depth: NonNegI64
    active_intents: NonNegI64
    unknown_cnt: NonNegI64
    unknown_oldest_us: Int64 | None = None
    cancel_p0_p3: tuple[NonNegI64, NonNegI64, NonNegI64, NonNegI64]
    last_commit_us: Int64 | None = None


class ChildProcRuntimeView(QpStruct, frozen=True, kw_only=True):
    kind: Literal["data", "strategy"]
    name: ShortStr
    pid: NonNegI64 | None = None
    proc_state: ProcState
    run_id: RunId | None = None
    started_us: Int64 | None = None
    last_exit_reason: ShortStr | None = None


class RuntimeInfoView(QpStruct, frozen=True, kw_only=True):
    env: ShortStr
    execution_group: ShortStr
    db_id: Hex16
    boot_seq: PosI64
    exec_boot_id: Hex16
    exec_state: ExecState
    exec_domains: tuple[ExecDomain, ...]
    config: RuntimeConfigView
    lifecycle: RuntimeLifecycleView
    loop: RuntimeLoopView
    journal: RuntimeJournalView
    sessions: tuple[SessionFact, ...]
    readiness: tuple[ReadinessFact, ...]
    caps: tuple[AccountCapsView, ...]
    ref: RuntimeRefView
    recon: RuntimeReconView
    alert: RuntimeAlertView
    ctl: RuntimeCtlView
    gateway: RuntimeGatewayView
    data: RuntimeDataView
    actors: tuple[ActorRuntimeView, ...]
    children: tuple[ChildProcRuntimeView, ...]
    truncated: bool = False


class AccountGateView(QpStruct, frozen=True, kw_only=True):
    account_id: AccountId
    account_type: AccountType
    gate_open: bool
    readiness: Readiness
    open_barriers: NonNegI64
    unknown_cnt: NonNegI64
    reasons: tuple[ShortStr, ...] = ()


class BookCashRowView(QpStruct, frozen=True, kw_only=True):
    account_id: AccountId
    strategy_id: StrategyId
    book: BookId
    budget_cap_e4: Int64
    settled_cash_e4: Int64
    reserved_cash_e4: Int64
    pending_fill_cash_e4: Int64
    fee_est_e4: Int64
    commission_obs_e4: Int64
    commission_obs_missing_cnt: NonNegI64
    fee_settled_e4: Int64
    fee_adj_e4: Int64
    realized_pnl_e4: Int64


class BookPositionRowView(QpStruct, frozen=True, kw_only=True):
    account_id: AccountId
    strategy_id: StrategyId
    book: BookId
    symbol: Symbol
    total_qty: Int64
    yesterday_sellable_qty: Int64
    today_bought_qty: Int64
    reserved_sell_qty: Int64
    pending_fill_signed_qty: Int64
    avg_cost_e4: Int64


class BookLedgerView(QpStruct, frozen=True, kw_only=True):
    account_id: AccountId
    cash_rows: tuple[BookCashRowView, ...]
    position_rows: tuple[BookPositionRowView, ...]


class OpenIntentView(QpStruct, frozen=True, kw_only=True):
    cid: ClientKey
    account_id: AccountId
    strategy_id: StrategyId
    book: BookId
    generation: Generation
    target_id: TargetId
    symbol: ShortStr | None = None
    biz: OrderBiz
    side: Side
    qty: PosI64 | None = None
    filled_qty: NonNegI64 = 0
    price_e4: PosI64 | None = None
    dispatch_state: DispatchState
    gateway_state: OrderState | None = None
    cancel_state: CancelState = CancelState.NONE
    created_us: Int64


class DataSubscriberView(QpStruct, frozen=True, kw_only=True):
    strategy_id: StrategyId
    queue_depth: NonNegI64
    dropped_cnt: NonNegI64
    last_delivered_us: Int64 | None = None


class DataSubscribersPage(QpStruct, frozen=True, kw_only=True):
    items: tuple[DataSubscriberView, ...]
    next_cursor: ShortStr | None = None


class LastRunRef(QpStruct, frozen=True, kw_only=True):
    boot_seq: PosI64
    generation: Generation
    prev_exit: Literal["CLEAN", "UNCLEAN"]


class GenerationSummaryView(QpStruct, frozen=True, kw_only=True):
    generation: Generation
    state: GenerationState
    entry_point: ShortStr
    wheel_sha256: Sha256Hex
    env_id: Sha256Hex
    params_hash: Sha256Hex
    book_cfg_hash: Sha256Hex
    spec_hash: Sha256Hex
    registered_us: Int64
    promoted_us: Int64 | None = None


class StrategyCatalogItem(QpStruct, frozen=True, kw_only=True):
    strategy_id: StrategyId
    desired_state: DesiredState
    desired_ver: PosI64
    stop_reason: ShortStr | None = None
    cleared: bool
    active_generation: Generation | None = None
    latest_generation: Generation | None = None
    last_run: LastRunRef | None = None
    note: str = ""
    recent_generations: tuple[GenerationSummaryView, ...] = ()
    # Producer sets this only with the switch_cas capability; None then means "no book row yet" (first activation).
    book_ver: NonNegI64 | None = None


class StrategyCatalogView(QpStruct, frozen=True, kw_only=True):
    items: tuple[StrategyCatalogItem, ...]


class StrategyGenerationsPage(QpStruct, frozen=True, kw_only=True):
    strategy_id: StrategyId
    items: tuple[GenerationSummaryView, ...]
    next_before: Generation | None = None


class ConfigBlobView(QpStruct, frozen=True, kw_only=True):
    kind: Literal["PARAMS", "BOOK_CONFIG"]
    sha256: Sha256Hex
    body: str
    created_us: Int64


class AccountStaticView(QpStruct, frozen=True, kw_only=True):
    account_id: AccountId
    account_type: AccountType
    entity_id: ShortStr
    enabled_biz: tuple[OrderBiz, ...]
    capital_cap_e4: PosI64


class PlatformConfigView(QpStruct, frozen=True, kw_only=True):
    config_sha256: Sha256Hex
    accounts: tuple[AccountStaticView, ...]
    enabled_algos: tuple[ShortStr, ...]
    max_legs: PosI64
    max_strategies: PosI64


class TargetLegRouteView(QpStruct, frozen=True, kw_only=True):
    account_id: AccountId
    symbol: Symbol
    desired: Int64
    held: Int64
    in_flight: Int64
    blocked: tuple[BlockedReason, ...] = ()


class ParentProgressView(QpStruct, frozen=True, kw_only=True):
    parent_id: ShortStr
    account_id: AccountId
    symbol: Symbol
    algo_name: ShortStr
    total_qty: PosI64
    emitted_slices: NonNegI64
    filled_qty: NonNegI64
    active_cid: ClientKey | None = None
    state: ShortStr


class TargetDetailView(QpStruct, frozen=True, kw_only=True):
    strategy_id: StrategyId
    book: BookId
    generation: Generation
    target_id: TargetId
    state: TargetState
    state_ver: PosI64
    abs_deadline_us: Int64 | None = None
    blocked: tuple[BlockedReason, ...] = ()
    routes: tuple[TargetLegRouteView, ...] = ()
    parents: tuple[ParentProgressView, ...] = ()


class ActivityRecordView(QpStruct, frozen=True, kw_only=True):
    kind: Literal["targets", "orders", "trades"]
    record_id: ShortStr
    ts_us: Int64
    account_id: AccountId | None = None
    strategy_id: StrategyId
    book: BookId
    generation: Generation
    target_id: TargetId
    symbol: Symbol | None = None
    summary: ShortStr


class ActivityPage(QpStruct, frozen=True, kw_only=True):
    items: tuple[ActivityRecordView, ...]
    next_before: Int64 | None = None


class AuditEntryView(QpStruct, frozen=True, kw_only=True):
    audit_id: PosI64
    request_key: RequestKey
    action: ShortStr
    scope_key: ScopeKeyStr
    target_ref: ShortStr = ""
    operation_id: ShortStr | None = None
    os_user: ShortStr
    peer_pid: NonNegI64
    result_code: ShortStr
    ts_us: Int64


class AuditTailPage(QpStruct, frozen=True, kw_only=True):
    items: tuple[AuditEntryView, ...]
    next_before: PosI64 | None = None


class LongOperationView(QpStruct, frozen=True, kw_only=True):
    operation_id: ShortStr
    request_key: RequestKey
    action: ShortStr
    strategy_id: StrategyId | None = None
    scope_key: ScopeKeyStr
    boot_seq: PosI64
    phase: ShortStr
    state: LongOpState
    reason: ShortStr | None = None
    created_us: Int64
    updated_us: Int64
    finished_us: Int64 | None = None


class LongOperationsView(QpStruct, frozen=True, kw_only=True):
    items: tuple[LongOperationView, ...]


class EnvRefItem(QpStruct, frozen=True, kw_only=True):
    env_id: Sha256Hex
    refs: tuple[ShortStr, ...]


class EnvRefsView(QpStruct, frozen=True, kw_only=True):
    catalog_ver: NonNegI64
    items: tuple[EnvRefItem, ...]


class LinkBackpressureView(QpStruct, frozen=True, kw_only=True):
    hi_queue: NonNegI64
    lo_coalesced: NonNegI64


class StrategyProcessView(QpStruct, frozen=True, kw_only=True):
    pid: NonNegI64 | None = None
    run_id: RunId | None = None
    proc_state: ProcState
    exit_code: Int64 | None = None


class CurrentTargetRef(QpStruct, frozen=True, kw_only=True):
    book: BookId
    generation: Generation
    target_id: TargetId
    state: TargetState
    state_ver: PosI64
    blocked: tuple[BlockedReason, ...] = ()


class StrategySessionView(QpStruct, frozen=True, kw_only=True):
    strategy_id: StrategyId
    active_generation: Generation | None = None
    process: StrategyProcessView
    lease_conn_gen: ShortStr | None = None
    last_hb_us: Int64 | None = None
    host_state: HostState | None = None
    blocked: tuple[BlockedReason, ...] = ()
    link: LinkBackpressureView | None = None
    api_version: PosI64 | None = None
    plan_hash: Sha256Hex | None = None
    plan_summary: TriggerPlanSummary | None = None
    triggers: TriggerCounters | None = None
    # With current_targets: one row per registered strategy and () means "no active target".
    current_targets: tuple[CurrentTargetRef, ...] = ()
    loop_lag_ms: NonNegI64 | None = None
    data_lag_ms: NonNegI64 | None = None


class StrategySessionsView(QpStruct, frozen=True, kw_only=True):
    items: tuple[StrategySessionView, ...]


class BarrierRowView(QpStruct, frozen=True, kw_only=True):
    barrier_id: PosI64
    account_id: AccountId
    scope_level: Literal["ACCOUNT", "SYMBOL"]
    symbol: Symbol | None = None
    reason: ShortStr
    state: ShortStr
    state_ver: PosI64
    baseline_id: ShortStr | None = None
    created_us: Int64
    updated_us: Int64
    # (domain, account_id, segment) is the comparison key against watermarks and replay marks; None means unknown.
    domain: ExecDomain | None = None
    segment: NonNegI64 | None = None


class WatermarkRowView(QpStruct, frozen=True, kw_only=True):
    account_id: AccountId
    segment: NonNegI64
    last_applied_seq: NonNegI64
    replay_head_seq: NonNegI64
    resync_next_seq: NonNegI64 | None = None
    verified_seq: NonNegI64
    verified_by: ShortStr
    baseline_id: ShortStr | None = None
    observe_all: bool | None = None
    domain: ExecDomain | None = None


class ReplayMarkRowView(QpStruct, frozen=True, kw_only=True):
    account_id: AccountId
    segment: NonNegI64
    broker_session_gen: ShortStr
    start_cursor_seq: NonNegI64
    cursor_seq: NonNegI64
    trusted_origin: bool
    recorded_us: Int64
    domain: ExecDomain | None = None


class BarriersView(QpStruct, frozen=True, kw_only=True):
    barriers: tuple[BarrierRowView, ...]
    watermarks: tuple[WatermarkRowView, ...]
    replay_marks: tuple[ReplayMarkRowView, ...]


class ManualBaselineView(QpStruct, frozen=True, kw_only=True):
    baseline_id: ShortStr
    barrier_id: PosI64
    account_id: AccountId
    scope_level: Literal["ACCOUNT", "SYMBOL"]
    symbol: Symbol | None = None
    covered_seq: NonNegI64 | None = None
    evidence_sha256: Sha256Hex
    evidence_ref: ShortStr
    operator: ShortStr
    approved_us: Int64


class AnomalyRowView(QpStruct, frozen=True, kw_only=True):
    anomaly_id: PosI64
    account_id: AccountId
    kind: ShortStr
    symbol: Symbol | None = None
    resolved: bool
    detected_us: Int64


class BaselinesView(QpStruct, frozen=True, kw_only=True):
    manual_baselines: tuple[ManualBaselineView, ...]
    open_anomalies: tuple[AnomalyRowView, ...]


class DirectionLockView(QpStruct, frozen=True, kw_only=True):
    entity_id: ShortStr
    symbol: Symbol
    side: Literal["BUY", "SELL"]
    account_id: AccountId
    local_order_id: PosI64


class UnallocatedView(QpStruct, frozen=True, kw_only=True):
    account_id: AccountId
    cash_delta_e4: Int64
    positions: tuple[tuple[Symbol, Int64], ...] = ()


class LedgerDetailView(QpStruct, frozen=True, kw_only=True):
    cash_rows: tuple[BookCashRowView, ...]
    position_rows: tuple[BookPositionRowView, ...]
    direction_locks: tuple[DirectionLockView, ...] = ()
    unallocated: tuple[UnallocatedView, ...] = ()


class PauseRowView(QpStruct, frozen=True, kw_only=True):
    pause_id: ShortStr
    scope_type: Literal["GLOBAL", "ACCOUNT", "STRATEGY", "BOOK"]
    scope_key: ScopeKeyStr
    kind: PauseKind
    pause_ver: PosI64
    state: Literal["ACTIVE", "RELEASED"]
    reason: ShortStr
    verify_audit_id: PosI64 | None = None
    created_us: Int64
    released_us: Int64 | None = None


class QueueDepthView(QpStruct, frozen=True, kw_only=True):
    account_id: AccountId
    p0: NonNegI64
    p1: NonNegI64
    p2: NonNegI64
    p3: NonNegI64
    tokens_e4: NonNegI64


class RiskQueuesView(QpStruct, frozen=True, kw_only=True):
    pauses: tuple[PauseRowView, ...]
    fee_overflow_accounts: tuple[AccountId, ...] = ()
    queues: tuple[QueueDepthView, ...] = ()


class FreezeReasonMeta(QpStruct, frozen=True, kw_only=True):
    reason: FreezeReason
    summary: ShortStr


# --- resume_preview: read-only impact preview for resuming one MANUAL pause ---

PreviewBlocker = Literal[
    "NO_LEASE",
    "NO_ACTIVE_TARGET",
    "TARGET_EXPIRED",
    "GATEWAY_PAUSED",
    "OTHER_PAUSE",
    "ACCOUNT_BARRIER",
    "ALL_LEGS_SYMBOL_HELD",
    "SESSION_NOT_LIVE",
    "ACCOUNT_UNKNOWN",
]
# Gates that only concern the current target; a new target is not blocked by them.
PREVIEW_TARGET_ONLY_BLOCKERS: tuple[PreviewBlocker, ...] = (
    "NO_ACTIVE_TARGET",
    "TARGET_EXPIRED",
    "ALL_LEGS_SYMBOL_HELD",
)
PreviewPartial = Literal["FEE_OVERFLOW_OPENING", "SOME_LEGS_SYMBOL_HELD"]
# Reasons defined today for complete == false; the wire field stays ShortStr so new reasons still decode.
PREVIEW_INCOMPLETE_REASONS: tuple[str, ...] = (
    "PATHS_OVER_LIMIT",
    "LEGS_OVER_LIMIT",
    "BARRIERS_OVER_LIMIT",
    "ACCOUNTS_OVER_LIMIT",
    "STRATEGIES_OVER_LIMIT",
    "PAUSES_OVER_LIMIT",
    "INCONSISTENT",
)

PREVIEW_MAX_PAUSES = 64
PREVIEW_MAX_ACCOUNTS = 64
PREVIEW_MAX_STRATEGIES = 64
PREVIEW_MAX_PATHS = 256
PREVIEW_MAX_LEGS_TOTAL = 4096
PREVIEW_MAX_ACCOUNT_BARRIERS = 32
PREVIEW_MAX_SYMBOL_BARRIERS = 256


class PreviewBarrierRef(QpStruct, frozen=True, kw_only=True):
    barrier_id: PosI64
    state_ver: PosI64
    state: ShortStr
    symbol: Symbol | None = None


class PreviewPause(QpStruct, frozen=True, kw_only=True):
    pause_id: ShortStr
    kind: PauseKind
    scope_key: ScopeKeyStr
    pause_ver: PosI64


class PreviewAccount(QpStruct, frozen=True, kw_only=True):
    account_id: AccountId
    readiness: Readiness
    unknown_cnt: NonNegI64
    account_barriers: tuple[PreviewBarrierRef, ...] = ()
    symbol_barriers: tuple[PreviewBarrierRef, ...] = ()


class PreviewLeg(QpStruct, frozen=True, kw_only=True):
    symbol: Symbol
    barrier_id: PosI64 | None = None
    barrier_state_ver: PosI64 | None = None

    def __post_init__(self) -> None:
        if (self.barrier_id is None) != (self.barrier_state_ver is None):
            raise ValueError("PreviewLeg.barrier_id and barrier_state_ver must be set together")


class PreviewTarget(QpStruct, frozen=True, kw_only=True):
    book: BookId
    generation: Generation
    target_id: TargetId
    state: TargetState
    state_ver: PosI64
    abs_deadline_us: Int64 | None = None


class PreviewStrategy(QpStruct, frozen=True, kw_only=True):
    strategy_id: StrategyId
    active_generation: Generation
    desired_state: DesiredState
    proc_state: ProcState
    lease_live: bool
    target: PreviewTarget | None = None


class PreviewPath(QpStruct, frozen=True, kw_only=True):
    strategy_id: StrategyId
    book: BookId
    account_id: AccountId
    blockers: tuple[PreviewBlocker, ...] = ()
    new_target_blockers: tuple[PreviewBlocker, ...] = ()
    partial: tuple[PreviewPartial, ...] = ()
    other_pause_ids: tuple[ShortStr, ...] = ()
    legs: tuple[PreviewLeg, ...] = ()
    legs_total: NonNegI64 = 0
    may_trade: bool
    open_for_new: bool

    def __post_init__(self) -> None:
        expected_new = tuple(b for b in self.blockers if b not in PREVIEW_TARGET_ONLY_BLOCKERS)
        if self.new_target_blockers != expected_new:
            raise ValueError("new_target_blockers must equal blockers minus PREVIEW_TARGET_ONLY_BLOCKERS")
        if self.may_trade != (self.blockers == ()):
            raise ValueError("may_trade must equal (blockers == ())")
        if self.open_for_new != (self.new_target_blockers == ()):
            raise ValueError("open_for_new must equal (new_target_blockers == ())")
        if self.legs_total < len(self.legs):
            raise ValueError("legs_total must be >= len(legs)")
        if [leg.symbol for leg in self.legs] != sorted({leg.symbol for leg in self.legs}):
            raise ValueError("legs must be unique and sorted by symbol")


class ResumePreviewView(QpStruct, frozen=True, kw_only=True):
    pause: PreviewPause
    lifecycle_state: ExecLifecycleState
    exec_state: ExecState
    as_of_us: Int64
    complete: bool
    incomplete_reason: ShortStr | None = None
    other_pauses: tuple[PreviewPause, ...] = ()
    accounts: tuple[PreviewAccount, ...] = ()
    strategies: tuple[PreviewStrategy, ...] = ()
    paths: tuple[PreviewPath, ...] = ()
    last_gate: bool
    evidence_digest: Sha256Hex

    def __post_init__(self) -> None:
        if self.pause.kind != PauseKind.MANUAL:
            raise ValueError("resume_preview is only defined for MANUAL pauses")
        if self.complete != (self.incomplete_reason is None):
            raise ValueError("incomplete_reason must be set exactly when complete is false")
        if self.last_gate != any(p.may_trade or p.open_for_new for p in self.paths):
            raise ValueError("last_gate must equal any(path.may_trade or path.open_for_new)")
        if self.complete and any(p.legs_total != len(p.legs) for p in self.paths):
            raise ValueError("a complete preview lists every leg")
        _check_preview_limits(self)


def _check_preview_limits(view: ResumePreviewView) -> None:
    limits = (
        (len(view.other_pauses), PREVIEW_MAX_PAUSES, "other_pauses"),
        (len(view.accounts), PREVIEW_MAX_ACCOUNTS, "accounts"),
        (len(view.strategies), PREVIEW_MAX_STRATEGIES, "strategies"),
        (len(view.paths), PREVIEW_MAX_PATHS, "paths"),
        (sum(len(p.legs) for p in view.paths), PREVIEW_MAX_LEGS_TOTAL, "legs"),
        (max((len(a.account_barriers) for a in view.accounts), default=0), PREVIEW_MAX_ACCOUNT_BARRIERS, "barriers"),
        (max((len(a.symbol_barriers) for a in view.accounts), default=0), PREVIEW_MAX_SYMBOL_BARRIERS, "barriers"),
    )
    for count, cap, name in limits:
        if count > cap:
            raise ValueError(f"resume_preview {name} over limit ({count} > {cap})")
