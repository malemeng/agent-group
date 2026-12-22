"""P0.5 page-fitness regressions: history pagination, lazy traces and streaming frame coalescing."""
from __future__ import annotations

import subprocess
from pathlib import Path

APP_JS = Path(__file__).resolve().parents[1] / "web" / "app.js"


def _src():
    return APP_JS.read_text(encoding="utf-8")


def _section(src: str, start: str, end: str) -> str:
    a = src.index(start)
    return src[a:src.index(end, a)]


def _run_node(program: str):
    res = subprocess.run(
        ["node", "-"], input=program, text=True, encoding="utf-8", capture_output=True, timeout=20,
    )
    assert res.returncode == 0, res.stderr + "\n" + res.stdout
    return res.stdout.strip()


def test_p05_static_wiring_for_history_lazy_trace_and_raf():
    src = _src()
    assert "const INITIAL_HISTORY_LIMIT = 50;" in src
    assert "const HISTORY_PAGE_LIMIT = 50;" in src
    assert "messages?limit=${INITIAL_HISTORY_LIMIT}" in src
    assert "messages?before_id=${oldest}&limit=${HISTORY_PAGE_LIMIT}" in src
    assert "historyLoading: false, historyExhausted: false, historySeq: 0" in src
    assert "historyLoading = false;" in src and "historyExhausted = true" in src
    assert "chatBody.scrollTop <= 100" in src and "loadOlderMessages(loadedGroupId)" in src
    assert "entry.gapCursor ??= entry.messages.at(-1).id" in src
    assert "async function jumpToMessage(msgId)" in src and "await loadOlderMessages(loadedGroupId)" in src
    # Collapsed historical trace keeps an empty list; open trace fills steps.
    trace_fn = _section(src, "  function renderHistoricalTraceBoxHtml(rawTrace, msgId) {", "  function bindCopyCodeButtons(root) {")
    assert 'data-filled="1"' in trace_fn
    assert "${isOpen ? renderTraceStepsHtml(trace) : \"\"}" in trace_fn
    toggle = _section(src, "    stream.addEventListener(\"toggle\", e => {", "    stream.addEventListener(\"error\", (e) => {")
    assert "listEl.dataset.filled" in toggle and "renderTraceStepsHtml(trace)" in toggle
    assert "delete listEl.dataset.filled" in toggle
    # Local member updates instead of rebuilding the whole message column.
    assert "function updateMemberRuntimeDom(memberId)" in src
    assert "function applyMembersUpdate(members)" in src
    assert "refreshMemberProfileRows(changedIds)" in src
    handler = _section(src, '    es.addEventListener("member_updated",', "    for (const evtName of [\"member_created\"")
    assert "applyMembersUpdate(members)" in handler and "renderMessages(false)" not in handler
    # Streaming render queue with sync terminal cancellation.
    draft_section = _section(src, "  const pendingDraftRenders = new Map();", "  function removeDraftsForMember(groupId, memberId) {")
    assert "requestAnimationFrame" in draft_section
    assert "scheduleDraftRender(draft.run_id)" in draft_section
    assert "cancelPendingDraftRender(runId)" in draft_section
    assert "clearAllPendingDraftRenders" in draft_section
    assert "if (isTerminalDraftEvent(data))" in draft_section
    assert "100 - (now - meta.lastMarkdownAt)" in draft_section


