# Experience 024: ESP-in-UDP Default Encapsulation & Remote Optimize Script Sync

**Date:** 2026-11-29  
**Category:** Networking  
**Status:** Active  

---

## 1. Context & Motivation
Live two-sided captures between an Iran relay (`79.175.189.52`) and a Kharej exit node (`191.40.4.93`) showed 19–25% one-way outbound packet loss on raw IP Protocol 50 (`ESP`) even when bypassing XFRM and `fq` (`pfifo_fast`), while `UDP 4500`, `UDP 4501`, and `UDP 500` passed with 0% loss (`100/100`). Additionally, clicking **Optimize** in the Nodes & Tunnels dashboard skipped `sync_directory_to_node` whenever an older script already existed on the remote node.

## 2. Root Cause / Core Dynamics
- Upstream Iranian datacenter/ISP networks frequently police or drop raw IP Protocol 50 (`ESP`) packets outbound, whereas RFC 3948 **ESP-in-UDP (`encap = yes`, UDP 4500)** traverses the exact same path with 0% loss inside the same kernel `xfrm_interface` (`espN`) and `AES-128-GCM` SA.
- `tunnels/ESP-Direct/esp-tunnel.sh` previously hardcoded `encap = no`, and `core/tunnel_manager.py`'s `execute_tunnel_action` only staged scripts to remote nodes if `test -f` failed—preventing panel-triggered `optimize` from updating remote nodes that already had an older script.
- `core/tunnel_discovery.py`'s `recommend_tunnel_params` also ran `_find_next_free_port` for `esp_direct` (`uses_port=False`), returning GRE-FOU port `1194` instead of `4500`.

## 3. Architecture & Solution Implemented
- Updated `tunnels/ESP-Direct/esp-tunnel.sh` (`v1.1.2`) to default `encap = yes` (`ESP-in-UDP`, UDP 4500) across interactive setup, `--encap <yes|no>` CLI installs, `list` JSON output, and `--upgrade` (upgrading legacy tunnels lacking `ENCAP_MODE` while preserving explicit `ENCAP_MODE="no"`).
- Updated `core/tunnel_manager.py` to strictly validate `encap` (`yes`/`no`, rejecting booleans/invalid strings), pass `--encap` on install, and unconditionally re-sync tunnel scripts to remote nodes during `optimize` (aborting cleanly if `sync_directory_to_node` fails).
- Updated `core/tunnel_discovery.py` so `uses_port=False` protocols (`esp_direct`) recommend `default_port = 4500`, `transport = "ESP-in-UDP (500/4500)"`, and `encap = "yes"`.

## 4. Invariants & Rules for AI Agents
- **Default `esp_direct` to `encap = yes`:** Never revert `esp-tunnel.sh` or `tunnel_manager.py` to raw Proto 50 (`encap = no`) as the default; keep `no` strictly opt-in via `--encap no`.
- **Force remote script sync on `optimize`:** Always stage fresh scripts to remote nodes (`nid != "primary"`) when running `optimize`/`upgrade` and check `sync_directory_to_node` return status before executing remote lifecycle commands.
- **LF Line Endings:** Always preserve LF (`\n`) line endings in `tunnels/**/*.sh` and `xforwarder.sh`.

## 5. Verification & Testing
- Run `python -m unittest tests/test_tunnels_and_nodes.py` (covers `test_esp_encap_validation_recommendation_and_remote_optimize_sync` and LF line-ending assertions).
- Run `bash -n tunnels/ESP-Direct/esp-tunnel.sh` and `python .agents/scripts/verify-all.py`.
