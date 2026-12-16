"""Strategy long operations and child-instance lifecycle (doc/03 §8.2).

- `strat_start`  : SPAWN -> init/hello/welcome -> SUCCEEDED (TIMED_OUT if no welcome in time);
- `strat_stop`   : FENCE (seal lease, targets ABORTED{DISCONNECTED}, stop process) -> CANCEL (P1 per owned
                   order) -> VERIFY (broker-terminal, fills settled, reservations released) -> cleared=true;
- `strat_restart`: stop chain, then SPAWN only when VERIFY converged (else FAILED(NOT_CLEARED), stays STOPPED);
- `strat_switch` : FENCE/CANCEL/VERIFY if running, then the journal activation commit re-checks everything
                   atomically; a previously running strategy is respawned on the new generation.
A crash never auto-restarts: desired -> STOPPED(CRASHED(rc)), webhook, then CANCEL -> VERIFY.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from typing import Any, Literal

import msgspec

from qp_contracts.ctl.actions import StratSwitchParams
from qp_contracts.enums import AbortReason
from qp_exec.app.alerts import AlertDispatcher
from qp_exec.app.children import ChildExit, InstanceKey, StrategyChildren
from qp_exec.app.config import ExecRuntimeConfig
from qp_exec.app.pump import ActorHost
from qp_exec.ctl.topics import TopicBus
from qp_exec.journal import Journal, audit, lifecycle, long_ops, strategies
from qp_exec.journal.audit import AuditOutcome, WriteRequest
from qp_exec.journal.db import UnitOfWork
from qp_exec.journal.errors import JournalError
from qp_exec.journal.model import RUNNING
from qp_exec.journal.rows import as_str, fetch_one, scalar_int
from qp_exec.ledger import init_book_cash
from qp_exec.link.hub import LinkHub, LinkSessionInfo, SpawnRegistration

FinishState = Literal["SUCCEEDED", "FAILED", "TIMED_OUT"]


@dataclass(frozen=True, slots=True)
class OpsDeps:
    config: ExecRuntimeConfig
    journal: Journal
    hub: LinkHub
    hosts: Mapping[str, ActorHost]
    bus: TopicBus
    alerts: AlertDispatcher
    clock: Callable[[], int]


def abort_strategy_targets(uow: UnitOfWork, strategy_id: str, reason: AbortReason) -> int:
    cur = uow.conn.execute(
        "UPDATE strategy_targets SET state = 'ABORTED', abort_or_reject_code = ?, state_ver = state_ver + 1,"
        " updated_us = ? WHERE strategy_id = ? AND state IN ('ACCEPTED','WORKING')",
        (reason.value, uow.now_us, strategy_id),
    )
    uow.conn.execute(
        "UPDATE book_versions SET active_target_id = NULL, updated_us = ? WHERE strategy_id = ?",
        (uow.now_us, strategy_id),
    )
    return cur.rowcount


def strategy_blockers(journal: Journal, strategy_id: str) -> list[str]:
    """VERIFY predicate: no live/UNKNOWN orders, all fills settled, no pending cancels, no held reservations."""
    conn = journal.conn
    checks = (
        (
            "open orders",
            "SELECT COUNT(*) FROM outbound_orders WHERE strategy_id = ? AND is_closed = 0"
            " AND dispatch_state != 'ABORTED_BEFORE_SEND'",
        ),
        (
            "unsettled fills",
            "SELECT COUNT(*) FROM outbound_orders WHERE strategy_id = ? AND (settled_trade_qty != filled_qty"
            " OR settled_trade_amount_e4 != filled_amount_e4)",
        ),
        (
            "pending cancels",
            "SELECT COUNT(*) FROM outbound_cancels c JOIN outbound_orders o ON o.local_order_id = c.local_order_id"
            " WHERE o.strategy_id = ? AND c.state IN ('QUEUED','SENT','NOT_SENT_RETRY','UNKNOWN')",
        ),
        ("held reservations", "SELECT COUNT(*) FROM reservations WHERE strategy_id = ? AND state != 'RELEASED'"),
    )
    out: list[str] = []
    for label, sql in checks:
        n = scalar_int(conn, sql, (strategy_id,))
        if n:
            out.append(f"{label}={n}")
    return out


class StrategyOps:
    def __init__(self, deps: OpsDeps) -> None:
        self._d = deps
        self._children: StrategyChildren | None = None
        self._instances: dict[str, InstanceKey] = {}
        self._established: dict[str, asyncio.Event] = {}
        self._tasks: set[asyncio.Task[object]] = set()

    def bind(self, children: StrategyChildren) -> None:
        self._children = children

    @property
    def children(self) -> StrategyChildren:
        if self._children is None:
            raise RuntimeError("StrategyOps used before children were bound")
        return self._children

    def _spawn_task(self, coro: Coroutine[Any, Any, object]) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain_tasks(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        for t in list(self._tasks):
            with contextlib.suppress(BaseException):
                await t

    # ------------------------------------------------------------------ journal helpers

    def _advance(self, op_id: str, phase: str) -> None:
        with self._d.journal.transaction() as uow:
            long_ops.advance(uow, op_id, phase)
        self._d.bus.publish("operation_changed", (op_id,))

    def finish(self, op_id: str, state: FinishState, reason: str | None = None) -> None:
        with self._d.journal.transaction() as uow:
            op = long_ops.get(uow.conn, op_id)
            if op is None or op.state not in long_ops.ACTIVE_STATES:
                return
            req = WriteRequest(
                audit.system_key(uow.boot_seq, "op_finish", op_id),
                f"{op.action}_finish",
                op.scope_key,
                {"state": state, "reason": reason},
            )
            outcome = AuditOutcome("OK" if state == "SUCCEEDED" else reason or state, {"state": state}, op_id)
            audit_id = audit.append_system(uow.conn, req, outcome, uow.now_us)
            long_ops.finish(uow, op_id, state, reason, audit_id)
        self._d.bus.publish("operation_changed", (op_id,))
        self._d.bus.publish("strategy_changed", (op_id,))

    def _set_stopped(self, strategy_id: str, reason: str) -> None:
        with self._d.journal.transaction() as uow:
            row = strategies.get_strategy(uow.conn, strategy_id)
            if row is not None and row.desired_state == "RUNNING":
                strategies.set_desired(uow, strategy_id, "STOPPED", row.desired_ver, reason[:64])

    def _abort_targets(self, strategy_id: str, reason: AbortReason) -> None:
        with self._d.journal.transaction() as uow:
            abort_strategy_targets(uow, strategy_id, reason)

    def _cleanup(self, strategy_id: str, book_id: str | None = None) -> int:
        return sum(h.enqueue_cleanup(1, strategy_id, book_id) for h in self._d.hosts.values())

    async def verify_cleared(self, strategy_id: str, timeout_ms: int | None = None) -> bool:
        timing = self._d.config.timing
        deadline = self._d.clock() + (timing.verify_timeout_ms if timeout_ms is None else timeout_ms) * 1000
        while True:
            self._cleanup(strategy_id)
            if not strategy_blockers(self._d.journal, strategy_id):
                with self._d.journal.transaction() as uow:
                    strategies.mark_cleared(uow, strategy_id, True)
                return True
            if self._d.clock() >= deadline:
                with self._d.journal.transaction() as uow:
                    strategies.mark_cleared(uow, strategy_id, False)
                return False
            await asyncio.sleep(timing.drain_poll_ms / 1000)

    # ------------------------------------------------------------------ spawning

    def registration(self, strategy_id: str, run_id: str) -> SpawnRegistration:
        conn = self._d.journal.conn
        gen = strategies.active_generation(conn, strategy_id)
        if gen is None:
            raise JournalError(f"strategy {strategy_id} has no active generation")
        row = fetch_one(
            conn,
            "SELECT g.entry_point, g.params_hash, g.spec_hash, b.body FROM strategy_generations g"
            " JOIN config_blobs b ON b.kind = 'PARAMS' AND b.sha256 = g.params_hash"
            " WHERE g.strategy_id = ? AND g.generation = ?",
            (strategy_id, gen),
        )
        if row is None:
            raise JournalError(f"generation {strategy_id}/{gen} incomplete")
        book = strategies.book_config_for(conn, strategy_id, gen).book_id
        return SpawnRegistration(
            boot_seq=self._d.journal.boot_seq,
            strategy_id=strategy_id,
            book=book,
            generation=gen,
            run_id=run_id,
            entry_point=as_str(row[0]),
            params_canonical=as_str(row[3]),
            params_hash=as_str(row[1]),
            spec_hash=as_str(row[2]),
        )

    async def spawn_and_wait(self, strategy_id: str) -> FinishState:
        children = self.children
        reg = self.registration(strategy_id, children.next_run_id())
        ev = asyncio.Event()
        self._established[reg.run_id] = ev
        try:
            key = await children.spawn(reg)
        except (OSError, RuntimeError):
            self._established.pop(reg.run_id, None)
            return "FAILED"
        self._instances[strategy_id] = key
        try:
            await asyncio.wait_for(ev.wait(), timeout=self._d.config.timing.spawn_timeout_ms / 1000)
        except TimeoutError:
            await children.terminate(strategy_id, "spawn timeout")
            return "TIMED_OUT"
        finally:
            self._established.pop(reg.run_id, None)
        return "SUCCEEDED" if self._instances.get(strategy_id) == key else "FAILED"

    # ------------------------------------------------------------------ link / child callbacks

    def on_established(self, info: LinkSessionInfo) -> None:
        self.children.mark_live(info.strategy_id, info.run_id)
        ev = self._established.get(info.run_id)
        if ev is not None:
            ev.set()
        self._d.bus.publish("strategy_changed", (f"STRATEGY:{info.strategy_id}",))

    async def on_disconnect(self, info: LinkSessionInfo) -> None:
        """Strategy-host link lost: targets ABORTED{DISCONNECTED} and P1-cancel the strategy's orders.

        doc/03 §3.1 gate 3.
        """
        self._abort_targets(info.strategy_id, AbortReason.DISCONNECTED)
        self._cleanup(info.strategy_id)
        self._d.bus.publish("strategy_changed", (f"STRATEGY:{info.strategy_id}",))

    async def on_child_exit(self, ex: ChildExit) -> None:
        sid = ex.key.strategy_id
        if self._instances.get(sid) != ex.key:
            return
        del self._instances[sid]
        self._d.bus.publish("strategy_changed", (f"STRATEGY:{sid}",))
        if ex.expected:
            return
        rc = "none" if ex.returncode is None else str(ex.returncode)
        reason = f"CRASHED({rc})"
        with self._d.journal.transaction() as uow:
            row = strategies.get_strategy(uow.conn, sid)
            if row is not None and row.desired_state == "RUNNING":
                strategies.set_desired(uow, sid, "STOPPED", row.desired_ver, reason)
            strategies.mark_cleared(uow, sid, False)
            abort_strategy_targets(uow, sid, AbortReason.DISCONNECTED)
            req = WriteRequest(
                audit.system_key(uow.boot_seq, "strategy_crashed", sid, ex.key.run_id),
                "strategy_crashed",
                f"STRATEGY:{sid}",
                {"run_id": ex.key.run_id, "returncode": rc, "link_code": ex.link_code.value},
            )
            audit.append_system(uow.conn, req, AuditOutcome(reason, {"run_id": ex.key.run_id}), uow.now_us)
        self._d.alerts.alert("CRITICAL", "strategy_crashed", f"{sid} {reason}", strategy_id=sid, run_id=ex.key.run_id)
        self._spawn_task(self.verify_cleared(sid))

    def seed_book_cash(self, strategy_id: str, generation: int) -> None:
        """Activation creates the per-account book cash rows (budget = route `allocation_e4`) if missing."""
        cfg = strategies.book_config_for(self._d.journal.conn, strategy_id, generation)
        with self._d.journal.transaction() as uow:
            for route in cfg.routes:
                init_book_cash(uow, route.account_id, strategy_id, cfg.book_id, route.allocation_e4)

    # ------------------------------------------------------------------ long operations

    def launch(self, action: str, params: msgspec.Struct, operation_id: str) -> None:
        sid = getattr(params, "strategy_id", None)
        if not isinstance(sid, str):
            return
        self._spawn_task(self._run(action, sid, params, operation_id))

    async def _run(self, action: str, sid: str, params: msgspec.Struct, op_id: str) -> None:
        try:
            if action == "strat_start":
                await self._start(op_id, sid)
            elif action == "strat_stop":
                await self._stop(op_id, sid, respawn=False)
            elif action == "strat_restart":
                await self._stop(op_id, sid, respawn=True)
            elif action == "strat_switch" and isinstance(params, StratSwitchParams):
                await self._switch(op_id, sid, params)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            with contextlib.suppress(Exception):
                self.finish(op_id, "FAILED", f"INTERNAL:{type(exc).__name__}"[:64])

    async def _start(self, op_id: str, sid: str) -> None:
        self._advance(op_id, "SPAWN")
        if self.children.current(sid) is not None:
            self.finish(op_id, "SUCCEEDED", "ALREADY_RUNNING")
            return
        if not self.children.has_launcher:
            self._set_stopped(sid, "NO_LAUNCHER")
            self.finish(op_id, "FAILED", "NO_LAUNCHER")
            return
        state = await self.spawn_and_wait(sid)
        if state != "SUCCEEDED":
            self._set_stopped(sid, f"START_{state}")
        self.finish(op_id, state, None if state == "SUCCEEDED" else f"SPAWN_{state}")

    async def _fence_cancel_verify(self, op_id: str, sid: str, reason: AbortReason) -> bool:
        self._advance(op_id, "FENCE")
        self._abort_targets(sid, reason)
        self._d.hub.fence(sid)
        await self.children.terminate(sid, "fenced")
        self._instances.pop(sid, None)
        self._advance(op_id, "CANCEL")
        self._cleanup(sid)
        self._advance(op_id, "VERIFY")
        return await self.verify_cleared(sid)

    async def _stop(self, op_id: str, sid: str, *, respawn: bool) -> None:
        cleared = await self._fence_cancel_verify(op_id, sid, AbortReason.DISCONNECTED)
        if not cleared:
            if respawn:
                self._set_stopped(sid, "NOT_CLEARED")
            self.finish(op_id, "FAILED", "NOT_CLEARED")
            return
        if not respawn:
            self.finish(op_id, "SUCCEEDED")
            return
        self._advance(op_id, "SPAWN")
        state = await self.spawn_and_wait(sid)
        if state != "SUCCEEDED":
            self._set_stopped(sid, f"START_{state}")
        self.finish(op_id, state, None if state == "SUCCEEDED" else f"SPAWN_{state}")

    def _activate(self, sid: str, p: StratSwitchParams) -> strategies.ActivationOutcome:
        """Activation commit (re-checks inside one transaction) without finishing the long operation yet."""
        caps = {a.account_id: a.capital_cap_e4 for a in self._d.config.accounts}
        req = strategies.ActivationRequest(
            sid, p.target_generation, p.expected_active_generation, p.expected_book_ver, caps
        )
        with self._d.journal.transaction() as uow:
            state = lifecycle.lifecycle_state(uow.conn)
            if state != RUNNING:
                return strategies.ActivationOutcome(False, (f"lifecycle {state}: activation refused",))
            return strategies.activate_generation(uow, req)

    async def _switch(self, op_id: str, sid: str, p: StratSwitchParams) -> None:
        """FENCE/CANCEL/VERIFY old-generation orders (running or not), activate, then respawn if it was running."""
        was_running = self.children.current(sid) is not None
        if not await self._fence_cancel_verify(op_id, sid, AbortReason.FENCED):
            if was_running:
                self._set_stopped(sid, "NOT_CLEARED")
            self.finish(op_id, "FAILED", "NOT_CLEARED")
            return
        self._advance(op_id, "ACTIVATE")
        outcome = self._activate(sid, p)
        if not outcome.activated:
            if was_running:
                self._set_stopped(sid, "SWITCH_CONFLICT")
            self.finish(op_id, "FAILED", "E_CONFLICT")
            return
        self.seed_book_cash(sid, p.target_generation)
        self._d.bus.publish("strategy_changed", (f"STRATEGY:{sid}",))
        if not was_running:
            self.finish(op_id, "SUCCEEDED")
            return
        if not self.children.has_launcher:
            self._set_stopped(sid, "NO_LAUNCHER")
            self.finish(op_id, "FAILED", "NO_LAUNCHER")
            return
        self._advance(op_id, "SPAWN")
        state = await self.spawn_and_wait(sid)
        if state != "SUCCEEDED":
            self._set_stopped(sid, f"START_{state}")
        self.finish(op_id, state, None if state == "SUCCEEDED" else f"SPAWN_{state}")
