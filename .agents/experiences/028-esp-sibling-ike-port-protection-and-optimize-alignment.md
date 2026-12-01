# Experience 028: ESP Sibling IKE Port Protection and Optimize Alignment

**Date:** 2026-12-01  
**Category:** Networking  
**Status:** Active  

---

## 1. Context & Motivation
When two ESP-Direct tunnels share the same Kharej (or Iran) server with different IKEv2 ports (e.g., an older `esp13` on UDP `500` and a newer `esp14` on UDP `4501`), clicking **Optimize** toggled which tunnel connected and disconnected the other.

## 2. Root Cause / Core Dynamics
- `strongSwan` (`charon-systemd`) binds a single global `charon.port` and `charon.port_nat_t` per host in `/etc/strongswan.d/xmanager-esp.conf`.
- Previously, `ensure_charon_no_routes` in `tunnels/ESP-Direct/esp-tunnel.sh` blindly overwrote `xmanager-esp.conf` with the current tunnel's `IKE_PORT` and restarted `strongswan`, breaking sibling tunnels using another port.
- Meanwhile, `core/tunnel_manager.py` ran `optimize` without inspecting sibling ESP tunnel ports across both endpoints or passing `--ike-port` to converge both ends onto a single port.
- Note: Checking sibling liveliness via `systemctl is-active esp-tunnel-<id>` is misleading because `esp-tunnel-<id>.service` is `Type=oneshot` with `RemainAfterExit=yes` (stays `active` even when the IKEv2 SA is down); liveliness must be checked against `swanctl --list-sas` (`ESTABLISHED` / `INSTALLED`).

## 3. Architecture & Solution Implemented
- **`tunnels/ESP-Direct/esp-tunnel.sh`:** Added `get_sibling_esp_port_conflicts` (checking `swanctl --list-sas` for `ESTABLISHED`/`INSTALLED` siblings) and updated `ensure_charon_no_routes` to preserve the active sibling's global `charon.port` unless `--ike-port` is explicitly forced. Updated `diagnose_esp_health` to emit `charon_port`, `sa_installed`, and `port_conflict` in `XFWD_DIAG:`.
- **`core/tunnel_manager.py`:** Added `--ike-port` support to `build_lifecycle_command`, `_resolve_esp_optimize_ike_port` to automatically align mismatched endpoints and sibling ESP tunnels (preferring `4501`) across both Iran and Kharej during pair `optimize`, and `_maybe_auto_switch_esp_ike_port` to auto-migrate `500 -> 4501` when UDP/500 SA fails on a clean WAN.
- **`core/tunnel_discovery.py` & `web/js/modules/tunnels.js`:** Added sibling ESP port mismatch warnings in `recommend_tunnel_params` and surfaced `auto_port_note` in the UI toast.

## 4. Invariants & Rules for AI Agents
- Never blindly overwrite `/etc/strongswan.d/xmanager-esp.conf` when an active/installed sibling `esp-tun-*.conf` uses a different `local_port` unless `--ike-port` is explicitly forced.
- Always use `swanctl --list-sas` (`ESTABLISHED`/`INSTALLED`) rather than `esp-tunnel-<id>.service` systemd state to determine whether an ESP tunnel is live.
- Never alter `IKE_PORT` on only one endpoint; two-sided alignment in `tunnel_manager.py` must pass `--ike-port` to both Iran and Kharej together.

## 5. Verification & Testing
- Run `python -m unittest tests.test_tunnels_and_nodes -v` (covers `test_esp_optimize_aligns_mismatched_sibling_ike_ports_and_auto_upgrades_500`).
- Run `python .agents/scripts/verify-all.py`.
