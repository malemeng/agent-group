"""Owner decision cards: backend CHOICES parsing + frontend card/knob/wheel takeover."""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

from fastapi.testclient import TestClient

from agent_group.adapters.base import HarnessAdapter, RunRequest, RunResult
from agent_group.api import create_app
from agent_group.config import AppSettings
from agent_group.models import AdapterHealth, GroupUpdate
from agent_group.prompt_builder import _build_goal_admin_protocol
from agent_group.scheduler import extract_choices, extract_goal_signal


class FakeAdapter(HarnessAdapter):
    def __init__(self, harness: str, handler):
        self.harness = harness
        self.supports_native_images = False
        self.supports_session_resume = False
        self._handler = handler

    async def probe(self) -> AdapterHealth:
        return AdapterHealth(harness=self.harness, available=True, detail="fake")

    async def run(self, req: RunRequest) -> RunResult:
        return await self._handler(req)


def _wait_until(pred, timeout=4.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.025)
    return False


# ── Backend parsing ──────────────────────────────────────────────────────────

def test_goal_signal_ignores_fenced_and_inline_code():
    fenced = "标签说明：\n```md\n[[NEED_USER]] [[GOAL_DONE]]\n```\n只是举例"
    cleaned, sig = extract_goal_signal(fenced)
    assert sig is None and cleaned == fenced

    inline = "正文写 `[[NEED_USER]]` 不算数，`[[GOAL_DONE]]` 也不算"
    cleaned, sig = extract_goal_signal(inline)
    assert sig is None and cleaned == inline

    real = "请先看 `示例 [[NEED_USER]]` 再决定\n[[NEED_USER]]"
    cleaned, sig = extract_goal_signal(real)
    assert sig == "need_user"
    assert "`示例 [[NEED_USER]]`" in cleaned, cleaned
    assert cleaned.rstrip().endswith("再决定"), cleaned

    real_done = "```\n[[GOAL_DONE]]\n```\n完成\n[[GOAL_DONE]]"
    cleaned, sig = extract_goal_signal(real_done)
    assert sig == "done" and cleaned.rstrip().endswith("完成")


def test_extract_choices_bar_json_limits_and_code_protection():
    cleaned, items = extract_choices("需要你决定：\n[[CHOICES: 方案A | 方案B | 方案C]]")
    assert cleaned.strip() == "需要你决定：" and "[[CHOICES" not in cleaned
    assert [i["label"] for i in items] == ["方案A", "方案B", "方案C"]
    assert all(i["reply"] == i["label"] for i in items)

    # JSON array of objects keeps distinct label/reply.
    cleaned, items = extract_choices(
        '[[CHOICES: [{"label":"先A","reply":"按A执行"},{"label":"先B","reply":"按B执行"}]]]'
    )
    assert cleaned == ""
    assert items == [
        {"label": "先A", "reply": "按A执行"},
        {"label": "先B", "reply": "按B执行"},
    ]

    # JSON array of strings.
    _, items = extract_choices('[[CHOICES: ["甲","乙"]]]')
    assert [i["label"] for i in items] == ["甲", "乙"]
    assert [i["reply"] for i in items] == ["甲", "乙"]

    # Full-width bar separator.
    _, items = extract_choices("[[CHOICES: 第一个｜第二个]]")
    assert [i["label"] for i in items] == ["第一个", "第二个"]

    # More than 8 items are truncated, long labels capped at 60 chars, duplicates removed.
    many = " | ".join(f"选项{i}" for i in range(12)) + " | 选项0"
    _, items = extract_choices(f"[[CHOICES: {many}]]")
    assert len(items) == 8 and items[0]["label"] == "选项0"
    long_label = "长" * 100 + " | 另一个"
    _, items = extract_choices(f"[[CHOICES: {long_label}]]")
    assert len(items) == 2 and len(items[0]["label"]) == 60

    # Single/invalid item: tag stripped, no choices.
    cleaned, items = extract_choices("前言[[CHOICES: 只有一个]]后记")
    assert items == [] and "[[CHOICES" not in cleaned and "前言" in cleaned and "后记" in cleaned

    # Tags inside inline/fenced code are inert.
    code_text = "示例 `[[CHOICES: 甲 | 乙]]`\n```\n[[CHOICES: 丙 | 丁]]\n```"
    cleaned, items = extract_choices(code_text)
    assert items == [] and cleaned == code_text

    # Fallback only activates for [[NEED_USER]].
    numbered = "需要拍板：\n1. 先上线\n2. 再观察\n3. 回滚"
    _, items = extract_choices(numbered)
    assert items == []
    _, items = extract_choices(numbered, goal_signal="need_user")
    assert [i["label"] for i in items] == ["先上线", "再观察", "回滚"]

    lettered = "请选：\n选项 A：走方案甲\n选项 B：走方案乙"
    _, items = extract_choices(lettered, goal_signal="need_user")
    assert [i["label"] for i in items] == ["走方案甲", "走方案乙"]

    # Single item or out-of-sequence list does not become a button card.
    assert extract_choices("1. 只有一条", goal_signal="need_user")[1] == []
    assert extract_choices("2. 从二开始\n3. 只有两条", goal_signal="need_user")[1] == []


