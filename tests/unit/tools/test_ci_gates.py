"""Unit and integration tests for tools/ci_gates.py."""

from __future__ import annotations

import hashlib
import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_ci_gates() -> ModuleType:
    script_path = REPO_ROOT / "tools" / "ci_gates.py"
    spec = importlib.util.spec_from_file_location("ci_gates", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ci_gates"] = mod
    spec.loader.exec_module(mod)
    return mod


gates = _load_ci_gates()


def _git_init_and_add(repo: Path) -> None:
    git_exe = shutil.which("git")
    assert git_exe is not None
    subprocess.run([git_exe, "init", "-q"], cwd=repo, check=True)  # noqa: S603
    subprocess.run([git_exe, "add", "."], cwd=repo, check=True)  # noqa: S603


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def _codes(findings: list[Any]) -> set[str]:
    return {str(f.code) for f in findings}


def _copy_minimal_workspace(tmp_path: Path) -> Path:
    """Create a valid minimal workspace mirror of the real repository."""
    for rel in (
        "pyproject.toml",
        "uv.lock",
        "tools/secret_allowlist.toml",
        "packages/qp-contracts/ruff.toml",
        "packages/qp-exec/ruff.toml",
        "packages/qp-strategies/ruff.toml",
    ):
        src = REPO_ROOT / rel
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())

    for pkg_dir in sorted((REPO_ROOT / "packages").iterdir()):
        if not pkg_dir.is_dir():
            continue
        dst_toml = tmp_path / "packages" / pkg_dir.name / "pyproject.toml"
        dst_toml.parent.mkdir(parents=True, exist_ok=True)
        dst_toml.write_bytes((pkg_dir / "pyproject.toml").read_bytes())
        mod = pkg_dir.name.replace("-", "_")
        _write(tmp_path / "packages" / pkg_dir.name / "src" / mod / "__init__.py", f'"""{mod}."""\n')
        _write(tmp_path / "packages" / pkg_dir.name / "src" / mod / "py.typed", "")

    _git_init_and_add(tmp_path)
    return tmp_path


# ---------------------------------------------------------------------------
# 1. Real repository integration
# ---------------------------------------------------------------------------


def test_real_repo_all_gates_pass() -> None:
    assert gates.run_all(REPO_ROOT) == []


def test_cli_list_and_all() -> None:
    assert gates.main(["--list"]) == 0
    assert gates.main(["--all", "--root", str(REPO_ROOT)]) == 0
    assert gates.main([]) == 2


# ---------------------------------------------------------------------------
# 2. closure
# ---------------------------------------------------------------------------


def test_closure_pass_with_stdlib_msgspec_relative_cycles_and_empty_ports(tmp_path: Path) -> None:
    root = tmp_path
    pkg = root / "packages" / "qp-contracts" / "src" / "qp_contracts"
    _write(pkg / "__init__.py", '"""contracts."""\n')
    _write(
        pkg / "model.py",
        "from __future__ import annotations\n"
        "import collections.abc\n"
        "import msgspec\n"
        "class Money(msgspec.Struct):\n"
        "    v: int\n",
    )
    _write(pkg / "a.py", "from .model import Money\nfrom . import b\n")
    _write(pkg / "b.py", "from . import a\n")
    # Empty 0-byte ports/__init__.py must pass.
    (pkg / "ports").mkdir(parents=True, exist_ok=True)
    (pkg / "ports" / "__init__.py").write_bytes(b"")
    _write(pkg / "ports" / "broker.py", "from ..model import Money\n")
    # Non-matching prefix in tools/ must pass.
    _write(root / "tools" / "helper.py", "import qmt_gateway_other\n")
    assert gates.check_closure(root) == []


def test_closure_fail_third_party_and_type_checking_and_workspace(tmp_path: Path) -> None:
    root = tmp_path
    pkg = root / "packages" / "qp-contracts" / "src" / "qp_contracts"
    _write(pkg / "__init__.py", '"""contracts."""\n')
    _write(pkg / "bad_direct.py", "import numpy\n")
    _write(pkg / "bad_tc.py", "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import pandas\n")
    _write(pkg / "bad_ws.py", "import qp_exec\n")
    _write(pkg / "bad_stub.pyi", "import yaml\n")
    findings = gates.check_closure(root)
    codes = _codes(findings)
    assert "C001" in codes
    assert "C002" in codes
    assert sum(1 for f in findings if f.code == "C001") == 3


