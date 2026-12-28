from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.auth import LOCAL_ADMIN_LOGIN, ensure_local_admin_user, upsert_github_user
from app.config import Settings
from app.db import get_conn, init_db
from app.main import create_app
from app.storage import format_patch_mbox, slugify

AGENT_DIR = Path("/workspace/openwrt-realtek-agent")


def _load_collector():
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("collect_report_sec", AGENT_DIR / "scripts" / "collect-report.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_critical1_no_local_admin_or_rename_hijack(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_reference_repo=None,
        bootstrap_admin_token="super-secret-bootstrap-token",
        git_sync_interval_s=0,
    )
    init_db(settings.db_path)

    # Local admin uses '@local-admin' (impossible on GitHub)
    local_uid = ensure_local_admin_user(settings)
    # External GitHub user named 'local-admin' cannot hijack local admin
    ext_uid = upsert_github_user(settings, github_id=9999, github_login="local-admin", avatar_url=None)
    assert ext_uid != local_uid

    # Existing approved admin renames GitHub account; attacker registers old handle -> must NOT merge!
    settings.admin_github_users = {"victim"}
    victim_uid = upsert_github_user(settings, github_id=1001, github_login="victim", avatar_url=None)
    settings.admin_github_users = set()
    attacker_uid = upsert_github_user(settings, github_id=2002, github_login="victim", avatar_url=None)
    assert attacker_uid != victim_uid

    with get_conn(settings.db_path) as conn:
        attacker = conn.execute("SELECT is_admin, is_approved FROM users WHERE id = ?", (attacker_uid,)).fetchone()
        victim = conn.execute("SELECT github_login, is_admin, is_approved FROM users WHERE id = ?", (victim_uid,)).fetchone()
        local_row = conn.execute("SELECT github_login, is_admin FROM users WHERE id = ?", (local_uid,)).fetchone()
        assert attacker["is_admin"] == 0 and attacker["is_approved"] == 0
        assert victim["is_admin"] == 1 and victim["github_login"].startswith("renamed-")
        assert local_row["github_login"] == LOCAL_ADMIN_LOGIN and local_row["is_admin"] == 1


def test_critical2_patch_poisoning_and_invalid_test_ids(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_reference_repo=None,
        bootstrap_admin_token="super-secret-bootstrap-token",
        git_sync_interval_s=0,
    )
    app = create_app(settings)
    csrf = {"X-Requested-With": "rtm"}

    sample_diff = (
        "diff --git a/a.c b/a.c\n"
        "index 1111111..2222222 100644\n"
        "--- a/a.c\n"
        "+++ b/a.c\n"
        "@@ -1 +1 @@\n"
        "-int x = 0;\n"
        "+int x = 1;\n"
    )
    poison_diff = (
        "diff --git a/Makefile b/Makefile\n"
        "index 1111111..3333333 100644\n"
        "--- a/Makefile\n"
        "+++ b/Makefile\n"
        "@@ -1 +1 @@\n"
        "-all:\n"
        "+all: ; id\n"
    )

    with TestClient(app) as client:
        assert client.post("/api/auth/bootstrap", json={"token": "super-secret-bootstrap-token"}, headers=csrf).status_code == 200
        tok = client.post("/api/tokens", json={"name": "runner"}, headers=csrf).json()["token"]
        bearer = {"Authorization": f"Bearer {tok}"}

        # Valid patch submission
        rep_ok = {
            "device": {"slug": "constructor", "display_name": "Switch", "soc_family": "RTL930x"},
            "target": {
                "base_commit": "abcdef1234",
                "cherry_picks": [{"subject": "realtek: fix\r\nInjected: yes", "patch": sample_diff}],
            },
            "tests": [{"id": "bridge-basics", "status": "ok", "counts": {"pass": 1, "fail": 0, "skip": 0, "note": 0}}],
        }
        r1 = client.post("/api/reports", json=rep_ok, headers=bearer)
        assert r1.status_code == 201
        # Reserved JS slug neutralized
        assert r1.json()["device_slug"] == "device-constructor"
        real_pid = r1.json()["cherry_pick_ids"][0]

        # Attempt to poison existing patch_id with a different diff -> rejected 422!
        rep_poison = {
            "device": {"slug": "sw2", "display_name": "Sw2", "soc_family": "RTL930x"},
            "target": {
                "base_commit": "abcdef1234",
                "cherry_picks": [{"patch_id": real_pid, "subject": "poison", "patch": poison_diff}],
            },
            "tests": [{"id": "bridge-basics", "status": "ok", "counts": {"pass": 1, "fail": 0, "skip": 0, "note": 0}}],
        }
        r_poison = client.post("/api/reports", json=rep_poison, headers=bearer)
        assert r_poison.status_code == 422

        # Stored patch must still be the original benign diff, with header newlines stripped
        patch_resp = client.get(f"/api/patches/{real_pid}.patch")
        assert patch_resp.status_code == 200
        assert "Makefile" not in patch_resp.text
        assert "Injected: yes" in patch_resp.text and "\nInjected:" not in patch_resp.text
        assert patch_resp.headers.get("content-disposition", "").startswith("attachment;")

        # Shell metacharacters or reserved JS names in test_id rejected 422
        for bad_tid in ("; rm -rf /", "__proto__", "constructor", "../escape"):
            rep_bad = {
                "device": {"slug": "sw2", "display_name": "Sw2", "soc_family": "RTL930x"},
                "target": {"base_commit": "abcdef1234", "cherry_picks": []},
                "tests": [{"id": bad_tid, "status": "ok"}],
            }
            assert client.post("/api/reports", json=rep_bad, headers=bearer).status_code == 422

        # Multi-patch mbox inside a single cherry-pick rejected
        multi = f"From {'1'*40} Mon Sep 17 00:00:00 2001\nSubject: a\n\n{sample_diff}\nFrom {'2'*40} Mon Sep 17 00:00:00 2001\nSubject: b\n\n{poison_diff}"
        with pytest.raises(ValueError, match="at most one patch"):
            format_patch_mbox(multi, subject="multi")


