"""Schedule tests. Run with project src on PYTHONPATH. Only temporary SQLite."""
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock
import time
import pytest
from fastapi.testclient import TestClient
from agent_group.api import create_app
from agent_group.config import AppSettings
from agent_group.store import GroupStore
from agent_group.models import GroupUpdate
from agent_group.adapters.base import HarnessAdapter,RunResult

def stamp(s): return int(datetime.fromisoformat(s).timestamp())
@pytest.mark.parametrize("mode,start,now,want",[
    ("once","2030-01-04T09:00","2030-01-04T08:59","2030-01-04T09:00"),
    ("once","2030-01-04T09:00","2030-01-04T09:00",None),
    ("daily","2030-01-04T09:00","2030-01-04T09:00","2030-01-05T09:00"),
    ("weekly","2030-01-04T09:00","2030-01-07T08:00","2030-01-11T09:00"),
    ("weekdays","2030-01-04T09:00","2030-01-04T10:00","2030-01-07T09:00"),
    ("weekdays","2030-01-05T09:00","2030-01-04T10:00","2030-01-07T09:00"),
])
def test_calendar(mode,start,now,want):
    assert GroupStore.next_schedule(start,mode,stamp(now))==(stamp(want) if want else None)

def make(tmp):
    app=create_app(AppSettings(data_dir=tmp/"data",web_dir=tmp/"web"),adapters={})
    app.state.scheduler.probe_all=AsyncMock(return_value=[])
    return app

def form(seconds=3600, cadence="once"):
    return dict(member_id="codex",prompt="SCHEDULE_TEST",start_local=datetime.fromtimestamp(int(time.time())+seconds).isoformat(),cadence=cadence)

def test_controls(tmp_path):
    app=make(tmp_path)
    with TestClient(app) as c:
        s=app.state.store
        g=s.ensure_default_group().id
        other=s.create_thread(g)
        url=f"/api/groups/{g}/schedules"
        assert c.post(url,json=form(-20)).status_code==422
        assert c.post(url,json=form()|{"member_id":"all"}).status_code==422
        assert c.post(url,json=form()|{"cadence":"bogus"}).status_code==422
        assert c.post(url,json=form(),headers={"sec-fetch-site":"cross-site"}).status_code==403
        tid=c.post(url,json=form()).json()["id"]
        item=url+"/"+tid
        assert c.get(url.replace(g,other)).json()==[]
        assert c.delete(item.replace(g,other)).status_code==422
        assert c.patch(item,json={"enabled":False}).is_success
        assert not s.due_schedules(int(time.time())+4000)
        assert c.patch(item,json={"enabled":True}).is_success
        assert c.patch(item,json=form(200,"daily")).is_success
        assert c.get(url).json()[0]["cadence"]=="daily"
        now=int(time.time())+300
        task=s.due_schedules(now)[0]
        assert c.patch(item,json={"enabled":False}).is_success
        assert not s.claim_schedule(task,now,"claimed")
        assert c.patch(item,json={"enabled":True}).is_success
        task=s.due_schedules(now)[0]
        with_other=GroupStore(Path(s._conn.execute("pragma database_list").fetchone()[2]))
        assert with_other.claim_schedule(task,now,"claimed")
        assert not s.claim_schedule(task,now,"duplicate")
        assert not s.due_schedules(now)
        with_other.close()
        assert c.delete(item).is_success
        assert not s.schedules(g)
        child=s.create_thread(g)
        assert c.post(url.replace(g,child),json=form()).is_success
        s.delete_group(child)
        assert not s.schedules(child)

def test_restart(tmp_path):
    app=make(tmp_path)
    with TestClient(app) as c:
        s=app.state.store
        root=s.ensure_default_group().id
        a,b,d,e=[s.create_thread(root) for _ in range(4)]
        now=int(time.time())
        for gid in (a,b,d,e):
            s.change_schedule(gid,form(-700 if gid==b else -10),now-1000)
        s.update_group(d,GroupUpdate(paused=True))
        s.edit_thread(e,{"archived":True})
    calls=[]
    class Fake(HarnessAdapter):
        harness="codex"
        async def probe(self): raise AssertionError("unneeded probe")
        async def run(self, req):
            calls.append(req)
            return RunResult(ok=True,text="OK_FROM_TIMER",duration_ms=10)
    app=make(tmp_path)
    app.state.scheduler.adapters={"codex":Fake()}
    with TestClient(app) as c:
        s=app.state.store
        for i in range(100):
            if calls and s.list_messages(a)[-1].content=="OK_FROM_TIMER": break
            time.sleep(.05)
        assert len(calls)==1 and calls[0].group_id==a and "SCHEDULE_TEST" in calls[0].prompt
        assert not s.schedules(a)[0]["enabled"]
        assert s.schedules(a)[0]["run_status"]=="succeeded"
        assert "跳过" in s.schedules(b)[0]["last_status"]
        assert s.schedules(d)[0]["enabled"]
        assert not s.schedules(e)[0]["enabled"]
        assert not any(s.list_messages(g) for g in (b,d,e,root))
        s.update_group(d,GroupUpdate(paused=False,workspace_path=str(tmp_path)))
        c.portal.call(app.state.run_due_schedules)
        assert not s.schedules(d)[0]["enabled"]
        assert len(calls)==1
    app=make(tmp_path)
    with TestClient(app):
        assert len(app.state.store.list_messages(a))==2
