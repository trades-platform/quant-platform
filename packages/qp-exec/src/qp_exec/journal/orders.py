"""Targets, parent orders, outbound slices, reservations, interlocks, fills and the account gate.

doc/04 §2.2 tables 4-11, §4 (`UNKNOWN` immediate freeze, version-monotonic projection), doc/03 §3.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field

from qp_exec.journal import barriers, pauses
from qp_exec.journal.canonical import canonical_json, sha256_hex
from qp_exec.journal.db import UnitOfWork
from qp_exec.journal.errors import (
    ConflictError,
    InterlockConflictError,
    InvalidTransitionError,
    NotFoundError,
    ProjectionConflictError,
    StaleVersionError,
)
from qp_exec.journal.model import ExecDomain
from qp_exec.journal.rows import as_int, as_opt_int, as_opt_str, as_str, exists, fetch_all, fetch_one

_DISPATCH: dict[str, frozenset[str]] = {
    "PREPARED": frozenset({"DISPATCHING", "ABORTED_BEFORE_SEND"}),
    "DISPATCHING": frozenset({"ACKED", "UNKNOWN", "ABORTED_BEFORE_SEND", "TERMINAL"}),
    "UNKNOWN": frozenset({"ACKED", "TERMINAL"}),
    "ACKED": frozenset({"TERMINAL"}),
    "TERMINAL": frozenset(),
    "ABORTED_BEFORE_SEND": frozenset(),
}
_OPPOSITE = {"BUY": "SELL", "SELL": "BUY"}


# ----------------------------------------------------------------------------- targets


@dataclass(frozen=True, slots=True)
class TargetSpec:
    strategy_id: str
    book_id: str
    generation: int
    target_id: int
    mode: str
    resolved_exec: str
    asof_us: int
    ttl_ms: int
    abs_deadline_us: int
    orig_ack: str
    payload: Mapping[str, object] = field(default_factory=dict)


def accept_target(uow: UnitOfWork, spec: TargetSpec) -> None:
    """Accept a target for the active generation; any previous active target of the book is SUPERSEDED."""
    conn = uow.conn
    row = fetch_one(
        conn,
        "SELECT generation, last_target_id FROM book_versions WHERE strategy_id = ? AND book_id = ?",
        (spec.strategy_id, spec.book_id),
    )
    if row is None:
        raise NotFoundError(f"book {spec.strategy_id}/{spec.book_id} not activated")
    if as_int(row[0]) != spec.generation:
        raise ConflictError(
            f"target generation {spec.generation} != active book generation {row[0]}", reason="GENERATION_MISMATCH"
        )
    if spec.target_id <= as_int(row[1]):
        raise StaleVersionError(f"target_id {spec.target_id} must exceed last_target_id {row[1]}")
    conn.execute(
        "UPDATE strategy_targets SET state = 'SUPERSEDED', state_ver = state_ver + 1, updated_us = ?"
        " WHERE strategy_id = ? AND book_id = ? AND state IN ('ACCEPTED','WORKING')",
        (uow.now_us, spec.strategy_id, spec.book_id),
    )
    payload = canonical_json(dict(spec.payload))
    conn.execute(
        "INSERT INTO strategy_targets(strategy_id, book_id, generation, target_id, mode, payload, payload_sha256,"
        " resolved_exec, asof_us, recv_us, ttl_ms, abs_deadline_us, state, orig_ack, created_us, updated_us)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'ACCEPTED',?,?,?)",
        (
            spec.strategy_id,
            spec.book_id,
            spec.generation,
            spec.target_id,
            spec.mode,
            payload,
            sha256_hex(payload),
            spec.resolved_exec,
            spec.asof_us,
            uow.now_us,
            spec.ttl_ms,
            spec.abs_deadline_us,
            spec.orig_ack,
            uow.now_us,
            uow.now_us,
        ),
    )
    conn.execute(
        "UPDATE book_versions SET last_target_id = ?, active_target_id = ?, updated_us = ?"
        " WHERE strategy_id = ? AND book_id = ?",
        (spec.target_id, spec.target_id, uow.now_us, spec.strategy_id, spec.book_id),
    )


def abort_active_targets(uow: UnitOfWork, code: str) -> int:
    cur = uow.conn.execute(
        "UPDATE strategy_targets SET state = 'ABORTED', abort_or_reject_code = ?, state_ver = state_ver + 1,"
        " updated_us = ? WHERE state IN ('ACCEPTED','WORKING')",
        (code, uow.now_us),
    )
    uow.conn.execute("UPDATE book_versions SET active_target_id = NULL, updated_us = ?", (uow.now_us,))
    return cur.rowcount


# ----------------------------------------------------------------------------- actors / cid


def register_actor(uow: UnitOfWork, account_id: str) -> int:
    """Fixed lifelong `actor_no >= 1` (never recycled)."""
    row = fetch_one(uow.conn, "SELECT actor_no FROM actor_registry WHERE account_id = ?", (account_id,))
    if row is not None:
        return as_int(row[0])
    nxt = fetch_one(uow.conn, "SELECT COALESCE(MAX(actor_no), 0) + 1 FROM actor_registry")
    actor_no = 1 if nxt is None else as_int(nxt[0])
    uow.conn.execute("INSERT INTO actor_registry(account_id, actor_no) VALUES (?, ?)", (account_id, actor_no))
    return actor_no


def known_accounts(conn: sqlite3.Connection, domain: ExecDomain) -> list[str]:
    rows = fetch_all(
        conn,
        "SELECT account_id FROM actor_registry UNION SELECT account_id FROM stream_watermarks"
        " WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ? ORDER BY 1",
        domain.as_tuple(),
    )
    return [as_str(r[0]) for r in rows]


def allocate_cid(uow: UnitOfWork, account_id: str, trading_day: str) -> str:
    """`cid = "{day}:{actor_no}:{seq:06d}"`; seq is monotonic across days and never reused."""
    row = fetch_one(uow.conn, "SELECT actor_no FROM actor_registry WHERE account_id = ?", (account_id,))
    if row is None:
        raise NotFoundError(f"account {account_id} has no actor_no")
    uow.conn.execute(
        "INSERT INTO cid_counters(broker_id, gateway_id, exec_identity, account_id, last_seq) VALUES (?,?,?,?,1)"
        " ON CONFLICT(broker_id, gateway_id, exec_identity, account_id) DO UPDATE SET last_seq = last_seq + 1",
        (*uow.domain.as_tuple(), account_id),
    )
    seq_row = fetch_one(
        uow.conn,
        "SELECT last_seq FROM cid_counters WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ?"
        " AND account_id = ?",
        (*uow.domain.as_tuple(), account_id),
    )
    if seq_row is None:
        raise NotFoundError("cid counter vanished")
    return f"{trading_day}:{as_int(row[0])}:{as_int(seq_row[0]):06d}"


# ----------------------------------------------------------------------------- parent / slices


@dataclass(frozen=True, slots=True)
class ParentOrderSpec:
    parent_id: str
    account_id: str
    strategy_id: str
    book_id: str
    trading_day: str
    symbol: str | None
    biz: str
    profile_id: str
    merge_key: str
    resolved_exec: str
    abs_deadline_us: int
    total_qty: int | None = None
    total_amount_e4: int | None = None
    params_canonical: str = "{}"


def create_parent(uow: UnitOfWork, spec: ParentOrderSpec) -> None:
    uow.conn.execute(
        "INSERT INTO parent_orders(parent_id, account_id, strategy_id, book_id, trading_day, symbol, biz, profile_id,"
        " params_canonical, merge_key, resolved_exec, total_qty, total_amount_e4, abs_deadline_us, state,"
        " created_us, updated_us) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'ACTIVE',?,?)",
        (
            spec.parent_id,
            spec.account_id,
            spec.strategy_id,
            spec.book_id,
            spec.trading_day,
            spec.symbol,
            spec.biz,
            spec.profile_id,
            spec.params_canonical,
            spec.merge_key,
            spec.resolved_exec,
            spec.total_qty,
            spec.total_amount_e4,
            spec.abs_deadline_us,
            uow.now_us,
            uow.now_us,
        ),
    )


@dataclass(frozen=True, slots=True)
class ReservationSpec:
    account_type: str = "STOCK"
    reserved_cash_e4: int = 0
    reserved_fee_e4: int = 0
    reserved_sell_qty: int = 0
    obs_freshness: str = "FRESH"


@dataclass(frozen=True, slots=True)
class SliceAllocation:
    priority_rank: int
    max_qty: int


@dataclass(frozen=True, slots=True)
class SliceIntent:
    parent_id: str
    slice_idx: int
    account_id: str
    strategy_id: str
    book_id: str
    generation: int
    target_id: int
    trading_day: str
    symbol: str | None
    side: str
    entity_id: str
    biz: str
    qty: int | None
    broker_session_gen: str
    conn_gen: str
    abs_deadline_us: int
    price_e4: int | None = None
    price_type: str = "LIMIT"
    biz_group: str = "CASH"
    profile_id: str = "default"
    algo_name: str = "IMMEDIATE"
    segment: int = 0
    epoch: str | None = None
    dispatch_state: str = "PREPARED"
    reservation: ReservationSpec = field(default_factory=ReservationSpec)
    allocation: SliceAllocation | None = None


@dataclass(frozen=True, slots=True)
class PreparedSlice:
    local_order_id: int
    cid: str
    reservation_id: int


def check_interlock(conn: sqlite3.Connection, entity_id: str, symbol: str, side: str) -> None:
    opposite = _OPPOSITE.get(side)
    if opposite is None:
        raise ValueError(f"side must be BUY or SELL, got {side!r}")
    if exists(
        conn,
        "SELECT 1 FROM symbol_direction_locks WHERE entity_id = ? AND symbol = ? AND side = ?",
        (entity_id, symbol, opposite),
    ):
        raise InterlockConflictError(f"opposite {opposite} in flight for {entity_id}/{symbol}")


def _insert_reservation(uow: UnitOfWork, intent: SliceIntent) -> int:
    r = intent.reservation
    cur = uow.conn.execute(
        "INSERT INTO reservations(account_id, account_type, strategy_id, book_id, symbol, biz, reserved_cash_e4,"
        " reserved_fee_e4, reserved_sell_qty, obs_freshness, state, created_us, updated_us)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,'HELD',?,?)",
        (
            intent.account_id,
            r.account_type,
            intent.strategy_id,
            intent.book_id,
            intent.symbol,
            intent.biz,
            r.reserved_cash_e4,
            r.reserved_fee_e4,
            r.reserved_sell_qty,
            r.obs_freshness,
            uow.now_us,
            uow.now_us,
        ),
    )
    if cur.lastrowid is None:
        raise sqlite3.DatabaseError("reservations insert returned no rowid")
    return cur.lastrowid


def _insert_outbound(uow: UnitOfWork, intent: SliceIntent, cid: str, reservation_id: int) -> int:
    params = canonical_json({"price_e4": intent.price_e4, "qty": intent.qty, "side": intent.side})
    cur = uow.conn.execute(
        "INSERT INTO outbound_orders(parent_id, slice_idx, exec_identity, cid, broker_id, gateway_id, segment, epoch,"
        " broker_session_gen, conn_gen, account_id, account_type, strategy_id, book_id, generation, target_id,"
        " profile_id, algo_name, trading_day, symbol, biz_group, biz, price_type, price_e4, qty,"
        " canonical_params_json, req_fingerprint, abs_deadline_us, reservation_id, dispatch_state, created_us,"
        " updated_us) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            intent.parent_id,
            intent.slice_idx,
            uow.domain.exec_identity,
            cid,
            uow.domain.broker_id,
            uow.domain.gateway_id,
            intent.segment,
            intent.epoch,
            intent.broker_session_gen,
            intent.conn_gen,
            intent.account_id,
            intent.reservation.account_type,
            intent.strategy_id,
            intent.book_id,
            intent.generation,
            intent.target_id,
            intent.profile_id,
            intent.algo_name,
            intent.trading_day,
            intent.symbol,
            intent.biz_group,
            intent.biz,
            intent.price_type,
            intent.price_e4,
            intent.qty,
            params,
            sha256_hex(params),
            intent.abs_deadline_us,
            reservation_id,
            intent.dispatch_state,
            uow.now_us,
            uow.now_us,
        ),
    )
    if cur.lastrowid is None:
        raise sqlite3.DatabaseError("outbound_orders insert returned no rowid")
    return cur.lastrowid


def prepare_slice(uow: UnitOfWork, intent: SliceIntent) -> PreparedSlice:
    """Write-ahead a slice: interlock check, cid, reservation, outbound row, direction lock, allocation."""
    if intent.dispatch_state not in ("PREPARED", "DISPATCHING"):
        raise ValueError("a new slice is written as PREPARED (queued) or DISPATCHING (immediate fast path)")
    if intent.symbol is not None:
        check_interlock(uow.conn, intent.entity_id, intent.symbol, intent.side)
    cid = allocate_cid(uow, intent.account_id, intent.trading_day)
    reservation_id = _insert_reservation(uow, intent)
    local_order_id = _insert_outbound(uow, intent, cid, reservation_id)
    if intent.symbol is not None:
        uow.conn.execute(
            "INSERT INTO symbol_direction_locks(entity_id, symbol, side, account_id, local_order_id, created_us)"
            " VALUES (?,?,?,?,?,?)",
            (intent.entity_id, intent.symbol, intent.side, intent.account_id, local_order_id, uow.now_us),
        )
    if intent.allocation is not None:
        uow.conn.execute(
            "INSERT INTO slice_allocations(local_order_id, strategy_id, book_id, generation, target_id, priority_rank,"
            " max_qty) VALUES (?,?,?,?,?,?,?)",
            (
                local_order_id,
                intent.strategy_id,
                intent.book_id,
                intent.generation,
                intent.target_id,
                intent.allocation.priority_rank,
                intent.allocation.max_qty,
            ),
        )
    return PreparedSlice(local_order_id, cid, reservation_id)


# ----------------------------------------------------------------------------- dispatch state machine


@dataclass(frozen=True, slots=True)
class OutboundRow:
    local_order_id: int
    account_id: str
    cid: str
    dispatch_state: str
    is_closed: int
    reservation_id: int
    gateway_order_uid: str | None
    gateway_version: int
    gateway_state: str | None
    gateway_state_source: str | None
    filled_qty: int
    filled_amount_e4: int


def get_outbound(conn: sqlite3.Connection, local_order_id: int) -> OutboundRow | None:
    row = fetch_one(
        conn,
        "SELECT local_order_id, account_id, cid, dispatch_state, is_closed, reservation_id, gateway_order_uid,"
        " gateway_version, gateway_state, gateway_state_source, filled_qty, filled_amount_e4"
        " FROM outbound_orders WHERE local_order_id = ?",
        (local_order_id,),
    )
    if row is None:
        return None
    return OutboundRow(
        local_order_id=as_int(row[0]),
        account_id=as_str(row[1]),
        cid=as_str(row[2]),
        dispatch_state=as_str(row[3]),
        is_closed=as_int(row[4]),
        reservation_id=as_int(row[5]),
        gateway_order_uid=as_opt_str(row[6]),
        gateway_version=as_int(row[7]),
        gateway_state=as_opt_str(row[8]),
        gateway_state_source=as_opt_str(row[9]),
        filled_qty=as_int(row[10]),
        filled_amount_e4=as_int(row[11]),
    )


def _require_outbound(conn: sqlite3.Connection, local_order_id: int) -> OutboundRow:
    row = get_outbound(conn, local_order_id)
    if row is None:
        raise NotFoundError(f"outbound order {local_order_id} not found")
    return row


def _set_dispatch(uow: UnitOfWork, order: OutboundRow, new_state: str) -> None:
    if new_state not in _DISPATCH[order.dispatch_state]:
        raise InvalidTransitionError(f"order {order.local_order_id}: {order.dispatch_state} -> {new_state}")
    uow.conn.execute(
        "UPDATE outbound_orders SET dispatch_state = ?, updated_us = ?,"
        " unknown_since_us = CASE WHEN ? = 'UNKNOWN' THEN ? ELSE unknown_since_us END WHERE local_order_id = ?",
        (new_state, uow.now_us, new_state, uow.now_us, order.local_order_id),
    )


def _release_resources(uow: UnitOfWork, order: OutboundRow) -> None:
    uow.conn.execute(
        "UPDATE reservations SET state = 'RELEASED', updated_us = ? WHERE reservation_id = ?",
        (uow.now_us, order.reservation_id),
    )
    uow.conn.execute("DELETE FROM symbol_direction_locks WHERE local_order_id = ?", (order.local_order_id,))


def mark_dispatching(uow: UnitOfWork, local_order_id: int) -> None:
    _set_dispatch(uow, _require_outbound(uow.conn, local_order_id), "DISPATCHING")


def abort_before_send(uow: UnitOfWork, local_order_id: int) -> None:
    """Provably never enqueued: ABORTED_BEFORE_SEND, release reservation and direction lock."""
    order = _require_outbound(uow.conn, local_order_id)
    _set_dispatch(uow, order, "ABORTED_BEFORE_SEND")
    uow.conn.execute("UPDATE outbound_orders SET is_closed = 1 WHERE local_order_id = ?", (local_order_id,))
    _release_resources(uow, order)


def mark_unknown(uow: UnitOfWork, local_order_id: int) -> int:
    """Uncertain send: UNKNOWN + account MANUAL_HOLD `unknown_order` barrier in the same commit.

    Reservations and direction locks are deliberately kept; no automatic same-key resend.
    """
    order = _require_outbound(uow.conn, local_order_id)
    _set_dispatch(uow, order, "UNKNOWN")
    return barriers.open_barrier(
        uow,
        barriers.BarrierSpec(
            account_id=order.account_id,
            reason="unknown_order",
            state="MANUAL_HOLD",
            evidence={"local_order_id": local_order_id, "cid": order.cid},
        ),
    )


@dataclass(frozen=True, slots=True)
class OrderProjection:
    local_order_id: int
    gateway_order_uid: str
    gateway_version: int
    gateway_state: str
    source: str  # GATEWAY | BROKER
    terminal: bool
    filled_qty: int = 0
    filled_amount_e4: int = 0


def apply_order_fact(uow: UnitOfWork, fact: OrderProjection) -> str:
    """Monotonic `gateway_version` projection: STALE / DUPLICATE / APPLIED; same version, other content -> FROZEN.

    Only a BROKER-evidenced terminal state closes the order (`is_closed = 1`).
    """
    if fact.source not in ("GATEWAY", "BROKER"):
        raise ValueError(f"unknown gateway_state_source {fact.source!r}")
    order = _require_outbound(uow.conn, fact.local_order_id)
    if order.dispatch_state in ("PREPARED", "ABORTED_BEFORE_SEND"):
        # A never-sent slice (no SDK call; reservation/interlock may already be released) cannot have a
        # gateway order: never reopen it, freeze the account instead.
        uow.freeze_gate(order.account_id, "unexpected_order_fact")
        raise ProjectionConflictError(f"order {order.local_order_id} was never sent ({order.dispatch_state})")
    if fact.gateway_version < order.gateway_version:
        return "STALE"
    content = (fact.gateway_order_uid, fact.gateway_state, fact.source, fact.filled_qty, fact.filled_amount_e4)
    if fact.gateway_version == order.gateway_version:
        current = (
            order.gateway_order_uid,
            order.gateway_state,
            order.gateway_state_source,
            order.filled_qty,
            order.filled_amount_e4,
        )
        if current != content:
            uow.freeze_gate(order.account_id, "projection_conflict")
            raise ProjectionConflictError(
                f"order {order.local_order_id} version {fact.gateway_version} content differs"
            )
        return "DUPLICATE"
    closes = fact.terminal and fact.source == "BROKER"
    if order.is_closed and order.gateway_state_source == "BROKER" and not closes:
        # Revival after BROKER-evidenced terminal: never silently reopen without its interlock (fail closed).
        uow.freeze_gate(order.account_id, "order_revived")
        raise ProjectionConflictError(f"order {order.local_order_id} revived after BROKER terminal")
    if order.dispatch_state in ("DISPATCHING", "UNKNOWN"):
        _set_dispatch(uow, order, "TERMINAL" if closes else "ACKED")
    elif closes and order.dispatch_state == "ACKED":
        _set_dispatch(uow, order, "TERMINAL")
    uow.conn.execute(
        "UPDATE outbound_orders SET gateway_order_uid = ?, gateway_version = ?, gateway_state = ?,"
        " gateway_state_source = ?, filled_qty = ?, filled_amount_e4 = ?, is_closed = ?, updated_us = ?"
        " WHERE local_order_id = ?",
        (
            fact.gateway_order_uid,
            fact.gateway_version,
            fact.gateway_state,
            fact.source,
            fact.filled_qty,
            fact.filled_amount_e4,
            1 if closes else 0,
            uow.now_us,
            fact.local_order_id,
        ),
    )
    if closes:
        uow.conn.execute("DELETE FROM symbol_direction_locks WHERE local_order_id = ?", (fact.local_order_id,))
    return "APPLIED"


# ----------------------------------------------------------------------------- fills


@dataclass(frozen=True, slots=True)
class TradeSpec:
    account_id: str
    trading_day: str
    exchange: str
    broker_trade_id: str
    broker_order_id: str
    symbol: str
    price_e4: int
    qty: int
    amount_e4: int
    segment: int = 0
    epoch: str | None = None
    trade_uid: str | None = None
    cid: str | None = None
    side: str | None = None
    bucket: str = "BOOK_LEDGER"
    alloc: Mapping[str, object] = field(default_factory=dict)


def apply_trade(uow: UnitOfWork, trade: TradeSpec) -> int | None:
    """Natural-key deduplicated fill; returns the new applied_trades id or None for a duplicate."""
    d = uow.domain
    if exists(
        uow.conn,
        "SELECT 1 FROM applied_trades WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ? AND account_id = ?"
        " AND trading_day = ? AND exchange = ? AND broker_trade_id = ? AND broker_order_id = ?",
        (
            *d.as_tuple(),
            trade.account_id,
            trade.trading_day,
            trade.exchange,
            trade.broker_trade_id,
            trade.broker_order_id,
        ),
    ):
        return None
    cur = uow.conn.execute(
        "INSERT INTO applied_trades(broker_id, gateway_id, exec_identity, segment, epoch, account_id, trading_day,"
        " exchange, trade_uid, broker_trade_id, broker_order_id, cid, symbol, side, price_e4, qty, amount_e4, bucket,"
        " alloc_json, applied_us) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            *d.as_tuple(),
            trade.segment,
            trade.epoch,
            trade.account_id,
            trade.trading_day,
            trade.exchange,
            trade.trade_uid,
            trade.broker_trade_id,
            trade.broker_order_id,
            trade.cid,
            trade.symbol,
            trade.side,
            trade.price_e4,
            trade.qty,
            trade.amount_e4,
            trade.bucket,
            canonical_json(dict(trade.alloc)),
            uow.now_us,
        ),
    )
    if trade.cid is not None:
        uow.conn.execute(
            "UPDATE outbound_orders SET settled_trade_qty = settled_trade_qty + ?,"
            " settled_trade_amount_e4 = settled_trade_amount_e4 + ?, updated_us = ?"
            " WHERE broker_id = ? AND gateway_id = ? AND exec_identity = ? AND cid = ?",
            (trade.qty, trade.amount_e4, uow.now_us, *d.as_tuple(), trade.cid),
        )
    return cur.lastrowid


# ----------------------------------------------------------------------------- gate / startup recovery


@dataclass(frozen=True, slots=True)
class GateStatus:
    account_id: str
    open: bool
    reasons: tuple[str, ...]
    frozen_symbols: tuple[str, ...] = ()


def account_gate(conn: sqlite3.Connection, account_id: str) -> GateStatus:
    """New-order gate derived from durable state: no open account barrier, no UNKNOWN, no blocking pause."""
    reasons: list[str] = []
    symbols: list[str] = []
    for b in barriers.open_barriers(conn, account_id):
        if b.scope_level == "ACCOUNT":
            reasons.append(f"barrier:{b.barrier_id}:{b.reason}:{b.state}")
        elif b.symbol is not None:
            symbols.append(b.symbol)
    if exists(conn, "SELECT 1 FROM outbound_orders WHERE account_id = ? AND dispatch_state = 'UNKNOWN'", (account_id,)):
        reasons.append("unknown_order")
    for p in pauses.active_hits(conn, account_id=account_id):
        if p.scope.scope_type in ("GLOBAL", "ACCOUNT"):
            reasons.append(f"pause:{p.pause_id}:{p.kind}")
    return GateStatus(account_id, not reasons, tuple(reasons), tuple(sorted(set(symbols))))


def recover_inflight(uow: UnitOfWork) -> tuple[list[int], list[int]]:
    """Startup B1/B2: PREPARED -> ABORTED_BEFORE_SEND (released); DISPATCHING -> UNKNOWN (MANUAL_HOLD)."""
    prepared = [
        as_int(r[0])
        for r in fetch_all(uow.conn, "SELECT local_order_id FROM outbound_orders WHERE dispatch_state = 'PREPARED'")
    ]
    dispatching = [
        as_int(r[0])
        for r in fetch_all(uow.conn, "SELECT local_order_id FROM outbound_orders WHERE dispatch_state = 'DISPATCHING'")
    ]
    for oid in prepared:
        abort_before_send(uow, oid)
    for oid in dispatching:
        mark_unknown(uow, oid)
    return prepared, dispatching


def drain_blockers(conn: sqlite3.Connection, since_anomaly_id: int) -> list[str]:
    """DB-side drain predicates: zero open/UNKNOWN orders, unsettled fills, pending cancels and new anomalies."""
    checks = (
        ("open orders", "SELECT COUNT(*) FROM outbound_orders WHERE is_closed = 0", ()),
        ("UNKNOWN orders", "SELECT COUNT(*) FROM outbound_orders WHERE dispatch_state = 'UNKNOWN'", ()),
        (
            "unsettled fills",
            "SELECT COUNT(*) FROM outbound_orders WHERE settled_trade_qty != filled_qty"
            " OR settled_trade_amount_e4 != filled_amount_e4",
            (),
        ),
        (
            "pending cancels",
            "SELECT COUNT(*) FROM outbound_cancels WHERE state IN ('QUEUED','SENT','NOT_SENT_RETRY','UNKNOWN')",
            (),
        ),
        (
            "new anomalies",
            "SELECT COUNT(*) FROM external_anomaly_audit WHERE resolved = 0 AND anomaly_id > ?",
            (since_anomaly_id,),
        ),
    )
    blockers: list[str] = []
    for label, sql, params in checks:
        row = fetch_one(conn, sql, params)
        count = 0 if row is None else as_opt_int(row[0]) or 0
        if count:
            blockers.append(f"{label}={count}")
    return blockers
