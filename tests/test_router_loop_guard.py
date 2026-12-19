from __future__ import annotations

from agent_group.models import Group, MemberView
from agent_group.router import effective_hop_limit, parse_mentions, resolve_targets


def _members():
    return [
        MemberView(id="agy", display_name="Gemini", harness="agy", adapter_type="cli_worker", effective_enabled=True),
        MemberView(id="dsh", display_name="DeepSeek", harness="dsh", adapter_type="cli_worker", effective_enabled=True),
        MemberView(id="codex", display_name="Codex", harness="codex", adapter_type="cli_worker", effective_enabled=True),
        MemberView(id="qoder", display_name="Qoder", harness="qoder_cli", adapter_type="mcp_live", effective_enabled=True),
    ]


def test_parse_mentions_ignores_code_and_email():
    text = (
        "Hi @agy and @dsh! Email test@codex.com should not trigger.\n"
        "Inline `@codex` ignored.\n"
        "```py\n@qoder\n```\n"
        "And @agy duplicate."
    )
    assert parse_mentions(text) == ["agy", "dsh"]


def test_resolve_targets_all_and_self_exclusion():
    members = _members()
    cli, mcp = resolve_targets(["all"], "dsh", members)
    assert [m.id for m in cli] == ["agy", "codex"]
    assert [m.id for m in mcp] == ["qoder"]


def test_effective_hop_limit():
    g = Group(
        id="g1", name="t", max_relay_hops=6, relay_hop_offset=6,
        created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
    )
    assert effective_hop_limit(g) == 12
