"""Schema: authoritative DDL drift, 34 tables / 4 triggers, fingerprint, PRAGMAs, read-only reader."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from qp_exec.journal import schema
from qp_exec.journal.db import open_reader, open_writer
from qp_exec.journal.errors import DatabaseUnavailableError, SchemaMismatchError
from qp_exec.journal.journal import Journal
from qp_exec.journal.model import JournalIdentity

REPO_ROOT = Path(__file__).resolve().parents[4]


def _doc_ddl() -> str:
    text = (REPO_ROOT / "doc" / "04-persistence-and-recovery.md").read_text(encoding="utf-8")
    section = text.split("### 2.2", 1)[1]
    match = re.search(r"```sql\n(.*?)```", section, re.DOTALL)
    assert match is not None
    return match.group(1)


def test_shipped_ddl_is_byte_identical_to_doc() -> None:
    assert schema.load_ddl() == _doc_ddl()


def test_object_inventory(raw_conn: sqlite3.Connection) -> None:
    rows = raw_conn.execute("SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
    tables = {n for t, n in rows if t == "table"}
    triggers = {n for t, n in rows if t == "trigger"}
    indexes = {n for t, n in rows if t == "index"}
    assert len(tables) == 34 and tables == schema.EXPECTED_TABLES
    assert len(triggers) == 4 and triggers == schema.EXPECTED_TRIGGERS
    assert len(indexes) == 26
    assert raw_conn.execute("PRAGMA user_version").fetchone() == (1,)
    assert "link_outbox" not in tables


def test_every_table_is_writable_and_readable(journal: Journal) -> None:
    for table in sorted(schema.EXPECTED_TABLES):
        journal.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()  # noqa: S608


def test_fresh_db_meta_initial_rows(journal: Journal) -> None:
    meta = journal.meta_snapshot()
    assert meta["schema_version"] == "1"
    assert re.fullmatch(r"[0-9a-f]{32}", meta["db_id"])
    assert meta["boot_seq"] == "1"
    assert journal.cold_start_report.branch == "CLEAN"
    assert journal.cold_start_report.prev_state == "STOPPED_CLEAN"


def test_writer_pragmas(fresh_db: Path) -> None:
    conn = open_writer(fresh_db)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("PRAGMA synchronous").fetchone() == (2,)
        assert conn.execute("PRAGMA foreign_keys").fetchone() == (1,)
        assert conn.execute("PRAGMA busy_timeout").fetchone() == (5000,)
        assert conn.execute("PRAGMA temp_store").fetchone() == (2,)
    finally:
        conn.close()


def test_reader_is_read_only_and_query_only(journal: Journal) -> None:
    with journal.reader(timeout_ms=200) as ro:
        assert ro.execute("PRAGMA query_only").fetchone() == (1,)
        assert ro.execute("SELECT value FROM exec_meta WHERE key = 'boot_seq'").fetchone() == ("1",)
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO exec_meta(key, value) VALUES ('x', 'y')")
    with pytest.raises(ValueError, match="timeout"):
        open_reader(Path("unused.db"), timeout_ms=60_000)


def test_fingerprint_stable_and_matches(fresh_db: Path) -> None:
    conn = open_writer(fresh_db)
    try:
        assert schema.schema_fingerprint(conn) == schema.expected_fingerprint()
        schema.verify_schema(conn)
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("tamper", "error"),
    [
        ("PRAGMA user_version = 2", SchemaMismatchError),
        ("CREATE TABLE link_outbox(id INTEGER PRIMARY KEY)", SchemaMismatchError),
        ("DROP TRIGGER trg_audit_no_update", SchemaMismatchError),
        ("DROP INDEX ux_outbound_idem", SchemaMismatchError),
        ("CREATE INDEX ix_extra ON audit_log(action)", SchemaMismatchError),
        ("ALTER TABLE audit_log ADD COLUMN extra TEXT", SchemaMismatchError),
    ],
)
def test_structural_tamper_is_b5(
    fresh_db: Path, identity: JournalIdentity, tamper: str, error: type[Exception]
) -> None:
    conn = sqlite3.connect(fresh_db, isolation_level=None)
    conn.execute(tamper)
    conn.close()
    with pytest.raises(error) as info:
        Journal.open(fresh_db, identity)
    assert getattr(info.value, "exit_code", None) == 78


def test_garbage_file_is_b5(tmp_path: Path, identity: JournalIdentity) -> None:
    bad = tmp_path / "exec.db"
    bad.write_bytes(b"definitely not sqlite" * 100)
    with pytest.raises(DatabaseUnavailableError):
        Journal.open(bad, identity)
