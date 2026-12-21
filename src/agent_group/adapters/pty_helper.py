"""Lightweight Windows ConPTY helper (inspired by codex-antigravity-bridge)."""

from __future__ import annotations

import contextlib
import os
import re
import threading
import time

ANSI_RE = re.compile(
    r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))"
)


def clean_terminal_output(text: str) -> str:
    text = ANSI_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.strip()


def run_conpty(
    argv: list[str],
    cwd: str,
    timeout_seconds: float,
    *,
    cancel_event: threading.Event | None = None,
    on_pid: callable | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int | None, str, bool, bool]:
    """Run argv inside Windows ConPTY. Returns (exit_code, cleaned_text, timed_out, cancelled)."""
    from winpty import PtyProcess

    proc = PtyProcess.spawn(argv, cwd=cwd, env=env, dimensions=(40, 240))
    if on_pid and getattr(proc, "pid", None):
        with contextlib.suppress(Exception):
            on_pid(int(proc.pid))

    chunks: list[str] = []
    errors: list[str] = []

    def reader() -> None:
        drained_after_exit = False
        while True:
            try:
                chunk = proc.read(4096)
            except EOFError:
                break
            except Exception as exc:
                errors.append(f"[pty read error: {exc!r}]")
                break
            if chunk:
                chunks.append(chunk)
                drained_after_exit = False
                continue
            if not proc.isalive():
                if drained_after_exit:
                    break
                drained_after_exit = True

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()

    deadline = time.monotonic() + timeout_seconds
    timed_out = False
    cancelled = False
    while thread.is_alive():
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        if time.monotonic() >= deadline:
            timed_out = True
            break
        thread.join(0.15)

    if timed_out or cancelled:
        with contextlib.suppress(Exception):
            proc.terminate()
        time.sleep(0.3)
        if proc.isalive():
            with contextlib.suppress(Exception):
                proc.kill()
        thread.join(1.5)

    if proc.isalive():
        with contextlib.suppress(Exception):
            proc.wait()

    raw = "".join(chunks + errors)
    return proc.exitstatus, clean_terminal_output(raw), timed_out, cancelled
