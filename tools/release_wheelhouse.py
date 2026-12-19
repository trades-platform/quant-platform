"""Release the static strategy wheelhouse consumed by `qp deploy build-env` (doc/06 §5.1/§5.2).

    uv run python tools/release_wheelhouse.py --out <qp_home>/wheelhouse \
        [--strategy-package qp-strategies] [--platform win_amd64 --platform manylinux_2_17_x86_64] \
        [--python-version 3.12] [--no-deps-download]

1. Host runtime wheels (`qp-contracts`, `qp-data`, `qp-cli`) are built into `<out>/.host-<pid>` with
   `SOURCE_DATE_EPOCH` = HEAD commit time, then swapped in for `<out>/host` (old dir renamed aside, staging renamed
   in, old dir deleted): `host/` always holds exactly one wheel per host package.
2. The strategy wheel is built into `<out>`.
3. Its lock `<wheel>.whl.lock.txt` is the union (deduplicated by normalized name) of `uv export --frozen --no-dev
   --no-emit-workspace` for the strategy package and for `qp-data`. Workspace packages stay out of the lock: they
   are supplied as local host wheels (which win in the builder) and their shas enter `env_id`. The written lock is
   verified with `qp_cli.deploy.wheelhouse.load_lock` (every line pinned and hashed, no options).
4. Unless `--no-deps-download`: the third-party wheels of the lock are fetched for each `--platform` with
   `pip download --only-binary :all: --no-deps --platform ...` into `<out>/deps` (the builder's offline
   `--find-links`); every downloaded file must hash to one of the lock's hashes. Caveat: dependencies with
   environment markers may need per-platform resolution (today the lock is only `msgspec`).
5. A JSON summary (wheels, shas, lock sha, dependency files) is printed on stdout.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from qp_cli.deploy.wheelhouse import (
    LockedRequirement,
    LockError,
    LockFile,
    WheelError,
    file_sha256,
    load_lock,
    normalize_name,
    parse_lock_text,
    wheel_metadata,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
HOST_PACKAGES: tuple[str, ...] = ("qp-contracts", "qp-data", "qp-cli")
# The host runtime installs qp-data without extras; its third-party closure joins the strategy's in the lock.
HOST_LOCK_PACKAGE = "qp-data"
DEFAULT_PLATFORMS: tuple[str, ...] = ("win_amd64", "manylinux_2_17_x86_64")
DEFAULT_PYTHON_VERSION = "3.12"

# run(argv, env) -> stdout; raises ReleaseError on a non-zero exit.
Runner = Callable[[Sequence[str], Mapping[str, str] | None], str]


class ReleaseError(RuntimeError):
    pass


def subprocess_runner(cwd: Path) -> Runner:
    def run(argv: Sequence[str], env: Mapping[str, str] | None) -> str:
        full_env = None if env is None else {**os.environ, **env}
        proc = subprocess.run(  # noqa: S603 -- fixed uv/git/pip argv built by this tool
            list(argv), cwd=cwd, env=full_env, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False
        )
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "")[-2000:]
            raise ReleaseError(f"{' '.join(argv[:3])} ... exited {proc.returncode}: {tail}")
        return proc.stdout

    return run


@dataclass(frozen=True, slots=True)
class BuiltWheel:
    path: Path
    dist: str
    version: str
    sha256: str

    def to_json(self) -> dict[str, str]:
        return {"wheel": self.path.name, "dist": self.dist, "version": self.version, "sha256": self.sha256}


def source_date_epoch(run: Runner) -> str:
    """HEAD commit time: identical sources rebuild into identical wheels."""
    out = run(["git", "log", "-1", "--format=%ct", "HEAD"], None).strip()
    if not out.isdigit():
        raise ReleaseError(f"cannot read the HEAD commit time (got {out!r})")
    return out


def _wheel(path: Path) -> BuiltWheel:
    try:
        meta = wheel_metadata(path)
    except WheelError as exc:
        raise ReleaseError(str(exc)) from None
    return BuiltWheel(path=path, dist=meta.dist_name, version=meta.version, sha256=file_sha256(path))


def build_package(package: str, out_dir: Path, *, run: Runner, epoch: str) -> BuiltWheel:
    """`uv build --package P --wheel` into an empty `out_dir`; exactly one wheel of `package` must come out."""
    out_dir.mkdir(parents=True, exist_ok=True)
    before = set(out_dir.glob("*.whl"))
    run(["uv", "build", "--package", package, "--wheel", "--out-dir", str(out_dir)], {"SOURCE_DATE_EPOCH": epoch})
    made = [_wheel(p) for p in sorted(set(out_dir.glob("*.whl")) - before)]
    mine = [w for w in made if normalize_name(w.dist) == normalize_name(package)]
    if len(mine) != 1:
        raise ReleaseError(f"uv build --package {package} produced {len(mine)} wheels of {package}")
    return mine[0]


def release_host(out: Path, *, run: Runner, epoch: str, packages: Sequence[str] = HOST_PACKAGES) -> list[BuiltWheel]:
    """Build every host package into `<out>/.host-<pid>`, then swap it in for `<out>/host`."""
    staging = out / f".host-{os.getpid()}"
    shutil.rmtree(staging, ignore_errors=True)
    try:
        built = [build_package(p, staging, run=run, epoch=epoch) for p in packages]
        extra = sorted(set(staging.glob("*.whl")) - {w.path for w in built})
        if extra:
            raise ReleaseError(f"unexpected wheels in the host staging dir: {[p.name for p in extra]}")
        host = out / "host"
        old = out / f".host-old-{os.getpid()}"
        if host.exists():
            os.replace(host, old)
        try:
            os.replace(staging, host)
        except OSError:
            if old.exists() and not host.exists():
                os.replace(old, host)
            raise
        shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return [_wheel(host / w.path.name) for w in built]


def release_strategy(out: Path, package: str, *, run: Runner, epoch: str) -> BuiltWheel:
    staging = out / f".strategy-{os.getpid()}"
    shutil.rmtree(staging, ignore_errors=True)
    try:
        built = build_package(package, staging, run=run, epoch=epoch)
        final = out / built.path.name
        os.replace(built.path, final)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return _wheel(final)


def export_lock(package: str, *, run: Runner, extras: Sequence[str] = ()) -> str:
    """`uv export` of `package`'s third-party closure; `extras` adds one `--extra <e>` each (default: none)."""
    argv = [
        "uv",
        "export",
        "--frozen",
        "--no-dev",
        "--no-emit-workspace",
        "--no-header",
        "--no-annotate",
        "--format",
        "requirements-txt",
        "--package",
        package,
    ]
    for extra in extras:
        argv += ["--extra", extra]
    return run(argv, None)


