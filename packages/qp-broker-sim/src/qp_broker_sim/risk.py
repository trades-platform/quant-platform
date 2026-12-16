"""Gateway account hard-risk rules mirrored for simulation.

Rules 1-2 (kill switch, order rate) refuse before anything is persisted, so the port reports `NotSent`.
Rules 3-10 persist the order as `REJECTED` with the rule code, so the port reports `Placed`.
Rule 11 (cancel rate) refuses a cancel before persistence (`NotSent`, retryable with the same key).
"""

from __future__ import annotations

from dataclasses import dataclass

from qp_broker_sim.config import GatewayRiskConfig
from qp_contracts.enums import OrderBiz, RiskClass
from qp_contracts.model.market import InstrumentMeta
from qp_contracts.money import notional_e4
from qp_contracts.rules import biz_risk_class

E_RISK_PAUSED = "E_RISK_PAUSED"
E_RISK_RATE = "E_RISK_RATE"
E_RISK_BLACKLIST = "E_RISK_BLACKLIST"
E_RISK_NO_REF_PRICE = "E_RISK_NO_REF_PRICE"
E_RISK_QTY = "E_RISK_QTY"
E_RISK_NOTIONAL = "E_RISK_NOTIONAL"
E_RISK_PRICE_BAND = "E_RISK_PRICE_BAND"
E_RISK_DAILY_BUY = "E_RISK_DAILY_BUY"
E_RISK_EXPOSURE = "E_RISK_EXPOSURE"
E_RISK_MARGIN_RATIO = "E_RISK_MARGIN_RATIO"
E_RISK_OPEN_ORDERS = "E_RISK_OPEN_ORDERS"
E_RISK_CANCEL_RATE = "E_RISK_CANCEL_RATE"

_MINUTE_US = 60_000_000
_DAILY_BUY_BIZ = frozenset({OrderBiz.BUY, OrderBiz.COLLATERAL_BUY, OrderBiz.MARGIN_BUY})


class TokenBucket:
    """Integer per-minute token bucket (tokens scaled by one minute in microseconds; no floats)."""

    def __init__(self, per_min: int, burst: int, now_us: int) -> None:
        if per_min < 1 or burst < 1:
            raise ValueError("per_min and burst must be >= 1")
        self._per_min = per_min
        self._cap = burst * _MINUTE_US
        self._tokens = self._cap
        self._last = now_us

    def allow(self, now_us: int) -> bool:
        elapsed = max(0, now_us - self._last)
        self._last = max(self._last, now_us)
        self._tokens = min(self._cap, self._tokens + elapsed * self._per_min)
        if self._tokens < _MINUTE_US:
            return False
        self._tokens -= _MINUTE_US
        return True


@dataclass(frozen=True)
class RiskContext:
    open_orders: int
    day_buy_e4: int
    gross_exposure_e4: int
    maintenance_ratio_bp: int | None


class GatewayRisk:
    def __init__(self, cfg: GatewayRiskConfig, now_us: int) -> None:
        self.cfg = cfg
        self.kill_global = False
        self.paused_accounts: set[str] = set()
        self.paused_owners: set[tuple[str, str]] = set()
        self._start = now_us
        self._global = TokenBucket(cfg.orders_per_min, cfg.order_burst, now_us)
        self._acct: dict[str, TokenBucket] = {}
        self._owner: dict[tuple[str, str], TokenBucket] = {}
        self._cancel: dict[str, TokenBucket] = {}

    def _bucket(self, table: dict[str, TokenBucket], key: str, per_min: int, burst: int) -> TokenBucket:
        if key not in table:
            table[key] = TokenBucket(per_min, burst, self._start)
        return table[key]

    def pre_send(self, now_us: int, account_id: str, owner: str) -> str | None:
        """Rules 1-2; a returned code means the order was never persisted."""
        if self.kill_global or account_id in self.paused_accounts or (account_id, owner) in self.paused_owners:
            return E_RISK_PAUSED
        if not self._global.allow(now_us):
            return E_RISK_RATE
        if not self._bucket(self._acct, account_id, self.cfg.orders_per_min, self.cfg.order_burst).allow(now_us):
            return E_RISK_RATE
        owner_key = (account_id, owner)
        if owner_key not in self._owner:
            self._owner[owner_key] = TokenBucket(self.cfg.orders_per_min, self.cfg.order_burst, self._start)
        if not self._owner[owner_key].allow(now_us):
            return E_RISK_RATE
        return None

    def evaluate(
        self,
        *,
        biz: OrderBiz,
        symbol: str | None,
        qty: int,
        price_e4: int,
        inst: InstrumentMeta | None,
        ctx: RiskContext,
    ) -> str | None:
        """Rules 3-10 in order; a returned code means the order is persisted as REJECTED."""
        cfg = self.cfg
        risk_class = biz_risk_class(biz)
        if risk_class is RiskClass.NON_TRADE:
            return None
        if symbol is not None and symbol in cfg.blacklist:
            return E_RISK_BLACKLIST
        if price_e4 <= 0:
            return E_RISK_NO_REF_PRICE
        notional = notional_e4(price_e4, qty)
        if cfg.max_order_qty is not None and qty > cfg.max_order_qty:
            return E_RISK_QTY
        if cfg.max_order_notional_e4 is not None and notional > cfg.max_order_notional_e4:
            return E_RISK_NOTIONAL
        if inst is not None and inst.down_limit_e4 is not None and inst.up_limit_e4 is not None:
            if price_e4 < inst.down_limit_e4 or price_e4 > inst.up_limit_e4:
                return E_RISK_PRICE_BAND
        if biz in _DAILY_BUY_BIZ and cfg.max_daily_buy_notional_e4 is not None:
            if ctx.day_buy_e4 + notional > cfg.max_daily_buy_notional_e4:
                return E_RISK_DAILY_BUY
        if risk_class in (RiskClass.OPEN_LONG, RiskClass.OPEN_SHORT) and cfg.max_gross_exposure_e4 is not None:
            if ctx.gross_exposure_e4 + notional > cfg.max_gross_exposure_e4:
                return E_RISK_EXPOSURE
        if biz in (OrderBiz.MARGIN_BUY, OrderBiz.SHORT_SELL) and cfg.min_maintenance_ratio_bp is not None:
            if ctx.maintenance_ratio_bp is None or ctx.maintenance_ratio_bp < cfg.min_maintenance_ratio_bp:
                return E_RISK_MARGIN_RATIO
        if cfg.max_open_orders is not None and ctx.open_orders + 1 > cfg.max_open_orders:
            return E_RISK_OPEN_ORDERS
        return None

    def cancel_allowed(self, now_us: int, account_id: str) -> bool:
        """Rule 11 (cancel rate); refusal is transient and must be retried with the same cancel key."""
        return self._bucket(self._cancel, account_id, self.cfg.cancels_per_min, self.cfg.cancel_burst).allow(now_us)
