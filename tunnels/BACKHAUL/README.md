# Backhaul Tunnel (`tunnels/BACKHAUL/`)

XForwarder integration for the open-source Go **Backhaul** core (`cmd/backhaul` + `internal/`), supporting:
- **TUN over IPX** (`udp`, `tcp`, `icmp`, `ipip`, `gre`, `bip` raw IPv4 profiles with AES-256-GCM encryption and optional `spoof_src_ip` / `spoof_dst_ip`)
- **TUN over TCP** (authenticated `BHC4` TCP stream)
- **TCP Port Forwarding** (CLI mode)

## Source Layout
- `cmd/backhaul/main.go`: Core entry point (`-c`, `-check`, `-version`)
- `internal/config/`: TOML/JSON configuration loader & validator
- `internal/core/`: TCP/TUN/UDP forwarding engine
- `internal/ipx/`: Raw IPv4 carrier profiles (`udp`, `tcp`, `icmp`, `ipip`, `gre`, `bip`), AES-256-GCM framing & spoof support
- `internal/tun/`: Linux `/dev/net/tun` multi-queue device & route manager
- `internal/transport/` & `internal/wire/`: TCP/WebSocket/SMUX/TLS transport & `BHC4` wire protocol
- `backhaul.sh`: XForwarder CLI & panel orchestrator (automatically compiles from Go source for the host CPU architecture with `.backhaul.sha256` source-change detection)

## Standalone CLI Usage
```bash
sudo bash tunnels/BACKHAUL/backhaul.sh
```
