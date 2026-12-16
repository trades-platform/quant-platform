"""Authoritative v1 DDL loader and structural fingerprint verification (doc/04 §2)."""

from __future__ import annotations

import functools
import hashlib
import re
import sqlite3
from importlib import resources

from qp_exec.journal.errors import DatabaseUnavailableError, SchemaMismatchError
from qp_exec.journal.rows import as_int, as_str, fetch_all

SCHEMA_VERSION = 1

EXPECTED_TABLES: frozenset[str] = frozenset(
    {
        "exec_meta",
        "config_blobs",
        "strategies",
        "strategy_generations",
        "strategy_active_gen",
        "book_versions",
        "strategy_targets",
        "actor_registry",
        "cid_counters",
        "reservations",
        "parent_orders",
        "outbound_orders",
        "symbol_direction_locks",
        "slice_allocations",
        "outbound_cancels",
        "pending_cancel_results",
        "stream_watermarks",
        "replay_done_marks",
        "event_inbox",
        "applied_trades",
        "resync_barriers",
        "manual_baselines",
        "book_ledger_cash",
        "fee_settlement_entries",
        "book_ledger_positions",
        "book_ledger_credit_contracts",
        "unallocated_positions",
        "unallocated_cash",
        "unallocated_credit_debts",
        "external_anomaly_audit",
        "ledger_opening_baselines",
        "audit_log",
        "pauses",
        "long_operations",
    }
)

EXPECTED_TRIGGERS: frozenset[str] = frozenset(
    {"trg_audit_no_update", "trg_audit_no_delete", "trg_pauses_scope_ins", "trg_pauses_immutable"}
)

_COMMENT_RE = re.compile(r"--[^\n]*")
_WS_RE = re.compile(r"\s+")


def load_ddl() -> str:
    return resources.files("qp_exec.journal").joinpath("exec_v1.sql").read_text(encoding="utf-8")


def apply_ddl(conn: sqlite3.Connection) -> None:
    """Execute the DDL inside a fresh `BEGIN IMMEDIATE` left open for the caller to finish and commit."""
    if conn.in_transaction:
        raise SchemaMismatchError("apply_ddl requires no open transaction")
    conn.executescript("BEGIN IMMEDIATE;\n" + load_ddl())


def _normalize_sql(sql: str) -> str:
    return _WS_RE.sub(" ", _COMMENT_RE.sub("", sql)).strip()


def schema_fingerprint(conn: sqlite3.Connection) -> str:
    """SHA-256 over every user object's normalized DDL plus column/FK/index structure."""
    h = hashlib.sha256()
    objects = fetch_all(
        conn,
        "SELECT type, name, tbl_name, COALESCE(sql, '') FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name",
    )
    for obj_type, name, tbl_name, sql in objects:
        h.update(f"{obj_type}|{name}|{tbl_name}|{_normalize_sql(as_str(sql))}\n".encode())
        if obj_type == "table":
            for col in fetch_all(conn, "SELECT * FROM pragma_table_xinfo(?)", (name,)):
                h.update(("col|" + "|".join(map(str, col)) + "\n").encode())
            for fk in fetch_all(conn, "SELECT * FROM pragma_foreign_key_list(?)", (name,)):
                h.update(("fk|" + "|".join(map(str, fk)) + "\n").encode())
        elif obj_type == "index":
            for col in fetch_all(conn, "SELECT * FROM pragma_index_xinfo(?)", (name,)):
                h.update(("ix|" + "|".join(map(str, col)) + "\n").encode())
    return h.hexdigest()


@functools.cache
def expected_fingerprint() -> str:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    try:
        apply_ddl(conn)
        conn.execute("COMMIT")
        return schema_fingerprint(conn)
    finally:
        conn.close()


def _names(conn: sqlite3.Connection, obj_type: str) -> set[str]:
    rows = fetch_all(
        conn,
        "SELECT name FROM sqlite_master WHERE type = ? AND name NOT LIKE 'sqlite_%'",
        (obj_type,),
    )
    return {as_str(r[0]) for r in rows}


def verify_schema(conn: sqlite3.Connection) -> None:
    """B5 unless the DB is intact and structurally identical to the shipped v1 DDL."""
    try:
        check = fetch_all(conn, "PRAGMA quick_check")
        version = as_int(fetch_all(conn, "PRAGMA user_version")[0][0])
        tables = _names(conn, "table")
        triggers = _names(conn, "trigger")
        fingerprint = schema_fingerprint(conn)
    except sqlite3.DatabaseError as exc:
        raise DatabaseUnavailableError(f"exec DB unreadable: {exc}") from exc
    if [tuple(r) for r in check] != [("ok",)]:
        raise DatabaseUnavailableError(f"exec DB integrity check failed: {check[:3]!r}")
    if version != SCHEMA_VERSION:
        raise SchemaMismatchError(f"user_version {version} != {SCHEMA_VERSION}")
    if tables != EXPECTED_TABLES:
        raise SchemaMismatchError(
            f"table set mismatch: missing={sorted(EXPECTED_TABLES - tables)} extra={sorted(tables - EXPECTED_TABLES)}"
        )
    if triggers != EXPECTED_TRIGGERS:
        raise SchemaMismatchError(f"trigger set mismatch: {sorted(triggers)}")
    if fingerprint != expected_fingerprint():
        raise SchemaMismatchError("structural schema fingerprint differs from authoritative v1 DDL")
