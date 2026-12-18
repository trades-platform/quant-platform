"""`qp admin` scope rules and `qp up` / `qp down` peer semantics (never kill qp-exec, never delete exec.db.lock)."""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from pathlib import Path
from typing import Any

import pytest

from qp_cli import exitcodes
from qp_cli.commands import up as up_cmd
from qp_cli.commands.admin import AdminUsageError, build_request, check_barrier_target, load_evidence
from qp_cli.commands.up import ensure_web, request_exec_start, run_down, stop_web, web_argv, web_running
from qp_cli.config import PlatformConfig, load_config
from qp_cli.main import build_parser
from qp_cli.procs import is_alive, process_create_us, wait_gone
from qp_cli.runstate import ExecStatusFile, LaunchRecord, classify_exec, write_json_atomic
from qp_contracts.model.ctl_views import BarrierRowView, BarriersView
from qp_web.main import build_parser as build_web_parser
from qp_web.meta import Expected
from qp_web.runtime import WebConfig


def _ns(**kw: Any) -> argparse.Namespace:
    return argparse.Namespace(**kw)


@pytest.fixture
def evidence(tmp_path: Path) -> Path:
    p = tmp_path / "terminal export.csv"
    p.write_text("symbol,qty\n600519.SH,0\n", encoding="utf-8")
    return p


def _barrier_args(cmd: str, evidence: Path, **kw: Any) -> argparse.Namespace:
    base = {"admin_cmd": cmd, "account": "a1", "barrier_id": 3, "barrier_ver": 2, "evidence": evidence,
            "captured_us": 5, "reason": "verified at terminal"}
    return _ns(**{**base, **kw})


def test_barrier_close_is_account_only_and_unfreeze_symbol_only(evidence: Path) -> None:
    bc = build_request(_barrier_args("barrier-close", evidence))
    assert (bc.action, bc.scope_key) == ("barrier_close", "ACCOUNT:a1")
    uf = build_request(_barrier_args("unfreeze", evidence, symbol="600519.SH"))
    assert (uf.action, uf.scope_key) == ("unfreeze", "SYMBOL:a1:600519.SH")
    with pytest.raises(AdminUsageError, match="ACCOUNT-scope only"):
        build_request(_barrier_args("barrier-close", evidence, symbol="600519.SH"))
    with pytest.raises(AdminUsageError, match="SYMBOL-scope only"):
        build_request(_barrier_args("unfreeze", evidence, symbol=None))
    ev = bc.params.evidence  # type: ignore[attr-defined]
    assert (ev.media_type, ev.captured_us, ev.source_ref) == ("application/json", 5, "terminal_export.csv")
    assert json.loads(ev.content)["rows"] == [["symbol", "qty"], ["600519.SH", "0"]]


def _view(level: str, account: str = "a1", symbol: str | None = None) -> BarriersView:
    row = BarrierRowView(barrier_id=3, account_id=account, scope_level=level, symbol=symbol, reason="x",  # type: ignore[arg-type]
                         state="MANUAL_HOLD", state_ver=2, created_us=1, updated_us=1)
    return BarriersView(barriers=(row,), watermarks=(), replay_marks=())


def test_barrier_target_must_match_level_account_and_symbol(evidence: Path) -> None:
    bc = build_request(_barrier_args("barrier-close", evidence))
    uf = build_request(_barrier_args("unfreeze", evidence, symbol="600519.SH"))
    check_barrier_target(_view("ACCOUNT"), bc)
    check_barrier_target(_view("SYMBOL", symbol="600519.SH"), uf)
    for view, req, msg in (
        (_view("SYMBOL", symbol="600519.SH"), bc, "ACCOUNT only"),
        (_view("ACCOUNT"), uf, "SYMBOL only"),
        (_view("ACCOUNT", account="a2"), bc, "belongs to account a2"),
        (_view("SYMBOL", symbol="000001.SZ"), uf, "is for 000001.SZ"),
        (BarriersView(barriers=(), watermarks=(), replay_marks=()), bc, "not found"),
    ):
        with pytest.raises(AdminUsageError, match=msg):
            check_barrier_target(view, req)


def test_pause_freeze_scopes_and_evidence_types(tmp_path: Path) -> None:
    p = build_request(_ns(admin_cmd="pause", scope="BOOK", target="s1:main", cancel_open=True, reason="r"))
    assert p.scope_key == "BOOK:s1:main" and p.params.cancel_open  # type: ignore[attr-defined]
    with pytest.raises(AdminUsageError):
        build_request(_ns(admin_cmd="pause", scope="GLOBAL", target="x", cancel_open=False, reason="r"))
    args = _ns(admin_cmd="freeze", account="a1", symbol="600519.SH", freeze_reason="OPERATOR", evidence=None)
    f = build_request(args)
    assert f.scope_key == "SYMBOL:a1:600519.SH"
    bad = tmp_path / "ev.txt"
    bad.write_text("x")
    with pytest.raises(AdminUsageError, match="csv or .json"):
        load_evidence(bad)


