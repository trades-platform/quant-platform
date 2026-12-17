"""Pure domain rule tables: classification, lots, price matrix, BizGroup, fees, targets (doc/02 §2.2, §3)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta, timezone
from types import MappingProxyType
from typing import Literal, TypeGuard

from qp_contracts.enums import (
    M1_ADJUST_MODES,
    AccountType,
    AdjustMode,
    BarPeriod,
    BizGroup,
    DataErrorCode,
    InstrumentClass,
    OrderBiz,
    PriceType,
    RiskClass,
    Side,
)
from qp_contracts.ids import NonNegI64, ShortStr, is_valid
from qp_contracts.model.base import QpStruct
from qp_contracts.model.caps import DataCaps
from qp_contracts.model.market import Bar, InstrumentMeta
from qp_contracts.model.order import OrderRequest
from qp_contracts.model.target import StrategyTarget
from qp_contracts.model.trigger import (
    HHMMSS_PATTERN,
    TRIGGER_ID_PATTERN,
    BarCloseEvent,
    PeriodSlice,
    ScheduleSpec,
    ScheduleSummary,
    TriggerPeriod,
    TriggerPlan,
    TriggerPlanLimits,
    TriggerPlanSummary,
    WindowSpec,
    WindowSummary,
)
from qp_contracts.money import (
    CENT_E4,
    E8,
    MAX_VALID_LIMIT_PRICE_E4,
    ceil_to_cent_e4,
    is_tick_aligned,
    round_half_up_cent_e4,
    trunc_div,
)

RULE_VER: str = "rules/1"

RuleErrorCode = Literal[
    "INVALID_SYMBOL",
    "INVALID_QTY",
    "INVALID_PRICE",
    "INVALID_AMOUNT",
    "INVALID_TAGS",
    "REF_UNAVAILABLE",
    "SUSPENDED",
    "UNSUPPORTED",
    "E_INVALID_TARGET",
    "E_UNSUPPORTED",
    "E_INVALID_TRIGGER_PLAN",
    "E_TRIGGER_CAPABILITY",
    "E_API_VERSION",
    "E_BAD_EVENT",
]


class RuleError(QpStruct, frozen=True, kw_only=True):
    code: RuleErrorCode
    field: str | None = None
    detail: str | None = None


class LotRule(QpStruct, frozen=True, kw_only=True):
    lot: int
    min_buy_qty: int


_LOT_RULES: Mapping[InstrumentClass, LotRule] = MappingProxyType(
    {
        InstrumentClass.MAIN: LotRule(lot=100, min_buy_qty=100),
        InstrumentClass.GEM: LotRule(lot=100, min_buy_qty=100),
        InstrumentClass.ETF: LotRule(lot=100, min_buy_qty=100),
        InstrumentClass.STAR: LotRule(lot=1, min_buy_qty=200),
        InstrumentClass.CB: LotRule(lot=10, min_buy_qty=10),
    }
)

_SH_PREFIX_RULES: tuple[tuple[tuple[str, ...], InstrumentClass], ...] = (
    (("688", "689"), InstrumentClass.STAR),
    (("51", "56", "58"), InstrumentClass.ETF),
    (("110", "111", "113", "118"), InstrumentClass.CB),
)

_SZ_PREFIX_RULES: tuple[tuple[tuple[str, ...], InstrumentClass], ...] = (
    (("300", "301"), InstrumentClass.GEM),
    (("159",), InstrumentClass.ETF),
    (("123", "127", "128"), InstrumentClass.CB),
)


def classify_symbol(
    symbol: str,
    overrides: Mapping[str, InstrumentClass] | None = None,
) -> InstrumentClass:
    """Classify canonical Symbol into InstrumentClass (matches qmt-gateway domain/symbols.py)."""
    if not is_valid("symbol", symbol):
        raise ValueError(f"invalid canonical symbol: {symbol!r}")
    if overrides and symbol in overrides:
        return overrides[symbol]
    code, exch = symbol.split(".")
    rules = _SH_PREFIX_RULES if exch == "SH" else _SZ_PREFIX_RULES
    for prefixes, inst_class in rules:
        if code.startswith(prefixes):
            return inst_class
    return InstrumentClass.MAIN


def lot_rule(inst_class: InstrumentClass) -> LotRule:
    return _LOT_RULES[inst_class]


def check_buy_qty(inst_class: InstrumentClass, qty: int) -> RuleError | None:
    if isinstance(qty, bool) or qty <= 0:
        return RuleError(code="INVALID_QTY", field="qty", detail="buy qty must be positive")
    rule = _LOT_RULES[inst_class]
    if qty < rule.min_buy_qty:
        return RuleError(
            code="INVALID_QTY",
            field="qty",
            detail=f"{inst_class.value} buy qty must be >= {rule.min_buy_qty}",
        )
    if qty % rule.lot != 0:
        return RuleError(
            code="INVALID_QTY",
            field="qty",
            detail=f"{inst_class.value} buy qty must be a multiple of {rule.lot}",
        )
    return None


def round_buy_qty(inst_class: InstrumentClass, qty: int) -> int:
    """Round non-negative qty toward 0 to buy lot (STAR < 200 -> 0)."""
    if qty < 0:
        raise ValueError(f"qty must be non-negative, got {qty}")
    rule = _LOT_RULES[inst_class]
    if qty < rule.min_buy_qty:
        return 0
    return (qty // rule.lot) * rule.lot


def check_sell_qty(inst_class: InstrumentClass, qty: int, held_qty: int) -> RuleError | None:
    """Validate sell qty: odd lot permitted ONLY when liquidating entire held_qty."""
    if qty <= 0 or held_qty < 0 or qty > held_qty:
        return RuleError(code="INVALID_QTY", field="qty", detail="sell qty must satisfy 0 < qty <= held_qty")
    if qty == held_qty:
        return None
    rule = _LOT_RULES[inst_class]
    if qty < rule.min_buy_qty or (qty % rule.lot) != 0:
        return RuleError(
            code="INVALID_QTY",
            field="qty",
            detail="partial sell must satisfy lot and minimum unit rules",
        )
    return None


def limits_valid(down_e4: int | None, up_e4: int | None) -> bool:
    return down_e4 is not None and up_e4 is not None and 0 < down_e4 < up_e4 < MAX_VALID_LIMIT_PRICE_E4


def check_limit_price(
    px_e4: int,
    tick_e4: int | None,
    down_e4: int | None,
    up_e4: int | None,
) -> RuleError | None:
    if tick_e4 is None or tick_e4 <= 0:
        return RuleError(code="REF_UNAVAILABLE", field="tick_e4", detail="missing or invalid tick_e4")
    if not limits_valid(down_e4, up_e4) or down_e4 is None or up_e4 is None:
        return RuleError(code="REF_UNAVAILABLE", field="limits", detail="missing or invalid price limits")
    if px_e4 <= 0 or not is_tick_aligned(px_e4, tick_e4):
        return RuleError(code="INVALID_PRICE", field="price_e4", detail="price must be positive and tick-aligned")
    if px_e4 < down_e4 or px_e4 > up_e4:
        return RuleError(code="INVALID_PRICE", field="price_e4", detail="price outside valid limit cage")
    return None


class PriceCheck(QpStruct, frozen=True, kw_only=True):
    price_type: PriceType
    exchange: Literal["SH", "SZ"]
    inst_class: InstrumentClass
    price_e4: int | None = None
    protect_price_e4: int | None = None
    tick_e4: int | None = None
    allow_latest_price: bool = False
    sh_best_enabled: bool = False
    market_requires_protect_price: tuple[InstrumentClass, ...] = (InstrumentClass.STAR,)


_SH_ONLY_PT = frozenset({PriceType.SH_BEST5_IOC, PriceType.SH_BEST5_TO_LIMIT})
_SZ_ONLY_PT = frozenset({PriceType.SZ_IOC, PriceType.SZ_BEST5_IOC, PriceType.SZ_FOK})
_PROTECT_PT = frozenset(
    {
        PriceType.SH_BEST5_IOC,
        PriceType.SH_BEST5_TO_LIMIT,
        PriceType.COUNTER_BEST,
        PriceType.OWN_BEST,
    }
)


def _check_market_exchange_rules(chk: PriceCheck) -> RuleError | None:
    pt = chk.price_type
    if pt is PriceType.LATEST and not chk.allow_latest_price:
        return RuleError(code="INVALID_PRICE", field="price_type", detail="LATEST disabled")
    if pt in _SH_ONLY_PT and chk.exchange != "SH":
        return RuleError(code="INVALID_PRICE", field="price_type", detail="SH-only price_type")
    if pt in _SZ_ONLY_PT and chk.exchange != "SZ":
        return RuleError(code="INVALID_PRICE", field="price_type", detail="SZ-only price_type")
    if pt in (PriceType.COUNTER_BEST, PriceType.OWN_BEST) and chk.exchange == "SH" and not chk.sh_best_enabled:
        return RuleError(code="INVALID_PRICE", field="price_type", detail="SH best price_type disabled")
    return None


def _check_market_protect(chk: PriceCheck, tick_e4: int) -> RuleError | None:
    if chk.protect_price_e4 is not None:
        if chk.price_type not in _PROTECT_PT:
            return RuleError(code="INVALID_PRICE", field="protect_price_e4", detail="protect_price_e4 unsupported")
        if chk.protect_price_e4 <= 0 or not is_tick_aligned(chk.protect_price_e4, tick_e4):
            return RuleError(code="INVALID_PRICE", field="protect_price_e4", detail="invalid protect_price_e4")
    elif chk.inst_class in chk.market_requires_protect_price:
        return RuleError(code="INVALID_PRICE", field="protect_price_e4", detail="protect_price_e4 required")
    return None


def validate_price_fields(chk: PriceCheck) -> tuple[int | None, int | None] | RuleError:
    """Validate PriceType x Exchange x InstrumentClass matrix (parity with Gateway mapping.py)."""
    if chk.tick_e4 is None or chk.tick_e4 <= 0:
        return RuleError(code="REF_UNAVAILABLE", field="tick_e4", detail="missing or invalid tick_e4")
    if chk.inst_class is InstrumentClass.CB and chk.price_type is not PriceType.LIMIT:
        return RuleError(code="INVALID_PRICE", field="price_type", detail="CB supports LIMIT only")
    if chk.price_type is PriceType.LIMIT:
        if chk.price_e4 is None or chk.price_e4 <= 0 or not is_tick_aligned(chk.price_e4, chk.tick_e4):
            return RuleError(code="INVALID_PRICE", field="price_e4", detail="LIMIT requires aligned price_e4 > 0")
        if chk.protect_price_e4 is not None:
            return RuleError(code="INVALID_PRICE", field="protect_price_e4", detail="LIMIT forbids protect_price_e4")
        return chk.price_e4, None

    err = _check_market_exchange_rules(chk) or _check_market_protect(chk, chk.tick_e4)
    return err if err is not None else (None, chk.protect_price_e4)


class BizGroupSpec(QpStruct, frozen=True, kw_only=True):
    group: BizGroup
    stock: OrderBiz | None
    credit: OrderBiz
    side: Side
    risk_class: RiskClass
    m1_enabled: bool


BIZ_GROUPS: Mapping[BizGroup, BizGroupSpec] = MappingProxyType(
    {
        BizGroup.OPEN_LONG_CASH: BizGroupSpec(
            group=BizGroup.OPEN_LONG_CASH,
            stock=OrderBiz.BUY,
            credit=OrderBiz.COLLATERAL_BUY,
            side=Side.BUY,
            risk_class=RiskClass.OPEN_LONG,
            m1_enabled=True,
        ),
        BizGroup.CLOSE_LONG: BizGroupSpec(
            group=BizGroup.CLOSE_LONG,
            stock=OrderBiz.SELL,
            credit=OrderBiz.COLLATERAL_SELL,
            side=Side.SELL,
            risk_class=RiskClass.REDUCE,
            m1_enabled=True,
        ),
        BizGroup.OPEN_LONG_MARGIN: BizGroupSpec(
            group=BizGroup.OPEN_LONG_MARGIN,
            stock=None,
            credit=OrderBiz.MARGIN_BUY,
            side=Side.BUY,
            risk_class=RiskClass.OPEN_LONG,
            m1_enabled=False,
        ),
        BizGroup.CLOSE_LONG_REPAY: BizGroupSpec(
            group=BizGroup.CLOSE_LONG_REPAY,
            stock=None,
            credit=OrderBiz.SELL_TO_REPAY,
            side=Side.SELL,
            risk_class=RiskClass.REDUCE,
            m1_enabled=False,
        ),
        BizGroup.OPEN_SHORT: BizGroupSpec(
            group=BizGroup.OPEN_SHORT,
            stock=None,
            credit=OrderBiz.SHORT_SELL,
            side=Side.SELL,
            risk_class=RiskClass.OPEN_SHORT,
            m1_enabled=False,
        ),
        BizGroup.CLOSE_SHORT: BizGroupSpec(
            group=BizGroup.CLOSE_SHORT,
            stock=None,
            credit=OrderBiz.BUY_TO_RETURN,
            side=Side.BUY,
            risk_class=RiskClass.REDUCE,
            m1_enabled=False,
        ),
        BizGroup.RETURN_STOCK: BizGroupSpec(
            group=BizGroup.RETURN_STOCK,
            stock=None,
            credit=OrderBiz.RETURN_STOCK,
            side=Side.NONE,
            risk_class=RiskClass.NON_TRADE,
            m1_enabled=False,
        ),
        BizGroup.REPAY_CASH: BizGroupSpec(
            group=BizGroup.REPAY_CASH,
            stock=None,
            credit=OrderBiz.DIRECT_REPAY,
            side=Side.NONE,
            risk_class=RiskClass.NON_TRADE,
            m1_enabled=False,
        ),
    }
)

M1_ENABLED_GROUPS: frozenset[BizGroup] = frozenset({BizGroup.OPEN_LONG_CASH, BizGroup.CLOSE_LONG})

_BIZ_META: Mapping[OrderBiz, tuple[Side, RiskClass]] = MappingProxyType(
    {
        OrderBiz.BUY: (Side.BUY, RiskClass.OPEN_LONG),
        OrderBiz.SELL: (Side.SELL, RiskClass.REDUCE),
        OrderBiz.COLLATERAL_BUY: (Side.BUY, RiskClass.OPEN_LONG),
        OrderBiz.COLLATERAL_SELL: (Side.SELL, RiskClass.REDUCE),
        OrderBiz.MARGIN_BUY: (Side.BUY, RiskClass.OPEN_LONG),
        OrderBiz.SHORT_SELL: (Side.SELL, RiskClass.OPEN_SHORT),
        OrderBiz.SELL_TO_REPAY: (Side.SELL, RiskClass.REDUCE),
        OrderBiz.BUY_TO_RETURN: (Side.BUY, RiskClass.REDUCE),
        OrderBiz.RETURN_STOCK: (Side.NONE, RiskClass.NON_TRADE),
        OrderBiz.DIRECT_REPAY: (Side.NONE, RiskClass.NON_TRADE),
    }
)


def resolve_biz(account_type: AccountType, group: BizGroup) -> OrderBiz | RuleError:
    spec = BIZ_GROUPS[group]
    if account_type is AccountType.STOCK:
        if spec.stock is None:
            return RuleError(code="UNSUPPORTED", field="group", detail=f"{group.value} unsupported on STOCK")
        return spec.stock
    return spec.credit


def biz_side(biz: OrderBiz) -> Side:
    return _BIZ_META[biz][0]


def biz_risk_class(biz: OrderBiz) -> RiskClass:
    return _BIZ_META[biz][1]


def weight_to_shares(weight_e8: int, capital_e4: int, ref_px_e4: int) -> int:
    """Convert weight_e8 to signed whole shares truncated toward zero (lot rounding happens later)."""
    if ref_px_e4 <= 0:
        raise ValueError(f"ref_px_e4 must be positive, got {ref_px_e4}")
    return trunc_div(weight_e8 * capital_e4, E8 * ref_px_e4)


def notional_to_shares(notional_e4: int, ref_px_e4: int) -> int:
    """Convert notional_e4 to signed whole shares truncated toward zero."""
    if ref_px_e4 <= 0:
        raise ValueError(f"ref_px_e4 must be positive, got {ref_px_e4}")
    return trunc_div(notional_e4, ref_px_e4)


def check_order_tags(tags: Mapping[str, str] | None) -> RuleError | None:
    if tags is None:
        return None
    if len(tags) > 8:
        return RuleError(code="INVALID_TAGS", field="tags", detail="at most 8 tag entries allowed")
    total_bytes = sum(len(k.encode("utf-8")) + len(v.encode("utf-8")) + 6 for k, v in tags.items())
    if total_bytes > 1024:
        return RuleError(code="INVALID_TAGS", field="tags", detail="tags byte budget exceeds 1024")
    return None


def _check_direct_repay(req: OrderRequest, repay_unit_e4: int | None) -> RuleError | None:
    if repay_unit_e4 not in (100, 10_000):
        return RuleError(code="UNSUPPORTED", field="biz", detail="DIRECT_REPAY unit unsupported")
    if req.qty is not None or req.price_e4 is not None or req.protect_price_e4 is not None:
        return RuleError(code="INVALID_AMOUNT", field="qty", detail="DIRECT_REPAY forbids qty/price")
    if req.price_type is not PriceType.LIMIT:
        return RuleError(code="INVALID_PRICE", field="price_type", detail="DIRECT_REPAY requires LIMIT")
    if req.amount_e4 is None or req.amount_e4 <= 0 or (req.amount_e4 % repay_unit_e4) != 0:
        return RuleError(code="INVALID_AMOUNT", field="amount_e4", detail="invalid DIRECT_REPAY amount_e4")
    if req.symbol is not None and not is_valid("repay_symbol", req.symbol):
        return RuleError(code="INVALID_SYMBOL", field="symbol", detail="invalid RepaySymbol")
    return None


def _check_return_stock(req: OrderRequest) -> RuleError | None:
    if req.symbol is None or not is_valid("symbol", req.symbol):
        return RuleError(code="INVALID_SYMBOL", field="symbol", detail="RETURN_STOCK requires Symbol")
    if req.qty is None or req.qty <= 0 or req.amount_e4 is not None:
        return RuleError(code="INVALID_QTY", field="qty", detail="RETURN_STOCK requires qty > 0")
    if req.price_e4 is not None or req.protect_price_e4 is not None:
        return RuleError(code="INVALID_PRICE", field="price_e4", detail="RETURN_STOCK forbids price fields")
    return None


def _check_trade_order(req: OrderRequest) -> RuleError | None:
    if req.symbol is None or not is_valid("symbol", req.symbol):
        return RuleError(code="INVALID_SYMBOL", field="symbol", detail="trade order requires valid Symbol")
    if req.qty is None or req.qty <= 0 or req.amount_e4 is not None:
        return RuleError(code="INVALID_QTY", field="qty", detail="trade order requires qty > 0 and amount_e4=None")
    if req.price_type is PriceType.LIMIT and (
        req.price_e4 is None or req.price_e4 <= 0 or req.protect_price_e4 is not None
    ):
        return RuleError(code="INVALID_PRICE", field="price_e4", detail="LIMIT requires price_e4 > 0 and no protect")
    return None


def check_order_request(req: OrderRequest, *, repay_amount_unit_e4: int | None) -> RuleError | None:
    tag_err = check_order_tags(req.tags)
    if tag_err is not None:
        return tag_err
    if req.biz is OrderBiz.DIRECT_REPAY:
        return _check_direct_repay(req, repay_amount_unit_e4)
    if req.biz is OrderBiz.RETURN_STOCK:
        return _check_return_stock(req)
    return _check_trade_order(req)


def _check_target_legs(target: StrategyTarget, *, milestone: Literal["M1", "M2"]) -> RuleError | None:
    seen: set[str] = set()
    need_limit = target.exec is not None and getattr(target.exec.params, "price_anchor", None) == "LIMIT"
    for idx, leg in enumerate(target.legs):
        if leg.symbol in seen:
            return RuleError(code="E_INVALID_TARGET", field=f"legs[{idx}].symbol", detail="duplicate symbol")
        seen.add(leg.symbol)
        vals = [v for v in (leg.qty, leg.weight_e8, leg.notional_e4) if v is not None]
        if len(vals) != 1:
            return RuleError(
                code="E_INVALID_TARGET", field=f"legs[{idx}]", detail="exactly one exposure field required"
            )
        if milestone == "M1" and vals[0] < 0:
            return RuleError(code="E_UNSUPPORTED", field="SHORT", detail="short exposure disabled in M1")
        if need_limit and leg.limit_px_e4 is None:
            return RuleError(
                code="E_INVALID_TARGET", field=f"legs[{idx}].limit_px_e4", detail="LIMIT anchor needs price"
            )
    return None


def _check_target_exec_and_tags(target: StrategyTarget) -> RuleError | None:
    if target.exec is not None:
        if target.exec.profile_id is not None:
            return RuleError(
                code="E_INVALID_TARGET", field="exec.profile_id", detail="strategy must not set profile_id"
            )
        if target.exec.params_canonical is not None:
            return RuleError(
                code="E_INVALID_TARGET", field="exec.params_canonical", detail="strategy must not set params_canonical"
            )
    if check_order_tags(target.tags) is not None:
        return RuleError(code="E_INVALID_TARGET", field="tags", detail="invalid tags")
    return None


def check_target_structure(
    target: StrategyTarget,
    *,
    max_legs: int = 2000,
    milestone: Literal["M1", "M2"] = "M1",
) -> RuleError | None:
    """Structural pre-check shared by strategy host and qp-exec intake (config-independent)."""
    if milestone == "M1" and target.mode == "DELTA":
        return RuleError(code="E_UNSUPPORTED", field="DELTA", detail="DELTA targets disabled in M1")
    if len(target.legs) > max_legs:
        return RuleError(code="E_INVALID_TARGET", field="legs", detail=f"legs exceed max_legs={max_legs}")
    if not target.legs and not target.allow_flatten:
        return RuleError(code="E_INVALID_TARGET", field="allow_flatten", detail="empty legs require allow_flatten=True")
    return _check_target_legs(target, milestone=milestone) or _check_target_exec_and_tags(target)


def reference_block(meta: InstrumentMeta) -> Literal["REF_UNAVAILABLE", "SUSPENDED"] | None:
    """Check reference fact completeness (doc/02 §3.3); never falls back to default ticks."""
    if (
        meta.tick_e4 is None
        or meta.tick_e4 <= 0
        or meta.suspended is None
        or meta.lot is None
        or meta.lot <= 0
        or not limits_valid(meta.down_limit_e4, meta.up_limit_e4)
    ):
        return "REF_UNAVAILABLE"
    if meta.suspended:
        return "SUSPENDED"
    return None


def t1_applies(meta: InstrumentMeta) -> bool:
    return not meta.t0


class FeeComponent(QpStruct, frozen=True, kw_only=True):
    name: Literal["COMMISSION", "STAMP_DUTY", "TRANSFER_FEE", "REG_FEE", "OTHER"]
    side: Literal["BUY", "SELL", "BOTH"]
    rate_e8: NonNegI64
    min_e4: NonNegI64 = 0


class FeeSchedule(QpStruct, frozen=True, kw_only=True):
    schedule_id: ShortStr
    components: tuple[FeeComponent, ...]


def fee_upper_bound_e4(
    schedule: FeeSchedule,
    side: Literal["BUY", "SELL"],
    px_e4: int,
    qty: int,
    n_orders: int,
) -> int:
    """Guaranteed upper bound on total fees across ANY split of qty into n_orders slices (doc/02 §2.2).

    Exact for n_orders == 1: max(min_e4, ceil_to_cent(rate * X)).
    For n_orders >= 1: (n - 1) * min_e4 + max(min_e4, ceil_to_cent(rate * X) + (n - 1) * CENT_E4).
    """
    if px_e4 <= 0 or qty < 0 or n_orders < 1:
        raise ValueError(f"invalid inputs: px_e4={px_e4}, qty={qty}, n_orders={n_orders}")
    notional = px_e4 * qty
    total = 0
    for comp in schedule.components:
        if comp.side not in ("BOTH", side):
            continue
        ceil_total = ceil_to_cent_e4(notional * comp.rate_e8, E8)
        total += (n_orders - 1) * comp.min_e4 + max(comp.min_e4, ceil_total + (n_orders - 1) * CENT_E4)
    return total


def fee_est_e4(
    schedule: FeeSchedule,
    side: Literal["BUY", "SELL"],
    px_e4: int,
    qty: int,
) -> int:
    """Single-order ROUND_HALF_UP fee estimate for display only (NEVER for reservation)."""
    if px_e4 <= 0 or qty < 0:
        raise ValueError(f"invalid inputs: px_e4={px_e4}, qty={qty}")
    notional = px_e4 * qty
    total = 0
    for comp in schedule.components:
        if comp.side not in ("BOTH", side):
            continue
        total += max(comp.min_e4, round_half_up_cent_e4(notional * comp.rate_e8, E8))
    return total


# -----------------------------------------------------------------------------
# CN_A session template, UTC+8 conversion, bar windows, and trigger plan rules
# -----------------------------------------------------------------------------

CN_A_UTC_OFFSET_SEC: int = 8 * 3600
CN_A_SESSION_TEMPLATE_VER: str = "cn_a_v1"
CN_A_SESSIONS_HMS: tuple[tuple[str, str], ...] = (
    ("09:30:00", "11:30:00"),
    ("13:00:00", "15:00:00"),
)
BAR_PERIODS: tuple[BarPeriod, ...] = ("1m", "5m", "15m", "30m", "60m", "120m", "1d")
# Ordering key only: "1d" = 240 does NOT mean one continuous 240-minute window (it is the union of both sessions).
TRIGGER_PERIOD_MINUTES: Mapping[TriggerPeriod, int] = MappingProxyType(
    {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "60m": 60, "120m": 120, "1d": 240}
)
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
_ONE_US = timedelta(microseconds=1)
_TRIGGER_ID_RE = re.compile(TRIGGER_ID_PATTERN, re.ASCII)
_HHMMSS_RE = re.compile(HHMMSS_PATTERN, re.ASCII)


def at_us(day: str, hms: str, *, utc_offset_sec: int = CN_A_UTC_OFFSET_SEC) -> int:
    """Convert `(YYYYMMDD, HH:MM:SS)` in fixed exchange offset (default UTC+8) to exact UTC int64 us.

    Pure calendar arithmetic: strictly invariant to OS/process timezone environment variables and DST.
    """
    if not is_valid("trading_day", day):
        raise ValueError(f"invalid trading_day: {day!r}")
    if _HHMMSS_RE.fullmatch(hms) is None:
        raise ValueError(f"invalid HH:MM:SS time: {hms!r}")
    tz = timezone(timedelta(seconds=utc_offset_sec))
    dt = datetime(
        int(day[0:4]),
        int(day[4:6]),
        int(day[6:8]),
        int(hms[0:2]),
        int(hms[3:5]),
        int(hms[6:8]),
        tzinfo=tz,
    )
    return (dt - _EPOCH_UTC) // _ONE_US


def cn_a_sessions(day: str) -> tuple[tuple[int, int], ...]:
    """Return CN_A regular continuous-trading session intervals in UTC microseconds."""
    return tuple((at_us(day, start), at_us(day, end)) for start, end in CN_A_SESSIONS_HMS)


def is_bar_period(period: str) -> TypeGuard[BarPeriod]:
    """True for the seven bar periods (window triggers, live aggregation, adjusted history)."""
    return period in TRIGGER_PERIOD_MINUTES


def trading_day_of_us(ts_us: int) -> str:
    """Exchange-local (fixed UTC+8) calendar date `YYYYMMDD` of a UTC microsecond timestamp.

    It is a date, not a trading-day check: callers consult the calendar for whether it trades.
    """
    local = _EPOCH_UTC + timedelta(microseconds=ts_us + CN_A_UTC_OFFSET_SEC * 1_000_000)
    return local.strftime("%Y%m%d")


def bar_windows(
    day: str,
    period: str,
    *,
    sessions: tuple[tuple[int, int], ...] | None = None,
) -> tuple[tuple[int, int], ...]:
    """Compute session-anchored bar windows `(start_us, end_us)` for one of the seven bar periods.

    Intraday periods are anchored to each session start (never Unix-time modulo, never spanning lunch or
    midnight). `"1d"` is the single window `(first session start, last session end)` whose members are the
    union of the closed sessions; the lunch break does not belong to it.
    """
    if not is_bar_period(period):
        raise ValueError(f"unsupported trigger period: {period!r}")
    active_sessions = cn_a_sessions(day) if sessions is None else sessions
    if period == "1d":
        if not active_sessions:
            raise ValueError("no sessions for daily window")
        return ((active_sessions[0][0], active_sessions[-1][1]),)
    step_us = TRIGGER_PERIOD_MINUTES[period] * 60 * 1_000_000
    out: list[tuple[int, int]] = []
    for sess_start, sess_end in active_sessions:
        span = sess_end - sess_start
        if span <= 0 or span % step_us != 0:
            raise ValueError(f"session [{sess_start}, {sess_end}] is not divisible by period {period!r}")
        for cur in range(sess_start, sess_end, step_us):
            out.append((cur, cur + step_us))
    return tuple(out)


def _session_of(ts_us: int, sessions: tuple[tuple[int, int], ...]) -> tuple[int, int] | None:
    for start, end in sessions:
        if start <= ts_us <= end:
            return (start, end)
    return None


def _window_in_session(
    period: BarPeriod,
    ts_us: int,
    session: tuple[int, int],
    sessions: tuple[tuple[int, int], ...],
) -> tuple[int, int]:
    if period == "1d":
        return (sessions[0][0], sessions[-1][1])
    a, b = session
    step = TRIGGER_PERIOD_MINUTES[period] * 60 * 1_000_000
    n = (b - a) // step
    k = min((ts_us - a) // step, n - 1)
    return (a + k * step, a + (k + 1) * step)


def window_for_event_us(
    day: str,
    period: str,
    exch_ts_us: int,
    *,
    sessions: tuple[tuple[int, int], ...] | None = None,
) -> tuple[int, int] | None:
    """Map an exchange event timestamp (UTC us) to its bar window: `[start, end)` regular, `[start, end]` tail.

    Events outside every closed session `[a, b]` belong to no window (lunch-break events are not daily-bar members).
    """
    if not is_bar_period(period):
        raise ValueError(f"unsupported trigger period: {period!r}")
    active_sessions = cn_a_sessions(day) if sessions is None else sessions
    bar_windows(day, period, sessions=active_sessions)  # validates session divisibility
    session = _session_of(exch_ts_us, active_sessions)
    if session is None:
        return None
    return _window_in_session(period, exch_ts_us, session, active_sessions)


PeriodWindow = tuple[BarPeriod, tuple[int, int]]


def windows_for_event_us(
    day: str,
    exch_ts_us: int,
    *,
    sessions: tuple[tuple[int, int], ...] | None = None,
) -> tuple[PeriodWindow, ...]:
    """Every `(period, window)` an event belongs to, short to long: first the closed session, then integer index."""
    active_sessions = cn_a_sessions(day) if sessions is None else sessions
    session = _session_of(exch_ts_us, active_sessions)
    if session is None:
        return ()
    return tuple((p, _window_in_session(p, exch_ts_us, session, active_sessions)) for p in BAR_PERIODS)


def windows_enclosing(
    day: str,
    ts_us: int,
    *,
    sessions: tuple[tuple[int, int], ...] | None = None,
) -> tuple[PeriodWindow, ...]:
    """Windows numerically enclosing `ts_us` (`start < ts < end`), short to long (rule A: in-window source change).

    A lunch-break instant encloses only the daily window.
    """
    active_sessions = cn_a_sessions(day) if sessions is None else sessions
    return tuple(
        (p, (start, end))
        for p in BAR_PERIODS
        for start, end in bar_windows(day, p, sessions=active_sessions)
        if start < ts_us < end
    )


def windows_touched(
    day: str,
    lo_us: int,
    hi_us: int | None,
    *,
    sessions: tuple[tuple[int, int], ...] | None = None,
) -> tuple[PeriodWindow, ...]:
    """Windows owning some in-session instant of the closed interval `[lo, hi]` (rule B), short to long.

    `hi_us=None` is +inf (no first quote yet). Regular windows: `lo < end and hi >= start`; session-tail
    windows: `lo <= end and hi >= start`; daily: some session `[a, b]` with `lo <= b and hi >= a`.
    """
    if hi_us is not None and hi_us < lo_us:
        raise ValueError(f"empty interval [{lo_us}, {hi_us}]")
    active_sessions = cn_a_sessions(day) if sessions is None else sessions
    session_ends = {end for _, end in active_sessions}

    def reaches(start: int) -> bool:
        return hi_us is None or hi_us >= start

    out: list[PeriodWindow] = []
    for p in BAR_PERIODS:
        if p == "1d":
            if any(lo_us <= b and reaches(a) for a, b in active_sessions):
                out.append((p, (active_sessions[0][0], active_sessions[-1][1])))
            continue
        for start, end in bar_windows(day, p, sessions=active_sessions):
            hit = lo_us <= end if end in session_ends else lo_us < end
            if hit and reaches(start):
                out.append((p, (start, end)))
    return tuple(out)


def periods_due_at(
    day: str,
    end_us: int,
    *,
    sessions: tuple[tuple[int, int], ...] | None = None,
) -> tuple[BarPeriod, ...]:
    """P(T): periods with a window ending exactly at `end_us`, short to long (they seal together)."""
    active_sessions = cn_a_sessions(day) if sessions is None else sessions
    return tuple(p for p in BAR_PERIODS if any(e == end_us for _, e in bar_windows(day, p, sessions=active_sessions)))


def rollup_bar(children: Sequence[Bar], *, period: str, start_us: int, end_us: int) -> Bar:
    """Same-day history rollup of one parent window from its child bars (never used by the live layer).

    The children must be one symbol, one source, one shorter bar period, all final and complete, and exactly tile
    the parent window's in-session part in order (the daily parent needs both sessions, not the lunch break).
    Raises ValueError otherwise; the caller records the parent window as a gap.
    """
    if not is_bar_period(period):
        raise ValueError(f"unsupported rollup period: {period!r}")
    if not children:
        raise ValueError("rollup needs at least one child bar")
    first = children[0]
    child_period = first.period
    if not is_bar_period(child_period) or TRIGGER_PERIOD_MINUTES[child_period] >= TRIGGER_PERIOD_MINUTES[period]:
        raise ValueError(f"child period {child_period!r} must be a shorter bar period than {period!r}")
    day = trading_day_of_us(start_us)
    if (start_us, end_us) not in bar_windows(day, period):
        raise ValueError(f"({start_us}, {end_us}) is not a {period} window of {day}")
    expected = tuple(w for w in bar_windows(day, child_period) if start_us <= w[0] and w[1] <= end_us)
    got = tuple((c.bar_start_us, c.bar_end_us) for c in children)
    if got != expected:
        raise ValueError(f"children do not tile the {period} window exactly")
    for c in children:
        if c.symbol != first.symbol or c.period != child_period or c.source != first.source:
            raise ValueError("children must share symbol, period and source")
        if not c.final or not c.complete:
            raise ValueError("every child bar must be final and complete")
    return Bar(
        symbol=first.symbol,
        period=period,
        bar_start_us=start_us,
        bar_end_us=end_us,
        open_e4=first.open_e4,
        high_e4=max(c.high_e4 for c in children),
        low_e4=min(c.low_e4 for c in children),
        close_e4=children[-1].close_e4,
        volume=sum(c.volume for c in children),
        amount_e4=sum(c.amount_e4 for c in children),
        source=first.source,
        src_gen=max(c.src_gen for c in children),
        derivation="AGGREGATED",
        final=True,
        complete=True,
        source_changed=any(c.source_changed for c in children),
    )


# -----------------------------------------------------------------------------
# Price adjustment gating (prices are always adjusted by the upstream source, never locally)
# -----------------------------------------------------------------------------

# One-to-one upstream spellings of AdjustMode. TickFlow REST parameters are unverified; this is the SDK enum.
QMT_DIVIDEND_TYPE: Mapping[AdjustMode, str] = MappingProxyType(
    {"NONE": "none", "FRONT": "front", "BACK": "back", "FRONT_RATIO": "front_ratio", "BACK_RATIO": "back_ratio"}
)
TICKFLOW_SDK_ADJUST_TYPE: Mapping[AdjustMode, str] = MappingProxyType(
    {
        "NONE": "none",
        "FRONT": "forward_additive",
        "BACK": "backward_additive",
        "FRONT_RATIO": "forward",
        "BACK_RATIO": "backward",
    }
)

# Whether a later attempt may succeed without changing the instance or the source declaration.
DATA_ERROR_RETRYABLE: Mapping[DataErrorCode, bool] = MappingProxyType(
    {
        "E_ADJUST_UNSUPPORTED": False,
        "E_ADJUST_RANGE": False,
        "E_BAD_DATA": False,
        "E_SNAPSHOT_EXPIRED": True,
        "E_HISTORY_UNAVAILABLE": True,
        "E_HISTORY_CONFLICT": False,
        "E_HISTORY_UNPROVABLE": False,
        "E_UNSUPPORTED": False,
        "E_CAPACITY": False,
        "E_CALENDAR": True,
    }
)


def effective_adjust_modes(caps: DataCaps) -> frozenset[AdjustMode]:
    """Modes a read may be served in: the source declaration capped by the M1 hard ceiling."""
    return caps.supported_adjust_modes & M1_ADJUST_MODES


def requires_anchor_day(mode: AdjustMode) -> bool:
    """FRONT / FRONT_RATIO batches carry the read anchor day D; every other mode carries None."""
    return mode in ("FRONT", "FRONT_RATIO")


def check_adjust_mode(caps: DataCaps, period: str, mode: str) -> DataErrorCode | None:
    """First read-path check: `E_ADJUST_UNSUPPORTED` unless `mode` is served for `period` by this source.

    Ticks and periods outside the seven bar periods are NONE-only.
    """
    if mode == "NONE":
        return None
    if mode not in effective_adjust_modes(caps) or not is_bar_period(period):
        return "E_ADJUST_UNSUPPORTED"
    return None


def history_period_source(caps: DataCaps, period: str) -> Literal["NATIVE", "ROLLUP"] | None:
    """Where finalised history for `period` comes from: native, an explicitly licensed same-day rollup, or None
    (`E_UNSUPPORTED`)."""
    if not is_bar_period(period):
        return None
    if period in caps.native_bar_periods:
        return "NATIVE"
    if any(t == period and c in caps.native_bar_periods for t, c in caps.rollup_pairs):
        return "ROLLUP"
    return None


def rollup_child(caps: DataCaps, period: str) -> BarPeriod | None:
    """The licensed native child period for a rollup target, if any."""
    for target, child in caps.rollup_pairs:
        if target == period and child in caps.native_bar_periods:
            return child
    return None


def _validate_schedules(
    schedules: Sequence[ScheduleSpec],
    limits: TriggerPlanLimits,
    seen_ids: set[str],
    errors: list[RuleError],
) -> tuple[ScheduleSpec, ...]:
    if len(schedules) > limits.max_schedules:
        errors.append(
            RuleError(code="E_INVALID_TRIGGER_PLAN", field="schedules", detail=f"exceeds max={limits.max_schedules}")
        )
    seen_at: set[str] = set()
    valid: list[ScheduleSpec] = []
    for idx, sc in enumerate(schedules):
        prefix = f"schedules[{idx}]"
        ok = True
        if _TRIGGER_ID_RE.fullmatch(sc.id) is None or sc.id in seen_ids:
            errors.append(RuleError(code="E_INVALID_TRIGGER_PLAN", field=f"{prefix}.id", detail="invalid or duplicate"))
            ok = False
        else:
            seen_ids.add(sc.id)
        if _HHMMSS_RE.fullmatch(sc.at) is None or sc.at in seen_at:
            errors.append(RuleError(code="E_INVALID_TRIGGER_PLAN", field=f"{prefix}.at", detail="invalid or duplicate"))
            ok = False
        else:
            seen_at.add(sc.at)
        if sc.max_delay_ms < limits.min_delay_ms or sc.max_delay_ms > limits.max_delay_ms:
            errors.append(
                RuleError(
                    code="E_INVALID_TRIGGER_PLAN",
                    field=f"{prefix}.max_delay_ms",
                    detail=f"must be in [{limits.min_delay_ms}, {limits.max_delay_ms}]",
                )
            )
            ok = False
        if ok:
            valid.append(sc)
    valid.sort(key=lambda item: (item.at, item.id))
    return tuple(valid)


def _validate_one_window(
    idx: int,
    win: WindowSpec,
    seen_ids: set[str],
    errors: list[RuleError],
) -> WindowSpec | None:
    prefix = f"windows[{idx}]"
    ok = True
    if _TRIGGER_ID_RE.fullmatch(win.id) is None or win.id in seen_ids:
        errors.append(RuleError(code="E_INVALID_TRIGGER_PLAN", field=f"{prefix}.id", detail="invalid or duplicate"))
        ok = False
    else:
        seen_ids.add(win.id)

    if (
        not win.symbols
        or len(set(win.symbols)) != len(win.symbols)
        or not all(is_valid("symbol", s) for s in win.symbols)
    ):
        errors.append(
            RuleError(code="E_INVALID_TRIGGER_PLAN", field=f"{prefix}.symbols", detail="non-empty unique Symbols req")
        )
        ok = False

    bad_periods = (
        not win.periods
        or len(set(win.periods)) != len(win.periods)
        or any(p not in TRIGGER_PERIOD_MINUTES for p in win.periods)
    )
    if bad_periods:
        errors.append(
            RuleError(
                code="E_INVALID_TRIGGER_PLAN", field=f"{prefix}.periods", detail="non-empty unique bar periods req"
            )
        )
        ok = False

    if not ok:
        return None
    norm_syms = tuple(sorted(win.symbols))
    norm_periods = tuple(sorted(win.periods, key=lambda p: TRIGGER_PERIOD_MINUTES[p]))
    return WindowSpec(id=win.id, symbols=norm_syms, periods=norm_periods)


def _validate_windows(
    windows: Sequence[WindowSpec],
    limits: TriggerPlanLimits,
    seen_ids: set[str],
    errors: list[RuleError],
) -> tuple[WindowSpec, ...]:
    if len(windows) > limits.max_windows:
        errors.append(
            RuleError(code="E_INVALID_TRIGGER_PLAN", field="windows", detail=f"exceeds max={limits.max_windows}")
        )
    seen_focus: set[tuple[tuple[str, ...], tuple[str, ...]]] = set()
    valid: list[WindowSpec] = []
    total_syms = 0
    for idx, win in enumerate(windows):
        norm = _validate_one_window(idx, win, seen_ids, errors)
        if norm is None:
            continue
        focus = (norm.symbols, norm.periods)
        if focus in seen_focus:
            errors.append(
                RuleError(
                    code="E_INVALID_TRIGGER_PLAN",
                    field=f"windows[{idx}]",
                    detail="duplicate (symbols, periods) focus set",
                )
            )
            continue
        seen_focus.add(focus)
        cells = len(norm.symbols) * len(norm.periods)
        if cells > limits.max_window_cells:
            errors.append(
                RuleError(
                    code="E_INVALID_TRIGGER_PLAN",
                    field=f"windows[{idx}]",
                    detail=f"{cells} symbol-period cells exceed max_window_cells={limits.max_window_cells}",
                )
            )
            continue
        total_syms += len(norm.symbols)
        valid.append(norm)
    if total_syms > limits.max_total_symbols:
        errors.append(
            RuleError(
                code="E_INVALID_TRIGGER_PLAN",
                field="windows",
                detail=f"total symbols {total_syms} exceeds max={limits.max_total_symbols}",
            )
        )
    valid.sort(key=lambda item: item.id)
    return tuple(valid)


def normalize_trigger_plan(
    plan: TriggerPlan,
    limits: TriggerPlanLimits | None = None,
) -> tuple[TriggerPlan, list[RuleError]]:
    """Validate and canonically normalize a TriggerPlan (numeric period sort, canonical symbol sort)."""
    eff = limits or TriggerPlanLimits()
    seen_ids: set[str] = set()
    errors: list[RuleError] = []
    norm_schedules = _validate_schedules(plan.schedules, eff, seen_ids, errors)
    norm_windows = _validate_windows(plan.windows, eff, seen_ids, errors)
    return TriggerPlan(schedules=norm_schedules, windows=norm_windows), errors


def trigger_plan_warnings(plan: TriggerPlan) -> list[str]:
    """Non-blocking warnings for schedule times outside CN_A continuous trading sessions."""
    warnings: list[str] = []
    for sc in plan.schedules:
        in_session = any(start <= sc.at <= end for start, end in CN_A_SESSIONS_HMS)
        if not in_session:
            warnings.append(f"schedule '{sc.id}' at {sc.at} is outside CN_A continuous trading sessions")
    return warnings


def trigger_plan_summary(plan: TriggerPlan) -> TriggerPlanSummary:
    """Build compact read-only summary for Hello and strategy_sessions."""
    return TriggerPlanSummary(
        schedules=tuple(ScheduleSummary(id=s.id, at=s.at) for s in plan.schedules),
        windows=tuple(WindowSummary(id=w.id, periods=w.periods, symbol_count=len(w.symbols)) for w in plan.windows),
    )


def _check_slice_invariants(
    idx: int,
    sl: PeriodSlice,
    expected_set: set[str],
    errors: list[RuleError],
) -> None:
    prefix = f"slices[{idx}]"
    bar_syms = [b.symbol for b in sl.bars]
    miss_syms = [m.symbol for m in sl.missing]
    if bar_syms != sorted(bar_syms) or miss_syms != sorted(miss_syms):
        errors.append(RuleError(code="E_BAD_EVENT", field=prefix, detail="bars and missing must be sorted by symbol"))
    if set(bar_syms) & set(miss_syms):
        errors.append(RuleError(code="E_BAD_EVENT", field=prefix, detail="bars and missing overlap"))
    if (set(bar_syms) | set(miss_syms)) != expected_set:
        errors.append(RuleError(code="E_BAD_EVENT", field=prefix, detail="bars U missing must equal frozen symbols"))
    if any(not b.final for b in sl.bars):
        errors.append(RuleError(code="E_BAD_EVENT", field=prefix, detail="every bar in PeriodSlice must be final"))
    expected_complete = (not sl.missing) and all(b.complete for b in sl.bars)
    if sl.complete != expected_complete:
        errors.append(RuleError(code="E_BAD_EVENT", field=f"{prefix}.complete", detail="complete flag inconsistent"))


def check_bar_close_invariants(ev: BarCloseEvent, expected_symbols: Sequence[str]) -> list[RuleError]:
    """Verify BarCloseEvent structural invariants (strictly late release, disjoint full symbol partition)."""
    errors: list[RuleError] = []
    if ev.released_us <= ev.end_us:
        errors.append(RuleError(code="E_BAD_EVENT", field="released_us", detail="must be strictly > end_us"))
    if not ev.slices:
        errors.append(RuleError(code="E_BAD_EVENT", field="slices", detail="must be non-empty"))
        return errors
    mins = [TRIGGER_PERIOD_MINUTES[s.period] for s in ev.slices]
    if mins != sorted(mins) or len(set(mins)) != len(mins):
        errors.append(RuleError(code="E_BAD_EVENT", field="slices", detail="periods must be unique and short-to-long"))
    expected_set = set(expected_symbols)
    for idx, sl in enumerate(ev.slices):
        _check_slice_invariants(idx, sl, expected_set, errors)
    if ev.complete != all(s.complete for s in ev.slices):
        errors.append(RuleError(code="E_BAD_EVENT", field="complete", detail="must equal all(s.complete)"))
    return errors
