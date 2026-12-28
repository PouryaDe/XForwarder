# XForwarder Architectural Experiences Catalog

Records of architectural decisions, critical invariants, and lessons learned during development.

| # | Title | Category | Date |
| :- | :--- | :--- | :--- |
| `001` | [Zero-Collision HAProxy and NFTables Failover](001-zero-collision-haproxy-nftables-failover.md) | `Networking & Architecture` | 2026-10-18 |
| `002` | [Atomic File Persistence and Tmp Renaming](002-atomic-file-persistence-and-tmp-renaming.md) | `Reliability & Concurrency` | 2026-10-18 |
| `003` | [Native Python Zero-Dependency Web Server](003-native-python-zero-dependency-web-server.md) | `Architecture & Footprint` | 2026-10-18 |
| `004` | [Backward Compatibility and Automated Schema Migrations](004-backward-compatibility-and-schema-migrations.md) | `Reliability & Upgrades` | 2026-10-18 |
| `005` | [PBKDF2 Salted Auth and Adaptive Rate Limiting](005-pbkdf2-salted-auth-and-adaptive-rate-limiting.md) | `security` | 2026-10-18 |
| `006` | [Host Subsystem Inspection and Drag-Drop Priority Reordering](006-host-subsystem-inspection-and-drag-drop-priorities.md) | `Networking & UI` | 2026-10-19 |
| `007` | [Fix HAProxy Silent Drop and State Wipeout](007-fix-haproxy-silent-drop-and-state-wipeout.md) | `Networking` | 2026-10-19 |
| `008` | [Full-Stack Performance Optimization & Fast IPC](008-full-stack-performance-and-fast-ipc.md) | `Performance & IPC` | 2026-10-20 |
| `009` | [Fast Failover, Multi-Metric Evaluation & Anti-Flapping](009-fast-failover-multi-metric-and-anti-flapping.md) | `Routing & Resilience` | 2026-10-21 |
| `010` | [Decoupled In-Panel System Updates and Reconnect Flow](010-decoupled-in-panel-system-updates-and-reconnect-flow.md) | `Architecture` | 2026-10-22 |
| `011` | [NFTables Active Rules Auto-Discovery and Deconfliction](011-nftables-active-rules-auto-discovery-and-deconfliction.md) | `Firewall & Architecture` | 2026-10-22 |
| `012` | [Kernel Zero-Copy Splicing, BBR Network Tuning, and Session Timeout Optimization](012-kernel-zero-copy-splicing-bbr-network-tuning-and-session-timeout-optimization.md) | `Performance & Networking` | 2026-10-22 |
| `013` | [Two-Tier Intelligent Route Switching & Jitter Monitoring](013-two-tier-intelligent-route-switching-and-jitter-monitoring.md) | `Routing & Quality Engine` | 2026-10-23 |
| `014` | [Per-Port and Per-Tunnel Traffic Accounting & Delta Engine](014-per-port-and-per-tunnel-traffic-accounting-and-delta-engine.md) | `Accounting & Bandwidth` | 2026-10-24 |
| `015` | [Intermediate Relay Subsystem & Primary Anchor Failover](015-intermediate-relay-subsystem-and-primary-anchor-failover.md) | `Networking & Architecture` | 2026-10-27 |
| `016` | [Fix Window Expiration Loop and Switch Decision Logging](016-fix-window-expiration-loop-and-switch-decision-logging.md) | `Routing & Quality Engine` | 2026-10-27 |
| `017` | [Resilient Failover and Non-Disruptive Failback](017-resilient-failover-and-non-disruptive-failback.md) | `Routing` | 2026-10-28 |
| `018` | [Post-Sync UDP Conntrack Flushing and Boundary Cleanup](018-post-sync-udp-conntrack-flushing-and-boundary-cleanup.md) | `Networking & Reliability` | 2026-11-16 |
| `019` | [Health-Aware Load Balancing for NFTables & Nginx Pools](019-health-aware-load-balancing-nftables-nginx.md) | `Architecture & Networking` | 2026-11-24 |
| `020` | [O1 NFTables Maps VMaps and Kernel Qdisc Tuning](020-o1-nftables-maps-vmaps-and-kernel-qdisc-tuning.md) | `Performance & Networking` | 2026-11-24 |
| `021` | [DSR Direct Kernel Route Self-Healing and ESP Tunnel Stability](021-dsr-direct-kernel-route-self-healing-and-esp-tunnel-stability.md) | `Networking` | 2026-11-27 |
| `022` | [Heterogeneous Multi-Port Bulk Edit and Dry-Run Preflight](022-heterogeneous-multi-port-bulk-edit.md) | `Architecture & UI` | 2026-11-28 |
| `023` | [XFRM Tunnel disable_policy for Forwarded DSR DNAT](023-xfrm-tunnel-disable-policy-for-forwarded-dsr-dnat.md) | `Networking` | 2026-11-28 |
| `024` | [ESP-in-UDP Default Encapsulation & Remote Optimize Script Sync](024-esp-in-udp-default-and-remote-optimize-sync.md) | `Networking` | 2026-11-29 |
| `025` | [ESP XFRM Interface Offload Isolation and Scoped Optimize ID Filtering](025-esp-xfrm-interface-offload-isolation-and-scoped-optimize-id-filtering.md) | `Networking` | 2026-11-29 |
| `026` | [Per-Path UDP-4500 Throttling vs Host Offload Drops & Self-Healing ESP Optimize](026-esp-udp4500-throttling-raw-esp-and-auto-remediation.md) | `Networking & Tunnel Automation` | 2026-11-29 |
| `027` | [DSR Return-Path Saturation, Per-Interface RPS/Offloads, and Dual ESP Transport Throttling](027-dsr-return-path-saturation-per-interface-rpsoffloads-and-dual-esp-transport-throttling.md) | `Networking` | 2026-11-29 |
| `028` | [ESP Sibling IKE Port Protection and Optimize Alignment](028-esp-sibling-ike-port-protection-and-optimize-alignment.md) | `Networking` | 2026-12-01 |
| `029` | [DSR Exit Transparent Bind and HAProxy StartLimit Recovery](029-dsr-exit-transparent-bind-and-haproxy-startlimit-recovery.md) | `Networking & Reliability` | 2026-12-02 |
| `030` | [ESP Stateless Portmap Checksum Guard and Login Modal Cleanup](030-esp-stateless-portmap-checksum-guard-and-login-modal-cleanup.md) | `Networking` | 2026-12-03 |
| `031` | [DSR Direct 3-Hop Hybrid UDP Probe and Exit Target Metrics](031-dsr-direct-3-hop-hybrid-udp-probe-and-exit-target-metrics.md) | `Networking & Routing` | 2026-12-03 |
| `032` | [Resilient Tunnel Job Polling and ESP Deployment Error Handling](032-resilient-tunnel-job-polling-and-esp-deployment-error-handling.md) | `Networking & UI` | 2026-12-03 |
| `033` | [TCP-TUN Batched TX, Cached EPOLLOUT, and Make-Before-Break Stream TTL](033-tcp-tun-batched-tx-cached-epollout-and-make-before-break-stream-ttl.md) | `Performance & Networking` | 2026-12-04 |
| `034` | [Tunnel Half-Spoof White-IP Support and TCP-TUN ECMP-RTT Guard](034-tunnel-half-spoof-white-ip-support-and-tcp-tun-ecmp-rtt-guard.md) | `Networking & Security` | 2026-12-04 |
| `035` | [ESP Pmap IP Scoping and TCP-TUN RX Watchdog](035-esp-pmap-ip-scoping-and-tcp-tun-rx-watchdog.md) | `Networking` | 2026-12-04 |
| `036` | [Backhaul TUN IPX Zero-Alloc Optimization and DPI Kernel RST Guard](036-backhaul-tun-ipx-zero-alloc-optimization-and-dpi-kernel-rst-guard.md) | `networking` | 2026-12-05 |
| `037` | [Kernel TCP Memory Pressure Tuning and ESP Reverse Rebuild](037-kernel-tcp-memory-pressure-tuning-and-esp-reverse-rebuild.md) | `Networking` | 2026-12-05 |
| `038` | [Go Toolchain Auto-Upgrade and Backhaul Topology Metadata](038-go-toolchain-auto-upgrade-and-backhaul-topology-metadata.md) | `Networking & Tunnel Automation` | 2026-12-07 |
| `039` | [XHTTP-SPLIT Kharej Download TLS Certificate & REALITY Split Port Resolution](039-xhttp-split-kharej-download-tls-certificate-reality-split-port-resolution.md) | `Networking` | 2026-12-13 |
| `040` | [DSR PMTUD Blackhole, Mobile MTU Probing MSS Collapse, and Update Self-Healing](040-dsr-pmtud-blackhole-mobile-mtu-probing-mss-collapse-and-update-self-healing.md) | `Networking` | 2026-12-16 |
| `041` | [DSR Exit Kernel TC eBPF Data Plane and Host Endian Flags](041-dsr-exit-kernel-tc-ebpf-data-plane-and-host-endian-flags.md) | `Networking & Kernel` | 2026-12-28 |
