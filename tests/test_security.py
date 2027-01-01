from __future__ import annotations

import gzip
import io
import subprocess
import tarfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.archive_parser import MAX_DECOMPRESSED_TAR_BYTES, MAX_RAW_FILE_BYTES, MAX_TAR_MEMBERS, parse_log_archive
from app.auth import LOCAL_ADMIN_LOGIN, ensure_local_admin_user, upsert_github_user
from app.config import Settings
from app.db import get_conn, init_db
from app.main import create_app
from app.storage import format_patch_mbox, slugify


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


def test_archive_upload_security(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_reference_repo=None,
        bootstrap_admin_token="super-secret-bootstrap-token",
        git_sync_interval_s=0,
    )
    app = create_app(settings)
    csrf = {"X-Requested-With": "rtm"}

    def build_gz(entries: list[tuple[str, bytes | None, bytes]]) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, data, kind in entries:
                info = tarfile.TarInfo(name)
                if kind == tarfile.SYMTYPE:
                    info.type = tarfile.SYMTYPE
                    info.linkname = "/etc/passwd"
                    tf.addfile(info)
                elif kind == tarfile.LNKTYPE:
                    info.type = tarfile.LNKTYPE
                    info.linkname = "info"
                    tf.addfile(info)
                else:
                    assert data is not None
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    good_info = (
        b"BOARD='__proto__'\n"
        b"SOC='Realtek RTL9302D'\n"
        b"DISTRIB_REVISION='r39957-abcdef1234'\n"
    )
    good_gz = build_gz(
        [
            ("info", good_info, tarfile.REGTYPE),
            ("sym.txt", None, tarfile.SYMTYPE),
            ("hard.txt", None, tarfile.LNKTYPE),
            ("constructor.txt", b"PASS: 1. reserved id\n", tarfile.REGTYPE),
            ("ctrl-test.txt", b"PASS: 1. ansi \x1b[31mred\x1b[0m \x07bell  ok\n", tarfile.REGTYPE),
        ]
    )

    # Gzip bomb (> MAX_DECOMPRESSED_TAR_BYTES from tiny compressed body)
    bomb_gz = gzip.compress(b"\x00" * (MAX_DECOMPRESSED_TAR_BYTES + 1024), compresslevel=9)
    assert len(bomb_gz) < settings.max_report_bytes

    # Oversized tar member (> MAX_RAW_FILE_BYTES)
    big_member_gz = build_gz([("huge.txt", b"A" * (MAX_RAW_FILE_BYTES + 10), tarfile.REGTYPE)])

    # Too many tar members (> MAX_TAR_MEMBERS)
    many_members_gz = build_gz(
        [(f"m{i}.txt", b"ok\n", tarfile.REGTYPE) for i in range(MAX_TAR_MEMBERS + 2)]
    )

    # Path traversal member
    traversal_gz = build_gz([("../../etc/passwd", b"root:x:0:0", tarfile.REGTYPE)])

    with TestClient(app) as client:
        # Unauthenticated upload rejected (403 CSRF without Bearer, 401 with CSRF or invalid Bearer)
        assert (
            client.post("/api/reports/upload", content=good_gz, headers={"Content-Type": "application/gzip"}).status_code
            == 403
        )
        assert (
            client.post(
                "/api/reports/upload",
                content=good_gz,
                headers={"Content-Type": "application/gzip", "Authorization": "Bearer rtm_invalid"},
            ).status_code
            == 401
        )

        # Sign in as admin and mint contributor token
        assert client.post("/api/auth/bootstrap", json={"token": "super-secret-bootstrap-token"}, headers=csrf).status_code == 200
        tok = client.post("/api/tokens", json={"name": "runner"}, headers=csrf).json()["token"]
        bearer = {"Authorization": f"Bearer {tok}"}

        # Wrong Content-Type rejected 415
        for bad_ct in ("text/plain", "application/json"):
            assert client.post("/api/reports/upload", content=good_gz, headers={**bearer, "Content-Type": bad_ct}).status_code == 415

        # Oversized compressed body rejected 413
        oversized = b"\x00" * (settings.max_report_bytes + 128)
        assert (
            client.post(
                "/api/reports/upload",
                content=oversized,
                headers={**bearer, "Content-Type": "application/gzip"},
            ).status_code
            == 413
        )

        # Gzip bomb, oversized member, too many members, and path traversal rejected 422
        for bad_gz in (bomb_gz, big_member_gz, many_members_gz, traversal_gz):
            r = client.post(
                "/api/reports/upload",
                content=bad_gz,
                headers={**bearer, "Content-Type": "application/gzip"},
            )
            assert r.status_code == 422, r.text

        # Unapproved GitHub user rejected 403
        unapproved_uid = upsert_github_user(settings, github_id=7777, github_login="pending-user", avatar_url=None)
        from app.auth import generate_api_token
        unapproved_tok, prefix, tok_hash = generate_api_token()
        with get_conn(settings.db_path) as conn:
            conn.execute(
                "INSERT INTO api_tokens (user_id, name, token_prefix, token_sha256, created_at) VALUES (?, ?, ?, ?, ?)",
                (unapproved_uid, "pending", prefix, tok_hash, "2026-12-28T00:00:00Z"),
            )
        assert (
            client.post(
                "/api/reports/upload",
                content=good_gz,
                headers={"Authorization": f"Bearer {unapproved_tok}", "Content-Type": "application/gzip"},
            ).status_code
            == 403
        )

        # Valid archive with symlinks, hardlinks, reserved names, and ANSI escapes succeeds cleanly
        r_ok = client.post(
            "/api/reports/upload",
            content=good_gz,
            headers={**bearer, "Content-Type": "application/gzip"},
        )
        assert r_ok.status_code == 201, r_ok.text
        res = r_ok.json()
        assert res["device_slug"] == "device-proto"
        assert res["tests_parsed"] == 1
        detail = client.get(f"/api/reports/{res['report_id']}").json()
        t = detail["tests"][0]
        assert t["id"] == "ctrl-test"
        assert "\x1b" not in t["cases"][0]["name"]
        assert "\x07" not in t["cases"][0]["name"]
        assert slugify("__proto__") == "device-proto"

    # Direct parser check: path traversal raises ValueError
    with pytest.raises(ValueError, match="unsafe path"):
        parse_log_archive(traversal_gz)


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


