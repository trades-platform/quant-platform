"""Static protocol conformance for qp_data.service wrappers."""

from __future__ import annotations

from qp_contracts.ports.data_source import MarketDataSource
from qp_data.service.heavy_gate import HeavyGateGuard


def as_market_data_source(guard: HeavyGateGuard) -> MarketDataSource:
    return guard
