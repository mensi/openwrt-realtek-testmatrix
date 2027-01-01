from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, HTTPException, Request, status
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.config import Settings
from app.db import get_conn
from app.storage import utc_now_iso

SESSION_COOKIE = "rtm_session"
OAUTH_STATE_COOKIE = "rtm_oauth_state"
SESSION_MAX_AGE_S = 14 * 24 * 3600
OAUTH_STATE_MAX_AGE_S = 600
LOCAL_ADMIN_LOGIN = "@local-admin"


@dataclass
class CurrentUser:
    id: int
    github_login: str
    avatar_url: str | None
    is_admin: bool
    is_approved: bool
    auth_via: str  # "session" | "token"


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def _session_serializer(settings: Settings) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.secret_key, salt="rtm-session-v1")


def _oauth_state_serializer(settings: Settings) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.secret_key, salt="rtm-oauth-state-v1")


def sign_session(settings: Settings, user_id: int) -> str:
    return _session_serializer(settings).dumps({"uid": user_id})


def verify_session(settings: Settings, cookie_val: str) -> int | None:
    try:
        data = _session_serializer(settings).loads(cookie_val, max_age=SESSION_MAX_AGE_S)
        uid = data.get("uid")
        return int(uid) if uid is not None else None
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return None


def sign_oauth_state(settings: Settings, state: str) -> str:
    return _oauth_state_serializer(settings).dumps({"s": state})


def verify_oauth_state(settings: Settings, cookie_val: str, expected_state: str) -> bool:
    if not cookie_val or not expected_state:
        return False
    try:
        data = _oauth_state_serializer(settings).loads(cookie_val, max_age=OAUTH_STATE_MAX_AGE_S)
        stored = str(data.get("s", ""))
        return bool(stored) and secrets.compare_digest(stored, expected_state)
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return False


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_api_token() -> tuple[str, str, str]:
    raw = f"rtm_{secrets.token_urlsafe(24)}"
    return raw, raw[:10], hash_token(raw)


def _row_to_user(row: Any, auth_via: str) -> CurrentUser:
    return CurrentUser(
        id=int(row["id"]),
        github_login=row["github_login"],
        avatar_url=row["avatar_url"],
        is_admin=bool(row["is_admin"]),
        is_approved=bool(row["is_approved"]),
        auth_via=auth_via,
    )


def get_optional_user(request: Request, settings: Settings = Depends(get_settings)) -> CurrentUser | None:
    # 1. Check Bearer token first
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        raw_tok = auth_header[7:].strip()
        if raw_tok:
            tok_hash = hash_token(raw_tok)
            with get_conn(settings.db_path) as conn:
                row = conn.execute(
                    """
                    SELECT u.id, u.github_login, u.avatar_url, u.is_admin, u.is_approved, t.id AS tok_id
                    FROM api_tokens t
                    JOIN users u ON u.id = t.user_id
                    WHERE t.token_sha256 = ? AND t.revoked_at IS NULL
                    """,
                    (tok_hash,),
                ).fetchone()
                if row:
                    conn.execute(
                        "UPDATE api_tokens SET last_used_at = ? WHERE id = ?",
                        (utc_now_iso(), row["tok_id"]),
                    )
                    return _row_to_user(row, auth_via="token")
        return None

    # 2. Check signed session cookie
    cookie_val = request.cookies.get(SESSION_COOKIE)
    if not cookie_val:
        return None
    uid = verify_session(settings, cookie_val)
    if uid is None:
        return None
    with get_conn(settings.db_path) as conn:
        row = conn.execute(
            "SELECT id, github_login, avatar_url, is_admin, is_approved FROM users WHERE id = ?",
            (uid,),
        ).fetchone()
        if row:
            return _row_to_user(row, auth_via="session")
    return None


def require_user(user: CurrentUser | None = Depends(get_optional_user)) -> CurrentUser:
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    return user


def require_contributor(user: CurrentUser = Depends(require_user)) -> CurrentUser:
    if not (user.is_approved or user.is_admin):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is pending contributor approval by an administrator",
        )
    return user


