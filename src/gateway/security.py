"""Authentication, admin sessions and login throttling.

The module owns both the FastAPI dependencies used by admin routers and the
small auth router that issues browser sessions. It deliberately depends only on
the settings/database layer, so routers can import it without cycles.
"""
import hashlib
import hmac
import time

from fastapi import APIRouter, Header, HTTPException, Request, Response
from sqlalchemy import select

from . import db
from .backend.config import settings
from .backend.models import NotificationToken
from .schemas import AdminLogin

ADMIN_SESSION_COOKIE = "gateway_admin_session"
ADMIN_SESSION_TTL = 12 * 60 * 60
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Login throttling is deliberately in-process: it needs no extra dependency and
# still slows down online guessing per uvicorn worker. A cluster-wide limit
# belongs in the edge proxy or a shared store.
# key -> (failure count, window start, locked until), all monotonic seconds.
_LOGIN_FAILURES: dict[str, tuple[int, float, float]] = {}


def _constant_time_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _session_signature(timestamp: str) -> str:
    return hmac.new(settings.admin_token.encode(), timestamp.encode(), "sha256").hexdigest()


def _valid_admin_session(value: str | None) -> bool:
    if not value or not settings.admin_token:
        return False
    try:
        timestamp, signature = value.split(".", 1)
        issued_at = int(timestamp)
    except (ValueError, TypeError):
        return False
    now = int(time.time())
    if issued_at > now + 60 or now - issued_at > ADMIN_SESSION_TTL:
        return False
    return _constant_time_equal(signature, _session_signature(timestamp))


def _login_key(request: Request) -> str:
    # Trust the proxy-provided address only when explicitly enabled. nginx
    # overwrites X-Real-IP with the peer address; without the flag the header is
    # spoofable and must not be used for a security decision.
    if settings.admin_trust_proxy_headers:
        forwarded = request.headers.get("x-real-ip", "").strip()
        if forwarded:
            return forwarded
    return request.client.host if request.client else "unknown"


def _login_retry_after(key: str) -> int:
    entry = _LOGIN_FAILURES.get(key)
    if entry is None:
        return 0
    _count, started, locked_until = entry
    now = time.monotonic()
    if locked_until:
        if now < locked_until:
            return max(1, int(locked_until - now))
        _LOGIN_FAILURES.pop(key, None)
    elif now - started >= settings.admin_login_lock_seconds:
        # Forget a stale window that never reached the lockout threshold.
        _LOGIN_FAILURES.pop(key, None)
    return 0


def _record_login_failure(key: str) -> None:
    now = time.monotonic()
    count, started, locked_until = _LOGIN_FAILURES.get(key, (0, now, 0.0))
    if (locked_until and now >= locked_until) or now - started >= settings.admin_login_lock_seconds:
        count, started, locked_until = 0, now, 0.0
    count += 1
    if count >= settings.admin_login_max_attempts:
        locked_until = now + settings.admin_login_lock_seconds
    _LOGIN_FAILURES[key] = (count, started, locked_until)


async def authorized(
    request: Request,
    x_admin_token: str | None = Header(default=None),
):
    if x_admin_token:
        if settings.admin_token and _constant_time_equal(x_admin_token, settings.admin_token):
            return
        if (
            settings.admin_token
            and request.method in _SAFE_METHODS
            and settings.admin_readonly_token
            and _constant_time_equal(x_admin_token, settings.admin_readonly_token)
        ):
            return
    if _valid_admin_session(request.cookies.get(ADMIN_SESSION_COOKIE)):
        return
    raise HTTPException(401, "Invalid admin token")


async def authorized_metrics(
    request: Request,
    x_admin_token: str | None = Header(default=None),
    x_metrics_token: str | None = Header(default=None),
):
    if (
        settings.metrics_token
        and x_metrics_token
        and _constant_time_equal(x_metrics_token, settings.metrics_token)
    ):
        return
    await authorized(request, x_admin_token)


def notification_token_digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


async def integration_token(session, secret: str, purpose: str) -> NotificationToken | None:
    return await session.scalar(select(NotificationToken).where(
        NotificationToken.digest == notification_token_digest(secret),
        NotificationToken.revoked_at.is_(None),
        NotificationToken.purpose == purpose,
    ))


async def authorized_notification(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    x_notification_token: str | None = Header(default=None, include_in_schema=False),
    x_admin_token: str | None = Header(default=None),
) -> NotificationToken | None:
    api_key = x_api_key if x_api_key is not None else x_notification_token
    if api_key and settings.notification_token and _constant_time_equal(
        api_key, settings.notification_token
    ):
        return None
    if api_key and api_key.startswith("ntf_"):
        async with db.Session() as session:
            token = await integration_token(session, api_key, "notification")
        if token:
            return token
    elif x_api_key is None:
        await authorized(request, x_admin_token)
        return None
    raise HTTPException(401, "Invalid notification API key")


router = APIRouter()


@router.post("/api/v1/admin/login")
async def admin_login(credentials: AdminLogin, request: Request, response: Response):
    key = _login_key(request)
    retry_after = _login_retry_after(key)
    if retry_after:
        raise HTTPException(
            429,
            "Too many failed login attempts",
            headers={"Retry-After": str(retry_after)},
        )
    if not settings.admin_token or not _constant_time_equal(
        credentials.token, settings.admin_token
    ):
        _record_login_failure(key)
        raise HTTPException(401, "Invalid admin token")

    _LOGIN_FAILURES.pop(key, None)
    response.headers["Cache-Control"] = "no-store"
    timestamp = str(int(time.time()))
    response.set_cookie(
        ADMIN_SESSION_COOKIE,
        f"{timestamp}.{_session_signature(timestamp)}",
        max_age=ADMIN_SESSION_TTL,
        httponly=True,
        secure=settings.admin_cookie_secure,
        samesite="strict",
        path="/",
    )
    return {"authenticated": True}


@router.get("/api/v1/admin/session")
async def admin_session(request: Request):
    if not _valid_admin_session(request.cookies.get(ADMIN_SESSION_COOKIE)):
        raise HTTPException(401, "Admin session required")
    return {"authenticated": True}


@router.post("/api/v1/admin/logout", status_code=204)
async def admin_logout(response: Response):
    response.delete_cookie(ADMIN_SESSION_COOKIE, path="/", httponly=True, samesite="strict")
    response.status_code = 204
    return response
