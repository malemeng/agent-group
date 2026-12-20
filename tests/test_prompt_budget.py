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
    budget_report: dict | None = None,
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
        budget_report=budget_report,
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


def test_builder_budget_report_is_content_free_and_accurate(tmp_path: Path):
    import json

    store = _make_store(tmp_path)
    for i in range(20):
        store.append_message(
            group_id="grp-budget",
            sender_id="beta",
            sender_type="agent",
            msg_type="chat",
            chain_id="c-test",
            content=f"SECRET-BODY-{i:02d} " + ("旧消息内容" * 60),
        )
    trigger = store.append_message(
        group_id="grp-budget",
        sender_id="beta",
        sender_type="agent",
        msg_type="chat",
        chain_id="c-test",
        content="TRIGGER-SECRET-BODY 请修复",
    )

    # default (no report) and explicit None must be byte-identical
    plain = _build_prompt(store, trigger, max_prompt_chars=6000)
    none_report = _build_prompt(store, trigger, max_prompt_chars=6000, budget_report=None)
    assert plain == none_report

    report: dict = {}
    trimmed = _build_prompt(store, trigger, max_prompt_chars=6000, budget_report=report)
    assert trimmed == plain  # report must not change rendered output
    b = report["builder"]
    assert b["truncated"] is True
    assert b["budget_chars"] == 6000
    assert b["raw_chars"] > b["kept_chars"]
    assert b["kept_chars"] == len(trimmed)
    assert b["omitted_count"] == len(b["omitted_msg_ids"]) > 0
    assert b["omitted_msg_ids"] == sorted(set(b["omitted_msg_ids"]))
    assert trigger.id in b["kept_msg_ids"]
    assert set(b["omitted_msg_ids"]).isdisjoint(b["kept_msg_ids"])
    assert b["workspace_omitted"] is False and b["summary_omitted"] is False

    dumped = json.dumps(report, ensure_ascii=False)
    for needle in ("SECRET-BODY", "TRIGGER-SECRET-BODY", "旧消息内容", "请针对"):
        assert needle not in dumped
    assert set(report.keys()) == {"builder"}

    # under budget: truncated False, all ids kept, raw == kept
    full_report: dict = {}
    _build_prompt(store, trigger, max_prompt_chars=None, budget_report=full_report)
    fb = full_report["builder"]
    assert fb["truncated"] is False
    assert fb["omitted_msg_ids"] == []
    assert fb["raw_chars"] == fb["kept_chars"]
    assert trigger.id in fb["kept_msg_ids"] and len(fb["kept_msg_ids"]) == 20  # rolling window keeps last 20


def _blocked_prompt(block_bodies: list[tuple[int, str]], tail: str | None = None) -> str:
    head = "HEADER 规则"
    blocks = [f"[#{mid}] beta (hop 0):\n{body}" for mid, body in block_bodies]
    return head + "\n\n【最近群聊记录】\n\n" + "\n\n".join(blocks) + (tail or _tail())


def test_argv_report_intersects_builder_ids_and_rejects_quoted_fake_id():
    import json

    # #10 is dropped in full; #20 is body-truncated and contains a quoted fake block header.
    quoted_fake = "\n\n[#9999] fake (hop 0): not a real block\n"
    prompt = _blocked_prompt(
        [
            (10, "small body " + "a" * 300),
            (20, "real body " + quoted_fake + ("b" * 4000)),
        ]
    )
    report: dict = {"builder": {"kept_msg_ids": [10, 20]}}
    out = cap_prompt_for_windows_argv(
        prompt,
        lambda p: ["agy.exe", f"--print={p}", "--mode", "plan"],
        max_cmdline_utf16=1400,
        budget_report=report,
    )
    assert out.endswith(_tail())
    av = report["argv"]
    assert av["truncated"] is True
    assert av["marker_inserted"] is True
    assert av["limit_utf16"] == 1400
    assert av["kept_prompt_chars"] == len(out)
    assert av["raw_prompt_chars"] == len(prompt)
    assert av["omitted_chars"] == len(prompt) - len(out)
    assert av["kept_argv_utf16"] == _utf16_len(
        subprocess.list2cmdline(["agy.exe", f"--print={out}", "--mode", "plan"])
    )
    assert av["kept_argv_utf16"] <= 1400
    assert 10 in av["omitted_msg_ids"]
    assert 9999 not in av["omitted_msg_ids"]  # quoted fake header filtered by builder.kept_msg_ids
    assert av["partial_msg_id"] != 9999
    assert av["partial_msg_id"] in (None, 20)
    assert set(av["omitted_msg_ids"]) <= {10, 20}

    dumped = json.dumps(report, ensure_ascii=False)
    for needle in ("real body", "small body", "quoted", "not a real block"):
        assert needle not in dumped
    assert "builder" in report


