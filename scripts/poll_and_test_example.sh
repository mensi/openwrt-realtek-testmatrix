#!/usr/bin/env bash
# Example polling script for automated cross-device testing.
# Checks GET /api/targets/latest?untested_by=<DEVICE_SLUG>, checks out the base
# OpenWrt commit in a clean worktree, applies patches.mbox via git am -3, builds
# & flashes/runs the relevant tests, and submits the structured JSON report back.
set -euo pipefail

MATRIX_URL="${TESTMATRIX_URL:?Set TESTMATRIX_URL, e.g. https://matrix.example}"
TOKEN="${TESTMATRIX_TOKEN:?Set TESTMATRIX_TOKEN (rtm_...)}"
DEVICE_SLUG="${DEVICE_SLUG:?Set DEVICE_SLUG, e.g. linksys-lgs352c}"
OPENWRT_DIR="${OPENWRT_DIR:-/workspace/openwrt}"
AGENT_DIR="${AGENT_DIR:-/workspace/openwrt-realtek-agent}"
SWITCH_SSH="${SWITCH_SSH:-root@192.168.1.1}"
LOOP_PORTS="${LOOP_PORTS:-lan3 lan4 lan5 lan6 lan7 lan8}"

RESP=$(curl -fsSL "${MATRIX_URL%/}/api/targets/latest?untested_by=${DEVICE_SLUG}&limit=1")
TARGET_KEY=$(python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("target") or {}).get("target_key",""))' <<<"$RESP")

if [ -z "$TARGET_KEY" ]; then
    echo "No untested targets for ${DEVICE_SLUG}."
    exit 0
fi

BASE_SHA=$(python3 -c 'import json,sys; d=json.load(sys.stdin)["target"]; print(d["base_commit"]["sha"])' <<<"$RESP")
MBOX_URL=$(python3 -c 'import json,sys; d=json.load(sys.stdin)["target"]; print(d.get("patches_mbox_url") or "")' <<<"$RESP")
ALL_PATCHES=$(python3 -c 'import json,sys; d=json.load(sys.stdin)["target"]; print("1" if d.get("all_patches_available") else "0")' <<<"$RESP")
TESTS_LIST=$(python3 -c 'import json,sys; d=json.load(sys.stdin)["target"]; print(" ".join(d.get("missing_tests_for_device") or d.get("tested_tests") or []))' <<<"$RESP")

echo "Found untested target: ${TARGET_KEY} (base ${BASE_SHA})"
if [ -n "$MBOX_URL" ] && [ "$ALL_PATCHES" != "1" ]; then
    echo "Target has cherry-picks without stored patch diffs; skipping auto-apply."
    exit 0
fi

WORKTREE=$(mktemp -d /tmp/openwrt-autotest-XXXXXX)
cleanup() { git -C "$OPENWRT_DIR" worktree remove --force "$WORKTREE" 2>/dev/null || rm -rf "$WORKTREE"; }
trap cleanup EXIT

git -C "$OPENWRT_DIR" fetch origin main
git -C "$OPENWRT_DIR" worktree add --detach "$WORKTREE" "$BASE_SHA"

if [ -n "$MBOX_URL" ]; then
    echo "Applying cherry-pick stack from ${MATRIX_URL%/}${MBOX_URL}..."
    curl -fsSL "${MATRIX_URL%/}${MBOX_URL}" | git -C "$WORKTREE" am -3
fi

echo "Worktree ready at ${WORKTREE} for tests: ${TESTS_LIST}"
echo "# Insert your device build & flash commands here, then run:"
echo "#   bash ${AGENT_DIR}/tests/push.sh ${SWITCH_SSH} /tmp/tests"
echo "#   ssh ${SWITCH_SSH} 'cd /tmp/tests && bash run-all.sh -p -t \"${TESTS_LIST}\" ${LOOP_PORTS}'"
echo "#   python3 ${AGENT_DIR}/scripts/collect-report.py --ssh ${SWITCH_SSH} --openwrt-dir ${WORKTREE} --submit ${MATRIX_URL} --token \$TESTMATRIX_TOKEN"
