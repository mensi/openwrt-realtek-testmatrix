from __future__ import annotations

import re
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse

from app.auth import CurrentUser, get_settings, require_contributor
from app.config import Settings
from app.db import get_conn
from app.models import CherryPickUpdate
from app.storage import PATCH_ID_RE, safe_path_under, utc_now_iso

router = APIRouter()
SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


@router.get("/api/targets/latest")
def get_latest_targets(
    order: Literal["activity", "commit_date"] = Query("activity"),
    untested_by: str | None = Query(None, description="Device slug to filter for untested targets"),
    include_cherrypicks: bool = Query(True),
    min_tests: int = Query(1, ge=1, le=256),
    limit: int = Query(1, ge=1, le=50),
    settings: Settings = Depends(get_settings),
):
    with get_conn(settings.db_path) as conn:
        order_sql = (
            "t.latest_activity_at DESC, t.base_main_position DESC, t.is_main_only ASC"
            if order == "activity"
            else "t.base_main_position DESC, t.base_committed_at DESC, t.is_main_only ASC, t.latest_activity_at DESC"
        )
        where_parts = ["EXISTS (SELECT 1 FROM reports r WHERE r.target_key = t.target_key)"]
        if not include_cherrypicks:
            where_parts.append("t.is_main_only = 1")

        cur = conn.execute(
            f"""
            SELECT t.target_key, t.base_sha, t.is_main_only, t.created_at, t.latest_activity_at,
                   gc.short_sha, gc.subject, gc.author_name, gc.committed_at, gc.main_position
            FROM targets t
            LEFT JOIN git_commits gc ON gc.sha = t.base_sha
            WHERE {' AND '.join(where_parts)}
            ORDER BY {order_sql}
            """
        )

        results: list[dict[str, Any]] = []
        while len(results) < limit:
            batch = cur.fetchmany(25)
            if not batch:
                break
            for row in batch:
                tk = row["target_key"]
                rep_rows = conn.execute(
                    "SELECT id, device_slug, is_partial, tested_count FROM reports WHERE target_key = ?",
                    (tk,),
                ).fetchall()
                if not rep_rows:
                    continue

                tested_devices = sorted({r["device_slug"] for r in rep_rows})
                test_rows = conn.execute(
                    """
                    SELECT DISTINCT rt.test_id, r.device_slug
                    FROM report_tests rt
                    JOIN reports r ON r.id = rt.report_id
                    WHERE r.target_key = ?
                    """,
                    (tk,),
                ).fetchall()
                all_tested_tests = sorted({r["test_id"] for r in test_rows})
                if len(all_tested_tests) < min_tests:
                    continue

                missing_for_device: list[str] | None = None
                if untested_by:
                    dev_tests = {r["test_id"] for r in test_rows if r["device_slug"] == untested_by}
                    missing = sorted(set(all_tested_tests) - dev_tests)
                    if not missing:
                        continue
                    missing_for_device = missing

                cp_rows = conn.execute(
                    """
                    SELECT tcp.seq, cp.patch_id, cp.orig_sha, cp.subject, cp.author_name, cp.authored_at,
                           cp.pr_number, cp.git_ref, cp.note, cp.has_patch_file, cp.merged_in_sha
                    FROM target_cherry_picks tcp
                    JOIN cherry_picks cp ON cp.patch_id = tcp.patch_id
                    WHERE tcp.target_key = ?
                    ORDER BY tcp.seq ASC
                    """,
                    (tk,),
                ).fetchall()
                cherry_picks = [
                    {
                        "seq": c["seq"],
                        "patch_id": c["patch_id"],
                        "orig_sha": c["orig_sha"],
                        "subject": c["subject"],
                        "author_name": c["author_name"],
                        "authored_at": c["authored_at"],
                        "pr_number": c["pr_number"],
                        "git_ref": c["git_ref"],
                        "note": c["note"],
                        "has_patch": bool(c["has_patch_file"]),
                        "patch_url": f"/api/patches/{c['patch_id']}.patch" if c["has_patch_file"] else None,
                        "merged_in_sha": c["merged_in_sha"],
                    }
                    for c in cp_rows
                ]
                all_patches = all(cp["has_patch"] for cp in cherry_picks)
                is_full = any(not bool(r["is_partial"]) and int(r["tested_count"]) >= 20 for r in rep_rows)

                item: dict[str, Any] = {
                    "target_key": tk,
                    "is_main_only": bool(row["is_main_only"]),
                    "base_commit": {
                        "sha": row["base_sha"],
                        "short_sha": row["short_sha"] or row["base_sha"][:10],
                        "subject": row["subject"] or "",
                        "author_name": row["author_name"] or "",
                        "committed_at": row["committed_at"] or "",
                        "main_position": row["main_position"],
                    },
                    "cherry_picks": cherry_picks,
                    "all_patches_available": all_patches,
                    "patches_mbox_url": f"/api/targets/{tk}/patches.mbox" if cherry_picks else None,
                    "tested_devices": tested_devices,
                    "tested_tests": all_tested_tests,
                    "is_full_suite_tested": is_full,
                    "latest_activity_at": row["latest_activity_at"],
                }
                if missing_for_device is not None:
                    item["missing_tests_for_device"] = missing_for_device

                results.append(item)
                if len(results) >= limit:
                    break

    return {
        "target": results[0] if results else None,
        "targets": results,
    }


