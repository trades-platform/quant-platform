"""qp-ctl/1 action registry, strict write Params, Results, and InstanceCtx (doc/02 §9)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Annotated, Literal

import msgspec
from msgspec import Meta

from qp_contracts.ctl.scope import Scope, ScopeKind, format_scope_key
from qp_contracts.enums import BarPeriod, FreezeReason, PauseKind
from qp_contracts.ids import (
    AccountId,
    BookId,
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
    TradingDay,
)
from qp_contracts.model.base import QpStruct
from qp_contracts.model.ctl_views import (
    AccountGateView,
    ActivityPage,
    AuditEntryView,
    AuditTailPage,
    BarriersView,
    BaselinesView,
    BookLedgerView,
    ConfigBlobView,
    DataSubscribersPage,
    EnvRefsView,
    EvidenceBlob,
    FreezeAck,
    LedgerDetailView,
    LongOperationsView,
    LongOperationView,
    OpenIntentView,
    PlatformConfigView,
    ResumePreviewView,
    RiskQueuesView,
    RuntimeInfoView,
    StrategyCatalogView,
    StrategyGenerationsPage,
    StrategySessionsView,
    TargetDetailView,
)
from qp_contracts.model.data_inspect import DataMaintAdjustMode, DataMaintOp, maint_range_error
from qp_contracts.model.target import BookConfig, GenerationSpec

CtlTopic = Literal[
    "gate_changed",
    "barrier_updated",
    "unknown_detected",
    "anomaly_logged",
    "strategy_changed",
    "pause_changed",
    "lifecycle_changed",
    "module_changed",
    "ledger_changed",
    "operation_changed",
    "audit_appended",
]


class StrictParams(
    msgspec.Struct,
    frozen=True,
    kw_only=True,
    omit_defaults=True,
    forbid_unknown_fields=True,
):
    """Base for qp-ctl/1 action parameters: unknown fields are strictly rejected."""


class InstanceCtx(StrictParams, frozen=True, kw_only=True):
    """Observed qp-exec instance context sent by caller on every write request (doc/02 §9.1)."""

    env: ShortStr
    execution_group: ShortStr
    db_id: Hex16
    boot_seq: PosI64


# --- Read & Watch Params ---


class EmptyParams(StrictParams, frozen=True, kw_only=True):
    pass


class PingResult(QpStruct, frozen=True, kw_only=True):
    server_us: Int64
    boot_seq: PosI64


class AccountOptParams(StrictParams, frozen=True, kw_only=True):
    account_id: AccountId | None = None


class AccountGatesResult(QpStruct, frozen=True, kw_only=True):
    items: tuple[AccountGateView, ...]


class AccountReqParams(StrictParams, frozen=True, kw_only=True):
    account_id: AccountId


OPEN_INTENTS_MAX_ITEMS = 512


class OpenIntentsResult(QpStruct, frozen=True, kw_only=True):
    items: tuple[OpenIntentView, ...]
    # With bounded_intents the producer always sets truncated; None means completeness is unknown (older producer).
    truncated: bool | None = None
    total: NonNegI64 | None = None


class StrategyOptParams(StrictParams, frozen=True, kw_only=True):
    strategy_id: StrategyId | None = None


class StrategyGenerationsParams(StrictParams, frozen=True, kw_only=True):
    strategy_id: StrategyId
    before: Generation | None = None
    limit: Annotated[int, Meta(ge=1, le=50)] = 50


class ConfigBlobParams(StrictParams, frozen=True, kw_only=True):
    kind: Literal["PARAMS", "BOOK_CONFIG"]
    sha256: Sha256Hex


class TargetDetailParams(StrictParams, frozen=True, kw_only=True):
    strategy_id: StrategyId
    book: BookId
    generation: Generation
    target_id: TargetId


class ActivityParams(StrictParams, frozen=True, kw_only=True):
    kind: Literal["targets", "orders", "trades"]
    account_id: AccountId | None = None
    strategy_id: StrategyId | None = None
    before: Int64 | None = None
    limit: Annotated[int, Meta(ge=1, le=200)] = 50


class AuditTailParams(StrictParams, frozen=True, kw_only=True):
    scope: ScopeKeyStr | None = None
    before: PosI64 | None = None
    limit: Annotated[int, Meta(ge=1, le=200)] = 50


class DataSubscribersParams(StrictParams, frozen=True, kw_only=True):
    after: ShortStr | None = None
    limit: Annotated[int, Meta(ge=1, le=100)] = 100


class OperationQueryParams(StrictParams, frozen=True, kw_only=True):
    operation_id: ShortStr | None = None
    request_key: RequestKey | None = None


class OperationsParams(StrictParams, frozen=True, kw_only=True):
    active_only: bool = False


class EnvRefsParams(StrictParams, frozen=True, kw_only=True):
    env_id: Sha256Hex | None = None


class WatchParams(StrictParams, frozen=True, kw_only=True):
    topics: tuple[CtlTopic, ...]


class WatchResult(QpStruct, frozen=True, kw_only=True):
    sub_id: PosI64
    topic_vers: dict[CtlTopic, NonNegI64]


class UnwatchParams(StrictParams, frozen=True, kw_only=True):
    sub_id: PosI64


class OkResult(QpStruct, frozen=True, kw_only=True):
    ok: bool = True


class ResumePreviewParams(StrictParams, frozen=True, kw_only=True):
    pause_id: ShortStr
    pause_ver: PosI64


# Deterministic system audit keys use this prefix; external callers must never send it.
SYSTEM_REQUEST_KEY_PREFIX = "sys:"


def is_external_request_key(key: str) -> bool:
    return not key.startswith(SYSTEM_REQUEST_KEY_PREFIX)


class AuditReceiptParams(StrictParams, frozen=True, kw_only=True):
    request_key: RequestKey


# --- Write Params & Results ---


class StratValidateParams(StrictParams, frozen=True, kw_only=True):
    strategy_id: StrategyId
    spec: GenerationSpec
    params_canonical: str
    book_config: BookConfig


class StratValidateResult(QpStruct, frozen=True, kw_only=True):
    valid: bool
    config_sha256: Sha256Hex
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


class StratDeployParams(StrictParams, frozen=True, kw_only=True):
    strategy_id: StrategyId
    expected_latest_generation: Generation | None = None
    spec: GenerationSpec
    params_canonical: str
    book_config: BookConfig
    note: str = ""


class StratDeployResult(QpStruct, frozen=True, kw_only=True):
    strategy_id: StrategyId
    generation: Generation
    spec_hash: Sha256Hex
    audit_id: PosI64


class AcceptedOpResult(QpStruct, frozen=True, kw_only=True):
    status: Literal["ACCEPTED"] = "ACCEPTED"
    operation_id: ShortStr
    audit_id: PosI64


class StratSwitchParams(StrictParams, frozen=True, kw_only=True):
    strategy_id: StrategyId
    target_generation: Generation
    expected_active_generation: Generation | None = None
    expected_book_ver: NonNegI64 | None = None


class StratStartParams(StrictParams, frozen=True, kw_only=True):
    strategy_id: StrategyId
    generation: Generation
    expected_desired_ver: PosI64


class StratStopParams(StrictParams, frozen=True, kw_only=True):
    strategy_id: StrategyId
    generation: Generation
    expected_desired_ver: PosI64
    run_id: RunId


class WithdrawParams(StrictParams, frozen=True, kw_only=True):
    strategy_id: StrategyId
    book: BookId
    generation: Generation
    target_id: TargetId
    reason: ShortStr


class DataRestartParams(StrictParams, frozen=True, kw_only=True):
    run_id: RunId
    reason: ShortStr


class DataMaintParams(StrictParams, frozen=True, kw_only=True):
    """Verify or prefetch whole finalised history days of one series of the bound SIGNAL source.

    Pinned to the qp-data instance seen in `runtime_info.data` (`run_id` + `feed_instance`). The day range must be
    real calendar days within the per-period span limit; `end_day < D` is checked by qp-data.
    """

    run_id: RunId
    feed_instance: ShortStr
    op: DataMaintOp
    source_id: SourceId
    symbol: Symbol
    period: BarPeriod
    adjust_mode: DataMaintAdjustMode
    start_day: TradingDay
    end_day: TradingDay
    reason: ShortStr

    def __post_init__(self) -> None:
        err = maint_range_error(self.period, self.start_day, self.end_day)
        if err is not None:
            raise ValueError(err)


class PauseParams(StrictParams, frozen=True, kw_only=True):
    cancel_open: bool = False
    reason: ShortStr


class PauseResult(QpStruct, frozen=True, kw_only=True):
    pause_id: ShortStr
    pause_ver: PosI64
    audit_id: PosI64


class FreezeParams(StrictParams, frozen=True, kw_only=True):
    account_id: AccountId
    symbol: Symbol | None = None
    reason: FreezeReason
    evidence: EvidenceBlob | None = None


class ResumeParams(StrictParams, frozen=True, kw_only=True):
    pause_id: ShortStr
    pause_ver: PosI64
    reason: ShortStr
    require_kind: PauseKind | None = None
    verify_audit_id: PosI64 | None = None


class ShutdownParams(StrictParams, frozen=True, kw_only=True):
    reason: ShortStr


class ShutdownAbortParams(StrictParams, frozen=True, kw_only=True):
    shutdown_attempt: PosI64
    reason: ShortStr


class ShutdownVerifyParams(StrictParams, frozen=True, kw_only=True):
    pause_id: ShortStr
    pause_ver: PosI64
    reason: ShortStr


class BarrierCloseParams(StrictParams, frozen=True, kw_only=True):
    barrier_id: PosI64
    barrier_state_ver: PosI64
    evidence: EvidenceBlob
    reason: ShortStr


class BarrierCloseResult(QpStruct, frozen=True, kw_only=True):
    barrier_id: PosI64
    barrier_state_ver: PosI64
    baseline_id: ShortStr
    audit_id: PosI64


RECEIPT_RESULT_FIELDS: tuple[str, ...] = ("pause", "freeze", "deploy", "accepted", "barrier", "ok")

# Which receipt field carries the projected first result of each write action.
RECEIPT_FIELD_BY_ACTION: Mapping[str, str] = MappingProxyType(
    {
        "pause": "pause",
        "resume": "pause",
        "freeze": "freeze",
        "strat_deploy": "deploy",
        "strat_switch": "accepted",
        "strat_start": "accepted",
        "strat_stop": "accepted",
        "strat_restart": "accepted",
        "shutdown": "accepted",
        "barrier_close": "barrier",
        "unfreeze": "barrier",
        "withdraw": "ok",
        "data_restart": "ok",
        "data_maint": "accepted",
        "shutdown_abort": "ok",
        "shutdown_verify": "ok",
    }
)


class AuditReceiptView(QpStruct, frozen=True, kw_only=True):
    """First committed result of a write, looked up by request_key (read-only; never re-executes)."""

    request_key: RequestKey
    state: Literal["COMMITTED", "NOT_FOUND"]
    boot_seq: PosI64
    as_of_us: Int64
    same_boot: bool | None = None
    entry: AuditEntryView | None = None
    digest: Sha256Hex | None = None
    pause: PauseResult | None = None
    freeze: FreezeAck | None = None
    deploy: StratDeployResult | None = None
    accepted: AcceptedOpResult | None = None
    barrier: BarrierCloseResult | None = None
    ok: OkResult | None = None
    operation: LongOperationView | None = None

    def __post_init__(self) -> None:
        present = [name for name in RECEIPT_RESULT_FIELDS if getattr(self, name) is not None]
        if self.state == "NOT_FOUND":
            if present or self.same_boot is not None or self.entry is not None or self.digest is not None:
                raise ValueError("a NOT_FOUND receipt carries no record, digest or result")
            if self.operation is not None:
                raise ValueError("a NOT_FOUND receipt carries no operation")
            return
        if self.same_boot is None or self.entry is None or self.digest is None:
            raise ValueError("a COMMITTED receipt requires same_boot, entry and digest")
        if self.entry.request_key != self.request_key:
            raise ValueError("receipt entry.request_key must equal request_key")
        if len(present) != 1:
            raise ValueError("a COMMITTED receipt carries exactly one result field")
        expected = RECEIPT_FIELD_BY_ACTION.get(self.entry.action)
        if expected is not None and present[0] != expected:
            raise ValueError(f"action {self.entry.action!r} projects into {expected!r}, not {present[0]!r}")


ActionKind = Literal["read", "watch", "write"]
IdemKind = Literal["none", "state", "cas", "register"]
ScopeSource = Literal["FIXED_GLOBAL", "PARAMS", "CHOSEN", "DB"]

_GLOBAL_ONLY: frozenset[ScopeKind] = frozenset({"GLOBAL"})
_PAUSE_SCOPES: frozenset[ScopeKind] = frozenset({"GLOBAL", "ACCOUNT", "STRATEGY", "BOOK"})


@dataclass(frozen=True, slots=True)
class ActionSpec:
    name: str
    kind: ActionKind
    idempotency: IdemKind
    long_op: bool
    web_allowed: bool
    params_type: type[msgspec.Struct]
    result_type: type[msgspec.Struct]
    scope_kinds: frozenset[ScopeKind] = _GLOBAL_ONLY
    scope_source: ScopeSource = "FIXED_GLOBAL"


_ScopeRule = tuple[frozenset[ScopeKind], ScopeSource]
_FIXED_GLOBAL: _ScopeRule = (_GLOBAL_ONLY, "FIXED_GLOBAL")
_STRATEGY: _ScopeRule = (frozenset({"STRATEGY"}), "PARAMS")
_PAUSE_DB: _ScopeRule = (_PAUSE_SCOPES, "DB")
_ACCOUNT_DB: _ScopeRule = (frozenset({"ACCOUNT"}), "DB")
_SYMBOL_DB: _ScopeRule = (frozenset({"SYMBOL"}), "DB")
_LONG_OP: tuple[bool, bool] = (True, True)
_CLI_ONLY: tuple[bool, bool] = (False, False)
_LONG_OP_CLI: tuple[bool, bool] = (True, False)


def _rd(name: str, params: type[msgspec.Struct], result: type[msgspec.Struct]) -> tuple[str, ActionSpec]:
    return name, ActionSpec(name, "read", "none", False, True, params, result)


def _wr(  # noqa: PLR0913 - private registry row builder; every row passes scope/flags by keyword
    name: str,
    params: type[msgspec.Struct],
    result: type[msgspec.Struct],
    idem: IdemKind,
    *,
    scope: _ScopeRule,
    flags: tuple[bool, bool] = (False, True),
) -> tuple[str, ActionSpec]:
    long_op, web_allowed = flags
    kinds, source = scope
    return name, ActionSpec(name, "write", idem, long_op, web_allowed, params, result, kinds, source)


ACTIONS: Mapping[str, ActionSpec] = MappingProxyType(
    dict(
        [
            # Read views & ping
            _rd("ping", EmptyParams, PingResult),
            _rd("runtime_info", EmptyParams, RuntimeInfoView),
            _rd("account_gates", AccountOptParams, AccountGatesResult),
            _rd("book_ledger", AccountReqParams, BookLedgerView),
            _rd("open_intents", AccountReqParams, OpenIntentsResult),
            _rd("barriers", EmptyParams, BarriersView),
            _rd("baselines", EmptyParams, BaselinesView),
            _rd("ledger_detail", StrategyOptParams, LedgerDetailView),
            _rd("risk_and_queues", EmptyParams, RiskQueuesView),
            _rd("strategy_sessions", EmptyParams, StrategySessionsView),
            _rd("strategy_catalog", StrategyOptParams, StrategyCatalogView),
            _rd("strategy_generations", StrategyGenerationsParams, StrategyGenerationsPage),
            _rd("config_blob", ConfigBlobParams, ConfigBlobView),
            _rd("platform_config", EmptyParams, PlatformConfigView),
            _rd("target_detail", TargetDetailParams, TargetDetailView),
            _rd("activity", ActivityParams, ActivityPage),
            _rd("audit_tail", AuditTailParams, AuditTailPage),
            _rd("data_subscribers", DataSubscribersParams, DataSubscribersPage),
            _rd("operation", OperationQueryParams, LongOperationView),
            _rd("operations", OperationsParams, LongOperationsView),
            _rd("env_refs", EnvRefsParams, EnvRefsView),
            _rd("strat_validate", StratValidateParams, StratValidateResult),
            _rd("resume_preview", ResumePreviewParams, ResumePreviewView),
            _rd("audit_receipt", AuditReceiptParams, AuditReceiptView),
            # Subscriptions
            ("watch", ActionSpec("watch", "watch", "none", False, True, WatchParams, WatchResult)),
            ("unwatch", ActionSpec("unwatch", "watch", "none", False, True, UnwatchParams, OkResult)),
            # Writes (Web + CLI)
            _wr("strat_deploy", StratDeployParams, StratDeployResult, "register", scope=_STRATEGY),
            _wr("strat_switch", StratSwitchParams, AcceptedOpResult, "cas", scope=_STRATEGY, flags=_LONG_OP),
            _wr("strat_start", StratStartParams, AcceptedOpResult, "cas", scope=_STRATEGY, flags=_LONG_OP),
            _wr("strat_stop", StratStopParams, AcceptedOpResult, "cas", scope=_STRATEGY, flags=_LONG_OP),
            _wr("strat_restart", StratStopParams, AcceptedOpResult, "cas", scope=_STRATEGY, flags=_LONG_OP),
            _wr("withdraw", WithdrawParams, OkResult, "cas", scope=(frozenset({"BOOK"}), "PARAMS")),
            _wr("data_restart", DataRestartParams, OkResult, "cas", scope=_FIXED_GLOBAL),
            # Web route lands together with the qp-web write path; CLI-only until then.
            _wr("data_maint", DataMaintParams, AcceptedOpResult, "cas", scope=_FIXED_GLOBAL, flags=_LONG_OP_CLI),
            _wr("pause", PauseParams, PauseResult, "state", scope=(_PAUSE_SCOPES, "CHOSEN")),
            _wr("freeze", FreezeParams, FreezeAck, "state", scope=(frozenset({"ACCOUNT", "SYMBOL"}), "PARAMS")),
            _wr("resume", ResumeParams, PauseResult, "cas", scope=_PAUSE_DB),
            _wr("shutdown", ShutdownParams, AcceptedOpResult, "state", scope=_FIXED_GLOBAL, flags=_LONG_OP),
            _wr("shutdown_abort", ShutdownAbortParams, OkResult, "cas", scope=_FIXED_GLOBAL),
            # CLI-only writes (no Web route)
            _wr("shutdown_verify", ShutdownVerifyParams, OkResult, "cas", scope=_PAUSE_DB, flags=_CLI_ONLY),
            _wr("barrier_close", BarrierCloseParams, BarrierCloseResult, "cas", scope=_ACCOUNT_DB, flags=_CLI_ONLY),
            _wr("unfreeze", BarrierCloseParams, BarrierCloseResult, "cas", scope=_SYMBOL_DB, flags=_CLI_ONLY),
        ]
    )
)


def _freeze_scope(params: msgspec.Struct) -> str:
    if not isinstance(params, FreezeParams):
        raise TypeError(f"freeze expects FreezeParams, got {type(params).__name__}")
    if params.symbol is None:
        return f"ACCOUNT:{params.account_id}"
    return f"SYMBOL:{params.account_id}:{params.symbol}"


def _strategy_scope(params: msgspec.Struct) -> str:
    if not isinstance(params, StratDeployParams | StratSwitchParams | StratStartParams | StratStopParams):
        raise TypeError(f"strategy action expects strategy params, got {type(params).__name__}")
    return f"STRATEGY:{params.strategy_id}"


def _book_scope(params: msgspec.Struct) -> str:
    if not isinstance(params, WithdrawParams):
        raise TypeError(f"withdraw expects WithdrawParams, got {type(params).__name__}")
    return f"BOOK:{params.strategy_id}:{params.book}"


_PARAMS_SCOPE: Mapping[str, Callable[[msgspec.Struct], str]] = MappingProxyType(
    {
        "freeze": _freeze_scope,
        "strat_deploy": _strategy_scope,
        "strat_switch": _strategy_scope,
        "strat_start": _strategy_scope,
        "strat_stop": _strategy_scope,
        "strat_restart": _strategy_scope,
        "withdraw": _book_scope,
    }
)


def expected_scope_key(action: str, params: msgspec.Struct) -> str | None:
    """The only valid scope_key for FIXED_GLOBAL / PARAMS actions; None for CHOSEN and DB (checked against the row)."""
    spec = ACTIONS.get(action)
    if spec is None:
        raise ValueError(f"unknown action: {action!r}")
    if spec.scope_source == "FIXED_GLOBAL":
        return "GLOBAL"
    if spec.scope_source == "PARAMS":
        return _PARAMS_SCOPE[action](params)
    return None


def check_scope(spec: ActionSpec, scope: Scope, params: msgspec.Struct) -> bool:
    """Envelope-level scope check: allowed kind, and exact match when the scope is derivable from params."""
    if scope.kind not in spec.scope_kinds:
        return False
    expected = expected_scope_key(spec.name, params)
    return expected is None or format_scope_key(scope) == expected
