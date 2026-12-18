"""`runtime_info.data.config_sha256`: the data config fingerprint of the supervised qp-data reaches the console."""

from __future__ import annotations

from types import SimpleNamespace

from qp_contracts.link.messages import FeedEndpoint
from qp_contracts.model.ctl_views import ObsStatus, RuntimeDataView
from qp_exec.app.children import DataChildState
from qp_exec.app.observe import _data_view

SHA = "ab" * 32
NOW = 1_000_000_000


def _rt(frame: RuntimeDataView | None, *, feed: str = "127.0.0.1:7001") -> SimpleNamespace:
    status = DataChildState(run_id="r1", state="LIVE", feed=FeedEndpoint(addr=feed, instance="i1"))
    health = SimpleNamespace(runtime_data=lambda: frame)
    return SimpleNamespace(
        c=SimpleNamespace(data=SimpleNamespace(status=status)),
        ports=SimpleNamespace(data_health=health),
        config=SimpleNamespace(alerts=SimpleNamespace(loop_stale_ms=5_000)),
    )


def test_data_view_passes_the_reported_config_sha256_through() -> None:
    frame = RuntimeDataView(
        obs=ObsStatus(state="OK", sampled_us=NOW), proc_state="LIVE", feed_addr="127.0.0.1:7001", config_sha256=SHA
    )
    view = _data_view(_rt(frame), NOW)  # type: ignore[arg-type]
    assert (view.proc_state, view.run_id, view.config_sha256) == ("LIVE", "r1", SHA)

    # A frame of another instance (different feed) is not attributed to the supervised one.
    other = _data_view(_rt(frame, feed="127.0.0.1:7002"), NOW)  # type: ignore[arg-type]
    assert other.config_sha256 is None and other.run_id == "r1"
