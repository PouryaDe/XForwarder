# Experience 029: DSR Exit Transparent Bind and HAProxy StartLimit Recovery

**Date:** 2026-12-02  
**Category:** Networking & Reliability  
**Status:** Active  

---

## 1. Context & Motivation
Deleting or restarting an active tunnel interface (e.g., `esp7`) while `nftables_dsr_direct` rules with 3rd-hop `exit_target` listeners still referenced that tunnel's IP/interface caused a cascading outage across all healthy tunnels (`esp8`) and permanently locked `haproxy.service` in `failed` (`Start request repeated too quickly`).

## 2. Root Cause / Core Dynamics
1. **Unprotected `dsr_exit` Bind:** `listen dsr_exit_*` bound `<tunnel_ip>:<port>` without `transparent`. When the tunnel IP vanished, `haproxy -c` passed syntax validation while `haproxy` crashed at bind time (`Cannot assign requested address`), bringing down all healthy `dsr_exit_*` and `fwd_*` listeners.
2. **`StartLimitBurst` Lockout:** Repeated bind crashes locked systemd in `Start request repeated too quickly`; subsequent `systemctl start`/`restart` calls without `systemctl reset-failed` continued failing even after the config became valid.
3. **All-or-Nothing DSR Policy Routing Rollback:** `ensure_dsr_direct_policy_routing()` aborted and rolled back all healthy tables whenever a single tunnel interface returned `Cannot find device`, preventing `apply_nftables()` from applying `nft -f -` for healthy tunnels.
4. **Silent Sync State Poisoning:** `sync_firewall_and_proxies()` updated `_last_applied_rules` even when `errors` were non-empty, preventing `run_loop()` from retrying failed syncs or self-healing crashed proxy daemons.

## 3. Architecture & Solution Implemented
- **`core/engine.py`**: Emit `bind <ip>:<port> transparent` for `dsr_exit_*` when `_supports_ip_transparent()` succeeds (`IP_TRANSPARENT`), or filter unbindable IPs via `_is_ip_locally_bindable()` in unprivileged containers without `CAP_NET_ADMIN`. Only advance `_last_applied_rules` when `sync_firewall_and_proxies()` returns zero errors, throttle retries to 30s without re-triggering `LossMonitorScheduler`, and run `_reconcile_proxy_services_health()` on steady-state ticks.
- **`core/proxy_gen.py` & `core/service_manager.py`**: Centralize `_systemctl_start_or_restart_with_reset()`, `ensure_proxy_service_active()`, and `_systemctl_reset_and_restart()` with explicit timeouts and `systemctl reset-failed` recovery.
- **`core/firewall.py`**: Isolate per-slot undo in `ensure_dsr_direct_policy_routing()` so missing tunnel devices (`Cannot find device` / `No such device`) defer cleanly without rolling back healthy tunnels or blocking `nft -f -`, and heal `disable_policy=1` on `esp*`/`xfrm*` in `reconcile_dsr_direct_kernel_routes()`.

## 4. Invariants & Rules for AI Agents
- **Rule 1:** Never allow one missing/deleted tunnel interface in `ensure_dsr_direct_policy_routing()` or `listen dsr_exit_*` to crash HAProxy or abort `apply_nftables()` for healthy tunnels.
- **Rule 2:** Always pair systemd proxy `start`/`restart` recovery paths with `systemctl reset-failed` and bounded `timeout` arguments, while preserving non-destructive `reload` when HAProxy is active.
- **Rule 3:** Never advance `_last_applied_rules` when `sync_firewall_and_proxies()` returns errors.

## 5. Verification & Testing
Run `python .agents/scripts/verify-all.py` (including `test_deleted_tunnel_isolation_and_proxy_self_healing` in `tests/test_nftables_dsr.py` and `test_apply_haproxy_reloads_without_destructive_restart` / `test_restart_services_action_clears_failed_state` in `tests/test_modular_subsystems.py`).
