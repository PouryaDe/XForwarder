---
name: tunnel-packet-loss-triage
description: "Diagnostic and remediation runbook for high packet loss on XForwarder ESP/GRE/IPIP tunnels, XFRM anti-replay/offload drops, sysctl conflicts, RPS bottlenecks, and missing /opt/xforwarder/tunnels Optimize errors."
---

# Tunnel Packet Loss & Optimize Triage (XForwarder)

Use this runbook whenever ports routed over an XForwarder tunnel (`espN`, `greN`, `ipipN`) show high packet loss (`degraded`/`critical` in `state.json` or high `.loss50-pill` in `metrics.db`), or when clicking **Optimize** fails with `No such file or directory`.

---

## Phase 1: Check `tunnels/` Staging, Script Parity & Auto-Optimize
Hosts upgraded from `<= v1.11.0` (before `xforwarder.sh` copied `tunnels/`) may lack `/opt/xforwarder/tunnels/`.

1. Verify on both **Primary (Iran)** and **Remote (Kharej)**:
   ```bash
   ls -la /opt/xforwarder/tunnels/ESP-Direct/esp-tunnel.sh
   ```
2. Ensure `esp-tunnel.sh` is `>= v1.1.4` (auto-runs `kernel_tuner.py --apply --reset`, sets `tso/gso/gro off` on virtual `espN`, applies WAN `gro off` + `tx-udp_tnl-* off`, scrubs `gro on` from legacy `*-up.sh` watchdogs, configures `RPS` across all vCPUs + `99-xfwd-rps.rules`, scopes `--id <N>`, and runs post-optimize `diagnose_esp_health` with `XFWD_DIAG:` telemetry).
3. Run `--action optimize --id <N>` on **BOTH** sides first (XForwarder UI **Optimize** on a registered pair runs this automatically and auto-switches `--encap` if tunnel-only transport throttling is detected).

---

## Phase 2: Two Distinct Root-Cause Profiles Across Remote Nodes

Not every server loses packets for the same reason. Compare **host/kernel/datacenter loss** (seen on pairs like `92.246.89.241` / `92.246.90.58`) against **ISP/path-specific UDP-4500 throttling** (seen on `79.175.189.52` <-> `216.236.30.109`):

### Profile A: Host Offloads, Watchdogs, Stale XFRM SAs & Single-CPU Bottlenecks (`92.246.89.241` / `92.246.90.58` / `92.246.90.59`)
1. **Virtual XFRM / Tunnel Offloads (`espN`, `tcptunN`):** `ethtool -k espN` showing `tso/gso/gro: on` produces aggregated packet trains causing `anti-replay` blackout bursts (`00000000`) and 15–42% loss. Always disable `tso off gso off gro off` on **all** `esp*` and `tcptun*` interfaces (not just `esp3`).
2. **Watchdog WAN `gro on` Reversion:** Dead `ipip`/`gre` `*-watchdog-*.timer` jobs re-run legacy `*-up.sh` with `gro on`. Check `grep -rn "gro on" /usr/local/bin/*-up.sh`.
3. **Stale SAs & Sysctl Conflicts:** Pre-`v1.1.2` `esp-tun-N.conf` lacks `unique = replace` / `replay_window = 1024`; `/etc/sysctl.conf` (`rp_filter=2`) or `99-haproxy-forwarder.conf` / `99-xmanager-tunnel.conf` overrides buffers/qdisc. Run `kernel_tuner.py --apply --reset`.
4. **Per-Interface `rps_cpus=0` & Low `txqueuelen`:** Multi-core VMs with 1 RX queue (`virtio*-input.0`) or `vmxnet3` queues with `rps_cpus=0` on `eth0`/`ens33` or virtual `esp*`/`ipip*`/`tcptun*` contend with `haproxy` and XFRM crypto. Set `rps_cpus` bitmask (`f` for 4 vCPU, `3` for 2 vCPU), `rps_flow_cnt=32768`, `net.core.rps_sock_flow_entries=32768`, `txqueuelen=10000` (WAN) / `5000` (virtual tunnels), and persist in `/etc/udev/rules.d/99-xfwd-rps.rules`, `/etc/sysctl.d/99-xfwd-rps.conf`, and `esp*-up.sh`.

### Profile B: Per-Path ISP `UDP 4500` Throttling vs Clean `Raw ESP (Proto 50)` (`216.236.30.109` <-> `79.175.189.52`)
Even on the **same Iran host** where `esp8` (different remote IP) has `0%` loss over `UDP 4500`, `esp9` (`79.175.189.52` -> `216.236.30.109`) can experience **17–32% wire loss specifically on `UDP port 4500`** while WAN ICMP and other UDP ports have **0% loss**:
1. **Confirm Non-Disruptively (without breaking live `espN`):**
   - **High-rate alternate UDP burst test:** Send 500x 800B UDP packets on an unused port (e.g. `45123`) from Iran -> Kharej. `500/500 (0% loss)` while `espN` (`UDP 4500`) drops 18% proves ISP UDP-4500 port policing (not general bandwidth/CPU exhaustion).
   - **Non-disruptive Raw Protocol Probe (`SOCK_RAW`):** Transmit 30 dummy packets for `IPPROTO_ESP` (`50`), `IPPROTO_GRE` (`47`), and `IPPROTO_IPIP` (`4`) and count arrivals on Kharej `eth0` via `tcpdump`. (For `79.175.189.52` <-> `216.236.30.109`, Proto 50 arrived `30/30` while GRE/IPIP were blocked `1/30`).
   - **Simultaneous outer vs inner count:** Compare `tcpdump -ni eth0 udp port 4500` on Iran `TX` vs Kharej `RX` + `espN` `ICMP echo` counts to confirm drops happen *on the wire* rather than inside kernel XFRM.
