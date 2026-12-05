---
trigger: model_decision
always_on: false
description: Kernel networking, NFTables table isolation, HAProxy configuration, NIC offload tuning, and tunnel interface discovery standards. Load when modifying firewall, proxy generation, or network scripts.
---

# Networking & Kernel Standards (XForwarder)

## 1. Table Isolation in NFTables
All DNAT routing managed by XForwarder must strictly reside inside the dedicated table:
`table ip xfwd_orchestrator`

- **Do Not Flush System Tables**: Never execute `nft flush ruleset`. Only delete and rebuild `table ip xfwd_orchestrator`.
- **Pre-Validation**: Always validate generated NFT rules using syntax dry-run before applying:
  ```bash
  nft -c -f - < generated_rules.nft
  ```
- **Masquerading Interface Masks**: The postrouting chain masquerades outbound traffic on recognized tunnel interfaces:
  `oifname { "gre*", "ipip*", "ftcp*", "awg*", "gnv*", "vxlan*", "wg*", "tun*" } masquerade`
- **TCP MSS Clamping & `syn_mss` Subchain**: Standard forward chains clamp TCP MSS via `tcp flags syn tcp option maxseg size set rt mtu`; when DSR `dsr_mss_rules` are present, MSS rules are isolated into `chain syn_mss` jumped via `tcp flags & (syn|rst) == syn jump syn_mss` so 99% of established packets skip per-target MSS evaluation.
- **O(1) NFTables `map` / `vmap` & Zero-Hook Empty IPv6 Table**: `generate_nftables_ruleset()` groups multi-port 1:1 rules by `(iif_clause, daddr_clause, has_notrack)` into O(1) `tcp`/`udp dport` `map`s (using separate `@raw_nt_set_*` for `notrack` rules and avoiding `th`/`dnat ip to` for `nftables >= 0.9.3` compatibility, with automatic `nft -c -f` linear fallback) and replaces single-port `forward` counters with `vmap_in`/`vmap_out` while keeping `cnt_in_<port>`/`cnt_out_<port>` names intact. When `table ip6 xfwd_orchestrator` has zero active IPv6 rules, Netfilter hook chains are omitted (retaining counters only).
- **NFTables-Only Port Ranges (`port_range`) & Excluded Ports (`excluded_ports` / `!= { ... }`)**:
  - Contiguous inbound/outbound port ranges (`start-end`) and wildcard excluded-port rules (`excluded_ports`, e.g., `!= { 22, 443, 1001 }`) are permitted exclusively on `nftables` destinations (`haproxy` and `nginx` forbid both). Outbound must either preserve ports 1:1 (`dnat to <ip>`, matching `port_range`) or target a single fixed port (`dnat to <ip>:<port>`).
  - Range traffic counters use `cnt_in_<start>_<end>` / `cnt_out_<start>_<end>`, wildcard `!=` rules use `cnt_in_1_excl` / `cnt_out_1_excl`, wide range flushes (>32 ports) skip per-port conntrack loops, and `nftables_parser.py` imports negated sets (`dport != { 22, 443, 1001 }`) as a single unified `excluded_ports` rule while tracking all merged TCP/UDP handles for atomic deactivation.
  - **Self-Lockout Protection (`{22, web.port}`)**: Wildcard `excluded_ports` rules dynamically merge `{22, web.port}` (`get_protected_ports(config)`) into kernel `dport != { ... }`, while explicit positive ranges split around protected ports (`split_port_interval_excluding`) during discovery/import and runtime `sync_firewall_and_proxies()` / `_apply_nftables()`. Dedicated rules on ports inside `excluded_ports` (e.g., `:443`) coexist cleanly via `rules_ports_overlap`.
- **NFTables Direct Server Return (`nftables_dsr` & `nftables_dsr_relay`)**:
  - `nftables_dsr` (Iran Ingress / Upload-Only): Emits `notrack ip/ip6 daddr set <target>` inside `chain raw_prerouting` (`priority raw`) in `table ip/ip6 xfwd_orchestrator` with `ct state { established, related, untracked } accept` in `chain forward`. Requires 1:1 port parity (no port translation) and skips `check_traffic_blackhole` since return traffic (`TX`) is intentionally zero.
  - `nftables_dsr_relay` (Spoof-Capable Relay): Restores `ip/ip6 daddr set <spoof_ip>` in `chain raw_prerouting` (stateful, no `notrack`), applies `dnat to <target>` in `chain prerouting`, applies `snat to <wan_ip>` (or `masquerade` fallback) in `chain postrouting`, and scopes `tcp option maxseg size set 1380` to the DSR exit target in `chain forward` so coexisting `nftables` DNAT rules retain `rt mtu`. Automatically enforces `net.ipv4.ip_forward=1`, `rp_filter=0`, and `disable_policy=1` on XFRM interfaces (`esp*`, `xfrm*`, `ip -o link show type xfrm`) via `ensure_dsr_sysctl()` so forwarded UDP/TCP DNAT traffic over IPsec XFRM tunnels is not dropped by `XfrmInNoPols`.

