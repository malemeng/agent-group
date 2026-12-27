"""Dynamic model discovery for agy, codex, dsh, and qoder."""

from __future__ import annotations

import json
import re
import threading
import time
import subprocess
from pathlib import Path

import yaml

from ..config import discover_agy_exe, discover_dsh_command, discover_qoder_cli_exe
from .base import build_child_env
from ..models import ModelOption


class _DshSafeLoader(yaml.SafeLoader):
    """SafeLoader that ignores DSH custom YAML tags such as `!!js`."""


_DshSafeLoader.add_multi_constructor("tag:yaml.org,2002:", lambda loader, suffix, node: None)
_DshSafeLoader.add_multi_constructor("!", lambda loader, suffix, node: None)


def list_codex_models() -> list[ModelOption]:
    cache = Path.home() / ".codex" / "models_cache.json"
    if not cache.exists():
        return []
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
        out: list[ModelOption] = []
        for item in data.get("models", []):
            slug = item.get("slug")
            if slug:
                label = item.get("display_name") or slug
                out.append(ModelOption(id=str(slug), label=str(label), source="codex-cache"))
        return out
    except Exception:
        return []


_EXCLUDED_DSH_IDS: frozenset[str] = frozenset({
    "web-search-deepseek",
    "llm-deepseek",
    "llm-deepseek-account",
})
_EXCLUDED_DSH_PREFIXES: tuple[str, ...] = ("web-search-", "llm-")
_AGY_SKIP_PREFIXES: tuple[str, ...] = (
    "available",
    "usage",
    "model",
    "error",
    "warning",
    "fetching",
)


def _is_excluded_dsh_id(model_id: str) -> bool:
    low = model_id.lower()
    return low in _EXCLUDED_DSH_IDS or low.startswith(_EXCLUDED_DSH_PREFIXES)


