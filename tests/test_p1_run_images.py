"""P1 image intake + remote attachment auth + transactional attachment binding."""
from __future__ import annotations

import io
import os
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from agent_group.adapters.base import HarnessAdapter, RunRequest, RunResult
from agent_group.api import create_app
from agent_group.config import AppSettings
from agent_group.files import FilePipeline
from agent_group.models import AdapterHealth, GroupCreate, MessageCreate
from agent_group.prompt_builder import build_member_prompt, build_stateless_chat_payload
from agent_group.run_images import (
    MAX_IMAGE_BYTES,
    cleanup_run_image_dir,
    create_run_image_dir,
    extract_image_markers,
    process_run_images,
    validate_and_reencode_image,
    validate_image_filename,
    RunImageError,
)
from agent_group.remote_auth import COOKIE_NAME, RemoteAuthManager


def _png_bytes(color=(20, 120, 200), size=(24, 16)) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _jpeg_with_exif() -> bytes:
    img = Image.new("RGB", (32, 24), (200, 80, 20))
    exif = Image.Exif()
    exif[0x010E] = "SECRET-EXIF-DESCRIPTION"
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif)
    return buf.getvalue()


def _settings(tmp_path, name="app"):
    return AppSettings(
        data_dir=tmp_path / name / "data",
        web_dir=tmp_path / "web",
        auto_debounce_ms=20,
        auto_max_wait_ms=100,
    )


def _wait_until(pred, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.025)
    return False


class FakeAdapter(HarnessAdapter):
    def __init__(self, handler):
        self.harness = "agy"
        self.supports_native_images = False
        self.supports_session_resume = False
        self._handler = handler
        self.requests: list[RunRequest] = []

    async def probe(self) -> AdapterHealth:
        return AdapterHealth(harness="agy", available=True, detail="fake")

    async def run(self, req: RunRequest) -> RunResult:
        self.requests.append(req)
        return await self._handler(req)


def test_image_marker_parser_filenames_and_code_fence():
    text = "前言\n[[IMAGE: result.png]]\n```\n[[IMAGE: inside-code.png]]\n```\n[[IMAGE: ../escape.png]]\n后记"
    content, names, errors = extract_image_markers(text)
    assert names == ["result.png"]
    assert "inside-code.png" in content and "[[IMAGE: inside-code.png]]" in content
    assert "result.png" not in content
    assert errors and "../escape.png" in errors[0]

    for bad in ("../a.png", "sub/a.png", "C:\\tmp\\a.png", "\\\\server\\share\\a.png", "a.png:ads", "CON.png", "aux", "trail.png.", "COM¹.png", "lpt².txt", "trail.png ", " lead.png"):
        with pytest.raises(RunImageError):
            validate_image_filename(bad)
    assert validate_image_filename("ok-image_1.webp") == "ok-image_1.webp"

    # 4-backtick fence containing a 3-backtick fence must stay fenced.
    nested = "````\n```\n[[IMAGE: inside.png]]\n```\n````\n[[IMAGE: outside.png]]"
    content2, names2, errors2 = extract_image_markers(nested)
    assert names2 == ["outside.png"] and not errors2
    assert "[[IMAGE: inside.png]]" in content2

    # Ambiguous trailing whitespace in a marker is rejected, not silently stripped.
    _, names_ws, errors_ws = extract_image_markers("[[IMAGE: trail.png ]]")
    assert names_ws == [] and errors_ws and "trail.png" in errors_ws[0]


def test_validate_reencode_strips_exif_and_rejects_bad_files(tmp_path):
    settings = _settings(tmp_path)
    pipe = FilePipeline(settings)
    run_dir = create_run_image_dir(settings.data_dir, "run-exif")

    (run_dir / "photo.jpg").write_bytes(_jpeg_with_exif())
    (run_dir / "fake.png").write_text("not an image", encoding="utf-8")
    (run_dir / "huge.png").write_bytes(b"x" * (MAX_IMAGE_BYTES + 1))
    # Hardlink to an outside file must be rejected (nlink > 1).
    outside = tmp_path / "outside.png"
    outside.write_bytes(_png_bytes())
    hard = run_dir / "hard.png"
    hardlink_ready = False
    try:
        os.link(outside, hard)
        hardlink_ready = True
    except OSError:
        pass

    reply = "发图\n" + "\n".join([
        "[[IMAGE: photo.jpg]]",
        "[[IMAGE: fake.png]]",
        "[[IMAGE: huge.png]]",
        "[[IMAGE: missing.png]]",
    ] + (["[[IMAGE: hard.png]]"] if hardlink_ready else []))
    content, atts, warnings = process_run_images(
        store=None, file_pipe=pipe, group_id="g1", run_dir=run_dir, reply_text=reply,
    )
    assert len(atts) == 1
    att = atts[0]
    assert att.original_name.endswith(".jpg") and att.mime_type == "image/jpeg"
    stored = Path(att.storage_path).read_bytes()
    with Image.open(io.BytesIO(stored)) as img:
        assert img.getexif().get(0x010E) is None
        assert img.size == (32, 24)
    assert "图片未发送" in content and "fake.png" in content and "huge.png" in content and "missing.png" in content
    if hardlink_ready:
        assert "hard.png" in content
    cleanup_run_image_dir(run_dir, settings.data_dir)
    assert not run_dir.exists()


