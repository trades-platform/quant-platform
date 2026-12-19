"""`install` / `uninstall` / `query` of the single H2 qp-exec service (opt-in, non-production scaffold, doc/00 §4.3).

The service wraps qp-exec only, starts on demand, has no failure actions and never accepts STOP. `install` refuses
(rc 5) to coexist with H1 (the `HKCU\\...\\Run\\QuantPlatformWeb` login item), with a running qp-exec, or with an
existing service of the same name; it never reconfigures one in place. Bad arguments are rc 2.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from qp_cli import exitcodes
from qp_cli.output import emit, note
from qp_cli.winsvc.scm import SERVICE_STOPPED, Scm

PRESHUTDOWN_MS_MIN = 30_000
PRESHUTDOWN_MS_MAX = 600_000
H1_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
H1_RUN_VALUE = "QuantPlatformWeb"
SCAFFOLD_WARNING = (
    "qp_cli.winsvc is a NOT-FOR-PRODUCTION scaffold: H1 (login item + `qp up`) is the supported hosting mode. "
    "Production use waits for the Windows field checks (SCM PID, outer Job, service-identity DPAPI, preshutdown)."
)
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@dataclass(frozen=True, slots=True)
class InstallRequest:
    config: Path
    base_python: Path
    boot: Path
    app: Path
    name: str | None
    account: str | None
    preshutdown_ms: int


def validate_install_args(args: argparse.Namespace) -> int | None:
    """Platform-independent argument checks; rc 2 with a note, or None when the request is well formed."""
    if not args.i_understand_scaffold:
        note("install refused: pass --i-understand-scaffold (" + SCAFFOLD_WARNING + ")")
        return exitcodes.USAGE
    if not PRESHUTDOWN_MS_MIN <= args.preshutdown_ms <= PRESHUTDOWN_MS_MAX:
        note(f"install refused: --preshutdown-ms must be in [{PRESHUTDOWN_MS_MIN}, {PRESHUTDOWN_MS_MAX}]")
        return exitcodes.USAGE
    if args.name is not None and not _NAME_RE.match(args.name):
        note("install refused: --name must be 1-64 letters, digits, '-' or '_'")
        return exitcodes.USAGE
    problem = _path_problem(args.config, args.base_python, args.boot, args.app)
    if problem is not None:
        note(f"install refused: {problem}")
        return exitcodes.USAGE
    return None


def _path_problem(config: Path, base_python: Path, boot: Path, app: Path) -> str | None:
    for flag, path in (("--config", config), ("--base-python", base_python), ("--boot", boot), ("--app", app)):
        if not path.is_absolute():
            return f"{flag} must be an absolute path"
        if '"' in str(path):
            return f"{flag} must not contain a double quote"
    if not config.is_file():
        return "--config is not a file"
    if not base_python.is_file():
        return "--base-python is not a file"
    if not (app / "manifest.json").is_file():
        return "--app has no manifest.json (build it with tools/build_venvs.py)"
    if not boot.is_file() or not boot.resolve().is_relative_to(app.resolve()):
        return "--boot must be the qp_boot.py inside --app"
    return None


def bin_path(req: InstallRequest) -> str:
    """The SCM command line: the base interpreter, isolated, booting the app root into `qp_cli.winsvc run`."""
    return f'"{req.base_python}" -I -S "{req.boot}" --root "app:{req.app}" qp_cli.winsvc run --config "{req.config}"'


def default_name(execution_group: str) -> str:
    return f"qp-exec-{execution_group}"


if sys.platform == "win32":
    import winreg

    def h1_login_item_present() -> bool:
        """True when the H1 login item (`install-login-item.ps1`) is registered for the current user."""
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, H1_RUN_KEY) as key:
                winreg.QueryValueEx(key, H1_RUN_VALUE)
        except OSError:
            return False
        return True

else:

    def h1_login_item_present() -> bool:
        return False


def run_install(
    req: InstallRequest,
    *,
    scm: Scm,
    h1_present: Callable[[], bool] = h1_login_item_present,
) -> int:
    from qp_cli.config import ConfigError, load_config
    from qp_cli.runstate import ExecStatusFile

    try:
        cfg = load_config(req.config)
    except ConfigError as exc:
        note(f"install refused: config error: {exc}")
        return exitcodes.USAGE
    name = req.name or default_name(cfg.execution_group)
    if h1_present():
        note(
            f"install refused: the H1 login item {H1_RUN_VALUE} is registered; H1 and H2 never coexist. "
            "Run deploy\\windows\\install-login-item.ps1 -Uninstall first"
        )
        return exitcodes.REFUSED
    status = ExecStatusFile.load(cfg.status_path)
    if status is not None and status.process_alive():
        note("install refused: qp-exec is running; stop it with `qp down` first")
        return exitcodes.REFUSED
    if scm.query(name) is not None:
        note(f"install refused: service {name} already exists; it is never reconfigured in place")
        return exitcodes.REFUSED
    note(SCAFFOLD_WARNING)
    account = req.account or f"NT SERVICE\\{name}"
    command = bin_path(req)
    scm.create(name, f"quant-platform qp-exec ({cfg.execution_group})", command, account)
    try:
        scm.set_failure_actions(name, ())
        scm.set_preshutdown_timeout(name, req.preshutdown_ms)
    except OSError as exc:
        note(f"install failed while configuring {name} ({exc}); the service was removed again")
        scm.delete(name)
        return exitcodes.FAILED
    emit(
        {
            "installed": name,
            "account": account,
            "bin_path": command,
            "start": "DEMAND",
            "failure_actions": [],
            "preshutdown_ms": req.preshutdown_ms,
            "production": False,
        }
    )
    return exitcodes.OK


def run_uninstall(name: str, *, scm: Scm) -> int:
    info = scm.query(name)
    if info is None:
        note(f"service {name} is not installed")
        return exitcodes.FAILED
    if info.state != SERVICE_STOPPED:
        note(f"uninstall refused: {name} is {info.state_name}; stop qp-exec with `qp down` first")
        return exitcodes.REFUSED
    scm.delete(name)
    emit({"uninstalled": name})
    return exitcodes.OK


def run_query(name: str, *, scm: Scm) -> int:
    info = scm.query(name)
    if info is None:
        note(f"service {name} is not installed")
        return exitcodes.FAILED
    emit(
        {
            "name": info.name,
            "state": info.state_name,
            "pid": info.pid or None,
            "win32_exit_code": info.win32_exit_code,
            "service_specific_exit_code": info.service_specific_exit_code,
        }
    )
    return exitcodes.OK
