"""tools/build_venvs.py with a fake subprocess runner and a fake installer (no uv build, no venv, no network)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import zipfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from qp_cli.deploy.builder import InstallPlan
from qp_cli.deploy.wheelhouse import LockedRequirement, parse_lock_text

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / "tools" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


rw = _load("release_wheelhouse")
qp_boot = _load("qp_boot")
bv = _load("build_venvs")


@pytest.fixture(autouse=True)
def _pin_tool_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    # Other tool test modules re-register these names at collection; build_venvs resolves them lazily.
    monkeypatch.setitem(sys.modules, "release_wheelhouse", rw)
    monkeypatch.setitem(sys.modules, "qp_boot", qp_boot)


SDK_BLOB = b"qmt-gateway-sdk wheel bytes"
SDK_FILE = "qmt_gateway_sdk-0.1.0-py3-none-any.whl"
SDK_URL = f"https://github.com/trades-platform/qmt-gateway/releases/download/v0.1.0/{SDK_FILE}"
MSGSPEC_BLOB = b"msgspec wheel bytes"


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def make_wheel(directory: Path, dist: str, version: str) -> Path:
    stem = f"{dist.replace('-', '_')}-{version}"
    path = directory / f"{stem}-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(f"{stem}.dist-info/METADATA", f"Metadata-Version: 2.1\nName: {dist}\nVersion: {version}\n")
    return path


class FakeTools:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.exports: dict[str, str] = {
            "qp-cli": f"msgspec==0.23.0 --hash=sha256:{_sha(MSGSPEC_BLOB)}\n"
            f"qmt-gateway-sdk @ {SDK_URL} --hash=sha256:{_sha(SDK_BLOB)}\n",
            "qp-web": f"msgspec==0.23.0 --hash=sha256:{_sha(MSGSPEC_BLOB)}\n"
            f"starlette==0.47.0 --hash=sha256:{_sha(b'starlette')}\n",
            "qp-broker-qmt": f"pyzmq==26.0.0 --hash=sha256:{_sha(b'pyzmq')}\n",
        }

    def __call__(self, argv: Sequence[str], env: Mapping[str, str] | None) -> str:
        args = list(argv)
        self.calls.append(args)
        if args[:2] == ["git", "log"]:
            return "1766000000\n"
        if args[:2] == ["git", "rev-parse"]:
            return "0123456789ab\n"
        if args[:2] == ["uv", "build"]:
            assert env == {"SOURCE_DATE_EPOCH": "1766000000"}
            make_wheel(Path(args[args.index("--out-dir") + 1]), args[args.index("--package") + 1], "0.1.0")
            return ""
        if args[:2] == ["uv", "export"]:
            return self.exports[args[args.index("--package") + 1]]
        if "download" in args:
            dest = Path(args[args.index("-d") + 1])
            (dest / SDK_FILE).write_bytes(SDK_BLOB)
            (dest / "msgspec-0.23.0-cp312-cp312-win_amd64.whl").write_bytes(MSGSPEC_BLOB)
            return ""
        raise AssertionError(f"unexpected command {args}")


class FakeInstaller:
    """Creates a venv-shaped tree; `install` turns every requirement line into a dist-info."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.plans: list[InstallPlan] = []
        self.requirements = ""
        self.extra: list[tuple[str, str, str]] = []  # (dist, version, entry_points.txt)

    def create(self, root: Path, *, cancelled: Callable[[], bool]) -> None:
        self.events.append("create")
        (root / "lib" / "python3" / "site-packages").mkdir(parents=True)

    def install(self, root: Path, plan: InstallPlan, *, cancelled: Callable[[], bool]) -> None:
        self.events.append("install")
        self.plans.append(plan)
        self.requirements = plan.requirements.read_text()
        site = root / "lib" / "python3" / "site-packages"
        dists: list[tuple[str, str, str]] = []
        for line in self.requirements.splitlines():
            name = line.split("@")[0].split("==")[0].split("[")[0].strip()
            ver = line.split("==")[1].split()[0] if "==" in line else "0.1.0"
            dists.append((name, ver, ""))
        for name, ver, eps in [*dists, *self.extra]:
            info = site / f"{name.replace('-', '_')}-{ver}.dist-info"
            info.mkdir()
            (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {ver}\n")
            (info / "RECORD").write_text(f"{name}.py,,\n")
            if eps:
                (info / "entry_points.txt").write_text(eps)


def _build(tmp: Path, tools: FakeTools, inst: FakeInstaller, **over: Any) -> dict[str, Any]:
    kw: dict[str, Any] = {
        "version": "0.1.0+gtest",
        "base_python": "/usr/bin/python3.12",
        "include_sim": False,
        "with_split": False,
        "offline": False,
        "wheelhouse": None,
        "fetch_deps": False,
        "platforms": ("win_amd64",),
        "python_version": "3.12",
        "do_activate": False,
        "run": tools,
        "installer": inst,
    }
    kw.update(over)
    result: dict[str, Any] = bv.build_app(tmp / "home", **kw)
    return result


def _no_scratch(home: Path) -> bool:
    return not [p for p in (home / "app").iterdir() if p.name.startswith(".")]


def _installed(home: Path, ver: str = "0.1.0+gtest") -> set[str]:
    return {d["name"] for d in json.loads((home / "app" / ver / "manifest.json").read_text())["distributions"]}


def test_export_lock_extras_and_unchanged_default() -> None:
    seen: list[list[str]] = []

    def run(argv: Sequence[str], env: Mapping[str, str] | None) -> str:
        seen.append(list(argv))
        return ""

    rw.export_lock("qp-strategies", run=run)
    rw.export_lock("qp-web", run=run, extras=("server",))
    assert seen[0] == [
        "uv", "export", "--frozen", "--no-dev", "--no-emit-workspace", "--no-header", "--no-annotate",
        "--format", "requirements-txt", "--package", "qp-strategies",
    ]  # fmt: skip
    assert seen[1] == [*seen[0][:-1], "qp-web", "--extra", "server"]


def test_build_steps_lock_manifest_and_invariants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools, inst = FakeTools(), FakeInstaller()
    merged: list[int] = []
    real_merge = rw.merge_locks
    monkeypatch.setattr(rw, "merge_locks", lambda texts: merged.append(len(texts)) or real_merge(texts))
    out = _build(tmp_path, tools, inst)
    home = tmp_path / "home"
    root = home / "app" / "0.1.0+gtest"
    assert out["status"] == "built" and _no_scratch(home) and qp_boot.verify_root(root, "app") == []
    # Step order: commit time, workspace wheels, locks, then the venv.
    kinds = [c[1] if c[0] == "uv" else c[0] for c in tools.calls]
    assert kinds == ["git", *["build"] * 7, "export", "export"] and inst.events == ["create", "install"]
    built = [c[c.index("--package") + 1] for c in tools.calls if c[:2] == ["uv", "build"]]
    assert built == list(bv.APP_PACKAGES) and "qp-broker-sim" not in built
    exports = [c for c in tools.calls if c[:2] == ["uv", "export"]]
    assert [c[c.index("--package") + 1 :] for c in exports] == [["qp-cli"], ["qp-web", "--extra", "server"]]
    assert not any("tickflow" in a for c in tools.calls for a in c)
    assert merged == [2]  # the B1b merge is reused
    manifest = json.loads((root / "manifest.json").read_text())
    assert set(manifest) == {"schema", "version", "qp_boot_sha256", "distributions", "base_python", "built_us"}
    assert manifest["schema"] == "qp-app-manifest/1" and manifest["base_python"] == "/usr/bin/python3.12"
    assert manifest["qp_boot_sha256"] == _sha((root / "qp_boot.py").read_bytes())
    assert (root / "qp_boot.py").read_bytes() == (REPO_ROOT / "tools" / "qp_boot.py").read_bytes()
    assert {"qp-cli", "qp-web", "msgspec", "qmt-gateway-sdk"} <= _installed(home)
    assert "qp-broker-sim" not in _installed(home)
    assert inst.plans[0].mode == "online" and SDK_URL in inst.requirements
    assert not (home / "app" / "CURRENT").exists()


def test_include_sim_and_split(tmp_path: Path) -> None:
    tools, inst = FakeTools(), FakeInstaller()
    _build(tmp_path, tools, inst, include_sim=True, with_split=True)
    assert "qp-broker-sim" in _installed(tmp_path / "home") and "pyzmq" in _installed(tmp_path / "home")
    exports = [c[c.index("--package") + 1 :] for c in tools.calls if c[:2] == ["uv", "export"]]
    assert ["qp-broker-qmt", "--extra", "split"] in exports
    built = [c[c.index("--package") + 1] for c in tools.calls if c[:2] == ["uv", "build"]]
    assert built[-1] == "qp-broker-sim"


def test_offline_rewrites_the_sdk_line_to_a_verified_local_wheel(tmp_path: Path) -> None:
    tools, inst = FakeTools(), FakeInstaller()
    wh = tmp_path / "wh"
    (wh / "deps").mkdir(parents=True)
    (wh / "deps" / SDK_FILE).write_bytes(SDK_BLOB)
    _build(tmp_path, tools, inst, offline=True, wheelhouse=wh)
    assert "https://" not in inst.requirements
    assert f"qmt-gateway-sdk @ {(wh / 'deps' / SDK_FILE).resolve().as_uri()} --hash=sha256:{_sha(SDK_BLOB)}" in (
        inst.requirements.splitlines()
    )
    assert inst.plans[0].mode == "offline" and inst.plans[0].wheelhouse == wh


@pytest.mark.parametrize("deps", ["missing", "mismatch"])
def test_offline_without_a_verified_sdk_wheel_fails_closed(tmp_path: Path, deps: str) -> None:
    tools, inst = FakeTools(), FakeInstaller()
    wh = tmp_path / "wh"
    (wh / "deps").mkdir(parents=True)
    if deps == "mismatch":
        (wh / "deps" / SDK_FILE).write_bytes(b"tampered")
    rc = bv.main(["--home", str(tmp_path / "home"), "--version", "v1", "--offline", "--wheelhouse", str(wh)], run=tools)
    assert rc == 1 and inst.events == [] and _no_scratch(tmp_path / "home")
    assert not (tmp_path / "home" / "app" / "v1").exists()


def test_offline_rewrite_keeps_extras_and_unquotes_the_wheel_name(tmp_path: Path) -> None:
    deps = tmp_path / "deps"
    deps.mkdir()
    local = deps / "qmt_gateway_sdk-0.1.0+local-py3-none-any.whl"
    local.write_bytes(SDK_BLOB)
    url = "https://h.example/dl/qmt_gateway_sdk-0.1.0%2Blocal-py3-none-any.whl"
    reqs = parse_lock_text(f"qmt-gateway-sdk[zmq] @ {url} --hash=sha256:{_sha(SDK_BLOB)}\n")
    assert bv.offline_rewrite(reqs, deps) == [
        f"qmt-gateway-sdk[zmq] @ {local.resolve().as_uri()} --hash=sha256:{_sha(SDK_BLOB)}"
    ]


@pytest.mark.parametrize(
    "line",
    [
        "qmt-gateway-sdk (>=0.1) @ https://h.example/dl/qmt_gateway_sdk-0.1.0-py3-none-any.whl",
        "qmt-gateway-sdk @ https://h.example/dl/..%2Fevil-0.1.0-py3-none-any.whl",
    ],
)
def test_offline_rewrite_fails_closed_on_any_remaining_remote_url(tmp_path: Path, line: str) -> None:
    (tmp_path / "evil-0.1.0-py3-none-any.whl").write_bytes(SDK_BLOB)
    (tmp_path / "deps").mkdir()
    with pytest.raises(bv.BuildFailed) as exc:
        bv.offline_rewrite([LockedRequirement("qmt-gateway-sdk", line, (_sha(SDK_BLOB),))], tmp_path / "deps")
    assert exc.value.code == 1


@pytest.mark.parametrize("flag", ["--offline", "--fetch-deps"])
def test_wheelhouse_flags_without_wheelhouse_fail_before_building(tmp_path: Path, flag: str) -> None:
    tools = FakeTools()
    assert bv.main(["--home", str(tmp_path / "home"), "--version", "v1", flag], run=tools) == 2
    assert [c for c in tools.calls if c[:2] == ["uv", "build"]] == []


def test_activate_leaves_no_temp_file_when_replace_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "app").mkdir()

    def boom(*_a: Any) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(bv.os, "replace", boom)
    with pytest.raises(OSError, match="replace failed"):
        bv.activate(tmp_path, "v1")
    assert list((tmp_path / "app").iterdir()) == []