def test_closure_fail_relative_escape_missing_and_star(tmp_path: Path) -> None:
    root = tmp_path
    pkg = root / "packages" / "qp-contracts" / "src" / "qp_contracts"
    _write(pkg / "__init__.py", '"""contracts."""\n')
    _write(pkg / "escape.py", "from .. import outside\n")
    _write(pkg / "missing.py", "from .nonexistent import Foo\n")
    _write(pkg / "star.py", "from . import *\n")
    findings = gates.check_closure(root)
    assert sum(1 for f in findings if f.code == "C004") >= 3


def test_closure_fail_dynamic_import_aliases(tmp_path: Path) -> None:
    root = tmp_path
    pkg = root / "packages" / "qp-contracts" / "src" / "qp_contracts"
    _write(pkg / "__init__.py", '"""contracts."""\n')
    _write(
        pkg / "dyn.py",
        "from importlib import import_module as im\n"
        "import importlib as il\n"
        "x = im('os')\n"
        "y = il.import_module('os')\n"
        "z = __import__('os')\n",
    )
    findings = gates.check_closure(root)
    assert "C003" in _codes(findings)
    assert sum(1 for f in findings if f.code == "C003") >= 3


def test_closure_fail_nonempty_ports_init(tmp_path: Path) -> None:
    root = tmp_path
    pkg = root / "packages" / "qp-contracts" / "src" / "qp_contracts"
    _write(pkg / "__init__.py", '"""contracts."""\n')
    _write(pkg / "ports" / "__init__.py", '"""not allowed."""\n')
    findings = gates.check_closure(root)
    assert "C005" in _codes(findings)


def test_closure_fail_out_of_root_qmt_gateway_import(tmp_path: Path) -> None:
    root = tmp_path
    pkg = root / "packages" / "qp-contracts" / "src" / "qp_contracts"
    _write(pkg / "__init__.py", '"""contracts."""\n')
    _write(root / "tools" / "bad_tool.py", "import qmt_gateway\n")
    _write(root / "tests" / "bad_test.py", "from qmt_gateway.sdk import Client\n")
    _write(root / "tests" / "unit" / "contracts" / "test_leak.py", "import qmt_gateway\n")
    _write(root / "tests" / "unit" / "exec" / "test_leak.py", "from qmt_gateway import domain\n")
    _write(root / "tests" / "contract" / "test_other.py", "import qmt_gateway\n")
    _write(root / "tests" / "integration" / "test_other.py", "import qmt_gateway\n")
    # Explicitly allowed test boundaries (doc/01 §1.2)
    _write(root / "tests" / "unit" / "broker_qmt" / "test_adapter.py", "import qmt_gateway\n")
    _write(root / "tests" / "unit" / "broker_qmt" / "sub" / "helper.py", "from qmt_gateway.sdk import client\n")
    _write(root / "tests" / "contract" / "test_gateway_parity.py", "from qmt_gateway.domain import money\n")
    _write(root / "tests" / "integration" / "test_qmt_gateway_adapter.py", "import qmt_gateway\n")

    findings = [f for f in gates.check_closure(root) if f.code == "C006"]
    assert {f.path for f in findings} == {
        "tools/bad_tool.py",
        "tests/bad_test.py",
        "tests/unit/contracts/test_leak.py",
        "tests/unit/exec/test_leak.py",
        "tests/contract/test_other.py",
        "tests/integration/test_other.py",
    }


