from __future__ import annotations

import logging
import re
import sqlite3
import subprocess
import threading
from pathlib import Path
from typing import Any

from app.config import Settings
from app.db import get_conn

logger = logging.getLogger(__name__)
HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}\Z")
PATCH_ID_HEX_RE = re.compile(r"^[0-9a-f]{40}\Z")

GIT_LOW_MEM_CONFIG = (
    ("pack.windowMemory", "32m"),
    ("pack.packSizeLimit", "64m"),
    ("pack.threads", "1"),
    ("core.packedGitWindowSize", "16m"),
    ("core.packedGitLimit", "64m"),
)
GIT_LOW_MEM_ARGS = [arg for k, v in GIT_LOW_MEM_CONFIG for arg in ("-c", f"{k}={v}")]


def compute_patch_id(diff_text: str) -> str:
    proc = subprocess.run(
        ["git", "patch-id", "--stable"],
        input=diff_text,
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    lines = proc.stdout.strip().splitlines()
    if not lines:
        return ""
    if len(lines) != 1:
        raise ValueError("Submitted patch must contain exactly one commit")
    return lines[0].split()[0]


class GitMirror:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.repo_dir: Path = settings.openwrt_mirror_dir
        self._main_ref = "refs/heads/main"
        self._last_indexed_key: tuple[str, int] | None = None
        self._last_merge_scan_key: tuple[str, int, str | None, frozenset[str]] | None = None
        self._merge_scan_lock = threading.Lock()

    def _run_git(self, args: list[str], *, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *GIT_LOW_MEM_ARGS, "-C", str(self.repo_dir), *args],
            capture_output=True,
            text=True,
            check=check,
            timeout=timeout,
        )

    def _configure_repo_limits(self) -> None:
        if not self.repo_dir.exists():
            return
        for key, val in GIT_LOW_MEM_CONFIG:
            self._run_git(["config", key, val], check=False, timeout=15)

    def _detect_main_ref(self) -> str:
        for ref in ("refs/heads/main", "refs/heads/master", "HEAD"):
            proc = self._run_git(["rev-parse", "--verify", f"{ref}^{{commit}}"], check=False)
            if proc.returncode == 0:
                self._main_ref = ref
                return ref
        return "HEAD"

    def ensure_repo(self) -> bool:
        if self.repo_dir.exists() and (self.repo_dir / "HEAD").is_file():
            self._configure_repo_limits()
            self._detect_main_ref()
            return True

        cmd = ["git", *GIT_LOW_MEM_ARGS, "clone", "--bare", "--filter=blob:none"]
        ref_repo = self.settings.openwrt_reference_repo
        if ref_repo and (ref_repo / ".git").exists():
            cmd.extend(["--reference-if-able", str(ref_repo)])
        cmd.extend([self.settings.openwrt_git_url, str(self.repo_dir)])

        try:
            subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=300)
            self._configure_repo_limits()
            self._detect_main_ref()
            return True
        except Exception as exc:
            logger.warning("Failed to clone OpenWrt mirror from %s: %s", self.settings.openwrt_git_url, exc)
            # Fallback to local reference repo if available and remote failed (e.g. offline)
            if ref_repo and (ref_repo / ".git").exists():
                try:
                    subprocess.run(
                        ["git", *GIT_LOW_MEM_ARGS, "clone", "--bare", str(ref_repo), str(self.repo_dir)],
                        capture_output=True,
                        text=True,
                        check=True,
                        timeout=120,
                    )
                    self._configure_repo_limits()
                    self._detect_main_ref()
                    return True
                except Exception as exc2:
                    logger.warning("Local fallback clone also failed: %s", exc2)
            return False

    def fetch_updates(self) -> bool:
        if not self.ensure_repo():
            return False
        try:
            self._run_git(
                ["fetch", "--prune", "origin", "+refs/heads/main:refs/heads/main"],
                check=True,
                timeout=180,
            )
            self._detect_main_ref()
            return True
        except Exception as exc:
            logger.warning("git fetch failed (continuing with local mirror): %s", exc)
            return False

    def fetch_pr_ref(self, pr_number: int) -> str | None:
        if not self.ensure_repo():
            return None
        ref = f"refs/pull/{pr_number}/head"
        proc = self._run_git(["fetch", "origin", f"+{ref}:{ref}"], check=False, timeout=60)
        if proc.returncode != 0:
            return None
        rev = self._run_git(["rev-parse", "--verify", f"{ref}^{{commit}}"], check=False)
        return rev.stdout.strip() if rev.returncode == 0 else None

    def _main_height(self) -> int:
        ref = self._detect_main_ref()
        proc = self._run_git(["rev-list", "--first-parent", "--count", ref], check=False)
        if proc.returncode != 0:
            return 0
        return int(proc.stdout.strip() or "0")

    def index_main_commits(self, limit: int = 3000) -> int:
        if not self.repo_dir.exists():
            return 0
        ref = self._detect_main_ref()
        head_proc = self._run_git(["rev-parse", "--verify", f"{ref}^{{commit}}"], check=False)
        head_sha = head_proc.stdout.strip().lower() if head_proc.returncode == 0 else ""
        if head_sha and self._last_indexed_key == (head_sha, limit):
            return 0

        total_height = self._main_height()
        if total_height <= 0:
            return 0

        proc = self._run_git(
            ["log", "--first-parent", f"-n{limit}", "--format=%H%x1f%h%x1f%an%x1f%cI%x1f%s", ref],
            check=False,
        )
        if proc.returncode != 0:
            return 0

        rows: list[tuple[Any, ...]] = []
        for idx, line in enumerate(proc.stdout.splitlines()):
            parts = line.split("\x1f", 4)
            if len(parts) < 5:
                continue
            sha, short_sha, author, committed_at, subject = parts
            touches_rtk = 1 if subject.lower().startswith("realtek") else 0
            rows.append((sha, short_sha, subject, author, committed_at, total_height - idx, touches_rtk))

        with get_conn(self.settings.db_path) as conn:
            conn.executemany(
                """
                INSERT INTO git_commits (sha, short_sha, subject, author_name, committed_at, main_position, touches_realtek)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sha) DO UPDATE SET
                    short_sha = excluded.short_sha,
                    subject = excluded.subject,
                    author_name = excluded.author_name,
                    committed_at = excluded.committed_at,
                    main_position = excluded.main_position,
                    touches_realtek = excluded.touches_realtek
                """,
                rows,
            )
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
        if head_sha:
            self._last_indexed_key = (head_sha, limit)
        return len(rows)

    def resolve_commit(self, sha_or_prefix: str, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        raw = sha_or_prefix.strip().lower()
        if not HEX_SHA_RE.match(raw):
            raise ValueError(f"Invalid git commit hash: {sha_or_prefix!r}")

        if self.repo_dir.exists():
            rev = self._run_git(["rev-parse", "--verify", f"{raw}^{{commit}}"], check=False)
            if rev.returncode == 0:
                full_sha = rev.stdout.strip().lower()
                meta_proc = self._run_git(
                    ["show", "-s", "--format=%h%x1f%an%x1f%cI%x1f%s", full_sha],
                    check=False,
                )
                if meta_proc.returncode == 0:
                    parts = meta_proc.stdout.strip().split("\x1f", 3)
                    short_sha, author, committed_at, subject = (parts + ["", "", "", ""])[:4]
                    main_pos = self._compute_main_position(full_sha)
                    touches_rtk = 1 if subject.lower().startswith("realtek") else 0
                    info = {
                        "sha": full_sha,
                        "short_sha": short_sha or full_sha[:10],
                        "subject": subject or f"commit {full_sha[:10]}",
                        "author_name": author,
                        "committed_at": committed_at or "",
                        "main_position": main_pos,
                        "touches_realtek": touches_rtk,
                    }
                    self._upsert_commit(info, conn)
                    return info

        # Fallback if commit is not in the mirror (e.g. local/unfetched commit)
        info = {
            "sha": raw,
            "short_sha": raw[:10],
            "subject": f"OpenWrt {raw[:10]}",
            "author_name": "",
            "committed_at": "",
            "main_position": None,
            "touches_realtek": 0,
        }
        self._upsert_commit(info, conn)
        return info

    def _compute_main_position(self, full_sha: str) -> int | None:
        ref = self._detect_main_ref()
        anc = self._run_git(["merge-base", "--is-ancestor", full_sha, ref], check=False)
        if anc.returncode != 0:
            return None
        total_height = self._main_height()
        behind_proc = self._run_git(
            ["rev-list", "--first-parent", "--count", f"{full_sha}..{ref}"],
            check=False,
        )
        if behind_proc.returncode != 0:
            return None
        behind = int(behind_proc.stdout.strip() or "0")
        return max(1, total_height - behind)

    def _upsert_commit(self, info: dict[str, Any], conn: sqlite3.Connection | None = None) -> None:
        sql = """
            INSERT INTO git_commits (sha, short_sha, subject, author_name, committed_at, main_position, touches_realtek)
            VALUES (:sha, :short_sha, :subject, :author_name, :committed_at, :main_position, :touches_realtek)
            ON CONFLICT(sha) DO UPDATE SET
                short_sha = COALESCE(NULLIF(excluded.short_sha, ''), git_commits.short_sha),
                subject = CASE WHEN git_commits.subject LIKE 'OpenWrt %' THEN excluded.subject ELSE COALESCE(NULLIF(excluded.subject, ''), git_commits.subject) END,
                author_name = COALESCE(NULLIF(excluded.author_name, ''), git_commits.author_name),
                committed_at = COALESCE(NULLIF(excluded.committed_at, ''), git_commits.committed_at),
                main_position = COALESCE(excluded.main_position, git_commits.main_position),
                touches_realtek = MAX(git_commits.touches_realtek, excluded.touches_realtek)
        """
        if conn is not None:
            conn.execute(sql, info)
            conn.execute(
                """
                UPDATE targets
                SET base_main_position = COALESCE(?, base_main_position),
                    base_committed_at = CASE WHEN ? != '' THEN ? ELSE base_committed_at END
                WHERE base_sha = ?
                """,
                (info["main_position"], info["committed_at"], info["committed_at"], info["sha"]),
            )
        else:
            with get_conn(self.settings.db_path) as c:
                c.execute(sql, info)
                c.execute(
                    """
                    UPDATE targets
                    SET base_main_position = COALESCE(?, base_main_position),
                        base_committed_at = CASE WHEN ? != '' THEN ? ELSE base_committed_at END
                    WHERE base_sha = ?
                    """,
                    (info["main_position"], info["committed_at"], info["committed_at"], info["sha"]),
                )

    def detect_merged_cherry_picks(self, scan_depth: int = 400, pathspec: str | None = "target/linux/realtek") -> int:
        if not self.repo_dir.exists():
            return 0
        if not self._merge_scan_lock.acquire(blocking=False):
            return 0
        try:
            return self._detect_merged_cherry_picks_locked(scan_depth=scan_depth, pathspec=pathspec)
        finally:
            self._merge_scan_lock.release()

    def _detect_merged_cherry_picks_locked(self, scan_depth: int = 400, pathspec: str | None = "target/linux/realtek") -> int:
        with get_conn(self.settings.db_path) as conn:
            pending = frozenset(
                row["patch_id"]
                for row in conn.execute("SELECT patch_id FROM cherry_picks WHERE merged_in_sha IS NULL")
                if PATCH_ID_HEX_RE.match(row["patch_id"])
            )
        if not pending:
            return 0

        ref = self._detect_main_ref()
        head_proc = self._run_git(["rev-parse", "--verify", f"{ref}^{{commit}}"], check=False)
        head_sha = head_proc.stdout.strip().lower() if head_proc.returncode == 0 else ""
        scan_key = (head_sha, scan_depth, pathspec, pending)
        if head_sha and self._last_merge_scan_key == scan_key:
            return 0

        log_cmd = ["git", *GIT_LOW_MEM_ARGS, "-C", str(self.repo_dir), "log", f"-n{scan_depth}", "-p", ref]
        if pathspec:
            log_cmd.extend(["--", pathspec])

        p1: subprocess.Popen[bytes] | None = None
        p2: subprocess.Popen[str] | None = None
        try:
            p1 = subprocess.Popen(log_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            p2 = subprocess.Popen(
                ["git", "patch-id", "--stable"],
                stdin=p1.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            assert p1.stdout is not None
            p1.stdout.close()
            out, _ = p2.communicate(timeout=60)
            p1.wait(timeout=10)
        except Exception as exc:
            logger.warning("detect_merged_cherry_picks failed: %s", exc)
            return 0
        finally:
            for proc in (p2, p1):
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        pass

        matched: list[tuple[str, str]] = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] in pending:
                matched.append((parts[1], parts[0]))

        if not matched:
            if head_sha:
                self._last_merge_scan_key = scan_key
            return 0

        from app.storage import refresh_target_merged_flags

        matched_pids = [pid for _, pid in matched]
        with get_conn(self.settings.db_path) as conn:
            for main_sha, patch_id in matched:
                self.resolve_commit(main_sha, conn=conn)
                conn.execute(
                    "UPDATE cherry_picks SET merged_in_sha = ? WHERE patch_id = ?",
                    (main_sha, patch_id),
                )
            placeholders = ",".join("?" for _ in matched_pids)
            affected_targets = [
                row["target_key"]
                for row in conn.execute(
                    f"SELECT DISTINCT target_key FROM target_cherry_picks WHERE patch_id IN ({placeholders})",
                    matched_pids,
                ).fetchall()
            ]
            if affected_targets:
                refresh_target_merged_flags(conn, affected_targets)
        if head_sha:
            remaining = pending - set(matched_pids)
            self._last_merge_scan_key = (head_sha, scan_depth, pathspec, remaining)
        return len(matched)

    def sync_all(self) -> None:
        if self.fetch_updates():
            self.index_main_commits()
            self.detect_merged_cherry_picks()
        elif self.repo_dir.exists():
            self.index_main_commits()
            self.detect_merged_cherry_picks()
