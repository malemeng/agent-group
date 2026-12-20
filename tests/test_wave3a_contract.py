"""Wave 3A contracts: virtual time, isolated stores, no live subprocess or CLI."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_group import scheduler as dispatch
from agent_group.adapters import base
from agent_group.models import MemberUpdate
from test_nl_actions import _make_env
from test_wave3a_runtime import _msg

pytestmark = pytest.mark.asyncio


class Proxy:
    """Override only the module under test, never the event loop's clock."""
    def __init__(self, **attrs):
        self.__dict__.update(attrs)

    def __getattr__(self, name):
        return getattr(asyncio, name)


@pytest.mark.parametrize("case", ["idle", "wall", "cancel", "chunk"])
async def test_clock(monkeypatch, case):
    now = 0
    stop, cancel, consumed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    pipe = asyncio.StreamReader()
    proc = SimpleNamespace(pid=None, stdout=pipe, stderr=None, wait=stop.wait, returncode=None)

    def finish():
        proc.returncode = 0
        pipe.feed_eof()
        stop.set()

    proc.kill = finish

    def clock():
        if now == 4:
            consumed.set()
        return now

    waits = []

    async def wait(tasks, *, timeout, return_when):
        nonlocal now
        waits.append(timeout)
        assert len(waits) <= 2
        if case == "cancel":
            cancel.set()
        elif case == "chunk" and len(waits) == 1:
            now = 4
            pipe.feed_data(b"raw")
            await asyncio.wait_for(consumed.wait(), 1)
            now = 5
            return set(), tasks
        elif case == "chunk":
            finish()
        else:
            now += timeout
            return set(), tasks
        return await asyncio.wait(tasks, timeout=1, return_when=return_when)

    monkeypatch.setattr(base, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(base, "asyncio", Proxy(create_subprocess_exec=AsyncMock(return_value=proc), wait=wait))
    meta = {}
    result = await base.run_subprocess_streaming_async(
        ["fake"], cwd=".", timeout_sec=3 if case == "wall" else 20,
        idle_timeout_sec=5, cancel_event=cancel, timeout_meta=meta)
    assert result[3:5] == (case in ("idle", "wall"), case == "cancel")
    assert meta["reason"] == (case if case in ("idle", "wall") else None)
    if case == "chunk":
        assert waits == [5, 4] and result[1] == "raw"
    assert stop.is_set()


@pytest.fixture
def room(tmp_path, monkeypatch):
    _, store, _, scheduler, group, adapters = _make_env(tmp_path)
    gid = group.id
    notice = AsyncMock(return_value=None)
    monkeypatch.setattr(scheduler, "_dispatch_goal_admin", notice)
    store.set_group_goal(gid, "original")
    seed = _msg(store, gid, "seed")
    store.advance_cursor(gid, "codex", last_seen_msg_id=seed.id)
    msg = _msg(store, gid, "@codex work")
    try:
        yield SimpleNamespace(s=store, sch=scheduler, gid=gid, msg=msg, seed=seed,
                              adapter=adapters["codex"], notice=notice)
    finally:
        store.close()


async def drain(r):
    async def join():
        while r.sch._bg_tasks:
            await asyncio.gather(*list(r.sch._bg_tasks))
            await asyncio.sleep(0)  # allow done callbacks even if gather returned synchronously
    await asyncio.wait_for(join(), 5)


def queued(r, **kwargs):
    return r.s.create_run(group_id=r.gid, member_id="codex", trigger_msg_id=r.msg.id,
                          chain_id="w3", hop=1, model_used=None, **kwargs)


async def test_recovery(room):
    r = room
    a, b, c = (queued(r) for _ in range(3))
    r.s.update_run(b.id, status="running", pid=12345)
    r.s.update_run(c.id, status="cancelled")
    assert {x["id"] for x in r.s.recover_orphan_runs()} == {a.id, b.id}
    assert all(r.s.get_run(x.id).finished_at and r.s.get_run(x.id).status == "failed" for x in (a, b))
    assert r.s.get_run(c.id).status == "cancelled"
    assert r.s.recover_orphan_runs() == []


@pytest.mark.parametrize("case", ["admin", "roundtable", "disabled", "removed"])
async def test_manual(room, case):
    r = room
    key = "admin_review_hint" if case == "admin" else "roundtable_hint"
    old = queued(r, **{key: "unique_hint_3a"})
    r.s.update_run(old.id, status="failed")
    if case == "disabled":
        r.s.update_member("codex", MemberUpdate(enabled=False))
    if case == "removed":
        r.s.remove_group_member(r.gid, "codex")
    new = await r.sch.retry_run(old.id)
    await drain(r)
    if case in ("disabled", "removed"):
        assert new is None and not r.adapter.calls
    else:
        assert new.retry_of_run_id == old.id
        assert "unique_hint_3a" in r.adapter.calls[0].prompt


@pytest.mark.parametrize("case", ["cancel", "disable", "remove", "goal", "session", "retry"])
async def test_backoff(room, monkeypatch, case):
    r = room
    entered, resume = asyncio.Event(), asyncio.Event()
    calls = []

    async def gate():
        entered.set()
        await asyncio.wait_for(resume.wait(), 3)

    async def timed(awaitable, timeout):
        if timeout not in (0.5, 1.5):
            return await asyncio.wait_for(awaitable, timeout)
        entered.set()
        if case == "cancel":
            return await asyncio.wait_for(awaitable, 3)
        await gate()
        return await asyncio.wait_for(awaitable, 0)

    async def run(req):
        calls.append(req)
        if len(calls) == 1:
            return base.RunResult(ok=False, error_summary="HTTP 503 Service Unavailable")
        return base.RunResult(ok=True, text="ok")

    monkeypatch.setattr(dispatch, "asyncio", Proxy(wait_for=timed))
    r.adapter.run = run
    await r.sch.handle_new_message(r.msg)
    try:
        await asyncio.wait_for(entered.wait(), 3)
        rid = r.s.find_active_run(r.gid, "codex", r.msg.id).id
        if case == "cancel":
            assert await r.sch.cancel_run(rid)
        elif case == "disable":
            r.s.update_member("codex", MemberUpdate(enabled=False))
        elif case == "remove":
            r.s.remove_group_member(r.gid, "codex")
        elif case == "goal":
            r.s.set_group_goal(r.gid, "replacement")
        elif case == "session":
            r.s.reset_member_session(r.gid, "codex")
    finally:
        resume.set()
    await drain(r)
    assert len(calls) == (2 if case == "retry" else 1)
    if case == "cancel":
        assert r.s.get_run(rid).status == "cancelled"
    if case in ("goal", "session", "cancel"):
        r.notice.assert_not_awaited()
    assert r.s.get_group(r.gid).goal_round == int(case == "retry")


@pytest.mark.parametrize("case", ["500", "network", "permission", "exhausted", "goal", "session"])
async def test_failure(room, case):
    r = room
    calls = []

    async def run(req):
        calls.append(req)
        if case == "exhausted":
            assert "argv" not in req.budget_report
            if len(calls) == 1:
                base.cap_prompt_for_windows_argv(req.prompt, lambda text: ["cli", text],
                                                 budget_report=req.budget_report)
                req.on_argv_built()
                req.on_pid(123)
            else:
                meta = r.s.get_run(req.run_id).prompt_meta
                assert meta["stage"] == "started" and meta["argv"] is None
        if case == "goal":
            r.s.set_group_goal(r.gid, "new")
        if case == "session":
            r.s.reset_member_session(r.gid, "codex")
        return base.RunResult(ok=False, error_summary="HTTP 429" if case == "exhausted" else "failed",
                              stderr_text={"500": "assert status == 500", "network": "\u7f51\u7edc\u7528\u4f8b\u5931\u8d25",
                                           "permission": "HTTP 403 forbidden"}.get(case, ""))

    r.adapter.run = run
    await r.sch.handle_new_message(r.msg)
    await drain(r)
    assert len(calls) == (3 if case == "exhausted" else 1)
    assert r.s.get_group(r.gid).goal_round == 0
    ws = r.s.get_worker_session(r.gid, "codex")
    assert ws.last_seen_msg_id == (0 if case == "session" else r.seed.id)
    if case in ("goal", "session"):
        r.notice.assert_not_awaited()
    else:
        err = next(m for m in r.s.list_messages(r.gid) if m.msg_type == "error")
        r.notice.assert_awaited_once()
        assert r.notice.await_args.args[1] == err.id


async def test_prompt_budget_failure_before_spawn(room):
    r = room

    async def run(req):
        base.cap_prompt_for_windows_argv(req.prompt, lambda text: ["cli", text],
                                        max_cmdline_utf16=1, budget_report=req.budget_report)
        raise AssertionError("expected budget error")

    r.adapter.run = run
    await r.sch.handle_new_message(r.msg)
    await drain(r)
    row = r.s.list_runs(r.gid)[0]
    assert row.status == "failed" and row.pid is None
    assert row.prompt_meta["stage"] == "built" and row.prompt_meta["argv"] is None
    assert "AssertionError" not in row.error_summary
