from __future__ import annotations

import asyncio
import sqlite3
import time
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from agent_group.adapters.base import HarnessAdapter, RunRequest, RunResult
from agent_group.api import create_app
from agent_group.config import AppSettings
from agent_group.files import FilePipeline, decode_text_smart, smart_slice_text
from agent_group.models import AdapterHealth, GroupCreate, GroupMemberOverrideUpdate, GroupUpdate
from agent_group.store import GroupStore


class _FakeAdapter(HarnessAdapter):
    def __init__(self, harness: str, handler):
        self.harness = harness
        self.supports_native_images = False
        self.supports_session_resume = True
        self._handler = handler

    async def probe(self) -> AdapterHealth:
        return AdapterHealth(harness=self.harness, available=True, detail="fake")

    async def run(self, req: RunRequest) -> RunResult:
        return await self._handler(req)


def test_store_schema_migration_and_fts_rebuild(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE groups (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            announcement TEXT NOT NULL DEFAULT '',
            workspace_path TEXT,
            read_only INTEGER NOT NULL DEFAULT 1,
            max_relay_hops INTEGER NOT NULL DEFAULT 6,
            relay_hop_offset INTEGER NOT NULL DEFAULT 0,
            paused INTEGER NOT NULL DEFAULT 0,
            summary TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE members (
            id TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            adapter_type TEXT NOT NULL DEFAULT 'cli_worker',
            harness TEXT NOT NULL,
            color TEXT NOT NULL DEFAULT '#4f8cff',
            avatar_text TEXT NOT NULL DEFAULT 'AI',
            role_prompt TEXT NOT NULL DEFAULT '',
            model TEXT,
            enabled INTEGER NOT NULL DEFAULT 1,
            timeout_sec INTEGER NOT NULL DEFAULT 180
        );
        CREATE TABLE group_members (
            group_id TEXT NOT NULL,
            member_id TEXT NOT NULL,
            model_override TEXT,
            role_override TEXT,
            enabled_override INTEGER,
            joined_at TEXT NOT NULL,
            PRIMARY KEY (group_id, member_id)
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id TEXT NOT NULL,
            sender_id TEXT NOT NULL,
            sender_type TEXT NOT NULL,
            msg_type TEXT NOT NULL DEFAULT 'chat',
            content TEXT NOT NULL,
            mentions_json TEXT NOT NULL DEFAULT '[]',
            reply_to_id INTEGER,
            pinned INTEGER NOT NULL DEFAULT 0,
            edited_at TEXT,
            deleted INTEGER NOT NULL DEFAULT 0,
            chain_id TEXT NOT NULL,
            hop INTEGER NOT NULL DEFAULT 0,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );
        INSERT INTO groups VALUES ('g-old', '旧群', '', NULL, 1, 6, 0, 0, '', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
        INSERT INTO members VALUES ('agy', 'Gemini', 'cli_worker', 'agy', '#4f8cff', 'AG', '', NULL, 1, 180);
        INSERT INTO group_members VALUES ('g-old', 'agy', NULL, NULL, NULL, '2026-01-01T00:00:00Z');
        INSERT INTO messages (group_id, sender_id, sender_type, content, chain_id, created_at)
        VALUES ('g-old', 'user', 'human', 'legacy searchable token', 'c0', '2026-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    store = GroupStore(db_path)
    try:
        g = store.get_group("g-old")
        assert g is not None and g.rp_mode == "light"
        views = store.list_group_members("g-old")
        assert len(views) == 1 and views[0].effective_group_title == "群友"
        hits = store.search_messages("g-old", "legacy searchable")
        assert len(hits) == 1
        # Verify FTS docsize was rebuilt (not just LIKE fallback)
        doc_count = store._conn.execute("SELECT COUNT(*) FROM messages_fts_docsize").fetchone()[0]
        assert doc_count == 1
    finally:
        store.close()


def test_import_safety_and_roundtrip_fields(tmp_path: Path):
    data_dir = tmp_path / "data"
    store = GroupStore(data_dir / "group.db")
    store.seed_members([{"id": "agy", "display_name": "Gemini", "harness": "agy"}])
    outside_secret = tmp_path / "secret.txt"
    outside_secret.write_text("TOP_SECRET", encoding="utf-8")

    try:
        g = store.create_group(GroupCreate(name="原群", rp_mode="rich"))
        store.update_group_member_override(
            g.id, "agy", GroupMemberOverrideUpdate(title_override="首席审计官")
        )
        m1 = store.append_message(
            group_id=g.id, sender_id="user", sender_type="human", content="将被撤回", chain_id="c1"
        )
        store.soft_delete_message(m1.id)
        m2 = store.append_message(
            group_id=g.id, sender_id="user", sender_type="human", content="原消息", chain_id="c1"
        )
        edited = store.update_message_content(m2.id, "编辑后消息")
        assert edited is not None and edited.edited_at is not None

        bundle = store.export_group_bundle(g.id)
        assert bundle is not None
        bundle["group"]["paused"] = True
        bundle["group"]["relay_hop_offset"] = 6
        bundle["attachments"] = [
            {
                "id": "att-evil",
                "original_name": "secret.txt",
                "storage_path": str(outside_secret),
                "thumb_path": str(outside_secret),
                "parse_status": "ok",
                "extracted_text": "safe preview",
            }
        ]
        imported = store.import_group_bundle(bundle)
        assert imported.paused is True
        assert imported.relay_hop_offset == 6
        iv = store.get_member_view(imported.id, "agy")
        assert iv is not None and iv.title_override == "首席审计官"

        imp_msgs = store.list_messages(imported.id)
        assert imp_msgs[0].deleted is True
        assert imp_msgs[1].deleted is False and imp_msgs[1].edited_at == edited.edited_at

        atts = store.list_group_attachments(imported.id)
        assert len(atts) == 1
        assert atts[0].storage_path == ""
        assert atts[0].thumb_path is None
        assert atts[0].parse_status == "metadata_only"

        # update_group with explicit null for NOT NULL fields must not crash
        updated = store.update_group(
            imported.id,
            GroupUpdate.model_validate(
                {"name": None, "max_relay_hops": None, "rp_mode": None, "paused": None}
            ),
        )
        assert updated is not None and updated.name == imported.name

        # LIKE escaping: '%' and '_' must match literally
        store.append_message(
            group_id=imported.id, sender_id="user", sender_type="human", content="进度 50% a_b", chain_id="c2"
        )
        store.append_message(
            group_id=imported.id, sender_id="user", sender_type="human", content="进度 500 axc", chain_id="c2"
        )
        hits = store.search_messages(imported.id, "50%")
        assert len(hits) == 1 and "50%" in hits[0].content
        hits_u = store.search_messages(imported.id, "a_b")
        assert len(hits_u) == 1 and "a_b" in hits_u[0].content
    finally:
        store.close()


def test_large_utf8_slicing_bomless_utf16_and_bounded_slice(tmp_path: Path):
    settings = AppSettings(data_dir=tmp_path / "data", max_extract_chars=1200)
    pipe = FilePipeline(settings)

    # Construct >4MB UTF-8 CJK file where 2MB boundary lands inside a 3-byte char
    # Prefix 1 ASCII byte so 2*1024*1024 is not divisible by 3
    prefix = b"A"
    chunk = "你好世界测试".encode("utf-8")  # 18 bytes
    big_path = tmp_path / "huge_cjk.txt"
    with big_path.open("wb") as fh:
        fh.write(prefix)
        written = 1
        while written < 4 * 1024 * 1024 + 4096:
            fh.write(chunk)
            written += len(chunk)

    att = pipe.ingest_local_ref("g1", str(big_path))
    assert att.parser_used == "text-large-slice"
    assert att.extracted_meta["encoding"] == "utf-8"
    assert "你好世界" in att.extracted_text
    assert "ä½" not in att.extracted_text

    # BOM-less UTF-16LE and UTF-16BE
    text_le, enc_le = decode_text_smart("hello world utf16!".encode("utf-16-le"))
    assert text_le == "hello world utf16!" and enc_le == "utf-16-le"
    text_be, enc_be = decode_text_smart("hello world utf16!".encode("utf-16-be"))
    assert text_be == "hello world utf16!" and enc_be == "utf-16-be"

    # smart_slice_text strictly respects small max_chars
    sample = "x" * 2000
    for limit in (200, 120, 30):
        sliced, trunc, _ = smart_slice_text(sample, limit)
        assert trunc is True
        assert len(sliced) <= limit

    # ZIP preview reads bounded bytes even if entry is larger than preview limit
    zip_path = tmp_path / "bomb_test.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("README.md", "A" * 1000)
        zf.writestr("big.txt", "B" * 150_000)
    z_att = pipe.ingest_local_ref("g1", str(zip_path))
    assert "README.md" in z_att.extracted_text
    assert "big.txt" in z_att.extracted_text


def test_api_continue_relay_cursor_upload_limit_and_inbox(tmp_path: Path):
    settings = AppSettings(data_dir=tmp_path / "data", max_upload_bytes=1024)
    seen_calls: list[tuple[str, str]] = []

    async def handler_agy(req: RunRequest) -> RunResult:
        seen_calls.append(("agy", req.prompt))
        await asyncio.sleep(0.05)
        return RunResult(ok=True, text="接力给 @codex", session_id="agy-sess-1", duration_ms=10)

    async def handler_codex(req: RunRequest) -> RunResult:
        seen_calls.append(("codex", req.prompt))
        return RunResult(ok=True, text="继续给 @agy", session_id="codex-sess-1", duration_ms=10)

    adapters = {
        "agy": _FakeAdapter("agy", handler_agy),
        "dsh": _FakeAdapter("dsh", handler_codex),
        "codex": _FakeAdapter("codex", handler_codex),
        "qoder_cli": _FakeAdapter("qoder_cli", handler_codex),
    }

    app = create_app(settings, adapters=adapters)
    with TestClient(app) as client:
        g = client.post("/api/groups", json={"name": "接力测试", "max_relay_hops": 1}).json()
        gid = g["id"]

        # Reject oversized upload with 413
        oversized = b"Z" * 2048
        r_up = client.post(f"/api/groups/{gid}/files", files={"file": ("big.txt", oversized, "text/plain")})
        assert r_up.status_code == 413

        # Start relay: user -> agy (hop 1) -> codex (hop 2 > limit 1 -> pauses & saves trigger)
        client.post(
            f"/api/groups/{gid}/messages",
            json={"sender_id": "user", "sender_type": "human", "content": "@agy 开始接力"},
        )
        # Wait until paused
        deadline = time.time() + 3.0
        while time.time() < deadline:
            cur_g = client.get(f"/api/groups/{gid}").json()
            if cur_g["paused"]:
                break
            time.sleep(0.05)
        assert client.get(f"/api/groups/{gid}").json()["paused"] is True

        # Only ONE hop_limit system message
        msgs = client.get(f"/api/groups/{gid}/messages").json()
        hop_sys = [m for m in msgs if m["msg_type"] == "system" and m["metadata"].get("reason") == "hop_limit"]
        assert len(hop_sys) == 1

        # continue-relay actually re-dispatches the paused trigger message to codex
        r_cont = client.post(f"/api/groups/{gid}/continue-relay?add_hops=2")
        assert r_cont.status_code == 200
        assert len(r_cont.json()["dispatched_runs"]) == 1
        assert r_cont.json()["dispatched_runs"][0]["member_id"] == "codex"

        # Wait briefly for resumed codex run
        deadline = time.time() + 3.0
        while time.time() < deadline:
            msgs = client.get(f"/api/groups/{gid}/messages").json()
            if any(m["sender_id"] == "codex" for m in msgs):
                break
            time.sleep(0.05)
        assert any(m["sender_id"] == "codex" for m in msgs)

        # member_inbox must NOT clobber context_mode="resume" on cli_worker with native_session_id
        store = app.state.store
        ws = store.get_worker_session(gid, "agy")
        assert ws is not None and ws.context_mode == "resume" and ws.native_session_id == "agy-sess-1"
        client.get(f"/api/groups/{gid}/members/agy/inbox")
        ws_after = store.get_worker_session(gid, "agy")
        assert ws_after is not None and ws_after.context_mode == "resume"

        # Deleting the group clears scheduler lock/status entries
        sched = app.state.scheduler
        assert any(k[0] == gid for k in sched._member_locks)
        # A relay can still be running after the first Codex message appears.
        deadline = time.monotonic() + 4
        while sched._group_has_active_runs(gid) and time.monotonic() < deadline:
            time.sleep(0.025)
        assert not sched._group_has_active_runs(gid)
        assert client.delete(f"/api/groups/{gid}").status_code == 200
        assert not any(k[0] == gid for k in sched._member_locks)
        assert not any(k[0] == gid for k in sched._member_status)


async def test_scheduler_cursor_queue_status_and_cancellable_summary(tmp_path: Path):
    from agent_group.bus import EventBus
    from agent_group.scheduler import GroupScheduler

    settings = AppSettings(data_dir=tmp_path / "data", global_concurrency=1)
    store = GroupStore(settings.db_path)
    store.seed_members([{"id": "agy", "display_name": "Gemini", "harness": "agy"}])
    bus = EventBus()
    g = store.create_group(GroupCreate(name="并发测试"))

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_agy(req: RunRequest) -> RunResult:
        started.set()
        while not release.is_set():
            if req.cancel_event and req.cancel_event.is_set():
                return RunResult(ok=False, cancelled=True, error_summary="cancelled")
            await asyncio.sleep(0.01)
        return RunResult(ok=True, text="done", session_id="s1", duration_ms=10)

    sched = GroupScheduler(settings, store, bus, adapters={"agy": _FakeAdapter("agy", slow_agy)})
    try:
        m1 = store.append_message(
            group_id=g.id, sender_id="user", sender_type="human", content="@agy first", mentions=["agy"], chain_id="c1"
        )
        runs1 = await sched.handle_new_message(m1)
        await asyncio.wait_for(started.wait(), timeout=2.0)

        # Post a message mid-run; cursor must NOT skip it after run1 completes
        m_mid = store.append_message(
            group_id=g.id, sender_id="user", sender_type="human", content="mid-run note", chain_id="c2"
        )
        # Queue a 2nd run while run1 is running: status must stay "running" on run1
        m2 = store.append_message(
            group_id=g.id, sender_id="user", sender_type="human", content="@agy second", mentions=["agy"], chain_id="c3"
        )
        runs2 = await sched.handle_new_message(m2)
        assert sched.get_runtime_status(g.id, "agy") == ("running", runs1[0].id)

        # Cancel queued run2; status must still stay "running" on run1
        assert await sched.cancel_run(runs2[0].id) is True
        release.set()
        await asyncio.gather(*list(sched._bg_tasks), return_exceptions=True)

        assert sched.get_runtime_status(g.id, "agy") == ("idle", None)
        ws = store.get_worker_session(g.id, "agy")
        assert ws is not None and ws.last_seen_msg_id == m1.id
        unread = store.fetch_unread_messages(g.id, "agy")
        assert any(m.id == m_mid.id for m in unread)
        assert all(m.sender_id != "agy" for m in unread)

        # summarize_group goes through _active_runs and is cancellable
        started.clear()
        release.clear()
        sum_task = asyncio.create_task(sched.summarize_group(g.id, member_id="agy"))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert len(sched._active_runs) == 1
        sum_run_id = next(iter(sched._active_runs.keys()))
        assert await sched.cancel_run(sum_run_id) is True
        try:
            await sum_task
            assert False, "expected cancelled summary to raise"
        except RuntimeError:
            pass
        assert sched.get_runtime_status(g.id, "agy") == ("idle", None)
        assert len(sched._active_runs) == 0
    finally:
        store.close()


def test_dsh_adapter_places_patch_before_json(tmp_path: Path, monkeypatch):
    import json as _json
    from agent_group.adapters import dsh as dsh_mod

    captured: dict[str, list[str]] = {}

    async def fake_stream(argv, **kwargs):
        captured["argv"] = list(argv)
        stdout = "\n".join(
            [
                _json.dumps({"type": "session", "sessionId": "sid-1"}),
                _json.dumps({"type": "final", "text": "ok"}),
            ]
        )
        return 0, stdout, "", False, False, 10

    monkeypatch.setattr(dsh_mod, "discover_dsh_command", lambda: ["node", "bin.js"])
    monkeypatch.setattr(dsh_mod, "run_subprocess_streaming_async", fake_stream)

    req = RunRequest(
        run_id="r-patch-order",
        group_id="g1",
        member_id="dsh",
        prompt="hi",
        cwd=tmp_path,
        model="opencode-go-flash/deepseek-v4.1-flash",
        session_id="sid-0",
        runtime_dir=tmp_path,
    )
    res = asyncio.run(dsh_mod.DshAdapter().run(req))
    assert res.ok is True
    argv = captured["argv"]
    assert argv.index("--patch") < argv.index("--json") < argv.index("--session-id") < argv.index("-")


