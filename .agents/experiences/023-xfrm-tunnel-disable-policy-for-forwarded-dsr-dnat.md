# Experience 023: XFRM Tunnel disable_policy for Forwarded DSR DNAT

**Date:** 2026-11-28  
**Category:** Networking  
**Status:** Active  

---

## 1. Context & Motivation
When forwarding UDP (or TCP) traffic through an IPsec XFRM tunnel interface (`esp6`, `xfrm0`) using `nftables_dsr` on the Iran ingress server and `nftables_dsr_relay` on the intermediate relay server, packets arrived on the relay's `esp6` interface and matched `raw_prerouting` and `prerouting` (`dnat to <exit_target>`), yet vanished silently before reaching `chain forward` or `eth0`.

## 2. Root Cause / Core Dynamics
- Traffic decrypted from an XFRM interface retains its kernel XFRM `secpath` (`skb->sp`).
- In `nftables_dsr_direct` (TCP with HAProxy), `ip daddr` remains the tunnel IP (`10.87.6.2`), so local delivery (`XFRM_POLICY_IN`) matches the StrongSwan child SA `local_ts = 10.87.6.2/32`.
- In `nftables_dsr_relay` (required for stateless/UDP forwarding), `raw_prerouting` rewrites `ip daddr` to `spoof_ip` and `prerouting` DNATs it to the remote exit IP (`<exit_target>`), routing the packet into `ip_forward()`.
- With the Linux default `net.ipv4.conf.<xfrm_iface>.disable_policy = 0`, `ip_forward()` runs `__xfrm_policy_check(XFRM_POLICY_FWD)` against the rewritten destination IP. Because `<exit_target>` does not match `local_ts` (`10.87.6.2/32`), the kernel increments `XfrmInNoPols` and drops 100% of forwarded packets.

## 3. Architecture & Solution Implemented
- Added `_detect_xfrm_ifaces(target_ifaces, proc_net_conf_dir)` in `core/firewall.py` to detect XFRM interfaces by prefix (`esp*`, `xfrm*`) and dynamically via `ip -o link show type xfrm` (bounded 2s timeout, validated with `IFACE_NAME_REGEX`).
- Updated `ensure_dsr_sysctl()` in `core/firewall.py` to persist and apply `net.ipv4.conf.<iface>.disable_policy=1` (and `net.ipv6.conf.<iface>.disable_policy=1` when the IPv6 sysctl exists) inside `/etc/sysctl.d/99-xforwarder-dsr.conf`.
- Inbound ESP decapsulation (`xfrm_rcv` + `if_id` + SA authentication) and outbound XFRM encryption (`xfrmi_xmit2` -> `xfrm_lookup_with_ifid`) continue functioning unaffected.

## 4. Invariants & Rules for AI Agents
- **Never set `disable_policy=1` on `all`, `default`, or WAN interfaces (`eth0`, `ens33`):** Restrict `disable_policy=1` strictly to virtual XFRM/ESP tunnel interfaces.
- **Normalize `proc_net_conf_dir`:** Always apply `os.path.normpath()` before resolving the parent `/proc/sys/net` directory for sibling IPv6 `disable_policy` checks.
- **No external dependencies:** Keep XFRM detection purely in Python stdlib + optional `ip` CLI lookup with safe fallback.

## 5. Verification & Testing
- Run `python -m unittest tests/test_nftables_dsr.py` (covers `test_dsr_sysctl_persistence_pmtu_icmp_and_symmetric_mss` and `test_xfrm_iface_detection_and_disable_policy_edge_cases`).
- Run `python .agents/scripts/verify-all.py`.
- On Linux hosts with active XFRM tunnels (`esp6`), verify `/proc/net/xfrm_stat` `XfrmInNoPols` remains constant while `nftables_dsr_relay` forwards packets to the exit target.
