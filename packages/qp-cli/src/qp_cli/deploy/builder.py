"""Six-stage immutable strategy environment build (doc/06 §5.2):

RESOLVE -> CREATE -> INSTALL -> SEAL_RUNTIME -> DESCRIBE -> PUBLISH, all under the OS lock
`envs/.lock-<env_id>`. Leftover temp roots `envs/.tmp-<env_id>-*` are removed only while holding that lock.
Stage 4 freezes the runtime (manifest.json) before stage 5 runs `describe` with the sealed temp root as the
*only* load root; stage 6 writes describe.json, atomically renames to `envs/<env_id>/` and re-verifies the
final directory. Any failure/cancel leaves no referenceable final directory.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from qp_cli.deploy.envid import PythonTarget, compute_env_id, current_python_target, env_id_inputs
from qp_cli.deploy.jobs import JobRecorder, new_job_id
from qp_cli.deploy.locks import FileLock
from qp_cli.deploy.wheelhouse import (
    LockError,
    LockFile,
    WheelError,
    file_sha256,
    load_lock,
    normalize_name,
    wheel_metadata,
)

STAGES = ("RESOLVE", "CREATE", "INSTALL", "SEAL_RUNTIME", "DESCRIBE", "PUBLISH")
MANIFEST_SCHEMA = "qp-env-manifest/1"
DESCRIBE_SCHEMA = "qp-env-describe/1"
InstallMode = Literal["online", "offline"]


class BuildError(RuntimeError):
    def __init__(self, stage: str, detail: str) -> None:
        super().__init__(f"{stage}: {detail}")
        self.stage = stage
        self.detail = detail


class BuildCancelled(BuildError):
    pass


def env_python(root: Path) -> Path:
    win = root / "Scripts" / "python.exe"
    return win if win.exists() or sys.platform == "win32" else root / "bin" / "python"


def site_packages(root: Path) -> Path:
    win = root / "Lib" / "site-packages"
    if win.is_dir():
        return win
    found = sorted(root.glob("lib/python*/site-packages"))
    if not found:
        raise BuildError("SEAL_RUNTIME", "environment has no site-packages directory")
    return found[0]


def installed_distributions(root: Path) -> list[dict[str, str]]:
    """Name, version and RECORD digest of every dist-info in the environment."""
    from email.parser import HeaderParser

    out: list[dict[str, str]] = []
    for info in sorted(site_packages(root).glob("*.dist-info")):
        meta_path = info / "METADATA"
        if not meta_path.is_file():
            continue
        meta = HeaderParser().parsestr(meta_path.read_text(encoding="utf-8"))
        record = info / "RECORD"
        out.append(
            {
                "name": str(meta.get("Name", "")),
                "version": str(meta.get("Version", "")),
                "record_sha256": file_sha256(record) if record.is_file() else "",
            }
        )
    return out


@dataclass(frozen=True, slots=True)
class InstallPlan:
    requirements: Path
    mode: InstallMode
    wheelhouse: Path


class Installer(Protocol):
    def create(self, root: Path, *, cancelled: Callable[[], bool]) -> None: ...

    def install(self, root: Path, plan: InstallPlan, *, cancelled: Callable[[], bool]) -> None: ...


def install_argv(uv: str, python: Path, plan: InstallPlan) -> list[str]:
    """`uv pip install` with the full lock, hashes required, no resolution (--no-deps), never editable.

    Offline, third-party wheels come from `<wheelhouse>/deps` (written by `tools/release_wheelhouse.py`) when that
    directory exists; keeping them out of the top level keeps them out of `qp deploy list`.
    """
    argv = [uv, "pip", "install", "--python", str(python), "--require-hashes", "--no-deps", "--no-config"]
    if plan.mode == "offline":
        argv += ["--offline", "--no-index", "--find-links", str(plan.wheelhouse)]
        deps = plan.wheelhouse / "deps"
        if deps.is_dir():
            argv += ["--find-links", str(deps)]
        argv += ["--only-binary", ":all:"]
    argv += ["-r", str(plan.requirements)]
    return argv


class UvInstaller:
    """Creates relocatable venvs and installs locked requirements with `uv` (cancel-aware)."""

    def __init__(self, *, uv: str | None = None, base_python: str | None = None, poll_s: float = 0.25) -> None:
        self._uv = uv or shutil.which("uv") or "uv"
        self._python = base_python or getattr(sys, "_base_executable", None) or sys.executable
        self._poll = poll_s

    def _run(self, argv: Sequence[str], stage: str, cancelled: Callable[[], bool]) -> None:
        proc = subprocess.Popen(  # noqa: S603 -- fixed uv argv built from validated paths
            list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        out: bytes = b""
        while True:
            try:
                out, _ = proc.communicate(timeout=self._poll)
                break
            except subprocess.TimeoutExpired:
                if cancelled():
                    proc.kill()
                    proc.communicate()
                    raise BuildCancelled(stage, "cancelled during installer subprocess") from None
        if proc.returncode != 0:
            tail = out.decode("utf-8", "replace")[-2000:] if out else ""
            raise BuildError(stage, f"installer exited {proc.returncode}: {tail}")

    def create(self, root: Path, *, cancelled: Callable[[], bool]) -> None:
        self._run([self._uv, "venv", "--relocatable", "--no-config", "--python", self._python, str(root)],
                  "CREATE", cancelled)

    def install(self, root: Path, plan: InstallPlan, *, cancelled: Callable[[], bool]) -> None:
        self._run(install_argv(self._uv, env_python(root), plan), "INSTALL", cancelled)


DescribeRunner = Callable[[Path], dict[str, Any]]


def subprocess_describe(root: Path, *, timeout_s: float = 300.0) -> dict[str, Any]:
    """Run describe with the sealed root as the only load root (`-I`: no cwd/user site/env vars; under qp_boot the
    root is mounted as `env:<root>` after its manifest is verified)."""
    from qp_cli.bootctx import env_argv

    argv = env_argv(root, "qp_cli.deploy.describe", "--root", str(root))
    proc = subprocess.run(argv, capture_output=True, timeout=timeout_s, check=False)  # noqa: S603
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace")[-2000:]
        raise BuildError("DESCRIBE", f"describe exited {proc.returncode}: {err}")
    try:
        data = json.loads(proc.stdout.decode("utf-8"))
    except ValueError:
        raise BuildError("DESCRIBE", "describe produced invalid JSON") from None
    if not isinstance(data, dict):
        raise BuildError("DESCRIBE", "describe output must be a JSON object")
    return data


@dataclass(frozen=True, slots=True)
class BuildRequest:
    strategy_wheel: Path
    host_wheels: tuple[Path, ...]
    mode: InstallMode
    wheelhouse: Path
    target: PythonTarget = field(default_factory=current_python_target)


@dataclass(frozen=True, slots=True)
class BuildResult:
    env_id: str
    path: Path
    reused: bool
    job_id: str


def _sha256_json(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _write_json(path: Path, obj: Any) -> None:
    path.write_text(json.dumps(obj, sort_keys=True, indent=1), encoding="utf-8")


def verify_env(root: Path, env_id: str, *, require_describe: bool = True) -> list[str]:
    """Cross-check manifest.json / describe.json / installed distributions of a (final or temp) root."""
    errors: list[str] = []
    try:
        manifest_raw = (root / "manifest.json").read_bytes()
        manifest = json.loads(manifest_raw)
    except (OSError, ValueError):
        return ["manifest.json missing or unreadable"]
    if manifest.get("schema") != MANIFEST_SCHEMA or manifest.get("env_id") != env_id:
        errors.append("manifest env_id/schema mismatch")
    try:
        actual = installed_distributions(root)
    except BuildError as exc:
        errors.append(exc.detail)
        actual = []
    if actual != manifest.get("distributions"):
        errors.append("installed distributions differ from manifest")
    if require_describe:
        try:
            describe = json.loads((root / "describe.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return [*errors, "describe.json missing or unreadable"]
        if describe.get("env_id") != env_id:
            errors.append("describe.json env_id mismatch")
        if describe.get("manifest_sha256") != hashlib.sha256(manifest_raw).hexdigest():
            errors.append("describe.json manifest_sha256 mismatch")
    return errors


BuildGuard = Callable[[], str | None]


class EnvBuilder:
    def __init__(
        self,
        home: Path,
        *,
        installer: Installer | None = None,
        describe: DescribeRunner = subprocess_describe,
        guard: BuildGuard | None = None,
        lock_timeout_s: float | None = 3600.0,
        state_interval_s: float = 0.5,
        on_stage: Callable[[str], None] | None = None,
    ) -> None:
        self.home = home
        self.envs = home / "envs"
        self._installer = installer or UvInstaller()
        self._describe = describe
        self._guard = guard
        self._lock_timeout = lock_timeout_s
        self._state_interval = state_interval_s
        self._on_stage = on_stage

    # ------------------------------------------------------------------ inputs

    def _requirements(self, lock: LockFile, wheels: Sequence[tuple[Path, str]]) -> str:
        """Lock lines + local wheels as hashed direct references (local wheel wins; hash must agree)."""
        locked = lock.by_name()
        lines: list[str] = []
        local: set[str] = set()
        for path, sha in wheels:
            meta = wheel_metadata(path)
            key = normalize_name(meta.dist_name)
            pinned = locked.get(key)
            if pinned is not None and sha not in pinned.hashes:
                raise LockError(f"{path.name}: sha256 does not match the lock entry for {meta.dist_name}")
            local.add(key)
            lines.append(f"{meta.dist_name} @ {path.resolve().as_uri()} --hash=sha256:{sha}")
        lines.extend(r.line for r in lock.requirements if normalize_name(r.name) not in local)
        return "\n".join(lines) + "\n"

    def resolve_inputs(self, req: BuildRequest) -> tuple[str, dict[str, object], LockFile, list[tuple[Path, str]]]:
        lock = load_lock(req.strategy_wheel)
        wheel_metadata(req.strategy_wheel)
        strat_sha = file_sha256(req.strategy_wheel)
        hosts = [(p, file_sha256(p)) for p in req.host_wheels]
        for p, _ in hosts:
            wheel_metadata(p)
        inputs = env_id_inputs(
            target=req.target,
            strategy_wheel_sha256=strat_sha,
            host_wheel_sha256s=[s for _, s in hosts],
            lock_sha256=lock.sha256,
        )
        return compute_env_id(inputs), inputs, lock, [(req.strategy_wheel, strat_sha), *hosts]

    # ------------------------------------------------------------------ build

    def build(self, req: BuildRequest, *, job_id: str | None = None) -> BuildResult:
        job = JobRecorder(self.home, job_id or new_job_id(), "build-env", min_interval_s=self._state_interval)
        stage = "RESOLVE"
        try:
            self._stage(job, stage)
            env_id, inputs, lock, wheels = self.resolve_inputs(req)
            job.set(env_id=env_id)
            final = self.envs / env_id
            lock_obj = FileLock.acquire(
                self.envs / f".lock-{env_id}", timeout_s=self._lock_timeout, cancelled=job.cancelled
            )
        except BuildCancelled as exc:
            job.finish("CANCELLED", error=str(exc))
            raise
        except (LockError, WheelError, OSError) as exc:
            job.finish("FAILED", error=f"{stage}: {exc}")
            raise BuildError(stage, str(exc)) from None
        except TimeoutError as exc:
            state: Literal["CANCELLED", "FAILED"] = "CANCELLED" if job.cancelled() else "FAILED"
            job.finish(state, error=f"{stage}: {exc}")
            raise BuildError(stage, str(exc)) from None
        tmp: Path | None = None
        try:
            if final.is_dir():
                problems = verify_env(final, env_id)
                if problems:
                    raise BuildError(stage, f"existing {env_id} failed verification: {'; '.join(problems)}")
                result = BuildResult(env_id, final, True, job.job_id)
                job.finish("SUCCEEDED", result={"env_id": env_id, "path": str(final), "reused": True})
                return result
            if self._guard is not None:
                refusal = self._guard()
                if refusal:
                    raise BuildError(stage, f"build refused: {refusal}")
            stage = "CREATE"
            self._stage(job, stage)
            self._clean_leftovers(env_id)
            tmp = self.envs / f".tmp-{env_id}-{os.getpid()}"
            self._installer.create(tmp, cancelled=job.cancelled)
            stage = "INSTALL"
            self._stage(job, stage)
            reqs = job.dir / "requirements.txt"
            reqs.write_text(self._requirements(lock, wheels), encoding="utf-8")
            self._installer.install(tmp, InstallPlan(reqs, req.mode, req.wheelhouse), cancelled=job.cancelled)
            stage = "SEAL_RUNTIME"
            self._stage(job, stage)
            manifest = {
                "schema": MANIFEST_SCHEMA,
                "env_id": env_id,
                "inputs": inputs,
                "install_mode": req.mode,
                "distributions": installed_distributions(tmp),
                "sealed_us": time.time_ns() // 1000,
            }
            _write_json(tmp / "manifest.json", manifest)
            stage = "DESCRIBE"
            self._stage(job, stage)
            described = self._describe(tmp)
            stage = "PUBLISH"
            self._stage(job, stage)
            manifest_sha = hashlib.sha256((tmp / "manifest.json").read_bytes()).hexdigest()
            describe_doc = {
                "schema": DESCRIBE_SCHEMA,
                "env_id": env_id,
                "manifest_sha256": manifest_sha,
                "entry_points": described.get("entry_points", []),
                "api_version": described.get("api_version"),
            }
            _write_json(tmp / "describe.json", describe_doc)
            os.rename(tmp, final)
            tmp = None
            problems = verify_env(final, env_id)
            if problems:
                raise BuildError(stage, "final directory failed verification: " + "; ".join(problems))
            job.finish("SUCCEEDED", result={"env_id": env_id, "path": str(final), "reused": False})
            return BuildResult(env_id, final, False, job.job_id)
        except BuildCancelled as exc:
            job.finish("CANCELLED", error=str(exc))
            raise
        except BuildError as exc:
            job.finish("FAILED", error=str(exc))
            raise
        except (LockError, WheelError, OSError, subprocess.SubprocessError, ValueError) as exc:
            job.finish("FAILED", error=f"{stage}: {type(exc).__name__}: {exc}")
            raise BuildError(stage, f"{type(exc).__name__}: {exc}") from None
        finally:
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)
            lock_obj.release()

    def _stage(self, job: JobRecorder, name: str) -> None:
        if job.cancelled():
            raise BuildCancelled(name, "cancel requested")
        job.stage(name)
        if self._on_stage is not None:
            self._on_stage(name)

    def _clean_leftovers(self, env_id: str) -> None:
        """Only called while holding `envs/.lock-<env_id>`: no other process can be writing these."""
        for leftover in self.envs.glob(f".tmp-{env_id}-*"):
            with contextlib.suppress(OSError):
                shutil.rmtree(leftover)