def merge_locks(texts: Sequence[str]) -> tuple[LockedRequirement, ...]:
    """Union of the exported locks, deduplicated by normalized name; the same name must be pinned identically."""
    merged: dict[str, LockedRequirement] = {}
    for text in texts:
        try:
            reqs = parse_lock_text(text)
        except LockError as exc:
            raise ReleaseError(f"uv export produced an unusable lock: {exc}") from None
        for req in reqs:
            key = normalize_name(req.name)
            seen = merged.get(key)
            if seen is None:
                merged[key] = req
            elif seen.line != req.line:
                raise ReleaseError(f"conflicting lock entries for {req.name}: {seen.line!r} vs {req.line!r}")
    return tuple(merged[k] for k in sorted(merged))


def write_lock(wheel: Path, reqs: Sequence[LockedRequirement]) -> LockFile:
    """Write `<wheel>.whl.lock.txt` and re-read it with the builder's own validator."""
    path = wheel.with_name(wheel.name + ".lock.txt")
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text("".join(f"{r.line}\n" for r in reqs), encoding="utf-8")
    os.replace(tmp, path)
    try:
        lock = load_lock(wheel)
    except LockError as exc:
        raise ReleaseError(f"written lock failed validation: {exc}") from None
    if lock.path != path:
        raise ReleaseError(f"{wheel.name}: a stale {lock.path.name} shadows the new lock")
    return lock


