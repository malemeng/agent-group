"""Resume/continue-relay fallback: unpause → flush pending → replay hop trigger → one admin nudge."""
from __future__ import annotations

import asyncio
import time

from fastapi.testclient import TestClient

from agent_group.adapters.base import HarnessAdapter, RunRequest, RunResult
from agent_group.api import create_app
from agent_group.config import AppSettings
from agent_group.models import AdapterHealth, GroupUpdate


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


def _app(tmp_path, **overrides):
    values = dict(
        data_dir=tmp_path / "data",
        web_dir=tmp_path / "web",
        auto_debounce_ms=3000,
        auto_max_wait_ms=5000,
        typing_hold_ms=160,
    )
    values.update(overrides)
    settings = AppSettings(**values)

    async def ok(req: RunRequest) -> RunResult:
        await asyncio.sleep(0.01)
        return RunResult(ok=True, text="收到", duration_ms=2)

    adapters = {name: FakeAdapter(name, ok) for name in ("agy", "dsh", "codex", "qoder_cli")}
    return create_app(settings, adapters=adapters)


def _group(client, name, **kw):
    payload = {
        "name": name,
        "trigger_mode": "mention",
        "admin_member_id": "agy",
        "admin_mode": "proactive",
    }
    payload.update(kw)
    return client.post("/api/groups", json=payload).json()["id"]


def _chat(client, gid, content="请继续"):
    res = client.post(f"/api/groups/{gid}/messages", json={"content": content})
    assert res.status_code == 200
    return res.json()["message"]


