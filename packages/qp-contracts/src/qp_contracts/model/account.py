"""Account asset, position, debt, paging, and lookup DTOs (doc/02 §6)."""

from __future__ import annotations

from typing import Literal

from qp_contracts.enums import AccountType
from qp_contracts.ids import AccountId, Int64, NonNegI64, PosI64, ShortStr, Symbol, TradingDay
from qp_contracts.model.base import QpStruct
from qp_contracts.model.common import Observed
from qp_contracts.model.facts import BrokerFact, OrderFact, TradeFact


class AssetView(QpStruct, frozen=True, kw_only=True):
    account_type: AccountType
    total_asset_e4: Int64 | None = None
    cash_e4: Int64 | None = None
    frozen_cash_e4: Int64 | None = None
    market_value_e4: Int64 | None = None
    net_asset_e4: Int64 | None = None
    collateral_buy_available_e4: Int64 | None = None
    available_margin_e4: Int64 | None = None
    fin_quota_available_e4: Int64 | None = None
    slo_quota_available_e4: Int64 | None = None
    surplus_slo_sell_balance_e4: Int64 | None = None
    fin_debt_e4: Int64 | None = None
    slo_debt_e4: Int64 | None = None
    maintenance_ratio_bp: Int64 | None = None


class PositionView(QpStruct, frozen=True, kw_only=True):
    symbol: Symbol
    total_qty: Int64
    available_qty: NonNegI64
    frozen_qty: NonNegI64 | None = None
    yesterday_qty: Int64 | None = None
    today_qty: Int64 | None = None
    on_road_qty: NonNegI64 | None = None
    cost_price_e4: Int64 | None = None
    last_price_e4: Int64 | None = None
    market_value_e4: Int64 | None = None


class DebtView(QpStruct, frozen=True, kw_only=True):
    kind: Literal["FIN", "SLO"]
    compact_id: ShortStr | None = None
    symbol: Symbol | None = None
    open_date: TradingDay | None = None
    due_date: TradingDay | None = None
    orig_qty: NonNegI64 | None = None
    remaining_qty: NonNegI64 | None = None
    orig_amount_e4: NonNegI64 | None = None
    remaining_amount_e4: NonNegI64 | None = None
    interest_e4: NonNegI64 | None = None
    rate_bp: NonNegI64 | None = None


class AccountView(QpStruct, frozen=True, kw_only=True):
    account_id: AccountId
    asset: Observed[AssetView]
    positions: Observed[tuple[PositionView, ...]]
    debts: Observed[tuple[DebtView, ...]]


class PageReq(QpStruct, frozen=True, kw_only=True):
    offset: NonNegI64 = 0
    limit: PosI64 = 500


class OrderPage(QpStruct, frozen=True, kw_only=True):
    items: tuple[OrderFact, ...]
    next_offset: NonNegI64 | None
    truncated: bool
    obs_us: Int64 | None = None


class TradePage(QpStruct, frozen=True, kw_only=True):
    items: tuple[TradeFact, ...]
    next_offset: NonNegI64 | None
    truncated: bool
    obs_us: Int64 | None = None


class StreamPage(QpStruct, frozen=True, kw_only=True):
    facts: tuple[BrokerFact, ...]
    next_seq: NonNegI64 | None
    truncated: bool


class LookupScope(QpStruct, frozen=True, kw_only=True):
    trading_days: tuple[TradingDay, ...]
    owner: ShortStr
    pages: NonNegI64
    truncated: bool
    obs_us: Int64 | None = None


class OrderLookup(QpStruct, frozen=True, kw_only=True):
    status: Literal["FOUND", "NOT_FOUND_IN_SCOPE"]
    order: OrderFact | None = None
    scope: LookupScope
