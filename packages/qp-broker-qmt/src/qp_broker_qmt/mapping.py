"""Pure mapping functions between qmt-gateway-sdk DTOs/errors and qp_contracts DTOs (zero float)."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Literal

from qmt_gateway import constants as gw_const
from qmt_gateway.domain import enums as gw_enums
from qmt_gateway.domain import models as gw_models
from qmt_gateway.domain import nb_wire as w
from qmt_gateway.domain.money import INT64_MAX, INT64_MIN, float_to_e4, float_to_e8
from qmt_gateway.errors import GatewayError
from qmt_gateway.sdk.types import NbEvent

from qp_contracts import enums as qp_enums
from qp_contracts import rules as qp_rules
from qp_contracts.ids import is_valid
from qp_contracts.model.account import AccountView, AssetView, DebtView, PositionView
from qp_contracts.model.common import ExecDomain, Observed, StreamCoord
from qp_contracts.model.facts import (
    BrokerFact,
    CancelResultFact,
    ExtOrderKey,
    OrderFact,
    OrderKey,
    OwnOrderKey,
    ReadinessFact,
    TradeFact,
    TradeKey,
)
from qp_contracts.model.market import Bar, DividendFactor, DownloadJob, InstrumentMeta, Quote
from qp_contracts.model.order import CancelAck, CancelRequest, NotSent, OrderRequest, Placed, Unknown

_CN_TZ = timezone(timedelta(hours=8))

_DIVIDEND_MAP: dict[qp_enums.AdjustMode, w.DividendType] = {
    "NONE": "none",
    "FRONT": "front",
    "BACK": "back",
    "FRONT_RATIO": "front_ratio",
    "BACK_RATIO": "back_ratio",
}

_EXPLICIT_NOT_SENT_CODES: frozenset[str] = frozenset(
    {
        gw_const.E_QMT_REJECTED,
        gw_const.E_UNKNOWN_ACCOUNT,
        gw_const.E_ACCOUNT_NOT_READY,
        gw_const.E_SAFE_MODE,
        gw_const.E_ORDER_NOT_FOUND,
        gw_const.E_ORDER_TERMINAL,
        gw_const.E_QMT_CANCEL_FAILED,
        gw_const.E_QMT_API_UNAVAILABLE,
        gw_const.E_QMT_PERMISSION,
        gw_const.E_IDEMPOTENCY_CONFLICT,
        gw_const.E_BUSY,
    }
)

_RETRYABLE_NOT_SENT_CODES: frozenset[str] = frozenset(
    {
        gw_const.E_RISK_RATE,
        gw_const.E_RISK_CANCEL_RATE,
        gw_const.E_BUSY,
    }
)


class MappingError(ValueError):
    """Structured mapping/decoding error with canonical DataErrorCode or protocol code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code: str = code


# ---------------------------------------------------------------------------
# Enum conversions
# ---------------------------------------------------------------------------


def to_qp_account_type(value: gw_enums.AccountType | str) -> qp_enums.AccountType:
    return qp_enums.AccountType(str(value))


def to_qp_side(value: gw_enums.Side | str) -> qp_enums.Side:
    return qp_enums.Side(str(value))


def to_qp_order_biz(value: gw_enums.OrderBiz | str) -> qp_enums.OrderBiz:
    return qp_enums.OrderBiz(str(value))


def to_gw_order_biz(value: qp_enums.OrderBiz) -> gw_enums.OrderBiz:
    return gw_enums.OrderBiz(value.value)


def to_qp_risk_class(value: gw_enums.RiskClass | str) -> qp_enums.RiskClass:
    return qp_enums.RiskClass(str(value))


def to_qp_price_type(value: gw_enums.PriceType | str) -> qp_enums.PriceType:
    return qp_enums.PriceType(str(value))


def to_gw_price_type(value: qp_enums.PriceType) -> gw_enums.PriceType:
    return gw_enums.PriceType(value.value)


def to_qp_instrument_class(value: gw_enums.InstrumentClass | str) -> qp_enums.InstrumentClass:
    return qp_enums.InstrumentClass(str(value))


def to_qp_order_state(value: gw_enums.OrderState | str) -> qp_enums.OrderState:
    return qp_enums.OrderState(str(value))


def to_qp_state_source(value: gw_enums.StateSource | str) -> qp_enums.StateSource:
    return qp_enums.StateSource(str(value))


def to_qp_cancel_state(value: gw_enums.CancelState | str) -> qp_enums.CancelState:
    return qp_enums.CancelState(str(value))


def to_qp_readiness(value: gw_enums.AccountReadiness | str) -> qp_enums.Readiness:
    return qp_enums.Readiness(str(value))


def to_gw_dividend_type(mode: qp_enums.AdjustMode) -> w.DividendType:
    mapped = _DIVIDEND_MAP.get(mode)
    if mapped is None:
        raise MappingError("E_ADJUST_UNSUPPORTED", f"unsupported adjust_mode: {mode!r}")
    return mapped


def to_qp_resync_reason(reason: str) -> Literal["SERVER_RESYNC", "VISIBILITY_CHANGED"]:
    if reason == "server_resync":
        return "SERVER_RESYNC"
    if reason == "visibility_changed":
        return "VISIBILITY_CHANGED"
    raise MappingError("E_BAD_DATA", f"unknown resync reason: {reason!r}")


