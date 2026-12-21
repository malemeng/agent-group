"""Configurable global concurrency: env/DB precedence, hot gate updates, isolation checks."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

from fastapi.testclient import TestClient

from agent_group.adapters.base import HarnessAdapter, RunRequest, RunResult
from agent_group.api import create_app
from agent_group.config import (
    AppSettings,
    DEFAULT_GLOBAL_CONCURRENCY,
    clamp_global_concurrency,
)
from agent_group.models import AdapterHealth, GroupUpdate
from agent_group.scheduler import GroupScheduler


class FakeAdapter(HarnessAdapter):
    def __init__(self, harness: str, handler):
        self.harness = harness
        self.supports_native_images = False
        self.supports_session_resume = False
        self._handler = handler

    async def probe(self) -> AdapterHealth:
        return AdapterHealth(harness=self.harness, available=True, detail="fake")

    async def run(self, req: RunRequest) -> RunResult:
        return await self._handler(req)


class _StubStore:
    def __init__(self):
        self.settings: dict[str, object] = {}

    def get_setting(self, key: str):
        return self.settings.get(key)

    def set_setting(self, key: str, value) -> None:
        self.settings[key] = value


def _wait_until(pred, timeout=4.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_env_default_and_clamp(monkeypatch):
    monkeypatch.delenv("AGENT_GROUP_GLOBAL_CONCURRENCY", raising=False)
    assert AppSettings().global_concurrency == 6
    assert DEFAULT_GLOBAL_CONCURRENCY == 6
    monkeypatch.setenv("AGENT_GROUP_GLOBAL_CONCURRENCY", "8")
    assert AppSettings().global_concurrency == 8
    monkeypatch.setenv("AGENT_GROUP_GLOBAL_CONCURRENCY", "0")
    assert AppSettings().global_concurrency == 1
    monkeypatch.setenv("AGENT_GROUP_GLOBAL_CONCURRENCY", "999")
    assert AppSettings().global_concurrency == 32
    monkeypatch.setenv("AGENT_GROUP_GLOBAL_CONCURRENCY", "not-a-number")
    assert AppSettings().global_concurrency == 6
    assert clamp_global_concurrency(-5) == 1
    assert clamp_global_concurrency(10**9) == 32


def test_settings_api_persists_and_survives_restart(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_GROUP_GLOBAL_CONCURRENCY", raising=False)

    def build(settings):
        adapters = {"_default": FakeAdapter("agy", lambda req: _ok(req))}
        for name in ("agy", "dsh", "codex", "qoder_cli"):
            adapters.setdefault(name, adapters["_default"])
        return create_app(settings, adapters=adapters)

    async def _ok(req):
        return RunResult(ok=True, text="ok", duration_ms=1)

    data_dir = tmp_path / "data"
    app = build(AppSettings(data_dir=data_dir, web_dir=tmp_path / "web", global_concurrency=2))
    with TestClient(app) as client:
        got = client.get("/api/settings").json()
        assert got == {"global_concurrency": 2, "active_slots": 0, "min": 1, "max": 32}
        patched = client.patch("/api/settings", json={"global_concurrency": 7})
        assert patched.status_code == 200
        assert patched.json()["global_concurrency"] == 7
        assert app.state.store.get_setting("global_concurrency") == 7
        assert client.get("/api/settings").json()["global_concurrency"] == 7
        # Out-of-range / wrong type are rejected by the API contract.
        assert client.patch("/api/settings", json={"global_concurrency": 0}).status_code == 422
        assert client.patch("/api/settings", json={"global_concurrency": 33}).status_code == 422
        assert client.patch("/api/settings", json={"global_concurrency": "abc"}).status_code == 422

    # DB value beats a new env/config default on restart.
    monkeypatch.setenv("AGENT_GROUP_GLOBAL_CONCURRENCY", "9")
    app2 = build(AppSettings(data_dir=data_dir, web_dir=tmp_path / "web"))
    assert app2.state.settings.global_concurrency == 9
    with TestClient(app2) as client2:
        assert client2.get("/api/settings").json()["global_concurrency"] == 7

    # Fresh data dir: env default applies through AppSettings.
    app3 = build(AppSettings(data_dir=tmp_path / "data3", web_dir=tmp_path / "web"))
    with TestClient(app3) as client3:
        assert client3.get("/api/settings").json()["global_concurrency"] == 9


def test_raise_limit_wakes_waiters_and_lower_never_interrupts(tmp_path):
    async def scenario():
        settings = AppSettings(data_dir=tmp_path / "g", web_dir=tmp_path / "w", global_concurrency=1)
        sched = GroupScheduler(settings, store=_StubStore(), bus=object(), adapters={"stub": object()})
        assert sched.get_global_concurrency() == 1

        # Hold the only slot.
        hold_release = asyncio.Event()
        holding = asyncio.Event()

        async def holder():
            async with sched._slot_gate() as acquired:
                assert acquired
                holding.set()
                await hold_release.wait()

        holder_task = asyncio.create_task(holder())
        await asyncio.wait_for(holding.wait(), timeout=1.0)
        assert sched.get_active_slots() == 1

        # Waiter cannot get in while max=1; raising to 2 wakes it immediately.
        waiter_acquired = asyncio.Event()
        waiter_release = asyncio.Event()

        async def waiter():
            async with sched._slot_gate() as acquired:
                assert acquired
                waiter_acquired.set()
                await waiter_release.wait()

        waiter_task = asyncio.create_task(waiter())
        await asyncio.sleep(0.05)
        assert sched.get_active_slots() == 1 and not waiter_acquired.is_set()
        await sched.set_global_concurrency(2, persist=False)
        await asyncio.wait_for(waiter_acquired.wait(), timeout=1.0)
        assert sched.get_active_slots() == 2

        # Lowering to 1 must NOT interrupt either in-flight holder.
        await sched.set_global_concurrency(1, persist=False)
        assert sched.get_active_slots() == 2, "lowering must not kill or release in-flight slots"
        assert sched.get_global_concurrency() == 1
        waiter_release.set()
        await waiter_task
        assert sched.get_active_slots() == 1
        hold_release.set()
        await holder_task
        assert sched.get_active_slots() == 0

        # While one slot is held after lowering, a new waiter must wait (no over-admission).
        hold2 = asyncio.Event()
        released2 = asyncio.Event()

        async def holder2():
            async with sched._slot_gate():
                released2.set()
                await hold2.wait()

        h2 = asyncio.create_task(holder2())
        await asyncio.wait_for(released2.wait(), timeout=1.0)
        assert sched.get_active_slots() == 1
        third_got = asyncio.Event()

        async def third():
            async with sched._slot_gate():
                third_got.set()

        t3 = asyncio.create_task(third())
        await asyncio.sleep(0.05)
        assert not third_got.is_set(), "must not exceed the lowered limit"
        hold2.set()
        await h2
        await asyncio.wait_for(third_got.wait(), timeout=1.0)
        await t3
        assert sched.get_active_slots() == 0

    asyncio.run(scenario())


def test_cancelled_waiter_and_exception_do_not_leak_slots(tmp_path):
    async def scenario():
        settings = AppSettings(data_dir=tmp_path / "c", web_dir=tmp_path / "w", global_concurrency=1)
        sched = GroupScheduler(settings, store=_StubStore(), bus=object(), adapters={"stub": object()})

        # Fill the only slot.
        gate = asyncio.Event()
        held = asyncio.Event()

        async def holder():
            async with sched._slot_gate():
                held.set()
                await gate.wait()

        task = asyncio.create_task(holder())
        await asyncio.wait_for(held.wait(), timeout=1.0)

        # A queued waiter whose cancel_event fires exits without taking a slot.
        cancel_event = asyncio.Event()
        result: dict[str, bool] = {}

        async def waiter():
            async with sched._slot_gate(cancel_event) as acquired:
                result["acquired"] = acquired

        w = asyncio.create_task(waiter())
        await asyncio.sleep(0.05)
        cancel_event.set()
        await sched._notify_slot_waiters()
        await asyncio.wait_for(w, timeout=1.0)
        assert result["acquired"] is False
        assert sched.get_active_slots() == 1, "cancelled waiter must not consume a slot"

        # An exception inside a slot releases it via the gate's finally.
        gate.set()
        await task
        assert sched.get_active_slots() == 0

        async def boom():
            async with sched._slot_gate():
                raise RuntimeError("adapter failed")

        try:
            await boom()
        except RuntimeError:
            pass
        assert sched.get_active_slots() == 0, "exception must release the slot"

        # Slot is still usable afterwards and cancelling a queued run frees the wait promptly.
        got = asyncio.Event()

        async def next_user():
            async with sched._slot_gate() as acquired:
                assert acquired
                got.set()

        n = asyncio.create_task(next_user())
        await asyncio.wait_for(got.wait(), timeout=1.0)
        await n
        assert sched.get_active_slots() == 0

        # External task cancellation while holding a slot must release it via finally.
        inside = asyncio.Event()
        blocker = asyncio.Event()

        async def cancellable_holder():
            async with sched._slot_gate():
                inside.set()
                await blocker.wait()

        ch = asyncio.create_task(cancellable_holder())
        await asyncio.wait_for(inside.wait(), timeout=1.0)
        assert sched.get_active_slots() == 1
        ch.cancel()
        try:
            await ch
        except asyncio.CancelledError:
            pass
        assert sched.get_active_slots() == 0, "task cancellation inside _slot_gate must release the slot"
        # Gate remains usable after the cancelled holder.
        n2 = asyncio.create_task(next_user())
        await asyncio.wait_for(got.wait(), timeout=1.0)
        await n2
        assert sched.get_active_slots() == 0

    asyncio.run(scenario())


def test_runtime_raise_and_cross_group_same_member_parallel(tmp_path):
    started: list[tuple[str, str]] = []

    async def slow(req: RunRequest) -> RunResult:
        started.append((req.group_id, req.member_id))
        await asyncio.sleep(0.8)
        return RunResult(ok=True, text="收到", duration_ms=2)

    adapters = {name: FakeAdapter(name, slow) for name in ("agy", "dsh", "codex", "qoder_cli")}
    settings = AppSettings(data_dir=tmp_path / "p", web_dir=tmp_path / "w", global_concurrency=2)
    app = create_app(settings, adapters=adapters)
    with TestClient(app) as client:
        store = app.state.store
        sched = app.state.scheduler
        # Default runtime value from settings = 2.
        assert client.get("/api/settings").json()["global_concurrency"] == 2

        # Three groups: A and B share the same member (agy); C has an otherwise idle member.
        gids = []
        for name in ("A", "B", "C"):
            gid = client.post("/api/groups", json={"name": f"并行-{name}"}).json()["id"]
            client.patch(f"/api/groups/{gid}", json={"trigger_mode": "mention"})
            gids.append(gid)

        r1 = client.post(f"/api/groups/{gids[0]}/messages", json={"content": "@agy 群里A"}).json()
        r2 = client.post(f"/api/groups/{gids[1]}/messages", json={"content": "@agy 群里B"}).json()
        r3 = client.post(f"/api/groups/{gids[2]}/messages", json={"content": "@codex 群里C"}).json()
        assert r1["dispatched_runs"] and r2["dispatched_runs"] and r3["dispatched_runs"]
        assert _wait_until(lambda: len(started) >= 2, timeout=2.0)
        time.sleep(0.1)
        # Limit 2: the same member in A and B runs in parallel across groups.
        assert {(g, m) for g, m in started[:2]} == {(gids[0], "agy"), (gids[1], "agy")}, started
        assert sched.get_active_slots() == 2
        assert not any(g == gids[2] for g, _ in started), "limit 2 should queue group C for now"

        # Raising the global limit via API immediately admits group C (no restart, no wait).
        patched = client.patch("/api/settings", json={"global_concurrency": 6})
        assert patched.status_code == 200 and patched.json()["global_concurrency"] == 6
        assert _wait_until(lambda: any(g == gids[2] for g, _ in started), timeout=1.5)
        assert sched.get_active_slots() == 3
        assert _wait_until(lambda: sched.get_active_slots() == 0, timeout=2.5)

        # Lowering below active count must not interrupt the in-flight runs.
        started.clear()
        r4 = client.post(f"/api/groups/{gids[0]}/messages", json={"content": "@agy 长跑1"}).json()
        r5 = client.post(f"/api/groups/{gids[1]}/messages", json={"content": "@agy 长跑2"}).json()
        r6 = client.post(f"/api/groups/{gids[2]}/messages", json={"content": "@codex 长跑3"}).json()
        assert r4["dispatched_runs"] and r5["dispatched_runs"] and r6["dispatched_runs"]
        assert _wait_until(lambda: sched.get_active_slots() == 3, timeout=1.5)
        down = client.patch("/api/settings", json={"global_concurrency": 1})
        assert down.status_code == 200 and down.json()["global_concurrency"] == 1
        time.sleep(0.2)
        assert sched.get_active_slots() == 3, "lowering must not interrupt in-flight runs"
        assert _wait_until(lambda: sched.get_active_slots() == 0, timeout=2.5)


def test_settings_persist_failure_keeps_runtime_and_db_consistent(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_GROUP_GLOBAL_CONCURRENCY", raising=False)

    async def _ok(req):
        return RunResult(ok=True, text="ok", duration_ms=1)

    adapters = {name: FakeAdapter(name, _ok) for name in ("agy", "dsh", "codex", "qoder_cli")}
    settings = AppSettings(data_dir=tmp_path / "data", web_dir=tmp_path / "web", global_concurrency=2)
    app = create_app(settings, adapters=adapters)
    # Do not raise server exceptions so the 500 response can be asserted directly.
    with TestClient(app, raise_server_exceptions=False) as client:
        store = app.state.store
        sched = app.state.scheduler
        assert client.get("/api/settings").json()["global_concurrency"] == 2
        orig_set = store.set_setting

        def boom(*args, **kwargs):
            raise RuntimeError("disk full")

        store.set_setting = boom  # type: ignore[method-assign]
        try:
            # Raising attempt: 500, runtime stays 2, DB still has no stored value.
            up = client.patch("/api/settings", json={"global_concurrency": 32})
            assert up.status_code == 500
            assert sched.get_global_concurrency() == 2
            assert store.get_setting("global_concurrency") is None
            # Lowering attempt: same guarantee (no 6->1 style split-brain).
            down = client.patch("/api/settings", json={"global_concurrency": 1})
            assert down.status_code == 500
            assert sched.get_global_concurrency() == 2
            assert store.get_setting("global_concurrency") is None
        finally:
            store.set_setting = orig_set  # type: ignore[method-assign]

        # Once persistence works again the update applies to both DB and runtime together.
        ok = client.patch("/api/settings", json={"global_concurrency": 3})
        assert ok.status_code == 200 and ok.json()["global_concurrency"] == 3
        assert sched.get_global_concurrency() == 3
        assert store.get_setting("global_concurrency") == 3


def test_settings_api_rejects_bool_float_and_string_values(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_GROUP_GLOBAL_CONCURRENCY", raising=False)

    async def _ok(req):
        return RunResult(ok=True, text="ok", duration_ms=1)

    adapters = {name: FakeAdapter(name, _ok) for name in ("agy", "dsh", "codex", "qoder_cli")}
    settings = AppSettings(data_dir=tmp_path / "data", web_dir=tmp_path / "web")
    app = create_app(settings, adapters=adapters)
    with TestClient(app) as client:
        assert app.state.scheduler.get_global_concurrency() == 6
        for bad in (True, False, "7", "6", 7.5, 6.0, None, [6]):
            res = client.patch("/api/settings", json={"global_concurrency": bad})
            assert res.status_code == 422, f"{bad!r} -> {res.status_code} {res.text[:120]}"
        assert app.state.scheduler.get_global_concurrency() == 6
        assert client.patch("/api/settings", json={"global_concurrency": 1}).status_code == 200
        assert client.patch("/api/settings", json={"global_concurrency": 32}).status_code == 200
        assert app.state.scheduler.get_global_concurrency() == 32


def test_frontend_settings_panel_contract():
    root = Path(__file__).parents[1] / "web"
    html = (root / "index.html").read_text("utf8")
    src = (root / "app.js").read_text("utf8")
    assert 'id="globalSettingsPane"' in html
    assert "loadGlobalSettingsPane" in src and "globalConcurrencyInput" in src
    assert 'api("/api/settings", { method: "PATCH"' in src
    assert "429" in src and "写冲突" in src