def _status(cfg_path: Path, **fields: Any) -> Path:
    cfg = load_config(cfg_path)
    base = {"env": "sim", "execution_group": "g1", "pid": None, "proc_create_us": None, "lifecycle_state": "RUNNING",
            "db_id": None, "boot_seq": 1, "ctl_addr": None, "status_ver": 3, "sampled_us": 1}
    write_json_atomic(cfg.status_path, {**base, **fields})
    return cfg.status_path


def _lock(cfg_path: Path) -> Path:
    cfg = load_config(cfg_path)
    cfg.exec.db.parent.mkdir(parents=True, exist_ok=True)
    lock = cfg.exec.db.with_name(cfg.exec.db.name + ".lock")
    lock.write_text("")
    return lock


def test_up_does_not_launch_when_exec_alive_or_attempt_in_flight(tmp_path: Path, write_sim_config: Any) -> None:
    cfg_path = write_sim_config(tmp_path)
    cfg = load_config(cfg_path)
    lock = _lock(cfg_path)
    marker = tmp_path / "spawned"
    argv = [sys.executable, "-c", f"open({str(marker)!r}, 'w')"]
    _status(cfg_path, pid=os.getpid(), proc_create_us=process_create_us(os.getpid()), ctl_addr="127.0.0.1:1")
    assert request_exec_start(cfg, wait_s=0, argv=argv) == exitcodes.OK
    cfg.status_path.unlink()
    me = os.getpid()
    LaunchRecord(cfg.run_dir / "launch.json").append(
        {"launch_key": "lk-1", "result": "SPAWNED", "pid": me, "proc_create_us": process_create_us(me)}
    )
    assert request_exec_start(cfg, wait_s=0, argv=argv) == exitcodes.OK
    assert not marker.exists() and lock.exists()
    assert [a["launch_key"] for a in LaunchRecord(cfg.run_dir / "launch.json").load()] == ["lk-1"]


def test_up_records_launch_attempt_and_reports_lock_refusal(tmp_path: Path, write_sim_config: Any) -> None:
    cfg = load_config(write_sim_config(tmp_path))
    lock = _lock(cfg.path)
    argv = [sys.executable, "-c", f"import sys; sys.exit({exitcodes.LOCK_HELD})"]
    assert request_exec_start(cfg, wait_s=10, argv=argv) == exitcodes.FAILED
    latest = LaunchRecord(cfg.run_dir / "launch.json").latest()
    assert latest is not None and latest["result"] == "EXITED" and latest["exit_code"] == exitcodes.LOCK_HELD
    assert latest["by"] == "qp-cli" and latest["launch_key"].startswith("lk-") and lock.exists()


def test_down_never_kills_unreachable_exec(tmp_path: Path, write_sim_config: Any) -> None:
    cfg = load_config(write_sim_config(tmp_path))
    lock = _lock(cfg.path)
    args = _ns(web=False, web_only=False, wait=0.0, reason="r")
    _status(cfg.path, pid=2**22 + 4321, proc_create_us=1, lifecycle_state="STOPPED_CLEAN")
    assert run_down(cfg, args) == exitcodes.OK
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]
    me = os.getpid()
    _status(cfg.path, pid=me, proc_create_us=process_create_us(me), ctl_addr=f"127.0.0.1:{dead_port}")
    assert run_down(cfg, args) == exitcodes.UNREACHABLE
    assert is_alive(me, process_create_us(me)) and lock.exists()


def test_classify_exec_offline_semantics(tmp_path: Path) -> None:
    def st(**kw: Any) -> ExecStatusFile:
        base = {"env": "sim", "execution_group": "g", "db_id": None, "boot_seq": 7, "pid": 2**22 + 99,
                "proc_create_us": 1, "ctl_addr": None, "lifecycle_state": "RUNNING", "status_ver": 1, "sampled_us": 0}
        return ExecStatusFile(**{**base, **kw})

    me = os.getpid()
    assert classify_exec(None, ctl_ok=True) == "LIVE"
    assert classify_exec(None, ctl_ok=False) == "NEVER_STARTED"
    assert classify_exec(st(pid=me, proc_create_us=process_create_us(me)), ctl_ok=False) == "UNREACHABLE"
    assert classify_exec(st(lifecycle_state="STOPPED_CLEAN"), ctl_ok=False) == "STOPPED_CLEAN"
    assert classify_exec(st(), ctl_ok=False) == "NOT_RUNNING"
    assert classify_exec(st(pid=me, proc_create_us=1), ctl_ok=False) == "NOT_RUNNING"


