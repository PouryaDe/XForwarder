# Experience 022: Heterogeneous Multi-Port Bulk Edit and Dry-Run Preflight

**Date:** 2026-11-28  
**Category:** Architecture & UI  
**Status:** Active  

---

## 1. Context & Motivation
Administrators running many forwarded ports toward shared foreign endpoints needed a way to update common fields (such as replacing a target IP, switching tunnel interface, toggling a priority On/Off, or changing protocol/category) across many rules at once, even when individual ports use heterogeneous forwarding models (`haproxy`, `nginx`, `nftables`, `nftables_dsr`, `nftables_dsr_relay`, `nftables_dsr_synack`, `nftables_dsr_direct`, `port_range`, or `lb_enabled` pools).

## 2. Core Invariants & Edge Cases Resolved
1. **Opt-In Field Patching + Non-Applicable Field Isolation:** Only explicitly enabled fields in `dest_patch` / `rule_patch` are applied; optional type-specific fields (e.g. `tunnel_iface` on `haproxy`/`nginx`) are skipped cleanly with an informational note instead of breaking mixed batches.
2. **Pre-Mutation LB Member Indexing:** When matching `by_ip` and updating both `target` and `tunnel_iface` on an `lb_enabled` pool, matching `lb_targets` indices must be captured *before* mutating `m["target"]`, otherwise subsequent field updates fail to match the old IP.
3. **Cross-Rule Stateless DSR Collision Guard:** `apply_bulk_rules_patch()` evaluates `validate_rule()` per rule and `find_dsr_backend_conflict()` across the entire post-edit ruleset, preventing duplicate `(type, target, effective_backend_port)` collisions created within the same batch.
4. **Live Preflight & Atomic Persistence:** `POST /api/rules/bulk-edit/preview` runs in memory (`dry_run=True`, returning HTTP 200 with per-port `ready`/`unchanged`/`error` breakdown), while `POST /api/rules/bulk-edit` executes under `_CONFIG_MUTATION_LOCK`, writes a `.bak.<timestamp>` backup, performs a single `save_config()`, single `sync_rules_and_notify()`, and targeted `flush_conntrack()` only for ports whose active forwarding signature changed.
