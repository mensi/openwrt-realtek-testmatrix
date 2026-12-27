from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.auth import upsert_github_user
from app.config import Settings
from app.db import init_db
from app.main import create_app


def _make_git_repo_with_patch(tmp_path: Path) -> tuple[Path, str, str, str, str]:
    """Create a tiny real git repo with a base commit and two independent cherry-picks of the same change."""
    repo = tmp_path / "src_openwrt"
    repo.mkdir()
    env_a = {
        "GIT_AUTHOR_NAME": "Alice",
        "GIT_AUTHOR_EMAIL": "alice@example.com",
        "GIT_COMMITTER_NAME": "Alice",
        "GIT_COMMITTER_EMAIL": "alice@example.com",
        "GIT_COMMITTER_DATE": "2026-12-20T10:00:00Z",
        "GIT_AUTHOR_DATE": "2026-12-20T10:00:00Z",
    }
    env_b = {
        "GIT_AUTHOR_NAME": "Alice",
        "GIT_AUTHOR_EMAIL": "alice@example.com",
        "GIT_COMMITTER_NAME": "Bob",
        "GIT_COMMITTER_EMAIL": "bob@example.com",
        "GIT_COMMITTER_DATE": "2026-12-21T15:00:00Z",
        "GIT_AUTHOR_DATE": "2026-12-20T10:00:00Z",
    }

    def git(args: list[str], env: dict[str, str] | None = None) -> str:
        res = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=True,
            env={**subprocess.os.environ, **(env or {})},
        )
        return res.stdout

    git(["init", "-b", "main"])
    (repo / "driver.c").write_text("int route_offload = 0;\n", encoding="utf-8")
    git(["add", "driver.c"])
    git(["commit", "-m", "realtek: initial driver"], env=env_a)
    base_sha = git(["rev-parse", "HEAD"]).strip()

    # Alice commits fix
    git(["checkout", "-b", "alice-fix"])
    (repo / "driver.c").write_text("int route_offload = 1;\n", encoding="utf-8")
    git(["commit", "-am", "realtek: dsa: enable ipv4 host route offload"], env=env_a)
    sha_a = git(["rev-parse", "HEAD"]).strip()
    patch_a = git(["format-patch", "--stdout", "-1", sha_a])

    # Bob cherry-picks same change onto base_sha with different committer/timestamp -> different SHA!
    git(["checkout", "-b", "bob-fix", base_sha])
    (repo / "driver.c").write_text("int route_offload = 1;\n", encoding="utf-8")
    git(["commit", "-am", "realtek: dsa: enable ipv4 host route offload"], env=env_b)
    sha_b = git(["rev-parse", "HEAD"]).strip()
    patch_b = git(["format-patch", "--stdout", "-1", sha_b])

    assert sha_a != sha_b
    git(["checkout", "main"])
    return repo, base_sha, sha_a, patch_a, patch_b


def _sample_report(base_sha: str, device_slug: str, soc_family: str, tests: list[dict], cherry_picks: list[dict] | None = None) -> dict:
    return {
        "schema_version": 1,
        "device": {
            "slug": device_slug,
            "board_name": device_slug.replace("-", ",", 1),
            "display_name": device_slug.upper(),
            "soc_family": soc_family,
            "soc_model": "RTL9302D" if soc_family == "RTL930x" else "RTL9311",
        },
        "target": {
            "base_commit": base_sha,
            "cherry_picks": cherry_picks or [],
        },
        "run": {
            "suite_version": "a0b705b",
            "kernel": "6.18.68",
            "loops": 3,
            "is_partial": len(tests) < 20,
        },
        "tests": tests,
    }