def test_closure_ctl_isolation_and_web_contracts_allowlist(tmp_path: Path) -> None:
    root = tmp_path
    pkg = root / "packages" / "qp-contracts" / "src" / "qp_contracts"
    web = root / "packages" / "qp-web" / "src" / "qp_web"
    _write(pkg / "__init__.py", '"""contracts."""\n')
    _write(pkg / "wire" / "__init__.py", '"""wire."""\n')
    _write(pkg / "ctl" / "__init__.py", '"""ctl."""\n')
    _write(pkg / "ctl" / "ok.py", "from ..wire import __doc__\n")
    _write(pkg / "link" / "__init__.py", '"""link."""\n')
    (pkg / "ports").mkdir(parents=True, exist_ok=True)
    (pkg / "ports" / "__init__.py").write_bytes(b"")
    _write(
        web / "ok_web.py",
        "import qp_contracts.ctl\n"
        "from qp_contracts import wire, model, ids, enums, money\n"
        "import qp_contracts as qc\n"
        "_ = (qc.__version__, wire, model, ids, enums, money)\n",
    )
    assert gates.check_closure(root) == []

    # C007: qp_contracts.ctl importing link or ports (absolute & relative)
    _write(
        pkg / "ctl" / "bad_ctl.py",
        "import qp_contracts.link\nfrom .. import ports\nfrom ..link import __doc__\n_ = ports\n",
    )
    # C008: qp_web direct imports outside {ctl, wire, model, ids, enums, money}
    _write(
        web / "bad_web.py",
        "import qp_contracts.rules\n"
        "from qp_contracts import lifecycle\n"
        "from qp_contracts.strategy_api import Strategy\n"
        "import qp_contracts as qc\n"
        "_ = (qc.algo, lifecycle, Strategy)\n",
    )
    findings = gates.check_closure(root)
    assert sum(1 for f in findings if f.code == "C007") == 3
    assert sum(1 for f in findings if f.code == "C008") == 4


# ---------------------------------------------------------------------------
# 3. strategies-ast
# ---------------------------------------------------------------------------


def test_strategies_ast_pass_and_fail(tmp_path: Path) -> None:
    root = tmp_path
    strat = root / "packages" / "qp-strategies" / "src" / "qp_strategies"
    _write(strat / "__init__.py", '"""ok."""\n')
    _write(strat / "clean.py", "def on_bar(x: int) -> int:\n    return x + 1\n")
    assert gates.check_strategies_ast(root) == []

    _write(strat / "bad_imp.py", "m = __import__('os')\n")
    _write(strat / "bad_bi.py", "b = __builtins__['eval']\n")
    _write(strat / "bad_compile.py", "c = compile('1+1', '<x>', 'exec')\n")
    findings = gates.check_strategies_ast(root)
    assert {"A001", "A002"}.issubset(_codes(findings))


# ---------------------------------------------------------------------------
# 4. meta
# ---------------------------------------------------------------------------


