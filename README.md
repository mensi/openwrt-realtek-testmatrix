# OpenWrt Realtek Test Matrix

100% vibe-coded, lightweight web application for tracking `openwrt-realtek-agent` hardware test runs across OpenWrt `main` commits,
cherry-picked patch stacks, SoC families (`RTL838x`, `RTL839x`, `RTL930x`, `RTL931x`), and participating switch models.

## Architecture

- **Backend (`app/`)**: Python (`uv`) + FastAPI + SQLite (`WAL` mode) metadata index + immutable JSON report files (`data/reports/*.json`) + deduplicated patch diffs (`data/patches/<patch_id>.patch`) + a local blobless bare git mirror (`data/openwrt.git`).
- **Frontend (`static/`)**: Zero-build vanilla ES modules + CSS Grid + SVG. All matrix merging (combining multiple/partial `-t` runs per `(target, device)`), per-test `main` ancestor baseline lookup, halo delta classification, and git-tree rendering run directly in the browser.
- **Cherry-pick Identity**: Tested patch stacks are keyed by `(base_sha, ordered git patch-id --stable)` so independent local cherry-picks by different testers land on the exact same matrix row, and automated runners can fetch `/api/targets/{target_key}/patches.mbox` to `git am -3` the exact same stack.

## Quick Start

```bash
cd /workspace/openwrt-realtek-testmatrix
uv sync
uv run python scripts/seed_from_agent.py   # optional: seed existing devices & logs
uv run uvicorn app.main:app --host 0.0.0.0 --port 8080
```

## Configuration (Environment Variables)

| Variable | Default | Purpose |
|---|---|---|
| `DATA_DIR` | `./data` | Directory for SQLite DB, `reports/*.json`, `patches/*.patch`, and `openwrt.git` |
| `OPENWRT_GIT_URL` | `https://github.com/openwrt/openwrt.git` | Upstream OpenWrt git mirror URL |
| `OPENWRT_REFERENCE_REPO` | `/workspace/openwrt` (if present) | Optional local git reference repo for fast initial bare clone |
| `AGENT_TESTS_JSON` | `/workspace/openwrt-realtek-agent/tests/tests.json` | Test catalog (falls back to bundled `app/default_tests.json`) |
| `PUBLIC_BASE_URL` | _(unset)_ | Canonical external origin (e.g. `https://matrix.example`) for OAuth redirects and CSRF checks |
| `TRUST_PROXY_HEADERS` | `false` | Set `true` only behind a trusted reverse proxy that overwrites `X-Forwarded-Proto`/`Host` |
| `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` | _(unset)_ | GitHub OAuth App credentials (requests no scopes — public username/ID only) |
| `ADMIN_GITHUB_USERS` | _(unset)_ | Comma-separated GitHub usernames granted admin rights |
| `ALLOW_ALL_GITHUB_USERS` | `false` | If `false`, new GitHub logins await admin approval before minting tokens |
| `DISABLE_BOOTSTRAP_AUTH` | `false` | Set `true` in production once GitHub OAuth admins are configured |
| `BOOTSTRAP_ADMIN_TOKEN` | auto-generated in `data/bootstrap_admin_token.txt` | Local admin sign-in token (min 16 chars if set via env) |
| `GIT_SYNC_INTERVAL_S` | `300` | Periodic `git fetch` + merged `patch-id` scan interval (`0` disables) |

## Submitting Test Reports

Stream a `run-all.sh` log directory directly from the switch (or upload a `.tar.gz` archive) with `curl` and your Bearer API token — click **Upload Results** in the top bar for a guided form that fills in the command for you:

```bash
export TESTMATRIX_TOKEN="rtm_..."
ssh -- root@<switch> 'tar czf - -C /tmp/realtek-tests .' | \
  curl -fsS -X POST "https://matrix.example/api/reports/upload?pr=27968" \
    -H "Authorization: Bearer $TESTMATRIX_TOKEN" \
    -H "Content-Type: application/gzip" \
    --data-binary @-
```

Optional query parameters on `POST /api/reports/upload`: `pr=<num>` (repeatable), `note=<text>`, `base_commit=<sha>`, `device_slug`, `device_name`, `board_name`, `soc_family`, `soc_model`, `dirty=true`.

## Automated Cross-Device Testing Endpoint

Poll `GET /api/targets/latest` to discover newly tested commits and cherry-pick stacks:

```bash
curl -s "http://127.0.0.1:8080/api/targets/latest?untested_by=linksys-lgs352c&limit=5"
```

Query parameters: `order=activity|commit_date`, `untested_by=<device_slug>`, `include_cherrypicks=true|false`, `min_tests=1`, `limit=1..50`. See `scripts/poll_and_test_example.sh` for a complete worktree + `patches.mbox` polling example.
