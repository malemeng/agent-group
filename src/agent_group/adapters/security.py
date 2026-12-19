"""Access-mode security guardrail for adapter command lines."""

from __future__ import annotations

import re
from collections.abc import Sequence

FORBIDDEN_FLAGS: tuple[str, ...] = (
    "--yolo",
    "--dangerously-bypass-approvals-and-sandbox",
    "--dangerously-skip-permissions",
    "--dangerously-bypass-hook-trust",
)

FORBIDDEN_FLAG_PREFIXES: tuple[str, ...] = (
    "--yolo=",
    "--dangerously-bypass-approvals-and-sandbox=",
    "--dangerously-skip-permissions=",
    "--dangerously-bypass-hook-trust=",
)

FORBIDDEN_SANDBOX_MODES: tuple[str, ...] = (
    "danger-full-access",
    "workspace-write",
)

FORBIDDEN_FLAG_PAIRS: tuple[tuple[str, str], ...] = (
    ("--sandbox", "danger-full-access"),
    ("--sandbox", "workspace-write"),
    ("-s", "danger-full-access"),
    ("-s", "workspace-write"),
)

_WORKSPACE_WRITE_FORBIDDEN_SANDBOX_MODES: tuple[str, ...] = ("danger-full-access",)

_PROMPT_VALUE_FLAGS: tuple[str, ...] = ("-p", "--prompt")
_PROMPT_VALUE_PREFIXES: tuple[str, ...] = ("-p=", "--prompt=")
_SANDBOX_MODE_CONFIG_RE = re.compile(r'^sandbox_mode\s*=\s*["\']?([^"\'\s,]+)["\']?$')


class SecurityPolicyError(ValueError):
    """Raised when an adapter tries to launch a command with unsafe flags."""


def _normalize_sandbox_value(val: str) -> str:
    return val.strip().strip("'\"").lower()


def _is_forbidden_sandbox_value(val: str, forbidden: Sequence[str]) -> bool:
    return _normalize_sandbox_value(val) in forbidden


def _is_unsafe_sandbox_config(val: str, allowed_modes: frozenset[str]) -> bool:
    m = _SANDBOX_MODE_CONFIG_RE.match(val.strip())
    if not m:
        return False
    return m.group(1).lower() not in allowed_modes


def assert_args_for_access_mode(
    argv: Sequence[str],
    access_mode: str = "readonly",
    *,
    skip_prompt_tokens: bool = True,
) -> None:
    """Validate CLI argv against the group's configured access mode.

    Supported modes:
    - ``"readonly"`` (default): strict read-only; blocks ``--yolo``,
      ``--dangerously-*``, ``workspace-write``, and ``danger-full-access``.
    - ``"workspace_write"``: allows ``workspace-write``; still blocks
      ``--yolo``, ``--dangerously-*``, and ``danger-full-access``.
    - ``"full_access"``: explicitly allows ``danger-full-access``,
      ``--dangerously-bypass-approvals-and-sandbox``,
      ``--dangerously-skip-permissions``, and ``--yolo``.
    """
    mode = (access_mode or "readonly").strip().lower()
    if mode == "full_access":
        return

    if mode == "workspace_write":
        allowed_sandbox = frozenset({"read-only", "workspace-write"})
        forbidden_sandbox: tuple[str, ...] = _WORKSPACE_WRITE_FORBIDDEN_SANDBOX_MODES
        mode_label = "workspace_write"
    else:
        allowed_sandbox = frozenset({"read-only"})
        forbidden_sandbox = FORBIDDEN_SANDBOX_MODES
        mode_label = "read-only"

    lowered = [str(part).strip().lower() for part in argv]
    skip_next = False
    for idx, token in enumerate(lowered):
        if skip_next:
            skip_next = False
            continue
        if skip_prompt_tokens:
            if token in _PROMPT_VALUE_FLAGS:
                skip_next = True
                continue
            if token.startswith(_PROMPT_VALUE_PREFIXES):
                continue

        if token in FORBIDDEN_FLAGS:
            raise SecurityPolicyError(f"Forbidden unsafe flag in {mode_label} mode: {argv[idx]}")
        for prefix in FORBIDDEN_FLAG_PREFIXES:
            if token.startswith(prefix):
                raise SecurityPolicyError(f"Forbidden unsafe flag in {mode_label} mode: {argv[idx]}")

        # Block --sandbox=<unsafe>, -s=<unsafe>, and attached -s<unsafe>
        if token.startswith("--sandbox=") and _is_forbidden_sandbox_value(token[len("--sandbox="):], forbidden_sandbox):
            raise SecurityPolicyError(f"Forbidden unsafe sandbox mode in {mode_label} mode: {argv[idx]}")
        if token.startswith("-s=") and _is_forbidden_sandbox_value(token[3:], forbidden_sandbox):
            raise SecurityPolicyError(f"Forbidden unsafe sandbox mode in {mode_label} mode: {argv[idx]}")
        if token.startswith("-s") and len(token) > 2 and _is_forbidden_sandbox_value(token[2:], forbidden_sandbox):
            raise SecurityPolicyError(f"Forbidden unsafe sandbox mode in {mode_label} mode: {argv[idx]}")

        # Block -c / --config sandbox_mode=<unsafe>
        if token in ("-c", "--config") and idx + 1 < len(lowered):
            if _is_unsafe_sandbox_config(lowered[idx + 1], allowed_sandbox):
                raise SecurityPolicyError(
                    f"Forbidden unsafe sandbox_mode config in {mode_label} mode: {argv[idx]} {argv[idx + 1]}"
                )
        elif token.startswith("--config=") and _is_unsafe_sandbox_config(token[len("--config="):], allowed_sandbox):
            raise SecurityPolicyError(f"Forbidden unsafe sandbox_mode config in {mode_label} mode: {argv[idx]}")
        elif token.startswith("-c=") and _is_unsafe_sandbox_config(token[3:], allowed_sandbox):
            raise SecurityPolicyError(f"Forbidden unsafe sandbox_mode config in {mode_label} mode: {argv[idx]}")
        elif token.startswith("-c") and len(token) > 2 and _is_unsafe_sandbox_config(token[2:], allowed_sandbox):
            raise SecurityPolicyError(f"Forbidden unsafe sandbox_mode config in {mode_label} mode: {argv[idx]}")

        if idx + 1 < len(lowered):
            next_val = _normalize_sandbox_value(lowered[idx + 1])
            if token in ("--sandbox", "-s") and next_val in forbidden_sandbox:
                raise SecurityPolicyError(
                    f"Forbidden unsafe sandbox mode in {mode_label} mode: {argv[idx]} {argv[idx + 1]}"
                )


def assert_readonly_args(
    argv: Sequence[str],
    *,
    allow_write: bool = False,
    skip_prompt_tokens: bool = True,
) -> None:
    """Validate that a CLI argv list obeys v1 read-only safety constraints."""
    if allow_write:
        return
    assert_args_for_access_mode(argv, "readonly", skip_prompt_tokens=skip_prompt_tokens)
