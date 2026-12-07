# Experience 038: Go Toolchain Auto-Upgrade and Backhaul Topology Metadata

**Date:** 2026-12-07  
**Category:** Networking & Tunnel Automation  
**Status:** Active  

---

## 1. Context & Motivation
Deploying a Backhaul tunnel (`tunnels/BACKHAUL/backhaul.sh`) from the XForwarder panel failed on Ubuntu 22.04 Kharej nodes with `go: errors parsing go.mod: /opt/xforwarder-tunnels/BACKHAUL/go.mod:4: invalid go version '1.26.0': must match format 1.23`, and subsequently timed out on Iran nodes due to slow/throttled Go downloads. Additionally, active Backhaul `bh<id>` TUN interfaces displayed as `Virtual /` on the Overview Topology cards without reverse direction indicators or remote server metadata.

## 2. Root Cause / Core Dynamics
- **Distro Go Package Skew:** `apt-get install golang-go` installs `go1.18.1` on Ubuntu 22.04 and `go1.22.2` on Ubuntu 24.04. Pre-1.21 Go toolchains cannot parse 3-part `go 1.26.0` directives in `go.mod` and ignore `GOTOOLCHAIN=auto`. Meanwhile, `ensure_go_toolchain()` exited early whenever any `go` binary existed in `PATH` and did not prepend `/usr/local/go/bin`.
- **Iran Mirror Throttling:** On Iran nodes, `dl.google.com` / `go.dev` return 404/403 and Chinese/global mirrors can stall mid-stream, causing sequential `curl`/`wget` fallbacks to exceed the 120s/240s SSH install timeout.
- **Topology Metadata Gap:** `core/system_info.py` lacked `/etc/backhaul/bh-*.env` inspection in `_discover_tunnel_remote_endpoints`, `_discover_tunnel_directions`, and `get_network_interfaces_info`, and `is_virtual_tunnel_interface` / `classify_tunnel_type` did not match `bh<id>`.

## 3. Architecture & Solution Implemented
- **Version-Aware Go Bootstrap (`tunnels/BACKHAUL/backhaul.sh`, `tunnels/XHTTP-SPLIT/xhttp-split.sh`):**
  - Prepend `/usr/local/go/bin` to `PATH`, parse the required Go version from `go.mod`, compare via `go_version_ge()`, and atomically install the official Go tarball via `mktemp` staging + `/usr/local/go` swap across official/mirror URLs with `--speed-time 15 --speed-limit 20480` fast-fail thresholds (allowing `go >= 1.21.0` `GOTOOLCHAIN=auto` fallback when tarball mirrors fail).
- **Cross-Node Static Binary Reuse (`core/tunnel_manager.py`):**
  - `_sync_compiled_go_binary()` reuses the `CGO_ENABLED=0` static binary compiled on Kharej onto matching-arch Iran nodes (verified by `.sha256`, bounded member sizes, and path-traversal-safe tar extraction), eliminating redundant Go downloads/builds on Iran nodes. Install/reconfigure SSH timeouts are raised to `240s`/`180s`.
- **Backhaul Topology & Traffic Classification (`core/system_info.py`, `core/traffic.py`, `web/js/modules/stats.js`, `web/js/modules/traffic.js`):**
  - Added `_discover_backhaul_env_map()` to populate `Backhaul / IPX-<PROFILE> Tunnel` (or `Backhaul / TCP Tunnel`), `direction`, `remote_ip`, and `remote_label` from `/etc/backhaul/bh-*.env`, registered `bh<id>` in `is_virtual_tunnel_interface()` and `classify_tunnel_type()` -> `"backhaul"`.

## 4. Invariants & Rules for AI Agents
- Always keep `ensure_go_toolchain` self-contained inside standalone tunnel scripts (`backhaul.sh`, `xhttp-split.sh`) with LF line endings and `mktemp` temporary files.
- Never copy unverified or path-traversal tar entries in `_sync_compiled_go_binary`; require a valid `.sha256` hash and matching CPU architecture.
- Keep `bh<id>` recognized across `is_virtual_tunnel_interface`, `classify_tunnel_type`, and `_discover_backhaul_env_map`.

## 5. Verification & Testing
- Run `python -m unittest tests.test_tunnels_and_nodes.TestXhttpSplitRelay.test_go_toolchain_version_upgrade_guards_and_timeouts tests.test_tunnels_and_nodes.TestXhttpSplitRelay.test_backhaul_interface_discovery_direction_and_type`
- Run `python .agents/scripts/verify-all.py`
