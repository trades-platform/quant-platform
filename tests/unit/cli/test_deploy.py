"""Deploy tooling: lock files, wheel metadata, env_id, 6-stage build order, reuse/failure/cancel, jobs, gc."""

from __future__ import annotations

import importlib
import importlib.metadata
import json
import sys
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import pytest

from qp_cli.deploy import describe as describe_mod
from qp_cli.deploy.builder import (
    BuildError,
    BuildRequest,
    EnvBuilder,
    InstallPlan,
    install_argv,
    site_packages,
    verify_env,
)
from qp_cli.deploy.envid import PythonTarget, compute_env_id, env_id_inputs
from qp_cli.deploy.gc import list_candidates
from qp_cli.deploy.jobs import JobRecorder, read_job, request_cancel
from qp_cli.deploy.wheelhouse import LockError, load_lock, parse_lock_text, scan_wheelhouse, wheel_metadata

H1, H2 = "a" * 64, "b" * 64
TARGET = PythonTarget("cpython", "3.12.4", "cp312", "linux_x86_64")
STRAT_SRC = """
import msgspec
class Params(msgspec.Struct, frozen=True, kw_only=True):
    n: int = 1
class S:
    async def on_start(self, ctx): pass
    async def on_target_status(self, ctx, s): pass
    async def on_data_status(self, ctx, e): pass
    async def on_stop(self, ctx): pass
class Entry:
    Params = Params
    def create(self):
        return S()
ENTRY = Entry()
"""
EPS = "[quant_platform.strategies]\nalpha = qp_dep_strat:ENTRY\n"


def test_lock_parser_requires_pins_and_hashes_and_rejects_options() -> None:
    reqs = parse_lock_text(f"msgspec==0.19.0 \\\n    --hash=sha256:{H1} --hash=sha256:{H2}\n# comment\n")
    assert reqs[0].name == "msgspec" and reqs[0].hashes == (H1, H2)
    bad = [
        "msgspec==0.19.0\n",
        f"msgspec>=0.18 --hash=sha256:{H1}\n",
        f"-e ./src --hash=sha256:{H1}\n",
        f"--index-url https://x/simple\nmsgspec==1 --hash=sha256:{H1}\n",
        f"a==1 --hash=sha256:{H1}\na==1 --hash=sha256:{H2}\n",
    ]
    for text in bad:
        with pytest.raises(LockError):
            parse_lock_text(text)


def test_wheel_metadata_and_wheelhouse_scan_never_import(tmp_path: Path, make_wheel: Any) -> None:
    wh = tmp_path / "wh"
    ok = make_wheel(wh, "qp_dep_strat", "1.0", {"qp_dep_strat/__init__.py": "raise SystemExit('executed!')"},
                    entry_points=EPS)
    make_wheel(wh, "nolock", "1.0", {"nolock/__init__.py": ""}, entry_points=EPS, lock=None)
    meta = wheel_metadata(ok)
    assert (meta.dist_name, meta.version, [e.name for e in meta.entry_points]) == ("qp_dep_strat", "1.0", ["alpha"])
    scanned = {w.path.name: w for w in scan_wheelhouse(wh)}
    assert scanned[ok.name].error is None
    assert "lock file" in (scanned["nolock-1.0-py3-none-any.whl"].error or "")


