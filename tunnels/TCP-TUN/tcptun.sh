#!/bin/bash

# ==============================================================================
#  TCP-TUN (Multi-Stream L3 TUN-over-TCP) Tunnel Manager for XManager
#  Bypasses UDP & Raw ESP throttling using persistent BBR-paced TCP streams
#  Interface: tcptun<ID> | Default Subnet: 10.88.<ID>.0/30
# ==============================================================================

VERSION="1.2.0"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; CYAN='\033[0;36m'; MAGENTA='\033[0;35m'
WHITE='\033[1;37m'; DIM='\033[2m'; BOLD='\033[1m'; NC='\033[0m'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TCPTUN_SRC="${SCRIPT_DIR}/tcptun.c"
TCPTUN_BIN="/usr/local/bin/tcptun"
SCRIPTS_DIR="/usr/local/bin"
SYSTEMD_DIR="/etc/systemd/system"
CFG_DIR="/etc/tcptun"

print_line() { echo -e "${CYAN}----------------------------------------------------${NC}"; }
print_double_line() { echo -e "${CYAN}====================================================${NC}"; }

print_header() {
    clear 2>/dev/null || true
    echo ""
    echo -e "${CYAN}${BOLD}"
    echo " +================================================+"
    echo " |       TCP-TUN (L3 TUN-over-TCP) MANAGER        |"
    echo " |                    v${VERSION}                      |"
    echo " +================================================+"
    echo -e "${NC}"
}

msg_info() { echo -e " ${BLUE}[INFO]${NC} $1"; }
msg_ok()   { echo -e " ${GREEN}[OK]${NC} $1"; }
msg_warn() { echo -e " ${YELLOW}[WARN]${NC} $1"; }
msg_err()  { echo -e " ${RED}[ERR]${NC} $1"; }

check_root() {
    if [ "$EUID" -ne 0 ]; then
        msg_err "This script must be run as root."
        exit 1
    fi
}

