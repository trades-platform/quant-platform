"""Independent SQLite sequence/watermark store dedicated to qpm-<execution_group> (doc/05 §3.1).

Strictly separate from qp-exec's exec.db: qp_monitor owns and updates only its own seq_store.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from qp_contracts.ids import AccountId
from qp_contracts.model.common import ExecDomain, StreamCoord
from qp_contracts.model.facts import ReplayDoneFact

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS qpm_watermarks (
  broker_id       TEXT    NOT NULL,
  gateway_id      TEXT    NOT NULL,
  identity        TEXT    NOT NULL,
  account_id      TEXT    NOT NULL,
  segment         INTEGER NOT NULL CHECK (segment >= 0),
  epoch           TEXT,
  session_gen     TEXT    NOT NULL,
  last_seq        INTEGER NOT NULL DEFAULT 0 CHECK (last_seq >= 0),
  resync_next_seq INTEGER,
  updated_us      INTEGER NOT NULL,
  PRIMARY KEY (broker_id, gateway_id, identity, account_id, segment)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS qpm_replay_marks (
  broker_id        TEXT    NOT NULL,
  gateway_id       TEXT    NOT NULL,
  identity         TEXT    NOT NULL,
  account_id       TEXT    NOT NULL,
  segment          INTEGER NOT NULL CHECK (segment >= 0),
  session_gen      TEXT    NOT NULL,
  start_cursor_seq INTEGER NOT NULL CHECK (start_cursor_seq >= 0),
  cursor_seq       INTEGER NOT NULL CHECK (cursor_seq >= 0),
  recorded_us      INTEGER NOT NULL,
  PRIMARY KEY (broker_id, gateway_id, identity, account_id, segment, session_gen)
) WITHOUT ROWID;
"""


@dataclass(frozen=True, slots=True)
class MonitorWatermark:
    domain: ExecDomain
    account_id: AccountId
    segment: int
    epoch: str | None
    session_gen: str
    last_seq: int
    resync_next_seq: int | None
    updated_us: int


class MonitorSeqStore:
    """Dedicated SQLite seq_store for the independent qpm monitor session."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self._path = str(path)
        self._conn = sqlite3.connect(self._path, isolation_level=None)
        if self._path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = FULL")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._conn.executescript(_SCHEMA_SQL)

    def record_coord(self, coord: StreamCoord, *, updated_us: int) -> bool:
        """Advance stored seq for (domain, account_id, segment). Returns False if duplicate/stale."""
        d = coord.domain
        row = self._conn.execute(
            "SELECT last_seq FROM qpm_watermarks"
            " WHERE broker_id = ? AND gateway_id = ? AND identity = ? AND account_id = ? AND segment = ?",
            (d.broker_id, d.gateway_id, d.identity, coord.account_id, coord.segment),
        ).fetchone()
        if row is not None and int(row[0]) >= coord.seq:
            return False
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                "INSERT INTO qpm_watermarks("
                "  broker_id, gateway_id, identity, account_id, segment, epoch, session_gen, last_seq, updated_us"
                ") VALUES (?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(broker_id, gateway_id, identity, account_id, segment) DO UPDATE SET"
                "  epoch = excluded.epoch,"
                "  session_gen = excluded.session_gen,"
                "  last_seq = MAX(qpm_watermarks.last_seq, excluded.last_seq),"
                "  updated_us = excluded.updated_us",
                (
                    d.broker_id,
                    d.gateway_id,
                    d.identity,
                    coord.account_id,
                    coord.segment,
                    coord.epoch,
                    coord.session_gen,
                    coord.seq,
                    updated_us,
                ),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        return True

    def record_resync(self, coord: StreamCoord, next_seq: int, *, updated_us: int) -> None:
        d = coord.domain
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                "INSERT INTO qpm_watermarks("
                "  broker_id, gateway_id, identity, account_id, segment, epoch, session_gen,"
                "  last_seq, resync_next_seq, updated_us"
                ") VALUES (?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(broker_id, gateway_id, identity, account_id, segment) DO UPDATE SET"
                "  epoch = excluded.epoch,"
                "  session_gen = excluded.session_gen,"
                "  last_seq = MAX(qpm_watermarks.last_seq, excluded.last_seq),"
                "  resync_next_seq = excluded.resync_next_seq,"
                "  updated_us = excluded.updated_us",
                (
                    d.broker_id,
                    d.gateway_id,
                    d.identity,
                    coord.account_id,
                    coord.segment,
                    coord.epoch,
                    coord.session_gen,
                    coord.seq,
                    next_seq,
                    updated_us,
                ),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def record_replay_done(self, fact: ReplayDoneFact, *, updated_us: int) -> None:
        d = fact.coord.domain
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                "INSERT INTO qpm_replay_marks("
                "  broker_id, gateway_id, identity, account_id, segment, session_gen,"
                "  start_cursor_seq, cursor_seq, recorded_us"
                ") VALUES (?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(broker_id, gateway_id, identity, account_id, segment, session_gen) DO UPDATE SET"
                "  start_cursor_seq = excluded.start_cursor_seq,"
                "  cursor_seq = excluded.cursor_seq,"
                "  recorded_us = excluded.recorded_us",
                (
                    d.broker_id,
                    d.gateway_id,
                    d.identity,
                    fact.account_id,
                    fact.coord.segment,
                    fact.coord.session_gen,
                    fact.start_cursor_seq,
                    fact.cursor_seq,
                    updated_us,
                ),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def get_watermark(
        self,
        domain: ExecDomain,
        account_id: AccountId,
        *,
        segment: int | None = None,
    ) -> MonitorWatermark | None:
        if segment is None:
            row = self._conn.execute(
                "SELECT segment, epoch, session_gen, last_seq, resync_next_seq, updated_us"
                " FROM qpm_watermarks"
                " WHERE broker_id = ? AND gateway_id = ? AND identity = ? AND account_id = ?"
                " ORDER BY segment DESC LIMIT 1",
                (domain.broker_id, domain.gateway_id, domain.identity, account_id),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT segment, epoch, session_gen, last_seq, resync_next_seq, updated_us"
                " FROM qpm_watermarks"
                " WHERE broker_id = ? AND gateway_id = ? AND identity = ? AND account_id = ? AND segment = ?",
                (domain.broker_id, domain.gateway_id, domain.identity, account_id, segment),
            ).fetchone()
        if row is None:
            return None
        return MonitorWatermark(
            domain=domain,
            account_id=account_id,
            segment=int(row[0]),
            epoch=str(row[1]) if row[1] is not None else None,
            session_gen=str(row[2]),
            last_seq=int(row[3]),
            resync_next_seq=int(row[4]) if row[4] is not None else None,
            updated_us=int(row[5]),
        )

    def close(self) -> None:
        self._conn.close()
