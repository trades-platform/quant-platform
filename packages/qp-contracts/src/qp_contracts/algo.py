"""ExecAlgo plugin protocol and pure state-machine types (doc/02 §1, doc/03 §4.2)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Literal, Protocol

from msgspec import Meta

from qp_contracts.enums import OrderState, PriceType, Side
from qp_contracts.ids import AccountId, ClientKey, Int64, NonNegI64, PosI64, ShortStr, Symbol
from qp_contracts.model.base import QpStruct
from qp_contracts.model.market import Quote
from qp_contracts.model.target import AlgoParams, ExecProfile


class AlgoAction(QpStruct, frozen=True, kw_only=True):
    kind: Literal["EMIT_SLICE", "CANCEL_SLICE", "SCHEDULE_WAKEUP", "FINISH"]
    qty: PosI64 | None = None
    price_type: PriceType | None = None
    price_e4: PosI64 | None = None
    protect_price_e4: PosI64 | None = None
    slice_cid: ClientKey | None = None
    cancel_priority: Annotated[int, Meta(ge=0, le=3)] = 3
    wakeup_at_us: Int64 | None = None
    reason: ShortStr | None = None


class SliceEvent(QpStruct, frozen=True, kw_only=True):
    slice_cid: ClientKey
    state: OrderState
    filled_qty: NonNegI64
    open_qty: NonNegI64
    reservation_released: bool
    ts_us: Int64


class AlgoContext(QpStruct, frozen=True, kw_only=True):
    parent_id: ShortStr
    account_id: AccountId
    symbol: Symbol
    side: Side
    params: AlgoParams
    profile: ExecProfile
    parent_qty: PosI64
    filled_qty: NonNegI64
    in_flight_qty: NonNegI64
    unsettled_fill_qty: NonNegI64
    unknown_qty: NonNegI64
    open_slots_left: NonNegI64
    lot: PosI64
    tick_e4: PosI64
    limit_px_e4: PosI64 | None
    up_limit_e4: PosI64
    down_limit_e4: PosI64
    start_us: Int64
    abs_deadline_us: Int64
    now_us: Int64


class ExecAlgo(Protocol):
    name: str

    def on_start(self, ctx: AlgoContext) -> Sequence[AlgoAction]: ...

    def on_quote(self, ctx: AlgoContext, quote: Quote) -> Sequence[AlgoAction]: ...

    def on_timer(self, ctx: AlgoContext, now_us: int) -> Sequence[AlgoAction]: ...

    def on_slice_update(self, ctx: AlgoContext, ev: SliceEvent) -> Sequence[AlgoAction]: ...

    def on_superseded(self, ctx: AlgoContext, new_target_qty: int) -> Sequence[AlgoAction]: ...


def remaining_qty(ctx: AlgoContext) -> int:
    """Uncommitted parent shares (strictly in shares, never min'd with order-slot counts)."""
    committed = ctx.filled_qty + ctx.in_flight_qty + ctx.unsettled_fill_qty + ctx.unknown_qty
    return max(0, ctx.parent_qty - committed)
