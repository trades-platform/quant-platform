"""OrderIntent, OrderRequest, CancelRequest, and BrokerPort outcome DTOs (doc/02 §6.2)."""

from __future__ import annotations

from qp_contracts.enums import BizGroup, CancelState, DispatchState, OrderBiz, PriceType
from qp_contracts.ids import (
    AccountId,
    BookId,
    ClientKey,
    Generation,
    Int64,
    NonNegI64,
    PosI64,
    RepaySymbol,
    ShortStr,
    StrategyId,
    TargetId,
)
from qp_contracts.model.base import QpStruct
from qp_contracts.model.facts import OrderFact


class OrderIntent(QpStruct, frozen=True, kw_only=True):
    cid: ClientKey
    account_id: AccountId
    strategy_id: StrategyId
    book: BookId
    generation: Generation
    target_id: TargetId
    group: BizGroup
    biz: OrderBiz
    symbol: RepaySymbol | None = None
    price_type: PriceType = PriceType.LIMIT
    price_e4: PosI64 | None = None
    protect_price_e4: PosI64 | None = None
    qty: PosI64 | None = None
    amount_e4: PosI64 | None = None
    profile_id: ShortStr
    algo_name: ShortStr
    conn_gen: ShortStr
    reservation_id: PosI64
    abs_deadline_us: Int64
    dispatch_state: DispatchState = DispatchState.PREPARED


class OrderRequest(QpStruct, frozen=True, kw_only=True):
    cid: ClientKey
    account_id: AccountId
    biz: OrderBiz
    symbol: RepaySymbol | None = None
    qty: PosI64 | None = None
    amount_e4: PosI64 | None = None
    price_type: PriceType = PriceType.LIMIT
    price_e4: PosI64 | None = None
    protect_price_e4: PosI64 | None = None
    tags: dict[ShortStr, ShortStr] | None = None


class CancelRequest(QpStruct, frozen=True, kw_only=True):
    cancel_key: ClientKey
    account_id: AccountId
    cid: ClientKey
    gateway_order_uid: str | None = None


class Placed(QpStruct, frozen=True, tag_field="kind", tag="Placed", kw_only=True):
    order: OrderFact
    duplicate: bool = False


class NotSent(QpStruct, frozen=True, tag_field="kind", tag="NotSent", kw_only=True):
    source: ShortStr
    phase: ShortStr
    code: ShortStr
    retryable: bool


class Unknown(QpStruct, frozen=True, tag_field="kind", tag="Unknown", kw_only=True):
    source: ShortStr
    phase: ShortStr
    code: ShortStr


class CancelAck(QpStruct, frozen=True, tag_field="kind", tag="CancelAck", kw_only=True):
    cancel_key: ClientKey
    cancel_uid: NonNegI64
    cancel_state: CancelState
    order: OrderFact


PlaceOutcome = Placed | NotSent | Unknown
CancelOutcome = CancelAck | NotSent | Unknown
