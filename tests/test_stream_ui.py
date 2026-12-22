"""Offline Edge smoke: load the real UI with mocked REST and EventSource."""
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest


PROBE = r"""
(async () => {
  const errors = [], checks = [];
  console.error = (...args) => errors.push(args.join(" "));
  window.onerror = message => errors.push(message);
  window.onunhandledrejection = e => errors.push(String(e.reason));
  const assert = (ok, label) => { if (!ok) throw Error(label); };
  const tick = () => new Promise(resolve => setTimeout(resolve, 10));
  // Headless dump-dom may keep rAF paused; map it to setTimeout so render scheduling is observable.
  window.requestAnimationFrame = cb => setTimeout(() => cb(performance.now()), 1);
  const events = {}, pages = [];
  window.EventSource = class {
    close() {}
    addEventListener(name, cb) { events[name] = cb; }
  };
  const emit = (type, msg) => events[type]({data: JSON.stringify(msg)});
  const msg = (id, content = "text"+id) => ({
    id, content, group_id:"A", sender_id:"x", sender_type:"agent",
    created_at:new Date(1700000000000 + id*1000).toISOString(), attachments:[],
  });
  const avatar = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==";
  let release, pause = false, resume;
  api = async url => {
    const id = url.split("/")[3];
    if (url === "/api/groups") return state.groups;
    if (url.endsWith("/members")) return [{id:"x",display_name:"X",avatar_url:avatar}];
    if (url.includes("after_id=")) {
      const cursor = +new URL(url,"http://test").searchParams.get("after_id");
      pages.push(cursor);
      if (pages.length === 1) await new Promise(resolve => resume = resolve);
      return Array.from({length:pages.length===1 ? 200 : 1}, (_,i)=>msg(cursor+i+1));
    }
    if (url.includes("/messages")) {
      if (pause && id==="A") await new Promise(resolve=>release=resolve);
      return id==="A" ? [msg(1)] : [];
    }
    return {id,name:id};
  };
  try {
    state.groups=["A","B","C"].map(id=>({id,name:id}));
    bindUI();
    await selectGroup("A");
    connectSSE();
    events.connected();
    assert(!pages.length,"initial replay");
    const first=$("msg-1"), img=first.querySelector("img");
    await tick();
    assert(img && img.naturalWidth===1,"avatar load");
    let reloads=0;
    img.onload=()=>reloads++;
    const sel=getSelection();
    sel.selectAllChildren(first.querySelector(".bubble"));
    const selected=sel.toString();
    emit("message_updated",msg(2,"early"));
    emit("message",msg(2));
    emit("message",msg(2));
    assert($("msg-2").textContent.includes("early"),"early edit");
    const second=$("msg-2");
    emit("message_updated",msg(2,"edited"));
    await tick();
    assert(second!==$("msg-2") && $("msg-2").textContent.includes("edited"),"replace");
    assert(selected.includes("text1") && sel.toString()===selected,"selection");
    assert(img===$("msg-1").querySelector("img") && !reloads,"avatar identity");
    assert(document.querySelectorAll("[data-msg-id]").length===2,"dedup");
    let clicks=0;
    openMemberProfile=id=>{if(id==="x") clicks++};
    img.click();
    assert(clicks===1,"delegated profile");
    const det=document.createElement("details");
    det.dataset.traceMsgId="2";
    $("msg-2").append(det);
    det.open=true;
    det.dispatchEvent(new Event("toggle"));
    assert(state.openMsgTraces.has(2),"capture toggle");
    checks.push("DOM");
    connectSSE();
    state.sse.onerror();
    events.connected();
    assert(pages.length===1 && pages[0]===2,"first connection gap not replayed");
    emit("message",msg(205));
    const body=$("chatBody");
    body.scrollTop=0;
    emit("message",msg(8,"concurrent"));
    resume();
    await tick();
    assert(pages.join(",")==="2,202","pagination "+pages);
    assert(state.messages.length===204 && state.messages[7].content==="concurrent","gap merge");
    assert(state.messages.every((m,i,a)=>!i || m.id>a[i-1].id),"order");
    body.scrollTop=100;
    events.connected();
    await tick();
    assert(pages[2]===205 && body.scrollTop===100,"replay scroll");
    checks.push("replay");
    await selectGroup("B");
    pause=true;
    const input=$("composerInput");
    const observer=new MutationObserver(()=>{});
    observer.observe(input,{attributes:true,attributeFilter:["readonly"]});
    const switching=selectGroup("A");
    assert(!pendingGroupId && loadedGroupId==="A" && !observer.takeRecords().length,"hot synchronous");
    await switching;
    input.value="live draft";
    emit("message_updated",msg(1,"fresh"));
    emit("message",msg(207));
    release();
    await tick();
    assert(state.messages[0].content==="fresh" && state.messages.at(-1).id===207,"epoch");
    assert(input.value==="live draft","draft");
    pause=false;
    for(const id of ["B","A","B","A"]) {
      await selectGroup(id);
      assert(document.activeElement===input && !input.readOnly,"switch focus "+id);
    }
    emit("group_updated",{id:"B",name:"renamed"});
    assert(!snapshots.has("B"),"changed group eviction");
    const cold=selectGroup("C");
    emit("group_updated",{id:"C",name:"new name"});
    await cold;
    assert(document.title.endsWith("new name"),"stale group response");
    for(let i=0;i<9;i++) await selectGroup("group"+i);
    assert(snapshots.size===8 && !snapshots.has("A"),"cache limit");
    emit("group_deleted",{id:"group7"});
    assert(!snapshots.has("group7"),"eviction");
    checks.push("SWR");
    const cur = state.currentGroupId;
    const rid = "run-raf-test";
    emit("run_stream",{run_id:rid,group_id:cur,member_id:"x",phase:"思考中",draft_text:"",elapsed_ms:1});
    const nextFrame = () => new Promise(resolve => setTimeout(resolve, 30));
    await nextFrame();
    assert(state.drafts.has(rid),"draft state after raf");
    assert($("draftStream").querySelector(`[data-draft-run-id="${rid}"]`),"draft DOM after raf");
    emit("run_stream",{run_id:rid,group_id:cur,member_id:"x",phase:"完成",draft_text:"partial",elapsed_ms:2});
    await nextFrame();
    assert(state.drafts.has(rid) && $("draftStream").querySelector(`[data-draft-run-id="${rid}"]`),"non-done terminal phase kept");
    for(let i=0;i<100;i++) emit("run_stream",{run_id:rid,group_id:cur,member_id:"x",phase:"执行中",draft_text:"x".repeat(i+1),elapsed_ms:i+3});
    emit("run_stream",{run_id:rid,group_id:cur,member_id:"x",phase:"完成",draft_text:"",done:true,elapsed_ms:104});
    assert(!state.drafts.has(rid),"done removes state immediately");
    assert(!$("draftStream").querySelector(`[data-draft-run-id="${rid}"]`),"done removes DOM immediately");
    await nextFrame();
    assert(!$("draftStream").querySelector(`[data-draft-run-id="${rid}"]`),"no stale frame resurrection");
    checks.push("RAF");
    await tick();
  } catch(e) { errors.push(String(e.stack||e)); }
  document.body.textContent="PROBE "+checks.join(" ")+" errors="+JSON.stringify(errors)+" END";
})();
"""


