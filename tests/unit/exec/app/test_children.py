"""qp-data child supervision: ready{feed_addr} via the injected stdio channel, backoff restart, clean stop."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from qp_contracts.link.messages import FeedEndpoint
from qp_exec.app.children import DataChild, DataChildOptions, DataReady, LaunchSpec

SCRIPT = "import sys\nsys.stdout.write('ready 127.0.0.1:7001\\n'); sys.stdout.flush()\n"


async def _line_channel(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, ready: DataReady) -> None:
    line = (await reader.readline()).decode().split()
    if line and line[0] == "ready":
        ready(FeedEndpoint(addr=line[1], instance="x"))


def test_data_child_reports_ready_and_restarts_with_backoff(tmp_path: Path) -> None:
    script = tmp_path / "qpdata.py"
    script.write_text(SCRIPT, encoding="utf-8")
    feeds: list[FeedEndpoint] = []

    async def main() -> None:
        child = DataChild(
            LaunchSpec(argv=(sys.executable, str(script))),
            clock=lambda: 1,
            on_ready=feeds.append,
            options=DataChildOptions(boot_seq=4, channel=_line_channel, backoff_ms=(10,)),
        )
        child.start()

        async def restarted() -> None:
            while child.status.restarts < 2 or len(feeds) < 2:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(restarted(), 20)
        await child.stop()
        assert child.status.state == "EXITED"
        assert child.status.run_id is not None and child.status.run_id.startswith("4:")
        assert int(child.status.run_id.split(":")[1]) >= 2

    asyncio.run(main())
    assert {f.addr for f in feeds} == {"127.0.0.1:7001"}


ECHO_RUN_ID = (
    "import sys\n"
    "run_id = sys.argv[sys.argv.index('--run-id') + 1]\n"
    "sys.stdout.write(f'ready 127.0.0.1:7001 inst-{run_id}\\n'); sys.stdout.flush()\n"
)


async def _instance_channel(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, ready: DataReady) -> None:
    line = (await reader.readline()).decode().split()
    if line and line[0] == "ready":
        ready(FeedEndpoint(addr=line[1], instance=line[2]))


def test_data_child_passes_its_run_id_and_reports_every_exit(tmp_path: Path) -> None:
    script = tmp_path / "qpdata_echo.py"
    script.write_text(ECHO_RUN_ID, encoding="utf-8")
    feeds: list[FeedEndpoint] = []
    exits: list[tuple[str, str | None]] = []

    def on_exit(run_id: str, instance: str | None) -> None:
        exits.append((run_id, instance))
        if len(exits) == 1:
            raise RuntimeError("observer failure must not stop supervision")

    async def main() -> DataChild:
        child = DataChild(
            LaunchSpec(argv=(sys.executable, str(script))),
            clock=lambda: 1,
            on_ready=feeds.append,
            options=DataChildOptions(boot_seq=9, channel=_instance_channel, backoff_ms=(10,), on_exit=on_exit),
        )
        child.start()

        async def two_exits() -> None:
            while len(exits) < 2:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(two_exits(), 20)
        await child.stop()
        return child

    child = asyncio.run(main())
    # qp-data announces exactly the run id qp-exec assigned; each exit names the instance that process announced.
    assert exits[:2] == [("9:1", "inst-9:1"), ("9:2", "inst-9:2")]
    assert [f.instance for f in feeds[:2]] == ["inst-9:1", "inst-9:2"]
    assert child.hook_errors == 1