def require_session_contributor(user: CurrentUser = Depends(require_contributor)) -> CurrentUser:
    if user.auth_via != "session":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Interactive session authentication is required for token management",
        )
    return user


def require_admin(user: CurrentUser = Depends(require_user)) -> CurrentUser:
    if user.auth_via != "session":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Interactive session authentication is required for admin actions",
        )
    if not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin privileges required")
    return user


def ensure_local_admin_user(settings: Settings) -> int:
    with get_conn(settings.db_path) as conn:
        # Migrate legacy 'local-admin' (github_id IS NULL) to '@local-admin'
        legacy = conn.execute(
            "SELECT id FROM users WHERE github_id IS NULL AND github_login = 'local-admin'"
        ).fetchone()
        if legacy:
            conn.execute(
                "UPDATE users SET github_login = ?, is_admin = 1, is_approved = 1 WHERE id = ?",
                (LOCAL_ADMIN_LOGIN, legacy["id"]),
            )
            return int(legacy["id"])

        row = conn.execute(
            "SELECT id FROM users WHERE github_id IS NULL AND github_login = ?",
            (LOCAL_ADMIN_LOGIN,),
        ).fetchone()
        if row:
            conn.execute("UPDATE users SET is_admin = 1, is_approved = 1 WHERE id = ?", (row["id"],))
            return int(row["id"])
        cur = conn.execute(
            """
            INSERT INTO users (github_id, github_login, avatar_url, is_admin, is_approved, created_at)
            VALUES (NULL, ?, NULL, 1, 1, ?)
            """,
            (LOCAL_ADMIN_LOGIN, utc_now_iso()),
        )
        return int(cur.lastrowid)


def upsert_github_user(
    settings: Settings,
    *,
    github_id: int,
    github_login: str,
    avatar_url: str | None,
) -> int:
    now = utc_now_iso()
    login_lower = github_login.lower()
    with get_conn(settings.db_path) as conn:
        # Never merge by mutable github_login: look up exclusively by immutable github_id
        existing = conn.execute(
            "SELECT id, is_admin, is_approved FROM users WHERE github_id = ?",
            (github_id,),
        ).fetchone()

        # If another row currently holds this login (e.g. a user renamed their GitHub handle),
        # rename the stale row's handle so UNIQUE(github_login) never collides or merges accounts.
        conflict = conn.execute(
            "SELECT id, github_login FROM users WHERE LOWER(github_login) = ? AND (github_id IS NULL OR github_id != ?)",
            (login_lower, github_id),
        ).fetchone()
        if conflict:
            conn.execute(
                "UPDATE users SET github_login = ? WHERE id = ?",
                (f"renamed-{conflict['id']}-{conflict['github_login']}", conflict["id"]),
            )

        # Prefer immutable numeric GitHub user IDs; when matching mutable login, refuse to
        # auto-promote a brand-new account if another row already held/renamed that login.
        id_is_admin = github_id in settings.admin_github_ids
        login_is_admin = (login_lower in settings.admin_github_users) and (conflict is None)

        if existing:
            is_admin = 1 if (existing["is_admin"] or id_is_admin or login_is_admin) else 0
            is_approved = 1 if (existing["is_approved"] or is_admin or settings.allow_all_github_users) else 0
            conn.execute(
                """
                UPDATE users SET github_login = ?, avatar_url = ?, is_admin = ?, is_approved = ?
                WHERE id = ?
                """,
                (github_login, avatar_url, is_admin, is_approved, existing["id"]),
            )
            return int(existing["id"])

        # Only grant admin automatically when explicitly listed in ADMIN_GITHUB_IDS or (if unclaimed) ADMIN_GITHUB_USERS
        is_admin = 1 if (id_is_admin or login_is_admin) else 0
        is_approved = 1 if (is_admin or settings.allow_all_github_users) else 0
        cur = conn.execute(
            """
            INSERT INTO users (github_id, github_login, avatar_url, is_admin, is_approved, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (github_id, github_login, avatar_url, is_admin, is_approved, now),
        )
        return int(cur.lastrowid)
