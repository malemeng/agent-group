"""Antigravity (agy.exe) adapter with access modes and ConPTY fallback on Windows."""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from ..config import discover_agy_exe
from ..models import AdapterHealth
from .base import (
    HarnessAdapter,
    RunRequest,
    RunResult,
    build_child_env,
    cap_prompt_for_windows_argv,
    emit_stream,
    run_subprocess_async,
    run_subprocess_streaming_async,
    snapshot_trace,
    summarize_cli_error,
    truncate_trace_detail,
    upsert_trace_step,
)
from .models_catalog import list_agy_models
from .pty_helper import run_conpty
from .security import assert_args_for_access_mode

_SESSION_INVALID_PATTERNS: tuple[str, ...] = (
    "conversation not found",
    "no such conversation",
    "unknown conversation",
    "invalid conversation",
    "conversation does not exist",
    "session not found",
    "no such session",
    "unknown session",
    "invalid session",
)


_AGY_MODE_AUTO_NOISE_RE = re.compile(
    r"(?:--mode\s+auto|mode\s+auto).{0,100}(?:not available|unavailable|not supported|disabled|fallback|falling back)"
    r"|(?:not available|unavailable|not supported|disabled|fallback|falling back).{0,100}(?:--mode\s+auto|mode\s+auto)",
    re.IGNORECASE,
)
_AGY_AUTH_FAIL_RE = re.compile(
    r"authentication failed|failed to authenticate|not authenticated|"
    r"\bunauthorized\b|\bforbidden\b|\b(?:401|403)\b|"
    r"permission\s+denied|access\s+denied|"
    r"auth(?:entication)?\s+(?:failed|expired|required|error|timed out)|"
    r"please\s+(?:login|log in|re-?login|authenticate)|re-?login|invalid_grant|"
    r"oauth\s*(?:token)?\s*(?:expired|invalid|failed)|登录.{0,12}(?:失效|过期)|重新登录",
    re.IGNORECASE,
)
_AGY_STARTUP_HINT_RE = re.compile(
    r"eligibility check failed|loadcodeassist|fetchavailablemodels|fetch available models",
    re.IGNORECASE,
)
_AGY_TRANSIENT_NET_RE = re.compile(
    r"\bEOF\b|tls handshake timeout|tls timeout|timed?\s*out|timeout|"
    r"connection\s+(?:reset|refused|closed|aborted|error)|"
    r"network\s+(?:error|unreachable|is unreachable)|temporarily unavailable|"
    r"service unavailable|bad gateway|gateway timeout|too many requests|"
    r"\b(?:429|500|502|503|504)\b",
    re.IGNORECASE,
)
_AGY_UNKNOWN_MODEL_RE = re.compile(
    r"model[^\n]{0,160}(?:is not recognized|not recognized|not found|does not exist|unavailable)"
    r"|unknown model|model not found|is not recognized",
    re.IGNORECASE,
)


def _is_agy_noise_line(line: str) -> bool:
    return bool(_AGY_MODE_AUTO_NOISE_RE.search(line or ""))


def _filter_agy_noise(text: str) -> str:
    """Drop only standalone diagnostic lines; never strip structured JSON events."""
    lines: list[str] = []
    for ln in (text or "").splitlines():
        s = ln.strip()
        if s.startswith("{") or s.startswith("["):
            lines.append(ln)
            continue
        if _is_agy_noise_line(ln):
            continue
        lines.append(ln)
    return "\n".join(lines).strip()


def _agy_strict_zero(value: Any) -> bool:
    """True only for numeric zero (reject bool/None/non-numeric and nonzero fractions)."""
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float)):
        return value == 0
    return False


def _agy_usage_all_zero(usage: Any) -> bool:
    if not isinstance(usage, dict) or not usage:
        return False
    # Required zero-work counters must be present and strictly zero.
    for snake, camel in (
        ("input_tokens", "inputTokens"),
        ("output_tokens", "outputTokens"),
        ("total_tokens", "totalTokens"),
    ):
        val = usage.get(snake) if snake in usage else usage.get(camel)
        if not _agy_strict_zero(val):
            return False
    return all(_agy_strict_zero(val) for val in usage.values())


