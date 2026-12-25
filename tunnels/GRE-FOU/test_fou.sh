#!/usr/bin/env bash
# Unit and edge-case test suite for Tunnels/GRE-FOU/fou.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FOU_SH="${SCRIPT_DIR}/fou.sh"

TMP_ROOT="$(mktemp -d)"
trap 'rm -rf "${TMP_ROOT}"' EXIT

PASS_COUNT=0
FAIL_COUNT=0

assert_eq() {
    local actual="$1" expected="$2" label="$3"
    if [ "$actual" = "$expected" ]; then
        PASS_COUNT=$((PASS_COUNT + 1))
        echo "  [PASS] ${label}"
    else
        FAIL_COUNT=$((FAIL_COUNT + 1))
        echo "  [FAIL] ${label}: expected='${expected}' actual='${actual}'" >&2
    fi
}

assert_ok() {
    local label="$1"
    shift
    if "$@"; then
        PASS_COUNT=$((PASS_COUNT + 1))
        echo "  [PASS] ${label}"
    else
        FAIL_COUNT=$((FAIL_COUNT + 1))
        echo "  [FAIL] ${label}" >&2
    fi
}

assert_fail() {
    local label="$1"
    shift
    if ! "$@"; then
        PASS_COUNT=$((PASS_COUNT + 1))
        echo "  [PASS] ${label}"
    else
        FAIL_COUNT=$((FAIL_COUNT + 1))
        echo "  [FAIL] ${label} (unexpectedly succeeded)" >&2
    fi
}

# Load functions without running check_root / main_menu
FUNCS_SH="${TMP_ROOT}/funcs.sh"
sed '/# ─── Entry Point/,$d' "${FOU_SH}" > "${FUNCS_SH}"
# shellcheck source=/dev/null
source "${FUNCS_SH}"

# Override paths for isolated testing
SCRIPTS_DIR="${TMP_ROOT}/bin"
SYSTEMD_DIR="${TMP_ROOT}/systemd"
STATE_DIR="${TMP_ROOT}/state"
MOCK_BIN="${TMP_ROOT}/mock_bin"
mkdir -p "${SCRIPTS_DIR}" "${SYSTEMD_DIR}" "${STATE_DIR}" "${MOCK_BIN}"

# Provide mock system binaries so tests are deterministic and side-effect free
export MOCK_SS_OUT=""
export MOCK_FOU_OUT=""
export MOCK_IP_ADDR_OUT=""
export MOCK_IP_ROUTE_OUT=""
export MOCK_IP_ROUTE_DEF=""
export MOCK_IP_LINK_OUT=""

cat > "${MOCK_BIN}/ss" << 'EOF'
#!/usr/bin/env bash
printf '%b' "${MOCK_SS_OUT:-}"
EOF

cat > "${MOCK_BIN}/ip" << 'EOF'
#!/usr/bin/env bash
if [ "${1:-}" = "fou" ] && [ "${2:-}" = "show" ]; then
    printf '%b' "${MOCK_FOU_OUT:-}"
    exit 0
elif [ "${1:-}" = "-o" ] && [ "${2:-}" = "-4" ] && [ "${3:-}" = "addr" ]; then
    printf '%b' "${MOCK_IP_ADDR_OUT:-}"
    exit 0
elif [ "${1:-}" = "-4" ] && [ "${2:-}" = "route" ]; then
    printf '%b' "${MOCK_IP_ROUTE_OUT:-}"
    exit 0
elif [ "${1:-}" = "route" ] && [ "${2:-}" = "show" ] && [ "${3:-}" = "default" ]; then
    printf '%b' "${MOCK_IP_ROUTE_DEF:-}"
    exit 0
elif [ "${1:-}" = "-o" ] && [ "${2:-}" = "link" ]; then
    printf '%b' "${MOCK_IP_LINK_OUT:-}"
    exit 0
fi
exit 0
EOF

chmod +x "${MOCK_BIN}/ss" "${MOCK_BIN}/ip"
export PATH="${MOCK_BIN}:${PATH}"

echo "=== 1. Validation & Parsing Helpers ==="
assert_ok "validate_ipv4 valid IP" validate_ipv4 "192.168.10.1"
assert_ok "validate_ipv4 boundary 0/255" validate_ipv4 "0.255.0.255"
assert_fail "validate_ipv4 rejects octet >255" validate_ipv4 "10.0.256.1"
assert_fail "validate_ipv4 rejects CIDR" validate_ipv4 "10.0.0.1/30"
assert_fail "validate_ipv4 rejects non-numeric" validate_ipv4 "10.0.a.1"

