"""Static protocol conformance: mypy proves each simulator satisfies its `qp_contracts` port protocol."""

from __future__ import annotations

from qp_broker_sim.broker import SimBrokerPort
from qp_broker_sim.clock import SimClock
from qp_broker_sim.market import SimMarketDataSource
from qp_broker_sim.monitor import SimMonitorEventPort
from qp_broker_sim.windows import SimDataFeed, SimSessionCalendar, SimWindowFeed
from qp_contracts.ports.broker import BrokerPort
from qp_contracts.ports.data_source import MarketDataSource
from qp_contracts.ports.datafeed import Clock, DataFeed, SessionCalendar, WindowFeed
from qp_contracts.ports.monitor import MonitorEventPort


def as_broker_port(port: SimBrokerPort) -> BrokerPort:
    return port


def as_monitor_port(port: SimMonitorEventPort) -> MonitorEventPort:
    return port


def as_market_data_source(source: SimMarketDataSource) -> MarketDataSource:
    return source


def as_window_feed(feed: SimWindowFeed) -> WindowFeed:
    return feed


def as_data_feed(feed: SimDataFeed) -> DataFeed:
    return feed


def as_session_calendar(cal: SimSessionCalendar) -> SessionCalendar:
    return cal


def as_clock(clock: SimClock) -> Clock:
    return clock
