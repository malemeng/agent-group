"""#2522 live bubble terminal-phase isolation + P0 agy startup-only retry safety."""
from __future__ import annotations

import asyncio
import inspect
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from agent_group.adapters import agy as agy_mod
from agent_group.adapters.agy import AgyAdapter, AgyStreamCollector
from agent_group.adapters.base import HarnessAdapter, RunRequest, RunResult
from agent_group.api import create_app
from agent_group.config import AppSettings
from agent_group.models import AdapterHealth
from agent_group.scheduler import (
    GroupScheduler,
    _NONTERMINAL_PHASE_LABELS,
    _TERMINAL_PHASE_LABELS,
    _safe_phase_label,
)

APP_JS = Path(__file__).resolve().parents[1] / "web" / "app.js"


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
        self.calls = 0

    async def probe(self) -> AdapterHealth:
        return AdapterHealth(harness="agy", available=True, detail="fake")

    async def run(self, req: RunRequest) -> RunResult:
        self.calls += 1
        out = self._handler(req, self.calls)
        if inspect.isawaitable(out):
            return await out
        return out


def _app(tmp_path, adapter: FakeAdapter):
    adapters = {name: adapter if name == "agy" else FakeAdapter(adapter._handler) for name in ("agy", "dsh", "codex", "qoder_cli")}
    settings = AppSettings(
        data_dir=tmp_path / "data",
        web_dir=tmp_path / "web",
        auto_debounce_ms=20,
        auto_max_wait_ms=100,
    )
    return create_app(settings, adapters=adapters)


def _make_group(client, name="气泡群"):
    gid = client.post("/api/groups", json={
        "name": name, "trigger_mode": "mention", "admin_member_id": "agy", "admin_mode": "proactive",
    }).json()["id"]
    return gid


def test_safe_phase_label_isolates_terminal_words_until_done():
    # Mid-run adapter progress labels must never collapse to terminal states.
    assert _safe_phase_label("思考完成（120 tokens）", done=False) == "思考中"
    assert _safe_phase_label("工具完成：read_file", done=False) == "工具调用"
    assert _safe_phase_label("工具失败：foo", done=False) == "工具调用"
    for raw in ("完成", "失败", "已取消", "超时", "done", "failed", "error:"):
        mapped = _safe_phase_label(raw, done=False)
        assert mapped not in _TERMINAL_PHASE_LABELS
        assert mapped in _NONTERMINAL_PHASE_LABELS
    # Terminal words only allowed when payload explicitly says done=True.
    assert _safe_phase_label("思考完成（120 tokens）", done=True) == "完成"
    assert _safe_phase_label("失败", done=True) == "失败"
    assert _safe_phase_label("超时", done=True) == "超时"
    assert _safe_phase_label("已取消", done=True) == "已取消"


@pytest.mark.asyncio
async def test_stream_emitter_never_emits_terminal_phase_before_done(tmp_path):
    class FakeBus:
        def __init__(self):
            self.events = []

        async def publish(self, event, data, group_id=None):
            self.events.append((event, data))

    bus = FakeBus()
    sched = GroupScheduler(
        AppSettings(data_dir=tmp_path / "d"),
        store=SimpleNamespace(get_setting=lambda k: None),
        bus=bus,
        adapters={},
        vault=None,
    )
    on_stream, emit_forced = sched._make_stream_emitter("run-bubble", "g1", "agy")
    await on_stream({"phase": "思考完成（120 tokens）", "draft_text": ""})
    await on_stream({"phase": "工具完成：read_file", "draft_text": ""})
    await on_stream({"phase": "工具失败：foo", "draft_text": ""})
    await on_stream({"phase": "失败", "draft_text": ""})
    await emit_forced("完成", draft_text="", done=True)

    stream_events = [d for ev, d in bus.events if ev == "run_stream"]
    assert stream_events
    non_done = [d for d in stream_events if d.get("done") is not True]
    done_events = [d for d in stream_events if d.get("done") is True]
    assert non_done and done_events
    assert all(d["phase"] in _NONTERMINAL_PHASE_LABELS for d in non_done)
    assert all(d.get("done") is not True for d in non_done)
    assert done_events[-1]["phase"] == "完成" and done_events[-1]["done"] is True
    # Exact regression phrases.
    assert any(d["phase"] == "思考中" for d in non_done)
    assert any(d["phase"] == "工具调用" for d in non_done)
    assert any(d["phase"] == "执行中" for d in non_done)


