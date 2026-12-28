from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.db import get_conn, init_db
from app.git_sync import GitMirror
from app.main import create_app


def _make_legacy_db(db_path: Path) -> None:
    """Create a pre-scaling DB without targets.base_main_position/base_committed_at/all_merged or new indexes."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE devices (
            slug TEXT PRIMARY KEY,
            board_name TEXT,
            display_name TEXT NOT NULL,
            soc_family TEXT NOT NULL,
            soc_model TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE git_commits (
            sha TEXT PRIMARY KEY,
            short_sha TEXT NOT NULL,
            subject TEXT NOT NULL,
            author_name TEXT,
            committed_at TEXT NOT NULL,
            main_position INTEGER,
            touches_realtek INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE cherry_picks (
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
        CREATE TABLE targets (
            target_key TEXT PRIMARY KEY,
            base_sha TEXT NOT NULL,
            is_main_only INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            latest_activity_at TEXT NOT NULL
        );
        CREATE TABLE target_cherry_picks (
            target_key TEXT NOT NULL REFERENCES targets(target_key) ON DELETE CASCADE,
            seq INTEGER NOT NULL,
            patch_id TEXT NOT NULL REFERENCES cherry_picks(patch_id),
            PRIMARY KEY (target_key, seq)
        );
        CREATE TABLE reports (
            id TEXT PRIMARY KEY,
            target_key TEXT NOT NULL REFERENCES targets(target_key),
            device_slug TEXT NOT NULL REFERENCES devices(slug),
            user_id INTEGER,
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
        CREATE TABLE report_tests (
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
        INSERT INTO devices VALUES ('sw1', 'sw1', 'Switch 1', 'RTL930x', 'RTL9302D', '2026-12-01T00:00:00Z');
        INSERT INTO git_commits VALUES ('aaaa1111bbbb2222cccc3333dddd4444eeee5555', 'aaaa1111bb', 'base commit', 'Dev', '2026-12-20T00:00:00Z', 73500, 1);
        INSERT INTO git_commits VALUES ('bbbb1111bbbb2222cccc3333dddd4444eeee6666', 'bbbb1111bb', 'merged commit', 'Dev', '2026-12-21T00:00:00Z', 73501, 1);
        INSERT INTO cherry_picks VALUES ('pid_merged', NULL, 'merged fix', 'Dev', NULL, 27999, NULL, NULL, 0, 'bbbb1111bbbb2222cccc3333dddd4444eeee6666', '2026-12-21T00:00:00Z', 'mensi');
        INSERT INTO cherry_picks VALUES ('pid_open', NULL, 'open fix', 'Dev', NULL, 28000, NULL, NULL, 0, NULL, '2026-12-21T00:00:00Z', 'mensi');
        INSERT INTO targets VALUES ('main:aaaa1111bbbb', 'aaaa1111bbbb2222cccc3333dddd4444eeee5555', 1, '2026-12-20T01:00:00Z', '2026-12-20T01:00:00Z');
        INSERT INTO targets VALUES ('stack:aaaa1111bbbb:merged', 'aaaa1111bbbb2222cccc3333dddd4444eeee5555', 0, '2026-12-20T02:00:00Z', '2026-12-20T02:00:00Z');
        INSERT INTO targets VALUES ('stack:aaaa1111bbbb:mixed', 'aaaa1111bbbb2222cccc3333dddd4444eeee5555', 0, '2026-12-20T03:00:00Z', '2026-12-20T03:00:00Z');
        INSERT INTO target_cherry_picks VALUES ('stack:aaaa1111bbbb:merged', 0, 'pid_merged');
        INSERT INTO target_cherry_picks VALUES ('stack:aaaa1111bbbb:mixed', 0, 'pid_merged');
        INSERT INTO target_cherry_picks VALUES ('stack:aaaa1111bbbb:mixed', 1, 'pid_open');
        INSERT INTO reports VALUES ('r1', 'main:aaaa1111bbbb', 'sw1', NULL, 'mensi', 'reports/r1.json', '1', '6.18', 'r1', 3, 0, 1, 1, 0, 0, 0, '2026-12-20T01:00:00Z', '2026-12-20T01:00:00Z');
        INSERT INTO report_tests VALUES ('r1', 'bridge-basics', 'ok', 'ok', 18, 0, 0, 0, 0, 0, 40);
        """
    )
    conn.commit()
    conn.close()


