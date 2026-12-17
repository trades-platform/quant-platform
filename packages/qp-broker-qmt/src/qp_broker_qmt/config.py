"""Configuration dataclasses for qpx (BrokerPort), qpd (MarketDataSource), and qpm (MonitorEventPort)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from qmt_gateway.sdk.types import TlsClientSettings, ZmqClientSettings

from qp_contracts.enums import M1_ADJUST_MODES, AdjustMode, OrderBiz, PriceType
from qp_contracts.ids import is_valid
from qp_contracts.model.common import ExecDomain

ChannelMode = Literal["multiplexed", "split"]
ChannelBinding = Literal["required", "allow_none"]
WireCodec = Literal["msgpack", "json"]
DataRole = Literal["SIGNAL", "REFERENCE"]

DEFAULT_M1_BIZ: frozenset[OrderBiz] = frozenset(
    {
        OrderBiz.BUY,
        OrderBiz.SELL,
        OrderBiz.COLLATERAL_BUY,
        OrderBiz.COLLATERAL_SELL,
    }
)
DEFAULT_M1_PRICE_TYPES: frozenset[PriceType] = frozenset({PriceType.LIMIT})
_VALID_CODECS: frozenset[str] = frozenset({"msgpack", "json"})
_VALID_CHANNEL_MODES: frozenset[str] = frozenset({"multiplexed", "split"})
_VALID_CHANNEL_BINDINGS: frozenset[str] = frozenset({"required", "allow_none"})
_MIN_FRAME_BYTES = 1 << 20
MONITOR_IDENTITY_PREFIX = "qpm-"
DATA_IDENTITY_PREFIX = "qpd-"


def _require_identity_prefix(identity: str, prefix: str) -> None:
    group = identity.removeprefix(prefix)
    if group == identity or not group:
        raise ValueError(f"identity must be '{prefix}<execution_group>', got {identity!r}")
_MAX_FRAME_BYTES = 32 << 20


def _require_int(name: str, value: object, *, min_value: int, max_value: int | None = None) -> None:
    if type(value) is not int or value < min_value or (max_value is not None and value > max_value):
        bound = f"[{min_value}, {max_value}]" if max_value is not None else f">= {min_value}"
        raise ValueError(f"{name} must be an int {bound}, got {value!r}")


def _validate_common(
    *,
    url: str,
    identity: str,
    secret: str,
    broker_id: str,
    gateway_id: str,
    channel_mode: str,
    channel_binding: str,
    codecs: tuple[WireCodec, ...],
    max_frame_bytes: int,
    event_queue_max: int,
    event_queue_max_bytes: int,
    seq_flush_interval_ms: int,
    connect_timeout_ms: int,
    handshake_timeout_ms: int,
    query_timeout_ms: int,
    seq_store_path: str | None,
) -> None:
    if not url.strip():
        raise ValueError("url must be a non-empty string")
    if not is_valid("strategy_id", identity):
        raise ValueError(f"invalid identity/strategy_id: {identity!r}")
    if not secret:
        raise ValueError("secret must be a non-empty string")
    if not is_valid("broker_id", broker_id):
        raise ValueError(f"invalid broker_id: {broker_id!r}")
    if not is_valid("short_str", gateway_id):
        raise ValueError(f"invalid gateway_id: {gateway_id!r}")
    if channel_mode not in _VALID_CHANNEL_MODES:
        raise ValueError(f"invalid channel_mode: {channel_mode!r}")
    if channel_binding not in _VALID_CHANNEL_BINDINGS:
        raise ValueError(f"invalid channel_binding: {channel_binding!r}")
    if not (1 <= len(codecs) <= 2) or len(set(codecs)) != len(codecs) or not set(codecs) <= _VALID_CODECS:
        raise ValueError(f"codecs must be 1-2 distinct entries of msgpack/json, got {codecs!r}")
    _require_int("max_frame_bytes", max_frame_bytes, min_value=_MIN_FRAME_BYTES, max_value=_MAX_FRAME_BYTES)
    _require_int("event_queue_max", event_queue_max, min_value=2)
    _require_int("event_queue_max_bytes", event_queue_max_bytes, min_value=2)
    _require_int("seq_flush_interval_ms", seq_flush_interval_ms, min_value=1)
    _require_int("connect_timeout_ms", connect_timeout_ms, min_value=1)
    _require_int("handshake_timeout_ms", handshake_timeout_ms, min_value=1)
    _require_int("query_timeout_ms", query_timeout_ms, min_value=1)
    if seq_store_path is not None and not seq_store_path.strip():
        raise ValueError("seq_store_path must be None or a non-empty path string")


def _base_client_kwargs(
    *,
    gateway_id: str,
    tls: TlsClientSettings | None,
    zmq: ZmqClientSettings | None,
    channel_mode: ChannelMode,
    channel_binding: ChannelBinding,
    codecs: tuple[WireCodec, ...],
    max_frame_bytes: int,
    event_queue_max: int,
    event_queue_max_bytes: int,
    seq_flush_interval_ms: int,
    connect_timeout_ms: int,
    handshake_timeout_ms: int,
    query_timeout_ms: int,
    trade_timeout_ms: int,
    market_data_timeout_ms: int,
    seq_store_path: str | None,
    client_instance_id: str | None,
) -> dict[str, Any]:
    return {
        "tls": tls,
        "zmq": zmq,
        "channel_mode": channel_mode,
        "channel_binding": channel_binding,
        "expected_gateway_id": gateway_id,
        "seq_store_path": seq_store_path,
        "codecs": codecs,
        "max_frame_bytes": max_frame_bytes,
        "event_queue_max": event_queue_max,
        "event_queue_max_bytes": event_queue_max_bytes,
        "seq_flush_interval_ms": seq_flush_interval_ms,
        "trade_timeout_s": trade_timeout_ms / 1000.0,
        "query_timeout_s": query_timeout_ms / 1000.0,
        "market_data_timeout_s": market_data_timeout_ms / 1000.0,
        "connect_timeout_s": connect_timeout_ms / 1000.0,
        "handshake_timeout_s": handshake_timeout_ms / 1000.0,
        "client_instance_id": client_instance_id,
    }


@dataclass(frozen=True, kw_only=True, slots=True)
class QmtBrokerConfig:
    """Configuration for QmtBrokerPort (identity `qpx-<execution_group>`)."""

    url: str
    identity: str
    secret: str = field(repr=False)
    gateway_id: str
    broker_id: str = "qmt"
    seq_store_path: str | None = None
    boot_seq: int = 1
    tls: TlsClientSettings | None = field(default=None, repr=False)
    zmq: ZmqClientSettings | None = field(default=None, repr=False)
    channel_mode: ChannelMode = "multiplexed"
    channel_binding: ChannelBinding = "required"
    codecs: tuple[WireCodec, ...] = ("msgpack", "json")
    max_frame_bytes: int = _MAX_FRAME_BYTES
    event_queue_max: int = 10_000
    event_queue_max_bytes: int = 32 << 20
    seq_flush_interval_ms: int = 200
    orders_per_min: int = 300
    cancels_per_min: int = 300
    cancel_propagation_ms: int = 500
    trade_timeout_ms: int = 5_000
    query_timeout_ms: int = 15_000
    connect_timeout_ms: int = 10_000
    handshake_timeout_ms: int = 10_000
    enabled_biz: frozenset[OrderBiz] = DEFAULT_M1_BIZ
    enabled_price_types: frozenset[PriceType] = DEFAULT_M1_PRICE_TYPES
    repay_amount_unit_e4: Literal[100, 10000] | None = None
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
            seq_store_path=self.seq_store_path,
        )
        _require_int("boot_seq", self.boot_seq, min_value=1)
        _require_int("orders_per_min", self.orders_per_min, min_value=1)
        _require_int("cancels_per_min", self.cancels_per_min, min_value=1)
        _require_int("cancel_propagation_ms", self.cancel_propagation_ms, min_value=0)
        _require_int("trade_timeout_ms", self.trade_timeout_ms, min_value=1)
        if not self.enabled_biz:
            raise ValueError("enabled_biz must not be empty")
        if not self.enabled_price_types:
            raise ValueError("enabled_price_types must not be empty")
        if self.repay_amount_unit_e4 not in (None, 100, 10_000):
            raise ValueError(f"invalid repay_amount_unit_e4: {self.repay_amount_unit_e4!r}")

    @property
    def domain(self) -> ExecDomain:
        return ExecDomain(broker_id=self.broker_id, gateway_id=self.gateway_id, identity=self.identity)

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
            trade_timeout_ms=self.trade_timeout_ms,
            market_data_timeout_ms=35_000,
            seq_store_path=self.seq_store_path,
            client_instance_id=self.client_instance_id,
        )


@dataclass(frozen=True, kw_only=True, slots=True)
class QmtDataConfig:
    """Configuration for QmtMarketDataSource (identity `qpd-<execution_group>`)."""

    url: str
    identity: str
    secret: str = field(repr=False)
    gateway_id: str
    accounts: tuple[str, ...]
    broker_id: str = "qmt"
    source_id: str = "qmt_qpd"
    roles: frozenset[DataRole] = frozenset({"SIGNAL", "REFERENCE"})
    max_symbols_per_call: int = 50
    stable_final_history: bool = False
    supported_adjust_modes: frozenset[AdjustMode] = frozenset({"NONE"})
    tls: TlsClientSettings | None = field(default=None, repr=False)
    zmq: ZmqClientSettings | None = field(default=None, repr=False)
    channel_mode: ChannelMode = "multiplexed"
    channel_binding: ChannelBinding = "required"
    codecs: tuple[WireCodec, ...] = ("msgpack", "json")
    max_frame_bytes: int = _MAX_FRAME_BYTES
    event_queue_max: int = 10_000
    event_queue_max_bytes: int = 32 << 20
    seq_flush_interval_ms: int = 200
    query_timeout_ms: int = 15_000
    market_data_timeout_ms: int = 35_000
    connect_timeout_ms: int = 10_000
    handshake_timeout_ms: int = 10_000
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
        # The market-data session is its own `qpd-<execution_group>` identity.
        _require_identity_prefix(self.identity, DATA_IDENTITY_PREFIX)
        if not is_valid("source_id", self.source_id):
            raise ValueError(f"invalid source_id: {self.source_id!r}")
        if not (1 <= len(self.accounts) <= 64) or len(set(self.accounts)) != len(self.accounts):
            raise ValueError("accounts must contain 1..64 distinct account ids")
        for acc in self.accounts:
            if not is_valid("account_id", acc):
                raise ValueError(f"invalid account_id in accounts: {acc!r}")
        if not self.roles or not self.roles <= frozenset({"SIGNAL", "REFERENCE"}):
            raise ValueError(f"roles must be a non-empty subset of SIGNAL/REFERENCE, got {self.roles!r}")
        _require_int("max_symbols_per_call", self.max_symbols_per_call, min_value=1, max_value=500)
        _require_int("market_data_timeout_ms", self.market_data_timeout_ms, min_value=1)
        if "NONE" not in self.supported_adjust_modes:
            raise ValueError("supported_adjust_modes must include 'NONE'")

    @property
    def effective_adjust_modes(self) -> frozenset[AdjustMode]:
        return self.supported_adjust_modes & M1_ADJUST_MODES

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
            market_data_timeout_ms=self.market_data_timeout_ms,
            seq_store_path=None,
            client_instance_id=self.client_instance_id,
        )


@dataclass(frozen=True, kw_only=True, slots=True)
class QmtMonitorConfig:
    """Configuration for QmtMonitorEventPort (read-only observe_all identity `qpm-<execution_group>`)."""

    url: str
    identity: str
    secret: str = field(repr=False)
    gateway_id: str
    broker_id: str = "qmt"
    seq_store_path: str | None = None
    exec_identity: str | None = None
    exec_seq_store_path: str | None = None
    boot_seq: int = 1
    tls: TlsClientSettings | None = field(default=None, repr=False)
    zmq: ZmqClientSettings | None = field(default=None, repr=False)
    channel_mode: ChannelMode = "multiplexed"
    channel_binding: ChannelBinding = "required"
    codecs: tuple[WireCodec, ...] = ("msgpack", "json")
    max_frame_bytes: int = _MAX_FRAME_BYTES
    event_queue_max: int = 10_000
    event_queue_max_bytes: int = 32 << 20
    seq_flush_interval_ms: int = 200
    query_timeout_ms: int = 15_000
    connect_timeout_ms: int = 10_000
    handshake_timeout_ms: int = 10_000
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
            seq_store_path=self.seq_store_path,
        )
        _require_int("boot_seq", self.boot_seq, min_value=1)
        if self.exec_identity is not None and self.identity == self.exec_identity:
            raise ValueError("monitor identity must differ from exec_identity")
        if self.seq_store_path is not None and self.exec_seq_store_path is not None:
            if Path(self.seq_store_path).resolve() == Path(self.exec_seq_store_path).resolve():
                raise ValueError("monitor seq_store_path must be independent from exec_seq_store_path")
        # The observe-all monitor session is its own `qpm-<execution_group>` identity, never an exec/data identity.
        _require_identity_prefix(self.identity, MONITOR_IDENTITY_PREFIX)

    @property
    def domain(self) -> ExecDomain:
        return ExecDomain(broker_id=self.broker_id, gateway_id=self.gateway_id, identity=self.identity)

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
            seq_store_path=self.seq_store_path,
            client_instance_id=self.client_instance_id,
        )


__all__ = [
    "DEFAULT_M1_BIZ",
    "DATA_IDENTITY_PREFIX",
    "DEFAULT_M1_PRICE_TYPES",
    "MONITOR_IDENTITY_PREFIX",
    "ChannelBinding",
    "ChannelMode",
    "DataRole",
    "QmtBrokerConfig",
    "QmtDataConfig",
    "QmtMonitorConfig",
    "TlsClientSettings",
    "WireCodec",
    "ZmqClientSettings",
]