def test_code_protection_supports_double_backticks_and_tilde_fences():
    double = "示例 ``[[NEED_USER]]`` 与 ``[[GOAL_DONE]]`` 都只是举例"
    assert extract_goal_signal(double) == (double, None)

    tilde = "说明：\n~~~md\n[[NEED_USER]] [[GOAL_DONE]]\n~~~\n正文"
    cleaned, sig = extract_goal_signal(tilde)
    assert sig is None and cleaned == tilde

    mixed = "`单反引号 [[NEED_USER]]` 与 ``双反引号 [[GOAL_DONE]]`` 后\n[[NEED_USER]]"
    cleaned, sig = extract_goal_signal(mixed)
    assert sig == "need_user"
    assert "`单反引号 [[NEED_USER]]`" in cleaned and "``双反引号 [[GOAL_DONE]]``" in cleaned

    _, items = extract_choices("``[[CHOICES: A | B]]``\n~~~\n[[CHOICES: C | D]]\n~~~")
    assert items == []
    # Double-backtick span around real choices does not leak into parsed tags outside it.
    cleaned, items = extract_choices("``[[CHOICES: 假 | 假2]]`` 真正选项如下\n[[CHOICES: 真 | 真2]]")
    assert [i["label"] for i in items] == ["真", "真2"]
    assert "``[[CHOICES: 假 | 假2]]``" in cleaned


def test_fallback_choices_require_consecutive_increasing_lines_and_keep_inline_code():
    # Reversed numbering cannot be re-ordered into a valid list.
    assert extract_choices("2. 乙\n1. 甲", goal_signal="need_user")[1] == []
    # Gap breaks the sequence; only one item -> no card.
    assert extract_choices("1. 甲\n3. 丙", goal_signal="need_user")[1] == []
    # Letter lists must start at A.
    assert extract_choices("选项 B：乙\n选项 A：甲", goal_signal="need_user")[1] == []

    # Separate paragraphs must not be merged into one dictionary of numbers.
    _, items = extract_choices("1. 甲\n2. 乙\n\n1. 丙\n2. 丁", goal_signal="need_user")
    assert [i["label"] for i in items] == ["甲", "乙"], items
    # Non-option prose or a later non-consecutive item ends the list.
    _, items = extract_choices("1. 甲\n2. 乙\n补充说明\n3. 丙", goal_signal="need_user")
    assert [i["label"] for i in items] == ["甲", "乙"], items
    _, items = extract_choices("1. 甲\n2. 乙\n4. 丁", goal_signal="need_user")
    assert [i["label"] for i in items] == ["甲", "乙"], items

    # Fenced code option-like lines are ignored.
    assert extract_choices("```\n1. 甲\n2. 乙\n```", goal_signal="need_user")[1] == []
    # A fenced block in the MIDDLE of a started list ends the list (no skipping across code).
    assert extract_choices("1. 旧\n```\ncode\n```\n2. 新", goal_signal="need_user")[1] == []
    assert extract_choices("1. 旧\n~~~\ncode\n~~~\n2. 新", goal_signal="need_user")[1] == []
    # Inline code inside an option label is preserved (not blanked out).
    _, items = extract_choices("1. 跑 `pytest -q` 验证\n2. 直接合并", goal_signal="need_user")
    assert [i["label"] for i in items] == ["跑 `pytest -q` 验证", "直接合并"], items


def test_prompt_protocol_mentions_choices_tag():
    protocol = _build_goal_admin_protocol()
    assert "[[NEED_USER]]" in protocol
    assert "[[CHOICES:" in protocol and "推荐项" in protocol


