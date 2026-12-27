# NONE-TUN (`tunnels/NONE-TUN/`)

Zero-dependency Go implementation of the **Raw IPX + Symmetric IP Spoofing + Multi-Queue TUN** tunnel architecture (`nonetunnel`).

## Key Features
- **Zero External Go Dependencies**: Pure Go standard library (`syscall`, `net`, `crypto/aes`, `crypto/cipher`, `crypto/hmac`, `crypto/sha256`), builds completely offline (`CGO_ENABLED=0`) on `linux/amd64` and `linux/arm64`.
- **Zero-Overhead Raw IPX Modes (`enable_encryption = false`)**: Inner IPv4/IPv6 packets sit directly inside raw IPv4 + `tcp` (`443->443`, `PSH+ACK`, `win=14600`), `udp`, `icmp`, `ipip` (Proto 4), `gre` (Proto 47), or `bip` (Proto 58) headers (0 bytes extra framing overhead in `ipip`/`bip`, 20B in `tcp`).
- **Optional PBKDF2 + AEAD Mode (`enable_encryption = true`)**: PBKDF2-HMAC-SHA256 key derivation (100,000 iterations, salt `"bifrost-udp-crypto-v1"`) with `aes-256-gcm`, `aes-128-gcm`, or `chacha20-poly1305` using an 8-byte counter nonce + AAD (`8B counter || AEAD`, 24B overhead).
- **Optional `[ports]` Forwarder**: Supports `nonet`/`backhaul` userspace TCP/UDP relay and `iptables` DNAT when `ports.mapping` is populated.
- **High-Throughput Data Plane**:
  - **TX**: Coalesced batch TX worker (`batch_size=64`, `batch_timeout_ms=2`) using Linux `SYS_SENDMMSG` over `AF_INET` / `SOCK_RAW` (`IPPROTO_RAW` + `IP_HDRINCL=1`) bound to `listen_ip` and the WAN interface.
  - **RX**: `AF_PACKET` (`SOCK_DGRAM`) with socket-local kernel BPF filter (`ip.proto`, `ip.src == spoof_dst_ip`, `ip.dst == listen_ip`) and `TPACKET_V2`/`TPACKET_V3` (`lowlatency`, `balanced`, `fast`, `capture`) mmap ring buffer with graceful ENOMEM step-down and `Recvfrom` fallback.
  - **TUN**: Multi-queue `/dev/net/tun` (`IFF_TUN | IFF_NO_PI | IFF_MULTI_QUEUE`) scaled to CPU cores.
- **Symmetric IP Spoofing & Kernel RST Guard**: Isolated `table ip xfwd_nonet_<id>` nftables rules (`notrack`, `input drop` on carrier flow, and `output tcp flags & rst == rst drop` to `spoof_dst_ip`) prevent kernel RST backscatter and conntrack pollution.
- **In-Tunnel UDP Health Monitor**: Periodic UDP heartbeat over the TUN interface (`health_port`, default `53`).

## Prebuilt Binaries & Standalone Build
Prebuilt static (`CGO_ENABLED=0`) Linux binaries for `amd64` (`nonetunnel-linux-amd64`) and `arm64` (`nonetunnel-linux-arm64`) are included in this directory alongside `.nonetunnel.src.sha256`, so `nonetun.sh` installs offline without requiring Go to be installed on the server (pass `--build-from-source` to force recompilation from source).

```bash
# Build static Linux binary manually (optional; nonetun.sh installs prebuilt or compiles automatically)
cd tunnels/NONE-TUN
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -buildvcs=false -ldflags='-s -w -buildid=' -o /usr/local/bin/nonetunnel ./cmd/nonetunnel

# Interactive CLI manager
sudo bash tunnels/NONE-TUN/nonetun.sh
```