def test_env_id_changes_with_every_input() -> None:
    base = {"target": TARGET, "strategy_wheel_sha256": H1, "host_wheel_sha256s": [H1, H2], "lock_sha256": H2}
    ref = compute_env_id(env_id_inputs(**base))  # type: ignore[arg-type]
    assert ref == compute_env_id(env_id_inputs(**{**base, "host_wheel_sha256s": [H2, H1]}))  # type: ignore[arg-type]
    variants: list[dict[str, Any]] = [
        {"target": PythonTarget("cpython", "3.12.5", "cp312", "linux_x86_64")},
        {"target": PythonTarget("cpython", "3.12.4", "cp312t", "linux_x86_64")},
        {"target": PythonTarget("cpython", "3.12.4", "cp312", "win_amd64")},
        {"strategy_wheel_sha256": "c" * 64},
        {"host_wheel_sha256s": [H1, "c" * 64]},
        {"lock_sha256": "c" * 64},
    ]
    ids = {compute_env_id(env_id_inputs(**{**base, **v})) for v in variants}  # type: ignore[arg-type]
    assert len(ids) == len(variants) and ref not in ids
    assert compute_env_id(env_id_inputs(**base, rules_ver="qp-env-build/2")) != ref  # type: ignore[arg-type]


def test_install_argv_offline_carries_every_required_flag(tmp_path: Path) -> None:
    plan = InstallPlan(tmp_path / "r.txt", "offline", tmp_path / "wh")
    argv = install_argv("uv", tmp_path / "py", plan)
    for flag in ("--offline", "--no-index", "--find-links", "--only-binary", ":all:", "--require-hashes", "--no-deps"):
        assert flag in argv
    assert "-e" not in argv and "--editable" not in argv
    online = InstallPlan(plan.requirements, "online", plan.wheelhouse)
    assert "--offline" not in install_argv("uv", tmp_path / "py", online)


def test_install_argv_offline_adds_the_deps_dir_only_when_present(tmp_path: Path) -> None:
    wh = tmp_path / "wh"
    wh.mkdir()
    plan = InstallPlan(tmp_path / "r.txt", "offline", wh)

    def find_links(argv: list[str]) -> list[str]:
        return [argv[i + 1] for i, a in enumerate(argv) if a == "--find-links"]

    assert find_links(install_argv("uv", tmp_path / "py", plan)) == [str(wh)]
    (wh / "deps").mkdir()
    assert find_links(install_argv("uv", tmp_path / "py", plan)) == [str(wh), str(wh / "deps")]
    online = InstallPlan(plan.requirements, "online", wh)
    assert find_links(install_argv("uv", tmp_path / "py", online)) == []


class FakeInstaller:
    """Creates a venv-shaped tree and unpacks the hashed direct-reference wheels into site-packages."""

    def __init__(self, events: list[Any]) -> None:
        self.events = events
        self.requirements = ""

    def create(self, root: Path, *, cancelled: Any) -> None:
        sp = root / ("Lib/site-packages" if sys.platform == "win32" else "lib/python3.12/site-packages")
        sp.mkdir(parents=True)
        self.events.append(("CREATE", root.name))

    def install(self, root: Path, plan: InstallPlan, *, cancelled: Any) -> None:
        self.requirements = plan.requirements.read_text()
        sp = site_packages(root)
        for line in self.requirements.splitlines():
            if " @ " in line:
                url = line.split(" @ ", 1)[1].split()[0]
                with zipfile.ZipFile(unquote(urlparse(url).path.lstrip("/") if sys.platform == "win32"
                                             else urlparse(url).path)) as zf:
                    zf.extractall(sp)
        self.events.append(("INSTALL", (root / "manifest.json").exists()))


def in_process_describe(events: list[Any], envs: Path, *, fail: bool = False) -> Any:
    def run(root: Path) -> dict[str, Any]:
        events.append(("DESCRIBE", (root / "manifest.json").exists(), any(p.name[:1] != "." for p in envs.iterdir())))
        if fail:
            raise BuildError("DESCRIBE", "describe exited 1")
        sp = str(site_packages(root))
        sys.path.insert(0, sp)
        importlib.invalidate_caches()
        all_eps = describe_mod._entry_points

        def env_eps() -> list[importlib.metadata.EntryPoint]:
            # The real describe runs isolated (-I) in the env; in-process, skip the dev venv's own strategies.
            return [e for e in all_eps() if e.dist is not None and str(e.dist.locate_file("")).startswith(sp)]

        describe_mod._entry_points = env_eps
        try:
            manifest = describe_mod.load_manifest(root)
            describe_mod.verify_provenance(root, manifest, modules=("qp_dep_strat",))
            return describe_mod.describe(root)
        finally:
            describe_mod._entry_points = all_eps
            sys.path.remove(sp)
            sys.modules.pop("qp_dep_strat", None)
            importlib.invalidate_caches()

    return run