validate_ipv4() {
    local ip="$1"
    local rx='^([0-9]{1,3}\.){3}[0-9]{1,3}$'
    [[ "$ip" =~ $rx ]] || return 1
    local IFS='.'
    local -a octets=($ip)
    for octet in "${octets[@]}"; do
        if (( 10#$octet < 0 || 10#$octet > 255 )); then
            return 1
        fi
    done
    return 0
}

read_input() {
    local prompt="$1" default="$2" var_name="$3"
    local input_val
    if [ -n "$default" ]; then
        read -r -p "  ${prompt} [${default}]: " input_val
        input_val="${input_val//$'\r'/}"
        printf -v "$var_name" "%s" "${input_val:-$default}"
    else
        read -r -p "  ${prompt}: " input_val
        input_val="${input_val//$'\r'/}"
        printf -v "$var_name" "%s" "$input_val"
    fi
}

find_free_tunnel_subnet() {
    local id="$1"
    local used_ips
    used_ips=$(ip -4 addr show 2>/dev/null; ip -4 route show 2>/dev/null)
    local cand="10.88.${id}"
    if ! echo "$used_ips" | grep -qE "\b10\.88\.${id}\."; then
        echo "$cand"
        return 0
    fi
    for o3 in $(seq 1 250); do
        if ! echo "$used_ips" | grep -qE "\b10\.88\.${o3}\."; then
            echo "10.88.${o3}"
            return 0
        fi
    done
    echo "10.88.${id}"
}

ensure_tcptun_binary() {
    local src_hash="" bin_hash=""
    if [ -f "$TCPTUN_SRC" ] && command -v sha256sum &>/dev/null; then
        src_hash=$(sha256sum "$TCPTUN_SRC" 2>/dev/null | awk '{print $1}')
        bin_hash=$(cat "${TCPTUN_BIN}.sha256" 2>/dev/null || true)
    fi
    if [ -x "$TCPTUN_BIN" ] && { [ -z "$src_hash" ] || [ "$src_hash" = "$bin_hash" ]; }; then
        return 0
    fi
    if [ ! -f "$TCPTUN_SRC" ]; then
        msg_err "Source file not found: $TCPTUN_SRC"
        return 1
    fi
    if ! command -v gcc &>/dev/null; then
        msg_info "Installing gcc..."
        apt-get update -qq && apt-get install -y -qq gcc
    fi
    msg_info "Compiling $TCPTUN_SRC -> $TCPTUN_BIN ..."
    if gcc -O2 -Wall -Wextra -o "$TCPTUN_BIN" "$TCPTUN_SRC"; then
        chmod +x "$TCPTUN_BIN"
        [ -n "$src_hash" ] && printf '%s\n' "$src_hash" > "${TCPTUN_BIN}.sha256" 2>/dev/null || true
        msg_ok "Compiled $TCPTUN_BIN successfully."
    else
        msg_err "Compilation failed."
        return 1
    fi
}

apply_kernel_tuning() {
    local if_wan
    if_wan=$(ip route 2>/dev/null | awk '/default/ {print $5; exit}')
    msg_info "Applying TCP BBR, fq qdisc, and rp_filter=0 tuning..."
    modprobe tun 2>/dev/null || true
    sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true
    sysctl -w net.core.default_qdisc=fq >/dev/null 2>&1 || true
    sysctl -w net.ipv4.tcp_congestion_control=bbr >/dev/null 2>&1 || true
    sysctl -w net.ipv4.tcp_thin_linear_timeouts=1 >/dev/null 2>&1 || true
    sysctl -w net.ipv4.tcp_mtu_probing=0 >/dev/null 2>&1 || true
    sysctl -w net.ipv4.conf.all.rp_filter=0 >/dev/null 2>&1 || true
    sysctl -w net.ipv4.conf.default.rp_filter=0 >/dev/null 2>&1 || true
    sysctl -w net.core.rps_sock_flow_entries=32768 >/dev/null 2>&1 || true
    if [ -n "$if_wan" ]; then
        sysctl -w "net.ipv4.conf.${if_wan}.rp_filter=0" >/dev/null 2>&1 || true
        ip link set dev "$if_wan" txqueuelen 10000 >/dev/null 2>&1 || true
    fi
    # Spread RX softirqs across all vCPUs (up to 32) without clobbering custom WAN CPU affinity
    local _xfwd_cpus _xfwd_mask="" _q _cur _tdev
    _xfwd_cpus=$(nproc 2>/dev/null || echo 1)
    if [[ "$_xfwd_cpus" =~ ^[0-9]+$ ]] && [ "$_xfwd_cpus" -gt 1 ]; then
        [ "$_xfwd_cpus" -gt 32 ] && _xfwd_cpus=32
        _xfwd_mask=$(python3 -c "print(format((1 << ${_xfwd_cpus}) - 1, 'x'))" 2>/dev/null || awk -v n="$_xfwd_cpus" 'BEGIN{m=1; for(i=0;i<n;i++) m*=2; printf "%x", m-1}')
    fi
    if [ -n "$if_wan" ] && [ -n "$_xfwd_mask" ]; then
        for _q in /sys/class/net/"$if_wan"/queues/rx-*; do
            _cur=$(tr -d '0,\r\n[:space:]' < "${_q}/rps_cpus" 2>/dev/null || true)
            [ -z "$_cur" ] && [ -w "${_q}/rps_cpus" ] && echo "$_xfwd_mask" > "${_q}/rps_cpus" 2>/dev/null || true
            [ -w "${_q}/rps_flow_cnt" ] && echo 4096 > "${_q}/rps_flow_cnt" 2>/dev/null || true
        done
    fi
    # Prevent virtual TUN queue overflow (500->5000) and GSO/GRO packet-train stalls on single-threaded tcptun
    for _tdev in /sys/class/net/tcptun*; do
        [ -e "$_tdev" ] || continue
        _tdev=$(basename "$_tdev")
        ip link set dev "$_tdev" txqueuelen 5000 >/dev/null 2>&1 || true
        command -v ethtool &>/dev/null && ethtool -K "$_tdev" tso off gso off gro off >/dev/null 2>&1 || true
        if [ -n "$_xfwd_mask" ]; then
            for _q in /sys/class/net/"$_tdev"/queues/rx-*; do
                [ -w "${_q}/rps_cpus" ] && echo "$_xfwd_mask" > "${_q}/rps_cpus" 2>/dev/null || true
                [ -w "${_q}/rps_flow_cnt" ] && echo 32768 > "${_q}/rps_flow_cnt" 2>/dev/null || true
            done
        fi
    done
    # Remove legacy 99-xmanager-tcptun.conf which sorted after 99-xforwarder.conf and caused optimizer conflicts
    rm -f /etc/sysctl.d/99-xmanager-tcptun.conf 2>/dev/null || true
    if [ -f /opt/xforwarder/core/kernel_tuner.py ] && command -v python3 &>/dev/null; then
        rm -f /etc/sysctl.d/90-xmanager-tcptun.conf 2>/dev/null || true
        if PYTHONPATH=/opt/xforwarder python3 /opt/xforwarder/core/kernel_tuner.py --apply >/dev/null 2>&1; then
            msg_ok "Kernel tuning synced with XForwarder (/etc/sysctl.d/99-xforwarder.conf)."
            return 0
        fi
    fi
    if [ -f /etc/sysctl.d/99-xforwarder.conf ]; then
        rm -f /etc/sysctl.d/90-xmanager-tcptun.conf 2>/dev/null || true
        sysctl -e --system >/dev/null 2>&1 || true
        sysctl -e -p /etc/sysctl.d/99-xforwarder.conf >/dev/null 2>&1 || true
        [ -f /etc/sysctl.d/99-xforwarder-dsr.conf ] && sysctl -e -p /etc/sysctl.d/99-xforwarder-dsr.conf >/dev/null 2>&1 || true
        msg_ok "Kernel tuning synced with XForwarder (/etc/sysctl.d/99-xforwarder.conf)."
        return 0
    fi
    # Standalone host (without XForwarder panel): use 90- prefix so XForwarder 99-xforwarder.conf wins if installed later
    cat <<EOF >/etc/sysctl.d/90-xmanager-tcptun.conf
net.ipv4.ip_forward = 1
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr
net.ipv4.tcp_thin_linear_timeouts = 1
net.ipv4.tcp_mtu_probing = 1
net.ipv4.tcp_base_mss = 1024
net.ipv4.conf.all.rp_filter = 0
net.ipv4.conf.default.rp_filter = 0
net.core.rps_sock_flow_entries = 32768
EOF
    msg_ok "Kernel network tuning applied."
}

install_tunnel() {
    print_header
    echo -e "${BOLD}  Install / Configure TCP-TUN Tunnel${NC}"
    print_line

    ensure_tcptun_binary || return 1

    local TUN_ID ROLE PORT STREAMS RACE_DATA RACE_SMALL STREAM_TTL OBFS ECMP_GUARD PSK LOCAL_REAL REMOTE_REAL SUBNET_PREFIX MTU LOCAL_SPOOF REMOTE_SPOOF IF_WAN
    read_input "Tunnel ID (e.g. 1, 10)" "10" TUN_ID
    [[ "$TUN_ID" =~ ^[0-9]+$ ]] && [ "$TUN_ID" -ge 1 ] && [ "$TUN_ID" -le 254 ] || { msg_err "Invalid Tunnel ID (1-254)."; return 1; }

    local IFNAME="tcptun${TUN_ID}"
    if systemctl is-active --quiet "tcptun-tunnel-${TUN_ID}.service" 2>/dev/null; then
        msg_warn "Service tcptun-tunnel-${TUN_ID}.service is already active."
        local OW
        read_input "Overwrite existing configuration? (y/n)" "n" OW
        [[ "$OW" =~ ^[Yy]$ ]] || return 0
    fi

    echo ""
    echo -e "  Select Server Role:"
    echo -e "    ${CYAN}1)${NC} Iran (Client - initiates TCP connections)"
    echo -e "    ${CYAN}2)${NC} Kharej / Exit (Server - listens for TCP connections)"
    read_input "Role [1/2]" "1" ROLE

    local DEFAULT_LOCAL_IP
    DEFAULT_LOCAL_IP=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1); exit}')
    IF_WAN=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="dev") {print $(i+1); exit}}')
    [ -z "$IF_WAN" ] && IF_WAN=$(ip route 2>/dev/null | awk '/default/ {print $5; exit}')

    read_input "Local Public IPv4" "$DEFAULT_LOCAL_IP" LOCAL_REAL
    validate_ipv4 "$LOCAL_REAL" || { msg_err "Invalid IPv4: $LOCAL_REAL"; return 1; }

    if [ "$ROLE" = "1" ]; then
        read_input "Remote Kharej Public IPv4" "" REMOTE_REAL
        validate_ipv4 "$REMOTE_REAL" || { msg_err "Invalid IPv4: $REMOTE_REAL"; return 1; }
    else
        read_input "Remote Iran Public IPv4 (0.0.0.0 if no Spoof)" "0.0.0.0" REMOTE_REAL
        if [ "$REMOTE_REAL" != "0.0.0.0" ]; then
            validate_ipv4 "$REMOTE_REAL" || { msg_err "Invalid IPv4: $REMOTE_REAL"; return 1; }
        fi
    fi

    read_input "TCP Transport Port" "443" PORT
    read_input "Parallel TCP Streams (1-16)" "4" STREAMS
    read_input "Data Packet Racing Copies (1=off, 2=dual)" "1" RACE_DATA
    read_input "Small/Control Packet Racing Copies (1-6)" "2" RACE_SMALL
    read_input "Stream Rotation TTL seconds (0=off, e.g. 12)" "0" STREAM_TTL
    read_input "DPI Obfuscation mode (xor / none)" "xor" OBFS
    read_input "ECMP Slow-RTT Guard (1=on, 0=off)" "1" ECMP_GUARD
    read_input "Pre-Shared Key (PSK)" "xmanager-tcptun-${TUN_ID}" PSK

    LOCAL_SPOOF="$LOCAL_REAL"
    REMOTE_SPOOF="$REMOTE_REAL"
    local USE_HALF_SPOOF="n"
    read_input "Enable Half-Spoof / White IP (e.g. 194.225.152.${TUN_ID})? (y/n)" "n" USE_HALF_SPOOF
    if [[ "$USE_HALF_SPOOF" =~ ^[Yy]$ ]]; then
        local WHITE_IP="194.225.152.${TUN_ID}"
        if [ "$ROLE" = "1" ]; then
            LOCAL_SPOOF="$LOCAL_REAL"
            read_input "Kharej White Spoof IP (Remote Spoof on Iran)" "$WHITE_IP" REMOTE_SPOOF
            validate_ipv4 "$REMOTE_SPOOF" || { msg_err "Invalid spoof IPv4: $REMOTE_SPOOF"; return 1; }
        else
            validate_ipv4 "$REMOTE_REAL" && [ "$REMOTE_REAL" != "0.0.0.0" ] || { msg_err "Half-Spoof on Kharej requires valid Iran Remote IPv4"; return 1; }
            read_input "Kharej White Spoof IP (Local Spoof on Kharej)" "$WHITE_IP" LOCAL_SPOOF
            validate_ipv4 "$LOCAL_SPOOF" || { msg_err "Invalid spoof IPv4: $LOCAL_SPOOF"; return 1; }
            REMOTE_SPOOF="$REMOTE_REAL"
        fi
    fi

    local SUGGESTED_SUBNET
    SUGGESTED_SUBNET=$(find_free_tunnel_subnet "$TUN_ID")
    read_input "Tunnel Subnet Prefix (x.x.x)" "$SUGGESTED_SUBNET" SUBNET_PREFIX
    read_input "Tunnel MTU" "1400" MTU

    local LOCAL_TUN REMOTE_TUN MODE_STR
    if [ "$ROLE" = "1" ]; then
        LOCAL_TUN="${SUBNET_PREFIX}.1/30"
        REMOTE_TUN="${SUBNET_PREFIX}.2"
        MODE_STR="client"
    else
        LOCAL_TUN="${SUBNET_PREFIX}.2/30"
        REMOTE_TUN="${SUBNET_PREFIX}.1"
        MODE_STR="server"
    fi

    echo ""
    print_double_line
    echo -e "  ${BOLD}Configuration Review${NC}"
    print_line
    echo -e "  Tunnel ID      : ${CYAN}${TUN_ID}${NC} (${IFNAME})"
    echo -e "  Role / Mode    : ${CYAN}${MODE_STR}${NC}"
    echo -e "  Local IP       : ${CYAN}${LOCAL_REAL}${NC} (Spoof: ${MAGENTA}${LOCAL_SPOOF}${NC})"
    echo -e "  Remote IP      : ${CYAN}${REMOTE_REAL}${NC} (Spoof: ${MAGENTA}${REMOTE_SPOOF}${NC})"
    echo -e "  TCP Port       : ${CYAN}${PORT}${NC} (Streams: ${STREAMS}, Obfs: ${OBFS}, ECMP Guard: ${ECMP_GUARD})"
    echo -e "  Local Tun IP   : ${CYAN}${LOCAL_TUN}${NC}"
    echo -e "  Remote Tun IP  : ${CYAN}${REMOTE_TUN}${NC}"
    echo -e "  MTU            : ${CYAN}${MTU}${NC}"
    print_double_line

    local CONFIRM
    read_input "Proceed with installation? (y/n)" "y" CONFIRM
    [[ "$CONFIRM" =~ ^[Yy]$ ]] || { msg_warn "Cancelled."; return 0; }

    _write_and_start_tcptun_service \
        "$TUN_ID" "$IFNAME" "$MODE_STR" "$LOCAL_REAL" "$REMOTE_REAL" "$IF_WAN" \
        "$PORT" "$STREAMS" "$RACE_DATA" "$RACE_SMALL" "${STREAM_TTL:-0}" "${OBFS:-none}" "${ECMP_GUARD:-1}" \
        "$LOCAL_SPOOF" "$REMOTE_SPOOF" "$PSK" "$LOCAL_TUN" "$REMOTE_TUN" "$MTU" || return 1

    msg_ok "TCP-TUN ${IFNAME} installed and started!"
}

