"""Reserved Qoder CLI (qoderclicn) adapter slot; defaults to MCP live mode."""

from __future__ import annotations

from ..config import discover_qoder_cli_exe
from ..models import AdapterHealth
from .base import (
    HarnessAdapter,
    RunRequest,
    RunResult,
    cap_prompt_for_windows_argv,
    emit_stream,
    run_subprocess_streaming_async,
    summarize_cli_error,
)
from .security import assert_args_for_access_mode


class QoderCliAdapter(HarnessAdapter):
    harness = "qoder_cli"
    supports_native_images = False
    supports_session_resume = False

    async def probe(self) -> AdapterHealth:
        exe = discover_qoder_cli_exe()
        if not exe:
            return AdapterHealth(
                harness=self.harness,
                available=False,
                mode="mcp_live",
                detail="未检测到 qoderclicn.exe；当前请使用 Qoder CN 桌面版挂载本框架 MCP 入群。",
            )
        return AdapterHealth(
            harness=self.harness,
            available=True,
            binary_path=exe,
            mode="cli_worker",
            detail="已检测到 qoderclicn.exe，可在成员资料卡中将 qoder 切换为自动 Worker。",
        )

    async def run(self, req: RunRequest) -> RunResult:
        exe = discover_qoder_cli_exe()
        if not exe:
            return RunResult(
                ok=False,
                error_summary="本机未安装 qoderclicn.exe，请通过 Qoder CN 桌面端 MCP 接入（已预留 CLI 槽位）。",
            )

        def _make(prompt_arg: str) -> list[str]:
            cmd = [exe, "-p", prompt_arg]
            if req.access_mode == "full_access":
                cmd.extend(["--permission-mode", "auto"])
            if req.model:
                cmd.extend(["--model", req.model])
            return cmd

        safe_prompt = cap_prompt_for_windows_argv(req.prompt, _make, budget_report=req.budget_report)
        argv = _make(safe_prompt)
        assert_args_for_access_mode(argv, req.access_mode)
        if req.on_argv_built:
            req.on_argv_built()
        await emit_stream(req.on_stream, {"phase": "思考与生成中…", "text_delta": "", "draft_text": ""})
        timeout_meta: dict[str, Any] = {}
        rc, stdout_s, stderr_s, timed_out, cancelled, duration_ms = await run_subprocess_streaming_async(
            argv,
            cwd=str(req.workspace_path or req.cwd),
            timeout_sec=req.timeout_sec,
            on_pid=req.on_pid,
            cancel_event=req.cancel_event,
            env=({**os.environ, **req.extra_env} if getattr(req, "extra_env", None) else None),
            timeout_meta=timeout_meta,
        )
        if cancelled:
            return RunResult(ok=False, cancelled=True, stdout_text=stdout_s, stderr_text=stderr_s, duration_ms=duration_ms, error_summary="任务已取消")
        if timed_out:
            why = "空闲无输出超时" if timeout_meta.get("reason") == "idle" else "执行超时"
            return RunResult(ok=False, timed_out=True, stdout_text=stdout_s, stderr_text=stderr_s, duration_ms=duration_ms, error_summary=f"{why}（>{req.timeout_sec}s）")
        if rc not in (0, None):
            return RunResult(
                ok=False,
                stdout_text=stdout_s,
                stderr_text=stderr_s,
                duration_ms=duration_ms,
                error_summary=summarize_cli_error("qoderclicn 返回错误", rc, stderr_s, stdout_s),
            )
        return RunResult(
            ok=True,
            text=stdout_s.strip(),
            stdout_text=stdout_s,
            stderr_text=stderr_s,
            duration_ms=duration_ms,
        )