@router.get("/api/patches/{patch_id}.patch", response_class=PlainTextResponse)
def download_patch(patch_id: str, settings: Settings = Depends(get_settings)):
    if not PATCH_ID_RE.match(patch_id):
        raise HTTPException(status_code=400, detail="Invalid patch_id")
    try:
        path = safe_path_under(settings.patches_dir, settings.patches_dir / f"{patch_id}.patch")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid patch_id") from None
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Patch file not found")
    safe_name = SAFE_FILENAME_RE.sub("_", patch_id)
    return PlainTextResponse(
        path.read_text(encoding="utf-8"),
        media_type="text/x-diff",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}.patch"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/api/targets/{target_key}/patches.mbox", response_class=PlainTextResponse)
def download_target_mbox(target_key: str, settings: Settings = Depends(get_settings)):
    with get_conn(settings.db_path) as conn:
        cp_rows = conn.execute(
            """
            SELECT tcp.seq, cp.patch_id, cp.subject, cp.has_patch_file
            FROM target_cherry_picks tcp
            JOIN cherry_picks cp ON cp.patch_id = tcp.patch_id
            WHERE tcp.target_key = ?
            ORDER BY tcp.seq ASC
            """,
            (target_key,),
        ).fetchall()
    if not cp_rows:
        raise HTTPException(status_code=404, detail="Target has no cherry-pick patches")

    chunks: list[str] = []
    for row in cp_rows:
        pid = row["patch_id"]
        if not PATCH_ID_RE.match(pid):
            raise HTTPException(status_code=400, detail="Invalid patch_id")
        path = safe_path_under(settings.patches_dir, settings.patches_dir / f"{pid}.patch")
        if not path.is_file():
            raise HTTPException(
                status_code=404,
                detail=f"Patch file missing for cherry-pick {pid} ({row['subject']})",
            )
        text = path.read_text(encoding="utf-8")
        chunks.append(text if text.endswith("\n") else text + "\n")
    safe_name = SAFE_FILENAME_RE.sub("_", target_key)
    return PlainTextResponse(
        "\n".join(chunks),
        media_type="application/mbox",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}.mbox"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.patch("/api/cherrypicks/{patch_id}")
def update_cherry_pick(
    patch_id: str,
    body: CherryPickUpdate,
    user: CurrentUser = Depends(require_contributor),
    settings: Settings = Depends(get_settings),
):
    if not PATCH_ID_RE.match(patch_id):
        raise HTTPException(status_code=400, detail="Invalid patch_id")
    with get_conn(settings.db_path) as conn:
        row = conn.execute("SELECT patch_id FROM cherry_picks WHERE patch_id = ?", (patch_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Cherry-pick not found")
        fields = body.model_fields_set
        updates: list[str] = ["updated_at = ?", "updated_by = ?"]
        params: list[Any] = [utc_now_iso(), user.github_login]
        if "pr_number" in fields:
            updates.append("pr_number = ?")
            params.append(body.pr_number)
        if "git_ref" in fields:
            updates.append("git_ref = ?")
            params.append(body.git_ref)
        if "note" in fields:
            updates.append("note = ?")
            params.append(body.note)
        params.append(patch_id)
        conn.execute(f"UPDATE cherry_picks SET {', '.join(updates)} WHERE patch_id = ?", params)
        updated = conn.execute("SELECT * FROM cherry_picks WHERE patch_id = ?", (patch_id,)).fetchone()
    return {"ok": True, "cherry_pick": dict(updated)}
