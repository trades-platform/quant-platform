"""tools/qp_boot.py run for real (`python -I -S`) against temp roots with stub `qp_cli` / `qp_web` packages."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
QP_BOOT = REPO_ROOT / "tools" / "qp_boot.py"


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


qp_boot = _load("qp_boot", QP_BOOT)

STUBS: dict[str, str] = {
    "qp_contracts/__init__.py": "",
    "qp_cli/__init__.py": "",
    "qp_cli/bootctx.py": (
        "import os\n"
        "def _set(base_python, qp_boot, app_root):\n"
        "    with open(os.environ['QPB_CTX'], 'w') as fh:\n"
        "        fh.write(app_root)\n"
    ),
    "qp_cli/main.py": (
        "import faulthandler, json, sys\n"
        "def main(argv):\n"
        "    if argv[:1] == ['crash']:\n"
        "        faulthandler.dump_traceback()\n"
        "        return 9\n"
        "    sys.stdout.write(json.dumps({'entry': 'qp_cli', 'argv': argv}) + '\\n')\n"
        "    return int(argv[0]) if argv and argv[0].isdigit() else 0\n"
    ),
    "qp_cli/winsvc/__init__.py": "import json, sys\ndef main(argv):\n    print(json.dumps({'entry': 'winsvc'}))\n",
    "qp_web/__init__.py": "",
    "qp_web/main.py": (
        "import json\ndef main(argv):\n    print(json.dumps({'entry': 'qp_web', 'argv': argv}))\n    return 0\n"
    ),
    "qp_cli/host/__init__.py": "",
    "qp_cli/host/stdio.py": "ADOPTED = None\ndef adopt(rx, tx):\n    global ADOPTED\n    ADOPTED = (rx, tx)\n",
    "qp_cli/host/entry.py": (
        "import json, os, sys\n"
        "from qp_cli.host import stdio\n"
        "def main(argv):\n"
        "    rx, tx = stdio.ADOPTED\n"
        "    st1 = os.fstat(1)\n"
        "    os.write(tx, (json.dumps({'argv': argv, 'fd1': [st1.st_dev, st1.st_ino],\n"
        "        'tx_inheritable': os.get_inheritable(tx)}) + '\\n').encode())\n"
        "    print('host-print-to-fd1')\n"
        "    sys.stdout.flush()\n"
        "    return 0\n"
    ),
    "qp_cli/deploy/__init__.py": "",
    "qp_cli/deploy/describe.py": (
        "import json, sys\ndef main(argv):\n    sys.stdout.write(json.dumps({'entry': 'describe', 'argv': argv}))\n"
        "    return 0\n"
    ),
}


def make_root(
    tmp: Path, kind: str = "app", *, skip: tuple[str, ...] = (), pth: str | None = None, manifest: bool = True
) -> Path:
    root = tmp / f"{kind}-root"
    site = root / "lib" / "python3" / "site-packages"
    for rel, src in STUBS.items():
        if rel.split("/", 1)[0] in skip:
            continue
        path = site / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(src, encoding="utf-8")
    for dist, ver in (("qp-cli", "0.1.0"), ("qp-contracts", "0.1.0")):
        info = site / f"{dist.replace('-', '_')}-{ver}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {dist}\nVersion: {ver}\n", encoding="utf-8")
        (info / "RECORD").write_text(f"{dist.replace('-', '_')}/__init__.py,,\n", encoding="utf-8")
    if pth is not None:
        (site / "zz-sentinel.pth").write_text(pth, encoding="utf-8")
    if manifest:
        schema = qp_boot.MANIFEST_SCHEMAS[kind]
        doc = {"schema": schema, "distributions": qp_boot.installed_distributions(root)}
        if kind == "app":
            (root / "qp_boot.py").write_bytes(QP_BOOT.read_bytes())
            doc["qp_boot_sha256"] = hashlib.sha256(QP_BOOT.read_bytes()).hexdigest()
        (root / "manifest.json").write_text(json.dumps(doc), encoding="utf-8")
    return root


def boot(
    root_spec: str,
    *args: str,
    flags: tuple[str, ...] = ("-I", "-S"),
    pre: tuple[str, ...] = (),
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- fixed argv on this interpreter
        [sys.executable, *flags, str(QP_BOOT), *pre, "--root", root_spec, *args],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, **(env or {})},
        check=False,
    )


@pytest.fixture
def ctx_env(tmp_path: Path) -> dict[str, str]:
    return {"QPB_CTX": str(tmp_path / "bootctx.txt"), "QPB_SENTINEL": str(tmp_path / "sentinel.txt")}


SENTINEL_PTH = "import os; open(os.environ['QPB_SENTINEL'], 'w').close()\n"


def test_app_root_runs_qp_cli_with_bootctx_and_exit_code(tmp_path: Path, ctx_env: dict[str, str]) -> None:
    root = make_root(tmp_path, pth=SENTINEL_PTH)
    r = boot(f"app:{root}", "qp_cli", "7", "--root", "x", env=ctx_env)
    assert r.returncode == 7, r.stderr
    assert json.loads(r.stdout) == {"entry": "qp_cli", "argv": ["7", "--root", "x"]}
    assert Path(ctx_env["QPB_CTX"]).read_text() == str(root.resolve())
    assert Path(ctx_env["QPB_SENTINEL"]).exists()  # a verified root's .pth does run (control for the 73 cases)


@pytest.mark.parametrize("flags", [("-I",), ("-S",), ()])
def test_missing_isolation_flags_exit_73(tmp_path: Path, flags: tuple[str, ...]) -> None:
    root = make_root(tmp_path)
    r = boot(f"app:{root}", "qp_cli", flags=flags)
    assert r.returncode == 73 and "-I -S" in r.stderr
    assert len(r.stderr.strip().splitlines()) == 1


@pytest.mark.parametrize(
    ("kind", "entry"), [("app", "qp_cli.host"), ("env", "qp_cli"), ("env", "qp_web"), ("app", "os"), ("env", "x")]
)
def test_entry_allowlist_exits_2(tmp_path: Path, kind: str, entry: str) -> None:
    root = make_root(tmp_path, kind)
    r = boot(f"{kind}:{root}", entry)
    assert r.returncode == 2 and "not allowed" in r.stderr


@pytest.mark.parametrize(
    "argv",
    [
        ["qp_cli"],
        ["--bogus", "x", "--root", "app:/x", "qp_cli"],
        ["--root", "app:/x"],
        ["--crash-log=", "--root", "app:/x", "qp_cli"],
        ["--crash-log", "", "--root", "app:/x", "qp_cli"],
    ],
)
def test_usage_errors_exit_2(argv: list[str]) -> None:
    r = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-S", str(QP_BOOT), *argv], capture_output=True, text=True, timeout=60, check=False
    )
    assert r.returncode == 2


@pytest.mark.parametrize(
    "damage",
    ["missing_manifest", "manifest_mismatch", "tampered_record", "wrong_schema", "missing_qp_boot", "tampered_qp_boot"],
)
def test_unverified_root_exits_73_and_never_runs_its_pth(tmp_path: Path, ctx_env: dict[str, str], damage: str) -> None:
    root = make_root(tmp_path, pth=SENTINEL_PTH, manifest=damage != "missing_manifest")
    manifest = root / "manifest.json"
    if damage == "manifest_mismatch":
        doc = json.loads(manifest.read_text())
        doc["distributions"][0]["version"] = "9.9"
        manifest.write_text(json.dumps(doc))
    elif damage == "tampered_record":
        record = next(root.glob("lib/python3/site-packages/qp_cli-*.dist-info/RECORD"))
        record.write_text(record.read_text() + "evil.py,,\n")
    elif damage == "wrong_schema":
        doc = json.loads(manifest.read_text())
        doc["schema"] = qp_boot.ENV_MANIFEST_SCHEMA
        manifest.write_text(json.dumps(doc))
    elif damage == "missing_qp_boot":
        (root / "qp_boot.py").unlink()
    elif damage == "tampered_qp_boot":
        (root / "qp_boot.py").write_text("# tampered\n")
    r = boot(f"app:{root}", "qp_cli", env=ctx_env)
    assert r.returncode == 73, r.stderr
    assert not Path(ctx_env["QPB_SENTINEL"]).exists()
    assert not Path(ctx_env["QPB_CTX"]).exists()
    assert len(r.stderr.strip().splitlines()) == 1


def test_module_resolving_outside_the_root_exits_73(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    (outside / "qp_contracts").mkdir(parents=True)
    (outside / "qp_contracts" / "__init__.py").write_text("")
    root = make_root(tmp_path, skip=("qp_contracts",), pth=f"{outside}\n")
    r = boot(f"app:{root}", "qp_cli")
    assert r.returncode == 73 and "qp_contracts resolves outside the load root" in r.stderr


def test_host_stdio_is_isolated_before_mount_and_adopted(tmp_path: Path, ctx_env: dict[str, str]) -> None:
    root = make_root(tmp_path, "env")
    log = tmp_path / "logs" / "host.log"
    r = boot(f"env:{root}", "qp_cli.host", "--log-file", str(log), env=ctx_env)
    assert r.returncode == 0, r.stderr
    frame = json.loads(r.stdout)  # written by the stub through the adopted tx descriptor
    assert frame["argv"] == ["--log-file", str(log)] and frame["tx_inheritable"] is False
    st = os.stat(log)
    assert frame["fd1"] == [st.st_dev, st.st_ino]  # fd 1 is the log file
    assert log.read_text() == "host-print-to-fd1\n"
    assert not Path(ctx_env["QPB_CTX"]).exists()  # env: roots never get a launch context


def test_crash_log_captures_faulthandler_and_host_fd1_without_log_file(tmp_path: Path, ctx_env: dict[str, str]) -> None:
    crash = tmp_path / "logs" / "crash.log"
    app = make_root(tmp_path)
    r = boot(f"app:{app}", "qp_cli", "crash", pre=("--crash-log", str(crash)), env=ctx_env)
    assert r.returncode == 9 and r.stderr == ""
    assert "Current thread" in crash.read_text() or "Stack (most recent call first)" in crash.read_text()
    if sys.platform != "win32":  # POSIX permission bits; Windows reports 0o666 for any writable file
        assert oct(crash.stat().st_mode & 0o777) == oct(0o600)

    env_root = make_root(tmp_path, "env")
    host_crash = tmp_path / "logs" / "host.crash.log"
    r = boot(f"env:{env_root}", "qp_cli.host", pre=(f"--crash-log={host_crash}",))
    assert r.returncode == 0
    assert "host-print-to-fd1" in host_crash.read_text()  # fd 1 fell back to fd 2 = the crash log


def _boot_without_stderr(*argv: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run qp_boot the way a console-less Windows launch does: `sys.stderr is None`."""
    code = (
        "import runpy, sys\n"
        "sys.stderr = None\n"
        f"sys.argv = [{str(QP_BOOT)!r}, *{list(argv)!r}]\n"
        f"runpy.run_path({str(QP_BOOT)!r}, run_name='__main__')\n"
    )
    return subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-S", "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, **env},
        check=False,
    )