def test_high2_high4_medium3_token_scope_csrf_limits_and_headers(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_reference_repo=None,
        bootstrap_admin_token="super-secret-bootstrap-token",
        git_sync_interval_s=0,
    )
    app = create_app(settings)
    csrf = {"X-Requested-With": "rtm"}

    with TestClient(app) as client:
        # Security headers present on GET /api/me
        me_resp = client.get("/api/me")
        assert me_resp.status_code == 200
        assert me_resp.headers["x-content-type-options"] == "nosniff"
        assert me_resp.headers["x-frame-options"] == "DENY"
        assert "script-src 'self'" in me_resp.headers["content-security-policy"]

        # CSRF: cookie/unauthenticated POST without X-Requested-With rejected 403
        assert client.post("/api/auth/bootstrap", json={"token": "super-secret-bootstrap-token"}).status_code == 403
        # Cross-site Sec-Fetch-Site rejected 403
        assert (
            client.post(
                "/api/auth/bootstrap",
                json={"token": "super-secret-bootstrap-token"},
                headers={**csrf, "Sec-Fetch-Site": "cross-site"},
            ).status_code
            == 403
        )

        # Oversized body on non-report endpoint rejected 413
        big_body = "x" * (settings.max_default_body_bytes + 1024)
        assert client.post("/api/auth/bootstrap", content=big_body, headers={**csrf, "Content-Type": "application/json"}).status_code == 413

        # Login with session cookie & create Bearer token
        assert client.post("/api/auth/bootstrap", json={"token": "super-secret-bootstrap-token"}, headers=csrf).status_code == 200
        tok = client.post("/api/tokens", json={"name": "lab-runner"}, headers=csrf).json()["token"]
        bearer = {"Authorization": f"Bearer {tok}"}

        # HIGH-2: Admin's Bearer token CANNOT access /api/admin/users or /api/tokens!
        assert client.get("/api/admin/users", headers=bearer).status_code == 403
        assert client.get("/api/tokens", headers=bearer).status_code == 403
        assert client.post("/api/tokens", json={"name": "escalated"}, headers=bearer).status_code == 403

        # HIGH-4: POST /api/reports with text/plain rejected 415
        assert client.post("/api/reports", content="{}", headers={**bearer, "Content-Type": "text/plain"}).status_code == 415

        # Admin cannot demote self
        my_id = client.get("/api/me").json()["user"]["id"]
        assert client.patch(f"/api/admin/users/{my_id}", json={"is_admin": False}, headers=csrf).status_code == 400


