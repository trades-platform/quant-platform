"""`qp status` (read-only qp-status/1 summary) and `qp logs` (confined, bounded raw-bytes tail)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from tests.unit.web.webkit import FakeExec
from tests.web.e2e.fixtures import HarnessState, build_fake_exec

from qp_cli import exitcodes
from qp_cli.commands import ops
from qp_cli.config import load_config_layers
from qp_cli.main import main
from qp_cli.runstate import write_json_atomic
from qp_contracts.ctl.errors import CtlCode
from qp_contracts.model.ctl_views import RuntimeInfoView

# ---------------------------------------------------------------------------------------------------- fixtures


@pytest.fixture
def home(tmp_path: Path, write_sim_config: Any) -> Path:
    h = tmp_path / "home"
    write_sim_config(h)
    return h


def _status_file(
    home: Path, *, alive: bool, lifecycle: str = "RUNNING", ctl_addr: str | None = None, sampled_us: int = 1_000
) -> None:
    write_json_atomic(
        home / "run" / "exec.status.json",
        {
            "env": "sim",
            "execution_group": "g1",
            "db_id": "ab" * 16,
            "boot_seq": 7,
            "pid": os.getpid(),
            # A wrong creation time makes our own pid count as a recycled (dead) one.
            "proc_create_us": None if alive else 1,
            "ctl_addr": ctl_addr,
            "lifecycle_state": lifecycle,
            "status_ver": 3,
            "sampled_us": sampled_us,
        },
    )


def _status(home: Path, capsys: Any, *extra: str) -> tuple[int, dict[str, Any], str]:
    rc = main(["status", "--config", str(home / "qp.toml"), *extra])
    out, err = capsys.readouterr()
    return rc, json.loads(out), err


@contextmanager
def _served(fake: FakeExec) -> Iterator[str]:
    """Run the fake qp-exec on its own loop thread: `qp status` drives qp-ctl with its own `asyncio.run`."""
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def run() -> None:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(fake.start())
        ready.set()
        loop.run_forever()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    assert ready.wait(5)
    try:
        yield f"127.0.0.1:{fake.port}"
    finally:
        asyncio.run_coroutine_threadsafe(fake.stop(), loop).result(5)
        loop.call_soon_threadsafe(loop.stop)
        t.join(5)
        loop.close()


def _healthy_exec() -> tuple[FakeExec, RuntimeInfoView]:
    fake = FakeExec()
    handler = build_fake_exec(HarnessState(freeze_clock=True)).handlers["runtime_info"]
    view = handler(None)
    assert isinstance(view, RuntimeInfoView)
    fake.handlers["runtime_info"] = lambda _req: view
    return fake, view


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    return {str(p.relative_to(root)): (p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*")}


# ---------------------------------------------------------------------------------------------------- qp status


def test_status_never_started_on_an_empty_home(home: Path, capsys: Any) -> None:
    rc, doc, _ = _status(home, capsys)
    assert rc == exitcodes.UNREACHABLE
    assert doc["schema"] == "qp-status/1" and (doc["env"], doc["execution_group"]) == ("sim", "g1")
    assert doc["exec"] == {"state": "NEVER_STARTED", "last_known": None, "live": None}
    assert doc["launch"] == {"latest": None, "in_progress": False}
    assert doc["boot_refusal"] is None and doc["web"] == {"running": False}
    assert doc["config"] == {"managed_error": None, "accept_pending": False, "pending": 0}


def test_status_stopped_clean_and_unreachable_from_the_status_file(home: Path, capsys: Any) -> None:
    _status_file(home, alive=False, lifecycle="STOPPED_CLEAN")
    rc, doc, _ = _status(home, capsys)
    assert rc == exitcodes.UNREACHABLE and doc["exec"]["state"] == "STOPPED_CLEAN"
    assert doc["exec"]["last_known"] == {
        "boot_seq": 7,
        "lifecycle_state": "STOPPED_CLEAN",
        "pid": os.getpid(),
        "sampled_us": 1_000,
        "stale": True,
    }

    _status_file(home, alive=True)
    rc, doc, _ = _status(home, capsys)
    assert rc == exitcodes.UNREACHABLE and doc["exec"]["state"] == "UNREACHABLE" and doc["exec"]["live"] is None


def test_status_live_maps_runtime_info_to_the_summary(home: Path, capsys: Any) -> None:
    fake, view = _healthy_exec()
    with _served(fake) as addr:
        _status_file(home, alive=True, ctl_addr=addr)
        rc, doc, err = _status(home, capsys, "--brief")
    assert rc == exitcodes.OK and doc["exec"]["state"] == "LIVE"
    assert doc["exec"]["live"] == {
        "lifecycle": view.lifecycle.state.value,
        "boot_seq": view.boot_seq,
        "db_id": view.db_id,
        "data": {"proc_state": view.data.proc_state, "obs": view.data.obs.state},
        "recon": {"obs": view.recon.obs.state},
        "accounts_gate_open": sum(1 for a in view.actors if a.gate_open),
        "strategies_running": sum(1 for c in view.children if c.kind == "strategy" and c.proc_state == "LIVE"),
    }
    assert doc["exec"]["live"]["strategies_running"] > 0 and doc["exec"]["live"]["accounts_gate_open"] > 0
    assert err.strip().splitlines()[-1].startswith(f"exec LIVE RUNNING boot={view.boot_seq} · data OK · recon OK")
    assert [r.action for r in fake.requests] == ["runtime_info"]


def test_status_ctl_failures_still_produce_the_full_document(
    home: Path, capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, _ = _healthy_exec()
    fake.handlers["runtime_info"] = lambda _req: (CtlCode.E_UNSUPPORTED, None)
    with _served(fake) as addr:
        _status_file(home, alive=True, ctl_addr=addr)
        rc, doc, _ = _status(home, capsys)
        assert rc == exitcodes.UNREACHABLE
        assert doc["exec"]["state"] == "UNREACHABLE" and doc["exec"]["live"] is None
        assert doc["exec"]["ctl_error"] == "E_UNSUPPORTED"

        from qp_cli.ctlclient import CtlSession, CtlTimeout

        async def hang(self: Any, action: str, params: Any, **kw: Any) -> Any:
            raise CtlTimeout(action, None)

        monkeypatch.setattr(CtlSession, "read", hang)
        rc, doc, _ = _status(home, capsys)
    assert rc == exitcodes.UNREACHABLE and doc["exec"]["ctl_error"] == "CtlTimeout"
    assert set(doc) == {"schema", "env", "execution_group", "home", "exec", "launch", "boot_refusal", "web", "config"}


def test_status_gate_state_oserror_is_reported_in_place(
    home: Path, capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from qp_cli.commands import config_accept

    def boom(cfg: Any) -> Any:
        raise PermissionError("denied")

    monkeypatch.setattr(config_accept, "gate_state", boom)
    rc, doc, _ = _status(home, capsys)
    assert rc == exitcodes.UNREACHABLE and doc["exec"]["state"] == "NEVER_STARTED"
    assert doc["config"] == {"managed_error": None, "accept_pending": None, "pending": None, "error": "PermissionError"}


def test_status_shows_a_boot_refusal_only_when_newer_than_the_status_file(home: Path, capsys: Any) -> None:
    write_json_atomic(home / "run" / "boot_refusal.json", {"code": "E_CONFIG_INVALID", "reason": "bad", "ts_us": 5_000})
    _, doc, _ = _status(home, capsys)
    assert doc["boot_refusal"] == {"code": "E_CONFIG_INVALID", "reason": "bad", "ts_us": 5_000}

    _status_file(home, alive=False, sampled_us=4_999)
    assert _status(home, capsys)[1]["boot_refusal"] is not None
    _status_file(home, alive=False, sampled_us=5_000)
    assert _status(home, capsys)[1]["boot_refusal"] is None
    _status_file(home, alive=False, sampled_us=9_000)
    assert _status(home, capsys)[1]["boot_refusal"] is None


def test_status_launch_and_web(home: Path, capsys: Any) -> None:
    write_json_atomic(
        home / "run" / "launch.json",
        {"attempts": [{"launch_key": "lk-1", "result": "EXITED", "exit_code": 72, "requested_us": 42, "pid": 1}]},
    )
    write_json_atomic(home / "run" / "web.json", {"pid": os.getpid(), "proc_create_us": None, "port": 8765})
    _, doc, _ = _status(home, capsys)
    assert doc["launch"] == {
        "latest": {"launch_key": "lk-1", "result": "EXITED", "ts_us": 42, "rc": 72},
        "in_progress": False,
    }
    assert doc["web"] == {"running": True, "pid": os.getpid(), "port": 8765}


def test_status_runs_on_the_qp_toml_layer_with_a_broken_managed_file(home: Path, capsys: Any) -> None:
    (home / "qp.managed.toml").write_text("this is [[not toml", encoding="utf-8")
    rc, doc, err = _status(home, capsys, "--brief")
    assert rc == exitcodes.UNREACHABLE and doc["exec"]["state"] == "NEVER_STARTED"
    assert doc["config"]["managed_error"] and "qp.managed.toml not applied" in err


def test_status_is_strictly_read_only(home: Path, capsys: Any) -> None:
    write_json_atomic(home / "run" / "boot_refusal.json", {"code": "X", "reason": "r", "ts_us": 9})
    write_json_atomic(home / "run" / "launch.json", {"attempts": [{"launch_key": "k", "result": "SPAWNED"}]})
    fake, _ = _healthy_exec()
    with _served(fake) as addr:
        _status_file(home, alive=True, ctl_addr=addr)
        before = _snapshot(home)
        assert _status(home, capsys)[0] == exitcodes.OK
        assert _status(home, capsys, "--brief")[0] == exitcodes.OK
    assert _snapshot(home) == before


def test_status_config_load_failure_is_usage(tmp_path: Path, capsys: Any) -> None:
    bad = tmp_path / "qp.toml"
    bad.write_text("[platform]\nenv = 'nope'\n", encoding="utf-8")
    assert main(["status", "--config", str(bad)]) == exitcodes.USAGE


# ---------------------------------------------------------------------------------------------------- qp logs


@pytest.fixture
def logs(home: Path) -> Path:
    d = home / "logs"
    d.mkdir()
    for name, body in (
        ("qp-exec.log", b"exec\n"),
        ("qp-web.log", b"web\n"),
        ("qp-web-launch.log", b"web-launch\n"),
        ("qp-data.crash.log", b"data\n"),
        ("s1-7_1.log", b"s1 7:1\n"),
        ("s1-10_2.log", b"s1 10:2\n"),
        ("s1-9_5.log", b"s1 9:5\n"),
        ("s1-b-99_1.log", b"other strategy s1-b\n"),
        ("s1.crash.log", b"s1 crash\n"),
    ):
        (d / name).write_bytes(body)
    return d


def _logs(home: Path, capsysbinary: Any, *argv: str) -> tuple[int, bytes, bytes]:
    rc = main(["logs", "--config", str(home / "qp.toml"), *argv])
    out, err = capsysbinary.readouterr()
    return rc, out, err


def test_logs_aliases_resolve(home: Path, logs: Path, capsysbinary: Any) -> None:
    for name, want in (
        ("exec", b"exec\n"),
        ("web", b"web\n"),
        ("web-launch", b"web-launch\n"),
        ("data", b"data\n"),
        ("strategy:s1", b"s1 10:2\n"),  # newest run by (boot_seq, n), never the s1-b strategy's log
        ("strategy:s1:crash", b"s1 crash\n"),
        ("s1-7_1.log", b"s1 7:1\n"),
    ):
        assert _logs(home, capsysbinary, name)[:2] == (exitcodes.OK, want), name
    assert _logs(home, capsysbinary)[:2] == (exitcodes.OK, b"exec\n")


def test_logs_tail_bounds_and_raw_bytes(home: Path, logs: Path, capsysbinary: Any) -> None:
    (logs / "t.log").write_bytes(b"".join(b"line %d\n" % i for i in range(10)))
    assert _logs(home, capsysbinary, "t.log", "-n", "3")[1] == b"line 7\nline 8\nline 9\n"
    assert _logs(home, capsysbinary, "t.log", "-n", "0")[1] == b""
    assert _logs(home, capsysbinary, "t.log", "-n", "50")[1] == (logs / "t.log").read_bytes()
    (logs / "partial.log").write_bytes(b"a\nb\nc")
    assert _logs(home, capsysbinary, "partial.log", "-n", "2")[1] == b"b\nc"

    raw = b"ok \xff\xfe\x80 not utf-8\r\n\x00tail\n"
    (logs / "bin.log").write_bytes(raw)
    assert _logs(home, capsysbinary, "bin.log")[1] == raw

    with pytest.raises(SystemExit) as exc:
        main(["logs", "--config", str(home / "qp.toml"), "exec", "-n", "10001"])
    assert exc.value.code == exitcodes.USAGE


def test_logs_reads_at_most_the_last_8_mib(home: Path, logs: Path, capsysbinary: Any) -> None:
    line = b"x" * 1023 + b"\n"
    (logs / "big.log").write_bytes(line * (20 * 1024) + b"LAST\n")  # ~20 MiB
    rc, out, _ = _logs(home, capsysbinary, "big.log", "-n", "10000")
    assert rc == exitcodes.OK and out.endswith(b"LAST\n")
    # The 8 MiB window starts mid-line: that fragment is dropped, so output starts on a line boundary.
    assert len(out) <= ops.MAX_TAIL_BYTES and out.startswith(line) and out.count(b"\n") == 8 * 1024

    with open(logs / "big.log", "rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        assert ops.tail_window(fh, size, 2) == line + b"LAST\n"
    # A single line longer than the window comes back as the window, never more.
    (logs / "long.log").write_bytes(b"y" * 300 + b"\n")
    with open(logs / "long.log", "rb") as fh:
        assert ops.tail_window(fh, 301, 1, max_bytes=100) == b"y" * 99 + b"\n"


@pytest.mark.parametrize(
    "name",
    ["../x", "/etc/passwd", "a/b", "a\\b", "C:x", "..", ".", "x..y", "strategy:../x", "strategy:a*", "strategy:"],
)
def test_logs_refuses_names_that_could_leave_logs(home: Path, logs: Path, capsysbinary: Any, name: str) -> None:
    assert _logs(home, capsysbinary, name)[0] == exitcodes.USAGE


def test_logs_refuses_links_and_directories(
    home: Path, logs: Path, capsysbinary: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    (logs / "inner.log").symlink_to(logs / "qp-exec.log")  # a link to a file *inside* logs/ is refused too
    (logs / "outer.log").symlink_to(home / "qp.toml")
    (logs / "sub").mkdir()
    for name in ("inner.log", "outer.log", "sub"):
        assert _logs(home, capsysbinary, name)[0] == exitcodes.USAGE, name

    (logs / "s2-1_1.log").symlink_to(logs / "qp-exec.log")
    assert _logs(home, capsysbinary, "strategy:s2")[0] == exitcodes.FAILED  # a linked run log is never picked

    monkeypatch.setattr(ops, "is_junction", lambda p: Path(p).name == "qp-web.log")
    assert _logs(home, capsysbinary, "web")[0] == exitcodes.USAGE


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions")
def test_logs_refuses_a_junction(home: Path, logs: Path, capsysbinary: Any) -> None:
    import _winapi  # type: ignore[import-not-found]  # CPython on Windows only

    target = home / "elsewhere"
    target.mkdir()
    _winapi.CreateJunction(str(target), str(logs / "j"))
    assert ops.is_junction(logs / "j")
    assert _logs(home, capsysbinary, "j")[0] == exitcodes.USAGE
    assert "j" not in [e["name"] for e in ops.list_logs(logs)]


def test_logs_missing_is_failed(home: Path, capsysbinary: Any) -> None:
    assert _logs(home, capsysbinary, "exec")[0] == exitcodes.FAILED  # no logs/ at all
    (home / "logs").mkdir()
    for name in ("nope.log", "strategy:s9", "strategy:s9:crash"):
        assert _logs(home, capsysbinary, name)[0] == exitcodes.FAILED, name


def test_logs_list_skips_links_and_dirs(home: Path, logs: Path, capsysbinary: Any) -> None:
    (logs / "link.log").symlink_to(logs / "qp-exec.log")
    (logs / "sub").mkdir()
    os.utime(logs / "qp-exec.log", ns=(1_700_000_000_123_456_789, 1_700_000_000_123_456_789))
    rc, out, _ = _logs(home, capsysbinary, "--list")
    items = json.loads(out)
    assert rc == exitcodes.OK
    assert [i["name"] for i in items] == sorted(p.name for p in logs.iterdir() if p.name not in ("link.log", "sub"))
    exec_item = next(i for i in items if i["name"] == "qp-exec.log")
    assert exec_item == {"name": "qp-exec.log", "size": 5, "mtime_us": 1_700_000_000_123_456}
    assert _logs(home, capsysbinary, "--list", "exec")[0] == exitcodes.USAGE


def test_logs_work_with_a_broken_managed_file(home: Path, logs: Path, capsysbinary: Any) -> None:
    (home / "qp.managed.toml").write_text("this is [[not toml", encoding="utf-8")
    assert _logs(home, capsysbinary, "exec")[:2] == (exitcodes.OK, b"exec\n")


def test_follow_picks_up_appends_and_truncation(home: Path, logs: Path) -> None:
    path = logs / "f.log"
    path.write_bytes(b"one\n")
    steps = [
        lambda: path.write_bytes(b"one\ntwo\n"),  # append
        lambda: path.write_bytes(b"x\n"),  # truncation: shorter than what was read -> restart at 0
        lambda: path.write_bytes(b"x\ny\xff\n"),
        lambda: None,
    ]
    sleeps: list[float] = []

    def sleep(s: float) -> None:
        sleeps.append(s)
        steps[len(sleeps) - 1]()

    out = io.BytesIO()
    with open(path, "rb") as fh:
        ops.follow(fh, 4, out, sleep=sleep, keep_going=lambda: len(sleeps) < len(steps))
    assert out.getvalue() == b"two\nx\ny\xff\n"
    assert sleeps == [ops.FOLLOW_POLL_S] * len(steps)


def test_logs_follow_ctrl_c_is_ok(home: Path, logs: Path, capsysbinary: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[int] = []

    def interrupted(fh: Any, pos: int, out: Any, **kw: Any) -> None:
        seen.append(pos)
        raise KeyboardInterrupt

    monkeypatch.setattr(ops, "follow", interrupted)
    assert _logs(home, capsysbinary, "exec", "--follow")[:2] == (exitcodes.OK, b"exec\n")
    assert seen == [5]


def test_log_name_helpers_are_confined(logs: Path) -> None:
    assert ops.resolve_log(logs, "exec") == logs / "qp-exec.log"
    layers = load_config_layers(logs.parent / "qp.toml")
    assert layers.cfg.log_dir == logs
    with pytest.raises(ops.LogNameError):
        ops.log_file_name(logs, "strategy:bad id")
