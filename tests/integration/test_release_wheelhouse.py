"""Real release + real environment build: `tools/release_wheelhouse.py` -> `EnvBuilder` (online) -> describe.json.

Network: the online install fetches the locked third-party wheels, so the test only runs with QP_NET_TESTS=1.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from qp_cli.deploy.builder import BuildRequest, EnvBuilder, env_python

REPO_ROOT = Path(__file__).resolve().parents[2]
STRATEGIES_TOML = REPO_ROOT / "packages" / "qp-strategies" / "pyproject.toml"

pytestmark = pytest.mark.skipif(os.environ.get("QP_NET_TESTS") != "1", reason="set QP_NET_TESTS=1 (needs network)")


def _declares_sma_cross() -> bool:
    doc = tomllib.loads(STRATEGIES_TOML.read_text(encoding="utf-8"))
    eps = doc.get("project", {}).get("entry-points", {}).get("quant_platform.strategies", {})
    return "sma_cross" in eps


def test_released_wheelhouse_builds_an_env_with_the_sample_strategy(tmp_path: Path) -> None:
    if not _declares_sma_cross():
        pytest.skip("qp-strategies does not declare the sma_cross entry point yet")
    out = tmp_path / "wheelhouse"
    proc = subprocess.run(  # noqa: S603 -- fixed argv
        [sys.executable, str(REPO_ROOT / "tools" / "release_wheelhouse.py"), "--out", str(out), "--no-deps-download"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )
    assert proc.returncode == 0, proc.stderr
    summary = json.loads(proc.stdout)
    wheel = out / summary["strategy"]["wheel"]
    hosts = tuple(sorted((out / "host").glob("*.whl")))
    assert len(hosts) == 3

    home = tmp_path / "home"
    res = EnvBuilder(home).build(BuildRequest(strategy_wheel=wheel, host_wheels=hosts, mode="online", wheelhouse=out))
    describe = json.loads((res.path / "describe.json").read_text(encoding="utf-8"))
    assert "sma_cross" in [e["name"] for e in describe["entry_points"]]
    help_run = subprocess.run(  # noqa: S603 -- fixed argv on the env's own interpreter
        [str(env_python(res.path)), "-I", "-m", "qp_cli.host", "--help"],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert help_run.returncode == 0, help_run.stderr
