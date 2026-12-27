"""Draft leases, isolated sessions, manual finish and deferred review."""
import asyncio,time
from test_auto_batch import _app,_settings,_wait_until,GroupUpdate,RunResult
from fastapi.testclient import TestClient

def test_leases(tmp_path):
    calls=[]
    async def reply(req):
        calls.append(req)
        return RunResult(ok=True,text='ok')
    app=_app(_settings(tmp_path,auto_debounce_ms=90,auto_max_wait_ms=230,typing_hold_ms=110),{'_default':reply})
    with TestClient(app) as c:
        s=app.state.store
        g=s.ensure_default_group().id
        other=s.create_thread(g)
        u=f'/api/groups/{g}'
        sc=app.state.scheduler
        def busy(client,active=True):
            assert c.post(u+'/typing',json={'client':client,'active':active}).is_success
        busy('one')
        busy('two')
        assert c.post(u+'/messages',json={'content':'@agy WAIT_FOR_DRAFT','auto_dispatch':True}).is_success
        busy('one',False)
        assert c.post('/api/groups/'+other+'/messages',json={'content':'@agy OTHER','auto_dispatch':True}).is_success
        time.sleep(.6)
        assert len(calls)==1 and calls[0].group_id==other
        busy('two',False)
        assert _wait_until(lambda:len(calls)==2)
        busy('stale')
        c.post(u+'/messages',json={'content':'@agy WAIT_FOR_EXPIRE','auto_dispatch':True})
        time.sleep(.3)
        assert len(calls)==2
        sc._draft_leases[(g,'stale')]=time.monotonic()-1
        assert _wait_until(lambda:len(calls)==3)
        busy('manual')
        c.post(u+'/messages',json={'content':'@agy FINISH_NOW','auto_dispatch':True})
        assert c.post(u+'/speech-window',json={'finish':True}).is_success
        assert _wait_until(lambda:len(calls)==4)

def test_defer_review(tmp_path):
    calls=[]
    async def reply(req):
        calls.append(req.member_id)
        return RunResult(ok=True,text="done")
    app=_app(_settings(tmp_path),{'_default':reply})
    with TestClient(app) as c:
        s=app.state.store
        g=s.ensure_default_group().id
        s.update_group(g,GroupUpdate(admin_member_id='agy',admin_mode='proactive'))
        u=f'/api/groups/{g}'
        c.post(u+'/typing',json={'client':'one','active':True})
        c.post(u+'/messages',json={'content':'@codex test'})
        assert _wait_until(lambda:len(calls)>0)
        time.sleep(.6)
        assert calls==['codex']
        c.post(u+'/typing',json={'client':'one','active':False})
        assert _wait_until(lambda:calls==['codex','agy'])