def test_edge_stream(tmp_path):
    edge = shutil.which("msedge") or next((str(path) for key in ("ProgramFiles(x86)", "ProgramFiles")
        if (path := Path(os.environ.get(key, "")) / "Microsoft/Edge/Application/msedge.exe").is_file()), None)
    if not edge:
        pytest.skip("Edge not installed")
    web = Path(__file__).parents[1] / "web"
    html = (web / "index.html").read_text("utf8").replace("/favicon.ico", "data:,")
    html = html.replace("/styles.css", (web / "styles.css").as_uri()).replace("/app.js", "probe.js")
    js = (web / "app.js").read_text("utf8").replace("  init();", PROBE)
    (tmp_path / "probe.js").write_text(js, encoding="utf8")
    page = tmp_path / "probe.html"
    page.write_text(html, encoding="utf8")
    result = subprocess.run([
        edge, "--headless=new", "--disable-gpu", "--no-first-run", "--disable-background-networking",
        "--user-data-dir=" + str(tmp_path / "profile"), "--window-size=1100,900",
        "--virtual-time-budget=2000", "--dump-dom", page.as_uri(),
    ], capture_output=True, timeout=40, check=True)
    output = result.stdout.decode("utf8", errors="replace")
    match = re.search("PROBE (.*?) END", output, re.S)
    assert match, output[-400:]
    print(match.group(1))
    assert match.group(1) == "DOM replay SWR RAF errors=[]"
