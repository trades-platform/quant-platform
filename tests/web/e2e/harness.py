"""Real qp-web + FakeExec (qp-ctl/1 TCP) preview & E2E harness for all 16 §5.2 scenarios.

CLI usage:
    uv run python -m tests.web.e2e.harness --port 8790 --scenario healthy
    uv run python -m tests.web.e2e.harness --port 8790 --scenario hold-stale --freeze-clock
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import socket
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import uvicorn
from tests.unit.web.webkit import DB_ID, FakeExec
from tests.web.e2e.fixtures import (
    FROZEN_NOW_US,
    OFFLINE_SCENARIOS,
    SCENARIOS,
    HarnessState,
    ReceiptOutcomeMode,
    ValidateMode,
    build_fake_exec,
)

from qp_contracts.enums import ExecLifecycleState
from qp_web.meta import Expected, WebIdentity, dec
from qp_web.offline import process_create_us, write_json_atomic
from qp_web.runtime import SUB_GLOBAL_MAX, ClientSubs, Entry, Timing, WebConfig, WebRuntime
from qp_web.server import create_app
from qp_web.sse import SseClient
from qp_web.views import parse_full_key

__all__ = ["FROZEN_NOW_US", "SCENARIOS", "HarnessServer", "HarnessState", "build_fake_exec", "pick_free_port"]


# A real qp.toml for the `qp account` CLI driven by the onboarding page (account_onboarding=True).
ACCOUNT_QP_TOML = """
[platform]
env = "sim"
execution_group = "FIXTURE"
home = "."
trading_day = "20260401"

[exec]
db = "data/exec.db"
broker_id = "sim"
gateway_id = "gw1"
identity = "qpx-FIXTURE"
monitor_identity = "qpm-FIXTURE"

[[exec.accounts]]
account_id = "acc_alpha"
account_type = "STOCK"
entity_id = "ent_cn_1"
capital_cap_e4 = 100000000000

[exec.fees]
schedule_id = "cn_a"

[sim]
calendar = ["20260401"]
"""


def pick_free_port() -> int:
    """Allocate an ephemeral loopback TCP port (never collides with :8790/:8791)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


def _prepare_qp_home(qp_home: Path, state: HarnessState) -> None:
    run_dir = qp_home / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    jobs_dir = qp_home / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)

    sc = state.scenario
    if sc == "offline-not-running" and state.start_blocked:
        (run_dir / "exec.status.json").write_text("{corrupt", encoding="utf-8")
        return
    if sc == "offline-lost":
        pid = os.getpid()
        create_us = process_create_us(pid) or state.now_us()
        write_json_atomic(
            run_dir / "exec.status.json",
            {
                "env": "sim",
                "execution_group": "FIXTURE",
                "db_id": DB_ID,
                "boot_seq": state.boot_seq,
                "pid": pid,
                "proc_create_us": create_us,
                "ctl_addr": "127.0.0.1:1",
                "lifecycle_state": "RUNNING",
                "status_ver": 4,
                "sampled_us": state.now_us() - 5_000_000,
            },
        )
        return
    if sc == "stopped-clean":
        write_json_atomic(
            run_dir / "exec.status.json",
            {
                "env": "sim",
                "execution_group": "FIXTURE",
                "db_id": DB_ID,
                "boot_seq": state.boot_seq,
                "pid": 999_999_999,
                "proc_create_us": 1,
                "ctl_addr": "127.0.0.1:1",
                "lifecycle_state": "STOPPED_CLEAN",
                "status_ver": 5,
                "sampled_us": state.now_us() - 60_000_000,
            },
        )


