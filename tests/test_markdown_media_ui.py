"""Markdown media/link rendering + local reveal helpers (Node harness, no browser)."""
from __future__ import annotations

import subprocess
from pathlib import Path


def test_markdown_media_and_reveal():
    src = (Path(__file__).parents[1] / "web/app.js").read_text("utf8")

    def section(start, end):
        pos = src.index(start)
        return src[pos:src.index(end, pos)]

    program = r"""
const assert = require("node:assert/strict");
""" + next(l for l in src.splitlines() if l.strip().startswith("const esc =")).strip() + "\n" + section("  // Convert a file:/// URI", "  function normalizeTrace") + r"""
const notices = [];
let apiCalls = [];
let apiImpl = async () => ({ok: true});
const api = async (url, opts = {}) => { apiCalls.push([url, opts]); return apiImpl(url, opts); };
const showToast = (...a) => notices.push(a);

(async () => {
  // 1) http(s) / same-origin / file:/// images render as bounded <img>, never with inline handlers.
  let html = renderMarkdown("![龙娘](https://example.com/a.png?)");
  assert.ok(html.includes('<img class="md-img"'), html);
  assert.ok(html.includes('src="https://example.com/a.png?"'), html);
  assert.ok(html.includes('loading="lazy"') && html.includes('referrerpolicy="no-referrer"'), html);
  assert.ok(!/onerror=/i.test(html), html);

  html = renderMarkdown("![头像](/avatars/deepseek-delighted.png) ![x](/api/avatars/a.png)");
  assert.equal((html.match(/<img class="md-img"/g) || []).length, 2, html);

  // Same-origin traversal (raw or percent-encoded "..") is rejected, query strings are fine.
  for (const bad of [
    "![x](/api/../secret.png)",
    "[x](/avatars/../../etc/passwd)",
    "![x](/api/%2e%2e/secret.png)",
    "[x](/api/files/%2E%2E/%2e%2e/x)",
  ]) {
    const out = renderMarkdown(bad);
    assert.ok(!out.includes("<img") && !out.includes('class="md-link"'), bad + " => " + out);
  }
  html = renderMarkdown("[q](/api/groups?x=..&y=1)");
  assert.ok(html.includes('href="/api/groups?x=..&amp;y=1"'), html);

  // file:/// image → /api/local/media?path=<encoded>; fragment ignored for media.
  const winPath = "C:/Users/Administrator/.gemini/antigravity-cli/brain/abc/codex_dragon.jpg";
  html = renderMarkdown("![白龙娘](file:///" + winPath + ")");
  const mediaUrl = "/api/local/media?path=" + encodeURIComponent(winPath);
  assert.ok(html.includes(`src="${mediaUrl}"`), html);
  assert.ok(html.includes(`data-md-img="${mediaUrl}"`), html);
  assert.ok(!html.includes("file:///"), html);

  // Percent-encoded file URI (Chinese + space) decodes once, then re-encodes for the query.
  html = renderMarkdown("![图](file:///F:/dev/%E4%B8%AD%E6%96%87/a%20b.png)");
  const decoded = "F:/dev/中文/a b.png";
  assert.ok(html.includes(`src="/api/local/media?path=${encodeURIComponent(decoded)}"`), html);

  // 2) http(s) links open in a new tab with noopener; same-origin link stays same-tab.
  html = renderMarkdown("[文档](https://example.com/docs?a=1&b=2)");
  assert.ok(html.includes('href="https://example.com/docs?a=1&amp;b=2"'), html);
  assert.ok(html.includes('target="_blank" rel="noopener noreferrer"'), html);
  html = renderMarkdown("[头像](/avatars/x.png)");
  assert.ok(html.includes('href="/avatars/x.png"') && !html.includes("target="), html);

  // 3) file:/// links become capsules with line badge + reveal button; never an <a href="file:...">.
  html = renderMarkdown("[app.js](file:///F:/dev/agent-group/web/app.js#L314-L328)");
  assert.ok(html.includes('class="md-file-main"'), html);
  // Primary click opens the file via /api/local/open; the secondary button reveals it.
  assert.equal((html.match(/data-open-path="F:\/dev\/agent-group\/web\/app\.js"/g) || []).length, 1, html);
  assert.equal((html.match(/data-reveal-path="F:\/dev\/agent-group\/web\/app\.js"/g) || []).length, 1, html);
  assert.ok(html.includes("📂 打开文件夹"), html);
  assert.ok(html.includes("#L314-L328"), html);
  assert.ok(!/href="file:/i.test(html), html);
  assert.ok(!/href="file:/i.test(renderMarkdown("[a](file:///F:/x.png)")), html);
  // odd fragment is dropped from the badge
  html = renderMarkdown("[a](file:///F:/dev/x.js#evil)");
  assert.ok(html.includes('data-open-path="F:/dev/x.js"'), html);
  assert.ok(html.includes('data-reveal-path="F:/dev/x.js"'), html);
  assert.ok(!html.includes("evil"), html);

  // 4) XSS / scheme rejection: nothing executable may survive as an attribute or tag.
  const vectors = [
    "![x](javascript:alert(1))",
    "[x](javascript:alert(1))",
    "[x](JAVASCRIPT:alert(1))",
    "[x](data:text/html,<script>alert(1)</script>)",
    "[x](vbscript:msgbox(1))",
    "[x](//evil.com/x)",
    "[x](https://a.com/x\" onerror=\"alert(1))",
    "[x](file:///F:/dev/a.js\" onclick=\"alert(1))",
    "![<img src=x onerror=alert(1)>](https://e.com/x.png)",
    "[<img src=x onerror=alert(1)>](https://e.com/)",
    "[x](file:///F:/a<b>.png)",
  ];
  for (const v of vectors) {
    const out = renderMarkdown(v);
    // Inspect only real emitted tags, with quoted alt/title text blanked out.
    const tags = out.replace(/(?:alt|title)="[^"]*"/g, "x").match(/<[^>]*>/g) || [];
    assert.ok(!/<script/i.test(out), v + " => " + out);
    for (const tag of tags) {
      assert.ok(!/\son(?:error|click|load|mouseover)\s*=/i.test(tag), v + " tag " + tag);
    }
    assert.ok(!/href="\s*(?:javascript|data|vbscript):/i.test(out), v + " => " + out);
    assert.ok(!/src="\s*(?:javascript|data|vbscript):/i.test(out), v + " => " + out);
    assert.ok(!/href="\/\//i.test(out) && !/src="\/\//i.test(out), v + " => " + out);
  }
  // ipv6-ish / control-char URLs are rejected too
  assert.ok(!renderMarkdown("[x](java\nscript:alert(1))").includes("<a "));

  // 5) Non-image file inside image syntax degrades to a capsule, never a broken "!" prefix.
  html = renderMarkdown("![notes](file:///F:/dev/notes.txt)");
  assert.ok(html.includes('class="md-file-main"'), html);
  assert.ok(!html.includes("![notes]"), html);
  // Relative / unsupported scheme images stay inert text.
  html = renderMarkdown("![x](relative/path.png)");
  assert.ok(!html.includes("<img"), html);

  // 6) Code fences / inline code protect markdown syntax and placeholders are collision-safe.
  const fenced = "```md\n![x](https://evil/x.png) [a](file:///F:/x.txt)\n```\n[ok](https://ok.com)";
  html = renderMarkdown(fenced);
  assert.equal((html.match(/<img/g) || []).length, 0, html);
  assert.equal((html.match(/class="md-file"/g) || []).length, 0, html);
  assert.ok(html.includes('<a class="md-link" href="https://ok.com"'), html);
  assert.ok(html.includes("[a](file:///F:/x.txt)"), html);
  html = renderMarkdown("`[a](file:///F:/x)` and `![i](https://e/i.png)`");
  assert.ok(!html.includes("md-file") && !html.includes("<img"), html);
  // Client-supplied NUL sentinel cannot inject a token.
  html = renderMarkdown("hello \u0000CODE0\u0000 ![x](https://e/x.png)");
  assert.ok(!html.includes("\u0000"), html);
  assert.ok(html.includes("hello CODE0"), html);
  assert.ok(html.includes('src="https://e/x.png"'), html);

  // 7) Bold/mention/newline run after link extraction: URLs are never mangled.
  html = renderMarkdown("**粗体** @agy [见 @bob](https://e.com/@bob)\n第二行");
  assert.ok(html.includes("<strong>粗体</strong>"), html);
  assert.ok(html.includes('<span class="mention-hl">@agy</span>'), html);
  assert.ok(html.includes('href="https://e.com/@bob"'), html);
  assert.ok(!/href="[^"]*mention-hl/.test(html), html);
  assert.ok(html.includes("<br>第二行"), html);

  // 8) revealLocal posts the agreed payload shapes and reports via toast.
  apiCalls = []; notices.length = 0;
  await revealLocal({path: "F:/dev/agent-group/web/app.js"});
  assert.equal(apiCalls.at(-1)[0], "/api/local/reveal");
  assert.equal(apiCalls.at(-1)[1].method, "POST");
  assert.deepEqual(JSON.parse(apiCalls.at(-1)[1].body), {path: "F:/dev/agent-group/web/app.js"});
  assert.ok(notices.at(-1)[0].includes("已打开所在文件夹"));
  await revealLocal({att_id: "att-9"});
  assert.deepEqual(JSON.parse(apiCalls.at(-1)[1].body), {att_id: "att-9"});
  // openLocal targets /api/local/open for the primary file-capsule click.
  notices.length = 0;
  await openLocal({path: "F:/dev/agent-group/web/app.js"});
  assert.equal(apiCalls.at(-1)[0], "/api/local/open");
  assert.equal(apiCalls.at(-1)[1].method, "POST");
  assert.deepEqual(JSON.parse(apiCalls.at(-1)[1].body), {path: "F:/dev/agent-group/web/app.js"});
  assert.ok(notices.at(-1)[0].includes("已打开文件"));
  apiImpl = async () => { throw new Error("该类型仅支持定位文件，不允许直接打开"); };
  notices.length = 0;
  await openLocal({path: "F:/dev/malware.exe"});
  assert.ok(notices.at(-1)[0].includes("打开失败") && notices.at(-1)[0].includes("仅支持定位文件"));
  apiImpl = async () => { throw new Error("denied"); };
  notices.length = 0;
  await revealLocal({path: "F:/secret.txt"});
  assert.ok(notices.at(-1)[0].includes("打开失败") && notices.at(-1)[0].includes("denied"));
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    subprocess.run(["node", "-"], input=program, encoding="utf8", check=True, timeout=20)


def test_attachment_cards_have_folder_button():
    src = (Path(__file__).parents[1] / "web/app.js").read_text("utf8")

    def section(start, end):
        pos = src.index(start)
        return src[pos:src.index(end, pos)]

    program = r"""
const assert = require("node:assert/strict");
""" + section("  const esc =", "  async function api") + r"""
const fmtSize = () => "1 KB";
""" + section("  function renderAttachmentsHtml", "  function dividerHtml") + r"""
const html = renderAttachmentsHtml([
  { id: "att-1", original_name: "报告.pdf", source_type: "local_ref", size_bytes: 10, parse_status: "done", mime_type: "application/pdf" },
  { id: "att-2", original_name: "龙娘.png", source_type: "upload", size_bytes: 10, parse_status: "done", mime_type: "image/png", thumb_path: "t.png" },
]);
assert.ok(html.includes('data-reveal-att="att-1"'), html);
assert.ok(html.includes("📂"), html);
assert.ok(html.includes('src="/api/files/att-2/thumb"'), html);
assert.ok(!html.includes("onerror="), html);
"""
    subprocess.run(["node", "-"], input=program, encoding="utf8", check=True, timeout=15)