_write_and_start_tcptun_service() {
    local TUN_ID="$1" IFNAME="$2" MODE_STR="$3" LOCAL_REAL="$4" REMOTE_REAL="$5" IF_WAN="$6"
    local PORT="$7" STREAMS="$8" RACE_DATA="$9" RACE_SMALL="${10}" STREAM_TTL="${11:-0}" OBFS="${12:-none}" ECMP_GUARD="${13:-1}"
    local LOCAL_SPOOF="${14:-$LOCAL_REAL}" REMOTE_SPOOF="${15:-$REMOTE_REAL}" PSK="${16}" LOCAL_TUN="${17}" REMOTE_TUN="${18}" MTU="${19:-1400}" DIRECTION="${20:-direct}" PORT_SPAN="${21:-1}"

    [[ "$PORT" =~ ^[0-9]+$ ]] && [ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || { msg_err "Invalid TCP port: ${PORT}"; return 1; }
    [[ "$PORT_SPAN" =~ ^[0-9]+$ ]] && [ "$PORT_SPAN" -ge 1 ] && [ "$PORT_SPAN" -le 16 ] || PORT_SPAN=1
    [ $((PORT + PORT_SPAN - 1)) -le 65535 ] || { msg_err "Invalid TCP port span: ${PORT}..$((PORT + PORT_SPAN - 1))"; return 1; }
    [[ "$STREAMS" =~ ^[0-9]+$ ]] && [ "$STREAMS" -ge 1 ] && [ "$STREAMS" -le 16 ] || STREAMS=8
    [[ "$RACE_DATA" =~ ^[0-9]+$ ]] && [ "$RACE_DATA" -ge 1 ] && [ "$RACE_DATA" -le 4 ] || RACE_DATA=2
    [[ "$RACE_SMALL" =~ ^[0-9]+$ ]] && [ "$RACE_SMALL" -ge 1 ] && [ "$RACE_SMALL" -le 6 ] || RACE_SMALL=3
    [[ "$STREAM_TTL" =~ ^[0-9]+$ ]] && [ "$STREAM_TTL" -ge 0 ] && [ "$STREAM_TTL" -le 3600 ] || STREAM_TTL=0
    [ "$OBFS" = "xor" ] || OBFS="none"
    [ "$ECMP_GUARD" = "0" ] || ECMP_GUARD="1"
    [[ "$MTU" =~ ^[0-9]+$ ]] && [ "$MTU" -ge 1200 ] && [ "$MTU" -le 1460 ] || MTU=1400
    [ -z "$PSK" ] && PSK="xmanager-tcptun-${TUN_ID}"
    LOCAL_SPOOF="${LOCAL_SPOOF:-$LOCAL_REAL}"
    REMOTE_SPOOF="${REMOTE_SPOOF:-$REMOTE_REAL}"

    if [ -z "$IF_WAN" ]; then
        IF_WAN=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="dev") {print $(i+1); exit}}')
        [ -z "$IF_WAN" ] && IF_WAN=$(ip route 2>/dev/null | awk '/default/ {print $5; exit}')
    fi

    local DO_IN_SPOOF=0 DO_OUT_SPOOF=0
    [ -n "$REMOTE_SPOOF" ] && [ "$REMOTE_SPOOF" != "$REMOTE_REAL" ] && [ "$REMOTE_REAL" != "0.0.0.0" ] && DO_IN_SPOOF=1
    [ -n "$LOCAL_SPOOF" ] && [ "$LOCAL_SPOOF" != "$LOCAL_REAL" ] && DO_OUT_SPOOF=1
    if [ "$DO_IN_SPOOF" -eq 1 ] || [ "$DO_OUT_SPOOF" -eq 1 ]; then
        validate_ipv4 "$LOCAL_REAL" || { msg_err "Half-Spoof requires valid local public IPv4 (got '${LOCAL_REAL}')"; return 1; }
        validate_ipv4 "$REMOTE_REAL" && [ "$REMOTE_REAL" != "0.0.0.0" ] || { msg_err "Half-Spoof requires valid peer public IPv4 (got '${REMOTE_REAL}')"; return 1; }
        validate_ipv4 "$LOCAL_SPOOF" || { msg_err "Half-Spoof requires valid local spoof IPv4 (got '${LOCAL_SPOOF}')"; return 1; }
        [ "$REMOTE_SPOOF" = "0.0.0.0" ] || validate_ipv4 "$REMOTE_SPOOF" || { msg_err "Half-Spoof requires valid remote spoof IPv4 (got '${REMOTE_SPOOF}')"; return 1; }
        [[ "$IF_WAN" =~ ^[a-zA-Z0-9_.:-]+$ ]] || { msg_err "Half-Spoof could not determine valid WAN interface (got '${IF_WAN}')"; return 1; }
        command -v nft >/dev/null 2>&1 || { msg_err "nftables ('nft') is required for Half-Spoof"; return 1; }
    fi

    systemctl stop "tcptun-watchdog-${TUN_ID}.timer" "tcptun-keepalive-${TUN_ID}.service" "tcptun-tunnel-${TUN_ID}.service" 2>/dev/null || true
    apply_kernel_tuning
    mkdir -p "$CFG_DIR"

    local CONF_FILE="${CFG_DIR}/tcptun-${TUN_ID}.conf"
    cat <<EOF >"$CONF_FILE"