def test_meta_pass_and_fail_cases(tmp_path: Path) -> None:
    ws = _copy_minimal_workspace(tmp_path)
    assert gates.check_meta(ws) == []

    # qp-cli depends on qp-strategies (M005 + M003)
    cli_toml = ws / "packages" / "qp-cli" / "pyproject.toml"
    cli_toml.write_text(
        cli_toml.read_text(encoding="utf-8").replace(
            '"qp-monitor",',
            '"qp-monitor",\n  "qp-strategies",',
        ),
        encoding="utf-8",
    )
    assert "M005" in _codes(gates.check_meta(ws))

    # qp-contracts adds extra third-party dep (M003) and unpinned hatchling (M008)
    ws2 = _copy_minimal_workspace(tmp_path / "ws2")
    c_toml = ws2 / "packages" / "qp-contracts" / "pyproject.toml"
    c_toml.write_text(
        c_toml.read_text(encoding="utf-8")
        .replace('dependencies = ["msgspec>=0.18.6"]', 'dependencies = ["msgspec>=0.18.6", "pyyaml"]')
        .replace('requires = ["hatchling==1.33.0"]', 'requires = ["hatchling>=1.0"]'),
        encoding="utf-8",
    )
    codes2 = _codes(gates.check_meta(ws2))
    assert {"M003", "M008"}.issubset(codes2)

    # conditional SDK marker on qp-broker-qmt (M006) + server dep (M005)
    ws3 = _copy_minimal_workspace(tmp_path / "ws3")
    b_toml = ws3 / "packages" / "qp-broker-qmt" / "pyproject.toml"
    b_toml.write_text(
        re.sub(
            r"dependencies = \[[^\]]*\]",
            'dependencies = ["qp-contracts", "qmt-gateway-sdk==0.1.0; sys_platform == \'win32\'", "qmt-gateway"]',
            b_toml.read_text(encoding="utf-8"),
            count=1,
        ),
        encoding="utf-8",
    )
    codes3 = _codes(gates.check_meta(ws3))
    assert {"M005", "M006"}.issubset(codes3)

    # v2 9-package rules: qp-cli -> qp-web (M005), qp-monitor prometheus extra (M004), uvicorn[standard] (M004)
    ws4 = _copy_minimal_workspace(tmp_path / "ws4")
    cli4 = ws4 / "packages" / "qp-cli" / "pyproject.toml"
    cli4.write_text(
        cli4.read_text(encoding="utf-8").replace('"qp-monitor",', '"qp-monitor",\n  "qp-web",'),
        encoding="utf-8",
    )
    mon4 = ws4 / "packages" / "qp-monitor" / "pyproject.toml"
    mon4.write_text(
        mon4.read_text(encoding="utf-8") + '\n[project.optional-dependencies]\nprometheus = ["prometheus-client"]\n',
        encoding="utf-8",
    )
    web4 = ws4 / "packages" / "qp-web" / "pyproject.toml"
    web4.write_text(
        web4.read_text(encoding="utf-8").replace('"uvicorn>=0.32"', '"uvicorn[standard]>=0.32"'),
        encoding="utf-8",
    )
    codes4 = _codes(gates.check_meta(ws4))
    assert {"M004", "M005"}.issubset(codes4)

    # Missing mandatory 9th package qp-web (M001)
    ws5 = _copy_minimal_workspace(tmp_path / "ws5")
    shutil.rmtree(ws5 / "packages" / "qp-web")
    assert "M001" in _codes(gates.check_meta(ws5))


# ---------------------------------------------------------------------------
# 5. policy
# ---------------------------------------------------------------------------


def test_policy_pass_and_fail_cases(tmp_path: Path) -> None:
    ws = _copy_minimal_workspace(tmp_path)
    assert gates.check_policy(ws) == []

    # Missing one entry from qp-strategies banned-api (P005)
    s_ruff = ws / "packages" / "qp-strategies" / "ruff.toml"
    s_ruff.write_text(
        s_ruff.read_text(encoding="utf-8").replace('"time.time".msg =', '# removed\n# "time.time".msg ='),
        encoding="utf-8",
    )
    assert "P005" in _codes(gates.check_policy(ws))

    # Extra ruff.toml under qp-strategies subtree (P005)
    ws2 = _copy_minimal_workspace(tmp_path / "ws2")
    _write(ws2 / "packages" / "qp-strategies" / "src" / "ruff.toml", 'extend = "../../../pyproject.toml"\n')
    assert "P005" in _codes(gates.check_policy(ws2))

    # Setting allow_indirect_imports on non-R2 contract (P002) and exclude_type_checking_imports=true (P001)
    ws3 = _copy_minimal_workspace(tmp_path / "ws3")
    root_p = ws3 / "pyproject.toml"
    root_p.write_text(
        root_p.read_text(encoding="utf-8")
        .replace("exclude_type_checking_imports = false", "exclude_type_checking_imports = true")
        .replace('name = "R3-contracts-pure"', 'name = "R3-contracts-pure"\nallow_indirect_imports = "True"'),
        encoding="utf-8",
    )
    codes3 = _codes(gates.check_policy(ws3))
    assert {"P001", "P002"}.issubset(codes3)

    # Weakening R7 (removing qp_exec.ctl / qp_exec.ref) triggers P002
    ws4 = _copy_minimal_workspace(tmp_path / "ws4")
    root4 = ws4 / "pyproject.toml"
    root4.write_text(
        root4.read_text(encoding="utf-8")
        .replace('"qp_exec.link | qp_exec.ctl"', '"qp_exec.link"')
        .replace(
            'name = "R9b-no-web-framework-in-core"',
            'name = "R9b-no-web-framework-in-core"\nallow_indirect_imports = "True"',
        ),
        encoding="utf-8",
    )
    codes4 = _codes(gates.check_policy(ws4))
    assert {"P002", "P003"}.issubset(codes4)

    # Removing mandatory R8-web-contracts-boundary triggers P003
    ws4b = _copy_minimal_workspace(tmp_path / "ws4b")
    root4b = ws4b / "pyproject.toml"
    root4b.write_text(
        root4b.read_text(encoding="utf-8").replace('name = "R8-web-contracts-boundary"', 'name = "R8-renamed-missing"'),
        encoding="utf-8",
    )
    assert "P003" in _codes(gates.check_policy(ws4b))

    # mypy ignore_errors = true triggers P007
    ws5 = _copy_minimal_workspace(tmp_path / "ws5")
    root5 = ws5 / "pyproject.toml"
    root5.write_text(
        root5.read_text(encoding="utf-8").replace(
            "check_untyped_defs = true", "check_untyped_defs = true\nignore_errors = true"
        ),
        encoding="utf-8",
    )
    assert "P007" in _codes(gates.check_policy(ws5))