assert_ok "validate_subnet_prefix valid" validate_subnet_prefix "10.80.1"
assert_fail "validate_subnet_prefix rejects 4 octets" validate_subnet_prefix "10.80.1.0"
assert_fail "validate_subnet_prefix rejects >255" validate_subnet_prefix "10.300.1"

assert_eq "$(derive_remote_tun_from_local "10.80.1.1/30")" "10.80.1.2" "derive_remote_tun Iran -> Kharej"
assert_eq "$(derive_remote_tun_from_local "10.80.1.2/30")" "10.80.1.1" "derive_remote_tun Kharej -> Iran"
assert_eq "$(derive_remote_tun_from_local "")" "" "derive_remote_tun empty input returns empty"
assert_eq "$(derive_remote_tun_from_local "invalid")" "" "derive_remote_tun invalid input returns empty"

assert_eq "$(format_bytes 512)" "512 B" "format_bytes bytes"
assert_eq "$(format_bytes 2048)" "2.0 KB" "format_bytes KB"
assert_eq "$(format_bytes 10485760)" "10.0 MB" "format_bytes MB"
assert_eq "$(format_bytes 2147483648)" "2.00 GB" "format_bytes GB"
assert_eq "$(format_bytes bad)" "0 B" "format_bytes non-numeric fallback"

cat > "${SCRIPTS_DIR}/sample-up.sh" << 'EOF'
FOU_PORT="4500"
GRE_KEY='77' # inline comment
LOCAL_TUN="10.80.5.1/30"
EOF
assert_eq "$(extract_up_var "FOU_PORT" "${SCRIPTS_DIR}/sample-up.sh")" "4500" "extract_up_var double-quoted"
assert_eq "$(extract_up_var "GRE_KEY" "${SCRIPTS_DIR}/sample-up.sh")" "77" "extract_up_var single-quoted + comment"
assert_eq "$(extract_up_var "LOCAL_TUN" "${SCRIPTS_DIR}/sample-up.sh")" "10.80.5.1/30" "extract_up_var CIDR"
rm -f "${SCRIPTS_DIR}/sample-up.sh"

echo "=== 2. Subnet Collision & Cross-Protocol Isolation ==="
cat > "${SCRIPTS_DIR}/ipip1-up.sh" << 'EOF'
LOCAL_TUN="10.80.1.1/30"
FOU_PORT="4500"
EOF
TUN_IF="gre1"
assert_ok "is_tunnel_subnet_in_use detects cross-protocol collision (ipip1)" is_tunnel_subnet_in_use "10.80.1" "gre1"
assert_eq "$(find_free_tunnel_subnet "10.80" 1)" "10.80.2" "find_free_tunnel_subnet skips occupied 10.80.1 -> 10.80.2"
MOCK_IP_ROUTE_OUT="10.80.2.0/30 dev awg2 proto kernel scope link src 10.80.2.1\n"
assert_eq "$(find_free_tunnel_subnet "10.80" 1)" "10.80.3" "find_free_tunnel_subnet skips route-occupied 10.80.2 -> 10.80.3"
MOCK_IP_ROUTE_OUT=""
rm -f "${SCRIPTS_DIR}/ipip1-up.sh"

echo "=== 3. FOU Port Conflict & User-Space Exclusion ==="
# 4500 bound by xray (user-space), 500 bound by ipproto 4 (IPIP), 1194 bound by GUE -> should pick 3478
MOCK_SS_OUT='UNCONN 0 0 0.0.0.0:4500 0.0.0.0:* users:(("xray",pid=100,fd=3))\n'
MOCK_FOU_OUT="port 500 ipproto 4\nport 1194 gue\n"
assert_eq "$(get_default_fou_port 1 47)" "3478" "get_default_fou_port skips ss userspace, ipproto 4, and gue"

# Existing gre1 on 4500 MUST still be rejected if a user-space daemon grabbed 4500
cat > "${SCRIPTS_DIR}/gre1-up.sh" << 'EOF'
FOU_PORT="4500"
EOF
assert_eq "$(get_default_fou_port 1 47)" "3478" "get_default_fou_port rejects my_prev_port if user-space owns it"

