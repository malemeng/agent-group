"""Codex (codex.exe exec --json) adapter with access modes, streaming, and native images."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from ..config import discover_codex_exe
from ..models import AdapterHealth
from .base import (
    HarnessAdapter,
    RunRequest,
    RunResult,
    emit_stream,
    image_attachment_paths,
    run_subprocess_async,
    run_subprocess_streaming_async,
    snapshot_trace,
    summarize_cli_error,
    truncate_trace_detail,
    upsert_trace_step,
)
from .models_catalog import list_codex_models
from .security import assert_args_for_access_mode


_SESSION_INVALID_PATTERNS: tuple[str, ...] = (
    "no such thread",
    "thread not found",
    "unknown thread",
    "session not found",
    "unknown session",
    "cannot resume",
    "failed to resume",
    "invalid session",
    "invalid thread",
)


def _codex_sandbox_value(access_mode: str) -> str:
    mode = (access_mode or "readonly").strip().lower()
    if mode == "full_access":
        return "danger-full-access"
    if mode == "workspace_write":
        return "workspace-write"
    return "read-only"


def _extract_codex_reasoning_text(item: dict[str, Any]) -> str:
    if item.get("text"):
        return str(item["text"]).strip()
    summary = item.get("summary")
    if isinstance(summary, str):
        return summary.strip()
    if isinstance(summary, list):
        parts: list[str] = []
        for entry in summary:
            if isinstance(entry, str) and entry.strip():
                parts.append(entry.strip())
            elif isinstance(entry, dict):
                txt = entry.get("text") or entry.get("summary")
                if txt and str(txt).strip():
                    parts.append(str(txt).strip())
        return "\n".join(parts)
    return ""


class CodexTraceCollector:
    """Incrementally builds structured trace steps from codex exec --json events."""

    def __init__(self) -> None:
        self.trace: list[dict[str, Any]] = []
        self._seq = 0
        self._started_at: dict[str, float] = {}

    def process_event(self, evt: dict[str, Any]) -> str | None:
        etype = str(evt.get("type") or "").strip().lower()
        now = time.monotonic()

        if etype == "thread.started":
            tid = str(evt.get("thread_id") or "").strip()
            upsert_trace_step(
                self.trace,
                step_id="codex-thread",
                kind="status",
                title="已建立会话",
                detail=tid,
                status="done",
            )
            return "建立会话…"

        if etype == "turn.started":
            return "思考中…"

        if etype == "turn.failed":
            err = evt.get("error")
            err_detail = err.get("message") if isinstance(err, dict) else (err or evt)
            self._seq += 1
            upsert_trace_step(
                self.trace,
                step_id=f"codex-err-{self._seq}",
                kind="error",
                title="回合失败",
                detail=truncate_trace_detail(err_detail),
                status="error",
            )
            return "执行失败"

        if etype == "error":
            err_detail = evt.get("message") or evt.get("error") or evt
            self._seq += 1
            upsert_trace_step(
                self.trace,
                step_id=f"codex-err-{self._seq}",
                kind="error",
                title="执行错误",
                detail=truncate_trace_detail(err_detail),
                status="error",
            )
            return "执行错误"

        if etype not in ("item.started", "item.updated", "item.completed"):
            return None

        item = evt.get("item")
        if not isinstance(item, dict):
            return None

        itype = str(item.get("type") or "").strip().lower()
        raw_id = item.get("id")
        if raw_id:
            step_id = f"codex-{raw_id}"
        else:
            self._seq += 1
            step_id = f"codex-{itype or 'item'}-{self._seq}"

        completed = etype == "item.completed"
        if not completed:
            self._started_at.setdefault(step_id, now)
        item_status_raw = str(item.get("status") or "").lower()
        dur_ms: int | None = None
        if completed and step_id in self._started_at:
            dur_ms = int((now - self._started_at[step_id]) * 1000)
        elif item.get("duration_ms") is not None:
            dur_ms = int(item["duration_ms"])

        if itype in ("reasoning", "thinking"):
            txt = _extract_codex_reasoning_text(item)
            upsert_trace_step(
                self.trace,
                step_id=step_id,
                kind="thinking",
                title="思考",
                detail=txt,
                status="done" if completed else "running",
                duration_ms=dur_ms,
            )
            return "思考中…"

        if itype == "command_execution":
            cmd = str(item.get("command") or "").strip()
            exit_code = item.get("exit_code")
            agg_out = str(item.get("aggregated_output") or "").strip()
            is_err = (
                item_status_raw in ("failed", "error", "declined")
                or (completed and exit_code not in (0, None))
            )
            parts: list[str] = []
            if cmd:
                parts.append(cmd)
            if completed and exit_code is not None:
                parts.append(f"[exit={exit_code}]")
            if agg_out:
                parts.append(agg_out)
            detail = truncate_trace_detail("\n".join(parts))
            upsert_trace_step(
                self.trace,
                step_id=step_id,
                kind="tool",
                title="command_execution",
                detail=detail,
                status="error" if is_err else ("done" if completed else "running"),
                duration_ms=dur_ms,
            )
            return f"命令失败" if is_err else "执行命令…"

        if itype == "file_change":
            changes = item.get("changes")
            change_parts: list[str] = []
            if isinstance(changes, list):
                for ch in changes:
                    if isinstance(ch, dict):
                        p = str(ch.get("path") or "").strip()
                        k = str(ch.get("kind") or "").strip()
                        if p:
                            change_parts.append(f"{k}: {p}" if k else p)
                    elif ch:
                        change_parts.append(str(ch))
            is_err = item_status_raw in ("failed", "error", "declined")
            upsert_trace_step(
                self.trace,
                step_id=step_id,
                kind="tool",
                title="file_change",
                detail=", ".join(change_parts) if change_parts else truncate_trace_detail(item.get("path") or ""),
                status="error" if is_err else ("done" if completed else "running"),
                duration_ms=dur_ms,
            )
            return "修改文件…"

        if itype == "mcp_tool_call":
            server = str(item.get("server") or "").strip()
            tool = str(item.get("tool") or item.get("name") or "").strip()
            title = f"{server}.{tool}" if (server and tool) else (tool or server or "mcp_tool_call")
            err = item.get("error")
            is_err = bool(err) or item_status_raw in ("failed", "error")
            detail_val = err if err is not None else (
                item.get("result") if item.get("result") is not None else item.get("arguments")
            )
            upsert_trace_step(
                self.trace,
                step_id=step_id,
                kind="tool",
                title=title,
                detail=truncate_trace_detail(detail_val),
                status="error" if is_err else ("done" if completed else "running"),
                duration_ms=dur_ms,
            )
            return f"调用工具：{title}…"

        if itype == "web_search":
            query = str(item.get("query") or "").strip()
            upsert_trace_step(
                self.trace,
                step_id=step_id,
                kind="tool",
                title="web_search",
                detail=query,
                status="error" if item_status_raw in ("failed", "error") else ("done" if completed else "running"),
                duration_ms=dur_ms,
            )
            return "网页搜索…"

        if itype == "agent_message" and completed and item.get("text"):
            return "生成中…"

        if "tool" in itype:
            err = item.get("error")
            is_err = bool(err) or item_status_raw in ("failed", "error")
            upsert_trace_step(
                self.trace,
                step_id=step_id,
                kind="tool",
                title=itype or "tool",
                detail=truncate_trace_detail(err or item.get("arguments") or item.get("input") or item.get("command") or ""),
                status="error" if is_err else ("done" if completed else "running"),
                duration_ms=dur_ms,
            )
            return "执行工具…"

        return None


def parse_codex_jsonl_with_usage(stdout_s: str) -> tuple[str, str | None, int | None, int | None, int | None]:
    """Parse verified codex exec --json JSONL events including cached_input_tokens."""
    thread_id: str | None = None
    messages: list[str] = []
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
        if etype == "thread.started" and evt.get("thread_id"):
            thread_id = str(evt["thread_id"])
        elif etype == "item.completed":
            item = evt.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message" and item.get("text"):
                messages.append(str(item["text"]))
        elif etype == "turn.completed" and isinstance(evt.get("usage"), dict):
            u = evt["usage"]
            if u.get("input_tokens") is not None:
                in_tok += int(u["input_tokens"])
                saw_usage = True
            if u.get("output_tokens") is not None:
                out_tok += int(u["output_tokens"])
                saw_usage = True
            cached = u.get("cached_input_tokens")
            if cached is None:
                cached = u.get("cache_read_tokens")
            if cached is not None:
                cache_read_tok += int(cached)
                saw_cache = True

    reply = messages[-1].strip() if messages else ""
    return (
        reply,
        thread_id,
        (in_tok if saw_usage else None),
        (out_tok if saw_usage else None),
        (cache_read_tok if saw_cache else None),
    )


def parse_codex_jsonl(stdout_s: str) -> tuple[str, str | None, int | None, int | None]:
    """Parse verified codex exec --json JSONL events (backwards-compatible 4-tuple)."""
    reply, thread_id, in_tok, out_tok, _cache_read_tok = parse_codex_jsonl_with_usage(stdout_s)
    return reply, thread_id, in_tok, out_tok


class CodexAdapter(HarnessAdapter):
    harness = "codex"
    supports_native_images = True
    supports_session_resume = True

    async def probe(self) -> AdapterHealth:
        exe = discover_codex_exe()
        if not exe:
            return AdapterHealth(
                harness=self.harness,
                available=False,
                detail="未检测到 codex.exe（已扫描 LOCALAPPDATA\\OpenAI\\Codex\\bin、.sandbox-bin 与 PATH）。",
            )
        version = None
        try:
            rc, out, err, *_ = await run_subprocess_async([exe, "--version"], cwd=".", timeout_sec=10)
            version = (out or err).strip().splitlines()[0][:80] if (out or err).strip() else None
        except Exception:
            pass
        models = await asyncio.to_thread(list_codex_models)
        return AdapterHealth(
            harness=self.harness,
            available=True,
            binary_path=exe,
            version=version,
            mode="cli_worker",
            detail="动态发现最新版 codex.exe；支持按群权限切换 sandbox 模式、流式输出、原生图片直传 (-i) 与会话续接。",
            models=models,
        )

    def _build_argv(self, exe: str, req: RunRequest) -> list[str]:
        sandbox_val = _codex_sandbox_value(req.access_mode)
        if req.session_id:
            # Verified: `codex exec resume` rejects `-s`; use `-c sandbox_mode="..."` instead.
            argv = [
                exe,
                "exec",
                "resume",
                "-c",
                f'sandbox_mode="{sandbox_val}"',
                "--skip-git-repo-check",
                "--json",
            ]
        else:
            argv = [
                exe,
                "exec",
                "-s",
                sandbox_val,
                "--skip-git-repo-check",
                "--json",
                "-C",
                str(req.workspace_path or req.cwd),
            ]
        if req.model:
            argv.extend(["-m", req.model])
        for img_path in image_attachment_paths(req.attachments)[:6]:
            argv.extend(["-i", img_path])
        if req.session_id:
            argv.append(req.session_id)
        argv.append("-")
        assert_args_for_access_mode(argv, req.access_mode)
        return argv

    async def run(self, req: RunRequest) -> RunResult:
        exe = discover_codex_exe()
        if not exe:
            return RunResult(ok=False, error_summary="未找到 codex.exe")

        argv = self._build_argv(exe, req)
        draft_text = ""
        collector = CodexTraceCollector()

        async def _on_stdout_line(line: str) -> None:
            nonlocal draft_text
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
            if etype == "item.completed":
                item = evt.get("item")
                if isinstance(item, dict) and str(item.get("type") or "").lower() == "agent_message" and item.get("text"):
                    new_text = str(item["text"])
                    delta = new_text[len(draft_text):] if draft_text and new_text.startswith(draft_text) else new_text
                    draft_text = new_text
                    await emit_stream(
                        req.on_stream,
                        {
                            "phase": phase or "生成中…",
                            "text_delta": delta,
                            "draft_text": draft_text,
                            "trace": snapshot_trace(collector.trace),
                        },
                    )
                    return
            if phase:
                await emit_stream(
                    req.on_stream,
                    {
                        "phase": phase,
                        "text_delta": "",
                        "draft_text": draft_text,
                        "trace": snapshot_trace(collector.trace),
                    },
                )

        timeout_meta: dict[str, Any] = {}
        rc, stdout_s, stderr_s, timed_out, cancelled, duration_ms = await run_subprocess_streaming_async(
            argv,
            cwd=str(req.workspace_path or req.cwd),
            stdin_text=req.prompt,
            timeout_sec=req.timeout_sec,
            on_pid=req.on_pid,
            cancel_event=req.cancel_event,
            env=({**os.environ, **req.extra_env} if getattr(req, "extra_env", None) else None),
            on_stdout_line=_on_stdout_line,
            timeout_meta=timeout_meta,
        )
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
            and any(k in low_err for k in _SESSION_INVALID_PATTERNS)
        )
        if rc not in (0, None):
            return RunResult(
                ok=False,
                stdout_text=stdout_s,
                stderr_text=stderr_s,
                duration_ms=duration_ms,
                session_invalid=session_invalid,
                error_summary=summarize_cli_error("codex 返回错误", rc, stderr_s, stdout_s),
                trace=final_trace,
            )

        reply, tid, in_tok, out_tok, cache_read_tok = parse_codex_jsonl_with_usage(stdout_s)
        if not reply:
            return RunResult(
                ok=False,
                stdout_text=stdout_s,
                stderr_text=stderr_s,
                duration_ms=duration_ms,
                error_summary="codex 执行完成但未返回有效回复",
                trace=final_trace,
            )
        return RunResult(
            ok=True,
            text=reply,
            session_id=tid or req.session_id,
            stdout_text=stdout_s,
            stderr_text=stderr_s,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cache_read_tokens=cache_read_tok,
            duration_ms=duration_ms,
            trace=final_trace,
        )