def test_reply_metadata_choices_and_need_user_fallback_end_to_end(tmp_path):
    holder = {"text": ""}

    async def reply(req: RunRequest) -> RunResult:
        return RunResult(ok=True, text=holder["text"], duration_ms=2)

    adapters = {name: FakeAdapter(name, reply) for name in ("agy", "dsh", "codex", "qoder_cli")}
    app = create_app(AppSettings(data_dir=tmp_path / "data", web_dir=tmp_path / "web"), adapters=adapters)
    with TestClient(app) as client:
        store = app.state.store

        def goal_group(name: str) -> str:
            gid = client.post("/api/groups", json={"name": name}).json()["id"]
            client.patch(f"/api/groups/{gid}", json={"trigger_mode": "mention"})
            store.set_group_goal(gid, "测试目标")
            store.update_group(gid, GroupUpdate(admin_member_id="agy"))
            store.update_goal_state(gid, goal_status="running", paused=False)
            return gid

        # 1) Explicit bar-separated choices + [[NEED_USER]].
        gid = goal_group("显式选项")
        holder["text"] = "给你两个方案：\n[[NEED_USER]]\n[[CHOICES: 方案一 | 方案二]]"
        client.post(f"/api/groups/{gid}/messages", json={"content": "@agy 请拍板"})
        assert _wait_until(lambda: store.get_group(gid).goal_status == "waiting_user", timeout=3.0)
        agy_msgs = [m for m in store.list_messages(gid) if m.sender_id == "agy"]
        assert agy_msgs, "admin reply not persisted"
        msg = agy_msgs[-1]
        assert msg.metadata.get("goal_signal") == "need_user"
        assert msg.metadata.get("choices") == [
            {"label": "方案一", "reply": "方案一"},
            {"label": "方案二", "reply": "方案二"},
        ]
        assert "[[CHOICES" not in msg.content and "[[NEED_USER]]" not in msg.content
        assert "给你两个方案" in msg.content
        assert any(m.msg_type == "system" and "等待群主拍板" in m.content for m in store.list_messages(gid))

        # 2) No explicit tag -> fallback numbered list parsed only for NEED_USER.
        gid2 = goal_group("兜底选项")
        holder["text"] = "需要你定一下\n[[NEED_USER]]\n1. 先上线\n2. 再观察"
        client.post(f"/api/groups/{gid2}/messages", json={"content": "@agy 请给选项"})
        assert _wait_until(lambda: store.get_group(gid2).goal_status == "waiting_user", timeout=3.0)
        msg2 = [m for m in store.list_messages(gid2) if m.sender_id == "agy"][-1]
        assert [c["label"] for c in msg2.metadata.get("choices", [])] == ["先上线", "再观察"]

        # 3) Ordinary reply with a numbered list must NOT grow choice buttons.
        gid3 = client.post("/api/groups", json={"name": "普通列表"}).json()["id"]
        client.patch(f"/api/groups/{gid3}", json={"trigger_mode": "mention"})
        holder["text"] = "总结如下：\n1. 第一条\n2. 第二条"
        client.post(f"/api/groups/{gid3}/messages", json={"content": "@agy 总结一下"})
        assert _wait_until(
            lambda: any(m.sender_id == "agy" and "总结如下" in m.content for m in store.list_messages(gid3)),
            timeout=3.0,
        )
        plain = next(m for m in store.list_messages(gid3) if m.sender_id == "agy" and "总结如下" in m.content)
        assert not plain.metadata.get("choices")

        # 4) No active goal: [[NEED_USER]] is stripped (never leaks raw), explicit choices are
        #    still stored for an actionable non-goal card, and goal state is untouched.
        gid4 = client.post("/api/groups", json={"name": "无目标选项"}).json()["id"]
        client.patch(f"/api/groups/{gid4}", json={"trigger_mode": "mention"})
        store.update_group(gid4, GroupUpdate(admin_member_id="agy"))
        holder["text"] = "请选一个方案：\n[[NEED_USER]]\n[[CHOICES: 方案甲 | 方案乙]]"
        client.post(f"/api/groups/{gid4}/messages", json={"content": "@agy 帮我选一下"})
        assert _wait_until(
            lambda: any(
                m.sender_id == "agy" and m.metadata.get("choices") for m in store.list_messages(gid4)
            ),
            timeout=3.0,
        )
        msg4 = next(m for m in store.list_messages(gid4) if m.sender_id == "agy" and m.metadata.get("choices"))
        assert "[[NEED_USER]]" not in msg4.content and "[[CHOICES" not in msg4.content
        assert [c["label"] for c in msg4.metadata.get("choices", [])] == ["方案甲", "方案乙"]
        assert msg4.metadata.get("goal_signal") is None
        assert store.get_group(gid4).goal_status == "idle"
        assert store.get_group(gid4).paused is False

        # 5) Completed goal retains active_goal: stray tags are stripped and choices remain usable.
        gid5 = client.post("/api/groups", json={"name": "目标完成后的卡片"}).json()["id"]
        client.patch(f"/api/groups/{gid5}", json={"trigger_mode": "mention"})
        store.update_group(gid5, GroupUpdate(admin_member_id="agy"))
        store.set_group_goal(gid5, "已完成的目标", max_rounds=5, admin_member_id="agy")
        store.update_goal_state(gid5, goal_status="done", goal_round=1, paused=False)
        holder["text"] = "后续还要做吗？\n[[NEED_USER]]\n[[CHOICES: 继续做 | 先归档]]"
        client.post(f"/api/groups/{gid5}/messages", json={"content": "@agy 收尾确认"})
        assert _wait_until(
            lambda: any(m.sender_id == "agy" and m.metadata.get("choices") for m in store.list_messages(gid5)),
            timeout=3.0,
        )
        msg5 = next(m for m in store.list_messages(gid5) if m.sender_id == "agy" and m.metadata.get("choices"))
        assert "[[NEED_USER]]" not in msg5.content and "[[CHOICES" not in msg5.content
        assert [c["label"] for c in msg5.metadata["choices"]] == ["继续做", "先归档"]
        assert store.get_group(gid5).active_goal == "已完成的目标"
        assert store.get_group(gid5).goal_status == "done"


