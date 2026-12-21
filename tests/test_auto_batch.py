"""Natural conversation: server-side auto debounce batching, typing extension, queued swallow."""
from __future__ import annotations

import asyncio
import time

from fastapi.testclient import TestClient

from agent_group.adapters.base import HarnessAdapter, RunRequest, RunResult
from agent_group.api import create_app
from agent_group.config import AppSettings
from agent_group.models import AdapterHealth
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


def _wait_until(pred, timeout=4.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.025)
    return False


def _settings(tmp_path, **overrides):
    values = dict(
        data_dir=tmp_path / "data",
        web_dir=tmp_path / "web",
        auto_debounce_ms=120,
        auto_max_wait_ms=500,
        typing_hold_ms=160,
    )
    values.update(overrides)
    return AppSettings(**values)


def _app(settings, handlers):
    adapters = {name: FakeAdapter(name, fn) for name, fn in handlers.items()}
    for name in ("agy", "dsh", "codex", "qoder_cli"):
        adapters.setdefault(name, FakeAdapter(name, handlers.get("_default")))
    return create_app(settings, adapters=adapters)


def test_auto_dispatch_debounces_merges_mentions_and_isolates_manual_defer(tmp_path):
    seen: list[tuple[str, str]] = []

    async def ok(req: RunRequest) -> RunResult:
        seen.append((req.member_id, req.prompt))
        return RunResult(ok=True, text="收到", duration_ms=2)

    app = _app(_settings(tmp_path), {"_default": ok})
    with TestClient(app) as client:
        store = app.state.store
        gid = client.post("/api/groups", json={"name": "自动攒句"}).json()["id"]
        base = f"/api/groups/{gid}/messages"

        first = client.post(base, json={"content": "@agy 看 A", "auto_dispatch": True})
        assert first.status_code == 200
        body = first.json()
        assert body["deferred"] is True and body["auto_dispatch"] is True and body["dispatched_runs"] == []
        assert store.list_runs(gid) == []
        second = client.post(base, json={"content": "顺便看 B", "auto_dispatch": True}).json()
        assert second["auto_dispatch"] is True
        # Both flags live only in metadata; client spoofing is stripped on normal sends.
        meta = store.get_message(first.json()["message"]["id"]).metadata
        assert meta.get("deferred_dispatch") is True and meta.get("auto_dispatch") is True
        assert "dispatched_at" not in meta

        pending = client.get(f"/api/groups/{gid}/pending-dispatch").json()
        assert pending["count"] == 2 and pending["auto_count"] == 2

        assert _wait_until(lambda: len(store.list_runs(gid)) >= 1, timeout=3.0)
        time.sleep(0.15)  # let any duplicate timer wake-up happen
        runs = store.list_runs(gid)
        assert len(runs) == 1, "burst must dispatch as a single batch"
        run = runs[0]
        assert run.member_id == "agy"
        assert run.trigger_msg_id == second["message"]["id"]
        # Stored trigger mentions are untouched; the merged @agy rode in via extra_mentions.
        trig = store.get_message(run.trigger_msg_id)
        assert trig.mentions == []
        assert _wait_until(lambda: len(seen) == 1)
        assert "顺便看 B" in seen[0][1] and "看 A" in seen[0][1]
        assert client.get(f"/api/groups/{gid}/pending-dispatch").json()["count"] == 0

        # Legacy manual defer_dispatch is NOT swept up by the auto timer (different group to be safe).
        gid2 = client.post("/api/groups", json={"name": "手动词源"}).json()["id"]
        manual = client.post(
            f"/api/groups/{gid2}/messages",
            json={"content": "@agy 手动草稿", "defer_dispatch": True},
        ).json()
        assert manual["deferred"] is True and "auto_dispatch" not in manual
        meta2 = store.get_message(manual["message"]["id"]).metadata
        assert meta2.get("deferred_dispatch") is True and "auto_dispatch" not in meta2
        time.sleep(0.35)  # > debounce
        assert store.list_runs(gid2) == [], "timer must never claim manual defer_dispatch messages"
        p2 = client.get(f"/api/groups/{gid2}/pending-dispatch").json()
        assert p2["count"] == 1 and p2["auto_count"] == 0
        # Explicit dispatch-pending still claims the manual draft.
        claimed = client.post(f"/api/groups/{gid2}/dispatch-pending").json()
        assert claimed["message_ids"] == [manual["message"]["id"]]
        assert {r["member_id"] for r in claimed["dispatched_runs"]} == {"agy"}
        # auto_dispatch is human-chat only.
        bad = client.post(base, json={"content": "s", "auto_dispatch": True, "sender_type": "agent"})
        assert bad.status_code in (400, 422)
        # Spoofed auto marker in metadata is stripped from normal sends.
        spoof = client.post(base, json={"content": "@agy 正常", "metadata": {"auto_dispatch": True}}).json()
        assert "deferred" not in spoof and len(spoof["dispatched_runs"]) == 1


