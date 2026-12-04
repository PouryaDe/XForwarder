---
name: tunnel-half-spoof
description: "Operational runbook and architectural specification for XForwarder Half-Spoof (stateless nftables white-IP spoofing) across GRE-FOU, IPIP-FOU, and TCP-TUN, including ECMP-RTT guard and stateful-firewall verification."
---

# Tunnel Half-Spoof Architecture & Verification Skill (XForwarder)

Use this skill when designing, configuring, auditing, or troubleshooting **Half-Spoof (نیم‌اسپوف)** on XForwarder tunnels (`GRE-FOU`, `IPIP-FOU`, and `TCP-TUN`).

---

## 1. Core Concept & White-IP Convention

In **Half-Spoof** mode, outbound traffic from **Iran → Kharej** uses genuine public IPv4 addresses (respecting Iran datacenter BCP38/uRPF egress checks), while return traffic **Kharej → Iran** rewrites its source IPv4 to an whitelisted/clean IPv4 (e.g., Iran academic/domestic block `194.225.152.<TUN_ID>`, `1..254`, such as `194.225.152.10` for tunnel ID `10`):

- **Iran node parameters:**
  - `LOCAL_SPOOF = <IRAN_REAL_IP>` (no outbound spoof rewrite)
  - `REMOTE_SPOOF = 194.225.152.<TUN_ID>` (rewrites incoming packets `ip saddr 194.225.152.<TUN_ID> -> ip saddr set <KHAREJ_REAL_IP>` in `prerouting`)
- **Kharej node parameters (automatically swapped by `core/tunnel_manager.py`):**
  - `LOCAL_SPOOF = 194.225.152.<TUN_ID>` (rewrites outgoing packets `ip saddr <KHAREJ_REAL_IP> -> ip saddr set 194.225.152.<TUN_ID>` in `postrouting`)
  - `REMOTE_SPOOF = <IRAN_REAL_IP>` (no inbound rewrite needed)

> Notice: `core/tunnel_manager.py` stores `local_spoof` = Iran Spoof IP and `remote_spoof` = Kharej Spoof IP, and automatically swaps (`ls <-> rs`) when emitting Kharej's `--local-spoof` / `--remote-spoof` CLI arguments. Passing `half_spoof: true` fills `local_spoof = iran_public_ip` and `remote_spoof = f"194.225.152.{tunnel_id}"`.

---

## 2. Kernel `nftables` Ruleset Pattern (Stateless & Isolated)

Every spoofed tunnel **must** isolate its rules in its own per-tunnel table (e.g. `table ip xfwd_tcptun_<id>_spoof`, `nft_fou_gre<id>`, `nft_fou_ipip<id>`) and never touch `table ip xfwd_orchestrator` or execute `nft flush ruleset`:

```nft
table ip xfwd_tcptun_<id>_spoof {
    chain prerouting {
        type filter hook prerouting priority -300; policy accept;
        # On Iran (DO_IN_SPOOF=1): match REMOTE_SPOOF -> restore REMOTE_REAL before conntrack (-200),
        # and also notrack unspoofed SYN-ACK/RST packets arriving from REMOTE_REAL.
        tcp sport <PORT> iifname "<IF_WAN>" ip saddr <REMOTE_SPOOF> ip daddr <LOCAL_REAL> ip saddr set <REMOTE_REAL> notrack
        tcp sport <PORT> iifname "<IF_WAN>" ip saddr <REMOTE_REAL> ip daddr <LOCAL_REAL> notrack
    }
    chain output {
        type filter hook output priority -300; policy accept;
        # Skip local conntrack so Linux NAT/conntrack never drops asymmetric return packets
        tcp dport <PORT> oifname "<IF_WAN>" ip saddr <LOCAL_REAL> ip daddr <REMOTE_REAL> notrack
    }
    # On Kharej (DO_OUT_SPOOF=1): rewrite outbound non-SYN/non-RST data packets before NIC TX
    # so stateful border firewalls do not drop asymmetric SYN-ACK during 3-way handshake or stream rotation.
    chain postrouting {
        type filter hook postrouting priority 300; policy accept;
        tcp sport <PORT> oifname "<IF_WAN>" ip saddr <LOCAL_REAL> ip daddr <REMOTE_REAL> tcp flags & (syn|rst) == 0 ip saddr set <LOCAL_SPOOF>
    }
}
```

