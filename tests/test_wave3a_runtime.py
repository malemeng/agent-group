"""Wave 3A: streaming idle watchdog, orphan recovery, transient retry & admin failure notice."""
import asyncio
import sys

import pytest
from fastapi.testclient import TestClient

from agent_group.adapters.base import RunResult, run_subprocess_streaming_async
from agent_group.api import create_app
from agent_group.config import AppSettings
from agent_group.models import GroupCreate, MemberCreate
from test_nl_actions import _make_env


def _msg(store, gid, text):
    return store.append_message(
        group_id=gid, sender_id="user", sender_type="human", msg_type="chat",
        content=text, mentions=["agy"] if "@agy" in text else ["codex"] if "@codex" in text else [],
        chain_id="w3", hop=0,
    )


async def _drain(scheduler):
    async def wait():
        while scheduler._bg_tasks:
            await asyncio.gather(*list(scheduler._bg_tasks), return_exceptions=True)
            await asyncio.sleep(0)  # allow done callbacks even if gather returned synchronously
    await asyncio.wait_for(wait(), 10)


def _run(coro):
    return asyncio.run(coro)


def test_streaming_idle_watchdog_reports_idle():
    code = "import time,sys; print('start', flush=True); time.sleep(8)"
    meta = {}
    rc, out, err, timed_out, cancelled, _ = _run(
        run_subprocess_streaming_async(
            [sys.executable, "-u", "-c", code], cwd=".", timeout_sec=30,
            idle_timeout_sec=1, timeout_meta=meta,
        )
    )
    assert timed_out and not cancelled and meta["reason"] == "idle"
    assert "start" in out


def test_streaming_output_keeps_idle_watchdog_alive():
    code = (
        "import time\n"
        "for i in range(6):\n"
        "    print(i, flush=True)\n"
        "    time.sleep(0.35)\n"
    )
    meta = {}
    rc, out, err, timed_out, cancelled, _ = _run(
        run_subprocess_streaming_async(
            [sys.executable, "-u", "-c", code], cwd=".", timeout_sec=30,
            idle_timeout_sec=1, timeout_meta=meta,
        )
    )
    assert not timed_out and rc == 0 and meta["reason"] is None
    assert out.strip().splitlines()[-1] == "5"


def test_restart_orphan_recovery_marks_failed_and_pauses_goal(tmp_path):
    app = create_app(AppSettings(data_dir=tmp_path / "data"))
    store = app.state.store
    gid = store.create_group(GroupCreate(name="orphan", member_ids=["codex"])).id
    store.set_group_goal(gid, "long task")
    msg = store.append_message(
        group_id=gid, sender_id="user", sender_type="human", content="@codex hi",
        mentions=["codex"], chain_id="o1", hop=0,
    )
    run = store.create_run(
        group_id=gid, member_id="codex", trigger_msg_id=msg.id,
        chain_id="o1", hop=1, model_used=None,
    )
    store.update_run(run.id, status="running")

    with TestClient(app) as client:
        recovered = store.get_run(run.id)
        assert recovered.status == "failed" and "服务重启中断" in (recovered.error_summary or "")
        g = store.get_group(gid)
        assert g.goal_status == "waiting_user" and g.paused
        assert any("服务重启" in m.content for m in store.list_messages(gid))
        # idempotent: a second recovery finds nothing queued/running
        assert store.recover_orphan_runs() == []


def test_retry_run_rejects_disabled_member(tmp_path):
    async def go():
        _, store, _, scheduler, group, _ = _make_env(tmp_path)
        try:
            msg = _msg(store, group.id, "@codex hi")
            store.remove_group_member(group.id, "codex")
            run = store.create_run(
                group_id=group.id, member_id="codex", trigger_msg_id=msg.id,
                chain_id="c1", hop=1, model_used=None,
            )
            store.update_run(run.id, status="failed")
            assert await scheduler.retry_run(run.id) is None
        finally:
            store.close()
    _run(go())


def test_retry_run_preserves_hints(tmp_path):
    async def go():
        _, store, _, scheduler, group, _ = _make_env(tmp_path)
        try:
            msg = _msg(store, group.id, "@codex hi")
            old = store.create_run(
                group_id=group.id, member_id="codex", trigger_msg_id=msg.id,
                chain_id="c1", hop=1, admin_review_hint="ADMIN_HINT", roundtable_hint="ROUND_HINT",
            )
            store.update_run(old.id, status="failed")
            new = await scheduler.retry_run(old.id)
            assert new is not None
            assert new.admin_review_hint == "ADMIN_HINT" and new.roundtable_hint == "ROUND_HINT"
            await _drain(scheduler)
        finally:
            store.close()
    _run(go())


@pytest.mark.parametrize("summary,expect_calls", [
    ("HTTP 429 too many requests", 2),
    ("HTTP 503 Service Unavailable", 2),
    ("permission denied (400 bad request)", 1),
])
def test_transient_retry_policy(tmp_path, summary, expect_calls):
    async def go():
        _, store, _, scheduler, group, adapters = _make_env(tmp_path)
        calls = []

        async def fail_admin(req):
            return RunResult(ok=False, error_summary="HTTP 403 forbidden")

        async def run(req):
            calls.append(req)
            if len(calls) == 1:
                return RunResult(ok=False, error_summary=summary)
            return RunResult(ok=True, text="ok", session_id="sid")

        adapters["agy"].run = fail_admin
        adapters["codex"].run = run
        store.set_group_goal(group.id, "goal")
        try:
            await scheduler.handle_new_message(_msg(store, group.id, "@codex hi"))
            await _drain(scheduler)
            assert len(calls) == expect_calls
            if expect_calls == 2:
                assert store.get_group(group.id).goal_round == 1
            else:
                assert store.get_group(group.id).goal_round == 0
        finally:
            store.close()
    _run(go())


def test_final_failure_notifies_admin_without_counting_round(tmp_path):
    async def go():
        _, store, _, scheduler, group, adapters = _make_env(tmp_path)
        seen = []

        async def codex_run(req):
            seen.append(("codex", req))
            return RunResult(ok=False, error_summary="HTTP 403 forbidden")

        async def agy_run(req):
            seen.append(("agy", req))
            return RunResult(ok=False, error_summary="HTTP 403 forbidden")

        adapters["codex"].run = codex_run
        adapters["agy"].run = agy_run
        store.set_group_goal(group.id, "goal")
        try:
            await scheduler.handle_new_message(_msg(store, group.id, "@codex hi"))
            await _drain(scheduler)
            members = [m for m, _ in seen]
            assert members == ["codex", "agy"], members
            assert "失败" in (seen[1][1].prompt or "")
            assert store.get_group(group.id).goal_round == 0
        finally:
            store.close()
    _run(go())