def test_manual_resume_proactive_falls_back_to_one_admin_nudge(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        gid = _group(client, "恢复接力-主动")
        url = f"/api/groups/{gid}"
        msg = _chat(client, gid)
        assert store.list_runs(gid) == []

        client.patch(url, json={"paused": True})
        r = client.patch(url, json={"paused": False})
        assert r.status_code == 200 and r.json()["paused"] is False
        runs = store.list_runs(gid)
        assert len(runs) == 1, runs
        run = runs[0]
        assert run.member_id == "agy"
        assert run.trigger_msg_id == msg["id"]
        hint = run.admin_review_hint or ""
        assert "恢复" in hint and "接力" in hint
        time.sleep(0.25)  # let the admin run finish; no second dispatch
        assert len(store.list_runs(gid)) == 1


def test_non_transition_patch_does_not_dispatch(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        gid = _group(client, "无变化")
        url = f"/api/groups/{gid}"
        _chat(client, gid)
        # Already unpaused: paused=False must not count as a resume transition.
        assert client.patch(url, json={"paused": False}).status_code == 200
        assert store.list_runs(gid) == []
        # Ordinary metadata edit likewise must not nudge.
        assert client.patch(url, json={"name": "改名"}).status_code == 200
        assert store.list_runs(gid) == []


def test_light_mode_and_converged_groups_skip_admin_fallback(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store

        light_gid = _group(client, "轻量模式", admin_mode="light")
        _chat(client, light_gid)
        client.patch(f"/api/groups/{light_gid}", json={"paused": True})
        client.patch(f"/api/groups/{light_gid}", json={"paused": False})
        assert store.list_runs(light_gid) == []

        conv_gid = _group(client, "已收敛", admin_mode="proactive")
        _chat(client, conv_gid)
        store.set_admin_converged(conv_gid, True)
        client.patch(f"/api/groups/{conv_gid}", json={"paused": True})
        client.patch(f"/api/groups/{conv_gid}", json={"paused": False})
        assert store.list_runs(conv_gid) == []


def test_resume_skips_admin_fallback_when_run_is_active(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        gid = _group(client, "有活跃任务")
        url = f"/api/groups/{gid}"
        msg = _chat(client, gid)
        existing = store.create_run(
            group_id=gid,
            member_id="dsh",
            trigger_msg_id=msg["id"],
            chain_id="busy-1",
            hop=0,
            model_used=None,
        )
        assert existing.status == "queued"
        client.patch(url, json={"paused": True})
        client.patch(url, json={"paused": False})
        runs = store.list_runs(gid)
        assert [r.id for r in runs] == [existing.id], runs


def test_goal_fallback_priority_and_blocked_goal_states(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store

        # Goal running within cap -> goal-flavoured admin nudge (even if admin_mode light).
        gid = _group(client, "目标恢复", admin_member_id="agy", admin_mode="light")
        url = f"/api/groups/{gid}"
        msg = _chat(client, gid)
        store.set_group_goal(gid, "完成长程目标", max_rounds=12, admin_member_id="agy")
        store.update_goal_state(gid, goal_status="running", paused=True)
        client.patch(url, json={"paused": False})
        runs = store.list_runs(gid)
        assert len(runs) == 1 and runs[0].member_id == "agy", runs
        hint = runs[0].admin_review_hint or ""
        assert "目标托管已恢复" in hint and "12" in hint
        assert runs[0].trigger_msg_id == msg["id"]

        # waiting_user: manual unpause must NOT nudge the admin behind the owner's decision.
        wait_gid = _group(client, "等拍板")
        _chat(client, wait_gid)
        store.set_group_goal(wait_gid, "等待拍板目标", max_rounds=12, admin_member_id="agy")
        store.update_goal_state(wait_gid, goal_status="waiting_user", paused=True)
        client.patch(f"/api/groups/{wait_gid}", json={"paused": False})
        assert store.list_runs(wait_gid) == []
        assert store.get_group(wait_gid).goal_status == "waiting_user"

        # Goal paused: explicit goal state wins over manual unpause.
        paused_gid = _group(client, "目标暂停")
        _chat(client, paused_gid)
        store.set_group_goal(paused_gid, "暂停目标", max_rounds=12, admin_member_id="agy")
        store.update_goal_state(paused_gid, goal_status="paused", paused=True)
        client.patch(f"/api/groups/{paused_gid}", json={"paused": False})
        assert store.list_runs(paused_gid) == []
        assert store.get_group(paused_gid).goal_status == "paused"

        # Cap reached: never auto-extend/advance past goal_max_rounds.
        cap_gid = _group(client, "目标封顶")
        _chat(client, cap_gid)
        store.set_group_goal(cap_gid, "封顶目标", max_rounds=5, admin_member_id="agy")
        store.update_goal_state(
            cap_gid, goal_status="running", goal_round=5, goal_max_rounds=5, paused=True
        )
        client.patch(f"/api/groups/{cap_gid}", json={"paused": False})
        assert store.list_runs(cap_gid) == []


def test_unusable_admin_skips_silently_without_warning_or_goal_flip(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        gid = _group(client, "管理员缺失")
        url = f"/api/groups/{gid}"
        _chat(client, gid)
        store.set_group_goal(gid, "目标不能因自动恢复被翻成等拍板", max_rounds=12)
        store.update_group(gid, GroupUpdate(admin_member_id="ghost"))
        store.update_goal_state(gid, goal_status="running", paused=True)
        before_msgs = len(store.list_messages(gid))
        client.patch(url, json={"paused": False})
        assert store.list_runs(gid) == []
        assert store.get_group(gid).goal_status == "running"
        msgs = store.list_messages(gid)
        assert len(msgs) == before_msgs
        assert not any("管理员不可用" in m.content for m in msgs)


def test_manual_resume_flushes_pending_once_without_duplicate_admin(tmp_path):
    app = _app(tmp_path, auto_debounce_ms=4000, auto_max_wait_ms=6000)
    with TestClient(app) as client:
        store = app.state.store
        gid = _group(client, "恢复先清 pending")
        url = f"/api/groups/{gid}"
        first = client.post(
            f"/api/groups/{gid}/messages",
            json={"content": "@agy 攒句等恢复", "auto_dispatch": True},
        ).json()
        assert first["deferred"] is True and store.list_runs(gid) == []
        msg_id = first["message"]["id"]
        client.patch(url, json={"paused": True})
        client.patch(url, json={"paused": False})
        runs = store.list_runs(gid)
        assert len(runs) == 1 and runs[0].member_id == "agy", runs
        assert runs[0].trigger_msg_id == msg_id
        assert runs[0].admin_review_hint is None, "pending flush satisfied the resume; no admin fallback"
        assert client.get(f"/api/groups/{gid}/pending-dispatch").json()["count"] == 0
        time.sleep(0.3)
        assert len(store.list_runs(gid)) == 1, "cancelled debounce timer must not flush again"


def test_continue_relay_replays_paused_trigger_without_admin_fallback(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        gid = _group(client, "继续接力-有重放")
        trigger = store.append_message(
            group_id=gid,
            sender_id="user",
            sender_type="human",
            msg_type="chat",
            content="@codex 请继续",
            mentions=["codex"],
            chain_id="c-replay",
            hop=0,
        )
        assert store.pause_group_for_hop_limit(gid, trigger.id) is True
        r = client.post(f"/api/groups/{gid}/continue-relay?add_hops=6")
        assert r.status_code == 200
        body = r.json()
        assert body["dispatched_runs"] and body["dispatched_runs"][0]["member_id"] == "codex"
        assert store.get_group(gid).paused is False
        assert store.get_group(gid).relay_hop_offset == 6
        runs = store.list_runs(gid)
        assert len(runs) == 1 and runs[0].member_id == "codex", runs


def test_continue_relay_empty_replay_falls_back_and_double_click_is_ignored(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        gid = _group(client, "继续接力-空重放")
        trigger = store.append_message(
            group_id=gid,
            sender_id="user",
            sender_type="human",
            msg_type="chat",
            content="继续推进",
            mentions=[],
            chain_id="c-empty",
            hop=0,
        )
        assert store.pause_group_for_hop_limit(gid, trigger.id) is True
        r1 = client.post(f"/api/groups/{gid}/continue-relay?add_hops=6")
        assert r1.status_code == 200
        runs1 = r1.json()["dispatched_runs"]
        assert len(runs1) == 1 and runs1[0]["member_id"] == "agy", runs1
        run = store.get_run(runs1[0]["id"])
        assert run.trigger_msg_id == trigger.id
        hint = run.admin_review_hint or ""
        assert "恢复" in hint and "接力" in hint
        assert store.get_group(gid).relay_hop_offset == 6

        total = len(store.list_runs(gid))
        # Second click: no longer a hop-limit pause -> no offset bump (+12), no history
        # replay, no admin fallback.
        r2 = client.post(f"/api/groups/{gid}/continue-relay?add_hops=6")
        assert r2.status_code == 200 and r2.json()["dispatched_runs"] == []
        assert store.get_group(gid).relay_hop_offset == 6, "double click must not stack +12"
        g_again, trig_again, consumed_again = store.consume_hop_limit_pause(gid, 6)
        assert consumed_again is False and trig_again is None
        assert g_again.relay_hop_offset == 6
        time.sleep(0.2)
        assert len(store.list_runs(gid)) == total


def test_continue_relay_ignores_stale_hop_limit_history_when_not_paused(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        gid = _group(client, "未暂停不重放")
        trigger = store.append_message(
            group_id=gid,
            sender_id="user",
            sender_type="human",
            msg_type="chat",
            content="@codex 旧触发",
            mentions=["codex"],
            chain_id="c-stale",
            hop=0,
        )
        store.append_message(
            group_id=gid,
            sender_id="system",
            sender_type="system",
            msg_type="system",
            content="历史 hop_limit 暂停提示",
            chain_id="c-stale",
            hop=0,
            metadata={"reason": "hop_limit", "trigger_msg_id": trigger.id},
        )
        assert store.get_group(gid).paused is False
        r = client.post(f"/api/groups/{gid}/continue-relay?add_hops=6")
        assert r.status_code == 200
        assert r.json()["dispatched_runs"] == []
        time.sleep(0.15)
        assert store.list_runs(gid) == []


def test_continue_relay_flushes_pending_under_lock_and_skips_replay(tmp_path):
    app = _app(tmp_path, auto_debounce_ms=4000, auto_max_wait_ms=6000)
    with TestClient(app) as client:
        store = app.state.store
        gid = _group(client, "继续接力-pending", admin_mode="light")
        pending = client.post(
            f"/api/groups/{gid}/messages",
            json={"content": "@dsh 新人工消息", "auto_dispatch": True},
        ).json()
        assert pending["deferred"] is True
        msg_id = pending["message"]["id"]
        # Another old hop-limit trigger exists, but the pending human batch wins.
        old_trigger = store.append_message(
            group_id=gid,
            sender_id="user",
            sender_type="human",
            msg_type="chat",
            content="旧触发",
            mentions=[],
            chain_id="c-old",
            hop=0,
        )
        assert store.pause_group_for_hop_limit(gid, old_trigger.id) is True
        r = client.post(f"/api/groups/{gid}/continue-relay?add_hops=6")
        assert r.status_code == 200
        runs_json = r.json()["dispatched_runs"]
        assert len(runs_json) == 1 and runs_json[0]["member_id"] == "dsh", runs_json
        assert store.get_run(runs_json[0]["id"]).trigger_msg_id == msg_id
        runs = store.list_runs(gid)
        assert len(runs) == 1, "pending flush dispatches once; old paused trigger is not replayed"
        time.sleep(0.25)
        assert len(store.list_runs(gid)) == 1, "cancelled timer must not double flush"


def test_publish_window_timer_winning_is_detected_and_not_duplicated(tmp_path):
    app = _app(tmp_path, auto_debounce_ms=150, auto_max_wait_ms=1000)
    with TestClient(app) as client:
        store = app.state.store
        bus = app.state.bus
        gid = _group(client, "发布窗口竞态")
        url = f"/api/groups/{gid}"

        client.patch(url, json={"paused": True})
        pending = client.post(
            f"/api/groups/{gid}/messages",
            json={"content": "@agy 定时器抢跑", "auto_dispatch": True},
        ).json()
        assert pending["deferred"] is True and store.list_runs(gid) == []
        msg_id = pending["message"]["id"]

        # Hold the unpause event publish long enough for the debounce timer to fire and
        # finish its batch after state commit but BEFORE resume_after_unpause enters.
        original_publish = bus.publish
        delayed = {"done": False}

        async def slow_publish(event, data, group_id=None):
            if event == "group_updated" and not delayed["done"] and data.get("paused") is False:
                delayed["done"] = True
                await asyncio.sleep(0.45)
            await original_publish(event, data, group_id=group_id)

        bus.publish = slow_publish
        gen_before_probe = app.state.scheduler.auto_flush_gen(gid)
        r = client.patch(url, json={"paused": False})
        assert r.status_code == 200
        assert delayed["done"] is True

        # The timer had already dispatched while publish was yielding; helper must recognise
        # the generation change and NOT treat the empty claim as idle (no admin fallback).
        runs = store.list_runs(gid)
        assert len(runs) == 1, runs
        assert runs[0].member_id == "agy" and runs[0].trigger_msg_id == msg_id
        assert runs[0].admin_review_hint is None, "timer batch satisfied resume; no fallback nudge"
        assert app.state.scheduler.auto_flush_gen(gid) > gen_before_probe
        assert client.get(f"/api/groups/{gid}/pending-dispatch").json()["count"] == 0
        time.sleep(0.25)
        assert len(store.list_runs(gid)) == 1, "late helper must not duplicate the timer batch"


def test_claim_deferred_exception_blocks_replay_and_admin_fallback(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        # continue-relay path: mention trigger would normally replay to codex, proactive admin
        # would normally be fallback — neither may happen when claim_deferred raises.
        gid = _group(client, "claim失败-继续接力")
        trigger = store.append_message(
            group_id=gid,
            sender_id="user",
            sender_type="human",
            msg_type="chat",
            content="@codex 不该重放",
            mentions=["codex"],
            chain_id="c-claim-err",
            hop=0,
        )
        assert store.pause_group_for_hop_limit(gid, trigger.id) is True

        # Manual-resume path too.
        gid2 = _group(client, "claim失败-手动恢复")
        _chat(client, gid2)
        client.patch(f"/api/groups/{gid2}", json={"paused": True})

        original_claim = store.claim_deferred

        def boom(*args, **kwargs):
            raise RuntimeError("claim boom")

        store.claim_deferred = boom
        try:
            r = client.post(f"/api/groups/{gid}/continue-relay?add_hops=6")
            assert r.status_code == 200
            assert r.json()["dispatched_runs"] == []
            assert store.list_runs(gid) == [], "claim error must not replay old trigger or nudge admin"
            assert store.get_group(gid).paused is False

            r2 = client.patch(f"/api/groups/{gid2}", json={"paused": False})
            assert r2.status_code == 200
            assert store.list_runs(gid2) == [], "claim error must block admin fallback on manual resume"
        finally:
            store.claim_deferred = original_claim
