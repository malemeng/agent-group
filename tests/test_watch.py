"""Watchdog with real FastAPI, fake stalled adapter and simulated monotonic ages."""
import time, asyncio, threading, pytest
from test_auto_batch import _app, _settings, _wait_until, GroupUpdate, RunResult
from fastapi.testclient import TestClient

@pytest.mark.parametrize('policy',['default','auto','paused','manual','progress','stubborn','light','plan','full'])
def test_watch(tmp_path,policy):
    release=threading.Event()
    calls=[]
    async def answer(req):
        calls.append(req)
        if req.member_id=="codex":
            while not release.is_set():
                if req.cancel_event.is_set() and policy!='stubborn':
                    return RunResult(ok=False,cancelled=True)
                await asyncio.sleep(.01)
        return RunResult(ok=True,text="OK")
    app=_app(_settings(tmp_path,auto_summary_enabled=False,global_concurrency=1 if policy=='full' else 6),{'_default':answer})
    with TestClient(app) as c:
        s=app.state.store
        sc=app.state.scheduler
        g=s.ensure_default_group().id
        other=s.create_thread(g)
        url=f'/api/groups/{g}'
        assert c.patch(url,json={'stall_minutes':2}).status_code==422
        assert s.get_group(g).stall_minutes==0
        s.update_group(g,GroupUpdate(admin_member_id='agy',admin_mode='light' if policy=='light' else 'proactive'))
        if policy!='default':
            assert c.patch(url,json={'stall_minutes':10}).json()['stall_minutes']==10
        assert s.get_group(other).stall_minutes==0
        def send(text,group=g):
            r=c.post(f"/api/groups/{group}/messages",json={'content':text})
            assert r.is_success
            return r.json()['dispatched_runs']
        try:
            if policy=='plan':assert c.post(url+'/plan-mode',json={'enabled':True}).is_success
            first=send('@codex first')[0]['id']
            assert _wait_until(lambda:len(calls)==1)
            h=sc._active_runs[first]
            queued=[send('@codex later')[0]['id'] for _ in range(3)]
            b=send('@codex unrelated',other)[0]['id']
            if policy=='paused':s.update_group(g,GroupUpdate(paused=True))
            def tick():c.portal.call(sc.check_stalled_workers)
            def reasons():return [m.metadata.get("reason") for m in s.list_messages(g)]
            h.progress_at=time.monotonic()-301
            tick()
            assert not h.cancel_event.is_set()
            if policy in ('paused','light','plan'):
                assert 'worker_stall' not in reasons()
            else:
                assert reasons().count('worker_stall')==1
            if policy=='manual':
                send('/停止 '+first,other)
                assert not h.cancel_event.is_set()
                send('/停止 '+first)
            else:
                h.progress_at=time.monotonic()-602
                tick()
                assert not h.cancel_event.is_set()
                if h.warned_at is not None:h.warned_at-=305
                if policy=='progress':
                    c.portal.call(calls[0].on_stream,{'phase':'工具调用','draft_text':'PROGRESS'})
                    assert h.warned_at is None
                tick();tick()
            if policy in ('auto','manual','full'):
                assert _wait_until(lambda:s.get_run(first).status=='cancelled')
                assert _wait_until(lambda:s.get_run(queued[0]).status=='running')
                if policy!='manual':
                    assert reasons().count('stall_stop')==1
                    assert 'stall_cancelled' in reasons()
            elif policy=='stubborn':
                assert h.cancel_event.is_set()
                h.stall_stop_at-=31
                tick();tick()
                assert reasons().count('stall_unconfirmed')==1
                assert s.get_run(queued[0]).status=='queued'
            else:
                assert not h.cancel_event.is_set()
            assert s.get_run(b).status in ('queued','running')
            assert all(s.get_run(r).status in ('queued','running') for r in queued)
        finally:
            s.update_group(g,GroupUpdate(admin_mode='light'))
            release.set()
            _wait_until(lambda:not sc._active_runs)
