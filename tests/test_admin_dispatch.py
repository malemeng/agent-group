"""Run via pytest with src and tests on PYTHONPATH. Temporary SQLite + fake workers only."""
import asyncio,threading,time
import pytest
from fastapi.testclient import TestClient
from test_auto_batch import _app, _settings, _wait_until, RunResult, GroupUpdate

@pytest.mark.parametrize("limit",[2,6])
def test_busy_admin_route(tmp_path,limit):
    calls=[]
    release=threading.Event()
    async def answer(req):
        calls.append((req.member_id,req.prompt,app.state.scheduler.get_active_slots()))
        if req.member_id!='agy':
            while not release.is_set() and not req.cancel_event.is_set():
                await asyncio.sleep(.02)
        return RunResult(ok=True,text='ACK_'+req.member_id,duration_ms=2)
    app=_app(_settings(tmp_path,auto_debounce_ms=90,auto_max_wait_ms=300,global_concurrency=limit,auto_summary_enabled=False),{"_default":answer})
    with TestClient(app) as c:
        store=app.state.store
        sched=app.state.scheduler
        gid=store.ensure_default_group().id
        store.update_group(gid,GroupUpdate(admin_member_id='agy',trigger_mode='smart'))
        base=f'/api/groups/{gid}/messages'
        def send(text):
            r=c.post(base,json={'content':text,'auto_dispatch':True})
            assert r.status_code==200
            return r.json()['message']['id']
        def runs(i):return [r for r in store.list_runs(gid) if r.trigger_msg_id==i]
        def status(i,st):return any(r.status==st for r in runs(i))
        def expect_admin(i):
            assert _wait_until(lambda:status(i,'succeeded'),timeout=3), [(r.member_id,r.status) for r in runs(i)]
            assert [r.member_id for r in runs(i)]==['agy']
            assert any(m.sender_id=='agy' and m.reply_to_id==i for m in store.list_messages(gid))
            assert status(first,'running') and status(old,'queued')
        try:
            first=send('@dsh 慢任务')
            assert _wait_until(lambda:status(first,'running') and len(calls)>0)
            assert c.delete(f'/api/groups/{gid}').status_code == 409
            old=send('@dsh 这个稍后再查')
            assert _wait_until(lambda:status(old,'queued'))
            second=send('@codex 独立执行')
            assert _wait_until(lambda:len(runs(second))==1)
            assert [r.member_id for r in runs(second)]==['codex']
            assert _wait_until(lambda:status(second,'queued' if limit==2 else 'running'))
            start=time.monotonic()
            plain=send('请汇报两项任务进度')
            expect_admin(plain)
            print('limit',limit,'admin completed in ms',round((time.monotonic()-start)*1000))
            assert any('成员状态快照' in p and 'dsh：执行中' in p for who,p,_ in calls if who=='agy')
            explicit=send('@agy 请你回复')
            expect_admin(explicit)
            direct=send('@codex 另一个任务')
            follow=send('没有指定成员')
            expect_admin(follow)
            assert [r.member_id for r in runs(direct)]==['codex']
            assert max(n for _,_,n in calls)<=limit
            assert _wait_until(lambda:not sched._member_runs.get((gid,'agy')))
            async def check():
                h=sched._active_runs[runs(first)[0].id]
                h.progress_at=time.monotonic()-301
                await sched.check_stalled_workers()
                await sched.check_stalled_workers()
            c.portal.call(check)
            reports=lambda:[r for r in store.list_runs(gid) if r.chain_id.startswith('watch-')]
            assert _wait_until(lambda:len(reports())==1 and reports()[0].status=='succeeded')
            assert reports()[0].member_id=='agy'
            assert any('进度巡检' in p for who,p,_ in calls if who=='agy')
            assert status(first,'running') and status(old,'queued')
            print('PASS original queued worker retained, explicit named only, burst routing, one watchdog')
        finally:
            store.update_group(gid,GroupUpdate(admin_mode='light'))
            release.set()
            _wait_until(lambda:not sched._active_runs,timeout=4)

