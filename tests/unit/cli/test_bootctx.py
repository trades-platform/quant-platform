"""Launch seam `qp_cli.bootctx`: every child argv in dev (unchanged, golden) and under qp_boot; host fd adoption."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from qp_cli import bootctx
from qp_cli.commands import deploy as deploy_cmd
from qp_cli.commands.exec import EnvLauncher, data_launch_spec
from qp_cli.commands.up import account_command, config_command, exec_argv, exec_delegate_command, web_argv
from qp_cli.config import PlatformConfig, load_config
from qp_cli.deploy import builder
from qp_cli.host import stdio
from qp_exec.link import SpawnRegistration

BASE, BOOT, APP = "/opt/py/python3", "/q/app/v1/qp_boot.py", "/q/app/v1"


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    yield
    bootctx._CTX = None
    stdio._ADOPTED = None


@pytest.fixture
def cfg(tmp_path: Path, write_sim_config: Any) -> PlatformConfig:
    path = write_sim_config(tmp_path, web="/opt/qp-web")
    path.write_text(path.read_text() + 'account_onboarding = true\nconfig_management = "web_accept"\n')
    return load_config(path)


def _reg() -> SpawnRegistration:
    return SpawnRegistration(
        boot_seq=1,
        strategy_id="s1",
        book="main",
        generation=1,
        run_id="1:2",
        entry_point="sma",
        params_canonical="{}",
        params_hash="0" * 64,
        spec_hash="1" * 64,
    )


def _env_root(tmp_path: Path) -> Path:
    root = tmp_path / "home" / "envs" / "e1"
    root.mkdir(parents=True)
    (root / "manifest.json").write_text("{}")
    return root


def _captured(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, b"{}", b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return seen


def test_builders_in_dev_and_under_qp_boot(tmp_path: Path) -> None:
    env = tmp_path / "envs" / "e1"
    assert bootctx.boot_context() is None
    assert bootctx.cli_argv("exec", "run") == [sys.executable, "-I", "-m", "qp_cli", "exec", "run"]
    assert bootctx.web_argv_head(["qp-web"]) == ["qp-web"]
    assert bootctx.env_argv(env, "qp_cli.host", "-x") == [str(builder.env_python(env)), "-I", "-m", "qp_cli.host", "-x"]
    with pytest.raises(ValueError):
        bootctx.env_argv(env, "qp_cli")

    bootctx._set(BASE, BOOT, APP)
    head = [BASE, "-I", "-S", BOOT, "--root"]
    assert bootctx.boot_context() == bootctx.BootContext(BASE, BOOT, APP)
    assert bootctx.cli_argv("exec", "run") == [*head, "app:" + APP, "qp_cli", "exec", "run"]
    assert bootctx.web_argv_head(["qp-web"]) == [*head, "app:" + APP, "qp_web"]
    assert bootctx.env_argv(env, "qp_cli.deploy.describe", "--root", str(env)) == [
        *head, f"env:{env}", "qp_cli.deploy.describe", "--root", str(env),
    ]  # fmt: skip
    with pytest.raises(ValueError):
        bootctx.env_argv(env, "qp_web")


def test_dev_call_site_argv_are_unchanged(cfg: PlatformConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    py, conf = sys.executable, str(cfg.path)
    assert exec_argv(cfg) == [py, "-I", "-m", "qp_cli", "exec", "run", "--config", conf]
    assert account_command(cfg) == [py, "-I", "-m", "qp_cli", "account", "--config", conf]
    assert config_command(cfg) == [py, "-I", "-m", "qp_cli", "config", "--config", conf]
    assert exec_delegate_command(cfg) == [py, "-I", "-m", "qp_cli", "up", "--no-web", "--wait", "0", "--config", conf]
    assert web_argv(cfg)[:3] == ["/opt/qp-web", "--port", str(cfg.web.port)]
    assert data_launch_spec(cfg).argv == (py, "-I", "-m", "qp_cli", "data", "run", "--config", conf)
    assert data_launch_spec(cfg, clock_offset_us=-5).argv[-1] == "--clock-offset-us=-5"
    root = _env_root(tmp_path)
    launcher = EnvLauncher(tmp_path / "home", tmp_path / "logs", lambda _reg: "e1")
    assert launcher.launch_spec(_reg()).argv == (
        str(builder.env_python(root)), "-I", "-m", "qp_cli.host", "--log-file", str(tmp_path / "logs" / "s1-1_2.log"),
    )  # fmt: skip

    seen = _captured(monkeypatch)
    builder.subprocess_describe(root)
    monkeypatch.setattr(deploy_cmd, "verify_env", lambda *_a, **_k: [])
    params = tmp_path / "p.json"
    params.write_text("{}")
    dev_cfg = load_config(cfg.path)
    object.__setattr__(dev_cfg, "home", tmp_path / "home")
    deploy_cmd.run_check_params(dev_cfg, "e1", "sma", params)
    assert seen == [
        [str(builder.env_python(root)), "-I", "-m", "qp_cli.deploy.describe", "--root", str(root)],
        [
            str(builder.env_python(root)), "-I", "-m", "qp_cli.deploy.describe", "--root", str(root),
            "--check-params", "--entry-point", "sma", "--params-file", str(params.resolve()),
        ],
    ]  # fmt: skip


def test_call_sites_under_qp_boot(cfg: PlatformConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bootctx._set(BASE, BOOT, APP)
    app_head = [BASE, "-I", "-S", BOOT, "--root", "app:" + APP]
    conf = str(cfg.path)
    assert exec_argv(cfg) == [*app_head, "qp_cli", "exec", "run", "--config", conf]
    assert account_command(cfg) == [*app_head, "qp_cli", "account", "--config", conf]
    argv = web_argv(cfg)
    assert argv[: len(app_head) + 1] == [*app_head, "qp_web"] and argv[len(app_head) + 1] == "--port"
    assert data_launch_spec(cfg).argv[: len(app_head) + 3] == (*app_head, "qp_cli", "data", "run")
    root = _env_root(tmp_path)
    launcher = EnvLauncher(tmp_path / "home", tmp_path / "logs", lambda _reg: "e1")
    assert launcher.launch_spec(_reg()).argv[:7] == (BASE, "-I", "-S", BOOT, "--root", f"env:{root}", "qp_cli.host")
    seen = _captured(monkeypatch)
    builder.subprocess_describe(root)
    assert seen[0][:7] == [BASE, "-I", "-S", BOOT, "--root", f"env:{root}", "qp_cli.deploy.describe"]


def test_adopted_fds_are_returned_without_a_second_dup(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_dup(*_a: Any) -> int:
        raise AssertionError("isolate_stdio must not dup adopted descriptors again")

    class _NoDupOs:
        dup = dup2 = open = staticmethod(no_dup)

    stdio.adopt(41, 42)
    monkeypatch.setattr(stdio, "os", _NoDupOs)
    assert stdio.isolate_stdio() == stdio.ProtocolPipes(41, 42)
