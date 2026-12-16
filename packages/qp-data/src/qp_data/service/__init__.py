"""qp_data.service — SourceRouter, authoritative 5m/60m BarAggregator, loopback TCP server, and stdio health."""

from qp_data.service.aggregator import SUPPORTED_PERIODS, BarAggregator, SealedWindow, SourceSealStats
from qp_data.service.heavy_gate import HeavyGateConfig, HeavyGateGuard
from qp_data.service.router import SourceHealthMetrics, SourceRegistration, SourceRouter
from qp_data.service.stdio_health import (
    HealthFrame,
    ReadyFrame,
    StdioFrame,
    StdioFrameDecoder,
    StdioHealthReporter,
    decode_stdio_frame,
    encode_stdio_frame,
    paginate_subscribers,
)
from qp_data.service.tcp_server import DataFeedServer

__all__ = [
    "SUPPORTED_PERIODS",
    "BarAggregator",
    "DataFeedServer",
    "HealthFrame",
    "HeavyGateConfig",
    "HeavyGateGuard",
    "ReadyFrame",
    "SealedWindow",
    "SourceHealthMetrics",
    "SourceRegistration",
    "SourceRouter",
    "SourceSealStats",
    "StdioFrame",
    "StdioFrameDecoder",
    "StdioHealthReporter",
    "decode_stdio_frame",
    "encode_stdio_frame",
    "paginate_subscribers",
]
