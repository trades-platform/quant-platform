"""R1/R8/R9 boundaries for qp_web, checked from source (AST) and at runtime (sys.modules)."""

from __future__ import annotations

import ast
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
WEB_SRC = REPO / "packages" / "qp-web" / "src" / "qp_web"
CONTRACTS_ALLOWED = {"ctl", "wire", "model", "ids", "enums", "money"}
FORBIDDEN_TOP = {
    "qp_cli", "qp_exec", "qp_broker_qmt", "qp_broker_sim", "qp_data", "qp_monitor", "qp_strategies",
    "qmt_gateway", "zmq", "sqlite3",
}  # fmt: skip
WEB_FRAMEWORKS = {"qp_web", "starlette", "uvicorn", "h11", "anyio"}
CORE_PACKAGES = [
    "qp-contracts",
    "qp-exec",
    "qp-broker-qmt",
    "qp-broker-sim",
    "qp-data",
    "qp-monitor",
    "qp-strategies",
    "qp-cli",
]


def imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.append(node.module)
            out.extend(f"{node.module}.{alias.name}" for alias in node.names if node.module == "qp_contracts")
    return out


WEB_FILES = sorted(WEB_SRC.rglob("*.py"))


@pytest.mark.parametrize("path", WEB_FILES, ids=lambda p: p.name)
def test_qp_web_direct_imports(path: Path) -> None:
    for mod in imported_modules(path):
        top = mod.split(".")[0]
        assert top not in FORBIDDEN_TOP, f"{path.name}: {mod}"
        if top == "qp_contracts":
            parts = mod.split(".")
            assert len(parts) >= 2 and parts[1] in CONTRACTS_ALLOWED, f"{path.name}: {mod}"
            assert not mod.startswith(("qp_contracts.link", "qp_contracts.ports")), mod


@pytest.mark.parametrize("pkg", CORE_PACKAGES)
def test_core_packages_never_import_web_stack(pkg: str) -> None:
    for path in sorted((REPO / "packages" / pkg / "src").rglob("*.py")):
        for mod in imported_modules(path):
            assert mod.split(".")[0] not in WEB_FRAMEWORKS, f"{path.relative_to(REPO)}: {mod}"


def test_runtime_import_closure_stays_isolated() -> None:
    pytest.importorskip("starlette")
    forbidden = sorted(FORBIDDEN_TOP)
    code = (
        "import sys, qp_web.main, qp_web.server, qp_web.guards, qp_web.meta, qp_web.assets\n"
        f"bad = sorted(m for m in sys.modules if m.split('.')[0] in {forbidden!r} "
        "or m.startswith(('qp_contracts.link', 'qp_contracts.ports')))\n"
        "print(','.join(bad))\n"
    )
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True)  # noqa: S603
    assert out.stdout.strip() == ""


def test_qp_web_metadata() -> None:
    data = tomllib.loads((REPO / "packages" / "qp-web" / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    assert project["dependencies"] == ["qp-contracts"]
    assert set(project["optional-dependencies"]) == {"server"}
    for spec in project["optional-dependencies"]["server"]:
        assert "[" not in spec, spec
    assert project["scripts"] == {"qp-web": "qp_web.main:main"}
