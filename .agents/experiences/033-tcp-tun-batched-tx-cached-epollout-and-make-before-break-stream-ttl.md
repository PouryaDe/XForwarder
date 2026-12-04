# Experience 033: TCP-TUN Batched TX, Cached EPOLLOUT, and Make-Before-Break Stream TTL

**Date:** 2026-12-04  
**Category:** Performance & Networking  
**Status:** Active  

---

## 1. Context & Motivation
On Iran <-> Kharej paths where raw IP protocols (GRE/IPIP/ESP Proto-50) are dropped and per-5-tuple UDP flows hit sustained-flow transit policers (~18s / ~180 packets), `TCP-TUN` maintains `0%` packet loss. However, under default `--streams 8 --race 2/3` without syscall batching, per-packet `epoll_ctl(EPOLL_CTL_MOD)` toggles, `TCP_QUICKACK` `setsockopt` calls, and immediate per-packet `send()` syscalls inflated CPU usage. Additionally, `206.71.158.26` multi-IP routing showed `wan_ips` sorting could advertise a secondary high-latency `.10` address (`238.3ms`) ahead of the `.26` node host (`111.2ms`).

## 2. Root Cause / Core Dynamics
- **Syscall Overhead in `tcptun.c`:** `flush_tx()` unconditionally invoked `epoll_mod(..., EPOLLIN)` even when `EPOLLOUT` was not armed; `handle_tun_read()` flushed TCP sockets per packet rather than per epoll batch; and `handle_stream_read()` ran `setsockopt(TCP_QUICKACK)` on every `recv()`.
- **Per-Flow Policer Degradation vs Rotation Collisions:** Long-lived single-tuple streams hit upstream transit policers, while naive server-side `active_cnt > g_num_streams` immediate eviction during make-before-break client rotation could drain the wrong lane when `auth_seq` order differed from client lane numbers.
- **Stale Binary After Git Updates:** `tcptun.sh` skipped recompiling `/usr/local/bin/tcptun` whenever an older executable already existed.

## 3. Architecture & Solution Implemented
- **`tunnels/TCP-TUN/tcptun.c`:**
  - Added `epoll_out_armed` tracking via `set_epoll_out()`, avoiding redundant `epoll_ctl(EPOLL_CTL_MOD)` syscalls.
  - Added `TUN_BATCH_MAX=64` batch reading with a `dirty[]` mask in `handle_tun_read()` and immediate `ready_idx` compaction if any stream fails mid-batch (`flush_tx` error).
  - Removed hot-path `TCP_QUICKACK` syscalls and reset empty `tx_head/tx_tail` cursors directly without `memmove`.
  - Added optional `--stream-ttl <0-3600>` staggered make-before-break lane rotation (`start_stream_drain`, `SHUT_WR`, `DRAIN_GRACE_SECS=3`, `CONNECT_TIMEOUT_SECS=10`) paired with a 1-second server excess grace timer (`g_server_excess_since`) so client `FIN` closes the exact rotated lane without colliding on `auth_seq`.
  - Validated `1 <= g_port <= 65535` on startup and preserved exact `XMTUN2` wire compatibility.
- **`tunnels/TCP-TUN/tcptun.sh` (`v1.1.0`) & Core Python Orchestration:**
  - Added `${TCPTUN_BIN}.sha256` source tracking in `ensure_tcptun_binary()` and `optimize` auto-recompile/restart.
  - Added `--stream-ttl` / `stream_ttl` validation (rejecting booleans and out-of-range ints), discovery (`core/tunnel_discovery.py`), and rebuild preservation (`core/tunnel_manager.py`).
  - Kept `_pick_node_public_ipv4()` preferring configured node `host` over arbitrary `wan_ips` ordering.

## 4. Invariants & Rules for AI Agents
- **Rule 1:** Keep `tunnels/TCP-TUN/tcptun.c` warning-free under `gcc -O2 -Wall -Wextra -Werror` and maintain LF (`\n`) endings on all files in `tunnels/`.
- **Rule 2:** Keep `--stream-ttl` opt-in (`0` default) and preserve the `XMTUN2` auth frame format so upgrades remain 100% backward compatible.
- **Rule 3:** Never re-introduce `TCP_QUICKACK` `setsockopt` or unconditional `epoll_ctl(EPOLL_CTL_MOD)` inside `handle_stream_read()` / `flush_tx()` hot paths.

## 5. Verification & Testing
- Verified locally via `tests/test_tunnels_and_nodes.py` (`test_tcptun_stream_ttl_discovery_rebuild_and_edge_cases`) and `python .agents/scripts/verify-all.py`.
- Verified live on `79.175.189.52 <-> 206.71.158.26` (`tcptun28`, `--streams 4 --race 1 --race-small 2 --stream-ttl 12`): `350/350` & `150/150` pings (`0%` loss across 12s rotations), `134.49 Mbps` throughput, `1.3%` active / `0.1-0.2%` idle CPU, and `~2 MB` RSS.