# ---------------------------------------------------------------------------
# 6. lock
# ---------------------------------------------------------------------------


def test_lock_pass_and_fail_cases(tmp_path: Path) -> None:
    ws = _copy_minimal_workspace(tmp_path)
    assert gates.check_lock(ws) == []

    # L001: qmt-gateway server in uv.lock
    ws_srv = _copy_minimal_workspace(tmp_path / "srv")
    lock_p = ws_srv / "uv.lock"
    lock_p.write_text(
        lock_p.read_text(encoding="utf-8")
        + '\n[[package]]\nname = "qmt-gateway"\nversion = "0.1.0"\nsource = { registry = "https://pypi.org/simple" }\n',
        encoding="utf-8",
    )
    assert "L001" in _codes(gates.check_lock(ws_srv))

    # L004/L005/L006: .vendor path source in pyproject.toml and uv.lock
    ws_path = _copy_minimal_workspace(tmp_path / "path_src")
    p_toml = ws_path / "pyproject.toml"
    p_txt = p_toml.read_text(encoding="utf-8")
    bad_sdk_src = 'qmt-gateway-sdk = { path = ".vendor/qmt_gateway_sdk-0.1.0-py3-none-any.whl" }'
    if "[tool.uv.sources]" in p_txt:
        p_txt = re.sub(r"qmt-gateway-sdk\s*=\s*\{[^\n]*\}", bad_sdk_src, p_txt, count=1)
    else:
        p_txt += f"\n[tool.uv.sources]\n{bad_sdk_src}\n"
    p_toml.write_text(p_txt, encoding="utf-8")
    l_path = ws_path / "uv.lock"
    l_path.write_text(
        l_path.read_text(encoding="utf-8")
        + '\n[[package]]\nname = "bad-local"\nversion = "1.0.0"\nsource = { path = ".vendor/x" }\n',
        encoding="utf-8",
    )
    codes_path = _codes(gates.check_lock(ws_path))
    assert {"L004", "L005", "L006"}.issubset(codes_path)

    # L003: unhashed wheel and unapproved registry
    ws_reg = _copy_minimal_workspace(tmp_path / "reg")
    l_reg = ws_reg / "uv.lock"
    l_reg.write_text(
        l_reg.read_text(encoding="utf-8")
        + '\n[[package]]\nname = "evil-pkg"\nversion = "1.0.0"\n'
        + 'source = { registry = "https://evil.example/simple" }\n'
        + 'wheels = [{ url = "https://evil.example/evil-1.0.0-py3-none-any.whl" }]\n',
        encoding="utf-8",
    )
    assert "L003" in _codes(gates.check_lock(ws_reg))

    # L007: tracked .whl file
    ws_whl = _copy_minimal_workspace(tmp_path / "whl")
    (ws_whl / "fake.whl").write_bytes(b"PK\x03\x04")
    _git_init_and_add(ws_whl)
    assert "L007" in _codes(gates.check_lock(ws_whl))


