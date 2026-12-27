"""Qoder contract regressions. Only temporary files and simulated CLI output."""
import asyncio,json,sys,types,time
from unittest.mock import AsyncMock
import pytest
from fastapi.testclient import TestClient
from agent_group.adapters import qoder_cli as q
from agent_group.adapters import models_catalog as catalog
from agent_group.adapters.base import RunRequest, run_subprocess_streaming_async
from agent_group.api import create_app
from agent_group.models import GroupUpdate, MemberCreate
from agent_group.config import AppSettings

def req(tmp, **kw):
    return RunRequest(run_id="x",group_id="g",member_id="q",prompt="中文 "+("a"*50000),cwd=tmp,**kw)

def messages(sid="s-1"):
    return [
        {'type':'system','session_id':sid},
        {'type':'user','isReplay':True,'message':{'content':'IGNORE_USER'}},
        {'type':'assistant','parent_tool_use_id':'sub','session_id':'sub-1','message':{'content':'IGNORE_CHILD'}},
        {'type':'assistant','message':{'content':[{'type':'thinking','thinking':'IGNORE_SECRET'}]}},
        {'type':'stream_event','event':{'type':'content_block_delta','delta':{'type':'text_delta','text':'正在分析'}}},
        {'type':'assistant','message':{'content':[{'id':'tool1','type':'tool_use','name':'Read','input':{'path':'IGNORE_PATH'}}]}},
        {'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':'tool1','content':'IGNORE_OUTPUT'}]}},
        {'type':'assistant','message':{'content':[{'type':'text','text':'FINAL'}]}},
        {'type':'result','session_id':sid,'subtype':'success','is_error':False,'result':'FINAL','usage':{'input_tokens':18,'output_tokens':7,'cache_read_input_tokens':4}},
    ]

@pytest.mark.asyncio
async def test_stream_real_subprocess(tmp_path,monkeypatch):
    prog=tmp_path/'fixture.py'
    prog.write_text("import sys,json\ns=sys.stdin.buffer.read().decode('utf8')\nassert s.startswith('中文 ') and len(s)>50000\nprint('startup noise')\nfor row in "+repr(messages())+": print(json.dumps(row),flush=True)",encoding='utf8')
    monkeypatch.setattr(q,'discover_qoder_cli_exe',lambda:'fixture.exe')
    async def run(argv,**kw):
        assert '--output-format' in argv and 'stream-json' in argv and '中文' not in str(argv)
        return await run_subprocess_streaming_async([sys.executable,'-B',str(prog)],**kw)
    monkeypatch.setattr(q,'run_subprocess_streaming_async',run)
    events=[]
    r=await q.QoderCliAdapter().run(req(tmp_path,on_stream=events.append))
    assert r.ok and r.text==r.stdout_text=='FINAL' and r.session_id=='s-1'
    assert 'IGNORE' not in str(events)+str(r)
    assert (r.input_tokens,r.output_tokens,r.cache_read_tokens)==(18,7,4)
    assert r.trace[0]['status']=='done'
    assert any(e['draft_text']=='正在分析' for e in events)

@pytest.mark.parametrize("mode",['readonly','workspace_write','full_access'])
def test_args(tmp_path,mode):
    image=tmp_path/'图片 1.png'
    image.write_bytes(b'example')
    att=types.SimpleNamespace(extracted_meta={'is_image':True},mime_type='image/png',storage_path=str(image),original_name=image.name)
    a=q.QoderCliAdapter()._build_argv("fixture",req(tmp_path,access_mode=mode,workspace_path=str(tmp_path),session_id="abc",model="Qwen4-Max",attachments=[att]))
    assert a[a.index("--resume")+1]=="abc" and "--continue" not in a
    assert a[a.index("--attachment")+1]==str(image) and "Qwen4-Max" in a
    assert not any('bypass' in s or 'dangerously' in s for s in a)
    if mode=='readonly':assert a[a.index('--tools')+1]=='' and '--strict-mcp-config' in a
    if mode=='workspace_write':assert 'Bash' not in a[a.index('--tools')+1]
    if mode=='full_access':assert 'auto' in a
    with pytest.raises(ValueError):
        q.QoderCliAdapter()._build_argv("fixture",req(tmp_path,model="--bad-flag"))

