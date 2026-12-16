"""Static simulation configuration: execution domain, accounts, fees, latency, and gateway risk limits."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from qp_contracts.enums import AccountType
from qp_contracts.model.common import ExecDomain
from qp_contracts.model.market import InstrumentMeta
from qp_contracts.rules import FeeSchedule


@dataclass(frozen=True)
class SimPosition:
    symbol: str
    total_qty: int
    available_qty: int
    cost_price_e4: int = 0


@dataclass(frozen=True)
class SimAccountConfig:
    account_id: str
    cash_e4: int
    account_type: AccountType = AccountType.STOCK
    positions: tuple[SimPosition, ...] = ()
    maintenance_ratio_bp: int | None = None


@dataclass(frozen=True)
class GatewayRiskConfig:
    """Gateway account hard-risk limits (Rules 1-11, evaluated in the gateway's exact order)."""

    orders_per_min: int = 600
    order_burst: int = 20
    cancels_per_min: int = 600
    cancel_burst: int = 20
    blacklist: frozenset[str] = frozenset()
    max_order_qty: int | None = None
    max_order_notional_e4: int | None = None
    max_daily_buy_notional_e4: int | None = None
    max_gross_exposure_e4: int | None = None
    min_maintenance_ratio_bp: int | None = None
    max_open_orders: int | None = None


@dataclass(frozen=True)
class SimBrokerConfig:
    """Simulation knobs; every value is an integer so a replay with the same config is bit-identical."""

    domain: ExecDomain
    monitor_identity: str
    trading_day: str
    accounts: tuple[SimAccountConfig, ...]
    instruments: Mapping[str, InstrumentMeta]
    fees: FeeSchedule
    risk: GatewayRiskConfig = field(default_factory=GatewayRiskConfig)
    order_latency_us: int = 0
    max_participation_bp: int = 1000
    cancel_propagation_ms: int = 1900
    exec_period: str = "1m"
    stream_page_limit: int = 500
    epoch: str = "e1"
    boot_seq: int = 1

    def __post_init__(self) -> None:
        if self.order_latency_us < 0 or self.cancel_propagation_ms < 0:
            raise ValueError("latencies must be non-negative")
        if not 0 < self.max_participation_bp <= 10_000:
            raise ValueError("max_participation_bp must be in (0, 10000]")
        if self.stream_page_limit < 1:
            raise ValueError("stream_page_limit must be >= 1")
        ids = [a.account_id for a in self.accounts]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate account_id in SimBrokerConfig.accounts")
