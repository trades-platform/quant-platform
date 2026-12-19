"""Win32 Service Control Manager seam for the H2 scaffold (doc/00 §4.3): prototypes, structures, adapter, dispatcher.

Only `advapi32` is called. Every call has an explicit prototype (`advapi32_signatures`) because ctypes defaults to
32-bit `int`, which truncates 64-bit `SC_HANDLE` / `SERVICE_STATUS_HANDLE` values. The structures and the table are
importable on every OS (the prototype test runs everywhere); the DLL is only loaded on win32.
"""

from __future__ import annotations

import ctypes
import sys
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any, Protocol

from qp_cli.procs import bind_signatures

# Access rights, service types and configuration levels (winsvc.h).
SC_MANAGER_CONNECT = 0x0001
SC_MANAGER_CREATE_SERVICE = 0x0002
SERVICE_QUERY_STATUS = 0x0004
SERVICE_CHANGE_CONFIG = 0x0002
SERVICE_DELETE = 0x00010000
SERVICE_WIN32_OWN_PROCESS = 0x00000010
SERVICE_DEMAND_START = 0x00000003
SERVICE_ERROR_NORMAL = 0x00000001
SERVICE_CONFIG_FAILURE_ACTIONS = 2
SERVICE_CONFIG_PRESHUTDOWN_INFO = 7
SC_STATUS_PROCESS_INFO = 0

# Service states, accepted controls and control codes.
SERVICE_STOPPED = 1
SERVICE_START_PENDING = 2
SERVICE_STOP_PENDING = 3
SERVICE_RUNNING = 4
SERVICE_ACCEPT_STOP = 0x00000001
SERVICE_ACCEPT_PRESHUTDOWN = 0x00000100
SERVICE_CONTROL_STOP = 0x00000001
SERVICE_CONTROL_INTERROGATE = 0x00000004
SERVICE_CONTROL_PRESHUTDOWN = 0x0000000F

NO_ERROR = 0
ERROR_CALL_NOT_IMPLEMENTED = 120
ERROR_SERVICE_SPECIFIC_ERROR = 1066
ERROR_SERVICE_DOES_NOT_EXIST = 1060

STATE_NAMES = {
    SERVICE_STOPPED: "STOPPED",
    SERVICE_START_PENDING: "START_PENDING",
    SERVICE_STOP_PENDING: "STOP_PENDING",
    SERVICE_RUNNING: "RUNNING",
}

SC_HANDLE = wintypes.HANDLE
SERVICE_STATUS_HANDLE = wintypes.HANDLE
_FUNCTYPE: Any = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
HANDLER_FUNCTION_EX = _FUNCTYPE(wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID)
SERVICE_MAIN_FUNCTION = _FUNCTYPE(None, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR))


class SERVICE_STATUS(ctypes.Structure):  # noqa: N801 - Win32 structure name
    _fields_ = [
        ("dwServiceType", wintypes.DWORD),
        ("dwCurrentState", wintypes.DWORD),
        ("dwControlsAccepted", wintypes.DWORD),
        ("dwWin32ExitCode", wintypes.DWORD),
        ("dwServiceSpecificExitCode", wintypes.DWORD),
        ("dwCheckPoint", wintypes.DWORD),
        ("dwWaitHint", wintypes.DWORD),
    ]


class SERVICE_STATUS_PROCESS(ctypes.Structure):  # noqa: N801 - Win32 structure name
    _fields_ = [
        *SERVICE_STATUS._fields_,
        ("dwProcessId", wintypes.DWORD),
        ("dwServiceFlags", wintypes.DWORD),
    ]


class SC_ACTION(ctypes.Structure):  # noqa: N801 - Win32 structure name
    _fields_ = [("Type", ctypes.c_int), ("Delay", wintypes.DWORD)]


class SERVICE_FAILURE_ACTIONSW(ctypes.Structure):  # noqa: N801 - Win32 structure name
    _fields_ = [
        ("dwResetPeriod", wintypes.DWORD),
        ("lpRebootMsg", wintypes.LPWSTR),
        ("lpCommand", wintypes.LPWSTR),
        ("cActions", wintypes.DWORD),
        ("lpsaActions", ctypes.POINTER(SC_ACTION)),
    ]


class SERVICE_PRESHUTDOWN_INFO(ctypes.Structure):  # noqa: N801 - Win32 structure name
    _fields_ = [("dwPreshutdownTimeout", wintypes.DWORD)]


