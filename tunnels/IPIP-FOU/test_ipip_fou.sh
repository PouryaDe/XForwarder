#!/usr/bin/env bash
# Unit and edge-case test suite for Tunnels/IPIP-FOU/ipip-fou.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IPIP_SH="${SCRIPT_DIR}/ipip-fou.sh"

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
sed '/# ─── Entry Point/,$d' "${IPIP_SH}" > "${FUNCS_SH}"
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

assert_ok "validate_subnet_prefix valid" validate_subnet_prefix "10.81.1"
assert_fail "validate_subnet_prefix rejects 4 octets" validate_subnet_prefix "10.81.1.0"
assert_fail "validate_subnet_prefix rejects >255" validate_subnet_prefix "10.300.1"

assert_eq "$(derive_remote_tun_from_local "10.81.1.1/30")" "10.81.1.2" "derive_remote_tun Iran -> Kharej"
assert_eq "$(derive_remote_tun_from_local "10.81.1.2/30")" "10.81.1.1" "derive_remote_tun Kharej -> Iran"
assert_eq "$(derive_remote_tun_from_local "")" "" "derive_remote_tun empty input returns empty"
assert_eq "$(derive_remote_tun_from_local "invalid")" "" "derive_remote_tun invalid input returns empty"

assert_eq "$(format_bytes 512)" "512 B" "format_bytes bytes"
assert_eq "$(format_bytes 2048)" "2.0 KB" "format_bytes KB"
assert_eq "$(format_bytes 10485760)" "10.0 MB" "format_bytes MB"
assert_eq "$(format_bytes 2147483648)" "2.00 GB" "format_bytes GB"
assert_eq "$(format_bytes bad)" "0 B" "format_bytes non-numeric fallback"

cat > "${SCRIPTS_DIR}/sample-up.sh" << 'EOF'
FOU_PORT="4500"
TUN_MTU='1400' # inline comment
LOCAL_TUN="10.81.6.1/30"
EOF
assert_eq "$(extract_up_var "FOU_PORT" "${SCRIPTS_DIR}/sample-up.sh")" "4500" "extract_up_var double-quoted"
assert_eq "$(extract_up_var "TUN_MTU" "${SCRIPTS_DIR}/sample-up.sh")" "1400" "extract_up_var single-quoted + comment"
assert_eq "$(extract_up_var "LOCAL_TUN" "${SCRIPTS_DIR}/sample-up.sh")" "10.81.6.1/30" "extract_up_var CIDR"
rm -f "${SCRIPTS_DIR}/sample-up.sh"

echo "=== 2. Subnet Collision & Cross-Protocol Isolation ==="
cat > "${SCRIPTS_DIR}/gre1-up.sh" << 'EOF'
LOCAL_TUN="10.81.1.1/30"
FOU_PORT="4500"
EOF
TUN_IF="ipip1"
assert_ok "is_tunnel_subnet_in_use detects cross-protocol collision (gre1)" is_tunnel_subnet_in_use "10.81.1" "ipip1"
assert_eq "$(find_free_tunnel_subnet "10.81" 1)" "10.81.2" "find_free_tunnel_subnet skips occupied 10.81.1 -> 10.81.2"
MOCK_IP_ROUTE_OUT="10.81.2.0/30 dev awg2 proto kernel scope link src 10.81.2.1\n"
assert_eq "$(find_free_tunnel_subnet "10.81" 1)" "10.81.3" "find_free_tunnel_subnet skips route-occupied 10.81.2 -> 10.81.3"
MOCK_IP_ROUTE_OUT=""
rm -f "${SCRIPTS_DIR}/gre1-up.sh"

echo "=== 3. FOU Port Conflict & User-Space Exclusion ==="
# 4500 bound by xray (user-space), 500 bound by ipproto 47 (GRE), 1194 bound by GUE -> should pick 3478
MOCK_SS_OUT='UNCONN 0 0 0.0.0.0:4500 0.0.0.0:* users:(("xray",pid=100,fd=3))\n'
MOCK_FOU_OUT="port 500 ipproto 47\nport 1194 gue\n"
assert_eq "$(get_default_fou_port 1 4)" "3478" "get_default_fou_port skips ss userspace, ipproto 47, and gue"

# Existing ipip1 on 4500 MUST still be rejected if a user-space daemon grabbed 4500
cat > "${SCRIPTS_DIR}/ipip1-up.sh" << 'EOF'
FOU_PORT="4500"
EOF
assert_eq "$(get_default_fou_port 1 4)" "3478" "get_default_fou_port rejects my_prev_port if user-space owns it"

# If 4500 is only bound by kernel FOU ipproto 4 for ipip1, allow reuse
MOCK_SS_OUT='UNCONN 0 0 0.0.0.0:4500 0.0.0.0:*\n'
MOCK_FOU_OUT="port 4500 ipproto 4\n"
assert_eq "$(get_default_fou_port 1 4)" "4500" "get_default_fou_port reuses own kernel FOU ipproto 4 port"