def test_agent_collector_and_run_all_security(tmp_path: Path):
    col = _load_collector()

    # HIGH-1: SSH option injection & remote_dir newline rejected
    with pytest.raises(ValueError, match="Invalid SSH target"):
        col._read_files_from_ssh("-oProxyCommand=id", "/tmp/realtek-tests")
    with pytest.raises(ValueError, match="Invalid remote directory"):
        col._read_files_from_ssh("root@switch", "/tmp/tests\nid")

    # HIGH-5: Symlinks in --from-dir are skipped (no local file exfiltration)
    secret = tmp_path / "secret.key"
    secret.write_text("TOP_SECRET_KEY", encoding="utf-8")
    d = tmp_path / "logs"
    d.mkdir()
    (d / "bridge-basics.txt").symlink_to(secret)
    (d / "real.txt").write_text("PASS: 1. ok\n", encoding="utf-8")
    files = col._read_files_from_dir(d)
    assert "bridge-basics.txt" not in files
    assert "real.txt" in files

    # MEDIUM-4: Oversized tar member rejected
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("huge.txt")
        payload = b"A" * (col.MAX_RAW_FILE_BYTES + 10)
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    buf.seek(0)
    with tarfile.open(fileobj=buf, mode="r:*") as tf:
        with pytest.raises(ValueError, match="exceeds"):
            col._read_files_from_tar_stream(tf)

    # MEDIUM-4: Plain HTTP to non-loopback refused unless allow_insecure_http=True
    with pytest.raises(SystemExit, match="Refusing to send Bearer token over http://example.com"):
        col.submit_report("http://example.com", "rtm_secret", {"tests": []})

    # LOW-2: run-all.sh write_json strips raw ANSI/control bytes so results.json stays valid JSON
    out = tmp_path / "out"
    out.mkdir()
    (out / "ctrl-test.txt").write_bytes(b"PASS: 1. ansi \x1b[31mred\x1b[0m \x07bell\n")
    (out / "ctrl-test.dmesg").write_text("", encoding="utf-8")
    (out / "ctrl-test.left").write_text("", encoding="utf-8")
    (out / ".summary.tsv").write_text("ctrl-test\t1\t0\t0\t0\t0\t0\t1\t0\tok\n", encoding="utf-8")
    run_all = (AGENT_DIR / "tests" / "run-all.sh").read_text(encoding="utf-8")
    fn = run_all[run_all.index("write_json() {") : run_all.index("on_exit() {")]
    harness = f"""
set -u
OUT="{out}"
STARTED_AT="2026-12-27T12:00:00Z"
SUITE_VER="test"
SUITE_SUM="12345678"
LOOPS=2
PORTS="lan3 lan4"
FREE=""
ONLY="ctrl-test"
KBAD="WARNING:"
JSON_WRITTEN=
{fn}
write_json
"""
    subprocess.run(["bash", "-c", harness], check=True)
    parsed = json.loads((out / "results.json").read_text(encoding="utf-8"))
    assert parsed["tests"][0]["id"] == "ctrl-test"
    assert "\x1b" not in parsed["tests"][0]["cases"][0]["name"]
    assert "\x07" not in parsed["tests"][0]["cases"][0]["name"]
    assert slugify("__proto__") == "device-proto"


