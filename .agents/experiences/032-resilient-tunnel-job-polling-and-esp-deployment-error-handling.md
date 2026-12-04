# Experience 032: Resilient Tunnel Job Polling and ESP Deployment Error Handling

**Date:** 2026-12-04  
**Category:** Networking & UI  
**Status:** Active  

---

## 1. Context & Motivation
During two-node ESP-Direct (`encap=yes`) tunnel creation, the backend deployment job continued and established the tunnel on both servers, while the Web UI modal occasionally froze at `> Probing clean asymmetric ESP-in-UDP ECMP port between Iran and Kharej...` showing `Failed to fetch` and a `Done` button, leaving the user unaware that deployment succeeded.

## 2. Root Cause / Core Dynamics
- **Zero-Retry Frontend Polling:** `pollModalJobProgress` and `pollTunnelActionJob` in `web/js/modules/tunnels.js` aborted immediately on the very first transient `fetch()` error (`TypeError: Failed to fetch`, `TimeoutError`, or `502`/`503`/`504`/`429` gateway responses) without retrying or refreshing the workspace upon closing/Done.
- **Unchecked JSON & Refresh Tracking:** `pollModalJobProgress` and `handleDeployTunnelSubmit` called `res.json()` directly instead of `parseJsonSafe()`, and had no modal `pollToken` or `jobPendingRefresh` tracking.
- **Backend Probe & Verification Error Handling:** In `core/tunnel_manager.py`, `_probe_clean_esp_remote_port` ignored Kharej UDP responder launch failures and used a 6.0s responder deadline (too tight when Iran SSH takes several seconds over SOCKS5), `_format_node_command_error` was absent (hiding ANSI `[ERR]` stdout messages from `esp-tunnel.sh` behind generic `Exit 1` or `stderr` warnings), and `deploy_tunnel_pair_sync` did not guard `test_tunnel_end_to_end` against post-install exceptions or log unhealthy verification warnings.

## 3. Architecture & Solution Implemented
- **Frontend (`web/js/modules/tunnels.js`, `i18n.js`, `modals.css`, `style.css`):**
  - Added `isRetryableJobPollError`, `beginModalJobTracking`, and `closeJobProgressModal` shared DRY helpers.
  - Added bounded progressive-backoff retries in `pollModalJobProgress` (12 retries) and `pollTunnelActionJob` (10 retries) for transient network/`5xx`/`429` errors while failing immediately on `401`/`403`/`404`/`400` or `job.status === "failed"`.
  - Tracked `jobPendingRefresh` so closing/clicking `Done` refreshes `loadTunnelsWorkspace` if a started job had not completed UI sync (`lastTunnelsFetchTs > prevFetchTs`), and surfaced `diagnostics.healthy === false` with `.wiz-job-status.is-warn`.
- **Backend (`core/tunnel_manager.py`):**
  - Added `_format_node_command_error` to strip ANSI escapes and surface `[ERR]` stdout lines cleanly.
  - Updated `_probe_clean_esp_remote_port` to fail fast on Kharej probe launch failure, use a 15.0s responder deadline, and surface `ir_code` error strings.
  - Wrapped post-install `test_tunnel_end_to_end` in `try/except` and logged healthy/warning/incomplete verification outcomes into the job log stream.

## 4. Invariants & Rules for AI Agents
- Never abort async tunnel job polling (`pollModalJobProgress` / `pollTunnelActionJob`) on a single transient network or `5xx`/`429` error; distinguish definitive `4xx`/`failed` job states from transient transport drops.
- Always use `parseJsonSafe(res)` for tunnel modal API responses and keep `jobPendingRefresh` accurate via `lastTunnelsFetchTs` comparison.
- Always surface `[ERR]` stdout lines when formatting node shell failures, and never let post-install verification exceptions mark an already-persisted tunnel pair as `failed`.

## 5. Verification & Testing
- Run `python -m unittest tests/test_tunnels_and_nodes.py` (includes `test_esp_deployment_error_handling_probe_resilience_and_polling_retries`).
- Run `python .agents/scripts/verify-all.py` to verify Python syntax, anti-patterns, ES module imports, all unit tests, and JSON configs.