# If 4500 is only bound by kernel FOU ipproto 47 for gre1, allow reuse
MOCK_SS_OUT='UNCONN 0 0 0.0.0.0:4500 0.0.0.0:*\n'
MOCK_FOU_OUT="port 4500 ipproto 47\n"
assert_eq "$(get_default_fou_port 1 47)" "4500" "get_default_fou_port reuses own kernel FOU ipproto 47 port"

# Existing tunnel on WireGuard-range port (51826) MUST NOT be reused as default
cat > "${SCRIPTS_DIR}/gre1-up.sh" << 'EOF'
FOU_PORT="51826"
EOF
MOCK_SS_OUT=""
MOCK_FOU_OUT=""
assert_eq "$(get_default_fou_port 1 47)" "1194" "get_default_fou_port refuses WireGuard-range my_prev_port (51826)"
rm -f "${SCRIPTS_DIR}/gre1-up.sh"

echo "=== 4. Default Interface Detection (with & without via) ==="
MOCK_IP_ROUTE_DEF="default dev eth9 proto static scope link\n"
assert_eq "$(detect_interface)" "eth9" "detect_interface handles 'default dev eth9' without via"
MOCK_IP_ROUTE_DEF="default via 192.0.2.1 dev ens33 proto dhcp\n"
assert_eq "$(detect_interface)" "ens33" "detect_interface handles 'default via ... dev ens33'"
MOCK_IP_ROUTE_DEF=""

echo "=== 5. Script Generation & Directional Spoofing (v2.4.0) ==="
# Case A: Bidirectional spoofing
TUNNEL_ID=1; TUN_IF="gre1"; IF_WAN="eth0"
LOCAL_REAL="1.1.1.1"; REMOTE_REAL="2.2.2.2"
LOCAL_SPOOF="10.200.1.1"; REMOTE_SPOOF="10.200.1.2"
LOCAL_TUN="10.80.1.1/30"; REMOTE_TUN="10.80.1.2"
GRE_KEY=1; FOU_ENABLE="yes"; FOU_PORT=4500; TUN_MTU=1392
generate_gre_up "${TMP_ROOT}/up_spoof.sh"
generate_gre_down "${TMP_ROOT}/down_spoof.sh"
generate_watchdog "${TMP_ROOT}/wd_spoof.sh"

# Case B: Spoof OFF + VLAN interface
TUNNEL_ID=2; TUN_IF="gre2"; IF_WAN="eth0.100"
LOCAL_REAL="1.1.1.1"; REMOTE_REAL="2.2.2.2"
LOCAL_SPOOF="1.1.1.1"; REMOTE_SPOOF="2.2.2.2"
LOCAL_TUN="10.80.2.2/30"; REMOTE_TUN="10.80.2.1"
GRE_KEY=2; FOU_ENABLE="yes"; FOU_PORT=8443; TUN_MTU=1380
generate_gre_up "${TMP_ROOT}/up_vlan.sh"
generate_gre_down "${TMP_ROOT}/down_vlan.sh"
generate_watchdog "${TMP_ROOT}/wd_vlan.sh"

# Case C: Inbound spoof ONLY (Iran DSR model: LOCAL_SPOOF == LOCAL_REAL, REMOTE_SPOOF != REMOTE_REAL)
TUNNEL_ID=3; TUN_IF="gre3"; IF_WAN="ens33"
LOCAL_REAL="1.1.1.1"; REMOTE_REAL="2.2.2.2"
LOCAL_SPOOF="1.1.1.1"; REMOTE_SPOOF="194.225.152.16"
LOCAL_TUN="10.80.3.1/30"; REMOTE_TUN="10.80.3.2"
GRE_KEY=3; FOU_ENABLE="yes"; FOU_PORT=4500; TUN_MTU=1392
generate_gre_up "${TMP_ROOT}/up_in_only.sh"

# Case D: Outbound spoof ONLY (Kharej DSR model: LOCAL_SPOOF != LOCAL_REAL, REMOTE_SPOOF == REMOTE_REAL)
TUNNEL_ID=4; TUN_IF="gre4"; IF_WAN="eth0"
LOCAL_REAL="2.2.2.2"; REMOTE_REAL="1.1.1.1"
LOCAL_SPOOF="194.225.152.16"; REMOTE_SPOOF="1.1.1.1"
LOCAL_TUN="10.80.4.2/30"; REMOTE_TUN="10.80.4.1"
GRE_KEY=4; FOU_ENABLE="yes"; FOU_PORT=4500; TUN_MTU=1392
generate_gre_up "${TMP_ROOT}/up_out_only.sh"

