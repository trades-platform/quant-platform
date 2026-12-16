"""qp-exec alignment with the qp-ctl extensions: CTL digest in the audit log, post-commit isolation, typed detail,
DB-sourced scopes, freeze reuse, `pause(cancel_open)` upgrade, `resume_preview`, `audit_receipt`, views."""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from collections.abc import Awaitable, Callable
from typing import Any

import msgspec
import pytest

from qp_contracts.ctl.actions import (
    AccountReqParams,
    AuditReceiptParams,
    AuditTailParams,
    BarrierCloseParams,
    EmptyParams,
    FreezeParams,
    OperationsParams,
    PauseParams,
    ResumeParams,
    ResumePreviewParams,
    StrategyOptParams,
)
from qp_contracts.ctl.canonical import ctl_params_digest, resume_preview_digest
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.ctl.messages import CTL_CAPABILITIES
from qp_contracts.enums import FreezeReason, OrderBiz
from qp_contracts.model.ctl_views import EvidenceBlob
from qp_contracts.model.target import (
    BookConfig,
    DirectLimitParams,
    ExecProfile,
    ProfileBounds,
    RouteEntry,
    UniverseConfig,
)
from qp_contracts.money import E4, E8
from qp_exec.ctl import StrategyLive, book_config_body, views
from qp_exec.journal import audit, barriers, orders, strategies
from qp_exec.journal.audit import AuditOutcome, WriteBody, WriteRequest
from qp_exec.journal.errors import NotFoundError
from qp_exec.journal.orders import TargetSpec

ACCT = "ACCOUNT:a1"
CAP = 1_000_000 * E4


def _book() -> BookConfig:
    return BookConfig(
        book="main",
        capital_e4=CAP,
        routes=(RouteEntry(account_id="a1", share_e8=E8, allocation_e4=CAP),),
        universe=UniverseConfig(),
        enabled_biz=(OrderBiz.BUY, OrderBiz.SELL),
        exec_default=ExecProfile(name="dl", params=DirectLimitParams()),
        exec_allowed={"dl": ProfileBounds(algo="DirectLimit")},
        max_gross_e4=CAP,
        max_name_e4=CAP,
        max_daily_buy_e4=CAP,
        max_orders_per_min=60,
        max_open_orders=20,
        max_cancels_per_min=60,
        max_signal_age_ms=5000,
        max_ttl_ms=60_000,
    )


def _run(ctl_env: Callable[[], Any], body: Callable[[Any], Awaitable[None]]) -> None:
    async def main() -> None:
        env = ctl_env()
        await env.server.start()
        try:
            await body(env)
        finally:
            await env.server.close()

    asyncio.run(main())


def _audit_row(env: Any, key: str) -> tuple[str, str]:
    row = env.journal.conn.execute(
        "SELECT params_canonical, digest FROM audit_log WHERE request_key = ?", (key,)
    ).fetchone()
    return str(row[0]), str(row[1])


def _activate(env: Any, legs: tuple[str, ...] = ("600000.SH", "600519.SH")) -> None:
    """Strategy s1 active on a1 with an ACCEPTED target holding `legs` (written straight to the journal)."""
    j = env.journal
    with j.transaction() as uow:
        strategies.ensure_strategy(uow, "s1")
        ph = strategies.put_blob(uow, "PARAMS", "{}")
        bh = strategies.put_blob(uow, "BOOK_CONFIG", book_config_body(_book()))
        spec = strategies.GenerationSpec("demo:Strategy", "a" * 64, "e" * 64, ph, bh)
        strategies.register_generation(uow, "s1", spec, None)
        strategies.activate_generation(uow, strategies.ActivationRequest("s1", 1, None, None, {"a1": CAP}))
        orders.accept_target(
            uow,
            TargetSpec(
                "s1",
                "main",
                1,
                1,
                "FULL",
                "dl",
                uow.now_us,
                60_000,
                uow.now_us + 3_600_000_000,
                "ACCEPTED",
                {"legs": [{"symbol": s, "qty": 100} for s in legs]},
            ),
        )


def _symbol_hold(env: Any, symbol: str) -> int:
    with env.journal.transaction() as uow:
        return barriers.open_barrier(
            uow, barriers.BarrierSpec("a1", "manual", "MANUAL_HOLD", scope_level="SYMBOL", symbol=symbol)
        )


def test_external_write_audits_the_ctl_digest_and_canonical_envelope(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any) -> None:
        cli = await env.connect()
        params = PauseParams(reason="ops")
        assert (await cli.call("pause", params, key="web.k1")).status == "OK"
        canon, digest = _audit_row(env, "web.k1")
        expected_canon, expected_digest = ctl_params_digest("pause", "GLOBAL", params)
        assert (canon.encode(), digest) == (expected_canon, expected_digest)
        assert hashlib.sha256(canon.encode()).hexdigest() == digest
        await cli.close()

    _run(ctl_env, body)


