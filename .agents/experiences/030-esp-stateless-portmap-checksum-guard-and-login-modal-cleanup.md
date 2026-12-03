# Experience 030: ESP Stateless Portmap Checksum Guard and Login Modal Cleanup

**Date:** 2026-12-03  
**Category:** Networking  
**Status:** Active  

---

## 1. Context & Motivation
When deploying multiple `ESP-Direct` tunnels onto a shared Kharej VPS from independent Iran relay panels (for example, `esp20` with `encap=yes` asymmetric ECMP bypass ports alongside `esp21` with `encap=no` on `4501`), shifting Kharej's global `charon.port` / `charon.port_nat_t` broke sibling IKE/ESP sessions (`vici terminate` loops). Additionally, initial stateless `nftables` UDP port rewriting silently broke ESP-in-UDP data packets, short 4–20 packet probes missed transient ECMP loss legs, and session expiry during slow SSH jobs left `.modal-backdrop.show` dialogs floating above `#loginScreen`.

## 2. Root Cause / Core Dynamics
1. **Single Global `charon` UDP Sockets per Host:** strongSwan binds one global `charon.port` (`4501`) and `charon.port_nat_t` (`4502`). Changing `xmanager-esp.conf` on a shared Kharej node for one asymmetric tunnel breaks peers configured against `4501/4502`.
2. **Stateless `nft` Corrupts Zero UDP Checksums (`uh->check == 0`):** Linux kernel XFRM ESP-in-UDP (`UDP_ENCAP_ESPINUDP`) emits packets with UDP checksum `0x0000` (`[no cksum]`). Plain `udp dport set` / `udp sport set` updates checksum differences unconditionally, converting `0x0000` into an invalid non-zero checksum and dropping every ESP packet at `UdpInCsumErrors`. Pre-existing `4502->4502` conntrack entries in `output` also shadow `postrouting` port rewrites unless `output` skips conntrack via `notrack`.
3. **Auth / Modal Layering Outside `#dashboardScreen`:** `.modal-backdrop` siblings live outside `#dashboardScreen` in `web/index.html` at `z-index: 1060`, so `showLogin()` and `api.js` `401` transitions hid `#dashboardScreen` underneath active modals and left pollers running.

## 3. Architecture & Solution Implemented
1. **Unified `charon` (`4501/4502`) + Isolated `table ip xfwd_esp_pmap_<id>` (`tunnels/ESP-Direct/esp-tunnel.sh`):**
   - `build_install_command()` keeps `--ike-port 4501` unchanged across roles so Kharej never shifts `charon.port` / `charon.port_nat_t`.
   - When `ENCAP_MODE="yes"` and `LOCAL_PORT != CHARON_NAT_T`, `esp-tunnel.sh` creates `table ip xfwd_esp_pmap_<id>` with:
     - `prerouting` (`priority -305`): matches `udp checksum 0` first (`notrack udp dport set ${CHARON_NAT_T} udp checksum set 0`), then non-zero IKE (`notrack udp dport set ${CHARON_NAT_T}`).
     - `output` (`priority -305`): `notrack` on outbound `CHARON_NAT_T -> REMOTE_PORT`.
     - `postrouting` (`priority -145`): matches `udp checksum 0` first (`udp sport set ${LOCAL_PORT} udp checksum set 0`), then non-zero IKE (`udp sport set ${LOCAL_PORT}`).
   - Flushes stale UDP conntrack entries scoped strictly to `${REMOTE_REAL}` (`conntrack -D -s/-d ${REMOTE_REAL} -p udp`) right after applying `PMAP`, and cleans `xfwd_esp_pmap_<id>` on `down`/`uninstall`.
2. **25-Round 1.1KB Jitter-Aware ECMP Probing (`core/tunnel_manager.py`):**
   - Uses `_ECMP_PROBE_ROUNDS = 25` packets of `1100` bytes (`0.05s` spacing, ~1.25s total), excluding used sibling ports via `used_ports`, scoring by `(-rx, mean + 0.5 * spread, port)`, and validating finite/non-negative bounds.
3. **Auth Expiration Modal & Poller Guard (`web/`):**
   - CSS invariant `html:not(.pre-auth) .modal-backdrop { display: none !important; }` in `web/css/base.css` and `web/style.css`.
   - `showLogin()` (`auth.js`) and `401` handler (`api.js`) close `.modal-backdrop.show`, keep `loginScreen.style.display = "grid"`, and emit `xfwd:auth-expired`, which stops `app.js` polling (`stopAuthenticatedSession`) and `tunnels.js` deploy/rebuild/action pollers cleanly (`checkSession` also retries once on transient `>=500` or network errors when `hadSession` is true).

## 4. Invariants & Rules for AI Agents
- **Rule 1:** Never shift Kharej `charon` away from `4501/4502` for asymmetric ESP-in-UDP tunnels when `nftables` is available; always isolate per-tunnel wire rewrites in `table ip xfwd_esp_pmap_<id>`.
- **Rule 2:** Never rewrite UDP ports on ESP-in-UDP traffic with stateless `nft` without matching `udp checksum 0 ... udp checksum set 0` first and applying `output` `notrack`.
- **Rule 3:** Never run `nft flush ruleset` on live hosts — it destroys `table ip xfwd_orchestrator` (including `nftables_dsr_direct` exit rules) and `xfwd_esp_pmap_*` tables simultaneously.
- **Rule 4:** Keep `html:not(.pre-auth) .modal-backdrop { display: none !important; }` and `xfwd:auth-expired` cleanup intact across `web/css/base.css`, `web/style.css`, and JS auth/tunnels modules.

## 5. Verification & Testing
- Run `python .agents/scripts/verify-all.py` (verifies `test_esp_pmap_probe_ranking_and_login_modal_guard`, `test_asymmetric_esp_ports_install_tunings_and_rebuild_flow`, CSS bundle sync, ES module imports, and v1.16.1 version alignment).
- On dual-tunnel live hosts, verify `swanctl --list-sas` shows both asymmetric `encap=yes` tunnels and `4501` `encap=no` peers `INSTALLED` simultaneously, with `0%` loss on 50-probe ICMP (`ping -I espN -c 50`).