@pytest.fixture
def wheels(tmp_path: Path, make_wheel: Any) -> dict[str, Path]:
    wh = tmp_path / "home" / "wheelhouse"
    host = make_wheel(wh / "host", "qp_host_rt", "1.0", {"qp_host_rt/__init__.py": ""}, lock=None)
    strat = make_wheel(wh, "qp_dep_strat", "1.0", {"qp_dep_strat/__init__.py": STRAT_SRC}, entry_points=EPS,
                       lock=f"msgspec==0.19.0 --hash=sha256:{H1}\n")
    return {"host": host, "strat": strat, "wh": wh}


def _builder(home: Path, events: list[Any], **kw: Any) -> tuple[EnvBuilder, FakeInstaller]:
    inst = FakeInstaller(events)
    describe = kw.pop("describe", None) or in_process_describe(events, home / "envs")
    return EnvBuilder(home, installer=inst, describe=describe, state_interval_s=0,
                      on_stage=lambda s: events.append(("STAGE", s)), **kw), inst


def test_cold_build_stage_order_publish_and_reuse(tmp_path: Path, wheels: dict[str, Path]) -> None:
    home = tmp_path / "home"
    (home / "envs").mkdir(parents=True)
    events: list[Any] = []
    builder, inst = _builder(home, events)
    req = BuildRequest(wheels["strat"], (wheels["host"],), "offline", wheels["wh"], TARGET)
    res = builder.build(req, job_id="j1")
    stages = [e[1] for e in events if e[0] == "STAGE"]
    assert stages == ["RESOLVE", "CREATE", "INSTALL", "SEAL_RUNTIME", "DESCRIBE", "PUBLISH"]
    install_i = events.index(("INSTALL", False))
    describe_ev = next(e for e in events if e[0] == "DESCRIBE")
    assert events.index(describe_ev) > install_i and describe_ev[1:] == (True, False)
    assert not res.reused and res.path == home / "envs" / res.env_id and verify_env(res.path, res.env_id) == []
    doc = json.loads((res.path / "describe.json").read_text())
    assert [e["name"] for e in doc["entry_points"]] == ["alpha"] and doc["env_id"] == res.env_id
    assert "msgspec==0.19.0" in inst.requirements and "--hash=sha256:" in inst.requirements
    assert read_job(home, "j1")["state"] == "SUCCEEDED"  # type: ignore[index]
    again = builder.build(req, job_id="j2")
    assert again.reused and again.env_id == res.env_id and [e for e in events if e == ("STAGE", "CREATE")] == [
        ("STAGE", "CREATE")
    ]


def test_describe_failure_or_missing_lock_leaves_no_final_directory(
    tmp_path: Path, wheels: dict[str, Path]
) -> None:
    home = tmp_path / "home"
    (home / "envs").mkdir(parents=True)
    events: list[Any] = []
    builder, _ = _builder(home, events, describe=in_process_describe(events, home / "envs", fail=True))
    req = BuildRequest(wheels["strat"], (wheels["host"],), "offline", wheels["wh"], TARGET)
    with pytest.raises(BuildError):
        builder.build(req, job_id="jf")
    assert [p.name for p in (home / "envs").iterdir() if not p.name.startswith(".lock-")] == []
    assert read_job(home, "jf")["state"] == "FAILED"  # type: ignore[index]
    wheels["strat"].with_name(wheels["strat"].name + ".lock.txt").unlink()
    with pytest.raises(BuildError, match="lock"):
        builder.build(req, job_id="jl")


