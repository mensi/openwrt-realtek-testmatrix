from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

from app.config import BASE_DIR, Settings
from app.db import get_conn, init_db
from app.git_sync import GitMirror
from app.routers import api_auth, api_matrix, api_reports, api_targets
from app.storage import backfill_report_test_cases

logger = logging.getLogger(__name__)

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' https://avatars.githubusercontent.com data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)

SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"strict-origin-when-cross-origin"),
    (b"content-security-policy", CSP_HEADER.encode("ascii")),
]

MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class _PayloadTooLarge(Exception):
    pass


class SecurityAndLimitMiddleware:
    """Pure ASGI middleware enforcing streaming body size limits, CSRF protection, and security headers."""

    def __init__(self, app, settings: Settings) -> None:
        self.app = app
        self.settings = settings

    async def _send_json_error(self, send, status_code: int, detail: str) -> None:
        body = json.dumps({"detail": detail}).encode("utf-8")
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
            *SECURITY_HEADERS,
        ]
        await send({"type": "http.response.start", "status": status_code, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET").upper()
        path = scope.get("path", "")
        raw_headers = {k.lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}

        # 1. CSRF check on cookie-authenticated / non-Bearer state-changing requests
        if method in MUTATING_METHODS:
            auth_hdr = raw_headers.get(b"authorization", "")
            has_bearer = auth_hdr.lower().startswith("bearer ")
            if not has_bearer:
                if raw_headers.get(b"x-requested-with", "").strip() != "rtm":
                    await self._send_json_error(send, 403, "Missing or invalid CSRF header (X-Requested-With)")
                    return
                sec_fetch = raw_headers.get(b"sec-fetch-site", "").strip().lower()
                if sec_fetch and sec_fetch not in ("same-origin", "none"):
                    await self._send_json_error(send, 403, "Cross-site request blocked")
                    return
                origin = raw_headers.get(b"origin", "").strip()
                if origin:
                    origin_host = urlsplit(origin).netloc.lower()
                    allowed_hosts = {raw_headers.get(b"host", "").lower()}
                    if self.settings.public_base_url:
                        allowed_hosts.add(urlsplit(self.settings.public_base_url).netloc.lower())
                    if self.settings.trust_proxy_headers:
                        xfh = raw_headers.get(b"x-forwarded-host", "").split(",", 1)[0].strip().lower()
                        if xfh:
                            allowed_hosts.add(xfh)
                    if origin_host not in allowed_hosts:
                        await self._send_json_error(send, 403, "Cross-origin request blocked")
                        return

        # 2. Streaming request body limit
        max_bytes = (
            self.settings.max_report_bytes
            if path in ("/api/reports", "/api/reports/upload") and method == "POST"
            else self.settings.max_default_body_bytes
        )
        cl_hdr = raw_headers.get(b"content-length", "").strip()
        if cl_hdr:
            try:
                if int(cl_hdr) > max_bytes:
                    await self._send_json_error(send, 413, f"Request body exceeds limit of {max_bytes} bytes")
                    return
            except ValueError:
                await self._send_json_error(send, 400, "Invalid Content-Length header")
                return

        received_bytes = 0

        async def limited_receive():
            nonlocal received_bytes
            message = await receive()
            if message["type"] == "http.request":
                chunk = message.get("body", b"")
                received_bytes += len(chunk)
                if received_bytes > max_bytes:
                    raise _PayloadTooLarge()
            return message

        # 3. Inject security headers on every response
        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {k.lower() for k, _ in headers}
                for hk, hv in SECURITY_HEADERS:
                    if hk not in existing:
                        headers.append((hk, hv))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, limited_receive, send_with_headers)
        except _PayloadTooLarge:
            await self._send_json_error(send, 413, f"Request body exceeds limit of {max_bytes} bytes")


class _CachedStaticFiles(StaticFiles):
    """StaticFiles wrapper that applies a fixed Cache-Control policy on 200/304 responses."""

    def __init__(self, *args, cache_control: str, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._cache_control = cache_control

    async def get_response(self, path: str, scope) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304):
            response.headers["Cache-Control"] = self._cache_control
        return response


def _compute_static_version(static_dir: Path) -> str:
    """Return a short deterministic content hash across all files under static_dir."""
    h = hashlib.sha256()
    for p in sorted(p for p in static_dir.rglob("*") if p.is_file()):
        h.update(p.relative_to(static_dir).as_posix().encode("utf-8"))
        h.update(b"\0")
        h.update(p.read_bytes())
        h.update(b"\0")
    return h.hexdigest()[:12]


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """Return True when If-None-Match matches '*' or contains a matching strong/weak ETag."""
    if not if_none_match:
        return False
    stripped = if_none_match.strip()
    if stripped == "*":
        return True
    for part in stripped.split(","):
        token = part.strip()
        if token.startswith("W/"):
            token = token[2:].strip()
        if token == etag:
            return True
    return False


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or Settings()
    init_db(cfg.db_path)
    backfill_report_test_cases(cfg)
    git_mirror = GitMirror(cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        sync_task: asyncio.Task | None = None
        if cfg.git_sync_interval_s > 0:
            async def _sync_loop():
                while True:
                    try:
                        await asyncio.to_thread(git_mirror.sync_all)
                    except Exception as exc:
                        logger.warning("Periodic git sync error: %s", exc)
                    await asyncio.sleep(cfg.git_sync_interval_s)

            sync_task = asyncio.create_task(_sync_loop())
        try:
            yield
        finally:
            if sync_task is not None:
                sync_task.cancel()
                try:
                    await sync_task
                except asyncio.CancelledError:
                    pass

    app = FastAPI(title="OpenWrt Realtek Test Matrix", lifespan=lifespan)
    app.state.settings = cfg
    app.state.git_mirror = git_mirror

    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(SecurityAndLimitMiddleware, settings=cfg)

    app.include_router(api_auth.router)
    app.include_router(api_matrix.router)
    app.include_router(api_reports.router)
    app.include_router(api_targets.router)

    @app.api_route("/healthz", methods=["GET", "HEAD"], include_in_schema=False)
    def healthz():
        try:
            with get_conn(cfg.db_path) as conn:
                conn.execute("SELECT 1").fetchone()
        except Exception:
            raise HTTPException(status_code=503, detail="Database unavailable") from None
        return {"status": "ok"}

    static_dir: Path = BASE_DIR / "static"
    if static_dir.is_dir():
        asset_version = _compute_static_version(static_dir)
        app.state.asset_version = asset_version
        version_prefix = f"/static/v/{asset_version}"

        # Mount versioned immutable prefix BEFORE /static so /static/v/<hash>/... resolves here.
        app.mount(
            version_prefix,
            _CachedStaticFiles(
                directory=str(static_dir),
                cache_control="public, max-age=31536000, immutable",
            ),
            name="static_versioned",
        )
        app.mount(
            "/static",
            _CachedStaticFiles(directory=str(static_dir), cache_control="no-cache"),
            name="static",
        )

        index_html = (static_dir / "index.html").read_text(encoding="utf-8")
        index_html = index_html.replace('"/static/styles.css"', f'"{version_prefix}/styles.css"')
        index_html = index_html.replace('"/static/js/app.js"', f'"{version_prefix}/js/app.js"')
        index_bytes = index_html.encode("utf-8")
        index_etag = f'"{asset_version}"'

        @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
        def serve_index(request: Request) -> Response:
            headers = {"Cache-Control": "no-cache", "ETag": index_etag}
            if _etag_matches(request.headers.get("if-none-match"), index_etag):
                return Response(status_code=304, headers=headers)
            if request.method == "HEAD":
                return Response(
                    status_code=200,
                    media_type="text/html; charset=utf-8",
                    headers={**headers, "Content-Length": str(len(index_bytes))},
                )
            return Response(
                content=index_bytes,
                media_type="text/html; charset=utf-8",
                headers=headers,
            )

    return app


app = create_app()
