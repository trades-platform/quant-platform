"""Build the immutable service venv `<qp_home>/app/<ver>` (venv-qp, doc/01 §4.1/§4.2).

    uv run python tools/build_venvs.py --home <qp_home> [--version <ver>] [--base-python <path>]
        [--include-sim] [--with-split] [--offline --wheelhouse <dir>] [--fetch-deps --platform P ...] [--activate]

Reuses `tools/release_wheelhouse.py` (wheel builds, `uv export` locks, merge, deps download) and
`qp_cli.deploy.builder` (venv creation, hashed `--no-deps` install, dist-info inventory); never builds strategy
wheels or strategy environments.

1. `ver` defaults to `<qp-cli version>+g<HEAD sha12>`. An existing `app/<ver>` is verified with the `qp_boot`
   algorithm: `reused` when it passes, exit 73 otherwise; it is never modified in place.
2. Workspace wheels (`qp-contracts`, `qp-exec`, `qp-broker-qmt`, `qp-data`, `qp-monitor`, `qp-cli`, `qp-web`, and
   `qp-broker-sim` only with `--include-sim`) are built with SOURCE_DATE_EPOCH into `app/.work-<pid>/wheels`
   (scratch next to the stage: `uv venv` needs an empty directory).
3. Lock = `uv export` of `qp-cli` + `qp-web[server]` (+ `qp-broker-qmt[split]` with `--with-split`), merged:
   third-party only; the pinned `qmt-gateway-sdk` comes as a direct-URL line. There is no `tickflow` extra.
4. `--offline`: every direct-URL line is rewritten to `file://<wheelhouse>/deps/<file>` once that file exists and
   hashes to one of the line's hashes; otherwise exit 1 (stage removed) -- an `https://` line never reaches an
   offline install. `--fetch-deps` first downloads the lock's wheels into `<wheelhouse>/deps` per `--platform`.
5. The venv `app/.stage-<pid>` is created from `--base-python`; the lock and the local wheels (hashed direct
   references) are installed with `--require-hashes --no-deps` (offline: `--offline --no-index --find-links`).
6. Fail-closed invariants: no `qp-strategies` distribution or `quant_platform.strategies` entry point, no
   `qmt-gateway` server package, no `qp-broker-sim` unless `--include-sim`.
7. `qp_boot.py` is copied into the stage; `manifest.json` = `{schema: qp-app-manifest/1, version, qp_boot_sha256,
   distributions, base_python, built_us}`.
8. The stage is renamed to `app/<ver>`. Only `--activate` (operator action) atomically rewrites `app/CURRENT`;
   older `app/<ver>` dirs stay for manual rollback.
Exit codes: 0 built/reused, 1 build or invariant failure, 2 usage, 73 existing dir fails verification.
"""

from __future__ import annotations

import argparse
import configparser
import importlib.util
import json
import os
import re
import shutil
import sys
import time
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import unquote, urlparse

from qp_cli.deploy.builder import Installer, InstallPlan, UvInstaller, installed_distributions, site_packages
from qp_cli.deploy.wheelhouse import LockedRequirement, LockFile, file_sha256, normalize_name

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS = Path(__file__).resolve().parent
APP_PACKAGES: tuple[str, ...] = (
    "qp-contracts",
    "qp-exec",
    "qp-broker-qmt",
    "qp-data",
    "qp-monitor",
    "qp-cli",
    "qp-web",
)
SIM_PACKAGE = "qp-broker-sim"
FORBIDDEN_DISTS: tuple[str, ...] = ("qp-strategies", "qmt-gateway")
STRATEGY_GROUP = "quant_platform.strategies"
APP_MANIFEST_SCHEMA = "qp-app-manifest/1"
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_MISMATCH = 73
_DIRECT_URL_RE = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[^\]]*\])?)\s*@\s*(?P<url>\S+)(?P<rest>.*)$")
_ANY_URL_RE = re.compile(r"@\s*(?P<url>[A-Za-z][A-Za-z0-9+.-]*://\S+)")


class BuildFailed(RuntimeError):
    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code = code


