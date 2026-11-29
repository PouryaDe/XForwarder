# Experience 026: Per-Path UDP-4500 Throttling vs Host Offload Drops & Self-Healing ESP Optimize

**Date:** 2026-11-29
**Category:** Networking & Tunnel Automation
**Status:** Active

---

## 1. Context & Motivation
While pairs like `109.122.251.102` <-> `92.246.89.241` and `109.122.251.101` <-> `92.246.90.58` suffered high loss primarily from virtual `espN` offloads (`tso/gso/gro on`), `gro on` watchdog reversions, `rp_filter=2` / stale `sysctl.conf` conflicts, single-CPU IRQ contention, and Kharej upstream datacenter drops, a third production pair (`79.175.189.52` <-> `216.236.30.109` on `esp9` / `10.87.9.2`) exhibited **16%–32% tunnel loss** even with `esp-tunnel.sh v1.1.3` (`esp9` offloads off, WAN `gro off`, `fq flow_limit 1000`, `replay_window 1024`). Meanwhile, an adjacent `UDP 4500` tunnel on the same Iran server (`esp8` -> `191.40.4.93`) ran at `0%` loss.

## 2. Root Cause / Differential Diagnosis
1. **Per-Path Asymmetric `UDP 4500` ISP Throttling (`216.236.30.109` <-> `79.175.189.52`):**
   - Simultaneous outer (`eth0` `udp port 4500`) and inner (`esp9`) packet captures proved packets disappeared on the wire specifically from Iran `TX` -> Kharej `RX` on `UDP 4500` (`IR_OUTER_OUT=263` vs `KH_OUTER_IN=206`, `IR_REQ=40` vs `KH_REQ=33`, while return `33/33` had `0%` loss).
   - Direct `ICMP` (`25/25`) and an alternate-port **UDP burst** (`500` x 800-byte packets @ 250 pps on `UDP 45123` -> `500/500`) had `0%` loss.
   - Non-disruptive `SOCK_RAW` probing (`IPPROTO_ESP=50`, `IPPROTO_GRE=47`, `IPPROTO_IPIP=4`) proved **Raw ESP (Proto 50)** passed `30/30` in both directions while `GRE` and `IPIP` were blocked (`1/30`).
   - Switching both ends of `esp9` to `--encap no` (`Raw ESP`) reduced loss immediately from **16%–32%** to **0% (`50/50`, 0.08–0.11ms mdev)** in both directions under ~149 MB of live traffic.
2. **Contrasting Failure Modes:**
   - **Host/Kernel/Upstream Class (`92.246.89.241` / `92.246.90.58`):** Fixable via offload isolation (`espN` off + WAN `gro off`), cleaning legacy `gro on` watchdogs, clearing `/etc/sysctl.conf` conflicts, enabling `RPS`, and isolating local L2 GW (`0%`) vs external provider loss.
   - **Per-Path Protocol Policing Class (`216.236.30.109`):** Route/ISP-specific policing of `UDP 4500` (even while sibling tunnels on another remote IP work over UDP 4500), fixed by switching `encap=no` (Proto 50).

## 3. Architecture & Solution Implemented
- Upgraded `tunnels/ESP-Direct/esp-tunnel.sh` to **`v1.1.4`** so create/optimize runs every known kernel, NIC, watchdog, and XFRM remediation automatically without manual SSH triage:
  - `persist_sysctl_tuning()` automatically runs `/opt/xforwarder/core/kernel_tuner.py --apply --reset` when present (clearing `/etc/sysctl.conf` & conflicting drop-ins and applying `limits.conf`), or backs up/neutralizes conflicting `rp_filter` overrides + writes complete `90-xmanager-tunnel.conf` on standalone Kharej hosts.
  - `apply_live_nic_tuning()` runs `sanitize_watchdog_gro()` (scrubbing `gro on` -> `gro off` in `/usr/local/bin/*-up.sh`), `configure_rps_for_iface()` (spreading single-queue NIC RX across all vCPUs and persisting `/etc/udev/rules.d/99-xfwd-rps.rules`), sets `txqueuelen 10000`, `fq flow_limit 1000`, WAN Golden offloads, and disables `tso/gso/gro` on all virtual `esp*` devices.
  - Added `diagnose_esp_health()` (also exposed via `--action diagnose --id <N>`) emitting `XFWD_DIAG:` comparing tunnel ping vs WAN ICMP loss (and L2 gateway loss if WAN drops) after every active `optimize`.
- Updated `core/tunnel_manager.py`:
  - `build_lifecycle_command()` supports optional `encap`.
  - `execute_tunnel_action()` inspects `XFWD_DIAG:` during dual-endpoint `esp_direct` `optimize`: when tunnel loss is `>= 10%` while WAN ICMP loss is `<= 3%`, `_maybe_auto_switch_esp_encap()` automatically tests switching both endpoints to the alternate `encap` (`yes` <-> `no`), persists it if loss drops by `>= 5%`, or rolls back automatically if not improved.

## 4. Invariants & Rules for AI Agents
- Never assume UDP 4500 or Proto 50 behaves identically across all routes on the same server; always compare WAN ICMP loss vs tunnel loss on the target pair.
- Use `SOCK_RAW` probes (`50`/`47`/`4`) and an alternate-port UDP burst (`>150 pps`) to test transport policing **without** tearing down a live `espN` management session.
- Always keep `tunnels/ESP-Direct/esp-tunnel.sh` `\n` LF-only and verify `--action optimize` remains safe under mocked `tests/test_tunnels_and_nodes.py`.

## 5. Verification & Testing
- Verified in production on `79.175.189.52` <-> `216.236.30.109` (`esp9` -> `encap=no`, `50/50 = 0%` loss both ways) and covered in `tests/test_tunnels_and_nodes.py` + `python .agents/scripts/verify-all.py`.
