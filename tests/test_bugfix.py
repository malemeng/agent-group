from agent_group.store import GroupStore
from agent_group.models import GroupCreate, GroupUpdate, MemberCreate
from agent_group.adapters.qoder_cli import QoderCliAdapter, RunRequest
from types import SimpleNamespace
import pytest, subprocess

@pytest.fixture
def db(tmp_path):
    s=GroupStore(tmp_path/'db.sqlite')
    for mid in ['alice','bob']:
        s.create_member(MemberCreate(id=mid,display_name=mid,harness='codex'))
    yield s
    s.close()

def test_empty(db):
    g=db.create_group(GroupCreate(name='empty',member_ids=[]))
    db.close()
    reopened=GroupStore(db.db_path)
    assert not reopened.list_group_members(g.id)
    reopened.close()

def test_admin(db):
    g=db.create_group(GroupCreate(name='goal'))
    db.set_group_goal(g.id,'task',admin_member_id='alice')
    assert not db.get_group(db.create_thread(g.id)).admin_member_id

@pytest.mark.parametrize('legacy',[True,False])
def test_roundtrip(db,legacy):
    gid=db.create_group(GroupCreate(name='test',member_ids=['alice'])).id
    db.edit_thread(gid,dict(title='custom',pinned=True))
    db.set_setting("speech-window:"+gid,0)
    db.set_plan_mode(gid,True)
    assert db.get_group(gid).plan_mode
    db.update_group(gid,GroupUpdate(stall_minutes=15,auto_extend_limit=2))
    def say(text,**meta):
        return db.append_message(group_id=gid,sender_id='user',sender_type='human',content=text,chain_id='test',metadata=meta)
    old=db.clear_context(gid,say('old').id)
    say('new',deferred_dispatch=True,auto_dispatch=True)
    b=db.export_group_bundle(gid)
    if legacy:b.pop('context_floor')
    new=db.import_group_bundle(b)
    assert [m.id for m in db.list_group_members(new.id)]==['alice']
    assert new.plan_mode and new.stall_minutes==15 and new.auto_extend_limit==2
    assert db.get_setting("speech-window:"+new.id)==0
    assert db.thread_info(new.id)['title']=='custom'
    floor=db.context_floor(new.id)
    assert floor>old and floor==new.summary_upto_msg_id
    assert [m.content for m in db.list_messages(new.id,after_id=floor)]==['new']
    assert not db.list_pending_deferred(new.id)
    db.delete_group(new.id)
    assert db.get_setting("speech-window:"+new.id) is None

def pictures(root):
    import base64
    result=[]
    for i in range(6):
        path=root/f'{i}.png'
        path.write_bytes(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="))
        result.append(SimpleNamespace(extracted_meta={},mime_type='image/png',storage_path=str(path),original_name=path.name))
    return RunRequest(run_id='test',group_id='test',member_id='q',cwd=root,prompt='Reply only OK.',ephemeral=True,model='Kimi-K3.2-Flash',timeout_sec=45,attachments=result)

def test_limit(tmp_path):
    req=pictures(tmp_path)
    notices=[]
    argv=QoderCliAdapter()._build_argv('cli',req,notices=notices)
    assert len(notices)==1 and '最近 5 张' in notices[0]
    assert [argv[i+1] for i,x in enumerate(argv) if x=='--attachment']==[a.storage_path for a in req.attachments[1:]]

def test_seen():
    from pathlib import Path
    src=Path('web/app.js').read_text(encoding='utf8')
    js=src[src.index('  function threadSeen'):src.index('  async function openThread')]
    subprocess.run(['node','-e',js+"""
    const loadedGroupId='a', g={id:'a',last_message:{id:3}}, seen=new Map();
    const localStorage={getItem:k=>seen.get(k)??null,setItem:(k,v)=>seen.set(k,v)};
    const document={hidden:true,hasFocus:()=>true}, $=()=>({classList:{contains:()=>true}});
    if(!threadSeen(g)) throw Error('hidden');
    document.hidden=false;
    if(threadSeen(g)) throw Error('visible');
    g.last_message.id++;
    document.hasFocus=()=>false;
    if(!threadSeen(g)) throw Error('blur');
    """],check=True)
