"""Async worker scheduler with loop guard, per-member serialization, cancel, and fault isolation."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .actions import CONTROL_OPS, STOP_OPS, execute_actions, extract_actions, owner_stop_intent
from .adapters.agy import AgyAdapter
from .adapters.base import HarnessAdapter, RunRequest, RunResult
from .adapters.codex import CodexAdapter
from .adapters.dsh import DshAdapter
from .adapters.openai_compat import OpenAICompatAdapter
from .adapters.qoder_cli import QoderCliAdapter
from .bus import EventBus
from .config import AppSettings, DEFAULT_GLOBAL_CONCURRENCY, clamp_global_concurrency
from .models import AdapterHealth, Group, MemberView, Message, RunRecord, WorkerSession
from .prompt_builder import (
    build_member_prompt,
    build_stateless_chat_payload,
    build_summary_prompt,
    budget_history,
    utf16_units,
    compute_header_hash,
    compute_ws_tree_hash,
    select_window_messages,
)
from .router import effective_hop_limit, parse_mentions, resolve_smart_targets
from .prompt_meta import PromptMeta, STAGES
from .store import GroupStore, utc_now

logger = logging.getLogger(__name__)

_GOAL_SIGNAL_RE = re.compile(r"\[\[(GOAL_DONE|NEED_USER)\]\]")
_GOAL_START_RE = re.compile(r"\[\[GOAL_START:\s*(.*?)\s*\]\]", re.DOTALL)
_GOAL_PREFIX_RE = re.compile(r"^\s*(?:目标\s*[：:]|/goal(?:\s+|$))\s*(.+?)\s*$", re.IGNORECASE | re.DOTALL)
_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_CHOICES_OPEN_RE = re.compile(r"\[\[CHOICES\s*[:：]", re.IGNORECASE)
_CHOICE_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(选项\s*[A-Ha-h]|[A-Ha-h]\s*[.、:：)）]|\d+\s*[.、:：)）])\s*[:：]?\s*(.+?)\s*$"
)
_CHOICE_MAX_ITEMS = 8
_CHOICE_FALLBACK_MAX = 6
_CHOICE_MAX_LABEL = 60


class _AutoFlushError:
    """Sentinel: claim_deferred raised (distinct from empty/blocked None)."""


AUTO_FLUSH_ERROR = _AutoFlushError()


def _blank_line(line: str) -> str:
    return "".join("\r" if ch == "\r" else "\n" if ch == "\n" else " " for ch in line)


def _mask_inline_code(line: str) -> str:
    """Blank same-length inline code spans, including multi-backtick delimiters."""
    chars = list(line)
    n = len(chars)
    i = 0
    while i < n:
        if chars[i] != "`":
            i += 1
            continue
        j = i
        while j < n and chars[j] == "`":
            j += 1
        run = j - i
        found = None
        k = j
        while k < n:
            if chars[k] != "`":
                k += 1
                continue
            m = k
            while m < n and chars[m] == "`":
                m += 1
            if m - k == run:
                found = m
                break
            k = m
        if found is None:
            i = j
            continue
        for p in range(i, found):
            if chars[p] not in "\r\n":
                chars[p] = " "
        i = found
    return "".join(chars)


def _mask_code_spans(text: str) -> str:
    """Blank fenced (``` or ~~~) and inline (`...`, ``...``) code, preserving length/offsets."""
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in (text or "").splitlines(keepends=True):
        body = line.rstrip("\r\n")
        m = _FENCE_OPEN_RE.match(body)
        if m:
            marker = m.group(1)
            rest = m.group(2)
            if not fence_char:
                fence_char = marker[0]
                fence_len = len(marker)
                out.append(_blank_line(line))
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and not rest.strip():
                fence_char = ""
                fence_len = 0
                out.append(_blank_line(line))
                continue
        if fence_char:
            out.append(_blank_line(line))
            continue
        out.append(_mask_inline_code(line))
    return "".join(out)


def _strip_spans(raw: str, spans: list[tuple[int, int]]) -> str:
    if not spans:
        return raw
    pieces: list[str] = []
    pos = 0
    for start, end in sorted(spans):
        if start < pos:
            continue
        pieces.append(raw[pos:start])
        pos = end
    pieces.append(raw[pos:])
    cleaned = "".join(pieces)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def extract_goal_signal(text: str) -> tuple[str, Literal["done", "need_user"] | None]:
    """Strip [[GOAL_DONE]] / [[NEED_USER]] control tags and return (cleaned_text, signal).

    Tags mentioned inside fenced code blocks or inline code are ignored (so agents can
    discuss the tag syntax without accidentally pausing the goal).
    """
    raw = text or ""
    masked = _mask_code_spans(raw)
    matches = list(_GOAL_SIGNAL_RE.finditer(masked))
    if not matches:
        return raw, None
    last_token = matches[-1].group(1)
    signal: Literal["done", "need_user"] = "done" if last_token == "GOAL_DONE" else "need_user"
    cleaned = _strip_spans(raw, [(m.start(), m.end()) for m in matches])
    return cleaned, signal


def _clean_choice_text(value: object) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) > _CHOICE_MAX_LABEL:
        text = text[:_CHOICE_MAX_LABEL].rstrip()
    return text


def _normalize_choices(raw_items: list[object], *, limit: int) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in raw_items:
        if isinstance(raw, dict):
            label = _clean_choice_text(raw.get("label") or raw.get("text") or raw.get("title"))
            reply = _clean_choice_text(raw.get("reply") or raw.get("value") or raw.get("content") or label)
        else:
            label = _clean_choice_text(raw)
            reply = label
        if not label or not reply or label in seen:
            continue
        seen.add(label)
        items.append({"label": label, "reply": reply})
        if len(items) >= limit:
            break
    return items


def _parse_choice_line(prefix: str, body: str) -> tuple[str, object, str] | None:
    label = _clean_choice_text(body)
    if not label:
        return None
    if prefix.startswith("选项"):
        return ("letter", prefix[-1].upper(), label)
    if re.match(r"^[A-Ha-h]", prefix):
        return ("letter", prefix[0].upper(), label)
    num = re.match(r"^(\d+)", prefix)
    if num:
        value = int(num.group(1))
        if 1 <= value <= _CHOICE_FALLBACK_MAX:
            return ("number", value, label)
    return None


def _fallback_choices(text: str) -> list[dict[str, str]]:
    """Extract consecutive option A/B/C or 1./2./3. lines from the first valid list.

    Items must appear as consecutive lines starting at A or 1 and strictly increasing;
    a blank line, non-option line or out-of-order item ends the list (no cross-paragraph
    dictionary merging). Fenced code is skipped; inline code inside a label is preserved.
    """
    in_fence = False
    fence_char = ""
    fence_len = 0
    started_kind = ""
    expected: object = None
    labels: list[str] = []
    for raw_line in (text or "").splitlines():
        fm = _FENCE_OPEN_RE.match(raw_line)
        if fm:
            if started_kind:
                # A fenced code block inside an already-started option list ends that list.
                break
            marker = fm.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and not fm.group(2).strip():
                in_fence = False
            continue
        if in_fence:
            continue
        if not started_kind:
            if not raw_line.strip():
                continue
            m = _CHOICE_LINE_RE.match(raw_line)
            if not m:
                continue
            parsed = _parse_choice_line(m.group(1).strip(), m.group(2).strip())
            if not parsed:
                continue
            kind, key, label = parsed
            if (kind == "letter" and key == "A") or (kind == "number" and key == 1):
                started_kind = kind
                labels.append(label)
                expected = "B" if kind == "letter" else 2
            continue
        if not raw_line.strip():
            break
        m = _CHOICE_LINE_RE.match(raw_line)
        if not m:
            break
        parsed = _parse_choice_line(m.group(1).strip(), m.group(2).strip())
        if not parsed:
            break
        kind, key, label = parsed
        if kind != started_kind or key != expected:
            break
        labels.append(label)
        if len(labels) >= _CHOICE_FALLBACK_MAX:
            break
        expected = chr(ord(str(expected)) + 1) if kind == "letter" else int(expected) + 1
    if len(labels) < 2:
        return []
    return [{"label": label, "reply": label} for label in labels]


def _locate_choices_tags(raw: str, masked: str) -> list[tuple[int, int, str]]:
    """Locate [[CHOICES: ...]] tags; JSON arrays may themselves contain nested brackets."""
    tags: list[tuple[int, int, str]] = []
    cursor = 0
    for m in _CHOICES_OPEN_RE.finditer(masked):
        if m.start() < cursor:
            continue
        pos = m.end()
        j = pos
        while j < len(raw) and raw[j] in " \t\r\n":
            j += 1
        if j < len(raw) and raw[j] == "[":
            try:
                loaded, consumed = json.JSONDecoder().raw_decode(raw[j:])
            except ValueError:
                loaded, consumed = None, 0
            if isinstance(loaded, list) and consumed:
                k = j + consumed
                while k < len(raw) and raw[k] in " \t\r\n":
                    k += 1
                if raw.startswith("]]", k):
                    tags.append((m.start(), k + 2, raw[j:k]))
                    cursor = k + 2
                    continue
        close = raw.find("]]", pos)
        if close == -1:
            continue
        tags.append((m.start(), close + 2, raw[pos:close]))
        cursor = close + 2
    return tags


def extract_choices(text: str, *, goal_signal: str | None = None) -> tuple[str, list[dict[str, str]]]:
    """Parse [[CHOICES: ...]] into clickable owner choices and strip the control tag.

    Supports vertical-bar separated labels or a JSON array; falls back to explicit
    option/numbered lists only when the reply carried [[NEED_USER]].
    """
    raw = text or ""
    masked = _mask_code_spans(raw)
    tags = _locate_choices_tags(raw, masked)
    if tags:
        cleaned = _strip_spans(raw, [(start, end) for start, end, _ in tags])
        content = tags[-1][2].strip()
        raw_items: list[object] | None = None
        if content.startswith("["):
            try:
                loaded = json.loads(content)
                if isinstance(loaded, list):
                    raw_items = list(loaded)
            except (ValueError, TypeError):
                raw_items = None
        if raw_items is None:
            raw_items = re.split(r"[|｜]", content)
        items = _normalize_choices(raw_items, limit=_CHOICE_MAX_ITEMS)
        if len(items) < 2:
            items = []
        return cleaned, items
    if goal_signal == "need_user":
        items = _normalize_choices(list(_fallback_choices(raw)), limit=_CHOICE_FALLBACK_MAX)
        return raw, items if len(items) >= 2 else []
    return raw, []


def extract_goal_start(text: str) -> tuple[str, str | None]:
    """Strip [[GOAL_START: <title>]] tag and return (cleaned_text, title_or_none)."""
    raw = text or ""
    matches = list(_GOAL_START_RE.finditer(raw))
    if not matches:
        return raw, None
    raw_title = " ".join((matches[-1].group(1) or "").split()).strip()
    title = raw_title[:120].strip() if raw_title else None
    cleaned = _GOAL_START_RE.sub("", raw)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, title


_TRACE_KIND_ENUM = {"thinking", "tool", "error", "status"}
_TRACE_STATUS_ENUM = {"running", "done", "error"}
_TRACE_KIND_TITLE = {"thinking": "思考", "tool": "工具调用", "error": "错误", "status": "状态"}
_SAFE_PHASE_LABELS = {
    "启动中", "思考中", "工具调用", "执行中", "完成", "失败", "已取消", "等待中", "超时",
}
_NONTERMINAL_PHASE_LABELS = {"启动中", "思考中", "工具调用", "执行中", "等待中"}
_TERMINAL_PHASE_LABELS = {"完成", "失败", "已取消", "超时"}


def _safe_phase_label(value: Any, *, done: bool = False) -> str:
    """Map any adapter-supplied phase to a fixed server-side safe label.

    Non-terminal events (done is not True) must never map to a terminal label
    ("完成/失败/已取消/超时"), otherwise the frontend might remove the live bubble mid-run.
    """
    raw = str(value or "").strip()
    low = raw.lower()
    is_tool = ("工具" in raw or "调用" in raw or "tool" in low or "call" in low)
    is_think = ("思考" in raw or "think" in low)
    if not done:
        if raw in _NONTERMINAL_PHASE_LABELS:
            return raw
        # Mid-run "思考完成…" / "工具完成/失败…" are per-step progress, not run terminal states.
        if is_tool:
            return "工具调用"
        if is_think:
            return "思考中"
        if "等待" in raw or "整理" in raw or "总结" in raw or "wait" in low or "summary" in low:
            return "等待中"
        if "启动" in raw or "初始化" in raw or "回退" in raw or "start" in low:
            return "启动中"
        return "执行中"
    # Terminal event allowed only when payload explicitly carries done=True.
    if raw in _SAFE_PHASE_LABELS:
        return raw
    if "取消" in raw or "cancel" in low:
        return "已取消"
    if "超时" in raw or "timeout" in low:
        return "超时"
    if "失败" in raw or "错误" in raw or "error" in low or "fail" in low:
        return "失败"
    if "完成" in raw or "结束" in raw or "done" in low:
        return "完成"
    if is_tool:
        return "工具调用"
    if is_think:
        return "思考中"
    if "等待" in raw or "整理" in raw or "总结" in raw or "wait" in low or "summary" in low:
        return "等待中"
    if "启动" in raw or "初始化" in raw or "回退" in raw or "start" in low:
        return "启动中"
    return "完成"


def _safe_trace_entry(item: dict[str, Any], step_id: str) -> dict[str, Any]:
    kind = str(item.get("kind") or "").strip().lower()
    if kind not in _TRACE_KIND_ENUM:
        kind = "status"
    status = str(item.get("status") or "").strip().lower()
    if status not in _TRACE_STATUS_ENUM:
        status = "running"
    entry: dict[str, Any] = {
        "id": step_id,
        "kind": kind,
        "status": status,
        "title": _TRACE_KIND_TITLE[kind],
    }
    dur = item.get("duration_ms")
    if isinstance(dur, (int, float)) and not isinstance(dur, bool):
        try:
            if dur == dur and abs(float(dur)) < 1e12:
                entry["duration_ms"] = int(max(0.0, float(dur)))
        except Exception:
            pass
    return entry


def _safe_trace_struct(trace: Any) -> list[dict[str, Any]]:
    """Server-generated structural-only trace (no free text, no adapter-controlled ids)."""
    out: list[dict[str, Any]] = []
    if not isinstance(trace, list):
        return out
    for idx, item in enumerate(trace, start=1):
        if not isinstance(item, dict):
            continue
        out.append(_safe_trace_entry(item, f"step-{idx}"))
    return out


@dataclass(slots=True)
class ActiveRunHandle:
    run_id: str
    group_id: str
    member_id: str
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    progress_at: float | None = None
    reported: bool = False
    warned_at: float | None = None
    stall_stop_at: float | None = None
    stop_unconfirmed: bool = False
    stopped_by_admin: str | None = None
    control: bool = False
    priority: int = 0
    queued_at: float = field(default_factory=time.monotonic)
    phase: str = "启动中"
    steps: int = 0
    turn_lock: asyncio.Lock | None = None
    turn_role: str = "normal"
    burst_ids: tuple[int, ...] = ()


class GroupScheduler:
    """Orchestrates message dispatch, @mention relays, cancellations, and summaries."""

    def __init__(
        self,
        settings: AppSettings,
        store: GroupStore,
        bus: EventBus,
        adapters: dict[str, HarnessAdapter] | None = None,
        *,
        vault: Any | None = None,
        file_pipe: Any | None = None,
    ):
        self.settings = settings
        self.store = store
        self.bus = bus
        self.vault = vault
        self.file_pipe = file_pipe
        self.adapters: dict[str, HarnessAdapter] = adapters or {
            "agy": AgyAdapter(),
            "dsh": DshAdapter(),
            "codex": CodexAdapter(),
            "qoder_cli": QoderCliAdapter(),
            "openai_compat": OpenAICompatAdapter(),
        }
        # Dynamic global concurrency gate: DB runtime setting > env/config > default 6.
        stored_concurrency = None
        try:
            stored_concurrency = store.get_setting("global_concurrency")
        except Exception:
            logger.exception("Failed to load persisted global concurrency")
        initial_slots = stored_concurrency if stored_concurrency is not None else settings.global_concurrency
        self._max_slots = clamp_global_concurrency(initial_slots)
        self._active_slots = 0
        self._slot_cond = asyncio.Condition()
        self._admin_waiters = 0
        self._transferring: set[str] = set()
        self._admin_slots = 0
        self._member_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._active_runs: dict[str, ActiveRunHandle] = {}
        self._member_runs: dict[tuple[str, str], dict[str, str]] = {}
        self._member_status: dict[tuple[str, str], tuple[str, str | None]] = {}
        self._health_cache: dict[str, AdapterHealth] = {}
        self._compact_tasks: dict[str, asyncio.Task] = {}
        self._compaction_closed = False
        self._summary_cooldown: dict[str, tuple[float, int]] = {}
        self._summary_backoff_until: dict[str, float] = {}
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._auto_flush_tasks: dict[str, asyncio.Task[None]] = {}
        self._auto_inflight: set[asyncio.Task[None]] = set()
        self._auto_window_start: dict[str, float] = {}
        self._burst_ids: dict[int, tuple[int, ...]] = {}
        self._typing_until: dict[str, float] = {}
        self._draft_leases: dict[tuple[str,str], float] = {}
        self._draft_reviews: dict[str, asyncio.Task] = {}
        # Serializes auto-flush claim/dispatch against goal resume/extend decisions per group.
        self._auto_group_locks: dict[str, asyncio.Lock] = {}
        # Last auto batch outcome: (trigger_msg_id, dispatched member ids), for concurrent resume checks.
        self._auto_last_result: dict[str, tuple[int, list[str]]] = {}
        # Bumped on every claimed auto batch; goal resume/extend compares before/after lock.
        self._auto_flush_gen: dict[str, int] = {}

    def _supports_kwarg(self, fn: Any, name: str) -> bool:
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return False
        if name in sig.parameters:
            return True
        return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())

    def _update_run_compat(self, run_id: str, **kwargs: Any) -> RunRecord | None:
        if "cache_read_tokens" in kwargs and not self._supports_kwarg(self.store.update_run, "cache_read_tokens"):
            kwargs = {k: v for k, v in kwargs.items() if k != "cache_read_tokens"}
        return self.store.update_run(run_id, **kwargs)

    def _advance_cursor_compat(self, group_id: str, member_id: str, **kwargs: Any) -> Any:
        filtered = dict(kwargs)
        opt_keys = (
            "header_hash",
            "ws_tree_hash",
            "clear_hashes",
            "expected_epoch",
            "harness",
            "last_model",
            "workspace_path",
            "inc_turns",
            "last_input_tokens",
            "add_input_tokens",
            "add_output_tokens",
            "last_reset_reason",
        )
        for opt_key in opt_keys:
            if opt_key in filtered and not self._supports_kwarg(self.store.advance_cursor, opt_key):
                filtered.pop(opt_key, None)
        return self.store.advance_cursor(group_id, member_id, **filtered)

    async def _publish_session_updated(self, group_id: str, member_id: str) -> None:
        ws = self.store.get_worker_session(group_id, member_id)
        if ws is not None:
            await self.bus.publish("session_updated", ws.model_dump(), group_id=group_id)

    def _compute_cache_hit_rate(self, input_tokens: int | None, cache_read_tokens: int | None) -> float | None:
        if cache_read_tokens is None or input_tokens is None or input_tokens <= 0:
            return None
        return round(min(1.0, max(0.0, cache_read_tokens / input_tokens)), 4)

    def _persist_message_metadata(self, message_id: int, metadata: dict[str, Any]) -> None:
        """Persist updated metadata JSON onto an existing message without altering store.py."""
        updater = getattr(self.store, "update_message_metadata", None)
        if callable(updater):
            updater(message_id, metadata)
            return
        tx = getattr(self.store, "_tx", None)
        if not callable(tx):
            return
        import json as _json

        try:
            with tx() as conn:
                conn.execute(
                    "UPDATE messages SET metadata_json = ? WHERE id = ?",
                    (_json.dumps(metadata, ensure_ascii=False), message_id),
                )
        except Exception:
            logger.exception("Failed to persist metadata for message %s", message_id)

    def _get_member_lock(self, group_id: str, member_id: str) -> asyncio.Lock:
        key = (group_id, member_id)
        if key not in self._member_locks:
            self._member_locks[key] = asyncio.Lock()
        return self._member_locks[key]

    # ── Dynamic global concurrency gate ──────────────────────────────────────
    def get_global_concurrency(self) -> int:
        return self._max_slots

    def get_active_slots(self) -> int:
        return self._active_slots

    async def set_global_concurrency(self, value: Any, *, persist: bool = True) -> int:
        """Hot-update the global slot limit without replacing the gate object.

        The new value is persisted BEFORE touching runtime state, so a failed DB write
        leaves memory and storage consistent. Raising the limit wakes queued runs
        immediately; lowering it never interrupts in-flight runs and simply prevents
        new acquisitions until usage drops below it.
        """
        new_value = clamp_global_concurrency(value, default=self._max_slots)
        if persist:
            self.store.set_setting("global_concurrency", new_value)
        self._max_slots = new_value
        await self._notify_slot_waiters()
        return self._max_slots

    async def _notify_slot_waiters(self) -> None:
        async with self._slot_cond:
            self._slot_cond.notify_all()

    def _wake_slot_waiters(self) -> None:
        """Sync-context best-effort wake-up (e.g. cleanup/cancel helpers)."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._spawn(self._notify_slot_waiters())

    def _slot_role(self, gid: str, mid: str, *, summary: bool = False) -> str:
        group = self.store.get_group(gid)
        if not group or not group.admin_member_id or group.trigger_mode != "smart":
            return "normal"
        admin, _ = self._resolve_usable_admin(group)
        if not admin:
            return "normal"
        return "admin" if not summary and mid == admin.id else "worker"

    def _reserved_slots(self, role):
        # At 3+ slots keep a lane for follow-ups even while the admin is working.
        return int(role == "worker" and self._max_slots > 1
                   and (self._max_slots >= 3 or not self._admin_slots))

    @asynccontextmanager
    async def _job_turn(self, h, lock, role):
        """Order ready jobs across members without preempting an active writer."""
        def eligible(j):
            if j.cancel_event.is_set() or j.turn_lock is None or j.turn_lock.locked():
                return False
            reserve = self._reserved_slots(j.turn_role)
            return self._active_slots < self._max_slots - reserve

        def next_job():
            return min((j for j in self._active_runs.values() if eligible(j)),
                       key=lambda j: (not j.control, j.turn_role != "admin", -j.priority, j.queued_at),
                       default=None)
        h.turn_lock, h.turn_role = lock, role
        held = False
        try:
            async with self._slot_cond:
                while not h.cancel_event.is_set():
                    if h.run_id not in self._active_runs:
                        h.cancel_event.set()
                        break
                    if next_job() is h:
                        # lock is free, acquire before yielding to another job.
                        await lock.acquire()
                        held = True
                        break
                    try:
                        await asyncio.wait_for(self._slot_cond.wait(), timeout=1)
                    except asyncio.TimeoutError:
                        pass
            h.turn_lock = None
            yield
        finally:
            h.turn_lock = None
            if held:
                lock.release()
            await self._notify_slot_waiters()

    def progress_report(self, gid, exclude=None):
        now = time.monotonic()
        lines = []
        for h in self._active_runs.values():
            if h.group_id != gid or h.run_id == exclude:
                continue
            status = self._member_runs.get((gid,h.member_id), {}).get(h.run_id)
            if not status:
                continue
            elapsed = int(now - h.queued_at)
            if h.cancel_event.is_set():
                info = "停止请求待确认"
            elif status == "queued":
                info = f"排队 {elapsed} 秒 · 优先级 {h.priority}"
            else:
                age = int(now - (h.progress_at or h.queued_at))
                info = f"{h.phase} · 已用 {elapsed} 秒 · {h.steps} 步 · {age} 秒无新进展"
            lines.append(f"{h.run_id} · {h.member_id} · {info}")
        return "\n".join(lines) or "本会话没有正在执行或排队的任务。"

    async def manage_task(self, gid, admin, action):
        group = self.store.get_group(gid)
        if not group or not admin or group.admin_member_id != admin or action.get("group_id",gid) != gid:
            raise ValueError("只能由当前管理员管理本会话的任务")
        op = action["op"]
        if op == "progress":
            report = self.progress_report(gid)
            recent = self.store.recent_failed_jobs(gid)
            if recent:
                report += "\n近期失败 / 超时（最近 5 项）：\n" + "\n".join(
                    f"{rid} · {mid} · {'超时' if status=='timeout' else '失败'} · 原消息 #{msg_id}"
                    for rid,mid,status,msg_id in recent)
            return report
        if op == "clear_queue":
            mid = str(action.get("member_id","")).lstrip("@")
            if not mid or mid==admin or not self.store.get_member_view(gid,mid):
                raise ValueError("请指定本会话的普通成员")
            ids = [rid for rid,st in self._member_runs.get((gid,mid),{}).items() if st=="queued"]
            count = 0
            for rid in ids:
                h = self._active_runs.get(rid)
                if h and not h.cancel_event.is_set() and self.store.get_run(rid).status=="queued":
                    h.stopped_by_admin = admin
                    h.cancel_event.set()
                    count += 1
            await self._notify_slot_waiters()
            return f"已请求清理 {mid} 的 {count} 个排队任务，未打断在执行的任务。"
        rid = str(action.get("run_id","")).strip()
        old = self.store.get_run(rid)
        if (not old or old.group_id!=gid or not old.trigger_msg_id or old.trigger_msg_id<=self.store.context_floor(gid)
                or old.chain_id.startswith("watch-") or old.roundtable_hint):
            raise ValueError("请选择本会话当前上下文内的普通任务")
        h = self._active_runs.get(rid)
        if op == "prioritize":
            value = str(action.get("priority","high"))
            if value not in ("high","normal","low") or old.status!="queued" or not h or h.cancel_event.is_set():
                raise ValueError("只能调整仍在排队的任务，优先级 high / normal / low")
            h.priority = {"high":1,"normal":0,"low":-1}[value]
            await self._notify_slot_waiters()
            return f"{rid} 排队优先级已改为 {value}，不抢占执行中的任务。"
        if group.plan_mode or group.paused or self.store.thread_info(gid)["archived"]:
            raise ValueError("暂停或归档的会话不能启动新任务")
        msg = self.store.get_message(old.trigger_msg_id)
        if not msg or msg.group_id!=gid or msg.deleted or msg.msg_type!="chat":
            raise ValueError("原始任务消息不存在或不可用")
        if self.store.has_live_successor(gid,rid):
            raise ValueError("已有执行中或成功的接手/重试任务，未重复派发")
        if op == "retry_task":
            if rid in self._transferring:
                raise ValueError("任务正在转交")
            if old.status not in ("failed","timeout","cancelled"):
                raise ValueError("只能重试失败、超时或取消的任务")
            new = await self.retry_run(rid)
            if not new:
                raise ValueError("当前无法重试，请检查原成员")
            return f"重试任务 {new.id} · {new.member_id}"
        if op != "handoff":
            raise ValueError("未知管理操作")
        target = str(action.get("member_id","")).strip().lstrip("@")
        member = self.store.get_member_view(gid,target)
        if not member or not member.effective_enabled or member.adapter_type!="cli_worker" or target in (old.member_id,admin):
            raise ValueError("请指定其他可用的执行成员")
        if old.status=="succeeded" or self.store.find_active_run(gid,target,msg.id):
            raise ValueError("原任务已完成，或目标成员已在处理同一任务")
        if rid in self._transferring:
            raise ValueError("该任务正在交接")
        self._transferring.add(rid)
        try:
            progress = f"{h.phase}，共 {h.steps} 步" if h else old.status
            if old.status in ("running","queued"):
                if not h or not h.task or h.task is asyncio.current_task():
                    raise ValueError("无法确认原任务的停止状态")
                h.stopped_by_admin = admin
                await self.cancel_run(rid)
                # Never start a replacement while the old worker may still write.
                finished, _ = await asyncio.wait([h.task],timeout=5)
                if not finished:
                    raise ValueError("原任务尚未确认停止，未派发接手任务")
            current = self.store.get_group(gid)
            original = self.store.get_run(rid)
            member = self.store.get_member_view(gid,target)
            latest = self.store.get_message(msg.id)
            if (not current or current.admin_member_id!=admin or current.paused or self.store.thread_info(gid)["archived"]
                    or not original or original.status not in ("cancelled","failed","timeout")
                    or not member or not member.effective_enabled or member.adapter_type!="cli_worker"
                    or not latest or latest.deleted or latest.id<=self.store.context_floor(gid)
                    or self.store.has_live_successor(gid,rid)
                    or self.store.find_active_run(gid,target,msg.id) or self.store.find_active_run(gid,old.member_id,msg.id)):
                raise ValueError("交接条件已变化，未重复派发")
            note = self.store._redact_text(str(action.get("note","")).strip()[:1200])
            hint = (f"接手 {old.member_id} 的任务 {rid}，原消息 #{msg.id}。最后状态：{progress}。"
                    f"交接说明：{note or '无'}。先核实已有产物和副作用，再继续剩余工作，不要重复提交。")
            run = self.store.create_run(group_id=gid,member_id=target,trigger_msg_id=msg.id,
                chain_id=old.chain_id,hop=old.hop,model_used=member.effective_model,
                retry_of_run_id=rid,admin_review_hint=hint)
            handle = ActiveRunHandle(run.id,gid,target)
            self._active_runs[run.id] = handle
            await self.bus.publish("run_updated",run.model_dump(),group_id=gid)
            await self._enqueue_member_run(gid,target,run.id)
            handle.task = self._spawn(self._execute_run(run.id,msg.id,handle,admin_review_hint=hint))
            return f"原任务 {rid} 已结束，接手任务 {run.id} 已派给 {target}。"
        finally:
            self._transferring.discard(rid)

    async def _owner_command(self, group, msg) -> bool:
        """Exact local commands never wait for an LLM or consume a concurrency slot."""
        if msg.sender_type != "human" or msg.sender_id != "user" or not group.admin_member_id:
            return False
        text = msg.content.strip()
        if not text.startswith("/"):
            return False
        words = text.split()
        verb = words[0]
        ops = {"/进度":"progress", "/清队":"clear_queue", "/重试":"retry_task",
               "/优先":"prioritize","/延后":"prioritize","/转交":"handoff",
               "/停止":"stop_members"}
        if verb not in ops:
            return False
        admin, reason = self._resolve_usable_admin(group)
        if not admin:
            await self._notify_admin_unavailable(group, reason or "管理员不可用")
            return True
        action = {"op":ops[verb]}
        if verb == "/停止" and len(words)>1:
            if len(words)==2 and words[1].startswith("run-"):
                rid = words[1]
                requested = self._request_single_stop(group.id,admin.id,rid)
                summary = f"已请求打断 {rid}，其他任务保留。" if requested else "本会话没有可打断的对应成员任务。"
                await self._stall_notice(group.id,summary,"owner_stop_run",[rid] if requested else [])
                return True
            if words[1:] == ["全部"]:
                action["op"] = "stop_all"
            else:
                action["member_ids"] = words[1:]
        elif verb=="/进度" and len(words)==1:
            pass
        elif verb=="/清队" and len(words)==2:
            action["member_id"] = words[1]
        elif verb=="/转交" and len(words)>=3:
            action.update(run_id=words[1],member_id=words[2],note=" ".join(words[3:]))
        elif verb in ("/优先","/延后","/重试") and len(words)==2:
            action.update(run_id=words[1],priority="low" if verb=="/延后" else "high")
        else:
            action = {"op":"命令格式错误，请检查任务编号和成员"}
        await execute_actions(self, group.id, [action], admin_member_id=admin.id,
                              latest_human_text=text, chain_id=msg.chain_id,trigger_msg_id=msg.id)
        return True

    def _worker_snapshot(self, gid: str, admin: str) -> str:
        lines = []
        now = time.monotonic()
        for h in self._active_runs.values():
            if h.group_id != gid or h.member_id == admin or h.cancel_event.is_set():
                continue
            status = self._member_runs.get((gid,h.member_id), {}).get(h.run_id)
            if status == "running" and h.progress_at is not None:
                lines.append(f"{h.member_id}：执行中，距上次可见进展 {int(now-h.progress_at)} 秒")
            elif status == "queued":
                lines.append(f"{h.member_id}：排队中")
        return "；".join(lines[:16])

    def _request_single_stop(self, group_id: str, admin_id: str, rid: str, *, automatic=False) -> bool:
        """Never turn a single-run cancellation into a member-wide one."""
        h = self._active_runs.get(rid)
        if (not h or h.group_id != group_id or h.member_id == admin_id
                or h.control or h.cancel_event.is_set()):
            return False
        run = self.store.get_run(rid)
        if (not run or run.group_id != group_id or run.member_id != h.member_id
                or run.status not in ("running", "queued")):
            return False
        if automatic and (run.status != "running" or run.trigger_msg_id is None
                          or run.roundtable_hint or run.chain_id.startswith(("watch-", "plan-", "sum-"))):
            return False
        h.stopped_by_admin = admin_id
        if automatic:
            h.stall_stop_at = time.monotonic()
        h.cancel_event.set()
        self._wake_slot_waiters()
        return True

    async def _stall_notice(self, gid, text, reason, ids):
        msg = self.store.append_message(group_id=gid, sender_id="system", sender_type="system",
            msg_type="system", chain_id="watch-"+uuid.uuid4().hex[:12], content=text,
            metadata={"reason":reason, "run_ids":ids})
        await self.bus.publish("message", msg.model_dump(), group_id=gid)
        return msg

    async def check_stalled_workers(self) -> None:
        """Two stages: report first; only an explicit per-thread limit authorizes stopping."""
        now = time.monotonic()
        stalled: dict[str, list[ActiveRunHandle]] = {}
        for h in list(self._active_runs.values()):
            if h.stall_stop_at is not None and not h.stop_unconfirmed and now-h.stall_stop_at >= 30:
                h.stop_unconfirmed = True
                run = self.store.get_run(h.run_id)
                if run and run.status == "running":
                    await self._stall_notice(h.group_id,
                        f"{h.member_id} 的 {h.run_id} 停止请求已发出 30 秒，仍未确认停止。请检查工作栏，避免重复派发。",
                        "stall_unconfirmed", [h.run_id])
            if (h.progress_at is not None and not h.control and not h.cancel_event.is_set()
                    and now - h.progress_at >= 300 and (not h.reported or h.warned_at is not None)):
                stalled.setdefault(h.group_id, []).append(h)
        for gid, handles in stalled.items():
            group = self.store.get_group(gid)
            if (not group or group.plan_mode or not group.admin_member_id or group.paused or group.pending_action_json
                    or group.admin_mode != "proactive" or group.trigger_mode != "smart"
                    or group.goal_status in ("paused","waiting_user") or self.store.thread_info(gid)["archived"]):
                continue
            admin, _ = self._resolve_usable_admin(group)
            if not admin:
                continue
            minutes = group.stall_minutes
            warn, stopped = [], []
            for h in handles:
                if (h.member_id == admin.id or h.cancel_event.is_set()
                        or self._member_runs.get((gid,h.member_id), {}).get(h.run_id) != "running"
                        or now-h.progress_at < 300):
                    continue
                if not h.reported:
                    h.reported = True
                    h.warned_at = now if minutes else None
                    warn.append(h)
                elif (minutes in (10,15,30,60) and h.warned_at is not None
                      and now-h.warned_at >= 60 and now-h.progress_at >= minutes*60
                      and self._request_single_stop(gid,admin.id,h.run_id,automatic=True)):
                    stopped.append(h)
            if stopped:
                names = "、".join(f"{h.member_id}（{h.run_id}）" for h in stopped)
                await self._stall_notice(gid, f"管理员巡检：{names} 连续 {minutes} 分钟无新进展，已请求打断，等待确认。排队任务保留。",
                                         "stall_stop", [h.run_id for h in stopped])
            if not warn:
                continue
            names = "、".join(f"{h.member_id}（{h.run_id}）" for h in warn)
            policy = f"连续无进展达 {minutes} 分钟后将请求打断。" if minutes else "当前仅提醒，不自动打断。"
            notice = await self._stall_notice(gid, f"进度巡检：{names} 已超过 5 分钟没有可见进展。{policy}",
                                              "worker_stall", [h.run_id for h in warn])
            if (any(j.control and j.group_id == gid for j in self._active_runs.values())
                    or self.store.list_pending_deferred(gid) or self._active_slots >= self._max_slots):
                continue
            await self._dispatch_goal_admin(gid, notice.id, chain_id=notice.chain_id, hop=1,
                hint="这是进度巡检。仅报告运行状态，未输出不等于失败。" + policy +
                     "系统按会话设置处理超时，不要自行调用工具、派单、重试或取消。", report_only=True)

    async def _acquire_slot(self, cancel_event: asyncio.Event | None = None, *, role: str = "normal") -> bool:
        """Wait for a global slot; cancels promptly when cancel_event is set."""
        async with self._slot_cond:
            priority = role == "admin"
            if priority:
                self._admin_waiters += 1
            try:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        return False
                    # Managed workers leave the last slot available for the admin.
                    # A user-configured hard cap (including one) is never exceeded.
                    reserve = self._reserved_slots(role)
                    if (priority or not self._admin_waiters) and self._active_slots < self._max_slots - reserve:
                        self._active_slots += 1
                        if priority:
                            self._admin_slots += 1
                        return True
                    await self._slot_cond.wait()
            finally:
                if priority:
                    self._admin_waiters -= 1
                    self._slot_cond.notify_all()

    async def _release_slot(self, *, role: str = "normal") -> None:
        async with self._slot_cond:
            if role == "admin":
                self._admin_slots -= 1
            if self._active_slots > 0:
                self._active_slots -= 1
            self._slot_cond.notify_all()

    @asynccontextmanager
    async def _slot_gate(self, cancel_event: asyncio.Event | None = None, *, role: str = "normal"):
        acquired = await self._acquire_slot(cancel_event, role=role)
        try:
            yield acquired
        finally:
            if acquired:
                await self._release_slot(role=role)

    def cleanup_group(self, group_id: str) -> None:
        """Cancel active runs and evict per-group lock/status caches when a group is deleted."""
        self._summary_cooldown.pop(group_id, None)
        for handle in list(self._active_runs.values()):
            if handle.group_id == group_id:
                handle.cancel_event.set()
        self._wake_slot_waiters()
        for key in [k for k in self._member_locks if k[0] == group_id]:
            self._member_locks.pop(key, None)
        for key in [k for k in self._member_status if k[0] == group_id]:
            self._member_status.pop(key, None)
        for key in [k for k in self._member_runs if k[0] == group_id]:
            self._member_runs.pop(key, None)

    def _is_goal_active(self, group: Any) -> bool:
        return bool(
            group
            and getattr(group, "active_goal", None)
            and getattr(group, "goal_status", "idle") == "running"
            and not group.paused
        )

    def _resolve_usable_admin(self, group: Any) -> tuple[MemberView | None, str | None]:
        admin_id = getattr(group, "admin_member_id", None)
        if not admin_id:
            return None, "当前群尚未任命群管理员"
        view = self.store.get_member_view(group.id, admin_id)
        if not view:
            return None, f"群管理员 @{admin_id} 不在当前群聊中"
        if not view.effective_enabled:
            return None, f"群管理员 @{admin_id} 已被禁用"
        if view.adapter_type != "cli_worker":
            return None, f"群管理员 @{admin_id} 不是可自动运行的 Worker"
        return view, None

    async def _notify_admin_unavailable(self, group: Any, reason: str) -> None:
        if self._is_goal_active(group):
            updated = self.store.update_goal_state(group.id, goal_status="waiting_user", paused=True)
            content = f"⚠️ 群管理员不可用：{reason}；目标已暂停，请群主重新任命或启用管理员后回复继续。"
            meta = {"reason": "admin_unavailable", "goal_status": "waiting_user"}
        else:
            updated = None
            content = f"⚠️ 群管理员不可用：{reason}；请群主重新任命或启用管理员。"
            meta = {"reason": "admin_unavailable"}
        sys_msg = self.store.append_message(
            group_id=group.id,
            sender_id="system",
            sender_type="system",
            msg_type="system",
            content=content,
            chain_id=f"adm-warn-{uuid.uuid4().hex[:6]}",
            hop=0,
            metadata=meta,
        )
        await self.bus.publish("message", sys_msg.model_dump(), group_id=group.id)
        if updated is not None:
            await self.bus.publish("group_updated", updated.model_dump(), group_id=group.id)

    _TRANSIENT_ERR_RE = re.compile(
        r"(?:\bHTTP[/ ]?(?:429|500|502|503|504)\b|"
        r"\bstatus(?:[ _]?code)?\s*[:=]\s*(?:429|500|502|503|504)\b|"
        r"\b(?:429|500|502|503|504)\s+(?:too many requests|internal server error|bad gateway|service unavailable|gateway timeout)\b|"
        r"rate[ _-]?limit(?:ed|ing)?|too many requests|econnreset|etimedout|"
        r"connection (?:reset|refused|reset by peer)|network (?:error|unreachable|is unreachable)|"
        r"temporarily unavailable|服务暂时不可用|网关错误|连接被重置|网络异常|限流)",
        re.IGNORECASE,
    )

    def _is_recoverable_failure(self, res: Any) -> bool:
        # Explicit adapter verdict wins: never replay after execution started, auth/model/unknown
        # failures; allow only pre-execution startup transient retries flagged by the adapter.
        if getattr(res, "retry_blocked", False):
            return False
        if getattr(res, "retryable_startup", False):
            return True
        if getattr(res, "execution_started", False):
            return False
        tail = (getattr(res, "stderr_text", "") or "")[-800:]
        text = f"{getattr(res, 'error_summary', None) or ''}\n{tail}"
        return bool(self._TRANSIENT_ERR_RE.search(text))

    async def _notify_admin_on_failure(
        self,
        group: Any,
        member: MemberView,
        trigger_msg: Message,
        run: RunRecord,
        res: Any,
        *,
        run_session_epoch: int,
        failure_msg_id: int | None = None,
    ) -> None:
        """Tell the admin about a final failure, guarded against stale goal/session epochs."""
        if group.plan_mode or member.id == getattr(group, "admin_member_id", None):
            return
        cur = self.store.get_group(group.id)
        if not cur:
            return
        if int(getattr(cur, "goal_epoch", 0) or 0) != int(getattr(group, "goal_epoch", 0) or 0):
            return
        ws_now = self.store.get_worker_session(group.id, member.id)
        if int(getattr(ws_now, "session_epoch", 0) or 0) != run_session_epoch:
            return
        goal_active = self._is_goal_active(cur)
        if not goal_active and (
            getattr(cur, "paused", False)
            or getattr(cur, "admin_mode", "proactive") != "proactive"
            or bool(getattr(cur, "admin_converged", False))
        ):
            return
        admin, _reason = self._resolve_usable_admin(cur)
        if admin is None:
            return
        target_msg_id = failure_msg_id if failure_msg_id is not None else trigger_msg.id
        hint = (
            f"成员 @{member.id} 在处理 #{target_msg_id} 时最终失败（任务 {run.id}）：{getattr(res, 'error_summary', None) or '执行失败'}。\n"
            "请审阅当前进展并决定：重试/改派其他成员/说明阻塞等待群主拍板；不要擅自重放有副作用的操作。"
        )
        await self._dispatch_goal_admin(
            cur.id,
            target_msg_id,
            chain_id=run.chain_id,
            hop=run.hop + 1,
            hint=hint,
        )

    async def _extend_for_next(self, group: Group, msg: Message) -> Group | None:
        """Called only when an actual worker or reviewer is ready for the next turn."""
        goal = self._is_goal_active(group)
        if not group.auto_extend_limit or group.paused or msg.sender_type != "agent":
            return group
        if (group.goal_round < group.goal_max_rounds if goal else msg.hop < effective_hop_limit(group)):
            return group
        updated = self.store.try_auto_extend(group, goal=goal, next_hop=msg.hop+1)
        if updated:
            cap = updated.goal_max_rounds if goal else effective_hop_limit(updated)
            added = cap-group.goal_max_rounds if goal else 6
            used = updated.goal_extensions if goal else updated.relay_extensions
            label = "长程目标" if goal else "自动接力"
            notice = self.store.append_message(
                group_id=group.id, sender_id="system", sender_type="system", msg_type="system",
                content=f"{label}自动续轮 +{added}，上限 {cap} 轮（已用 {used}/{updated.auto_extend_limit} 次）。",
                chain_id=msg.chain_id, hop=msg.hop,
                metadata={"reason":"auto_extend","goal":goal,"added":added,"trigger_msg_id":msg.id})
            await self.bus.publish("message", notice.model_dump(), group_id=group.id)
            await self.bus.publish("group_updated", updated.model_dump(), group_id=group.id)
        fresh = self.store.get_group(group.id)
        if not fresh or fresh.paused or fresh.goal_epoch != group.goal_epoch or fresh.pending_action_json:
            return None
        if fresh.goal_status != group.goal_status:
            return None
        return fresh

    async def _pause_goal_for_cap(
        self,
        group_id: str,
        *,
        chain_id: str,
        hop: int,
        trigger_msg_id: int | None = None,
    ) -> bool:
        cur = self.store.get_group(group_id)
        if not cur or not self._is_goal_active(cur):
            return False
        updated = self.store.update_goal_state(group_id, goal_status="paused", paused=True)
        if not updated:
            return False
        sys_msg = self.store.append_message(
            group_id=group_id,
            sender_id="system",
            sender_type="system",
            msg_type="system",
            content=f"🎯 已达目标托管上限 ({updated.goal_round}/{updated.goal_max_rounds} 轮)，点击「继续 +60 轮」可延续。",
            chain_id=chain_id,
            hop=hop,
            metadata={
                "reason": "goal_max_rounds",
                "goal_round": updated.goal_round,
                "goal_max_rounds": updated.goal_max_rounds,
                "trigger_msg_id": trigger_msg_id,
            },
        )
        await self.bus.publish("message", sys_msg.model_dump(), group_id=group_id)
        await self.bus.publish("group_updated", updated.model_dump(), group_id=group_id)
        return True

    async def _dispatch_goal_admin(
        self,
        group_id: str,
        trigger_msg_id: int,
        *,
        chain_id: str,
        hop: int,
        hint: str,
        report_only: bool = False,
    ) -> RunRecord | None:
        group = self.store.get_group(group_id)
        if not group:
            return None
        if not report_only and hint and "[[CHOICES" not in hint.upper():
            hint = (
                hint
                + "\n如需群主拍板：末尾附 [[NEED_USER]]，并紧跟一行 [[CHOICES: 推荐项 | 备选项 | ...]]"
                "（2–8 个短标签，推荐项放第 1；系统会渲染为可点选按钮）。"
            )
        admin_member, reason = self._resolve_usable_admin(group)
        if admin_member is None:
            await self._notify_admin_unavailable(group, reason or "管理员不可用")
            return None
        existing = self.store.find_active_run(group_id, admin_member.id, trigger_msg_id)
        if existing is not None:
            return existing
        run = self.store.create_run(
            group_id=group_id,
            member_id=admin_member.id,
            trigger_msg_id=trigger_msg_id,
            chain_id=chain_id,
            hop=hop,
            model_used=admin_member.effective_model,
            admin_review_hint=hint,
        )
        handle = ActiveRunHandle(run_id=run.id, group_id=group_id, member_id=admin_member.id,
            control=bool(self._member_runs.get((group_id,admin_member.id)) and
                         (run.chain_id.startswith(("watch-", "nudge-")) or (run.trigger_msg_id and getattr(self.store.get_message(run.trigger_msg_id),"sender_type","") in ("error","human")))))
        self._active_runs[run.id] = handle
        await self.bus.publish("run_updated", run.model_dump(), group_id=group_id)
        await self._enqueue_member_run(group_id, admin_member.id, run.id)
        handle.task = self._spawn(
            self._execute_run(
                run.id,
                trigger_msg_id,
                handle,
                skip_relay=report_only,
                admin_review_hint=hint,
            )
        )
        return run

    def get_runtime_status(self, group_id: str, member_id: str) -> tuple[str, str | None]:
        return self._member_status.get((group_id, member_id), ("idle", None))

    def enrich_member_views(self, group_id: str, views: list[MemberView]) -> list[MemberView]:
        for v in views:
            status, active_id = self.get_runtime_status(group_id, v.id)
            if v.adapter_type == "cli_worker":
                h = self._health_cache.get(v.harness)
                if h is not None and not h.available and status == "idle":
                    status = "unavailable"
            v.runtime_status = status
            v.active_run_id = active_id
        return views

    async def _set_member_status(self, group_id: str, member_id: str, status: str, active_run_id: str | None = None) -> None:
        self._member_status[(group_id, member_id)] = (status, active_run_id)
        await self.bus.publish(
            "member_status",
            {"group_id": group_id, "member_id": member_id, "status": status, "active_run_id": active_run_id},
            group_id=group_id,
        )

    async def _enqueue_member_run(self, group_id: str, member_id: str, run_id: str) -> None:
        key = (group_id, member_id)
        runs = self._member_runs.setdefault(key, {})
        runs[run_id] = "queued"
        running_id = next((rid for rid, st in runs.items() if st == "running"), None)
        if running_id is not None:
            # Do not overwrite an active "running" indicator with a queued run.
            return
        await self._set_member_status(group_id, member_id, "queued", run_id)

    async def _mark_member_run_running(self, group_id: str, member_id: str, run_id: str) -> None:
        key = (group_id, member_id)
        runs = self._member_runs.setdefault(key, {})
        runs[run_id] = "running"
        await self._set_member_status(group_id, member_id, "running", run_id)

    async def _finish_member_run(self, group_id: str, member_id: str, run_id: str, terminal_status: str = "idle") -> None:
        key = (group_id, member_id)
        runs = self._member_runs.get(key)
        if runs is not None:
            runs.pop(run_id, None)
            if runs:
                running_id = next((rid for rid, st in runs.items() if st == "running"), None)
                if running_id is not None:
                    await self._set_member_status(group_id, member_id, "running", running_id)
                    return
                next_queued = next(iter(runs.keys()))
                await self._set_member_status(group_id, member_id, "queued", next_queued)
                return
            self._member_runs.pop(key, None)
        await self._set_member_status(group_id, member_id, terminal_status, None)

    async def probe_all(self) -> list[AdapterHealth]:
        results = await asyncio.gather(*(a.probe() for a in self.adapters.values()), return_exceptions=True)
        health_list: list[AdapterHealth] = []
        for harness_name, res in zip(self.adapters.keys(), results):
            if isinstance(res, Exception):
                h = AdapterHealth(harness=harness_name, available=False, detail=f"探测异常: {res}")
            else:
                h = res
            self._health_cache[harness_name] = h
            health_list.append(h)
        return health_list

    def _spawn(self, coro) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _sanitize_trace(self, trace: Any) -> Any:
        """Final trace with vault enabled: conservative structural-only output only.

        No adapter-controlled id/title/detail/extra keys survive; values are server ids,
        strict kind/status enums, static per-kind titles and finite numeric durations.
        """
        if not trace or self.vault is None:
            return trace
        return _safe_trace_struct(trace)

    def _stream_trace_safe(self, trace: Any) -> list[dict[str, Any]]:
        """Live SSE trace: server ids + enum kind/status + numeric duration only."""
        if self.vault is None:
            return [dict(s) for s in trace if isinstance(s, dict)] if isinstance(trace, list) else []
        return _safe_trace_struct(trace)

    def _redact_result(self, res: RunResult) -> RunResult:
        if self.vault is None:
            return res
        try:
            red = self.vault.redactor
            res.text = red.redact_text(res.text)
            res.stdout_text = red.redact_text(res.stdout_text)
            res.stderr_text = red.redact_text(res.stderr_text)
            if res.error_summary is not None:
                res.error_summary = red.redact_text(res.error_summary)
            if res.trace:
                res.trace = self._sanitize_trace(res.trace)
        except Exception:
            from .vault import fail_closed_redact
            res.text = fail_closed_redact(res.text)
            res.stdout_text = fail_closed_redact(res.stdout_text)
            res.stderr_text = fail_closed_redact(res.stderr_text)
            if res.error_summary is not None:
                res.error_summary = fail_closed_redact(res.error_summary)
            res.trace = fail_closed_redact(res.trace)
        return res

    def _make_stream_emitter(self, run_id: str, group_id: str, member_id: str):
        """Return (on_stream_cb, emit_forced_cb) throttled to ~1 SSE event per 200ms.

        Always emits immediately when phase changes or any trace step starts/finishes/errors.
        Draft/trace text is redacted with a rolling tail so split secrets never leak.
        """
        run_t0 = time.monotonic()
        last_emit_ts = 0.0
        last_phase = ""
        last_draft = ""
        last_trace: list[dict[str, Any]] = []
        last_trace_sig: tuple[tuple[str, str], ...] = ()
        stream_red = self.vault.redactor.stream_redactor() if self.vault is not None else None
        raw_stream = ""
        safe_stream = ""
        trace_id_map: dict[str, str] = {}
        trace_seq = 0

        def _stable_live_trace(trace: Any) -> list[dict[str, Any]]:
            nonlocal trace_seq
            if self.vault is None:
                return [dict(s) for s in trace if isinstance(s, dict)] if isinstance(trace, list) else []
            out: list[dict[str, Any]] = []
            if not isinstance(trace, list):
                return out
            for idx, item in enumerate(trace):
                if not isinstance(item, dict):
                    continue
                raw_id = item.get("id")
                if isinstance(raw_id, str):
                    key = raw_id
                elif isinstance(raw_id, (int, float, bool)):
                    key = str(raw_id)
                else:
                    key = f"__idx_{idx}"
                sid = trace_id_map.get(key)
                if sid is None:
                    trace_seq += 1
                    sid = f"step-{trace_seq}"
                    trace_id_map[key] = sid
                out.append(_safe_trace_entry(item, sid))
            return out

        async def _emit(payload: dict[str, Any], *, force: bool = False) -> None:
            nonlocal last_emit_ts, last_phase, last_draft, last_trace, last_trace_sig
            nonlocal raw_stream, safe_stream
            now = time.monotonic()
            done_event = payload.get("done") is True
            phase = str(payload.get("phase") or last_phase or "")
            phase = _safe_phase_label(phase, done=done_event)
            if "draft_text" in payload and payload.get("draft_text") is not None:
                new_draft = str(payload["draft_text"])
                if stream_red is not None:
                    if new_draft.startswith(raw_stream):
                        delta = new_draft[len(raw_stream):]
                        if delta:
                            safe_stream += stream_red.feed(delta)
                    else:
                        stream_red.reset()
                        raw_stream = ""
                        safe_stream = stream_red.feed(new_draft) if new_draft else ""
                    raw_stream = new_draft
                    if payload.get("done"):
                        safe_stream += stream_red.flush()
                    draft_text = safe_stream
                else:
                    draft_text = new_draft
            else:
                draft_text = last_draft
            incoming_trace = payload.get("trace")
            if isinstance(incoming_trace, list):
                # Live trace: stable server-side id_map + structural fields only.
                cur_trace = _stable_live_trace(incoming_trace)
                cur_trace_sig = tuple((str(s.get("id") or ""), str(s.get("status") or "")) for s in cur_trace)
            else:
                cur_trace = last_trace
                cur_trace_sig = last_trace_sig

            handle = self._active_runs.get(run_id)
            if handle and (draft_text != last_draft or phase != last_phase or cur_trace_sig != last_trace_sig):
                handle.reported = False
                handle.warned_at = None
                handle.progress_at = now
                handle.phase = phase or "执行中"
                handle.steps = len(cur_trace)
            if not force:
                phase_changed = phase != last_phase
                trace_state_changed = cur_trace_sig != last_trace_sig
                if (now - last_emit_ts) < 0.2 and not phase_changed and not trace_state_changed:
                    last_draft = draft_text
                    last_trace = cur_trace
                    return
            last_emit_ts = now
            last_phase = phase
            last_draft = draft_text
            last_trace = cur_trace
            last_trace_sig = cur_trace_sig
            event_data: dict[str, Any] = {
                "run_id": run_id,
                "group_id": group_id,
                "member_id": member_id,
                "phase": phase,
                "draft_text": draft_text,
                "elapsed_ms": int((now - run_t0) * 1000),
            }
            if handle and handle.control:
                event_data["channel"] = "control"
            if cur_trace or isinstance(incoming_trace, list):
                event_data["trace"] = cur_trace
            if payload.get("done"):
                event_data["done"] = True
            await self.bus.publish("run_stream", event_data, group_id=group_id)

        async def _on_stream(payload: dict[str, Any]) -> None:
            await _emit(payload, force=False)

        async def _emit_forced(
            phase: str,
            *,
            draft_text: str = "",
            done: bool = False,
            trace: list[dict[str, Any]] | None = None,
        ) -> None:
            data: dict[str, Any] = {"phase": phase, "draft_text": draft_text, "done": done}
            if trace is not None:
                data["trace"] = trace
            await _emit(data, force=True)

        return _on_stream, _emit_forced

    PLAN_HARNESSES = frozenset({"agy", "codex", "openai_compat", "qoder_cli"})

    def planners(self, gid):
        return [m for m in self.store.list_group_members(gid)
                if m.adapter_type == "cli_worker" and m.effective_enabled
                and m.harness in self.PLAN_HARNESSES and m.harness in self.adapters]

    async def _plan_reply(self, group, msg, extra_mentions):
        if msg.sender_type != "human" or group.paused:
            return []
        members = self.planners(group.id)
        names = list(dict.fromkeys(x.lower() for x in [*msg.mentions, *(extra_mentions or [])]))
        if names:
            # Never silently substitute a different model for a requested member.
            targets, _ = resolve_smart_targets(names, msg.sender_id, "human", "mention", None, members)
        elif group.trigger_mode == "mention":
            return []
        else:
            admin = next((m for m in members if m.id == group.admin_member_id), None)
            targets = [admin] if admin else members[:1]
        if not targets:
            notice = self.store.append_message(group_id=group.id, sender_id="system", sender_type="system",
                msg_type="system", content="未找到支持计划模式的指定成员，请选择已启用的 Codex、Antigravity、Qoder CLI 或 OpenAI 兼容成员。",
                chain_id=msg.chain_id, hop=0)
            await self.bus.publish("message", notice.model_dump(), group_id=group.id)
            return []
        runs = []
        for target in targets:
            run = self.store.create_run(group_id=group.id, member_id=target.id, trigger_msg_id=msg.id,
                chain_id="plan-"+uuid.uuid4().hex[:12], hop=0, model_used=target.effective_model)
            h = ActiveRunHandle(run.id,group.id,target.id)
            h.burst_ids = self._burst_ids.get(msg.id, ())
            self._active_runs[run.id] = h
            await self.bus.publish("run_updated", run.model_dump(), group_id=group.id)
            await self._enqueue_member_run(group.id, target.id, run.id)
            h.task = self._spawn(self._execute_run(run.id, msg.id, h, skip_relay=True))
            runs.append(run)
        return runs

    @staticmethod
    def pause_recipient(group, sender_id, sender_type, mentions, content):
        """Manual relay pause is not a mute for the owner and administrator."""
        admin = group.admin_member_id
        if (not admin or group.pause_reason != "manual" or group.plan_mode
                or sender_type != "human" or sender_id != "user"):
            return None
        names = {name.lower() for name in mentions}
        if names == {admin.lower()} or (not names and group.trigger_mode != "mention"):
            return admin
        if group.trigger_mode == "smart" and owner_stop_intent(content):
            return admin
        return None

    async def _reply_during_pause(self, group, msg):
        admin, reason = self._resolve_usable_admin(group)
        expected = msg.metadata.get("pause_admin")
        if not admin or (expected and expected != admin.id):
            notice = self.store.append_message(group_id=group.id,sender_id="system",sender_type="system",
                msg_type="system",chain_id=msg.chain_id,content=reason or "管理员已变更，请重新发送。")
            await self.bus.publish("message",notice.model_dump(),group_id=group.id)
            return []
        run = self.store.create_run(group_id=group.id,member_id=admin.id,trigger_msg_id=msg.id,
            chain_id="paused-admin-"+uuid.uuid4().hex[:12],hop=0,model_used=admin.effective_model)
        h = ActiveRunHandle(run.id,group.id,admin.id,control=bool(self._member_runs.get((group.id,admin.id))))
        h.burst_ids = self._burst_ids.get(msg.id,())
        self._active_runs[run.id] = h
        await self.bus.publish("run_updated",run.model_dump(),group_id=group.id)
        await self._enqueue_member_run(group.id,admin.id,run.id)
        h.task = self._spawn(self._execute_run(run.id,msg.id,h,skip_relay=True))
        return [run]

    async def handle_new_message(
        self,
        msg: Message,
        *,
        force_relay: bool = False,
        extra_mentions: list[str] | None = None,
    ) -> list[RunRecord]:
        """Route a newly posted message to mentioned/smart cli_workers / notify mcp_live.

        ``extra_mentions`` lets a deferred batch ("continuous speech") route by the union of
        mentions from earlier messages without mutating the stored trigger message.
        """
        group = self.store.get_group(msg.group_id)
        if not group or msg.id <= self.store.context_floor(msg.group_id) or msg.deleted or msg.msg_type in ("system", "error", "summary"):
            return []
        if group.plan_mode:
            return await self._plan_reply(group, msg, extra_mentions)
        if msg.metadata.get("plan_mode") or msg.metadata.get("channel") == "plan":
            return []
        if await self._owner_command(group, msg):
            return []
        if group.pause_reason == "goal_paused":
            return []
        if msg.sender_type == "human" and (msg.metadata.get("pause_admin") or
                self.pause_recipient(group,msg.sender_id,msg.sender_type,msg.mentions,msg.content)):
            return await self._reply_during_pause(group,msg)
        if group.pause_reason == "manual":
            return []
        mentions = list(msg.mentions)
        for mention in extra_mentions or []:
            if mention not in mentions:
                mentions.append(mention)

        # In an owner stop request, @worker names the target, not a fresh assignment.
        if (msg.sender_type == "human" and group.admin_member_id and group.trigger_mode == "smart"
                and mentions and (owner_stop_intent(msg.content) or
                    re.search(r"^(?:请|帮我|把|将|让|给|管理员|@[\w.-]+|\s)*(?:转交|改派|移交|清空排队|优先执行|重试)(?:给|\s|@|run-)",msg.content))):
            mentions = [group.admin_member_id]

        if getattr(group, "admin_converged", False) and (
            msg.sender_type == "human"
            or (
                getattr(group, "admin_member_id", None)
                and any(str(m).lower() == str(group.admin_member_id).lower() for m in mentions)
            )
        ):
            updated_conv = self.store.set_admin_converged(group.id, False)
            if updated_conv is not None:
                group = updated_conv

        resumed_from_waiting = False
        if msg.sender_type == "human" and getattr(group, "goal_status", "idle") == "waiting_user":
            resumed = self.store.update_goal_state(group.id, goal_status="running", paused=False)
            if resumed:
                group = resumed
                resumed_from_waiting = True
                self.store.reset_goal_nudge(group.id)
                await self.bus.publish("group_updated", group.model_dump(), group_id=group.id)

        goal_active = self._is_goal_active(group)
        members = self.store.list_group_members(group.id)

        if (
            not resumed_from_waiting
            and msg.sender_type == "human"
            and getattr(group, "goal_status", "idle") in ("idle", "done")
        ):
            prefix_match = _GOAL_PREFIX_RE.match(msg.content or "")
            if prefix_match:
                goal_title = " ".join(prefix_match.group(1).split())[:120].strip()
                if goal_title:
                    enabled_cli = [m for m in members if m.adapter_type == "cli_worker" and m.effective_enabled]
                    chosen_admin = None
                    if group.admin_member_id:
                        chosen_admin = next((m for m in enabled_cli if m.id == group.admin_member_id), None)
                        if chosen_admin is None:
                            # Never silently swap an existing (but unusable) admin.
                            admin_view = self.store.get_member_view(group.id, group.admin_member_id)
                            why = (
                                "已被禁用或不是可自动运行的 Worker"
                                if admin_view
                                else "不在当前群聊中"
                            )
                            warn = self.store.append_message(
                                group_id=group.id,
                                sender_id="system",
                                sender_type="system",
                                msg_type="system",
                                content=f"⚠️ 当前群管理员 @{group.admin_member_id} 不可用（{why}），无法开启目标托管；请群主重新任命管理员后再试。",
                                chain_id=msg.chain_id,
                                hop=msg.hop,
                                metadata={"reason": "admin_unavailable_prefix", "trigger_msg_id": msg.id},
                            )
                            await self.bus.publish("message", warn.model_dump(), group_id=group.id)
                            return []
                    elif enabled_cli:
                        chosen_admin = enabled_cli[0]
                        appoint = self.store.append_message(
                            group_id=group.id,
                            sender_id="system",
                            sender_type="system",
                            msg_type="system",
                            content=f"👑 自动任命 @{chosen_admin.id} 为群管理员以承接目标托管",
                            chain_id=msg.chain_id,
                            hop=msg.hop,
                            metadata={"reason": "admin_auto_appoint", "member_id": chosen_admin.id},
                        )
                        await self.bus.publish("message", appoint.model_dump(), group_id=group.id)
                    if chosen_admin is not None:
                        started = self.store.set_group_goal(
                            group.id,
                            goal_title,
                            max_rounds=120,
                            admin_member_id=chosen_admin.id,
                        )
                        if started:
                            group = started
                            goal_active = True
                            self.store.reset_goal_nudge(group.id)
                            sys_msg = self.store.append_message(
                                group_id=group.id,
                                sender_id="system",
                                sender_type="system",
                                msg_type="system",
                                content=f"🎯 已自动开启目标托管：{goal_title}",
                                chain_id=msg.chain_id,
                                hop=msg.hop,
                                metadata={"reason": "goal_auto_start_prefix", "goal_max_rounds": 120},
                            )
                            await self.bus.publish("group_updated", group.model_dump(), group_id=group.id)
                            await self.bus.publish("message", sys_msg.model_dump(), group_id=group.id)
                            if not mentions:
                                hint = (
                                    f"群主已通过快捷前缀开启长程目标托管（上限 120 轮）：{goal_title}\n"
                                    f"请立即针对 #{msg.id} 拆解并推进，本轮严格三选一：\n"
                                    "1. 用 `@成员id` 派发具体下一步任务；\n"
                                    "2. 遇真实决策阻塞末尾附 `[[NEED_USER]]`；\n"
                                    "3. 已达成并验证末尾附 `[[GOAL_DONE]]`。"
                                )
                                run = await self._dispatch_goal_admin(
                                    group.id,
                                    msg.id,
                                    chain_id=msg.chain_id,
                                    hop=msg.hop + 1,
                                    hint=hint,
                                )
                                return [run] if run else []

        if resumed_from_waiting and not mentions and group.admin_member_id:
            admin_view = next(
                (
                    m
                    for m in members
                    if m.id == group.admin_member_id and m.effective_enabled and m.adapter_type == "cli_worker"
                ),
                None,
            )
            if admin_view is not None:
                hint = (
                    f"群主已回复你的求助（#{msg.id}）。请结合群主指示继续自主推进目标：\n"
                    "- 用 `@成员id` 派发具体下一步任务；\n"
                    "- 若仍缺关键决策/密钥，请末尾附 `[[NEED_USER]]`；\n"
                    "- 若目标已全部达成并验证，请给出总结并在末尾附 `[[GOAL_DONE]]`。"
                )
                run = await self._dispatch_goal_admin(
                    group.id,
                    msg.id,
                    chain_id=msg.chain_id,
                    hop=msg.hop + 1,
                    hint=hint,
                )
                return [run] if run else []

        trigger_mode = getattr(group, "trigger_mode", None) or "mention"
        if msg.sender_type == "human" and not mentions and trigger_mode == "smart" and group.admin_member_id:
            admin, reason = self._resolve_usable_admin(group)
            if not admin:
                await self._notify_admin_unavailable(group, reason or "管理员不可用")
                return []
        last_agent_id = (
            self.store.get_last_agent_sender(group.id)
            if msg.sender_type == "human" and not mentions and hasattr(self.store, "get_last_agent_sender")
            else None
        )
        cli_targets, mcp_notified = resolve_smart_targets(
            mentions,
            msg.sender_id,
            msg.sender_type,
            trigger_mode,
            last_agent_id,
            members,
            admin_member_id=getattr(group, "admin_member_id", None),
        )

        if mcp_notified:
            await self.bus.publish(
                "mcp_mention",
                {
                    "group_id": group.id,
                    "message_id": msg.id,
                    "targets": [m.id for m in mcp_notified],
                },
                group_id=group.id,
            )

        if not cli_targets:
            return []

        if group.paused and not force_relay:
            return []

        next_hop = msg.hop + 1
        if not force_relay:
            group = await self._extend_for_next(group, msg)
            if group is None:
                return []
        if goal_active:
            if msg.sender_type == "agent" and group.goal_round >= group.goal_max_rounds and not force_relay:
                await self._pause_goal_for_cap(
                    group.id,
                    chain_id=msg.chain_id,
                    hop=msg.hop,
                    trigger_msg_id=msg.id,
                )
                return []
        else:
            limit = effective_hop_limit(group)
            if msg.sender_type == "agent" and next_hop > limit and not force_relay:
                did_pause = self.store.pause_group_for_hop_limit(group.id, msg.id)
                if not did_pause:
                    return []
                sys_msg = self.store.append_message(
                    group_id=group.id,
                    sender_id="system",
                    sender_type="system",
                    msg_type="system",
                    content=f"已达到自动接力上限（{limit} 轮），接力已自动暂停。点击「继续 (+6 轮)」可恢复讨论。",
                    chain_id=msg.chain_id,
                    hop=msg.hop,
                    metadata={"reason": "hop_limit", "limit": limit, "trigger_msg_id": msg.id},
                )
                await self.bus.publish("message", sys_msg.model_dump(), group_id=group.id)
                await self.bus.publish("group_updated", (self.store.get_group(group.id) or group).model_dump(), group_id=group.id)
                return []

        created_runs: list[RunRecord] = []
        for target in cli_targets:
            run = self.store.create_run(
                group_id=group.id,
                member_id=target.id,
                trigger_msg_id=msg.id,
                chain_id=msg.chain_id,
                hop=next_hop,
                model_used=target.effective_model,
            )
            created_runs.append(run)
            control = bool(target.id == group.admin_member_id and msg.sender_type == "human"
                           and self._member_runs.get((group.id, target.id)))
            if control and self._active_slots >= self._max_slots:
                notice = self.store.append_message(group_id=group.id,sender_type="system",sender_id="system",
                    msg_type="system",chain_id=msg.chain_id,reply_to_id=msg.id,
                    content="管理员已收到请求，当前并发位已满，将优先回复。可直接使用 /进度 或 /停止 成员ID。")
                await self.bus.publish("message",notice.model_dump(),group_id=group.id)
            handle = ActiveRunHandle(run_id=run.id, group_id=group.id, member_id=target.id, control=control)
            handle.burst_ids = self._burst_ids.get(msg.id, ())
            self._active_runs[run.id] = handle
            await self.bus.publish("run_updated", run.model_dump(), group_id=group.id)
            await self._enqueue_member_run(group.id, target.id, run.id)
            handle.task = self._spawn(self._execute_run(run.id, msg.id, handle))
        return created_runs

    async def retry_run(self, run_id: str) -> RunRecord | None:
        old = self.store.get_run(run_id)
        if not old or old.chain_id.startswith("plan-") or old.trigger_msg_id is None or old.trigger_msg_id <= self.store.context_floor(old.group_id):
            return None
        existing = self.store.find_active_run(old.group_id, old.member_id, old.trigger_msg_id)
        if existing is not None:
            return existing
        group = self.store.get_group(old.group_id)
        member = self.store.get_member_view(old.group_id, old.member_id)
        if not group or not member or not member.effective_enabled or member.adapter_type != "cli_worker":
            return None
        if not any(m.id == member.id for m in self.store.list_group_members(old.group_id)):
            return None
        run = self.store.create_run(
            group_id=old.group_id,
            member_id=old.member_id,
            trigger_msg_id=old.trigger_msg_id,
            chain_id=old.chain_id,
            hop=old.hop,
            model_used=member.effective_model,
            retry_of_run_id=old.id,
            admin_review_hint=old.admin_review_hint,
            roundtable_hint=old.roundtable_hint,
        )
        handle = ActiveRunHandle(run_id=run.id, group_id=old.group_id, member_id=old.member_id)
        self._active_runs[run.id] = handle
        await self.bus.publish("run_updated", run.model_dump(), group_id=old.group_id)
        await self._enqueue_member_run(old.group_id, old.member_id, run.id)
        handle.task = self._spawn(
            self._execute_run(
                run.id,
                old.trigger_msg_id,
                handle,
                admin_review_hint=old.admin_review_hint,
                roundtable_hint=old.roundtable_hint,
            )
        )
        return run

    async def cancel_run(self, run_id: str) -> bool:
        handle = self._active_runs.get(run_id)
        if not handle:
            return False
        handle.cancel_event.set()
        await self._notify_slot_waiters()
        return True

    async def cancel_member_runs(self, group_id: str, admin_id: str, members: set[str] | None) -> dict[str, list[str]]:
        """Signal only this conversation's existing jobs; never disable a member."""
        group = self.store.get_group(group_id)
        if not admin_id or not group or group.admin_member_id != admin_id:
            raise ValueError("管理员已变更，停止请求未执行")
        requested: dict[str, list[str]] = {}
        for rid, h in list(self._active_runs.items()):
            if h.group_id != group_id or h.member_id == admin_id or h.cancel_event.is_set():
                continue
            if members is not None and h.member_id not in members:
                continue
            record = self.store.get_run(rid)
            if not record or record.status not in ("queued", "running"):
                continue
            h.stopped_by_admin = admin_id
            h.cancel_event.set()
            requested.setdefault(h.member_id, []).append(rid)
        if requested:
            await self._notify_slot_waiters()
        return requested

    async def cancel_active_runs(self, group_id: str) -> list[str]:
        """Request cancellation of every active (queued/running) run in a group.

        Request semantics only: queued runs are marked cancelled when they reach the
        queue head before spawning; running runs are killed by their adapters.
        """
        requested: list[str] = []
        for run_id, handle in list(self._active_runs.items()):
            if handle.group_id == group_id:
                handle.cancel_event.set()
                requested.append(run_id)
        await self._notify_slot_waiters()
        return requested

    # ── Auto-batching ("natural conversation") ───────────────────────────────
    def speech_window(self, group_id: str) -> float:
        value = getattr(self.store, "get_setting", lambda _: None)("speech-window:" + group_id)
        return value if value in (0,2,5,10,20,30) else self.settings.auto_debounce_ms / 1000.0

    def speech_held(self, gid: str) -> bool:
        return self.speech_window(gid) == 0 and bool(self.store.list_pending_deferred(gid,auto_only=True))

    async def update_speech_window(self, gid: str, seconds: int | None):
        async with self._auto_group_lock(gid):
            self.cancel_auto_timer(gid)
            if seconds is None:
                return await self._flush_auto_locked(gid, finish=True)
            self.store.set_setting("speech-window:" + gid, seconds)
            if seconds and self.store.list_pending_deferred(gid,auto_only=True):
                self.schedule_auto_flush(gid)
            return None

    def note_draft(self, gid: str, client: str, active: bool):
        # Only a presence bit, scoped to this page and conversation. No draft text.
        now = time.monotonic()
        self.draft_active(gid)
        key = (gid, client)
        if active:
            self._draft_leases[key] = now + 15
        else:
            self._draft_leases.pop(key, None)
            if gid in self._auto_window_start:
                self.note_typing(gid)

    def draft_active(self, gid: str) -> bool:
        now = time.monotonic()
        for key, until in list(self._draft_leases.items()):
            if until <= now:
                self._draft_leases.pop(key, None)
        return any(group == gid for group, _ in self._draft_leases)

    async def _review_after_draft(self, msg, speaker):
        gid = msg.group_id
        try:
            while self.draft_active(gid):
                await asyncio.sleep(0.5)
            # New input supersedes the old review, not the submitted user turn.
            recent = self.store.context_messages(gid, limit=60, exclude_deleted=True)
            if any(m.id > msg.id and m.sender_type in ("human","agent") for m in recent):
                return
            if self.store.list_pending_deferred(gid) or not any(m.id == msg.id for m in recent):
                return
            await self._maybe_dispatch_admin_review(msg, speaker)
        finally:
            if self._draft_reviews.get(gid) is asyncio.current_task():
                self._draft_reviews.pop(gid,None)

    def note_typing(self, group_id: str) -> None:
        """Extend the quiet-window deadline while the owner is actively typing."""
        window = self.speech_window(group_id)
        if window > 0:
            self._typing_until[group_id] = time.monotonic() + max(window, self.settings.typing_hold_ms / 1000.0)

    def schedule_auto_flush(self, group_id: str, *, immediate: bool = False) -> None:
        """(Re)arm the per-group debounce task; the max-wait clock starts with the first message."""
        now = time.monotonic()
        if self.speech_window(group_id) == 0:
            return
        self._auto_window_start.setdefault(group_id, now)
        old = self._auto_flush_tasks.pop(group_id, None)
        if old is not None and not old.done():
            old.cancel()
        debounce = max(0.0, self.speech_window(group_id))
        max_wait = max(debounce, self.settings.auto_max_wait_ms / 1000.0)
        cap_left = max(0.0, self._auto_window_start[group_id] + max_wait - now)
        # Every reschedule still honours the cap measured from the FIRST pending message,
        # so a steady trickle of messages can never postpone the flush past max_wait.
        delay = 0.0 if immediate else min(debounce, cap_left)
        self._auto_flush_tasks[group_id] = self._spawn(self._auto_flush_loop(group_id, delay))

    async def _auto_flush_loop(self, group_id: str, delay: float) -> None:
        try:
            debounce = max(0.0, self.speech_window(group_id))
            cap_at = self._auto_window_start.get(group_id, time.monotonic()) + max(
                debounce, self.settings.auto_max_wait_ms / 1000.0
            )
            wait = max(0.0, delay)
            while True:
                cap_left = cap_at - time.monotonic()
                if wait > 0 and cap_left > 0:
                    await asyncio.sleep(min(wait, cap_left))
                if self.draft_active(group_id):
                    # An explicit unsent draft outranks the ordinary debounce cap.
                    await asyncio.sleep(0.5)
                    wait = 0
                    continue
                now = time.monotonic()
                typing_until = self._typing_until.get(group_id, 0.0)
                if now < cap_at and typing_until > now:
                    wait = max(0.0, min(typing_until, cap_at) - time.monotonic())
                    continue
                break
            # Leave the timer registry BEFORE flushing: a message sent while the batch is
            # already being dispatched must arm a fresh timer, never cancel the in-flight flush.
            self._auto_flush_tasks.pop(group_id, None)
            self._auto_window_start.pop(group_id, None)
            self._typing_until.pop(group_id, None)
            current = asyncio.current_task()
            if current is not None:
                self._auto_inflight.add(current)
            try:
                await self._flush_auto(group_id)
            finally:
                if current is not None:
                    self._auto_inflight.discard(current)
        finally:
            if self._auto_flush_tasks.get(group_id) is asyncio.current_task():
                self._auto_flush_tasks.pop(group_id, None)
                self._auto_window_start.pop(group_id, None)
                self._typing_until.pop(group_id, None)

    def cancel_queued_before(self, group_id: str, trigger_id: int) -> list[str]:
        """Drop still-queued runs of older human triggers when a newer batch lands.

        Returns their member ids so the caller can carry the @ mentions forward.
        Running runs and agent-relay queues are deliberately untouched.
        """
        carried: list[str] = []
        for run_id, handle in list(self._active_runs.items()):
            if handle.group_id != group_id:
                continue
            # A run the user already cancelled (cancel_event set, status may not have
            # flipped to cancelled yet) must NEVER be carried forward and resurrected.
            if handle.cancel_event.is_set():
                continue
            run = self.store.get_run(run_id)
            if not run or run.status != "queued" or run.trigger_msg_id is None:
                continue
            if run.trigger_msg_id >= trigger_id:
                continue
            trigger = self.store.get_message(run.trigger_msg_id)
            if not trigger or trigger.sender_type != "human":
                continue
            handle.cancel_event.set()
            if handle.member_id not in carried:
                carried.append(handle.member_id)
        if carried:
            self._wake_slot_waiters()
        return carried

    def _auto_group_lock(self, group_id: str) -> asyncio.Lock:
        lock = self._auto_group_locks.get(group_id)
        if lock is None:
            lock = asyncio.Lock()
            self._auto_group_locks[group_id] = lock
        return lock

    async def _flush_auto(self, group_id: str) -> list[RunRecord] | None:
        """Acquire the per-group dispatch lock and run one auto batch flush."""
        async with self._auto_group_lock(group_id):
            return await self._flush_auto_locked(group_id)

    async def _flush_auto_locked(self, group_id: str, *, finish: bool = False) -> list[RunRecord] | None | _AutoFlushError:
        """Claim auto-flagged pending messages and dispatch them as one batch.

        Caller must hold `_auto_group_lock(group_id)`. Returns None when nothing was
        claimed (empty or blocked), AUTO_FLUSH_ERROR when claiming failed (callers must
        not treat that as idle), otherwise the dispatches created for the batch
        (possibly empty if routing matched nobody).
        """
        if not finish and self.draft_active(group_id) and self.store.list_pending_deferred(group_id,auto_only=True):
            self.schedule_auto_flush(group_id)
            return AUTO_FLUSH_ERROR
        if not finish and self.speech_held(group_id):
            return None
        try:
            claimed, blocked = self.store.claim_deferred(group_id, auto_only=True)
        except Exception:
            logger.exception("Auto batch claim failed for group %s", group_id)
            return AUTO_FLUSH_ERROR
        if blocked or not claimed:
            # Paused groups keep the batch pending; a later resume/unpause re-arms the flush.
            return None
        group = self.store.get_group(group_id)
        if group and group.admin_member_id:
            # A fresh address is not a continuation of an older queued request.
            # Coalesce only adjacent messages addressed to the same recipients.
            def recipients(item):
                targets = set(item.mentions)
                if not targets and group.trigger_mode == "smart":
                    targets.add(group.admin_member_id.lower())
                return targets

            batches: list[list[Message]] = []
            for item in claimed:
                if (not batches or batches[-1][-1].metadata.get("pause_admin") != item.metadata.get("pause_admin")
                        or item.content.lstrip().startswith("/") or batches[-1][-1].content.lstrip().startswith("/")
                        or recipients(batches[-1][-1]) != recipients(item)):
                    batches.append([])
                batches[-1].append(item)
            result = []
            for batch in batches:
                result.extend(await self._dispatch_claimed(group_id, batch, []))
            return result
        return await self._dispatch_claimed(group_id, claimed, self.cancel_queued_before(group_id, claimed[-1].id))

    async def _dispatch_claimed(self, group_id: str, claimed: list[Message], carried: list[str]) -> list[RunRecord]:
        trigger = claimed[-1]
        union: list[str] = []
        for item in claimed:
            for mention in item.mentions:
                if mention not in union:
                    union.append(mention)
        for member_id in carried:
            if member_id not in union:
                union.append(member_id)
        extra = [m for m in union if m not in trigger.mentions]
        runs: list[RunRecord] = []
        try:
            if len(claimed)>1:
                self._burst_ids[trigger.id] = tuple(m.id for m in claimed)
            try:
                runs = await self.handle_new_message(trigger, extra_mentions=extra) or []
            finally:
                self._burst_ids.pop(trigger.id, None)
        except Exception as exc:
            logger.warning("Message %s: auto batch dispatch failed err_type=%s", trigger.id, type(exc).__name__)
            content = f"⚠️ 自动合批派发失败（消息 #{trigger.id}，{type(exc).__name__}）"
            if carried:
                content += "；已合并成员：" + " ".join(f"@{m}" for m in carried)
            content += "。请在工作栏确认任务状态，或重发消息重试。"
            try:
                notice = self.store.append_message(
                    group_id=group_id,
                    sender_id="system",
                    sender_type="system",
                    msg_type="system",
                    content=content,
                    chain_id=f"autoerr-{uuid.uuid4().hex[:6]}",
                    hop=0,
                    metadata={
                        "reason": "auto_dispatch_error",
                        "trigger_msg_id": trigger.id,
                        "carried_members": carried,
                        "err_type": type(exc).__name__,
                    },
                )
                await self.bus.publish("message", notice.model_dump(), group_id=group_id)
            except Exception:
                logger.exception("Failed to record auto dispatch error notice")
            try:
                runs = self.store.runs_for_dispatch(group_id, trigger.id, trigger.chain_id)
            except Exception:
                runs = []
        finally:
            try:
                fresh = self.store.get_group(group_id)
                if fresh:
                    await self.bus.publish("group_updated", fresh.model_dump(), group_id=group_id)
            except Exception:
                logger.exception("Failed to publish group_updated after auto flush")
        self._auto_last_result[group_id] = (trigger.id, [r.member_id for r in runs])
        self._auto_flush_gen[group_id] = self._auto_flush_gen.get(group_id, 0) + 1
        return list(runs)

    def cancel_auto_timer(self, group_id: str) -> None:
        """Cancel a not-yet-fired debounce timer (sleep phase only; never an in-flight flush)."""
        old = self._auto_flush_tasks.pop(group_id, None)
        if old is not None and not old.done():
            old.cancel()
        self._auto_window_start.pop(group_id, None)
        self._typing_until.pop(group_id, None)

    def kick_auto_pending(self, group_id: str) -> bool:
        """Flush auto-flagged pending messages now (e.g. after a manual pause was lifted)."""
        pending = self.store.list_pending_deferred(group_id, auto_only=True)
        if not pending:
            return False
        self.schedule_auto_flush(group_id, immediate=True)
        return True

    def clear_context(self, group_id: str, expected_id: int) -> int:
        if (self._group_has_active_runs(group_id) or self._auto_group_lock(group_id).locked()
                or group_id in self._compact_tasks):
            raise ValueError("群任务尚未结束，请稍后再试")
        marker = self.store.clear_context(group_id, expected_id)
        self._auto_last_result.pop(group_id, None)
        self._summary_cooldown.pop(group_id, None)
        self._summary_backoff_until.pop(group_id, None)
        return marker

    def _group_has_active_runs(self, group_id: str) -> bool:
        if any(handle.group_id == group_id for handle in self._active_runs.values()):
            return True
        try:
            return any(
                r.status in ("queued", "running")
                for r in self.store.list_runs(group_id, limit=40)
            )
        except Exception:
            return False

    def _resume_trigger_message(self, group_id: str, preferred_id: int | None = None) -> Message | None:
        if preferred_id is not None:
            preferred = self.store.get_message(preferred_id)
            if (
                preferred
                and preferred.id > self.store.context_floor(group_id)
                and not preferred.deleted
                and preferred.group_id == group_id
                and preferred.msg_type == "chat"
            ):
                return preferred
        recent = self.store.context_messages(group_id, limit=60)
        return next(
            (m for m in reversed(recent) if not m.deleted and m.msg_type == "chat"),
            None,
        ) or next((m for m in reversed(recent) if not m.deleted), None)

    async def resume_after_unpause(
        self,
        group_id: str,
        *,
        source: str,
        trigger_msg_id: int | None = None,
        gen_before: int | None = None,
    ) -> list[RunRecord]:
        """Continue a chain after a real pause→resume transition.

        Serialised with auto-batch timers and goal control via the per-group auto lock:
        flush pending once, replay a hop-limit trigger (continue-relay only), and only if
        nothing dispatched, fall back to a single admin nudge for eligible groups.
        ``gen_before`` must be sampled BEFORE the state change/publish when supplied so a
        timer that wins during event publishing is detected.
        """
        if gen_before is None:
            gen_before = self.auto_flush_gen(group_id)
        async with self._auto_group_lock(group_id):
            return await self._resume_after_unpause_locked(
                group_id,
                source=source,
                trigger_msg_id=trigger_msg_id,
                gen_before=gen_before,
            )

    def auto_flush_gen(self, group_id: str) -> int:
        return int(self._auto_flush_gen.get(group_id, 0) or 0)

    async def _resume_after_unpause_locked(
        self,
        group_id: str,
        *,
        source: str,
        trigger_msg_id: int | None,
        gen_before: int,
    ) -> list[RunRecord]:
        group = self.store.get_group(group_id)
        if not group or group.paused or group.pause_reason != "none":
            return []
        # Valid state change confirmed under lock: disarm any still-sleeping debounce timer
        # before flushing, matching control_goal resume/extend.
        self.cancel_auto_timer(group_id)
        if self.speech_held(group_id):
            return []
        flushed = await self._flush_auto_locked(group_id)
        if flushed is AUTO_FLUSH_ERROR:
            # Claim failed: state is unknown, never replay or fall back as if idle.
            return []
        if flushed:
            return list(flushed)
        if flushed is None and self._auto_flush_gen.get(group_id, 0) != gen_before:
            # A concurrent timer flush claimed & dispatched while we waited for the lock.
            last = self._auto_last_result.get(group_id)
            if last is not None and last[1]:
                trigger = self.store.get_message(last[0])
                if trigger is not None:
                    return list(self.store.runs_for_dispatch(group_id, last[0], trigger.chain_id))
                return []
        # Pending batch produced no run (or none existed). For continue-relay, replay the
        # paused trigger once under the same lock; a non-empty replay is already a dispatch.
        if source == "continue-relay":
            trigger_msg = self._resume_trigger_message(group_id, trigger_msg_id)
            if trigger_msg is not None:
                replayed = await self.handle_new_message(trigger_msg) or []
                if replayed:
                    return list(replayed)
        # Fallback eligibility is re-evaluated on fresh state after every await.
        group = self.store.get_group(group_id)
        if not group or group.paused or group.pause_reason != "none":
            return []
        if self._group_has_active_runs(group_id):
            return []
        admin_member, _reason = self._resolve_usable_admin(group)
        if admin_member is None:
            return []  # silent skip: automatic resume must not emit admin_unavailable noise
        goal_eligible = False
        if getattr(group, "active_goal", None):
            if group.goal_status != "running":
                return []  # respect waiting_user / goal_paused / done
            if group.goal_round >= group.goal_max_rounds:
                return []
            goal_eligible = True
        else:
            if getattr(group, "admin_mode", "proactive") != "proactive":
                return []
            if bool(getattr(group, "admin_converged", False)):
                return []
        trigger = self._resume_trigger_message(group_id, trigger_msg_id)
        if trigger and (trigger.metadata.get("paused_reply") or trigger.metadata.get("pause_admin")):
            return []
        if trigger is None:
            return []
        chain_id = f"resume-{uuid.uuid4().hex[:8]}"
        if goal_eligible:
            hint = (
                f"目标托管已恢复（当前第 {group.goal_round}/{group.goal_max_rounds} 轮）。"
                f"请基于最新进展 #{trigger.id} 继续推进，并严格三选一：\n"
                "- 用 `@成员id` 派发下一步具体任务；\n"
                "- 遇真实决策阻塞末尾附 `[[NEED_USER]]`；\n"
                "- 已全部完成并验证末尾附 `[[GOAL_DONE]]`。"
            )
        else:
            hint = (
                f"群主刚刚恢复了自动接力（来源：{source}）。"
                f"请审阅最新消息 #{trigger.id} 与当前进展：若还有未完成的拆解、验证或需要下一位成员接手，"
                "请明确分工并 @ 对应成员id；若目标已达成或需要群主拍板，请直接输出结论并附简短总结，不要再 @ 任何人。"
            )
        run = await self._dispatch_goal_admin(
            group_id,
            trigger.id,
            chain_id=chain_id,
            hop=trigger.hop + 1,
            hint=hint,
        )
        return [run] if run is not None else []

    def resume_auto_pending_all(self) -> int:
        """Startup recovery: re-arm debounce flushes for auto batches left pending by a restart."""
        resumed = 0
        for group in self.store.list_groups():
            try:
                if self.kick_auto_pending(group.id):
                    resumed += 1
            except Exception:
                logger.exception("Failed to resume auto pending for group %s", group.id)
        return resumed

    async def shutdown_auto_flush(self) -> None:
        tasks = [task for task in self._auto_flush_tasks.values() if not task.done()]
        tasks.extend(t for t in self._draft_reviews.values() if not t.done())
        self._draft_leases.clear()
        tasks += [task for task in self._auto_inflight if not task.done() and task not in tasks]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._auto_flush_tasks.clear()
        self._auto_inflight.clear()
        self._auto_window_start.clear()
        self._typing_until.clear()

    async def trigger_admin_nudge(self, group_id: str) -> RunRecord | None:
        """Manually nudge the group admin to review the latest discussion and advance or conclude."""
        group = self.store.get_group(group_id)
        if not group:
            return None
        admin_member, reason = self._resolve_usable_admin(group)
        if admin_member is None:
            await self._notify_admin_unavailable(group, reason or "管理员不可用")
            return None
        recent = self.store.context_messages(group_id, limit=60)
        trigger_msg = next(
            (m for m in reversed(recent) if not m.deleted and m.msg_type == "chat"),
            None,
        ) or next((m for m in reversed(recent) if not m.deleted), None)
        if not trigger_msg:
            return None
        existing = self.store.find_active_run(group_id, admin_member.id, trigger_msg.id)
        if existing is not None:
            return existing
        hint = (
            f"群主刚刚点击了「推进」，请你作为群管理员审阅最新消息 #{trigger_msg.id} 及当前讨论进展：\n"
            "- 若还有未完成的拆解、验证或需要其他成员接手，请明确分工并 @ 对应成员id；\n"
            "- 若目标已达成或需要群主拍板，请直接输出“结论已收敛，请群主拍板”并附简短总结，且不要再 @ 任何人。"
        )
        run = self.store.create_run(
            group_id=group_id,
            member_id=admin_member.id,
            trigger_msg_id=trigger_msg.id,
            chain_id=f"nudge-{uuid.uuid4().hex[:8]}",
            hop=0,
            model_used=admin_member.effective_model,
            admin_review_hint=hint,
        )
        handle = ActiveRunHandle(run_id=run.id, group_id=group_id, member_id=admin_member.id,
            control=bool(self._member_runs.get((group_id,admin_member.id)) and
                         (run.chain_id.startswith(("watch-", "nudge-")) or (run.trigger_msg_id and getattr(self.store.get_message(run.trigger_msg_id),"sender_type","") in ("error","human")))))
        self._active_runs[run.id] = handle
        await self.bus.publish("run_updated", run.model_dump(), group_id=group_id)
        await self._enqueue_member_run(group_id, admin_member.id, run.id)
        handle.task = self._spawn(
            self._execute_run(
                run.id,
                trigger_msg.id,
                handle,
                admin_review_hint=hint,
            )
        )
        return run

    async def _maybe_dispatch_admin_review(self, reply_msg: Message, speaker_member_id: str) -> RunRecord | None:
        """Auto-dispatch group admin after a non-admin agent replies without @ (always during active goal)."""
        group = self.store.get_group(reply_msg.group_id)
        if not group:
            return None
        admin_id = getattr(group, "admin_member_id", None)
        if not admin_id:
            return None
        goal_active = self._is_goal_active(group)
        admin_mode = getattr(group, "admin_mode", "proactive") or "proactive"
        if not goal_active and admin_mode != "proactive":
            return None
        if speaker_member_id == admin_id or group.paused:
            return None
        if not goal_active and bool(getattr(group, "admin_converged", False)):
            return None
        if self.draft_active(group.id):
            old = self._draft_reviews.get(group.id)
            if old and old is not asyncio.current_task():
                old.cancel()
            self._draft_reviews[group.id] = self._spawn(self._review_after_draft(reply_msg, speaker_member_id))
            return None
        if self.store.list_pending_deferred(group.id,auto_only=True):
            return None
        next_hop = reply_msg.hop + 1
        if group.auto_extend_limit and self._resolve_usable_admin(group)[0] is not None:
            group = await self._extend_for_next(group, reply_msg)
            if group is None:
                return None
        if goal_active:
            if group.goal_round >= group.goal_max_rounds:
                await self._pause_goal_for_cap(
                    group.id,
                    chain_id=reply_msg.chain_id,
                    hop=reply_msg.hop,
                    trigger_msg_id=reply_msg.id,
                )
                return None
        else:
            if next_hop > effective_hop_limit(group):
                return None
        admin_member, admin_reason = self._resolve_usable_admin(group)
        if admin_member is None:
            await self._notify_admin_unavailable(group, admin_reason or "管理员不可用")
            return None
        if self.store.find_active_run(group.id, admin_member.id, reply_msg.id) is not None:
            return None
        if goal_active:
            hint = (
                f"成员 {speaker_member_id} 刚刚汇报了 #{reply_msg.id}（未 @ 其他人）。"
                "请你作为长程目标主持人审阅进展并严格三选一：\n"
                "- 还有下一步任务：明确交付物与验收标准，并 `@成员id` 派发；\n"
                "- 卡在需要群主决策/密钥：说明问题并末尾附 `[[NEED_USER]]`；\n"
                "- 目标已真正完成并通过验收：输出简洁总结并末尾附 `[[GOAL_DONE]]`。"
            )
        else:
            hint = (
                f"成员 {speaker_member_id} 刚刚发表了 #{reply_msg.id}（未 @ 其他人）。"
                "请你作为群管理员审阅最新回复与当前进展：\n"
                "- 若还有未完成的拆解、验证、审查或需要下一位成员接手，请明确指出下一步并 @ 对应成员id；\n"
                "- 若目标已达成或需要群主决策拍板，请直接输出“结论已收敛，请群主拍板”并附简短总结，且不要再 @ 任何人。"
            )
        return await self._dispatch_goal_admin(
            group.id,
            reply_msg.id,
            chain_id=reply_msg.chain_id,
            hop=next_hop,
            hint=hint,
        )

    async def _execute_run(
        self,
        run_id: str,
        trigger_msg_id: int,
        handle: ActiveRunHandle,
        *,
        skip_relay: bool = False,
        roundtable_hint: str | None = None,
        admin_review_hint: str | None = None,
    ) -> Message | None:
        run = self.store.get_run(run_id)
        if not run:
            self._active_runs.pop(run_id, None)
            return

        compact_candidate = None
        # A concurrent owner request must not wait on, resume or advance the worker session.
        member_lock = asyncio.Lock() if handle.control else self._get_member_lock(run.group_id, run.member_id)
        emit_forced = None
        stream_closed = False
        vault_token: str | None = None
        vault_secret_registered: str | None = None
        image_out_dir: Any | None = None
        try:
            role = "admin" if handle.control else self._slot_role(run.group_id, run.member_id)
            async with self._job_turn(handle, member_lock, role):
                if handle.cancel_event.is_set():
                    await self._finish_cancelled(run)
                    return

                async with self._slot_gate(handle.cancel_event, role=role) as acquired:
                    if not acquired:
                        await self._finish_cancelled(run)
                        return
                    if handle.cancel_event.is_set():
                        await self._finish_cancelled(run)
                        return

                    group = self.store.get_group(run.group_id)
                    all_members = self.store.list_group_members(run.group_id)
                    member = next((m for m in all_members if m.id == run.member_id), None)
                    trigger_msg = self.store.get_message(trigger_msg_id)
                    if not group or not member or not trigger_msg or trigger_msg.id <= self.store.context_floor(run.group_id):
                        updated = self.store.update_run(
                            run_id,
                            status="failed",
                            error_summary="上下文对象已不存在",
                            finished_at=utc_now(),
                        )
                        if updated:
                            await self.bus.publish("run_updated", updated.model_dump(), group_id=run.group_id)
                        await self._finish_member_run(run.group_id, run.member_id, run_id, "error")
                        return

                    adapter = self.adapters.get(member.harness)
                    if not adapter:
                        await self._record_error(run, f"未注册的适配器: {member.harness}")
                        return

                    direct_admin = run.chain_id.startswith("paused-admin-")
                    if direct_admin:
                        if group.admin_member_id != member.id or not member.effective_enabled or trigger_msg.sender_type!="human":
                            await self._record_error(run,"管理员已变更，未派发暂停期间的消息")
                            return
                        skip_relay = True
                        admin_review_hint = ("暂停接力期间群主直接向你发言。正常回答或按工作区权限亲自处理明确交办的任务。"
                                             "不要点名派单、立项、恢复接力或推进暂停中的目标。")
                    planning = run.chain_id.startswith("plan-")
                    if planning != group.plan_mode or (planning and (not member.effective_enabled or member.harness not in self.PLAN_HARNESSES)):
                        await self._record_error(run, "会话模式或成员已变化，请重新发送")
                        return
                    if planning:
                        skip_relay = True
                        group = group.model_copy(update={"read_only":True,"access_mode":"readonly"})
                        admin_review_hint = None
                    if handle.control:
                        if direct_admin:
                            admin_review_hint = "暂停接力中：仅回复群主，不派发其他成员，不启动目标。"
                        if member.id != group.admin_member_id or not member.effective_enabled:
                            await self._record_error(run, "管理员已变更，本次管理请求未执行")
                            return
                        group = group.model_copy(update={"read_only": True, "access_mode": "readonly",
                                                         "control_source_mode": group.access_mode})
                        admin_review_hint = (admin_review_hint or "") + ("并行管理通道：只回答本次群主问题并调度成员，不自行执行耗时工作，"
                                             "不得修改工作区或复用正在工作的会话。"
                                             "群主重复催问时先核实已有任务，避免重复派发；需要实际操作时由工作通道处理。"
                                             "已在执行的只报进度，不能仅因管理通道只读就要求群主手动执行。")
                    session = self.store.get_worker_session(group.id, member.id)
                    run_session_epoch = int(getattr(session, "session_epoch", 0) or 0) if session else 0
                    run_goal_epoch = int(getattr(group, "goal_epoch", 0) or 0)
                    if planning or handle.control:
                        session = None
                    use_resume = bool(adapter.supports_session_resume and session and session.native_session_id)
                    if run.retry_of_run_id and (admin_review_hint or "").startswith("接手 "):
                        use_resume = False
                    session_rebuild_reason: str | None = None
                    old_session_id: str | None = session.native_session_id if session else None
                    # Verify session compatibility (harness / workspace / model) before resuming.
                    if use_resume and session is not None:
                        s_harness = getattr(session, "harness", None)
                        s_ws = getattr(session, "workspace_path", None)
                        s_model = getattr(session, "last_model", None)
                        cur_ws = group.workspace_path or ""
                        cur_model = member.effective_model or ""
                        if s_harness and s_harness != member.harness:
                            session_rebuild_reason = f"harness_changed:{s_harness}->{member.harness}"
                        elif s_ws is not None and s_ws != cur_ws:
                            session_rebuild_reason = "workspace_changed"
                        elif member.harness == "qoder_cli" and session.header_hash != compute_header_hash(
                            group, member, all_members, is_admin=group.admin_member_id == member.id,
                            admin_mode=group.admin_mode,
                        ):
                            session_rebuild_reason = "qoder_context_changed"
                        elif (
                            not bool(getattr(adapter, "supports_model_switch", False))
                            and s_model is not None
                            and s_model != cur_model
                        ):
                            session_rebuild_reason = f"model_changed:{s_model or 'default'}->{cur_model or 'default'}"
                        if session_rebuild_reason:
                            use_resume = False

                    # Snapshot must count non-deleted rows, otherwise tombstones
                    # silently consume window slots and drop real unread messages.
                    # Keep bubbles independent on screen but present one coherent turn
                    # to the model, even when a burst exceeds the 20-message window.
                    batch_ids = set(handle.burst_ids)
                    if batch_ids:
                        floor = self.store.context_floor(group.id)
                        parts = [m for mid in handle.burst_ids if mid>floor
                                 if (m := self.store.get_message(mid)) and not m.deleted
                                 and m.group_id==group.id and m.sender_type=="human"]
                        if parts:
                            trigger_msg = trigger_msg.model_copy(update={
                                "content":"【群主连续发言，请合并理解并只回复一次】\n"+"\n".join(m.content for m in parts),
                                "attachments":[a for m in parts for a in m.attachments],
                            })
                    def ready(rows):
                        return [trigger_msg if m.id==trigger_msg.id else m for m in rows
                                if (m.id not in batch_ids or m.id==trigger_msg.id)
                                and not (m.metadata.get("auto_dispatch") and not m.metadata.get("dispatched_at"))]
                    messages = ready(self.store.context_messages(group.id, limit=60, exclude_deleted=True))
                    max_seen_id = max((m.id for m in messages), default=trigger_msg.id)
                    context_gap: dict[str, Any] | None = None
                    context_gap_note: str | None = None
                    total_unread = 0
                    if use_resume and session is not None and session.last_seen_msg_id > 0:
                        counter = getattr(self.store, "count_messages_after", None)
                        if callable(counter):
                            total_unread = int(counter(group.id, session.last_seen_msg_id))
                            if 60 < total_unread <= 100:
                                messages = self.store.context_messages(
                                    group.id,
                                    after_id=session.last_seen_msg_id,
                                    limit=100,
                                    exclude_deleted=True,
                                )
                                messages = ready(messages)
                                max_seen_id = max((m.id for m in messages), default=max_seen_id)
                            messages = budget_history(messages, trigger_msg, native_images=adapter.supports_native_images)
                            if total_unread > len(messages):
                                unread_in_window = [m for m in messages if m.id > session.last_seen_msg_id and not m.deleted]
                                if total_unread > len(unread_in_window) and unread_in_window:
                                    dropped = total_unread - len(unread_in_window)
                                    first_visible_id = min(m.id for m in unread_in_window)
                                    bounds = getattr(self.store, "message_id_bounds_after", None)
                                    span = (
                                        bounds(group.id, session.last_seen_msg_id, first_visible_id)
                                        if callable(bounds)
                                        else None
                                    )
                                    from_id = span[0] if span else (session.last_seen_msg_id + 1)
                                    to_id = span[1] if span else max(session.last_seen_msg_id + 1, first_visible_id - 1)
                                    context_gap = {
                                        "from_id": from_id,
                                        "to_id": to_id,
                                        "total_unread": total_unread,
                                        "dropped": dropped,
                                        "count": dropped,
                                    }
                                    context_gap_note = (
                                        f"自你上次已读 (#{session.last_seen_msg_id}) 后共有 {total_unread} 条新消息，"
                                        f"受窗口上限限制，中间 #{context_gap['from_id']}–#{context_gap['to_id']} "
                                        f"共 {dropped} 条已省略。"
                                    )
                    if not use_resume:
                        shorter = budget_history(messages, trigger_msg, native_images=adapter.supports_native_images)
                        if len(shorter) < len(messages):
                            context_gap_note = "历史记录超出字符预算，已保留最近消息及本轮触发消息。"
                        messages = shorter
                    admin_id = getattr(group, "admin_member_id", None)
                    admin_mode = getattr(group, "admin_mode", "proactive") or "proactive"
                    is_admin = not planning and bool(admin_id and member.id == admin_id)
                    if is_admin and (trigger_msg.sender_type == "human" or run.chain_id.startswith("watch-")):
                        snapshot = self._worker_snapshot(group.id, member.id)
                        report_text = self.progress_report(group.id, exclude=run_id)
                        if handle.control or snapshot:
                            snapshot = (snapshot + "\n" + report_text).strip()
                        if snapshot:
                            admin_review_hint = ((admin_review_hint or "") + "\n成员状态快照（不要等待其完成再回答群主）：" + snapshot).strip()
                    goal_active_for_run = not handle.control and (not skip_relay) and self._is_goal_active(group)
                    if goal_active_for_run and not is_admin:
                        # A non-admin successful reply means the admin delegated correctly; reset empty-loop guard.
                        self.store.reset_goal_nudge(group.id)
                    current_header_hash = compute_header_hash(
                        group,
                        member,
                        all_members,
                        is_admin=is_admin,
                        admin_mode=admin_mode,
                    )
                    current_ws_tree_hash = compute_ws_tree_hash(group.workspace_path)

                    report = {}
                    static_sys = ""
                    history_msgs: list[dict[str, str]] = []
                    image_out_dir = None
                    if (getattr(group, "access_mode", "readonly") or "readonly") != "readonly":
                        from .run_images import create_run_image_dir
                        try:
                            image_out_dir = create_run_image_dir(self.settings.data_dir, run_id)
                        except Exception:
                            logger.exception("Failed to create run image output directory")
                            image_out_dir = None
                    image_output_dir = str(image_out_dir) if image_out_dir is not None else None
                    if member.harness == "openai_compat":
                        static_sys, history_msgs, user_turn = build_stateless_chat_payload(
                            group=group,
                            member=member,
                            all_members=all_members,
                            trigger_msg=trigger_msg,
                            messages=messages,
                            native_images=adapter.supports_native_images,
                            roundtable_hint=roundtable_hint,
                            is_admin=is_admin,
                            admin_mode=admin_mode,
                            admin_review_hint=admin_review_hint,
                            image_output_dir=image_output_dir,
                        )
                        prompt = user_turn
                        prompt_log = f"[SYSTEM]\n{static_sys}\n\n[HISTORY: {len(history_msgs)} blocks]\n\n[USER]\n{user_turn}"
                    else:
                        prompt = build_member_prompt(
                            budget_report=report,
                            group=group,
                            member=member,
                            all_members=all_members,
                            trigger_msg=trigger_msg,
                            messages=messages,
                            session=session,
                            use_resume=use_resume,
                            native_images=adapter.supports_native_images,
                            roundtable_hint=roundtable_hint,
                            is_admin=is_admin,
                            admin_mode=admin_mode,
                            admin_review_hint=admin_review_hint,
                            context_gap_note=context_gap_note,
                            image_output_dir=image_output_dir,
                        )
                        prompt_log = prompt

                    # Vault directory is alias-only (never secret values); never stored as a secret.
                    vault_dir = self.vault.prompt_directory(group.id, member.id) if self.vault is not None and not handle.control and not planning else ""
                    if vault_dir:
                        if member.harness == "openai_compat":
                            static_sys = (static_sys + "\n\n" + vault_dir).strip()
                            prompt_log = (
                                f"[SYSTEM]\n{static_sys}\n\n[HISTORY: {len(history_msgs)} blocks]\n\n"
                                f"[USER]\n{prompt}"
                            )
                        else:
                            prompt = prompt + "\n\n" + vault_dir
                            prompt_log = prompt

                    # Collect attachments from the exact messages rendered into the prompt
                    # (resume delta vs rolling window), so native image flags stay aligned.
                    window_msgs = select_window_messages(messages, trigger_msg)
                    relevant_atts = []
                    if use_resume and session:
                        for m in messages:
                            if m.id > session.last_seen_msg_id and not m.deleted:
                                relevant_atts.extend(m.attachments)
                    else:
                        for m in window_msgs:
                            relevant_atts.extend(m.attachments)

                    cwd = Path(group.workspace_path) if (group.workspace_path and Path(group.workspace_path).is_dir()) else self.settings.runtime_dir
                    cwd.mkdir(parents=True, exist_ok=True)

                    started_run = self.store.update_run(
                        run_id,
                        status="running",
                        model_used=member.effective_model,
                        prompt_text=prompt_log,
                        started_at=utc_now(),
                    )
                    initial_truncated = None
                    stage = "built"

                    def save_meta(next_stage, pid=None):
                        nonlocal stage
                        if not report:
                            if pid is not None:
                                self.store.update_run(run_id, pid=pid)
                            return
                        # Run high-water mark; each attempt has fresh argv statistics.
                        stage = max(stage, next_stage, key=STAGES.index)
                        meta = PromptMeta.project(report, stage, initial_truncated)
                        self.store.record_prompt_meta(run_id, meta, pid)

                    save_meta("built")
                    if started_run and report:
                        started_run = self.store.get_run(run_id)
                    if started_run:
                        await self.bus.publish("run_updated", started_run.model_dump(), group_id=group.id)
                    await self._mark_member_run_running(group.id, member.id, run_id)

                    on_stream, emit_forced = self._make_stream_emitter(run_id, group.id, member.id)
                    await emit_forced("启动中…", draft_text="")

                    async def run_attempt(*, retry=False):
                        # A delayed Qoder retry must not let newer conversations
                        # displace the images from the failed turn's window.
                        if member.harness == "qoder_cli" and run.retry_of_run_id:
                            req.attachments = [
                                a for m in window_msgs if m.id <= trigger_msg.id
                                for a in m.attachments
                            ]
                        active = True
                        report.pop("argv", None)
                        req.budget_report = report if report else None

                        def on_pid(pid):
                            if active:
                                save_meta("started", pid)

                        def on_argv():
                            if active:
                                save_meta("argv_built")

                        req.on_pid = on_pid
                        req.on_argv_built = on_argv
                        try:
                            if retry:
                                save_meta("built")
                            return self._redact_result(await adapter.run(req))
                        finally:
                            active = False

                    vault_api_key = None
                    vault_key_state = "legacy"
                    vault_key_error = ""
                    extra_env: dict[str, str] = {}
                    if self.vault is not None:
                        if not handle.control and not planning:
                            try:
                                vault_token = self.vault.issue_run_token(
                                    run_id, group.id, member.id,
                                    ttl_sec=min(float(member.timeout_sec) + 60.0, 3600.0),
                                )
                                extra_env["AGENT_GROUP_RUN_TOKEN"] = vault_token
                            except Exception:
                                logger.exception("Failed to issue run capability token")
                        if member.harness == "openai_compat":
                            key_name = (getattr(member, "api_key_env", None) or "OPENAI_API_KEY").strip() or "OPENAI_API_KEY"
                            vault_api_key, vault_key_state = self.vault.resolve_openai_key(
                                key_name,
                                group.id,
                                member.id,
                                getattr(member, "api_base", None),
                                run_id=run_id,
                            )
                            if vault_key_state == "ok" and vault_api_key:
                                self.vault.redactor.register(vault_api_key)
                                vault_secret_registered = vault_api_key
                            elif vault_key_state == "denied":
                                vault_key_error = "未授权、解密失败或 api_base 不在绑定允许列表"

                    req = RunRequest(
                        run_id=run_id,
                        group_id=group.id,
                        member_id=member.id,
                        prompt=prompt,
                        cwd=cwd,
                        workspace_path=group.workspace_path,
                        model=member.effective_model,
                        session_id=session.native_session_id if use_resume and session else None,
                        ephemeral=planning or handle.control,
                        timeout_sec=min(member.timeout_sec,90) if handle.control else member.timeout_sec,
                        attachments=relevant_atts,
                        runtime_dir=self.settings.runtime_dir,
                        access_mode=getattr(group, "access_mode", "readonly") or "readonly",
                        api_base=getattr(member, "api_base", None),
                        api_key_env=getattr(member, "api_key_env", None),
                        vault_api_key=vault_api_key,
                        vault_api_key_state=vault_key_state,
                        vault_api_key_error=vault_key_error,
                        extra_env=extra_env,
                        static_system_prompt=static_sys,
                        history_messages=history_msgs,
                        on_stream=on_stream,
                        cancel_event=handle.cancel_event,
                    )
                    res = await run_attempt()

                    # Auto-fallback from broken native session to rolling window once
                    # Keep last_seen_msg_id intact (do NOT DELETE the row before retry!).
                    # Abort retry if the session epoch changed concurrently (stale run).
                    session_fallback: dict[str, Any] | None = None
                    if (
                        not res.ok
                        and res.session_invalid
                        and use_resume
                        and not res.cancelled
                        and not getattr(res, "execution_started", False)
                        and not getattr(res, "auth_blocked", False)
                    ):
                        cur_ws = self.store.get_worker_session(group.id, member.id)
                        cur_epoch = int(getattr(cur_ws, "session_epoch", 0) or 0) if cur_ws else 0
                        if cur_epoch != run_session_epoch:
                            stream_closed = True
                            await emit_forced("会话已重置，跳过重试", draft_text="", done=True, trace=res.trace or None)
                            await self._finish_cancelled(
                                run,
                                stdout_text=res.stdout_text,
                                stderr_text=res.stderr_text,
                                duration_ms=res.duration_ms,
                                trace=res.trace,
                            )
                            return
                        # Window prompt renders only the last 20 messages, so recompute
                        # the gap against what the retry actually shows.
                        fallback_gap_note = context_gap_note
                        if session is not None and total_unread > 0:
                            visible_unread = [
                                m for m in window_msgs
                                if m.id > session.last_seen_msg_id and not m.deleted
                            ]
                            if total_unread > len(visible_unread) and visible_unread:
                                omitted = total_unread - len(visible_unread)
                                first_visible = min(m.id for m in visible_unread)
                                bounds = getattr(self.store, "message_id_bounds_after", None)
                                span = (
                                    bounds(group.id, session.last_seen_msg_id, first_visible)
                                    if callable(bounds)
                                    else None
                                )
                                g_from = span[0] if span else (session.last_seen_msg_id + 1)
                                g_to = span[1] if span else (first_visible - 1)
                                fallback_gap_note = (
                                    f"自你上次已读 (#{session.last_seen_msg_id}) 后共有 {total_unread} 条新消息，"
                                    f"受窗口上限限制，中间 #{g_from}–#{g_to} 共 {omitted} 条已省略。"
                                )
                                context_gap = {
                                    "from_id": g_from,
                                    "to_id": g_to,
                                    "total_unread": total_unread,
                                    "dropped": omitted,
                                    "count": omitted,
                                }
                        initial_truncated = any(report.get(layer, {}).get("truncated", False)
                                                for layer in ("builder", "argv"))
                        report = {}
                        fallback_prompt = build_member_prompt(
                            budget_report=report,
                            group=group,
                            member=member,
                            all_members=all_members,
                            trigger_msg=trigger_msg,
                            messages=messages,
                            session=None,
                            use_resume=False,
                            native_images=adapter.supports_native_images,
                            roundtable_hint=roundtable_hint,
                            is_admin=is_admin,
                            admin_mode=admin_mode,
                            admin_review_hint=admin_review_hint,
                            context_gap_note=fallback_gap_note,
                            image_output_dir=(str(image_out_dir) if image_out_dir is not None else None),
                        )
                        req.session_id = None
                        req.prompt = fallback_prompt
                        req.attachments = [
                            att for m in window_msgs for att in m.attachments
                        ]
                        self.store.update_run(run_id, prompt_text=fallback_prompt)
                        await emit_forced("重置会话重试中…", draft_text="")
                        res = await run_attempt(retry=True)
                        use_resume = False
                        session_fallback = {
                            "reason": "session_invalid",
                            "old_session_id": old_session_id,
                            "retried": True,
                            "ok": bool(res.ok),
                        }
                        if not res.ok and not res.cancelled:
                            clearer = getattr(self.store, "clear_stale_native_session", None)
                            if callable(clearer):
                                cleared = clearer(
                                    group.id,
                                    member.id,
                                    expected_epoch=run_session_epoch,
                                    reason="session_invalid_retry_failed",
                                )
                                if cleared is not False:
                                    await self._publish_session_updated(group.id, member.id)

                    # Retry transient failures (429/5xx/network) up to twice; never timeout/cancel/session_invalid.
                    if not handle.control and not res.ok and not res.cancelled and not res.timed_out and not res.session_invalid:
                        for attempt, delay in enumerate((0.5, 1.5), start=1):
                            if not self._is_recoverable_failure(res):
                                break
                            if handle.cancel_event.is_set():
                                res = RunResult(ok=False, cancelled=True, error_summary="用户取消了本次运行")
                                break
                            try:
                                await asyncio.wait_for(handle.cancel_event.wait(), timeout=delay)
                                res = RunResult(ok=False, cancelled=True, error_summary="用户取消了本次运行")
                                break
                            except asyncio.TimeoutError:
                                pass
                            cur_ws = self.store.get_worker_session(group.id, member.id)
                            if int(getattr(cur_ws, "session_epoch", 0) or 0) != run_session_epoch:
                                break
                            cur_group_check = self.store.get_group(group.id)
                            if not cur_group_check or int(getattr(cur_group_check, "goal_epoch", 0) or 0) != run_goal_epoch:
                                break
                            cur_member = self.store.get_member_view(group.id, member.id)
                            if (
                                not cur_member
                                or not cur_member.effective_enabled
                                or not any(m.id == member.id for m in self.store.list_group_members(group.id))
                            ):
                                break
                            await emit_forced(f"瞬时失败，第 {attempt} 次重试中…", draft_text="")
                            res = await run_attempt(retry=True)
                            if res.ok or res.cancelled or res.timed_out or res.session_invalid:
                                break

                    if res.cancelled or handle.cancel_event.is_set():
                        stream_closed = True
                        await emit_forced("已取消", draft_text="", done=True, trace=res.trace or None)
                        await self._finish_cancelled(
                            run,
                            stdout_text=res.stdout_text,
                            stderr_text=res.stderr_text,
                            duration_ms=res.duration_ms,
                            trace=res.trace,
                        )
                        return

                    if not res.ok:
                        stream_closed = True
                        await emit_forced("超时" if res.timed_out else "失败", draft_text="", done=True, trace=res.trace or None)
                        status = "timeout" if res.timed_out else "failed"
                        updated = self.store.update_run(
                            run_id,
                            status=status,
                            stdout_text=res.stdout_text,
                            stderr_text=res.stderr_text[-8000:],
                            duration_ms=res.duration_ms,
                            error_summary=res.error_summary or "执行失败",
                            finished_at=utc_now(),
                        )
                        if updated:
                            await self.bus.publish("run_updated", updated.model_dump(), group_id=group.id)
                        err_meta: dict[str, Any] = {
                            "run_id": run_id,
                            "status": status,
                            "stderr_tail": (res.stderr_text or "")[-400:],
                        }
                        if res.trace:
                            err_meta["trace"] = res.trace
                        if session_fallback is not None:
                            err_meta["session_fallback"] = session_fallback
                        if session_rebuild_reason is not None:
                            err_meta["session_rebuild_reason"] = session_rebuild_reason
                        err_msg = self.store.append_message(
                            group_id=group.id,
                            sender_id=member.id,
                            sender_type="error",
                            msg_type="error",
                            content=res.error_summary or "执行失败",
                            reply_to_id=trigger_msg.id,
                            chain_id=run.chain_id,
                            hop=run.hop,
                            metadata=err_meta,
                        )
                        await self.bus.publish("message", err_msg.model_dump(), group_id=group.id)
                        await self._notify_admin_on_failure(
                            group, member, trigger_msg, run, res,
                            run_session_epoch=run_session_epoch,
                            failure_msg_id=err_msg.id,
                        )
                        await self._finish_member_run(group.id, member.id, run_id, "error")
                        return

                    cur_group = self.store.get_group(group.id)
                    goal_epoch_stale = bool(
                        cur_group and int(getattr(cur_group, "goal_epoch", 0) or 0) != run_goal_epoch
                    )
                    goal_still_running = bool(
                        goal_active_for_run and cur_group and not goal_epoch_stale and self._is_goal_active(cur_group)
                    )

                    # Strip [[ACTION: {...}]] tags from ALL agents; only group admin may execute them.
                    stripped_action_text, raw_actions = extract_actions(res.text)
                    extracted_actions: list[dict[str, Any]] = []
                    if raw_actions:
                        if is_admin and not run.chain_id.startswith("watch-"):
                            extracted_actions = raw_actions
                            if direct_admin:
                                extracted_actions = [a for a in raw_actions if a.get("op") in (*STOP_OPS,"progress","clear_queue")]
                        else:
                            logger.warning(
                                "Blocked %d [[ACTION:]] tag(s) from non-admin member %s in group %s",
                                len(raw_actions),
                                member.id,
                                group.id,
                            )

                    if planning:
                        stripped_action_text, _ = extract_goal_signal(stripped_action_text)
                        stripped_action_text, _ = extract_goal_start(stripped_action_text)
                        stripped_action_text = stripped_action_text or "当前仅制定计划，未执行任何操作。"
                    reply_content = stripped_action_text
                    clean_goal_text = stripped_action_text
                    goal_signal: Literal["done", "need_user"] | None = None
                    choice_signal: Literal["need_user"] | None = None
                    goal_started_title: str | None = None
                    if is_admin and goal_still_running:
                        clean_goal_text, goal_signal = extract_goal_signal(stripped_action_text)
                        if goal_signal is not None:
                            reply_content = clean_goal_text or (
                                "目标已完成。" if goal_signal == "done" else "需要群主拍板后继续。"
                            )
                        else:
                            reply_content, _ = extract_goal_start(reply_content)
                    elif is_admin:
                        # Outside an active goal, [[NEED_USER]]/[[GOAL_DONE]] are still stripped so
                        # raw control tags never leak into chat; [[NEED_USER]] may still power an
                        # owner choice card (unlocked by the frontend for non-goal groups).
                        cleaned_stray, stray_signal = extract_goal_signal(stripped_action_text)
                        if stray_signal is not None:
                            reply_content = cleaned_stray
                            clean_goal_text = cleaned_stray
                            if stray_signal == "need_user":
                                choice_signal = "need_user"
                        if not skip_relay and cur_group and getattr(cur_group, "goal_status", "idle") in ("idle", "done"):
                            cleaned_start, goal_started_title = extract_goal_start(reply_content)
                            if goal_started_title:
                                reply_content = cleaned_start or f"已开启目标托管：{goal_started_title}"

                    if not reply_content and extracted_actions:
                        reply_content = "好的，已提交操作指令。"

                    reply_content, reply_choices = extract_choices(
                        reply_content, goal_signal=goal_signal or choice_signal
                    )
                    if reply_choices and goal_signal is not None:
                        clean_goal_text, _ = extract_choices(clean_goal_text, goal_signal=None)

                    stopping_members = any(str(a.get("op", "")).strip().lower() in STOP_OPS for a in extracted_actions)
                    managing = any(str(a.get("op","")).strip().lower() in CONTROL_OPS for a in extracted_actions)
                    if managing and not stopping_members:
                        extracted_actions = [a for a in extracted_actions if str(a.get("op","")).strip().lower() in CONTROL_OPS]
                        goal_started_title = goal_signal = choice_signal = None
                        reply_choices = []
                    if stopping_members:
                        # Do not mix a stop order with new jobs or automatic goal control.
                        extracted_actions = [a for a in extracted_actions if str(a.get("op", "")).strip().lower() in STOP_OPS]
                        goal_started_title = goal_signal = choice_signal = None
                        reply_choices = []
                    mentions = [] if direct_admin or planning or stopping_members or managing else parse_mentions(reply_content)
                    reply_meta: dict[str, Any] = {
                        "run_id": run_id,
                        "model_used": member.effective_model or "default",
                        "duration_ms": res.duration_ms,
                        "input_tokens": res.input_tokens,
                        "output_tokens": res.output_tokens,
                    }
                    if direct_admin:
                        reply_meta["paused_reply"] = True
                    if planning:
                        reply_meta.update(channel="plan",execution_access="readonly")
                    if handle.control:
                        reply_meta.update(channel="control", configured_access=group.control_source_mode, execution_access="readonly")
                    if goal_signal is not None:
                        reply_meta["goal_signal"] = goal_signal
                    elif goal_started_title is not None:
                        reply_meta["goal_signal"] = "started"
                    if reply_choices:
                        reply_meta["choices"] = reply_choices
                    if res.cache_read_tokens is not None:
                        reply_meta["cache_read_tokens"] = res.cache_read_tokens
                        hit_rate = self._compute_cache_hit_rate(res.input_tokens, res.cache_read_tokens)
                        if hit_rate is not None:
                            reply_meta["cache_hit_rate"] = hit_rate
                    if res.trace:
                        reply_meta["trace"] = res.trace
                    if session_fallback is not None:
                        reply_meta["session_fallback"] = session_fallback
                    if session_rebuild_reason is not None:
                        reply_meta["session_rebuild_reason"] = session_rebuild_reason
                    if context_gap is not None:
                        reply_meta["context_gap"] = context_gap
                    # Drain ready cancellation callbacks. No await from the final check
                    # through reply insertion and the succeeded state transition.
                    await asyncio.sleep(0)
                    if handle.cancel_event.is_set():
                        stream_closed = True
                        await emit_forced("已取消", draft_text="", done=True, trace=res.trace or None)
                        await self._finish_cancelled(
                            run, stdout_text=res.stdout_text, stderr_text=res.stderr_text,
                            duration_ms=res.duration_ms, trace=res.trace,
                        )
                        return
                    new_image_attachments: list[Any] = []
                    if image_out_dir is not None and reply_content:
                        from .run_images import process_run_images
                        if self.file_pipe is None:
                            from .files import FilePipeline
                            self.file_pipe = FilePipeline(self.settings)
                        try:
                            reply_content, new_image_attachments, _img_warnings = await asyncio.to_thread(
                                process_run_images,
                                store=self.store,
                                file_pipe=self.file_pipe,
                                group_id=group.id,
                                run_dir=image_out_dir,
                                reply_text=reply_content,
                                cancel_check=handle.cancel_event.is_set,
                            )
                        except Exception:
                            logger.exception("Run image processing failed")
                            new_image_attachments = []
                    if new_image_attachments or image_out_dir is not None:
                        await asyncio.sleep(0)
                    if handle.cancel_event.is_set():
                        # Cancelled after image ingestion but before commit: drop orphan files.
                        for att in new_image_attachments:
                            try:
                                self.file_pipe.remove_thumb_if_exists(att.thumb_path)
                                p = Path(att.storage_path)
                                root = self.settings.files_dir.resolve()
                                if p.is_file() and root in p.resolve().parents:
                                    p.unlink(missing_ok=True)
                            except Exception:
                                pass
                        stream_closed = True
                        await emit_forced("已取消", draft_text="", done=True, trace=res.trace or None)
                        await self._finish_cancelled(
                            run, stdout_text=res.stdout_text, stderr_text=res.stderr_text,
                            duration_ms=res.duration_ms, trace=res.trace,
                        )
                        return
                    stopping_members = any(str(a.get("op", "")).strip().lower() in STOP_OPS for a in extracted_actions)
                    # Acknowledging a stop must never wake the named members or advance the goal.
                    mentions = [] if direct_admin or planning or stopping_members or managing else parse_mentions(reply_content)
                    # Revoke the run capability token before the reply becomes visible so
                    # "reply message present" implies the token can no longer authenticate.
                    if self.vault is not None and vault_token:
                        try:
                            self.vault.revoke_run(run_id)
                        except Exception:
                            logger.exception("Failed to revoke run token before reply commit; finally will retry")
                        else:
                            vault_token = None
                    reply_msg = self.store.append_message(
                        group_id=group.id,
                        sender_id=member.id,
                        sender_type="agent",
                        msg_type="chat",
                        content=reply_content,
                        mentions=mentions,
                        reply_to_id=trigger_msg.id,
                        chain_id=run.chain_id,
                        hop=run.hop,
                        new_attachments=new_image_attachments,
                        metadata=reply_meta,
                    )
                    stream_closed = True
                    updated = self._update_run_compat(
                        run_id,
                        status="succeeded",
                        stdout_text=res.stdout_text[-16000:],
                        stderr_text=res.stderr_text[-4000:],
                        input_tokens=res.input_tokens,
                        output_tokens=res.output_tokens,
                        cache_read_tokens=res.cache_read_tokens,
                        duration_ms=res.duration_ms,
                        finished_at=utc_now(),
                    )
                    await emit_forced("完成", draft_text="", done=True, trace=res.trace or None)
                    if updated:
                        await self.bus.publish("run_updated", updated.model_dump(), group_id=group.id)

                    can_save_resume = bool(res.session_id and adapter.supports_session_resume)
                    reset_reason_for_cursor = (
                        "session_invalid_fallback"
                        if session_fallback is not None
                        else session_rebuild_reason
                    )
                    advanced = None if planning or handle.control else self._advance_cursor_compat(
                        group.id,
                        member.id,
                        last_seen_msg_id=max_seen_id,
                        native_session_id=res.session_id if adapter.supports_session_resume else None,
                        context_mode="resume" if can_save_resume else "window",
                        header_hash=current_header_hash if can_save_resume else None,
                        ws_tree_hash=current_ws_tree_hash if can_save_resume else None,
                        clear_hashes=not can_save_resume,
                        expected_epoch=run_session_epoch,
                        harness=member.harness,
                        last_model=member.effective_model or "",
                        workspace_path=group.workspace_path or "",
                        inc_turns=1,
                        last_input_tokens=int(res.input_tokens or 0),
                        add_input_tokens=int(res.input_tokens or 0),
                        add_output_tokens=int(res.output_tokens or 0),
                        last_reset_reason=reset_reason_for_cursor,
                    )
                    advanced_epoch = int(getattr(advanced, "session_epoch", run_session_epoch) or 0)
                    session_stale = advanced is not None and advanced_epoch != run_session_epoch
                    if session_stale:
                        reply_msg.metadata["session_stale"] = True
                        self._persist_message_metadata(reply_msg.id, reply_msg.metadata)
                    else:
                        # A recovered CLI just discarded its session; don't immediately
                        # re-enter that adapter for another call on the fallback path.
                        if not session_fallback:
                            compact_candidate = advanced
                        await self._publish_session_updated(group.id, member.id)
                    if goal_active_for_run and not session_stale:
                        # Count only successful (non-stale) rounds, CAS-protected against goal switches/cap.
                        inc_group = self.store.increment_goal_round(group.id, expected_epoch=run_goal_epoch)
                        if inc_group is not None:
                            cur_group = inc_group
                            goal_still_running = bool(self._is_goal_active(inc_group))
                            await self.bus.publish("group_updated", inc_group.model_dump(), group_id=group.id)
                    if not goal_active_for_run:
                        fresh = self.store.get_group(group.id)
                        if fresh:
                            await self.bus.publish("group_updated", fresh.model_dump(), group_id=group.id)
                    await self.bus.publish("message", reply_msg.model_dump(), group_id=group.id)
                    await self._finish_member_run(group.id, member.id, run_id, "idle")

                    if handle.cancel_event.is_set():
                        return
                    action_outcomes: list[dict[str, Any]] = []
                    deleted_current_group = False
                    goal_started_by_action = False
                    if is_admin and extracted_actions:
                        current = self.store.get_group(group.id)
                        if not current or current.admin_member_id != member.id:
                            return reply_msg
                        latest_human_text = (
                            trigger_msg.content if trigger_msg.sender_type == "human" else ""
                        )
                        action_outcomes = await execute_actions(
                            self,
                            group.id,
                            extracted_actions,
                            admin_member_id=member.id,
                            latest_human_text=latest_human_text,
                            chain_id=run.chain_id,
                            hop=run.hop,
                            trigger_msg_id=reply_msg.id,
                        )
                        if action_outcomes:
                            reply_msg.metadata["actions"] = action_outcomes
                            self._persist_message_metadata(reply_msg.id, reply_msg.metadata)
                            if self.store.get_group(group.id):
                                await self.bus.publish("message_updated", reply_msg.model_dump(), group_id=group.id)
                            deleted_current_group = any(
                                a.get("op") == "delete_group"
                                and a.get("ok") is True
                                and (a.get("group_id") in (None, group.id))
                                for a in action_outcomes
                            )
                            goal_started_by_action = any(
                                a.get("op") == "goal_start" and a.get("ok") is True
                                for a in action_outcomes
                            )
                        if deleted_current_group or stopping_members or managing:
                            return reply_msg
                        # Refresh group state after actions (e.g. goal_pause / pause_relay / goal_done)
                        cur_group = self.store.get_group(group.id)
                        goal_epoch_stale = bool(
                            cur_group and int(getattr(cur_group, "goal_epoch", 0) or 0) != run_goal_epoch
                        )
                        goal_still_running = bool(
                            goal_active_for_run and cur_group and not goal_epoch_stale and self._is_goal_active(cur_group)
                        )

                    if handle.control:
                        if mentions and not skip_relay and not extracted_actions:
                            await self.handle_new_message(reply_msg)
                        return reply_msg
                    if not skip_relay and is_admin and goal_started_title and not goal_started_by_action:
                        started_g = self.store.set_group_goal(
                            group.id,
                            goal_started_title,
                            max_rounds=120,
                            admin_member_id=member.id,
                        )
                        if started_g:
                            cur_group = started_g
                            goal_still_running = self._is_goal_active(started_g)
                            self.store.reset_goal_nudge(group.id)
                            sys_msg = self.store.append_message(
                                group_id=group.id,
                                sender_id="system",
                                sender_type="system",
                                msg_type="system",
                                content=f"🎯 管理员已自动立项：{goal_started_title}（预算 120 轮）",
                                chain_id=run.chain_id,
                                hop=run.hop,
                                metadata={
                                    "reason": "goal_auto_start_admin",
                                    "goal_max_rounds": 120,
                                    "trigger_msg_id": reply_msg.id,
                                },
                            )
                            await self.bus.publish("group_updated", started_g.model_dump(), group_id=group.id)
                            await self.bus.publish("message", sys_msg.model_dump(), group_id=group.id)

                    # Continue goal loop, @mention relay, or proactive admin moderation unless inside a controlled sequence
                    if not skip_relay:
                        if is_admin and goal_still_running and cur_group is not None:
                            if goal_signal == "done":
                                updated_g = self.store.update_goal_state(
                                    group.id,
                                    goal_status="done",
                                    goal_summary=clean_goal_text,
                                    paused=False,
                                )
                                self.store.reset_goal_nudge(group.id)
                                sys_msg = self.store.append_message(
                                    group_id=group.id,
                                    sender_id="system",
                                    sender_type="system",
                                    msg_type="system",
                                    content="🎯 目标已完成",
                                    chain_id=run.chain_id,
                                    hop=run.hop,
                                    metadata={"reason": "goal_done", "trigger_msg_id": reply_msg.id},
                                )
                                await self.bus.publish("message", sys_msg.model_dump(), group_id=group.id)
                                if updated_g:
                                    await self.bus.publish("group_updated", updated_g.model_dump(), group_id=group.id)
                                return reply_msg
                            if goal_signal == "need_user":
                                updated_g = self.store.update_goal_state(
                                    group.id,
                                    goal_status="waiting_user",
                                    paused=True,
                                )
                                self.store.reset_goal_nudge(group.id)
                                sys_msg = self.store.append_message(
                                    group_id=group.id,
                                    sender_id="system",
                                    sender_type="system",
                                    msg_type="system",
                                    content="🙋 等待群主拍板",
                                    chain_id=run.chain_id,
                                    hop=run.hop,
                                    metadata={"reason": "goal_need_user", "trigger_msg_id": reply_msg.id},
                                )
                                await self.bus.publish("message", sys_msg.model_dump(), group_id=group.id)
                                if updated_g:
                                    await self.bus.publish("group_updated", updated_g.model_dump(), group_id=group.id)
                                return reply_msg

                            has_valid_delegate = any(
                                m.id.lower() != member.id.lower() and m.effective_enabled
                                for m in all_members
                                if (m.id.lower() in mentions or "all" in mentions or "所有人" in mentions)
                            )
                            if has_valid_delegate:
                                self.store.reset_goal_nudge(group.id)
                                if cur_group.auto_extend_limit and any(
                                    m.adapter_type == "cli_worker" and m.effective_enabled and m.id != member.id
                                    and (m.id.lower() in mentions or "all" in mentions or "所有人" in mentions)
                                    for m in all_members
                                ):
                                    cur_group = await self._extend_for_next(cur_group, reply_msg)
                                    if cur_group is None:
                                        return reply_msg
                                if cur_group.goal_round >= cur_group.goal_max_rounds:
                                    await self._pause_goal_for_cap(
                                        group.id,
                                        chain_id=run.chain_id,
                                        hop=run.hop,
                                        trigger_msg_id=reply_msg.id,
                                    )
                                else:
                                    await self.handle_new_message(reply_msg)
                            else:
                                if cur_group.goal_round >= cur_group.goal_max_rounds:
                                    await self._pause_goal_for_cap(
                                        group.id,
                                        chain_id=run.chain_id,
                                        hop=run.hop,
                                        trigger_msg_id=reply_msg.id,
                                    )
                                else:
                                    nudge_epoch = int(getattr(cur_group, "goal_epoch", run_goal_epoch) or 0)
                                    nudges = self.store.increment_goal_nudge(group.id, expected_epoch=nudge_epoch)
                                    if nudges is not None and nudges <= 1:
                                        nudge_hint = (
                                            f"你刚才的回复 #{reply_msg.id} 既未 @ 任何成员派发任务，也未附带结束/求助信号。"
                                            "请立即严格三选一：\n"
                                            "1. 用 `@成员id` 派发具体下一步任务（交付物 + 验收标准）；\n"
                                            "2. 如确需群主决策或密钥，说明问题并在末尾附 `[[NEED_USER]]`；\n"
                                            "3. 如目标已全部达成并验证，输出总结并在末尾附 `[[GOAL_DONE]]`。"
                                        )
                                        await self._dispatch_goal_admin(
                                            group.id,
                                            reply_msg.id,
                                            chain_id=run.chain_id,
                                            hop=run.hop + 1,
                                            hint=nudge_hint,
                                        )
                                    else:
                                        self.store.reset_goal_nudge(group.id)
                                        updated_g = self.store.update_goal_state(
                                            group.id,
                                            goal_status="waiting_user",
                                            paused=True,
                                        )
                                        sys_msg = self.store.append_message(
                                            group_id=group.id,
                                            sender_id="system",
                                            sender_type="system",
                                            msg_type="system",
                                            content="⚠️ 主持人连续未派发任务或发出结束信号，已暂停等待群主指示。",
                                            chain_id=run.chain_id,
                                            hop=run.hop,
                                            metadata={"reason": "goal_empty_loop_guard", "trigger_msg_id": reply_msg.id},
                                        )
                                        await self.bus.publish("message", sys_msg.model_dump(), group_id=group.id)
                                        if updated_g:
                                            await self.bus.publish("group_updated", updated_g.model_dump(), group_id=group.id)
                        else:
                            if mentions:
                                await self.handle_new_message(reply_msg)
                            else:
                                if is_admin and not goal_active_for_run and admin_mode == "proactive":
                                    conv = self.store.set_admin_converged(group.id, True)
                                    if conv is not None:
                                        await self.bus.publish("group_updated", conv.model_dump(), group_id=group.id)
                                await self._maybe_dispatch_admin_review(reply_msg, member.id)
                    return reply_msg
        except Exception as exc:
            if emit_forced is not None and not stream_closed:
                stream_closed = True
                await emit_forced("失败", draft_text="", done=True)
            logger.exception("Unhandled error in run %s", run_id)
            await self._record_error(run, f"调度异常: {type(exc).__name__}: {exc}")
        finally:
            if image_out_dir is not None:
                try:
                    from .run_images import cleanup_run_image_dir
                    cleanup_run_image_dir(image_out_dir, self.settings.data_dir)
                except Exception:
                    pass
            if self.vault is not None:
                if vault_token:
                    self.vault.revoke_run(run_id)
                if vault_secret_registered:
                    self.vault.redactor.unregister(vault_secret_registered)
            self._active_runs.pop(run_id, None)
            if run_id in self._member_runs.get((run.group_id, run.member_id), {}):
                await self._finish_member_run(run.group_id, run.member_id, run_id, "idle")

            # Both the member lock and the global semaphore have been released.
            if compact_candidate is not None and self.settings.auto_summary_enabled:
                self._queue_compaction(compact_candidate)

    async def _finish_cancelled(
        self,
        run: RunRecord,
        *,
        stdout_text: str = "",
        stderr_text: str = "",
        duration_ms: int = 0,
        trace: list[dict[str, Any]] | None = None,
    ) -> None:
        handle = self._active_runs.get(run.id)
        stopped_by = getattr(handle, "stopped_by_admin", None)
        timed_stop = getattr(handle,"stall_stop_at",None) is not None
        updated = self.store.update_run(
            run.id,
            status="cancelled",
            stdout_text=stdout_text,
            stderr_text=stderr_text,
            duration_ms=duration_ms,
            error_summary=f"管理员 {stopped_by} 取消了本次运行" if stopped_by else "用户取消了本次运行",
            finished_at=utc_now(),
        )
        if updated:
            await self.bus.publish("run_updated", updated.model_dump(), group_id=run.group_id)
        meta: dict[str, Any] = {"run_id": run.id, "status": "cancelled"}
        if stopped_by:
            meta["stopped_by_admin"] = stopped_by
        if timed_stop:
            meta["reason"] = "stall_cancelled"
        if trace:
            meta["trace"] = trace
        sys_msg = self.store.append_message(
            group_id=run.group_id,
            sender_id="system",
            sender_type="system",
            msg_type="system",
            content=(f"已确认打断 {run.member_id} 的超时任务 {run.id}，其余任务未取消。" if timed_stop
                     else f"已取消 {run.member_id} 的本次发言。"),
            chain_id=run.chain_id,
            hop=run.hop,
            metadata=meta,
        )
        await self.bus.publish("message", sys_msg.model_dump(), group_id=run.group_id)
        await self._finish_member_run(run.group_id, run.member_id, run.id, "idle")

    async def _record_error(self, run: RunRecord, summary: str) -> None:
        updated = self.store.update_run(run.id, status="failed", error_summary=summary, finished_at=utc_now())
        if updated:
            await self.bus.publish("run_updated", updated.model_dump(), group_id=run.group_id)
        err_msg = self.store.append_message(
            group_id=run.group_id,
            sender_id=run.member_id,
            sender_type="error",
            msg_type="error",
            content=summary,
            chain_id=run.chain_id,
            hop=run.hop,
            metadata={"run_id": run.id, "status": "failed"},
        )
        await self.bus.publish("message", err_msg.model_dump(), group_id=run.group_id)
        await self._finish_member_run(run.group_id, run.member_id, run.id, "error")

    async def start_goal(
        self,
        group_id: str,
        goal: str,
        *,
        max_rounds: int = 120,
        admin_member_id: str | None = None,
    ) -> dict[str, Any]:
        """Start Long-Running Goal Mode, auto-selecting an admin if unset, and immediately dispatch admin."""
        group = self.store.get_group(group_id)
        if not group:
            raise ValueError("群聊不存在")
        clean_goal = (goal or "").strip()
        if not clean_goal:
            raise ValueError("目标内容不能为空")
        clamped_max = max(1, min(2000, int(max_rounds)))

        members = self.store.list_group_members(group_id)
        enabled_cli = [m for m in members if m.adapter_type == "cli_worker" and m.effective_enabled]
        chosen_admin: MemberView | None = None
        if admin_member_id and admin_member_id.strip():
            req_id = admin_member_id.strip()
            chosen_admin = next((m for m in enabled_cli if m.id == req_id), None)
            if not chosen_admin:
                raise ValueError(f"指定的目标主持人 '{req_id}' 不存在、未启用或不是自动 Worker")
        elif group.admin_member_id:
            chosen_admin = next((m for m in enabled_cli if m.id == group.admin_member_id), None)
        if not chosen_admin and enabled_cli:
            chosen_admin = enabled_cli[0]
        if not chosen_admin:
            raise RuntimeError("没有可用的自动 Worker 成员担任目标主持人")

        updated_group = self.store.set_group_goal(
            group_id,
            clean_goal,
            max_rounds=clamped_max,
            admin_member_id=chosen_admin.id,
        )
        if not updated_group:
            raise ValueError("群聊不存在")
        await self.bus.publish("group_updated", updated_group.model_dump(), group_id=group_id)

        chain_id = f"goal-{uuid.uuid4().hex[:8]}"
        kickoff_msg = self.store.append_message(
            group_id=group_id,
            sender_id="user",
            sender_type="human",
            msg_type="chat",
            content=f"🎯 开启长程目标托管（上限 {clamped_max} 轮）：\n{clean_goal}",
            mentions=[],
            chain_id=chain_id,
            hop=0,
            metadata={"goal_kickoff": True, "goal_max_rounds": clamped_max},
        )
        await self.bus.publish("message", kickoff_msg.model_dump(), group_id=group_id)

        hint = (
            f"长程目标托管已启动（上限 {clamped_max} 轮），请你作为主持人立即拆解目标 #{kickoff_msg.id} 并启动推进。\n"
            "本轮请严格三选一：\n"
            "1. 用 `@成员id` 派发具体第一步任务（明确交付物与验收标准）；\n"
            "2. 如缺少群主的关键决策或密钥，说明问题并在末尾附 `[[NEED_USER]]`；\n"
            "3. 若无需执行且目标已达成，输出总结并在末尾附 `[[GOAL_DONE]]`。"
        )
        run = await self._dispatch_goal_admin(
            group_id,
            kickoff_msg.id,
            chain_id=chain_id,
            hop=1,
            hint=hint,
        )
        return {
            "group": updated_group.model_dump(),
            "message": kickoff_msg.model_dump(),
            "run": run.model_dump() if run else None,
        }

    async def control_goal(
        self,
        group_id: str,
        action: str,
        *,
        add_rounds: int = 60,
    ) -> dict[str, Any]:
        """Control an active or paused group goal: pause, resume, done, clear, or extend."""
        if action in ("resume", "extend"):
            # Generation is read BEFORE waiting on the lock: if a concurrent timer flush claims
            # and dispatches while we wait, the bumped generation proves it belongs to this call.
            gen_before = self._auto_flush_gen.get(group_id, 0)
            # Serialize with the auto-batch timer: once this lock is held, any in-flight
            # auto flush has finished creating its runs and recorded its outcome.
            async with self._auto_group_lock(group_id):
                return await self._control_goal_locked(
                    group_id, action, add_rounds=add_rounds, gen_before=gen_before
                )
        return await self._control_goal_locked(group_id, action, add_rounds=add_rounds)

    async def _control_goal_locked(
        self,
        group_id: str,
        action: str,
        *,
        add_rounds: int = 60,
        gen_before: int = 0,
    ) -> dict[str, Any]:
        group = self.store.get_group(group_id)
        if not group:
            raise ValueError("群聊不存在")

        chain_id = f"goalctl-{uuid.uuid4().hex[:8]}"
        dispatched_run: RunRecord | None = None
        sys_text = ""
        # Validate BEFORE any side effect: an illegal resume/extend must never cancel a
        # healthy pending debounce timer or touch goal state.
        if action == "resume":
            if not group.active_goal:
                raise ValueError("当前群没有可恢复的托管目标")
            if group.goal_round >= group.goal_max_rounds:
                raise ValueError("已达到目标托管轮数上限，请使用「继续」增加轮数")
        elif action == "extend":
            if not group.active_goal:
                raise ValueError("当前群没有可延续的托管目标")
            if min(2000 - group.goal_max_rounds, max(1, int(add_rounds))) <= 0:
                raise ValueError("已达到每个目标 2000 轮的上限")
        elif action not in ("pause", "done", "clear"):
            raise ValueError(f"不支持的操作: {action}")

        if action == "pause":
            updated = self.store.update_goal_state(group_id, goal_status="paused", paused=True)
            sys_text = "⏸ 已暂停目标托管"
        elif action == "done":
            updated = self.store.update_goal_state(group_id, goal_status="done", paused=False)
            self.store.reset_goal_nudge(group_id)
            sys_text = "🎯 目标已标记完成"
        elif action == "clear":
            updated = self.store.update_goal_state(
                group_id,
                active_goal=None,
                goal_status="idle",
                goal_round=0,
                goal_max_rounds=120,
                goal_summary="",
                paused=False,
            )
            self.store.reset_goal_nudge(group_id)
            sys_text = "已清除托管目标"
        elif action == "resume":
            if not group.active_goal:
                raise ValueError("当前群没有可恢复的托管目标")
            if group.goal_round >= group.goal_max_rounds:
                raise ValueError("已达到目标托管轮数上限，请使用「继续」增加轮数")
            updated = self.store.update_goal_state(group_id, goal_status="running", paused=False)
            self.store.reset_goal_nudge(group_id)
            sys_text = "▶️ 已恢复目标托管"
        elif action == "extend":
            if not group.active_goal:
                raise ValueError("当前群没有可延续的托管目标")
            inc = min(2000 - group.goal_max_rounds, max(1, int(add_rounds)))
            if inc <= 0:
                raise ValueError("已达到每个目标 2000 轮的上限")
            new_max = group.goal_max_rounds + inc
            updated = self.store.update_goal_state(
                group_id,
                goal_max_rounds=new_max,
                goal_status="running",
                paused=False,
            )
            actual_max = updated.goal_max_rounds if updated else new_max
            sys_text = f"🎯 已延续目标托管（+{inc} 轮，当前上限 {actual_max} 轮）"
        else:
            raise ValueError(f"不支持的操作: {action}")

        if not updated:
            raise ValueError("群聊不存在")
        if action in ("resume", "extend"):
            # Only after the state write committed do we cancel a still-sleeping debounce
            # timer: a failed write must leave pending + timer intact.
            self.cancel_auto_timer(group_id)

        sys_msg = self.store.append_message(
            group_id=group_id,
            sender_id="system",
            sender_type="system",
            msg_type="system",
            content=sys_text,
            chain_id=chain_id,
            hop=0,
            metadata={"reason": f"goal_{action}"},
        )
        await self.bus.publish("group_updated", updated.model_dump(), group_id=group_id)
        await self.bus.publish("message", sys_msg.model_dump(), group_id=group_id)

        flushed = await self._flush_auto_locked(group_id) if action in ("resume", "extend") else None
        flush_failed = flushed is AUTO_FLUSH_ERROR or self.speech_held(group_id)
        if flush_failed:
            flushed = None
        flushed_members = {r.member_id for r in (flushed or [])}
        if (
            action in ("resume", "extend")
            and not flush_failed
            and flushed is None
            and self._auto_flush_gen.get(group_id, 0) != gen_before
        ):
            # A concurrent timer flush claimed and dispatched while we waited for the lock.
            # Generation change (not message-id matching) distinguishes it from historical runs.
            last = self._auto_last_result.get(group_id)
            if last is not None:
                flushed_members = set(last[1])
        # Any actual dispatch (even without the admin) satisfies the resume; only when nobody
        # was woken at all (no pending, or mention-mode batch with no @) do we fall back to
        # the admin nudge — exactly once, never duplicating an existing dispatch.
        if action in ("resume", "extend") and not flush_failed and updated.admin_member_id and not flushed_members:
            recent = self.store.context_messages(group_id, limit=60)
            trigger_msg = next(
                (m for m in reversed(recent) if not m.deleted and m.msg_type == "chat"),
                None,
            ) or next((m for m in reversed(recent) if not m.deleted), None)
            if trigger_msg:
                hint = (
                    f"目标托管已{'延续' if action == 'extend' else '恢复'}（当前第 {updated.goal_round}/{updated.goal_max_rounds} 轮）。"
                    f"请基于最新进展 #{trigger_msg.id} 继续推进，并严格三选一：\n"
                    "- 用 `@成员id` 派发下一步具体任务；\n"
                    "- 遇真实决策阻塞末尾附 `[[NEED_USER]]`；\n"
                    "- 已全部完成并验证末尾附 `[[GOAL_DONE]]`。"
                )
                dispatched_run = await self._dispatch_goal_admin(
                    group_id,
                    trigger_msg.id,
                    chain_id=chain_id,
                    hop=1,
                    hint=hint,
                )

        return {
            "group": updated.model_dump(),
            "message": sys_msg.model_dump(),
            "run": dispatched_run.model_dump() if dispatched_run else None,
            **({"added_rounds": inc} if action == "extend" else {}),
        }

    async def start_roundtable(
        self,
        group_id: str,
        *,
        topic: str | None = None,
        member_ids: list[str] | None = None,
        rounds: int = 1,
    ) -> dict[str, Any]:
        """Start a sequential roundtable critique across enabled cli_worker members."""
        group = self.store.get_group(group_id)
        if not group:
            raise ValueError("群聊不存在")

        rounds_clamped = max(1, min(3, int(rounds)))
        all_members = self.store.list_group_members(group_id)
        enabled_cli = {
            m.id: m
            for m in all_members
            if m.adapter_type == "cli_worker" and m.effective_enabled
        }

        order: list[str] = []
        if member_ids:
            for raw_id in member_ids:
                mid = str(raw_id).strip().lower()
                if mid in enabled_cli and mid not in order:
                    order.append(mid)
        else:
            preferred = ["agy", "dsh", "codex"]
            for mid in preferred:
                if mid in enabled_cli and mid not in order:
                    order.append(mid)
            for mid in enabled_cli:
                if mid not in order:
                    order.append(mid)

        if not order:
            raise RuntimeError("没有可用的自动 Worker 成员来发起圆桌互评")

        chain_id = f"rt-{uuid.uuid4().hex[:8]}"
        clean_topic = (topic or "").strip()

        if group.paused:
            from .models import GroupUpdate

            self.store.update_group(group_id, GroupUpdate(paused=False))
            unpaused_group = self.store.get_group(group_id)
            if unpaused_group:
                await self.bus.publish("group_updated", unpaused_group.model_dump(), group_id=group_id)

        if clean_topic:
            self.store.reset_relay_offset(group_id)
            anchor_msg = self.store.append_message(
                group_id=group_id,
                sender_id="user",
                sender_type="human",
                msg_type="chat",
                content=clean_topic,
                mentions=parse_mentions(clean_topic),
                chain_id=chain_id,
                hop=0,
                metadata={"roundtable": True},
            )
            await self.bus.publish("message", anchor_msg.model_dump(), group_id=group_id)
        else:
            recent = self.store.context_messages(group_id, limit=60)
            anchor_msg = next(
                (m for m in reversed(recent) if not m.deleted and m.msg_type == "chat"),
                None,
            )
            if not anchor_msg:
                raise ValueError("当前群聊暂无可互评的消息，请输入圆桌议题")

        order_label = " → ".join(order)
        sys_msg = self.store.append_message(
            group_id=group_id,
            sender_id="system",
            sender_type="system",
            msg_type="system",
            content=f"🎙 已开启圆桌互评（{order_label}，共 {rounds_clamped} 轮）",
            chain_id=chain_id,
            hop=0,
            metadata={
                "reason": "roundtable_start",
                "order": order,
                "rounds": rounds_clamped,
                "anchor_msg_id": anchor_msg.id,
            },
        )
        await self.bus.publish("message", sys_msg.model_dump(), group_id=group_id)

        self._spawn(
            self._run_roundtable(
                group_id=group_id,
                order=order,
                rounds=rounds_clamped,
                anchor_msg_id=anchor_msg.id,
                chain_id=chain_id,
            )
        )
        return {
            "ok": True,
            "order": order,
            "rounds": rounds_clamped,
            "message_id": anchor_msg.id,
        }

    async def _run_roundtable(
        self,
        *,
        group_id: str,
        order: list[str],
        rounds: int,
        anchor_msg_id: int,
        chain_id: str,
    ) -> None:
        total_steps = len(order) * rounds
        step_idx = 0
        completed_steps = 0
        current_trigger_id = anchor_msg_id
        last_speaker_id: str | None = None

        for round_num in range(1, rounds + 1):
            for member_id in order:
                step_idx += 1
                cur_group = self.store.get_group(group_id)
                if not cur_group or anchor_msg_id <= self.store.context_floor(group_id):
                    return
                if cur_group.paused:
                    pause_msg = self.store.append_message(
                        group_id=group_id,
                        sender_id="system",
                        sender_type="system",
                        msg_type="system",
                        content="圆桌互评已随接力暂停而停止。",
                        chain_id=chain_id,
                        hop=step_idx - 1,
                        metadata={
                            "reason": "roundtable_paused",
                            "completed_steps": completed_steps,
                            "total_steps": total_steps,
                        },
                    )
                    await self.bus.publish("message", pause_msg.model_dump(), group_id=group_id)
                    return

                member = self.store.get_member_view(group_id, member_id)
                if not member or not member.effective_enabled or member.adapter_type != "cli_worker":
                    continue

                if step_idx == 1:
                    hint = (
                        f"这是圆桌互评第 1/{total_steps} 棒（第 {round_num}/{rounds} 轮，由你开场）。"
                        f"请围绕 #{anchor_msg_id} 给出你的独立观点、关键假设与风险点；"
                        "本轮按固定顺序依次发言，无需在正文 @ 下一位。"
                    )
                elif last_speaker_id:
                    hint = (
                        f"这是圆桌互评第 {step_idx}/{total_steps} 棒（第 {round_num}/{rounds} 轮）。"
                        f"请先简要评述上一位发言人 {last_speaker_id} 的核心观点（赞同/补充/指出分歧或盲区），"
                        "再给出你的独立看法；本轮按固定顺序依次发言，无需在正文 @ 下一位。"
                    )
                else:
                    hint = (
                        f"这是圆桌互评第 {step_idx}/{total_steps} 棒（第 {round_num}/{rounds} 轮）。"
                        f"请围绕议题 #{anchor_msg_id} 与当前讨论给出你的独立看法与盲区检查；"
                        "本轮按固定顺序依次发言，无需在正文 @ 下一位。"
                    )
                if step_idx == total_steps and total_steps > 1:
                    hint += "你是本场最后一棒，请在结尾附上一两句简短收束（共识与待验证分歧）。"

                run = self.store.create_run(
                    group_id=group_id,
                    member_id=member.id,
                    trigger_msg_id=current_trigger_id,
                    chain_id=chain_id,
                    hop=step_idx,
                    model_used=member.effective_model,
                    roundtable_hint=hint,
                )
                handle = ActiveRunHandle(run_id=run.id, group_id=group_id, member_id=member.id)
                self._active_runs[run.id] = handle
                await self.bus.publish("run_updated", run.model_dump(), group_id=group_id)
                await self._enqueue_member_run(group_id, member.id, run.id)

                reply_msg = await self._execute_run(
                    run.id,
                    current_trigger_id,
                    handle,
                    skip_relay=True,
                    roundtable_hint=hint,
                )
                if handle.cancel_event.is_set():
                    return
                if reply_msg is not None:
                    completed_steps += 1
                    current_trigger_id = reply_msg.id
                    last_speaker_id = member.id

        if completed_steps > 0 and self.store.get_group(group_id):
            done_msg = self.store.append_message(
                group_id=group_id,
                sender_id="system",
                sender_type="system",
                msg_type="system",
                content=f"圆桌互评已完成（共 {completed_steps}/{total_steps} 条发言）。",
                chain_id=chain_id,
                hop=step_idx,
                metadata={
                    "reason": "roundtable_done",
                    "completed_steps": completed_steps,
                    "total_steps": total_steps,
                },
            )
            await self.bus.publish("message", done_msg.model_dump(), group_id=group_id)

    async def close_compactions(self) -> None:
        self._compaction_closed = True
        tasks = list(self._compact_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _queue_compaction(self, session: WorkerSession) -> None:
        """Avoid scheduling a no-op background task on every ordinary turn."""
        cfg = self.settings
        gid = session.group_id
        if self._compaction_closed or gid in self._compact_tasks:
            return
        group = self.store.get_group(gid)
        if not group:
            return
        count, chars, _ = self.store.summary_stats(gid, group.summary_upto_msg_id)
        if count > cfg.summary_message_budget or chars > cfg.summary_char_budget or self._needs_rotation(session):
            task = self._spawn(self._maybe_compact(session))
            self._compact_tasks[gid] = task
            task.add_done_callback(lambda _: self._compact_tasks.pop(gid, None))

    def _needs_rotation(self, session: WorkerSession) -> bool:
        cfg = self.settings
        return cfg.auto_compact_enabled and bool(session.native_session_id) and (
            session.last_input_tokens >= cfg.compact_input_tokens
            or (not session.last_input_tokens and session.turn_count >= cfg.compact_fallback_turns)
        )

    async def _maybe_compact(self, session: WorkerSession) -> None:
        gid, mid = session.group_id, session.member_id
        try:
            group = self.store.get_group(gid)
            if not group:
                return
            cfg = self.settings
            count, chars, last_id = self.store.summary_stats(gid, group.summary_upto_msg_id)
            rotate = self._needs_rotation(session)
            if count and (count > cfg.summary_message_budget or chars > cfg.summary_char_budget or rotate):
                if time.monotonic() < self._summary_backoff_until.get(gid, 0.0):
                    return
                last = self._summary_cooldown.get(gid)
                if last and time.monotonic() - last[0] < 180 and self.store.summary_stats(gid, last[1])[0] < 10:
                    return
                candidates = [
                    m for m in self.store.list_group_members(gid)
                    if m.effective_enabled and m.adapter_type == "cli_worker" and m.harness in self.adapters
                    and not self._member_runs.get((gid, m.id)) and not self._get_member_lock(gid, m.id).locked()
                ]
                if not candidates:
                    return
                admin_id = getattr(group, "admin_member_id", None)
                if admin_id and group.trigger_mode == "smart":
                    candidates = [m for m in candidates if m.id != admin_id]
                    if not candidates:
                        return
                worker = min(
                    candidates,
                    key=lambda m: (
                        bool(admin_id and m.id == admin_id),
                        m.harness != "openai_compat",
                        m.id != mid,
                    ),
                )
                self._summary_cooldown[gid] = (time.monotonic(), last_id)
                try:
                    await self.summarize_group(gid, worker.id, automatic=True)
                except BaseException:
                    # Unconditional 5m backoff on failure or CancelledError so bursts cannot spin-restart.
                    self._summary_backoff_until[gid] = time.monotonic() + 300.0
                    raise
                self._summary_backoff_until.pop(gid, None)
                group = self.store.get_group(gid)
            if not rotate or not group or not group.summary.strip():
                return
            lock = self._get_member_lock(gid, mid)
            if lock.locked() or self._member_runs.get((gid, mid)):
                return
            if self.store.auto_compact(gid, mid, expected_epoch=session.session_epoch,
                                       expected_turn=session.turn_count, summary_upto=group.summary_upto_msg_id):
                await self._publish_session_updated(gid, mid)
        except RuntimeError as exc:
            logger.info("Summary not applied to %s: %s", gid, exc)
        except Exception:
            logger.exception("Automatic summary skipped for %s", gid)

    def _summary_batches(self, group: Group, through: int):
        """Freeze the upper bound; split a very long message without dropping either end."""
        cursor = group.summary_upto_msg_id
        while cursor < through:
            page = self.store.summary_batch(group.id, cursor, through)
            if not page:
                return
            batch, size = [], 0
            overhead = utf16_units(build_summary_prompt(group=group, messages=[]))
            for m in page:
                cost = utf16_units(build_summary_prompt(group=group, messages=[m])) - overhead + 2
                if batch and size + cost > 18000:
                    yield batch
                    batch, size = [], 0
                if cost > 18000:
                    for i in range(0, len(m.content) or 1, 8000):
                        yield [m.model_copy(update={"content": m.content[i:i + 8000]})]
                else:
                    batch.append(m)
                    size += cost
            if batch:
                yield batch
            cursor = page[-1].id

    async def summarize_group(self, group_id: str, member_id: str | None = None,
                              *, automatic: bool = False) -> Message | None:
        """Generate a structured summary message and save it to group.summary."""
        group = self.store.get_group(group_id)
        if not group:
            raise ValueError("群聊不存在")
        members = self.store.list_group_members(group_id)
        chosen: MemberView | None = None
        if member_id:
            chosen = next((m for m in members if m.id == member_id and m.adapter_type == "cli_worker"), None)
        if not chosen:
            chosen = next((m for m in members if m.adapter_type == "cli_worker" and m.effective_enabled), None)
        if not chosen:
            raise RuntimeError("没有可用的自动 Worker 成员来生成总结")

        adapter = self.adapters.get(chosen.harness)
        if not adapter:
            raise RuntimeError(f"适配器不可用: {chosen.harness}")

        run = self.store.create_run(
            group_id=group_id,
            member_id=chosen.id,
            trigger_msg_id=None,
            chain_id=f"sum-{uuid.uuid4().hex[:8]}",
            hop=0,
            model_used=chosen.effective_model,
        )
        handle = ActiveRunHandle(run_id=run.id, group_id=group_id, member_id=chosen.id)
        self._active_runs[run.id] = handle
        await self.bus.publish("run_updated", run.model_dump(), group_id=group_id)
        await self._enqueue_member_run(group_id, chosen.id, run.id)

        terminal_status = "idle"
        emit_forced = None
        stream_closed = False
        vault_token = None
        vault_secret = None
        vault_api_key = None
        vault_key_state = "legacy"
        vault_key_error = ""
        try:
            async with self._get_member_lock(group_id, chosen.id):
                if handle.cancel_event.is_set():
                    await self._finish_cancelled(run)
                    raise RuntimeError("总结任务已取消")

                role = self._slot_role(group_id, chosen.id, summary=True)
                async with self._slot_gate(handle.cancel_event, role=role) as acquired:
                    if not acquired:
                        await self._finish_cancelled(run)
                        raise RuntimeError("总结任务已取消")
                    if handle.cancel_event.is_set():
                        await self._finish_cancelled(run)
                        raise RuntimeError("总结任务已取消")
                    if self.vault is not None:
                        vault_token = self.vault.issue_run_token(
                            run.id, group_id, chosen.id,
                            ttl_sec=min(float(chosen.timeout_sec) + 60.0, 3600.0),
                        )
                        if chosen.harness == "openai_compat":
                            key_name = (getattr(chosen, "api_key_env", None) or "OPENAI_API_KEY").strip() or "OPENAI_API_KEY"
                            vault_api_key, vault_key_state = self.vault.resolve_openai_key(
                                key_name, group_id, chosen.id, getattr(chosen, "api_base", None), run_id=run.id,
                            )
                            if vault_key_state == "ok" and vault_api_key:
                                self.vault.redactor.register(vault_api_key)
                                vault_secret = vault_api_key
                            elif vault_key_state == "denied":
                                vault_key_error = "未授权、解密失败或 api_base 不在绑定允许列表"

                    current_group = self.store.get_group(group_id)
                    if not current_group:
                        updated = self.store.update_run(
                            run.id,
                            status="failed",
                            error_summary="群聊已不存在",
                            finished_at=utc_now(),
                        )
                        if updated:
                            await self.bus.publish("run_updated", updated.model_dump(), group_id=group_id)
                        terminal_status = "error"
                        raise ValueError("群聊不存在")

                    expected = current_group.summary_upto_msg_id
                    previous = current_group.summary
                    through = self.store.summary_stats(group_id, expected)[2]
                    batches = self._summary_batches(current_group, through)
                    messages = next(batches, [])
                    prompt = build_summary_prompt(group=current_group, messages=messages, prev_summary=previous)
                    started = self.store.update_run(
                        run.id,
                        status="running",
                        prompt_text=prompt,
                        started_at=utc_now(),
                    )
                    if started:
                        await self.bus.publish("run_updated", started.model_dump(), group_id=group_id)
                    await self._mark_member_run_running(group_id, chosen.id, run.id)

                    async def _silent_emit(*_args: Any, **_kwargs: Any) -> None:
                        return None

                    if automatic:
                        # Background auto-compaction must not stream ephemeral drafts into chat bubbles.
                        on_stream, emit_forced = None, _silent_emit
                    else:
                        on_stream, emit_forced = self._make_stream_emitter(run.id, group_id, chosen.id)
                        await emit_forced("启动中…", draft_text="")

                    def _on_pid(pid: int) -> None:
                        self.store.update_run(run.id, pid=pid)

                    upto = expected
                    while True:
                        if utf16_units(prompt) > 27000:
                            res = RunResult(ok=False, error_summary="单批纪要超出命令行预算，保留原摘要")
                            break
                        res = self._redact_result(await adapter.run(
                            RunRequest(
                                run_id=run.id,
                                group_id=group_id,
                                member_id=chosen.id,
                                prompt=prompt,
                                cwd=self.settings.runtime_dir,
                                model=chosen.effective_model,
                                timeout_sec=chosen.timeout_sec,
                                ephemeral=True,
                                runtime_dir=self.settings.runtime_dir,
                                access_mode="readonly",
                                api_base=getattr(chosen, "api_base", None),
                                api_key_env=getattr(chosen, "api_key_env", None),
                                vault_api_key=vault_api_key,
                                vault_api_key_state=vault_key_state,
                                vault_api_key_error=vault_key_error,
                                extra_env=({"AGENT_GROUP_RUN_TOKEN": vault_token} if vault_token else {}),
                                static_system_prompt=(
                                    "你是群聊纪要助手，请严格按要求的 Markdown 结构输出简洁准确的会议纪要。"
                                    if chosen.harness == "openai_compat"
                                    else ""
                                ),
                                on_pid=_on_pid,
                                on_stream=on_stream,
                                cancel_event=handle.cancel_event,
                            )
                        ))
                        if handle.cancel_event.is_set():
                            res = RunResult(ok=False, cancelled=True)
                        if not res.ok or res.cancelled:
                            break
                        if not res.text.strip():
                            res = RunResult(ok=False, error_summary="纪要为空，保留原摘要")
                            break
                        next_messages = next(batches, None)
                        batch_last_id = messages[-1].id if messages else expected
                        # Commit after each completed message boundary (never half of a split >18k message)
                        # so cancelling/failing a later batch does not reset progress to 0.
                        finished_msg_boundary = (
                            next_messages is None
                            or (bool(next_messages) and next_messages[0].id > batch_last_id)
                        )
                        if finished_msg_boundary and batch_last_id > expected:
                            if not self.store.save_summary_cas(group_id, expected, previous, batch_last_id, res.text):
                                res = RunResult(ok=False, error_summary="摘要已被其他任务更新，丢弃过期结果")
                                break
                            expected = batch_last_id
                            previous = res.text
                            upto = batch_last_id
                            if automatic:
                                fresh = self.store.get_group(group_id)
                                if fresh:
                                    await self.bus.publish("group_updated", fresh.model_dump(), group_id=group_id)
                        if next_messages is None:
                            break
                        # Yield the member lock after committing progress if a normal run queued behind us.
                        if automatic and finished_msg_boundary and len(self._member_runs.get((group_id, chosen.id), {})) > 1:
                            break
                        messages = next_messages
                        prompt = build_summary_prompt(group=current_group, messages=messages, prev_summary=res.text)
                        self.store.update_run(run.id, prompt_text=prompt)
                    if res.cancelled:
                        stream_closed = True
                        await emit_forced("已取消", draft_text="", done=True, trace=res.trace or None)
                        await self._finish_cancelled(
                            run,
                            stdout_text=res.stdout_text,
                            stderr_text=res.stderr_text,
                            duration_ms=res.duration_ms,
                            trace=res.trace,
                        )
                        raise RuntimeError("总结任务已取消")

                    if not res.ok:
                        stream_closed = True
                        await emit_forced("超时" if res.timed_out else "失败", draft_text="", done=True, trace=res.trace or None)
                        status = "timeout" if res.timed_out else "failed"
                        updated = self.store.update_run(
                            run.id,
                            status=status,
                            stdout_text=res.stdout_text[-8000:],
                            stderr_text=res.stderr_text[-8000:],
                            duration_ms=res.duration_ms,
                            error_summary=res.error_summary or "总结生成失败",
                            finished_at=utc_now(),
                        )
                        if updated:
                            await self.bus.publish("run_updated", updated.model_dump(), group_id=group_id)
                        terminal_status = "error"
                        raise RuntimeError(res.error_summary or "总结生成失败")

                    stream_closed = True
                    await emit_forced("完成", draft_text="", done=True, trace=res.trace or None)
                    updated = self._update_run_compat(
                        run.id,
                        status="succeeded",
                        stdout_text=res.stdout_text[-8000:],
                        stderr_text=res.stderr_text[-4000:],
                        input_tokens=res.input_tokens,
                        output_tokens=res.output_tokens,
                        cache_read_tokens=res.cache_read_tokens,
                        duration_ms=res.duration_ms,
                        finished_at=utc_now(),
                    )
                    if updated:
                        await self.bus.publish("run_updated", updated.model_dump(), group_id=group_id)

                    if automatic:
                        fresh = self.store.get_group(group_id)
                        if fresh:
                            await self.bus.publish("group_updated", fresh.model_dump(), group_id=group_id)
                        return None
                    sum_meta: dict[str, Any] = {"run_id": run.id, "summarized_by": chosen.id, "model_used": chosen.effective_model or "default"}
                    if res.cache_read_tokens is not None:
                        sum_meta["cache_read_tokens"] = res.cache_read_tokens
                        hit_rate = self._compute_cache_hit_rate(res.input_tokens, res.cache_read_tokens)
                        if hit_rate is not None:
                            sum_meta["cache_hit_rate"] = hit_rate
                    if res.trace:
                        sum_meta["trace"] = res.trace
                    msg = self.store.append_message(
                        group_id=group_id,
                        sender_id=chosen.id,
                        sender_type="system",
                        msg_type="summary",
                        content=res.text,
                        chain_id=run.chain_id,
                        hop=0,
                        metadata=sum_meta,
                    )
                    self.store.set_message_pinned(msg.id, True)
                    pinned_msg = self.store.get_message(msg.id) or msg
                    await self.bus.publish("message", pinned_msg.model_dump(), group_id=group_id)
                    await self.bus.publish("group_updated", (self.store.get_group(group_id) or current_group).model_dump(), group_id=group_id)
                    return pinned_msg
        except asyncio.CancelledError:
            handle.cancel_event.set()
            if not stream_closed:
                await self._finish_cancelled(run)
            raise
        except Exception as exc:
            if not stream_closed:
                terminal_status = "error"
                self.store.update_run(run.id, status="failed", error_summary=str(exc), finished_at=utc_now())
            raise
        finally:
            if self.vault is not None:
                if vault_token:
                    self.vault.revoke_run(run.id)
                if vault_secret:
                    self.vault.redactor.unregister(vault_secret)
            if emit_forced is not None and not stream_closed:
                await emit_forced("失败", draft_text="", done=True)
            self._active_runs.pop(run.id, None)
            if run.id in self._member_runs.get((group_id, chosen.id), {}):
                await self._finish_member_run(group_id, chosen.id, run.id, terminal_status)


def _pause_group_patch():
    from .models import GroupUpdate

    return GroupUpdate(paused=True)