def test_xss_payloads_safely_stored_and_escaped(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_reference_repo=None,
        bootstrap_admin_token="super-secret-bootstrap-token",
        git_sync_interval_s=0,
    )
    app = create_app(settings)
    csrf = {"X-Requested-With": "rtm"}
    payloads = [
        "<script>alert(1)</script>",
        '"><img src=x onerror=alert(1)>',
        "<svg/onload=alert(1)>",
        "' onmouseover='alert(1)",
    ]

    info_text = (
        f"MODEL='{payloads[0]} {payloads[1]}'\n"
        f"BOARD='{payloads[2]}'\n"
        f"SOC='Realtek RTL9302D {payloads[3]}'\n"
        f"ONLY='{payloads[0]}'\n"
        f"TESTS='{payloads[1]} (sum 12345678)'\n"
        "DISTRIB_REVISION='r39957-abcdef1234'\n"
    ).encode("utf-8")
    txt_body = (
        f"PASS: 1. {payloads[0]}  {payloads[1]}\n"
        f"FAIL: 2. {payloads[2]}  {payloads[3]}\n"
        f"      - {payloads[0]} {payloads[2]}\n"
    ).encode("utf-8")
    dmesg_body = f"[1.0] WARNING: {payloads[0]} {payloads[1]}\n".encode("utf-8")
    left_body = f"> {payloads[2]} {payloads[3]}\n".encode("utf-8")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in (
            ("info", info_text),
            ("xss-test.txt", txt_body),
            ("xss-test.dmesg", dmesg_body),
            ("xss-test.left", left_body),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    gz = buf.getvalue()

    with TestClient(app) as client:
        assert client.post("/api/auth/bootstrap", json={"token": "super-secret-bootstrap-token"}, headers=csrf).status_code == 200
        tok = client.post("/api/tokens", json={"name": "xss-runner"}, headers=csrf).json()["token"]
        bearer = {"Authorization": f"Bearer {tok}"}

        r = client.post(
            "/api/reports/upload",
            params={"note": payloads[1]},
            content=gz,
            headers={**bearer, "Content-Type": "application/gzip"},
        )
        assert r.status_code == 201, r.text
        report_id = r.json()["report_id"]

        detail_resp = client.get(f"/api/reports/{report_id}")
        assert detail_resp.status_code == 200
        assert "application/json" in detail_resp.headers["content-type"]
        assert detail_resp.headers["x-content-type-options"] == "nosniff"
        assert "script-src 'self'" in detail_resp.headers["content-security-policy"]
        detail = detail_resp.json()
        assert detail["tests"][0]["id"] == "xss-test"
        assert detail["tests"][0]["log_txt"]
        assert detail["tests"][0]["dmesg_txt"]
        assert detail["tests"][0]["left_txt"]

    # Verify static/js/utils.js escHtml escapes every dangerous HTML metacharacter
    node_script = (
        "import('./static/js/utils.js').then(({ escHtml }) => {"
        f"  const payloads = {payloads!r};"
        "  for (const p of payloads) {"
        "    const out = escHtml(p);"
        "    if (/[<>\"']/.test(out)) { console.error('UNESCAPED:', out); process.exit(1); }"
        "  }"
        "  console.log('ESC_HTML_OK');"
        "});"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", node_script],
        cwd="/workspace/openwrt-realtek-testmatrix",
        capture_output=True,
        text=True,
        check=True,
    )
    assert "ESC_HTML_OK" in proc.stdout


def test_blinded_review_findings_regressions(tmp_path: Path):
    import time

    from app.archive_parser import _parse_suite_version
    from app.git_sync import compute_patch_id

    # High #3: Multi-commit mbox smuggling rejected by format_patch_mbox and compute_patch_id
    diff_a = (
        "diff --git a/a.c b/a.c\n"
        "index 1111111..2222222 100644\n"
        "--- a/a.c\n+++ b/a.c\n@@ -1 +1 @@\n-int a=0;\n+int a=1;\n"
    )
    diff_b = (
        "diff --git a/b.c b/b.c\n"
        "index 3333333..4444444 100644\n"
        "--- a/b.c\n+++ b/b.c\n@@ -1 +1 @@\n-int b=0;\n+int b=1;\n"
    )
    smuggled_raw_plus_one = (
        f"{diff_a}\nFrom {'1'*40} Mon Sep 17 00:00:00 2001\n"
        f"From: a <a@b>\nDate: Mon, 1 Jan 2026 00:00:00 +0000\nSubject: [PATCH] extra\n\n{diff_b}"
    )
    with pytest.raises(ValueError, match="at most one patch"):
        format_patch_mbox(smuggled_raw_plus_one, subject="benign")

    smuggled_nonhex_from = (
        f"From user@example.com Mon Sep 17 00:00:00 2001\nSubject: a\n\n{diff_a}\n"
        f"From user2@example.com Mon Sep 17 00:00:00 2001\nSubject: b\n\n{diff_b}"
    )
    with pytest.raises(ValueError, match="at most one patch"):
        format_patch_mbox(smuggled_nonhex_from, subject="benign")

    with pytest.raises(ValueError, match="exactly one commit"):
        compute_patch_id(smuggled_nonhex_from)

    # High #2: ReDoS regression checks finish fast (<1s)
    t0 = time.monotonic()
    ver, md5 = _parse_suite_version(" " * 500_000 + "x")
    assert ver == "x" and md5 == ""
    assert (time.monotonic() - t0) < 1.0

    # High #1 & Low #8 & Low #11: malformed results.json, dmesg ReDoS, backslash traversal
    def make_gz(entries: dict[str, bytes]) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, data in entries.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    with pytest.raises(ValueError, match="unsafe path"):
        parse_log_archive(make_gz({"..\\info": b"BOARD='x'\n"}))

    with pytest.raises(ValueError, match="Invalid tests list"):
        parse_log_archive(make_gz({"results.json": b'{"openwrt_release":{"revision":"r1-abcdef1234"},"tests":123}'}))

    dup_entries = [{"id": "a", "status": "ok"} for _ in range(500)]
    dup_json = ('{"openwrt_release":{"revision":"r1-abcdef1234"},"tests":' + str(dup_entries).replace("'", '"') + "}").encode()
    sub_dup, _ = parse_log_archive(make_gz({"results.json": dup_json, "a.txt": b"PASS: 1. ok  ok\n"}))
    assert len(sub_dup.tests) == 1

    many_entries = [{"id": f"t{i}", "status": "ok"} for i in range(260)]
    many_json = ('{"openwrt_release":{"revision":"r1-abcdef1234"},"tests":' + str(many_entries).replace("'", '"') + "}").encode()
    with pytest.raises(ValueError, match="maximum of 256 tests"):
        parse_log_archive(make_gz({"results.json": many_json}))

    t0 = time.monotonic()
    parse_log_archive(
        make_gz(
            {
                "info": b"DISTRIB_REVISION='r1-abcdef1234'\n",
                "t1.txt": b"PASS: 1. ok  ok\n",
                "t1.dmesg": b"rcu" * 600_000,
            }
        )
    )
    assert (time.monotonic() - t0) < 1.0

    # Medium #4: Renamed admin whose old login stays in ADMIN_GITHUB_USERS cannot be hijacked
    s_adm = Settings(
        data_dir=tmp_path / "adm_data",
        openwrt_reference_repo=None,
        bootstrap_admin_token="super-secret-bootstrap-token",
        git_sync_interval_s=0,
    )
    init_db(s_adm.db_path)
    s_adm.admin_github_users = {"alice"}
    alice_uid = upsert_github_user(s_adm, github_id=101, github_login="alice", avatar_url=None)
    # Attacker grabs freed username 'alice' while 'alice' is still in ADMIN_GITHUB_USERS
    eve_uid = upsert_github_user(s_adm, github_id=202, github_login="alice", avatar_url=None)
    assert eve_uid != alice_uid
    with get_conn(s_adm.db_path) as conn:
        eve = conn.execute("SELECT is_admin, is_approved FROM users WHERE id = ?", (eve_uid,)).fetchone()
        assert eve["is_admin"] == 0 and eve["is_approved"] == 0

    # Medium #6, Medium #7, Low #8, Low #10 via HTTP API
    settings = Settings(
        data_dir=tmp_path / "api_data",
        openwrt_reference_repo=None,
        bootstrap_admin_token="super-secret-bootstrap-token",
        git_sync_interval_s=0,
    )
    app = create_app(settings)
    csrf = {"X-Requested-With": "rtm"}
    with TestClient(app) as client:
        assert client.post("/api/auth/bootstrap", json={"token": "super-secret-bootstrap-token"}, headers=csrf).status_code == 200
        tok = client.post("/api/tokens", json={"name": "sec"}, headers=csrf).json()["token"]
        bearer = {"Authorization": f"Bearer {tok}"}

        # Duplicate test_id rejected 422 with zero orphaned report files
        r_dup = client.post(
            "/api/reports",
            json={
                "device": {"slug": "sw1", "display_name": "Sw1", "soc_family": "RTL930x"},
                "target": {"base_commit": "abcdef1234", "cherry_picks": []},
                "tests": [
                    {"id": "eth-tx-reclaim", "status": "ok"},
                    {"id": "eth-tx-reclaim", "status": "fail"},
                ],
            },
            headers=bearer,
        )
        assert r_dup.status_code == 422
        assert list(settings.reports_dir.glob("*.json")) == []

        # Reserved patch_id rejected 422
        r_res_pid = client.post(
            "/api/reports",
            json={
                "device": {"slug": "sw1", "display_name": "Sw1", "soc_family": "RTL930x"},
                "target": {
                    "base_commit": "abcdef1234",
                    "cherry_picks": [{"patch_id": "constructor", "subject": "bad"}],
                },
                "tests": [{"id": "bridge-basics", "status": "ok"}],
            },
            headers=bearer,
        )
        assert r_res_pid.status_code == 422

        # Invalid calendar timestamp rejected 422; future timestamp clamped to server time
        r_bad_ts = client.post(
            "/api/reports",
            json={
                "device": {"slug": "sw1", "display_name": "Sw1", "soc_family": "RTL930x"},
                "target": {"base_commit": "abcdef1234", "cherry_picks": []},
                "run": {"finished_at": "9999-99-99T99:99:99Z"},
                "tests": [{"id": "bridge-basics", "status": "ok"}],
            },
            headers=bearer,
        )
        assert r_bad_ts.status_code == 422

        r_fut_ts = client.post(
            "/api/reports",
            json={
                "device": {"slug": "sw1", "display_name": "Sw1", "soc_family": "RTL930x"},
                "target": {"base_commit": "abcdef1234", "cherry_picks": []},
                "run": {"finished_at": "9999-12-31T23:59:59Z"},
                "tests": [{"id": "bridge-basics", "status": "ok"}],
            },
            headers=bearer,
        )
        assert r_fut_ts.status_code == 201
        detail = client.get(f"/api/reports/{r_fut_ts.json()['report_id']}").json()
        assert not detail["run"]["finished_at"].startswith("9999")

        # Low #8: Unicode superscript and huge integer in search query return 200, not 500
        assert client.get("/api/matrix?q=%C2%B2").status_code == 200
        assert client.get("/api/matrix?q=99999999999999999999999999999").status_code == 200

