"""Per-account single-writer AccountActor state machine (doc/03 §3-§4, §6-§7)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal, cast

from qp_contracts.algo import AlgoAction, AlgoContext, ExecAlgo, SliceEvent
from qp_contracts.canonical import params_canonical
from qp_contracts.enums import (
    AccountType,
    BizGroup,
    BlockedReason,
    CancelState,
    OrderBiz,
    OrderState,
    PriceType,
    Readiness,
    Side,
)
from qp_contracts.ids import format_cancel_key, parse_client_key
from qp_contracts.model.facts import (
    BrokerFact,
    CancelResultFact,
    OrderFact,
    ReadinessFact,
    ReplayDoneFact,
    ResyncFact,
    SessionFact,
    TradeFact,
)
from qp_contracts.model.market import Quote
from qp_contracts.model.order import (
    CancelAck,
    CancelOutcome,
    CancelRequest,
    NotSent,
    OrderRequest,
    Placed,
    PlaceOutcome,
    Unknown,
)
from qp_contracts.model.target import ExecProfile, LimitWithChaseParams
from qp_contracts.ports.broker import BrokerPort
from qp_contracts.rules import (
    FeeSchedule,
    RuleError,
    biz_side,
    check_sell_qty,
    classify_symbol,
    fee_est_e4,
    resolve_biz,
    round_buy_qty,
)
from qp_exec.algo import create_algo, worst_buy_reserve_price_e4
from qp_exec.journal import Journal, barriers, orders, streams
from qp_exec.journal.db import UnitOfWork
from qp_exec.journal.errors import ProjectionConflictError
from qp_exec.journal.rows import as_int, as_opt_str, as_str, fetch_all, fetch_one
from qp_exec.ledger import (
    CancelFenceContext,
    CancelPriority,
    CancelScheduler,
    CancelTask,
    FillInput,
    OverAllocError,
    apply_fill,
    check_cancel_fence,
    get_book_position,
)
from qp_exec.ref import RefCache
from qp_exec.reserve import (
    AccountCashSnapshot,
    ReserveRequest,
    evaluate_reservation,
    mark_covered_by_broker_obs,
    sync_reservation_after_terminal,
)
from qp_exec.risk import PostCommitRecheck, PreDispatchInput, check_nine_items, check_post_commit

AccountActorState = Literal["BOOTING", "REPLAYING", "RECONCILING", "READY", "FROZEN", "DRAINING", "STOPPED"]
LeaseLookup = Callable[[str], str | None]


@dataclass(frozen=True, slots=True)
class ActorConfig:
    account_id: str
    account_type: AccountType
    entity_id: str
    trading_day: str
    fee_schedule: FeeSchedule
    max_open_orders: int = 100
    rate_limit_backoff_ms: int = 500
    # Throttle of re-planning a superseded target whose legs are still blocked (gate, quote, 9-item checks).
    replan_retry_ms: int = 1000
    # Minimum gap before a P1 cleanup cancel of a still-open order is enqueued again (grows with the backlog).
    cleanup_retry_ms: int = 2000


@dataclass(frozen=True, slots=True)
class AccountTargetLeg:
    symbol: str
    desired_qty: int
    limit_px_e4: int | None = None
    phys_sellable_qty: int | None = None


@dataclass(frozen=True, slots=True)
class AccountTargetBatch:
    strategy_id: str
    book_id: str
    generation: int
    target_id: int
    conn_gen: str
    asof_us: int
    ttl_ms: int
    abs_deadline_us: int
    allocation_e4: int
    profile: ExecProfile
    legs: tuple[AccountTargetLeg, ...]
    prefer_fast_path: bool = True
    payload: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PhaseAPlan:
    symbol: str
    desired_qty: int
    delta_qty: int
    order_qty: int
    group: BizGroup
    biz: OrderBiz
    side: Side
    limit_px_e4: int | None
    phys_sellable_qty: int | None


@dataclass(frozen=True, slots=True)
class DispatchResult:
    status: Literal["FAST_PATH_SENT", "QUEUED", "SUPERSEDING", "NOOP", "BLOCKED", "ABORTED", "UNKNOWN"]
    local_order_ids: tuple[int, ...] = ()
    cids: tuple[str, ...] = ()
    blocked: tuple[BlockedReason, ...] = ()
    detail: str = ""
    commit_count: int = 0


@dataclass(frozen=True, slots=True)
class DeltaKey:
    account_id: str
    strategy_id: str
    book_id: str
    symbol: str


def compute_dedup_net_delta(
    conn: sqlite3.Connection,
    key: DeltaKey,
    desired_qty: int,
) -> tuple[int, int]:
    """Exact Phase A deduplicated net delta (doc/03 §4.1); returns `(delta_q, settled_qty)`."""
    pos = get_book_position(conn, key.account_id, key.strategy_id, key.book_id, key.symbol)
    settled_qty = pos.total_qty if pos is not None else 0
    rows = fetch_all(
        conn,
        "SELECT biz, qty, filled_qty, settled_trade_qty, is_closed FROM outbound_orders"
        " WHERE account_id = ? AND strategy_id = ? AND book_id = ? AND symbol = ?"
        " AND dispatch_state != 'ABORTED_BEFORE_SEND'",
        (key.account_id, key.strategy_id, key.book_id, key.symbol),
    )
    buy_adj = 0
    sell_adj = 0
    for biz_raw, qty_raw, filled_raw, settled_raw, closed_raw in rows:
        qty = as_int(qty_raw) if qty_raw is not None else 0
        filled = as_int(filled_raw)
        settled = as_int(settled_raw)
        is_closed = as_int(closed_raw) == 1
        u_o = max(0, filled - settled)
        w_o = 0 if is_closed else max(0, qty - max(filled, settled))
        side = biz_side(OrderBiz(as_str(biz_raw)))
        if side is Side.BUY:
            buy_adj += u_o + w_o
        elif side is Side.SELL:
            sell_adj += u_o + w_o
    effective = settled_qty + buy_adj - sell_adj
    return desired_qty - effective, settled_qty


def plan_phase_a_leg(
    conn: sqlite3.Connection,
    account_id: str,
    account_type: AccountType,
    batch: AccountTargetBatch,
    leg: AccountTargetLeg,
) -> PhaseAPlan | RuleError | None:
    """Phase A: compute deduplicated delta, apply lot rounding, resolve BizGroup -> OrderBiz."""
    if leg.desired_qty < 0:
        return RuleError(code="E_UNSUPPORTED", field="SHORT", detail="negative target disabled in M1")
    delta_q, settled_qty = compute_dedup_net_delta(
        conn,
        DeltaKey(account_id, batch.strategy_id, batch.book_id, leg.symbol),
        leg.desired_qty,
    )
    if delta_q == 0:
        return None
    inst_class = classify_symbol(leg.symbol)
    if delta_q > 0:
        order_qty = round_buy_qty(inst_class, delta_q)
        if order_qty <= 0:
            return None
        group = BizGroup.OPEN_LONG_CASH
    else:
        sell_qty = -delta_q
        err = check_sell_qty(inst_class, sell_qty, settled_qty)
        if err is not None:
            return err
        order_qty = sell_qty
        group = BizGroup.CLOSE_LONG
    biz_res = resolve_biz(account_type, group)
    if isinstance(biz_res, RuleError):
        return biz_res
    return PhaseAPlan(
        symbol=leg.symbol,
        desired_qty=leg.desired_qty,
        delta_qty=delta_q,
        order_qty=order_qty,
        group=group,
        biz=biz_res,
        side=biz_side(biz_res),
        limit_px_e4=leg.limit_px_e4,
        phys_sellable_qty=leg.phys_sellable_qty,
    )


@dataclass(slots=True)
class _ActiveParent:
    parent_id: str
    strategy_id: str
    book_id: str
    generation: int
    target_id: int
    conn_gen: str
    symbol: str
    side: Side
    biz: OrderBiz
    group: BizGroup
    parent_qty: int
    limit_px_e4: int | None
    profile: ExecProfile
    algo: ExecAlgo
    start_us: int
    abs_deadline_us: int
    allocation_e4: int
    phys_sellable_qty: int | None = None
    slice_seq: int = 0
    next_wakeup_us: int | None = None


@dataclass(slots=True)
class _PendingReplan:
    """A superseding target accepted while the book still had live work; re-planned by `_drive_superseded`."""

    batch: AccountTargetBatch
    next_try_us: int


_LIVE_WORK_SQL = (
    "SELECT 1 FROM outbound_orders WHERE account_id = ? AND strategy_id = ? AND book_id = ?"
    " AND ((is_closed = 0 AND dispatch_state != 'ABORTED_BEFORE_SEND')"
    " OR settled_trade_qty != filled_qty OR settled_trade_amount_e4 != filled_amount_e4)"
)


@dataclass(frozen=True, slots=True)
class ActorDeps:
    journal: Journal
    broker: BrokerPort
    ref_cache: RefCache
    clock: Callable[[], int]
    lease_lookup: LeaseLookup


@dataclass(frozen=True, slots=True)
class _SliceCommitOpts:
    dispatch_state: str
    accept_target_now: bool
    phys_sellable_qty: int | None
    create_parent_now: bool = True


class AccountActor:
    """Single-writer per-account execution actor implementing BrokerEventSink (doc/03 §3)."""

    def __init__(self, config: ActorConfig, deps: ActorDeps) -> None:
        self._cfg = config
        self._journal = deps.journal
        self._broker = deps.broker
        self._ref = deps.ref_cache
        self._clock = deps.clock
        self._lease_lookup = deps.lease_lookup

        caps = deps.broker.caps(config.account_id)
        self._caps = caps
        self._cancel_sched = CancelScheduler(caps.cancels_per_min, now_us=deps.clock())
        self._state: AccountActorState = "BOOTING"
        self._readiness: Readiness = Readiness.OFFLINE
        self._readiness_ver: int = 0
        self._session_gen: str = f"{deps.journal.boot_seq}:init"
        self._auth_observe_all: bool = False
        self._gateway_paused: bool = False
        self._fee_overflow_account_frozen: bool = False
        self._fee_overflow_frozen_books: set[tuple[str, str]] = set()
        self._cash_snap = AccountCashSnapshot(account_type=config.account_type)
        self._parents: dict[str, _ActiveParent] = {}
        self._cid_to_parent: dict[str, str] = {}
        self._commit_counter: int = 0
        self._replan: dict[tuple[str, str], _PendingReplan] = {}
        self._p1_last_us: dict[int, int] = {}
        self._cancel_key_by_oid: dict[int, tuple[str, int]] = {}
        self._per_cancel_us: int = 60_000_000 * 100 // (85 * max(1, caps.cancels_per_min))

    @property
    def state(self) -> AccountActorState:
        return self._state

    @property
    def readiness(self) -> Readiness:
        return self._readiness

    @property
    def cancel_scheduler(self) -> CancelScheduler:
        return self._cancel_sched

    @property
    def fee_overflow_account_frozen(self) -> bool:
        return self._fee_overflow_account_frozen

    @property
    def scheduled_wakeups(self) -> dict[str, int]:
        """Pending per-parent algorithm wakeups (`parent_id -> wakeup_at_us`)."""
        return {pid: p.next_wakeup_us for pid, p in self._parents.items() if p.next_wakeup_us is not None}

    def update_cash_snapshot(self, snap: AccountCashSnapshot) -> None:
        self._cash_snap = snap
        if snap.obs_us is not None and snap.freshness == "FRESH":
            with self._journal.transaction() as uow:
                mark_covered_by_broker_obs(uow, self._cfg.account_id, snap.obs_us)

    def set_gateway_paused(self, paused: bool) -> None:
        self._gateway_paused = paused

    def set_draining(self) -> None:
        self._state = "DRAINING"

    def set_stopped(self) -> None:
        self._state = "STOPPED"

    def _refresh_actor_state(self) -> None:
        if self._state in ("DRAINING", "STOPPED"):
            return
        sess = self._broker.current_session(require_live=True)
        gate = orders.account_gate(self._journal.conn, self._cfg.account_id)
        if sess is not None and self._readiness is Readiness.READY and gate.open:
            self._state = "READY"
        else:
            self._state = "FROZEN"

    def _open_orders_for_book(
        self, conn: sqlite3.Connection, strategy_id: str, book_id: str
    ) -> list[tuple[int, str, str | None]]:
        rows = fetch_all(
            conn,
            "SELECT local_order_id, cid, gateway_order_uid FROM outbound_orders"
            " WHERE account_id = ? AND strategy_id = ? AND book_id = ? AND is_closed = 0",
            (self._cfg.account_id, strategy_id, book_id),
        )
        return [(as_int(r[0]), as_str(r[1]), as_opt_str(r[2])) for r in rows]

    def _enqueue_p1_cleanup(
        self, strategy_id: str, book_id: str, open_rows: list[tuple[int, str, str | None]], now_us: int
    ) -> int:
        """P1 cleanup cancels: at most one queued task per order, re-sent after a backlog-scaled gap with the
        order's latest `(cancel_key, attempt_no)` (never an already FAILED key)."""
        retry_us = self._cfg.cleanup_retry_ms * 1000 + 2 * self._cancel_sched.pending_count * self._per_cancel_us
        count = 0
        for oid, cid, gw_uid in open_rows:
            if self._cancel_sched.has_pending(oid, 1):
                continue
            last = self._p1_last_us.get(oid)
            if last is not None and now_us - last < retry_us:
                continue
            key = self._cancel_key_by_oid.get(oid)
            if key is None:
                _, day, actor_no, seq = parse_client_key(cid)
                key = (format_cancel_key(day, actor_no, seq), 1)
                self._cancel_key_by_oid[oid] = key
            self._cancel_sched.enqueue(
                CancelTask(
                    local_order_id=oid,
                    account_id=self._cfg.account_id,
                    strategy_id=strategy_id,
                    book_id=book_id,
                    cid=cid,
                    cancel_key=key[0],
                    attempt_no=key[1],
                    priority=1,
                    gateway_order_uid=gw_uid,
                )
            )
            self._p1_last_us[oid] = now_us
            count += 1
        return count

    # ------------------------------------------------------------------ superseded-target re-planning

    def _book_has_live_work(
        self, conn: sqlite3.Connection, strategy_id: str, book_id: str, exclude: tuple[int, int] | None = None
    ) -> bool:
        """An open (not aborted-before-send) order or an unsettled fill (exact qty and `_e4` amount) in the book."""
        sql = _LIVE_WORK_SQL
        args: list[object] = [self._cfg.account_id, strategy_id, book_id]
        if exclude is not None:
            sql += " AND NOT (generation = ? AND target_id = ?)"
            args += [exclude[0], exclude[1]]
        return fetch_one(conn, sql + " LIMIT 1", tuple(args)) is not None

    def book_busy(self, strategy_id: str, book_id: str) -> bool:
        """Intake must engage this actor: a superseded target awaits re-planning or the book has live work."""
        return (strategy_id, book_id) in self._replan or self._book_has_live_work(
            self._journal.conn, strategy_id, book_id
        )

    def _retire_parents(self, uow: UnitOfWork, strategy_id: str, book_id: str, keep: tuple[int, int]) -> list[str]:
        """Mark the book's in-memory parents of other targets CANCELLED; the caller drops them after commit."""
        retired: list[str] = []
        for pid, p in sorted(self._parents.items()):
            if p.strategy_id == strategy_id and p.book_id == book_id and (p.generation, p.target_id) != keep:
                uow.conn.execute(
                    "UPDATE parent_orders SET state = 'CANCELLED', updated_us = ?"
                    " WHERE parent_id = ? AND state = 'ACTIVE'",
                    (uow.now_us, pid),
                )
                retired.append(pid)
        return retired

    def _drop_parents(self, pids: Sequence[str]) -> None:
        gone = set(pids)
        for pid in gone:
            self._parents.pop(pid, None)
        for cid in [c for c, pid in self._cid_to_parent.items() if pid in gone]:
            del self._cid_to_parent[cid]

    def _target_active(self, conn: sqlite3.Connection, batch: AccountTargetBatch) -> bool:
        """The DB is the truth: the target is ACCEPTED/WORKING and is the book's active `(generation, target_id)`."""
        row = fetch_one(
            conn,
            "SELECT t.state, b.generation, b.active_target_id FROM strategy_targets t"
            " JOIN book_versions b ON b.strategy_id = t.strategy_id AND b.book_id = t.book_id"
            " WHERE t.strategy_id = ? AND t.book_id = ? AND t.generation = ? AND t.target_id = ?",
            (batch.strategy_id, batch.book_id, batch.generation, batch.target_id),
        )
        return (
            row is not None
            and as_str(row[0]) in ("ACCEPTED", "WORKING")
            and as_int(row[1]) == batch.generation
            and row[2] is not None
            and as_int(row[2]) == batch.target_id
        )

    def _prune_cleanup_tracking(self) -> None:
        for oid in list(self._p1_last_us.keys() | self._cancel_key_by_oid.keys()):
            row = orders.get_outbound(self._journal.conn, oid)
            if row is None or row.is_closed == 1:
                self._p1_last_us.pop(oid, None)
                self._cancel_key_by_oid.pop(oid, None)

    def _expire_pending(self, batch: AccountTargetBatch) -> None:
        with self._journal.transaction() as uow:
            uow.conn.execute(
                "UPDATE strategy_targets SET state = 'EXPIRED', abort_or_reject_code = 'TTL',"
                " state_ver = state_ver + 1, updated_us = ? WHERE strategy_id = ? AND book_id = ? AND generation = ?"
                " AND target_id = ? AND state IN ('ACCEPTED','WORKING')",
                (uow.now_us, batch.strategy_id, batch.book_id, batch.generation, batch.target_id),
            )
            uow.conn.execute(
                "UPDATE book_versions SET active_target_id = NULL, updated_us = ? WHERE strategy_id = ? AND book_id = ?"
                " AND generation = ? AND active_target_id = ?",
                (uow.now_us, batch.strategy_id, batch.book_id, batch.generation, batch.target_id),
            )
        self._commit_counter += 1

    def _replan_legs(self, conn: sqlite3.Connection, batch: AccountTargetBatch) -> list[AccountTargetLeg]:
        """FULL: the batch legs plus every settled position the target omits (desired 0, no limit price)."""
        legs = list(batch.legs)
        named = {leg.symbol for leg in legs}
        rows = fetch_all(
            conn,
            "SELECT symbol FROM book_ledger_positions WHERE account_id = ? AND strategy_id = ? AND book_id = ?"
            " AND total_qty != 0 ORDER BY symbol",
            (self._cfg.account_id, batch.strategy_id, batch.book_id),
        )
        legs += [AccountTargetLeg(as_str(r[0]), 0) for r in rows if as_str(r[0]) not in named]
        return legs

    def _leg_owned(self, conn: sqlite3.Connection, batch: AccountTargetBatch, symbol: str) -> bool:
        """An earlier re-plan of this very target already created the leg's parent."""
        for p in self._parents.values():
            if (p.strategy_id, p.book_id, p.symbol, p.generation, p.target_id) == (
                batch.strategy_id,
                batch.book_id,
                symbol,
                batch.generation,
                batch.target_id,
            ):
                return True
        pid = self._parent_id(batch, symbol)
        return fetch_one(conn, "SELECT 1 FROM parent_orders WHERE parent_id = ?", (pid,)) is not None

    def _replan_once(
        self, pend: _PendingReplan, now_us: int
    ) -> tuple[bool, list[tuple[_ActiveParent, orders.PreparedSlice, list[AlgoAction]]]]:
        """One re-planning pass in a single transaction; returns `(has_blocked, planned slices)`."""
        batch = pend.batch
        has_blocked = False
        planned: list[tuple[_ActiveParent, orders.PreparedSlice, list[AlgoAction]]] = []
        with self._journal.transaction() as uow:
            for leg in self._replan_legs(uow.conn, batch):
                res = plan_phase_a_leg(uow.conn, self._cfg.account_id, self._cfg.account_type, batch, leg)
                if res is None:
                    continue
                if isinstance(res, RuleError):
                    has_blocked = True
                    continue
                if self._leg_owned(uow.conn, batch, leg.symbol):
                    continue
                planned_slice = self._plan_single_slice(batch, res, uow.now_us)
                if planned_slice is None:
                    has_blocked = True
                    continue
                parent, action, rest = planned_slice
                opts = _SliceCommitOpts("PREPARED", False, res.phys_sellable_qty)
                prep, _, _ = self._commit_slice_in_uow(uow, parent, batch, action, opts)
                if prep is None:
                    has_blocked = True
                    continue
                planned.append((parent, prep, rest))
            if planned:
                uow.conn.execute(
                    "UPDATE strategy_targets SET state = 'WORKING', state_ver = state_ver + 1, updated_us = ?"
                    " WHERE strategy_id = ? AND book_id = ? AND generation = ? AND target_id = ?"
                    " AND state = 'ACCEPTED'",
                    (uow.now_us, batch.strategy_id, batch.book_id, batch.generation, batch.target_id),
                )
        self._commit_counter += 1
        return has_blocked, planned

    def _cleanup_pending(self, batch: AccountTargetBatch, now_us: int) -> bool:
        """True while older orders of the book are open or have unsettled fills (open ones get P1 cleanup)."""
        mine = (batch.generation, batch.target_id)
        conn = self._journal.conn
        if not self._book_has_live_work(conn, batch.strategy_id, batch.book_id, exclude=mine):
            return False
        rows = fetch_all(
            conn,
            "SELECT local_order_id, cid, gateway_order_uid FROM outbound_orders WHERE account_id = ?"
            " AND strategy_id = ? AND book_id = ? AND is_closed = 0 AND dispatch_state != 'ABORTED_BEFORE_SEND'"
            " AND NOT (generation = ? AND target_id = ?) ORDER BY local_order_id",
            (self._cfg.account_id, batch.strategy_id, batch.book_id, *mine),
        )
        open_rows = [(as_int(r[0]), as_str(r[1]), as_opt_str(r[2])) for r in rows]
        self._enqueue_p1_cleanup(batch.strategy_id, batch.book_id, open_rows, now_us)
        return True

    def _register_planned(
        self, planned: Sequence[tuple[_ActiveParent, orders.PreparedSlice, list[AlgoAction]]]
    ) -> None:
        for parent, prep, rest in planned:
            self._parents[parent.parent_id] = parent
            self._cid_to_parent[prep.cid] = parent.parent_id
            for extra in rest:
                if extra.kind == "SCHEDULE_WAKEUP" and extra.wakeup_at_us is not None:
                    parent.next_wakeup_us = extra.wakeup_at_us

    def _drive_superseded(self, now_us: int) -> list[DispatchResult]:
        """Re-plan superseding targets once the book's older orders are broker-terminal and every fill is settled.

        doc/03 §4.2: never after the target's deadline (EXPIRED instead); blocked legs retry every
        `replan_retry_ms`; slices are committed PREPARED and sent by the two-phase `dispatch_prepared`.
        """
        results: list[DispatchResult] = []
        if self._replan:
            self._prune_cleanup_tracking()
        conn = self._journal.conn
        for key in sorted(self._replan):
            pend = self._replan[key]
            batch = pend.batch
            if not self._target_active(conn, batch):
                del self._replan[key]
                continue
            if now_us >= batch.abs_deadline_us:
                self._expire_pending(batch)
                del self._replan[key]
                continue
            if now_us < pend.next_try_us:
                continue
            if self._cleanup_pending(batch, now_us):
                continue
            if self._state not in ("BOOTING", "REPLAYING", "DRAINING", "STOPPED"):
                self._refresh_actor_state()
            if self._state != "READY" or self._gateway_paused:
                pend.next_try_us = now_us + self._cfg.replan_retry_ms * 1000
                continue
            has_blocked, planned = self._replan_once(pend, now_us)
            self._register_planned(planned)
            if has_blocked:
                pend.next_try_us = now_us + self._cfg.replan_retry_ms * 1000
            else:
                del self._replan[key]
            if planned:
                results.append(
                    DispatchResult(
                        status="QUEUED",
                        local_order_ids=tuple(prep.local_order_id for _, prep, _ in planned),
                        cids=tuple(prep.cid for _, prep, _ in planned),
                        commit_count=1,
                    )
                )
        return results

    def _build_algo_context(
        self,
        parent: _ActiveParent,
        now_us: int,
        open_slots: int,
    ) -> AlgoContext | None:
        meta = self._ref.get_meta(parent.symbol)
        if (
            meta is None
            or meta.tick_e4 is None
            or meta.lot is None
            or meta.up_limit_e4 is None
            or meta.down_limit_e4 is None
        ):
            return None
        rows = fetch_all(
            self._journal.conn,
            "SELECT qty, filled_qty, settled_trade_qty, dispatch_state, is_closed FROM outbound_orders"
            " WHERE parent_id = ? AND dispatch_state != 'ABORTED_BEFORE_SEND'",
            (parent.parent_id,),
        )
        filled_sum = 0
        inflight_sum = 0
        unsettled_sum = 0
        unknown_sum = 0
        for qty_r, f_r, s_r, ds_r, cl_r in rows:
            qty = as_int(qty_r) if qty_r is not None else 0
            f = as_int(f_r)
            s = as_int(s_r)
            ds = as_str(ds_r)
            closed = as_int(cl_r) == 1
            filled_sum += s
            unsettled_sum += max(0, f - s)
            rem_o = 0 if closed else max(0, qty - max(f, s))
            if ds == "UNKNOWN":
                unknown_sum += rem_o
            else:
                inflight_sum += rem_o
        return AlgoContext(
            parent_id=parent.parent_id,
            account_id=self._cfg.account_id,
            symbol=parent.symbol,
            side=parent.side,
            params=parent.profile.params,
            profile=parent.profile,
            parent_qty=parent.parent_qty,
            filled_qty=filled_sum,
            in_flight_qty=inflight_sum,
            unsettled_fill_qty=unsettled_sum,
            unknown_qty=unknown_sum,
            open_slots_left=max(0, open_slots),
            lot=meta.lot,
            tick_e4=meta.tick_e4,
            limit_px_e4=parent.limit_px_e4,
            up_limit_e4=meta.up_limit_e4,
            down_limit_e4=meta.down_limit_e4,
            start_us=parent.start_us,
            abs_deadline_us=parent.abs_deadline_us,
            now_us=now_us,
        )

    def _parent_id(self, batch: AccountTargetBatch, symbol: str) -> str:
        """Unique per `(generation, target_id)`: `strat_switch` restarts target ids, so the generation is part of it."""
        return (
            f"{self._cfg.account_id}:{batch.strategy_id}:{batch.book_id}:g{batch.generation}:{batch.target_id}:{symbol}"
        )

    def _plan_single_slice(
        self,
        batch: AccountTargetBatch,
        plan: PhaseAPlan,
        now_us: int,
    ) -> tuple[_ActiveParent, AlgoAction, list[AlgoAction]] | None:
        parent_id = self._parent_id(batch, plan.symbol)
        algo = create_algo(batch.profile.params)
        parent = _ActiveParent(
            parent_id=parent_id,
            strategy_id=batch.strategy_id,
            book_id=batch.book_id,
            generation=batch.generation,
            target_id=batch.target_id,
            conn_gen=batch.conn_gen,
            symbol=plan.symbol,
            side=plan.side,
            biz=plan.biz,
            group=plan.group,
            parent_qty=plan.order_qty,
            limit_px_e4=plan.limit_px_e4,
            profile=batch.profile,
            algo=algo,
            start_us=now_us,
            abs_deadline_us=batch.abs_deadline_us,
            allocation_e4=batch.allocation_e4,
            phys_sellable_qty=plan.phys_sellable_qty,
        )
        ctx = self._build_algo_context(parent, now_us, self._cfg.max_open_orders)
        if ctx is None:
            return None
        quote, _ = self._ref.get_quote(plan.symbol)
        actions = list(algo.on_quote(ctx, quote) if quote is not None else algo.on_start(ctx))
        emits = [a for a in actions if a.kind == "EMIT_SLICE" and a.qty is not None and a.price_e4 is not None]
        if len(emits) != 1:
            return None
        rest = [a for a in actions if a is not emits[0]]
        return parent, emits[0], rest

    def _build_pre_dispatch_input(
        self,
        parent: _ActiveParent,
        price_e4: int,
        now_us: int,
        *,
        allow_fast_path_target: bool,
    ) -> PreDispatchInput:
        quote, qgen = self._ref.get_quote(parent.symbol)
        meta = self._ref.get_meta(parent.symbol)
        sess = self._broker.current_session(require_live=True)
        return PreDispatchInput(
            strategy_id=parent.strategy_id,
            book_id=parent.book_id,
            account_id=self._cfg.account_id,
            symbol=parent.symbol,
            side=parent.side,
            entity_id=self._cfg.entity_id,
            conn_gen=parent.conn_gen,
            expected_conn_gen=self._lease_lookup(parent.strategy_id),
            generation=parent.generation,
            target_id=parent.target_id,
            abs_deadline_us=parent.abs_deadline_us,
            now_us=now_us,
            session=sess,
            expected_conn_instance=sess.conn_instance if sess is not None else None,
            ref_healthy=self._ref.healthy,
            ref_gen=self._ref.ref_gen,
            expected_ref_gen=qgen,
            quote=quote,
            max_quote_age_ms=parent.profile.max_quote_age_ms,
            meta=meta,
            price_e4=price_e4,
            limit_px_e4=parent.limit_px_e4,
            allow_fast_path_target=allow_fast_path_target,
            gateway_paused=self._gateway_paused,
            fee_overflow_account_frozen=self._fee_overflow_account_frozen,
            fee_overflow_book_frozen=(parent.strategy_id, parent.book_id) in self._fee_overflow_frozen_books,
            is_opening=parent.side is Side.BUY,
        )

    def _commit_slice_in_uow(
        self,
        uow: UnitOfWork,
        parent: _ActiveParent,
        batch: AccountTargetBatch | None,
        action: AlgoAction,
        opts: _SliceCommitOpts,
    ) -> tuple[orders.PreparedSlice | None, BlockedReason | None, str]:
        px = action.price_e4 or 0
        qty = action.qty or 0
        pre = self._build_pre_dispatch_input(parent, px, uow.now_us, allow_fast_path_target=opts.accept_target_now)
        decision = check_nine_items(uow.conn, pre)
        if not decision.ok:
            return None, decision.blocked or BlockedReason.ACCOUNT_GATE_CLOSED, decision.detail

        meta = self._ref.get_meta(parent.symbol)
        worst_px: int | None = None
        if isinstance(parent.profile.params, LimitWithChaseParams) and parent.side is Side.BUY:
            ctx = self._build_algo_context(parent, uow.now_us, self._cfg.max_open_orders)
            if ctx is not None:
                worst_px = worst_buy_reserve_price_e4(ctx)

        res_out = evaluate_reservation(
            uow.conn,
            ReserveRequest(
                account_id=self._cfg.account_id,
                account_type=self._cfg.account_type,
                strategy_id=parent.strategy_id,
                book_id=parent.book_id,
                symbol=parent.symbol,
                biz=parent.biz,
                side=parent.side,
                qty=qty,
                price_e4=px,
                fee_schedule=self._cfg.fee_schedule,
                allocation_e4=parent.allocation_e4,
                t0=bool(meta.t0) if meta is not None else False,
                worst_price_e4=worst_px,
                phys_sellable_qty=opts.phys_sellable_qty,
            ),
            self._cash_snap,
        )
        if not res_out.ok:
            return None, res_out.blocked or BlockedReason.QUOTA, res_out.detail

        if opts.accept_target_now and batch is not None:
            orders.accept_target(
                uow,
                orders.TargetSpec(
                    strategy_id=batch.strategy_id,
                    book_id=batch.book_id,
                    generation=batch.generation,
                    target_id=batch.target_id,
                    mode="FULL",
                    resolved_exec=parent.profile.name,
                    asof_us=batch.asof_us,
                    ttl_ms=batch.ttl_ms,
                    abs_deadline_us=batch.abs_deadline_us,
                    orig_ack="ACCEPTED",
                    payload=batch.payload,
                ),
            )
            uow.conn.execute(
                "UPDATE strategy_targets SET state = 'WORKING', state_ver = state_ver + 1, updated_us = ?"
                " WHERE strategy_id = ? AND book_id = ? AND generation = ? AND target_id = ?",
                (uow.now_us, batch.strategy_id, batch.book_id, batch.generation, batch.target_id),
            )

        if opts.create_parent_now:
            pcanon = params_canonical(parent.profile.params)
            orders.create_parent(
                uow,
                orders.ParentOrderSpec(
                    parent_id=parent.parent_id,
                    account_id=self._cfg.account_id,
                    strategy_id=parent.strategy_id,
                    book_id=parent.book_id,
                    trading_day=self._cfg.trading_day,
                    symbol=parent.symbol,
                    biz=parent.biz.value,
                    profile_id=parent.profile.profile_id or parent.profile.name,
                    merge_key=parent.parent_id,
                    resolved_exec=parent.profile.name,
                    abs_deadline_us=parent.abs_deadline_us,
                    total_qty=parent.parent_qty,
                    params_canonical=pcanon,
                ),
            )
        parent.slice_seq += 1
        prep = orders.prepare_slice(
            uow,
            orders.SliceIntent(
                parent_id=parent.parent_id,
                slice_idx=parent.slice_seq,
                account_id=self._cfg.account_id,
                strategy_id=parent.strategy_id,
                book_id=parent.book_id,
                generation=parent.generation,
                target_id=parent.target_id,
                trading_day=self._cfg.trading_day,
                symbol=parent.symbol,
                side=parent.side.value,
                entity_id=self._cfg.entity_id,
                biz=parent.biz.value,
                qty=qty,
                broker_session_gen=self._session_gen,
                conn_gen=parent.conn_gen,
                abs_deadline_us=parent.abs_deadline_us,
                price_e4=px,
                price_type=PriceType.LIMIT.value,
                biz_group=parent.group.value,
                profile_id=parent.profile.profile_id or parent.profile.name,
                algo_name=parent.algo.name,
                dispatch_state=opts.dispatch_state,
                reservation=orders.ReservationSpec(
                    account_type=self._cfg.account_type.value,
                    reserved_cash_e4=res_out.reserved_cash_e4,
                    reserved_fee_e4=res_out.reserved_fee_e4,
                    reserved_sell_qty=res_out.reserved_sell_qty,
                    obs_freshness=self._cash_snap.freshness,
                ),
                allocation=orders.SliceAllocation(priority_rank=1, max_qty=qty),
            ),
        )
        return prep, None, ""

    async def _send_dispatched_order(
        self,
        parent: _ActiveParent,
        prep: orders.PreparedSlice,
        qty: int,
        price_e4: int,
        committed_conn_instance: str,
    ) -> DispatchResult:
        # Zero-await synchronous post-commit recheck (doc/03 §3.2)
        quote, _ = self._ref.get_quote(parent.symbol)
        live_sess = self._broker.current_session(require_live=True)
        recheck_err = check_post_commit(
            PostCommitRecheck(
                now_us=self._clock(),
                abs_deadline_us=parent.abs_deadline_us,
                quote=quote,
                max_quote_age_ms=parent.profile.max_quote_age_ms,
                current_session=live_sess,
                committed_conn_instance=committed_conn_instance,
            )
        )
        if recheck_err is not None or live_sess is None:
            with self._journal.transaction() as uow:
                orders.abort_before_send(uow, prep.local_order_id)
            self._commit_counter += 1
            return DispatchResult(
                status="ABORTED",
                local_order_ids=(prep.local_order_id,),
                cids=(prep.cid,),
                detail=recheck_err or "no_session",
                commit_count=self._commit_counter,
            )

        req = OrderRequest(
            cid=prep.cid,
            account_id=self._cfg.account_id,
            biz=parent.biz,
            symbol=parent.symbol,
            qty=qty,
            price_type=PriceType.LIMIT,
            price_e4=price_e4,
        )
        try:
            outcome: PlaceOutcome = await self._broker.place(req, session=live_sess)
        except BaseException as exc:
            # In-doubt send: fail closed immediately (UNKNOWN + MANUAL_HOLD barrier + FROZEN; doc/03 §3.2)
            with self._journal.transaction() as uow:
                orders.mark_unknown(uow, prep.local_order_id)
            self._commit_counter += 1
            self._state = "FROZEN"
            if isinstance(exc, Exception):
                return DispatchResult(
                    status="UNKNOWN",
                    local_order_ids=(prep.local_order_id,),
                    cids=(prep.cid,),
                    blocked=(BlockedReason.ACCOUNT_GATE_CLOSED,),
                    detail=f"place_exception:{type(exc).__name__}",
                    commit_count=self._commit_counter,
                )
            raise
        if isinstance(outcome, Placed):
            followups: list[AlgoAction] = []
            with self._journal.transaction() as uow:
                orders.apply_order_fact(
                    uow,
                    orders.OrderProjection(
                        local_order_id=prep.local_order_id,
                        gateway_order_uid=outcome.order.broker_order_id or prep.cid,
                        gateway_version=outcome.order.version,
                        gateway_state=outcome.order.state.value,
                        source=outcome.order.state_source.value,
                        terminal=outcome.order.state.is_terminal,
                        filled_qty=outcome.order.filled_qty,
                        filled_amount_e4=outcome.order.filled_amount_e4,
                    ),
                )
                if outcome.order.state.is_terminal and outcome.order.state_source.value == "BROKER":
                    sync_reservation_after_terminal(uow, prep.local_order_id)
                followups.extend(self._notify_parent_slice(uow, prep.local_order_id, prep.cid, outcome.order.state))
            self._commit_counter += 1
            if followups:
                await self._execute_algo_actions(parent, followups)
            return DispatchResult(
                status="FAST_PATH_SENT",
                local_order_ids=(prep.local_order_id,),
                cids=(prep.cid,),
                commit_count=self._commit_counter,
            )
        if isinstance(outcome, NotSent):
            with self._journal.transaction() as uow:
                orders.abort_before_send(uow, prep.local_order_id)
            self._commit_counter += 1
            return DispatchResult(
                status="ABORTED",
                local_order_ids=(prep.local_order_id,),
                cids=(prep.cid,),
                detail=f"{outcome.source}:{outcome.code}",
                commit_count=self._commit_counter,
            )
        # Unknown -> same-txn MANUAL_HOLD unknown_order barrier, keep reserve & lock, FROZEN!
        with self._journal.transaction() as uow:
            orders.mark_unknown(uow, prep.local_order_id)
        self._commit_counter += 1
        self._state = "FROZEN"
        return DispatchResult(
            status="UNKNOWN",
            local_order_ids=(prep.local_order_id,),
            cids=(prep.cid,),
            blocked=(BlockedReason.ACCOUNT_GATE_CLOSED,),
            detail=f"{outcome.source}:{outcome.code}",
            commit_count=self._commit_counter,
        )

    def _enqueue_algo_cancel(self, parent: _ActiveParent, action: AlgoAction) -> None:
        if action.slice_cid is None:
            return
        row = fetch_one(
            self._journal.conn,
            "SELECT local_order_id, gateway_order_uid FROM outbound_orders"
            " WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ? AND cid = ? AND is_closed = 0",
            (*self._journal.domain.as_tuple(), action.slice_cid),
        )
        if row is None:
            return
        _, day, actor_no, seq = parse_client_key(action.slice_cid)
        prio = cast(CancelPriority, action.cancel_priority)
        self._cancel_sched.enqueue(
            CancelTask(
                local_order_id=as_int(row[0]),
                account_id=self._cfg.account_id,
                strategy_id=parent.strategy_id,
                book_id=parent.book_id,
                cid=action.slice_cid,
                cancel_key=format_cancel_key(day, actor_no, seq),
                attempt_no=1,
                priority=prio,
                gateway_order_uid=as_opt_str(row[1]),
            )
        )

    async def _emit_followon_slice(self, parent: _ActiveParent, action: AlgoAction) -> DispatchResult:
        live_sess = self._broker.current_session(require_live=True)
        committed_ci = live_sess.conn_instance if live_sess is not None else ""
        opts = _SliceCommitOpts("DISPATCHING", False, parent.phys_sellable_qty, create_parent_now=False)
        with self._journal.transaction() as uow:
            prep, blk, detail = self._commit_slice_in_uow(uow, parent, None, action, opts)
        if prep is None:
            return DispatchResult(status="BLOCKED", blocked=(blk or BlockedReason.ACCOUNT_GATE_CLOSED,), detail=detail)
        self._commit_counter += 1
        self._cid_to_parent[prep.cid] = parent.parent_id
        return await self._send_dispatched_order(parent, prep, action.qty or 0, action.price_e4 or 0, committed_ci)

    async def _execute_algo_actions(
        self,
        parent: _ActiveParent,
        actions: Sequence[AlgoAction],
    ) -> list[DispatchResult]:
        results: list[DispatchResult] = []
        for action in actions:
            if action.kind == "SCHEDULE_WAKEUP" and action.wakeup_at_us is not None:
                parent.next_wakeup_us = action.wakeup_at_us
            elif action.kind == "CANCEL_SLICE":
                self._enqueue_algo_cancel(parent, action)
            elif action.kind == "EMIT_SLICE" and action.qty is not None and action.price_e4 is not None:
                results.append(await self._emit_followon_slice(parent, action))
            elif action.kind == "FINISH":
                parent.next_wakeup_us = None
                with self._journal.transaction() as uow:
                    uow.conn.execute(
                        "UPDATE parent_orders SET state = 'DONE', updated_us = ? WHERE parent_id = ?",
                        (uow.now_us, parent.parent_id),
                    )
                self._parents.pop(parent.parent_id, None)
        return results

    async def on_quote(self, quote: Quote) -> list[DispatchResult]:
        """Deliver a REFERENCE quote to RefCache and drive all active parents for `quote.symbol`."""
        await self._ref.on_quote(quote)
        now_us = self._clock()
        results: list[DispatchResult] = []
        for pid in sorted(self._parents):
            parent = self._parents.get(pid)
            if parent is None or parent.symbol != quote.symbol:
                continue
            ctx = self._build_algo_context(parent, now_us, self._cfg.max_open_orders)
            if ctx is None:
                continue
            actions = parent.algo.on_quote(ctx, quote)
            if actions:
                results.extend(await self._execute_algo_actions(parent, actions))
        return results

    async def on_timer(self, now_us: int) -> list[DispatchResult]:
        """Re-plan superseded targets, then advance active ExecAlgo timers at `now_us` (wakeups, TTL, chase)."""
        results: list[DispatchResult] = self._drive_superseded(now_us)
        for pid in sorted(self._parents):
            parent = self._parents.get(pid)
            if parent is None:
                continue
            if parent.next_wakeup_us is not None and now_us >= parent.next_wakeup_us:
                parent.next_wakeup_us = None
            ctx = self._build_algo_context(parent, now_us, self._cfg.max_open_orders)
            if ctx is None:
                continue
            actions = parent.algo.on_timer(ctx, now_us)
            if actions:
                results.extend(await self._execute_algo_actions(parent, actions))
        return results

    async def _run_fast_path(self, batch: AccountTargetBatch, plan: PhaseAPlan, now_us: int) -> DispatchResult:
        planned = self._plan_single_slice(batch, plan, now_us)
        if planned is None:
            return DispatchResult(status="BLOCKED", blocked=(BlockedReason.REF_UNAVAILABLE,), detail="no_slice")
        parent, action, rest_actions = planned
        live_sess = self._broker.current_session(require_live=True)
        committed_ci = live_sess.conn_instance if live_sess is not None else ""
        opts = _SliceCommitOpts("DISPATCHING", True, plan.phys_sellable_qty)
        with self._journal.transaction() as uow:
            prep, blk, detail = self._commit_slice_in_uow(uow, parent, batch, action, opts)
        if prep is None:
            return DispatchResult(status="BLOCKED", blocked=(blk or BlockedReason.ACCOUNT_GATE_CLOSED,), detail=detail)
        self._commit_counter += 1
        self._parents[parent.parent_id] = parent
        self._cid_to_parent[prep.cid] = parent.parent_id
        for extra in rest_actions:
            if extra.kind == "SCHEDULE_WAKEUP" and extra.wakeup_at_us is not None:
                parent.next_wakeup_us = extra.wakeup_at_us
        return await self._send_dispatched_order(parent, prep, action.qty or 0, action.price_e4 or 0, committed_ci)

    def _run_queued_path(self, batch: AccountTargetBatch, plans: list[PhaseAPlan]) -> DispatchResult:
        oids: list[int] = []
        cids: list[str] = []
        with self._journal.transaction() as uow:
            orders.accept_target(
                uow,
                orders.TargetSpec(
                    strategy_id=batch.strategy_id,
                    book_id=batch.book_id,
                    generation=batch.generation,
                    target_id=batch.target_id,
                    mode="FULL",
                    resolved_exec=batch.profile.name,
                    asof_us=batch.asof_us,
                    ttl_ms=batch.ttl_ms,
                    abs_deadline_us=batch.abs_deadline_us,
                    orig_ack="ACCEPTED",
                    payload=batch.payload,
                ),
            )
            for plan in plans:
                planned = self._plan_single_slice(batch, plan, uow.now_us)
                if planned is None:
                    continue
                parent, action, rest_actions = planned
                opts = _SliceCommitOpts("PREPARED", False, plan.phys_sellable_qty)
                prep, _, _ = self._commit_slice_in_uow(uow, parent, batch, action, opts)
                if prep is not None:
                    oids.append(prep.local_order_id)
                    cids.append(prep.cid)
                    self._parents[parent.parent_id] = parent
                    self._cid_to_parent[prep.cid] = parent.parent_id
                    for extra in rest_actions:
                        if extra.kind == "SCHEDULE_WAKEUP" and extra.wakeup_at_us is not None:
                            parent.next_wakeup_us = extra.wakeup_at_us
        self._commit_counter += 1
        if not oids:
            return DispatchResult(status="BLOCKED", blocked=(BlockedReason.QUOTA,), detail="all_slices_blocked")
        return DispatchResult(status="QUEUED", local_order_ids=tuple(oids), cids=tuple(cids), commit_count=1)

    @staticmethod
    def _target_spec(batch: AccountTargetBatch) -> orders.TargetSpec:
        return orders.TargetSpec(
            strategy_id=batch.strategy_id,
            book_id=batch.book_id,
            generation=batch.generation,
            target_id=batch.target_id,
            mode="FULL",
            resolved_exec=batch.profile.name,
            asof_us=batch.asof_us,
            ttl_ms=batch.ttl_ms,
            abs_deadline_us=batch.abs_deadline_us,
            orig_ack="ACCEPTED",
            payload=batch.payload,
        )

    def _supersede(self, batch: AccountTargetBatch, now_us: int) -> DispatchResult:
        """Live work in the book: accept, void never-sent PREPARED slices, retire the other targets' parents, P1
        the open orders and leave the target pending until `_drive_superseded` re-plans it (doc/03 §4.2)."""
        sid, book = batch.strategy_id, batch.book_id
        with self._journal.transaction() as uow:
            orders.accept_target(uow, self._target_spec(batch))
            prepared = fetch_all(
                uow.conn,
                "SELECT local_order_id FROM outbound_orders WHERE account_id = ? AND strategy_id = ? AND book_id = ?"
                " AND dispatch_state = 'PREPARED' ORDER BY local_order_id",
                (self._cfg.account_id, sid, book),
            )
            for r in prepared:
                orders.abort_before_send(uow, as_int(r[0]))
            retired = self._retire_parents(uow, sid, book, keep=(batch.generation, batch.target_id))
        self._commit_counter += 1
        self._drop_parents(retired)
        open_rows = self._open_orders_for_book(self._journal.conn, sid, book)
        self._enqueue_p1_cleanup(sid, book, open_rows, now_us)
        self._replan[(sid, book)] = _PendingReplan(batch, next_try_us=now_us)
        return DispatchResult(status="SUPERSEDING", detail=f"p1_cancelling={len(open_rows)}", commit_count=1)

    def _settle_replaced_pending(self, batch: AccountTargetBatch) -> None:
        """The new target is active on a clean book: drop the stale pending target and retire its parents."""
        key = (batch.strategy_id, batch.book_id)
        if not self._target_active(self._journal.conn, batch):
            return
        self._replan.pop(key, None)
        if any(p.strategy_id == key[0] and p.book_id == key[1] for p in self._parents.values()):
            with self._journal.transaction() as uow:
                retired = self._retire_parents(uow, key[0], key[1], keep=(batch.generation, batch.target_id))
            self._commit_counter += 1
            self._drop_parents(retired)

    async def submit_target_batch(self, batch: AccountTargetBatch) -> DispatchResult:
        """Accept a routed per-account target batch: superseding (live work) or fast / queued path (clean book)."""
        self._commit_counter = 0
        now_us = self._clock()
        if self._book_has_live_work(self._journal.conn, batch.strategy_id, batch.book_id):
            return self._supersede(batch, now_us)

        plans: list[PhaseAPlan] = []
        for leg in batch.legs:
            res = plan_phase_a_leg(self._journal.conn, self._cfg.account_id, self._cfg.account_type, batch, leg)
            if isinstance(res, RuleError):
                return DispatchResult(
                    status="BLOCKED", blocked=(BlockedReason.UNSUPPORTED,), detail=res.detail or res.code
                )
            if res is not None:
                plans.append(res)
        if not plans:
            if (batch.strategy_id, batch.book_id) in self._replan:
                # Zero delta, but the pending target must still be replaced by this one.
                with self._journal.transaction() as uow:
                    orders.accept_target(uow, self._target_spec(batch))
                self._commit_counter += 1
                self._settle_replaced_pending(batch)
                return DispatchResult(status="NOOP", detail="zero_delta", commit_count=self._commit_counter)
            return DispatchResult(status="NOOP", detail="zero_delta")
        if len(plans) == 1 and batch.prefer_fast_path:
            result = await self._run_fast_path(batch, plans[0], now_us)
        else:
            result = self._run_queued_path(batch, plans)
        self._settle_replaced_pending(batch)
        return result

    async def dispatch_prepared(self, local_order_id: int) -> DispatchResult:
        """Two-phase wakeup: re-run all 9 checks, commit PREPARED -> DISPATCHING, then place."""
        self._commit_counter = 0
        row = fetch_one(
            self._journal.conn,
            "SELECT parent_id, cid, qty, price_e4, reservation_id FROM outbound_orders"
            " WHERE local_order_id = ? AND dispatch_state = 'PREPARED'",
            (local_order_id,),
        )
        if row is None:
            return DispatchResult(status="NOOP", detail="not_prepared")
        parent_id, cid, qty, px, res_id = as_str(row[0]), as_str(row[1]), as_int(row[2]), as_int(row[3]), as_int(row[4])
        parent = self._parents.get(parent_id)
        if parent is None:
            return DispatchResult(
                status="BLOCKED", blocked=(BlockedReason.ACCOUNT_GATE_CLOSED,), detail="parent_missing"
            )

        live_sess = self._broker.current_session(require_live=True)
        committed_ci = live_sess.conn_instance if live_sess is not None else ""
        with self._journal.transaction() as uow:
            pre = self._build_pre_dispatch_input(parent, px, uow.now_us, allow_fast_path_target=False)
            dec = check_nine_items(uow.conn, pre)
            if not dec.ok:
                orders.abort_before_send(uow, local_order_id)
                return DispatchResult(
                    status="ABORTED",
                    local_order_ids=(local_order_id,),
                    cids=(cid,),
                    blocked=(dec.blocked or BlockedReason.ACCOUNT_GATE_CLOSED,),
                    detail=dec.detail,
                )
            orders.mark_dispatching(uow, local_order_id)
        self._commit_counter += 1
        prep = orders.PreparedSlice(local_order_id=local_order_id, cid=cid, reservation_id=res_id)
        return await self._send_dispatched_order(parent, prep, qty, px, committed_ci)

    def _classify_cancel_outcome(self, outcome: CancelOutcome, task: CancelTask, now_us: int) -> str:
        if isinstance(outcome, CancelAck):
            return f"ACK:{outcome.cancel_state.value}"
        if isinstance(outcome, NotSent) and outcome.code == "E_RISK_CANCEL_RATE":
            self._cancel_sched.requeue_rate_limited(
                task, retry_after_us=now_us + self._cfg.rate_limit_backoff_ms * 1000
            )
            return "RETRY_RATE_LIMITED"
        if isinstance(outcome, Unknown):
            return "CANCEL_UNKNOWN"
        return f"NOT_SENT:{outcome.code}"

    async def process_next_cancel(self) -> str | None:
        """Pop one cancel from CancelScheduler, enforce C1/C2 fence, and call BrokerPort.cancel."""
        now_us = self._clock()
        gate = orders.account_gate(self._journal.conn, self._cfg.account_id)
        task = self._cancel_sched.pop_next(
            now_us=now_us,
            allow_p2=self._readiness is Readiness.READY,
            allow_p3=self._readiness is Readiness.READY and gate.open,
        )
        if task is None:
            return None
        row = orders.get_outbound(self._journal.conn, task.local_order_id)
        is_closed = row is None or row.is_closed == 1
        sess = self._broker.current_session(require_live=task.priority in (2, 3))
        fence_err = check_cancel_fence(
            task.priority,
            CancelFenceContext(
                session=sess,
                readiness=self._readiness,
                gate_open=gate.open,
                is_closed=is_closed,
                state_source=row.gateway_state_source if row else None,
            ),
        )
        if fence_err is not None or sess is None:
            return f"FENCED:{fence_err}"

        try:
            outcome = await self._broker.cancel(
                CancelRequest(
                    cancel_key=task.cancel_key,
                    account_id=task.account_id,
                    cid=task.cid,
                    gateway_order_uid=task.gateway_order_uid,
                ),
                session=sess,
            )
        except BaseException as exc:
            with self._journal.transaction() as uow:
                barriers.open_barrier(
                    uow,
                    barriers.BarrierSpec(
                        account_id=self._cfg.account_id,
                        reason="unknown_order",
                        state="MANUAL_HOLD",
                        evidence={"cancel_key": task.cancel_key, "cid": task.cid, "error": type(exc).__name__},
                    ),
                )
            self._state = "FROZEN"
            if isinstance(exc, Exception):
                return f"CANCEL_UNKNOWN:{type(exc).__name__}"
            raise
        return self._classify_cancel_outcome(outcome, task, now_us)

    # ------------------------------------------------------------------ BrokerEventSink.on_fact

    def _notify_parent_slice(
        self,
        uow: UnitOfWork,
        local_order_id: int,
        cid: str,
        order_state: OrderState,
    ) -> list[AlgoAction]:
        pid = self._cid_to_parent.get(cid)
        if pid is None or pid not in self._parents:
            return []
        parent = self._parents[pid]
        ctx = self._build_algo_context(parent, uow.now_us, self._cfg.max_open_orders)
        if ctx is None:
            return []
        res_row = fetch_one(
            uow.conn,
            "SELECT r.state, o.qty, o.filled_qty FROM outbound_orders o"
            " JOIN reservations r ON r.reservation_id = o.reservation_id WHERE o.local_order_id = ?",
            (local_order_id,),
        )
        rel = res_row is not None and as_str(res_row[0]) == "RELEASED"
        oqty = as_int(res_row[1]) if res_row and res_row[1] is not None else 0
        filled = as_int(res_row[2]) if res_row else 0
        ev = SliceEvent(
            slice_cid=cid,
            state=order_state,
            filled_qty=filled,
            open_qty=max(0, oqty - filled),
            reservation_released=rel,
            ts_us=uow.now_us,
        )
        return list(parent.algo.on_slice_update(ctx, ev))

    def _handle_order_fact(self, uow: UnitOfWork, fact: OrderFact) -> tuple[_ActiveParent, list[AlgoAction]] | None:
        if fact.cid is None:
            return None
        row = fetch_one(
            uow.conn,
            "SELECT local_order_id, qty FROM outbound_orders"
            " WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ? AND cid = ?",
            (*uow.domain.as_tuple(), fact.cid),
        )
        if row is None:
            return None
        oid = as_int(row[0])
        orders.apply_order_fact(
            uow,
            orders.OrderProjection(
                local_order_id=oid,
                gateway_order_uid=fact.broker_order_id or fact.cid,
                gateway_version=fact.version,
                gateway_state=fact.state.value,
                source=fact.state_source.value,
                terminal=fact.state.is_terminal,
                filled_qty=fact.filled_qty,
                filled_amount_e4=fact.filled_amount_e4,
            ),
        )
        if fact.state.is_terminal and fact.state_source.value == "BROKER":
            sync_reservation_after_terminal(uow, oid)
        actions = self._notify_parent_slice(uow, oid, fact.cid, fact.state)
        pid = self._cid_to_parent.get(fact.cid)
        if actions and pid is not None and pid in self._parents:
            return self._parents[pid], actions
        return None

    def _handle_trade_fact(self, uow: UnitOfWork, fact: TradeFact) -> tuple[_ActiveParent, list[AlgoAction]] | None:
        if fact.cid is None:
            return None
        row = fetch_one(
            uow.conn,
            "SELECT local_order_id, strategy_id, book_id, biz FROM outbound_orders"
            " WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ? AND cid = ?",
            (*uow.domain.as_tuple(), fact.cid),
        )
        if row is None:
            return None
        oid, sid, bid, biz_s = as_int(row[0]), as_str(row[1]), as_str(row[2]), as_str(row[3])
        side = biz_side(OrderBiz(biz_s))
        meta = self._ref.get_meta(fact.symbol)
        t0 = bool(meta.t0) if meta is not None else False
        est_fee = fee_est_e4(
            self._cfg.fee_schedule,
            "BUY" if side is Side.BUY else "SELL",
            fact.price_e4,
            fact.qty,
        )
        out = apply_fill(
            uow,
            FillInput(
                trade=orders.TradeSpec(
                    account_id=self._cfg.account_id,
                    trading_day=fact.trade_key.trading_day,
                    exchange=fact.trade_key.exchange,
                    broker_trade_id=fact.trade_key.broker_trade_id,
                    broker_order_id=fact.trade_key.broker_order_id,
                    symbol=fact.symbol,
                    price_e4=fact.price_e4,
                    qty=fact.qty,
                    amount_e4=fact.amount_e4,
                    segment=fact.coord.segment,
                    epoch=fact.coord.epoch,
                    trade_uid=fact.trade_uid,
                    cid=fact.cid,
                    side=side.value,
                ),
                strategy_id=sid,
                book_id=bid,
                side=side,
                t0=t0,
                fee_est_e4=est_fee,
                commission_obs_e4=fact.commission_obs_e4,
                local_order_id=oid,
            ),
        )
        if out.over_alloc:
            self._state = "FROZEN"
            return None
        if out.fee_overflow_tier in ("A", "AB"):
            self._fee_overflow_account_frozen = True
        if out.fee_overflow_tier in ("B", "AB"):
            self._fee_overflow_frozen_books.add((sid, bid))

        # If this fill completed settlement for an already-closed terminal slice, notify the algo now!
        orow = fetch_one(
            uow.conn,
            "SELECT is_closed, gateway_state FROM outbound_orders WHERE local_order_id = ?",
            (oid,),
        )
        if orow is not None and as_int(orow[0]) == 1 and orow[1] is not None:
            actions = self._notify_parent_slice(uow, oid, fact.cid, OrderState(as_str(orow[1])))
            pid = self._cid_to_parent.get(fact.cid)
            if actions and pid is not None and pid in self._parents:
                return self._parents[pid], actions
        return None

    def _handle_cancel_result_fact(self, uow: UnitOfWork, fact: CancelResultFact) -> None:
        if fact.cancel_state is CancelState.FAILED and fact.cid is not None:
            row = fetch_one(
                uow.conn,
                "SELECT local_order_id, strategy_id, book_id, gateway_order_uid FROM outbound_orders"
                " WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ? AND cid = ? AND is_closed = 0",
                (*uow.domain.as_tuple(), fact.cid),
            )
            if row is not None:
                # CancelState.FAILED -> bump attempt_no with fresh cancel_key (doc/03 §7)
                fresh_cid = orders.allocate_cid(uow, self._cfg.account_id, self._cfg.trading_day)
                _, day, actor_no, seq = parse_client_key(fresh_cid)
                fresh_key = format_cancel_key(day, actor_no, seq)
                # Every later P1 re-send of this order reuses the fresh attempt-2 key, never the FAILED one.
                self._cancel_key_by_oid[as_int(row[0])] = (fresh_key, 2)
                self._cancel_sched.enqueue(
                    CancelTask(
                        local_order_id=as_int(row[0]),
                        account_id=self._cfg.account_id,
                        strategy_id=as_str(row[1]),
                        book_id=as_str(row[2]),
                        cid=fact.cid,
                        cancel_key=fresh_key,
                        attempt_no=2,
                        priority=1,
                        gateway_order_uid=as_opt_str(row[3]),
                    )
                )

    def _dispatch_inbox_fact(
        self,
        uow: UnitOfWork,
        fact: OrderFact | TradeFact | CancelResultFact | ResyncFact,
    ) -> tuple[_ActiveParent, list[AlgoAction]] | None:
        if isinstance(fact, ResyncFact):
            streams.on_resync(
                uow,
                streams.ResyncSpec(
                    account_id=fact.coord.account_id,
                    reason=fact.reason,
                    next_seq=fact.next_seq,
                    epoch=fact.coord.epoch,
                    continuity_provable=False,
                    observe_all=self._auth_observe_all if fact.reason == "VISIBILITY_CHANGED" else None,
                ),
            )
            self._state = "RECONCILING"
            return None
        if isinstance(fact, OrderFact):
            return self._handle_order_fact(uow, fact)
        if isinstance(fact, TradeFact):
            return self._handle_trade_fact(uow, fact)
        self._handle_cancel_result_fact(uow, fact)
        return None

    async def on_fact(self, fact: BrokerFact) -> None:
        """Process one BrokerFact in a single synchronous Journal transaction (doc/04 §3.4)."""
        if isinstance(fact, SessionFact):
            self._session_gen = fact.session_gen
            if fact.state in ("CONNECTING", "CLOSED"):
                self._ref.on_reconnect()
                self._state = "FROZEN"
            elif fact.state == "AUTHENTICATED":
                self._state = "REPLAYING"
            else:
                self._refresh_actor_state()
            return

        if isinstance(fact, ReadinessFact):
            self._readiness = fact.readiness
            self._readiness_ver = fact.state_ver
            self._refresh_actor_state()
            return

        if isinstance(fact, ReplayDoneFact):
            with self._journal.transaction() as uow:
                streams.apply_replay_done(
                    uow,
                    streams.ReplayDoneFact(
                        domain=self._journal.domain,
                        account_id=fact.account_id,
                        segment=fact.coord.segment,
                        broker_session_gen=fact.coord.session_gen,
                        epoch=fact.coord.epoch,
                        start_cursor_seq=fact.start_cursor_seq,
                        cursor_seq=fact.cursor_seq,
                        auth_observe_all=self._auth_observe_all,
                    ),
                )
            self._refresh_actor_state()
            return

        fact_type = type(fact).__name__
        followup: tuple[_ActiveParent, list[AlgoAction]] | None = None
        try:
            with self._journal.transaction() as uow:
                inserted = streams.record_fact(
                    uow,
                    streams.InboxFact(
                        account_id=fact.coord.account_id,
                        segment=fact.coord.segment,
                        seq=fact.coord.seq,
                        broker_session_gen=fact.coord.session_gen,
                        fact_type=fact_type,
                        ts_us=uow.now_us,
                        pseq=fact.coord.pseq,
                        epoch=fact.coord.epoch,
                        payload={"type": fact_type, "seq": fact.coord.seq},
                    ),
                )
                if not inserted:
                    return
                followup = self._dispatch_inbox_fact(uow, fact)
        except (OverAllocError, ProjectionConflictError):
            self._state = "FROZEN"
            raise
        self._refresh_actor_state()
        if followup is not None:
            await self._execute_algo_actions(followup[0], followup[1])
