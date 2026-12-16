"""Content-addressed environment id (doc/06 §5.2).

`env_id = sha256(canonical{build rules version, Python implementation/version/ABI, platform tag, strategy wheel
SHA-256, every host-runtime wheel SHA-256, lock file SHA-256})`. Any input change yields a new id; identical
inputs always rebuild to the same id.
"""

from __future__ import annotations

import hashlib
import json
import platform
import subprocess
import sys
import sysconfig
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

BUILD_RULES_VER = "qp-env-build/1"

_PROBE = (
    "import json,platform,sys,sysconfig;"
    "v=sys.version_info;"
    "print(json.dumps({'implementation':sys.implementation.name,'version':platform.python_version(),"
    "'abi':sysconfig.get_config_var('SOABI') or f'cp{v.major}{v.minor}','platform':sysconfig.get_platform()}))"
)


@dataclass(frozen=True, slots=True)
class PythonTarget:
    implementation: str
    version: str
    abi: str
    platform: str

    @staticmethod
    def normalize_platform(tag: str) -> str:
        return tag.replace("-", "_").replace(".", "_").lower()


def current_python_target() -> PythonTarget:
    v = sys.version_info
    abi = sysconfig.get_config_var("SOABI") or f"cp{v.major}{v.minor}"
    return PythonTarget(
        sys.implementation.name,
        platform.python_version(),
        str(abi),
        PythonTarget.normalize_platform(sysconfig.get_platform()),
    )


def probe_python_target(python: Path, *, timeout_s: float = 30.0) -> PythonTarget:
    out = subprocess.run(  # noqa: S603 -- fixed probe script against an explicit interpreter path
        [str(python), "-I", "-c", _PROBE], capture_output=True, check=True, timeout=timeout_s
    )
    data = json.loads(out.stdout.decode("utf-8"))
    return PythonTarget(
        str(data["implementation"]),
        str(data["version"]),
        str(data["abi"]),
        PythonTarget.normalize_platform(str(data["platform"])),
    )


def env_id_inputs(
    *,
    target: PythonTarget,
    strategy_wheel_sha256: str,
    host_wheel_sha256s: Sequence[str],
    lock_sha256: str,
    rules_ver: str = BUILD_RULES_VER,
) -> dict[str, object]:
    return {
        "rules_ver": rules_ver,
        "python": asdict(target),
        "strategy_wheel_sha256": strategy_wheel_sha256,
        "host_wheels_sha256": sorted(host_wheel_sha256s),
        "lock_sha256": lock_sha256,
    }


def compute_env_id(inputs: dict[str, object]) -> str:
    canon = json.dumps(inputs, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return hashlib.sha256(canon).hexdigest()
