from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from app.case_diff import build_case_verdict_map, diff_case_maps, needs_case_diff
from app.config import Settings
from app.db import get_conn
from app.main import create_app


def _make_git_repo(path: Path) -> tuple[str, str]:
    env = {
        **subprocess.os.environ,
        "GIT_AUTHOR_NAME": "Dev",
        "GIT_AUTHOR_EMAIL": "dev@example.com",
        "GIT_COMMITTER_NAME": "Dev",
        "GIT_COMMITTER_EMAIL": "dev@example.com",
    }

    def git(args: list[str], date: str | None = None) -> str:
        run_env = dict(env)
        if date:
            run_env["GIT_AUTHOR_DATE"] = date
            run_env["GIT_COMMITTER_DATE"] = date
        return subprocess.run(
            ["git", "-C", str(path), *args],
            capture_output=True,
            text=True,
            check=True,
            env=run_env,
        ).stdout.strip()

    path.mkdir()
    git(["init", "-b", "main"])
    (path / "file.txt").write_text("base\n", encoding="utf-8")
    git(["add", "."])
    git(["commit", "-m", "realtek: base commit"], date="2026-12-27T09:00:00Z")
    sha1 = git(["rev-parse", "HEAD"])

    (path / "file.txt").write_text("next\n", encoding="utf-8")
    git(["commit", "-am", "realtek: second commit"], date="2026-12-28T09:00:00Z")
    sha2 = git(["rev-parse", "HEAD"])
    return sha1, sha2