def test_zero_downtime_schema_migration(tmp_path: Path):
    db_path = tmp_path / "testmatrix.sqlite3"
    _make_legacy_db(db_path)

    init_db(db_path)

    with get_conn(db_path) as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(targets)").fetchall()}
        assert {"base_main_position", "base_committed_at", "all_merged"}.issubset(cols)

        rows = {
            r["target_key"]: dict(r)
            for r in conn.execute("SELECT target_key, base_main_position, base_committed_at, all_merged FROM targets").fetchall()
        }
        assert rows["main:aaaa1111bbbb"]["base_main_position"] == 73500
        assert rows["main:aaaa1111bbbb"]["base_committed_at"] == "2026-12-20T00:00:00Z"
        assert rows["main:aaaa1111bbbb"]["all_merged"] == 0
        assert rows["stack:aaaa1111bbbb:merged"]["all_merged"] == 1
        assert rows["stack:aaaa1111bbbb:mixed"]["all_merged"] == 0

        idxs = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        assert {
            "idx_targets_window",
            "idx_targets_unmerged_window",
            "idx_targets_main_pos",
            "idx_report_tests_test_report",
        }.issubset(idxs)


def _seed_scaling_dataset(
    db_path: Path,
    *,
    num_main: int = 35,
    num_stacks: int = 15,
    tests_per_full_report: int = 75,
) -> list[str]:
    init_db(db_path)
    test_ids = [f"test-{i:02d}" for i in range(tests_per_full_report)]
    # Ensure real catalog ids exist at the front so catalog interactions also work cleanly
    test_ids[0] = "bridge-basics"
    test_ids[1] = "l3-hw-contract"
    test_ids[2] = "l3-ipv4-host-route"

    with get_conn(db_path) as conn:
        for dev_idx, (slug, fam, model) in enumerate(
            [("horaco-sw", "RTL930x", "RTL9302D"), ("dlink-sw", "RTL838x", "RTL8380M")]
        ):
            conn.execute(
                "INSERT INTO devices VALUES (?, ?, ?, ?, ?, ?)",
                (slug, slug, f"Switch {dev_idx}", fam, model, "2026-12-01T00:00:00Z"),
            )

        for m in range(num_main):
            sha = f"{m + 1:012x}" + "a" * 28
            pos = 73000 + m * 5
            dt = f"2026-12-{(m % 27) + 1:02d}T{m % 24:02d}:00:00Z"
            conn.execute(
                "INSERT INTO git_commits VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sha, sha[:10], f"realtek: commit {m:03d}", "Dev", dt, pos, 1),
            )
            tk = f"main:{sha[:12]}"
            act = f"2026-12-27T{m % 24:02d}:{m % 60:02d}:00Z"
            conn.execute(
                "INSERT INTO targets VALUES (?, ?, 1, ?, ?, ?, ?, 0)",
                (tk, sha, act, act, pos, dt),
            )

            # Most recent 20 commits only run partial subset for test-01/l3-hw-contract;
            # bridge-basics only ran on oldest commit #0 (tests cross-window baseline!).
            for dev_slug in ("horaco-sw", "dlink-sw"):
                rid = f"rep-m{m}-{dev_slug}"
                if m <= 5:
                    run_tests = test_ids
                    is_partial = 0
                else:
                    run_tests = ["l3-hw-contract", "l3-ipv4-host-route"]
                    is_partial = 1
                conn.execute(
                    "INSERT INTO reports VALUES (?, ?, ?, NULL, 'mensi', ?, 'v1', '6.18', 'r1', 3, ?, ?, ?, ?, 0, 0, ?, ?)",
                    (rid, tk, dev_slug, f"reports/{rid}.json", is_partial, len(run_tests), len(run_tests) - 1, 1, act, act),
                )
                conn.executemany(
                    "INSERT INTO report_tests VALUES (?, ?, ?, ?, ?, ?, 0, 0, 0, 0, 10)",
                    [
                        (
                            rid,
                            tid,
                            "ok" if (tid != "l3-ipv4-host-route" or m >= 30) else "fail",
                            "ok" if (tid != "l3-ipv4-host-route" or m >= 30) else "FAIL",
                            8 if (tid != "l3-ipv4-host-route" or m >= 30) else 2,
                            0 if (tid != "l3-ipv4-host-route" or m >= 30) else 6,
                        )
                        for tid in run_tests
                    ],
                )

        # Add cherry-pick stacks attached across commits (every other recent commit, alternating merged vs unmerged)
        for s in range(num_stacks):
            base_idx = num_main - 1 - s
            sha = f"{base_idx + 1:012x}" + "a" * 28
            pos = 73000 + base_idx * 5
            dt = f"2026-12-{(base_idx % 27) + 1:02d}T{base_idx % 24:02d}:00:00Z"
            pid = f"pid_{s:04d}"
            pr_num = 28000 + s
            merged_sha = f"{num_main:012x}" + "a" * 28 if s % 2 == 0 else None
            conn.execute(
                "INSERT INTO cherry_picks VALUES (?, ?, ?, 'Dev', ?, ?, NULL, ?, 0, ?, ?, 'mensi')",
                (pid, sha, f"realtek: fix PR #{pr_num}", dt, pr_num, f"note-{s}", merged_sha, dt),
            )
            tk = f"stack:{sha[:12]}:{s:012x}"
            act = f"2026-12-27T23:{s:02d}:00Z"
            conn.execute(
                "INSERT INTO targets VALUES (?, ?, 0, ?, ?, ?, ?, ?)",
                (tk, sha, act, act, pos, dt, 1 if merged_sha else 0),
            )
            conn.execute("INSERT INTO target_cherry_picks VALUES (?, 0, ?)", (tk, pid))
            rid = f"rep-s{s}-horaco-sw"
            conn.execute(
                "INSERT INTO reports VALUES (?, ?, 'horaco-sw', NULL, 'mensi', ?, 'v1', '6.18', 'r1', 3, 1, 2, 2, 0, 0, 0, ?, ?)",
                (rid, tk, f"reports/{rid}.json", act, act),
            )
            conn.executemany(
                "INSERT INTO report_tests VALUES (?, ?, 'ok', 'ok', 8, 0, 0, 0, 0, 0, 12)",
                [(rid, "bridge-basics"), (rid, "l3-ipv4-host-route")],
            )
    return test_ids


