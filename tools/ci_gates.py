"""G1 supplementary CI gates for quant-platform (stdlib-only).

Must remain strictly standard-library only so M0-05's `web-boundary` check
can run inside an isolated `venv-web` without dev dependencies:
    python -I tools/ci_gates.py --check web-boundary
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

CORE_PACKAGES: frozenset[str] = frozenset(
    {
        "qp-contracts",
        "qp-exec",
        "qp-broker-qmt",
        "qp-broker-sim",
        "qp-data",
        "qp-monitor",
        "qp-strategies",
        "qp-cli",
        "qp-web",
    }
)

CORE_ROOT_MODULES: frozenset[str] = frozenset(p.replace("-", "_") for p in CORE_PACKAGES)

WEB_ALLOWED_CONTRACTS_SUBMODULES: frozenset[str] = frozenset({"ctl", "wire", "model", "ids", "enums", "money"})
WEB_CONTRACT_NAMES: frozenset[str] = frozenset(
    {
        "R8-web-contracts-boundary",
        "R9-web-entry-isolated",
        "R9b-no-web-framework-in-core",
    }
)

# Hook for M0-03 if architect decides to deny specific stdlib modules in qp_contracts.
CONTRACTS_STDLIB_DENY: frozenset[str] = frozenset()

# Hook for AD-01 if mypy needs ignore_missing_imports for a specific module.
MYPY_MISSING_IMPORTS_ALLOW: frozenset[str] = frozenset()

# Hook for DATA-01 once verified external data-source token formats exist.
DATA_SOURCE_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = ()

SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
SHA256_LOCK_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
PEP503_RE = re.compile(r"[-_.]+")
REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")
HATCHLING_PIN_RE = re.compile(r"^hatchling==\d+\.\d+\.\d+(?:[A-Za-z0-9._+-]*)?$")
SDK_PIN_RE = re.compile(r"^qmt-gateway-sdk==([0-9A-Za-z._+-]+)$")
DRIVE_LETTER_RE = re.compile(r"(?:^|[\\/])[A-Za-z]:[\\/]")

EXPECTED_BANNED_API: frozenset[str] = frozenset(
    {
        # wall clock / sleep
        "time.time",
        "time.time_ns",
        "time.monotonic",
        "time.monotonic_ns",
        "time.perf_counter",
        "time.perf_counter_ns",
        "time.sleep",
        "time.localtime",
        "time.gmtime",
        "datetime.datetime.now",
        "datetime.datetime.utcnow",
        "datetime.datetime.today",
        "datetime.date.today",
        # randomness
        "random",
        "numpy.random",
        # environment / process
        "os.environ",
        "os.getenv",
        "os.putenv",
        "os.system",
        "os.popen",
        "os.fork",
        "os.kill",
        "subprocess",
        "multiprocessing",
        "threading",
        "concurrent.futures",
        "signal",
        "ctypes",
        # network / IPC
        "socket",
        "ssl",
        "http",
        "urllib",
        "asyncio.open_connection",
        "asyncio.open_unix_connection",
        "asyncio.start_server",
        "asyncio.create_subprocess_exec",
        "asyncio.create_subprocess_shell",
        "zmq",
        "qmt_gateway",
        # persistence / deserialisation
        "sqlite3",
        "shelve",
        "pickle",
        "marshal",
        # dynamic import
        "importlib.import_module",
        "importlib.util",
        "builtins.__import__",
    }
)

PROTECTED_RUFF_PREFIXES: tuple[str, ...] = ("S", "TID", "T20")
REQUIRED_ROOT_RUFF_SELECT: frozenset[str] = frozenset({"E", "F", "W", "I", "B", "UP", "S", "TID", "T20"})
ALLOWED_STRATEGIES_MYPY_RELAX: frozenset[str] = frozenset(
    {
        "disallow_untyped_defs",
        "disallow_incomplete_defs",
        "disallow_untyped_calls",
        "disallow_untyped_decorators",
        "disallow_any_generics",
        "warn_return_any",
    }
)

APPROVED_BINARY_EXTS: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".ico",
        ".webp",
        ".pdf",
        ".woff",
        ".woff2",
        ".ttf",
        ".bin",
        ".msgpack",
    }
)
FORBIDDEN_NATIVE_EXTS: frozenset[str] = frozenset({".so", ".pyd", ".dll", ".dylib", ".exe"})
MAX_TEXT_FILE_BYTES = 2 * 1024 * 1024

EXPECTED_CONTRACTS: tuple[dict[str, Any], ...] = (
    {
        "name": "R1-hexagonal-layers",
        "type": "layers",
        "layers": [
            "qp_cli",
            "qp_exec | qp_broker_qmt | qp_broker_sim | qp_data | qp_monitor | qp_strategies | qp_web",
            "qp_contracts",
        ],
    },
    {
        "name": "R2-only-broker-qmt-imports-sdk",
        "type": "forbidden",
        "source_modules": [
            "qp_contracts",
            "qp_exec",
            "qp_broker_sim",
            "qp_data",
            "qp_monitor",
            "qp_strategies",
            "qp_cli",
            "qp_web",
        ],
        "forbidden_modules": ["qmt_gateway"],
        "allow_indirect_imports": True,
    },
    {
        "name": "R3-contracts-pure",
        "type": "forbidden",
        "source_modules": ["qp_contracts"],
        "forbidden_modules": [
            "numpy",
            "pandas",
            "polars",
            "pyarrow",
            "duckdb",
            "torch",
            "zmq",
            "yaml",
            "pydantic",
            "fastapi",
            "starlette",
            "uvicorn",
            "requests",
            "httpx",
            "aiohttp",
            "websockets",
        ],
    },
    {
        "name": "R4-exec-lean-deterministic",
        "type": "forbidden",
        "source_modules": ["qp_exec"],
        "forbidden_modules": [
            "numpy",
            "pandas",
            "polars",
            "pyarrow",
            "duckdb",
            "torch",
            "zmq",
            "yaml",
            "starlette",
            "uvicorn",
            "requests",
            "httpx",
            "aiohttp",
            "websockets",
        ],
    },
    {
        "name": "R5-strategies-sandbox",
        "type": "forbidden",
        "source_modules": ["qp_strategies"],
        "forbidden_modules": [
            "zmq",
            "requests",
            "httpx",
            "aiohttp",
            "websockets",
            "grpc",
            "pyarrow",
            "duckdb",
            "sqlalchemy",
        ],
    },
    {
        "name": "R6-light-strategy-host",
        "type": "forbidden",
        "source_modules": ["qp_cli.host", "qp_data.client"],
        "forbidden_modules": [
            "qp_exec",
            "qp_broker_qmt",
            "qp_broker_sim",
            "qp_monitor",
            "qp_web",
            "qp_data.service",
            "qp_data.store",
            "qp_data.sources",
            "pyarrow",
            "duckdb",
        ],
    },
    {
        "name": "R7-exec-internal-layers",
        "type": "layers",
        "layers": [
            "qp_exec.app",
            "qp_exec.link | qp_exec.ctl",
            "qp_exec.router",
            "qp_exec.actor",
            "qp_exec.algo | qp_exec.reserve | qp_exec.ledger | qp_exec.risk | qp_exec.ref",
            "qp_exec.journal",
        ],
    },
    {
        "name": "R8-web-contracts-boundary",
        "type": "forbidden",
        "source_modules": ["qp_web"],
        "forbidden_modules": [
            "qmt_gateway",
            "zmq",
            "sqlite3",
            "qp_contracts.ports",
            "qp_contracts.link",
        ],
    },
    {
        "name": "R9-web-entry-isolated",
        "type": "forbidden",
        "source_modules": ["qp_web"],
        "forbidden_modules": [
            "qp_cli",
            "qmt_gateway",
            "qp_broker_qmt",
            "qp_broker_sim",
            "qp_exec",
            "qp_data",
            "qp_monitor",
            "qp_strategies",
        ],
    },
    {
        "name": "R9b-no-web-framework-in-core",
        "type": "forbidden",
        "source_modules": [
            "qp_contracts",
            "qp_exec",
            "qp_broker_qmt",
            "qp_broker_sim",
            "qp_data",
            "qp_monitor",
            "qp_strategies",
            "qp_cli",
        ],
        "forbidden_modules": [
            "qp_web",
            "starlette",
            "uvicorn",
            "h11",
            "anyio",
        ],
    },
)


class GateInternalError(RuntimeError):
    """Raised on internal/usage errors (exit code 2)."""


@dataclass(frozen=True, slots=True)
class Finding:
    path: str
    line: int
    code: str
    message: str


Check = Callable[[Path], list[Finding]]


def _norm_dist(name: str) -> str:
    return PEP503_RE.sub("-", name).lower()


def _parse_req_name(spec: str) -> str:
    match = REQ_NAME_RE.match(spec)
    if not match:
        return ""
    return _norm_dist(match.group(1))


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
        data = tomllib.loads(raw)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise GateInternalError(f"failed to parse TOML {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise GateInternalError(f"TOML root is not a table: {path}")
    return data


def _rel_posix(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _git_files(root: Path) -> list[str]:
    git_exe = shutil.which("git")
    if git_exe is None:
        raise GateInternalError("git executable not found on PATH")
    try:
        proc = subprocess.run(  # noqa: S603
            [git_exe, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise GateInternalError(f"git is unavailable: {exc}") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise GateInternalError(f"git ls-files failed (rc={proc.returncode}): {err}")
    entries = [p for p in proc.stdout.decode("utf-8").split("\x00") if p]
    return sorted(set(entries))


def _is_within_root(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _sdk_config(root_toml: dict[str, Any]) -> dict[str, Any]:
    tool = root_toml.get("tool", {})
    if not isinstance(tool, dict):
        return {}
    gates = tool.get("qp-gates", {})
    if not isinstance(gates, dict):
        return {}
    sdk = gates.get("sdk", {})
    return sdk if isinstance(sdk, dict) else {}


def _is_truthy_il_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return False


def _is_falsy_il_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return not value
    if isinstance(value, str):
        return value.strip().lower() == "false"
    return False


def _validate_https_url(url: str) -> str | None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.netloc:
        return "must be an https:// URL"
    if parsed.username is not None or parsed.password is not None:
        return "must not contain embedded credentials"
    if parsed.query or parsed.fragment:
        return "must not contain query string or fragment"
    return None


def _norm_url(url: str) -> str:
    return url.rstrip("/")


def _package_dirs(root: Path) -> list[Path]:
    packages_dir = root / "packages"
    if not packages_dir.is_dir():
        return []
    return sorted(p for p in packages_dir.iterdir() if p.is_dir() and not p.name.startswith("."))


# ---------------------------------------------------------------------------
# 1. meta — Distribution metadata boundaries (doc/01 §1.2 / §4.1)
# ---------------------------------------------------------------------------


def _expected_deps_for(pkg_name: str, *, sdk_required: bool) -> set[str]:
    if pkg_name == "qp-contracts":
        return {"msgspec"}
    if pkg_name == "qp-cli":
        return {"qp-contracts", "qp-exec", "qp-broker-qmt", "qp-broker-sim", "qp-data", "qp-monitor"}
    if pkg_name == "qp-broker-qmt":
        return {"qp-contracts", "qmt-gateway-sdk"} if sdk_required else {"qp-contracts"}
    if pkg_name in {"qp-exec", "qp-broker-sim", "qp-data", "qp-monitor", "qp-strategies", "qp-web"}:
        return {"qp-contracts"}
    return set()


def _check_member_extras(
    pkg_name: str,
    rel_toml: str,
    opt_deps: dict[str, Any],
    findings: list[Finding],
) -> None:
    for extra_name, raw_reqs in opt_deps.items():
        if not isinstance(raw_reqs, list):
            findings.append(Finding(rel_toml, 1, "M004", f"extra '{extra_name}' must be a list"))
            continue
        dep_names: set[str] = set()
        for spec in raw_reqs:
            if not isinstance(spec, str):
                continue
            dname = _parse_req_name(spec)
            dep_names.add(dname)
            if dname == "qmt-gateway":
                findings.append(
                    Finding(rel_toml, 1, "M005", f"forbidden server dep 'qmt-gateway' in extra '{extra_name}'")
                )
            if dname == "qmt-gateway-sdk" and pkg_name != "qp-broker-qmt":
                findings.append(Finding(rel_toml, 1, "M005", f"forbidden SDK dep in extra '{extra_name}'"))
            if pkg_name == "qp-cli" and dname in {"qp-strategies", "qp-web"}:
                findings.append(Finding(rel_toml, 1, "M005", f"qp-cli must not depend on {dname}"))

        if pkg_name in {"qp-contracts", "qp-exec", "qp-broker-sim", "qp-monitor", "qp-cli"}:
            findings.append(Finding(rel_toml, 1, "M004", f"{pkg_name} must not declare extra '{extra_name}'"))
        elif pkg_name == "qp-broker-qmt":
            if extra_name != "split" or not dep_names.issubset({"pyzmq"}):
                findings.append(Finding(rel_toml, 1, "M004", f"disallowed extra '{extra_name}' on qp-broker-qmt"))
        elif pkg_name == "qp-data":
            if extra_name == "service":
                if not dep_names.issubset({"pyzmq"}):
                    findings.append(Finding(rel_toml, 1, "M004", "qp-data.service extra may only contain pyzmq"))
            elif extra_name == "store":
                if not dep_names.issubset({"pyarrow", "duckdb"}):
                    findings.append(Finding(rel_toml, 1, "M004", "qp-data.store extra may only contain pyarrow/duckdb"))
            else:
                for dname in sorted(dep_names):
                    if dname.startswith("qmt-gateway") or dname.startswith("qp-"):
                        findings.append(Finding(rel_toml, 1, "M004", f"qp-data extra '{extra_name}' forbids '{dname}'"))
        elif pkg_name == "qp-strategies":
            if not dep_names.issubset({"numpy", "polars"}):
                findings.append(
                    Finding(rel_toml, 1, "M004", f"qp-strategies extra '{extra_name}' allows only numpy/polars")
                )
        elif pkg_name == "qp-web":
            if extra_name != "server":
                findings.append(Finding(rel_toml, 1, "M004", f"qp-web only allows extra 'server', got '{extra_name}'"))
            for spec in raw_reqs:
                if isinstance(spec, str) and _parse_req_name(spec) == "uvicorn" and "[" in spec:
                    findings.append(
                        Finding(
                            rel_toml, 1, "M004", "qp-web.server must use pure uvicorn without extras (no [standard])"
                        )
                    )
            for dname in sorted(dep_names):
                if dname.startswith("qmt-gateway") or dname.startswith("qp-") or dname in {"pyzmq", "zmq"}:
                    findings.append(Finding(rel_toml, 1, "M004", f"qp-web.server extra forbids '{dname}'"))


def check_meta(root: Path) -> list[Finding]:
    findings: list[Finding] = []
    root_toml_path = root / "pyproject.toml"
    root_toml = _load_toml(root_toml_path)
    sdk_cfg = _sdk_config(root_toml)
    sdk_required = sdk_cfg.get("required") is True

    if "project" in root_toml:
        findings.append(
            Finding("pyproject.toml", 1, "M001", "workspace root pyproject.toml must be virtual (no [project])")
        )

    # Check root dependency-groups do not pull in qmt-gateway or qmt-gateway-sdk.
    dep_groups = root_toml.get("dependency-groups", {})
    if isinstance(dep_groups, dict):
        for grp_name, items in dep_groups.items():
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, str):
                    dname = _parse_req_name(item)
                    if dname == "qmt-gateway":
                        findings.append(
                            Finding(
                                "pyproject.toml", 1, "M005", f"forbidden server dep 'qmt-gateway' in group '{grp_name}'"
                            )
                        )
                    elif dname == "qmt-gateway-sdk":
                        findings.append(
                            Finding(
                                "pyproject.toml", 1, "M005", f"SDK must not be in root dependency group '{grp_name}'"
                            )
                        )

    # Check uv.lock requires-python.
    lock_path = root / "uv.lock"
    if lock_path.is_file():
        lock_data = _load_toml(lock_path)
        lock_req_py = lock_data.get("requires-python", "")
        if not isinstance(lock_req_py, str) or re.sub(r"\s+", "", lock_req_py) != ">=3.11,<3.13":
            findings.append(
                Finding("uv.lock", 1, "M002", f"uv.lock requires-python must be '>=3.11, <3.13', got {lock_req_py!r}")
            )
    else:
        findings.append(Finding("uv.lock", 1, "M002", "uv.lock is missing"))

    pkg_dirs = _package_dirs(root)
    found_names = {p.name for p in pkg_dirs}
    for req_pkg in sorted(CORE_PACKAGES - found_names):
        findings.append(Finding(f"packages/{req_pkg}", 1, "M001", f"missing required core package '{req_pkg}'"))

    allowed_pkg_names = set(CORE_PACKAGES)
    for pkg_dir in pkg_dirs:
        pkg_name = pkg_dir.name
        toml_path = pkg_dir / "pyproject.toml"
        rel_toml = f"packages/{pkg_name}/pyproject.toml"
        if not toml_path.is_file():
            findings.append(Finding(rel_toml, 1, "M001", "missing package pyproject.toml"))
            continue
        if pkg_name not in allowed_pkg_names:
            findings.append(Finding(rel_toml, 1, "M001", f"unexpected workspace package '{pkg_name}'"))
            continue

        data = _load_toml(toml_path)
        project = data.get("project", {})
        if not isinstance(project, dict):
            findings.append(Finding(rel_toml, 1, "M001", "missing [project] table"))
            continue

        # M001: name & package files
        if project.get("name") != pkg_name:
            findings.append(
                Finding(rel_toml, 1, "M001", f"project.name {project.get('name')!r} != directory name {pkg_name!r}")
            )
        mod_name = pkg_name.replace("-", "_")
        init_file = pkg_dir / "src" / mod_name / "__init__.py"
        py_typed = pkg_dir / "src" / mod_name / "py.typed"
        if not init_file.is_file():
            findings.append(
                Finding(f"packages/{pkg_name}/src/{mod_name}/__init__.py", 1, "M001", "missing __init__.py")
            )
        if not py_typed.is_file():
            findings.append(Finding(f"packages/{pkg_name}/src/{mod_name}/py.typed", 1, "M001", "missing py.typed"))

        # M002: requires-python
        req_py = project.get("requires-python", "")
        if not isinstance(req_py, str) or re.sub(r"\s+", "", req_py) != ">=3.11,<3.13":
            findings.append(
                Finding(rel_toml, 1, "M002", f"requires-python must normalize to '>=3.11,<3.13', got {req_py!r}")
            )

        # M003 / M005 / M006: runtime dependencies
        raw_deps = project.get("dependencies", [])
        if not isinstance(raw_deps, list):
            findings.append(Finding(rel_toml, 1, "M003", "project.dependencies must be a list"))
            raw_deps = []
        seen_deps: set[str] = set()
        for spec in raw_deps:
            if not isinstance(spec, str):
                findings.append(Finding(rel_toml, 1, "M003", "dependency entry must be a string"))
                continue
            if "@" in spec:
                findings.append(
                    Finding(rel_toml, 1, "M003", f"direct reference URL forbidden in dependencies: {spec!r}")
                )
            dname = _parse_req_name(spec)
            if not dname:
                findings.append(Finding(rel_toml, 1, "M003", f"unparseable dependency specification: {spec!r}"))
                continue
            if dname in seen_deps:
                findings.append(Finding(rel_toml, 1, "M003", f"duplicate dependency '{dname}'"))
            seen_deps.add(dname)

            if dname == "qmt-gateway":
                findings.append(Finding(rel_toml, 1, "M005", "forbidden Gateway server dependency 'qmt-gateway'"))
            elif dname == "qmt-gateway-sdk":
                if pkg_name != "qp-broker-qmt":
                    findings.append(Finding(rel_toml, 1, "M005", "only qp-broker-qmt may depend on qmt-gateway-sdk"))
                else:
                    compact = re.sub(r"\s+", "", spec)
                    if ";" in spec or not SDK_PIN_RE.match(compact):
                        findings.append(
                            Finding(
                                rel_toml,
                                1,
                                "M006",
                                "qmt-gateway-sdk dependency must be unconditional exact pin 'qmt-gateway-sdk==X.Y.Z'",
                            )
                        )
            elif pkg_name == "qp-cli" and dname in {"qp-strategies", "qp-web"}:
                findings.append(Finding(rel_toml, 1, "M005", f"qp-cli must not depend on {dname}"))

        expected = _expected_deps_for(pkg_name, sdk_required=sdk_required)
        allowed_sets = [expected]
        if pkg_name == "qp-broker-qmt" and not sdk_required:
            allowed_sets.append(expected | {"qmt-gateway-sdk"})
        if seen_deps not in allowed_sets:
            findings.append(
                Finding(
                    rel_toml,
                    1,
                    "M003",
                    f"dependencies {sorted(seen_deps)} != expected {sorted(expected)}",
                )
            )

        # M004: extras whitelist
        opt_deps = project.get("optional-dependencies", {})
        if isinstance(opt_deps, dict) and opt_deps:
            _check_member_extras(pkg_name, rel_toml, opt_deps, findings)
        elif opt_deps:
            findings.append(Finding(rel_toml, 1, "M004", "optional-dependencies must be a table"))

        # M007: member [tool.uv.sources]
        member_sources = data.get("tool", {}).get("uv", {}).get("sources", {})
        if isinstance(member_sources, dict):
            for src_key, src_val in member_sources.items():
                norm_key = _norm_dist(src_key)
                if not norm_key.startswith("qp-") or src_val != {"workspace": True}:
                    findings.append(
                        Finding(
                            rel_toml,
                            1,
                            "M007",
                            f"member [tool.uv.sources] only allows 'qp-* = {{ workspace = true }}', got '{src_key}'",
                        )
                    )
        elif member_sources:
            findings.append(Finding(rel_toml, 1, "M007", "member [tool.uv.sources] must be a table"))

        # M008: build-system.requires exact hatchling pin
        build_sys = data.get("build-system", {})
        build_reqs = build_sys.get("requires", []) if isinstance(build_sys, dict) else []
        if (
            not isinstance(build_reqs, list)
            or len(build_reqs) != 1
            or not isinstance(build_reqs[0], str)
            or not HATCHLING_PIN_RE.match(build_reqs[0])
        ):
            findings.append(
                Finding(
                    rel_toml, 1, "M008", f"build-system.requires must be exact ['hatchling==x.y.z'], got {build_reqs!r}"
                )
            )
        if not isinstance(build_sys, dict) or build_sys.get("build-backend") != "hatchling.build":
            findings.append(Finding(rel_toml, 1, "M008", "build-system.build-backend must be 'hatchling.build'"))

    return findings


# ---------------------------------------------------------------------------
# 2. policy — Gate configuration anti-weakening
# ---------------------------------------------------------------------------


def _parse_layer_set(layer: str) -> set[str] | None:
    if "(" in layer or ")" in layer or ":" in layer:
        return None
    parts = [p.strip() for p in layer.split("|")]
    if not parts or any(not p for p in parts):
        return None
    return set(parts)


def _rule_touches_protected(code: str) -> bool:
    upper = code.strip().upper()
    if upper == "ALL":
        return True
    return any(upper == p or upper.startswith(p) or p.startswith(upper) for p in PROTECTED_RUFF_PREFIXES)


def _pattern_matches_strategies(pattern: str) -> bool:
    norm = pattern.replace("\\", "/").strip()
    if not norm:
        return False
    probes = (
        "packages/qp-strategies/src/qp_strategies/sample.py",
        "packages/qp-strategies/src/qp_strategies/__init__.py",
        "src/qp_strategies/sample.py",
        "qp_strategies/sample.py",
    )
    for probe in probes:
        if PurePosixPath(probe).match(norm):
            return True
    if "qp-strategies" in norm or "qp_strategies" in norm or norm in {"*", "**", "**/*.py", "packages/**"}:
        return True
    return False


def check_policy(root: Path) -> list[Finding]:
    findings: list[Finding] = []
    root_toml = _load_toml(root / "pyproject.toml")
    tool = root_toml.get("tool", {})
    if not isinstance(tool, dict):
        return [Finding("pyproject.toml", 1, "P001", "missing [tool] section")]

    # P001: import-linter root settings (all 9 packages mandatory)
    il = tool.get("importlinter", {})
    if not isinstance(il, dict):
        findings.append(Finding("pyproject.toml", 1, "P001", "missing [tool.importlinter]"))
    else:
        expected_roots = set(CORE_ROOT_MODULES)
        actual_roots = set(il.get("root_packages", [])) if isinstance(il.get("root_packages"), list) else set()
        if actual_roots != expected_roots:
            findings.append(
                Finding(
                    "pyproject.toml",
                    1,
                    "P001",
                    f"importlinter.root_packages {sorted(actual_roots)} != expected {sorted(expected_roots)}",
                )
            )
        if il.get("include_external_packages") is not True:
            findings.append(Finding("pyproject.toml", 1, "P001", "importlinter.include_external_packages must be true"))
        if il.get("exclude_type_checking_imports") is not False:
            findings.append(
                Finding("pyproject.toml", 1, "P001", "importlinter.exclude_type_checking_imports must be false")
            )

        # P002 / P003: contracts (R1-R9 + R9b)
        raw_contracts = il.get("contracts", [])
        if not isinstance(raw_contracts, list):
            findings.append(Finding("pyproject.toml", 1, "P002", "importlinter.contracts must be a list"))
            raw_contracts = []
        by_name: dict[str, dict[str, Any]] = {}
        for c in raw_contracts:
            if not isinstance(c, dict) or not isinstance(c.get("name"), str):
                findings.append(Finding("pyproject.toml", 1, "P002", "malformed import-linter contract entry"))
                continue
            cname = c["name"]
            if cname in by_name:
                findings.append(Finding("pyproject.toml", 1, "P002", f"duplicate contract name '{cname}'"))
            by_name[cname] = c
            if cname != "R2-only-broker-qmt-imports-sdk" and _is_truthy_il_bool(c.get("allow_indirect_imports")):
                code = "P003" if cname in WEB_CONTRACT_NAMES else "P002"
                findings.append(
                    Finding("pyproject.toml", 1, code, f"contract '{cname}' must not set allow_indirect_imports=true")
                )
            if "as_packages" in c and _is_falsy_il_bool(c.get("as_packages")):
                findings.append(
                    Finding("pyproject.toml", 1, "P002", f"contract '{cname}' must not set as_packages=false")
                )

        for exp in EXPECTED_CONTRACTS:
            ename = exp["name"]
            code = "P003" if ename in WEB_CONTRACT_NAMES else "P002"
            actual = by_name.get(ename)
            if actual is None:
                findings.append(Finding("pyproject.toml", 1, code, f"missing required contract '{ename}'"))
                continue
            if actual.get("type") != exp["type"]:
                findings.append(Finding("pyproject.toml", 1, code, f"contract '{ename}' type must be '{exp['type']}'"))
                continue
            if exp["type"] == "layers":
                actual_layers = actual.get("layers", [])
                exp_layers = exp["layers"]
                if not isinstance(actual_layers, list) or len(actual_layers) != len(exp_layers):
                    findings.append(Finding("pyproject.toml", 1, code, f"contract '{ename}' layers count mismatch"))
                else:
                    for idx, (al, el) in enumerate(zip(actual_layers, exp_layers, strict=True)):
                        aset = _parse_layer_set(al) if isinstance(al, str) else None
                        eset = _parse_layer_set(el)
                        if aset is None or aset != eset:
                            findings.append(
                                Finding(
                                    "pyproject.toml",
                                    1,
                                    code,
                                    f"contract '{ename}' layer[{idx}] mismatch (or forbidden optional/colon syntax)",
                                )
                            )
            elif exp["type"] == "forbidden":
                asrc = (
                    set(actual.get("source_modules", [])) if isinstance(actual.get("source_modules"), list) else set()
                )
                esrc = set(exp["source_modules"])
                if asrc != esrc:
                    findings.append(
                        Finding(
                            "pyproject.toml",
                            1,
                            code,
                            f"contract '{ename}' source_modules {sorted(asrc)} != {sorted(esrc)}",
                        )
                    )
                afbd = (
                    set(actual.get("forbidden_modules", []))
                    if isinstance(actual.get("forbidden_modules"), list)
                    else set()
                )
                efbd = set(exp["forbidden_modules"])
                if not efbd.issubset(afbd):
                    findings.append(
                        Finding(
                            "pyproject.toml",
                            1,
                            code,
                            f"contract '{ename}' missing forbidden_modules: {sorted(efbd - afbd)}",
                        )
                    )
                if exp.get("allow_indirect_imports") is True:
                    if not _is_truthy_il_bool(actual.get("allow_indirect_imports")):
                        findings.append(
                            Finding(
                                "pyproject.toml",
                                1,
                                "P002",
                                f"contract '{ename}' must set allow_indirect_imports='True'",
                            )
                        )

    # P004: root ruff settings
    ruff_root = tool.get("ruff", {})
    ruff_lint = ruff_root.get("lint", {}) if isinstance(ruff_root, dict) else {}
    if not isinstance(ruff_lint, dict):
        findings.append(Finding("pyproject.toml", 1, "P004", "missing [tool.ruff.lint]"))
    else:
        select = set(ruff_lint.get("select", [])) if isinstance(ruff_lint.get("select"), list) else set()
        if not REQUIRED_ROOT_RUFF_SELECT.issubset(select):
            findings.append(
                Finding(
                    "pyproject.toml",
                    1,
                    "P004",
                    f"root ruff lint.select missing {sorted(REQUIRED_ROOT_RUFF_SELECT - select)}",
                )
            )
        for ign_key in ("ignore", "extend-ignore"):
            raw_ign = ruff_lint.get(ign_key, [])
            if isinstance(raw_ign, list):
                for item in raw_ign:
                    if isinstance(item, str) and _rule_touches_protected(item):
                        findings.append(
                            Finding("pyproject.toml", 1, "P004", f"root ruff {ign_key} must not suppress '{item}'")
                        )
        for pfi_key in ("per-file-ignores", "extend-per-file-ignores"):
            raw_pfi = ruff_lint.get(pfi_key, {})
            if isinstance(raw_pfi, dict):
                for pat in raw_pfi:
                    if isinstance(pat, str) and _pattern_matches_strategies(pat):
                        findings.append(
                            Finding(
                                "pyproject.toml",
                                1,
                                "P004",
                                f"root ruff {pfi_key} pattern '{pat}' must not cover qp-strategies",
                            )
                        )

    # P005: packages/qp-strategies/ruff.toml
    strat_dir = root / "packages" / "qp-strategies"
    strat_ruff_path = strat_dir / "ruff.toml"
    rel_strat_ruff = "packages/qp-strategies/ruff.toml"
    if not strat_ruff_path.is_file():
        findings.append(Finding(rel_strat_ruff, 1, "P005", "missing packages/qp-strategies/ruff.toml"))
    else:
        sr = _load_toml(strat_ruff_path)
        if sr.get("extend") != "../../pyproject.toml":
            findings.append(Finding(rel_strat_ruff, 1, "P005", "extend must equal '../../pyproject.toml'"))
        s_lint = sr.get("lint", {})
        if not isinstance(s_lint, dict):
            findings.append(Finding(rel_strat_ruff, 1, "P005", "missing [lint] table"))
        else:
            ext_sel = set(s_lint.get("extend-select", [])) if isinstance(s_lint.get("extend-select"), list) else set()
            sel = set(s_lint.get("select", [])) if isinstance(s_lint.get("select"), list) else set()
            combined_sel = ext_sel | sel
            if not {"TID251", "S"}.issubset(combined_sel):
                findings.append(Finding(rel_strat_ruff, 1, "P005", "must select both TID251 and S"))
            for forbidden_key in ("ignore", "extend-ignore", "per-file-ignores", "extend-per-file-ignores"):
                if forbidden_key in s_lint or forbidden_key in sr:
                    findings.append(
                        Finding(rel_strat_ruff, 1, "P005", f"'{forbidden_key}' is forbidden in qp-strategies/ruff.toml")
                    )
            tidy = s_lint.get("flake8-tidy-imports", {})
            banned = tidy.get("banned-api", {}) if isinstance(tidy, dict) else {}
            actual_banned = set(banned.keys()) if isinstance(banned, dict) else set()
            if actual_banned != EXPECTED_BANNED_API:
                missing = sorted(EXPECTED_BANNED_API - actual_banned)
                extra = sorted(actual_banned - EXPECTED_BANNED_API)
                findings.append(
                    Finding(
                        rel_strat_ruff,
                        1,
                        "P005",
                        f"banned-api mismatch (missing={missing}, extra={extra})",
                    )
                )

    if strat_dir.is_dir():
        for extra_cfg in sorted(strat_dir.rglob("*")):
            if extra_cfg.is_file() and extra_cfg.name in {"ruff.toml", ".ruff.toml"} and extra_cfg != strat_ruff_path:
                findings.append(
                    Finding(
                        _rel_posix(extra_cfg, root),
                        1,
                        "P005",
                        "extra ruff config file forbidden inside qp-strategies subtree",
                    )
                )
        strat_pyproject = strat_dir / "pyproject.toml"
        if strat_pyproject.is_file():
            sp = _load_toml(strat_pyproject)
            if isinstance(sp.get("tool"), dict) and "ruff" in sp["tool"]:
                findings.append(
                    Finding(
                        "packages/qp-strategies/pyproject.toml",
                        1,
                        "P005",
                        "packages/qp-strategies/pyproject.toml must not define [tool.ruff]",
                    )
                )

    # P006: qp-contracts and qp-exec ruff.toml
    for pkg in ("qp-contracts", "qp-exec"):
        cfg_path = root / "packages" / pkg / "ruff.toml"
        rel_cfg = f"packages/{pkg}/ruff.toml"
        if not cfg_path.is_file():
            findings.append(Finding(rel_cfg, 1, "P006", f"missing {rel_cfg}"))
            continue
        rc = _load_toml(cfg_path)
        if rc.get("extend") != "../../pyproject.toml":
            findings.append(Finding(rel_cfg, 1, "P006", "extend must equal '../../pyproject.toml'"))
        rl = rc.get("lint", {})
        if not isinstance(rl, dict):
            findings.append(Finding(rel_cfg, 1, "P006", "missing [lint] table"))
            continue
        sel = set(rl.get("extend-select", [])) if isinstance(rl.get("extend-select"), list) else set()
        sel |= set(rl.get("select", [])) if isinstance(rl.get("select"), list) else set()
        if "PLR" not in sel:
            findings.append(Finding(rel_cfg, 1, "P006", "must enable PLR via extend-select"))
        ignored: set[str] = set()
        for k in ("ignore", "extend-ignore"):
            raw = rl.get(k, [])
            if isinstance(raw, list):
                ignored.update(x for x in raw if isinstance(x, str))
        if not ignored.issubset({"PLR2004"}):
            findings.append(
                Finding(rel_cfg, 1, "P006", f"only PLR2004 may be ignored, got {sorted(ignored - {'PLR2004'})}")
            )

    # P007: mypy strictness & overrides
    mypy_cfg = tool.get("mypy", {})
    if not isinstance(mypy_cfg, dict):
        findings.append(Finding("pyproject.toml", 1, "P007", "missing [tool.mypy]"))
    else:
        if mypy_cfg.get("strict") is not True:
            findings.append(Finding("pyproject.toml", 1, "P007", "mypy.strict must be true"))
        if mypy_cfg.get("ignore_errors") is True:
            findings.append(Finding("pyproject.toml", 1, "P007", "global mypy.ignore_errors=true is forbidden"))
        if mypy_cfg.get("ignore_missing_imports") is True:
            findings.append(
                Finding("pyproject.toml", 1, "P007", "global mypy.ignore_missing_imports=true is forbidden")
            )
        overrides = mypy_cfg.get("overrides", [])
        if isinstance(overrides, list):
            for ov in overrides:
                if not isinstance(ov, dict):
                    continue
                raw_mod = ov.get("module", [])
                mods = [raw_mod] if isinstance(raw_mod, str) else list(raw_mod) if isinstance(raw_mod, list) else []
                if ov.get("ignore_errors") is True:
                    findings.append(
                        Finding("pyproject.toml", 1, "P007", f"mypy override ignore_errors=true forbidden ({mods})")
                    )
                if ov.get("ignore_missing_imports") is True:
                    for m in mods:
                        if m not in MYPY_MISSING_IMPORTS_ALLOW:
                            findings.append(
                                Finding(
                                    "pyproject.toml",
                                    1,
                                    "P007",
                                    f"mypy ignore_missing_imports=true not allowlisted for '{m}'",
                                )
                            )
                is_strat_only = bool(mods) and all(
                    isinstance(m, str) and (m == "qp_strategies" or m.startswith("qp_strategies.")) for m in mods
                )
                relaxed_keys = {k for k, v in ov.items() if k != "module" and v is False}
                if relaxed_keys:
                    if not is_strat_only:
                        findings.append(
                            Finding(
                                "pyproject.toml",
                                1,
                                "P007",
                                f"only qp_strategies may relax mypy strictness, got {mods}",
                            )
                        )
                    else:
                        disallowed = relaxed_keys - ALLOWED_STRATEGIES_MYPY_RELAX
                        if disallowed:
                            findings.append(
                                Finding(
                                    "pyproject.toml",
                                    1,
                                    "P007",
                                    f"disallowed mypy relaxations on qp_strategies: {sorted(disallowed)}",
                                )
                            )
                        if ov.get("check_untyped_defs") is not True:
                            findings.append(
                                Finding(
                                    "pyproject.toml",
                                    1,
                                    "P007",
                                    "qp_strategies mypy override must set check_untyped_defs = true",
                                )
                            )

    return findings


# ---------------------------------------------------------------------------
# 3. closure — qp_contracts AST whitelist + ports/__init__.py + out-of-root SDK
# ---------------------------------------------------------------------------


def _attr_chain(node: ast.AST) -> list[str] | None:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        parts.reverse()
        return parts
    return None


def _is_dynamic_import_target(name: str) -> bool:
    return (
        name == "importlib.import_module"
        or name.startswith("importlib.import_module.")
        or name == "importlib.util"
        or name.startswith("importlib.util.")
        or name == "importlib.machinery"
        or name.startswith("importlib.machinery.")
        or name == "builtins.__import__"
    )


def _classify_contract_import(
    rel_path: str,
    line: int,
    target: str,
    contracts_modules: set[str],
    allowed_stdlib: frozenset[str],
    findings: list[Finding],
) -> None:
    if _is_dynamic_import_target(target):
        findings.append(
            Finding(rel_path, line, "C003", f"dynamic import module '{target}' is forbidden in qp_contracts")
        )
        return
    top = target.partition(".")[0]
    if top == "qp_contracts":
        if target not in contracts_modules:
            findings.append(Finding(rel_path, line, "C004", f"unresolved internal import '{target}'"))
    elif top in CONTRACTS_STDLIB_DENY:
        findings.append(Finding(rel_path, line, "C001", f"denied stdlib import '{target}' in qp_contracts"))
    elif top in allowed_stdlib or top == "msgspec":
        return
    elif top.startswith("qp_"):
        findings.append(Finding(rel_path, line, "C002", f"forbidden workspace package import '{target}'"))
    else:
        findings.append(Finding(rel_path, line, "C001", f"forbidden third-party import '{target}'"))


def _is_ctl_module(mod_name: str) -> bool:
    return mod_name == "qp_contracts.ctl" or mod_name.startswith("qp_contracts.ctl.")


def _check_ctl_isolation(rel: str, line: int, target: str, mod_name: str, findings: list[Finding]) -> None:
    """Enforce doc/01 §2: qp_contracts.ctl must not import qp_contracts.link or qp_contracts.ports."""
    if not _is_ctl_module(mod_name):
        return
    if (
        target == "qp_contracts.link"
        or target.startswith("qp_contracts.link.")
        or target == "qp_contracts.ports"
        or target.startswith("qp_contracts.ports.")
    ):
        findings.append(Finding(rel, line, "C007", f"qp_contracts.ctl must not import '{target}' (breaks R8 boundary)"))


def _scan_qp_web_contracts_allowlist(root: Path, findings: list[Finding]) -> None:
    """Enforce doc/01 §2 R8 part 1: qp_web direct qp_contracts imports allow only ctl/wire/model/ids/enums/money."""
    web_root = root / "packages" / "qp-web" / "src" / "qp_web"
    if not web_root.is_dir():
        return
    for fpath in sorted(web_root.rglob("*")):
        if not fpath.is_file() or fpath.suffix not in {".py", ".pyi"}:
            continue
        if not _is_within_root(fpath, root):
            continue
        rel = _rel_posix(fpath, root)
        try:
            src = fpath.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=rel)
        except (OSError, UnicodeDecodeError, SyntaxError) as exc:
            findings.append(Finding(rel, 1, "C008", f"failed to parse {rel}: {exc}"))
            continue

        bare_contracts_aliases: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "qp_contracts":
                        bare_contracts_aliases.add(alias.asname or "qp_contracts")
                    elif alias.name.startswith("qp_contracts."):
                        sub = alias.name.split(".", 2)[1]
                        if sub not in WEB_ALLOWED_CONTRACTS_SUBMODULES:
                            findings.append(
                                Finding(
                                    rel,
                                    node.lineno,
                                    "C008",
                                    f"qp_web direct import '{alias.name}' outside allowed qp_contracts submodules",
                                )
                            )
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                if node.module == "qp_contracts":
                    for alias in node.names:
                        if alias.name == "*" or alias.name not in WEB_ALLOWED_CONTRACTS_SUBMODULES:
                            findings.append(
                                Finding(
                                    rel,
                                    node.lineno,
                                    "C008",
                                    f"qp_web direct import 'qp_contracts.{alias.name}' outside R8 allowlist",
                                )
                            )
                elif node.module.startswith("qp_contracts."):
                    sub = node.module.split(".", 2)[1]
                    if sub not in WEB_ALLOWED_CONTRACTS_SUBMODULES:
                        findings.append(
                            Finding(
                                rel,
                                node.lineno,
                                "C008",
                                f"qp_web direct import '{node.module}' outside allowed qp_contracts submodules",
                            )
                        )

        if bare_contracts_aliases:
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute):
                    chain = _attr_chain(node)
                    if (
                        chain
                        and len(chain) == 2
                        and chain[0] in bare_contracts_aliases
                        and chain[1] not in WEB_ALLOWED_CONTRACTS_SUBMODULES | {"__version__"}
                    ):
                        findings.append(
                            Finding(
                                rel,
                                node.lineno,
                                "C008",
                                f"qp_web attribute access 'qp_contracts.{chain[1]}' outside R8 allowlist",
                            )
                        )


_SDK_TEST_INTEGRATION_RE = re.compile(r"^tests/integration/test_[^/]*qmt[^/]*\.py$")


def _is_sdk_import_allowed_test(rel: str) -> bool:
    """Tests permitted by doc/01 §1.2 to import qmt_gateway directly."""
    return (
        rel.startswith("tests/unit/broker_qmt/")
        or rel == "tests/contract/test_gateway_parity.py"
        or bool(_SDK_TEST_INTEGRATION_RE.match(rel))
    )


def _scan_out_of_root_sdk(root: Path, findings: list[Finding]) -> None:
    """Scan Python files in tools/ and tests/ for direct qmt_gateway imports (dot boundary)."""
    for sub in ("tools", "tests"):
        base_dir = root / sub
        if not base_dir.is_dir():
            continue
        for file_path in sorted(base_dir.rglob("*")):
            if not file_path.is_file() or file_path.suffix not in {".py", ".pyi"}:
                continue
            if not _is_within_root(file_path, root):
                continue
            rel = _rel_posix(file_path, root)
            if sub == "tests" and _is_sdk_import_allowed_test(rel):
                continue
            try:
                src = file_path.read_text(encoding="utf-8")
                tree = ast.parse(src, filename=rel)
            except (OSError, UnicodeDecodeError, SyntaxError) as exc:
                findings.append(Finding(rel, 1, "C006", f"failed to parse {rel}: {exc}"))
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "qmt_gateway" or alias.name.startswith("qmt_gateway."):
                            findings.append(
                                Finding(
                                    rel,
                                    node.lineno,
                                    "C006",
                                    f"direct qmt_gateway import '{alias.name}' forbidden outside qp_broker_qmt",
                                )
                            )
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    if node.module == "qmt_gateway" or node.module.startswith("qmt_gateway."):
                        findings.append(
                            Finding(
                                rel,
                                node.lineno,
                                "C006",
                                f"direct qmt_gateway import '{node.module}' forbidden outside qp_broker_qmt",
                            )
                        )


def check_closure(root: Path) -> list[Finding]:
    findings: list[Finding] = []
    pkg_root = root / "packages" / "qp-contracts" / "src" / "qp_contracts"
    if not pkg_root.is_dir():
        findings.append(
            Finding("packages/qp-contracts/src/qp_contracts", 1, "C004", "qp_contracts package directory missing")
        )
        _scan_out_of_root_sdk(root, findings)
        return findings

    # Build strict module/package index from qp_contracts tree.
    contracts_modules: set[str] = set()
    code_files: list[tuple[Path, str, bool]] = []  # (path, mod_name, is_init)
    seen_casefold: dict[str, str] = {}
    mod_file_kinds: dict[str, set[str]] = {}  # mod_name -> {"file", "pkg"}
    dirs_with_code: set[Path] = set()

    for dirpath, dirnames, filenames in os.walk(pkg_root):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        cur_dir = Path(dirpath)
        for fname in sorted(filenames):
            fpath = cur_dir / fname
            rel_full = _rel_posix(fpath, root)
            if fpath.is_symlink() and not _is_within_root(fpath, pkg_root):
                findings.append(Finding(rel_full, 1, "C004", "symlink escapes qp_contracts package root"))
                continue
            cf = rel_full.casefold()
            if cf in seen_casefold and seen_casefold[cf] != rel_full:
                findings.append(
                    Finding(rel_full, 1, "C004", f"case-insensitive path collision with '{seen_casefold[cf]}'")
                )
            seen_casefold[cf] = rel_full

            suffix = fpath.suffix.lower()
            if suffix in FORBIDDEN_NATIVE_EXTS:
                findings.append(Finding(rel_full, 1, "C004", f"native binary '{fname}' forbidden in qp_contracts"))
                continue
            if suffix not in {".py", ".pyi"}:
                continue

            dirs_with_code.add(cur_dir)
            rel_parts = fpath.relative_to(pkg_root).parts
            is_init = fpath.stem == "__init__"
            if is_init:
                mod_parts = ("qp_contracts", *rel_parts[:-1])
                kind = "pkg"
            else:
                mod_parts = ("qp_contracts", *rel_parts[:-1], fpath.stem)
                kind = "file"
            mod_name = ".".join(mod_parts)
            contracts_modules.add(mod_name)
            mod_file_kinds.setdefault(mod_name, set()).add(kind)
            code_files.append((fpath, mod_name, is_init))

    if not code_files:
        findings.append(
            Finding("packages/qp-contracts/src/qp_contracts", 1, "C004", "qp_contracts tree has no Python files")
        )

    for mod_name, kinds in sorted(mod_file_kinds.items()):
        if kinds == {"file", "pkg"}:
            findings.append(
                Finding(
                    "packages/qp-contracts/src/qp_contracts",
                    1,
                    "C004",
                    f"module/package name collision for '{mod_name}'",
                )
            )

    for d in sorted(dirs_with_code):
        if not (d / "__init__.py").is_file():
            findings.append(
                Finding(_rel_posix(d, root), 1, "C004", "directory containing Python code is missing __init__.py")
            )

    # Check ports/__init__.py == b"" if ports/ or ports/__init__.py is present (doc/01 §1.2, Challenge §3).
    ports_dir = pkg_root / "ports"
    ports_init = ports_dir / "__init__.py"
    if ports_dir.exists() or ports_init.exists():
        if not ports_init.is_file():
            findings.append(
                Finding(
                    "packages/qp-contracts/src/qp_contracts/ports/__init__.py",
                    1,
                    "C005",
                    "ports/__init__.py is missing",
                )
            )
        elif ports_init.read_bytes() != b"":
            findings.append(
                Finding(
                    "packages/qp-contracts/src/qp_contracts/ports/__init__.py",
                    1,
                    "C005",
                    "ports/__init__.py must be strictly empty (0 bytes, no re-exports or docstrings)",
                )
            )

    allowed_stdlib = frozenset(sys.stdlib_module_names) | {"__future__"}

    for fpath, mod_name, is_init in sorted(code_files, key=lambda x: x[0].as_posix()):
        rel = _rel_posix(fpath, root)
        try:
            src = fpath.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=rel)
        except (OSError, UnicodeDecodeError, SyntaxError) as exc:
            findings.append(Finding(rel, 1, "C004", f"failed to parse file: {exc}"))
            continue

        package = mod_name if is_init else mod_name.rpartition(".")[0]

        # Track module/symbol aliases to catch aliased dynamic imports.
        importlib_aliases: set[str] = set()
        builtins_aliases: set[str] = set()
        direct_dyn_aliases: set[str] = set()

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    bound = alias.asname or alias.name.partition(".")[0]
                    if alias.name == "importlib":
                        importlib_aliases.add(bound)
                    elif alias.name == "builtins":
                        builtins_aliases.add(bound)
                    _classify_contract_import(rel, node.lineno, alias.name, contracts_modules, allowed_stdlib, findings)
                    _check_ctl_isolation(rel, node.lineno, alias.name, mod_name, findings)

            elif isinstance(node, ast.ImportFrom):
                if any(a.name == "*" for a in node.names):
                    findings.append(Finding(rel, node.lineno, "C004", "star import is forbidden in qp_contracts"))

                if node.level > 0:
                    rel_spec = "." * node.level + (node.module or "")
                    try:
                        resolved = importlib.util.resolve_name(rel_spec, package)
                    except (ValueError, ImportError):
                        findings.append(
                            Finding(rel, node.lineno, "C004", f"relative import '{rel_spec}' escapes package root")
                        )
                        continue
                    if resolved != "qp_contracts" and not resolved.startswith("qp_contracts."):
                        findings.append(
                            Finding(rel, node.lineno, "C004", f"relative import '{rel_spec}' escapes qp_contracts")
                        )
                        continue
                    if resolved not in contracts_modules:
                        findings.append(
                            Finding(rel, node.lineno, "C004", f"relative import target '{resolved}' does not exist")
                        )
                        continue
                    _check_ctl_isolation(rel, node.lineno, resolved, mod_name, findings)
                    if resolved == "qp_contracts":
                        for alias in node.names:
                            if alias.name != "*":
                                _check_ctl_isolation(rel, node.lineno, f"{resolved}.{alias.name}", mod_name, findings)
                    # Also validate parent package initializers along resolved path.
                    parts = resolved.split(".")
                    for i in range(1, len(parts)):
                        parent_mod = ".".join(parts[:i])
                        if parent_mod not in contracts_modules:
                            findings.append(
                                Finding(rel, node.lineno, "C004", f"missing parent initializer for '{parent_mod}'")
                            )
                else:
                    base = node.module or ""
                    if not base:
                        findings.append(Finding(rel, node.lineno, "C004", "ImportFrom missing module name"))
                        continue
                    _classify_contract_import(rel, node.lineno, base, contracts_modules, allowed_stdlib, findings)
                    _check_ctl_isolation(rel, node.lineno, base, mod_name, findings)
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        bound = alias.asname or alias.name
                        full = f"{base}.{alias.name}"
                        if base == "qp_contracts":
                            _check_ctl_isolation(rel, node.lineno, full, mod_name, findings)
                        if _is_dynamic_import_target(full):
                            direct_dyn_aliases.add(bound)
                            findings.append(
                                Finding(
                                    rel, node.lineno, "C003", f"dynamic import '{full}' is forbidden in qp_contracts"
                                )
                            )

        # Second pass: catch calls / attribute accesses / references to dynamic import helpers.
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and (node.id == "__import__" or node.id in direct_dyn_aliases):
                findings.append(
                    Finding(rel, node.lineno, "C003", f"dynamic import reference '{node.id}' forbidden in qp_contracts")
                )
            elif isinstance(node, ast.Attribute):
                chain = _attr_chain(node)
                if chain and len(chain) == 2:
                    if chain[0] in importlib_aliases and chain[1] in {"import_module", "util", "machinery"}:
                        findings.append(
                            Finding(rel, node.lineno, "C003", f"dynamic import access '{'.'.join(chain)}' forbidden")
                        )
                    elif chain[0] in builtins_aliases and chain[1] == "__import__":
                        findings.append(Finding(rel, node.lineno, "C003", "builtins.__import__ reference forbidden"))

    _scan_qp_web_contracts_allowlist(root, findings)
    _scan_out_of_root_sdk(root, findings)
    return _dedupe_findings(findings)


# ---------------------------------------------------------------------------
# 4. strategies-ast — Complement ruff TID251 gaps in qp-strategies
# ---------------------------------------------------------------------------


def check_strategies_ast(root: Path) -> list[Finding]:
    findings: list[Finding] = []
    strat_src = root / "packages" / "qp-strategies" / "src"
    if not strat_src.is_dir():
        return findings

    for fpath in sorted(strat_src.rglob("*")):
        if not fpath.is_file() or fpath.suffix not in {".py", ".pyi"}:
            continue
        rel = _rel_posix(fpath, root)
        try:
            src = fpath.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=rel)
        except (OSError, UnicodeDecodeError, SyntaxError) as exc:
            findings.append(Finding(rel, 1, "A001", f"failed to parse strategy file: {exc}"))
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in {"__import__", "__builtins__"}:
                findings.append(
                    Finding(rel, node.lineno, "A001", f"forbidden dynamic builtin '{node.id}' in strategies")
                )
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "builtins":
                for alias in node.names:
                    if alias.name == "__import__":
                        findings.append(
                            Finding(
                                rel, node.lineno, "A001", "forbidden dynamic import 'builtins.__import__' in strategies"
                            )
                        )
            elif isinstance(node, ast.Call):
                is_compile = isinstance(node.func, ast.Name) and node.func.id == "compile"
                if not is_compile:
                    chain = _attr_chain(node.func)
                    is_compile = chain == ["builtins", "compile"]
                if is_compile:
                    has_exec = any(isinstance(arg, ast.Constant) and arg.value == "exec" for arg in node.args)
                    has_exec = has_exec or any(
                        kw.arg == "mode" and isinstance(kw.value, ast.Constant) and kw.value.value == "exec"
                        for kw in node.keywords
                    )
                    if has_exec:
                        findings.append(
                            Finding(rel, node.lineno, "A002", "compile(..., 'exec') is forbidden in strategies")
                        )

    return _dedupe_findings(findings)


# ---------------------------------------------------------------------------
# 5. lock — uv.lock purity & SDK lock source (doc/01 §4.2 / §5)
# ---------------------------------------------------------------------------


def _scan_toml_strings_for_forbidden(
    data: Any,
    rel_path: str,
    key_path: tuple[str, ...],
    *,
    is_root_pyproject: bool,
    findings: list[Finding],
) -> None:
    if isinstance(data, dict):
        for k, v in data.items():
            _scan_toml_strings_for_forbidden(
                v, rel_path, (*key_path, str(k)), is_root_pyproject=is_root_pyproject, findings=findings
            )
    elif isinstance(data, list):
        for item in data:
            _scan_toml_strings_for_forbidden(
                item, rel_path, key_path, is_root_pyproject=is_root_pyproject, findings=findings
            )
    elif isinstance(data, str):
        low = data.lower()
        if (
            is_root_pyproject
            and key_path in {("tool", "ruff", "extend-exclude"), ("tool", "ruff", "exclude")}
            and data == ".vendor"
        ):
            return
        if ".vendor" in low or "file://" in low:
            findings.append(
                Finding(
                    rel_path,
                    1,
                    "L005",
                    f"forbidden local reference (.vendor or file://) in TOML key '{'.'.join(key_path)}'",
                )
            )


def _has_local_path_hint(value: str) -> bool:
    low = value.lower()
    return (
        "file:" in low
        or ".vendor" in low
        or value.startswith("\\\\")
        or value.startswith("//")
        or bool(DRIVE_LETTER_RE.search(value))
        or ".." in value.split("/")
        or ".." in value.split("\\")
    )


def _extract_broker_sdk_pin(root: Path) -> str | None:
    broker_toml = root / "packages" / "qp-broker-qmt" / "pyproject.toml"
    if not broker_toml.is_file():
        return None
    data = _load_toml(broker_toml)
    deps = data.get("project", {}).get("dependencies", [])
    if not isinstance(deps, list):
        return None
    for spec in deps:
        if isinstance(spec, str) and _parse_req_name(spec) == "qmt-gateway-sdk":
            m = SDK_PIN_RE.match(re.sub(r"\s+", "", spec))
            if m:
                return m.group(1)
    return None


def _verify_online_sha256sums(wheel_url: str, expected_filename: str, expected_sha256: str) -> list[Finding]:
    base_url = wheel_url.rsplit("/", 1)[0]
    sums_url = f"{base_url}/SHA256SUMS"
    err = _validate_https_url(sums_url)
    if err:
        raise GateInternalError(f"invalid SHA256SUMS URL: {err}")
    try:
        req = urllib.request.Request(sums_url, headers={"User-Agent": "quant-platform-ci-gates"})  # noqa: S310
        with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310
            body = resp.read().decode("utf-8")
    except (urllib.error.URLError, OSError, UnicodeDecodeError) as exc:
        raise GateInternalError(f"failed to fetch online SHA256SUMS from {sums_url}: {exc}") from exc

    for raw_line in body.splitlines():
        parts = raw_line.strip().split()
        if len(parts) >= 2:
            digest = parts[0].lower()
            fname = parts[-1].lstrip("*")
            if fname == expected_filename:
                if digest != expected_sha256.lower():
                    return [
                        Finding(
                            "uv.lock",
                            1,
                            "L014",
                            "online SHA256SUMS digest does not match locked SDK wheel sha256",
                        )
                    ]
                return []
    return [Finding("uv.lock", 1, "L014", f"online SHA256SUMS did not list '{expected_filename}'")]


def check_lock(root: Path, *, online: bool = False) -> list[Finding]:
    findings: list[Finding] = []
    root_toml = _load_toml(root / "pyproject.toml")
    sdk_cfg = _sdk_config(root_toml)
    sdk_required = sdk_cfg.get("required") is True
    sdk_version = str(sdk_cfg.get("version", ""))
    sdk_sha256 = str(sdk_cfg.get("sha256", "")).lower()
    raw_prefixes = sdk_cfg.get("allowed-url-prefixes", [])
    allowed_prefixes = [str(p) for p in raw_prefixes] if isinstance(raw_prefixes, list) else []
    raw_indexes = sdk_cfg.get("allowed-indexes", [])
    allowed_indexes = {_norm_url(str(u)) for u in raw_indexes} if isinstance(raw_indexes, list) else set()
    allowed_registries = {"https://pypi.org/simple"} | allowed_indexes

    # L005 on root pyproject.toml and member pyproject.toml files
    _scan_toml_strings_for_forbidden(root_toml, "pyproject.toml", (), is_root_pyproject=True, findings=findings)
    pkg_dirs = _package_dirs(root)
    pkg_names = {p.name for p in pkg_dirs}
    for pdir in pkg_dirs:
        mtoml_path = pdir / "pyproject.toml"
        if mtoml_path.is_file():
            mdata = _load_toml(mtoml_path)
            rel_m = f"packages/{pdir.name}/pyproject.toml"
            _scan_toml_strings_for_forbidden(mdata, rel_m, (), is_root_pyproject=False, findings=findings)
            # L006: member must not define [[tool.uv.index]] or override non-qp sources
            m_uv = mdata.get("tool", {}).get("uv", {})
            if isinstance(m_uv, dict):
                if "index" in m_uv:
                    findings.append(
                        Finding(rel_m, 1, "L006", "member pyproject.toml must not declare [[tool.uv.index]]")
                    )
                m_sources = m_uv.get("sources", {})
                if isinstance(m_sources, dict):
                    for sk, sv in m_sources.items():
                        nk = _norm_dist(sk)
                        if isinstance(sv, list) or not nk.startswith("qp-") or sv != {"workspace": True}:
                            findings.append(Finding(rel_m, 1, "L006", f"invalid member [tool.uv.sources] entry '{sk}'"))

    # L006 on root [tool.uv] / [[tool.uv.index]] / [tool.uv.sources] / uv.toml
    root_uv = root_toml.get("tool", {}).get("uv", {})
    named_indexes: dict[str, dict[str, Any]] = {}
    if isinstance(root_uv, dict):
        raw_idx_list = root_uv.get("index", [])
        if isinstance(raw_idx_list, list):
            for idx in raw_idx_list:
                if not isinstance(idx, dict):
                    findings.append(Finding("pyproject.toml", 1, "L006", "malformed [[tool.uv.index]] entry"))
                    continue
                idx_url = str(idx.get("url", ""))
                uerr = _validate_https_url(idx_url)
                if uerr:
                    findings.append(Finding("pyproject.toml", 1, "L006", f"[[tool.uv.index]] url {uerr}"))
                idx_name = idx.get("name")
                if isinstance(idx_name, str):
                    named_indexes[idx_name] = idx

        root_sources = root_uv.get("sources", {})
        if isinstance(root_sources, dict):
            for sk, sv in root_sources.items():
                nk = _norm_dist(sk)
                if isinstance(sv, list):
                    findings.append(
                        Finding("pyproject.toml", 1, "L006", f"alternative source list forbidden for '{sk}'")
                    )
                    continue
                if not isinstance(sv, dict):
                    findings.append(Finding("pyproject.toml", 1, "L006", f"invalid source table for '{sk}'"))
                    continue
                if nk.startswith("qp-"):
                    if sv != {"workspace": True}:
                        findings.append(
                            Finding(
                                "pyproject.toml",
                                1,
                                "L006",
                                f"workspace source for '{sk}' must be {{ workspace = true }}",
                            )
                        )
                elif nk == "qmt-gateway-sdk":
                    if set(sv.keys()) == {"url"} and isinstance(sv["url"], str):
                        uerr = _validate_https_url(sv["url"])
                        if uerr or not any(sv["url"].startswith(pref) for pref in allowed_prefixes):
                            findings.append(
                                Finding(
                                    "pyproject.toml", 1, "L006", "qmt-gateway-sdk url is not under allowed-url-prefixes"
                                )
                            )
                    elif set(sv.keys()) == {"index"} and isinstance(sv["index"], str):
                        idx_obj = named_indexes.get(sv["index"])
                        if (
                            idx_obj is None
                            or idx_obj.get("explicit") is not True
                            or _norm_url(str(idx_obj.get("url", ""))) not in allowed_indexes
                        ):
                            findings.append(
                                Finding(
                                    "pyproject.toml",
                                    1,
                                    "L006",
                                    f"qmt-gateway-sdk index '{sv['index']}' must be explicit=true"
                                    " and in allowed-indexes",
                                )
                            )
                    else:
                        findings.append(
                            Finding(
                                "pyproject.toml",
                                1,
                                "L006",
                                "qmt-gateway-sdk source must be approved { url = ... } or { index = ... }",
                            )
                        )
                else:
                    findings.append(Finding("pyproject.toml", 1, "L006", f"unexpected [tool.uv.sources] entry '{sk}'"))

        if root_uv.get("find-links"):
            findings.append(Finding("pyproject.toml", 1, "L006", "[tool.uv].find-links is forbidden"))
        for bad_opt in ("override-dependencies", "constraint-dependencies", "no-build-isolation-package"):
            val = root_uv.get(bad_opt)
            if isinstance(val, list):
                for entry in val:
                    if isinstance(entry, str) and (
                        _has_local_path_hint(entry) or _parse_req_name(entry).startswith("qmt-gateway")
                    ):
                        findings.append(Finding("pyproject.toml", 1, "L006", f"forbidden entry in [tool.uv].{bad_opt}"))
        if root_uv.get("no-build-isolation") is True:
            findings.append(Finding("pyproject.toml", 1, "L006", "[tool.uv].no-build-isolation=true is forbidden"))

    uv_toml_path = root / "uv.toml"
    if uv_toml_path.is_file():
        uv_toml_data = _load_toml(uv_toml_path)
        _scan_toml_strings_for_forbidden(uv_toml_data, "uv.toml", (), is_root_pyproject=False, findings=findings)
        for forbidden_k in ("sources", "find-links", "index", "index-url", "extra-index-url", "override-dependencies"):
            if forbidden_k in uv_toml_data:
                findings.append(Finding("uv.toml", 1, "L006", f"uv.toml must not declare '{forbidden_k}'"))

    # L007: tracked or unignored .vendor/** or *.whl
    for rel in _git_files(root):
        low = rel.lower()
        if low == ".vendor" or low.startswith(".vendor/") or low.endswith(".whl"):
            findings.append(Finding(rel, 1, "L007", "forbidden .vendor or wheel file in repository"))

    # Parse uv.lock
    lock_path = root / "uv.lock"
    if not lock_path.is_file():
        findings.append(Finding("uv.lock", 1, "L002", "uv.lock is missing"))
        return findings

    lock_text = lock_path.read_text(encoding="utf-8")
    for lineno, line in enumerate(lock_text.splitlines(), start=1):
        low_line = line.lower()
        if ".vendor" in low_line or "file://" in low_line:
            findings.append(Finding("uv.lock", lineno, "L005", "forbidden .vendor or file:// reference in uv.lock"))

    lock_data = _load_toml(lock_path)
    manifest = lock_data.get("manifest", {})
    raw_members = manifest.get("members", []) if isinstance(manifest, dict) else []
    lock_members = set(raw_members) if isinstance(raw_members, list) else set()
    if lock_members != pkg_names:
        findings.append(
            Finding(
                "uv.lock",
                1,
                "L002",
                f"[manifest].members {sorted(lock_members)} != packages/* {sorted(pkg_names)}",
            )
        )

    manifest_groups = manifest.get("dependency-groups", {}) if isinstance(manifest, dict) else {}
    if isinstance(manifest_groups, dict):
        for gname, gitems in manifest_groups.items():
            if not isinstance(gitems, list):
                continue
            for item in gitems:
                if isinstance(item, dict):
                    dname = _norm_dist(str(item.get("name", "")))
                    if dname == "qmt-gateway":
                        findings.append(
                            Finding("uv.lock", 1, "L001", f"server dep 'qmt-gateway' in manifest group '{gname}'")
                        )
                    elif dname == "qmt-gateway-sdk":
                        findings.append(
                            Finding("uv.lock", 1, "L011", f"SDK must not appear in manifest group '{gname}'")
                        )

    packages = lock_data.get("package", [])
    if not isinstance(packages, list):
        findings.append(Finding("uv.lock", 1, "L002", "uv.lock missing [[package]] list"))
        return findings

    sdk_pkgs: list[dict[str, Any]] = []
    seen_members: set[str] = set()
    broker_has_unconditional_sdk = False

    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        pname = _norm_dist(str(pkg.get("name", "")))
        source = pkg.get("source", {})
        if not isinstance(source, dict):
            findings.append(Finding("uv.lock", 1, "L004", f"package '{pname}' has invalid source"))
            continue

        # Validate dependency edges across all locked branches (Challenge §1).
        for dep_field in ("dependencies", "optional-dependencies", "dev-dependencies"):
            raw_field = pkg.get(dep_field)
            dep_entries: list[Any] = []
            if isinstance(raw_field, list):
                dep_entries = raw_field
            elif isinstance(raw_field, dict):
                for sub in raw_field.values():
                    if isinstance(sub, list):
                        dep_entries.extend(sub)
            for dep in dep_entries:
                if not isinstance(dep, dict):
                    continue
                dname = _norm_dist(str(dep.get("name", "")))
                if dname == "qmt-gateway":
                    findings.append(
                        Finding("uv.lock", 1, "L001", f"package '{pname}' depends on forbidden server 'qmt-gateway'")
                    )
                elif dname == "qmt-gateway-sdk":
                    if pname != "qp-broker-qmt" or dep_field != "dependencies":
                        findings.append(
                            Finding(
                                "uv.lock",
                                1,
                                "L011",
                                "only qp-broker-qmt runtime dependencies may reference qmt-gateway-sdk"
                                f" (found in {pname}.{dep_field})",
                            )
                        )
                    elif dep.get("marker"):
                        findings.append(
                            Finding(
                                "uv.lock",
                                1,
                                "L011",
                                "qp-broker-qmt dependency on qmt-gateway-sdk must be unconditional (no marker)",
                            )
                        )
                    else:
                        broker_has_unconditional_sdk = True

        # L001: Gateway server forbidden
        if pname == "qmt-gateway":
            findings.append(
                Finding("uv.lock", 1, "L001", "Gateway server distribution 'qmt-gateway' is forbidden in uv.lock")
            )
            continue

        # Member package
        if pname in pkg_names:
            seen_members.add(pname)
            expected_src = {"editable": f"packages/{pname}"}
            if source != expected_src:
                findings.append(
                    Finding("uv.lock", 1, "L002", f"member '{pname}' source {source!r} != {expected_src!r}")
                )
            continue

        # SDK package (validated below in L010..L014)
        if pname == "qmt-gateway-sdk":
            sdk_pkgs.append(pkg)
            continue

        # L004: reject path/directory/git/url/editable/virtual on non-members
        for bad_src in ("path", "directory", "git", "url", "editable", "virtual"):
            if bad_src in source:
                findings.append(
                    Finding("uv.lock", 1, "L004", f"package '{pname}' has forbidden source type '{bad_src}'")
                )
        for sv in source.values():
            if isinstance(sv, str) and _has_local_path_hint(sv):
                findings.append(Finding("uv.lock", 1, "L004", f"package '{pname}' source contains local path"))

        # L003: third-party must come from approved registry with sha256 hashes
        if set(source.keys()) != {"registry"} or not isinstance(source.get("registry"), str):
            if not any(k in source for k in ("path", "directory", "git", "url", "editable", "virtual")):
                findings.append(Finding("uv.lock", 1, "L003", f"package '{pname}' must have registry source"))
        else:
            reg = _norm_url(source["registry"])
            if reg not in allowed_registries:
                findings.append(
                    Finding("uv.lock", 1, "L003", f"package '{pname}' uses unapproved registry '{source['registry']}'")
                )

        sdist = pkg.get("sdist")
        wheels = pkg.get("wheels", [])
        has_artifact = False
        if sdist is not None:
            has_artifact = True
            shash = sdist.get("hash", "") if isinstance(sdist, dict) else ""
            if not isinstance(shash, str) or not SHA256_LOCK_RE.match(shash):
                findings.append(Finding("uv.lock", 1, "L003", f"package '{pname}' sdist missing valid sha256 hash"))
        if isinstance(wheels, list) and wheels:
            has_artifact = True
            for w in wheels:
                whash = w.get("hash", "") if isinstance(w, dict) else ""
                if not isinstance(whash, str) or not SHA256_LOCK_RE.match(whash):
                    findings.append(Finding("uv.lock", 1, "L003", f"package '{pname}' wheel missing valid sha256 hash"))
        if not has_artifact:
            findings.append(Finding("uv.lock", 1, "L003", f"package '{pname}' has neither sdist nor wheels"))

    for missing_m in sorted(pkg_names - seen_members):
        findings.append(Finding("uv.lock", 1, "L002", f"workspace member '{missing_m}' missing from uv.lock"))

    # L010..L014: SDK validation
    if sdk_required:
        if len(sdk_pkgs) != 1:
            findings.append(
                Finding(
                    "uv.lock", 1, "L010", f"expected exactly 1 qmt-gateway-sdk entry in uv.lock, got {len(sdk_pkgs)}"
                )
            )
        if not sdk_version:
            findings.append(
                Finding("pyproject.toml", 1, "L011", "[tool.qp-gates.sdk].version must be set when required=true")
            )
        if not SHA256_HEX_RE.match(sdk_sha256) or sdk_sha256 == "0" * 64:
            findings.append(
                Finding("pyproject.toml", 1, "L014", "[tool.qp-gates.sdk].sha256 must be a non-zero 64-char hex digest")
            )
    elif len(sdk_pkgs) > 1:
        findings.append(Finding("uv.lock", 1, "L010", f"expected at most 1 qmt-gateway-sdk entry, got {len(sdk_pkgs)}"))

    if len(sdk_pkgs) == 1:
        sdk_pkg = sdk_pkgs[0]
        locked_ver = str(sdk_pkg.get("version", ""))
        src = sdk_pkg.get("source", {})
        if not isinstance(src, dict):
            src = {}

        if sdk_required:
            broker_pin = _extract_broker_sdk_pin(root)
            if locked_ver != sdk_version or broker_pin != sdk_version:
                findings.append(
                    Finding(
                        "uv.lock",
                        1,
                        "L011",
                        f"SDK version mismatch: lock={locked_ver!r}, config={sdk_version!r}, broker={broker_pin!r}",
                    )
                )
            if not broker_has_unconditional_sdk:
                findings.append(
                    Finding(
                        "uv.lock",
                        1,
                        "L011",
                        "qp-broker-qmt locked dependencies missing unconditional qmt-gateway-sdk edge",
                    )
                )

        # L012: source is approved https url or approved registry
        src_url: str | None = None
        is_registry_mode = False
        if set(src.keys()) == {"url"} and isinstance(src["url"], str):
            src_url = src["url"]
            uerr = _validate_https_url(src_url)
            if uerr or not any(src_url.startswith(pref) for pref in allowed_prefixes):
                findings.append(Finding("uv.lock", 1, "L012", "qmt-gateway-sdk source url is not approved"))
        elif set(src.keys()) == {"registry"} and isinstance(src["registry"], str):
            is_registry_mode = True
            uerr = _validate_https_url(src["registry"])
            if uerr or _norm_url(src["registry"]) not in allowed_indexes:
                findings.append(
                    Finding("uv.lock", 1, "L012", "qmt-gateway-sdk source registry is not in allowed-indexes")
                )
        else:
            findings.append(Finding("uv.lock", 1, "L012", f"qmt-gateway-sdk has disallowed source {src!r}"))

        # L013: single universal wheel, no sdist
        if "sdist" in sdk_pkg:
            findings.append(Finding("uv.lock", 1, "L013", "qmt-gateway-sdk must not have sdist fallback"))
        wheels = sdk_pkg.get("wheels", [])
        expected_whl = f"qmt_gateway_sdk-{locked_ver}-py3-none-any.whl"
        if not isinstance(wheels, list) or len(wheels) != 1 or not isinstance(wheels[0], dict):
            findings.append(Finding("uv.lock", 1, "L013", "qmt-gateway-sdk must have exactly 1 wheel entry"))
        else:
            w = wheels[0]
            w_url = w.get("url") if isinstance(w.get("url"), str) else None
            w_fname = w.get("filename") if isinstance(w.get("filename"), str) else None
            # In direct-url mode, url may live only on source.url (Challenge §1).
            effective_url = w_url or src_url
            actual_fname = w_fname or (
                urllib.parse.urlsplit(effective_url).path.rsplit("/", 1)[-1] if effective_url else ""
            )
            if actual_fname != expected_whl:
                findings.append(
                    Finding("uv.lock", 1, "L013", f"SDK wheel filename {actual_fname!r} != expected {expected_whl!r}")
                )
            if is_registry_mode:
                reg_host = urllib.parse.urlsplit(str(src.get("registry", ""))).netloc
                if not w_url or _validate_https_url(w_url) is not None:
                    findings.append(
                        Finding("uv.lock", 1, "L012", "SDK wheel url in registry mode must be valid https URL")
                    )
                else:
                    w_host = urllib.parse.urlsplit(w_url).netloc
                    if w_host != reg_host and not any(w_url.startswith(pref) for pref in allowed_prefixes):
                        findings.append(
                            Finding("uv.lock", 1, "L012", "SDK wheel url host does not match approved index host")
                        )
            elif w_url and not any(w_url.startswith(pref) for pref in allowed_prefixes):
                findings.append(Finding("uv.lock", 1, "L012", "SDK wheel url is outside allowed-url-prefixes"))

            # L014: wheel hash
            whash = w.get("hash", "")
            if not isinstance(whash, str) or not SHA256_LOCK_RE.match(whash) or whash == f"sha256:{'0' * 64}":
                findings.append(Finding("uv.lock", 1, "L014", "SDK wheel missing valid non-zero sha256 hash"))
            elif (sdk_required or sdk_sha256) and whash != f"sha256:{sdk_sha256}":
                findings.append(
                    Finding("uv.lock", 1, "L014", "SDK wheel hash does not match [tool.qp-gates.sdk].sha256")
                )

            if online and src_url and sdk_sha256:
                findings.extend(_verify_online_sha256sums(src_url, expected_whl, sdk_sha256))

    return findings


# ---------------------------------------------------------------------------
# 6. secrets — Secret & live account scan (doc/01 §5, §6.2)
# ---------------------------------------------------------------------------

# Constructed at runtime so tools/ci_gates.py never contains a literal PEM header.
PEM_RE = re.compile("-----BEGIN " + r"(?:[A-Z0-9]+ )*PRIVATE KEY" + "-----")
GH_TOKEN_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{60,255})\b")
CLOUD_AK_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
JWT_RE = re.compile(r"\beyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,}")
ZMQ_CURVE_RE = re.compile(r"(?i)secret[_-]?key\s*[:=]\s*[\"']?[0-9A-Za-z.\-:+=^!/*?&<>()\[\]{}@%$#]{40}(?![0-9A-Za-z])")
QUOTED_CRED_RE = re.compile(
    r"(?i)\b[\w.-]*(?:password|passwd|passphrase|pwd|token|api[_-]?key|secret|access[_-]?key|client[_-]?secret|admin_hmac_k)\b"
    r"[\"']?\s*[:=]\s*[\"'](?P<v>[^\"'\s]{8,})[\"']"
)
ENV_CRED_RE = re.compile(
    r"^\s*(?:export\s+|set\s+|\$env:)?[A-Z0-9_]*(?:PASSWORD|PASSWD|TOKEN|SECRET|API_KEY)\s*=\s*[\"']?(?P<v>[^\s#\"']{8,})[\"']?"
)
DS_TOKEN_RE = re.compile(
    r"(?i)\b(?:tickflow|datasource|data_source)[_-]?(?:token|key|secret|api[_-]?key)\b[\"']?\s*[:=]\s*[\"']?(?P<v>[A-Za-z0-9_\-.]{16,})"
)
URL_CREDS_RE = re.compile(r"https?://[^/\s:@\"']+:[^/\s@\"']{4,}@")
AUTH_HEADER_RE = re.compile(r"(?i)\bAuthorization\s*[:=]\s*[\"']?(?:Bearer|Basic)\s+(?P<v>[^\s\"']{8,})")

ACCOUNT_KV_RE = re.compile(
    r"(?i)(?<!\w)(?:account(?:_?id|_?no)?|acct(?:_?id|_?no)?|fund_?account|stock_?account|credit_?account)\b"
    r"[\"']?\s*[:=]\s*[\"']?(?P<v>(?:[A-Za-z]{1,12}[-_])?\d{6,})(?!\w)"
)
ACCOUNT_ZH_RE = re.compile(r"(?:资金账号|资金账户|账号)\s*[:=：]\s*[\"']?(?P<v>(?:[A-Za-z]{1,12}[-_])?\d{6,})")
ALLOWED_ACCOUNTS_BRACKET_RE = re.compile(r"(?i)\ballowed_accounts\b[\"']?\s*[:=]\s*\[(?P<body>[^\]]*)\]", re.DOTALL)
ALLOWED_ACCOUNTS_ITEM_RE = re.compile(r"(?:[A-Za-z]{1,12}[-_])?\d{6,}")

SAFE_SECRET_REF_RE = re.compile(r"^secret://[A-Za-z0-9._/@#-]+$")
SAFE_PLACEHOLDER_RE = re.compile(
    r"^(?:<[^>]+>|\$\{[^}]+\}|(?i:CHANGE_?ME|REDACTED|REPLACE_?ME|EXAMPLE[_-]?[A-Z0-9_-]*)|\*+|(?i:synthetic[-_][\w.-]+))$"
)
SAFE_SYNTHETIC_ACCT_RE = re.compile(r"(?i)^(?:SIM|SYN|SYNTHETIC)[-_]")

FORBIDDEN_SECRET_EXTS: frozenset[str] = frozenset({".dpapi", ".once", ".pem", ".key", ".p12", ".pfx", ".key_secret"})


def _is_forbidden_secret_filename(rel_path: str) -> bool:
    name = PurePosixPath(rel_path).name
    low = name.lower()
    if low == ".env" or low.startswith(".env."):
        return True
    if low in {"id_rsa", "id_ed25519"} or low.startswith("id_rsa.") or low.startswith("id_ed25519."):
        return True
    return any(low.endswith(ext) for ext in FORBIDDEN_SECRET_EXTS)


def _is_safe_cred_value(value: str) -> bool:
    v = value.strip()
    return bool(SAFE_SECRET_REF_RE.match(v) or SAFE_PLACEHOLDER_RE.match(v))


def _is_safe_account_value(value: str) -> bool:
    return bool(SAFE_SYNTHETIC_ACCT_RE.match(value.strip()))


def _load_secret_allowlist(root: Path) -> list[dict[str, str]]:
    allow_path = root / "tools" / "secret_allowlist.toml"
    if not allow_path.is_file():
        return []
    data = _load_toml(allow_path)
    raw = data.get("allow", [])
    if not isinstance(raw, list):
        raise GateInternalError("tools/secret_allowlist.toml 'allow' must be a list")
    entries: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise GateInternalError("tools/secret_allowlist.toml entry must be a table")
        entries.append(
            {
                "path": str(item.get("path", "")),
                "rule": str(item.get("rule", "")),
                "line_sha256": str(item.get("line_sha256", "")).lower(),
                "reason": str(item.get("reason", "")),
            }
        )
    return entries


def check_secrets(root: Path) -> list[Finding]:
    findings: list[Finding] = []
    allow_entries = _load_secret_allowlist(root)
    allow_index: dict[tuple[str, str, str], list[int]] = {}
    for idx, entry in enumerate(allow_entries):
        key = (entry["path"], entry["rule"], entry["line_sha256"])
        allow_index.setdefault(key, []).append(idx)
    matched_allow: set[int] = set()

    def _record(rel_path: str, lineno: int, code: str, message: str, raw_line: str) -> None:
        digest = hashlib.sha256(raw_line.strip().encode("utf-8")).hexdigest()
        key = (rel_path, code, digest)
        if key in allow_index:
            matched_allow.update(allow_index[key])
            return
        findings.append(Finding(rel_path, lineno, code, message))

    for rel in _git_files(root):
        if _is_forbidden_secret_filename(rel):
            findings.append(Finding(rel, 1, "F001", "forbidden secret/key material filename tracked in repository"))
            continue

        fpath = root / rel
        if fpath.is_symlink() and not _is_within_root(fpath, root):
            findings.append(Finding(rel, 1, "S000", "symlink escapes repository root"))
            continue
        if not fpath.is_file():
            continue

        try:
            data = fpath.read_bytes()
        except OSError as exc:
            findings.append(Finding(rel, 1, "S000", f"unreadable file: {exc}"))
            continue

        if b"\x00" in data[:8192]:
            if fpath.suffix.lower() not in APPROVED_BINARY_EXTS:
                findings.append(Finding(rel, 1, "S000", "unapproved binary file requires review"))
            continue

        if len(data) > MAX_TEXT_FILE_BYTES:
            findings.append(Finding(rel, 1, "S000", "text file exceeds 2 MiB scan threshold"))
            continue

        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            findings.append(Finding(rel, 1, "S000", "file is not valid UTF-8"))
            continue

        if text.startswith("\ufeff"):
            text = text[1:]

        lines = text.splitlines()
        for lineno, line in enumerate(lines, start=1):
            # Never include matched text or source line snippets in finding messages.
            if PEM_RE.search(line):
                _record(rel, lineno, "S001", "PEM private key header detected", line)
            if GH_TOKEN_RE.search(line):
                _record(rel, lineno, "S002", "GitHub token pattern detected", line)
            if CLOUD_AK_RE.search(line):
                _record(rel, lineno, "S003", "cloud access key pattern detected", line)
            if JWT_RE.search(line):
                _record(rel, lineno, "S004", "JWT token pattern detected", line)
            if ZMQ_CURVE_RE.search(line):
                _record(rel, lineno, "S005", "ZMQ CURVE Z85 secret key pattern detected", line)

            for m in QUOTED_CRED_RE.finditer(line):
                if not _is_safe_cred_value(m.group("v")):
                    _record(rel, lineno, "S006", "quoted credential literal detected", line)
                    break

            for m in ENV_CRED_RE.finditer(line):
                if not _is_safe_cred_value(m.group("v")):
                    _record(rel, lineno, "S007", "environment-style credential literal detected", line)
                    break

            for m in DS_TOKEN_RE.finditer(line):
                if not _is_safe_cred_value(m.group("v")):
                    _record(rel, lineno, "S008", "external data-source token literal detected", line)
                    break

            for extra_pat in DATA_SOURCE_TOKEN_PATTERNS:
                if extra_pat.search(line):
                    _record(rel, lineno, "S008", "external data-source token pattern detected", line)
                    break

            for m in URL_CREDS_RE.finditer(line):
                frag = m.group(0)
                if "<" not in frag and "${" not in frag:
                    _record(rel, lineno, "S009", "URL with embedded credentials detected", line)
                    break

            for m in AUTH_HEADER_RE.finditer(line):
                if not _is_safe_cred_value(m.group("v")):
                    _record(rel, lineno, "S009", "Authorization credential header literal detected", line)
                    break

            acct_hit = False
            for m in ACCOUNT_KV_RE.finditer(line):
                if not _is_safe_account_value(m.group("v")):
                    acct_hit = True
                    break
            if not acct_hit:
                for m in ACCOUNT_ZH_RE.finditer(line):
                    if not _is_safe_account_value(m.group("v")):
                        acct_hit = True
                        break
            if acct_hit:
                _record(rel, lineno, "A001", "possible live numeric account identifier detected", line)

        # A002: single-line and multi-line allowed_accounts lists (bracket and YAML bullet forms)
        for m in ALLOWED_ACCOUNTS_BRACKET_RE.finditer(text):
            body = m.group("body")
            body_start = m.start("body")
            for item_m in ALLOWED_ACCOUNTS_ITEM_RE.finditer(body):
                if not _is_safe_account_value(item_m.group(0)):
                    abs_pos = body_start + item_m.start()
                    lineno = text.count("\n", 0, abs_pos) + 1
                    raw_line = lines[lineno - 1] if 0 < lineno <= len(lines) else ""
                    _record(rel, lineno, "A002", "possible live numeric account in allowed_accounts list", raw_line)

        in_yaml_accts = False
        yaml_indent = -1
        for lineno, line in enumerate(lines, start=1):
            stripped = line.lstrip()
            indent = len(line) - len(stripped)
            if re.match(r"(?i)^allowed_accounts\s*:\s*(?:#.*)?$", stripped):
                in_yaml_accts = True
                yaml_indent = indent
                continue
            if in_yaml_accts:
                if not stripped or stripped.startswith("#"):
                    continue
                if indent > yaml_indent and stripped.startswith("-"):
                    for item_m in ALLOWED_ACCOUNTS_ITEM_RE.finditer(stripped[1:]):
                        if not _is_safe_account_value(item_m.group(0)):
                            _record(rel, lineno, "A002", "possible live numeric account in allowed_accounts list", line)
                            break
                else:
                    in_yaml_accts = False

    for idx, entry in enumerate(allow_entries):
        if idx not in matched_allow:
            findings.append(
                Finding(
                    "tools/secret_allowlist.toml",
                    1,
                    "S099",
                    f"stale secret allowlist entry for path='{entry['path']}' rule='{entry['rule']}'",
                )
            )

    return _dedupe_findings(findings)


# ---------------------------------------------------------------------------
# 7. drift — schemas/ and golden/ regeneration drift framework (doc/01 §5)
# ---------------------------------------------------------------------------


def _collect_tree_bytes(base: Path) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    if not base.is_dir():
        return result
    for fpath in sorted(base.rglob("*")):
        if fpath.is_file():
            rel = fpath.relative_to(base).as_posix()
            result[rel] = fpath.read_bytes()
    return result


def _first_diff_offset(a: bytes, b: bytes) -> int:
    limit = min(len(a), len(b))
    for i in range(limit):
        if a[i] != b[i]:
            return i
    return limit


def _output_matches(rel_path: str, declared: list[str]) -> bool:
    for out in declared:
        if out.endswith("/"):
            if rel_path.startswith(out):
                return True
        elif rel_path == out:
            return True
    return False


def check_drift(root: Path) -> list[Finding]:
    findings: list[Finding] = []
    root_toml = _load_toml(root / "pyproject.toml")
    generators = root_toml.get("tool", {}).get("qp-gates", {}).get("drift", {}).get("generators", [])
    if not isinstance(generators, list):
        raise GateInternalError("[tool.qp-gates.drift.generators] must be a list")

    owned_files: set[str] = set()
    gen_env = dict(os.environ)
    gen_env["PYTHONHASHSEED"] = "0"
    gen_env["TZ"] = "UTC"
    gen_env["PYTHONUTF8"] = "1"

    for gen in generators:
        if not isinstance(gen, dict):
            raise GateInternalError("drift generator entry must be a table")
        gen_id = str(gen.get("id", "<unnamed>"))
        argv = gen.get("argv", [])
        outputs = gen.get("outputs", [])
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise GateInternalError(f"drift generator '{gen_id}' has invalid argv")
        if not isinstance(outputs, list) or not all(isinstance(o, str) for o in outputs):
            raise GateInternalError(f"drift generator '{gen_id}' has invalid outputs")

        norm_outputs: list[str] = []
        for out in outputs:
            o = out.replace("\\", "/")
            if o.startswith("/") or ".." in PurePosixPath(o).parts:
                raise GateInternalError(f"drift generator '{gen_id}' output '{out}' must be repo-relative")
            norm_outputs.append(o)

        with tempfile.TemporaryDirectory() as tmp1_str, tempfile.TemporaryDirectory() as tmp2_str:
            tmp1 = Path(tmp1_str)
            tmp2 = Path(tmp2_str)
            runs_ok = True
            for run_idx, tmp_dir in enumerate((tmp1, tmp2), start=1):
                cmd = [sys.executable, *argv, "--out-dir", str(tmp_dir)]
                try:
                    proc = subprocess.run(  # noqa: S603
                        cmd,
                        cwd=root,
                        env=gen_env,
                        capture_output=True,
                        timeout=300,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    findings.append(
                        Finding("pyproject.toml", 1, "D006", f"drift generator '{gen_id}' timed out on run {run_idx}")
                    )
                    runs_ok = False
                    break
                if proc.returncode != 0:
                    findings.append(
                        Finding(
                            "pyproject.toml",
                            1,
                            "D006",
                            f"drift generator '{gen_id}' failed (rc={proc.returncode}) on run {run_idx}",
                        )
                    )
                    runs_ok = False
                    break

            if not runs_ok:
                continue

            tree1 = _collect_tree_bytes(tmp1)
            tree2 = _collect_tree_bytes(tmp2)
            if tree1 != tree2:
                findings.append(
                    Finding("pyproject.toml", 1, "D005", f"drift generator '{gen_id}' output is non-deterministic")
                )

            regen_hint = f"python {' '.join(argv)} --out-dir ."

            # Check undeclared outputs (D003) and compare produced files against repo (D001 / D004).
            for rel_out, gen_bytes in sorted(tree1.items()):
                if not _output_matches(rel_out, norm_outputs):
                    findings.append(
                        Finding(rel_out, 1, "D003", f"generator '{gen_id}' produced undeclared output '{rel_out}'")
                    )
                    continue
                owned_files.add(rel_out)
                repo_file = root / rel_out
                if not repo_file.is_file():
                    findings.append(Finding(rel_out, 1, "D001", f"generated output missing in repo; run: {regen_hint}"))
                else:
                    repo_bytes = repo_file.read_bytes()
                    if repo_bytes != gen_bytes:
                        offset = _first_diff_offset(repo_bytes, gen_bytes)
                        findings.append(
                            Finding(
                                rel_out,
                                1,
                                "D004",
                                f"generated output drifted at byte offset {offset}; regenerate with: {regen_hint}",
                            )
                        )

            # Check declared exact file outputs were produced and exist in repo (D001).
            for decl in norm_outputs:
                if not decl.endswith("/"):
                    owned_files.add(decl)
                    if decl not in tree1:
                        findings.append(
                            Finding(decl, 1, "D001", f"generator '{gen_id}' did not produce declared output '{decl}'")
                        )
                    elif not (root / decl).is_file():
                        findings.append(Finding(decl, 1, "D001", f"declared output missing in repo; run: {regen_hint}"))

    # D002: any unowned files under schemas/ or golden/ (README.md exempted).
    for managed_dir_name in ("schemas", "golden"):
        managed_dir = root / managed_dir_name
        if not managed_dir.is_dir():
            continue
        for fpath in sorted(managed_dir.rglob("*")):
            if not fpath.is_file():
                continue
            if fpath.name == "README.md":
                continue
            rel = _rel_posix(fpath, root)
            if rel not in owned_files:
                findings.append(
                    Finding(
                        rel,
                        1,
                        "D002",
                        f"unowned file under {managed_dir_name}/ not produced by any registered generator",
                    )
                )

    return _dedupe_findings(findings)


def _dedupe_findings(findings: list[Finding]) -> list[Finding]:
    unique = sorted(set(findings), key=lambda f: (f.path, f.line, f.code, f.message))
    return unique


CHECKS: dict[str, Check] = {
    "meta": check_meta,
    "policy": check_policy,
    "closure": check_closure,
    "strategies-ast": check_strategies_ast,
    "lock": check_lock,
    "secrets": check_secrets,
    "drift": check_drift,
}


def run_all(root: Path, *, online: bool = False) -> list[Finding]:
    all_findings: list[Finding] = []
    for name, fn in CHECKS.items():
        if name == "lock":
            all_findings.extend(check_lock(root, online=online))
        else:
            all_findings.extend(fn(root))
    return all_findings


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ci_gates.py", description="G1 supplementary CI gates.")
    parser.add_argument("--all", action="store_true", help="Run all registered checks.")
    parser.add_argument(
        "--check",
        action="append",
        choices=list(CHECKS.keys()),
        default=[],
        help="Run a specific check (repeatable).",
    )
    parser.add_argument("--list", action="store_true", help="List all registered check names.")
    parser.add_argument(
        "--online",
        action="store_true",
        help="For lock check: verify SDK release SHA256SUMS over HTTPS.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root directory (defaults to parent of tools/).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.list:
        for name in CHECKS:
            sys.stdout.write(f"{name}\n")
        return 0

    selected: list[str] = list(CHECKS.keys()) if args.all else list(dict.fromkeys(args.check))
    if not selected:
        parser.print_usage(sys.stderr)
        return 2

    root = args.root.resolve()
    any_fail = False
    try:
        for name in selected:
            res = check_lock(root, online=args.online) if name == "lock" else CHECKS[name](root)
            res = _dedupe_findings(res)
            for item in res:
                sys.stdout.write(f"{item.path}:{item.line}: {item.code} {item.message}\n")
            status = "FAIL" if res else "PASS"
            sys.stdout.write(f"GATE {name} {status} ({len(res)} findings)\n")
            if res:
                any_fail = True
    except GateInternalError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 2
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"INTERNAL ERROR: {exc}\n")
        return 2

    return 1 if any_fail else 0


if __name__ == "__main__":
    sys.exit(main())
