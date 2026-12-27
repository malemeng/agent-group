"""Abstract adapter interface and subprocess helper utilities."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import re
import subprocess
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Iterable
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
    # Resolved vault credentials are held in memory only; never include them in repr/logs.
    vault_api_key: str | None = field(default=None, repr=False)
    vault_api_key_state: str = "legacy"  # legacy | ok | denied
    vault_api_key_error: str = ""
    # Non-secret capability env (AGENT_GROUP_RUN_TOKEN) for the run's child processes.
    extra_env: dict[str, str] = field(default_factory=dict, repr=False)
    static_system_prompt: str = ""
    history_messages: list[dict[str, str]] = field(default_factory=list)
    on_pid: Callable[[int], None] | None = None
    on_stream: StreamCallback | None = None
    cancel_event: asyncio.Event | None = None
    budget_report: dict[str, Any] | None = None
    on_argv_built: Callable[[], None] | None = None
    ephemeral: bool = False  # Plan, control and compaction must not save a native session.


_SAFE_CHILD_ENV = {
    # Windows / OS basics required by CLI harnesses (case-insensitive matching below).
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE", "OS",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER",
    "PROCESSOR_LEVEL", "PROCESSOR_REVISION", "COMPUTERNAME", "LOGONSERVER",
    "USERNAME", "USERDOMAIN", "USERPROFILE", "HOME", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR", "PUBLIC", "ALLUSERSPROFILE",
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432",
    "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "COMMONPROGRAMW6432",
    "SESSIONNAME", "DRIVERDATA", "PSMODULEPATH", "POWERSHELL_DISTRIBUTION_CHANNEL",
    # Unix basics
    "SHELL", "LOGNAME", "TERM", "LANG", "LC_ALL", "LC_CTYPE", "COLORTERM",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
    # Runtime toolchain config (non-secret paths)
    "NVM_HOME", "NVM_SYMLINK", "PNPM_HOME", "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "PYTHONUTF8", "PYTHONIOENCODING",
    # Proxy / CA configuration (no secrets; URLs may still carry tokens but host env already owns them)
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
}


def build_child_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a minimal whitelisted child environment plus explicit capability vars.

    Host secrets such as AGENT_GROUP_VAULT_ADMIN_TOKEN, OPENAI_API_KEY or arbitrary
    unrelated env vars are never inherited by CLI harness subprocesses.
    """
    out: dict[str, str] = {}
    for key, value in os.environ.items():
        up = key.upper()
        if up in _SAFE_CHILD_ENV or up.startswith("LC_") or up.startswith("XDG_"):
            out[key] = value
    for key, value in (extra_env or {}).items():
        if not key or "\x00" in str(key) or "\x00" in str(value):
            continue
        out[str(key)] = str(value)
    return out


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
    # Explicit retry safety verdict (agy startup checks only; None/False defaults keep legacy regex).
    retryable_startup: bool = False
    retry_blocked: bool = False
    execution_started: bool = False
    auth_blocked: bool = False
    trace: list[dict[str, Any]] = field(default_factory=list)


_WIN_CMDLINE_UTF16_SAFE_LIMIT = 30000
_MIDDLE_OMISSION_MARKER = "\n\n[中间部分因命令行长度上限已省略]\n\n"
# Anchors that begin the protected tail of a member prompt: roundtable/admin hints
# and the final "请针对 #id 回复" instruction (see prompt_builder.build_member_prompt).
_TAIL_ANCHORS: tuple[str, ...] = (
    "\n请针对 #",
    "\n【圆桌互评】",
    "\n【群管理员主持】",
)
# Anchors that begin the trimmable history section (after the protected header,
# goal/workspace/gap/summary blocks). The head keeps everything up to and including it.
_HISTORY_HEAD_ANCHORS: tuple[str, ...] = (
    "\n\n【以下是你上次发言后的群内新消息】",
    "\n\n【最近群聊记录】",
)
# A real history message block starts at the beginning of a block (or the history
# section) with "[#id] sender (hop N)"; quoted text inside a body is not preceded by
# the "\n\n" block separator, and ids are further intersected with builder.kept_msg_ids.
_MESSAGE_HEADER_RE = re.compile(r"(?:(?<=\n\n)|^)\[#(\d+)\] [^\n]*?\(hop \d+\)")


class PromptBudgetError(ValueError):
    """Raised when mandatory prompt sections cannot fit the Windows command line."""


def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _layout_valid(prompt: str, layout: Any) -> bool:
    """True when ``layout`` records offsets computed for exactly this prompt."""
    if not isinstance(layout, dict):
        return False
    he = layout.get("head_end")
    ts = layout.get("tail_start")
    plen = layout.get("prompt_len")
    return (
        isinstance(he, int)
        and isinstance(ts, int)
        and isinstance(plen, int)
        and plen == len(prompt)
        and 0 <= he <= ts <= len(prompt)
        and isinstance(layout.get("message_spans"), list)
    )