2. **Remediation (Switch Both Ends to `encap=no`):**
   - Apply **Iran + Kharej** cleanly (if connected over `espN`, schedule Iran detached via `nohup` right before Kharej so the SA switches cleanly without permanent SSH loss):
     ```bash
     bash /opt/xforwarder/tunnels/ESP-Direct/esp-tunnel.sh --non-interactive --action optimize --id <N> --encap no
     swanctl --terminate --ike esp-tun-<N> --timeout 2 || true
     systemctl restart esp-tunnel-<N>
     ```
   - Verify `swanctl --list-sas` shows `INSTALLED, TUNNEL` (not `TUNNEL-in-UDP`) and `ping -c 50 -i 0.1` inside `espN` drops to `0%` in both directions.
   - Note: Never change only one end cleanly without checking peer `encap`; in IKEv2 NAT-T both peers should match `encap = no` when migrating to Raw ESP Proto 50. If *both* UDP-4500 and Proto-50 are throttled by the ISP while arbitrary high UDP ports pass cleanly (or ECMP legs on UDP 4502 drop 15–30% while e.g. `45142`/`45240` pass `25/25` 1.1KB probes at `0%` loss), deploy or **Rebuild** `ESP-Direct` with `encap=yes` and auto-probed asymmetric ports (`--local-port 4502 --remote-port <CLEAN_PORT>` on Iran, inverted on Kharej). `esp-tunnel.sh` keeps global `charon` unified at `4501/4502` on shared Kharej hosts using `table ip xfwd_esp_pmap_<id>` with `output notrack`, `udp checksum 0 ... udp checksum set 0` preservation (preventing Linux XFRM zero-checksum `UdpInCsumErrors`), and scoped `conntrack -D` cleanup. Never allow `nft flush ruleset` on multi-tunnel/DSR hosts, as it wipes `table ip xfwd_orchestrator` alongside `xfwd_esp_pmap_<id>`. If all UDP ports and Proto-50 are throttled, migrate to `GRE-FOU` / `IPIP-FOU` or `TCP-TUN`.

---

## Phase 3: Isolate Local/Tunnel Drops vs Upstream Datacenter & DSR Saturation Loss

1. **Inspect Both XFRM Anti-Replay Bitmaps (`ip xfrm state`):**
   - Solid `ffffffff` across 32 words = `<0.1%` loss in that inbound direction.
   - Consecutive `00000000` gaps = micro-burst blackouts on that direction (check offloads, `fq`, PPS policing, or upstream link).
2. **Simultaneous Gateway vs External Test on Kharej:**
   - Ping Kharej's **L2 default gateway** (`0%` loss proves local Linux/NIC/`fq`/`haproxy` are healthy) simultaneously with `1.1.1.1`, exit targets, and the Iran WAN IP.
   - If the L2 gateway is `0%` while external IPs (and direct UDP/TCP checks) drop `5%–30%`, the remaining loss originates in the Kharej VPS's upstream network or provider PPS/bandwidth policer.
3. **Check Hidden DSR Return-Path Bandwidth & CPU Saturation on Kharej (`nftables_dsr_direct`):**
   - Never judge Kharej load solely from `espN` (`40–55 Mbps` RX, `0.2 Mbps` TX). In 3-hop `nftables_dsr_direct` mode, `eth0` carries **both** exit-server replies (`RX`) and DSR-spoofed client egress (`TX`) through user-space `HAProxy` (`350–425 Mbps` each way, `~85k–97k PPS` total) plus software `AES-GCM` when `aes` (AES-NI) CPU flag is absent.
   - Correlate `metrics.db` (`traffic_hourly` vs `ping_history`) and check `nstat` (`TcpRetransSegs` delta): if loss is `0.0%` during low-traffic hours (`<100 Mbps`) and climbs linearly with traffic (`12–21%` at `200–310 Mbps` hourly avg), the Kharej VPS is hitting its CPU/uplink ceiling and must be scaled or sharded.

---

## Phase 4: Verify XForwarder UI Metrics (`state.json` vs `metrics.db`)

Remember the UI displays two independent loss signals:
- **Rule Status / `Crit Loss` (`state.json`):** `runtime.rules_state.<rule_id>.dest_stats.prio_1` — 5-minute sliding window of 10-packet probes (`~60s` cadence). Updates within 1–5 minutes after fixes.
- **Right-side `% loss` badge (`.loss50-pill` in `metrics.db`):** `ping_history` 50-packet probe running every **15 minutes (`900s`)**. Wait up to 15 minutes (or check `SELECT timestamp, packet_loss, packets_sent, packets_received FROM ping_history WHERE target='<TUN_IP>' ORDER BY rowid DESC LIMIT 3;`) to confirm the updated 50-probe score.
