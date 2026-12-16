"""Base errors and fail-closed SIGNAL-only guard for external market data sources (doc/05 §2.1)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from qp_contracts.ids import SourceId, Symbol
from qp_contracts.model.caps import DataCaps
from qp_contracts.model.market import (
    DownloadJob,
    DownloadRequest,
    InstrumentMeta,
    Quote,
    TradingCalendar,
)

SourceRole = Literal["SIGNAL", "REFERENCE"]


class DataSourceError(RuntimeError):
    """Structured error raised by market data source adapters."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class ReferenceRoleForbiddenError(DataSourceError):
    """Raised when an external source claims REFERENCE or a REFERENCE method is called on it."""

    def __init__(self, source_id: str, detail: str = "external source cannot serve REFERENCE") -> None:
        super().__init__("E_REFERENCE_FORBIDDEN", f"source {source_id!r}: {detail}")


def ensure_signal_only_roles(source_id: SourceId, roles: frozenset[SourceRole]) -> frozenset[SourceRole]:
    """Fail-closed guard refusing any external source configured with REFERENCE."""
    if "REFERENCE" in roles:
        raise ReferenceRoleForbiddenError(source_id, "external adapter declared REFERENCE role")
    if "SIGNAL" not in roles:
        raise DataSourceError("E_ROLE", f"source {source_id!r} must declare SIGNAL role")
    return roles


class ExternalSignalSourceMixin:
    """Shared fail-closed REFERENCE and M2-download stubs for external SIGNAL-only adapters."""

    _source_id: SourceId

    def _ref_forbidden(self, method: str) -> ReferenceRoleForbiddenError:
        return ReferenceRoleForbiddenError(
            self._source_id,
            f"REFERENCE method '{method}' is forbidden on external SIGNAL source",
        )

    async def calendar(self, *, market: str) -> TradingCalendar:
        raise self._ref_forbidden("calendar")

    async def instrument(self, *, symbol: Symbol) -> InstrumentMeta:
        raise self._ref_forbidden("instrument")

    async def snapshot(self, *, symbols: Sequence[Symbol]) -> tuple[Quote, ...]:
        raise self._ref_forbidden("snapshot")

    async def download_history(self, req: DownloadRequest) -> DownloadJob:
        raise DataSourceError("E_UNSUPPORTED", f"{self._source_id}: offline download unsupported in M1")

    async def download_status(self, *, job_id: str) -> DownloadJob:
        raise DataSourceError("E_UNSUPPORTED", f"{self._source_id}: offline download unsupported in M1")

    def _make_signal_caps(
        self,
        *,
        max_symbols_per_call: int,
        has_native_seq: bool,
        supports_tick_history: bool,
    ) -> DataCaps:
        return DataCaps(
            source_id=self._source_id,
            roles=frozenset({"SIGNAL"}),
            heavy_gate=False,
            max_symbols_per_call=max_symbols_per_call,
            has_native_seq=has_native_seq,
            supports_tick_history=supports_tick_history,
            supports_download=False,
        )
