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

// Null default survives JSON round-trip (not turned into {}).
storeMap[ "agent_group_shortcuts_v1" ] = JSON.stringify(cloneDefaultShortcuts());
loaded = loadShortcuts();
assert.equal(loaded.openPicker, null);
"""
    subprocess.run(["node", "-"], input=program, encoding="utf8", check=True, timeout=20)


def test_k4_smart_dispatch_priority_and_guards():
    src = _app_js()
    block = _section(src, "  const handleSmartStopOrRelay = () => {", "  const saveShortcuts = () => {")
    program = r"""
const assert = require("node:assert/strict");
let actions = [], notices = [];
let pendingGroupId = null, loadedGroupId = "A";
const locks = new Set();
const state = {currentGroupId:"A", currentGroup:{pause_reason:"none", paused:false}, runs:[]};
const groupAction = (path, body) => actions.push([path, body]);
const showToast = (...a) => notices.push(a);
""" + block + r"""
function reset() {
  actions = []; notices = []; locks.clear(); pendingGroupId = null; loadedGroupId = "A";
  state.currentGroupId = "A";
  state.currentGroup = {pause_reason:"none", paused:false};
  state.runs = [];
}
// 1) Active/queued runs -> cancel this round (even when pause_reason is none).
reset();
state.runs = [{status:"running"}];
handleSmartStopOrRelay();
assert.deepEqual(actions, [["/cancel-active", undefined]]);
assert.equal(notices.length, 0);

reset();
state.currentGroup.pause_reason = "manual";
state.runs = [{status:"queued"}, {status:"running"}];
handleSmartStopOrRelay();
assert.deepEqual(actions, [["/cancel-active", undefined]]);

// 2) No active runs + hop_limit -> continue relay (+6).
reset();
state.currentGroup = {pause_reason:"hop_limit", paused:true};
handleSmartStopOrRelay();
assert.deepEqual(actions, [["/continue-relay?add_hops=6", undefined]]);

// 3) none/manual -> toggle pause relay with the opposite paused flag.
reset();
state.currentGroup = {pause_reason:"none", paused:false};
handleSmartStopOrRelay();
assert.deepEqual(actions, [["", {paused:true}]]);
reset();
state.currentGroup = {pause_reason:"manual", paused:true};
handleSmartStopOrRelay();
assert.deepEqual(actions, [["", {paused:false}]]);

// 4) waiting_user / goal_paused -> toast only, never mutate group state.
for (const reason of ["waiting_user", "goal_paused"]) {
  reset();
  state.currentGroup = {pause_reason:reason, paused:true};
  handleSmartStopOrRelay();
  assert.deepEqual(actions, [], reason + " must not call groupAction");
  assert.equal(notices.length, 1);
  assert.ok(notices[0][0].includes(reason), notices[0][0]);
  assert.ok(notices[0][0].includes("无需"), notices[0][0]);
}

// 5) Guards: locked group / loading switch / no group -> completely silent no-op.
reset();
state.runs = [{status:"running"}];
locks.add("A");
handleSmartStopOrRelay();
assert.deepEqual(actions, []); assert.equal(notices.length, 0);
reset();
state.runs = [{status:"running"}];
pendingGroupId = "B";
handleSmartStopOrRelay();
assert.deepEqual(actions, []); assert.equal(notices.length, 0);
reset();
loadedGroupId = "B";
state.runs = [{status:"running"}];
handleSmartStopOrRelay();
assert.deepEqual(actions, []); assert.equal(notices.length, 0);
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


def test_k4_static_contract():
    root = Path(__file__).parents[1] / "web"
    src = (root / "app.js").read_text("utf8")
    assert "smartStopOrRelay" in src and "智能打断 / 接力（K4）" in src
    assert "handleSmartStopOrRelay" in src
    assert 'groupAction("/cancel-active")' in src
    assert '"/continue-relay?add_hops=6"' in src
    assert "切群弹窗（可选，默认未绑定）" in src
    assert "K4（Ctrl+Alt+Shift+O）" in src and "智能打断 / 接力" in src
