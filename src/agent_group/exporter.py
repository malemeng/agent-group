"""Export group conversations to Markdown, JSON, or standalone HTML."""

from __future__ import annotations

import html
import json
from typing import Any


def export_markdown(bundle: dict[str, Any]) -> str:
    group = bundle["group"]
    lines = [
        f"# {group['name']}",
        "",
        f"- 导出时间: `{bundle['exported_at']}`",
        f"- RP 模式: `{group.get('rp_mode', 'light')}`",
        f"- 接力上限: `{group.get('max_relay_hops', 6)}`",
    ]
    if group.get("workspace_path"):
        lines.append(f"- 绑定工作区（只读）: `{group['workspace_path']}`")
    if group.get("announcement"):
        lines.extend(["", f"> **群公告**：{group['announcement']}"])
    if group.get("summary"):
        lines.extend(["", "## 阶段性总结", "", group["summary"]])
    lines.extend(["", "## 聊天记录", ""])

    member_map = {m["id"]: m for m in bundle.get("members", [])}
    for msg in bundle.get("messages", []):
        if msg.get("deleted"):
            continue
        m = member_map.get(msg["sender_id"], {})
        sender_label = m.get("display_name") or msg["sender_id"]
        title = m.get("effective_group_title") or ""
        badge = f" [{title}]" if title else ""
        pin = " 📌" if msg.get("pinned") else ""
        lines.append(f"### #{msg['id']} {sender_label}{badge}{pin} · `{msg['created_at']}`")
        if msg.get("reply_to_preview"):
            rp = msg["reply_to_preview"]
            lines.append(f"> 回复 **{rp['sender_id']}**: {rp['preview']}")
        lines.extend(["", msg["content"], ""])
        if msg.get("attachments"):
            lines.append("**附件：**")
            for a in msg["attachments"]:
                lines.append(f"- `{a['original_name']}` ({a['source_type']}, {a['size_bytes']} B) → `{a['storage_path']}`")
            lines.append("")
    return "\n".join(lines)


def export_json(bundle: dict[str, Any]) -> str:
    return json.dumps(bundle, ensure_ascii=False, indent=2)


def export_html(bundle: dict[str, Any]) -> str:
    group = bundle["group"]
    member_map = {m["id"]: m for m in bundle.get("members", [])}
    items: list[str] = []
    for msg in bundle.get("messages", []):
        if msg.get("deleted"):
            continue
        m = member_map.get(msg["sender_id"], {})
        sender = html.escape(m.get("display_name") or msg["sender_id"])
        title = html.escape(m.get("effective_group_title") or "")
        is_me = msg["sender_type"] == "human"
        is_sys = msg["sender_type"] in ("system", "error")
        content = html.escape(msg["content"]).replace("\n", "<br>")
        atts_html = ""
        if msg.get("attachments"):
            att_lines = "".join(
                f"<li>📎 {html.escape(a['original_name'])} <small>({html.escape(a['storage_path'])})</small></li>"
                for a in msg["attachments"]
            )
            atts_html = f"<ul class='atts'>{att_lines}</ul>"
        if is_sys:
            items.append(f"<div class='sys'>{content}</div>")
        else:
            side = "me" if is_me else "other"
            badge = f"<span class='badge'>{title}</span>" if title and not is_me else ""
            items.append(
                f"<div class='row {side}'><div class='meta'>{sender} {badge} <span class='t'>{html.escape(msg['created_at'])}</span></div>"
                f"<div class='bubble'>{content}{atts_html}</div></div>"
            )
    title_html = html.escape(group["name"])
    ann_html = f"<div class='ann'>群公告：{html.escape(group['announcement'])}</div>" if group.get("announcement") else ""
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8"><title>{title_html} - 导出记录</title>
<style>
body{{font-family:'Microsoft YaHei',system-ui,sans-serif;background:#f2f3f5;color:#1f2329;margin:0;padding:24px}}
.wrap{{max-width:860px;margin:0 auto;background:#fff;border-radius:12px;box-shadow:0 4px 20px rgba(0,0,0,.06);overflow:hidden}}
header{{padding:18px 24px;border-bottom:1px solid #ebedf0;display:flex;justify-content:space-between;align-items:center}}
.ann{{background:#f0f7ff;color:#0b57d0;padding:10px 24px;font-size:13px;border-bottom:1px solid #e1ecff}}
main{{padding:20px 24px;display:flex;flex-direction:column;gap:14px}}
.row{{display:flex;flex-direction:column;max-width:78%}}
.row.me{{align-self:flex-end;align-items:flex-end}}
.meta{{font-size:12px;color:#86909c;margin-bottom:4px}}
.badge{{background:#e8f3ff;color:#0099ff;padding:1px 6px;border-radius:4px;font-size:11px;margin-left:4px}}
.bubble{{padding:10px 14px;border-radius:12px;background:#f2f3f5;line-height:1.55;word-break:break-word}}
.row.me .bubble{{background:#0099ff;color:#fff}}
.sys{{text-align:center;font-size:12px;color:#86909c;background:#f7f8fa;padding:6px 12px;border-radius:999px;align-self:center}}
.atts{{margin:8px 0 0;padding-left:18px;font-size:12px}}
</style>
</head>
<body><div class="wrap"><header><strong>{title_html}</strong><span>{html.escape(bundle['exported_at'])}</span></header>{ann_html}<main>{''.join(items)}</main></div></body>
</html>"""
