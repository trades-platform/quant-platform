"""Strict coercion of SQLite row values into typed Python values (mypy-strict friendly)."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from typing import Any

from qp_exec.journal.errors import CorruptRowError

Params = Sequence[object] | dict[str, object]


def as_int(value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise CorruptRowError(f"expected INTEGER, got {type(value).__name__}")


def as_opt_int(value: object) -> int | None:
    return None if value is None else as_int(value)


def as_str(value: object) -> str:
    if isinstance(value, str):
        return value
    raise CorruptRowError(f"expected TEXT, got {type(value).__name__}")


def as_opt_str(value: object) -> str | None:
    return None if value is None else as_str(value)


def fetch_one(conn: sqlite3.Connection, sql: str, params: Params = ()) -> tuple[Any, ...] | None:
    row = conn.execute(sql, params).fetchone()
    if row is None:
        return None
    return tuple(row)


def fetch_all(conn: sqlite3.Connection, sql: str, params: Params = ()) -> list[tuple[Any, ...]]:
    return [tuple(r) for r in conn.execute(sql, params).fetchall()]


def scalar_int(conn: sqlite3.Connection, sql: str, params: Params = ()) -> int:
    row = fetch_one(conn, sql, params)
    if row is None:
        raise CorruptRowError("scalar query returned no row")
    return as_int(row[0])


def exists(conn: sqlite3.Connection, sql: str, params: Params = ()) -> bool:
    return fetch_one(conn, sql, params) is not None
