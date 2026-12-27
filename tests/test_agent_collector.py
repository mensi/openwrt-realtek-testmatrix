from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

AGENT_DIR = Path("/workspace/openwrt-realtek-agent")
BASELINE_TAR = Path("/workspace/baseline-rtl9302-logs.tar.gz")


def test_collect_report_from_baseline_tarball(tmp_path: Path):
    out_json = tmp_path / "rtl9302-report.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(AGENT_DIR / "scripts" / "collect-report.py"),
            "--from-tar",
            str(BASELINE_TAR),
            "--base-commit",
            "dad8b7a101",
            "--device-name",
            "Horaco ZX-SW82TS-L2P",
            "--board-name",
            "horaco,zx-sw82ts-l2p",
            "--soc-family",
            "RTL930x",
            "--soc-model",
            "RTL9302D",
            "-o",
            str(out_json),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert out_json.is_file(), proc.stderr
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["device"]["slug"] == "horaco-zx-sw82ts-l2p"
    assert len(data["tests"]) == 68
    by_id = {t["id"]: t for t in data["tests"]}
    assert by_id["l3-vlan-separation"]["status"] == "fail"
    assert by_id["l3-vlan-separation"]["counts"]["pass"] == 7
    assert by_id["l3-vlan-separation"]["counts"]["fail"] == 6
    assert "log_txt" in by_id["l3-vlan-separation"]
    assert by_id["bridge-basics"]["status"] == "ok"
    assert by_id["bridge-basics"]["counts"]["pass"] == 18


def test_run_all_awk_results_json(tmp_path: Path):
    (tmp_path / "l3-hw-contract.txt").write_text(
        "PASS: 1. ipv4 routing   gw=20/20\n"
        "FAIL: 2. ipv6 ttl       gw=0/20\n"
        "      - ttl exceeded not received\n",
        encoding="utf-8",
    )
    (tmp_path / "l3-hw-contract.dmesg").write_text("[1.0] ok\n[2.0] WARNING: bad state\n", encoding="utf-8")
    (tmp_path / "l3-hw-contract.left").write_text("> netns leftover_ns\n", encoding="utf-8")
    (tmp_path / ".summary.tsv").write_text(
        "l3-hw-contract\t1\t1\t0\t0\t1\t1\t14\t0\tKERNEL, FAIL\n",
        encoding="utf-8",
    )

    run_all = (AGENT_DIR / "tests" / "run-all.sh").read_text(encoding="utf-8")
    fn = run_all[run_all.index("write_json() {") : run_all.index("on_exit() {")]
    harness = f"""
set -u
OUT="{tmp_path}"
STARTED_AT="2026-12-27T12:00:00Z"
SUITE_VER="a0b705b"
SUITE_SUM="12345678"
LOOPS=2
PORTS="lan3 lan4"
FREE=""
ONLY="l3-hw-contract"
KBAD="WARNING:|BUG:"
JSON_WRITTEN=
{fn}
write_json
"""
    subprocess.run(["bash", "-c", harness], check=True)
    res = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert len(res["tests"]) == 1
    t = res["tests"][0]
    assert t["id"] == "l3-hw-contract"
    assert t["status"] == "fail"
    assert t["flags"] == {"kernel": 1, "left": 1, "timed_out": False}
    assert t["cases"][1]["checks"] == ["ttl exceeded not received"]
    assert t["kernel_warnings"] == ["[2.0] WARNING: bad state"]
    assert t["leftover_diff"] == ["> netns leftover_ns"]
