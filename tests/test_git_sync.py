from __future__ import annotations

import subprocess
from pathlib import Path

from app.config import Settings
from app.db import get_conn, init_db
from app.git_sync import GitMirror
from app.models import ReportSubmission
from app.storage import ingest_report


def test_git_sync_ancestry_and_merged_patch_detection(tmp_path: Path):
    upstream = tmp_path / "upstream_openwrt"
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
    f.write_text("int v = 1;\n", encoding="utf-8")
    git(["add", "."])
    git(["commit", "-m", "realtek: base commit"])
    sha1 = git(["rev-parse", "HEAD"]).strip()

    f.write_text("int v = 2;\n", encoding="utf-8")
    git(["commit", "-am", "generic: unrelated commit"])
    sha2 = git(["rev-parse", "HEAD"]).strip()

    # Create a cherry-pick patch on a side branch before it merges to main
    git(["checkout", "-b", "pr-branch", sha2])
    f.write_text("int v = 3;\n", encoding="utf-8")
    git(["commit", "-am", "realtek: fix vlan separation"])
    cp_patch = git(["format-patch", "--stdout", "-1", "HEAD"])
    git(["checkout", "main"])

    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_git_url=str(upstream),
        openwrt_reference_repo=None,
        git_sync_interval_s=0,
    )
    init_db(settings.db_path)
    mirror = GitMirror(settings)
    assert mirror.ensure_repo()
    assert mirror.index_main_commits() == 2

    # Short SHA resolution + monotonic main_position
    c1 = mirror.resolve_commit(sha1[:9])
    c2 = mirror.resolve_commit(sha2[:9])
    assert c1["sha"] == sha1
    assert c2["sha"] == sha2
    assert c2["main_position"] - c1["main_position"] == 1

    # Submit a report with the unmerged cherry-pick
    sub = ReportSubmission.model_validate(
        {
            "device": {"slug": "test-sw", "display_name": "Test Switch", "soc_family": "RTL930x"},
            "target": {
                "base_commit": sha2[:10],
                "cherry_picks": [{"subject": "realtek: fix vlan separation", "patch": cp_patch}],
            },
            "tests": [{"id": "l3-vlan-separation", "status": "ok", "counts": {"pass": 13, "fail": 0, "skip": 0, "note": 0}}],
        }
    )
    res = ingest_report(settings, mirror, sub, user_id=None, submitter_login="mensi")
    pid = res["cherry_pick_ids"][0]
    assert mirror.detect_merged_cherry_picks() == 0

    # Now merge the same fix into upstream main and fetch!
    f.write_text("int v = 3;\n", encoding="utf-8")
    git(["commit", "-am", "realtek: fix vlan separation"])
    sha3 = git(["rev-parse", "HEAD"]).strip()

    assert mirror.fetch_updates()
    assert mirror.index_main_commits() == 3
    matched = mirror.detect_merged_cherry_picks()
    assert matched == 1

    with get_conn(settings.db_path) as conn:
        row = conn.execute("SELECT merged_in_sha FROM cherry_picks WHERE patch_id = ?", (pid,)).fetchone()
        assert row["merged_in_sha"] == sha3
