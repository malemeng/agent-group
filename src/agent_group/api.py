"""FastAPI REST + SSE server powering the QQ NT Web UI and MCP bridge."""

from __future__ import annotations

import asyncio
import hmac
import logging
import io
import json
import mimetypes
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps, UnidentifiedImageError

from .adapters.models_catalog import get_full_model_catalog
from .bus import BusEvent, EventBus
from .config import AppSettings, load_default_members
from .exporter import export_html, export_json, export_markdown
from .files import FilePipeline, detect_local_paths_in_text
from .local_files import router as local_files_router
from .models import (
    GoalControl,
    GoalCreate,
    GroupAdminUpdate,
    GroupCreate,
    GroupMemberOverrideUpdate,
    GroupUpdate,
    Member,
    MemberCloneRequest,
    MemberCreate,
    MemberUpdate,
    MessageCreate,
    MessageUpdate,
    OwnerProfileUpdate,
    SettingsUpdate,
)
from .remote_auth import COOKIE_NAME, RemoteAuthManager, is_local_request
from .router import parse_mentions
from .scheduler import AUTO_FLUSH_ERROR, GroupScheduler
from .store import DuplicateMemberError, GroupStore
from .vault import (
    VaultAuthError,
    VaultError,
    VaultService,
    VaultValidationError,
    dpapi_available,
)

logger = logging.getLogger(__name__)
SSE_HEARTBEAT_SEC = 1.0


_BUILTIN_AVATAR_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
_MAX_AVATAR_BYTES = 5 * 1024 * 1024


def _process_avatar_png(raw: bytes, dest_path: Path) -> None:
    """EXIF-transpose, center-crop square, resize to 512x512 PNG."""
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode in ("RGBA", "LA", "P"):
                img = img.convert("RGBA")
            else:
                img = img.convert("RGB")
            w, h = img.size
            if w <= 0 or h <= 0:
                raise ValueError("图片尺寸无效")
            side = min(w, h)
            left = (w - side) // 2
            top = (h - side) // 2
            cropped = img.crop((left, top, left + side, top + side))
            resized = cropped.resize((512, 512), Image.Resampling.LANCZOS)
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            resized.save(dest_path, format="PNG", optimize=True)
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError("无法解析图片文件，请上传 PNG / JPG / WebP 图片") from exc


def _run_summary(run, *, stats=False):
    fields = {"id", "group_id", "member_id", "trigger_msg_id", "chain_id", "hop", "status", "prompt_meta"}
    if stats:
        fields.update({"model_used", "duration_ms", "input_tokens", "output_tokens", "cache_read_tokens", "created_at", "started_at"})
    return run.model_dump(include=fields)


