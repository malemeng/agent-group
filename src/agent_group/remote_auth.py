"""Short-lived pairing sessions for remote (non-loopback) attachment viewing.

Local loopback requests keep the existing trust model. A remote device must exchange a
one-time pairing code generated on the local machine for a short-lived HttpOnly cookie
bound to an explicit group allowlist. Pairing codes and sessions live in memory only.
"""
from __future__ import annotations

import ipaddress
import secrets
import time
from dataclasses import dataclass
from typing import Any

from fastapi import Request

COOKIE_NAME = "ag_remote_session"


@dataclass
class PairingCode:
    code: str
    group_ids: frozenset[str]
    expires_at: float


@dataclass
class RemoteSession:
    token: str
    group_ids: frozenset[str]
    expires_at: float


class RemoteAuthManager:
    def __init__(self, *, pairing_ttl_sec: float = 300.0, session_ttl_sec: float = 12 * 3600.0):
        self.pairing_ttl_sec = float(pairing_ttl_sec)
        self.session_ttl_sec = float(session_ttl_sec)
        self._pairings: dict[str, PairingCode] = {}
        self._sessions: dict[str, RemoteSession] = {}
        self._exchange_attempts: dict[str, list[float]] = {}
        self.exchange_limit = 10
        self.exchange_window_sec = 60.0

    def allow_exchange(self, client_key: str) -> bool:
        """Simple per-client sliding-window limit for pairing code exchange attempts."""
        now = time.monotonic()
        key = str(client_key or "unknown")
        arr = [t for t in self._exchange_attempts.get(key, []) if now - t < self.exchange_window_sec]
        if len(arr) >= self.exchange_limit:
            self._exchange_attempts[key] = arr
            return False
        arr.append(now)
        self._exchange_attempts[key] = arr
        # Opportunistically prune other idle clients.
        if len(self._exchange_attempts) > 256:
            for k in list(self._exchange_attempts):
                kept = [t for t in self._exchange_attempts[k] if now - t < self.exchange_window_sec]
                if kept:
                    self._exchange_attempts[k] = kept
                else:
                    self._exchange_attempts.pop(k, None)
        return True

    def _prune(self) -> None:
        now = time.monotonic()
        for key in [k for k, v in self._pairings.items() if v.expires_at <= now]:
            self._pairings.pop(key, None)
        for key in [k for k, v in self._sessions.items() if v.expires_at <= now]:
            self._sessions.pop(key, None)

    def create_pairing(self, group_ids: list[str]) -> PairingCode:
        self._prune()
        cleaned = frozenset(g.strip() for g in group_ids if isinstance(g, str) and g.strip())
        if not cleaned:
            raise ValueError("配对至少需要一个群")
        code = secrets.token_urlsafe(18)
        item = PairingCode(code=code, group_ids=cleaned, expires_at=time.monotonic() + self.pairing_ttl_sec)
        self._pairings[code] = item
        return item

    def exchange(self, code: str) -> RemoteSession | None:
        self._prune()
        item = self._pairings.pop(str(code or "").strip(), None)
        if item is None or item.expires_at <= time.monotonic():
            return None
        token = secrets.token_urlsafe(32)
        session = RemoteSession(
            token=token,
            group_ids=item.group_ids,
            expires_at=time.monotonic() + self.session_ttl_sec,
        )
        self._sessions[token] = session
        return session

    def resolve(self, token: str | None) -> RemoteSession | None:
        self._prune()
        if not token:
            return None
        return self._sessions.get(token)

    def revoke(self, token: str | None) -> bool:
        return bool(token and self._sessions.pop(token, None) is not None)

    def info(self, token: str | None) -> dict[str, Any] | None:
        session = self.resolve(token)
        if session is None:
            return None
        return {
            "group_ids": sorted(session.group_ids),
            "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + max(0.0, session.expires_at - time.monotonic()))),
        }


def is_local_request(request: Request) -> bool:
    """True only for direct loopback IP clients (plus Starlette TestClient's virtual host).

    Deployment mode is direct loopback only. Requests carrying proxy forwarding headers are
    never treated as local, even if the TCP peer happens to be 127.0.0.1 (e.g. a local
    reverse proxy preserving client X-Forwarded-For); a future proxy mode needs an explicit
    non-loopback configuration instead of reusing this trust path.
    """
    headers = getattr(request, "headers", None)
    if headers is not None:
        for name in ("x-forwarded-for", "forwarded", "x-real-ip"):
            if headers.get(name):
                return False
    host = request.client.host if request.client else ""
    if host == "testclient":
        # Starlette TestClient virtual peer; never produced by a real TCP listener.
        return True
    try:
        addr = ipaddress.ip_address(host)
        return bool(addr.is_loopback)
    except ValueError:
        return False