def test_frontend_terminal_draft_requires_strict_done_true():
    src = APP_JS.read_text(encoding="utf-8")
    assert "TERMINAL_STREAM_PHASES" not in src
    start = src.index("  function isTerminalDraftEvent(data) {")
    end = src.index("\n  }", start) + 4
    helper = src[start:end]
    upsert_start = src.index("  function upsertDraft(data) {")
    upsert_end = src.index("\n  function removeDraft(runId)", upsert_start)
    upsert_head = src[upsert_start:upsert_start + 900]
    assert "isTerminalDraftEvent(data)" in upsert_head
    program = """
const assert = require("node:assert/strict");
""" + helper + """
for (const data of [
  {phase:"完成", done:false},
  {phase:"完成"},
  {phase:"思考完成（120 tokens）"},
  {phase:"工具完成：read_file"},
  {phase:"failed"},
  {phase:"完成", done:"true"},
  {phase:"完成", done:1},
]) {
  assert.equal(isTerminalDraftEvent(data), false, JSON.stringify(data));
}
assert.equal(isTerminalDraftEvent({phase:"完成", done:true}), true);
assert.equal(isTerminalDraftEvent({done:true}), true);
console.log("ok");
"""
    res = subprocess.run(["node", "-"], input=program, text=True, encoding="utf-8", capture_output=True, timeout=20)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "ok"
    # Placeholder / minimum width guard for short draft bubbles stays present.
    assert ".draft-text-slot { min-width: 96px; min-height: 1.4em; }" in (
        APP_JS.parent / "styles.css"
    ).read_text(encoding="utf-8")


def test_agy_collector_marks_execution_after_step_or_result():
    c = AgyStreamCollector()
    c.process_event({"event": "init", "init": {"permission_mode": "readonly", "cwd": "/tmp"}})
    assert not c.execution_started
    c.process_event({"event": "step_update", "step_update": {
        "step_type": "tool", "tool_name": "read_file", "state": "ACTIVE", "step_index": 1,
    }})
    assert c.execution_started

    c2 = AgyStreamCollector()
    c2.process_event({"event": "result", "result": {"response": "done"}})
    assert c2.execution_started and c2.saw_result_event

    c3 = AgyStreamCollector()
    c3.process_event({"event": "totally_new_unknown_event", "x": 1})
    assert c3.unknown_activity


def _agy_req(tmp_path):
    return RunRequest(
        run_id="r-agy", group_id="g1", member_id="agy", prompt="你好",
        cwd=tmp_path, timeout_sec=30, access_mode="readonly",
    )


def _patch_agy_process(monkeypatch, result):
    monkeypatch.setattr(agy_mod, "discover_agy_exe", lambda: "C:/fake/agy.exe")

    async def fake_run(*args, **kwargs):
        return result

    monkeypatch.setattr(agy_mod, "run_subprocess_streaming_async", fake_run)


def test_agy_startup_eof_is_retryable_and_noise_filtered(tmp_path, monkeypatch):
    _patch_agy_process(
        monkeypatch,
        (1, "", 'Eligibility check failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": EOF\n'
              "--mode auto is not available on this system", False, False, 12),
    )
    res = asyncio.run(AgyAdapter().run(_agy_req(tmp_path)))
    assert not res.ok
    assert res.retryable_startup is True and res.retry_blocked is False
    assert res.execution_started is False
    assert "启动检查" in (res.error_summary or "")
    assert "--mode auto" not in (res.stderr_text or "")
    assert "--mode auto" not in (res.error_summary or "")


EMPTY_STARTUP_RESULT = (
    '{"event":"result","result":{"conversation_id":"","status":"ERROR","response":"",'
    '"error":"Eligibility check failed: Post \\"https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist\\": EOF",'
    '"duration_seconds":0,"num_turns":0,"usage":{"input_tokens":0,"output_tokens":0,'
    '"thinking_tokens":0,"cache_read_tokens":0,"total_tokens":0},"finished_reason":"error"}}'
)