def _agy_result_is_empty_error(collector: "AgyStreamCollector") -> bool:
    """Structural check only: zero-work ERROR result with no execution/response evidence.

    Network/auth/startup classification is intentionally separate in _classify_agy_failure so
    the merged stderr + stdout text decides whether this empty result is retryable.
    """
    return bool(
        collector.saw_result_event
        and collector.result_status == "ERROR"
        and not collector.result_conversation_id
        and _agy_strict_zero(collector.result_num_turns)
        and _agy_usage_all_zero(collector.result_usage)
        and _agy_strict_zero(collector.result_duration_seconds)
        and str(collector.result_finished_reason or "").strip().lower() == "error"
        and not collector.response_text
        and not collector.draft_text.strip()
        and not collector.denied_actions
        and not collector.unknown_activity
    )


def _classify_agy_failure(
    stderr_clean: str,
    stdout_s: str,
    collector: "AgyStreamCollector",
) -> tuple[str, bool]:
    """Return (kind, retryable_startup). Only pre-execution startup network errors retry."""
    combined = f"{stderr_clean}\n{stdout_s}\n{collector.result_error or ''}"
    if _AGY_AUTH_FAIL_RE.search(combined):
        return "auth", False
    execution_started = bool(
        collector.execution_started
        or collector.response_text
        or collector.draft_text.strip()
        or collector.denied_actions
        or collector.unknown_activity
        or (stdout_s.strip() and not collector.saw_stream_event)
    )
    if execution_started:
        return "other", False
    startup_hint = bool(_AGY_STARTUP_HINT_RE.search(combined))
    # Require explicit transient network evidence; bare "FetchAvailableModels failed"
    # (including 401/403 already excluded above) is not enough to replay.
    if startup_hint and _AGY_TRANSIENT_NET_RE.search(combined):
        if collector.saw_result_event:
            # agy wraps pre-execution loadCodeAssist/FetchAvailableModels EOF inside a
            # zero-work ERROR result event. Only that exact empty shape may retry; the
            # startup/network evidence must come from merged stderr + stdout.
            return ("startup_transient", True) if _agy_result_is_empty_error(collector) else ("other", False)
        return "startup_transient", True
    if _AGY_UNKNOWN_MODEL_RE.search(combined):
        return "model_missing", False
    return "other", False


def _format_agy_failure_summary(base_summary: str | None, kind: str, detail_fallback: str = "") -> str:
    detail = (base_summary or detail_fallback or "").strip()
    if kind == "auth":
        return "agy 登录/鉴权失败：请重新登录 agy 后重试（不会自动重试）"
    if kind == "startup_transient":
        return f"agy 启动检查/模型列表获取瞬时失败（代理或网络抖动，可自动重试）：{detail or '网络 EOF/超时'}"[:320]
    if kind == "model_missing":
        return f"agy 模型不可用（请检查模型配置，不会自动重试）：{detail or '模型不存在'}"[:320]
    return detail


_AGY_PARAM_PRIORITY_KEYS: tuple[str, ...] = (
    "CommandLine",
    "AbsolutePath",
    "Path",
    "TargetFile",
    "DirectoryPath",
    "SearchPath",
    "Query",
    "Url",
    "command",
    "path",
    "file_path",
    "query",
    "url",
)


def _format_agy_tool_detail(tool_info: dict[str, Any], su: dict[str, Any]) -> str:
    params = tool_info.get("parameters")
    detail = ""
    if isinstance(params, dict) and params:
        for key in _AGY_PARAM_PRIORITY_KEYS:
            val = params.get(key)
            if val is not None and str(val).strip():
                detail = str(val).strip()
                break
        if not detail:
            detail = truncate_trace_detail(params)
    elif params:
        detail = truncate_trace_detail(params)

    err = su.get("error") or tool_info.get("error")
    if err:
        err_s = truncate_trace_detail(err)
        detail = f"{detail} | 错误: {err_s}" if detail else err_s
    return truncate_trace_detail(detail)