def download_deps(
    out: Path, lock: LockFile, platforms: Sequence[str], python_version: str, *, run: Runner
) -> list[dict[str, str]]:
    """`pip download` each platform's binaries into a staging dir, check every file's hash, move into `<out>/deps`."""
    allowed = {h for r in lock.requirements for h in r.hashes}
    staging = out / f".deps-{os.getpid()}"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    deps = out / "deps"
    try:
        for platform in platforms:
            run(
                [
                    "uv", "run", "--no-project", "--with", "pip",
                    "python", "-m", "pip", "download",
                    "--only-binary", ":all:", "--no-deps",
                    "--platform", platform, "--python-version", python_version, "--implementation", "cp",
                    "-r", str(lock.path), "-d", str(staging),
                ],
                None,
            )  # fmt: skip
        files = sorted(p for p in staging.iterdir() if p.is_file())
        summary: list[dict[str, str]] = []
        for p in files:
            sha = file_sha256(p)
            if sha not in allowed:
                raise ReleaseError(f"downloaded {p.name} (sha256 {sha}) matches no hash in {lock.path.name}")
            summary.append({"file": p.name, "sha256": sha})
        deps.mkdir(parents=True, exist_ok=True)
        for p in files:
            os.replace(p, deps / p.name)
        return summary
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def release(
    out: Path,
    *,
    strategy_package: str,
    platforms: Sequence[str],
    python_version: str,
    download: bool,
    run: Runner,
) -> dict[str, Any]:
    out.mkdir(parents=True, exist_ok=True)
    epoch = source_date_epoch(run)
    host = release_host(out, run=run, epoch=epoch)
    strategy = release_strategy(out, strategy_package, run=run, epoch=epoch)
    reqs = merge_locks([export_lock(strategy_package, run=run), export_lock(HOST_LOCK_PACKAGE, run=run)])
    lock = write_lock(strategy.path, reqs)
    deps = download_deps(out, lock, platforms, python_version, run=run) if download else []
    return {
        "out": str(out),
        "source_date_epoch": epoch,
        "host": [w.to_json() for w in host],
        "strategy": strategy.to_json(),
        "lock": {"file": lock.path.name, "sha256": lock.sha256, "requirements": [r.name for r in lock.requirements]},
        "deps": deps,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="release_wheelhouse", description="Build the strategy wheelhouse for qp deploy.")
    p.add_argument("--out", type=Path, required=True, help="wheelhouse directory, e.g. <qp_home>/wheelhouse")
    p.add_argument("--strategy-package", default="qp-strategies", help="workspace package holding the strategies")
    p.add_argument(
        "--platform",
        action="append",
        default=None,
        help=f"pip platform tag for the offline deps (repeatable; default {' '.join(DEFAULT_PLATFORMS)})",
    )
    p.add_argument("--python-version", default=DEFAULT_PYTHON_VERSION, help="target CPython version for the deps")
    p.add_argument("--no-deps-download", action="store_true", help="skip downloading third-party wheels to deps/")
    return p


def main(argv: Sequence[str] | None = None, *, run: Runner | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        summary = release(
            args.out.resolve(),
            strategy_package=args.strategy_package,
            platforms=tuple(args.platform or DEFAULT_PLATFORMS),
            python_version=args.python_version,
            download=not args.no_deps_download,
            run=run or subprocess_runner(REPO_ROOT),
        )
    except (ReleaseError, OSError) as exc:
        sys.stderr.write(f"release_wheelhouse: {exc}\n")
        return 1
    sys.stdout.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
