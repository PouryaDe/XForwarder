# Experience 041: DSR Exit Kernel TC eBPF Data Plane and Host Endian Flags

**Date:** 2026-12-28
**Category:** Networking & Kernel
**Status:** Active

---

## 1. Context & Motivation
On 3-hop `nftables_dsr_direct` Exit servers (Ubuntu 22.04, Linux `5.15.0`), terminating client TCP connections through `HAProxy` (`listen dsr_exit_*`) consumed ~35–48% of total CPU at ~190–200 Mbps/core. Removing `HAProxy` from the Exit hop while preserving 100% DSR, RAM-only `xfwd_mci_detour` (`proto 53`), coexisting `bpftun*` ingress filters, and zero Origin changes required moving source-IP spoofing into the kernel.

## 2. Root Cause / Core Dynamics
- **Why not `nftables netdev egress`?** Requires Linux `5.16+`; Exit fleet runs `5.15.0`.
- **Why not `raw postrouting (priority 300)`?** With `conntrack` enabled (needed for DNAT/SNAT to Origin), `NF_IP_PRI_CONNTRACK_CONFIRM` runs at `INT_MAX` *after* `postrouting 300`, so rewriting `ip saddr` in `postrouting 300` risks corrupting conntrack state. `tc clsact egress` runs *after* Netfilter/conntrack confirmation and supports `CHECKSUM_PARTIAL` (GSO/TSO/GRO) via `BPF_F_PSEUDO_HDR`.
- **Endianness trap in BPF map values:** In `struct dsr_spoof_val`, `spoof_ip` (`__be32`) and `rewrite_sport` (`__be16`) are network byte order, whereas `flags` (`__u16`) is evaluated in C as host-endian (`val->flags & 1U`). Packing `flags` with `!H` produces `0x0100` (256) on little-endian `x86_64`, silently disabling spoofing for every packet.
- **Two-phase commit safety:** Deleting removed keys from `xfwd_dsr_spoof` before `apply_nftables()` succeeds leaves live DNAT replies unspoofed (leaking private `10.92.x.x` tunnel IPs). Tracking only `client_p` also misses conntrack entries on rollback when `backend_p != client_p`.

## 3. Architecture & Solution Implemented
- Added opt-in `kernel_tc` engine (`default_dsr_exit_engine` global default `"haproxy"`, per-destination `dsr_exit_engine`: `"inherit" | "haproxy" | "kernel_tc"`) in `core/dsr_exit_spoof.c` + stdlib `ctypes` `sys_bpf` controller `core/dsr_exit_tc.py` (CLI: `python3 -m core.dsr_exit_tc --status | --check | --cleanup`).
- Stateful `nftables` DNAT (`tunnel_ip:backend_p -> origin_ip:exit_p`), `srcnat` (`wan_ip`), and `dsr_ktc_prerouting` (`mangle -150`) marking `ct mark` on `ct state new` and restoring `meta mark` on reply `SYN-ACK` before routing lookup.
- `tc clsact egress` attached strictly at `pref 50` (`tc_egress_eth` on Ethernet WAN NIC, `tc_egress_l3` on raw L3 `detour*` IPIP tunnels). Once IPIP-encapsulated on `eth0`, outer `ip.protocol == 4`, preventing double-spoofing.
- Two-phase sync in `core/engine.py`: call `ensure_dsr_exit_tc(..., prune_stale=False)` before `apply_nftables()`; only call `prune_dsr_exit_tc_map()` and flush removed `(client_p, backend_p)` TCP conntrack pairs after `ok_nft and ok_ha`; roll back newly attached TC filters on attach/pin/map/nftables failure; record `_dsr_ktc_fallback_pending` to auto-retry if `clang` is later installed.
- Verified live on `AlexCH2` (`132.243.162.55`, 9/9 rules, active CPU `31.7% -> 5.3%`, `haproxy=0.0%`, `0` new `TcpInCsumErrors`) and `AlexSE` (`131.123.34.214`, 10/10 rules across dual `bpftun1`/`bpftun18` panels + `detourse0` at `17.75 Mbps`, `0` new `TcpInCsumErrors`).

## 4. Invariants & Rules for AI Agents
- **NEVER** run `tc qdisc del dev <iface> clsact`; detach only `tc filter del dev <iface> egress pref 50` so `bpftun*` ingress filters remain intact.
- **ALWAYS** pack `dsr_spoof_val.flags` in host byte order (`struct.pack("=H", 1)`), keeping `spoof_ip` and `rewrite_sport` in network order (`!4sH`).
- **ALWAYS** force `haproxy` when `proxy_protocol=True`, IPv6 `exit_target`, or missing `exit_target`.
- **NEVER** prune removed keys from `xfwd_dsr_spoof` before `apply_nftables()` succeeds.
- **ALWAYS** seed `_last_dsr_ktc_pairs` from persisted `state.json` / `dsr_exit_tc.json` so fresh `XForwarderEngine()` instances (e.g., Web UI sync) flush both `client_p` and `backend_p` on rollback.

## 5. Verification & Testing
- Unit tests: `python -m unittest tests.test_dsr_exit_tc tests.test_nftables_dsr -v`
- Full repo gate: `python .agents/scripts/verify-all.py`
- On Linux Exit host: `cd /opt/xforwarder && python3 -m core.dsr_exit_tc --check` and `--status`.
