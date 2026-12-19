@echo off
rem quant-platform operator shell (H1): `qp up`, `qp down`, `qp status`, `qp logs`, ... through qp_boot.
rem
rem Runs the PSF base interpreter isolated (-I -S) on the immutable app root named by %QP_HOME%\app\CURRENT, so no
rem venv redirector or console trampoline sits between the operator and qp. QP_HOME and QP_BASE_PY come from the
rem environment or from qp-env.cmd next to this file (written by install-login-item.ps1).
rem This shell never kills processes, never deletes locks and never accepts config changes on its own.
setlocal EnableExtensions
if exist "%~dp0qp-env.cmd" call "%~dp0qp-env.cmd"
if not defined QP_HOME (
  echo qp: QP_HOME is not set 1>&2
  exit /b 2
)
if not defined QP_BASE_PY (
  echo qp: QP_BASE_PY is not set 1>&2
  exit /b 2
)
if not exist "%QP_BASE_PY%" (
  echo qp: base python "%QP_BASE_PY%" not found 1>&2
  exit /b 2
)
if not exist "%QP_HOME%\app\CURRENT" (
  echo qp: "%QP_HOME%\app\CURRENT" not found; build and activate an app version with tools\build_venvs.py 1>&2
  exit /b 2
)
set "QP_APP_VER="
set /p QP_APP_VER=<"%QP_HOME%\app\CURRENT"
if not defined QP_APP_VER (
  echo qp: "%QP_HOME%\app\CURRENT" is empty 1>&2
  exit /b 2
)
set "QP_APP=%QP_HOME%\app\%QP_APP_VER%"
if not exist "%QP_APP%\qp_boot.py" (
  echo qp: "%QP_APP%\qp_boot.py" not found 1>&2
  exit /b 2
)
if /i "%~1"=="up" (
  reg query "HKLM\SYSTEM\CurrentControlSet\Services" /k /f "qp-exec-" >nul 2>&1 && (
    echo qp: warning: an H2 qp-exec service is installed; H1 and H2 must not coexist 1>&2
  )
)
"%QP_BASE_PY%" -I -S "%QP_APP%\qp_boot.py" --root "app:%QP_APP%" qp_cli %*
exit /b %ERRORLEVEL%
