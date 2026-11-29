# Experience 025: ESP XFRM Interface Offload Isolation and Scoped Optimize ID Filtering

**Date:** 2026-11-29
**Category:** Networking
**Status:** Active

---

## 1. Context & Motivation
On an active production relay pair (`109.122.251.102` <-> `92.246.89.241`) running `ESP-Direct (XFRM)` (`esp3` at ~25 Mbps / ~12.8k pps), XForwarder reported 36–42% packet loss and `crit loss` while the Kharej inbound XFRM `anti-replay` bitmap showed periodic 30–65 packet blackout bursts (`00000000`). Additionally, clicking **Optimize** on `primary` failed with `/opt/xforwarder/tunnels/ESP-Direct/esp-tunnel.sh: No such file or directory` on hosts upgraded from `v1.11.0`, and `esp-tunnel.sh --action optimize --id 3` upgraded every ESP tunnel on the host instead of scoping to ID `3`.

## 2. Root Cause / Core Dynamics
- **Virtual `xfrm` Offloads (`tso`/`gso`/`gro`):** Unlike `GRE-FOU` (`fou.sh`) and `IPIP-FOU` (`ipip-fou.sh`), `esp-tunnel.sh` left `tso on gso on gro on` active on the `espN` XFRM virtual interface, and legacy `ipip6-up.sh` re-enabled `gro on` on the WAN NIC (`ens33`). Aggregated super-packets hitting ESP-in-UDP encapsulation caused oversized/bursty packet trains that triggered upstream micro-burst drops (42% -> 2% loss in `state.json` and 42% -> 8% in `metrics.db` immediately after disabling `tso/gso/gro` on `esp3` and `gro off` on `ens33`).
- **Stale Multi-SA & Pre-v1.1.2 Mismatch:** Hosts updated from `v1.11.0` lacked `/opt/xforwarder/tunnels/`, leaving older `v1.0.0` `esp-tun-N.conf` units (`replay-window 32`, no `unique = replace`) with multiple stale parallel `CHILD_SA`s and `XfrmInStateSeqError` drops.
- **Unscoped `--upgrade`:** `do_upgrade_tunnels()` in `tunnels/ESP-Direct/esp-tunnel.sh` ignored `CLI_ID` (`--id`), causing targeted `optimize --id N` calls to re-configure unrelated ESP tunnels on the same server.

## 3. Architecture & Solution Implemented
- Updated `tunnels/ESP-Direct/esp-tunnel.sh` (`v1.1.3`):
  - `generate_esp_up()` now runs `ethtool -K "${TUN_IF}" tso off gso off gro off` on the XFRM interface.
  - `apply_live_nic_tuning()` applies the Golden NIC Offload profile (`tso on gso on gro off`, `tx-udp_tnl-segmentation off`, `tx-udp_tnl-csum-segmentation off`) on `${if_wan}`.
  - `do_upgrade_tunnels()` filters by `CLI_ID` when `--id <1-254>` is provided, falling back to `get_all_tunnel_ids` only when no `--id` is specified.
- Added assertions in `tests/test_tunnels_and_nodes.py` covering `espN` offload disabling and `--id` scoping.

## 4. Invariants & Rules for AI Agents
- **Disable Offloads on Virtual Tunnel Devices:** Always enforce `ethtool -K "${TUN_IF}" tso off gso off gro off` in all `tunnels/` up-scripts, including `espN` XFRM devices.
- **Respect `--id` in Lifecycle Actions:** Every tunnel script's `--action optimize|upgrade` handler must scope to `CLI_ID` when `--id` is passed so optimizing one tunnel never alters unrelated tunnels' `encap` or SAs.
- **LF Line Endings:** Preserve `\n` line endings on all `tunnels/**/*.sh` scripts.

## 5. Verification & Testing
- Run `python -m unittest tests/test_tunnels_and_nodes.py` and `python .agents/scripts/verify-all.py`.
- Run `bash -n tunnels/ESP-Direct/esp-tunnel.sh` on Linux/WSL.
