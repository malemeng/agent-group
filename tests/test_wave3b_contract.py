"""Isolated contracts for summary cursors and session rotation."""
import asyncio
from unittest.mock import AsyncMock

import pytest
from agent_group.adapters.base import RunResult
from test_nl_actions import _make_env as _original_make_env
from test_wave3a_runtime import _msg


@pytest.fixture(autouse=True)
def close_isolated_stores(monkeypatch):
    stores = []
    def make_env(*args, **kwargs):
        env = _original_make_env(*args, **kwargs)
        stores.append(env[1])
        return env
    monkeypatch.setitem(globals(), '_make_env', make_env)
    try:
        yield
    finally:
        for store in stores:
            store.close()


def test_batches_freeze_upper_bound(tmp_path):
    _, store, _, scheduler, group, _ = _make_env(tmp_path)
    first = _msg(store, group.id, 'a' * 20000)
    late = _msg(store, group.id, 'late')
    batches = list(scheduler._summary_batches(group, first.id))
    assert ''.join(m.content for b in batches for m in b) == 'a' * 20000
    assert max(m.id for b in batches for m in b) == first.id
    assert [m.id for m in store.summary_batch(group.id, first.id, late.id)] == [late.id]


def test_summary_cas_rejects_both_conflicts(tmp_path):
    _, store, _, _, group, _ = _make_env(tmp_path)
    m = _msg(store, group.id, 'first')
    assert store.save_summary_cas(group.id, 0, '', m.id, 'new')
    assert not store.save_summary_cas(group.id, 0, '', m.id + 1, 'stale')
    assert not store.save_summary_cas(group.id, m.id, '', m.id + 1, 'stale')
    assert store.get_group(group.id).summary == 'new'


def test_compact_epoch_and_stale_writer(tmp_path):
    _, store, _, _, group, _ = _make_env(tmp_path)
    m = _msg(store, group.id, 'first')
    assert store.save_summary_cas(group.id, 0, '', m.id, 'summary')
    session = store.advance_cursor(group.id, 'agy', last_seen_msg_id=m.id,
        native_session_id='old', header_hash='h', ws_tree_hash='w',
        inc_turns=1, last_input_tokens=80000)
    assert store.auto_compact(group.id, 'agy', expected_epoch=session.session_epoch,
                              expected_turn=session.turn_count, summary_upto=m.id)
    s = store.get_worker_session(group.id, 'agy')
    assert s.session_epoch == session.session_epoch + 1
    assert s.last_seen_msg_id == m.id and s.last_input_tokens == 0
    assert s.native_session_id is None and s.header_hash is None and s.ws_tree_hash is None
    store.advance_cursor(group.id, 'agy', last_seen_msg_id=m.id + 1,
                         native_session_id='stale', expected_epoch=session.session_epoch)
    s = store.get_worker_session(group.id, 'agy')
    assert s.native_session_id is None and s.last_seen_msg_id == m.id


@pytest.mark.parametrize('outcome', ['failure', 'cancel', 'stale'])
@pytest.mark.asyncio
async def test_summary_failure_does_not_rotate(tmp_path, monkeypatch, outcome):
    settings, store, _, scheduler, group, _ = _make_env(tmp_path)
    m = _msg(store, group.id, 'first')
    session = store.advance_cursor(group.id, 'agy', last_seen_msg_id=m.id,
        native_session_id='old', inc_turns=1, last_input_tokens=80000)
    async def fail(*args, **kwargs):
        if outcome == 'cancel':
            raise asyncio.CancelledError()
        raise RuntimeError(outcome)
    monkeypatch.setattr(scheduler, 'summarize_group', fail)
    monkeypatch.setattr(store, 'auto_compact', AsyncMock())
    if outcome == 'cancel':
        with pytest.raises(asyncio.CancelledError):
            await scheduler._maybe_compact(session)
    else:
        await scheduler._maybe_compact(session)
    store.auto_compact.assert_not_called()


