from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from app.auth import get_settings
from app.catalog import load_catalog
from app.config import Settings
from app.db import get_conn
from app.storage import SOC_FAMILY_ORDER

router = APIRouter()


@router.get("/api/catalog")
def get_catalog(settings: Settings = Depends(get_settings)):
    return load_catalog(settings)


@router.get("/api/matrix")
def get_matrix(settings: Settings = Depends(get_settings)):
    catalog = load_catalog(settings)

    with get_conn(settings.db_path) as conn:
        dev_rows = conn.execute(
            "SELECT slug, board_name, display_name, soc_family, soc_model FROM devices"
        ).fetchall()
        devices = sorted(
            [dict(r) for r in dev_rows],
            key=lambda d: (SOC_FAMILY_ORDER.get(d["soc_family"], 99), d["soc_family"], d["display_name"].lower()),
        )

        # Only main commits referenced by at least one target (tested main commit or cherry-pick base)
        mc_rows = conn.execute(
            """
            SELECT DISTINCT gc.sha, gc.short_sha, gc.subject, gc.author_name, gc.committed_at, gc.main_position, gc.touches_realtek
            FROM targets t
            JOIN git_commits gc ON gc.sha = t.base_sha
            ORDER BY (gc.main_position IS NOT NULL) DESC, gc.main_position DESC, gc.committed_at DESC
            """
        ).fetchall()
        main_commits: list[dict[str, Any]] = [dict(r) for r in mc_rows]
        for idx, mc in enumerate(main_commits):
            if idx + 1 < len(main_commits):
                pos_cur = mc.get("main_position")
                pos_prev = main_commits[idx + 1].get("main_position")
                if pos_cur is not None and pos_prev is not None and pos_cur > pos_prev:
                    mc["commits_since_older"] = pos_cur - pos_prev
                else:
                    mc["commits_since_older"] = None
            else:
                mc["commits_since_older"] = None

        target_rows = conn.execute(
            """
            SELECT target_key, base_sha, is_main_only, created_at, latest_activity_at
            FROM targets
            ORDER BY latest_activity_at DESC
            """
        ).fetchall()
        tcp_rows = conn.execute(
            "SELECT target_key, seq, patch_id FROM target_cherry_picks ORDER BY target_key, seq ASC"
        ).fetchall()
        cp_by_target: dict[str, list[str]] = {}
        for r in tcp_rows:
            cp_by_target.setdefault(r["target_key"], []).append(r["patch_id"])

        targets = [
            {
                "target_key": r["target_key"],
                "base_sha": r["base_sha"],
                "is_main_only": bool(r["is_main_only"]),
                "cherry_pick_ids": cp_by_target.get(r["target_key"], []),
                "created_at": r["created_at"],
                "latest_activity_at": r["latest_activity_at"],
            }
            for r in target_rows
        ]

        cp_rows = conn.execute(
            """
            SELECT cp.patch_id, cp.orig_sha, cp.subject, cp.author_name, cp.authored_at,
                   cp.pr_number, cp.git_ref, cp.note, cp.has_patch_file, cp.merged_in_sha,
                   gc.short_sha AS merged_in_short_sha, gc.subject AS merged_in_subject
            FROM cherry_picks cp
            LEFT JOIN git_commits gc ON gc.sha = cp.merged_in_sha
            """
        ).fetchall()
        cherry_picks = {
            r["patch_id"]: {
                **dict(r),
                "has_patch_file": bool(r["has_patch_file"]),
            }
            for r in cp_rows
        }

        rep_rows = conn.execute(
            """
            SELECT id, target_key, device_slug, submitter_login, suite_version,
                   kernel_version, openwrt_rev, loops, is_partial, tested_count,
                   pass_tests, fail_tests, skip_tests, abort_tests, submitted_at, finished_at
            FROM reports
            ORDER BY COALESCE(finished_at, submitted_at) ASC, submitted_at ASC
            """
        ).fetchall()

        rt_rows = conn.execute(
            """
            SELECT report_id, test_id, status, raw_result, pass_count, fail_count,
                   skip_count, note_count, kernel_warns, left_count, duration_s
            FROM report_tests
            """
        ).fetchall()
        tests_by_report: dict[str, dict[str, Any]] = {}
        for r in rt_rows:
            tests_by_report.setdefault(r["report_id"], {})[r["test_id"]] = {
                "s": r["status"],
                "r": r["raw_result"],
                "p": r["pass_count"],
                "f": r["fail_count"],
                "k": r["skip_count"],
                "n": r["note_count"],
                "kw": r["kernel_warns"],
                "lf": r["left_count"],
                "d": r["duration_s"],
            }

        reports = [
            {
                **dict(r),
                "is_partial": bool(r["is_partial"]),
                "tests": tests_by_report.get(r["id"], {}),
            }
            for r in rep_rows
        ]

    return {
        "catalog": catalog,
        "devices": devices,
        "main_commits": main_commits,
        "targets": targets,
        "cherry_picks": cherry_picks,
        "reports": reports,
    }
