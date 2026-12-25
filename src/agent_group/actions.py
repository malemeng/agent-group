"""Unified Natural-Language Action Engine for agent-group admin commands.

Parses and strips ``[[ACTION: {...}]]`` JSON blocks emitted by the group admin,
validates allowlisted operations strictly, enforces one-step human confirmation
for high-risk operations, executes changes via store/scheduler, publishes SSE
events, and posts concise Chinese system result pills.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .models import (
    GroupMemberOverrideUpdate,
    GroupUpdate,
    MemberCloneRequest,
    MemberCreate,
    MemberUpdate,
)
from .store import DuplicateMemberError, validate_member_id

logger = logging.getLogger(__name__)

# Matches [[ACTION: ...]] blocks (non-greedy across newlines).
ACTION_TAG_RE = re.compile(r"\[\[ACTION:\s*(.*?)\s*\]\]", re.DOTALL)

_VALID_RP_MODES = frozenset({"off", "light", "rich"})
_VALID_TRIGGER_MODES = frozenset({"smart", "mention", "all"})
_VALID_ACCESS_MODES = frozenset({"readonly", "workspace_write", "full_access"})
_VALID_ADMIN_MODES = frozenset({"proactive", "light"})
_VALID_MODEL_SCOPES = frozenset({"group", "global"})
_VALID_HARNESSES = frozenset({"agy", "dsh", "codex", "qoder_cli", "openai_compat", "mcp_live"})

_ACCESS_MODE_LABELS = {
    "readonly": "只读排查",
    "workspace_write": "工作区读写",
    "full_access": "完全权限",
}

_RP_MODE_LABELS = {
    "off": "严肃工程",
    "light": "轻度 RP",
    "rich": "丰富 RP",
}

_TRIGGER_MODE_LABELS = {
    "smart": "智能触发",
    "mention": "仅 @ 触发",
    "all": "全员响应",
}

_ADMIN_MODE_LABELS = {
    "proactive": "全程主动主持",
    "light": "轻度主持",
}

CONTROL_OPS = frozenset({"progress", "retry_task", "handoff", "prioritize", "clear_queue"})

def owner_stop_intent(text: str) -> bool:
    """Only imperative requests, not UI design, quotes, questions or negations."""
    if not text or re.search(r"不要|不能|不许|别停|别取消|不用|不必|如何|怎么|为什么|按钮|功能|指令|接口|代码|示例|测试用例|报错|[?“”「」\x60？]", text):
        return False
    text = re.sub(r"@[A-Za-z0-9_.-]+", " 成员 ", text)
    text = re.sub(r"\s+", "", text).strip("，。！!,")
    return bool(re.fullmatch(
        r"(?:请|麻烦|你|帮我|群主|管理员|先|让|叫|通知|把|将|给|现在|立即|马上|都|全部|所有|其他|这|那|两|个|群友|人|员工|他们|大家|成员|任务|当前|运行中|正在|排队|的|和|及|[、，,]|[a-zA-Z0-9_.-]){0,80}"
        r"(?:停下来?|停一下|先停|停|停止|取消|打断|终止|别再跑)"
        r"(?:所有|其它|其他|这个|本轮|当前|它|他们|成员|和|及|、|的|执行|工作|运行|任务|发言|排队|中|了|吧|一下|[a-zA-Z0-9_.-]){0,50}", text))

STOP_OPS = frozenset({"stop_member", "stop_members", "stop_all"})

ALLOWLISTED_OPS = frozenset(
    {
        # Goal
        "goal_start",
        "goal_pause",
        "goal_resume",
        "goal_extend",
        "goal_done",
        "goal_clear",
        # Collaboration
        "start_roundtable",
        "summarize_group",
        "search_messages",
        *STOP_OPS,
        *CONTROL_OPS,
        "pause_relay",
        "continue_relay",
        # Group config
        "update_group",
        "set_access_mode",
        "set_admin",
        # Members & contacts
        "add_member_to_group",
        "remove_member_from_group",
        "set_member_model",
        "set_member_title",
        "set_member_role",
        "reset_member_session",
        "create_member",
        "clone_member",
        # High-risk
        "delete_group",
        "delete_member",
        "delete_file",
    }
)

HIGH_RISK_OPS = frozenset({"delete_group", "delete_member", "delete_file"})

_ZH_CONFIRM_TOKENS = frozenset(
    {
        "确认",
        "确定",
        "是的",
        "是",
        "可以",
        "可以的",
        "好",
        "好的",
        "好啊",
        "好吧",
        "行",
        "行的",
        "同意",
        "执行",
        "继续",
        "删吧",
        "删除吧",
        "切吧",
        "切换吧",
        "没问题",
        "准了",
        "批准",
        "确认执行",
        "确定执行",
        "确认删除",
        "确定删除",
        "确认切换",
        "确定切换",
        "照做",
        "按这个做",
        "就这么办",
        "就这样",
    }
)

_EN_CONFIRM_PHRASES = (
    "go ahead",
    "do it",
    "run it",
    "yes",
    "yep",
    "yeah",
    "yup",
    "ok",
    "okay",
    "confirm",
    "confirmed",
    "proceed",
    "approved",
    "execute",
    "sure",
)

_NEGATION_RE = re.compile(
    r"(?:不要|不确认|不确定|不同意|不行|不好|别|取消|算了|等等|暂停|暂缓|先不|拒绝|反对|\bno\b|\bnot\b|\bdon'?t\b|\bcancel\b|\bstop\b|\babort\b|\bwait\b|\bnever\b|\bnope\b)",
    re.IGNORECASE,
)


def extract_actions(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Extract and strip ``[[ACTION: {...}]]`` JSON blocks from text safely.

    Malformed JSON blocks are stripped and logged as warnings without raising.
    """
    raw = text or ""
    if "[[ACTION:" not in raw:
        return raw, []

    actions: list[dict[str, Any]] = []

    def _collect(match: re.Match[str]) -> str:
        payload_raw = (match.group(1) or "").strip()
        if not payload_raw:
            logger.warning("Ignoring empty [[ACTION:]] tag")
            return ""
        try:
            parsed = json.loads(payload_raw)
        except json.JSONDecodeError as exc:
            logger.warning("Ignoring malformed [[ACTION:]] JSON: %s (%s)", payload_raw[:160], exc)
            return ""
        if not isinstance(parsed, dict):
            logger.warning("Ignoring non-object [[ACTION:]] payload: %r", type(parsed).__name__)
            return ""
        actions.append(parsed)
        return ""

    cleaned = ACTION_TAG_RE.sub(_collect, raw)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, actions