def test_describe_refuses_missing_manifest(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    assert describe_mod.main(["--root", str(root)]) == 73


def test_build_refused_by_guard_and_cancel_marker(tmp_path: Path, wheels: dict[str, Path]) -> None:
    home = tmp_path / "home"
    (home / "envs").mkdir(parents=True)
    events: list[Any] = []
    builder, _ = _builder(home, events, guard=lambda: "account gate OPEN: a1")
    req = BuildRequest(wheels["strat"], (wheels["host"],), "offline", wheels["wh"], TARGET)
    with pytest.raises(BuildError, match="refused"):
        builder.build(req, job_id="jg")
    assert ("STAGE", "CREATE") not in events

    def cancel_on_install(stage: str) -> None:
        if stage == "INSTALL":
            request_cancel(home, "jc")

    b2 = EnvBuilder(home, installer=FakeInstaller([]), describe=in_process_describe([], home / "envs"),
                    state_interval_s=0, on_stage=cancel_on_install)
    with pytest.raises(BuildError):
        b2.build(req, job_id="jc")
    assert read_job(home, "jc")["state"] == "CANCELLED"  # type: ignore[index]
    assert not any(p.name.startswith(".tmp-") for p in (home / "envs").iterdir())


def test_job_marked_abandoned_when_recorded_process_is_gone(tmp_path: Path) -> None:
    job = JobRecorder(tmp_path, "jx", "build-env", min_interval_s=0)
    job.stage("INSTALL")
    state_path = job.dir / "state.json"
    data = json.loads(state_path.read_text())
    data.update(pid=2**22 + 12345, proc_create_us=1)
    state_path.write_text(json.dumps(data))
    assert read_job(tmp_path, "jx")["state"] == "ABANDONED"  # type: ignore[index]


def test_gc_list_is_read_only(tmp_path: Path) -> None:
    envs = tmp_path / "envs"
    for name in ("1" * 64, "2" * 64, ".tmp-x-1", ".lock-" + "1" * 64):
        (envs / name).mkdir(parents=True)
    (envs / ("1" * 64) / "f").write_bytes(b"x" * 10)
    before = sorted(p.relative_to(envs).as_posix() for p in envs.rglob("*"))
    entries = {e.env_id: e for e in list_candidates(envs, {"1" * 64: ("s1:1",)})}
    assert entries["1" * 64].state == "REFERENCED" and entries["1" * 64].bytes == 10
    assert entries["2" * 64].state == "UNREFERENCED" and len(entries) == 2
    assert {e.state for e in list_candidates(envs, None)} == {"UNKNOWN"}
    assert sorted(p.relative_to(envs).as_posix() for p in envs.rglob("*")) == before


def test_load_lock_requires_sibling_lock_file(tmp_path: Path, make_wheel: Any) -> None:
    w = make_wheel(tmp_path, "x", "1.0", {"x/__init__.py": ""}, lock=None)
    with pytest.raises(LockError, match="missing"):
        load_lock(w)


def test_online_build_is_refused_when_deploy_mode_is_offline(tmp_path: Path, write_sim_config: Any) -> None:
    from qp_cli import exitcodes
    from qp_cli.main import main

    cfg = write_sim_config(tmp_path)  # [deploy].mode defaults to "offline"
    argv = ["deploy", "--config", str(cfg), "build-env", "--wheel", "x.whl", "--job-id", "j-online"]
    assert main([*argv, "--mode", "online"]) == exitcodes.REFUSED
    job = read_job(tmp_path, "j-online")
    assert job is not None and job["state"] == "FAILED" and job["error"].startswith("E_DEPLOY_MODE_LOCKED: ")
    # Not the mode lock: an explicit offline build (or the configured default) proceeds to the build itself.
    assert main([*argv[:-1], "j-offline", "--mode", "offline"]) == exitcodes.FAILED
    assert read_job(tmp_path, "j-offline") is None
