"""Read-only account catalog query (`get_account_mappings` + `get_discovered_accounts`) for qmt-gateway-sdk >=0.2.0.

Opens a short-lived `GatewayClient` with `seq_store_path=None` (never advances or mutates an event cursor), fetches
mappings and discovered declarations, maps them to pure dataclasses, and always closes the client.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import msgspec
from qmt_gateway.domain import nb_wire as w
from qmt_gateway.errors import ConfigError, GatewayError
from qmt_gateway.sdk.client import GatewayClient
from qmt_gateway.sdk.errors import ClientFailedError, SdkUsageError

from qp_broker_qmt.config import (
    _MAX_FRAME_BYTES,
    ChannelBinding,
    ChannelMode,
    TlsClientSettings,
    WireCodec,
    ZmqClientSettings,
    _base_client_kwargs,
    _validate_common,
)


class CatalogError(Exception):
    """Failure querying the Gateway account catalog; never contains secret material."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class CatalogClientFactory(Protocol):
    def __call__(self, *, accounts: Sequence[str], initial_replay: Literal["live", "earliest"]) -> Any: ...


@dataclass(frozen=True, kw_only=True, slots=True)
class AccountCatalogConfig:
    """Configuration for a short-lived read-only account catalog query."""

    url: str
    identity: str
    secret: str = field(repr=False)
    gateway_id: str
    broker_id: str = "qmt"
    tls: TlsClientSettings | None = field(default=None, repr=False)
    zmq: ZmqClientSettings | None = field(default=None, repr=False)
    channel_mode: ChannelMode = "multiplexed"
    channel_binding: ChannelBinding = "required"
    codecs: tuple[WireCodec, ...] = ("msgpack", "json")
    max_frame_bytes: int = _MAX_FRAME_BYTES
    event_queue_max: int = 10_000
    event_queue_max_bytes: int = 32 << 20
    seq_flush_interval_ms: int = 200
    connect_timeout_ms: int = 5_000
    handshake_timeout_ms: int = 5_000
    query_timeout_ms: int = 5_000
    client_instance_id: str | None = None

    def __post_init__(self) -> None:
        _validate_common(
            url=self.url,
            identity=self.identity,
            secret=self.secret,
            broker_id=self.broker_id,
            gateway_id=self.gateway_id,
            channel_mode=self.channel_mode,
            channel_binding=self.channel_binding,
            codecs=self.codecs,
            max_frame_bytes=self.max_frame_bytes,
            event_queue_max=self.event_queue_max,
            event_queue_max_bytes=self.event_queue_max_bytes,
            seq_flush_interval_ms=self.seq_flush_interval_ms,
            connect_timeout_ms=self.connect_timeout_ms,
            handshake_timeout_ms=self.handshake_timeout_ms,
            query_timeout_ms=self.query_timeout_ms,
            seq_store_path=None,
        )

    def client_kwargs(self) -> dict[str, Any]:
        return _base_client_kwargs(
            gateway_id=self.gateway_id,
            tls=self.tls,
            zmq=self.zmq,
            channel_mode=self.channel_mode,
            channel_binding=self.channel_binding,
            codecs=self.codecs,
            max_frame_bytes=self.max_frame_bytes,
            event_queue_max=self.event_queue_max,
            event_queue_max_bytes=self.event_queue_max_bytes,
            seq_flush_interval_ms=self.seq_flush_interval_ms,
            connect_timeout_ms=self.connect_timeout_ms,
            handshake_timeout_ms=self.handshake_timeout_ms,
            query_timeout_ms=self.query_timeout_ms,
            trade_timeout_ms=5_000,
            market_data_timeout_ms=35_000,
            seq_store_path=None,
            client_instance_id=self.client_instance_id,
        )


@dataclass(frozen=True, slots=True)
class CatalogMapping:
    account_id: str
    account_type: str
    provider: str
    agent_id: str
    broker_account_mask: str
    source: str
    state: str | None
    effective: bool
    pending_restart: bool
    readiness: str | None
    risk_configured: bool
    in_scope: bool
    updated_us: int | None


@dataclass(frozen=True, slots=True)
class CatalogDiscovered:
    discovery_id: int
    agent_id: str
    provider: str
    broker_account_mask: str
    trust: str
    declared_account_types: tuple[str, ...]
    present: bool
    stale: bool
    first_seen_us: int
    last_reported_us: int
    status: str
    effective_status: str
    mapped_account_id: str | None
    mapped_account_type: str | None
    mapping_source: str | None
    type_report_mismatch: bool


@dataclass(frozen=True, slots=True)
class CatalogAgent:
    agent_id: str
    provider: str
    connected: bool
    register_state: str
    last_register_us: int | None
    missing: int
    unexpected: int


@dataclass(frozen=True, slots=True)
class AccountCatalogSnapshot:
    mappings: tuple[CatalogMapping, ...]
    discovered: tuple[CatalogDiscovered, ...]
    agents: tuple[CatalogAgent, ...]
    server_us: int


def _scrub(text: str, secret: str) -> str:
    return text.replace(secret, "***") if secret else text


