from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import secrets
import sqlite3
from pathlib import Path
from typing import Any

from app.case_diff import build_case_verdict_map
from app.config import Settings
from app.db import get_conn
from app.git_sync import GitMirror, compute_patch_id
from app.models import RESERVED_JS_NAMES, ReportSubmission

PATCH_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{6,64}\Z")
REPORT_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{3,80}\Z")
MULTI_MBOX_RE = re.compile(r"^From [0-9a-fA-F]{40} ", re.MULTILINE)
SOC_FAMILY_ORDER = {"RTL838x": 0, "RTL839x": 1, "RTL930x": 2, "RTL931x": 3}


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    if not slug:
        return "unknown-device"
    if slug in RESERVED_JS_NAMES:
        return f"device-{slug}"
    return slug


def normalize_soc_family(family: str, soc_model: str = "", system_type: str = "") -> str:
    text = f"{family} {soc_model} {system_type}".upper()
    for prefix, canonical in (
        ("RTL838", "RTL838x"),
        ("RTL839", "RTL839x"),
        ("RTL930", "RTL930x"),
        ("RTL931", "RTL931x"),
    ):
        if prefix in text:
            return canonical
    return "unknown"


def compute_target_key(base_sha: str, patch_ids: list[str]) -> str:
    if not patch_ids:
        return f"main:{base_sha[:12]}"
    digest = hashlib.sha256(",".join(patch_ids).encode("utf-8")).hexdigest()[:12]
    return f"stack:{base_sha[:12]}:{digest}"


def safe_path_under(base_dir: Path, target: Path) -> Path:
    resolved_base = base_dir.resolve()
    resolved_target = target.resolve()
    if not resolved_target.is_relative_to(resolved_base):
        raise ValueError("Resolved path escapes allowed directory")
    return resolved_target


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{secrets.token_hex(4)}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _strip_header_newlines(val: str) -> str:
    return re.sub(r"[\r\n]+", " ", val).strip()


def format_patch_mbox(
    patch_text: str,
    subject: str,
    author_name: str | None = None,
    authored_at: str | None = None,
    orig_sha: str | None = None,
) -> str:
    text = patch_text.replace("\r\n", "\n")
    if text.startswith("From ") and "\nSubject:" in text[:1024]:
        mbox = text if text.endswith("\n") else text + "\n"
    else:
        sha = orig_sha if (orig_sha and re.match(r"^[0-9a-fA-F]{40}\Z", orig_sha)) else "0" * 40
        clean_subject = _strip_header_newlines(subject)
        clean_author = _strip_header_newlines(author_name or "OpenWrt Contributor <contributor@openwrt.org>")
        if "<" not in clean_author:
            clean_author = f"{clean_author} <contributor@openwrt.org>"
        clean_date = _strip_header_newlines(authored_at or "Mon, 1 Jan 2026 00:00:00 +0000")
        header = (
            f"From {sha} Mon Sep 17 00:00:00 2001\n"
            f"From: {clean_author}\n"
            f"Date: {clean_date}\n"
            f"Subject: [PATCH] {clean_subject}\n"
            f"\n"
        )
        body = text if text.endswith("\n") else text + "\n"
        mbox = header + body

    # Reject any embedded mbox separator after line 1 (covers both 40-hex and RFC 4155 forms)
    _, _, rest = mbox.partition("\n")
    if re.search(r"^From ", rest, re.MULTILINE):
        raise ValueError("Each cherry-pick entry may contain at most one patch")
    return mbox


