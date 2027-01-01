from __future__ import annotations

import asyncio
import json
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import ValidationError

from app.archive_parser import parse_log_archive
from app.auth import CurrentUser, get_settings, require_contributor
from app.catalog import load_catalog
from app.config import Settings
from app.db import get_conn
from app.models import ReportSubmission
from app.storage import delete_report, ingest_report, safe_path_under

router = APIRouter()
_UPLOAD_SEMAPHORE = asyncio.Semaphore(4)

ALLOWED_ARCHIVE_CONTENT_TYPES = frozenset(
    {
        "application/gzip",
        "application/x-gzip",
        "application/x-tar",
        "application/octet-stream",
    }
)


@router.post("/api/reports", status_code=201)
async def submit_report(
    request: Request,
    user: CurrentUser = Depends(require_contributor),
    settings: Settings = Depends(get_settings),
):
    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Content-Type must be application/json",
        )

    body_bytes = await request.body()
    if len(body_bytes) > settings.max_report_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"Report exceeds limit of {settings.max_report_bytes} bytes",
        )
    try:
        payload = json.loads(body_bytes.decode("utf-8"))
        submission = ReportSubmission.model_validate(payload)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Invalid report payload: {exc}") from exc

    git_mirror = request.app.state.git_mirror
    async with _UPLOAD_SEMAPHORE:
        try:
            res = await asyncio.to_thread(
                ingest_report,
                settings,
                git_mirror,
                submission,
                user_id=user.id,
                submitter_login=user.github_login,
            )
        except (ValueError, sqlite3.IntegrityError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        if res["cherry_pick_ids"]:
            await asyncio.to_thread(git_mirror.detect_merged_cherry_picks)

    return res


@router.post("/api/reports/upload", status_code=201)
async def upload_report_archive(
    request: Request,
    base_commit: str | None = Query(default=None, max_length=40),
    pr: list[int] | None = Query(default=None),
    note: str | None = Query(default=None, max_length=500),
    device_slug: str | None = Query(default=None, max_length=120),
    device_name: str | None = Query(default=None, max_length=160),
    board_name: str | None = Query(default=None, max_length=160),
    soc_family: str | None = Query(default=None, max_length=32),
    soc_model: str | None = Query(default=None, max_length=64),
    dirty: bool = Query(default=False),
    user: CurrentUser = Depends(require_contributor),
    settings: Settings = Depends(get_settings),
):
    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type not in ALLOWED_ARCHIVE_CONTENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=(
                "Content-Type must be application/gzip, application/x-gzip, "
                "application/x-tar, or application/octet-stream"
            ),
        )

    if pr:
        if len(pr) > 16:
            raise HTTPException(status_code=422, detail="At most 16 PR numbers may be specified")
        for n in pr:
            if n < 1 or n > 10_000_000:
                raise HTTPException(status_code=422, detail=f"Invalid PR number: {n}")

    body_bytes = await request.body()
    if not body_bytes:
        raise HTTPException(status_code=400, detail="Uploaded archive is empty")
    if len(body_bytes) > settings.max_report_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"Archive exceeds limit of {settings.max_report_bytes} bytes",
        )

    catalog = load_catalog(settings)
    known_order = [t["id"] for t in catalog.get("tests", []) if isinstance(t, dict) and t.get("id")]

    async with _UPLOAD_SEMAPHORE:
        try:
            submission, warnings = await asyncio.to_thread(
                parse_log_archive,
                body_bytes,
                known_order=known_order,
                base_commit=base_commit,
                pr_numbers=pr,
                note=note,
                device_slug=device_slug,
                device_name=device_name,
                board_name=board_name,
                soc_family=soc_family,
                soc_model=soc_model,
                dirty=dirty,
            )
        except (ValueError, ValidationError) as exc:
            raise HTTPException(status_code=422, detail=f"Invalid log archive: {exc}") from exc

        git_mirror = request.app.state.git_mirror
        try:
            res = await asyncio.to_thread(
                ingest_report,
                settings,
                git_mirror,
                submission,
                user_id=user.id,
                submitter_login=user.github_login,
            )
        except (ValueError, sqlite3.IntegrityError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        if res["cherry_pick_ids"]:
            await asyncio.to_thread(git_mirror.detect_merged_cherry_picks)

    return {**res, "tests_parsed": len(submission.tests), "warnings": warnings}


@router.get("/api/reports/{report_id}")
def get_report_detail(report_id: str, settings: Settings = Depends(get_settings)):
    with get_conn(settings.db_path) as conn:
        row = conn.execute("SELECT json_path FROM reports WHERE id = ?", (report_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Report not found")
        try:
            json_path = safe_path_under(settings.reports_dir, settings.data_dir / row["json_path"])
        except ValueError:
            raise HTTPException(status_code=404, detail="Report not found") from None
    if not json_path.is_file():
        raise HTTPException(status_code=404, detail="Report file missing on disk")
    return json.loads(json_path.read_text(encoding="utf-8"))


@router.delete("/api/reports/{report_id}")
def remove_report(
    report_id: str,
    user: CurrentUser = Depends(require_contributor),
    settings: Settings = Depends(get_settings),
):
    with get_conn(settings.db_path) as conn:
        row = conn.execute(
            "SELECT id, user_id FROM reports WHERE id = ?", (report_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Report not found")
        is_owner = row["user_id"] is not None and int(row["user_id"]) == user.id
        is_session_admin = user.is_admin and user.auth_via == "session"
        if not (is_session_admin or is_owner):
            raise HTTPException(
                status_code=403,
                detail="Only the submitter or an interactive admin session can delete this report",
            )

    deleted = delete_report(settings, report_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Report not found")
    return {"ok": True, "deleted": report_id}
