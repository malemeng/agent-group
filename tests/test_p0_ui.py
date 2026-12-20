"""P0 web seam checks: paused batch dispatch, cancel-active polling ids, pending restore."""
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
const nodes = {}, notices = [], calls = [];
const $ = id => nodes[id] ??= {hidden:true, checked:false, disabled:false, textContent:"", classList:{contains:()=>false}};
const pendingGroupId = null, loadedGroupId = "A";
const state = {currentGroupId:"A", currentGroup:{pause_reason:"none"}};
const showToast = (...a) => notices.push(a);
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
    ) + r"""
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

  // 3) cancel-active waits only for requested_run_ids; new runs are never waited on.
  let runPolls = 0;
  handlers = {
    "/cancel-active": {ok: true, requested_run_ids: ["r1", "r2"], count: 2},
    "/runs": () => {
      runPolls++;
      return Promise.resolve(runPolls < 2
        ? [{id: "r1", status: "running"}, {id: "new1", status: "running"}]
        : [{id: "new1", status: "running"}]);
    },
  };
  await groupAction("/cancel-active");
  assert.equal(runPolls, 2);
  assert.ok(notices.at(-1)[0].includes("本轮已停止"));

  // 4) idempotent empty cancel: no /runs polling at all.
  calls.length = 0;
  handlers = {"/cancel-active": {ok: true, requested_run_ids: [], count: 0}};
  await groupAction("/cancel-active");
  assert.ok(!calls.some(u => u.endsWith("/runs")), JSON.stringify(calls));
  assert.ok(notices.at(-1)[0].includes("没有运行或排队任务"));

  // 5) reload/switch restores the pending batch from the server.
  handlers = {"/pending-dispatch": {message_ids: [11, 12, 13], count: 3}};
  await loadPendingDispatch("A");
  assert.equal(batches.get("A").sent, 3);
  assert.equal($("batchMode").checked, true);
  assert.equal($("finishBatch").disabled, false);

  // 6) server has no pending batch: a restored batch is cleared.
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
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    subprocess.run(["node", "-"], input=program, encoding="utf8", check=True, timeout=15)
