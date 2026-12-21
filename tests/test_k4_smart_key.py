"""K4 smart stop/relay key: shortcut defaults, legacy migration, dispatch logic and gating."""
from __future__ import annotations

import subprocess
from pathlib import Path


def _app_js() -> str:
    return (Path(__file__).parents[1] / "web/app.js").read_text("utf8")


def _section(src: str, start: str, end: str) -> str:
    pos = src.index(start)
    return src[pos:src.index(end, pos)]


def test_k4_shortcut_defaults_and_legacy_migration():
    src = _app_js()
    block = _section(src, '  const SHORTCUTS_STORAGE_KEY = "agent_group_shortcuts_v1";', "  const codeLabel = (code) => {")
    program = r"""
const assert = require("node:assert/strict");
let storeMap = {};
const localStorage = {
  getItem: k => Object.prototype.hasOwnProperty.call(storeMap, k) ? storeMap[k] : null,
  setItem: (k, v) => { storeMap[k] = String(v); },
  removeItem: k => { delete storeMap[k]; },
};
const state = {currentGroupId:"A", currentGroup:{}, runs:[]};
const pendingGroupId = null, loadedGroupId = "A";
const locks = new Set();
const actions = [], notices = [];
const groupAction = (path, body) => actions.push([path, body]);
const showToast = (...a) => notices.push(a);
const shortcuts = {};
""" + block + r"""
const KEY_O = { ctrl:true, alt:true, shift:true, meta:false, code:"KeyO" };
// Defaults: openPicker is unbound, K4 binds to smartStopOrRelay.
let defaults = cloneDefaultShortcuts();
assert.equal(defaults.openPicker, null);
assert.deepEqual(defaults.smartStopOrRelay, KEY_O);
assert.ok(defaults.prevGroup && defaults.nextGroup && defaults.focusComposer && defaults.sendMessage && defaults.nudgeAdmin);

// Fresh install without saved shortcuts.
storeMap = {};
let loaded = loadShortcuts();
assert.equal(loaded.openPicker, null);
assert.deepEqual(loaded.smartStopOrRelay, KEY_O);

// Legacy save that still had openPicker on K4 and no smartStopOrRelay entry:
// openPicker migrates to null, smartStopOrRelay inherits K4, custom keys survive.
storeMap = {
  agent_group_shortcuts_v1: JSON.stringify({
    openPicker: KEY_O,
    prevGroup: { ctrl:true, alt:true, shift:false, meta:false, code:"KeyP" },
  }),
};
loaded = loadShortcuts();
assert.equal(loaded.openPicker, null, "legacy openPicker on K4 must be migrated away");
assert.deepEqual(loaded.smartStopOrRelay, KEY_O, "new smart action must take over K4");
assert.equal(loaded.prevGroup.code, "KeyP", "unrelated custom bindings preserved");

// Legacy save where openPicker had a non-K4 custom binding: keep it.
storeMap = {
  agent_group_shortcuts_v1: JSON.stringify({
    openPicker: { ctrl:true, alt:true, shift:false, meta:false, code:"KeyO" },
  }),
};
loaded = loadShortcuts();
assert.equal(loaded.openPicker.code, "KeyO");
assert.equal(loaded.openPicker.shift, false);
assert.deepEqual(loaded.smartStopOrRelay, KEY_O);

// Save that already knows smartStopOrRelay: never override user's explicit choices.
storeMap = {
  agent_group_shortcuts_v1: JSON.stringify({
    openPicker: KEY_O,
    smartStopOrRelay: { ctrl:true, alt:true, shift:false, meta:false, code:"KeyJ" },
  }),
};
loaded = loadShortcuts();
assert.deepEqual(loaded.openPicker, KEY_O);
assert.equal(loaded.smartStopOrRelay.code, "KeyJ");

// Legacy save already customised K4 for another action (e.g. sendMessage): preserve that
// custom binding, leave the new smart action unbound, and surface a conflict notice.
storeMap = {
  agent_group_shortcuts_v1: JSON.stringify({ sendMessage: KEY_O, openPicker: KEY_O }),
};
loaded = loadShortcuts();
assert.deepEqual(loaded.sendMessage, KEY_O, "customised sendMessage keeps K4");
assert.equal(loaded.openPicker, null, "legacy default openPicker releases K4");
assert.equal(loaded.smartStopOrRelay, null, "new smart action must not be bound on conflict");
assert.ok(shortcutMigrationNotice.includes("发送消息"), shortcutMigrationNotice);
assert.ok(shortcutMigrationNotice.includes("留空"), shortcutMigrationNotice);
// Notice clears on the next load without conflict.
storeMap = {};
loaded = loadShortcuts();
assert.equal(shortcutMigrationNotice, "");

// Null default survives JSON round-trip (not turned into {}).
storeMap[ "agent_group_shortcuts_v1" ] = JSON.stringify(cloneDefaultShortcuts());
loaded = loadShortcuts();
assert.equal(loaded.openPicker, null);
"""
    subprocess.run(["node", "-"], input=program, encoding="utf8", check=True, timeout=20)


