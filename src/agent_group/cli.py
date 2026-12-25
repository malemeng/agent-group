"""CLI entrypoints: serve, mcp, probe."""

from __future__ import annotations

import os
import argparse
import asyncio
import json

import uvicorn

from .api import create_app
from .config import AppSettings
from .mcp_server import run_mcp_stdio
from .scheduler import GroupScheduler
from .store import GroupStore
from .bus import EventBus


def _cmd_serve(args: argparse.Namespace) -> None:
    cfg = AppSettings(host=args.host, port=args.port)
    # Retain the admin capability in server memory, not the child environment.
    os.environ.pop("AGENT_GROUP_VAULT_ADMIN_TOKEN", None)
    app = create_app(cfg)
    print(f"agent-group QQ 群协作框架已启动: http://{cfg.host}:{cfg.port}")
    # Never let a local reverse proxy's X-Forwarded-For rewrite scope["client"] to
    # 127.0.0.1 (which would bypass loopback auth and pairing-code rate limits).
    # If a future Tailscale HTTPS proxy is added, it must strip/overwrite client XFF
    # and must not be treated as a loopback direct connection; Secure cookies should be
    # configured explicitly at that proxy boundary rather than via uvicorn proxy headers.
    uvicorn.run(
        app,
        host=cfg.host,
        port=cfg.port,
        log_level="info",
        proxy_headers=False,
    )


def _cmd_probe(_args: argparse.Namespace) -> None:
    cfg = AppSettings()
    cfg.ensure_dirs()
    store = GroupStore(cfg.db_path)
    bus = EventBus()
    sched = GroupScheduler(cfg, store, bus)
    results = asyncio.run(sched.probe_all())
    store.close()
    print(json.dumps([r.model_dump() for r in results], ensure_ascii=False, indent=2))


def _cmd_mcp(_args: argparse.Namespace) -> None:
    run_mcp_stdio()


def main() -> None:
    parser = argparse.ArgumentParser(prog="agent-group", description="Cross-harness QQ-group framework")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Start Web UI + REST + SSE server")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8787)
    p_serve.set_defaults(func=_cmd_serve)

    p_probe = sub.add_parser("probe", help="Probe installed harnesses and model catalogs")
    p_probe.set_defaults(func=_cmd_probe)

    p_mcp = sub.add_parser("mcp", help="Run stdio MCP server for live GUI sessions (e.g. Qoder CN)")
    p_mcp.set_defaults(func=_cmd_mcp)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
