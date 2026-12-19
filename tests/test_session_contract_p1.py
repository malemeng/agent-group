"""Session binding, visible history and API contracts (offline)."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from agent_group.api import create_app
from agent_group.adapters.base import RunResult
from agent_group.adapters.dsh import DshAdapter
from agent_group.config import AppSettings
from test_api_and_scheduler import FakeAdapter


@pytest.fixture
def room(tmp_path):
    calls = []
    tasks = asyncio.Queue()

    async def run(req):
        calls.append((req.session_id, req.model, req.prompt))
        tasks.put_nowait(asyncio.current_task())
        return RunResult(ok=True, text="answer", session_id=f"sid{len(calls)}")

    async def join():
        task = await asyncio.wait_for(tasks.get(), 5)
        await asyncio.wait_for(asyncio.shield(task), 5)

    adapters = {key: FakeAdapter(key, run) for key in ("codex", "dsh")}
    adapters["dsh"].supports_model_switch = DshAdapter.supports_model_switch
    app = create_app(AppSettings(data_dir=tmp_path / "data"), adapters=adapters)
    with TestClient(app) as client:
        store = app.state.store
        gid = client.post("/api/groups", json={"name": "P1"}).json()["id"]
        url = f"/api/groups/{gid}"

        def add(text, group=gid):
            return store.append_message(group_id=group, sender_id="user", sender_type="human",
                                        content=text, chain_id="seed", hop=0, mentions=[])

        def send(mid="codex"):
            client.post(url + "/messages", json={"content": f"@{mid} trigger",
                        "sender_id": "user", "sender_type": "human"}).raise_for_status()
            client.portal.call(join)
            return next(m for m in reversed(store.list_messages(gid)) if m.sender_id == mid)

        seed = add("seed")
        yield SimpleNamespace(client=client, store=store, gid=gid, url=url, add=add,
                              send=send, seed=seed.id, calls=calls, bus=app.state.bus)


@pytest.mark.parametrize("change", ["model", "workspace", "harness", "hot"])
def test_binding(room, change):
    r = room
    mid = "dsh" if change == "hot" else "codex"
    r.client.patch(r.url + "/members/" + mid, json={"model_override": "next-model"}).raise_for_status()
    r.store.advance_cursor(r.gid, mid, last_seen_msg_id=r.seed, native_session_id="old",
                           harness="dsh" if change == "harness" else mid,
                           workspace_path="prior" if change == "workspace" else "",
                           last_model="old-model" if change in ("model", "hot") else "next-model")
    first = r.send(mid)
    assert r.calls[0][:2] == ("old" if change == "hot" else None, "next-model")
    reason = first.metadata.get("session_rebuild_reason")
    if change == "hot":
        assert not reason
    else:
        assert reason.startswith(change + "_changed")
    second = r.send(mid)
    assert len(r.calls) == 2 and r.calls[1][0] == "sid1"
    assert not second.metadata.get("session_rebuild_reason")
    row = r.store.get_worker_session(r.gid, mid)
    assert (row.harness, row.last_model, row.turn_count) == (mid, "next-model", 2)


@pytest.mark.parametrize("n", [60, 100, 101])
def test_visible_history(room, n):
    r = room
    other = r.client.post("/api/groups", json={"name": "other"}).json()["id"]
    r.store.advance_cursor(r.gid, "codex", last_seen_msg_id=r.seed, native_session_id="old")
    r.add("foreign", other)
    rows = []
    for i in range(n - 1):
        if i == 41 or (n <= 100 and i == 10):
            r.store.soft_delete_message(r.add("removed").id)
        rows.append(r.add(f"item-{i:03}"))
    reply = r.send()
    prompt = r.calls[0][2]
    assert "@codex trigger" in prompt
    assert "removed" not in prompt and "foreign" not in prompt
    if n <= 100:
        assert all(m.content in prompt for m in rows)
    else:
        gap = reply.metadata["context_gap"]
        assert gap["dropped"] == 41
        assert (gap["from_id"], gap["to_id"]) == (rows[0].id, rows[40].id)


@pytest.mark.parametrize("mid,query,advance", [
    ("codex", "", False), ("codex", "?advance_session=true", True),
    ("codex", "?advance_session=true&mark_read=false", False), ("qoder", "", True)])
def test_inbox(room, mid, query, advance):
    r = room
    r.store.advance_cursor(r.gid, mid, last_seen_msg_id=r.seed, native_session_id="old")
    msg = r.add("unread")
    data = r.client.get(r.url + "/members/" + mid + "/inbox" + query).json()
    assert [m["id"] for m in data["messages"]] == [msg.id]
    row = r.store.get_worker_session(r.gid, mid)
    assert row.last_seen_msg_id == (msg.id if advance else r.seed)
    if mid == "codex":
        assert row.native_session_id == "old" and row.context_mode == "resume"


def test_reset_events(room, monkeypatch):
    r = room
    publish = AsyncMock(wraps=r.bus.publish)
    monkeypatch.setattr(r.bus, "publish", publish)
    for url in (r.url + "/members/missing", "/api/groups/missing/members/codex"):
        assert r.client.post(url + "/reset-session").status_code == 404
    publish.assert_not_awaited()
    url = r.url + "/members/codex"
    for epoch in (1, 2):
        assert r.client.post(url + "/reset-session").json()["session_epoch"] == epoch
        row = r.client.get(url + "/session").json()
        assert row["session_epoch"] == epoch and row["last_seen_msg_id"] == 0
        events = [c for c in publish.await_args_list if c.args[0] == "session_updated"]
        assert len(events) == epoch
        assert events[-1].args[1] == row and events[-1].kwargs["group_id"] == r.gid