def to_qp_exchange(exchange: str, *, symbol: str | None = None) -> Literal["SH", "SZ"]:
    norm = exchange.strip().upper()
    if norm in ("SH", "SSE"):
        return "SH"
    if norm in ("SZ", "SZSE"):
        return "SZ"
    if symbol and is_valid("symbol", symbol):
        suffix = symbol.split(".", 1)[1]
        if suffix == "SH":
            return "SH"
        if suffix == "SZ":
            return "SZ"
    raise MappingError("E_BAD_DATA", f"unsupported exchange: {exchange!r} (symbol={symbol!r})")


# ---------------------------------------------------------------------------
# Numeric conversion helpers (zero float enters qp_contracts DTOs)
# ---------------------------------------------------------------------------


def _opt_short_str(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    if is_valid("short_str", stripped):
        return stripped
    cleaned = "".join(ch for ch in stripped if 0x20 <= ord(ch) <= 0x7E).strip()[:64].strip()
    return cleaned or None


def _req_short_str(value: str | None, fallback: str) -> str:
    return _opt_short_str(value) or fallback


def safe_float_to_e4(value: float | int | None) -> int | None:
    """Convert float64/int observation to int64 _e4 using Gateway's float_to_e4 (never returns float)."""
    res = float_to_e4(value)
    return int(res) if res is not None else None


def safe_float_to_e8(value: float | int | None) -> int | None:
    """Convert float64/int factor to int64 _e8 using Gateway's float_to_e8 (never returns float)."""
    res = float_to_e8(value)
    return int(res) if res is not None else None


def require_float_to_e4(value: float | int | None, *, field_name: str = "value") -> int:
    """Convert float64/int to _e4 or raise MappingError('E_BAD_DATA')."""
    res = safe_float_to_e4(value)
    if res is None:
        raise MappingError("E_BAD_DATA", f"invalid/non-finite numeric cell for {field_name}: {value!r}")
    return res


def require_positive_e4(
    value: float | int | None,
    *,
    field_name: str = "value",
    adjust_mode: qp_enums.AdjustMode = "NONE",
) -> int:
    """Convert float64/int price cell to positive _e4; non-positive adjusted price raises E_ADJUST_RANGE."""
    res = require_float_to_e4(value, field_name=field_name)
    if res <= 0:
        code = "E_ADJUST_RANGE" if adjust_mode != "NONE" else "E_BAD_DATA"
        raise MappingError(code, f"non-positive {field_name} ({res}) under adjust_mode={adjust_mode}")
    return res


def safe_nonneg_int(value: float | int | None) -> int | None:
    """Convert finite non-negative numeric cell (e.g. bar volume) to strict int64."""
    if value is None or isinstance(value, bool):
        return None
    if type(value) is int:
        return value if 0 <= value <= INT64_MAX else None
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return None
        iv = round(value)
        return int(iv) if 0 <= iv <= INT64_MAX else None
    return None


def _strict_int(value: object, *, field_name: str) -> int:
    if type(value) is not int or not (INT64_MIN <= value <= INT64_MAX):
        raise MappingError("E_BAD_DATA", f"{field_name} must be int64, got {value!r}")
    return value


def _strict_opt_int(value: object, *, field_name: str) -> int | None:
    if value is None:
        return None
    return _strict_int(value, field_name=field_name)


# ---------------------------------------------------------------------------
# 3-way trade error classification (§3.1.1 — uncertain errors MUST map to Unknown)
# ---------------------------------------------------------------------------


def classify_trade_error(exc: GatewayError) -> NotSent | Unknown:
    """Classify a GatewayError from place_order/cancel_order into NotSent or Unknown (fail-closed)."""
    code = _req_short_str(exc.code, gw_const.E_INTERNAL)
    outcome = exc.data.get("outcome") if isinstance(exc.data, Mapping) else None

    if outcome == "unknown":
        return Unknown(source="gateway", phase="IN_FLIGHT", code=code)

    if outcome == "not_sent":
        return NotSent(source="sdk", phase="PRE_SEND", code=code, retryable=False)

    if code == gw_const.E_INVALID_PARAM:
        return NotSent(source="gateway", phase="PRE_SEND", code=code, retryable=False)

    if code.startswith("E_RISK_") or code in _EXPLICIT_NOT_SENT_CODES:
        return NotSent(
            source="gateway",
            phase="REJECTED",
            code=code,
            retryable=code in _RETRYABLE_NOT_SENT_CODES,
        )

    return Unknown(source="gateway", phase="IN_FLIGHT", code=code)


# ---------------------------------------------------------------------------
# Outbound RPC params
# ---------------------------------------------------------------------------


def to_place_order_params(req: OrderRequest) -> w.PlaceOrderParams:
    return w.PlaceOrderParams(
        account_id=req.account_id,
        client_order_id=req.cid,
        biz=to_gw_order_biz(req.biz),
        symbol=req.symbol,
        qty=req.qty,
        amount_e4=req.amount_e4,
        price_type=to_gw_price_type(req.price_type),
        price_e4=req.price_e4,
        protect_price_e4=req.protect_price_e4,
        tags=dict(req.tags) if req.tags is not None else None,
    )


def _parse_positive_order_uid(value: str | None) -> int | None:
    if not value or not value.isascii() or not value.isdigit():
        return None
    uid = int(value)
    return uid if 1 <= uid <= INT64_MAX else None


def to_cancel_order_params(req: CancelRequest) -> w.CancelOrderParams:
    order_uid = _parse_positive_order_uid(req.gateway_order_uid)
    if order_uid is not None:
        client_order_id: str | None = None
    elif req.cid:
        # qp_exec may populate gateway_order_uid with broker_order_id (e.g. "BRK-102") or cid;
        # fall back to native client_order_id cancel when gateway_order_uid is not a numeric uid.
        client_order_id = req.cid
    else:
        raise ValueError(
            f"cancel request requires a positive numeric gateway_order_uid or cid, got {req.gateway_order_uid!r}"
        )
    return w.CancelOrderParams(
        account_id=req.account_id,
        order_uid=order_uid,
        client_order_id=client_order_id,
        client_cancel_id=req.cancel_key,
    )


# ---------------------------------------------------------------------------
# OrderKey & BrokerFact mappings
# ---------------------------------------------------------------------------


def make_order_key(
    *,
    domain: ExecDomain,
    account_id: str,
    owner: str,
    order_uid: int,
    client_order_id: str | None,
) -> OrderKey:
    """Attribute to OwnOrderKey only when owner matches domain.identity and cid is valid; never extrapolate."""
    if owner == domain.identity and client_order_id and is_valid("client_key", client_order_id):
        return OwnOrderKey(domain=domain, account_id=account_id, cid=client_order_id)
    scope = _req_short_str(owner, "external")
    return ExtOrderKey(domain=domain, account_id=account_id, scope=scope, order_uid=str(order_uid))


def map_order_snapshot(
    snap: gw_models.OrderSnapshot,
    *,
    coord: StreamCoord,
    own_override: str | None = None,
) -> OrderFact:
    owner = _req_short_str(own_override or snap.strategy_id, "external")
    is_own = owner == coord.domain.identity
    cid = snap.client_order_id if (is_own and is_valid("client_key", snap.client_order_id)) else None
    order_key = make_order_key(
        domain=coord.domain,
        account_id=snap.account_id,
        owner=owner,
        order_uid=snap.order_uid,
        client_order_id=snap.client_order_id,
    )
    symbol = snap.symbol if is_valid("symbol", snap.symbol) else None
    return OrderFact(
        coord=coord,
        order_key=order_key,
        cid=cid,
        owner=owner,
        version=_strict_int(snap.version, field_name="version"),
        state=to_qp_order_state(snap.state),
        state_source=to_qp_state_source(snap.state_source),
        filled_qty=_strict_int(snap.filled_qty, field_name="filled_qty"),
        filled_amount_e4=_strict_int(snap.filled_amount_e4, field_name="filled_amount_e4"),
        cancel_state=to_qp_cancel_state(snap.cancel_state),
        reject_code=_opt_short_str(snap.reject_code),
        symbol=symbol,
        biz=to_qp_order_biz(snap.biz),
        side=to_qp_side(snap.side),
        qty=_strict_int(snap.qty, field_name="qty"),
        price_type=to_qp_price_type(snap.price_type),
        price_e4=_strict_int(snap.price_e4, field_name="price_e4"),
        avg_price_e4=_strict_opt_int(snap.avg_price_e4, field_name="avg_price_e4"),
        broker_order_id=_opt_short_str(snap.broker_order_id),
        updated_us=_strict_int(snap.updated_us, field_name="updated_us"),
    )


def map_trade_report(
    tr: gw_models.TradeReport,
    *,
    coord: StreamCoord,
    own_override: str | None = None,
) -> TradeFact:
    owner = _req_short_str(own_override or tr.strategy_id, "external")
    is_own = owner == coord.domain.identity
    cid = tr.client_order_id if (is_own and tr.client_order_id and is_valid("client_key", tr.client_order_id)) else None
    order_uid = tr.order_uid if tr.order_uid is not None else 0
    order_key = make_order_key(
        domain=coord.domain,
        account_id=tr.account_id,
        owner=owner,
        order_uid=order_uid,
        client_order_id=tr.client_order_id,
    )
    exchange = to_qp_exchange(tr.exchange, symbol=tr.symbol)
    trade_key = TradeKey(
        domain=coord.domain,
        account_id=tr.account_id,
        trading_day=tr.trading_day,
        exchange=exchange,
        broker_trade_id=_req_short_str(tr.broker_trade_id, str(tr.trade_uid)),
        broker_order_id=_req_short_str(tr.broker_order_id, str(order_uid)),
    )
    return TradeFact(
        coord=coord,
        trade_key=trade_key,
        order_key=order_key,
        cid=cid,
        owner=owner,
        symbol=tr.symbol,
        biz=to_qp_order_biz(tr.biz) if tr.biz is not None else None,
        side=to_qp_side(tr.side) if tr.side is not None else None,
        price_e4=_strict_int(tr.price_e4, field_name="price_e4"),
        qty=_strict_int(tr.qty, field_name="qty"),
        amount_e4=_strict_int(tr.amount_e4, field_name="amount_e4"),
        commission_obs_e4=_strict_opt_int(tr.commission_e4, field_name="commission_e4"),
        trade_uid=str(tr.trade_uid),
        trade_us=_strict_int(tr.recv_us, field_name="recv_us"),
    )


def map_ack_payload(
    ack: gw_models.AckPayload,
    *,
    coord: StreamCoord,
    own_override: str | None = None,
    cancel_key: str | None = None,
) -> OrderFact | CancelResultFact:
    if ack.kind == "CANCEL":
        owner = _req_short_str(own_override or ack.order.strategy_id, "external")
        is_own = owner == coord.domain.identity
        cid = ack.order.client_order_id if (is_own and is_valid("client_key", ack.order.client_order_id)) else None
        return CancelResultFact(
            coord=coord,
            cancel_uid=_strict_int(ack.cancel_uid or 0, field_name="cancel_uid"),
            cancel_key=cancel_key if (cancel_key and is_valid("client_key", cancel_key)) else None,
            cid=cid,
            owner=owner,
            accepted=bool(ack.accepted),
            cancel_state=to_qp_cancel_state(ack.order.cancel_state),
            reason_code=_opt_short_str(ack.reason_code),
        )
    return map_order_snapshot(ack.order, coord=coord, own_override=own_override)


def map_nb_event(
    ev: NbEvent,
    *,
    domain: ExecDomain,
    session_gen: str,
    epoch: str | None,
    segment: int,
) -> BrokerFact:
    coord = StreamCoord(
        domain=domain,
        session_gen=session_gen,
        account_id=ev.acc,
        epoch=epoch,
        segment=segment,
        seq=ev.seq,
        pseq=ev.pseq,
    )
    payload = ev.payload
    if isinstance(payload, gw_models.OrderSnapshot):
        return map_order_snapshot(payload, coord=coord, own_override=ev.own)
    if isinstance(payload, gw_models.TradeReport):
        return map_trade_report(payload, coord=coord, own_override=ev.own)
    if isinstance(payload, gw_models.AckPayload):
        return map_ack_payload(payload, coord=coord, own_override=ev.own)
    raise MappingError("E_BAD_DATA", f"unsupported NbEvent payload type: {type(payload).__name__}")


def map_account_status(dto: w.AccountStatusDTO, *, domain: ExecDomain) -> ReadinessFact:
    return ReadinessFact(
        domain=domain,
        account_id=dto.account_id,
        readiness=to_qp_readiness(dto.readiness),
        state_ver=_strict_int(dto.state_ver, field_name="state_ver"),
    )


def map_place_result(res: w.PlaceOrderResultDTO, *, coord: StreamCoord) -> Placed:
    return Placed(order=map_order_snapshot(res.order, coord=coord), duplicate=bool(res.duplicate))


def map_cancel_result(res: w.CancelOrderResultDTO, *, cancel_key: str, coord: StreamCoord) -> CancelAck:
    return CancelAck(
        cancel_key=cancel_key,
        cancel_uid=_strict_int(res.cancel_uid, field_name="cancel_uid"),
        cancel_state=to_qp_cancel_state(res.cancel_state),
        order=map_order_snapshot(res.order, coord=coord),
    )


# ---------------------------------------------------------------------------
# AccountView DTOs
# ---------------------------------------------------------------------------


def map_asset(dto: w.GetAssetResultDTO) -> tuple[AssetView, int | None]:
    acc_type = to_qp_account_type(dto.account_type)
    if acc_type is qp_enums.AccountType.STOCK and dto.stock is not None:
        s = dto.stock
        return (
            AssetView(
                account_type=qp_enums.AccountType.STOCK,
                total_asset_e4=_strict_opt_int(s.total_asset_e4, field_name="total_asset_e4"),
                cash_e4=_strict_opt_int(s.available_cash_e4, field_name="available_cash_e4"),
                frozen_cash_e4=_strict_opt_int(s.frozen_cash_e4, field_name="frozen_cash_e4"),
                market_value_e4=_strict_opt_int(s.market_value_e4, field_name="market_value_e4"),
            ),
            _strict_int(s.obs_us, field_name="obs_us"),
        )
    if acc_type is qp_enums.AccountType.CREDIT and dto.credit is not None:
        c = dto.credit
        return (
            AssetView(
                account_type=qp_enums.AccountType.CREDIT,
                total_asset_e4=_strict_opt_int(c.total_asset_e4, field_name="total_asset_e4"),
                cash_e4=_strict_opt_int(c.available_cash_e4, field_name="available_cash_e4"),
                market_value_e4=_strict_opt_int(c.market_value_e4, field_name="market_value_e4"),
                net_asset_e4=_strict_opt_int(c.net_asset_e4, field_name="net_asset_e4"),
                collateral_buy_available_e4=_strict_opt_int(
                    c.collateral_buy_available_e4, field_name="collateral_buy_available_e4"
                ),
                available_margin_e4=_strict_opt_int(c.available_margin_e4, field_name="available_margin_e4"),
                fin_quota_available_e4=_strict_opt_int(c.fin_quota_available_e4, field_name="fin_quota_available_e4"),
                slo_quota_available_e4=_strict_opt_int(c.slo_quota_available_e4, field_name="slo_quota_available_e4"),
                surplus_slo_sell_balance_e4=_strict_opt_int(
                    c.surplus_slo_sell_balance_e4, field_name="surplus_slo_sell_balance_e4"
                ),
                fin_debt_e4=_strict_opt_int(c.fin_debt_e4, field_name="fin_debt_e4"),
                slo_debt_e4=_strict_opt_int(c.slo_debt_e4, field_name="slo_debt_e4"),
                maintenance_ratio_bp=_strict_opt_int(c.maintenance_ratio_bp, field_name="maintenance_ratio_bp"),
            ),
            _strict_int(c.obs_us, field_name="obs_us"),
        )
    raise MappingError("E_BAD_DATA", f"GetAssetResultDTO missing payload for account_type={acc_type.value}")


def map_position(pos: gw_models.Position) -> PositionView:
    return PositionView(
        symbol=pos.symbol,
        total_qty=_strict_int(pos.total_qty, field_name="total_qty"),
        available_qty=_strict_int(pos.available_qty, field_name="available_qty"),
        frozen_qty=_strict_opt_int(pos.frozen_qty, field_name="frozen_qty"),
        yesterday_qty=_strict_opt_int(pos.yesterday_qty, field_name="yesterday_qty"),
        today_qty=_strict_opt_int(pos.today_qty, field_name="today_qty"),
        on_road_qty=_strict_opt_int(pos.on_road_qty, field_name="on_road_qty"),
        cost_price_e4=_strict_opt_int(pos.cost_price_e4, field_name="cost_price_e4"),
        last_price_e4=_strict_opt_int(pos.last_price_e4, field_name="last_price_e4"),
        market_value_e4=_strict_opt_int(pos.market_value_e4, field_name="market_value_e4"),
    )


def map_debt(debt: gw_models.CreditDebt) -> DebtView:
    if debt.kind not in ("FIN", "SLO"):
        raise MappingError("E_BAD_DATA", f"invalid CreditDebt.kind: {debt.kind!r}")
    kind: Literal["FIN", "SLO"] = "FIN" if debt.kind == "FIN" else "SLO"
    symbol = debt.symbol if (debt.symbol and is_valid("symbol", debt.symbol)) else None
    open_date = debt.open_date if (debt.open_date and is_valid("trading_day", debt.open_date)) else None
    due_date = debt.due_date if (debt.due_date and is_valid("trading_day", debt.due_date)) else None
    return DebtView(
        kind=kind,
        compact_id=_opt_short_str(debt.compact_id),
        symbol=symbol,
        open_date=open_date,
        due_date=due_date,
        orig_qty=_strict_opt_int(debt.orig_qty, field_name="orig_qty"),
        remaining_qty=_strict_opt_int(debt.remaining_qty, field_name="remaining_qty"),
        orig_amount_e4=_strict_opt_int(debt.orig_amount_e4, field_name="orig_amount_e4"),
        remaining_amount_e4=_strict_opt_int(debt.remaining_amount_e4, field_name="remaining_amount_e4"),
        interest_e4=_strict_opt_int(debt.interest_e4, field_name="interest_e4"),
        rate_bp=_strict_opt_int(debt.rate_bp, field_name="rate_bp"),
    )


def build_account_view(
    *,
    account_id: str,
    asset_dto: w.GetAssetResultDTO,
    positions_dto: w.GetPositionsResultDTO,
    debts_dto: w.GetDebtsResultDTO | None,
    fetched_us: int,
) -> AccountView:
    asset_view, asset_obs = map_asset(asset_dto)
    positions = tuple(map_position(p) for p in positions_dto.positions)
    pos_obs = max((p.obs_us for p in positions_dto.positions), default=asset_obs)
    debts = tuple(map_debt(d) for d in debts_dto.debts) if debts_dto is not None else ()
    return AccountView(
        account_id=account_id,
        asset=Observed(value=asset_view, obs_us=asset_obs, fetched_us=fetched_us, freshness="FRESH", complete=True),
        positions=Observed(value=positions, obs_us=pos_obs, fetched_us=fetched_us, freshness="FRESH", complete=True),
        debts=Observed(value=debts, obs_us=asset_obs, fetched_us=fetched_us, freshness="FRESH", complete=True),
    )


# ---------------------------------------------------------------------------
# MarketDataSource DTOs & raw NbMarketTable conversion
# ---------------------------------------------------------------------------


def map_quote(
    snap: gw_models.QuoteSnapshot,
    *,
    source: str,
    src_gen: int,
    age_ms: int | None = None,
    stale_override: bool | None = None,
) -> Quote:
    stale = bool(snap.stale) if stale_override is None else bool(stale_override)
    return Quote(
        symbol=snap.symbol,
        exch_ts_ms=_strict_int(snap.exch_ts_ms, field_name="exch_ts_ms"),
        recv_us=_strict_int(snap.recv_us, field_name="recv_us"),
        last_e4=_strict_opt_int(snap.last_e4, field_name="last_e4"),
        open_e4=_strict_opt_int(snap.open_e4, field_name="open_e4"),
        high_e4=_strict_opt_int(snap.high_e4, field_name="high_e4"),
        low_e4=_strict_opt_int(snap.low_e4, field_name="low_e4"),
        prev_close_e4=_strict_opt_int(snap.pre_close_e4, field_name="pre_close_e4"),
        volume=_strict_opt_int(snap.volume, field_name="volume"),
        amount_e4=_strict_opt_int(snap.amount_e4, field_name="amount_e4"),
        bid_px_e4=tuple(_strict_int(x, field_name="bid_px_e4") for x in snap.bid_px_e4),
        bid_vol=tuple(_strict_int(x, field_name="bid_vol") for x in snap.bid_vol),
        ask_px_e4=tuple(_strict_int(x, field_name="ask_px_e4") for x in snap.ask_px_e4),
        ask_vol=tuple(_strict_int(x, field_name="ask_vol") for x in snap.ask_vol),
        source=source,
        src_gen=src_gen,
        age_ms=_strict_opt_int(age_ms, field_name="age_ms"),
        stale=stale,
    )


def map_instrument_detail(detail: w.NbInstrumentDetail, *, source: str) -> InstrumentMeta:
    exchange = to_qp_exchange(detail.exchange, symbol=detail.symbol)
    if detail.instrument_class is not None:
        inst_class = to_qp_instrument_class(detail.instrument_class)
    else:
        inst_class = qp_rules.classify_symbol(detail.symbol)
    lot_info = qp_rules.lot_rule(inst_class)
    tick_e4 = detail.price_tick_e4 if (detail.price_tick_e4 is not None and detail.price_tick_e4 > 0) else None
    up_e4 = detail.up_limit_e4 if (detail.up_limit_e4 is not None and detail.up_limit_e4 > 0) else None
    down_e4 = detail.down_limit_e4 if (detail.down_limit_e4 is not None and detail.down_limit_e4 > 0) else None
    return InstrumentMeta(
        symbol=detail.symbol,
        exchange=exchange,
        inst_class=inst_class,
        tick_e4=tick_e4,
        up_limit_e4=up_e4,
        down_limit_e4=down_e4,
        suspended=detail.suspended,
        lot=lot_info.lot,
        min_buy_qty=lot_info.min_buy_qty,
        t0=inst_class in (qp_enums.InstrumentClass.ETF, qp_enums.InstrumentClass.CB),
        source=source,
    )


def map_dividend_factor(
    symbol: str,
    rec: gw_models.DividendFactor,
    *,
    source: str,
) -> DividendFactor | None:
    if rec.dr_e8 is None or type(rec.dr_e8) is not int or rec.dr_e8 <= 0:
        return None
    if not is_valid("trading_day", rec.ex_date):
        raise MappingError("E_BAD_DATA", f"invalid dividend ex_date: {rec.ex_date!r}")
    return DividendFactor(symbol=symbol, ex_date=rec.ex_date, factor_e8=rec.dr_e8, source=source)


def map_download_job(job: w.NbDownloadJob) -> DownloadJob:
    raw = job.state.strip().upper()
    state: Literal["QUEUED", "RUNNING", "DONE", "FAILED"]
    if raw == "QUEUED":
        state = "QUEUED"
    elif raw == "RUNNING":
        state = "RUNNING"
    elif raw in ("DONE", "COMPLETED", "SUCCEEDED"):
        state = "DONE"
    else:
        state = "FAILED"
    error = _opt_short_str(f"failed={len(job.failed)}") if job.failed else None
    return DownloadJob(job_id=_req_short_str(job.job_id, "job"), state=state, error=error)


def parse_qmt_timestamp_us(raw: object) -> int:
    """Parse a QMT NbMarketTable index/time value (epoch ms/us or YYYYMMDD[HHMMSS] in UTC+8) into epoch us."""
    if isinstance(raw, bool) or raw is None:
        raise MappingError("E_BAD_DATA", f"invalid market table timestamp: {raw!r}")
    if isinstance(raw, int):
        if raw >= 10**14:
            return raw
        if raw >= 10**11:
            return raw * 1000
        text = str(raw)
    elif isinstance(raw, float):
        if not math.isfinite(raw):
            raise MappingError("E_BAD_DATA", f"non-finite market table timestamp: {raw!r}")
        return parse_qmt_timestamp_us(round(raw))
    elif isinstance(raw, str):
        text = raw.strip()
    else:
        raise MappingError("E_BAD_DATA", f"unsupported market table timestamp type: {type(raw).__name__}")

    if len(text) == 8 and text.isdigit():
        dt = datetime(int(text[0:4]), int(text[4:6]), int(text[6:8]), 0, 0, 0, tzinfo=_CN_TZ)
        return int(dt.timestamp() * 1_000_000)
    if len(text) == 14 and text.isdigit():
        dt = datetime(
            int(text[0:4]),
            int(text[4:6]),
            int(text[6:8]),
            int(text[8:10]),
            int(text[10:12]),
            int(text[12:14]),
            tzinfo=_CN_TZ,
        )
        return int(dt.timestamp() * 1_000_000)
    if text.isdigit():
        return parse_qmt_timestamp_us(int(text))
    raise MappingError("E_BAD_DATA", f"unrecognized market table timestamp: {raw!r}")


MINUTE_BAR_PERIODS: frozenset[str] = frozenset({"1m", "5m", "15m", "30m", "60m"})
NATIVE_BAR_PERIODS: frozenset[str] = MINUTE_BAR_PERIODS | {"1d"}


def _window_resolver(period: str) -> Callable[[int], tuple[int, int, str]]:
    """Map a QMT bar stamp to its canonical `rules.bar_windows` window `(start_us, end_us)` and trading day.

    QMT labels intraday bars by their END time (`60m` -> 10:30/11:30/14:00/15:00, the session-anchored windows of
    `rules.bar_windows`). A stamp equal to a session start (e.g. the `1m` 09:30 opening-auction bar) carries trades
    of the first window of that session and is folded into it. A `1d` row (stamp `YYYYMMDD` -> 00:00 UTC+8) is the
    single daily window `(first session start, last session end)`. Any other stamp is not on a window boundary.
    """
    cache: dict[str, tuple[tuple[tuple[int, int], ...], tuple[tuple[int, int], ...]]] = {}

    def resolve(stamp_us: int) -> tuple[int, int, str]:
        day = qp_rules.trading_day_of_us(stamp_us)
        hit = cache.get(day)
        if hit is None:
            hit = (qp_rules.bar_windows(day, period), qp_rules.cn_a_sessions(day))
            cache[day] = hit
        windows, sessions = hit
        if period == "1d":
            start, end = windows[0]
            return start, end, day
        for start, end in windows:
            if end == stamp_us:
                return start, end, day
        for sess_start, _sess_end in sessions:
            if sess_start == stamp_us:
                first = next(win for win in windows if win[0] == sess_start)
                return first[0], first[1], day
        raise MappingError("E_BAD_DATA", f"{period} stamp {stamp_us} is not on a bar window boundary")

    return resolve


def map_market_table_bars(
    symbol: str,
    period: str,
    table: w.NbMarketTable,
    *,
    source: str,
    src_gen: int,
    adjust_mode: qp_enums.AdjustMode = "NONE",
    start_us: int | None = None,
    end_us: int | None = None,
    final_before_day: str | None = None,
    require_volume_amount: bool = False,
) -> tuple[Bar, ...]:
    """Decode a QMT raw NbMarketTable (float64 cells) into zero-float Bars on canonical `bar_windows`.

    Rows are deduplicated by stamp (last wins); rows sharing a window (session-open stamp) are merged. Rows are kept
    when `start_us <= bar_start_us < end_us`. `final` is set for trading days strictly before `final_before_day`
    (the read anchor day D; all rows are final when it is None). With `require_volume_amount` (the adapter always
    requests both columns) a table lacking `volume` or `amount` is bad data instead of reading as zero.
    """
    if period not in NATIVE_BAR_PERIODS:
        raise MappingError("E_UNSUPPORTED", f"no native QMT bar windows for period {period!r}")
    col_idx = {name.lower(): idx for idx, name in enumerate(table.columns)}
    required = ("open", "high", "low", "close", *(("volume", "amount") if require_volume_amount else ()))
    missing_cols = [c for c in required if c not in col_idx]
    if missing_cols:
        raise MappingError("E_BAD_DATA", f"NbMarketTable missing required columns: {missing_cols}")

    time_col = col_idx.get("time")
    vol_col = col_idx.get("volume")
    amt_col = col_idx.get("amount")
    resolve = _window_resolver(period)

    rows_by_stamp: dict[int, tuple[int, int, int, int, int, int]] = {}
    for row_i, row in enumerate(table.rows):
        if len(row) < len(table.columns):
            raise MappingError("E_BAD_DATA", f"row {row_i} shorter than table columns")
        raw_ts = row[time_col] if time_col is not None else (table.index[row_i] if row_i < len(table.index) else None)
        stamp_us = parse_qmt_timestamp_us(raw_ts)

        open_e4 = require_positive_e4(row[col_idx["open"]], field_name="open", adjust_mode=adjust_mode)
        high_e4 = require_positive_e4(row[col_idx["high"]], field_name="high", adjust_mode=adjust_mode)
        low_e4 = require_positive_e4(row[col_idx["low"]], field_name="low", adjust_mode=adjust_mode)
        close_e4 = require_positive_e4(row[col_idx["close"]], field_name="close", adjust_mode=adjust_mode)

        vol_raw = row[vol_col] if vol_col is not None else 0
        volume = safe_nonneg_int(vol_raw)
        if volume is None:
            raise MappingError("E_BAD_DATA", f"invalid volume cell at row {row_i}: {vol_raw!r}")

        amt_raw = row[amt_col] if amt_col is not None else 0
        amount_e4 = safe_float_to_e4(amt_raw)
        if amount_e4 is None or amount_e4 < 0:
            raise MappingError("E_BAD_DATA", f"invalid amount cell at row {row_i}: {amt_raw!r}")
        rows_by_stamp[stamp_us] = (open_e4, high_e4, low_e4, close_e4, volume, amount_e4)

    merged: dict[tuple[int, int], tuple[str, list[int]]] = {}
    for stamp_us in sorted(rows_by_stamp):
        o, h, lo, c, v, a = rows_by_stamp[stamp_us]
        win_start, win_end, day = resolve(stamp_us)
        cur = merged.get((win_start, win_end))
        if cur is None:
            merged[(win_start, win_end)] = (day, [o, h, lo, c, v, a])
        else:
            acc = cur[1]
            acc[1] = max(acc[1], h)
            acc[2] = min(acc[2], lo)
            acc[3] = c
            acc[4] += v
            acc[5] += a

    out: list[Bar] = []
    for (win_start, win_end), (day, (o, h, lo, c, v, a)) in sorted(merged.items()):
        if start_us is not None and win_start < start_us:
            continue
        if end_us is not None and win_start >= end_us:
            continue
        out.append(
            Bar(
                symbol=symbol,
                period=period,
                bar_start_us=win_start,
                bar_end_us=win_end,
                open_e4=o,
                high_e4=h,
                low_e4=lo,
                close_e4=c,
                volume=v,
                amount_e4=a,
                source=source,
                src_gen=src_gen,
                derivation="NATIVE",
                final=True if final_before_day is None else day < final_before_day,
                complete=True,
            )
        )
    return tuple(out)


def map_market_table_ticks(
    table: w.NbMarketTable,
    *,
    start_us: int | None = None,
    end_us: int | None = None,
) -> dict[str, tuple[int, ...]]:
    """Decode a QMT raw tick table into zero-float columns `exch_ts_ms/last_e4/volume/amount_e4` (time-ordered).

    Volume and amount are QMT's raw values (cumulative within the day); rows are deduplicated by time (last wins)
    and kept when `start_us <= exch_ts_ms * 1000 < end_us`.
    """
    col_idx = {name.lower(): idx for idx, name in enumerate(table.columns)}
    missing_cols = [c for c in ("lastprice", "volume", "amount") if c not in col_idx]
    if missing_cols:
        raise MappingError("E_BAD_DATA", f"tick table missing required columns: {missing_cols}")
    px_col = col_idx["lastprice"]
    vol_col = col_idx["volume"]
    amt_col = col_idx["amount"]
    time_col = col_idx.get("time")
    by_ms: dict[int, tuple[int, int, int]] = {}
    for row_i, row in enumerate(table.rows):
        if len(row) < len(table.columns):
            raise MappingError("E_BAD_DATA", f"row {row_i} shorter than table columns")
        raw_ts = row[time_col] if time_col is not None else (table.index[row_i] if row_i < len(table.index) else None)
        ts_us = parse_qmt_timestamp_us(raw_ts)
        if (start_us is not None and ts_us < start_us) or (end_us is not None and ts_us >= end_us):
            continue
        last_e4 = require_float_to_e4(row[px_col], field_name="lastPrice")
        if last_e4 < 0:
            raise MappingError("E_BAD_DATA", f"negative lastPrice at row {row_i}")
        volume = safe_nonneg_int(row[vol_col])
        amount_e4 = safe_float_to_e4(row[amt_col])
        if volume is None or amount_e4 is None or amount_e4 < 0:
            raise MappingError("E_BAD_DATA", f"invalid tick volume/amount at row {row_i}")
        by_ms[ts_us // 1000] = (last_e4, volume, amount_e4)
    stamps = sorted(by_ms)
    return {
        "exch_ts_ms": tuple(stamps),
        "last_e4": tuple(by_ms[t][0] for t in stamps),
        "volume": tuple(by_ms[t][1] for t in stamps),
        "amount_e4": tuple(by_ms[t][2] for t in stamps),
    }


__all__ = [
    "MINUTE_BAR_PERIODS",
    "NATIVE_BAR_PERIODS",
    "MappingError",
    "build_account_view",
    "classify_trade_error",
    "make_order_key",
    "map_account_status",
    "map_ack_payload",
    "map_asset",
    "map_cancel_result",
    "map_debt",
    "map_dividend_factor",
    "map_download_job",
    "map_instrument_detail",
    "map_market_table_bars",
    "map_market_table_ticks",
    "map_nb_event",
    "map_order_snapshot",
    "map_place_result",
    "map_position",
    "map_quote",
    "map_trade_report",
    "parse_qmt_timestamp_us",
    "require_float_to_e4",
    "require_positive_e4",
    "safe_float_to_e4",
    "safe_float_to_e8",
    "safe_nonneg_int",
    "to_gw_dividend_type",
    "to_gw_order_biz",
    "to_gw_price_type",
    "to_qp_account_type",
    "to_qp_cancel_state",
    "to_qp_exchange",
    "to_qp_instrument_class",
    "to_qp_order_biz",
    "to_qp_order_state",
    "to_qp_price_type",
    "to_qp_readiness",
    "to_qp_resync_reason",
    "to_qp_risk_class",
    "to_qp_side",
    "to_qp_state_source",
    "to_place_order_params",
    "to_cancel_order_params",
]