def test_lock_sdk_phase_b_valid_and_failures(tmp_path: Path) -> None:
    good_hash = "a" * 64
    wrong_hash = "b" * 64
    sdk_url = (
        "https://github.com/trades-platform/qmt-gateway/releases/download/v0.1.0/qmt_gateway_sdk-0.1.0-py3-none-any.whl"
    )

    def _make_phase_b(
        name: str,
        *,
        wheel_hash: str,
        with_sdist: bool = False,
        cfg_hash: str = good_hash,
        cfg_version: str = "0.1.0",
        url: str = sdk_url,
    ) -> Path:
        ws = _copy_minimal_workspace(tmp_path / name)
        # Update root pyproject.toml
        rp = ws / "pyproject.toml"
        rtxt = rp.read_text(encoding="utf-8")
        rtxt = re.sub(r"required\s*=\s*(?:true|false)", "required = true", rtxt, count=1)
        rtxt = re.sub(r'(?m)^version\s*=\s*"[^"]*"', f'version = "{cfg_version}"', rtxt, count=1)
        rtxt = re.sub(r'(?m)^sha256\s*=\s*"[^"]*"', f'sha256 = "{cfg_hash}"', rtxt, count=1)
        src_line = f'qmt-gateway-sdk = {{ url = "{url}" }}'
        if "[tool.uv.sources]" in rtxt:
            rtxt = re.sub(r"qmt-gateway-sdk\s*=\s*\{[^\n]*\}", src_line, rtxt, count=1)
        else:
            rtxt += f"\n[tool.uv.sources]\n{src_line}\n"
        rp.write_text(rtxt, encoding="utf-8")
        # Update broker pyproject.toml
        bp = ws / "packages" / "qp-broker-qmt" / "pyproject.toml"
        bp.write_text(
            re.sub(
                r"dependencies = \[[^\]]*\]",
                'dependencies = ["qp-contracts", "qmt-gateway-sdk==0.1.0"]',
                bp.read_text(encoding="utf-8"),
                count=1,
            ),
            encoding="utf-8",
        )
        # Update uv.lock: ensure broker depends on SDK and replace/append SDK package block
        lp = ws / "uv.lock"
        lock_txt = lp.read_text(encoding="utf-8")
        lock_txt = re.sub(
            r'\n?\[\[package\]\]\nname = "qmt-gateway-sdk"\n[\s\S]*?(?=\n\[\[package\]\]|\Z)',
            "",
            lock_txt,
        )
        sdist_line = f'sdist = {{ url = "{url}", hash = "sha256:{wheel_hash}" }}\n' if with_sdist else ""
        lock_txt += (
            '\n[[package]]\nname = "qmt-gateway-sdk"\nversion = "0.1.0"\n'
            f'source = {{ url = "{url}" }}\n'
            f"{sdist_line}"
            f'wheels = [{{ url = "{url}", hash = "sha256:{wheel_hash}" }}]\n'
        )
        lp.write_text(lock_txt, encoding="utf-8")
        return ws

    ws_ok = _make_phase_b("phase_b_ok", wheel_hash=good_hash)
    assert gates.check_lock(ws_ok) == []

    ws_bad_hash = _make_phase_b("phase_b_bad_hash", wheel_hash=wrong_hash)
    assert "L014" in _codes(gates.check_lock(ws_bad_hash))

    ws_zero_hash = _make_phase_b("phase_b_zero_hash", wheel_hash="0" * 64, cfg_hash="0" * 64)
    assert "L014" in _codes(gates.check_lock(ws_zero_hash))

    ws_sdist = _make_phase_b("phase_b_sdist", wheel_hash=good_hash, with_sdist=True)
    assert "L013" in _codes(gates.check_lock(ws_sdist))

    ws_bad_ver = _make_phase_b("phase_b_bad_ver", wheel_hash=good_hash, cfg_version="0.2.0")
    assert "L011" in _codes(gates.check_lock(ws_bad_ver))

    ws_bad_url = _make_phase_b(
        "phase_b_bad_url",
        wheel_hash=good_hash,
        url="https://evil.example/releases/qmt_gateway_sdk-0.1.0-py3-none-any.whl",
    )
    assert {"L006", "L012"}.issubset(_codes(gates.check_lock(ws_bad_url)))

    # Member overriding root SDK source (even with marker) must fail L006
    ws_mem_ov = _make_phase_b("phase_b_mem_ov", wheel_hash=good_hash)
    bp = ws_mem_ov / "packages" / "qp-broker-qmt" / "pyproject.toml"
    bad_src = (
        "qp-contracts = { workspace = true }\n"
        'qmt-gateway-sdk = { url = "https://evil.example/a.whl", marker = "sys_platform == \'darwin\'" }'
    )
    bp.write_text(
        bp.read_text(encoding="utf-8").replace("qp-contracts = { workspace = true }", bad_src),
        encoding="utf-8",
    )
    assert "L006" in _codes(gates.check_lock(ws_mem_ov))


