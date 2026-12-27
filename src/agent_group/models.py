"""Pydantic data contracts for agent-group."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, StrictInt, computed_field

SenderType = Literal["human", "agent", "system", "error"]
MsgType = Literal["chat", "system", "error", "dispatch", "summary"]
AdapterType = Literal["cli_worker", "mcp_live"]
Harness = Literal["agy", "dsh", "codex", "qoder_cli", "openai_compat", "mcp_live"]
RunStatus = Literal["queued", "running", "succeeded", "failed", "timeout", "cancelled"]
ContextMode = Literal["resume", "window"]
RpMode = Literal["off", "light", "rich"]
TriggerMode = Literal["smart", "mention", "all"]
AccessMode = Literal["readonly", "workspace_write", "full_access"]
AdminMode = Literal["proactive", "light"]
GoalStatus = Literal["idle", "running", "waiting_user", "paused", "done"]


class OwnerProfile(BaseModel):
    display_name: str = "群主"
    avatar_text: str = "主"
    color: str = "#0099ff"
    avatar_url: str | None = None


class OwnerProfileUpdate(BaseModel):
    display_name: str | None = Field(default=None, max_length=60)
    avatar_text: str | None = Field(default=None, max_length=8)
    color: str | None = Field(default=None, max_length=32)
    avatar_url: str | None = None


class GroupAdminUpdate(BaseModel):
    member_id: str | None = None
    admin_mode: AdminMode | None = None


class GoalCreate(BaseModel):
    goal: str = Field(..., min_length=1)
    max_rounds: int = Field(default=120, ge=1, le=2000)
    admin_member_id: str | None = None


class GoalControl(BaseModel):
    action: Literal["pause", "resume", "done", "clear", "extend"]
    add_rounds: int = Field(default=60, ge=1, le=2000)


class Group(BaseModel):
    # Only set on the scheduler’s transient, restricted view. Never persisted or exported.
    control_source_mode: AccessMode | None = Field(default=None, exclude=True)
    id: str
    name: str
    announcement: str = ""
    workspace_path: str | None = None
    read_only: bool = True
    trigger_mode: TriggerMode = "smart"
    access_mode: AccessMode = "readonly"
    max_relay_hops: int = 6
    relay_hop_offset: int = 0  # increased by "+6" continue action
    plan_mode: bool = False
    stall_minutes: int = 0
    auto_extend_limit: int = 0
    relay_extensions: int = 0
    goal_extensions: int = 0
    paused: bool = False
    paused_trigger_msg_id: int | None = None
    relay_hop: int = 0  # derived: max hop reached in the current relay chain
    rp_mode: RpMode = "light"
    summary: str = ""
    summary_upto_msg_id: int = 0
    avatar_url: str | None = None
    admin_member_id: str | None = None
    admin_mode: AdminMode = "proactive"
    active_goal: str | None = None
    goal_status: GoalStatus = "idle"
    goal_round: int = 0
    goal_max_rounds: int = 120
    goal_summary: str = ""
    goal_epoch: int = 0
    goal_nudge_count: int = 0
    pending_action_json: str | None = None
    admin_converged: bool = False
    created_at: str
    updated_at: str

    @computed_field
    @property
    def pause_reason(self) -> Literal["none", "manual", "hop_limit", "waiting_user", "goal_paused"]:
        """Why relay is paused; derived so every group payload/SSE carries it without a schema change."""
        if not self.paused:
            return "none"
        if self.goal_status == "waiting_user":
            return "waiting_user"
        if self.goal_status == "paused":
            return "goal_paused"
        if self.paused_trigger_msg_id is not None:
            return "hop_limit"
        return "manual"


class GroupCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    announcement: str = ""
    workspace_path: str | None = None
    trigger_mode: TriggerMode = "smart"
    access_mode: AccessMode = "readonly"
    max_relay_hops: int = Field(default=6, ge=1, le=50)
    rp_mode: RpMode = "light"
    avatar_url: str | None = None
    admin_member_id: str | None = None
    admin_mode: AdminMode = "proactive"
    member_ids: list[str] | None = None


class GroupUpdate(BaseModel):
    stall_minutes: Literal[0, 10, 15, 30, 60] | None = None
    auto_extend_limit: StrictInt | None = Field(default=None, ge=0, le=3)
    name: str | None = Field(default=None, min_length=1, max_length=120)
    announcement: str | None = None
    workspace_path: str | None = None
    trigger_mode: TriggerMode | None = None
    access_mode: AccessMode | None = None
    max_relay_hops: int | None = Field(default=None, ge=1, le=50)
    paused: bool | None = None
    rp_mode: RpMode | None = None
    summary: str | None = None
    avatar_url: str | None = None
    admin_member_id: str | None = None
    admin_mode: AdminMode | None = None


class Member(BaseModel):
    id: str
    display_name: str
    group_title: str = "群友"
    adapter_type: AdapterType = "cli_worker"
    harness: str
    color: str = "#4f8cff"
    avatar_text: str = "AI"
    avatar_url: str | None = None
    role_prompt: str = ""
    model: str | None = None
    api_base: str | None = None
    api_key_env: str | None = None
    enabled: bool = True
    timeout_sec: int = 28800


class MemberCreate(BaseModel):
    id: str
    display_name: str = Field(..., min_length=1, max_length=60)
    group_title: str = "群友"
    adapter_type: AdapterType = "cli_worker"
    harness: Harness
    color: str = "#4f8cff"
    avatar_text: str = "AI"
    avatar_url: str | None = None
    role_prompt: str = ""
    model: str | None = None
    api_base: str | None = None
    api_key_env: str | None = None
    enabled: bool = True
    timeout_sec: int = Field(default=28800, ge=10, le=86400)


class MemberCloneRequest(BaseModel):
    new_id: str
    display_name: str | None = None
    group_title: str | None = None
    model: str | None = None
    role_prompt: str | None = None


class MemberView(Member):
    """Member merged with per-group overrides and live runtime status."""

    group_id: str | None = None
    model_override: str | None = None
    role_override: str | None = None
    title_override: str | None = None
    enabled_override: bool | None = None
    effective_model: str | None = None
    effective_role_prompt: str = ""
    effective_group_title: str = "群友"
    effective_enabled: bool = True
    runtime_status: str = "idle"  # idle | queued | running | error | unavailable
    active_run_id: str | None = None
    unread_count: int = 0
    native_session_id: str | None = None
    last_seen_msg_id: int = 0
    context_mode: ContextMode = "window"
    session_epoch: int = 0
    turn_count: int = 0


class MemberUpdate(BaseModel):
    display_name: str | None = None
    group_title: str | None = None
    adapter_type: AdapterType | None = None
    harness: str | None = None
    color: str | None = None
    avatar_text: str | None = None
    avatar_url: str | None = None
    role_prompt: str | None = None
    model: str | None = None
    clear_model: bool = False
    api_base: str | None = None
    clear_api_base: bool = False
    api_key_env: str | None = None
    clear_api_key_env: bool = False
    enabled: bool | None = None
    timeout_sec: int | None = Field(default=None, ge=10, le=86400)


class GroupMemberOverrideUpdate(BaseModel):
    model_override: str | None = None
    clear_model_override: bool = False
    role_override: str | None = None
    clear_role_override: bool = False
    title_override: str | None = None
    clear_title_override: bool = False
    enabled_override: bool | None = None
    clear_enabled_override: bool = False


class Attachment(BaseModel):
    id: str
    group_id: str
    message_id: int | None = None
    source_type: Literal["upload", "local_ref"] = "upload"
    sha256: str = ""
    original_name: str
    mime_type: str = "application/octet-stream"
    size_bytes: int = 0
    storage_path: str
    thumb_path: str | None = None
    parse_status: str = "ok"  # ok | partial | scanned_pdf | metadata_only | missing | error
    parser_used: str = ""
    extracted_text: str = ""
    extracted_meta: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class Message(BaseModel):
    id: int
    group_id: str
    sender_id: str
    sender_type: SenderType = "human"
    msg_type: MsgType = "chat"
    content: str
    mentions: list[str] = Field(default_factory=list)
    reply_to_id: int | None = None
    reply_to_preview: dict[str, Any] | None = None
    pinned: bool = False
    edited_at: str | None = None
    deleted: bool = False
    chain_id: str
    hop: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)
    attachments: list[Attachment] = Field(default_factory=list)
    created_at: str


class MessageCreate(BaseModel):
    expected_plan_mode: bool | None = None
    sender_id: str = "user"
    sender_type: SenderType = "human"
    msg_type: MsgType = "chat"
    content: str = ""
    reply_to_id: int | None = None
    attachment_ids: list[str] = Field(default_factory=list)
    local_file_paths: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    defer_dispatch: bool = False  # "continuous speech": persist + show, dispatch later as one batch
    auto_dispatch: bool = False  # human chat: server-side debounce batch (auto claims only)


class MessageUpdate(BaseModel):
    content: str = Field(..., min_length=1)


class SettingsUpdate(BaseModel):
    global_concurrency: StrictInt = Field(..., ge=1, le=32)


class RunRecord(BaseModel):
    id: str
    group_id: str
    member_id: str
    trigger_msg_id: int | None = None
    chain_id: str
    hop: int = 0
    model_used: str | None = None
    status: RunStatus = "queued"
    prompt_meta: dict[str, Any] | None = None
    prompt_text: str = ""
    stdout_text: str = ""
    stderr_text: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    duration_ms: int | None = None
    error_summary: str | None = None
    retry_of_run_id: str | None = None
    admin_review_hint: str | None = None
    roundtable_hint: str | None = None
    pid: int | None = None
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None


class WorkerSession(BaseModel):
    group_id: str
    member_id: str
    native_session_id: str | None = None
    last_seen_msg_id: int = 0
    context_mode: ContextMode = "window"
    header_hash: str | None = None
    ws_tree_hash: str | None = None
    session_epoch: int = 0
    harness: str | None = None
    last_model: str | None = None
    workspace_path: str | None = None
    turn_count: int = 0
    last_input_tokens: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    last_reset_at: str | None = None
    last_reset_reason: str | None = None
    updated_at: str


class ModelOption(BaseModel):
    id: str
    label: str
    source: str = "discovered"
    group: str | None = None


class AdapterHealth(BaseModel):
    harness: str
    available: bool
    binary_path: str | None = None
    version: str | None = None
    mode: str = "cli_worker"
    detail: str = ""
    models: list[ModelOption] = Field(default_factory=list)
