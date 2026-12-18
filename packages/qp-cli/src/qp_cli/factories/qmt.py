"""Built-in QMT assembly: the qp-exec REFERENCE factory and the qp-data SIGNAL source (doc/05 §2.7).

* `reference(cfg, resolver)` is selected with `[exec].reference_factory = "qp_cli.factories.qmt:reference"`; its
  session identity is always `reference_identity_of(cfg)` (third-party reference factories must use it as well).
* `signal_source(cfg, resolver)` builds the qp-data `[data] source = "qmt"` source: `[data.qmt]` identity
  (`qpd-data-<execution_group>`), secret from the `[data]` section, roles narrowed to `{"SIGNAL"}`.
"""

from __future__ import annotations

from typing import cast

from qp_broker_qmt import QmtDataConfig, QmtMarketDataSource, TlsClientSettings, ZmqClientSettings
from qp_broker_qmt.data_source import DataClientFactory
from qp_cli.config import PlatformConfig, QmtTlsCfg, QmtZmqCfg, reference_identity_of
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
        stable_final_history=q.stable_final_history,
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
