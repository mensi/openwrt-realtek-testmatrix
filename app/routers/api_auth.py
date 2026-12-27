from __future__ import annotations

import collections
import re
import secrets
import time
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse

from app.auth import (
    LOCAL_ADMIN_LOGIN,
    OAUTH_STATE_COOKIE,
    OAUTH_STATE_MAX_AGE_S,
    SESSION_COOKIE,
    SESSION_MAX_AGE_S,
    CurrentUser,
    ensure_local_admin_user,
    generate_api_token,
    get_optional_user,
    get_settings,
    require_admin,
    require_session_contributor,
    sign_oauth_state,
    sign_session,
    upsert_github_user,
    verify_oauth_state,
)
from app.config import Settings
from app.db import get_conn
from app.models import BootstrapLoginRequest, TokenCreateRequest, UserAdminUpdate
from app.storage import utc_now_iso

router = APIRouter()

HOST_HEADER_RE = re.compile(r"^[A-Za-z0-9._-]+(?::\d{1,5})?\Z")
_BOOTSTRAP_FAILS: dict[str, collections.deque[float]] = {}
_BOOTSTRAP_MAX_FAILS = 5
_BOOTSTRAP_WINDOW_S = 60.0


def _first_header_val(val: str | None) -> str:
    if not val:
        return ""
    return val.split(",", 1)[0].strip()


def _client_ip(request: Request, settings: Settings) -> str:
    if settings.trust_proxy_headers:
        xff = request.headers.get("x-forwarded-for", "")
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            # Rightmost entry is appended by the trusted local reverse proxy
            return parts[-1][:64]
    return request.client.host if request.client else "unknown"


def _is_https_request(request: Request, settings: Settings) -> bool:
    if settings.public_base_url:
        return settings.public_base_url.lower().startswith("https://")
    if settings.trust_proxy_headers:
        xfp = _first_header_val(request.headers.get("x-forwarded-proto")).lower()
        if xfp in ("http", "https"):
            return xfp == "https"
    return request.url.scheme == "https"


def _external_origin(request: Request, settings: Settings) -> str:
    if settings.public_base_url:
        return settings.public_base_url
    scheme = "https" if _is_https_request(request, settings) else "http"
    host = ""
    if settings.trust_proxy_headers:
        cand = _first_header_val(request.headers.get("x-forwarded-host"))
        if cand and HOST_HEADER_RE.match(cand):
            host = cand
    if not host:
        cand = request.headers.get("host") or request.url.netloc
        host = cand if HOST_HEADER_RE.match(cand) else request.url.netloc
    return f"{scheme}://{host}"


def _set_session_cookie(response: Response, request: Request, settings: Settings, user_id: int) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        sign_session(settings, user_id),
        max_age=SESSION_MAX_AGE_S,
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request, settings),
    )


@router.get("/auth/github/login")
async def github_login(request: Request, settings: Settings = Depends(get_settings)):
    if not settings.github_oauth_configured:
        raise HTTPException(status_code=501, detail="GitHub OAuth is not configured on this server")
    state = secrets.token_urlsafe(24)
    redirect_uri = settings.github_redirect_uri or f"{_external_origin(request, settings)}/auth/github/callback"
    params = urlencode(
        {
            "client_id": settings.github_client_id,
            "redirect_uri": redirect_uri,
            "state": state,
        }
    )
    resp = RedirectResponse(url=f"https://github.com/login/oauth/authorize?{params}", status_code=302)
    resp.set_cookie(
        OAUTH_STATE_COOKIE,
        sign_oauth_state(settings, state),
        max_age=OAUTH_STATE_MAX_AGE_S,
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request, settings),
    )
    return resp


@router.get("/auth/github/callback")
async def github_callback(
    request: Request,
    code: str = "",
    state: str = "",
    settings: Settings = Depends(get_settings),
):
    if not settings.github_oauth_configured:
        raise HTTPException(status_code=501, detail="GitHub OAuth is not configured on this server")
    cookie_state = request.cookies.get(OAUTH_STATE_COOKIE, "")
    if not code or not verify_oauth_state(settings, cookie_state, state):
        raise HTTPException(status_code=400, detail="Invalid OAuth state or missing code")

    redirect_uri = settings.github_redirect_uri or f"{_external_origin(request, settings)}/auth/github/callback"
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            tok_resp = await client.post(
                "https://github.com/login/oauth/access_token",
                data={
                    "client_id": settings.github_client_id,
                    "client_secret": settings.github_client_secret,
                    "code": code,
                    "redirect_uri": redirect_uri,
                },
                headers={"Accept": "application/json"},
            )
            tok_resp.raise_for_status()
            access_token = tok_resp.json().get("access_token")
            if not access_token:
                raise HTTPException(status_code=400, detail="GitHub OAuth token exchange failed")

            user_resp = await client.get(
                "https://api.github.com/user",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/vnd.github+json",
                },
            )
            user_resp.raise_for_status()
            gh = user_resp.json()
            gh_id = int(gh["id"])
            gh_login = str(gh["login"])
            gh_avatar = gh.get("avatar_url")
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError, KeyError):
        raise HTTPException(status_code=502, detail="GitHub OAuth exchange failed") from None

    user_id = upsert_github_user(
        settings,
        github_id=gh_id,
        github_login=gh_login,
        avatar_url=gh_avatar,
    )
    resp = RedirectResponse(url="/", status_code=302)
    resp.delete_cookie(OAUTH_STATE_COOKIE)
    _set_session_cookie(resp, request, settings, user_id)
    return resp