TUN_ID=${TUN_ID}
IFNAME=${IFNAME}
MODE=${MODE_STR}
DIRECTION=${DIRECTION}
LOCAL_REAL=${LOCAL_REAL}
REMOTE_REAL=${REMOTE_REAL}
IF_WAN=${IF_WAN}
PORT=${PORT}
PORT_SPAN=${PORT_SPAN}
STREAMS=${STREAMS}
RACE_DATA=${RACE_DATA}
RACE_SMALL=${RACE_SMALL}
STREAM_TTL=${STREAM_TTL}
OBFS=${OBFS}
ECMP_GUARD=${ECMP_GUARD}
LOCAL_SPOOF=${LOCAL_SPOOF}
REMOTE_SPOOF=${REMOTE_SPOOF}
PSK=${PSK}
LOCAL_TUN=${LOCAL_TUN}
REMOTE_TUN=${REMOTE_TUN}
MTU=${MTU}
EOF
    chmod 600 "$CONF_FILE"

    local NFT_SPOOF_TABLE="xfwd_tcptun_${TUN_ID}_spoof"
    local UP_SCRIPT="${SCRIPTS_DIR}/tcptun-up-${TUN_ID}.sh"
    local DOWN_SCRIPT="${SCRIPTS_DIR}/tcptun-down-${TUN_ID}.sh"
    local PORT_MATCH_EXPR="${PORT}"
    [ "$PORT_SPAN" -gt 1 ] && PORT_MATCH_EXPR="${PORT}-$((PORT + PORT_SPAN - 1))"
    local IN_PORT_MATCH="tcp dport ${PORT_MATCH_EXPR}"
    local OUT_PORT_MATCH="tcp sport ${PORT_MATCH_EXPR}"
    if [ "$MODE_STR" = "client" ]; then
        IN_PORT_MATCH="tcp sport ${PORT_MATCH_EXPR}"
        OUT_PORT_MATCH="tcp dport ${PORT_MATCH_EXPR}"
    fi

    cat <<EOF >"$UP_SCRIPT"
#!/bin/bash
set -e
ip link set dev ${IFNAME} mtu ${MTU} up
# Prevent virtual TUN TX drops (qlen 500->5000) and GSO/GRO packet-train stalls
ip link set dev ${IFNAME} txqueuelen 5000 >/dev/null 2>&1 || true
[ -n "${IF_WAN}" ] && ip link set dev "${IF_WAN}" txqueuelen 10000 >/dev/null 2>&1 || true
if command -v ethtool &>/dev/null; then
    ethtool -K ${IFNAME} tso off gso off gro off >/dev/null 2>&1 || true
fi
_xfwd_cpus=\$(nproc 2>/dev/null || echo 1)
if [[ "\$_xfwd_cpus" =~ ^[0-9]+$ ]] && [ "\$_xfwd_cpus" -gt 1 ]; then
    [ "\$_xfwd_cpus" -gt 32 ] && _xfwd_cpus=32
    _xfwd_mask=\$(python3 -c "print(format((1 << \${_xfwd_cpus}) - 1, 'x'))" 2>/dev/null || awk -v n="\$_xfwd_cpus" 'BEGIN{m=1; for(i=0;i<n;i++) m*=2; printf "%x", m-1}')
    if [ -n "\$_xfwd_mask" ]; then
        sysctl -qw net.core.rps_sock_flow_entries=32768 >/dev/null 2>&1 || true
        for _q in /sys/class/net/${IFNAME}/queues/rx-*; do
            [ -w "\${_q}/rps_cpus" ] && echo "\$_xfwd_mask" > "\${_q}/rps_cpus" 2>/dev/null || true
            [ -w "\${_q}/rps_flow_cnt" ] && echo 32768 > "\${_q}/rps_flow_cnt" 2>/dev/null || true
        done
        if [ -n "${IF_WAN}" ]; then
            for _q in /sys/class/net/${IF_WAN}/queues/rx-*; do
                _cur=\$(tr -d '0,\r\n[:space:]' < "\${_q}/rps_cpus" 2>/dev/null || true)
                [ -z "\$_cur" ] && [ -w "\${_q}/rps_cpus" ] && echo "\$_xfwd_mask" > "\${_q}/rps_cpus" 2>/dev/null || true
                [ -w "\${_q}/rps_flow_cnt" ] && echo 4096 > "\${_q}/rps_flow_cnt" 2>/dev/null || true
            done
        fi
    fi