def _apply_freeze_clock(rt: WebRuntime) -> None:
    """Pin qp-web's outbound server_us / web_now_us / exec_fresh_us / age_ms for reproducible screenshots."""
    frozen = FROZEN_NOW_US
    rt.link.exec_fresh_us = frozen - 800_000

    def frozen_ping() -> dict[str, Any]:
        return {"web_now_us": dec(frozen), "exec_fresh_us": dec(frozen - 800_000) if rt.link.connected else None}

    orig_hello = rt.hub._hello

    def frozen_hello(cid: str) -> dict[str, Any]:
        doc = orig_hello(cid)
        doc["web_now_us"] = dec(frozen)
        if rt.link.connected:
            doc["exec_fresh_us"] = dec(frozen - 800_000)
        return doc

    def frozen_on_fresh(ts: int) -> None:
        rt.link.exec_fresh_us = ts
        rt.hub.broadcast("fresh", frozen_ping(), "fresh")

    orig_meta = rt.meta

    def frozen_meta() -> dict[str, Any]:
        doc = orig_meta()
        doc["web"]["server_us"] = dec(frozen)
        if doc["exec"]["exec_fresh_us"] is not None:
            doc["exec"]["exec_fresh_us"] = dec(frozen - 800_000)
        return doc

    orig_cache_meta = rt.cache.meta

    def frozen_cache_meta(entry: Entry) -> dict[str, Any]:
        m = orig_cache_meta(entry)
        if m["as_of_us"] is not None:
            m["as_of_us"] = dec(frozen - 800_000)
            m["age_ms"] = "800"
        return m

    rt.ping_payload = frozen_ping  # type: ignore[method-assign]
    rt.hub._ping = frozen_ping
    rt.hub._hello = frozen_hello
    rt.on_fresh = frozen_on_fresh  # type: ignore[method-assign]
    rt.meta = frozen_meta  # type: ignore[method-assign]
    rt.cache.meta = frozen_cache_meta  # type: ignore[method-assign,assignment]


def _configure_runtime_scenario(rt: WebRuntime, state: HarnessState) -> None:
    sc = state.scenario
    if state.freeze_clock:
        _apply_freeze_clock(rt)

    if sc == "capacity":
        for i in range(rt.hub.max_clients):
            cid = f"occupied-{i}"
            rt.hub.clients[cid] = SseClient(client_id=cid, queue_max=rt.hub.queue_max)

    if sc == "subs-clipped":
        # Occupy SUB_GLOBAL_MAX - 3 global keys so a browser subscribing > 3 keys hits real E_SUB_LIMIT.
        dummy_keys = frozenset(f"__occupied_{i}" for i in range(SUB_GLOBAL_MAX - 3))
        rt.subs["e2e-other-client"] = ClientSubs(rev=1, keys=dummy_keys)


def _wire_sim_identity(fx: FakeExec, state: HarnessState) -> None:
    orig_ident = fx.identity

    def sim_ident() -> Any:
        base = orig_ident()
        life = state.welcome_lifecycle_state if state.welcome_lifecycle_state is not None else base.lifecycle_state
        return type(base)(
            env="sim",
            execution_group="FIXTURE",
            db_id=base.db_id,
            boot_seq=base.boot_seq,
            exec_boot_id=base.exec_boot_id,
            lifecycle_state=life,
            capabilities=base.capabilities,
        )

    fx.identity = sim_ident  # type: ignore[method-assign]


def _expected_ready_states(scenario: str) -> set[str]:
    if scenario == "offline-not-running":
        return {"not_running"}
    if scenario == "offline-lost":
        return {"lost"}
    if scenario == "stopped-clean":
        return {"stopped_clean"}
    if scenario in {"stale", "hold-stale"}:
        return {"not_running", "unresponsive"}
    return {"live"}


