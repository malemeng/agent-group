"""Abstract adapter interface and subprocess helper utilities."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import subprocess
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..models import AdapterHealth, Attachment

StreamCallback = Callable[[dict[str, Any]], Awaitable[None] | None]

MAX_TRACE_STEPS = 40
MAX_TRACE_DETAIL_CHARS = 400


def truncate_trace_detail(value: Any, max_chars: int = MAX_TRACE_DETAIL_CHARS) -> str:
    """Convert any trace detail payload into a compact, bounded string."""
    if value is None:
        return ""
    if isinstance(value, str):
        text = value.strip()
    elif isinstance(value, (dict, list)):
        try:
            text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            text = str(value).strip()
    else:
        text = str(value).strip()
    if len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - 1)] + "…"


def upsert_trace_step(
    trace: list[dict[str, Any]],
    *,
    step_id: str,
    kind: str,
    title: str,
    detail: str = "",
    status: str = "running",
    duration_ms: int | None = None,
    max_steps: int = MAX_TRACE_STEPS,
    max_detail_chars: int = MAX_TRACE_DETAIL_CHARS,
) -> dict[str, Any]:
    """Insert or update a structured trace step while enforcing bounds."""
    norm_kind = kind if kind in ("thinking", "tool", "error", "status") else "status"
    norm_status = status if status in ("running", "done", "error") else "running"
    norm_title = str(title or norm_kind).strip()[:120]
    norm_detail = truncate_trace_detail(detail, max_chars=max_detail_chars)
    norm_dur = int(duration_ms) if duration_ms is not None else None

    for existing in trace:
        if existing.get("id") == step_id:
            existing["kind"] = norm_kind
            if norm_title:
                existing["title"] = norm_title
            if norm_detail:
                existing["detail"] = norm_detail
            existing["status"] = norm_status
            if norm_dur is not None:
                existing["duration_ms"] = norm_dur
            return existing

    step: dict[str, Any] = {
        "id": str(step_id),
        "kind": norm_kind,
        "title": norm_title,
        "detail": norm_detail,
        "status": norm_status,
        "duration_ms": norm_dur,
    }
    trace.append(step)
    if len(trace) > max_steps:
        del trace[:-max_steps]
    return step


def snapshot_trace(trace: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a shallow-copied trace list safe for SSE emission and persistence."""
    return [dict(step) for step in trace]


@dataclass(slots=True)
class RunRequest:
    run_id: str
    group_id: str
    member_id: str
    prompt: str
    cwd: Path
    workspace_path: str | None = None
    model: str | None = None
    session_id: str | None = None
    timeout_sec: int = 28800
    attachments: list[Attachment] = field(default_factory=list)
    runtime_dir: Path | None = None
    access_mode: str = "readonly"
    api_base: str | None = None
    api_key_env: str | None = None
    static_system_prompt: str = ""
    history_messages: list[dict[str, str]] = field(default_factory=list)
    on_pid: Callable[[int], None] | None = None
    on_stream: StreamCallback | None = None
    cancel_event: asyncio.Event | None = None


@dataclass(slots=True)
class RunResult:
    ok: bool
    text: str = ""
    session_id: str | None = None
    stdout_text: str = ""
    stderr_text: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    duration_ms: int = 0
    error_summary: str | None = None
    timed_out: bool = False
    cancelled: bool = False
    session_invalid: bool = False
    trace: list[dict[str, Any]] = field(default_factory=list)


_WIN_CMDLINE_UTF16_SAFE_LIMIT = 30000
_TRUNCATION_SUFFIX = "\n\n[提示: 输入过长已截断]"


def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


async def emit_stream(on_stream: StreamCallback | None, event: dict[str, Any]) -> None:
    """Invoke a sync or async streaming callback without failing the adapter run."""
    if on_stream is None:
        return
    with contextlib.suppress(Exception):
        result = on_stream(event)
        if inspect.isawaitable(result):
            await result