def test_windowed_matrix_cursor_baselines_and_search(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_reference_repo=None,
        git_sync_interval_s=0,
    )
    _seed_scaling_dataset(settings.db_path, num_main=35, num_stacks=15)
    app = create_app(settings)

    with TestClient(app) as client:
        # 1. Default page returns 20 targets (mix of main + stacks) out of 50 total
        r1 = client.get("/api/matrix")
        assert r1.status_code == 200
        p1 = r1.json()
        assert len(p1["targets"]) == 20
        assert p1["pagination"]["total_targets"] == 50
        assert p1["pagination"]["has_more"] is True
        assert p1["pagination"]["next_cursor"]

        # window_baselines must resolve bridge-basics back to commit m=5 even though m<=5 is outside the 20-row window!
        wb_horaco = p1["window_baselines"]["horaco-sw"]
        assert "bridge-basics" in wb_horaco
        assert wb_horaco["bridge-basics"]["base_sha"] == f"{6:012x}" + "a" * 28

        # 2. Walk every cursor page to exhaust all 50 targets with zero duplicates & zero gaps
        seen_keys = [t["target_key"] for t in p1["targets"]]
        cursor = p1["pagination"]["next_cursor"]
        while cursor:
            rn = client.get(f"/api/matrix?limit=20&cursor={cursor}")
            assert rn.status_code == 200
            pn = rn.json()
            seen_keys.extend(t["target_key"] for t in pn["targets"])
            cursor = pn["pagination"]["next_cursor"]
        assert len(seen_keys) == 50
        assert len(set(seen_keys)) == 50

        # 3. include_merged=false excludes all 8 merged stacks (s=0,2,...,14 -> 42 remaining), returning 20 unmerged rows
        r_unmerged = client.get("/api/matrix?include_merged=false")
        assert r_unmerged.status_code == 200
        pu = r_unmerged.json()
        assert len(pu["targets"]) == 20
        assert pu["pagination"]["total_targets"] == 42
        assert all(not t["all_merged"] for t in pu["targets"])

        # 4. Server-side full-history search finds old PRs and old commit SHAs outside top 20
        r_pr = client.get("/api/matrix?q=%2328014")
        assert r_pr.status_code == 200
        ppr = r_pr.json()
        assert ppr["pagination"]["total_targets"] == 1
        assert ppr["cherry_picks"]["pid_0014"]["pr_number"] == 28014

        old_sha = f"{2:012x}"
        r_sha = client.get(f"/api/matrix?q={old_sha}")
        assert r_sha.status_code == 200
        assert any(c["sha"] == f"{2:012x}" + "a" * 28 for c in r_sha.json()["main_commits"])

        # Malformed cursor rejected 400
        assert client.get("/api/matrix?cursor=not-valid-base64!!!").status_code == 400