def _wait_health(port: int, scenario: str, timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    url = f"http://127.0.0.1:{port}/api/meta"
    wanted = _expected_ready_states(scenario)
    last_state: str | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:  # noqa: S310
                if resp.status == 200:
                    doc = json.loads(resp.read())
                    last_state = doc.get("exec", {}).get("state")
                    if last_state in wanted:
                        return
        except OSError:
            pass
        time.sleep(0.08)
    raise RuntimeError(f"harness({scenario}) on port {port} did not reach {wanted} (last={last_state})")


async def _serve_async(
    port: int,
    state: HarnessState,
    qp_home: Path,
    *,
    on_started: Any | None = None,
    account_onboarding: bool = False,
) -> None:
    _prepare_qp_home(qp_home, state)
    fx: FakeExec | None = None
    ctl_port: int

    if state.scenario in OFFLINE_SCENARIOS:
        ctl_port = pick_free_port()  # nothing listens on this port -> offline
    else:
        fx = build_fake_exec(state)
        _wire_sim_identity(fx, state)
        await fx.start()
        assert fx.port is not None
        ctl_port = fx.port

    expected = Expected(env="sim", execution_group="FIXTURE", db_id=DB_ID)
    fast_drop = state.scenario in {"stale", "hold-stale"}
    timing = (
        Timing(ping_interval_s=0.4, unresponsive_after_s=1.0, per_key_min_interval_s=0.05)
        if fast_drop
        else Timing(per_key_min_interval_s=0.05)
    )
    deploy_cmd = (
        (sys.executable, "-m", "tests.web.e2e._fake_deploy", "--jobs-dir", str(qp_home / "jobs"))
        if state.scenario not in OFFLINE_SCENARIOS
        else None
    )

    account_cmd = None
    if account_onboarding:
        (qp_home / "qp.toml").write_text(ACCOUNT_QP_TOML, encoding="utf-8")
        account_cmd = (sys.executable, "-m", "qp_cli", "account", "--config", str(qp_home / "qp.toml"))

    cfg = WebConfig(
        port=port,
        expected=expected,
        qp_home=qp_home,
        ctl_port=ctl_port,
        timing=timing,
        deploy_command=deploy_cmd,
        account_command=account_cmd,
    )
    app = create_app(port=port, expected=expected, config=cfg)
    rt: WebRuntime = app.state.runtime
    _configure_runtime_scenario(rt, state)

    if fast_drop and fx is not None:
        fx_ref = fx

        async def flip_stale() -> None:
            for _ in range(50):
                if rt.link.is_live():
                    break
                await asyncio.sleep(0.05)
            for key in (
                "runtime_info",
                "strategy_sessions",
                "account_gates",
                "barriers",
                "baselines",
                "risk_and_queues",
                "operations?active_only=true",
                "audit_tail",
            ):
                await rt.cache.read_through(parse_full_key(key))
            await fx_ref.stop()

        asyncio.create_task(flip_stale())

    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            http="h11",
            loop="asyncio",
            lifespan="on",
            server_header=False,
            access_log=False,
        )
    )
    if on_started is not None:
        on_started(asyncio.get_running_loop(), server, rt, fx)
    try:
        await server.serve()
    finally:
        if fx is not None:
            for _conn, writer in list(fx._conns):
                writer.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            await fx.stop()


