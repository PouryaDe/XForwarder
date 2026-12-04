# Experience 035: ESP Pmap IP Scoping and TCP-TUN RX Watchdog

**Date:** 2026-12-04  
**Category:** Networking  
**Status:** Active  

---

## 1. Context & Motivation
During live multi-IP relay operations between an Iran node and a multi-IP Kharej server, two production reliability issues surfaced:
1. Installing an `ESP-Direct` tunnel (`esp20`, `encap=yes`, asymmetric port `45120`) on a secondary Kharej IP (`206.71.158.29`) caused `xfwd_esp_pmap_20` to rewrite the UDP source port of a sibling tunnel (`esp27` on primary IP `206.71.158.25`), and deterministic port `45120` hashed onto a congested 244 ms ECMP path while `4502 <-> 4502` hashed onto the clean 88 ms path.
2. Under heavy 17-port DSR load, `tcptun20` (`--streams 4 --stream-ttl 12`) queued ~617 KB in `Send-Q`, delaying ICMP ping responses beyond 3s and causing `tcptun-watchdog-20` to restart `tcptun-tunnel-20` every ~60–80s in a destructive loop.

## 2. Root Cause / Core Dynamics
- In `tunnels/ESP-Direct/esp-tunnel.sh`, `xfwd_esp_pmap_${TUNNEL_ID}` matched `ip daddr ${REMOTE_REAL}` (output/postrouting) and `ip saddr ${REMOTE_REAL}` (prerouting) without scoping to `LOCAL_REAL`, and `conntrack -D` flushed all UDP entries for `REMOTE_REAL` regardless of `LOCAL_REAL` or port. On multi-IP Kharej hosts talking to the same Iran IP, one tunnel's pmap rewrote sibling tunnels' ports.
- In `tunnels/TCP-TUN/tcptun.sh`, `tcptun-watchdog-${TUN_ID}.service` restarted `tcptun-tunnel-${TUN_ID}` solely on `ping` timeout without checking whether `rx_bytes` on the TUN interface was advancing. Moreover, because the unit is generated inside an unquoted `cat <<EOF` heredoc, runtime subshells like `$(cat ...)` must be escaped as `\$(cat ...)` so they are not frozen at install time.

## 3. Architecture & Solution Implemented
- Scoped `xfwd_esp_pmap_${TUNNEL_ID}` in `tunnels/ESP-Direct/esp-tunnel.sh` by requiring `LOCAL_REAL` IPv4 validation and matching `ip daddr ${LOCAL_REAL}` (prerouting), `ip saddr ${LOCAL_REAL}` (output/postrouting), and IP+port-scoped `conntrack -D` (`LOCAL_PORT`, `CHARON_NAT_T`, `REMOTE_PORT`).
- Updated `tcptun-watchdog-${TUN_ID}.service` in `tunnels/TCP-TUN/tcptun.sh` to measure `/sys/class/net/${IFNAME}/statistics/rx_bytes` across a 3s window (`\$(cat ...)` runtime-escaped + integer validation) and skip restart when RX traffic is actively flowing, only restarting on missing interface or confirmed bidirectional stall.

## 4. Invariants & Rules for AI Agents
- **Multi-IP Pmap Isolation:** Never omit `LOCAL_REAL` or exact ports in `xfwd_esp_pmap_<id>` nftables chains or `conntrack -D` commands.
- **Unquoted Heredoc Escaping:** Inside `cat <<EOF` systemd generators, always escape runtime subshells (`\$(...)`) and runtime variables (`\$var`), and cover them with unit tests checking the raw template.
- **Non-Destructive Watchdogs:** High-throughput TUN watchdogs must verify `rx_bytes` stagnation before restarting active tunnels under head-of-line queue pressure.

## 5. Verification & Testing
- Covered by `test_esp_pmap_local_real_scoping_and_tcptun_rx_watchdog` in `tests/test_tunnels_and_nodes.py` and full `python .agents/scripts/verify-all.py`.