@pytest.mark.asyncio
async def test_summary_late_message_event(tmp_path):
    _, store, _, scheduler, group, adapters = _make_env(tmp_path)
    first = _msg(store, group.id, 'first')
    entered, proceed = asyncio.Event(), asyncio.Event()
    async def run(req):
        entered.set()
        await proceed.wait()
        return RunResult(ok=True, text='summary')
    adapters['agy'].run = run
    task = asyncio.create_task(scheduler.summarize_group(group.id, 'agy', automatic=True))
    await asyncio.wait_for(entered.wait(), 3)
    late = _msg(store, group.id, 'late')
    proceed.set()
    await asyncio.wait_for(task, 3)
    assert store.get_group(group.id).summary_upto_msg_id == first.id
    assert [m.id for m in store.summary_batch(group.id, first.id, late.id)] == [late.id]


def test_outdated_summary_blocks_rotation(tmp_path):
    _, store, _, _, group, _ = _make_env(tmp_path)
    first = _msg(store, group.id, 'first')
    assert store.save_summary_cas(group.id, 0, '', first.id, 'summary')
    session = store.advance_cursor(group.id, 'agy', last_seen_msg_id=first.id,
        native_session_id='old', inc_turns=1, last_input_tokens=80000)
    for i in range(21):
        _msg(store, group.id, str(i))
    assert not store.auto_compact(group.id, 'agy', expected_epoch=session.session_epoch,
                                  expected_turn=session.turn_count, summary_upto=first.id)
    assert store.get_worker_session(group.id, 'agy').native_session_id == 'old'


@pytest.mark.asyncio
async def test_real_summary_failure_and_active_run_blocks_rotation(tmp_path):
    _, store, _, scheduler, group, adapters = _make_env(tmp_path)
    first = _msg(store, group.id, 'first')
    assert store.save_summary_cas(group.id, 0, '', first.id, 'prior')
    _msg(store, group.id, 'new')
    session = store.advance_cursor(group.id, 'agy', last_seen_msg_id=first.id,
        native_session_id='old', inc_turns=1, last_input_tokens=80000)
    entered, proceed = asyncio.Event(), asyncio.Event()
    async def run(req):
        entered.set()
        await proceed.wait()
        return RunResult(ok=False, error_summary='failed')
    adapters['agy'].run = run
    task = asyncio.create_task(scheduler.summarize_group(group.id, 'agy', automatic=True))
    await asyncio.wait_for(entered.wait(), 3)
    assert not store.auto_compact(group.id, 'agy', expected_epoch=session.session_epoch,
                                  expected_turn=session.turn_count, summary_upto=first.id)
    proceed.set()
    with pytest.raises(RuntimeError):
        await asyncio.wait_for(task, 3)
    assert store.get_group(group.id).summary == 'prior'
    assert store.get_group(group.id).summary_upto_msg_id == first.id
    assert store.get_worker_session(group.id, 'agy').native_session_id == 'old'


@pytest.mark.asyncio
async def test_auto_summary_commits_per_batch_on_cancel_and_no_draft_stream(tmp_path):
    _, store, bus, scheduler, group, adapters = _make_env(tmp_path)
    # Build two separate full-message batches (>18k total, each <18k).
    m1 = _msg(store, group.id, 'a' * 12000)
    m2 = _msg(store, group.id, 'b' * 12000)
    stream_events = []
    orig_publish = bus.publish

    async def spy_publish(event, data, group_id=None):
        if event == 'run_stream':
            stream_events.append(data)
        return await orig_publish(event, data, group_id=group_id)

    bus.publish = spy_publish
    calls = []

    async def run(req):
        calls.append(req)
        assert req.on_stream is None
        if len(calls) == 1:
            return RunResult(ok=True, text='batch1-summary')
        # Cancel during second batch; first batch must already be persisted.
        req.cancel_event.set()
        return RunResult(ok=False, cancelled=True)

    adapters['agy'].run = run
    with pytest.raises(RuntimeError, match='已取消'):
        await scheduler.summarize_group(group.id, 'agy', automatic=True)
    g = store.get_group(group.id)
    assert g.summary == 'batch1-summary'
    assert g.summary_upto_msg_id == m1.id
    assert m2.id > g.summary_upto_msg_id
    assert stream_events == []