# ---------------------------------------------------------------------------
# 7. secrets (ALL secret values constructed at runtime; zero leaked literals)
# ---------------------------------------------------------------------------


def test_secrets_pass_safe_references_and_synthetic_accounts(tmp_path: Path) -> None:
    _write(tmp_path / "tools" / "secret_allowlist.toml", "allow = []\n")
    _write(
        tmp_path / "config.toml",
        'password = "secret://qp/exec/qpx"\n'
        'api_key = "synthetic-test-key-0001"\n'
        'token = "<PLACEHOLDER>"\n'
        'client_secret = "${ENV_REF}"\n'
        'account_id = "SIM-12345678"\n'
        'fund_account = "SYN-99887766"\n'
        'allowed_accounts = ["SIM-12345678", "SYN-87654321"]\n',
    )
    _git_init_and_add(tmp_path)
    assert gates.check_secrets(tmp_path) == []


def test_secrets_fail_cases_and_zero_literal_leakage(tmp_path: Path) -> None:
    _write(tmp_path / "tools" / "secret_allowlist.toml", "allow = []\n")

    pem_header = "-----" + "BEGIN RSA " + "PRIVATE KEY" + "-----"
    gh_tok = "ghp_" + ("Ab12" * 9)
    val_cred = "".join(["SuperReal", "Val998877"])
    acct_num = "600" + "123456"
    acct_num2 = "880" + "654321"
    acct_num3 = "990" + "112233"
    url_pw = "".join(["MyDb", "Pass9988"])
    k_backup = "backup_" + "token"
    scheme = "https" + "://"

    # CRLF + mixed valid secret:// and second plaintext on same line + multiline accounts
    bad_content = (
        f"{pem_header}\r\n"
        f"gh = '{gh_tok}'\r\n"
        f'token = "secret://qp/exec/k"; {k_backup} = "{val_cred}"\r\n'
        f'account_id = "{acct_num}"\r\n'
        f'allowed_accounts = [\r\n  "SIM-111111",\r\n  "{acct_num2}"\r\n]\r\n'
        f"allowed_accounts:\r\n  - SIM-222222\r\n  - {acct_num3}\r\n"
        f"endpoint = '{scheme}ops:{url_pw}@host.example/api'\r\n"
    )
    (tmp_path / "leaks.txt").write_bytes(bad_content.encode("utf-8"))
    (tmp_path / "priv.pem").write_text("dummy\n", encoding="utf-8")
    _git_init_and_add(tmp_path)

    findings = gates.check_secrets(tmp_path)
    codes = _codes(findings)
    assert {"F001", "S001", "S002", "S006", "S009", "A001", "A002"}.issubset(codes)
    assert sum(1 for f in findings if f.code == "A002") == 2

    # Zero secret literals may ever appear in finding messages.
    joined_msgs = "\n".join(f.message for f in findings)
    for secret_val in (pem_header, gh_tok, val_cred, acct_num, acct_num2, acct_num3, url_pw):
        assert secret_val not in joined_msgs