def cap_prompt_for_windows_argv(
    prompt: str,
    build_argv: Callable[[str], list[str]],
    *,
    max_raw_chars: int = 20000,
    max_cmdline_utf16: int = _WIN_CMDLINE_UTF16_SAFE_LIMIT,
) -> str:
    """Truncate a prompt so the escaped Windows CreateProcess command line fits safely."""
    truncated = len(prompt) > max_raw_chars
    cur = prompt[:max_raw_chars] if truncated else prompt
    candidate = cur + _TRUNCATION_SUFFIX if truncated else cur
    if _utf16_len(subprocess.list2cmdline(build_argv(candidate))) <= max_cmdline_utf16:
        return candidate

    # Binary search the largest prefix whose escaped command line fits in UTF-16 code units.
    lo, hi = 0, len(cur)
    best = _TRUNCATION_SUFFIX
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = cur[:mid] + _TRUNCATION_SUFFIX
        if _utf16_len(subprocess.list2cmdline(build_argv(cand))) <= max_cmdline_utf16:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def summarize_cli_error(prefix: str, rc: int | None, stderr_s: str, stdout_s: str = "") -> str:
    """Extract the most informative error line instead of trailing '--help' boilerplate."""
    skip_phrases = (
        "for more information, try '--help'",
        "for more information try '--help'",
        "usage:",
        "tip: to pass",
    )
    candidates = [l.strip() for l in (stderr_s or "").splitlines() if l.strip()]
    if not candidates:
        candidates = [l.strip() for l in (stdout_s or "").splitlines() if l.strip()]

    # Prefer explicit error/jetski lines
    for line in candidates:
        low = line.lower()
        if any(p in low for p in skip_phrases):
            continue
        if any(k in low for k in ("error:", "jetski:", "permission", "denied", "failed", "fatal", "unexpected argument")):
            return f"{prefix} ({rc}): {line[:260]}" if rc is not None else f"{prefix}: {line[:260]}"

    for line in candidates:
        if not any(p in line.lower() for p in skip_phrases):
            return f"{prefix} ({rc}): {line[:260]}" if rc is not None else f"{prefix}: {line[:260]}"

    return f"{prefix} (退出码 {rc})"


def image_attachment_paths(attachments: list[Attachment]) -> list[str]:
    """Return existing raster image paths suitable for native `-i` vision flags."""
    paths: list[str] = []
    for att in attachments:
        is_img = bool(att.extracted_meta.get("is_image")) or att.mime_type.startswith("image/")
        if not is_img:
            continue
        if att.original_name.lower().endswith(".svg"):
            continue
        p = Path(att.storage_path)
        if p.exists() and p.is_file():
            paths.append(str(p))
    return paths


def kill_process_tree(pid: int) -> None:
    """Best-effort kill of a subprocess and its children on Windows/POSIX."""
    if pid <= 0:
        return
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except Exception:
        with contextlib.suppress(Exception):
            import os
            import signal

            os.kill(pid, signal.SIGTERM)


def _close_proc_transports(proc: Any) -> None:
    transport = getattr(proc, "_transport", None)
    if transport is None:
        return
    with contextlib.suppress(Exception):
        for idx in (0, 1, 2):
            pt = transport.get_pipe_transport(idx)
            if pt is not None and not pt.is_closing():
                pt.close()
    with contextlib.suppress(Exception):
        transport.close()


async def _reap_proc(proc: Any, timeout: float = 3.0) -> None:
    """Make sure the subprocess is really exited (returncode set) before closing pipes."""
    try:
        if getattr(proc, "returncode", None) is None:
            await asyncio.wait_for(proc.wait(), timeout=timeout)
    except Exception:
        with contextlib.suppress(Exception):
            if getattr(proc, "returncode", None) is None:
                proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=timeout)
    _close_proc_transports(proc)
    with contextlib.suppress(Exception):
        await asyncio.sleep(0.05)


