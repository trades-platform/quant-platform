"""Run the pure frontend module tests (decimal, JSON tokenizer, router, store, SSE watchdog, theme) under Node."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

JS_TESTS = sorted((Path(__file__).resolve().parent / "js").glob("*.test.mjs"))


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
        env={"TZ": "UTC", "PATH": "/usr/bin:/bin", "NODE_OPTIONS": ""},
    )
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-2000:]


def test_js_suites_present() -> None:
    names = {p.name for p in JS_TESTS}
    assert {"decimal.test.mjs", "jsonl.test.mjs", "router.test.mjs", "store.test.mjs", "sse_theme.test.mjs"} <= names
