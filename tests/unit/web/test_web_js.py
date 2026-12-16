"""Run the pure frontend module tests (decimal, JSON tokenizer, router, store, SSE watchdog, theme) under Node."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

JS_TESTS = sorted((Path(__file__).resolve().parent / "js").glob("*.test.mjs"))


def node_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Inherit the OS environment (Windows node.exe needs SYSTEMROOT etc. for its CSPRNG), pin TZ, drop NODE_OPTIONS."""
    env = dict(os.environ if base is None else base)
    env["TZ"] = "UTC"
    env["NODE_OPTIONS"] = ""
    return env


@pytest.mark.parametrize("path", JS_TESTS, ids=lambda p: p.name)
def test_node_module_suite(path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    proc = subprocess.run(  # noqa: S603
        [node, "--test", "--test-reporter=tap", str(path)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=node_env(),
    )
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-2000:]


def test_js_suites_present() -> None:
    names = {p.name for p in JS_TESTS}
    assert {"decimal.test.mjs", "jsonl.test.mjs", "router.test.mjs", "store.test.mjs", "sse_theme.test.mjs"} <= names


def test_node_env_keeps_windows_system_vars_and_pins_tz() -> None:
    base = {"SYSTEMROOT": r"C:\Windows", "SystemDrive": "C:", "PATH": r"C:\node", "TZ": "Asia/Shanghai",
            "NODE_OPTIONS": "--require evil.js"}
    env = node_env(base)
    assert env["SYSTEMROOT"] == r"C:\Windows" and env["SystemDrive"] == "C:" and env["PATH"] == r"C:\node"
    assert env["TZ"] == "UTC" and env["NODE_OPTIONS"] == ""
    assert base["TZ"] == "Asia/Shanghai"