# ── Frontend harnesses ───────────────────────────────────────────────────────

def _app_js() -> str:
    return (Path(__file__).parents[1] / "web/app.js").read_text("utf8")


def _section(src: str, start: str, end: str) -> str:
    pos = src.index(start)
    return src[pos:src.index(end, pos)]


def test_choice_card_render_and_helpers():
    src = _app_js()
    program = r"""
const assert = require("node:assert/strict");
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
const nodes = {}, posts = [], notices = [], focusCalls = [];
const $ = id => nodes[id] ??= {hidden:true, disabled:false, value:"", textContent:"", classList:{contains:(c)=>c==="active" && id==="view-chat"}};
$("modalBackdrop").hidden = true;
$("inGroupSearchStrip").hidden = true;
let pendingGroupId = null, loadedGroupId = "A";
const pickerState = {open:false};
const state = {currentGroupId:"A", currentGroup:{goal_status:"waiting_user", pause_reason:"waiting_user"},
  messages:[], pendingAttachments:[], composerDrafts:new Map()};
const showToast = (...a) => notices.push(a);
const reportPostWarning = () => false;
const focusGroupComposer = () => focusCalls.push("focus");
const api = async (url, opts = {}) => { posts.push({url, opts, body: JSON.parse(opts.body || "{}")}); return {message:{id:99}}; };
let domCard = null;
const document = {
  querySelectorAll: (sel) => (sel === ".choice-card" && domCard ? [domCard] : []),
  querySelector: (sel) => (sel.includes("data-choice-card") && domCard ? domCard : null),
};
""" + _section(src, "  // ── Owner decision cards ([[CHOICES]]) + 4KMCH knob/wheel takeover",
               "  function renderMessages(scrollBottom)") + r"""
function makeBtn(labelText) {
  const labelObj = {textContent: labelText};
  const cls = new Set();
  const btn = {
    disabled: false, textContent: labelText, dataset: {}, attrs: {}, _label: labelObj,
    classList: {add:c=>cls.add(c), remove:c=>cls.delete(c), toggle:(c,v)=>v?cls.add(c):cls.delete(c),
      contains:c=>cls.has(c)},
    setAttribute:(k,v)=>{btn.attrs[k]=v;},
    querySelector:(sel)=>sel === ".choice-label" ? labelObj : null,
  };
  return btn;
}
const msgA = {id:10, sender_type:"agent", deleted:false, metadata:{choices:[
  {label:"<img src=x onerror=alert(1)>", reply:"买A"},
  {label:"方案B", reply:"买B"},
]}};
state.messages = [msgA];

// 1) Render: XSS escaped, recommended highlighted on first item, custom input appended.
let html = renderChoiceCard(msgA);
assert.ok(!html.includes("<img"), "label must be escaped: " + html);
assert.ok(html.includes("&lt;img src=x onerror=alert(1)&gt;"), html);
assert.ok(html.includes('class="choice-btn is-recommended is-active"') || html.includes("is-recommended"), html);
assert.ok(html.includes("推荐"), html);
assert.equal((html.match(/data-choice-idx=/g) || []).length, 2, html);
assert.ok(html.includes("data-choice-custom=\"10\"") && html.includes("自定义输入"), html);
assert.ok(!html.includes("disabled"), "waiting group without newer human reply is clickable");

// 2) Locking: newer human reply or group no longer waiting_user disables buttons.
state.messages = [msgA, {id:11, sender_type:"human", deleted:false, content:"补充"}];
assert.ok(renderChoiceCard(msgA).includes("disabled"), "newer human reply must lock the card");
state.messages = [msgA];
state.currentGroup.goal_status = "running"; state.currentGroup.pause_reason = "none";
assert.ok(renderChoiceCard(msgA).includes("disabled"), "non-waiting group must lock the card");
state.currentGroup.goal_status = "waiting_user"; state.currentGroup.pause_reason = "waiting_user";
assert.ok(!renderChoiceCard(msgA).includes("disabled"));

// 2b) Non-goal chats: owner choice cards stay actionable instead of disabled dead buttons.
state.currentGroup = {goal_status:"idle", pause_reason:"none", active_goal:null};
assert.ok(!renderChoiceCard(msgA).includes("disabled"), "non-goal choice card must be enabled");
assert.equal(activeChoiceMessage()?.id, 10);
assert.equal(choiceTakeoverContext()?.id, 10);
state.currentGroup = {goal_status:"idle", pause_reason:"none", active_goal:"已有目标"};
assert.ok(renderChoiceCard(msgA).includes("disabled"), "active-goal idle group still locks stale cards");
state.currentGroup = {goal_status:"done", pause_reason:"none", active_goal:"已完成但保留的目标"};
assert.ok(!renderChoiceCard(msgA).includes("disabled"), "completed goal (active_goal kept) must unlock new cards");
assert.equal(activeChoiceMessage()?.id, 10);
state.currentGroup = {goal_status:"waiting_user", pause_reason:"waiting_user", active_goal:"进行中的目标"};

// 3) Focus cycling: options + custom, circular.
choiceFocus = null;
let info = ensureChoiceFocus();
assert.equal(info.total, 3);
assert.equal(info.focus.index, 0);
moveChoiceFocus(1);
assert.equal(choiceFocus.index, 1);
moveChoiceFocus(1);
assert.equal(choiceFocus.index, 2);
moveChoiceFocus(1);
assert.equal(choiceFocus.index, 0);
moveChoiceFocus(-1);
assert.equal(choiceFocus.index, 2);

// 4) Takeover gating: draft / modal / search / picker all disable takeover.
choiceFocus = null;
$("composerInput").value = "";
assert.equal(choiceTakeoverContext()?.id, 10);
$("composerInput").value = "草稿正在写";
assert.equal(choiceTakeoverContext(), null, "draft must win over option takeover");
$("composerInput").value = "";
$("modalBackdrop").hidden = false; assert.equal(choiceTakeoverContext(), null); $("modalBackdrop").hidden = true;
$("inGroupSearchStrip").hidden = false; assert.equal(choiceTakeoverContext(), null); $("inGroupSearchStrip").hidden = true;
pickerState.open = true; assert.equal(choiceTakeoverContext(), null); pickerState.open = false;
// Staged attachments or a quote target are drafts too: takeover must yield to them.
state.pendingAttachments = [{id: 1}];
assert.equal(choiceTakeoverContext(), null, "staged attachment draft must win over option takeover");
state.pendingAttachments = [];
state.replyTo = {id: 5};
assert.equal(choiceTakeoverContext(), null, "reply target draft must win over option takeover");
state.replyTo = null;

// 5) Clicking an option sends a normal human message (reply_to_id) and locks the DOM card.
const buttons = [makeBtn("买A"), makeBtn("方案B"), makeBtn("✏️ 自定义输入…")];
const cardCls = new Set();
domCard = {dataset:{choiceCard:"10"}, classList:{add:c=>cardCls.add(c), remove:c=>cardCls.delete(c)},
  querySelectorAll:()=>buttons};
choiceFocus = null;
(async () => {
  await selectChoice(10, 0);
  assert.equal(posts.length, 1);
  assert.equal(posts[0].url, "/api/groups/A/messages");
  assert.deepEqual(posts[0].body, {
    sender_id:"user", sender_type:"human", content:"买A", reply_to_id:10,
  });
  assert.ok(!("auto_dispatch" in posts[0].body), "clicked choice dispatches immediately");
  assert.ok(buttons.every(b => b.disabled === true), "all buttons disabled after selection");
  assert.ok(buttons[0]._label.textContent.startsWith("✓ 已选 · "), buttons[0]._label.textContent);
  assert.ok(cardCls.has("is-locked"));
  // Anti-double-click / anti-duplicate.
  await selectChoice(10, 1);
  assert.equal(posts.length, 1, "second click on an already selected card must be ignored");
  assert.equal(activeChoiceMessage(), null);
  assert.equal(choiceTakeoverContext(), null);

  // 6) Skipping via Esc removes takeover so the knob falls back to group switching.
  choiceSkipped.add(10);
  assert.equal(choiceTakeoverContext(), null);
  choiceSkipped.clear();

  // 7) "Custom input..." exits takeover and focuses the composer without sending.
  state.messages = [{id:12, sender_type:"agent", deleted:false, metadata:{choices:[
    {label:"A", reply:"A"}, {label:"B", reply:"B"}]}}];
  choiceFocus = {groupId:"A", msgId:12, index:2};
  posts.length = 0;
  activateChoiceFocus();
  assert.equal(posts.length, 0);
  assert.equal(focusCalls.length, 1);
  assert.equal(choiceFocus, null);
  assert.ok(choiceSkipped.has(12), "custom input must exit takeover just like Esc");

  // 7b) Mouse path uses the same helper: choosing custom input must NOT let takeover
  // resume (previously the next confirm hijacked the composer and sent option 1).
  state.messages = [{id:14, sender_type:"agent", deleted:false, metadata:{choices:[
    {label:"选项一", reply:"选一"}, {label:"选项二", reply:"选二"}]}}];
  choiceSkipped.clear(); choiceFocus = null; posts.length = 0;
  const beforeFocus = focusCalls.length;
  chooseCustomInput(14);
  assert.ok(choiceSkipped.has(14));
  assert.equal(choiceFocus, null);
  assert.equal(focusCalls.length, beforeFocus + 1);
  assert.equal(choiceTakeoverContext(), null, "takeover must stay off after custom-input click");
  assert.equal(activeChoiceMessage(), null);
  // With no text draft, the next confirm does not send anything.
  activateChoiceFocus();
  await new Promise(r => setImmediate(r));
  assert.equal(posts.length, 0, "confirm after custom-input click must not send an option");

  // 8) Submitting a real option through activateChoiceFocus posts reply_to_id.
  state.messages = [{id:13, sender_type:"agent", deleted:false, metadata:{choices:[
    {label:"确认", reply:"就按这个来"}, {label:"再想想", reply:"再看看"}]}}];
  choiceFocus = {groupId:"A", msgId:13, index:0};
  await activateChoiceFocus();
  await new Promise(r => setImmediate(r));
  assert.equal(posts.length, 1);
  assert.equal(posts[0].body.reply_to_id, 13);
  assert.equal(posts[0].body.content, "就按这个来");

  // 9) Completed goal keeps active_goal: clicking an option and custom input both work.
  state.currentGroup = {goal_status:"done", pause_reason:"none", active_goal:"已完成但保留的目标"};
  state.messages = [{id:16, sender_type:"agent", deleted:false, metadata:{choices:[
    {label:"继续", reply:"继续做"}, {label:"归档", reply:"归档吧"}]}}];
  choiceSelected.clear(); choiceSkipped.clear(); choiceFocus = null; posts.length = 0;
  assert.ok(!renderChoiceCard(state.messages[0]).includes("disabled"));
  const doneButtons = [makeBtn("继续"), makeBtn("归档"), makeBtn("✏️ 自定义输入…")];
  const doneCls = new Set();
  domCard = {dataset:{choiceCard:"16"}, classList:{add:c=>doneCls.add(c), remove:c=>doneCls.delete(c)},
    querySelectorAll:()=>doneButtons};
  await selectChoice(16, 1);
  await new Promise(r => setImmediate(r));
  assert.equal(posts.length, 1);
  assert.equal(posts[0].body.reply_to_id, 16);
  assert.equal(posts[0].body.content, "归档吧");
  assert.ok(doneButtons.every(b => b.disabled === true));

  // New card after completed goal: custom-input click exits takeover and focuses composer.
  state.messages = [{id:17, sender_type:"agent", deleted:false, metadata:{choices:[
    {label:"方案A", reply:"A"}, {label:"方案B", reply:"B"}]}}];
  choiceSelected.clear(); choiceSkipped.clear(); choiceFocus = null; posts.length = 0;
  const beforeDoneFocus = focusCalls.length;
  chooseCustomInput(17);
  assert.ok(choiceSkipped.has(17));
  assert.equal(focusCalls.length, beforeDoneFocus + 1);
  assert.equal(choiceTakeoverContext(), null, "custom input after done-goal card must not misfire");
  activateChoiceFocus();
  await new Promise(r => setImmediate(r));
  assert.equal(posts.length, 0);
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    subprocess.run(["node", "-"], input=program, encoding="utf8", check=True, timeout=20)


def test_knob_keyboard_and_wheel_takeover():
    src = _app_js()
    keydown = _section(src, '    document.addEventListener("keydown", (e) => {', "    // Global click dismiss popovers")
    wheel_start = src.index('    stream.addEventListener("wheel"')
    wheel_tail = "}, { passive: false });"
    wheel_end = src.index(wheel_tail, wheel_start) + len(wheel_tail)
    wheel_snippet = src[wheel_start:wheel_end]

    program = r"""