def _split_prompt_sections(prompt: str, layout: Any = None) -> tuple[str, str, str]:
    """Split a rendered member prompt into (protected head, trimmable middle, protected tail).

    When the builder's content-free ``layout`` (head_end/tail_start/prompt_len offsets)
    matches this exact prompt, those offsets are used verbatim so quoted anchors inside
    message bodies (e.g. a message quoting ``【圆桌互评】``) cannot be mistaken for the
    real tail. Unknown prompt shapes fall back to anchor scanning: the head keeps the
    system header and any goal/workspace/gap/summary blocks up to the history label, the
    middle is the chat-history message blocks, and the tail keeps the leading
    roundtable/admin hints plus the final trigger instruction.
    """
    if _layout_valid(prompt, layout):
        return prompt[: layout["head_end"]], prompt[layout["head_end"] : layout["tail_start"]], prompt[layout["tail_start"] :]

    head_end = -1
    for anchor in _HISTORY_HEAD_ANCHORS:
        pos = prompt.find(anchor)
        if pos != -1 and (head_end == -1 or pos + len(anchor) < head_end):
            head_end = pos + len(anchor)
    if head_end == -1:
        sep = prompt.find("\n\n")
        head_end = sep if sep != -1 else prompt.find("\n")
        if head_end == -1:
            head_end = 0
        elif head_end > 0 and prompt[head_end:head_end + 2] == "\n\n":
            # keep the separator with the middle so head + middle + tail == prompt
            pass

    tail_start = len(prompt)
    for anchor in _TAIL_ANCHORS:
        pos = prompt.rfind(anchor)
        if pos != -1 and pos >= head_end:
            tail_start = min(tail_start, pos)
    if tail_start >= len(prompt):
        tail_start = len(prompt)
    head = prompt[:head_end]
    middle = prompt[head_end:tail_start]
    tail = prompt[tail_start:]
    return head, middle, tail


def _message_blocks(text: str) -> list[tuple[int, int, int]]:
    """Return ``(start, end_exclusive, msg_id)`` for complete history blocks in ``text``."""
    matches = list(_MESSAGE_HEADER_RE.finditer(text))
    blocks: list[tuple[int, int, int]] = []
    for i, m in enumerate(matches):
        start = m.start()
        if i + 1 < len(matches):
            end = max(start + 1, matches[i + 1].start() - 2)  # exclude the "\n\n" separator
        else:
            end = len(text)
        blocks.append((start, end, int(m.group(1))))
    return blocks


