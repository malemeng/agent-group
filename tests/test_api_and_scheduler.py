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
        from agent_group.adapters.base import cap_prompt_for_windows_argv

        assert app.state.store.get_run(req.run_id).prompt_meta["stage"] == "built"
        cap_prompt_for_windows_argv(req.prompt, lambda x: ["cli", x], budget_report=req.budget_report)
        req.on_argv_built()
        assert app.state.store.get_run(req.run_id).prompt_meta["stage"] == "argv_built"
        req.on_pid(123)
        req.on_pid(124)
        req.on_argv_built()
        assert app.state.store.get_run(req.run_id).prompt_meta["stage"] == "started"
        calls.append(("agy", req.model))
        await asyncio.sleep(0.02)
        return RunResult(ok=True, text="收到！继续让 @dsh 补充", session_id="agy-s1", duration_ms=20)

    async def fail_dsh(req: RunRequest) -> RunResult:
        calls.append(("dsh", req.model))
        return RunResult(ok=False, error_summary="模拟超时", timed_out=True, duration_ms=30)

    async def ok_codex(req: RunRequest) -> RunResult:
        req.on_pid(125)
        meta = app.state.store.get_run(req.run_id).prompt_meta
        assert meta["layers"] == ["builder"] and meta["argv"] is None
        assert meta["final_kept_msg_ids"] == meta["builder"]["kept_msg_ids"]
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
        dispatched = r_msg.json()["dispatched_runs"]
        assert dispatched and all(set(r) == SUMMARY for r in dispatched)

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


SUMMARY = {"id", "group_id", "member_id", "trigger_msg_id", "chain_id", "hop", "status", "prompt_meta"}


def test_prompt_meta_contract(tmp_path):
    import pytest
    from agent_group.prompt_meta import PromptMeta
    from agent_group.prompt_builder import _render_budgeted_prompt

    app = create_app(AppSettings(data_dir=tmp_path / "data", web_dir=tmp_path / "web"))
    store = app.state.store
    gid = store.list_groups()[0].id
    client = TestClient(app)
    try:
        run = store.create_run(group_id=gid, member_id="one", trigger_msg_id=None, chain_id="c", hop=1)
        with store._tx() as conn:
            conn.execute("ALTER TABLE runs DROP COLUMN prompt_meta_json")
            store._migrate_schema()
            store._migrate_schema()
        assert store.get_run(run.id).prompt_meta is None
        report = {}
        _render_budgeted_prompt("secret-body", [], 1, report)
        b = report["builder"]
        assert b["over_budget"] and not b["truncated"]
        b.update(kept_msg_ids=[1, 2, 3], secret="secret-body")
        for key, invalid in (("raw_chars", True), ("kept_msg_ids", [False]), ("truncated", 1)):
            with pytest.raises(ValueError):
                PromptMeta.project({"builder": {**b, key: invalid}}, "built")
        built = PromptMeta.project(report, "built")
        assert built.initial_truncated is None
        report["argv"] = dict(limit_utf16=30, truncated=True, raw_prompt_chars=35, kept_prompt_chars=20,
                              kept_argv_utf16=28, omitted_chars=15, omitted_msg_ids=[1], partial_msg_id=2,
                              marker_inserted=True, body="secret-body")
        meta = PromptMeta.project(report, "started", True)
        assert meta.final_kept_msg_ids == [3] and meta.session_fallback and meta.initial_truncated
        store.update_run(run.id, status="running", prompt_text="secret-body", stdout_text="out", stderr_text="err")
        assert store.record_prompt_meta(run.id, meta, 20)
        assert not store.record_prompt_meta(run.id, built)
        for status in ("timeout", "succeeded", "failed", "cancelled"):
            store.update_run(run.id, status=status)
            assert not store.record_prompt_meta(run.id, meta, 99)
            assert store.get_run(run.id).pid == 20
        rows = client.get(f"/api/groups/{gid}/runs").json()
        assert set(rows[0]) == SUMMARY | {"duration_ms", "created_at", "started_at", "input_tokens", "output_tokens",
                                         "cache_read_tokens", "model_used"}
        for key in ("secret-body", "budget_met", "prompt_len", "head_end", "tail_start", "message_spans"):
            assert key not in str(rows)
        for full in (client.get(f"/api/runs/{run.id}").json(), store.export_group_bundle(gid)["runs"][0]):
            assert full["prompt_meta"] == rows[0]["prompt_meta"] == meta.model_dump()
            assert (full["prompt_text"], full["stdout_text"], full["stderr_text"]) == ("secret-body", "out", "err")
    finally:
        client.close()
        store.close()