def test_strict_and_unavailable(tmp_path):
    async def reply(req):return RunResult(ok=True,text='OK')
    app=_app(_settings(tmp_path),{'_default':reply})
    with TestClient(app) as c:
        s=app.state.store
        gid=s.ensure_default_group().id
        url=f"/api/groups/{gid}/messages"
        s.update_group(gid,GroupUpdate(admin_member_id="agy",trigger_mode="mention"))
        assert not c.post(url,json={"content":"strict"}).json()["dispatched_runs"]
        s.remove_group_member(gid,"agy")
        s.update_group(gid,GroupUpdate(admin_member_id="agy",trigger_mode="smart"))
        assert not c.post(url,json={"content":"smart"}).json()["dispatched_runs"]
        assert any("管理员不可用" in m.content for m in s.list_messages(gid))

def test_managed_same_harness(tmp_path):
    from agent_group.models import MemberCreate
    release=threading.Event()
    seen=[]
    async def answer(req):
        seen.append((req.member_id, req.prompt))
        if req.member_id.startswith('worker'):
            while not release.is_set(): await asyncio.sleep(.02)
        return RunResult(ok=True,text="ADMIN_OK" if req.member_id=='lead-test' else 'worker done')
    app=_app(_settings(tmp_path,auto_debounce_ms=90,auto_max_wait_ms=300,global_concurrency=6,auto_summary_enabled=False),{'_default':answer})
    with TestClient(app) as c:
        s=app.state.store
        ids=['lead-test','worker1','worker2']
        for mid in ids:
            if not s.get_member(mid):
                s.create_member(MemberCreate(id=mid,display_name=mid,harness='agy' if mid==ids[0] else 'dsh'))
        root=c.post('/api/groups',json={'name':'主持测试群','member_ids':ids}).json()['id']
        gid=s.create_thread(root)
        s.update_group(gid,GroupUpdate(admin_member_id=ids[0],admin_mode='proactive',trigger_mode='smart'))
        def send(content):
            res=c.post(f'/api/groups/{gid}/messages',json={'content':content,'auto_dispatch':True})
            assert res.status_code==200,res.text
            return res.json()['message']['id']
        def targets(mid):return sorted((r.member_id,r.status) for r in s.list_runs(gid) if r.trigger_msg_id==mid)
        try:
            active=send('@worker1 @worker2 执行原任务')
            assert _wait_until(lambda:len(seen)==2)
            old=send('@worker1 排队任务')
            assert _wait_until(lambda:targets(old)==[('worker1','queued')])
            for content in ['当前进度？','@lead-test 检查进度','请汇报两项任务进度']:
                mid=send(content)
                assert _wait_until(lambda: targets(mid)==[('lead-test','succeeded')])
                assert targets(active)==[('worker1','running'),('worker2','running')]
                assert targets(old)==[('worker1','queued')]
                assert any(m.reply_to_id==mid and m.content=='ADMIN_OK' for m in s.list_messages(gid))
                print('MANAGED',mid,targets(mid),targets(active),targets(old))
            assert len(seen)==5
            assert all('worker1：执行中' in p and 'worker2：执行中' in p for m,p in seen if m==ids[0])
            assert s.list_messages(root)==[]
        finally:
            s.update_group(gid,GroupUpdate(admin_mode='light'))
            release.set()
            _wait_until(lambda:not app.state.scheduler._active_runs,timeout=4)

def test_hard_cap_one_admin_next(tmp_path):
    app=_app(_settings(tmp_path,global_concurrency=1),{})
    sched=app.state.scheduler
    async def scenario():
        seen=[]
        async def job(role):
            async with sched._slot_gate(role=role) as acquired:
                assert acquired and sched.get_active_slots()==1
                seen.append(role)
        async with sched._slot_gate(role='worker'):
            worker=asyncio.create_task(job('worker'))
            admin=asyncio.create_task(job('admin'))
            await asyncio.sleep(.01)
            assert seen==[]
        await asyncio.gather(worker,admin)
        assert seen==['admin','worker']
        assert not sched.get_active_slots() and not sched._admin_waiters and not sched._admin_slots
    asyncio.run(scenario())
    app.state.store.close()