def test_fetch_deps_fills_the_wheelhouse_through_the_b1b_download(tmp_path: Path) -> None:
    tools, inst = FakeTools(), FakeInstaller()
    wh = tmp_path / "wh"
    _build(tmp_path, tools, inst, offline=True, wheelhouse=wh, fetch_deps=True, platforms=("win_amd64",))
    pip = [c for c in tools.calls if "download" in c]
    assert len(pip) == 1 and pip[0][pip[0].index("--platform") + 1] == "win_amd64"
    assert (wh / "deps" / SDK_FILE).read_bytes() == SDK_BLOB and "https://" not in inst.requirements


@pytest.mark.parametrize(
    "extra",
    [
        ("qp-strategies", "0.1.0", ""),
        ("qmt-gateway", "1.0.0", ""),
        ("qp-broker-sim", "0.1.0", ""),
        ("evil-pkg", "1.0", "[quant_platform.strategies]\nsma = evil:ENTRY\n"),
    ],
)
def test_invariant_violations_fail_and_remove_the_stage(tmp_path: Path, extra: tuple[str, str, str]) -> None:
    tools, inst = FakeTools(), FakeInstaller()
    inst.extra = [extra]
    with pytest.raises(bv.BuildFailed) as exc:
        _build(tmp_path, tools, inst)
    assert exc.value.code == 1 and "invariant violated" in str(exc.value)
    assert _no_scratch(tmp_path / "home") and not (tmp_path / "home" / "app" / "0.1.0+gtest").exists()