for f in "${TMP_ROOT}"/up_*.sh "${TMP_ROOT}"/down_*.sh "${TMP_ROOT}"/wd_*.sh; do
    assert_ok "bash -n $(basename "$f")" bash -n "$f"
done

eval_nft_from_up() {
    local up_file="$1"
    local runner="${TMP_ROOT}/nft_eval.sh"
    {
        grep -E '^(IF_WAN|TUN_IF|SIT_IF|CARRIER_MODE|LOCAL_REAL|REMOTE_REAL|LOCAL_V6|REMOTE_V6|LOCAL_SPOOF|REMOTE_SPOOF|FOU_ENABLE|FOU_PORT|NFT_TABLE)=' "$up_file"
        echo 'MTU=1392; MSS=1352'
        sed -n '/^# Determine directional stateless IP spoofing/,/^} | nft -f -$/p' "$up_file" | sed 's/} | nft -f -$/}/'
    } > "$runner"
    bash "$runner"
}

NFT_SPOOF=$(eval_nft_from_up "${TMP_ROOT}/up_spoof.sh")
NFT_NOSPOOF=$(eval_nft_from_up "${TMP_ROOT}/up_vlan.sh")
NFT_IN_ONLY=$(eval_nft_from_up "${TMP_ROOT}/up_in_only.sh")
NFT_OUT_ONLY=$(eval_nft_from_up "${TMP_ROOT}/up_out_only.sh")

assert_ok "up_spoof uses encap-csum" grep -q "encap-csum" "${TMP_ROOT}/up_spoof.sh"
assert_ok "up_spoof has conditional SYN/SYN-ACK MSS clamp" grep -q "tcp flags & (syn | rst) == syn tcp option maxseg size >" "${TMP_ROOT}/up_spoof.sh"
assert_ok "up_spoof uses lockless noqueue on TUN_IF" grep -q 'tc qdisc replace dev "\${TUN_IF}" root noqueue' "${TMP_ROOT}/up_spoof.sh"
assert_ok "up_spoof uses multi-queue mq + per-queue fq on WAN" grep -q 'root handle 1: mq' "${TMP_ROOT}/up_spoof.sh"
assert_ok "up_spoof configures 4-tuple UDP RSS (sdfn)" grep -q 'rx-flow-hash udp4 sdfn' "${TMP_ROOT}/up_spoof.sh"
assert_ok "up_spoof actively clears stale RPS when RX_QUEUES >= CORES" grep -q 'echo 0 > "\${q}"' "${TMP_ROOT}/up_spoof.sh"
assert_ok "up_spoof removes dead keepalive line" bash -c "! grep -q 'ip tunnel change' '${TMP_ROOT}/up_spoof.sh'"

assert_ok "up_spoof emits output -300 notrack" grep -q "hook output priority -300" <<< "$NFT_SPOOF"
assert_ok "up_spoof emits postrouting 300 spoof" grep -q "hook postrouting priority 300" <<< "$NFT_SPOOF"
assert_ok "up_spoof emits in_mss input hook" grep -q "hook input priority -150" <<< "$NFT_SPOOF"
assert_ok "up_spoof puts udp dport first in prerouting" grep -q "udp dport 4500 iifname" <<< "$NFT_SPOOF"

assert_ok "up_vlan (Spoof=OFF) emits output -300 notrack" grep -q "hook output priority -300" <<< "$NFT_NOSPOOF"
assert_ok "up_vlan (Spoof=OFF) omits postrouting 300" bash -c '! grep -q "hook postrouting priority 300"' <<< "$NFT_NOSPOOF"
assert_ok "up_vlan (Spoof=OFF) omits ip saddr set in prerouting" bash -c '! grep -q "ip saddr set"' <<< "$NFT_NOSPOOF"

assert_ok "up_in_only rewrites inbound saddr in prerouting" grep -q "ip saddr set 2.2.2.2 notrack" <<< "$NFT_IN_ONLY"
assert_ok "up_in_only omits pointless postrouting 300" bash -c '! grep -q "hook postrouting priority 300"' <<< "$NFT_IN_ONLY"