# Existing tunnel on WireGuard-range port (51826) MUST NOT be reused as default
cat > "${SCRIPTS_DIR}/ipip1-up.sh" << 'EOF'
FOU_PORT="51826"
EOF
MOCK_SS_OUT=""
MOCK_FOU_OUT=""
assert_eq "$(get_default_fou_port 1 4)" "4500" "get_default_fou_port refuses WireGuard-range my_prev_port (51826)"
rm -f "${SCRIPTS_DIR}/ipip1-up.sh"

echo "=== 4. Default Interface Detection (with & without via) ==="
MOCK_IP_ROUTE_DEF="default dev eth9 proto static scope link\n"
assert_eq "$(detect_interface)" "eth9" "detect_interface handles 'default dev eth9' without via"
MOCK_IP_ROUTE_DEF="default via 192.0.2.1 dev ens33 proto dhcp\n"
assert_eq "$(detect_interface)" "ens33" "detect_interface handles 'default via ... dev ens33'"
MOCK_IP_ROUTE_DEF=""

echo "=== 5. Script Generation, Directional Spoofing & Watchdog (v2.4.0) ==="
# Case A: Bidirectional spoofing
TUNNEL_ID=1; TUN_IF="ipip1"; IF_WAN="eth0"
LOCAL_REAL="1.1.1.1"; REMOTE_REAL="2.2.2.2"
LOCAL_SPOOF="10.200.1.1"; REMOTE_SPOOF="10.200.1.2"
LOCAL_TUN="10.81.1.1/30"; REMOTE_TUN="10.81.1.2"
FOU_ENABLE="yes"; FOU_PORT=4500; TUN_MTU=1400
generate_ipip_up "${TMP_ROOT}/up_spoof.sh"
generate_ipip_down "${TMP_ROOT}/down_spoof.sh"
generate_watchdog "${TMP_ROOT}/wd_spoof.sh"

# Case B: Spoof OFF + VLAN + Custom MTU
TUNNEL_ID=2; TUN_IF="ipip2"; IF_WAN="eth0.100"
LOCAL_REAL="1.1.1.1"; REMOTE_REAL="2.2.2.2"
LOCAL_SPOOF="1.1.1.1"; REMOTE_SPOOF="2.2.2.2"
LOCAL_TUN="10.81.2.2/30"; REMOTE_TUN="10.81.2.1"
FOU_ENABLE="yes"; FOU_PORT=8443; TUN_MTU=1440
generate_ipip_up "${TMP_ROOT}/up_vlan.sh"
generate_ipip_down "${TMP_ROOT}/down_vlan.sh"
generate_watchdog "${TMP_ROOT}/wd_vlan.sh"

# Case C: Inbound spoof ONLY
TUNNEL_ID=3; TUN_IF="ipip3"; IF_WAN="ens33"
LOCAL_REAL="1.1.1.1"; REMOTE_REAL="2.2.2.2"
LOCAL_SPOOF="1.1.1.1"; REMOTE_SPOOF="194.225.152.6"
LOCAL_TUN="10.81.3.1/30"; REMOTE_TUN="10.81.3.2"
FOU_ENABLE="yes"; FOU_PORT=4500; TUN_MTU=1400
generate_ipip_up "${TMP_ROOT}/up_in_only.sh"

# Case D: Outbound spoof ONLY
TUNNEL_ID=4; TUN_IF="ipip4"; IF_WAN="eth0"
LOCAL_REAL="2.2.2.2"; REMOTE_REAL="1.1.1.1"
LOCAL_SPOOF="194.225.152.6"; REMOTE_SPOOF="1.1.1.1"
LOCAL_TUN="10.81.4.2/30"; REMOTE_TUN="10.81.4.1"
FOU_ENABLE="yes"; FOU_PORT=4500; TUN_MTU=1400
generate_ipip_up "${TMP_ROOT}/up_out_only.sh"

for f in "${TMP_ROOT}"/up_*.sh "${TMP_ROOT}"/down_*.sh "${TMP_ROOT}"/wd_*.sh; do
    assert_ok "bash -n $(basename "$f")" bash -n "$f"
done

eval_nft_from_up() {
    local up_file="$1"
    local runner="${TMP_ROOT}/nft_eval.sh"
    {
        grep -E '^(IF_WAN|TUN_IF|LOCAL_REAL|REMOTE_REAL|LOCAL_SPOOF|REMOTE_SPOOF|FOU_ENABLE|FOU_PORT|NFT_TABLE)=' "$up_file"
        echo 'MTU=1400; MSS=1360'
        sed -n '/^DO_IN_SPOOF=0/,/^} | nft -f -$/p' "$up_file" | sed 's/} | nft -f -$/}/'
    } > "$runner"
    bash "$runner"
}

NFT_SPOOF=$(eval_nft_from_up "${TMP_ROOT}/up_spoof.sh")
NFT_NOSPOOF=$(eval_nft_from_up "${TMP_ROOT}/up_vlan.sh")
NFT_IN_ONLY=$(eval_nft_from_up "${TMP_ROOT}/up_in_only.sh")
NFT_OUT_ONLY=$(eval_nft_from_up "${TMP_ROOT}/up_out_only.sh")

