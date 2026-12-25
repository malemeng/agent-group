"""P0 controls: pause_reason/relay_hop derivation, cancel-active, deferred batch dispatch."""
from __future__ import annotations

import asyncio
import subprocess
import time

from fastapi.testclient import TestClient

from agent_group.adapters import base
from agent_group.adapters.base import HarnessAdapter, RunRequest, RunResult
from agent_group.api import create_app
from agent_group.config import AppSettings
from agent_group.models import AdapterHealth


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
        time.sleep(0.03)
    return False


def _make_app(tmp_path, handlers):
    adapters = {name: FakeAdapter(name, fn) for name, fn in handlers.items()}
    for name in ("agy", "dsh", "codex", "qoder_cli"):
        adapters.setdefault(name, FakeAdapter(name, handlers.get("_default")))
    settings = AppSettings(data_dir=tmp_path / "data", web_dir=tmp_path / "web")
    return create_app(settings, adapters=adapters)


def test_pause_reason_relay_hop_and_auto_unpause_only_hop_limit(tmp_path):
    async def ok(req):
        return RunResult(ok=True, text="好的", duration_ms=5)

    app = _make_app(tmp_path, {"_default": ok})
    with TestClient(app) as client:
        store = app.state.store
        gid = client.post("/api/groups", json={"name": "暂停测试"}).json()["id"]
        g = client.get(f"/api/groups/{gid}").json()
        assert g["pause_reason"] == "none" and g["relay_hop"] == 0

        # hop-chain: human hop0 -> agent hop1
        h = store.append_message(group_id=gid, sender_id="user", sender_type="human",
                                 content="hi", chain_id="c1", hop=0)
        a = store.append_message(group_id=gid, sender_id="agy", sender_type="agent",
                                 content="reply", chain_id="c1", hop=1)
        assert store.pause_group_for_hop_limit(gid, a.id) is True
        g = client.get(f"/api/groups/{gid}").json()
        assert (g["paused"], g["pause_reason"], g["paused_trigger_msg_id"]) == (True, "hop_limit", a.id)
        assert g["relay_hop"] == 1

        # Human message auto-lifts hop_limit only.
        r = client.post(f"/api/groups/{gid}/messages",
                        json={"sender_id": "user", "sender_type": "human", "content": "继续"})
        assert r.status_code == 200
        g = client.get(f"/api/groups/{gid}").json()
        assert g["paused"] is False and g["pause_reason"] == "none"
        assert _wait_until(lambda: any(m.sender_id == "agy" for m in store.list_messages(gid)))

        # Manual pause: PATCH clears the hop marker, and human messages never lift it.
        assert store.pause_group_for_hop_limit(gid, a.id) is True
        client.patch(f"/api/groups/{gid}", json={"paused": True})
        g = client.get(f"/api/groups/{gid}").json()
        assert g["paused"] is True and g["pause_reason"] == "manual"
        assert g["paused_trigger_msg_id"] is None
        runs_before = len(store.list_runs(gid))
        client.post(f"/api/groups/{gid}/messages",
                    json={"sender_id": "user", "sender_type": "human", "content": "@agy 暂停中插话"})
        g = client.get(f"/api/groups/{gid}").json()
        assert g["paused"] is True and g["pause_reason"] == "manual"
        assert len(store.list_runs(gid)) == runs_before  # paused group does not dispatch
        client.patch(f"/api/groups/{gid}", json={"paused": False})
        assert client.get(f"/api/groups/{gid}").json()["pause_reason"] == "none"

        # goal_paused is not auto-lifted by a human message either.
        store.set_group_goal(gid, "goal")
        store.update_goal_state(gid, goal_status="paused", paused=True)
        client.post(f"/api/groups/{gid}/messages",
                    json={"sender_id": "user", "sender_type": "human", "content": "插话"})
        g = client.get(f"/api/groups/{gid}").json()
        assert g["paused"] is True and g["pause_reason"] == "goal_paused"

        # waiting_user: derived reason surfaces, scheduler still resumes the goal on a human reply.
        store.update_goal_state(gid, goal_status="waiting_user", paused=True)
        assert client.get(f"/api/groups/{gid}").json()["pause_reason"] == "waiting_user"
        client.post(f"/api/groups/{gid}/messages",
                    json={"sender_id": "user", "sender_type": "human", "content": "回复你"})
        deadline = time.time() + 3.0
        while time.time() < deadline and store.get_group(gid).goal_status != "running":
            time.sleep(0.03)
        g = client.get(f"/api/groups/{gid}").json()
        assert g["goal_status"] == "running" and g["paused"] is False and g["pause_reason"] == "none"


