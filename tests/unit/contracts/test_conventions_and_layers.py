"""Structural invariants for qp-contracts: struct conventions, internal DAG, ports, and import hygiene."""

from __future__ import annotations

import ast
import importlib
import inspect
import pkgutil
import subprocess
import sys
import typing
from pathlib import Path
from types import UnionType

import msgspec
import pytest

import qp_contracts
from qp_contracts.ctl.actions import StrictParams
from qp_contracts.model.base import QpStruct
from qp_contracts.ports.broker import BrokerPort
from qp_contracts.ports.control import ExecControlPort
from qp_contracts.ports.monitor import MonitorEventPort

REPO_ROOT = Path(__file__).resolve().parents[3]
CONTRACTS_SRC = REPO_ROOT / "packages" / "qp-contracts" / "src" / "qp_contracts"


def _iter_contract_modules() -> list[str]:
    names: list[str] = ["qp_contracts"]
    for mod in pkgutil.walk_packages([str(CONTRACTS_SRC)], prefix="qp_contracts."):
        names.append(mod.name)
    return sorted(names)


def _walk_type_atoms(tp: object) -> list[object]:
    origin = typing.get_origin(tp)
    if origin is typing.Annotated:
        args = typing.get_args(tp)
        return _walk_type_atoms(args[0]) if args else []
    if origin is None:
        return [tp]
    out: list[object] = [origin]
    for arg in typing.get_args(tp):
        out.extend(_walk_type_atoms(arg))
    return out


def _check_no_multi_str_union(tp: object, *, loc: str) -> None:
    origin = typing.get_origin(tp)
    if origin is typing.Annotated:
        args = typing.get_args(tp)
        if args:
            _check_no_multi_str_union(args[0], loc=loc)
        return
    if origin in (typing.Union, UnionType):
        str_branches = 0
        for arg in typing.get_args(tp):
            base = typing.get_args(arg)[0] if typing.get_origin(arg) is typing.Annotated else arg
            if base is str:
                str_branches += 1
            _check_no_multi_str_union(arg, loc=loc)
        assert str_branches <= 1, f"{loc} has multi-str Union: {tp!r}"
        return
    for arg in typing.get_args(tp):
        _check_no_multi_str_union(arg, loc=loc)


def test_all_structs_follow_conventions() -> None:
    checked = 0
    for mod_name in _iter_contract_modules():
        mod = importlib.import_module(mod_name)
        for name, obj in inspect.getmembers(mod, inspect.isclass):
            if obj.__module__ != mod_name:
                continue
            if not issubclass(obj, msgspec.Struct) or obj in (QpStruct, StrictParams):
                continue
            if name.startswith("_"):
                continue
            checked += 1
            cfg = obj.__struct_config__
            assert cfg.frozen is True, f"{mod_name}.{name} must be frozen=True"
            sig = inspect.signature(obj)
            for p_name, param in sig.parameters.items():
                assert param.kind is inspect.Parameter.KEYWORD_ONLY, f"{mod_name}.{name}.{p_name} must be kw_only=True"
            if issubclass(obj, StrictParams):
                assert cfg.forbid_unknown_fields is True, f"{mod_name}.{name} must forbid_unknown_fields=True"
            else:
                assert cfg.omit_defaults is True, f"{mod_name}.{name} must have omit_defaults=True"
                assert cfg.forbid_unknown_fields is False, f"{mod_name}.{name} must allow forward-compat fields"

            hints = typing.get_type_hints(obj, include_extras=True)
            for field_name, hint in hints.items():
                loc = f"{mod_name}.{name}.{field_name}"
                atoms = _walk_type_atoms(hint)
                assert float not in atoms, f"float forbidden in {loc}: {hint!r}"
                assert list not in atoms, f"list forbidden in {loc}: {hint!r}"
                if frozenset in atoms:
                    assert mod_name == "qp_contracts.model.caps", f"frozenset only allowed in model.caps, found {loc}"
                _check_no_multi_str_union(hint, loc=loc)
    assert checked >= 80, f"expected >= 80 public Structs, checked {checked}"


