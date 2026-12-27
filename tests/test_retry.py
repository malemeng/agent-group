import asyncio,time,base64,json
from pathlib import Path
from unittest.mock import AsyncMock
from fastapi.testclient import TestClient
from agent_group.adapters import qoder_cli as q
from agent_group.api import create_app
from agent_group.models import MemberCreate,Attachment
from agent_group.config import AppSettings

def test_retry(tmp_path,monkeypatch):
    calls=[]
    async def capture(argv,**kwargs):
        images=[Path(argv[i+1]).name for i,x in enumerate(argv) if x=='--attachment']
        calls.append(images)
        await asyncio.sleep(.3)
        await kwargs['on_stdout_line'](json.dumps({'type':'result','subtype':'success','result':'OK','session_id':'fake-session'}))
        return 0,'','',False,False,10
    monkeypatch.setattr(q,'discover_qoder_cli_exe',lambda:'fixture')
    monkeypatch.setattr(q,'run_subprocess_streaming_async',capture)
    app=create_app(AppSettings(data_dir=tmp_path/'data',web_dir=tmp_path/'web',auto_summary_enabled=False),adapters={'qoder_cli':q.QoderCliAdapter()})
    app.state.scheduler.probe_all=AsyncMock(return_value=[])
    with TestClient(app) as c:
        s=app.state.store
        s.create_member(MemberCreate(id='qtest',display_name='Test',harness='qoder_cli',model='Kimi-K3.2-Flash'))
        gid=s.ensure_default_group().id
        s.add_group_member(gid,'qtest')
        def message(nums):
            ids=[]
            for i in nums:
                p=tmp_path/f'{i}.png'
                p.write_bytes(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="))
                a=s.create_attachment(Attachment(id=f'att-{i}',group_id=gid,original_name=p.name,storage_path=str(p),mime_type='image/png',sha256=str(i),created_at='2026-01-01T00:00:00Z'))
                ids.append(a.id)
            return s.append_message(group_id=gid,sender_id='user',sender_type='human',content='@qtest test',chain_id='chain',attachment_ids=ids)
        message(range(6))
        m=message([])
        r=s.create_run(group_id=gid,member_id='qtest',trigger_msg_id=m.id,chain_id='chain',hop=0)
        s.update_run(r.id,status='failed',error_summary='Qoder exit 1')
        message(range(6,12))
        url='/api/runs/'+r.id+'/retry'
        resp=c.post(url)
        assert resp.status_code==200,resp.text
        rid=resp.json()['id']
        dup=c.post(url).json()
        assert dup.get('deduped') and dup['id']==rid
        for _ in range(900):
            if rid not in app.state.scheduler._active_runs:break
            time.sleep(.05)
        rr=s.get_run(rid)
        print('retry',rr.status,rr.error_summary,'deduped',dup['deduped'],'calls',calls)
        assert rr.status=='succeeded' and rr.retry_of_run_id==r.id and s.get_run(r.id).status=='failed'
        assert calls==[[f'{i}.png' for i in range(1,6)]]

def test_retry_display():
    import subprocess
    src=Path('web/app.js').read_text(encoding='utf8')
    js=src[src.index('  async function triggerRetry'):src.index('  function memberById')]
    subprocess.run(['node','-e',js+"""
    const assert=require('assert'),state={retryingRuns:new Map()};
    let msg, result;
    const api=async()=>result,syncRetryButtons=()=>{},showToast=s=>msg=s;
    const $=()=>({classList:{contains:()=>false}}),setTimeout=()=>{};
    (async()=>{
        for(const status of ['queued','running']){
            result={deduped:true,status};
            assert.strictEqual(await triggerRetry('x'),false);
            assert(!state.retryingRuns.has('x'));
            assert(msg.includes(status==='queued'?'排队':'运行'));
        }
        result={status:'queued'};
        assert.strictEqual(await triggerRetry('x'),true);
        assert.strictEqual(state.retryingRuns.get('x'),'done');
    })()
    """],check=True)
