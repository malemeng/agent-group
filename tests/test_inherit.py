"""Isolated inheritance tests; no live chat writes."""
from agent_group.store import GroupStore
from agent_group.models import GroupCreate,GroupUpdate,GroupMemberOverrideUpdate
import pytest

@pytest.fixture
def setup(tmp_path):
    s=GroupStore(tmp_path/'example.db')
    s.seed_members([dict(id=id,display_name=id,harness=h) for id,h in [('agy','agy'),('codex','codex')]])
    root=s.create_group(GroupCreate(name="Test")).id
    child=s.create_thread(root)
    yield s,root,child
    s.close()

def test_old_child_only(setup):
    s,g,a=setup
    with s._tx() as c:c.execute("update groups set admin_member_id='agy' where id=?",(a,))
    assert s.get_group(s.create_thread(g)).admin_member_id=='agy'
    assert s.get_group(g).admin_member_id is None
    other=s.create_group(GroupCreate(name='other')).id
    assert s.get_group(s.create_thread(other)).admin_member_id is None

def test_explicit_restart_and_dismiss(setup):
    s,g,a=setup
    s.update_group(a,GroupUpdate(admin_member_id='agy',admin_mode='light'))
    s.update_group(g,GroupUpdate(announcement='test'))
    b=s.create_thread(a)
    assert s.get_group(b).admin_member_id=='agy' and s.get_group(b).admin_mode=='light'
    s.update_group(b,GroupUpdate(admin_member_id='codex'))
    assert s.get_group(a).admin_member_id=='agy'
    s2=GroupStore(s.db_path)
    assert s2.get_group(s2.create_thread(g)).admin_member_id=='codex'
    s2.update_group(b,GroupUpdate(admin_member_id=None))
    assert not s.get_group(s.create_thread(g)).admin_member_id
    s2.close()

def test_invalid_and_removed(setup):
    s,g,a=setup
    s.update_group(a,GroupUpdate(admin_member_id='agy'))
    s.update_group_member_override(a,'agy',GroupMemberOverrideUpdate(enabled_override=False))
    assert s.get_group(s.create_thread(g)).admin_member_id is None
    s.remove_group_member(g,'agy')
    s.add_group_member(g,'agy')
    assert not s.get_group(s.create_thread(g)).admin_member_id

def test_legacy_conflict(setup):
    s,g,a=setup
    b=s.create_thread(g)
    with s._tx() as c:
        c.execute("update groups set admin_member_id='agy' where id=?",(a,))
        c.execute("update groups set admin_member_id='codex' where id=?",(b,))
    assert not s.get_group(s.create_thread(g)).admin_member_id
    s.update_group(a,GroupUpdate(admin_member_id='agy'))
    assert s.get_group(s.create_thread(g)).admin_member_id=='agy'
    assert s.get_group(b).admin_member_id=='codex'
