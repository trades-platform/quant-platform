"""qp-link/1 message definitions, direction registry, and HI/LO classification (doc/02 §8)."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

from qp_contracts.enums import ControlOp, ExecState, HostState
from qp_contracts.ids import (
    BookId,
    Generation,
    Int64,
    NonNegI64,
    PosI64,
    RunId,
    Sha256Hex,
    ShortStr,
    StrategyId,
)
from qp_contracts.link.errors import LinkCode
from qp_contracts.model.base import QpStruct
from qp_contracts.model.target import BookView, StrategyTarget, TargetAck, TargetStatus
from qp_contracts.model.trigger import TriggerCounters, TriggerPlanSummary

LinkDirection = Literal["H2S", "S2H"]


class FeedEndpoint(QpStruct, frozen=True, kw_only=True):
    addr: ShortStr
    instance: ShortStr


class Init(QpStruct, frozen=True, kw_only=True):
    strategy_id: StrategyId
    book: BookId
    generation: Generation
    run_id: RunId
    entry_point: ShortStr
    params_canonical: str
    params_hash: Sha256Hex
    spec_hash: Sha256Hex
    feed: FeedEndpoint


class Hello(QpStruct, frozen=True, kw_only=True):
    strategy_id: StrategyId
    book: BookId
    run_id: RunId
    generation: Generation
    spec_hash: Sha256Hex
    host_ver: ShortStr
    codecs: tuple[Literal["msgpack"], ...] = ("msgpack",)
    api_version: PosI64 | None = None
    plan_hash: Sha256Hex | None = None
    plan_summary: TriggerPlanSummary | None = None


class Withdraw(QpStruct, frozen=True, kw_only=True):
    book: BookId
    reason: ShortStr


class HostHeartbeat(QpStruct, frozen=True, kw_only=True):
    state: HostState
    loop_lag_ms: NonNegI64
    data_lag_ms: NonNegI64
    triggers: TriggerCounters | None = None


class WelcomeBook(QpStruct, frozen=True, kw_only=True):
    book: BookId
    last_target_id: NonNegI64
    book_ver: NonNegI64


class LinkLimits(QpStruct, frozen=True, kw_only=True):
    max_legs: PosI64 = 2000
    max_targets_per_min: PosI64 = 60
    max_frame_bytes: PosI64 = 4 * 1024 * 1024


class Welcome(QpStruct, frozen=True, kw_only=True):
    session_id: ShortStr
    conn_gen: ShortStr
    active_generation: Generation
    book: WelcomeBook
    hb_interval_ms: PosI64
    hb_timeout_ms: PosI64
    limits: LinkLimits
    exec_state: ExecState


class Reject(QpStruct, frozen=True, kw_only=True):
    code: LinkCode
    field: ShortStr | None = None
    feature: ShortStr | None = None
    ref_id: PosI64 | None = None


class ServerHeartbeat(QpStruct, frozen=True, kw_only=True):
    server_us: Int64
    exec_state: ExecState
    active_generation: Generation


class Control(QpStruct, frozen=True, kw_only=True):
    op: ControlOp
    reason: ShortStr


class FeedChanged(QpStruct, frozen=True, kw_only=True):
    addr: ShortStr
    instance: ShortStr


class Bye(QpStruct, frozen=True, kw_only=True):
    code: LinkCode
    reason: str | None = None


MESSAGES: Mapping[tuple[LinkDirection, str], type[QpStruct]] = MappingProxyType(
    {
        # H2S (strategy host -> qp-exec server)
        ("H2S", "hello"): Hello,
        ("H2S", "target"): StrategyTarget,
        ("H2S", "withdraw"): Withdraw,
        ("H2S", "hb"): HostHeartbeat,
        ("H2S", "bye"): Bye,
        # S2H (qp-exec server -> strategy host)
        ("S2H", "init"): Init,
        ("S2H", "welcome"): Welcome,
        ("S2H", "reject"): Reject,
        ("S2H", "target_ack"): TargetAck,
        ("S2H", "target_status"): TargetStatus,
        ("S2H", "book_view"): BookView,
        ("S2H", "hb"): ServerHeartbeat,
        ("S2H", "control"): Control,
        ("S2H", "feed_changed"): FeedChanged,
        ("S2H", "bye"): Bye,
    }
)

REQUEST_TYPES: frozenset[str] = frozenset({"target", "withdraw"})
LO_TYPES: frozenset[str] = frozenset({"hb", "target_status", "book_view"})

TYPE_TO_TAG: Mapping[tuple[LinkDirection, type[QpStruct]], str] = MappingProxyType(
    {(direction, cls): tag for (direction, tag), cls in MESSAGES.items()}
)


def lo_key(t: str, payload: QpStruct) -> str | tuple[str, int] | None:
    if t == "hb":
        return "hb"
    if t == "book_view":
        return "book_view"
    if t == "target_status" and isinstance(payload, TargetStatus):
        return ("ts", payload.target_id)
    return None