fi
ip addr replace ${LOCAL_TUN} dev ${IFNAME}
sysctl -w net.ipv4.conf.${IFNAME}.rp_filter=0 >/dev/null 2>&1 || true
# Prevent kernel 'TCP: too many orphaned sockets' RSTs during DSR & stream-ttl rotation under high concurrency.
_xfwd_orphans=\$(cat /proc/sys/net/ipv4/tcp_max_orphans 2>/dev/null || echo 0)
if [[ "\$_xfwd_orphans" =~ ^[0-9]+$ ]] && [ "\$_xfwd_orphans" -lt 262144 ]; then
    sysctl -qw net.ipv4.tcp_max_orphans=262144 >/dev/null 2>&1 || true
fi
if [ "${DO_IN_SPOOF}" -eq 1 ] || [ "${DO_OUT_SPOOF}" -eq 1 ]; then
    if [ "${DO_OUT_SPOOF}" -eq 1 ]; then
        # Disable TX checksum offload so stateless ip saddr set updates TCP checksums cleanly in software.
        ethtool -K "${IF_WAN}" tx off >/dev/null 2>&1 || true
    fi
    # Pre-validate before replacing so an invalid ruleset never leaves the tunnel without its spoof table.
    IFS= read -r -d '' NFT_SPOOF_RULES <<'NFTEOF' || true
table ip ${NFT_SPOOF_TABLE}
delete table ip ${NFT_SPOOF_TABLE}
table ip ${NFT_SPOOF_TABLE} {
    chain prerouting {
        type filter hook prerouting priority -300; policy accept;
$( if [ "$DO_IN_SPOOF" -eq 1 ]; then
    # Restore spoofed return data packets and also notrack unspoofed SYN-ACK/RST from REMOTE_REAL.
    echo "        ${IN_PORT_MATCH} iifname \"${IF_WAN}\" ip saddr ${REMOTE_SPOOF} ip daddr ${LOCAL_REAL} ip saddr set ${REMOTE_REAL} notrack"
    echo "        ${IN_PORT_MATCH} iifname \"${IF_WAN}\" ip saddr ${REMOTE_REAL} ip daddr ${LOCAL_REAL} notrack"
else
    echo "        ${IN_PORT_MATCH} iifname \"${IF_WAN}\" ip saddr ${REMOTE_REAL} ip daddr ${LOCAL_REAL} notrack"
fi )
    }
    chain output {
        type filter hook output priority -300; policy accept;
        ${OUT_PORT_MATCH} oifname "${IF_WAN}" ip saddr ${LOCAL_REAL} ip daddr ${REMOTE_REAL} notrack
    }
$( if [ "$DO_OUT_SPOOF" -eq 1 ]; then
    echo "    chain postrouting {"
    echo "        type filter hook postrouting priority 300; policy accept;"
    # Keep SYN/SYN-ACK and RST symmetric on real IPs so stateful border firewalls allow handshakes and stream-ttl rotation.
    echo "        ${OUT_PORT_MATCH} oifname \"${IF_WAN}\" ip saddr ${LOCAL_REAL} ip daddr ${REMOTE_REAL} tcp flags & (syn|rst) == 0 ip saddr set ${LOCAL_SPOOF}"
    echo "    }"
fi )
}
NFTEOF
    printf '%s\n' "\$NFT_SPOOF_RULES" | nft -c -f -
    printf '%s\n' "\$NFT_SPOOF_RULES" | nft -f -
else
    nft delete table ip ${NFT_SPOOF_TABLE} 2>/dev/null || true
fi
if [ -f /run/xforwarder/dsr_direct_routes.json ]; then
    XFWD_TID=\$(python3 -c "import json; d=json.load(open('/run/xforwarder/dsr_direct_routes.json')); print(next((s['table_id'] for s in d.get('slots',[]) if s.get('iface')=='${IFNAME}'), ''))" 2>/dev/null || true)
    if [ -n "\$XFWD_TID" ]; then
        ip route replace default dev ${IFNAME} table "\$XFWD_TID" >/dev/null 2>&1 || true
    fi
fi
EOF
    chmod +x "$UP_SCRIPT"

    cat <<EOF >"$DOWN_SCRIPT"
#!/bin/bash
nft delete table ip ${NFT_SPOOF_TABLE} 2>/dev/null || true
EOF
    chmod +x "$DOWN_SCRIPT"

    local EXEC_ARGS="--mode ${MODE_STR} --ifname ${IFNAME} --port ${PORT} --streams ${STREAMS} --race ${RACE_DATA} --race-small ${RACE_SMALL} --psk ${PSK}"
    [ "$PORT_SPAN" -gt 1 ] && EXEC_ARGS="${EXEC_ARGS} --port-span ${PORT_SPAN}"
    [ "$STREAM_TTL" -gt 0 ] && EXEC_ARGS="${EXEC_ARGS} --stream-ttl ${STREAM_TTL}"
    [ "$OBFS" = "xor" ] && EXEC_ARGS="${EXEC_ARGS} --obfs xor"
    [ "$ECMP_GUARD" = "0" ] && EXEC_ARGS="${EXEC_ARGS} --ecmp-guard 0"
    if [ "$MODE_STR" = "client" ]; then
        EXEC_ARGS="${EXEC_ARGS} --remote ${REMOTE_REAL}"
        if [ -n "$LOCAL_REAL" ] && [ "$LOCAL_REAL" != "0.0.0.0" ]; then
            EXEC_ARGS="${EXEC_ARGS} --local-ip ${LOCAL_REAL}"
        fi
    fi

    cat <<EOF >"${SYSTEMD_DIR}/tcptun-tunnel-${TUN_ID}.service"
[Unit]
Description=XManager TCP-TUN Tunnel (${IFNAME})
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=${TCPTUN_BIN} ${EXEC_ARGS}
ExecStartPost=/bin/bash -c 'sleep 1 && ${UP_SCRIPT}'
ExecStopPost=-${DOWN_SCRIPT}
Restart=always
RestartSec=2
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
EOF

    cat <<EOF >"${SYSTEMD_DIR}/tcptun-keepalive-${TUN_ID}.service"
[Unit]
Description=XManager TCP-TUN Keepalive (${IFNAME})
After=tcptun-tunnel-${TUN_ID}.service
Requires=tcptun-tunnel-${TUN_ID}.service

[Service]
Type=simple
ExecStart=/bin/bash -c 'while true; do ping -c 1 -W 2 ${REMOTE_TUN} >/dev/null 2>&1 || true; sleep 5; done'
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

    # Watchdog skips restart when rx_bytes advances during load-induced ICMP delays to avoid restart loops.
    cat <<EOF >"${SYSTEMD_DIR}/tcptun-watchdog-${TUN_ID}.service"
[Unit]
Description=XManager TCP-TUN Watchdog Check (${IFNAME})

[Service]
Type=oneshot
ExecStart=/bin/bash -c 'if ! ip link show ${IFNAME} >/dev/null 2>&1; then systemctl restart tcptun-tunnel-${TUN_ID}.service; elif ! ping -c 5 -i 0.4 -W 3 ${REMOTE_TUN} >/dev/null 2>&1; then rx1=\$(cat /sys/class/net/${IFNAME}/statistics/rx_bytes 2>/dev/null || echo 0); sleep 3; rx2=\$(cat /sys/class/net/${IFNAME}/statistics/rx_bytes 2>/dev/null || echo 0); if [[ "\$rx1" =~ ^[0-9]+$ && "\$rx2" =~ ^[0-9]+$ && "\$rx2" -gt "\$rx1" ]]; then exit 0; fi; if ! ping -c 5 -i 0.4 -W 3 ${REMOTE_TUN} >/dev/null 2>&1; then systemctl restart tcptun-tunnel-${TUN_ID}.service; fi; fi'
EOF

    cat <<EOF >"${SYSTEMD_DIR}/tcptun-watchdog-${TUN_ID}.timer"