def test_k4_smart_dispatch_priority_and_guards():
    src = _app_js()
    block = _section(src, "  const handleSmartStopOrRelay = async () => {", "  const saveShortcuts = () => {")
    program = r"""
const assert = require("node:assert/strict");
let actions = [], notices = [];
let pendingGroupId = null, loadedGroupId = "A";
let groupSelectSeq = 0;
const locks = new Set();
const state = {currentGroupId:"A", currentGroup:{pause_reason:"none", paused:false}, runs:[]};
const runsStatus = new Map();
const loadRuns = () => Promise.resolve(true);
const groupAction = (path, body) => actions.push([path, body]);
const showToast = (...a) => notices.push(a);
""" + block + r"""
function reset() {
  actions = []; notices = []; locks.clear(); pendingGroupId = null; loadedGroupId = "A";
  state.currentGroupId = "A";
  state.currentGroup = {pause_reason:"none", paused:false};
  state.runs = [];
  runsStatus.clear(); runsStatus.set("A", "ready");
}
(async () => {
  // 1) Active/queued runs -> cancel this round (even when pause_reason is none).
  reset();
  state.runs = [{status:"running"}];
  await handleSmartStopOrRelay();
  assert.deepEqual(actions, [["/cancel-active", undefined]]);
  assert.equal(notices.length, 0);

  reset();
  state.currentGroup.pause_reason = "manual";
  state.runs = [{status:"queued"}, {status:"running"}];
  await handleSmartStopOrRelay();
  assert.deepEqual(actions, [["/cancel-active", undefined]]);

  // Known active SSE-merged run must win even while a refresh has status loading.
  reset();
  runsStatus.set("A", "loading");
  state.runs = [{id:"r1", status:"running"}];
  await handleSmartStopOrRelay();
  assert.deepEqual(actions, [["/cancel-active", undefined]], "known active run cancels even while refreshing");

  // 2) No active runs + hop_limit -> continue relay (+6).
  reset();
  state.currentGroup = {pause_reason:"hop_limit", paused:true};
  await handleSmartStopOrRelay();
  assert.deepEqual(actions, [["/continue-relay?add_hops=6", undefined]]);

  // 3) none/manual -> toggle pause relay with the opposite paused flag.
  reset();
  state.currentGroup = {pause_reason:"none", paused:false};
  await handleSmartStopOrRelay();
  assert.deepEqual(actions, [["", {paused:true}]]);
  reset();
  state.currentGroup = {pause_reason:"manual", paused:true};
  await handleSmartStopOrRelay();
  assert.deepEqual(actions, [["", {paused:false}]]);

  // 4) waiting_user / goal_paused -> toast only, never mutate group state.
  for (const reason of ["waiting_user", "goal_paused"]) {
    reset();
    state.currentGroup = {pause_reason:reason, paused:true};
    await handleSmartStopOrRelay();
    assert.deepEqual(actions, [], reason + " must not call groupAction");
    assert.equal(notices.length, 1);
    assert.ok(notices[0][0].includes(reason), notices[0][0]);
    assert.ok(notices[0][0].includes("无需"), notices[0][0]);
  }

  // 5) Guards: locked group / loading switch / no group -> completely silent no-op.
  reset();
  state.runs = [{status:"running"}];
  locks.add("A");
  await handleSmartStopOrRelay();
  assert.deepEqual(actions, []); assert.equal(notices.length, 0);
  reset();
  state.runs = [{status:"running"}];
  pendingGroupId = "B";
  await handleSmartStopOrRelay();
  assert.deepEqual(actions, []); assert.equal(notices.length, 0);
  reset();
  loadedGroupId = "B";
  state.runs = [{status:"running"}];
  await handleSmartStopOrRelay();
  assert.deepEqual(actions, []); assert.equal(notices.length, 0);
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    subprocess.run(["node", "-"], input=program, encoding="utf8", check=True, timeout=20)


def test_k4_keydown_gating_and_wiring():
    src = _app_js()
    keydown = _section(src, '    document.addEventListener("keydown", (e) => {', "    // Global click dismiss popovers")
    program = r"""