def _load_tool(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, TOOLS / f"{name}.py")
    if spec is None or spec.loader is None:
        raise BuildFailed(EXIT_FAILED, f"cannot load tools/{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, mod)
    spec.loader.exec_module(mod)
    return mod


def load_release() -> ModuleType:
    """`tools/release_wheelhouse.py` (wheel builds, lock export/merge, deps download)."""
    return sys.modules.get("release_wheelhouse") or _load_tool("release_wheelhouse")


def load_qp_boot() -> ModuleType:
    """`tools/qp_boot.py` (the manifest verification algorithm the boot itself applies)."""
    return sys.modules.get("qp_boot") or _load_tool("qp_boot")


def default_version(run: Callable[..., str]) -> str:
    doc = tomllib.loads((REPO_ROOT / "packages" / "qp-cli" / "pyproject.toml").read_text(encoding="utf-8"))
    sha = run(["git", "rev-parse", "--short=12", "HEAD"], None).strip()
    if not re.fullmatch(r"[0-9a-f]{12}", sha):
        raise BuildFailed(EXIT_FAILED, f"cannot read the HEAD commit (got {sha!r})")
    return f"{doc['project']['version']}+g{sha}"


def lock_requirements(release: ModuleType, *, run: Callable[..., str], with_split: bool) -> tuple[Any, ...]:
    texts = [
        release.export_lock("qp-cli", run=run),
        release.export_lock("qp-web", run=run, extras=("server",)),
    ]
    if with_split:
        texts.append(release.export_lock("qp-broker-qmt", run=run, extras=("split",)))
    reqs: tuple[Any, ...] = release.merge_locks(texts)
    return reqs


def offline_rewrite(reqs: Sequence[LockedRequirement], deps_dir: Path) -> list[str]:
    """Lock lines with every direct-URL reference pointed at a hash-verified local wheel in `deps_dir`."""
    lines: list[str] = []
    for req in reqs:
        m = _DIRECT_URL_RE.match(req.line)
        if m is None:
            lines.append(req.line)
            continue
        url = m.group("url")
        if url.startswith("file://"):
            lines.append(req.line)
            continue
        fname = unquote(urlparse(url).path.rsplit("/", 1)[-1])
        if not fname or fname in (".", "..") or "/" in fname or "\\" in fname:
            raise BuildFailed(EXIT_FAILED, f"{req.name}: cannot derive a wheel file name from {url!r}")
        local = deps_dir / fname
        if not local.is_file():
            raise BuildFailed(EXIT_FAILED, f"{req.name}: {local.name} is missing from {deps_dir}")
        sha = file_sha256(local)
        if sha not in req.hashes:
            raise BuildFailed(EXIT_FAILED, f"{req.name}: {local.name} (sha256 {sha}) matches no hash of its lock line")
        lines.append(f"{m.group('name')} @ {local.resolve().as_uri()}{m.group('rest')}")
    for line in lines:
        hit = _ANY_URL_RE.search(line)
        if hit is not None and not hit.group("url").startswith("file://"):
            raise BuildFailed(EXIT_FAILED, f"offline lock still references {hit.group('url')!r}")
    return lines


def _entry_point_groups(info: Path) -> set[str]:
    eps = info / "entry_points.txt"
    if not eps.is_file():
        return set()
    parser = configparser.ConfigParser(interpolation=None, delimiters=("=",))
    try:
        parser.read_string(eps.read_text(encoding="utf-8"))
    except (configparser.Error, UnicodeDecodeError):
        return {"<unreadable>"}
    return set(parser.sections())


def check_invariants(root: Path, *, include_sim: bool) -> list[str]:
    names = {normalize_name(d["name"]) for d in installed_distributions(root)}
    problems = [f"forbidden distribution {n}" for n in FORBIDDEN_DISTS if n in names]
    if not include_sim and SIM_PACKAGE in names:
        problems.append(f"{SIM_PACKAGE} installed without --include-sim")
    for info in sorted(site_packages(root).glob("*.dist-info")):
        if STRATEGY_GROUP in _entry_point_groups(info):
            problems.append(f"{info.name} declares {STRATEGY_GROUP} entry points")
    return problems


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def activate(home: Path, version: str) -> None:
    """Atomically point `app/CURRENT` at a verified `app/<version>`."""
    _write_atomic(home / "app" / "CURRENT", version + "\n")


def build_app(
    home: Path,
    *,
    version: str | None,
    base_python: str | None,
    include_sim: bool,
    with_split: bool,
    offline: bool,
    wheelhouse: Path | None,
    fetch_deps: bool,
    platforms: Sequence[str],
    python_version: str,
    do_activate: bool,
    run: Callable[..., str],
    installer: Installer | None = None,
) -> dict[str, Any]:
    release = load_release()
    qp_boot = load_qp_boot()
    ver = version or default_version(run)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+_-]{0,127}", ver):
        raise BuildFailed(EXIT_USAGE, f"invalid version {ver!r}")
    if wheelhouse is None and (fetch_deps or offline):
        raise BuildFailed(EXIT_USAGE, f"{'--fetch-deps' if fetch_deps else '--offline'} needs --wheelhouse")
    apps = home / "app"
    final = apps / ver
    if final.exists():
        problems = qp_boot.verify_root(final, "app")
        if problems:
            raise BuildFailed(EXIT_MISMATCH, f"app/{ver} exists but fails verification: {problems[0]}")
        if do_activate:
            activate(home, ver)
        return {"status": "reused", "version": ver, "root": str(final), "activated": do_activate}
    apps.mkdir(parents=True, exist_ok=True)
    stage = apps / f".stage-{os.getpid()}"
    work = apps / f".work-{os.getpid()}"
    for d in (stage, work):
        shutil.rmtree(d, ignore_errors=True)
    try:
        epoch = release.source_date_epoch(run)
        packages = (*APP_PACKAGES, SIM_PACKAGE) if include_sim else APP_PACKAGES
        wheels = [release.build_package(p, work / "wheels", run=run, epoch=epoch) for p in packages]
        reqs = lock_requirements(release, run=run, with_split=with_split)
        lock_path = work / "requirements.lock.txt"
        lock_path.write_text("".join(f"{r.line}\n" for r in reqs), encoding="utf-8")
        deps_dir = None if wheelhouse is None else wheelhouse / "deps"
        if fetch_deps and wheelhouse is not None:
            lock = LockFile(path=lock_path, sha256=file_sha256(lock_path), requirements=tuple(reqs))
            release.download_deps(wheelhouse, lock, platforms, python_version, run=run)
        if offline and deps_dir is not None:
            lines = offline_rewrite(reqs, deps_dir)
        else:
            lines = [r.line for r in reqs]
        local = [f"{w.dist} @ {w.path.resolve().as_uri()} --hash=sha256:{w.sha256}" for w in wheels]
        req_file = work / "requirements.install.txt"
        req_file.write_text("\n".join([*local, *lines]) + "\n", encoding="utf-8")

        inst = installer or UvInstaller(base_python=base_python)
        inst.create(stage, cancelled=lambda: False)
        plan = InstallPlan(req_file, "offline" if offline else "online", wheelhouse or work / "wheels")
        inst.install(stage, plan, cancelled=lambda: False)

        problems = check_invariants(stage, include_sim=include_sim)
        if problems:
            raise BuildFailed(EXIT_FAILED, "invariant violated: " + "; ".join(problems))
        shutil.copy2(TOOLS / "qp_boot.py", stage / "qp_boot.py")
        shutil.copy2(lock_path, stage / "requirements.lock.txt")
        manifest = {
            "schema": APP_MANIFEST_SCHEMA,
            "version": ver,
            "qp_boot_sha256": file_sha256(stage / "qp_boot.py"),
            "distributions": installed_distributions(stage),
            "base_python": base_python or getattr(sys, "_base_executable", None) or sys.executable,
            "built_us": time.time_ns() // 1000,
        }
        (stage / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=1), encoding="utf-8")
        problems = qp_boot.verify_root(stage, "app")
        if problems:
            raise BuildFailed(EXIT_FAILED, f"stage fails its own verification: {problems[0]}")
        os.replace(stage, final)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if do_activate:
        activate(home, ver)
    return {
        "status": "built",
        "version": ver,
        "root": str(final),
        "activated": do_activate,
        "wheels": [w.to_json() for w in wheels],
        "lock_requirements": [r.name for r in reqs],
        "distributions": manifest["distributions"],
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="build_venvs", description="Build the immutable service venv app/<ver>.")
    p.add_argument("--home", type=Path, required=True, help="<qp_home>")
    p.add_argument("--version", default=None, help="default: <qp-cli version>+g<HEAD sha12>")
    p.add_argument("--base-python", default=None, help="base interpreter of the venv (default: this one's base)")
    p.add_argument("--include-sim", action="store_true", help="also install qp-broker-sim (sim/test builds)")
    p.add_argument("--with-split", action="store_true", help="install qp-broker-qmt[split] (zmq quote channel)")
    p.add_argument("--offline", action="store_true", help="install from --wheelhouse only (no index access)")
    p.add_argument("--wheelhouse", type=Path, default=None, help="wheelhouse holding deps/ (offline / fetch)")
    p.add_argument("--fetch-deps", action="store_true", help="download the lock's wheels into <wheelhouse>/deps")
    p.add_argument("--platform", action="append", default=None, help="pip platform tag for --fetch-deps")
    p.add_argument("--python-version", default="3.12", help="target CPython version for --fetch-deps")
    p.add_argument("--activate", action="store_true", help="atomically point app/CURRENT at this version")
    return p


def main(argv: Sequence[str] | None = None, *, run: Callable[..., str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else 0
    try:
        release = load_release()
        summary = build_app(
            args.home.resolve(),
            version=args.version,
            base_python=args.base_python,
            include_sim=args.include_sim,
            with_split=args.with_split,
            offline=args.offline,
            wheelhouse=None if args.wheelhouse is None else args.wheelhouse.resolve(),
            fetch_deps=args.fetch_deps,
            platforms=tuple(args.platform or release.DEFAULT_PLATFORMS),
            python_version=args.python_version,
            do_activate=args.activate,
            run=run or release.subprocess_runner(REPO_ROOT),
        )
    except BuildFailed as exc:
        sys.stderr.write(f"build_venvs: {exc}\n")
        return exc.code
    except Exception as exc:
        sys.stderr.write(f"build_venvs: {type(exc).__name__}: {exc}\n")
        return EXIT_FAILED
    sys.stdout.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
