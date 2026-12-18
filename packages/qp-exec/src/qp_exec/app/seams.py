"""Cross-module seams of the qp-exec runtime (assembly in `qp_cli`; qp_exec never imports qp_monitor / qp_data).

- `ReconMonitor`: the out-of-band reconciler + dead-man watchdog, built by the assembly root from the two ports
  the runtime hands out here (`ExecControlAdapter` = close-only `ExecControlPort`, `LedgerReadAdapter` =
  `LedgerReadPort` over independent read-only journal connections).
- `DataHealthSource`: the latest qp-data stdio `health` frame, projected to contract views.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol, TypeVar

from qp_contracts.enums import FreezeReason
from qp_contracts.ids import AccountId
from qp_contracts.model.ctl_views import (
    AccountGateView,
    BookLedgerView,
    DataSubscriberView,
    Evidence,
    FreezeAck,
    FreezeScope,
    OpenIntentView,
    RuntimeDataView,
    RuntimeReconView,
)
from qp_exec.app.alerts import Health
from qp_exec.ctl import views

if TYPE_CHECKING:
    from qp_exec.app.runtime import ExecRuntime

T = TypeVar("T")


class ReconMonitor(Protocol):
    """Lifecycle of the in-process monitor; every call is isolated by the runtime (never crashes qp-exec)."""

    async def start(self) -> None: ...

    async def tick(self) -> None: ...

    async def close(self) -> None: ...

    def recon_view(self) -> RuntimeReconView: ...

    def health(self) -> Health: ...


MonitorFactory = Callable[["ExecRuntime"], ReconMonitor]


class DataHealthSource(Protocol):
    def runtime_data(self) -> RuntimeDataView | None: ...

    def subscribers(self) -> tuple[DataSubscriberView, ...]: ...

    def clear(self) -> None:
        """Forget the latest frame: the qp-data instance that sent it has exited."""
        ...

    def decode_counters(self) -> tuple[int, int]:
        """`(rejected lines, unknown-kind frames)` on the stdio channel since qp-exec started."""
        ...


class ExecControlAdapter:
    """`ExecControlPort` for qp_monitor: freeze only (audited system write); never unfreezes or resumes."""

    def __init__(self, runtime: ExecRuntime) -> None:
        self._rt = runtime

    async def freeze(self, scope: FreezeScope, reason: FreezeReason, evidence: Evidence) -> FreezeAck:
        return self._rt.monitor_freeze(scope, reason, evidence)


class LedgerReadAdapter:
    """`LedgerReadPort` over `Journal.reader()` (worker thread, never the writer connection)."""

    def __init__(self, runtime: ExecRuntime, *, timeout_ms: int = 2000) -> None:
        self._rt = runtime
        self._timeout_ms = timeout_ms

    async def _read(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        def run() -> T:
            with self._rt.journal.reader(timeout_ms=self._timeout_ms) as conn:
                return fn(conn)

        return await asyncio.wait_for(asyncio.to_thread(run), timeout=self._timeout_ms / 1000 + 1)

    async def account_gates(self, *, account_id: AccountId | None = None) -> tuple[AccountGateView, ...]:
        infos = [i for i in self._rt.accounts() if account_id is None or i.account_id == account_id]
        return await self._read(
            lambda c: tuple(
                views.account_gate_view(c, i.account_id, i.account_type, i.readiness, i.actor_ready) for i in infos
            )
        )

    async def book_ledger(self, *, account_id: AccountId) -> BookLedgerView:
        return await self._read(lambda c: views.book_ledger(c, account_id))

    async def open_intents(self, *, account_id: AccountId) -> tuple[OpenIntentView, ...]:
        return (await self._read(lambda c: views.open_intents(c, account_id))).items
