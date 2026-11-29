# Experience 027: DSR Return-Path Saturation, Per-Interface RPS/Offloads, and Dual ESP Transport Throttling

**Date:** 2026-11-29  
**Category:** Networking  
**Status:** Active  

---

## 1. Context & Motivation
During production triage across three Iran ↔ Kharej ESP tunnel pairs (`109.122.251.101` ↔ `92.246.90.58`, `109.122.251.104` ↔ `92.246.90.59`, and `109.122.251.102` ↔ `92.246.89.241`), all pairs reported packet loss (`10%–36%`) on XForwarder ports even when tunnel interface bandwidth (`espN`) appeared low (`20–54 Mbps`).

## 2. Root Cause / Core Dynamics
Three distinct root causes were isolated across the pairs:
1. **Hidden DSR Return-Path Saturation (`92.246.90.58`):** In 3-hop `nftables_dsr_direct` mode, `esp3` only carries client ingress (`40–54 Mbps`) and SYN-ACKs (`0.2 Mbps`), hiding the fact that `eth0` carries **both** exit-server replies (`350–420 Mbps` RX) and DSR-spoofed client egress (`330–425 Mbps` TX) — totaling `~750–850 Mbps` and `~85k–97k PPS` through user-space `HAProxy` (`85%` CPU) + software `AES-GCM` (2 vCPUs without AES-NI). While L2 gateway (`92.246.90.1`) stayed `0%` loss, all external targets (`1.1.1.1`, exit IPs, Iran WAN) dropped `4%–28%`, `TcpRetransSegs` spiked (`~7.5%`), and `metrics.db` confirmed `0.0%` loss below `100 Mbps` rising linearly to `12%–21%` above `200 Mbps`.
2. **Per-Interface Offloads, `rps_cpus=0`, `qlen=1000`, & Legacy Sysctl/Watchdog Reversions:** Secondary `espN`/`tcptunN` interfaces (`esp7`, `esp6`, `tcptun10`) had `tso/gso/gro: on`; virtual `esp*`/`ipip*` and even multi-queue `ens33` on `109.122.251.102` had `rps_cpus: 0`; Kharej `eth0` had `txqueuelen 1000`; and `109.122.251.104` had `/etc/sysctl.conf` (64 directives), `99-haproxy-forwarder.conf` overriding `fq`/buffers, and `/usr/local/bin/ipip11-up.sh` resetting `gro on`.
3. **Dual ESP Transport Throttling (`109.122.251.102` ↔ `92.246.89.241`):** Both `UDP 4500` (`encap=yes`, `20%–32.5%` loss with `00000000` XFRM bitmap gaps) and `Raw ESP Proto 50` (`encap=no`, `22%–36%` loss) were policed/lossy, whereas an alternate UDP port (`45123`) passed `300/300` (`0%` loss) from Iran → Kharej (`290/300` reverse).

## 3. Architecture & Solution Implemented
1. **Kernel & Sysctl Reset:** Executed `kernel_tuner.py --apply --reset` to neutralize `/etc/sysctl.conf` and conflicting drop-ins (`99-haproxy-forwarder.conf`).
2. **Watchdog Scrub & Offload Isolation:** Scrubbed `gro on` from `/usr/local/bin/*-up.sh` and disabled `tso off gso off gro off` across **all** `esp*`, `ipip*`, `gre*`, and `tcptun*` interfaces (`esp7` on `109.122.251.101` dropped from `10–15%` to `2%`; `esp6` on `109.122.251.104` dropped to `0%` overhead above WAN).
3. **RPS & Queue Persistence:** Enabled `rps_cpus` across all vCPUs (`f` for 4-core, `3` for 2-core), `rps_flow_cnt=32768`, `net.core.rps_sock_flow_entries=32768`, and `txqueuelen` (`10000` WAN / `5000` virtual tunnels), persisted in `/etc/sysctl.d/99-xfwd-rps.conf`, `/etc/udev/rules.d/99-xfwd-rps.rules`, and `/usr/local/bin/esp*-up.sh`.
4. **Transport Triage:** Upgraded `esp-tunnel.sh` to `v1.1.4` on `109.122.251.102`/`92.246.89.241` and verified via non-disruptive `UDP 45123` vs `Proto 50` probes that pairs where both `UDP 4500` and `Proto 50` fail require `GRE-FOU` / `IPIP-FOU` (custom UDP port) or `TCP-TUN`.

## 4. Invariants & Rules for AI Agents
- **Rule 1:** Never assess Kharej DSR node load from `espN` alone; always measure `eth0` RX/TX/PPS, `vmstat` `sy/id`, `haproxy` CPU, `TcpRetransSegs` delta, and `metrics.db` hourly traffic vs loss correlation.
- **Rule 2:** Always enforce `tso off gso off gro off` and non-zero `rps_cpus` on **every** `esp*` and `tcptun*` interface, not only `esp3`.
- **Rule 3:** When non-disruptive probes show both `UDP 4500` and `Proto 50` dropping while an alternate UDP port passes `300/300`, recommend/migrate to `GRE-FOU` / `IPIP-FOU` on a custom UDP port rather than toggling `encap`.

## 5. Verification & Testing
- Run `ethtool -k <dev>`, `cat /sys/class/net/<dev>/queues/rx-*/rps_cpus`, and `ip link show dev <dev>` on WAN and all `esp*`/`tcptun*` interfaces.
- Run simultaneous 50-packet pings (`-c 50 -i 0.1 -W 1`) to L2 gateway, `1.1.1.1`, peer WAN IP, and tunnel peer IP, plus 300-packet custom UDP (`45123`) vs 100-packet `SOCK_RAW` `Proto 50` bursts.