const assert = require("node:assert/strict");
const nodes = {};
let chatActive = true, searchOpen = false;
const $ = id => nodes[id] ??= {hidden: id !== "modalBackdrop" ? false : true, disabled:false, value:"",
  classList:{contains:(c)=>c==="active" && id==="view-chat" && chatActive}};
$("modalBackdrop").hidden = true;
$("inGroupSearchStrip").hidden = true;
let pendingGroupId = null, loadedGroupId = "A";
let groupSelectSeq = 0;
const state = {currentGroupId:"A", currentGroup:{}};
const locks = new Set();
const pickerState = {open:false};
const shortcutRecordingId = null;
let nextAction = null, smartCalls = 0, cycleCalls = [];
const matchAction = () => nextAction;
const handleSmartStopOrRelay = () => { smartCalls++; };
const cycleGroup = d => cycleCalls.push(d);
const openGroupPicker = () => {}, closeGroupPicker = () => {}, closeModal = () => {};
const isChatViewActive = () => chatActive, isSearchOpen = () => searchOpen;
const openNewGroupModal = () => {}, focusGroupComposer = () => {}, sendMessage = () => {};
const closeGroupSearch = () => {};
const choiceTakeoverContext = () => null, moveChoiceFocus = () => {}, activateChoiceFocus = () => {};
const choiceSkipped = new Set(), choiceFocus = null, applyChoiceHighlight = () => {};
let keyListener = null;
const document = {activeElement:{tagName:"DIV"}, addEventListener:(name, cb) => { if (name === "keydown") keyListener = cb; }};
""" + keydown + r"""
function ev(over = {}) {
  return {key:"", code:"", ctrlKey:true, altKey:true, shiftKey:true, metaKey:false,
    isComposing:false, keyCode:0, repeat:false, prevented:false, stopped:false,
    preventDefault(){this.prevented = true;}, stopPropagation(){this.stopped = true;}, ...over};
}
// K4 default chord triggers the smart handler when all gates are open.
nextAction = "smartStopOrRelay";
let e = ev({code:"KeyO"});
keyListener(e);
assert.equal(smartCalls, 1);
assert.ok(e.prevented && e.stopped);
// Modal open -> gated off (no action, no preventDefault).
$("modalBackdrop").hidden = false;
e = ev({code:"KeyO"}); keyListener(e);
assert.equal(smartCalls, 1);
assert.equal(e.prevented, false);
$("modalBackdrop").hidden = true;
// Search strip open -> gated off.
searchOpen = true;
e = ev({code:"KeyO"}); keyListener(e);
assert.equal(smartCalls, 1);
assert.equal(e.prevented, false);
searchOpen = false;
// Non-chat view -> gated off.
chatActive = false;
e = ev({code:"KeyO"}); keyListener(e);
assert.equal(smartCalls, 1);
assert.equal(e.prevented, false);
chatActive = true;
// Locked group (groupAction in flight) -> gated off.
locks.add("A");
e = ev({code:"KeyO"}); keyListener(e);
assert.equal(smartCalls, 1);
assert.equal(e.prevented, false);
locks.delete("A");
// Group switch loading -> gated off.
pendingGroupId = "B";
e = ev({code:"KeyO"}); keyListener(e);
assert.equal(smartCalls, 1);
assert.equal(e.prevented, false);
pendingGroupId = null;
// Picker open: picker branch handles the key first, smart action never runs.
pickerState.open = true;
e = ev({code:"KeyO"}); keyListener(e);
assert.equal(smartCalls, 1);
pickerState.open = false;
// Gate restored -> works again.
e = ev({code:"KeyO"}); keyListener(e);
assert.equal(smartCalls, 2);
assert.ok(e.prevented);
// Knob actions still work normally alongside K4.
nextAction = "prevGroup";
e = ev({code:"BracketLeft", shiftKey:false});
keyListener(e);
assert.deepEqual(cycleCalls, [-1]);
"""
    subprocess.run(["node", "-"], input=program, encoding="utf8", check=True, timeout=20)


def test_k4_sees_runs_while_work_tab_hidden():
    src = _app_js()
    run_handler = _section(src, '    es.addEventListener("run_updated", (e) => {', '    es.addEventListener("file_added"')
    smart_handler = _section(src, "  const handleSmartStopOrRelay = async () => {", "  const saveShortcuts = () => {")
    program = r"""
