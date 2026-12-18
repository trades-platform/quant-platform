"""`qp data run`: loopback feed + ready/health stdio frames consumed by qp-exec's data channel."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from qp_cli import exitcodes
from qp_cli.commands.data import run_data
from qp_cli.commands.exec import DataHealth, make_data_channel
from qp_cli.config import load_config
from qp_contracts.link.messages import FeedEndpoint
from qp_data.client import TcpDataClient


def test_data_run_reports_ready_and_health_to_the_exec_channel(tmp_path: Path, write_sim_config: Any) -> None:
    cfg = load_config(write_sim_config(tmp_path))

    async def main() -> tuple[int, list[FeedEndpoint], DataHealth, tuple[str, ...]]:
        stop = asyncio.Event()
        pipe = asyncio.StreamReader()
        ready: list[FeedEndpoint] = []
        health = DataHealth()
        channel = asyncio.get_running_loop().create_task(
            make_data_channel(health)(pipe, None, ready.append)  # type: ignore[arg-type]
        )
        task = asyncio.get_running_loop().create_task(
            run_data(cfg, resolver=None, write_fn=pipe.feed_data, stop=stop, tick_s=0.05)
        )
        while not ready:
            await asyncio.sleep(0.01)
        client = TcpDataClient(client_id="s1")
        await client.connect(ready[0].addr, expected_instance=ready[0].instance)
        days = (await client.calendar()).days
        await client.close()
        await asyncio.sleep(1.2)
        stop.set()
        rc = await asyncio.wait_for(task, 10)
        pipe.feed_eof()
        await asyncio.wait_for(channel, 5)
        return rc, ready, health, days

    rc, ready, health, days = asyncio.run(main())
    assert rc == exitcodes.OK and ready[0].addr.startswith("127.0.0.1:") and ready[0].instance.startswith("qpd-")
    assert days == ("20260401",) and health.frames >= 1


def test_data_run_reports_the_data_config_sha256_on_ready_and_health(tmp_path: Path, write_sim_config: Any) -> None:
    import dataclasses

    from qp_data.service import HealthFrame, ReadyFrame, StdioFrameDecoder

    sha = "5a" * 32
    cfg = dataclasses.replace(load_config(write_sim_config(tmp_path)), data_config_sha256=sha)

    async def main(override: str | None) -> tuple[list[Any], DataHealth]:
        stop = asyncio.Event()
        pipe = asyncio.StreamReader()
        raw = bytearray()
        health = DataHealth()

        def write(data: bytes) -> None:
            raw.extend(data)
            pipe.feed_data(data)

        channel = asyncio.get_running_loop().create_task(make_data_channel(health)(pipe, None, lambda _r: None))  # type: ignore[arg-type]
        task = asyncio.get_running_loop().create_task(
            run_data(cfg, resolver=None, write_fn=write, stop=stop, tick_s=0.05, config_sha256=override)
        )
        while health.frames < 1:
            await asyncio.sleep(0.05)
        stop.set()
        assert await asyncio.wait_for(task, 10) == exitcodes.OK
        pipe.feed_eof()
        await asyncio.wait_for(channel, 5)
        return StdioFrameDecoder().feed(bytes(raw)), health

    frames, health = asyncio.run(main(None))
    assert isinstance(frames[0], ReadyFrame) and frames[0].config_sha256 == sha
    assert all(f.config_sha256 == sha for f in frames if isinstance(f, HealthFrame))
    view = health.runtime_data()
    assert view is not None and view.config_sha256 == sha

    other = "6b" * 32
    frames, health = asyncio.run(main(other))
    assert isinstance(frames[0], ReadyFrame) and frames[0].config_sha256 == other
    view = health.runtime_data()
    assert view is not None and view.config_sha256 == other


def test_data_run_reports_the_run_id_qp_exec_assigned_and_cache_counters(tmp_path: Path, write_sim_config: Any) -> None:
    cfg = load_config(write_sim_config(tmp_path))

    async def main() -> DataHealth:
        stop = asyncio.Event()
        pipe = asyncio.StreamReader()
        ready: list[FeedEndpoint] = []
        health = DataHealth()
        channel = asyncio.get_running_loop().create_task(
            make_data_channel(health)(pipe, None, ready.append)  # type: ignore[arg-type]
        )
        task = asyncio.get_running_loop().create_task(
            run_data(cfg, resolver=None, write_fn=pipe.feed_data, stop=stop, tick_s=0.05, run_id="12:3")
        )
        while health.frames < 1:
            await asyncio.sleep(0.02)
        stop.set()
        assert await asyncio.wait_for(task, 10) == exitcodes.OK
        pipe.feed_eof()
        await asyncio.wait_for(channel, 5)
        return health

    health = asyncio.run(main())
    view = health.runtime_data()
    assert view is not None and view.run_id == "12:3"
    assert view.feed_instance is not None and view.feed_instance.startswith("qpd-")
    assert view.cache is not None and view.cache.history_max_rows > 0 and view.maint_ops == ("VERIFY", "PREFETCH")


def test_data_run_accepts_only_a_well_formed_run_id() -> None:
    import pytest

    from qp_cli.main import build_parser

    args = build_parser().parse_args(["data", "run", "--run-id", "3:2"])
    assert args.run_id == "3:2"
    assert build_parser().parse_args(["data", "run"]).run_id is None
    for bad in ("3", "0:1", "a:b", "3:2\n"):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["data", "run", "--run-id", bad])


def test_exec_data_channel_drops_bad_lines_alone_counts_them_and_clears() -> None:
    import json

    health = DataHealth()
    frame = {
        "kind": "health",
        "run_id": "4:2",
        "feed_instance": "inst-c",
        "feed_addr": "127.0.0.1:1",
        "sampled_us": 7,
        "sources": [],
        "subscribers": [],
    }
    ready_line = {"kind": "ready", "feed_addr": "127.0.0.1:1", "feed_instance": "inst-c", "run_id": "4:2", "ts_us": 1}
    chunk = (
        json.dumps(ready_line).encode()
        + b"\n{broken\n"
        + json.dumps({"kind": "future_kind", "op_id": "dm-1"}).encode()
        + b"\n"
        + json.dumps(frame).encode()
        + b"\n"
    )

    async def main() -> list[FeedEndpoint]:
        pipe = asyncio.StreamReader()
        ready: list[FeedEndpoint] = []
        pipe.feed_data(chunk)
        pipe.feed_eof()
        await make_data_channel(health)(pipe, None, ready.append)  # type: ignore[arg-type]
        return ready

    ready = asyncio.run(main())
    assert ready == [FeedEndpoint(addr="127.0.0.1:1", instance="inst-c")]
    assert health.frames == 1 and health.decode_counters() == (1, 1)
    view = health.runtime_data()
    assert view is not None and view.feed_instance == "inst-c"
    health.clear()
    assert health.runtime_data() is None and health.subscribers() == () and health.decode_counters() == (1, 1)


def test_data_run_executes_stdin_commands_and_answers_on_stdout(tmp_path: Path, write_sim_config: Any) -> None:
    import json
    from collections.abc import Callable

    from qp_data.service import HealthFrame, ReadyFrame
    from qp_data.service.stdio_health import MaintAckFrame, MaintResultFrame, StdioFrameDecoder

    cfg = load_config(write_sim_config(tmp_path))
    out = bytearray()

    async def main() -> None:
        stop = asyncio.Event()
        hooks: list[Callable[[bytes], None]] = []
        task = asyncio.ensure_future(
            run_data(cfg, resolver=None, write_fn=out.extend, stop=stop, tick_s=0.05, start_stdin=hooks.append)
        )
        while not hooks:
            await asyncio.sleep(0.01)
        frames = StdioFrameDecoder().feed(bytes(out))
        ready = next(f for f in frames if isinstance(f, ReadyFrame))
        command = {
            "kind": "maint",
            "op_id": "dm-" + "9" * 24,
            "feed_instance": ready.feed_instance,
            "op": "VERIFY",
            "source_id": "tickflow",
            "symbol": "600519.SH",
            "period": "1d",
            "adjust_mode": "NONE",
            "start_day": "20260301",
            "end_day": "20260331",
        }
        hooks[0](json.dumps(command).encode())
        while not {MaintResultFrame, HealthFrame} <= {type(f) for f in StdioFrameDecoder().feed(bytes(out))}:
            await asyncio.sleep(0.02)
        stop.set()
        assert await asyncio.wait_for(task, 10) == exitcodes.OK

    asyncio.run(main())
    frames = StdioFrameDecoder().feed(bytes(out))
    maint = [f for f in frames if isinstance(f, (MaintAckFrame, MaintResultFrame))]
    assert [type(f) for f in maint] == [MaintAckFrame, MaintResultFrame]
    # The sim config binds no SIGNAL source (and its calendar may not cover today): refused, never executed.
    assert isinstance(maint[1], MaintResultFrame) and maint[1].state == "FAILED"
    assert maint[1].code in ("E_NO_SOURCE", "E_CALENDAR")
    health = [f for f in frames if isinstance(f, HealthFrame)]
    assert health and health[0].maint_ops == ("VERIFY", "PREFETCH")