def test_web_only_starts_once_and_down_web_stops_it(tmp_path: Path, write_sim_config: Any) -> None:
    cfg_path = write_sim_config(tmp_path)
    text = cfg_path.read_text().replace('argv = ["/nonexistent/qp-web"]', "argv = " + json.dumps(
        [sys.executable, "-c", "import time; time.sleep(60)"]))
    cfg_path.write_text(text)
    cfg = load_config(cfg_path)
    assert ensure_web(cfg, required=True) == exitcodes.OK
    rec = web_running(cfg)
    expected_tail = ["--port", "8780", "--env", "sim", "--execution-group", "g1", "--qp-home", str(cfg.home)]
    assert rec is not None and rec["argv"][-8:] == expected_tail
    assert ensure_web(cfg, required=True) == exitcodes.OK
    assert web_running(cfg)["pid"] == rec["pid"]  # type: ignore[index]
    assert stop_web(cfg)
    assert wait_gone(rec["pid"], rec["proc_create_us"], timeout_s=30)
    if sys.platform != "win32":
        os.waitpid(rec["pid"], 0)  # reap the zombie of our own (detached) child; Windows has no zombies
    assert web_running(cfg) is None


def test_down_web_only_stops_web_and_never_asks_exec_to_shut_down(
    tmp_path: Path, write_sim_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = write_sim_config(tmp_path)
    script = json.dumps([sys.executable, "-c", "import time; time.sleep(60)"])
    cfg_path.write_text(cfg_path.read_text().replace('argv = ["/nonexistent/qp-web"]', "argv = " + script))
    cfg = load_config(cfg_path)
    assert ensure_web(cfg, required=True) == exitcodes.OK
    rec = web_running(cfg)
    assert rec is not None
    me = os.getpid()
    _status(cfg.path, pid=me, proc_create_us=process_create_us(me), ctl_addr="127.0.0.1:9")  # a live qp-exec

    async def no_shutdown(*_a: Any, **_kw: Any) -> int:
        raise AssertionError("`qp down --web-only` must never ask qp-exec to shut down")

    monkeypatch.setattr(up_cmd, "_shutdown_exec", no_shutdown)
    assert run_down(cfg, _ns(web=False, web_only=True, wait=0.0, reason="r")) == exitcodes.OK
    assert wait_gone(rec["pid"], rec["proc_create_us"], timeout_s=30)
    if sys.platform != "win32":
        os.waitpid(rec["pid"], 0)
    assert web_running(cfg) is None
    assert run_down(cfg, _ns(web=False, web_only=True, wait=0.0, reason="r")) == exitcodes.OK  # already stopped
    with pytest.raises(SystemExit):
        build_parser().parse_args(["down", "--config", str(cfg.path), "--web", "--web-only"])


@pytest.mark.parametrize("web_only", [False, True], ids=["up", "web-only"])
def test_up_launches_web_with_qp_home_so_it_reads_exec_status(
    tmp_path: Path, write_sim_config: Any, monkeypatch: pytest.MonkeyPatch, web_only: bool
) -> None:
    script = [sys.executable, "-c", "import time; time.sleep(60)"]
    cfg_path = write_sim_config(tmp_path / "home")
    cfg_path.write_text(cfg_path.read_text().replace('argv = ["/nonexistent/qp-web"]', "argv = " + json.dumps(script)))
    cfg = load_config(cfg_path)
    exec_starts: list[PlatformConfig] = []

    def fake_exec_start(c: PlatformConfig, *, wait_s: float) -> int:
        exec_starts.append(c)
        return exitcodes.OK

    monkeypatch.setattr(up_cmd, "request_exec_start", fake_exec_start)
    args = argparse.Namespace(no_web=False, web_only=web_only, wait=0.0)
    assert up_cmd.run_up(cfg, args) == exitcodes.OK
    assert len(exec_starts) == (0 if web_only else 1)
    rec = web_running(cfg)
    assert rec is not None
    try:
        assert rec["argv"] == web_argv(cfg)
        parsed = build_web_parser().parse_args(rec["argv"][len(script) :])
        web_cfg = WebConfig(
            port=parsed.port,
            expected=Expected(env=parsed.env, execution_group=parsed.execution_group),
            qp_home=parsed.qp_home,
        )
        assert web_cfg.run_dir == cfg.run_dir
        assert web_cfg.run_dir / "exec.status.json" == cfg.status_path
    finally:
        assert stop_web(cfg)
        assert wait_gone(rec["pid"], rec["proc_create_us"], timeout_s=30)
        if sys.platform != "win32":
            os.waitpid(rec["pid"], 0)


def test_web_argv_appends_absolute_qp_home_after_configured_argv(tmp_path: Path, write_sim_config: Any) -> None:
    cfg = load_config(write_sim_config(tmp_path))
    argv = web_argv(cfg)
    assert argv[:1] == ["/nonexistent/qp-web"]
    assert argv[argv.index("--qp-home") + 1] == str(cfg.home)
    assert Path(argv[argv.index("--qp-home") + 1]).is_absolute()
