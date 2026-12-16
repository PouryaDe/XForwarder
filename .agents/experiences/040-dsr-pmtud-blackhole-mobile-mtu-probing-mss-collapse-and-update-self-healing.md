# Experience 040: DSR PMTUD Blackhole, Mobile MTU Probing MSS Collapse, and Update Self-Healing

**Date:** 2026-12-16  
**Category:** Networking  
**Status:** Active  

---

## 1. Context & Motivation
Following `v1.29.1` (commit `3c4663d`), DSR download `SYN` MSS was raised from `1340` to `1440` (`1480B` wire packets) on Iran/relay `syn_mss` chains, combined with `net.ipv4.tcp_mtu_probing = 1`, `net.ipv4.route.min_pmtu = 1440`, `net.ipv4.tcp_notsent_lowat = 16384`, and `syn_ack`-only filters (`tcp flags & (syn | ack) == (syn | ack)`) in per-tunnel `IPIP-FOU`/`GRE-FOU`/`BPF-TUN` scripts. Mobile users on constrained cellular/464XLAT/hotspot/PPPoE paths (`MTU 1380..1420`) immediately experienced intermittent stalls, 5–30s handshake timeouts, and severe throughput drops, while some broadband users worked normally.

## 2. Root Cause / Core Dynamics
Live `ss -tin`, `nstat`, and `tcpdump` inspection across `109.122.251.99` (Iran), `87.120.244.123` (NL), and `131.123.34.214` (SE) proved three interacting failures:
1. **Asymmetric DSR PMTUD Blackhole:** Clients behind cellular NAT/CLAT/PPPoE links advertise initial `SYN` MSS `1400..1410` despite smaller downlink path MTUs (`1380..1420`). When Kharej spoofs `Source IP = Iran_Public_IP` with `DF=1` segments of `1388..1440` payload (`1428..1480B`), mobile/ISP routers send `ICMP Fragmentation Needed (Type 3 Code 4)` to the *Iran* IP, which owns no socket for that flow. Kharej never receives PMTUD feedback, causing `100%` of `mss=1398` (`51/51`) and `~60%` of `mss=1400` (`93/155`) flows to stall in repeated RTOs. Crucially, `send_mss` is governed by inbound client `SYN` MSS, not outbound `SYN-ACK` clamping.
2. **MTU Probing Collapse to `48B..512B`:** With `net.ipv4.tcp_mtu_probing = 1` (`tcp_base_mss = 1024`), transient mobile radio loss + PMTUD blackholes triggered `606k+` `TCPMTUPSuccess` downshifts, halving active sockets down to `send_mss = 512`, `256`, `128`, `64`, and `48` bytes (`189–370` retransmits per socket).
3. **Aggressive `tcp_notsent_lowat = 16384`:** Too small for `120–160ms` mobile BDP, starving Xray write bursts, while `syn,ack / syn,ack` filters on per-tunnel `fwd_mss`/`in_mss`/`forward_mss` bypassed initial `SYN` clamping altogether.

## 3. Architecture & Solution Implemented
- **Symmetric DSR MSS Ceiling (`<= 1340` / `<= tunnel MTU - 40`) with Inbound `SYN` Guard:**
  - `core/engine.py` (`_append_dsr_mss_rules`): Clamps both `daddr` and `saddr` `tcp flags syn` to `mss_limit` (`<= 1340`) followed by `return` before `rt mtu` so smaller client MSS values (`1288`, `1306`) are never inflated.
  - `core/engine.py` (`nftables_dsr_direct`): Added deduplicated `dsr_input` inbound `iifname "<ingress_iface>" ip daddr <clean_target> tcp flags & (syn | rst) == syn tcp option maxseg size > <dsr_mss>` rules on Kharej so download `send_mss` is bounded even if the Iran node has not updated yet.
  - `core/firewall.py` (`_build_family_table`, `ensure_dsr_sysctl`): Placed all DSR clamp + `return` rules cleanly before `tcp option maxseg size set rt mtu`, and enforced `tcp_mtu_probing=0`, `tcp_notsent_lowat=131072`, `route.min_pmtu=1280` in `99-xforwarder-dsr.conf`.
- **Kernel & Self-Healing Update Reconciliation:**
  - Updated `core/kernel_tuner.py`, `xforwarder.sh`, and `tunnels/{BPF-TUN,IPIP-FOU,GRE-FOU,ESP-Direct,TCP-TUN}` to set `net.ipv4.tcp_mtu_probing = 0`, `net.ipv4.tcp_notsent_lowat = 131072`, `net.ipv4.route.min_pmtu = 1280`, and `tcp flags & (syn | rst) == syn` on tunnel MSS chains (keeping `ttl 0 nopmtudisc` intact on IPIP/GRE).
  - Added `heal_legacy_tunnel_mss_and_sysctls()` in `core/kernel_tuner.py` (invoked by `apply_kernel_tuning()`, `xfwd update`, Web Panel Update, Auto-Updater, and `XForwarderEngine._reconcile_kernel_and_tunnel_pmtu()` at daemon startup) to atomically patch `90-xmanager-tunnel*.conf`, existing `*-up.sh` scripts (preserving `0755`), and live `fw_ipip_*`/`fw_gre_*`/`xfwd_bpftun_*` `nftables` MSS chains without bouncing live tunnels.

## 4. Invariants & Rules for AI Agents
- **Rule 1:** Never raise DSR download `SYN` MSS above `1340` (`1380B` wire packet) because DSR cannot deliver client-path `ICMP Fragmentation Needed` messages back to the spoofing exit node.
- **Rule 2:** Keep `net.ipv4.tcp_mtu_probing = 0` on DSR/mobile relay and exit hosts to prevent wireless retransmissions from collapsing `send_mss` down to `48B`.
- **Rule 3:** On tunnel `fwd_mss`/`in_mss`/`forward_mss` nftables chains, always match `tcp flags & (syn | rst) == syn`, never `syn,ack / syn,ack` only, because server download segment size is bounded by the incoming `SYN` MSS.

## 5. Verification & Testing
- Run `python -m unittest tests.test_nftables_dsr tests.test_kernel_tuner tests.test_performance_and_optimizations -v` and `python .agents/scripts/verify-all.py`.
- Verify live via `ss -tin` that `send_mss <= 1328` (zero `48/64/128/256` MTUP collapses) and zero handshake `RTO >= 1s` stalls on incoming `1400`–`1460` client SYNs.
