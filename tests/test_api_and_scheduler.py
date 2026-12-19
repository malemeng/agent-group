from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from agent_group.adapters.base import HarnessAdapter, RunRequest, RunResult
from agent_group.adapters.codex import parse_codex_jsonl
from agent_group.adapters.dsh import parse_dsh_jsonl
from agent_group.api import create_app
from agent_group.config import AppSettings
from agent_group.models import AdapterHealth, GroupCreate, GroupMemberOverrideUpdate, MemberUpdate
from agent_group.store import GroupStore


class FakeAdapter(HarnessAdapter):
    def __init__(self, harness: str, handler):
        self.harness = harness
        self.supports_native_images = harness == "codex"
        self.supports_session_resume = True
        self._handler = handler

    async def probe(self) -> AdapterHealth:
        return AdapterHealth(harness=self.harness, available=True, detail="fake")

    async def run(self, req: RunRequest) -> RunResult:
        return await self._handler(req)


def test_parsers_match_verified_cli_outputs():
    dsh_raw = "\n".join([
        '{"type":"session","sessionId":"session-abc","cwd":"F:\\\\dev"}',
        '{"type":"text","text":"OK"}',
        '{"type":"status","phase":"step_end","usage":{"inputTokens":12,"outputTokens":2}}',
        '{"type":"final","text":"OK"}',
    ])
    reply, sid, inp, out = parse_dsh_jsonl(dsh_raw)
    assert reply == "OK" and sid == "session-abc" and inp == 12 and out == 2

    codex_raw = "\n".join([
        '{"type":"thread.started","thread_id":"thr-123"}',
        '{"type":"item.completed","item":{"id":"i1","type":"agent_message","text":"CODEX_OK"}}',
        '{"type":"turn.completed","usage":{"input_tokens":50,"output_tokens":5}}',
    ])
    reply, tid, inp, out = parse_codex_jsonl(codex_raw)
    assert reply == "CODEX_OK" and tid == "thr-123" and inp == 50 and out == 5


def test_store_fts_overrides_export_import(tmp_path: Path):
    store = GroupStore(tmp_path / "group.db")
    store.seed_members([
        {"id": "agy", "display_name": "Gemini", "harness": "agy", "model": "m-global"},
        {"id": "dsh", "display_name": "DeepSeek", "harness": "dsh"},
    ])
    g = store.create_group(GroupCreate(name="测试群", announcement="公告", rp_mode="rich"))
    m = store.append_message(
        group_id=g.id, sender_id="user", sender_type="human",
        content="讨论蓝色大肥鱼和白龙娘的协作方案", chain_id="c1", hop=0, mentions=["dsh"],
    )
    hits = store.search_messages(g.id, "蓝色大肥鱼")
    assert len(hits) == 1 and hits[0].id == m.id

    store.update_group_member_override(g.id, "agy", GroupMemberOverrideUpdate(model_override="m-group", title_override="星光猫"))
    v = store.get_member_view(g.id, "agy")
    assert v and v.effective_model == "m-group" and v.effective_group_title == "星光猫"

    store.update_member("agy", MemberUpdate(model="m-new-global"))
    bundle = store.export_group_bundle(g.id)
    assert bundle is not None
    imported = store.import_group_bundle(bundle)
    assert imported.rp_mode == "rich"
    imp_msgs = store.list_messages(imported.id)
    assert len(imp_msgs) == 1 and "蓝色大肥鱼" in imp_msgs[0].content
    store.close()


def test_scheduler_isolation_hop_limit_and_api(tmp_path: Path):
    calls: list[tuple[str, str | None]] = []

    async def ok_agy(req: RunRequest) -> RunResult:
        calls.append(("agy", req.model))
        await asyncio.sleep(0.02)
        return RunResult(ok=True, text="收到！继续让 @dsh 补充", session_id="agy-s1", duration_ms=20)

    async def fail_dsh(req: RunRequest) -> RunResult:
        calls.append(("dsh", req.model))
        return RunResult(ok=False, error_summary="模拟超时", timed_out=True, duration_ms=30)

    async def ok_codex(req: RunRequest) -> RunResult:
        calls.append(("codex", req.model))
        return RunResult(ok=True, text="白龙娘确认无误。", session_id="cx-s1", duration_ms=15)

    settings = AppSettings(data_dir=tmp_path / "data")
    adapters = {
        "agy": FakeAdapter("agy", ok_agy),
        "dsh": FakeAdapter("dsh", fail_dsh),
        "codex": FakeAdapter("codex", ok_codex),
        "qoder_cli": FakeAdapter("qoder_cli", ok_codex),
    }
    app = create_app(settings, adapters=adapters)
    with TestClient(app) as client:
        g = client.post("/api/groups", json={"name": "隔离测试", "max_relay_hops": 2, "rp_mode": "light"}).json()
        gid = g["id"]

        # Set per-group model override on codex
        r_ov = client.patch(f"/api/groups/{gid}/members/codex", json={"model_override": "gpt-6.3-astra"})
        assert r_ov.status_code == 200 and r_ov.json()["effective_model"] == "gpt-6.3-astra"

        # Upload a file
        up = client.post(f"/api/groups/{gid}/files", files={"file": ("hello.txt", "你好世界".encode("gbk"), "text/plain")})
        assert up.status_code == 200
        att_id = up.json()["id"]

        # Post message mentioning agy & codex; agy relays to dsh which fails in isolation
        r_msg = client.post(
            f"/api/groups/{gid}/messages",
            json={"sender_id": "user", "sender_type": "human", "content": "@agy @codex 看附件", "attachment_ids": [att_id]},
        )
        assert r_msg.status_code == 200

        # Wait briefly for background tasks
        import time
        deadline = time.time() + 3.0
        while time.time() < deadline:
            msgs = client.get(f"/api/groups/{gid}/messages").json()
            if any(m["sender_id"] == "codex" for m in msgs) and any(m["msg_type"] == "error" for m in msgs):
                break
            time.sleep(0.05)

        msgs = client.get(f"/api/groups/{gid}/messages").json()
        assert any(m["sender_id"] == "codex" and "白龙娘" in m["content"] for m in msgs)
        assert any(m["msg_type"] == "error" and m["sender_id"] == "dsh" for m in msgs)
        assert ("codex", "gpt-6.3-astra") in calls

        # Export MD / JSON / HTML
        for fmt in ("md", "json", "html"):
            exp = client.get(f"/api/groups/{gid}/export?format={fmt}")
            assert exp.status_code == 200 and len(exp.text) > 50

        # Message edit, pin, recall
        first_id = msgs[0]["id"]
        assert client.patch(f"/api/messages/{first_id}", json={"content": "已修改消息"}).json()["content"] == "已修改消息"
        assert client.post(f"/api/messages/{first_id}/pin", json={"pinned": True}).json()["pinned"] is True
        assert client.delete(f"/api/messages/{first_id}").json()["deleted"] is True

        # MCP inbox read simulation for qoder
        client.post(f"/api/groups/{gid}/members/join", json={"member_id": "qoder", "display_name": "Qoder娘"})
        inbox = client.get(f"/api/groups/{gid}/members/qoder/inbox").json()
        assert len(inbox["messages"]) >= 1