def create_app(
    settings: AppSettings | None = None,
    *,
    adapters: dict[str, Any] | None = None,
) -> FastAPI:
    cfg = settings or AppSettings()
    cfg.ensure_dirs()
    store = GroupStore(cfg.db_path)
    store.seed_members(load_default_members(cfg.config_path))
    store.ensure_default_group()
    bus = EventBus()
    file_pipe = FilePipeline(cfg)
    remote_auth = RemoteAuthManager()
    vault_service = VaultService(store)
    store.set_redactor(vault_service.redactor.redact_obj)
    bus.set_redactor(vault_service.redactor.redact_obj)
    scheduler = GroupScheduler(cfg, store, bus, adapters=adapters, vault=vault_service, file_pipe=file_pipe)
    vault_admin_token = (cfg.vault_admin_token or "").strip()
    vault_admin_token_file = ""
    if not vault_admin_token:
        # Security default: never persist a management token to disk. Without an explicit
        # AGENT_GROUP_VAULT_ADMIN_TOKEN the generated process-only token is unknown to the
        # UI, so management stays effectively locked until the owner configures the env var.
        vault_admin_token = secrets.token_urlsafe(24)
    # Treat the management token itself as a secret for logs/SSE/trace/message redaction.
    vault_service.redactor.register(vault_admin_token)

    async def run_due_schedules():
        now = int(time.time())
        for task in store.due_schedules(now):
            gid, mid = task["group_id"], task["member_id"]
            group = store.get_group(gid)
            if not group:
                continue
            if group.plan_mode:
                store.claim_schedule(task, now, "计划模式，本次已跳过")
                continue
            member = store.get_member_view(gid, mid)
            if store.thread_info(gid)["archived"] or not store.schedule_scope_matches(task, group):
                store.claim_schedule(task, now, "会话归档或权限变化，已暂停", disable=True)
                continue
            if not member or not member.effective_enabled or member.adapter_type != "cli_worker":
                store.claim_schedule(task, now, "成员不可用，已暂停", disable=True)
                continue
            if now - task["due"] > 600:
                store.claim_schedule(task, now, "超过 10 分钟，已跳过")
                continue
            if (group.paused or group.goal_status not in ("idle","done") or group.pending_action_json
                    or scheduler._group_has_active_runs(gid) or store.list_pending_deferred(gid)
                    or scheduler._auto_group_lock(gid).locked()):
                continue
            if not store.claim_schedule(task, now, "已领取，未确认派发"):
                continue
            msg_id = None
            try:
                msg = store.append_message(group_id=gid, sender_id="user", sender_type="human",
                    content=f"⏱ 定时任务 · @{mid}\n{task['prompt']}", mentions=[mid],
                    chain_id="timer-" + uuid.uuid4().hex, metadata={"schedule_id":task["id"]})
                msg_id = msg.id
                store.begin_human_chain(gid)
                await bus.publish("message", msg.model_dump(), group_id=gid)
                runs = await scheduler.handle_new_message(msg)
                store.finish_schedule(task, "已派发" if runs else "未派发，请检查成员状态", msg_id)
            except Exception:
                logger.exception("Scheduled dispatch failed: %s", task["id"])
                store.finish_schedule(task, "派发异常，请核对运行记录", msg_id)

    async def schedule_loop():
        while True:
            try:
                await run_due_schedules()
                await scheduler.check_stalled_workers()
            except Exception:
                logger.exception("Schedule tick failed")
            await asyncio.sleep(2)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Non-blocking initial adapter probe
        asyncio.create_task(scheduler.probe_all())
        # Recover orphan runs left queued/running by a previous process (no PID killing).
        try:
            orphans = store.recover_orphan_runs()
            by_group: dict[str, list[dict]] = {}
            for o in orphans:
                by_group.setdefault(str(o["group_id"]), []).append(o)
            for gid, items in by_group.items():
                g = store.get_group(gid)
                if not g:
                    continue
                meta = {"reason": "restart_recovery", "run_ids": [o["id"] for o in items]}
                content = (
                    f"⚠️ 服务重启：{len(items)} 个未完成任务已标记失败（不自动重放），请群主确认后重试。"
                )
                updated = None
                if getattr(g, "goal_status", "idle") == "running":
                    updated = store.update_goal_state(gid, goal_status="waiting_user", paused=True)
                    content += " 目标已暂停为 waiting_user，等待群主确认后继续。"
                    meta["goal_status"] = "waiting_user"
                msg = store.append_message(
                    group_id=gid,
                    sender_id="system",
                    sender_type="system",
                    msg_type="system",
                    content=content,
                    chain_id=f"recover-{uuid.uuid4().hex[:6]}",
                    hop=0,
                    metadata=meta,
                )
                await bus.publish("message", msg.model_dump(), group_id=gid)
                if updated is not None:
                    await bus.publish("group_updated", updated.model_dump(), group_id=gid)
        except Exception:
            logger.exception("orphan run recovery failed")
        # Re-arm server-side debounce flushes for auto batches left pending by a restart.
        # Legacy manual defer_dispatch batches are intentionally NOT auto-flushed.
        try:
            resumed = scheduler.resume_auto_pending_all()
            if resumed:
                logger.info("resumed auto pending batches for %d group(s)", resumed)
        except Exception:
            logger.exception("auto pending recovery failed")
        timer_job = asyncio.create_task(schedule_loop())
        try:
            yield
        finally:
            timer_job.cancel()
            await asyncio.gather(timer_job, return_exceptions=True)
            try:
                await scheduler.shutdown_auto_flush()
            except Exception:
                logger.exception("auto flush shutdown failed")
            await scheduler.close_compactions()
            store.close()

    app = FastAPI(title="agent-group", version="0.6.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.run_due_schedules = run_due_schedules
    app.state.store = store
    app.state.bus = bus
    app.state.files = file_pipe
    app.state.scheduler = scheduler
    app.state.vault = vault_service
    app.state.vault_admin_token = vault_admin_token
    app.state.vault_admin_token_file = vault_admin_token_file
    app.state.remote_auth = remote_auth
    app.include_router(local_files_router)

    def _remote_session(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        return request.app.state.remote_auth.resolve(token)

    def _require_group_access(request: Request, group_id: str, *, write: bool = False):
        """Local loopback keeps existing access; remote needs a paired group-scoped session."""
        if is_local_request(request):
            return None
        sess = _remote_session(request)
        if sess is None or group_id not in sess.group_ids:
            raise HTTPException(404, "群聊不存在")
        if write:
            raise HTTPException(403, "远端配对会话仅允许只读查看")
        return sess

    def _require_attachment_access(request: Request, att_id: str, *, write: bool = False):
        att = store.get_attachment(att_id)
        if not att:
            raise HTTPException(404, "附件不存在")
        if is_local_request(request):
            return att
        sess = _remote_session(request)
        if sess is None or att.group_id not in sess.group_ids or att.source_type == "local_ref":
            raise HTTPException(404, "附件不存在")
        if write:
            raise HTTPException(403, "远端配对会话仅允许只读查看")
        return att

    def _remote_safe_attachment(att_dict: dict[str, Any]) -> dict[str, Any] | None:
        """Whitelist attachment DTO for remote clients: no local_ref, paths or extracted content."""
        if att_dict.get("source_type") == "local_ref":
            return None
        allowed = (
            "id", "group_id", "message_id", "source_type", "sha256",
            "original_name", "mime_type", "size_bytes", "parse_status",
            "parser_used", "created_at",
        )
        safe = {k: att_dict[k] for k in allowed if k in att_dict}
        if att_dict.get("thumb_path"):
            safe["thumb_path"] = f"/api/files/{safe.get('id')}/thumb"
        return safe

    def _serialize_message_for_client(msg, request: Request) -> dict[str, Any]:
        data = msg.model_dump()
        if not is_local_request(request):
            clean_atts = []
            for att in data.get("attachments", []):
                safe = _remote_safe_attachment(att)
                if safe is not None:
                    clean_atts.append(safe)
            data["attachments"] = clean_atts
        return data

    def _remote_safe_group(g) -> dict[str, Any]:
        data = g if isinstance(g, dict) else g.model_dump()
        allowed = (
            "id", "name", "announcement", "read_only", "trigger_mode", "access_mode",
            "max_relay_hops", "relay_hop_offset", "paused", "pause_reason",
            "paused_trigger_msg_id", "relay_hop", "rp_mode", "summary",
            "summary_upto_msg_id", "avatar_url", "admin_member_id", "admin_mode",
            "active_goal", "goal_status", "goal_round", "goal_max_rounds",
            "goal_summary", "goal_epoch", "goal_nudge_count", "admin_converged",
            "created_at", "updated_at",
        )
        return {k: data[k] for k in allowed if k in data}

    def _remote_safe_member(view) -> dict[str, Any]:
        data = view if isinstance(view, dict) else view.model_dump()
        allowed = (
            "id", "display_name", "group_title", "adapter_type", "harness",
            "color", "avatar_text", "avatar_url", "enabled", "timeout_sec",
            "group_id", "effective_model", "effective_group_title",
            "effective_enabled", "runtime_status", "active_run_id",
            "unread_count", "context_mode", "session_epoch", "turn_count",
        )
        if data.get("removed") or data.get("deleted"):
            safe_removed = {k: data[k] for k in ("id", "group_id") if k in data}
            safe_removed["removed" if data.get("removed") else "deleted"] = True
            return safe_removed
        return {k: data[k] for k in allowed if k in data}

    def _sanitize_remote_payload(value: Any) -> Any:
        if isinstance(value, list):
            out = []
            for item in value:
                safe = _sanitize_remote_payload(item)
                if safe is not None:
                    out.append(safe)
            return out
        if isinstance(value, dict):
            if "source_type" in value and ("storage_path" in value or "original_name" in value):
                att = _remote_safe_attachment(value)
                if att is None:
                    return None
                # Also strip any embedded extraction content / local metadata paths.
                att.pop("extracted_text", None)
                att.pop("extracted_meta", None)
                return att
            out_dict: dict[str, Any] = {}
            for k, v in value.items():
                if k in ("storage_path", "thumb_path") and isinstance(v, str):
                    out_dict[k] = ""
                elif k in ("workspace_path", "role_prompt", "role_override", "effective_role_prompt", "api_base", "api_key_env"):
                    continue
                else:
                    out_dict[k] = _sanitize_remote_payload(v)
            return out_dict
        return value

    def _remote_read_path_allowed(path: str) -> bool:
        if path in ("/api/groups", "/api/search", "/api/events"):
            return True
        parts = [p for p in path.split("/") if p]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "groups":
            return True
        if (
            len(parts) == 4
            and parts[0] == "api"
            and parts[1] == "groups"
            and parts[3] in ("messages", "files", "members", "search", "export")
        ):
            return True
        if (
            len(parts) == 4
            and parts[0] == "api"
            and parts[1] == "files"
            and parts[3] in ("download", "thumb", "preview")
        ):
            return True
        return False

    @app.middleware("http")
    async def remote_default_deny(request: Request, call_next):
        path = request.url.path
        if path.startswith("/api/") and not is_local_request(request):
            # /api/local/* keeps its own strict loopback dependency (returns 403 closed).
            if path == "/api/local" or path.startswith("/api/local/"):
                return await call_next(request)
            method = request.method.upper()
            allowed = False
            if path == "/api/remote-auth/exchange" and method == "POST":
                allowed = True
            elif path == "/api/remote-auth/logout" and method == "POST":
                allowed = True
            elif path == "/api/remote-auth/status" and method == "GET":
                allowed = True
            elif method in ("GET", "HEAD"):
                allowed = _remote_read_path_allowed(path)
            if not allowed:
                if method in ("GET", "HEAD"):
                    return JSONResponse({"detail": "资源不存在"}, status_code=404)
                return JSONResponse({"detail": "远端配对会话仅允许只读查看"}, status_code=403)
        return await call_next(request)

    custom_avatars_dir = cfg.data_dir / "avatars"
    custom_avatars_dir.mkdir(parents=True, exist_ok=True)

    def _safe_avatar_path(filename: str) -> Path | None:
        if not filename or "/" in filename or "\\" in filename or ".." in filename or filename.startswith("."):
            return None
        if Path(filename).name != filename:
            return None
        try:
            root = custom_avatars_dir.resolve()
            candidate = (custom_avatars_dir / filename).resolve()
            if candidate == root or not candidate.is_relative_to(root):
                return None
            return candidate
        except (OSError, ValueError):
            return None

    async def _save_avatar_upload(file: UploadFile, dest_path: Path) -> None:
        max_bytes = min(cfg.max_upload_bytes, _MAX_AVATAR_BYTES)
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = await file.read(256 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                await file.close()
                raise HTTPException(413, f"头像文件过大，超过上限 {max_bytes} bytes")
            chunks.append(chunk)
        await file.close()
        raw = b"".join(chunks)
        if not raw:
            raise HTTPException(400, "上传的文件为空")
        try:
            await asyncio.to_thread(_process_avatar_png, raw, dest_path)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    # ── Owner Profile ────────────────────────────────────────────────────────

    @app.get("/api/owner")
    async def get_owner():
        return store.get_owner_profile().model_dump()

    @app.patch("/api/owner")
    async def update_owner(patch: OwnerProfileUpdate):
        updated = store.update_owner_profile(patch)
        await bus.publish("owner_updated", updated.model_dump())
        return updated.model_dump()

    # ── Global runtime settings ──────────────────────────────────────────────

    def _settings_payload() -> dict[str, Any]:
        return {
            "global_concurrency": scheduler.get_global_concurrency(),
            "active_slots": scheduler.get_active_slots(),
            "min": 1,
            "max": 32,
        }

    @app.get("/api/settings")
    async def get_settings():
        return _settings_payload()

    @app.patch("/api/settings")
    async def update_settings(patch: SettingsUpdate):
        await scheduler.set_global_concurrency(patch.global_concurrency)
        return _settings_payload()

    @app.post("/api/owner/avatar")
    async def upload_owner_avatar(file: UploadFile = File(...)):
        dest_path = _safe_avatar_path("user.png")
        if dest_path is None:
            raise HTTPException(400, "头像路径无效")
        await _save_avatar_upload(file, dest_path)
        ts = int(time.time() * 1000)
        avatar_url = f"/api/avatars/user.png?v={ts}"
        updated = store.update_owner_profile(OwnerProfileUpdate(avatar_url=avatar_url))
        await bus.publish("owner_updated", updated.model_dump())
        return updated.model_dump()

    # ── Health & Models ──────────────────────────────────────────────────────

    @app.get("/api/health")
    async def health():
        return {"ok": True, "version": "0.6.0"}

    @app.get("/api/health/adapters")
    async def adapters_health():
        items = await scheduler.probe_all()
        return [i.model_dump() for i in items]

    @app.get("/api/models/catalog")
    async def models_catalog():
        cat = await asyncio.to_thread(get_full_model_catalog)
        return {k: [m.model_dump() for m in v] for k, v in cat.items()}

    # ── Groups ───────────────────────────────────────────────────────────────

    # ── Remote attachment-view pairing (loopback-issued, short-lived, group-scoped cookie) ──
    @app.post("/api/remote-auth/pair")
    async def create_remote_pairing(request: Request, body: dict[str, Any] = Body(default_factory=dict)):
        if not is_local_request(request):
            raise HTTPException(403, "仅本机可生成配对码")
        raw_ids = body.get("group_ids")
        if raw_ids is None:
            group_ids = [g.id for g in store.list_groups()]
        elif isinstance(raw_ids, list):
            group_ids = [str(x).strip() for x in raw_ids if str(x).strip()]
        else:
            raise HTTPException(400, "group_ids 必须是列表")
        group_ids = [gid for gid in group_ids if store.get_group(gid)]
        if not group_ids:
            raise HTTPException(400, "至少需要一个存在的群")
        try:
            pairing = request.app.state.remote_auth.create_pairing(group_ids)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {
            "code": pairing.code,
            "group_ids": sorted(pairing.group_ids),
            "expires_in": int(request.app.state.remote_auth.pairing_ttl_sec),
        }

    @app.post("/api/remote-auth/exchange")
    async def exchange_remote_pairing(request: Request, body: dict[str, Any] = Body(default_factory=dict)):
        client_key = request.client.host if request.client else "unknown"
        if not request.app.state.remote_auth.allow_exchange(client_key):
            raise HTTPException(429, "配对请求过于频繁，请稍后再试")
        session = request.app.state.remote_auth.exchange(str(body.get("code") or ""))
        if session is None:
            raise HTTPException(403, "配对码无效或已过期")
        response = JSONResponse({
            "ok": True,
            "group_ids": sorted(session.group_ids),
            "expires_in": int(request.app.state.remote_auth.session_ttl_sec),
        })
        response.set_cookie(
            COOKIE_NAME,
            session.token,
            max_age=int(request.app.state.remote_auth.session_ttl_sec),
            httponly=True,
            samesite="lax",
            secure=(request.url.scheme == "https"),
            path="/",
        )
        return response

    @app.post("/api/remote-auth/logout")
    async def logout_remote_session(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        request.app.state.remote_auth.revoke(token)
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE_NAME, path="/")
        return response

    @app.get("/api/remote-auth/status")
    async def remote_auth_status(request: Request):
        local = is_local_request(request)
        if local:
            return {"local": True, "authenticated": True, "group_ids": None, "expires_at": None}
        info = request.app.state.remote_auth.info(request.cookies.get(COOKIE_NAME))
        if info is None:
            return {"local": False, "authenticated": False, "group_ids": [], "expires_at": None}
        return {"local": False, "authenticated": True, **info}

    def require_thread_access(request: Request, gid: str):
        if not is_local_request(request) or request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin","none"):
            raise HTTPException(403, "仅本机可管理会话")
        if not store.get_group(gid):
            raise HTTPException(404, "会话不存在")

    def require_work_mode(gid: str):
        group = store.get_group(gid)
        if group and group.plan_mode:
            raise HTTPException(409, "当前会话只做计划，请先退出计划模式")

    @app.post("/api/groups/{group_id}/plan-mode")
    async def change_plan_mode(group_id: str, request: Request, body: dict):
        require_thread_access(request, group_id)
        enabled = body.get("enabled")
        if type(enabled) is not bool:
            raise HTTPException(422, "需要布尔值 enabled")
        if enabled and not scheduler.planners(group_id):
            raise HTTPException(409, "请先添加支持计划模式的 Codex、Antigravity、Qoder CLI 或 OpenAI 兼容成员")
        async with scheduler._auto_group_lock(group_id):
            if scheduler._group_has_active_runs(group_id) or group_id in scheduler._compact_tasks:
                raise HTTPException(409, "请等本会话任务结束或先打断，再切换模式")
            try:
                group = store.set_plan_mode(group_id, enabled)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
        await bus.publish("group_updated", group.model_dump(), group_id=group_id)
        return group.model_dump()

    @app.get("/api/groups/{group_id}/schedules")
    async def list_schedules(group_id: str, request: Request):
        require_thread_access(request, group_id)
        return store.schedules(group_id)

    def save_schedule(group_id, request, body, task_id=None):
        require_thread_access(request, group_id)
        try:
            tid = store.change_schedule(group_id, body, int(time.time()), task_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"id":tid}

    @app.post("/api/groups/{group_id}/schedules")
    async def create_schedule(group_id: str, request: Request, body: dict):
        return save_schedule(group_id,request,body)

    @app.patch("/api/groups/{group_id}/schedules/{task_id}")
    async def update_schedule(group_id: str, task_id: str, request: Request, body: dict):
        if "delete" in body:
            raise HTTPException(422, "无效操作")
        return save_schedule(group_id,request,body,task_id)

    @app.delete("/api/groups/{group_id}/schedules/{task_id}")
    async def delete_schedule(group_id: str, task_id: str, request: Request):
        return save_schedule(group_id,request,{"delete":True},task_id)

    @app.post("/api/groups/{group_id}/threads")
    async def new_thread(group_id: str, request: Request):
        require_thread_access(request, group_id)
        tid = store.create_thread(group_id)
        await bus.publish("threads_changed", {"id":tid}, group_id=tid)
        return {"id":tid, "thread":store.thread_info(tid)}

    @app.patch("/api/groups/{group_id}/thread")
    async def edit_thread(group_id: str, request: Request, body: dict):
        require_thread_access(request, group_id)
        try:
            thread = store.edit_thread(group_id, body)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        await bus.publish("threads_changed", {"id":group_id}, group_id=group_id)
        return thread

    @app.get("/api/groups")
    async def list_groups(request: Request):
        groups = store.list_groups()
        if not is_local_request(request):
            sess = _remote_session(request)
            if sess is None:
                raise HTTPException(404, "群聊不存在")
            groups = [g for g in groups if g.id in sess.group_ids]
        out = []
        local = is_local_request(request)
        for g in groups:
            msgs = store.list_messages(g.id, limit=1)
            last_msg = (
                msgs[-1].model_dump() if msgs and local
                else (_serialize_message_for_client(msgs[-1], request) if msgs else None)
            )
            members = scheduler.enrich_member_views(g.id, store.list_group_members(g.id))
            out.append(
                {
                    **(g.model_dump() if local else _remote_safe_group(g)),
                    **({"thread": store.thread_info(g.id)} if local else {}),
                    "last_message": last_msg,
                    "member_count": len(members),
                    "active_count": sum(1 for m in members if m.runtime_status in ("running", "queued")),
                    "unread_total": 0,
                }
            )
        return out

    @app.post("/api/groups")
    async def create_group(payload: GroupCreate):
        group = store.create_group(payload)
        await bus.publish("group_created", group.model_dump())
        return group.model_dump()

    @app.get("/api/groups/{group_id}")
    async def get_group(group_id: str, request: Request):
        g = store.get_group(group_id)
        if not g:
            raise HTTPException(404, "群聊不存在")
        _require_group_access(request, group_id)
        return {**g.model_dump(), "wait_seconds":scheduler.speech_window(group_id)} if is_local_request(request) else _remote_safe_group(g)

    @app.patch("/api/groups/{group_id}")
    async def update_group(group_id: str, patch: GroupUpdate, request: Request):
        prev = store.get_group(group_id)
        if not prev:
            raise HTTPException(404, "群聊不存在")
        _require_group_access(request, group_id, write=True)
        prev_paused = prev.paused
        prev_trigger_id = prev.paused_trigger_msg_id
        # Sample before the state write AND event publish: a batch timer that wins while
        # bus.publish yields must still look "concurrent" to resume_after_unpause.
        gen_before = scheduler.auto_flush_gen(group_id)
        g = store.update_group(group_id, patch)
        if not g:
            raise HTTPException(404, "群聊不存在")
        await bus.publish("group_updated", g.model_dump(), group_id=group_id)
        if prev_paused and g.paused is False:
            # Real manual pause lift: flush pending and fall back to one admin nudge if needed.
            await scheduler.resume_after_unpause(
                group_id,
                source="manual-resume",
                trigger_msg_id=prev_trigger_id,
                gen_before=gen_before,
            )
        return g.model_dump()

    @app.delete("/api/groups/{group_id}")
    async def delete_group(group_id: str, request: Request):
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        _require_group_access(request, group_id, write=True)
        if scheduler._group_has_active_runs(group_id) or store.list_pending_deferred(group_id):
            raise HTTPException(409, "请先结束该会话中的任务")
        try:
            ok = store.delete_group(group_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        await bus.publish("group_deleted", {"id":group_id}, group_id=group_id)
        if not ok:
            raise HTTPException(404, "群聊不存在")
        scheduler.cleanup_group(group_id)
        grp_avatar_path = _safe_avatar_path(f"grp-{group_id}.png")
        if grp_avatar_path and grp_avatar_path.is_file():
            try:
                grp_avatar_path.unlink()
            except OSError:
                pass
        return {"ok": True}

    @app.post("/api/groups/{group_id}/avatar")
    async def upload_group_avatar(group_id: str, file: UploadFile = File(...)):
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        dest_path = _safe_avatar_path(f"grp-{group_id}.png")
        if dest_path is None:
            raise HTTPException(400, "群 ID 无效")
        await _save_avatar_upload(file, dest_path)
        ts = int(time.time() * 1000)
        avatar_url = f"/api/avatars/grp-{group_id}.png?v={ts}"
        updated = store.update_group(group_id, GroupUpdate(avatar_url=avatar_url))
        if not updated:
            raise HTTPException(404, "群聊不存在")
        await bus.publish("group_updated", updated.model_dump(), group_id=group_id)
        return updated.model_dump()

    @app.post("/api/groups/{group_id}/admin")
    async def set_group_admin(group_id: str, body: GroupAdminUpdate):
        group = store.get_group(group_id)
        if not group:
            raise HTTPException(404, "群聊不存在")
        fields = body.model_dump(exclude_unset=True)
        new_mode = fields.get("admin_mode") if fields.get("admin_mode") is not None else group.admin_mode
        mode_label = "全程主动主持" if new_mode == "proactive" else "轻度主持"
        notice_text: str | None = None

        if "member_id" in fields:
            raw_mid = fields["member_id"]
            mid = raw_mid.strip() if isinstance(raw_mid, str) else None
            if not mid:
                updated = store.update_group(
                    group_id,
                    GroupUpdate(admin_member_id=None, admin_mode=new_mode),
                )
                notice_text = "已卸任群管理员"
            else:
                view = store.get_member_view(group_id, mid)
                if not view:
                    raise HTTPException(404, "该成员不在当前群聊中")
                if not view.effective_enabled:
                    raise HTTPException(400, "不能任命已禁用的成员为群管理员")
                if view.adapter_type != "cli_worker":
                    raise HTTPException(400, "只能任命可自动运行的 Worker 成员为群管理员")
                updated = store.update_group(
                    group_id,
                    GroupUpdate(admin_member_id=mid, admin_mode=new_mode),
                )
                notice_text = f"已任命 {view.display_name} 为群管理员（{mode_label}）"
        else:
            updated = store.update_group(group_id, GroupUpdate(admin_mode=new_mode))
            if updated and updated.admin_member_id and new_mode != group.admin_mode:
                notice_text = f"群管理员主持强度已切换为{mode_label}"

        if not updated:
            raise HTTPException(404, "群聊不存在")
        if notice_text:
            sys_msg = store.append_message(
                group_id=group_id,
                sender_id="system",
                sender_type="system",
                msg_type="system",
                content=notice_text,
                chain_id=f"adm-{uuid.uuid4().hex[:6]}",
                hop=0,
            )
            await bus.publish("message", sys_msg.model_dump(), group_id=group_id)
        await bus.publish("group_updated", updated.model_dump(), group_id=group_id)
        return updated.model_dump()

    @app.post("/api/groups/{group_id}/admin/nudge")
    async def nudge_group_admin(group_id: str):
        require_work_mode(group_id)
        group = store.get_group(group_id)
        if not group:
            raise HTTPException(404, "群聊不存在")
        if not group.admin_member_id:
            raise HTTPException(400, "当前群尚未任命群管理员")
        admin_view = store.get_member_view(group_id, group.admin_member_id)
        if not admin_view or not admin_view.effective_enabled or admin_view.adapter_type != "cli_worker":
            raise HTTPException(400, "当前群管理员不可用或未启用")
        run = await scheduler.trigger_admin_nudge(group_id)
        if run is None:
            raise HTTPException(400, "暂无可推进的群聊消息")
        return {"ok": True, "run": run.model_dump()}

    @app.post("/api/groups/{group_id}/goal")
    async def start_group_goal(group_id: str, body: GoalCreate):
        require_work_mode(group_id)
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        try:
            res = await scheduler.start_goal(
                group_id,
                body.goal,
                max_rounds=body.max_rounds,
                admin_member_id=body.admin_member_id,
            )
            return res["group"]
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/groups/{group_id}/goal/control")
    async def control_group_goal(group_id: str, body: GoalControl):
        require_work_mode(group_id)
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        try:
            res = await scheduler.control_goal(
                group_id,
                body.action,
                add_rounds=body.add_rounds,
            )
            result = res["group"]
            if result.get("paused") is False:
                # Covers done/clear as well; resume/extend usually already flushed inside
                # control_goal, so this is an idempotent no-op when nothing is pending.
                scheduler.kick_auto_pending(group_id)
            return result
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/groups/{group_id}/continue-relay")
    async def continue_relay(group_id: str, add_hops: int = Query(default=6, ge=1, le=20)):
        require_work_mode(group_id)
        # Capture before consuming the pause AND before publishing: see PATCH handler.
        gen_before = scheduler.auto_flush_gen(group_id)
        g, paused_msg_id, consumed = store.consume_hop_limit_pause(group_id, add_hops)
        if not g:
            raise HTTPException(404, "群聊不存在")
        if not consumed:
            # Repeated click or not a genuine hop-limit pause: no offset bump, no history
            # lookup, no replay and no admin fallback.
            return {
                "group": g.model_dump(),
                "message": None,
                "dispatched_runs": [],
            }
        sys_msg = store.append_message(
            group_id=group_id,
            sender_id="system",
            sender_type="system",
            msg_type="system",
            content=f"已延长自动接力上限（+{add_hops} 轮），当前上限 {g.max_relay_hops + g.relay_hop_offset} 轮。",
            chain_id=f"resume-{uuid.uuid4().hex[:8]}",
            hop=0,
        )
        await bus.publish("group_updated", g.model_dump(), group_id=group_id)
        await bus.publish("message", sys_msg.model_dump(), group_id=group_id)
        # Genuine hop-limit resume: flush pending / replay paused trigger / admin fallback,
        # all under the scheduler's per-group auto lock (serialised with batch timers).
        dispatched_runs = await scheduler.resume_after_unpause(
            group_id,
            source="continue-relay",
            trigger_msg_id=paused_msg_id,
            gen_before=gen_before,
        )
        return {
            "group": g.model_dump(),
            "message": sys_msg.model_dump(),
            "dispatched_runs": [_run_summary(r) for r in dispatched_runs],
        }

    @app.post("/api/groups/{group_id}/cancel-active")
    async def cancel_active(group_id: str):
        """Request cancellation of every queued/running run in this group (no auto-pause)."""
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        requested = await scheduler.cancel_active_runs(group_id)
        return {"ok": True, "requested_run_ids": requested, "count": len(requested)}

    @app.get("/api/groups/{group_id}/pending-dispatch")
    async def pending_dispatch(group_id: str):
        group = store.get_group(group_id)
        if not group:
            raise HTTPException(404, "群聊不存在")
        pending = store.list_pending_deferred(group_id)
        auto_count = sum(1 for m in pending if m.metadata.get("auto_dispatch"))
        if group.pause_reason=="manual" and group.admin_member_id:
            ready = sum(1 for m in pending if m.metadata.get("auto_dispatch")
                        and m.metadata.get("pause_admin")==group.admin_member_id)
            return {"message_ids":[m.id for m in pending], "count":len(pending),
                    "auto_count":auto_count, "admin_pending_count":ready,
                    "wait_seconds":scheduler.speech_window(group_id)}
        return {"message_ids": [m.id for m in pending], "count": len(pending), "auto_count": auto_count,
                "wait_seconds": scheduler.speech_window(group_id)}

    @app.post("/api/groups/{group_id}/speech-window")
    async def speech_window(group_id: str, request: Request, body: dict):
        require_thread_access(request, group_id)
        if body == {"finish": True}:
            g = store.get_group(group_id)
            if g.pause_reason == "goal_paused" or (g.pause_reason=="manual" and not g.admin_member_id):
                raise HTTPException(409,"会话已暂停，请先恢复")
            runs = await scheduler.update_speech_window(group_id, None)
            if runs is AUTO_FLUSH_ERROR:
                raise HTTPException(503, "合并发言失败，请稍后重试")
            return {"ok":True, "runs":len(runs or [])}
        seconds = body.get("seconds")
        if type(seconds) is not int or seconds not in (0,2,5,10,20,30):
            raise HTTPException(422, "不支持的连发等待时间")
        await scheduler.update_speech_window(group_id, seconds)
        return {"ok":True, "wait_seconds":seconds}

    @app.post("/api/groups/{group_id}/typing")
    async def typing_ping(group_id: str, request: Request, body: dict | None = Body(default=None)):
        """Lightweight heartbeat: while the owner is typing, extend the auto-batch quiet window."""
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        if body and "active" in body:
            require_thread_access(request,group_id)
            client = body.get("client")
            if not isinstance(client,str) or not 1<=len(client)<=64 or type(body["active"]) is not bool:
                raise HTTPException(422,"无效的输入状态")
            scheduler.note_draft(group_id,client,body["active"])
        else:
            scheduler.note_typing(group_id)
        return {"ok": True}

    @app.post("/api/groups/{group_id}/dispatch-pending")
    async def dispatch_pending(group_id: str):
        """Claim deferred ("continuous speech") human messages and wake agents once for the batch."""
        group = store.get_group(group_id)
        if not group:
            raise HTTPException(404, "群聊不存在")
        claimed, blocked = store.claim_deferred(group_id)
        if blocked or not claimed:
            return {
                "ok": True, "message_ids": [m.id for m in claimed],
                "trigger_msg_id": None, "dispatched_runs": [],
                "blocked_reason": "paused" if blocked else None,
            }
        trigger = claimed[-1]
        union: list[str] = []
        for item in claimed:
            for mention in item.mentions:
                if mention not in union:
                    union.append(mention)
        extra = [m for m in union if m not in trigger.mentions]
        result: dict[str, Any] = {
            "ok": True,
            "message_ids": [m.id for m in claimed],
            "trigger_msg_id": trigger.id,
            "dispatched_runs": [],
            "blocked_reason": None,
        }
        try:
            runs = await scheduler.handle_new_message(trigger, extra_mentions=extra)
            fresh = store.get_group(group_id)
            if fresh:
                await bus.publish("group_updated", fresh.model_dump(), group_id=group_id)
        except Exception as exc:
            result["blocked_reason"] = "dispatch_error"
            logger.warning("Message %s: deferred dispatch incomplete err_type=%s", trigger.id, type(exc).__name__)
            result["dispatch_error"] = "dispatch_incomplete"
            try:
                runs = store.runs_for_dispatch(group_id, trigger.id, trigger.chain_id)
                result["dispatched_runs"] = [_run_summary(r) for r in runs]
            except Exception as exc:
                logger.warning("Message %s: cannot verify created runs err_type=%s", trigger.id, type(exc).__name__)
                result["dispatch_error"] = "dispatch_status_unknown"
            return result
        result["dispatched_runs"] = [_run_summary(r) for r in runs]
        return result

    # ── Members & Models ─────────────────────────────────────────────────────

    @app.get("/api/members")
    async def list_all_members():
        return [m.model_dump() for m in store.list_members()]

    @app.post("/api/members")
    async def create_global_member(payload: MemberCreate):
        try:
            m = store.create_member(payload)
        except DuplicateMemberError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        await bus.publish("member_updated", m.model_dump())
        return m.model_dump()

    @app.post("/api/members/{member_id}/clone")
    async def clone_global_member(member_id: str, req: MemberCloneRequest):
        try:
            m = store.clone_member(member_id, req)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except DuplicateMemberError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        await bus.publish("member_updated", m.model_dump())
        return m.model_dump()

    @app.delete("/api/members/{member_id}")
    async def delete_global_member(member_id: str):
        affected_groups = store.list_group_ids_with_admin(member_id)
        ok = store.delete_member(member_id)
        if not ok:
            raise HTTPException(404, "成员不存在")
        avatar_path = _safe_avatar_path(f"{member_id}.png")
        if avatar_path and avatar_path.is_file():
            try:
                avatar_path.unlink()
            except OSError:
                pass
        for gid in affected_groups:
            g = store.get_group(gid)
            if g:
                await bus.publish("group_updated", g.model_dump(), group_id=gid)
        await bus.publish("member_updated", {"id": member_id, "deleted": True})
        return {"ok": True}

    @app.post("/api/members/{member_id}/avatar")
    async def upload_member_avatar(member_id: str, file: UploadFile = File(...)):
        if not store.get_member(member_id):
            raise HTTPException(404, "成员不存在")
        dest_path = _safe_avatar_path(f"{member_id}.png")
        if dest_path is None:
            raise HTTPException(400, "成员 ID 无效")
        await _save_avatar_upload(file, dest_path)
        ts = int(time.time() * 1000)
        avatar_url = f"/api/avatars/{member_id}.png?v={ts}"
        updated = store.update_member(member_id, MemberUpdate(avatar_url=avatar_url))
        if not updated:
            raise HTTPException(404, "成员不存在")
        await bus.publish("member_updated", updated.model_dump())
        return updated.model_dump()

    @app.get("/api/avatars/{filename}")
    async def serve_custom_avatar(filename: str):
        target = _safe_avatar_path(filename)
        if target is None or not target.is_file():
            raise HTTPException(404, "头像不存在")
        media_type = mimetypes.guess_type(target.name)[0] or "image/png"
        return FileResponse(str(target), media_type=media_type)

    @app.get("/api/avatars-builtin")
    async def list_builtin_avatars():
        avatars_dir = cfg.web_dir / "avatars"
        if not avatars_dir.is_dir():
            return []
        items = []
        for p in sorted(avatars_dir.iterdir(), key=lambda x: x.name.lower()):
            if p.is_file() and p.suffix.lower() in _BUILTIN_AVATAR_EXTS:
                items.append({"name": p.name, "url": f"/avatars/{p.name}"})
        return items

    @app.patch("/api/members/{member_id}")
    async def update_global_member(member_id: str, patch: MemberUpdate):
        m = store.update_member(member_id, patch)
        if not m:
            raise HTTPException(404, "成员不存在")
        await bus.publish("member_updated", m.model_dump())
        return m.model_dump()

    @app.get("/api/groups/{group_id}/members")
    async def list_group_members(group_id: str, request: Request):
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        _require_group_access(request, group_id)
        views = scheduler.enrich_member_views(group_id, store.list_group_members(group_id))
        if is_local_request(request):
            return [v.model_dump() for v in views]
        return [_remote_safe_member(v) for v in views]

    @app.post("/api/groups/{group_id}/members/add")
    async def add_member_to_group(group_id: str, body: dict[str, Any]):
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        mid = str(body.get("member_id", "")).strip()
        if not mid:
            raise HTTPException(400, "缺少 member_id")
        member = store.get_member(mid)
        if not member:
            raise HTTPException(404, "成员不存在")
        already_in = store.get_member_view(group_id, mid) is not None
        view = store.add_group_member(group_id, mid)
        if not view:
            raise HTTPException(404, "群聊或成员不存在")
        if not already_in:
            sys_msg = store.append_message(
                group_id=group_id,
                sender_id="system",
                sender_type="system",
                msg_type="system",
                content=f"{member.display_name} 已加入群聊。",
                chain_id=f"add-{uuid.uuid4().hex[:6]}",
                hop=0,
            )
            await bus.publish("message", sys_msg.model_dump(), group_id=group_id)
        enriched = scheduler.enrich_member_views(group_id, [view])[0]
        await bus.publish("member_updated", enriched.model_dump(), group_id=group_id)
        return enriched.model_dump()

    @app.delete("/api/groups/{group_id}/members/{member_id}")
    async def remove_member_from_group(group_id: str, member_id: str):
        group_before = store.get_group(group_id)
        if not group_before:
            raise HTTPException(404, "群聊不存在")
        was_admin = group_before.admin_member_id == member_id
        member = store.get_member(member_id)
        display_name = member.display_name if member else member_id
        ok = store.remove_group_member(group_id, member_id)
        if not ok:
            raise HTTPException(404, "该成员不在当前群聊中")
        sys_msg = store.append_message(
            group_id=group_id,
            sender_id="system",
            sender_type="system",
            msg_type="system",
            content=f"{display_name} 已退出群聊。",
            chain_id=f"rm-{uuid.uuid4().hex[:6]}",
            hop=0,
        )
        await bus.publish("message", sys_msg.model_dump(), group_id=group_id)
        if was_admin:
            updated_g = store.get_group(group_id)
            if updated_g:
                await bus.publish("group_updated", updated_g.model_dump(), group_id=group_id)
        await bus.publish("member_updated", {"id": member_id, "group_id": group_id, "removed": True}, group_id=group_id)
        return {"ok": True, "group_id": group_id, "member_id": member_id}

    @app.patch("/api/groups/{group_id}/members/{member_id}")
    async def update_group_member(group_id: str, member_id: str, patch: GroupMemberOverrideUpdate):
        view = store.update_group_member_override(group_id, member_id, patch)
        if not view:
            raise HTTPException(404, "群聊或成员不存在")
        views = scheduler.enrich_member_views(group_id, [view])
        await bus.publish("member_updated", views[0].model_dump(), group_id=group_id)
        return views[0].model_dump()

    @app.post("/api/groups/{group_id}/members/join")
    async def join_member(group_id: str, body: dict[str, Any]):
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        mid = str(body.get("member_id", "")).strip().lower()
        if not mid:
            raise HTTPException(400, "缺少 member_id")
        existing = store.get_member(mid)
        if not existing:
            existing = store.upsert_member(
                Member(
                    id=mid,
                    display_name=body.get("display_name") or mid,
                    group_title=body.get("group_title") or "群友",
                    adapter_type=body.get("adapter_type") or "mcp_live",
                    harness=body.get("harness") or mid,
                    color=body.get("color") or "#8b5cf6",
                    avatar_text=mid[:2].upper(),
                    avatar_url=body.get("avatar_url"),
                    role_prompt=body.get("role_prompt") or "",
                )
            )
        else:
            store.update_member(
                mid,
                MemberUpdate(
                    display_name=body.get("display_name"),
                    group_title=body.get("group_title"),
                    role_prompt=body.get("role_prompt"),
                ),
            )
        store.ensure_group_member(group_id, mid)
        sys_msg = store.append_message(
            group_id=group_id,
            sender_id="system",
            sender_type="system",
            msg_type="system",
            content=f"{body.get('display_name') or existing.display_name}（MCP）已进入群聊。",
            chain_id=f"join-{uuid.uuid4().hex[:6]}",
            hop=0,
        )
        await bus.publish("message", sys_msg.model_dump(), group_id=group_id)
        view = store.get_member_view(group_id, mid)
        return view.model_dump() if view else {"ok": True}

    @app.get("/api/groups/{group_id}/members/{member_id}/inbox")
    async def member_inbox(
        group_id: str,
        member_id: str,
        request: Request,
        mark_read: bool = True,
        limit: int = 30,
        advance_session: bool | None = None,
    ):
        if not is_local_request(request):
            raise HTTPException(404, "群聊不存在")
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        member = store.get_member(member_id)
        if not member:
            raise HTTPException(404, "成员不存在")
        msgs = store.fetch_unread_messages(group_id, member_id, limit=limit)
        # By default, only mcp_live polls advance the shared cursor on inbox read so
        # cli_worker resume deltas aren't silently stolen by external inbox reads.
        should_advance = (
            mark_read
            and bool(msgs)
            and (advance_session if advance_session is not None else member.adapter_type == "mcp_live")
        )
        if should_advance:
            existing_session = store.get_worker_session(group_id, member_id)
            keep_resume = bool(
                member.adapter_type == "cli_worker"
                and existing_session
                and existing_session.native_session_id
            )
            store.advance_cursor(
                group_id,
                member_id,
                last_seen_msg_id=max(m.id for m in msgs),
                keep_existing_session=True,
                context_mode=existing_session.context_mode if (keep_resume and existing_session) else "window",
                expected_epoch=existing_session.session_epoch if existing_session else 0,
            )
        return {
            "group_id": group_id,
            "member_id": member_id,
            "messages": [m.model_dump() for m in msgs],
            "mentioned": [m.id for m in msgs if member_id.lower() in m.mentions or "all" in m.mentions],
        }

    @app.get("/api/groups/{group_id}/members/{member_id}/session")
    async def get_member_session(group_id: str, member_id: str, request: Request):
        if not is_local_request(request):
            raise HTTPException(404, "群聊不存在")
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        if not store.get_member(member_id):
            raise HTTPException(404, "成员不存在")
        ws = store.get_worker_session(group_id, member_id)
        if ws is not None:
            return ws.model_dump()
        return {
            "group_id": group_id,
            "member_id": member_id,
            "native_session_id": None,
            "last_seen_msg_id": 0,
            "context_mode": "window",
            "header_hash": None,
            "ws_tree_hash": None,
            "session_epoch": 0,
            "harness": None,
            "last_model": None,
            "workspace_path": None,
            "turn_count": 0,
            "total_input_tokens": 0,
            "last_input_tokens": 0,
            "total_output_tokens": 0,
            "last_reset_at": None,
            "last_reset_reason": None,
            "updated_at": None,
        }

    @app.post("/api/groups/{group_id}/clear-context")
    async def clear_context(group_id: str, request: Request, body: dict):
        if not is_local_request(request) or request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
            raise HTTPException(403, "仅限本机群聊窗口操作")
        _require_group_access(request, group_id, write=True)
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        expected = body.get("last_message_id")
        if type(expected) is not int or expected < 0:
            raise HTTPException(422, "需要最后一条消息编号")
        try:
            marker = scheduler.clear_context(group_id, expected)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        group = store.get_group(group_id).model_dump()
        message = store.get_message(marker).model_dump()
        await bus.publish("group_updated", group, group_id=group_id)
        await bus.publish("message", message, group_id=group_id)
        return {"group": group, "message": message}

    @app.post("/api/groups/{group_id}/members/{member_id}/reset-session")
    async def reset_member_session(group_id: str, member_id: str):
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        if not store.get_member(member_id):
            raise HTTPException(404, "成员不存在")
        new_epoch = store.reset_member_session(group_id, member_id, reason="manual")
        ws = store.get_worker_session(group_id, member_id)
        if ws is not None:
            await bus.publish("session_updated", ws.model_dump(), group_id=group_id)
        sys_msg = store.append_message(
            group_id=group_id,
            sender_id="system",
            sender_type="system",
            msg_type="system",
            content=f"已重置 {member_id} 的会话记忆（epoch={new_epoch}），下次发言将按窗口摘要重新加载。",
            chain_id=f"rst-{uuid.uuid4().hex[:6]}",
            hop=0,
        )
        await bus.publish("message", sys_msg.model_dump(), group_id=group_id)
        return {"ok": True, "session_epoch": new_epoch}

    # ── Files & Attachments ──────────────────────────────────────────────────

    @app.post("/api/groups/{group_id}/files")
    async def upload_file(group_id: str, request: Request, file: UploadFile = File(...)):
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        _require_group_access(request, group_id, write=True)
        max_bytes = cfg.max_upload_bytes
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                await file.close()
                raise HTTPException(413, f"文件过大，超过上限 {max_bytes} bytes")
            chunks.append(chunk)
        data = b"".join(chunks)
        try:
            att = await asyncio.to_thread(
                file_pipe.ingest_upload,
                group_id,
                file.filename or "upload",
                data,
                file.content_type,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        store.create_attachment(att)
        await bus.publish("file_added", att.model_dump(), group_id=group_id)
        return att.model_dump()

    @app.post("/api/groups/{group_id}/files/local-ref")
    async def attach_local_path(group_id: str, body: dict[str, Any], request: Request):
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        _require_group_access(request, group_id, write=True)
        raw_path = str(body.get("path", "")).strip()
        if not raw_path:
            raise HTTPException(400, "缺少 path")
        att = await asyncio.to_thread(file_pipe.ingest_local_ref, group_id, raw_path)
        store.create_attachment(att)
        await bus.publish("file_added", att.model_dump(), group_id=group_id)
        return att.model_dump()

    @app.get("/api/groups/{group_id}/files")
    async def list_group_files(group_id: str, request: Request):
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        sess = _require_group_access(request, group_id)
        local = is_local_request(request)
        atts = store.list_group_attachments(group_id)
        if not local:
            safe_atts = []
            for a in atts:
                safe = _remote_safe_attachment(a.model_dump())
                if safe is not None:
                    safe_atts.append(safe)
            return safe_atts
        return [a.model_dump() for a in atts]

    @app.get("/api/files/{att_id}/download")
    async def download_file(att_id: str, request: Request):
        att = _require_attachment_access(request, att_id)
        if not att or not att.storage_path:
            raise HTTPException(404, "原文件已不存在")
        p = Path(att.storage_path)
        if not p.exists() or not p.is_file():
            raise HTTPException(404, "原文件已不存在")
        return FileResponse(str(p), filename=att.original_name, media_type=att.mime_type)

    @app.get("/api/files/{att_id}/thumb")
    async def file_thumb(att_id: str, request: Request):
        att = _require_attachment_access(request, att_id)
        if not att or not att.thumb_path:
            raise HTTPException(404, "缩略图不存在")
        p = Path(att.thumb_path)
        if not p.exists() or not p.is_file():
            raise HTTPException(404, "缩略图文件缺失")
        return FileResponse(str(p), media_type="image/jpeg")

    @app.get("/api/files/{att_id}/preview")
    async def file_preview(att_id: str, request: Request):
        att = _require_attachment_access(request, att_id)
        if not att:
            raise HTTPException(404, "附件不存在")
        if is_local_request(request):
            return att.model_dump()
        safe = _remote_safe_attachment(att.model_dump())
        if safe is None:
            raise HTTPException(404, "附件不存在")
        return safe

    @app.post("/api/files/{att_id}/reparse")
    async def reparse_file(att_id: str, request: Request):
        att = _require_attachment_access(request, att_id, write=True)
        if not att:
            raise HTTPException(404, "附件不存在")
        status, parser_used, extracted, meta, thumb = await asyncio.to_thread(file_pipe.reparse, att)
        updated = store.update_attachment_parse(
            att_id,
            parse_status=status,
            parser_used=parser_used,
            extracted_text=extracted,
            extracted_meta=meta,
            thumb_path=thumb,
        )
        return updated.model_dump() if updated else {"ok": False}

    @app.delete("/api/files/{att_id}")
    async def delete_file(att_id: str, request: Request):
        att = _require_attachment_access(request, att_id, write=True)
        if not att:
            raise HTTPException(404, "附件不存在")
        file_pipe.remove_thumb_if_exists(att.thumb_path)
        store.delete_attachment(att_id)
        return {"ok": True}

    # ── Messages & Search ────────────────────────────────────────────────────

    @app.get("/api/groups/{group_id}/messages")
    async def list_messages(group_id: str, request: Request, limit: int = 200, before_id: int | None = None, after_id: int | None = None):
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        _require_group_access(request, group_id)
        msgs = store.list_messages(group_id, limit=limit, before_id=before_id, after_id=after_id)
        return [_serialize_message_for_client(m, request) for m in msgs]

    @app.post("/api/groups/{group_id}/messages")
    async def post_message(group_id: str, payload: MessageCreate, request: Request):
        group = store.get_group(group_id)
        if not group:
            raise HTTPException(404, "群聊不存在")
        _require_group_access(request, group_id, write=True)

        if payload.expected_plan_mode is not None and payload.expected_plan_mode != group.plan_mode:
            raise HTTPException(409, "会话模式已改变，请刷新后确认再发送")
        if group.plan_mode and payload.sender_type != "human":
            raise HTTPException(409, "计划模式不接受外部成员代发")
        if payload.reply_to_id is not None:
            parent = store.get_message(payload.reply_to_id)
            if not parent or parent.group_id != group_id:
                raise HTTPException(400, "不能跨会话引用消息")
        att_ids = list(payload.attachment_ids)
        # Ingest explicit local file paths + auto-detected existing paths in text
        local_paths = list(payload.local_file_paths)
        for detected in detect_local_paths_in_text(payload.content):
            if detected not in local_paths:
                local_paths.append(detected)
        for lp in local_paths:
            att = await asyncio.to_thread(file_pipe.ingest_local_ref, group_id, lp)
            store.create_attachment(att)
            att_ids.append(att.id)

        content = payload.content.strip()
        if not content and not att_ids:
            raise HTTPException(400, "消息内容和附件不能同时为空")
        if not content and att_ids:
            content = "[发送了文件]"

        mentions = parse_mentions(content)
        chain_id = f"ch-{uuid.uuid4().hex[:8]}"
        auto = bool(payload.auto_dispatch)
        if auto and (payload.sender_type != "human" or payload.msg_type != "chat"):
            raise HTTPException(400, "Only human chat messages can use auto_dispatch")
        # Direct owner controls are not part of a spoken paragraph.
        if (auto and group.admin_member_id and payload.sender_id == "user"
                and content.split()[0] in ("/进度","/停止","/优先","/延后","/转交","/清队","/重试")):
            auto = False
        defer = payload.defer_dispatch or auto
        if defer and (payload.sender_type != "human" or payload.msg_type != "chat"):
            raise HTTPException(400, "Only human chat messages can be deferred")
        meta = {
            k: v
            for k, v in payload.metadata.items()
            if k not in ("deferred_dispatch", "dispatched_at", "auto_dispatch","plan_mode","channel","pause_admin","paused_reply")
        }
        current = store.get_group(group_id)
        if not current or current.plan_mode != group.plan_mode:
            raise HTTPException(409, "会话模式已改变，请重新确认")
        direct_admin = scheduler.pause_recipient(current, payload.sender_id, payload.sender_type, mentions, content)
        if direct_admin:
            meta["pause_admin"] = direct_admin
        if group.plan_mode:
            meta["plan_mode"] = True
        if defer:
            meta["deferred_dispatch"] = True
        if auto:
            meta["auto_dispatch"] = True

        msg = store.append_message(
            group_id=group_id,
            sender_id=payload.sender_id,
            sender_type=payload.sender_type,
            msg_type=payload.msg_type,
            content=content,
            mentions=mentions,
            reply_to_id=payload.reply_to_id,
            attachment_ids=att_ids,
            chain_id=chain_id,
            hop=0,
            metadata=meta,
        )
        # The insert is committed. Neither side effect should invite a duplicate POST.
        if payload.sender_type == "human" and not defer:
            store.begin_human_chain(group_id)
        saved = msg.model_dump()
        result: dict[str, Any] = {"message": saved, "dispatched_runs": []}
        try:
            await bus.publish("message", saved, group_id=group_id)
            if payload.sender_type == "human" and not defer:
                fresh = store.get_group(group_id)
                if fresh:
                    await bus.publish("group_updated", fresh.model_dump(), group_id=group_id)
        except Exception as exc:
            logger.warning("Message %s: live publication failed err_type=%s", msg.id, type(exc).__name__)
            result["publish_error"] = "message_publish_failed"
        if defer:
            # Visible in chat immediately; the server debounce timer (auto_dispatch) or an
            # explicit dispatch-pending call wakes agents for the merged batch.
            result["deferred"] = True
            if auto:
                result["auto_dispatch"] = True
                try:
                    scheduler.schedule_auto_flush(group_id)
                except Exception as exc:
                    logger.warning("Message %s: schedule auto flush failed err_type=%s", msg.id, type(exc).__name__)
            return result

        try:
            runs = await scheduler.handle_new_message(msg)
        except Exception as exc:
            logger.warning("Message %s: dispatch incomplete err_type=%s", msg.id, type(exc).__name__)
            result["dispatch_error"] = "dispatch_incomplete"
            try:
                # Re-read rows can already contain prompts and output; only expose task identity/state.
                runs = store.runs_for_dispatch(group_id, msg.id, chain_id)
                result["dispatched_runs"] = [_run_summary(r) for r in runs]
            except Exception as exc:
                logger.warning("Message %s: cannot verify created runs err_type=%s", msg.id, type(exc).__name__)
                result["dispatch_error"] = "dispatch_status_unknown"
            return result
        result["dispatched_runs"] = [_run_summary(r) for r in runs]
        return result

    @app.patch("/api/messages/{message_id}")
    async def edit_message(message_id: int, patch: MessageUpdate, request: Request):
        existing = store.get_message(message_id)
        if not existing:
            raise HTTPException(404, "消息不存在")
        _require_group_access(request, existing.group_id, write=True)
        mentions = parse_mentions(patch.content)
        msg = store.update_message_content(message_id, patch.content, mentions=mentions)
        if not msg:
            raise HTTPException(404, "消息不存在")
        await bus.publish("message_updated", msg.model_dump(), group_id=msg.group_id)
        return msg.model_dump()

    @app.delete("/api/messages/{message_id}")
    async def recall_message(message_id: int, request: Request):
        existing = store.get_message(message_id)
        if not existing:
            raise HTTPException(404, "消息不存在")
        _require_group_access(request, existing.group_id, write=True)
        msg = store.soft_delete_message(message_id)
        if not msg:
            raise HTTPException(404, "消息不存在")
        await bus.publish("message_updated", msg.model_dump(), group_id=msg.group_id)
        return msg.model_dump()

    @app.post("/api/messages/{message_id}/pin")
    async def pin_message(message_id: int, body: dict[str, Any], request: Request):
        existing = store.get_message(message_id)
        if not existing:
            raise HTTPException(404, "消息不存在")
        _require_group_access(request, existing.group_id, write=True)
        pinned = bool(body.get("pinned", True))
        msg = store.set_message_pinned(message_id, pinned)
        if not msg:
            raise HTTPException(404, "消息不存在")
        await bus.publish("message_updated", msg.model_dump(), group_id=msg.group_id)
        return msg.model_dump()

    @app.post("/api/messages/{message_id}/rerun")
    async def rerun_message(message_id: int, request: Request):
        msg = store.get_message(message_id)
        if not msg:
            raise HTTPException(404, "消息不存在")
        _require_group_access(request, msg.group_id, write=True)
        if msg.metadata.get("plan_mode") or msg.metadata.get("channel")=="plan":
            raise HTTPException(409, "不能重跑历史计划，请重新发送指令")
        if msg.id <= store.context_floor(msg.group_id):
            raise HTTPException(409, "该消息属于旧上下文，请重新发送")
        runs = await scheduler.handle_new_message(msg, force_relay=True)
        return {"dispatched_runs": [_run_summary(r) for r in runs]}

    @app.get("/api/groups/{group_id}/search")
    async def search_group(group_id: str, request: Request, q: str = Query(default=""), limit: int = 50):
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        _require_group_access(request, group_id)
        msgs = store.search_messages(group_id, q, limit=limit)
        return [_serialize_message_for_client(m, request) for m in msgs]

    @app.get("/api/search")
    async def search_all(request: Request, q: str = Query(default=""), limit: int = 50):
        msgs = store.search_messages(None, q, limit=limit)
        if not is_local_request(request):
            sess = _remote_session(request)
            if sess is None:
                raise HTTPException(404, "群聊不存在")
            msgs = [m for m in msgs if m.group_id in sess.group_ids]
        return [_serialize_message_for_client(m, request) for m in msgs]

    # ── Runs & Summary ───────────────────────────────────────────────────────

    @app.get("/api/groups/{group_id}/runs")
    async def list_runs(group_id: str, request: Request, limit: int = 80):
        _require_group_access(request, group_id)
        return [_run_summary(r, stats=True) for r in store.list_runs(group_id, limit=limit)]

    @app.get("/api/runs/{run_id}")
    async def get_run(run_id: str, request: Request):
        r = store.get_run(run_id)
        if not r:
            raise HTTPException(404, "Run 不存在")
        _require_group_access(request, r.group_id)
        return r.model_dump()

    @app.post("/api/runs/{run_id}/retry")
    async def retry_run(run_id: str, request: Request):
        old = store.get_run(run_id)
        if old is not None:
            _require_group_access(request, old.group_id, write=True)
            require_work_mode(old.group_id)
            if old.chain_id.startswith("plan-"):
                raise HTTPException(409,"计划任务请在计划模式中重新提问")
            if old.trigger_msg_id and old.trigger_msg_id <= store.context_floor(old.group_id):
                raise HTTPException(409, "该任务属于旧上下文，请重新发送")
        active_before = (
            store.find_active_run(old.group_id, old.member_id, old.trigger_msg_id)
            if old is not None and old.trigger_msg_id is not None
            else None
        )
        new_run = await scheduler.retry_run(run_id)
        if not new_run:
            raise HTTPException(404, "无法重试该 Run")
        data = new_run.model_dump()
        deduped = bool(
            (active_before is not None and new_run.id == active_before.id)
            or (old is not None and new_run.id != old.id and new_run.retry_of_run_id != old.id and new_run.status in ("queued", "running"))
        )
        if deduped:
            data["deduped"] = True
        return data

    @app.post("/api/runs/{run_id}/cancel")
    async def cancel_run(run_id: str, request: Request):
        r = store.get_run(run_id)
        if r is not None:
            _require_group_access(request, r.group_id, write=True)
        ok = await scheduler.cancel_run(run_id)
        return {"ok": ok}

    @app.post("/api/groups/{group_id}/roundtable")
    async def start_roundtable(group_id: str, body: dict[str, Any] | None = None):
        require_work_mode(group_id)
        if not store.get_group(group_id):
            raise HTTPException(404, "群聊不存在")
        payload = body or {}
        topic = payload.get("topic")
        if topic is not None and not isinstance(topic, str):
            raise HTTPException(400, "topic 必须是字符串")
        member_ids = payload.get("member_ids")
        if member_ids is not None:
            if not isinstance(member_ids, list) or not all(isinstance(x, str) for x in member_ids):
                raise HTTPException(400, "member_ids 必须是字符串列表")
        raw_rounds = payload.get("rounds", 1)
        try:
            rounds_int = int(raw_rounds) if raw_rounds is not None else 1
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, "rounds 必须是整数") from exc
        rounds_clamped = max(1, min(3, rounds_int))
        try:
            return await scheduler.start_roundtable(
                group_id,
                topic=topic,
                member_ids=member_ids,
                rounds=rounds_clamped,
            )
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/groups/{group_id}/summarize")
    async def summarize_group(group_id: str, body: dict[str, Any] | None = None):
        require_work_mode(group_id)
        member_id = (body or {}).get("member_id")
        try:
            msg = await scheduler.summarize_group(group_id, member_id=member_id)
            return msg.model_dump()
        except Exception as exc:
            raise HTTPException(500, str(exc)) from exc

    # ── Credential Vault (management is admin-token only; run calls use run tokens) ──
    def _require_vault_admin(request: Request) -> None:
        supplied = request.headers.get("x-vault-admin-token") or ""
        expected = getattr(app.state, "vault_admin_token", "") or ""
        if not supplied or not expected or not hmac.compare_digest(supplied, expected):
            raise HTTPException(403, "需要凭证库管理令牌（X-Vault-Admin-Token）")

    def _request_run_token(request: Request) -> str:
        token = (request.headers.get("x-agent-group-run-token") or "").strip()
        if not token:
            auth = (request.headers.get("authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                token = auth[7:].strip()
        return token

    @app.get("/api/vault/status")
    async def vault_status():
        return {
            "dpapi_available": dpapi_available(),
            "item_count": len(vault_service.list_public_items()),
            "admin_token_file": getattr(app.state, "vault_admin_token_file", ""),
            "admin_token_source": (
                "env" if cfg.vault_admin_token else ("file" if getattr(app.state, "vault_admin_token_file", "") else "process")
            ),
            "capabilities": {
                "http_proxy": True,
                "openai_compat_inline": True,
                "ssh_execute": False,
                "persistent_mcp_vault_call": False,
            },
        }

    @app.get("/api/vault/items")
    async def list_vault_items(request: Request):
        _require_vault_admin(request)
        return {"items": vault_service.list_public_items()}

    @app.post("/api/vault/items")
    async def create_vault_item(request: Request, body: dict[str, Any] = Body(...)):
        _require_vault_admin(request)
        try:
            item = vault_service.create_item(body)
        except VaultValidationError as exc:
            raise HTTPException(400, str(exc)) from exc
        except VaultError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"item": item}

    @app.put("/api/vault/items/{item_id}")
    async def update_vault_item(item_id: str, request: Request, body: dict[str, Any] = Body(...)):
        _require_vault_admin(request)
        try:
            item = vault_service.update_item(item_id, body)
        except VaultValidationError as exc:
            raise HTTPException(400, str(exc)) from exc
        except VaultError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"item": item}

    @app.delete("/api/vault/items/{item_id}")
    async def delete_vault_item(item_id: str, request: Request):
        _require_vault_admin(request)
        if not vault_service.delete_item(item_id):
            raise HTTPException(404, "凭证不存在")
        return {"ok": True}

    @app.get("/api/vault/audit")
    async def list_vault_audit(request: Request, limit: int = Query(default=200, ge=1, le=1000)):
        _require_vault_admin(request)
        return {"audit": vault_service.list_audit(limit=limit)}

    @app.get("/api/vault/available")
    async def vault_available(request: Request):
        token = _request_run_token(request)
        try:
            items = vault_service.available_for_run(token)
        except VaultAuthError as exc:
            raise HTTPException(403, str(exc)) from exc
        return {"items": items}

    @app.post("/api/vault/http-call")
    async def vault_http_call(request: Request, body: dict[str, Any] = Body(...)):
        token = _request_run_token(request)
        if not isinstance(body, dict):
            raise HTTPException(400, "请求体必须是 JSON 对象")
        allowed_fields = {"alias", "operation", "query", "body"}
        if set(body.keys()) - allowed_fields:
            raise HTTPException(400, "请求包含未授权字段（禁止自定义 URL/header/method）")
        try:
            result = await vault_service.run_http_call(
                token,
                str(body.get("alias") or ""),
                str(body.get("operation") or ""),
                query=body.get("query"),
                body=body.get("body"),
            )
        except VaultAuthError as exc:
            raise HTTPException(403, str(exc)) from exc
        except VaultValidationError as exc:
            raise HTTPException(400, str(exc)) from exc
        except VaultError as exc:
            raise HTTPException(502, str(exc)) from exc
        return result

    # ── Export / Import ──────────────────────────────────────────────────────

    @app.get("/api/groups/{group_id}/export")
    async def export_group(group_id: str, request: Request, format: str = Query(default="md", pattern="^(md|json|html)$")):
        _require_group_access(request, group_id)
        bundle = store.export_group_bundle(group_id)
        if not bundle:
            raise HTTPException(404, "群聊不存在")
        if not is_local_request(request):
            bundle = dict(bundle)
            bundle["group"] = _remote_safe_group(bundle.get("group") or {})
            bundle["members"] = [
                _remote_safe_member(m) for m in bundle.get("members", [])
            ]
            # Runs are not part of remote image viewing; omit prompts/diagnostics entirely.
            bundle["runs"] = []
        safe_name = bundle["group"]["id"]
        if format == "json":
            return PlainTextResponse(
                export_json(bundle),
                media_type="application/json; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{safe_name}.json"'},
            )
        if format == "html":
            return HTMLResponse(
                export_html(bundle),
                headers={"Content-Disposition": f'attachment; filename="{safe_name}.html"'},
            )
        return PlainTextResponse(
            export_markdown(bundle),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{safe_name}.md"'},
        )

    @app.post("/api/groups/import")
    async def import_group(body: dict[str, Any]):
        if not isinstance(body, dict) or "group" not in body:
            raise HTTPException(400, "无效的群备份 JSON 格式（缺少 group 字段）")
        group = store.import_group_bundle(body)
        await bus.publish("group_created", group.model_dump())
        return group.model_dump()

    # ── SSE Stream ───────────────────────────────────────────────────────────

    @app.get("/api/events")
    async def sse_events(request: Request, group_id: str | None = None):
        remote = not is_local_request(request)
        cookie_token = request.cookies.get(COOKIE_NAME) if remote else None
        if remote:
            sess = request.app.state.remote_auth.resolve(cookie_token)
            if sess is None:
                raise HTTPException(404, "群聊不存在")
            if group_id is not None and group_id not in sess.group_ids:
                raise HTTPException(404, "群聊不存在")

        async def gen():
            yield "event: connected\ndata: {}\n\n"
            it = bus.subscribe(group_id=group_id)
            pending = asyncio.create_task(it.__anext__())
            try:
                while True:
                    done, _ = await asyncio.wait({pending}, timeout=SSE_HEARTBEAT_SEC)
                    if not done:
                        if await request.is_disconnected():
                            break
                        if remote:
                            # Idle heartbeat revalidation: logout/expiry closes even quiet streams.
                            live = request.app.state.remote_auth.resolve(cookie_token)
                            if live is None:
                                break
                            if group_id is not None and group_id not in live.group_ids:
                                break
                            yield ": heartbeat\n\n"
                        continue
                    try:
                        evt = pending.result()
                    except StopAsyncIteration:
                        break
                    pending = asyncio.create_task(it.__anext__())
                    if await request.is_disconnected():
                        break
                    if remote:
                        # Also revalidate on every event (in case heartbeat raced an event).
                        live = request.app.state.remote_auth.resolve(cookie_token)
                        if live is None:
                            break
                        if group_id is not None:
                            if group_id not in live.group_ids:
                                break
                            live_groups = {group_id}
                        else:
                            live_groups = set(live.group_ids)
                        if evt.group_id not in live_groups:
                            continue
                        if evt.event not in {
                            "message", "message_updated", "message_deleted",
                            "file_added", "file_deleted", "group_updated", "member_updated",
                        }:
                            # Remote SSE only receives read-view data events, never run/session internals.
                            continue
                        if evt.event == "group_updated":
                            safe_data = _remote_safe_group(evt.data)
                        elif evt.event == "member_updated":
                            safe_data = _remote_safe_member(evt.data)
                        else:
                            safe_data = _sanitize_remote_payload(evt.data)
                        yield BusEvent(evt.event, safe_data, evt.group_id).to_sse()
                        continue
                    yield evt.to_sse()
            finally:
                if not pending.done():
                    pending.cancel()
                    try:
                        await pending
                    except (asyncio.CancelledError, StopAsyncIteration):
                        pass
                await it.aclose()

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ── Static Web UI & AI-tan Avatars ───────────────────────────────────────

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        icon_path = cfg.web_dir / "avatars" / "app_icon.ico"
        if not icon_path.is_file():
            raise HTTPException(404, "图标不存在")
        return FileResponse(str(icon_path), media_type="image/x-icon", headers={"Cache-Control": "no-cache"})

    class WebStaticFiles(StaticFiles):
        async def get_response(self, path, scope):
            response = await super().get_response(path, scope)
            response.headers["Cache-Control"] = "no-cache"
            return response

    if cfg.web_dir.is_dir():
        avatars_dir = cfg.web_dir / "avatars"
        avatars_dir.mkdir(parents=True, exist_ok=True)
        app.mount("/avatars", WebStaticFiles(directory=str(avatars_dir)), name="avatars")
        app.mount("/", WebStaticFiles(directory=str(cfg.web_dir), html=True), name="web")

    return app
