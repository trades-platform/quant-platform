"""Target intake: `StrategyTarget` -> idempotency -> `AccountRouter` -> per-account `AccountActor` (doc/03 §2-§3).

Order of checks (time unit `_us` throughout):
1. same `(strategy_id, book, generation, target_id)` re-send: same hash -> original ACK, other hash -> E_CONFLICT;
2. book / active generation / monotonic `target_id` / TTL bounds / `exec` profile white-list;
3. pure `AccountRouter.route` (pauses, lease, generation, TTL, signal age, quotas, per-leg blockers);
4. routed legs grouped per account (blocked legs are never sent) and handed to that account's actor mailbox.

The actor records target acceptance inside its own slice transaction, so one target may engage at most one
account actor; a target that would engage several accounts is rejected `E_UNSUPPORTED{multi_account_fanout}`
instead of being half-applied. Targets that engage no actor are recorded here so re-sends stay idempotent.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

import msgspec

from qp_contracts.canonical import payload_sha256, resolve_profile
from qp_contracts.enums import BlockedReason, TargetState
from qp_contracts.ids import AccountId, Symbol
from qp_contracts.model.caps import BrokerCaps
from qp_contracts.model.market import InstrumentMeta, Quote
from qp_contracts.model.target import (
    BookConfig,
    DirectLimitParams,
    ExecProfile,
    LegProgress,
    StrategyTarget,
    TargetAck,
    TargetStatus,
    TwapFixedParams,
)
from qp_contracts.rules import RuleError
from qp_exec.actor import AccountTargetBatch, AccountTargetLeg, plan_phase_a_leg
from qp_exec.app.pump import ActorHost
from qp_exec.journal import Journal, orders, pauses, strategies
from qp_exec.journal.canonical import canonical_json, sha256_hex
from qp_exec.journal.errors import JournalError
from qp_exec.journal.rows import as_int, as_str, fetch_all, fetch_one, scalar_int
from qp_exec.link.hub import LinkSessionInfo
from qp_exec.ref import RefCache
from qp_exec.router import AccountRouter, LedgerView, RefView, RouteOptions, RouteResult


class _Reject(Exception):
    def __init__(self, code: str, field: str | None = None, feature: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.field = field
        self.feature = feature


@dataclass(frozen=True, slots=True)
class IntakeResult:
    ack: TargetAck
    status: TargetStatus | None = None


@dataclass(frozen=True, slots=True)
class IntakeDeps:
    journal: Journal
    hosts: Mapping[str, ActorHost]
    ref: RefCache
    caps: Callable[[str], BrokerCaps]
    clock: Callable[[], int]
    lease_lookup: Callable[[str], str | None]
    enabled_algos: tuple[str, ...] = ("DirectLimit",)
    trading_day: str = ""
    skew_tol_ms: int = 500


def _algo_name(profile: ExecProfile) -> str:
    tag = profile.params.__struct_config__.tag
    return tag if isinstance(tag, str) else type(profile.params).__name__


def _offset_ticks(profile: ExecProfile) -> int:
    params = profile.params
    if isinstance(params, DirectLimitParams | TwapFixedParams):
        return params.offset_ticks
    return params.init_offset_ticks


class TargetIntake:
    def __init__(self, deps: IntakeDeps) -> None:
        self._d = deps
        self._book_cfg_cache: dict[tuple[str, int], BookConfig] = {}
        self.accepted = 0
        self.rejected = 0

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._d.journal.conn

    # ------------------------------------------------------------------ entry point

    async def submit(self, info: LinkSessionInfo, target: StrategyTarget) -> IntakeResult:
        recv_us = self._d.clock()
        psha = payload_sha256(target)
        try:
            result = await self._submit(info, target, recv_us, psha)
        except _Reject as rej:
            self.rejected += 1
            ack = TargetAck(
                target_id=target.target_id,
                status="REJECTED",
                code=rej.code,
                field=rej.field,
                feature=rej.feature,
                payload_sha256=psha,
                book_ver=self._book_ver(target.strategy_id, target.book),
            )
            return IntakeResult(ack)
        self.accepted += 1
        return result

    # ------------------------------------------------------------------ steps

    def _book_ver(self, strategy_id: str, book: str) -> int:
        row = fetch_one(
            self._conn,
            "SELECT book_ver FROM book_versions WHERE strategy_id = ? AND book_id = ?",
            (strategy_id, book),
        )
        return 0 if row is None else as_int(row[0])

    def _prior(self, target: StrategyTarget, jsha: str, psha: str) -> IntakeResult | None:
        row = fetch_one(
            self._conn,
            "SELECT payload_sha256, abs_deadline_us FROM strategy_targets WHERE strategy_id = ? AND book_id = ?"
            " AND generation = ? AND target_id = ?",
            (target.strategy_id, target.book, target.generation, target.target_id),
        )
        if row is None:
            return None
        if as_str(row[0]) != jsha:
            raise _Reject("E_CONFLICT", "payload_sha256")
        ack = TargetAck(
            target_id=target.target_id,
            status="ACCEPTED",
            payload_sha256=psha,
            abs_deadline_us=as_int(row[1]),
            book_ver=self._book_ver(target.strategy_id, target.book),
        )
        return IntakeResult(ack)

    def book_config(self, strategy_id: str, generation: int) -> BookConfig:
        key = (strategy_id, generation)
        cached = self._book_cfg_cache.get(key)
        if cached is not None:
            return cached
        row = fetch_one(
            self._conn,
            "SELECT b.body FROM strategy_generations g JOIN config_blobs b"
            " ON b.kind = g.book_cfg_kind AND b.sha256 = g.book_cfg_hash"
            " WHERE g.strategy_id = ? AND g.generation = ?",
            (strategy_id, generation),
        )
        if row is None:
            raise _Reject("E_UNKNOWN_BOOK", "book")
        try:
            cfg = msgspec.json.decode(as_str(row[0]), type=BookConfig)
        except (msgspec.DecodeError, msgspec.ValidationError) as exc:
            raise _Reject("E_UNKNOWN_BOOK", "book_config") from exc
        self._book_cfg_cache[key] = cfg
        return cfg

    def _check_identity(self, target: StrategyTarget) -> None:
        row = fetch_one(
            self._conn,
            "SELECT last_target_id FROM book_versions WHERE strategy_id = ? AND book_id = ?",
            (target.strategy_id, target.book),
        )
        if row is None:
            raise _Reject("E_UNKNOWN_BOOK", "book")
        if strategies.active_generation(self._conn, target.strategy_id) != target.generation:
            raise _Reject("E_FENCED", "generation")
        if target.target_id <= as_int(row[0]):
            raise _Reject("E_STALE_TARGET", "target_id")

    def _resolve_profile(self, target: StrategyTarget, cfg: BookConfig) -> ExecProfile:
        prof = target.exec or cfg.exec_default
        bounds = cfg.exec_allowed.get(prof.name)
        algo = _algo_name(prof)
        if bounds is None:
            raise _Reject("E_UNSUPPORTED", "exec.name")
        if bounds.algo != algo or algo not in self._d.enabled_algos:
            raise _Reject("E_UNSUPPORTED", "exec.params", feature=algo)
        if not bounds.min_offset_ticks <= _offset_ticks(prof) <= bounds.max_offset_ticks:
            raise _Reject("E_INVALID_TARGET", "exec.offset_ticks")
        if prof.max_quote_age_ms > bounds.max_quote_age_ms_cap:
            raise _Reject("E_INVALID_TARGET", "exec.max_quote_age_ms")
        return resolve_profile(prof)

    def _positions(self, target: StrategyTarget) -> dict[tuple[AccountId, Symbol], int]:
        rows = fetch_all(
            self._conn,
            "SELECT account_id, symbol, total_qty FROM book_ledger_positions WHERE strategy_id = ? AND book_id = ?"
            " AND total_qty != 0",
            (target.strategy_id, target.book),
        )
        return {(as_str(r[0]), as_str(r[1])): as_int(r[2]) for r in rows}

    async def _ensure_ref(self, symbols: Sequence[str]) -> None:
        ref = self._d.ref
        try:
            missing = [s for s in symbols if ref.get_meta(s) is None]
            if missing:
                await ref.ensure_instruments(missing)
            if not set(symbols) <= set(ref.subscribed_symbols):
                await ref.subscribe(tuple(dict.fromkeys((*ref.subscribed_symbols, *symbols))))
        except Exception:  # the router blocks affected legs with REF_UNAVAILABLE; never fail the intake
            return

    def _ref_view(self, symbols: Sequence[str]) -> RefView:
        ref = self._d.ref
        metas: dict[Symbol, InstrumentMeta] = {}
        quotes: dict[Symbol, Quote] = {}
        for sym in symbols:
            meta = ref.get_meta(sym)
            if meta is not None:
                metas[sym] = meta
            quote, _ = ref.get_quote(sym)
            if quote is not None:
                quotes[sym] = quote
        return RefView(metas=metas, quotes=quotes, healthy=ref.healthy, ref_gen=ref.ref_gen)

    def _ledger_view(
        self, target: StrategyTarget, cfg: BookConfig, positions: Mapping[tuple[AccountId, Symbol], int], now_us: int
    ) -> LedgerView:
        conn = self._conn
        sid, book = target.strategy_id, target.book
        accts = [r.account_id for r in cfg.routes]
        used: dict[AccountId, int] = {}
        for acct in accts:
            reserved = scalar_int(
                conn,
                "SELECT COALESCE(SUM(reserved_cash_e4 + reserved_fee_e4), 0) FROM reservations WHERE account_id = ?"
                " AND strategy_id = ? AND book_id = ? AND state != 'RELEASED'",
                (acct, sid, book),
            )
            held = scalar_int(
                conn,
                "SELECT COALESCE(SUM(total_qty * avg_cost_e4), 0) FROM book_ledger_positions WHERE account_id = ?"
                " AND strategy_id = ? AND book_id = ? AND total_qty > 0",
                (acct, sid, book),
            )
            used[acct] = reserved + held
        scope = (sid, book)
        return LedgerView(
            positions=dict(positions),
            used_allocation_e4=used,
            account_caps={a: self._d.caps(a) for a in accts if a in self._d.hosts},
            account_gate_open={a: self._gate_open(a) for a in accts},
            active_pauses=tuple(p.pause_id for p in pauses.active_hits(conn, strategy_id=sid, book_id=book)),
            expected_conn_gen=self._d.lease_lookup(sid),
            active_generation=strategies.active_generation(conn, sid),
            daily_buy_e4=scalar_int(
                conn,
                "SELECT COALESCE(SUM(qty * price_e4), 0) FROM outbound_orders WHERE strategy_id = ? AND book_id = ?"
                " AND trading_day = ? AND biz IN ('BUY','COLLATERAL_BUY') AND dispatch_state != 'ABORTED_BEFORE_SEND'",
                (*scope, self._d.trading_day),
            ),
            open_orders_cnt=scalar_int(
                conn,
                "SELECT COUNT(*) FROM outbound_orders WHERE strategy_id = ? AND book_id = ? AND is_closed = 0"
                " AND dispatch_state != 'ABORTED_BEFORE_SEND'",
                scope,
            ),
            orders_last_min=scalar_int(
                conn,
                "SELECT COUNT(*) FROM outbound_orders WHERE strategy_id = ? AND book_id = ? AND created_us > ?"
                " AND dispatch_state != 'ABORTED_BEFORE_SEND'",
                (*scope, now_us - 60_000_000),
            ),
            cancels_last_min=scalar_int(
                conn,
                "SELECT COUNT(*) FROM outbound_cancels c JOIN outbound_orders o ON o.local_order_id = c.local_order_id"
                " WHERE o.strategy_id = ? AND o.book_id = ? AND c.created_us > ?",
                (*scope, now_us - 60_000_000),
            ),
        )

    def _gate_open(self, account_id: str) -> bool:
        host = self._d.hosts.get(account_id)
        if host is None or not host.gate_open:
            return False
        return orders.account_gate(self._conn, account_id).open

    def _batches(
        self, rr: RouteResult, target: StrategyTarget, ctx: tuple[LinkSessionInfo, ExecProfile, BookConfig, int]
    ) -> dict[str, AccountTargetBatch]:
        info, profile, cfg, deadline = ctx
        legs: dict[str, list[AccountTargetLeg]] = {}
        for leg in rr.routed_legs:
            if not leg.blocked:
                legs.setdefault(leg.account_id, []).append(
                    AccountTargetLeg(leg.symbol, leg.desired_qty, limit_px_e4=leg.limit_px_e4)
                )
        payload = msgspec.to_builtins(target)
        out: dict[str, AccountTargetBatch] = {}
        for route in cfg.routes:
            host = self._d.hosts.get(route.account_id)
            acct_legs = legs.get(route.account_id, [])
            if host is None or (not acct_legs and not host.open_orders(target.strategy_id, target.book)):
                continue
            out[route.account_id] = AccountTargetBatch(
                strategy_id=target.strategy_id,
                book_id=target.book,
                generation=target.generation,
                target_id=target.target_id,
                conn_gen=info.conn_gen,
                asof_us=target.asof_us,
                ttl_ms=target.ttl_ms,
                abs_deadline_us=deadline,
                allocation_e4=route.allocation_e4,
                profile=profile,
                legs=tuple(acct_legs),
                payload=payload,
            )
        return out

    def _engages_actor(self, host: ActorHost, batch: AccountTargetBatch) -> bool:
        """Mirror of `AccountActor.submit_target_batch`: will this batch record the target in the actor?"""
        if host.open_orders(batch.strategy_id, batch.book_id):
            return True
        planned = False
        for leg in batch.legs:
            res = plan_phase_a_leg(self._conn, host.account_id, host.spec.account_type, batch, leg)
            if isinstance(res, RuleError):
                return False
            planned = planned or res is not None
        return planned

    def _recorded(self, target: StrategyTarget) -> bool:
        return (
            fetch_one(
                self._conn,
                "SELECT 1 FROM strategy_targets WHERE strategy_id = ? AND book_id = ? AND generation = ?"
                " AND target_id = ?",
                (target.strategy_id, target.book, target.generation, target.target_id),
            )
            is not None
        )

    def _record(self, target: StrategyTarget, profile: ExecProfile, deadline: int) -> None:
        with self._d.journal.transaction() as uow:
            orders.accept_target(
                uow,
                orders.TargetSpec(
                    strategy_id=target.strategy_id,
                    book_id=target.book,
                    generation=target.generation,
                    target_id=target.target_id,
                    mode=target.mode,
                    resolved_exec=profile.name,
                    asof_us=target.asof_us,
                    ttl_ms=target.ttl_ms,
                    abs_deadline_us=deadline,
                    orig_ack="ACCEPTED",
                    payload=msgspec.to_builtins(target),
                ),
            )

    async def _submit(self, info: LinkSessionInfo, target: StrategyTarget, recv_us: int, psha: str) -> IntakeResult:
        jsha = sha256_hex(canonical_json(msgspec.to_builtins(target)))
        prior = self._prior(target, jsha, psha)
        if prior is not None:
            return prior
        if self._d.journal.faulted or any(h.frozen for h in self._d.hosts.values()):
            raise _Reject("E_NOT_READY", "journal")
        self._check_identity(target)
        cfg = self.book_config(target.strategy_id, target.generation)
        if target.ttl_ms > cfg.max_ttl_ms:
            raise _Reject("E_TTL_INVALID", "ttl_ms")
        deadline = recv_us + target.ttl_ms * 1000
        if target.not_after_us is not None:
            deadline = min(deadline, target.not_after_us)
        profile = self._resolve_profile(target, cfg)
        positions = self._positions(target)
        symbols = sorted({leg.symbol for leg in target.legs} | {sym for (_, sym) in positions})
        await self._ensure_ref(symbols)
        rr = AccountRouter.route(
            target,
            self._ledger_view(target, cfg, positions, recv_us),
            self._ref_view(symbols),
            cfg,
            RouteOptions(
                now_us=recv_us, conn_gen=info.conn_gen, abs_deadline_us=deadline, skew_tol_ms=self._d.skew_tol_ms
            ),
        )
        if not rr.accepted:
            raise _Reject(rr.reject_code or "E_INVALID_TARGET", rr.reject_field)
        batches = self._batches(rr, target, (info, profile, cfg, deadline))
        engaged = [a for a, b in batches.items() if self._engages_actor(self._d.hosts[a], b)]
        if len(engaged) > 1:
            raise _Reject("E_UNSUPPORTED", "routes", feature="multi_account_fanout")
        actor_blocked: tuple[BlockedReason, ...] = ()
        try:
            if engaged:
                res = await self._d.hosts[engaged[0]].submit(batches[engaged[0]])
                actor_blocked = res.blocked
            if not self._recorded(target):
                self._record(target, profile, deadline)
        except JournalError as exc:
            if not self._recorded(target):
                raise _Reject("E_NOT_READY", "journal") from exc
        ack = TargetAck(
            target_id=target.target_id,
            status="ACCEPTED",
            payload_sha256=psha,
            abs_deadline_us=deadline,
            book_ver=self._book_ver(target.strategy_id, target.book),
        )
        return IntakeResult(ack, self.status_for(target, rr, actor_blocked))

    def status_for(
        self, target: StrategyTarget, rr: RouteResult, extra_blocked: tuple[BlockedReason, ...] = ()
    ) -> TargetStatus | None:
        row = fetch_one(
            self._conn,
            "SELECT state, state_ver FROM strategy_targets WHERE strategy_id = ? AND book_id = ? AND generation = ?"
            " AND target_id = ?",
            (target.strategy_id, target.book, target.generation, target.target_id),
        )
        if row is None:
            return None
        desired: dict[str, int] = {}
        blocked: list[BlockedReason] = list(extra_blocked)
        for leg in rr.routed_legs:
            desired[leg.symbol] = desired.get(leg.symbol, 0) + leg.desired_qty
            blocked.extend(leg.blocked)
        held: dict[str, int] = {}
        for (_, sym), qty in self._positions(target).items():
            held[sym] = held.get(sym, 0) + qty
        flight = fetch_all(
            self._conn,
            "SELECT symbol, SUM(CASE WHEN biz IN ('BUY','COLLATERAL_BUY') THEN qty - filled_qty"
            " ELSE filled_qty - qty END) FROM outbound_orders WHERE strategy_id = ? AND book_id = ? AND is_closed = 0"
            " AND dispatch_state != 'ABORTED_BEFORE_SEND' GROUP BY symbol",
            (target.strategy_id, target.book),
        )
        in_flight = {as_str(r[0]): as_int(r[1]) for r in flight}
        return TargetStatus(
            target_id=target.target_id,
            state=TargetState(as_str(row[0])),
            state_ver=as_int(row[1]),
            blocked=tuple(dict.fromkeys(blocked)),
            legs=tuple(
                LegProgress(symbol=s, desired=d, held=held.get(s, 0), in_flight=in_flight.get(s, 0))
                for s, d in sorted(desired.items())
            ),
        )