@router.post("/api/auth/bootstrap")
def bootstrap_login(
    body: BootstrapLoginRequest,
    request: Request,
    response: Response,
    settings: Settings = Depends(get_settings),
):
    if not settings.bootstrap_enabled:
        raise HTTPException(status_code=403, detail="Bootstrap authentication is disabled")

    client_ip = _client_ip(request, settings)
    now = time.monotonic()
    if len(_BOOTSTRAP_FAILS) > 1024:
        stale = [ip for ip, dq in _BOOTSTRAP_FAILS.items() if not dq or now - dq[-1] > _BOOTSTRAP_WINDOW_S]
        for ip in stale:
            _BOOTSTRAP_FAILS.pop(ip, None)
    q = _BOOTSTRAP_FAILS.setdefault(client_ip, collections.deque())
    while q and now - q[0] > _BOOTSTRAP_WINDOW_S:
        q.popleft()
    if len(q) >= _BOOTSTRAP_MAX_FAILS:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed bootstrap login attempts; try again later",
        )

    if not secrets.compare_digest(body.token.strip(), settings.bootstrap_admin_token):
        q.append(now)
        raise HTTPException(status_code=401, detail="Invalid bootstrap admin token")

    q.clear()
    user_id = ensure_local_admin_user(settings)
    _set_session_cookie(response, request, settings, user_id)
    return {"ok": True, "github_login": LOCAL_ADMIN_LOGIN, "is_admin": True, "is_approved": True}


@router.post("/api/auth/logout")
def logout(response: Response):
    response.delete_cookie(SESSION_COOKIE)
    return {"ok": True}


@router.get("/api/me")
def get_me(
    user: CurrentUser | None = Depends(get_optional_user),
    settings: Settings = Depends(get_settings),
):
    pending_count = 0
    if user and user.is_admin and user.auth_via == "session":
        with get_conn(settings.db_path) as conn:
            pending_count = conn.execute(
                "SELECT COUNT(*) AS c FROM users WHERE is_approved = 0"
            ).fetchone()["c"]
    return {
        "user": (
            {
                "id": user.id,
                "github_login": user.github_login,
                "avatar_url": user.avatar_url,
                "is_admin": user.is_admin,
                "is_approved": user.is_approved,
                "auth_via": user.auth_via,
            }
            if user
            else None
        ),
        "github_oauth_configured": settings.github_oauth_configured,
        "bootstrap_enabled": settings.bootstrap_enabled,
        "pending_approvals": pending_count,
    }


@router.get("/api/tokens")
def list_tokens(
    user: CurrentUser = Depends(require_session_contributor),
    settings: Settings = Depends(get_settings),
):
    with get_conn(settings.db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, name, token_prefix, created_at, last_used_at, revoked_at
            FROM api_tokens
            WHERE user_id = ?
            ORDER BY created_at DESC
            """,
            (user.id,),
        ).fetchall()
    return {"tokens": [dict(r) for r in rows]}


@router.post("/api/tokens", status_code=201)
def create_token(
    body: TokenCreateRequest,
    user: CurrentUser = Depends(require_session_contributor),
    settings: Settings = Depends(get_settings),
):
    raw_token, prefix, tok_hash = generate_api_token()
    now = utc_now_iso()
    with get_conn(settings.db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO api_tokens (user_id, name, token_prefix, token_sha256, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user.id, body.name.strip(), prefix, tok_hash, now),
        )
        token_id = int(cur.lastrowid)
    return {
        "id": token_id,
        "name": body.name.strip(),
        "token_prefix": prefix,
        "token": raw_token,
        "created_at": now,
    }


@router.delete("/api/tokens/{token_id}")
def revoke_token(
    token_id: int,
    user: CurrentUser = Depends(require_session_contributor),
    settings: Settings = Depends(get_settings),
):
    with get_conn(settings.db_path) as conn:
        cur = conn.execute(
            "UPDATE api_tokens SET revoked_at = ? WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
            (utc_now_iso(), token_id, user.id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Token not found")
    return {"ok": True}


@router.get("/api/admin/users")
def admin_list_users(
    _admin: CurrentUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
):
    with get_conn(settings.db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, github_id, github_login, avatar_url, is_admin, is_approved, created_at
            FROM users
            ORDER BY is_approved ASC, created_at DESC
            """
        ).fetchall()
    return {
        "users": [
            {
                **dict(r),
                "is_admin": bool(r["is_admin"]),
                "is_approved": bool(r["is_approved"]),
            }
            for r in rows
        ]
    }


@router.patch("/api/admin/users/{user_id}")
def admin_update_user(
    user_id: int,
    body: UserAdminUpdate,
    admin: CurrentUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
):
    if user_id == admin.id and (body.is_admin is False or body.is_approved is False):
        raise HTTPException(
            status_code=400,
            detail="Cannot remove your own admin or approval status",
        )
    with get_conn(settings.db_path) as conn:
        row = conn.execute("SELECT id, is_approved, is_admin FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="User not found")
        new_approved = int(body.is_approved) if body.is_approved is not None else row["is_approved"]
        new_admin = int(body.is_admin) if body.is_admin is not None else row["is_admin"]
        if new_admin:
            new_approved = 1
        conn.execute(
            "UPDATE users SET is_approved = ?, is_admin = ? WHERE id = ?",
            (new_approved, new_admin, user_id),
        )
    return {"ok": True, "id": user_id, "is_approved": bool(new_approved), "is_admin": bool(new_admin)}
