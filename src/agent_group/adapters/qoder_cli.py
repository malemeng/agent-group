"""Qoder CLI CN / Qoder CLI: structured streaming, explicit session identity."""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from ..config import discover_qoder_cli_exe
from ..models import AdapterHealth
from .base import (
    HarnessAdapter, RunRequest, RunResult, build_child_env, emit_stream,
    image_attachment_paths, run_subprocess_async, run_subprocess_streaming_async,
    snapshot_trace, upsert_trace_step,
)
from .models_catalog import list_qoder_models
from .security import assert_args_for_access_mode

_SID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,159}")
_MODEL = re.compile(r"[\w][\w./:@+-]{0,159}")
_ANSI = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_AUTH = re.compile(r"not logged in|please (?:run /login|log in)|authentication (?:failed|required)|unauthorized|未登录|登录失效",re.I)
_MISSING = re.compile(r"^(?:error:\s*)?(?:(?:session|conversation)(?: [\w.:-]+)? (?:not found|does not exist)|no (?:session|conversation) found(?: with id)?)(?:[: ]+[\w.:-]+)?[.!]?$",re.I)


def _tokens(value):
    return value if type(value) is int and value >= 0 else None


class QoderStream:
    """Keep only top-level assistant text, structural tool states and the final verdict."""

    def __init__(self):
        self.sid = None
        self.draft = ""
        self.result = None
        self.trace = []
        self.started = False
        self.phase = "启动中"
        self._tools = {}
        self._partial = ""
        self.mismatch = False

    def _tool(self, block, finished=False):
        ident = str(block.get("tool_use_id" if finished else "id") or "")[:128]
        if not ident:
            return
        if not finished:
            name = str(block.get("name") or "工具")
            self._tools[ident] = name if re.fullmatch(r"[\w.-]{1,64}",name) else "工具"
        status = ("error" if block.get("is_error") else "done") if finished else "running"
        upsert_trace_step(self.trace,step_id=ident,kind="tool",
                          title=self._tools.get(ident,"工具"),status=status)
        self.phase = "工具调用" if not finished else "思考中"

    def accept(self, event: dict) -> bool:
        if self.result is not None or event.get("isReplay") or event.get("is_replay") or event.get("parent_tool_use_id"):
            return False
        kind = event.get("type")
        sid = event.get("session_id") or event.get("sessionId")
        if kind in ("system","assistant","result") and isinstance(sid,str) and _SID.fullmatch(sid):
            if self.sid and self.sid != sid:
                self.mismatch = True
            self.sid = sid
        if kind == "result":
            self.result = event
            return False
        if kind == "system":
            self.phase = "思考中"
            return True
        if kind == "stream_event":
            ev = event.get("event")
            if not isinstance(ev,dict):
                return False
            if ev.get("type") == "message_start":
                self._partial = ""
            delta = ev.get("delta")
            if isinstance(delta,dict) and delta.get("type") == "text_delta" and isinstance(delta.get("text"),str):
                self.started = True
                self._partial += delta["text"]
                self.draft = self._partial
                self.phase = "生成中"
                return True
            return False
        if kind not in ("assistant","user"):
            return False
        msg = event.get("message",event)
        blocks = msg.get("content") if isinstance(msg,dict) else None
        if isinstance(blocks,str):
            blocks = [{"type":"text","text":blocks}]
        if not isinstance(blocks,list):
            return False
        text = []
        for block in blocks:
            if not isinstance(block,dict):
                continue
            tag = block.get("type")
            if kind == "user":
                if tag == "tool_result":
                    self.started = True
                    self._tool(block, True)
                continue
            self.started = True
            if tag == "text" and isinstance(block.get("text"),str):
                text.append(block["text"])
                self.phase = "生成中"
            elif tag == "thinking":
                self.phase = "思考中"
            elif tag == "tool_use":
                self._tool(block)
        if text:
            self.draft = "".join(text)
            self._partial = ""
        return self.started


