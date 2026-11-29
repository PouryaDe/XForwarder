---
name: tunnel-packet-loss-triage
description: "Diagnostic and remediation runbook for high packet loss on XForwarder ESP/GRE/IPIP tunnels, XFRM anti-replay/offload drops, sysctl conflicts, RPS bottlenecks, and missing /opt/xforwarder/tunnels Optimize errors."
---

# Tunnel Packet Loss & Optimize Triage (XForwarder)

Use this runbook whenever ports routed over an XForwarder tunnel (`espN`, `greN`, `ipipN`) show high packet loss (`degraded`/`critical` in `state.json` or high `.loss50-pill` in `metrics.db`), or when clicking **Optimize** fails with `No such file or directory`.

---

## Phase 1: Check `tunnels/` Staging & Script Parity
Hosts upgraded from `<= v1.11.0` (before `xforwarder.sh` copied `tunnels/`) may lack `/opt/xforwarder/tunnels/`.

1. Verify on both **Primary (Iran)** and **Remote (Kharej)**:
   ```bash
   ls -la /opt/xforwarder/tunnels/ESP-Direct/esp-tunnel.sh
   ```
2. If missing or outdated, sync the repository `tunnels/` directory to `/opt/xforwarder/tunnels/` (`chmod +x` on `*.sh`), and confirm `esp-tunnel.sh` is `>= v1.1.3` (supports scoped `--id <N>` on `optimize` and disables virtual `espN` offloads).

---

## Phase 2: Eliminate Kernel, XFRM & Offload Drops (4-Point Fix)

1. **Disable Offloads on Virtual XFRM Tunnel Devices (`espN`):**
   - Check `ethtool -k esp3`. By default Linux leaves `tso/gso/gro: on` on `xfrm` devices, creating oversized/bursty UDP-ESP packet trains and `anti-replay` blackout bursts (`00000000`).
   - Disable immediately and persist in `/usr/local/bin/espN-up.sh` (already built into `esp-tunnel.sh >= v1.1.3`):
     ```bash
     ethtool -K esp3 tso off gso off gro off
     ```

2. **Verify WAN NIC `gro off` Isn't Reverted by Watchdogs:**
   - Check `ethtool -k <wan_iface> | grep generic-receive`.
   - Dead/unreachable `ipip` or `gre` tunnels with active `*-watchdog-*.timer` units periodically re-run `*-up.sh`. Check `grep -rn "gro on" /usr/local/bin/*-up.sh`; replace `gro on` with `gro off` if a watchdog keeps flipping WAN `gro` back on.

3. **Clean Up Legacy XFRM SAs & Tune `encap` / `replay_window`:**
   - Inspect `swanctl --list-sas` and `cat /proc/net/xfrm_stat` (`XfrmInStateSeqError`, `XfrmInNoStates`).
   - Legacy `v1.0.0`/`v1.1.1` tunnels lack `unique = replace` and `replay_window = 1024` (defaulting to `32`), allowing multiple stale `CHILD_SA`s to accumulate.
   - Upgrade **both** ends cleanly with `--id <N>`:
     ```bash
     bash /opt/xforwarder/tunnels/ESP-Direct/esp-tunnel.sh --non-interactive --action optimize --id <N>
     ```
   - If stale parallel `CHILD_SA`s remain, run `swanctl --terminate --ike esp-tun-<N> --timeout 3` and re-run `/usr/local/bin/esp<N>-up.sh`.
   - Compare `encap=yes` (UDP 4500, default) vs `encap=no` (Raw ESP Proto 50) with a 50-packet ping if ISP UDP-4500 throttling or Proto-50 filtering is suspected.

4. **Eliminate Conflicting `sysctl` Drop-ins & Enable Kharej `RPS`:**
   - Run `PYTHONPATH=/opt/xforwarder python3 /opt/xforwarder/core/kernel_tuner.py --status`.
   - If `/etc/sysctl.conf` (`rp_filter=2`) or legacy files (`99-xmanager-tunnel.conf`, `99-tunnel-optimization.conf`) conflict, back up and clean them:
     ```bash
     PYTHONPATH=/opt/xforwarder python3 /opt/xforwarder/core/kernel_tuner.py --apply --reset
     ```
   - On multi-core Kharej VMs where `virtio*-input.0` pins all RX interrupts to one CPU (`cat /proc/interrupts`) alongside busy `haproxy`, enable and persist Receive Packet Steering (`rps_cpus` mask, e.g. `3` for 2 vCPUs):
     ```bash
     echo 3 > /sys/class/net/eth0/queues/rx-0/rps_cpus
     cat > /etc/udev/rules.d/99-xfwd-rps.rules <<'EOF'
     ACTION=="add", SUBSYSTEM=="net", KERNEL=="eth0", ATTR{queues/rx-0/rps_cpus}="3"
     EOF
     ```

---

## Phase 3: Isolate Local/Tunnel Drops vs Upstream Datacenter Loss

1. **Inspect Both XFRM Anti-Replay Bitmaps (`ip xfrm state`):**
   - Solid `ffffffff` across 32 words = `<0.1%` loss in that inbound direction.
   - Consecutive `00000000` gaps = micro-burst blackouts on that direction (check offloads, `fq`, PPS policing, or upstream link).
2. **Simultaneous Gateway vs External Test on Kharej:**
   - Ping Kharej's **L2 default gateway** (`0%` loss proves local Linux/NIC/`fq`/`haproxy` are healthy) simultaneously with `1.1.1.1`, exit targets, and the Iran WAN IP.
   - If the L2 gateway is `0%` while external IPs (and direct UDP/TCP checks) drop `5%–30%`, the remaining loss originates in the Kharej VPS's upstream network or provider PPS/bandwidth policer.

---

## Phase 4: Verify XForwarder UI Metrics (`state.json` vs `metrics.db`)

Remember the UI displays two independent loss signals:
- **Rule Status / `Crit Loss` (`state.json`):** `runtime.rules_state.<rule_id>.dest_stats.prio_1` — 5-minute sliding window of 10-packet probes (`~60s` cadence). Updates within 1–5 minutes after fixes.
- **Right-side `% loss` badge (`.loss50-pill` in `metrics.db`):** `ping_history` 50-packet probe running every **15 minutes (`900s`)**. Wait up to 15 minutes (or check `SELECT timestamp, packet_loss, packets_sent, packets_received FROM ping_history WHERE target='<TUN_IP>' ORDER BY rowid DESC LIMIT 3;`) to confirm the updated 50-probe score.
