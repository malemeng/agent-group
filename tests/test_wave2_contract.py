"""Wave 2: goal lifetime, budget and pending action contracts."""
import asyncio
import json
import threading

import pytest

from agent_group.actions import execute_actions
from agent_group.adapters.base import RunResult
from agent_group.models import GroupCreate
from agent_group.store import GroupStore
from test_nl_actions import _make_env

pytestmark = pytest.mark.asyncio


@pytest.fixture
def env(tmp_path):
    args = _make_env(tmp_path)
    try:
        yield args
    finally:
        args[1].close()


def message(store, gid, text, sender="user"):
    return store.append_message(group_id=gid, sender_id=sender,
                                sender_type="human" if sender == "user" else "agent",
                                content=text, mentions=["agy"] if "@agy" in text else [],
                                chain_id="chain", hop=0)


async def drain(scheduler):
    async def wait():
        while scheduler._bg_tasks:
            await asyncio.gather(*list(scheduler._bg_tasks))
            # gather(done_tasks) may return without yielding on Python 3.14.
            await asyncio.sleep(0)  # let task completion callbacks discard finished tasks
    await asyncio.wait_for(wait(), 5)


@pytest.mark.parametrize("case", ["start", "switch", "failed", "cancelled", "timeout", "converged"])
async def test_goal_run(env, case):
    _, store, _, scheduler, group, adapters = env
    gid = group.id
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def run(req):
        calls.append(req)
        entered.set()
        await asyncio.wait_for(release.wait(), 5)
        if len(calls) > 1:
            return RunResult(ok=True, text="done [[GOAL_DONE]]")
        if case in ("failed", "cancelled", "timeout"):
            return RunResult(ok=False, cancelled=case == "cancelled", timed_out=case == "timeout",
                             error_summary="test failure")
        return RunResult(ok=True, text={"start": "begin [[GOAL_START: task]]",
                                        "switch": "old [[GOAL_DONE]]"}.get(case, "done"))

    adapters["agy"].run = run
    if case not in ("start", "converged"):
        store.set_group_goal(gid, "old")
    await scheduler.handle_new_message(message(store, gid, "@agy begin"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if case == "switch":
            store.set_group_goal(gid, "new")
    finally:
        release.set()
    await drain(scheduler)
    row = store.get_group(gid)
    if case == "start":
        assert (len(calls), row.goal_status) == (2, "done")
    elif case == "converged":
        assert row.admin_converged
        await scheduler.handle_new_message(message(store, gid, "received", "dsh"))
        await drain(scheduler)
        assert len(calls) == 1
    else:
        assert row.goal_round == 0
        if case == "switch":
            assert row.goal_status == "running" and len(calls) == 1


async def test_nudge_reopen(env):
    settings, store, _, _, group, _ = env
    g = store.set_group_goal(group.id, "goal")
    assert store.increment_goal_nudge(g.id, expected_epoch=g.goal_epoch) == 1
    reopened = GroupStore(settings.db_path)
    try:
        assert reopened.increment_goal_nudge(g.id, expected_epoch=g.goal_epoch) == 2
    finally:
        reopened.close()


@pytest.mark.parametrize("case", ["budget", "consume"])
async def test_two_connections(env, case):
    settings, store, _, _, group, _ = env
    g = store.set_group_goal(group.id, "budget", max_rounds=1)
    store.set_pending_action(g.id, json.dumps(dict(id="aa1122", expires_at="2099-01-01T00:00:00Z")))
    second = GroupStore(settings.db_path)
    barrier = threading.Barrier(2, timeout=5)

    def compete(db):
        barrier.wait()
        if case == "budget":
            return db.increment_goal_round(g.id, expected_epoch=g.goal_epoch)
        return db.consume_pending_action(g.id, "aa1122")

    try:
        results = await asyncio.gather(*(asyncio.to_thread(compete, db) for db in (store, second)),
                                       return_exceptions=True)
        assert not any(isinstance(x, Exception) for x in results), results
        assert sum(x is not None for x in results) == 1
        if case == "budget":
            assert store.get_group(g.id).goal_round == 1
        else:
            assert store.get_pending_action_json(g.id) is None
    finally:
        second.close()


@pytest.mark.parametrize("case", ["negative", "do_not", "refuse", "cancel", "suffix", "expired", "wrong", "cross", "replay", "snapshot"])
async def test_confirm(env, case):
    _, store, _, scheduler, group, _ = env
    gid = group.id
    target = store.create_group(GroupCreate(name="target"))
    other = store.create_group(GroupCreate(name="other"))
    action = dict(op="delete_group", group_id=target.id)

    async def invoke(source, text, payload):
        msg = message(store, source, text)
        result = await execute_actions(scheduler, source, [payload], admin_member_id="agy",
                                       latest_human_text=text, trigger_msg_id=msg.id)
        return result[0]["ok"]

    assert not await invoke(gid, "request", action)
    pending = json.loads(store.get_pending_action_json(gid))
    cid = pending["id"]
    if case == "expired":
        pending["expires_at"] = "2000-01-01T00:00:00Z"
        store.set_pending_action(gid, json.dumps(pending))
    if case == "wrong":
        cid = ("1" if cid[0] == "0" else "0") + cid[1:]
    text = "\u786e\u8ba4 #" + cid
    if case == "negative":
        text = "\u4e0d" + text
    if case == "do_not":
        text = "\u4e0d\u8981" + text
    if case == "refuse":
        text = "\u62d2\u7edd" + text
    if case == "cancel":
        text = "\u53d6\u6d88 #" + cid
    if case == "suffix":
        text += "f"
    payload = dict(action, confirmed=True, confirm_id=cid)
    if case == "snapshot":
        payload["group_id"] = other.id
    ok = await invoke(other.id if case == "cross" else gid, text, payload)
    assert store.get_group(other.id) is not None
    if case in ("snapshot", "replay"):
        assert ok and store.get_group(target.id) is None
        if case == "replay":
            assert not await invoke(gid, text, payload)
    else:
        assert not ok and store.get_group(target.id) is not None
