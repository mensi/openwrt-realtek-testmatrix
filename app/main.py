from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import BASE_DIR, Settings
from app.db import init_db
from app.git_sync import GitMirror
from app.routers import api_auth, api_matrix, api_reports, api_targets

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or Settings()
    init_db(cfg.db_path)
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

    app.include_router(api_auth.router)
    app.include_router(api_matrix.router)
    app.include_router(api_reports.router)
    app.include_router(api_targets.router)

    static_dir: Path = BASE_DIR / "static"
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

        @app.get("/", include_in_schema=False)
        def serve_index():
            return FileResponse(static_dir / "index.html")

    return app


app = create_app()
