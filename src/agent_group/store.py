"""SQLite (WAL + FTS5) persistence layer for agent-group."""

from __future__ import annotations

import json

from .prompt_meta import PromptMeta, STAGES
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Iterator

from .models import (
    AdminMode,
    Attachment,
    ContextMode,
    GoalStatus,
    Group,
    GroupCreate,
    GroupMemberOverrideUpdate,
    GroupUpdate,
    Member,
    MemberCloneRequest,
    MemberCreate,
    MemberUpdate,
    MemberView,
    Message,
    OwnerProfile,
    OwnerProfileUpdate,
    RunRecord,
    RunStatus,
    WorkerSession,
)

_UNSET: Any = object()
_VALID_GOAL_STATUSES = frozenset({"idle", "running", "waiting_user", "paused", "done"})

_MEMBER_ID_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_RESERVED_MEMBER_IDS = frozenset({"all", "system", "user", "所有人"})


class DuplicateMemberError(ValueError):
    """Raised when attempting to create or clone a member with an existing ID."""


def validate_member_id(member_id: str) -> str:
    """Validate member ID format and reject reserved identifiers."""
    raw = str(member_id or "").strip()
    if not raw:
        raise ValueError("成员 ID 不能为空")
    if raw in _RESERVED_MEMBER_IDS or raw.lower() in _RESERVED_MEMBER_IDS:
        raise ValueError(f"成员 ID '{raw}' 为系统保留字")
    if not _MEMBER_ID_RE.match(raw):
        raise ValueError("成员 ID 仅支持 1-32 位小写字母、数字、下划线或短横线")
    return raw


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _is_path_within(path_str: str | None, root: Path) -> bool:
    if not path_str or not str(path_str).strip():
        return False
    try:
        p = Path(path_str)
        if not p.is_absolute():
            return False
        resolved = p.resolve()
        root_resolved = root.resolve()
        return resolved != root_resolved and resolved.is_relative_to(root_resolved)
    except (OSError, ValueError):
        return False


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _is_safe_imported_avatar_url(url: Any) -> str | None:
    """Allow only built-in /avatars/<name> or safe local /api/avatars/<name> URLs on import."""
    if not isinstance(url, str):
        return None
    s = url.strip()
    if not s or "\x00" in s or "\\" in s or ".." in s:
        return None
    base = s.split("?", 1)[0]
    for prefix in ("/avatars/", "/api/avatars/"):
        if base.startswith(prefix):
            rest = base[len(prefix):]
            if rest and "/" not in rest and not rest.startswith("."):
                return s
    return None


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS kv_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS groups (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    announcement TEXT NOT NULL DEFAULT '',
    workspace_path TEXT,
    read_only INTEGER NOT NULL DEFAULT 1,
    trigger_mode TEXT NOT NULL DEFAULT 'smart',
    access_mode TEXT NOT NULL DEFAULT 'readonly',
    max_relay_hops INTEGER NOT NULL DEFAULT 6,
    relay_hop_offset INTEGER NOT NULL DEFAULT 0,
    plan_mode INTEGER NOT NULL DEFAULT 0,
    stall_minutes INTEGER NOT NULL DEFAULT 0,
    auto_extend_limit INTEGER NOT NULL DEFAULT 0,
    relay_extensions INTEGER NOT NULL DEFAULT 0,
    goal_extensions INTEGER NOT NULL DEFAULT 0,
    paused INTEGER NOT NULL DEFAULT 0,
    paused_trigger_msg_id INTEGER,
    rp_mode TEXT NOT NULL DEFAULT 'light',
    summary TEXT NOT NULL DEFAULT '',
    avatar_url TEXT,
    admin_member_id TEXT,
    admin_mode TEXT NOT NULL DEFAULT 'proactive',
    active_goal TEXT,
    goal_status TEXT NOT NULL DEFAULT 'idle',
    goal_round INTEGER NOT NULL DEFAULT 0,
    summary_upto_msg_id INTEGER NOT NULL DEFAULT 0,
    goal_max_rounds INTEGER NOT NULL DEFAULT 120,
    goal_summary TEXT NOT NULL DEFAULT '',
    goal_epoch INTEGER NOT NULL DEFAULT 0,
    goal_nudge_count INTEGER NOT NULL DEFAULT 0,
    pending_action_json TEXT,
    admin_converged INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduled_tasks (
    id TEXT PRIMARY KEY, group_id TEXT NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    member_id TEXT NOT NULL, prompt TEXT NOT NULL, cadence TEXT NOT NULL,
    start_local TEXT NOT NULL, due INTEGER, enabled INTEGER NOT NULL DEFAULT 1,
    scope TEXT NOT NULL, last_status TEXT NOT NULL DEFAULT '', last_at INTEGER,
    last_msg INTEGER, revision INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_schedule_due ON scheduled_tasks(enabled, due);
CREATE INDEX IF NOT EXISTS idx_schedule_group ON scheduled_tasks(group_id);

CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY REFERENCES groups(id) ON DELETE CASCADE,
    root TEXT NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    title TEXT NOT NULL, pinned INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0, stage INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_conversations_root ON conversations(root);

CREATE TABLE IF NOT EXISTS members (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    group_title TEXT NOT NULL DEFAULT '群友',
    adapter_type TEXT NOT NULL DEFAULT 'cli_worker',
    harness TEXT NOT NULL,
    color TEXT NOT NULL DEFAULT '#4f8cff',
    avatar_text TEXT NOT NULL DEFAULT 'AI',
    avatar_url TEXT,
    role_prompt TEXT NOT NULL DEFAULT '',
    model TEXT,
    api_base TEXT,
    api_key_env TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    timeout_sec INTEGER NOT NULL DEFAULT 28800
);

CREATE TABLE IF NOT EXISTS group_members (
    group_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    model_override TEXT,
    role_override TEXT,
    title_override TEXT,
    enabled_override INTEGER,
    joined_at TEXT NOT NULL,
    PRIMARY KEY (group_id, member_id),
    FOREIGN KEY (group_id) REFERENCES groups(id) ON DELETE CASCADE,
    FOREIGN KEY (member_id) REFERENCES members(id) ON DELETE CASCADE
);

-- Missing row means legacy group. A NULL member means deliberate dismissal.
CREATE TABLE IF NOT EXISTS thread_admin_defaults (
    root TEXT PRIMARY KEY REFERENCES groups(id) ON DELETE CASCADE,
    member_id TEXT REFERENCES members(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    sender_type TEXT NOT NULL,
    msg_type TEXT NOT NULL DEFAULT 'chat',
    content TEXT NOT NULL,
    mentions_json TEXT NOT NULL DEFAULT '[]',
    reply_to_id INTEGER,
    pinned INTEGER NOT NULL DEFAULT 0,
    edited_at TEXT,
    deleted INTEGER NOT NULL DEFAULT 0,
    chain_id TEXT NOT NULL,
    hop INTEGER NOT NULL DEFAULT 0,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (group_id) REFERENCES groups(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_messages_group_id ON messages(group_id, id);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    content,
    sender_id,
    group_id UNINDEXED,
    content='messages',
    content_rowid='id',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content, sender_id, group_id)
    VALUES (new.id, new.content, new.sender_id, new.group_id);
END;

CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content, sender_id, group_id)
    VALUES ('delete', old.id, old.content, old.sender_id, old.group_id);
END;

CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content, sender_id, group_id)
    VALUES ('delete', old.id, old.content, old.sender_id, old.group_id);
    INSERT INTO messages_fts(rowid, content, sender_id, group_id)
    VALUES (new.id, new.content, new.sender_id, new.group_id);
END;

CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL,
    message_id INTEGER,
    source_type TEXT NOT NULL DEFAULT 'upload',
    sha256 TEXT NOT NULL DEFAULT '',
    original_name TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    storage_path TEXT NOT NULL,
    thumb_path TEXT,
    parse_status TEXT NOT NULL DEFAULT 'ok',
    parser_used TEXT NOT NULL DEFAULT '',
    extracted_text TEXT NOT NULL DEFAULT '',
    extracted_meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (group_id) REFERENCES groups(id) ON DELETE CASCADE,
    FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_attachments_group ON attachments(group_id, created_at);
CREATE INDEX IF NOT EXISTS idx_attachments_msg ON attachments(message_id);
CREATE INDEX IF NOT EXISTS idx_attachments_sha ON attachments(sha256);

CREATE TABLE IF NOT EXISTS worker_sessions (
    group_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    native_session_id TEXT,
    last_seen_msg_id INTEGER NOT NULL DEFAULT 0,
    context_mode TEXT NOT NULL DEFAULT 'window',
    header_hash TEXT,
    ws_tree_hash TEXT,
    session_epoch INTEGER NOT NULL DEFAULT 0,
    harness TEXT,
    last_model TEXT,
    workspace_path TEXT,
    turn_count INTEGER NOT NULL DEFAULT 0,
    last_input_tokens INTEGER NOT NULL DEFAULT 0,
    total_input_tokens INTEGER NOT NULL DEFAULT 0,
    total_output_tokens INTEGER NOT NULL DEFAULT 0,
    last_reset_at TEXT,
    last_reset_reason TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (group_id, member_id),
    FOREIGN KEY (group_id) REFERENCES groups(id) ON DELETE CASCADE,
    FOREIGN KEY (member_id) REFERENCES members(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    trigger_msg_id INTEGER,
    chain_id TEXT NOT NULL,
    hop INTEGER NOT NULL DEFAULT 0,
    model_used TEXT,
    status TEXT NOT NULL DEFAULT 'queued',
    prompt_meta_json TEXT,
    prompt_text TEXT NOT NULL DEFAULT '',
    stdout_text TEXT NOT NULL DEFAULT '',
    stderr_text TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_read_tokens INTEGER,
    duration_ms INTEGER,
    error_summary TEXT,
    retry_of_run_id TEXT,
    admin_review_hint TEXT,
    roundtable_hint TEXT,
    pid INTEGER,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    FOREIGN KEY (group_id) REFERENCES groups(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_runs_group ON runs(group_id, created_at DESC);

CREATE TABLE IF NOT EXISTS vault_items (
    id TEXT PRIMARY KEY,
    alias TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    scope_json TEXT NOT NULL DEFAULT '{}',
    meta_json TEXT NOT NULL DEFAULT '{}',
    secret_cipher TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vault_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    item_id TEXT,
    item_alias TEXT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    result TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_vault_audit_ts ON vault_audit(id DESC);
"""


class GroupStore:
    """Thread-safe SQLite store supporting WAL mode and FTS5 search."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        legacy_members = not self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='group_members'"
        ).fetchone()
        self._conn.executescript(SCHEMA_SQL)
        self._migrate_schema(legacy_members)
        self._repair_thread_names()
        self._conn.commit()
        self._redactor = None

    def set_redactor(self, redactor: Any) -> None:
        """Install a callable(obj) -> obj redactor applied before persisting text/metadata."""
        self._redactor = redactor

    def _redact_text(self, value: Any) -> Any:
        if self._redactor is None or not isinstance(value, str):
            return value
        try:
            return self._redactor(value)
        except Exception:
            # Fail closed: replace text rather than persisting raw content.
            return "[REDACTED]"

    def _redact_obj(self, value: Any) -> Any:
        if self._redactor is None:
            return value
        try:
            return self._redactor(value)
        except Exception:
            from .vault import fail_closed_redact
            return fail_closed_redact(value)

    def _migrate_schema(self, legacy_members: bool = False) -> None:
        """Safely add columns introduced in newer schema versions and backfill FTS if needed."""
        migrations: dict[str, list[tuple[str, str]]] = {
            "groups": [
                ("rp_mode", "TEXT NOT NULL DEFAULT 'light'"),
                ("paused_trigger_msg_id", "INTEGER"),
                ("trigger_mode", "TEXT NOT NULL DEFAULT 'smart'"),
                ("access_mode", "TEXT NOT NULL DEFAULT 'readonly'"),
                ("avatar_url", "TEXT"),
                ("admin_member_id", "TEXT"),
                ("admin_mode", "TEXT NOT NULL DEFAULT 'proactive'"),
                ("active_goal", "TEXT"),
                ("goal_status", "TEXT NOT NULL DEFAULT 'idle'"),
                ("goal_round", "INTEGER NOT NULL DEFAULT 0"),
                ("summary_upto_msg_id", "INTEGER NOT NULL DEFAULT 0"),
                ("goal_max_rounds", "INTEGER NOT NULL DEFAULT 120"),
                ("goal_summary", "TEXT NOT NULL DEFAULT ''"),
                ("goal_epoch", "INTEGER NOT NULL DEFAULT 0"),
                ("goal_nudge_count", "INTEGER NOT NULL DEFAULT 0"),
                ("pending_action_json", "TEXT"),
                ("admin_converged", "INTEGER NOT NULL DEFAULT 0"),
                ("plan_mode", "INTEGER NOT NULL DEFAULT 0"),
                ("stall_minutes", "INTEGER NOT NULL DEFAULT 0"),
                ("auto_extend_limit", "INTEGER NOT NULL DEFAULT 0"),
                ("relay_extensions", "INTEGER NOT NULL DEFAULT 0"),
                ("goal_extensions", "INTEGER NOT NULL DEFAULT 0"),
            ],
            "members": [
                ("group_title", "TEXT NOT NULL DEFAULT '群友'"),
                ("avatar_url", "TEXT"),
                ("api_base", "TEXT"),
                ("api_key_env", "TEXT"),
            ],
            "group_members": [
                ("title_override", "TEXT"),
            ],
            "worker_sessions": [
                ("header_hash", "TEXT"),
                ("ws_tree_hash", "TEXT"),
                ("session_epoch", "INTEGER NOT NULL DEFAULT 0"),
                ("harness", "TEXT"),
                ("last_model", "TEXT"),
                ("workspace_path", "TEXT"),
                ("turn_count", "INTEGER NOT NULL DEFAULT 0"),
                ("last_input_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("total_input_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("total_output_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("last_reset_at", "TEXT"),
                ("last_reset_reason", "TEXT"),
            ],
            "runs": [
                ("prompt_meta_json", "TEXT"),
                ("cache_read_tokens", "INTEGER"),
                ("admin_review_hint", "TEXT"),
                ("roundtable_hint", "TEXT"),
            ],
        }
        for table, cols in migrations.items():
            existing = {
                str(r["name"])
                for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for col_name, col_def in cols:
                if col_name not in existing:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")

        # One-shot migration (user_version 1): legacy 180s default -> 8h. Runs only once,
        # so a member later hand-set back to 180s is not overwritten on restart.
        user_version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
        if user_version < 1:
            self._conn.execute("UPDATE members SET timeout_sec = 28800 WHERE timeout_sec = 180")
            self._conn.execute("PRAGMA user_version = 1")

        # An empty roster is intentional once group_members exists.
        empty_groups = self._conn.execute(
            """
            SELECT g.id FROM groups g
            WHERE NOT EXISTS (
                SELECT 1 FROM group_members gm WHERE gm.group_id = g.id
            ) AND NOT EXISTS (SELECT 1 FROM conversations c WHERE c.id=g.id AND c.root<>g.id)
            """
        ).fetchall()
        if legacy_members and empty_groups:
            all_member_ids = [r["id"] for r in self._conn.execute("SELECT id FROM members").fetchall()]
            if all_member_ids:
                now = utc_now()
                for g_row in empty_groups:
                    for mid in all_member_ids:
                        self._conn.execute(
                            "INSERT OR IGNORE INTO group_members (group_id, member_id, joined_at) VALUES (?, ?, ?)",
                            (g_row["id"], mid, now),
                        )

        # Rebuild FTS5 index if messages already exist in a migrated DB whose FTS index is empty.
        try:
            msg_count = self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            if msg_count > 0:
                doc_count = self._conn.execute("SELECT COUNT(*) FROM messages_fts_docsize").fetchone()[0]
                if doc_count == 0:
                    self._conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
        except sqlite3.OperationalError:
            pass

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # ── Runtime settings (kv_settings) ───────────────────────────────────────

    def get_setting(self, key: str) -> Any | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM kv_settings WHERE key = ?",
                (f"setting:{key}",),
            ).fetchone()
        if not row:
            return None
        return _json_loads(row["value"], None)

    def set_setting(self, key: str, value: Any) -> None:
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO kv_settings (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (f"setting:{key}", _json_dumps(value)),
            )

    # ── Owner Profile (kv_settings) ──────────────────────────────────────────

    def get_owner_profile(self) -> OwnerProfile:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM kv_settings WHERE key = ?",
                ("owner_profile",),
            ).fetchone()
            if not row:
                return OwnerProfile()
            data = _json_loads(row["value"], {})
            if not isinstance(data, dict):
                return OwnerProfile()
            return OwnerProfile(
                display_name=str(data.get("display_name") or "群主").strip() or "群主",
                avatar_text=str(data.get("avatar_text") or "主").strip()[:4] or "主",
                color=str(data.get("color") or "#0099ff").strip() or "#0099ff",
                avatar_url=(str(data["avatar_url"]).strip() or None) if isinstance(data.get("avatar_url"), str) else None,
            )

    def update_owner_profile(self, patch: OwnerProfileUpdate) -> OwnerProfile:
        existing = self.get_owner_profile()
        fields = patch.model_dump(exclude_unset=True)
        display_name = existing.display_name
        if "display_name" in fields and fields["display_name"] is not None:
            display_name = str(fields["display_name"]).strip() or "群主"
        avatar_text = existing.avatar_text
        if "avatar_text" in fields and fields["avatar_text"] is not None:
            avatar_text = str(fields["avatar_text"]).strip()[:4] or "主"
        color = existing.color
        if "color" in fields and fields["color"] is not None:
            color = str(fields["color"]).strip() or "#0099ff"
        avatar_url = existing.avatar_url
        if "avatar_url" in fields:
            raw_url = fields["avatar_url"]
            avatar_url = (raw_url.strip() or None) if isinstance(raw_url, str) else None

        updated = OwnerProfile(
            display_name=display_name,
            avatar_text=avatar_text,
            color=color,
            avatar_url=avatar_url,
        )
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO kv_settings (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                ("owner_profile", _json_dumps(updated.model_dump())),
            )
        return updated

    # ── Members ──────────────────────────────────────────────────────────────

    def seed_members(self, defaults: list[dict[str, Any]]) -> None:
        with self._tx() as conn:
            for item in defaults:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO members
                        (id, display_name, group_title, adapter_type, harness, color, avatar_text,
                         avatar_url, role_prompt, model, api_base, api_key_env, enabled, timeout_sec)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["id"],
                        item.get("display_name", item["id"]),
                        item.get("group_title", "群友"),
                        item.get("adapter_type", "cli_worker"),
                        item.get("harness", item["id"]),
                        item.get("color", "#4f8cff"),
                        item.get("avatar_text", item["id"][:2].upper()),
                        item.get("avatar_url"),
                        item.get("role_prompt", ""),
                        item.get("model"),
                        item.get("api_base"),
                        item.get("api_key_env"),
                        1 if item.get("enabled", True) else 0,
                        int(item.get("timeout_sec", 28800)),
                    ),
                )

    def _row_to_member(self, row: sqlite3.Row) -> Member:
        return Member(
            id=row["id"],
            display_name=row["display_name"],
            group_title=row["group_title"] or "群友",
            adapter_type=row["adapter_type"],
            harness=row["harness"],
            color=row["color"],
            avatar_text=row["avatar_text"],
            avatar_url=row["avatar_url"],
            role_prompt=row["role_prompt"],
            model=row["model"],
            api_base=row["api_base"],
            api_key_env=row["api_key_env"],
            enabled=bool(row["enabled"]),
            timeout_sec=int(row["timeout_sec"]),
        )

    def list_members(self) -> list[Member]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM members ORDER BY id").fetchall()
            return [self._row_to_member(r) for r in rows]

    def get_member(self, member_id: str) -> Member | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM members WHERE id = ?", (member_id,)).fetchone()
            return self._row_to_member(row) if row else None

    def upsert_member(self, member: Member) -> Member:
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO members
                    (id, display_name, group_title, adapter_type, harness, color, avatar_text,
                     avatar_url, role_prompt, model, api_base, api_key_env, enabled, timeout_sec)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    display_name=excluded.display_name,
                    group_title=excluded.group_title,
                    adapter_type=excluded.adapter_type,
                    harness=excluded.harness,
                    color=excluded.color,
                    avatar_text=excluded.avatar_text,
                    avatar_url=excluded.avatar_url,
                    role_prompt=excluded.role_prompt,
                    model=excluded.model,
                    api_base=excluded.api_base,
                    api_key_env=excluded.api_key_env,
                    enabled=excluded.enabled,
                    timeout_sec=excluded.timeout_sec
                """,
                (
                    member.id,
                    member.display_name,
                    member.group_title,
                    member.adapter_type,
                    member.harness,
                    member.color,
                    member.avatar_text,
                    member.avatar_url,
                    member.role_prompt,
                    member.model,
                    member.api_base,
                    member.api_key_env,
                    1 if member.enabled else 0,
                    member.timeout_sec,
                ),
            )
        return member

    def create_member(self, payload: MemberCreate) -> Member:
        mid = validate_member_id(payload.id)
        if self.get_member(mid) is not None:
            raise DuplicateMemberError(f"成员 ID '{mid}' 已存在")
        member = Member(
            id=mid,
            display_name=payload.display_name.strip(),
            group_title=(payload.group_title or "群友").strip() or "群友",
            adapter_type=payload.adapter_type,
            harness=payload.harness,
            color=(payload.color or "#4f8cff").strip() or "#4f8cff",
            avatar_text=(payload.avatar_text or mid[:2].upper()).strip()[:4] or mid[:2].upper(),
            avatar_url=(payload.avatar_url.strip() or None) if isinstance(payload.avatar_url, str) else None,
            role_prompt=payload.role_prompt or "",
            model=(payload.model.strip() or None) if isinstance(payload.model, str) else None,
            api_base=(payload.api_base.strip() or None) if isinstance(payload.api_base, str) else None,
            api_key_env=(payload.api_key_env.strip() or None) if isinstance(payload.api_key_env, str) else None,
            enabled=bool(payload.enabled),
            timeout_sec=int(payload.timeout_sec),
        )
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO members
                    (id, display_name, group_title, adapter_type, harness, color, avatar_text,
                     avatar_url, role_prompt, model, api_base, api_key_env, enabled, timeout_sec)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    member.id,
                    member.display_name,
                    member.group_title,
                    member.adapter_type,
                    member.harness,
                    member.color,
                    member.avatar_text,
                    member.avatar_url,
                    member.role_prompt,
                    member.model,
                    member.api_base,
                    member.api_key_env,
                    1 if member.enabled else 0,
                    member.timeout_sec,
                ),
            )
        return member

    def clone_member(self, source_id: str, req: MemberCloneRequest) -> Member:
        new_id = validate_member_id(req.new_id)
        src = self.get_member(source_id)
        if not src:
            raise KeyError(f"源成员 '{source_id}' 不存在")
        if self.get_member(new_id) is not None:
            raise DuplicateMemberError(f"成员 ID '{new_id}' 已存在")
        display_name = req.display_name.strip() if (req.display_name and req.display_name.strip()) else f"{src.display_name} (克隆)"
        group_title = (req.group_title.strip() or "群友") if req.group_title is not None else src.group_title
        model = (req.model.strip() or None) if req.model is not None else src.model
        role_prompt = req.role_prompt if req.role_prompt is not None else src.role_prompt
        cloned = Member(
            id=new_id,
            display_name=display_name,
            group_title=group_title,
            adapter_type=src.adapter_type,
            harness=src.harness,
            color=src.color,
            avatar_text=new_id[:2].upper(),
            avatar_url=src.avatar_url,
            role_prompt=role_prompt,
            model=model,
            api_base=src.api_base,
            api_key_env=src.api_key_env,
            enabled=src.enabled,
            timeout_sec=src.timeout_sec,
        )
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO members
                    (id, display_name, group_title, adapter_type, harness, color, avatar_text,
                     avatar_url, role_prompt, model, api_base, api_key_env, enabled, timeout_sec)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cloned.id,
                    cloned.display_name,
                    cloned.group_title,
                    cloned.adapter_type,
                    cloned.harness,
                    cloned.color,
                    cloned.avatar_text,
                    cloned.avatar_url,
                    cloned.role_prompt,
                    cloned.model,
                    cloned.api_base,
                    cloned.api_key_env,
                    1 if cloned.enabled else 0,
                    cloned.timeout_sec,
                ),
            )
        return cloned

    def delete_member(self, member_id: str) -> bool:
        with self._tx() as conn:
            conn.execute(
                "UPDATE groups SET admin_member_id = NULL, updated_at = ? WHERE admin_member_id = ?",
                (utc_now(), member_id),
            )
            cur = conn.execute("DELETE FROM members WHERE id = ?", (member_id,))
            return cur.rowcount > 0

    def list_group_ids_with_admin(self, member_id: str) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM groups WHERE admin_member_id = ?",
                (member_id,),
            ).fetchall()
            return [str(r["id"]) for r in rows]

    def update_member(self, member_id: str, patch: MemberUpdate) -> Member | None:
        existing = self.get_member(member_id)
        if not existing:
            return None
        display_name = patch.display_name if patch.display_name is not None else existing.display_name
        group_title = patch.group_title if patch.group_title is not None else existing.group_title
        adapter_type = patch.adapter_type if patch.adapter_type is not None else existing.adapter_type
        harness = patch.harness.strip() if (patch.harness is not None and patch.harness.strip()) else existing.harness
        color = patch.color.strip() if (patch.color is not None and patch.color.strip()) else existing.color
        avatar_text = patch.avatar_text.strip()[:4] if (patch.avatar_text is not None and patch.avatar_text.strip()) else existing.avatar_text
        avatar_url = patch.avatar_url if patch.avatar_url is not None else existing.avatar_url
        role_prompt = patch.role_prompt if patch.role_prompt is not None else existing.role_prompt
        if patch.clear_model:
            model = None
        elif patch.model is not None:
            model = patch.model.strip() or None
        else:
            model = existing.model
        if patch.clear_api_base:
            api_base = None
        elif patch.api_base is not None:
            api_base = patch.api_base.strip() or None
        else:
            api_base = existing.api_base
        if patch.clear_api_key_env:
            api_key_env = None
        elif patch.api_key_env is not None:
            api_key_env = patch.api_key_env.strip() or None
        else:
            api_key_env = existing.api_key_env
        enabled = patch.enabled if patch.enabled is not None else existing.enabled
        timeout_sec = patch.timeout_sec if patch.timeout_sec is not None else existing.timeout_sec

        with self._tx() as conn:
            conn.execute(
                """
                UPDATE members
                SET display_name=?, group_title=?, adapter_type=?, harness=?, color=?, avatar_text=?,
                    avatar_url=?, role_prompt=?, model=?, api_base=?, api_key_env=?, enabled=?, timeout_sec=?
                WHERE id=?
                """,
                (
                    display_name,
                    group_title,
                    adapter_type,
                    harness,
                    color,
                    avatar_text,
                    avatar_url,
                    role_prompt,
                    model,
                    api_base,
                    api_key_env,
                    1 if enabled else 0,
                    timeout_sec,
                    member_id,
                ),
            )
        return self.get_member(member_id)

    # ── Groups ───────────────────────────────────────────────────────────────

    def _row_to_group(self, row: sqlite3.Row) -> Group:
        raw_trigger = row["trigger_mode"]
        trigger_mode = raw_trigger if raw_trigger in ("smart", "mention", "all") else "smart"
        raw_access = row["access_mode"]
        access_mode = raw_access if raw_access in ("readonly", "workspace_write", "full_access") else "readonly"
        raw_admin_mode = row["admin_mode"]
        admin_mode: AdminMode = raw_admin_mode if raw_admin_mode in ("proactive", "light") else "proactive"
        raw_goal_status = row["goal_status"]
        goal_status: GoalStatus = raw_goal_status if raw_goal_status in _VALID_GOAL_STATUSES else "idle"
        return Group(
            id=row["id"],
            name=row["name"],
            announcement=row["announcement"] or "",
            workspace_path=row["workspace_path"],
            read_only=bool(row["read_only"]),
            trigger_mode=trigger_mode,
            access_mode=access_mode,
            max_relay_hops=int(row["max_relay_hops"]),
            relay_hop_offset=int(row["relay_hop_offset"]),
            plan_mode=bool(row["plan_mode"]),
            stall_minutes=int(row["stall_minutes"]),
            auto_extend_limit=int(row["auto_extend_limit"]),
            relay_extensions=int(row["relay_extensions"]),
            goal_extensions=int(row["goal_extensions"]),
            paused=bool(row["paused"]),
            paused_trigger_msg_id=(
                int(row["paused_trigger_msg_id"])
                if "paused_trigger_msg_id" in row.keys() and row["paused_trigger_msg_id"] is not None
                else None
            ),
            relay_hop=self._compute_relay_hop(row["id"]),
            rp_mode=row["rp_mode"] or "light",
            summary_upto_msg_id=int(row["summary_upto_msg_id"]),
            summary=row["summary"] or "",
            avatar_url=row["avatar_url"],
            admin_member_id=row["admin_member_id"],
            admin_mode=admin_mode,
            active_goal=row["active_goal"],
            goal_status=goal_status,
            goal_round=int(row["goal_round"] or 0),
            goal_max_rounds=max(1, int(row["goal_max_rounds"] or 120)),
            goal_summary=row["goal_summary"] or "",
            goal_epoch=int(row["goal_epoch"] or 0) if "goal_epoch" in row.keys() else 0,
            goal_nudge_count=int(row["goal_nudge_count"] or 0) if "goal_nudge_count" in row.keys() else 0,
            pending_action_json=row["pending_action_json"] if "pending_action_json" in row.keys() else None,
            admin_converged=bool(row["admin_converged"]) if "admin_converged" in row.keys() else False,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def create_group(self, payload: GroupCreate, *, group_id: str | None = None) -> Group:
        gid = group_id or f"grp-{uuid.uuid4().hex[:8]}"
        now = utc_now()
        read_only_val = 1 if payload.access_mode == "readonly" else 0
        avatar_url = (payload.avatar_url.strip() or None) if isinstance(payload.avatar_url, str) else None
        admin_member_id = (
            payload.admin_member_id.strip() or None
            if isinstance(payload.admin_member_id, str)
            else None
        )
        admin_mode: AdminMode = payload.admin_mode if payload.admin_mode in ("proactive", "light") else "proactive"
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO groups
                    (id, name, announcement, workspace_path, read_only, trigger_mode, access_mode,
                     max_relay_hops, relay_hop_offset, paused, rp_mode, summary,
                     goal_max_rounds, avatar_url, admin_member_id, admin_mode, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, '', 120, ?, ?, ?, ?, ?)
                """,
                (
                    gid,
                    payload.name.strip(),
                    payload.announcement.strip(),
                    payload.workspace_path,
                    read_only_val,
                    payload.trigger_mode,
                    payload.access_mode,
                    payload.max_relay_hops,
                    payload.rp_mode,
                    avatar_url,
                    admin_member_id,
                    admin_mode,
                    now,
                    now,
                ),
            )
            member_ids = payload.member_ids
            if member_ids is None:
                member_ids = [r["id"] for r in conn.execute("SELECT id FROM members").fetchall()]
            for mid in member_ids:
                conn.execute(
                    "INSERT OR IGNORE INTO group_members (group_id, member_id, joined_at) VALUES (?, ?, ?)",
                    (gid, mid, now),
                )
        return self.get_group(gid)  # type: ignore[return-value]

    def ensure_default_group(self) -> Group:
        groups = self.list_groups()
        if groups:
            return groups[0]
        return self.create_group(
            GroupCreate(
                name="跨 Harness 讨论群",
                announcement="欢迎！使用 @agy / @dsh / @codex / @qoder 或 @all 发起讨论。支持拖入文件、粘贴截图或附加本机路径。",
            ),
            group_id="grp-default",
        )

    def _compute_relay_hop(self, group_id: str) -> int:
        """Max hop reached in the current relay chain (after the last dispatched human message)."""
        row = self._conn.execute(
            """
            SELECT COALESCE(MAX(hop), 0) AS h FROM messages
            WHERE group_id = ? AND deleted = 0 AND msg_type = 'chat' AND id > ?
              AND id > COALESCE((
                SELECT MAX(id) FROM messages
                WHERE group_id = ? AND deleted = 0 AND msg_type = 'chat' AND sender_type = 'human'
                  AND NOT (
                    CASE WHEN json_valid(metadata_json)
                         THEN COALESCE(json_extract(metadata_json, '$.deferred_dispatch'), 0) ELSE 0 END = 1
                    AND CASE WHEN json_valid(metadata_json)
                         THEN json_extract(metadata_json, '$.dispatched_at') ELSE NULL END IS NULL
                  )
              ), 0)
            """,
            (group_id, self.context_floor(group_id), group_id),
        ).fetchone()
        return int(row["h"] or 0) if row else 0

    # A conversation owns its own group_id for every existing execution/ACL path.
    # Only membership and group configuration use the shared parent id.
    _shared = ("name", "announcement", "workspace_path", "read_only", "trigger_mode",
               "access_mode", "max_relay_hops", "rp_mode", "avatar_url", "admin_mode")

    @staticmethod
    def next_schedule(start_local: str, cadence: str, now: int) -> int | None:
        # Preserve wall clock time for recurring schedules across local DST changes.
        start = datetime.fromisoformat(start_local)
        if start.tzinfo or cadence not in ("once", "daily", "weekdays", "weekly"):
            raise ValueError("请使用本机日期时间和有效的重复方式")
        if cadence == "once":
            return int(start.timestamp()) if start.timestamp() > now else None
        today = datetime.fromtimestamp(now).date()
        step = 7 if cadence == "weekly" else 1
        days = max(0, (today - start.date()).days)
        candidate = start + timedelta(days=days // step * step)
        while candidate.timestamp() <= now or (cadence == "weekdays" and candidate.weekday() >= 5):
            candidate += timedelta(days=step)
        return int(candidate.timestamp())

    def schedules(self, gid: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("""SELECT t.*, (SELECT status FROM runs r
                    WHERE r.group_id=t.group_id AND r.trigger_msg_id=t.last_msg
                    AND r.member_id=t.member_id ORDER BY r.created_at DESC LIMIT 1) AS run_status
                FROM scheduled_tasks t WHERE group_id=? ORDER BY enabled DESC, due IS NULL, due""",
                (gid,)).fetchall()
            return [{k:r[k] for k in r.keys() if k != "scope"} for r in rows]

    def change_schedule(self, gid: str, data: dict, now: int, tid: str | None = None) -> str:
        with self._tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute("SELECT * FROM scheduled_tasks WHERE id=? AND group_id=?", (tid,gid)).fetchone()
            if tid and not old:
                raise ValueError("任务不存在")
            if old and data == {"delete": True}:
                conn.execute("DELETE FROM scheduled_tasks WHERE id=?", (tid,))
                return tid
            if old and data == {"enabled": False}:
                conn.execute("UPDATE scheduled_tasks SET enabled=0,revision=revision+1 WHERE id=?", (tid,))
                return tid
            group = self.get_group(gid)
            if not group or self.thread_info(gid)["archived"]:
                raise ValueError("请先恢复该会话")
            scope = _json_dumps([group.workspace_path, group.access_mode])
            if old and data == {"enabled": True}:
                if old["scope"] != scope:
                    raise ValueError("工作区或权限已变更，请编辑任务并确认")
                data = {k:old[k] for k in ("member_id","prompt","cadence","start_local")}
            if set(data) != {"member_id","prompt","cadence","start_local"} or not all(isinstance(v,str) for v in data.values()):
                raise ValueError("请填写完整任务")
            mid = data["member_id"]
            member = self.get_member_view(gid,mid)
            if not member or member.adapter_type != "cli_worker" or not member.effective_enabled or mid.lower() in ("all","user","所有人"):
                raise ValueError("请选择本会话已启用的执行成员")
            prompt = data["prompt"].strip()
            if not 1 <= len(prompt) <= 4000 or self._redact_text(prompt) != prompt:
                raise ValueError("指令需为 1–4000 字，不能包含已登记的密钥")
            try:
                due = self.next_schedule(data["start_local"], data["cadence"], now)
            except (ValueError, OSError, OverflowError):
                raise ValueError("日期时间或重复方式无效") from None
            if due is None:
                raise ValueError("单次任务时间已过，请重新选择")
            task_id = tid or uuid.uuid4().hex
            conn.execute("""INSERT INTO scheduled_tasks(id,group_id,member_id,prompt,cadence,start_local,due,scope)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                member_id=excluded.member_id,prompt=excluded.prompt,cadence=excluded.cadence,
                start_local=excluded.start_local,due=excluded.due,scope=excluded.scope,
                revision=revision+1,enabled=1""",
                (task_id,gid,mid,prompt,data["cadence"],data["start_local"],due,scope))
            return task_id

    def due_schedules(self, now: int) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM scheduled_tasks WHERE enabled=1 AND due<=? ORDER BY due", (now,))]

    def claim_schedule(self, task: dict, now: int, status: str, *, disable: bool = False) -> bool:
        # Commit the next slot before dispatch. A crash cannot replay this occurrence.
        due = self.next_schedule(task["start_local"], task["cadence"], now)
        with self._tx() as conn:
            return bool(conn.execute("""UPDATE scheduled_tasks SET due=?,enabled=?,last_status=?,
                last_at=?, last_msg=NULL, revision=revision+1
                WHERE id=? AND revision=? AND enabled=1 AND due=? AND due<=?""",
                (due,int(not disable and due is not None),status,now,task["id"],
                 task["revision"],task["due"],now)).rowcount)

    def finish_schedule(self, task: dict, status: str, msg_id: int | None):
        with self._tx() as conn:
            conn.execute("UPDATE scheduled_tasks SET last_status=?,last_msg=? WHERE id=? AND revision=?",
                         (status,msg_id,task["id"],task["revision"]+1))

    def schedule_scope_matches(self, task: dict, group: Group) -> bool:
        return task["scope"] == _json_dumps([group.workspace_path, group.access_mode])

    def thread_info(self, gid: str) -> dict:
        with self._lock:
            row = self._conn.execute("SELECT * FROM conversations WHERE id=?", (gid,)).fetchone()
            return {"root": row["root"] if row else gid, "title": row["title"] if row else "默认会话",
                    "pinned": bool(row and row["pinned"]), "archived": bool(row and row["archived"]),
                    "manual": bool(row and row["stage"] == 3)}

    @staticmethod
    def _thread_admin(conn: sqlite3.Connection, root: str) -> str | None:
        """Resolve a new conversation's admin without changing any existing role."""
        saved = conn.execute(
            "SELECT member_id FROM thread_admin_defaults WHERE root=?", (root,)
        ).fetchone()
        if saved is not None:
            candidate = saved["member_id"]
        else:
            parent = conn.execute("SELECT admin_member_id FROM groups WHERE id=?", (root,)).fetchone()
            candidate = parent["admin_member_id"] if parent else None
            if not candidate:
                # Older builds stored appointments on the child only. Infer a
                # default only if active siblings agree, never guess by recency.
                rows = conn.execute(
                    """SELECT DISTINCT g.admin_member_id FROM conversations c
                       JOIN groups g ON g.id=c.id
                       WHERE c.root=? AND c.id<>c.root AND c.archived=0
                         AND g.admin_member_id IS NOT NULL LIMIT 2""", (root,)
                ).fetchall()
                candidate = rows[0][0] if len(rows) == 1 else None
        if not candidate:
            return None
        eligible = conn.execute(
            """SELECT m.id FROM group_members gm JOIN members m ON m.id=gm.member_id
               WHERE gm.group_id=? AND gm.member_id=? AND m.adapter_type='cli_worker'
               AND COALESCE(gm.enabled_override,m.enabled)=1""", (root,candidate)
        ).fetchone()
        return eligible[0] if eligible else None

    def create_thread(self, gid: str) -> str:
        tid = "thread-" + uuid.uuid4().hex
        now = utc_now()
        with self._tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            root = self.thread_info(gid)["root"]
            cols = ",".join(self._shared)
            admin = self._thread_admin(conn, root)
            if not conn.execute(f"""INSERT INTO groups(id,{cols},admin_member_id,created_at,updated_at)
                SELECT ?,{cols},?,?,? FROM groups WHERE id=?""", (tid,admin,now,now,root)).rowcount:
                raise ValueError("找不到所属群聊")
            conn.execute("INSERT INTO conversations(id,root,title) VALUES(?,?,'新会话')", (tid,root))
        return tid

    def edit_thread(self, gid: str, patch: dict) -> dict:
        with self._tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self.get_group(gid):
                raise ValueError("会话不存在")
            info = self.thread_info(gid)
            if patch.get("archived") and gid == info["root"]:
                raise ValueError("默认会话不能归档")
            if not patch or set(patch) - {"title","archived","pinned"}:
                raise ValueError("无效的会话操作")
            if any(type(patch[k]) is not bool for k in ("archived","pinned") if k in patch):
                raise ValueError("无效的会话状态")
            title = patch.get("title",info["title"])
            if not isinstance(title,str) or not 1 <= len(title.strip()) <= 60:
                raise ValueError("标题长度应为 1–60 字")
            conn.execute("""INSERT OR IGNORE INTO conversations(id,root,title,stage)
                            VALUES(?,?,'默认会话',2)""", (gid,gid))
            conn.execute("""UPDATE conversations SET title=?, pinned=?, archived=?,
                            stage=CASE WHEN ? THEN 3 ELSE stage END WHERE id=?""",
                         (title.strip(),patch.get("pinned",info["pinned"]),
                          patch.get("archived",info["archived"]),"title" in patch,gid))
            return self.thread_info(gid)

    @staticmethod
    def _short_topic(text: str) -> str:
        """An empty result means 'wait for a subject', not a permanent title."""
        text = re.sub(r"(?<!\w)@[\w.-]+|https?://\S+|\[发送了文件\]|[\x00-\x09\x0b-\x1f#*\x60~]+", " ", text[:1500])
        smalltalk = re.compile(
            r"(?:你好|您好|大家好|早安|晚安|早上好|晚上好|嗨|哈喽|在吗|在不在|hello|hi|hey|"
            r"好|好的|行|可以|可以的|是的|对|没问题|收到|谢谢|谢谢你|辛苦了|嗯+|ok|"
            r"继续|继续吧|继续做|开始|开始吧|执行|确认|同意|试一下|测试|帮我看看|你看看|"
            r"看看|麻烦你|请问|那个|我想问一下|有个问题)[呀啊嘛呢吧哈哦啦哟~]*", re.I)
        for part in re.split(r"[。！？!?，,；;\n]+", text):
            topic = re.sub(r"\s+", " ", part).strip(" ·：:、.「」")
            if not topic or smalltalk.fullmatch(topic):
                continue
            topic = re.sub(r"^(?:你好|您好|大家好)(?=请|帮|能|麻烦|我想)", "", topic)
            topic = re.sub(r"^(?:(?:麻烦你|麻烦|请问|请你|请|能不能|可不可以|可以帮我|你帮我|帮我|给我|你看看|看一下|看看|我想要|我想|我需要|研究一下|整理一下|现在|一下)\s*)+", "", topic)
            topic = re.sub(r"^(?:这个|那个|一下|把|给)(?=.{3})", "", topic).strip(" ：:")
            if not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", topic) or smalltalk.fullmatch(topic):
                continue
            if "前端" in topic and re.search("卡顿|很卡|太卡|这么卡|加载慢", topic):
                return "前端卡顿排查与优化"
            if "简道云" in topic and "派单" in topic:
                return "简道云自动派单" if "自动" in topic else "简道云派单"
            if "安全" in topic and "计划" in topic and ("明年" in topic or "年度" in topic):
                return "年度安全工作规划"
            if "文件" in topic and "打开" in topic and re.search("增加|添加|开发", topic):
                return "文件打开功能开发"
            if "多会话" in topic and re.search("自动化?命名", topic):
                return "多会话与自动命名"
            topic = re.sub(r"^(?:添加|增加|加上|加个|新增)(?:一个|一下)?", "", topic)
            topic = re.sub(r"(?:一下|一下子|的功能|这个功能|的|呢|吧|吗|呀|啊)+$", "", topic).strip()
            if len(topic) < 2 or smalltalk.fullmatch(topic):
                continue
            if len(topic) <= 20:
                return topic
            # Prefer an intact phrase; mark genuine truncation explicitly.
            short = re.split(r"：|、|怎么|如何|为什么|需要|要求|然后|并且", topic, maxsplit=1)[0]
            if 5 <= len(short) <= 20:
                return short
            return topic[:18].rstrip(" 的和与及") + "…"
        return ""

    def _repair_thread_names(self):
        # Legacy stage 1/2 could incorporate an agent's persona. Never touch
        # manual names (3), the default conversation or new user-only titles (4).
        conn = self._conn
        rows = conn.execute("""SELECT id FROM conversations WHERE id<>root
            AND (stage=1 OR (stage=2 AND instr(title,' · ')>0))""").fetchall()
        for row in rows:
            gid = row["id"]
            title = ""
            for msg in conn.execute("""SELECT content FROM messages WHERE group_id=? AND deleted=0
                    AND sender_type='human' AND msg_type='chat' ORDER BY id""", (gid,)):
                title = self._short_topic(msg["content"])
                if title:
                    break
            conn.execute("""UPDATE conversations SET title=?,stage=?
                         WHERE id=? AND stage IN (1,2)""", (title or "新会话", 4 if title else 0, gid))

    def _name_thread(self, conn, gid, sender, text, kind):
        if kind != "chat" or sender != "human":
            return
        if not conn.execute("SELECT 1 FROM conversations WHERE id=? AND id<>root AND stage=0",
                            (gid,)).fetchone():
            return
        title = self._short_topic(text)
        if title:
            conn.execute("UPDATE conversations SET title=?,stage=4 WHERE id=? AND stage=0", (title,gid))

    def list_groups(self) -> list[Group]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM groups ORDER BY updated_at DESC, created_at DESC").fetchall()
            return [self._row_to_group(r) for r in rows]

    def get_group(self, group_id: str) -> Group | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM groups WHERE id = ?", (group_id,)).fetchone()
            return self._row_to_group(row) if row else None

    def update_group(self, group_id: str, patch: GroupUpdate) -> Group | None:
        existing = self.get_group(group_id)
        if not existing:
            return None
        fields = patch.model_dump(exclude_unset=True)
        name = fields["name"] if fields.get("name") is not None else existing.name
        announcement = fields["announcement"] if fields.get("announcement") is not None else existing.announcement
        workspace_path = fields.get("workspace_path", existing.workspace_path)
        if isinstance(workspace_path, str):
            workspace_path = workspace_path.strip() or None
        trigger_mode = fields["trigger_mode"] if fields.get("trigger_mode") is not None else existing.trigger_mode
        access_mode = fields["access_mode"] if fields.get("access_mode") is not None else existing.access_mode
        read_only_val = 1 if access_mode == "readonly" else 0
        max_relay_hops = fields["max_relay_hops"] if fields.get("max_relay_hops") is not None else existing.max_relay_hops
        paused = fields["paused"] if fields.get("paused") is not None else existing.paused
        rp_mode = fields["rp_mode"] if fields.get("rp_mode") is not None else existing.rp_mode
        summary = fields["summary"] if fields.get("summary") is not None else existing.summary
        avatar_url = existing.avatar_url
        if "avatar_url" in fields:
            raw_avatar = fields["avatar_url"]
            avatar_url = (raw_avatar.strip() or None) if isinstance(raw_avatar, str) else None
        admin_member_id = existing.admin_member_id
        if "admin_member_id" in fields:
            raw_admin = fields["admin_member_id"]
            admin_member_id = (raw_admin.strip() or None) if isinstance(raw_admin, str) else None
        admin_mode = existing.admin_mode
        if "admin_mode" in fields and fields["admin_mode"] in ("proactive", "light"):
            admin_mode = fields["admin_mode"]
        now = utc_now()
        # An explicit pause/resume via GroupUpdate is a manual action: drop any hop-limit
        # trigger marker in the same statement so pause_reason never reports a stale hop_limit.
        clear_paused_trigger = 1 if fields.get("paused") is not None else 0
        with self._tx() as conn:
            conn.execute(
                """
                UPDATE groups
                SET name=?, announcement=?, workspace_path=?, read_only=?, trigger_mode=?, access_mode=?,
                    max_relay_hops=?, paused=?, rp_mode=?, auto_extend_limit=COALESCE(?, auto_extend_limit),
                    stall_minutes=COALESCE(?, stall_minutes),
                    paused_trigger_msg_id=CASE WHEN ? THEN NULL ELSE paused_trigger_msg_id END,
                    summary_upto_msg_id=CASE WHEN ? IS NULL OR summary=? THEN summary_upto_msg_id ELSE COALESCE((SELECT CAST(value AS INTEGER) FROM kv_settings WHERE key='context-floor:'||groups.id),0) END,
                    summary=COALESCE(?, summary),
                    avatar_url=?, admin_member_id=?, admin_mode=?, updated_at=?
                WHERE id=?
                """,
                (
                    name,
                    announcement,
                    workspace_path,
                    read_only_val,
                    trigger_mode,
                    access_mode,
                    max_relay_hops,
                    1 if paused else 0,
                    rp_mode,
                    fields.get("auto_extend_limit"),
                    fields.get("stall_minutes"),
                    clear_paused_trigger,
                    fields.get("summary"), summary, fields.get("summary"),
                    avatar_url,
                    admin_member_id,
                    admin_mode,
                    now,
                    group_id,
                ),
            )
            root = self.thread_info(group_id)["root"]
            if "admin_member_id" in fields:
                # Appointment/dismissal is explicit. A goal's temporary host,
                # a mode change or updating unrelated settings must not override it.
                conn.execute(
                    """INSERT INTO thread_admin_defaults(root,member_id)
                       VALUES (?,(SELECT member_id FROM group_members WHERE group_id=? AND member_id=?))
                       ON CONFLICT(root) DO UPDATE SET member_id=excluded.member_id""",
                    (root,root,admin_member_id),
                )
            if any(k in fields for k in self._shared):
                cols = ",".join(self._shared)
                conn.execute(f"""UPDATE groups SET ({cols})=(SELECT {cols} FROM groups WHERE id=?)
                    WHERE id<>? AND (id=? OR id IN (SELECT id FROM conversations WHERE root=?))""",
                    (group_id,group_id,root,root))
        return self.get_group(group_id)

    def set_plan_mode(self, gid: str, enabled: bool) -> Group:
        # Independent from group-wide permissions; do not propagate to sibling threads.
        with self._tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            group = self.get_group(gid)
            if not group:
                raise ValueError("会话不存在")
            if group.plan_mode == enabled:
                return group
            if enabled and (group.paused or group.goal_status not in ("idle","done") or group.pending_action_json):
                raise ValueError("请先解除暂停、结束当前目标或处理待确认操作")
            if conn.execute("SELECT 1 FROM runs WHERE group_id=? AND status IN ('running','queued')", (gid,)).fetchone():
                raise ValueError("会话仍有进行中的任务")
            if conn.execute("SELECT 1 FROM messages WHERE "+self._DEFERRED_WHERE, (gid,)).fetchone():
                raise ValueError("还有待派发消息，请先完成连发再切换模式")
            conn.execute("UPDATE groups SET plan_mode=?,updated_at=? WHERE id=?", (int(enabled),utc_now(),gid))
            return self.get_group(gid)

    def try_auto_extend(self, group: Group, *, goal: bool, next_hop: int) -> Group | None:
        """Spend at most one extension per observed cap, even across SQLite connections."""
        with self._tx() as conn:
            if goal:
                cur = conn.execute("""UPDATE groups SET goal_max_rounds=MIN(2000,goal_max_rounds+60),
                    goal_extensions=goal_extensions+1, updated_at=?
                    WHERE id=? AND paused=0 AND paused_trigger_msg_id IS NULL AND pending_action_json IS NULL
                    AND goal_status='running' AND goal_epoch=? AND goal_max_rounds=?
                    AND goal_round>=goal_max_rounds AND goal_max_rounds<2000
                    AND goal_extensions<auto_extend_limit AND auto_extend_limit BETWEEN 1 AND 3""",
                    (utc_now(), group.id, group.goal_epoch, group.goal_max_rounds))
            else:
                cur = conn.execute("""UPDATE groups SET relay_hop_offset=relay_hop_offset+6,
                    relay_extensions=relay_extensions+1, updated_at=?
                    WHERE id=? AND paused=0 AND paused_trigger_msg_id IS NULL AND pending_action_json IS NULL
                    AND goal_status IN ('idle','done') AND goal_epoch=? AND max_relay_hops=? AND relay_hop_offset=?
                    AND max_relay_hops+relay_hop_offset+1=?
                    AND relay_extensions<auto_extend_limit AND auto_extend_limit BETWEEN 1 AND 3""",
                    (utc_now(), group.id, group.goal_epoch, group.max_relay_hops, group.relay_hop_offset,next_hop))
            return self.get_group(group.id) if cur.rowcount else None

    def pause_group_for_hop_limit(self, group_id: str, trigger_msg_id: int) -> bool:
        """Atomically pause group on hop limit; returns False if already paused."""
        now = utc_now()
        with self._tx() as conn:
            row = conn.execute("SELECT paused FROM groups WHERE id = ?", (group_id,)).fetchone()
            if not row or row["paused"]:
                return False
            conn.execute(
                "UPDATE groups SET paused = 1, paused_trigger_msg_id = ?, updated_at = ? WHERE id = ?",
                (trigger_msg_id, now, group_id),
            )
            return True

    def get_paused_trigger_msg_id(self, group_id: str) -> int | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT paused_trigger_msg_id FROM groups WHERE id = ?",
                (group_id,),
            ).fetchone()
            if not row or row["paused_trigger_msg_id"] is None:
                return None
            return int(row["paused_trigger_msg_id"])

    def consume_relay_pause(self, group_id: str, add_hops: int) -> tuple[Group | None, int | None]:
        """Atomically bump relay offset, unpause, and return/clear paused_trigger_msg_id.

        Legacy generic behaviour kept for existing callers/tests; reservation-style
        continue-relay should use ``consume_hop_limit_pause`` for idempotent consumption.
        """
        now = utc_now()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT paused_trigger_msg_id FROM groups WHERE id = ?",
                (group_id,),
            ).fetchone()
            if not row:
                return None, None
            trigger_id = int(row["paused_trigger_msg_id"]) if row["paused_trigger_msg_id"] is not None else None
            conn.execute(
                """
                UPDATE groups
                SET relay_hop_offset = relay_hop_offset + ?, paused = 0, paused_trigger_msg_id = NULL, updated_at = ?
                WHERE id = ?
                """,
                (add_hops, now, group_id),
            )
        return self.get_group(group_id), trigger_id

    def consume_hop_limit_pause(self, group_id: str, add_hops: int) -> tuple[Group | None, int | None, bool]:
        """Idempotently consume a genuine hop-limit pause in one transaction.

        Only when ``paused=1`` with a trigger marker and the goal is not waiting_user /
        goal_paused do we bump ``relay_hop_offset``, unpause and clear the marker.
        Repeated clicks or any other state return ``consumed=False`` with no mutation.
        """
        now = utc_now()
        consumed = False
        consumed_trigger: int | None = None
        with self._tx() as conn:
            row = conn.execute(
                "SELECT paused, paused_trigger_msg_id, goal_status FROM groups WHERE id = ?",
                (group_id,),
            ).fetchone()
            if not row:
                return None, None, False
            trigger_id = int(row["paused_trigger_msg_id"]) if row["paused_trigger_msg_id"] is not None else None
            if (
                row["paused"]
                and trigger_id is not None
                and row["goal_status"] not in ("waiting_user", "paused")
            ):
                conn.execute(
                    """
                    UPDATE groups
                    SET relay_hop_offset = relay_hop_offset + ?, paused = 0,
                        paused_trigger_msg_id = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (add_hops, now, group_id),
                )
                consumed = True
                consumed_trigger = trigger_id
        return self.get_group(group_id), consumed_trigger, consumed

    def bump_relay_offset(self, group_id: str, add_hops: int) -> Group | None:
        group, _trigger = self.consume_relay_pause(group_id, add_hops)
        return group

    def reset_relay_offset(self, group_id: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE groups SET relay_hop_offset = 0, paused_trigger_msg_id = NULL WHERE id = ?",
                (group_id,),
            )

    @staticmethod
    def _begin_human_chain(conn: sqlite3.Connection, group_id: str) -> None:
        # Never release a concurrent manual pause or erase its meaning.
        conn.execute(
            """UPDATE groups SET paused=0, paused_trigger_msg_id=NULL, updated_at=?
               WHERE id=? AND paused=1 AND paused_trigger_msg_id IS NOT NULL
                 AND goal_status NOT IN ('waiting_user', 'paused')""",
            (utc_now(), group_id),
        )
        # Hop-limit pauses are already lifted above. A human reply to a
        # waiting goal starts a chain; notes during other pauses do not.
        conn.execute(
            """UPDATE groups SET relay_hop_offset=0, relay_extensions=0
               WHERE id=? AND (paused=0 OR goal_status='waiting_user')""",
            (group_id,),
        )

    def begin_human_chain(self, group_id: str) -> None:
        with self._tx() as conn:
            self._begin_human_chain(conn, group_id)

    def set_group_goal(
        self,
        group_id: str,
        goal: str,
        max_rounds: int = 120,
        admin_member_id: str | None = None,
    ) -> Group | None:
        existing = self.get_group(group_id)
        if not existing:
            return None
        clean_goal = (goal or "").strip()
        if not clean_goal:
            raise ValueError("目标内容不能为空")
        clamped_max = max(1, min(2000, int(max_rounds)))
        now = utc_now()
        next_admin = (
            admin_member_id.strip() or None
            if isinstance(admin_member_id, str)
            else existing.admin_member_id
        )
        with self._tx() as conn:
            if next_admin != existing.admin_member_id:
                root = self.thread_info(group_id)["root"]
                conn.execute("INSERT OR IGNORE INTO thread_admin_defaults(root,member_id) VALUES (?,?)",
                             (root, self._thread_admin(conn, root)))
            conn.execute(
                """
                UPDATE groups
                SET active_goal = ?,
                    goal_status = 'running',
                    goal_round = 0,
                    goal_max_rounds = ?,
                    goal_summary = '',
                    admin_member_id = ?,
                    goal_epoch = goal_epoch + 1,
                    goal_extensions = 0, relay_extensions = 0,
                    goal_nudge_count = 0,
                    admin_converged = 0,
                    pending_action_json = NULL,
                    paused = 0,
                    paused_trigger_msg_id = NULL,
                    relay_hop_offset = 0,
                    updated_at = ?
                WHERE id = ?
                """,
                (clean_goal, clamped_max, next_admin, now, group_id),
            )
        return self.get_group(group_id)

    def update_goal_state(
        self,
        group_id: str,
        *,
        goal_status: GoalStatus | None = None,
        goal_round: int | None = None,
        goal_max_rounds: int | None = None,
        goal_summary: str | None = None,
        active_goal: Any = _UNSET,
        paused: bool | None = None,
    ) -> Group | None:
        if not self.get_group(group_id):
            return None
        fields: list[str] = []
        params: list[Any] = []
        if active_goal is not _UNSET:
            fields.append("active_goal = ?")
            params.append((active_goal.strip() or None) if isinstance(active_goal, str) else None)
        if goal_status is not None:
            if goal_status not in _VALID_GOAL_STATUSES:
                raise ValueError(f"无效的目标状态: {goal_status}")
            fields.append("goal_status = ?")
            params.append(goal_status)
        if goal_round is not None:
            fields.append("goal_round = ?")
            params.append(max(0, int(goal_round)))
        if goal_max_rounds is not None:
            fields.append("goal_max_rounds = ?")
            params.append(max(1, min(2000, int(goal_max_rounds))))
        if goal_summary is not None:
            fields.append("goal_summary = ?")
            params.append(str(goal_summary))
        if paused is not None:
            fields.append("paused = ?")
            params.append(1 if paused else 0)
            if not paused:
                fields.append("paused_trigger_msg_id = NULL")
        if not fields:
            return self.get_group(group_id)
        fields.append("updated_at = ?")
        params.append(utc_now())
        params.append(group_id)
        with self._tx() as conn:
            conn.execute(f"UPDATE groups SET {', '.join(fields)} WHERE id = ?", params)
        return self.get_group(group_id)

    def increment_goal_round(self, group_id: str, *, expected_epoch: int | None = None) -> Group | None:
        """Count a successful goal round; with expected_epoch, CAS against goal switches/caps."""
        now = utc_now()
        with self._tx() as conn:
            if expected_epoch is None:
                cur = conn.execute(
                    "UPDATE groups SET goal_round = goal_round + 1, updated_at = ? WHERE id = ?",
                    (now, group_id),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE groups SET goal_round = goal_round + 1, updated_at = ?
                    WHERE id = ? AND goal_status = 'running' AND paused = 0
                      AND goal_epoch = ? AND goal_round < goal_max_rounds
                    """,
                    (now, group_id, expected_epoch),
                )
            if cur.rowcount == 0:
                return None
        return self.get_group(group_id)

    def reset_goal_nudge(self, group_id: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE groups SET goal_nudge_count = 0, updated_at = ? WHERE id = ?",
                (utc_now(), group_id),
            )

    def increment_goal_nudge(self, group_id: str, *, expected_epoch: int | None = None) -> int | None:
        now = utc_now()
        with self._tx() as conn:
            if expected_epoch is None:
                cur = conn.execute(
                    "UPDATE groups SET goal_nudge_count = goal_nudge_count + 1, updated_at = ? WHERE id = ?",
                    (now, group_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE groups SET goal_nudge_count = goal_nudge_count + 1, updated_at = ? "
                    "WHERE id = ? AND goal_epoch = ?",
                    (now, group_id, expected_epoch),
                )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT goal_nudge_count FROM groups WHERE id = ?", (group_id,)
            ).fetchone()
            return int(row["goal_nudge_count"]) if row else None

    def set_admin_converged(self, group_id: str, converged: bool) -> Group | None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE groups SET admin_converged = ?, updated_at = ? WHERE id = ?",
                (1 if converged else 0, utc_now(), group_id),
            )
        return self.get_group(group_id)

    def set_pending_action(self, group_id: str, raw_json: str | None) -> bool:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE groups SET pending_action_json = ?, updated_at = ? WHERE id = ?",
                (raw_json, utc_now(), group_id),
            )
            return cur.rowcount > 0

    def get_pending_action_json(self, group_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT pending_action_json FROM groups WHERE id = ?", (group_id,)
            ).fetchone()
            return row["pending_action_json"] if row else None

    def consume_pending_action(
        self, group_id: str, pending_id: str, *, now: str | None = None
    ) -> dict[str, Any] | None:
        """Atomically consume a pending high-risk action: id + TTL check + one-shot CAS clear."""
        now_s = now or utc_now()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT pending_action_json FROM groups WHERE id = ?", (group_id,)
            ).fetchone()
            raw = row["pending_action_json"] if row else None
            if not raw:
                return None
            try:
                data = json.loads(raw)
            except Exception:
                return None
            if not isinstance(data, dict):
                return None
            if str(data.get("id") or "").lower() != str(pending_id or "").lower():
                return None
            expires = str(data.get("expires_at") or "")
            if not expires or expires <= now_s:
                return None
            cur = conn.execute(
                "UPDATE groups SET pending_action_json = NULL, updated_at = ? "
                "WHERE id = ? AND pending_action_json = ?",
                (now_s, group_id, raw),
            )
            if cur.rowcount == 0:
                return None
            return data

    def delete_group(self, group_id: str) -> bool:
        with self._tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM conversations WHERE root=? AND id<>?", (group_id,group_id)).fetchone():
                raise ValueError("请先处理此群下的其他会话（含归档）")
            conn.execute("DELETE FROM kv_settings WHERE key=?", ("context-floor:"+group_id,))
            conn.execute("DELETE FROM kv_settings WHERE key=?", ("setting:speech-window:"+group_id,))
            cur = conn.execute("DELETE FROM groups WHERE id = ?", (group_id,))
            return cur.rowcount > 0

    def ensure_group_member(self, group_id: str, member_id: str) -> None:
        group_id = self.thread_info(group_id)["root"]
        with self._tx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO group_members (group_id, member_id, joined_at) VALUES (?, ?, ?)",
                (group_id, member_id, utc_now()),
            )

    def add_group_member(self, group_id: str, member_id: str) -> MemberView | None:
        if not self.get_group(group_id) or not self.get_member(member_id):
            return None
        self.ensure_group_member(group_id, member_id)
        return self.get_member_view(group_id, member_id)

    def remove_group_member(self, group_id: str, member_id: str) -> bool:
        group_id = self.thread_info(group_id)["root"]
        with self._tx() as conn:
            cur = conn.execute(
                "DELETE FROM group_members WHERE group_id = ? AND member_id = ?",
                (group_id, member_id),
            )
            if cur.rowcount > 0:
                conn.execute("UPDATE thread_admin_defaults SET member_id=NULL WHERE root=? AND member_id=?",
                             (group_id,member_id))
                conn.execute(
                    "UPDATE groups SET admin_member_id = NULL, updated_at = ? WHERE (id = ? OR id IN (SELECT id FROM conversations WHERE root=?)) AND admin_member_id = ?",
                    (utc_now(), group_id, group_id, member_id),
                )
            return cur.rowcount > 0

    def update_group_member_override(
        self, group_id: str, member_id: str, patch: GroupMemberOverrideUpdate
    ) -> MemberView | None:
        if not self.get_group(group_id) or not self.get_member(member_id):
            return None
        self.ensure_group_member(group_id, member_id)
        root = self.thread_info(group_id)["root"]
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM group_members WHERE group_id = ? AND member_id = ?",
                (root, member_id),
            ).fetchone()
            model_override = row["model_override"]
            role_override = row["role_override"]
            title_override = row["title_override"]
            enabled_override = row["enabled_override"]

            if patch.clear_model_override:
                model_override = None
            elif patch.model_override is not None:
                model_override = patch.model_override.strip() or None

            if patch.clear_role_override:
                role_override = None
            elif patch.role_override is not None:
                role_override = patch.role_override

            if patch.clear_title_override:
                title_override = None
            elif patch.title_override is not None:
                title_override = patch.title_override.strip() or None

            if patch.clear_enabled_override:
                enabled_override = None
            elif patch.enabled_override is not None:
                enabled_override = 1 if patch.enabled_override else 0

            conn.execute(
                """
                UPDATE group_members
                SET model_override = ?, role_override = ?, title_override = ?, enabled_override = ?
                WHERE group_id = ? AND member_id = ?
                """,
                (model_override, role_override, title_override, enabled_override, root, member_id),
            )
        return self.get_member_view(group_id, member_id)

    def list_group_members(self, group_id: str) -> list[MemberView]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT m.*,
                       gm.model_override, gm.role_override, gm.title_override, gm.enabled_override,
                       ws.native_session_id, ws.last_seen_msg_id, ws.context_mode,
                       ws.session_epoch, ws.turn_count
                FROM members m
                INNER JOIN group_members gm ON gm.member_id = m.id AND gm.group_id = ?
                LEFT JOIN worker_sessions ws ON ws.member_id = m.id AND ws.group_id = ?
                ORDER BY CASE m.id
                    WHEN 'agy' THEN 1
                    WHEN 'dsh' THEN 2
                    WHEN 'codex' THEN 3
                    WHEN 'qoder' THEN 4
                    ELSE 99 END, m.id
                """,
                (self.thread_info(group_id)["root"], group_id),
            ).fetchall()
            # Ensure latest unread count per member
            views: list[MemberView] = []
            for r in rows:
                last_seen = int(r["last_seen_msg_id"] or 0)
                unread = self._conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE group_id = ? AND id > ? AND deleted = 0 AND sender_id != ?",
                    (group_id, last_seen, r["id"]),
                ).fetchone()[0]
                enabled_override = None if r["enabled_override"] is None else bool(r["enabled_override"])
                effective_enabled = bool(r["enabled"]) if enabled_override is None else enabled_override
                model_override = r["model_override"]
                role_override = r["role_override"]
                title_override = r["title_override"]
                views.append(
                    MemberView(
                        id=r["id"],
                        display_name=r["display_name"],
                        group_title=r["group_title"] or "群友",
                        adapter_type=r["adapter_type"],
                        harness=r["harness"],
                        color=r["color"],
                        avatar_text=r["avatar_text"],
                        avatar_url=r["avatar_url"],
                        role_prompt=r["role_prompt"],
                        model=r["model"],
                        api_base=r["api_base"],
                        api_key_env=r["api_key_env"],
                        enabled=bool(r["enabled"]),
                        timeout_sec=int(r["timeout_sec"]),
                        group_id=group_id,
                        model_override=model_override,
                        role_override=role_override,
                        title_override=title_override,
                        enabled_override=enabled_override,
                        effective_model=model_override if model_override else r["model"],
                        effective_role_prompt=role_override if role_override is not None else r["role_prompt"],
                        effective_group_title=title_override if title_override else (r["group_title"] or "群友"),
                        effective_enabled=effective_enabled,
                        unread_count=int(unread),
                        native_session_id=r["native_session_id"],
                        last_seen_msg_id=last_seen,
                        context_mode=r["context_mode"] or "window",
                        session_epoch=int(r["session_epoch"] or 0),
                        turn_count=int(r["turn_count"] or 0),
                    )
                )
            return views

    def get_member_view(self, group_id: str, member_id: str) -> MemberView | None:
        for v in self.list_group_members(group_id):
            if v.id == member_id:
                return v
        return None

    # ── Attachments ──────────────────────────────────────────────────────────

    def _row_to_attachment(self, row: sqlite3.Row) -> Attachment:
        return Attachment(
            id=row["id"],
            group_id=row["group_id"],
            message_id=row["message_id"],
            source_type=row["source_type"],
            sha256=row["sha256"],
            original_name=row["original_name"],
            mime_type=row["mime_type"],
            size_bytes=int(row["size_bytes"]),
            storage_path=row["storage_path"],
            thumb_path=row["thumb_path"],
            parse_status=row["parse_status"],
            parser_used=row["parser_used"],
            extracted_text=row["extracted_text"],
            extracted_meta=_json_loads(row["extracted_meta_json"], {}),
            created_at=row["created_at"],
        )

    def create_attachment(self, att: Attachment) -> Attachment:
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO attachments
                    (id, group_id, message_id, source_type, sha256, original_name,
                     mime_type, size_bytes, storage_path, thumb_path, parse_status,
                     parser_used, extracted_text, extracted_meta_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    att.id,
                    att.group_id,
                    att.message_id,
                    att.source_type,
                    att.sha256,
                    att.original_name,
                    att.mime_type,
                    att.size_bytes,
                    att.storage_path,
                    att.thumb_path,
                    att.parse_status,
                    att.parser_used,
                    att.extracted_text,
                    _json_dumps(att.extracted_meta),
                    att.created_at,
                ),
            )
        return att

    def local_workspace_paths(self) -> list[str]:
        with self._lock:
            return [r[0] for r in self._conn.execute(
                "SELECT DISTINCT workspace_path FROM groups WHERE workspace_path IS NOT NULL"
            ) if r[0]]

    def has_attachment_path(self, path: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM attachments WHERE storage_path=? LIMIT 1", (path,)
            ).fetchone() is not None

    def get_attachment(self, attachment_id: str) -> Attachment | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
            return self._row_to_attachment(row) if row else None

    def find_attachment_by_sha(self, sha256: str) -> Attachment | None:
        if not sha256:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM attachments WHERE sha256 = ? AND source_type = 'upload' ORDER BY created_at DESC LIMIT 1",
                (sha256,),
            ).fetchone()
            return self._row_to_attachment(row) if row else None

    def list_group_attachments(self, group_id: str) -> list[Attachment]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM attachments WHERE group_id = ? ORDER BY created_at DESC",
                (group_id,),
            ).fetchall()
            return [self._row_to_attachment(r) for r in rows]

    def link_attachments_to_message(self, attachment_ids: list[str], message_id: int, group_id: str) -> None:
        if not attachment_ids:
            return
        with self._tx() as conn:
            for aid in attachment_ids:
                conn.execute(
                    "UPDATE attachments SET message_id = ? WHERE id = ? AND group_id = ?",
                    (message_id, aid, group_id),
                )

    def update_attachment_parse(
        self,
        attachment_id: str,
        *,
        parse_status: str,
        parser_used: str,
        extracted_text: str,
        extracted_meta: dict[str, Any],
        thumb_path: str | None = None,
    ) -> Attachment | None:
        with self._tx() as conn:
            conn.execute(
                """
                UPDATE attachments
                SET parse_status=?, parser_used=?, extracted_text=?, extracted_meta_json=?,
                    thumb_path=COALESCE(?, thumb_path)
                WHERE id=?
                """,
                (parse_status, parser_used, extracted_text, _json_dumps(extracted_meta), thumb_path, attachment_id),
            )
        return self.get_attachment(attachment_id)

    def delete_attachment(self, attachment_id: str) -> bool:
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM attachments WHERE id = ?", (attachment_id,))
            return cur.rowcount > 0

    def _attachments_for_messages(self, conn: sqlite3.Connection, msg_ids: list[int]) -> dict[int, list[Attachment]]:
        if not msg_ids:
            return {}
        placeholders = ",".join("?" for _ in msg_ids)
        rows = conn.execute(
            f"SELECT * FROM attachments WHERE message_id IN ({placeholders}) ORDER BY created_at ASC",
            msg_ids,
        ).fetchall()
        grouped: dict[int, list[Attachment]] = {}
        for r in rows:
            att = self._row_to_attachment(r)
            if att.message_id is not None:
                grouped.setdefault(att.message_id, []).append(att)
        return grouped

    # ── Messages ─────────────────────────────────────────────────────────────

    def _hydrate_messages(self, conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[Message]:
        if not rows:
            return []
        msg_ids = [int(r["id"]) for r in rows]
        att_map = self._attachments_for_messages(conn, msg_ids)
        reply_ids = list({int(r["reply_to_id"]) for r in rows if r["reply_to_id"] is not None})
        reply_map: dict[tuple[str, int], dict[str, Any]] = {}
        if reply_ids:
            placeholders = ",".join("?" for _ in reply_ids)
            for rr in conn.execute(
                f"SELECT id, group_id, sender_id, content, deleted FROM messages WHERE id IN ({placeholders})",
                reply_ids,
            ).fetchall():
                preview = "[已撤回]" if rr["deleted"] else (rr["content"][:120])
                reply_map[(rr["group_id"], int(rr["id"]))] = {"id": int(rr["id"]), "sender_id": rr["sender_id"], "preview": preview}

        result: list[Message] = []
        for r in rows:
            mid = int(r["id"])
            rid = int(r["reply_to_id"]) if r["reply_to_id"] is not None else None
            result.append(
                Message(
                    id=mid,
                    group_id=r["group_id"],
                    sender_id=r["sender_id"],
                    sender_type=r["sender_type"],
                    msg_type=r["msg_type"],
                    content="[消息已撤回]" if r["deleted"] else r["content"],
                    mentions=_json_loads(r["mentions_json"], []),
                    reply_to_id=rid,
                    reply_to_preview=reply_map.get((r["group_id"], rid)) if rid is not None else None,
                    pinned=bool(r["pinned"]),
                    edited_at=r["edited_at"],
                    deleted=bool(r["deleted"]),
                    chain_id=r["chain_id"],
                    hop=int(r["hop"]),
                    metadata=_json_loads(r["metadata_json"], {}),
                    attachments=att_map.get(mid, []),
                    created_at=r["created_at"],
                )
            )
        return result

    def append_message(
        self,
        *,
        group_id: str,
        sender_id: str,
        sender_type: str,
        content: str,
        chain_id: str,
        hop: int = 0,
        msg_type: str = "chat",
        mentions: list[str] | None = None,
        reply_to_id: int | None = None,
        attachment_ids: list[str] | None = None,
        new_attachments: list[Attachment] | None = None,
        metadata: dict[str, Any] | None = None,
        created_at: str | None = None,
    ) -> Message:
        now = created_at or utc_now()
        content = self._redact_text(content)
        metadata = self._redact_obj(metadata)
        with self._tx() as conn:
            if reply_to_id is not None and not conn.execute(
                "SELECT 1 FROM messages WHERE id=? AND group_id=?", (reply_to_id,group_id)
            ).fetchone():
                raise ValueError("不能跨会话引用消息")
            self._name_thread(conn,group_id,sender_type,content,msg_type)
            cur = conn.execute(
                """
                INSERT INTO messages
                    (group_id, sender_id, sender_type, msg_type, content, mentions_json,
                     reply_to_id, pinned, edited_at, deleted, chain_id, hop, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL, 0, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    sender_id,
                    sender_type,
                    msg_type,
                    content,
                    _json_dumps(mentions or []),
                    reply_to_id,
                    chain_id,
                    hop,
                    _json_dumps(metadata or {}),
                    now,
                ),
            )
            msg_id = int(cur.lastrowid)
            # Same transaction: insert newly produced attachments already bound to this message.
            for att in (new_attachments or []):
                if att.group_id != group_id:
                    raise ValueError("附件不属于当前群聊")
                conn.execute(
                    """
                    INSERT INTO attachments
                        (id, group_id, message_id, source_type, sha256, original_name,
                         mime_type, size_bytes, storage_path, thumb_path, parse_status,
                         parser_used, extracted_text, extracted_meta_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        att.id, group_id, msg_id, att.source_type, att.sha256,
                        att.original_name, att.mime_type, att.size_bytes,
                        att.storage_path, att.thumb_path, att.parse_status,
                        att.parser_used, att.extracted_text,
                        _json_dumps(att.extracted_meta), att.created_at,
                    ),
                )
            if attachment_ids:
                for aid in attachment_ids:
                    upd = conn.execute(
                        "UPDATE attachments SET message_id = ? "
                        "WHERE id = ? AND group_id = ? AND message_id IS NULL",
                        (msg_id, aid, group_id),
                    )
                    if upd.rowcount != 1:
                        # Cross-group, missing, or already-bound attachment: roll back message+new rows.
                        raise ValueError("附件不存在、跨群或已绑定，消息未保存")
            conn.execute("UPDATE groups SET updated_at = ? WHERE id = ?", (now, group_id))
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
            return self._hydrate_messages(conn, [row])[0]

    # ── Deferred ("continuous speech") dispatch ──────────────────────────────
    _DEFERRED_WHERE = (
        "group_id = ? AND deleted = 0 AND sender_type = 'human' AND msg_type = 'chat' "
        "AND CASE WHEN json_valid(metadata_json) AND "
        "COALESCE(json_extract(metadata_json, '$.deferred_dispatch'), 0) = 1 AND "
        "json_extract(metadata_json, '$.dispatched_at') IS NULL THEN 1 ELSE 0 END = 1"
    )
    # Auto-batched messages carry an extra auto_dispatch flag so the debounce timer and
    # startup recovery never flush legacy manual defer_dispatch drafts.
    _AUTO_DEFERRED_WHERE = (
        _DEFERRED_WHERE
        + " AND CASE WHEN json_valid(metadata_json) THEN "
        "COALESCE(json_extract(metadata_json, '$.auto_dispatch'), 0) ELSE 0 END = 1"
    )

    def _deferred_clause(self, auto_only: bool) -> str:
        return self._AUTO_DEFERRED_WHERE if auto_only else self._DEFERRED_WHERE

    def list_pending_deferred(self, group_id: str, *, auto_only: bool = False) -> list[Message]:
        """Human messages saved with defer_dispatch=true and not yet claimed by a dispatch."""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM messages WHERE {self._deferred_clause(auto_only)} ORDER BY id ASC",
                (group_id,),
            ).fetchall()
            return self._hydrate_messages(self._conn, rows)

    def claim_deferred(self, group_id: str, *, auto_only: bool = False) -> tuple[list[Message], bool]:
        """Serialize pause check and claim across SQLite connections; empty calls are inert."""
        clause = self._deferred_clause(auto_only)
        with self._tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            group = conn.execute("SELECT * FROM groups WHERE id=?", (group_id,)).fetchone()
            if not group:
                return [], False
            view = self._row_to_group(group)
            blocked = view.pause_reason in ("manual", "goal_paused")
            args = (group_id,)
            # Use exactly the same filter for SELECT and UPDATE. Never claim held
            # worker requests or pre-upgrade backlog on a paused admin turn.
            direct = view.pause_reason == "manual" and view.admin_member_id and not view.plan_mode
            if direct:
                clause += " AND sender_id='user' AND json_extract(metadata_json,'$.pause_admin')=?"
                args = (group_id,view.admin_member_id)
                blocked = False
            rows = conn.execute(
                f"SELECT * FROM messages WHERE {clause} ORDER BY id", args,
            ).fetchall()
            if not rows or blocked:
                return self._hydrate_messages(conn, rows), bool(blocked or direct)
            if not direct:
                self._begin_human_chain(conn, group_id)
            now = utc_now()
            conn.execute(
                "UPDATE messages SET metadata_json=json_set(metadata_json, "
                "'$.dispatched_at', ?) WHERE " + clause,
                (now, *args),
            )
            return self._hydrate_messages(conn, rows), False

    def get_message(self, message_id: int) -> Message | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if not row:
                return None
            return self._hydrate_messages(self._conn, [row])[0]

    def list_messages(
        self,
        group_id: str,
        *,
        limit: int = 200,
        before_id: int | None = None,
        after_id: int | None = None,
        exclude_deleted: bool = False,
    ) -> list[Message]:
        with self._lock:
            clauses = ["group_id = ?"]
            params: list[Any] = [group_id]
            if before_id is not None:
                clauses.append("id < ?")
                params.append(before_id)
            if after_id is not None:
                clauses.append("id > ?")
                params.append(after_id)
            if exclude_deleted:
                clauses.append("deleted = 0")
            where = " AND ".join(clauses)
            if after_id is not None:
                rows = self._conn.execute(
                    f"SELECT * FROM messages WHERE {where} ORDER BY id ASC LIMIT ?",
                    (*params, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    f"SELECT * FROM messages WHERE {where} ORDER BY id DESC LIMIT ?",
                    (*params, limit),
                ).fetchall()
                rows.reverse()
            return self._hydrate_messages(self._conn, rows)

    def context_floor(self, group_id: str) -> int:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv_settings WHERE key=?",
                                     ("context-floor:" + group_id,)).fetchone()
            return int(row[0]) if row else 0

    def context_messages(self, group_id: str, **kwargs) -> list[Message]:
        # UI pagination and full-text search deliberately retain the complete archive.
        with self._lock:
            floor = self.context_floor(group_id)
            return [m for m in self.list_messages(group_id, **kwargs) if m.id > floor]

    def clear_context(self, group_id: str, expected_id: int) -> int:
        with self._tx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM groups WHERE id=?", (group_id,)).fetchone():
                raise ValueError("群聊不存在")
            latest = conn.execute("SELECT COALESCE(MAX(id),0) FROM messages WHERE group_id=?",
                                  (group_id,)).fetchone()[0]
            if latest != expected_id:
                raise ValueError("群聊有新消息，请刷新后重新确认")
            if conn.execute("SELECT 1 FROM runs WHERE group_id=? AND status IN ('queued','running')",
                            (group_id,)).fetchone() or conn.execute(
                    "SELECT 1 FROM messages WHERE " + self._DEFERRED_WHERE, (group_id,)).fetchone():
                raise ValueError("请先结束运行、排队或待派发的任务")
            now = utc_now()
            marker = conn.execute(
                """INSERT INTO messages(group_id,sender_id,sender_type,msg_type,content,chain_id,created_at)
                   VALUES (?,'system','system','system','已清空上下文 · 从这里开始新对话',?,?)""",
                (group_id, f"clear-{latest}", now)).lastrowid
            conn.execute("INSERT OR REPLACE INTO kv_settings(key,value) VALUES (?,?)",
                         ("context-floor:" + group_id, str(marker)))
            conn.execute("""UPDATE worker_sessions SET native_session_id=NULL, last_seen_msg_id=?,
                session_epoch=session_epoch+1, turn_count=0, last_input_tokens=0, context_mode='window',
                header_hash=NULL, ws_tree_hash=NULL, harness=NULL, last_model=NULL, workspace_path=NULL,
                last_reset_reason='manual', last_reset_at=?, updated_at=? WHERE group_id=?""",
                (marker, now, now, group_id))
            conn.execute("""UPDATE groups SET summary='', summary_upto_msg_id=?, active_goal=NULL,
                goal_status='idle', goal_summary='', goal_round=0, goal_nudge_count=0,
                goal_epoch=goal_epoch+1, pending_action_json=NULL, admin_converged=0,
                goal_extensions=0, relay_extensions=0,
                paused_trigger_msg_id=NULL, relay_hop_offset=0, updated_at=? WHERE id=?""",
                (marker, now, group_id))
            return marker

    def get_last_agent_sender(self, group_id: str) -> str | None:
        """Return sender_id of the most recent non-deleted agent message in this group."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT sender_id FROM messages
                WHERE group_id = ? AND id > ? AND deleted = 0 AND sender_type = 'agent'
                ORDER BY id DESC LIMIT 1
                """,
                (group_id, self.context_floor(group_id)),
            ).fetchone()
            return str(row["sender_id"]) if row else None

    def fetch_unread_messages(self, group_id: str, member_id: str, *, limit: int = 50) -> list[Message]:
        session = self.get_worker_session(group_id, member_id)
        last_seen = max(self.context_floor(group_id), session.last_seen_msg_id if session else 0)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM messages
                WHERE group_id = ? AND id > ? AND deleted = 0 AND sender_id != ?
                ORDER BY id ASC LIMIT ?
                """,
                (group_id, last_seen, member_id, limit),
            ).fetchall()
            return self._hydrate_messages(self._conn, rows)

    def update_message_content(self, message_id: int, content: str, mentions: list[str] | None = None) -> Message | None:
        now = utc_now()
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if not row:
                return None
            new_mentions = _json_dumps(mentions) if mentions is not None else row["mentions_json"]
            conn.execute(
                "UPDATE messages SET content = ?, mentions_json = ?, edited_at = ? WHERE id = ?",
                (content, new_mentions, now, message_id),
            )
            updated = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            return self._hydrate_messages(conn, [updated])[0]

    def soft_delete_message(self, message_id: int) -> Message | None:
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if not row:
                return None
            conn.execute("UPDATE messages SET deleted = 1, pinned = 0 WHERE id = ?", (message_id,))
            updated = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            return self._hydrate_messages(conn, [updated])[0]

    def set_message_pinned(self, message_id: int, pinned: bool) -> Message | None:
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if not row:
                return None
            conn.execute("UPDATE messages SET pinned = ? WHERE id = ?", (1 if pinned else 0, message_id))
            updated = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            return self._hydrate_messages(conn, [updated])[0]

    def search_messages(self, group_id: str | None, query: str, *, limit: int = 50) -> list[Message]:
        q = query.strip()
        if not q:
            return []
        with self._lock:
            # Try FTS5 first; fall back to LIKE for CJK substrings or special chars
            rows: list[sqlite3.Row] = []
            try:
                safe_q = '"' + q.replace('"', '""') + '"'
                if group_id:
                    rows = self._conn.execute(
                        """
                        SELECT m.* FROM messages_fts f
                        JOIN messages m ON m.id = f.rowid
                        WHERE messages_fts MATCH ? AND m.group_id = ? AND m.deleted = 0
                        ORDER BY m.id DESC LIMIT ?
                        """,
                        (safe_q, group_id, limit),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        """
                        SELECT m.* FROM messages_fts f
                        JOIN messages m ON m.id = f.rowid
                        WHERE messages_fts MATCH ? AND m.deleted = 0
                        ORDER BY m.id DESC LIMIT ?
                        """,
                        (safe_q, limit),
                    ).fetchall()
            except sqlite3.OperationalError:
                rows = []

            if not rows:
                like_q = f"%{_escape_like(q)}%"
                if group_id:
                    rows = self._conn.execute(
                        "SELECT * FROM messages WHERE group_id = ? AND deleted = 0 AND (content LIKE ? ESCAPE '\\' OR sender_id LIKE ? ESCAPE '\\') ORDER BY id DESC LIMIT ?",
                        (group_id, like_q, like_q, limit),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        "SELECT * FROM messages WHERE deleted = 0 AND (content LIKE ? ESCAPE '\\' OR sender_id LIKE ? ESCAPE '\\') ORDER BY id DESC LIMIT ?",
                        (like_q, like_q, limit),
                    ).fetchall()

            return self._hydrate_messages(self._conn, rows)

    # ── Worker Sessions ──────────────────────────────────────────────────────

    def summary_stats(self, group_id: str, after_id: int) -> tuple[int, int, int]:
        with self._lock:
            row = self._conn.execute(
                """SELECT COUNT(*), COALESCE(SUM(length(content)),0), COALESCE(MAX(id),0)
                   FROM messages WHERE group_id=? AND id>? AND deleted=0
                   AND msg_type IN ('chat','dispatch')""", (group_id, after_id)
            ).fetchone()
            return tuple(row)

    def summary_batch(self, group_id: str, after_id: int, through: int) -> list[Message]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT * FROM messages WHERE group_id=? AND id>? AND id<=? AND deleted=0
                   AND msg_type IN ('chat','dispatch') ORDER BY id ASC LIMIT 100""",
                (group_id, after_id, through),
            ).fetchall()
            return self._hydrate_messages(self._conn, rows)

    def save_summary_cas(self, group_id: str, expected: int, previous: str,
                         upto: int, summary: str) -> bool:
        if not summary.strip() or upto <= expected:
            return False
        with self._tx() as conn:
            return conn.execute(
                """UPDATE groups SET summary=?, summary_upto_msg_id=?, updated_at=?
                   WHERE id=? AND summary_upto_msg_id=? AND summary=?""",
                (summary, upto, utc_now(), group_id, expected, previous),
            ).rowcount == 1

    def auto_compact(self, group_id: str, member_id: str, *, expected_epoch: int,
                     expected_turn: int, summary_upto: int) -> bool:
        """Rotate only the idle, unchanged native session. Keep cursor and lifetime totals."""
        now = utc_now()
        with self._tx() as conn:
            return conn.execute(
                """UPDATE worker_sessions SET session_epoch=session_epoch+1,
                   native_session_id=NULL, header_hash=NULL, ws_tree_hash=NULL,
                   context_mode='window', last_input_tokens=0, turn_count=0,
                   last_reset_reason='auto_compact', last_reset_at=?, updated_at=?
                   WHERE group_id=? AND member_id=? AND session_epoch=? AND turn_count=?
                   AND native_session_id IS NOT NULL
                   AND EXISTS (SELECT 1 FROM groups WHERE id=? AND summary_upto_msg_id=?
                               AND summary_upto_msg_id>0 AND trim(summary)<>'')
                   AND NOT EXISTS (SELECT 1 FROM messages WHERE group_id=? AND deleted=0
                                   AND id>? LIMIT 1 OFFSET 20)
                   AND NOT EXISTS (SELECT 1 FROM runs WHERE group_id=? AND member_id=?
                                   AND status IN ('queued','running'))""",
                (now, now, group_id, member_id, expected_epoch, expected_turn,
                 group_id, summary_upto, group_id, summary_upto, group_id, member_id),
            ).rowcount == 1

    def count_messages_after(self, group_id: str, after_id: int) -> int:
        """Count non-deleted messages strictly newer than after_id."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE group_id = ? AND id > ? AND deleted = 0",
                (group_id, after_id),
            ).fetchone()
            return int(row[0]) if row else 0

    def message_id_bounds_after(
        self, group_id: str, after_id: int, before_id: int | None = None
    ) -> tuple[int, int] | None:
        """(min_id, max_id) of non-deleted messages in (after_id, before_id)."""
        with self._lock:
            sql = "SELECT MIN(id), MAX(id) FROM messages WHERE group_id = ? AND deleted = 0 AND id > ?"
            params: list[Any] = [group_id, after_id]
            if before_id is not None:
                sql += " AND id < ?"
                params.append(before_id)
            row = self._conn.execute(sql, tuple(params)).fetchone()
        if not row or row[0] is None:
            return None
        return int(row[0]), int(row[1])

    def get_worker_session(self, group_id: str, member_id: str) -> WorkerSession | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM worker_sessions WHERE group_id = ? AND member_id = ?",
                (group_id, member_id),
            ).fetchone()
            if not row:
                return None
            keys = set(row.keys())
            return WorkerSession(
                group_id=row["group_id"],
                member_id=row["member_id"],
                native_session_id=row["native_session_id"],
                last_seen_msg_id=int(row["last_seen_msg_id"]),
                context_mode=row["context_mode"] or "window",
                header_hash=row["header_hash"],
                ws_tree_hash=row["ws_tree_hash"],
                session_epoch=int(row["session_epoch"] or 0) if "session_epoch" in keys else 0,
                harness=row["harness"] if "harness" in keys else None,
                last_model=row["last_model"] if "last_model" in keys else None,
                workspace_path=row["workspace_path"] if "workspace_path" in keys else None,
                turn_count=int(row["turn_count"] or 0) if "turn_count" in keys else 0,
                last_input_tokens=int(row["last_input_tokens"]),
                total_input_tokens=int(row["total_input_tokens"] or 0) if "total_input_tokens" in keys else 0,
                total_output_tokens=int(row["total_output_tokens"] or 0) if "total_output_tokens" in keys else 0,
                last_reset_at=row["last_reset_at"] if "last_reset_at" in keys else None,
                last_reset_reason=row["last_reset_reason"] if "last_reset_reason" in keys else None,
                updated_at=row["updated_at"],
            )

    def advance_cursor(
        self,
        group_id: str,
        member_id: str,
        *,
        last_seen_msg_id: int,
        native_session_id: str | None = None,
        context_mode: ContextMode = "resume",
        keep_existing_session: bool = False,
        header_hash: str | None = None,
        ws_tree_hash: str | None = None,
        clear_hashes: bool = False,
        expected_epoch: int | None = None,
        harness: str | None = None,
        last_model: str | None = None,
        workspace_path: str | None = None,
        inc_turns: int = 0,
        last_input_tokens: int | None = None,
        add_input_tokens: int = 0,
        add_output_tokens: int = 0,
        last_reset_reason: str | None = None,
    ) -> WorkerSession | None:
        now = utc_now()
        with self._tx() as conn:
            existing = conn.execute(
                "SELECT * FROM worker_sessions WHERE group_id = ? AND member_id = ?",
                (group_id, member_id),
            ).fetchone()
            current_epoch = int(existing["session_epoch"] or 0) if existing else 0
            # Strict CAS: stale runs from an older epoch must neither overwrite session/hash
            # nor advance last_seen_msg_id (which would swallow post-reset unread messages).
            if expected_epoch is not None and current_epoch != expected_epoch:
                return self.get_worker_session(group_id, member_id) if existing else None

            if keep_existing_session and existing:
                final_session = existing["native_session_id"]
            else:
                final_session = native_session_id

            if clear_hashes:
                final_header_hash = None
                final_ws_tree_hash = None
            else:
                final_header_hash = header_hash if header_hash is not None else (existing["header_hash"] if existing else None)
                final_ws_tree_hash = ws_tree_hash if ws_tree_hash is not None else (existing["ws_tree_hash"] if existing else None)

            if keep_existing_session and existing:
                final_harness = harness if harness is not None else existing["harness"]
                final_last_model = last_model if last_model is not None else existing["last_model"]
                final_workspace_path = workspace_path if workspace_path is not None else existing["workspace_path"]
            else:
                final_harness = harness
                final_last_model = last_model
                final_workspace_path = workspace_path

            final_reset_reason = (
                last_reset_reason
                if last_reset_reason is not None
                else (existing["last_reset_reason"] if existing else None)
            )
            final_reset_at = now if last_reset_reason is not None else (existing["last_reset_at"] if existing else None)

            conn.execute(
                """
                INSERT INTO worker_sessions
                    (group_id, member_id, native_session_id, last_seen_msg_id, context_mode,
                     header_hash, ws_tree_hash, session_epoch, harness, last_model, workspace_path,
                     turn_count, last_input_tokens, total_input_tokens, total_output_tokens,
                     last_reset_at, last_reset_reason, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id, member_id) DO UPDATE SET
                    native_session_id = excluded.native_session_id,
                    last_seen_msg_id = MAX(worker_sessions.last_seen_msg_id, excluded.last_seen_msg_id),
                    context_mode = excluded.context_mode,
                    header_hash = excluded.header_hash,
                    ws_tree_hash = excluded.ws_tree_hash,
                    harness = excluded.harness,
                    last_model = excluded.last_model,
                    workspace_path = excluded.workspace_path,
                    turn_count = worker_sessions.turn_count + excluded.turn_count,
                    last_input_tokens = excluded.last_input_tokens,
                    total_input_tokens = worker_sessions.total_input_tokens + excluded.total_input_tokens,
                    total_output_tokens = worker_sessions.total_output_tokens + excluded.total_output_tokens,
                    last_reset_at = excluded.last_reset_at,
                    last_reset_reason = excluded.last_reset_reason,
                    updated_at = excluded.updated_at
                """,
                (
                    group_id,
                    member_id,
                    final_session,
                    last_seen_msg_id,
                    context_mode,
                    final_header_hash,
                    final_ws_tree_hash,
                    current_epoch,
                    final_harness,
                    final_last_model,
                    final_workspace_path,
                    max(0, int(inc_turns or 0)),
                    (int(existing["last_input_tokens"]) if existing and last_input_tokens is None
                     else max(0, int(last_input_tokens or 0))),
                    max(0, int(add_input_tokens or 0)),
                    max(0, int(add_output_tokens or 0)),
                    final_reset_at,
                    final_reset_reason,
                    now,
                ),
            )
        return self.get_worker_session(group_id, member_id)  # type: ignore[return-value]

    def reset_member_session(self, group_id: str, member_id: str, *, reason: str = "manual") -> int:
        """Tombstone-reset a worker session by bumping session_epoch and clearing state."""
        now = utc_now()
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO worker_sessions
                    (group_id, member_id, native_session_id, last_seen_msg_id, context_mode,
                     header_hash, ws_tree_hash, session_epoch, harness, last_model, workspace_path,
                     turn_count, total_input_tokens, total_output_tokens,
                     last_reset_at, last_reset_reason, updated_at)
                VALUES (?, ?, NULL, 0, 'window', NULL, NULL, 1, NULL, NULL, NULL, 0, 0, 0, ?, ?, ?)
                ON CONFLICT(group_id, member_id) DO UPDATE SET
                    native_session_id = NULL,
                    last_seen_msg_id = 0, turn_count = 0, last_input_tokens = 0,
                    context_mode = 'window',
                    header_hash = NULL,
                    ws_tree_hash = NULL,
                    session_epoch = worker_sessions.session_epoch + 1,
                    harness = NULL,
                    last_model = NULL,
                    workspace_path = NULL,
                    last_reset_at = excluded.last_reset_at,
                    last_reset_reason = excluded.last_reset_reason,
                    updated_at = excluded.updated_at
                """,
                (group_id, member_id, now, reason, now),
            )
            row = conn.execute(
                "SELECT session_epoch FROM worker_sessions WHERE group_id = ? AND member_id = ?",
                (group_id, member_id),
            ).fetchone()
            return int(row["session_epoch"]) if row else 1

    def clear_stale_native_session(
        self,
        group_id: str,
        member_id: str,
        *,
        expected_epoch: int,
        reason: str = "session_invalid",
    ) -> bool:
        """Clear a broken native_session_id without wiping last_seen_msg_id (CAS on epoch)."""
        now = utc_now()
        with self._tx() as conn:
            cur = conn.execute(
                """
                UPDATE worker_sessions
                SET native_session_id = NULL, last_input_tokens = 0,
                    context_mode = 'window',
                    header_hash = NULL,
                    ws_tree_hash = NULL,
                    harness = NULL,
                    last_model = NULL,
                    workspace_path = NULL,
                    last_reset_at = ?,
                    last_reset_reason = ?,
                    updated_at = ?
                WHERE group_id = ? AND member_id = ? AND session_epoch = ?
                """,
                (now, reason, now, group_id, member_id, expected_epoch),
            )
            return cur.rowcount > 0

    def recover_orphan_runs(self, reason: str = "服务重启中断") -> list[dict[str, Any]]:
        """Mark queued/running runs left behind by a restart as failed (never kills PIDs)."""
        now = utc_now()
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT id, group_id, member_id, trigger_msg_id FROM runs "
                "WHERE status IN ('queued', 'running')"
            ).fetchall()
            for r in rows:
                conn.execute(
                    "UPDATE runs SET status = 'failed', error_summary = ?, finished_at = ? WHERE id = ?",
                    (reason, now, r["id"]),
                )
            return [dict(r) for r in rows]

    # ── Runs ─────────────────────────────────────────────────────────────────

    def _row_to_run(self, row: sqlite3.Row) -> RunRecord:
        return RunRecord(
            id=row["id"],
            group_id=row["group_id"],
            member_id=row["member_id"],
            trigger_msg_id=row["trigger_msg_id"],
            chain_id=row["chain_id"],
            hop=int(row["hop"]),
            model_used=row["model_used"],
            status=row["status"],
            prompt_meta=(PromptMeta.model_validate_json(row["prompt_meta_json"], strict=True).model_dump()
                         if row["prompt_meta_json"] else None),
            prompt_text=row["prompt_text"] or "",
            stdout_text=row["stdout_text"] or "",
            stderr_text=row["stderr_text"] or "",
            input_tokens=row["input_tokens"],
            output_tokens=row["output_tokens"],
            cache_read_tokens=row["cache_read_tokens"],
            duration_ms=row["duration_ms"],
            error_summary=row["error_summary"],
            retry_of_run_id=row["retry_of_run_id"],
            admin_review_hint=(
                row["admin_review_hint"] if "admin_review_hint" in row.keys() else None
            ),
            roundtable_hint=(row["roundtable_hint"] if "roundtable_hint" in row.keys() else None),
            pid=row["pid"],
            created_at=row["created_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
        )

    def create_run(
        self,
        *,
        group_id: str,
        member_id: str,
        trigger_msg_id: int | None,
        chain_id: str,
        hop: int,
        model_used: str | None = None,
        retry_of_run_id: str | None = None,
        admin_review_hint: str | None = None,
        roundtable_hint: str | None = None,
    ) -> RunRecord:
        run_id = f"run-{uuid.uuid4().hex[:10]}"
        now = utc_now()
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO runs
                    (id, group_id, member_id, trigger_msg_id, chain_id, hop, model_used,
                     status, retry_of_run_id, admin_review_hint, roundtable_hint, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)
                """,
                (
                    run_id, group_id, member_id, trigger_msg_id, chain_id, hop, model_used,
                    retry_of_run_id, admin_review_hint, roundtable_hint, now,
                ),
            )
        return self.get_run(run_id)  # type: ignore[return-value]

    def record_prompt_meta(self, run_id: str, meta: PromptMeta, pid: int | None = None) -> bool:
        # Compare and advance atomically, including cancellation by another writer.
        with self._tx() as conn:
            result = conn.execute(
                """UPDATE runs SET prompt_meta_json=?, pid=COALESCE(?,pid)
                   WHERE id=? AND status NOT IN ('succeeded','failed','timeout','cancelled')
                   AND CASE json_extract(prompt_meta_json, '$.stage')
                       WHEN 'started' THEN 2 WHEN 'argv_built' THEN 1 ELSE 0 END <= ?""",
                (meta.model_dump_json(), pid, run_id, STAGES.index(meta.stage)),
            )
            return result.rowcount == 1

    def update_run(
        self,
        run_id: str,
        *,
        status: RunStatus | None = None,
        model_used: str | None = None,
        prompt_text: str | None = None,
        stdout_text: str | None = None,
        stderr_text: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cache_read_tokens: int | None = None,
        duration_ms: int | None = None,
        error_summary: str | None = None,
        pid: int | None = None,
        started_at: str | None = None,
        finished_at: str | None = None,
    ) -> RunRecord | None:
        fields: list[str] = []
        params: list[Any] = []
        prompt_text = self._redact_text(prompt_text)
        stdout_text = self._redact_text(stdout_text)
        stderr_text = self._redact_text(stderr_text)
        error_summary = self._redact_text(error_summary)
        mapping = {
            "status": status,
            "model_used": model_used,
            "prompt_text": prompt_text,
            "stdout_text": stdout_text,
            "stderr_text": stderr_text,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_tokens": cache_read_tokens,
            "duration_ms": duration_ms,
            "error_summary": error_summary,
            "pid": pid,
            "started_at": started_at,
            "finished_at": finished_at,
        }
        for key, value in mapping.items():
            if value is not None:
                fields.append(f"{key} = ?")
                params.append(value)
        if not fields:
            return self.get_run(run_id)
        params.append(run_id)
        with self._tx() as conn:
            conn.execute(f"UPDATE runs SET {', '.join(fields)} WHERE id = ?", params)
        return self.get_run(run_id)

    def get_run(self, run_id: str) -> RunRecord | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            return self._row_to_run(row) if row else None

    def recent_failed_jobs(self, group_id: str) -> list[tuple]:
        with self._lock:
            return [tuple(r) for r in self._conn.execute(
                """SELECT id,member_id,status,trigger_msg_id FROM runs
                   WHERE group_id=? AND trigger_msg_id>? AND status IN ('failed','timeout')
                   ORDER BY rowid DESC LIMIT 5""",
                (group_id,self.context_floor(group_id)),
            )]

    def has_live_successor(self, group_id: str, run_id: str) -> bool:
        with self._lock:
            return self._conn.execute(
                """SELECT 1 FROM runs WHERE group_id=? AND retry_of_run_id=?
                   AND status IN ('queued','running','succeeded') LIMIT 1""",
                (group_id,run_id),
            ).fetchone() is not None

    def find_active_run(self, group_id: str, member_id: str, trigger_msg_id: int | None) -> RunRecord | None:
        """Return an active (queued or running) run for the same group, member, and trigger message."""
        with self._lock:
            if trigger_msg_id is None:
                row = self._conn.execute(
                    """
                    SELECT * FROM runs
                    WHERE group_id = ? AND member_id = ? AND trigger_msg_id IS NULL
                      AND status IN ('queued', 'running')
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (group_id, member_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT * FROM runs
                    WHERE group_id = ? AND member_id = ? AND trigger_msg_id = ?
                      AND status IN ('queued', 'running')
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (group_id, member_id, trigger_msg_id),
                ).fetchone()
            return self._row_to_run(row) if row else None

    def runs_for_dispatch(self, group_id: str, trigger_msg_id: int, chain_id: str) -> list[RunRecord]:
        """Recover only tasks created by this POST, even if scheduling stopped midway."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM runs WHERE group_id = ? AND trigger_msg_id = ? "
                "AND chain_id = ? AND retry_of_run_id IS NULL ORDER BY rowid",
                (group_id, trigger_msg_id, chain_id),
            ).fetchall()
            return [self._row_to_run(row) for row in rows]

    def list_runs(self, group_id: str, *, limit: int = 80) -> list[RunRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM runs WHERE group_id = ? ORDER BY created_at DESC LIMIT ?",
                (group_id, limit),
            ).fetchall()
            return [self._row_to_run(r) for r in rows]

    # ── Export / Import ──────────────────────────────────────────────────────

    # ── Credential Vault (never included in group export bundles) ────────────

    @staticmethod
    def _vault_row_to_dict(row: sqlite3.Row, *, include_secret: bool = False) -> dict[str, Any]:
        try:
            scope = json.loads(row["scope_json"] or "{}")
        except Exception:
            scope = {}
        try:
            meta = json.loads(row["meta_json"] or "{}")
        except Exception:
            meta = {}
        out: dict[str, Any] = {
            "id": row["id"],
            "alias": row["alias"],
            "kind": row["kind"],
            "scope": scope if isinstance(scope, dict) else {},
            "meta": meta if isinstance(meta, dict) else {},
            "enabled": bool(row["enabled"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if include_secret:
            out["secret_cipher"] = row["secret_cipher"]
        return out

    def create_vault_item(
        self,
        *,
        item_id: str,
        alias: str,
        kind: str,
        scope: dict[str, Any],
        meta: dict[str, Any],
        secret_cipher: str,
        enabled: bool = True,
    ) -> dict[str, Any]:
        now = utc_now()
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO vault_items
                    (id, alias, kind, scope_json, meta_json, secret_cipher, enabled, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id, alias, kind, _json_dumps(scope), _json_dumps(meta),
                    secret_cipher, 1 if enabled else 0, now, now,
                ),
            )
        return self.get_vault_item(item_id) or {}

    def get_vault_item(self, item_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM vault_items WHERE id = ?", (item_id,)
            ).fetchone()
        return self._vault_row_to_dict(row, include_secret=True) if row else None

    def get_vault_item_by_alias(self, alias: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM vault_items WHERE alias = ?", (alias,)
            ).fetchone()
        return self._vault_row_to_dict(row, include_secret=True) if row else None

    def list_vault_items(self, *, include_secret: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM vault_items ORDER BY alias").fetchall()
        return [self._vault_row_to_dict(r, include_secret=include_secret) for r in rows]

    def update_vault_item(self, item_id: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        if not self.get_vault_item(item_id):
            return None
        mapping: dict[str, Any] = {}
        if "alias" in fields:
            mapping["alias"] = str(fields["alias"])
        if "kind" in fields:
            mapping["kind"] = str(fields["kind"])
        if "scope" in fields:
            mapping["scope_json"] = _json_dumps(fields["scope"])
        if "meta" in fields:
            mapping["meta_json"] = _json_dumps(fields["meta"])
        if "secret_cipher" in fields:
            mapping["secret_cipher"] = str(fields["secret_cipher"])
        if "enabled" in fields:
            mapping["enabled"] = 1 if fields["enabled"] else 0
        if not mapping:
            return self.get_vault_item(item_id)
        mapping["updated_at"] = utc_now()
        sets = ", ".join(f"{k} = ?" for k in mapping)
        params = list(mapping.values()) + [item_id]
        with self._tx() as conn:
            conn.execute(f"UPDATE vault_items SET {sets} WHERE id = ?", params)
        return self.get_vault_item(item_id)

    def delete_vault_item(self, item_id: str) -> bool:
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM vault_items WHERE id = ?", (item_id,))
            return cur.rowcount > 0

    def append_vault_audit(
        self,
        *,
        item_id: str | None,
        item_alias: str | None,
        actor: str,
        action: str,
        result: str,
        detail: dict[str, Any] | None = None,
        max_rows: int = 2000,
    ) -> None:
        now = utc_now()
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO vault_audit (ts, item_id, item_alias, actor, action, result, detail_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (now, item_id, item_alias, actor, action, result, _json_dumps(detail or {})),
            )
            row = conn.execute("SELECT MAX(id) AS mx FROM vault_audit").fetchone()
            max_id = int(row["mx"]) if row and row["mx"] is not None else 0
            if max_id > max_rows:
                conn.execute("DELETE FROM vault_audit WHERE id <= ?", (max_id - max_rows,))

    def list_vault_audit(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM vault_audit ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                detail = json.loads(row["detail_json"] or "{}")
            except Exception:
                detail = {}
            out.append({
                "id": int(row["id"]),
                "ts": row["ts"],
                "item_id": row["item_id"],
                "item_alias": row["item_alias"],
                "actor": row["actor"],
                "action": row["action"],
                "result": row["result"],
                "detail": detail if isinstance(detail, dict) else {},
            })
        return out

    @staticmethod
    def _export_attachment_dict(att: Attachment) -> dict[str, Any]:
        """Whitelist export metadata: never leak server paths or extracted content."""
        return {
            "id": att.id,
            "group_id": att.group_id,
            "message_id": att.message_id,
            "source_type": att.source_type,
            "sha256": att.sha256,
            "original_name": att.original_name,
            "mime_type": att.mime_type,
            "size_bytes": att.size_bytes,
            "parse_status": att.parse_status,
            "parser_used": att.parser_used,
            "created_at": att.created_at,
        }

    def export_group_bundle(self, group_id: str) -> dict[str, Any] | None:
        group = self.get_group(group_id)
        if not group:
            return None
        safe_atts = [
            a for a in self.list_group_attachments(group_id)
            if a.source_type != "local_ref"
        ]
        safe_messages: list[dict[str, Any]] = []
        for m in self.list_messages(group_id, limit=10000):
            md = m.model_dump()
            md["attachments"] = [
                self._export_attachment_dict(a)
                for a in m.attachments
                if a.source_type != "local_ref"
            ]
            safe_messages.append(md)
        return {
            "schema_version": 1,
            "exported_at": utc_now(),
            "group": group.model_dump(),
            "context_floor": self.context_floor(group_id),
            "speech_window": self.get_setting("speech-window:" + group_id),
            "thread": self.thread_info(group_id),
            "members": [m.model_dump() for m in self.list_group_members(group_id)],
            "messages": safe_messages,
            "attachments": [self._export_attachment_dict(a) for a in safe_atts],
            "runs": [r.model_dump() for r in self.list_runs(group_id, limit=500)],
        }

    def import_group_bundle(self, bundle: dict[str, Any]) -> Group:
        grp_raw = bundle.get("group") or {}
        new_id = f"grp-{uuid.uuid4().hex[:8]}"
        raw_trigger = grp_raw.get("trigger_mode")
        trigger_mode = raw_trigger if raw_trigger in ("smart", "mention", "all") else "smart"
        raw_access = grp_raw.get("access_mode")
        access_mode = raw_access if raw_access in ("readonly", "workspace_write", "full_access") else "readonly"
        raw_admin_mode = grp_raw.get("admin_mode")
        admin_mode: AdminMode = raw_admin_mode if raw_admin_mode in ("proactive", "light") else "proactive"
        safe_avatar_url = _is_safe_imported_avatar_url(grp_raw.get("avatar_url"))
        roster = bundle.get("members", [])
        if not isinstance(roster, list) or not all(isinstance(m, dict) for m in roster):
            raise ValueError("成员列表格式错误")
        ids = [m["id"] for m in roster if isinstance(m.get("id"), str) and self.get_member(m["id"])]
        def option(key, choices):
            value = grp_raw.get(key)
            return value if type(value) is int and value in choices else 0
        group = self.create_group(
            GroupCreate(
                name=f"{grp_raw.get('name', '导入的群聊')} (导入)",
                announcement=grp_raw.get("announcement") or "",
                workspace_path=grp_raw.get("workspace_path"),
                trigger_mode=trigger_mode,
                access_mode=access_mode,
                max_relay_hops=int(grp_raw.get("max_relay_hops") or 6),
                rp_mode=grp_raw.get("rp_mode") or "light",
                member_ids=ids if "members" in bundle else None,
                avatar_url=safe_avatar_url,
                admin_mode=admin_mode,
            ),
            group_id=new_id,
        )
        raw_admin_id = grp_raw.get("admin_member_id")
        if (
            isinstance(raw_admin_id, str)
            and raw_admin_id.strip()
            and self.get_member(raw_admin_id.strip()) is not None
            and self.get_member_view(new_id, raw_admin_id.strip()) is not None
        ):
            self.update_group(new_id, GroupUpdate(admin_member_id=raw_admin_id.strip()))
        if grp_raw.get("summary"):
            self.update_group(new_id, GroupUpdate(summary=grp_raw["summary"]))
        paused_val = 1 if grp_raw.get("paused") else 0
        relay_offset_val = int(grp_raw.get("relay_hop_offset") or 0)
        raw_goal = grp_raw.get("active_goal")
        imp_active_goal = raw_goal.strip() or None if isinstance(raw_goal, str) else None
        raw_goal_status = grp_raw.get("goal_status")
        imp_goal_status = raw_goal_status if raw_goal_status in _VALID_GOAL_STATUSES else "idle"
        imp_goal_round = max(0, int(grp_raw.get("goal_round") or 0))
        imp_goal_max_rounds = max(1, min(2000, int(grp_raw.get("goal_max_rounds") or 120)))
        imp_goal_summary = str(grp_raw.get("goal_summary") or "")
        with self._tx() as conn:
            conn.execute(
                """
                UPDATE groups
                SET paused = ?, relay_hop_offset = ?,
                    active_goal = ?, goal_status = ?, goal_round = ?,
                    goal_max_rounds = ?, goal_summary = ?,
                    plan_mode=?, stall_minutes=?, auto_extend_limit=?, goal_extensions=?, relay_extensions=?
                WHERE id = ?
                """,
                (
                    paused_val,
                    relay_offset_val,
                    imp_active_goal,
                    imp_goal_status,
                    imp_goal_round,
                    imp_goal_max_rounds,
                    imp_goal_summary,
                    int(grp_raw.get("plan_mode") is True), option("stall_minutes", (10,15,30,60)),
                    option("auto_extend_limit", range(4)), option("goal_extensions", range(4)),
                    option("relay_extensions", range(4)),
                    new_id,
                ),
            )

        # Restore per-group overrides if members exist
        for m in roster:
            mid = m.get("id")
            if mid in ids:
                self.update_group_member_override(
                    new_id,
                    mid,
                    GroupMemberOverrideUpdate(
                        model_override=m.get("model_override"),
                        role_override=m.get("role_override"),
                        title_override=m.get("title_override"),
                        enabled_override=m.get("enabled_override"),
                    ),
                )

        data_root = self.db_path.parent
        old_to_new_att: dict[str, str] = {}
        for att in bundle.get("attachments", []):
            old_id = att.get("id")
            new_att_id = f"att-{uuid.uuid4().hex[:10]}"
            raw_storage = str(att.get("storage_path") or "")
            raw_thumb = att.get("thumb_path")
            safe_storage = raw_storage if _is_path_within(raw_storage, data_root) else ""
            safe_thumb = (
                str(raw_thumb)
                if (isinstance(raw_thumb, str) and _is_path_within(raw_thumb, data_root))
                else None
            )
            parse_status = att.get("parse_status", "metadata_only") if safe_storage else "metadata_only"
            new_att = Attachment(
                id=new_att_id,
                group_id=new_id,
                message_id=None,
                source_type=att.get("source_type", "local_ref"),
                sha256=att.get("sha256", ""),
                original_name=att.get("original_name", "file"),
                mime_type=att.get("mime_type", "application/octet-stream"),
                size_bytes=int(att.get("size_bytes", 0)),
                storage_path=safe_storage,
                thumb_path=safe_thumb,
                parse_status=parse_status,
                parser_used=att.get("parser_used", "import"),
                extracted_text=att.get("extracted_text", ""),
                extracted_meta=att.get("extracted_meta", {}),
                created_at=att.get("created_at", utc_now()),
            )
            self.create_attachment(new_att)
            if old_id:
                old_to_new_att[old_id] = new_att_id

        old_to_new_msg: dict[int, int] = {}
        for msg in bundle.get("messages", []):
            old_reply = msg.get("reply_to_id")
            new_reply = old_to_new_msg.get(old_reply) if old_reply is not None else None
            att_ids = [old_to_new_att[a["id"]] for a in msg.get("attachments", []) if a.get("id") in old_to_new_att]
            created = self.append_message(
                group_id=new_id,
                sender_id=msg.get("sender_id", "user"),
                sender_type=msg.get("sender_type", "human"),
                msg_type=msg.get("msg_type", "chat"),
                content=msg.get("content", ""),
                mentions=msg.get("mentions", []),
                reply_to_id=new_reply,
                attachment_ids=att_ids,
                chain_id=msg.get("chain_id", f"imp-{uuid.uuid4().hex[:8]}"),
                hop=int(msg.get("hop", 0)),
                metadata={k:v for k,v in (msg.get("metadata") or {}).items()
                          if k not in ("auto_dispatch", "deferred_dispatch")},
                created_at=msg.get("created_at"),
            )
            is_deleted = bool(msg.get("deleted"))
            edited_at = msg.get("edited_at")
            if is_deleted or edited_at is not None:
                with self._tx() as conn:
                    conn.execute(
                        "UPDATE messages SET deleted = ?, pinned = ?, edited_at = ? WHERE id = ?",
                        (1 if is_deleted else 0, 0 if is_deleted else (1 if msg.get("pinned") else 0), edited_at, created.id),
                    )
            elif msg.get("pinned"):
                self.set_message_pinned(created.id, True)
            if isinstance(msg.get("id"), int):
                old_to_new_msg[msg["id"]] = created.id

        # Restore boundaries against the new message IDs, never the source DB's IDs.
        floor = bundle.get("context_floor")
        if type(floor) is not int:
            floor = max((m["id"] for m in bundle.get("messages", [])
                         if type(m.get("id")) is int and m.get("sender_type") == "system"
                         and m.get("content") == "已清空上下文 · 从这里开始新对话"), default=0)
        def mapped(boundary):
            return max((new for old,new in old_to_new_msg.items() if old <= boundary), default=0)
        marker = mapped(floor)
        summary_id = grp_raw.get("summary_upto_msg_id")
        upto = mapped(summary_id) if type(summary_id) is int else 0
        with self._tx() as conn:
            if marker:
                conn.execute("INSERT OR REPLACE INTO kv_settings(key,value) VALUES (?,?)",
                             ("context-floor:" + new_id, str(marker)))
            conn.execute("UPDATE groups SET summary_upto_msg_id=? WHERE id=?", (max(marker, upto), new_id))
        seconds = bundle.get("speech_window")
        if type(seconds) is int and seconds in (0,2,5,10,20,30):
            self.set_setting("speech-window:" + new_id, seconds)
        thread = bundle.get("thread")
        if isinstance(thread, dict) and isinstance(thread.get("title"), str) and thread["title"].strip():
            self.edit_thread(new_id, {"title": thread["title"].strip()[:60], "pinned": thread.get("pinned") is True})
            if not thread.get("manual"):
                with self._tx() as conn:
                    conn.execute("UPDATE conversations SET stage=2 WHERE id=?", (new_id,))
        return self.get_group(new_id) or group