def refresh_target_merged_flags(conn: sqlite3.Connection, target_keys: list[str] | None = None) -> None:
    """Recompute denormalized targets.all_merged flag for cherry-pick stack targets."""
    sql = """
        UPDATE targets
        SET all_merged = CASE
            WHEN is_main_only = 1 THEN 0
            WHEN EXISTS (SELECT 1 FROM target_cherry_picks tcp WHERE tcp.target_key = targets.target_key)
             AND NOT EXISTS (
                 SELECT 1
                 FROM target_cherry_picks tcp
                 JOIN cherry_picks cp ON cp.patch_id = tcp.patch_id
                 WHERE tcp.target_key = targets.target_key
                   AND cp.merged_in_sha IS NULL
             ) THEN 1
            ELSE 0
        END
    """
    if target_keys is not None:
        if not target_keys:
            return
        placeholders = ",".join("?" for _ in target_keys)
        conn.execute(f"{sql} WHERE target_key IN ({placeholders})", target_keys)
    else:
        conn.execute(f"{sql} WHERE is_main_only = 0")


def ingest_report(
    settings: Settings,
    git_mirror: GitMirror,
    submission: ReportSubmission,
    *,
    user_id: int | None,
    submitter_login: str,
    submitted_at: str | None = None,
    report_id: str | None = None,
    write_json_file: bool = True,
) -> dict[str, Any]:
    now = submitted_at or utc_now_iso()

    # Device normalization
    dev = submission.device
    display_name = dev.display_name.strip() or dev.board_name.strip() or dev.slug or "Unknown Switch"
    device_slug = slugify(dev.slug or dev.board_name or display_name)
    soc_family = normalize_soc_family(dev.soc_family, dev.soc_model, dev.system_type)

    # Reject duplicate test IDs before writing anything to disk
    seen_test_ids: set[str] = set()
    for t in submission.tests:
        if t.id in seen_test_ids:
            raise ValueError(f"Duplicate test id: {t.id!r}")
        seen_test_ids.add(t.id)

    # Validate & prepare cherry-pick patches before touching disk or opening the DB write transaction
    normalized_cps: list[dict[str, Any]] = []
    pending_patch_writes: list[tuple[Path, str]] = []
    for cp in submission.target.cherry_picks:
        provided_pid = (cp.patch_id or "").strip()
        if provided_pid.lower() in RESERVED_JS_NAMES:
            raise ValueError(f"Reserved patch_id: {provided_pid!r}")
        has_patch = False

        if cp.patch and cp.patch.strip():
            mbox_text = format_patch_mbox(
                cp.patch,
                subject=cp.subject,
                author_name=cp.author_name,
                authored_at=cp.authored_at,
                orig_sha=cp.orig_sha,
            )
            computed_pid = compute_patch_id(mbox_text)
            if not computed_pid:
                raise ValueError(f"Submitted patch for {cp.subject!r} does not contain a valid diff")
            if provided_pid and provided_pid != computed_pid:
                raise ValueError(
                    f"Submitted patch_id {provided_pid!r} does not match computed git patch-id {computed_pid!r}"
                )
            pid = computed_pid
            if pid.lower() in RESERVED_JS_NAMES or not PATCH_ID_RE.match(pid):
                raise ValueError(f"Invalid patch_id: {pid!r}")
            patch_path = safe_path_under(settings.patches_dir, settings.patches_dir / f"{pid}.patch")
            if not patch_path.exists():
                pending_patch_writes.append((patch_path, mbox_text))
            has_patch = True
        else:
            pid = provided_pid
            if not pid and cp.pr_number:
                pid = f"pr-{cp.pr_number}"
            if not pid and cp.orig_sha:
                pid = f"sha-{cp.orig_sha[:12].lower()}"
            if not pid:
                pid = f"sub-{hashlib.sha256(cp.subject.encode('utf-8')).hexdigest()[:12]}"
            if pid.lower() in RESERVED_JS_NAMES or not PATCH_ID_RE.match(pid):
                raise ValueError(f"Invalid patch_id: {pid!r}")
            patch_path = safe_path_under(settings.patches_dir, settings.patches_dir / f"{pid}.patch")
            has_patch = patch_path.is_file()

        normalized_cps.append(
            {
                "patch_id": pid,
                "orig_sha": (cp.orig_sha or "").strip().lower() or None,
                "subject": _strip_header_newlines(cp.subject),
                "author_name": _strip_header_newlines(cp.author_name) if cp.author_name else None,
                "authored_at": _strip_header_newlines(cp.authored_at) if cp.authored_at else None,
                "pr_number": cp.pr_number,
                "git_ref": cp.git_ref,
                "note": cp.note,
                "has_patch_file": 1 if has_patch else 0,
            }
        )

    # Resolve base commit metadata via git OUTSIDE the SQLite write transaction
    commit_info = git_mirror.resolve_commit(submission.target.base_commit)
    base_sha = commit_info["sha"]
    patch_ids = [c["patch_id"] for c in normalized_cps]
    target_key = compute_target_key(base_sha, patch_ids)

    if not report_id:
        ts_compact = re.sub(r"[^0-9T]", "", now)[:15]
        report_id = f"{ts_compact}-{device_slug[:20]}-{secrets.token_hex(8)}"
    if not REPORT_ID_RE.match(report_id):
        raise ValueError(f"Invalid report_id: {report_id!r}")

    rel_json_path = f"reports/{report_id}.json"
    full_json_path = safe_path_under(settings.reports_dir, settings.data_dir / rel_json_path)

    # Summarize test counts
    pass_tests = sum(1 for t in submission.tests if t.status == "ok")
    fail_tests = sum(1 for t in submission.tests if t.status == "fail")
    skip_tests = sum(1 for t in submission.tests if t.status == "skip")
    abort_tests = sum(1 for t in submission.tests if t.status == "abort")
    tested_count = len(submission.tests)
    finished_at = submission.run.finished_at or now
    is_partial = 1 if (submission.run.is_partial or tested_count < 20) else 0

    stored_json_text: str | None = None
    if write_json_file:
        stored_payload = submission.model_dump(by_alias=True)
        stored_payload["report_id"] = report_id
        stored_payload["submitted_at"] = now
        stored_payload["submitter_login"] = submitter_login
        stored_payload["device"]["slug"] = device_slug
        stored_payload["device"]["display_name"] = display_name
        stored_payload["device"]["soc_family"] = soc_family
        stored_payload["target"]["base_commit"] = base_sha
        stored_payload["target"]["target_key"] = target_key
        for idx, cp_dict in enumerate(stored_payload["target"]["cherry_picks"]):
            cp_dict["patch_id"] = normalized_cps[idx]["patch_id"]
            if cp_dict.get("patch"):
                cp_dict["patch_stored"] = True
                cp_dict.pop("patch", None)
        stored_json_text = json.dumps(stored_payload, indent=2) + "\n"

    # Persist validated DB rows first, then write patch/report files (so failed DB writes leave no orphans)
    with get_conn(settings.db_path) as conn:
        # Upsert device
        conn.execute(
            """
            INSERT INTO devices (slug, board_name, display_name, soc_family, soc_model, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(slug) DO UPDATE SET
                board_name = COALESCE(NULLIF(excluded.board_name, ''), devices.board_name),
                display_name = COALESCE(NULLIF(excluded.display_name, ''), devices.display_name),
                soc_family = CASE WHEN excluded.soc_family != 'unknown' THEN excluded.soc_family ELSE devices.soc_family END,
                soc_model = COALESCE(NULLIF(excluded.soc_model, ''), devices.soc_model)
            """,
            (device_slug, dev.board_name, display_name, soc_family, dev.soc_model, now),
        )

        # Upsert cherry-picks
        for cp in normalized_cps:
            conn.execute(
                """
                INSERT INTO cherry_picks (
                    patch_id, orig_sha, subject, author_name, authored_at,
                    pr_number, git_ref, note, has_patch_file, updated_at, updated_by
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(patch_id) DO UPDATE SET
                    orig_sha = COALESCE(cherry_picks.orig_sha, excluded.orig_sha),
                    subject = COALESCE(NULLIF(cherry_picks.subject, ''), excluded.subject),
                    author_name = COALESCE(cherry_picks.author_name, excluded.author_name),
                    authored_at = COALESCE(cherry_picks.authored_at, excluded.authored_at),
                    pr_number = COALESCE(excluded.pr_number, cherry_picks.pr_number),
                    git_ref = COALESCE(excluded.git_ref, cherry_picks.git_ref),
                    note = COALESCE(excluded.note, cherry_picks.note),
                    has_patch_file = MAX(cherry_picks.has_patch_file, excluded.has_patch_file),
                    updated_at = excluded.updated_at,
                    updated_by = excluded.updated_by
                """,
                (
                    cp["patch_id"],
                    cp["orig_sha"],
                    cp["subject"],
                    cp["author_name"],
                    cp["authored_at"],
                    cp["pr_number"],
                    cp["git_ref"],
                    cp["note"],
                    cp["has_patch_file"],
                    now,
                    submitter_login,
                ),
            )

        # Upsert target
        base_main_pos = commit_info["main_position"] if commit_info.get("main_position") is not None else -1
        base_committed_at = commit_info.get("committed_at") or ""
        conn.execute(
            """
            INSERT INTO targets (
                target_key, base_sha, is_main_only, created_at, latest_activity_at,
                base_main_position, base_committed_at, all_merged
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(target_key) DO UPDATE SET
                latest_activity_at = MAX(targets.latest_activity_at, excluded.latest_activity_at),
                base_main_position = CASE
                    WHEN excluded.base_main_position >= 0 THEN excluded.base_main_position
                    ELSE targets.base_main_position
                END,
                base_committed_at = CASE
                    WHEN excluded.base_committed_at != '' THEN excluded.base_committed_at
                    ELSE targets.base_committed_at
                END
            """,
            (
                target_key,
                base_sha,
                1 if not normalized_cps else 0,
                now,
                now,
                base_main_pos,
                base_committed_at,
            ),
        )

        for seq, cp in enumerate(normalized_cps):
            conn.execute(
                """
                INSERT OR IGNORE INTO target_cherry_picks (target_key, seq, patch_id)
                VALUES (?, ?, ?)
                """,
                (target_key, seq, cp["patch_id"]),
            )
        if normalized_cps:
            refresh_target_merged_flags(conn, [target_key])

        # Insert report
        conn.execute(
            """
            INSERT OR REPLACE INTO reports (
                id, target_key, device_slug, user_id, submitter_login, json_path,
                suite_version, kernel_version, openwrt_rev, loops, is_partial,
                tested_count, pass_tests, fail_tests, skip_tests, abort_tests,
                submitted_at, finished_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                report_id,
                target_key,
                device_slug,
                user_id,
                submitter_login,
                rel_json_path,
                submission.run.suite_version,
                submission.run.kernel,
                submission.run.openwrt_revision,
                submission.run.loops,
                is_partial,
                tested_count,
                pass_tests,
                fail_tests,
                skip_tests,
                abort_tests,
                now,
                finished_at,
            ),
        )

        conn.execute("DELETE FROM report_tests WHERE report_id = ?", (report_id,))
        conn.executemany(
            """
            INSERT INTO report_tests (
                report_id, test_id, status, raw_result,
                pass_count, fail_count, skip_count, note_count,
                kernel_warns, left_count, duration_s
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    report_id,
                    t.id,
                    t.status,
                    t.raw_result,
                    t.counts.pass_count,
                    t.counts.fail_count,
                    t.counts.skip_count,
                    t.counts.note_count,
                    t.flags.kernel,
                    t.flags.left,
                    t.duration_s,
                )
                for t in submission.tests
            ],
        )

        conn.execute("DELETE FROM report_test_cases WHERE report_id = ?", (report_id,))
        case_rows: list[tuple[str, str, str]] = []
        for t in submission.tests:
            cmap = build_case_verdict_map(t.cases)
            if cmap:
                case_rows.append((report_id, t.id, json.dumps(cmap, separators=(",", ":"))))
        if case_rows:
            conn.executemany(
                "INSERT INTO report_test_cases (report_id, test_id, cases_json) VALUES (?, ?, ?)",
                case_rows,
            )

        # Write files only after all DB statements succeed (inside the transaction before commit)
        for patch_path, mbox_text in pending_patch_writes:
            if not patch_path.exists():
                atomic_write_text(patch_path, mbox_text)
        if stored_json_text is not None:
            atomic_write_text(full_json_path, stored_json_text)

    return {
        "report_id": report_id,
        "target_key": target_key,
        "base_sha": base_sha,
        "device_slug": device_slug,
        "cherry_pick_ids": patch_ids,
    }