def _submit_report(client: TestClient, token: str, payload: dict) -> dict:
    resp = client.post(
        "/api/reports",
        json=payload,
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def test_build_and_diff_case_maps():
    assert build_case_verdict_map(
        [
            {"verdict": "PASS", "name": "1. a"},
            {"verdict": "FAIL", "name": "2. b"},
            {"verdict": "SKIP", "name": "3. c"},
            {"verdict": "ABORT", "name": "4. d"},
            {"verdict": "NOTE", "name": "info"},
        ]
    ) == {"1. a": "P", "2. b": "F", "3. c": "S", "4. d": "A"}

    # New failing cases on previously ok test -> r=0, nf=1
    assert diff_case_maps(
        {"1. a": "P", "2. b": "P", "3a. new": "F"},
        {"1. a": "P", "2. b": "P"},
    ) == {"c": 2, "r": 0, "i": 0, "nf": 1, "np": 0}

    # Masked regression: 2 PASS->FAIL + 2 new PASS (total pass unchanged) -> r=2, np=2
    assert diff_case_maps(
        {"1d. proto": "F", "2d. vlan": "F", "1e. new": "P", "2e. new": "P"},
        {"1d. proto": "P", "2d. vlan": "P"},
    ) == {"c": 2, "r": 2, "i": 0, "nf": 0, "np": 2}

    # Fix + new failing cases (tc-flower pattern) -> r=0, i=1, nf=2, np=1
    assert diff_case_maps(
        {"A4b. lastused": "P", "K. frag1": "F", "K. frag2": "F", "K. icmp": "P"},
        {"A4b. lastused": "F"},
    ) == {"c": 1, "r": 0, "i": 1, "nf": 2, "np": 1}

    # Unique prefix match when measured values are embedded in case name (11c.)
    assert diff_case_maps(
        {"11c. layer2: lan4=32 lan6=32": "P"},
        {"11c. layer2: lan4=64 lan6=0": "F"},
    ) == {"c": 1, "r": 0, "i": 1, "nf": 0, "np": 0}

    # Repeated prefix 'K.' must NOT cross-match distinct cases
    assert diff_case_maps(
        {"K. new rule": "F", "A1. ok": "P"},
        {"K. old rule": "P", "A1. ok": "P"},
    ) == {"c": 1, "r": 0, "i": 0, "nf": 1, "np": 0}

    # SKIP -> FAIL on same case name is not a regression
    assert diff_case_maps({"1. a": "F"}, {"1. a": "S"}) == {"c": 1, "r": 0, "i": 0, "nf": 0, "np": 0}

    # Empty / None maps return None
    assert diff_case_maps({}, {"1. a": "P"}) is None
    assert diff_case_maps(None, {"1. a": "P"}) is None
    assert diff_case_maps({"1. a": "P"}, None) is None

    # needs_case_diff gate
    assert not needs_case_diff({"s": "ok", "f": 0}, {"s": "ok", "f": 0})
    assert not needs_case_diff({"s": "fail", "f": 1}, {"s": "skip", "f": 0})
    assert needs_case_diff({"s": "fail", "f": 1}, {"s": "ok", "f": 0})
    assert needs_case_diff({"s": "ok", "f": 0}, {"s": "fail", "f": 1})


def test_case_diff_endpoints_and_startup_backfill(tmp_path: Path):
    upstream = tmp_path / "upstream"
    sha1, sha2 = _make_git_repo(upstream)
    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_git_url=str(upstream),
        openwrt_reference_repo=None,
        git_sync_interval_s=0,
        bootstrap_admin_token="test-bootstrap-token-1234",
    )
    app = create_app(settings)
    app.state.git_mirror.sync_all()
    with TestClient(app) as client:
        assert client.post(
            "/api/auth/bootstrap",
            json={"token": "test-bootstrap-token-1234"},
            headers={"X-Requested-With": "rtm"},
        ).status_code == 200
        tok = client.post(
            "/api/tokens",
            json={"name": "agent"},
            headers={"X-Requested-With": "rtm"},
        ).json()["token"]

        dev = {"slug": "horaco-sw", "display_name": "Horaco", "soc_family": "RTL930x", "soc_model": "RTL9302D"}

        # Baseline commit sha1:
        # - l3-bridge-vid: 2/2 ok
        # - host-delivery: 2/3 fail (1a=P, 1b=P, 1c=F)
        # - tc-flower: 1/2 fail (A1=P, A4=F)
        # - conduit-frames: 1/1 ok (legacy summary-only simulation below)
        r1 = _submit_report(
            client,
            tok,
            {
                "device": dev,
                "target": {"base_commit": sha1, "cherry_picks": []},
                "run": {"finished_at": "2026-12-27T10:00:00Z"},
                "tests": [
                    {
                        "id": "l3-bridge-vid",
                        "status": "ok",
                        "counts": {"pass": 2, "fail": 0, "skip": 0, "note": 0},
                        "cases": [{"verdict": "PASS", "name": "1. a"}, {"verdict": "PASS", "name": "2. b"}],
                    },
                    {
                        "id": "host-delivery",
                        "status": "fail",
                        "counts": {"pass": 2, "fail": 1, "skip": 0, "note": 0},
                        "cases": [
                            {"verdict": "PASS", "name": "1a. own"},
                            {"verdict": "PASS", "name": "1b. bcast"},
                            {"verdict": "FAIL", "name": "1c. ptp"},
                        ],
                    },
                    {
                        "id": "tc-flower",
                        "status": "fail",
                        "counts": {"pass": 1, "fail": 1, "skip": 0, "note": 0},
                        "cases": [{"verdict": "PASS", "name": "A1. drop"}, {"verdict": "FAIL", "name": "A4. lastused"}],
                    },
                    {
                        "id": "conduit-frames",
                        "status": "ok",
                        "counts": {"pass": 2, "fail": 0, "skip": 0, "note": 0},
                    },
                ],
            },
        )
        r1_id = r1["report_id"]

        # Second commit sha2:
        # - l3-bridge-vid: 2/3 fail (1. a=P, 2. b=P, 3a. new=F) -> NOT a regression (nf=1, r=0)
        # - host-delivery: 2/4 fail (1a=P, 1b=F [regressed!], 1c=F, 1e=P [new pass]) -> IS a regression (r=1, np=1)
        # - tc-flower: 2/4 fail (A1=P, A4=P [fixed!], K. f1=F, K. f2=F) -> IS improved (i=1, r=0, nf=2)
        # - l3-table-full: brand-new test starting as FAIL -> no baseline, NOT a regression
        # - conduit-frames: legacy summary-only (no cases), 2/3 fail -> fallback count check
        _submit_report(
            client,
            tok,
            {
                "device": dev,
                "target": {"base_commit": sha2, "cherry_picks": []},
                "run": {"finished_at": "2026-12-28T10:00:00Z"},
                "tests": [
                    {
                        "id": "l3-bridge-vid",
                        "status": "fail",
                        "counts": {"pass": 2, "fail": 1, "skip": 0, "note": 0},
                        "cases": [
                            {"verdict": "PASS", "name": "1. a"},
                            {"verdict": "PASS", "name": "2. b"},
                            {"verdict": "FAIL", "name": "3a. no neighbour"},
                        ],
                    },
                    {
                        "id": "host-delivery",
                        "status": "fail",
                        "counts": {"pass": 2, "fail": 2, "skip": 0, "note": 0},
                        "cases": [
                            {"verdict": "PASS", "name": "1a. own"},
                            {"verdict": "FAIL", "name": "1b. bcast"},
                            {"verdict": "FAIL", "name": "1c. ptp"},
                            {"verdict": "PASS", "name": "1e. new"},
                        ],
                    },
                    {
                        "id": "tc-flower",
                        "status": "fail",
                        "counts": {"pass": 2, "fail": 2, "skip": 0, "note": 0},
                        "cases": [
                            {"verdict": "PASS", "name": "A1. drop"},
                            {"verdict": "PASS", "name": "A4. lastused"},
                            {"verdict": "FAIL", "name": "K. f1"},
                            {"verdict": "FAIL", "name": "K. f2"},
                        ],
                    },
                    {
                        "id": "l3-table-full",
                        "status": "fail",
                        "counts": {"pass": 0, "fail": 1, "skip": 0, "note": 0},
                        "cases": [{"verdict": "FAIL", "name": "1. control"}],
                    },
                    {
                        "id": "conduit-frames",
                        "status": "fail",
                        "counts": {"pass": 2, "fail": 1, "skip": 0, "note": 0},
                    },
                ],
            },
        )

        # Verify /api/matrix attaches exact cd
        m = client.get("/api/matrix").json()
        r2_rep = next(r for r in m["reports"] if r["target_key"] == f"main:{sha2[:12]}")
        assert r2_rep["tests"]["l3-bridge-vid"]["cd"] == {"c": 2, "r": 0, "i": 0, "nf": 1, "np": 0, "b": r1_id}
        assert r2_rep["tests"]["host-delivery"]["cd"] == {"c": 3, "r": 1, "i": 0, "nf": 0, "np": 1, "b": r1_id}
        assert r2_rep["tests"]["tc-flower"]["cd"] == {"c": 2, "r": 0, "i": 1, "nf": 2, "np": 0, "b": r1_id}
        assert "cd" not in r2_rep["tests"]["l3-table-full"]
        assert "cd" not in r2_rep["tests"]["conduit-frames"]

        # Verify /api/overview attaches exact cd
        ov = client.get("/api/overview").json()
        ov_dev = ov["latest_main"]["horaco-sw"]
        assert ov_dev["l3-bridge-vid"]["cd"] == {"c": 2, "r": 0, "i": 0, "nf": 1, "np": 0, "b": r1_id}
        assert ov_dev["host-delivery"]["cd"] == {"c": 3, "r": 1, "i": 0, "nf": 0, "np": 1, "b": r1_id}
        assert ov_dev["tc-flower"]["cd"] == {"c": 2, "r": 0, "i": 1, "nf": 2, "np": 0, "b": r1_id}

        # Verify /api/tests/{id}/history attaches exact cd
        hist = client.get("/api/tests/l3-bridge-vid/history").json()
        e2 = next(e for e in hist["entries"] if e["target_key"] == f"main:{sha2[:12]}")
        assert e2["results"]["horaco-sw"]["cd"] == {"c": 2, "r": 0, "i": 0, "nf": 1, "np": 0, "b": r1_id}

    # Simulate legacy DB without report_test_cases rows and verify create_app() backfills from JSON files
    with get_conn(settings.db_path) as conn:
        conn.execute("DELETE FROM report_test_cases")
        assert conn.execute("SELECT COUNT(*) FROM report_test_cases").fetchone()[0] == 0

    app2 = create_app(settings)
    with get_conn(settings.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM report_test_cases").fetchone()[0] > 0
    with TestClient(app2) as client2:
        m2 = client2.get("/api/matrix").json()
        r2_rep = next(r for r in m2["reports"] if r["target_key"] == f"main:{sha2[:12]}")
        assert r2_rep["tests"]["l3-bridge-vid"]["cd"] == {"c": 2, "r": 0, "i": 0, "nf": 1, "np": 0, "b": r1_id}


def test_js_compute_delta_semantics():
    engine_path = Path(__file__).resolve().parent.parent / "static" / "js" / "matrix_engine.js"
    script = f"""
import assert from "node:assert/strict";
import {{ computeDelta }} from {json.dumps(engine_path.as_uri())};

// No baseline or skip/abort baseline -> never a regression
assert.equal(computeDelta({{s: "fail", p: 0, f: 1}}, null), "none");
assert.equal(computeDelta({{s: "fail", p: 14, f: 1}}, {{s: "skip", p: 0, f: 0}}), "none");
assert.equal(computeDelta({{s: "fail", p: 2, f: 1}}, {{s: "abort", p: 0, f: 0}}), "none");
assert.equal(computeDelta({{s: "skip", p: 0, f: 0}}, {{s: "ok", p: 10, f: 0}}), "none");

// ok -> ok with new passing cases is neither fix nor regression
assert.equal(computeDelta({{s: "ok", p: 17, f: 0}}, {{s: "ok", p: 10, f: 0}}), "none");

// fail/abort -> ok is fixed
assert.equal(computeDelta({{s: "ok", p: 8, f: 0}}, {{s: "fail", p: 2, f: 6}}), "halo-pass");
assert.equal(computeDelta({{s: "ok", p: 8, f: 0}}, {{s: "abort", p: 0, f: 0}}), "halo-pass");

// Case-level diff: new failing cases added without regressing existing cases -> "none"
assert.equal(
  computeDelta(
    {{s: "fail", p: 8, f: 1, cd: {{c: 8, r: 0, i: 0, nf: 1, np: 0, b: "r1"}}}},
    {{s: "ok", p: 8, f: 0, report_id: "r1"}}
  ),
  "none"
);
assert.equal(
  computeDelta(
    {{s: "fail", p: 9, f: 3, cd: {{c: 7, r: 0, i: 0, nf: 3, np: 2, b: "r1"}}}},
    {{s: "ok", p: 7, f: 0, report_id: "r1"}}
  ),
  "none"
);
assert.equal(
  computeDelta(
    {{s: "fail", p: 8, f: 10, cd: {{c: 15, r: 0, i: 0, nf: 1, np: 2, b: "r1"}}}},
    {{s: "fail", p: 6, f: 9, report_id: "r1"}}
  ),
  "none"
);

// Case-level diff: masked regression (total pass unchanged) -> "halo-fail"
assert.equal(
  computeDelta(
    {{s: "fail", p: 16, f: 24, cd: {{c: 38, r: 2, i: 0, nf: 0, np: 2, b: "r1"}}}},
    {{s: "fail", p: 16, f: 22, report_id: "r1"}}
  ),
  "halo-fail"
);

// Case-level diff: fixed case + newly added failing case -> "halo-pass"
assert.equal(
  computeDelta(
    {{s: "fail", p: 66, f: 17, cd: {{c: 70, r: 0, i: 1, nf: 2, np: 11, b: "r1"}}}},
    {{s: "fail", p: 54, f: 16, report_id: "r1"}}
  ),
  "halo-pass"
);

// Case-level diff: pure new passing case added while still failing -> "halo-pass"
assert.equal(
  computeDelta(
    {{s: "fail", p: 5, f: 6, cd: {{c: 10, r: 0, i: 0, nf: 0, np: 1, b: "r1"}}}},
    {{s: "fail", p: 4, f: 6, report_id: "r1"}}
  ),
  "halo-pass"
);

// New kernel warnings while failing -> still "halo-fail"
assert.equal(
  computeDelta(
    {{s: "fail", p: 2, f: 3, kw: 8, cd: {{c: 5, r: 0, i: 0, nf: 0, np: 0, b: "r1"}}}},
    {{s: "fail", p: 2, f: 3, kw: 0, report_id: "r1"}}
  ),
  "halo-fail"
);

// Legacy summary-only fallback (no cd): adding new failing cases without losing passes -> "none"
assert.equal(computeDelta({{s: "fail", p: 8, f: 1}}, {{s: "ok", p: 8, f: 0}}), "none");
assert.equal(computeDelta({{s: "fail", p: 7, f: 1}}, {{s: "ok", p: 8, f: 0}}), "halo-fail");
assert.equal(computeDelta({{s: "fail", p: 4, f: 8}}, {{s: "fail", p: 4, f: 7}}), "none");
assert.equal(computeDelta({{s: "fail", p: 16, f: 7}}, {{s: "fail", p: 17, f: 6}}), "halo-fail");
assert.equal(computeDelta({{s: "fail", p: 0, f: 0}}, {{s: "ok", p: 0, f: 0}}), "halo-fail");
"""
    proc = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
