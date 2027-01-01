from __future__ import annotations

import io
import tarfile
from pathlib import Path

from fastapi.testclient import TestClient

from app.archive_parser import parse_log_archive
from app.config import Settings
from app.main import create_app

BASELINE_TAR = Path("/workspace/baseline-rtl9302-logs.tar.gz")


def _make_tar_gz(files: dict[str, bytes], prefix: str = "realtek-tests/") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(f"{prefix}{name}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _create_bearer_token(client: TestClient) -> dict[str, str]:
    csrf = {"X-Requested-With": "rtm"}
    assert client.post("/api/auth/bootstrap", json={"token": "super-secret-bootstrap-token"}, headers=csrf).status_code == 200
    tok = client.post("/api/tokens", json={"name": "curl-uploader"}, headers=csrf).json()["token"]
    return {"Authorization": f"Bearer {tok}"}


def test_parse_and_upload_baseline_tarball(tmp_path: Path):
    raw = BASELINE_TAR.read_bytes()
    sub, warnings = parse_log_archive(
        raw,
        base_commit="dad8b7a101",
        device_name="Horaco ZX-SW82TS-L2P",
        board_name="horaco,zx-sw82ts-l2p",
        soc_family="RTL930x",
        soc_model="RTL9302D",
    )
    assert warnings
    assert sub.device.board_name == "horaco,zx-sw82ts-l2p"
    assert len(sub.tests) == 68
    by_id = {t.id: t for t in sub.tests}
    assert by_id["l3-vlan-separation"].status == "fail"
    assert by_id["l3-vlan-separation"].counts.pass_count == 7
    assert by_id["l3-vlan-separation"].counts.fail_count == 6
    assert by_id["l3-vlan-separation"].log_txt is not None
    assert by_id["bridge-basics"].status == "ok"
    assert by_id["bridge-basics"].counts.pass_count == 18

    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_reference_repo=None,
        bootstrap_admin_token="super-secret-bootstrap-token",
        git_sync_interval_s=0,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        bearer = _create_bearer_token(client)
        resp = client.post(
            "/api/reports/upload?base_commit=dad8b7a101&device_name=Horaco+ZX-SW82TS-L2P&board_name=horaco,zx-sw82ts-l2p&soc_family=RTL930x&soc_model=RTL9302D",
            content=raw,
            headers={**bearer, "Content-Type": "application/gzip"},
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["device_slug"] == "horaco-zx-sw82ts-l2p"
        assert data["tests_parsed"] == 68
        assert data["target_key"] == "main:dad8b7a101"


def test_upload_modern_archive_with_info_results_and_aborts(tmp_path: Path):
    archive = _make_tar_gz(
        {
            "info": (
                "TESTS='9dac21a (sum 174ba1ba)'\n"
                "PORTS='lan3 lan4 lan5 lan6 lan7 lan8'\n"
                "FREE='lan7'\n"
                "ONLY='rx-checksum port-speeds bridge-ageing bridge-hairpin'\n"
                "KERNEL='6.18.71'\n"
                "START='1970-01-01T07:51:26Z'\n"
                "BOARD='horaco,zx-sw82ts-l2p'\n"
                "MODEL='Horaco ZX-SW82TS-L2P / S1300WP-8GT-2S+'\n"
                "SOC='Realtek RTL9302D rev B (6487)'\n"
                "DISTRIB_REVISION='r39957-815255e6c1'\n"
                "DISTRIB_TARGET='realtek/rtl930x'\n"
            ).encode("utf-8"),
            "DONE": b"rc=1 1970-01-01 07:57:48 up 28668.40 s\n",
            "total": b"5\n",
            "results": (
                "rx-checksum 1a0b3e19 3561c0df rx-checksum                      1     1     0     0       ?     0     9  FAIL\n"
                "bridge-hairpin 15c734aa 3561c0df bridge-hairpin                   0     0     1     0       0     0    10  SKIP (1. no VLANs)\n"
                "bridge-ageing 093b1b9a 3561c0df bridge-ageing                    -     -     -     -       -     -     -  ABORT (no link on lan3)\n"
            ).encode("utf-8"),
            "rx-checksum.txt": (
                "PASS: 1. UDP              wrong checksum: 0 of 20 taken, 20 noticed\n"
                "FAIL: 2. TCP              wrong checksum: 20 of 20 taken, 0 noticed\n"
                "      - expected 20 checksum errors\n"
            ).encode("utf-8"),
            "rx-checksum.dmesg": b"[1.0] clean\n[2.0] WARNING: bad state\n",
            "rx-checksum.left": b"> netns leftover_ns\n",
            "bridge-hairpin.txt": b"SKIP: 1. no VLANs: unsupported\n",
            # Mid-run ABORT not listed in results must still be preserved with log_txt
            "port-speeds.txt": b"ABORT: no link on lan3\n",
        }
    )

    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_reference_repo=None,
        bootstrap_admin_token="super-secret-bootstrap-token",
        git_sync_interval_s=0,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        bearer = _create_bearer_token(client)
        resp = client.post(
            "/api/reports/upload?pr=28068&note=local-patch",
            content=archive,
            headers={**bearer, "Content-Type": "application/gzip"},
        )
        assert resp.status_code == 201, resp.text
        res = resp.json()
        assert res["tests_parsed"] == 4
        assert res["base_sha"] == "815255e6c1"
        assert res["cherry_pick_ids"] == ["pr-28068"]
        assert res["target_key"].startswith("stack:815255e6c1:")
        assert any("START timestamp" in w for w in res["warnings"])

        detail = client.get(f"/api/reports/{res['report_id']}").json()
        assert detail["device"]["display_name"] == "Horaco ZX-SW82TS-L2P / S1300WP-8GT-2S+"
        assert detail["device"]["soc_family"] == "RTL930x"
        assert detail["device"]["soc_model"] == "RTL9302D"
        assert detail["run"]["suite_version"] == "9dac21a"
        assert detail["run"]["scripts_md5"] == "174ba1ba"
        assert detail["run"]["loops"] == 3
        assert detail["run"]["is_partial"] is True
        assert detail["run"]["selected_tests"] == "rx-checksum port-speeds bridge-ageing bridge-hairpin"
        assert detail["run"]["started_at"] == ""
        assert detail["run"]["finished_at"].startswith("20")
        assert detail["target"]["cherry_picks"][0]["pr_number"] == 28068
        assert detail["target"]["cherry_picks"][0]["note"] == "local-patch"

        by_id = {t["id"]: t for t in detail["tests"]}
        assert by_id["rx-checksum"]["flags"]["kernel"] is None
        assert by_id["rx-checksum"]["cases"][1]["checks"] == ["expected 20 checksum errors"]
        assert by_id["rx-checksum"]["kernel_warnings"] == ["[2.0] WARNING: bad state"]
        assert by_id["rx-checksum"]["leftover_diff"] == ["> netns leftover_ns"]
        assert by_id["bridge-hairpin"]["status"] == "skip"
        assert by_id["bridge-ageing"]["status"] == "abort"
        assert by_id["port-speeds"]["status"] == "abort"
        assert "ABORT: no link on lan3" in by_id["port-speeds"]["log_txt"]


def test_upload_modal_assets_served(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        openwrt_reference_repo=None,
        git_sync_interval_s=0,
    )
    app = create_app(settings)
    v = app.state.asset_version
    with TestClient(app) as client:
        idx = client.get("/")
        assert idx.status_code == 200
        assert 'id="uploadBtn"' in idx.text
        assert 'id="uploadModal"' in idx.text
        js = client.get(f"/static/v/{v}/js/upload_modal.js")
        assert js.status_code == 200
        assert "/api/reports/upload" in js.text
