"""`exec_meta` key/value repository and identity binding (doc/04 §1.4, §2.2 table 0)."""

from __future__ import annotations

import sqlite3

from qp_exec.journal.errors import CorruptRowError, IdentityMismatchError
from qp_exec.journal.model import STOPPED_CLEAN, JournalIdentity, is_db_id
from qp_exec.journal.rows import as_str, fetch_all, fetch_one

REQUIRED_KEYS: frozenset[str] = frozenset(
    {
        "db_id",
        "broker_id",
        "gateway_id",
        "exec_identity",
        "boot_seq",
        "current_trading_day",
        "schema_version",
        "clean_shutdown",
        "exec_lifecycle_state",
        "shutdown_attempt",
    }
)


# Missing/unknown lifecycle keys are an UNCLEAN cold start, not a B5 refusal (doc/04 §6.1 row 3).
LIFECYCLE_KEYS: frozenset[str] = frozenset({"clean_shutdown", "exec_lifecycle_state", "shutdown_attempt"})
IDENTITY_KEYS: frozenset[str] = REQUIRED_KEYS - LIFECYCLE_KEYS


def get(conn: sqlite3.Connection, key: str) -> str | None:
    row = fetch_one(conn, "SELECT value FROM exec_meta WHERE key = ?", (key,))
    return None if row is None else as_str(row[0])


def require(conn: sqlite3.Connection, key: str) -> str:
    value = get(conn, key)
    if value is None:
        raise CorruptRowError(f"exec_meta.{key} missing")
    return value


def require_int(conn: sqlite3.Connection, key: str) -> int:
    raw = require(conn, key)
    if not raw.isdigit():
        raise CorruptRowError(f"exec_meta.{key}={raw!r} is not a non-negative integer string")
    return int(raw)


def put(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO exec_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def snapshot(conn: sqlite3.Connection) -> dict[str, str]:
    return {as_str(k): as_str(v) for k, v in fetch_all(conn, "SELECT key, value FROM exec_meta")}


def initial_rows(identity: JournalIdentity, db_id: str, trading_day: str) -> dict[str, str]:
    """Fresh-DB rows: boot_seq='0', STOPPED_CLEAN, clean_shutdown='1', shutdown_attempt='0' (doc/04 §6.1)."""
    d = identity.domain
    return {
        "db_id": db_id,
        "broker_id": d.broker_id,
        "gateway_id": d.gateway_id,
        "exec_identity": d.exec_identity,
        "boot_seq": "0",
        "current_trading_day": trading_day,
        "schema_version": "1",
        "clean_shutdown": "1",
        "exec_lifecycle_state": STOPPED_CLEAN,
        "shutdown_attempt": "0",
    }


def verify_identity(conn: sqlite3.Connection, identity: JournalIdentity) -> str:
    """B5 unless every persisted identity key matches the configuration; returns the persisted db_id."""
    meta = snapshot(conn)
    missing = sorted(IDENTITY_KEYS - meta.keys())
    if missing:
        raise IdentityMismatchError(f"exec_meta missing required keys {missing}")
    d = identity.domain
    expected = {"broker_id": d.broker_id, "gateway_id": d.gateway_id, "exec_identity": d.exec_identity}
    if identity.db_id is not None:
        expected["db_id"] = identity.db_id
    for key, want in expected.items():
        if meta[key] != want:
            raise IdentityMismatchError(f"exec_meta.{key}={meta[key]!r} != configured {want!r}")
    if meta["schema_version"] != "1" or not is_db_id(meta["db_id"]):
        raise IdentityMismatchError("exec_meta schema_version/db_id malformed")
    return meta["db_id"]


def verify_gateway(conn: sqlite3.Connection, hello_gateway_id: str) -> None:
    """Post-handshake check: `hello_ack.gateway_id` must equal `exec_meta.gateway_id` (B5)."""
    persisted = require(conn, "gateway_id")
    if hello_gateway_id != persisted:
        raise IdentityMismatchError(f"hello_ack.gateway_id={hello_gateway_id!r} != exec_meta {persisted!r}")
