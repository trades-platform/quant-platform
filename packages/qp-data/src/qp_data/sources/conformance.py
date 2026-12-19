"""Static protocol conformance for qp_data.sources against qp_contracts.ports.data_source."""

from __future__ import annotations

from qp_contracts.ports.data_source import MarketDataSource
from qp_data.sources.synthetic import SyntheticSource
from qp_data.sources.tickflow import TickFlowSource


def as_market_data_source(source: TickFlowSource) -> MarketDataSource:
    return source


def synthetic_as_market_data_source(source: SyntheticSource) -> MarketDataSource:
    return source
