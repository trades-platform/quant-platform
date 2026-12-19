"""`deploy/windows/` H1 scripts: what they may and may never do (doc/00 §4.3), checked as text on every OS."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3] / "deploy" / "windows"
QP_CMD = ROOT / "qp.cmd"
LOGIN_ITEM = ROOT / "install-login-item.ps1"
FORBIDDEN = re.compile(
    r"\bsc(\.exe)?\s+(stop|delete|config|failure)\b|taskkill|Stop-Process|Remove-Item[^\n]*lock|--accept-config|"
    r"exec\s+run",
    re.IGNORECASE,
)


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _code(path: Path) -> str:
    """Script text without comment lines / comment blocks (the rules apply to what runs)."""
    text = re.sub(r"<#.*?#>", "", _text(path), flags=re.DOTALL)
    return "\n".join(ln for ln in text.splitlines() if not re.match(r"\s*(rem\b|#|::)", ln, re.IGNORECASE))


def test_the_scripts_exist_with_windows_line_endings_in_checkouts() -> None:
    attrs = _text(Path(__file__).resolve().parents[3] / ".gitattributes")
    assert "*.cmd text eol=crlf" in attrs and "*.ps1 text eol=crlf" in attrs
    assert QP_CMD.is_file() and LOGIN_ITEM.is_file() and (ROOT / "README.md").is_file()


@pytest.mark.parametrize("path", [QP_CMD, LOGIN_ITEM], ids=lambda p: p.name)
def test_no_script_kills_processes_deletes_locks_or_accepts_config(path: Path) -> None:
    assert FORBIDDEN.search(_code(path)) is None


def test_qp_cmd_boots_the_active_app_root_isolated() -> None:
    code = _code(QP_CMD)
    launch = [ln for ln in code.splitlines() if "qp_boot.py" in ln and "%QP_BASE_PY%" in ln and "qp_cli" in ln]
    assert len(launch) == 1
    assert re.search(r'"%QP_BASE_PY%" -I -S "%QP_APP%\\qp_boot\.py" --root "app:%QP_APP%" qp_cli %\*', launch[0])
    assert r"%QP_HOME%\app\CURRENT" in code
    # A missing interpreter, CURRENT file or boot script is a usage error (rc 2), never a fallback.
    assert code.count("exit /b 2") >= 5
    assert "exit /b %ERRORLEVEL%" in code


def test_the_login_item_only_ever_brings_up_the_web_console() -> None:
    code = _code(LOGIN_ITEM)
    assert "SupportsShouldProcess = $true" in code and "$PSCmdlet.ShouldProcess" in code
    assert r"HKCU:\Software\Microsoft\Windows\CurrentVersion\Run" in code and "'QuantPlatformWeb'" in code
    assert "HKLM" not in code
    (command,) = re.findall(r'\$command = "(.*)"', code)
    assert command == r'`"$QpCmd`" up --web-only --config `"$Config`"'
    assert code.count("Set-ItemProperty") == 1 and "-Uninstall" in _text(LOGIN_ITEM)
    assert "Remove-ItemProperty -Path $RunKey -Name $ValueName" in code


@pytest.mark.skipif(sys.platform != "win32" or shutil.which("pwsh") is None, reason="needs Windows PowerShell 7")
def test_login_item_what_if_changes_nothing(tmp_path: Path) -> None:
    home = tmp_path / "qp"
    (home / "app").mkdir(parents=True)
    (home / "app" / "CURRENT").write_text("1.0\n", encoding="ascii")
    (home / "qp.toml").write_text("", encoding="utf-8")
    proc = subprocess.run(  # noqa: S603 - fixed argv, test-only
        [
            str(shutil.which("pwsh")),
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(LOGIN_ITEM),
            "-QpHome",
            str(home),
            "-BasePython",
            sys.executable,
            "-WhatIf",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "What if" in proc.stdout
    assert not (ROOT / "qp-env.cmd").exists()
