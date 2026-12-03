# Experience 031: DSR Direct 3-Hop Hybrid UDP Probe and Exit Target Metrics

**Date:** 2026-12-03  
**Category:** Networking & Routing  
**Status:** Active  

---

## 1. Context & Motivation
When running a UDP-only service (such as WireGuard) behind a 3-hop `nftables_dsr_direct` ("DSR Hybrid · Outside") rule (`protocol: "both"`, `exit_target` set), the tunnel forwarded UDP traffic cleanly while the dashboard reported `DOWN` / `Unreachable` / `100% probe loss`.

## 2. Root Cause / Core Dynamics
1. **Forced L4 TCP Handshake on `protocol: "both"`:** Because DSR Hybrid forbids `udp`-only rules, UDP-only services configured under `nftables_dsr_direct` must select `protocol: "both"`. `core/engine.py` executed `_check_l4_port_cached(exit_target, exit_port)` (TCP SYN) unconditionally on `dest_proto in ("tcp", "both")`, causing `Connection refused` on UDP-only exit servers (like WireGuard) even while ICMP was clean and bidirectional UDP traffic was flowing.
2. **Reason Overwrite in `evaluate_rule()`:** Even when `l4_fail_reason` was set (`Connection refused`), `core/engine.py` overwrote `stat["reason"]` with `classify_status()`'s generic `"Target unreachable (100% loss confirmed by fast burst)"`, which `web/js/modules/utils.js` mapped to `"Unreachable"`.
3. **50-Probe Target Mismatch:** `core/metrics.py` (`get_unique_targets_from_config` / `run_scheduled_ping_round`), `web/js/modules/rules.js` (`lastLatestLoss` lookup), and `/api/test-target` resolved `dest["target"]` (the local tunnel bind IP on the Outside server) instead of `exit_target` for 3-hop `nftables_dsr_direct`, producing `0%` 50-probe loss alongside `100%` engine loss -> **`100% probe loss`** badge.

## 3. Architecture & Solution Implemented
- **`core/traffic.py` & `core/engine.py`:** Added `TrafficCollector.has_active_return_traffic(port)` (with port bounds, `min_tx_bytes`, and 180s staleness guard). On active `nftables_dsr_direct` + `exit_target` + `protocol: "both"`, when ICMP is healthy and bidirectional return traffic is active on `rule_port`, TCP handshake refusal no longer triggers a false `100%` outage. Preserved exact `l4_fail_reason` on `stat["reason"]` and `dest_metrics[prio]["reason"]`.
- **`core/metrics.py` & `web/js/modules/rules.js`:** Added `_resolve_dest_probe_target(dest)` (honoring `exit_target` with `iface=None` for 3-hop `nftables_dsr_direct`) and DRY `getDestExitTarget(dest)` in `rules.js` for `lastLatestLoss` lookup.
- **`core/web_server.py` & `web/js/modules/rule_modal.js` / `i18n.js`:** Validated `exit_target` / `exit_port` (`400` on invalid input) for both `loss_50` and live probes in `/api/test-target`, and updated EN/FA method guides recommending `NFTables (Kernel DNAT) + UDP` for UDP-only services like WireGuard.

## 4. Invariants & Rules for AI Agents
- Rule 1: Any 3-hop `nftables_dsr_direct` probe, 50-probe metrics target extraction, or UI `loss_50` lookup MUST resolve `exit_target` (with `iface=None`), never the local tunnel bind IP `target`.
- Rule 2: `evaluate_rule()` MUST preserve `l4_fail_reason` on `stat["reason"]` when L4/HAProxy/blackhole triggers instead of overwriting it with generic `classify_status()` text.
- Rule 3: Active `protocol: "both"` UDP-only 3-hop rules MUST only bypass TCP L4 refusal when ICMP is healthy AND `TrafficCollector.has_active_return_traffic(rule_port)` confirms fresh bidirectional return bytes; `protocol: "tcp"` and dead-ICMP cases MUST continue to fail immediately.

## 5. Verification & Testing
Run `python .agents/scripts/verify-all.py` (covers `test_dsr_direct_third_hop_both_udp_and_l4_reason_preservation`, `test_traffic_collector_has_active_return_traffic_edge_cases`, `test_dsr_direct_third_hop_uses_exit_target_for_50_probe`, and `test_api_test_target_http_endpoint`).
