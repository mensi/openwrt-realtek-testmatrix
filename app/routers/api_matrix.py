from __future__ import annotations

import base64
import binascii
import json
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from app.auth import get_settings
from app.case_diff import diff_case_maps, load_case_maps, needs_case_diff
from app.catalog import load_catalog
from app.config import Settings
from app.db import get_conn
from app.models import RESERVED_JS_NAMES
from app.storage import SOC_FAMILY_ORDER

router = APIRouter()

TEST_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
MAX_CURSOR_LEN = 512
_ORDER_BY_SQL = (
    "t.base_main_position DESC, t.base_committed_at DESC, t.base_sha DESC, "
    "t.is_main_only ASC, t.latest_activity_at DESC, t.target_key ASC"
)


def _encode_cursor(row: Any) -> str:
    payload = {
        "p": int(row["base_main_position"]),
        "c": str(row["base_committed_at"] or ""),
        "s": str(row["base_sha"]),
        "m": int(row["is_main_only"]),
        "a": str(row["latest_activity_at"] or ""),
        "k": str(row["target_key"]),
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(token: str) -> dict[str, Any]:
    if not token or len(token) > MAX_CURSOR_LEN:
        raise HTTPException(status_code=400, detail="Invalid pagination cursor")
    try:
        padded = token + ("=" * (-len(token) % 4))
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("cursor must be object")
        return {
            "p": int(data["p"]),
            "c": str(data["c"]),
            "s": str(data["s"]),
            "m": int(data["m"]),
            "a": str(data["a"]),
            "k": str(data["k"]),
        }
    except (ValueError, KeyError, TypeError, UnicodeDecodeError, binascii.Error) as exc:
        raise HTTPException(status_code=400, detail="Invalid pagination cursor") from exc


def _keyset_where_clause(c: dict[str, Any]) -> tuple[str, list[Any]]:
    """Lexicographic keyset predicate matching _ORDER_BY_SQL with leading B-tree range bound."""
    sql = """(
        t.base_main_position <= ?
        AND (
            t.base_main_position < ?
            OR (
                t.base_main_position = ?
                AND (
                    t.base_committed_at < ?
                    OR (
                        t.base_committed_at = ?
                        AND (
                            t.base_sha < ?
                            OR (
                                t.base_sha = ?
                                AND (
                                    t.is_main_only > ?
                                    OR (
                                        t.is_main_only = ?
                                        AND (
                                            t.latest_activity_at < ?
                                            OR (t.latest_activity_at = ? AND t.target_key > ?)
                                        )
                                    )
                                )
                            )
                        )
                    )
                )
            )
        )
    )"""
    params: list[Any] = [
        c["p"],
        c["p"],
        c["p"],
        c["c"],
        c["c"],
        c["s"],
        c["s"],
        c["m"],
        c["m"],
        c["a"],
        c["a"],
        c["k"],
    ]
    return sql, params


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _search_where_clause(query_text: str) -> tuple[str, list[Any]]:
    escaped = _escape_like(query_text.strip())
    pat = f"%{escaped}%"
    pr_str = query_text.strip().lstrip("#")
    pr_num = int(pr_str) if (pr_str.isascii() and pr_str.isdigit() and len(pr_str) <= 9) else None

    cp_cond = "(cp.subject LIKE ? ESCAPE '\\' OR cp.note LIKE ? ESCAPE '\\' OR cp.orig_sha LIKE ? ESCAPE '\\'"
    cp_params: list[Any] = [pat, pat, pat]
    if pr_num is not None:
        cp_cond += " OR cp.pr_number = ?"
        cp_params.append(pr_num)
    cp_cond += ")"

    sql = f"""(
        COALESCE(gc.sha, t.base_sha) LIKE ? ESCAPE '\\'
        OR COALESCE(gc.short_sha, '') LIKE ? ESCAPE '\\'
        OR COALESCE(gc.subject, '') LIKE ? ESCAPE '\\'
        OR COALESCE(gc.author_name, '') LIKE ? ESCAPE '\\'
        OR EXISTS (
            SELECT 1
            FROM target_cherry_picks tcp
            JOIN cherry_picks cp ON cp.patch_id = tcp.patch_id
            WHERE tcp.target_key = t.target_key
              AND {cp_cond}
        )
    )"""
    params: list[Any] = [pat, pat, pat, pat, *cp_params]
    return sql, params


def _format_commit(row: Any, fallback_sha: str) -> dict[str, Any]:
    if row is None:
        return {
            "sha": fallback_sha,
            "short_sha": fallback_sha[:10],
            "subject": f"OpenWrt {fallback_sha[:10]}",
            "author_name": "",
            "committed_at": "",
            "main_position": None,
            "touches_realtek": 0,
        }
    return {
        "sha": row["sha"],
        "short_sha": row["short_sha"] or row["sha"][:10],
        "subject": row["subject"] or "",
        "author_name": row["author_name"] or "",
        "committed_at": row["committed_at"] or "",
        "main_position": row["main_position"],
        "touches_realtek": int(row["touches_realtek"] or 0),
    }


def _load_cherry_picks_for_targets(conn: Any, target_keys: list[str]) -> tuple[dict[str, list[str]], dict[str, dict[str, Any]]]:
    if not target_keys:
        return {}, {}
    placeholders = ",".join("?" for _ in target_keys)
    tcp_rows = conn.execute(
        f"SELECT target_key, seq, patch_id FROM target_cherry_picks WHERE target_key IN ({placeholders}) ORDER BY target_key, seq ASC",
        target_keys,
    ).fetchall()
    cp_by_target: dict[str, list[str]] = {}
    patch_ids: list[str] = []
    seen_pids: set[str] = set()
    for r in tcp_rows:
        cp_by_target.setdefault(r["target_key"], []).append(r["patch_id"])
        if r["patch_id"] not in seen_pids:
            seen_pids.add(r["patch_id"])
            patch_ids.append(r["patch_id"])

    cherry_picks: dict[str, dict[str, Any]] = {}
    if patch_ids:
        pid_ph = ",".join("?" for _ in patch_ids)
        cp_rows = conn.execute(
            f"""
            SELECT cp.patch_id, cp.orig_sha, cp.subject, cp.author_name, cp.authored_at,
                   cp.pr_number, cp.git_ref, cp.note, cp.has_patch_file, cp.merged_in_sha,
                   gc.short_sha AS merged_in_short_sha, gc.subject AS merged_in_subject
            FROM cherry_picks cp
            LEFT JOIN git_commits gc ON gc.sha = cp.merged_in_sha
            WHERE cp.patch_id IN ({pid_ph})
            """,
            patch_ids,
        ).fetchall()
        cherry_picks = {
            r["patch_id"]: {
                **dict(r),
                "has_patch_file": bool(r["has_patch_file"]),
            }
            for r in cp_rows
        }
    return cp_by_target, cherry_picks


def _compute_window_baselines(
    conn: Any,
    *,
    oldest_row: Any,
    visible_target_keys: set[str],
    device_slugs: list[str],
    catalog_test_ids: set[str],
    max_commits: int = 30,
) -> dict[str, dict[str, dict[str, Any]]]:
    if not device_slugs or not catalog_test_ids:
        return {}
    oldest_pos = int(oldest_row["base_main_position"])
    oldest_cat = str(oldest_row["base_committed_at"] or "")
    oldest_sha = str(oldest_row["base_sha"])

    cur = conn.execute(
        """
        SELECT t.target_key, t.base_sha, gc.short_sha
        FROM targets t
        LEFT JOIN git_commits gc ON gc.sha = t.base_sha
        WHERE t.is_main_only = 1
          AND t.base_main_position <= ?
          AND (
              t.base_main_position < ?
              OR (
                  t.base_main_position = ?
                  AND (
                      t.base_committed_at < ?
                      OR (t.base_committed_at = ? AND t.base_sha <= ?)
                  )
              )
          )
        ORDER BY t.base_main_position DESC, t.base_committed_at DESC, t.base_sha DESC
        """,
        (oldest_pos, oldest_pos, oldest_pos, oldest_cat, oldest_cat, oldest_sha),
    )

    baselines: dict[str, dict[str, dict[str, Any]]] = {}
    remaining = {slug: set(catalog_test_ids) for slug in device_slugs}
    inspected = 0

    while inspected < max_commits and any(remaining.values()):
        batch = cur.fetchmany(10)
        if not batch:
            break
        for cand in batch:
            tk = cand["target_key"]
            if tk in visible_target_keys:
                continue
            inspected += 1
            if inspected > max_commits:
                break

            base_sha = cand["base_sha"]
            base_short = cand["short_sha"] or base_sha[:10]

            rep_rows = conn.execute(
                """
                SELECT id, device_slug
                FROM reports
                WHERE target_key = ?
                ORDER BY COALESCE(finished_at, submitted_at) DESC, submitted_at DESC
                """,
                (tk,),
            ).fetchall()
            if not rep_rows:
                continue

            rep_ids = [r["id"] for r in rep_rows if r["device_slug"] in remaining and remaining[r["device_slug"]]]
            if not rep_ids:
                continue

            rep_to_dev = {r["id"]: r["device_slug"] for r in rep_rows}
            rep_ph = ",".join("?" for _ in rep_ids)
            rt_rows = conn.execute(
                f"""
                SELECT report_id, test_id, status, raw_result, pass_count, fail_count,
                       skip_count, note_count, kernel_warns, left_count, duration_s
                FROM report_tests
                WHERE report_id IN ({rep_ph})
                """,
                rep_ids,
            ).fetchall()
            rt_by_rep: dict[str, list[Any]] = {}
            for rt in rt_rows:
                rt_by_rep.setdefault(rt["report_id"], []).append(rt)

            # Iterate newest-to-oldest report so latest test_id result on this commit wins
            for rid in rep_ids:
                dev = rep_to_dev[rid]
                needed = remaining.get(dev)
                if not needed:
                    continue
                dev_map = baselines.setdefault(dev, {})
                for rt in rt_by_rep.get(rid, ()):
                    tid = rt["test_id"]
                    if tid in needed:
                        dev_map[tid] = {
                            "s": rt["status"],
                            "r": rt["raw_result"],
                            "p": rt["pass_count"],
                            "f": rt["fail_count"],
                            "k": rt["skip_count"],
                            "n": rt["note_count"],
                            "kw": rt["kernel_warns"],
                            "lf": rt["left_count"],
                            "d": rt["duration_s"],
                            "base_sha": base_sha,
                            "base_short_sha": base_short,
                            "report_id": rid,
                        }
                        needed.discard(tid)

            if not any(remaining.values()):
                break

    return baselines


@router.get("/api/catalog")
def get_catalog(settings: Settings = Depends(get_settings)):
    return load_catalog(settings)


@router.get("/api/matrix")
def get_matrix(
    limit: int = Query(20, ge=1, le=100),
    cursor: str | None = Query(None),
    include_merged: bool = Query(True),
    q: str | None = Query(None, max_length=120),
    settings: Settings = Depends(get_settings),
):
    catalog = load_catalog(settings)
    catalog_test_ids = {t["id"] for t in catalog.get("tests", [])}

    cursor_data = _decode_cursor(cursor) if cursor else None
    search_q = (q or "").strip()

    with get_conn(settings.db_path) as conn:
        dev_rows = conn.execute(
            "SELECT slug, board_name, display_name, soc_family, soc_model FROM devices"
        ).fetchall()
        devices = sorted(
            [dict(r) for r in dev_rows],
            key=lambda d: (SOC_FAMILY_ORDER.get(d["soc_family"], 99), d["soc_family"], d["display_name"].lower()),
        )

        base_filters: list[str] = []
        base_params: list[Any] = []
        if not include_merged:
            base_filters.append("t.all_merged = 0")
        if search_q:
            s_sql, s_params = _search_where_clause(search_q)
            base_filters.append(s_sql)
            base_params.extend(s_params)

        join_gc = "LEFT JOIN git_commits gc ON gc.sha = t.base_sha" if search_q else ""
        base_where = f"WHERE {' AND '.join(base_filters)}" if base_filters else ""

        total_targets = conn.execute(
            f"SELECT COUNT(*) AS c FROM targets t {join_gc} {base_where}",
            base_params,
        ).fetchone()["c"]

        page_filters = list(base_filters)
        page_params = list(base_params)
        if cursor_data is not None:
            k_sql, k_params = _keyset_where_clause(cursor_data)
            page_filters.append(k_sql)
            page_params.extend(k_params)

        page_where = f"WHERE {' AND '.join(page_filters)}" if page_filters else ""
        raw_target_rows = conn.execute(
            f"""
            SELECT t.target_key, t.base_sha, t.is_main_only, t.created_at, t.latest_activity_at,
                   t.base_main_position, t.base_committed_at, t.all_merged
            FROM targets t
            {join_gc}
            {page_where}
            ORDER BY {_ORDER_BY_SQL}
            LIMIT ?
            """,
            [*page_params, limit + 1],
        ).fetchall()

        has_more = len(raw_target_rows) > limit
        target_rows = raw_target_rows[:limit]
        next_cursor = _encode_cursor(target_rows[-1]) if (has_more and target_rows) else None

        target_keys = [r["target_key"] for r in target_rows]
        base_shas = list(dict.fromkeys(r["base_sha"] for r in target_rows))

        main_commits: list[dict[str, Any]] = []
        if base_shas:
            sha_ph = ",".join("?" for _ in base_shas)
            mc_rows = conn.execute(
                f"""
                SELECT sha, short_sha, subject, author_name, committed_at, main_position, touches_realtek
                FROM git_commits
                WHERE sha IN ({sha_ph})
                ORDER BY (main_position IS NOT NULL) DESC, main_position DESC, committed_at DESC
                """,
                base_shas,
            ).fetchall()
            mc_by_sha = {r["sha"]: dict(r) for r in mc_rows}
            # Ensure deterministic newest-first order matching target_rows base_shas
            ordered_shas = sorted(
                base_shas,
                key=lambda s: (
                    mc_by_sha.get(s, {}).get("main_position") is not None,
                    mc_by_sha.get(s, {}).get("main_position") or -1,
                    mc_by_sha.get(s, {}).get("committed_at") or "",
                ),
                reverse=True,
            )
            main_commits = [_format_commit(mc_by_sha.get(s), s) for s in ordered_shas]

            for idx, mc in enumerate(main_commits):
                if idx + 1 < len(main_commits):
                    pos_cur = mc.get("main_position")
                    pos_prev = main_commits[idx + 1].get("main_position")
                    if pos_cur is not None and pos_prev is not None and pos_cur > pos_prev:
                        mc["commits_since_older"] = pos_cur - pos_prev
                    else:
                        mc["commits_since_older"] = None
                else:
                    pos_cur = mc.get("main_position")
                    if pos_cur is not None and has_more:
                        older_row = conn.execute(
                            """
                            SELECT base_main_position
                            FROM targets
                            WHERE base_main_position >= 0 AND base_main_position < ?
                            ORDER BY base_main_position DESC
                            LIMIT 1
                            """,
                            (pos_cur,),
                        ).fetchone()
                        if older_row and int(older_row["base_main_position"]) < pos_cur:
                            mc["commits_since_older"] = pos_cur - int(older_row["base_main_position"])
                        else:
                            mc["commits_since_older"] = None
                    else:
                        mc["commits_since_older"] = None

        cp_by_target, cherry_picks = _load_cherry_picks_for_targets(conn, target_keys)
        targets = [
            {
                "target_key": r["target_key"],
                "base_sha": r["base_sha"],
                "is_main_only": bool(r["is_main_only"]),
                "all_merged": bool(r["all_merged"]),
                "cherry_pick_ids": cp_by_target.get(r["target_key"], []),
                "created_at": r["created_at"],
                "latest_activity_at": r["latest_activity_at"],
            }
            for r in target_rows
        ]

        reports: list[dict[str, Any]] = []
        if target_keys:
            tk_ph = ",".join("?" for _ in target_keys)
            rep_rows = conn.execute(
                f"""
                SELECT id, target_key, device_slug, submitter_login, suite_version,
                       kernel_version, openwrt_rev, loops, is_partial, tested_count,
                       pass_tests, fail_tests, skip_tests, abort_tests, submitted_at, finished_at
                FROM reports
                WHERE target_key IN ({tk_ph})
                ORDER BY COALESCE(finished_at, submitted_at) ASC, submitted_at ASC
                """,
                target_keys,
            ).fetchall()

            rep_ids = [r["id"] for r in rep_rows]
            tests_by_report: dict[str, dict[str, Any]] = {}
            if rep_ids:
                rid_ph = ",".join("?" for _ in rep_ids)
                rt_rows = conn.execute(
                    f"""
                    SELECT report_id, test_id, status, raw_result, pass_count, fail_count,
                           skip_count, note_count, kernel_warns, left_count, duration_s
                    FROM report_tests
                    WHERE report_id IN ({rid_ph})
                    """,
                    rep_ids,
                ).fetchall()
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

        window_baselines: dict[str, dict[str, dict[str, Any]]] = {}
        if target_rows:
            window_baselines = _compute_window_baselines(
                conn,
                oldest_row=target_rows[-1],
                visible_target_keys=set(target_keys),
                device_slugs=[d["slug"] for d in devices],
                catalog_test_ids=catalog_test_ids,
            )

        # Attach case-level diffs against each test's resolved baseline (only for non-trivial ok/fail pairs)
        if reports and main_commits:
            merged_cells: dict[tuple[str, str], dict[str, tuple[str, dict[str, Any]]]] = {}
            for r in reports:
                cell = merged_cells.setdefault((r["target_key"], r["device_slug"]), {})
                for tid, tdata in r["tests"].items():
                    cell[tid] = (r["id"], tdata)

            main_target_by_sha = {t["base_sha"]: t["target_key"] for t in targets if t["is_main_only"]}
            stacks_by_base: dict[str, list[str]] = {}
            for t in targets:
                if not t["is_main_only"]:
                    stacks_by_base.setdefault(t["base_sha"], []).append(t["target_key"])

            def _find_matrix_baseline(dev_slug: str, tid: str, start_idx: int) -> tuple[str, dict[str, Any]] | None:
                for i in range(start_idx, len(main_commits)):
                    mt_key = main_target_by_sha.get(main_commits[i]["sha"])
                    if not mt_key:
                        continue
                    hit = merged_cells.get((mt_key, dev_slug), {}).get(tid)
                    if hit is not None:
                        return hit
                wb = window_baselines.get(dev_slug, {}).get(tid)
                if wb and wb.get("report_id"):
                    return (wb["report_id"], wb)
                return None

            diff_pairs: list[tuple[str, str, str]] = []
            needed_rids: set[str] = set()
            device_slugs = [d["slug"] for d in devices]

            for m_idx, mc in enumerate(main_commits):
                sha = mc["sha"]
                for st_key in stacks_by_base.get(sha, ()):
                    for dev_slug in device_slugs:
                        cell = merged_cells.get((st_key, dev_slug))
                        if not cell:
                            continue
                        for tid, (curr_rid, curr_sum) in cell.items():
                            base_hit = _find_matrix_baseline(dev_slug, tid, m_idx)
                            if base_hit and needs_case_diff(curr_sum, base_hit[1]):
                                diff_pairs.append((curr_rid, base_hit[0], tid))
                                needed_rids.add(curr_rid)
                                needed_rids.add(base_hit[0])

                mt_key = main_target_by_sha.get(sha)
                if mt_key:
                    for dev_slug in device_slugs:
                        cell = merged_cells.get((mt_key, dev_slug))
                        if not cell:
                            continue
                        for tid, (curr_rid, curr_sum) in cell.items():
                            base_hit = _find_matrix_baseline(dev_slug, tid, m_idx + 1)
                            if base_hit and needs_case_diff(curr_sum, base_hit[1]):
                                diff_pairs.append((curr_rid, base_hit[0], tid))
                                needed_rids.add(curr_rid)
                                needed_rids.add(base_hit[0])

            if needed_rids:
                case_maps = load_case_maps(conn, needed_rids)
                for curr_rid, base_rid, tid in diff_pairs:
                    diff = diff_case_maps(case_maps.get((curr_rid, tid)), case_maps.get((base_rid, tid)))
                    if diff is not None:
                        tests_by_report[curr_rid][tid]["cd"] = {**diff, "b": base_rid}

    return {
        "catalog": catalog,
        "devices": devices,
        "main_commits": main_commits,
        "targets": targets,
        "cherry_picks": cherry_picks,
        "reports": reports,
        "window_baselines": window_baselines,
        "pagination": {
            "limit": limit,
            "returned_targets": len(targets),
            "total_targets": total_targets,
            "has_more": has_more,
            "next_cursor": next_cursor,
        },
    }


@router.get("/api/tests/{test_id}/history")
def get_test_history(
    test_id: str,
    device: str | None = Query(None, max_length=120),
    include_cherrypicks: bool = Query(True),
    include_merged: bool = Query(True),
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = Query(None),
    settings: Settings = Depends(get_settings),
):
    if not TEST_ID_RE.match(test_id) or test_id.lower() in RESERVED_JS_NAMES:
        raise HTTPException(status_code=400, detail="Invalid test_id")

    catalog = load_catalog(settings)
    test_meta = next((t for t in catalog.get("tests", []) if t["id"] == test_id), None)
    if test_meta is None:
        test_meta = {"id": test_id, "category": "unknown", "loops": None, "summary": ""}

    cursor_data = _decode_cursor(cursor) if cursor else None

    with get_conn(settings.db_path) as conn:
        dev_rows = conn.execute(
            "SELECT slug, board_name, display_name, soc_family, soc_model FROM devices"
        ).fetchall()
        devices = sorted(
            [dict(r) for r in dev_rows],
            key=lambda d: (SOC_FAMILY_ORDER.get(d["soc_family"], 99), d["soc_family"], d["display_name"].lower()),
        )

        exists_clauses = ["r.target_key = t.target_key", "rt.test_id = ?"]
        exists_params: list[Any] = [test_id]
        if device:
            exists_clauses.append("r.device_slug = ?")
            exists_params.append(device)

        outer_filters = [
            f"""EXISTS (
                SELECT 1
                FROM reports r
                JOIN report_tests rt ON rt.report_id = r.id
                WHERE {' AND '.join(exists_clauses)}
            )"""
        ]
        outer_params: list[Any] = [*exists_params]

        if not include_cherrypicks:
            outer_filters.append("t.is_main_only = 1")
        if not include_merged:
            outer_filters.append("t.all_merged = 0")
        if cursor_data is not None:
            k_sql, k_params = _keyset_where_clause(cursor_data)
            outer_filters.append(k_sql)
            outer_params.extend(k_params)

        raw_target_rows = conn.execute(
            f"""
            SELECT t.target_key, t.base_sha, t.is_main_only, t.created_at, t.latest_activity_at,
                   t.base_main_position, t.base_committed_at, t.all_merged
            FROM targets t
            WHERE {' AND '.join(outer_filters)}
            ORDER BY {_ORDER_BY_SQL}
            LIMIT ?
            """,
            [*outer_params, limit + 1],
        ).fetchall()

        has_more = len(raw_target_rows) > limit
        target_rows = raw_target_rows[:limit]
        next_cursor = _encode_cursor(target_rows[-1]) if (has_more and target_rows) else None

        target_keys = [r["target_key"] for r in target_rows]
        base_shas = list(dict.fromkeys(r["base_sha"] for r in target_rows))

        mc_by_sha: dict[str, dict[str, Any]] = {}
        if base_shas:
            sha_ph = ",".join("?" for _ in base_shas)
            for row in conn.execute(
                f"SELECT sha, short_sha, subject, author_name, committed_at, main_position, touches_realtek FROM git_commits WHERE sha IN ({sha_ph})",
                base_shas,
            ).fetchall():
                mc_by_sha[row["sha"]] = dict(row)

        cp_by_target, cherry_picks = _load_cherry_picks_for_targets(conn, target_keys)

        results_by_target: dict[str, dict[str, dict[str, Any]]] = {}
        if target_keys:
            tk_ph = ",".join("?" for _ in target_keys)
            dev_filter = "AND r.device_slug = ?" if device else ""
            res_params: list[Any] = [test_id, *target_keys]
            if device:
                res_params.append(device)

            # Ascending time order so later submissions overwrite earlier ones per (target_key, device_slug)
            rows = conn.execute(
                f"""
                SELECT r.target_key, r.device_slug, r.id AS report_id, r.submitter_login,
                       COALESCE(r.finished_at, r.submitted_at) AS run_at,
                       rt.status, rt.raw_result, rt.pass_count, rt.fail_count,
                       rt.skip_count, rt.note_count, rt.kernel_warns, rt.left_count, rt.duration_s
                FROM reports r
                JOIN report_tests rt ON rt.report_id = r.id
                WHERE rt.test_id = ?
                  AND r.target_key IN ({tk_ph})
                  {dev_filter}
                ORDER BY COALESCE(r.finished_at, r.submitted_at) ASC, r.submitted_at ASC
                """,
                res_params,
            ).fetchall()
            for r in rows:
                results_by_target.setdefault(r["target_key"], {})[r["device_slug"]] = {
                    "s": r["status"],
                    "r": r["raw_result"],
                    "p": r["pass_count"],
                    "f": r["fail_count"],
                    "k": r["skip_count"],
                    "n": r["note_count"],
                    "kw": r["kernel_warns"],
                    "lf": r["left_count"],
                    "d": r["duration_s"],
                    "report_id": r["report_id"],
                    "submitter_login": r["submitter_login"],
                    "finished_at": r["run_at"],
                }

        # Older main-only baseline beyond this page so the bottom row still shows an accurate delta
        older_baselines: dict[str, dict[str, Any]] = {}
        if target_rows:
            older_baselines = _compute_window_baselines(
                conn,
                oldest_row=target_rows[-1],
                visible_target_keys=set(target_keys),
                device_slugs=[device] if device else [d["slug"] for d in devices],
                catalog_test_ids={test_id},
            )
        older_by_device = {
            dev: dev_tests[test_id]
            for dev, dev_tests in older_baselines.items()
            if test_id in dev_tests
        }

        entries = [
            {
                "target_key": r["target_key"],
                "is_main_only": bool(r["is_main_only"]),
                "all_merged": bool(r["all_merged"]),
                "latest_activity_at": r["latest_activity_at"],
                "base_commit": _format_commit(mc_by_sha.get(r["base_sha"]), r["base_sha"]),
                "cherry_picks": [
                    cherry_picks[pid]
                    for pid in cp_by_target.get(r["target_key"], [])
                    if pid in cherry_picks
                ],
                "results": results_by_target.get(r["target_key"], {}),
            }
            for r in target_rows
        ]

        if entries:
            hist_pairs: list[tuple[dict[str, Any], str]] = []
            hist_rids: set[str] = set()
            for idx, entry in enumerate(entries):
                start_idx = idx + 1 if entry["is_main_only"] else idx
                for dev_slug, res in entry["results"].items():
                    base_res: dict[str, Any] | None = None
                    for j in range(start_idx, len(entries)):
                        cand = entries[j]
                        if not cand["is_main_only"]:
                            continue
                        cand_res = cand["results"].get(dev_slug)
                        if cand_res is not None:
                            base_res = cand_res
                            break
                    if base_res is None:
                        base_res = older_by_device.get(dev_slug)
                    if base_res and base_res.get("report_id") and needs_case_diff(res, base_res):
                        hist_pairs.append((res, base_res["report_id"]))
                        hist_rids.add(res["report_id"])
                        hist_rids.add(base_res["report_id"])

            if hist_rids:
                hist_case_maps = load_case_maps(conn, hist_rids, test_id=test_id)
                for res, base_rid in hist_pairs:
                    diff = diff_case_maps(
                        hist_case_maps.get((res["report_id"], test_id)),
                        hist_case_maps.get((base_rid, test_id)),
                    )
                    if diff is not None:
                        res["cd"] = {**diff, "b": base_rid}

    return {
        "test": test_meta,
        "devices": devices,
        "entries": entries,
        "older_baselines": older_by_device,
        "pagination": {
            "limit": limit,
            "returned": len(entries),
            "has_more": has_more,
            "next_cursor": next_cursor,
        },
    }


@router.get("/api/overview")
def get_overview(
    include_cherrypicks: bool = Query(default=True),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Return latest main result (plus previous main baseline) and in-flight PR results per (device, test)."""
    catalog = load_catalog(settings)
    catalog_test_ids = {t["id"] for t in catalog.get("tests", []) if t.get("id")}

    with get_conn(settings.db_path) as conn:
        device_rows = conn.execute(
            "SELECT slug, board_name, display_name, soc_family, soc_model FROM devices"
        ).fetchall()
        devices = sorted(
            [dict(d) for d in device_rows],
            key=lambda d: (
                SOC_FAMILY_ORDER.get(d["soc_family"], 99),
                d["display_name"],
                d["slug"],
            ),
        )

        latest_main: dict[str, dict[str, dict[str, Any]]] = {}
        in_flight: dict[str, dict[str, dict[str, Any]]] = {}
        needed_shas: set[str] = set()
        needed_cp_targets: set[str] = set()

        for dev in devices:
            slug = dev["slug"]
            dev_latest: dict[str, dict[str, Any]] = {}
            remaining_prev = set(catalog_test_ids)

            cur = conn.execute(
                """
                SELECT r.id, r.target_key, r.submitter_login, r.finished_at,
                       r.pass_tests, r.fail_tests, r.skip_tests, r.is_partial,
                       t.base_sha, t.base_main_position
                FROM reports r
                JOIN targets t ON t.target_key = r.target_key
                WHERE r.device_slug = ? AND t.is_main_only = 1
                ORDER BY t.base_main_position DESC,
                         COALESCE(t.base_committed_at, t.created_at) DESC,
                         r.finished_at DESC
                LIMIT 40
                """,
                (slug,),
            )

            while True:
                batch = cur.fetchmany(10)
                if not batch:
                    break

                report_by_id = {r["id"]: r for r in batch}
                placeholders = ",".join("?" for _ in report_by_id)
                rt_rows = conn.execute(
                    f"""
                    SELECT report_id, test_id, status, raw_result, pass_count, fail_count,
                           skip_count, note_count, kernel_warns, left_count, duration_s
                    FROM report_tests
                    WHERE report_id IN ({placeholders})
                    """,
                    list(report_by_id.keys()),
                ).fetchall()

                tests_by_report: dict[str, list[Any]] = {}
                for rt in rt_rows:
                    tests_by_report.setdefault(rt["report_id"], []).append(rt)

                for rep in batch:
                    rep_id = rep["id"]
                    tkey = rep["target_key"]
                    for rt in tests_by_report.get(rep_id, []):
                        tid = rt["test_id"]
                        summary = {
                            "s": rt["status"],
                            "r": rt["raw_result"],
                            "p": rt["pass_count"],
                            "f": rt["fail_count"],
                            "k": rt["skip_count"],
                            "n": rt["note_count"],
                            "kw": rt["kernel_warns"],
                            "lf": rt["left_count"],
                            "d": rt["duration_s"],
                        }
                        if tid not in dev_latest:
                            dev_latest[tid] = {
                                **summary,
                                "target_key": tkey,
                                "base_sha": rep["base_sha"],
                                "base_main_position": rep["base_main_position"],
                                "report_id": rep_id,
                                "finished_at": rep["finished_at"],
                                "submitter_login": rep["submitter_login"],
                                "pass_tests": rep["pass_tests"],
                                "fail_tests": rep["fail_tests"],
                                "skip_tests": rep["skip_tests"],
                                "is_partial": rep["is_partial"],
                                "prev": None,
                            }
                            needed_shas.add(rep["base_sha"])
                        elif (
                            dev_latest[tid]["prev"] is None
                            and dev_latest[tid]["target_key"] != tkey
                        ):
                            dev_latest[tid]["prev"] = {
                                **summary,
                                "target_key": tkey,
                                "base_sha": rep["base_sha"],
                                "report_id": rep_id,
                            }
                            needed_shas.add(rep["base_sha"])
                            remaining_prev.discard(tid)

                if catalog_test_ids and not remaining_prev:
                    break

            latest_main[slug] = dev_latest

            if include_cherrypicks:
                dev_inflight: dict[str, dict[str, Any]] = {}
                cp_cur = conn.execute(
                    """
                    SELECT r.id, r.target_key, r.submitter_login, r.finished_at,
                           r.pass_tests, r.fail_tests, r.skip_tests, r.is_partial,
                           t.base_sha, t.base_main_position
                    FROM reports r
                    JOIN targets t ON t.target_key = r.target_key
                    WHERE r.device_slug = ?
                      AND t.is_main_only = 0
                      AND t.all_merged = 0
                    ORDER BY t.base_main_position DESC,
                             t.latest_activity_at DESC,
                             r.finished_at DESC
                    LIMIT 30
                    """,
                    (slug,),
                )
                while True:
                    batch = cp_cur.fetchmany(10)
                    if not batch:
                        break

                    report_by_id = {r["id"]: r for r in batch}
                    placeholders = ",".join("?" for _ in report_by_id)
                    rt_rows = conn.execute(
                        f"""
                        SELECT report_id, test_id, status, raw_result, pass_count, fail_count,
                               skip_count, note_count, kernel_warns, left_count, duration_s
                        FROM report_tests
                        WHERE report_id IN ({placeholders})
                        """,
                        list(report_by_id.keys()),
                    ).fetchall()

                    tests_by_report: dict[str, list[Any]] = {}
                    for rt in rt_rows:
                        tests_by_report.setdefault(rt["report_id"], []).append(rt)

                    for rep in batch:
                        rep_id = rep["id"]
                        tkey = rep["target_key"]
                        cp_pos = rep["base_main_position"]
                        for rt in tests_by_report.get(rep_id, []):
                            tid = rt["test_id"]
                            if tid in dev_inflight:
                                continue
                            main_entry = dev_latest.get(tid)
                            if main_entry is not None:
                                main_pos = main_entry["base_main_position"]
                                if main_pos >= 0 and cp_pos < main_pos:
                                    continue
                            dev_inflight[tid] = {
                                "s": rt["status"],
                                "r": rt["raw_result"],
                                "p": rt["pass_count"],
                                "f": rt["fail_count"],
                                "k": rt["skip_count"],
                                "n": rt["note_count"],
                                "kw": rt["kernel_warns"],
                                "lf": rt["left_count"],
                                "d": rt["duration_s"],
                                "target_key": tkey,
                                "base_sha": rep["base_sha"],
                                "base_main_position": cp_pos,
                                "report_id": rep_id,
                                "finished_at": rep["finished_at"],
                                "submitter_login": rep["submitter_login"],
                                "pass_tests": rep["pass_tests"],
                                "fail_tests": rep["fail_tests"],
                                "skip_tests": rep["skip_tests"],
                                "is_partial": rep["is_partial"],
                                "cherry_pick_ids": [],
                            }
                            needed_shas.add(rep["base_sha"])
                            needed_cp_targets.add(tkey)

                in_flight[slug] = dev_inflight
            else:
                in_flight[slug] = {}

        commits: dict[str, dict[str, Any]] = {}
        if needed_shas:
            sha_list = sorted(needed_shas)
            placeholders = ",".join("?" for _ in sha_list)
            commit_rows = conn.execute(
                f"""
                SELECT sha, short_sha, subject, author_name, committed_at, main_position, touches_realtek
                FROM git_commits
                WHERE sha IN ({placeholders})
                """,
                sha_list,
            ).fetchall()
            commit_map = {c["sha"]: c for c in commit_rows}
            for sha in sha_list:
                commits[sha] = _format_commit(commit_map.get(sha), sha)

        cp_by_target, cherry_picks = _load_cherry_picks_for_targets(
            conn, sorted(needed_cp_targets)
        )
        for dev_inflight in in_flight.values():
            for entry in dev_inflight.values():
                entry["cherry_pick_ids"] = cp_by_target.get(entry["target_key"], [])

        ov_pairs: list[tuple[dict[str, Any], str, str]] = []
        ov_rids: set[str] = set()
        for dev in devices:
            slug = dev["slug"]
            dev_main = latest_main.get(slug, {})
            for tid, main_entry in dev_main.items():
                prev = main_entry.get("prev")
                if prev and needs_case_diff(main_entry, prev):
                    ov_pairs.append((main_entry, prev["report_id"], tid))
                    ov_rids.add(main_entry["report_id"])
                    ov_rids.add(prev["report_id"])
            for tid, inf_entry in in_flight.get(slug, {}).items():
                main_entry = dev_main.get(tid)
                if main_entry and needs_case_diff(inf_entry, main_entry):
                    ov_pairs.append((inf_entry, main_entry["report_id"], tid))
                    ov_rids.add(inf_entry["report_id"])
                    ov_rids.add(main_entry["report_id"])

        if ov_rids:
            ov_case_maps = load_case_maps(conn, ov_rids)
            for entry, base_rid, tid in ov_pairs:
                diff = diff_case_maps(
                    ov_case_maps.get((entry["report_id"], tid)),
                    ov_case_maps.get((base_rid, tid)),
                )
                if diff is not None:
                    entry["cd"] = {**diff, "b": base_rid}

    return {
        "catalog": catalog,
        "devices": devices,
        "commits": commits,
        "cherry_picks": cherry_picks,
        "latest_main": latest_main,
        "in_flight": in_flight,
    }