def test_auto_timer_vs_manual_dispatch_is_idempotent(tmp_path):
    async def ok(req: RunRequest) -> RunResult:
        return RunResult(ok=True, text="收到", duration_ms=2)

    app = _app(_settings(tmp_path, auto_debounce_ms=180, auto_max_wait_ms=600), {"_default": ok})
    with TestClient(app) as client:
        store = app.state.store
        gid = client.post("/api/groups", json={"name": "并发幂等"}).json()["id"]
        msg = client.post(
            f"/api/groups/{gid}/messages",
            json={"content": "@agy 抢批", "auto_dispatch": True},
        ).json()["message"]

        # Manual dispatch-pending wins the race before the debounce timer fires.
        manual = client.post(f"/api/groups/{gid}/dispatch-pending").json()
        assert manual["message_ids"] == [msg["id"]]
        assert {r["member_id"] for r in manual["dispatched_runs"]} == {"agy"}
        runs_after_manual = len(store.list_runs(gid))
        time.sleep(0.45)  # timer wakes later, claims nothing, must not dispatch twice
        assert len(store.list_runs(gid)) == runs_after_manual
        assert client.get(f"/api/groups/{gid}/pending-dispatch").json()["count"] == 0


def test_typing_extends_quiet_window_and_max_wait_cap_forces_flush(tmp_path):
    async def ok(req: RunRequest) -> RunResult:
        return RunResult(ok=True, text="收到", duration_ms=2)

    app = _app(
        _settings(tmp_path, auto_debounce_ms=200, auto_max_wait_ms=800, typing_hold_ms=300),
        {"_default": ok},
    )
    with TestClient(app) as client:
        store = app.state.store
        gid = client.post("/api/groups", json={"name": "打字顺延"}).json()["id"]
        client.post(f"/api/groups/{gid}/messages", json={"content": "@agy 听我说", "auto_dispatch": True})
        # Keep "typing" past the 200ms base quiet window: must NOT flush yet.
        for _ in range(3):
            time.sleep(0.12)
            assert client.post(f"/api/groups/{gid}/typing").json()["ok"] is True
        time.sleep(0.05)  # ~0.41s elapsed > 200ms debounce, typing_until still ahead (~+300ms)
        assert store.list_runs(gid) == [], "active typing must extend the quiet window"
        # Stop typing: the flush happens once typing_hold expires (still well before the 800ms cap).
        assert _wait_until(lambda: len(store.list_runs(gid)) == 1, timeout=2.0)
        elapsed = time.time()
        assert elapsed > 0

        # Cap: continuous typing can no longer postpone the flush beyond max_wait.
        gid2 = client.post("/api/groups", json={"name": "封顶"}).json()["id"]
        t0 = time.time()
        client.post(f"/api/groups/{gid2}/messages", json={"content": "@agy 一直打", "auto_dispatch": True})
        first_run_at = None
        while time.time() - t0 < 1.3:
            time.sleep(0.08)
            client.post(f"/api/groups/{gid2}/typing")
            if first_run_at is None and store.list_runs(gid2):
                first_run_at = time.time() - t0
                break
        assert first_run_at is not None, "max-wait cap must force the flush even while typing"
        assert first_run_at >= 0.55, f"flushed too early at {first_run_at:.2f}s"
        assert first_run_at <= 1.25, f"flushed too late at {first_run_at:.2f}s"
        assert client.get(f"/api/groups/{gid2}/pending-dispatch").json()["count"] == 0


