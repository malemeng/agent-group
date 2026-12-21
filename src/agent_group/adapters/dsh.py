"""DeepSeek Harness (dsh) headless JSON adapter with streaming and model --patch override."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import yaml

from ..config import discover_dsh_command
from ..models import AdapterHealth
from .base import (
    HarnessAdapter,
    RunRequest,
    RunResult,
    emit_stream,
    run_subprocess_async,
    run_subprocess_streaming_async,
    snapshot_trace,
    summarize_cli_error,
    truncate_trace_detail,
    upsert_trace_step,
)
from .models_catalog import list_dsh_models
from .security import assert_args_for_access_mode


_SESSION_INVALID_PATTERNS: tuple[str, ...] = (
    "session not found",
    "unknown session",
    "no such session",
    "invalid session",
    "session does not exist",
    "cannot resume session",
)


def _write_model_patch(runtime_dir: Path, run_id: str, model_spec: str) -> Path:
    runtime_dir.mkdir(parents=True, exist_ok=True)
    patch_path = runtime_dir / f"{run_id}-dsh-model.yml"
    provider: str | None = None
    model = model_spec.strip()
    if "/" in model:
        provider, model = model.split("/", 1)
    cfg: dict[str, str] = {"model": model.strip()}
    if provider:
        cfg["provider"] = provider.strip()
    payload = [{"id": "agent-default-model", "config": cfg}]
    patch_path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return patch_path


def _format_dsh_tool_args(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return truncate_trace_detail(raw)
    if isinstance(raw, dict):
        for key in ("command", "CommandLine", "cmd", "path", "file_path", "AbsolutePath", "query", "Query", "url"):
            val = raw.get(key)
            if val is not None and str(val).strip():
                return truncate_trace_detail(str(val))
    return truncate_trace_detail(raw)


class DshTraceCollector:
    """Incrementally builds structured trace steps from dsh headless JSONL events."""

    def __init__(self) -> None:
        self.trace: list[dict[str, Any]] = []
        self._tool_seq = 0
        self._think_seq = 0
        self._status_seq = 0
        self._active_think_id: str | None = None
        self._think_buffers: dict[str, str] = {}
        self._started_at: dict[str, float] = {}
        self._tool_titles: dict[str, str] = {}
        self._tool_args: dict[str, str] = {}
        self._last_tool_id: str | None = None

    def _finish_active_thinking(self) -> None:
        if not self._active_think_id:
            return
        tid = self._active_think_id
        t0 = self._started_at.get(tid)
        dur = int((time.monotonic() - t0) * 1000) if t0 is not None else None
        for step in self.trace:
            if step.get("id") == tid and step.get("status") == "running":
                step["status"] = "done"
                if dur is not None and step.get("duration_ms") is None:
                    step["duration_ms"] = dur
        self._active_think_id = None

    def _finish_running_steps(self) -> None:
        now = time.monotonic()
        for step in self.trace:
            if step.get("status") == "running":
                sid = str(step.get("id") or "")
                t0 = self._started_at.get(sid)
                step["status"] = "done"
                if t0 is not None and step.get("duration_ms") is None:
                    step["duration_ms"] = int((now - t0) * 1000)
        self._active_think_id = None

    def process_event(self, evt: dict[str, Any]) -> str | None:
        """Process one JSONL event and return a live phase label if applicable."""
        etype = str(evt.get("type") or "").strip().lower()
        now = time.monotonic()

        if etype == "session":
            sid = str(evt.get("sessionId") or evt.get("session_id") or "").strip()
            cwd = str(evt.get("cwd") or "").strip()
            detail = f"{sid}" + (f" ({cwd})" if cwd else "") if sid else cwd
            upsert_trace_step(
                self.trace,
                step_id="dsh-session",
                kind="status",
                title="已建立会话",
                detail=detail,
                status="done",
            )
            return "已建立会话…"

        if etype == "turn_start":
            return "思考中…"

        if etype in ("thinking", "reasoning"):
            raw_id = evt.get("id") or evt.get("stepId") or evt.get("step_id")
            if raw_id:
                tid = f"dsh-think-{raw_id}"
            elif self._active_think_id:
                tid = self._active_think_id
            else:
                self._think_seq += 1
                tid = f"dsh-think-{self._think_seq}"

            chunk = ""
            for key in ("text", "thinking", "delta", "content", "summary"):
                val = evt.get(key)
                if val is not None and str(val):
                    chunk = str(val)
                    break
            prev = self._think_buffers.get(tid, "")
            if chunk:
                # Avoid doubling if event sends cumulative text
                if prev and chunk.startswith(prev):
                    buf = chunk
                elif etype == "thinking" and evt.get("delta") is not None:
                    buf = prev + chunk
                elif prev and not prev.endswith("\n") and len(chunk) < 120:
                    buf = prev + chunk
                else:
                    buf = (prev + "\n" + chunk) if prev else chunk
            else:
                buf = prev
            self._think_buffers[tid] = buf
            self._active_think_id = tid
            if tid not in self._started_at:
                self._started_at[tid] = now

            evt_status = str(evt.get("status") or "").lower()
            is_done = evt_status in ("done", "completed", "complete")
            dur = evt.get("durationMs") if evt.get("durationMs") is not None else evt.get("duration_ms")
            if dur is None and is_done and tid in self._started_at:
                dur = int((now - self._started_at[tid]) * 1000)
            upsert_trace_step(
                self.trace,
                step_id=tid,
                kind="thinking",
                title="思考",
                detail=buf,
                status="done" if is_done else "running",
                duration_ms=int(dur) if dur is not None else None,
            )
            if is_done:
                self._active_think_id = None
            return "思考中…"

        if etype in ("tool_call", "tool_start", "tool_use"):
            self._finish_active_thinking()
            call_obj = evt.get("call") if isinstance(evt.get("call"), dict) else {}
            raw_id = (
                evt.get("callId")
                or evt.get("toolCallId")
                or evt.get("tool_use_id")
                or evt.get("id")
                or call_obj.get("id")
            )
            if raw_id:
                step_id = f"dsh-tool-{raw_id}"
            else:
                self._tool_seq += 1
                step_id = f"dsh-tool-{self._tool_seq}"

            name = (
                evt.get("name")
                or evt.get("tool")
                or evt.get("toolName")
                or call_obj.get("name")
                or "tool"
            )
            title = str(name).strip() or "tool"
            raw_args = None
            for src in (evt, call_obj):
                for key in ("args", "arguments", "input", "command", "params", "parameters"):
                    if key in src and src[key] is not None:
                        raw_args = src[key]
                        break
                if raw_args is not None:
                    break
            args_str = _format_dsh_tool_args(raw_args)
            self._started_at.setdefault(step_id, now)
            self._tool_titles[step_id] = title
            if args_str:
                self._tool_args[step_id] = args_str
            self._last_tool_id = step_id

            evt_status = str(evt.get("status") or "").lower()
            has_err = bool(evt.get("error")) or evt_status in ("error", "failed")
            step_status = "error" if has_err else ("done" if evt_status in ("done", "completed", "ok") else "running")
            detail = _format_dsh_tool_args(evt.get("error")) if has_err else (args_str or self._tool_args.get(step_id, ""))
            upsert_trace_step(
                self.trace,
                step_id=step_id,
                kind="tool",
                title=title,
                detail=detail,
                status=step_status,
            )
            return f"执行工具：{title}…"

        if etype == "tool_result":
            raw_id = evt.get("callId") or evt.get("toolCallId") or evt.get("tool_use_id") or evt.get("id")
            if raw_id:
                step_id = f"dsh-tool-{raw_id}"
            elif self._last_tool_id:
                step_id = self._last_tool_id
            else:
                self._tool_seq += 1
                step_id = f"dsh-tool-{self._tool_seq}"

            title = str(
                evt.get("name")
                or evt.get("tool")
                or evt.get("toolName")
                or self._tool_titles.get(step_id)
                or "tool"
            ).strip() or "tool"
            err = evt.get("error")
            is_err = (
                bool(err)
                or bool(evt.get("isError"))
                or bool(evt.get("is_error"))
                or str(evt.get("status") or "").lower() in ("error", "failed")
            )
            raw_out = err if err is not None else (
                evt.get("result") if "result" in evt else evt.get("output")
            )
            out_str = truncate_trace_detail(raw_out) if raw_out is not None else ""
            prev_args = self._tool_args.get(step_id, "")
            if out_str and prev_args:
                detail = truncate_trace_detail(f"{prev_args} → {out_str}")
            else:
                detail = out_str or prev_args

            dur = evt.get("durationMs") if evt.get("durationMs") is not None else evt.get("duration_ms")
            if dur is None and step_id in self._started_at:
                dur = int((now - self._started_at[step_id]) * 1000)

            upsert_trace_step(
                self.trace,
                step_id=step_id,
                kind="tool",
                title=title,
                detail=detail,
                status="error" if is_err else "done",
                duration_ms=int(dur) if dur is not None else None,
            )
            return f"工具失败：{title}" if is_err else f"工具完成：{title}"

        if etype == "status":
            phase_raw = str(evt.get("phase") or evt.get("status") or "").strip()
            msg = truncate_trace_detail(evt.get("message") or evt.get("detail") or evt.get("text") or "")
            usage = evt.get("usage") if isinstance(evt.get("usage"), dict) else None
            usage_parts: list[str] = []
            if usage:
                if usage.get("inputTokens") is not None:
                    usage_parts.append(f"in={usage['inputTokens']}")
                if usage.get("outputTokens") is not None:
                    usage_parts.append(f"out={usage['outputTokens']}")
                cache_tok = usage.get("cacheReadTokens") if usage.get("cacheReadTokens") is not None else usage.get("cache_read_tokens")
                if cache_tok is not None:
                    usage_parts.append(f"cache={cache_tok}")
            usage_str = ", ".join(usage_parts)
            detail = " · ".join(p for p in (msg, usage_str) if p)
            if phase_raw or detail:
                is_err = phase_raw.lower() in ("error", "failed") or bool(evt.get("error"))
                if is_err and not detail:
                    detail = truncate_trace_detail(evt.get("error"))
                self._status_seq += 1
                step_id = f"dsh-status-{phase_raw or self._status_seq}"
                if phase_raw == "step_end" and usage_str:
                    title = "步骤完成"
                elif phase_raw == "step_start":
                    title = "步骤开始"
                else:
                    title = f"状态: {phase_raw}" if phase_raw else "状态更新"
                upsert_trace_step(
                    self.trace,
                    step_id=step_id,
                    kind="error" if is_err else "status",
                    title=title,
                    detail=detail,
                    status="error" if is_err else "done",
                )
                return title if not detail else f"{title} ({detail[:40]})"
            return None

        if etype == "error":
            err_msg = truncate_trace_detail(evt.get("message") or evt.get("error") or evt)
            self._status_seq += 1
            upsert_trace_step(
                self.trace,
                step_id=f"dsh-error-{self._status_seq}",
                kind="error",
                title="执行错误",
                detail=err_msg,
                status="error",
            )
            return "执行错误"

        if etype == "text" and evt.get("text") is not None:
            self._finish_active_thinking()
            return "生成中…"

        if etype == "final":
            self._finish_running_steps()
            return "整理回复…"

        return None


def parse_dsh_jsonl_with_usage(stdout_s: str) -> tuple[str, str | None, int | None, int | None, int | None]:
    """Parse verified dsh --profile headless --json JSONL events including cacheReadTokens."""
    session_id: str | None = None
    final_text = ""
    text_chunks: list[str] = []
    in_tok = 0
    out_tok = 0
    cache_read_tok = 0
    saw_usage = False
    saw_cache = False

    for line in stdout_s.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            evt = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(evt, dict):
            continue
        etype = evt.get("type")
        if etype == "session" and evt.get("sessionId"):
            session_id = str(evt["sessionId"])
        elif etype == "final" and evt.get("text") is not None:
            final_text = str(evt["text"])
        elif etype == "text" and evt.get("text") is not None:
            text_chunks.append(str(evt["text"]))
        elif etype == "status" and isinstance(evt.get("usage"), dict):
            u = evt["usage"]
            if u.get("inputTokens") is not None:
                in_tok += int(u["inputTokens"])
                saw_usage = True
            if u.get("outputTokens") is not None:
                out_tok += int(u["outputTokens"])
                saw_usage = True
            cr = u.get("cacheReadTokens") if u.get("cacheReadTokens") is not None else u.get("cache_read_tokens")
            if cr is not None:
                cache_read_tok += int(cr)
                saw_cache = True

    reply = (final_text or "".join(text_chunks)).strip()
    if not reply and stdout_s.strip() and not session_id:
        reply = stdout_s.strip()
    return (
        reply,
        session_id,
        (in_tok if saw_usage else None),
        (out_tok if saw_usage else None),
        (cache_read_tok if saw_cache else None),
    )


def parse_dsh_jsonl(stdout_s: str) -> tuple[str, str | None, int | None, int | None]:
    """Parse verified dsh --profile headless --json JSONL events (backwards-compatible 4-tuple)."""
    reply, session_id, in_tok, out_tok, _cache_read_tok = parse_dsh_jsonl_with_usage(stdout_s)
    return reply, session_id, in_tok, out_tok


class DshAdapter(HarnessAdapter):
    harness = "dsh"
    supports_native_images = False
    supports_session_resume = True
    supports_model_switch = True

    async def probe(self) -> AdapterHealth:
        cmd = discover_dsh_command()
        if not cmd:
            return AdapterHealth(
                harness=self.harness,
                available=False,
                detail="未检测到 dsh (@deepseek-ai/dsh)。",
            )
        version = None
        try:
            rc, out, err, *_ = await run_subprocess_async([*cmd, "--version"], cwd=".", timeout_sec=10)
            version = (out or err).strip().splitlines()[0][:80] if (out or err).strip() else None
        except Exception:
            pass
        models = await asyncio.to_thread(list_dsh_models)
        return AdapterHealth(
            harness=self.harness,
            available=True,
            binary_path=" ".join(cmd),
            version=version,
            mode="cli_worker",
            detail="使用 --profile headless --json（支持流式输出、原生 --session-id 续接与 --patch 模型切换）。",
            models=models,
        )

    async def run(self, req: RunRequest) -> RunResult:
        cmd = discover_dsh_command()
        if not cmd:
            return RunResult(ok=False, error_summary="未找到 dsh CLI")

        argv = [*cmd, "--profile", "headless"]
        patch_path: Path | None = None
        text_chunks: list[str] = []
        final_text = ""
        collector = DshTraceCollector()

        async def _on_stdout_line(line: str) -> None:
            nonlocal final_text
            s = line.strip()
            if not s.startswith("{"):
                return
            try:
                evt = json.loads(s)
            except json.JSONDecodeError:
                return
            if not isinstance(evt, dict):
                return
            etype = str(evt.get("type") or "")
            phase = collector.process_event(evt)
            if etype == "text" and evt.get("text") is not None:
                delta = str(evt["text"])
                text_chunks.append(delta)
                await emit_stream(
                    req.on_stream,
                    {
                        "phase": phase or "生成中…",
                        "text_delta": delta,
                        "draft_text": "".join(text_chunks),
                        "trace": snapshot_trace(collector.trace),
                    },
                )
            elif etype == "final" and evt.get("text") is not None:
                final_text = str(evt["text"])
                await emit_stream(
                    req.on_stream,
                    {
                        "phase": phase or "整理回复…",
                        "text_delta": "",
                        "draft_text": final_text,
                        "trace": snapshot_trace(collector.trace),
                    },
                )
            elif phase:
                await emit_stream(
                    req.on_stream,
                    {
                        "phase": phase,
                        "text_delta": "",
                        "draft_text": final_text or "".join(text_chunks),
                        "trace": snapshot_trace(collector.trace),
                    },
                )

        try:
            if req.model:
                rdir = req.runtime_dir or (req.cwd / ".runtime")
                patch_path = _write_model_patch(rdir, req.run_id, req.model)
                argv.extend(["--patch", str(patch_path)])
            argv.append("--json")
            if req.session_id:
                argv.extend(["--session-id", req.session_id])
            argv.append("-")
            assert_args_for_access_mode(argv, req.access_mode)

            timeout_meta: dict[str, Any] = {}
            rc, stdout_s, stderr_s, timed_out, cancelled, duration_ms = await run_subprocess_streaming_async(
                argv,
                cwd=str(req.cwd),
                stdin_text=req.prompt,
                timeout_sec=req.timeout_sec,
                on_pid=req.on_pid,
                cancel_event=req.cancel_event,
                env=({**os.environ, **req.extra_env} if getattr(req, "extra_env", None) else None),
                on_stdout_line=_on_stdout_line,
                timeout_meta=timeout_meta,
            )
        finally:
            if patch_path and patch_path.exists():
                patch_path.unlink(missing_ok=True)

        final_trace = snapshot_trace(collector.trace)
        if cancelled:
            return RunResult(ok=False, cancelled=True, stdout_text=stdout_s, stderr_text=stderr_s, duration_ms=duration_ms, error_summary="任务已取消", trace=final_trace)
        if timed_out:
            why = "空闲无输出超时" if timeout_meta.get("reason") == "idle" else "执行超时"
            return RunResult(ok=False, timed_out=True, stdout_text=stdout_s, stderr_text=stderr_s, duration_ms=duration_ms, error_summary=f"{why}（>{req.timeout_sec}s）", trace=final_trace)

        low_err = (stderr_s + "\n" + stdout_s).lower()
        session_invalid = bool(
            req.session_id
            and rc not in (0, None)
            and any(p in low_err for p in _SESSION_INVALID_PATTERNS)
        )
        if rc not in (0, None):
            return RunResult(
                ok=False,
                stdout_text=stdout_s,
                stderr_text=stderr_s,
                duration_ms=duration_ms,
                session_invalid=session_invalid,
                error_summary=summarize_cli_error("dsh 返回错误", rc, stderr_s, stdout_s),
                trace=final_trace,
            )

        reply, sid, in_tok, out_tok, cache_read_tok = parse_dsh_jsonl_with_usage(stdout_s)
        if not reply:
            return RunResult(
                ok=False,
                stdout_text=stdout_s,
                stderr_text=stderr_s,
                duration_ms=duration_ms,
                error_summary="dsh 执行完成但未返回有效文本",
                trace=final_trace,
            )
        return RunResult(
            ok=True,
            text=reply,
            session_id=sid or req.session_id,
            stdout_text=stdout_s,
            stderr_text=stderr_s,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cache_read_tokens=cache_read_tok,
            duration_ms=duration_ms,
            trace=final_trace,
        )