const assert = require("node:assert/strict");
const esc = (s) => String(s ?? "");
const nodes = {}, posts = [], focused = [], cycles = [], sent = [], skipped = [];
const $ = id => nodes[id] ??= {hidden:true, disabled:false, value:"", textContent:"",
  classList:{contains:(c)=>c==="active" && id==="view-chat"}};
$("modalBackdrop").hidden = true;
$("inGroupSearchStrip").hidden = true;
let pendingGroupId = null, loadedGroupId = "A";
const pickerState = {open:false};
const state = {currentGroupId:"A", currentGroup:{goal_status:"waiting_user", pause_reason:"waiting_user"}, messages:[]};
const showToast = () => {}, reportPostWarning = () => false;
const focusGroupComposer = () => focused.push("composer");
const api = async (url, opts = {}) => { posts.push(JSON.parse(opts.body || "{}")); return {message:{id:99}}; };
const document = {activeElement:{tagName:"DIV"}, addEventListener:(name, cb) => { if (name === "keydown") keyListener = cb; }};
let keyListener = null;
let domCard = null;
// Real helper subset needed for keyboard/wheel behavior.
""" + _section(src, "  // ── Owner decision cards ([[CHOICES]]) + 4KMCH knob/wheel takeover",
               "  function renderMessages(scrollBottom)") + r"""