def test_full_api_workflow(tmp_path: Path):
    src_repo, base_sha, sha_a, patch_a, patch_b = _make_git_repo_with_patch(tmp_path)

    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_git_url=str(src_repo),
        openwrt_reference_repo=None,
        bootstrap_admin_token="test-bootstrap-secret",
        git_sync_interval_s=0,
    )
    app = create_app(settings)
    app.state.git_mirror.ensure_repo()
    app.state.git_mirror.index_main_commits()

    with TestClient(app) as client:
        # 1. Unauthenticated submission rejected (with CSRF header)
        r = client.post("/api/reports", json={}, headers={"X-Requested-With": "rtm"})
        assert r.status_code == 401

        # 2. Bootstrap admin login & mint agent token
        csrf = {"X-Requested-With": "rtm"}
        r = client.post("/api/auth/bootstrap", json={"token": "test-bootstrap-secret"}, headers=csrf)
        assert r.status_code == 200
        r = client.post("/api/tokens", json={"name": "agent-1"}, headers=csrf)
        assert r.status_code == 201
        tok_data = r.json()
        assert tok_data["token"].startswith("rtm_")
        auth_headers = {"Authorization": f"Bearer {tok_data['token']}"}

        # 3. Contributor approval gate: external GitHub users are NOT auto-admin or auto-approved
        uid_bob = upsert_github_user(settings, github_id=2001, github_login="bob", avatar_url=None)
        uid_charlie = upsert_github_user(settings, github_id=2002, github_login="charlie", avatar_url=None)
        users_resp = client.get("/api/admin/users").json()["users"]
        bob_row = next(u for u in users_resp if u["id"] == uid_bob)
        charlie_row = next(u for u in users_resp if u["id"] == uid_charlie)
        assert bob_row["is_admin"] is False and bob_row["is_approved"] is False
        assert charlie_row["is_admin"] is False and charlie_row["is_approved"] is False

        # Approve charlie via admin endpoint
        r = client.patch(f"/api/admin/users/{uid_charlie}", json={"is_approved": True}, headers=csrf)
        assert r.status_code == 200 and r.json()["is_approved"] is True

        # 4. Submit plain main baseline on device A (partial -t run 1 + partial -t run 2)
        base_rep1 = _sample_report(
            base_sha,
            "horaco-zx-sw82ts-l2p",
            "RTL930x",
            [
                {
                    "id": "l3-ipv4-host-route",
                    "status": "fail",
                    "raw_result": "FAIL",
                    "counts": {"pass": 2, "fail": 6, "skip": 0, "note": 0},
                    "log_txt": "FAIL: 2. direct host route\n",
                }
            ],
        )
        r1 = client.post("/api/reports", json=base_rep1, headers=auth_headers)
        assert r1.status_code == 201
        rep1_id = r1.json()["report_id"]

        # Verify full report JSON detail contains log_txt
        det = client.get(f"/api/reports/{rep1_id}").json()
        assert det["tests"][0]["log_txt"] == "FAIL: 2. direct host route\n"

        # 5. Two different users cherry-pick the SAME patch onto base_sha with DIFFERENT commit SHAs
        cp_rep_a = _sample_report(
            base_sha,
            "horaco-zx-sw82ts-l2p",
            "RTL930x",
            [
                {
                    "id": "l3-ipv4-host-route",
                    "status": "ok",
                    "raw_result": "ok",
                    "counts": {"pass": 8, "fail": 0, "skip": 0, "note": 0},
                }
            ],
            cherry_picks=[
                {
                    "orig_sha": sha_a,
                    "subject": "realtek: dsa: enable ipv4 host route offload",
                    "author_name": "Alice",
                    "patch": patch_a,
                }
            ],
        )
        r_a = client.post("/api/reports", json=cp_rep_a, headers=auth_headers)
        assert r_a.status_code == 201

        # Device B checks /api/targets/latest?untested_by=linksys-lgs352c and discovers Alice's cherry-pick stack!
        latest = client.get("/api/targets/latest", params={"untested_by": "linksys-lgs352c"}).json()
        assert latest["target"] is not None
        assert latest["target"]["target_key"] == r_a.json()["target_key"]
        assert latest["target"]["all_patches_available"] is True
        assert "l3-ipv4-host-route" in latest["target"]["missing_tests_for_device"]

        # Download patches.mbox and verify it applies cleanly via git am onto a fresh clone of base_sha!
        mbox_url = latest["target"]["patches_mbox_url"]
        mbox_resp = client.get(mbox_url)
        assert mbox_resp.status_code == 200
        test_clone = tmp_path / "am_verify"
        subprocess.run(["git", "clone", str(src_repo), str(test_clone)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(test_clone), "checkout", base_sha], check=True, capture_output=True)
        am_proc = subprocess.run(
            ["git", "-C", str(test_clone), "am"],
            input=mbox_resp.text,
            text=True,
            capture_output=True,
            env={
                **subprocess.os.environ,
                "GIT_COMMITTER_NAME": "Runner",
                "GIT_COMMITTER_EMAIL": "runner@example.com",
            },
        )
        assert am_proc.returncode == 0, am_proc.stderr
        assert (test_clone / "driver.c").read_text(encoding="utf-8") == "int route_offload = 1;\n"

        # Now Device B submits Bob's independently cherry-picked commit (different SHA, same patch-id)
        cp_rep_b = _sample_report(
            base_sha,
            "linksys-lgs352c",
            "RTL931x",
            [
                {
                    "id": "l3-ipv4-host-route",
                    "status": "ok",
                    "raw_result": "ok",
                    "counts": {"pass": 8, "fail": 0, "skip": 0, "note": 0},
                }
            ],
            cherry_picks=[
                {
                    "orig_sha": "deadbeef" * 5,
                    "subject": "realtek: dsa: enable ipv4 host route offload",
                    "author_name": "Alice",
                    "patch": patch_b,
                }
            ],
        )
        r_b = client.post("/api/reports", json=cp_rep_b, headers=auth_headers)
        assert r_b.status_code == 201
        # Must land on the EXACT same target_key!
        assert r_b.json()["target_key"] == r_a.json()["target_key"]

        # 6. Attach OpenWrt PR# post-submission via PATCH /api/cherrypicks/{patch_id}
        pid = r_a.json()["cherry_pick_ids"][0]
        pr_upd = client.patch(
            f"/api/cherrypicks/{pid}",
            json={"pr_number": 27968, "note": "Confirmed on RTL930x & RTL931x"},
            headers=auth_headers,
        )
        assert pr_upd.status_code == 200
        assert pr_upd.json()["cherry_pick"]["pr_number"] == 27968

        # 7. Verify /api/matrix includes both devices, base commit, cherry-pick PR metadata, and all reports
        matrix = client.get("/api/matrix").json()
        assert len(matrix["devices"]) == 2
        assert matrix["cherry_picks"][pid]["pr_number"] == 27968
        assert len(matrix["reports"]) == 3

        # 8. Delete report works and cleans up
        del_resp = client.delete(f"/api/reports/{rep1_id}", headers=auth_headers)
        assert del_resp.status_code == 200
        assert client.get(f"/api/reports/{rep1_id}").status_code == 404


def test_github_oauth_requests_no_scope(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_reference_repo=None,
        github_client_id="gh-client-123",
        github_client_secret="gh-secret-456",
        git_sync_interval_s=0,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        resp = client.get("/auth/github/login", follow_redirects=False)
        assert resp.status_code == 302
        loc = resp.headers["location"]
        assert loc.startswith("https://github.com/login/oauth/authorize?")
        assert "scope=" not in loc