def cap_prompt_for_windows_argv(
    prompt: str,
    build_argv: Callable[[str], list[str]],
    *,
    max_raw_chars: int | None = None,
    max_cmdline_utf16: int = _WIN_CMDLINE_UTF16_SAFE_LIMIT,
    budget_report: dict[str, Any] | None = None,
    kept_msg_ids: Iterable[int] | None = None,
) -> str:
    """Fit a prompt into the Windows command line by trimming only middle history.

    The system header and trailing trigger/hint instructions are never cut. When the
    whole prompt does not fit, a middle omission marker is inserted and the largest
    suffix of the middle history that fits is kept. Raises ``PromptBudgetError`` if
    the protected head + tail alone cannot fit (instead of silently dropping them).

    When ``budget_report`` is a dict, a content-free ``report["argv"]`` summary is
    filled in. Omitted message ids are detected only for complete message blocks cut
    from the middle and are intersected with ``kept_msg_ids`` (or the ids recorded by
    ``report["builder"]``); a block cut mid-body is reported separately as
    ``partial_msg_id`` instead of being counted as fully omitted.
    """
    def argv_utf16(text: str) -> int:
        return _utf16_len(subprocess.list2cmdline(build_argv(text)))

    def fits(text: str) -> bool:
        # Every code point encodes to at least one UTF-16 unit, and argv adds overhead.
        if len(text) > max_cmdline_utf16:
            return False
        return argv_utf16(text) <= max_cmdline_utf16

    def ok(text: str) -> bool:
        if max_raw_chars is not None and len(text) > max_raw_chars:
            return False
        return fits(text)

    def allowed_message_ids() -> set[int] | None:
        if kept_msg_ids is not None:
            return {int(x) for x in kept_msg_ids}
        if isinstance(budget_report, dict):
            builder = budget_report.get("builder")
            if isinstance(builder, dict) and isinstance(builder.get("kept_msg_ids"), (list, tuple, set)):
                out: set[int] = set()
                for x in builder["kept_msg_ids"]:
                    try:
                        out.add(int(x))
                    except (TypeError, ValueError):
                        continue
                return out
        return None

    def write_report(
        *,
        result: str,
        truncated: bool,
        total_argv_utf16: int,
        omitted_ids: list[int],
        partial_id: int | None,
        marker_inserted: bool,
    ) -> None:
        if not isinstance(budget_report, dict):
            return
        allowed = allowed_message_ids()
        if allowed is not None:
            omitted_ids = [i for i in omitted_ids if i in allowed]
            if partial_id is not None and partial_id not in allowed:
                partial_id = None
        budget_report["argv"] = {
            "limit_utf16": max_cmdline_utf16,
            "truncated": truncated,
            "raw_prompt_chars": len(prompt),
            "kept_prompt_chars": len(result),
            "kept_argv_utf16": total_argv_utf16,
            "omitted_chars": len(prompt) - len(result),
            "omitted_msg_ids": sorted(set(omitted_ids)),
            "partial_msg_id": partial_id,
            "marker_inserted": marker_inserted,
        }

    if ok(prompt):
        write_report(
            result=prompt,
            truncated=False,
            total_argv_utf16=argv_utf16(prompt),
            omitted_ids=[],
            partial_id=None,
            marker_inserted=False,
        )
        return prompt

    layout: Any = budget_report.get("builder") if isinstance(budget_report, dict) else None
    layout_valid = _layout_valid(prompt, layout)
    head, middle, tail = _split_prompt_sections(prompt, layout)
    if middle and not middle.strip():
        # Only boundary whitespace between head and tail; nothing trimmable remains.
        middle = ""
        layout_valid = False
    marker = _MIDDLE_OMISSION_MARKER if middle else ""

    def compose(keep_len: int) -> str:
        if not middle:
            return head + tail
        if keep_len >= len(middle):
            return prompt
        if keep_len <= 0:
            return head + marker + tail
        return head + marker + middle[len(middle) - keep_len:] + tail

    protected = compose(0)
    if not ok(protected):
        detail_utf16 = argv_utf16(protected)
        raise PromptBudgetError(
            "提示词必要部分（系统头+尾部指令）无法放入命令行："
            f"{detail_utf16} UTF-16 单元 > 上限 {max_cmdline_utf16}"
            + (f"（或超过字符预算 {max_raw_chars}）" if max_raw_chars is not None else "")
        )

    # Binary search the largest kept suffix of the middle. Upper bound is capped by the
    # raw UTF-16 safety limit so giant prompts never build oversized candidate strings.
    lo, hi = 0, min(len(middle), max_cmdline_utf16)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if ok(compose(mid)):
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    result = compose(best)
    if not ok(result):
        # Escaping is not strictly monotonic for every quote/backslash boundary:
        # step down defensively until the real full-argv check passes.
        for cand in range(best - 1, -1, -1):
            trial = compose(cand)
            if ok(trial):
                result = trial
                best = cand
                break
        else:
            result = protected
            best = 0
    if not ok(result) or (tail and not result.endswith(tail)):
        raise PromptBudgetError(
            "提示词必要部分（系统头+尾部指令）无法放入命令行上限 "
            f"{max_cmdline_utf16} UTF-16 单元"
        )

    # Classify which complete message blocks were fully dropped vs cut mid-body.
    omitted_ids: list[int] = []
    partial_id: int | None = None
    if middle and best < len(middle):
        cut = len(middle) - best
        if layout_valid:
            # Exact spans recorded by the builder: immune to quoted anchors/fake ids
            # inside message bodies and to blocks cut in the middle of their text.
            cut_abs = len(head) + cut
            for item in layout["message_spans"]:
                try:
                    msg_id, start, end = int(item[0]), int(item[1]), int(item[2])
                except (TypeError, ValueError, IndexError):
                    continue
                if end <= cut_abs:
                    omitted_ids.append(msg_id)
                elif start < cut_abs < end:
                    partial_id = msg_id
        else:
            # Fallback for synthetic prompts without builder layout metadata.
            for start, end, msg_id in _message_blocks(middle):
                if end <= cut:
                    omitted_ids.append(msg_id)
                elif start < cut < end:
                    partial_id = msg_id
    write_report(
        result=result,
        truncated=result != prompt,
        total_argv_utf16=argv_utf16(result),
        omitted_ids=omitted_ids,
        partial_id=partial_id,
        marker_inserted=bool(middle) and best < len(middle),
    )
    return result


async def emit_stream(on_stream: StreamCallback | None, event: dict[str, Any]) -> None:
    """Invoke a sync or async streaming callback without failing the adapter run."""
    if on_stream is None:
        return
    with contextlib.suppress(Exception):
        result = on_stream(event)
        if inspect.isawaitable(result):
            await result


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
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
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
    if env is None:
        env = build_child_env()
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
    if env is None:
        env = build_child_env()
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
