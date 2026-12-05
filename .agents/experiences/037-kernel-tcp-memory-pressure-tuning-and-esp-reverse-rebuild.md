# Experience 037: Kernel TCP Memory Pressure Tuning and ESP Reverse Rebuild

**Date:** 2026-12-06  
**Category:** Networking  
**Status:** Active  

---

## 1. Context & Motivation
1. **TCP-TUN Periodic 10-Minute Stalls:** On high-concurrency Kharej exit servers (e.g., 7,900 MB RAM running HAProxy DSR Exit + `tcptun` with 60k–83k active TCP sockets), `tcptun20` experienced ~10-minute severe stalls roughly once per hour (`rwnd_limited` / `snd_wnd: 6144` / `rcv_ssthresh: 5792`) and recovered autonomously once sockets drained.
2. **Web UI Tunnel Rebuild `direction=reverse` Bug:** Selecting `reverse` in the Tunnels Rebuild modal for `ESP-Direct` (or `backhaul` / `tcp_tun` options) did not persist or initiate reverse SAs properly end-to-end.

## 2. Root Cause / Core Dynamics
- **Missing `net.ipv4.tcp_mem` & Orphan Reaping:** `core/kernel_tuner.py` expanded `tcp_rmem`/`tcp_wmem` up to 64 MB but omitted `net.ipv4.tcp_mem`, leaving the kernel default ceiling (`~93,129` pages ≈ 363 MB). Once `/proc/net/sockstat` `mem` crossed `tcp_mem[0]`, the kernel entered global TCP memory pressure (`TCPMemoryPressures`, `TCPAbortOnMemory`), collapsing receive/send windows across `tcptun` mux streams, while `net.ipv4.tcp_orphan_retries = 0` kept dead orphans around for 8 slow backoff retries (`6.5k–14.6k` orphans).
- **ESP Reverse Rebuild Plumbing Gaps:** `_parse_tunnel_action_spec()` dropped `direction`, `encapsulation`, `ipx_profile`, and `port_span` rebuild overrides; `_read_endpoint_rebuild_metadata()` lacked `DIRECTION` and legacy `swanctl` `start_action` inference; `esp-tunnel.sh` omitted `DIRECTION` in `cli_esp_list_json` and `generate_watchdog`; `web/js/modules/tunnels.js` ignored `kh?.direction`; and reverse `deploy_tunnel_pair_sync()` needed a best-effort `swanctl --initiate` nudge plus `invalidate_tunnel_discovery_cache()`.

## 3. Architecture & Solution Implemented
- **`core/kernel_tuner.py`:** Added `net.ipv4.tcp_mem` and `net.ipv4.tcp_orphan_retries` to `_MANAGED_CONFLICT_KEYS`, scaled `tcp_mem` in `compute_tuning_profile()` to `25% / 37.5% / 50%` of RAM (`mem_mb * 256` 4KB pages without inflating `<256MB` hosts above 50% RAM), and emitted `net.ipv4.tcp_orphan_retries = 2` + `net.ipv4.tcp_mem` in `_render_xforwarder_sysctl()`.
- **`core/tunnel_manager.py`, `tunnels/ESP-Direct/esp-tunnel.sh`, `web/js/modules/tunnels.js`:** Wired end-to-end `direction`, `encapsulation`, `ipx_profile`, and `port_span` rebuild overrides, discovery metadata + `start_action` fallback, watchdog `DIRECTION` embedding, non-fatal Kharej reverse `swanctl --initiate`, and discovery cache invalidation on deploy/action completion.

## 4. Invariants & Rules for AI Agents
- **Always bound `tcp_mem` proportionally:** Keep `net.ipv4.tcp_mem` at `25% / 37.5% / 50%` of host RAM pages (strictly `low < pressure < max`, never inflating `<256MB` hosts to 100% RAM) whenever expanding socket buffers.
- **Pair Watchdog & Discovery Parity:** Any protocol variable checked in `generate_watchdog()` (`DIRECTION`) or exposed in UI Rebuild (`direction`, `port_span`, `encapsulation`, `ipx_profile`) must be emitted by both CLI `--action list` JSON and `_parse_tunnel_action_spec()`.

## 5. Verification & Testing
```bash
python -m unittest tests.test_kernel_tuner tests.test_tunnels_and_nodes -v
python .agents/scripts/verify-all.py
```
