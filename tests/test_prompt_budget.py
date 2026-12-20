"""Regression tests for structured prompt budgeting (Commit 1: argv truncation fix)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agent_group.adapters.base import (
    PromptBudgetError,
    _utf16_len,
    cap_prompt_for_windows_argv,
)
from agent_group.config import AppSettings
from agent_group.models import GroupCreate, WorkerSession
from agent_group.prompt_builder import DEFAULT_PROMPT_MAX_CHARS, build_member_prompt
from agent_group.store import GroupStore


def _make_store(tmp_path: Path) -> GroupStore:
    settings = AppSettings(data_dir=tmp_path / "data")
    settings.ensure_dirs()
    store = GroupStore(settings.db_path)
    store.seed_members(
        [
            {"id": "alpha", "display_name": "阿法", "harness": "agy", "adapter_type": "cli_worker"},
            {"id": "beta", "display_name": "贝塔", "harness": "codex", "adapter_type": "cli_worker"},
        ]
    )
    store.create_group(
        GroupCreate(name="预算测试群", admin_member_id="alpha", member_ids=["alpha", "beta"]),
        group_id="grp-budget",
    )
    return store


def _build_prompt(
    store: GroupStore,
    trigger_msg,
    *,
    session: WorkerSession | None = None,
    use_resume: bool = False,
    roundtable_hint: str | None = None,
    admin_review_hint: str | None = None,
    max_prompt_chars: int | None = DEFAULT_PROMPT_MAX_CHARS,
) -> str:
    group = store.get_group("grp-budget")
    member = store.get_member_view("grp-budget", "alpha")
    all_members = store.list_group_members("grp-budget")
    messages = store.list_messages("grp-budget", limit=200)
    return build_member_prompt(
        group=group,
        member=member,
        all_members=all_members,
        trigger_msg=trigger_msg,
        messages=messages,
        session=session,
        use_resume=use_resume,
        native_images=False,
        roundtable_hint=roundtable_hint,
        admin_review_hint=admin_review_hint,
        max_prompt_chars=max_prompt_chars,
    )


def test_window_prompt_keeps_header_trigger_and_newest_drops_oldest(tmp_path: Path):
    store = _make_store(tmp_path)
    ids = []
    for i in range(20):
        m = store.append_message(
            group_id="grp-budget",
            sender_id="beta",
            sender_type="agent",
            msg_type="chat",
            chain_id="c-test",
            content=f"MSG-{i:02d} " + ("旧消息内容" * 60),
        )
        ids.append(m.id)
    trigger = store.append_message(
        group_id="grp-budget",
        sender_id="beta",
        sender_type="agent",
        msg_type="chat",
        chain_id="c-test",
        content="TRIGGER_BODY 请修复这个任务",
    )
    prompt = _build_prompt(store, trigger, max_prompt_chars=6000)

    assert len(prompt) <= 6000
    assert "你正在参加跨 Harness 协作 QQ 群「预算测试群」" in prompt
    assert "【最近群聊记录】" in prompt
    assert "TRIGGER_BODY 请修复这个任务" in prompt
    assert f"请针对 #{trigger.id}（来自 beta）作出你的群内回复：" in prompt
    assert "[已省略 #" in prompt
    # oldest message dropped, newest non-trigger kept
    assert "MSG-00" not in prompt
    assert "MSG-18" in prompt

    # under budget: byte-identical to the unlimited build and no omission marker
    full = _build_prompt(store, trigger, max_prompt_chars=None)
    unlimited = _build_prompt(store, trigger, max_prompt_chars=DEFAULT_PROMPT_MAX_CHARS)
    assert full == unlimited


def test_resume_prompt_budget_pins_trigger_even_if_older_than_newest(tmp_path: Path):
    store = _make_store(tmp_path)
    msgs = []
    for i in range(30):
        msgs.append(
            store.append_message(
                group_id="grp-budget",
                sender_id="beta",
                sender_type="agent",
                msg_type="chat",
                chain_id="c-test",
                content=f"RESUME-{i:02d} " + ("历史消息" * 50),
            )
        )
    trigger = msgs[15]
    session = WorkerSession(
        group_id="grp-budget",
        member_id="alpha",
        native_session_id="sess-1",
        last_seen_msg_id=0,
        context_mode="resume",
        updated_at="2026-01-01T00:00:00Z",
    )
    prompt = _build_prompt(
        store,
        trigger,
        session=session,
        use_resume=True,
        max_prompt_chars=5000,
    )

    assert len(prompt) <= 5000
    assert "【以下是你上次发言后的群内新消息】" in prompt
    assert f"RESUME-15" in prompt and trigger.content in prompt
    assert "RESUME-29" in prompt  # newest kept
    assert "RESUME-00" not in prompt  # oldest dropped
    assert "[已省略 #" in prompt
    assert f"请针对 #{trigger.id}（来自 beta）作出你的群内回复：" in prompt


def test_builder_trim_respects_tail_hints(tmp_path: Path):
    store = _make_store(tmp_path)
    for i in range(25):
        store.append_message(
            group_id="grp-budget",
            sender_id="beta",
            sender_type="agent",
            msg_type="chat",
            chain_id="c-test",
            content=f"HINT-{i:02d} " + ("填充" * 80),
        )
    trigger = store.append_message(
        group_id="grp-budget",
        sender_id="beta",
        sender_type="agent",
        msg_type="chat",
        chain_id="c-test",
        content="TRIGGER-HINT",
    )
    prompt = _build_prompt(
        store,
        trigger,
        roundtable_hint="ROUNDTABLE-NEEDLE",
        admin_review_hint="ADMIN-NEEDLE",
        max_prompt_chars=5000,
    )
    assert len(prompt) <= 5000
    assert "【圆桌互评】\nROUNDTABLE-NEEDLE" in prompt
    assert "【群管理员主持】\nADMIN-NEEDLE" in prompt
    assert "TRIGGER-HINT" in prompt
    assert f"请针对 #{trigger.id}（来自 beta）作出你的群内回复：" in prompt


def _synthetic_prompt(header: str, messages: list[str], tail: str) -> str:
    body = "\n\n".join(messages)
    return f"{header}\n\n【最近群聊记录】\n\n{body}{tail}"


def _tail(admin_hint: str = "ADMIN-HINT") -> str:
    return (
        f"\n\n【群管理员主持】\n{admin_hint}"
        "\n\n请针对 #999（来自 user）作出你的群内回复："
    )


def test_cap_preserves_head_tail_and_marks_middle_when_over_limit():
    header = "HEADER-RULES 你是群成员"
    messages = [f"[#{i}] beta: CHUNK-{i:03d} " + ("x" * 900) for i in range(1, 46)]
    prompt = _synthetic_prompt(header, messages, _tail())
    assert _utf16_len(subprocess.list2cmdline(["C:\\tools\\agy.exe", f"--print={prompt}"])) > 30000

    def build_argv(p: str) -> list[str]:
        return ["C:\\tools\\agy.exe", f"--print={p}", "--mode", "plan"]

    out = cap_prompt_for_windows_argv(prompt, build_argv)

    assert out.startswith(header)
    assert out.endswith(_tail())
    assert "[中间部分因命令行长度上限已省略]" in out
    assert "CHUNK-030" in out  # newest kept
    assert "CHUNK-001" not in out  # oldest dropped
    assert _utf16_len(subprocess.list2cmdline(build_argv(out))) <= 30000


def test_cap_has_no_20000_char_hard_limit():
    header = "HEADER"
    middle = "[#1] beta: " + ("a" * 25700)
    prompt = _synthetic_prompt(header, [middle], _tail())
    assert len(prompt) > 25000
    argv = ["C:\\tools\\agy.exe", f"--print={prompt}"]
    assert _utf16_len(subprocess.list2cmdline(argv)) <= 30000
    out = cap_prompt_for_windows_argv(prompt, lambda p: ["C:\\tools\\agy.exe", f"--print={p}"])
    assert out == prompt


def test_cap_counts_non_prompt_argv_overhead():
    overhead = "C:\\" + ("x" * 1800) + "\\agy.exe"
    middle = "[#1] beta: " + ("b" * 29500)
    prompt = _synthetic_prompt("HEADER", [middle], _tail())
    assert _utf16_len(prompt) <= 30000  # prompt alone would fit
    out = cap_prompt_for_windows_argv(prompt, lambda p: [overhead, f"--print={p}", "--mode", "plan"])
    full = _utf16_len(subprocess.list2cmdline([overhead, f"--print={out}", "--mode", "plan"]))
    assert full <= 30000
    assert out.endswith(_tail())
    assert "[中间部分因命令行长度上限已省略]" in out


def test_cap_raises_when_mandatory_tail_cannot_fit():
    huge_tail = "\n\n请针对 #1（来自 user）作出你的群内回复：" + ("! " * 16000)
    prompt = _synthetic_prompt("HEADER", ["[#1] beta: hi"], huge_tail)
    with pytest.raises(PromptBudgetError):
        cap_prompt_for_windows_argv(prompt, lambda p: ["agy.exe", f"--print={p}"])


def test_cap_escaping_quotes_backslashes_emoji_stays_fitted():
    header = "HEADER-\"quoted\"-\\path\\"
    tricky = '\\"quote" tail\\ 中文🐳🚀 "x"'
    messages = [f"[#{i}] beta: {tricky} " + ("\\\" mixed \\ " * 30) for i in range(1, 60)]
    prompt = _synthetic_prompt(header, messages, _tail())
    for limit in (1200, 1800, 2600):
        out = cap_prompt_for_windows_argv(
            prompt,
            lambda p: ["agy.exe", f"--print={p}", "--mode", "plan"],
            max_cmdline_utf16=limit,
        )
        sent = _utf16_len(subprocess.list2cmdline(["agy.exe", f"--print={out}", "--mode", "plan"]))
        assert sent <= limit
        assert out.startswith(header)
        assert out.endswith(_tail())
        assert "[中间部分因命令行长度上限已省略]" in out


def test_cap_prompt_uses_qoder_style_argv_and_keeps_trigger_result():
    header = "系统头"
    messages = [f"[#{i}] beta: " + ("q" * 800) for i in range(1, 60)]
    tail = _tail("窗口后指令")
    prompt = _synthetic_prompt(header, messages, tail)

    def build_argv(p: str) -> list[str]:
        return ["qoderclicn.exe", "-p", p, "--model", "qwen-max"]

    out = cap_prompt_for_windows_argv(prompt, build_argv)
    assert out.endswith(tail)
    assert _utf16_len(subprocess.list2cmdline(build_argv(out))) <= 30000
