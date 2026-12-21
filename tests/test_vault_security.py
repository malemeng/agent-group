"""Credential vault: DPAPI at-rest, admin/run auth separation, HTTP proxy, redaction, export isolation."""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_group.adapters.base import HarnessAdapter, RunRequest, RunResult
from agent_group.adapters.openai_compat import OpenAICompatAdapter
from agent_group.api import create_app
from agent_group.config import AppSettings
from agent_group.models import AdapterHealth, GroupUpdate, MemberUpdate
from agent_group.vault import (
    VaultDecryptError,
    SecretRedactor,
    decrypt_payload,
    encrypt_payload,
)

ADMIN_TOKEN = "vault-admin-test-token-1234567890"


class FakeAdapter(HarnessAdapter):
    def __init__(self, harness: str, handler):
        self.harness = harness
        self.supports_native_images = False
        self.supports_session_resume = False
        self._handler = handler

    async def probe(self) -> AdapterHealth:
        return AdapterHealth(harness=self.harness, available=True, detail="fake")

    async def run(self, req: RunRequest) -> RunResult:
        return await self._handler(req)


def _app(tmp_path, handler=None):
    async def ok(req: RunRequest) -> RunResult:
        return RunResult(ok=True, text="收到", duration_ms=1)

    fn = handler or ok
    adapters = {name: FakeAdapter(name, fn) for name in ("agy", "dsh", "codex", "qoder_cli", "openai_compat")}
    settings = AppSettings(
        data_dir=tmp_path / "data",
        web_dir=tmp_path / "web",
        auto_debounce_ms=50,
        auto_max_wait_ms=200,
        vault_admin_token=ADMIN_TOKEN,
    )
    return create_app(settings, adapters=adapters)


def _wait_until(pred, timeout=4.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.025)
    return False


