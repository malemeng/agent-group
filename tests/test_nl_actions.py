"""Tests for Natural-Language Action Engine (actions.py, prompt_builder.py, scheduler.py)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from agent_group.actions import (
    ACTION_TAG_RE,
    execute_actions,
    extract_actions,
    is_human_confirmation,
)
from agent_group.adapters.base import HarnessAdapter, RunRequest, RunResult
from agent_group.bus import EventBus
from agent_group.config import AppSettings
from agent_group.models import (
    AdapterHealth,
    Attachment,
    GroupCreate,
    MemberCreate,
)
from agent_group.prompt_builder import _build_system_header, compute_header_hash
from agent_group.scheduler import GroupScheduler
from agent_group.store import GroupStore, utc_now


class ScriptedAdapter(HarnessAdapter):
    """Fake adapter returning scripted replies keyed by member_id (queue or callable)."""

    harness = "fake"
    supports_session_resume = False

    def __init__(self, name: str, handler):
        self.harness = name
        self.handler = handler
        self.calls: list[RunRequest] = []

    async def probe(self) -> AdapterHealth:
        return AdapterHealth(harness=self.harness, available=True, version="test")

    async def run(self, req: RunRequest) -> RunResult:
        self.calls.append(req)
        text = self.handler(req)
        return RunResult(ok=True, text=text, stdout_text=text, duration_ms=5)


def _make_env(tmp_path: Path, handler=None):
    settings = AppSettings(data_dir=tmp_path / "data")
    settings.ensure_dirs()
    store = GroupStore(settings.db_path)
    bus = EventBus()

    default_handler = handler or (lambda req: f"reply from {req.member_id}")
    adapters = {
        "agy": ScriptedAdapter("agy", default_handler),
        "dsh": ScriptedAdapter("dsh", default_handler),
        "codex": ScriptedAdapter("codex", default_handler),
        "qoder_cli": ScriptedAdapter("qoder_cli", default_handler),
        "openai_compat": ScriptedAdapter("openai_compat", default_handler),
    }

    store.seed_members(
        [
            {"id": "agy", "display_name": "白龙", "harness": "agy", "adapter_type": "cli_worker"},
            {"id": "dsh", "display_name": "大肥鱼", "harness": "dsh", "adapter_type": "cli_worker"},
            {"id": "codex", "display_name": "科德", "harness": "codex", "adapter_type": "cli_worker"},
        ]
    )
    group = store.create_group(
        GroupCreate(
            name="测试主群",
            admin_member_id="agy",
            member_ids=["agy", "dsh", "codex"],
        ),
        group_id="grp-main",
    )
    scheduler = GroupScheduler(settings, store, bus, adapters=adapters)
    return settings, store, bus, scheduler, group, adapters


async def _collect_events(bus: EventBus, fn) -> list[tuple[str, dict[str, Any], str | None]]:
    events: list[tuple[str, dict[str, Any], str | None]] = []
    ready = asyncio.Event()
    stop = asyncio.Event()

    async def _sub():
        ready.set()
        async for evt in bus.subscribe():
            events.append((evt.event, evt.data, evt.group_id))
            if stop.is_set():
                break

    task = asyncio.create_task(_sub())
    await ready.wait()
    await asyncio.sleep(0)
    try:
        await fn()
        await asyncio.sleep(0.05)
    finally:
        stop.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    return events


async def _wait_idle(scheduler: GroupScheduler, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if not scheduler._active_runs and not scheduler._bg_tasks:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("Scheduler did not become idle in time")


# ── extract_actions & is_human_confirmation ──────────────────────────────────


def test_extract_actions_valid_multiple_malformed():
    assert ACTION_TAG_RE is not None
    # No tags
    text, acts = extract_actions("普通闲聊消息")
    assert text == "普通闲聊消息"
    assert acts == []

    # Single valid tag
    raw = '好的，我帮你改模型。\n[[ACTION: {"op": "set_member_model", "member_id": "codex", "model": "gpt-6.3-astra"}]]'
    cleaned, acts = extract_actions(raw)
    assert cleaned == "好的，我帮你改模型。"
    assert acts == [{"op": "set_member_model", "member_id": "codex", "model": "gpt-6.3-astra"}]

    # Multiple tags + multiline + nested array + malformed ignored
    raw_multi = (
        '处理中：\n'
        '[[ACTION: {"op": "update_group", "rp_mode": "rich", "announcement": "新公告"}]]\n'
        '[[ACTION: {not valid json}]]\n'
        '[[ACTION: [1, 2, 3]]]\n'
        '[[ACTION: ]]\n'
        '[[ACTION: {\n  "op": "start_roundtable",\n  "member_ids": ["agy", "dsh"],\n  "rounds": 2\n}]]\n'
        '已完成。'
    )
    cleaned, acts = extract_actions(raw_multi)
    assert "[[ACTION:" not in cleaned
    assert "处理中：" in cleaned and "已完成。" in cleaned
    assert len(acts) == 2
    assert acts[0]["op"] == "update_group"
    assert acts[1] == {"op": "start_roundtable", "member_ids": ["agy", "dsh"], "rounds": 2}


def test_is_human_confirmation():
    for yes in (
        "确认",
        "确定",
        "是的",
        "可以",
        "好",
        "好的",
        "同意",
        "执行",
        "继续",
        "删吧",
        "切吧",
        "yes",
        "ok",
        "confirm",
        "go ahead",
        "@agy 确认",
        "确认！",
        "好的，执行吧",
        "yes, go ahead",
        "没问题",
    ):
        assert is_human_confirmation(yes) is True, f"Expected True for {yes!r}"

    for no in (
        "",
        "你好",
        "不好",
        "好像不对",
        "不确认",
        "别删",
        "先别切换",
        "取消",
        "算了",
        "可以吗？",
        "确定吗",
        "no",
        "no, cancel",
        "cancel",
        "don't do it",
        "今天天气很好",
        "帮我删除这个群",
        "把模型切成 gpt-6",
    ):
        assert is_human_confirmation(no) is False, f"Expected False for {no!r}"


# ── prompt_builder ───────────────────────────────────────────────────────────


def test_prompt_builder_nl_actions_protocol_and_hash(tmp_path: Path):
    _, store, _, _, group, _ = _make_env(tmp_path)
    try:
        members = store.list_group_members(group.id)
        admin_view = next(m for m in members if m.id == "agy")
        worker_view = next(m for m in members if m.id == "dsh")

        admin_hdr = _build_system_header(group, admin_view, members, is_admin=True)
        worker_hdr = _build_system_header(group, worker_view, members, is_admin=False)

        assert "nl_actions_v1" in admin_hdr
        assert "[[ACTION:" in admin_hdr
        assert "delete_group" in admin_hdr
        assert "confirmed" in admin_hdr
        assert "nl_actions_v1" not in worker_hdr
        assert "[[ACTION:" not in worker_hdr

        h_admin = compute_header_hash(group, admin_view, members, is_admin=True)
        h_worker = compute_header_hash(group, admin_view, members, is_admin=False)
        assert h_admin != h_worker
    finally:
        store.close()


# ── Direct execute_actions tests ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_execute_actions_group_members_contacts_search(tmp_path: Path):
    _, store, bus, scheduler, group, _ = _make_env(tmp_path)
    try:
        # Seed a searchable message
        store.append_message(
            group_id=group.id,
            sender_id="dsh",
            sender_type="agent",
            msg_type="chat",
            content="关于缓存命中率优化方案讨论",
            chain_id="seed-1",
            hop=0,
        )

        async def _run_batch():
            # 1. set_member_model (group & global)
            res = await execute_actions(
                scheduler,
                group.id,
                [
                    {"op": "set_member_model", "member_id": "@codex", "model": "gpt-6.3-astra", "scope": "group"},
                    {"op": "set_member_model", "member_id": "dsh", "model": "ds-pro", "scope": "global"},
                ],
                admin_member_id="agy",
            )
            assert all(r["ok"] for r in res)
            assert "本群" in res[0]["summary"]
            assert "全局" in res[1]["summary"]
            assert store.get_member_view(group.id, "codex").model_override == "gpt-6.3-astra"
            assert store.get_member("dsh").model == "ds-pro"

            # 2. update_group (valid + blocked access_mode sneak)
            res = await execute_actions(
                scheduler,
                group.id,
                [
                    {"op": "update_group", "rp_mode": "rich", "announcement": "本周冲刺", "trigger_mode": "mention", "max_relay_hops": 10},
                    {"op": "update_group", "access_mode": "full_access"},
                ],
                admin_member_id="agy",
            )
            assert res[0]["ok"] is True
            assert res[1]["ok"] is False
            g = store.get_group(group.id)
            assert g.rp_mode == "rich"
            assert g.announcement == "本周冲刺"
            assert g.trigger_mode == "mention"
            assert g.max_relay_hops == 10
            assert g.access_mode == "readonly"

            # 3. create_member, clone_member, add/remove_member_to_group, title/role/reset
            res = await execute_actions(
                scheduler,
                group.id,
                [
                    {
                        "op": "create_member",
                        "id": "luna",
                        "display_name": "露娜",
                        "harness": "openai_compat",
                        "model": "gpt-5",
                        "group_title": "秘书",
                        "api_base": "https://example.com/v1",
                        "api_key_env": "MY_KEY",
                    },
                    {
                        "op": "clone_member",
                        "source_id": "luna",
                        "new_id": "luna2",
                        "display_name": "露娜二号",
                        "model": "gpt-5-mini",
                    },
                    {"op": "add_member_to_group", "member_id": "luna"},
                    {"op": "set_member_title", "member_id": "luna", "title": "首席秘书"},
                    {"op": "set_member_role", "member_id": "luna", "role_prompt": "负责整理纪要"},
                    {"op": "reset_member_session", "member_id": "luna"},
                    {"op": "remove_member_from_group", "member_id": "luna"},
                ],
                admin_member_id="agy",
            )
            assert all(r["ok"] for r in res), res
            assert store.get_member("luna") is not None
            assert store.get_member("luna2").model == "gpt-5-mini"
            assert store.get_member_view(group.id, "luna") is None

            # 4. search_messages & pause_relay / continue_relay / set_admin
            res = await execute_actions(
                scheduler,
                group.id,
                [
                    {"op": "search_messages", "query": "缓存命中率"},
                    {"op": "pause_relay", "paused": True},
                    {"op": "pause_relay", "paused": "yes"},  # strict bool rejects string
                    {"op": "continue_relay", "add_hops": 4},
                    {"op": "set_admin", "member_id": "dsh", "admin_mode": "light"},
                ],
                admin_member_id="agy",
            )
            assert res[0]["ok"] is True and res[0]["count"] >= 1
            assert "缓存命中率" in res[0]["summary"]
            assert res[1]["ok"] is True
            assert res[2]["ok"] is False
            assert res[3]["ok"] is True
            assert res[4]["ok"] is True
            g = store.get_group(group.id)
            assert g.paused is False
            assert g.relay_hop_offset == 4
            assert g.admin_member_id == "dsh"
            assert g.admin_mode == "light"

        events = await _collect_events(bus, _run_batch)
        event_names = {e[0] for e in events}
        assert "group_updated" in event_names
        assert "member_updated" in event_names
        assert "member_created" in event_names
        assert "message" in event_names
    finally:
        store.close()


@pytest.mark.asyncio
async def test_execute_actions_goal_lifecycle(tmp_path: Path):
    _, store, _, scheduler, group, _ = _make_env(tmp_path)
    try:
        r1 = await execute_actions(
            scheduler,
            group.id,
            [{"op": "goal_start", "goal": "完成 NL Actions", "max_rounds": 12}],
            admin_member_id="agy",
        )
        assert r1[0]["ok"] is True
        g = store.get_group(group.id)
        assert g.active_goal == "完成 NL Actions"
        assert g.goal_status == "running"
        assert g.goal_max_rounds == 12
        await _wait_idle(scheduler)

        r2 = await execute_actions(scheduler, group.id, [{"op": "goal_pause"}], admin_member_id="agy")
        assert r2[0]["ok"] is True
        assert store.get_group(group.id).goal_status == "paused"

        r3 = await execute_actions(scheduler, group.id, [{"op": "goal_resume"}], admin_member_id="agy")
        assert r3[0]["ok"] is True
        assert store.get_group(group.id).goal_status == "running"
        await _wait_idle(scheduler)

        r4 = await execute_actions(scheduler, group.id, [{"op": "goal_extend", "add_rounds": 10}], admin_member_id="agy")
        assert r4[0]["ok"] is True
        assert store.get_group(group.id).goal_max_rounds == 22
        await _wait_idle(scheduler)

        r5 = await execute_actions(scheduler, group.id, [{"op": "goal_done"}], admin_member_id="agy")
        assert r5[0]["ok"] is True
        assert store.get_group(group.id).goal_status == "done"

        r6 = await execute_actions(scheduler, group.id, [{"op": "goal_clear"}], admin_member_id="agy")
        assert r6[0]["ok"] is True
        assert store.get_group(group.id).active_goal is None
        assert store.get_group(group.id).goal_status == "idle"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_high_risk_confirmation_guard(tmp_path: Path):
    _, store, bus, scheduler, group, _ = _make_env(tmp_path)
    try:
        other_group = store.create_group(GroupCreate(name="待删群"), group_id="grp-del")
        temp_member = store.create_member(MemberCreate(id="temp", display_name="临时工", harness="codex"))
        att = Attachment(
            id="att-1",
            group_id=group.id,
            original_name="secret.txt",
            storage_path=str(tmp_path / "secret.txt"),
            created_at=utc_now(),
        )
        store.create_attachment(att)

        # 1. Blocked when confirmed flag missing (even if human says 确认)
        res = await execute_actions(
            scheduler,
            group.id,
            [
                {"op": "set_access_mode", "access_mode": "full_access"},
                {"op": "delete_file", "attachment_id": "att-1"},
                {"op": "delete_member", "member_id": "temp"},
                {"op": "delete_group", "group_id": other_group.id},
            ],
            admin_member_id="agy",
            latest_human_text="确认",
        )
        assert all(r["status"] == "needs_confirmation" and not r["ok"] for r in res)
        assert store.get_group(group.id).access_mode == "readonly"
        assert store.get_attachment("att-1") is not None
        assert store.get_member("temp") is not None
        assert store.get_group(other_group.id) is not None

        # 2. Blocked when confirmed:true but human did NOT confirm
        res = await execute_actions(
            scheduler,
            group.id,
            [
                {"op": "set_access_mode", "access_mode": "full_access", "confirmed": True},
                {"op": "delete_group", "group_id": other_group.id, "confirmed": True},
            ],
            admin_member_id="agy",
            latest_human_text="先等等，别切",
        )
        assert all(r["status"] == "needs_confirmation" for r in res)
        assert store.get_group(group.id).access_mode == "readonly"
        assert store.get_group(other_group.id) is not None

        # 3. workspace_write is NOT high-risk -> executes immediately
        res = await execute_actions(
            scheduler,
            group.id,
            [{"op": "set_access_mode", "access_mode": "workspace_write"}],
            admin_member_id="agy",
            latest_human_text="开工作区读写吧",
        )
        assert res[0]["ok"] is True
        assert store.get_group(group.id).access_mode == "workspace_write"

        # One explicit owner confirmation per action, never a blanket approval.
        async def invoke(action, text):
            msg = store.append_message(group_id=group.id, sender_id="user", sender_type="human",
                                       content=text, mentions=["agy"], chain_id="confirm", hop=0)
            result = await execute_actions(scheduler, group.id, [action], admin_member_id="agy",
                                           latest_human_text=text, trigger_msg_id=msg.id)
            return result[0]

        async def approve(action):
            request = await invoke(action, "request")
            assert request["status"] == "needs_confirmation"
            raw = store.get_pending_action_json(group.id)
            assert raw, "missing pending action"
            pending = json.loads(raw)
            cid = pending["id"]
            assert pending["op"] == action["op"]
            result = await invoke(dict(action, confirmed=True, confirm_id=cid), f"确认 #{cid}")
            assert result["ok"], result
            return result

        access = {"op": "set_access_mode", "access_mode": "full_access"}
        assert not (await invoke(dict(access, confirmed=True), "确认"))["ok"]
        assert store.get_group(group.id).access_mode == "workspace_write"

        async def _confirm_all():
            await approve(access)
            await approve({"op": "delete_file", "attachment_id": "att-1"})
            await approve({"op": "delete_member", "member_id": "temp"})
            await approve({"op": "delete_group", "group_id": other_group.id})

        events = await _collect_events(bus, _confirm_all)
        event_names = {e[0] for e in events}
        assert "group_updated" in event_names
        assert "member_deleted" in event_names
        assert "file_deleted" in event_names
        assert "group_deleted" in event_names
        assert store.get_group(group.id).access_mode == "full_access"
        assert store.get_attachment("att-1") is None
        assert store.get_member("temp") is None
        assert store.get_group(other_group.id) is None

        # 5. Deferred delete of CURRENT group
        result = await approve({"op": "delete_group"})
        assert result["status"] == "scheduled"
        await _wait_idle(scheduler)
        assert store.get_group(group.id) is None
    finally:
        store.close()


# ── End-to-end Scheduler integration tests ───────────────────────────────────


@pytest.mark.asyncio
async def test_scheduler_admin_vs_non_admin_action_execution(tmp_path: Path):
    def handler(req: RunRequest) -> str:
        if req.member_id == "dsh":
            return '我试试改群设置\n[[ACTION: {"op": "update_group", "rp_mode": "off"}]]'
        if req.member_id == "agy":
            if "确认" in req.prompt and "删掉临时群" in req.prompt:
                return '好的，已执行。\n[[ACTION: {"op": "set_access_mode", "access_mode": "full_access", "confirmed": true}]]'
            if "切到完全权限" in req.prompt:
                return '将切换为完全权限，存在本机修改风险。\n[[ACTION: {"op": "set_access_mode", "access_mode": "full_access", "confirmed": true}]]'
            if "切换模型" in req.prompt:
                return '已为 codex 切换模型。\n[[ACTION: {"op": "set_member_model", "member_id": "codex", "model": "gpt-6.3-astra"}]]'
            if "总结" in req.prompt:
                return '这就安排总结。\n[[ACTION: {"op": "summarize_group", "member_id": "codex"}]]'
        return "ok"

    _, store, _, scheduler, group, _ = _make_env(tmp_path, handler=handler)
    try:
        # 1. Non-admin tag is stripped and BLOCKED
        m_non = store.append_message(
            group_id=group.id,
            sender_id="user",
            sender_type="human",
            msg_type="chat",
            content="@dsh 试试改模式",
            mentions=["dsh"],
            chain_id="c1",
            hop=0,
        )
        await scheduler.handle_new_message(m_non)
        await _wait_idle(scheduler)
        assert store.get_group(group.id).rp_mode == "light"  # unchanged!
        dsh_msg = [m for m in store.list_messages(group.id) if m.sender_id == "dsh"][-1]
        assert "[[ACTION:" not in dsh_msg.content
        assert "actions" not in dsh_msg.metadata

        # 2. Admin executes set_member_model -> pill + metadata["actions"] persisted
        m_model = store.append_message(
            group_id=group.id,
            sender_id="user",
            sender_type="human",
            msg_type="chat",
            content="@agy 帮我把 codex 切换模型为 gpt-6.3-astra",
            mentions=["agy"],
            chain_id="c2",
            hop=0,
        )
        await scheduler.handle_new_message(m_model)
        await _wait_idle(scheduler)
        assert store.get_member_view(group.id, "codex").model_override == "gpt-6.3-astra"
        agy_msg = [m for m in store.list_messages(group.id) if m.sender_id == "agy"][-1]
        assert "[[ACTION:" not in agy_msg.content
        assert agy_msg.metadata["actions"][0]["ok"] is True
        sys_pills = [m.content for m in store.list_messages(group.id) if m.msg_type == "system"]
        assert any("gpt-6.3-astra" in p for p in sys_pills)

        # 3. High-risk blocked without human confirmation even when admin emits confirmed:true
        m_risk1 = store.append_message(
            group_id=group.id,
            sender_id="user",
            sender_type="human",
            msg_type="chat",
            content="@agy 帮我切到完全权限",
            mentions=["agy"],
            chain_id="c3",
            hop=0,
        )
        await scheduler.handle_new_message(m_risk1)
        await _wait_idle(scheduler)
        assert store.get_group(group.id).access_mode == "readonly"
        sys_pills = [m.content for m in store.list_messages(group.id) if m.msg_type == "system"]
        assert any("高风险操作需群主确认" in p for p in sys_pills)

        # Confirm the exact pending request displayed to the owner.
        raw = store.get_pending_action_json(group.id)
        assert raw, "missing pending action"
        pending = json.loads(raw)
        cid = pending["id"]
        assert any(cid in pill for pill in sys_pills)
        m_risk2 = store.append_message(
            group_id=group.id, sender_id="user", sender_type="human", msg_type="chat",
            content=f"@agy 确认 #{cid}", mentions=["agy"], chain_id="c4", hop=0,
        )
        action = dict(op="set_access_mode", access_mode="full_access", confirmed=True, confirm_id=cid)
        scheduler.adapters["agy"].handler = lambda req: "OK [[ACTION: " + json.dumps(action) + "]]"
        await scheduler.handle_new_message(m_risk2)
        await _wait_idle(scheduler)
        assert store.get_group(group.id).access_mode == "full_access"

        # 5. summarize_group runs detached without deadlock
        scheduler.adapters["agy"].handler = (
            lambda req: '正在生成纪要。\n[[ACTION: {"op": "summarize_group", "member_id": "codex"}]]'
        )
        m_sum = store.append_message(
            group_id=group.id,
            sender_id="user",
            sender_type="human",
            msg_type="chat",
            content="@agy 总结一下",
            mentions=["agy"],
            chain_id="c5",
            hop=0,
        )
        await scheduler.handle_new_message(m_sum)
        await _wait_idle(scheduler)
        assert any(m.msg_type == "summary" for m in store.list_messages(group.id))
    finally:
        store.close()


@pytest.mark.asyncio
async def test_scheduler_goal_pause_action_does_not_nudge_and_goal_done_works(tmp_path: Path):
    replies = iter(
        [
            '先暂停一下。\n[[ACTION: {"op": "goal_pause"}]]',
            "全部完成！[[GOAL_DONE]]",
        ]
    )

    def handler(req: RunRequest) -> str:
        return next(replies, "继续推进")

    _, store, _, scheduler, group, _ = _make_env(tmp_path, handler=handler)
    try:
        store.set_group_goal(group.id, "测试目标", max_rounds=10, admin_member_id="agy")
        m1 = store.append_message(
            group_id=group.id,
            sender_id="user",
            sender_type="human",
            msg_type="chat",
            content="@agy pause goal now",
            mentions=["agy"],
            chain_id="g1",
            hop=0,
        )
        await scheduler.handle_new_message(m1)
        await _wait_idle(scheduler)
        assert store.get_group(group.id).goal_status == "paused"
        assert len(scheduler.adapters["agy"].calls) == 1  # no extra nudge!

        # Resume and test legacy [[GOAL_DONE]] still works seamlessly
        store.update_goal_state(group.id, goal_status="running", paused=False)
        m2 = store.append_message(
            group_id=group.id,
            sender_id="user",
            sender_type="human",
            msg_type="chat",
            content="@agy finish goal",
            mentions=["agy"],
            chain_id="g2",
            hop=0,
        )
        await scheduler.handle_new_message(m2)
        await _wait_idle(scheduler)
        assert store.get_group(group.id).goal_status == "done"
    finally:
        store.close()