def _format_denied_actions(denied: Any) -> tuple[list[str], str]:
    items: list[str] = []
    if isinstance(denied, list):
        for entry in denied:
            if isinstance(entry, str) and entry.strip():
                items.append(entry.strip())
            elif isinstance(entry, dict):
                name = entry.get("action") or entry.get("tool_name") or entry.get("tool") or entry.get("name") or ""
                reason = entry.get("reason") or entry.get("message") or entry.get("description") or entry.get("detail") or ""
                target = entry.get("command") or entry.get("path") or entry.get("target") or ""
                parts = [str(p).strip() for p in (name, target) if p and str(p).strip()]
                head = ": ".join(parts)
                if reason:
                    items.append(f"{head} ({reason})" if head else str(reason).strip())
                elif head:
                    items.append(head)
                else:
                    items.append(truncate_trace_detail(entry, 120))
    elif isinstance(denied, str) and denied.strip():
        items.append(denied.strip())
    elif denied:
        items.append(truncate_trace_detail(denied, 160))
    return items, truncate_trace_detail("；".join(items))


def _map_agy_state(state_raw: Any) -> str:
    st = str(state_raw or "").strip().upper()
    if st in ("ACTIVE", "RUNNING", "PENDING", "IN_PROGRESS", "STARTED"):
        return "running"
    if st in ("ERROR", "FAILED", "DENIED", "CANCELLED", "CANCELED"):
        return "error"
    return "done"


