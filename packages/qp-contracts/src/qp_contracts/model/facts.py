"""OrderKey, TradeKey, and BrokerFact tagged-union DTOs (doc/02 §6.1–§6.2)."""

from __future__ import annotations

from typing import Literal

from qp_contracts.enums import CancelState, OrderBiz, OrderState, PriceType, Readiness, Side, StateSource
from qp_contracts.ids import (
    AccountId,
    ClientKey,
    Int64,
    NonNegI64,
    PosI64,
    SessionGen,
    ShortStr,
    Symbol,
    TradingDay,
)
from qp_contracts.model.base import QpStruct
from qp_contracts.model.common import ExecDomain, StreamCoord


class OwnOrderKey(QpStruct, frozen=True, tag_field="k", tag="own", kw_only=True):
    domain: ExecDomain
    account_id: AccountId
    cid: ClientKey


class ExtOrderKey(QpStruct, frozen=True, tag_field="k", tag="ext", kw_only=True):
    domain: ExecDomain
    account_id: AccountId
    scope: ShortStr
    order_uid: ShortStr


OrderKey = OwnOrderKey | ExtOrderKey


class TradeKey(QpStruct, frozen=True, kw_only=True):
    domain: ExecDomain
    account_id: AccountId
    trading_day: TradingDay
    exchange: Literal["SH", "SZ"]
    broker_trade_id: ShortStr
    broker_order_id: ShortStr


class OrderFact(QpStruct, frozen=True, tag_field="fact", tag="order", kw_only=True):
    coord: StreamCoord
    order_key: OrderKey
    cid: ClientKey | None = None
    owner: ShortStr
    version: NonNegI64
    state: OrderState
    state_source: StateSource
    filled_qty: NonNegI64
    filled_amount_e4: NonNegI64
    cancel_state: CancelState
    reject_code: ShortStr | None = None
    symbol: Symbol | None = None
    biz: OrderBiz | None = None
    side: Side | None = None
    qty: NonNegI64 | None = None
    price_type: PriceType | None = None
    price_e4: NonNegI64 | None = None
    avg_price_e4: NonNegI64 | None = None
    broker_order_id: ShortStr | None = None
    updated_us: Int64 | None = None


class TradeFact(QpStruct, frozen=True, tag_field="fact", tag="trade", kw_only=True):
    coord: StreamCoord
    trade_key: TradeKey
    order_key: OrderKey
    cid: ClientKey | None = None
    owner: ShortStr
    symbol: Symbol
    biz: OrderBiz | None = None
    side: Side | None = None
    price_e4: PosI64
    qty: PosI64
    amount_e4: PosI64
    commission_obs_e4: NonNegI64 | None = None
    trade_uid: ShortStr | None = None
    trade_us: Int64


class CancelResultFact(QpStruct, frozen=True, tag_field="fact", tag="cancel_result", kw_only=True):
    coord: StreamCoord
    cancel_uid: NonNegI64
    cancel_key: ClientKey | None = None
    cid: ClientKey | None = None
    owner: ShortStr
    accepted: bool
    cancel_state: CancelState
    reason_code: ShortStr | None = None


class ReplayDoneFact(QpStruct, frozen=True, tag_field="fact", tag="replay_done", kw_only=True):
    coord: StreamCoord
    account_id: AccountId
    start_cursor_seq: NonNegI64
    cursor_seq: NonNegI64


class ResyncFact(QpStruct, frozen=True, tag_field="fact", tag="resync", kw_only=True):
    coord: StreamCoord
    next_seq: NonNegI64
    reason: Literal["SERVER_RESYNC", "VISIBILITY_CHANGED"]


class SessionFact(QpStruct, frozen=True, tag_field="fact", tag="session", kw_only=True):
    domain: ExecDomain
    session_gen: SessionGen
    state: Literal["CONNECTING", "AUTHENTICATED", "LIVE", "CLOSED"]


class ReadinessFact(QpStruct, frozen=True, tag_field="fact", tag="readiness", kw_only=True):
    domain: ExecDomain
    account_id: AccountId
    readiness: Readiness
    state_ver: NonNegI64


BrokerFact = OrderFact | TradeFact | CancelResultFact | ReplayDoneFact | ResyncFact | SessionFact | ReadinessFact