@pytest.mark.asyncio
async def test_auto_summary_yields_when_run_queued_and_avoids_admin(tmp_path):
    from agent_group.models import GroupUpdate
    settings, store, _, scheduler, group, adapters = _make_env(tmp_path)
    settings.summary_message_budget = 1
    store.update_group(group.id, GroupUpdate(admin_member_id='agy'))
    m1 = _msg(store, group.id, 'a' * 12000)
    _msg(store, group.id, 'b' * 12000)
    picked = []

    async def fake_summarize(gid, mid=None, *, automatic=False):
        picked.append((mid, automatic))
        return None

    orig = scheduler.summarize_group
    scheduler.summarize_group = fake_summarize
    sess = store.advance_cursor(group.id, 'agy', last_seen_msg_id=m1.id, inc_turns=1)
    await scheduler._maybe_compact(sess)
    assert picked and picked[0][0] != 'agy' and picked[0][1] is True

    # Restore and verify batch loop yields after committing batch 1 if another run queues on chosen.
    scheduler.summarize_group = orig
    calls = 0

    async def run(req):
        nonlocal calls
        calls += 1
        scheduler._member_runs.setdefault((group.id, 'agy'), {})['queued-human-run'] = 'queued'
        return RunResult(ok=True, text='batch1-yielded')

    adapters['agy'].run = run
    await scheduler.summarize_group(group.id, 'agy', automatic=True)
    assert calls == 1
    assert store.get_group(group.id).summary == 'batch1-yielded'
    assert store.get_group(group.id).summary_upto_msg_id == m1.id


@pytest.mark.asyncio
async def test_auto_summary_split_long_message_cancel_does_not_commit_partial(tmp_path):
    _, store, _, scheduler, group, adapters = _make_env(tmp_path)
    # Single >18k message splits into multiple 8000-char fragments with the same message id.
    _msg(store, group.id, 'x' * 20000)
    calls = 0

    async def run(req):
        nonlocal calls
        calls += 1
        if calls == 1:
            return RunResult(ok=True, text='partial-fragment-summary')
        req.cancel_event.set()
        return RunResult(ok=False, cancelled=True)

    adapters['agy'].run = run
    with pytest.raises(RuntimeError, match='已取消'):
        await scheduler.summarize_group(group.id, 'agy', automatic=True)
    g = store.get_group(group.id)
    assert calls == 2
    assert g.summary == ''
    assert g.summary_upto_msg_id == 0


@pytest.mark.asyncio
async def test_auto_summary_backoff_on_cancel_and_admin_deprioritized_over_openai_compat(tmp_path):
    from agent_group.models import GroupUpdate, MemberUpdate
    settings, store, _, scheduler, group, _ = _make_env(tmp_path)
    settings.summary_message_budget = 1
    # Make admin use openai_compat; non-admin must STILL be preferred over admin.
    store.update_member('agy', MemberUpdate(harness='openai_compat'))
    store.update_group(group.id, GroupUpdate(admin_member_id='agy'))
    last = None
    for i in range(3):
        last = _msg(store, group.id, f'm{i}')
    picked = []

    async def cancel_sum(gid, mid=None, *, automatic=False):
        picked.append(mid)
        raise asyncio.CancelledError()

    scheduler.summarize_group = cancel_sum
    sess = store.advance_cursor(group.id, 'agy', last_seen_msg_id=last.id, inc_turns=1)
    with pytest.raises(asyncio.CancelledError):
        await scheduler._maybe_compact(sess)
    assert picked and picked[0] != 'agy'

    # Even after 12 new messages, unconditional backoff after CancelledError blocks immediate retry.
    for i in range(12):
        last = _msg(store, group.id, f'burst-{i}')
    await scheduler._maybe_compact(sess)
    assert len(picked) == 1