@pytest.mark.parametrize('case',['empty','auth','gone','partial','mismatch','wrong','cancel','timeout','limited','failed'])
@pytest.mark.asyncio
async def test_failure(tmp_path,monkeypatch,case):
    monkeypatch.setattr(q,'discover_qoder_cli_exe',lambda:'fixture.exe')
    async def worker(args,**kw):
        for item in {'partial':messages()[:-1],'wrong':[dict(messages()[-1],is_error=True)],'mismatch':messages('s-2'),'failed':messages()}.get(case,[]):
            await kw['on_stdout_line'](json.dumps(item))
        err={'auth':'Not logged in · Please run /login','gone':'Error: Session not found: s-1','partial':'Error: Session not found: s-1','limited':'429 rate limit'}.get(case,'')
        return int(case!='empty'),'IGNORE_RAW',err,case=='timeout',case=='cancel',3
    monkeypatch.setattr(q,'run_subprocess_streaming_async',worker)
    r=await q.QoderCliAdapter().run(req(tmp_path,session_id="s-1"))
    assert not r.ok and r.retry_blocked and r.session_invalid==(case=='gone')
    assert r.cancelled==(case=='cancel') and r.timed_out==(case=='timeout') and r.auth_blocked==(case=='auth')
    assert 'IGNORE_RAW' not in str(r)

def test_models(monkeypatch):
    monkeypatch.setattr(catalog,'discover_qoder_cli_exe',lambda:'fixture')
    monkeypatch.setattr(catalog.subprocess,'run',lambda *a,**k:types.SimpleNamespace(stdout='MODEL\nQwen4-Max\nQwen4-Max\nMiMo-V2.6-Pro\nnot logged in\n',returncode=0))
    assert [m.id for m in catalog.list_qoder_models()]==['Qwen4-Max','MiMo-V2.6-Pro']

def test_threads_and_plan(tmp_path,monkeypatch):
    calls=[]
    monkeypatch.setattr(q,'discover_qoder_cli_exe',lambda:'fixture')
    async def worker(args,**kw):
        calls.append(args)
        sid=args[args.index('--resume')+1] if '--resume' in args else 'id-'+str(len(calls))
        for item in messages(sid): await kw['on_stdout_line'](json.dumps(item))
        return 0,'','',False,False,10
    monkeypatch.setattr(q,'run_subprocess_streaming_async',worker)
    app=create_app(AppSettings(data_dir=tmp_path/'data',web_dir=tmp_path/'web',auto_summary_enabled=False),adapters={'qoder_cli':q.QoderCliAdapter()})
    app.state.scheduler.probe_all=AsyncMock(return_value=[])
    with TestClient(app) as c:
        s=app.state.store
        s.create_member(MemberCreate(id='qtest',display_name='Test',harness='qoder_cli'))
        root=s.ensure_default_group().id
        s.add_group_member(root,'qtest')
        other=s.create_thread(root)
        def send(gid):
            data=c.post('/api/groups/'+gid+'/messages',json={'content':'@qtest test'}).json()
            rid=data['dispatched_runs'][0]['id']
            for _ in range(150):
                if rid not in app.state.scheduler._active_runs:break
                time.sleep(.02)
            r=s.get_run(rid)
            assert r.status=='succeeded',r.error_summary
        send(root);send(other);send(root);send(other)
        assert all('--resume' not in x for x in calls[:2])
        assert 'id-1' in calls[2] and 'id-2' in calls[3]
        assert c.post('/api/groups/'+root+'/plan-mode',json={'enabled':True}).is_success
        send(root)
        assert '--no-session-persistence' in calls[-1] and '--resume' not in calls[-1]
        assert s.get_worker_session(root,'qtest').native_session_id=='id-1'
        assert c.post('/api/groups/'+root+'/plan-mode',json={'enabled':False}).is_success
        s.update_group(root,GroupUpdate(access_mode='full_access'))
        send(root)
        assert '--resume' not in calls[-1]