assert_ok "up_spoof uses encap-csum" grep -q "encap-csum" "${TMP_ROOT}/up_spoof.sh"
assert_ok "up_spoof uses ipproto 4" grep -q "ipproto 4" "${TMP_ROOT}/up_spoof.sh"
assert_ok "up_spoof sets WAN tso/gso/gro on" grep -q 'ethtool -K "\${IF_WAN}" tso on gso on gro on' "${TMP_ROOT}/up_spoof.sh"
assert_ok "up_spoof uses lockless noqueue on TUN_IF" grep -q 'tc qdisc replace dev "\${TUN_IF}" root noqueue' "${TMP_ROOT}/up_spoof.sh"
assert_ok "up_spoof uses multi-queue mq + per-queue fq on WAN" grep -q 'root handle 1: mq' "${TMP_ROOT}/up_spoof.sh"
assert_ok "up_spoof configures 4-tuple UDP RSS (sdfn)" grep -q 'rx-flow-hash udp4 sdfn' "${TMP_ROOT}/up_spoof.sh"
assert_ok "up_spoof actively clears stale RPS when RX_QUEUES >= CORES" grep -q 'echo 0 > "\${q}"' "${TMP_ROOT}/up_spoof.sh"
assert_ok "up_vlan preserves custom TUN_MTU=1440" grep -q 'TUN_MTU="1440"' "${TMP_ROOT}/up_vlan.sh"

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
assert_ok "up_out_only rewrites outbound saddr in postrouting" grep -q "ip saddr set 194.225.152.6" <<< "$NFT_OUT_ONLY"

assert_ok "up_vlan converts VLAN dot to slash for sysctl" grep -q 'SYSCTL_WAN="\${IF_WAN//./\\/}"' "${TMP_ROOT}/up_vlan.sh"
assert_ok "up_vlan safely counts missing RX_QUEUES under pipefail" grep -q 'RX_QUEUES=\$({ find' "${TMP_ROOT}/up_vlan.sh"

assert_ok "wd_spoof checks nftables table fw_ipip_1" grep -q 'NFT_TABLE="fw_ipip_1"' "${TMP_ROOT}/wd_spoof.sh"
assert_ok "wd_spoof checks FOU ipproto 4 listener" grep -q '\$3 == "ipproto" && \$4 == "4"' "${TMP_ROOT}/wd_spoof.sh"
assert_ok "wd_spoof uses flock + backoff cooldown" grep -q 'flock -n 9' "${TMP_ROOT}/wd_spoof.sh"

echo "=== 6. Menu Consolidation, Regression Checks & Version Flag (Option 19) ==="
assert_fail "legacy do_upgrade_tunnels removed" grep -q "do_upgrade_tunnels" "${IPIP_SH}"
assert_ok "Option 19 maps to do_optimize_tunnels" grep -q "19) do_optimize_tunnels" "${IPIP_SH}"
assert_fail "Option 20 removed from menu" grep -q "20)" "${IPIP_SH}"
assert_eq "$(bash "${IPIP_SH}" --version)" "IPIP over FOU Tunnel Manager v${VERSION}" "--version flag outputs v${VERSION}"
assert_ok "main_menu handles EOF cleanly on Select prompt" grep -q 'read -p "  Select: " choice || exit 0' "${IPIP_SH}"
assert_fail "noencap-csum6 does not false-match word-bounded noencap-csum check" bash -c 'echo "encap fou encap-sport auto encap-dport 51826 encap-csum noencap-csum6 noencap-remcsum" | grep -qE "(^|[[:space:]])noencap-csum([[:space:]]|$)"'
assert_ok "noencap-csum matches word-bounded noencap-csum check" bash -c 'echo "encap fou encap-sport auto encap-dport 51826 noencap-csum noencap-csum6 noencap-remcsum" | grep -qE "(^|[[:space:]])noencap-csum([[:space:]]|$)"'

echo "=== 7. Live Dry-Run Execution of Queue Counters Under pipefail ==="
RX_TEST_RES=$(bash -c 'set -euo pipefail; IF_WAN="nonexistent_vlan_if"; RX_QUEUES=$({ find "/sys/class/net/${IF_WAN}/queues" -maxdepth 1 -type d -name "rx-*" 2>/dev/null || true; } | wc -l | tr -d "[:space:]"); TX_QUEUES=$({ find "/sys/class/net/${IF_WAN}/queues" -maxdepth 1 -type d -name "tx-*" 2>/dev/null || true; } | wc -l | tr -d "[:space:]"); [ "${RX_QUEUES}" -eq 0 ] && [ "${TX_QUEUES}" -eq 0 ] && echo "OK"')
assert_eq "${RX_TEST_RES}" "OK" "RX_QUEUES & TX_QUEUES yield clean integer 0 on missing sysfs path under pipefail"

echo "=== 8. Summary ==="
echo "Passed: ${PASS_COUNT} | Failed: ${FAIL_COUNT}"
[ "${FAIL_COUNT}" -eq 0 ]
