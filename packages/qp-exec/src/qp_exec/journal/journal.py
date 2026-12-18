"""`Journal` facade: lock -> open -> verify (B5) -> cold start -> serve -> close -> unlock (doc/04 §1, §6)."""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from types import TracebackType

from qp_exec.journal import audit, lifecycle, long_ops, meta, pauses, schema, strategies
from qp_exec.journal.audit import WriteBody, WriteRequest, WriteResult
from qp_exec.journal.canonical import derived_id
from qp_exec.journal.db import (
    Clock,
    FaultHandler,
    GateListener,
    PostCommitErrorHandler,
    TxManager,
    UnitOfWork,
    open_reader,
    open_writer,
)
from qp_exec.journal.errors import (
    DatabaseUnavailableError,
    JournalError,
    JournalFaultError,
    LifecycleRejectedError,
    NotFoundError,
)
from qp_exec.journal.lifecycle import ColdStartReport, DrainCheck, DrainOutcome
from qp_exec.journal.lock import ExecDbLock
from qp_exec.journal.model import RUNNING, STOPPED_CLEAN, STOPPING, ExecDomain, JournalIdentity
from qp_exec.journal.pauses import PauseScope, PauseSpec
from qp_exec.journal.strategies import ActivationOutcome, ActivationRequest

WriteFn = Callable[[UnitOfWork], WriteBody]


def wall_clock_us() -> int:
    return time.time_ns() // 1000


def _ignore_fault(_exc: BaseException) -> None:
    return None


def initialize_database(db_path: Path, identity: JournalIdentity, trading_day: str) -> str:
    """Explicit one-time creation of a fresh v1 DB (never implicit on boot). Returns the new `db_id`."""
    db_id = identity.db_id or os.urandom(16).hex()
    with ExecDbLock.acquire(db_path):
        if db_path.exists():
            raise DatabaseUnavailableError(f"{db_path} already exists; refusing to re-initialise")
        conn = open_writer(db_path, create=True)
        try:
            schema.apply_ddl(conn)
            for key, value in meta.initial_rows(identity, db_id, trading_day).items():
                meta.put(conn, key, value)
            conn.execute("COMMIT")
            schema.verify_schema(conn)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
    return db_id


