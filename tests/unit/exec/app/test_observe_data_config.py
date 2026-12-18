"""`runtime_info.data`: the supervised qp-data's health frame, attributed by feed instance, reaches the console."""

from __future__ import annotations

from types import SimpleNamespace

from qp_contracts.link.messages import FeedEndpoint
from qp_contracts.model.ctl_views import DataCacheBriefView, ObsStatus, RuntimeDataView
from qp_exec.app.children import DataChildState
from qp_exec.app.observe import _data_view

SHA = "ab" * 32
NOW = 1_000_000_000
CACHE = DataCacheBriefView(
    history_rows=10,
    history_max_rows=4_000_000,
    digests=2,
    max_digests=1_000_000,
    live_series=7,
    staging_blocks=1,
    loader_inflight=0,
)


def _rt(
    frame: RuntimeDataView | None,
    *,
    instance: str = "i1",
    state: str = "LIVE",
    counters: tuple[int, int] = (0, 0),
) -> SimpleNamespace:
    status = DataChildState(run_id="7:2", state=state, feed=FeedEndpoint(addr="127.0.0.1:7001", instance=instance))
    health = SimpleNamespace(runtime_data=lambda: frame, decode_counters=lambda: counters)
    return SimpleNamespace(
        c=SimpleNamespace(data=SimpleNamespace(status=status)),
        ports=SimpleNamespace(data_health=health),
        config=SimpleNamespace(alerts=SimpleNamespace(loop_stale_ms=5_000)),
    )


def _frame(**kw: object) -> RuntimeDataView:
    base: dict[str, object] = {
        "obs": ObsStatus(state="OK", sampled_us=NOW),
        "proc_state": "LIVE",
        "run_id": "7:2",
        "feed_addr": "127.0.0.1:7001",
        "feed_instance": "i1",
        "config_sha256": SHA,
        "cache": CACHE,
        "maint_ops": ("PREFETCH", "VERIFY"),
    }
    base.update(kw)
    return RuntimeDataView(**base)  # type: ignore[arg-type]


def test_data_view_forwards_the_frame_of_the_supervised_instance() -> None:
    view = _data_view(_rt(_frame(), counters=(3, 1)), NOW)  # type: ignore[arg-type]
    assert (view.proc_state, view.run_id, view.config_sha256, view.feed_instance) == ("LIVE", "7:2", SHA, "i1")
    assert view.cache == CACHE and view.maint_ops == ("PREFETCH", "VERIFY") and view.obs.state == "OK"
    assert (view.stdio_rejected_frames, view.stdio_unknown_frames) == (3, 1)


def test_a_frame_of_another_instance_on_the_same_port_is_not_attributed() -> None:
    # A restarted qp-data may reuse the port: only the instance it announced identifies its frames.
    other = _data_view(_rt(_frame(feed_instance="i0"), counters=(1, 0)), NOW)  # type: ignore[arg-type]
    assert other.obs.state == "UNOBSERVED" and other.run_id == "7:2"
    assert other.config_sha256 is None and other.feed_instance is None and other.cache is None
    assert other.maint_ops == () and other.stdio_rejected_frames == 1
    # An older qp-data frame without an instance is never attributed either.
    legacy = _data_view(_rt(_frame(feed_instance=None)), NOW)  # type: ignore[arg-type]
    assert legacy.obs.state == "UNOBSERVED" and legacy.sources == ()


def test_no_frame_or_not_live_shows_only_supervisor_facts() -> None:
    assert _data_view(_rt(None), NOW).obs.state == "UNOBSERVED"  # type: ignore[arg-type]
    crashed = _data_view(_rt(_frame(), state="CRASHED"), NOW)  # type: ignore[arg-type]
    assert crashed.obs.state == "STALE" and crashed.proc_state == "CRASHED" and crashed.feed_instance is None