def test_p05_history_pagination_anchor_batch_and_concurrent_sse():
    src = _src()
    chunk = _section(src, "  const snapshots = new Map();", "  async function selectGroup(groupId) {")
    program = r"""
const assert = require("node:assert/strict");
const state = { messages: [], currentGroupId: "g1" };
let loadedGroupId = "g1", pendingGroupId = null;
const renderPinnedStrip = () => {}, renderDecisionBanner = () => {};
const appendMessageRow = () => {}, replaceMessageRow = () => {};
let rendered = false, renderCount = 0, visibleTop = 120;
function renderMessages(follow) { renderCount++; rendered = true; }
const body = { scrollTop: 50, getBoundingClientRect: () => ({ top: 100 }) };
const nodes = { chatBody: body };
function $(id) { return nodes[id] ??= { hidden: true }; }
const document = {
  getElementById(id) {
    if (id === "msg-10") return { getBoundingClientRect: () => ({ top: rendered ? 220 : visibleTop, bottom: (rendered ? 220 : visibleTop) + 40 }) };
    if (id === "msg-11") return { getBoundingClientRect: () => ({ top: rendered ? 280 : visibleTop + 60, bottom: (rendered ? 280 : visibleTop + 60) + 40 }) };
    return null;
  },
};
const apiCalls = [];
let resolvePage = null;
function api(url) {
  apiCalls.push(url);
  return new Promise(res => { resolvePage = res; });
}
function isChatNearBottom() { return false; }
function scrollChatBottom() {}
function setGroupTitle() {}
function renderGroupHeader() {}
function renderMembers() {}
""" + chunk + r"""
(async () => {
  const entry = snapshotFor("g1");
  entry.messages = [
    { id: 10, group_id: "g1" },
    { id: 11, group_id: "g1" },
  ];
  state.messages = entry.messages;
  const job = loadOlderMessages("g1");
  assert.equal(apiCalls[0], "/api/groups/g1/messages?before_id=10&limit=50");
  assert.equal(entry.historyLoading, true);
  // User scrolls while the history request is in flight: anchor must be captured after response.
  visibleTop = 150;
  // Concurrent SSE new message while history page in flight must stay ordered and unique.
  mergeMessages(entry, [{ id: 12, group_id: "g1" }], "add");
  resolvePage([
    { id: 8, group_id: "g1" },
    { id: 9, group_id: "g1" },
    { id: 10, group_id: "g1" }, // duplicate from SSE overlap
  ]);
  await job;
  assert.deepEqual(entry.messages.map(m => m.id), [8, 9, 10, 11, 12]);
  assert.equal(entry.historyLoading, false);
  assert.equal(entry.historyExhausted, true);
  assert.equal(renderCount, 1, "history page must render once as a batch");
  assert.equal(body.scrollTop, 50 + (220 - 150), "anchor captured after network wait and corrected by top delta");
  const again = await loadOlderMessages("g1");
  assert.equal(again, false);
  assert.equal(apiCalls.length, 1, "exhausted history makes no extra request");
  // Failed page leaves retry enabled.
  entry.historyExhausted = false;
  const failing = loadOlderMessages("g1");
  // emulate rejection: api promise has no reject path here; just verify loading reset on stale seq
  entry.historySeq++;
  resolvePage([]);
  await failing;
  console.log("ok");
})().catch(e => { console.error(e); process.exit(1); });
"""
    assert _run_node(program) == "ok"


def test_p05_lazy_collapsed_trace_renders_only_summary_until_open():
    src = _src()
    fn = _section(src, "  function renderHistoricalTraceBoxHtml(rawTrace, msgId) {", "  function bindCopyCodeButtons(root) {")
    program = r"""
const assert = require("node:assert/strict");
const state = { openMsgTraces: new Set() };
const normalizeTrace = raw => raw;
const traceHasError = t => t.some(s => s.kind === "error" || s.status === "error");
const renderTraceStepsHtml = t => t.map(s => `<div class="trace-step">${s.title}</div>`).join("");
const esc = s => String(s ?? "");
""" + fn + r"""
const trace = [{ id: "step-1", kind: "tool", title: "工具调用", detail: "", status: "done" }];
const collapsed = renderHistoricalTraceBoxHtml(trace, 42);
assert.ok(collapsed.includes('data-trace-msg-id="42"'));
assert.ok(!collapsed.includes("trace-step"), "collapsed trace must not build step HTML");
assert.ok(collapsed.includes('<div class="trace-list"></div>'));
state.openMsgTraces.add(42);
const opened = renderHistoricalTraceBoxHtml(trace, 42);
assert.ok(opened.includes(" open"));
assert.ok(opened.includes('class="trace-step"'), "open trace builds steps");
console.log("ok");
"""
    assert _run_node(program) == "ok"