### Mandatory Kernel & NIC Rules for Spoofed TCP/UDP
1. **`notrack` on both `prerouting` (`-300`) and `output` (`-300`)**: Without `notrack`, kernel `nf_conntrack` classifies spoofed replies as `INVALID` and drops them or fails reverse lookup.
2. **NIC TX Checksum Offload (`ethtool -K <IF_WAN> tx off`) on `DO_OUT_SPOOF=1` nodes**: Stateless `ip saddr set` in a `filter` hook updates the packet L4 pseudo-header; disabling `tx` checksum offload guarantees the kernel writes an exact valid TCP/UDP checksum on wire rather than relying on NIC `CHECKSUM_PARTIAL` offload.
3. **Teardown Hygiene**: Always attach an `ExecStopPost=-...down.sh` script and uninstall cleanup to `nft delete table ip <table_name>`.

---

## 3. Transport Compatibility & Firewall Caveat (Empirical Rule)

- **Stateless Transports (`GRE-FOU` / `IPIP-FOU`)**:
  - UDP/GRE/IPIP carry no 3-way handshake state. Verified live on Iran (`79.175.189.52`) ↔ Kharej (`206.71.158.26`) that Half-Spoof UDP packets (`src = 194.225.152.28 -> dst = 79.175.189.52`) traverse the international transit path and arrive cleanly on Iran `eth0`.
- **Stateful Transport (`TCP-TUN`)**:
  - Some Iranian international gateways / stateful DDoS scrubbers track TCP `SYN` → `SYN-ACK` 5-tuples at the border. If outbound `SYN` targets `KHAREJ_REAL` while returning `SYN-ACK` originates from `194.225.152.<ID>` (or even a different IP on the same `/24`), a stateful border firewall will drop the asymmetric `SYN-ACK` before it reaches Iran's `eth0`.
  - **Non-SYN Half-Spoof Mitigation (Default in `tunnels/TCP-TUN/tcptun.sh`)**: Using `tcp flags & (syn|rst) == 0` in `postrouting` keeps the 3-way handshake (`SYN`/`SYN-ACK`) symmetric on real IPs while spoofing all subsequent data/ACK return packets (`PSH/ACK`, `ACK`) to `LOCAL_SPOOF`, paired with real-IP `notrack` in Iran's `prerouting`. Verified live on `79.175.189.52` ↔ `206.71.158.26`: enables clean `--stream-ttl` rotation and `--ecmp-guard` without `SYN-SENT`/`SYN-RECV` stalls.
  - **Verification Procedure if transit drops even non-SYN spoofed packets:**
    1. Run `tcpdump -nn -i <WAN> tcp port <PORT>` on both Iran and Kharej.
    2. Inspect `nft list table ip xfwd_tcptun_<id>_spoof`: confirm `postrouting` increments on Kharej (`cksum ... (correct)`) and check whether `prerouting` (`REMOTE_SPOOF`) increments on Iran.
    3. If `prerouting` (`REMOTE_SPOOF`) on Iran stays at `0 packets` while Kharej `postrouting` transmits spoofed data packets, the transit border firewall enforces strict stateful return matching on all packets — disable `local_spoof`/`remote_spoof` on `TCP-TUN` and rely on `--obfs xor` + `--stream-ttl` + `--ecmp-guard 1` (or switch to `GRE-FOU` / `IPIP-FOU` with Half-Spoof).

---

## 4. `TCP-TUN` ECMP-RTT Guard & DPI Obfuscation Companion Controls

- **ECMP Slow-RTT Guard (`--ecmp-guard 1`, default)**: Samples kernel `TCP_INFO` (`tcpi_rtt`) per connected stream (`tcptun.c`); detects outlier slow ECMP legs (`rtt > best_rtt * 1.55 + 40ms`), avoids routing traffic onto them while healthy fast legs exist, and rotates only those outlier sockets onto fresh ephemeral source ports.
- **DPI Framing Obfuscation (`--obfs xor`)**: Prepends a 16-byte random nonce and XOR-whitens `"XMTUN2"`, PSK, length/seq headers, and inner IPv4 `0x45` headers via SplitMix64 directional keystreams without external crypto libraries.