def _enum_val(v: Any) -> str:
    return str(v.value) if hasattr(v, "value") else str(v)


def _map_mapping(dto: w.AccountMappingDTO) -> CatalogMapping:
    return CatalogMapping(
        account_id=dto.account_id,
        account_type=_enum_val(dto.account_type),
        provider=dto.provider,
        agent_id=dto.agent_id,
        broker_account_mask=dto.broker_account_mask,
        source=dto.source,
        state=dto.state,
        effective=dto.effective,
        pending_restart=dto.pending_restart,
        readiness=None if dto.readiness is None else _enum_val(dto.readiness),
        risk_configured=dto.risk_configured,
        in_scope=dto.in_scope,
        updated_us=dto.updated_us,
    )


def _map_discovered(dto: w.DiscoveredAccountDTO) -> CatalogDiscovered:
    return CatalogDiscovered(
        discovery_id=dto.discovery_id,
        agent_id=dto.agent_id,
        provider=dto.provider,
        broker_account_mask=dto.broker_account_mask,
        trust=dto.trust,
        declared_account_types=tuple(_enum_val(t) for t in dto.declared_account_types),
        present=dto.present,
        stale=dto.stale,
        first_seen_us=dto.first_seen_us,
        last_reported_us=dto.last_reported_us,
        status=dto.status,
        effective_status=dto.effective_status,
        mapped_account_id=dto.mapped_account_id,
        mapped_account_type=None if dto.mapped_account_type is None else _enum_val(dto.mapped_account_type),
        mapping_source=dto.mapping_source,
        type_report_mismatch=dto.type_report_mismatch,
    )


def _map_agent(dto: w.DiscoveryAgentDTO) -> CatalogAgent:
    return CatalogAgent(
        agent_id=dto.agent_id,
        provider=dto.provider,
        connected=dto.connected,
        register_state=dto.register_state,
        last_register_us=dto.last_register_us,
        missing=dto.missing,
        unexpected=dto.unexpected,
    )


async def fetch_account_catalog(
    cfg: AccountCatalogConfig,
    *,
    include_revoked: bool = False,
    status: Literal["pending", "ignored", "approved", "all"] = "pending",
    agent_id: str | None = None,
    client_factory: CatalogClientFactory | None = None,
) -> AccountCatalogSnapshot:
    """Connect once, read account mappings and discovered declarations, and close.

    Every failure surfaces as `CatalogError` whose detail is the server's error message or an exception type name,
    never a local exception text (and never the session secret).
    """
    factory: CatalogClientFactory
    if client_factory is not None:
        factory = client_factory
    else:

        def _default_factory(*, accounts: Sequence[str], initial_replay: Literal["live", "earliest"]) -> GatewayClient:
            return GatewayClient(
                cfg.url,
                cfg.identity,
                cfg.secret,
                accounts=accounts,
                initial_replay=initial_replay,
                **cfg.client_kwargs(),
            )

        factory = _default_factory

    try:
        client = factory(accounts=(), initial_replay="live")
    except (ConfigError, SdkUsageError) as exc:
        raise CatalogError("E_CLIENT", type(exc).__name__) from None
    ready_timeout_s = (cfg.connect_timeout_ms + cfg.handshake_timeout_ms) / 1000.0
    query_timeout_s = cfg.query_timeout_ms / 1000.0
    try:
        await client.start()
        await client.wait_ready(timeout=ready_timeout_s)
        mappings_res: w.GetAccountMappingsResultDTO = await client.get_account_mappings(
            include_revoked=include_revoked, agent_id=agent_id, timeout=query_timeout_s
        )
        discovered_res: w.GetDiscoveredAccountsResultDTO = await client.get_discovered_accounts(
            status=status, agent_id=agent_id, timeout=query_timeout_s
        )
    except GatewayError as exc:
        raise CatalogError(exc.code, _scrub(exc.msg, cfg.secret)) from None
    except TimeoutError:
        raise CatalogError("E_TIMEOUT", "gateway account catalog query timed out") from None
    except OSError as exc:
        raise CatalogError("E_CONNECT", type(exc).__name__) from None
    except (ClientFailedError, ConfigError, SdkUsageError, msgspec.DecodeError) as exc:
        raise CatalogError("E_CLIENT", type(exc).__name__) from None
    except asyncio.CancelledError:
        raise
    finally:
        # A close failure must not replace the original error; CancelledError (BaseException) still propagates.
        with contextlib.suppress(Exception):
            await client.close()

    return AccountCatalogSnapshot(
        mappings=tuple(_map_mapping(m) for m in mappings_res.mappings),
        discovered=tuple(_map_discovered(d) for d in discovered_res.items),
        agents=tuple(_map_agent(a) for a in discovered_res.agents),
        server_us=max(mappings_res.server_us, discovered_res.server_us),
    )


__all__ = [
    "AccountCatalogConfig",
    "AccountCatalogSnapshot",
    "CatalogAgent",
    "CatalogClientFactory",
    "CatalogDiscovered",
    "CatalogError",
    "CatalogMapping",
    "fetch_account_catalog",
]