@contextmanager
def _http_server():
    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # noqa: N802
            return

        def _send(self, status: int, body: str, *, content_type="application/json", headers=None):
            raw = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _record(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
            seen.append({
                "method": self.command,
                "path": self.path,
                "auth": self.headers.get("Authorization", ""),
                "body": body,
            })

        def do_GET(self):  # noqa: N802
            self._record()
            if self.path.startswith("/redirect"):
                self._send(302, "", headers={"Location": "/ok"})
                return
            if self.path.startswith("/echo"):
                self._send(200, json.dumps({"auth": self.headers.get("Authorization", ""), "path": self.path}))
                return
            if self.path.startswith("/big"):
                self._send(200, "x" * 300000, content_type="text/plain")
                return
            self._send(200, json.dumps({"ok": True, "path": self.path}))

        def do_POST(self):  # noqa: N802
            self._record()
            if self.path.startswith("/v1/chat/completions"):
                self._send(200, json.dumps({
                    "choices": [{"message": {"content": "hello from fake openai"}}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 4},
                }))
                return
            self._send(200, json.dumps({"written": True, "auth": self.headers.get("Authorization", "")}))

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", server.server_address[1], seen
    finally:
        server.shutdown()
        server.server_close()


def _admin_headers():
    return {"X-Vault-Admin-Token": ADMIN_TOKEN}


def _group(client, name="vault", **kw):
    payload = {
        "name": name,
        "trigger_mode": "mention",
        "admin_member_id": "agy",
        "admin_mode": "proactive",
    }
    payload.update(kw)
    return client.post("/api/groups", json=payload).json()["id"]


def _create_http_item(client, gid, member_id, base_url, *, alias="echo-api", secret="sk-http-SECRET-123456", ops=None):
    operations = ops or {
        "ok": {"method": "GET", "path": "/ok", "query_keys": ["q"]},
        "echo": {"method": "GET", "path": "/echo", "query_keys": []},
        "redirect": {"method": "GET", "path": "/redirect", "query_keys": []},
        "write": {"method": "POST", "path": "/write", "allow_body": True},
        "big": {"method": "GET", "path": "/big", "query_keys": []},
    }
    body = {
        "alias": alias,
        "kind": "http",
        "scope": {"group_ids": [gid], "member_ids": [member_id]},
        "meta": {"description": "外部 HTTP 服务", "operations": operations},
        "payload": {"base_url": base_url, "secret": secret, "auth_header": "Authorization", "auth_prefix": "Bearer "},
    }
    r = client.post("/api/vault/items", json=body, headers=_admin_headers())
    assert r.status_code == 200, r.text
    return r.json()["item"]


def test_dpapi_roundtrip_entropy_binding_and_redactor_stream():
    cipher = encrypt_payload("vlt-immutable-id", {"value": "sk-test-SECRET-987654"})
    assert cipher.startswith("dpapi:v1:") and "sk-test" not in cipher
    assert decrypt_payload("vlt-immutable-id", cipher) == {"value": "sk-test-SECRET-987654"}
    # Wrong item id (entropy mismatch) and tampered ciphertext fail closed.
    with pytest.raises(VaultDecryptError):
        decrypt_payload("vlt-other-id", cipher)
    bad = cipher[:-6] + ("AAAAAA" if not cipher.endswith("AAAAAA") else "BBBBBB")
    with pytest.raises(VaultDecryptError):
        decrypt_payload("vlt-immutable-id", bad)

    red = SecretRedactor()
    secret = "sk-test-SECRET-987654"
    red.register(secret)
    stream = red.stream_redactor()
    out = ""
    for chunk in ("prefix sk-te", "st-SECRET-", "987654 suffix"):
        out += stream.feed(chunk)
    out += stream.flush()
    assert secret not in out and "sk-te" not in out
    assert "[REDACTED]" in out and out.startswith("prefix ") and out.endswith(" suffix")
    red.unregister(secret)
    assert red.redact_text(secret) == secret


def test_vault_admin_auth_crud_no_plaintext_ssh_and_export_exclusion(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        gid = _group(client, "凭证群")
        client.post(f"/api/groups/{gid}/messages", json={"content": "普通消息"})
        # Management requires independent admin token; even a valid run token cannot CRUD/list.
        assert client.get("/api/vault/items").status_code == 403
        run_token = app.state.vault.issue_run_token("run-mgmt", gid, "agy")
        assert client.get("/api/vault/items", headers={"X-Agent-Group-Run-Token": run_token}).status_code == 403
        assert client.get("/api/vault/items", headers={"Authorization": f"Bearer {run_token}"}).status_code == 403
        assert client.get("/api/vault/audit", headers={"X-Agent-Group-Run-Token": run_token}).status_code == 403
        assert client.post("/api/vault/items", json={}, headers={"X-Agent-Group-Run-Token": run_token}).status_code == 403
        # Management token itself is registered in the redactor (never echoed into logs/SSE/messages).
        red = app.state.vault.redactor.redact_text(f"prefix {ADMIN_TOKEN} suffix")
        assert ADMIN_TOKEN not in red and "[REDACTED]" in red

        secret = "sk-api-SECRET-abcdef123456"
        r = client.post("/api/vault/items", headers=_admin_headers(), json={
            "alias": "MY_API_KEY",
            "kind": "api_key",
            "scope": {"group_ids": [gid], "member_ids": ["agy"]},
            "meta": {"description": "测试 Key", "allowed_api_bases": ["https://api.example.com/v1"]},
            "payload": {"value": secret},
        })
        assert r.status_code == 200, r.text
        item = r.json()["item"]
        assert secret not in json.dumps(item) and "secret_cipher" not in item
        item_id = item["id"]

        ssh_key = "-----BEGIN PRIVATE KEY-----FAKEKEY-----END PRIVATE KEY-----"
        host = "prod-server.internal.example"
        r2 = client.post("/api/vault/items", headers=_admin_headers(), json={
            "alias": "prod-web",
            "kind": "ssh",
            "scope": {"group_ids": [gid], "member_ids": ["agy"]},
            "meta": {"description": "生产服务器（仅保存）"},
            "payload": {"host": host, "port": 22, "username": "root", "private_key": ssh_key},
        })
        assert r2.status_code == 200, r2.text
        assert host not in json.dumps(r2.json()) and ssh_key not in json.dumps(r2.json())

        listed = client.get("/api/vault/items", headers=_admin_headers()).json()
        dumped = json.dumps(listed)
        assert secret not in dumped and ssh_key not in dumped and host not in dumped
        assert {i["alias"] for i in listed["items"]} == {"MY_API_KEY", "prod-web"}
        # DB at rest never stores plaintext secret; ciphertext is DPAPI envelope.
        raw_db = Path(app.state.settings.db_path).read_bytes()
        assert secret.encode() not in raw_db and ssh_key.encode() not in raw_db
        row = store.get_vault_item(item_id)
        assert row["secret_cipher"].startswith("dpapi:v1:")

        # Renaming alias keeps decryption working (entropy binds immutable item_id only).
        r3 = client.put(f"/api/vault/items/{item_id}", headers=_admin_headers(), json={"alias": "RENAMED_KEY"})
        assert r3.status_code == 200 and r3.json()["item"]["alias"] == "RENAMED_KEY"
        resolved = store.get_vault_item(item_id)
        assert decrypt_payload(item_id, resolved["secret_cipher"])["value"] == secret

        # Export bundles (json/html/md) never contain vault items/secrets.
        for fmt in ("json", "md", "html"):
            exp = client.get(f"/api/groups/{gid}/export?format={fmt}")
            assert exp.status_code == 200
            body = exp.text
            assert secret not in body and ssh_key not in body and host not in body
            assert "vault_items" not in body and "RENAMED_KEY" not in body

        # Delete removes item; audit never contains secret/private key.
        assert client.delete(f"/api/vault/items/{item_id}", headers=_admin_headers()).status_code == 200
        assert client.get(f"/api/vault/items", headers=_admin_headers()).json()["items"][0]["alias"] == "prod-web"
        audit = client.get("/api/vault/audit", headers=_admin_headers()).json()["audit"]
        assert audit and secret not in json.dumps(audit) and ssh_key not in json.dumps(audit)


def test_http_proxy_binding_auth_revoke_and_redaction(tmp_path):
    with _http_server() as (base, port, seen):
        app = _app(tmp_path)
        with TestClient(app) as client:
            gid = _group(client, "代理群", access_mode="readonly")
            full_gid = _group(client, "可写群", access_mode="full_access")
            item = _create_http_item(client, gid, "agy", base)
            full_item = _create_http_item(client, full_gid, "agy", base, alias="write-api")
            token = app.state.vault.issue_run_token("run-proxy", gid, "agy")

            def call(body, tok=token, hdr="X-Agent-Group-Run-Token"):
                headers = {hdr: tok} if hdr else {}
                if hdr == "Authorization":
                    headers = {"Authorization": f"Bearer {tok}"}
                return client.post("/api/vault/http-call", json=body, headers=headers)

            # Neutral call with fixed operation/query key.
            r = call({"alias": "echo-api", "operation": "ok", "query": {"q": "hello"}})
            assert r.status_code == 200, r.text
            data = r.json()
            assert data["status_code"] == 200
            # Echo response contains Authorization header -> secret must be redacted.
            r_echo = call({"alias": "echo-api", "operation": "echo"})
            assert r_echo.status_code == 200
            assert "sk-http-SECRET-123456" not in r_echo.json()["body_text"]
            assert "[REDACTED]" in r_echo.json()["body_text"]
            assert seen[-1]["auth"] == "Bearer sk-http-SECRET-123456"

            # Arbitrary URL/header fields rejected before request.
            before = len(seen)
            r_bad = call({"alias": "echo-api", "operation": "ok", "url": "http://evil.example/"})
            assert r_bad.status_code == 400 and len(seen) == before
            r_bad2 = call({"alias": "echo-api", "operation": "ok", "headers": {"X": "1"}})
            assert r_bad2.status_code == 400 and len(seen) == before
            # Query keys not whitelisted / body not allowed.
            assert call({"alias": "echo-api", "operation": "ok", "query": {"evil": "1"}}).status_code == 403
            assert call({"alias": "echo-api", "operation": "ok", "body": {"a": 1}}).status_code == 403
            # Redirect boundary blocked.
            assert call({"alias": "echo-api", "operation": "redirect"}).status_code == 403
            # Readonly group blocks write operation; full_access group allows it.
            assert call({"alias": "echo-api", "operation": "write", "body": {"x": 1}}).status_code == 403
            full_token = app.state.vault.issue_run_token("run-write", full_gid, "agy")
            r_write = call({"alias": "write-api", "operation": "write", "body": {"x": 1}}, tok=full_token)
            assert r_write.status_code == 200 and r_write.json()["status_code"] == 200
            # Big response truncated cap.
            r_big = call({"alias": "echo-api", "operation": "big"})
            assert r_big.status_code == 200 and r_big.json()["truncated"] is True
            assert len(r_big.json()["body_text"]) <= 262144

            # Scope mismatch (token for another member/group) denied.
            wrong_token = app.state.vault.issue_run_token("run-wrong", gid, "dsh")
            assert call({"alias": "echo-api", "operation": "ok"}, tok=wrong_token).status_code == 403
            # Revocation immediately invalidates subsequent calls.
            app.state.vault.revoke_run("run-proxy")
            assert call({"alias": "echo-api", "operation": "ok"}).status_code == 403
            # Audit records exist and leak neither secret nor query values.
            audit = client.get("/api/vault/audit", headers=_admin_headers()).json()["audit"]
            audit_text = json.dumps(audit)
            assert "sk-http-SECRET-123456" not in audit_text
            assert "hello" not in audit_text
            actions = [a["action"] for a in audit]
            assert "http_call" in actions
            # Run token cannot read management endpoints.
            assert client.get("/api/vault/items", headers={"X-Agent-Group-Run-Token": full_token}).status_code == 403
            assert client.get("/api/vault/available", headers=_admin_headers()).status_code == 403
            av = client.get("/api/vault/available", headers={"Authorization": f"Bearer {full_token}"})
            assert av.status_code == 200
            aliases = [i["alias"] for i in av.json()["items"]]
            assert "write-api" in aliases and "sk-http" not in json.dumps(av.json())


def test_openai_vault_binding_fail_closed_and_in_memory_key(tmp_path):
    with _http_server() as (base, port, seen):
        app = _app(tmp_path)
        with TestClient(app) as client:
            gid = _group(client, "OpenAI绑定", access_mode="full_access")
            secret = "sk-openai-VAULT-SECRET-555"
            base_v1 = base + "/v1"
            r = client.post("/api/vault/items", headers=_admin_headers(), json={
                "alias": "MY_OAI_KEY",
                "kind": "api_key",
                "scope": {"group_ids": [gid], "member_ids": ["agy"]},
                "meta": {"description": "OpenAI key", "allowed_api_bases": [base_v1]},
                "payload": {"value": secret},
            })
            assert r.status_code == 200
            item_id = r.json()["item"]["id"]
            # Resolution checks scope + api_base; wrong base / unauthorized member denied.
            svc = app.state.vault
            key, state = svc.resolve_openai_key("MY_OAI_KEY", gid, "agy", base_v1, run_id="r1")
            assert state == "ok" and key == secret
            assert svc.resolve_openai_key("MY_OAI_KEY", gid, "agy", "https://evil.example/v1", run_id="r2") == (None, "denied")
            assert svc.resolve_openai_key("MY_OAI_KEY", gid, "dsh", base_v1, run_id="r3") == (None, "denied")
            assert svc.resolve_openai_key("NO_SUCH_KEY", gid, "agy", base_v1) == (None, "legacy")

            # Adapter: denied state rejects without touching network and does NOT fall back to os.environ.
            os.environ["MY_OAI_KEY"] = "sk-host-FALLBACK-SHOULD-NOT-LEAK"
            saved_proxy = {k: os.environ.pop(k) for k in list(os.environ) if k.lower().endswith("_proxy")}
            try:
                req_denied = RunRequest(
                    run_id="r-denied", group_id=gid, member_id="agy", prompt="hi",
                    cwd=tmp_path, api_base=base_v1, api_key_env="MY_OAI_KEY",
                    vault_api_key_state="denied", vault_api_key_error="未授权",
                )
                res = asyncio.run(OpenAICompatAdapter().run(req_denied))
                assert not res.ok and "凭证授权失败" in (res.error_summary or "")
                assert len(seen) == 0

                # Adapter: ok state uses vault key, not host env.
                req_ok = RunRequest(
                    run_id="r-ok", group_id=gid, member_id="agy", prompt="hi",
                    cwd=tmp_path, api_base=base_v1, api_key_env="MY_OAI_KEY",
                    vault_api_key=secret, vault_api_key_state="ok",
                )
                res2 = asyncio.run(OpenAICompatAdapter().run(req_ok))
                assert res2.ok and "hello from fake openai" in res2.text
                assert seen and seen[-1]["auth"] == f"Bearer {secret}"
                assert "sk-host-FALLBACK" not in json.dumps(seen)
            finally:
                os.environ.pop("MY_OAI_KEY", None)
                os.environ.update(saved_proxy)

            # Tampered ciphertext -> fail closed (never fall back to host env).
            store = app.state.store
            store.update_vault_item(item_id, {"secret_cipher": "dpapi:v1:AAAA"})
            assert svc.resolve_openai_key("MY_OAI_KEY", gid, "agy", base_v1, run_id="r4") == (None, "denied")
            req_bad = RunRequest(
                run_id="r-bad", group_id=gid, member_id="agy", prompt="hi",
                cwd=tmp_path, api_base=base_v1, api_key_env="MY_OAI_KEY",
                vault_api_key_state="denied", vault_api_key_error="解密失败",
            )
            res_bad = asyncio.run(OpenAICompatAdapter().run(req_bad))
            assert not res_bad.ok and "凭证授权失败" in (res_bad.error_summary or "")


def test_scheduler_prompt_directory_token_lifecycle_and_redaction(tmp_path):
    captured: dict[str, RunRequest] = {}
    secret = "sk-run-SECRET-777888"

    async def handler(req: RunRequest) -> RunResult:
        captured["req"] = req
        return RunResult(
            ok=True,
            text=f"回复里带了 {secret} 和令牌 {req.extra_env.get('AGENT_GROUP_RUN_TOKEN','')}",
            stdout_text=f"stdout {secret}",
            stderr_text=f"stderr {secret}",
            trace=[{"id": "t1", "title": f"trace {secret}", "status": "done"}],
            duration_ms=1,
        )

    app = _app(tmp_path, handler=handler)
    with TestClient(app) as client:
        store = app.state.store
        gid = _group(client, "红队", access_mode="full_access")
        # Turn agy into an openai_compat member bound to the vault key.
        with _http_server() as (base, _port, _seen):
            base_v1 = base + "/v1"
            store.update_member("agy", MemberUpdate(harness="openai_compat", api_base=base_v1, api_key_env="MY_OAI_KEY"))
            for body in [
                {
                    "alias": "MY_OAI_KEY", "kind": "api_key",
                    "scope": {"group_ids": [gid], "member_ids": ["agy"]},
                    "meta": {"description": "模型 Key", "allowed_api_bases": [base_v1]},
                    "payload": {"value": secret},
                },
                {
                    "alias": "github-proxy", "kind": "http",
                    "scope": {"group_ids": [gid], "member_ids": ["agy"]},
                    "meta": {
                        "description": "查询仓库",
                        "operations": {"get_repo": {"method": "GET", "path": "/ok", "query_keys": []}},
                    },
                    "payload": {"base_url": base, "secret": "sk-http-other-SECRET"},
                },
            ]:
                assert client.post("/api/vault/items", json=body, headers=_admin_headers()).status_code == 200

            client.post(f"/api/groups/{gid}/messages", json={"content": "@agy 开始"})
            assert _wait_until(
                lambda: any(m.sender_id == "agy" and m.msg_type == "chat" for m in store.list_messages(gid)),
                timeout=4.0,
            )
            req = captured.get("req")
            assert req is not None
            assert req.vault_api_key == secret and req.vault_api_key_state == "ok"
            token = req.extra_env.get("AGENT_GROUP_RUN_TOKEN")
            assert token and token.startswith("vrt_")
            # Prompt/directory only have aliases + descriptions, never plaintext secrets.
            prompt_blob = (req.static_system_prompt or "") + "\n" + req.prompt
            assert "github-proxy" in req.static_system_prompt and "MY_OAI_KEY" in req.static_system_prompt
            assert secret not in prompt_blob and "sk-http-other-SECRET" not in prompt_blob
            # Stored reply/trace/run records are redacted; token itself also redacted.
            agy_msg = next(m for m in store.list_messages(gid) if m.sender_id == "agy" and m.msg_type == "chat")
            assert secret not in agy_msg.content and token not in agy_msg.content
            assert "[REDACTED]" in agy_msg.content
            assert secret not in json.dumps(agy_msg.metadata)
            assert token not in json.dumps(agy_msg.metadata)
            run = store.list_runs(gid)[0]
            assert secret not in (run.prompt_text or "") and token not in (run.prompt_text or "")
            assert secret not in (run.stdout_text or "") and secret not in (run.stderr_text or "")
            assert token not in (run.stdout_text or "") and token not in (run.stderr_text or "")
            # Token revoked after run finally; no longer authenticates.
            assert app.state.vault.authenticate_token(token) is None
            # Export clean too.
            exp = client.get(f"/api/groups/{gid}/export?format=json").text
            assert secret not in exp and token not in exp


@pytest.mark.asyncio
async def test_stream_emitter_rolling_redaction_and_request_repr(tmp_path):
    secret = "sk-stream-SECRET-42"
    red = SecretRedactor()
    red.register(secret)

    class FakeBus:
        def __init__(self):
            self.events = []

        async def publish(self, event, data, group_id=None):
            self.events.append((event, data))

    from types import SimpleNamespace
    from agent_group.scheduler import GroupScheduler

    bus = FakeBus()
    sched = GroupScheduler(
        AppSettings(data_dir=tmp_path / "d"),
        store=SimpleNamespace(get_setting=lambda k: None),
        bus=bus,
        adapters={},
        vault=SimpleNamespace(redactor=red),
    )
    on_stream, emit_forced = sched._make_stream_emitter("run-stream", "g1", "agy")
    await on_stream({"phase": "思考中…", "draft_text": "prefix sk-stream-"})
    await on_stream({"phase": "整理回复…", "draft_text": "prefix sk-stream-SECRET"})
    await on_stream({"phase": "完成", "draft_text": "prefix sk-stream-SECRET-42 suffix"})
    await emit_forced("完成", draft_text="", done=True)
    for _event, data in bus.events:
        draft = data.get("draft_text") or ""
        assert "sk-stream-" not in draft, draft
        assert secret not in draft
    assert any("[REDACTED]" in (d.get("draft_text") or "") for _e, d in bus.events)

    # Cross-event split trace: live SSE trace only carries structural fields, so two events
    # whose free-text titles split the secret cannot be concatenated back into it.
    bus.events.clear()
    split_secret = "sk-split-TRACE-999"
    red.register(split_secret)
    try:
        on_stream2, emit_forced2 = sched._make_stream_emitter("run-split-trace", "g1", "agy")
        await on_stream2({
            "phase": "追踪1", "draft_text": "",
            "trace": [{"id": "step1", "kind": "tool", "title": "sk-split-", "detail": "part1", "status": "running"}],
        })
        await on_stream2({
            "phase": "追踪2", "draft_text": "",
            "trace": [
                {"id": "step1", "kind": "tool", "title": "sk-split-", "detail": "part1", "status": "running"},
                {"id": "step2", "kind": "tool", "title": "TRACE-999", "detail": "part2", "status": "done"},
            ],
        })
        await emit_forced2("完成", draft_text="", done=True)
        titles: list[str] = []
        sent_ids: list[str] = []
        for _event, data in bus.events:
            for entry in data.get("trace") or []:
                assert "detail" not in entry, entry
                assert entry.get("title") in {"思考", "工具调用", "错误", "状态"}, entry
                titles.append(str(entry.get("title") or ""))
                sent_ids.append(str(entry.get("id") or ""))
        assert split_secret not in "".join(titles)
        assert split_secret not in json.dumps([d for _e, d in bus.events], ensure_ascii=False)
        assert sent_ids[:3] == ["step-1", "step-1", "step-2"]

        # Live structural whitelist: adapter-controlled id/kind/status/phase/title/detail
        # fragments must never be published, even split across multiple events/forced emits.
        adv = "sk-live-ADV-777"
        red.register(adv)
        try:
            bus.events.clear()
            on3, forced3 = sched._make_stream_emitter("run-adv", "g1", "agy")
            await on3({
                "phase": "sk-live-",
                "draft_text": "",
                "trace": [{"id": "sk-live-", "kind": "sk-live-", "status": "sk-live-",
                           "title": "sk-live-", "detail": "sk-live-"}],
            })
            await on3({
                "phase": "ADV-777",
                "draft_text": "",
                "trace": [{"id": "ADV-777", "kind": "ADV-777", "status": "ADV-777",
                           "title": "ADV-777", "detail": "ADV-777"}],
            })
            await forced3("ADV-777", draft_text="", done=True,
                          trace=[{"id": "ADV-777", "kind": "ADV-777", "status": "ADV-777",
                                  "title": "ADV-777"}])
            serialized = json.dumps([d for _e, d in bus.events], ensure_ascii=False)
            assert adv not in serialized
            assert "sk-live-" not in serialized and "ADV-777" not in serialized
            for _e, data in bus.events:
                assert data["phase"] in {
                    "启动中", "思考中", "工具调用", "执行中", "完成", "失败", "已取消", "等待中", "超时",
                }
                for entry in data.get("trace") or []:
                    assert set(entry) <= {"id", "kind", "status", "title", "duration_ms"}, entry
                    assert str(entry["id"]).startswith("step-")
                    assert entry["kind"] in {"thinking", "tool", "error", "status"}
                    assert entry["status"] in {"running", "done", "error"}
                    assert entry["title"] == {
                        "thinking": "思考", "tool": "工具调用", "error": "错误", "status": "状态",
                    }[entry["kind"]]
            # Stable server-side id_map: same raw id across events keeps the same step id.
            sent_trace = [entry for _e, d in bus.events for entry in (d.get("trace") or [])]
            assert sent_trace and all(entry["id"].startswith("step-") for entry in sent_trace)
        finally:
            red.unregister(adv)

        # Final persisted trace with active credentials: conservative structural-only output,
        # even when secret fragments live in title/detail of different entries with ordinary
        # text interleaved (cannot reconstruct by any field combination).
        from agent_group.adapters.base import RunResult
        res = RunResult(
            ok=True, text="ok",
            trace=[
                {"id": "t1", "kind": "status", "title": "sk-split-", "detail": "ordinary-bridge", "status": "done"},
                {"id": "t2", "kind": "status", "title": "more ordinary", "detail": "TRACE-999", "status": "done"},
            ],
        )
        clean = sched._redact_result(res)
        joined = "".join(
            v for entry in (clean.trace or []) for v in entry.values() if isinstance(v, str)
        )
        assert split_secret not in joined
        assert "ordinary-bridge" not in joined and "more ordinary" not in joined
        assert len(clean.trace or []) == 2
        for entry in clean.trace or []:
            assert set(entry) <= {"id", "kind", "status", "title", "duration_ms"}, entry
            assert str(entry["id"]).startswith("step-")
            assert entry["title"] == "状态" and entry["kind"] == "status"

        # Same-entry cross-field split also disappears under structural-only policy.
        res2 = RunResult(
            ok=True, text="ok",
            trace=[{"id": "t1", "kind": "status", "title": "sk-split-", "detail": "TRACE-999", "status": "done"}],
        )
        clean2 = sched._redact_result(res2)
        assert split_secret not in json.dumps(clean2.trace or [], ensure_ascii=False)
        first = (clean2.trace or [{}])[0]
        assert "detail" not in first and first.get("title") == "状态"
    finally:
        red.unregister(split_secret)

    token = "vrt_" + "A" * 40
    req = RunRequest(
        run_id="r1", group_id="g1", member_id="agy", prompt="hi", cwd=tmp_path,
        vault_api_key=secret, vault_api_key_state="ok",
        extra_env={"AGENT_GROUP_RUN_TOKEN": token},
    )
    shown = repr(req)
    assert secret not in shown and token not in shown


def test_child_env_whitelist_hides_host_secrets_and_admin_token(monkeypatch):
    from agent_group.adapters.base import build_child_env

    monkeypatch.setenv("AGENT_GROUP_VAULT_ADMIN_TOKEN", "admin-secret-env-token")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-host-UNRELATED-SECRET")
    monkeypatch.setenv("RANDOM_HOST_SECRET", "should-not-inherit")
    monkeypatch.setenv("PATH", "C:\\Windows\\System32")
    env = build_child_env({"AGENT_GROUP_RUN_TOKEN": "vrt_run_token_only"})
    assert env["PATH"] == "C:\\Windows\\System32"
    assert env["AGENT_GROUP_RUN_TOKEN"] == "vrt_run_token_only"
    for bad in ("AGENT_GROUP_VAULT_ADMIN_TOKEN", "OPENAI_API_KEY", "RANDOM_HOST_SECRET"):
        assert bad not in env
    joined = json.dumps(env)
    assert "admin-secret-env-token" not in joined
    assert "sk-host-UNRELATED-SECRET" not in joined
    assert "should-not-inherit" not in joined


def test_redaction_failure_fails_closed_for_store_and_bus(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        bus = app.state.bus
        secret = "sk-should-never-leak-999"
        boom_count = {"n": 0}

        def broken_redactor(obj):
            boom_count["n"] += 1
            raise RuntimeError("redactor exploded")

        # Direct store fail-closed with broken redactor: neither content nor metadata leak.
        store.set_redactor(broken_redactor)
        try:
            gid = _group(client, "fail-closed-store")
            msg = store.append_message(
                group_id=gid, sender_id="agy", sender_type="agent", msg_type="chat",
                content=f"leak {secret}", chain_id="c1", hop=0, metadata={"trace": [{"detail": secret}]},
            )
            assert secret not in msg.content and "[REDACTED]" in msg.content
            assert secret not in json.dumps(msg.metadata)
            rid = store.create_run(
                group_id=gid, member_id="agy", trigger_msg_id=msg.id, chain_id="c1", hop=0,
            ).id
            updated = store.update_run(rid, error_summary=f"err {secret}", stdout_text=f"out {secret}")
            assert secret not in (updated.error_summary or "")
            assert secret not in (updated.stdout_text or "")
        finally:
            store.set_redactor(app.state.vault.redactor.redact_obj)

        # Bus fail-closed with broken redactor: published event contains no raw secret.
        bus.set_redactor(broken_redactor)
        try:
            # Use a fresh bus in a dedicated loop for deterministic in-test verification.
            from agent_group.bus import EventBus
            bus2 = EventBus()
            bus2.set_redactor(broken_redactor)
            async def run_bus():
                agen = bus2.subscribe()
                reader = asyncio.ensure_future(agen.__anext__())
                await asyncio.sleep(0.01)
                await bus2.publish("message", {"content": f"leak {secret}", "nested": {"x": secret}}, group_id="g1")
                evt = await asyncio.wait_for(reader, timeout=1.0)
                await agen.aclose()
                return evt
            evt = asyncio.run(run_bus())
            dumped = json.dumps(evt.data)
            assert secret not in dumped and "[REDACTED]" in dumped
            assert boom_count["n"] >= 2
        finally:
            bus.set_redactor(app.state.vault.redactor.redact_obj)


def test_token_expiry_and_concurrent_run_isolation(tmp_path):
    with _http_server() as (base, _port, _seen):
        app = _app(tmp_path)
        with TestClient(app) as client:
            g1 = _group(client, "并发A")
            g2 = _group(client, "并发B")
            _create_http_item(client, g1, "agy", base, alias="api-a")
            _create_http_item(client, g2, "dsh", base, alias="api-b")
            svc = app.state.vault
            tok_a = svc.issue_run_token("run-a", g1, "agy")
            tok_b = svc.issue_run_token("run-b", g2, "dsh")
            assert tok_a != tok_b
            hdr_a = {"X-Agent-Group-Run-Token": tok_a}
            hdr_b = {"X-Agent-Group-Run-Token": tok_b}
            # Each run may only call its own scoped alias.
            assert client.post("/api/vault/http-call", headers=hdr_a,
                               json={"alias": "api-a", "operation": "ok"}).status_code == 200
            assert client.post("/api/vault/http-call", headers=hdr_b,
                               json={"alias": "api-b", "operation": "ok"}).status_code == 200
            assert client.post("/api/vault/http-call", headers=hdr_a,
                               json={"alias": "api-b", "operation": "ok"}).status_code == 403
            # Revoking run A does not affect run B.
            svc.revoke_run("run-a")
            assert client.post("/api/vault/http-call", headers=hdr_a,
                               json={"alias": "api-a", "operation": "ok"}).status_code == 403
            assert client.post("/api/vault/http-call", headers=hdr_b,
                               json={"alias": "api-b", "operation": "ok"}).status_code == 200
            # Expired token rejected immediately (simulate clock advancement).
            rec = svc.authenticate_token(tok_b)
            assert rec is not None
            rec.expires_at = time.monotonic() - 1
            assert svc.authenticate_token(tok_b) is None
            assert client.post("/api/vault/http-call", headers=hdr_b,
                               json={"alias": "api-b", "operation": "ok"}).status_code == 403


def test_audit_never_stores_raw_openai_base_url_and_no_admin_token_file(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        gid = _group(client, "审计不记URL")
        base = "https://secret-host.internal.example/v1"
        r = client.post("/api/vault/items", headers=_admin_headers(), json={
            "alias": "K1", "kind": "api_key",
            "scope": {"group_ids": [gid], "member_ids": ["agy"]},
            "meta": {"description": "k", "allowed_api_bases": [base]},
            "payload": {"value": "sk-audit-SECRET-1"},
        })
        assert r.status_code == 200
        svc = app.state.vault
        # Denied because wrong base: audit must not include raw requested URL.
        bad_url = "https://raw-bad-url.example:8443/v1"
        assert svc.resolve_openai_key("K1", gid, "agy", bad_url, run_id="r-x") == (None, "denied")
        audit = client.get("/api/vault/audit", headers=_admin_headers()).json()["audit"]
        audit_text = json.dumps(audit)
        assert "raw-bad-url" not in audit_text and "secret-host.internal" not in audit_text
        assert "endpoint_id" in audit_text
        assert "sk-audit-SECRET-1" not in audit_text

    # Default app (no explicit ADMIN token) must not write a management token file.
    settings = AppSettings(data_dir=tmp_path / "default_data", web_dir=tmp_path / "web")
    default_app = create_app(settings, adapters={})
    token_file = settings.data_dir / "vault_admin.token"
    assert not token_file.exists()
    with TestClient(default_app) as client:
        status = client.get("/api/vault/status").json()
        assert status["admin_token_file"] == ""
        # Management is locked unless configured via env/settings.
        assert client.get("/api/vault/items").status_code == 403


def test_scheduler_cancel_leaves_redacted_output(tmp_path):
    secret = "sk-cancel-SECRET-31337"

    async def handler(req: RunRequest) -> RunResult:
        return RunResult(ok=False, cancelled=True, stdout_text=f"partial {secret}",
                         stderr_text=f"err {secret}", duration_ms=1)

    app = _app(tmp_path, handler=handler)
    with TestClient(app) as client:
        gid = _group(client, "取消脱敏")
        app.state.vault.redactor.register(secret)
        try:
            store = app.state.store
            client.post(f"/api/groups/{gid}/messages", json={"content": "@agy 测试取消"})
            assert _wait_until(
                lambda: any(r.status == "cancelled" for r in store.list_runs(gid)),
                timeout=4.0,
            )
            run = next(r for r in store.list_runs(gid) if r.status == "cancelled")
            assert secret not in (run.stdout_text or "")
            assert secret not in (run.stderr_text or "")
            sys_msgs = [m for m in store.list_messages(gid) if m.msg_type == "system"]
            assert secret not in json.dumps([m.content for m in sys_msgs])
        finally:
            app.state.vault.redactor.unregister(secret)


def test_vault_capabilities_boundaries_and_claim(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        status = client.get("/api/vault/status").json()
        assert status["capabilities"]["ssh_execute"] is False
        assert status["capabilities"]["persistent_mcp_vault_call"] is False
        # No SSH execution route exists; wrong kind is rejected by HTTP proxy.
        gid = _group(client, "边界群")
        r = client.post("/api/vault/items", headers=_admin_headers(), json={
            "alias": "ssh-only", "kind": "ssh",
            "scope": {"group_ids": [gid], "member_ids": ["agy"]},
            "meta": {"description": "SSH profile"},
            "payload": {"host": "h.example", "port": 22, "username": "u", "private_key": "KEY"},
        })
        assert r.status_code == 200
        token = app.state.vault.issue_run_token("run-ssh", gid, "agy")
        r_call = client.post("/api/vault/http-call", headers={"X-Agent-Group-Run-Token": token},
                             json={"alias": "ssh-only", "operation": "exec"})
        assert r_call.status_code == 403
