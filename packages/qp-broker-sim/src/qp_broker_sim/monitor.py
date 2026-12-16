"""`SimMonitorEventPort`: independent observe-all session over the same simulated counter (read-only)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from qp_broker_sim.broker import _ViewMixin
from qp_broker_sim.exchange import SimExchange
from qp_contracts.model.caps import Visibility
from qp_contracts.ports.monitor import MonitorSink


class SimMonitorEventPort(_ViewMixin):
    """External orders are visible (PARTIAL); fills not linked to own orders never enter the stream."""

    def __init__(self, exchange: SimExchange) -> None:
        super().__init__(exchange, domain=exchange.monitor_domain, log="monitor", observe_all=True)
        self.include_external = True

    def visibility(self) -> Visibility:
        return Visibility(observe_all=True, external_orders="PARTIAL", unlinked_fills="HIDDEN_IN_STREAM")

    async def subscribe(
        self,
        sink: MonitorSink,
        accounts: Sequence[str],
        start: Literal["STORED", "EARLIEST"],
    ) -> None:
        await self._open(sink, accounts, start)