def test_manual_pause_keeps_auto_batch_and_unpause_resumes_it(tmp_path):
    async def ok(req: RunRequest) -> RunResult:
        return RunResult(ok=True, text="收到", duration_ms=2)

    app = _app(_settings(tmp_path, auto_debounce_ms=100, auto_max_wait_ms=350), {"_default": ok})
    with TestClient(app) as client:
        store = app.state.store
        gid = client.post("/api/groups", json={"name": "暂停不吞批"}).json()["id"]
        client.patch(f"/api/groups/{gid}", json={"paused": True})
        msg = client.post(
            f"/api/groups/{gid}/messages",
            json={"content": "@agy 暂停里说的", "auto_dispatch": True},
        ).json()["message"]
        time.sleep(0.5)  # > max wait: timer wakes, sees manual pause, does not consume the batch
        assert store.list_runs(gid) == []
        pending = client.get(f"/api/groups/{gid}/pending-dispatch").json()
        assert pending["message_ids"] == [msg["id"]] and pending["auto_count"] == 1
        assert store.get_message(msg["id"]).metadata.get("dispatched_at") is None

        # Lifting the manual pause re-arms the flush immediately (no new message needed).
        client.patch(f"/api/groups/{gid}", json={"paused": False})
        assert _wait_until(lambda: len(store.list_runs(gid)) == 1, timeout=2.0)
        run = store.list_runs(gid)[0]
        assert run.trigger_msg_id == msg["id"] and run.member_id == "agy"
        assert client.get(f"/api/groups/{gid}/pending-dispatch").json()["count"] == 0


def test_restart_recovers_auto_pending_but_never_flushes_manual_drafts(tmp_path):
    async def ok(req: RunRequest) -> RunResult:
        return RunResult(ok=True, text="收到", duration_ms=2)

    settings = _settings(tmp_path, auto_debounce_ms=80, auto_max_wait_ms=300)
    app1 = _app(settings, {"_default": ok})
    with TestClient(app1) as client:
        store = app1.state.store
        gid = client.post("/api/groups", json={"name": "重启补扫"}).json()["id"]
        auto_msg = store.append_message(
            group_id=gid, sender_id="user", sender_type="human", msg_type="chat",
            content="@agy 重启前没派发", mentions=["agy"], chain_id="auto-restart",
            hop=0, metadata={"deferred_dispatch": True, "auto_dispatch": True},
        )
        manual_msg = store.append_message(
            group_id=gid, sender_id="user", sender_type="human", msg_type="chat",
            content="@agy 手动草稿别乱发", mentions=["agy"], chain_id="manual-restart",
            hop=0, metadata={"deferred_dispatch": True},
        )

    # A fresh app process over the same data dir schedules only the auto-flagged batch.
    app2 = _app(settings, {"_default": ok})
    with TestClient(app2) as client2:
        store2 = app2.state.store
        assert _wait_until(lambda: len(store2.list_runs(gid)) >= 1, timeout=2.5)
        time.sleep(0.25)
        runs = store2.list_runs(gid)
        assert [r.trigger_msg_id for r in runs] == [auto_msg.id]
        pending = client2.get(f"/api/groups/{gid}/pending-dispatch").json()
        assert pending["message_ids"] == [manual_msg.id]
        assert pending["count"] == 1 and pending["auto_count"] == 0
        # Manual draft can still be dispatched explicitly.
        claimed = client2.post(f"/api/groups/{gid}/dispatch-pending").json()
        assert claimed["message_ids"] == [manual_msg.id]
        assert {r["member_id"] for r in claimed["dispatched_runs"]} == {"agy"}