class HarnessServer:
    """In-process background thread running real qp-web + FakeExec on an ephemeral port."""

    def __init__(
        self,
        scenario: str = "healthy",
        *,
        freeze_clock: bool = False,
        start_blocked: bool = False,
        welcome_lifecycle_state: ExecLifecycleState | None = None,
        port: int | None = None,
        account_onboarding: bool = False,
    ) -> None:
        if scenario not in SCENARIOS:
            raise ValueError(f"unknown scenario {scenario!r}; expected one of {SCENARIOS}")
        self.state = HarnessState(
            scenario=scenario,
            freeze_clock=freeze_clock,
            start_blocked=start_blocked,
            welcome_lifecycle_state=welcome_lifecycle_state,
        )
        self.account_onboarding = account_onboarding
        self.port = port if port is not None else pick_free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._tmpdir = tempfile.TemporaryDirectory(prefix=f"qp-e2e-{scenario}-")
        self.qp_home = Path(self._tmpdir.name)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: uvicorn.Server | None = None
        self.runtime: WebRuntime | None = None
        self.fake_exec: FakeExec | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._err: BaseException | None = None

    def start(self) -> HarnessServer:
        def _on_started(
            loop: asyncio.AbstractEventLoop,
            server: uvicorn.Server,
            rt: WebRuntime,
            fx: FakeExec | None,
        ) -> None:
            self._loop = loop
            self._server = server
            self.runtime = rt
            self.fake_exec = fx
            self._ready.set()

        def _run() -> None:
            try:
                asyncio.run(
                    _serve_async(
                        self.port,
                        self.state,
                        self.qp_home,
                        on_started=_on_started,
                        account_onboarding=self.account_onboarding,
                    )
                )
            except BaseException as exc:  # noqa: BLE001
                self._err = exc
                self._ready.set()

        self._thread = threading.Thread(target=_run, daemon=True, name=f"qp-e2e-{self.state.scenario}")
        self._thread.start()
        self._ready.wait(timeout=10.0)
        if self._err is not None:
            raise RuntimeError(f"harness failed to start: {self._err}") from self._err
        _wait_health(self.port, self.state.scenario)
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=8.0)
        self._tmpdir.cleanup()

    def __enter__(self) -> HarnessServer:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def _call_on_loop(self, coro: Any) -> Any:
        assert self._loop is not None
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=5.0)

    def push_upd(self, key: str = "runtime_info") -> int:
        """Advance state.upd_seq, force a fresh cache commit for `key`, and push real SSE `upd`."""
        assert self.runtime is not None
        rt = self.runtime
        self.state.upd_seq += 1

        async def _do() -> int:
            parsed = parse_full_key(key)
            entry = rt.cache.entry(parsed)
            entry.dirty = True
            entry.last_ok = 0.0
            await rt.cache._read(entry)
            return entry.ver or 0

        ver: int = self._call_on_loop(_do())
        return ver

    def trigger_hot_upgrade(self, new_build_id: str | None = None) -> str:
        """Simulate a hot-upgraded qp-web by broadcasting `hello` with a new `build_id`."""
        assert self.runtime is not None
        rt = self.runtime
        bid = new_build_id or ("f" * 64)

        async def _do() -> None:
            rt.ident = WebIdentity(
                build_id=bid,
                web_instance=rt.ident.web_instance,
                started_us=rt.ident.started_us,
                web_ver=rt.ident.web_ver,
            )
            rt.hub.rehello()

        self._call_on_loop(_do())
        return bid

    def set_resume_digest_mismatch(self, enabled: bool) -> None:
        self.state.resume_digest_mismatch = enabled

    def set_receipt_mode(self, mode: ReceiptOutcomeMode) -> None:
        self.state.receipt_mode = mode

    def set_validate_mode(self, mode: ValidateMode) -> None:
        self.state.validate_mode = mode

    def set_drop_on_write(self, enabled: bool) -> None:
        assert self.fake_exec is not None
        self.fake_exec.drop_on_write = enabled

    def set_deploy_build_mode(self, mode: str) -> None:
        jobs_dir = self.qp_home / "jobs"
        jobs_dir.mkdir(parents=True, exist_ok=True)
        (jobs_dir / ".fake_build_mode").write_text(mode, encoding="utf-8")
        release = jobs_dir / ".fake_build_release"
        if release.exists():
            release.unlink()

    def release_deploy_build(self, outcome: str = "succeed") -> None:
        jobs_dir = self.qp_home / "jobs"
        jobs_dir.mkdir(parents=True, exist_ok=True)
        (jobs_dir / ".fake_build_release").write_text(outcome, encoding="utf-8")

    def silence_sse(self) -> None:
        """Silence server-side SSE pings & fresh events (keeps socket open so client watchdog trips)."""
        assert self.runtime is not None
        rt = self.runtime

        def _noop_fresh(_ts: int) -> None:
            return None

        async def _do() -> None:
            rt.hub.ping_interval_s = 3600.0
            rt.on_fresh = _noop_fresh  # type: ignore[method-assign,assignment]

        self._call_on_loop(_do())


async def run_server(port: int, scenario: str, *, freeze_clock: bool = False) -> None:
    state = HarnessState(scenario=scenario, freeze_clock=freeze_clock)
    with tempfile.TemporaryDirectory(prefix=f"qp-e2e-{scenario}-") as tmp:
        await _serve_async(port, state, Path(tmp))


def main() -> None:
    parser = argparse.ArgumentParser(description="Run qp-web preview/E2E harness with real FakeExec.")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--scenario", choices=SCENARIOS, default="healthy")
    parser.add_argument("--freeze-clock", action="store_true", help="Freeze web_now_us/exec_fresh_us for determinism.")
    args = parser.parse_args()
    asyncio.run(run_server(args.port, args.scenario, freeze_clock=args.freeze_clock))


if __name__ == "__main__":
    main()