def test_cancel_active_stops_running_and_queued_runs(tmp_path):
    spawns = {"n": 0}

    async def slow(req: RunRequest) -> RunResult:
        spawns["n"] += 1
        if req.cancel_event is not None:
            await req.cancel_event.wait()
        return RunResult(ok=False, cancelled=True, error_summary="已取消", duration_ms=1)

    app = _make_app(tmp_path, {"_default": slow})
    with TestClient(app) as client:
        store = app.state.store
        gid = client.post("/api/groups", json={"name": "打断测试"}).json()["id"]
        r1 = client.post(f"/api/groups/{gid}/messages",
                         json={"sender_id": "user", "sender_type": "human", "content": "@agy 第一轮"})
        assert r1.status_code == 200 and _wait_until(lambda: spawns["n"] == 1)
        # Same member again: queued behind the member lock, must not spawn after cancel.
        r2 = client.post(f"/api/groups/{gid}/messages",
                         json={"sender_id": "user", "sender_type": "human", "content": "@agy 第二轮"})
        assert r2.status_code == 200
        pending = [r for r in store.list_runs(gid) if r.status in ("queued", "running")]
        assert len(pending) == 2

        res = client.post(f"/api/groups/{gid}/cancel-active")
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True and body["count"] == 2
        assert set(body["requested_run_ids"]) == {r.id for r in pending}
        assert _wait_until(lambda: all(
            r.status == "cancelled" for r in store.list_runs(gid) if r.id in body["requested_run_ids"]))
        assert all(r.status == "cancelled" for r in store.list_runs(gid))
        time.sleep(0.2)
        assert spawns["n"] == 1  # queued run was cancelled before spawn
        # Nothing active: idempotent empty request, and group is NOT auto-paused.
        again = client.post(f"/api/groups/{gid}/cancel-active").json()
        assert again == {"ok": True, "requested_run_ids": [], "count": 0}
        assert client.get(f"/api/groups/{gid}").json()["paused"] is False


