"""qp-ctl/1 action registry, strict write Params, Results, and InstanceCtx (doc/02 §9)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Annotated, Literal

import msgspec
from msgspec import Meta

from qp_contracts.enums import FreezeReason, PauseKind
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
    Sha256Hex,
    ShortStr,
    StrategyId,
    Symbol,
    TargetId,
)
from qp_contracts.model.base import QpStruct
from qp_contracts.model.ctl_views import (
    AccountGateView,
    ActivityPage,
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
    RiskQueuesView,
    RuntimeInfoView,
    StrategyCatalogView,
    StrategyGenerationsPage,
    StrategySessionsView,
    TargetDetailView,
)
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
    """Observed L2 instance context sent by caller on every write request (doc/02 §9.1)."""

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


class OpenIntentsResult(QpStruct, frozen=True, kw_only=True):
    items: tuple[OpenIntentView, ...]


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
    scope: ShortStr | None = None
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


ActionKind = Literal["read", "watch", "write"]
IdemKind = Literal["none", "state", "cas", "register"]


@dataclass(frozen=True, slots=True)
class ActionSpec:
    name: str
    kind: ActionKind
    idempotency: IdemKind
    long_op: bool
    web_allowed: bool
    params_type: type[msgspec.Struct]
    result_type: type[msgspec.Struct]


def _rd(name: str, params: type[msgspec.Struct], result: type[msgspec.Struct]) -> tuple[str, ActionSpec]:
    return name, ActionSpec(name, "read", "none", False, True, params, result)


def _wr(
    name: str,
    params: type[msgspec.Struct],
    result: type[msgspec.Struct],
    idem: IdemKind,
    flags: tuple[bool, bool] = (False, True),
) -> tuple[str, ActionSpec]:
    long_op, web_allowed = flags
    return name, ActionSpec(name, "write", idem, long_op, web_allowed, params, result)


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
            # Subscriptions
            ("watch", ActionSpec("watch", "watch", "none", False, True, WatchParams, WatchResult)),
            ("unwatch", ActionSpec("unwatch", "watch", "none", False, True, UnwatchParams, OkResult)),
            # Writes (Web + CLI)
            _wr("strat_deploy", StratDeployParams, StratDeployResult, "register"),
            _wr("strat_switch", StratSwitchParams, AcceptedOpResult, "cas", (True, True)),
            _wr("strat_start", StratStartParams, AcceptedOpResult, "cas", (True, True)),
            _wr("strat_stop", StratStopParams, AcceptedOpResult, "cas", (True, True)),
            _wr("strat_restart", StratStopParams, AcceptedOpResult, "cas", (True, True)),
            _wr("withdraw", WithdrawParams, OkResult, "cas"),
            _wr("data_restart", DataRestartParams, OkResult, "cas"),
            _wr("pause", PauseParams, PauseResult, "state"),
            _wr("freeze", FreezeParams, FreezeAck, "state"),
            _wr("resume", ResumeParams, PauseResult, "cas"),
            _wr("shutdown", ShutdownParams, AcceptedOpResult, "state", (True, True)),
            _wr("shutdown_abort", ShutdownAbortParams, OkResult, "cas"),
            # CLI-only writes (no Web route)
            _wr("shutdown_verify", ShutdownVerifyParams, OkResult, "cas", (False, False)),
            _wr("barrier_close", BarrierCloseParams, BarrierCloseResult, "cas", (False, False)),
            _wr("unfreeze", BarrierCloseParams, BarrierCloseResult, "cas", (False, False)),
        ]
    )
)
