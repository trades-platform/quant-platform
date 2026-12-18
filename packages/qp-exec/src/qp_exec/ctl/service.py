"""qp-ctl/1 request handling: read views, watch-free reads and the serial write pipeline (doc/02 §9, doc/04 §6).

Write pipeline (one request at a time, under the server's write lock):
ctx check (already done by `CtlServerConn`) -> lifecycle gate -> `audit_log.request_key` replay with the CTL
digest `D` (`ValidatedCtlRequest.digest`, stored verbatim with its canonical envelope) -> scope / kind / version
checks against the real rows -> one atomic transaction `audit_log + business rows (+ long_operations)` ->
post-commit hooks (long-operation orchestration, cancels) and watch-topic invalidation.

A typed journal rejection means "not executed". Any other failure leaves the commit unconfirmed: the outcome is
re-derived with the very same replay decision on a read-only connection (same key + same D in this boot -> the
first result; same key + different D -> E_CONFLICT; otherwise E_INTERNAL = result unknown).
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, TypeVar

import msgspec

from qp_contracts.canonical import full_to_builtins
from qp_contracts.ctl.actions import (
    AccountGatesResult,
    AccountOptParams,
    AccountReqParams,
    ActivityParams,
    AuditReceiptParams,
    AuditTailParams,
    BarrierCloseParams,
    ConfigBlobParams,
    CtlTopic,
    DataMaintParams,
    DataRestartParams,
    DataSubscribersParams,
    EnvRefsParams,
    FreezeParams,
    OperationQueryParams,
    OperationsParams,
    PauseParams,
    PingResult,
    ResumeParams,
    ResumePreviewParams,
    ShutdownAbortParams,
    ShutdownParams,
    ShutdownVerifyParams,
    StratDeployParams,
    StrategyGenerationsParams,
    StrategyOptParams,
    StratStartParams,
    StratStopParams,
    StratSwitchParams,
    StratValidateParams,
    StratValidateResult,
    TargetDetailParams,
    WithdrawParams,
)
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.ctl.messages import CTL_CAPABILITIES
from qp_contracts.ctl.scope import Scope
from qp_contracts.ctl.server import ValidatedCtlRequest
from qp_contracts.enums import AccountType, FreezeReason, PauseKind, Readiness
from qp_contracts.model.ctl_views import (
    DataSubscriberView,
    Evidence,
    FreezeAck,
    FreezeScope,
    PlatformConfigView,
    QueueDepthView,
    RiskQueuesView,
    RuntimeInfoView,
    StrategySessionsView,
)
from qp_contracts.model.target import BookConfig
from qp_contracts.money import E8
from qp_exec.ctl import preview, receipts, views
from qp_exec.ctl.errors import CtlError, is_typed_rejection, map_exception
from qp_exec.ctl.preview import LiveFacts
from qp_exec.ctl.topics import TopicBus
from qp_exec.journal import Journal, audit, barriers, lifecycle, long_ops, pauses, strategies
from qp_exec.journal.audit import AuditOutcome, WriteBody, WriteRequest, WriteResult
from qp_exec.journal.canonical import canonical_json, derived_id, sha256_hex
from qp_exec.journal.db import UnitOfWork
from qp_exec.journal.errors import (
    ConflictError,
    CrossBootReplayError,
    IdempotencyConflictError,
    NotFoundError,
    StaleVersionError,
)
from qp_exec.journal.pauses import PauseScope, PauseSpec
from qp_exec.journal.rows import as_int, as_str, fetch_all, fetch_one, scalar_int

T = TypeVar("T")
S = TypeVar("S", bound=msgspec.Struct)
DbReader = Callable[[sqlite3.Connection], msgspec.Struct]
WriteHandler = Callable[[ValidatedCtlRequest, str], WriteResult]
Caps = frozenset[str]

# Every capability token this qp-exec build implements (and therefore offers in `welcome`).
CTL_SERVER_CAPABILITIES: tuple[str, ...] = tuple(sorted(CTL_CAPABILITIES))
LONG_SCOPE_MAX = 64
MONITOR_OS_USER = "system:qpm"
_LONG_SCOPE_READS = frozenset(
    {"risk_and_queues", "audit_tail", "operation", "operations", "resume_preview", "audit_receipt"}
)

STRATEGY_LONG_ACTIONS = frozenset({"strat_start", "strat_stop", "strat_restart", "strat_switch"})
_WRITE_TOPICS: Mapping[str, tuple[CtlTopic, ...]] = {
    "pause": ("pause_changed", "gate_changed"),
    "resume": ("pause_changed", "gate_changed"),
    "freeze": ("barrier_updated", "gate_changed"),
    "barrier_close": ("barrier_updated", "gate_changed"),
    "unfreeze": ("barrier_updated", "gate_changed"),
    "shutdown": ("lifecycle_changed", "pause_changed", "operation_changed"),
    "shutdown_abort": ("lifecycle_changed", "operation_changed"),
    "shutdown_verify": ("pause_changed",),
    "strat_deploy": ("strategy_changed",),
    "strat_start": ("strategy_changed", "operation_changed"),
    "strat_stop": ("strategy_changed", "operation_changed"),
    "strat_restart": ("strategy_changed", "operation_changed"),
    "strat_switch": ("strategy_changed", "operation_changed"),
    "withdraw": ("strategy_changed",),
    "data_restart": ("module_changed",),
    "data_maint": ("module_changed", "operation_changed"),
}


@dataclass(frozen=True, slots=True)
class AccountInfo:
    account_id: str
    account_type: AccountType
    readiness: Readiness
    actor_ready: bool


@dataclass(frozen=True, slots=True)
class CommittedWrite:
    """Handed to `RuntimeHooks.after_write` once a *new* (non-replayed) write committed."""

    action: str
    scope: Scope
    params: msgspec.Struct
    result: WriteResult


class RuntimeHooks(Protocol):
    """Live runtime facts and post-commit side effects provided by the qp-exec app (`qp_exec.app`)."""

    def runtime_info(self) -> RuntimeInfoView: ...

    def accounts(self) -> Sequence[AccountInfo]: ...

    def queues(self) -> tuple[QueueDepthView, ...]: ...

    def fee_overflow_accounts(self) -> tuple[str, ...]: ...

    def strategy_sessions(self) -> StrategySessionsView: ...

    def platform_config(self) -> PlatformConfigView: ...

    def live_view(self, account_id: str) -> barriers.LiveView: ...

    def strategy_run_id(self, strategy_id: str) -> str | None: ...

    def data_run_id(self) -> str | None: ...

    def data_feed_instance(self) -> str | None:
        """The DataFeed instance of the supervised qp-data while it is LIVE (None otherwise)."""
        ...

    def data_maint_ops(self) -> tuple[str, ...]:
        """Maintenance ops the live qp-data instance declared on its latest health frame."""
        ...

    def after_write(self, committed: CommittedWrite) -> None: ...

    async def broker_quiet_blockers(self) -> list[str]: ...

    def live_facts(self) -> LiveFacts: ...

    def data_subscribers(self) -> tuple[DataSubscriberView, ...]: ...


def _pause_scope(scope: Scope) -> PauseScope:
    if scope.kind == "GLOBAL":
        return PauseScope.global_()
    if scope.kind == "ACCOUNT" and scope.account_id is not None:
        return PauseScope.account(scope.account_id)
    if scope.kind == "STRATEGY" and scope.strategy_id is not None:
        return PauseScope.strategy(scope.strategy_id)
    if scope.kind == "BOOK" and scope.strategy_id is not None and scope.book is not None:
        return PauseScope.book(scope.strategy_id, scope.book)
    raise CtlError(CtlCode.E_SCOPE, "scope_key", "pauses do not apply to SYMBOL scope")


def book_config_body(cfg: BookConfig) -> str:
    """Canonical BOOK_CONFIG blob body (complete form, journal canonical JSON); `book_cfg_hash = sha256(body)`."""
    return canonical_json(full_to_builtins(cfg))


def validate_deploy(params_canonical: str, book_config: BookConfig, known: set[str]) -> tuple[list[str], str, str]:
    """Pure registration checks shared by `strat_validate` and `strat_deploy`; returns (errors, p_hash, b_hash)."""
    errors: list[str] = []
    try:
        if canonical_json(json.loads(params_canonical)) != params_canonical:
            errors.append("params_canonical: not canonical JSON")
    except (ValueError, TypeError):
        errors.append("params_canonical: not JSON")
    body = book_config_body(book_config)
    routes = book_config.routes
    if not routes:
        errors.append("book_config.routes: empty")
    if sum(r.share_e8 for r in routes) != E8:
        errors.append("book_config.routes: share_e8 must sum to 1e8")
    if len({r.account_id for r in routes}) != len(routes):
        errors.append("book_config.routes: duplicate account")
    errors += [f"book_config.routes: unknown account {r.account_id}" for r in routes if r.account_id not in known]
    if book_config.exec_default.name not in book_config.exec_allowed:
        errors.append("book_config.exec_default: profile not in exec_allowed")
    return errors, sha256_hex(params_canonical), sha256_hex(body)


class CtlService:
    """Executes validated qp-ctl/1 requests against the journal and the live runtime hooks."""

    def __init__(
        self,
        journal: Journal,
        hooks: RuntimeHooks,
        bus: TopicBus,
        *,
        clock: Callable[[], int],
        reader_timeout_ms: int = 2000,
    ) -> None:
        self._journal = journal
        self._hooks = hooks
        self._bus = bus
        self._clock = clock
        self._reader_timeout_ms = reader_timeout_ms
        self.hook_errors = 0
        self._live_reads = self._live_read_table()
        self._db_reads = self._db_read_table()
        self._writes = self._write_table()

    @property
    def bus(self) -> TopicBus:
        return self._bus

    # ------------------------------------------------------------------ entry points

    async def handle_read(self, req: ValidatedCtlRequest, caps: Caps = frozenset()) -> msgspec.Struct:
        try:
            result = await self._read(req, caps)
        except Exception as exc:
            raise map_exception(exc) from exc
        if "long_scope" not in caps and req.action in _LONG_SCOPE_READS and _has_long_scope(result):
            raise CtlError(CtlCode.E_UNSUPPORTED, "scope_key", reason="NEEDS_LONG_SCOPE")
        return result

    async def handle_write(self, req: ValidatedCtlRequest, client: str, caps: Caps = frozenset()) -> msgspec.Struct:
        """Run one write on the writer connection; callers serialise via the server write lock."""
        if client.startswith("qp-web") and not req.spec.web_allowed:
            raise CtlError(CtlCode.E_UNSUPPORTED, "action", "CLI-only action")
        if req.request_key is None or req.request_key.startswith(audit.SYSTEM_KEY_PREFIX):
            raise CtlError(CtlCode.E_INVALID_PARAMS, "request_key")
        try:
            await self._pre_write(req, client)
        except Exception as exc:  # evidence gathering runs before the journal: nothing can have committed
            raise map_exception(exc) from exc
        try:
            wres = self._write(req, client)
        except Exception as exc:
            if is_typed_rejection(exc):
                raise map_exception(exc) from exc
            wres = self._recheck(req, client)
        result = receipts.project_result(req.action, wres.result, wres.audit_id)
        if not wres.replayed:
            self._published(req.action, req.scope_key)
            try:
                self._hooks.after_write(CommittedWrite(req.action, req.scope, req.params, wres))
            except Exception:  # the write is committed and audited; side-effect failures surface via module_changed
                self.hook_errors += 1
                self._bus.publish("module_changed", ("ctl.after_write",))
        return result

    def _published(self, action: str, scope_key: str) -> None:
        for topic in (*_WRITE_TOPICS.get(action, ()), "audit_appended"):
            self._bus.publish(topic, (scope_key,))

    def _recheck(self, req: ValidatedCtlRequest, client: str) -> WriteResult:
        """Commit state unconfirmed: re-run the replay decision read-only (never re-execute, never guess)."""
        try:
            record = self._journal.recheck(self._write_request(req, client))
        except (IdempotencyConflictError, CrossBootReplayError) as exc:
            raise map_exception(exc) from exc
        except Exception as exc:
            raise CtlError(CtlCode.E_INTERNAL, None, "outcome unknown", reason="RESULT_UNKNOWN") from exc
        if record is None:
            raise CtlError(CtlCode.E_INTERNAL, None, "outcome unknown", reason="RESULT_UNKNOWN")
        return WriteResult(record.audit_id, record.result_code, record.result, True)

    def on_post_commit_error(self, exc: BaseException) -> None:
        """`TxManager` hook: a committed write's `after_commit` callback failed (reported, never re-raised)."""
        self.hook_errors += 1
        self._bus.publish("module_changed", (f"journal.after_commit:{type(exc).__name__}"[:64],))

    async def _pre_write(self, req: ValidatedCtlRequest, client: str) -> None:
        """Broker evidence that needs I/O, gathered after the lifecycle gate and replay lookup (doc/02 §9.1).

        `shutdown_verify`: two quiet paginated broker double scans on a live session; a replay of an already
        committed request skips the scan and returns the first result.
        """
        if req.action != "shutdown_verify":
            return
        wr = self._write_request(req, client)
        lifecycle.assert_write_allowed(self._journal.conn, wr)
        if audit.lookup(self._journal.conn, wr.request_key) is not None:
            return
        blockers = await self._hooks.broker_quiet_blockers()
        if blockers:
            raise CtlError(CtlCode.E_CONFLICT, "broker_scan", "; ".join(blockers)[:256])

    # ------------------------------------------------------------------ reads

    async def _in_reader(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        def run() -> T:
            with self._journal.reader(timeout_ms=self._reader_timeout_ms) as conn:
                return fn(conn)

        return await asyncio.wait_for(asyncio.to_thread(run), timeout=self._reader_timeout_ms / 1000 + 1)

    async def _read(self, req: ValidatedCtlRequest, caps: Caps) -> msgspec.Struct:
        if req.action == "open_intents":
            bounded = "bounded_intents" in caps
            return await self._in_reader(self._account_reader(req.params, views.open_intents, bounded=bounded))
        if req.action == "resume_preview":
            return await self._preview(_as(req.params, ResumePreviewParams))
        if req.action == "audit_receipt":
            return await self._receipt(_as(req.params, AuditReceiptParams))
        live = self._live_reads.get(req.action)
        if live is not None:
            return live(req.params)
        db = self._db_reads.get(req.action)
        if db is not None:
            builder = db(req.params)
            return await self._in_reader(builder)
        raise CtlError(CtlCode.E_UNSUPPORTED, "action", f"view {req.action!r} is not served by this build")

    def _live_read_table(self) -> dict[str, Callable[[msgspec.Struct], msgspec.Struct]]:
        return {
            "ping": lambda _p: PingResult(server_us=self._clock(), boot_seq=self._journal.boot_seq),
            "runtime_info": lambda _p: self._hooks.runtime_info(),
            "strategy_sessions": lambda _p: self._hooks.strategy_sessions(),
            "platform_config": lambda _p: self._hooks.platform_config(),
            "strat_validate": lambda p: self._validate(_as(p, StratValidateParams)),
            "data_subscribers": lambda p: self._subscribers(_as(p, DataSubscribersParams)),
        }

    def _db_read_table(self) -> dict[str, Callable[[msgspec.Struct], DbReader]]:
        domain = self._journal.domain
        return {
            "account_gates": lambda p: self._gates_reader(_as(p, AccountOptParams)),
            "barriers": lambda _p: lambda c: views.barriers_view(c, domain),
            "risk_and_queues": lambda _p: self._risk_reader(),
            "audit_tail": lambda p: lambda c: views.audit_tail(c, _as(p, AuditTailParams)),
            "operation": lambda p: lambda c: views.operation(c, _as(p, OperationQueryParams)),
            "operations": lambda p: lambda c: views.operations(c, active_only=_as(p, OperationsParams).active_only),
            "strategy_catalog": lambda p: lambda c: views.strategy_catalog(c, _as(p, StrategyOptParams).strategy_id),
            "strategy_generations": lambda p: self._generations_reader(_as(p, StrategyGenerationsParams)),
            "book_ledger": lambda p: self._account_reader(p, views.book_ledger),
            "ledger_detail": lambda p: lambda c: views.ledger_detail(c, _as(p, StrategyOptParams).strategy_id),
            "baselines": lambda _p: views.baselines,
            "target_detail": lambda p: lambda c: views.target_detail(c, _as(p, TargetDetailParams)),
            "activity": lambda p: lambda c: views.activity(c, _as(p, ActivityParams)),
            "env_refs": lambda p: lambda c: views.env_refs(c, _as(p, EnvRefsParams).env_id),
            "config_blob": lambda p: (
                lambda c: views.config_blob(c, _as(p, ConfigBlobParams).kind, _as(p, ConfigBlobParams).sha256)
            ),
        }

    def _gates_reader(self, p: AccountOptParams) -> DbReader:
        infos = [i for i in self._hooks.accounts() if p.account_id is None or i.account_id == p.account_id]
        if p.account_id is not None and not infos:
            raise CtlError(CtlCode.E_NOT_FOUND, "account_id")
        return lambda c: AccountGatesResult(
            items=tuple(
                views.account_gate_view(c, i.account_id, i.account_type, i.readiness, i.actor_ready) for i in infos
            )
        )

    def _account_reader(
        self, p: msgspec.Struct, fn: Callable[..., msgspec.Struct], **kwargs: object
    ) -> Callable[[sqlite3.Connection], msgspec.Struct]:
        account_id = _as(p, AccountReqParams).account_id
        if account_id not in {i.account_id for i in self._hooks.accounts()}:
            raise CtlError(CtlCode.E_NOT_FOUND, "account_id")
        return lambda c: fn(c, account_id, **kwargs)

    def _subscribers(self, p: DataSubscribersParams) -> msgspec.Struct:
        return views.data_subscribers(self._hooks.data_subscribers(), after=p.after, limit=p.limit)

    async def _preview(self, p: ResumePreviewParams) -> msgspec.Struct:
        """Live facts sampled on the loop, then every DB fact from one read transaction (one observation point)."""
        live = self._hooks.live_facts()
        now = self._clock()

        def build(conn: sqlite3.Connection) -> msgspec.Struct:
            conn.execute("BEGIN")
            try:
                state = lifecycle.lifecycle_state(conn)
                return preview.resume_preview(conn, p, live, now_us=now, lifecycle_state=state)
            finally:
                conn.execute("ROLLBACK")

        return await self._in_reader(build)

    async def _receipt(self, p: AuditReceiptParams) -> msgspec.Struct:
        boot, boot_audit, now = self._journal.boot_seq, self._journal.cold_start_report.audit_id, self._clock()
        return await self._in_reader(
            lambda c: receipts.audit_receipt(c, p.request_key, boot_seq=boot, boot_audit_id=boot_audit, now_us=now)
        )

    def _risk_reader(self) -> DbReader:
        queues, fee = self._hooks.queues(), self._hooks.fee_overflow_accounts()
        return lambda c: RiskQueuesView(pauses=views.pause_rows(c), fee_overflow_accounts=fee, queues=queues)

    def _generations_reader(self, p: StrategyGenerationsParams) -> DbReader:
        return lambda c: views.strategy_generations(c, p.strategy_id, p.before, p.limit)

    def _validate(self, p: StratValidateParams) -> StratValidateResult:
        known = {i.account_id for i in self._hooks.accounts()}
        errors, p_hash, b_hash = validate_deploy(p.params_canonical, p.book_config, known)
        if p.spec.book_cfg_hash != b_hash:
            errors.append("spec.book_cfg_hash: does not match canonical book_config")
        if p.spec.params_hash != p_hash:
            errors.append("spec.params_hash: does not match params_canonical")
        return StratValidateResult(valid=not errors, config_sha256=b_hash, errors=tuple(errors))

    # ------------------------------------------------------------------ writes

    def _write_request(self, req: ValidatedCtlRequest, client: str, *, target_ref: str = "") -> WriteRequest:
        """The audited request: the CTL canonical envelope and its digest are the replay identity (`D`)."""
        if req.request_key is None:
            raise CtlError(CtlCode.E_INVALID_PARAMS, "request_key")
        canonical = req.params_canonical.decode("utf-8")
        params = json.loads(canonical)["params"]
        evidence = params.get("evidence") if isinstance(params, dict) else None
        ev_sha = evidence.get("content_sha256") if isinstance(evidence, dict) else None
        return WriteRequest(
            request_key=req.request_key,
            action=req.action,
            scope_key=req.scope_key,
            params=params,
            target_ref=target_ref,
            evidence_sha256=ev_sha if isinstance(ev_sha, str) else None,
            os_user=f"ctl:{client}"[:64],
            peer_pid=0,
            ctl_canonical=canonical,
            ctl_digest=req.digest,
        )

    def _write(self, req: ValidatedCtlRequest, client: str) -> WriteResult:
        handler = self._writes.get(req.action)
        if handler is None:
            raise CtlError(CtlCode.E_UNSUPPORTED, "action")
        return handler(req, client)

    def _write_table(self) -> dict[str, WriteHandler]:
        table: dict[str, WriteHandler] = {
            "pause": self._w_pause,
            "resume": self._w_resume,
            "shutdown": self._w_shutdown,
            "shutdown_abort": self._w_shutdown_abort,
            "shutdown_verify": self._w_shutdown_verify,
            "freeze": self._w_freeze,
            "barrier_close": self._w_barrier_close,
            "unfreeze": self._w_barrier_close,
            "strat_deploy": self._w_deploy,
            "withdraw": self._w_withdraw,
            "data_restart": self._w_data_restart,
            "data_maint": self._w_data_maint,
        }
        for action in STRATEGY_LONG_ACTIONS:
            table[action] = self._w_long_op
        return table

    def _w_pause(self, req: ValidatedCtlRequest, client: str) -> WriteResult:
        p = _as(req.params, PauseParams)
        return self._journal.execute(self._write_request(req, client), self._pause_body(req, p))

    def _w_resume(self, req: ValidatedCtlRequest, client: str) -> WriteResult:
        p = _as(req.params, ResumeParams)
        web = client.startswith("qp-web")
        if web and p.require_kind not in (None, PauseKind.MANUAL):
            raise CtlError(CtlCode.E_UNSUPPORTED, "require_kind", "only MANUAL pauses can be resumed from Web")
        pinned = PauseKind.MANUAL.value if web else (None if p.require_kind is None else p.require_kind.value)

        def body(uow: UnitOfWork) -> WriteBody:
            current = _pause_in_scope(uow.conn, p.pause_id, req.scope_key)
            kind = pinned if pinned is not None else current.kind
            released = pauses.release(uow, p.pause_id, p.pause_ver, kind)
            after = {"pause_ver": released.pause_ver, "state": released.state}
            return WriteBody(
                AuditOutcome(
                    "OK",
                    {"pause_id": released.pause_id, "pause_ver": released.pause_ver, "state": released.state},
                    before_state={"pause_ver": p.pause_ver, "state": "ACTIVE", "kind": kind},
                    after_state=after,
                )
            )

        return self._journal.execute(self._write_request(req, client, target_ref=p.pause_id), body)

    def _w_shutdown(self, req: ValidatedCtlRequest, client: str) -> WriteResult:
        _as(req.params, ShutdownParams)
        return self._journal.shutdown(self._write_request(req, client))

    def _w_shutdown_abort(self, req: ValidatedCtlRequest, client: str) -> WriteResult:
        _as(req.params, ShutdownAbortParams)
        return self._journal.shutdown_abort(self._write_request(req, client))

    def _w_shutdown_verify(self, req: ValidatedCtlRequest, client: str) -> WriteResult:
        p = _as(req.params, ShutdownVerifyParams)
        wr = self._write_request(req, client, target_ref=p.pause_id)

        def body(uow: UnitOfWork) -> WriteBody:
            _pause_in_scope(uow.conn, p.pause_id, req.scope_key)
            return lifecycle.shutdown_verify(uow, p.pause_id, p.pause_ver)

        return self._journal.execute(wr, body)

    def _w_freeze(self, req: ValidatedCtlRequest, client: str) -> WriteResult:
        p = _as(req.params, FreezeParams)
        self._known_account(p.account_id)
        evidence: dict[str, object] | None = None
        if p.evidence is not None:
            evidence = {
                "freeze_reason": p.reason.value,
                "content_sha256": sha256_hex(p.evidence.content),
                "source_ref": p.evidence.source_ref,
            }
        body = self._freeze_body(p.account_id, p.symbol, p.reason, evidence)
        return self._journal.execute(self._write_request(req, client), body)

    def _w_barrier_close(self, req: ValidatedCtlRequest, client: str) -> WriteResult:
        p = _as(req.params, BarrierCloseParams)
        level = "ACCOUNT" if req.action == "barrier_close" else "SYMBOL"
        wr = self._write_request(req, client, target_ref=f"barrier:{p.barrier_id}")
        return self._journal.execute(wr, self._barrier_close_body(wr, req.scope_key, p, level))

    def _w_deploy(self, req: ValidatedCtlRequest, client: str) -> WriteResult:
        p = _as(req.params, StratDeployParams)
        return self._journal.execute(self._write_request(req, client, target_ref=p.strategy_id), self._deploy_body(p))

    def _w_long_op(self, req: ValidatedCtlRequest, client: str) -> WriteResult:
        sid = _strategy_of(req.params)
        if req.scope.kind == "STRATEGY" and req.scope.strategy_id != sid:
            raise CtlError(CtlCode.E_SCOPE, "scope_key")
        wr = self._write_request(req, client, target_ref=sid)
        return self._journal.execute(wr, self._long_op_body(wr, req.params, sid))

    def _w_withdraw(self, req: ValidatedCtlRequest, client: str) -> WriteResult:
        p = _as(req.params, WithdrawParams)
        ref = f"{p.strategy_id}/{p.book}/{p.generation}/{p.target_id}"
        wr = self._write_request(req, client, target_ref=ref)
        return self._journal.execute(wr, self._withdraw_body(p))

    def _w_data_restart(self, req: ValidatedCtlRequest, client: str) -> WriteResult:
        p = _as(req.params, DataRestartParams)

        def body(_uow: UnitOfWork) -> WriteBody:
            # instance binding (CAS) runs after the journal's lifecycle gate and request_key replay
            if self._hooks.data_run_id() != p.run_id:
                raise CtlError(CtlCode.E_CONFLICT, "run_id", "qp-data run_id mismatch", reason="RUN_ID_MISMATCH")
            return WriteBody(AuditOutcome("OK", {"run_id": p.run_id}))

        wr = self._write_request(req, client, target_ref=p.run_id)
        return self._journal.execute(wr, body)

    def _w_data_maint(self, req: ValidatedCtlRequest, client: str) -> WriteResult:
        """Accept one qp-data maintenance long operation (relayed to qp-data after commit, single active slot).

        The day range was validated when the params were decoded; the instance binding (CAS) runs after the
        journal's lifecycle gate and request_key replay, inside the write transaction.
        """
        p = _as(req.params, DataMaintParams)
        wr = self._write_request(req, client, target_ref=f"{p.source_id}/{p.symbol}/{p.period}/{p.adjust_mode}")
        operation_id = derived_id("dm", wr.request_key)
        spec = long_ops.LongOpSpec(operation_id, wr.request_key, long_ops.DATA_MAINT_ACTION, wr.scope_key, "QUEUED")

        def body(uow: UnitOfWork) -> WriteBody:
            instance = self._hooks.data_feed_instance()
            if instance is None:
                raise CtlError(CtlCode.E_CONFLICT, "run_id", "qp-data is not live", reason="DATA_NOT_LIVE")
            if self._hooks.data_run_id() != p.run_id:
                raise CtlError(CtlCode.E_CONFLICT, "run_id", "qp-data run_id mismatch", reason="RUN_ID_MISMATCH")
            if instance != p.feed_instance:
                raise CtlError(
                    CtlCode.E_CONFLICT, "feed_instance", "qp-data feed_instance mismatch", reason="INSTANCE_MISMATCH"
                )
            if p.op not in self._hooks.data_maint_ops():
                raise CtlError(CtlCode.E_UNSUPPORTED, "op", f"qp-data does not serve {p.op}")
            long_ops.ensure_not_busy(uow.conn, spec)

            def finalize(u: UnitOfWork, audit_id: int) -> None:
                long_ops.accept(u, spec, audit_id)

            return WriteBody(AuditOutcome("ACCEPTED", {"operation_id": operation_id}, operation_id), finalize)

        return self._journal.execute(wr, body)

    def _cancel_accepted_this_boot(self, conn: sqlite3.Connection, pause: pauses.Pause) -> bool:
        """A `pause(cancel_open=true)` for this very pause was already accepted in the current boot."""
        floor = max(pause.created_audit_id, self._journal.cold_start_report.audit_id)
        rows = fetch_all(
            conn,
            "SELECT params_canonical, result_json FROM audit_log WHERE action = 'pause' AND scope_key = ?"
            " AND audit_id >= ?",
            (pause.scope.scope_key, floor),
        )
        for r in rows:
            try:
                env, res = json.loads(as_str(r[0])), json.loads(as_str(r[1]))
            except ValueError:
                continue
            params = env.get("params") if isinstance(env, dict) else None
            if (
                isinstance(params, dict)
                and params.get("cancel_open") is True
                and isinstance(res, dict)
                and res.get("pause_id") == pause.pause_id
            ):
                return True
        return False

    def _pause_body(self, req: ValidatedCtlRequest, p: PauseParams) -> Callable[[UnitOfWork], WriteBody]:
        """State-idempotent MANUAL pause with the `cancel_open` upgrade (each row audited; cancels post-commit)."""
        scope = _pause_scope(req.scope)
        request_key = req.request_key or ""

        def body(uow: UnitOfWork) -> WriteBody:
            existing = pauses.find_active(uow.conn, scope, "MANUAL")
            if existing is None:
                spec = PauseSpec(scope, "MANUAL", p.reason, derived_id("pz", request_key))

                def create(u: UnitOfWork, aid: int) -> None:
                    pauses.ensure_active(u, spec, aid)

                result = {"pause_id": spec.pause_id or "", "pause_ver": 1, "cancel_open": p.cancel_open}
                return WriteBody(AuditOutcome("OK", result, after_state={"state": "ACTIVE"}), create)
            if not p.cancel_open:
                result = {"pause_id": existing.pause_id, "pause_ver": existing.pause_ver, "cancel_open": False}
                return WriteBody(AuditOutcome("ALREADY_PAUSED", result))
            if self._cancel_accepted_this_boot(uow.conn, existing):
                result = {"pause_id": existing.pause_id, "pause_ver": existing.pause_ver, "cancel_open": True}
                return WriteBody(AuditOutcome("ALREADY_PAUSED", result))
            new_ver = pauses.bump(uow, existing.pause_id, existing.pause_ver, None)
            result = {"pause_id": existing.pause_id, "pause_ver": new_ver, "cancel_open": True}
            before = {"pause_ver": existing.pause_ver}
            return WriteBody(
                AuditOutcome("CANCEL_UPGRADED", result, before_state=before, after_state={"pause_ver": new_ver})
            )

        return body

    def _known_account(self, account_id: str) -> None:
        if account_id not in {i.account_id for i in self._hooks.accounts()}:
            raise CtlError(CtlCode.E_NOT_FOUND, "account_id")

    def _freeze_body(
        self, account_id: str, symbol: str | None, reason: FreezeReason, evidence: Mapping[str, object] | None
    ) -> Callable[[UnitOfWork], WriteBody]:
        """Close-only freeze. OPERATOR -> `manual` MANUAL_HOLD; every other reason -> `monitor_freeze` MANUAL_HOLD.

        An open barrier of the same domain / account / level / symbol / barrier reason is reused untouched
        (`ALREADY_FROZEN`, this request still gets its own audit row). Automatic barriers and other-reason holds
        are never absorbed, so closing one never lifts another.
        """
        level = "SYMBOL" if symbol is not None else "ACCOUNT"
        barrier_reason = "manual" if reason is FreezeReason.OPERATOR else "monitor_freeze"

        def body(uow: UnitOfWork) -> WriteBody:
            row = fetch_one(
                uow.conn,
                "SELECT barrier_id, state_ver FROM resync_barriers WHERE broker_id = ? AND gateway_id = ?"
                " AND exec_identity = ? AND account_id = ? AND scope_level = ? AND symbol_key = ? AND reason = ?"
                " AND state = 'MANUAL_HOLD' ORDER BY barrier_id LIMIT 1",
                (*uow.domain.as_tuple(), account_id, level, symbol or "", barrier_reason),
            )
            if row is not None:
                res = {"barrier_id": as_int(row[0]), "barrier_state_ver": as_int(row[1])}
                return WriteBody(AuditOutcome("ALREADY_FROZEN", res))
            bid = barriers.open_barrier(
                uow,
                barriers.BarrierSpec(
                    account_id, barrier_reason, "MANUAL_HOLD", scope_level=level, symbol=symbol, evidence=evidence
                ),
            )
            return WriteBody(AuditOutcome("OK", {"barrier_id": bid, "barrier_state_ver": 1}))

        return body

    def freeze_internal(self, scope: FreezeScope, reason: FreezeReason, evidence: Evidence) -> FreezeAck:
        """`ExecControlPort.freeze` for the in-process monitor: audited system write, idempotent per evidence."""
        self._known_account(scope.account_id)
        scope_key = (
            f"ACCOUNT:{scope.account_id}" if scope.symbol is None else f"SYMBOL:{scope.account_id}:{scope.symbol}"
        )
        params: dict[str, object] = {
            "account_id": scope.account_id,
            "symbol": scope.symbol,
            "reason": reason.value,
            "evidence": {"kind": evidence.kind, "digest_sha256": evidence.digest_sha256},
        }
        wr = WriteRequest(
            request_key=audit.system_key(
                self._journal.boot_seq, "monitor_freeze", sha256_hex(canonical_json(params))[:32]
            ),
            action="freeze",
            scope_key=scope_key,
            params=params,
            target_ref=evidence.kind[:64],
            evidence_sha256=evidence.digest_sha256,
            os_user=MONITOR_OS_USER,
        )
        ev = {"freeze_reason": reason.value, **{k: getattr(evidence, k) for k in ("kind", "digest_sha256", "summary")}}
        w = self._journal.execute(wr, self._freeze_body(scope.account_id, scope.symbol, reason, ev))
        if not w.replayed:
            self._published("freeze", scope_key)
        return FreezeAck(
            barrier_id=receipts.result_int(w.result, "barrier_id"),
            barrier_state_ver=receipts.result_int(w.result, "barrier_state_ver"),
            audit_id=w.audit_id,
        )

    def _barrier_close_body(
        self, wr: WriteRequest, scope_key: str, p: BarrierCloseParams, level: str
    ) -> Callable[[UnitOfWork], WriteBody]:
        def body(uow: UnitOfWork) -> WriteBody:
            # fixed order: E_NOT_FOUND -> E_SCOPE -> kind/state E_CONFLICT -> version E_CONFLICT
            barrier = barriers.get(uow.conn, p.barrier_id)
            if barrier is None:
                raise NotFoundError(f"barrier {p.barrier_id} not found")
            if barrier.scope_level != level or scope_key != _barrier_scope_key(barrier):
                raise CtlError(CtlCode.E_SCOPE, "scope_key", f"barrier {p.barrier_id} is {barrier.scope_level}-scoped")
            if barrier.state == "VERIFIED":
                raise ConflictError(f"barrier {p.barrier_id} already VERIFIED", reason="BARRIER_ALREADY_VERIFIED")
            if barrier.state_ver != p.barrier_state_ver:
                raise StaleVersionError(
                    f"barrier {p.barrier_id} state_ver {barrier.state_ver} != {p.barrier_state_ver}"
                )
            live = self._hooks.live_view(barrier.account_id)
            baseline = barriers.capture_baseline(uow.conn, p.barrier_id, live)
            p_e = scalar_int(
                uow.conn,
                "SELECT COALESCE(MAX(last_applied_seq), 0) FROM stream_watermarks WHERE broker_id = ?"
                " AND gateway_id = ? AND exec_identity = ? AND account_id = ?",
                (*uow.domain.as_tuple(), barrier.account_id),
            )
            evidence = barriers.ManualEvidence(
                baseline_id=derived_id("bl", wr.request_key),
                t_e=p.evidence.captured_us,
                p_e=p_e,
                evidence_sha256=sha256_hex(p.evidence.content),
                evidence_ref=p.evidence.source_ref,
                operator=wr.os_user,
            )
            close_req = barriers.ManualCloseRequest(p.barrier_id, p.barrier_state_ver, baseline, live, evidence)
            outcome = (
                barriers.barrier_close(uow, close_req) if level == "ACCOUNT" else barriers.unfreeze(uow, close_req)
            )
            if not outcome.verified:
                raise ConflictError("five-item recheck failed: " + "; ".join(outcome.failures), reason="RECHECK_FAILED")
            res = {
                "barrier_id": p.barrier_id,
                "barrier_state_ver": outcome.state_ver,
                "baseline_id": evidence.baseline_id,
            }
            return WriteBody(AuditOutcome("OK", res, after_state={"covered_seq": outcome.covered_seq}))

        return body

    def _deploy_body(self, p: StratDeployParams) -> Callable[[UnitOfWork], WriteBody]:
        known = {i.account_id for i in self._hooks.accounts()}
        errors, p_hash, b_hash = validate_deploy(p.params_canonical, p.book_config, known)
        if errors:
            raise CtlError(CtlCode.E_INVALID_PARAMS, errors[0].split(":", 1)[0], "; ".join(errors))
        if p.spec.params_hash != p_hash:
            raise CtlError(CtlCode.E_INVALID_PARAMS, "spec.params_hash")
        if p.spec.book_cfg_hash != b_hash:
            raise CtlError(CtlCode.E_INVALID_PARAMS, "spec.book_cfg_hash")
        body_text = book_config_body(p.book_config)

        def body(uow: UnitOfWork) -> WriteBody:
            strategies.ensure_strategy(uow, p.strategy_id, p.note)
            strategies.put_blob(uow, "PARAMS", p.params_canonical)
            strategies.put_blob(uow, "BOOK_CONFIG", body_text)
            spec = strategies.GenerationSpec(
                p.spec.entry_point, p.spec.wheel_sha256, p.spec.env_id, p.spec.params_hash, p.spec.book_cfg_hash
            )
            gen = strategies.register_generation(uow, p.strategy_id, spec, p.expected_latest_generation)
            res = {"strategy_id": p.strategy_id, "generation": gen, "spec_hash": spec.spec_hash}
            return WriteBody(AuditOutcome("OK", res, after_state={"latest_generation": gen}))

        return body

    def _long_op_body(self, wr: WriteRequest, p: msgspec.Struct, sid: str) -> Callable[[UnitOfWork], WriteBody]:
        operation_id = derived_id("op", wr.request_key)
        spec = long_ops.LongOpSpec(operation_id, wr.request_key, wr.action, wr.scope_key, "ACCEPTED", sid)
        run_id = self._hooks.strategy_run_id(sid)

        def body(uow: UnitOfWork) -> WriteBody:
            conn = uow.conn
            if strategies.get_strategy(conn, sid) is None:
                raise NotFoundError(f"strategy {sid} not registered")
            long_ops.ensure_not_busy(conn, spec)
            active = strategies.active_generation(conn, sid)
            before: dict[str, object] = {"active_generation": active}
            if isinstance(p, StratSwitchParams):
                if strategies.generation_state(conn, sid, p.target_generation) != "REGISTERED":
                    raise ConflictError(
                        f"generation {p.target_generation} is not REGISTERED", reason="GENERATION_NOT_REGISTERED"
                    )
                if active != p.expected_active_generation:
                    raise ConflictError(
                        f"active_generation {active} != expected {p.expected_active_generation}",
                        reason="ACTIVE_GENERATION_MISMATCH",
                    )
                book_ver = _book_ver(conn, sid)
                if book_ver != p.expected_book_ver:
                    raise ConflictError(
                        f"book_ver {book_ver} != expected {p.expected_book_ver}", reason="BOOK_VER_MISMATCH"
                    )
            elif isinstance(p, StratStartParams | StratStopParams):
                if active != p.generation:
                    raise ConflictError(
                        f"generation {p.generation} is not the active generation {active}",
                        reason="GENERATION_NOT_ACTIVE",
                    )
                if isinstance(p, StratStopParams) and run_id is not None and run_id != p.run_id:
                    raise ConflictError(f"run_id {p.run_id} is not the current instance", reason="RUN_ID_MISMATCH")
                desired = "STOPPED" if wr.action == "strat_stop" else "RUNNING"
                reason = "OPERATOR" if desired == "STOPPED" else None
                before["desired_ver"] = p.expected_desired_ver
                strategies.set_desired(uow, sid, desired, p.expected_desired_ver, reason)

            def finalize(u: UnitOfWork, aid: int) -> None:
                long_ops.accept(u, spec, aid)

            outcome = AuditOutcome("ACCEPTED", {"operation_id": operation_id}, operation_id, before_state=before)
            return WriteBody(outcome, finalize)

        return body

    def _withdraw_body(self, p: WithdrawParams) -> Callable[[UnitOfWork], WriteBody]:
        def body(uow: UnitOfWork) -> WriteBody:
            row = fetch_one(
                uow.conn,
                "SELECT state FROM strategy_targets WHERE strategy_id = ? AND book_id = ? AND generation = ?"
                " AND target_id = ?",
                (p.strategy_id, p.book, p.generation, p.target_id),
            )
            if row is None:
                raise NotFoundError("target not found")
            if row[0] not in ("ACCEPTED", "WORKING"):
                raise ConflictError(f"target is {row[0]}", reason="TARGET_NOT_ACTIVE")
            uow.conn.execute(
                "UPDATE strategy_targets SET state = 'WITHDRAWN', abort_or_reject_code = ?, state_ver = state_ver + 1,"
                " updated_us = ? WHERE strategy_id = ? AND book_id = ? AND generation = ? AND target_id = ?",
                (p.reason[:64], uow.now_us, p.strategy_id, p.book, p.generation, p.target_id),
            )
            uow.conn.execute(
                "UPDATE book_versions SET active_target_id = NULL, updated_us = ? WHERE strategy_id = ? AND book_id = ?"
                " AND active_target_id = ?",
                (uow.now_us, p.strategy_id, p.book, p.target_id),
            )
            return WriteBody(AuditOutcome("OK", {"state": "WITHDRAWN"}, before_state={"state": row[0]}))

        return body


def _pause_in_scope(conn: sqlite3.Connection, pause_id: str, scope_key: str) -> pauses.Pause:
    """DB-sourced scope: the pause must exist (E_NOT_FOUND) and the request scope must be its scope (E_SCOPE)."""
    pause = pauses.get(conn, pause_id)
    if pause is None:
        raise NotFoundError(f"pause {pause_id} not found")
    if pause.scope.scope_key != scope_key:
        raise CtlError(CtlCode.E_SCOPE, "scope_key", f"pause {pause_id} is scoped {pause.scope.scope_key}")
    return pause


def _barrier_scope_key(barrier: barriers.Barrier) -> str:
    if barrier.scope_level == "SYMBOL":
        return f"SYMBOL:{barrier.account_id}:{barrier.symbol}"
    return f"ACCOUNT:{barrier.account_id}"


def _has_long_scope(view: msgspec.Struct) -> bool:
    """Any `scope_key` longer than 64 chars anywhere in the result (old readers cannot decode it)."""

    def walk(obj: object) -> bool:
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k == "scope_key" and isinstance(v, str) and len(v) > LONG_SCOPE_MAX:
                    return True
                if walk(v):
                    return True
        elif isinstance(obj, list | tuple):  # msgspec.to_builtins keeps struct tuples as tuples
            return any(walk(v) for v in obj)
        return False

    return walk(msgspec.to_builtins(view))


def _book_ver(conn: sqlite3.Connection, strategy_id: str) -> int | None:
    row = fetch_one(conn, "SELECT MAX(book_ver) FROM book_versions WHERE strategy_id = ?", (strategy_id,))
    return None if row is None or row[0] is None else as_int(row[0])


def _strategy_of(p: msgspec.Struct) -> str:
    sid = getattr(p, "strategy_id", None)
    if not isinstance(sid, str):
        raise CtlError(CtlCode.E_INVALID_PARAMS, "strategy_id")
    return sid


def _as(p: msgspec.Struct, cls: type[S]) -> S:
    if not isinstance(p, cls):
        raise CtlError(CtlCode.E_INVALID_PARAMS, "params")
    return p
