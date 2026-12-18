"""Strategy catalog, content-addressed config blobs, generations and atomic activation.

doc/03 §8.2 (`strat_switch` activation re-checks), doc/06 §5.3 (two-phase BookConfig validation),
doc/04 §2.2 tables 1-3.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field

from qp_exec.journal.canonical import canonical_json, sha256_hex
from qp_exec.journal.db import UnitOfWork
from qp_exec.journal.errors import ConflictError, CorruptRowError, NotFoundError, StaleVersionError
from qp_exec.journal.rows import as_int, as_opt_int, as_opt_str, as_str, fetch_all, fetch_one

BLOB_KINDS = ("PARAMS", "BOOK_CONFIG")
PLATFORM_RESTART = "PLATFORM_RESTART"


@dataclass(frozen=True, slots=True)
class GenerationSpec:
    entry_point: str
    wheel_sha256: str
    env_id: str
    params_hash: str
    book_cfg_hash: str

    @property
    def spec_hash(self) -> str:
        return sha256_hex(
            canonical_json(
                {
                    "entry_point": self.entry_point,
                    "wheel_sha256": self.wheel_sha256,
                    "env_id": self.env_id,
                    "params_hash": self.params_hash,
                    "book_cfg_hash": self.book_cfg_hash,
                }
            )
        )


@dataclass(frozen=True, slots=True)
class BookRoute:
    account_id: str
    allocation_e4: int


@dataclass(frozen=True, slots=True)
class BookConfigView:
    """Journal-side view of a BookConfig blob: fixed book name plus per-account allocations."""

    book_id: str
    routes: tuple[BookRoute, ...]

    def accounts(self) -> set[str]:
        return {r.account_id for r in self.routes}


@dataclass(frozen=True, slots=True)
class StrategyRow:
    strategy_id: str
    desired_state: str
    desired_ver: int
    stop_reason: str | None
    cleared: int
    last_run_boot_seq: int | None
    last_run_generation: int | None
    last_run_prev_exit: str | None


@dataclass(frozen=True, slots=True)
class ActivationRequest:
    strategy_id: str
    target_generation: int
    expected_active_generation: int | None
    expected_book_ver: int | None
    account_caps_e4: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ActivationOutcome:
    activated: bool
    conflicts: tuple[str, ...] = ()
    book_ver: int | None = None


def parse_book_config(body: str) -> BookConfigView:
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ValueError(f"BOOK_CONFIG is not JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("book"), str) or not data["book"]:
        raise ValueError("BOOK_CONFIG requires a non-empty 'book'")
    raw_routes = data.get("routes")
    if not isinstance(raw_routes, list) or not raw_routes:
        raise ValueError("BOOK_CONFIG requires non-empty 'routes'")
    routes: list[BookRoute] = []
    for item in raw_routes:
        acct = item.get("account_id") if isinstance(item, dict) else None
        alloc = item.get("allocation_e4") if isinstance(item, dict) else None
        if not isinstance(acct, str) or not acct or not isinstance(alloc, int) or isinstance(alloc, bool) or alloc < 0:
            raise ValueError(f"invalid BOOK_CONFIG route {item!r}")
        routes.append(BookRoute(acct, alloc))
    if len({r.account_id for r in routes}) != len(routes):
        raise ValueError("BOOK_CONFIG routes contain duplicate accounts")
    return BookConfigView(data["book"], tuple(routes))


# ----------------------------------------------------------------------------- catalog / blobs / generations


def get_strategy(conn: sqlite3.Connection, strategy_id: str) -> StrategyRow | None:
    row = fetch_one(
        conn,
        "SELECT strategy_id, desired_state, desired_ver, stop_reason, cleared, last_run_boot_seq,"
        " last_run_generation, last_run_prev_exit FROM strategies WHERE strategy_id = ?",
        (strategy_id,),
    )
    if row is None:
        return None
    return StrategyRow(
        strategy_id=as_str(row[0]),
        desired_state=as_str(row[1]),
        desired_ver=as_int(row[2]),
        stop_reason=as_opt_str(row[3]),
        cleared=as_int(row[4]),
        last_run_boot_seq=as_opt_int(row[5]),
        last_run_generation=as_opt_int(row[6]),
        last_run_prev_exit=as_opt_str(row[7]),
    )


def ensure_strategy(uow: UnitOfWork, strategy_id: str, note: str = "") -> bool:
    cur = uow.conn.execute(
        "INSERT INTO strategies(strategy_id, desired_state, note, created_us, updated_us)"
        " VALUES (?, 'STOPPED', ?, ?, ?) ON CONFLICT(strategy_id) DO NOTHING",
        (strategy_id, note, uow.now_us, uow.now_us),
    )
    return cur.rowcount == 1


def put_blob(uow: UnitOfWork, kind: str, body: str) -> str:
    """Content-addressed immutable blob; body must already be canonical JSON. Returns its sha256."""
    if kind not in BLOB_KINDS:
        raise ValueError(f"unknown blob kind {kind!r}")
    if canonical_json(json.loads(body)) != body:
        raise ValueError("config blob body must be canonical JSON")
    if kind == "BOOK_CONFIG":
        parse_book_config(body)
    digest = sha256_hex(body)
    uow.conn.execute(
        "INSERT INTO config_blobs(kind, sha256, body, created_us) VALUES (?,?,?,?)"
        " ON CONFLICT(kind, sha256) DO NOTHING",
        (kind, digest, body, uow.now_us),
    )
    return digest


def get_blob(conn: sqlite3.Connection, kind: str, digest: str) -> str | None:
    row = fetch_one(conn, "SELECT body FROM config_blobs WHERE kind = ? AND sha256 = ?", (kind, digest))
    return None if row is None else as_str(row[0])


def latest_generation(conn: sqlite3.Connection, strategy_id: str) -> int | None:
    row = fetch_one(conn, "SELECT MAX(generation) FROM strategy_generations WHERE strategy_id = ?", (strategy_id,))
    return None if row is None else as_opt_int(row[0])


def active_generation(conn: sqlite3.Connection, strategy_id: str) -> int | None:
    row = fetch_one(conn, "SELECT active_generation FROM strategy_active_gen WHERE strategy_id = ?", (strategy_id,))
    return None if row is None else as_int(row[0])


def generation_state(conn: sqlite3.Connection, strategy_id: str, generation: int) -> str | None:
    row = fetch_one(
        conn,
        "SELECT state FROM strategy_generations WHERE strategy_id = ? AND generation = ?",
        (strategy_id, generation),
    )
    return None if row is None else as_str(row[0])


def register_generation(uow: UnitOfWork, strategy_id: str, spec: GenerationSpec, expected_latest: int | None) -> int:
    """`strat_deploy`: immutable REGISTERED generation `latest + 1` (first is 1; never 0), CAS on latest."""
    conn = uow.conn
    if get_strategy(conn, strategy_id) is None:
        raise NotFoundError(f"strategy {strategy_id} not registered")
    latest = latest_generation(conn, strategy_id)
    if latest != expected_latest:
        raise StaleVersionError(f"latest generation {latest} != expected {expected_latest}")
    if get_blob(conn, "PARAMS", spec.params_hash) is None or get_blob(conn, "BOOK_CONFIG", spec.book_cfg_hash) is None:
        raise NotFoundError("generation references unknown PARAMS/BOOK_CONFIG blob")
    generation = (latest or 0) + 1
    conn.execute(
        "INSERT INTO strategy_generations(strategy_id, generation, entry_point, wheel_sha256, env_id, params_hash,"
        " book_cfg_hash, spec_hash, state, registered_us) VALUES (?,?,?,?,?,?,?,?,'REGISTERED',?)",
        (
            strategy_id,
            generation,
            spec.entry_point,
            spec.wheel_sha256,
            spec.env_id,
            spec.params_hash,
            spec.book_cfg_hash,
            spec.spec_hash,
            uow.now_us,
        ),
    )
    return generation


def book_config_for(conn: sqlite3.Connection, strategy_id: str, generation: int) -> BookConfigView:
    row = fetch_one(
        conn,
        "SELECT b.body FROM strategy_generations g JOIN config_blobs b"
        " ON b.kind = g.book_cfg_kind AND b.sha256 = g.book_cfg_hash"
        " WHERE g.strategy_id = ? AND g.generation = ?",
        (strategy_id, generation),
    )
    if row is None:
        raise NotFoundError(f"generation {strategy_id}/{generation} not found")
    return parse_book_config(as_str(row[0]))


def set_desired(
    uow: UnitOfWork, strategy_id: str, desired_state: str, expected_ver: int, stop_reason: str | None
) -> int:
    """`strat_start`/`strat_stop`: exact `desired_ver` CAS; returns the new version."""
    row = get_strategy(uow.conn, strategy_id)
    if row is None:
        raise NotFoundError(f"strategy {strategy_id} not registered")
    if row.desired_ver != expected_ver:
        raise StaleVersionError(f"desired_ver {row.desired_ver} != expected {expected_ver}")
    if desired_state == "RUNNING" and active_generation(uow.conn, strategy_id) is None:
        raise ConflictError(f"strategy {strategy_id} has no active generation", reason="NO_ACTIVE_GENERATION")
    uow.conn.execute(
        "UPDATE strategies SET desired_state = ?, desired_ver = desired_ver + 1, stop_reason = ?, updated_us = ?"
        " WHERE strategy_id = ?",
        (desired_state, stop_reason, uow.now_us, strategy_id),
    )
    return expected_ver + 1


def mark_cleared(uow: UnitOfWork, strategy_id: str, cleared: bool) -> None:
    uow.conn.execute(
        "UPDATE strategies SET cleared = ?, updated_us = ? WHERE strategy_id = ?",
        (1 if cleared else 0, uow.now_us, strategy_id),
    )


# ----------------------------------------------------------------------------- activation (strat_switch commit)


def resource_accounts(conn: sqlite3.Connection, strategy_id: str) -> set[str]:
    """Accounts where the strategy still holds positions, debts, reservations or open orders."""
    rows = fetch_all(
        conn,
        "SELECT account_id FROM book_ledger_positions WHERE strategy_id = :sid"
        " AND (total_qty != 0 OR reserved_sell_qty != 0 OR pending_fill_signed_qty != 0)"
        " UNION SELECT account_id FROM book_ledger_credit_contracts WHERE strategy_id = :sid"
        " AND (open_qty != 0 OR open_principal_e4 != 0)"
        " UNION SELECT account_id FROM reservations WHERE strategy_id = :sid AND state != 'RELEASED'"
        " UNION SELECT account_id FROM outbound_orders WHERE strategy_id = :sid AND is_closed = 0",
        {"sid": strategy_id},
    )
    return {as_str(r[0]) for r in rows}


def _book_versions(conn: sqlite3.Connection, strategy_id: str) -> list[tuple[str, int]]:
    rows = fetch_all(conn, "SELECT book_id, book_ver FROM book_versions WHERE strategy_id = ?", (strategy_id,))
    return [(as_str(r[0]), as_int(r[1])) for r in rows]


def _version_conflicts(conn: sqlite3.Connection, req: ActivationRequest) -> list[str]:
    conflicts: list[str] = []
    state = generation_state(conn, req.strategy_id, req.target_generation)
    if state != "REGISTERED":
        conflicts.append(f"target generation {req.target_generation} state is {state}, not REGISTERED")
    current = active_generation(conn, req.strategy_id)
    if current != req.expected_active_generation:
        conflicts.append(f"active generation {current} != expected {req.expected_active_generation}")
    book_vers = {ver for _, ver in _book_versions(conn, req.strategy_id)}
    actual_ver = None if not book_vers else max(book_vers)
    if len(book_vers) > 1 or actual_ver != req.expected_book_ver:
        conflicts.append(f"book_ver {sorted(book_vers)} != expected {req.expected_book_ver}")
    return conflicts


def _active_allocations(
    conn: sqlite3.Connection, *, exclude: str | None = None
) -> dict[str, tuple[int, tuple[str, ...]]]:
    """Per-account sum of `allocation_e4` over the routes of every activated strategy (optionally minus one)."""
    rows = fetch_all(conn, "SELECT strategy_id, active_generation FROM strategy_active_gen ORDER BY strategy_id")
    totals: dict[str, int] = {}
    holders: dict[str, list[str]] = {}
    for sid_raw, gen_raw in rows:
        sid = as_str(sid_raw)
        if sid == exclude:
            continue
        for route in book_config_for(conn, sid, as_int(gen_raw)).routes:
            totals[route.account_id] = totals.get(route.account_id, 0) + route.allocation_e4
            holders.setdefault(route.account_id, []).append(sid)
    return {a: (totals[a], tuple(holders[a])) for a in totals}


def _cap_conflict(account_id: str, total: int, cap: int | None) -> str | None:
    if cap is None:
        return f"account {account_id} has no configured allocation cap"
    if total > cap:
        return f"account {account_id} shared allocation {total} exceeds cap {cap}"
    return None


def _allocation_conflicts(conn: sqlite3.Connection, req: ActivationRequest, new_cfg: BookConfigView) -> list[str]:
    """Shared per-account allocation: every *other* activated strategy plus this target config (old gen excluded)."""
    totals: dict[str, int] = {r.account_id: r.allocation_e4 for r in new_cfg.routes}
    others = _active_allocations(conn, exclude=req.strategy_id)
    conflicts: list[str] = []
    for account_id, own in sorted(totals.items()):
        total = own + others.get(account_id, (0, ()))[0]
        msg = _cap_conflict(account_id, total, req.account_caps_e4.get(account_id))
        if msg is not None:
            conflicts.append(msg)
    return conflicts


@dataclass(frozen=True, slots=True)
class AllocationConflict:
    account_id: str
    total_allocation_e4: int
    capital_cap_e4: int | None
    strategies: tuple[str, ...]
    reason: str

    def as_detail(self) -> dict[str, object]:
        return {
            "account_id": self.account_id,
            "total_allocation_e4": self.total_allocation_e4,
            "capital_cap_e4": self.capital_cap_e4,
            "strategies": list(self.strategies),
        }


def boot_allocation_conflicts(conn: sqlite3.Connection, caps: Mapping[str, int]) -> list[AllocationConflict]:
    """Read-only boot check: all activated routes per account must fit `caps` (an account absent from `caps`
    with an activated route is a conflict too). Same aggregation as the activation re-check; only SELECTs."""
    conflicts: list[AllocationConflict] = []
    for account_id, (total, holders) in sorted(_active_allocations(conn).items()):
        cap = caps.get(account_id)
        msg = _cap_conflict(account_id, total, cap)
        if msg is not None:
            conflicts.append(AllocationConflict(account_id, total, cap, holders, msg))
    return conflicts


def _book_conflicts(conn: sqlite3.Connection, req: ActivationRequest, new_cfg: BookConfigView) -> list[str]:
    if req.expected_active_generation is None:
        return []
    old_cfg = book_config_for(conn, req.strategy_id, req.expected_active_generation)
    conflicts: list[str] = []
    if old_cfg.book_id != new_cfg.book_id:
        conflicts.append(f"book name is fixed: {old_cfg.book_id!r} -> {new_cfg.book_id!r}")
    dropped = sorted(resource_accounts(conn, req.strategy_id) - new_cfg.accounts())
    if dropped:
        conflicts.append(f"routes with uncleared positions/debts cannot be removed: {dropped}")
    return conflicts


def activation_conflicts(conn: sqlite3.Connection, req: ActivationRequest) -> list[str]:
    conflicts = _version_conflicts(conn, req)
    if conflicts:
        return conflicts
    new_cfg = book_config_for(conn, req.strategy_id, req.target_generation)
    return _allocation_conflicts(conn, req, new_cfg) + _book_conflicts(conn, req, new_cfg)


def activate_generation(uow: UnitOfWork, req: ActivationRequest) -> ActivationOutcome:
    """Re-check everything inside the activation commit; on any conflict write nothing and report E_CONFLICT."""
    conn = uow.conn
    conflicts = activation_conflicts(conn, req)
    if conflicts:
        return ActivationOutcome(False, tuple(conflicts))
    new_cfg = book_config_for(conn, req.strategy_id, req.target_generation)
    now = uow.now_us
    if req.expected_active_generation is not None:
        conn.execute(
            "UPDATE strategy_generations SET state = 'RETIRED' WHERE strategy_id = ? AND generation = ?",
            (req.strategy_id, req.expected_active_generation),
        )
    conn.execute(
        "UPDATE strategy_generations SET state = 'ACTIVE', promoted_us = ? WHERE strategy_id = ? AND generation = ?",
        (now, req.strategy_id, req.target_generation),
    )
    conn.execute(
        "INSERT INTO strategy_active_gen(strategy_id, active_generation, updated_us) VALUES (?,?,?)"
        " ON CONFLICT(strategy_id) DO UPDATE SET active_generation = excluded.active_generation,"
        " updated_us = excluded.updated_us",
        (req.strategy_id, req.target_generation, now),
    )
    if req.expected_book_ver is None:
        conn.execute(
            "INSERT INTO book_versions(strategy_id, book_id, book_ver, generation, last_target_id, active_target_id,"
            " updated_us) VALUES (?,?,0,?,0,NULL,?)",
            (req.strategy_id, new_cfg.book_id, req.target_generation, now),
        )
        book_ver = 0
    else:
        conn.execute(
            "UPDATE book_versions SET generation = ?, last_target_id = 0, active_target_id = NULL,"
            " book_ver = book_ver + 1, updated_us = ? WHERE strategy_id = ?",
            (req.target_generation, now, req.strategy_id),
        )
        book_ver = req.expected_book_ver + 1
    conn.execute("UPDATE strategies SET updated_us = ? WHERE strategy_id = ?", (now, req.strategy_id))
    return ActivationOutcome(True, (), book_ver)


# ----------------------------------------------------------------------------- startup


def reset_running_for_restart(uow: UnitOfWork, prev_boot_seq: int, prev_exit: str) -> list[str]:
    """Every RUNNING strategy -> STOPPED(PLATFORM_RESTART) with `last_run` (never auto-spawned)."""
    if prev_exit not in ("CLEAN", "UNCLEAN"):
        raise CorruptRowError(f"invalid prev_exit {prev_exit!r}")
    rows = fetch_all(conn := uow.conn, "SELECT strategy_id FROM strategies WHERE desired_state = 'RUNNING'")
    ids = [as_str(r[0]) for r in rows]
    last_boot = prev_boot_seq if prev_boot_seq >= 1 else None
    for strategy_id in ids:
        conn.execute(
            "UPDATE strategies SET desired_state = 'STOPPED', desired_ver = desired_ver + 1, stop_reason = ?,"
            " last_run_boot_seq = ?, last_run_generation = (SELECT active_generation FROM strategy_active_gen"
            " WHERE strategy_active_gen.strategy_id = strategies.strategy_id), last_run_prev_exit = ?,"
            " updated_us = ? WHERE strategy_id = ?",
            (PLATFORM_RESTART, last_boot, prev_exit, uow.now_us, strategy_id),
        )
    return ids