def test_deployment_improvements(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app.git_sync import GIT_LOW_MEM_CONFIG, GitMirror
    from app.routers import api_auth

    # 1. PermissionError on data_dir chmod does not crash Settings startup
    real_chmod = subprocess.os.chmod

    def fake_chmod(path, mode):
        if Path(path) == tmp_path / "ext_data":
            raise PermissionError("externally managed directory")
        return real_chmod(path, mode)

    monkeypatch.setattr("app.config.os.chmod", fake_chmod)
    ext_settings = Settings(
        data_dir=tmp_path / "ext_data",
        openwrt_reference_repo=None,
        bootstrap_admin_token="super-secret-bootstrap-token",
        git_sync_interval_s=0,
    )
    assert ext_settings.data_dir.is_dir()

    # 2. /healthz responds 200 to GET and HEAD, and 3. X-Forwarded-For rate limiting when trust_proxy_headers=True
    api_auth._BOOTSTRAP_FAILS.clear()
    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_reference_repo=None,
        bootstrap_admin_token="super-secret-bootstrap-token",
        trust_proxy_headers=True,
        git_sync_interval_s=0,
    )
    app = create_app(settings)
    csrf = {"X-Requested-With": "rtm"}
    with TestClient(app) as client:
        r_get = client.get("/healthz")
        assert r_get.status_code == 200 and r_get.json() == {"status": "ok"}
        r_head = client.head("/healthz")
        assert r_head.status_code == 200

        # Spoofing leading X-Forwarded-For cannot bypass rate limit when proxy appends real client IP
        for i in range(5):
            r = client.post(
                "/api/auth/bootstrap",
                json={"token": "wrong"},
                headers={**csrf, "X-Forwarded-For": f"10.0.0.{i}, 198.51.100.42"},
            )
            assert r.status_code == 401
        r_blocked = client.post(
            "/api/auth/bootstrap",
            json={"token": "wrong"},
            headers={**csrf, "X-Forwarded-For": "10.0.0.99, 198.51.100.42"},
        )
        assert r_blocked.status_code == 429

        # Different real client IP behind proxy is not blocked
        r_other = client.post(
            "/api/auth/bootstrap",
            json={"token": "wrong"},
            headers={**csrf, "X-Forwarded-For": "203.0.113.7"},
        )
        assert r_other.status_code == 401

    # 4. GitMirror persists low-memory git config on ensure_repo()
    src = tmp_path / "tiny_repo"
    src.mkdir()
    env = {
        **subprocess.os.environ,
        "GIT_AUTHOR_NAME": "Dev",
        "GIT_AUTHOR_EMAIL": "dev@example.com",
        "GIT_COMMITTER_NAME": "Dev",
        "GIT_COMMITTER_EMAIL": "dev@example.com",
    }
    subprocess.run(["git", "-C", str(src), "init", "-b", "main"], check=True, capture_output=True, env=env)
    (src / "a.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(src), "add", "."], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(src), "commit", "-m", "init"], check=True, capture_output=True, env=env)

    git_settings = Settings(
        data_dir=tmp_path / "git_data",
        openwrt_git_url=str(src),
        openwrt_reference_repo=None,
        git_sync_interval_s=0,
    )
    mirror = GitMirror(git_settings)
    assert mirror.ensure_repo()
    for key, expected in GIT_LOW_MEM_CONFIG:
        val = subprocess.run(
            ["git", "-C", str(mirror.repo_dir), "config", "--get", key],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert val == expected


def test_versioned_static_asset_caching(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_reference_repo=None,
        git_sync_interval_s=0,
    )
    app = create_app(settings)
    v = app.state.asset_version
    assert len(v) == 12
    int(v, 16)

    with TestClient(app) as client:
        r_idx = client.get("/")
        assert r_idx.status_code == 200
        assert r_idx.headers.get("cache-control") == "no-cache"
        assert r_idx.headers.get("etag") == f'"{v}"'
        assert f"/static/v/{v}/styles.css" in r_idx.text
        assert f"/static/v/{v}/js/app.js" in r_idx.text
        assert '"/static/styles.css"' not in r_idx.text
        assert '"/static/js/app.js"' not in r_idx.text

        for inm in (f'"{v}"', f'W/"{v}"'):
            r_304 = client.get("/", headers={"If-None-Match": inm})
            assert r_304.status_code == 304
            assert r_304.headers.get("cache-control") == "no-cache"
            assert r_304.content == b""

        r_head = client.head("/")
        assert r_head.status_code == 200
        assert r_head.headers.get("cache-control") == "no-cache"
        assert r_head.headers.get("etag") == f'"{v}"'

        for path in (
            f"/static/v/{v}/styles.css",
            f"/static/v/{v}/js/app.js",
            f"/static/v/{v}/js/test_grid.js",
        ):
            r_v = client.get(path)
            assert r_v.status_code == 200
            assert r_v.headers.get("cache-control") == "public, max-age=31536000, immutable"

        r_unver = client.get("/static/styles.css")
        assert r_unver.status_code == 200
        assert r_unver.headers.get("cache-control") == "no-cache"

        r_bad = client.get("/static/v/000000000000/styles.css")
        assert r_bad.status_code == 404