class QoderCliAdapter(HarnessAdapter):
    harness = "qoder_cli"
    supports_native_images = True
    supports_session_resume = True

    async def probe(self) -> AdapterHealth:
        exe = discover_qoder_cli_exe()
        if not exe:
            return AdapterHealth(harness=self.harness,available=False,mode="mcp_live",
                detail="未检测到 qoderclicn / qodercli，可使用桌面端 MCP。")
        try:
            rc,out,_,timeout,_,_ = await run_subprocess_async([exe,"--version"],cwd=".",timeout_sec=6)
            if rc != 0 or timeout or not out.strip():
                raise RuntimeError("version unavailable")
            version = out.strip().splitlines()[0][:60]
        except (RuntimeError,OSError):
            return AdapterHealth(harness=self.harness,available=False,binary_path=exe,
                                 detail="Qoder CLI 版本探测失败，请检查可执行文件。")
        models = await asyncio.to_thread(list_qoder_models)
        return AdapterHealth(harness=self.harness,available=True,mode="cli_worker",binary_path=exe,
            version=version,models=models,detail="流式回复 · 会话续接 · 图片附件 · 计划模式。" +
                (f"已发现 {len(models)} 个模型。" if models else "未获取模型列表，请检查登录状态或手填模型。"))

    def _build_argv(self, exe, req, *, notices=None):
        args = [exe,"--output-format","stream-json","--input-format","text"]
        if req.model:
            if not _MODEL.fullmatch(req.model):
                raise ValueError("Qoder 模型标识格式错误")
            args.extend(["--model",req.model])
        if req.ephemeral:
            args.append("--no-session-persistence")
        elif req.session_id:
            if not _SID.fullmatch(req.session_id):
                raise ValueError("Qoder 会话标识无效，请重置本成员会话")
            args.extend(["--resume",req.session_id])
        if req.access_mode == "full_access":
            args.extend(["--permission-mode","auto"])
        elif req.access_mode == "workspace_write" and req.workspace_path:
            args.extend(["--strict-mcp-config","--permission-mode","default",
                         "--tools","Read,Glob,Grep,Edit,Write"])
        else:
            args.extend(["--strict-mcp-config","--permission-mode","dont_ask","--tools",""])
        # Prompt windows are oldest first. Keep the latest occurrence of
        # each supported picture, then restore chronological order.
        images = dict.fromkeys(Path(p).absolute() for p in reversed(image_attachment_paths(req.attachments))
                               if Path(p).suffix.lower() in {".png",".jpg",".jpeg",".webp",".gif"})
        if len(images) > 5 and notices is not None:
            notices.append(f"图片传输限制：共 {len(images)} 张不同图片，仅附最近 5 张。"
                           "回复时请说明省略数量，不要推断未收到的图片内容。")
        for path in reversed(list(images)[:5]):
            args.extend(["--attachment",str(path)])
        args.append("-p")
        assert_args_for_access_mode(args,req.access_mode)
        return args

    async def run(self, req: RunRequest) -> RunResult:
        exe = discover_qoder_cli_exe()
        if not exe:
            return RunResult(ok=False,error_summary="未找到 Qoder CLI，请检查安装或 AGENT_GROUP_QODER_CLI_BIN")
        try:
            notices = []
            args = self._build_argv(exe,req,notices=notices)
        except ValueError as exc:
            return RunResult(ok=False,error_summary=str(exc),retry_blocked=True)
        if req.on_argv_built:
            req.on_argv_built()
        state = QoderStream()
        async def line(raw):
            try:
                obj = json.loads(_ANSI.sub("",raw).strip().lstrip("\ufeff"))
            except (ValueError,RecursionError):
                return
            if isinstance(obj,dict) and state.accept(obj) and not state.mismatch:
                if req.session_id and state.sid and state.sid != req.session_id:
                    return
                await emit_stream(req.on_stream,{"phase":state.phase,"draft_text":state.draft,
                    "trace":snapshot_trace(state.trace)})
        await emit_stream(req.on_stream,{"phase":"启动中","draft_text":""})
        timeout_meta: dict[str,Any] = {}
        try:
            rc,_,err,timeout,cancelled,elapsed = await run_subprocess_streaming_async(
                args,cwd=str(req.workspace_path or req.cwd),stdin_text="\n".join([req.prompt, *notices, ""]),
                timeout_sec=req.timeout_sec,on_pid=req.on_pid,cancel_event=req.cancel_event,
                env=build_child_env(req.extra_env),on_stdout_line=line,timeout_meta=timeout_meta)
        except OSError as exc:
            return RunResult(ok=False,error_summary=f"Qoder CLI 启动失败：{type(exc).__name__}",retry_blocked=True)

        end = state.result or {}
        result = end.get("result")
        usage = end.get("usage")
        if not isinstance(usage,dict):
            usage = {}
        common = dict(duration_ms=elapsed,execution_started=state.started,
                      trace=snapshot_trace(state.trace),input_tokens=_tokens(usage.get("input_tokens")),
                      output_tokens=_tokens(usage.get("output_tokens")),
                      cache_read_tokens=_tokens(usage.get("cache_read_input_tokens")))
        def fail(summary, **kw):
            return RunResult(ok=False,error_summary=summary,stderr_text=summary,retry_blocked=True,**kw,**common)
        if cancelled:
            return fail("任务已取消",cancelled=True)
        if timeout:
            return fail("Qoder CLI 空闲无输出超时" if timeout_meta.get("reason")=="idle" else "Qoder CLI 执行超时",timed_out=True)
        if state.mismatch or (req.session_id and state.sid and req.session_id != state.sid):
            return fail("Qoder 返回的会话标识不匹配，未接续")
        if rc!=0 or not end or end.get("is_error") or end.get("subtype","success")!="success":
            error = _ANSI.sub("",err or "").strip()
            reason = "\n".join([error,str(result or ""),str(end.get("errors",""))])
            if re.search(r"too many attachments",reason,re.I):
                return fail("Qoder 每次最多接收 5 张图片，请分批发送")
            if _AUTH.search(reason):
                return fail("Qoder CLI 未登录或登录失效，请在终端完成登录后重试",auth_blocked=True)
            missing_id = (rc == 42 and req.session_id and error.splitlines()[:1] == [
                f'Error resuming session: Invalid session identifier "{req.session_id}".'])
            if req.session_id and not state.started and not end and (missing_id or _MISSING.fullmatch(error)):
                return fail("Qoder 原会话已不存在",session_invalid=True)
            if re.search(r"\b429\b|rate limit|quota exceeded|额度不足",reason,re.I):
                return fail("Qoder 请求限流或额度不足，请稍后重试")
            if re.search(r"unknown option|invalid option|unsupported.*format",reason,re.I):
                return fail("Qoder CLI 参数不兼容，请检查版本")
            if re.search(r"permission denied|permission_denied|权限不足",reason,re.I):
                return fail("Qoder 拒绝了操作，请确认当前任务权限")
            if not end and rc==0:
                return fail("Qoder 输出不完整：没有结束事件，未自动重放")
            return fail(f"Qoder 执行失败（退出码 {rc}），请检查模型与运行环境")
        text = result.strip() if isinstance(result,str) else ""
        if not text:
            return fail("Qoder 未返回最终正文，未自动重放")
        return RunResult(ok=True,text=text,stdout_text=text,session_id=None if req.ephemeral else (state.sid or req.session_id),**common)