[Unit]
Description=XManager TCP-TUN Watchdog Timer (${IFNAME})

[Timer]
OnBootSec=20s
OnUnitActiveSec=10s
AccuracySec=2s

[Install]
WantedBy=timers.target
EOF

    systemctl daemon-reload
    systemctl enable --now "tcptun-tunnel-${TUN_ID}.service" || return 1
    systemctl enable --now "tcptun-keepalive-${TUN_ID}.service" || true
    systemctl enable --now "tcptun-watchdog-${TUN_ID}.timer" || true
    return 0
}

status_tunnel() {
    print_header
    echo -e "${BOLD}  TCP-TUN Status & Live Diagnostics${NC}"
    print_line
    shopt -s nullglob
    local files=("${CFG_DIR}"/tcptun-*.conf)
    if [ ${#files[@]} -eq 0 ]; then
        msg_warn "No TCP-TUN tunnels configured."
        return 0
    fi
    for f in "${files[@]}"; do
        # shellcheck disable=SC1090
        source "$f"
        local st
        st=$(systemctl is-active "tcptun-tunnel-${TUN_ID}.service" 2>/dev/null || echo "inactive")
        echo -e "  Interface: ${CYAN}${IFNAME}${NC} | Mode: ${MODE} | Port: ${PORT} | Streams: ${STREAMS} | Status: ${GREEN}${st}${NC}"
        ip -s link show "$IFNAME" 2>/dev/null | sed 's/^/    /' || echo "    Interface down"
        echo -n "    Ping ${REMOTE_TUN}: "
        ping -c 5 -i 0.2 -W 1 "$REMOTE_TUN" 2>/dev/null | tail -n 2 | tr '\n' ' ' || echo "unreachable"
        echo ""
        print_line
    done
}

uninstall_tunnel() {
    print_header
    local TUN_ID
    read_input "Tunnel ID to uninstall" "10" TUN_ID
    [[ "$TUN_ID" =~ ^[0-9]+$ ]] || { msg_err "Invalid Tunnel ID."; return 1; }

    systemctl disable --now "tcptun-watchdog-${TUN_ID}.timer" 2>/dev/null || true
    systemctl disable --now "tcptun-keepalive-${TUN_ID}.service" 2>/dev/null || true
    systemctl disable --now "tcptun-tunnel-${TUN_ID}.service" 2>/dev/null || true

    nft delete table ip "xfwd_tcptun_${TUN_ID}_spoof" 2>/dev/null || true
    rm -f "${SYSTEMD_DIR}/tcptun-watchdog-${TUN_ID}.timer" \
          "${SYSTEMD_DIR}/tcptun-watchdog-${TUN_ID}.service" \
          "${SYSTEMD_DIR}/tcptun-keepalive-${TUN_ID}.service" \
          "${SYSTEMD_DIR}/tcptun-tunnel-${TUN_ID}.service" \
          "${SCRIPTS_DIR}/tcptun-up-${TUN_ID}.sh" \
          "${SCRIPTS_DIR}/tcptun-down-${TUN_ID}.sh" \
          "${CFG_DIR}/tcptun-${TUN_ID}.conf"

    ip link del "tcptun${TUN_ID}" 2>/dev/null || true
    systemctl daemon-reload
    msg_ok "Uninstalled TCP-TUN tcptun${TUN_ID}."
}

main_menu() {
    check_root
    while true; do
        print_header
        echo -e "  ${CYAN}1)${NC} Install / Configure TCP-TUN Tunnel"
        echo -e "  ${CYAN}2)${NC} Status & Live Diagnostics"
        echo -e "  ${CYAN}3)${NC} Uninstall Tunnel"
        echo -e "  ${CYAN}4)${NC} Apply Kernel TCP/BBR Tuning"
        echo -e "  ${CYAN}0)${NC} Exit"
        print_line
        local CHOICE
        read_input "Select option" "1" CHOICE
        case "$CHOICE" in
            1) install_tunnel; read -r -p "  Press Enter to continue..." ;;
            2) status_tunnel; read -r -p "  Press Enter to continue..." ;;
            3) uninstall_tunnel; read -r -p "  Press Enter to continue..." ;;
            4) apply_kernel_tuning; read -r -p "  Press Enter to continue..." ;;
            0) exit 0 ;;
            *) msg_err "Invalid option"; sleep 1 ;;
        esac
    done
}

tcptun_json_escape() {
    local s="$1"
    s="${s//\\/\\\\}"
    s="${s//\"/\\\"}"
    s="${s//$'\n'/\\n}"
    s="${s//$'\r'/}"
    printf '%s' "$s"
}

cli_tcptun_list_json() {
    shopt -s nullglob
    local files=("${CFG_DIR}"/tcptun-*.conf)
    printf '['
    local first=1 f st link_up role
    for f in "${files[@]}"; do
        [ -f "$f" ] || continue
        local TUN_ID="" IFNAME="" MODE="" LOCAL_REAL="" REMOTE_REAL="" PORT="" PORT_SPAN="1" STREAMS="" RACE_DATA="2" RACE_SMALL="3" STREAM_TTL="0" OBFS="none" ECMP_GUARD="1" LOCAL_SPOOF="" REMOTE_SPOOF="" PSK="" LOCAL_TUN="" REMOTE_TUN="" MTU="1400"
        # shellcheck disable=SC1090
        source "$f"
        [ -n "$TUN_ID" ] || continue
        role="iran"
        [ "$MODE" = "server" ] && role="kharej"
        st=$(systemctl is-active "tcptun-tunnel-${TUN_ID}.service" 2>/dev/null || echo "inactive")
        link_up="false"
        ip link show dev "${IFNAME}" 2>/dev/null | grep -q "UP" && link_up="true"
        [ $first -eq 0 ] && printf ','
        first=0
        printf '{"id":%s,"protocol":"tcp_tun","ifname":"%s","role":"%s","mode":"%s","local_real":"%s","remote_real":"%s","local_tun":"%s","remote_tun":"%s","mtu":%s,"port":%s,"port_span":%s,"streams":%s,"race":%s,"race_small":%s,"stream_ttl":%s,"obfs":"%s","ecmp_guard":%s,"local_spoof":"%s","remote_spoof":"%s","service":"tcptun-tunnel-%s.service","status":"%s","link_up":%s}' \
            "$TUN_ID" "$(tcptun_json_escape "$IFNAME")" "$role" "$(tcptun_json_escape "$MODE")" \
            "$(tcptun_json_escape "$LOCAL_REAL")" "$(tcptun_json_escape "$REMOTE_REAL")" \
            "$(tcptun_json_escape "$LOCAL_TUN")" "$(tcptun_json_escape "$REMOTE_TUN")" \
            "${MTU:-1400}" "${PORT:-443}" "${PORT_SPAN:-1}" "${STREAMS:-8}" "${RACE_DATA:-2}" "${RACE_SMALL:-3}" "${STREAM_TTL:-0}" \
            "$(tcptun_json_escape "${OBFS:-none}")" "${ECMP_GUARD:-1}" \
            "$(tcptun_json_escape "${LOCAL_SPOOF:-}")" "$(tcptun_json_escape "${REMOTE_SPOOF:-}")" \
            "$TUN_ID" "$(tcptun_json_escape "$st")" "$link_up"
    done
    printf ']\n'
}