def test_agy_empty_startup_error_result_event_is_retryable(tmp_path, monkeypatch):
    payload = json.loads(EMPTY_STARTUP_RESULT)
    c = AgyStreamCollector()
    c.process_event(payload)
    assert c.saw_result_event is True
    assert c.execution_started is False
    assert c.result_status == "ERROR"
    assert c.result_conversation_id == ""
    assert c.result_num_turns == 0
    assert c.result_usage.get("total_tokens") == 0
    kind, retryable = agy_mod._classify_agy_failure("", EMPTY_STARTUP_RESULT, c)
    assert kind == "startup_transient" and retryable is True

    _patch_agy_process(
        monkeypatch,
        (1, EMPTY_STARTUP_RESULT,
         'error: Eligibility check failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": EOF\n',
         False, False, 12),
    )
    res = asyncio.run(AgyAdapter().run(_agy_req(tmp_path)))
    assert not res.ok
    assert res.retryable_startup is True and res.retry_blocked is False
    assert res.execution_started is False
    assert "启动检查" in (res.error_summary or "")


@pytest.mark.parametrize("label,error_text,stderr_text,expected_kind", [
    ("loadCodeAssist", "Eligibility check failed: Post \\\"https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist\\\": EOF",
     'error: Eligibility check failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": EOF', "startup_transient"),
    ("userinfo", "Eligibility check failed: Get \\\"https://www.googleapis.com/oauth2/v2/userinfo\\\": EOF",
     "error: Eligibility check failed: Get oauth2/v2/userinfo: EOF", "startup_transient"),
    ("fetchUserInfo", "Eligibility check failed: Post \\\"https://daily-cloudcode-pa.googleapis.com/v1internal:fetchUserInfo\\\": EOF",
     "FetchAvailableModels failed: EOF", "startup_transient"),
    ("invalid_model_chain",
     "invalid model selection (--model \\\"gemini-helium-high\\\" --effort \\\"\\\"): model gemini-helium-high is not recognized",
     "FetchAvailableModels failed: Post \\\"https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist\\\": EOF", "startup_transient"),
])
def test_agy_all_historical_v1_empty_result_variants_are_retryable(
    tmp_path, monkeypatch, label, error_text, stderr_text, expected_kind,
):
    payload = json.loads(EMPTY_STARTUP_RESULT)
    # error_text is JSON-escaped in the parametrization above; decode if double-escaped.
    payload["result"]["error"] = error_text.replace('\\"', '"')
    line = json.dumps(payload, ensure_ascii=False)
    c = AgyStreamCollector()
    c.process_event(json.loads(line))
    kind, retryable = agy_mod._classify_agy_failure(stderr_text, line, c)
    assert kind == expected_kind and retryable is True, label
    _patch_agy_process(monkeypatch, (1, line, stderr_text, False, False, 12))
    res = asyncio.run(AgyAdapter().run(_agy_req(tmp_path)))
    assert not res.ok, label
    assert res.retryable_startup is True and res.retry_blocked is False, label
    assert res.execution_started is False, label
    assert "启动检查" in (res.error_summary or ""), label


