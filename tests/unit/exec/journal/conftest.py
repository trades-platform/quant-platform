"""Shared fixtures for real-SQLite journal G2 tests (temporary v1 DBs, fake clock, event recorders)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from qp_exec.journal import orders, schema, strategies, streams
from qp_exec.journal.canonical import canonical_json
from qp_exec.journal.journal import Journal, initialize_database
from qp_exec.journal.model import ExecDomain, JournalIdentity

DOMAIN = ExecDomain("SIMBROKER", "gw-test", "qpx-test")
IDENTITY = JournalIdentity(DOMAIN)
H64 = "a" * 64


class FakeClock:
    def __init__(self, start_us: int = 1_700_000_000_000_000) -> None:
        self.now = start_us

    def __call__(self) -> int:
        self.now += 1000
        return self.now


@dataclass
class Recorder:
    faults: list[BaseException] = field(default_factory=list)
    frozen: list[tuple[str, str]] = field(default_factory=list)

    def on_fault(self, exc: BaseException) -> None:
        self.faults.append(exc)

    def on_gate_frozen(self, account_id: str, reason: str) -> None:
        self.frozen.append((account_id, reason))


@pytest.fixture
def identity() -> JournalIdentity:
    return IDENTITY


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "exec.db"


@pytest.fixture
def fresh_db(db_path: Path) -> Path:
    initialize_database(db_path, IDENTITY, "20261216")
    return db_path


@pytest.fixture
def recorder() -> Recorder:
    return Recorder()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


Opener = Callable[..., Journal]


@pytest.fixture
def opener(fresh_db: Path, clock: FakeClock, recorder: Recorder) -> Iterator[Opener]:
    opened: list[Journal] = []

    def _open(identity: JournalIdentity = IDENTITY, path: Path | None = None) -> Journal:
        j = Journal.open(
            path or fresh_db,
            identity,
            clock=clock,
            on_fault=recorder.on_fault,
            on_gate_frozen=recorder.on_gate_frozen,
        )
        opened.append(j)
        return j

    yield _open
    for j in opened:
        j.close()


@pytest.fixture
def journal(opener: Opener) -> Journal:
    return opener()


@pytest.fixture
def raw_conn() -> Iterator[sqlite3.Connection]:
    """In-memory v1 schema with foreign keys enforced, for direct constraint tests."""
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.execute("PRAGMA foreign_keys = ON")
    schema.apply_ddl(conn)
    conn.execute("COMMIT")
    yield conn
    conn.close()


class Kit:
    """Seeding helpers operating through the public journal repositories."""

    def __init__(self) -> None:
        self.caps: dict[str, int] = {"ACC-A": 10_000_000, "ACC-B": 10_000_000}
        self._parents = 0

    def book_config(self, book: str, routes: dict[str, int]) -> str:
        return canonical_json(
            {"book": book, "routes": [{"account_id": a, "allocation_e4": v} for a, v in sorted(routes.items())]}
        )

    def register(self, j: Journal, sid: str, routes: dict[str, int], book: str = "b1") -> int:
        with j.transaction() as uow:
            strategies.ensure_strategy(uow, sid)
            params = strategies.put_blob(uow, "PARAMS", canonical_json({"sid": sid, "routes": sorted(routes)}))
            book_hash = strategies.put_blob(uow, "BOOK_CONFIG", self.book_config(book, routes))
            latest = strategies.latest_generation(uow.conn, sid)
            spec = strategies.GenerationSpec("pkg.mod:Entry", H64, "b" * 64, params, book_hash)
            return strategies.register_generation(uow, sid, spec, latest)

    def activation_request(self, conn: sqlite3.Connection, sid: str, gen: int) -> strategies.ActivationRequest:
        current = strategies.active_generation(conn, sid)
        row = conn.execute("SELECT MAX(book_ver) FROM book_versions WHERE strategy_id = ?", (sid,)).fetchone()
        return strategies.ActivationRequest(sid, gen, current, row[0], dict(self.caps))

    def activate(self, j: Journal, sid: str, gen: int) -> strategies.ActivationOutcome:
        with j.transaction() as uow:
            return strategies.activate_generation(uow, self.activation_request(uow.conn, sid, gen))

    def strategy(self, j: Journal, sid: str, routes: dict[str, int], book: str = "b1") -> int:
        gen = self.register(j, sid, routes, book)
        assert self.activate(j, sid, gen).activated
        return gen

    def account(self, j: Journal, account_id: str, observe_all: bool = False) -> None:
        with j.transaction() as uow:
            orders.register_actor(uow, account_id)
            streams.init_domain(uow, account_id, observe_all, "ep-1")

    def order(
        self,
        j: Journal,
        account_id: str = "ACC-A",
        *,
        side: str = "BUY",
        state: str = "DISPATCHING",
        symbol: str = "600000.SH",
        entity: str = "ENT-1",
    ) -> orders.PreparedSlice:
        self._parents += 1
        parent_id = f"par-{self._parents}"
        with j.transaction() as uow:
            orders.create_parent(
                uow,
                orders.ParentOrderSpec(
                    parent_id, account_id, "s1", "b1", "20261216", symbol, "BUY", "prof", "mk", "X", 9_999
                ),
            )
            return orders.prepare_slice(
                uow,
                orders.SliceIntent(
                    parent_id=parent_id,
                    slice_idx=1,
                    account_id=account_id,
                    strategy_id="s1",
                    book_id="b1",
                    generation=1,
                    target_id=1,
                    trading_day="20261216",
                    symbol=symbol,
                    side=side,
                    entity_id=entity,
                    biz="BUY" if side == "BUY" else "SELL",
                    qty=100,
                    broker_session_gen=f"{j.boot_seq}:s",
                    conn_gen=f"{j.boot_seq}:1",
                    abs_deadline_us=9_999,
                    price_e4=100_000,
                    dispatch_state=state,
                    reservation=orders.ReservationSpec(reserved_cash_e4=10_000_000),
                ),
            )


@pytest.fixture
def kit() -> Kit:
    return Kit()
