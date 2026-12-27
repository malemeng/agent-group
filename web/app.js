/* Agent QQ 群前端（零构建原生 JS，SSE 实时推送） */
(() => {
  const state = {
    groups: [],
    currentGroupId: null,
    currentGroup: null,
    members: [],
    allMembers: [],
    owner: { display_name: "群主", avatar_text: "主", color: "#0099ff", avatar_url: null },
    builtinAvatars: [],
    builtinAvatarsLoaded: false,
    modalCleanup: null,
    messages: [],
    files: [],
    runs: [],
    modelCatalog: {},
    pendingAttachments: [], // {id, original_name, source_type}
    composerDrafts: new Map(), // group_id -> { text, pendingAttachments, replyTo }
    replyTo: null,
    pinnedList: [],
    pinnedIndex: 0,
    sse: null,
    contextMsg: null,
    drafts: new Map(), // run_id -> { run_id, group_id, member_id, phase, draft_text, trace, startedAt, cancelling }
    openDraftTraces: new Set(), // run_id toggled open in live draft trace panel
    openMsgTraces: new Set(), // msg_id toggled open in historical trace accordion
    draftTimerInterval: null,
    retryingRuns: new Map(), // run_id -> "pending" | "done"
    memberUpdatedTimer: null,
    unmentionedHintData: null, // { groupId, messageId, content }
    unmentionedHintTimer: null,
    decisionCollapsedGroups: new Set(), // group_id collapsed by user
    decisionLastSigByGroup: new Map(), // group_id -> signature to auto-expand on new decision
  };

  const EMOJIS = ["😄","😂","🤔","👍","👏","🎉","🔥","💡","✅","⚠️","❌","🐛","🚀","🍚","🐋","🐉","🐱","🌸","✨","👀","🥲","🫡","💪","📌","📎","🧠"];
  const ROUNDTABLE_DEFAULT_ORDER = ["agy", "dsh", "codex"];
  const HARNESS_OPTIONS = [
    { id: "agy", label: "agy (Antigravity)" },
    { id: "dsh", label: "dsh (DeepSeek Harness)" },
    { id: "codex", label: "codex (Codex CLI)" },
    { id: "qoder_cli", label: "Qoder CLI · 自动成员" },
    { id: "openai_compat", label: "openai_compat (OpenAI 兼容 API)" },
    { id: "mcp_live", label: "mcp_live (MCP 活会话)" },
  ];
  const AVATAR_COLORS = ["#0099ff", "#5b8cff", "#00b42a", "#f53f3f", "#ff7d00", "#8b5cf6", "#ec4899", "#0ea5e9", "#14b8a6", "#64748b"];
  const MEMBER_ID_RE = /^[a-z0-9_-]{1,32}$/;
  const RP_LABELS = { off: "严肃工程", light: "轻度 RP", rich: "丰富 RP" };
  const DEFAULT_GOAL_MAX_ROUNDS = 120;
  const MAX_GOAL_ROUNDS_CAP = 2000;
  const GOAL_EXTEND_STEP = 60;
  const ADMIN_MODE_LABELS = { proactive: "全程主动主持", light: "轻度主持" };
  const GOAL_STATUS_META = {
    running: { label: "推进中", cls: "running" },
    waiting_user: { label: "等群主拍板", cls: "waiting_user" },
    paused: { label: "已暂停", cls: "paused" },
    done: { label: "已完成", cls: "done" },
    idle: { label: "空闲", cls: "idle" },
  };
  const STATUS_LABELS = { idle: "在线", queued: "排队中", running: "正在输入…", error: "出错", unavailable: "MCP/未装" };
  const ACCESS_MODES = {
    readonly: {
      icon: "🛡",
      label: "只读排查",
      cls: "readonly",
      wsPrefix: "📁 只读工作区",
      title: "只读排查：禁止写入与危险参数（默认）",
    },
    workspace_write: {
      icon: "✏️",
      label: "工作区读写",
      cls: "workspace_write",
      wsPrefix: "📁 读写工作区",
      title: "工作区读写：允许在绑定工作区内编辑文件",
    },
    full_access: {
      icon: "⚡",
      label: "完全权限",
      cls: "full_access",
      wsPrefix: "📁 完全权限工作区",
      title: "群配置：完全权限。并行管理通道只读；实际操作还受执行工具和系统权限限制。",
    },
  };
  const TRIGGER_MODES = {
    smart: {
      label: "智能接话",
      cls: "smart",
      title: "智能接话：无 @ 时自动路由给上一位发言或最相关成员",
    },
    mention: {
      label: "严格 @",
      cls: "mention",
      title: "严格 @：只有被 @ 的成员才会回复",
    },
    all: {
      label: "全员",
      cls: "all",
      title: "全员回复：人类消息默认触发全部启用成员",
    },
  };
  const TERMINAL_RUN_STATUSES = new Set(["succeeded", "failed", "timeout", "cancelled"]);
  // Only explicit done=true ends a live stream draft; mid-run phase text is never a terminal signal.
  function isTerminalDraftEvent(data) {
    return data?.done === true;
  }

  const $ = (id) => document.getElementById(id);
  let groupSelectSeq = 0;
  let pendingGroupId = null;
  let loadedGroupId = null;
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      headers: opts.body instanceof FormData ? undefined : { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    if (!res.ok) {
      let detail = res.statusText;
      try { const j = await res.json(); detail = j.detail || JSON.stringify(j); } catch {}
      throw new Error(detail);
    }
    return res.headers.get("content-type")?.includes("application/json") ? res.json() : res.text();
  }

  function fmtTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (isNaN(d)) return "";
    return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  }

  function fmtSize(bytes) {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
  }

  function fmtElapsed(ms) {
    const sec = Math.max(0, Math.floor((ms || 0) / 1000));
    if (sec < 60) return `${sec}s`;
    const m = Math.floor(sec / 60);
    const s = String(sec % 60).padStart(2, "0");
    return `${m}m${s}s`;
  }

  function fmtInt(n) {
    if (n == null || n === "" || isNaN(Number(n))) return "-";
    return Math.round(Number(n)).toLocaleString("en-US");
  }

  function computeCacheStats(inputTokens, cacheReadTokens, explicitRate = null) {
    if (cacheReadTokens == null || cacheReadTokens === "" || isNaN(Number(cacheReadTokens))) return null;
    const read = Math.max(0, Math.round(Number(cacheReadTokens)));
    const inp = (inputTokens != null && inputTokens !== "" && !isNaN(Number(inputTokens))) ? Math.max(0, Number(inputTokens)) : null;
    let pct = null;
    if (explicitRate != null && explicitRate !== "" && !isNaN(Number(explicitRate))) {
      const r = Number(explicitRate);
      pct = Math.max(0, Math.min(100, Math.round(r <= 1 && r > 0 ? r * 100 : r === 0 ? 0 : r)));
    } else if (inp != null && inp > 0) {
      const denom = inp >= read ? inp : (inp + read);
      pct = Math.max(0, Math.min(100, Math.round((read / denom) * 100)));
    }
    const countStr = fmtInt(read);
    const text = pct != null ? `${countStr} (${pct}%)` : countStr;
    const shortChip = read > 0 ? (pct != null ? `💾 ${pct}%` : `💾 ${countStr}`) : "";
    const title = pct != null
      ? `缓存读取 Token: ${countStr}${inp != null ? ` / 输入: ${fmtInt(inp)}` : ""}（命中率 ${pct}%）`
      : `缓存读取 Token: ${countStr}`;
    return { read, pct, countStr, text, shortChip, title };
  }

  function adapterTypeForHarness(harness) {
    return harness === "mcp_live" ? "mcp_live" : "cli_worker";
  }

  function isChatNearBottom() {
    const body = $("chatBody");
    if (!body) return true;
    return body.scrollHeight - body.scrollTop - body.clientHeight < 140;
  }

  function scrollChatBottom() {
    const body = $("chatBody");
    if (body) body.scrollTop = body.scrollHeight;
    $("newMessagesBtn").hidden = true;
  }

  function hasAnyMention(text) {
    const known = new Set(["all", ...state.members.map((m) => String(m.id || "").toLowerCase())]);
    const re = /(^|[\s(（])@([A-Za-z0-9_-]+)/g;
    let m;
    while ((m = re.exec(text || "")) !== null) {
      if (known.has(m[2].toLowerCase())) return true;
    }
    return false;
  }

  function insertMentionAtCursor(id) {
    const ta = $("composerInput");
    const token = `@${id} `;
    const start = ta.selectionStart ?? ta.value.length;
    const end = ta.selectionEnd ?? ta.value.length;
    const before = ta.value.slice(0, start);
    const after = ta.value.slice(end);
    const needsLeadingSpace = before.length > 0 && !/[\s(（]$/.test(before);
    const insert = (needsLeadingSpace ? " " : "") + token;
    ta.value = before + insert + after;
    const nextPos = before.length + insert.length;
    ta.focus();
    try { ta.setSelectionRange(nextPos, nextPos); } catch {}
  }

  function getRetryButtonState(runId, defaultLabel = "重试") {
    const s = state.retryingRuns.get(runId);
    if (s === "pending") return { disabled: true, label: "重试中…" };
    if (s === "done") return { disabled: true, label: "已提交重试" };
    return { disabled: false, label: defaultLabel };
  }

  function syncRetryButtons(runId) {
    document.querySelectorAll(`[data-retry="${CSS.escape(runId)}"], [data-retry-run="${CSS.escape(runId)}"]`).forEach((btn) => {
      const st = getRetryButtonState(runId, "重试");
      btn.disabled = st.disabled;
      btn.textContent = st.label;
    });
    const modalBtn = $("rmRetry");
    if (modalBtn && modalBtn.dataset.runId === runId) {
      const st = getRetryButtonState(runId, "重新执行");
      modalBtn.disabled = st.disabled;
      modalBtn.textContent = st.label;
    }
  }

  async function triggerRetry(runId) {
    if (!runId || state.retryingRuns.has(runId)) return;
    state.retryingRuns.set(runId, "pending");
    syncRetryButtons(runId);
    try {
      const retry = await api(`/api/runs/${runId}/retry`, { method: "POST" });
      if (retry?.deduped) {
        state.retryingRuns.delete(runId);
        syncRetryButtons(runId);
        showToast(retry.status === "queued" ? "同一任务还在排队，未重复提交" :
          "同一任务仍在运行。若已卡住，请先停止该任务再重试。");
        return false;
      }
      state.retryingRuns.set(runId, "done");
      syncRetryButtons(runId);
      setTimeout(() => {
        if (state.retryingRuns.get(runId) === "done") {
          state.retryingRuns.delete(runId);
          syncRetryButtons(runId);
        }
      }, 4000);
      if ($("view-runs").classList.contains("active")) loadRuns();
      return true;
    } catch (err) {
      state.retryingRuns.delete(runId);
      syncRetryButtons(runId);
      showToast("重试失败：" + err.message, "error");
      return false;
    }
  }

  function memberById(id) {
    return state.members.find((m) => m.id === id);
  }

  function renderAvatar(member, sizeCls = "") {
    if (!member) return `<div class="avatar ${sizeCls}">?</div>`;
    const bg = member.color || "#0099ff";
    const fallback = member.avatar_text || member.id.slice(0, 2).toUpperCase();
    if (member.avatar_url) {
      return `<div class="avatar ${sizeCls}" style="background:${esc(bg)}"><img src="${esc(member.avatar_url)}" alt="${esc(fallback)}" onerror="this.parentElement.textContent=this.alt" /></div>`;
    }
    return `<div class="avatar ${sizeCls}" style="background:${esc(bg)}">${esc(fallback)}</div>`;
  }

  function renderOwnerAvatar(sizeCls = "") {
    const o = state.owner || {};
    const bg = o.color || "#0099ff";
    const fallback = (o.avatar_text || (o.display_name || "主").slice(0, 1) || "主").slice(0, 4);
    if (o.avatar_url) {
      return `<div class="avatar avatar-me ${sizeCls}" style="background:${esc(bg)}"><img src="${esc(o.avatar_url)}" alt="${esc(fallback)}" onerror="this.parentElement.textContent=this.alt" /></div>`;
    }
    return `<div class="avatar avatar-me ${sizeCls}" style="background:${esc(bg)}">${esc(fallback)}</div>`;
  }

  function renderOwnerRail() {
    const av = $("railOwnerAvatar");
    const btn = $("railOwnerBtn");
    const o = state.owner || {};
    const name = o.display_name || "群主";
    const bg = o.color || "#0099ff";
    const fallback = (o.avatar_text || name.slice(0, 1) || "主").slice(0, 4);
    if (av) {
      av.style.background = bg;
      if (o.avatar_url) {
        av.innerHTML = `<img src="${esc(o.avatar_url)}" alt="${esc(fallback)}" onerror="this.parentElement.textContent=this.alt" />`;
      } else {
        av.textContent = fallback;
      }
    }
    if (btn) btn.title = `${name}（点击编辑群主资料卡片）`;
  }

  function renderGroupAvatar(group, extraCls = "") {
    const fallback = ((group?.name || "群").slice(0, 1) || "群");
    if (group?.avatar_url) {
      return `<div class="avatar-group ${extraCls}"><img src="${esc(group.avatar_url)}" alt="${esc(fallback)}" onerror="this.parentElement.textContent=this.alt" /></div>`;
    }
    return `<div class="avatar-group ${extraCls}">${esc(fallback)}</div>`;
  }

  function isGroupAdmin(memberId) {
    return !!memberId && !!state.currentGroup?.admin_member_id && state.currentGroup.admin_member_id === memberId;
  }

  function renderAdminBadge(memberId) {
    return isGroupAdmin(memberId) ? `<span class="qq-admin-badge" title="群管理员">管理</span>` : "";
  }

  // Convert a file:/// URI to a Windows absolute path plus optional #L10-L20 fragment.
  function parseFileUri(rawUrl) {
    const u = String(rawUrl || "").trim();
    if (!/^file:\/\/\//i.test(u)) return null;
    let rest = u.slice("file://".length); // "/F:/dev/..."
    let fragment = "";
    const hash = rest.indexOf("#");
    if (hash >= 0) { fragment = rest.slice(hash + 1); rest = rest.slice(0, hash); }
    if (/[\u0000-\u001f\u007f]/.test(rest)) return null;
    let p;
    try { p = decodeURIComponent(rest); } catch { return null; }
    if (/^\/[A-Za-z]:[\\/]/.test(p)) p = p.slice(1);
    if (!/^[A-Za-z]:[\\/]/.test(p)) return null;
    if (/[\u0000-\u001f\u007f"<>|?*]/.test(p)) return null;
    return { path: p, line: /^L\d+(?:-L?\d+)?$/.test(fragment) ? fragment : "" };
  }

  const sourceFile = /\.(?:py|[cm]?js|jsx|tsx?|jsonl?|ya?ml|toml|ini|xml|html|s?css|vue|svelte|c|cpp|hpp?|h|java|go|rs|cs|sql|sh|ps1|rb|php|swift|kt|dart|md|csv|tsv|rst|conf|diff|patch)$/i;

  function localLink(raw, relative = false) {
    const input = String(raw).trim();
    if (!input || /[\x00-\x1f\x7f<>|"*?]/.test(input)) return null;
    const uri = parseFileUri(input);
    if (uri) return uri;
    const pos = input.match(/(?:#L(\d{1,7})(-L?\d{1,7})?|:(\d{1,7})(?::\d{1,7})?)$/);
    let path = pos ? input.slice(0, -pos[0].length) : input;
    path = path.replace(/^\/(?=[a-z]:[\\/])/i, "");
    if (relative) {
      try { path = decodeURIComponent(path); } catch { return null; }
    }
    if (!/^[a-z]:[\\/]/i.test(path)) {
      if (!relative || typeof state === "undefined" || !state.currentGroup?.workspace_path ||
          /^(?:[\\/]|[a-z]+:)/i.test(path) || !/\.[\w]{1,10}$/.test(path)) return null;
      path = state.currentGroup.workspace_path.replace(/[\\/]+$/, "") + "/" + path.replace(/^\.[\\/]/, "");
    }
    if (!/^[a-z]:[\\/]/i.test(path) || /[\x00-\x1f\x7f:<>|"*?]/.test(path.slice(2)) ||
        path.split(/[\\/]/).includes("..")) return null;
    return {path, line: pos ? "L" + (pos[1] || pos[3]) + (pos[2] || "") : ""};
  }

  function fileChip(info, label = "") {
    const name = info.path.replace(/[\\/]+$/, "").split(/[\\/]/).pop() || info.path;
    const ext = name.match(/\.([a-z0-9]{1,8})$/i)?.[1]?.toLowerCase() || "";
    const text = label && !/[\\/]/.test(label) ? label : name;
    const line = info.line ? `<span class="md-file-line">#${esc(info.line)}</span>` : "";
    const tone = ({pdf:"red",xlsx:"green",csv:"green",docx:"blue",pptx:"orange"})[ext] || (sourceFile.test(name) ? "code" : "plain");
    const glyph = !ext
      ? '<path d="M2.5 6a2 2 0 0 1 2-2h4l2 2h7v9a1 1 0 0 1-1 1h-13a1 1 0 0 1-1-1zM3 8h14"/>'
      : tone === "code" ? '<path d="m6 6-4 4 4 4m8-8 4 4-4 4M12 3 8 17"/>'
      : '<path d="M5 2.5h6L16 7v10.5H4v-15zM11 3v4h4"/>' +
        (tone === "green" ? '<path d="M7 10h6v5H7zM10 10v5M7 12.5h6"/>' : '<path d="M7 10.5h6M7 13.5h4"/>');
    return `<span class="md-file" data-tone="${esc(tone)}">
      <button type="button" class="md-file-main" data-open-path="${esc(info.path)}" data-line="${esc(info.line || "")}" title="打开：${esc(info.path)}">
        <svg viewBox="0 0 20 20" aria-hidden="true">${glyph}</svg><span class="file-caption">${esc(text)}</span>${line}
      </button>
      <span class="file-tools">
      <button type="button" class="md-file-btn" data-reveal-path="${esc(info.path)}" aria-label="打开所在文件夹" title="📂 打开文件夹">
        <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M2 15V5a1 1 0 0 1 1-1h5l2 2h7a1 1 0 0 1 1 1v8a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1ZM2 8h16"/></svg>
      </button>
      <button type="button" class="md-file-btn" data-copy-path="${esc(info.path)}" aria-label="复制路径" title="复制路径">
        <svg viewBox="0 0 20 20" aria-hidden="true"><rect x="7" y="7" width="10" height="10" rx="2"/><path d="M4 13H3V4a1 1 0 0 1 1-1h9v1"/></svg>
      </button>
      </span>
    </span>`;
  }

  function localFileAction(target, name, line = "") {
    const number = Number(/^L(\d+)/.exec(line)?.[1]);
    if (sourceFile.test(name) || (number && /\.(txt|log)$/i.test(name))) {
      target.editor = true;
      if (number > 0 && number <= 10000000) target.line = number;
    }
    return openLocal(target);
  }

  // Strict allow-list for markdown targets: http/https, same-origin /api|/avatars, file:///.
  function mdClassifyUrl(rawUrl) {
    const u = String(rawUrl || "").trim().replace(/^<|>$/g, "");
    if (!u || /[\u0000-\u001f\u007f]/.test(u)) return null;
    if (/^https?:\/\//i.test(u)) {
      if (/\s/.test(u)) return null;
      return { kind: "http", href: u };
    }
    if (/^\/(?:api|avatars)\//.test(u)) {
      if (/[\s\\]/.test(u)) return null;
      // Defense in depth: never let a same-origin markdown target traverse with ".."
      // (raw or percent-encoded) even though the backend also normalizes paths.
      let pathPart;
      try { pathPart = decodeURIComponent(u.split(/[?#]/)[0]); } catch { return null; }
      if (pathPart.split(/[\\/]/).includes("..")) return null;
      return { kind: "same", href: u };
    }
    const file = localLink(u, true);
    if (file) return { kind: "file", ...file };
    return null;
  }

  function mdLinkHtml(label, rawUrl) {
    const info = mdClassifyUrl(rawUrl);
    if (!info) return null;
    const text = label || (info.kind === "file" ? info.path.split(/[\\/]/).pop() : info.href);
    if (info.kind === "http") {
      return `<a class="md-link" href="${esc(info.href)}" target="_blank" rel="noopener noreferrer">${esc(text)}</a>`;
    }
    if (info.kind === "same") {
      return `<a class="md-link" href="${esc(info.href)}">${esc(text)}</a>`;
    }
    return fileChip(info, label);
  }

  function mdImageHtml(alt, rawUrl) {
    const info = mdClassifyUrl(rawUrl);
    if (!info) return null;
    let src = null;
    if (info.kind === "http" || info.kind === "same") src = info.href;
    else if (/\.(?:png|jpe?g|gif|webp)$/i.test(info.path)) {
      src = `/api/local/media?path=${encodeURIComponent(info.path)}`;
    }
    if (!src) return null;
    return `<img class="md-img" src="${esc(src)}" alt="${esc(alt || "图片")}" data-md-img="${esc(src)}" loading="lazy" referrerpolicy="no-referrer" />`;
  }

  function renderMarkdown(raw) {
    const blocks = [];
    const token = (kind, html) => {
      const idx = blocks.length;
      blocks.push(html);
      return `\u0000${kind}${idx}\u0000`;
    };
    // NUL is our placeholder sentinel: strip any client-supplied NUL first.
    let text = String(raw || "").replace(/\u0000/g, "");
    text = text.replace(/```([\w-]*)\n?([\s\S]*?)```/g, (_, lang, code) =>
      token("CODE", `<pre><button class="copy-code-btn" data-copy-idx="0">复制</button><code>${esc(code)}</code></pre>`));
    text = text.replace(/`([^`\n]+)`/g, (_, code) => {
      const info = localLink(code) || (!/\s/.test(code) && /[\\/]/.test(code) ? localLink(code, true) : null);
      return token("INLINE", info ? fileChip(info) : `<code>${esc(code)}</code>`);
    });
    // Markdown images/links are parsed BEFORE escaping the surrounding text and protected
    // as tokens, so bold/@/newline transforms never touch URLs and code never gets parsed.
    text = text.replace(/!\[([^\]\n]*)\]\(((?:[^()\n]|\([^()\n]*\))+)\)/g, (m, alt, url) => {
      const img = mdImageHtml(alt, url);
      if (img) return token("MD", img);
      const link = mdLinkHtml(alt, url);
      return token("MD", link || esc(m));
    });
    text = text.replace(/\[([^\]\n]+)\]\(((?:[^()\n]|\([^()\n]*\))+)\)/g, (m, label, url) => {
      const link = mdLinkHtml(label, url);
      return token("MD", link || esc(m));
    });
    // Standalone drive paths, including Chinese punctuation and source positions.
    // A quoted path (or a single whole line) can include spaces.
    const insertPath = (original, prefix, value) => {
      const info = localLink(value);
      return info ? prefix + token("MD", fileChip(info)) : original;
    };
    text = text.replace(/(^|[\s：:（(])["“]((?:file:\/\/\/|\/)?[a-z]:[\\/][^"”\n\x00]+)["”]/gim, insertPath);
    text = text.replace(/^([ \t]*)((?:file:\/\/\/|\/)?[a-z]:[\\/][^<>"|?*\x00\n]+?\.[a-z0-9]{1,10}(?:#L\d+(?:-L?\d+)?|:\d+(?::\d+)?)?)[ \t]*$/gim, insertPath);
    text = text.replace(/(^|[\s：:（(【，。])((?:file:\/\/\/|\/)?[a-z]:[\\/][^<>"|?*\x00\n:，。；、！]+?\.[a-z0-9]{1,10}(?:#L\d+(?:-L?\d+)?|:\d+(?::\d+)?)?)(?=[ \t]*(?:$|[，。；、！）】)\]]))/gim, insertPath);
    text = text.replace(/(^|[\s：:（(【，。])((?:file:\/\/\/|\/)?[a-z]:[\\/][^\s<>"|?*\x00，。；、！）】)\]`]+?)(?=[.。,:;!?，；、！）】)\]]?(?:\s|$)|[，。；、！）】)\]])/gi, insertPath);
    text = esc(text);
    text = text.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    text = text.replace(/(^|[\s(（])@([A-Za-z0-9_-]+)/g, `$1<span class="mention-hl">@$2</span>`);
    text = text.replace(/\n/g, "<br>");
    text = text.replace(/\u0000(CODE|INLINE|MD)(\d+)\u0000/g, (_, _kind, i) => blocks[Number(i)]);
    return text;
  }

  async function revealLocal(target) {
    try {
      await api("/api/local/reveal", { method: "POST", body: JSON.stringify(target) });
      showToast("已打开所在文件夹", "success");
    } catch (err) {
      showToast("打开失败：" + err.message, "error");
    }
  }

  async function openLocal(target) {
    try {
      const result = await api("/api/local/open", { method: "POST", body: JSON.stringify(target) });
      showToast("已打开文件" + (result?.resolved ? " · " + result.resolved.split(/[\\/]/).pop() : ""), "success");
    } catch (err) {
      showToast("打开失败：" + err.message, "error");
    }
  }

  function normalizeTrace(raw) {
    if (!Array.isArray(raw)) return [];
    return raw.filter((s) => s && typeof s === "object").map((s, idx) => ({
      id: String(s.id ?? idx),
      kind: String(s.kind || "status").toLowerCase(),
      title: String(s.title ?? ""),
      detail: String(s.detail ?? ""),
      status: String(s.status || "done").toLowerCase(),
      duration_ms: s.duration_ms != null && s.duration_ms !== "" && !isNaN(Number(s.duration_ms))
        ? Number(s.duration_ms)
        : null,
    }));
  }

  function fmtTraceDuration(ms) {
    if (ms == null || isNaN(ms) || ms < 0) return "";
    if (ms < 100) return `${Math.round(ms)}ms`;
    if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`;
    return fmtElapsed(ms);
  }

  function getTraceIcon(kind, status) {
    if (kind === "error" || status === "error") return "❌";
    if (kind === "thinking") return "💭";
    if (kind === "tool") return "⚙️";
    return "ℹ️";
  }

  function getTraceStatusLabel(status) {
    if (status === "running") return "执行中";
    if (status === "error") return "失败";
    return "完成";
  }

  function traceHasError(trace) {
    return trace.some((s) => s.kind === "error" || s.status === "error");
  }

  function pickHeadlineTraceStep(trace) {
    for (let i = trace.length - 1; i >= 0; i--) {
      if (trace[i].status === "running") return trace[i];
    }
    return trace[trace.length - 1] || null;
  }

  function formatTraceHeadlineText(step) {
    if (!step) return "处理中…";
    const title = step.title.trim();
    const detailLine = step.detail.replace(/\s+/g, " ").trim();
    if (title && detailLine) {
      const shortDetail = detailLine.length > 72 ? `${detailLine.slice(0, 72)}…` : detailLine;
      return `${title}: ${shortDetail}`;
    }
    return title || (detailLine.length > 84 ? `${detailLine.slice(0, 84)}…` : detailLine) || "处理中…";
  }

  function renderTraceStepsHtml(trace) {
    return trace.map((step) => {
      const statusCls = step.status === "running" ? "running" : (step.status === "error" || step.kind === "error") ? "error" : "done";
      const icon = getTraceIcon(step.kind, step.status);
      const dur = fmtTraceDuration(step.duration_ms);
      const titleText = step.title || (step.kind === "thinking" ? "思考" : step.kind === "tool" ? "工具调用" : step.kind === "error" ? "错误" : "状态");
      const statusPill = statusCls === "running"
        ? `<span class="trace-step-status running"><span class="trace-spinner" aria-hidden="true"></span>${getTraceStatusLabel("running")}</span>`
        : `<span class="trace-step-status ${statusCls}">${getTraceStatusLabel(statusCls)}</span>`;
      const durHtml = dur ? `<span class="trace-step-dur">${esc(dur)}</span>` : "";
      const detailTrimmed = step.detail.trim();
      const detailHtml = detailTrimmed ? `<div class="trace-step-detail">${esc(detailTrimmed)}</div>` : "";
      return `
        <div class="trace-step status-${statusCls}">
          <div class="trace-step-head">
            <span class="trace-step-icon">${icon}</span>
            <span class="trace-step-title">${esc(titleText)}</span>
            <span class="trace-step-meta">${durHtml}${statusPill}</span>
          </div>
          ${detailHtml}
        </div>`;
    }).join("");
  }

  function renderLiveTraceSummaryHtml(trace) {
    const step = pickHeadlineTraceStep(trace);
    const hasErr = traceHasError(trace);
    const icon = getTraceIcon(step?.kind, step?.status);
    const headline = formatTraceHeadlineText(step);
    const isRunning = step?.status === "running";
    return `
      <span class="trace-chevron" aria-hidden="true">▸</span>
      <span class="trace-summary-icon">${icon}</span>
      <span class="trace-summary-title" title="${esc(headline)}">${esc(headline)}</span>
      ${isRunning ? `<span class="trace-spinner" aria-hidden="true"></span>` : ""}
      ${hasErr ? `<span class="trace-err-dot" title="包含错误步骤"></span>` : ""}
      <span class="trace-count">${trace.length} 步</span>`;
  }

  function renderLiveTraceBoxHtml(rawTrace, runId) {
    const trace = normalizeTrace(rawTrace);
    if (!trace.length) return "";
    const hasErr = traceHasError(trace);
    const isOpen = state.openDraftTraces.has(runId);
    return `
      <details class="trace-box trace-live${hasErr ? " has-error" : ""}" data-trace-run-id="${esc(runId)}"${isOpen ? " open" : ""}>
        <summary class="trace-summary">${renderLiveTraceSummaryHtml(trace)}</summary>
        <div class="trace-list">${isOpen ? renderTraceStepsHtml(trace) : ""}</div>
      </details>`;
  }

  function renderHistoricalTraceBoxHtml(rawTrace, msgId) {
    const trace = normalizeTrace(rawTrace);
    if (!trace.length) return "";
    const hasErr = traceHasError(trace);
    const isOpen = state.openMsgTraces.has(Number(msgId));
    const summaryLabel = `思考与操作过程（${trace.length} 步）`;
    // Lazy: collapsed historical trace keeps only the summary; steps HTML is built on first open.
    return `
      <details class="trace-box${hasErr ? " has-error" : ""}" data-trace-msg-id="${esc(msgId)}"${isOpen ? " open" : ""}>
        <summary class="trace-summary">
          <span class="trace-chevron" aria-hidden="true">▸</span>
          <span class="trace-summary-icon">${hasErr ? "⚠️" : "🧠"}</span>
          <span class="trace-summary-title">${esc(summaryLabel)}</span>
          ${hasErr ? `<span class="trace-err-dot" title="包含错误步骤"></span>` : ""}
        </summary>
        <div class="trace-list"${isOpen ? ' data-filled="1"' : ""}>${isOpen ? renderTraceStepsHtml(trace) : ""}</div>
      </details>`;
  }

  function bindCopyCodeButtons(root) {
    if (!root) return;
    root.querySelectorAll(".copy-code-btn").forEach((btn) => {
      btn.onclick = async () => {
        const code = btn.nextElementSibling?.textContent || "";
        await navigator.clipboard.writeText(code);
        btn.textContent = "已复制";
        setTimeout(() => (btn.textContent = "复制"), 1200);
      };
    });
  }

  // ── Loading Data ───────────────────────────────────────────────────────────

  async function init() {
    bindUI();
    initEmojis();
    // Slow CLI discovery must not block chat, SSE or opening a conversation.
    api("/api/models/catalog").then(catalog => {
      if (!Object.keys(state.modelCatalog).length) state.modelCatalog = catalog;
    }).catch(() => {});
    await loadOwner();
    await loadGroups();
    if (state.groups.length && !state.currentGroupId) {
      let last;
      try { last = localStorage.getItem("agent.lastThread"); } catch {}
      const previous = state.groups.find(g => g.id === last && !g.thread?.archived);
      await selectGroup((previous || state.groups.find(g=>!g.thread?.archived) || state.groups[0]).id);
    }
    connectSSE();
  }

  async function loadOwner() {
    try {
      const o = await api("/api/owner");
      if (o && typeof o === "object") {
        state.owner = {
          display_name: o.display_name || "群主",
          avatar_text: o.avatar_text || "主",
          color: o.color || "#0099ff",
          avatar_url: o.avatar_url || null,
        };
      }
    } catch {}
    renderOwnerRail();
  }

  let groupsSeq = 0, filesSeq = 0, runsSeq = 0, groupRefreshTimer = null;
  function scheduleGroupRefresh() {
    if (groupRefreshTimer !== null) return;
    groupRefreshTimer = setTimeout(() => {
      loadGroups().catch(err => showToast(err.message, "error"));
    }, 250);
  }

  async function loadGroups() {
    clearTimeout(groupRefreshTimer);
    groupRefreshTimer = null;
    const seq = ++groupsSeq;
    const groups = await api("/api/groups");
    if (seq !== groupsSeq) return;
    for (const id of snapshots.keys()) {
      if (!groups.some(g => g.id === id)) snapshots.delete(id);
    }
    // The server sorts by updated_at. Refresh row data without reordering
    // existing conversations under the user's hand when another worker replies.
    const incoming = new Map(groups.map(g => [g.id, g]));
    const retained = [];
    for (const prev of state.groups) {
      const fresh = incoming.get(prev.id);
      if (fresh) retained.push(fresh);
      incoming.delete(prev.id);
    }
    state.groups = [...incoming.values(), ...retained];
    renderGroupList();
  }

  let searchSeq = 0;
  const runsStatus = new Map(); // groupId -> "loading" | "ready" | "error" (task state readiness)
  const runEventGen = new Map(); // groupId -> generation bumped by each live run_updated event
  let runsInFlight = null; // { groupId, seq, version, promise } so K4 can await an in-flight load
  function resizeComposer() {
    if (globalThis.CSS?.supports?.("field-sizing", "content")) return;
    const input = $("composerInput");
    input.style.height = "auto";
    input.style.height = Math.max(76, Math.min(input.scrollHeight, 240, window.innerHeight * 0.3)) + "px";
  }

  function closeComposerMenus() {
    for (const id of ["mentionPopover", "emojiPopover", "msgContextMenu"]) $(id).hidden = true;
  }

  function liveDraft() {
    return { text: $("composerInput").value, pendingAttachments: [...state.pendingAttachments], replyTo: state.replyTo };
  }

  function savedDraft(id) {
    return state.composerDrafts.get(id) || { text: "", pendingAttachments: [], replyTo: null };
  }

  function restoreDraft(draft) {
    $("composerInput").value = draft.text;
    resizeComposer();
    state.pendingAttachments = [...draft.pendingAttachments];
    state.replyTo = draft.replyTo;
    renderPendingFiles();
    renderReplyBar();
  }

  function addAttachment(id, att) {
    if (id === loadedGroupId && id === state.currentGroupId) {
      state.pendingAttachments.push(att);
      renderPendingFiles();
    } else {
      const draft = savedDraft(id);
      draft.pendingAttachments.push(att);
      state.composerDrafts.set(id, draft);
    }
  }

  function closeGroupSearch() {
    ++searchSeq;
    $("runInGroupSearchBtn").disabled = false;
    $("inGroupSearchStrip").hidden = true;
    $("searchResultsDrawer").hidden = true;
  }

  // A non-tabbable accessibility endpoint for MicTalk's opening hotkey.
  // No audio, text or global keyboard listener is exposed here.
  let voiceGroup = null, voiceTimer = null, voiceBridge = null;
  let composing = false;
  function syncVoiceBridge() {
    if (!voiceBridge) return;
    if (voiceGroup && voiceGroup !== loadedGroupId) {
      clearTimeout(voiceTimer);
      voiceGroup = null;
    }
    voiceBridge.setAttribute("aria-label", (voiceGroup ? "MicTalk active:" : "MicTalk ready:") + (loadedGroupId || ""));
  }
  function endVoiceEntry() {
    clearTimeout(voiceTimer);
    voiceGroup = null;
    syncVoiceBridge();
    syncDraftLease();
  }
  function startVoiceEntry() {
    const input = $("composerInput"), active = document.activeElement;
    if (!document.hasFocus() || !loadedGroupId || pendingGroupId || state.currentGroupId !== loadedGroupId ||
        !$("view-chat").classList.contains("active") || input.readOnly || input.disabled ||
        !$("modalBackdrop").hidden || !$("lightbox").hidden || !$("groupPickerModal").hidden ||
        !$("msgContextMenu").hidden || !$("inGroupSearchStrip").hidden ||
        (active !== input && (active?.matches("input,textarea,select") || active?.isContentEditable))) return;
    if (active !== input) input.focus({preventScroll:true});
    if (document.activeElement !== input) return;
    voiceGroup = loadedGroupId;
    syncVoiceBridge();
    clearTimeout(voiceTimer);
    voiceTimer = setTimeout(endVoiceEntry, 180000);
    syncDraftLease();
  }

  function installVoiceEntry() {
    voiceBridge = document.createElement("button");
    voiceBridge.type = "button";
    voiceBridge.id = "agentQQVoice";
    voiceBridge.tabIndex = -1;
    voiceBridge.style.cssText = "position:fixed;left:0;top:0;width:1px;height:1px;overflow:hidden;clip-path:inset(50%);pointer-events:none;border:0;padding:0";
    voiceBridge.onclick = () => {
      // Edge moves focus to the UIA button on Invoke, including the end signal.
      if (voiceGroup) {
        if (document.activeElement === voiceBridge && document.hasFocus()) $("composerInput").focus({preventScroll:true});
        endVoiceEntry();
      } else startVoiceEntry();
    };
    document.addEventListener("focusin", e=>{
      if (e.target === voiceBridge) return;
      if (voiceGroup && e.target !== $("composerInput")) endVoiceEntry();
      voiceBridge.disabled = e.target !== $("composerInput") &&
        (e.target.matches("input,textarea,select") || e.target.isContentEditable);
    });
    document.addEventListener("focusout", () => {
      if (!voiceGroup) voiceBridge.disabled = false;
    });
    $("view-chat").appendChild(voiceBridge);
    syncVoiceBridge();
    // Direct keyboard fallback when no system-wide hotkey has consumed V.
    document.addEventListener("keydown", e => {
      if (e.ctrlKey && e.altKey && e.shiftKey && !e.metaKey && e.code==="KeyV" &&
          !e.repeat && !e.isComposing && !shortcutRecordingId && !voiceGroup) startVoiceEntry();
    }, true);
    document.addEventListener("keyup", e => {
      if (e.code==="KeyV" && voiceGroup) {
        clearTimeout(voiceTimer);
        voiceTimer=setTimeout(endVoiceEntry,8000);
      }
    });
    $("composerInput").addEventListener("compositionstart",()=>{composing=true;syncDraftLease();});
    $("composerInput").addEventListener("compositionend",()=>{composing=false;syncDraftLease();});
    setInterval(()=>syncDraftLease(true),4000);
  }
  const draftClient = globalThis.crypto?.randomUUID?.() || String(Math.random()).slice(2);
  const activeDrafts = new Set();
  const leaseRequests = new Map();
  function syncDraftLease(renew=false) {
    const gid=loadedGroupId, input=$("composerInput");
    if (!gid || pendingGroupId || gid!==state.currentGroupId || !input) return;
    const busy=!!(voiceGroup===gid || composing || input.value.trim() || state.pendingAttachments?.length);
    if (busy!==activeDrafts.has(gid)) {
      if (busy) activeDrafts.add(gid); else activeDrafts.delete(gid);
      postDraftLease(gid,busy);
    } else if (renew && busy) postDraftLease(gid,true);
    if (renew) for (const id of activeDrafts) {
      if (id===gid) continue;
      const draft=state.composerDrafts.get(id);
      const keep=!!(draft?.text?.trim() || draft?.pendingAttachments?.length);
      if (!keep) activeDrafts.delete(id);
      postDraftLease(id,keep);
    }
    if (!$("autoBatchHint").hidden) setAutoHint(true);
  }
  function postDraftLease(id,active) {
    const prev=leaseRequests.get(id) || Promise.resolve();
    const req=prev.then(()=>api("/api/groups/"+encodeURIComponent(id)+"/typing",{
      method:"POST",body:JSON.stringify({client:draftClient,active}),
      signal:AbortSignal.timeout(3500)
    })).catch(()=>{});
    leaseRequests.set(id,req);
    req.then(()=>{if(leaseRequests.get(id)===req) leaseRequests.delete(id);});
  }

  function focusGroupComposer() {
    const input = $("composerInput");
    if (!input || input.readOnly || !loadedGroupId || loadedGroupId !== state.currentGroupId ||
        !$("view-chat").classList.contains("active") || !$("modalBackdrop").hidden ||
        !$("lightbox").hidden || !$("msgContextMenu").hidden ||
        !$("groupPickerModal").hidden || !$("inGroupSearchStrip").hidden) return;
    input.focus({ preventScroll: true });
    input.setSelectionRange(input.value.length, input.value.length);
    input.scrollTop = input.scrollHeight;
  }

  const snapshots = new Map();
  const INITIAL_HISTORY_LIMIT = 50;
  const HISTORY_PAGE_LIMIT = 50;
  function snapshotFor(id) {
    const entry = snapshots.get(id) || {
      id, messages: id === loadedGroupId ? state.messages : [],
      requestSeq: 0, eventEpoch: 0, early: new Map(),
      historyLoading: false, historyExhausted: false, historySeq: 0,
    };
    snapshots.delete(id);
    snapshots.set(id, entry);
    if (snapshots.size > 8) {
      const oldest = [...snapshots.keys()].find(key => key !== loadedGroupId);
      snapshots.delete(oldest);
    }
    return entry;
  }

  function setGroupTitle(group) {
    const title = `Agent QQ 群 · ${group.name || group.id}`;
    if (document.title !== title) document.title = title;
  }

  // A mounted entry shares its message array with the view. Only patch that exact view.
  function mergeMessages(entry, rows, mode, epoch = entry.eventEpoch, opts = {}) {
    const list = entry.messages;
    const visible = entry.id === loadedGroupId && state.messages === list;
    let added = false, changed = false;
    for (let msg of rows) {
      if (msg.group_id !== entry.id) continue;
      let i = !list.length || list.at(-1).id < msg.id ? -1 : list.findIndex(m => m.id === msg.id);
      if (i < 0 && mode === "edit") {
        entry.early.set(msg.id, msg);
        if (entry.early.size > 200) entry.early.delete(entry.early.keys().next().value);
        continue;
      }
      if (i >= 0) {
        if (mode === "add" || epoch !== entry.eventEpoch || JSON.stringify(list[i]) === JSON.stringify(msg)) continue;
        list[i] = msg;
        if (visible && !opts.silent) replaceMessageRow(i);
      } else {
        msg = entry.early.get(msg.id) || msg;
        entry.early.delete(msg.id);
        i = list.length;
        while (i && list[i - 1].id > msg.id) i--;
        list.splice(i, 0, msg);
        if (visible && !opts.silent) appendMessageRow(i);
        added = true;
      }
      changed = true;
    }
    if (visible && changed && !opts.silent) {
      renderPinnedStrip();
      renderDecisionBanner();
    }
    return added;
  }

  async function refreshSnapshot(entry) {
    const { id, eventEpoch } = entry;
    const requestSeq = ++entry.requestSeq;
    delete entry.latestGroup;
    const [group, members, messages] = await Promise.all([
      api(`/api/groups/${id}`),
      api(`/api/groups/${id}/members`),
      api(`/api/groups/${id}/messages?limit=${INITIAL_HISTORY_LIMIT}`),
    ]);
    if (snapshots.get(id) !== entry || entry.requestSeq !== requestSeq || group.id !== id) return false;
    if (!entry.group && pendingGroupId !== id) return false;
    // A group_updated event can arrive during the three reads (e.g. scheduler status).
    entry.group = entry.latestGroup || group;
    delete entry.latestGroup;
    entry.members = members;
    entry.historyLoading = false;
    entry.historySeq = (entry.historySeq || 0) + 1;
    if (!entry.historyExhausted) {
      entry.historyExhausted = Array.isArray(messages) && messages.length < INITIAL_HISTORY_LIMIT;
    }
    const visible = id === loadedGroupId && state.messages === entry.messages;
    const follow = visible && isChatNearBottom();
    mergeMessages(entry, messages, "refresh", eventEpoch);
    if (visible) {
      state.currentGroup = entry.group;
      state.members = members;
      setGroupTitle(entry.group);
      renderGroupHeader();
      renderMembers();
      if (follow) scrollChatBottom();
    }
    return true;
  }

  async function loadOlderMessages(groupId = state.currentGroupId) {
    const entry = snapshots.get(groupId);
    if (!entry || entry.historyLoading || entry.historyExhausted) return false;
    const oldest = entry.messages?.[0]?.id;
    if (!oldest) return false;
    entry.historyLoading = true;
    const seq = ++entry.historySeq;
    const body = $("chatBody");
    try {
      const rows = await api(`/api/groups/${groupId}/messages?before_id=${oldest}&limit=${HISTORY_PAGE_LIMIT}`);
      if (snapshots.get(groupId) !== entry || entry.historySeq !== seq) return false;
      entry.historyLoading = false;
      if (!Array.isArray(rows)) return false;
      if (rows.length < HISTORY_PAGE_LIMIT) entry.historyExhausted = true;
      // Capture the scroll anchor right before DOM insertion (after network wait), so any
      // user scrolling while the request was in flight is preserved.
      let anchorId = null, anchorTop = 0;
      if (groupId === loadedGroupId && state.messages === entry.messages && body) {
        const bodyTop = body.getBoundingClientRect?.().top ?? 0;
        for (const m of entry.messages) {
          const el = document.getElementById?.("msg-" + m.id);
          if (!el) continue;
          const rect = el.getBoundingClientRect();
          if (rect.bottom > bodyTop + 1) {
            anchorId = m.id;
            anchorTop = rect.top;
            break;
          }
        }
      }
      const previousFirst = entry.messages[0];
      const added = mergeMessages(entry, rows, "add", entry.eventEpoch, { silent: true });
      if (added && groupId === loadedGroupId && state.messages === entry.messages) {
        const count = entry.messages.indexOf(previousFirst);
        const stream = $("messageStream");
        // Only a contiguous prepend can leave existing rows and their dividers intact.
        if (count > 0 && stream?.insertAdjacentHTML && $("msg-" + previousFirst.id) &&
            rows.every(m => m.id <= previousFirst.id || m.group_id !== groupId)) {
          const prefix = entry.messages.slice(0, count);
          stream.insertAdjacentHTML("afterbegin", prefix.map((m, i) =>
            dividerHtml(m, prefix[i - 1]) + messageHtml(m)).join(""));
          syncDivider(count);
          observeHistory(prefix);
          renderPinnedStrip();
          applyChoiceHighlight();
        } else {
          renderMessages(false);
        }
        if (anchorId) {
          const anchorEl = document.getElementById?.("msg-" + anchorId);
          if (anchorEl && body) {
            body.scrollTop += anchorEl.getBoundingClientRect().top - anchorTop;
          }
        }
      }
      return added;
    } catch {
      if (entry.historySeq === seq) entry.historyLoading = false;
      return false;
    }
  }

  async function recoverMessages() {
    const id = loadedGroupId;
    if (!id) return;
    const entry = snapshotFor(id);
    // Advance only from the HTTP page, never from a concurrent live event.
    let cursor = entry.gapCursor ?? entry.messages.at(-1)?.id ?? 0;
    entry.gapCursor = cursor;
    const run = entry.recovery = (entry.recovery || 0) + 1;
    for (;;) {
      const page = await api(`/api/groups/${id}/messages?after_id=${cursor}&limit=200`);
      if (snapshots.get(id) !== entry || run !== entry.recovery) return;
      const follow = id === loadedGroupId && isChatNearBottom();
      if (mergeMessages(entry, page, "add") && id === loadedGroupId) {
        if (follow) scrollChatBottom();
        else $("newMessagesBtn").hidden = false;
      }
      if (page.length < 200) { delete entry.gapCursor; return; }
      if (!(page.at(-1).id > cursor)) throw new Error("补拉游标未推进");
      entry.gapCursor = cursor = page.at(-1).id;
    }
  }

  async function selectGroup(groupId) {
    closeComposerMenus();
    if (groupId !== state.currentGroupId || pendingGroupId) closeGroupSearch();
    // Returning to the still-mounted group cancels an in-flight switch without
    // discarding its live draft, attachments or reply.
    if (groupId === loadedGroupId && state.currentGroup) {
      ++groupSelectSeq;
      pendingGroupId = null;
      $("composerInput").readOnly = false;
      focusGroupComposer();
      refreshAutoHint(groupId);
      return;
    }
    clearTimeout(state.memberUpdatedTimer);
    state.memberUpdatedTimer = null;
    hideUnmentionedHint();
    pendingUnmentioned = null;
    clearTimeout(autoHintTimer);
    setAutoHint(false);
    const prevGroupId = state.currentGroupId;
    const composerEl = $("composerInput");
    const seq = ++groupSelectSeq;
    const entry = snapshotFor(groupId);
    const hot = !!entry.group;
    if (!hot) {
      pendingGroupId = groupId;
      if (composerEl) composerEl.readOnly = true;
      try {
        if (!await refreshSnapshot(entry)) throw new Error("群信息已变化，请重试");
      } catch (err) {
        if (seq !== groupSelectSeq) return;
        if (composerEl) composerEl.readOnly = false;
        pendingGroupId = null;
        focusGroupComposer();
        throw err;
      }
      if (seq !== groupSelectSeq || pendingGroupId !== groupId) return;
    }
    const { group, members, messages } = entry;
    if (loadedGroupId && !snapshots.get(loadedGroupId)?.group) snapshots.delete(loadedGroupId);
    // Snapshot at commit, including uploads or failed sends that completed during loading.
    if (prevGroupId && loadedGroupId === prevGroupId) state.composerDrafts.set(prevGroupId, liveDraft());
    pendingGroupId = null;
    state.currentGroupId = groupId;
    ++filesSeq;
    ++runsSeq;
    runsInFlight = null;
    runsStatus.set(groupId, "loading");
    state.files = [];
    state.runs = [];
    renderCabinet();
    renderRuns();
    if ($("view-files").classList.contains("active")) loadFiles();
    $("newMessagesBtn").hidden = true;
    closeComposerMenus();
    if (composerEl) composerEl.readOnly = false;
    if (typeof clearAllPendingDraftRenders === "function") clearAllPendingDraftRenders();
    state.currentGroup = group;
    loadedGroupId = groupId;
    try { localStorage.setItem("agent.lastThread", groupId); } catch {}
    setGroupTitle(group);
    if (typeof syncVoiceBridge === "function") { composing=false;syncVoiceBridge(); }
    state.members = members;
    restoreDraft(savedDraft(groupId));
    if (typeof syncDraftLease === "function") syncDraftLease();
    state.messages = messages;
    renderGroupList();
    renderGroupHeader();
    renderMembers();
    renderMessages(true);
    renderDrafts(true);
    updateTypingBar();
    loadRuns();
    if (typeof reconcileDrafts === "function") reconcileDrafts();
    refreshAutoHint(groupId);
    focusGroupComposer();
    if (hot) {
      // Cached group switch must not miss >50 new messages: recover via after_id from the
      // cached tail before/alongside the latest-page refresh, then refresh group metadata.
      if (entry.messages?.length) {
        // Never overwrite an existing recovery cursor (SSE may already have advanced it);
        // overwriting could skip messages between old cursor and cached tail.
        entry.gapCursor ??= entry.messages.at(-1).id;
        recoverMessages().catch(err => showToast("消息补拉失败：" + err.message, "error"));
      }
      refreshSnapshot(entry).catch(err => {
        if (seq === groupSelectSeq) showToast("刷新失败：" + err.message, "error");
      });
    }
  }

  async function loadFiles() {
    if (!state.currentGroupId) return;
    const groupId = state.currentGroupId;
    const seq = ++filesSeq;
    try {
      const rows = await api(`/api/groups/${groupId}/files`);
      if (seq !== filesSeq || state.currentGroupId !== groupId) return;
      state.files = rows;
      renderCabinet();
    } catch (err) {
      if (seq === filesSeq && state.currentGroupId === groupId) showToast(err.message, "error");
    }
  }

  function loadRuns() {
    if (!state.currentGroupId) return Promise.resolve(false);
    const groupId = state.currentGroupId;
    const version = runEventGen.get(groupId) || 0;
    if (runsInFlight && runsInFlight.groupId === groupId && runsInFlight.version === version) return runsInFlight.promise;
    const seq = ++runsSeq;
    runsStatus.set(groupId, "loading");
    const promise = (async () => {
      try {
        const rows = await api(`/api/groups/${groupId}/runs`);
        if (state.currentGroupId !== groupId) return false;
        if (seq !== runsSeq || version !== (runEventGen.get(groupId) || 0)) {
          // Superseded by a newer query or a live SSE event while this GET was in flight:
          // never overwrite newer state with this stale snapshot; join/re-run calibration.
          return await loadRuns();
        }
        if (!Array.isArray(rows)) throw new Error("任务列表响应异常");
        state.runs = rows;
        if (typeof isSummaryRun === "function" && rows.some(isSummaryRun)) {
          for (const r of rows) {
            if (!isSummaryRun(r)) continue;
            if (state.drafts.get(r.id)?.synthetic) removeDraft(r.id);
            if (state.members.some(m => m.active_run_id === r.id)) updateMemberRuntimeDom(r.member_id);
          }
          updateTypingBar();
        }
        runsStatus.set(groupId, "ready");
        renderWork();
        renderRuns();
        return true;
      } catch (err) {
        if (state.currentGroupId !== groupId) return false;
        if (seq !== runsSeq || version !== (runEventGen.get(groupId) || 0)) {
          return await loadRuns();
        }
        runsStatus.set(groupId, "error");
        showToast(err.message, "error");
        return false;
      } finally {
        if (runsInFlight && runsInFlight.seq === seq) runsInFlight = null;
      }
    })();
    runsInFlight = { groupId, seq, version, promise };
    return promise;
  }

  // ── Natural conversation: server-side auto batching hint (no buttons, no locks) ──
  let autoHintTimer = null;
  let pendingUnmentioned = null;
  const autoSentAt = new Map(); // per-group last auto-send timestamp (typing heartbeat window)
  let lastTypingPingAt = 0;
  const speechPrefs = new Map();
  let speechSeq = 0;
  async function finishSpeech(gid) {
    if (state.speechFinishing || autoHintBlocked()) return;
    state.speechFinishing = true;
    ++speechSeq;
    clearTimeout(autoHintTimer);
    try {
      await Promise.all([...(state.burstPosts?.get(gid) || [])]);
      if (gid !== loadedGroupId || gid !== state.currentGroupId || pendingGroupId) return;
      await api(`/api/groups/${gid}/speech-window`,{method:"POST",body:JSON.stringify({finish:true})});
    } catch(err) { showToast(err.message,"error"); }
    finally {
      state.speechFinishing = false;
      if (gid === loadedGroupId) { await refreshAutoHint(gid); focusGroupComposer(); }
    }
  }

  function autoHintBlocked() {
    const reason = state.currentGroup?.pause_reason;
    return reason === "goal_paused" || (reason === "manual" && !state.currentGroup?.admin_member_id);
  }

  function setAutoHint(visible) {
    const el = $("autoBatchHint");
    if (el) {
      el.hidden = !visible;
      el.textContent = typeof activeDrafts !== "undefined" && activeDrafts.has(state.currentGroupId) ? "等你说完…" : speechPrefs.get(state.currentGroupId)===0 ? "连发中 · 空回车让 AI 回复" : "等你补充… 空回车立即回复";
    }
  }

  async function refreshAutoHint(groupId) {
    if (state.currentGroupId !== groupId) return;
    clearTimeout(autoHintTimer);
    // A relay pause still allows owner-to-admin batches. Goal pause remains separate.
    if (autoHintBlocked()) {
      setAutoHint(false);
      return;
    }
    const seq=++speechSeq;
    let res;
    try {
      res = await api(`/api/groups/${groupId}/pending-dispatch`);
      if (seq !== speechSeq || state.currentGroupId!==groupId) return;
      if (res?.wait_seconds != null) { speechPrefs.set(groupId,res.wait_seconds); }
    } catch {
      if (state.currentGroupId === groupId) setAutoHint(false);
      return;
    }
    if (state.currentGroupId !== groupId) return;
    if (autoHintBlocked()) {
      setAutoHint(false);
      return;
    }
    const pendingAuto = Number(res?.admin_pending_count ?? res?.auto_count ?? 0) > 0;
    if (!pendingAuto) autoSentAt.delete(groupId);
    setAutoHint(pendingAuto);
    if (pendingAuto) {
      autoHintTimer = setTimeout(() => refreshAutoHint(groupId), 1200);
      return;
    }
    // Batch window closed: only now decide whether a mention-mode message woke nobody.
    if (pendingUnmentioned && pendingUnmentioned.groupId === groupId) {
      const candidate = pendingUnmentioned;
      pendingUnmentioned = null;
      checkUnmentionedAfterFlush(candidate);
    }
  }

  async function checkUnmentionedAfterFlush(candidate) {
    if (state.currentGroupId !== candidate.groupId) return;
    if ((state.currentGroup?.trigger_mode || "smart") !== "mention") return;
    try {
      const runs = await api(`/api/groups/${candidate.groupId}/runs`);
      if (state.currentGroupId !== candidate.groupId) return;
      if (Array.isArray(runs) && runs.some(r => r.trigger_msg_id === candidate.messageId)) return;
    } catch {
      return;
    }
    showUnmentionedHint(candidate.groupId, candidate.messageId, candidate.content);
  }

  function noteAutoPending(groupId) {
    autoSentAt.set(groupId, Date.now());
    if (state.currentGroupId === groupId) ++speechSeq;
    if (state.currentGroupId !== groupId) return;
    if (autoHintBlocked()) {
      setAutoHint(false);
      return;
    }
    setAutoHint(true);
    clearTimeout(autoHintTimer);
    autoHintTimer = setTimeout(() => refreshAutoHint(groupId), 2200);
  }

  function sendTypingPing() {
    const gid = state.currentGroupId;
    if (!gid || pendingGroupId || loadedGroupId !== gid) return;
    // Keep the window open while composing the next sentence.
    if (speechPrefs.get(gid)===0 || Date.now() - (autoSentAt.get(gid) || 0) > 121000) return;
    const now = Date.now();
    if (now - lastTypingPingAt < 1000) return;
    lastTypingPingAt = now;
    api(`/api/groups/${gid}/typing`, { method: "POST", body: "{}" }).catch(() => {});
  }

  async function loadAllMembers() {
    state.allMembers = await api("/api/members");
    if ($("view-contacts")?.classList.contains("active")) {
      renderContacts();
    }
    return state.allMembers;
  }

  async function loadBuiltinAvatars(force = false) {
    if (state.builtinAvatarsLoaded && !force) return state.builtinAvatars;
    try {
      const list = await api("/api/avatars-builtin");
      state.builtinAvatars = Array.isArray(list) ? list : [];
      state.builtinAvatarsLoaded = true;
    } catch {
      state.builtinAvatars = [];
    }
    return state.builtinAvatars;
  }

  async function syncMembersAfterChange() {
    const tasks = [loadAllMembers().catch(() => {})];
    const targetGroupId = state.currentGroupId;
    if (targetGroupId) {
      tasks.push(
        api(`/api/groups/${targetGroupId}/members`).then((members) => {
          if (state.currentGroupId !== targetGroupId) return;
          applyMembersUpdate(members);
        }).catch(() => {})
      );
    }
    await Promise.all(tasks);
    if ($("view-contacts")?.classList.contains("active")) renderContacts();
  }

  // ── SSE ────────────────────────────────────────────────────────────────────

  function connectSSE() {
    if (state.sse) state.sse.close();
    const es = new EventSource("/api/events");
    state.sse = es;
    const statusEl = $("sseStatus");
    let connected = false;
    es.addEventListener("connected", () => {
      if (connected || snapshots.get(loadedGroupId)?.gapCursor !== undefined) recoverMessages().catch(err => showToast("消息补拉失败：" + err.message, "error"));
      if (connected) reconcileDrafts();
      connected = true;
      statusEl.textContent = "● 已连接";
      statusEl.classList.remove("off");
    });
    es.onerror = () => {
      if (loadedGroupId) {
        const entry = snapshotFor(loadedGroupId);
        entry.gapCursor ??= entry.messages.at(-1)?.id ?? 0;
      }
      statusEl.textContent = "● 重连中";
      statusEl.classList.add("off");
    };
    es.addEventListener("message", (e) => {
      const msg = JSON.parse(e.data);
      const body = $("chatBody");
      const previousTop = body.scrollTop;
      const follow = (msg.sender_type === "human" && msg.sender_id === "user") || isChatNearBottom();
      if (msg.metadata?.run_id) {
        removeDraft(msg.metadata.run_id);
      } else if (msg.sender_type === "agent" || msg.sender_type === "error") {
        removeDraftsForMember(msg.group_id, msg.sender_id);
      }
      const entry = msg.group_id === loadedGroupId ? snapshotFor(msg.group_id) : snapshots.get(msg.group_id);
      if (entry) {
        entry.eventEpoch++;
        if (mergeMessages(entry, [msg], "add") && msg.group_id === loadedGroupId) {
          if (follow) scrollChatBottom();
          else {
            body.scrollTop = previousTop;
            $("newMessagesBtn").hidden = false;
          }
        }
      }
      scheduleGroupRefresh();
    });
    es.addEventListener("message_updated", e => {
      const msg = JSON.parse(e.data);
      const entry = msg.group_id === loadedGroupId ? snapshotFor(msg.group_id) : snapshots.get(msg.group_id);
      if (!entry) return;
      entry.eventEpoch++;
      mergeMessages(entry, [msg], "edit");
    });
    es.addEventListener("threads_changed", () => scheduleGroupRefresh());
    es.addEventListener("group_deleted", e => {
      snapshots.delete(JSON.parse(e.data).id);
      scheduleGroupRefresh();
    });
    es.addEventListener("group_updated", (e) => {
      const g = JSON.parse(e.data);
      const entry = snapshots.get(g.id);
      if (entry && (g.id === loadedGroupId || g.id === pendingGroupId)) {
        // Evict the stale snapshot without orphaning an in-flight replay or cold load.
        entry.group = null;
        entry.latestGroup = g;
        if (g.id === loadedGroupId) ++entry.requestSeq;
      } else {
        snapshots.delete(g.id);
      }
      if (g.id === state.currentGroupId) {
        setGroupTitle(g);
        const prevAdmin = state.currentGroup?.admin_member_id || null;
        const prevMode = state.currentGroup?.admin_mode || "proactive";
        const prevGoalStatus = state.currentGroup?.goal_status;
        const prevPause = state.currentGroup?.pause_reason;
        const prevBlocked = prevPause === "manual" || prevPause === "goal_paused";
        state.currentGroup = g;
        const nowBlocked = g.pause_reason === "manual" || g.pause_reason === "goal_paused";
        if (prevBlocked !== nowBlocked) refreshAutoHint(g.id);
        renderGroupHeader();
        renderGoalBanner();
        renderDecisionBanner();
        if (
          prevAdmin !== (g.admin_member_id || null) ||
          prevMode !== (g.admin_mode || "proactive") ||
          prevGoalStatus !== g.goal_status ||
          prevPause !== g.pause_reason
        ) {
          renderMembers();
          renderMessages(false);
          renderDrafts(false);
        }
      }
      scheduleGroupRefresh();
    });
    es.addEventListener("owner_updated", (e) => {
      try {
        const o = JSON.parse(e.data);
        if (o && typeof o === "object") {
          state.owner = {
            display_name: o.display_name || "群主",
            avatar_text: o.avatar_text || "主",
            color: o.color || "#0099ff",
            avatar_url: o.avatar_url || null,
          };
          renderOwnerRail();
          renderMessages(false);
        } else {
          loadOwner().then(() => renderMessages(false));
        }
      } catch {
        loadOwner().then(() => renderMessages(false));
      }
    });
    es.addEventListener("group_created", scheduleGroupRefresh);
    es.addEventListener("run_stream", (e) => {
      try {
        const d = JSON.parse(e.data);
        upsertDraft(d);
      } catch {}
    });
    es.addEventListener("member_status", (e) => {
      const d = JSON.parse(e.data);
      if (d.status === "running" && d.active_run_id) {
        if (!state.drafts.has(d.active_run_id) && !isSummaryId(d.active_run_id)) {
          upsertDraft({
            run_id: d.active_run_id,
            group_id: d.group_id,
            member_id: d.member_id,
            phase: "启动中…",
            draft_text: "",
            trace: [],
            elapsed_ms: 0, synthetic: true,
          });
        }
      } else if (d.status !== "queued") {
        removeDraftsForMember(d.group_id, d.member_id);
      }
      if (d.group_id === state.currentGroupId) {
        const m = memberById(d.member_id);
        if (m) {
          m.runtime_status = d.status;
          m.active_run_id = d.active_run_id;
          updateMemberRuntimeDom(d.member_id);
          updateTypingBar();
        }
      }
    });
    es.addEventListener("member_updated", (e) => {
      const d = JSON.parse(e.data);
      const targetGroupId = state.currentGroupId;
      clearTimeout(state.memberUpdatedTimer);
      state.memberUpdatedTimer = setTimeout(async () => {
        if ($("view-contacts")?.classList.contains("active")) {
          loadAllMembers().catch(() => {});
        }
        if (!targetGroupId || (d.group_id && d.group_id !== targetGroupId)) return;
        if (state.currentGroupId !== targetGroupId) return;
        try {
          const members = await api(`/api/groups/${targetGroupId}/members`);
          if (state.currentGroupId !== targetGroupId) return;
          applyMembersUpdate(members);
        } catch {}
      }, 150);
    });
    for (const evtName of ["member_created", "member_deleted"]) {
      es.addEventListener(evtName, () => {
        syncMembersAfterChange();
      });
    }
    es.addEventListener("run_updated", (e) => {
      let r = null;
      try {
        r = JSON.parse(e.data);
        // member_status is also emitted for silent compaction in other conversations.
        if (r?.id && r.chain_id?.startsWith("sum-") && r.trigger_msg_id == null) {
          state.summaryIds ??= new Set();
          if (!TERMINAL_RUN_STATUSES.has(r.status)) {
            state.summaryIds.add(r.id);
            if (state.summaryIds.size > 128) state.summaryIds.delete(state.summaryIds.values().next().value);
          }
        }
        if (r?.id && TERMINAL_RUN_STATUSES.has(r.status)) {
          state.summaryIds?.delete(r.id);
          removeDraft(r.id);
          stopping.delete(r.id);
        }
      } catch {}
      if (!r || !r.id || !state.currentGroupId) return;
      if (r.group_id && r.group_id !== state.currentGroupId) return;
      // Bump the per-group generation before merging: any GET that started earlier is now
      // stale and must not overwrite this live event with an older snapshot.
      runEventGen.set(state.currentGroupId, (runEventGen.get(state.currentGroupId) || 0) + 1);
      // Keep task state fresh even while the right "工作" tab is hidden: K4 smart
      // stop/relay and cancel probes depend on state.runs, not on pane visibility.
      const idx = state.runs.findIndex(x => x.id === r.id);
      if (idx >= 0) state.runs[idx] = { ...state.runs[idx], ...r };
      else state.runs = [r, ...state.runs];
      renderWork();
      renderRuns();
      loadRuns();
    });
    es.addEventListener("file_added", () => {
      if ($("view-files").classList.contains("active")) loadFiles();
    });
  }

  // ── Rendering ──────────────────────────────────────────────────────────────

  const expandedRoots = new Set(), showArchived = new Set();
  let lastRevealedThread = null;
  const threadLabel = g => g?.thread?.title || "默认会话";
  const rootId = g => g.thread?.root || g.id;
  function threadSeen(g) {
    const id = g.last_message?.id || 0;
    const key = "agent.seen." + g.id;
    try {
      const prev = localStorage.getItem(key);
      const visible = g.id === loadedGroupId && !document.hidden && document.hasFocus() &&
        $("view-chat")?.classList.contains("active");
      if (visible || (prev === null && !id)) {
        if (prev !== String(id)) localStorage.setItem(key, String(id));
        return false;
      }
      return id > Number(prev);
    } catch { return false; }
  }

  async function openThread(id) {
    switchView("chat");
    await selectGroup(id);
  }

  async function createThread(root, btn) {
    btn.disabled = true;
    try {
      const result = await api("/api/groups/" + root + "/threads", {method:"POST", body:"{}"});
      expandedRoots.add(root);
      $("globalSearchInput").value = "";
      await loadGroups();
      await openThread(result.id);
    } finally { btn.disabled = false; }
  }

  function threadMenu(g) {
    const meta = g.thread, isDefault = g.id === meta.root;
    openModal("管理会话", `
      <div class="form-field"><label for="topicName">会话名称</label>
        <input id="topicName" maxlength="60" value="${esc(meta.title)}" />
      </div>
      <div class="modal-actions">
        ${isDefault ? "" : '<button class="btn-danger" id="topicDelete">删除会话</button>'}
        ${isDefault ? "" : '<button class="mini-btn" id="topicArchive">' + (meta.archived ? "恢复" : "归档") + '</button>'}
        <button class="mini-btn" id="topicPin">${meta.pinned ? "取消置顶" : "置顶"}</button>
        <button class="btn-primary" id="topicSave">保存名称</button>
      </div>`);
    let busy = false;
    async function edit(change) {
      if (busy) return;
      if (!change && !confirm("永久删除「" + meta.title + "」及该会话的历史记录？其他会话不受影响。")) return;
      busy = true;
      try {
        if (change) await api("/api/groups/" + g.id + "/thread", {method:"PATCH",body:JSON.stringify(change)});
        else await api("/api/groups/" + g.id, {method:"DELETE"});
        closeModal();
        if ((!change || change.archived) && state.currentGroupId === g.id) await openThread(meta.root);
        if (!change) { snapshots.delete(g.id); state.composerDrafts.delete(g.id); }
        await loadGroups();
      } catch (err) { showToast(err.message, "error"); }
      finally { busy = false; }
    }
    $("topicPin").onclick = () => edit({pinned:!meta.pinned});
    $("topicSave").onclick = () => edit({title:$("topicName").value.trim()});
    $("topicName").onkeydown = e => {
      if (!e.isComposing && e.key === "Enter") { e.stopPropagation(); $("topicSave").click(); }
    };
    if (!isDefault) {
      $("topicArchive").onclick = () => edit({archived:!meta.archived});
      $("topicDelete").onclick = () => edit(null);
    }
    $("topicName").select();
  }

  function renderGroupList() {
    $("globalSearchInput").placeholder = "搜索群聊 / 会话";
    const kw = $("globalSearchInput").value.trim().toLowerCase();
    const box = $("groupList");
    // Snapshot search hits until the query changes: a reply replaces last_message.
    if (!kw) state.threadSearch = null;
    else if (state.threadSearch?.kw !== kw) {
      const hits = state.groups.filter(g =>
        [g.name,threadLabel(g),g.last_message?.content].join(" ").toLowerCase().includes(kw));
      state.threadSearch = {kw, ids:new Set(hits.map(g => g.id))};
    }
    const families = new Map();
    const order = [], gaps = new Map();
    for (const g of state.groups) {
      const root = rootId(g);
      if (!families.has(root)) families.set(root, []);
      families.get(root).push(g);
    }
    const active = state.groups.find(g => g.id === state.currentGroupId);
    // Reveal on navigation only. SSE refreshes must respect a manual collapse.
    if (active && active.id !== lastRevealedThread) {
      lastRevealedThread = active.id;
      expandedRoots.add(rootId(active));
      if (active.thread?.archived) showArchived.add(rootId(active));
    }
    if (active && $("chatGroupName")) $("chatGroupName").textContent = active.name + (active.thread ? " · " + threadLabel(active) : "");
    box.innerHTML = [...families].map(([root, rows]) => {
      const main = rows.find(g => g.id === root) || rows[0];
      const items = rows.filter(g => !kw || state.threadSearch.ids.has(g.id));
      for (const g of rows) gaps.set(g.id, order.length);
      if (!items.length) return "";
      const open = !!kw || expandedRoots.has(root);
      const archived = items.filter(g => g.thread?.archived);
      const expanded = showArchived.has(root) || !!kw;
      const unread = new Set(items.filter(threadSeen).map(g => g.id));
      const visible = open ? items.filter(g=>!g.thread?.archived)
        .sort((a,b)=>Number(!!b.thread?.pinned)-Number(!!a.thread?.pinned)) : [];
      for (const g of visible) order.push(g.id);
      for (const g of archived) gaps.set(g.id, order.length);
      const render = g => `<div class="thread-line ${g.id===state.currentGroupId ? "selected":""}" data-id="${esc(g.id)}">
        <button class="thread-link" title="${esc(threadLabel(g))}" data-op="open">
          <span class="thread-dot ${g.active_count ? "busy" : unread.has(g.id) ? "unread" : ""}"></span>
          <span class="thread-name">${g.thread?.pinned ? "↑ " : ""}${esc(threadLabel(g))}</span>
        </button>
        ${g.thread ? '<button class="thread-options" data-op="menu" aria-label="管理会话">···</button>' : ""}
      </div>`;
      return `<section class="thread-family" data-root="${esc(root)}">
        <div class="thread-head">
          <button data-op="fold" aria-expanded="${open}" title="${esc(main.name)}">
            <span class="thread-caret">${open ? "⌄" : "›"}</span>${renderGroupAvatar(main)}
            <span class="thread-name">${esc(main.name)}</span>
            ${!open && unread.size ? '<span class="thread-dot unread"></span>' : ""}
          </button>
          ${main.thread ? '<button class="thread-new" data-op="new" title="新建会话" aria-label="新建会话">＋</button>' : ""}
        </div>
        ${visible.map(render).join("")}
        ${open && archived.length ? '<button class="thread-archive" data-op="archive">'+(expanded?"收起":"已归档")+" · "+archived.length+"</button>"+(expanded?archived.map(render).join(""):"") : ""}
      </section>`;
    }).join("") || '<div class="thread-empty">没有匹配的群聊或会话</div>';
    state.knobRows = {order, gaps};
    box.onclick = async e => {
      const btn = e.target.closest("[data-op]");
      if (!btn || btn.disabled) return;
      const root = btn.closest("[data-root]").dataset.root;
      const id = btn.closest("[data-id]")?.dataset.id;
      const op = btn.dataset.op;
      try {
        if (op === "open") { expandedRoots.add(root); await openThread(id); }
        else if (op === "new") await createThread(root,btn);
        else if (op === "menu") threadMenu(state.groups.find(g=>g.id===id));
        else {
          const set = op === "fold" ? expandedRoots : showArchived;
          if (set.has(root)) set.delete(root); else set.add(root);
          renderGroupList();
        }
      } catch (err) { showToast(err.message, "error"); }
    };
    box.oncontextmenu = e => {
      const button = e.target.closest(".thread-line")?.querySelector(".thread-options");
      if (button) { e.preventDefault(); button.click(); }
    };
  }

  function renderGroupHeader() {
    const g = state.currentGroup;
    if (!g) return;
    const accessKey = ACCESS_MODES[g.access_mode] ? g.access_mode : "readonly";
    const triggerKey = TRIGGER_MODES[g.trigger_mode] ? g.trigger_mode : "smart";
    const accessMeta = ACCESS_MODES[accessKey];
    const triggerMeta = TRIGGER_MODES[triggerKey];

    const current = state.groups.find(row=>row.id===g.id);
    $("chatGroupName").textContent = g.name + (current?.thread ? " · " + threadLabel(current) : "");
    $("chatMemberCount").textContent = `(${state.members.length})`;
    $("chatRpBadge").textContent = "角色模式 · " + (RP_LABELS[g.rp_mode] || "轻度 RP");

    const composerAccess = $("composerAccessBadge");
    composerAccess.className = `mode-pill access-pill ${accessMeta.cls} composer-access-badge`;
    composerAccess.textContent = `${accessMeta.icon} ${accessMeta.label}`;
    composerAccess.title = `${accessMeta.title}（点击修改）`;

    const planner = $("planModeBtn");
    if (planner) {
      planner.hidden = typeof g.plan_mode !== "boolean";
      planner.textContent = g.plan_mode ? "退出计划模式" : "进入计划模式";
      planner.setAttribute("aria-pressed", String(!!g.plan_mode));
    }
    if (g.plan_mode) {
      composerAccess.className = "mode-pill access-pill readonly composer-access-badge";
      composerAccess.textContent = "计划 · 只读";
      composerAccess.title = "点击退出计划模式。群配置：" + accessMeta.label + "；仅本会话规划，不自动执行。";
    }
    const triggerPill = $("triggerModePill");
    triggerPill.className = `mode-pill trigger-pill ${triggerMeta.cls}`;
    triggerPill.textContent = triggerMeta.label;
    triggerPill.title = `${triggerMeta.title}（点击修改）`;
    if (triggerKey !== "mention") hideUnmentionedHint();

    const maxH = g.max_relay_hops + (g.relay_hop_offset || 0);
    const lastHop = g.relay_hop ?? "–";
    const reason = g.pause_reason || (g.paused ? "manual" : "none");
    const label = {manual:"手动暂停", waiting_user:"等待回复", goal_paused:"目标暂停", hop_limit:"已达上限"}[reason];
    const hopEl = $("chatHopBadge");
    hopEl.textContent = label ? `${label} (${lastHop}/${maxH})` : `接力 ${lastHop}/${maxH}`;
    hopEl.classList.toggle("paused", !!label);
    $("moreBtn").title = "更多群聊操作 · " + hopEl.textContent;
    $("togglePauseBtn").textContent = g.paused ? "恢复接力" : "暂停接力";
    $("togglePauseBtn").title = g.admin_member_id && reason==="manual"
      ? "仅暂停接力，仍可直接与管理员对话。点此恢复接力。" : "暂停/继续自动接力";
    $("continueRelayBtn").hidden = reason !== "hop_limit";
    $("togglePauseBtn").hidden = !["none", "manual"].includes(reason);
    syncControls();
    const nudgeBtn = $("adminNudgeBtn");
    if (nudgeBtn) {
      const adminId = g.admin_member_id || null;
      nudgeBtn.hidden = !adminId;
      if (adminId) {
        const adminMember = memberById(adminId);
        const modeText = ADMIN_MODE_LABELS[g.admin_mode || "proactive"] || "全程主动主持";
        nudgeBtn.title = `请群管理员 ${adminMember?.display_name || adminId}（${modeText}）审视进展并推进讨论`;
      }
    }
    $("rightAnnText").textContent = g.announcement || "暂无公告，点击编辑添加。";
    const wsEl = $("rightWsChip");
    if (g.workspace_path) {
      wsEl.hidden = false;
      wsEl.textContent = `${accessMeta.wsPrefix}: ${g.workspace_path}`;
    } else {
      wsEl.hidden = true;
    }
    renderGoalBanner();
    renderDecisionBanner();
  }

  function parsePendingAction(g) {
    const raw = g?.pending_action_json;
    if (!raw || typeof raw !== "string") return null;
    try {
      const obj = JSON.parse(raw);
      if (!obj || typeof obj !== "object" || !obj.id) return null;
      const expMs = obj.expires_at ? Date.parse(obj.expires_at) : NaN;
      const expired = Number.isFinite(expMs) ? Date.now() >= expMs : false;
      const remainMin = Number.isFinite(expMs) && !expired ? Math.max(1, Math.ceil((expMs - Date.now()) / 60000)) : 0;
      return { ...obj, expired, remainMin };
    } catch {
      return null;
    }
  }

  function findLatestDecisionMsgId() {
    const msgs = Array.isArray(state.messages) ? state.messages : [];
    for (let i = msgs.length - 1; i >= 0; i--) {
      const m = msgs[i];
      if (!m || m.deleted) continue;
      const meta = m.metadata || {};
      if (
        meta.goal_signal === "need_user" ||
        meta.reason === "goal_need_user" ||
        meta.reason === "restart_recovery" ||
        meta.reason === "goal_empty_loop_guard"
      ) {
        return m.id;
      }
    }
    return null;
  }

  function fillComposerWithText(text, toastMsg) {
    const ta = $("composerInput");
    if (!ta) return;
    ta.value = text;
    ta.dispatchEvent(new Event("input", { bubbles: true }));
    ta.focus();
    const len = ta.value.length;
    if (typeof ta.setSelectionRange === "function") ta.setSelectionRange(len, len);
    if (toastMsg) showToast(toastMsg, "info", 2600);
  }

  function renderDecisionBanner() {
    const banner = $("decisionBanner");
    if (!banner) return;
    const g = state.currentGroup;
    if (!g) {
      banner.hidden = true;
      banner.className = "decision-banner";
      banner.innerHTML = "";
      return;
    }
    const items = [];
    const pending = parsePendingAction(g);
    let hasExpired = false;
    if (pending) {
      if (pending.expired) hasExpired = true;
      const label = (pending.summary || pending.op || "高风险操作").trim();
      const targetMsgId = pending.requested_msg_id ? Number(pending.requested_msg_id) : null;
      const hasTargetMsg = targetMsgId && state.messages.some((m) => m.id === targetMsgId);
      const timeMeta = pending.expired
        ? "已过期"
        : pending.remainMin > 0
          ? `剩余约 ${pending.remainMin} 分钟`
          : "";
      items.push({
        kind: "action",
        tag: "高风险确认",
        sig: `act:${pending.id}:${pending.expired ? "exp" : "ok"}`,
        text: `${label}（#${pending.id}）`,
        meta: timeMeta,
        metaCls: pending.expired ? "expired" : "",
        buttons: [
          `<button type="button" class="decision-btn primary" data-dec-fill="确认 #${esc(pending.id)}"${pending.expired ? " disabled" : ""}>填入「确认 #${esc(pending.id)}」</button>`,
          `<button type="button" class="decision-btn" data-dec-fill="取消 #${esc(pending.id)}">取消</button>`,
          hasTargetMsg ? `<button type="button" class="decision-btn" data-dec-jump="${esc(targetMsgId)}">跳回原消息</button>` : "",
        ].filter(Boolean),
      });
    }
    if (g.goal_status === "waiting_user") {
      const goalText = (g.active_goal || "当前长程目标").trim();
      const targetMsgId = findLatestDecisionMsgId();
      const hasTargetMsg = targetMsgId !== null;
      items.push({
        kind: "goal",
        tag: "待拍板",
        sig: `wait:${g.goal_epoch ?? 0}:${targetMsgId ?? ""}`,
        text: `目标等待群主指示：${goalText}`,
        meta: `第 ${Number(g.goal_round ?? 0)}/${Number(g.goal_max_rounds ?? DEFAULT_GOAL_MAX_ROUNDS) || DEFAULT_GOAL_MAX_ROUNDS} 轮`,
        metaCls: "",
        buttons: [
          `<button type="button" class="decision-btn primary" data-dec-goal="resume">继续推进</button>`,
          hasTargetMsg ? `<button type="button" class="decision-btn" data-dec-jump="${esc(targetMsgId)}">跳回原消息</button>` : "",
        ].filter(Boolean),
      });
    }
    if (!items.length) {
      state.decisionLastSigByGroup.delete(g.id);
      banner.hidden = true;
      banner.className = "decision-banner";
      banner.innerHTML = "";
      return;
    }

    const sig = items.map((x) => x.sig).join("|");
    const prevSig = state.decisionLastSigByGroup.get(g.id);
    if (prevSig !== sig) {
      // Auto-expand whenever a new decision arrives or changes.
      state.decisionLastSigByGroup.set(g.id, sig);
      state.decisionCollapsedGroups.delete(g.id);
    }
    const collapsed = state.decisionCollapsedGroups.has(g.id);
    banner.hidden = false;
    banner.className = ["decision-banner", collapsed ? "is-collapsed" : "", hasExpired ? "has-expired" : ""].filter(Boolean).join(" ");

    const headSummary = collapsed
      ? items.map((x) => x.text).join(" · ")
      : `共 ${items.length} 项置顶待处理（不随消息滚动）`;
    const bodyHtml = collapsed
      ? ""
      : `<div class="decision-items">${items.map((x) => `
          <div class="decision-item">
            <span class="decision-item-tag ${esc(x.kind)}">${esc(x.tag)}</span>
            <span class="decision-item-text" title="${esc(x.text)}">${esc(x.text)}</span>
            ${x.meta ? `<span class="decision-item-meta ${esc(x.metaCls)}">${esc(x.meta)}</span>` : ""}
            <div class="decision-item-actions">${x.buttons.join("")}</div>
          </div>`).join("")}</div>`;

    banner.innerHTML = `
      <div class="decision-banner-head">
        <span class="decision-title-pill">⚠️ 待群主拍板 (${items.length})</span>
        <span class="decision-head-summary" title="${esc(headSummary)}">${esc(headSummary)}</span>
        <button type="button" class="decision-collapse-btn" data-dec-toggle="1">${collapsed ? "展开" : "折叠"}</button>
      </div>
      ${bodyHtml}`;

    const toggleBtn = banner.querySelector("[data-dec-toggle]");
    if (toggleBtn) {
      toggleBtn.addEventListener("click", () => {
        if (state.decisionCollapsedGroups.has(g.id)) state.decisionCollapsedGroups.delete(g.id);
        else state.decisionCollapsedGroups.add(g.id);
        renderDecisionBanner();
      });
    }
    banner.querySelectorAll("[data-dec-fill]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const text = btn.dataset.decFill || "";
        fillComposerWithText(text, `已填入「${text}」，核对后按回车发送`);
      });
    });
    banner.querySelectorAll("[data-dec-jump]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const msgId = btn.dataset.decJump;
        if (msgId) jumpToMessage(msgId);
      });
    });
    banner.querySelectorAll("[data-dec-goal]").forEach((btn) => {
      btn.addEventListener("click", () => controlGoal(btn.dataset.decGoal, btn));
    });
  }

  function renderGoalBanner() {
    const banner = $("goalBanner");
    if (!banner) return;
    const g = state.currentGroup;
    const goalText = (g?.active_goal || "").trim();
    const status = g?.goal_status || "idle";
    if (!g || !goalText || status === "idle") {
      banner.hidden = true;
      banner.className = "goal-banner";
      banner.innerHTML = "";
      return;
    }
    const meta = GOAL_STATUS_META[status] || GOAL_STATUS_META.paused;
    const round = Number(g.goal_round ?? 0);
    const maxRounds = Number(g.goal_max_rounds ?? DEFAULT_GOAL_MAX_ROUNDS) || DEFAULT_GOAL_MAX_ROUNDS;
    const summaryText = (g.goal_summary || "").trim();
    const tooltip = summaryText ? `${goalText}\n\n进展摘要：${summaryText}` : goalText;
    const buttons = [];
    if (status === "running") {
      buttons.push(`<button type="button" class="goal-ctl-btn pause" data-goal-action="pause">暂停</button>`);
    } else if (status === "paused" || status === "waiting_user") {
      buttons.push(`<button type="button" class="goal-ctl-btn resume" data-goal-action="resume">继续</button>`);
    }
    buttons.push(`<button type="button" class="goal-ctl-btn extend" data-goal-action="extend" title="追加 ${GOAL_EXTEND_STEP} 轮预算">+${GOAL_EXTEND_STEP} 轮</button>`);
    if (status !== "done") {
      buttons.push(`<button type="button" class="goal-ctl-btn done" data-goal-action="done" title="标记目标已完成">完工</button>`);
    }
    buttons.push(`<button type="button" class="goal-ctl-btn clear" data-goal-action="clear" title="清空当前目标">清空</button>`);

    banner.className = `goal-banner status-${meta.cls}`;
    banner.hidden = false;
    banner.innerHTML = `
      <span class="goal-status-pill ${esc(meta.cls)}"><span class="goal-status-dot" aria-hidden="true"></span>${esc(meta.label)}</span>
      <span class="goal-banner-text" title="${esc(tooltip)}">${esc(goalText)}</span>
      <span class="goal-progress-chip">第 ${esc(round)}/${esc(maxRounds)} 轮</span>
      <div class="goal-banner-actions">${buttons.join("")}</div>`;

    banner.querySelectorAll("[data-goal-action]").forEach((btn) => {
      btn.addEventListener("click", () => controlGoal(btn.dataset.goalAction, btn));
    });
  }

  async function controlGoal(action, triggerBtn = null) {
    if (!state.currentGroupId || !action) return;
    if (action === "clear" && !confirm("确定清空当前长程目标？")) return;
    const targetGroupId = state.currentGroupId;
    const banner = $("goalBanner");
    const allBtns = banner ? [...banner.querySelectorAll("button")] : [];
    allBtns.forEach((b) => { b.disabled = true; });
    try {
      const payload = action === "extend" ? { action, add_rounds: GOAL_EXTEND_STEP } : { action };
      const updated = await api(`/api/groups/${targetGroupId}/goal/control`, {
        method: "POST",
        body: JSON.stringify(payload),
      });
      if (updated && typeof updated === "object" && state.currentGroupId === targetGroupId) {
        state.currentGroup = updated;
        renderGroupHeader();
      }
      loadGroups().catch(() => {});
      const toastMap = {
        pause: "已暂停目标推进",
        resume: "已恢复目标推进",
        extend: `已追加 +${GOAL_EXTEND_STEP} 轮预算`,
        done: "已标记目标完工",
        clear: "已清空当前目标",
      };
      if (toastMap[action]) showToast(toastMap[action], "success");
    } catch (err) {
      showToast(`目标操作失败：${err.message}`, "error");
      allBtns.forEach((b) => { b.disabled = false; });
      if (triggerBtn) triggerBtn.disabled = false;
    }
  }

  function renderMentionChipBar() {
    const bar = $("mentionChipBar");
    if (!bar) return;
    const enabledMembers = state.members.filter((m) => m.effective_enabled);
    const chips = [
      `<button type="button" class="mention-chip all-chip" data-chip-mention="all" title="@all 触发所有启用成员"><span class="chip-dot" style="background:#0099ff"></span><span>@all</span><span class="chip-sub">全员</span></button>`,
      ...enabledMembers.map((m) => {
        const dotColor = m.color || "#0099ff";
        return `<button type="button" class="mention-chip" data-chip-mention="${esc(m.id)}" title="点击插入 @${esc(m.id)}（${esc(m.display_name)}）"><span class="chip-dot" style="background:${esc(dotColor)}"></span><span>@${esc(m.id)}</span></button>`;
      }),
    ];
    bar.innerHTML = chips.join("");
    bar.querySelectorAll("[data-chip-mention]").forEach((btn) => {
      btn.addEventListener("click", () => insertMentionAtCursor(btn.dataset.chipMention));
    });
  }

  function isSummaryRun(run) {
    return run?.trigger_msg_id == null && run?.chain_id?.startsWith("sum-");
  }

  function isSummaryId(id) {
    return !!id && (state.summaryIds?.has(id) || isSummaryRun(state.runs.find(r => r.id === id)));
  }

  function memberStatusSubText(member) {
    if (isSummaryId(member.active_run_id)) return member.runtime_status === "queued" ? "摘要排队中" : "正在整理摘要";
    const statusCls = member.runtime_status || "idle";
    const modelTxt = member.adapter_type === "mcp_live" ? "MCP 活会话" : (member.effective_model || "默认模型");
    return `${STATUS_LABELS[statusCls] || statusCls} · ${modelTxt}`;
  }

  function renderMembers() {
    renderWork();
    const activeCount = state.members.filter((m) => m.effective_enabled).length;
    $("rightMemberTitle").textContent = `群成员 ${activeCount}/${state.members.length}`;
    $("memberList").innerHTML = state.members.map((m) => {
      const statusCls = m.runtime_status || "idle";
      return `
        <div class="member-row" data-mid="${esc(m.id)}" style="opacity:${m.effective_enabled ? 1 : 0.48}">
          <div class="msg-avatar-wrap">
            ${renderAvatar(m, "avatar-sm")}
            <span class="status-dot ${esc(statusCls)}"></span>
          </div>
          <div class="member-row-info">
            <div class="member-row-top">
              <span class="member-row-name">${esc(m.display_name)}</span>
              ${renderAdminBadge(m.id)}
              <span class="qq-title-badge" style="background:${esc(m.color)}">${esc(m.effective_group_title || "群友")}</span>
            </div>
            <div class="member-row-sub">${esc(memberStatusSubText(m))}</div>
          </div>
        </div>`;
    }).join("");
    $("memberList").querySelectorAll(".member-row").forEach((el) => {
      el.addEventListener("click", () => openMemberProfile(el.dataset.mid));
    });
    renderMentionChipBar();
  }

  function updateMemberRuntimeDom(memberId) {
    const m = memberById(memberId);
    if (!m) return;
    const list = $("memberList");
    const row = list?.querySelector?.(`.member-row[data-mid="${CSS.escape(memberId)}"]`);
    if (!row) {
      renderMembers();
      return;
    }
    const statusCls = m.runtime_status || "idle";
    const dot = row.querySelector(".status-dot");
    if (dot) dot.className = `status-dot ${statusCls}`;
    const sub = row.querySelector(".member-row-sub");
    if (sub) sub.textContent = memberStatusSubText(m);
    renderWork();
  }

  function refreshMemberProfileRows(changedIds) {
    const ids = new Set((changedIds || []).filter(Boolean));
    if (!ids.size) return;
    const list = state.messages || [];
    for (let i = 0; i < list.length; i++) {
      if (!ids.has(list[i].sender_id)) continue;
      if ($("msg-" + list[i].id)) replaceMessageRow(i);
    }
  }

  function applyMembersUpdate(members) {
    const old = new Map((state.members || []).map(m => [m.id, JSON.stringify(m)]));
    const nextIds = new Set((members || []).map(m => m.id));
    const changedIds = [];
    for (const id of old.keys()) if (!nextIds.has(id)) changedIds.push(id);
    for (const m of (members || [])) {
      if (!old.has(m.id) || old.get(m.id) !== JSON.stringify(m)) changedIds.push(m.id);
    }
    state.members = members;
    renderGroupHeader();
    renderMembers();
    refreshMemberProfileRows(changedIds);
  }

  function renderPinnedStrip() {
    state.pinnedList = state.messages.filter((m) => m.pinned && !m.deleted);
    if (!state.pinnedList.length) {
      $("pinnedStrip").hidden = true;
      return;
    }
    state.pinnedIndex = state.pinnedIndex % state.pinnedList.length;
    const p = state.pinnedList[state.pinnedIndex];
    $("pinnedStrip").hidden = false;
    $("pinnedText").textContent = `${p.sender_id}: ${p.content.replace(/\n/g, " ").slice(0, 90)}`;
    $("pinnedNextBtn").hidden = state.pinnedList.length <= 1;
  }

  function renderAttachmentsHtml(atts) {
    if (!atts || !atts.length) return "";
    const imgs = [];
    const cards = [];
    for (const a of atts) {
      const isImg = (a.extracted_meta?.is_image || a.mime_type?.startsWith("image/")) && !a.original_name.toLowerCase().endsWith(".svg");
      if (isImg && a.thumb_path) {
        imgs.push(`<img class="att-img-only" src="/api/files/${esc(a.id)}/thumb" data-full="/api/files/${esc(a.id)}/download" title="${esc(a.original_name)}" />`);
      } else {
        const srcTag = a.source_type === "local_ref" ? "本机路径" : "群文件";
        const ext = a.original_name.match(/\.([a-z0-9]{1,8})$/i)?.[1]?.toLowerCase() || "";
        const tone = ({pdf:"red",xlsx:"green",csv:"green",docx:"blue",pptx:"orange"})[ext] || "plain";
        const native = /^(pdf|docx|xlsx|pptx|png|jpg|jpeg|webp|gif|txt|log|json|md)$/i.test(ext) ||
          (typeof sourceFile !== "undefined" && sourceFile.test(a.original_name));
        const local = typeof location === "undefined" || ["127.0.0.1","localhost","[::1]"].includes(location.hostname);
        const direct = native && local;
        cards.push(`
          <div class="att-card" data-att-id="${esc(a.id)}" data-tone="${esc(tone)}">
            <button type="button" class="file-primary" ${direct ? `data-open-att="${esc(a.id)}" data-name="${esc(a.original_name)}"` : `data-preview-att="${esc(a.id)}"`} title="${direct ? "打开文件" : "预览"}：${esc(a.original_name)}">
              <svg class="file-mark" viewBox="0 0 32 38" aria-hidden="true">
                <path fill="currentColor" d="M5 1h15l10 10v22a4 4 0 0 1-4 4H5a4 4 0 0 1-4-4V5a4 4 0 0 1 4-4Z"/>
                <path fill="#fff" opacity=".44" d="M20 1v7a3 3 0 0 0 3 3h7Z"/>
                <path fill="none" stroke="white" stroke-width="1.65" stroke-linejoin="round" stroke-linecap="round" d="${tone === "green" ? "M8 16h15v13H8zM8 20h15M8 24.5h15M13 16v13" : "M8 17h15M8 22h15M8 27h9"}"/>
              </svg>
              <span class="att-info">
                <span class="att-name">${esc(a.original_name)}</span>
                <span class="att-sub">${esc(ext.toUpperCase() || srcTag)}　${fmtSize(a.size_bytes)}</span>
              </span>
            </button>
            ${direct ? `<button type="button" class="file-secondary" data-preview-att="${esc(a.id)}" title="预览" aria-label="预览"><svg viewBox="0 0 20 20" aria-hidden="true"><path d="M1.5 10Q10-3 18.5 10Q10 23 1.5 10Z"/><circle cx="10" cy="10" r="2.7"/></svg></button>` : ""}
            ${local ? `<button type="button" class="file-secondary" data-reveal-att="${esc(a.id)}" title="📂 打开所在文件夹" aria-label="打开所在文件夹"><svg viewBox="0 0 20 20" aria-hidden="true"><path d="M2 15V5a1 1 0 0 1 1-1h5l2 2h7a1 1 0 0 1 1 1v8a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1ZM2 8h16"/></svg></button>` : ""}
          </div>`);
      }
    }
    return imgs.join("") + (cards.length ? `<div class="att-list">${cards.join("")}</div>` : "");
  }

  function dividerHtml(msg, prev) {
    const delta = Date.parse(msg.created_at) - (prev ? Date.parse(prev.created_at) : 0);
    return delta > 300000 ? `<div class="time-divider" data-divider-for="${msg.id}">${fmtTime(msg.created_at)}</div>` : "";
  }

  function messageHtml(msg) {
    if (msg.msg_type === "system") {
      return `<div class="sys-pill" id="msg-${msg.id}" data-msg-id="${msg.id}">${renderMarkdown(msg.content)}</div>`;
    }
    if (msg.msg_type === "summary") {
      return `<div class="sys-pill summary" id="msg-${msg.id}" data-msg-id="${msg.id}"><strong>📋 阶段性群总结（${esc(msg.sender_id)}）</strong><div style="margin-top:6px">${renderMarkdown(msg.content)}</div></div>`;
    }
    const isMe = msg.sender_type === "human";
    const isErr = msg.sender_type === "error" || msg.msg_type === "error";
    const member = isMe ? null : memberById(msg.sender_id);
    const avatarHtml = isMe
      ? `<div class="msg-avatar-wrap" data-owner-profile="1" title="点击编辑群主资料卡片">${renderOwnerAvatar()}</div>`
      : `<div class="msg-avatar-wrap" data-profile="${esc(msg.sender_id)}">${renderAvatar(member)}</div>`;
    const nick = isMe ? (state.owner?.display_name || "群主") : (member?.display_name || msg.sender_id);
    const adminBadge = (!isMe) ? renderAdminBadge(msg.sender_id) : "";
    const badge = (!isMe && member?.effective_group_title)
      ? `<span class="qq-title-badge" style="background:${esc(member.color)}">${esc(member.effective_group_title)}</span>` : "";
    const channelChip = msg.metadata?.channel === "plan"
      ? '<span class="model-chip" title="仅为方案，尚未执行">计划 · 未执行</span>'
      : msg.metadata?.channel === "control"
      ? '<span class="model-chip" title="只读限制仅适用于此条管理回复，不改变群权限">管理 · 只读</span>' : "";
    const modelChip = (!isMe && msg.metadata?.model_used) ? `<span class="model-chip">${esc(msg.metadata.model_used)}</span>` : "";
    const editedTag = msg.edited_at ? `<span class="hop-chip">(已编辑)</span>` : "";
    const pinTag = msg.pinned ? `<span class="hop-chip">📌</span>` : "";
    const quoteHtml = msg.reply_to_preview
      ? `<div class="quote-box" data-jump="${msg.reply_to_preview.id}">${esc(msg.reply_to_preview.sender_id)}: ${esc(msg.reply_to_preview.preview)}</div>` : "";
    const retrySt = msg.metadata?.run_id ? getRetryButtonState(msg.metadata.run_id, "重试") : null;
    const errActions = isErr && msg.metadata?.run_id
      ? `<div class="err-actions"><button data-retry="${esc(msg.metadata.run_id)}" ${retrySt.disabled ? "disabled" : ""}>${esc(retrySt.label)}</button><button data-view-run="${esc(msg.metadata.run_id)}">查看详情</button></div>` : "";
    const goalSignal = !msg.deleted ? msg.metadata?.goal_signal : null;
    const goalSignalHtml = goalSignal === "done"
      ? `<div class="goal-signal-wrap"><span class="goal-signal-badge done">🎯 目标已达成</span></div>`
      : goalSignal === "need_user"
        ? `<div class="goal-signal-wrap"><span class="goal-signal-badge need_user">🙋 等待群主拍板</span></div>`
        : "";
    const rowCls = ["msg-row", isMe ? "me" : "", isErr ? "error" : "", msg.deleted ? "recalled" : ""].filter(Boolean).join(" ");
    return `
      <div class="${rowCls}" id="msg-${msg.id}" data-msg-id="${msg.id}">
        ${avatarHtml}
        <div class="msg-col">
          <div class="msg-meta">
            ${isMe ? `${pinTag}${editedTag}<span class="msg-nick">${esc(nick)}</span>` : `<span class="msg-nick">${esc(nick)}</span>${adminBadge}${badge}${modelChip}${channelChip}${editedTag}${pinTag}`}
          </div>
          <div class="bubble" data-bubble-id="${msg.id}">
            ${msg.deleted ? "" : renderHistoricalTraceBoxHtml(msg.metadata?.trace, msg.id)}
            ${renderMarkdown(msg.content)}
            ${msg.deleted ? "" : renderAttachmentsHtml(msg.attachments)}
            ${goalSignalHtml}
            ${msg.deleted ? "" : renderChoiceCard(msg)}
            ${errActions}
          </div>
          ${quoteHtml}
        </div>
      </div>`;
  }

  // ── Owner decision cards ([[CHOICES]]) + 4KMCH knob/wheel takeover ────────
  const choiceSelected = new Map();
  const choiceSkipped = new Set();
  const choiceSubmitting = new Set();
  let choiceFocus = null;

  function normalizeChoices(raw) {
    if (!Array.isArray(raw)) return [];
    const out = [];
    for (const item of raw) {
      const label = typeof item === "string" ? item : String(item?.label ?? item?.reply ?? "");
      const reply = typeof item === "string" ? item : String(item?.reply ?? item?.label ?? "");
      if (label.trim() && reply.trim()) {
        out.push({ label: label.trim().slice(0, 60), reply: reply.trim().slice(0, 60) });
      }
      if (out.length >= 8) break;
    }
    return out;
  }

  function choiceGroupWaiting() {
    const g = state.currentGroup || {};
    if (g.goal_status === "waiting_user" || g.pause_reason === "waiting_user") return true;
    // Goal finished (active_goal is kept for history): new owner-choice cards are actionable.
    if (g.goal_status === "done") return true;
    // Non-goal chats can still ask the owner with [[CHOICES]]: keep those cards actionable
    // instead of rendering disabled dead buttons. Running/paused goals require waiting_user.
    if (g.active_goal) return false;
    return ["idle", ""].includes(g.goal_status || "");
  }

  function isChoiceLocked(msg) {
    if (choiceSelected.has(msg.id)) return true;
    if (!choiceGroupWaiting()) return true;
    return (state.messages || []).some(x => !x.deleted && x.sender_type === "human" && x.id > msg.id);
  }

  function activeChoiceMessage() {
    if (!state.currentGroupId || pendingGroupId || loadedGroupId !== state.currentGroupId) return null;
    if (!choiceGroupWaiting()) return null;
    const msgs = state.messages || [];
    for (let i = msgs.length - 1; i >= 0; i--) {
      const m = msgs[i];
      if (m.deleted || !normalizeChoices(m.metadata?.choices).length) continue;
      if (msgs.some(x => !x.deleted && x.sender_type === "human" && x.id > m.id)) return null;
      if (choiceSelected.has(m.id) || choiceSkipped.has(m.id)) return null;
      return m;
    }
    return null;
  }

  function renderChoiceCard(msg) {
    if (msg.deleted) return "";
    const choices = normalizeChoices(msg.metadata?.choices);
    if (!choices.length) return "";
    const selectedIdx = choiceSelected.has(msg.id) ? choiceSelected.get(msg.id) : -1;
    const locked = isChoiceLocked(msg);
    const openMsg = activeChoiceMessage();
    const isOpen = !!openMsg && openMsg.id === msg.id;
    const activeIdx = !locked && isOpen
      ? (choiceFocus && choiceFocus.msgId === msg.id ? choiceFocus.index : 0)
      : -1;
    const buttons = choices.map((c, idx) => {
      const active = idx === activeIdx;
      const chosen = selectedIdx === idx;
      return `<button type="button" class="choice-btn${idx === 0 ? " is-recommended" : ""}${active ? " is-active" : ""}${chosen ? " is-chosen" : ""}" data-choice-msg="${msg.id}" data-choice-idx="${idx}" role="option" aria-selected="${active}" ${locked ? "disabled" : ""}><span class="choice-label">${chosen ? "✓ 已选 · " : ""}${esc(c.label)}</span>${idx === 0 ? '<span class="choice-rec">推荐</span>' : ""}</button>`;
    }).join("");
    const customActive = activeIdx === choices.length;
    const custom = `<button type="button" class="choice-btn choice-custom${customActive ? " is-active" : ""}" data-choice-custom="${msg.id}" role="option" aria-selected="${customActive}" ${locked ? "disabled" : ""}>✏️ 自定义输入…</button>`;
    return `<div class="choice-card${locked ? " is-locked" : ""}" data-choice-card="${msg.id}" role="listbox" aria-label="群主拍板选项">${buttons}${custom}</div>`;
  }

  function ensureChoiceFocus() {
    const msg = activeChoiceMessage();
    if (!msg) { choiceFocus = null; return null; }
    const total = normalizeChoices(msg.metadata.choices).length + 1; // options + custom input
    if (!choiceFocus || choiceFocus.msgId !== msg.id || choiceFocus.groupId !== state.currentGroupId) {
      choiceFocus = { groupId: state.currentGroupId, msgId: msg.id, index: 0 };
    }
    choiceFocus.index = ((choiceFocus.index % total) + total) % total;
    return { msg, focus: choiceFocus, total };
  }

  function applyChoiceHighlight() {
    const info = ensureChoiceFocus();
    if (typeof document === "undefined" || !document.querySelectorAll) return;
    for (const card of document.querySelectorAll(".choice-card")) {
      const mid = Number(card.dataset?.choiceCard);
      const buttons = card.querySelectorAll("[data-choice-idx],[data-choice-custom]");
      buttons.forEach((btn, idx) => {
        const on = !!info && info.msg.id === mid && idx === info.focus.index && !btn.disabled;
        btn.classList?.toggle("is-active", on);
        btn.setAttribute?.("aria-selected", on ? "true" : "false");
      });
    }
  }

  function choiceTakeoverContext() {
    if (!state.currentGroupId || pendingGroupId || loadedGroupId !== state.currentGroupId) return null;
    const view = $("view-chat");
    if (view && !view.classList.contains("active")) return null;
    if ($("modalBackdrop") && !$("modalBackdrop").hidden) return null;
    if ($("inGroupSearchStrip") && !$("inGroupSearchStrip").hidden) return null;
    if (pickerState && pickerState.open) return null;
    const msg = activeChoiceMessage();
    if (!msg) return null;
    const input = $("composerInput");
    if (input && String(input.value || "").trim()) return null; // text draft wins over takeover
    const attachments = state.pendingAttachments;
    if (Array.isArray(attachments) && attachments.length) return null; // staged files win too
    if (state.replyTo) return null; // quote target is part of the draft
    return msg;
  }

  function moveChoiceFocus(delta) {
    const info = ensureChoiceFocus();
    if (!info) return;
    info.focus.index = (info.focus.index + delta + info.total) % info.total;
    applyChoiceHighlight();
  }

  async function selectChoice(msgId, idx) {
    const msg = (state.messages || []).find(m => m.id === msgId);
    if (!msg || msg.deleted) return;
    const choices = normalizeChoices(msg.metadata?.choices);
    const choice = choices[idx];
    if (!choice) return;
    if (choiceSelected.has(msgId) || choiceSubmitting.has(msgId) || isChoiceLocked(msg)) return;
    const gid = state.currentGroupId;
    if (!gid) return;
    choiceSubmitting.add(msgId);
    try {
      const res = await api(`/api/groups/${gid}/messages`, {
        method: "POST",
        body: JSON.stringify({ sender_id: "user", sender_type: "human", content: choice.reply, reply_to_id: msgId }),
      });
      choiceSelected.set(msgId, idx);
      choiceSkipped.delete(msgId);
      if (choiceFocus && choiceFocus.msgId === msgId) choiceFocus = null;
      reportPostWarning(res);
      lockChoiceCardDom(msgId, idx);
      applyChoiceHighlight();
    } catch (err) {
      showToast("发送选项失败：" + err.message, "error");
    } finally {
      choiceSubmitting.delete(msgId);
    }
  }

  function lockChoiceCardDom(msgId, idx) {
    if (typeof document === "undefined" || !document.querySelector) return;
    const card = document.querySelector(`.choice-card[data-choice-card="${msgId}"]`);
    if (!card) return;
    card.classList?.add("is-locked");
    card.querySelectorAll(".choice-btn").forEach((btn, i) => {
      btn.disabled = true;
      btn.classList?.remove("is-active");
      btn.setAttribute?.("aria-selected", "false");
      if (i === idx) {
        btn.classList?.add("is-chosen");
        const labelEl = btn.querySelector?.(".choice-label");
        if (labelEl) {
          labelEl.textContent = "✓ 已选 · " + String(labelEl.textContent || "").replace(/^✓ 已选 · /, "");
        }
      }
    });
  }

  function chooseCustomInput(msgId) {
    const msg = (state.messages || []).find(m => m.id === msgId);
    if (!msg || isChoiceLocked(msg)) return;
    choiceSkipped.add(msgId); // exit knob takeover so the composer draft path wins
    choiceFocus = null;
    applyChoiceHighlight();
    focusGroupComposer();
  }

  function activateChoiceFocus() {
    const info = ensureChoiceFocus();
    if (!info) return;
    const { msg, focus } = info;
    const choices = normalizeChoices(msg.metadata.choices);
    if (focus.index >= choices.length) {
      // "自定义输入…" selected: exit takeover (knob returns to group switching) and focus composer.
      chooseCustomInput(msg.id);
      return;
    }
    selectChoice(msg.id, focus.index);
  }

  // Keep native find, selection and jump targets. Skip layout/paint off screen
  // only after measuring the real height (variable code blocks and images).
  let historySizer;
  function observeHistory(rows) {
    if (typeof IntersectionObserver !== "function" || !globalThis.CSS?.supports?.("content-visibility", "auto")) return;
    historySizer ??= new IntersectionObserver(entries => {
      for (const { target, boundingClientRect } of entries) {
        if (!target.isConnected || !boundingClientRect.height) continue;
        historySizer.unobserve(target);
        target.style.containIntrinsicBlockSize = "auto " + boundingClientRect.height + "px";
        target.style.contentVisibility = "auto";
      }
    });
    for (const m of rows) {
      const row = $("msg-" + m.id);
      if (row?.classList.contains("msg-row")) historySizer.observe(row);
    }
  }

  function renderMessages(scrollBottom) {
    historySizer?.disconnect();
    renderPinnedStrip();
    $("messageStream").innerHTML = state.messages.map((msg, i) =>
      dividerHtml(msg, state.messages[i - 1]) + messageHtml(msg)).join("");
    observeHistory(state.messages);
    applyChoiceHighlight();
    if (scrollBottom) scrollChatBottom();
  }

  function syncDivider(index) {
    const msg = state.messages[index];
    if (!msg) return;
    const row = $("msg-" + msg.id);
    if (row.previousElementSibling?.dataset.dividerFor === String(msg.id)) row.previousElementSibling.remove();
    row.insertAdjacentHTML("beforebegin", dividerHtml(msg, state.messages[index - 1]));
  }

  function appendMessageRow(index) {
    const next = state.messages[index + 1];
    const html = messageHtml(state.messages[index]);
    if (next) {
      const row = $("msg-" + next.id);
      const before = row.previousElementSibling?.dataset.dividerFor ? row.previousElementSibling : row;
      before.insertAdjacentHTML("beforebegin", html);
    } else {
      $("messageStream").insertAdjacentHTML("beforeend", html);
    }
    observeHistory([state.messages[index]]);
    syncDivider(index);
    syncDivider(index + 1);
    applyChoiceHighlight();
  }

  function replaceMessageRow(index) {
    const msg = state.messages[index];
    const oldRow = $("msg-" + msg.id);
    historySizer?.unobserve(oldRow);
    oldRow.outerHTML = messageHtml(msg);
    observeHistory([msg]);
    syncDivider(index);
    syncDivider(index + 1);
    applyChoiceHighlight();
  }

  function bindMessageStream() {
    const stream = $("messageStream");
    stream.addEventListener("contextmenu", e => {
      const el = e.target.closest("[data-bubble-id]");
      if (!el) return;
      e.preventDefault();
      state.contextMsg = state.messages.find(m => m.id === Number(el.dataset.bubbleId)) || null;
      if (!state.contextMsg) return;
      const menu = $("msgContextMenu");
      menu.hidden = false;
      menu.style.left = `${Math.min(e.clientX, Math.max(0, window.innerWidth - menu.offsetWidth - 4))}px`;
      menu.style.top = `${Math.min(e.clientY, Math.max(0, window.innerHeight - menu.offsetHeight - 4))}px`;
    });
    stream.addEventListener("toggle", e => {
      const det = e.target.closest("details[data-trace-msg-id]");
      if (!det) return;
      const mid = Number(det.dataset.traceMsgId);
      const listEl = det.querySelector(".trace-list");
      if (det.open) {
        state.openMsgTraces.add(mid);
        if (listEl && listEl.dataset.filled !== "1") {
          const msg = (state.messages || []).find(m => m.id === mid);
          const trace = normalizeTrace(msg?.metadata?.trace);
          listEl.innerHTML = trace.length ? renderTraceStepsHtml(trace) : "";
          listEl.dataset.filled = "1";
        }
      } else {
        state.openMsgTraces.delete(mid);
        if (listEl) {
          listEl.innerHTML = "";
          delete listEl.dataset.filled;
        }
      }
    }, true);
    stream.addEventListener("error", (e) => {
      const img = e.target;
      if (!img || !img.classList || !img.classList.contains("md-img")) return;
      const src = img.dataset.mdImg || img.getAttribute("src") || "";
      const link = document.createElement("a");
      link.className = "md-link md-img-failed";
      link.href = src;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = "图片加载失败，点此打开";
      img.replaceWith(link);
    }, true);
    // Shared by final messages, in-progress drafts, the cabinet and preview.
    document.addEventListener("click", async e => {
      const b = e.target.closest(".md-file button,[data-open-att],[data-preview-att],[data-reveal-att]");
      if (!b || b.disabled) return;
      const d = b.dataset;
      try {
        if (d.openPath) await localFileAction({path:d.openPath}, d.openPath, d.line);
        else if (d.revealPath) await revealLocal({path:d.revealPath});
        else if (d.copyPath) {
          await navigator.clipboard.writeText(d.copyPath);
          showToast("已复制路径", "success");
        } else if (d.openAtt) await localFileAction({att_id:d.openAtt}, d.name);
        else if (d.previewAtt) await openFilePreview(d.previewAtt);
        else if (d.revealAtt) await revealLocal({att_id:d.revealAtt});
      } catch (err) { showToast(err.message, "error"); }
    });
    stream.addEventListener("click", async e => {
      if (e.target.closest(".md-file,.att-card button")) return;
      const el = e.target.closest("[data-owner-profile],[data-profile],[data-jump],[data-retry],[data-view-run],.att-card,.att-img-only,.md-img,.copy-code-btn,[data-choice-custom],.choice-btn[data-choice-idx]");
      if (!el) return;
      const data = el.dataset;
      if (data.ownerProfile) openOwnerProfileModal();
      else if (data.profile) openMemberProfile(data.profile);
      else if (data.jump) jumpToMessage(Number(data.jump));
      else if (data.retry) triggerRetry(data.retry);
      else if (data.viewRun) openRunModal(data.viewRun);
      else if (el.matches("[data-choice-custom]")) {
        if (!el.disabled) chooseCustomInput(Number(el.dataset.choiceCustom));
      }
      else if (el.matches(".choice-btn[data-choice-idx]")) {
        if (!el.disabled) await selectChoice(Number(el.dataset.choiceMsg), Number(el.dataset.choiceIdx));
      }
      else if (el.matches(".md-img")) {
        $("lightboxImg").src = data.mdImg;
        $("lightbox").hidden = false;
      }
      else if (el.matches(".att-card")) openFilePreview(data.attId);
      else if (el.matches(".att-img-only")) {
        $("lightboxImg").src = data.full;
        $("lightbox").hidden = false;
      } else {
        try {
          await navigator.clipboard.writeText(el.nextElementSibling?.textContent || "");
          el.textContent = "已复制";
          setTimeout(() => (el.textContent = "复制"), 1200);
        } catch (err) { showToast(err.message, "error"); }
      }
    });
    stream.addEventListener("wheel", (e) => {
      const card = e.target && e.target.closest ? e.target.closest(".choice-card") : null;
      if (!card) return;
      const openMsg = choiceTakeoverContext();
      if (!openMsg || openMsg.id !== Number(card.dataset.choiceCard)) return;
      e.preventDefault();
      moveChoiceFocus((e.deltaY || 0) >= 0 ? 1 : -1);
    }, { passive: false });
  }

  // ── Live Streaming Draft Bubbles ───────────────────────────────────────────

  // SSE deltas can be lost when Edge sleeps. A missing row in the capped
  // /runs list is not proof of completion: check that exact id separately.
  const checkingDrafts = new Set();
  async function reconcileDrafts() {
    const gid = loadedGroupId;
    if (!gid || gid !== state.currentGroupId || document.hidden || checkingDrafts.has(gid)) return;
    const pending = new Set();
    for (const d of state.drafts.values()) if (d.group_id === gid) pending.add(d.run_id);
    for (const m of state.members) {
      if (m.active_run_id && ["running","queued"].includes(m.runtime_status)) pending.add(m.active_run_id);
    }
    for (const r of state.runs) if (r.group_id === gid && activeRun(r)) pending.add(r.id);
    if (!pending.size) return;
    checkingDrafts.add(gid);
    try {
      const rows = await api("/api/groups/" + gid + "/runs");
      if (!Array.isArray(rows)) return;
      const byId = new Map(rows.map(r => [r.id,r]));
      const done = new Map();
      for (const id of pending) {
        if (gid !== loadedGroupId) return;
        let run = byId.get(id);
        if (!run) {
          try { run = await api("/api/runs/" + encodeURIComponent(id)); }
          catch { continue; } // Offline or unavailable: do not hide working agents.
        }
        if (run?.group_id === gid && run.id === id && TERMINAL_RUN_STATUSES.has(run.status)) done.set(id,run);
      }
      if (gid !== loadedGroupId || !done.size) return;
      for (const id of done.keys()) {
        if (state.drafts.get(id)?.group_id === gid) removeDraft(id);
        stopping.delete(id);
      }
      for (const m of state.members) {
        if (!done.has(m.active_run_id)) continue;
        m.runtime_status = "idle";
        m.active_run_id = null;
        updateMemberRuntimeDom(m.id);
      }
      state.runs = state.runs.map(r => done.has(r.id) ? {...r,status:done.get(r.id).status} : r);
      updateTypingBar();
      renderWork();
      syncControls();
      // Recover a missed final response without touching the composer or other groups.
      await Promise.allSettled([recoverMessages(), loadRuns()]);
    } catch (err) {
      console.warn("任务状态核对失败，将重试", err.message);
    } finally {
      checkingDrafts.delete(gid);
    }
  }

  function ensureDraftTimer() {
    if (state.draftTimerInterval) return;
    state.draftTimerInterval = setInterval(() => {
      if (!state.drafts.size) {
        stopDraftTimer();
        return;
      }
      const container = $("draftStream");
      if (!container) return;
      const now = Date.now();
      for (const draft of state.drafts.values()) {
        if (draft.group_id !== state.currentGroupId) continue;
        const timerEl = container.querySelector(`[data-draft-run-id="${CSS.escape(draft.run_id)}"] .draft-timer`);
        if (timerEl) {
          timerEl.textContent = fmtElapsed(now - draft.startedAt);
        }
      }
    }, 1000);
  }

  function stopDraftTimer() {
    if (state.draftTimerInterval) {
      clearInterval(state.draftTimerInterval);
      state.draftTimerInterval = null;
    }
  }

  function buildDraftTextHtml(draft) {
    const phaseText = draft.phase || "思考中…";
    return draft.draft_text
      ? `<div class="draft-text">${renderMarkdown(draft.draft_text)}<span class="draft-cursor"></span></div>`
      : `<div class="draft-placeholder"><span class="draft-dots"><i></i><i></i><i></i></span><span>${esc(phaseText)}</span></div>`;
  }

  function buildDraftInnerHtml(draft) {
    const member = memberById(draft.member_id);
    const nick = member?.display_name || draft.member_id;
    const badge = member?.effective_group_title
      ? `<span class="qq-title-badge" style="background:${esc(member.color)}">${esc(member.effective_group_title)}</span>`
      : "";
    const elapsed = fmtElapsed(Date.now() - draft.startedAt);
    const phaseText = draft.phase || "思考中…";
    const traceHtml = renderLiveTraceBoxHtml(draft.trace, draft.run_id);
    const bodyHtml = buildDraftTextHtml(draft);
    return `
      <div class="msg-avatar-wrap" data-draft-profile="${esc(draft.member_id)}">${renderAvatar(member)}</div>
      <div class="msg-col">
        <div class="msg-meta">
          <span class="msg-nick">${esc(nick)}</span>${renderAdminBadge(draft.member_id)}${badge}
          <span class="draft-phase-badge"><span class="draft-pulse-dot"></span><span class="draft-phase-text">${draft.channel === "control" ? "管理 · 只读 · " : ""}${esc(phaseText)}</span></span>
          <span class="draft-timer">${esc(elapsed)}</span>
          <button type="button" class="draft-cancel-btn" data-draft-cancel="${esc(draft.run_id)}" ${draft.cancelling ? "disabled" : ""}>${draft.cancelling ? "取消中…" : "取消"}</button>
        </div>
        <div class="bubble draft-bubble">
          <div class="draft-trace-slot">${traceHtml}</div>
          <div class="draft-text-slot">${bodyHtml}</div>
        </div>
      </div>`;
  }

  function bindDraftTraceToggle(det, runId) {
    if (!det || det.dataset.traceBound === "1") return;
    det.dataset.traceBound = "1";
    det.addEventListener("toggle", () => {
      if (!det.isConnected) return;
      const list = det.querySelector(".trace-list");
      if (det.open) {
        state.openDraftTraces.add(runId);
        const draft = state.drafts.get(runId);
        if (draft && list) list.innerHTML = renderTraceStepsHtml(draft.trace);
      } else {
        state.openDraftTraces.delete(runId);
        list?.replaceChildren();
      }
    });
  }

  function bindDraftElementEvents(el, draft) {
    const prof = el.querySelector("[data-draft-profile]");
    if (prof) prof.onclick = () => openMemberProfile(draft.member_id);
    const cancelBtn = el.querySelector("[data-draft-cancel]");
    if (cancelBtn) {
      cancelBtn.onclick = async () => {
        if (draft.cancelling) return;
        draft.cancelling = true;
        cancelBtn.disabled = true;
        cancelBtn.textContent = "取消中…";
        try {
          await api(`/api/runs/${draft.run_id}/cancel`, { method: "POST" });
          removeDraft(draft.run_id);
        } catch (err) {
          draft.cancelling = false;
          cancelBtn.disabled = false;
          cancelBtn.textContent = "取消";
          showToast("取消失败：" + err.message, "error");
        }
      };
    }
    bindDraftTraceToggle(el.querySelector("[data-trace-run-id]"), draft.run_id);
    bindCopyCodeButtons(el.querySelector(".draft-text-slot"));
  }

  const pendingDraftRenders = new Map();
  const draftRenderMeta = new Map();
  let draftRenderRaf = null;
  let draftRenderRafIsTimeout = false;

  function cancelPendingDraftRender(runId) {
    pendingDraftRenders.delete(runId);
    const meta = draftRenderMeta.get(runId);
    if (meta?.timer) clearTimeout(meta.timer);
    draftRenderMeta.delete(runId);
  }

  function clearAllPendingDraftRenders() {
    pendingDraftRenders.clear();
    for (const meta of draftRenderMeta.values()) {
      if (meta?.timer) clearTimeout(meta.timer);
    }
    draftRenderMeta.clear();
    if (draftRenderRaf !== null) {
      if (draftRenderRafIsTimeout) clearTimeout(draftRenderRaf);
      else if (typeof cancelAnimationFrame === "function") cancelAnimationFrame(draftRenderRaf);
      draftRenderRaf = null;
      draftRenderRafIsTimeout = false;
    }
  }

  // Reuse completed plain lines. A newline bounds mentions and links, but
  // bold/code can span lines: fall back to the full renderer for those prefixes.
  function patchDraftText(slot, draft, previous) {
    const next = draft.draft_text || "";
    const body = slot.querySelector(".draft-text");
    const split = previous.lastIndexOf("\n") + 1;
    if (body && split && next.startsWith(previous) && !/[\x00*\x60]/.test(previous.slice(0, split))) {
      const cursor = body.querySelector(".draft-cursor");
      let boundary = cursor?.previousSibling;
      while (boundary && boundary.nodeName !== "BR") boundary = boundary.previousSibling;
      if (boundary && cursor) {
        while (cursor.previousSibling !== boundary) cursor.previousSibling.remove();
        cursor.insertAdjacentHTML("beforebegin", renderMarkdown(next.slice(split)));
        bindCopyCodeButtons(body);
        return;
      }
    }
    slot.innerHTML = buildDraftTextHtml(draft);
    bindCopyCodeButtons(slot);
  }

  function renderDraftDom(draft, batched = false) {
    if (!draft || draft.group_id !== state.currentGroupId) return;
    const container = $("draftStream");
    if (!container) return;
    const nearBottom = !batched && isChatNearBottom();
    const traceSig = JSON.stringify(draft.trace);
    const bodySig = draft.draft_text ? `text:${draft.draft_text}` : `ph:${draft.phase || "思考中…"}`;
    let el = container.querySelector(`[data-draft-run-id="${CSS.escape(draft.run_id)}"]`);
    const now = Date.now();
    if (!el) {
      el = document.createElement("div");
      el.className = "msg-row draft";
      el.dataset.draftRunId = draft.run_id;
      el.dataset.traceSig = traceSig;
      el.dataset.bodySig = bodySig;
      el.innerHTML = buildDraftInnerHtml(draft);
      bindDraftElementEvents(el, draft);
      container.appendChild(el);
      draftRenderMeta.set(draft.run_id, { lastMarkdownAt: now, timer: null });
    } else {
      const phaseEl = el.querySelector(".draft-phase-text");
      if (phaseEl) phaseEl.textContent = (draft.channel === "control" ? "管理 · 只读 · " : "") + (draft.phase || "思考中…");
      const timerEl = el.querySelector(".draft-timer");
      if (timerEl) timerEl.textContent = fmtElapsed(now - draft.startedAt);
      if (el.dataset.traceSig !== traceSig) {
        const traceSlot = el.querySelector(".draft-trace-slot");
        if (traceSlot) {
          if (!draft.trace.length) {
            traceSlot.innerHTML = "";
          } else {
            const det = traceSlot.querySelector("details.trace-live");
            if (det) {
              det.classList.toggle("has-error", traceHasError(draft.trace));
              const summaryEl = det.querySelector(".trace-summary");
              if (summaryEl) summaryEl.innerHTML = renderLiveTraceSummaryHtml(draft.trace);
              const listEl = det.querySelector(".trace-list");
              if (det.open && listEl) {
                const stickBottom = listEl.scrollHeight - listEl.scrollTop - listEl.clientHeight < 28;
                const prevTop = listEl.scrollTop;
                listEl.innerHTML = renderTraceStepsHtml(draft.trace);
                listEl.scrollTop = stickBottom ? listEl.scrollHeight : prevTop;
              }
            } else {
              traceSlot.innerHTML = renderLiveTraceBoxHtml(draft.trace, draft.run_id);
              bindDraftTraceToggle(traceSlot.querySelector("details.trace-live"), draft.run_id);
            }
          }
        }
        el.dataset.traceSig = traceSig;
      }
      if (el.dataset.bodySig !== bodySig) {
        const meta = draftRenderMeta.get(draft.run_id) || { lastMarkdownAt: 0, timer: null };
        const tooSoon = (draft.draft_text || "").length > 400 && now - meta.lastMarkdownAt < 100;
        if (tooSoon) {
          if (meta.timer) clearTimeout(meta.timer);
          meta.timer = setTimeout(() => {
            meta.timer = null;
            scheduleDraftRender(draft.run_id);
          }, Math.max(8, 100 - (now - meta.lastMarkdownAt)));
          draftRenderMeta.set(draft.run_id, meta);
        } else {
          const textSlot = el.querySelector(".draft-text-slot");
          if (textSlot) {
            const old = el.dataset.bodySig || "";
            patchDraftText(textSlot, draft, old.startsWith("text:") ? old.slice(5) : "");
          }
          meta.lastMarkdownAt = now;
          draftRenderMeta.set(draft.run_id, meta);
          el.dataset.bodySig = bodySig;
        }
      }
    }
    if (!batched) updateTypingBar();
    if (nearBottom) scrollChatBottom();
  }

  function scheduleDraftRender(runId) {
    pendingDraftRenders.set(runId, true);
    if (draftRenderRaf !== null) return;
    const cb = () => {
      draftRenderRaf = null;
      draftRenderRafIsTimeout = false;
      const ids = [...pendingDraftRenders.keys()];
      pendingDraftRenders.clear();
      const visible = ids.map(id => state.drafts.get(id)).filter(d => d && d.group_id === state.currentGroupId);
      if (!visible.length) return;
      const follow = isChatNearBottom();
      for (const d of visible) renderDraftDom(d, true);
      updateTypingBar();
      if (follow) scrollChatBottom();
    };
    if (typeof requestAnimationFrame === "function") {
      draftRenderRaf = requestAnimationFrame(cb);
      draftRenderRafIsTimeout = false;
    } else {
      draftRenderRaf = setTimeout(cb, 16);
      draftRenderRafIsTimeout = true;
    }
  }

  function upsertDraft(data) {
    if (!data?.run_id) return;
    const phaseRaw = String(data.phase || "").trim();
    if (isTerminalDraftEvent(data)) {
      removeDraft(data.run_id);
      return;
    }
    const existing = state.drafts.get(data.run_id);
    const elapsedMs = Math.max(0, Number(data.elapsed_ms) || 0);
    const incomingTrace = Array.isArray(data.trace) ? normalizeTrace(data.trace) : null;
    const draft = existing
      ? {
          ...existing,
          phase: phaseRaw || existing.phase,
          draft_text: data.draft_text !== undefined && data.draft_text !== null ? String(data.draft_text) : existing.draft_text,
          trace: incomingTrace !== null ? incomingTrace : existing.trace,
          member_id: data.member_id || existing.member_id,
          group_id: data.group_id || existing.group_id,
        }
      : {
          run_id: data.run_id,
          group_id: data.group_id,
          member_id: data.member_id,
          phase: phaseRaw || "启动中…",
          draft_text: data.draft_text != null ? String(data.draft_text) : "",
          trace: incomingTrace || [],
          startedAt: Date.now() - elapsedMs,
          cancelling: false,
        };
    if (!existing && data.elapsed_ms == null) {
      draft.startedAt = Date.now();
    }
    if (data.channel === "control") draft.channel = "control";
    draft.synthetic = !!data.synthetic;
    state.drafts.set(draft.run_id, draft);
    ensureDraftTimer();

    if (draft.group_id !== state.currentGroupId) return;
    scheduleDraftRender(draft.run_id);
  }

  function removeDraft(runId) {
    if (!runId) return;
    if (typeof cancelPendingDraftRender === "function") cancelPendingDraftRender(runId);
    const existed = state.drafts.delete(runId);
    state.openDraftTraces.delete(runId);
    const container = $("draftStream");
    if (container) {
      const el = container.querySelector(`[data-draft-run-id="${CSS.escape(runId)}"]`);
      if (el) el.remove();
    }
    if (!state.drafts.size) stopDraftTimer();
    if (existed) updateTypingBar();
  }

  function removeDraftsForMember(groupId, memberId) {
    if (!memberId) return;
    const toRemove = [];
    for (const d of state.drafts.values()) {
      if (d.member_id === memberId && (!groupId || d.group_id === groupId)) {
        toRemove.push(d.run_id);
      }
    }
    for (const rid of toRemove) removeDraft(rid);
  }

  function renderDrafts(scrollBottom = false) {
    if (typeof clearAllPendingDraftRenders === "function") clearAllPendingDraftRenders();
    const container = $("draftStream");
    if (!container) return;
    container.innerHTML = "";
    for (const draft of state.drafts.values()) {
      if (draft.group_id !== state.currentGroupId) continue;
      const el = document.createElement("div");
      el.className = "msg-row draft";
      el.dataset.draftRunId = draft.run_id;
      el.dataset.traceSig = JSON.stringify(normalizeTrace(draft.trace));
      el.dataset.bodySig = draft.draft_text ? `text:${draft.draft_text}` : `ph:${draft.phase || "思考中…"}`;
      el.innerHTML = buildDraftInnerHtml(draft);
      bindDraftElementEvents(el, draft);
      container.appendChild(el);
    }
    if (state.drafts.size) ensureDraftTimer();
    if (scrollBottom) scrollChatBottom();
  }

  function updateTypingBar() {
    syncStopVisibility();
    const draftMembers = new Set();
    const draftRunIds = new Set();
    for (const d of state.drafts.values()) {
      if (d.group_id !== state.currentGroupId) continue;
      draftRunIds.add(d.run_id);
      draftMembers.add(d.member_id);
    }
    const pending = state.members.filter((m) => {
      if (!["queued", "running"].includes(m.runtime_status)) return false;
      if (m.active_run_id) return !isSummaryId(m.active_run_id) && !draftRunIds.has(m.active_run_id);
      return !draftMembers.has(m.id);
    });
    const bar = $("typingBar");
    const key = JSON.stringify([state.currentGroupId, ...pending.map(m =>
      [m.id, m.display_name, m.runtime_status, m.active_run_id])]);
    if (bar.dataset.pendingKey === key) return;
    bar.dataset.pendingKey = key;
    if (!pending.length) {
      bar.hidden = true;
      bar.replaceChildren();
      return;
    }
    bar.hidden = false;
    const names = pending.map((m) => `${esc(m.display_name)}(${m.runtime_status === "running" ? "思考中" : "排队"})`).join("、");
    bar.innerHTML = `<span>⏳ ${names}</span>` + pending.filter((m) => m.active_run_id).map(
      (m) => `<button class="mini-link-btn" data-cancel-run="${esc(m.active_run_id)}">取消 ${esc(m.id)}</button>`
    ).join(" ");
    bar.querySelectorAll("[data-cancel-run]").forEach((el) => {
      el.addEventListener("click", async () => {
        el.disabled = true;
        try {
          await api(`/api/runs/${el.dataset.cancelRun}/cancel`, { method: "POST" });
        } finally {
          el.disabled = false;
        }
      });
    });
  }

  async function jumpToMessage(msgId) {
    let el = $(`msg-${msgId}`);
    if (!el && loadedGroupId) {
      const entry = snapshots.get(loadedGroupId);
      let guard = 0;
      while (entry && !entry.messages.some(m => m.id === msgId) && !entry.historyExhausted && guard < 30) {
        const before = entry.messages[0]?.id;
        const added = await loadOlderMessages(loadedGroupId);
        guard++;
        if (!added || entry.messages[0]?.id === before) break;
      }
      el = $(`msg-${msgId}`);
    }
    if (!el) return;
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    el.classList.add("highlight");
    setTimeout(() => el.classList.remove("highlight"), 1400);
  }

  // ── Composer ───────────────────────────────────────────────────────────────

  function renderPendingFiles() {
    const bar = $("pendingFilesBar");
    if (!state.pendingAttachments.length) {
      bar.hidden = true;
      return;
    }
    bar.hidden = false;
    bar.innerHTML = state.pendingAttachments.map((a, idx) => {
      const cls = a.source_type === "local_ref" ? "pending-chip local" : "pending-chip";
      const tag = a.source_type === "local_ref" ? "本地路径" : "上传";
      return `<span class="${cls}">📎 ${esc(a.original_name)} <small>[${tag}]</small><button class="chip-close" data-rm="${idx}">×</button></span>`;
    }).join("");
    bar.querySelectorAll("[data-rm]").forEach((el) => {
      el.addEventListener("click", () => {
        state.pendingAttachments.splice(Number(el.dataset.rm), 1);
        renderPendingFiles();
      });
    });
  }

  function renderReplyBar() {
    const bar = $("replyPreviewBar");
    if (!state.replyTo) {
      bar.hidden = true;
      return;
    }
    bar.hidden = false;
    $("replyPreviewText").textContent = `回复 ${state.replyTo.sender_id}: ${state.replyTo.content.slice(0, 80)}`;
  }

  async function uploadFiles(fileList) {
    const targetGroupId = state.currentGroupId;
    if (!targetGroupId || !fileList?.length) return;
    try {
      for (const file of Array.from(fileList)) {
        const fd = new FormData();
        fd.append("file", file);
        const att = await api(`/api/groups/${targetGroupId}/files`, { method: "POST", body: fd });
        addAttachment(targetGroupId, att);
      }
    } catch (err) {
      showToast("上传失败：" + err.message, "error");
    } finally {
      if (targetGroupId === state.currentGroupId) renderPendingFiles();
    }
  }

  function showUnmentionedHint(groupId, messageId, content) {
    clearTimeout(state.unmentionedHintTimer);
    state.unmentionedHintData = { groupId, messageId, content };
    const hint = $("unmentionedHint");
    const btn = $("sendToAllBtn");
    if (btn) {
      btn.disabled = false;
      btn.textContent = "发给 @all";
    }
    if (hint) hint.hidden = false;
    state.unmentionedHintTimer = setTimeout(() => {
      hideUnmentionedHint();
    }, 12000);
  }

  function hideUnmentionedHint() {
    clearTimeout(state.unmentionedHintTimer);
    state.unmentionedHintTimer = null;
    state.unmentionedHintData = null;
    const hint = $("unmentionedHint");
    if (hint) hint.hidden = true;
  }

  function reportPostWarning(res) {
    if (!res?.dispatch_error && !res?.publish_error) return false;
    const issues = [];
    if (res.dispatch_error) {
      const count = res.dispatched_runs?.length || 0;
      issues.push(count ? `已创建 ${count} 个任务，调度未全部完成` : "调度异常，请核对任务状态");
    }
    if (res.publish_error) issues.push("实时广播失败，请刷新查看");
    showToast(`消息 #${res.message.id} 已保存，${issues.join("；")}，请勿重复发送`, "error", 6500);
    return true;
  }

  async function sendToAllFromHint() {
    const info = state.unmentionedHintData;
    if (!info || info.groupId !== state.currentGroupId) {
      hideUnmentionedHint();
      return;
    }
    if (info.pending) return;
    info.pending = true;
    clearTimeout(state.unmentionedHintTimer);
    state.unmentionedHintTimer = null;
    const btn = $("sendToAllBtn");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "发送中…";
    }
    const clean = String(info.content || "").replace(/\s+/g, " ").trim();
    const snippet = clean.length > 160 ? `${clean.slice(0, 160)}…` : clean;
    let res;
    try {
      res = await api(`/api/groups/${info.groupId}/messages`, {
        method: "POST",
        body: JSON.stringify({
          sender_id: "user",
          sender_type: "human",
          content: snippet ? `@all ${snippet}` : "@all 请看上面这条消息",
          reply_to_id: info.messageId || null,
        }),
      });
    } catch (err) {
      info.pending = false;
      if (state.currentGroupId !== info.groupId || state.unmentionedHintData !== info) return;
      state.unmentionedHintTimer = setTimeout(() => {
        if (state.unmentionedHintData === info && !info.pending) hideUnmentionedHint();
      }, 12000);
      if (btn) {
        btn.disabled = false;
        btn.textContent = "发给 @all";
      }
      showToast("发送失败：" + err.message, "error");
      return;
    }
    if (state.currentGroupId === info.groupId && state.unmentionedHintData === info) hideUnmentionedHint();
    reportPostWarning(res);
  }

  const locks = new Set(), stopping = new Set(), stoppingGroups = new Set();
  const activeRun = r => ["queued","running"].includes(r.status);
  function syncStopVisibility() {
    const id = state.currentGroupId;
    const running = stoppingGroups.has(id) ||
      (state.members || []).some(m => ["running", "queued"].includes(m.runtime_status)) ||
      (state.runs || []).some(r => (!r.group_id || r.group_id === id) && activeRun(r)) ||
      Array.from(state.drafts?.values() || []).some(d => d.group_id === id);
    const button = $("stopRound");
    if (button.hidden !== !running) button.hidden = !running;
  }

  function syncControls() {
    syncStopVisibility();
    const id = state.currentGroupId;
    const busy = locks.has(id), legacy = !state.currentGroup?.pause_reason;
    $("stopRound").textContent = stoppingGroups.has(id) ? "正在停止…" : "打断本轮";
    $("stopRound").disabled = busy || legacy;
    $("togglePauseBtn").disabled = $("continueRelayBtn").disabled = busy;
  }

  async function groupAction(path, body) {
    const id = state.currentGroupId;
    if (!id || pendingGroupId || loadedGroupId !== id || locks.has(id)) return;
    const stop = path === "/cancel-active";
    if (stop) stoppingGroups.add(id);
    locks.add(id);
    syncControls();
    try {
      const result = await api(`/api/groups/${id}${path}`, {
        method: path ? "POST" : "PATCH", body: JSON.stringify(body || {})
      });
      if (stop) {
        if (result.ok === false) throw new Error("打断请求未接受");
        // Cancellation is asynchronous. Track only the run ids this request targeted and
        // probe each run directly: the /runs list is capped, so a missing list entry is
        // NOT proof the task stopped. "active"/"unknown" both mean unconfirmed.
        const ids = [...new Set(result.requested_run_ids || [])];
        if (!ids.length) {
          showToast("本轮没有运行或排队任务");
        } else {
          const probe = async rid => {
            try { return activeRun(await api(`/api/runs/${rid}`)) ? "active" : "done"; }
            catch { return "unknown"; }
          };
          const probeAll = () => Promise.all(ids.map(probe));
          let states = await probeAll();
          for (let i = 0; i < 12 && states.some(s => s !== "done"); ++i) {
            await new Promise(resolve => setTimeout(resolve, 500));
            states = await probeAll();
          }
          if (states.some(s => s !== "done")) throw new Error("部分任务未确认停止，请查看工作栏");
          showToast("本轮已停止");
        }
        if (state.currentGroupId === id) loadRuns();
      }
    } catch (err) {
      showToast("操作失败：" + err.message, "error");
    } finally {
      locks.delete(id);
      stoppingGroups.delete(id);
      syncControls();
    }
  }

  function renderWork() {
    syncStopVisibility();
    const list = $("workList");
    if (list.hidden) return;
    list.innerHTML = state.members.map(m => {
      const runs = state.runs.filter(r => r.member_id === m.id && activeRun(r));
      return `<div class="work-card"><strong>${esc(m.display_name)}</strong>` +
        (runs.map(r => {
          const msg = state.messages.find(x => x.id === r.trigger_msg_id);
          const start = Date.parse(r.started_at || r.created_at);
          return `<small><span data-phase="${esc(r.id)}">${r.status === "queued" ? "排队中" : "执行中"}</span>
            <time data-start="${start}"></time></small>
            ${isSummaryRun(r) ? "<small>整理会话摘要</small>" : `<button class="mini-link-btn" data-source="${Number(r.trigger_msg_id)}">#${Number(r.trigger_msg_id)} ${esc(msg?.content?.slice(0,60) || "触发消息")}</button>`}
            <button class="mini-link-btn" data-stop="${esc(r.id)}" ${stopping.has(r.id) ? "disabled" : ""}>${stopping.has(r.id) ? "正在停止…" : "打断"}</button>`;
        }).join("") || `<small>${["running","queued"].includes(m.runtime_status) ? "同步中…" : "空闲"}</small>`) + "</div>";
    }).join("");
    tickWork();
  }

  function tickWork() {
    const list = $("workList");
    if (list.hidden) return;
    for (const el of list.querySelectorAll("[data-start]")) {
      const start = Number(el.dataset.start);
      if (Number.isFinite(start)) el.textContent = fmtElapsed(Math.max(0, Date.now() - start));
    }
    for (const el of list.querySelectorAll("[data-phase]")) {
      const phase = state.drafts.get(el.dataset.phase)?.phase;
      if (phase) el.textContent = phase;
    }
  }

  async function sendMessage() {
    if (!state.currentGroupId) return;
    // Never send while a group switch is still loading (composer still belongs to the previous group).
    if (pendingGroupId || loadedGroupId !== state.currentGroupId) return;
    const targetGroupId = state.currentGroupId;
    const triggerMode = state.currentGroup?.trigger_mode || "smart";
    const input = $("composerInput");
    const rawValue = input.value;
    const content = rawValue.trim();
    const prevPending = state.pendingAttachments;
    const attachment_ids = prevPending.map((a) => a.id);
    if (!content && !attachment_ids.length) {
      if (typeof voiceGroup !== "undefined" && (voiceGroup===targetGroupId || composing)) return;
      if (typeof finishSpeech==="function" && speechPrefs.has(targetGroupId) &&
          (!$("autoBatchHint").hidden || state.burstPosts?.get(targetGroupId)?.size)) await finishSpeech(targetGroupId);
      return;
    }
    const prevReply = state.replyTo;
    const reply_to_id = prevReply?.id || null;
    const hasMention = hasAnyMention(content);
    if (hasMention) hideUnmentionedHint();
    input.value = "";
    resizeComposer();
    state.composerDrafts.delete(targetGroupId);
    state.pendingAttachments = [];
    state.replyTo = null;
    renderPendingFiles();
    renderReplyBar();
    closeComposerMenus();
    let res;
    try {
      state.burstPosts ??= new Map();
      if (!state.burstPosts.has(targetGroupId)) state.burstPosts.set(targetGroupId,new Set());
      const pending = state.burstPosts.get(targetGroupId);
      const post = api(`/api/groups/${targetGroupId}/messages`, {
        method: "POST",
        body: JSON.stringify({ sender_id: "user", sender_type: "human", content, reply_to_id, attachment_ids, expected_plan_mode: state.currentGroup?.plan_mode, auto_dispatch: true }),
      });
      pending.add(post);
      try { res = await post; } finally { pending.delete(post); }
    } catch (err) {
      const live = state.currentGroupId === targetGroupId && loadedGroupId === targetGroupId;
      const draft = live ? liveDraft() : savedDraft(targetGroupId);
      draft.text = rawValue && draft.text ? rawValue + "\n" + draft.text : rawValue || draft.text;
      draft.pendingAttachments = [...prevPending, ...draft.pendingAttachments];
      draft.replyTo ||= prevReply;
      if (live) restoreDraft(draft);
      if (!live || pendingGroupId) state.composerDrafts.set(targetGroupId, draft);
      showToast("发送失败：" + err.message, "error");
      return;
    }
    if (typeof syncDraftLease === "function") syncDraftLease();
    reportPostWarning(res);
    if (res?.dispatch_error) return;
    // Messages are visible immediately; the server merges this burst and wakes agents after
    // the selected quiet window. The existing empty send action finishes a burst.
    const deferredAuto = !!(res?.deferred || res?.auto_dispatch);
    if (deferredAuto) noteAutoPending(targetGroupId);
    if (hasMention) pendingUnmentioned = null;
    if (
      triggerMode === "mention" &&
      !hasMention &&
      state.currentGroupId === targetGroupId
    ) {
      if (deferredAuto) {
        // Don't flash the "nobody was @" strip mid-burst: wait until the batch actually
        // flushes and only show it if no run was dispatched for this message.
        pendingUnmentioned = {
          groupId: targetGroupId,
          messageId: res?.message?.id ?? null,
          content: res?.message?.content || content,
        };
      } else {
        showUnmentionedHint(targetGroupId, res?.message?.id || null, res?.message?.content || content);
      }
    }
  }

  // ── Secondary Views & Customizable Shortcuts ───────────────────────────────

  const SHORTCUTS_STORAGE_KEY = "agent_group_shortcuts_v1";
  let shortcutMigrationNotice = "";
  const MODIFIER_CODES = new Set([
    "ShiftLeft", "ShiftRight", "ControlLeft", "ControlRight",
    "AltLeft", "AltRight", "MetaLeft", "MetaRight", "OSLeft", "OSRight",
    "CapsLock", "NumLock", "ScrollLock"
  ]);
  const SHORTCUT_DEFS = [
    { id: "openPicker", label: "切群弹窗（可选，默认未绑定）", scope: "全局", def: null },
    { id: "prevGroup", label: "上一会话（旋钮左）", scope: "全局", def: { ctrl: true, alt: true, shift: false, meta: false, code: "BracketLeft" } },
    { id: "nextGroup", label: "下一会话（旋钮右）", scope: "全局", def: { ctrl: true, alt: true, shift: false, meta: false, code: "BracketRight" } },
    { id: "newGroup", label: "新建群聊", scope: "全局", def: { ctrl: true, alt: true, shift: false, meta: false, code: "KeyN" } },
    { id: "focusComposer", label: "聚焦输入框（旋钮按下）", scope: "聊天视图", def: { ctrl: true, alt: true, shift: true, meta: false, code: "KeyI" } },
    { id: "sendMessage", label: "发送消息（K2）", scope: "聊天视图", def: { ctrl: true, alt: true, shift: true, meta: false, code: "Enter" } },
    { id: "nudgeAdmin", label: "催更管理员（K3）", scope: "聊天视图", def: { ctrl: true, alt: true, shift: true, meta: false, code: "KeyG" } },
    { id: "smartStopOrRelay", label: "智能打断 / 接力（K4）", scope: "聊天视图", def: { ctrl: true, alt: true, shift: true, meta: false, code: "KeyO" } }
  ];
  const isFunctionKey = (code) => /^F([1-9]|1[0-9]|2[0-4])$/.test(String(code || ""));
  const isBrowserRiskFKey = (b) => !!b && !b.ctrl && !b.alt && !b.shift && !b.meta && /^F([1-9]|1[0-2])$/.test(b.code);
  const ALLOWED_CODE_RE = /^(Key[A-Z]|Digit[0-9]|F([1-9]|1[0-9]|2[0-4])|Enter|NumpadEnter|Space|Tab|Arrow(Up|Down|Left|Right)|BracketLeft|BracketRight|Semicolon|Quote|Comma|Period|Slash|Backslash|Backquote|Minus|Equal)$/;
  const normalizeBinding = (b) => {
    if (b === null) return null;
    if (!b || typeof b !== "object" || typeof b.code !== "string" || !ALLOWED_CODE_RE.test(b.code) || MODIFIER_CODES.has(b.code)) return undefined;
    const norm = { ctrl: !!b.ctrl, alt: !!b.alt, shift: !!b.shift, meta: !!b.meta, code: b.code };
    const hasMod = norm.ctrl || norm.alt || norm.shift || norm.meta;
    if (!hasMod && !isFunctionKey(norm.code)) return undefined;
    return norm;
  };
  const cloneDefaultShortcuts = () => {
    const out = {};
    for (const d of SHORTCUT_DEFS) out[d.id] = d.def ? { ...d.def } : null;
    return out;
  };
  const loadShortcuts = () => {
    shortcutMigrationNotice = "";
    const out = cloneDefaultShortcuts();
    try {
      const raw = localStorage.getItem(SHORTCUTS_STORAGE_KEY);
      if (!raw) return out;
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== "object") return out;
      for (const d of SHORTCUT_DEFS) {
        if (!Object.prototype.hasOwnProperty.call(parsed, d.id)) continue;
        const norm = normalizeBinding(parsed[d.id]);
        if (norm !== undefined) out[d.id] = norm;
      }
      // Migration for older saves:
      // - If another stored action was explicitly remapped to K4, keep that custom action
      //   and leave smartStopOrRelay UNBOUND, surfacing a notice instead of adding a conflict.
      // - Otherwise, move the legacy default openPicker K4 binding to smartStopOrRelay.
      const hasSmart = Object.prototype.hasOwnProperty.call(parsed, "smartStopOrRelay");
      if (!hasSmart) {
        const isK4 = (b) => !!(b && b.ctrl && b.alt && b.shift && !b.meta && b.code === "KeyO");
        const oldOpen = Object.prototype.hasOwnProperty.call(parsed, "openPicker")
          ? normalizeBinding(parsed.openPicker)
          : undefined;
        const conflict = SHORTCUT_DEFS.find(d =>
          d.id !== "openPicker" && d.id !== "smartStopOrRelay" &&
          Object.prototype.hasOwnProperty.call(parsed, d.id) &&
          isK4(normalizeBinding(parsed[d.id]))
        );
        if (conflict) {
          if (isK4(oldOpen)) out.openPicker = null;
          out.smartStopOrRelay = null;
          shortcutMigrationNotice =
            `检测到旧快捷键存档已将 K4 绑定给「${conflict.label}」，已保留该自定义动作；` +
            "新的「智能打断 / 接力（K4）」暂留空，请在下方按需绑定。";
        } else if (isK4(oldOpen)) {
          out.openPicker = null;
          out.smartStopOrRelay = { ctrl: true, alt: true, shift: true, meta: false, code: "KeyO" };
        }
      }
    } catch {}
    return out;
  };
  const handleSmartStopOrRelay = async () => {
    const id = state.currentGroupId;
    const switchSeq = groupSelectSeq;
    if (!id || pendingGroupId || loadedGroupId !== id) return;
    if (locks.has(id)) return;
    let group = state.currentGroup || {};
    let reason = group.pause_reason;
    let activeRuns = (state.runs || []).some(r => r.status === "queued" || r.status === "running");
    if (!(activeRuns && reason != null && reason !== "")) {
      // Unknown run list after a switch (or after a failed refresh): await/reuse the query
      // instead of guessing. Any group switch while waiting (including A→B→A, where only the
      // group id matches again) abandons this stale K4 press.
      if (runsStatus.get(id) !== "ready") {
        const ok = await loadRuns();
        if (
          state.currentGroupId !== id || groupSelectSeq !== switchSeq ||
          pendingGroupId || loadedGroupId !== id || locks.has(id)
        ) return;
        if (!ok || runsStatus.get(id) !== "ready") return; // loadRuns already toasted the failure
      }
      group = state.currentGroup || {};
      reason = group.pause_reason;
      activeRuns = (state.runs || []).some(r => r.status === "queued" || r.status === "running");
    }
    if (activeRuns && reason != null && reason !== "") {
      groupAction("/cancel-active");
      return;
    }
    if (reason === "hop_limit") {
      groupAction("/continue-relay?add_hops=6");
      return;
    }
    if (["none", "manual"].includes(reason)) {
      groupAction("", { paused: !group.paused });
      return;
    }
    showToast(`当前状态（${reason || "未知"}）无需打断或接力`);
  };
  const saveShortcuts = () => {
    try { localStorage.setItem(SHORTCUTS_STORAGE_KEY, JSON.stringify(shortcuts)); } catch {}
  };
  const bindingKey = (b) => b ? `${b.ctrl ? "C" : ""}${b.alt ? "A" : ""}${b.shift ? "S" : ""}${b.meta ? "M" : ""}:${b.code}` : "";
  const codeLabel = (code) => {
    if (/^Key[A-Z]$/.test(code)) return code.slice(3);
    if (/^Digit[0-9]$/.test(code)) return code.slice(5);
    const map = {
      BracketLeft: "[", BracketRight: "]", Semicolon: ";", Quote: "'",
      Comma: ",", Period: ".", Slash: "/", Backslash: "\\", Backquote: "`",
      Minus: "-", Equal: "=", ArrowUp: "↑", ArrowDown: "↓", ArrowLeft: "←", ArrowRight: "→",
      NumpadEnter: "NumEnter"
    };
    return map[code] || code;
  };
  const formatBinding = (b) => {
    if (!b) return "未绑定";
    const parts = [];
    if (b.ctrl) parts.push("Ctrl");
    if (b.alt) parts.push("Alt");
    if (b.shift) parts.push("Shift");
    if (b.meta) parts.push("Meta");
    parts.push(codeLabel(b.code));
    return parts.join("+");
  };
  const matchesBinding = (e, b) => !!b && e.code === b.code && !!e.ctrlKey === b.ctrl && !!e.altKey === b.alt && !!e.shiftKey === b.shift && !!e.metaKey === b.meta;
  let shortcuts = loadShortcuts();
  let shortcutRecordingId = null;
  let shortcutHint = "";

  function cancelShortcutRecording(rerender = false) {
    if (!shortcutRecordingId && !shortcutHint) return;
    shortcutRecordingId = null;
    shortcutHint = "";
    if (rerender && $("view-settings")?.classList.contains("active")) renderShortcutsPane();
  }

  function computeShortcutConflicts() {
    const byKey = new Map();
    for (const d of SHORTCUT_DEFS) {
      const k = bindingKey(shortcuts[d.id]);
      if (!k) continue;
      if (!byKey.has(k)) byKey.set(k, []);
      byKey.get(k).push(d);
    }
    const conflicts = {};
    for (const list of byKey.values()) {
      if (list.length < 2) continue;
      for (const d of list) {
        conflicts[d.id] = list.filter((x) => x.id !== d.id).map((x) => x.label);
      }
    }
    return conflicts;
  }

  function renderShortcutsPane() {
    const pane = $("shortcutsPane");
    if (!pane) return;
    const conflicts = computeShortcutConflicts();
    pane.innerHTML = `
      <div class="shortcuts-card">
        <div class="shortcuts-head">
          <div>
            <strong>快捷键设置（本机浏览器保存）</strong>
            <div class="shortcuts-desc">点「修改」后直接按键盘或 4KMCH（支持 <code>F13–F24</code> 与组合键，<code>Esc</code> 取消）。聊天视图热键仅在聊天页生效；搜索条打开时自动屏蔽发送与催更，旋钮按下可关搜索并聚焦输入框。</div>
          </div>
          <button class="mini-btn" id="resetShortcutsBtn" type="button">恢复默认</button>
        </div>
        ${(shortcutHint || shortcutMigrationNotice) ? `<div class="shortcuts-hint">${esc(shortcutHint || shortcutMigrationNotice)}</div>` : ""}
        <div class="shortcuts-hint">4KMCH：出现「等待群主拍板」选项卡片时，旋钮左/右或卡片滚轮切换选项，旋钮按下/K2 确认，Esc 暂跳过；输入框有草稿时优先按原逻辑处理草稿。</div>
        <div class="shortcuts-hint">K4（Ctrl+Alt+Shift+O）默认「智能打断 / 接力」：有在途/排队任务时打断本轮，达到接力上限时继续接力 +6，其余 none/manual 状态切换暂停/恢复；原「切群弹窗」保留在下方可自行绑定。</div>
        <div class="shortcuts-list">
          ${SHORTCUT_DEFS.map((d) => {
            const b = shortcuts[d.id];
            const isRec = shortcutRecordingId === d.id;
            const cf = conflicts[d.id];
            return `
              <div class="shortcut-row${cf ? " has-conflict" : ""}">
                <div class="shortcut-info">
                  <div class="shortcut-label-line">
                    <span>${esc(d.label)}</span>
                    <span class="shortcut-scope">${esc(d.scope)}</span>
                  </div>
                  ${cf ? `<div class="shortcut-conflict">与「${esc(cf.join("、"))}」冲突（按列表顺序仅首项生效）</div>` : ""}
                </div>
                <div class="shortcut-actions">
                  <span class="shortcut-key${isRec ? " recording" : (!b ? " empty" : "")}">${isRec ? "请按键…" : esc(formatBinding(b))}</span>
                  <button class="mini-btn" type="button" data-sc-act="record" data-sc-id="${esc(d.id)}">${isRec ? "取消" : "修改"}</button>
                  <button class="mini-btn" type="button" data-sc-act="clear" data-sc-id="${esc(d.id)}"${!b && !isRec ? " disabled" : ""}>清空</button>
                </div>
              </div>`;
          }).join("")}
        </div>
      </div>`;
    $("resetShortcutsBtn")?.addEventListener("click", () => {
      shortcuts = cloneDefaultShortcuts();
      shortcutRecordingId = null;
      shortcutHint = "";
      shortcutMigrationNotice = "";
      saveShortcuts();
      renderShortcutsPane();
    });
    pane.querySelectorAll("[data-sc-act]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = btn.dataset.scId;
        const act = btn.dataset.scAct;
        if (act === "record") {
          shortcutRecordingId = shortcutRecordingId === id ? null : id;
          shortcutHint = "";
        } else if (act === "clear") {
          shortcuts[id] = null;
          if (shortcutRecordingId === id) shortcutRecordingId = null;
          shortcutHint = "";
          saveShortcuts();
        }
        renderShortcutsPane();
      });
    });
  }

  function switchView(name) {
    if (name !== "settings") {
      cancelShortcutRecording(false);
      if ($("view-settings")?.classList.contains("active")) lockVault();
    }
    document.querySelectorAll(".rail-btn[data-view]").forEach((b) => b.classList.toggle("active", b.dataset.view === name));
    document.querySelectorAll(".view-pane").forEach((p) => p.classList.toggle("active", p.id === `view-${name}`));
    if (name === "contacts") loadAllMembers();
    if (name === "files") loadFiles();
    if (name === "runs") loadRuns();
    if (name === "settings") { renderShortcutsPane(); loadAdaptersPane(); loadGlobalSettingsPane(); loadVaultPane(); }
  }

  function renderContacts() {
    const container = $("contactsList");
    if (!container) return;
    const kw = ($("contactsSearchInput")?.value || "").trim().toLowerCase();
    const inGroupSet = new Set(state.members.map((m) => m.id));
    const list = state.allMembers.filter((m) => {
      if (!kw) return true;
      return [m.id, m.display_name, m.group_title, m.harness, m.model, m.api_base]
        .some((v) => String(v || "").toLowerCase().includes(kw));
    });
    const countTag = $("contactsCountTag");
    if (countTag) countTag.textContent = `(${state.allMembers.length})`;

    if (!list.length) {
      container.innerHTML = `<div class="contacts-empty">${state.allMembers.length ? "没有匹配的员工" : "通讯录为空，点击右上角「＋ 新建员工」创建第一位成员。"}</div>`;
      return;
    }

    container.innerHTML = `<div class="contacts-grid">${list.map((m) => {
      const harness = m.harness || m.adapter_type || "cli_worker";
      const modelTxt = m.adapter_type === "mcp_live" ? "MCP 活会话" : (m.model || "默认模型");
      const inCurrent = state.currentGroupId && inGroupSet.has(m.id);
      const rolePreview = (m.role_prompt || "").trim();
      return `
        <div class="contact-card" data-cid="${esc(m.id)}">
          <div class="contact-card-head">
            ${renderAvatar(m, "avatar-lg")}
            <div class="contact-card-identity">
              <div class="contact-name-row">
                <span class="contact-name" title="${esc(m.display_name)}">${esc(m.display_name)}</span>
                ${m.group_title ? `<span class="qq-title-badge" style="background:${esc(m.color || "#0099ff")}">${esc(m.group_title)}</span>` : ""}
              </div>
              <div class="contact-meta-tags">
                <span class="contact-id">@${esc(m.id)}</span>
                <span class="harness-chip ${esc(harness)}">${esc(harness)}</span>
                ${inCurrent ? `<span class="in-group-tag">已在当前群</span>` : ""}
              </div>
            </div>
          </div>
          <div class="contact-detail-box">
            <div class="contact-detail-line"><span class="label">模型</span><code title="${esc(modelTxt)}">${esc(modelTxt)}</code></div>
            ${m.api_base ? `<div class="contact-detail-line"><span class="label">API</span><code title="${esc(m.api_base)}">${esc(m.api_base)}</code></div>` : ""}
            ${m.api_key_env ? `<div class="contact-detail-line"><span class="label">KeyEnv</span><code>${esc(m.api_key_env)}</code></div>` : ""}
            <div class="contact-detail-line"><span class="label">超时</span><span>${esc(m.timeout_sec ?? 28800)}s · ${esc(m.adapter_type || "cli_worker")}</span></div>
          </div>
          ${rolePreview ? `<div class="contact-role-preview" title="${esc(rolePreview)}">${esc(rolePreview)}</div>` : ""}
          <div class="contact-card-actions">
            <button type="button" class="mini-btn" data-c-edit="${esc(m.id)}">编辑</button>
            <button type="button" class="mini-btn" data-c-avatar="${esc(m.id)}">换头像</button>
            <button type="button" class="mini-btn" data-c-clone="${esc(m.id)}">克隆</button>
            <button type="button" class="mini-btn" data-c-invite="${esc(m.id)}" ${(!state.currentGroupId || inCurrent) ? "disabled" : ""}>${inCurrent ? "已在群" : "拉入当前群"}</button>
            <button type="button" class="mini-btn danger" data-c-del="${esc(m.id)}">删除</button>
          </div>
        </div>`;
    }).join("")}</div>`;

    container.querySelectorAll("[data-c-edit]").forEach((btn) => {
      btn.onclick = () => {
        const m = state.allMembers.find((x) => x.id === btn.dataset.cEdit);
        if (m) openEmployeeModal("edit", m);
      };
    });
    container.querySelectorAll("[data-c-avatar]").forEach((btn) => {
      btn.onclick = () => {
        const m = state.allMembers.find((x) => x.id === btn.dataset.cAvatar);
        if (m) openAvatarPickerModal(m);
      };
    });
    container.querySelectorAll("[data-c-clone]").forEach((btn) => {
      btn.onclick = () => {
        const m = state.allMembers.find((x) => x.id === btn.dataset.cClone);
        if (m) openEmployeeModal("clone", m);
      };
    });
    container.querySelectorAll("[data-c-invite]").forEach((btn) => {
      btn.onclick = async () => {
        if (!state.currentGroupId) return showToast("请先选择一个群聊", "error");
        const mid = btn.dataset.cInvite;
        btn.disabled = true;
        try {
          await api(`/api/groups/${state.currentGroupId}/members/add`, {
            method: "POST",
            body: JSON.stringify({ member_id: mid }),
          });
          showToast(`已将 @${mid} 拉入当前群`, "success");
          await syncMembersAfterChange();
        } catch (err) {
          btn.disabled = false;
          showToast(`拉入失败：${err.message}`, "error");
        }
      };
    });
    container.querySelectorAll("[data-c-del]").forEach((btn) => {
      btn.onclick = async () => {
        const mid = btn.dataset.cDel;
        const m = state.allMembers.find((x) => x.id === mid);
        if (!confirm(`确定永久删除员工「${m?.display_name || mid}」(@${mid})？\n该操作会将其从通讯录及所有群聊中移除。`)) return;
        btn.disabled = true;
        try {
          await api(`/api/members/${mid}`, { method: "DELETE" });
          showToast(`已删除员工 @${mid}`, "success");
          await syncMembersAfterChange();
        } catch (err) {
          btn.disabled = false;
          showToast(`删除失败：${err.message}`, "error");
        }
      };
    });
  }

  function renderCabinet() {
    const filter = $("cabinetFilter").value;
    const items = state.files.filter((a) => {
      if (filter === "all") return true;
      if (filter === "local_ref") return a.source_type === "local_ref";
      if (filter === "image") return a.extracted_meta?.is_image || a.mime_type?.startsWith("image/");
      if (filter === "doc") return /\.(pdf|docx?|xlsx?|xlsm|pptx?)$/i.test(a.original_name);
      if (filter === "code") return !/\.(pdf|docx?|xlsx?|xlsm|pptx?|zip|png|jpg|jpeg|webp|gif|bmp)$/i.test(a.original_name);
      return true;
    });
    $("cabinetList").innerHTML = items.length ? `<div class="file-grid">${items.map((a) => `
      <div class="file-card">
        <div class="file-card-top">
          ${a.thumb_path ? `<img src="/api/files/${esc(a.id)}/thumb" style="width:44px;height:44px;border-radius:8px;object-fit:cover" />` : `<span style="font-size:26px">📄</span>`}
          <div class="att-info">
            <div class="att-name">${esc(a.original_name)}</div>
            <div class="att-sub">${a.source_type === "local_ref" ? "本机路径" : "上传"} · ${fmtSize(a.size_bytes)} · ${esc(a.parse_status)}</div>
          </div>
        </div>
        <div style="font-size:11px;color:var(--text-muted);word-break:break-all">${esc(a.storage_path)}</div>
        <div class="file-card-actions">
          ${fileOpenButton(a)}
          <button class="mini-btn" data-prev="${esc(a.id)}">预览解析</button>
          <a class="mini-btn" style="text-decoration:none" href="/api/files/${esc(a.id)}/download">下载</a>
          <button class="mini-btn" data-quote-att="${esc(a.id)}">引用到群</button>
          <button class="mini-btn" data-reveal-att="${esc(a.id)}" title="打开所在文件夹">定位</button>
          <button class="mini-btn" data-reparse="${esc(a.id)}">重解析</button>
          <button class="mini-btn" style="color:var(--danger)" data-del-att="${esc(a.id)}">删除</button>
        </div>
      </div>`).join("")}</div>` : `<div style="color:var(--text-muted)">群文件柜为空，拖文件进聊天窗即可上传。</div>`;

    $("cabinetList").querySelectorAll("[data-prev]").forEach((b) => b.onclick = () => openFilePreview(b.dataset.prev));
    $("cabinetList").querySelectorAll("[data-reparse]").forEach((b) => b.onclick = async () => {
      await api(`/api/files/${b.dataset.reparse}/reparse`, { method: "POST" });
      loadFiles();
    });
    $("cabinetList").querySelectorAll("[data-del-att]").forEach((b) => b.onclick = async () => {
      await api(`/api/files/${b.dataset.delAtt}`, { method: "DELETE" });
      loadFiles();
    });
    $("cabinetList").querySelectorAll("[data-quote-att]").forEach((b) => b.onclick = () => {
      const att = state.files.find((x) => x.id === b.dataset.quoteAtt);
      if (att) {
        state.pendingAttachments.push(att);
        renderPendingFiles();
        switchView("chat");
      }
    });
  }

  function renderRuns() {
    $("runsTableWrap").innerHTML = state.runs.length ? `
      <table class="data-table">
        <thead><tr><th>成员</th><th>模型</th><th>状态</th><th>轮次</th><th>耗时</th><th>Token (入/出)</th><th>缓存命中</th><th>时间</th><th>操作</th></tr></thead>
        <tbody>
        ${state.runs.map((r) => {
          const cs = computeCacheStats(r.input_tokens, r.cache_read_tokens, r.cache_hit_rate);
          const cacheHtml = cs
            ? (cs.pct != null
                ? `${esc(cs.countStr)} (<span class="cache-stat-pct">${cs.pct}%</span>)`
                : esc(cs.countStr))
            : "-";
          return `
          <tr>
            <td>${esc(r.member_id)}</td>
            <td>${esc(r.model_used || "默认")}</td>
            <td><span class="status-pill ${esc(r.status)}">${esc(r.status)}</span></td>
            <td>hop ${r.hop}</td>
            <td>${r.duration_ms != null ? (r.duration_ms / 1000).toFixed(1) + "s" : "-"}</td>
            <td>${r.input_tokens != null ? fmtInt(r.input_tokens) : "-"} / ${r.output_tokens != null ? fmtInt(r.output_tokens) : "-"}</td>
            <td class="cache-stat-cell" title="${cs ? esc(cs.title) : ""}">${cacheHtml}</td>
            <td>${fmtTime(r.created_at)}</td>
            <td>
              <button class="mini-link-btn" data-open-run="${esc(r.id)}">详情</button>
              ${r.status === "running" || r.status === "queued"
                ? `<button class="mini-link-btn" style="color:var(--danger);margin-left:6px" data-kill-run="${esc(r.id)}">取消</button>`
                : (() => {
                    const st = getRetryButtonState(r.id, "重试");
                    return `<button class="mini-link-btn" style="margin-left:6px" data-retry-run="${esc(r.id)}" ${st.disabled ? "disabled" : ""}>${esc(st.label)}</button>`;
                  })()}
            </td>
          </tr>`;
        }).join("")}
        </tbody>
      </table>` : `<div style="color:var(--text-muted)">暂无运行记录。</div>`;
    $("runsTableWrap").querySelectorAll("[data-open-run]").forEach((b) => b.onclick = () => openRunModal(b.dataset.openRun));
    $("runsTableWrap").querySelectorAll("[data-kill-run]").forEach((b) => b.onclick = async () => {
      b.disabled = true;
      try { await api(`/api/runs/${b.dataset.killRun}/cancel`, { method: "POST" }); loadRuns(); }
      finally { b.disabled = false; }
    });
    $("runsTableWrap").querySelectorAll("[data-retry-run]").forEach((b) => b.onclick = () => triggerRetry(b.dataset.retryRun));
  }

  async function loadGlobalSettingsPane() {
    const pane = $("globalSettingsPane");
    if (!pane) return;
    pane.innerHTML = `<div class="adapter-card"><strong>全局设置</strong><div style="color:var(--text-muted);font-size:12px;margin-top:6px">正在读取…</div></div>`;
    let s;
    try {
      s = await api("/api/settings");
    } catch (err) {
      pane.innerHTML = `<div class="adapter-card"><strong>全局设置</strong><div style="color:var(--danger);font-size:12px;margin-top:6px">读取失败：${esc(err.message)}</div></div>`;
      return;
    }
    const current = Number(s?.global_concurrency) || 6;
    pane.innerHTML = `<div class="adapter-card">
        <strong>全局并发上限（所有群共享槽位）</strong>
        <div style="font-size:12px;color:var(--text-sub);margin:6px 0">当前生效：<strong>${esc(current)}</strong> · 运行中：${esc(Number(s?.active_slots) || 0)} 个。允许 1–32；调大立即唤醒排队任务，调小不打断在途任务。</div>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
          <input type="number" id="globalConcurrencyInput" min="1" max="32" step="1" value="${esc(current)}" />
          <button class="mini-btn" id="saveGlobalConcurrencyBtn" type="button">保存</button>
        </div>
        <div style="font-size:11.5px;color:var(--text-muted);margin-top:6px">提示：调高并发后请留意上游 API 429 限流与跨群同员工改同一份工作区文件的写冲突。</div>
      </div>`;
    const btn = $("saveGlobalConcurrencyBtn");
    if (!btn) return;
    btn.onclick = async () => {
      const raw = $("globalConcurrencyInput").value.trim();
      const val = Number(raw);
      if (!Number.isInteger(val) || val < 1 || val > 32) {
        showToast("全局并发上限需为 1–32 的整数", "error");
        return;
      }
      btn.disabled = true;
      try {
        const updated = await api("/api/settings", { method: "PATCH", body: JSON.stringify({ global_concurrency: val }) });
        showToast(`已更新全局并发上限为 ${updated.global_concurrency}`, "success");
        await loadGlobalSettingsPane();
      } catch (err) {
        showToast("保存失败：" + err.message, "error");
        btn.disabled = false;
      }
    };
  }

  async function loadAdaptersPane() {
    $("adaptersPane").innerHTML = `<div style="color:var(--text-muted)">正在探测本机 Harness…</div>`;
    const list = await api("/api/health/adapters");
    state.modelCatalog = await api("/api/models/catalog");
    const mcpSnippet = JSON.stringify({
      mcpServers: {
        "agent-group": {
          command: "f:\\dev\\agent-group\\.venv\\Scripts\\python.exe",
          args: ["-m", "agent_group", "mcp"],
          env: { AGENT_GROUP_URL: window.location.origin }
        }
      }
    }, null, 2);
    $("adaptersPane").innerHTML = list.map((a) => `
      <div class="adapter-card">
        <div style="display:flex;justify-content:space-between;align-items:center">
          <strong>${esc(a.harness)}</strong>
          <span class="status-pill ${a.available ? "succeeded" : "cancelled"}">${a.available ? "可用" : "未安装 / MCP 模式"}</span>
        </div>
        <div style="font-size:12.5px;color:var(--text-sub);margin-top:6px">${esc(a.detail)}</div>
        ${a.binary_path ? `<div style="font-size:11.5px;color:var(--text-muted);margin-top:4px">路径: <code>${esc(a.binary_path)}</code> ${a.version ? `· 版本: ${esc(a.version)}` : ""}</div>` : ""}
        <div style="font-size:11.5px;color:var(--text-muted);margin-top:4px">发现可选模型数: ${a.models?.length || 0}</div>
      </div>`).join("") + `
      <div class="adapter-card">
        <strong>Qoder CN / 桌面端活会话 MCP 接入配置</strong>
        <div style="font-size:12.5px;color:var(--text-sub);margin:6px 0">将以下配置填入 Qoder CN / Antigravity / Codex 的 MCP 设置，即可让桌面活会话进群发言：</div>
        <pre>${esc(mcpSnippet)}</pre>
      </div>`;
  }

  // ── Credential Vault (write-only admin panel; never stores secrets in JS/localStorage) ──
  let vaultAdminToken = "", vaultSeq = 0;
  function lockVault() {
    ++vaultSeq;
    vaultAdminToken = "";
    $("vaultPane")?.replaceChildren();
  }

  // Secrets are write-only. Never initialise a field with a stored credential.
  function vaultForm(item, choices) {
    const edit = !!item, meta = item?.meta || {};
    const groups = choices.filter(g => !g.thread?.archived);
    const controls = $("vaultEditor");
    const field = (id,label,type="text",value="") => `<label>${label}<input id="${id}" type="${type}" value="${esc(value)}" autocomplete="${type==="password"?"new-password":"off"}" spellcheck="false"></label>`;
    const secret = (id,label) => field(id,label,"password");
    controls.innerHTML = `
      <div class="vault-row"><strong>${edit?"编辑凭证":"新增凭证"}</strong><button type="button" id="vaultBack" class="mini-btn">取消</button></div>
      <div class="vault-hint">别名和用途可见，不要填入密码。密钥字段只写不读。${edit?"默认保留原密钥和授权。":""}</div>
      <div class="vault-grid">
        ${field("vAlias","别名（英文、数字、点、短横线或下划线）","text",item?.alias)}
        <label>凭证类型<select id="vKind" ${edit?"disabled":""}><option value="api_key">API Key</option><option value="http">HTTP 接口</option><option value="ssh">SSH 登录资料（仅保存）</option></select></label>
      </div>
      ${field("vDesc","用途说明（可选）","text",meta.description)}
      ${edit ? '<label><input type="checkbox" id="vChangeScope"> 重新指定授权（替换原有授权）</label>' : ""}
      <div id="vScope" ${edit?"hidden":""}>
        <label>授权会话<select id="vGroup"><option value="">请选择群和会话</option>${groups.map(g=>`<option value="${esc(g.id)}">${esc(g.name)} / ${esc(threadLabel(g))}</option>`).join("")}</select></label>
        <div id="vMembers" class="vault-row vault-hint">选择会话后勾选成员，不会自动授权给其他会话。</div>
      </div>
      ${edit ? '<label><input type="checkbox" id="vRotate"> 替换密钥或登录资料</label>' : ""}
      <div id="vDetails"></div>
      <div class="vault-row"><label><input type="checkbox" id="vEnabled" ${item?.enabled?"checked":""}> 启用凭证</label>
        <button type="button" id="vaultCreateBtn" class="btn-primary">保存凭证</button>
      </div>
      <div id="vError" role="alert" style="color:var(--danger)"></div>`;
    controls.hidden=false;
    const kind=$("vKind"), scope=$("vGroup"), members=$("vMembers"), details=$("vDetails");
    const save=$("vaultCreateBtn"), error=$("vError");
    kind.value=item?.kind || "api_key";
    let request=0;
    scope.onchange=async()=>{
      const seq=++request;
      members.textContent="正在加载成员…";
      if (!scope.value) { members.textContent="请选择会话"; return; }
      try {
        const rows=await api("/api/groups/"+encodeURIComponent(scope.value)+"/members");
        if (request!==seq || !members.isConnected) return;
        members.innerHTML=rows.filter(m=>m.adapter_type==="cli_worker").map(m=>
          `<label><input type="checkbox" value="${esc(m.id)}"> ${esc(m.display_name)} · @${esc(m.id)}</label>`
        ).join("") || "这个会话没有可授权的自动执行成员";
      } catch { if(request===seq)members.textContent="成员读取失败，请重新选择会话"; }
    };
    function refresh() {
      const replacing=!edit || $("vRotate").checked;
      const type=kind.value;
      if (type==="api_key") {
        details.innerHTML=`
          <div class="vault-grid">
            ${field("vEnv","成员 KeyEnv（留空时用别名）","text",meta.env_name)}
            ${replacing?secret("vKey","API Key"):""}
          </div>
          ${field("vBases","允许的 API 地址（多个用逗号分隔）","text",(meta.allowed_api_bases||[]).join(", "))}
          <div class="vault-hint">OpenAI 兼容成员的 KeyEnv 和 API 地址必须与这里匹配。保存不会修改成员配置。</div>`;
      } else if (type==="http") {
        const ops=meta.operations || {};
        const [name,op]=Object.entries(ops)[0]||["read",{}];
        const complex=Object.keys(ops).length>1 || op.allow_body || op.query_keys?.length || op.description;
        details.innerHTML=`
          ${replacing ? field("vBase","服务地址（不含令牌）")+secret("vKey","接口密钥")+
            '<label>认证方式<select id="vAuth"><option>Bearer</option><option>X-API-Key</option></select></label>' : ""}
          <label><input id="vAdvanced" type="checkbox" ${complex?"checked":""}> 高级操作白名单</label>
          <div id="vSimple" class="vault-grid" ${complex?"hidden":""}>
            ${field("vOp","操作名称","text",name)}
            <label>请求方法<select id="vMethod">${["GET","HEAD","POST","PUT","PATCH","DELETE","OPTIONS"].map(m=>`<option ${m===op.method?"selected":""}>${m}</option>`).join("")}</select></label>
            ${field("vPath","固定路径","text",op.path||"/")}
          </div>
          <label id="vAdvancedBox" ${complex?"":"hidden"}>白名单 JSON（非密钥）<textarea id="vOps" rows="4" spellcheck="false">${esc(JSON.stringify(ops,null,2))}</textarea></label>`;
        $("vAdvanced").onchange=()=>{ $("vSimple").hidden=$("vAdvanced").checked; $("vAdvancedBox").hidden=!$("vAdvanced").checked; };
      } else {
        details.innerHTML=replacing?`
          <div class="vault-grid">${field("vHost","主机")}${field("vPort","端口","number",22)}${field("vUser","用户名")}</div>
          ${secret("vPassword","登录密码（与私钥至少填一项）")}
          <label>私钥文件（可选，最多 64 KB）<input type="file" id="vKeyFile"></label>
          ${secret("vPass","私钥口令（可选）")}
          <div class="vault-hint">仅加密保存，不建立 SSH 连接。</div>`:"";
      }
    }
    kind.onchange=refresh;
    if(edit) {
      $("vRotate").onchange=refresh;
      $("vChangeScope").onchange=()=>{ $("vScope").hidden=!$("vChangeScope").checked; };
    }
    refresh();
    $("vaultBack").onclick=()=>{ controls.replaceChildren(); controls.hidden=true; };
    save.onclick=async()=>{
      if(save.disabled) return;
      save.disabled=true;
      error.textContent="";
      const text=id=>$(id).value.trim();
      const split=s=>s.split(/[,，\n]/).map(s=>s.trim()).filter(Boolean);
      try {
        const type=kind.value, replacing=!edit || $("vRotate").checked;
        const data={alias:text("vAlias"),kind:type,enabled:$("vEnabled").checked,meta:{description:text("vDesc")}};
        if(!/^[A-Za-z_][A-Za-z0-9_.-]{1,63}$/.test(data.alias)) throw Error("别名需 2–64 字符，以英文字母或下划线开头。");
        if(!edit || $("vChangeScope").checked) {
          const ids=Array.from(members.querySelectorAll("input:checked"),m=>m.value);
          if(!scope.value || !ids.length) throw Error("请选择一个会话和至少一位成员。");
          data.scope={group_ids:[scope.value],member_ids:ids};
        }
        if(type==="api_key") {
          data.meta.allowed_api_bases=split(text("vBases"));
          if(!data.meta.allowed_api_bases.length) throw Error("请填写允许的 API 地址。");
          data.meta.env_name=text("vEnv");
          if(replacing) data.payload={value:text("vKey")};
        } else if(type==="http") {
          if($("vAdvanced").checked) {
            try { data.meta.operations=JSON.parse(text("vOps")); } catch { throw Error("操作白名单 JSON 格式错误"); }
          } else {
            data.meta.operations={[text("vOp")]:{method:text("vMethod"),path:text("vPath")}};
          }
          if(replacing) data.payload={base_url:text("vBase"),secret:text("vKey"),
            ...(text("vAuth")==="Bearer"?{}:{auth_header:"X-API-Key",auth_prefix:""})};
        } else if(replacing) {
          const f=$("vKeyFile").files[0];
          if(!f && !$("vPassword").value) throw Error("请选择私钥文件或输入登录密码。");
          if(f && (!f.size || f.size>65536)) throw Error("私钥文件为空或超过 64 KB。");
          data.payload={host:text("vHost"),port:Number(text("vPort")),username:text("vUser"),
            password:$("vPassword").value,passphrase:$("vPass").value};
          if(!Number.isInteger(data.payload.port)||data.payload.port<1||data.payload.port>65535) throw Error("端口需为 1–65535。");
          if(f) {
            const key=await f.text();
            if(!/-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----/.test(key)) throw Error("请选择 PEM 或 OpenSSH 私钥文件。");
            data.payload.private_key=key;
          }
        }
        if(!save.isConnected || !vaultAdminToken) return;
        if(data.enabled && !confirm("确认按以上授权范围启用凭证？授权成员将可以使用它。")) return;
        await vaultAdminApi("/api/vault/items"+(edit?"/"+encodeURIComponent(item.id):""),{method:edit?"PUT":"POST",body:JSON.stringify(data)});
        if(!save.isConnected) return;
        controls.replaceChildren();
        showToast("凭证已保存","success");
        await loadVaultPane();
      } catch(err) { error.textContent=err.message.length<120 && !err.message.includes("[object") ? err.message : "保存失败，请检查配置。"; }
      finally { save.disabled=false; }
    };
    $("vAlias").focus();
  }



  async function vaultAdminApi(url, opts = {}) {
    return api(url, {
      ...opts,
      headers: { "Content-Type":"application/json", ...(opts.headers || {}), "X-Vault-Admin-Token": vaultAdminToken },
      redirect: "error", cache: "no-store",
    });
  }

  async function loadVaultPane() {
    const pane = $("vaultPane");
    if (!pane) return;
    const seq=++vaultSeq;
    if (!["localhost","127.0.0.1","[::1]"].includes(location.hostname)) { lockVault(); return; }
    let status = { dpapi_available: false, item_count: 0, admin_token_file: "" };
    try { status = await api("/api/vault/status"); } catch { if(seq===vaultSeq) pane.textContent="无法连接凭证库"; return; }
    if(seq!==vaultSeq) return;
    pane.innerHTML = `
      <div class="adapter-card vault-card">
        <strong>凭证库 · ${Number(status.item_count)} 条</strong>
        <div class="vault-hint">仅限本机管理 · Windows 加密${status.dpapi_available?"可用":"不可用"} · 离开设置页自动锁定</div>
        ${status.admin_token_source==="env" ? "" : '<div class="vault-hint">当前服务未开启管理模式。请先退出托盘程序，再用「凭证管理启动.cmd」启动，设置临时令牌。</div>'}
        <div class="vault-row">
          <input id="vaultAdminTokenInput" type="password" autocomplete="off" placeholder="${vaultAdminToken ? "管理令牌已在本页内存中" : "输入管理令牌（AGENT_GROUP_VAULT_ADMIN_TOKEN）"}">
          <button id="vaultConnectBtn" type="button" class="mini-btn">${vaultAdminToken ? "刷新" : "连接"}</button>
          ${vaultAdminToken ? '<button id="vaultDisconnectBtn" type="button" class="mini-btn">断开</button>' : ""}
        </div>
        <div class="vault-hint">支持 API Key、HTTP 绑定接口和 SSH 登录资料。仅向指定会话与成员授权，SSH 仅保存，不执行。</div>
      </div>
      <div id="vaultItemsPane"></div>
      <div id="vaultAuditPane"></div>`;
    const input = $("vaultAdminTokenInput");
    $("vaultConnectBtn").disabled = status.admin_token_source !== "env" || !status.dpapi_available;
    input.disabled = $("vaultConnectBtn").disabled;
    input.onkeydown = e => { if(!e.isComposing && e.key==="Enter") $("vaultConnectBtn").click(); };
    $("vaultConnectBtn").onclick = async () => {
      const val = (input.value || "").trim();
      if (val) vaultAdminToken = val;
      input.value = "";
      if (!vaultAdminToken) { showToast("请输入凭证库管理令牌", "error"); return; }
      await loadVaultPane();
    };
    const disc = $("vaultDisconnectBtn");
    if (disc) disc.onclick = async () => { vaultAdminToken = ""; await loadVaultPane(); };
    if (!vaultAdminToken) {
      $("vaultItemsPane").innerHTML = '<div class="adapter-card vault-hint">连接后管理凭证（只写不读）、作用域与审计。</div>';
      $("vaultAuditPane").innerHTML = "";
      return;
    }
    let items = [], choices = [];
    let audit = [];
    try {
      const res = await vaultAdminApi("/api/vault/items");
      if(seq!==vaultSeq) return;
      items = res.items || [];
      choices = await api("/api/groups");
      if(seq!==vaultSeq) return;
      const aud = await vaultAdminApi("/api/vault/audit?limit=30");
      if(seq!==vaultSeq) return;
      audit = aud.audit || [];
    } catch (err) {
      if(seq!==vaultSeq) return;
      vaultAdminToken = "";
      $("vaultItemsPane").innerHTML = `<div class="adapter-card vault-hint">读取失败：${esc(err.message)}</div>`;
      return;
    }
    const labelFor=id=>{const g=choices.find(x=>x.id===id);return g ? g.name+" / "+threadLabel(g) : id;};
    const rows = items.map(it => `
      <tr>
        <td>${esc(it.alias)}</td><td>${esc(it.kind)}</td>
        <td>${esc((it.scope?.group_ids || []).map(labelFor).join(","))} / ${esc((it.scope?.member_ids || []).join(","))}</td>
        <td>${it.enabled ? "启用" : "停用"}</td>
        <td>${esc(it.meta?.description || "")}</td>
        <td><button type="button" class="mini-btn" data-vault-edit="${esc(it.id)}">编辑</button> <button type="button" class="mini-btn" data-vault-toggle="${esc(it.id)}" data-vault-enabled="${it.enabled ? "1" : "0"}">${it.enabled ? "停用" : "启用"}</button> <button type="button" class="mini-btn" data-vault-del="${esc(it.id)}">删除</button></td>
      </tr>`).join("");
    const auditRows = audit.map(a => `
      <tr><td>${esc(a.ts)}</td><td>${esc(a.actor)}</td><td>${esc(a.action)}</td><td>${esc(a.result)}</td><td>${esc(a.item_alias || "")}</td><td><code>${esc(JSON.stringify(a.detail || {}))}</code></td></tr>
    `).join("");
    $("vaultItemsPane").innerHTML = `
      <div class="adapter-card vault-card">
        <div class="vault-row"><button type="button" class="btn-primary" id="vaultNew">＋ 新增凭证</button></div>
        <div class="vault-editor" id="vaultEditor" hidden></div>
        <strong>已保存条目（不回显明文）</strong>
        <table class="vault-table"><thead><tr><th>别名</th><th>类型</th><th>群 / 成员</th><th>状态</th><th>说明</th><th></th></tr></thead><tbody>${rows || '<tr><td colspan="6" class="vault-hint">暂无条目</td></tr>'}</tbody></table>
      </div>`;
    $("vaultAuditPane").innerHTML = `
      <div class="adapter-card vault-card">
        <strong>审计记录（最近 30 条，不含密钥/query/header）</strong>
        <table class="vault-table"><thead><tr><th>时间</th><th>主体</th><th>动作</th><th>结果</th><th>别名</th><th>详情</th></tr></thead><tbody>${auditRows || '<tr><td colspan="6" class="vault-hint">暂无审计</td></tr>'}</tbody></table>
      </div>`;
    $("vaultNew").onclick=()=>vaultForm(null,choices);
    pane.querySelectorAll("[data-vault-edit]").forEach(btn=>{
      btn.onclick=()=>vaultForm(items.find(it=>it.id===btn.dataset.vaultEdit),choices);
    });
    pane.querySelectorAll("[data-vault-toggle]").forEach(btn => {
      btn.onclick = async () => {
        if(btn.dataset.vaultEnabled !== "1" && !confirm("确认启用此凭证供已授权的成员使用？")) return;
        try {
          await vaultAdminApi(`/api/vault/items/${encodeURIComponent(btn.dataset.vaultToggle)}`, {
            method: "PUT",
            body: JSON.stringify({ enabled: btn.dataset.vaultEnabled !== "1" }),
          });
          await loadVaultPane();
        } catch (err) { showToast("更新失败：" + err.message, "error"); }
      };
    });
    pane.querySelectorAll("[data-vault-del]").forEach(btn => {
      btn.onclick = async () => {
        if (!confirm("确认删除该凭证？")) return;
        try {
          await vaultAdminApi(`/api/vault/items/${encodeURIComponent(btn.dataset.vaultDel)}`, { method: "DELETE" });
          showToast("已删除", "success");
          await loadVaultPane();
        } catch (err) { showToast("删除失败：" + err.message, "error"); }
      };
    });
  }

  // ── Modals ─────────────────────────────────────────────────────────────────

  function openModal(title, bodyHtml, opts = {}) {
    // A form opened while B loads still belongs to the visible group A.
    if (pendingGroupId && loadedGroupId && loadedGroupId === state.currentGroupId) {
      ++groupSelectSeq;
      pendingGroupId = null;
      $("composerInput").readOnly = false;
    }
    cancelShortcutRecording(true);
    if (typeof state.modalCleanup === "function") {
      try { state.modalCleanup(); } catch {}
      state.modalCleanup = null;
    }
    $("modalTitle").textContent = title;
    $("modalBody").innerHTML = bodyHtml;
    $("modalCard").classList.toggle("wide", !!opts.wide);
    $("modalBackdrop").hidden = false;
  }
  function showToast(message, type = "info", durationMs = 3200) {
    const container = $("toastContainer");
    if (!container) return;
    const el = document.createElement("div");
    el.className = `toast-item ${type}`;
    el.textContent = String(message || "");
    container.appendChild(el);
    setTimeout(() => {
      el.classList.add("leaving");
      setTimeout(() => el.remove(), 220);
    }, durationMs);
  }

  function closeModal() {
    if (typeof state.modalCleanup === "function") {
      try { state.modalCleanup(); } catch {}
      state.modalCleanup = null;
    }
    $("modalCard").classList.remove("wide");
    $("modalBackdrop").hidden = true;
  }

  // ── Quick Group Picker (remote-talk / keyboard) ─────────────────────────────
  const pickerState = { open: false, items: [], active: 0, prevFocus: null };

  function renderGroupPicker(keyword = "") {
    const kw = String(keyword || "").trim().toLowerCase();
    const list = (state.groups || []).filter(g => !g.thread?.archived).filter((g) =>
      !kw || String(g.thread?.title || "").toLowerCase().includes(kw) || String(g.name || "").toLowerCase().includes(kw) || String(g.id || "").toLowerCase().includes(kw)
    );
    pickerState.items = list;
    if (pickerState.active >= list.length) pickerState.active = Math.max(0, list.length - 1);
    const box = $("groupPickerList");
    if (!box) return;
    box.innerHTML = list.length
      ? list.map((g, i) => `
        <div class="group-picker-item ${i === pickerState.active ? "active" : ""}" role="option"
             aria-selected="${i === pickerState.active}" data-gid="${esc(g.id)}" data-idx="${i}">
          <span class="group-picker-name">${esc(g.name || g.id)}${g.thread ? " · " + esc(g.thread.title) : ""}</span>
          <span class="group-picker-meta">${g.active_goal ? "🎯 " + esc(g.active_goal) : esc(g.id)}</span>
        </div>`).join("")
      : `<div class="group-picker-empty">没有匹配的群聊</div>`;
    box.querySelectorAll('[role="option"]').forEach((el) => {
      el.onclick = () => pickGroup(el.dataset.gid);
      el.onmouseenter = () => {
        pickerState.active = Number(el.dataset.idx) || 0;
        box.querySelectorAll('[role="option"]').forEach((it, idx) => {
          it.classList.toggle("active", idx === pickerState.active);
          it.setAttribute("aria-selected", idx === pickerState.active ? "true" : "false");
        });
      };
    });
    const activeEl = box.querySelector(".group-picker-item.active");
    if (activeEl && typeof activeEl.scrollIntoView === "function") {
      activeEl.scrollIntoView({ block: "nearest" });
    }
  }

  function openGroupPicker() {
    if (!$("groupPickerModal") || !$("modalBackdrop").hidden) return;
    cancelShortcutRecording(true);
    pickerState.open = true;
    pickerState.active = Math.max(0, state.groups.filter(g => !g.thread?.archived).findIndex(g => g.id === state.currentGroupId));
    pickerState.prevFocus = document.activeElement;
    $("groupPickerModal").hidden = false;
    $("groupPickerFilter").value = "";
    renderGroupPicker("");
    $("groupPickerFilter").focus();
  }

  function closeGroupPicker(restoreFocus = true) {
    const modal = $("groupPickerModal");
    if (modal) modal.hidden = true;
    pickerState.open = false;
    if (restoreFocus && pickerState.prevFocus && typeof pickerState.prevFocus.focus === "function") {
      try { pickerState.prevFocus.focus(); } catch {}
    }
  }

  function moveGroupPicker(delta) {
    const len = pickerState.items.length;
    if (!len) return;
    pickerState.active = (pickerState.active + delta + len) % len;
    renderGroupPicker($("groupPickerFilter")?.value || "");
  }

  function pickGroup(groupId) {
    if (!groupId) return;
    closeGroupPicker(false);
    switchView("chat");
    selectGroup(groupId).catch(reportSwitchFailure);
  }

  function reportSwitchFailure(err) {
    showToast("切群失败：" + err.message, "error");
  }

  function cycleGroup(dir) {
    if (!$("modalBackdrop").hidden) return;
    const current = pendingGroupId || state.currentGroupId;
    const order = state.knobRows?.order ?? (state.groups || []).filter(g => !g.thread?.archived).map(g => g.id);
    if (!order.length) return;
    const idx = order.indexOf(current);
    // A collapsed, filtered or archived selection sits between two visible rows.
    const gap = state.knobRows?.gaps.get(current) ?? 0;
    const step = idx < 0 ? gap + (dir < 0 ? -1 : 0) : idx + dir;
    const target = order[(step + order.length) % order.length];
    if (target === current) return;
    switchView("chat");
    selectGroup(target).then(() => {
      if (!pendingGroupId && state.currentGroupId === target) {
        $("groupList").querySelector?.(".thread-line.selected")?.scrollIntoView({block:"nearest"});
      }
    }).catch(reportSwitchFailure);
  }

  function buildGroupedModelSelectHtml(selectId, options, currentVal, placeholderText) {
    const groups = new Map();
    for (const o of options) {
      const gname = o.group || "可选模型";
      if (!groups.has(gname)) groups.set(gname, []);
      groups.get(gname).push(o);
    }
    const optsHtml = [`<option value="">${esc(placeholderText)}</option>`];
    const hasCurrent = options.some((o) => o.id === currentVal);
    if (currentVal && !hasCurrent) {
      optsHtml.push(`<option value="${esc(currentVal)}" selected>${esc(currentVal)}（自定义）</option>`);
    }
    for (const [gname, list] of groups.entries()) {
      const inner = list.map((o) => `<option value="${esc(o.id)}" ${o.id === currentVal ? "selected" : ""}>${esc(o.label)}</option>`).join("");
      optsHtml.push(`<optgroup label="${esc(gname)}">${inner}</optgroup>`);
    }
    return `<select id="${esc(selectId)}">${optsHtml.join("")}</select>`;
  }

  function renderAvatarEditorPreview(el, { url, color, text }) {
    if (!el) return;
    el.style.background = color || "#0099ff";
    if (url) {
      el.innerHTML = `<img src="${esc(url)}" alt="${esc(text || "?")}" onerror="this.parentElement.textContent=this.alt" />`;
    } else {
      el.textContent = text || "?";
    }
  }

  function buildBuiltinAvatarGridHtml(avatars, selectedUrl) {
    if (!avatars.length) return `<span class="form-hint">暂无内置头像</span>`;
    return avatars.map((a) => `
      <button type="button" class="builtin-avatar-opt${selectedUrl === a.url ? " selected" : ""}" data-builtin-url="${esc(a.url)}" title="${esc(a.name)}">
        <img src="${esc(a.url)}" alt="${esc(a.name)}" />
        <span>${esc(a.name.replace(/\.[^.]+$/, ""))}</span>
      </button>`).join("");
  }

  async function openOwnerProfileModal() {
    const avatars = await loadBuiltinAvatars();
    const o = state.owner || {};
    let selectedUrl = o.avatar_url || null;
    let selectedColor = o.color || "#0099ff";
    let pendingFile = null;
    let previewObjectUrl = null;

    openModal("群主资料卡片", `
      <div class="avatar-editor-box">
        <div class="avatar-preview-col">
          <div class="avatar avatar-me avatar-lg" id="ownPreview" style="background:${esc(selectedColor)}"></div>
          <span class="form-hint" id="ownAvatarStatus">${selectedUrl ? "已选图片" : "色块文字"}</span>
        </div>
        <div class="avatar-controls-col">
          <div class="avatar-upload-row">
            <button type="button" class="mini-btn" id="ownUploadBtn">上传本地图片</button>
            <input type="file" id="ownFileInput" accept="image/png,image/jpeg,image/webp,image/gif" hidden />
            <button type="button" class="mini-btn" id="ownClearBtn">仅用色块文字</button>
          </div>
          <div class="form-grid-2">
            <div class="form-field">
              <label>群主昵称</label>
              <input id="ownName" maxlength="32" value="${esc(o.display_name || "群主")}" placeholder="群主" />
            </div>
            <div class="form-field">
              <label>头像文字（最多 4 字）</label>
              <input id="ownText" maxlength="4" value="${esc(o.avatar_text || "主")}" placeholder="主" />
            </div>
          </div>
          <div class="color-swatch-row" id="ownSwatches">
            ${AVATAR_COLORS.map((c) => `<button type="button" class="color-swatch${c.toLowerCase() === selectedColor.toLowerCase() ? " active" : ""}" data-swatch="${c}" style="background:${c}" title="${c}"></button>`).join("")}
            <input type="color" id="ownColorInput" value="${esc(selectedColor)}" title="自定义颜色" style="width:26px;height:22px;padding:0;border:none;background:transparent;cursor:pointer" />
          </div>
        </div>
      </div>
      <div class="form-field">
        <label>选择内置头像</label>
        <div class="builtin-avatar-grid" id="ownBuiltins">${buildBuiltinAvatarGridHtml(avatars, selectedUrl)}</div>
      </div>
      <div class="modal-form-error" id="ownErr" hidden></div>
      <div class="modal-actions">
        <button type="button" class="mini-btn" id="ownCancel">取消</button>
        <button type="button" class="btn-primary" id="ownSave">保存资料</button>
      </div>
    `);

    const revokePreview = () => {
      if (previewObjectUrl) {
        URL.revokeObjectURL(previewObjectUrl);
        previewObjectUrl = null;
      }
    };
    state.modalCleanup = revokePreview;

    const refreshPreview = () => {
      const nameVal = ($("ownName").value || "").trim() || "群主";
      const txt = ($("ownText").value || "").trim() || nameVal.slice(0, 1) || "主";
      renderAvatarEditorPreview($("ownPreview"), {
        url: previewObjectUrl || selectedUrl,
        color: selectedColor,
        text: txt,
      });
      $("ownAvatarStatus").textContent = pendingFile ? "待上传本地图" : selectedUrl ? "已选图片" : "色块文字";
      $("ownBuiltins").querySelectorAll(".builtin-avatar-opt").forEach((el) => {
        el.classList.toggle("selected", !pendingFile && el.dataset.builtinUrl === selectedUrl);
      });
      $("ownSwatches").querySelectorAll(".color-swatch").forEach((el) => {
        el.classList.toggle("active", el.dataset.swatch.toLowerCase() === selectedColor.toLowerCase());
      });
    };
    refreshPreview();

    $("ownUploadBtn").onclick = () => $("ownFileInput").click();
    $("ownFileInput").onchange = (e) => {
      const f = e.target.files?.[0];
      if (!f) return;
      revokePreview();
      pendingFile = f;
      previewObjectUrl = URL.createObjectURL(f);
      refreshPreview();
    };
    $("ownClearBtn").onclick = () => {
      revokePreview();
      pendingFile = null;
      selectedUrl = null;
      $("ownFileInput").value = "";
      refreshPreview();
    };
    $("ownName").oninput = refreshPreview;
    $("ownText").oninput = refreshPreview;
    $("ownColorInput").oninput = (e) => { selectedColor = e.target.value; refreshPreview(); };
    $("ownSwatches").querySelectorAll(".color-swatch").forEach((sw) => {
      sw.onclick = () => {
        selectedColor = sw.dataset.swatch;
        $("ownColorInput").value = selectedColor;
        refreshPreview();
      };
    });
    $("ownBuiltins").querySelectorAll(".builtin-avatar-opt").forEach((btn) => {
      btn.onclick = () => {
        revokePreview();
        pendingFile = null;
        selectedUrl = btn.dataset.builtinUrl;
        $("ownFileInput").value = "";
        refreshPreview();
      };
    });
    $("ownCancel").onclick = closeModal;
    $("ownSave").onclick = async () => {
      const btn = $("ownSave");
      const errBox = $("ownErr");
      errBox.hidden = true;
      const displayName = ($("ownName").value || "").trim() || "群主";
      const avatarText = ($("ownText").value || "").trim() || displayName.slice(0, 1) || "主";
      btn.disabled = true;
      btn.textContent = "保存中…";
      try {
        let updated;
        if (pendingFile) {
          await api("/api/owner", {
            method: "PATCH",
            body: JSON.stringify({
              display_name: displayName,
              avatar_text: avatarText,
              color: selectedColor,
            }),
          });
          const fd = new FormData();
          fd.append("file", pendingFile);
          updated = await api("/api/owner/avatar", { method: "POST", body: fd });
        } else {
          updated = await api("/api/owner", {
            method: "PATCH",
            body: JSON.stringify({
              display_name: displayName,
              avatar_text: avatarText,
              color: selectedColor,
              avatar_url: selectedUrl || "",
            }),
          });
        }
        if (updated && typeof updated === "object") {
          state.owner = {
            display_name: updated.display_name || displayName,
            avatar_text: updated.avatar_text || avatarText,
            color: updated.color || selectedColor,
            avatar_url: updated.avatar_url || null,
          };
        }
        renderOwnerRail();
        renderMessages(false);
        closeModal();
        showToast("已更新群主资料卡片", "success");
      } catch (err) {
        errBox.textContent = `保存失败：${err.message}`;
        errBox.hidden = false;
        btn.disabled = false;
        btn.textContent = "保存资料";
      }
    };
  }

  async function openAvatarPickerModal(member) {
    if (!member) return;
    const avatars = await loadBuiltinAvatars();
    let selectedUrl = member.avatar_url || null;
    let selectedColor = member.color || "#0099ff";
    let pendingFile = null;
    let previewObjectUrl = null;

    openModal(`更换头像 · ${member.display_name}`, `
      <div class="avatar-editor-box">
        <div class="avatar-preview-col">
          <div class="avatar avatar-lg" id="avPickPreview" style="background:${esc(selectedColor)}"></div>
          <span class="form-hint">512×512 PNG</span>
        </div>
        <div class="avatar-controls-col">
          <div class="avatar-upload-row">
            <button type="button" class="mini-btn" id="avPickUploadBtn">上传本地图片</button>
            <input type="file" id="avPickFileInput" accept="image/png,image/jpeg,image/webp,image/gif" hidden />
            <button type="button" class="mini-btn" id="avPickClearBtn">仅用色块文字</button>
          </div>
          <div class="form-field">
            <label>头像文字（最多 2-3 字）</label>
            <input id="avPickText" maxlength="4" value="${esc(member.avatar_text || member.id.slice(0, 2).toUpperCase())}" />
          </div>
          <div class="color-swatch-row" id="avPickSwatches">
            ${AVATAR_COLORS.map((c) => `<button type="button" class="color-swatch${c === selectedColor ? " active" : ""}" data-swatch="${c}" style="background:${c}" title="${c}"></button>`).join("")}
            <input type="color" id="avPickColorInput" value="${esc(selectedColor)}" title="自定义颜色" style="width:26px;height:22px;padding:0;border:none;background:transparent;cursor:pointer" />
          </div>
        </div>
      </div>
      <div class="form-field">
        <label>选择内置头像</label>
        <div class="builtin-avatar-grid" id="avPickBuiltins">${buildBuiltinAvatarGridHtml(avatars, selectedUrl)}</div>
      </div>
      <div class="modal-form-error" id="avPickErr" hidden></div>
      <div class="modal-actions">
        <button type="button" class="mini-btn" id="avPickCancel">取消</button>
        <button type="button" class="btn-primary" id="avPickSave">保存头像</button>
      </div>
    `);

    const revokePreview = () => {
      if (previewObjectUrl) {
        URL.revokeObjectURL(previewObjectUrl);
        previewObjectUrl = null;
      }
    };
    state.modalCleanup = revokePreview;

    const refreshPreview = () => {
      const txt = ($("avPickText").value || "").trim() || member.id.slice(0, 2).toUpperCase();
      renderAvatarEditorPreview($("avPickPreview"), { url: previewObjectUrl || selectedUrl, color: selectedColor, text: txt });
      $("avPickBuiltins").querySelectorAll(".builtin-avatar-opt").forEach((el) => {
        el.classList.toggle("selected", !pendingFile && el.dataset.builtinUrl === selectedUrl);
      });
      $("avPickSwatches").querySelectorAll(".color-swatch").forEach((el) => {
        el.classList.toggle("active", el.dataset.swatch.toLowerCase() === selectedColor.toLowerCase());
      });
    };
    refreshPreview();

    $("avPickUploadBtn").onclick = () => $("avPickFileInput").click();
    $("avPickFileInput").onchange = (e) => {
      const f = e.target.files?.[0];
      if (!f) return;
      revokePreview();
      pendingFile = f;
      previewObjectUrl = URL.createObjectURL(f);
      refreshPreview();
    };
    $("avPickClearBtn").onclick = () => {
      revokePreview();
      pendingFile = null;
      selectedUrl = null;
      $("avPickFileInput").value = "";
      refreshPreview();
    };
    $("avPickText").oninput = refreshPreview;
    $("avPickColorInput").oninput = (e) => { selectedColor = e.target.value; refreshPreview(); };
    $("avPickSwatches").querySelectorAll(".color-swatch").forEach((sw) => {
      sw.onclick = () => {
        selectedColor = sw.dataset.swatch;
        $("avPickColorInput").value = selectedColor;
        refreshPreview();
      };
    });
    $("avPickBuiltins").querySelectorAll(".builtin-avatar-opt").forEach((btn) => {
      btn.onclick = () => {
        revokePreview();
        pendingFile = null;
        selectedUrl = btn.dataset.builtinUrl;
        $("avPickFileInput").value = "";
        refreshPreview();
      };
    });
    $("avPickCancel").onclick = closeModal;
    $("avPickSave").onclick = async () => {
      const btn = $("avPickSave");
      const errBox = $("avPickErr");
      errBox.hidden = true;
      btn.disabled = true;
      btn.textContent = "保存中…";
      try {
        const avatarText = ($("avPickText").value || "").trim() || member.id.slice(0, 2).toUpperCase();
        if (pendingFile) {
          await api(`/api/members/${member.id}`, {
            method: "PATCH",
            body: JSON.stringify({ color: selectedColor, avatar_text: avatarText }),
          });
          const fd = new FormData();
          fd.append("file", pendingFile);
          await api(`/api/members/${member.id}/avatar`, { method: "POST", body: fd });
        } else {
          await api(`/api/members/${member.id}`, {
            method: "PATCH",
            body: JSON.stringify({
              color: selectedColor,
              avatar_text: avatarText,
              avatar_url: selectedUrl || "",
            }),
          });
        }
        await syncMembersAfterChange();
        closeModal();
        showToast(`已更新「${member.display_name}」的头像`, "success");
      } catch (err) {
        errBox.textContent = `保存失败：${err.message}`;
        errBox.hidden = false;
        btn.disabled = false;
        btn.textContent = "保存头像";
      }
    };
  }

  async function openEmployeeModal(mode = "create", member = null) {
    const isEdit = mode === "edit";
    const isClone = mode === "clone";
    const avatars = await loadBuiltinAvatars();

    const defaultId = isEdit
      ? member.id
      : isClone
        ? `${member.id}-copy`.toLowerCase().replace(/[^a-z0-9_-]/g, "").slice(0, 32)
        : "";
    const defaultName = isEdit
      ? member.display_name
      : isClone
        ? `${member.display_name} 副本`
        : "";
    const defaultTitle = (isEdit || isClone) ? (member.group_title || "") : "";
    let currentHarness = (isEdit || isClone) ? (member.harness || "codex") : "codex";
    const defaultModel = (isEdit || isClone) ? (member.model || "") : "";
    const defaultApiBase = (isEdit || isClone) ? (member.api_base || "") : "";
    const defaultApiKeyEnv = (isEdit || isClone) ? (member.api_key_env || "") : "";
    const defaultRole = (isEdit || isClone) ? (member.role_prompt || "") : "";
    const defaultTimeout = (isEdit || isClone) ? (member.timeout_sec ?? 28800) : 28800;
    let selectedColor = (isEdit || isClone) ? (member.color || "#0099ff") : "#0099ff";
    let selectedAvatarUrl = (isEdit || isClone) ? (member.avatar_url || null) : null;
    const defaultAvatarText = (isEdit || isClone) ? (member.avatar_text || "") : "";
    let pendingAvatarFile = null;
    let previewObjectUrl = null;

    const modalTitle = isEdit
      ? `编辑员工 · ${member.display_name}`
      : isClone
        ? `克隆员工 · 来自 @${member.id}`
        : "新建员工（空白表单）";

    const harnessOptionsHtml = HARNESS_OPTIONS.map((h) => `<option value="${esc(h.id)}" ${h.id === currentHarness ? "selected" : ""}>${esc(h.label)}</option>`).join("");
    // Include custom harness if an existing member uses one outside the default list
    const extraHarnessHtml = HARNESS_OPTIONS.some((h) => h.id === currentHarness)
      ? ""
      : `<option value="${esc(currentHarness)}" selected>${esc(currentHarness)}（当前）</option>`;

    openModal(modalTitle, `
      <div class="form-grid-2">
        <div class="form-field">
          <label>员工 ID（必填，[a-z0-9_-]{1,32}）</label>
          <input id="empId" value="${esc(defaultId)}" placeholder="如：deepseek-r1 / reviewer_a" ${isEdit ? "readonly" : ""} />
        </div>
        <div class="form-field">
          <label>昵称（必填）</label>
          <input id="empName" value="${esc(defaultName)}" placeholder="群聊显示名称" />
        </div>
      </div>
      <div class="form-grid-2">
        <div class="form-field">
          <label>专属头衔</label>
          <input id="empTitle" value="${esc(defaultTitle)}" placeholder="如：群主助理 / 审查员" />
        </div>
        <div class="form-field">
          <label>超时时间（秒）</label>
          <input id="empTimeout" type="number" min="10" max="86400" value="${esc(defaultTimeout)}" />
        </div>
      </div>
      <div class="form-grid-2">
        <div class="form-field">
          <label>底座 Harness</label>
          <select id="empHarness">${extraHarnessHtml}${harnessOptionsHtml}</select>
        </div>
        <div class="form-field">
          <label>接入类型（自动联动）</label>
          <div class="adapter-auto-badge" id="empAdapterBadge">${esc(adapterTypeForHarness(currentHarness))}</div>
        </div>
      </div>
      <div class="form-field" id="empModelField">
        <label>模型（按渠道下拉选择，或手动输入）</label>
        <div id="empModelSelectWrap"></div>
        <input id="empModelInput" value="${esc(defaultModel)}" placeholder="留空表示跟随底座默认模型；也可直接输入 provider/model" />
      </div>
      <div class="openai-compat-box" id="empOpenaiBox" ${currentHarness === "openai_compat" ? "" : "hidden"}>
        <div class="sec-label">OpenAI 兼容 API 配置（仅存环境变量名，不存明文 API Key）</div>
        <div class="form-grid-2">
          <div class="form-field">
            <label>API Base URL</label>
            <input id="empApiBase" value="${esc(defaultApiBase)}" placeholder="https://api.deepseek.com/v1" />
          </div>
          <div class="form-field">
            <label>API Key 环境变量名</label>
            <input id="empApiKeyEnv" value="${esc(defaultApiKeyEnv)}" placeholder="DEEPSEEK_API_KEY（本地端点可留空）" />
          </div>
        </div>
      </div>
      <div class="form-field">
        <label>RP 性格与职责人设</label>
        <textarea id="empRole" rows="4" placeholder="描述该员工的性格、口吻、擅长领域与分工…">${esc(defaultRole)}</textarea>
      </div>
      <div class="form-field">
        <label>头像设置（支持上传本地图片自动裁 512×512 PNG / 内置头像 / 色块文字）</label>
        <div class="avatar-editor-box">
          <div class="avatar-preview-col">
            <div class="avatar avatar-lg" id="empAvatarPreview" style="background:${esc(selectedColor)}"></div>
            <span class="form-hint" id="empAvatarStatus">${selectedAvatarUrl ? "已选图片" : "色块文字"}</span>
          </div>
          <div class="avatar-controls-col">
            <div class="avatar-upload-row">
              <button type="button" class="mini-btn" id="empUploadAvatarBtn">上传本地图片</button>
              <input type="file" id="empAvatarFileInput" accept="image/png,image/jpeg,image/webp,image/gif" hidden />
              <button type="button" class="mini-btn" id="empClearAvatarBtn">仅用色块文字</button>
              <input id="empAvatarText" maxlength="4" value="${esc(defaultAvatarText)}" placeholder="文字如 AI" style="width:84px;padding:4px 8px;border:1px solid var(--border);border-radius:6px;background:var(--bg-panel);font-size:12px" />
            </div>
            <div class="color-swatch-row" id="empColorSwatches">
              ${AVATAR_COLORS.map((c) => `<button type="button" class="color-swatch${c.toLowerCase() === selectedColor.toLowerCase() ? " active" : ""}" data-swatch="${c}" style="background:${c}" title="${c}"></button>`).join("")}
              <input type="color" id="empColorInput" value="${esc(selectedColor)}" title="自定义颜色" style="width:26px;height:22px;padding:0;border:none;background:transparent;cursor:pointer" />
            </div>
            <div class="builtin-avatar-grid" id="empBuiltinAvatars">${buildBuiltinAvatarGridHtml(avatars, selectedAvatarUrl)}</div>
          </div>
        </div>
      </div>
      <div class="modal-form-error" id="empFormErr" hidden></div>
      <div class="modal-actions">
        <button type="button" class="mini-btn" id="empCancelBtn">取消</button>
        <button type="button" class="btn-primary" id="empSaveBtn">${isEdit ? "保存修改" : isClone ? "克隆员工" : "创建员工"}</button>
      </div>
    `, { wide: true });

    const revokePreview = () => {
      if (previewObjectUrl) {
        URL.revokeObjectURL(previewObjectUrl);
        previewObjectUrl = null;
      }
    };
    state.modalCleanup = revokePreview;

    const rebuildModelSelect = (harness) => {
      const wrap = $("empModelSelectWrap");
      const isMcp = harness === "mcp_live";
      if (isMcp) {
        wrap.innerHTML = `<div class="form-hint">MCP 活会话由桌面端自行控制模型，无需在此指定。</div>`;
        $("empModelInput").placeholder = "MCP 活会话由桌面端控制";
        return;
      }
      const options = state.modelCatalog[harness] || [];
      wrap.innerHTML = buildGroupedModelSelectHtml("empModelSelect", options, $("empModelInput").value.trim(), "跟随底座默认 / 下拉按渠道选择");
      $("empModelInput").placeholder = harness === "openai_compat"
        ? "如 deepseek-chat / gpt-4o-mini / qwen2.5-coder"
        : "留空表示跟随底座默认模型；也可直接输入 provider/model";
      const sel = $("empModelSelect");
      if (sel) sel.onchange = () => { $("empModelInput").value = sel.value; };
    };

    const syncHarnessUI = () => {
      const h = $("empHarness").value;
      currentHarness = h;
      $("empAdapterBadge").textContent = adapterTypeForHarness(h);
      $("empOpenaiBox").hidden = h !== "openai_compat";
      rebuildModelSelect(h);
    };

    const refreshAvatarPreview = () => {
      const idVal = ($("empId").value || "").trim();
      const txt = ($("empAvatarText").value || "").trim() || (idVal ? idVal.slice(0, 2).toUpperCase() : "AI");
      renderAvatarEditorPreview($("empAvatarPreview"), {
        url: previewObjectUrl || selectedAvatarUrl,
        color: selectedColor,
        text: txt,
      });
      $("empAvatarStatus").textContent = pendingAvatarFile ? "待上传本地图" : selectedAvatarUrl ? "已选图片" : "色块文字";
      $("empBuiltinAvatars").querySelectorAll(".builtin-avatar-opt").forEach((el) => {
        el.classList.toggle("selected", !pendingAvatarFile && el.dataset.builtinUrl === selectedAvatarUrl);
      });
      $("empColorSwatches").querySelectorAll(".color-swatch").forEach((el) => {
        el.classList.toggle("active", el.dataset.swatch.toLowerCase() === selectedColor.toLowerCase());
      });
    };

    syncHarnessUI();
    refreshAvatarPreview();

    $("empHarness").onchange = syncHarnessUI;
    $("empId").oninput = refreshAvatarPreview;
    $("empAvatarText").oninput = refreshAvatarPreview;
    $("empUploadAvatarBtn").onclick = () => $("empAvatarFileInput").click();
    $("empAvatarFileInput").onchange = (e) => {
      const f = e.target.files?.[0];
      if (!f) return;
      revokePreview();
      pendingAvatarFile = f;
      previewObjectUrl = URL.createObjectURL(f);
      refreshAvatarPreview();
    };
    $("empClearAvatarBtn").onclick = () => {
      revokePreview();
      pendingAvatarFile = null;
      selectedAvatarUrl = null;
      $("empAvatarFileInput").value = "";
      refreshAvatarPreview();
    };
    $("empColorInput").oninput = (e) => { selectedColor = e.target.value; refreshAvatarPreview(); };
    $("empColorSwatches").querySelectorAll(".color-swatch").forEach((sw) => {
      sw.onclick = () => {
        selectedColor = sw.dataset.swatch;
        $("empColorInput").value = selectedColor;
        refreshAvatarPreview();
      };
    });
    $("empBuiltinAvatars").querySelectorAll(".builtin-avatar-opt").forEach((btn) => {
      btn.onclick = () => {
        revokePreview();
        pendingAvatarFile = null;
        selectedAvatarUrl = btn.dataset.builtinUrl;
        $("empAvatarFileInput").value = "";
        refreshAvatarPreview();
      };
    });
    $("empCancelBtn").onclick = closeModal;

    $("empSaveBtn").onclick = async () => {
      const errBox = $("empFormErr");
      errBox.hidden = true;
      const id = ($("empId").value || "").trim().toLowerCase();
      const displayName = ($("empName").value || "").trim();
      const groupTitle = ($("empTitle").value || "").trim() || "群友";
      const harness = $("empHarness").value;
      const adapterType = adapterTypeForHarness(harness);
      const modelVal = ($("empModelInput").value || "").trim();
      const apiBaseVal = harness === "openai_compat" ? (($("empApiBase").value || "").trim() || null) : null;
      const apiKeyEnvVal = harness === "openai_compat" ? (($("empApiKeyEnv").value || "").trim() || null) : null;
      const rolePrompt = $("empRole").value || "";
      const timeoutSec = Math.max(10, Math.min(86400, Number($("empTimeout").value) || 28800));
      const avatarText = ($("empAvatarText").value || "").trim() || id.slice(0, 2).toUpperCase();

      if (!isEdit && !MEMBER_ID_RE.test(id)) {
        errBox.textContent = "员工 ID 格式不正确：仅支持小写字母、数字、下划线和短横线（1-32 位）。";
        errBox.hidden = false;
        return;
      }
      if (!displayName) {
        errBox.textContent = "请填写员工昵称。";
        errBox.hidden = false;
        return;
      }

      const btn = $("empSaveBtn");
      btn.disabled = true;
      btn.textContent = "提交中…";
      try {
        let targetId = id;
        if (mode === "create") {
          await api("/api/members", {
            method: "POST",
            body: JSON.stringify({
              id,
              display_name: displayName,
              group_title: groupTitle,
              adapter_type: adapterType,
              harness,
              color: selectedColor,
              avatar_text: avatarText,
              avatar_url: selectedAvatarUrl,
              role_prompt: rolePrompt,
              model: modelVal || null,
              api_base: apiBaseVal,
              api_key_env: apiKeyEnvVal,
              timeout_sec: timeoutSec,
            }),
          });
        } else if (mode === "clone") {
          const cloned = await api(`/api/members/${member.id}/clone`, {
            method: "POST",
            body: JSON.stringify({
              new_id: id,
              display_name: displayName,
              group_title: groupTitle,
              model: modelVal || null,
              role_prompt: rolePrompt,
            }),
          });
          targetId = cloned?.id || id;
          await api(`/api/members/${targetId}`, {
            method: "PATCH",
            body: JSON.stringify({
              harness,
              adapter_type: adapterType,
              color: selectedColor,
              avatar_text: avatarText,
              avatar_url: selectedAvatarUrl || "",
              api_base: apiBaseVal,
              clear_api_base: !apiBaseVal,
              api_key_env: apiKeyEnvVal,
              clear_api_key_env: !apiKeyEnvVal,
              timeout_sec: timeoutSec,
            }),
          });
        } else {
          await api(`/api/members/${member.id}`, {
            method: "PATCH",
            body: JSON.stringify({
              display_name: displayName,
              group_title: groupTitle,
              adapter_type: adapterType,
              harness,
              color: selectedColor,
              avatar_text: avatarText,
              avatar_url: selectedAvatarUrl || "",
              role_prompt: rolePrompt,
              model: modelVal || null,
              clear_model: !modelVal,
              api_base: apiBaseVal,
              clear_api_base: !apiBaseVal,
              api_key_env: apiKeyEnvVal,
              clear_api_key_env: !apiKeyEnvVal,
              timeout_sec: timeoutSec,
            }),
          });
          targetId = member.id;
        }

        if (pendingAvatarFile) {
          const fd = new FormData();
          fd.append("file", pendingAvatarFile);
          await api(`/api/members/${targetId}/avatar`, { method: "POST", body: fd });
        }

        await syncMembersAfterChange();
        closeModal();
        showToast(
          mode === "create" ? `已创建员工 @${targetId}` : mode === "clone" ? `已克隆生成 @${targetId}` : `已保存 @${targetId}`,
          "success"
        );
      } catch (err) {
        errBox.textContent = `操作失败：${err.message}`;
        errBox.hidden = false;
        btn.disabled = false;
        btn.textContent = isEdit ? "保存修改" : isClone ? "克隆员工" : "创建员工";
      }
    };
  }

  async function openInviteMemberModal() {
    if (!state.currentGroupId) {
      showToast("请先选择一个群聊", "error");
      return;
    }
    await loadAllMembers();
    const inGroupIds = new Set(state.members.map((m) => m.id));
    const candidates = state.allMembers.filter((m) => !inGroupIds.has(m.id));
    if (!candidates.length) {
      openModal("拉人进群", `
        <div class="contacts-empty" style="padding:20px 8px">
          通讯录中所有员工都已在本群内啦。
        </div>
        <div class="modal-actions" style="justify-content:space-between">
          <button type="button" class="mini-btn" id="invNewEmpBtn">＋ 新建员工</button>
          <button type="button" class="btn-primary" id="invCloseBtn">关闭</button>
        </div>
      `);
      $("invCloseBtn").onclick = closeModal;
      $("invNewEmpBtn").onclick = () => openEmployeeModal("create");
      return;
    }

    openModal(`拉人进群 · ${state.currentGroup?.name || ""}`, `
      <div class="form-hint">勾选要拉入本群的通讯录员工：</div>
      <div class="invite-checklist" id="inviteChecklist">
        ${candidates.map((m) => `
          <label class="invite-check-row" data-inv-row="${esc(m.id)}">
            <input type="checkbox" value="${esc(m.id)}" />
            ${renderAvatar(m, "avatar-sm")}
            <div class="invite-check-info">
              <div class="invite-check-top">
                <strong>${esc(m.display_name)}</strong>
                <span class="contact-id">@${esc(m.id)}</span>
                ${m.group_title ? `<span class="qq-title-badge" style="background:${esc(m.color || "#0099ff")}">${esc(m.group_title)}</span>` : ""}
                <span class="harness-chip ${esc(m.harness || "")}">${esc(m.harness || m.adapter_type)}</span>
              </div>
              <div class="invite-check-sub">${esc(m.adapter_type === "mcp_live" ? "MCP 活会话" : (m.model || "默认模型"))}${m.api_base ? ` · ${esc(m.api_base)}` : ""}</div>
            </div>
          </label>`).join("")}
      </div>
      <div class="modal-form-error" id="invErr" hidden></div>
      <div class="modal-actions" style="justify-content:space-between">
        <button type="button" class="mini-btn" id="invNewEmpBtn">＋ 新建员工</button>
        <div style="display:flex;gap:8px">
          <button type="button" class="mini-btn" id="invCancelBtn">取消</button>
          <button type="button" class="btn-primary" id="invConfirmBtn" disabled>拉入所选 (0)</button>
        </div>
      </div>
    `);

    const syncInvBtn = () => {
      const checked = [...$("inviteChecklist").querySelectorAll('input[type="checkbox"]:checked')];
      $("inviteChecklist").querySelectorAll(".invite-check-row").forEach((row) => {
        row.classList.toggle("checked", !!row.querySelector("input")?.checked);
      });
      const btn = $("invConfirmBtn");
      btn.disabled = checked.length === 0;
      btn.textContent = `拉入所选 (${checked.length})`;
    };
    $("inviteChecklist").querySelectorAll('input[type="checkbox"]').forEach((cb) => {
      cb.addEventListener("change", syncInvBtn);
    });
    $("invCancelBtn").onclick = closeModal;
    $("invNewEmpBtn").onclick = () => openEmployeeModal("create");
    $("invConfirmBtn").onclick = async () => {
      const ids = [...$("inviteChecklist").querySelectorAll('input[type="checkbox"]:checked')].map((i) => i.value);
      if (!ids.length) return;
      const btn = $("invConfirmBtn");
      const errBox = $("invErr");
      errBox.hidden = true;
      btn.disabled = true;
      btn.textContent = "拉入中…";
      const results = await Promise.allSettled(
        ids.map((mid) => api(`/api/groups/${state.currentGroupId}/members/add`, {
          method: "POST",
          body: JSON.stringify({ member_id: mid }),
        }))
      );
      const okCount = results.filter((r) => r.status === "fulfilled").length;
      const failed = results.filter((r) => r.status === "rejected");
      await syncMembersAfterChange();
      if (failed.length) {
        errBox.textContent = `成功拉入 ${okCount} 人，失败 ${failed.length} 人：${failed[0].reason?.message || "未知错误"}`;
        errBox.hidden = false;
        btn.disabled = false;
        syncInvBtn();
      } else {
        closeModal();
        showToast(`已拉入 ${okCount} 位员工进群`, "success");
      }
    };
  }

  async function openMemberProfile(memberId) {
    const m = memberById(memberId);
    if (!m) return;
    const options = state.modelCatalog[m.harness] || [];
    const isMcp = m.adapter_type === "mcp_live";
    const isAdmin = isGroupAdmin(m.id);
    const groupSelectHtml = isMcp ? "" : buildGroupedModelSelectHtml("pfGroupModelSelect", options, m.model_override || "", "跟随全局默认 / 下拉按渠道选择");
    const globalSelectHtml = isMcp ? "" : buildGroupedModelSelectHtml("pfGlobalModelSelect", options, m.model || "", "跟随 CLI 默认 / 下拉按渠道选择");
    openModal(`群资料卡片 · ${m.display_name}`, `
      <div class="profile-hero">
        ${renderAvatar(m, "avatar-lg")}
        <div>
          <div style="font-size:16px;font-weight:700;display:flex;align-items:center;gap:6px;flex-wrap:wrap">${esc(m.display_name)}${renderAdminBadge(m.id)}<span class="qq-title-badge" style="background:${esc(m.color)}">${esc(m.effective_group_title)}</span></div>
          <div style="font-size:12px;color:var(--text-muted);margin-top:3px">@${esc(m.id)} · ${esc(m.harness || m.adapter_type)} · ${esc(m.adapter_type)} · 会话模式: ${esc(m.context_mode)}</div>
        </div>
      </div>
      <div class="profile-actions-bar">
        <button type="button" class="mini-btn" id="pfChangeAvatar">换头像</button>
        <button type="button" class="mini-btn admin-btn" id="pfToggleAdmin">${isAdmin ? "卸任管理员" : "设为群管理员"}</button>
        <button type="button" class="mini-btn" id="pfCloneEmp">克隆员工</button>
        <button type="button" class="mini-btn danger" id="pfKickMember">请出本群</button>
      </div>
      <div class="form-field">
        <label>本群专属头衔</label>
        <input id="pfTitle" value="${esc(m.title_override || m.group_title)}" />
      </div>
      <div class="form-field">
        <label>模型（本群覆盖，留空则用全局默认：${esc(m.model || "CLI 默认")}）</label>
        ${groupSelectHtml}
        <input id="pfGroupModel" value="${esc(m.model_override || "")}" placeholder="${isMcp ? "MCP 活会话由桌面端控制" : "已选完整 provider/model，也可手动输入"}" />
      </div>
      <div class="form-field">
        <label>全局默认模型</label>
        ${globalSelectHtml}
        <input id="pfGlobalModel" value="${esc(m.model || "")}" placeholder="留空表示跟随 CLI 默认模型" />
      </div>
      <div class="form-field">
        <label>RP 性格与职责人设（本群）</label>
        <textarea id="pfRole" rows="4">${esc(m.effective_role_prompt)}</textarea>
      </div>
      <div class="form-field" style="flex-direction:row;align-items:center;gap:14px">
        <label><input id="pfEnabled" type="checkbox" ${m.effective_enabled ? "checked" : ""} /> 启用该成员</label>
        <label style="margin-left:auto">超时(秒) <input id="pfTimeout" type="number" min="10" max="86400" value="${m.timeout_sec}" style="width:84px" /></label>
      </div>
      <div id="pfSessionInfo" style="font-size:11px;color:var(--text-muted);background:var(--bg-hover,#f4f5f7);padding:6px 10px;border-radius:6px;margin-bottom:8px;line-height:1.5">
        会话状态：加载中…
      </div>
      <div class="modal-actions" style="justify-content:space-between">
        <button class="mini-btn" id="pfResetSession">重置会话记忆</button>
        <div style="display:flex;gap:8px">
          <button class="mini-btn" id="pfCancel">关闭</button>
          <button class="btn-primary" id="pfSave">保存</button>
        </div>
      </div>
    `);
    $("pfCancel").onclick = closeModal;
    $("pfChangeAvatar").onclick = () => openAvatarPickerModal(m);
    $("pfToggleAdmin").onclick = async () => {
      const btn = $("pfToggleAdmin");
      btn.disabled = true;
      try {
        const payload = isAdmin
          ? { member_id: null }
          : { member_id: m.id, admin_mode: state.currentGroup?.admin_mode || "proactive" };
        const updatedGroup = await api(`/api/groups/${state.currentGroupId}/admin`, {
          method: "POST",
          body: JSON.stringify(payload),
        });
        if (updatedGroup && typeof updatedGroup === "object") {
          state.currentGroup = updatedGroup;
        }
        renderGroupHeader();
        renderMembers();
        renderMessages(false);
        renderDrafts(false);
        loadGroups().catch(() => {});
        closeModal();
        showToast(isAdmin ? `已卸任「${m.display_name}」的群管理员` : `已任命「${m.display_name}」为群管理员`, "success");
      } catch (err) {
        btn.disabled = false;
        showToast(`操作失败：${err.message}`, "error");
      }
    };
    $("pfCloneEmp").onclick = () => openEmployeeModal("clone", m);
    $("pfKickMember").onclick = async () => {
      if (!confirm(`确定将「${m.display_name}」(@${m.id}) 请出本群？\n（仅移出当前群聊，不会从通讯录删除。）`)) return;
      try {
        await api(`/api/groups/${state.currentGroupId}/members/${m.id}`, { method: "DELETE" });
        await syncMembersAfterChange();
        closeModal();
        showToast(`已将 @${m.id} 请出本群`, "success");
      } catch (err) {
        showToast(`操作失败：${err.message}`, "error");
      }
    };
    const gSel = $("pfGroupModelSelect");
    if (gSel) gSel.onchange = () => { $("pfGroupModel").value = gSel.value; };
    const glSel = $("pfGlobalModelSelect");
    if (glSel) glSel.onchange = () => { $("pfGlobalModel").value = glSel.value; };
    $("pfResetSession").onclick = async () => {
      await api(`/api/groups/${state.currentGroupId}/members/${m.id}/reset-session`, { method: "POST" });
      closeModal();
    };
    api(`/api/groups/${state.currentGroupId}/members/${m.id}/session`).then((s) => {
      const box = $("pfSessionInfo");
      if (!box || !s) return;
      const sid = s.native_session_id ? `${s.native_session_id.slice(0, 12)}…` : "无";
      const resetNote = s.last_reset_reason ? ` · 最近重置: ${s.last_reset_reason}` : "";
      box.textContent = `模式: ${s.context_mode} · Epoch: ${s.session_epoch ?? 0} · 游标: #${s.last_seen_msg_id ?? 0} · 轮次: ${s.turn_count ?? 0} · Token: ${s.total_input_tokens ?? 0}/${s.total_output_tokens ?? 0} · 会话ID: ${sid}${resetNote}`;
    }).catch(() => {
      const box = $("pfSessionInfo");
      if (box) box.textContent = "会话状态：暂不可用";
    });
    $("pfSave").onclick = async () => {
      const gmVal = $("pfGlobalModel").value.trim();
      await api(`/api/members/${m.id}`, {
        method: "PATCH",
        body: JSON.stringify({ model: gmVal || null, clear_model: !gmVal, timeout_sec: Number($("pfTimeout").value) || 28800 }),
      });
      const ovVal = $("pfGroupModel").value.trim();
      await api(`/api/groups/${state.currentGroupId}/members/${m.id}`, {
        method: "PATCH",
        body: JSON.stringify({
          model_override: ovVal || null,
          clear_model_override: !ovVal,
          title_override: $("pfTitle").value.trim() || null,
          role_override: $("pfRole").value,
          enabled_override: $("pfEnabled").checked,
        }),
      });
      state.members = await api(`/api/groups/${state.currentGroupId}/members`);
      renderMembers();
      closeModal();
    };
  }

  async function openRunModal(runId) {
    const r = await api(`/api/runs/${runId}`);
    const cs = computeCacheStats(r.input_tokens, r.cache_read_tokens, r.cache_hit_rate);
    const cacheDetail = cs ? `${cs.countStr} / ${cs.pct != null ? cs.pct + "%" : "-"}` : "- / -";
    openModal(`Run 详情 · ${r.id}`, `
      <div style="font-size:12.5px">成员: <strong>${esc(r.member_id)}</strong> · 模型: <code>${esc(r.model_used || "default")}</code> · 状态: <span class="status-pill ${esc(r.status)}">${esc(r.status)}</span></div>
      <div style="font-size:12px;color:var(--text-muted)">耗时: ${r.duration_ms ?? "-"} ms · Token 入/出: ${r.input_tokens != null ? fmtInt(r.input_tokens) : "-"} / ${r.output_tokens != null ? fmtInt(r.output_tokens) : "-"} · 缓存读取 Token / 命中率: <span class="${cs && cs.pct != null ? "cache-stat-pct" : ""}">${esc(cacheDetail)}</span></div>
      ${r.error_summary ? `<div style="color:var(--danger);font-size:12.5px">错误: ${esc(r.error_summary)}</div>` : ""}
      <div class="form-field"><label>完整 Prompt</label><div class="code-box">${esc(r.prompt_text || "(空)")}</div></div>
      <div class="form-field"><label>Stdout</label><div class="code-box">${esc(r.stdout_text || "(空)")}</div></div>
      <div class="form-field"><label>Stderr</label><div class="code-box">${esc(r.stderr_text || "(空)")}</div></div>
      <div class="modal-actions">
        ${r.status === "running" || r.status === "queued"
          ? `<button class="btn-danger" id="rmCancel">取消任务</button>`
          : (() => {
              const st = getRetryButtonState(runId, "重新执行");
              return `<button class="btn-primary" id="rmRetry" data-run-id="${esc(runId)}" ${st.disabled ? "disabled" : ""}>${esc(st.label)}</button>`;
            })()}
      </div>
    `);
    const rc = $("rmCancel");
    if (rc) rc.onclick = async () => {
      rc.disabled = true;
      try { await api(`/api/runs/${runId}/cancel`, { method: "POST" }); closeModal(); }
      finally { rc.disabled = false; }
    };
    const rr = $("rmRetry");
    if (rr) rr.onclick = async () => {
      const ok = await triggerRetry(runId);
      if (ok) closeModal();
    };
  }

  function fileOpenButton(a) {
    if (!["127.0.0.1","localhost","[::1]"].includes(location.hostname) ||
        !(sourceFile.test(a.original_name) || /\.(pdf|docx|xlsx|pptx|png|jpe?g|webp|gif|txt|log)$/i.test(a.original_name))) return "";
    return `<button type="button" class="mini-btn" data-open-att="${esc(a.id)}" data-name="${esc(a.original_name)}">打开原件</button>`;
  }

  async function openFilePreview(attId) {
    const a = await api(`/api/files/${attId}/preview`);
    openModal(`文件预览 · ${a.original_name}`, `
      <div style="font-size:12px;color:var(--text-sub)">类型: ${a.source_type === "local_ref" ? "本机路径引用" : "群文件柜上传"} · ${fmtSize(a.size_bytes)} · 解析器: <code>${esc(a.parser_used)}</code> · 状态: ${esc(a.parse_status)}</div>
      <div style="font-size:11.5px;color:var(--text-muted);word-break:break-all">原件: ${esc(a.storage_path)}</div>
      ${a.thumb_path ? `<img src="/api/files/${esc(a.id)}/thumb" style="max-width:100%;max-height:220px;object-fit:contain;border-radius:8px;background:var(--bg-hover)" />` : ""}
      <div class="code-box">${esc(a.extracted_text || "(无提取文本)")}</div>
      <div class="modal-actions">
        ${fileOpenButton(a)}
        <a class="btn-primary" style="text-decoration:none" href="/api/files/${esc(a.id)}/download">下载原件</a>
      </div>
    `);
  }

  function buildGroupModeFieldsHtml(prefix, triggerMode = "smart", accessMode = "readonly") {
    const tVal = TRIGGER_MODES[triggerMode] ? triggerMode : "smart";
    const aVal = ACCESS_MODES[accessMode] ? accessMode : "readonly";
    return `
      <div class="form-field">
        <label>触发模式（无 @ 时如何路由）</label>
        <select id="${prefix}TriggerMode">
          <option value="smart" ${tVal === "smart" ? "selected" : ""}>智能接话（默认：自动路由给上一位或相关成员）</option>
          <option value="mention" ${tVal === "mention" ? "selected" : ""}>严格 @（只有被 @ 的成员才会回复）</option>
          <option value="all" ${tVal === "all" ? "selected" : ""}>全员回复（每条消息默认触发全部启用成员）</option>
        </select>
      </div>
      <div class="form-field">
        <label>工作区权限模式</label>
        <select id="${prefix}AccessMode">
          <option value="readonly" ${aVal === "readonly" ? "selected" : ""}>🛡 只读排查（默认：禁止写入与危险参数）</option>
          <option value="workspace_write" ${aVal === "workspace_write" ? "selected" : ""}>✏️ 工作区读写（允许修改绑定工作区内的文件）</option>
          <option value="full_access" ${aVal === "full_access" ? "selected" : ""}>⚡ 完全权限（danger-full-access）</option>
        </select>
      </div>
      <div class="access-warning-box" id="${prefix}AccessWarn" ${aVal === "full_access" ? "" : "hidden"}>
        ⚠️ <strong>高风险提示（danger-full-access）：</strong>完全权限模式会放开 CLI 危险参数（如 <code>danger-full-access</code>、<code>--dangerously-skip-permissions</code>），Agent 可直接执行命令、修改/删除文件且跳过审批。仅在你完全信任当前群聊与任务时开启！
      </div>
    `;
  }

  function bindAccessWarnToggle(prefix) {
    const sel = $(`${prefix}AccessMode`);
    const warn = $(`${prefix}AccessWarn`);
    if (sel && warn) {
      sel.onchange = () => { warn.hidden = sel.value !== "full_access"; };
    }
  }

  function openGroupSettings(focusFieldId = null) {
    const g = state.currentGroup;
    if (!g) return;
    const speechSeconds = speechPrefs.get(g.id) ?? g.wait_seconds;
    const prevAvatarUrl = g.avatar_url || null;
    const prevAdminId = g.admin_member_id || null;
    const prevAdminMode = g.admin_mode || "proactive";
    let selectedAvatarUrl = prevAvatarUrl;
    let pendingAvatarFile = null;
    let previewObjectUrl = null;
    let avatarDirty = false;

    const adminOptionsHtml = [
      `<option value="" ${!prevAdminId ? "selected" : ""}>无（不设群管理员）</option>`,
      ...state.members.map((m) => {
        const hint = m.adapter_type === "mcp_live" ? "（MCP 活会话）" : !m.effective_enabled ? "（已禁用）" : "";
        return `<option value="${esc(m.id)}" ${m.id === prevAdminId ? "selected" : ""}>${esc(m.display_name)} (@${esc(m.id)})${hint}</option>`;
      }),
    ].join("");

    openModal("群设置", `
      <div class="form-field">
        <label>群头像</label>
        <div class="avatar-editor-box">
          <div class="avatar-preview-col">
            <div class="avatar-group avatar-group-lg" id="gsAvatarPreview"></div>
            <span class="form-hint" id="gsAvatarStatus">${prevAvatarUrl ? "已设置图片" : "默认首字"}</span>
          </div>
          <div class="avatar-controls-col">
            <div class="avatar-upload-row">
              <button type="button" class="mini-btn" id="gsAvatarUploadBtn">上传群头像</button>
              <input type="file" id="gsAvatarFileInput" accept="image/png,image/jpeg,image/webp,image/gif" hidden />
              <button type="button" class="mini-btn" id="gsAvatarBuiltinBtn">选内置图</button>
              <button type="button" class="mini-btn" id="gsAvatarResetBtn">恢复默认</button>
            </div>
            <div class="form-hint">圆角方形 QQ 群头像，上传图片自动裁切为 512×512 PNG。</div>
          </div>
        </div>
        <div class="builtin-avatar-grid" id="gsAvatarBuiltins" style="margin-top:6px" hidden></div>
      </div>
      <div class="form-field"><label>群名称（本群所有会话共享名称、成员、工作区与权限）</label><input id="gsName" value="${esc(g.name)}" /></div>
      <div class="form-field"><label>群公告</label><textarea id="gsAnn" rows="3">${esc(g.announcement)}</textarea></div>
      <div class="form-field"><label>绑定工作区路径（可选）</label><input id="gsWs" value="${esc(g.workspace_path || "")}" placeholder="如 F:\\dev\\my-project" /></div>
      <div class="form-grid-2">
        <div class="form-field">
          <label>群管理员（新会话默认继承）</label>
          <select id="gsAdminMember">${adminOptionsHtml}</select>
        </div>
        <div class="form-field">
          <label>主持强度</label>
          <select id="gsAdminMode">
            <option value="proactive" ${prevAdminMode === "proactive" ? "selected" : ""}>全程主动主持（默认）</option>
            <option value="light" ${prevAdminMode === "light" ? "selected" : ""}>轻度主持</option>
          </select>
        </div>
      </div>
      <div class="form-hint" style="margin-top:-6px">任命或卸任会影响当前会话及以后新建的会话，不改其他已有会话。主动主持会跟进成员回复；轻度主持仅在需要时接话。</div>
      ${buildGroupModeFieldsHtml("gs", g.trigger_mode || "smart", g.access_mode || "readonly")}
      <div class="form-field">
        <label>RP 氛围模式</label>
        <select id="gsRp">
          <option value="light" ${g.rp_mode === "light" ? "selected" : ""}>轻度 RP（推荐：自然 AI 娘性格 + 清晰结论）</option>
          <option value="rich" ${g.rp_mode === "rich" ? "selected" : ""}>丰富 RP（更鲜活互怼接梗 + 保证事实准确）</option>
          <option value="off" ${g.rp_mode === "off" ? "selected" : ""}>严肃工程（关闭角色口癖）</option>
        </select>
      </div>
      <div class="form-field">
        <label for="gsSpeech">连发等待时间 · 仅本会话</label>
        <select id="gsSpeech" ${speechSeconds == null ? "disabled" : ""}>
          ${[2,5,10,20,30,0].map(s=>`<option value="${s}" ${s===speechSeconds?"selected":""}>${s?s+" 秒":"等我说完（手动）"}</option>`).join("")}
        </select>
        <small style="color:var(--text-muted)">${speechSeconds==null ? "请重启服务后设置。" : "每发一句重新计时，自动模式最长等 2 分钟。选「等我说完」后，输入框留空按回车或点发送才回复。"}</small>
      </div>
      <div class="form-field"><label>自动接力轮数上限</label><input id="gsHops" type="number" min="1" max="50" value="${g.max_relay_hops}" /></div>
      <div class="form-field">
        <label for="gsStall">管理员巡检 · 仅本会话</label>
        <select id="gsStall" ${g.stall_minutes == null ? "disabled" : ""}>
          ${[0,10,15,30,60].map(n => `<option value="${n}" ${n===(g.stall_minutes||0)?"selected":""}>${n ? "连续 "+n+" 分钟无进展，自动打断当前任务" : "仅提醒，不自动打断"}</option>`).join("")}
        </select>
        <small style="color:var(--text-muted)">${g.stall_minutes == null ? "请重启后台服务后设置。" : "需智能接话和主动主持。5 分钟先提醒，有新进展重新计时。保留排队任务；长时间静默的正常工作也可能被中断。"}</small>
      </div>
      <div class="form-field">
        <label for="gsAutoExtend">达到上限后自动续轮 · 仅本会话</label>
        <select id="gsAutoExtend" ${g.auto_extend_limit == null ? "disabled" : ""}>
          ${[0,1,2,3].map(n => `<option value="${n}" ${n === (g.auto_extend_limit || 0) ? "selected" : ""}>${n ? "最多续 "+n+" 次" : "关闭（手动继续）"}</option>`).join("")}
        </select>
        <small style="color:var(--text-muted)">${g.auto_extend_limit == null ? "请先重启后台服务。" :
          "普通接力每次 +6 轮，每条新对话链单独计数；长程目标每次 +60 轮，每个目标单独计数。会额外使用模型额度。当前已续：接力 "+g.relay_extensions+" 次，目标 "+g.goal_extensions+" 次。"}</small>
      </div>
      <div class="modal-form-error" id="gsErr" hidden></div>
      <div class="modal-actions" style="justify-content:space-between">
        <button class="btn-danger" id="gsDel">删除群聊</button>
        <div style="display:flex;gap:8px">
          <button class="mini-btn" id="gsCancel">取消</button>
          <button class="btn-primary" id="gsSave">保存</button>
        </div>
      </div>
    `);

    const revokePreview = () => {
      if (previewObjectUrl) {
        URL.revokeObjectURL(previewObjectUrl);
        previewObjectUrl = null;
      }
    };
    state.modalCleanup = revokePreview;

    const refreshGroupAvatarPreview = () => {
      const previewEl = $("gsAvatarPreview");
      const fallback = (($("gsName")?.value || g.name || "群").trim().slice(0, 1) || "群");
      const url = previewObjectUrl || selectedAvatarUrl;
      if (previewEl) {
        if (url) {
          previewEl.innerHTML = `<img src="${esc(url)}" alt="${esc(fallback)}" onerror="this.parentElement.textContent=this.alt" />`;
        } else {
          previewEl.textContent = fallback;
        }
      }
      const statusEl = $("gsAvatarStatus");
      if (statusEl) {
        statusEl.textContent = pendingAvatarFile ? "待上传本地图" : selectedAvatarUrl ? "已设置图片" : "默认首字";
      }
      $("gsAvatarBuiltins")?.querySelectorAll(".builtin-avatar-opt").forEach((el) => {
        el.classList.toggle("selected", !pendingAvatarFile && el.dataset.builtinUrl === selectedAvatarUrl);
      });
    };
    refreshGroupAvatarPreview();

    const bindBuiltinClickHandlers = () => {
      $("gsAvatarBuiltins")?.querySelectorAll(".builtin-avatar-opt").forEach((btn) => {
        btn.onclick = () => {
          revokePreview();
          pendingAvatarFile = null;
          selectedAvatarUrl = btn.dataset.builtinUrl;
          avatarDirty = true;
          $("gsAvatarFileInput").value = "";
          refreshGroupAvatarPreview();
        };
      });
    };

    $("gsName").oninput = refreshGroupAvatarPreview;
    $("gsAvatarUploadBtn").onclick = () => $("gsAvatarFileInput").click();
    $("gsAvatarFileInput").onchange = (e) => {
      const f = e.target.files?.[0];
      if (!f) return;
      revokePreview();
      pendingAvatarFile = f;
      avatarDirty = true;
      previewObjectUrl = URL.createObjectURL(f);
      refreshGroupAvatarPreview();
    };
    $("gsAvatarBuiltinBtn").onclick = async () => {
      const grid = $("gsAvatarBuiltins");
      if (!grid) return;
      if (!grid.hidden) {
        grid.hidden = true;
        return;
      }
      const avatars = await loadBuiltinAvatars();
      grid.innerHTML = buildBuiltinAvatarGridHtml(avatars, pendingAvatarFile ? null : selectedAvatarUrl);
      bindBuiltinClickHandlers();
      grid.hidden = false;
    };
    $("gsAvatarResetBtn").onclick = () => {
      revokePreview();
      pendingAvatarFile = null;
      selectedAvatarUrl = null;
      avatarDirty = true;
      $("gsAvatarFileInput").value = "";
      refreshGroupAvatarPreview();
    };
    $("gsCancel").onclick = closeModal;

    bindAccessWarnToggle("gs");
    if (focusFieldId && $(focusFieldId)) {
      setTimeout(() => $(focusFieldId)?.focus(), 30);
    }
    $("gsSave").onclick = async () => {
      const btn = $("gsSave");
      const errBox = $("gsErr");
      errBox.hidden = true;
      btn.disabled = true;
      btn.textContent = "保存中…";
      try {
        const patchBody = {
          name: $("gsName").value.trim() || g.name,
          announcement: $("gsAnn").value,
          workspace_path: $("gsWs").value.trim() || null,
          trigger_mode: $("gsTriggerMode").value,
          access_mode: $("gsAccessMode").value,
          rp_mode: $("gsRp").value,
          max_relay_hops: Number($("gsHops").value) || 6,
          ...($("gsAutoExtend").disabled ? {} : {auto_extend_limit:Number($("gsAutoExtend").value)}),
          ...($("gsStall").disabled ? {} : {stall_minutes:Number($("gsStall").value)}),
        };
        const waitControl = $("gsSpeech");
        if (!waitControl.disabled && Number(waitControl.value)!==speechSeconds) {
          const seconds = Number(waitControl.value);
          await api(`/api/groups/${g.id}/speech-window`, {method:"POST",body:JSON.stringify({seconds})});
          speechPrefs.set(g.id,seconds);
          refreshAutoHint(g.id);
        }
        if (avatarDirty && !pendingAvatarFile) {
          patchBody.avatar_url = selectedAvatarUrl || "";
        }
        let latestGroup = await api(`/api/groups/${g.id}`, {
          method: "PATCH",
          body: JSON.stringify(patchBody),
        });
        if (pendingAvatarFile) {
          const fd = new FormData();
          fd.append("file", pendingAvatarFile);
          latestGroup = await api(`/api/groups/${g.id}/avatar`, { method: "POST", body: fd });
        }
        const nextAdminId = ($("gsAdminMember").value || "").trim() || null;
        const nextAdminMode = $("gsAdminMode").value || "proactive";
        if (nextAdminId !== prevAdminId || nextAdminMode !== prevAdminMode) {
          latestGroup = await api(`/api/groups/${g.id}/admin`, {
            method: "POST",
            body: JSON.stringify({ ...(nextAdminId !== prevAdminId ? {member_id:nextAdminId} : {}), admin_mode:nextAdminMode }),
          });
        }
        if (latestGroup && typeof latestGroup === "object" && state.currentGroupId === g.id) {
          state.currentGroup = latestGroup;
        }
        await loadGroups();
        renderGroupHeader();
        renderMembers();
        renderMessages(false);
        renderDrafts(false);
        closeModal();
        showToast("已保存群设置", "success");
      } catch (err) {
        errBox.textContent = `保存失败：${err.message}`;
        errBox.hidden = false;
        btn.disabled = false;
        btn.textContent = "保存";
      }
    };
    const row = state.groups.find(x=>x.id===g.id);
    $("gsDel").hidden = !!row && (rootId(row)!==g.id || state.groups.some(x=>x.id!==g.id && rootId(x)===g.id));
    $("gsDel").onclick = async () => {
      if (!confirm("确定删除该群聊及全部历史记录？")) return;
      try { await api(`/api/groups/${g.id}`, { method: "DELETE" }); }
      catch (err) { showToast(err.message, "error"); return; }
      snapshots.delete(g.id);
      state.currentGroupId = null;
      await loadGroups();
      if (state.groups.length) await selectGroup((state.groups.find(g=>!g.thread?.archived) || state.groups[0]).id);
      closeModal();
    };
  }

  async function openNewGroupModal() {
    if (!state.allMembers || !state.allMembers.length) {
      try { state.allMembers = await api("/api/members"); } catch {}
    }
    const roster = state.allMembers || [];
    const memberChecks = roster.length ? roster.map((m) => `
      <label class="invite-row" style="padding:5px 8px">
        <input type="checkbox" class="ng-member-cb" value="${esc(m.id)}" />
        ${renderAvatar(m, "avatar-sm")}
        <span style="flex:1;min-width:0"><strong>${esc(m.display_name)}</strong> <small style="color:var(--text-muted)">@${esc(m.id)} · ${esc(m.harness)}</small></span>
      </label>`).join("") : `<div style="font-size:12px;color:var(--text-muted)">通讯录暂无员工</div>`;
    openModal("新建协作群", `
      <div class="form-field"><label>群名称</label><input id="ngName" placeholder="如：架构评审群 / 周末闲聊群" /></div>
      <div class="form-field">
        <div style="display:flex;justify-content:space-between;align-items:center">
          <label>选择初始群成员（留空则创建空群，之后可点 + 拉人）</label>
          <span style="display:flex;gap:8px">
            <button type="button" class="mini-link-btn" id="ngSelectAll">全选</button>
            <button type="button" class="mini-link-btn" id="ngSelectNone">清空</button>
          </span>
        </div>
        <div class="invite-list" style="max-height:170px;overflow-y:auto;border:1px solid var(--border);border-radius:8px;padding:4px">${memberChecks}</div>
      </div>
      <div class="form-field"><label>群公告（可选）</label><textarea id="ngAnn" rows="2"></textarea></div>
      <div class="form-field"><label>绑定工作区（可选）</label><input id="ngWs" placeholder="如 F:\\dev\\agent-group" /></div>
      ${buildGroupModeFieldsHtml("ng", "smart", "readonly")}
      <div class="form-field"><label>RP 模式</label><select id="ngRp"><option value="light">轻度 RP（默认）</option><option value="rich">丰富 RP</option><option value="off">严肃工程</option></select></div>
      <div class="form-field"><label>自动接力上限（轮）</label><input id="ngHops" type="number" min="1" max="50" value="6" /></div>
      <div class="modal-actions"><button class="btn-primary" id="ngCreate">创建</button></div>
    `);
    bindAccessWarnToggle("ng");
    const selAll = $("ngSelectAll");
    const selNone = $("ngSelectNone");
    if (selAll) selAll.onclick = () => document.querySelectorAll(".ng-member-cb").forEach((cb) => { cb.checked = true; });
    if (selNone) selNone.onclick = () => document.querySelectorAll(".ng-member-cb").forEach((cb) => { cb.checked = false; });
    $("ngCreate").onclick = async () => {
      const member_ids = [...document.querySelectorAll(".ng-member-cb:checked")].map((cb) => cb.value);
      const g = await api("/api/groups", {
        method: "POST",
        body: JSON.stringify({
          name: $("ngName").value.trim() || "新协作群",
          announcement: $("ngAnn").value,
          workspace_path: $("ngWs").value.trim() || null,
          trigger_mode: $("ngTriggerMode").value,
          access_mode: $("ngAccessMode").value,
          rp_mode: $("ngRp").value,
          max_relay_hops: Number($("ngHops").value) || 6,
          member_ids,
        }),
      });
      closeModal();
      await loadGroups();
      await selectGroup(g.id);
      switchView("chat");
    };
  }

  function getRoundtableCandidates() {
    const workers = state.members.filter((m) => m.adapter_type === "cli_worker");
    const orderRank = (id) => {
      const idx = ROUNDTABLE_DEFAULT_ORDER.indexOf(String(id || "").toLowerCase());
      return idx === -1 ? ROUNDTABLE_DEFAULT_ORDER.length : idx;
    };
    return [...workers].sort((a, b) => {
      const ra = orderRank(a.id);
      const rb = orderRank(b.id);
      if (ra !== rb) return ra - rb;
      return String(a.id).localeCompare(String(b.id));
    });
  }

  function openRoundtableModal() {
    if (!state.currentGroupId) {
      showToast("请先选择一个群聊", "error");
      return;
    }
    const candidates = getRoundtableCandidates();
    if (!candidates.length) {
      showToast("当前群聊没有可用的 CLI Worker 成员", "error");
      return;
    }
    const composerEl = $("composerInput");
    const initialTopic = (composerEl?.value || "").trim();
    const fromComposer = initialTopic.length > 0;

    const memberCheckboxesHtml = candidates.map((m) => {
      const checked = !!m.effective_enabled;
      const disabledTag = checked ? "" : `<span class="rt-member-tag">已禁用</span>`;
      const dotColor = m.color || "#0099ff";
      return `
        <label class="rt-member-item${checked ? " checked" : ""}" data-rt-label="${esc(m.id)}">
          <input type="checkbox" name="rtMember" value="${esc(m.id)}" ${checked ? "checked" : ""} />
          <span class="rt-member-dot" style="background:${esc(dotColor)}"></span>
          <span class="rt-member-id">${esc(m.id)}</span>
          <span class="rt-member-nick">${esc(m.display_name)}</span>
          ${disabledTag}
        </label>`;
    }).join("");

    openModal("🎙 圆桌互评", `
      <div class="rt-desc">
        按所选顺序让成员依次发言并评述上一位观点（不会额外乱发 @ 接力；点击「暂停接力」可随时中断）。
      </div>
      <div class="form-field">
        <label for="rtTopic">讨论议题（可选，留空则直接围绕最近聊天上下文互评）</label>
        <textarea id="rtTopic" rows="3" placeholder="输入希望各位依次讨论与互评的议题，留空则评述最新群消息…">${esc(initialTopic)}</textarea>
      </div>
      <div class="form-field">
        <label>发言顺序勾选 <span class="rt-order-preview" id="rtOrderPreview"></span></label>
        <div class="rt-member-list" id="rtMemberList">${memberCheckboxesHtml}</div>
      </div>
      <div class="rt-inline-row">
        <div class="rt-rounds-wrap">
          <label for="rtRounds" style="font-size:12.5px;font-weight:600;color:var(--text-sub)">轮数</label>
          <select id="rtRounds">
            <option value="1" selected>1 轮</option>
            <option value="2">2 轮</option>
            <option value="3">3 轮</option>
          </select>
        </div>
        <span class="rt-tip">支持实时思考与工具调用 trace</span>
      </div>
      <div class="rt-error-box" id="rtErrorBox" hidden></div>
      <div class="modal-actions">
        <button class="mini-btn" type="button" id="rtCancelBtn">取消</button>
        <button class="btn-primary" type="button" id="rtStartBtn">开始圆桌</button>
      </div>
    `);

    const syncOrderPreview = () => {
      const checkedIds = [...$("rtMemberList").querySelectorAll('input[name="rtMember"]:checked')].map((i) => i.value);
      $("rtMemberList").querySelectorAll(".rt-member-item").forEach((lbl) => {
        const cb = lbl.querySelector('input[name="rtMember"]');
        lbl.classList.toggle("checked", !!cb?.checked);
      });
      $("rtOrderPreview").textContent = checkedIds.length ? checkedIds.join(" → ") : "请至少选择 1 位成员";
      $("rtStartBtn").disabled = checkedIds.length === 0;
      if (checkedIds.length > 0 && $("rtErrorBox")) $("rtErrorBox").hidden = true;
    };

    $("rtMemberList").querySelectorAll('input[name="rtMember"]').forEach((cb) => {
      cb.addEventListener("change", syncOrderPreview);
    });
    syncOrderPreview();

    $("rtCancelBtn").onclick = closeModal;
    setTimeout(() => $("rtTopic")?.focus(), 25);

    $("rtStartBtn").onclick = async () => {
      const memberIds = [...$("rtMemberList").querySelectorAll('input[name="rtMember"]:checked')].map((i) => i.value);
      const errBox = $("rtErrorBox");
      if (!memberIds.length) {
        errBox.textContent = "请至少勾选 1 位发言成员。";
        errBox.hidden = false;
        return;
      }
      const topic = ($("rtTopic").value || "").trim();
      const rounds = Math.min(3, Math.max(1, Number($("rtRounds").value) || 1));
      const payload = { member_ids: memberIds, rounds };
      if (topic) payload.topic = topic;

      const btn = $("rtStartBtn");
      btn.disabled = true;
      btn.textContent = "启动中…";
      errBox.hidden = true;

      try {
        const res = await api(`/api/groups/${state.currentGroupId}/roundtable`, {
          method: "POST",
          body: JSON.stringify(payload),
        });
        if (fromComposer && topic && composerEl && composerEl.value.trim() === initialTopic) {
          composerEl.value = "";
          resizeComposer();
        }
        closeModal();
        const orderText = Array.isArray(res?.order) && res.order.length ? res.order.join(" → ") : memberIds.join(" → ");
        showToast(`已开启圆桌互评（${orderText}，共 ${res?.rounds || rounds} 轮）`, "success");
      } catch (err) {
        const msg = err?.message || "请求失败";
        errBox.textContent = `开启圆桌失败：${msg}`;
        errBox.hidden = false;
        showToast(`开启圆桌失败：${msg}`, "error");
        btn.disabled = false;
        btn.textContent = "开始圆桌";
      }
    };
  }

  function openSchedules() {
    const gid = loadedGroupId;
    if (!gid || pendingGroupId || state.currentGroupId !== gid) return;
    const base = "/api/groups/" + gid + "/schedules";
    const group = state.groups.find(g => g.id === gid);
    const members = state.members.filter(m => m.effective_enabled && m.adapter_type === "cli_worker" &&
      !/^(all|user|所有人)$/i.test(m.id));
    const labels = {once:"仅一次",daily:"每天",weekdays:"周一至周五",weekly:"每周"};
    const statuses = {queued:"排队中",running:"执行中",succeeded:"已完成",failed:"执行失败",timeout:"超时",cancelled:"已取消"};
    const date = seconds => new Date(seconds*1000).toLocaleString("zh-CN", {hour12:false});
    const scope = esc(group?.name) + " / " + esc(threadLabel(group));
    const hint = 'style="font-size:12px;color:var(--text-sub);line-height:1.7"';
    const note = `<div ${hint}>仅在本机后台服务运行时派发。忙碌或离线时最多等 10 分钟，过时跳过，不连续补发。清空上下文不会取消定时任务。</div>`;
    const fail = e => showToast(e.message === "Not Found" ? "请先从系统托盘重启服务" : e.message, "error");
    function list() {
      openModal("定时任务", `<div style="display:flex;align-items:center;justify-content:space-between;gap:12px">
        <strong style="overflow-wrap:anywhere">${scope}</strong><button id="timerNew" class="btn-primary" style="flex:none">＋ 新建任务</button></div>
        <div id="timerList" aria-live="polite">加载中…</div>${note}`, {wide:true});
      $("timerNew").onclick = () => form();
      const box = $("timerList");
      let stopped = false, busy = false, old = "";
      async function refresh() {
        if (stopped || busy) return;
        busy = true;
        try {
          const rows = await api(base);
          if (stopped) return;
          const html = rows.map((t,i) => {
            const next = t.enabled ? (t.due*1000<=Date.now() ? "等待派发" : "下次 "+date(t.due)) : (t.due ? "已暂停" : "已结束");
            return `<section style="padding:14px 0;border-top:1px solid var(--border)">
              <div style="display:flex;justify-content:space-between;gap:12px"><strong>${esc(labels[t.cadence])} · @${esc(t.member_id)}</strong><span ${hint}>${esc(next)}</span></div>
              <div style="margin:8px 0;white-space:pre-wrap;overflow-wrap:anywhere;max-height:110px;overflow:auto">${esc(t.prompt)}</div>
              ${t.last_at ? `<div ${hint}>上次 ${date(t.last_at)} · ${esc(statuses[t.run_status]||t.last_status)}</div>` : ""}
              <div class="modal-actions">
              ${t.due ? `<button class="mini-btn" data-i="${i}" data-task="toggle">${t.enabled?"暂停":"恢复"}</button>`:""}
              <button class="mini-btn" data-i="${i}" data-task="edit">编辑</button>
              <button class="mini-btn" data-i="${i}" data-task="delete">删除</button></div></section>`;
          }).join("") || '<div style="padding:28px;text-align:center;color:var(--text-muted)">此会话还没有定时任务</div>';
          if (old === html) return;
          old = box.innerHTML = html;
          box.onclick = async e => {
            const b = e.target.closest("[data-task]");
            if (!b || busy) return;
            const t = rows[b.dataset.i];
            if (b.dataset.task === "edit") return form(t);
            const del = b.dataset.task === "delete";
            if (del && !confirm("删除该定时任务？已派发的任务不受影响。")) return;
            busy = true;
            try {
              await api(base+"/"+t.id, del ? {method:"DELETE"} : {method:"PATCH",body:JSON.stringify({enabled:!t.enabled})});
            } catch (err) { fail(err); }
            finally { busy = false; refresh(); }
          };
        } catch (err) {
          if (!stopped) { box.textContent = "未能加载定时任务"; fail(err); stopped = true; }
        } finally { busy = false; }
      }
      const poll = setInterval(refresh,5000);
      state.modalCleanup = () => {stopped=true;clearInterval(poll);};
      refresh();
    }
    function form(task) {
      const soon = new Date(Date.now()+5*60000);
      const start = task?.start_local || new Date(soon.getTime()-soon.getTimezoneOffset()*60000).toISOString().slice(0,16);
      openModal(task ? "编辑定时任务" : "新建定时任务", `
        <strong>${scope}</strong>
        <div class="form-field"><label for="timerWho">执行成员</label><select id="timerWho">
        ${members.map(m=>`<option value="${esc(m.id)}" ${m.id===task?.member_id?"selected":""}>${esc(m.display_name)} · @${esc(m.id)}</option>`).join("")}</select></div>
        <div class="form-grid-2">
          <div class="form-field"><label for="timerTime">首次执行（本机时间）</label><input type="datetime-local" id="timerTime" value="${esc(start)}"/></div>
          <div class="form-field"><label for="timerRepeat">重复（每周按首次日期的星期）</label><select id="timerRepeat">
            ${Object.entries(labels).map(([k,v])=>`<option value="${k}" ${k===task?.cadence?"selected":""}>${v}</option>`).join("")}
          </select></div>
        </div>
        <div class="form-field"><label for="timerPrompt">任务指令</label><textarea id="timerPrompt" rows="5" maxlength="4000" placeholder="例如：汇总本会话中尚未解决的问题，按优先级列出。">${esc(task?.prompt||"")}</textarea></div>
        <div ${hint}>${members.length ? "按本会话权限自动发送，可能消耗模型额度。" : "本会话没有已启用的自动执行成员。"}</div>${note}
        <div class="modal-actions"><button id="timerBack" class="mini-btn">返回</button><button id="timerSave" class="btn-primary" ${members.length?"":"disabled"}>保存并启用</button></div>`,{wide:true});
      $("timerBack").onclick = list;
      const save = $("timerSave");
      save.onclick = async () => {
        const data = {member_id:$("timerWho").value, start_local:$("timerTime").value,
          cadence:$("timerRepeat").value, prompt:$("timerPrompt").value.trim()};
        if (!data.prompt || !data.start_local || !data.member_id) return showToast("请填写成员、时间和任务指令","error");
        save.disabled=true;
        try {
          await api(base+(task?"/"+task.id:""),{method:task?"PATCH":"POST",body:JSON.stringify(data)});
          showToast("定时任务已启用","success");
          if (save.isConnected && !$("modalBackdrop").hidden) list();
        } catch (err) { fail(err); }
        finally { save.disabled=false; }
      };
    }
    list();
  }

  function openGoalModal() {
    if (!state.currentGroupId) {
      showToast("请先选择一个群聊", "error");
      return;
    }
    const g = state.currentGroup;
    const workers = state.members.filter((m) => m.effective_enabled && m.adapter_type === "cli_worker");
    if (!workers.length) {
      showToast("当前群聊没有可用的启用 CLI Worker 作为管理员", "error");
      return;
    }
    const composerEl = $("composerInput");
    const initialGoal = (composerEl?.value || "").trim();
    const fromComposer = initialGoal.length > 0;
    const defaultAdminId = (g?.admin_member_id && workers.some((m) => m.id === g.admin_member_id))
      ? g.admin_member_id
      : workers[0].id;
    const adminOptionsHtml = workers.map((m) => {
      const modelTxt = m.effective_model || "默认模型";
      return `<option value="${esc(m.id)}" ${m.id === defaultAdminId ? "selected" : ""}>${esc(m.display_name)} (@${esc(m.id)}) · ${esc(modelTxt)}</option>`;
    }).join("");

    openModal("🎯 设定长程目标", `
      <div class="rt-desc">
        将目标交给群管理员持续推进：管理员会自动派工、审视成员回复并推进下一轮；遇到需要你拍板的决策或目标达成时会主动停下提示。
      </div>
      <div class="form-field">
        <label for="goalInput">长程目标</label>
        <textarea id="goalInput" rows="4" placeholder="描述你想达成的目标、验收标准或约束条件…">${esc(initialGoal)}</textarea>
      </div>
      <div class="form-grid-2">
        <div class="form-field">
          <label for="goalAdminSelect">主持人 / 管理员</label>
          <select id="goalAdminSelect">${adminOptionsHtml}</select>
        </div>
        <div class="form-field">
          <label for="goalMaxRounds">轮数预算（默认 ${DEFAULT_GOAL_MAX_ROUNDS}）</label>
          <input id="goalMaxRounds" type="number" min="1" max="${MAX_GOAL_ROUNDS_CAP}" value="${DEFAULT_GOAL_MAX_ROUNDS}" />
        </div>
      </div>
      <div class="rt-error-box" id="goalErrorBox" hidden></div>
      <div class="modal-actions">
        <button class="mini-btn" type="button" id="goalCancelBtn">取消</button>
        <button class="btn-primary" type="button" id="goalSubmitBtn">交给管理员推进</button>
      </div>
    `);

    $("goalCancelBtn").onclick = closeModal;
    setTimeout(() => $("goalInput")?.focus(), 25);

    $("goalSubmitBtn").onclick = async () => {
      const goal = ($("goalInput").value || "").trim();
      const errBox = $("goalErrorBox");
      if (!goal) {
        errBox.textContent = "请先输入长程目标内容。";
        errBox.hidden = false;
        $("goalInput").focus();
        return;
      }
      const adminMemberId = ($("goalAdminSelect").value || "").trim() || defaultAdminId;
      const maxRounds = Math.min(MAX_GOAL_ROUNDS_CAP, Math.max(1, Math.round(Number($("goalMaxRounds").value) || DEFAULT_GOAL_MAX_ROUNDS)));
      const targetGroupId = state.currentGroupId;
      const btn = $("goalSubmitBtn");
      btn.disabled = true;
      btn.textContent = "启动中…";
      errBox.hidden = true;

      try {
        const updated = await api(`/api/groups/${targetGroupId}/goal`, {
          method: "POST",
          body: JSON.stringify({
            goal,
            max_rounds: maxRounds,
            admin_member_id: adminMemberId,
          }),
        });
        if (fromComposer && composerEl && composerEl.value.trim() === initialGoal) {
          composerEl.value = "";
          resizeComposer();
        }
        if (updated && typeof updated === "object" && state.currentGroupId === targetGroupId) {
          state.currentGroup = updated;
        }
        renderGroupHeader();
        renderMembers();
        renderMessages(false);
        renderDrafts(false);
        loadGroups().catch(() => {});
        closeModal();
        showToast(`已交给 @${adminMemberId} 推进长程目标（预算 ${maxRounds} 轮）`, "success");
      } catch (err) {
        const msg = err?.message || "请求失败";
        errBox.textContent = `启动目标失败：${msg}`;
        errBox.hidden = false;
        showToast(`启动目标失败：${msg}`, "error");
        btn.disabled = false;
        btn.textContent = "交给管理员推进";
      }
    };
  }

  function openLocalPathModal() {
    openModal("附加本机路径引用（只读）", `
      <div style="font-size:12px;color:var(--text-sub)">输入本机任意文件绝对路径，框架将按只读方式自动识别编码并解析内容摘要（不复制原件）。</div>
      <div class="form-field"><label>文件绝对路径</label><input id="lpInput" placeholder='例如 F:\\docs\\方案.pdf 或 "F:\\dev\\app.py"' /></div>
      <div class="modal-actions"><button class="btn-primary" id="lpAttach">附加</button></div>
    `);
    const targetGroupId = state.currentGroupId;
    const button = $("lpAttach");
    button.onclick = async () => {
      const p = $("lpInput").value.trim();
      if (!p || !targetGroupId || button.disabled) return;
      button.disabled = true;
      try {
        const att = await api(`/api/groups/${targetGroupId}/files/local-ref`, {
          method: "POST", body: JSON.stringify({ path: p }),
        });
        addAttachment(targetGroupId, att);
        if (button === $("lpAttach") && !$("modalBackdrop").hidden && targetGroupId === state.currentGroupId) {
          closeModal();
          switchView("chat");
        }
      } catch (err) {
        showToast("附加失败：" + err.message, "error");
      } finally {
        button.disabled = false;
      }
    };
  }

  // ── Mention & Emoji Popovers ───────────────────────────────────────────────

  function initEmojis() {
    $("emojiPopover").innerHTML = EMOJIS.map((e) => `<button type="button">${e}</button>`).join("");
    $("emojiPopover").querySelectorAll("button").forEach((b) => {
      b.onclick = () => {
        $("composerInput").value += b.textContent;
        $("emojiPopover").hidden = true;
        $("composerInput").focus();
      };
    });
  }

  function showMentionPopover() {
    const pop = $("mentionPopover");
    const items = [
      { id: "all", display_name: "所有人 (自动 Worker)", color: "#0099ff", avatar_text: "ALL" },
      ...state.members.filter((m) => m.effective_enabled),
    ];
    pop.innerHTML = items.map((m) => `
      <button class="mention-item" type="button" data-mid="${esc(m.id)}">
        ${m.id === "all" ? `<div class="avatar avatar-sm" style="background:#0099ff">全</div>` : renderAvatar(m, "avatar-sm")}
        <span><strong>@${esc(m.id)}</strong> <small style="color:var(--text-muted)">${esc(m.display_name)}</small></span>
      </button>`).join("");
    pop.querySelectorAll(".mention-item").forEach((b) => {
      b.onclick = () => {
        const ta = $("composerInput");
        if (ta.value.endsWith("@")) ta.value = ta.value.slice(0, -1);
        ta.value += `@${b.dataset.mid} `;
        pop.hidden = true;
        ta.focus();
      };
    });
    pop.hidden = false;
  }

  // ── Event Bindings ─────────────────────────────────────────────────────────

  function bindUI() {
    bindMessageStream();
    document.querySelectorAll(".rail-btn[data-view]").forEach((btn) => btn.addEventListener("click", () => switchView(btn.dataset.view)));
    $("railOwnerBtn").onclick = () => openOwnerProfileModal();
    $("themeToggle").onclick = () => {
      const html = document.documentElement;
      html.dataset.theme = html.dataset.theme === "dark" ? "light" : "dark";
    };
    $("globalSearchInput").addEventListener("input", renderGroupList);
    $("newGroupBtn").onclick = openNewGroupModal;
    $("importGroupBtn").onclick = () => $("importFileInput").click();
    $("importFileInput").onchange = async (e) => {
      const f = e.target.files?.[0];
      if (!f) return;
      const bundle = JSON.parse(await f.text());
      const g = await api("/api/groups/import", { method: "POST", body: JSON.stringify(bundle) });
      await loadGroups();
      await selectGroup(g.id);
      e.target.value = "";
    };
    $("groupSettingsBtn").onclick = () => openGroupSettings();
    $("editAnnBtn").onclick = () => openGroupSettings("gsAnn");
    $("chatRpBadge").onclick = () => openGroupSettings("gsRp");
    $("planModeBtn").onclick = async () => {
      const gid = loadedGroupId, g = state.currentGroup;
      if (!gid || pendingGroupId || !g || g.id !== gid || !state.currentGroupId) return;
      const enabled = !g.plan_mode;
      const access = ACCESS_MODES[g.access_mode]?.label || "原权限";
      if (!confirm(enabled
        ? "进入计划模式？仅当前会话生效。只分析和拟定方案，不自动派单或执行；到期的定时任务会跳过。"
        : "退出计划模式？恢复群配置「" + access + "」。不会自动执行，请确认方案后另发执行指令。")) return;
      const btn = $("planModeBtn");
      btn.disabled = true;
      try {
        const result = await api(`/api/groups/${gid}/plan-mode`, {method:"POST",body:JSON.stringify({enabled})});
        if (loadedGroupId !== gid || state.currentGroupId !== gid) return;
        state.currentGroup = result;
        const entry = snapshotFor(gid);
        entry.group = result;
        renderGroupHeader();
        showToast(enabled ? "已开启计划模式 · 仅讨论方案" : "已退出计划模式 · 尚未执行", "success");
        focusGroupComposer();
      } catch(err) { showToast(err.message,"error"); }
      finally { btn.disabled = false; }
    };
    $("composerAccessBadge").onclick = () => state.currentGroup?.plan_mode ? $("planModeBtn").click() : openGroupSettings("gsAccessMode");
    $("triggerModePill").onclick = () => openGroupSettings("gsTriggerMode");
    $("sendToAllBtn").onclick = sendToAllFromHint;
    $("dismissUnmentionedBtn").onclick = hideUnmentionedHint;
    $("toggleRightPaneBtn").onclick = () => $("app").classList.toggle("hide-right");
    $("togglePauseBtn").onclick = () => groupAction("", {paused: !state.currentGroup.paused});
    $("continueRelayBtn").onclick = () => groupAction("/continue-relay?add_hops=6");
    $("stopRound").onclick = () => groupAction("/cancel-active");
    function selectWork(on) {
      $("memberList").hidden = $("inviteMemberBtn").hidden = on;
      $("workList").hidden = !on;
      $("workTab").setAttribute("aria-pressed", String(on));
      $("rightMemberTitle").setAttribute("aria-pressed", String(!on));
      if (on) { renderWork(); loadRuns(); }
    }
    $("workTab").onclick = () => selectWork(true);
    $("rightMemberTitle").onclick = () => selectWork(false);
    window.addEventListener("focus", reconcileDrafts);
    document.addEventListener("visibilitychange", reconcileDrafts);
    window.addEventListener("focus", () => { if (loadedGroupId) renderGroupList(); });
    setInterval(reconcileDrafts, 15000);
    setInterval(tickWork, 1000);
    $("workList").onclick = async e => {
      const {source, stop} = e.target.dataset;
      if (source) {
        if (!$("msg-" + source)) return showToast("原消息不在已加载范围内");
        jumpToMessage(Number(source));
      }
      if (!stop || stopping.has(stop)) return;
      stopping.add(stop);
      renderWork();
      try {
        const result = await api(`/api/runs/${stop}/cancel`, {method:"POST"});
        if (!result.ok) throw new Error("任务已结束或无法取消");
      } catch (err) {
        stopping.delete(stop);
        showToast(err.message, "error");
      } finally { loadRuns(); }
    };
    $("adminNudgeBtn").onclick = async () => {
      if (!state.currentGroupId) return;
      const btn = $("adminNudgeBtn");
      btn.disabled = true;
      const prev = btn.textContent;
      btn.textContent = "推进中…";
      try {
        await api(`/api/groups/${state.currentGroupId}/admin/nudge`, { method: "POST" });
        showToast("已请群管理员审视进展并推进讨论", "success");
      } catch (err) {
        showToast(`推进失败：${err.message}`, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = prev;
      }
    };
    $("roundtableComposerBtn").onclick = openRoundtableModal;
    $("goalBtn").onclick = openGoalModal;
    const clearBtn = $("clearContextBtn");
    clearBtn.hidden = !["127.0.0.1", "localhost", "[::1]"].includes(location.hostname);
    $("schedulesBtn").hidden = clearBtn.hidden;
    $("schedulesBtn").onclick = openSchedules;
    clearBtn.onclick = async () => {
      const id = loadedGroupId;
      if (!id || pendingGroupId || state.currentGroupId !== id || clearBtn.disabled) return;
      const last = state.messages.at(-1)?.id || 0;
      if (!confirm(`清空「${state.currentGroup.name}」的上下文？\n\n下次发言将从新对话开始。重置本群 Agent 会话和摘要，结束当前目标并取消待确认操作。\n聊天记录、文件和群设置保留。外部桌面会话的记忆不受影响。\n\n此操作不能撤销。`)) return;
      clearBtn.disabled = true;
      try {
        const result = await api(`/api/groups/${id}/clear-context`, {
          method: "POST", body: JSON.stringify({ last_message_id: last }),
        });
        if (loadedGroupId !== id || state.currentGroupId !== id) return;
        state.currentGroup = result.group;
        const entry = snapshotFor(id);
        entry.group = result.group;
        mergeMessages(entry, [result.message], "add");
        state.replyTo = null;
        renderReplyBar();
        renderGroupHeader();
        renderGoalBanner();
        renderDecisionBanner();
        renderMessages(true);
        showToast("已清空上下文，聊天记录已保留", "success");
      } catch (err) {
        showToast("清空失败：" + err.message, "error");
      } finally {
        clearBtn.disabled = false;
      }
    };
    $("summarizeBtn").onclick = async () => {
      if (!confirm("调用默认可用 Worker 生成本群阶段性总结并置顶？")) return;
      $("summarizeBtn").disabled = true;
      try { await api(`/api/groups/${state.currentGroupId}/summarize`, { method: "POST", body: JSON.stringify({}) }); }
      catch (err) { showToast("总结失败：" + err.message, "error"); }
      finally { $("summarizeBtn").disabled = false; }
    };
    const more = $("chatMore"), menu = $("moreMenu"), trigger = $("moreBtn");
    function setMore(open) {
      menu.hidden = !open;
      trigger.setAttribute("aria-expanded", String(open));
      if (!open) $("exportMenu").open = false;
    }
    trigger.onclick = () => setMore(menu.hidden);
    menu.addEventListener("click", e => {
      if (e.target.closest("button")) setMore(false);
    });
    document.addEventListener("click", e => {
      if (!menu.hidden && !more.contains(e.target)) setMore(false);
    }, true);
    document.addEventListener("focusin", e => {
      if (!menu.hidden && !more.contains(e.target)) setMore(false);
    });
    document.addEventListener("keydown", e => {
      if (menu.hidden || e.key !== "Escape" || e.isComposing) return;
      e.preventDefault();
      e.stopImmediatePropagation();
      setMore(false);
      trigger.focus();
    }, true);
    $("exportMenu").querySelectorAll("button").forEach((b) => {
      b.onclick = () => {
        window.open(`/api/groups/${state.currentGroupId}/export?format=${b.dataset.export}`, "_blank");
      };
    });
    $("openSearchBtn").onclick = () => {
      if (!$("inGroupSearchStrip").hidden) return closeGroupSearch();
      if (pendingGroupId || state.currentGroupId !== loadedGroupId) return;
      $("inGroupSearchStrip").hidden = false;
      if (!$("inGroupSearchStrip").hidden) $("inGroupSearchInput").focus();
    };
    $("closeInGroupSearchBtn").onclick = closeGroupSearch;
    $("runInGroupSearchBtn").onclick = async () => {
      const q = $("inGroupSearchInput").value.trim();
      const button = $("runInGroupSearchBtn");
      if (button.disabled) return;
      const request = ++searchSeq;
      button.disabled = true;
      try {
        const hits = await api(`/api/groups/${state.currentGroupId}/search?q=${encodeURIComponent(q)}`);
        if (request !== searchSeq || $("inGroupSearchStrip").hidden) return;
        const drawer = $("searchResultsDrawer");
        drawer.hidden = false;
        drawer.innerHTML = hits.length ? hits.map((h) => `<div class="search-hit" data-hit="${h.id}"><strong>${esc(h.sender_id)}</strong>: ${esc(h.content.slice(0, 120))}</div>`).join("") : `<div style="font-size:12px;color:var(--text-muted)">未找到匹配消息</div>`;
        drawer.querySelectorAll("[data-hit]").forEach((el) => el.onclick = () => jumpToMessage(Number(el.dataset.hit)));
      } catch (err) {
        if (request === searchSeq) showToast("搜索失败：" + err.message, "error");
      } finally {
        if (request === searchSeq) button.disabled = false;
      }
    };
    $("pinnedText").onclick = () => { const p = state.pinnedList[state.pinnedIndex]; if (p) jumpToMessage(p.id); };
    $("pinnedNextBtn").onclick = () => { state.pinnedIndex += 1; renderPinnedStrip(); };
    $("sendBtn").onclick = sendMessage;
    $("composerInput").addEventListener("keydown", (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendMessage(); }
      else if (e.key === "Escape") { $("mentionPopover").hidden = true; $("emojiPopover").hidden = true; }
    });
    installVoiceEntry();
    $("composerInput").addEventListener("input", (e) => {
      resizeComposer();
      syncDraftLease();
      sendTypingPing();
      if (e.target.value.endsWith("@")) showMentionPopover();
    });
    $("composerInput").addEventListener("compositionupdate", () => sendTypingPing());
    $("composerInput").addEventListener("paste", async (e) => {
      const files = [...(e.clipboardData?.files || [])];
      if (files.length) {
        e.preventDefault();
        await uploadFiles(files);
      }
    });
    $("uploadFileBtn").onclick = () => $("fileUploadInput").click();
    $("cabinetUploadBtn").onclick = () => $("fileUploadInput").click();
    $("fileUploadInput").onchange = async (e) => {
      try {
        await uploadFiles(e.target.files);
      } finally {
        e.target.value = "";
        if ($("view-files").classList.contains("active")) loadFiles();
      }
    };
    $("localPathBtn").onclick = openLocalPathModal;
    $("cabinetLocalRefBtn").onclick = openLocalPathModal;
    $("emojiBtn").onclick = (e) => { e.stopPropagation(); $("emojiPopover").hidden = !$("emojiPopover").hidden; };
    $("mentionQuickBtn").onclick = (e) => { e.stopPropagation(); showMentionPopover(); };
    $("cancelReplyBtn").onclick = () => { state.replyTo = null; renderReplyBar(); };
    $("cabinetFilter").onchange = renderCabinet;
    $("refreshRunsBtn").onclick = loadRuns;
    $("refreshContactsBtn").onclick = loadAllMembers;
    $("newMemberBtn").onclick = () => openEmployeeModal("create");
    $("contactsSearchInput").addEventListener("input", renderContacts);
    $("inviteMemberBtn").onclick = openInviteMemberModal;
    $("reprobeBtn").onclick = loadAdaptersPane;
    $("modalCloseBtn").onclick = closeModal;
    $("modalBackdrop").addEventListener("click", (e) => { if (e.target === $("modalBackdrop")) closeModal(); });
    $("lightbox").onclick = () => { $("lightbox").hidden = true; };

    // Drag & drop upload
    const chatBody = $("chatBody");
    $("newMessagesBtn").onclick = scrollChatBottom;
    chatBody.addEventListener("scroll", () => {
      if (isChatNearBottom()) $("newMessagesBtn").hidden = true;
      if (chatBody.scrollTop <= 100 && loadedGroupId && state.currentGroupId === loadedGroupId) {
        loadOlderMessages(loadedGroupId);
      }
    }, { passive: true });
    const overlay = $("dropOverlay");
    chatBody.addEventListener("dragover", (e) => { e.preventDefault(); overlay.hidden = false; });
    chatBody.addEventListener("dragleave", (e) => { if (e.target === chatBody) overlay.hidden = true; });
    chatBody.addEventListener("drop", async (e) => {
      e.preventDefault(); overlay.hidden = true;
      await uploadFiles(e.dataTransfer?.files);
    });

    renderShortcutsPane();

    // Remote-talk global shortcuts + quick group picker (capture phase)
    $("groupPickerFilter")?.addEventListener("input", (e) => {
      pickerState.active = 0;
      renderGroupPicker(e.target.value);
    });
    $("groupPickerCloseBtn")?.addEventListener("click", () => closeGroupPicker(true));
    $("groupPickerModal")?.addEventListener("click", (e) => {
      if (e.target === $("groupPickerModal")) closeGroupPicker(true);
    });
    const hasActiveGroup = () => !pendingGroupId && !!state.currentGroupId && loadedGroupId === state.currentGroupId && !!state.currentGroup;
    const isChatViewActive = () => !!$("view-chat")?.classList.contains("active");
    const isSearchOpen = () => !$("inGroupSearchStrip")?.hidden;
    const matchAction = (e) => {
      for (const d of SHORTCUT_DEFS) {
        if (matchesBinding(e, shortcuts[d.id])) return d.id;
      }
      return null;
    };

    document.addEventListener("keydown", (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (shortcutRecordingId) {
        e.preventDefault();
        e.stopPropagation();
        if (e.repeat) return;
        if (e.code === "Escape" && !e.ctrlKey && !e.altKey && !e.shiftKey && !e.metaKey) {
          shortcutRecordingId = null;
          shortcutHint = "";
          renderShortcutsPane();
          return;
        }
        if (MODIFIER_CODES.has(e.code)) return;
        const hasMod = !!(e.ctrlKey || e.altKey || e.shiftKey || e.metaKey);
        if (!hasMod && !isFunctionKey(e.code)) {
          shortcutHint = "单键仅支持 F1–F24（推荐 F13–F24）；其他按键请搭配 Ctrl / Alt / Shift。";
          renderShortcutsPane();
          return;
        }
        const next = normalizeBinding({ ctrl: e.ctrlKey, alt: e.altKey, shift: e.shiftKey, meta: e.metaKey, code: e.code });
        if (!next) {
          shortcutHint = "暂不支持该按键，请换个按键或按 Esc 取消。";
          renderShortcutsPane();
          return;
        }
        const savedId = shortcutRecordingId;
        const nextKey = bindingKey(next);
        const dup = SHORTCUT_DEFS.find((d) => d.id !== savedId && bindingKey(shortcuts[d.id]) === nextKey);
        if (dup) {
          shortcutHint = `与「${dup.label}」冲突，未保存；请换个按键或先清空对方。`;
          renderShortcutsPane();
          return;
        }
        shortcuts[savedId] = next;
        saveShortcuts();
        shortcutRecordingId = null;
        shortcutMigrationNotice = "";
        shortcutHint = isBrowserRiskFKey(next) ? "已保存，注意 F1–F12 单键可能与浏览器热键冲突，推荐改用 F13–F24。" : "";
        renderShortcutsPane();
        return;
      }
      if (e.repeat) return;
      const mod = e.ctrlKey && e.altKey && !e.metaKey;
      if (pickerState.open) {
        if (e.key === "ArrowDown") { e.preventDefault(); moveGroupPicker(1); return; }
        if (e.key === "ArrowUp") { e.preventDefault(); moveGroupPicker(-1); return; }
        if (e.key === "Enter") {
          e.preventDefault();
          const g = pickerState.items[pickerState.active];
          if (g) pickGroup(g.id);
          return;
        }
        if (e.key === "Escape") { e.preventDefault(); closeGroupPicker(true); return; }
        if (mod) { e.preventDefault(); return; }
        return;
      }
      const action = matchAction(e);
      if (!$("modalBackdrop").hidden && ["openPicker", "prevGroup", "nextGroup"].includes(action)) return;
      // 4KMCH knob / wheel takeover while an owner decision card is waiting (no draft).
      const choiceMsg = choiceTakeoverContext();
      if (choiceMsg) {
        if (e.key === "Escape" && $("modalBackdrop").hidden && !isSearchOpen()) {
          e.preventDefault(); e.stopPropagation();
          choiceSkipped.add(choiceMsg.id);
          choiceFocus = null;
          applyChoiceHighlight();
          return;
        }
        const activeTag = String(document.activeElement?.tagName || "").toLowerCase();
        const editing = ["input", "textarea", "select"].includes(activeTag);
        if (
          !editing && !e.ctrlKey && !e.altKey && !e.metaKey &&
          ["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(e.key)
        ) {
          e.preventDefault(); e.stopPropagation();
          moveChoiceFocus((e.key === "ArrowUp" || e.key === "ArrowLeft") ? -1 : 1);
          return;
        }
      }
      if (action === "smartStopOrRelay") {
        if (
          isChatViewActive() && $("modalBackdrop").hidden && !pickerState.open && !isSearchOpen() &&
          !pendingGroupId && !!state.currentGroupId && loadedGroupId === state.currentGroupId &&
          !locks.has(state.currentGroupId)
        ) {
          e.preventDefault(); e.stopPropagation();
          handleSmartStopOrRelay();
        }
        return;
      }
      if (action === "openPicker") { e.preventDefault(); e.stopPropagation(); openGroupPicker(); return; }
      if (choiceMsg && (action === "prevGroup" || action === "nextGroup")) {
        e.preventDefault(); e.stopPropagation();
        moveChoiceFocus(action === "prevGroup" ? -1 : 1);
        return;
      }
      if (action === "prevGroup") { e.preventDefault(); e.stopPropagation(); cycleGroup(-1); return; }
      if (action === "nextGroup") { e.preventDefault(); e.stopPropagation(); cycleGroup(1); return; }
      if (action === "newGroup") {
        if ($("modalBackdrop").hidden) {
          e.preventDefault(); e.stopPropagation();
          openNewGroupModal();
        }
        return;
      }
      if (action && isChatViewActive() && $("modalBackdrop").hidden) {
        if (action === "focusComposer") {
          e.preventDefault(); e.stopPropagation();
          if (isSearchOpen()) {
            closeGroupSearch();
          }
          if (choiceMsg) { activateChoiceFocus(); return; }
          focusGroupComposer();
          return;
        }
        if (action === "sendMessage") {
          e.preventDefault(); e.stopPropagation();
          if (isSearchOpen()) return;
          if (choiceMsg) { activateChoiceFocus(); return; }
          sendMessage();
          return;
        }
        if (action === "nudgeAdmin") {
          e.preventDefault(); e.stopPropagation();
          if (isSearchOpen()) return;
          const btn = $("adminNudgeBtn");
          if (hasActiveGroup() && state.currentGroup.admin_member_id && btn && !btn.disabled) btn.click();
          return;
        }
      }
      if (e.key === "Escape") {
        if (!$("modalBackdrop").hidden) { e.preventDefault(); closeModal(); }
        else if (isSearchOpen()) {
          e.preventDefault();
          $("inGroupSearchStrip").hidden = true;
          $("searchResultsDrawer").hidden = true;
        }
      }
    }, true);

    // Global click dismiss popovers
    document.addEventListener("click", () => {
      $("msgContextMenu").hidden = true;
      $("emojiPopover").hidden = true;
      $("mentionPopover").hidden = true;
    });

    // Context menu actions
    $("msgContextMenu").querySelectorAll("button").forEach((btn) => {
      btn.onclick = async () => {
        const m = state.contextMsg;
        if (!m) return;
        const act = btn.dataset.act;
        if (act === "copy") await navigator.clipboard.writeText(m.content);
        else if (act === "reply") { state.replyTo = m; renderReplyBar(); $("composerInput").focus(); }
        else if (act === "pin") await api(`/api/messages/${m.id}/pin`, { method: "POST", body: JSON.stringify({ pinned: !m.pinned }) });
        else if (act === "edit") {
          const updated = prompt("编辑消息：", m.content);
          if (updated != null && updated.trim()) await api(`/api/messages/${m.id}`, { method: "PATCH", body: JSON.stringify({ content: updated }) });
        } else if (act === "rerun") await api(`/api/messages/${m.id}/rerun`, { method: "POST" });
        else if (act === "details") {
          const meta = m.metadata || {};
          const cs = computeCacheStats(meta.input_tokens, meta.cache_read_tokens, meta.cache_hit_rate);
          openModal("消息详情", [
            ["消息编号", m.id], ["发送者", m.sender_id], ["发送时间", fmtTime(m.created_at)],
            ["接力轮次", m.hop ?? 0], ["模型", meta.model_used], ["缓存读取", cs?.text],
          ].filter(([, v]) => v != null).map(([k,v]) =>
            `<p>${k}：${esc(String(v))}</p>`).join(""));
        }
        else if (act === "view_run") {
          if (m.metadata?.run_id) openRunModal(m.metadata.run_id);
          else showToast("这条消息没有关联的 Run 记录。", "error");
        } else if (act === "delete") await api(`/api/messages/${m.id}`, { method: "DELETE" });
      };
    });
  }

  init();
})();