@pytest.mark.parametrize("label,mutate", [
    ("num_turns", lambda r: r.__setitem__("num_turns", 1)),
    ("num_turns_fraction", lambda r: r.__setitem__("num_turns", 0.5)),
    ("conversation_id", lambda r: r.__setitem__("conversation_id", "conv-1")),
    ("duration_nonzero", lambda r: r.__setitem__("duration_seconds", 1)),
    ("duration_fraction", lambda r: r.__setitem__("duration_seconds", 0.5)),
    ("duration_missing", lambda r: r.pop("duration_seconds", None)),
    ("finished_reason_stop", lambda r: r.__setitem__("finished_reason", "stop")),
    ("finished_reason_missing", lambda r: r.pop("finished_reason", None)),
    ("usage_input", lambda r: r.__setitem__("usage", {**r["usage"], "input_tokens": 1, "total_tokens": 1})),
    ("usage_output", lambda r: r.__setitem__("usage", {**r["usage"], "output_tokens": 2, "total_tokens": 2})),
    ("usage_thinking", lambda r: r.__setitem__("usage", {**r["usage"], "thinking_tokens": 1})),
    ("usage_cache", lambda r: r.__setitem__("usage", {**r["usage"], "cache_read_tokens": 1})),
    ("usage_fraction", lambda r: r.__setitem__("usage", {**r["usage"], "input_tokens": 0.5, "total_tokens": 0.5})),
    ("usage_string", lambda r: r.__setitem__("usage", {**r["usage"], "input_tokens": "0"})),
    ("usage_missing", lambda r: r.pop("usage", None)),
    ("auth_401", lambda r: r.__setitem__("error", "401 Unauthorized: loadCodeAssist EOF")),
    ("auth_403", lambda r: r.__setitem__("error", "403 Forbidden: loadCodeAssist EOF")),
    ("auth_invalid_grant", lambda r: r.__setitem__("error", "Eligibility check failed: oauth2/v2/userinfo: invalid_grant")),
    ("response_text", lambda r: r.__setitem__("response", "已经生成的正文")),
    ("status_success", lambda r: r.__setitem__("status", "SUCCESS")),
])
def test_agy_empty_startup_error_negative_variants_remain_blocked(tmp_path, monkeypatch, label, mutate):
    payload = json.loads(EMPTY_STARTUP_RESULT)
    mutate(payload["result"])
    line = json.dumps(payload, ensure_ascii=False)
    _patch_agy_process(monkeypatch, (1, line, "", False, False, 10))
    res = asyncio.run(AgyAdapter().run(_agy_req(tmp_path)))
    assert not res.ok, label
    assert res.retryable_startup is False and res.retry_blocked is True, label


def test_agy_pure_invalid_model_selection_without_network_is_model_missing(tmp_path, monkeypatch):
    payload = json.loads(EMPTY_STARTUP_RESULT)
    payload["result"]["error"] = (
        'invalid model selection (--model "gemini-helium-high" --effort ""): '
        'model gemini-helium-high is not recognized'
    )
    line = json.dumps(payload, ensure_ascii=False)
    c = AgyStreamCollector()
    c.process_event(json.loads(line))
    kind, retryable = agy_mod._classify_agy_failure("", line, c)
    assert kind == "model_missing" and retryable is False
    _patch_agy_process(monkeypatch, (1, line, "--mode auto is not available on this system", False, False, 10))
    res = asyncio.run(AgyAdapter().run(_agy_req(tmp_path)))
    assert not res.ok
    assert res.retryable_startup is False and res.retry_blocked is True
    assert "模型不可用" in (res.error_summary or "")


def test_agy_oauth_userinfo_401_is_auth_not_retryable(tmp_path, monkeypatch):
    payload = json.loads(EMPTY_STARTUP_RESULT)
    payload["result"]["error"] = (
        'Eligibility check failed: Get "https://www.googleapis.com/oauth2/v2/userinfo": 401 Unauthorized'
    )
    line = json.dumps(payload, ensure_ascii=False)
    c = AgyStreamCollector()
    c.process_event(json.loads(line))
    kind, retryable = agy_mod._classify_agy_failure("", line, c)
    assert kind == "auth" and retryable is False
    _patch_agy_process(monkeypatch, (1, line, line, False, False, 10))
    res = asyncio.run(AgyAdapter().run(_agy_req(tmp_path)))
    assert not res.ok and res.auth_blocked is True
    assert res.retryable_startup is False and res.retry_blocked is True
    assert "请重新登录 agy" in (res.error_summary or "")


def test_agy_empty_startup_error_with_draft_text_stays_blocked():
    c = AgyStreamCollector()
    c.draft_text = "半截正文"
    c.process_event(json.loads(EMPTY_STARTUP_RESULT))
    assert c.execution_started is True
    kind, retryable = agy_mod._classify_agy_failure("", EMPTY_STARTUP_RESULT, c)
    assert retryable is False and kind != "startup_transient"


def test_agy_fetch_models_eof_unknown_model_is_startup_retryable(tmp_path, monkeypatch):
    _patch_agy_process(
        monkeypatch,
        (1, "",
         "FetchAvailableModels failed: EOF\n"
         'Error: model "gemini-helium-high" is not recognized\n'
         "--mode auto is not available", False, False, 10),
    )
    res = asyncio.run(AgyAdapter().run(_agy_req(tmp_path)))
    assert not res.ok and res.retryable_startup is True and res.retry_blocked is False


