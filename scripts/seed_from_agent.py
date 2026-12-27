#!/usr/bin/env python3
"""Seed openwrt-realtek-testmatrix with real baseline and PR runs from openwrt-realtek-agent.

Idempotent: uses deterministic report IDs so re-running updates existing seeded reports
without creating duplicates.
"""

from __future__ import annotations

import importlib.util
import sys
from argparse import Namespace
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Settings
from app.db import init_db
from app.git_sync import GitMirror
from app.models import ReportSubmission
from app.storage import ingest_report

AGENT_DIR = Path("/workspace/openwrt-realtek-agent")
BASELINE_TAR = Path("/workspace/baseline-rtl9302-logs.tar.gz")


def _load_collector_module():
    path = AGENT_DIR / "scripts" / "collect-report.py"
    spec = importlib.util.spec_from_file_location("collect_report", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _mk_test(tid: str, status: str, p: int, f: int = 0, s: int = 0, raw: str = "") -> dict[str, Any]:
    return {
        "id": tid,
        "status": status,
        "raw_result": raw or (status if status == "ok" else status.upper()),
        "counts": {"pass": p, "fail": f, "skip": s, "note": 0},
        "flags": {"kernel": 0, "left": 0, "timed_out": False},
        "cases": [],
    }


def _seed_md_run(
    settings: Settings,
    git_mirror: GitMirror,
    *,
    report_id: str,
    device: dict[str, str],
    base_commit: str,
    cherry_picks: list[dict[str, Any]],
    submitter: str,
    finished_at: str,
    green: dict[str, int],
    red: dict[str, tuple[int, int]],
    skipped: list[str],
    aborted: list[str] | None = None,
    is_partial: bool = False,
) -> None:
    tests: list[dict[str, Any]] = []
    for tid, p in green.items():
        tests.append(_mk_test(tid, "ok", p, 0, 0, "ok"))
    for tid, (p, total) in red.items():
        tests.append(_mk_test(tid, "fail", p, max(1, total - p), 0, "FAIL"))
    for tid in skipped:
        tests.append(_mk_test(tid, "skip", 0, 0, 1, "SKIP"))
    for tid in aborted or []:
        tests.append(_mk_test(tid, "abort", 0, 0, 0, "ABORT"))

    payload = {
        "schema_version": 1,
        "device": device,
        "target": {
            "base_commit": base_commit,
            "cherry_picks": cherry_picks,
        },
        "run": {
            "suite_version": "seeded-results",
            "finished_at": finished_at,
            "loops": 3,
            "is_partial": is_partial,
        },
        "tests": tests,
    }
    sub = ReportSubmission.model_validate(payload)
    res = ingest_report(
        settings,
        git_mirror,
        sub,
        user_id=None,
        submitter_login=submitter,
        submitted_at=finished_at,
        report_id=report_id,
    )
    print(f"Seeded {report_id}: {res['device_slug']} @ {res['target_key']} ({len(tests)} tests)")


def main() -> int:
    settings = Settings()
    init_db(settings.db_path)
    git_mirror = GitMirror(settings)
    if git_mirror.ensure_repo():
        n = git_mirror.index_main_commits(limit=3000)
        print(f"Indexed {n} OpenWrt main commits in {settings.openwrt_mirror_dir}")

    # 1. Full raw log baseline for Horaco ZX-SW82TS-L2P (RTL9302D) from baseline-rtl9302-logs.tar.gz
    if BASELINE_TAR.is_file() and (AGENT_DIR / "scripts" / "collect-report.py").is_file():
        collector = _load_collector_module()
        ns = Namespace(
            ssh=None,
            from_dir=None,
            from_tar=str(BASELINE_TAR),
            remote_dir="/tmp/realtek-tests",
            openwrt_dir=None,
            upstream_ref=None,
            base_commit="dad8b7a101",
            pr=[],
            no_patches=True,
            device_slug="horaco-zx-sw82ts-l2p",
            device_name="Horaco ZX-SW82TS-L2P",
            board_name="horaco,zx-sw82ts-l2p",
            soc_family="RTL930x",
            soc_model="RTL9302D",
            kernel="6.18.68",
            loops=3,
            output=None,
            submit="",
            token="",
        )
        rep_dict = collector.build_report(ns)
        rep_dict["run"]["suite_version"] = "821b63b"
        rep_dict["run"]["openwrt_revision"] = "r39687-dad8b7a101"
        rep_dict["run"]["finished_at"] = "2026-12-22T22:44:00Z"
        sub = ReportSubmission.model_validate(rep_dict)
        res = ingest_report(
            settings,
            git_mirror,
            sub,
            user_id=None,
            submitter_login="mensi",
            submitted_at="2026-12-22T22:44:00Z",
            report_id="seed-rtl9302d-dad8b7a101",
        )
        print(f"Seeded full tarball baseline: {res['report_id']} ({len(sub.tests)} tests with logs)")

    # 2. RTL838x: D-Link DGS-1210-10P (RTL8380M) on 1052fed55 (from tests/results/rtl838x.md)
    dgs_dev = {
        "slug": "d-link-dgs-1210-10p",
        "board_name": "d-link,dgs-1210-10p",
        "display_name": "D-Link DGS-1210-10P",
        "soc_family": "RTL838x",
        "soc_model": "RTL8380M",
    }
    _seed_md_run(
        settings,
        git_mirror,
        report_id="seed-rtl8380m-1052fed55",
        device=dgs_dev,
        base_commit="1052fed55",
        cherry_picks=[],
        submitter="ehb",
        finished_at="2026-12-23T17:12:00Z",
        green={
            "bridge-basics": 18, "bridge-jumbo": 6, "bridge-leave-vlan-crash": 1, "bridge-qinq": 10,
            "bridge-unaware-isolation": 4, "bridge-vlan-leave": 6, "bridge-wire-rate": 5, "conduit-frames": 4,
            "conduit-stats": 2, "eth-tx-reclaim": 3, "fdb-cross-db-vlan": 6, "l2-bucket": 9,
            "l3-bridge-port-vlan": 7, "l3-bridge-vid": 8, "l3-forwarding-off": 10, "l3-gateway-gone": 4,
            "l3-gateway-move": 2, "l3-hw-contract": 7, "l3-ipv4-host-route": 8, "l3-ipv6-host-route": 10,
            "l3-ipv6-src-route": 3, "l3-isolation": 4, "l3-vlan-separation": 13, "lag-hw": 16,
            "lag-multicast": 14, "nexthop-conflicts": 9, "port-congestion": 3, "port-separation": 10,
            "tc-actions": 1, "tc-lastused": 3, "tc-rate": 4,
        },
        red={
            "bridge-ageing": (1, 3), "bridge-ageing-range": (2, 4), "bridge-fdb-flush": (1, 3),
            "bridge-foreign-port": (6, 15), "bridge-multicast": (10, 11), "bridge-port-vlan-upper": (15, 26),
            "bridge-vrrp": (4, 10), "fdb-dump": (1, 8), "host-delivery": (24, 40), "l3-gateway-idle": (4, 6),
            "l3-gateway-late": (5, 7), "l3-ipv4-via-ipv6": (2, 5), "l3-lag": (5, 16), "l3-mtu": (14, 23),
            "l3-standalone-vlan-routing": (2, 3), "l3-vrf": (4, 12), "lag-static-fdb": (4, 14),
            "nft-order": (6, 7), "port-pause": (3, 6), "tc-flower": (65, 71), "tc-flower-lag": (3, 7),
            "tc-flower-many": (9, 11), "tc-mirror": (11, 14), "tc-offload-off": (5, 7), "tc-redirect": (16, 31),
            "tc-shared-block": (3, 6), "tc-vs-l3": (10, 12), "two-bridges": (4, 11),
        },
        skipped=[
            "bridge-hairpin", "l3-flowtable", "l3-write-failure", "ptp-hwtstamp",
            "qos-ets-qtbf", "qos-prio", "qos-red", "tc-sample",
        ],
    )

    # 3. RTL839x: Edgecore ECS4100-28P (RTL8393) on b1a5dd519
    ecs_dev = {
        "slug": "edgecore-ecs4100-28p",
        "board_name": "edgecore,ecs4100-28p",
        "display_name": "Edgecore ECS4100-28P",
        "soc_family": "RTL839x",
        "soc_model": "RTL8393",
    }
    _seed_md_run(
        settings,
        git_mirror,
        report_id="seed-rtl8393-b1a5dd519",
        device=ecs_dev,
        base_commit="b1a5dd519",
        cherry_picks=[],
        submitter="plappermaul",
        finished_at="2026-12-25T17:45:00Z",
        green={
            "bridge-basics": 18, "bridge-jumbo": 6, "bridge-leave-vlan-crash": 1, "bridge-qinq": 17,
            "bridge-unaware-isolation": 4, "bridge-vlan-leave": 6, "bridge-wire-rate": 3, "conduit-frames": 4,
            "conduit-stats": 2, "eth-tx-reclaim": 3, "fdb-cross-db-vlan": 6, "fdb-dump": 8,
            "l2-bucket": 9, "l3-bridge-vid": 8, "l3-forwarding-off": 10, "l3-gateway-gone": 4,
            "l3-gateway-move": 2, "l3-hw-contract": 7, "l3-ipv4-host-route": 8, "l3-ipv6-host-route": 10,
            "l3-ipv6-src-route": 3, "l3-isolation": 4, "l3-vlan-many": 7, "l3-vlan-separation": 13,
            "lag-hw": 16, "lag-multicast": 14, "nexthop-conflicts": 9, "nft-order": 1,
            "port-separation": 10, "port-speeds": 15, "tc-actions": 1, "tc-lastused": 3, "tc-rate": 2,
        },
        red={
            "port-congestion": (2, 3), "l3-bridge-port-vlan": (5, 7), "tc-flower-many": (7, 10),
            "bridge-ageing": (1, 3), "bridge-ageing-range": (2, 4), "bridge-bad-source": (2, 8),
            "bridge-fdb-flush": (1, 3), "bridge-foreign-port": (6, 15), "bridge-multicast": (10, 11),
            "bridge-port-vlan-upper": (15, 26), "bridge-vrrp": (4, 10), "host-delivery": (24, 40),
            "l3-gateway-idle": (4, 6), "l3-gateway-late": (5, 7), "l3-ipv4-via-ipv6": (2, 5),
            "l3-lag": (5, 16), "l3-mtu": (14, 23), "l3-standalone-vlan-routing": (2, 3),
            "l3-vrf": (4, 12), "lag-static-fdb": (4, 14), "rx-checksum": (0, 5),
            "tc-flower": (65, 71), "tc-flower-lag": (3, 7), "tc-mirror": (11, 14),
            "tc-offload-off": (5, 7), "tc-redirect": (16, 31), "tc-shared-block": (3, 6),
            "tc-vs-l3": (10, 12), "two-bridges": (4, 11),
        },
        skipped=[
            "bridge-hairpin", "cpu-forward-rate", "l3-flowtable", "l3-write-failure",
            "port-pause", "ptp-hwtstamp", "qos-ets-qtbf", "qos-prio", "qos-red", "tc-sample",
        ],
    )

    # 4. RTL930x: Linksys LGS328C (RTL9301) on 8cf07bd66
    lgs328_dev = {
        "slug": "linksys-lgs328c",
        "board_name": "linksys,lgs328c",
        "display_name": "Linksys LGS328C",
        "soc_family": "RTL930x",
        "soc_model": "RTL9301",
    }
    _seed_md_run(
        settings,
        git_mirror,
        report_id="seed-rtl9301-8cf07bd66",
        device=lgs328_dev,
        base_commit="8cf07bd66",
        cherry_picks=[],
        submitter="plappermaul",
        finished_at="2026-12-22T14:26:00Z",
        green={
            "bridge-jumbo": 6, "bridge-leave-vlan-crash": 1, "bridge-qinq": 10, "bridge-unaware-isolation": 4,
            "eth-tx-reclaim": 3, "fdb-cross-db-vlan": 6, "l2-bucket": 9, "l3-bridge-vid": 8,
            "l3-forwarding-off": 10, "l3-gateway-gone": 4, "l3-gateway-move": 2, "l3-hw-contract": 7,
            "l3-ipv6-src-route": 3, "nexthop-conflicts": 9, "port-separation": 10, "tc-rate": 3,
        },
        red={
            "bridge-multicast": (10, 11), "bridge-vrrp": (4, 10), "host-delivery": (16, 38),
            "l3-ipv6-host-route": (8, 10), "l3-isolation": (3, 4), "l3-mtu": (11, 19),
            "l3-standalone-vlan-routing": (1, 2), "l3-vlan-separation": (7, 13), "lag-hw": (14, 15),
            "lag-multicast": (10, 14), "qos-ets-qtbf": (10, 12), "tc-flower": (43, 47),
            "tc-vs-l3": (9, 11), "two-bridges": (4, 6),
        },
        skipped=["l3-write-failure"],
        aborted=["bridge-basics", "port-congestion"],
    )

    # 5. RTL931x: Linksys LGS352C (RTL9311) on 792357f2e
    lgs352_dev = {
        "slug": "linksys-lgs352c",
        "board_name": "linksys,lgs352c",
        "display_name": "Linksys LGS352C",
        "soc_family": "RTL931x",
        "soc_model": "RTL9311",
    }
    _seed_md_run(
        settings,
        git_mirror,
        report_id="seed-rtl9311-792357f2e",
        device=lgs352_dev,
        base_commit="792357f2e",
        cherry_picks=[],
        submitter="plappermaul",
        finished_at="2026-12-24T10:34:00Z",
        green={
            "bridge-basics": 18, "bridge-leave-vlan-crash": 1, "bridge-qinq": 17, "bridge-unaware-isolation": 4,
            "bridge-vlan-leave": 6, "bridge-wire-rate": 3, "conduit-frames": 4, "conduit-stats": 2,
            "eth-tx-reclaim": 3, "fdb-cross-db-vlan": 6, "fdb-dump": 7, "l3-ipv4-via-ipv6": 6,
            "l3-ipv6-src-route": 3, "port-separation": 10, "qos-ets-qtbf": 12, "qos-prio": 3,
            "tc-actions": 1, "tc-rate": 3,
        },
        red={
            "bridge-ageing": (1, 3), "bridge-fdb-flush": (1, 3), "bridge-foreign-port": (6, 15),
            "bridge-jumbo": (5, 6), "bridge-multicast": (9, 11), "bridge-port-vlan-upper": (11, 24),
            "bridge-vrrp": (4, 10), "host-delivery": (22, 38), "l2-bucket": (8, 9),
            "l3-bridge-port-vlan": (5, 7), "lag-hw": (14, 16), "lag-static-fdb": (4, 14),
            "port-congestion": (2, 3), "tc-mirror": (5, 14), "two-bridges": (4, 11),
        },
        skipped=[
            "bridge-ageing-range", "bridge-hairpin", "cpu-forward-rate", "l3-bridge-vid",
            "l3-flowtable", "l3-forwarding-off", "l3-gateway-gone", "l3-gateway-idle",
            "l3-gateway-late", "l3-gateway-move", "l3-hw-contract", "l3-ipv4-host-route",
            "l3-ipv6-host-route", "l3-isolation", "l3-lag", "l3-mtu", "l3-standalone-vlan-routing",
            "l3-vlan-many", "l3-vlan-separation", "l3-vrf", "l3-write-failure", "lag-multicast",
            "nexthop-conflicts", "nft-order", "port-pause", "ptp-hwtstamp", "qos-red",
            "tc-flower", "tc-flower-lag", "tc-flower-many", "tc-lastused", "tc-offload-off",
            "tc-redirect", "tc-sample", "tc-shared-block", "tc-vs-l3",
        ],
    )

    # 6. Recent main commit 1e7005674e partial verification on Horaco ZX-SW82TS-L2P (l3-vrf + l3-gateway-idle fixed on main)
    horaco_dev = {
        "slug": "horaco-zx-sw82ts-l2p",
        "board_name": "horaco,zx-sw82ts-l2p",
        "display_name": "Horaco ZX-SW82TS-L2P",
        "soc_family": "RTL930x",
        "soc_model": "RTL9302D",
    }
    _seed_md_run(
        settings,
        git_mirror,
        report_id="seed-rtl9302d-1e7005674e-main",
        device=horaco_dev,
        base_commit="1e7005674e",
        cherry_picks=[],
        submitter="mensi",
        finished_at="2026-12-27T08:30:00Z",
        green={
            "l3-vrf": 12,
            "l3-gateway-idle": 6,
            "bridge-vlan-leave": 6,
            "conduit-frames": 4,
            "fdb-dump": 8,
            "l3-standalone-vlan-routing": 2,
            "l3-isolation": 4,
        },
        red={
            "tc-mirror": (11, 13),
        },
        skipped=[],
        is_partial=True,
    )

    # 7. Cherry-pick PR runs on Horaco ZX-SW82TS-L2P demonstrating blue branches & green halos!
    _seed_md_run(
        settings,
        git_mirror,
        report_id="seed-rtl9302d-pr27968",
        device=horaco_dev,
        base_commit="1e7005674e",
        cherry_picks=[
            {
                "patch_id": "pr-27968",
                "subject": "realtek: dsa: l3: offload direct IPv4 host routes on RTL930x",
                "author_name": "mensi",
                "pr_number": 27968,
                "note": "Fixes l3-ipv4-host-route 2/8 -> 8/8 on RTL9302D",
            }
        ],
        submitter="mensi",
        finished_at="2026-12-27T09:40:00Z",
        green={"l3-ipv4-host-route": 8},
        red={},
        skipped=[],
        is_partial=True,
    )

    _seed_md_run(
        settings,
        git_mirror,
        report_id="seed-rtl9302d-pr27969",
        device=horaco_dev,
        base_commit="1e7005674e",
        cherry_picks=[
            {
                "patch_id": "pr-27969",
                "subject": "realtek: rtl93xx: include CPU port in RMA flood portmask",
                "author_name": "mensi",
                "pr_number": 27969,
                "note": "PTP now reaches CPU on bridge ports (host-delivery 16/38 -> 22/38)",
            }
        ],
        submitter="mensi",
        finished_at="2026-12-27T10:05:00Z",
        green={},
        red={"host-delivery": (22, 38)},
        skipped=[],
        is_partial=True,
    )

    # Multi-commit cherry-pick stack (like ui_prototype.png's 2 blue commits off a base!)
    _seed_md_run(
        settings,
        git_mirror,
        report_id="seed-rtl9302d-am-qos-stack",
        device=horaco_dev,
        base_commit="b1a5dd519",
        cherry_picks=[
            {
                "patch_id": "pr-27787",
                "subject": "realtek: rtl930x: fix 10G-QXGMII alignment marker period",
                "author_name": "BryanZero",
                "pr_number": 27787,
            },
            {
                "patch_id": "rtl930x-qos-drop-thr-wip",
                "subject": "realtek: rtl930x: configure QoS egress queue drop thresholds",
                "author_name": "mensi",
                "note": "Fixes port-congestion 1/3 -> 3/3 alongside #27787",
            },
        ],
        submitter="mensi",
        finished_at="2026-12-25T20:20:00Z",
        green={
            "port-speeds": 15,
            "port-congestion": 3,
            "qos-prio": 5,
            "qos-red": 8,
        },
        red={},
        skipped=[],
        is_partial=True,
    )

    # Cross-family verification on the same #27818 cherry-pick on RTL838x and RTL930x
    cp_27818 = [
        {
            "patch_id": "pr-27818",
            "subject": "realtek: dsa: flood unknown unicast to CPU for foreign bridge ports",
            "author_name": "ehb",
            "pr_number": 27818,
        }
    ]
    _seed_md_run(
        settings,
        git_mirror,
        report_id="seed-rtl8380m-pr27818",
        device=dgs_dev,
        base_commit="1052fed55",
        cherry_picks=cp_27818,
        submitter="ehb",
        finished_at="2026-12-24T12:00:00Z",
        green={"bridge-foreign-port": 15},
        red={},
        skipped=[],
        is_partial=True,
    )
    _seed_md_run(
        settings,
        git_mirror,
        report_id="seed-rtl9302d-pr27818",
        device=horaco_dev,
        base_commit="1052fed55",
        cherry_picks=cp_27818,
        submitter="mensi",
        finished_at="2026-12-25T11:30:00Z",
        green={"bridge-foreign-port": 15},
        red={},
        skipped=[],
        is_partial=True,
    )

    merged = git_mirror.detect_merged_cherry_picks()
    print(f"Merged cherry-pick detection matched: {merged}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
