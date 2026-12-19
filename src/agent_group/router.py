"""@mention parser, @all expansion, and loop-guard routing rules."""

from __future__ import annotations

import re

from .models import Group, MemberView

# Strip fenced code blocks and inline code before scanning for @mentions
_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9._%+-])@([A-Za-z0-9_-]+)")


def parse_mentions(text: str) -> list[str]:
    """Extract unique lowercase @mention tokens ignoring code blocks and email addresses."""
    stripped = _FENCED_CODE_RE.sub(" ", text or "")
    stripped = _INLINE_CODE_RE.sub(" ", stripped)
    seen: set[str] = set()
    out: list[str] = []
    for match in _MENTION_RE.finditer(stripped):
        token = match.group(1).lower()
        if token not in seen:
            seen.add(token)
            out.append(token)
    return out


def resolve_targets(
    mentions: list[str],
    sender_id: str,
    group_members: list[MemberView],
) -> tuple[list[MemberView], list[MemberView]]:
    """Return (cli_worker_targets, mcp_live_notified_members)."""
    by_id = {m.id.lower(): m for m in group_members}
    sender_low = sender_id.lower()

    expand_all = "all" in mentions or "所有人" in mentions
    candidate_ids: list[str] = []
    if expand_all:
        for m in group_members:
            if m.effective_enabled:
                candidate_ids.append(m.id.lower())
    else:
        for token in mentions:
            if token in by_id:
                candidate_ids.append(token)

    cli_targets: list[MemberView] = []
    mcp_notified: list[MemberView] = []
    seen: set[str] = set()
    for mid in candidate_ids:
        if mid == sender_low or mid in seen:
            continue
        member = by_id.get(mid)
        if not member or not member.effective_enabled:
            continue
        seen.add(mid)
        if member.adapter_type == "cli_worker":
            cli_targets.append(member)
        else:
            mcp_notified.append(member)

    return cli_targets, mcp_notified


_SMART_FALLBACK_ORDER = ("dsh", "agy", "codex")


def resolve_smart_targets(
    mentions: list[str],
    sender_id: str,
    sender_type: str,
    trigger_mode: str,
    last_agent_id: str | None,
    group_members: list[MemberView],
    admin_member_id: str | None = None,
) -> tuple[list[MemberView], list[MemberView]]:
    """Resolve targets with smart/mention/all semantics while preventing AI ping-pong loops.

    - Non-human senders (e.g. ``agent``): ALWAYS require explicit ``@`` mentions.
    - Human senders with explicit mentions: behave like :func:`resolve_targets`.
    - Human senders without mentions:
      - ``mention``: return ``([], [])``
      - ``all``: all enabled ``cli_worker`` + notify enabled ``mcp_live``
      - ``smart`` (default): group admin (if enabled ``cli_worker``), else last active
        enabled ``cli_worker``, else first enabled ``cli_worker`` preferring ``dsh`` -> ``agy`` -> ``codex``.
    """
    if sender_type != "human":
        if not mentions:
            return [], []
        return resolve_targets(mentions, sender_id, group_members)

    if mentions:
        return resolve_targets(mentions, sender_id, group_members)

    mode = (trigger_mode or "smart").lower()
    if mode == "mention":
        return [], []
    if mode == "all":
        return resolve_targets(["all"], sender_id, group_members)

    sender_low = sender_id.lower()
    enabled_workers = [
        m
        for m in group_members
        if m.effective_enabled and m.adapter_type == "cli_worker" and m.id.lower() != sender_low
    ]
    if not enabled_workers:
        return [], []

    by_id = {m.id.lower(): m for m in enabled_workers}
    if admin_member_id:
        admin_member = by_id.get(admin_member_id.lower())
        if admin_member is not None:
            return [admin_member], []

    if last_agent_id:
        last_member = by_id.get(last_agent_id.lower())
        if last_member is not None:
            return [last_member], []

    for preferred in _SMART_FALLBACK_ORDER:
        if preferred in by_id:
            return [by_id[preferred]], []

    return [enabled_workers[0]], []


def effective_hop_limit(group: Group) -> int:
    return max(1, int(group.max_relay_hops) + int(group.relay_hop_offset))