def test_png_icc_profile_stripped_and_raw_total_limit(tmp_path, monkeypatch):
    import agent_group.run_images as ri
    settings = _settings(tmp_path)
    pipe = FilePipeline(settings)
    run_dir = create_run_image_dir(settings.data_dir, "run-icc")
    img = Image.new("RGB", (20, 20), (30, 90, 150))
    buf = io.BytesIO()
    img.save(buf, format="PNG", icc_profile=b"FAKE-ICC-PROFILE-DATA")
    png_icc = buf.getvalue()
    (run_dir / "icc.png").write_bytes(png_icc)
    processed = validate_and_reencode_image(run_dir, "icc.png", settings.data_dir)
    with Image.open(io.BytesIO(processed.data)) as out_img:
        assert "icc_profile" not in out_img.info
        assert not out_img.getexif()

    # Raw input cumulative limit must also be enforced (not only re-encoded bytes).
    noise = bytes((i * 37 + 11) % 256 for i in range(64 * 64 * 3))
    nimg = Image.frombytes("RGB", (64, 64), noise)
    nbuf = io.BytesIO()
    nimg.save(nbuf, format="PNG")
    noisy = nbuf.getvalue()
    (run_dir / "n1.png").write_bytes(noisy)
    (run_dir / "n2.png").write_bytes(noisy)
    monkeypatch.setattr(ri, "MAX_TOTAL_BYTES", int(len(noisy) * 1.5))
    content, atts, warnings = process_run_images(
        store=None, file_pipe=pipe, group_id="g1", run_dir=run_dir,
        reply_text="[[IMAGE: n1.png]]\n[[IMAGE: n2.png]]",
    )
    assert len(atts) == 1
    assert any("累计超过 20MiB" in w or "原始输入累计" in w for w in warnings)
    cleanup_run_image_dir(run_dir, settings.data_dir)


def test_cleanup_never_descends_into_reparse_entry(tmp_path, monkeypatch):
    import agent_group.run_images as ri
    settings = _settings(tmp_path)
    run_dir = create_run_image_dir(settings.data_dir, "run-toctou")
    child = run_dir / "junction-like"
    child.mkdir()
    secret = child / "keep.txt"
    secret.write_text("do not delete through reparse", encoding="utf-8")

    orig = ri._is_reparse_or_symlink
    monkeypatch.setattr(ri, "_is_reparse_or_symlink", lambda p: True if Path(p) == child else orig(p))
    cleanup_run_image_dir(run_dir, settings.data_dir)
    assert secret.exists(), "cleanup must skip flagged reparse directory and never recurse into it"
    monkeypatch.setattr(ri, "_is_reparse_or_symlink", orig)


def test_run_dir_trust_chain_and_cleanup_refuse_outside_root(tmp_path):
    settings = _settings(tmp_path)
    outside = tmp_path / "outside-run"
    outside.mkdir()
    (outside / "a.png").write_bytes(_png_bytes())
    with pytest.raises(RunImageError):
        validate_and_reencode_image(outside, "a.png", data_dir=settings.data_dir)
    cleanup_run_image_dir(outside, settings.data_dir)
    assert (outside / "a.png").exists(), "cleanup must never delete outside trusted run-images root"


def test_exact_raw_budget_boundary_is_allowed_not_off_by_one(tmp_path):
    settings = _settings(tmp_path)
    run_dir = create_run_image_dir(settings.data_dir, "run-exact")
    data = _png_bytes(size=(64, 64))
    (run_dir / "exact.png").write_bytes(data)
    budget = [0]
    processed = validate_and_reencode_image(
        run_dir, "exact.png", settings.data_dir,
        raw_budget=budget, max_total_bytes=len(data),
    )
    assert processed.data and budget[0] == len(data)
    cleanup_run_image_dir(run_dir, settings.data_dir)