def test_post_commit_failures_never_escape_or_skip_callbacks(ctl_env: Callable[[], Any]) -> None:
    env = ctl_env()
    tx = env.journal._tx
    reported: list[BaseException] = []
    ran: list[str] = []
    tx._on_post_commit_error = reported.append

    def boom_listener(_account: str, _reason: str) -> None:
        raise RuntimeError("listener down")

    tx._on_gate_frozen = boom_listener

    def body(uow: Any) -> WriteBody:
        uow.freeze_gate("a1", "manual")

        def bad() -> None:
            raise NotFoundError("typed, but after COMMIT")

        uow.after_commit(bad)
        uow.after_commit(lambda: ran.append("second"))
        return WriteBody(AuditOutcome("OK", {"x": 1}))

    res = env.journal.execute(WriteRequest("k-post", "data_restart", "GLOBAL"), body)
    assert res.result == {"x": 1} and not res.replayed
    assert audit.lookup(env.journal.conn, "k-post") is not None
    assert ran == ["second"] and len(reported) == 1 and isinstance(reported[0], NotFoundError)
    assert env.journal.faulted  # gate publication failure is fail-closed


def test_unconfirmed_commit_is_rechecked_with_the_replay_rule(
    ctl_env: Callable[[], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def body(env: Any) -> None:
        cli = await env.connect(caps=("err_detail",))
        first = env.result(await cli.call("pause", PauseParams(reason="ops"), key="K"), "pause")
        real = env.journal.execute

        def fault(req: WriteRequest, fn: Any) -> Any:
            raise sqlite3.OperationalError("disk I/O error during COMMIT")

        monkeypatch.setattr(env.journal, "execute", fault)
        other = await cli.call("pause", PauseParams(reason="different"), key="K")
        assert other.code is CtlCode.E_CONFLICT and other.detail.reason == "REQUEST_KEY_DIGEST_MISMATCH"
        same = env.result(await cli.call("pause", PauseParams(reason="ops"), key="K"), "pause")
        assert (same.pause_id, same.audit_id) == (first.pause_id, first.audit_id)
        unknown = await cli.call("pause", PauseParams(reason="ops"), key="never-written")
        assert unknown.code is CtlCode.E_INTERNAL and unknown.detail.reason == "RESULT_UNKNOWN"
        monkeypatch.setattr(env.journal, "execute", real)
        await cli.close()

    _run(ctl_env, body)


def test_capabilities_are_declared_and_err_detail_is_negotiated(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any) -> None:
        full = await env.connect(caps=tuple(CTL_CAPABILITIES))
        assert full.cc.capabilities == frozenset(CTL_CAPABILITIES)
        await full.call("pause", PauseParams(reason="ops"), key="d1")
        rich = await full.call("pause", PauseParams(reason="x"), key="d1")
        assert rich.detail is not None and rich.detail.reason == "REQUEST_KEY_DIGEST_MISMATCH"
        bare = await env.connect()
        plain = await bare.call("pause", PauseParams(reason="y"), key="d1")
        assert plain.code is CtlCode.E_CONFLICT and plain.detail is None
        for c in (full, bare):
            await c.close()

    _run(ctl_env, body)


def test_db_sourced_scopes_are_checked_before_kind_and_version(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any) -> None:
        cli = await env.connect()
        acct = env.result(await cli.call("pause", PauseParams(reason="ops"), scope=ACCT), "pause")
        wrong = await cli.call("resume", ResumeParams(pause_id=acct.pause_id, pause_ver=99, reason="r"))
        assert (wrong.code, wrong.field) == (CtlCode.E_SCOPE, "scope_key")
        stale = await cli.call("resume", ResumeParams(pause_id=acct.pause_id, pause_ver=99, reason="r"), scope=ACCT)
        assert stale.code is CtlCode.E_CONFLICT
        missing = await cli.call("resume", ResumeParams(pause_id="pz-none", pause_ver=1, reason="r"))
        assert missing.code is CtlCode.E_NOT_FOUND

        frz = env.result(
            await cli.call("freeze", FreezeParams(account_id="a1", reason=FreezeReason.OPERATOR), scope=ACCT), "freeze"
        )
        ev = EvidenceBlob(media_type="text/csv", content="acct=a1;verified=1", captured_us=1, source_ref="file:x")
        close = BarrierCloseParams(barrier_id=frz.barrier_id, barrier_state_ver=1, evidence=ev, reason="ok")
        as_symbol = await cli.call("unfreeze", close, scope="SYMBOL:a1:600519.SH")
        assert as_symbol.code is CtlCode.E_SCOPE
        other_acct = await cli.call("barrier_close", close, scope="ACCOUNT:a2")
        assert other_acct.code is CtlCode.E_SCOPE
        await cli.close()

    _run(ctl_env, body)


def test_operator_freeze_reuses_only_open_manual_holds(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any) -> None:
        with env.journal.transaction() as uow:
            auto = barriers.open_barrier(uow, barriers.BarrierSpec("a1", "unknown_order", "MANUAL_HOLD"))
        cli = await env.connect()
        p = FreezeParams(account_id="a1", reason=FreezeReason.OPERATOR)
        first = env.result(await cli.call("freeze", p, scope=ACCT), "freeze")
        second = env.result(await cli.call("freeze", p, scope=ACCT), "freeze")
        assert first.barrier_id != auto and second.barrier_id == first.barrier_id
        assert second.audit_id != first.audit_id and second.barrier_state_ver == 1
        codes = [r[0] for r in env.journal.conn.execute("SELECT result_code FROM audit_log WHERE action = 'freeze'")]
        assert codes == ["OK", "ALREADY_FROZEN"]
        row = env.journal.conn.execute(
            "SELECT reason, state, evidence_json FROM resync_barriers WHERE barrier_id = ?", (first.barrier_id,)
        ).fetchone()
        assert tuple(row) == ("manual", "MANUAL_HOLD", None)
        await cli.close()

    _run(ctl_env, body)


def test_pause_cancel_open_upgrades_once_per_boot(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any) -> None:
        cli = await env.connect()
        created = env.result(await cli.call("pause", PauseParams(reason="ops")), "pause")
        upgraded = env.result(await cli.call("pause", PauseParams(reason="ops", cancel_open=True)), "pause")
        again = env.result(await cli.call("pause", PauseParams(reason="ops", cancel_open=True)), "pause")
        plain = env.result(await cli.call("pause", PauseParams(reason="ops")), "pause")
        assert [r.pause_ver for r in (created, upgraded, again, plain)] == [1, 2, 2, 2]
        codes = [r[0] for r in env.journal.conn.execute("SELECT result_code FROM audit_log WHERE action = 'pause'")]
        assert codes == ["OK", "CANCEL_UPGRADED", "ALREADY_PAUSED", "ALREADY_PAUSED"]
        cancels = [c.result.result.get("cancel_open") for c in env.hooks.committed]
        assert cancels == [False, True, True, False]
        await cli.close()

    _run(ctl_env, body)


def test_resume_preview_tracks_legs_and_last_gate_without_mutating(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any) -> None:
        _activate(env)
        env.hooks.leases = {"s1": StrategyLive("LIVE", True)}
        cli = await env.connect()
        pause = env.result(await cli.call("pause", PauseParams(reason="ops")), "pause")
        prm = ResumePreviewParams(pause_id=pause.pause_id, pause_ver=pause.pause_ver)
        conn = env.journal.conn
        before = (
            conn.execute("PRAGMA data_version").fetchone(),
            conn.execute("SELECT COUNT(*) FROM audit_log").fetchone(),
        )
        view = env.result(await cli.call("resume_preview", prm), "resume_preview")
        assert view.complete and view.last_gate and len(view.paths) == 1
        (path,) = view.paths
        assert (path.strategy_id, path.book, path.account_id, path.may_trade) == ("s1", "main", "a1", True)
        assert [leg.symbol for leg in path.legs] == ["600000.SH", "600519.SH"]
        assert view.evidence_digest == resume_preview_digest(view)
        assert (
            conn.execute("PRAGMA data_version").fetchone(),
            conn.execute("SELECT COUNT(*) FROM audit_log").fetchone(),
        ) == before

        a = _symbol_hold(env, "600000.SH")
        held_a = env.result(await cli.call("resume_preview", prm), "resume_preview")
        assert held_a.paths[0].partial == ("SOME_LEGS_SYMBOL_HELD",) and held_a.paths[0].legs[0].barrier_id == a
        with env.journal.transaction() as uow:
            uow.conn.execute("UPDATE resync_barriers SET state = 'VERIFIED' WHERE barrier_id = ?", (a,))
        _symbol_hold(env, "600519.SH")
        held_b = env.result(await cli.call("resume_preview", prm), "resume_preview")
        assert held_b.paths[0].partial == held_a.paths[0].partial
        assert held_b.evidence_digest != held_a.evidence_digest
        _symbol_hold(env, "600000.SH")
        all_held = env.result(await cli.call("resume_preview", prm), "resume_preview").paths[0]
        assert "ALL_LEGS_SYMBOL_HELD" in all_held.blockers and not all_held.may_trade and all_held.open_for_new

        wrong = await cli.call("resume_preview", ResumePreviewParams(pause_id=pause.pause_id, pause_ver=9))
        assert wrong.code is CtlCode.E_CONFLICT
        await cli.close()

    _run(ctl_env, body)


def test_audit_receipt_projects_the_same_first_result(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any) -> None:
        cli = await env.connect()
        wrote = env.result(await cli.call("pause", PauseParams(reason="ops"), key="rk-1"), "pause")
        rec = env.result(await cli.call("audit_receipt", AuditReceiptParams(request_key="rk-1")), "audit_receipt")
        assert rec.state == "COMMITTED" and rec.same_boot and rec.pause == wrote
        assert rec.digest == _audit_row(env, "rk-1")[1]
        none = env.result(await cli.call("audit_receipt", AuditReceiptParams(request_key="rk-x")), "audit_receipt")
        assert none.state == "NOT_FOUND" and none.entry is None
        await cli.close()

    _run(ctl_env, body)


def test_views_carry_domain_segment_book_ver_and_bounded_intents(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any) -> None:
        _activate(env, legs=("600519.SH",))
        _symbol_hold(env, "600519.SH")
        cli = await env.connect(caps=("bounded_intents",))
        view = env.result(await cli.call("barriers", EmptyParams()), "barriers")
        (b,) = view.barriers
        assert b.domain is not None and b.domain.identity == "qpx-g1" and b.segment == 0
        assert all(w.domain == b.domain and w.observe_all is False for w in view.watermarks)
        cat = env.result(await cli.call("strategy_catalog", StrategyOptParams(strategy_id="s1")), "strategy_catalog")
        assert cat.items[0].book_ver is not None
        bounded = env.result(await cli.call("open_intents", AccountReqParams(account_id="a1")), "open_intents")
        assert (bounded.truncated, bounded.total) == (False, 0)
        legacy = await env.connect()
        raw = await legacy.call("open_intents", AccountReqParams(account_id="a1"))
        assert msgspec.msgpack.decode(raw.result) == {"items": []}
        for c in (cli, legacy):
            await c.close()

    _run(ctl_env, body)


LONG_BOOK = "BOOK:" + "a" * 64 + ":main"  # 74 chars: needs long_scope on the reading side


def test_long_scope_results_need_the_long_scope_capability(ctl_env: Callable[[], Any]) -> None:
    async def body(env: Any) -> None:
        writer = await env.connect(caps=("long_scope",))
        pause = env.result(
            await writer.call("pause", PauseParams(reason="ops"), scope=LONG_BOOK, key="rk-long"), "pause"
        )
        env.journal.accept_long_op(WriteRequest("rk-long-op", "strat_start", "STRATEGY:" + "a" * 64), None, "ACCEPTED")
        reads: list[tuple[str, msgspec.Struct]] = [
            ("audit_tail", AuditTailParams()),
            ("risk_and_queues", EmptyParams()),
            ("operations", OperationsParams()),
            ("resume_preview", ResumePreviewParams(pause_id=pause.pause_id, pause_ver=pause.pause_ver)),
            ("audit_receipt", AuditReceiptParams(request_key="rk-long")),
        ]
        legacy = await env.connect(caps=("err_detail",))
        for action, params in reads:
            resp = await legacy.call(action, params)
            assert (resp.code, resp.detail.reason) == (CtlCode.E_UNSUPPORTED, "NEEDS_LONG_SCOPE"), action
            assert (await writer.call(action, params)).status == "OK", action
        for c in (writer, legacy):
            await c.close()

    _run(ctl_env, body)


def test_audit_tail_scope_filter_is_exact_and_case_sensitive(ctl_env: Callable[[], Any]) -> None:
    env = ctl_env()
    scopes = ["STRATEGY:s_1", "BOOK:s_1:main", "BOOK:sx1:main", "BOOK:S_1:main", "STRATEGY:s_10", "BOOK:s_10:main"]
    with env.journal.transaction() as uow:
        for i, scope in enumerate(scopes):
            audit.append(uow.conn, WriteRequest(f"rk-{i}", "pause", scope), AuditOutcome("OK"), uow.now_us)

    def tail(scope: str) -> set[str]:
        return {e.scope_key for e in views.audit_tail(env.journal.conn, AuditTailParams(scope=scope)).items}

    assert tail("STRATEGY:s_1") == {"STRATEGY:s_1", "BOOK:s_1:main"}
    assert tail("BOOK:s_1:main") == {"BOOK:s_1:main"}
    assert tail("BOOK:s_1") == {"BOOK:s_1:main"}
    assert tail("STRATEGY:S_1") == {"BOOK:S_1:main"}
