"""Frozen acceptance #166-171: offline scheduler and real store."""
import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from agent_group.api import create_app
from agent_group.config import AppSettings
from agent_group.adapters.base import RunResult
from test_api_and_scheduler import FakeAdapter


@pytest.mark.parametrize("case", ["fallback", "late", "clear", "window"])
def test_frozen(tmp_path, monkeypatch, case):
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()
    tasks = []

    async def run(req):
        calls.append((req.prompt, [a.id for a in req.attachments]))
        tasks.append(asyncio.current_task())
        if case in ("fallback", "clear") and len(calls) == 1:
            return RunResult(ok=False, session_invalid=True, error_summary="expired")
        entered.set()
        await asyncio.wait_for(release.wait(), 5)
        if case == "clear":
            return RunResult(ok=False, error_summary="retry failed")
        return RunResult(ok=True, text="answer", session_id=None if case == "window" else "new")

    async def join():
        await asyncio.wait_for(asyncio.shield(tasks[0]), 5)

    app = create_app(AppSettings(data_dir=tmp_path / "data"),
                     adapters={"codex": FakeAdapter("codex", run)})
    with TestClient(app) as c:
        s = app.state.store
        gid = c.post("/api/groups", json={"name": "frozen", "workspace_path": str(tmp_path)}).json()["id"]
        url = f"/api/groups/{gid}"
        member = url + "/members/codex"
        c.patch(member, json={"model_override": "current"}).raise_for_status()
        publish = AsyncMock(wraps=app.state.bus.publish)
        monkeypatch.setattr(app.state.bus, "publish", publish)

        def add(text, files=None):
            return s.append_message(group_id=gid, sender_id="user", sender_type="human",
                                    content=text, chain_id="t", hop=0, mentions=[], attachment_ids=files)

        seed = add("seed")
        s.advance_cursor(gid, "codex", last_seen_msg_id=seed.id, native_session_id="old")
        if case == "fallback":
            files = [c.post(url + "/files", files={"file": (f"f{i}.txt", b"abc", "text/plain")}).json()["id"]
                     for i in range(2)]
            for i in range(119):
                add(f"item{i:03}", {80: files[:1], 110: files[1:]}.get(i))
        c.post(url + "/messages", json={"content": "@codex trigger", "sender_id": "user",
                                        "sender_type": "human"}).raise_for_status()
        try:
            c.portal.call(asyncio.wait_for, entered.wait(), 5)
            if case in ("late", "clear"):
                c.post(member + "/reset-session").raise_for_status()
                reset = s.get_worker_session(gid, "codex")
                publish.reset_mock()
        finally:
            c.portal.call(release.set)
        c.portal.call(join)
        row = s.get_worker_session(gid, "codex")
        if case == "fallback":
            assert len(calls) == 2 and calls[0][1] == files and calls[1][1] == files[1:]
            prompt = calls[1][0]
            assert "item099" not in prompt and "item100" in prompt
            assert "\u6d88\u606f\u7f3a\u53e3\u63d0\u793a" in prompt and "100 \u6761" in prompt
        elif case == "window":
            assert row.context_mode == "window"
            assert (row.harness, row.last_model, row.workspace_path) == ("codex", "current", str(tmp_path))
        else:
            assert row == reset and len(calls) == (2 if case == "clear" else 1)
            events = sum(c.args[0] == "session_updated" for c in publish.await_args_list)
            stale = (next(m for m in s.list_messages(gid) if m.sender_id == "codex")
                     .metadata.get("session_stale") if case == "late" else None)
            assert (events, stale) == (0, True if case == "late" else None)