def test_missing_stderr_still_refuses_and_writes_the_crash_log(tmp_path: Path, ctx_env: dict[str, str]) -> None:
    unverified = make_root(tmp_path, manifest=False)
    assert _boot_without_stderr("--root", f"app:{unverified}", "qp_cli", env=ctx_env).returncode == 73
    crash = tmp_path / "logs" / "crash.log"
    r = _boot_without_stderr("--crash-log", str(crash), "--root", f"app:{unverified}", "qp_cli", env=ctx_env)
    assert r.returncode == 73 and "qp_boot: refused (73)" in crash.read_text()
    good = make_root(tmp_path / "ok")
    r = _boot_without_stderr("--crash-log", str(crash), "--root", f"app:{good}", "qp_cli", "crash", env=ctx_env)
    assert r.returncode == 9 and "most recent call first" in crash.read_text()


def test_entry_args_pass_through_verbatim(tmp_path: Path) -> None:
    root = make_root(tmp_path, "env")
    r = boot(f"env:{root}", "qp_cli.deploy.describe", "--root", str(root), "--crash-log", "x", "--check-params")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["argv"] == ["--root", str(root), "--crash-log", "x", "--check-params"]
    assert not Path("x").exists()


def test_bootctx_is_set_only_for_app_cli_and_winsvc(tmp_path: Path, ctx_env: dict[str, str]) -> None:
    ctx = Path(ctx_env["QPB_CTX"])
    app = make_root(tmp_path)
    r = boot(f"app:{app}", "qp_web", "--port", "1", env=ctx_env)
    assert r.returncode == 0 and json.loads(r.stdout)["entry"] == "qp_web" and not ctx.exists()
    r = boot(f"app:{app}", "qp_cli.winsvc", env=ctx_env)
    assert r.returncode == 0 and json.loads(r.stdout) == {"entry": "winsvc"} and ctx.exists()
    ctx.unlink()
    env_root = make_root(tmp_path, "env")
    r = boot(f"env:{env_root}", "qp_cli.deploy.describe", env=ctx_env)
    assert r.returncode == 0 and not ctx.exists()


def test_inventory_matches_the_builder_algorithm(tmp_path: Path) -> None:
    from qp_cli.deploy.builder import installed_distributions

    root = make_root(tmp_path)
    assert qp_boot.installed_distributions(root) == installed_distributions(root)
