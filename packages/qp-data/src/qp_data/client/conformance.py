"""Static protocol conformance for qp_data.client against qp_contracts.ports.datafeed."""

from __future__ import annotations

from qp_contracts.ports.datafeed import DataFeed, SessionCalendar, WindowFeed, WindowSubscription
from qp_data.client.calendar import FeedSessionCalendar
from qp_data.client.tcp_client import SnapshotDataFeed, TcpDataClient, TcpWindowSubscription


def as_window_feed(client: TcpDataClient) -> WindowFeed:
    return client


def as_window_subscription(sub: TcpWindowSubscription) -> WindowSubscription:
    return sub


def as_data_feed(feed: SnapshotDataFeed) -> DataFeed:
    return feed


def as_session_calendar(cal: FeedSessionCalendar) -> SessionCalendar:
    return cal