class AgyStreamCollector:
    """Parses agy --output-format stream-json NDJSON events (with legacy JSON fallback)."""

    def __init__(self) -> None:
        self.trace: list[dict[str, Any]] = []
        self.conversation_id: str | None = None
        self.response_text: str = ""
        self.draft_text: str = ""
        self.input_tokens: int | None = None
        self.output_tokens: int | None = None
        self.cache_read_tokens: int | None = None
        self._step_cache_read_tokens: int = 0
        self._saw_step_cache_read: bool = False
        self.denied_actions: list[str] = []
        self.result_error: str | None = None
        self.saw_stream_event: bool = False
        self.saw_result_event: bool = False
        self.saw_init_event: bool = False
        self.result_status: str = ""
        self.result_conversation_id: str = ""
        self.result_num_turns: Any = None
        self.result_usage: dict[str, Any] = {}
        self.result_duration_seconds: Any = None
        self.result_finished_reason: str = ""
        # Once any step/tool/text/result/unknown activity appears, replay is forbidden.
        self.execution_started: bool = False
        self.unknown_activity: bool = False
        self._last_text_step: int | None = None
        self._text_chunks: list[str] = []
        self._step_seq = 0

    def _apply_usage(self, usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        in_t = usage.get("input_tokens") if usage.get("input_tokens") is not None else usage.get("inputTokens")
        out_t = usage.get("output_tokens") if usage.get("output_tokens") is not None else usage.get("outputTokens")
        cr_t = (
            usage.get("cache_read_tokens")
            if usage.get("cache_read_tokens") is not None
            else usage.get("cacheReadTokens")
            if usage.get("cacheReadTokens") is not None
            else usage.get("cache_read_input_tokens")
        )
        if in_t is not None:
            self.input_tokens = int(in_t)
        if out_t is not None:
            self.output_tokens = int(out_t)
        if cr_t is not None:
            self.cache_read_tokens = int(cr_t)

    def effective_cache_read_tokens(self) -> int | None:
        if self.cache_read_tokens is not None:
            return self.cache_read_tokens
        if self._saw_step_cache_read:
            return self._step_cache_read_tokens
        return None

    def _record_denied_actions(self, denied_raw: Any) -> str | None:
        items, summary = _format_denied_actions(denied_raw)
        if not items:
            return None
        self.denied_actions = items
        upsert_trace_step(
            self.trace,
            step_id="agy-denied-actions",
            kind="error",
            title="权限被拒",
            detail=summary,
            status="error",
        )
        return summary

    def process_event(self, obj: dict[str, Any]) -> tuple[str | None, str]:
        """Process one parsed JSON object. Returns (phase_label, text_delta)."""
        event_type = str(obj.get("event") or "").strip().lower()

        if event_type == "init":
            self.saw_stream_event = True
            self.saw_init_event = True
            init = obj.get("init") if isinstance(obj.get("init"), dict) else {}
            cid = obj.get("conversation_id") or init.get("conversation_id")
            if cid:
                self.conversation_id = str(cid)
            perm_mode = str(init.get("permission_mode") or obj.get("permission_mode") or "default").strip()
            cwd = str(init.get("cwd") or "").strip()
            phase = f"已初始化（{perm_mode}）"
            upsert_trace_step(
                self.trace,
                step_id="agy-init",
                kind="status",
                title=phase,
                detail=cwd,
                status="done",
            )
            return phase, ""

        if event_type == "step_update":
            self.saw_stream_event = True
            self.execution_started = True
            su = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else obj
            cid = su.get("conversation_id")
            if cid:
                self.conversation_id = str(cid)
            step_idx = su.get("step_index")
            if step_idx is None:
                self._step_seq += 1
                step_key = f"seq-{self._step_seq}"
            else:
                step_key = str(step_idx)
            step_id = f"agy-step-{step_key}"
            step_type = str(su.get("step_type") or "").strip().lower()
            status = _map_agy_state(su.get("state"))
            dur_sec = su.get("duration_seconds")
            dur_ms = int(round(float(dur_sec) * 1000)) if dur_sec is not None else None

            if step_type == "tool":
                tool_info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                tool_name = str(su.get("tool_name") or tool_info.get("name") or "tool").strip() or "tool"
                detail = _format_agy_tool_detail(tool_info, su)
                upsert_trace_step(
                    self.trace,
                    step_id=step_id,
                    kind="tool",
                    title=tool_name,
                    detail=detail,
                    status=status,
                    duration_ms=dur_ms,
                )
                if status == "error":
                    return f"工具失败：{tool_name}", ""
                if status == "done":
                    return f"工具完成：{tool_name}", ""
                return f"执行工具：{tool_name}…", ""

            if step_type == "agent_response":
                usage = su.get("usage") if isinstance(su.get("usage"), dict) else {}
                think_tok = usage.get("thinking_tokens") if usage.get("thinking_tokens") is not None else usage.get("thinkingTokens")
                in_tok = usage.get("input_tokens") if usage.get("input_tokens") is not None else usage.get("inputTokens")
                out_tok = usage.get("output_tokens") if usage.get("output_tokens") is not None else usage.get("outputTokens")
                cr_tok = (
                    usage.get("cache_read_tokens")
                    if usage.get("cache_read_tokens") is not None
                    else usage.get("cacheReadTokens")
                    if usage.get("cacheReadTokens") is not None
                    else usage.get("cache_read_input_tokens")
                )
                if cr_tok is not None:
                    self._step_cache_read_tokens += int(cr_tok)
                    self._saw_step_cache_read = True
                delta = str(su.get("text_delta") or "")
                if delta:
                    if self._last_text_step is not None and step_idx is not None and step_idx != self._last_text_step:
                        if self._text_chunks and not self._text_chunks[-1].endswith("\n"):
                            self._text_chunks.append("\n")
                    if step_idx is not None:
                        self._last_text_step = int(step_idx)
                    self._text_chunks.append(delta)
                    self.draft_text = "".join(self._text_chunks)
                if think_tok is not None and int(think_tok or 0) > 0:
                    parts = [f"thinking={int(think_tok)}"]
                    if in_tok is not None:
                        parts.append(f"in={int(in_tok)}")
                    if out_tok is not None:
                        parts.append(f"out={int(out_tok)}")
                    upsert_trace_step(
                        self.trace,
                        step_id=step_id,
                        kind="thinking",
                        title="思考",
                        detail=", ".join(parts),
                        status=status,
                        duration_ms=dur_ms,
                    )
                    if not delta:
                        return f"思考完成（{int(think_tok)} tokens）" if status == "done" else "思考中…", ""
                if delta:
                    return "生成中…", delta
                return ("思考与生成中…" if status == "running" else None), ""

            if step_type in ("thinking", "reasoning"):
                txt = su.get("text_delta") or su.get("text") or su.get("thinking") or ""
                upsert_trace_step(
                    self.trace,
                    step_id=step_id,
                    kind="thinking",
                    title="思考",
                    detail=str(txt),
                    status=status,
                    duration_ms=dur_ms,
                )
                return "思考中…", ""

            if step_type == "error":
                upsert_trace_step(
                    self.trace,
                    step_id=step_id,
                    kind="error",
                    title="执行错误",
                    detail=truncate_trace_detail(su.get("error") or su.get("message") or su),
                    status="error",
                    duration_ms=dur_ms,
                )
                return "执行错误", ""

            return None, ""

        if event_type == "result":
            self.saw_stream_event = True
            self.saw_result_event = True
            res = obj.get("result") if isinstance(obj.get("result"), dict) else obj
            cid = res.get("conversation_id") or res.get("conversationId") or obj.get("conversation_id")
            self.result_conversation_id = str(cid) if cid else ""
            if cid:
                self.conversation_id = str(cid)
            res_status = str(res.get("status") or "").strip().upper()
            self.result_status = res_status
            raw_turns = res.get("num_turns") if "num_turns" in res else obj.get("num_turns")
            self.result_num_turns = raw_turns
            raw_usage = res.get("usage") if "usage" in res else obj.get("usage")
            self.result_usage = dict(raw_usage) if isinstance(raw_usage, dict) else {}
            raw_duration = res.get("duration_seconds") if "duration_seconds" in res else obj.get("duration_seconds")
            self.result_duration_seconds = raw_duration
            raw_finished = res.get("finished_reason") if "finished_reason" in res else obj.get("finished_reason")
            self.result_finished_reason = str(raw_finished or "").strip()
            resp = (
                res.get("response")
                if res.get("response") is not None
                else res.get("result")
                if res.get("result") is not None
                else res.get("text")
            )
            if isinstance(resp, dict):
                resp = resp.get("text") or resp.get("content") or ""
            if resp is not None:
                self.response_text = str(resp).strip()
            self._apply_usage(res.get("usage"))

            denied_raw = res.get("denied_actions") if "denied_actions" in res else obj.get("denied_actions")
            denied_summary = self._record_denied_actions(denied_raw) if denied_raw else None

            res_err = res.get("error") or obj.get("error")
            if res_err:
                self.result_error = truncate_trace_detail(res_err)
                upsert_trace_step(
                    self.trace,
                    step_id="agy-result-error",
                    kind="error",
                    title="执行错误",
                    detail=self.result_error,
                    status="error",
                )
            elif res_status in ("ERROR", "FAILED", "DENIED") and not self.response_text and not denied_summary:
                self.result_error = f"agy 状态异常: {res_status}"
                upsert_trace_step(
                    self.trace,
                    step_id="agy-result-error",
                    kind="error",
                    title="执行失败",
                    detail=self.result_error,
                    status="error",
                )

            if not _agy_result_is_empty_error(self):
                self.execution_started = True

            if not self.response_text and denied_summary:
                return f"权限被拒：{denied_summary[:40]}", ""
            return "整理回复…", ""

        # Legacy single-JSON fallback (no "event" wrapper)
        if any(k in obj for k in ("response", "result", "text", "output", "message", "conversation_id", "conversationId", "session_id", "denied_actions")):
            self.execution_started = True
            reply = (
                obj.get("result")
                or obj.get("response")
                or obj.get("text")
                or obj.get("output")
                or obj.get("message")
                or ""
            )
            if isinstance(reply, dict):
                reply = reply.get("text") or reply.get("content") or ""
            sid = obj.get("conversation_id") or obj.get("conversationId") or obj.get("session_id")
            if sid:
                self.conversation_id = str(sid)
            if reply:
                self.response_text = str(reply).strip()
            self._apply_usage(obj.get("usage"))
            if obj.get("denied_actions"):
                self._record_denied_actions(obj.get("denied_actions"))
            if obj.get("error"):
                self.result_error = truncate_trace_detail(obj.get("error"))
                upsert_trace_step(
                    self.trace,
                    step_id="agy-result-error",
                    kind="error",
                    title="执行错误",
                    detail=self.result_error,
                    status="error",
                )
            return None, ""

        # Unknown event/status: fail-closed for retry safety.
        self.unknown_activity = True
        return None, ""

    def build_error_summary(self) -> str | None:
        if self.denied_actions:
            return f"agy 权限被拒：{'；'.join(self.denied_actions)}"[:320]
        if self.result_error:
            return f"agy 返回错误：{self.result_error}"[:320]
        return None


def parse_agy_stream_json(raw: str) -> dict[str, Any]:
    """Parse agy stream-json NDJSON output with legacy single-JSON fallback."""
    collector = AgyStreamCollector()
    text = raw.strip()
    if not text:
        return {
            "reply": "",
            "session_id": None,
            "input_tokens": None,
            "output_tokens": None,
            "cache_read_tokens": None,
            "trace": [],
            "denied_actions": [],
            "error_summary": None,
        }

    parsed_any = False
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("{") or not s.endswith("}"):
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            parsed_any = True
            collector.process_event(obj)

    if not parsed_any:
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                parsed_any = True
                collector.process_event(obj)
        except json.JSONDecodeError:
            pass

    reply = collector.response_text or collector.draft_text.strip()
    if not reply and not parsed_any:
        reply = text

    return {
        "reply": reply,
        "session_id": collector.conversation_id,
        "input_tokens": collector.input_tokens,
        "output_tokens": collector.output_tokens,
        "cache_read_tokens": collector.effective_cache_read_tokens(),
        "trace": snapshot_trace(collector.trace),
        "denied_actions": list(collector.denied_actions),
        "error_summary": collector.build_error_summary() if not reply else None,
    }


def _extract_agy_json(raw: str) -> tuple[str, str | None, int | None, int | None]:
    """Legacy wrapper returning (reply, session_id, input_tokens, output_tokens)."""
    parsed = parse_agy_stream_json(raw)
    return parsed["reply"], parsed["session_id"], parsed["input_tokens"], parsed["output_tokens"]


class AgyAdapter(HarnessAdapter):
    harness = "agy"
    supports_native_images = False
    supports_session_resume = True

    async def probe(self) -> AdapterHealth:
        exe = discover_agy_exe()
        if not exe:
            return AdapterHealth(
                harness=self.harness,
                available=False,
                detail="未检测到 agy.exe，请确认 Antigravity CLI 已安装并在 PATH 中。",
            )
        version = None
        try:
            rc, out, err, *_ = await run_subprocess_async([exe, "--version"], cwd=".", timeout_sec=10)
            version = (out or err).strip().splitlines()[0][:80] if (out or err).strip() else None
        except Exception:
            pass
        models = await asyncio.to_thread(list_agy_models)
        return AdapterHealth(
            harness=self.harness,
            available=True,
            binary_path=exe,
            version=version,
            mode="cli_worker",
            detail="支持按群权限切换 --mode（plan --sandbox / accept-edits / auto --dangerously-skip-permissions），空输出时自动回退 ConPTY。",
            models=models,
        )

    def _build_argv(self, exe: str, req: RunRequest) -> list[str]:
        mode = (req.access_mode or "readonly").strip().lower()
        if mode == "full_access":
            mode_flags = ["--mode", "auto", "--dangerously-skip-permissions"]
        elif mode == "workspace_write":
            mode_flags = ["--mode", "accept-edits"]
        else:
            mode_flags = ["--mode", "plan", "--sandbox"]

        # Critical verified Windows syntax: attach prompt with --print=<prompt>
        def _make(prompt_arg: str) -> list[str]:
            cmd = [
                exe,
                f"--print={prompt_arg}",
                *mode_flags,
                "--output-format",
                "stream-json",
                "--print-timeout",
                f"{req.timeout_sec}s",
            ]
            if req.workspace_path and Path(req.workspace_path).is_dir():
                cmd.extend(["--add-dir", req.workspace_path])
            if req.session_id:
                cmd.extend(["--conversation", req.session_id])
            if req.model:
                cmd.extend(["--model", req.model])
            return cmd

        safe_prompt = cap_prompt_for_windows_argv(req.prompt, _make, budget_report=req.budget_report)
        argv = _make(safe_prompt)
        assert_args_for_access_mode(argv, req.access_mode)
        if req.on_argv_built:
            req.on_argv_built()
        return argv

    async def run(self, req: RunRequest) -> RunResult:
        exe = discover_agy_exe()
        if not exe:
            return RunResult(ok=False, error_summary="未找到 agy.exe")

        argv = self._build_argv(exe, req)
        t0 = time.monotonic()
        collector = AgyStreamCollector()

        async def _on_stdout_line(line: str) -> None:
            s = line.strip()
            if not s:
                return
            # Parse structured JSON first: a legitimate event payload may itself contain
            # diagnostic-looking text such as "--mode auto is not available".
            if s.startswith("{"):
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    if _is_agy_noise_line(s):
                        return
                    collector.unknown_activity = True
                    return
                if not isinstance(obj, dict):
                    if _is_agy_noise_line(s):
                        return
                    collector.unknown_activity = True
                    return
                phase, delta = collector.process_event(obj)
                if phase or delta:
                    await emit_stream(
                        req.on_stream,
                        {
                            "phase": phase or "思考与生成中…",
                            "text_delta": delta,
                            "draft_text": collector.draft_text,
                            "trace": snapshot_trace(collector.trace),
                        },
                    )
                return
            if _is_agy_noise_line(s):
                return
            collector.unknown_activity = True

        await emit_stream(req.on_stream, {"phase": "思考与生成中…", "text_delta": "", "draft_text": ""})
        timeout_meta: dict[str, Any] = {}
        rc, stdout_s, stderr_s, timed_out, cancelled, duration_ms = await run_subprocess_streaming_async(
            argv,
            cwd=str(req.cwd),
            timeout_sec=req.timeout_sec,
            on_pid=req.on_pid,
            cancel_event=req.cancel_event,
            env=build_child_env(getattr(req, "extra_env", None)),
            on_stdout_line=_on_stdout_line,
            timeout_meta=timeout_meta,
        )
        live_trace = snapshot_trace(collector.trace)
        stdout_s = _filter_agy_noise(stdout_s)
        stderr_s = _filter_agy_noise(stderr_s)
        # If the subprocess output was collected without line callbacks (or via ConPTY),
        # replay structured NDJSON lines through the collector so result/step guards apply.
        if not collector.saw_stream_event and stdout_s.strip():
            for raw_line in stdout_s.splitlines():
                s = raw_line.strip()
                if not s.startswith("{"):
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("event"):
                    collector.process_event(obj)
            if collector.saw_stream_event:
                live_trace = snapshot_trace(collector.trace)
        if cancelled:
            return RunResult(
                ok=False, cancelled=True, stdout_text=stdout_s, stderr_text=stderr_s,
                duration_ms=duration_ms, error_summary="任务已取消", trace=live_trace,
                retry_blocked=True, execution_started=bool(collector.execution_started),
            )
        if timed_out:
            why = "空闲无输出超时" if timeout_meta.get("reason") == "idle" else "执行超时"
            return RunResult(
                ok=False, timed_out=True, stdout_text=stdout_s, stderr_text=stderr_s,
                duration_ms=duration_ms, error_summary=f"{why}（>{req.timeout_sec}s）", trace=live_trace,
                retry_blocked=True, execution_started=bool(collector.execution_started),
            )

        # Windows ConPTY fallback only when direct stdout AND stderr explain nothing (never on denied_actions / permission errors)
        pre_conpty_kind, _ = _classify_agy_failure(stderr_s, stdout_s, collector)
        auth_explicit = bool(_AGY_AUTH_FAIL_RE.search(stderr_s or ""))
        err_low = (stderr_s or "").lower()
        has_explicit_err = (
            bool(collector.denied_actions)
            or bool(collector.result_error)
            or auth_explicit
            or pre_conpty_kind != "other"
            or bool(stderr_s.strip())
            or any(k in err_low for k in ("no output produced", "permission", "auto-denied", "denied", "error:"))
        )
        used_conpty = False
        if (
            os.name == "nt"
            and not stdout_s.strip()
            and not has_explicit_err
            and (rc in (0, None))
            and not collector.execution_started
            and not collector.unknown_activity
        ):
            used_conpty = True
            await emit_stream(req.on_stream, {"phase": "回退终端模式生成中…", "text_delta": "", "draft_text": "", "trace": live_trace})
            cancel_flag = threading.Event()
            watcher_task = None
            if req.cancel_event is not None:
                async def _watch_cancel() -> None:
                    await req.cancel_event.wait()
                    cancel_flag.set()
                watcher_task = asyncio.create_task(_watch_cancel())
            try:
                pty_rc, pty_out, pty_to, pty_cancel = await asyncio.to_thread(
                    run_conpty,
                    argv,
                    str(req.cwd),
                    float(req.timeout_sec),
                    cancel_event=cancel_flag,
                    on_pid=req.on_pid,
                    env=build_child_env(getattr(req, "extra_env", None)),
                )
            finally:
                if watcher_task and not watcher_task.done():
                    watcher_task.cancel()
            duration_ms = int((time.monotonic() - t0) * 1000)
            if pty_cancel:
                return RunResult(
                    ok=False, cancelled=True, stdout_text=pty_out, duration_ms=duration_ms,
                    error_summary="任务已取消", trace=live_trace, retry_blocked=True,
                )
            if pty_to:
                return RunResult(
                    ok=False, timed_out=True, stdout_text=pty_out, duration_ms=duration_ms,
                    error_summary=f"ConPTY 超时（>{req.timeout_sec}s）", trace=live_trace,
                    retry_blocked=True,
                )
            rc = pty_rc if pty_rc is not None else rc
            stdout_s = _filter_agy_noise(pty_out)
            if stdout_s.strip():
                collector.execution_started = True

        parsed = parse_agy_stream_json(stdout_s) if used_conpty or not collector.saw_stream_event else {
            "reply": collector.response_text or collector.draft_text.strip(),
            "session_id": collector.conversation_id,
            "input_tokens": collector.input_tokens,
            "output_tokens": collector.output_tokens,
            "cache_read_tokens": collector.effective_cache_read_tokens(),
            "trace": live_trace,
            "denied_actions": list(collector.denied_actions),
            "error_summary": collector.build_error_summary() if not (collector.response_text or collector.draft_text.strip()) else None,
        }
        final_trace = parsed["trace"] or live_trace

        execution_started = bool(
            collector.execution_started
            or collector.response_text
            or collector.draft_text.strip()
            or collector.denied_actions
            or collector.unknown_activity
            or (stdout_s.strip() and not collector.saw_stream_event)
        )
        kind, retryable_startup = _classify_agy_failure(stderr_s, stdout_s, collector)
        if collector.saw_result_event and not retryable_startup:
            # Non-retryable result events remain fail-closed even if structurally empty.
            execution_started = True
        retry_blocked = not retryable_startup
        auth_blocked = kind == "auth"
        combined_raw = f"{stderr_s}\n{stdout_s}"
        combined_err = combined_raw.lower()
        # Distinguish a genuine stale-session error from auth/permission failures that merely
        # mention "session not found" (e.g. "401 Unauthorized: session not found").
        session_invalid = bool(
            req.session_id
            and rc not in (0, None)
            and not retryable_startup
            and not auth_blocked
            and not _AGY_AUTH_FAIL_RE.search(combined_raw)
            and not execution_started
            and any(p in combined_err for p in _SESSION_INVALID_PATTERNS)
        )
        if rc not in (0, None):
            base_summary = parsed["error_summary"] or summarize_cli_error("agy 返回错误", rc, stderr_s, stdout_s)
            return RunResult(
                ok=False,
                stdout_text=stdout_s,
                stderr_text=stderr_s,
                duration_ms=duration_ms,
                session_invalid=session_invalid,
                error_summary=_format_agy_failure_summary(base_summary, kind, "agy 返回错误"),
                trace=final_trace,
                retryable_startup=retryable_startup,
                retry_blocked=retry_blocked,
                execution_started=execution_started,
                auth_blocked=auth_blocked,
            )

        reply = parsed["reply"]
        if not reply:
            base_summary = parsed["error_summary"] or summarize_cli_error("agy 未返回有效文本", rc, stderr_s, stdout_s)
            return RunResult(
                ok=False,
                stdout_text=stdout_s,
                stderr_text=stderr_s,
                duration_ms=duration_ms,
                session_invalid=session_invalid,
                error_summary=_format_agy_failure_summary(base_summary, kind, "agy 未返回有效文本"),
                trace=final_trace,
                retryable_startup=retryable_startup,
                retry_blocked=retry_blocked,
                execution_started=execution_started,
                auth_blocked=auth_blocked,
            )
        return RunResult(
            ok=True,
            text=reply,
            session_id=parsed["session_id"] or req.session_id,
            stdout_text=stdout_s,
            stderr_text=stderr_s,
            input_tokens=parsed["input_tokens"],
            output_tokens=parsed["output_tokens"],
            cache_read_tokens=parsed.get("cache_read_tokens"),
            duration_ms=duration_ms,
            trace=final_trace,
            execution_started=execution_started,
        )