assert_ok "up_out_only omits ip saddr set in prerouting" bash -c '! grep -q "ip saddr set 1.1.1.1 notrack"' <<< "$NFT_OUT_ONLY"
assert_ok "up_out_only rewrites outbound saddr in postrouting" grep -q "ip saddr set 194.225.152.16" <<< "$NFT_OUT_ONLY"
assert_ok "up_spoof disables tunnel tx checksum offload when DO_OUT_SPOOF=1" grep -q 'ethtool -K "\${TUN_IF}" tx off' "${TMP_ROOT}/up_spoof.sh"

assert_ok "up_vlan converts VLAN dot to slash for sysctl" grep -q 'SYSCTL_WAN="\${IF_WAN//./\\/}"' "${TMP_ROOT}/up_vlan.sh"
assert_ok "up_vlan safely counts missing RX_QUEUES under pipefail" grep -q 'RX_QUEUES=\$({ find' "${TMP_ROOT}/up_vlan.sh"

echo "=== 6. Menu Consolidation, Regression Checks & Version Flag (Option 19) ==="
assert_fail "legacy do_upgrade_tunnels removed" grep -q "do_upgrade_tunnels" "${FOU_SH}"
assert_ok "Option 19 maps to do_optimize_tunnels" grep -q "19) do_optimize_tunnels" "${FOU_SH}"
assert_fail "Option 20 removed from menu" grep -q "20)" "${FOU_SH}"
assert_eq "$(bash "${FOU_SH}" --version)" "GRE over FOU Tunnel Manager v${VERSION}" "--version flag outputs v${VERSION}"
assert_ok "main_menu handles EOF cleanly on Select prompt" grep -q 'read -p "  Select: " choice || exit 0' "${FOU_SH}"
assert_fail "noencap-csum6 does not false-match word-bounded noencap-csum check" bash -c 'echo "encap fou encap-sport auto encap-dport 4500 encap-csum noencap-csum6 noencap-remcsum" | grep -qE "(^|[[:space:]])noencap-csum([[:space:]]|$)"'
assert_ok "noencap-csum matches word-bounded noencap-csum check" bash -c 'echo "encap fou encap-sport auto encap-dport 4500 noencap-csum noencap-csum6 noencap-remcsum" | grep -qE "(^|[[:space:]])noencap-csum([[:space:]]|$)"'

echo "=== 7. Live Dry-Run Execution of Queue Counters Under pipefail ==="
RX_TEST_RES=$(bash -c 'set -euo pipefail; IF_WAN="nonexistent_vlan_if"; RX_QUEUES=$({ find "/sys/class/net/${IF_WAN}/queues" -maxdepth 1 -type d -name "rx-*" 2>/dev/null || true; } | wc -l | tr -d "[:space:]"); TX_QUEUES=$({ find "/sys/class/net/${IF_WAN}/queues" -maxdepth 1 -type d -name "tx-*" 2>/dev/null || true; } | wc -l | tr -d "[:space:]"); [ "${RX_QUEUES}" -eq 0 ] && [ "${TX_QUEUES}" -eq 0 ] && echo "OK"')
assert_eq "${RX_TEST_RES}" "OK" "RX_QUEUES & TX_QUEUES yield clean integer 0 on missing sysfs path under pipefail"

echo "=== 8. Multi-Carrier Kernel GRE v2.5.0 (direct / 6to4 / 4in6 / Path MTU / Rollback) ==="
assert_ok "validate_ipv6 accepts public IPv6" validate_ipv6 "2001:db8:1::10"
assert_fail "validate_ipv6 rejects loopback ::1" validate_ipv6 "::1"
assert_fail "validate_ipv6 rejects link-local fe80::1" validate_ipv6 "fe80::1"
assert_fail "validate_ipv6 rejects link-local febf::1 (fe80::/10)" validate_ipv6 "febf::1"
assert_fail "validate_ipv6 rejects IPv4-mapped ::ffff:c000:201" validate_ipv6 "::ffff:c000:201"
assert_fail "validate_ipv6 rejects trailing colon 2001:db8::1:" validate_ipv6 "2001:db8::1:"
assert_fail "validate_ipv6 rejects CIDR" validate_ipv6 "2001:db8::1/64"

assert_eq "$(resolve_carrier_mode "" "yes")" "fou" "v2.4.0 FOU_ENABLE=yes resolves to fou"
assert_eq "$(resolve_carrier_mode "" "no")" "direct" "v2.4.0 FOU_ENABLE=no resolves to direct"
assert_eq "$(resolve_carrier_mode "6to4" "no")" "6to4" "explicit CARRIER_MODE=6to4 overrides"

