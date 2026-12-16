"""Target, ExecProfile, AlgoParams, BookView, BookConfig, and GenerationSpec DTOs (doc/02 §4)."""

from __future__ import annotations

from typing import Annotated, Literal

from msgspec import Meta

from qp_contracts.enums import (
    AbortReason,
    AlgoName,
    BlockedReason,
    InstrumentClass,
    OrderBiz,
    PriceAnchor,
    PriceGuardMode,
    Side,
    TargetState,
    Urgency,
)
from qp_contracts.ids import (
    INT64_MAX,
    AccountId,
    BookId,
    ClientKey,
    Generation,
    Int64,
    NonNegI64,
    PosI64,
    ProfileName,
    Sha256Hex,
    ShortStr,
    StrategyId,
    Symbol,
    TargetId,
)
from qp_contracts.model.base import QpStruct


class DirectLimitParams(QpStruct, frozen=True, tag_field="algo", tag="DirectLimit", kw_only=True):
    price_anchor: PriceAnchor = "OWN_BEST"
    offset_ticks: Int64 = 0
    max_slice_qty: PosI64 | None = None


class TwapFixedParams(QpStruct, frozen=True, tag_field="algo", tag="TwapFixed", kw_only=True):
    duration_ms: PosI64
    num_slices: PosI64
    price_anchor: PriceAnchor = "OWN_BEST"
    offset_ticks: Int64 = 0
    catch_up_cap_bp: PosI64 = 15000
    cancel_unfilled_prev: bool = True


class LimitWithChaseParams(QpStruct, frozen=True, tag_field="algo", tag="LimitWithChase", kw_only=True):
    init_offset_ticks: Int64 = 0
    reprice_interval_ms: Annotated[int, Meta(ge=3000, le=INT64_MAX)]
    trigger_ticks: PosI64
    chase_step_ticks: PosI64
    max_chase_times: PosI64
    max_slippage_bp: NonNegI64


AlgoParams = DirectLimitParams | TwapFixedParams | LimitWithChaseParams


class ExecProfile(QpStruct, frozen=True, kw_only=True):
    name: ProfileName
    params: AlgoParams
    urgency: Urgency = "NORMAL"
    price_guard_mode: PriceGuardMode = "CLAMP"
    max_quote_age_ms: PosI64 = 3000
    profile_id: ShortStr | None = None
    params_canonical: str | None = None


class TargetLeg(QpStruct, frozen=True, kw_only=True):
    symbol: Symbol
    qty: Int64 | None = None
    weight_e8: Int64 | None = None
    notional_e4: Int64 | None = None
    limit_px_e4: PosI64 | None = None


class StrategyTarget(QpStruct, frozen=True, kw_only=True):
    strategy_id: StrategyId
    book: BookId
    generation: Generation
    target_id: TargetId
    mode: Literal["FULL", "DELTA"]
    legs: tuple[TargetLeg, ...]
    allow_flatten: bool = False
    asof_us: Int64
    ttl_ms: Int64
    not_after_us: Int64 | None = None
    exec: ExecProfile | None = None
    tags: dict[ShortStr, ShortStr] | None = None


class TargetAck(QpStruct, frozen=True, kw_only=True):
    target_id: TargetId
    status: Literal["ACCEPTED", "REJECTED"]
    code: str | None = None
    field: str | None = None
    feature: str | None = None
    payload_sha256: Sha256Hex
    abs_deadline_us: Int64 | None = None
    book_ver: NonNegI64


class LegProgress(QpStruct, frozen=True, kw_only=True):
    symbol: Symbol
    desired: Int64
    held: Int64
    in_flight: Int64


class TargetStatus(QpStruct, frozen=True, kw_only=True):
    target_id: TargetId
    state: TargetState
    state_ver: NonNegI64
    blocked: tuple[BlockedReason, ...]
    abort_reason: AbortReason | None = None
    legs: tuple[LegProgress, ...]


class PositionLine(QpStruct, frozen=True, kw_only=True):
    symbol: Symbol
    qty: Int64


class OpenOrderLine(QpStruct, frozen=True, kw_only=True):
    cid: ClientKey
    symbol: Symbol
    side: Side
    qty: PosI64
    filled_qty: NonNegI64
    price_e4: PosI64 | None = None


class ReservedLine(QpStruct, frozen=True, kw_only=True):
    cash_e4: NonNegI64
    sell: tuple[PositionLine, ...]


class BookAccountView(QpStruct, frozen=True, kw_only=True):
    account_id: AccountId
    positions: tuple[PositionLine, ...]
    open_orders: tuple[OpenOrderLine, ...]
    reserved: ReservedLine


class BookTotals(QpStruct, frozen=True, kw_only=True):
    positions: tuple[PositionLine, ...]
    reserved_cash_e4: NonNegI64


class BookView(QpStruct, frozen=True, kw_only=True):
    book_ver: NonNegI64
    per_account: tuple[BookAccountView, ...]
    totals: BookTotals


class RouteEntry(QpStruct, frozen=True, kw_only=True):
    account_id: AccountId
    share_e8: NonNegI64
    allocation_e4: NonNegI64


class UniverseConfig(QpStruct, frozen=True, kw_only=True):
    markets: tuple[Literal["SH", "SZ"], ...] = ("SH", "SZ")
    kinds: tuple[InstrumentClass, ...] = (
        InstrumentClass.MAIN,
        InstrumentClass.STAR,
        InstrumentClass.GEM,
        InstrumentClass.ETF,
        InstrumentClass.CB,
    )
    allow: tuple[Symbol, ...] = ()
    deny: tuple[Symbol, ...] = ()


class ProfileBounds(QpStruct, frozen=True, kw_only=True):
    algo: AlgoName
    min_offset_ticks: Int64 = -10
    max_offset_ticks: Int64 = 10
    max_slice_qty_cap: PosI64 | None = None
    min_duration_ms: PosI64 | None = None
    max_duration_ms: PosI64 | None = None
    max_num_slices: PosI64 | None = None
    max_catch_up_cap_bp: PosI64 | None = None
    min_reprice_interval_ms: PosI64 | None = None
    max_chase_times_cap: PosI64 | None = None
    max_slippage_bp_cap: NonNegI64 | None = None
    max_quote_age_ms_cap: PosI64 = 3000


class BookConfig(QpStruct, frozen=True, kw_only=True):
    book: BookId
    capital_e4: PosI64
    routes: tuple[RouteEntry, ...]
    universe: UniverseConfig
    enabled_biz: tuple[OrderBiz, ...]
    exec_default: ExecProfile
    exec_allowed: dict[ProfileName, ProfileBounds]
    max_gross_e4: PosI64
    max_name_e4: PosI64
    max_daily_buy_e4: PosI64
    max_orders_per_min: PosI64
    max_open_orders: PosI64
    max_cancels_per_min: PosI64
    max_signal_age_ms: PosI64
    max_ttl_ms: PosI64


class GenerationSpec(QpStruct, frozen=True, kw_only=True):
    wheel_sha256: Sha256Hex
    entry_point: ShortStr
    env_id: Sha256Hex
    params_hash: Sha256Hex
    book_cfg_hash: Sha256Hex