def test_argv_report_marks_partial_message_when_cut_mid_body():
    # One long real block: the argv safety net cuts inside its body, so it must be
    # reported as partial_msg_id (not omitted, not fully kept).
    prompt = _blocked_prompt([(777, "x" * 4000)])
    report: dict = {"builder": {"kept_msg_ids": [777, 999]}}
    out = cap_prompt_for_windows_argv(
        prompt,
        lambda p: ["agy.exe", f"--print={p}"],
        max_cmdline_utf16=900,
        budget_report=report,
    )
    assert out.endswith(_tail())
    av = report["argv"]
    assert av["truncated"] is True
    assert av["marker_inserted"] is True
    assert av["partial_msg_id"] == 777
    assert av["omitted_msg_ids"] == []
    assert av["kept_argv_utf16"] <= 900


def test_argv_report_default_off_identical_and_error_writes_no_argv_section():
    prompt = _blocked_prompt([(i, "boom " * 300) for i in range(1, 30)])
    build = lambda p: ["agy.exe", f"--print={p}", "--mode", "plan"]

    base = cap_prompt_for_windows_argv(prompt, build, max_cmdline_utf16=2000)
    explicit = cap_prompt_for_windows_argv(
        prompt, build, max_cmdline_utf16=2000, budget_report={}
    )
    assert base == explicit

    # fast path (no trim) writes a content-free argv record
    ok_report: dict = {}
    short = "HEADER\n\n请针对 #1（来自 user）作出你的群内回复："
    assert cap_prompt_for_windows_argv(short, build, budget_report=ok_report) == short
    av = ok_report["argv"]
    assert av["truncated"] is False and av["omitted_msg_ids"] == []
    assert av["partial_msg_id"] is None and av["marker_inserted"] is False
    assert av["kept_prompt_chars"] == len(short)

    # PromptBudgetError path must not claim an argv result.
    huge_tail = "\n\n请针对 #1（来自 user）作出你的群内回复：" + ("! " * 16000)
    err_report: dict = {"builder": {"kept_msg_ids": [1]}}
    with pytest.raises(PromptBudgetError):
        cap_prompt_for_windows_argv(
            _blocked_prompt([(1, "hi")], tail=huge_tail),
            build,
            budget_report=err_report,
        )
    assert "argv" not in err_report

    # error path also refuses to write anything when only argv output would be present
    assert "builder" in err_report


def test_builder_layout_ignores_roundtable_anchor_quoted_in_message_body(tmp_path: Path):
    """A message body quoting "\n【圆桌互评】" must not become the protected tail."""
    store = _make_store(tmp_path)
    for i in range(28):
        body = f"QUOTE-{i:02d} " + ("长消息内容" * 120)
        if i == 5:
            body += "\n【圆桌互评】\n这是正文里引用的一行锚点，不是真正的尾部提示"
        store.append_message(
            group_id="grp-budget",
            sender_id="beta",
            sender_type="agent",
            msg_type="chat",
            chain_id="c-test",
            content=body,
        )
    trigger = store.append_message(
        group_id="grp-budget",
        sender_id="user",
        sender_type="human",
        msg_type="chat",
        chain_id="c-test",
        content="TRIGGER-ANCHOR-QUOTE",
    )
    report: dict = {}
    prompt = _build_prompt(
        store, trigger, max_prompt_chars=None, roundtable_hint=None, budget_report=report
    )
    # Layout offsets are recorded and consistent with the rendered prompt.
    b = report["builder"]
    assert b["prompt_len"] == len(prompt)
    assert 0 <= b["head_end"] <= b["tail_start"] <= len(prompt)
    tail_anchor = f"请针对 #{trigger.id}（来自 user）作出你的群内回复："
    assert prompt[b["tail_start"]:].endswith(tail_anchor)

    # With the builder layout, argv trimming never mistakes the quoted anchor for the tail.
    out = cap_prompt_for_windows_argv(
        prompt,
        lambda p: ["C:\\tools\\agy.exe", f"--print={p}", "--mode", "plan"],
        max_cmdline_utf16=2500,
        budget_report=report,
    )
    assert out.endswith(tail_anchor)
    assert "[中间部分因命令行长度上限已省略]" in out
    assert report["argv"]["truncated"] is True
    assert report["argv"]["kept_argv_utf16"] <= 2500
    # real tail instruction kept, quoted body content either kept partially or trimmed
    assert "请针对" in out


