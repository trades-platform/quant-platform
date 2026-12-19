"""Built-in QMT assembly: the qp-exec broker, monitor and REFERENCE factories and the qp-data SIGNAL source
(doc/05 §2.7).

* `broker(cfg, resolver, boot_seq)` (`[exec].broker_factory = "qp_cli.factories.qmt:broker"`): the trading session
  `[exec].identity` (`qpx-`) over `[exec.broker]` (url, secret, seq_store, channel/tls/zmq).
* `monitor(cfg, resolver)` (`[exec].monitor_factory = "qp_cli.factories.qmt:monitor"`) is two-phase: called eagerly
  while qp-exec assembles its ports, it resolves the secrets and validates the observe-all `qpm-` session
  (`[exec.monitor]`; identity and seq store independent from the broker's), so a bad config refuses the boot; it returns
  `make(boot_seq)`, which builds the port once the journal knows the boot sequence.

* `reference(cfg, resolver)` is selected with `[exec].reference_factory = "qp_cli.factories.qmt:reference"`; its
  session identity is always `reference_identity_of(cfg)` (third-party reference factories must use it as well).
* `signal_source(cfg, resolver)` builds the qp-data `[data] source = "qmt"` source: `[data.qmt]` identity
  (`qpd-data-<execution_group>`), secret from the `[data]` section, roles narrowed to `{"SIGNAL"}`.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import cast

from qp_broker_qmt import (
    AccountCatalogConfig,
    QmtBrokerConfig,
    QmtBrokerPort,
    QmtDataConfig,
    QmtMarketDataSource,
    QmtMonitorConfig,
    QmtMonitorEventPort,
    TlsClientSettings,
    ZmqClientSettings,
)
from qp_broker_qmt.data_source import DataClientFactory
from qp_cli.config import PlatformConfig, QmtSessionCfg, QmtTlsCfg, QmtZmqCfg, reference_identity_of
from qp_cli.secrets import SecretResolver
from qp_contracts.enums import M1_ADJUST_MODES, AdjustMode


def _tls(tls: QmtTlsCfg | None) -> TlsClientSettings | None:
    if tls is None:
        return None
    return TlsClientSettings(
        ca_file=tls.ca_file,
        cert_file=tls.cert_file,
        key_file=tls.key_file,
        server_cert_sha256=tls.server_cert_sha256,
        min_version=tls.min_version,
    )


def _zmq(zmq: QmtZmqCfg | None, resolver: SecretResolver) -> ZmqClientSettings | None:
    if zmq is None:
        return None
    secret_key = resolver.resolve(zmq.client_secret_key).reveal() if zmq.client_secret_key else None
    return ZmqClientSettings(
        server_public_key=zmq.server_public_key,
        quote_server_public_key=zmq.quote_server_public_key,
        public_key=zmq.client_public_key,
        secret_key=secret_key,
    )


def reference(cfg: PlatformConfig, resolver: SecretResolver | None) -> QmtMarketDataSource:
    """qp-exec REFERENCE source over its own `reference_identity_of(cfg)` session (`[exec.reference]` url/secret)."""
    ex = cfg.exec
    if ex.reference_url is None or ex.reference_secret is None:
        raise ValueError("qp_cli.factories.qmt:reference needs [exec.reference].url and [exec.reference].secret")
    if resolver is None:
        raise ValueError("qp_cli.factories.qmt:reference needs the [exec] secrets resolver")
    qcfg = QmtDataConfig(
        url=ex.reference_url,
        identity=reference_identity_of(cfg),
        secret=resolver.resolve(ex.reference_secret).reveal(),
        gateway_id=ex.gateway_id,
        accounts=tuple(a.account_id for a in ex.accounts),
        roles=frozenset({"REFERENCE"}),
    )
    return QmtMarketDataSource(qcfg)


def signal_config(cfg: PlatformConfig, resolver: SecretResolver) -> QmtDataConfig:
    """`QmtDataConfig` of the qp-data SIGNAL session; never carries the REFERENCE role."""
    q = cfg.data.qmt
    if q is None:
        raise ValueError("data.source qmt requires a [data.qmt] table")
    modes = cast(frozenset[AdjustMode], frozenset(q.adjust_modes)) & M1_ADJUST_MODES
    return QmtDataConfig(
        url=q.url,
        identity=q.identity,
        secret=resolver.resolve(q.secret).reveal(),
        gateway_id=q.gateway_id,
        accounts=q.accounts,
        roles=frozenset({"SIGNAL"}),
        max_symbols_per_call=q.max_symbols_per_call,
        supported_adjust_modes=modes,
        tls=_tls(q.tls),
        zmq=_zmq(q.zmq, resolver),
        channel_mode=q.channel_mode,
        channel_binding=q.channel_binding,
    )


def signal_source(
    cfg: PlatformConfig, resolver: SecretResolver, *, client_factory: DataClientFactory | None = None
) -> QmtMarketDataSource:
    return QmtMarketDataSource(signal_config(cfg, resolver), client_factory=client_factory)


# ---------------------------------------------------------------------------------------------- exec sessions


def _session(cfg: PlatformConfig, key: str, resolver: SecretResolver | None) -> tuple[QmtSessionCfg, str]:
    """(session table, resolved secret) of `[exec.<key>]`; ValueError naming the missing key."""
    sess: QmtSessionCfg | None = getattr(cfg.exec, key)
    name = f"qp_cli.factories.qmt:{key}"
    if sess is None or sess.url is None:
        raise ValueError(f"{name} needs [exec.{key}].url")
    if sess.secret is None:
        raise ValueError(f"{name} needs [exec.{key}].secret")
    if resolver is None:
        raise ValueError(f"{name} needs the [exec] secrets resolver (secrets.toml)")
    return sess, resolver.resolve(sess.secret).reveal()


def broker_config(cfg: PlatformConfig, resolver: SecretResolver | None, boot_seq: int) -> QmtBrokerConfig:
    sess, secret = _session(cfg, "broker", resolver)
    assert resolver is not None and sess.url is not None  # noqa: S101 - checked by _session
    try:
        return QmtBrokerConfig(
            url=sess.url,
            identity=cfg.exec.identity,
            secret=secret,
            gateway_id=cfg.exec.gateway_id,
            broker_id=cfg.exec.broker_id,
            seq_store_path=None if sess.seq_store is None else str(sess.seq_store),
            boot_seq=boot_seq,
            tls=_tls(sess.tls),
            zmq=_zmq(sess.zmq, resolver),
            channel_mode=sess.channel_mode,
            channel_binding=sess.channel_binding,
        )
    except ValueError as exc:
        raise ValueError(f"[exec.broker]: {exc}") from None


def broker(cfg: PlatformConfig, resolver: SecretResolver | None, boot_seq: int) -> QmtBrokerPort:
    """qp-exec trading session `[exec].identity` (`[exec].broker_factory = "qp_cli.factories.qmt:broker"`)."""
    return QmtBrokerPort(broker_config(cfg, resolver, boot_seq))


def monitor_config(cfg: PlatformConfig, resolver: SecretResolver | None, boot_seq: int = 1) -> QmtMonitorConfig:
    """The observe-all `[exec].monitor_identity` session; cross-checked against the broker identity and seq store."""
    sess, secret = _session(cfg, "monitor", resolver)
    assert resolver is not None and sess.url is not None  # noqa: S101 - checked by _session
    exec_store = cfg.exec.broker.seq_store if cfg.exec.broker is not None else None
    try:
        return QmtMonitorConfig(
            url=sess.url,
            identity=cfg.exec.monitor_identity,
            secret=secret,
            gateway_id=cfg.exec.gateway_id,
            broker_id=cfg.exec.broker_id,
            seq_store_path=None if sess.seq_store is None else str(sess.seq_store),
            exec_identity=cfg.exec.identity,
            exec_seq_store_path=None if exec_store is None else str(exec_store),
            boot_seq=boot_seq,
            tls=_tls(sess.tls),
            zmq=_zmq(sess.zmq, resolver),
            channel_mode=sess.channel_mode,
            channel_binding=sess.channel_binding,
        )
    except ValueError as exc:
        raise ValueError(f"[exec.monitor]: {exc}") from None


def monitor(cfg: PlatformConfig, resolver: SecretResolver | None) -> Callable[[int], QmtMonitorEventPort]:
    """Two-phase monitor factory: validate now (boot refusal on any error), build per boot_seq later."""
    validated = monitor_config(cfg, resolver)

    def make(boot_seq: int) -> QmtMonitorEventPort:
        return QmtMonitorEventPort(dataclasses.replace(validated, boot_seq=boot_seq))

    return make


def catalog_config(cfg: PlatformConfig, resolver: SecretResolver | None) -> AccountCatalogConfig:
    """Short-lived read-only catalog config over `[exec.monitor]` (requires `allow_account_catalog` on gateway)."""
    sess, secret = _session(cfg, "monitor", resolver)
    assert resolver is not None and sess.url is not None  # noqa: S101 - checked by _session
    try:
        return AccountCatalogConfig(
            url=sess.url,
            identity=cfg.exec.monitor_identity,
            secret=secret,
            gateway_id=cfg.exec.gateway_id,
            broker_id=cfg.exec.broker_id,
            tls=_tls(sess.tls),
            zmq=_zmq(sess.zmq, resolver),
            channel_mode=sess.channel_mode,
            channel_binding=sess.channel_binding,
        )
    except ValueError as exc:
        raise ValueError(f"[exec.monitor]: {exc}") from None