# Internal module rank per doc/02 §1 (higher rank may import strictly lower or same-subpackage)
_LAYER_RANK: dict[str, int] = {
    "ids": 0,
    "money": 1,
    "enums": 2,
    "model": 3,
    "canonical": 4,
    "rules": 4,
    "algo": 4,
    "lifecycle": 4,
    "wire": 4,
    "ports": 5,
    "strategy_api": 6,
    "link": 6,
    "ctl": 6,
}


def _imported_subpackages(py_path: Path) -> set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    rel = py_path.relative_to(CONTRACTS_SRC)
    cur_parts = list(rel.with_suffix("").parts)
    if cur_parts and cur_parts[-1] == "__init__":
        cur_parts = cur_parts[:-1]

    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("qp_contracts."):
                    targets.add(alias.name.split(".")[1])
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                base = cur_parts[: max(0, len(cur_parts) - (node.level - 1))]
                if node.module:
                    parts = [*base, *node.module.split(".")]
                    if parts:
                        targets.add(parts[0])
                elif base:
                    targets.add(base[0])
            elif node.module and node.module.startswith("qp_contracts."):
                targets.add(node.module.split(".")[1])
            elif node.module == "qp_contracts":
                for alias in node.names:
                    if alias.name in _LAYER_RANK:
                        targets.add(alias.name)
    return targets


def test_internal_dependency_dag_and_ctl_isolation() -> None:
    for py_path in sorted(CONTRACTS_SRC.rglob("*.py")):
        rel = py_path.relative_to(CONTRACTS_SRC)
        top = rel.parts[0].removesuffix(".py")
        if top == "__init__":
            continue
        assert top in _LAYER_RANK, f"unclassified top module: {top}"
        src_rank = _LAYER_RANK[top]
        deps = _imported_subpackages(py_path)
        for dep in deps:
            if dep == top:
                continue
            assert dep in _LAYER_RANK, f"unknown dep {dep} in {rel}"
            assert _LAYER_RANK[dep] < src_rank, f"layer violation: {rel} (rank {src_rank}) imports {dep}"
        if top == "ctl":
            assert "link" not in deps and "ports" not in deps, f"ctl must never import link/ports: {rel}"
        if top == "wire":
            assert not (deps & {"link", "ctl", "ports", "rules"}), f"wire must stay protocol-neutral: {rel}"


def test_ports_layout_and_capability_boundaries() -> None:
    ports_init = CONTRACTS_SRC / "ports" / "__init__.py"
    assert ports_init.read_bytes() == b"", "ports/__init__.py MUST remain 0 bytes (doc/01 C005)"

    mon_methods = {
        n for n, _ in inspect.getmembers(MonitorEventPort, predicate=inspect.isfunction) if not n.startswith("_")
    }
    assert not (mon_methods & {"place", "cancel", "submit", "withdraw", "freeze", "unfreeze"}), mon_methods

    ctl_methods = {
        n for n, _ in inspect.getmembers(ExecControlPort, predicate=inspect.isfunction) if not n.startswith("_")
    }
    assert ctl_methods == {"freeze"}, f"ExecControlPort must expose ONLY freeze(), got {ctl_methods}"

    broker_methods = {
        n for n, _ in inspect.getmembers(BrokerPort, predicate=inspect.isfunction) if not n.startswith("_")
    }
    assert {"place", "cancel", "caps"}.issubset(broker_methods), broker_methods


@pytest.mark.parametrize(
    "forbidden",
    ["qmt_gateway", "zmq", "sqlite3", "starlette", "uvicorn", "h11", "anyio", "pandas", "numpy"],
)
def test_isolated_import_hygiene(forbidden: str) -> None:
    modules = _iter_contract_modules()
    code = (
        "import importlib, sys\n"
        f"for m in {modules!r}:\n"
        "    importlib.import_module(m)\n"
        f"assert {forbidden!r} not in sys.modules, f'unexpected module loaded: {forbidden}'\n"
    )
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert qp_contracts.__version__ == "0.1.0.dev0"
