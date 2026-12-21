"""Secret vault: Windows DPAPI at-rest encryption, scoped capabilities, run tokens, redaction.

Security baseline: a harness may USE a credential but must never READ its plaintext.
Only the backend proxies HTTP calls / resolves OpenAI-compatible keys in memory.
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

REDACTED = "[REDACTED]"
_ENVELOPE_PREFIX = "dpapi:v1:"
_ENTROPY_PREFIX = b"agent-group-vault-v1:"
_ALIAS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{1,63}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_OPERATION_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
_READONLY_METHODS = {"GET", "HEAD", "OPTIONS"}
_MAX_RESPONSE_BYTES = 262144
_MAX_REQUEST_BODY = 32768
_MAX_AUDIT_ROWS = 2000


class VaultError(Exception):
    """Base vault error (message is safe to show to the owner/API caller)."""


class VaultValidationError(VaultError):
    pass


class VaultAuthError(VaultError):
    pass


class VaultDecryptError(VaultError):
    pass


def dpapi_available() -> bool:
    return sys.platform == "win32"


if os.name == "nt":
    from ctypes import wintypes

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p

    def _make_blob(data: bytes) -> tuple[_DATA_BLOB, Any]:
        buf = ctypes.create_string_buffer(data, len(data))
        return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    def _dpapi(data: bytes, entropy: bytes, *, protect: bool) -> bytes:
        in_blob, in_buf = _make_blob(data)
        ent_blob, ent_buf = _make_blob(entropy)
        out_blob = _DATA_BLOB()
        flags = 0x1  # CRYPTPROTECT_UI_FORBIDDEN
        if protect:
            ok = _crypt32.CryptProtectData(
                ctypes.byref(in_blob), None, ctypes.byref(ent_blob), None, None, flags,
                ctypes.byref(out_blob),
            )
        else:
            ok = _crypt32.CryptUnprotectData(
                ctypes.byref(in_blob), None, ctypes.byref(ent_blob), None, None, flags,
                ctypes.byref(out_blob),
            )
        for buf in (in_buf, ent_buf):
            ctypes.memset(ctypes.addressof(buf), 0, len(buf))
        if not ok:
            err = ctypes.get_last_error()
            raise VaultDecryptError(f"DPAPI 操作失败（错误码 {err}）")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            if out_blob.pbData:
                _kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))

else:  # pragma: no cover - project target is Windows; fail closed elsewhere

    def _dpapi(data: bytes, entropy: bytes, *, protect: bool) -> bytes:
        raise VaultDecryptError("凭证库仅支持 Windows 当前用户 DPAPI 加解密")


def _entropy(item_id: str) -> bytes:
    # Bind to immutable item_id only: aliases may change without breaking decryption.
    return _ENTROPY_PREFIX + item_id.encode("utf-8")


def encrypt_payload(item_id: str, payload: dict[str, Any]) -> str:
    if not dpapi_available() and os.name != "nt":
        raise VaultDecryptError("凭证库仅支持 Windows 当前用户 DPAPI 加解密")
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    blob = _dpapi(raw, _entropy(item_id), protect=True)
    return _ENVELOPE_PREFIX + base64.b64encode(blob).decode("ascii")


def decrypt_payload(item_id: str, cipher: str) -> dict[str, Any]:
    if not isinstance(cipher, str) or not cipher.startswith(_ENVELOPE_PREFIX):
        raise VaultDecryptError("凭证密文格式无法识别")
    try:
        blob = base64.b64decode(cipher[len(_ENVELOPE_PREFIX):], validate=True)
    except Exception:
        raise VaultDecryptError("凭证密文损坏") from None
    raw = _dpapi(blob, _entropy(item_id), protect=False)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        raise VaultDecryptError("凭证内容损坏") from None
    if not isinstance(payload, dict):
        raise VaultDecryptError("凭证内容格式异常")
    return payload


def fail_closed_redact(obj: Any) -> Any:
    """Last-resort redaction when the configured redactor itself raises: strip every string."""
    if isinstance(obj, str):
        return REDACTED
    if isinstance(obj, dict):
        return {k: fail_closed_redact(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [fail_closed_redact(v) for v in obj]
    if isinstance(obj, tuple):
        return [fail_closed_redact(v) for v in obj]
    return obj


class SecretRedactor:
    """Thread-safe reference-counted secret redactor (text + recursive objects)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._secrets: dict[str, int] = {}

    def register(self, value: str | None) -> None:
        if not value or len(value) < 3:
            return
        with self._lock:
            self._secrets[value] = self._secrets.get(value, 0) + 1

    def unregister(self, value: str | None) -> None:
        if not value:
            return
        with self._lock:
            count = self._secrets.get(value, 0)
            if count <= 1:
                self._secrets.pop(value, None)
            else:
                self._secrets[value] = count - 1

    def _ordered(self) -> list[str]:
        with self._lock:
            values = list(self._secrets.keys())
        values.sort(key=len, reverse=True)
        return values

    def redact_text(self, text: str) -> str:
        if not isinstance(text, str) or not text:
            return text
        out = text
        for secret in self._ordered():
            if secret in out:
                out = out.replace(secret, REDACTED)
        return out

    def redact_obj(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.redact_text(obj)
        if isinstance(obj, dict):
            return {k: self.redact_obj(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.redact_obj(v) for v in obj]
        if isinstance(obj, tuple):
            return [self.redact_obj(v) for v in obj]
        return obj

    def max_secret_len(self) -> int:
        with self._lock:
            return max((len(v) for v in self._secrets), default=0)

    def has_active_secrets(self) -> bool:
        with self._lock:
            return bool(self._secrets)

    def contains_joined_secret(self, parts: list[str]) -> bool:
        """Detect secrets split across multiple strings/fields (cross-event reconstruction)."""
        joined = "".join(p for p in parts if isinstance(p, str))
        if not joined:
            return False
        for secret in self._ordered():
            if secret in joined:
                return True
        return False

    def stream_redactor(self) -> "StreamRedactor":
        return StreamRedactor(self)


class StreamRedactor:
    """Holds back a tail >= max_secret_len so split chunks never leak secret prefixes."""

    def __init__(self, redactor: SecretRedactor) -> None:
        self.redactor = redactor
        self.buf = ""

    def reset(self) -> None:
        self.buf = ""

    def _find_earliest(self) -> tuple[int, str] | None:
        best: tuple[int, str] | None = None
        for secret in self.redactor._ordered():
            idx = self.buf.find(secret)
            if idx != -1 and (best is None or idx < best[0]):
                best = (idx, secret)
        return best

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self.buf += chunk
        out: list[str] = []
        while True:
            hit = self._find_earliest()
            if hit is None:
                break
            idx, secret = hit
            out.append(self.buf[:idx])
            out.append(REDACTED)
            self.buf = self.buf[idx + len(secret):]
        max_len = self.redactor.max_secret_len()
        if max_len == 0:
            out.append(self.buf)
            self.buf = ""
        else:
            safe_len = len(self.buf) - max_len + 1
            if safe_len > 0:
                out.append(self.buf[:safe_len])
                self.buf = self.buf[safe_len:]
        return "".join(out)

    def flush(self) -> str:
        rest = self.redactor.redact_text(self.buf)
        self.buf = ""
        return rest


@dataclass(slots=True)
class RunToken:
    token: str
    run_id: str
    group_id: str
    member_id: str
    expires_at: float


class CapabilityTokenManager:
    def __init__(self, redactor: SecretRedactor, *, default_ttl: float = 900.0) -> None:
        self.redactor = redactor
        self.default_ttl = default_ttl
        self._lock = threading.RLock()
        self._by_token: dict[str, RunToken] = {}
        self._by_run: dict[str, str] = {}

    def issue(self, run_id: str, group_id: str, member_id: str, *, ttl_sec: float | None = None) -> str:
        token = "vrt_" + secrets.token_urlsafe(24)
        ttl = min(max(5.0, float(ttl_sec if ttl_sec is not None else self.default_ttl)), 3600.0)
        rec = RunToken(token, str(run_id), str(group_id), str(member_id), time.monotonic() + ttl)
        with self._lock:
            old = self._by_run.get(rec.run_id)
            if old:
                self._by_token.pop(old, None)
                self.redactor.unregister(old)
            self._by_token[token] = rec
            self._by_run[rec.run_id] = token
        self.redactor.register(token)
        return token

    def authenticate(self, token: str | None) -> RunToken | None:
        if not token:
            return None
        with self._lock:
            rec = self._by_token.get(token)
            if rec is None:
                return None
            if rec.expires_at <= time.monotonic():
                self._by_token.pop(token, None)
                if self._by_run.get(rec.run_id) == token:
                    self._by_run.pop(rec.run_id, None)
                self.redactor.unregister(token)
                return None
            return rec

    def revoke_run(self, run_id: str) -> None:
        with self._lock:
            token = self._by_run.pop(str(run_id), None)
            if token:
                self._by_token.pop(token, None)
        if token:
            self.redactor.unregister(token)

    def revoke_token(self, token: str) -> None:
        with self._lock:
            rec = self._by_token.pop(token, None)
            if rec and self._by_run.get(rec.run_id) == token:
                self._by_run.pop(rec.run_id, None)
        self.redactor.unregister(token)

    def active_count(self) -> int:
        with self._lock:
            return len(self._by_token)


def normalize_base_url(value: object) -> str:
    return str(value or "").strip().rstrip("/")


def endpoint_id(url: object) -> str:
    """Non-reversible normalized endpoint identifier safe for audit logs (never the raw URL)."""
    normalized = normalize_base_url(url)
    return "ep_" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _validate_base_url(value: object) -> str:
    raw = str(value or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise VaultValidationError("base_url 必须是 http/https 地址")
    if parsed.query or parsed.fragment:
        raise VaultValidationError("base_url 不允许携带 query/fragment")
    if parsed.username or parsed.password:
        raise VaultValidationError("base_url 不允许内嵌用户名或密码")
    return raw.rstrip("/")


def _normalize_scope(raw: object) -> dict[str, list[str]]:
    data = raw if isinstance(raw, dict) else {}
    groups = data.get("group_ids", data.get("groups", []))
    members = data.get("member_ids", data.get("members", []))
    def _clean(values: object) -> list[str]:
        if not isinstance(values, list):
            return []
        out: list[str] = []
        for v in values:
            s = str(v).strip()
            if s and s not in out and len(s) <= 128:
                out.append(s)
        return sorted(out)
    return {"group_ids": _clean(groups), "member_ids": _clean(members)}


def _scope_allows(scope: dict[str, Any], group_id: str, member_id: str) -> bool:
    groups = scope.get("group_ids") or []
    members = scope.get("member_ids") or []
    # Default deny: both dimensions must explicitly include the caller.
    return bool(groups and members and group_id in groups and member_id in members)


def _validate_operation(name: str, spec: object) -> dict[str, Any]:
    if not _OPERATION_RE.match(name):
        raise VaultValidationError("operation 名称非法")
    if not isinstance(spec, dict):
        raise VaultValidationError("operation 配置必须是对象")
    method = str(spec.get("method") or "GET").upper()
    if method not in _HTTP_METHODS:
        raise VaultValidationError(f"不支持的 HTTP 方法: {method}")
    path = str(spec.get("path") or "").strip()
    if (
        not path.startswith("/") or path.startswith("//") or "://" in path
        or "\r" in path or "\n" in path or ".." in path.split("/")
    ):
        raise VaultValidationError("operation.path 必须是固定的相对路径")
    query_keys = spec.get("query_keys") or []
    if not isinstance(query_keys, list):
        raise VaultValidationError("query_keys 必须是字符串数组")
    clean_keys = []
    for key in query_keys:
        k = str(key).strip()
        if not re.match(r"^[A-Za-z0-9_]{1,64}$", k):
            raise VaultValidationError("query_keys 含非法参数名")
        if k not in clean_keys:
            clean_keys.append(k)
    return {
        "method": method,
        "path": path,
        "query_keys": clean_keys,
        "allow_body": bool(spec.get("allow_body", False)),
        "description": str(spec.get("description") or "")[:200],
    }


def _normalize_meta(kind: str, raw_meta: object) -> dict[str, Any]:
    meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
    out: dict[str, Any] = {"description": str(meta.get("description") or "")[:240]}
    if kind == "api_key":
        env_name = str(meta.get("env_name") or "").strip()
        if env_name:
            if not _ENV_NAME_RE.match(env_name):
                raise VaultValidationError("env_name 非法")
            out["env_name"] = env_name
        bases = meta.get("allowed_api_bases") or []
        if not isinstance(bases, list):
            raise VaultValidationError("allowed_api_bases 必须是数组")
        clean: list[str] = []
        for base in bases:
            norm = _validate_base_url(base)
            if norm not in clean:
                clean.append(norm)
        out["allowed_api_bases"] = clean
    elif kind == "http":
        ops = meta.get("operations")
        op_map: dict[str, dict[str, Any]] = {}
        if isinstance(ops, dict):
            for name, spec in ops.items():
                op_map[str(name)] = _validate_operation(str(name), spec)
        elif isinstance(ops, list):
            for item in ops:
                if not isinstance(item, dict):
                    raise VaultValidationError("operations 列表项必须是对象")
                name = str(item.get("name") or "").strip()
                op_map[name] = _validate_operation(name, item)
        else:
            raise VaultValidationError("HTTP 凭证必须配置 operations 白名单")
        if not op_map:
            raise VaultValidationError("HTTP 凭证必须至少定义一个 operation")
        out["operations"] = op_map
    return out


def _validate_payload(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    if kind == "api_key":
        value = str(payload.get("value") or "").strip()
        if not value or "\r" in value or "\n" in value:
            raise VaultValidationError("API Key 不能为空或包含换行")
        return {"value": value}
    if kind == "http":
        base_url = _validate_base_url(payload.get("base_url"))
        secret = str(payload.get("secret") or "").strip()
        if not secret or "\r" in secret or "\n" in secret:
            raise VaultValidationError("HTTP 凭据不能为空或包含换行")
        header = str(payload.get("auth_header") or "Authorization").strip()
        if not _HEADER_NAME_RE.match(header):
            raise VaultValidationError("auth_header 名称非法")
        prefix = payload.get("auth_prefix")
        prefix_s = "Bearer " if prefix is None else str(prefix)
        if "\r" in prefix_s or "\n" in prefix_s:
            raise VaultValidationError("auth_prefix 非法")
        return {"base_url": base_url, "secret": secret, "auth_header": header, "auth_prefix": prefix_s}
    if kind == "ssh":
        host = str(payload.get("host") or "").strip()
        username = str(payload.get("username") or "").strip()
        if not host or not username:
            raise VaultValidationError("SSH Profile 需要 host 与 username")
        if len(host) > 255 or any(c in host for c in "\r\n\t "):
            raise VaultValidationError("host 非法")
        try:
            port = int(payload.get("port") or 22)
        except (TypeError, ValueError):
            raise VaultValidationError("port 必须是数字") from None
        if not (1 <= port <= 65535):
            raise VaultValidationError("port 超出范围")
        out = {
            "host": host,
            "port": port,
            "username": username,
            "private_key": str(payload.get("private_key") or ""),
            "password": str(payload.get("password") or ""),
            "passphrase": str(payload.get("passphrase") or ""),
        }
        return out
    raise VaultValidationError("不支持的凭证类型")


class VaultService:
    """Vault facade wired to GroupStore + EventBus/Store redactors."""

    def __init__(self, store: Any, *, token_ttl_sec: float = 900.0) -> None:
        self.store = store
        self.redactor = SecretRedactor()
        self.tokens = CapabilityTokenManager(self.redactor, default_ttl=token_ttl_sec)

    # ── Audit helpers ────────────────────────────────────────────────────────
    def _audit(
        self,
        item_id: str | None,
        item_alias: str | None,
        actor: str,
        action: str,
        result: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        safe_detail = self.redactor.redact_obj(detail or {})
        try:
            self.store.append_vault_audit(
                item_id=item_id,
                item_alias=item_alias,
                actor=actor,
                action=action,
                result=result,
                detail=safe_detail,
                max_rows=_MAX_AUDIT_ROWS,
            )
        except Exception:
            pass

    # ── Public serialization (never includes cipher/secret) ──────────────────
    @staticmethod
    def public_item(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "alias": row["alias"],
            "kind": row["kind"],
            "scope": row["scope"],
            "meta": row["meta"],
            "enabled": bool(row["enabled"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_public_items(self) -> list[dict[str, Any]]:
        return [self.public_item(r) for r in self.store.list_vault_items()]

    def create_item(self, body: dict[str, Any]) -> dict[str, Any]:
        alias = str(body.get("alias") or "").strip()
        if not _ALIAS_RE.match(alias):
            raise VaultValidationError("alias 需为 2–64 位字母/数字/下划线/点/连字符")
        kind = str(body.get("kind") or "api_key").strip().lower()
        if kind not in ("api_key", "http", "ssh"):
            raise VaultValidationError("kind 只支持 api_key/http/ssh")
        payload = body.get("payload")
        if not isinstance(payload, dict):
            raise VaultValidationError("缺少 payload")
        payload = _validate_payload(kind, payload)
        scope = _normalize_scope(body.get("scope"))
        meta = _normalize_meta(kind, body.get("meta"))
        item_id = "vlt-" + uuid.uuid4().hex[:12]
        cipher = encrypt_payload(item_id, payload)
        if self.store.get_vault_item_by_alias(alias):
            raise VaultValidationError("alias 已存在")
        row = self.store.create_vault_item(
            item_id=item_id,
            alias=alias,
            kind=kind,
            scope=scope,
            meta=meta,
            secret_cipher=cipher,
            enabled=bool(body.get("enabled", True)),
        )
        self._audit(item_id, alias, "admin", "create", "ok", {"kind": kind})
        return self.public_item(row)

    def update_item(self, item_id: str, body: dict[str, Any]) -> dict[str, Any]:
        existing = self.store.get_vault_item(item_id)
        if not existing:
            raise VaultError("凭证不存在")
        alias = existing["alias"]
        if "alias" in body and body.get("alias") is not None:
            alias = str(body.get("alias") or "").strip()
            if not _ALIAS_RE.match(alias):
                raise VaultValidationError("alias 非法")
            dup = self.store.get_vault_item_by_alias(alias)
            if dup and dup["id"] != item_id:
                raise VaultValidationError("alias 已存在")
        kind = existing["kind"]
        if "kind" in body and body.get("kind") is not None:
            kind = str(body.get("kind") or "").strip().lower()
            if kind != existing["kind"]:
                raise VaultValidationError("凭证类型创建后不可更改，请新建条目")
        fields: dict[str, Any] = {"alias": alias}
        if "enabled" in body and body.get("enabled") is not None:
            fields["enabled"] = bool(body["enabled"])
        if "scope" in body and body.get("scope") is not None:
            fields["scope"] = _normalize_scope(body["scope"])
        if "meta" in body and body.get("meta") is not None:
            fields["meta"] = _normalize_meta(kind, body["meta"])
        if "payload" in body and body.get("payload") is not None:
            if not isinstance(body["payload"], dict):
                raise VaultValidationError("payload 必须是对象")
            payload = _validate_payload(kind, body["payload"])
            # Entropy binds immutable item_id, so alias edits never affect decryption.
            fields["secret_cipher"] = encrypt_payload(item_id, payload)
        row = self.store.update_vault_item(item_id, fields)
        if not row:
            raise VaultError("凭证不存在")
        self._audit(item_id, row["alias"], "admin", "update", "ok", {"kind": row["kind"]})
        return self.public_item(row)

    def delete_item(self, item_id: str) -> bool:
        row = self.store.get_vault_item(item_id)
        if not row:
            return False
        ok = self.store.delete_vault_item(item_id)
        if ok:
            self._audit(item_id, row["alias"], "admin", "delete", "ok", {"kind": row["kind"]})
        return ok

    def list_audit(self, limit: int = 200) -> list[dict[str, Any]]:
        return self.store.list_vault_audit(limit=max(1, min(1000, limit)))

    # ── Run tokens ───────────────────────────────────────────────────────────
    def issue_run_token(self, run_id: str, group_id: str, member_id: str, *, ttl_sec: float | None = None) -> str:
        return self.tokens.issue(run_id, group_id, member_id, ttl_sec=ttl_sec)

    def revoke_run(self, run_id: str) -> None:
        self.tokens.revoke_run(run_id)

    def authenticate_token(self, token: str | None) -> RunToken | None:
        return self.tokens.authenticate(token)

    # ── Scoped directory / resolution ───────────────────────────────────────
    def _allowed_items(self, group_id: str, member_id: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in self.store.list_vault_items():
            if not row.get("enabled"):
                continue
            if row["kind"] == "ssh":
                continue
            if _scope_allows(row.get("scope") or {}, group_id, member_id):
                out.append(row)
        return out

    def available_for_run(self, token: str) -> list[dict[str, Any]]:
        rec = self.tokens.authenticate(token)
        if rec is None:
            raise VaultAuthError("无效或已过期的运行令牌")
        result: list[dict[str, Any]] = []
        for row in self._allowed_items(rec.group_id, rec.member_id):
            meta = row.get("meta") or {}
            if row["kind"] == "http":
                ops = list((meta.get("operations") or {}).keys())
                result.append({
                    "alias": row["alias"],
                    "kind": "http",
                    "description": meta.get("description") or "",
                    "operations": ops,
                })
            elif row["kind"] == "api_key":
                result.append({
                    "alias": row["alias"],
                    "kind": "api_key",
                    "description": meta.get("description") or "",
                })
        return result

    def prompt_directory(self, group_id: str | None, member_id: str | None) -> str:
        if not group_id or not member_id:
            return ""
        rows = self._allowed_items(group_id, member_id)
        if not rows:
            return ""
        lines = ["可用凭证目录（只含别名与用途；仅可通过受控代理或适配层使用，严禁尝试读取明文）："]
        for row in rows:
            meta = row.get("meta") or {}
            desc = meta.get("description") or "未填写用途"
            if row["kind"] == "http":
                ops = ", ".join(sorted((meta.get("operations") or {}).keys()))
                lines.append(f"- {row['alias']}（HTTP 代理；可用操作：{ops}）— {desc}")
            else:
                lines.append(f"- {row['alias']}（API Key；由适配层按绑定端点内存使用）— {desc}")
        return "\n".join(lines)

    def resolve_openai_key(
        self,
        name: str,
        group_id: str,
        member_id: str,
        api_base: str | None,
        *,
        run_id: str | None = None,
    ) -> tuple[str | None, str]:
        """Return (secret, state): ok | legacy | denied."""
        items = []
        for row in self.store.list_vault_items(include_secret=True):
            if row["kind"] != "api_key":
                continue
            meta = row.get("meta") or {}
            if row["alias"] == name or meta.get("env_name") == name:
                items.append(row)
        if not items:
            return None, "legacy"
        actor = f"run:{run_id or '-'}:{member_id}"
        if len(items) > 1:
            self._audit(None, name, actor, "resolve_api_key", "denied", {"reason": "ambiguous_alias"})
            return None, "denied"
        row = items[0]
        if not row.get("enabled") or not _scope_allows(row.get("scope") or {}, group_id, member_id):
            self._audit(row["id"], row["alias"], actor, "resolve_api_key", "denied", {
                "reason": "scope_or_disabled", "group_id": group_id, "member_id": member_id,
            })
            return None, "denied"
        try:
            payload = decrypt_payload(row["id"], row["secret_cipher"])
        except VaultError:
            self._audit(row["id"], row["alias"], actor, "resolve_api_key", "denied", {"reason": "decrypt_failed"})
            return None, "denied"
        allowed = (row.get("meta") or {}).get("allowed_api_bases") or []
        requested_base = normalize_base_url(api_base or os.environ.get("OPENAI_API_BASE") or "")
        allowed_norm = {normalize_base_url(b) for b in allowed}
        if not requested_base or not allowed_norm or requested_base not in allowed_norm:
            self._audit(row["id"], row["alias"], actor, "resolve_api_key", "denied", {
                "reason": "api_base_not_allowed", "group_id": group_id, "member_id": member_id,
                "endpoint_id": endpoint_id(requested_base) if requested_base else "",
            })
            return None, "denied"
        secret = str(payload.get("value") or "").strip()
        if not secret:
            self._audit(row["id"], row["alias"], actor, "resolve_api_key", "denied", {"reason": "empty_secret"})
            return None, "denied"
        self._audit(row["id"], row["alias"], actor, "resolve_api_key", "allowed", {
            "group_id": group_id, "member_id": member_id,
            "endpoint_id": endpoint_id(requested_base),
        })
        return secret, "ok"

    # ── Bound-endpoint HTTP proxy ────────────────────────────────────────────
    async def run_http_call(
        self,
        token: str | None,
        alias: str,
        operation: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        rec = self.tokens.authenticate(token)
        if rec is None:
            raise VaultAuthError("无效或已过期的运行令牌")
        actor = f"run:{rec.run_id}:{rec.member_id}"
        row = self.store.get_vault_item_by_alias(str(alias or "").strip())
        op_name = str(operation or "").strip()
        if not row or row["kind"] != "http":
            self._audit(row["id"] if row else None, row["alias"] if row else alias, actor,
                        "http_call", "denied", {"reason": "unknown_alias", "operation": op_name})
            raise VaultAuthError("凭证不存在或类型不可调用")
        # Re-check token + scope + enabled + operation on every call (revocation is immediate).
        rec2 = self.tokens.authenticate(token)
        if rec2 is None:
            raise VaultAuthError("运行令牌已失效")
        if not row.get("enabled") or not _scope_allows(row.get("scope") or {}, rec.group_id, rec.member_id):
            self._audit(row["id"], row["alias"], actor, "http_call", "denied", {
                "reason": "scope_or_disabled", "operation": op_name,
                "group_id": rec.group_id, "member_id": rec.member_id,
            })
            raise VaultAuthError("当前凭证未授权给此群/成员")
        meta = row.get("meta") or {}
        op = (meta.get("operations") or {}).get(op_name)
        if not isinstance(op, dict):
            self._audit(row["id"], row["alias"], actor, "http_call", "denied", {
                "reason": "operation_not_allowed", "operation": op_name,
            })
            raise VaultAuthError("操作不在绑定端点白名单内")
        method = str(op.get("method") or "GET").upper()
        path = str(op.get("path") or "")
        group = self.store.get_group(rec.group_id)
        if group is None:
            self._audit(row["id"], row["alias"], actor, "http_call", "denied", {
                "reason": "group_missing", "operation": op_name, "group_id": rec.group_id,
            })
            raise VaultAuthError("群聊不存在或已删除")
        if getattr(group, "access_mode", "readonly") == "readonly" and method not in _READONLY_METHODS:
            self._audit(row["id"], row["alias"], actor, "http_call", "denied", {
                "reason": "readonly_group", "operation": op_name, "method": method,
            })
            raise VaultAuthError("只读群禁止写操作")
        if query is not None:
            if not isinstance(query, dict):
                self._audit(row["id"], row["alias"], actor, "http_call", "denied", {"reason": "bad_query"})
                raise VaultValidationError("query 必须是对象")
            allowed_keys = set(op.get("query_keys") or [])
            if set(query.keys()) - allowed_keys:
                self._audit(row["id"], row["alias"], actor, "http_call", "denied", {
                    "reason": "query_not_allowed", "operation": op_name,
                })
                raise VaultAuthError("查询参数不在 operation 白名单内")
            for k, v in query.items():
                if not isinstance(v, (str, int, float, bool)) or (isinstance(v, str) and len(v) > 512):
                    self._audit(row["id"], row["alias"], actor, "http_call", "denied", {
                        "reason": "bad_query_value", "operation": op_name,
                    })
                    raise VaultValidationError("查询参数值非法")
        if body is not None:
            if not op.get("allow_body"):
                self._audit(row["id"], row["alias"], actor, "http_call", "denied", {
                    "reason": "body_not_allowed", "operation": op_name,
                })
                raise VaultAuthError("该操作不允许请求体")
            if not isinstance(body, dict):
                self._audit(row["id"], row["alias"], actor, "http_call", "denied", {"reason": "bad_body"})
                raise VaultValidationError("body 必须是 JSON 对象")
            try:
                body_size = len(json.dumps(body, ensure_ascii=False).encode("utf-8"))
            except (TypeError, ValueError):
                self._audit(row["id"], row["alias"], actor, "http_call", "denied", {"reason": "bad_body"})
                raise VaultValidationError("body 无法序列化") from None
            if body_size > _MAX_REQUEST_BODY:
                self._audit(row["id"], row["alias"], actor, "http_call", "denied", {
                    "reason": "body_too_large", "operation": op_name,
                })
                raise VaultValidationError("请求体过大")
        try:
            payload = decrypt_payload(row["id"], row["secret_cipher"])
        except VaultError:
            self._audit(row["id"], row["alias"], actor, "http_call", "denied", {
                "reason": "decrypt_failed", "operation": op_name,
            })
            raise VaultAuthError("凭证解密失败") from None
        base_url = str(payload.get("base_url") or "").rstrip("/")
        if not base_url:
            raise VaultAuthError("凭证缺少绑定端点")
        parsed_base = urlparse(base_url)
        if parsed_base.scheme not in ("http", "https") or not parsed_base.netloc:
            raise VaultAuthError("凭证绑定端点非法")
        if (
            not path.startswith("/") or path.startswith("//") or "://" in path
            or "\r" in path or "\n" in path or ".." in path.split("/")
        ):
            raise VaultAuthError("operation 路径非法")
        url = base_url + path
        secret = str(payload.get("secret") or "")
        header_name = str(payload.get("auth_header") or "Authorization")
        if not _HEADER_NAME_RE.match(header_name):
            raise VaultAuthError("凭证认证头非法")
        headers: dict[str, str] = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        prefix = str(payload.get("auth_prefix") if "auth_prefix" in payload else "Bearer ")
        headers[header_name] = prefix + secret
        self.redactor.register(secret)
        try:
            # trust_env=False: never route a bound credential through ambient proxy env vars.
            async with httpx.AsyncClient(follow_redirects=False, timeout=20.0, trust_env=False) as client:
                async with client.stream(
                    method,
                    url,
                    params=query if query else None,
                    json=body if body is not None else None,
                    headers=headers,
                ) as resp:
                    status_code = resp.status_code
                    if 300 <= status_code < 400:
                        self._audit(row["id"], row["alias"], actor, "http_call", "denied", {
                            "reason": "redirect_blocked", "operation": op_name, "status": status_code,
                        })
                        raise VaultAuthError("目标端点重定向被拒绝")
                    buf = bytearray()
                    truncated = False
                    async for chunk in resp.aiter_bytes():
                        if len(buf) >= _MAX_RESPONSE_BYTES:
                            truncated = True
                            break
                        take = chunk[: _MAX_RESPONSE_BYTES - len(buf)]
                        buf.extend(take)
                        if len(take) < len(chunk):
                            truncated = True
                            break
            text = bytes(buf).decode("utf-8", errors="replace")
            text = self.redactor.redact_text(text)
            self._audit(row["id"], row["alias"], actor, "http_call", "ok", {
                "operation": op_name, "method": method, "status": status_code,
                "group_id": rec.group_id, "member_id": rec.member_id, "run_id": rec.run_id,
            })
            return {"status_code": status_code, "body_text": text, "truncated": truncated}
        except VaultError:
            raise
        except Exception:
            self._audit(row["id"], row["alias"], actor, "http_call", "error", {
                "reason": "request_failed", "operation": op_name, "method": method,
            })
            raise VaultError("代理请求失败") from None
        finally:
            self.redactor.unregister(secret)
