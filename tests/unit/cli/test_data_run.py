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
