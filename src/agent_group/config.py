"""Configuration, dynamic executable discovery, and path helpers."""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

IS_FROZEN = bool(getattr(sys, "frozen", False))
PROJECT_ROOT = Path(sys.executable).resolve().parent if IS_FROZEN else Path(__file__).resolve().parents[2]
BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", PROJECT_ROOT)) if IS_FROZEN else PROJECT_ROOT


def _resolve_resource_path(relative: str) -> Path:
    """Prefer writable/overridable path beside the executable, then bundled _MEIPASS."""
    external = PROJECT_ROOT / relative
    if external.exists():
        return external
    return BUNDLE_ROOT / relative


DEFAULT_DATA_DIR = PROJECT_ROOT / "data"
DEFAULT_DB_PATH = DEFAULT_DATA_DIR / "group.db"
DEFAULT_FILES_DIR = DEFAULT_DATA_DIR / "files"
DEFAULT_THUMBS_DIR = DEFAULT_DATA_DIR / "thumbs"

DEFAULT_GLOBAL_CONCURRENCY = 6
MIN_GLOBAL_CONCURRENCY = 1
MAX_GLOBAL_CONCURRENCY = 32


def clamp_global_concurrency(value: object, default: int = DEFAULT_GLOBAL_CONCURRENCY) -> int:
    """Clamp a global concurrency value into the supported 1..32 range."""
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        number = default
    return max(MIN_GLOBAL_CONCURRENCY, min(MAX_GLOBAL_CONCURRENCY, number))


def env_global_concurrency() -> int:
    raw = os.environ.get("AGENT_GROUP_GLOBAL_CONCURRENCY")
    if raw is None or not str(raw).strip():
        return DEFAULT_GLOBAL_CONCURRENCY
    return clamp_global_concurrency(raw)
DEFAULT_CONFIG_PATH = _resolve_resource_path("config/members.default.yaml")
DEFAULT_WEB_DIR = _resolve_resource_path("web")


@dataclass(slots=True)
class AppSettings:
    host: str = "127.0.0.1"
    port: int = 8787
    data_dir: Path = field(default_factory=lambda: DEFAULT_DATA_DIR)
    config_path: Path = field(default_factory=lambda: DEFAULT_CONFIG_PATH)
    web_dir: Path = field(default_factory=lambda: DEFAULT_WEB_DIR)
    global_concurrency: int = field(default_factory=env_global_concurrency)
    default_timeout_sec: int = 28800  # 8h: long-running tasks are the norm
    auto_summary_enabled: bool = True
    auto_compact_enabled: bool = True
    # "Natural conversation" auto-batching: wait for a quiet window after each human
    # message, extend while the user is actively typing, but never hold longer than the cap.
    auto_debounce_ms: int = 10000
    auto_max_wait_ms: int = 120000
    typing_hold_ms: int = 1200
    summary_char_budget: int = 24000
    summary_message_budget: int = 50
    compact_input_tokens: int = 80000
    compact_fallback_turns: int = 25
    default_max_relay_hops: int = 6
    max_upload_bytes: int = 50 * 1024 * 1024  # 50 MB
    max_extract_chars: int = 16000  # smart head/tail slice budget per file
    vault_admin_token: str = field(
        default_factory=lambda: os.environ.get("AGENT_GROUP_VAULT_ADMIN_TOKEN", "")
    )

    @property
    def db_path(self) -> Path:
        return self.data_dir / "group.db"

    @property
    def files_dir(self) -> Path:
        return self.data_dir / "files"

    @property
    def thumbs_dir(self) -> Path:
        return self.data_dir / "thumbs"

    @property
    def runtime_dir(self) -> Path:
        return self.data_dir / "runtime"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.files_dir.mkdir(parents=True, exist_ok=True)
        self.thumbs_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)


def load_default_members(config_path: Path = DEFAULT_CONFIG_PATH) -> list[dict[str, Any]]:
    if not config_path.exists():
        return []
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    members = raw.get("members", [])
    return [m for m in members if isinstance(m, dict) and m.get("id")]


def discover_codex_exe() -> str | None:
    """Dynamically find the latest installed codex.exe (survives hash-dir updates)."""
    env_override = os.environ.get("AGENT_GROUP_CODEX_BIN")
    if env_override and Path(env_override).is_file():
        return env_override

    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        codex_bin_root = Path(local_app) / "OpenAI" / "Codex" / "bin"
        if codex_bin_root.is_dir():
            candidates = list(codex_bin_root.glob("*/codex.exe"))
            if candidates:
                candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                return str(candidates[0])

    sandbox_bin = Path.home() / ".codex" / ".sandbox-bin" / "codex.exe"
    if sandbox_bin.is_file():
        return str(sandbox_bin)

    return shutil.which("codex")


def discover_agy_exe() -> str | None:
    env_override = os.environ.get("AGENT_GROUP_AGY_BIN")
    if env_override and Path(env_override).is_file():
        return env_override
    found = shutil.which("agy")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidate = Path(local_app) / "agy" / "bin" / "agy.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def discover_dsh_command() -> list[str] | None:
    """Return argv prefix to invoke @deepseek-ai/dsh cleanly without PowerShell shim overhead."""
    env_override = os.environ.get("AGENT_GROUP_DSH_JS")
    if env_override and Path(env_override).is_file():
        node = shutil.which("node") or "node"
        return [node, env_override]

    appdata = os.environ.get("APPDATA")
    if appdata:
        js_entry = Path(appdata) / "npm" / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js"
        if js_entry.is_file():
            node = shutil.which("node")
            if node:
                return [node, str(js_entry)]

    dsh_cmd = shutil.which("dsh.cmd") or shutil.which("dsh")
    if dsh_cmd:
        return [dsh_cmd]
    return None


def discover_qoder_cli_exe() -> str | None:
    env_override = os.environ.get("AGENT_GROUP_QODER_CLI_BIN")
    if env_override and Path(env_override).is_file():
        return env_override
    found = shutil.which("qoderclicn")
    if found:
        return found
    user_bin = Path.home() / ".qoder-cn" / "bin" / "qoderclicn" / "qoderclicn.exe"
    if user_bin.is_file():
        return str(user_bin)
    # Prefer the CN client when both editions exist. Do not launch shell wrappers.
    found = shutil.which("qodercli.exe" if os.name == "nt" else "qodercli")
    if found:
        return found
    intl = Path.home() / ".qoder" / "bin" / "qodercli" / "qodercli.exe"
    return str(intl) if intl.is_file() else None