def test_failed_decode_consumes_raw_budget_before_next_image(tmp_path, monkeypatch):
    import agent_group.run_images as ri
    settings = _settings(tmp_path)
    pipe = FilePipeline(settings)
    run_dir = create_run_image_dir(settings.data_dir, "run-budget")
    (run_dir / "bad.png").write_bytes(b"NOT-AN-IMAGE" * 9)  # 108 bytes, read+decode fails
    good = _png_bytes(size=(64, 64))
    (run_dir / "good.png").write_bytes(good)
    monkeypatch.setattr(ri, "MAX_TOTAL_BYTES", 150)
    content, atts, warnings = process_run_images(
        store=None, file_pipe=pipe, group_id="g1", run_dir=run_dir,
        reply_text="[[IMAGE: bad.png]]\n[[IMAGE: good.png]]",
    )
    assert atts == [], "failed decode must still consume cumulative raw read budget"
    assert any("bad.png" in w and "解码" in w for w in warnings)
    assert any("累计" in w and "上限" in w for w in warnings)
    cleanup_run_image_dir(run_dir, settings.data_dir)


def test_image_limits_four_per_message(tmp_path):
    settings = _settings(tmp_path)
    pipe = FilePipeline(settings)
    run_dir = create_run_image_dir(settings.data_dir, "run-limit")
    lines = []
    for i in range(5):
        name = f"p{i}.png"
        (run_dir / name).write_bytes(_png_bytes(color=(i * 30, 50, 90)))
        lines.append(f"[[IMAGE: {name}]]")
    content, atts, warnings = process_run_images(
        store=None, file_pipe=pipe, group_id="g1", run_dir=run_dir, reply_text="\n".join(lines),
    )
    assert len(atts) == 4
    assert any("4 张上限" in w for w in warnings)
    cleanup_run_image_dir(run_dir, settings.data_dir)


def test_store_transaction_rejects_cross_group_and_duplicate_binding(tmp_path):
    settings = _settings(tmp_path)
    app = create_app(settings, adapters={})
    store = app.state.store
    pipe = app.state.files
    g1 = store.create_group(GroupCreate(name="图群一")).id
    g2 = store.create_group(GroupCreate(name="图群二")).id
    a1 = pipe.ingest_upload(g1, "a.png", _png_bytes())
    store.create_attachment(a1)
    b2 = pipe.ingest_upload(g2, "b.png", _png_bytes())
    store.create_attachment(b2)
    c_new = pipe.ingest_upload(g1, "c.png", _png_bytes())

    before = len(store.list_messages(g1))
    with pytest.raises(ValueError):
        store.append_message(
            group_id=g1, sender_id="agy", sender_type="agent", content="cross",
            chain_id="c1", hop=0, attachment_ids=[b2.id], new_attachments=[c_new],
        )
    assert len(store.list_messages(g1)) == before, "message insert must roll back with attachment failure"
    assert store.get_attachment(c_new.id) is None, "new attachment insert must roll back too"
    assert store.get_attachment(a1.id).message_id is None

    m1 = store.append_message(
        group_id=g1, sender_id="agy", sender_type="agent", content="ok",
        chain_id="c1", hop=0, attachment_ids=[a1.id],
    )
    assert [a.id for a in m1.attachments] == [a1.id]
    assert store.get_attachment(a1.id).message_id == m1.id

    with pytest.raises(ValueError):
        store.append_message(
            group_id=g1, sender_id="agy", sender_type="agent", content="dup",
            chain_id="c1", hop=0, attachment_ids=[a1.id],
        )
    assert len(store.list_messages(g1)) == before + 1

    m2 = store.append_message(
        group_id=g1, sender_id="agy", sender_type="agent", content="with-new",
        chain_id="c1", hop=0, new_attachments=[c_new],
    )
    assert [a.id for a in m2.attachments] == [c_new.id]
    assert store.get_attachment(c_new.id).message_id == m2.id

    b_cross = pipe.ingest_upload(g2, "x.png", _png_bytes())
    with pytest.raises(ValueError):
        store.append_message(
            group_id=g1, sender_id="agy", sender_type="agent", content="bad-new",
            chain_id="c1", hop=0, new_attachments=[b_cross],
        )
    assert store.get_attachment(b_cross.id) is None