def test_deferred_batch_dispatch_union_mentions_idempotent_and_pause_block(tmp_path):
    replies = []

    async def ok(req: RunRequest) -> RunResult:
        replies.append(req.member_id)
        return RunResult(ok=True, text="收到", duration_ms=2)

    app = _make_app(tmp_path, {"_default": ok})
    with TestClient(app) as client:
        store = app.state.store
        gid = client.post("/api/groups", json={"name": "连发测试"}).json()["id"]
        texts = ["@agy 第一句", "第二句", "第三句", "第四句", "@codex 第五句"]
        ids = []
        for t in texts:
            r = client.post(f"/api/groups/{gid}/messages",
                            json={"sender_id": "user", "sender_type": "human", "content": t, "defer_dispatch": True})
            assert r.status_code == 200
            body = r.json()
            assert body["deferred"] is True and body["dispatched_runs"] == []
            ids.append(body["message"]["id"])
        assert store.list_runs(gid) == []
        assert client.get(f"/api/groups/{gid}/pending-dispatch").json() == {
            "message_ids": ids, "count": 5, "auto_count": 0, "wait_seconds": 10,
        }

        res = client.post(f"/api/groups/{gid}/dispatch-pending").json()
        assert res["ok"] is True and res["blocked_reason"] is None
        assert res["message_ids"] == ids and res["trigger_msg_id"] == ids[-1]
        assert {r["member_id"] for r in res["dispatched_runs"]} == {"agy", "codex"}
        assert _wait_until(lambda: len(replies) == 2)
        runs = store.list_runs(gid)
        assert len(runs) == 2
        # Stored trigger message mentions are NOT rewritten; the batch union lives in routing only.
        msgs = store.list_messages(gid)
        last = next(m for m in msgs if m.id == ids[-1])
        assert last.mentions == ["codex"]
        assert last.metadata.get("deferred_dispatch") is True
        assert isinstance(last.metadata.get("dispatched_at"), str)

        again = client.post(f"/api/groups/{gid}/dispatch-pending").json()
        assert again["message_ids"] == [] and again["trigger_msg_id"] is None and again["dispatched_runs"] == []
        assert len(store.list_runs(gid)) == 2
        assert client.get(f"/api/groups/{gid}/pending-dispatch").json()["count"] == 0

        # Manual pause blocks dispatch and does NOT consume the batch.
        client.patch(f"/api/groups/{gid}", json={"paused": True})
        for t in ("@agy 暂停1", "@codex 暂停2"):
            client.post(f"/api/groups/{gid}/messages",
                        json={"sender_id": "user", "sender_type": "human", "content": t, "defer_dispatch": True})
        blocked = client.post(f"/api/groups/{gid}/dispatch-pending").json()
        assert blocked["blocked_reason"] == "paused" and blocked["dispatched_runs"] == []
        assert len(blocked["message_ids"]) == 2
        assert client.get(f"/api/groups/{gid}/pending-dispatch").json()["count"] == 2
        assert len(store.list_runs(gid)) == 2

        client.patch(f"/api/groups/{gid}", json={"paused": False})
        resumed = client.post(f"/api/groups/{gid}/dispatch-pending").json()
        assert resumed["blocked_reason"] is None and len(resumed["message_ids"]) == 2
        assert {r["member_id"] for r in resumed["dispatched_runs"]} == {"agy", "codex"}

        # hop_limit pause is lifted atomically at dispatch time (human-message semantics).
        store.pause_group_for_hop_limit(gid, ids[-1])
        client.post(f"/api/groups/{gid}/messages",
                    json={"sender_id": "user", "sender_type": "human", "content": "@agy 限流后续", "defer_dispatch": True})
        # Deferred sends do not lift the pause themselves.
        assert client.get(f"/api/groups/{gid}").json()["pause_reason"] == "hop_limit"
        hopped = client.post(f"/api/groups/{gid}/dispatch-pending").json()
        assert hopped["blocked_reason"] is None and len(hopped["message_ids"]) == 1
        assert client.get(f"/api/groups/{gid}").json()["paused"] is False

        # Normal sends strip any spoofed deferred markers and dispatch immediately.
        spoof = client.post(f"/api/groups/{gid}/messages",
                            json={"sender_id": "user", "sender_type": "human", "content": "@agy 正常",
                                  "metadata": {"deferred_dispatch": True}}).json()
        assert "deferred" not in spoof and len(spoof["dispatched_runs"]) == 1
        assert client.get(f"/api/groups/{gid}/pending-dispatch").json()["count"] == 0


def test_runs_list_has_started_at_without_prompt_body(tmp_path):
    async def ok(req):
        return RunResult(ok=True, text="ok", duration_ms=3)

    app = _make_app(tmp_path, {"_default": ok})
    with TestClient(app) as client:
        store = app.state.store
        gid = client.post("/api/groups", json={"name": "列表契约"}).json()["id"]
        r = client.post(f"/api/groups/{gid}/messages",
                        json={"sender_id": "user", "sender_type": "human", "content": "@agy hi"})
        assert r.status_code == 200
        assert _wait_until(lambda: len(store.list_runs(gid)) == 1)
        row = client.get(f"/api/groups/{gid}/runs").json()[0]
        assert "started_at" in row and "prompt_text" not in row and "stdout_text" not in row
        detail = client.get(f"/api/runs/{row['id']}").json()
        assert "prompt_text" in detail