class SERVICE_TABLE_ENTRYW(ctypes.Structure):  # noqa: N801 - Win32 structure name
    _fields_ = [("lpServiceName", wintypes.LPWSTR), ("lpServiceProc", SERVICE_MAIN_FUNCTION)]


def advapi32_signatures() -> dict[str, tuple[tuple[Any, ...], Any]]:
    """Exact prototypes of every advapi32 call in this module (handles are pointer-width)."""
    sc, ok, dword, wstr, lpvoid = SC_HANDLE, wintypes.BOOL, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPVOID
    return {
        "OpenSCManagerW": ((wstr, wstr, dword), sc),
        "CreateServiceW": (
            (sc, wstr, wstr, dword, dword, dword, dword, wstr, wstr, wintypes.LPDWORD, wstr, wstr, wstr),
            sc,
        ),
        "OpenServiceW": ((sc, wstr, dword), sc),
        "ChangeServiceConfig2W": ((sc, dword, lpvoid), ok),
        "DeleteService": ((sc,), ok),
        "QueryServiceStatusEx": ((sc, ctypes.c_int, lpvoid, dword, wintypes.LPDWORD), ok),
        "CloseServiceHandle": ((sc,), ok),
        "StartServiceCtrlDispatcherW": ((ctypes.POINTER(SERVICE_TABLE_ENTRYW),), ok),
        "RegisterServiceCtrlHandlerExW": ((wstr, HANDLER_FUNCTION_EX, lpvoid), SERVICE_STATUS_HANDLE),
        "SetServiceStatus": ((SERVICE_STATUS_HANDLE, ctypes.POINTER(SERVICE_STATUS)), ok),
    }


@dataclass(frozen=True, slots=True)
class ServiceInfo:
    """Read-only view of an installed service (`QueryServiceStatusEx`)."""

    name: str
    state: int
    pid: int
    win32_exit_code: int
    service_specific_exit_code: int

    @property
    def state_name(self) -> str:
        return STATE_NAMES.get(self.state, str(self.state))


class Scm(Protocol):
    """What `install` / `uninstall` / `query` need from the SCM (a fake in tests, `Win32Scm` on Windows)."""

    def query(self, name: str) -> ServiceInfo | None: ...

    def create(self, name: str, display_name: str, bin_path: str, account: str | None) -> None: ...

    def set_failure_actions(self, name: str, actions: tuple[tuple[int, int], ...]) -> None: ...

    def set_preshutdown_timeout(self, name: str, timeout_ms: int) -> None: ...

    def delete(self, name: str) -> None: ...


StatusSetter = Callable[[SERVICE_STATUS], None]


class ServiceHost(Protocol):
    def handler(self, control: int) -> int: ...

    def run(self) -> int: ...