def test_scheduler_image_protocol_ingest_cleanup_and_restart(tmp_path):
    settings = _settings(tmp_path)
    captured_dirs: list[str] = []

    async def handler(req: RunRequest) -> RunResult:
        m = re.search(r"本轮独立目录：([^\r\n]+)", req.prompt)
        assert m, "image protocol must be injected into writable prompt"
        out_dir = Path(m.group(1).strip())
        assert out_dir.is_dir()
        captured_dirs.append(str(out_dir))
        (out_dir / "result.png").write_bytes(_png_bytes())
        return RunResult(ok=True, text="图片来啦\n[[IMAGE: result.png]]", duration_ms=3)

    adapter = FakeAdapter(handler)
    app = create_app(settings, adapters={"agy": adapter})
    with TestClient(app) as client:
        gid = client.post("/api/groups", json={
            "name": "发图群", "trigger_mode": "mention", "admin_member_id": "agy",
            "access_mode": "workspace_write",
        }).json()["id"]
        client.post(f"/api/groups/{gid}/messages", json={"content": "@agy 画一张图"})
        assert _wait_until(
            lambda: any(m.sender_id == "agy" and m.msg_type == "chat" for m in app.state.store.list_messages(gid)),
            timeout=4.0,
        )
        msg = next(m for m in app.state.store.list_messages(gid) if m.sender_id == "agy" and m.msg_type == "chat")
        assert msg.content.startswith("图片来啦")
        assert "[[IMAGE:" not in msg.content
        assert len(msg.attachments) == 1
        att = msg.attachments[0]
        assert att.parse_status == "ok" and att.mime_type == "image/png" and att.thumb_path
        assert Path(att.storage_path).is_file() and Path(att.thumb_path).is_file()
        assert client.get(f"/api/files/{att.id}/download").status_code == 200
        assert client.get(f"/api/files/{att.id}/thumb").status_code == 200
        assert captured_dirs and not Path(captured_dirs[0]).exists(), "per-run image dir cleaned after ingest"
        att_id = att.id

    # New app process over same data_dir: ingested attachment still readable after restart.
    app2 = create_app(settings, adapters={})
    with TestClient(app2) as client2:
        r = client2.get(f"/api/files/{att_id}/download")
        assert r.status_code == 200 and r.content.startswith(b"\x89PNG")
        thumb = client2.get(f"/api/files/{att_id}/thumb")
        assert thumb.status_code == 200


def test_vault_revoke_failure_is_retried_in_finally(tmp_path, monkeypatch):
    settings = _settings(tmp_path)

    async def handler(req: RunRequest) -> RunResult:
        return RunResult(ok=True, text="吊销重试回归", duration_ms=2)

    adapter = FakeAdapter(handler)
    app = create_app(settings, adapters={"agy": adapter})
    calls: list[str] = []
    orig = app.state.vault.revoke_run

    def flaky(run_id: str):
        calls.append(run_id)
        if len(calls) == 1:
            raise RuntimeError("simulated revoke failure")
        return orig(run_id)

    monkeypatch.setattr(app.state.vault, "revoke_run", flaky)
    with TestClient(app) as client:
        gid = client.post("/api/groups", json={
            "name": "吊销重试群", "trigger_mode": "mention", "admin_member_id": "agy",
        }).json()["id"]
        client.post(f"/api/groups/{gid}/messages", json={"content": "@agy 开始"})
        assert _wait_until(
            lambda: any(m.sender_id == "agy" and m.msg_type == "chat" for m in app.state.store.list_messages(gid)),
            timeout=4.0,
        )
        assert len(calls) >= 2, "failed pre-commit revoke must not clear vault_token before finally retry"


def test_scheduler_readonly_has_no_image_protocol_and_code_fence_not_parsed(tmp_path):
    settings = _settings(tmp_path)
    prompts: list[str] = []

    async def handler(req: RunRequest) -> RunResult:
        prompts.append(req.prompt)
        if "```" in req.prompt:
            return RunResult(ok=True, text="```\n[[IMAGE: result.png]]\n```", duration_ms=2)
        if "[[IMAGE:" in req.prompt:
            m = re.search(r"本轮独立目录：([^\r\n]+)", req.prompt)
            if m:
                (Path(m.group(1).strip()) / "result.png").write_bytes(_png_bytes())
        return RunResult(ok=True, text="只读完成\n[[IMAGE: result.png]]", duration_ms=2)

    adapter = FakeAdapter(handler)
    app = create_app(settings, adapters={"agy": adapter})
    with TestClient(app) as client:
        gid = client.post("/api/groups", json={
            "name": "只读图群", "trigger_mode": "mention", "admin_member_id": "agy",
            "access_mode": "readonly",
        }).json()["id"]
        client.post(f"/api/groups/{gid}/messages", json={"content": "@agy 只读画图"})
        assert _wait_until(
            lambda: any(m.sender_id == "agy" and m.msg_type == "chat" for m in app.state.store.list_messages(gid)),
            timeout=4.0,
        )
        msg = next(m for m in app.state.store.list_messages(gid) if m.sender_id == "agy" and m.msg_type == "chat")
        assert "【发图协议】" not in prompts[0]
        assert msg.attachments == []
        assert "[[IMAGE: result.png]]" in msg.content, "readonly run markers are left untouched"
        assert not (settings.data_dir / "run-images").exists()

        # Writable group with marker only inside code fence: no image processed, content preserved.
        gid2 = client.post("/api/groups", json={
            "name": "代码块图群", "trigger_mode": "mention", "admin_member_id": "agy",
            "access_mode": "workspace_write",
        }).json()["id"]
        prompts.clear()

        async def handler2(req: RunRequest) -> RunResult:
            prompts.append(req.prompt)
            return RunResult(ok=True, text="示例：\n```\n[[IMAGE: result.png]]\n```", duration_ms=2)

        adapter._handler = handler2
        client.post(f"/api/groups/{gid2}/messages", json={"content": "@agy 代码块"})
        assert _wait_until(
            lambda: any(m.sender_id == "agy" and m.msg_type == "chat" for m in app.state.store.list_messages(gid2)),
            timeout=4.0,
        )
        msg2 = next(m for m in app.state.store.list_messages(gid2) if m.sender_id == "agy" and m.msg_type == "chat")
        assert msg2.attachments == []
        assert "[[IMAGE: result.png]]" in msg2.content