cli_tcptun_install() {
    local TUN_ID="$1" ROLE_IN="$2" LOCAL_REAL="$3" REMOTE_REAL="$4"
    local PORT="${5:-443}" STREAMS="${6:-8}" RACE_DATA="${7:-2}" RACE_SMALL="${8:-3}"
    local PSK="${9:-}" SUBNET_PREFIX="${10:-}" MTU="${11:-1400}" STREAM_TTL="${12:-0}"
    local OBFS="${13:-none}" ECMP_GUARD="${14:-1}" LOCAL_SPOOF="${15:-}" REMOTE_SPOOF="${16:-}"
    local IF_WAN="${17:-}" HALF_SPOOF="${18:-0}" DIRECTION="${19:-direct}" PORT_SPAN="${20:-1}"
    DIRECTION=$(echo "$DIRECTION" | tr '[:upper:]' '[:lower:]')
    [ "$DIRECTION" != "reverse" ] && DIRECTION="direct"

    [[ "$TUN_ID" =~ ^[0-9]+$ ]] && [ "$TUN_ID" -ge 1 ] && [ "$TUN_ID" -le 254 ] || { msg_err "Invalid Tunnel ID: ${TUN_ID}"; return 1; }
    [ "$ROLE_IN" = "iran" ] || [ "$ROLE_IN" = "kharej" ] || [ "$ROLE_IN" = "client" ] || [ "$ROLE_IN" = "server" ] || { msg_err "Invalid role: ${ROLE_IN}"; return 1; }

    export DEBIAN_FRONTEND=noninteractive
    ensure_tcptun_binary || return 1

    local IFNAME="tcptun${TUN_ID}"
    if [ -z "$LOCAL_REAL" ]; then
        LOCAL_REAL=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1); exit}')
    fi
    validate_ipv4 "$LOCAL_REAL" || { msg_err "Invalid local_real IPv4: ${LOCAL_REAL}"; return 1; }

    local IS_IRAN=0
    if [ "$ROLE_IN" = "iran" ] || [ "$ROLE_IN" = "client" ]; then
        IS_IRAN=1
        validate_ipv4 "$REMOTE_REAL" || { msg_err "Invalid remote_real IPv4: ${REMOTE_REAL}"; return 1; }
    else
        [ -z "$REMOTE_REAL" ] && REMOTE_REAL="0.0.0.0"
        if [ "$REMOTE_REAL" != "0.0.0.0" ]; then
            validate_ipv4 "$REMOTE_REAL" || { msg_err "Invalid remote_real IPv4: ${REMOTE_REAL}"; return 1; }
        fi
    fi

    if [ "$HALF_SPOOF" = "1" ]; then
        local WHITE_IP="194.225.152.${TUN_ID}"
        if [ "$IS_IRAN" -eq 1 ]; then
            LOCAL_SPOOF="${LOCAL_SPOOF:-$LOCAL_REAL}"
            REMOTE_SPOOF="${REMOTE_SPOOF:-$WHITE_IP}"
        else
            LOCAL_SPOOF="${LOCAL_SPOOF:-$WHITE_IP}"
            REMOTE_SPOOF="${REMOTE_SPOOF:-$REMOTE_REAL}"
        fi
    fi
    LOCAL_SPOOF="${LOCAL_SPOOF:-$LOCAL_REAL}"
    REMOTE_SPOOF="${REMOTE_SPOOF:-$REMOTE_REAL}"
    validate_ipv4 "$LOCAL_SPOOF" || { msg_err "Invalid local_spoof IPv4: ${LOCAL_SPOOF}"; return 1; }
    [ "$REMOTE_SPOOF" = "0.0.0.0" ] || validate_ipv4 "$REMOTE_SPOOF" || { msg_err "Invalid remote_spoof IPv4: ${REMOTE_SPOOF}"; return 1; }

    [ -z "$SUBNET_PREFIX" ] && SUBNET_PREFIX=$(find_free_tunnel_subnet "$TUN_ID")
    local LOCAL_TUN REMOTE_TUN MODE_STR
    if [ "$IS_IRAN" -eq 1 ]; then
        LOCAL_TUN="${SUBNET_PREFIX}.1/30"
        REMOTE_TUN="${SUBNET_PREFIX}.2"
        MODE_STR=$([ "$DIRECTION" = "reverse" ] && echo "server" || echo "client")
    else
        LOCAL_TUN="${SUBNET_PREFIX}.2/30"
        REMOTE_TUN="${SUBNET_PREFIX}.1"
        MODE_STR=$([ "$DIRECTION" = "reverse" ] && echo "client" || echo "server")
    fi
    if [ "$MODE_STR" = "client" ]; then
        validate_ipv4 "$REMOTE_REAL" && [ "$REMOTE_REAL" != "0.0.0.0" ] || { msg_err "Client mode requires valid peer IPv4 (got '${REMOTE_REAL}')"; return 1; }
    fi

    _write_and_start_tcptun_service \
        "$TUN_ID" "$IFNAME" "$MODE_STR" "$LOCAL_REAL" "$REMOTE_REAL" "$IF_WAN" \
        "$PORT" "$STREAMS" "$RACE_DATA" "$RACE_SMALL" "$STREAM_TTL" "$OBFS" "$ECMP_GUARD" \
        "$LOCAL_SPOOF" "$REMOTE_SPOOF" "$PSK" "$LOCAL_TUN" "$REMOTE_TUN" "$MTU" "$DIRECTION" "$PORT_SPAN"
    return $?
}

