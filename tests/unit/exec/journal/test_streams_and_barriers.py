"""Event inbox, ResyncFact, 4-predicate ReplayDoneFact, 5-check VERIFIED barrier and manual closure (doc/04 §3-§5)."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from qp_exec.journal import barriers, orders, streams
from qp_exec.journal.barriers import BarrierSpec, LiveView, ManualCloseRequest, ManualEvidence, VerifyRequest
from qp_exec.journal.errors import InvalidTransitionError, ProjectionConflictError, StaleVersionError
from qp_exec.journal.journal import Journal
from qp_exec.journal.model import ExecDomain

ACC = "ACC-A"


def _fact(seq: int, payload: dict[str, object] | None = None, segment: int = 0) -> streams.InboxFact:
    return streams.InboxFact(ACC, segment, seq, "1:s", "OrderFact", 10, payload or {"seq": seq})


def _wm(j: Journal) -> streams.Watermark:
    wm = streams.get_watermark(j.conn, j.domain, ACC)
    assert wm is not None
    return wm


def _replay(j: Journal, **kw: object) -> streams.ReplayDoneFact:
    base: dict[str, object] = {
        "domain": j.domain,
        "account_id": ACC,
        "segment": 0,
        "broker_session_gen": f"{j.boot_seq}:sess-1",
        "epoch": "ep-1",
        "start_cursor_seq": 0,
        "cursor_seq": 40,
        "auth_observe_all": False,
    }
    base.update(kw)
    return streams.ReplayDoneFact(**base)


@pytest.fixture
def acct(journal: Journal, kit) -> Journal:
    kit.account(journal, ACC)
    return journal


# ----------------------------------------------------------------------------- inbox / watermarks


def test_inbox_dedupes_replays_and_freezes_on_conflict(acct: Journal, recorder) -> None:
    with acct.transaction() as uow:
        assert streams.record_fact(uow, _fact(1))
        assert not streams.record_fact(uow, _fact(1))
        assert streams.record_fact(uow, _fact(3))
    wm = _wm(acct)
    assert (wm.last_applied_seq, wm.verified_seq, wm.verified_by) == (3, 1, "EVENT")
    with pytest.raises(ProjectionConflictError), acct.transaction() as uow:
        streams.record_fact(uow, _fact(1, {"other": True}))
    assert (ACC, "inbox_conflict") in recorder.frozen
    assert acct.conn.execute("SELECT COUNT(*) FROM event_inbox").fetchone() == (2,)


def test_resync_fact_opens_new_segment_row_and_barrier(acct: Journal, recorder) -> None:
    with acct.transaction() as uow:
        streams.record_fact(uow, _fact(1))
        bid = streams.on_resync(uow, streams.ResyncSpec(ACC, "SERVER_RESYNC", 77, "ep-2", continuity_provable=True))
    wm = _wm(acct)
    assert (wm.segment, wm.resync_next_seq, wm.verified_seq, wm.epoch) == (1, 77, 0, "ep-2")  # new epoch: fresh
    assert _rows(acct)[0] == (0, "ep-1", 1, None)  # previous segment row is immutable
    b = barriers.get(acct.conn, bid)
    assert b is not None and (b.state, b.reason, b.next_seq, b.segment) == ("OPEN", "SERVER_RESYNC", 77, 1)
    assert (ACC, "SERVER_RESYNC") in recorder.frozen
    assert not orders.account_gate(acct.conn, ACC).open


@pytest.mark.parametrize(("epoch", "provable"), [(None, True), ("ep-2", False)])
def test_unprovable_resync_is_manual_hold(acct: Journal, epoch: str | None, provable: bool) -> None:
    with acct.transaction() as uow:
        bid = streams.on_resync(uow, streams.ResyncSpec(ACC, "SERVER_RESYNC", 5, epoch, provable))
    b = barriers.get(acct.conn, bid)
    assert b is not None and b.state == "MANUAL_HOLD"


def test_visibility_change_persists_observe_all(acct: Journal) -> None:
    with acct.transaction() as uow:
        with pytest.raises(ValueError, match="observe_all"):
            streams.on_resync(uow, streams.ResyncSpec(ACC, "VISIBILITY_CHANGED", 5, "ep-1", True))
        streams.on_resync(uow, streams.ResyncSpec(ACC, "VISIBILITY_CHANGED", 5, "ep-1", True, observe_all=True))
    assert _wm(acct).observe_all == 1


# ----------------------------------------------------------------------------- ReplayDoneFact


def test_trusted_replay_done_advances_verified_seq(acct: Journal) -> None:
    with acct.transaction() as uow:
        out = streams.apply_replay_done(uow, _replay(acct))
    assert out == streams.ReplayDoneOutcome(True, (), 40)
    wm = _wm(acct)
    assert (wm.verified_seq, wm.verified_by, wm.replay_head_seq) == (40, "REPLAY_DONE", 40)
    marks = acct.conn.execute("SELECT trusted_origin, broker_session_gen FROM replay_done_marks").fetchall()
    assert marks == [(1, "1:sess-1")]
    assert acct.conn.execute("SELECT COUNT(*) FROM event_inbox").fetchone() == (0,)  # never collides with inbox
    with acct.transaction() as uow:
        dup = streams.apply_replay_done(uow, _replay(acct, cursor_seq=99))
    assert dup.trusted and dup.verified_seq == 40


def _foreign_domain(j: Journal) -> dict[str, object]:
    return {"domain": ExecDomain(j.domain.broker_id, "gw-other", j.domain.exec_identity)}


def _segment_moved(j: Journal) -> dict[str, object]:
    return {"segment": 1}


def _resync_open(j: Journal) -> dict[str, object]:
    with j.transaction() as uow:
        uow.conn.execute(
            "INSERT INTO resync_barriers(broker_id, gateway_id, exec_identity, segment, account_id, reason, next_seq,"
            " state, created_us, updated_us) VALUES (?, ?, ?, 0, ?, 'SERVER_RESYNC', 3, 'SCANNED_1', 1, 1)",
            (*j.domain.as_tuple(), ACC),
        )
    return {}


def _auth_observe_all(j: Journal) -> dict[str, object]:
    return {"auth_observe_all": True}


def _persisted_observe_all(j: Journal) -> dict[str, object]:
    j.conn.execute("UPDATE stream_watermarks SET observe_all = 1")
    return {}


def _start_beyond_verified(j: Journal) -> dict[str, object]:
    return {"start_cursor_seq": 1}


def _account_in_barrier(j: Journal) -> dict[str, object]:
    with j.transaction() as uow:
        barriers.open_barrier(uow, BarrierSpec(ACC, "monitor_freeze", scope_level="SYMBOL", symbol="600000.SH"))
    return {}


@pytest.mark.parametrize(
    ("arrange", "predicate", "escalates"),
    [
        (_foreign_domain, "1:", True),
        (_segment_moved, "2:", True),
        (_resync_open, "2:", False),
        (_auth_observe_all, "3:", True),
        (_persisted_observe_all, "3:", True),
        (_start_beyond_verified, "4:", True),
        (_account_in_barrier, "4:", False),
    ],
)
def test_each_trusted_origin_predicate_blocks_advance(
    acct: Journal, arrange: Callable[[Journal], dict[str, object]], predicate: str, escalates: bool
) -> None:
    overrides = arrange(acct)
    with acct.transaction() as uow:
        out = streams.apply_replay_done(uow, _replay(acct, **overrides))
    assert not out.trusted and any(f.startswith(predicate) for f in out.failed_predicates), out.failed_predicates
    wm = _wm(acct)
    assert (wm.verified_seq, wm.verified_by) == (0, "EVENT")
    assert acct.conn.execute("SELECT trusted_origin FROM replay_done_marks").fetchall() == [(0,)]
    holds = [
        b for b in barriers.open_barriers(acct.conn, ACC) if b.scope_level == "ACCOUNT" and b.state == "MANUAL_HOLD"
    ]
    if escalates:
        assert holds and out.hold_barrier_id is not None, "an untrusted origin must leave the account in MANUAL_HOLD"
        assert not orders.account_gate(acct.conn, ACC).open
    else:
        assert holds == [] and out.hold_barrier_id is None, "barrier-only failures must not escalate"


def test_untrusted_replay_done_opens_manual_hold_once(acct: Journal) -> None:
    with acct.transaction() as uow:
        first = streams.apply_replay_done(uow, _replay(acct, auth_observe_all=True))
        second = streams.apply_replay_done(uow, _replay(acct, auth_observe_all=True, broker_session_gen="1:sess-2"))
    assert first.hold_barrier_id is not None and second.hold_barrier_id is None
    b = barriers.get(acct.conn, first.hold_barrier_id)
    assert b is not None and (b.reason, b.state) == ("reconnect_gap", "MANUAL_HOLD")


def test_replay_done_requires_boot_prefixed_session_gen(acct: Journal) -> None:
    with acct.transaction() as uow, pytest.raises(ValueError, match="boot_seq"):
        streams.apply_replay_done(uow, _replay(acct, broker_session_gen="9:sess"))


# ----------------------------------------------------------------------------- 5-check VERIFIED barrier

LIVE = LiveView("1:sess", "conn-1", "READY", gate_state_ver=4)


def _view_checked(j: Journal, reason: str = "external_diff") -> int:
    with j.transaction() as uow:
        bid = barriers.open_barrier(uow, BarrierSpec(ACC, reason))
        ver = 1
        for state in ("SCANNED_1", "SCANNED_STABLE", "VIEW_CHECKED"):
            ver = barriers.advance(uow, bid, ver, state)
    return bid


def _verify(j: Journal, bid: int, baseline: barriers.ScanBaseline, live: LiveView = LIVE) -> barriers.VerifyOutcome:
    with j.transaction() as uow:
        return barriers.verify(uow, VerifyRequest(bid, 4, baseline, live, evidence_covered_seq=25))


def test_verify_passes_all_five_checks_and_lifts_watermark(acct: Journal) -> None:
    with acct.transaction() as uow:
        streams.record_fact(uow, _fact(1))
    bid = _view_checked(acct)
    baseline = barriers.capture_baseline(acct.conn, bid, LIVE)
    out = _verify(acct, bid, baseline)
    assert out == barriers.VerifyOutcome(True, (), 5, 25)
    wm = _wm(acct)
    assert (wm.verified_seq, wm.verified_by) == (25, "BARRIER_VERIFIED")
    assert orders.account_gate(acct.conn, ACC).open


def _new_inbox(j: Journal, kit) -> LiveView:
    with j.transaction() as uow:
        streams.record_fact(uow, _fact(9))
    return LIVE


def _pending_input(j: Journal, kit) -> LiveView:
    return LiveView("1:sess", "conn-1", "READY", 4, actor_pending_inputs=1)


def _session_changed(j: Journal, kit) -> LiveView:
    return LiveView("1:sess-2", "conn-1", "READY", 4)


def _conn_changed(j: Journal, kit) -> LiveView:
    return LiveView("1:sess", "conn-2", "READY", 4)


def _not_ready(j: Journal, kit) -> LiveView:
    return LiveView("1:sess", "conn-1", "RECONCILING", 4)


def _gate_ver_changed(j: Journal, kit) -> LiveView:
    return LiveView("1:sess", "conn-1", "READY", 5)


def _dispatching(j: Journal, kit) -> LiveView:
    kit.order(j, state="DISPATCHING")
    return LIVE


def _pending_cancel(j: Journal, kit) -> LiveView:
    sl = kit.order(j, state="PREPARED")
    with j.transaction() as uow:
        orders.abort_before_send(uow, sl.local_order_id)
        uow.conn.execute(
            "INSERT INTO outbound_cancels(local_order_id, broker_id, gateway_id, exec_identity, account_id, cancel_key,"
            " attempt_no, priority_tier, state, created_us, updated_us)"
            " VALUES (?, ?, ?, ?, ?, 'c:x', 1, 1, 'SENT', 1, 1)",
            (sl.local_order_id, *j.domain.as_tuple(), ACC),
        )
    return LIVE


def _new_anomaly(j: Journal, kit) -> LiveView:
    j.conn.execute(
        "INSERT INTO external_anomaly_audit(account_id, trading_day, kind, detail_json, detected_us)"
        " VALUES (?, 'd', 'POS_DIFF', '{}', 1)",
        (ACC,),
    )
    return LIVE


def _pending_freeze(j: Journal, kit) -> LiveView:
    return LiveView("1:sess", "conn-1", "READY", 4, pending_freeze_requests=1)


@pytest.mark.parametrize(
    ("change", "check"),
    [
        (_new_inbox, "1:"),
        (_pending_input, "1:"),
        (_session_changed, "2:"),
        (_conn_changed, "2:"),
        (_not_ready, "3:"),
        (_gate_ver_changed, "3:"),
        (_dispatching, "4:"),
        (_pending_cancel, "4:"),
        (_new_anomaly, "5:"),
        (_pending_freeze, "5:"),
    ],
)
def test_any_recheck_failure_sends_barrier_back_to_rescan(acct: Journal, kit, change, check) -> None:
    bid = _view_checked(acct)
    baseline = barriers.capture_baseline(acct.conn, bid, LIVE)
    live = change(acct, kit)
    out = _verify(acct, bid, baseline, live)
    assert not out.verified and [f for f in out.failures if f.startswith(check)], out.failures
    b = barriers.get(acct.conn, bid)
    assert b is not None and (b.state, b.state_ver) == ("OPEN", 5)
    assert _wm(acct).verified_by == "EVENT"
    assert not orders.account_gate(acct.conn, ACC).open


def test_verify_guards_state_and_version(acct: Journal) -> None:
    bid = _view_checked(acct)
    baseline = barriers.capture_baseline(acct.conn, bid, LIVE)
    with acct.transaction() as uow, pytest.raises(StaleVersionError):
        barriers.verify(uow, VerifyRequest(bid, 3, baseline, LIVE, 0))
    with acct.transaction() as uow:
        hold = barriers.open_barrier(uow, BarrierSpec(ACC, "manual", "MANUAL_HOLD"))
    with acct.transaction() as uow, pytest.raises(InvalidTransitionError):
        barriers.verify(uow, VerifyRequest(hold, 1, barriers.capture_baseline(uow.conn, hold, LIVE), LIVE, 0))
    with acct.transaction() as uow, pytest.raises(InvalidTransitionError):
        barriers.advance(uow, hold, 1, "OPEN")


# ----------------------------------------------------------------------------- manual closure


def _evidence(baseline_id: str, p_e: int) -> ManualEvidence:
    return ManualEvidence(
        baseline_id, t_e=100, p_e=p_e, evidence_sha256="e" * 64, evidence_ref="file.json", operator="op"
    )


def test_barrier_close_fixes_baseline_watermark(acct: Journal) -> None:
    with acct.transaction() as uow:
        streams.record_fact(uow, _fact(1))
        bid = barriers.open_barrier(uow, BarrierSpec(ACC, "unknown_order", "MANUAL_HOLD"))
    baseline = barriers.capture_baseline(acct.conn, bid, LIVE)
    with acct.transaction() as uow:
        out = barriers.barrier_close(uow, ManualCloseRequest(bid, 1, baseline, LIVE, _evidence("mb-1", 50)))
    assert out.verified and out.covered_seq == 50
    wm = _wm(acct)
    assert (wm.verified_seq, wm.verified_by) == (50, "BASELINE")
    row = acct.conn.execute("SELECT covered_seq, scope_level FROM manual_baselines WHERE baseline_id = 'mb-1'")
    assert row.fetchone() == (50, "ACCOUNT")
    b = barriers.get(acct.conn, bid)
    assert b is not None and (b.state, b.baseline_id) == ("VERIFIED", "mb-1")


def test_unfreeze_symbol_never_moves_account_watermark(acct: Journal) -> None:
    with acct.transaction() as uow:
        streams.record_fact(uow, _fact(1))
        bid = barriers.open_barrier(uow, BarrierSpec(ACC, "manual", "MANUAL_HOLD", "SYMBOL", "600000.SH"))
    assert orders.account_gate(acct.conn, ACC).frozen_symbols == ("600000.SH",)
    baseline = barriers.capture_baseline(acct.conn, bid, LIVE)
    with acct.transaction() as uow:
        wrong = ManualCloseRequest(bid, 1, baseline, LIVE, _evidence("mb-x", 5))
        with pytest.raises(Exception, match="SYMBOL-scoped"):
            barriers.barrier_close(uow, wrong)
        out = barriers.unfreeze(uow, ManualCloseRequest(bid, 1, baseline, LIVE, _evidence("mb-2", 999)))
    assert out.verified and out.covered_seq is None
    wm = _wm(acct)
    assert (wm.verified_seq, wm.verified_by) == (1, "EVENT")
    assert acct.conn.execute("SELECT covered_seq FROM manual_baselines").fetchall() == [(None,)]
    assert orders.account_gate(acct.conn, ACC).frozen_symbols == ()


def test_manual_close_also_runs_five_checks(acct: Journal) -> None:
    with acct.transaction() as uow:
        bid = barriers.open_barrier(uow, BarrierSpec(ACC, "manual", "MANUAL_HOLD"))
    baseline = barriers.capture_baseline(acct.conn, bid, LIVE)
    with acct.transaction() as uow:
        out = barriers.barrier_close(
            uow, ManualCloseRequest(bid, 1, baseline, LiveView("x", "conn-1", "READY", 4), _evidence("mb-3", 1))
        )
    assert not out.verified and out.failures[0].startswith("2:")
    assert acct.conn.execute("SELECT COUNT(*) FROM manual_baselines").fetchone() == (0,)


@pytest.mark.parametrize(("seq_store", "expect"), [(None, "OPEN"), (5, "MANUAL_HOLD"), (1, None), (0, None)])
def test_reconcile_cursor_against_verified_seq(acct: Journal, seq_store: int | None, expect: str | None) -> None:
    with acct.transaction() as uow:
        streams.record_fact(uow, _fact(1))
    with acct.transaction() as uow:
        bid = streams.reconcile_cursor(uow, ACC, seq_store)
    if expect is None:
        assert bid is None
    else:
        assert bid is not None
        b = barriers.get(acct.conn, bid)
        assert b is not None and (b.reason, b.state) == ("startup", expect)


# ----------------------------------------------------------------------------- resync segments / automatic barriers


def _trusted_to(j: Journal, cursor: int) -> None:
    with j.transaction() as uow:
        assert streams.apply_replay_done(uow, _replay(j, cursor_seq=cursor, broker_session_gen="1:warm")).trusted


def _rows(j: Journal) -> list[tuple[object, ...]]:
    return j.conn.execute(
        "SELECT segment, epoch, verified_seq, resync_next_seq FROM stream_watermarks ORDER BY segment"
    ).fetchall()


@pytest.mark.parametrize(("epoch", "provable"), [("ep-2", True), ("ep-2", False), (None, True)])
def test_resync_to_new_or_unproved_epoch_starts_fresh_segment_row(
    acct: Journal, epoch: str | None, provable: bool
) -> None:
    _trusted_to(acct, 500)
    with acct.transaction() as uow:
        bid = streams.on_resync(uow, streams.ResyncSpec(ACC, "SERVER_RESYNC", 7, epoch, provable))
    assert _rows(acct) == [(0, "ep-1", 500, None), (1, epoch, 0, 7)]  # old segment row untouched
    with acct.transaction() as uow:
        hold = streams.reconcile_cursor(uow, ACC, 200)
    b = barriers.get(acct.conn, hold) if hold is not None else None
    assert b is not None and b.state == "MANUAL_HOLD"
    with acct.transaction() as uow:
        out = streams.apply_replay_done(
            uow, _replay(acct, segment=1, start_cursor_seq=200, cursor_seq=250, epoch=epoch)
        )
    assert not out.trusted and out.verified_seq == 0
    baseline = barriers.capture_baseline(acct.conn, bid, LIVE)
    state_ver = barriers.get(acct.conn, bid).state_ver  # type: ignore[union-attr]
    with acct.transaction() as uow:
        closed = barriers.barrier_close(uow, ManualCloseRequest(bid, state_ver, baseline, LIVE, _evidence("mb-9", 5)))
    assert closed.verified and closed.covered_seq == 5
    assert _rows(acct)[0] == (0, "ep-1", 500, None)


def test_resync_within_same_proved_epoch_carries_verified_seq(acct: Journal) -> None:
    with acct.transaction() as uow:
        uow.conn.execute("UPDATE stream_watermarks SET epoch = 'ep-1'")
    _trusted_to(acct, 500)
    with acct.transaction() as uow:
        streams.on_resync(uow, streams.ResyncSpec(ACC, "SERVER_RESYNC", 501, "ep-1", True))
    assert _rows(acct) == [(0, "ep-1", 500, None), (1, "ep-1", 500, 501)]
    assert _wm(acct).segment == 1


def _open_then_verify(j: Journal, bid: int) -> None:
    with j.transaction() as uow:
        ver = barriers.get(uow.conn, bid).state_ver  # type: ignore[union-attr]
        for state in ("SCANNED_1", "SCANNED_STABLE", "VIEW_CHECKED"):
            ver = barriers.advance(uow, bid, ver, state)
    baseline = barriers.capture_baseline(j.conn, bid, LIVE)
    with j.transaction() as uow:
        assert barriers.verify(uow, VerifyRequest(bid, ver, baseline, LIVE, evidence_covered_seq=30)).verified


def test_lost_cursor_startup_barrier_closes_automatically_after_replay(acct: Journal) -> None:
    with acct.transaction() as uow:
        bid = streams.reconcile_cursor(uow, ACC, None)
    assert bid is not None
    with acct.transaction() as uow:
        out = streams.apply_replay_done(uow, _replay(acct))
    assert not out.trusted and out.hold_barrier_id is None
    _open_then_verify(acct, bid)
    gate = orders.account_gate(acct.conn, ACC)
    assert gate.open, gate.reasons


def test_provable_resync_barrier_closes_automatically_after_replay(acct: Journal) -> None:
    with acct.transaction() as uow:
        bid = streams.on_resync(uow, streams.ResyncSpec(ACC, "SERVER_RESYNC", 1, "ep-1", True))
    with acct.transaction() as uow:
        out = streams.apply_replay_done(uow, _replay(acct, segment=1))
    assert not out.trusted and out.hold_barrier_id is None
    _open_then_verify(acct, bid)
    gate = orders.account_gate(acct.conn, ACC)
    assert gate.open, gate.reasons
