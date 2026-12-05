# Experience 036: Backhaul TUN IPX Zero-Alloc Optimization and DPI Kernel RST Guard

**Date:** 2026-12-05  
**Category:** networking  
**Status:** Active  

---

## 1. Context & Motivation
Integrating the independent Go Backhaul core (`tunnels/BACKHAUL/`) into XForwarder (`TUN/IPX` with `udp|tcp|icmp|ipip|gre|bip` + spoof and `TUN/TCP`) exposed two major operational issues under high-throughput relay workloads and DPI filtering:
1. High CPU and GC pressure caused by per-packet heap allocations, double AES-GCM record framing in `TUN/TCP`, `crypto/rand.Read` per IPX frame, and unconditional `poll()` before `Recvfrom()`.
2. Linux kernel emitting unsolicited 1:1 `TCP RST` / `ICMP Port Unreachable` responses when `AF_PACKET` taps raw IPX `tcp`/`udp` carrier packets while no local kernel socket is bound on that port.

## 2. Root Cause / Core Dynamics
- **IPX Hot Path:** `EncodePacket`, `Codec.Encode`, `transportChecksum`, and `carrier.ReadFrame` allocated ~8 slices per packet and invoked `crypto/rand` twice per TX packet. `carrier.wait` ran `poll()` prior to every `Recvfrom()`.
- **TUN/TCP Hot Path:** `wire.WriteFrame` issued 2 separate `Write()` calls (`[2B len]` + `[payload]`) into `recordConn.writeRecord()`, which each allocated and encrypted separately (4 TCP syscalls + 2 AES-GCM seals per TUN packet).
- **DPI RST Signature:** `AF_PACKET` taps packets at `netif_receive_skb` before Netfilter hooks. Without dropping the matched raw carrier tuple in Netfilter `input`, the kernel stack responds with RST/ICMP-unreachable for every incoming IPX packet.

## 3. Architecture & Solution Implemented
- **Zero-Alloc Data Plane:** Added `EncodeSingleInto` / `DecodePacketInto` (`internal/ipx/frame.go`), `EncodeInto` + streaming `transportChecksum` (`internal/ipx/packet.go`), non-blocking `ReadFrameInto` trying `Recvfrom` before `poll()` (`internal/ipx/socket_linux.go`), single-write `WriteFrame` + reusable `recordConn` TX/RX buffers (`internal/wire/wire.go`), and `sync.Pool` TUN buffers (`internal/core/core.go`).
- **Isolated DPI Guard:** `tunnels/BACKHAUL/backhaul.sh` installs an isolated `table ip xfwd_bh_<id>` (`prerouting notrack` + `input drop` scoped strictly to `(expected_src, local_real, proto, port)`) for IPX `tcp`/`udp` profiles and removes it cleanly on `uninstall`.
- **Full Panel Integration:** Registered `backhaul` (`bh<ID>`, `10.90.<ID>.0/30`, `backhaul-bh-<ID>.service`) across `tunnel_discovery.py`, `tunnel_manager.py`, `ssh_nodes.py`, `web/index.html`, `web/js/modules/tunnels.js`, and `tunnels_canvas.js`.

## 4. Invariants & Rules for AI Agents
- Never bundle prebuilt binary `.tar.gz` blobs inside `tunnels/BACKHAUL/`; keep Go source unpacked (`cmd/`, `internal/`, `go.mod`, `go.sum`) and compile for host arch via `backhaul.sh`.
- Always normalize tokens `< 16` bytes for `TUN/TCP` (`wire.Handshake` enforces `16..4096` bytes) and reject/clear raw IP spoof when `encapsulation == "tcp"`.
- Keep `table ip xfwd_bh_<id>` strictly isolated and never touch `table ip xfwd_orchestrator` or execute `nft flush ruleset`.

## 5. Verification & Testing
- `tests/test_tunnels_and_nodes.py` (`TestBackhaulProtocol`) validates registry/files, install commands, spoof-on-TCP rejection, discovery pairing (`encapsulation`/`ipx_profile`), parameter recommendations, and `BH_UP` diagnostics.
- Run `python .agents/scripts/verify-all.py` after changes.