def is_human_confirmation(text: str) -> bool:
    """Return True only when the latest human message clearly confirms an action."""
    if not text or not isinstance(text, str):
        return False
    # Strip leading @mentions (e.g. "@agy 确认")
    s = re.sub(r"^(?:\s*@[a-zA-Z0-9_-]+\s*)+", "", text).strip()
    if not s:
        return False
    # Reject questions
    if s.endswith(("?", "？")) or any(mark in s for mark in ("吗", "呢")):
        return False
    # Reject negations / cancellations / pauses
    if _NEGATION_RE.search(s):
        return False

    lower = s.lower()
    # Normalize trailing/surrounding punctuation for exact checks
    trimmed = re.sub(r"^[\s,，、。!！.·~～…:：]+|[\s,，、。!！.·~～…:：]+$", "", lower)
    if not trimmed:
        return False

    if trimmed in _ZH_CONFIRM_TOKENS:
        return True
    if trimmed in _EN_CONFIRM_PHRASES:
        return True

    # Allow short composed confirmations like "好的，执行吧" / "确认，删吧" / "yes, go ahead"
    if len(trimmed) <= 40:
        parts = [p.strip() for p in re.split(r"[,，、。\s!！.]+", trimmed) if p.strip()]
        if parts:
            norm_parts = [p[:-1] if p.endswith("吧") and p not in _ZH_CONFIRM_TOKENS else p for p in parts]
            matched_all = all(
                (p in _ZH_CONFIRM_TOKENS or np in _ZH_CONFIRM_TOKENS or p in _EN_CONFIRM_PHRASES)
                for p, np in zip(parts, norm_parts)
            )
            if matched_all:
                return True
            # Handle multi-word English phrases like "ok go ahead" / "yes do it"
            residual = trimmed
            hit_any = False
            for phrase in _EN_CONFIRM_PHRASES:
                pattern = r"\b" + re.escape(phrase) + r"\b"
                if re.search(pattern, residual):
                    residual = re.sub(pattern, " ", residual)
                    hit_any = True
            if hit_any and not re.sub(r"[,，、。\s!！.]+", "", residual):
                return True

    return False


