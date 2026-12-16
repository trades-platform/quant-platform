"""Pure domain rule tables: classification, lots, price matrix, BizGroup, fees, targets (doc/02 §2.2, §3)."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

from qp_contracts.enums import (
    AccountType,
    BizGroup,
    InstrumentClass,
    OrderBiz,
    PriceType,
    RiskClass,
    Side,
)
from qp_contracts.ids import NonNegI64, ShortStr, is_valid
from qp_contracts.model.base import QpStruct
from qp_contracts.model.market import InstrumentMeta
from qp_contracts.model.order import OrderRequest
from qp_contracts.model.target import StrategyTarget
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
            return RuleError(code="E_INVALID_TARGET", field="exec.profile_id", detail="L3 must not set profile_id")
        if target.exec.params_canonical is not None:
            return RuleError(
                code="E_INVALID_TARGET", field="exec.params_canonical", detail="L3 must not set params_canonical"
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
    """Structural pre-check shared by L3 host and L2 intake (config-independent)."""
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
