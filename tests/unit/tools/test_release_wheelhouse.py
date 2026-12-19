"""tools/release_wheelhouse.py with a fake subprocess runner (no uv build, no network)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from qp_cli.deploy.wheelhouse import load_lock

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("release_wheelhouse", REPO_ROOT / "tools" / "release_wheelhouse.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["release_wheelhouse"] = mod
    spec.loader.exec_module(mod)
    return mod


rw = _load_tool()

MSGSPEC_WIN = b"msgspec-0.23.0-cp312-cp312-win_amd64 bytes"
MSGSPEC_LINUX = b"msgspec-0.23.0-cp312-cp312-manylinux bytes"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _lock_line(name: str, version: str, *blobs: bytes) -> str:
    hashes = " \\\n    ".join(f"--hash=sha256:{_sha(b)}" for b in blobs)
    return f"{name}=={version} \\\n    {hashes}\n"


def make_wheel(directory: Path, dist: str, version: str) -> Path:
    stem = f"{dist.replace('-', '_')}-{version}"
    path = directory / f"{stem}-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(f"{stem}.dist-info/METADATA", f"Metadata-Version: 2.1\nName: {dist}\nVersion: {version}\n")
    return path


class FakeTools:
    """Plays git, `uv build`, `uv export` and `pip download` (one call log per invocation)."""

    def __init__(self) -> None:
        self.versions: dict[str, str] = {p: "0.1.0" for p in (*rw.HOST_PACKAGES, "qp-strategies")}
        self.exports: dict[str, str] = {
            "qp-strategies": _lock_line("msgspec", "0.23.0", MSGSPEC_WIN, MSGSPEC_LINUX),
            "qp-data": _lock_line("msgspec", "0.23.0", MSGSPEC_WIN, MSGSPEC_LINUX),
        }
        self.downloads: dict[str, tuple[str, bytes]] = {
            "win_amd64": ("msgspec-0.23.0-cp312-cp312-win_amd64.whl", MSGSPEC_WIN),
            "manylinux_2_17_x86_64": ("msgspec-0.23.0-cp312-cp312-manylinux_2_17_x86_64.whl", MSGSPEC_LINUX),
        }
        self.fail_build: str | None = None
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []

    def __call__(self, argv: Sequence[str], env: Mapping[str, str] | None) -> str:
        args = list(argv)
        self.calls.append((args, None if env is None else dict(env)))
        if args[:2] == ["git", "log"]:
            return "1766000000\n"
        if args[:2] == ["uv", "build"]:
            pkg = args[args.index("--package") + 1]
            if pkg == self.fail_build:
                raise rw.ReleaseError(f"uv build --package {pkg} failed")
            make_wheel(Path(args[args.index("--out-dir") + 1]), pkg, self.versions[pkg])
            return ""
        if args[:2] == ["uv", "export"]:
            return self.exports[args[args.index("--package") + 1]]
        if "download" in args:
            name, blob = self.downloads[args[args.index("--platform") + 1]]
            (Path(args[args.index("-d") + 1]) / name).write_bytes(blob)
            return ""
        raise AssertionError(f"unexpected command {args}")

    def of(self, *prefix: str) -> list[list[str]]:
        return [a for a, _ in self.calls if a[: len(prefix)] == list(prefix)]


def _run(out: Path, tools: FakeTools, *extra: str) -> tuple[int, dict[str, Any] | None]:
    import contextlib
    import io

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = rw.main(["--out", str(out), *extra], run=tools)
    return rc, (json.loads(buf.getvalue()) if rc == 0 else None)


def _hosts(out: Path) -> list[str]:
    return sorted(p.name for p in (out / "host").iterdir())


def test_merge_locks_unions_dedupes_and_rejects_unusable_lines() -> None:
    a = _lock_line("msgspec", "0.23.0", b"x") + _lock_line("Typing_Extensions", "4.12.0", b"y")
    b = _lock_line("msgspec", "0.23.0", b"x") + _lock_line("attrs", "24.2.0", b"z")
    merged = rw.merge_locks([a, b])
    assert [r.name for r in merged] == ["attrs", "msgspec", "Typing_Extensions"]
    assert all(r.hashes for r in merged)
    with pytest.raises(rw.ReleaseError, match="conflicting lock entries for msgspec"):
        rw.merge_locks([a, _lock_line("msgspec", "0.22.0", b"x")])
    with pytest.raises(rw.ReleaseError, match="no --hash"):
        rw.merge_locks(["msgspec==0.23.0\n"])
    with pytest.raises(rw.ReleaseError, match="option lines"):
        rw.merge_locks(["-e ./packages/qp-data\n"])


def test_release_builds_host_strategy_lock_and_verified_deps(tmp_path: Path) -> None:
    tools = FakeTools()
    out = tmp_path / "wheelhouse"
    rc, summary = _run(out, tools)
    assert rc == 0 and summary is not None
    assert _hosts(out) == [
        "qp_cli-0.1.0-py3-none-any.whl",
        "qp_contracts-0.1.0-py3-none-any.whl",
        "qp_data-0.1.0-py3-none-any.whl",
    ]
    wheel = out / "qp_strategies-0.1.0-py3-none-any.whl"
    lock = load_lock(wheel)
    assert [r.name for r in lock.requirements] == ["msgspec"] and lock.path.name == wheel.name + ".lock.txt"
    assert summary["lock"] == {"file": lock.path.name, "sha256": lock.sha256, "requirements": ["msgspec"]}
    assert summary["strategy"]["sha256"] == _sha(wheel.read_bytes())
    assert {d["sha256"] for d in summary["deps"]} == {_sha(MSGSPEC_WIN), _sha(MSGSPEC_LINUX)}
    assert sorted(p.name for p in (out / "deps").iterdir()) == sorted(n for n, _ in tools.downloads.values())
    # Third-party wheels never reach the top level (they would show up in `qp deploy list`).
    assert sorted(p.name for p in out.glob("*.whl")) == [wheel.name]
    assert not [p for p in out.iterdir() if p.name.startswith(".")]  # no staging leftovers

    builds = tools.of("uv", "build")
    assert [b[b.index("--package") + 1] for b in builds] == [*rw.HOST_PACKAGES, "qp-strategies"]
    assert all(env == {"SOURCE_DATE_EPOCH": "1766000000"} for a, env in tools.calls if a[:2] == ["uv", "build"])
    for argv in tools.of("uv", "export"):
        assert {"--frozen", "--no-dev", "--no-emit-workspace", "--no-header", "--no-annotate"} <= set(argv)
    pips = [a for a, _ in tools.calls if "download" in a]
    assert [p[p.index("--platform") + 1] for p in pips] == list(rw.DEFAULT_PLATFORMS)
    for p in pips:
        assert {"--only-binary", ":all:", "--no-deps"} <= set(p) and p[p.index("--python-version") + 1] == "3.12"
        assert p[p.index("-r") + 1] == str(lock.path) and p[p.index("--implementation") + 1] == "cp"


def test_second_release_leaves_exactly_one_wheel_per_host_package(tmp_path: Path) -> None:
    tools = FakeTools()
    out = tmp_path / "wheelhouse"
    assert _run(out, tools, "--no-deps-download")[0] == 0
    for pkg in rw.HOST_PACKAGES:
        tools.versions[pkg] = "0.2.0"
    rc, summary = _run(out, tools, "--no-deps-download")
    assert rc == 0 and summary is not None
    assert _hosts(out) == [
        "qp_cli-0.2.0-py3-none-any.whl",
        "qp_contracts-0.2.0-py3-none-any.whl",
        "qp_data-0.2.0-py3-none-any.whl",
    ]
    assert [h["version"] for h in summary["host"]] == ["0.2.0"] * 3 and summary["deps"] == []
    assert not (out / "deps").exists() and not tools.of("uv", "run")


def test_failed_host_build_keeps_the_previous_host_dir(tmp_path: Path) -> None:
    tools = FakeTools()
    out = tmp_path / "wheelhouse"
    assert _run(out, tools, "--no-deps-download")[0] == 0
    before = _hosts(out)
    tools.versions["qp-cli"] = "0.3.0"
    tools.fail_build = "qp-data"
    assert _run(out, tools, "--no-deps-download")[0] == 1
    assert _hosts(out) == before and not [p for p in out.iterdir() if p.name.startswith(".")]


def test_download_hash_mismatch_fails_and_populates_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    tools = FakeTools()
    tools.downloads["win_amd64"] = ("msgspec-0.23.0-cp312-cp312-win_amd64.whl", b"tampered")
    out = tmp_path / "wheelhouse"
    rc, _ = _run(out, tools, "--platform", "win_amd64", "--python-version", "3.11")
    assert rc == 1
    assert re.search(r"matches no hash in qp_strategies-0\.1\.0-py3-none-any\.whl\.lock\.txt", capsys.readouterr().err)
    assert not (out / "deps").exists() and not [p for p in out.iterdir() if p.name.startswith(".deps")]