def test_new_batch_swallows_older_queued_run_and_carries_its_mention(tmp_path):
    async def handler(req: RunRequest) -> RunResult:
        if req.member_id == "dsh":
            await asyncio.sleep(0.65)
        return RunResult(ok=True, text="收到", duration_ms=2)

    app = _app(_settings(tmp_path, auto_debounce_ms=80, auto_max_wait_ms=300), {"_default": handler})
    with TestClient(app) as client:
        store = app.state.store
        gid = client.post("/api/groups", json={"name": "吞并保@"}).json()["id"]

        # Batch 1: @dsh starts running and holds dsh's member lock.
        m1 = client.post(
            f"/api/groups/{gid}/messages",
            json={"content": "@dsh 看 A", "auto_dispatch": True},
        ).json()["message"]
        assert _wait_until(
            lambda: any(r.trigger_msg_id == m1["id"] and r.status == "running" for r in store.list_runs(gid)),
            timeout=2.0,
        )
        # Batch 2: @dsh again -> queued behind the running run.
        m2 = client.post(
            f"/api/groups/{gid}/messages",
            json={"content": "@dsh 看 B", "auto_dispatch": True},
        ).json()["message"]
        assert _wait_until(
            lambda: any(r.trigger_msg_id == m2["id"] and r.member_id == "dsh" for r in store.list_runs(gid)),
            timeout=2.0,
        )
        queued = next(r for r in store.list_runs(gid) if r.trigger_msg_id == m2["id"] and r.member_id == "dsh")
        assert queued.status == "queued"

        # Batch 3 mentions only @codex. The older queued @dsh run is swallowed, but its member id
        # is carried into extra_mentions so dsh still gets woken for the new trigger.
        m3 = client.post(
            f"/api/groups/{gid}/messages",
            json={"content": "@codex 顺便看 C", "auto_dispatch": True},
        ).json()["message"]
        assert _wait_until(
            lambda: {
                r.member_id
                for r in store.list_runs(gid)
                if r.trigger_msg_id == m3["id"]
            } == {"codex", "dsh"},
            timeout=3.0,
        )
        runs_m3 = [r for r in store.list_runs(gid) if r.trigger_msg_id == m3["id"]]
        assert {r.member_id for r in runs_m3} == {"codex", "dsh"}
        # The running run is untouched; the queued one is cancelled (never spawns a reply).
        assert store.get_run(next(r.id for r in store.list_runs(gid) if r.trigger_msg_id == m1["id"] and r.member_id == "dsh")).status == "running"
        assert _wait_until(lambda: store.get_run(queued.id).status == "cancelled", timeout=3.0)
        # Wait for the slow first run to finish so teardown does not leave work behind.
        assert _wait_until(
            lambda: store.get_run(next(r.id for r in store.list_runs(gid) if r.trigger_msg_id == m1["id"] and r.member_id == "dsh")).status
            in ("succeeded", "failed", "cancelled"),
            timeout=3.0,
        )
        assert store.get_run(queued.id).status == "cancelled"


def test_reschedule_while_flushing_never_cancels_the_inflight_batch(tmp_path):
    async def scenario():
        settings = AppSettings(data_dir=tmp_path / "data", web_dir=tmp_path / "web")
        sched = GroupScheduler(settings, store=object(), bus=object(), adapters={"stub": object()})
        started = asyncio.Event()
        release = asyncio.Event()
        done: list[str] = []

        async def fake_flush(group_id: str) -> None:
            started.set()
            await release.wait()
            done.append(group_id)

        sched._flush_auto = fake_flush  # type: ignore[method-assign]
        sched.schedule_auto_flush("g1", immediate=True)
        await asyncio.wait_for(started.wait(), timeout=1.0)
        # A new message arrives while the first batch is being dispatched: it must arm a
        # second timer without cancelling the flush that is already awaiting handle_new_message.
        sched.schedule_auto_flush("g1", immediate=True)
        await asyncio.sleep(0.05)
        assert done == [], "first flush must still be in flight, not cancelled"
        release.set()
        tasks = list(sched._auto_flush_tasks.values())
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=1.0)
        await asyncio.sleep(0.05)
        assert done == ["g1", "g1"], f"both flushes should complete, got {done}"
        await sched.shutdown_auto_flush()

    asyncio.run(scenario())