def test_agy_auth_failure_is_human_and_never_retried(tmp_path, monkeypatch):
    _patch_agy_process(
        monkeypatch,
        (1, "", "authentication failed or timed out\n--mode auto is not available", False, False, 9),
    )
    res = asyncio.run(AgyAdapter().run(_agy_req(tmp_path)))
    assert not res.ok
    assert res.retryable_startup is False and res.retry_blocked is True
    assert "请重新登录 agy" in (res.error_summary or "")
    assert "--mode auto" not in (res.stderr_text or "")


def test_agy_fetch_models_401_403_are_auth_not_retryable(tmp_path, monkeypatch):
    for label in ("401 Unauthorized", "403 Forbidden"):
        _patch_agy_process(
            monkeypatch,
            (1, "", f"FetchAvailableModels failed: {label}", False, False, 7),
        )
        res = asyncio.run(AgyAdapter().run(_agy_req(tmp_path)))
        assert not res.ok
        assert res.retryable_startup is False and res.retry_blocked is True, label
        assert "请重新登录 agy" in (res.error_summary or "")
        sched = GroupScheduler(
            AppSettings(data_dir=tmp_path / "d"),
            store=SimpleNamespace(get_setting=lambda k: None),
            bus=SimpleNamespace(), adapters={}, vault=None,
        )
        assert sched._is_recoverable_failure(res) is False


def test_agy_fetch_models_503_is_startup_retryable(tmp_path, monkeypatch):
    _patch_agy_process(
        monkeypatch,
        (1, "", "FetchAvailableModels failed: 503 Service Unavailable", False, False, 7),
    )
    res = asyncio.run(AgyAdapter().run(_agy_req(tmp_path)))
    assert not res.ok and res.retryable_startup is True and res.retry_blocked is False


def test_agy_noise_filter_preserves_structured_step_update_with_noise_text(tmp_path, monkeypatch):
    # A valid step_update whose JSON payload itself contains "--mode auto is not available"
    # must not be dropped as a diagnostic line.
    tool_line = json.dumps({
        "event": "step_update",
        "step_update": {
            "step_type": "tool", "tool_name": "read_file", "state": "DONE", "step_index": 1,
            "tool_info": {"name": "read_file", "note": "--mode auto is not available"},
        },
    })
    result_line = json.dumps({"event": "result", "result": {"response": "结构化事件保留成功"}})
    lines = [tool_line, "--mode auto is not available on this system", result_line]
    phases: list[str] = []

    async def on_stream(evt):
        if evt.get("phase"):
            phases.append(str(evt["phase"]))

    monkeypatch.setattr(agy_mod, "discover_agy_exe", lambda: "C:/fake/agy.exe")

    async def fake_streaming(*args, **kwargs):
        cb = kwargs.get("on_stdout_line")
        if cb:
            for ln in lines:
                await cb(ln)
        return (0, "\n".join(lines), "--mode auto is not available", False, False, 11)

    monkeypatch.setattr(agy_mod, "run_subprocess_streaming_async", fake_streaming)
    req = _agy_req(tmp_path)
    req.on_stream = on_stream
    res = asyncio.run(AgyAdapter().run(req))
    assert res.ok and "结构化事件保留成功" in res.text
    assert any("工具" in p for p in phases), phases
    assert "--mode auto" not in (res.stderr_text or "")
    assert tool_line in (res.stdout_text or "")


def test_agy_auth_with_session_not_found_is_blocked_from_session_fallback(tmp_path, monkeypatch):
    _patch_agy_process(
        monkeypatch,
        (1, "", "401 Unauthorized: session not found", False, False, 8),
    )
    req = _agy_req(tmp_path)
    req.session_id = "old-session"
    res = asyncio.run(AgyAdapter().run(req))
    assert not res.ok
    assert res.auth_blocked is True and res.retry_blocked is True
    assert res.session_invalid is False, "auth error must not masquerade as stale-session fallback"
    assert "请重新登录 agy" in (res.error_summary or "")

    # Scheduler must also refuse session-invalid fallback when the result is auth-blocked.
    adapter = FakeAdapter(lambda req, n: res)
    adapter.supports_session_resume = True
    app = _app(tmp_path / "auth_session", adapter)
    with TestClient(app) as client:
        gid = _make_group(client, "鉴权会话组合")
        client.post(f"/api/groups/{gid}/messages", json={"content": "seed"})
        seed_id = app.state.store.list_messages(gid)[-1].id
        app.state.store.advance_cursor(
            gid, "agy", last_seen_msg_id=int(seed_id), native_session_id="old-session",
            context_mode="resume", harness="agy",
        )
        client.post(f"/api/groups/{gid}/messages", json={"content": "@agy 鉴权加会话"})
        assert _wait_until(lambda: any(r.status == "failed" for r in app.state.store.list_runs(gid)), timeout=3.0)
        assert adapter.calls == 1


