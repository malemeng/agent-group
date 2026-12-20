"""POST must not invite a second insert after the first one committed."""
import pytest
from fastapi.testclient import TestClient

from agent_group.api import create_app
from agent_group.config import AppSettings


@pytest.mark.parametrize("fault", ["none", "before", "publish", "dispatch", "partial", "both", "lookup"])
def test_post_boundary(tmp_path, monkeypatch, fault):
    app = create_app(AppSettings(data_dir=tmp_path / "data", web_dir=tmp_path / "web"))
    store = app.state.store
    gid = store.list_groups()[0].id
    url = f"/api/groups/{gid}/messages"
    before = len(store.list_messages(gid))
    events, calls, created = [], [], []

    async def publish(event, data, group_id=None):
        if event == "message":
            events.append(data["id"])
            if fault in ("publish", "both"):
                raise RuntimeError("private bus detail")

    async def dispatch(msg):
        calls.append(msg.id)
        if fault in ("partial", "both"):
            created.append(store.create_run(group_id=gid, member_id="one", trigger_msg_id=msg.id,
                                            chain_id=msg.chain_id, hop=1))
            store.create_run(group_id=gid, member_id="other", trigger_msg_id=msg.id,
                             chain_id="unrelated", hop=1)
        if fault in ("dispatch", "partial", "both", "lookup"):
            raise RuntimeError("private dispatch detail")
        return created

    if fault == "lookup":
        def fail_lookup(*args):
            raise RuntimeError("private DB detail")

        monkeypatch.setattr(store, "runs_for_dispatch", fail_lookup)
    monkeypatch.setattr(app.state.bus, "publish", publish)
    monkeypatch.setattr(app.state.scheduler, "handle_new_message", dispatch)
    # No lifespan: don't probe real CLIs.
    client = TestClient(app, raise_server_exceptions=False)
    try:
        response = client.post(url, json={"content": "" if fault == "before" else "hello"})
        rows = store.list_messages(gid)
        if fault == "before":
            assert response.status_code == 400 and len(rows) == before
            assert not events and not calls
            return
        assert len(rows) == before + 1
        assert events == calls == [rows[-1].id]
        assert response.status_code == 200
        data = response.json()
        assert data["message"]["id"] == rows[-1].id
        assert [r["id"] for r in data["dispatched_runs"]] == [r.id for r in created]
        assert bool(data.get("dispatch_error")) == (fault in ("dispatch", "partial", "both", "lookup"))
        assert bool(data.get("publish_error")) == (fault in ("publish", "both"))
        if fault == "lookup":
            assert data["dispatch_error"] == "dispatch_status_unknown"
        assert all("prompt_text" not in item for item in data["dispatched_runs"])
        assert "private" not in response.text
    finally:
        client.close()
        store.close()
