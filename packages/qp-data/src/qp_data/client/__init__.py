"""qp_data.client — lightweight loopback TCP DataFeed & WindowFeed client (R6: zero heavy deps)."""

from qp_data.client.calendar import FeedSessionCalendar, exchange_trading_day
from qp_data.client.errors import (
    DataClientError,
    InstanceMismatchError,
    MixedSourceError,
    SnapshotAheadError,
)
from qp_data.client.tcp_client import SnapshotDataFeed, TcpDataClient, TcpWindowSubscription

__all__ = [
    "DataClientError",
    "FeedSessionCalendar",
    "InstanceMismatchError",
    "MixedSourceError",
    "SnapshotAheadError",
    "SnapshotDataFeed",
    "TcpDataClient",
    "TcpWindowSubscription",
    "exchange_trading_day",
]