## 2. HAProxy Zero-Tunnel Relay
- **NFTables Load-Balanced Pools (`build_nft_lb_dnat_entries`)**: Standard `nftables` pools emit weighted kernel `map` (1:1 forwarding) or `vmap` + `chain xfwd_lb_<key>` subchains (when port translation or `port_range -> fixed_port` is active) inside `table ip/ip6 xfwd_orchestrator`. Selectors use `jhash ip saddr mod` (`ip_hash`), `numgen inc mod` (`round_robin`), or `numgen random mod` (`random`), strictly validate IPv4/IPv6 family consistency and port bounds (`1..65535`), and normalize weights via `normalize_lb_weights()`.
- **Nginx Stream Load-Balanced Pools (`build_nginx_lb_upstream`)**: Standard `nginx` pools emit sanitized `upstream xfwd_lb_<key> { ... }` blocks supporting `hash $remote_addr consistent;` (`ip_hash`), weighted round-robin, `least_conn;`, and `random two least_conn;` (`random`), appending `max_fails=2 fail_timeout=15s` per backend and stripping config delimiters (`;{}#\r\n`) on server directives.
- **Targeted Pool Conntrack Cleanup (`reply_src`)**: Pruning an active node from an LB pool flushes conntrack strictly for that failed backend's `reply_src` (`conntrack -D -f <ipv4|ipv6> -r <backend_ip>`) *after* syncing rules so healthy connections to surviving nodes remain untouched.
- **Config Path**: `/etc/haproxy/haproxy.cfg`
- **Protocol**: `mode tcp`, with TCP keepalives and appropriate timeouts (`timeout connect 5s`, `timeout client 1h`, `timeout server 1h`).
- **Worker Lifecycle Management**: The `global` section must enforce `hard-stop-after 2m` so old worker processes from previous reloads terminate cleanly after 2 minutes instead of lingering as zombie workers.
- **Proxy Protocol**: Clean raw TCP forwarding is the default. Backend servers receive `send-proxy-v2` ONLY when `proxy_protocol` is explicitly toggled on for that destination. Never hardcode `send-proxy-v2`.
- **Reloading Mechanism**: Use non-disruptive reload (`systemctl reload haproxy`) when active to preserve existing connections during rule updates. If inactive, start the service (`systemctl start haproxy`). Destructive `restart` fallback is strictly prohibited to prevent mass connection drops across all ports.

## 3. Kernel Forwarding Requirements
- Ensure `net.ipv4.ip_forward = 1` is persistently enabled via `/etc/sysctl.conf`.
- System nftables service should be disabled (`systemctl disable --now nftables`) to prevent boot-time flush conflicts with the dynamic orchestrator.

## 4. Topology & Interface Discovery Standards (`get_network_interfaces_info`)
- **Default Kernel Fallback Devices Excluded**: Never list Linux kernel template/fallback devices in `tunnel_interfaces`:
  `gre0`, `gretap0`, `erspan0`, `tunl0`, `sit0`, `ip6tnl0`, `ip6gre0`, `ip6erspan0`, `dummy0`, `teql0`.
- **Virtualization & Container Bridges Excluded**: Never list local container/hypervisor bridges:
  `docker*`, `veth*`, `virbr*`, `br-*`.
- **Unconfigured Inactive Devices Excluded**: Skip virtual interfaces that have no assigned local IP, no peer IP, and are in state `DOWN`.
- **Primary WAN Excluded from Tunnels**: Primary WAN interface (e.g. `eth0`) IPs are categorized strictly under `server_ips`, never under `tunnel_interfaces`.

## 5. Golden NIC Offload, Qdisc & NAPI Tuning Profile
- **Transmit Offloading (TSO/GSO on) & UDP Tunnel TSO Off**: Required for high-throughput HAProxy and proxy relays to delegate packet fragmentation to the NIC while disabling `tx-udp_tnl-segmentation` and `tx-udp_tnl-csum-segmentation` to prevent virtual/NIC checksum & GSO drops on FOU/UDP-encapsulated tunnels.
- **Generic Receive Offload (GRO off)**: Must remain disabled (`tso on gso on gro off`) on physical interfaces handling GRE or IPIP encapsulation to prevent silent MTU drops on super-packets.
- **Qdisc & NAPI Polling**: Set `tc qdisc replace dev <wan> root fq flow_limit 1000` (in `tune_network` and at daemon startup via `ensure_fq_qdisc`), `net.core.netdev_budget = 1200`, `net.core.netdev_budget_usecs = 8000`, `net.core.dev_weight = 128`, `net.core.netdev_max_backlog = 100000`, `net.ipv4.tcp_orphan_retries = 2`, RAM-scaled `net.ipv4.tcp_mem` (`25% / 37.5% / 50%` of 4KB RAM pages via `compute_tuning_profile`, strictly ordered `low < pressure < max`), and conntrack timeouts (`3600s` TCP established, `30s` UDP, `60s` UDP stream).