async def run_subprocess_async(
    argv: list[str],
    *,
    cwd: str,
    stdin_text: str | None = None,
    timeout_sec: int = 28800,
    on_pid: Callable[[int], None] | None = None,
    cancel_event: asyncio.Event | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int | None, str, str, bool, bool, int]:
    """Run subprocess asynchronously with streaming cancel + timeout + Windows tree kill."""
    t0 = time.monotonic()
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        creationflags=creationflags,
    )
    if on_pid and proc.pid:
        with contextlib.suppress(Exception):
            on_pid(int(proc.pid))

    stdin_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
    comm_task = asyncio.create_task(proc.communicate(input=stdin_bytes))
    cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None

    timed_out = False
    cancelled = False
    stdout_b = b""
    stderr_b = b""
    try:
        wait_set: set[asyncio.Task[Any]] = {comm_task}
        if cancel_task is not None:
            wait_set.add(cancel_task)
        done, pending = await asyncio.wait(
            wait_set,
            timeout=float(timeout_sec),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if cancel_task is not None and cancel_task in done and comm_task not in done:
            cancelled = True
            if proc.pid:
                await asyncio.to_thread(kill_process_tree, proc.pid)
            with contextlib.suppress(Exception):
                proc.kill()
        elif not done:
            timed_out = True
            if proc.pid:
                await asyncio.to_thread(kill_process_tree, proc.pid)
            with contextlib.suppress(Exception):
                proc.kill()

        for task in pending:
            if task is cancel_task:
                task.cancel()
        if timed_out or cancelled:
            with contextlib.suppress(Exception):
                stdout_b, stderr_b = await asyncio.wait_for(comm_task, timeout=3.0)
            if not comm_task.done():
                comm_task.cancel()
        else:
            stdout_b, stderr_b = comm_task.result()
    except Exception:
        if proc.pid:
            await asyncio.to_thread(kill_process_tree, proc.pid)
        raise
    finally:
        if cancel_task is not None and not cancel_task.done():
            cancel_task.cancel()
        await _reap_proc(proc)

    duration_ms = int((time.monotonic() - t0) * 1000)
    stdout_s = stdout_b.decode("utf-8", errors="replace") if stdout_b else ""
    stderr_s = stderr_b.decode("utf-8", errors="replace") if stderr_b else ""
    return proc.returncode, stdout_s, stderr_s, timed_out, cancelled, duration_ms


async def _read_stream_lines(
    stream: asyncio.StreamReader | None,
    chunks: list[bytes],
    on_line: Callable[[str], Awaitable[None] | None] | None,
    on_chunk: Callable[[], None] | None = None,
) -> None:
    """Read raw chunks from a subprocess pipe and emit decoded lines without fixed line-size limits."""
    if stream is None:
        return
    pending = b""
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if on_chunk is not None:
            on_chunk()
        chunks.append(chunk)
        if on_line is not None:
            pending += chunk
            while True:
                nl_idx = pending.find(b"\n")
                if nl_idx == -1:
                    break
                raw_line = pending[:nl_idx]
                pending = pending[nl_idx + 1:]
                line = raw_line.rstrip(b"\r").decode("utf-8", errors="replace")
                with contextlib.suppress(Exception):
                    res = on_line(line)
                    if inspect.isawaitable(res):
                        await res
    if on_line is not None and pending:
        line = pending.rstrip(b"\r").decode("utf-8", errors="replace")
        with contextlib.suppress(Exception):
            res = on_line(line)
            if inspect.isawaitable(res):
                await res


async def _feed_stdin(stream: asyncio.StreamWriter | None, stdin_bytes: bytes) -> None:
    if stream is None:
        return
    with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
        stream.write(stdin_bytes)
        await stream.drain()
    with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
        stream.close()
        await stream.wait_closed()


async def run_subprocess_streaming_async(
    argv: list[str],
    *,
    cwd: str,
    stdin_text: str | None = None,
    timeout_sec: int = 28800,
    on_pid: Callable[[int], None] | None = None,
    cancel_event: asyncio.Event | None = None,
    env: dict[str, str] | None = None,
    on_stdout_line: Callable[[str], Awaitable[None] | None] | None = None,
    on_stderr_line: Callable[[str], Awaitable[None] | None] | None = None,
    idle_timeout_sec: int | None = 1800,
    timeout_meta: dict[str, Any] | None = None,
) -> tuple[int | None, str, str, bool, bool, int]:
    """Run subprocess asynchronously while streaming stdout/stderr line-by-line."""
    t0 = time.monotonic()
    activity = [t0]

    def _touch() -> None:
        activity[0] = time.monotonic()
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        creationflags=creationflags,
    )
    if on_pid and proc.pid:
        with contextlib.suppress(Exception):
            on_pid(int(proc.pid))

    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    io_tasks: list[asyncio.Task[Any]] = [
        asyncio.create_task(_read_stream_lines(proc.stdout, stdout_chunks, on_stdout_line, _touch)),
        asyncio.create_task(_read_stream_lines(proc.stderr, stderr_chunks, on_stderr_line, _touch)),
        asyncio.create_task(proc.wait()),
    ]
    if stdin_text is not None:
        io_tasks.append(asyncio.create_task(_feed_stdin(proc.stdin, stdin_text.encode("utf-8"))))

    async def _await_all() -> None:
        await asyncio.gather(*io_tasks)

    all_task = asyncio.create_task(_await_all())
    cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None

    timed_out = False
    cancelled = False
    idle_limit = float(idle_timeout_sec) if idle_timeout_sec else 0.0
    deadline = t0 + float(timeout_sec)
    try:
        wait_set: set[asyncio.Task[Any]] = {all_task}
        if cancel_task is not None:
            wait_set.add(cancel_task)
        timeout_reason = "wall"
        while True:
            now = time.monotonic()
            wait_for = max(0.0, deadline - now)
            if idle_limit > 0:
                wait_for = min(wait_for, max(0.0, idle_limit - (now - activity[0])))
            done, pending = await asyncio.wait(
                wait_set,
                timeout=wait_for,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if done:
                break
            now = time.monotonic()
            if idle_limit > 0 and (now - activity[0]) >= idle_limit:
                timed_out, timeout_reason = True, "idle"
                break
            if now >= deadline:
                timed_out, timeout_reason = True, "wall"
                break
        if timeout_meta is not None:
            timeout_meta["reason"] = timeout_reason if timed_out else None
        if cancel_task is not None and cancel_task in done and all_task not in done:
            cancelled = True
            if proc.pid:
                await asyncio.to_thread(kill_process_tree, proc.pid)
            with contextlib.suppress(Exception):
                proc.kill()
        elif timed_out:
            if proc.pid:
                await asyncio.to_thread(kill_process_tree, proc.pid)
            with contextlib.suppress(Exception):
                proc.kill()

        for task in pending:
            if task is cancel_task:
                task.cancel()

        if timed_out or cancelled:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(all_task, timeout=3.0)
            if not all_task.done():
                for t in io_tasks:
                    if not t.done():
                        t.cancel()
                all_task.cancel()
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await all_task
        else:
            all_task.result()
    except Exception:
        if proc.pid:
            await asyncio.to_thread(kill_process_tree, proc.pid)
        for t in io_tasks:
            if not t.done():
                t.cancel()
        if not all_task.done():
            all_task.cancel()
        raise
    finally:
        if cancel_task is not None and not cancel_task.done():
            cancel_task.cancel()
        await _reap_proc(proc)

    duration_ms = int((time.monotonic() - t0) * 1000)
    stdout_s = b"".join(stdout_chunks).decode("utf-8", errors="replace") if stdout_chunks else ""
    stderr_s = b"".join(stderr_chunks).decode("utf-8", errors="replace") if stderr_chunks else ""
    return proc.returncode, stdout_s, stderr_s, timed_out, cancelled, duration_ms


class HarnessAdapter(ABC):
    harness: str
    supports_native_images: bool = False
    supports_session_resume: bool = False
    supports_model_switch: bool = False

    @abstractmethod
    async def probe(self) -> AdapterHealth: ...

    @abstractmethod
    async def run(self, req: RunRequest) -> RunResult: ...