def test_existing_dir_is_reused_or_refused_and_activate_writes_current(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _build(tmp_path, FakeTools(), FakeInstaller())
    tools = FakeTools()
    out = _build(tmp_path, tools, FakeInstaller(), do_activate=True)
    assert out["status"] == "reused" and out["activated"] and tools.calls == []
    assert (home / "app" / "CURRENT").read_text() == "0.1.0+gtest\n"
    assert not [p for p in (home / "app").iterdir() if p.name.startswith(".CURRENT")]
    record = next((home / "app" / "0.1.0+gtest").glob("lib/python3/site-packages/qp_cli-*.dist-info/RECORD"))
    record.write_text("tampered\n")
    rc = bv.main(["--home", str(home), "--version", "0.1.0+gtest"], run=FakeTools())
    assert rc == 73


@pytest.mark.parametrize("damage", ["missing", "tampered"])
def test_reuse_refuses_a_root_whose_qp_boot_differs_from_the_manifest(tmp_path: Path, damage: str) -> None:
    home = tmp_path / "home"
    _build(tmp_path, FakeTools(), FakeInstaller())
    boot_copy = home / "app" / "0.1.0+gtest" / "qp_boot.py"
    if damage == "missing":
        boot_copy.unlink()
    else:
        boot_copy.write_text("# tampered\n")
    rc = bv.main(["--home", str(home), "--version", "0.1.0+gtest", "--activate"], run=FakeTools())
    assert rc == 73 and not (home / "app" / "CURRENT").exists()


def test_default_version_is_cli_version_plus_head(tmp_path: Path) -> None:
    out = _build(tmp_path, FakeTools(), FakeInstaller(), version=None)
    assert out["version"] == "0.1.0.dev0+g0123456789ab"
