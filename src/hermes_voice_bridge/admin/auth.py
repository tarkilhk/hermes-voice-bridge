"""Fail-closed authentication for the local admin UI and ``/api/admin/*`` endpoints."""

from __future__ import annotations

import hmac
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlparse

from aiohttp import web

ADMIN_COOKIE_NAME = "hvb_admin_session"
DEFAULT_SESSION_TTL_S = 12 * 3600.0
MAX_ACTIVE_SESSIONS = 64


@dataclass(slots=True)
class _AdminSession:
    token: str
    created_at: float
    expires_at: float


class AdminAuthManager:
    """Fail-closed token and ``HttpOnly`` session-cookie gate for admin endpoints.

    When ``admin_token`` is empty or whitespace-only, every authentication attempt fails closed
    and all protected admin routes return ``401 Unauthorized``.
    """

    def __init__(
        self,
        admin_token: str = "",
        *,
        session_ttl_s: float = DEFAULT_SESSION_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if session_ttl_s <= 0:
            raise ValueError(f"session_ttl_s must be positive, got {session_ttl_s}")
        self._admin_token = admin_token.strip()
        self._session_ttl_s = float(session_ttl_s)
        self._clock = clock
        self._sessions: dict[str, _AdminSession] = {}

    @property
    def is_configured(self) -> bool:
        """Return True iff a non-empty admin token is configured."""
        return bool(self._admin_token)

    def verify_token(self, candidate: str | None) -> bool:
        """Constant-time check of ``candidate`` against the configured admin token."""
        if not self._admin_token or not isinstance(candidate, str):
            return False
        cleaned = candidate.strip()
        if not cleaned:
            return False
        return hmac.compare_digest(cleaned.encode("utf-8"), self._admin_token.encode("utf-8"))

    def create_session(self) -> str:
        """Create and store a bounded opaque session token for an authenticated admin client."""
        if not self._admin_token:
            raise RuntimeError("Cannot create admin session when ADMIN_TOKEN is not configured")
        now = self._clock()
        self._prune_sessions(now)
        while len(self._sessions) >= MAX_ACTIVE_SESSIONS:
            oldest_key = min(self._sessions, key=lambda k: self._sessions[k].created_at)
            self._sessions.pop(oldest_key, None)
        session_id = secrets.token_urlsafe(32)
        self._sessions[session_id] = _AdminSession(
            token=session_id,
            created_at=now,
            expires_at=now + self._session_ttl_s,
        )
        return session_id

    def verify_session(self, session_id: str | None) -> bool:
        """Validate an opaque admin session cookie value."""
        if not self._admin_token or not isinstance(session_id, str) or not session_id:
            return False
        now = self._clock()
        session = self._sessions.get(session_id)
        if session is None:
            return False
        if now >= session.expires_at:
            self._sessions.pop(session_id, None)
            return False
        return hmac.compare_digest(session.token, session_id)

    def revoke_session(self, session_id: str | None) -> None:
        """Invalidate an active session cookie token."""
        if session_id:
            self._sessions.pop(session_id, None)

    def _prune_sessions(self, now: float) -> None:
        expired = [k for k, sess in self._sessions.items() if now >= sess.expires_at]
        for key in expired:
            self._sessions.pop(key, None)

    def extract_bearer_token(self, request: web.Request) -> str | None:
        header = request.headers.get("Authorization", "")
        if not header:
            return None
        scheme, _, value = header.partition(" ")
        if scheme.lower() != "bearer":
            return None
        cleaned = value.strip()
        return cleaned or None

    def verify_origin(self, request: web.Request) -> bool:
        """Validate ``Origin`` header against ``request.host`` for browser cookie requests."""
        origin = request.headers.get("Origin")
        if not origin:
            return True
        parsed = urlparse(origin)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False
        origin_host = parsed.netloc.lower()
        expected_host = request.host.lower()
        if origin_host == expected_host:
            return True
        # Home Assistant Supervisor Ingress proxies from 172.30.32.2 with X-Ingress-Path
        # and X-Forwarded-Host after validating its own signed ingress session.
        if request.remote == "172.30.32.2" and request.headers.get("X-Ingress-Path"):
            forwarded_host = (
                request.headers.get("X-Forwarded-Host", "").split(",", 1)[0].strip().lower()
            )
            if not forwarded_host or origin_host == forwarded_host:
                return True
        return False

    def authenticate_request(self, request: web.Request) -> tuple[bool, str | None]:
        """Return ``(authenticated, cookie_session_id)`` for ``request``."""
        if not self._admin_token:
            return False, None
        bearer = self.extract_bearer_token(request)
        if bearer is not None and self.verify_token(bearer):
            return True, None
        cookie = request.cookies.get(ADMIN_COOKIE_NAME)
        if cookie is not None and self.verify_session(cookie):
            return True, cookie
        return False, None

    def is_authenticated(self, request: web.Request) -> bool:
        """Return True iff ``request`` carries a valid admin Bearer token or session cookie."""
        ok, _ = self.authenticate_request(request)
        return ok

    def require_auth(self, request: web.Request, *, check_origin: bool = False) -> str | None:
        """Validate auth (and optional ``Origin`` for cookie requests); return session_id if cookie-backed."""
        ok, session_id = self.authenticate_request(request)
        if not ok:
            message = (
                "Authentication required."
                if self.is_configured
                else "Admin access is disabled because ADMIN_TOKEN is not configured."
            )
            raise web.HTTPUnauthorized(
                text=(
                    '{"ok":false,"error":"unauthorized","message":"'
                    + message.replace('"', '\\"')
                    + '"}'
                ),
                content_type="application/json",
                headers={"WWW-Authenticate": 'Bearer realm="Hermes Voice Bridge Admin"'},
            )
        if check_origin and session_id is not None and not self.verify_origin(request):
            raise web.HTTPForbidden(
                text='{"ok":false,"error":"origin_mismatch","message":"Request origin is not allowed."}',
                content_type="application/json",
            )
        return session_id

    def set_session_cookie(
        self,
        response: web.StreamResponse,
        session_id: str,
        *,
        request: web.Request | None = None,
    ) -> None:
        is_https = False
        if request is not None:
            forwarded = request.headers.get("X-Forwarded-Proto", "").lower()
            is_https = request.scheme == "https" or forwarded == "https"
        response.set_cookie(
            ADMIN_COOKIE_NAME,
            session_id,
            max_age=int(self._session_ttl_s),
            path="/",
            httponly=True,
            samesite="Strict",
            secure=is_https,
        )

    def clear_session_cookie(self, response: web.StreamResponse) -> None:
        response.del_cookie(ADMIN_COOKIE_NAME, path="/")