def test_kill_process_tree_hides_taskkill_window(monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))

    monkeypatch.setattr(base.subprocess, "run", fake_run)
    base.kill_process_tree(4242)
    assert calls and calls[0][0][:2] == ["taskkill", "/PID"]
    assert calls[0][1]["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
    base.kill_process_tree(0)
    assert len(calls) == 1


def test_p0_claim_pause_and_waiting_reply(tmp_path):
    async def ok(req):
        return RunResult(ok=True, text="ok", duration_ms=1)

    app = _make_app(tmp_path, {"_default": ok})
    with TestClient(app) as client:
        store = app.state.store
        gid = client.post("/api/groups", json={"name": "claim"}).json()["id"]
        url = "/api/groups/" + gid
        prev = store.append_message(group_id=gid, sender_id="agy", sender_type="agent",
                                    content="prev", hop=3, chain_id="old")
        store.pause_group_for_hop_limit(gid, prev.id)
        assert client.post(url + "/dispatch-pending").json()["message_ids"] == []
        assert store.get_group(gid).pause_reason == "hop_limit"
        msg = client.post(url + "/messages", json={"content": "@agy next", "defer_dispatch": True,
                          "metadata": {"dispatched_at": "spoof"}}).json()["message"]
        assert store.get_group(gid).relay_hop == 3
        client.patch(url, json={"paused": True})
        assert store.get_group(gid).pause_reason == "manual"
        store.set_group_goal(gid, "goal")
        store.update_goal_state(gid, goal_status="paused", paused=True)
        assert client.post(url + "/dispatch-pending").json()["blocked_reason"] == "paused"
        assert "dispatched_at" not in store.get_message(msg["id"]).metadata
        store.update_goal_state(gid, goal_status="waiting_user", paused=True)
        out = client.post(url + "/dispatch-pending").json()
        assert out["trigger_msg_id"] == msg["id"] and len(out["dispatched_runs"]) == 1
        assert store.get_group(gid).goal_status == "running"


def test_p0_ignore_success_after_cancel(tmp_path):
    import threading
    started = threading.Event()

    async def late(req):
        started.set()
        await req.cancel_event.wait()
        return RunResult(ok=True, text="@codex stale", duration_ms=1)

    app = _make_app(tmp_path, {"_default": late})
    with TestClient(app) as client:
        store = app.state.store
        gid = client.post("/api/groups", json={"name": "late"}).json()["id"]
        url = "/api/groups/" + gid
        client.post(url + "/messages", json={"content": "@agy test"})
        assert started.wait(3)
        assert client.post(url + "/cancel-active").json()["count"] == 1
        assert _wait_until(lambda: store.list_runs(gid)[0].status == "cancelled")
        assert len(store.list_runs(gid)) == 1
        assert not any(m.sender_type == "agent" for m in store.list_messages(gid))


def test_p0_claim_competing_sqlite_connections(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from agent_group.models import GroupCreate
    from agent_group.store import GroupStore

    stores = [GroupStore(tmp_path / "race.db") for _ in range(2)]
    try:
        gid = stores[0].create_group(GroupCreate(name="race")).id
        for i in range(5):
            stores[0].append_message(group_id=gid, sender_id="user", sender_type="human",
                                     content=str(i), chain_id=str(i), hop=0,
                                     metadata={"deferred_dispatch": True})
        gate = Barrier(2)

        def claim(store):
            gate.wait(timeout=3)
            messages, blocked = store.claim_deferred(gid)
            assert not blocked
            return len(messages)

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(claim, stores)) == [0, 5]
        assert not stores[0].list_pending_deferred(gid)
    finally:
        for store in stores:
            store.close()


def test_p0_cancel_queued_at_reply_commit(tmp_path):
    async def late(req):
        # Cancellation is ready on the event loop as the adapter returns success.
        asyncio.get_running_loop().call_soon(req.cancel_event.set)
        return RunResult(ok=True, text="@codex stale", session_id="obsolete", duration_ms=1)

    app = _make_app(tmp_path, {"_default": late})
    with TestClient(app) as client:
        store = app.state.store
        gid = client.post("/api/groups", json={"name": "commit"}).json()["id"]
        url = "/api/groups/" + gid
        out = client.post(url + "/messages", json={"content": "@agy test"}).json()
        rid = out["dispatched_runs"][0]["id"]
        assert _wait_until(lambda: store.get_run(rid).status in ("cancelled", "succeeded"))
        assert store.get_run(rid).status == "cancelled"
        assert not any(m.sender_type == "agent" for m in store.list_messages(gid))
        assert len(store.list_runs(gid)) == 1


def test_p0_preserve_relay_credit_while_paused(tmp_path):
    app = _make_app(tmp_path, {})
    with TestClient(app) as client:
        store = app.state.store
        gid = client.post("/api/groups", json={"name": "credit", "trigger_mode": "mention"}).json()["id"]
        url = "/api/groups/" + gid
        store.bump_relay_offset(gid, 6)
        client.patch(url, json={"paused": True})
        for reason in ("manual", "goal_paused"):
            if reason == "goal_paused":
                store.update_goal_state(gid, goal_status="paused", paused=True)
            assert client.post(url + "/messages", json={"content": "note"}).status_code == 200
            group = store.get_group(gid)
            assert group.pause_reason == reason and group.relay_hop_offset == 6
        store.update_goal_state(gid, goal_status="idle", paused=False)
        assert client.post(url + "/messages", json={"content": "new chain"}).status_code == 200
        assert store.get_group(gid).relay_hop_offset == 0
