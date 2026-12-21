"""Natural conversation UI seams: zero batch buttons, auto_dispatch sends, quiet-window hint."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path


def test_no_continuous_speech_buttons_or_locks():
    web = Path(__file__).parents[1] / "web"
    html = (web / "index.html").read_text("utf8")
    src = (web / "app.js").read_text("utf8")
    # The old hard-lock checkbox and finish button are gone; only the send button remains.
    for gone in ("batchMode", "finishBatch", "连续发言", "说完了"):
        assert gone not in html, gone
    footer = html[html.index('<div class="composer-footer">'):html.index("</footer>")]
    assert '<input type="checkbox"' not in footer
    assert footer.count("<button") == 1 and 'id="sendBtn"' in footer
    # The only new affordance is a pure-text hint (no button, no click handler).
    m = re.search(r'<span[^>]*id="autoBatchHint"[^>]*>([^<]*)</span>', footer)
    assert m and m.group(1).strip() == "等你补充…", footer
    assert "autoBatchHint" in src and "sendTypingPing" in src and "/typing" in src
    assert "batchMode" not in src and "finishBatch" not in src and "loadPendingDispatch" not in src
    assert "dispatch-pending" not in src and "defer_dispatch" not in src
    # Sends go through the server-side auto-batcher; locks no longer swallow rapid messages.
    assert "auto_dispatch: true" in src
    send = src[src.index("  async function sendMessage"):src.index("  // ── Secondary Views")]
    assert "locks.has(targetGroupId)" not in send
    assert "batchMode" not in send and "finishBatch" not in send


def test_auto_batch_ui_harness():
    src = (Path(__file__).parents[1] / "web/app.js").read_text("utf8")

    def section(start, end):
        pos = src.index(start)
        return src[pos:src.index(end, pos)]

    program = r"""
const assert = require("node:assert/strict");
const realSetTimeout = global.setTimeout, realClearTimeout = global.clearTimeout;
// Shorten only the 500ms cancel-confirmation waits so the timeout path runs instantly.
const setTimeout = (fn, ms) => realSetTimeout(fn, ms === 500 ? 0 : ms);
const clearTimeout = id => realClearTimeout(id);
const nodes = {}, notices = [], calls = [], posts = [];
const $ = id => nodes[id] ??= {hidden:true, disabled:false, value:"", textContent:"", dataset:{}, classList:{contains:()=>false}};
const pendingGroupId = null, loadedGroupId = "A";
const state = {currentGroupId:"A", currentGroup:{pause_reason:"none", trigger_mode:"smart"},
  composerDrafts:new Map(), pendingAttachments:[], replyTo:null};
const showToast = (...a) => notices.push(a);
const noop = () => {};
let mentionFlag = false, unmentionedCalls = 0;
const hasAnyMention = () => mentionFlag, hideUnmentionedHint = noop, resizeComposer = noop, renderPendingFiles = noop,
  renderReplyBar = noop, closeComposerMenus = noop, reportPostWarning = () => false,
  showUnmentionedHint = () => { unmentionedCalls++; },
  liveDraft = () => ({text:"",pendingAttachments:[],replyTo:null}), savedDraft = liveDraft, restoreDraft = noop;
let handlers = {};
const api = (url, opts = {}) => {
  calls.push([url, opts]);
  if (url.endsWith("/messages")) posts.push(JSON.parse(opts.body || "{}"));
  const key = Object.keys(handlers).find(k => url.endsWith(k));
  if (!key) return Promise.reject(new Error("unexpected " + url));
  const h = handlers[key];
  return typeof h === "function" ? h(url, opts) : Promise.resolve(h);
};
function loadRuns() { calls.push(["loadRuns"]); }
""" + section("  // ── Natural conversation: server-side auto batching hint", "  async function loadAllMembers") + section(
        "  const locks = new Set()", "  function renderWork"
    ) + section("  async function sendMessage", "  // ── Secondary Views") + r"""