ULA_PAIR=$(derive_6to4_ula_pair "10.80.5.1/30")
ULA_PEER_PAIR=$(derive_6to4_ula_pair "10.80.5.2/30")
assert_eq "$(echo "$ULA_PAIR" | awk '{print $1}')" "$(echo "$ULA_PEER_PAIR" | awk '{print $2}')" "6to4 ULA local/remote symmetry Iran<->Kharej"

# Direct GRE generation
CARRIER_MODE="direct"; TUNNEL_ID=11; TUN_IF="gre11"; IF_WAN="eth0"
LOCAL_REAL="1.1.1.1"; REMOTE_REAL="2.2.2.2"
LOCAL_SPOOF="1.1.1.1"; REMOTE_SPOOF="2.2.2.2"
LOCAL_TUN="10.80.11.1/30"; REMOTE_TUN="10.80.11.2"
GRE_KEY=11; FOU_ENABLE="no"; FOU_PORT=""; TUN_MTU=1400
generate_gre_up "${TMP_ROOT}/up_direct.sh"
generate_gre_down "${TMP_ROOT}/down_direct.sh"
generate_watchdog "${TMP_ROOT}/wd_direct.sh"
assert_ok "bash -n up_direct.sh" bash -n "${TMP_ROOT}/up_direct.sh"
NFT_DIRECT=$(eval_nft_from_up "${TMP_ROOT}/up_direct.sh")
assert_ok "up_direct emits table inet fw_gre_11" grep -q "table inet fw_gre_11" <<< "$NFT_DIRECT"
assert_ok "up_direct matches ip protocol gre" grep -q "ip protocol gre" <<< "$NFT_DIRECT"
assert_fail "wd_direct skips ip fou show check" grep -q 'if \[ "direct" = "fou" \]' "${TMP_ROOT}/wd_direct.sh"

# 6to4 generation
CARRIER_MODE="6to4"; TUNNEL_ID=12; TUN_IF="gre12"; IF_WAN="eth0"
LOCAL_REAL="1.1.1.1"; REMOTE_REAL="2.2.2.2"
LOCAL_SPOOF="1.1.1.1"; REMOTE_SPOOF="194.225.152.12"
LOCAL_TUN="10.80.12.1/30"; REMOTE_TUN="10.80.12.2"
GRE_KEY=12; FOU_ENABLE="no"; FOU_PORT=""; TUN_MTU=1380
generate_gre_up "${TMP_ROOT}/up_6to4.sh"
generate_gre_down "${TMP_ROOT}/down_6to4.sh"
generate_watchdog "${TMP_ROOT}/wd_6to4.sh"
assert_ok "bash -n up_6to4.sh" bash -n "${TMP_ROOT}/up_6to4.sh"
assert_ok "up_6to4 creates sit-gre12 with nodad" grep -q 'nodad' "${TMP_ROOT}/up_6to4.sh"
assert_ok "up_6to4 uses type ip6gre" grep -q 'type ip6gre' "${TMP_ROOT}/up_6to4.sh"
assert_ok "down_6to4 deletes sit-gre12" grep -q 'SIT_IF="sit-gre12"' "${TMP_ROOT}/down_6to4.sh"
assert_ok "wd_6to4 checks SIT_IF underlay" grep -q '6to4 underlay interface' "${TMP_ROOT}/wd_6to4.sh"
NFT_6TO4=$(eval_nft_from_up "${TMP_ROOT}/up_6to4.sh")
assert_ok "up_6to4 matches ip protocol 41 + spoof" grep -q "ip protocol 41 iifname \"eth0\" ip saddr 194.225.152.12 ip daddr 1.1.1.1 ip saddr set 2.2.2.2 notrack" <<< "$NFT_6TO4"