def list_agy_models() -> list[ModelOption]:
    agy_exe = discover_agy_exe()
    if not agy_exe:
        return []
    try:
        r = subprocess.run(
            [agy_exe, "models"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        raw = r.stdout or ""
        if not raw.strip():
            raw = r.stderr or ""
        models: list[ModelOption] = []
        seen: set[str] = set()
        for line in raw.splitlines():
            s = line.strip()
            if not s or s.lower().startswith(_AGY_SKIP_PREFIXES):
                continue
            if s.startswith(("-", "*", "•")):
                s = s.lstrip("-*• ").strip()
            parts = s.split("\t", 1)
            model_id = parts[0].strip()
            label = parts[1].strip() if len(parts) > 1 and parts[1].strip() else model_id
            if (
                len(model_id) > 1
                and len(model_id) <= 80
                and model_id not in seen
                and " " not in model_id
                and "://" not in model_id
            ):
                seen.add(model_id)
                models.append(ModelOption(id=model_id, label=label, source="agy-cli"))
        if models:
            return models
    except Exception:
        pass
    # Check codex-antigravity-bridge fallback catalog if present
    bridge_models = Path(r"f:\dev\tools\codex-antigravity-bridge\models.json")
    if bridge_models.exists():
        try:
            data = json.loads(bridge_models.read_text(encoding="utf-8"))
            items = data if isinstance(data, list) else data.get("models", [])
            out: list[ModelOption] = []
            for item in items:
                if isinstance(item, str):
                    out.append(ModelOption(id=item, label=item, source="bridge-cache"))
                elif isinstance(item, dict) and item.get("id"):
                    out.append(ModelOption(id=str(item["id"]), label=str(item.get("label", item["id"])), source="bridge-cache"))
            return out
        except Exception:
            pass
    return []


def list_dsh_models() -> list[ModelOption]:
    cmd = discover_dsh_command()
    if not cmd:
        return []
    out: list[ModelOption] = []
    seen: set[str] = set()
    try:
        r = subprocess.run(
            [*cmd, "--profile", "headless", "--dump-config"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        text = r.stdout or ""
        try:
            doc = yaml.load(text, Loader=_DshSafeLoader)
        except Exception:
            doc = None

        entries = doc if isinstance(doc, list) else []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("id") == "agent-default-model":
                cfg = entry.get("config") or {}
                if isinstance(cfg, dict):
                    default_provider = str(cfg.get("provider")).strip() if cfg.get("provider") else None
                    default_model = str(cfg.get("model")).strip() if cfg.get("model") else None
                    if default_model:
                        full_id = f"{default_provider}/{default_model}" if default_provider else default_model
                        if full_id not in seen:
                            seen.add(full_id)
                            out.append(
                                ModelOption(
                                    id=full_id,
                                    label=f"{default_model}（默认）",
                                    source="dsh-default",
                                    group=f"官方默认 · {default_provider}" if default_provider else "默认",
                                )
                            )

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            cfg = entry.get("config") or {}
            if not isinstance(cfg, dict) or "providers" not in cfg:
                continue
            raw_providers = cfg["providers"]
            provider_items: list[tuple[str, dict]] = []
            if isinstance(raw_providers, list):
                for p in raw_providers:
                    if isinstance(p, dict) and p.get("id"):
                        provider_items.append((str(p["id"]).strip(), p))
            elif isinstance(raw_providers, dict):
                for pid, p in raw_providers.items():
                    if isinstance(p, dict):
                        provider_items.append((str(pid).strip(), p))

            for pid, p in provider_items:
                if _is_excluded_dsh_id(pid):
                    continue
                p_label = str(p.get("displayName") or p.get("label") or p.get("name") or pid).strip()
                group_name = f"{p_label} ({pid})" if p_label != pid else pid
                models = p.get("models") or []
                if not isinstance(models, list):
                    continue
                for m in models:
                    if isinstance(m, str):
                        mid = m.strip()
                        mlabel = mid
                    elif isinstance(m, dict) and m.get("id"):
                        mid = str(m["id"]).strip()
                        mlabel = str(m.get("displayName") or m.get("name") or m.get("label") or mid).strip()
                    else:
                        continue
                    if not mid or " " in mid or _is_excluded_dsh_id(mid):
                        continue
                    full_id = f"{pid}/{mid}"
                    if full_id in seen:
                        continue
                    seen.add(full_id)
                    clean_label = mlabel
                    if "/" in clean_label and clean_label.split("/", 1)[1].strip():
                        clean_label = clean_label.split("/", 1)[1].strip()
                    display_label = f"{clean_label} ({mid})" if clean_label != mid else mid
                    out.append(
                        ModelOption(
                            id=full_id,
                            label=display_label,
                            source="dsh-config",
                            group=group_name,
                        )
                    )
    except Exception:
        pass
    if not out:
        for fallback in ("deepseek-official/deepseek-flash", "deepseek-official/deepseek-chat", "deepseek-official/deepseek-reasoner"):
            out.append(ModelOption(id=fallback, label=fallback, source="fallback"))
    return out


_qoder_lock = threading.Lock()
_qoder_cache: tuple[str, float, list[ModelOption]] = ("", 0.0, [])


def list_qoder_models() -> list[ModelOption]:
    """CLI catalog is account-specific. Cache briefly in memory, never in config."""
    global _qoder_cache
    exe = discover_qoder_cli_exe()
    if not exe:
        return []
    with _qoder_lock:
        path, expires, models = _qoder_cache
        if exe == path and time.monotonic() < expires:
            return list(models)
        try:
            proc = subprocess.run(
                [exe, "--list-models"], stdin=subprocess.DEVNULL,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                env=build_child_env(), timeout=8, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (subprocess.TimeoutExpired, OSError):
            return []
        if proc.returncode != 0:
            return []
        options = {}
        for line in proc.stdout.splitlines():
            clean = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", line).strip().lstrip("\ufeff")
            model = clean.split("\t", 1)[0].strip()
            if model.lower() in {"model", "models", "error", "name", "id"}:
                continue
            if re.fullmatch(r"[\w][\w./:@+-]{0,159}", model) and "://" not in model:
                options[model] = ModelOption(id=model, label=model, source="qoder-cli")
        models = list(options.values())
        if models:
            _qoder_cache = (exe, time.monotonic() + 45, models)
        return list(models)


def get_full_model_catalog() -> dict[str, list[ModelOption]]:
    return {
        "agy": list_agy_models(),
        "dsh": list_dsh_models(),
        "codex": list_codex_models(),
        "qoder_cli": list_qoder_models(),
    }
