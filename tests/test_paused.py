"""Paused admin regression: temp store, synthetic responses, no live connections."""
import threading, asyncio,time,pytest
from fastapi.testclient import TestClient
from test_auto_batch import RunResult,_app,_settings,GroupUpdate,_wait_until

@pytest.mark.parametrize("mode",["normal","speech","hold","active_goal","manual_batch","busy","strict","all"])
def test_paused_admin(tmp_path,mode):
    calls=[]
    release=threading.Event()
    async def reply(req):
        calls.append(req)
        if mode=="busy" and len(calls)==1:
            while not release.is_set():await asyncio.sleep(.01)
            return RunResult(ok=True,text="prior")
        return RunResult(ok=True,text='ADMIN_REPLY @dsh\n[[ACTION: {"op":"pause_relay","paused":false}]]\n[[GOAL_START: forbidden]]')
    app=_app(_settings(tmp_path,auto_summary_enabled=False,auto_debounce_ms=160,auto_max_wait_ms=500),{'_default':reply})
    with TestClient(app) as c:
        s=app.state.store
        g=s.ensure_default_group().id
        url='/api/groups/'+g
        s.update_group(g,GroupUpdate(admin_member_id='agy',trigger_mode={'strict':'mention','all':'all'}.get(mode,'smart'),access_mode='workspace_write'))
        def send(content,**kw):
            r=c.post(url+'/messages',json={'content':content,**kw})
            assert r.is_success,r.text
            return r.json()['message']['id']
        try:
            if mode=='busy':
                send('PRIOR')
                assert _wait_until(lambda:len(calls)==1)
            if mode=='active_goal':s.set_group_goal(g,'goal')
            c.patch(url,json={'paused':True})
            base=len(calls)
            if mode=='hold':c.post(url+'/speech-window',json={'seconds':0})
            if mode in ('speech','hold','manual_batch'):
                kw={'defer_dispatch':True} if mode=='manual_batch' else {'auto_dispatch':True}
                send('SENTENCE1',**kw)
                mid=send('@agy SENTENCE2',**kw)
                if mode=='hold':
                    time.sleep(.6)
                    assert not calls
                    assert c.post(url+'/speech-window',json={'finish':True}).is_success
                if mode=='manual_batch':
                    assert len(c.post(url+'/dispatch-pending').json()['dispatched_runs'])==1
            else:
                mid=send('@agy question' if mode=='strict' else 'question',auto_dispatch=mode!='normal')
            assert _wait_until(lambda:any(m.reply_to_id==mid and m.sender_id=='agy' for m in s.list_messages(g)))
            assert s.get_group(g).pause_reason=='manual'
            assert s.get_group(g).goal_round==0
            assert len(calls)==base+1
            assert calls[-1].member_id=='agy'
            assert calls[-1].access_mode==('readonly' if mode=='busy' else 'workspace_write')
            if mode in ('speech','hold','manual_batch'):
                assert 'SENTENCE1' in calls[-1].prompt and 'SENTENCE2' in calls[-1].prompt
            assert not s.list_pending_deferred(g)
            assert all(r.member_id=='agy' for r in s.list_runs(g))
            if mode not in ('busy','active_goal'):
                c.patch(url,json={'paused':False})
                time.sleep(.25)
                assert len(calls)==1
        finally:
            release.set()
            _wait_until(lambda:not app.state.scheduler._active_runs)

def test_paused_split_and_no_replay(tmp_path):
    calls=[]
    async def reply(req):
        calls.append(req.member_id)
        return RunResult(ok=True,text='ok')
    app=_app(_settings(tmp_path,auto_summary_enabled=False),{'_default':reply})
    with TestClient(app) as c:
        s=app.state.store
        g=s.ensure_default_group().id
        url='/api/groups/'+g
        s.update_group(g,GroupUpdate(admin_member_id='agy',paused=True,admin_mode='light'))
        def send(text):return c.post(url+'/messages',json={'content':text,'auto_dispatch':True}).json()['message']['id']
        w=send('@dsh WAIT')
        q=send('QUESTION')
        assert _wait_until(lambda:calls==['agy'])
        assert [m.id for m in s.list_pending_deferred(g)]==[w]
        pending=c.get(url+'/pending-dispatch').json()
        assert pending['auto_count']==1 and pending['admin_pending_count']==0
        c.patch(url,json={'paused':False})
        assert _wait_until(lambda:calls==['agy','dsh'])
        assert not s.list_pending_deferred(g)
        assert len([r for r in s.list_runs(g) if r.trigger_msg_id==q])==1
