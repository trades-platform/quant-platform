"""Relay of the `data_maint` long operation between the journal and qp-data (doc/05 §2.8).

After a `data_maint` write commits (ACCEPTED), the relay sends the command to the qp-data instance it was pinned to,
then drives the operation from what qp-data answers: `maint_ack` -> RUNNING, `maint_result` -> SUCCEEDED or FAILED.
It ends the operation itself when no answer can arrive any more: the channel failed (`DATA_CHANNEL`), the process
exited (`DATA_RESTARTED`) or nothing came back in time (TIMED_OUT, with a best-effort cancel). Every ending is
audited and happens at most once; an answer arriving after the end is dropped. Nothing is ever resent.

Shutdown ends an active operation inside the `RUNNING -> DRAINING` transaction (`lifecycle.begin_shutdown`), so the
relay only stops its timer and asks qp-data to cancel. Maintenance never touches the strategy links: no
`feed_changed`, no GAP.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from typing import Literal, Protocol

from qp_contracts.ctl.actions import DataMaintParams
from qp_exec.app.seams import DataMaintPort, MaintOutcome
from qp_exec.ctl import TopicBus
from qp_exec.journal import Journal, audit, long_ops
from qp_exec.journal.audit import AuditOutcome, WriteRequest

DEFAULT_TIMEOUT_S = 180.0
FinishState = Literal["SUCCEEDED", "FAILED", "TIMED_OUT"]


class _Alerts(Protocol):
    def alert(
        self, severity: Literal["CRITICAL", "WARN", "INFO"], kind: str, summary: str, **fields: object
    ) -> bool: ...


@dataclass
class _Active:
    op_id: str
    feed_instance: str
    params: DataMaintParams
    timer: asyncio.Task[None] | None = None


class DataMaintRelay:
    def __init__(
        self,
        journal: Journal,
        bus: TopicBus,
        alerts: _Alerts,
        port: DataMaintPort,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self._journal = journal
        self._bus = bus
        self._alerts = alerts
        self._port = port
        self._timeout_s = timeout_s
        self._active: _Active | None = None
        port.set_handlers(self.on_ack, self.on_result, self.on_failure)

    @property
    def active_op_id(self) -> str | None:
        return None if self._active is None else self._active.op_id

    # ------------------------------------------------------------------ driven by the runtime

    def start(self, op_id: str, params: DataMaintParams) -> None:
        """A `data_maint` write committed: send it to the instance it was pinned to (never resent)."""
        self._release()
        self._active = _Active(op_id, params.feed_instance, params)
        if not self._port.submit(op_id, params.feed_instance, params):
            self._end(op_id, "FAILED", "DATA_CHANNEL")
            return
        self._active.timer = asyncio.get_running_loop().create_task(self._timeout(op_id))

    def on_data_exit(self) -> None:
        """The qp-data process exited: its writer is gone and no answer can arrive any more."""
        self._port.invalidate()
        if self._active is not None:
            self._end(self._active.op_id, "FAILED", "DATA_RESTARTED")

    def on_shutdown(self) -> None:
        """Draining began: the journal already ended the operation; stop waiting and ask qp-data to stop."""
        active = self._release()
        if active is not None:
            self._port.cancel(active.op_id)
            self._end(active.op_id, "FAILED", "SHUTDOWN")  # no-op when the shutdown transaction ended it

    def close(self) -> None:
        self._release()

    # ------------------------------------------------------------------ answers from the port

    def _current(self, op_id: str, feed_instance: str) -> bool:
        a = self._active
        return a is not None and a.op_id == op_id and a.feed_instance == feed_instance

    def on_ack(self, op_id: str, feed_instance: str) -> None:
        if not self._current(op_id, feed_instance):
            return
        with self._journal.transaction() as uow:
            op = long_ops.get(uow.conn, op_id)
            if op is None or op.state != "ACCEPTED":
                return
            long_ops.advance(uow, op_id, "DATA_RUNNING")
        self._bus.publish("operation_changed", (op_id,))

    def on_result(self, out: MaintOutcome) -> None:
        if not self._current(out.op_id, out.feed_instance):
            return  # late, foreign or already ended: dropped
        active = self._active
        assert active is not None  # noqa: S101 - checked by _current
        if out.state == "SUCCEEDED":
            self._end(out.op_id, "SUCCEEDED", out.summary)
        else:
            self._end(out.op_id, "FAILED", out.code or "E_INTERNAL")
        if out.conflicts > 0 and active.params.adjust_mode == "NONE":
            # FRONT_RATIO conflicts may only mean the vendor has not synced D's adjustment yet: UI only.
            self._alerts.alert(
                "WARN",
                "data_history_conflict",
                f"{active.params.symbol} {active.params.period}: {out.conflicts} day(s) revised upstream",
                symbol=active.params.symbol,
                period=active.params.period,
                conflicts=out.conflicts,
            )

    def on_failure(self, op_id: str, detail: str) -> None:
        """The stdin channel failed while sending `op_id` (instance mismatch, broken pipe, drain timeout)."""
        if self._active is not None and self._active.op_id == op_id:
            self._end(op_id, "FAILED", "DATA_CHANNEL")

    # ------------------------------------------------------------------ endings

    async def _timeout(self, op_id: str) -> None:
        await asyncio.sleep(self._timeout_s)
        if self._active is not None and self._active.op_id == op_id:
            self._active.timer = None
            self._port.cancel(op_id)
            self._end(op_id, "TIMED_OUT", None)

    def _release(self) -> _Active | None:
        active, self._active = self._active, None
        if active is not None and active.timer is not None and not active.timer.done():
            active.timer.cancel()
        return active

    def _end(self, op_id: str, state: FinishState, reason: str | None) -> None:
        if self._active is not None and self._active.op_id == op_id:
            current = asyncio.current_task()
            timer = self._active.timer
            self._active.timer = None
            if timer is not None and timer is not current:
                with contextlib.suppress(Exception):
                    timer.cancel()
            self._active = None
        with self._journal.transaction() as uow:
            op = long_ops.get(uow.conn, op_id)
            if op is None or op.state not in long_ops.ACTIVE_STATES:
                return
            req = WriteRequest(
                audit.system_key(uow.boot_seq, "op_finish", op_id),
                "data_maint_finish",
                op.scope_key,
                {"state": state, "reason": reason},
            )
            outcome = AuditOutcome("OK" if state == "SUCCEEDED" else reason or state, {"state": state}, op_id)
            audit_id = audit.append_system(uow.conn, req, outcome, uow.now_us)
            long_ops.finish(uow, op_id, state, reason, audit_id)
        self._bus.publish("operation_changed", (op_id,))
        self._bus.publish("module_changed", ("data",))