def test_secrets_allowlist_active_and_stale(tmp_path: Path) -> None:
    acct_line = 'account_id = "' + "777" + "888999" + '"'
    _write(tmp_path / "sample.toml", acct_line + "\n")
    digest = hashlib.sha256(acct_line.strip().encode("utf-8")).hexdigest()
    _write(
        tmp_path / "tools" / "secret_allowlist.toml",
        f'[[allow]]\npath = "sample.toml"\nrule = "A001"\nline_sha256 = "{digest}"\nreason = "test"\n',
    )
    _git_init_and_add(tmp_path)
    assert gates.check_secrets(tmp_path) == []

    # Remove offending line -> allowlist entry becomes stale (S099)
    _write(tmp_path / "sample.toml", 'account_id = "SIM-123456"\n')
    assert "S099" in _codes(gates.check_secrets(tmp_path))


# ---------------------------------------------------------------------------
# 8. drift
# ---------------------------------------------------------------------------


def test_drift_pass_and_fail_cases(tmp_path: Path) -> None:
    # Empty config, no schemas/ or golden/ -> PASS
    _write(tmp_path / "pyproject.toml", "[tool.qp-gates.drift]\ngenerators = []\n")
    assert gates.check_drift(tmp_path) == []

    # Unowned file under schemas/ -> D002 (README.md exempted)
    _write(tmp_path / "schemas" / "README.md", "# schemas\n")
    assert gates.check_drift(tmp_path) == []
    _write(tmp_path / "schemas" / "stray.json", "{}\n")
    assert "D002" in _codes(gates.check_drift(tmp_path))
    (tmp_path / "schemas" / "stray.json").unlink()

    # Deterministic generator matching repo -> PASS
    _write(
        tmp_path / "tools" / "gen_ok.py",
        "import argparse\n"
        "from pathlib import Path\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--out-dir', required=True)\n"
        "out = Path(p.parse_args().out_dir) / 'schemas' / 'a.json'\n"
        "out.parent.mkdir(parents=True, exist_ok=True)\n"
        "out.write_text('{\"v\": 1}\\n', encoding='utf-8', newline='\\n')\n",
    )
    _write(
        tmp_path / "pyproject.toml",
        '[[tool.qp-gates.drift.generators]]\nid = "ok"\nargv = ["tools/gen_ok.py"]\noutputs = ["schemas/a.json"]\n',
    )
    _write(tmp_path / "schemas" / "a.json", '{"v": 1}\n')
    assert gates.check_drift(tmp_path) == []

    # Byte drift -> D004
    _write(tmp_path / "schemas" / "a.json", '{"v": 2}\n')
    assert "D004" in _codes(gates.check_drift(tmp_path))

    # Missing output -> D001
    (tmp_path / "schemas" / "a.json").unlink()
    assert "D001" in _codes(gates.check_drift(tmp_path))

    # Non-deterministic generator -> D005
    _write(
        tmp_path / "tools" / "gen_nondet.py",
        "import argparse, time\n"
        "from pathlib import Path\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--out-dir', required=True)\n"
        "out = Path(p.parse_args().out_dir) / 'schemas' / 'a.json'\n"
        "out.parent.mkdir(parents=True, exist_ok=True)\n"
        "out.write_text(str(time.time_ns()), encoding='utf-8')\n",
    )
    _write(
        tmp_path / "pyproject.toml",
        '[[tool.qp-gates.drift.generators]]\nid = "nd"\nargv = ["tools/gen_nondet.py"]\noutputs = ["schemas/a.json"]\n',
    )
    _write(tmp_path / "schemas" / "a.json", "0")
    assert "D005" in _codes(gates.check_drift(tmp_path))

    # Generator non-zero exit -> D006
    _write(tmp_path / "tools" / "gen_fail.py", "import sys; sys.exit(3)\n")
    _write(
        tmp_path / "pyproject.toml",
        '[[tool.qp-gates.drift.generators]]\nid = "fail"\nargv = ["tools/gen_fail.py"]\noutputs = ["schemas/a.json"]\n',
    )
    assert "D006" in _codes(gates.check_drift(tmp_path))
