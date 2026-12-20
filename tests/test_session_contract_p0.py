"""P0 session contracts; real scheduler, isolated database, no external CLI."""
import asyncio
import re

import pytest
from fastapi.testclient import TestClient

from agent_group.adapters.base import RunResult
from agent_group.api import create_app
from agent_group.config import AppSettings
from test_api_and_scheduler import FakeAdapter


@pytest.mark.parametrize("case", [59, 60, 61, 100, 101, 120, "reset", "stale_invalid",
                                 "window", "retry", "failed", "cancelled"])
def test_session_contract(tmp_path, case):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    tasks = []

    async def run(req):
        tasks.append(asyncio.current_task())
        calls.append((req.session_id, req.prompt, [a.id for a in req.attachments]))
        entered.set()
        await asyncio.wait_for(release.wait(), 5)
        if case in ("retry", "failed", "cancelled", "stale_invalid"):
            if len(calls) == 1 or case == "failed":
                return RunResult(ok=False, session_invalid=True, error_summary="session not found")
            if case == "cancelled":
                return RunResult(ok=False, cancelled=True)
        return RunResult(ok=True, text="answer", session_id=None if case == "window" else "new")

    async def join():
        await asyncio.wait_for(entered.wait(), 5)
        await asyncio.wait_for(asyncio.shield(tasks[0]), 5)

    app = create_app(AppSettings(data_dir=tmp_path / "data"),
                     adapters={"codex": FakeAdapter("codex", run)})
    with TestClient(app) as client:
        store = app.state.store
        gid = client.post("/api/groups", json={"name": "session-test"}).json()["id"]
        url = f"/api/groups/{gid}"

        def append(text):
            return store.append_message(group_id=gid, sender_id="user", sender_type="human",
                                        content=text, chain_id="test", hop=0, mentions=[])

        def read():
            return store.get_worker_session(gid, "codex")

        seed = append("seed")
        store.advance_cursor(gid, "codex", last_seen_msg_id=seed.id, native_session_id="old",
                             header_hash="h", ws_tree_hash="w")
        before = read()
        n = case if isinstance(case, int) else 1
        rows = [append(f"probe{i:03}") for i in range(n - 1)]
        files = []
        if case == "retry":
            files.append(client.post(url + "/files", files={"file": ("note.txt", b"abc", "text/plain")}).json()["id"])
        response = client.post(url + "/messages", json={
            "sender_id": "user", "sender_type": "human",
            "content": f"@codex probe{n-1:03}", "attachment_ids": files})
        response.raise_for_status()
        try:
            client.portal.call(asyncio.wait_for, entered.wait(), 5)
            if case in ("reset", "stale_invalid"):
                client.post(url + "/members/codex/reset-session").raise_for_status()
                reset = read()
        finally:
            client.portal.call(release.set)
        client.portal.call(join)
        after = read()
        assert calls[0][0] == "old"
        if case in ("reset", "stale_invalid"):
            assert len(calls) == 1
            assert after is not None and after.native_session_id is None and after.last_seen_msg_id == 0
            assert after == reset and after.session_epoch == before.session_epoch + 1
            assert after.header_hash is None and after.ws_tree_hash is None
            return
        if case in ("retry", "failed", "cancelled"):
            meta = store.list_runs(gid)[0].prompt_meta
            assert meta["session_fallback"] and meta["initial_truncated"] is False
            assert meta["builder"]["kept_chars"] == len(calls[1][1])
            assert [c[0] for c in calls] == ["old", None]
            if case != "retry":
                assert after is not None and after.last_seen_msg_id == seed.id
                return
        messages = store.list_messages(gid, limit=200)
        trigger = next(m for m in messages if m.content == f"@codex probe{n-1:03}")
        reply = next(m for m in messages if m.sender_id == "codex")
        assert after.last_seen_msg_id == trigger.id
        if case == "window":
            assert after.context_mode == "window" and after.native_session_id is None
            assert after.header_hash is None and after.ws_tree_hash is None
        elif case == "retry":
            assert calls[0][2] == calls[1][2] == files
            assert after.native_session_id == "new"
            fallback = reply.metadata["session_fallback"]
            assert fallback["reason"] and fallback["retried"] and fallback["ok"]
        else:
            start = n - 60 if n > 100 else 0
            assert re.findall(r"probe(\d{3})", calls[0][1]) == [f"{i:03}" for i in range(start, n)]
            gap = reply.metadata.get("context_gap")
            if start:
                assert gap and (gap["from_id"], gap["to_id"], gap["dropped"]) == (rows[0].id, rows[start-1].id, start)
                assert str(start) in calls[0][1]
            else:
                assert not gap

