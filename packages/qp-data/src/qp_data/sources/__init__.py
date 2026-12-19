"""qp_data.sources — external SIGNAL-only market data source adapters (doc/05 §2.1)."""

from qp_data.sources.base import (
    DataSourceError,
    ExternalSignalSourceMixin,
    ReferenceRoleForbiddenError,
    SourceRole,
    ensure_signal_only_roles,
)
from qp_data.sources.synthetic import (
    Bar1m,
    Reveal,
    SyntheticInstrument,
    SyntheticMarket,
    SyntheticSource,
    SyntheticSourceConfig,
)
from qp_data.sources.tickflow import (
    StdlibHttpTransport,
    TickFlowConfig,
    TickFlowSource,
    TickFlowTransport,
)

__all__ = [
    "Bar1m",
    "DataSourceError",
    "ExternalSignalSourceMixin",
    "ReferenceRoleForbiddenError",
    "Reveal",
    "SourceRole",
    "StdlibHttpTransport",
    "SyntheticInstrument",
    "SyntheticMarket",
    "SyntheticSource",
    "SyntheticSourceConfig",
    "TickFlowConfig",
    "TickFlowSource",
    "TickFlowTransport",
    "ensure_signal_only_roles",
]