def test_per_test_history_endpoint(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_reference_repo=None,
        git_sync_interval_s=0,
    )
    _seed_scaling_dataset(settings.db_path, num_main=35, num_stacks=15)
    app = create_app(settings)

    with TestClient(app) as client:
        # Bad / reserved test IDs rejected 400
        assert client.get("/api/tests/__proto__/history").status_code == 400
        assert client.get("/api/tests/bad;id/history").status_code == 400

        # bridge-basics ran on 15 stacks + oldest 6 main commits = 21 targets
        r_all = client.get("/api/tests/bridge-basics/history?limit=10")
        assert r_all.status_code == 200
        d1 = r_all.json()
        assert len(d1["entries"]) == 10
        assert d1["pagination"]["has_more"] is True
        assert d1["older_baselines"]["horaco-sw"]["base_sha"] == f"{6:012x}" + "a" * 28

        # main-only excludes all cherry-pick stacks -> returns the 6 main commits (m=5..0)
        r_main = client.get("/api/tests/bridge-basics/history?include_cherrypicks=false")
        assert r_main.status_code == 200
        dm = r_main.json()
        assert len(dm["entries"]) == 6
        assert all(e["is_main_only"] for e in dm["entries"])
        assert [e["base_commit"]["main_position"] for e in dm["entries"]] == [
            73000 + i * 5 for i in range(5, -1, -1)
        ]

        # device filter limits results map to requested device
        r_dev = client.get("/api/tests/l3-ipv4-host-route/history?device=dlink-sw&limit=10")
        assert r_dev.status_code == 200
        dd = r_dev.json()
        assert len(dd["entries"]) == 10
        assert all("horaco-sw" not in e["results"] and "dlink-sw" in e["results"] for e in dd["entries"])