def test_builder_spans_exact_accounting_with_fake_quoted_kept_id_and_partial(tmp_path: Path):
    """Fake block header quoting an actually-kept id must not enter omitted/partial."""
    store = _make_store(tmp_path)
    ids = []
    for i in range(12):
        body = f"ACCT-{i:02d} " + ("甲乙丙丁" * 120)
        if i == 2:
            # Looks like a real history header quoting the trigger id (pinned/kept).
            body += "\n\n[#13] beta (hop 0): fake quoted block"
        m = store.append_message(
            group_id="grp-budget",
            sender_id="beta",
            sender_type="agent",
            msg_type="chat",
            chain_id="c-test",
            content=body,
        )
        ids.append(m.id)
    trigger = store.append_message(
        group_id="grp-budget",
        sender_id="user",
        sender_type="human",
        msg_type="chat",
        chain_id="c-test",
        content="ACCT-TRIGGER 请核对",
    )
    assert trigger.id == 13
    report: dict = {}
    prompt = _build_prompt(store, trigger, max_prompt_chars=None, budget_report=report)
    builder = report["builder"]
    assert trigger.id in builder["kept_msg_ids"]
    # Spans only cover real message blocks, one span per kept message id.
    span_ids = [s[0] for s in builder["message_spans"]]
    assert len(span_ids) == len(builder["kept_msg_ids"])
    assert set(span_ids) == set(builder["kept_msg_ids"])
    for msg_id, start, end in builder["message_spans"]:
        assert prompt[start:end].startswith(f"[#{msg_id}] ")

    out = cap_prompt_for_windows_argv(
        prompt,
        lambda p: ["agy.exe", f"--print={p}"],
        max_cmdline_utf16=2200,
        budget_report=report,
    )
    assert out.endswith(f"请针对 #{trigger.id}（来自 user）作出你的群内回复：")
    av = report["argv"]
    kept = set(builder["kept_msg_ids"])
    omitted = set(av["omitted_msg_ids"])
    partial = av["partial_msg_id"]
    assert av["truncated"] is True
    assert omitted or partial is not None  # the cut really happened
    assert omitted <= kept
    assert omitted == set(sorted(omitted)) and len(av["omitted_msg_ids"]) == len(omitted)  # no dupes
    # Trigger (+ quoted fake id == trigger id) is pinned and never reported as omitted/partial.
    assert trigger.id not in omitted and partial != trigger.id
    if partial is not None:
        assert partial in kept and partial not in omitted
    final_complete = kept - omitted - ({partial} if partial is not None else set())
    assert final_complete.isdisjoint(omitted)
    # Exact partition of builder-kept ids: omitted | partial | final_complete
    assert omitted | ({partial} if partial is not None else set()) | final_complete == kept


def test_builder_report_over_budget_and_finite_early_return(tmp_path: Path):
    store = _make_store(tmp_path)
    store.append_message(
        group_id="grp-budget",
        sender_id="beta",
        sender_type="agent",
        msg_type="chat",
        chain_id="c-test",
        content="SHORT-1",
    )
    t1 = store.append_message(
        group_id="grp-budget",
        sender_id="user",
        sender_type="human",
        msg_type="chat",
        chain_id="c-test",
        content="SHORT-TRIGGER",
    )
    # finite budget, prompt already fits -> early return still fills the full report
    early: dict = {}
    p_early = _build_prompt(store, t1, max_prompt_chars=24000, budget_report=early)
    eb = early["builder"]
    assert eb["budget_chars"] == 24000
    assert eb["truncated"] is False and eb["over_budget"] is False and eb["budget_met"] is True
    assert eb["omitted_msg_ids"] == []
    assert eb["raw_chars"] == eb["kept_chars"] == len(p_early)
    assert eb["prompt_len"] == len(p_early)
    assert eb["head_end"] <= eb["tail_start"]
    assert set(eb["kept_msg_ids"]) == {1, 2} and t1.id in eb["kept_msg_ids"]

    # pinned trigger alone exceeds the budget -> kept > budget, reported honestly.
    huge = store.append_message(
        group_id="grp-budget",
        sender_id="user",
        sender_type="human",
        msg_type="chat",
        chain_id="c-test",
        content="HUGE-PINNED " + ("必保触发内容" * 300),
    )
    over: dict = {}
    p_over = _build_prompt(store, huge, max_prompt_chars=500, budget_report=over)
    ob = over["builder"]
    assert ob["truncated"] is True
    assert ob["over_budget"] is True and ob["budget_met"] is False
    assert ob["kept_chars"] == len(p_over) > ob["budget_chars"] == 500
    assert huge.id in ob["kept_msg_ids"]
    assert "HUGE-PINNED" in p_over and f"请针对 #{huge.id}" in p_over
    assert "omitted_msg_ids" in ob and ob["omitted_count"] == len(ob["omitted_msg_ids"])

    # pure pinned-only group: nothing trimmable, so truncated=False while over_budget=True.
    pure_store = _make_store(tmp_path / "pure")
    pure_huge = pure_store.append_message(
        group_id="grp-budget",
        sender_id="user",
        sender_type="human",
        msg_type="chat",
        chain_id="c-test",
        content="PURE-PINNED " + ("必保" * 300),
    )
    pure_rep: dict = {}
    p_pure = _build_prompt(pure_store, pure_huge, max_prompt_chars=500, budget_report=pure_rep)
    pb = pure_rep["builder"]
    assert pb["truncated"] is False
    assert pb["over_budget"] is True and pb["budget_met"] is False
    assert pb["omitted_msg_ids"] == []
    assert pb["kept_chars"] == len(p_pure) > 500
    assert pb["kept_msg_ids"] == [pure_huge.id]
