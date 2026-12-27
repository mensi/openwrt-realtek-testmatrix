from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.auth import CurrentUser, get_settings, require_contributor
from app.config import Settings
from app.db import get_conn
from app.models import ReportSubmission
from app.storage import delete_report, ingest_report, safe_path_under

router = APIRouter()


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
    try:
        res = await asyncio.to_thread(
            ingest_report,
            settings,
            git_mirror,
            submission,
            user_id=user.id,
            submitter_login=user.github_login,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if res["cherry_pick_ids"]:
        await asyncio.to_thread(git_mirror.detect_merged_cherry_picks)

    return res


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
