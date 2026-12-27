from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.auth import CurrentUser, get_settings, require_contributor
from app.config import Settings
from app.db import get_conn
from app.models import ReportSubmission
from app.storage import delete_report, ingest_report

router = APIRouter()


@router.post("/api/reports", status_code=201)
async def submit_report(
    request: Request,
    user: CurrentUser = Depends(require_contributor),
    settings: Settings = Depends(get_settings),
):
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
        res = ingest_report(
            settings,
            git_mirror,
            submission,
            user_id=user.id,
            submitter_login=user.github_login,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    # Check if any newly submitted cherry-pick has already merged into main
    if res["cherry_pick_ids"]:
        git_mirror.detect_merged_cherry_picks()

    return res


@router.get("/api/reports/{report_id}")
def get_report_detail(report_id: str, settings: Settings = Depends(get_settings)):
    with get_conn(settings.db_path) as conn:
        row = conn.execute("SELECT json_path FROM reports WHERE id = ?", (report_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Report not found")
        json_path = settings.data_dir / row["json_path"]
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
            "SELECT id, user_id, submitter_login FROM reports WHERE id = ?", (report_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Report not found")
        is_owner = (row["user_id"] is not None and int(row["user_id"]) == user.id) or (
            row["submitter_login"].lower() == user.github_login.lower()
        )
        if not (user.is_admin or is_owner):
            raise HTTPException(status_code=403, detail="Only the submitter or an admin can delete this report")

    deleted = delete_report(settings, report_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Report not found")
    return {"ok": True, "deleted": report_id}
