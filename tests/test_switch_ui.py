from pathlib import Path
import subprocess

import pytest
from fastapi.testclient import TestClient

from agent_group.api import create_app
from agent_group.config import AppSettings


def test_web_revalidation(tmp_path):
    web = tmp_path / "web"
    web.mkdir()
    for name in ("index.html", "app.js", "styles.css"):
        (web / name).write_text("sample")
    client = TestClient(create_app(AppSettings(data_dir=tmp_path / "data", web_dir=web)))
    for url in ("/", "/app.js", "/styles.css"):
        response = client.get(url)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-cache"
        cached = client.get(url, headers={"If-None-Match": response.headers["etag"]})
        assert cached.status_code == 304
        assert cached.headers["cache-control"] == "no-cache"


@pytest.mark.parametrize("scenario", ["switch", "upload", "modal", "rollback", "history", "pending", "hint", "hint_switch", "partial", "hint_partial", "publish"])
def test_switch_runtime(scenario):
    src = (Path(__file__).parents[1] / "web/app.js").read_text("utf8")
    def section(start, end):
        pos = src.index(start)
        return src[pos:src.index(end, pos)]

    program = r"""
const assert = require("node:assert/strict");
const timers=new Map();
const setTimeout=(fn,ms)=>{
  if(ms!==12000) return global.setTimeout(fn,ms);
  timers.set(fn,ms); return fn;
};
const clearTimeout=id=>timers.delete(id) || global.clearTimeout(id);
const document = {}, nodes = {}, waits = {}, events = {};
const window = {innerHeight:900};
const notices=[], showToast=(...args)=>notices.push(args), hasAnyMention=()=>false, renderDecisionBanner=()=>{},
 removeDraftsForMember=()=>{},scheduleGroupRefresh=()=>{};
let filesSeq=0,runsSeq=0;
const es={addEventListener:(name,cb)=>events[name]=cb};
let loadedGroupId = "A", pendingGroupId = null, groupSelectSeq = 0, chat = true;
const state = {currentGroupId:"A",currentGroup:{id:"A"},groups:["A","B","C"].map(id=>({id})),
  pendingAttachments:[1],replyTo:1,composerDrafts:new Map([["C",{text:"one\ntwo",pendingAttachments:[],replyTo:null}]])};
const $ = id => nodes[id] ??= {hidden:true,classList:{contains:()=>id==="view-chat" && chat},focus(){document.activeElement=this},
  setSelectionRange(a,b){this.range=[a,b]}};
const input = $("composerInput");
input.value = "draft";
input.style={}; input.scrollHeight=110;
const scrolls=[];
const renderPinnedStrip=()=>{}, appendMessageRow=i=>scrolls.push(i), replaceMessageRow=()=>{};

const renderMessages=follow=>{scrolls.push(follow);$("chatBody").scrollTop=0};
const noop=()=>{}, renderPendingFiles=noop,renderReplyBar=noop,refreshAutoHint=noop,setAutoHint=noop,loadRuns=noop,
 noteAutoPending=noop,sendTypingPing=noop,autoHintTimer=null,lastAutoSendAt=0,lastTypingPingAt=0,
 renderCabinet=noop,renderRuns=noop,renderGroupList=noop,renderGroupHeader=noop,renderMembers=noop,
 renderDrafts=noop,updateTypingBar=noop,switchView=noop,cancelShortcutRecording=noop,
 renderGroupPicker=noop,pickerState={};
let posts=0;
const api = url => new Promise((resolve,reject)=>{if(url.endsWith("/messages")) posts++; waits[url]={resolve,reject}});
function finish(id) {
  for(const suffix of ["","/members","/messages?limit=200"]) waits["/api/groups/"+id+suffix].resolve(suffix ? [] : {id});
}
""" + section("  let searchSeq", "  async function loadFiles") + section(
        "  function openGroupPicker", "  function closeGroupPicker"
    ) + section("  function reportSwitchFailure", "  function buildGroupedModel") + section(
        '    $("runInGroupSearchBtn").onclick', '    $("pinnedText").onclick'
    ) + section("  async function uploadFiles", "  function showUnmentionedHint") + section(
        "  function showUnmentionedHint", "  // ── Secondary Views"
    ) + section("  function isChatNearBottom", "  function hasAnyMention") + section(
        '    es.addEventListener("message",', '    es.addEventListener("message_updated",'
    ) + "const scenario='" + scenario + "';" + r"""
const timer=setTimeout(()=>process.exit(1),3000);
(async()=>{
  $("inGroupSearchStrip").hidden=false;
  async function go(id){const job=selectGroup(id);finish(id);await job}
  if(["partial","hint_partial","publish"].includes(scenario)){
    state.currentGroup.trigger_mode="mention";
    state.unmentionedHintData={groupId:"A",messageId:7,content:"test"};
    const hint=scenario==="hint_partial";
    const sending=hint ? sendToAllFromHint() : sendMessage();
    if (!hint) input.value="next";
    const issue=scenario==="publish" ? {publish_error:"message_publish_failed"} :
      {dispatch_error:"dispatch_incomplete",dispatched_runs:[{id:"one"}]};
    waits["/api/groups/A/messages"].resolve({message:{id:17},...issue});
    await sending;
    assert.equal(posts,1);
    assert.equal(input.value,hint ? "draft" : "next");
    assert.equal(state.pendingAttachments.length,hint ? 1 : 0);
    assert.equal(state.replyTo,hint ? 1 : null);
    assert.equal($("unmentionedHint").hidden,scenario!=="publish");
    assert.equal(notices.length,1);
    assert.match(notices[0][0],/消息 #17 已保存/);
    assert.ok(notices[0][0].includes(scenario==="publish" ? "广播失败" : "已创建 1 个任务"));
    return;
  }
  if(scenario==="hint" || scenario==="hint_switch"){
    showUnmentionedHint("A",7,"test");
    assert.equal(timers.size,1);
    const sending=sendToAllFromHint();
    assert.equal(timers.size,0);
    assert.equal($("unmentionedHint").hidden,false);
    if(scenario==="hint_switch"){
      state.currentGroupId="B";
      showUnmentionedHint("B",8,"new");
      const info=state.unmentionedHintData, timerB=state.unmentionedHintTimer;
      waits["/api/groups/A/messages"].reject(Error("offline"));
      await sending;
      assert.equal(state.unmentionedHintData,info);
      assert.equal(state.unmentionedHintTimer,timerB);
      assert.equal(timers.size,1);
      assert.ok(timers.has(timerB));
      timerB();
      assert.equal(state.unmentionedHintData,null);
      return;
    }
    assert.equal($("sendToAllBtn").disabled,true);
    waits["/api/groups/A/messages"].reject(Error("offline"));
    await sending;
    assert.equal($("sendToAllBtn").disabled,false);
    assert.equal(timers.size,1);
    assert.equal($("unmentionedHint").hidden,false);
    assert.deepEqual(notices,[["发送失败：offline","error"]]);
    return;
  }
  if(scenario==="modal"){
    $("modalBackdrop").hidden=false;
    openGroupPicker(); cycleGroup(1); cycleGroup(-1);
    assert.equal(pendingGroupId,null);
    assert.equal($("modalBackdrop").hidden,false);
    assert.equal(pickerState.open,undefined);
    return;
  }
  if(scenario==="upload"){
    const job=uploadFiles(["first","second"]);
    await go("B");
    waits["/api/groups/A/files"].resolve({id:2});
    await new Promise(setImmediate);
    assert.ok(!waits["/api/groups/B/files"]);
    waits["/api/groups/A/files"].resolve({id:3});
    await job;
    assert.deepEqual(state.pendingAttachments,[]);
    await go("A");
    assert.deepEqual(state.pendingAttachments,[1,{id:2},{id:3}]);
    assert.equal(state.replyTo,1);
    return;
  }
  if(scenario==="rollback" || scenario==="pending"){
    state.pendingAttachments=[{id:8}]; state.replyTo={id:9};
    const sending=sendMessage();
    input.value="next";
    const switching=selectGroup("B");
    if(scenario==="rollback"){finish("B");await switching}
    waits["/api/groups/A/messages"].reject(Error("offline"));
    await sending;
    if(scenario==="pending"){finish("B");await switching}
    assert.equal(input.value,""); assert.deepEqual(state.pendingAttachments,[]);
    assert.equal(state.replyTo,null);
    await go("A");
    assert.equal(input.value,"draft\nnext");
    assert.deepEqual(state.pendingAttachments,[{id:8}]); assert.equal(state.replyTo.id,9);
    return;
  }
  if(scenario==="history"){
    const body=Object.assign($("chatBody"),{scrollHeight:1000,scrollTop:110,clientHeight:400});
    state.messages=[];
    const emit=(id,sender_type="agent")=>events.message({data:JSON.stringify({id,group_id:"A",sender_type,sender_id:"user"})});
    emit(1);emit(1);
    assert.equal(body.scrollTop,110);assert.equal($("newMessagesBtn").hidden,false);
    body.scrollTop=560;emit(2);assert.equal(body.scrollTop,1000);body.scrollTop=10;emit(3,"human");
    assert.deepEqual(scrolls,[0,1,2]);
    assert.equal(body.scrollTop,1000);assert.equal($("newMessagesBtn").hidden,true);
    return;
  }
  $("inGroupSearchInput").value="q";
  const search=$("runInGroupSearchBtn").onclick();
  cycleGroup(1);
  assert.equal(state.currentGroupId,"A");
  assert.equal(input.readOnly,true);
  assert.equal($("inGroupSearchStrip").hidden,true);
  cycleGroup(-1);
  finish("B");
  await new Promise(setImmediate);
  assert.equal(state.replyTo,1);
  assert.deepEqual(state.pendingAttachments,[1]);
  const failure=selectGroup("B");
  waits["/api/groups/B"].reject(Error("offline"));
  await assert.rejects(failure,/offline/);
  assert.equal(input.readOnly,false);
  assert.equal(document.activeElement,input);
  assert.equal(input.value,"draft");
  cycleGroup(1); cycleGroup(1);
  finish("C"); await new Promise(setImmediate);
  finish("B"); await new Promise(setImmediate);
  assert.equal(state.currentGroupId,"C");
  assert.deepEqual(input.range,[7,7]);
  assert.equal(state.composerDrafts.get("A").text,"draft");
  $("inGroupSearchStrip").hidden=false;
  waits["/api/groups/A/search?q=q"].resolve([]);
  await search;
  assert.equal($("searchResultsDrawer").hidden,true);
  for(const id of ["inGroupSearchStrip","modalBackdrop","groupPickerModal"]){
    document.activeElement=null; $(id).hidden=false;
    await selectGroup("C"); assert.equal(document.activeElement,null); $(id).hidden=true;
  }
  chat=false; await selectGroup("C"); assert.equal(document.activeElement,null);
  openGroupPicker(); assert.equal(pickerState.active,2);

})().finally(()=>clearTimeout(timer)).catch(e=>{console.error(e);process.exitCode=1});
"""
    subprocess.run(["node", "-"], input=program, encoding="utf8", check=True, timeout=10)