const assert = require("node:assert/strict");
const nodes = {};
const $ = id => nodes[id] ??= {hidden:true, disabled:false, textContent:"",
  classList:{contains:(c)=>c==="active" && id==="view-runs"}};
$("workList").hidden = true;            // right pane defaults to 成员 tab, not 工作
let callbacks = {};
const es = {addEventListener:(name, cb) => { callbacks[name] = cb; }};
const state = {currentGroupId:"A", currentGroup:{pause_reason:"none", paused:false}, runs:[]};
const runsStatus = new Map([["A", "ready"]]);
const runEventGen = new Map();
let pendingGroupId = null, loadedGroupId = "A";
let groupSelectSeq = 0;
const locks = new Set();
const actions = [], notices = [], loads = [], renders = [];
const groupAction = (path, body) => actions.push([path, body]);
const showToast = (...a) => notices.push(a);
const loadRuns = () => loads.push(1);
const renderWork = () => renders.push("work");
const renderRuns = () => renders.push("runs");
const removeDraft = () => {};
const stopping = new Set();
const TERMINAL_RUN_STATUSES = new Set(["succeeded","failed","timeout","cancelled"]);
function registerHandlers() {
""" + run_handler + r"""
}
""" + smart_handler + r"""
registerHandlers();
(async () => {
assert.equal(typeof callbacks.run_updated, "function");
// A running event arrives while the 工作 tab is hidden: state.runs must still be updated
// (optimistically + refreshed) so K4 knows there is an in-flight task.
callbacks.run_updated({data: JSON.stringify({id:"r1", group_id:"A", member_id:"agy", status:"running", trigger_msg_id:5})});
assert.equal(state.runs.length, 1);
assert.equal(state.runs[0].status, "running");
assert.equal(loads.length, 1, "run list refresh must not depend on the work pane being visible");
assert.ok(renders.includes("work") && renders.includes("runs"));
await handleSmartStopOrRelay();
assert.deepEqual(actions, [["/cancel-active", undefined]], "K4 must cancel active runs, not toggle pause");
// Terminal event updates the same entry in place.
callbacks.run_updated({data: JSON.stringify({id:"r1", group_id:"A", member_id:"agy", status:"succeeded"})});
assert.equal(state.runs[0].status, "succeeded");
assert.ok(stopping.size === 0);
// Events for another group are ignored.
loads.length = 0;
callbacks.run_updated({data: JSON.stringify({id:"r2", group_id:"B", status:"running"})});
assert.equal(state.runs.length, 1);
assert.equal(loads.length, 0);
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    subprocess.run(["node", "-"], input=program, encoding="utf8", check=True, timeout=20)


def test_k4_waits_for_runs_after_group_switch_and_on_get_failure():
    src = _app_js()
    load_block = _section(src, "  function loadRuns() {", "  // ── Natural conversation")
    smart_handler = _section(src, "  const handleSmartStopOrRelay = async () => {", "  const saveShortcuts = () => {")
    program = r"""
const assert = require("node:assert/strict");
const state = {currentGroupId:"A", currentGroup:{pause_reason:"none", paused:false}, runs:[]};
let pendingGroupId = null, loadedGroupId = "A";
let groupSelectSeq = 0;
const locks = new Set();
let runsSeq = 0;
const runsStatus = new Map();
const runEventGen = new Map();
let runsInFlight = null;
const actions = [], notices = [], renders = [];
const pendingRequests = [];
const api = (url) => new Promise((resolve, reject) => pendingRequests.push({url, resolve, reject}));
const groupAction = (path, body) => actions.push([path, body]);
const showToast = (...a) => notices.push(a);
const renderWork = () => renders.push("work");
const renderRuns = () => renders.push("runs");
""" + load_block + smart_handler + r"""
(async () => {
  // Scenario 1: switch cleared runs, GET /runs still pending. K4 awaits/reuses that request,
  // never sends PATCH paused in the meantime; when running arrives it cancels.
  state.runs = [];
  runsStatus.set("A", "loading");
  const loading = loadRuns();
  assert.equal(pendingRequests.length, 1);
  const press = handleSmartStopOrRelay();
  await Promise.resolve();
  assert.deepEqual(actions, [], "must not PATCH pause while GET is pending");
  assert.equal(pendingRequests.length, 1, "K4 must reuse the in-flight query");
  pendingRequests[0].resolve([{id:"r1", member_id:"agy", status:"running"}]);
  assert.equal(await loading, true, "loadRuns returns true on success");
  await press;
  assert.equal(runsStatus.get("A"), "ready");
  assert.deepEqual(actions, [["/cancel-active", undefined]], "after running list arrives K4 cancels");
  assert.ok(renders.includes("work") && renders.includes("runs"));

  // Scenario 2: GET failure -> single toast from loadRuns, no pause/continue, no double toast.
  actions.length = 0; notices.length = 0; pendingRequests.length = 0;
  state.runs = []; state.currentGroup = {pause_reason:"none", paused:false};
  const failing = loadRuns();
  const pressFail = handleSmartStopOrRelay();
  pendingRequests[0].reject(new Error("offline"));
  assert.equal(await failing, false, "loadRuns returns false on failure");
  await pressFail;
  assert.equal(runsStatus.get("A"), "error");
  assert.deepEqual(actions, [], "failed query must not trigger pause/continue");
  assert.equal(notices.length, 1, "exactly one failure toast (no double toast)");
  assert.ok(notices[0][0].includes("offline"), notices[0][0]);
  // Next K4 press starts a fresh query and still refuses to act if it fails.
  pendingRequests.length = 0; notices.length = 0; actions.length = 0;
  const retry = handleSmartStopOrRelay();
  assert.equal(pendingRequests.length, 1, "error state starts a fresh query");
  pendingRequests[0].reject(new Error("offline2"));
  await retry;
  assert.deepEqual(actions, []);
  assert.equal(notices.length, 1);
  assert.ok(notices[0][0].includes("offline2"), notices[0][0]);

  // Scenario 3: group switch while the old group's GET is in flight. The late response and
  // the pending K4 press must never mutate/act on the new group.
  actions.length = 0; notices.length = 0; pendingRequests.length = 0;
  state.currentGroupId = "A"; loadedGroupId = "A";
  state.currentGroup = {pause_reason:"none", paused:false};
  state.runs = []; runsStatus.set("A", "loading"); runsInFlight = null;
  const pA = loadRuns();                      // old group A request pending
  const pressOld = handleSmartStopOrRelay();  // K4 awaiting A's query
  await Promise.resolve();
  // Simulate selectGroup commit for group B: bump seq, drop in-flight, reset runs/status.
  runsSeq++; runsInFlight = null;
  state.currentGroupId = "B"; loadedGroupId = "B";
  state.currentGroup = {pause_reason:"none", paused:false};
  state.runs = []; runsStatus.set("B", "ready");
  pendingRequests[0].resolve([{id:"rA", status:"running"}]);   // A answers late
  assert.equal(await pA, false, "stale group response reports failure");
  await pressOld;
  assert.deepEqual(actions, [], "late old-group response must not act on new group");
  assert.deepEqual(state.runs, [], "old group response must not overwrite new group's runs");
  assert.equal(runsStatus.get("B"), "ready");

  // Scenario 4: malformed (non-array) response must enter error state, never idle/ready;
  // K4 waiting on it must not send PATCH paused.
  actions.length = 0; notices.length = 0; pendingRequests.length = 0;
  state.currentGroupId = "A"; loadedGroupId = "A";
  state.currentGroup = {pause_reason:"none", paused:false};
  state.runs = []; runsStatus.set("A", "loading"); runsInFlight = null;
  const bad = loadRuns();
  const pressBad = handleSmartStopOrRelay();
  pendingRequests[0].resolve({});             // malformed non-array payload
  assert.equal(await bad, false, "non-array response must not report success");
  await pressBad;
  assert.equal(runsStatus.get("A"), "error", "malformed response must enter error, not ready");
  assert.deepEqual(actions, [], "malformed response must not be treated as empty/idle");
  assert.equal(notices.length, 1, "one malformed-response toast");
  assert.ok(notices[0][0].includes("异常"), notices[0][0]);
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    subprocess.run(["node", "-"], input=program, encoding="utf8", check=True, timeout=20)


def test_k4_stale_get_cannot_overwrite_sse_run_event():
    src = _app_js()
    run_handler = _section(src, '    es.addEventListener("run_updated", (e) => {', '    es.addEventListener("file_added"')
    load_block = _section(src, "  function loadRuns() {", "  // ── Natural conversation")
    smart_handler = _section(src, "  const handleSmartStopOrRelay = async () => {", "  const saveShortcuts = () => {")
    program = r"""
const assert = require("node:assert/strict");
const nodes = {};
const $ = id => nodes[id] ??= {hidden:true, disabled:false, textContent:"",
  classList:{contains:(c)=>c==="active" && id==="view-runs"}};
$("workList").hidden = true;
let callbacks = {};
const es = {addEventListener:(name, cb) => { callbacks[name] = cb; }};
const state = {currentGroupId:"A", currentGroup:{pause_reason:"none", paused:false}, runs:[]};
let pendingGroupId = null, loadedGroupId = "A";
let groupSelectSeq = 0;
const locks = new Set();
let runsSeq = 0;
const runsStatus = new Map();
const runEventGen = new Map();
let runsInFlight = null;
const actions = [], notices = [], renders = [];
const pendingRequests = [];
const api = (url) => new Promise((resolve, reject) => pendingRequests.push({url, resolve, reject}));
const groupAction = (path, body) => actions.push([path, body]);
const showToast = (...a) => notices.push(a);
const renderWork = () => renders.push("work");
const renderRuns = () => renders.push("runs");
const removeDraft = () => {};
const stopping = new Set();
const TERMINAL_RUN_STATUSES = new Set(["succeeded","failed","timeout","cancelled"]);
function registerHandlers() {
""" + run_handler + r"""
}
""" + load_block + smart_handler + r"""
registerHandlers();
(async () => {
  // K4 arrives after a group switch with the run list unknown; its GET (seq 1) is in flight.
  state.runs = [];
  runsStatus.set("A", "loading");
  const oldGet = loadRuns();
  const press = handleSmartStopOrRelay();   // waiting on the old GET
  assert.equal(pendingRequests.length, 1);

  // A live SSE running event arrives while the old GET is still pending. It must bump the
  // generation and start a fresh calibration GET instead of reusing the stale in-flight one.
  callbacks.run_updated({data: JSON.stringify({id:"r1", group_id:"A", member_id:"agy", status:"running"})});
  assert.equal(state.runs.length, 1);
  assert.equal(state.runs[0].status, "running");
  assert.equal(pendingRequests.length, 2, "live event must trigger a fresh runs query");
  assert.deepEqual(actions, [], "no action yet while calibration pending");

  // The OLD GET now answers with an empty array (stale snapshot). It must NOT overwrite the
  // SSE-merged running task, nor make K4 mistake the group for idle/paused.
  pendingRequests[0].resolve([]);
  await Promise.resolve(); await Promise.resolve(); await Promise.resolve();
  assert.equal(state.runs.length, 1, "stale old GET must not overwrite SSE merged run");
  assert.equal(state.runs[0].status, "running");
  assert.notEqual(runsStatus.get("A"), "ready", "stale old GET must not mark ready");
  assert.deepEqual(actions, [], "stale old GET must not trigger PATCH paused");

  // The fresh calibration GET returns the authoritative running list -> K4 cancels.
  pendingRequests[1].resolve([{id:"r1", group_id:"A", member_id:"agy", status:"running"}]);
  assert.equal(await oldGet, true, "old waiter joins fresh calibration and sees success");
  await press;
  assert.equal(runsStatus.get("A"), "ready");
  assert.deepEqual(actions, [["/cancel-active", undefined]], "K4 must cancel once fresh state is ready");
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    subprocess.run(["node", "-"], input=program, encoding="utf8", check=True, timeout=20)


def test_k4_a_b_a_switch_discards_pending_press():
    src = _app_js()
    load_block = _section(src, "  function loadRuns() {", "  // ── Natural conversation")
    smart_handler = _section(src, "  const handleSmartStopOrRelay = async () => {", "  const saveShortcuts = () => {")
    program = r"""
const assert = require("node:assert/strict");
const state = {currentGroupId:"A", currentGroup:{pause_reason:"none", paused:false}, runs:[]};
let pendingGroupId = null, loadedGroupId = "A";
let groupSelectSeq = 0;
const locks = new Set();
let runsSeq = 0;
const runsStatus = new Map();
const runEventGen = new Map();
let runsInFlight = null;
const actions = [], notices = [], renders = [];
const pendingRequests = [];
const api = (url) => new Promise((resolve, reject) => pendingRequests.push({url, resolve, reject}));
const groupAction = (path, body) => actions.push([path, body]);
const showToast = (...a) => notices.push(a);
const renderWork = () => renders.push("work");
const renderRuns = () => renders.push("runs");
""" + load_block + smart_handler + r"""
function switchCommit(groupId) {
  // Mirrors selectGroup commit for a hot switch: new switch generation + invalidated runs load.
  groupSelectSeq++;
  pendingGroupId = null;
  runsSeq++;
  runsInFlight = null;
  state.currentGroupId = groupId;
  loadedGroupId = groupId;
  state.currentGroup = {pause_reason:"none", paused:false};
  state.runs = [];
  runsStatus.set(groupId, "loading");
  return loadRuns();
}
(async () => {
  for (const scenario of ["idle", "new-running"]) {
    actions.length = 0; notices.length = 0; pendingRequests.length = 0;
    runsSeq = 0; runsInFlight = null;
    runsStatus.clear(); runEventGen.clear();
    groupSelectSeq = 100;
    state.currentGroupId = "A"; loadedGroupId = "A";
    state.currentGroup = {pause_reason:"none", paused:false};
    state.runs = [];
    // First visit to A: runs unknown, GET pending, user presses K4.
    runsStatus.set("A", "loading");
    const oldA = loadRuns();                     // request[0]
    const stalePress = handleSmartStopOrRelay(); // awaits old A's GET
    assert.equal(pendingRequests.length, 1);
    // Switch A -> B, then B -> A while the press is still waiting.
    switchCommit("B");                           // request[1] (stays pending, discarded)
    const pA2 = switchCommit("A");               // request[2]
    // Old A request responds (payload irrelevant); must not silently transfer to new A.
    pendingRequests[0].resolve([]);
    // Resolve the NEW A snapshot: idle or with a fresh task.
    pendingRequests[2].resolve(
      scenario === "idle" ? [] : [{id:"rNew", member_id:"agy", status:"running"}]
    );
    await Promise.all([oldA, pA2]);
    await stalePress;
    assert.deepEqual(actions, [], scenario + ": old A press must not act after A→B→A");
    if (scenario === "new-running") {
      assert.equal(state.runs.length, 1);
      assert.equal(state.runs[0].id, "rNew");
      assert.equal(runsStatus.get("A"), "ready");
      // A fresh press on the new A still works and cancels the new task.
      await handleSmartStopOrRelay();
      assert.deepEqual(actions, [["/cancel-active", undefined]], "fresh press on new A cancels its task");
    } else {
      assert.equal(runsStatus.get("A"), "ready");
      assert.deepEqual(state.runs, []);
    }
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    subprocess.run(["node", "-"], input=program, encoding="utf8", check=True, timeout=20)


def test_k4_static_contract():
    root = Path(__file__).parents[1] / "web"
    src = (root / "app.js").read_text("utf8")
    assert "smartStopOrRelay" in src and "智能打断 / 接力（K4）" in src
    assert "handleSmartStopOrRelay" in src
    assert "const handleSmartStopOrRelay = async () => {" in src
    assert "const switchSeq = groupSelectSeq;" in src
    assert "state.currentGroupId !== id || groupSelectSeq !== switchSeq" in src
    assert 'groupAction("/cancel-active")' in src
    assert '"/continue-relay?add_hops=6"' in src
    assert "切群弹窗（可选，默认未绑定）" in src
    assert "K4（Ctrl+Alt+Shift+O）" in src and "智能打断 / 接力" in src
    assert 'if (!$("workList").hidden) loadRuns();' not in src, "runs sync must not depend on the work pane"
    select_body = _section(src, "  async function selectGroup(", "  async function loadFiles(")
    assert 'if ($("view-runs").classList.contains("active")) loadRuns();' not in select_body
    assert 'if (!Array.isArray(rows)) throw new Error("任务列表响应异常");' in src
    assert "if (runsInFlight && runsInFlight.groupId === groupId && runsInFlight.version === version) return runsInFlight.promise;" in src
    assert "runEventGen.set(state.currentGroupId, (runEventGen.get(state.currentGroupId) || 0) + 1);" in src
    assert "shortcutMigrationNotice" in src
