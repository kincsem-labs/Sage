"""optional password gate for the web app."""
from __future__ import annotations

import hmac
import logging
import time
from urllib.parse import quote

COOKIE = "sage_auth"

# paths the login flow itself needs, always reachable with auth off
OPEN_PREFIXES = ("/api/health", "/api/login", "/api/logout", "/login", "/auth/")

_FAILED_LOGINS = 5
_FAILED_WINDOW_SECONDS = 60.0
_failed_attempts: dict[str, list[float]] = {}

logger = logging.getLogger("app")


class AuthNotConfiguredError(RuntimeError):
    """Boot refused: no password configured and no-auth was not opted into."""


def enforce_auth_policy(password: str, allow_no_auth: bool = False) -> None:
    """Fail closed at boot when no password is configured.

    An empty SAGE_PASSWORD used to disable AuthMiddleware entirely, so a
    default install bound to 0.0.0.0 exposed the full API unauthenticated.
    Refuse to start instead, unless the operator explicitly opts into
    no-auth mode for local development (SAGE_ALLOW_NO_AUTH=true), which
    logs a loud warning and is never appropriate on a reachable host.
    """
    if (password or "").strip():
        return
    if allow_no_auth:
        logger.warning(
            "SAGE_ALLOW_NO_AUTH is set and SAGE_PASSWORD is empty: starting "
            "WITHOUT authentication (development only!). Anyone who can reach "
            "this port gets full read/write access to your data. Never use "
            "this on a host reachable from a network."
        )
        return
    raise AuthNotConfiguredError(
        "SAGE_PASSWORD is empty or unset, so Sage refuses to start without "
        "authentication. Set SAGE_PASSWORD in .env (or the container "
        "environment) to enable the login gate. For local development only, "
        "you may explicitly opt in to running without a gate by setting "
        "SAGE_ALLOW_NO_AUTH=true - never do this on a host reachable from a "
        "network."
    )


def token_for(password: str) -> str:
    return hmac.new(password.encode(), b"sage-auth", "sha256").hexdigest()


def cookie_headers(scope) -> str:
    return "; ".join(
        value.decode("latin1", "replace")
        for name, value in (scope.get("headers") or [])
        if name == b"cookie"
    )


def _recent_failures(key: str, now: float) -> list[float]:
    hits = [t for t in _failed_attempts.get(key, []) if now - t < _FAILED_WINDOW_SECONDS]
    if hits:
        _failed_attempts[key] = hits
    else:
        _failed_attempts.pop(key, None)
    return hits


def login_is_throttled(key: str) -> bool:
    return len(_recent_failures(key, time.monotonic())) >= _FAILED_LOGINS


def record_login_failure(key: str) -> None:
    _failed_attempts.setdefault(key, []).append(time.monotonic())


def clear_login_failures(key: str) -> None:
    _failed_attempts.pop(key, None)


class SecurityHeadersMiddleware:
    """standalone-asgi: nosniff on every response; no security headers existed anywhere."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = message.setdefault("headers", [])
                if not any(name == b"x-content-type-options" for name, _ in headers):
                    headers.append((b"x-content-type-options", b"nosniff"))
            await send(message)

        await self.app(scope, receive, send_wrapper)


class AuthMiddleware:
    """standalone-asgi gate; drops requests to the login flow when authed."""

    def __init__(self, app, password: str = ""):
        self.app = app
        self.password = password

    async def _respond(self, send, status, location=None, body=b""):
        headers = [("content-type", "application/json"), ("content-length", str(len(body)))]
        status_line = {401: b"401 Unauthorized", 302: b"302 Found"}[status]
        if location:
            headers.append(("location", location))
        await send({"type": "http.response.start", "status": status, "headers": [(k.encode(), v.encode()) for k, v in headers]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.password:
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        if path.startswith(OPEN_PREFIXES):
            await self.app(scope, receive, send)
            return
        cookie = cookie_headers(scope)
        expected = token_for(self.password)
        if any(
            hmac.compare_digest(part.split("=", 1)[1], expected)
            for part in cookie.split("; ")
            if part.startswith(COOKIE + "=")
        ):
            await self.app(scope, receive, send)
            return
        if path.startswith("/api/"):
            body = b'{"detail":"login required"}'
            await self._respond(send, 401, body=body)
        else:
            await self._respond(send, 302, location=quote("/login"))