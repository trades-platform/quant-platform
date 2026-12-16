"""Unit tests for BoundedAlertWorker, redaction, UNKNOWN escalation, and DeadManWatchdog (doc/05 §3.2)."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

from qp_contracts.enums import FreezeReason
from qp_contracts.model.ctl_views import Evidence, FreezeAck, FreezeScope
from qp_monitor import (
    ActorHealthSample,
    AlertConfig,
    AlertEvent,
    AlertSeverity,
    BoundedAlertWorker,
    DeadManWatchdog,
    LoopHealthSample,
    ReconHealthSample,
    UnknownEscalationTracker,
    WatchdogConfig,
    redact_payload,
)


class FakeClock:
    def __init__(self, t: int = 100_000_000) -> None:
        self.t = t

    def now_us(self) -> int:
        return self.t


class FreezeSpy:
    def __init__(self) -> None:
        self.calls: list[tuple[FreezeScope, FreezeReason, Evidence]] = []

    async def freeze(self, scope: FreezeScope, reason: FreezeReason, evidence: Evidence) -> FreezeAck:
        self.calls.append((scope, reason, evidence))
        n = len(self.calls)
        return FreezeAck(barrier_id=n, barrier_state_ver=1, audit_id=n)


def test_bounded_alert_worker_drops_lowest_severity_on_full_and_isolates_errors() -> None:
    gate = threading.Event()
    delivered: list[tuple[str, dict[str, Any]]] = []
    fail_once = {"flag": True}

    def fake_post(url: str, payload: dict[str, Any], timeout_s: float) -> None:
        gate.wait(timeout=2.0)
        if fail_once["flag"]:
            fail_once["flag"] = False
            raise OSError("simulated webhook timeout")
        delivered.append((url, payload))

    worker = BoundedAlertWorker(
        AlertConfig(webhook_url="https://hooks.example.invalid/alert", max_queue_size=2),
        http_post=fake_post,
    )
    assert worker.emit(AlertEvent(AlertSeverity.P3, "INFO_1", "i1", "s1", 1)) is True
    assert worker.emit(AlertEvent(AlertSeverity.P3, "INFO_2", "i2", "s2", 2)) is True
    assert worker.emit(AlertEvent(AlertSeverity.P0, "CRIT", "crit", "freeze", 3)) is True
    assert worker.dropped_counts[AlertSeverity.P3] == 1
    assert worker.emit(AlertEvent(AlertSeverity.P0, "CRIT_2", "crit2", "freeze2", 4)) is True
    assert worker.dropped_counts[AlertSeverity.P3] == 2
    assert worker.emit(AlertEvent(AlertSeverity.P2, "WARN", "warn", "w", 5)) is False
    assert worker.dropped_counts[AlertSeverity.P2] == 1

    worker.start()
    gate.set()
    assert worker.flush(timeout_s=2.0) is True
    worker.stop()

    assert worker.send_errors == 1
    assert worker.sent_webhooks == 1
    assert len(delivered) == 1 and delivered[0][1]["kind"] == "CRIT_2"
    rv = worker.runtime_alert_view(now_us=10)
    assert rv.obs.state == "OK" and rv.last_webhook_us == 4


def test_alert_redaction_and_unknown_escalation() -> None:
    raw = {
        "api_key": "EXAMPLE_API_KEY",
        "token": "EXAMPLE_TOKEN",
        "nested": {"authorization": "EXAMPLE_AUTH", "note": "acct " + "12345678"},
        "safe": "acc_main",
    }
    expected_mask = "<REDACTED>"
    redacted = redact_payload(raw)
    assert redacted["api_key"] == expected_mask
    assert redacted["token"] == expected_mask
    assert redacted["nested"]["authorization"] == expected_mask
    assert "12345678" not in redacted["nested"]["note"]
    assert redacted["safe"] == "acc_main"

    tracker = UnknownEscalationTracker()
    t0 = 1_000_000
    assert [e.kind for e in tracker.observe("acc_main", "20261216:1:000001", now_us=t0)] == ["UNKNOWN_IMMEDIATE"]
    assert tracker.observe("acc_main", "20261216:1:000001", now_us=t0 + 10_000_000) == []
    assert [e.kind for e in tracker.observe("acc_main", "20261216:1:000001", now_us=t0 + 30_000_000)] == [
        "UNKNOWN_30S"
    ]
    assert [e.kind for e in tracker.observe("acc_main", "20261216:1:000001", now_us=t0 + 60_000_000)] == [
        "UNKNOWN_60S"
    ]
    assert tracker.observe("acc_main", "20261216:1:000001", now_us=t0 + 90_000_000) == []
    tracker.resolve("acc_main", "20261216:1:000001")
    assert [e.kind for e in tracker.observe("acc_main", "20261216:1:000001", now_us=t0 + 100_000_000)] == [
        "UNKNOWN_IMMEDIATE"
    ]


def test_dead_man_watchdog_anti_false_green_and_qpm_inactivity_freeze() -> None:
    clock = FakeClock(200_000_000)
    posted: list[tuple[str, dict[str, Any]]] = []
    worker = BoundedAlertWorker(
        AlertConfig(
            webhook_url="https://hooks.example.invalid/alert",
            heartbeat_url="https://deadman.example.invalid/ping",
        ),
        http_post=lambda url, payload, _t: posted.append((url, payload)),
    )
    worker.start()

    state: dict[str, Any] = {
        "loop": LoopHealthSample(sampled_us=199_000_000, lag_ms=20),
        "actors": (
            ActorHealthSample(account_id="acc_a", mailbox_depth=0, last_progress_us=199_000_000),
            ActorHealthSample(account_id="acc_b", mailbox_depth=1, last_progress_us=195_000_000),
        ),
        "recon": ReconHealthSample(
            session_live=True, observe_all=True, last_verify_us=190_000_000, open_anomalies=0, last_error=None
        ),
    }
    ctrl = FreezeSpy()
    wd = DeadManWatchdog(
        config=WatchdogConfig(accounts=("acc_a", "acc_b")),
        clock=clock,
        loop_sample_fn=lambda: state["loop"],
        actors_sample_fn=lambda: state["actors"],
        recon_sample_fn=lambda: state["recon"],
        control=ctrl,
        alert_worker=worker,
    )

    async def scenario() -> None:
        d1 = await wd.tick()
        assert d1.healthy is True and d1.heartbeat_sent is True and not ctrl.calls

        state["loop"] = LoopHealthSample(sampled_us=100_000_000, lag_ms=5000)
        d2 = await wd.tick()
        assert d2.healthy is False and d2.heartbeat_sent is False and d2.qpm_inactive is False
        assert "loop_heartbeat_stale" in d2.reasons and "loop_lag_exceeded" in d2.reasons
        assert not ctrl.calls

        state["loop"] = LoopHealthSample(sampled_us=199_000_000, lag_ms=10)
        state["actors"] = (
            ActorHealthSample(account_id="acc_a", mailbox_depth=5, last_progress_us=100_000_000),
            ActorHealthSample(account_id="acc_b", mailbox_depth=0, last_progress_us=199_000_000),
        )
        d3 = await wd.tick()
        assert d3.healthy is False and d3.heartbeat_sent is False and "actor_stalled:acc_a" in d3.reasons
        assert not ctrl.calls

        state["actors"] = (
            ActorHealthSample(account_id="acc_a", mailbox_depth=0, last_progress_us=199_000_000),
            ActorHealthSample(account_id="acc_b", mailbox_depth=0, last_progress_us=199_000_000),
        )
        state["recon"] = ReconHealthSample(
            session_live=False, observe_all=True, last_verify_us=100_000_000, open_anomalies=0, last_error="lost"
        )
        d4 = await wd.tick()
        assert d4.healthy is False and d4.heartbeat_sent is False and d4.qpm_inactive is True
        assert d4.frozen_accounts == ("acc_a", "acc_b")
        assert len(ctrl.calls) == 2
        assert all(reason is FreezeReason.WATCHDOG for _, reason, _ in ctrl.calls)

        d5 = await wd.tick()
        assert d5.frozen_accounts == () and len(ctrl.calls) == 2

        state["recon"] = ReconHealthSample(
            session_live=True, observe_all=True, last_verify_us=199_000_000, open_anomalies=0, last_error=None
        )
        d6 = await wd.tick()
        assert d6.healthy is True and d6.heartbeat_sent is True

    try:
        asyncio.run(scenario())
        assert worker.flush(timeout_s=2.0) is True
    finally:
        worker.stop()

    heartbeats = [p for url, p in posted if "deadman" in url]
    webhooks = [p for url, p in posted if "hooks" in url]
    assert len(heartbeats) == 2 and all(h["state"] == "OK" for h in heartbeats)
    assert len(webhooks) == 4 and any(w["kind"] == "QPM_INACTIVE" for w in webhooks)