# 4in6 generation
CARRIER_MODE="4in6"; TUNNEL_ID=13; TUN_IF="gre13"; IF_WAN="eth0"
LOCAL_REAL=""; REMOTE_REAL=""
LOCAL_V6="2001:db8:1::1"; REMOTE_V6="2001:db8:2::2"
LOCAL_SPOOF=""; REMOTE_SPOOF=""
LOCAL_TUN="10.80.13.1/30"; REMOTE_TUN="10.80.13.2"
GRE_KEY=13; FOU_ENABLE="no"; FOU_PORT=""; TUN_MTU=1380
generate_gre_up "${TMP_ROOT}/up_4in6.sh"
generate_gre_down "${TMP_ROOT}/down_4in6.sh"
generate_watchdog "${TMP_ROOT}/wd_4in6.sh"
assert_ok "bash -n up_4in6.sh" bash -n "${TMP_ROOT}/up_4in6.sh"
NFT_4IN6=$(eval_nft_from_up "${TMP_ROOT}/up_4in6.sh")
assert_ok "up_4in6 matches ip6 nexthdr 47" grep -q "ip6 nexthdr 47 iifname \"eth0\" ip6 saddr 2001:db8:2::2 ip6 daddr 2001:db8:1::1 notrack" <<< "$NFT_4IN6"

# Mock ping for probe_path_mtu & apply_with_rollback
cat > "${MOCK_BIN}/ping" << 'EOF'
#!/usr/bin/env bash
if [ -n "${MOCK_PING_FAIL:-}" ]; then
    exit 1
fi
for arg in "$@"; do
    if [ "${prev:-}" = "-s" ] && [ -n "${MOCK_PING_MAX_PAYLOAD:-}" ]; then
        if [ "$arg" -gt "$MOCK_PING_MAX_PAYLOAD" ]; then
            exit 1
        fi
    fi
    prev="$arg"
done
exit 0
EOF
cat > "${MOCK_BIN}/systemctl" << 'EOF'
#!/usr/bin/env bash
exit 0
EOF
chmod +x "${MOCK_BIN}/ping" "${MOCK_BIN}/systemctl"

export MOCK_PING_FAIL="" MOCK_PING_MAX_PAYLOAD="1420"
assert_eq "$(probe_path_mtu "fou" "2.2.2.2")" "1408" "probe_path_mtu calculates 1420+28-40=1408 for fou"
export MOCK_PING_MAX_PAYLOAD="1400"
assert_eq "$(probe_path_mtu "4in6" "2001:db8::2")" "1392" "probe_path_mtu calculates 1400+48-56=1392 for 4in6"
export MOCK_PING_FAIL="1"
assert_eq "$(probe_path_mtu "6to4" "2.2.2.2")" "1380" "probe_path_mtu falls back safely when ICMP blocked"

# apply_with_rollback commit & rollback tests
TUNNEL_ID=99; TUN_IF="gre99"; IF_WAN="eth0"; CARRIER_MODE="fou"
LOCAL_REAL="1.1.1.1"; REMOTE_REAL="2.2.2.2"; LOCAL_SPOOF="1.1.1.1"; REMOTE_SPOOF="2.2.2.2"
LOCAL_TUN="10.80.99.1/30"; REMOTE_TUN="10.80.99.2"; GRE_KEY=99; FOU_ENABLE="yes"; FOU_PORT=4500; TUN_MTU=1392
generate_gre_up "${SCRIPTS_DIR}/gre99-up.sh"
generate_gre_down "${SCRIPTS_DIR}/gre99-down.sh"
generate_watchdog "${SCRIPTS_DIR}/gre99-watchdog.sh"

# Switch to direct and verify commit when ping succeeds
CARRIER_MODE="direct"; FOU_ENABLE="no"; FOU_PORT=""; export MOCK_PING_FAIL="" MOCK_PING_MAX_PAYLOAD=""
assert_ok "apply_with_rollback commits on healthy ping" apply_with_rollback 99 4
assert_eq "$(extract_up_var "CARRIER_MODE" "${SCRIPTS_DIR}/gre99-up.sh")" "direct" "committed config persisted CARRIER_MODE=direct"

# Switch to 6to4 with failing ping and verify rollback restores direct
CARRIER_MODE="6to4"; export MOCK_PING_FAIL="1"
assert_fail "apply_with_rollback returns 1 on failed ping" apply_with_rollback 99 4
assert_eq "$(extract_up_var "CARRIER_MODE" "${SCRIPTS_DIR}/gre99-up.sh")" "direct" "rollback restored previous CARRIER_MODE=direct"
export MOCK_PING_FAIL=""

echo "=== 9. Summary ==="
echo "Passed: ${PASS_COUNT} | Failed: ${FAIL_COUNT}"
[ "${FAIL_COUNT}" -eq 0 ]