cli_tcptun_uninstall() {
    local TUN_ID="$1"
    [[ "$TUN_ID" =~ ^[0-9]+$ ]] || { msg_err "Invalid Tunnel ID: ${TUN_ID}"; return 1; }
    systemctl disable "tcptun-watchdog-${TUN_ID}.timer" "tcptun-watchdog-${TUN_ID}.service" "tcptun-keepalive-${TUN_ID}.service" "tcptun-tunnel-${TUN_ID}.service" 2>/dev/null || true
    systemctl stop "tcptun-watchdog-${TUN_ID}.timer" 2>/dev/null || true
    if ! timeout 12 systemctl stop "tcptun-watchdog-${TUN_ID}.service" "tcptun-keepalive-${TUN_ID}.service" "tcptun-tunnel-${TUN_ID}.service" 2>/dev/null; then
        systemctl kill -s SIGKILL "tcptun-watchdog-${TUN_ID}.service" "tcptun-keepalive-${TUN_ID}.service" "tcptun-tunnel-${TUN_ID}.service" 2>/dev/null || true
    fi
    pkill -9 -f "tcptun.*--ifname tcptun${TUN_ID}([[:space:]]|$)" 2>/dev/null || true
    nft delete table ip "xfwd_tcptun_${TUN_ID}_spoof" 2>/dev/null || true
    rm -f "${SYSTEMD_DIR}/tcptun-watchdog-${TUN_ID}.timer" \
          "${SYSTEMD_DIR}/tcptun-watchdog-${TUN_ID}.service" \
          "${SYSTEMD_DIR}/tcptun-keepalive-${TUN_ID}.service" \
          "${SYSTEMD_DIR}/tcptun-tunnel-${TUN_ID}.service" \
          "${SCRIPTS_DIR}/tcptun-up-${TUN_ID}.sh" \
          "${SCRIPTS_DIR}/tcptun-down-${TUN_ID}.sh" \
          "${SCRIPTS_DIR}/tcptun${TUN_ID}-up.sh" \
          "${CFG_DIR}/tcptun-${TUN_ID}.conf"
    ip link set dev "tcptun${TUN_ID}" down 2>/dev/null || true
    ip link del "tcptun${TUN_ID}" 2>/dev/null || true
    systemctl daemon-reload
    systemctl reset-failed 2>/dev/null || true
    return 0
}

# ─── Entry Point ──────────────────────────────────────────────────
if [ "${1:-}" = "-v" ] || [ "${1:-}" = "--version" ]; then
    echo "TCP-TUN Tunnel Manager v${VERSION}"
    exit 0
fi

check_root

if [ $# -gt 0 ]; then
    CLI_ACTION="" CLI_NONINTERACTIVE=0 CLI_JSON=0 CLI_ID="" CLI_ROLE=""
    CLI_LOCAL_IP="" CLI_REMOTE_IP="" CLI_PORT="443" CLI_PORT_SPAN="1" CLI_STREAMS="8"
    CLI_RACE="2" CLI_RACE_SMALL="3" CLI_STREAM_TTL="0" CLI_OBFS="none" CLI_ECMP_GUARD="1"
    CLI_LOCAL_SPOOF="" CLI_REMOTE_SPOOF="" CLI_HALF_SPOOF="0" CLI_WAN="" CLI_DIRECTION="direct"
    CLI_PSK="" CLI_SUBNET="" CLI_MTU="1400"
    while [ $# -gt 0 ]; do
        case "$1" in
            --non-interactive) CLI_NONINTERACTIVE=1; shift ;;
            --json) CLI_JSON=1; shift ;;
            --half-spoof) CLI_HALF_SPOOF="1"; shift ;;
            --direction) CLI_DIRECTION="${2:-direct}"; shift 2 ;;
            --action) CLI_ACTION="${2:-}"; shift 2 ;;
            --id) CLI_ID="${2:-}"; shift 2 ;;
            --role) CLI_ROLE="${2:-}"; shift 2 ;;
            --local-ip) CLI_LOCAL_IP="${2:-}"; shift 2 ;;
            --remote-ip) CLI_REMOTE_IP="${2:-}"; shift 2 ;;
            --port) CLI_PORT="${2:-}"; shift 2 ;;
            --port-span) CLI_PORT_SPAN="${2:-1}"; shift 2 ;;
            --streams) CLI_STREAMS="${2:-}"; shift 2 ;;
            --race) CLI_RACE="${2:-}"; shift 2 ;;
            --race-small) CLI_RACE_SMALL="${2:-}"; shift 2 ;;
            --stream-ttl) CLI_STREAM_TTL="${2:-0}"; shift 2 ;;
            --obfs) CLI_OBFS="${2:-none}"; shift 2 ;;
            --ecmp-guard) CLI_ECMP_GUARD="${2:-1}"; shift 2 ;;
            --local-spoof) CLI_LOCAL_SPOOF="${2:-}"; shift 2 ;;
            --remote-spoof) CLI_REMOTE_SPOOF="${2:-}"; shift 2 ;;
            --psk) CLI_PSK="${2:-}"; shift 2 ;;
            --subnet) CLI_SUBNET="${2:-}"; shift 2 ;;
            --mtu) CLI_MTU="${2:-}"; shift 2 ;;
            --wan) CLI_WAN="${2:-}"; shift 2 ;;
            *) msg_err "Unknown argument: $1"; exit 2 ;;
        esac
    done
    case "$CLI_ACTION" in
        list)
            cli_tcptun_list_json
            exit 0 ;;
        install)
            cli_tcptun_install "$CLI_ID" "$CLI_ROLE" "$CLI_LOCAL_IP" "$CLI_REMOTE_IP" "$CLI_PORT" "$CLI_STREAMS" "$CLI_RACE" "$CLI_RACE_SMALL" "$CLI_PSK" "$CLI_SUBNET" "$CLI_MTU" "$CLI_STREAM_TTL" "$CLI_OBFS" "$CLI_ECMP_GUARD" "$CLI_LOCAL_SPOOF" "$CLI_REMOTE_SPOOF" "$CLI_WAN" "$CLI_HALF_SPOOF" "$CLI_DIRECTION" "$CLI_PORT_SPAN"
            rc=$?
            [ "$CLI_JSON" -eq 1 ] && [ $rc -eq 0 ] && cli_tcptun_list_json
            exit $rc ;;
        uninstall)
            cli_tcptun_uninstall "$CLI_ID"
            exit $? ;;
        start)
            [[ "$CLI_ID" =~ ^[0-9]+$ ]] || exit 1
            systemctl start "tcptun-tunnel-${CLI_ID}.service" "tcptun-keepalive-${CLI_ID}.service" "tcptun-watchdog-${CLI_ID}.timer"
            exit $? ;;
        stop)
            [[ "$CLI_ID" =~ ^[0-9]+$ ]] || exit 1
            systemctl stop "tcptun-watchdog-${CLI_ID}.timer" "tcptun-keepalive-${CLI_ID}.service" "tcptun-tunnel-${CLI_ID}.service"
            exit $? ;;
        restart)
            [[ "$CLI_ID" =~ ^[0-9]+$ ]] || exit 1
            systemctl restart "tcptun-tunnel-${CLI_ID}.service" "tcptun-keepalive-${CLI_ID}.service" "tcptun-watchdog-${CLI_ID}.timer"
            exit $? ;;
        optimize)
            ensure_tcptun_binary || exit 1
            apply_kernel_tuning
            if [[ "$CLI_ID" =~ ^[0-9]+$ ]] && systemctl is-active --quiet "tcptun-tunnel-${CLI_ID}.service" 2>/dev/null; then
                systemctl restart "tcptun-tunnel-${CLI_ID}.service" "tcptun-keepalive-${CLI_ID}.service" "tcptun-watchdog-${CLI_ID}.timer" || true
            fi
            exit 0 ;;
        *)
            msg_err "Unsupported --action '${CLI_ACTION}'"
            exit 2 ;;
    esac
fi

main_menu
