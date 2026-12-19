"""Timeout default migration contract (user_version one-shot)."""
from agent_group.models import MemberCreate, MemberUpdate
from agent_group.store import GroupStore


def test_timeout_migration_is_one_shot(tmp_path):
    db = tmp_path / "group.db"
    s = GroupStore(db)
    s.create_member(MemberCreate(id="codex", display_name="t", harness="codex"))
    assert s.get_member("codex").timeout_sec == 28800
    # Simulate a legacy DB (pre-migration, member still at old 180s default).
    s.update_member("codex", MemberUpdate(timeout_sec=180))
    s._conn.execute("PRAGMA user_version = 0")
    s._conn.commit()
    s.close()

    s2 = GroupStore(db)
    assert s2.get_member("codex").timeout_sec == 28800
    # User hand-sets 180s afterwards; next restart must keep it.
    s2.update_member("codex", MemberUpdate(timeout_sec=180))
    s2.close()
    s3 = GroupStore(db)
    assert s3.get_member("codex").timeout_sec == 180
    s3.close()