def delete_report(settings: Settings, report_id: str) -> bool:
    with get_conn(settings.db_path) as conn:
        row = conn.execute(
            "SELECT id, target_key, device_slug, json_path FROM reports WHERE id = ?", (report_id,)
        ).fetchone()
        if not row:
            return False
        target_key = row["target_key"]
        device_slug = row["device_slug"]
        json_file = safe_path_under(settings.reports_dir, settings.data_dir / row["json_path"])
        conn.execute("DELETE FROM reports WHERE id = ?", (report_id,))
        rem = conn.execute(
            "SELECT COUNT(*) AS c FROM reports WHERE target_key = ?", (target_key,)
        ).fetchone()["c"]
        if rem == 0:
            conn.execute("DELETE FROM targets WHERE target_key = ?", (target_key,))
        rem_dev = conn.execute(
            "SELECT COUNT(*) AS c FROM reports WHERE device_slug = ?", (device_slug,)
        ).fetchone()["c"]
        if rem_dev == 0:
            conn.execute("DELETE FROM devices WHERE slug = ?", (device_slug,))
    if json_file.is_file():
        json_file.unlink(missing_ok=True)
    return True


def backfill_report_test_cases(settings: Settings) -> int:
    """Populate report_test_cases from stored report JSON files for existing reports."""
    inserted = 0
    with get_conn(settings.db_path) as conn:
        pending = conn.execute(
            """
            SELECT r.id, r.json_path
            FROM reports r
            WHERE EXISTS (SELECT 1 FROM report_tests rt WHERE rt.report_id = r.id)
              AND NOT EXISTS (SELECT 1 FROM report_test_cases rtc WHERE rtc.report_id = r.id)
            """
        ).fetchall()
        if not pending:
            return 0

        rows_to_insert: list[tuple[str, str, str]] = []
        for row in pending:
            rel_path = row["json_path"]
            if not rel_path:
                continue
            raw_path = settings.data_dir / rel_path
            if raw_path.is_symlink():
                continue
            try:
                json_file = safe_path_under(settings.reports_dir, raw_path)
            except ValueError:
                continue
            if json_file.is_symlink() or not json_file.is_file():
                continue
            try:
                payload = json.loads(json_file.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                continue
            if not isinstance(payload, dict):
                continue
            rid = row["id"]
            for t in payload.get("tests") or ():
                if not isinstance(t, dict):
                    continue
                tid = t.get("id")
                if not isinstance(tid, str) or not tid:
                    continue
                cmap = build_case_verdict_map(t.get("cases") or ())
                if cmap:
                    rows_to_insert.append((rid, tid, json.dumps(cmap, separators=(",", ":"))))

        if rows_to_insert:
            conn.executemany(
                "INSERT OR IGNORE INTO report_test_cases (report_id, test_id, cases_json) VALUES (?, ?, ?)",
                rows_to_insert,
            )
            inserted = len(rows_to_insert)
    return inserted


def rebuild_index_from_disk(settings: Settings, git_mirror: GitMirror) -> int:
    count = 0
    for path in sorted(settings.reports_dir.glob("*.json")):
        if path.is_symlink():
            continue
        raw = json.loads(path.read_text(encoding="utf-8"))
        sub = ReportSubmission.model_validate(raw)
        rid = str(raw.get("report_id") or path.stem)
        if not REPORT_ID_RE.match(rid):
            rid = path.stem
        ingest_report(
            settings,
            git_mirror,
            sub,
            user_id=None,
            submitter_login=str(raw.get("submitter_login", "imported"))[:80],
            submitted_at=raw.get("submitted_at"),
            report_id=rid,
            write_json_file=False,
        )
        count += 1
    return count
