"""MCP stdio bridge for live GUI sessions (e.g. Qoder CN, Antigravity, Codex desktop)."""

from __future__ import annotations

import json
import os
from typing import Any

import httpx

BASE_URL = os.environ.get("AGENT_GROUP_URL", "http://127.0.0.1:8787").rstrip("/")


def _client(extra_headers: dict[str, str] | None = None) -> httpx.Client:
    headers = dict(extra_headers or {})
    return httpx.Client(base_url=BASE_URL, timeout=30.0, headers=headers)


def _run_token_headers() -> dict[str, str]:
    token = (os.environ.get("AGENT_GROUP_RUN_TOKEN") or "").strip()
    return {"X-Agent-Group-Run-Token": token} if token else {}


def _load_mcp_server_class():
    try:
        from mcp.server.mcpserver import MCPServer

        return MCPServer
    except ImportError:
        from mcp.server.fastmcp import FastMCP

        return FastMCP


def create_mcp_server():
    server_cls = _load_mcp_server_class()
    mcp = server_cls("agent-group")

    @mcp.tool()
    def group_list() -> str:
        """List all collaborative agent groups and their status."""
        with _client() as client:
            r = client.get("/api/groups")
            r.raise_for_status()
            return json.dumps(r.json(), ensure_ascii=False, indent=2)

    @mcp.tool()
    def group_join(
        group_id: str,
        member_id: str,
        display_name: str,
        group_title: str = "群友",
        role_prompt: str = "",
    ) -> str:
        """Register or update a live MCP session member in a group."""
        with _client() as client:
            r = client.post(
                f"/api/groups/{group_id}/members/join",
                json={
                    "member_id": member_id,
                    "display_name": display_name,
                    "group_title": group_title,
                    "role_prompt": role_prompt,
                    "adapter_type": "mcp_live",
                },
            )
            r.raise_for_status()
            return json.dumps(r.json(), ensure_ascii=False, indent=2)

    @mcp.tool()
    def group_read(group_id: str, member_id: str, mark_read: bool = True, limit: int = 30) -> str:
        """Read unread messages (including parsed attachment summaries & local file paths)."""
        with _client() as client:
            r = client.get(
                f"/api/groups/{group_id}/members/{member_id}/inbox",
                params={"mark_read": str(mark_read).lower(), "limit": limit},
            )
            r.raise_for_status()
            return json.dumps(r.json(), ensure_ascii=False, indent=2)

    @mcp.tool()
    def group_send(
        group_id: str,
        member_id: str,
        content: str,
        reply_to_id: int | None = None,
        local_file_paths: list[str] | None = None,
    ) -> str:
        """Send a message to the group as member_id (triggers @mention routing automatically)."""
        with _client() as client:
            payload: dict[str, Any] = {
                "sender_id": member_id,
                "sender_type": "agent",
                "msg_type": "chat",
                "content": content,
                "reply_to_id": reply_to_id,
                "local_file_paths": local_file_paths or [],
            }
            r = client.post(f"/api/groups/{group_id}/messages", json=payload)
            r.raise_for_status()
            return json.dumps(r.json(), ensure_ascii=False, indent=2)

    @mcp.tool()
    def group_search(group_id: str, query: str, limit: int = 20) -> str:
        """Full-text search group messages via SQLite FTS5."""
        with _client() as client:
            r = client.get(f"/api/groups/{group_id}/search", params={"q": query, "limit": limit})
            r.raise_for_status()
            return json.dumps(r.json(), ensure_ascii=False, indent=2)

    @mcp.tool()
    def group_files(group_id: str) -> str:
        """List files in the group file cabinet (uploads and local path refs)."""
        with _client() as client:
            r = client.get(f"/api/groups/{group_id}/files")
            r.raise_for_status()
            return json.dumps(r.json(), ensure_ascii=False, indent=2)

    @mcp.tool()
    def group_pause(group_id: str, paused: bool) -> str:
        """Pause or resume automatic @mention relay in a group."""
        with _client() as client:
            r = client.patch(f"/api/groups/{group_id}", json={"paused": paused})
            r.raise_for_status()
            return json.dumps(r.json(), ensure_ascii=False, indent=2)

    @mcp.tool()
    def vault_list() -> str:
        """List credential aliases/operations available to the current run (never secret values)."""
        with _client(_run_token_headers()) as client:
            r = client.get("/api/vault/available")
            r.raise_for_status()
            return json.dumps(r.json(), ensure_ascii=False, indent=2)

    @mcp.tool()
    def vault_http_call(
        alias: str,
        operation: str,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> str:
        """Call a pre-bound HTTP endpoint operation via the backend vault proxy.

        Identity is derived exclusively from AGENT_GROUP_RUN_TOKEN; no caller-supplied
        group/member identity is accepted.
        """
        payload: dict[str, Any] = {"alias": alias, "operation": operation}
        if query is not None:
            payload["query"] = query
        if body is not None:
            payload["body"] = body
        with _client(_run_token_headers()) as client:
            r = client.post("/api/vault/http-call", json=payload)
            r.raise_for_status()
            return json.dumps(r.json(), ensure_ascii=False, indent=2)

    return mcp


def run_mcp_stdio() -> None:
    mcp = create_mcp_server()
    mcp.run(transport="stdio")
