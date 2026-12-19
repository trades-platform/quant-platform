"""Unit tests for the read-only account catalog query (`qp_broker_qmt.catalog`)."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any, Literal

import msgspec
import pytest
from qmt_gateway.domain import nb_wire as w
from qmt_gateway.domain.enums import AccountReadiness, AccountType
from qmt_gateway.errors import ConfigError, GatewayError
from qmt_gateway.sdk.errors import ClientFailedError, SdkUsageError

from qp_broker_qmt.catalog import AccountCatalogConfig, CatalogError, fetch_account_catalog


def _cfg() -> AccountCatalogConfig:
    return AccountCatalogConfig(
        url="tcp://127.0.0.1:7201",
        identity="qpm-g1",
        secret="s3cr3t",  # noqa: S106 - synthetic test fixture
        gateway_id="gw1",
    )


class _FakeCatalogClient:
    def __init__(
        self,
        *,
        mappings: w.GetAccountMappingsResultDTO | None = None,
        discovered: w.GetDiscoveredAccountsResultDTO | None = None,
        error: Exception | None = None,
    ) -> None:
        self.mappings = mappings or w.GetAccountMappingsResultDTO(mappings=[], server_us=100)
        self.discovered = discovered or w.GetDiscoveredAccountsResultDTO(agents=[], items=[], server_us=120)
        self.error = error
        self.started = False
        self.closed = False
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def start(self) -> None:
        self.started = True

    async def wait_ready(self, *, timeout: float) -> None:
        self.calls.append(("wait_ready", {"timeout": timeout}))
        if self.error is not None:
            raise self.error

    async def get_account_mappings(
        self, *, include_revoked: bool = False, agent_id: str | None = None, timeout: float | None = None
    ) -> w.GetAccountMappingsResultDTO:
        self.calls.append(("get_account_mappings", {"include_revoked": include_revoked, "agent_id": agent_id}))
        return self.mappings

    async def get_discovered_accounts(
        self,
        *,
        status: Literal["pending", "ignored", "approved", "all"] = "pending",
        agent_id: str | None = None,
        timeout: float | None = None,
    ) -> w.GetDiscoveredAccountsResultDTO:
        self.calls.append(("get_discovered_accounts", {"status": status, "agent_id": agent_id}))
        return self.discovered

    async def close(self) -> None:
        self.closed = True


def test_fetch_account_catalog_maps_dtos_and_closes() -> None:
    fake = _FakeCatalogClient(
        mappings=w.GetAccountMappingsResultDTO(
            mappings=[
                w.AccountMappingDTO(
                    account_id="acc_a",
                    account_type=AccountType.STOCK,
                    provider="qmt",
                    agent_id="ag1",
                    broker_account_mask="****1234",
                    source="overlay",
                    state="active",
                    effective=True,
                    pending_restart=False,
                    readiness=AccountReadiness.READY,
                    risk_configured=True,
                    in_scope=False,
                    updated_us=123456,
                )
            ],
            server_us=200,
        ),
        discovered=w.GetDiscoveredAccountsResultDTO(
            agents=[
                w.DiscoveryAgentDTO(
                    agent_id="ag1",
                    provider="qmt",
                    connected=True,
                    register_state="ok",
                    last_register_us=190,
                    missing=0,
                    unexpected=1,
                )
            ],
            items=[
                w.DiscoveredAccountDTO(
                    discovery_id=7,
                    agent_id="ag1",
                    provider="qmt",
                    broker_account_mask="****5678",
                    trust="UNVERIFIED",
                    declared_account_types=[AccountType.CREDIT],
                    present=True,
                    stale=False,
                    first_seen_us=100,
                    last_reported_us=190,
                    status="pending",
                    effective_status="pending",
                    mapped_account_id=None,
                    mapped_account_type=None,
                    mapping_source=None,
                    type_report_mismatch=False,
                )
            ],
            server_us=210,
        ),
    )

    def factory(*, accounts: Sequence[str], initial_replay: Literal["live", "earliest"]) -> Any:
        assert accounts == ()
        assert initial_replay == "live"
        return fake

    snap = asyncio.run(fetch_account_catalog(_cfg(), include_revoked=True, status="pending", client_factory=factory))
    assert fake.started and fake.closed
    assert snap.server_us == 210
    assert len(snap.mappings) == 1
    assert snap.mappings[0].account_id == "acc_a"
    assert snap.mappings[0].account_type == "STOCK"
    assert snap.mappings[0].readiness == "READY"
    assert snap.mappings[0].in_scope is False
    assert len(snap.discovered) == 1
    assert snap.discovered[0].broker_account_mask == "****5678"
    assert snap.discovered[0].declared_account_types == ("CREDIT",)
    assert len(snap.agents) == 1
    assert snap.agents[0].unexpected == 1


def test_fetch_account_catalog_maps_gateway_error_and_closes() -> None:
    fake = _FakeCatalogClient(error=GatewayError("E_FORBIDDEN", "allow_account_catalog disabled"))

    def factory(*, accounts: Sequence[str], initial_replay: Literal["live", "earliest"]) -> Any:
        return fake

    with pytest.raises(CatalogError) as exc_info:
        asyncio.run(fetch_account_catalog(_cfg(), client_factory=factory))
    assert exc_info.value.code == "E_FORBIDDEN"
    assert fake.closed


SECRET = "s3cr3t"  # noqa: S105 - synthetic test fixture


class _FailingClient(_FakeCatalogClient):
    """Raises `error` at one step (`start` / `wait_ready` / `rpc`); `close` may fail too."""

    def __init__(self, error: BaseException, at: str, *, close_error: Exception | None = None) -> None:
        super().__init__()
        self.fail, self.at, self.close_error = error, at, close_error

    async def start(self) -> None:
        self.started = True
        if self.at == "start":
            raise self.fail

    async def wait_ready(self, *, timeout: float) -> None:
        if self.at == "wait_ready":
            raise self.fail

    async def get_account_mappings(
        self, *, include_revoked: bool = False, agent_id: str | None = None, timeout: float | None = None
    ) -> w.GetAccountMappingsResultDTO:
        if self.at == "rpc":
            raise self.fail
        return self.mappings

    async def close(self) -> None:
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


def _run_failing(client: _FailingClient) -> CatalogError:
    with pytest.raises(CatalogError) as exc_info:
        asyncio.run(fetch_account_catalog(_cfg(), client_factory=lambda **_kw: client))
    return exc_info.value


@pytest.mark.parametrize("at", ["start", "wait_ready", "rpc"])
@pytest.mark.parametrize(
    ("error", "code", "detail"),
    [
        (TimeoutError(SECRET), "E_TIMEOUT", "gateway account catalog query timed out"),
        (ConnectionRefusedError(SECRET), "E_CONNECT", "ConnectionRefusedError"),
        (ClientFailedError("no_progress", SECRET), "E_CLIENT", "ClientFailedError"),
        (ConfigError(SECRET), "E_CLIENT", "ConfigError"),
        (SdkUsageError(SECRET), "E_CLIENT", "SdkUsageError"),
        (msgspec.DecodeError(SECRET), "E_CLIENT", "DecodeError"),
        (GatewayError("E_AUTH", f"bad token {SECRET}"), "E_AUTH", "bad token ***"),
    ],
)
def test_failures_map_to_catalog_error_close_and_never_leak_the_secret(
    at: str, error: Exception, code: str, detail: str
) -> None:
    client = _FailingClient(error, at)
    exc = _run_failing(client)
    assert (exc.code, exc.detail) == (code, detail) and client.closed
    assert SECRET not in str(exc) and exc.__cause__ is None and exc.__suppress_context__


def test_close_failure_does_not_mask_the_original_error() -> None:
    client = _FailingClient(ClientFailedError("handler_error"), "rpc", close_error=RuntimeError("close broke"))
    assert _run_failing(client).code == "E_CLIENT" and client.closed


def test_cancellation_propagates_and_still_closes() -> None:
    client = _FailingClient(asyncio.CancelledError(), "wait_ready", close_error=RuntimeError("close broke"))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(fetch_account_catalog(_cfg(), client_factory=lambda **_kw: client))
    assert client.closed


def test_client_constructor_config_error_maps_to_e_client() -> None:
    def factory(**_kw: Any) -> Any:
        raise ConfigError(f"bad option {SECRET}")

    with pytest.raises(CatalogError) as exc_info:
        asyncio.run(fetch_account_catalog(_cfg(), client_factory=factory))
    assert (exc_info.value.code, exc_info.value.detail) == ("E_CLIENT", "ConfigError")


@pytest.mark.parametrize("field", ["url", "identity", "secret", "gateway_id"])
def test_account_catalog_config_rejects_empty_required_fields(field: str) -> None:
    kw: dict[str, Any] = {"url": "tcp://127.0.0.1:7201", "identity": "qpm-g1", "secret": SECRET, "gateway_id": "gw1"}
    kw[field] = ""
    with pytest.raises(ValueError):  # noqa: PT011 - message wording belongs to the shared validator
        AccountCatalogConfig(**kw)


def test_account_catalog_config_repr_hides_the_secret() -> None:
    assert SECRET not in repr(_cfg())