def test_query_plans_and_scale_latency(tmp_path: Path):
    """Verify EXPLAIN QUERY PLAN uses covering indexes and 1,000+ reports (~75k report_tests) stay <50ms."""
    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_reference_repo=None,
        git_sync_interval_s=0,
    )
    init_db(settings.db_path)

    # Seed 500 main commits × 2 devices = 1,000 full 75-test reports (75,000 report_tests rows)
    num_commits = 500
    test_ids = ["bridge-basics", "l3-hw-contract", "l3-ipv4-host-route"] + [f"t-{i:02d}" for i in range(72)]
    with get_conn(settings.db_path) as conn:
        for slug, fam in (("sw1", "RTL930x"), ("sw2", "RTL838x")):
            conn.execute(
                "INSERT INTO devices VALUES (?, ?, ?, ?, 'M', '2026-12-01T00:00:00Z')",
                (slug, slug, slug, fam),
            )
        commits = [
            (f"{i + 1:012x}" + "b" * 28, f"{i + 1:010x}", f"commit {i}", "Dev", f"2026-12-01T{(i // 60) % 24:02d}:{i % 60:02d}:00Z", 70000 + i, 1)
            for i in range(num_commits)
        ]
        conn.executemany("INSERT INTO git_commits VALUES (?, ?, ?, ?, ?, ?, ?)", commits)
        targets = [
            (f"main:{c[0][:12]}", c[0], 1, c[4], c[4], c[5], c[4], 0)
            for c in commits
        ]
        conn.executemany("INSERT INTO targets VALUES (?, ?, ?, ?, ?, ?, ?, ?)", targets)
        reps = []
        rt_rows = []
        for i, c in enumerate(commits):
            tk = f"main:{c[0][:12]}"
            for slug in ("sw1", "sw2"):
                rid = f"r-{i}-{slug}"
                reps.append((rid, tk, slug, None, "mensi", f"reports/{rid}.json", "v1", "6.18", "r1", 3, 0, 75, 75, 0, 0, 0, c[4], c[4]))
                for tid in test_ids:
                    rt_rows.append((rid, tid, "ok", "ok", 5, 0, 0, 0, 0, 0, 10))
        conn.executemany("INSERT INTO reports VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", reps)
        conn.executemany("INSERT INTO report_tests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rt_rows)

        # Verify query plans do not full-scan report_tests or temp-sort targets
        eqp_window = [
            r["detail"]
            for r in conn.execute(
                """
                EXPLAIN QUERY PLAN
                SELECT t.target_key, t.base_sha, t.is_main_only, t.created_at, t.latest_activity_at,
                       t.base_main_position, t.base_committed_at, t.all_merged
                FROM targets t
                ORDER BY t.base_main_position DESC, t.base_committed_at DESC, t.base_sha DESC,
                         t.is_main_only ASC, t.latest_activity_at DESC, t.target_key ASC
                LIMIT 21
                """
            ).fetchall()
        ]
        assert any("idx_targets_window" in d for d in eqp_window), eqp_window
        assert not any("TEMP B-TREE" in d for d in eqp_window), eqp_window

        eqp_unmerged = [
            r["detail"]
            for r in conn.execute(
                """
                EXPLAIN QUERY PLAN
                SELECT t.target_key
                FROM targets t
                WHERE t.all_merged = 0
                ORDER BY t.base_main_position DESC, t.base_committed_at DESC, t.base_sha DESC,
                         t.is_main_only ASC, t.latest_activity_at DESC, t.target_key ASC
                LIMIT 21
                """
            ).fetchall()
        ]
        assert any("idx_targets_unmerged_window" in d for d in eqp_unmerged), eqp_unmerged
        assert not any("TEMP B-TREE" in d for d in eqp_unmerged), eqp_unmerged

        eqp_hist = [
            r["detail"]
            for r in conn.execute(
                """
                EXPLAIN QUERY PLAN
                SELECT t.target_key
                FROM targets t
                WHERE EXISTS (
                    SELECT 1 FROM reports r JOIN report_tests rt ON rt.report_id = r.id
                    WHERE r.target_key = t.target_key AND rt.test_id = 'bridge-basics'
                )
                ORDER BY t.base_main_position DESC, t.base_committed_at DESC, t.base_sha DESC,
                         t.is_main_only ASC, t.latest_activity_at DESC, t.target_key ASC
                LIMIT 51
                """
            ).fetchall()
        ]
        assert not any("SCAN report_tests" in d for d in eqp_hist), eqp_hist

    app = create_app(settings)
    with TestClient(app) as client:
        for url, max_ms in (
            ("/api/matrix?limit=20", 100.0),
            ("/api/tests/bridge-basics/history?limit=50", 100.0),
            ("/api/targets/latest?limit=1", 100.0),
            ("/api/overview", 50.0),
        ):
            # Warm once so cold Starlette/SQLite mmap jitter doesn't flake, then take best of 3 warm requests
            warm = client.get(url)
            assert warm.status_code == 200
            timings = []
            for _ in range(3):
                t0 = time.perf_counter()
                resp = client.get(url)
                timings.append((time.perf_counter() - t0) * 1000.0)
                assert resp.status_code == 200
            elapsed_ms = min(timings)
            assert elapsed_ms < max_ms, f"{url} took {elapsed_ms:.1f} ms (all={timings}, limit {max_ms:.1f} ms)"

        # Check GZip compression works cleanly over large matrix response
        gz_resp = client.get("/api/matrix?limit=20", headers={"Accept-Encoding": "gzip"})
        assert gz_resp.status_code == 200
        assert gz_resp.headers.get("content-encoding") == "gzip"


def test_git_sync_caching_and_all_merged_refresh(tmp_path: Path):
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    env = {
        **subprocess.os.environ,
        "GIT_AUTHOR_NAME": "Dev",
        "GIT_AUTHOR_EMAIL": "dev@example.com",
        "GIT_COMMITTER_NAME": "Dev",
        "GIT_COMMITTER_EMAIL": "dev@example.com",
    }

    def git(args: list[str]) -> str:
        return subprocess.run(
            ["git", "-C", str(upstream), *args],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        ).stdout

    git(["init", "-b", "main"])
    (upstream / "target" / "linux" / "realtek").mkdir(parents=True)
    f = upstream / "target" / "linux" / "realtek" / "otto.c"
    f.write_text("int a = 1;\n", encoding="utf-8")
    git(["add", "."])
    git(["commit", "-m", "realtek: base"])
    base_sha = git(["rev-parse", "HEAD"]).strip()

    git(["checkout", "-b", "pr"])
    f.write_text("int a = 2;\n", encoding="utf-8")
    git(["commit", "-am", "realtek: fix"])
    patch_text = git(["format-patch", "--stdout", "-1", "HEAD"])
    git(["checkout", "main"])

    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_git_url=str(upstream),
        openwrt_reference_repo=None,
        git_sync_interval_s=0,
    )
    app = create_app(settings)
    mirror = GitMirror(settings)
    assert mirror.ensure_repo()
    assert mirror.index_main_commits() == 1
    # Unchanged HEAD skips re-upserting all commits
    assert mirror.index_main_commits() == 0

    from app.models import ReportSubmission
    from app.storage import ingest_report

    sub = ReportSubmission.model_validate(
        {
            "device": {"slug": "sw", "display_name": "Switch", "soc_family": "RTL930x"},
            "target": {"base_commit": base_sha, "cherry_picks": [{"subject": "realtek: fix", "patch": patch_text}]},
            "tests": [{"id": "bridge-basics", "status": "ok"}],
        }
    )
    res = ingest_report(settings, mirror, sub, user_id=None, submitter_login="mensi")
    tk = res["target_key"]

    with TestClient(app) as client:
        assert client.get("/api/matrix?include_merged=false").json()["pagination"]["total_targets"] == 1

    # Merge patch onto upstream main and sync -> all_merged becomes 1 so include_merged=false hides it
    f.write_text("int a = 2;\n", encoding="utf-8")
    git(["commit", "-am", "realtek: fix"])
    mirror.sync_all()

    with get_conn(settings.db_path) as conn:
        assert conn.execute("SELECT all_merged FROM targets WHERE target_key = ?", (tk,)).fetchone()["all_merged"] == 1
    with TestClient(app) as client:
        assert client.get("/api/matrix?include_merged=false").json()["pagination"]["total_targets"] == 0
        assert client.get("/api/matrix?include_merged=true").json()["pagination"]["total_targets"] == 1