const sent = url => calls.filter(([u]) => u.endsWith(url));
(async () => {
  // 1) Rapid send while a groupAction lock is held is NOT swallowed; body uses auto_dispatch.
  locks.add("A");
  handlers = {"/messages": {message: {id: 11}, dispatched_runs: [], deferred: true, auto_dispatch: true}};
  $("composerInput").value = "第一句";
  await sendMessage();
  assert.equal(posts.length, 1);
  assert.equal(posts[0].auto_dispatch, true);
  assert.equal("defer_dispatch" in posts[0], false);
  assert.equal($("composerInput").value, "");
  assert.equal($("autoBatchHint").hidden, false, "pending auto batch shows the plain text hint");
  clearTimeout(autoHintTimer);
  assert.ok((autoSentAt.get("A") || 0) > 0, "per-group send timestamp recorded");
  assert.equal(unmentionedCalls, 0);
  locks.delete("A");

  // 2) Hint is purely server-derived: auto_count>0 stays visible, 0 hides it;
  //    manual/goal pause hides it and stops polling until the group is resumed.
  handlers = {"/pending-dispatch": {message_ids: [11], count: 1, auto_count: 1}};
  await refreshAutoHint("A");
  assert.equal($("autoBatchHint").hidden, false);
  clearTimeout(autoHintTimer);
  state.currentGroup.pause_reason = "manual";
  calls.length = 0;
  await refreshAutoHint("A");
  assert.equal($("autoBatchHint").hidden, true);
  assert.equal(sent("/pending-dispatch").length, 0, "no polling while manually paused");
  state.currentGroup.pause_reason = "goal_paused";
  await refreshAutoHint("A");
  assert.equal($("autoBatchHint").hidden, true);
  assert.equal(sent("/pending-dispatch").length, 0, "no polling while goal-paused");
  state.currentGroup.pause_reason = "none";
  handlers = {"/pending-dispatch": {message_ids: [], count: 0, auto_count: 0}};
  await refreshAutoHint("A");
  assert.equal($("autoBatchHint").hidden, true);
  // Manual-only pending batches never show the auto quiet-window hint.
  handlers = {"/pending-dispatch": {message_ids: [9], count: 1, auto_count: 0}};
  await refreshAutoHint("A");
  assert.equal($("autoBatchHint").hidden, true);

  // 3) Typing heartbeat is throttled, near an open window, and keyed per group.
  calls.length = 0; lastTypingPingAt = 0; autoSentAt.clear();
  handlers = {"/typing": {ok: true}};
  sendTypingPing();
  assert.equal(sent("/typing").length, 0, "no ping when no auto window could be open");
  autoSentAt.set("A", Date.now());
  sendTypingPing();
  sendTypingPing();
  assert.equal(sent("/typing").length, 1);
  assert.equal(sent("/typing")[0][1].method, "POST");
  // A's recent send must not cause a heartbeat in B after switching groups.
  state.currentGroupId = "B";
  lastTypingPingAt = 0;
  sendTypingPing();
  assert.equal(sent("/typing").length, 1, "no cross-group heartbeat");
  state.currentGroupId = "A";

  // 4) Mention-mode no-@ hint waits for the burst to flush; suppressed if a run was created.
  handlers = {"/messages": {message: {id: 12, content: "hello"}, dispatched_runs: [], deferred: true, auto_dispatch: true}};
  state.currentGroup.trigger_mode = "mention";
  mentionFlag = false; unmentionedCalls = 0;
  $("composerInput").value = "没带at";
  await sendMessage();
  assert.equal(unmentionedCalls, 0, "no early flash while the burst window is open");
  assert.ok(pendingUnmentioned && pendingUnmentioned.messageId === 12);
  clearTimeout(autoHintTimer);
  handlers = {"/pending-dispatch": {message_ids: [], count: 0, auto_count: 0}, "/runs": []};
  await refreshAutoHint("A");
  await new Promise(r => setImmediate(r));
  assert.equal(unmentionedCalls, 1, "shown once the flush completed with no run for #12");
  handlers = {"/messages": {message: {id: 13, content: "hello2"}, dispatched_runs: [], deferred: true, auto_dispatch: true}};
  unmentionedCalls = 0;
  $("composerInput").value = "还是没带at";
  await sendMessage();
  clearTimeout(autoHintTimer);
  handlers = {"/pending-dispatch": {message_ids: [], count: 0, auto_count: 0}, "/runs": [{id: "r1", trigger_msg_id: 13}]};
  await refreshAutoHint("A");
  await new Promise(r => setImmediate(r));
  assert.equal(unmentionedCalls, 0, "no hint when the flushed batch did wake someone");
  // A follow-up carrying @ clears the pending candidate immediately.
  mentionFlag = true; unmentionedCalls = 0;
  handlers["/messages"] = {message: {id: 14, content: "@agy hi"}, dispatched_runs: [], deferred: true, auto_dispatch: true};
  $("composerInput").value = "@agy hi";
  await sendMessage();
  clearTimeout(autoHintTimer);
  assert.equal(pendingUnmentioned, null);
  assert.equal(unmentionedCalls, 0);

  // 5) cancel-active still probes each requested run directly (P0 behavior preserved).
  calls.length = 0;
  let probes = 0;
  handlers = {
    "/cancel-active": {ok: true, requested_run_ids: ["r1", "r2"], count: 2},
    "/api/runs/r1": () => { probes++; return Promise.resolve({id: "r1", status: probes < 2 ? "running" : "cancelled"}); },
    "/api/runs/r2": {id: "r2", status: "cancelled"},
  };
  await groupAction("/cancel-active");
  assert.equal(probes, 2);
  assert.ok(notices.at(-1)[0].includes("本轮已停止"), notices.at(-1)[0]);
  assert.equal(calls.filter(([u]) => u.endsWith("/runs")).length, 0);

  // 6) Empty cancel: no probes at all.
  calls.length = 0;
  handlers = {"/cancel-active": {ok: true, requested_run_ids: [], count: 0}};
  await groupAction("/cancel-active");
  assert.ok(!calls.some(([u]) => u.includes("/api/runs/")), JSON.stringify(calls));
  assert.ok(notices.at(-1)[0].includes("没有运行或排队任务"));

  // 7) A target whose direct probe fails is never assumed stopped.
  handlers = {
    "/cancel-active": {ok: true, requested_run_ids: ["r9"], count: 1},
    "/api/runs/r9": () => Promise.reject(new Error("offline")),
  };
  await groupAction("/cancel-active");
  assert.ok(notices.at(-1)[0].includes("部分任务未确认停止"), notices.at(-1)[0]);
  assert.ok(!notices.at(-1)[0].includes("本轮已停止"));
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    subprocess.run(["node", "-"], input=program, encoding="utf8", check=True, timeout=20)
