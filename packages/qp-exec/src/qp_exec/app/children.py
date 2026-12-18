"""Child process lifecycle under qp-exec (doc/03 §8.2, doc/05 §2.3).

Strategy children talk qp-link/1 over their inherited binary stdin/stdout pipes (stderr goes to a crash log).
Every callback carries the `InstanceKey(boot_seq, strategy_id, generation, run_id)` it was created for; the
runtime drops callbacks that no longer match the current instance. Nothing here restarts a strategy on its own
(crash / qp-exec restart never auto-start); only `qp-data` is restarted with exponential backoff.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import IO, Any, Protocol

from qp_contracts.enums import ProcState
from qp_contracts.link.errors import LinkCode
from qp_contracts.link.messages import FeedEndpoint
from qp_exec.link.hub import LinkHub, SpawnRegistration


@dataclass(frozen=True, slots=True)
class InstanceKey:
    boot_seq: int
    strategy_id: str
    generation: int
    run_id: str


@dataclass(frozen=True, slots=True)
class LaunchSpec:
    argv: tuple[str, ...]
    cwd: Path | None = None
    env: Mapping[str, str] | None = None
    crash_log: Path | None = None


class StrategyLauncher(Protocol):
    """Built by the assembly root (`qp_cli`): `qp_boot.py -I -S` argv for a sealed strategy environment."""

    def launch_spec(self, reg: SpawnRegistration) -> LaunchSpec: ...


@dataclass(frozen=True, slots=True)
class ChildExit:
    key: InstanceKey
    returncode: int | None
    link_code: LinkCode
    expected: bool


ExitCallback = Callable[[ChildExit], Awaitable[None]]


@dataclass(slots=True, eq=False)
class _Child:
    key: InstanceKey
    reg: SpawnRegistration
    proc: asyncio.subprocess.Process
    started_us: int
    state: ProcState = "STARTING"
    expected_exit: bool = False
    task: asyncio.Task[None] | None = None
    returncode: int | None = None
    exit_reason: str | None = None


def _open_log(path: Path | None) -> IO[bytes] | None:
    if path is None:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    return open(path, "ab")


async def _spawn(spec: LaunchSpec) -> asyncio.subprocess.Process:
    log = _open_log(spec.crash_log)
    try:
        return await asyncio.create_subprocess_exec(
            *spec.argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=log if log is not None else asyncio.subprocess.DEVNULL,
            cwd=spec.cwd,
            env=dict(spec.env) if spec.env is not None else None,
        )
    finally:
        if log is not None:
            log.close()


async def _reap(proc: asyncio.subprocess.Process, grace_s: float) -> int | None:
    try:
        return await asyncio.wait_for(proc.wait(), timeout=grace_s)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        return await proc.wait()


@dataclass(frozen=True, slots=True)
class ChildSnapshot:
    strategy_id: str
    run_id: str
    generation: int
    pid: int | None
    state: ProcState
    started_us: int
    returncode: int | None
    exit_reason: str | None


@dataclass(frozen=True, slots=True)
class ChildOptions:
    boot_seq: int
    stop_grace_ms: int = 5_000


class StrategyChildren:
    def __init__(
        self,
        hub: LinkHub,
        launcher: StrategyLauncher | None,
        *,
        clock: Callable[[], int],
        on_exit: ExitCallback,
        options: ChildOptions,
    ) -> None:
        self._hub = hub
        self._launcher = launcher
        self._boot_seq = options.boot_seq
        self._clock = clock
        self._on_exit = on_exit
        self._grace_s = options.stop_grace_ms / 1000
        self._children: dict[str, _Child] = {}
        self._last: dict[str, ChildSnapshot] = {}
        self._run_seq = 0

    @property
    def has_launcher(self) -> bool:
        return self._launcher is not None

    def next_run_id(self) -> str:
        self._run_seq += 1
        return f"{self._boot_seq}:{self._run_seq}"

    def current(self, strategy_id: str) -> InstanceKey | None:
        c = self._children.get(strategy_id)
        return None if c is None else c.key

    def is_current(self, key: InstanceKey) -> bool:
        return self.current(key.strategy_id) == key

    def snapshot(self, strategy_id: str) -> ChildSnapshot | None:
        c = self._children.get(strategy_id)
        if c is None:
            return self._last.get(strategy_id)
        return ChildSnapshot(
            strategy_id, c.key.run_id, c.key.generation, c.proc.pid, c.state, c.started_us, c.returncode, c.exit_reason
        )

    def snapshots(self) -> list[ChildSnapshot]:
        ids = sorted(set(self._children) | set(self._last))
        return [s for s in (self.snapshot(i) for i in ids) if s is not None]

    def mark_live(self, strategy_id: str, run_id: str) -> None:
        c = self._children.get(strategy_id)
        if c is not None and c.key.run_id == run_id and c.state == "STARTING":
            c.state = "LIVE"

    async def spawn(self, reg: SpawnRegistration) -> InstanceKey:
        if self._launcher is None:
            raise RuntimeError("no strategy launcher configured")
        if reg.strategy_id in self._children:
            raise RuntimeError(f"strategy {reg.strategy_id} already has a child process")
        proc = await _spawn(self._launcher.launch_spec(reg))
        key = InstanceKey(reg.boot_seq, reg.strategy_id, reg.generation, reg.run_id)
        child = _Child(key, reg, proc, self._clock())
        self._children[reg.strategy_id] = child
        child.task = asyncio.get_running_loop().create_task(self._supervise(child))
        return key

    async def _supervise(self, child: _Child) -> None:
        proc = child.proc
        link_code = LinkCode.E_PROTOCOL
        if proc.stdout is not None and proc.stdin is not None:
            try:
                link_code = await self._hub.serve(child.reg, proc.stdout, proc.stdin)
            except RuntimeError:
                link_code = LinkCode.E_LEASE_HELD
        child.returncode = await _reap(proc, self._grace_s)
        clean = child.expected_exit or (child.returncode == 0 and link_code is LinkCode.E_NORMAL)
        child.state = "EXITED" if clean else "CRASHED"
        child.exit_reason = f"{link_code.value}:rc={child.returncode}"
        if self._children.get(child.key.strategy_id) is child:
            del self._children[child.key.strategy_id]
        self._last[child.key.strategy_id] = ChildSnapshot(
            child.key.strategy_id,
            child.key.run_id,
            child.key.generation,
            proc.pid,
            child.state,
            child.started_us,
            child.returncode,
            child.exit_reason,
        )
        await self._on_exit(ChildExit(child.key, child.returncode, link_code, child.expected_exit))

    async def terminate(self, strategy_id: str, reason: str = "stop") -> int | None:
        """Fence the lease, send `bye`, wait up to the grace period, then kill; returns the exit code."""
        c = self._children.get(strategy_id)
        if c is None:
            return None
        c.expected_exit = True
        c.state = "STOPPING"
        self._hub.fence(strategy_id, LinkCode.E_FENCED, reason)
        if c.proc.stdin is not None:
            with contextlib.suppress(Exception):
                c.proc.stdin.close()
        if c.task is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(c.task), timeout=self._grace_s * 2 + 1)
        return c.returncode

    async def terminate_all(self, reason: str = "exec shutdown") -> None:
        for sid in list(self._children):
            await self.terminate(sid, reason)


DataReady = Callable[[FeedEndpoint], None]
# (run_id, feed instance it announced or None): called once per qp-data process, right after it exited.
DataExit = Callable[[str, str | None], None]
DataChannel = Callable[[asyncio.StreamReader, asyncio.StreamWriter, DataReady], Coroutine[Any, Any, None]]


@dataclass(slots=True)
class DataChildState:
    run_id: str | None = None
    state: ProcState = "ABSENT"
    pid: int | None = None
    restarts: int = 0
    feed: FeedEndpoint | None = None
    last_exit: str | None = None
    started_us: int | None = None


@dataclass(frozen=True, slots=True)
class DataChildOptions:
    boot_seq: int
    channel: DataChannel | None = None
    backoff_ms: Sequence[int] = field(default=(500, 1_000, 2_000, 5_000, 10_000))
    stop_grace_ms: int = 5_000
    on_exit: DataExit | None = None


class DataChild:
    """`qp-data` supervision: spawn, read `ready{feed_addr}` via an injected stdio channel, backoff restart.

    Every spawn appends `--run-id <boot_seq>:<n>` to the launch argv, so qp-data reports the same run id qp-exec
    shows; `on_exit` runs once per process after it exited (and before any restart).
    """

    def __init__(
        self,
        spec: LaunchSpec,
        *,
        clock: Callable[[], int],
        on_ready: DataReady,
        options: DataChildOptions,
    ) -> None:
        self._spec = spec
        self._boot_seq = options.boot_seq
        self._clock = clock
        self._on_ready = on_ready
        self._channel = options.channel
        self._opts = options
        self._seq = 0
        self._stopping = False
        self._restart = asyncio.Event()
        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task[None] | None = None
        self._run_feed: FeedEndpoint | None = None
        self.hook_errors = 0
        self.status = DataChildState()

    def start(self) -> None:
        if self._task is None:
            self._stopping = False
            self._task = asyncio.get_running_loop().create_task(self._loop())

    def request_restart(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._proc.terminate()
        self._restart.set()

    async def stop(self) -> None:
        self._stopping = True
        self._restart.set()
        if self._proc is not None and self._proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._proc.terminate()
            await _reap(self._proc, self._opts.stop_grace_ms / 1000)
        if self._task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(self._task, timeout=self._opts.stop_grace_ms / 1000 + 1)
            self._task = None
        self.status.state = "EXITED"

    def _ready(self, feed: FeedEndpoint) -> None:
        self._run_feed = feed
        self.status.feed = feed
        self.status.state = "LIVE"
        self._on_ready(feed)

    async def _run_once(self) -> int | None:
        self._seq += 1
        run_id = f"{self._boot_seq}:{self._seq}"
        self.status.run_id = run_id
        self.status.state = "STARTING"
        self.status.started_us = self._clock()
        self._run_feed = None
        proc = await _spawn(replace(self._spec, argv=(*self._spec.argv, "--run-id", run_id)))
        self._proc = proc
        self.status.pid = proc.pid
        chan: asyncio.Task[None] | None = None
        if self._channel is not None and proc.stdout is not None and proc.stdin is not None:
            chan = asyncio.get_running_loop().create_task(self._channel(proc.stdout, proc.stdin, self._ready))
        rc = await proc.wait()
        if chan is not None:
            chan.cancel()
            with contextlib.suppress(BaseException):
                await chan
        self.status.last_exit = f"rc={rc}"
        self._exited(run_id)
        return rc

    def _exited(self, run_id: str) -> None:
        on_exit = self._opts.on_exit
        if on_exit is None:
            return
        feed = self._run_feed
        try:
            on_exit(run_id, None if feed is None else feed.instance)
        except Exception:  # supervision must outlive a failing observer
            self.hook_errors += 1

    def _is_stopping(self) -> bool:
        return self._stopping

    async def _loop(self) -> None:
        attempt = 0
        while not self._is_stopping():
            self._restart.clear()
            try:
                await self._run_once()
            except OSError as exc:
                self.status.last_exit = f"spawn failed: {type(exc).__name__}"
            if self._is_stopping():
                break
            self.status.restarts += 1
            if self._restart.is_set():
                self.status.state = "EXITED"
                attempt = 0
                continue
            self.status.state = "CRASHED"
            delay = self._opts.backoff_ms[min(attempt, len(self._opts.backoff_ms) - 1)] / 1000
            attempt += 1
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._restart.wait(), timeout=delay)