def test_overview_endpoint_latest_main_prev_and_inflight(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_reference_repo=None,
        git_sync_interval_s=0,
    )
    _seed_scaling_dataset(settings.db_path, num_main=35, num_stacks=15)

    # Also add an unmerged cherry-pick based on an OLDER main commit (m=3) than latest_main (m=5 for bridge-basics,
    # m=34 for l3-hw-contract) to verify stale-base cherry-picks do not shadow newer unmerged PRs or show as in-flight.
    stale_sha = f"{4:012x}" + "a" * 28
    stale_pos = 73000 + 3 * 5
    stale_dt = "2026-12-04T03:00:00Z"
    stale_tk = f"stack:{stale_sha[:12]}:999999999999"
    with get_conn(settings.db_path) as conn:
        conn.execute(
            "INSERT INTO cherry_picks VALUES ('pid_stale', ?, 'realtek: stale PR #27999', 'Dev', ?, 27999, NULL, NULL, 0, NULL, ?, 'mensi')",
            (stale_sha, stale_dt, stale_dt),
        )
        conn.execute(
            "INSERT INTO targets VALUES (?, ?, 0, '2026-12-28T00:00:00Z', '2026-12-28T00:00:00Z', ?, ?, 0)",
            (stale_tk, stale_sha, stale_pos, stale_dt),
        )
        conn.execute("INSERT INTO target_cherry_picks VALUES (?, 0, 'pid_stale')", (stale_tk,))
        conn.execute(
            "INSERT INTO reports VALUES ('rep-stale-horaco', ?, 'horaco-sw', NULL, 'mensi', 'reports/stale.json', 'v1', '6.18', 'r1', 3, 1, 2, 2, 0, 0, 0, '2026-12-28T00:00:00Z', '2026-12-28T00:00:00Z')",
            (stale_tk,),
        )
        conn.executemany(
            "INSERT INTO report_tests VALUES ('rep-stale-horaco', ?, 'ok', 'ok', 8, 0, 0, 0, 0, 0, 10)",
            [("l3-hw-contract",), ("bridge-basics",)],
        )

    app = create_app(settings)
    with TestClient(app) as client:
        resp = client.get("/api/overview")
        assert resp.status_code == 200
        data = resp.json()

        assert [d["slug"] for d in data["devices"]] == ["dlink-sw", "horaco-sw"]

        # bridge-basics ran on m=0..5 -> latest_main is m=5, prev is m=4
        bb = data["latest_main"]["horaco-sw"]["bridge-basics"]
        assert bb["base_sha"] == f"{6:012x}" + "a" * 28
        assert bb["prev"] is not None
        assert bb["prev"]["base_sha"] == f"{5:012x}" + "a" * 28
        assert bb["base_sha"] in data["commits"]
        assert bb["prev"]["base_sha"] in data["commits"]

        # l3-hw-contract ran through m=34 -> latest_main is m=34, prev is m=33
        l3 = data["latest_main"]["horaco-sw"]["l3-hw-contract"]
        assert l3["base_sha"] == f"{35:012x}" + "a" * 28
        assert l3["prev"]["base_sha"] == f"{34:012x}" + "a" * 28

        # In-flight on horaco-sw: s=0 is merged (excluded), s=1 (PR #28001, base m=33 >= m=5) wins for bridge-basics & l3-ipv4-host-route.
        # Stale-base PR #27999 (base m=3 < m=34 for l3-hw-contract, < m=5 for bridge-basics) is excluded.
        horaco_inf = data["in_flight"]["horaco-sw"]
        assert "bridge-basics" in horaco_inf
        assert horaco_inf["bridge-basics"]["cherry_pick_ids"] == ["pid_0001"]
        assert data["cherry_picks"]["pid_0001"]["pr_number"] == 28001
        assert "l3-hw-contract" not in horaco_inf

        # dlink-sw had no cherry-pick reports
        assert data["in_flight"]["dlink-sw"] == {}

        # Disabling cherry-picks empties in_flight
        no_cp = client.get("/api/overview?include_cherrypicks=false").json()
        assert no_cp["in_flight"] == {"horaco-sw": {}, "dlink-sw": {}}