if sys.platform == "win32":
    _advapi32 = bind_signatures(ctypes.WinDLL("advapi32", use_last_error=True), advapi32_signatures())

    def _check(ok: object, what: str) -> None:
        if not ok:
            raise OSError(ctypes.get_last_error(), f"{what} failed")

    class Win32Scm:
        """`Scm` over advapi32; every handle is closed on every path."""

        def _manager(self, access: int) -> int:
            handle = _advapi32.OpenSCManagerW(None, None, access)
            _check(handle, "OpenSCManagerW")
            return int(handle)

        def _open(self, name: str, access: int) -> int | None:
            mgr = self._manager(SC_MANAGER_CONNECT)
            try:
                handle = _advapi32.OpenServiceW(mgr, name, access)
                if not handle:
                    err = ctypes.get_last_error()
                    if err == ERROR_SERVICE_DOES_NOT_EXIST:
                        return None
                    raise OSError(err, "OpenServiceW failed")
                return int(handle)
            finally:
                _advapi32.CloseServiceHandle(mgr)

        def query(self, name: str) -> ServiceInfo | None:
            handle = self._open(name, SERVICE_QUERY_STATUS)
            if handle is None:
                return None
            try:
                st = SERVICE_STATUS_PROCESS()
                needed = wintypes.DWORD(0)
                ok = _advapi32.QueryServiceStatusEx(
                    handle, SC_STATUS_PROCESS_INFO, ctypes.byref(st), ctypes.sizeof(st), ctypes.byref(needed)
                )
                _check(ok, "QueryServiceStatusEx")
                return ServiceInfo(
                    name, st.dwCurrentState, st.dwProcessId, st.dwWin32ExitCode, st.dwServiceSpecificExitCode
                )
            finally:
                _advapi32.CloseServiceHandle(handle)

        def create(self, name: str, display_name: str, bin_path: str, account: str | None) -> None:
            mgr = self._manager(SC_MANAGER_CONNECT | SC_MANAGER_CREATE_SERVICE)
            try:
                handle = _advapi32.CreateServiceW(
                    mgr,
                    name,
                    display_name,
                    SERVICE_QUERY_STATUS | SERVICE_CHANGE_CONFIG | SERVICE_DELETE,
                    SERVICE_WIN32_OWN_PROCESS,
                    SERVICE_DEMAND_START,
                    SERVICE_ERROR_NORMAL,
                    bin_path,
                    None,
                    None,
                    None,
                    account,
                    None,
                )
                _check(handle, "CreateServiceW")
                _advapi32.CloseServiceHandle(handle)
            finally:
                _advapi32.CloseServiceHandle(mgr)

        def _change(self, name: str, level: int, info: ctypes.Structure) -> None:
            handle = self._open(name, SERVICE_CHANGE_CONFIG)
            if handle is None:
                raise OSError(ERROR_SERVICE_DOES_NOT_EXIST, f"service {name} does not exist")
            try:
                _check(_advapi32.ChangeServiceConfig2W(handle, level, ctypes.byref(info)), "ChangeServiceConfig2W")
            finally:
                _advapi32.CloseServiceHandle(handle)

        def set_failure_actions(self, name: str, actions: tuple[tuple[int, int], ...]) -> None:
            # cActions = 0 with a non-NULL lpsaActions deletes the reset period and every failure action.
            array = (SC_ACTION * max(len(actions), 1))(*(SC_ACTION(t, d) for t, d in actions))
            info = SERVICE_FAILURE_ACTIONSW(0, None, None, len(actions), array)
            self._change(name, SERVICE_CONFIG_FAILURE_ACTIONS, info)

        def set_preshutdown_timeout(self, name: str, timeout_ms: int) -> None:
            self._change(name, SERVICE_CONFIG_PRESHUTDOWN_INFO, SERVICE_PRESHUTDOWN_INFO(timeout_ms))

        def delete(self, name: str) -> None:
            handle = self._open(name, SERVICE_DELETE)
            if handle is None:
                raise OSError(ERROR_SERVICE_DOES_NOT_EXIST, f"service {name} does not exist")
            try:
                _check(_advapi32.DeleteService(handle), "DeleteService")
            finally:
                _advapi32.CloseServiceHandle(handle)

    def dispatch(name: str, build: Callable[[StatusSetter], ServiceHost]) -> int:
        """Hand this thread to the SCM dispatcher; `build(set_status)` makes the host before any control arrives."""
        state: dict[str, Any] = {"handle": None, "rc": 1}

        def set_status(status: SERVICE_STATUS) -> None:
            handle = state["handle"]
            if handle:
                _advapi32.SetServiceStatus(handle, ctypes.byref(status))

        host = build(set_status)

        def handler_ex(control: int, event_type: int, event_data: Any, context: Any) -> int:
            return host.handler(control)

        handler_cb = HANDLER_FUNCTION_EX(handler_ex)

        def service_main(argc: int, argv: Any) -> None:
            handle = _advapi32.RegisterServiceCtrlHandlerExW(name, handler_cb, None)
            if not handle:
                return
            state["handle"] = handle
            state["rc"] = host.run()

        main_cb = SERVICE_MAIN_FUNCTION(service_main)
        table = (SERVICE_TABLE_ENTRYW * 2)(SERVICE_TABLE_ENTRYW(name, main_cb), SERVICE_TABLE_ENTRYW(None, None))
        _check(_advapi32.StartServiceCtrlDispatcherW(table), "StartServiceCtrlDispatcherW")
        return int(state["rc"])

    def default_scm() -> Scm:
        return Win32Scm()

else:

    def dispatch(name: str, build: Callable[[StatusSetter], ServiceHost]) -> int:
        raise OSError("the Service Control Manager exists only on Windows")

    def default_scm() -> Scm:
        raise OSError("the Service Control Manager exists only on Windows")