def test_agy_conpty_blocked_for_403_with_empty_stdout_rc_zero(tmp_path, monkeypatch):
    called = {"conpty": 0}
    monkeypatch.setattr(agy_mod, "discover_agy_exe", lambda: "C:/fake/agy.exe")
    monkeypatch.setattr(agy_mod.os, "name", "nt")

    async def fake_streaming(*args, **kwargs):
        return (0, "", "403 Forbidden", False, False, 10)

    def fake_conpty(*args, **kwargs):
        called["conpty"] += 1
        raise AssertionError("ConPTY fallback must not run for 403 even with rc=0/empty stdout")

    monkeypatch.setattr(agy_mod, "run_subprocess_streaming_async", fake_streaming)
    monkeypatch.setattr(agy_mod, "run_conpty", fake_conpty)
    res = asyncio.run(AgyAdapter().run(_agy_req(tmp_path)))
    assert called["conpty"] == 0
    assert not res.ok
    assert res.auth_blocked is True and res.retry_blocked is True
    assert "请重新登录 agy" in (res.error_summary or "")


def test_agy_conpty_fallback_blocked_after_execution_started(tmp_path, monkeypatch):
    step_line = json.dumps({"event": "step_update", "step_update": {
        "step_type": "tool", "tool_name": "read_file", "state": "ACTIVE", "step_index": 1,
    }})
    called = {"conpty": 0}

    monkeypatch.setattr(agy_mod, "discover_agy_exe", lambda: "C:/fake/agy.exe")
    monkeypatch.setattr(agy_mod.os, "name", "nt")

    async def fake_streaming(*args, **kwargs):
        cb = kwargs.get("on_stdout_line")
        if cb:
            await cb(step_line)
        # Simulate truncated/empty collected stdout after execution started.
        return (0, "", "", False, False, 12)

    def fake_conpty(*args, **kwargs):
        called["conpty"] += 1
        raise AssertionError("ConPTY fallback must be blocked after execution started")

    monkeypatch.setattr(agy_mod, "run_subprocess_streaming_async", fake_streaming)
    monkeypatch.setattr(agy_mod, "run_conpty", fake_conpty)
    res = asyncio.run(AgyAdapter().run(_agy_req(tmp_path)))
    assert called["conpty"] == 0
    assert not res.ok
    assert res.execution_started is True
    assert res.retryable_startup is False and res.retry_blocked is True


def test_session_invalid_fallback_blocked_after_tool_execution(tmp_path):
    seen_sessions: list[str | None] = []

    def handler(req, n):
        seen_sessions.append(req.session_id)
        return RunResult(
            ok=False, session_invalid=True, execution_started=True, retry_blocked=True,
            error_summary="session not found after tool execution",
            stderr_text="conversation not found",
        )

    adapter = FakeAdapter(handler)
    adapter.supports_session_resume = True
    app = _app(tmp_path / "session_bypass", adapter)
    with TestClient(app) as client:
        gid = _make_group(client, "会话旁路")
        client.post(f"/api/groups/{gid}/messages", json={"content": "seed"})
        seed_msgs = app.state.store.list_messages(gid)
        seed_id = seed_msgs[-1].id
        app.state.store.advance_cursor(
            gid, "agy", last_seen_msg_id=int(seed_id), native_session_id="old-session",
            context_mode="resume", harness="agy",
        )
        client.post(f"/api/groups/{gid}/messages", json={"content": "@agy 工具后会话失效"})
        assert _wait_until(lambda: any(r.status == "failed" for r in app.state.store.list_runs(gid)), timeout=3.0)
        assert adapter.calls == 1, "session-invalid fallback must not replay after execution started"
        assert seen_sessions == ["old-session"], f"resume path must be active for this regression: {seen_sessions}"


