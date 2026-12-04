# Experience 034: Tunnel Half-Spoof White-IP Support and TCP-TUN ECMP-RTT Guard

**Date:** 2026-12-04  
**Category:** Networking & Security  
**Status:** Active  

---

## 1. Context & Motivation
1. On `TCP-TUN` (`tcptun28`, `79.175.189.52 <-> 206.71.158.26`), pings occasionally jumped from `~87 ms` to `~239–250 ms`.
2. In addition, operators need **Half-Spoof (نیم‌اسپوف)** support on `TCP-TUN` alongside `GRE-FOU` and `IPIP-FOU`, where Iran egress keeps Iran's real IPv4 while Kharej → Iran return packets use a white/whitelisted IPv4 derived from Tunnel ID (e.g. `194.225.152.<TUN_ID>`), plus optional lightweight DPI framing obfuscation (`--obfs xor`).

## 2. Root Cause / Core Dynamics
- **250 ms Ping Spikes on `TCP-TUN`:** Live `ss -tinp 'sport = :8443'` inspection on `206.71.158.26` proved that ~25% of ephemeral source ports (e.g. `33178`) hashed onto a `239.007 ms` transit ECMP/BGP leg while sibling source ports (`33166`, `33172`, `33174`) rode the `86.4–93.0 ms` leg. Because `handle_tun_read()` hashed flows across all active sockets regardless of RTT, pings periodically hit the slow leg.
- **Half-Spoof Mechanics & Stateful Firewall Behavior:** Live `tcpdump` verification proved `194.225.152.28 -> 79.175.189.52` over UDP passed cleanly onto Iran `eth0`, whereas asymmetric TCP `SYN-ACK` (even from neighbor `206.71.158.25`) was dropped at the border when `SYN` targeted `206.71.158.26`. Meanwhile, stateless `ip saddr set` in `nftables` required `ethtool -K <WAN> tx off` on the spoofing transmitter to avoid partial TCP checksum offload mismatches (`0x6810` vs `0xc324`).

## 3. Architecture & Solution Implemented
- **`tunnels/TCP-TUN/tcptun.c`:**
  - Added `--ecmp-guard <0|1>` (default `1`): `refresh_stream_rtts()` queries `TCP_INFO` (`tcpi_rtt`) on connected streams, tags outlier slow legs (`rtt > best_rtt * 1.55 + 40ms`) as `slow_ecmp`, routes traffic away from `slow_ecmp` streams whenever healthy fast streams exist, and gently rolls slow lanes onto fresh source ports (`ECMP_REROLL_COOLDOWN=4s`, max `6/min`).
  - Added `--obfs <none|xor>`: SplitMix64 per-connection directional keystream seeded by `PSK + 16-byte random nonce`, eliminating plaintext `"XMTUN2"` and `0x45` IPv4 headers on wire.
- **`tunnels/TCP-TUN/tcptun.sh` (`v1.2.0`) & Core Python/Web Wizard:**
  - Shared `_write_and_start_tcptun_service()` with `--local-spoof`, `--remote-spoof`, `--half-spoof` (`194.225.152.<TUN_ID>`), `--obfs`, `--ecmp-guard`, isolated `table ip xfwd_tcptun_<id>_spoof`, Non-SYN Half-Spoof (`tcp flags & (syn|rst) == 0` in `postrouting` so 3-way handshakes & `--stream-ttl` rotations stay symmetric while all data/ACK return packets spoof `LOCAL_SPOOF`), `notrack` hooks (including unspoofed `REMOTE_REAL` in Iran `prerouting`), `nft -c -f -` pre-validation, `tx off` offload guard, and `tcptun-down-<id>.sh` cleanup.
  - Added `half_spoof`, `local_spoof`, `remote_spoof`, `obfs`, `ecmp_guard` validation, discovery, `pair_discovered_tunnels` propagation, `_parse_tunnel_action_spec` / `_collect_rebuild_cfg` Rebuild overrides (including explicit `""` spoof clear), and Create Wizard + Rebuild Modal auto-fill controls (`btnWizHalfSpoof`, `btnRebHalfSpoof`, `btnRebClearSpoof`, `rebTcpTunGroup`) across [tunnel_manager.py](file:///c:/Users/Lion/Desktop/Projects/Forward-Manager/core/tunnel_manager.py), [tunnel_discovery.py](file:///c:/Users/Lion/Desktop/Projects/Forward-Manager/core/tunnel_discovery.py), [index.html](file:///c:/Users/Lion/Desktop/Projects/Forward-Manager/web/index.html), [tunnels.js](file:///c:/Users/Lion/Desktop/Projects/Forward-Manager/web/js/modules/tunnels.js), and [i18n.js](file:///c:/Users/Lion/Desktop/Projects/Forward-Manager/web/js/modules/i18n.js).
- **Documented Knowledge:** Added dedicated skill [tunnel-half-spoof](file:///c:/Users/Lion/Desktop/Projects/Forward-Manager/.agents/skills/tunnel-half-spoof/SKILL.md).

## 4. Invariants & Rules for AI Agents
- **Rule 1:** Never drop or reroll `slow_ecmp` unless at least one faster healthy stream (`fast_cnt >= 1`) exists, avoiding disconnect loops during network-wide latency spikes.
- **Rule 2:** Any tunnel using `ip saddr set` Half-Spoof MUST use isolated `table ip xfwd_tcptun_<id>_spoof`, `notrack` on both `prerouting`/`output` priority `-300`, `ethtool -K <WAN> tx off` on `DO_OUT_SPOOF=1`, and clean teardown via `ExecStopPost` + `uninstall`.
- **Rule 3:** `TCP-TUN` Half-Spoof keeps `SYN`/`SYN-ACK` and `RST` unspoofed via `tcp flags & (syn|rst) == 0` in `postrouting` (paired with `REMOTE_REAL notrack` in Iran `prerouting`); if a transit border firewall still drops spoofed data packets (`PSH/ACK` counter stays `0` on Iran `prerouting`), disable spoof on TCP and use `--obfs xor` + `--stream-ttl` + `--ecmp-guard 1` (or `GRE-FOU` / `IPIP-FOU` Half-Spoof).

## 5. Verification & Testing
- Unit & static checks in `tests/test_tunnels_and_nodes.py`, `python -B .agents/scripts/check_c_syntax.py --debug`, and `python .agents/scripts/verify-all.py`.
- Live verification on `tcptun28` (`79.175.189.52 <-> 206.71.158.26`, `--obfs xor`, `--ecmp-guard 1`, `--streams 4`, `--stream-ttl 12`, Half-Spoof `194.225.152.28`): Non-SYN Half-Spoof eliminated `SYN-SENT`/`SYN-RECV` stalls during `--stream-ttl 12` rotation, reduced tunnel ping from `234.5 ms` (`40%` loss) to `91.5 ms` (`0%` loss, `mdev = 0.257 ms`), and passed `>99%` of return packets under `194.225.152.28`.
