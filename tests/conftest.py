"""Global pytest session assertions for venv isolation (doc/01 §2, §4.1)."""

import importlib.metadata
import importlib.util
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# Browser E2E suites need the opt-in `e2e` dependency group (Playwright); without it they are not collected.
collect_ignore_glob = [] if importlib.util.find_spec("playwright") is not None else ["web/e2e"]


def _sdk_required() -> bool:
    pyproject = REPO_ROOT / "pyproject.toml"
    if not pyproject.is_file():
        return False
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    sdk = data.get("tool", {}).get("qp-gates", {}).get("sdk", {})
    return bool(isinstance(sdk, dict) and sdk.get("required") is True)


def pytest_sessionstart(session: pytest.Session) -> None:
    # doc/01 §2/§4.1: the Gateway server must never be co-installed with the SDK in venv-qp.
    parent_spec = importlib.util.find_spec("qmt_gateway")
    if parent_spec is not None and importlib.util.find_spec("qmt_gateway.service") is not None:
        raise pytest.UsageError("qmt_gateway.service is importable: Gateway server leaked into the test venv")
    try:
        importlib.metadata.distribution("qmt-gateway")
    except importlib.metadata.PackageNotFoundError:
        pass
    else:
        raise pytest.UsageError("distribution 'qmt-gateway' (server) is installed in the test venv")

    # Phase B (AD-01/X1): once SDK is required, assert qmt_gateway and qmt_gateway.sdk are present.
    if _sdk_required():
        if parent_spec is None or importlib.util.find_spec("qmt_gateway.sdk") is None:
            raise pytest.UsageError("qmt_gateway.sdk is not importable despite [tool.qp-gates.sdk].required = true")