def _clean_member_id(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return raw.strip().lstrip("@").strip()


def _parse_int(value: Any, *, name: str, min_val: int, max_val: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} 必须是整数")
    try:
        num = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是整数") from exc
    if num < min_val or num > max_val:
        raise ValueError(f"{name} 必须在 {min_val}–{max_val} 之间")
    return num


def _is_high_risk(op: str, action: dict[str, Any]) -> bool:
    if op in HIGH_RISK_OPS:
        return True
    if op == "set_access_mode":
        mode = str(action.get("access_mode") or "").strip().lower()
        return mode == "full_access"
    return False


def _safe_unlink_data_file(data_dir: Path | None, file_path: Path | None) -> None:
    if file_path is None:
        return
    try:
        resolved = file_path.resolve()
        if data_dir is not None:
            root = data_dir.resolve()
            if resolved == root or not resolved.is_relative_to(root):
                return
        if resolved.is_file():
            resolved.unlink()
    except OSError:
        pass


def _safe_avatar_path(scheduler: Any, filename: str) -> Path | None:
    settings = getattr(scheduler, "settings", None)
    data_dir = getattr(settings, "data_dir", None) if settings is not None else None
    if data_dir is None:
        return None
    if not filename or "/" in filename or "\\" in filename or ".." in filename or filename.startswith("."):
        return None
    return Path(data_dir) / "avatars" / filename


async def _emit_pill(
    scheduler: Any,
    group_id: str,
    content: str,
    *,
    chain_id: str,
    hop: int = 0,
    metadata: dict[str, Any] | None = None,
) -> None:
    if not scheduler.store.get_group(group_id):
        return
    msg = scheduler.store.append_message(
        group_id=group_id,
        sender_id="system",
        sender_type="system",
        msg_type="system",
        content=content,
        chain_id=chain_id,
        hop=hop,
        metadata=metadata or {},
    )
    await scheduler.bus.publish("message", msg.model_dump(), group_id=group_id)


def _spawn_detached(scheduler: Any, coro: Any) -> None:
    spawn = getattr(scheduler, "_spawn", None)
    if callable(spawn):
        spawn(coro)
    else:
        asyncio.create_task(coro)


def _outcome(
    op: str,
    ok: bool,
    status: str,
    summary: str,
    **extra: Any,
) -> dict[str, Any]:
    res: dict[str, Any] = {
        "op": op,
        "ok": ok,
        "status": status,
        "summary": summary,
    }
    res.update(extra)
    return res


def _describe_high_risk(scheduler: Any, group_id: str, op: str, action: dict[str, Any]) -> str:
    store = scheduler.store
    if op == "delete_group":
        target_gid = str(action.get("group_id") or "").strip() or group_id
        grp = store.get_group(target_gid)
        if grp:
            return f"删除群聊「{grp.name}」（{grp.id}）及全部消息记录"
        return f"删除群聊（{target_gid}）"
    if op == "delete_member":
        mid = _clean_member_id(action.get("member_id"))
        member = store.get_member(mid) if mid else None
        if member:
            return f"永久删除成员 @{mid}（{member.display_name}）"
        return f"永久删除成员 @{mid or '(未指定)'}"
    if op == "delete_file":
        att_id = str(action.get("attachment_id") or "").strip()
        att = store.get_attachment(att_id) if att_id else None
        if att:
            return f"删除群文件「{att.original_name}」（{att.id}）"
        return f"删除群文件（{att_id or '(未指定)'}）"
    if op == "set_access_mode":
        grp = store.get_group(group_id)
        name = grp.name if grp else group_id
        return f"将群「{name}」权限模式切换为完全权限（full_access）"
    return f"执行高风险操作 {op}"


async def execute_actions(
    scheduler: Any,
    group_id: str,
    actions: list[dict[str, Any]],
    *,
    admin_member_id: str | None = None,
    latest_human_text: str = "",
    chain_id: str | None = None,
    hop: int = 0,
    trigger_msg_id: int | None = None,
) -> list[dict[str, Any]]:
    """Validate and execute a list of admin action dicts.

    Returns a list of outcome dicts suitable for ``message.metadata["actions"]``.
    """
    if not actions:
        return []

    eff_chain_id = chain_id or f"act-{uuid.uuid4().hex[:8]}"
    outcomes: list[dict[str, Any]] = []
    human_confirmed = is_human_confirmation(latest_human_text)

    for raw_action in actions:
        if not isinstance(raw_action, dict):
            outcomes.append(_outcome("unknown", False, "error", "⚠️ 无效动作指令：必须是 JSON 对象"))
            continue

        op = str(raw_action.get("op") or "").strip().lower()
        if not op or op not in ALLOWLISTED_OPS:
            summary = f"⚠️ 不支持的操作指令：{op or '(空)'}"
            await _emit_pill(
                scheduler,
                group_id,
                summary,
                chain_id=eff_chain_id,
                hop=hop,
                metadata={"action": op, "status": "error", "trigger_msg_id": trigger_msg_id},
            )
            outcomes.append(_outcome(op or "unknown", False, "error", summary))
            continue

        if op in STOP_OPS or op in CONTROL_OPS:
            text = latest_human_text.strip()
            # Only explicit owner intent can cancel or replay a job. A model's tag
            # alone, a quoted instruction or a system-generated review is not consent.
            denied = not text or bool(re.search(r"不要|不许|不用|不必|不要再|别再重试|功能|按钮|怎么实现|示例|[？?]", text))
            if op in STOP_OPS:
                denied = not (owner_stop_intent(text) or text.startswith("/停止 "))
                if op == "stop_all" and not re.search(r"所有|全部|全体|@all|大家",text,re.I):
                    denied = True
                targets = {x.lower() for x in re.findall(r"@([a-zA-Z0-9_-]+)", text)}
                targets.discard(str(admin_member_id).lower())
                targets.discard("all")
                selected = raw_action.get("member_ids") if op=="stop_members" else [raw_action.get("member_id")]
                if targets and (op=="stop_all" or not isinstance(selected,list) or
                                any(_clean_member_id(mid).lower() not in targets for mid in selected)):
                    denied = True
            elif op == "progress":
                denied = False
            else:
                pattern = {"retry_task":"重试|重跑|重新执行","handoff":"转交|改派|接手|移交",
                           "prioritize":"优先|插队|提前|延后|置顶","clear_queue":"清队|清空排队|清理排队|清空队列"}[op]
                denied = denied or not re.search(pattern,text)
            if denied:
                summary = "未确认明确的任务管理指令，未改变任务。请使用 /进度 查看任务编号后再操作。"
                await _emit_pill(scheduler, group_id, summary, chain_id=eff_chain_id, hop=hop)
                outcomes.append(_outcome(op, False, "error", summary))
                continue

        # High-risk guard: bound to a stored pending action + human confirmation carrying its id.
        if _is_high_risk(op, raw_action):
            pending_id = str(raw_action.get("confirm_id") or "").strip()
            if pending_id:
                consumer = getattr(scheduler.store, "consume_pending_action", None)
                pending = None
                # Strict whole-sentence whitelist: optional leading @mention, then one of the
                # confirmation verbs, the exact id, and nothing but trailing punctuation.
                # Any prefix/suffix (不/不要/拒绝/取消/多余字符…) fails the fullmatch.
                stripped = re.sub(
                    r"^(?:\s*@[A-Za-z0-9_-]+\s*)+", "", (latest_human_text or "").strip()
                ).strip()
                strict_match = re.fullmatch(
                    r"(?:确认|确定|同意|批准|执行|confirm|approve|yes|ok)"
                    r"\s*[#＃]?\s*(" + re.escape(pending_id) + r")\s*[。.!！]*",
                    stripped,
                    flags=re.IGNORECASE,
                )
                if strict_match and callable(consumer):
                    pending = consumer(group_id, pending_id)
                if pending is not None and str(pending.get("op") or "") == op:
                    # Trust only the stored params snapshot; ignore any re-supplied params.
                    raw_action = dict(pending.get("params") or {})
                    raw_action["op"] = op
                else:
                    summary = (
                        f"⚠️ 高风险操作确认无效（确认号 #{pending_id} 不存在、已过期、"
                        f"已使用，或未出现在群主确认消息中）：{op}"
                    )
                    await _emit_pill(
                        scheduler,
                        group_id,
                        summary,
                        chain_id=eff_chain_id,
                        hop=hop,
                        metadata={
                            "action": op,
                            "status": "error",
                            "pending_id": pending_id,
                            "trigger_msg_id": trigger_msg_id,
                        },
                    )
                    outcomes.append(_outcome(op, False, "error", summary))
                    continue
            else:
                desc = _describe_high_risk(scheduler, group_id, op, raw_action)
                params = {k: v for k, v in raw_action.items() if k not in ("confirmed", "confirm_id")}
                new_pending_id = uuid.uuid4().hex[:6]
                now_dt = datetime.now(timezone.utc)
                created_at = now_dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")
                expires_at = (now_dt + timedelta(minutes=10)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                payload = {
                    "id": new_pending_id,
                    "op": op,
                    "params": params,
                    "summary": desc,
                    "requested_by_admin": admin_member_id,
                    "requested_msg_id": trigger_msg_id,
                    "created_at": created_at,
                    "expires_at": expires_at,
                }
                setter = getattr(scheduler.store, "set_pending_action", None)
                if callable(setter):
                    setter(group_id, json.dumps(payload, ensure_ascii=False))
                summary = (
                    f"⚠️ 高风险操作需群主确认：{desc}\n"
                    f"请群主回复「确认 #{new_pending_id}」（10 分钟内有效）；"
                    f"管理员复核时须带 confirm_id=\"{new_pending_id}\"，仅按本次授权参数执行。"
                )
                await _emit_pill(
                    scheduler,
                    group_id,
                    summary,
                    chain_id=eff_chain_id,
                    hop=hop,
                    metadata={
                        "action": op,
                        "status": "needs_confirmation",
                        "pending_id": new_pending_id,
                        "expires_at": expires_at,
                        "trigger_msg_id": trigger_msg_id,
                    },
                )
                outcomes.append(
                    _outcome(
                        op,
                        False,
                        "needs_confirmation",
                        summary,
                        pending_id=new_pending_id,
                        expires_at=expires_at,
                    )
                )
                continue

        try:
            result = await _execute_single_action(
                scheduler,
                group_id,
                op,
                raw_action,
                admin_member_id=admin_member_id,
                chain_id=eff_chain_id,
                hop=hop,
                trigger_msg_id=trigger_msg_id,
            )
        except (ValueError, RuntimeError, KeyError, DuplicateMemberError) as exc:
            summary = f"⚠️ 执行 {op} 失败：{exc}"
            await _emit_pill(
                scheduler,
                group_id,
                summary,
                chain_id=eff_chain_id,
                hop=hop,
                metadata={"action": op, "status": "error", "trigger_msg_id": trigger_msg_id},
            )
            result = _outcome(op, False, "error", summary)
        except Exception as exc:
            logger.exception("Unexpected error executing action %s in group %s", op, group_id)
            summary = f"⚠️ 执行 {op} 异常：{type(exc).__name__}: {exc}"
            await _emit_pill(
                scheduler,
                group_id,
                summary,
                chain_id=eff_chain_id,
                hop=hop,
                metadata={"action": op, "status": "error", "trigger_msg_id": trigger_msg_id},
            )
            result = _outcome(op, False, "error", summary)

        outcomes.append(result)

    return outcomes


async def _execute_single_action(
    scheduler: Any,
    group_id: str,
    op: str,
    action: dict[str, Any],
    *,
    admin_member_id: str | None,
    chain_id: str,
    hop: int,
    trigger_msg_id: int | None,
) -> dict[str, Any]:
    store = scheduler.store
    bus = scheduler.bus
    meta_base: dict[str, Any] = {"action": op, "trigger_msg_id": trigger_msg_id}

    # ── Goal ops ─────────────────────────────────────────────────────────────
    if op == "goal_start":
        goal = str(action.get("goal") or "").strip()
        if not goal:
            raise ValueError("缺少 goal 参数")
        max_rounds = _parse_int(action.get("max_rounds", 120), name="max_rounds", min_val=1, max_val=2000)
        await scheduler.start_goal(
            group_id,
            goal,
            max_rounds=max_rounds,
            admin_member_id=admin_member_id,
        )
        short_goal = goal if len(goal) <= 60 else goal[:57] + "…"
        summary = f"🎯 已开启目标托管：{short_goal}（上限 {max_rounds} 轮）"
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "executed"})
        return _outcome(op, True, "executed", summary, goal=goal, max_rounds=max_rounds)

    if op in ("goal_pause", "goal_resume", "goal_done", "goal_clear"):
        ctl_map = {
            "goal_pause": ("pause", "⏸ 已暂停目标托管"),
            "goal_resume": ("resume", "▶️ 已恢复目标托管"),
            "goal_done": ("done", "🎯 目标已标记完成"),
            "goal_clear": ("clear", "🧹 已清除托管目标"),
        }
        ctl_action, summary = ctl_map[op]
        await scheduler.control_goal(group_id, ctl_action)
        return _outcome(op, True, "executed", summary)

    if op == "goal_extend":
        add_rounds = _parse_int(action.get("add_rounds", 60), name="add_rounds", min_val=1, max_val=2000)
        res = await scheduler.control_goal(group_id, "extend", add_rounds=add_rounds)
        add_rounds = res.get("added_rounds", add_rounds)
        new_max = res["group"]["goal_max_rounds"]
        summary = f"🎯 已延续目标托管（+{add_rounds} 轮，当前上限 {new_max} 轮）"
        return _outcome(op, True, "executed", summary, add_rounds=add_rounds, goal_max_rounds=new_max)

    # ── Collaboration ops ────────────────────────────────────────────────────
    if op == "start_roundtable":
        topic = action.get("topic")
        if topic is not None and not isinstance(topic, str):
            raise ValueError("topic 必须是字符串")
        raw_ids = action.get("member_ids")
        member_ids: list[str] | None = None
        if raw_ids is not None:
            if not isinstance(raw_ids, list):
                raise ValueError("member_ids 必须是字符串列表")
            member_ids = [_clean_member_id(x) for x in raw_ids if _clean_member_id(x)]
        rounds = _parse_int(action.get("rounds", 1), name="rounds", min_val=1, max_val=3)
        res = await scheduler.start_roundtable(
            group_id,
            topic=topic,
            member_ids=member_ids,
            rounds=rounds,
        )
        order_label = " → ".join(res.get("order") or [])
        summary = f"🎙 已开启圆桌互评（{order_label}，共 {rounds} 轮）"
        return _outcome(op, True, "scheduled", summary, order=res.get("order"), rounds=rounds)

    if op == "summarize_group":
        raw_mid = action.get("member_id")
        target_mid = _clean_member_id(raw_mid) if raw_mid is not None else None
        if target_mid:
            mv = store.get_member_view(group_id, target_mid)
            if not mv or mv.adapter_type != "cli_worker":
                raise ValueError(f"成员 @{target_mid} 不存在或不支持自动生成总结")
        label = f"@{target_mid}" if target_mid else "默认成员"

        async def _run_summary() -> None:
            try:
                await scheduler.summarize_group(group_id, member_id=target_mid or None)
            except Exception as exc:
                logger.exception("Detached summarize_group failed for group %s", group_id)
                await _emit_pill(
                    scheduler,
                    group_id,
                    f"⚠️ 群聊总结失败：{exc}",
                    chain_id=chain_id,
                    hop=hop,
                    metadata={**meta_base, "status": "error"},
                )

        _spawn_detached(scheduler, _run_summary())
        summary = f"📝 已启动群聊总结任务（执行者：{label}），完成后将自动置顶纪要"
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "scheduled"})
        return _outcome(op, True, "scheduled", summary, member_id=target_mid)

    if op == "search_messages":
        query = str(action.get("query") or "").strip()
        if not query:
            raise ValueError("缺少 query 参数")
        hits = store.search_messages(group_id, query, limit=10)
        compact_hits = [
            {
                "id": m.id,
                "sender_id": m.sender_id,
                "snippet": " ".join((m.content or "").split())[:80],
            }
            for m in hits
        ]
        if not compact_hits:
            summary = f"🔍 搜索「{query}」：未找到匹配消息"
        else:
            lines = [f"🔍 搜索「{query}」命中 {len(compact_hits)} 条："]
            for item in compact_hits[:5]:
                lines.append(f"  [#{item['id']}] {item['sender_id']}: {item['snippet']}")
            if len(compact_hits) > 5:
                lines.append(f"  …其余 {len(compact_hits) - 5} 条请用群搜索面板查看")
            summary = "\n".join(lines)
        await _emit_pill(
            scheduler,
            group_id,
            summary,
            chain_id=chain_id,
            hop=hop,
            metadata={**meta_base, "status": "executed", "query": query, "results": compact_hits},
        )
        return _outcome(op, True, "executed", summary, query=query, count=len(compact_hits), results=compact_hits)

    if op in CONTROL_OPS:
        summary = await scheduler.manage_task(group_id, admin_member_id, {**action,"op":op})
        await _emit_pill(scheduler,group_id,summary,chain_id=chain_id,hop=hop,
                         metadata={**meta_base,"status":"executed"})
        return _outcome(op,True,"executed",summary)

    if op in STOP_OPS:
        group = store.get_group(group_id)
        if not group or not admin_member_id or group.admin_member_id != admin_member_id:
            raise ValueError("仅当前会话管理员可以停止成员任务")
        if action.get("group_id", group_id) != group_id:
            raise ValueError("不能跨会话停止任务")
        ids = None
        if op == "stop_all":
            if set(action) - {"op", "group_id"}:
                raise ValueError("停止指定成员请使用 stop_member 或 stop_members")
        else:
            raw = [action.get("member_id")] if op == "stop_member" else action.get("member_ids")
            if not isinstance(raw, list) or not raw or not all(_clean_member_id(x) for x in raw):
                raise ValueError("请提供需要停止的成员 ID")
            roster = {m.id.lower(): m.id for m in store.list_group_members(group_id)}
            ids = {roster.get(_clean_member_id(x).lower()) for x in raw}
            if None in ids or admin_member_id in ids:
                raise ValueError("只能停止本会话内的其他成员，请核对成员 ID")
        requested = await scheduler.cancel_member_runs(group_id, admin_member_id, ids)
        count = sum(len(v) for v in requested.values())
        if count:
            summary = f"已向 {'、'.join(requested)} 的 {count} 个任务发送停止请求，等待确认。"
        else:
            summary = "没有需要停止的成员任务（已结束或已请求停止）。"
        status = "requested" if count else "idle"
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop,
                         metadata={**meta_base, "status": status, "requested": requested})
        return _outcome(op, True, status, summary, requested=requested)

    if op == "pause_relay":
        paused_val = action.get("paused")
        if not isinstance(paused_val, bool):
            raise ValueError("paused 必须是布尔值 (true/false)")
        updated = store.update_group(group_id, GroupUpdate(paused=paused_val))
        if not updated:
            raise ValueError("群聊不存在")
        await bus.publish("group_updated", updated.model_dump(), group_id=group_id)
        summary = "⏸ 已暂停自动接力" if paused_val else "▶️ 已恢复自动接力"
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "executed"})
        return _outcome(op, True, "executed", summary, paused=paused_val)

    if op == "continue_relay":
        add_hops = _parse_int(action.get("add_hops", 6), name="add_hops", min_val=1, max_val=20)
        gen_before = scheduler.auto_flush_gen(group_id)
        g, paused_msg_id, consumed_hop = store.consume_hop_limit_pause(group_id, add_hops)
        if not g:
            raise ValueError("群聊不存在")
        manual_fallback = False
        if not consumed_hop:
            # Compatibility: explicit manual pauses could still be lifted by this action.
            # Repeated calls on an already-unpaused group never bump the offset again.
            cur = store.get_group(group_id)
            if cur and cur.paused and cur.goal_status not in ("waiting_user", "paused"):
                g, paused_msg_id = store.consume_relay_pause(group_id, add_hops)
                manual_fallback = True
        total_limit = g.max_relay_hops + g.relay_hop_offset
        if not consumed_hop and not manual_fallback:
            return _outcome(
                op, True, "executed", "当前不在接力上限暂停状态，未重复延长",
                add_hops=0, limit=total_limit,
            )
        summary = f"🔄 已延长自动接力上限（+{add_hops} 轮），当前上限 {total_limit} 轮"
        await bus.publish("group_updated", g.model_dump(), group_id=group_id)
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "executed"})
        if consumed_hop:
            _spawn_detached(
                scheduler,
                scheduler.resume_after_unpause(
                    group_id,
                    source="continue-relay",
                    trigger_msg_id=paused_msg_id,
                    gen_before=gen_before,
                ),
            )
        return _outcome(op, True, "executed", summary, add_hops=add_hops, limit=total_limit)

    # ── Group config ops ─────────────────────────────────────────────────────
    if op == "update_group":
        if "access_mode" in action and action["access_mode"] is not None:
            raise ValueError("更改权限模式请使用 set_access_mode 指令（切换为 full_access 需群主确认）")
        patch_kwargs: dict[str, Any] = {}
        changed_desc: list[str] = []

        if "name" in action and action["name"] is not None:
            name = str(action["name"]).strip()
            if not name or len(name) > 120:
                raise ValueError("群名称需为 1–120 字")
            patch_kwargs["name"] = name
            changed_desc.append(f"群名=「{name}」")
        if "announcement" in action and action["announcement"] is not None:
            ann = str(action["announcement"])
            patch_kwargs["announcement"] = ann
            changed_desc.append("群公告已更新")
        if "workspace_path" in action:
            raw_ws = action["workspace_path"]
            ws = str(raw_ws).strip() if raw_ws is not None else None
            patch_kwargs["workspace_path"] = ws or None
            changed_desc.append(f"工作区={ws or '已解绑'}")
        if "rp_mode" in action and action["rp_mode"] is not None:
            rp = str(action["rp_mode"]).strip().lower()
            if rp not in _VALID_RP_MODES:
                raise ValueError("rp_mode 仅支持 off / light / rich")
            patch_kwargs["rp_mode"] = rp
            changed_desc.append(f"表达模式={_RP_MODE_LABELS[rp]}({rp})")
        if "trigger_mode" in action and action["trigger_mode"] is not None:
            tm = str(action["trigger_mode"]).strip().lower()
            if tm not in _VALID_TRIGGER_MODES:
                raise ValueError("trigger_mode 仅支持 smart / mention / all")
            patch_kwargs["trigger_mode"] = tm
            changed_desc.append(f"触发模式={_TRIGGER_MODE_LABELS[tm]}({tm})")
        if "max_relay_hops" in action and action["max_relay_hops"] is not None:
            hops = _parse_int(action["max_relay_hops"], name="max_relay_hops", min_val=1, max_val=50)
            patch_kwargs["max_relay_hops"] = hops
            changed_desc.append(f"接力上限={hops}")

        if not patch_kwargs:
            raise ValueError("update_group 未提供可更新字段（支持 name/announcement/workspace_path/rp_mode/trigger_mode/max_relay_hops）")

        updated = store.update_group(group_id, GroupUpdate(**patch_kwargs))
        if not updated:
            raise ValueError("群聊不存在")
        await bus.publish("group_updated", updated.model_dump(), group_id=group_id)
        summary = f"⚙️ 已更新群设置：{'，'.join(changed_desc)}"
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "executed"})
        return _outcome(op, True, "executed", summary, changed=list(patch_kwargs.keys()))

    if op == "set_access_mode":
        mode = str(action.get("access_mode") or "").strip().lower()
        if mode not in _VALID_ACCESS_MODES:
            raise ValueError("access_mode 仅支持 readonly / workspace_write / full_access")
        updated = store.update_group(group_id, GroupUpdate(access_mode=mode))  # type: ignore[arg-type]
        if not updated:
            raise ValueError("群聊不存在")
        await bus.publish("group_updated", updated.model_dump(), group_id=group_id)
        icon = "⚠️" if mode == "full_access" else "🔒"
        summary = f"{icon} 已切换群权限模式为 {_ACCESS_MODE_LABELS[mode]}（{mode}）"
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "executed"})
        return _outcome(op, True, "executed", summary, access_mode=mode)

    if op == "set_admin":
        group = store.get_group(group_id)
        if not group:
            raise ValueError("群聊不存在")
        raw_mid = action.get("member_id")
        mid = _clean_member_id(raw_mid) if raw_mid is not None else ""
        new_mode = group.admin_mode
        if "admin_mode" in action and action["admin_mode"] is not None:
            am = str(action["admin_mode"]).strip().lower()
            if am not in _VALID_ADMIN_MODES:
                raise ValueError("admin_mode 仅支持 proactive / light")
            new_mode = am  # type: ignore[assignment]
        mode_label = _ADMIN_MODE_LABELS[new_mode]
        if not mid:
            updated = store.update_group(group_id, GroupUpdate(admin_member_id=None, admin_mode=new_mode))
            summary = "👑 已卸任群管理员"
        else:
            mv = store.get_member_view(group_id, mid)
            if not mv:
                raise ValueError(f"成员 @{mid} 不在当前群聊中")
            updated = store.update_group(group_id, GroupUpdate(admin_member_id=mid, admin_mode=new_mode))
            summary = f"👑 已任命 @{mid}（{mv.display_name}）为群管理员（{mode_label}）"
        if not updated:
            raise ValueError("群聊不存在")
        await bus.publish("group_updated", updated.model_dump(), group_id=group_id)
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "executed"})
        return _outcome(op, True, "executed", summary, member_id=mid or None, admin_mode=new_mode)

    # ── Members & contacts ops ───────────────────────────────────────────────
    if op == "add_member_to_group":
        mid = _clean_member_id(action.get("member_id"))
        if not mid:
            raise ValueError("缺少 member_id 参数")
        member = store.get_member(mid)
        if not member:
            raise ValueError(f"成员 @{mid} 不存在")
        already_in = store.get_member_view(group_id, mid) is not None
        view = store.add_group_member(group_id, mid)
        if not view:
            raise ValueError("群聊或成员不存在")
        enriched = scheduler.enrich_member_views(group_id, [view])[0]
        await bus.publish("member_updated", enriched.model_dump(), group_id=group_id)
        summary = (
            f"ℹ️ @{mid}（{member.display_name}）已在群聊中"
            if already_in
            else f"➕ 已拉入 @{mid}（{member.display_name}）加入本群"
        )
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "executed"})
        return _outcome(op, True, "executed", summary, member_id=mid)

    if op == "remove_member_from_group":
        mid = _clean_member_id(action.get("member_id"))
        if not mid:
            raise ValueError("缺少 member_id 参数")
        group_before = store.get_group(group_id)
        if not group_before:
            raise ValueError("群聊不存在")
        was_admin = group_before.admin_member_id == mid
        member = store.get_member(mid)
        display_name = member.display_name if member else mid
        ok = store.remove_group_member(group_id, mid)
        if not ok:
            raise ValueError(f"成员 @{mid} 不在当前群聊中")
        if was_admin:
            updated_g = store.get_group(group_id)
            if updated_g:
                await bus.publish("group_updated", updated_g.model_dump(), group_id=group_id)
        await bus.publish("member_updated", {"id": mid, "group_id": group_id, "removed": True}, group_id=group_id)
        summary = f"➖ 已将 @{mid}（{display_name}）移出本群"
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "executed"})
        return _outcome(op, True, "executed", summary, member_id=mid)

    if op == "set_member_model":
        mid = _clean_member_id(action.get("member_id"))
        if not mid:
            raise ValueError("缺少 member_id 参数")
        scope = str(action.get("scope") or "group").strip().lower()
        if scope not in _VALID_MODEL_SCOPES:
            raise ValueError("scope 仅支持 group 或 global")
        clear_model = action.get("clear") is True
        raw_model = action.get("model")
        model = str(raw_model).strip() if raw_model is not None else ""
        if not clear_model and not model:
            raise ValueError("缺少有效的 model 参数")

        if scope == "group":
            if store.get_member_view(group_id, mid) is None:
                raise ValueError(f"成员 @{mid} 不在当前群聊中")
            patch = (
                GroupMemberOverrideUpdate(clear_model_override=True)
                if clear_model
                else GroupMemberOverrideUpdate(model_override=model)
            )
            view = store.update_group_member_override(group_id, mid, patch)
            if not view:
                raise ValueError(f"无法更新 @{mid} 的本群模型")
            enriched = scheduler.enrich_member_views(group_id, [view])[0]
            await bus.publish("member_updated", enriched.model_dump(), group_id=group_id)
            summary = (
                f"⚙️ 已清除 @{mid} 的本群模型覆盖（恢复默认）"
                if clear_model
                else f"⚙️ 已切换 @{mid} 模型为 {model}（本群）"
            )
        else:
            if store.get_member(mid) is None:
                raise ValueError(f"成员 @{mid} 不存在")
            g_patch = MemberUpdate(clear_model=True) if clear_model else MemberUpdate(model=model)
            updated_m = store.update_member(mid, g_patch)
            if not updated_m:
                raise ValueError(f"无法更新 @{mid} 的全局模型")
            await bus.publish("member_updated", updated_m.model_dump())
            summary = (
                f"⚙️ 已清除 @{mid} 的全局默认模型"
                if clear_model
                else f"⚙️ 已切换 @{mid} 模型为 {model}（全局）"
            )
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "executed"})
        return _outcome(op, True, "executed", summary, member_id=mid, model=None if clear_model else model, scope=scope)

    if op == "set_member_title":
        mid = _clean_member_id(action.get("member_id"))
        if not mid:
            raise ValueError("缺少 member_id 参数")
        if "title" not in action or action["title"] is None:
            raise ValueError("缺少 title 参数")
        title = str(action["title"]).strip()
        if len(title) > 40:
            raise ValueError("群头衔最长 40 字")
        if store.get_member_view(group_id, mid) is None:
            raise ValueError(f"成员 @{mid} 不在当前群聊中")
        patch = (
            GroupMemberOverrideUpdate(title_override=title)
            if title
            else GroupMemberOverrideUpdate(clear_title_override=True)
        )
        view = store.update_group_member_override(group_id, mid, patch)
        if not view:
            raise ValueError(f"无法更新 @{mid} 的群头衔")
        enriched = scheduler.enrich_member_views(group_id, [view])[0]
        await bus.publish("member_updated", enriched.model_dump(), group_id=group_id)
        summary = f"🏷️ 已将 @{mid} 群头衔改为「{title}」" if title else f"🏷️ 已清除 @{mid} 的本群头衔覆盖"
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "executed"})
        return _outcome(op, True, "executed", summary, member_id=mid, title=title)

    if op == "set_member_role":
        mid = _clean_member_id(action.get("member_id"))
        if not mid:
            raise ValueError("缺少 member_id 参数")
        if "role_prompt" not in action or action["role_prompt"] is None:
            raise ValueError("缺少 role_prompt 参数")
        role_prompt = str(action["role_prompt"])
        if store.get_member_view(group_id, mid) is None:
            raise ValueError(f"成员 @{mid} 不在当前群聊中")
        patch = (
            GroupMemberOverrideUpdate(role_override=role_prompt)
            if role_prompt.strip()
            else GroupMemberOverrideUpdate(clear_role_override=True)
        )
        view = store.update_group_member_override(group_id, mid, patch)
        if not view:
            raise ValueError(f"无法更新 @{mid} 的本群人设")
        enriched = scheduler.enrich_member_views(group_id, [view])[0]
        await bus.publish("member_updated", enriched.model_dump(), group_id=group_id)
        summary = (
            f"🎭 已更新 @{mid} 的本群人设（{len(role_prompt)} 字）"
            if role_prompt.strip()
            else f"🎭 已恢复 @{mid} 的默认人设"
        )
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "executed"})
        return _outcome(op, True, "executed", summary, member_id=mid)

    if op == "reset_member_session":
        mid = _clean_member_id(action.get("member_id"))
        if not mid:
            raise ValueError("缺少 member_id 参数")
        if store.get_member(mid) is None:
            raise ValueError(f"成员 @{mid} 不存在")
        new_epoch = store.reset_member_session(group_id, mid, reason="admin_action")
        ws = store.get_worker_session(group_id, mid)
        if ws is not None:
            await scheduler.bus.publish("session_updated", ws.model_dump(), group_id=group_id)
        summary = f"🔄 已重置 @{mid} 的会话记忆（epoch={new_epoch}），下次发言将按窗口摘要重新加载"
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "executed"})
        return _outcome(op, True, "executed", summary, member_id=mid, session_epoch=new_epoch)

    if op == "create_member":
        raw_id = _clean_member_id(action.get("id"))
        mid = validate_member_id(raw_id)
        display_name = str(action.get("display_name") or "").strip()
        if not display_name or len(display_name) > 60:
            raise ValueError("display_name 需为 1–60 字")
        harness = str(action.get("harness") or "").strip()
        if harness not in _VALID_HARNESSES:
            raise ValueError(f"不支持的 harness：{harness}（支持 {', '.join(sorted(_VALID_HARNESSES))}）")
        adapter_type = "mcp_live" if harness == "mcp_live" else "cli_worker"
        payload = MemberCreate(
            id=mid,
            display_name=display_name,
            group_title=(str(action.get("group_title")).strip() if action.get("group_title") is not None else "群友") or "群友",
            adapter_type=adapter_type,  # type: ignore[arg-type]
            harness=harness,  # type: ignore[arg-type]
            role_prompt=str(action.get("role_prompt") or ""),
            model=(str(action["model"]).strip() or None) if action.get("model") is not None else None,
            api_base=(str(action["api_base"]).strip() or None) if action.get("api_base") is not None else None,
            api_key_env=(str(action["api_key_env"]).strip() or None) if action.get("api_key_env") is not None else None,
        )
        member = store.create_member(payload)
        await bus.publish("member_created", member.model_dump())
        await bus.publish("member_updated", member.model_dump())
        summary = f"🆕 已创建成员 @{member.id}（{member.display_name} / {member.harness}）"
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "executed"})
        return _outcome(op, True, "executed", summary, member_id=member.id)

    if op == "clone_member":
        source_id = _clean_member_id(action.get("source_id"))
        new_id = validate_member_id(_clean_member_id(action.get("new_id")))
        if not source_id:
            raise ValueError("缺少 source_id 参数")
        req = MemberCloneRequest(
            new_id=new_id,
            display_name=str(action["display_name"]).strip() if action.get("display_name") is not None else None,
            model=str(action["model"]).strip() if action.get("model") is not None else None,
            role_prompt=str(action["role_prompt"]) if action.get("role_prompt") is not None else None,
        )
        cloned = store.clone_member(source_id, req)
        await bus.publish("member_created", cloned.model_dump())
        await bus.publish("member_updated", cloned.model_dump())
        summary = f"🧬 已从 @{source_id} 克隆新成员 @{cloned.id}（{cloned.display_name}）"
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "executed"})
        return _outcome(op, True, "executed", summary, source_id=source_id, member_id=cloned.id)

    # ── High-risk ops (already verified confirmed:true + human confirmation) ─
    if op == "delete_group":
        target_gid = str(action.get("group_id") or "").strip() or group_id
        target = store.get_group(target_gid)
        if not target:
            raise ValueError(f"群聊 {target_gid} 不存在")
        settings = getattr(scheduler, "settings", None)
        data_dir = getattr(settings, "data_dir", None) if settings is not None else None
        avatar_path = _safe_avatar_path(scheduler, f"grp-{target_gid}.png")

        if target_gid == group_id:
            summary = f"🗑️ 已确认删除当前群聊「{target.name}」（{target.id}）"
            await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "scheduled"})
            await bus.publish("group_deleted", {"id": target_gid, "deleted": True})

            async def _deferred_delete_group() -> None:
                await asyncio.sleep(0.05)
                try:
                    store.delete_group(target_gid)
                    scheduler.cleanup_group(target_gid)
                    _safe_unlink_data_file(data_dir, avatar_path)
                except Exception:
                    logger.exception("Deferred delete_group failed for %s", target_gid)

            _spawn_detached(scheduler, _deferred_delete_group())
            return _outcome(op, True, "scheduled", summary, group_id=target_gid)

        ok = store.delete_group(target_gid)
        if not ok:
            raise ValueError(f"群聊 {target_gid} 不存在")
        scheduler.cleanup_group(target_gid)
        _safe_unlink_data_file(data_dir, avatar_path)
        await bus.publish("group_deleted", {"id": target_gid, "deleted": True})
        summary = f"🗑️ 已删除群聊「{target.name}」（{target.id}）"
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "executed"})
        return _outcome(op, True, "executed", summary, group_id=target_gid)

    if op == "delete_member":
        mid = _clean_member_id(action.get("member_id"))
        if not mid:
            raise ValueError("缺少 member_id 参数")
        member = store.get_member(mid)
        if not member:
            raise ValueError(f"成员 @{mid} 不存在")
        affected_groups = store.list_group_ids_with_admin(mid)
        ok = store.delete_member(mid)
        if not ok:
            raise ValueError(f"成员 @{mid} 不存在")
        settings = getattr(scheduler, "settings", None)
        data_dir = getattr(settings, "data_dir", None) if settings is not None else None
        _safe_unlink_data_file(data_dir, _safe_avatar_path(scheduler, f"{mid}.png"))
        for gid in affected_groups:
            g = store.get_group(gid)
            if g:
                await bus.publish("group_updated", g.model_dump(), group_id=gid)
        await bus.publish("member_deleted", {"id": mid, "deleted": True})
        await bus.publish("member_updated", {"id": mid, "deleted": True})
        summary = f"🗑️ 已永久删除成员 @{mid}（{member.display_name}）"
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "executed"})
        return _outcome(op, True, "executed", summary, member_id=mid)

    if op == "delete_file":
        att_id = str(action.get("attachment_id") or "").strip()
        if not att_id:
            raise ValueError("缺少 attachment_id 参数")
        att = store.get_attachment(att_id)
        if not att:
            raise ValueError(f"附件 {att_id} 不存在")
        settings = getattr(scheduler, "settings", None)
        data_dir = getattr(settings, "data_dir", None) if settings is not None else None
        if att.thumb_path:
            _safe_unlink_data_file(data_dir, Path(att.thumb_path))
        store.delete_attachment(att_id)
        await bus.publish("file_deleted", {"id": att_id, "group_id": att.group_id}, group_id=att.group_id)
        summary = f"🗑️ 已删除群文件「{att.original_name}」（{att.id}）"
        await _emit_pill(scheduler, group_id, summary, chain_id=chain_id, hop=hop, metadata={**meta_base, "status": "executed"})
        return _outcome(op, True, "executed", summary, attachment_id=att_id)

    raise ValueError(f"未实现的操作：{op}")