def test_prompt_injection_keeps_static_system_cache_stable(tmp_path):
    settings = _settings(tmp_path)
    app = create_app(settings, adapters={})
    store = app.state.store
    gid = store.create_group(GroupCreate(name="提示词群")).id
    store.add_member_to_group(gid, "agy") if hasattr(store, "add_member_to_group") else None
    # Use seeded default group/member/message instead if helper absent.
    groups = store.list_groups()
    g = next((x for x in groups if store.list_group_members(x.id)), groups[0])
    member = store.get_member_view(g.id, "agy") or store.enrich_member_views(g.id, store.list_group_members(g.id))[0]
    msg = store.append_message(
        group_id=g.id, sender_id="user", sender_type="human", content="hi", chain_id="c1", hop=0,
    )
    out_dir = "/tmp/run-images/run-1/abc"
    sys_a, hist_a, user_a = build_stateless_chat_payload(
        group=g, member=member, all_members=[member], trigger_msg=msg, messages=[msg],
    )
    sys_b, hist_b, user_b = build_stateless_chat_payload(
        group=g, member=member, all_members=[member], trigger_msg=msg, messages=[msg],
        image_output_dir=out_dir,
    )
    assert sys_a == sys_b, "static_system must stay byte-stable / no dynamic image dir"
    assert "run-1" not in sys_b
    assert "【发图协议】" in user_b and "run-1" in user_b and "run-images" in user_b
    assert "【发图协议】" not in user_a

    prompt_plain = build_member_prompt(
        group=g, member=member, all_members=[member], trigger_msg=msg, messages=[msg],
        session=None, use_resume=False, native_images=False,
    )
    prompt_img = build_member_prompt(
        group=g, member=member, all_members=[member], trigger_msg=msg, messages=[msg],
        session=None, use_resume=False, native_images=False, image_output_dir=out_dir,
    )
    assert "【发图协议】" not in prompt_plain
    assert "【发图协议】" in prompt_img and "run-1" in prompt_img and "run-images" in prompt_img


def test_is_local_request_rejects_localhost_name_and_cli_disables_proxy_headers(monkeypatch):
    from types import SimpleNamespace
    from agent_group import cli
    from agent_group.remote_auth import is_local_request

    def req(host, headers=None):
        return SimpleNamespace(client=SimpleNamespace(host=host), headers=headers or {})

    assert is_local_request(req("127.0.0.1")) is True
    assert is_local_request(req("::1")) is True
    assert is_local_request(req("testclient")) is True
    assert is_local_request(req("localhost")) is False, "hostname string must not be trusted as loopback"
    assert is_local_request(req("100.64.0.5")) is False
    assert is_local_request(req("127.0.0.1", {"x-forwarded-for": "127.0.0.1"})) is False
    assert is_local_request(req("127.0.0.1", {"forwarded": "for=127.0.0.1"})) is False
    assert is_local_request(req("127.0.0.1", {"x-real-ip": "127.0.0.1"})) is False

    captured = {}
    monkeypatch.setattr(cli, "create_app", lambda cfg: object())
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kwargs: captured.update(kwargs))
    args = SimpleNamespace(host="127.0.0.1", port=8788)
    cli._cmd_serve(args)
    assert captured.get("proxy_headers") is False


