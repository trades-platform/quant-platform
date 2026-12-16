"""qp-ctl/1 request handling: read views, watch-free reads and the serial write pipeline (doc/02 §9, doc/04 §6).

Write pipeline (one request at a time, under the server's write lock):
ctx check (already done by `CtlServerConn`) -> lifecycle gate -> `audit_log.request_key` replay with server-side
digest `D` -> exact-version CAS -> one atomic transaction `audit_log + business rows (+ long_operations)` ->
post-commit hooks (long-operation orchestration, cancels) and watch-topic invalidation.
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
    AcceptedOpResult,
    AccountGatesResult,
    AccountOptParams,
    AccountReqParams,
    ActivityParams,
    AuditTailParams,
    BarrierCloseParams,
    BarrierCloseResult,
    ConfigBlobParams,
    CtlTopic,
    DataRestartParams,
    DataSubscribersParams,
    EnvRefsParams,
    FreezeParams,
    OkResult,
    OperationQueryParams,
    OperationsParams,
    PauseParams,
    PauseResult,
    PingResult,
    ResumeParams,
    ShutdownAbortParams,
    ShutdownParams,
    ShutdownVerifyParams,
    StratDeployParams,
    StratDeployResult,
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
from qp_contracts.ctl.scope import Scope
from qp_contracts.ctl.server import ValidatedCtlRequest
from qp_contracts.enums import AccountType, PauseKind, Readiness
from qp_contracts.model.ctl_views import (
    FreezeAck,
    PlatformConfigView,
    QueueDepthView,
    RiskQueuesView,
    RuntimeInfoView,
    StrategySessionsView,
)
from qp_contracts.model.target import BookConfig
from qp_contracts.money import E8
from qp_exec.ctl import views
from qp_exec.ctl.errors import CtlError, map_exception
from qp_exec.ctl.topics import TopicBus
from qp_exec.journal import Journal, audit, barriers, lifecycle, long_ops, pauses, strategies
from qp_exec.journal.audit import AuditOutcome, WriteBody, WriteRequest, WriteResult
from qp_exec.journal.canonical import canonical_json, derived_id, sha256_hex
from qp_exec.journal.db import UnitOfWork
from qp_exec.journal.errors import ConflictError, NotFoundError
from qp_exec.journal.pauses import PauseScope, PauseSpec
from qp_exec.journal.rows import as_int, fetch_one, scalar_int

T = TypeVar("T")
S = TypeVar("S", bound=msgspec.Struct)
DbReader = Callable[[sqlite3.Connection], msgspec.Struct]
WriteHandler = Callable[[ValidatedCtlRequest, str], "tuple[msgspec.Struct, WriteResult]"]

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
    """Live runtime facts and post-commit side effects provided by the L2 app (`qp_exec.app`)."""

    def runtime_info(self) -> RuntimeInfoView: ...

    def accounts(self) -> Sequence[AccountInfo]: ...

    def queues(self) -> tuple[QueueDepthView, ...]: ...

    def fee_overflow_accounts(self) -> tuple[str, ...]: ...

    def strategy_sessions(self) -> StrategySessionsView: ...

    def platform_config(self) -> PlatformConfigView: ...

    def live_view(self, account_id: str) -> barriers.LiveView: ...

    def strategy_run_id(self, strategy_id: str) -> str | None: ...

    def data_run_id(self) -> str | None: ...

    def after_write(self, committed: CommittedWrite) -> None: ...

    async def broker_quiet_blockers(self) -> list[str]: ...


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

    async def handle_read(self, req: ValidatedCtlRequest) -> msgspec.Struct:
        try:
            return await self._read(req)
        except Exception as exc:
            raise map_exception(exc) from exc

    async def handle_write(self, req: ValidatedCtlRequest, client: str) -> msgspec.Struct:
        """Run one write on the writer connection; callers serialise via the server write lock."""
        if client.startswith("qp-web") and not req.spec.web_allowed:
            raise CtlError(CtlCode.E_UNSUPPORTED, "action", "CLI-only action")
        try:
            await self._pre_write(req, client)
            result, wres = self._write(req, client)
        except Exception as exc:
            raise map_exception(exc) from exc
        if not wres.replayed:
            for topic in (*_WRITE_TOPICS.get(req.action, ()), "audit_appended"):
                self._bus.publish(topic, (req.scope_key,))
            try:
                self._hooks.after_write(CommittedWrite(req.action, req.scope, req.params, wres))
            except Exception:  # the write is committed and audited; side-effect failures surface via module_changed
                self.hook_errors += 1
                self._bus.publish("module_changed", ("ctl.after_write",))
        return result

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

    async def _read(self, req: ValidatedCtlRequest) -> msgspec.Struct:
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
            "open_intents": lambda p: self._account_reader(p, views.open_intents),
            "ledger_detail": lambda p: lambda c: views.ledger_detail(c, _as(p, StrategyOptParams).strategy_id),
            "baselines": lambda _p: views.baselines,
            "target_detail": lambda p: lambda c: views.target_detail(c, _as(p, TargetDetailParams)),
            "activity": lambda p: lambda c: views.activity(c, _as(p, ActivityParams)),
            "data_subscribers": lambda p: self._subscribers_reader(_as(p, DataSubscribersParams)),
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

    def _account_reader(self, p: msgspec.Struct, fn: Callable[[sqlite3.Connection, str], msgspec.Struct]) -> DbReader:
        account_id = _as(p, AccountReqParams).account_id
        if account_id not in {i.account_id for i in self._hooks.accounts()}:
            raise CtlError(CtlCode.E_NOT_FOUND, "account_id")
        return lambda c: fn(c, account_id)

    def _subscribers_reader(self, _p: DataSubscribersParams) -> DbReader:
        return lambda _c: views.data_subscribers()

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
        if req.request_key is None:
            raise CtlError(CtlCode.E_INVALID_PARAMS, "request_key")
        params = json.loads(req.params_canonical)["params"]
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
        )

    def _write(self, req: ValidatedCtlRequest, client: str) -> tuple[msgspec.Struct, WriteResult]:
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
        }
        for action in STRATEGY_LONG_ACTIONS:
            table[action] = self._w_long_op
        return table

    def _w_pause(self, req: ValidatedCtlRequest, client: str) -> tuple[msgspec.Struct, WriteResult]:
        p = _as(req.params, PauseParams)
        w = self._journal.execute(self._write_request(req, client), self._pause_body(req, p))
        return PauseResult(pause_id=_s(w, "pause_id"), pause_ver=_i(w, "pause_ver"), audit_id=w.audit_id), w

    def _w_resume(self, req: ValidatedCtlRequest, client: str) -> tuple[msgspec.Struct, WriteResult]:
        p = _as(req.params, ResumeParams)
        web = client.startswith("qp-web")
        if web and p.require_kind not in (None, PauseKind.MANUAL):
            raise CtlError(CtlCode.E_UNSUPPORTED, "require_kind", "only MANUAL pauses can be resumed from Web")
        pinned = PauseKind.MANUAL.value if web else (None if p.require_kind is None else p.require_kind.value)

        def body(uow: UnitOfWork) -> WriteBody:
            kind = pinned
            if kind is None:
                current = pauses.get(uow.conn, p.pause_id)
                if current is None:
                    raise NotFoundError(f"pause {p.pause_id} not found")
                kind = current.kind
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

        w = self._journal.execute(self._write_request(req, client, target_ref=p.pause_id), body)
        return PauseResult(pause_id=p.pause_id, pause_ver=_i(w, "pause_ver"), audit_id=w.audit_id), w

    def _w_shutdown(self, req: ValidatedCtlRequest, client: str) -> tuple[msgspec.Struct, WriteResult]:
        _as(req.params, ShutdownParams)
        w = self._journal.shutdown(self._write_request(req, client))
        return AcceptedOpResult(operation_id=_s(w, "operation_id"), audit_id=w.audit_id), w

    def _w_shutdown_abort(self, req: ValidatedCtlRequest, client: str) -> tuple[msgspec.Struct, WriteResult]:
        _as(req.params, ShutdownAbortParams)
        return OkResult(), self._journal.shutdown_abort(self._write_request(req, client))

    def _w_shutdown_verify(self, req: ValidatedCtlRequest, client: str) -> tuple[msgspec.Struct, WriteResult]:
        p = _as(req.params, ShutdownVerifyParams)
        wr = self._write_request(req, client, target_ref=p.pause_id)
        return OkResult(), self._journal.shutdown_verify(wr, p.pause_id, p.pause_ver)

    def _w_freeze(self, req: ValidatedCtlRequest, client: str) -> tuple[msgspec.Struct, WriteResult]:
        p = _as(req.params, FreezeParams)
        w = self._journal.execute(self._write_request(req, client), self._freeze_body(p))
        ack = FreezeAck(
            barrier_id=_i(w, "barrier_id"), barrier_state_ver=_i(w, "barrier_state_ver"), audit_id=w.audit_id
        )
        return ack, w

    def _w_barrier_close(self, req: ValidatedCtlRequest, client: str) -> tuple[msgspec.Struct, WriteResult]:
        p = _as(req.params, BarrierCloseParams)
        level = "ACCOUNT" if req.action == "barrier_close" else "SYMBOL"
        wr = self._write_request(req, client, target_ref=f"barrier:{p.barrier_id}")
        w = self._journal.execute(wr, self._barrier_close_body(wr, p, level))
        res = BarrierCloseResult(
            barrier_id=p.barrier_id,
            barrier_state_ver=_i(w, "barrier_state_ver"),
            baseline_id=_s(w, "baseline_id"),
            audit_id=w.audit_id,
        )
        return res, w

    def _w_deploy(self, req: ValidatedCtlRequest, client: str) -> tuple[msgspec.Struct, WriteResult]:
        p = _as(req.params, StratDeployParams)
        w = self._journal.execute(self._write_request(req, client, target_ref=p.strategy_id), self._deploy_body(p))
        res = StratDeployResult(
            strategy_id=p.strategy_id, generation=_i(w, "generation"), spec_hash=_s(w, "spec_hash"), audit_id=w.audit_id
        )
        return res, w

    def _w_long_op(self, req: ValidatedCtlRequest, client: str) -> tuple[msgspec.Struct, WriteResult]:
        sid = _strategy_of(req.params)
        if req.scope.kind == "STRATEGY" and req.scope.strategy_id != sid:
            raise CtlError(CtlCode.E_SCOPE, "scope_key")
        wr = self._write_request(req, client, target_ref=sid)
        w = self._journal.execute(wr, self._long_op_body(wr, req.params, sid))
        return AcceptedOpResult(operation_id=_s(w, "operation_id"), audit_id=w.audit_id), w

    def _w_withdraw(self, req: ValidatedCtlRequest, client: str) -> tuple[msgspec.Struct, WriteResult]:
        p = _as(req.params, WithdrawParams)
        ref = f"{p.strategy_id}/{p.book}/{p.generation}/{p.target_id}"
        wr = self._write_request(req, client, target_ref=ref)
        return OkResult(), self._journal.execute(wr, self._withdraw_body(p))

    def _w_data_restart(self, req: ValidatedCtlRequest, client: str) -> tuple[msgspec.Struct, WriteResult]:
        p = _as(req.params, DataRestartParams)

        def body(_uow: UnitOfWork) -> WriteBody:
            # instance binding (CAS) runs after the journal's lifecycle gate and request_key replay
            if self._hooks.data_run_id() != p.run_id:
                raise CtlError(CtlCode.E_CONFLICT, "run_id", "qp-data run_id mismatch")
            return WriteBody(AuditOutcome("OK", {"run_id": p.run_id}))

        wr = self._write_request(req, client, target_ref=p.run_id)
        return OkResult(), self._journal.execute(wr, body)

    def _pause_body(self, req: ValidatedCtlRequest, p: PauseParams) -> Callable[[UnitOfWork], WriteBody]:
        scope = _pause_scope(req.scope)
        request_key = req.request_key or ""

        def body(uow: UnitOfWork) -> WriteBody:
            existing = pauses.find_active(uow.conn, scope, "MANUAL")
            if existing is not None and not p.cancel_open:
                result = {"pause_id": existing.pause_id, "pause_ver": existing.pause_ver, "cancel_open": False}
                return WriteBody(AuditOutcome("ALREADY_PAUSED", result))
            if existing is not None:
                prev = existing

                def bump(u: UnitOfWork, _aid: int) -> None:
                    pauses.bump(u, prev.pause_id, prev.pause_ver, None)

                result = {"pause_id": prev.pause_id, "pause_ver": prev.pause_ver + 1, "cancel_open": True}
                return WriteBody(AuditOutcome("OK", result, before_state={"pause_ver": prev.pause_ver}), bump)
            spec = PauseSpec(scope, "MANUAL", p.reason, derived_id("pz", request_key))

            def create(u: UnitOfWork, aid: int) -> None:
                pauses.ensure_active(u, spec, aid)

            result = {"pause_id": spec.pause_id or "", "pause_ver": 1, "cancel_open": p.cancel_open}
            return WriteBody(AuditOutcome("OK", result, after_state={"state": "ACTIVE"}), create)

        return body

    def _known_account(self, account_id: str) -> None:
        if account_id not in {i.account_id for i in self._hooks.accounts()}:
            raise CtlError(CtlCode.E_NOT_FOUND, "account_id")

    def _freeze_body(self, p: FreezeParams) -> Callable[[UnitOfWork], WriteBody]:
        self._known_account(p.account_id)
        level = "SYMBOL" if p.symbol is not None else "ACCOUNT"
        evidence: dict[str, object] = {"freeze_reason": p.reason.value}
        if p.evidence is not None:
            evidence["content_sha256"] = sha256_hex(p.evidence.content)
            evidence["source_ref"] = p.evidence.source_ref

        def body(uow: UnitOfWork) -> WriteBody:
            same = [
                b
                for b in barriers.open_barriers(uow.conn, p.account_id)
                if b.reason == "manual" and b.scope_level == level and b.symbol == p.symbol
            ]
            if same:
                b = same[0]
                if p.evidence is None:
                    res = {"barrier_id": b.barrier_id, "barrier_state_ver": b.state_ver}
                    return WriteBody(AuditOutcome("ALREADY_FROZEN", res))
                uow.conn.execute(
                    "UPDATE resync_barriers SET state_ver = state_ver + 1, evidence_json = ?, updated_us = ?"
                    " WHERE barrier_id = ? AND state_ver = ?",
                    (canonical_json(evidence), uow.now_us, b.barrier_id, b.state_ver),
                )
                uow.freeze_gate(p.account_id, "manual")
                res = {"barrier_id": b.barrier_id, "barrier_state_ver": b.state_ver + 1}
                return WriteBody(AuditOutcome("OK", res, before_state={"state_ver": b.state_ver}))
            bid = barriers.open_barrier(
                uow,
                barriers.BarrierSpec(
                    p.account_id, "manual", "MANUAL_HOLD", scope_level=level, symbol=p.symbol, evidence=evidence
                ),
            )
            return WriteBody(AuditOutcome("OK", {"barrier_id": bid, "barrier_state_ver": 1}))

        return body

    def _barrier_close_body(
        self, wr: WriteRequest, p: BarrierCloseParams, level: str
    ) -> Callable[[UnitOfWork], WriteBody]:
        def body(uow: UnitOfWork) -> WriteBody:
            barrier = barriers.get(uow.conn, p.barrier_id)
            if barrier is None:
                raise NotFoundError(f"barrier {p.barrier_id} not found")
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
                raise ConflictError("five-item recheck failed: " + "; ".join(outcome.failures))
            res = {"barrier_state_ver": outcome.state_ver, "baseline_id": evidence.baseline_id}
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
                    raise ConflictError(f"generation {p.target_generation} is not REGISTERED")
                if active != p.expected_active_generation:
                    raise ConflictError(f"active_generation {active} != expected {p.expected_active_generation}")
                book_ver = _book_ver(conn, sid)
                if book_ver != p.expected_book_ver:
                    raise ConflictError(f"book_ver {book_ver} != expected {p.expected_book_ver}")
            elif isinstance(p, StratStartParams | StratStopParams):
                if active != p.generation:
                    raise ConflictError(f"generation {p.generation} is not the active generation {active}")
                if isinstance(p, StratStopParams) and run_id is not None and run_id != p.run_id:
                    raise ConflictError(f"run_id {p.run_id} is not the current instance")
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
                raise ConflictError(f"target is {row[0]}")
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


def _book_ver(conn: sqlite3.Connection, strategy_id: str) -> int | None:
    row = fetch_one(conn, "SELECT MAX(book_ver) FROM book_versions WHERE strategy_id = ?", (strategy_id,))
    return None if row is None or row[0] is None else as_int(row[0])


def _strategy_of(p: msgspec.Struct) -> str:
    sid = getattr(p, "strategy_id", None)
    if not isinstance(sid, str):
        raise CtlError(CtlCode.E_INVALID_PARAMS, "strategy_id")
    return sid


def _i(w: WriteResult, key: str) -> int:
    value = w.result.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise CtlError(CtlCode.E_INTERNAL, key, "missing integer in stored result")
    return value


def _s(w: WriteResult, key: str) -> str:
    value = w.result.get(key)
    if not isinstance(value, str):
        raise CtlError(CtlCode.E_INTERNAL, key, "missing string in stored result")
    return value


def _as(p: msgspec.Struct, cls: type[S]) -> S:
    if not isinstance(p, cls):
        raise CtlError(CtlCode.E_INVALID_PARAMS, "params")
    return p