function setupMsg(id) {
  state.messages = [{id, sender_type:"agent", deleted:false, metadata:{choices:[
    {label:"选项1", reply:"答复1"}, {label:"选项2", reply:"答复2"}]}}];
  choiceFocus = null;
  choiceSkipped.clear();
  const cls = new Set();
  domCard = {dataset:{choiceCard:String(id)}, classList:{add:c=>cls.add(c), remove:c=>cls.delete(c)},
    querySelectorAll:()=>[], _classes:cls};
}
// Keyboard handler harness stubs.
let shortcutRecordingId = null, shortcutHint = "", nextAction = null;
const MODIFIER_CODES = new Set(), shortcuts = {}, pickerStateRef = pickerState;
const isFunctionKey = () => false, isBrowserRiskFKey = () => false;
const normalizeBinding = () => null, bindingKey = () => "", saveShortcuts = () => {};
const renderShortcutsPane = () => {}, matchAction = () => nextAction;
const openGroupPicker = () => {}, closeGroupPicker = () => {}, moveGroupPicker = () => {};
const pickGroup = () => {}, openNewGroupModal = () => {}, closeGroupSearch = () => {};
const isChatViewActive = () => true, isSearchOpen = () => false, closeModal = () => {};
const cycleGroup = (d) => cycles.push(d);
const sendMessage = () => sent.push("draft");
""" + keydown + r"""
function ev(over = {}) {
  return {key:"", code:"", ctrlKey:false, altKey:false, shiftKey:false, metaKey:false,
    isComposing:false, keyCode:0, repeat:false, prevented:false, stopped:false,
    preventDefault(){this.prevented = true;}, stopPropagation(){this.stopped = true;}, ...over};
}
(async () => {
  setupMsg(20);
  // Knob right/left move the highlight instead of switching groups.
  nextAction = "nextGroup";
  let e = ev({code:"BracketRight"});
  keyListener(e);
  assert.equal(choiceFocus.index, 1);
  assert.ok(e.prevented && e.stopped);
  assert.deepEqual(cycles, [], "knob must not switch groups while an option card is waiting");
  nextAction = "prevGroup";
  keyListener(ev({code:"BracketLeft"}));
  assert.equal(choiceFocus.index, 0);
  assert.deepEqual(cycles, []);
  // Directions (unfocused input) cycle too: 4 items (2 options + custom + wait total 3).
  keyListener(ev({key:"ArrowDown"}));
  assert.equal(choiceFocus.index, 1);
  keyListener(ev({key:"ArrowLeft"}));
  assert.equal(choiceFocus.index, 0);
  keyListener(ev({key:"ArrowDown"}));
  keyListener(ev({key:"ArrowDown"}));
  assert.equal(choiceFocus.index, 2, "highlight reaches custom input slot");
  keyListener(ev({key:"ArrowUp"}));
  assert.equal(choiceFocus.index, 1);

  // Knob press (focusComposer) confirms the highlighted option and sends reply_to_id.
  setupMsg(21);
  posts.length = 0; focused.length = 0;
  nextAction = "focusComposer";
  keyListener(ev({code:"KeyI"}));
  await new Promise(r => setImmediate(r));
  assert.equal(posts.length, 1);
  assert.equal(posts[0].reply_to_id, 21);
  assert.equal(posts[0].content, "答复1");
  assert.equal(focused.length, 0, "confirming an option must not just focus the composer");

  // K2 (sendMessage) does the same for the current highlight.
  setupMsg(22);
  posts.length = 0;
  nextAction = "nextGroup"; keyListener(ev({code:"BracketRight"})); // highlight option 2
  nextAction = "sendMessage";
  keyListener(ev({code:"Enter"}));
  await new Promise(r => setImmediate(r));
  assert.equal(posts.length, 1);
  assert.equal(posts[0].content, "答复2");
  assert.equal(posts[0].reply_to_id, 22);
  assert.deepEqual(sent, [], "K2 must not send the composer draft while confirming a choice");

  // Custom slot selection via knob press focuses composer instead of sending.
  setupMsg(23);
  posts.length = 0; focused.length = 0;
  choiceFocus = {groupId:"A", msgId:23, index:2};
  nextAction = "focusComposer";
  keyListener(ev({code:"KeyI"}));
  assert.equal(posts.length, 0);
  assert.equal(focused.length, 1);

  // Esc skips the card; knob immediately returns to group switching.
  setupMsg(24);
  nextAction = "nextGroup";
  keyListener(ev({key:"Escape"}));
  assert.ok(choiceSkipped.has(24));
  assert.equal(choiceTakeoverContext(), null);
  keyListener(ev({code:"BracketRight"}));
  assert.deepEqual(cycles, [1], "after Esc the knob switches groups again");

  // With a draft in the composer, takeover is off: knob switches groups, K2 sends draft.
  setupMsg(25);
  $("composerInput").value = "草稿文字";
  cycles.length = 0; sent.length = 0; posts.length = 0;
  nextAction = "nextGroup"; keyListener(ev({code:"BracketRight"}));
  assert.deepEqual(cycles, [1], "draft present -> original group-switch behavior");
  nextAction = "sendMessage"; keyListener(ev({code:"Enter"}));
  assert.deepEqual(sent, ["draft"]);
  assert.equal(posts.length, 0, "draft send must not click a choice");
  $("composerInput").value = "";

  // Wheel on the option card cycles highlight and prevents default; no active card -> untouched.
  let wheelListener = null;
  const stream = {addEventListener:(name, cb) => { if (name === "wheel") wheelListener = cb; }};
""" + wheel_snippet + r"""
  setupMsg(26);
  choiceFocus = null;
  wheelListener({target:{closest:(sel)=>sel === ".choice-card" ? domCard : null},
    deltaY:120, preventDefault(){this.prevented = true;}, prevented:false});
  assert.equal(choiceFocus.index, 1, "wheel down moves to next option");
  let w2 = {target:{closest:()=>domCard}, deltaY:-120, preventDefault(){this.prevented = true;}, prevented:false};
  wheelListener(w2);
  assert.equal(choiceFocus.index, 0, "wheel up moves back");
  assert.ok(w2.prevented, "wheel on active card prevents chat scrolling");
  const w3 = {target:{closest:()=>null}, deltaY:120, preventDefault(){this.prevented = true;}, prevented:false};
  wheelListener(w3);
  assert.equal(w3.prevented, false, "wheel outside the choice card scrolls normally");
  // Inactive (no draft/card) wheel does not prevent default either.
  choiceSkipped.add(26);
  const w4 = {target:{closest:()=>domCard}, deltaY:120, preventDefault(){this.prevented = true;}, prevented:false};
  wheelListener(w4);
  assert.equal(w4.prevented, false);
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    subprocess.run(["node", "-"], input=program, encoding="utf8", check=True, timeout=20)


def test_choices_ui_static_contract():
    root = Path(__file__).parents[1] / "web"
    src = (root / "app.js").read_text("utf8")
    css = (root / "styles.css").read_text("utf8")
    assert "renderChoiceCard(msg)" in src and "data-choice-card" in src
    assert "choice-btn[data-choice-idx]" in src and "data-choice-custom" in src
    assert "choiceTakeoverContext" in src and "moveChoiceFocus" in src
    assert "chooseCustomInput(Number(el.dataset.choiceCustom))" in src
    assert "4KMCH" in src and "旋钮" in src
    assert ".choice-card" in css and ".choice-btn.is-active" in css and ".choice-rec" in css