@pytest.mark.asyncio
async def test_sse_revalidates_remote_session_on_every_event_and_exchange_rate_limit(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    import agent_group.api as api_module

    monkeypatch.setattr(api_module, "SSE_HEARTBEAT_SEC", 0.05)

    settings = _settings(tmp_path)
    app = create_app(settings, adapters={})
    store = app.state.store
    gid = store.create_group(GroupCreate(name="SSE鉴权群")).id
    mgr = app.state.remote_auth
    # Per-client exchange rate limiter (10/min).
    for _ in range(10):
        assert mgr.allow_exchange("100.64.9.9") is True
    assert mgr.allow_exchange("100.64.9.9") is False
    assert mgr.allow_exchange("100.64.9.10") is True

    pairing = mgr.create_pairing([gid])
    session = mgr.exchange(pairing.code)
    assert session is not None
    token = session.token

    class FakeRequest:
        def __init__(self):
            self.cookies = {COOKIE_NAME: token}
            self.app = app
            self.client = SimpleNamespace(host="100.64.0.5")

        async def is_disconnected(self):
            return False

    route = next(r for r in app.routes if getattr(r, "path", None) == "/api/events")
    resp = await route.endpoint(FakeRequest(), group_id=None)
    it = resp.body_iterator
    first = await it.__anext__()
    assert "event: connected" in first
    pending = asyncio.create_task(it.__anext__())
    await asyncio.sleep(0.02)
    await app.state.bus.publish("message", {
        "id": 1, "content": "allowed",
        "attachments": [
            {"id": "ref1", "source_type": "local_ref", "original_name": "secret-local", "storage_path": "C:\\secret-local.png"},
            {"id": "a1", "source_type": "upload", "original_name": "ok.png", "storage_path": "C:\\files\\ok.png", "thumb_path": "C:\\files\\ok_thumb.png"},
        ],
    }, group_id=gid)
    chunk = await asyncio.wait_for(pending, timeout=1.0)
    assert "allowed" in chunk
    assert "secret-local" not in chunk and "C:\\\\secret-local" not in chunk
    assert "/api/files/a1/thumb" in chunk and "C:\\\\files" not in chunk

    # group_updated/member_updated use DTO whitelists; run_updated is not pushed to remote.
    await app.state.bus.publish("group_updated", {
        "id": gid, "name": "SSE鉴权群", "workspace_path": "C:\\ws-secret-path", "paused": False,
    }, group_id=gid)
    g_chunk = await asyncio.wait_for(it.__anext__(), timeout=1.0)
    assert "group_updated" in g_chunk and "workspace_path" not in g_chunk and "ws-secret-path" not in g_chunk
    await app.state.bus.publish("member_updated", {
        "id": "agy", "display_name": "Gemini", "role_prompt": "SECRET_ROLE",
        "effective_role_prompt": "SECRET_EFF_ROLE", "api_base": "http://secret-api", "api_key_env": "SECRET_ENV",
    }, group_id=gid)
    m_chunk = await asyncio.wait_for(it.__anext__(), timeout=1.0)
    assert "member_updated" in m_chunk and "SECRET_ROLE" not in m_chunk
    assert "SECRET_EFF_ROLE" not in m_chunk and "secret-api" not in m_chunk and "SECRET_ENV" not in m_chunk
    await app.state.bus.publish("run_updated", {"id": "run1", "prompt_text": "SECRET_RUN"}, group_id=gid)
    await app.state.bus.publish("message", {"id": 3, "content": "after-run"}, group_id=gid)
    after_run = await asyncio.wait_for(it.__anext__(), timeout=1.0)
    assert "after-run" in after_run and "run_updated" not in after_run and "SECRET_RUN" not in after_run

    # Revoke session while stream is idle: heartbeat revalidation must close it
    # without waiting for another published event.
    mgr.revoke(token)
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(it.__anext__(), timeout=0.6)
    await it.aclose()


def test_remote_attachment_auth_pairing_group_scope_and_local_ref_block(tmp_path):
    settings = _settings(tmp_path)
    app = create_app(settings, adapters={})
    store = app.state.store
    pipe = app.state.files
    g1 = store.create_group(GroupCreate(name="远程图群一", workspace_path=str(tmp_path / "ws-secret"))).id
    g2 = store.create_group(GroupCreate(name="远程图群二")).id
    a1 = pipe.ingest_upload(g1, "ok.png", _png_bytes())
    store.create_attachment(a1)
    local_file = tmp_path / "secret-local.png"
    local_file.write_bytes(_png_bytes((1, 2, 3)))
    ref = pipe.ingest_local_ref(g1, str(local_file))
    store.create_attachment(ref)
    a2 = pipe.ingest_upload(g2, "other.png", _png_bytes((9, 9, 9)))
    store.create_attachment(a2)
    if store.get_member_view(g1, "agy") is None:
        store.add_group_member(g1, "agy")
    msg1 = store.append_message(
        group_id=g1, sender_id="agy", sender_type="agent",
        content="g1 跨群搜索令牌alpha", chain_id="c1", hop=0,
        attachment_ids=[a1.id, ref.id],
    )
    msg2 = store.append_message(
        group_id=g2, sender_id="agy", sender_type="agent",
        content="g2 跨群搜索令牌alpha", chain_id="c2", hop=0,
        attachment_ids=[a2.id],
    )
    txt_secret = pipe.ingest_upload(g1, "secret.txt", "SECRET-EXTRACTED-TEXT".encode("utf-8"), "text/plain")
    store.create_attachment(txt_secret)
    store.append_message(
        group_id=g1, sender_id="agy", sender_type="agent",
        content="secret export 跨群搜索令牌alpha", chain_id="c3", hop=0,
        attachment_ids=[txt_secret.id],
    )

    with TestClient(app) as local:
        # Remote (non-loopback) without cookie: everything group-scoped is 404/403; pairing is local-only.
        remote = TestClient(app, base_url="http://testserver", client=("100.64.0.5", 50000))
        assert remote.get("/api/groups").status_code == 404
        assert remote.get(f"/api/files/{a1.id}/download").status_code == 404
        assert remote.get(f"/api/files/{a1.id}/thumb").status_code == 404
        assert remote.get(f"/api/groups/{g1}/messages").status_code == 404
        assert remote.get(f"/api/groups/{g1}/export").status_code == 404
        assert remote.get(f"/api/files/{a1.id}/preview").status_code == 404
        assert remote.get("/api/events").status_code == 404
        assert remote.post("/api/remote-auth/pair", json={"group_ids": [g1]}).status_code == 403

        pairing = local.post("/api/remote-auth/pair", json={"group_ids": [g1]}).json()
        code = pairing["code"]
        assert pairing["group_ids"] == [g1]
        # Remote exchanges one-time code -> HttpOnly SameSite cookie bound to g1 only.
        ex = remote.post("/api/remote-auth/exchange", json={"code": code})
        assert ex.status_code == 200
        assert remote.post("/api/remote-auth/exchange", json={"code": code}).status_code == 403
        status = remote.get("/api/remote-auth/status").json()
        assert status["authenticated"] is True and status["group_ids"] == [g1]

        # Allowed group read endpoints, with field-whitelist DTOs for remote clients.
        remote_groups = remote.get("/api/groups").json()
        assert remote_groups[0]["id"] == g1 and len(remote_groups) == 1
        assert "workspace_path" not in remote_groups[0], "remote group list must not leak workspace path"
        lm = remote_groups[0].get("last_message") or {}
        for att in lm.get("attachments", []):
            assert "storage_path" not in att and "extracted_text" not in att and "extracted_meta" not in att
        remote_detail = remote.get(f"/api/groups/{g1}").json()
        assert remote_detail["id"] == g1 and "workspace_path" not in remote_detail
        local_detail = local.get(f"/api/groups/{g1}").json()
        assert "workspace_path" in local_detail, "local loopback DTO remains complete"
        remote_members = remote.get(f"/api/groups/{g1}/members").json()
        assert any(m["id"] == "agy" for m in remote_members)
        for m in remote_members:
            assert "effective_role_prompt" not in m and "role_prompt" not in m and "api_base" not in m
            assert "workspace_path" not in m
        # Search endpoints enforce remote group scope (group search + global search).
        hit_group = remote.get(f"/api/groups/{g1}/search", params={"q": "跨群搜索令牌alpha"})
        assert hit_group.status_code == 200
        assert hit_group.json() and all(m["group_id"] == g1 for m in hit_group.json())
        assert remote.get(f"/api/groups/{g2}/search", params={"q": "跨群搜索令牌alpha"}).status_code == 404
        hit_all = remote.get("/api/search", params={"q": "跨群搜索令牌alpha"})
        assert hit_all.status_code == 200
        assert hit_all.json() and all(m["group_id"] == g1 for m in hit_all.json())
        local_all = local.get("/api/search", params={"q": "跨群搜索令牌alpha"}).json()
        assert {m["group_id"] for m in local_all} == {g1, g2}
        assert remote.get(f"/api/groups/{g1}/messages").status_code == 200
        history = remote.get(f"/api/groups/{g1}/messages").json()
        hist_msg = next(m for m in history if m["id"] == msg1.id)
        assert [a["id"] for a in hist_msg["attachments"]] == [a1.id], "remote history must hide local_ref attachments"
        assert "storage_path" not in hist_msg["attachments"][0]
        assert "storage_path" not in remote.get("/api/search", params={"q": "跨群搜索令牌alpha"}).text
        assert remote.get(f"/api/groups/{g1}/export?format=json").status_code == 200
        export_body = remote.get(f"/api/groups/{g1}/export?format=json").text
        assert "storage_path" not in export_body and "extracted_text" not in export_body
        assert "SECRET-EXTRACTED-TEXT" not in export_body
        assert str(local_file) not in export_body and ref.id not in export_body
        assert "ws-secret" not in export_body
        assert "role_prompt" not in export_body and "effective_role_prompt" not in export_body
        assert "api_base" not in export_body and "api_key_env" not in export_body
        assert '"runs": []' in export_body
        for fmt in ("md", "html"):
            eb = remote.get(f"/api/groups/{g1}/export?format={fmt}").text
            assert "ws-secret" not in eb and "SECRET-EXTRACTED-TEXT" not in eb
        assert remote.get(f"/api/groups/{g1}/runs").status_code == 404, "default-deny closes runs for remote"
        assert remote.get(f"/api/runs/anything").status_code == 404
        assert remote.get(f"/api/files/{a1.id}/download").status_code == 200
        assert remote.get(f"/api/files/{a1.id}/thumb").status_code == 200
        preview_remote = remote.get(f"/api/files/{a1.id}/preview").json()
        assert preview_remote["id"] == a1.id
        assert "storage_path" not in preview_remote
        assert preview_remote.get("thumb_path") == f"/api/files/{a1.id}/thumb"
        assert "extracted_text" not in preview_remote and "extracted_meta" not in preview_remote
        preview_local = local.get(f"/api/files/{a1.id}/preview").json()
        assert preview_local.get("storage_path"), "local preview keeps full attachment DTO"
        # local_ref and other-group attachments/history/export forbidden even for authenticated session.
        assert remote.get(f"/api/files/{ref.id}/download").status_code == 404
        assert remote.get(f"/api/files/{ref.id}/preview").status_code == 404
        assert remote.get(f"/api/files/{a2.id}/download").status_code == 404
        files = remote.get(f"/api/groups/{g1}/files").json()
        assert {f["id"] for f in files} == {a1.id, txt_secret.id}
        assert all(f["source_type"] != "local_ref" for f in files)
        for f in files:
            assert "storage_path" not in f and "extracted_text" not in f and "extracted_meta" not in f
            if f["id"] == a1.id:
                assert f.get("thumb_path") == f"/api/files/{a1.id}/thumb"
        local_files = local.get(f"/api/groups/{g1}/files").json()
        assert any(f.get("storage_path") for f in local_files), "local loopback keeps full attachment DTO"
        assert remote.get(f"/api/groups/{g2}/messages").status_code == 404
        assert remote.get(f"/api/groups/{g2}/export").status_code == 404
        assert remote.get(f"/api/groups/{g2}/files").status_code == 404
        assert remote.get(f"/api/events?group_id={g2}").status_code == 404
        # Default-deny middleware: non-whitelisted remote reads are 404, writes are 403.
        for blocked_get in (
            f"/api/groups/{g1}/members/agy/inbox",
            f"/api/groups/{g1}/members/agy/session",
            f"/api/groups/{g1}/runs",
            "/api/runs/anything",
            "/api/settings",
            "/api/models/catalog",
            "/api/vault/status",
            "/api/vault/items",
            "/api/groups/x/files/local-ref",
        ):
            assert remote.get(blocked_get).status_code == 404, blocked_get
        for method, blocked_write in (
            ("POST", f"/api/groups/{g1}/messages"),
            ("PATCH", f"/api/groups/{g1}"),
            ("DELETE", f"/api/groups/{g1}"),
            ("POST", f"/api/groups/{g1}/admin/nudge"),
            ("POST", f"/api/groups/{g1}/roundtable"),
            ("POST", f"/api/groups/{g1}/summarize"),
            ("POST", "/api/vault/items"),
            ("PATCH", "/api/settings"),
            ("DELETE", f"/api/files/{a1.id}"),
            ("PATCH", f"/api/messages/{msg1.id}"),
            ("DELETE", f"/api/messages/{msg1.id}"),
            ("POST", f"/api/messages/{msg1.id}/pin"),
            ("POST", f"/api/messages/{msg1.id}/rerun"),
            ("POST", "/api/runs/anything/retry"),
            ("POST", "/api/runs/anything/cancel"),
        ):
            r = remote.request(method, blocked_write, json={"content": "x"})
            assert r.status_code == 403, (method, blocked_write, r.status_code)
        assert store.get_group(g1) is not None, "remote delete-group attempt must not delete"
        assert store.get_message(msg1.id).content.startswith("g1"), "remote edit/delete must not mutate"
        # Local media/local_ref endpoints never accept remote requests (router loopback gate).
        assert remote.get("/api/local/media", params={"att_id": a1.id}).status_code == 403
        assert remote.post("/api/local/open", json={"att_id": a1.id}).status_code == 403
        # Local loopback still works normally without pairing.
        assert local.get(f"/api/files/{ref.id}/download").status_code == 200
        assert local.get(f"/api/groups/{g2}/messages").status_code == 200

        # HTTPS exchange cookie is marked Secure.
        code2 = local.post("/api/remote-auth/pair", json={"group_ids": [g1]}).json()["code"]
        remote_https = TestClient(app, base_url="https://testserver", client=("100.64.0.6", 50000))
        ex2 = remote_https.post("/api/remote-auth/exchange", json={"code": code2})
        assert ex2.status_code == 200
        cookie_hdr = ex2.headers.get("set-cookie", "").lower()
        assert "secure" in cookie_hdr and "httponly" in cookie_hdr and "samesite=lax" in cookie_hdr
