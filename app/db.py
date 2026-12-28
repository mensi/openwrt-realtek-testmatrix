from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    github_id INTEGER UNIQUE,
    github_login TEXT UNIQUE NOT NULL,
    avatar_url TEXT,
    is_admin INTEGER NOT NULL DEFAULT 0,
    is_approved INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    token_prefix TEXT NOT NULL,
    token_sha256 TEXT UNIQUE NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS devices (
    slug TEXT PRIMARY KEY,
    board_name TEXT,
    display_name TEXT NOT NULL,
    soc_family TEXT NOT NULL,
    soc_model TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS git_commits (
    sha TEXT PRIMARY KEY,
    short_sha TEXT NOT NULL,
    subject TEXT NOT NULL,
    author_name TEXT,
    committed_at TEXT NOT NULL,
    main_position INTEGER,
    touches_realtek INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_git_commits_main_pos ON git_commits(main_position DESC);

CREATE TABLE IF NOT EXISTS cherry_picks (
    patch_id TEXT PRIMARY KEY,
    orig_sha TEXT,
    subject TEXT NOT NULL,
    author_name TEXT,
    authored_at TEXT,
    pr_number INTEGER,
    git_ref TEXT,
    note TEXT,
    has_patch_file INTEGER NOT NULL DEFAULT 0,
    merged_in_sha TEXT,
    updated_at TEXT NOT NULL,
    updated_by TEXT
);

CREATE TABLE IF NOT EXISTS targets (
    target_key TEXT PRIMARY KEY,
    base_sha TEXT NOT NULL,
    is_main_only INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    latest_activity_at TEXT NOT NULL,
    base_main_position INTEGER NOT NULL DEFAULT -1,
    base_committed_at TEXT NOT NULL DEFAULT '',
    all_merged INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_targets_base_sha ON targets(base_sha);
CREATE INDEX IF NOT EXISTS idx_targets_activity ON targets(latest_activity_at DESC);

CREATE TABLE IF NOT EXISTS target_cherry_picks (
    target_key TEXT NOT NULL REFERENCES targets(target_key) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    patch_id TEXT NOT NULL REFERENCES cherry_picks(patch_id),
    PRIMARY KEY (target_key, seq)
);

CREATE TABLE IF NOT EXISTS reports (
    id TEXT PRIMARY KEY,
    target_key TEXT NOT NULL REFERENCES targets(target_key),
    device_slug TEXT NOT NULL REFERENCES devices(slug),
    user_id INTEGER REFERENCES users(id),
    submitter_login TEXT NOT NULL,
    json_path TEXT NOT NULL,
    suite_version TEXT,
    kernel_version TEXT,
    openwrt_rev TEXT,
    loops INTEGER,
    is_partial INTEGER NOT NULL DEFAULT 0,
    tested_count INTEGER NOT NULL DEFAULT 0,
    pass_tests INTEGER NOT NULL DEFAULT 0,
    fail_tests INTEGER NOT NULL DEFAULT 0,
    skip_tests INTEGER NOT NULL DEFAULT 0,
    abort_tests INTEGER NOT NULL DEFAULT 0,
    submitted_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_reports_target ON reports(target_key);
CREATE INDEX IF NOT EXISTS idx_reports_device ON reports(device_slug);

CREATE TABLE IF NOT EXISTS report_tests (
    report_id TEXT NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    test_id TEXT NOT NULL,
    status TEXT NOT NULL,
    raw_result TEXT,
    pass_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0,
    skip_count INTEGER NOT NULL DEFAULT 0,
    note_count INTEGER NOT NULL DEFAULT 0,
    kernel_warns INTEGER,
    left_count INTEGER NOT NULL DEFAULT 0,
    duration_s INTEGER,
    PRIMARY KEY (report_id, test_id)
);

CREATE TABLE IF NOT EXISTS report_test_cases (
    report_id TEXT NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    test_id TEXT NOT NULL,
    cases_json TEXT NOT NULL,
    PRIMARY KEY (report_id, test_id)
);
"""

INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_targets_window ON targets(
    base_main_position DESC,
    base_committed_at DESC,
    base_sha DESC,
    is_main_only ASC,
    latest_activity_at DESC,
    target_key ASC
);
CREATE INDEX IF NOT EXISTS idx_targets_unmerged_window ON targets(
    all_merged,
    base_main_position DESC,
    base_committed_at DESC,
    base_sha DESC,
    is_main_only ASC,
    latest_activity_at DESC,
    target_key ASC
);
CREATE INDEX IF NOT EXISTS idx_targets_main_pos ON targets(
    is_main_only,
    base_main_position DESC,
    base_committed_at DESC,
    base_sha DESC
);
CREATE INDEX IF NOT EXISTS idx_reports_target_dev_time ON reports(
    target_key,
    device_slug,
    finished_at DESC,
    submitted_at DESC
);
CREATE INDEX IF NOT EXISTS idx_report_tests_test_report ON report_tests(test_id, report_id);
CREATE INDEX IF NOT EXISTS idx_tcp_patch ON target_cherry_picks(patch_id, target_key);
CREATE INDEX IF NOT EXISTS idx_cp_pr_number ON cherry_picks(pr_number);
"""


def _migrate_schema(conn: sqlite3.Connection) -> None:
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(targets)").fetchall()}
    for col_name, col_def in (
        ("base_main_position", "INTEGER NOT NULL DEFAULT -1"),
        ("base_committed_at", "TEXT NOT NULL DEFAULT ''"),
        ("all_merged", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if col_name not in cols:
            conn.execute(f"ALTER TABLE targets ADD COLUMN {col_name} {col_def}")

    # Backfill commit ordering metadata from git_commits whenever missing or stale
    conn.execute(
        """
        UPDATE targets
        SET base_main_position = COALESCE(
                (SELECT COALESCE(gc.main_position, -1) FROM git_commits gc WHERE gc.sha = targets.base_sha),
                -1
            ),
            base_committed_at = COALESCE(
                (SELECT gc.committed_at FROM git_commits gc WHERE gc.sha = targets.base_sha),
                ''
            )
        WHERE EXISTS (
            SELECT 1 FROM git_commits gc
            WHERE gc.sha = targets.base_sha
              AND (
                  targets.base_main_position != COALESCE(gc.main_position, -1)
                  OR targets.base_committed_at != COALESCE(gc.committed_at, '')
              )
        )
        """
    )

    # Backfill all_merged for cherry-pick stacks
    conn.execute(
        """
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
        WHERE is_main_only = 0 OR all_merged != 0
        """
    )


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA cache_size = -8000")
    conn.execute("PRAGMA temp_store = MEMORY")
    return conn


def init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA_SQL)
        _migrate_schema(conn)
        conn.executescript(INDEX_SQL)
        conn.commit()
    if db_path.is_file():
        try:
            os.chmod(db_path, 0o600)
        except PermissionError:
            pass


@contextmanager
def get_conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
