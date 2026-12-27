"""Plan mode contracts, isolated adapters & DB."""
import time,threading,asyncio
from pathlib import Path
from fastapi.testclient import TestClient
from test_auto_batch import _app,_settings,RunResult,GroupUpdate,_wait_until
from agent_group.store import GroupStore
import pytest

@pytest.mark.parametrize("mode",["readonly","workspace_write","full_access"])
def test_plan(tmp_path,mode):
    calls=[]
    async def reply(req):
        calls.append(req)
        if '【计划模式' in req.prompt:
            return RunResult(ok=True,text='计划一：检查需求 @codex\n[[ACTION: {"op":"update_group","name":"BAD"}]]\n[[GOAL_START: BAD]]',session_id='must-not-save')
        return RunResult(ok=True,text='work ok')
    app=_app(_settings(tmp_path,auto_summary_enabled=False),{'_default':reply})
    app.state.scheduler.adapters['agy'].supports_session_resume=True
    with TestClient(app) as c:
        s=app.state.store
        root=s.ensure_default_group().id
        gid=s.create_thread(root)
        u='/api/groups/'+gid
        s.update_group(gid,GroupUpdate(access_mode=mode,admin_member_id='agy',admin_mode='proactive'))
        s.advance_cursor(gid,'agy',last_seen_msg_id=0,native_session_id='old',harness='agy')
        assert c.post(u+'/plan-mode',json={'enabled':True}).json()['plan_mode']
        assert not s.get_group(root).plan_mode
        assert c.post(u+'/messages',json={'content':'wrong','expected_plan_mode':False}).status_code==409
        assert c.post(u+'/goal',json={'goal':'bad'}).status_code==409
        assert c.post(u+'/roundtable',json={}).status_code==409
        assert c.post(u+'/admin/nudge').status_code==409
        for n,text in enumerate(['目标：实际修改工作区','同意，开始执行','/停止 全部'],1):
            res=c.post(u+'/messages',json={'content':text,'auto_dispatch':True,'expected_plan_mode':True})
            assert res.status_code==200,res.text
            assert _wait_until(lambda:len(calls)>=n and not app.state.scheduler._active_runs)
            assert len(calls)==n
            req=calls[-1]
            assert req.access_mode=='readonly' and req.session_id is None
            assert not req.extra_env.get('AGENT_GROUP_RUN_TOKEN')
            assert '【计划模式' in req.prompt and 'nl_actions_v1' not in req.prompt
            msg=s.list_messages(gid)[-1]
            assert msg.metadata['channel']=='plan' and not msg.mentions and '[[ACTION' not in msg.content and 'GOAL_START' not in msg.content
            assert not s.get_group(gid).active_goal and s.get_group(gid).name!='BAD'
            assert s.get_worker_session(gid,'agy').native_session_id=='old'
        assert s.get_group(gid).access_mode==mode
        assert not c.post(u+'/messages',json={'content':'@dsh 不应执行'}).json()['dispatched_runs']
        assert len(calls)==3
        assert c.post(u+'/plan-mode',json={'enabled':False}).is_success
        assert c.post(f'/api/messages/{msg.reply_to_id}/rerun').status_code==409
        assert c.post(f'/api/runs/{req.run_id}/retry').status_code==409
        assert len(calls)==3
        c.post(u+'/messages',json={'content':'按上面的计划执行','expected_plan_mode':False})
        assert _wait_until(lambda:len(calls)==4 and not app.state.scheduler._active_runs)
        assert calls[-1].access_mode==mode

def test_pending_and_persistence(tmp_path):
    async def ok(req):return RunResult(ok=True,text='proposal')
    app=_app(_settings(tmp_path),{'_default':ok})
    with TestClient(app) as c:
        s=app.state.store
        db=Path(s._conn.execute('pragma database_list').fetchone()[2])
        gid=s.ensure_default_group().id
        u='/api/groups/'+gid
        assert c.post(u+'/plan-mode',json={'enabled':True},headers={'sec-fetch-site':'cross-site'}).status_code==403
        assert c.post(u+'/plan-mode',json={'enabled':True}).is_success
        c.post(u+'/messages',json={'content':'x','defer_dispatch':True})
        assert c.post(u+'/plan-mode',json={'enabled':False}).status_code==409
    s=GroupStore(db)
    assert s.get_group(gid).plan_mode
    s.close()
