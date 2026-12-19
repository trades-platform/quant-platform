"""A configured monitor that fails to start: CRITICAL alert, not healthy, recon STALE, retried until it starts."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Callable
from typing import Any

from qp_contracts.model.ctl_views import ObsStatus, RuntimeReconView
from qp_exec.app.alerts import Health
from qp_exec.app.observe import _recon_view


class _Monitor:
    def __init__(self) -> None:
        self.started = False
        self.closed = False

    async def start(self) -> None:
        self.started = True

    async def tick(self) -> None:
        pass

    async def close(self) -> None:
        self.closed = True

    def recon_view(self) -> RuntimeReconView:
        return RuntimeReconView(obs=ObsStatus(state="OK", sampled_us=1))

    def health(self) -> Health:
        return Health(True)


async def _eventually(pred: Callable[[], bool], timeout: float = 10.0) -> None:
    async def loop() -> None:
        while not pred():
            await asyncio.sleep(0.02)

    await asyncio.wait_for(loop(), timeout)


def test_failed_monitor_start_is_unhealthy_stale_alerted_and_retried(stack_factory: Any) -> None:
    st = stack_factory(webhook=True)
    rt = st.runtime
    attempts: list[int] = []
    gate = {"fail": True}
    started: list[_Monitor] = []

    def factory(_rt: Any) -> _Monitor:
        attempts.append(1)
        if gate["fail"]:
            raise ConnectionError("gateway down")
        mon = _Monitor()
        started.append(mon)
        return mon

    rt.ports = dataclasses.replace(rt.ports, monitor_factory=factory)
    rt.monitor_start_backoff_s = (0.05,)

    async def main() -> None:
        await rt.start()
        st.start_driver()
        try:
            assert rt.monitor is None and rt.monitor_errors >= 1
            await _eventually(lambda: rt.health() == Health(False, "monitor not started"))
            assert _recon_view(rt, 1).obs.state == "STALE"  # never DISABLED once a monitor is configured
            await _eventually(lambda: len(attempts) >= 3)  # retried with backoff
            await _eventually(lambda: any(b"monitor_start" in a for a in st.alerts))
            assert rt.monitor is None and not rt.health().ok
            gate["fail"] = False
            await _eventually(lambda: rt.monitor is not None)
            assert started[0].started and _recon_view(rt, 1).obs.state == "OK"
            await _eventually(lambda: rt.health().ok)
            n = len(attempts)
            await asyncio.sleep(0.2)
            assert len(attempts) == n  # no more retries once started
        finally:
            await st.stop_driver()
            await rt.close()

    asyncio.run(main())


def test_no_monitor_configured_stays_disabled(stack_factory: Any) -> None:
    st = stack_factory()
    rt = st.runtime

    async def main() -> None:
        await rt.start()
        try:
            assert _recon_view(rt, 1).obs.state == "DISABLED"
        finally:
            await rt.close()

    asyncio.run(main())
