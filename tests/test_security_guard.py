from __future__ import annotations

import pytest

from agent_group.adapters.security import SecurityPolicyError, assert_readonly_args


def test_security_blocks_dangerous_flags():
    for bad in (
        ["codex", "exec", "--dangerously-bypass-approvals-and-sandbox"],
        ["gemini", "--yolo"],
        ["agy", "--print=hi", "--dangerously-skip-permissions"],
        ["codex", "exec", "-s", "danger-full-access"],
        ["codex", "exec", "--sandbox=workspace-write"],
        ["codex", "exec", "--sandbox", "workspace-write"],
        ["codex", "exec", "--dangerously-bypass-hook-trust"],
    ):
        with pytest.raises(SecurityPolicyError):
            assert_readonly_args(bad)


def test_security_allows_readonly_flags():
    assert_readonly_args(["codex", "exec", "-s", "read-only", "--skip-git-repo-check", "--json", "-"])
    assert_readonly_args(["agy", "--print=hello", "--mode", "plan", "--sandbox", "--output-format", "json"])
    assert_readonly_args(["node", "bin.js", "--profile", "headless", "--json", "-"])
