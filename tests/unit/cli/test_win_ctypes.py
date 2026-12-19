"""64-bit Windows ctypes prototypes and cross-platform process waits (checked on every OS with fakes)."""

from __future__ import annotations

import ast
import ctypes
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from qp_cli import procs, secrets
from qp_cli.procs import bind_signatures, is_alive, process_create_us, terminate_verified, wait_gone
from qp_cli.winsvc import scm as winsvc_scm
from qp_exec.app import job
from qp_web import offline

Table = dict[str, tuple[tuple[Any, ...], Any]]
_LIB_NAMES = {"_k32", "_kernel32", "_crypt32", "kernel32", "k32", "_advapi32", "advapi32"}
_PTR = ctypes.sizeof(ctypes.c_void_p)


def _dll_calls(module: Any) -> set[str]:
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    return {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in _LIB_NAMES
    }


def _secrets_table() -> Table:
    return {name: sig for table in secrets.dpapi_signatures().values() for name, sig in table.items()}


MODULES: list[tuple[Any, Any]] = [
    (job, job.kernel32_signatures),
    (procs, procs.kernel32_signatures),
    (secrets, _secrets_table),
    (offline, offline.kernel32_signatures),
    # One merged table per module: `_dll_calls` collects every DLL call of the module, whichever library it targets.
    (winsvc_scm, winsvc_scm.advapi32_signatures),
]


@pytest.mark.parametrize(("module", "table"), MODULES, ids=lambda m: getattr(m, "__name__", ""))
def test_every_win32_call_has_an_explicit_prototype(module: Any, table: Any) -> None:
    sigs: Table = table()
    called = _dll_calls(module)
    assert called, module.__name__
    assert called <= sigs.keys(), f"{module.__name__} calls {sorted(called - sigs.keys())} without argtypes/restype"
    for name, (argtypes, restype) in sigs.items():
        assert restype is not None, name
        assert all(a is not None for a in argtypes), name


def test_handles_and_pointers_are_pointer_width() -> None:
    k_job, k_proc, k_web, dp = job.kernel32_signatures(), procs.kernel32_signatures(), offline.kernel32_signatures(), (
        _secrets_table()
    )
    for sigs, name in [(k_job, "GetCurrentProcess"), (k_job, "CreateJobObjectW"), (k_proc, "OpenProcess"),
                       (k_proc, "GetCurrentProcess"), (k_web, "OpenProcess"), (dp, "LocalFree")]:
        assert ctypes.sizeof(sigs[name][1]) == _PTR, name
    for sigs, name in [(k_job, "IsProcessInJob"), (k_job, "AssignProcessToJobObject"), (k_job, "CloseHandle"),
                       (k_job, "SetInformationJobObject"), (k_proc, "TerminateProcess"),
                       (k_proc, "GetExitCodeProcess"), (k_proc, "CloseHandle"), (k_proc, "SetPriorityClass"),
                       (k_web, "GetProcessTimes"), (k_web, "CloseHandle"), (dp, "LocalFree")]:
        assert ctypes.sizeof(sigs[name][0][0]) == _PTR, name
    assert [ctypes.sizeof(a) for a in k_job["AssignProcessToJobObject"][0]] == [_PTR, _PTR]
    assert ctypes.sizeof(k_job["SetInformationJobObject"][0][2]) == _PTR


def test_service_control_handles_are_pointer_width() -> None:
    sigs = winsvc_scm.advapi32_signatures()
    for name in ("OpenSCManagerW", "CreateServiceW", "OpenServiceW", "RegisterServiceCtrlHandlerExW"):
        assert ctypes.sizeof(sigs[name][1]) == _PTR, name
    for name in ("CloseServiceHandle", "ChangeServiceConfig2W", "DeleteService", "QueryServiceStatusEx",
                 "SetServiceStatus"):
        assert ctypes.sizeof(sigs[name][0][0]) == _PTR, name
    assert ctypes.sizeof(sigs["CreateServiceW"][0][0]) == _PTR
    assert len(sigs["CreateServiceW"][0]) == 13


def test_bind_signatures_sets_argtypes_and_restype_on_each_function() -> None:
    sigs = job.kernel32_signatures()
    lib = SimpleNamespace(**{name: SimpleNamespace(argtypes=None, restype=ctypes.c_int) for name in sigs})
    assert bind_signatures(lib, sigs) is lib
    for name, (argtypes, restype) in sigs.items():
        fn = getattr(lib, name)
        assert fn.argtypes == list(argtypes) and fn.restype is restype


def test_wait_gone_polls_a_terminated_non_waited_process_until_it_exits() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])  # noqa: S603
    try:
        create = process_create_us(proc.pid)
        assert create is not None and is_alive(proc.pid, create)
        assert not wait_gone(proc.pid, create, timeout_s=0.1)
        assert terminate_verified(proc.pid, create)
        assert wait_gone(proc.pid, create, timeout_s=30)
        assert not is_alive(proc.pid, create)
    finally:
        proc.kill()
        proc.wait(timeout=30)


@pytest.mark.skipif(sys.platform != "win32", reason="live kernel32 calls")
def test_live_kernel32_calls_keep_the_64bit_pseudo_handle() -> None:
    assert job._k32.GetCurrentProcess() == ctypes.c_size_t(-1).value
    assert isinstance(job.in_outer_job(), bool)
    assert job.process_create_us() is not None
    assert procs.process_create_us(os.getpid()) is not None
    assert offline.process_create_us(os.getpid()) is not None
    dpapi = secrets.DpapiDecryptor()
    assert dpapi.unprotect(dpapi.protect(b"secret", b"salt"), b"salt") == b"secret"
