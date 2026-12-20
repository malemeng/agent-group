"""P0 web seam checks: paused batch dispatch, cancel-active confirmation, pending restore."""
from __future__ import annotations

import subprocess
from pathlib import Path


def test_p0_web_seams():
    src = (Path(__file__).parents[1] / "web/app.js").read_text("utf8")

    def section(start, end):
        pos = src.index(start)
        return src[pos:src.index(end, pos)]

    program = r"""
const assert = require("node:assert/strict");
// Shorten only the 500ms cancel-confirmation waits so the timeout path runs instantly.
const realSetTimeout = global.setTimeout;
const setTimeout = (fn, ms) => realSetTimeout(fn, ms === 500 ? 0 : ms);
const nodes = {}, notices = [], calls = [];
const $ = id => nodes[id] ??= {hidden:true, checked:false, disabled:false, value:"", textContent:"", classList:{contains:()=>false}};
const pendingGroupId = null, loadedGroupId = "A";
const state = {currentGroupId:"A", currentGroup:{pause_reason:"none", trigger_mode:"smart"},
  composerDrafts:new Map(), pendingAttachments:[], replyTo:null};
const showToast = (...a) => notices.push(a);
const noop = () => {};
const hasAnyMention=()=>false, hideUnmentionedHint=noop, resizeComposer=noop, renderPendingFiles=noop,
  renderReplyBar=noop, closeComposerMenus=noop, reportPostWarning=()=>false, showUnmentionedHint=noop,
  liveDraft=()=>({text:"",pendingAttachments:[],replyTo:null}), savedDraft=liveDraft, restoreDraft=noop;
let handlers = {};
const api = (url) => {
  calls.push(url);
  const key = Object.keys(handlers).find(k => url.endsWith(k));
  if (!key) return Promise.reject(new Error("unexpected " + url));
  const h = handlers[key];
  return typeof h === "function" ? h(url) : Promise.resolve(h);
};
function loadRuns() { calls.push("loadRuns"); }
""" + section("  const batches = new Map()", "  function renderWork") + section(
        "  async function loadPendingDispatch", "  async function loadAllMembers"
    ) + section("  async function sendMessage", "  // ── Secondary Views") + r"""
(async () => {
  // 1) dispatch-pending blocked by pause: batch must survive, no success toast, no auto-dispatch.
  batches.set("A", {sent: 2, sending: 0, restored: true});
  handlers = {"/dispatch-pending": {ok: true, message_ids: [3, 4], trigger_msg_id: null,
                                    dispatched_runs: [], blocked_reason: "paused"}};
  await groupAction("/dispatch-pending");
  assert.equal(batches.has("A"), true);
  assert.ok(notices.at(-1)[0].includes("群已暂停"), notices.at(-1)[0]);
  assert.ok(notices.at(-1)[0].includes("2 句"), notices.at(-1)[0]);
  assert.ok(!notices.at(-1)[0].includes("已提交"));
  assert.equal($("batchMode").checked, true);
  assert.equal($("finishBatch").disabled, false);

  // 2) successful dispatch clears the batch.
  handlers = {"/dispatch-pending": {ok: true, message_ids: [3, 4], trigger_msg_id: 4,
                                    dispatched_runs: [], blocked_reason: null}};
  await groupAction("/dispatch-pending");
  assert.equal(batches.has("A"), false);
  assert.ok(notices.at(-1)[0].includes("连续发言已提交"));

  // 3) cancel-active probes each requested run directly; queued->cancelled transition is awaited.
  let probes = 0;
  handlers = {
    "/cancel-active": {ok: true, requested_run_ids: ["r1", "r2"], count: 2},
    "/api/runs/r1": () => { probes++; return Promise.resolve({id: "r1", status: probes < 2 ? "running" : "cancelled"}); },
    "/api/runs/r2": {id: "r2", status: "cancelled"},
  };
  await groupAction("/cancel-active");
  assert.equal(probes, 2);
  assert.ok(notices.at(-1)[0].includes("本轮已停止"), notices.at(-1)[0]);
  assert.equal(calls.filter(u => u.endsWith("/runs")).length, 0);

  // 4) idempotent empty cancel: no probes at all.
  calls.length = 0;
  handlers = {"/cancel-active": {ok: true, requested_run_ids: [], count: 0}};
  await groupAction("/cancel-active");
  assert.ok(!calls.some(u => u.includes("/api/runs/")), JSON.stringify(calls));
  assert.ok(notices.at(-1)[0].includes("没有运行或排队任务"));

  // 4b) a target missing from the capped /runs list is never assumed stopped:
  //     a failed direct probe ends in "unconfirmed", not success.
  handlers = {
    "/cancel-active": {ok: true, requested_run_ids: ["r9"], count: 1},
    "/api/runs/r9": () => Promise.reject(new Error("offline")),
  };
  await groupAction("/cancel-active");
  assert.ok(notices.at(-1)[0].includes("部分任务未确认停止"), notices.at(-1)[0]);
  assert.ok(!notices.at(-1)[0].includes("本轮已停止"));

  // 5) reload/switch restores the pending batch from the server.
  handlers = {"/pending-dispatch": {message_ids: [11, 12, 13], count: 3}};
  await loadPendingDispatch("A");
  assert.equal(batches.get("A").sent, 3);
  assert.equal($("batchMode").checked, true);
  assert.equal($("finishBatch").disabled, false);

  // 6) server has no pending batch: a restored, idle batch is cleared.
  handlers = {"/pending-dispatch": {message_ids: [], count: 0}};
  await loadPendingDispatch("A");
  assert.equal(batches.has("A"), false);
  assert.equal($("batchMode").checked, false);

  // 7) a locally toggled batch with nothing sent yet survives a refresh check.
  batches.set("A", {sent: 0, sending: 0});
  await loadPendingDispatch("A");
  assert.equal(batches.has("A"), true);

  // 8) blocked dispatch when the local batch was not loaded keeps state consistent.
  batches.delete("A");
  handlers = {"/dispatch-pending": {ok: true, message_ids: [7], trigger_msg_id: null,
                                    dispatched_runs: [], blocked_reason: "paused"}};
  await groupAction("/dispatch-pending");
  assert.equal(batches.get("A").sent, 1);
  assert.equal($("finishBatch").disabled, false);

  // 9) restore arriving while a deferred send is in flight: the batch object identity is
  //    preserved, `sending` returns to 0, and the send callback is not stranded.
  batches.set("A", {sent: 0, sending: 0, restored: true});
  const original = batches.get("A");
  let resolvePending, resolveSend;
  handlers = {
    "/pending-dispatch": () => new Promise((res) => { resolvePending = res; }),
    "/messages": () => new Promise((res) => { resolveSend = res; }),
  };
  $("composerInput").value = "hello";
  const sending = sendMessage();
  assert.equal(original.sending, 1);
  const restoring = loadPendingDispatch("A");
  resolvePending({message_ids: [21, 22], count: 2});
  await restoring;
  assert.equal(batches.get("A"), original);       // no object replacement
  assert.equal(original.sending, 1);              // still in flight
  assert.equal(original.sent, 2);                 // restored count applied in place
  resolveSend({message: {id: 23}, dispatched_runs: [], deferred: true});
  await sending;
  assert.equal(batches.get("A"), original);
  assert.equal(original.sending, 0);
  assert.equal(original.sent, 3);
  assert.equal($("finishBatch").disabled, false);

  // 10) a restore snapshot that predates a local send is stale and must not roll back counts.
  let resolveStale;
  batches.set("A", {sent: 5, sending: 0, restored: true});
  const target = batches.get("A");
  handlers = {
    "/pending-dispatch": () => new Promise((res) => { resolveStale = res; }),
    "/messages": {message: {id: 24}, dispatched_runs: [], deferred: true},
  };
  const staleRestore = loadPendingDispatch("A");
  $("composerInput").value = "next";
  await sendMessage();                             // bumps the version and sent -> 6
  resolveStale({message_ids: [31, 32, 33, 34], count: 4});
  await staleRestore;
  assert.equal(batches.get("A"), target);
  assert.equal(target.sent, 6);                    // stale snapshot ignored
  assert.equal(target.sending, 0);
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    subprocess.run(["node", "-"], input=program, encoding="utf8", check=True, timeout=20)
