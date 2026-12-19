"""H2 service state machine (doc/00 §4.3): platform-neutral, driven by injected status/worker/shutdown callables.

- Start: report START_PENDING and pump checkpoints while qp-exec boots on a worker thread; RUNNING is reported only
  once `run_exec` calls `on_started`. A worker that returns first (boot refusal, lock held, outer Job, ...) ends in
  STOPPED with `ERROR_SERVICE_SPECIFIC_ERROR` and its exit code, never RUNNING and never a restart.
- Controls: only PRESHUTDOWN is accepted (no STOP: `sc stop` is refused by the SCM). The SCM handler thread only
  reports STOP_PENDING and sets an event; a dedicated shutdown thread sends the audited qp-ctl `shutdown` (the same
  request as `qp down`) exactly once, while the service thread keeps pumping STOP_PENDING until qp-exec has drained.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from qp_cli import exitcodes
from qp_cli.winsvc.scm import (
    ERROR_CALL_NOT_IMPLEMENTED,
    ERROR_SERVICE_SPECIFIC_ERROR,
    NO_ERROR,
    SERVICE_ACCEPT_PRESHUTDOWN,
    SERVICE_CONTROL_INTERROGATE,
    SERVICE_CONTROL_PRESHUTDOWN,
    SERVICE_RUNNING,
    SERVICE_START_PENDING,
    SERVICE_STATUS,
    SERVICE_STOP_PENDING,
    SERVICE_STOPPED,
    SERVICE_WIN32_OWN_PROCESS,
)

_LOG = logging.getLogger("qp.winsvc")

SHUTDOWN_REASON = "os_preshutdown"
DEFAULT_PRESHUTDOWN_MS = 180_000
START_WAIT_HINT_MS = 10_000

# `worker(started)` runs qp-exec and returns its exit code; it calls `started()` once qp-exec is up.
Worker = Callable[[Callable[[], None]], int]


class ServiceRunner:
    """`ServiceMain` body plus `HandlerEx`; every SetServiceStatus goes through one lock with a monotonic checkpoint."""

    def __init__(
        self,
        *,
        set_status: Callable[[SERVICE_STATUS], None],
        worker: Worker,
        shutdown: Callable[[], None],
        preshutdown_ms: int = DEFAULT_PRESHUTDOWN_MS,
        pump_s: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._set_status = set_status
        self._worker = worker
        self._shutdown = shutdown
        self._preshutdown_ms = preshutdown_ms
        self._pump_s = pump_s
        self._clock = clock
        self._lock = threading.Lock()
        self._checkpoint = 0
        self._final = False
        self._started = threading.Event()
        self._done = threading.Event()
        self._wake = threading.Event()
        self._stop_requested = threading.Event()
        self._stop_at: float | None = None
        self._rc: int = exitcodes.FAILED
        self.shutdown_calls = 0

    # ------------------------------------------------------------------ status

    def _report(self, state: int, *, wait_hint_ms: int = 0, controls: int = 0, rc: int = 0) -> None:
        with self._lock:
            if self._final:
                return  # STOPPED is the last status this process ever reports
            pending = state in (SERVICE_START_PENDING, SERVICE_STOP_PENDING)
            self._checkpoint = self._checkpoint + 1 if pending else 0
            self._final = state == SERVICE_STOPPED
            status = SERVICE_STATUS(
                SERVICE_WIN32_OWN_PROCESS,
                state,
                controls,
                NO_ERROR if rc == 0 else ERROR_SERVICE_SPECIFIC_ERROR,
                rc,
                self._checkpoint,
                wait_hint_ms,
            )
            self._set_status(status)

    def _stop_wait_hint(self) -> int:
        stop_at = self._stop_at if self._stop_at is not None else self._clock()
        remaining = self._preshutdown_ms - int((self._clock() - stop_at) * 1000)
        return max(remaining, 1000)

    # ------------------------------------------------------------------ HandlerEx (SCM thread)

    def handler(self, control: int) -> int:
        """Never blocks: PRESHUTDOWN only reports STOP_PENDING and wakes the shutdown thread."""
        if control == SERVICE_CONTROL_PRESHUTDOWN:
            if not self._stop_requested.is_set():
                self._stop_at = self._clock()
                self._stop_requested.set()
                self._report(SERVICE_STOP_PENDING, wait_hint_ms=self._preshutdown_ms)
                self._wake.set()
            return NO_ERROR
        if control == SERVICE_CONTROL_INTERROGATE:
            return NO_ERROR
        return ERROR_CALL_NOT_IMPLEMENTED

    # ------------------------------------------------------------------ ServiceMain

    def _run_worker(self) -> None:
        try:
            self._rc = self._worker(self._on_started)
        except BaseException:  # noqa: BLE001 - any worker failure must still end in STOPPED
            _LOG.exception("qp-exec worker failed")
            self._rc = exitcodes.FAILED
        finally:
            self._done.set()
            self._wake.set()

    def _on_started(self) -> None:
        self._started.set()
        self._wake.set()

    def _shutdown_loop(self) -> None:
        while not self._done.is_set():
            self._wake.wait()
            self._wake.clear()
            if self._stop_requested.is_set():
                self.shutdown_calls += 1
                try:
                    self._shutdown()
                except Exception:
                    _LOG.exception("preshutdown: requesting the qp-exec shutdown failed")
                return

    def run(self) -> int:
        self._report(SERVICE_START_PENDING, wait_hint_ms=START_WAIT_HINT_MS)
        threading.Thread(target=self._run_worker, name="qp-winsvc-exec", daemon=True).start()
        while not (self._started.is_set() or self._done.is_set()):
            self._wake.wait(self._pump_s)
            self._wake.clear()
            if not (self._started.is_set() or self._done.is_set()):
                self._report(SERVICE_START_PENDING, wait_hint_ms=START_WAIT_HINT_MS)
        if not self._started.is_set():
            self._report(SERVICE_STOPPED, rc=self._rc)
            return self._rc
        if not self._done.is_set():
            self._report(SERVICE_RUNNING, controls=SERVICE_ACCEPT_PRESHUTDOWN)
            shutdown_thread = threading.Thread(target=self._shutdown_loop, name="qp-winsvc-shutdown", daemon=True)
            shutdown_thread.start()
            self._wake.set()  # a PRESHUTDOWN that raced the start is handled at once
            while not self._done.wait(self._pump_s):
                if self._stop_requested.is_set():
                    self._report(SERVICE_STOP_PENDING, wait_hint_ms=self._stop_wait_hint())
        self._report(SERVICE_STOPPED, rc=self._rc)
        return self._rc


# ---------------------------------------------------------------------- production wiring


def exec_worker(cfg: Any) -> Worker:
    """Run `qp exec run` in-process; `on_started` fires when the runtime is up."""

    def run(started: Callable[[], None]) -> int:
        from qp_cli.commands import exec as exec_commands

        return exec_commands.main_run(cfg, on_started=lambda _rt: started())

    return run


async def request_shutdown(cfg: Any) -> int:
    """The same audited qp-ctl `shutdown` as `qp down` / `qp admin shutdown`, with reason `os_preshutdown`."""
    from qp_cli.commands import admin
    from qp_cli.output import note
    from qp_contracts.ctl.actions import ShutdownParams

    sess, _status = await admin.open_session(cfg, None)
    if sess is None:
        note("preshutdown: qp-ctl is unreachable; qp-exec is not running or not answering")
        return exitcodes.UNREACHABLE
    try:
        req = admin.AdminRequest("shutdown", ShutdownParams(reason=SHUTDOWN_REASON), "GLOBAL")
        return await admin.write_action(sess, req)
    finally:
        await sess.close()


def exec_shutdown(cfg: Any) -> Callable[[], None]:
    def run() -> None:
        asyncio.run(request_shutdown(cfg))

    return run
