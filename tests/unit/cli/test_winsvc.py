"""H2 scaffold `qp_cli.winsvc`: install refusals/arguments, service state machine, preshutdown and qp-exec wiring.

Everything runs on Linux through fakes; the real SCM behaviour is a Windows field check (doc/00 §4.3).
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from qp_cli import exitcodes
from qp_cli.procs import process_create_us
from qp_cli.winsvc import install, main, service
from qp_cli.winsvc.scm import (
    ERROR_CALL_NOT_IMPLEMENTED,
    ERROR_SERVICE_SPECIFIC_ERROR,
    NO_ERROR,
    SERVICE_ACCEPT_PRESHUTDOWN,
    SERVICE_ACCEPT_STOP,
    SERVICE_CONTROL_INTERROGATE,
    SERVICE_CONTROL_PRESHUTDOWN,
    SERVICE_CONTROL_STOP,
    SERVICE_RUNNING,
    SERVICE_START_PENDING,
    SERVICE_STATUS,
    SERVICE_STOP_PENDING,
    SERVICE_STOPPED,
    ServiceInfo,
)

# ---------------------------------------------------------------------- install


class FakeScm:
    def __init__(self, *, existing: ServiceInfo | None = None, fail_config: bool = False) -> None:
        self.existing = existing
        self.fail_config = fail_config
        self.created: list[tuple[str, str, str, str | None]] = []
        self.failure_actions: list[tuple[str, tuple[tuple[int, int], ...]]] = []
        self.preshutdown: list[tuple[str, int]] = []
        self.deleted: list[str] = []

    def query(self, name: str) -> ServiceInfo | None:
        return self.existing

    def create(self, name: str, display_name: str, bin_path: str, account: str | None) -> None:
        self.created.append((name, display_name, bin_path, account))

    def set_failure_actions(self, name: str, actions: tuple[tuple[int, int], ...]) -> None:
        self.failure_actions.append((name, actions))

    def set_preshutdown_timeout(self, name: str, timeout_ms: int) -> None:
        if self.fail_config:
            raise OSError(5, "access denied")
        self.preshutdown.append((name, timeout_ms))

    def delete(self, name: str) -> None:
        self.deleted.append(name)


def _layout(tmp_path: Path, write_sim_config: Any) -> dict[str, Path]:
    config = write_sim_config(tmp_path / "home")
    app = tmp_path / "home" / "app" / "1.0"
    app.mkdir(parents=True)
    (app / "manifest.json").write_text("{}", encoding="utf-8")
    boot = app / "qp_boot.py"
    boot.write_text("", encoding="utf-8")
    base = tmp_path / "python dir" / "python.exe"
    base.parent.mkdir()
    base.write_text("", encoding="utf-8")
    return {"config": config, "app": app, "boot": boot, "base": base}


def _argv(paths: dict[str, Path], *extra: str) -> list[str]:
    return [
        "install",
        "--config",
        str(paths["config"]),
        "--base-python",
        str(paths["base"]),
        "--boot",
        str(paths["boot"]),
        "--app",
        str(paths["app"]),
        *extra,
    ]


def _request(paths: dict[str, Path], **kw: Any) -> install.InstallRequest:
    base: dict[str, Any] = {
        "config": paths["config"],
        "base_python": paths["base"],
        "boot": paths["boot"],
        "app": paths["app"],
        "name": None,
        "account": None,
        "preshutdown_ms": 180_000,
    }
    return install.InstallRequest(**{**base, **kw})


def test_install_arguments_are_refused_before_touching_the_scm(
    tmp_path: Path, write_sim_config: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _layout(tmp_path, write_sim_config)
    ack = "--i-understand-scaffold"
    assert main(_argv(paths), platform="win32") == exitcodes.USAGE
    assert "--i-understand-scaffold" in capsys.readouterr().err
    for ms in ("29999", "600001"):
        assert main(_argv(paths, ack, "--preshutdown-ms", ms), platform="win32") == exitcodes.USAGE
    assert "--preshutdown-ms" in capsys.readouterr().err
    outside = tmp_path / "qp_boot.py"
    outside.write_text("", encoding="utf-8")
    bad: list[dict[str, Path]] = [
        {**paths, "config": Path("qp.toml")},
        {**paths, "boot": outside},
        {**paths, "app": tmp_path / "home"},
        {**paths, "base": tmp_path / "missing.exe"},
    ]
    for case in bad:
        assert main(_argv(case, ack), platform="win32") == exitcodes.USAGE
    assert main([*_argv(paths, ack), "--name", "bad name"], platform="win32") == exitcodes.USAGE


def test_every_command_is_windows_only_once_the_arguments_are_valid(
    tmp_path: Path, write_sim_config: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _layout(tmp_path, write_sim_config)
    for lo_hi in ("30000", "600000"):
        rc = main(_argv(paths, "--i-understand-scaffold", "--preshutdown-ms", lo_hi), platform="linux")
        assert rc == exitcodes.USAGE
    for argv in (["query", "--name", "x"], ["uninstall", "--name", "x"], ["run", "--config", str(paths["config"])]):
        assert main(argv, platform="linux") == exitcodes.USAGE
    assert capsys.readouterr().err.count("Windows-only") == 5
    with pytest.raises(SystemExit) as exc:
        main(["--help"], platform="linux")
    assert exc.value.code == 0


def test_install_creates_one_demand_service_without_failure_actions(
    tmp_path: Path, write_sim_config: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _layout(tmp_path, write_sim_config)
    scm = FakeScm()
    rc = install.run_install(_request(paths, preshutdown_ms=45_000), scm=scm, h1_present=lambda: False)
    assert rc == exitcodes.OK
    ((name, _display, bin_path, account),) = scm.created
    assert name == "qp-exec-g1" and account == "NT SERVICE\\qp-exec-g1"
    assert bin_path == (
        f'"{paths["base"]}" -I -S "{paths["boot"]}" --root "app:{paths["app"]}" '
        f'qp_cli.winsvc run --config "{paths["config"]}"'
    )
    assert scm.failure_actions == [(name, ())] and scm.preshutdown == [(name, 45_000)] and scm.deleted == []
    out = capsys.readouterr()
    doc = json.loads(out.out)
    assert doc["production"] is False and doc["failure_actions"] == [] and doc["start"] == "DEMAND"
    assert "NOT-FOR-PRODUCTION" in out.err


def test_install_refuses_to_coexist_with_h1_a_live_exec_or_an_existing_service(
    tmp_path: Path, write_sim_config: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _layout(tmp_path, write_sim_config)
    scm = FakeScm()
    assert install.run_install(_request(paths), scm=scm, h1_present=lambda: True) == exitcodes.REFUSED
    assert "install-login-item.ps1 -Uninstall" in capsys.readouterr().err

    status = paths["config"].parent / "run" / "exec.status.json"
    status.parent.mkdir(parents=True)
    me = os.getpid()
    status.write_text(json.dumps({"pid": me, "proc_create_us": process_create_us(me), "status_ver": 1}), "utf-8")
    assert install.run_install(_request(paths), scm=scm, h1_present=lambda: False) == exitcodes.REFUSED
    assert "qp down" in capsys.readouterr().err
    status.unlink()

    existing = FakeScm(existing=ServiceInfo("qp-exec-g1", SERVICE_STOPPED, 0, 0, 0))
    assert install.run_install(_request(paths), scm=existing, h1_present=lambda: False) == exitcodes.REFUSED
    assert "never reconfigured" in capsys.readouterr().err
    assert scm.created == [] and existing.created == []


def test_install_removes_the_service_again_when_configuring_it_fails(tmp_path: Path, write_sim_config: Any) -> None:
    paths = _layout(tmp_path, write_sim_config)
    scm = FakeScm(fail_config=True)
    assert install.run_install(_request(paths), scm=scm, h1_present=lambda: False) == exitcodes.FAILED
    assert len(scm.created) == 1 and scm.deleted == ["qp-exec-g1"]


def test_uninstall_only_deletes_a_stopped_service_and_query_is_read_only(capsys: pytest.CaptureFixture[str]) -> None:
    assert install.run_uninstall("qp-exec-g1", scm=FakeScm()) == exitcodes.FAILED
    running = FakeScm(existing=ServiceInfo("qp-exec-g1", SERVICE_RUNNING, 4242, 0, 0))
    assert install.run_uninstall("qp-exec-g1", scm=running) == exitcodes.REFUSED and running.deleted == []
    stopped = FakeScm(existing=ServiceInfo("qp-exec-g1", SERVICE_STOPPED, 0, ERROR_SERVICE_SPECIFIC_ERROR, 72))
    capsys.readouterr()
    assert install.run_query("qp-exec-g1", scm=stopped) == exitcodes.OK
    doc = json.loads(capsys.readouterr().out)
    assert doc == {
        "name": "qp-exec-g1",
        "state": "STOPPED",
        "pid": None,
        "win32_exit_code": ERROR_SERVICE_SPECIFIC_ERROR,
        "service_specific_exit_code": 72,
    }
    assert stopped.deleted == []
    assert install.run_uninstall("qp-exec-g1", scm=stopped) == exitcodes.OK and stopped.deleted == ["qp-exec-g1"]


# ---------------------------------------------------------------------- service state machine


class Recorder:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.statuses: list[tuple[int, int, int, int, int, int]] = []

    def __call__(self, st: SERVICE_STATUS) -> None:
        with self.lock:
            self.statuses.append(
                (
                    st.dwCurrentState,
                    st.dwCheckPoint,
                    st.dwControlsAccepted,
                    st.dwWin32ExitCode,
                    st.dwServiceSpecificExitCode,
                    st.dwWaitHint,
                )
            )

    def states(self) -> list[int]:
        with self.lock:
            return [s[0] for s in self.statuses]

    def last(self) -> tuple[int, int, int, int, int, int]:
        with self.lock:
            return self.statuses[-1]


def _until(cond: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.005)


def _start(runner: service.ServiceRunner) -> tuple[threading.Thread, list[int]]:
    result: list[int] = []
    thread = threading.Thread(target=lambda: result.append(runner.run()), daemon=True)
    thread.start()
    return thread, result


def test_running_is_reported_only_after_qp_exec_started() -> None:
    rec = Recorder()
    may_start, may_exit = threading.Event(), threading.Event()

    def worker(started: Callable[[], None]) -> int:
        may_start.wait(10)
        started()
        may_exit.wait(10)
        return 0

    runner = service.ServiceRunner(set_status=rec, worker=worker, shutdown=lambda: None, pump_s=0.01)
    thread, result = _start(runner)
    _until(lambda: len(rec.statuses) >= 5)
    pending = list(rec.statuses)
    assert {s[0] for s in pending} == {SERVICE_START_PENDING}
    assert [s[1] for s in pending] == sorted({s[1] for s in pending}) and pending[0][1] == 1
    assert all(s[2] == 0 and s[5] == service.START_WAIT_HINT_MS for s in pending)
    may_start.set()
    _until(lambda: SERVICE_RUNNING in rec.states())
    running = next(s for s in rec.statuses if s[0] == SERVICE_RUNNING)
    assert running[2] == SERVICE_ACCEPT_PRESHUTDOWN and not running[2] & SERVICE_ACCEPT_STOP and running[1] == 0
    may_exit.set()
    thread.join(5)
    assert result == [0] and rec.last()[:5] == (SERVICE_STOPPED, 0, 0, NO_ERROR, 0)


@pytest.mark.parametrize("rc", [exitcodes.BOOT_REFUSED, exitcodes.OUTER_JOB, exitcodes.LOCK_HELD])
def test_a_boot_refusal_ends_stopped_with_its_code_and_never_running(rc: int) -> None:
    rec = Recorder()
    runner = service.ServiceRunner(set_status=rec, worker=lambda started: rc, shutdown=lambda: None, pump_s=0.01)
    assert runner.run() == rc
    assert SERVICE_RUNNING not in rec.states()
    assert rec.last()[:5] == (SERVICE_STOPPED, 0, 0, ERROR_SERVICE_SPECIFIC_ERROR, rc)
    runner.handler(SERVICE_CONTROL_PRESHUTDOWN)  # nothing is reported after STOPPED
    assert rec.states()[-1] == SERVICE_STOPPED and rec.states().count(SERVICE_STOPPED) == 1


def test_a_crashing_worker_still_ends_stopped() -> None:
    rec = Recorder()

    def worker(started: Callable[[], None]) -> int:
        raise RuntimeError("boom")

    runner = service.ServiceRunner(set_status=rec, worker=worker, shutdown=lambda: None, pump_s=0.01)
    assert runner.run() == exitcodes.FAILED
    assert rec.last()[:5] == (SERVICE_STOPPED, 0, 0, ERROR_SERVICE_SPECIFIC_ERROR, exitcodes.FAILED)


def test_only_preshutdown_and_interrogate_are_handled() -> None:
    runner = service.ServiceRunner(set_status=Recorder(), worker=lambda s: 0, shutdown=lambda: None)
    assert runner.handler(SERVICE_CONTROL_STOP) == ERROR_CALL_NOT_IMPLEMENTED
    assert runner.handler(SERVICE_CONTROL_INTERROGATE) == NO_ERROR


def test_preshutdown_never_blocks_the_scm_handler_and_shuts_down_exactly_once() -> None:
    rec = Recorder()
    stopped = threading.Event()
    release_write = threading.Event()
    calls: list[str] = []

    def worker(started: Callable[[], None]) -> int:
        started()
        stopped.wait(30)
        return 0

    def slow_shutdown() -> None:
        # Stands in for admin.write_action, which may wait up to 30 s for qp-ctl.
        calls.append(threading.current_thread().name)
        release_write.wait(30)
        stopped.set()

    runner = service.ServiceRunner(
        set_status=rec, worker=worker, shutdown=slow_shutdown, preshutdown_ms=60_000, pump_s=0.01
    )
    thread, result = _start(runner)
    _until(lambda: SERVICE_RUNNING in rec.states())
    t0 = time.perf_counter()
    assert runner.handler(SERVICE_CONTROL_PRESHUTDOWN) == NO_ERROR
    assert time.perf_counter() - t0 < 0.05
    first = rec.statuses[rec.states().index(SERVICE_STOP_PENDING)]
    assert first[2] == 0 and first[5] == 60_000
    assert runner.handler(SERVICE_CONTROL_PRESHUTDOWN) == NO_ERROR  # a repeat changes nothing
    _until(lambda: calls == ["qp-winsvc-shutdown"])
    _until(lambda: rec.states().count(SERVICE_STOP_PENDING) >= 4)
    pending = [s for s in rec.statuses if s[0] == SERVICE_STOP_PENDING]
    assert [s[1] for s in pending] == sorted({s[1] for s in pending})
    assert all(1_000 <= s[5] <= 60_000 for s in pending)
    release_write.set()
    thread.join(5)
    assert result == [0] and calls == ["qp-winsvc-shutdown"] and runner.shutdown_calls == 1
    assert rec.last()[:5] == (SERVICE_STOPPED, 0, 0, NO_ERROR, 0)


def test_a_worker_exiting_on_its_own_never_requests_a_shutdown() -> None:
    rec = Recorder()
    shutdowns: list[int] = []

    def worker(started: Callable[[], None]) -> int:
        started()
        time.sleep(0.05)
        return 0

    runner = service.ServiceRunner(set_status=rec, worker=worker, shutdown=lambda: shutdowns.append(1), pump_s=0.01)
    assert runner.run() == 0
    time.sleep(0.05)
    assert shutdowns == [] and rec.last()[0] == SERVICE_STOPPED


# ---------------------------------------------------------------------- qp-exec wiring


def test_the_worker_runs_main_run_with_on_started(monkeypatch: pytest.MonkeyPatch) -> None:
    from qp_cli.commands import exec as exec_commands

    seen: dict[str, Any] = {}

    def fake_main_run(cfg: Any, *, on_started: Any = None) -> int:
        seen["cfg"] = cfg
        on_started(object())
        return 0

    monkeypatch.setattr(exec_commands, "main_run", fake_main_run)
    started: list[bool] = []
    assert service.exec_worker("cfg")(lambda: started.append(True)) == 0
    assert seen["cfg"] == "cfg" and started == [True]


def test_main_run_passes_on_started_to_run_exec(
    tmp_path: Path, write_sim_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from qp_cli.commands import exec as exec_commands
    from qp_cli.config import load_config

    cfg = load_config(write_sim_config(tmp_path))
    seen: dict[str, Any] = {}

    async def fake_run_exec(cfg: Any, *, resolver: Any = None, on_started: Any = None) -> int:
        seen["on_started"] = on_started
        return 0

    monkeypatch.setattr(exec_commands, "run_exec", fake_run_exec)

    def hook(rt: Any) -> None:
        return None

    assert exec_commands.main_run(cfg, on_started=hook) == 0 and seen["on_started"] is hook
    assert exec_commands.main_run(cfg) == 0 and seen["on_started"] is None


def test_preshutdown_sends_the_same_audited_shutdown_as_qp_down(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from qp_cli.commands import admin

    class Sess:
        closed = False

        async def close(self) -> None:
            Sess.closed = True

    sent: list[Any] = []

    async def open_session(cfg: Any, override: Any) -> tuple[Any, Any]:
        return Sess(), None

    async def write_action(sess: Any, req: Any, *, request_key: str | None = None) -> int:
        sent.append(req)
        return exitcodes.OK

    monkeypatch.setattr(admin, "open_session", open_session)
    monkeypatch.setattr(admin, "write_action", write_action)
    assert asyncio.run(service.request_shutdown("cfg")) == exitcodes.OK
    (req,) = sent
    assert (req.action, req.scope_key, req.params.reason) == ("shutdown", "GLOBAL", "os_preshutdown")
    assert Sess.closed

    async def unreachable(cfg: Any, override: Any) -> tuple[Any, Any]:
        return None, None

    monkeypatch.setattr(admin, "open_session", unreachable)
    assert asyncio.run(service.request_shutdown("cfg")) == exitcodes.UNREACHABLE and len(sent) == 1