def test_agy_real_model_missing_is_not_retried(tmp_path, monkeypatch):
    _patch_agy_process(
        monkeypatch,
        (1, "", 'model "does-not-exist" is not recognized', False, False, 8),
    )
    res = asyncio.run(AgyAdapter().run(_agy_req(tmp_path)))
    assert not res.ok
    assert res.retryable_startup is False and res.retry_blocked is True
    assert "模型不可用" in (res.error_summary or "")


def test_agy_tool_executed_then_network_failure_is_never_retried(tmp_path, monkeypatch):
    stdout = "\n".join([
        json.dumps({"event": "step_update", "step_update": {
            "step_type": "tool", "tool_name": "read_file", "state": "DONE", "step_index": 1,
        }}),
        json.dumps({"event": "step_update", "step_update": {
            "step_type": "agent_response", "text_delta": "已经执行工具", "step_index": 2,
        }}),
    ])
    _patch_agy_process(monkeypatch, (1, stdout, "network error: connection reset EOF", False, False, 15))
    res = asyncio.run(AgyAdapter().run(_agy_req(tmp_path)))
    assert not res.ok
    assert res.execution_started is True
    assert res.retryable_startup is False and res.retry_blocked is True
    sched = GroupScheduler(
        AppSettings(data_dir=tmp_path / "d"),
        store=SimpleNamespace(get_setting=lambda k: None),
        bus=SimpleNamespace(), adapters={}, vault=None,
    )
    assert sched._is_recoverable_failure(res) is False


def test_scheduler_retries_startup_eof_but_not_auth_or_post_tool_failure(tmp_path):
    # 1) Startup transient failure retries once and succeeds.
    outcomes = [
        RunResult(ok=False, retryable_startup=True, execution_started=False,
                  error_summary="agy 启动检查/模型列表获取瞬时失败：loadCodeAssist EOF"),
        RunResult(ok=True, text="重试成功"),
    ]

    async def startup_handler(req, n):
        return outcomes[min(n - 1, len(outcomes) - 1)]

    adapter1 = FakeAdapter(startup_handler)
    app1 = _app(tmp_path / "startup", adapter1)
    with TestClient(app1) as client:
        gid = _make_group(client, "启动重试")
        client.post(f"/api/groups/{gid}/messages", json={"content": "@agy 启动检查一下"})
        assert _wait_until(lambda: any(m.sender_id == "agy" and m.content == "重试成功"
                                       for m in app1.state.store.list_messages(gid)), timeout=4.0)
        assert adapter1.calls == 2

    # 2) Auth failure is not retried.
    adapter2 = FakeAdapter(lambda req, n: RunResult(
        ok=False, retry_blocked=True, execution_started=False,
        error_summary="agy 登录/鉴权失败：请重新登录 agy 后重试（不会自动重试）",
    ))
    app2 = _app(tmp_path / "auth", adapter2)
    with TestClient(app2) as client:
        gid = _make_group(client, "鉴权失败")
        client.post(f"/api/groups/{gid}/messages", json={"content": "@agy 检查认证"})
        assert _wait_until(lambda: any(r.status == "failed" for r in app2.state.store.list_runs(gid)), timeout=3.0)
        assert adapter2.calls == 1
        err = [m for m in app2.state.store.list_messages(gid) if m.msg_type == "error"]
        assert err and "请重新登录 agy" in err[-1].content

    # 3) Network error after tool execution is not replayed.
    adapter3 = FakeAdapter(lambda req, n: RunResult(
        ok=False, retry_blocked=True, execution_started=True,
        stderr_text="network error: connection reset EOF",
        error_summary="network error: connection reset EOF",
    ))
    app3 = _app(tmp_path / "post_tool", adapter3)
    with TestClient(app3) as client:
        gid = _make_group(client, "工具后断网")
        client.post(f"/api/groups/{gid}/messages", json={"content": "@agy 执行工具后断网"})
        assert _wait_until(lambda: any(r.status == "failed" for r in app3.state.store.list_runs(gid)), timeout=3.0)
        assert adapter3.calls == 1
