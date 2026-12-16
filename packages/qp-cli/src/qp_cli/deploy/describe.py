"""`describe` / `check-params`, executed *inside* a sealed environment (doc/06 §5.1-5.2, doc/01 §4.2).

    <env python> -I -m qp_cli.deploy.describe --root <env root>
    <env python> -I -m qp_cli.deploy.describe --root <env root> --check-params --entry-point E --params-file F

Before touching any strategy, provenance is verified against the root's `manifest.json`: `qp_contracts`,
`qp_cli`, `msgspec` and every strategy entry module must be loaded from inside the root, and every manifest
distribution must resolve (same version) from inside the root. A missing manifest or any mismatch exits with
`MANIFEST_MISMATCH`. Only stdlib, msgspec and qp_contracts are imported (qp-cli is installed `--no-deps`).
"""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from qp_cli import exitcodes

CORE_MODULES: tuple[str, ...] = ("qp_contracts", "qp_cli", "msgspec")


class ProvenanceError(RuntimeError):
    pass


def _module_root(name: str) -> Path:
    mod = importlib.import_module(name)
    origin = getattr(mod, "__file__", None)
    if origin is None:
        raise ProvenanceError(f"module {name} has no file origin")
    return Path(origin).resolve()


def load_manifest(root: Path) -> dict[str, Any]:
    try:
        data = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ProvenanceError(f"{root} has no readable manifest.json") from None
    if not isinstance(data, dict):
        raise ProvenanceError("manifest.json must be an object")
    return data


def verify_provenance(root: Path, manifest: dict[str, Any], modules: Sequence[str] = CORE_MODULES) -> None:
    base = root.resolve()
    for name in modules:
        path = _module_root(name)
        if not path.is_relative_to(base):
            raise ProvenanceError(f"module {name} loaded from outside the selected root")
    dists = manifest.get("distributions")
    if not isinstance(dists, list):
        raise ProvenanceError("manifest.json lacks a distributions list")
    for entry in dists:
        name, version = str(entry.get("name", "")), str(entry.get("version", ""))
        try:
            dist = importlib.metadata.distribution(name)
        except importlib.metadata.PackageNotFoundError:
            raise ProvenanceError(f"manifest distribution {name} is not importable") from None
        if dist.version != version:
            raise ProvenanceError(f"distribution {name} version {dist.version} != manifest {version}")
        location = Path(str(dist.locate_file(""))).resolve()
        if not location.is_relative_to(base):
            raise ProvenanceError(f"distribution {name} resolves outside the selected root")


def _entry_points() -> list[importlib.metadata.EntryPoint]:
    from qp_contracts.strategy_api import STRATEGY_ENTRY_POINT_GROUP

    return sorted(importlib.metadata.entry_points(group=STRATEGY_ENTRY_POINT_GROUP), key=lambda e: e.name)


def describe_entry_point(ep: importlib.metadata.EntryPoint, root: Path | None) -> dict[str, Any]:
    import msgspec

    from qp_cli.host.loader import check_entry_object
    from qp_contracts.canonical import full_canonical_json
    from qp_contracts.strategy_api import STRATEGY_API_VERSION, params_json_schema, resolve_trigger_plan

    obj = check_entry_object(ep.load(), ep.name)
    if root is not None:
        verify_provenance(root, {"distributions": []}, (ep.module,))
    out: dict[str, Any] = {
        "name": ep.name,
        "value": ep.value,
        "dist": ep.dist.name if ep.dist is not None else None,
        "api_version": STRATEGY_API_VERSION,
        "required_api_version": getattr(obj, "required_api_version", None),
        "params_schema": params_json_schema(obj.Params),
        "has_trigger_plan": callable(getattr(obj, "trigger_plan", None)),
        "default_params": None,
        "trigger_plan": None,
    }
    try:
        defaults = obj.Params()
    except TypeError:
        return out
    out["default_params"] = full_canonical_json(defaults).decode("utf-8")
    try:
        resolved = resolve_trigger_plan(obj, defaults)
    except Exception as exc:
        out["trigger_plan"] = {"error": f"{type(exc).__name__}: {exc}"}
        return out
    out["trigger_plan"] = {
        "plan": msgspec.to_builtins(resolved.plan),
        "plan_hash": resolved.plan_hash,
        "summary": msgspec.to_builtins(resolved.summary),
        "capabilities": list(resolved.capabilities),
        "warnings": list(resolved.warnings),
    }
    return out


def describe(root: Path | None) -> dict[str, Any]:
    from qp_contracts.strategy_api import STRATEGY_API_VERSION

    return {
        "api_version": STRATEGY_API_VERSION,
        "entry_points": [describe_entry_point(ep, root) for ep in _entry_points()],
    }


def check_params(entry_point: str, raw: bytes) -> dict[str, Any]:
    """Strict Params decode + trigger-plan normalization + capability check for one entry point."""
    import msgspec

    from qp_cli.host.loader import load_entry_point
    from qp_contracts.canonical import sha256_hex
    from qp_contracts.strategy_api import TriggerCapabilityError, resolve_trigger_plan, validate_strategy_params

    obj = load_entry_point(entry_point)
    try:
        params, canon, digest = validate_strategy_params(obj.Params, raw)
    except (msgspec.DecodeError, msgspec.ValidationError, ValueError, TypeError) as exc:
        return {"ok": False, "errors": [f"params: {exc}"], "warnings": []}
    try:
        resolved = resolve_trigger_plan(obj, params)
    except TriggerCapabilityError as exc:
        return {"ok": False, "errors": [f"{exc.code}: {exc}"], "warnings": [], "params_canonical": canon}
    return {
        "ok": True,
        "errors": [],
        "warnings": list(resolved.warnings),
        "params_canonical": canon,
        "params_hash": digest,
        "params_canonical_sha256": sha256_hex(canon.encode("utf-8")),
        "plan": msgspec.to_builtins(resolved.plan),
        "plan_hash": resolved.plan_hash,
        "summary": msgspec.to_builtins(resolved.summary),
        "capabilities": list(resolved.capabilities),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="qp-describe")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--check-params", action="store_true")
    parser.add_argument("--entry-point")
    parser.add_argument("--params-file", type=Path)
    args = parser.parse_args(argv)
    try:
        manifest = load_manifest(args.root)
        verify_provenance(args.root, manifest)
        if args.check_params:
            if not args.entry_point or args.params_file is None:
                parser.error("--check-params needs --entry-point and --params-file")
            result = check_params(args.entry_point, args.params_file.read_bytes())
        else:
            result = describe(args.root)
    except ProvenanceError as exc:
        sys.stderr.write(f"provenance check failed: {exc}\n")
        return exitcodes.MANIFEST_MISMATCH
    except Exception as exc:
        sys.stderr.write(f"describe failed: {type(exc).__name__}: {exc}\n")
        return exitcodes.FAILED
    sys.stdout.write(json.dumps(result, sort_keys=True) + "\n")
    return exitcodes.OK if result.get("ok", True) else exitcodes.REFUSED


if __name__ == "__main__":
    sys.exit(main())