class Journal:
    """Single-writer handle; the lock is held from before open until after every connection is closed."""

    def __init__(self, lock: ExecDbLock, conn: sqlite3.Connection, tx: TxManager, db_path: Path, db_id: str) -> None:
        self._lock = lock
        self._conn: sqlite3.Connection | None = conn
        self._tx = tx
        self._db_path = db_path
        self._db_id = db_id
        self._readers: list[sqlite3.Connection] = []
        self._report: ColdStartReport | None = None

    # ------------------------------------------------------------------ open / close

    @classmethod
    def open(  # noqa: PLR0913 - keyword-only listeners and the optional pre-acquired lock
        cls,
        db_path: Path,
        identity: JournalIdentity,
        *,
        clock: Clock = wall_clock_us,
        on_fault: FaultHandler = _ignore_fault,
        on_gate_frozen: GateListener | None = None,
        on_post_commit_error: PostCommitErrorHandler | None = None,
        lock: ExecDbLock | None = None,
        boot_preflight: Callable[[sqlite3.Connection], None] | None = None,
    ) -> Journal:
        """Open the DB; `lock` may be pre-acquired by the caller (it is then owned by the journal).

        `boot_preflight` runs read-only on the writer connection after identity verification and before cold
        start; raising (e.g. `BootPreflightError`) closes the DB and releases the lock with `exec_meta` untouched.
        """
        lock = ExecDbLock.acquire(db_path) if lock is None else lock
        conn: sqlite3.Connection | None = None
        try:
            if not db_path.is_file():
                raise DatabaseUnavailableError(f"exec DB {db_path} is missing; never auto-create an empty DB")
            conn = open_writer(db_path)
            schema.verify_schema(conn)
            db_id = meta.verify_identity(conn, identity)
            if boot_preflight is not None:
                boot_preflight(conn)
                if conn.in_transaction:
                    raise RuntimeError("boot_preflight must not open a transaction")
            tx = TxManager(
                conn,
                clock,
                identity.domain,
                on_fault,
                on_gate_frozen=on_gate_frozen,
                on_post_commit_error=on_post_commit_error,
            )
            journal = cls(lock, conn, tx, db_path, db_id)
            journal._cold_start()
        except (sqlite3.Error, JournalFaultError) as exc:
            if conn is not None:
                conn.close()
            lock.release()
            raise DatabaseUnavailableError(f"exec DB {db_path} unusable: {exc}") from exc
        except BaseException:
            if conn is not None:
                conn.close()
            lock.release()
            raise
        return journal

    def _cold_start(self) -> None:
        with self._tx.transaction() as uow:
            report = lifecycle.cold_start(uow)
        self._tx.boot_seq = report.boot_seq
        self._report = report

    def close(self) -> None:
        for reader in self._readers:
            reader.close()
        self._readers.clear()
        conn, self._conn = self._conn, None
        try:
            if conn is not None:
                conn.close()
        finally:
            self._lock.release()

    def __enter__(self) -> Journal:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # ------------------------------------------------------------------ properties

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise JournalError("journal is closed")
        return self._conn

    @property
    def domain(self) -> ExecDomain:
        return self._tx.domain

    @property
    def boot_seq(self) -> int:
        return self._tx.boot_seq

    @property
    def db_id(self) -> str:
        return self._db_id

    @property
    def faulted(self) -> bool:
        return self._tx.faulted

    @property
    def cold_start_report(self) -> ColdStartReport:
        if self._report is None:
            raise JournalError("cold start has not run")
        return self._report

    def meta_snapshot(self) -> dict[str, str]:
        return meta.snapshot(self.conn)

    # ------------------------------------------------------------------ transactions

    def transaction(self) -> AbstractContextManager[UnitOfWork]:
        _ = self.conn
        self._lock.verify()
        return self._tx.transaction()

    def execute(self, req: WriteRequest, body: WriteFn) -> WriteResult:
        """Control-plane write: lifecycle gate -> request_key/D replay -> body -> audit -> finalize, one commit."""
        with self.transaction() as uow:
            lifecycle.assert_write_allowed(uow.conn, req)
            replay = audit.same_boot_replay(uow.conn, req, self.cold_start_report.audit_id)
            if replay is not None:
                return WriteResult(replay.audit_id, replay.result_code, replay.result, True)
            produced = body(uow)
            audit_id = audit.append(uow.conn, req, produced.outcome, uow.now_us)
            if produced.finalize is not None:
                produced.finalize(uow, audit_id)
        return WriteResult(audit_id, produced.outcome.result_code, dict(produced.outcome.result), False)

    def recheck(self, req: WriteRequest) -> audit.AuditRecord | None:
        """After an unconfirmed outcome: the same replay decision as `execute`, on an independent read connection.

        Same key + same `D` in this boot -> the committed record; same key + different `D` ->
        `IdempotencyConflictError`; earlier boot -> `CrossBootReplayError`; no row -> None.
        """
        with self.reader() as conn:
            return audit.same_boot_replay(conn, req, self.cold_start_report.audit_id)

    @property
    def post_commit_errors(self) -> int:
        return self._tx.post_commit_errors

    @contextmanager
    def reader(self, timeout_ms: int = 1000) -> Iterator[sqlite3.Connection]:
        """Independent `mode=ro` + `query_only=ON` connection for paged history queries."""
        conn = open_reader(self._db_path, timeout_ms=timeout_ms)
        self._readers.append(conn)
        try:
            yield conn
        finally:
            if conn in self._readers:
                self._readers.remove(conn)
            conn.close()

    def verify_gateway(self, hello_gateway_id: str) -> None:
        meta.verify_gateway(self.conn, hello_gateway_id)

    # ------------------------------------------------------------------ lifecycle convenience

    def shutdown(self, req: WriteRequest) -> WriteResult:
        return self.execute(req, lambda uow: lifecycle.begin_shutdown(uow, req))

    def shutdown_abort(self, req: WriteRequest) -> WriteResult:
        return self.execute(req, lambda uow: lifecycle.abort_shutdown(uow, req))

    def commit_drain(self, check: DrainCheck) -> DrainOutcome:
        with self.transaction() as uow:
            return lifecycle.commit_drain(uow, check)

    def finish_clean(self) -> int:
        with self.transaction() as uow:
            return lifecycle.finish_clean(uow)

    def shutdown_verify(self, req: WriteRequest, pause_id: str, pause_ver: int) -> WriteResult:
        return self.execute(req, lambda uow: lifecycle.shutdown_verify(uow, pause_id, pause_ver))

    def pause(self, req: WriteRequest, scope: PauseScope, reason: str) -> WriteResult:
        """`pause` (MANUAL): state-idempotent; an existing ACTIVE pause of the same scope is returned."""

        def body(uow: UnitOfWork) -> WriteBody:
            existing = pauses.find_active(uow.conn, scope, "MANUAL")
            if existing is not None:
                result: Mapping[str, object] = {"pause_id": existing.pause_id, "pause_ver": existing.pause_ver}
                return WriteBody(audit.AuditOutcome("ALREADY_PAUSED", result))
            spec = PauseSpec(scope, "MANUAL", reason, derived_id("pz", req.request_key))

            def finalize(u: UnitOfWork, audit_id: int) -> None:
                pauses.ensure_active(u, spec, audit_id)

            result = {"pause_id": spec.pause_id, "pause_ver": 1, "scope_key": scope.scope_key}
            return WriteBody(audit.AuditOutcome("OK", result, after_state={"state": "ACTIVE"}), finalize)

        return self.execute(req, body)

    def resume(self, req: WriteRequest, pause_id: str, pause_ver: int, require_kind: str) -> WriteResult:
        def body(uow: UnitOfWork) -> WriteBody:
            released = pauses.release(uow, pause_id, pause_ver, require_kind)
            return WriteBody(
                audit.AuditOutcome(
                    "OK",
                    {"pause_id": released.pause_id, "pause_ver": released.pause_ver, "state": released.state},
                    before_state={"pause_ver": pause_ver, "state": "ACTIVE"},
                    after_state={"pause_ver": released.pause_ver, "state": released.state},
                )
            )

        return self.execute(req, body)

    # ------------------------------------------------------------------ long operations / strat_switch

    def accept_long_op(self, req: WriteRequest, strategy_id: str | None, phase: str) -> WriteResult:
        """Long action acceptance: `ACCEPTED + operation_id`, E_BUSY if the strategy already has an active one."""
        operation_id = derived_id("op", req.request_key)
        spec = long_ops.LongOpSpec(operation_id, req.request_key, req.action, req.scope_key, phase, strategy_id)

        def body(uow: UnitOfWork) -> WriteBody:
            long_ops.ensure_not_busy(uow.conn, spec)

            def finalize(u: UnitOfWork, audit_id: int) -> None:
                long_ops.accept(u, spec, audit_id)

            outcome = audit.AuditOutcome("ACCEPTED", {"operation_id": operation_id}, operation_id=operation_id)
            return WriteBody(outcome, finalize)

        return self.execute(req, body)

    def activate_generation(self, operation_id: str, req: ActivationRequest) -> ActivationOutcome:
        """`strat_switch` activation commit: re-check + activate atomically, then finish the long operation."""
        with self.transaction() as uow:
            state = lifecycle.lifecycle_state(uow.conn)
            if state in (STOPPING, STOPPED_CLEAN):
                raise LifecycleRejectedError(f"{state}: activation commit rejected")
            if state == RUNNING:
                outcome = strategies.activate_generation(uow, req)
            else:
                outcome = ActivationOutcome(False, (f"lifecycle {state}: activation refused",))
            op = long_ops.get(uow.conn, operation_id)
            if op is None or op.strategy_id != req.strategy_id:
                raise NotFoundError(f"long operation {operation_id} for {req.strategy_id} not found")
            state, code = ("SUCCEEDED", "OK") if outcome.activated else ("FAILED", "E_CONFLICT")
            finish_req = WriteRequest(
                audit.system_key(uow.boot_seq, "op_finish", operation_id),
                f"{op.action}_finish",
                op.scope_key,
                {"target_generation": req.target_generation, "conflicts": list(outcome.conflicts)},
            )
            result: dict[str, object] = {"state": state, "conflicts": list(outcome.conflicts)}
            audit_id = audit.append_system(
                uow.conn, finish_req, audit.AuditOutcome(code, result, operation_id), uow.now_us
            )
            long_ops.finish(uow, operation_id, state, None if outcome.activated else "E_CONFLICT", audit_id)
        return outcome


__all__ = ["Journal", "JournalFaultError", "WriteFn", "initialize_database", "wall_clock_us"]
