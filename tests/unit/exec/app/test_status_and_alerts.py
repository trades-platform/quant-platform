"""exec.status.json single-queue atomic writer and the bounded alert / dead-man heartbeat dispatcher."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from qp_exec.app import AlertConfig, AlertDispatcher, ExecStatus, Health, StatusFileWriter, read_status
from qp_exec.app import status as status_mod


def test_status_writer_publishes_monotonic_versions_atomically(tmp_path: Path) -> None:
    path = tmp_path / "run" / "exec.status.json"
    ticks = iter(range(100, 10_000))
    w = StatusFileWriter(path, ExecStatus("sim", "g1", 42, None), clock=lambda: next(ticks))
    try:
        vers = [w.publish(lifecycle_state="STARTING")]
        vers.append(w.publish(db_id="d" * 32, boot_seq=3, lifecycle_state="RUNNING"))
        vers.append(w.publish(ctl_addr="127.0.0.1:5000"))
        assert vers == [1, 2, 3] and w.flush()
        got = read_status(path)
        assert got is not None
        assert (got.status_ver, got.lifecycle_state, got.boot_seq, got.ctl_addr) == (3, "RUNNING", 3, "127.0.0.1:5000")
        assert w.written_ver == 3 and not list(path.parent.glob(".*.tmp"))
    finally:
        w.close()
    path.write_text("{broken", encoding="utf-8")
    assert read_status(path) is None


def test_status_replace_retries_while_a_reader_holds_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "exec.status.json"
    real_replace, calls = status_mod.os.replace, []

    def busy_twice(src: str, dst: str) -> None:
        calls.append(src)
        if len(calls) <= 2:
            raise PermissionError(32, "being used by another process")  # Windows sharing violation
        real_replace(src, dst)

    monkeypatch.setattr(status_mod.os, "replace", busy_twice)
    status_mod.write_atomic(path, ExecStatus("sim", "g1", 42, None, ctl_addr="127.0.0.1:5000"), retry_s=0)
    got = read_status(path)
    assert len(calls) == 3 and got is not None and got.ctl_addr == "127.0.0.1:5000"

    def always_busy(src: str, dst: str) -> None:
        calls.append(src)
        raise PermissionError(32, "being used by another process")

    calls.clear()
    monkeypatch.setattr(status_mod.os, "replace", always_busy)
    with pytest.raises(PermissionError):
        status_mod.write_atomic(path, ExecStatus("sim", "g1", 42, None), replace_attempts=3, retry_s=0)
    assert len(calls) == 3


class _Transport:
    def __init__(self, fail: bool = False) -> None:
        self.bodies: list[dict[str, object]] = []
        self.fail = fail

    def __call__(self, url: str, body: bytes, timeout_s: float) -> None:
        if self.fail:
            raise OSError("down")
        self.bodies.append(json.loads(body))


def test_full_alert_queue_drops_lowest_severity_first() -> None:
    cfg = AlertConfig(webhook_url="http://127.0.0.1:9/h", queue_max=2)
    d = AlertDispatcher(cfg, clock=lambda: 1, health=lambda: Health(True), source="t", transport=_Transport())
    assert d.alert("INFO", "a", "info-1") and d.alert("WARN", "b", "warn-1")
    assert d.alert("CRITICAL", "c", "crit-1")
    assert not d.alert("INFO", "d", "info-2")
    assert d.queue_depth == 2 and d.stats.dropped == 2
    disabled = AlertDispatcher(AlertConfig(), clock=lambda: 1, health=lambda: Health(True), source="t")
    assert not disabled.alert("CRITICAL", "x", "no webhook configured")


def test_heartbeat_reports_degraded_health_and_counts_failures() -> None:
    health = {"v": Health(True)}
    tr = _Transport()
    cfg = AlertConfig(heartbeat_url="https://hb.example/ping")
    d = AlertDispatcher(cfg, clock=lambda: 7, health=lambda: health["v"], source="qp-exec", transport=tr)
    assert d.heartbeat_now()
    health["v"] = Health(False, "event loop stalled")
    assert d.heartbeat_now()
    assert [(b["status"], b.get("reason")) for b in tr.bodies] == [("OK", None), ("DEGRADED", "event loop stalled")]
    assert d.stats.degraded_reason == "event loop stalled"
    tr.fail = True
    assert not d.heartbeat_now() and d.stats.failed == 1


def test_alert_urls_must_be_http() -> None:
    with pytest.raises(ValueError, match="http"):
        AlertDispatcher(
            AlertConfig(webhook_url="file:///etc/passwd"), clock=lambda: 1, health=lambda: Health(True), source="t"
        )


def test_alert_thread_delivers_queued_alerts_then_stops() -> None:
    tr = _Transport()
    d = AlertDispatcher(
        AlertConfig(webhook_url="http://127.0.0.1:9/h"),
        clock=lambda: 5,
        health=lambda: Health(True),
        source="t",
        transport=tr,
    )
    d.start()
    d.alert("CRITICAL", "unknown_order", "a1 frozen", account_id="a1")
    d.stop()
    assert [(b["kind"], b["account_id"]) for b in tr.bodies] == [("unknown_order", "a1")] and d.stats.sent == 1
