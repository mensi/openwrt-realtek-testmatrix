from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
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
    latest_activity_at TEXT NOT NULL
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
"""


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with connect(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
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
