#!/bin/bash

# ╔════════════════════════════════════════════════════════════════╗
# ║  ESP (IPSEC XFRM) TUNNEL & DIRECT-RETURN MANAGER v1.1.7        ║
# ║  Route-Based XFRM (espN) + IKEv2/strongSwan + Raw/UDP-Asym ESP ║
# ║  Supports XForwarder DSR (SYN-ACK/Direct) & Standalone Relay   ║
# ╚════════════════════════════════════════════════════════════════╝

VERSION="1.1.7"
DEFAULT_IKE_PORT="4501"

# ─── Colors ───────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; CYAN='\033[0;36m'; MAGENTA='\033[0;35m'
WHITE='\033[1;37m'; DIM='\033[2m'; BOLD='\033[1m'; NC='\033[0m'

# ─── Paths ────────────────────────────────────────────────────────
SCRIPTS_DIR="/usr/local/bin"
SYSTEMD_DIR="/etc/systemd/system"
SWANCTL_DIR="/etc/swanctl/conf.d"
STRONGSWAN_DIR="/etc/strongswan.d"
ESP_CFG_DIR="/etc/xmanager-esp"
STATE_DIR="/run/xmanager-esp"

# ─── UI Helpers ───────────────────────────────────────────────────
print_line() { echo -e "${CYAN}────────────────────────────────────────────────────${NC}"; }
print_double_line() { echo -e "${CYAN}════════════════════════════════════════════════════${NC}"; }

print_header() {
    clear 2>/dev/null || true
    echo ""
    echo -e "${CYAN}${BOLD}"
    echo " ╔════════════════════════════════════════════════╗"
    echo " ║     ESP / XFRM TUNNEL MANAGER v${VERSION}           ║"
    echo " ╚════════════════════════════════════════════════╝"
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

format_bytes() {
    local bytes="${1:-0}"
    [[ ! "$bytes" =~ ^[0-9]+$ ]] && bytes=0
    if [ "$bytes" -ge 1073741824 ]; then
        awk -v b="$bytes" 'BEGIN {printf "%.2f GB", b/1073741824}'
    elif [ "$bytes" -ge 1048576 ]; then
        awk -v b="$bytes" 'BEGIN {printf "%.1f MB", b/1048576}'
    elif [ "$bytes" -ge 1024 ]; then
        awk -v b="$bytes" 'BEGIN {printf "%.1f KB", b/1024}'
    else
        echo "${bytes} B"
    fi
}

extract_up_var() {
    local key="$1" file="$2"
    grep -E "^${key}=" "$file" 2>/dev/null | head -1 | sed -E "s/^${key}=//; s/[[:space:]]+#.*$//; s/^[\"']//; s/[\"'][[:space:]]*$//" | tr -d '\r'
}

derive_remote_tun_from_local() {
    local lt="$1"
    local subnet_prefix
    subnet_prefix=$(echo "$lt" | sed -E 's/\.[0-9]+\/[0-9]+$//')
    if [[ "$subnet_prefix" =~ ^([0-9]{1,3}\.){2}[0-9]{1,3}$ ]]; then
        if [[ "$lt" == *".1/"* ]]; then
            echo "${subnet_prefix}.2"
        else
            echo "${subnet_prefix}.1"
        fi
    fi
}

# ─── Validation Helpers ───────────────────────────────────────────
validate_ipv4() {
    local ip="$1"
    local rx='^([0-9]{1,3}\.){3}[0-9]{1,3}$'
    [[ ! "$ip" =~ $rx ]] && return 1
    local IFS='.'
    local -a octets=($ip)
    for octet in "${octets[@]}"; do
        if (( 10#$octet < 0 || 10#$octet > 255 )); then
            return 1
        fi
    done
    return 0
}

validate_subnet_prefix() {
    local sub="$1"
    local rx='^([0-9]{1,3}\.){2}[0-9]{1,3}$'
    [[ ! "$sub" =~ $rx ]] && return 1
    local IFS='.'
    local -a octets=($sub)
    for octet in "${octets[@]}"; do
        if (( 10#$octet < 0 || 10#$octet > 255 )); then
            return 1
        fi
    done
    return 0
}

normalize_subnet_prefix() {
    local raw="$1"
    raw=$(echo "$raw" | tr -d '\r\n[:space:]')
    # Strip trailing dot or CIDR/host 4th octet (e.g. 10.250.51. or 10.250.51.0/30 -> 10.250.51)
    raw="${raw%.}"
    if [[ "$raw" =~ ^([0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3})\.[0-9]{1,3}(/[0-9]{1,2})?$ ]]; then
        raw="${BASH_REMATCH[1]}"
    fi
    echo "$raw"
}

get_next_free_tunnel_id() {
    local i=1
    while [ $i -le 255 ]; do
        if [ ! -f "${SYSTEMD_DIR}/esp-tunnel-${i}.service" ] && [ ! -f "${SCRIPTS_DIR}/esp${i}-up.sh" ] && ! ip link show "esp${i}" &>/dev/null; then
            echo "$i"
            return 0
        fi
        i=$(( i + 1 ))
    done
    echo "1"
}

is_tunnel_subnet_in_use() {
    local s="$1"
    local exclude_if="${2:-${TUN_IF:-}}"
    if ip -o -4 addr show 2>/dev/null | awk -v iface="${exclude_if}" '$2 != iface' | grep -Fq "inet ${s}."; then
        return 0
    fi
    if [ -n "$exclude_if" ]; then
        if ip -4 route show 2>/dev/null | grep -vE "dev ${exclude_if}([[:space:]]|$)" | grep -Fq "${s}."; then
            return 0
        fi
    else
        if ip -4 route show 2>/dev/null | grep -Fq "${s}."; then
            return 0
        fi
    fi
    local sc
    for sc in "${SCRIPTS_DIR}"/*-up.sh; do
        [ -f "$sc" ] || continue
        [ -n "$exclude_if" ] && [ "$sc" = "${SCRIPTS_DIR}/${exclude_if}-up.sh" ] && continue
        if grep -Fq "LOCAL_TUN=\"${s}." "$sc" 2>/dev/null || grep -Fq "LOCAL_TUN='${s}." "$sc" 2>/dev/null || grep -Fq "LOCAL_TUN=${s}." "$sc" 2>/dev/null; then
            return 0
        fi
    done
    return 1
}

find_free_tunnel_subnet() {
    local proto_base="$1"
    local tid="$2"
    [[ ! "$tid" =~ ^[0-9]+$ ]] && tid=1
    local cand="${proto_base}.${tid}"
    local oct2
    oct2=$(echo "$proto_base" | cut -d. -f2)

    if ! is_tunnel_subnet_in_use "$cand" "${TUN_IF:-}"; then
        echo "$cand"
        return 0
    fi

    local i=1
    while [ $i -le 254 ]; do
        cand="${proto_base}.${i}"
        if ! is_tunnel_subnet_in_use "$cand" "${TUN_IF:-}"; then
            echo "$cand"
            return 0
        fi
        i=$(( i + 1 ))
    done
    echo "10.$(( oct2 + 10 )).${tid}"
}

read_input() {
    local _ri_prompt="$1" _ri_default="$2" _ri_var="$3"
    local _ri_in=""
    if [ -n "$_ri_default" ]; then
        read -r -p "  ${_ri_prompt} [${_ri_default}]: " _ri_in
        _ri_in="${_ri_in//$'\r'/}"
        printf -v "$_ri_var" "%s" "${_ri_in:-$_ri_default}"
    else
        read -r -p "  ${_ri_prompt}: " _ri_in
        _ri_in="${_ri_in//$'\r'/}"
        printf -v "$_ri_var" "%s" "$_ri_in"
    fi
}

read_ip() {
    local _rip_prompt="$1" _rip_default="$2" _rip_var="$3"
    local _rip_val=""
    while true; do
        read_input "$_rip_prompt" "$_rip_default" _rip_val
        _rip_val=$(echo "$_rip_val" | tr -d '\r\n[:space:]')
        if [ -z "$_rip_val" ]; then
            msg_err "IP address is required."
            continue
        fi
        if validate_ipv4 "$_rip_val"; then
            printf -v "$_rip_var" "%s" "$_rip_val"
            return 0
        else
            msg_err "Invalid IPv4 address format '${_rip_val}'. Try again."
        fi
    done
}

read_port() {
    local _rp_prompt="$1" _rp_default="$2" _rp_var="$3"
    local _rp_val=""
    while true; do
        read_input "$_rp_prompt" "$_rp_default" _rp_val
        _rp_val=$(echo "$_rp_val" | tr -d '\r\n[:space:]')
        if [[ "$_rp_val" =~ ^[0-9]+$ ]] && [ "$_rp_val" -ge 1 ] && [ "$_rp_val" -le 65535 ]; then
            printf -v "$_rp_var" "%s" "$_rp_val"
            return 0
        else
            msg_err "Invalid port number '${_rp_val}'. Must be between 1 and 65535."
        fi
    done
}

read_mtu() {
    local _rmtu_prompt="$1" _rmtu_default="$2" _rmtu_var="$3"
    local _rmtu_val=""
    while true; do
        read_input "$_rmtu_prompt" "$_rmtu_default" _rmtu_val
        _rmtu_val=$(echo "$_rmtu_val" | tr -d '\r\n[:space:]')
        if [[ "$_rmtu_val" =~ ^[0-9]+$ ]] && [ "$_rmtu_val" -ge 1280 ] && [ "$_rmtu_val" -le 1460 ]; then
            printf -v "$_rmtu_var" "%s" "$_rmtu_val"
            return 0
        else
            msg_err "Invalid MTU '${_rmtu_val}'. Recommended range for XFRM/ESP is 1280-1460 (default 1400)."
        fi
    done
}

read_tunnel_id() {
    local _rtid_var="$1"
    local _rtid_def
    _rtid_def=$(get_next_free_tunnel_id)
    local _rtid=""
    while true; do
        read_input "Tunnel ID (1-255, Enter for ${_rtid_def})" "$_rtid_def" _rtid
        _rtid=$(echo "$_rtid" | tr -d '\r\n[:space:]')
        if [ -z "$_rtid" ]; then
            msg_err "Tunnel ID is required! Please enter a number between 1 and 255."
            continue
        fi
        if ! [[ "$_rtid" =~ ^[0-9]+$ ]] || [ "$_rtid" -lt 1 ] || [ "$_rtid" -gt 255 ]; then
            msg_err "Invalid Tunnel ID '${_rtid}'! Must be an integer between 1 and 255."
            continue
        fi

        local tun_dev="esp${_rtid}"
        local svc_file="${SYSTEMD_DIR}/esp-tunnel-${_rtid}.service"
        local up_file="${SCRIPTS_DIR}/esp${_rtid}-up.sh"
        if [ -f "$svc_file" ] || [ -f "$up_file" ] || ip link show "$tun_dev" &>/dev/null; then
            msg_warn "Tunnel ID ${_rtid} (${tun_dev}) already exists on this server!"
            read -p "  Do you want to overwrite and reconfigure it? (y/N): " ow_choice
            if [[ "$ow_choice" =~ ^[Yy]$ ]]; then
                printf -v "$_rtid_var" "%s" "$_rtid"
                return 0
            else
                msg_info "Please choose a different Tunnel ID."
                continue
            fi
        fi

        printf -v "$_rtid_var" "%s" "$_rtid"
        return 0
    done
}

read_interface() {
    local prompt="$1" default="$2" _rif_var="$3"
    local _rif=""
    while true; do
        read_input "$prompt" "$default" _rif
        _rif=$(echo "$_rif" | tr -d '\r\n[:space:]')
        [ -z "$_rif" ] && _rif="$default"
        if [ -z "$_rif" ]; then
            msg_err "Interface name cannot be empty."
            continue
        fi
        if [[ ! "$_rif" =~ ^[a-zA-Z0-9_.:-]+$ ]] || [ "${#_rif}" -gt 15 ]; then
            msg_err "Invalid interface name '${_rif}'. Allowed: alphanumeric, '.', '_', ':', '-' (max 15 chars)."
            continue
        fi
        if ip link show "$_rif" &>/dev/null; then
            printf -v "$_rif_var" "%s" "$_rif"
            return 0
        else
            msg_warn "Interface '${_rif}' does not currently exist on this system!"
            read -p "  Are you sure you want to use interface '${_rif}'? (y/N): " if_confirm
            if [[ "$if_confirm" =~ ^[Yy]$ ]]; then
                printf -v "$_rif_var" "%s" "$_rif"
                return 0
            fi
        fi
    done
}

# ─── System Detection & Prerequisites ─────────────────────────────
detect_default_iface() {
    ip -4 route show default 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1); exit}}'
}

detect_iface_ip() {
    local iface="$1"
    ip -4 -o addr show dev "$iface" 2>/dev/null | awk '{split($4,a,"/"); print a[1]; exit}'
}

check_strongswan_installed() {
    command -v swanctl &>/dev/null && command -v nft &>/dev/null && command -v ip &>/dev/null
}

install_prereqs() {
    echo ""
    msg_info "Installing prerequisites for ESP / XFRM tunnel (strongSwan swanctl, nftables, iproute2)..."
    if ! command -v apt-get &>/dev/null; then
        msg_err "apt-get not found. Please install strongswan-swanctl, charon-systemd, nftables, iproute2, openssl, tcpdump manually."
        return 1
    fi
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq || { msg_err "apt-get update failed."; return 1; }
    apt-get install -y -qq --no-install-recommends \
        charon-systemd strongswan-swanctl libstrongswan-standard-plugins \
        python3 iproute2 nftables tcpdump curl openssl ca-certificates || {
        msg_err "Package installation failed."
        return 1
    }
    systemctl enable strongswan &>/dev/null || true
    systemctl start strongswan &>/dev/null || true
    msg_ok "Prerequisites installed and strongswan.service is running."
    swanctl --stats 2>/dev/null | head -n 6 || true
}

ensure_prereqs() {
    if ! check_strongswan_installed; then
        msg_warn "Required tools (swanctl / nft / ip) are missing."
        read -p "  Install prerequisites now? (Y/n): " ans
        if [[ "$ans" =~ ^[Nn]$ ]]; then
            msg_err "Cannot proceed without strongswan-swanctl and nftables."
            return 1
        fi
        install_prereqs || return 1
    fi
    if ! systemctl is-active --quiet strongswan; then
        systemctl start strongswan &>/dev/null || true
    fi
    if ! modprobe xfrm_interface 2>/dev/null; then
        if grep -qw 'ipv6.disable=1' /proc/cmdline 2>/dev/null; then
            msg_err "Kernel boot parameter 'ipv6.disable=1' is active in /proc/cmdline."
            msg_err "The xfrm_interface module depends on xfrm6_tunnel/tunnel6 and fails with EAFNOSUPPORT when IPv6 is disabled at boot."
            msg_warn "Fix: Remove 'ipv6.disable=1' from /etc/default/grub, run 'update-grub', and reboot (use sysctl net.ipv6.conf.all.disable_ipv6=1 instead if needed)."
        else
            msg_err "Failed to load kernel module 'xfrm_interface' (required for XFRM ESP interfaces)."
            msg_warn "Try installing linux-modules-extra-\$(uname -r) or verify kernel CONFIG_XFRM_INTERFACE=m/y."
        fi
        return 1
    fi
    return 0
}

# ─── Kernel & NIC Tuning ──────────────────────────────────────────
sanitize_watchdog_gro() {
    # Legacy IPIP/GRE/FOU *-up.sh watchdogs may re-enable 'gro on' on WAN every few seconds.
    local f
    for f in "${SCRIPTS_DIR}"/esp*-up.sh "${SCRIPTS_DIR}"/gre*-up.sh "${SCRIPTS_DIR}"/ipip*-up.sh "${SCRIPTS_DIR}"/fou*-up.sh; do
        [ -f "$f" ] || continue
        if grep -qE '^[^#]*\bgro[[:space:]]+on\b' "$f" 2>/dev/null; then
            sed -i -E '/^[[:space:]]*#/! s/\bgro([[:space:]]+)on\b/gro\1off/g' "$f" 2>/dev/null || true
        fi
    done
}

# Configure Receive Packet Steering (RPS) for a WAN or virtual esp* interface
# and optionally persist WAN + esp* udev/sysctl rules when is_wan=1.
configure_rps_for_iface() {
    local target_if="$1"
    local is_wan="${2:-1}"
    [[ "$target_if" =~ ^[a-zA-Z0-9_.-]+$ ]] || return 0
    [ -d "/sys/class/net/${target_if}/queues" ] || return 0
    local cpus
    cpus=$(nproc 2>/dev/null || echo 1)
    [[ "$cpus" =~ ^[0-9]+$ ]] || cpus=1
    [ "$cpus" -le 1 ] && return 0

    local rx_cnt=0 cur_mask="" qdir
    for qdir in /sys/class/net/"${target_if}"/queues/rx-*; do
        [ -d "$qdir" ] || continue
        rx_cnt=$((rx_cnt + 1))
        [ -z "$cur_mask" ] && cur_mask=$(tr -d '0,\r\n[:space:]' < "${qdir}/rps_cpus" 2>/dev/null || true)
    done
    [ "$rx_cnt" -eq 0 ] && return 0

    local mask_bits=$cpus
    [ "$mask_bits" -gt 32 ] && mask_bits=32
    local rps_mask
    rps_mask=$(python3 -c "print(format((1 << ${mask_bits}) - 1, 'x'))" 2>/dev/null || awk -v n="$mask_bits" 'BEGIN{m=1; for(i=0;i<n;i++) m*=2; printf "%x", m-1}')
    [ -z "$rps_mask" ] && return 0
    local flow_per_q=$((32768 / rx_cnt))
    [ "$flow_per_q" -lt 4096 ] && flow_per_q=4096

    # Enable RPS across all CPUs if RX queues < vCPU cores or mask is unset
    if [ "$rx_cnt" -lt "$cpus" ] || [ -z "$cur_mask" ]; then
        sysctl -qw net.core.rps_sock_flow_entries=32768 2>/dev/null || true
        for qdir in /sys/class/net/"${target_if}"/queues/rx-*; do
            [ -w "${qdir}/rps_cpus" ] && echo "$rps_mask" > "${qdir}/rps_cpus" 2>/dev/null || true
            [ -w "${qdir}/rps_flow_cnt" ] && echo "$flow_per_q" > "${qdir}/rps_flow_cnt" 2>/dev/null || true
        done
    fi

    if [ "$is_wan" = "1" ]; then
        if [ -d /etc/sysctl.d ] && [ ! -f /etc/sysctl.d/99-xforwarder.conf ]; then
            cat > /etc/sysctl.d/99-xfwd-rps.conf <<'SYSCTLRPS'
net.core.rps_sock_flow_entries = 32768
SYSCTLRPS
        elif [ -f /etc/sysctl.d/99-xforwarder.conf ] && grep -q "rps_sock_flow_entries" /etc/sysctl.d/99-xforwarder.conf 2>/dev/null; then
            rm -f /etc/sysctl.d/99-xfwd-rps.conf 2>/dev/null || true
        fi
        if [ -d /etc/udev/rules.d ]; then
            cat > /etc/udev/rules.d/99-xfwd-rps.rules <<UDEVRPS
ACTION=="add", SUBSYSTEM=="net", KERNEL=="${target_if}", ATTR{queues/rx-*/rps_cpus}="${rps_mask}", ATTR{queues/rx-*/rps_flow_cnt}="${flow_per_q}", ATTR{tx_queue_len}="10000"
ACTION=="add", SUBSYSTEM=="net", KERNEL=="esp*", ATTR{queues/rx-*/rps_cpus}="${rps_mask}", ATTR{queues/rx-*/rps_flow_cnt}="32768", ATTR{tx_queue_len}="5000"
UDEVRPS
        fi
    fi
}

persist_sysctl_tuning() {
    # Remove legacy 99-xmanager-* files which sorted after 99-xforwarder.conf and caused optimizer conflicts
    rm -f /etc/sysctl.d/99-xmanager-tunnel.conf /etc/sysctl.d/99-xmanager-tcptun.conf 2>/dev/null || true

    # Prefer XForwarder Kernel Optimizer (--apply) when available without wiping user custom drop-ins
    if [ -f /opt/xforwarder/core/kernel_tuner.py ] && command -v python3 &>/dev/null; then
        rm -f /etc/sysctl.d/90-xmanager-tunnel.conf 2>/dev/null || true
        if PYTHONPATH=/opt/xforwarder python3 /opt/xforwarder/core/kernel_tuner.py --apply &>/dev/null; then
            return 0
        fi
    fi

    if [ -f /etc/sysctl.d/99-xforwarder.conf ]; then
        rm -f /etc/sysctl.d/90-xmanager-tunnel.conf 2>/dev/null || true
        sysctl -e --system &>/dev/null || true
        sysctl -e -p /etc/sysctl.d/99-xforwarder.conf &>/dev/null || true
        [ -f /etc/sysctl.d/99-xforwarder-dsr.conf ] && sysctl -e -p /etc/sysctl.d/99-xforwarder-dsr.conf &>/dev/null || true
        return 0
    fi

    # Standalone host (e.g. remote Kharej without XForwarder panel): back up & neutralize non-zero rp_filter in /etc/sysctl.conf
    if [ -f /etc/sysctl.conf ] && grep -qE '^[[:space:]]*net\.ipv4\.conf\.[^=]+\.rp_filter[[:space:]]*=[[:space:]]*[12]' /etc/sysctl.conf 2>/dev/null; then
        cp -a /etc/sysctl.conf "/etc/sysctl.conf.bak.$(date +%Y%m%d%H%M%S)" 2>/dev/null || true
        sed -i -E 's/^([[:space:]]*net\.ipv4\.conf\.[^=]+\.rp_filter[[:space:]]*=)/# disabled-by-xfwd \1/' /etc/sysctl.conf 2>/dev/null || true
    fi

    cat > /etc/sysctl.d/90-xmanager-tunnel.conf <<'SYSCTL'
# Managed by XManager ESP Tunnel Manager
net.ipv4.ip_forward = 1
net.ipv4.conf.all.rp_filter = 0
net.ipv4.conf.default.rp_filter = 0
net.ipv4.conf.all.accept_redirects = 0
net.ipv4.conf.all.send_redirects = 0
net.ipv4.conf.default.accept_redirects = 0
net.ipv4.conf.default.send_redirects = 0
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr
net.ipv4.tcp_mtu_probing = 0
net.ipv4.tcp_base_mss = 1024
net.ipv4.tcp_slow_start_after_idle = 0
net.ipv4.tcp_no_metrics_save = 1
net.core.somaxconn = 65535
net.core.netdev_max_backlog = 100000
net.core.netdev_budget = 1200
net.core.netdev_budget_usecs = 8000
net.core.dev_weight = 128
net.core.rmem_max = 33554432
net.core.wmem_max = 33554432
net.ipv4.tcp_rmem = 4096 87380 33554432
net.ipv4.tcp_wmem = 4096 65536 33554432
fs.file-max = 2097152
fs.nr_open = 2097152
SYSCTL
    sysctl -e --system &>/dev/null || sysctl -e -p /etc/sysctl.d/90-xmanager-tunnel.conf &>/dev/null || true
}

apply_live_nic_tuning() {
    local if_wan="$1"
    modprobe tcp_bbr 2>/dev/null || true
    modprobe xfrm_interface 2>/dev/null || true
    modprobe esp4 2>/dev/null || true
    sysctl -w net.ipv4.ip_forward=1 &>/dev/null || true
    sysctl -w net.ipv4.conf.all.rp_filter=0 &>/dev/null || true
    sysctl -w net.ipv4.conf.default.rp_filter=0 &>/dev/null || true
    local sys_wan="${if_wan//./\/}"
    sysctl -w "net.ipv4.conf.${sys_wan}.rp_filter=0" &>/dev/null || true
    sysctl -w net.core.default_qdisc=fq &>/dev/null || true
    sysctl -w net.ipv4.tcp_congestion_control=bbr &>/dev/null || true
    sanitize_watchdog_gro
    configure_rps_for_iface "${if_wan}" 1
    ip link set dev "${if_wan}" txqueuelen 10000 2>/dev/null || true
    if command -v tc &>/dev/null && ip link show "${if_wan}" &>/dev/null; then
        tc qdisc replace dev "${if_wan}" root fq flow_limit 1000 2>/dev/null || tc qdisc replace dev "${if_wan}" root fq 2>/dev/null || true
    fi
    if command -v ethtool &>/dev/null && ip link show "${if_wan}" &>/dev/null; then
        ethtool -K "${if_wan}" gro off &>/dev/null || true
        ethtool -K "${if_wan}" gso on &>/dev/null || true
        if ! ethtool -k "${if_wan}" 2>/dev/null | grep -qE '^[[:space:]]*tx-checksumming:[[:space:]]*off\b'; then
            ethtool -K "${if_wan}" tso on &>/dev/null || true
        fi
        ethtool -K "${if_wan}" tx-udp_tnl-segmentation off tx-udp_tnl-csum-segmentation off &>/dev/null || true
    fi
    # Ensure existing virtual espN interfaces also have TSO/GSO/GRO disabled, RPS enabled, and qlen 5000
    local vdev
    for vdev in /sys/class/net/esp*; do
        [ -d "$vdev" ] || continue
        vdev="${vdev##*/}"
        command -v ethtool &>/dev/null && ethtool -K "$vdev" tso off gso off gro off &>/dev/null || true
        ip link set dev "$vdev" txqueuelen 5000 2>/dev/null || true
        configure_rps_for_iface "$vdev" 0
    done
}

do_optimize_kernel() {
    echo ""
    msg_info "Applying BBR, fq qdisc, rp_filter=0, and XFRM socket tuning..."
    local def_wan
    def_wan=$(detect_default_iface)
    [ -z "$def_wan" ] && def_wan="eth0"
    persist_sysctl_tuning
    apply_live_nic_tuning "$def_wan"
    if [ -f /etc/sysctl.d/99-xforwarder.conf ]; then
        msg_ok "Kernel tuning synced with XForwarder (/etc/sysctl.d/99-xforwarder.conf); legacy 99-xmanager-tunnel.conf cleaned."
    else
        msg_ok "Kernel tuning applied and persisted to /etc/sysctl.d/90-xmanager-tunnel.conf"
    fi
}

# ─── PSK Management ───────────────────────────────────────────────
read_or_generate_psk() {
    local _rpsk_role="$1"
    local _rpsk_file="$2"
    local _rpsk_var="$3"
    local _rpsk_gen_var="${4:-}"

    mkdir -p -m 700 "${ESP_CFG_DIR}"

    if [ "$_rpsk_role" = "iran" ]; then
        echo ""
        msg_info "Pre-Shared Key (PSK) options for IKEv2 authentication:"
        echo -e "   ${GREEN}1)${NC} Generate a new 64-hex random PSK automatically (Recommended)"
        echo -e "   ${CYAN}2)${NC} Paste an existing 64-hex PSK from the peer server"
        local _rpsk_choice=""
        read -r -p "  Select [1]: " _rpsk_choice
        _rpsk_choice=$(echo "${_rpsk_choice:-1}" | tr -d '\r\n[:space:]')
        if [ "$_rpsk_choice" = "1" ]; then
            local _new_psk
            _new_psk=$(openssl rand -hex 32)
            umask 077
            printf '%s\n' "$_new_psk" > "$_rpsk_file"
            chmod 600 "$_rpsk_file"
            printf -v "$_rpsk_var" "%s" "$_new_psk"
            [ -n "$_rpsk_gen_var" ] && printf -v "$_rpsk_gen_var" "%s" "1"
            echo ""
            msg_ok "Generated 64-hex PSK (will also be shown at the end):"
            echo -e "  ${YELLOW}${BOLD}${_new_psk}${NC}"
            return 0
        fi
    fi

    local _pasted=""
    while true; do
        read -r -p "  Paste 64-hex PSK from peer server: " _pasted
        _pasted=$(echo "$_pasted" | tr -d '\r\n[:space:]"'\''')
        if [[ "$_pasted" =~ ^[0-9a-fA-F]{64}$ ]]; then
            umask 077
            printf '%s\n' "$_pasted" > "$_rpsk_file"
            chmod 600 "$_rpsk_file"
            printf -v "$_rpsk_var" "%s" "$_pasted"
            [ -n "$_rpsk_gen_var" ] && printf -v "$_rpsk_gen_var" "%s" "0"
            return 0
        else
            msg_err "Invalid PSK (got ${#_pasted} chars; expected exactly 64 hex chars 0-9/a-f)."
        fi
    done
}

# ─── Script & Config Generators ───────────────────────────────────
calc_nat_t_port() {
    local ike_port="${1:-${DEFAULT_IKE_PORT}}"
    if [ "$ike_port" -eq 500 ] 2>/dev/null; then
        echo "4500"
    elif [ "$ike_port" -ge 65535 ] 2>/dev/null; then
        echo "4502"
    else
        echo $(( ike_port + 1 ))
    fi
}

read_charon_configured_port() {
    local f="" p=""
    for f in "${STRONGSWAN_DIR}/xmanager-esp-port.conf" "${STRONGSWAN_DIR}/xmanager-esp.conf"; do
        [ -f "$f" ] || continue
        p=$(grep -E '^[[:space:]]*port[[:space:]]*=' "$f" 2>/dev/null | head -1 | sed -E 's/^[^=]+=[[:space:]]*//; s/[[:space:]]+#.*$//' | tr -d '\r\n[:space:]')
        if [[ "$p" =~ ^[0-9]+$ ]] && [ "$p" -ge 1 ] && [ "$p" -le 65535 ]; then
            echo "$p"
            return 0
        fi
    done
    echo "500"
}

read_charon_configured_nat_t_port() {
    local f="" p="" cport=""
    for f in "${STRONGSWAN_DIR}/xmanager-esp-port.conf" "${STRONGSWAN_DIR}/xmanager-esp.conf"; do
        [ -f "$f" ] || continue
        p=$(grep -E '^[[:space:]]*port_nat_t[[:space:]]*=' "$f" 2>/dev/null | head -1 | sed -E 's/^[^=]+=[[:space:]]*//; s/[[:space:]]+#.*$//' | tr -d '\r\n[:space:]')
        if [[ "$p" =~ ^[0-9]+$ ]] && [ "$p" -ge 1 ] && [ "$p" -le 65535 ]; then
            echo "$p"
            return 0
        fi
    done
    cport=$(read_charon_configured_port)
    calc_nat_t_port "$cport"
}

resolve_esp_ports() {
    local tid="$1" role="$2" encap_mode="$3" ike_port="$4" req_local="${5:-}" req_remote="${6:-}"
    [[ "$ike_port" =~ ^[0-9]+$ ]] && [ "$ike_port" -ge 1 ] && [ "$ike_port" -le 65535 ] || ike_port="${DEFAULT_IKE_PORT}"
    local base_nat_t
    base_nat_t=$(calc_nat_t_port "$ike_port")
    local def_kh_port=$((45100 + tid))
    [ "$def_kh_port" -gt 65535 ] && def_kh_port=45200

    if [ "$encap_mode" = "yes" ]; then
        if [ "$role" = "iran" ]; then
            RESOLVED_LOCAL_PORT="${req_local:-$base_nat_t}"
            [[ "$RESOLVED_LOCAL_PORT" =~ ^[0-9]+$ ]] && [ "$RESOLVED_LOCAL_PORT" -ge 1 ] && [ "$RESOLVED_LOCAL_PORT" -le 65535 ] || RESOLVED_LOCAL_PORT="$base_nat_t"
            if [ -n "$req_remote" ] && [[ "$req_remote" =~ ^[0-9]+$ ]] && [ "$req_remote" -ge 1 ] && [ "$req_remote" -le 65535 ]; then
                RESOLVED_REMOTE_PORT="$req_remote"
            else
                RESOLVED_REMOTE_PORT="$def_kh_port"
                [ "$RESOLVED_REMOTE_PORT" = "$RESOLVED_LOCAL_PORT" ] && RESOLVED_REMOTE_PORT=$((def_kh_port + 100))
            fi
        else
            if [ -n "$req_local" ] && [[ "$req_local" =~ ^[0-9]+$ ]] && [ "$req_local" -ge 1 ] && [ "$req_local" -le 65535 ]; then
                RESOLVED_LOCAL_PORT="$req_local"
            else
                RESOLVED_LOCAL_PORT="$def_kh_port"
                [ "$RESOLVED_LOCAL_PORT" = "$base_nat_t" ] && RESOLVED_LOCAL_PORT=$((def_kh_port + 100))
            fi
            if [ -n "$req_remote" ] && [[ "$req_remote" =~ ^[0-9]+$ ]] && [ "$req_remote" -ge 1 ] && [ "$req_remote" -le 65535 ]; then
                RESOLVED_REMOTE_PORT="$req_remote"
            else
                RESOLVED_REMOTE_PORT="$base_nat_t"
            fi
        fi

        if command -v nft >/dev/null 2>&1; then
            # Keep global charon.port/port_nat_t unified across siblings; xfwd_esp_pmap_<tid> handles wire port rewrite
            RESOLVED_IKE_PORT="$ike_port"
            RESOLVED_NAT_T_PORT="$base_nat_t"
            RESOLVED_SWAN_LOCAL_PORT="$base_nat_t"
            RESOLVED_SWAN_REMOTE_PORT="$RESOLVED_REMOTE_PORT"
        else
            if [ "$RESOLVED_LOCAL_PORT" -eq 4500 ] 2>/dev/null; then
                RESOLVED_IKE_PORT="500"
            elif [ "$RESOLVED_LOCAL_PORT" -eq "$base_nat_t" ] 2>/dev/null; then
                RESOLVED_IKE_PORT="$ike_port"
            elif [ "$RESOLVED_LOCAL_PORT" -gt 1 ] 2>/dev/null; then
                RESOLVED_IKE_PORT=$((RESOLVED_LOCAL_PORT - 1))
            else
                RESOLVED_IKE_PORT="$ike_port"
            fi
            RESOLVED_NAT_T_PORT="$RESOLVED_LOCAL_PORT"
            RESOLVED_SWAN_LOCAL_PORT="$RESOLVED_LOCAL_PORT"
            RESOLVED_SWAN_REMOTE_PORT="$RESOLVED_REMOTE_PORT"
        fi
    else
        RESOLVED_IKE_PORT="$ike_port"
        RESOLVED_NAT_T_PORT="$base_nat_t"
        RESOLVED_LOCAL_PORT="${req_local:-$ike_port}"
        RESOLVED_REMOTE_PORT="${req_remote:-$ike_port}"
        RESOLVED_SWAN_LOCAL_PORT="$RESOLVED_LOCAL_PORT"
        RESOLVED_SWAN_REMOTE_PORT="$RESOLVED_REMOTE_PORT"
    fi
}

resolve_swanctl_ike_port() {
    # Map NAT-T port (e.g. 4502/4500) back to base charon.port when encap=yes and IKE_PORT is absent
    local swan_file="$1" encap_mode="${2:-no}" port="" cport="" nport=""
    [ -f "$swan_file" ] || return 0
    port=$(grep -E '^[[:space:]]*local_port[[:space:]]*=' "$swan_file" 2>/dev/null | head -1 | sed -E 's/^[^=]+=[[:space:]]*//' | tr -d '\r\n[:space:]')
    if [ "$encap_mode" = "yes" ] && [ -n "$port" ]; then
        cport=$(read_charon_configured_port)
        nport=$(read_charon_configured_nat_t_port)
        if [ "$port" = "$(calc_nat_t_port "$cport")" ] || [ "$port" = "$nport" ]; then
            port="$cport"
        fi
    fi
    printf '%s' "$port"
}

get_sibling_esp_port_conflicts() {
    local exclude_tid="${1:-}" target_port="${2:-}" active_port="${3:-}" target_nat_t="${4:-}" active_nat_t="${5:-}"
    local f="" base="" other_tid="" other_port="" other_encap="" up_f=""
    local all_conflicts="" active_conflicts=""
    local sas_out=""
    if command -v swanctl &>/dev/null && systemctl is-active --quiet strongswan 2>/dev/null; then
        sas_out=$(swanctl --list-sas 2>/dev/null || true)
    fi
    for f in "${SWANCTL_DIR}"/esp-tun-*.conf; do
        [ -e "$f" ] || continue
        base=$(basename "$f")
        other_tid="${base#esp-tun-}"
        other_tid="${other_tid%.conf}"
        [[ "$other_tid" =~ ^[0-9]+$ ]] || continue
        [ -n "$exclude_tid" ] && [ "$other_tid" = "$exclude_tid" ] && continue

        other_port=$(grep -E '^[[:space:]]*local_port[[:space:]]*=' "$f" 2>/dev/null | head -1 | sed -E 's/^[^=]+=[[:space:]]*//' | tr -d '\r\n[:space:]')
        other_encap=$(grep -E '^[[:space:]]*encap[[:space:]]*=' "$f" 2>/dev/null | head -1 | sed -E 's/^[^=]+=[[:space:]]*//' | tr -d '\r\n[:space:]')
        if [ -z "$other_port" ]; then
            up_f="${SCRIPTS_DIR}/esp${other_tid}-up.sh"
            [ -f "$up_f" ] && other_port=$(extract_up_var "IKE_PORT" "$up_f")
        fi
        [[ "$other_port" =~ ^[0-9]+$ ]] && [ "$other_port" -ge 1 ] && [ "$other_port" -le 65535 ] || other_port="500"

        local expected_other="$target_port"
        [ "$other_encap" = "yes" ] && [ -n "$target_nat_t" ] && expected_other="$target_nat_t"
        local matches_active=0
        if [ -n "$active_port" ] && { [ "$other_port" = "$active_port" ] || { [ "$other_encap" = "yes" ] && [ -n "$active_nat_t" ] && [ "$other_port" = "$active_nat_t" ]; }; }; then
            matches_active=1
        fi
        if [ -n "$expected_other" ] && [ "$other_port" != "$expected_other" ]; then
            all_conflicts="${all_conflicts:+${all_conflicts}, }esp${other_tid}:${other_port}"
            if [ "$matches_active" -eq 1 ]; then
                # Check actual established/installed SA rather than RemainAfterExit oneshot unit state
                if printf '%s\n' "$sas_out" | grep -Eq "esp-tun-${other_tid}:.*ESTABLISHED|esp-tun-${other_tid}-child:.*INSTALLED"; then
                    active_conflicts="${active_conflicts:+${active_conflicts}, }esp${other_tid}:${other_port}"
                fi
            fi
        fi
    done
    printf '%s|%s\n' "$all_conflicts" "$active_conflicts"
}

ensure_charon_no_routes() {
    local ike_port="${1:-${DEFAULT_IKE_PORT}}"
    local tid="${2:-}"
    local force_port="${3:-0}"
    local nat_t_override="${4:-}"
    [[ "$ike_port" =~ ^[0-9]+$ ]] && [ "$ike_port" -ge 1 ] && [ "$ike_port" -le 65535 ] || ike_port="${DEFAULT_IKE_PORT}"
    local nat_t_port
    if [[ "$nat_t_override" =~ ^[0-9]+$ ]] && [ "$nat_t_override" -ge 1 ] && [ "$nat_t_override" -le 65535 ]; then
        nat_t_port="$nat_t_override"
    else
        nat_t_port=$(calc_nat_t_port "$ike_port")
    fi

    # Only set global charon IKE port / install_routes=no when no unrelated strongSwan configs exist
    local foreign=0 f
    for f in "${SWANCTL_DIR}"/*.conf; do
        [ -e "$f" ] || continue
        case "$(basename "$f")" in
            esp-tun-*.conf) ;;
            *) foreign=1; break ;;
        esac
    done
    if [ "$foreign" -eq 0 ]; then
        local prev_port prev_nat_t had_port_override=0
        prev_port=$(read_charon_configured_port)
        prev_nat_t=$(read_charon_configured_nat_t_port)
        [ -f "${STRONGSWAN_DIR}/xmanager-esp-port.conf" ] && had_port_override=1
        local conflict_pair all_conflicts="" active_conflicts=""
        if [ -n "$tid" ]; then
            conflict_pair=$(get_sibling_esp_port_conflicts "$tid" "$ike_port" "$prev_port" "$nat_t_port" "$prev_nat_t")
            all_conflicts="${conflict_pair%%|*}"
            active_conflicts="${conflict_pair#*|}"
        fi
        if [ "$force_port" != "1" ] && [ -f "${STRONGSWAN_DIR}/xmanager-esp.conf" ] && { [ "$prev_port" != "$ike_port" ] || [ "$prev_nat_t" != "$nat_t_port" ]; } && [ -n "$active_conflicts" ]; then
            msg_warn "Preserving active strongSwan IKEv2 port ${prev_port} (NAT-T ${prev_nat_t}) used by sibling tunnel(s) (${active_conflicts}) so running tunnels stay up; align esp${tid} on BOTH servers with '--ike-port ${prev_port}' (or align all tunnels to ${DEFAULT_IKE_PORT})."
            return 0
        fi
        if [ -n "$all_conflicts" ]; then
            msg_warn "esp${tid} uses IKEv2 port ${ike_port} (NAT-T ${nat_t_port}), which differs from sibling tunnel(s) (${all_conflicts}). strongSwan shares one global port per host; align all ESP tunnels to one host port."
        fi
        mkdir -p "${STRONGSWAN_DIR}"
        rm -f "${STRONGSWAN_DIR}/xmanager-esp-port.conf"
        cat > "${STRONGSWAN_DIR}/xmanager-esp.conf" <<CHARON
# Managed by XManager ESP Tunnel Manager (dedicated XFRM route-based mode)
charon {
    port = ${ike_port}
    port_nat_t = ${nat_t_port}
    install_routes = no
    plugins {
        kernel-netlink {
            install_routes_xfrmi = no
        }
    }
}
CHARON
        chmod 644 "${STRONGSWAN_DIR}/xmanager-esp.conf"
        if { [ "$prev_port" != "$ike_port" ] || [ "$prev_nat_t" != "$nat_t_port" ] || [ "$had_port_override" -eq 1 ]; } && systemctl is-active --quiet strongswan; then
            msg_info "Restarting strongSwan to apply IKEv2 UDP port ${ike_port} (NAT-T ${nat_t_port})..."
            systemctl restart strongswan &>/dev/null || true
            sleep 1
        fi
    else
        msg_warn "Foreign strongSwan configs detected in ${SWANCTL_DIR}; skipping global charon.install_routes and charon.port overrides."
    fi
}

generate_swanctl_conf() {
    local tid="$1" role="$2" local_real="$3" remote_real="$4" outside_tun_ip="$5"
    local if_id="$6" reqid="$7" psk="$8" encap_mode="${9:-no}" ike_port="${10:-${DEFAULT_IKE_PORT}}"
    local local_port_arg="${11:-}" remote_port_arg="${12:-}" direction="${13:-${DIRECTION:-direct}}"
    [ "$direction" = "reverse" ] || direction="direct"
    [ "$encap_mode" = "yes" ] || encap_mode="no"
    [[ "$ike_port" =~ ^[0-9]+$ ]] && [ "$ike_port" -ge 1 ] && [ "$ike_port" -le 65535 ] || ike_port="${DEFAULT_IKE_PORT}"
    local conn_name="esp-tun-${tid}"
    local child_name="esp-tun-${tid}-child"
    local conf_file="${SWANCTL_DIR}/${conn_name}.conf"
    local conn_port="$ike_port"
    # strongSwan enables kernel UDP_ENCAP_ESPINUDP only on charon.port_nat_t; pinning remote_port=ike_port would block NAT-T float
    [ "$encap_mode" = "yes" ] && conn_port=$(calc_nat_t_port "$ike_port")
    local conn_local_port="${local_port_arg:-$conn_port}"
    local conn_remote_port="${remote_port_arg:-$conn_port}"
    [[ "$conn_local_port" =~ ^[0-9]+$ ]] && [ "$conn_local_port" -ge 1 ] && [ "$conn_local_port" -le 65535 ] || conn_local_port="$conn_port"
    [[ "$conn_remote_port" =~ ^[0-9]+$ ]] && [ "$conn_remote_port" -ge 1 ] && [ "$conn_remote_port" -le 65535 ] || conn_remote_port="$conn_port"
    local local_ts="0.0.0.0/0" remote_ts="${outside_tun_ip}/32"
    if [ "$role" = "kharej" ]; then
        local_ts="${outside_tun_ip}/32"
        remote_ts="0.0.0.0/0"
    fi
    local start_act="none" dpd_act="clear" close_act="none"
    if { [ "$role" = "iran" ] && [ "$direction" != "reverse" ]; } || { [ "$role" = "kharej" ] && [ "$direction" = "reverse" ]; }; then
        start_act="start"
        dpd_act="restart"
        close_act="start"
    fi

    mkdir -p "${SWANCTL_DIR}"
    umask 077
    cat > "${conf_file}" <<SWAN
# Managed by XManager ESP Tunnel Manager v${VERSION} (ID ${tid})
connections {
    ${conn_name} {
        version = 2
        local_addrs = ${local_real}
        remote_addrs = ${remote_real}
        proposals = aes256-sha256-modp2048
        mobike = no
        local_port = ${conn_local_port}
        remote_port = ${conn_remote_port}
        encap = ${encap_mode}
        unique = replace
        keyingtries = 0
        dpd_delay = 20s
        reauth_time = 0s
        rekey_time = 6h
        local {
            auth = psk
            id = ${local_real}
        }
        remote {
            auth = psk
            id = ${remote_real}
        }
        children {
            ${child_name} {
                local_ts = ${local_ts}
                remote_ts = ${remote_ts}
                if_id_in = ${if_id}
                if_id_out = ${if_id}
                reqid = ${reqid}
                esp_proposals = aes128gcm16
                replay_window = 1024
                rekey_time = 2h
                rand_time = 10m
                life_time = 150m
                start_action = ${start_act}
                dpd_action = ${dpd_act}
                close_action = ${close_act}
            }
        }
    }
}
secrets {
    ike-${conn_name} {
        id-1 = ${local_real}
        id-2 = ${remote_real}
        secret = 0x${psk}
    }
}
SWAN
    chmod 600 "${conf_file}"
}

generate_esp_up() {
    local script_path="$1"
    local mss=$(( TUN_MTU - 40 ))
    local advmss=$(( TUN_MTU - 40 ))
    local tun_subnet
    tun_subnet=$(echo "${LOCAL_TUN}" | sed -E 's/\.[0-9]+\//.0\//')

    cat > "$script_path" <<UP
#!/bin/bash
set -euo pipefail

# Managed by XManager ESP Tunnel Manager v${VERSION}
TUNNEL_ID="${TUNNEL_ID}"
ROLE="${ROLE}"
DIRECTION="${DIRECTION:-direct}"
TUN_IF="${TUN_IF}"
IF_WAN="${IF_WAN}"
LOCAL_REAL="${LOCAL_REAL}"
REMOTE_REAL="${REMOTE_REAL}"
LOCAL_TUN="${LOCAL_TUN}"
REMOTE_TUN="${REMOTE_TUN}"
TUN_MTU="${TUN_MTU}"
IF_ID="${IF_ID}"
REQ_ID="${REQ_ID}"
DSR_MODE="${DSR_MODE}"
ENCAP_MODE="${ENCAP_MODE:-no}"
IKE_PORT="${IKE_PORT:-${DEFAULT_IKE_PORT}}"
CHARON_NAT_T="${CHARON_NAT_T:-$(calc_nat_t_port "${IKE_PORT:-${DEFAULT_IKE_PORT}}")}"
LOCAL_PORT="${LOCAL_PORT:-${IKE_PORT:-${DEFAULT_IKE_PORT}}}"
REMOTE_PORT="${REMOTE_PORT:-${IKE_PORT:-${DEFAULT_IKE_PORT}}}"
CLIENT_PORT="${CLIENT_PORT}"
BACKEND_PORT="${BACKEND_PORT}"
ROUTE_TABLE="${ROUTE_TABLE}"
RULE_PRIORITY="${RULE_PRIORITY}"
ROUTE_MARK="${ROUTE_MARK}"
CONN_NAME="esp-tun-${TUNNEL_ID}"
CHILD_NAME="esp-tun-${TUNNEL_ID}-child"
NFT_TABLE="esp_dsr_${TUNNEL_ID}"
STATE_DIR="${STATE_DIR}"

mkdir -p -m 700 "\${STATE_DIR}"
rm -f "\${STATE_DIR}/\${TUN_IF}.stopped"

modprobe xfrm_interface 2>/dev/null || true
modprobe esp4 2>/dev/null || true
modprobe tcp_bbr 2>/dev/null || true
modprobe nf_conntrack 2>/dev/null || true

sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true
sysctl -w net.ipv4.conf.all.rp_filter=0 >/dev/null 2>&1 || true
sysctl -w net.ipv4.conf.default.rp_filter=0 >/dev/null 2>&1 || true
SYS_WAN="\${IF_WAN//./\/}"
sysctl -w "net.ipv4.conf.\${SYS_WAN}.rp_filter=0" >/dev/null 2>&1 || true
sysctl -w net.core.default_qdisc=fq >/dev/null 2>&1 || true
sysctl -w net.ipv4.tcp_congestion_control=bbr >/dev/null 2>&1 || true

# Wait for WAN interface at boot
w_cnt=0
while ! ip link show "\${IF_WAN}" >/dev/null 2>&1; do
    w_cnt=\$((w_cnt + 1))
    [ "\$w_cnt" -ge 15 ] && { echo "WAN interface \${IF_WAN} missing" >&2; exit 1; }
    sleep 1
done

# Create or validate dedicated XFRM interface
if ip link show dev "\${TUN_IF}" >/dev/null 2>&1; then
    CURR_KIND=\$(ip -j -d link show dev "\${TUN_IF}" | python3 -c "import sys,json; d=json.load(sys.stdin)[0].get('linkinfo',{}); print(d.get('info_kind',''))" 2>/dev/null || true)
    if [ "\${CURR_KIND}" != "xfrm" ]; then
        echo "Interface \${TUN_IF} exists and is not xfrm (\${CURR_KIND})" >&2
        exit 1
    fi
else
    ip link add dev "\${TUN_IF}" type xfrm dev "\${IF_WAN}" if_id "\${IF_ID}"
fi

ip address replace "\${LOCAL_TUN}" dev "\${TUN_IF}"
ip link set dev "\${TUN_IF}" mtu "\${TUN_MTU}" up
ip route replace "${tun_subnet}" dev "\${TUN_IF}" proto kernel scope link src "\${LOCAL_TUN%/*}" advmss ${advmss} 2>/dev/null || true
sysctl -w "net.ipv4.conf.\${TUN_IF}.rp_filter=0" >/dev/null 2>&1 || true

# Disable GRO/GSO/TSO on virtual XFRM device to prevent oversized UDP-ESP bursts & replay-window drops
if command -v ethtool &>/dev/null; then
    ethtool -K "\${TUN_IF}" tso off gso off gro off >/dev/null 2>&1 || true
fi
# Persist WAN/tunnel txqueuelen and multi-core RPS across reboots and tunnel restarts
ip link set dev "\${IF_WAN}" txqueuelen 10000 >/dev/null 2>&1 || true
ip link set dev "\${TUN_IF}" txqueuelen 5000 >/dev/null 2>&1 || true
_xfwd_cpus=\$(nproc 2>/dev/null || echo 1)
if [[ "\$_xfwd_cpus" =~ ^[0-9]+$ ]] && [ "\$_xfwd_cpus" -gt 1 ]; then
    [ "\$_xfwd_cpus" -gt 32 ] && _xfwd_cpus=32
    _xfwd_mask=\$(python3 -c "print(format((1 << \${_xfwd_cpus}) - 1, 'x'))" 2>/dev/null || awk -v n="\$_xfwd_cpus" 'BEGIN{m=1; for(i=0;i<n;i++) m*=2; printf "%x", m-1}')
    if [ -n "\$_xfwd_mask" ]; then
        sysctl -qw net.core.rps_sock_flow_entries=32768 >/dev/null 2>&1 || true
        for _q in /sys/class/net/"\${TUN_IF}"/queues/rx-*; do
            [ -w "\${_q}/rps_cpus" ] && echo "\$_xfwd_mask" > "\${_q}/rps_cpus" 2>/dev/null || true
            [ -w "\${_q}/rps_flow_cnt" ] && echo 32768 > "\${_q}/rps_flow_cnt" 2>/dev/null || true
        done
    fi
fi

if command -v tc &>/dev/null; then
    tc qdisc replace dev "\${IF_WAN}" root fq flow_limit 1000 2>/dev/null || tc qdisc replace dev "\${IF_WAN}" root fq 2>/dev/null || true
    tc qdisc replace dev "\${TUN_IF}" root noqueue 2>/dev/null || true
fi

# Stateless nftables UDP wire port rewrite so asymmetric ECMP ports share charon's global port_nat_t.
# Linux XFRM ESP-in-UDP sets UDP checksum=0; stateless nft payload rewrites otherwise turn 0x0000
# into a non-zero corrupted checksum unless matched first and explicitly reset to 0.
# output notrack avoids pre-existing conntrack tuples on charon's fixed port shadowing postrouting.
PMAP_TABLE="xfwd_esp_pmap_\${TUNNEL_ID}"
if command -v nft &>/dev/null; then
    if [ "\${ENCAP_MODE}" = "yes" ] && [[ "\${CHARON_NAT_T:-}" =~ ^[0-9]+$ ]] && [[ "\${LOCAL_PORT:-}" =~ ^[0-9]+$ ]] && [[ "\${REMOTE_PORT:-}" =~ ^[0-9]+$ ]] && [[ "\${LOCAL_REAL:-}" =~ ^[0-9]+(\.[0-9]+){3}$ ]] && [[ "\${REMOTE_REAL:-}" =~ ^[0-9]+(\.[0-9]+){3}$ ]] && [ "\${LOCAL_PORT}" != "\${CHARON_NAT_T}" ]; then
        nft -f - <<PMAP
table ip \${PMAP_TABLE}
delete table ip \${PMAP_TABLE}
table ip \${PMAP_TABLE} {
    chain prerouting {
        type filter hook prerouting priority -305; policy accept;
        ip saddr \${REMOTE_REAL} ip daddr \${LOCAL_REAL} udp sport \${REMOTE_PORT} udp dport \${LOCAL_PORT} udp checksum 0 notrack udp dport set \${CHARON_NAT_T} udp checksum set 0
        ip saddr \${REMOTE_REAL} ip daddr \${LOCAL_REAL} udp sport \${REMOTE_PORT} udp dport \${LOCAL_PORT} notrack udp dport set \${CHARON_NAT_T}
    }
    chain output {
        type filter hook output priority -305; policy accept;
        ip saddr \${LOCAL_REAL} ip daddr \${REMOTE_REAL} udp sport \${CHARON_NAT_T} udp dport \${REMOTE_PORT} notrack
    }
    chain postrouting {
        type filter hook postrouting priority -145; policy accept;
        ip saddr \${LOCAL_REAL} ip daddr \${REMOTE_REAL} udp sport \${CHARON_NAT_T} udp dport \${REMOTE_PORT} udp checksum 0 udp sport set \${LOCAL_PORT} udp checksum set 0
        ip saddr \${LOCAL_REAL} ip daddr \${REMOTE_REAL} udp sport \${CHARON_NAT_T} udp dport \${REMOTE_PORT} udp sport set \${LOCAL_PORT}
    }
}
PMAP
        if command -v conntrack &>/dev/null; then
            # Flush only the exact peer/local UDP port tuples so sibling tunnels on other IPs/ports stay untouched.
            conntrack -D -s "\${REMOTE_REAL}" -p udp -d "\${LOCAL_REAL}" --dport "\${LOCAL_PORT}" >/dev/null 2>&1 || true
            conntrack -D -s "\${REMOTE_REAL}" -p udp -d "\${LOCAL_REAL}" --dport "\${CHARON_NAT_T}" >/dev/null 2>&1 || true
            conntrack -D -d "\${REMOTE_REAL}" -p udp -s "\${LOCAL_REAL}" --dport "\${REMOTE_PORT}" >/dev/null 2>&1 || true
        fi
    else
        nft delete table ip "\${PMAP_TABLE}" 2>/dev/null || true
    fi
fi

# Ensure strongSwan is running and load this tunnel's connection without interrupting others
if ! systemctl is-active --quiet strongswan; then
    systemctl start strongswan
    sleep 1
fi
if ! SWAN_LOAD_ERR=\$(swanctl --load-all 2>&1); then
    echo "[WARN] swanctl --load-all failed for \${CONN_NAME}: \${SWAN_LOAD_ERR}" >&2
    logger -t "esp-up-\${TUNNEL_ID}" "swanctl --load-all failed: \${SWAN_LOAD_ERR}" 2>/dev/null || true
fi
if { [ "\${ROLE}" = "iran" ] && [ "\${DIRECTION:-direct}" != "reverse" ]; } || { [ "\${ROLE}" = "kharej" ] && [ "\${DIRECTION:-direct}" = "reverse" ]; }; then
    sleep 0.5
    if ! swanctl --list-sas --ike "\${CONN_NAME}" 2>/dev/null | grep -q "INSTALLED"; then
        swanctl --initiate --child "\${CHILD_NAME}" --timeout 5 >/dev/null 2>&1 || true
    fi
fi

# Immediately reconcile XForwarder DSR Direct policy routes for this interface (even on older XForwarder)
if [ "\${DSR_MODE}" = "xforwarder" ] && command -v python3 >/dev/null 2>&1 && [ -f /run/xforwarder/dsr_direct_routes.json ]; then
    python3 - "\${TUN_IF}" <<'PY' >/dev/null 2>&1 || true
import ipaddress, json, subprocess, sys
iface = sys.argv[1]
with open("/run/xforwarder/dsr_direct_routes.json", "r", encoding="utf-8") as f:
    data = json.load(f)
rules_out = subprocess.run(["ip", "-4", "rule", "show"], capture_output=True, text=True).stdout
for slot in (data.get("slots") or []):
    if str(slot.get("iface") or "").strip() != iface:
        continue
    tid = int(slot["table_id"])
    prio = int(slot["priority"])
    mark_int = int(str(slot["fwmark"]), 0)
    if not (42600 <= tid < 42664 and 12600 <= prio < 12664 and 0x42600001 <= mark_int < 0x42600001 + 64):
        continue
    subprocess.run(["ip", "route", "replace", "default", "dev", iface, "table", str(tid)], check=False)
    for tip in (slot.get("throw_ips") or []):
        ip_s = str(ipaddress.IPv4Address(str(tip).strip()))
        subprocess.run(["ip", "route", "replace", "throw", f"{ip_s}/32", "table", str(tid)], check=False)
    if not any(ln.lstrip().startswith(f"{prio}:") for ln in rules_out.splitlines()):
        subprocess.run(["ip", "rule", "add", "priority", str(prio), "fwmark", f"0x{mark_int:08x}/0xffffffff", "lookup", str(tid)], check=False)
PY
    if [ -f /run/xforwarder/engine.pid ]; then
        kill -USR1 "\$(cat /run/xforwarder/engine.pid 2>/dev/null)" 2>/dev/null || true
    fi
fi

# Optional standalone Direct-Return DSR rules (skip when XForwarder manages forwarding)
if [ "\${DSR_MODE}" = "standalone" ]; then
    if [ "\${ROLE}" = "kharej" ]; then
        ip route replace throw "\${REMOTE_REAL}/32" table "\${ROUTE_TABLE}"
        ip route replace default dev "\${TUN_IF}" table "\${ROUTE_TABLE}"
        if ! ip -4 rule show | grep -qE "^[[:space:]]*\${RULE_PRIORITY}:"; then
            ip rule add priority "\${RULE_PRIORITY}" fwmark "\${ROUTE_MARK}/0xffffffff" lookup "\${ROUTE_TABLE}"
        fi
        nft -f - <<NFT
table ip \${NFT_TABLE}
delete table ip \${NFT_TABLE}
table ip \${NFT_TABLE} {
    chain pre {
        type filter hook prerouting priority -310; policy accept;
        iifname "\${TUN_IF}" ip daddr \${LOCAL_TUN%/*} tcp dport \${BACKEND_PORT} counter notrack
    }
    chain input {
        type filter hook input priority -20; policy accept;
        ip daddr \${LOCAL_TUN%/*} tcp dport \${BACKEND_PORT} iifname != "\${TUN_IF}" counter drop
    }
    chain out_raw {
        type filter hook output priority -310; policy accept;
        ip saddr \${LOCAL_TUN%/*} tcp sport \${BACKEND_PORT} counter notrack
    }
    chain handshake_route {
        type route hook output priority -149; policy accept;
        ip saddr \${LOCAL_TUN%/*} tcp sport \${BACKEND_PORT} tcp flags & syn == syn tcp option maxseg size > ${mss} tcp option maxseg size set ${mss}
        ip saddr \${LOCAL_TUN%/*} tcp sport \${BACKEND_PORT} tcp flags & (syn | ack) == (syn | ack) counter meta mark set \${ROUTE_MARK}
    }
    chain post {
        type filter hook postrouting priority 300; policy accept;
        oifname "\${IF_WAN}" ip saddr \${LOCAL_TUN%/*} tcp sport \${BACKEND_PORT} tcp flags & (syn | ack) != (syn | ack) counter ip saddr set \${REMOTE_REAL} tcp sport set \${CLIENT_PORT}
    }
}
NFT
    else
        nft -f - <<NFT
table ip \${NFT_TABLE}
delete table ip \${NFT_TABLE}
table ip \${NFT_TABLE} {
    chain pre {
        type filter hook prerouting priority -310; policy accept;
        iifname "\${IF_WAN}" ip daddr \${LOCAL_REAL} tcp dport \${CLIENT_PORT} counter notrack ip daddr set \${REMOTE_TUN} tcp dport set \${BACKEND_PORT}
        iifname "\${TUN_IF}" ip saddr \${REMOTE_TUN} tcp sport \${BACKEND_PORT} counter notrack
    }
    chain forward {
        type filter hook forward priority -5; policy accept;
        iifname "\${IF_WAN}" oifname "\${TUN_IF}" ip daddr \${REMOTE_TUN} tcp dport \${BACKEND_PORT} tcp flags & (syn | rst) == syn tcp option maxseg size > 1340 tcp option maxseg size set 1340
        iifname "\${IF_WAN}" oifname "\${TUN_IF}" ip daddr \${REMOTE_TUN} tcp dport \${BACKEND_PORT} counter accept
        iifname "\${TUN_IF}" oifname "\${IF_WAN}" ip saddr \${REMOTE_TUN} tcp sport \${BACKEND_PORT} tcp flags & (syn | ack) == (syn | ack) counter accept
        iifname "\${TUN_IF}" counter drop
        oifname "\${TUN_IF}" counter drop
    }
    chain post {
        type filter hook postrouting priority 300; policy accept;
        iifname "\${TUN_IF}" oifname "\${IF_WAN}" ip saddr \${REMOTE_TUN} tcp sport \${BACKEND_PORT} tcp flags & (syn | ack) == (syn | ack) counter ip saddr set \${LOCAL_REAL} tcp sport set \${CLIENT_PORT}
    }
}
NFT
    fi
fi

echo "ESP tunnel \${TUN_IF} UP (if_id=\${IF_ID}, dsr=\${DSR_MODE})"
UP
    chmod 755 "$script_path"
}

generate_esp_down() {
    local script_path="$1"
    cat > "$script_path" <<DOWN
#!/bin/bash
# Managed by XManager ESP Tunnel Manager v${VERSION}
TUNNEL_ID="${TUNNEL_ID}"
ROLE="${ROLE}"
DIRECTION="${DIRECTION:-direct}"
TUN_IF="${TUN_IF}"
REMOTE_REAL="${REMOTE_REAL}"
DSR_MODE="${DSR_MODE}"
ROUTE_TABLE="${ROUTE_TABLE}"
RULE_PRIORITY="${RULE_PRIORITY}"
ROUTE_MARK="${ROUTE_MARK}"
CONN_NAME="esp-tun-${TUNNEL_ID}"
NFT_TABLE="esp_dsr_${TUNNEL_ID}"
STATE_DIR="${STATE_DIR}"

mkdir -p -m 700 "\${STATE_DIR}"
touch "\${STATE_DIR}/\${TUN_IF}.stopped"

nft delete table ip "\${NFT_TABLE}" 2>/dev/null || true
nft delete table ip "xfwd_esp_pmap_\${TUNNEL_ID}" 2>/dev/null || true

if [ "\${DSR_MODE}" = "standalone" ] && [ "\${ROLE}" = "kharej" ]; then
    ip rule del priority "\${RULE_PRIORITY}" fwmark "\${ROUTE_MARK}/0xffffffff" lookup "\${ROUTE_TABLE}" 2>/dev/null || true
    ip route del default dev "\${TUN_IF}" table "\${ROUTE_TABLE}" 2>/dev/null || true
    ip route del throw "\${REMOTE_REAL}/32" table "\${ROUTE_TABLE}" 2>/dev/null || true
fi

if command -v swanctl &>/dev/null && systemctl is-active --quiet strongswan; then
    swanctl --terminate --ike "\${CONN_NAME}" --timeout 3 >/dev/null 2>&1 || true
    swanctl --unload-conn --name "\${CONN_NAME}" >/dev/null 2>&1 || true
fi

ip link set dev "\${TUN_IF}" down 2>/dev/null || true
ip link del dev "\${TUN_IF}" 2>/dev/null || true

echo "ESP tunnel \${TUN_IF} DOWN"
DOWN
    chmod 755 "$script_path"
}

generate_watchdog() {
    local script_path="$1"
    cat > "$script_path" <<WD
#!/bin/bash
# Managed by XManager ESP Tunnel Manager v${VERSION}
TUNNEL_ID="${TUNNEL_ID}"
TUN_IF="${TUN_IF}"
ROLE="${ROLE}"
DIRECTION="${DIRECTION:-direct}"
UP_SCRIPT="${SCRIPTS_DIR}/${TUN_IF}-up.sh"
STATE_DIR="${STATE_DIR}"
FAIL_FILE="\${STATE_DIR}/\${TUN_IF}.fails"
COOLDOWN_FILE="\${STATE_DIR}/\${TUN_IF}.cooldown"
STOP_FILE="\${STATE_DIR}/\${TUN_IF}.stopped"
TAG="wd-\${TUN_IF}"

[ -f "\${STOP_FILE}" ] && exit 0

mkdir -p -m 700 "\${STATE_DIR}"

LOCAL_TUN=\$(grep -E '^LOCAL_TUN=' "\${UP_SCRIPT}" 2>/dev/null | head -1 | sed -E 's/^LOCAL_TUN=//; s/^["'\'']//; s/["'\'']$//')
SUBNET_PREFIX=\$(echo "\${LOCAL_TUN}" | sed -E 's/\.[0-9]+\/[0-9]+\$//')
if [[ "\${LOCAL_TUN}" == *".1/"* ]]; then
    TARGET_IP="\${SUBNET_PREFIX}.2"
else
    TARGET_IP="\${SUBNET_PREFIX}.1"
fi

if ! ip link show "\${TUN_IF}" >/dev/null 2>&1; then
    logger -t "\${TAG}" "Interface \${TUN_IF} missing - restarting esp-tunnel-\${TUNNEL_ID}"
    systemctl restart "esp-tunnel-\${TUNNEL_ID}" || true
    exit 0
fi

# Verify peer over ESP tunnel; on failure use 2-stage recovery (soft SA reset first, interface restart only at 6+ fails)
if ping -c 2 -W 2 -I "\${TUN_IF}" "\${TARGET_IP}" >/dev/null 2>&1; then
    rm -f "\${FAIL_FILE}" "\${COOLDOWN_FILE}"
    exit 0
fi

fails=\$(cat "\${FAIL_FILE}" 2>/dev/null || echo 0)
[[ ! "\$fails" =~ ^[0-9]+$ ]] && fails=0
fails=\$((fails + 1))
echo "\$fails" > "\${FAIL_FILE}"
logger -t "\${TAG}" "Tunnel \${TUN_IF} ping failed (\${fails}/3)"

if [ "\$fails" -ge 3 ]; then
    now=\$(date +%s)
    next_try=\$(cat "\${COOLDOWN_FILE}" 2>/dev/null || echo 0)
    [[ ! "\$next_try" =~ ^[0-9]+$ ]] && next_try=0
    if [ "\$now" -lt "\$next_try" ]; then
        exit 0
    fi
    echo \$((now + 30)) > "\${COOLDOWN_FILE}"

    inst_cnt=0
    if command -v swanctl &>/dev/null; then
        inst_cnt=\$(swanctl --list-sas --ike "esp-tun-\${TUNNEL_ID}" 2>/dev/null | grep -c "INSTALLED" || true)
    fi
    [[ ! "\$inst_cnt" =~ ^[0-9]+$ ]] && inst_cnt=0

    if [ "\$fails" -ge 6 ]; then
        logger -t "\${TAG}" "Stage 2 recovery: restarting esp-tunnel-\${TUNNEL_ID} after \${fails} failed checks"
        systemctl restart "esp-tunnel-\${TUNNEL_ID}" || true
        echo 0 > "\${FAIL_FILE}"
    elif { [ "\${ROLE}" = "iran" ] && [ "\${DIRECTION:-direct}" != "reverse" ]; } || { [ "\${ROLE}" = "kharej" ] && [ "\${DIRECTION:-direct}" = "reverse" ]; } && command -v swanctl &>/dev/null; then
        logger -t "\${TAG}" "Stage 1 recovery (initiator): resetting SA for esp-tun-\${TUNNEL_ID} (installed=\${inst_cnt})"
        if [ "\${inst_cnt}" -eq 0 ]; then
            swanctl --load-all >/dev/null 2>&1 || true
            swanctl --initiate --child "esp-tun-\${TUNNEL_ID}-child" --timeout 5 >/dev/null 2>&1 || true
        else
            swanctl --terminate --ike "esp-tun-\${TUNNEL_ID}" --timeout 3 >/dev/null 2>&1 || true
            swanctl --load-all >/dev/null 2>&1 || true
            swanctl --initiate --child "esp-tun-\${TUNNEL_ID}-child" --timeout 5 >/dev/null 2>&1 || true
        fi
    elif command -v swanctl &>/dev/null; then
        # Kharej: clear stale SA without deleting espN netdev (preserves XForwarder table 42600 routes)
        logger -t "\${TAG}" "Stage 1 recovery (kharej): soft-clearing SA for esp-tun-\${TUNNEL_ID} without deleting \${TUN_IF}"
        ip link set dev "\${TUN_IF}" up >/dev/null 2>&1 || true
        sysctl -w "net.ipv4.conf.\${TUN_IF}.rp_filter=0" >/dev/null 2>&1 || true
        swanctl --terminate --ike "esp-tun-\${TUNNEL_ID}" --timeout 3 >/dev/null 2>&1 || true
        swanctl --load-all >/dev/null 2>&1 || true
    else
        systemctl restart "esp-tunnel-\${TUNNEL_ID}" || true
        echo 0 > "\${FAIL_FILE}"
    fi
fi
WD
    chmod 755 "$script_path"
}

write_systemd_units() {
    local tid="$1" up_script="$2" down_script="$3" wd_script="$4" role_label="$5" remote_tun="$6"
    local svc_tun="${SYSTEMD_DIR}/esp-tunnel-${tid}.service"
    local svc_ka="${SYSTEMD_DIR}/esp-keepalive-${tid}.service"
    local svc_wd="${SYSTEMD_DIR}/esp-watchdog-${tid}.service"
    local tmr_wd="${SYSTEMD_DIR}/esp-watchdog-${tid}.timer"

    cat > "$svc_tun" <<UNIT
[Unit]
Description=ESP XFRM Tunnel ${tid} - ${role_label}
Wants=network-online.target strongswan.service
After=network-online.target strongswan.service

[Service]
Type=oneshot
ExecStart=${up_script}
ExecStop=${down_script}
RemainAfterExit=yes
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
UNIT

    cat > "$svc_ka" <<UNIT
[Unit]
Description=ESP Tunnel ${tid} Keep-Alive
After=esp-tunnel-${tid}.service
Requires=esp-tunnel-${tid}.service

[Service]
Type=simple
ExecStart=/bin/bash -c 'while true; do ping -c 1 -W 2 -I esp${tid} ${remote_tun} >/dev/null 2>&1 || true; sleep 5; done'
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT

    cat > "$svc_wd" <<UNIT
[Unit]
Description=ESP Tunnel ${tid} Watchdog Check
After=esp-tunnel-${tid}.service

[Service]
Type=oneshot
ExecStart=${wd_script}
UNIT

    cat > "$tmr_wd" <<UNIT
[Unit]
Description=ESP Tunnel ${tid} Watchdog Timer

[Timer]
OnBootSec=25s
OnUnitActiveSec=10s
AccuracySec=1s

[Install]
WantedBy=timers.target
UNIT

    chmod 644 "$svc_tun" "$svc_ka" "$svc_wd" "$tmr_wd"
    systemctl daemon-reload
    systemctl enable "esp-tunnel-${tid}" "esp-keepalive-${tid}" "esp-watchdog-${tid}.timer" &>/dev/null || true
}

create_systemd_units() {
    local tid="$1" up_script="$2" down_script="$3" wd_script="$4" role_label="$5" remote_tun="$6"
    write_systemd_units "$tid" "$up_script" "$down_script" "$wd_script" "$role_label" "$remote_tun"
    if ! systemctl restart "esp-tunnel-${tid}"; then
        return 1
    fi
    systemctl restart "esp-keepalive-${tid}" || true
    systemctl restart "esp-watchdog-${tid}.timer" || true
}

# ─── Setup Flows ──────────────────────────────────────────────────
setup_role() {
    local role="$1"
    local role_label="Iran"
    [ "$role" = "kharej" ] && role_label="Kharej (Outside)"

    echo ""
    print_double_line
    echo -e " ${CYAN}${BOLD}Setup ESP / XFRM Tunnel — ${role_label} Server${NC}"
    print_double_line

    if [ -f "${SCRIPTS_DIR}/esp-up.sh" ] || [ -f "${SYSTEMD_DIR}/esp-tunnel-.service" ] || ip link show dev "esp" &>/dev/null; then
        msg_warn "Detected an unnumbered legacy/incomplete ESP tunnel ('esp') on this server."
        local clean_leg=""
        read -r -p "  Remove this unnumbered 'esp' tunnel before creating 'esp1'? (Y/n): " clean_leg
        if [[ ! "$clean_leg" =~ ^[Nn]$ ]]; then
            cleanup_unnumbered_legacy
        fi
    fi

    ensure_prereqs || return 1

    local tid=""
    read_tunnel_id tid

    local def_wan def_ip
    def_wan=$(detect_default_iface)
    [ -z "$def_wan" ] && def_wan="eth0"
    local if_wan=""
    read_interface "Public WAN interface" "$def_wan" if_wan
    def_ip=$(detect_iface_ip "$if_wan")

    local local_real="" remote_real=""
    read_ip "This server public IPv4" "$def_ip" local_real
    while true; do
        if [ "$role" = "iran" ]; then
            read_ip "Outside (Kharej) server public IPv4" "" remote_real
        else
            read_ip "Iran server public IPv4" "" remote_real
        fi
        if [ "$remote_real" = "$local_real" ]; then
            msg_err "Peer IP (${remote_real}) cannot be the same as this server's local IP!"
            continue
        fi
        break
    done

    local tun_if="esp${tid}"
    local free_sub
    free_sub=$(find_free_tunnel_subnet "10.87" "$tid")
    local custom_sub=""
    while true; do
        read_input "Tunnel /30 subnet prefix (Enter for ${free_sub}, or e.g. 10.250.51)" "$free_sub" custom_sub
        custom_sub=$(normalize_subnet_prefix "$custom_sub")
        if validate_subnet_prefix "$custom_sub"; then
            break
        fi
        msg_err "Invalid /24 prefix '${custom_sub}'. Example: ${free_sub} or 10.250.51"
    done

    local local_tun remote_tun outside_tun_ip
    if [ "$role" = "iran" ]; then
        local_tun="${custom_sub}.1/30"
        remote_tun="${custom_sub}.2"
        outside_tun_ip="${custom_sub}.2"
    else
        local_tun="${custom_sub}.2/30"
        remote_tun="${custom_sub}.1"
        outside_tun_ip="${custom_sub}.2"
    fi
    msg_ok "Subnet: ${custom_sub}.0/30 (Iran: ${custom_sub}.1 | Kharej: ${custom_sub}.2)"

    local tun_mtu=""
    read_mtu "XFRM interface MTU" "1400" tun_mtu

    echo ""
    msg_info "ESP encapsulation / transport mode:"
    echo -e "   ${GREEN}1)${NC} Raw ESP (IP Protocol 50, encap=no — Default, zero UDP encap overhead)"
    echo -e "   ${CYAN}2)${NC} ESP-in-UDP Asymmetric ECMP Ports (encap=yes — bypasses congested ECMP hash)"
    local emode="" encap_mode="no"
    read -r -p "  Select [1]: " emode
    emode=$(echo "${emode:-1}" | tr -d '\r\n[:space:]')
    [ "$emode" = "2" ] && encap_mode="yes"

    echo ""
    local ike_port="" local_port_val="" remote_port_val=""
    read_port "IKEv2 base UDP port (${DEFAULT_IKE_PORT} recommended to avoid ISP NAT/ALG on 500)" "${DEFAULT_IKE_PORT}" ike_port
    resolve_esp_ports "$tid" "$role" "$encap_mode" "$ike_port"
    if [ "$encap_mode" = "yes" ]; then
        read_port "Local ESP-in-UDP port (${role_label})" "${RESOLVED_LOCAL_PORT}" local_port_val
        read_port "Remote peer ESP-in-UDP port" "${RESOLVED_REMOTE_PORT}" remote_port_val
        resolve_esp_ports "$tid" "$role" "$encap_mode" "$ike_port" "$local_port_val" "$remote_port_val"
    fi
    ike_port="$RESOLVED_IKE_PORT"
    local_port_val="$RESOLVED_LOCAL_PORT"
    remote_port_val="$RESOLVED_REMOTE_PORT"
    local nat_t_port_val="$RESOLVED_NAT_T_PORT"
    local swan_local_port_val="$RESOLVED_SWAN_LOCAL_PORT"
    local swan_remote_port_val="$RESOLVED_SWAN_REMOTE_PORT"

    echo ""
    msg_info "Forwarding integration mode:"
    echo -e "   ${GREEN}1)${NC} Pure ESP interface only — manage forwarding in XForwarder (Recommended)"
    echo -e "      (Use 'nftables_dsr_synack' on Iran and 'nftables_dsr_direct' on Outside)"
    echo -e "   ${CYAN}2)${NC} Standalone Direct-Return DSR rules in nftables (all-in-one without XForwarder)"
    local fmode="" dsr_mode="xforwarder" client_port="1036" backend_port="24443"
    read -r -p "  Select [1]: " fmode
    fmode=$(echo "${fmode:-1}" | tr -d '\r\n[:space:]')
    if [ "$fmode" = "2" ]; then
        dsr_mode="standalone"
        read_port "Public client TCP port on Iran" "1036" client_port
        read_port "Backend VPN TCP port on ${outside_tun_ip}" "24443" backend_port
    fi

    local psk_file="${ESP_CFG_DIR}/esp${tid}.psk"
    local psk_val="" psk_generated="0"
    read_or_generate_psk "$role" "$psk_file" psk_val psk_generated

    local if_id reqid route_table rule_prio route_mark
    if_id=$(printf '0x%x' $((0x4250 + tid)))
    reqid=$((4251000 + tid))
    route_table=$((42500 + tid))
    rule_prio=$((12500 + tid))
    route_mark=$(printf '0x%08x' $((0x42510000 + tid)))

    echo ""
    print_double_line
    echo -e " ${YELLOW}${BOLD}Review Configuration (Tunnel ID ${tid})${NC}"
    print_line
    echo -e "  Role             : ${WHITE}${role_label}${NC}"
    echo -e "  XFRM Interface   : ${CYAN}${tun_if}${NC} (if_id=${if_id}, reqid=${reqid})"
    echo -e "  WAN Interface    : ${CYAN}${if_wan}${NC}"
    echo -e "  Local Public IP  : ${GREEN}${local_real}${NC}"
    echo -e "  Peer Public IP   : ${GREEN}${remote_real}${NC}"
    echo -e "  Local Tunnel IP  : ${YELLOW}${local_tun}${NC}"
    echo -e "  Peer Tunnel IP   : ${YELLOW}${remote_tun}${NC}"
    echo -e "  MTU              : ${WHITE}${tun_mtu}${NC}"
    echo -e "  Encap Mode       : ${CYAN}${encap_mode}${NC}"
    if [ "$encap_mode" = "yes" ]; then
        echo -e "  ESP-in-UDP Ports : ${CYAN}local ${local_port_val} <-> remote ${remote_port_val}${NC} (IKE base ${ike_port})"
    else
        echo -e "  IKEv2 UDP Port   : ${CYAN}${ike_port}${NC}"
    fi
    echo -e "  Forward Mode     : ${MAGENTA}${dsr_mode}${NC}"
    if [ "$dsr_mode" = "standalone" ]; then
        echo -e "  Client/Backend   : ${CYAN}${client_port} -> ${outside_tun_ip}:${backend_port}${NC} (table ${route_table}, mark ${route_mark})"
    fi
    echo -e "  PSK File         : ${DIM}${psk_file} (0600)${NC}"
    print_double_line

    local confirm=""
    read -p "  Apply configuration and start ESP tunnel? (Y/n): " confirm
    if [[ "$confirm" =~ ^[Nn]$ ]]; then
        msg_warn "Aborted by user."
        return 0
    fi

    TUNNEL_ID="$tid"
    ROLE="$role"
    DIRECTION="$direction"
    TUN_IF="$tun_if"
    IF_WAN="$if_wan"
    LOCAL_REAL="$local_real"
    REMOTE_REAL="$remote_real"
    LOCAL_TUN="$local_tun"
    REMOTE_TUN="$remote_tun"
    TUN_MTU="$tun_mtu"
    IF_ID="$if_id"
    REQ_ID="$reqid"
    DSR_MODE="$dsr_mode"
    ENCAP_MODE="$encap_mode"
    IKE_PORT="$ike_port"
    CHARON_NAT_T="$nat_t_port_val"
    LOCAL_PORT="$local_port_val"
    REMOTE_PORT="$remote_port_val"
    CLIENT_PORT="$client_port"
    BACKEND_PORT="$backend_port"
    ROUTE_TABLE="$route_table"
    RULE_PRIORITY="$rule_prio"
    ROUTE_MARK="$route_mark"

    local up_script="${SCRIPTS_DIR}/${tun_if}-up.sh"
    local down_script="${SCRIPTS_DIR}/${tun_if}-down.sh"
    local wd_script="${SCRIPTS_DIR}/${tun_if}-watchdog.sh"

    persist_sysctl_tuning
    local force_ike_port=0
    [ -n "${CLI_UPGRADE_IKE_PORT:-}" ] && force_ike_port=1
    ensure_charon_no_routes "$ike_port" "$tid" "$force_ike_port" "$nat_t_port_val"
    generate_swanctl_conf "$tid" "$role" "$local_real" "$remote_real" "$outside_tun_ip" "$if_id" "$reqid" "$psk_val" "$encap_mode" "$ike_port" "$swan_local_port_val" "$swan_remote_port_val" "$direction"
    generate_esp_up "$up_script"
    generate_esp_down "$down_script"
    generate_watchdog "$wd_script"
    if ! create_systemd_units "$tid" "$up_script" "$down_script" "$wd_script" "$role_label" "$remote_tun"; then
        echo ""
        msg_err "ESP Tunnel ${tid} (${tun_if}) failed to start! Check: journalctl -xeu esp-tunnel-${tid}.service"
        return 1
    fi
    apply_live_nic_tuning "$if_wan"

    echo ""
    msg_ok "ESP Tunnel ${tid} (${tun_if}) configured and started!"
    if [ "$role" = "iran" ]; then
        echo ""
        print_double_line
        echo -e " ${YELLOW}${BOLD}Copy these settings to your Kharej server (Step 4):${NC}"
        echo -e "  Tunnel ID     : ${WHITE}${tid}${NC}"
        echo -e "  Subnet Prefix : ${WHITE}${custom_sub}${NC}"
        echo -e "  Encap Mode    : ${WHITE}${encap_mode}${NC}"
        echo -e "  IKEv2 Port    : ${WHITE}${ike_port}${NC}"
        if [ "$encap_mode" = "yes" ]; then
            echo -e "  Kharej Port   : ${WHITE}${remote_port_val}${NC} (Remote on Kharej = ${local_port_val})"
        fi
        echo -e "  64-hex PSK    : ${YELLOW}${BOLD}${psk_val}${NC}"
        echo -e "  ${DIM}(Saved at ${psk_file}, chmod 600)${NC}"
        print_double_line
    else
        echo ""
        msg_info "Verifying ESP tunnel to Iran (${remote_tun})..."
        sleep 1
        if swanctl --list-sas --ike "esp-tun-${tid}" 2>/dev/null | grep -q "INSTALLED" && \
           ping -c 2 -W 1 -I "${tun_if}" "${remote_tun}" >/dev/null 2>&1; then
            msg_ok "ESP IPsec SA is INSTALLED and peer ${remote_tun} is reachable over ${tun_if}!"
        else
            local nat_t_port
            nat_t_port=$(calc_nat_t_port "$ike_port")
            msg_warn "Tunnel started; waiting for Iran to initiate or allow UDP ${ike_port} + UDP ${nat_t_port} (ESP-in-UDP) / IP Proto 50."
        fi
    fi
    if [ "$dsr_mode" = "xforwarder" ]; then
        echo ""
        msg_info "Next step in XForwarder Web UI:"
        if [ "$role" = "iran" ]; then
            echo -e "  Protocol: ${CYAN}tcp${NC} | Type: ${GREEN}NFTables DSR (SYN-ACK · Iran)${NC} | Target: ${YELLOW}${outside_tun_ip}${NC} | Tunnel Iface: ${CYAN}${tun_if}${NC} | Spoof IP: ${WHITE}${local_real}${NC}"
        else
            echo -e "  Protocol: ${CYAN}tcp${NC} | Type: ${GREEN}NFTables DSR (Direct · Outside)${NC} | Target: ${YELLOW}${outside_tun_ip}${NC} | Ingress Iface: ${CYAN}${tun_if}${NC} | Spoof IP: ${WHITE}${remote_real}${NC}"
        fi
    fi
}

setup_iran()   { setup_role "iran"; }
setup_kharej() { setup_role "kharej"; }

# ─── Management & Inspection ──────────────────────────────────────
cleanup_unnumbered_legacy() {
    systemctl stop "esp-watchdog-.timer" "esp-keepalive-" "esp-tunnel-" &>/dev/null || true
    systemctl disable "esp-watchdog-.timer" "esp-keepalive-" "esp-tunnel-" &>/dev/null || true
    rm -f "${SYSTEMD_DIR}/esp-tunnel-.service" \
          "${SYSTEMD_DIR}/esp-keepalive-.service" \
          "${SYSTEMD_DIR}/esp-watchdog-.service" \
          "${SYSTEMD_DIR}/esp-watchdog-.timer"
    rm -f "${SCRIPTS_DIR}/esp-up.sh" \
          "${SCRIPTS_DIR}/esp-down.sh" \
          "${SCRIPTS_DIR}/esp-watchdog.sh"
    if command -v swanctl &>/dev/null && systemctl is-active --quiet strongswan; then
        swanctl --terminate --ike "esp-tun-" --timeout 2 >/dev/null 2>&1 || true
        swanctl --unload-conn --name "esp-tun-" >/dev/null 2>&1 || true
    fi
    rm -f "${SWANCTL_DIR}/esp-tun-.conf" "${ESP_CFG_DIR}/esp.psk" "${STATE_DIR}/esp."*
    nft delete table ip "esp_dsr_" 2>/dev/null || true
    ip link set dev "esp" down 2>/dev/null || true
    ip link del dev "esp" 2>/dev/null || true
    systemctl daemon-reload
    msg_ok "Cleaned up unnumbered legacy 'esp' tunnel."
}

list_unmanaged_xfrm_ifaces() {
    local dev
    for dev in /sys/class/net/*; do
        [ -e "$dev" ] || continue
        local ifn
        ifn=$(basename "$dev")
        [[ "$ifn" =~ ^esp[0-9]+$ ]] && [ -f "${SCRIPTS_DIR}/${ifn}-up.sh" ] && continue
        local kind=""
        kind=$(ip -j -d link show dev "$ifn" 2>/dev/null | python3 -c "import sys,json; d=json.load(sys.stdin)[0].get('linkinfo',{}); print(d.get('info_kind',''))" 2>/dev/null || true)
        if [ "$kind" = "xfrm" ]; then
            local ips
            ips=$(ip -4 -o addr show dev "$ifn" 2>/dev/null | awk '{print $4}' | tr '\n' ' ')
            echo "  ${ifn} [kernel xfrm, unmanaged by numbered ID] | IP: ${ips:-none}"
        fi
    done
}

get_all_tunnel_ids() {
    local f tid ids=()
    for f in "${SCRIPTS_DIR}"/esp[0-9]*-up.sh; do
        [ -f "$f" ] || continue
        tid=$(basename "$f" | sed -E 's/^esp([0-9]+)-up\.sh$/\1/')
        [[ "$tid" =~ ^[0-9]+$ ]] && ids+=("$tid")
    done
    if [ ${#ids[@]} -gt 0 ]; then
        printf '%s\n' "${ids[@]}" | sort -n -u
    fi
}

list_tunnels() {
    echo ""
    print_line
    echo -e " ${CYAN}${BOLD}Configured ESP / XFRM Tunnels${NC}"
    print_line
    local ids
    mapfile -t ids < <(get_all_tunnel_ids)
    local has_legacy=0
    [ -f "${SCRIPTS_DIR}/esp-up.sh" ] && has_legacy=1
    local extra_xfrm=""
    extra_xfrm=$(list_unmanaged_xfrm_ifaces)

    if [ ${#ids[@]} -eq 0 ] && [ "$has_legacy" -eq 0 ] && [ -z "$extra_xfrm" ]; then
        msg_warn "No ESP tunnels configured yet."
        return 0
    fi
    local tid up_f role lt rt lr rr mode st sa_st
    for tid in "${ids[@]}"; do
        up_f="${SCRIPTS_DIR}/esp${tid}-up.sh"
        role=$(extract_up_var "ROLE" "$up_f")
        lt=$(extract_up_var "LOCAL_TUN" "$up_f")
        rt=$(extract_up_var "REMOTE_TUN" "$up_f")
        lr=$(extract_up_var "LOCAL_REAL" "$up_f")
        rr=$(extract_up_var "REMOTE_REAL" "$up_f")
        mode=$(extract_up_var "DSR_MODE" "$up_f")
        st=$(systemctl is-active "esp-tunnel-${tid}" 2>/dev/null || echo "inactive")
        sa_st="DOWN"
        if command -v swanctl &>/dev/null && swanctl --list-sas --ike "esp-tun-${tid}" 2>/dev/null | grep -q "INSTALLED"; then
            sa_st="INSTALLED"
        fi
        echo -e "  ID ${WHITE}${tid}${NC} (esp${tid}) | Role: ${CYAN}${role}${NC} | ${lr} <-> ${rr} | ${lt} -> ${rt} | Mode: ${mode} | Svc: ${st} | ESP SA: ${sa_st}"
    done
    if [ "$has_legacy" -eq 1 ]; then
        up_f="${SCRIPTS_DIR}/esp-up.sh"
        role=$(extract_up_var "ROLE" "$up_f")
        lt=$(extract_up_var "LOCAL_TUN" "$up_f")
        rt=$(extract_up_var "REMOTE_TUN" "$up_f")
        echo -e "  ${YELLOW}ID legacy (esp)${NC} | Role: ${CYAN}${role}${NC} | ${lt} -> ${rt} | ${YELLOW}(unnumbered - use Delete option with 'legacy' to clean)${NC}"
    fi
    if [ -n "$extra_xfrm" ]; then
        echo ""
        echo -e " ${DIM}Kernel XFRM interfaces:${NC}"
        echo -e "${CYAN}${extra_xfrm}${NC}"
    fi
}

do_dashboard() {
    print_header
    echo -e " ${BOLD}${WHITE}ESP / XFRM Tunnels Dashboard${NC}"
    print_double_line
    local ids
    mapfile -t ids < <(get_all_tunnel_ids)
    local extra_xfrm=""
    extra_xfrm=$(list_unmanaged_xfrm_ifaces)
    if [ ${#ids[@]} -eq 0 ] && [ ! -f "${SCRIPTS_DIR}/esp-up.sh" ] && [ -z "$extra_xfrm" ]; then
        msg_warn "No ESP tunnels found. Use option 3 (Iran) or 4 (Kharej) to create one."
        return 0
    fi
    local tid up_f lt rt svc_st rx tx sa_info rtt
    for tid in "${ids[@]}"; do
        up_f="${SCRIPTS_DIR}/esp${tid}-up.sh"
        lt=$(extract_up_var "LOCAL_TUN" "$up_f")
        rt=$(extract_up_var "REMOTE_TUN" "$up_f")
        svc_st=$(systemctl is-active "esp-tunnel-${tid}" 2>/dev/null || echo "inactive")
        rx=$(cat "/sys/class/net/esp${tid}/statistics/rx_bytes" 2>/dev/null || echo 0)
        tx=$(cat "/sys/class/net/esp${tid}/statistics/tx_bytes" 2>/dev/null || echo 0)
        sa_info=$(swanctl --list-sas --ike "esp-tun-${tid}" 2>/dev/null | grep -E "ESTABLISHED|INSTALLED|ESP:" | head -n 2 | tr '\n' ' ' || true)
        rtt=$(ping -c 1 -W 1 -I "esp${tid}" "$rt" 2>/dev/null | sed -n 's/.*time=\([0-9.]* ms\).*/\1/p' | head -1)
        [ -z "$rtt" ] && rtt="unreachable"
        echo -e "  ${CYAN}esp${tid}${NC} [${svc_st}] | ${lt} -> ${rt} | Ping: ${YELLOW}${rtt}${NC} | RX: $(format_bytes "$rx") | TX: $(format_bytes "$tx")"
        [ -n "$sa_info" ] && echo -e "    ${DIM}${sa_info}${NC}"
    done
    if [ -n "$extra_xfrm" ]; then
        echo ""
        echo -e " ${YELLOW}Other kernel XFRM interfaces:${NC}"
        echo -e "${CYAN}${extra_xfrm}${NC}"
    fi
    print_double_line
}

do_health_check() {
    echo ""
    msg_info "Checking health of all ESP tunnels..."
    local ids tid up_f rt
    mapfile -t ids < <(get_all_tunnel_ids)
    [ ${#ids[@]} -eq 0 ] && { msg_warn "No ESP tunnels found."; return 0; }
    for tid in "${ids[@]}"; do
        up_f="${SCRIPTS_DIR}/esp${tid}-up.sh"
        rt=$(extract_up_var "REMOTE_TUN" "$up_f")
        echo -n "  esp${tid} -> ${rt}: "
        if ping -c 3 -i 0.2 -W 1 -I "esp${tid}" "$rt" >/dev/null 2>&1; then
            echo -e "${GREEN}OK${NC}"
        else
            echo -e "${RED}FAILED${NC}"
        fi
    done
}

select_tunnel_id() {
    local _stid_var="$1"
    local _stid=""
    list_tunnels
    echo ""
    read_input "Enter Tunnel ID" "" _stid
    _stid=$(echo "$_stid" | tr -d '\r\n[:space:]')
    if [[ ! "$_stid" =~ ^[0-9]+$ ]] || [ ! -f "${SCRIPTS_DIR}/esp${_stid}-up.sh" ]; then
        msg_err "Tunnel ID '${_stid}' not found."
        return 1
    fi
    printf -v "$_stid_var" "%s" "$_stid"
    return 0
}

do_start()   { local id; select_tunnel_id id || return 1; systemctl start "esp-tunnel-${id}" "esp-keepalive-${id}" "esp-watchdog-${id}.timer"; msg_ok "Started esp${id}."; }
do_restart() { local id; select_tunnel_id id || return 1; systemctl restart "esp-tunnel-${id}" "esp-keepalive-${id}" "esp-watchdog-${id}.timer"; msg_ok "Restarted esp${id}."; }
do_stop()    { local id; select_tunnel_id id || return 1; systemctl stop "esp-watchdog-${id}.timer" "esp-keepalive-${id}" "esp-tunnel-${id}"; msg_ok "Stopped esp${id}."; }

do_rekey() {
    local id
    select_tunnel_id id || return 1
    msg_info "Rekeying CHILD_SA esp-tun-${id}-child..."
    swanctl --rekey --child "esp-tun-${id}-child" && msg_ok "Rekey completed." || msg_err "Rekey failed."
    swanctl --list-sas --ike "esp-tun-${id}" 2>/dev/null || true
}

do_status() {
    local id
    select_tunnel_id id || return 1
    echo ""
    systemctl status "esp-tunnel-${id}" --no-pager || true
    echo ""
    ip -d link show dev "esp${id}" 2>/dev/null || true
    ip -4 addr show dev "esp${id}" 2>/dev/null || true
    echo ""
    swanctl --list-sas --ike "esp-tun-${id}" 2>/dev/null || true
    echo ""
    nft list table ip "esp_dsr_${id}" 2>/dev/null || true
}

do_bulk_action() {
    local action="$1"
    local ids tid
    mapfile -t ids < <(get_all_tunnel_ids)
    [ ${#ids[@]} -eq 0 ] && { msg_warn "No ESP tunnels found."; return 0; }
    for tid in "${ids[@]}"; do
        if [ "$action" = "stop" ]; then
            systemctl stop "esp-watchdog-${tid}.timer" "esp-keepalive-${tid}" "esp-tunnel-${tid}" || true
        else
            systemctl "$action" "esp-tunnel-${tid}" "esp-keepalive-${tid}" "esp-watchdog-${tid}.timer" || true
        fi
        msg_ok "${action}: esp${tid}"
    done
}

do_logs() {
    local id
    select_tunnel_id id || return 1
    journalctl -u "esp-tunnel-${id}" -u "esp-watchdog-${id}" -u strongswan -n 40 --no-pager || true
}

do_delete() {
    list_tunnels
    echo ""
    local id=""
    read_input "Enter Tunnel ID to delete (or 'legacy' for unnumbered esp)" "" id
    id=$(echo "$id" | tr -d '\r\n[:space:]')
    if [ "$id" = "legacy" ] || [ "$id" = "esp" ]; then
        if [ -f "${SCRIPTS_DIR}/esp-up.sh" ] || ip link show dev "esp" &>/dev/null; then
            local ans=""
            read -r -p "  Delete unnumbered legacy 'esp' tunnel? (y/N): " ans
            [[ ! "$ans" =~ ^[Yy]$ ]] && { msg_warn "Canceled."; return 0; }
            cleanup_unnumbered_legacy
            return 0
        fi
        msg_err "No legacy 'esp' tunnel found."
        return 1
    fi
    if [[ ! "$id" =~ ^[0-9]+$ ]] || [ ! -f "${SCRIPTS_DIR}/esp${id}-up.sh" ]; then
        msg_err "Tunnel ID '${id}' not found."
        return 1
    fi
    local ans=""
    read -r -p "  Permanently delete ESP tunnel esp${id} and its config/PSK? (y/N): " ans
    [[ ! "$ans" =~ ^[Yy]$ ]] && { msg_warn "Canceled."; return 0; }

    systemctl stop "esp-watchdog-${id}.timer" "esp-keepalive-${id}" "esp-tunnel-${id}" &>/dev/null || true
    systemctl disable "esp-watchdog-${id}.timer" "esp-keepalive-${id}" "esp-tunnel-${id}" &>/dev/null || true

    rm -f "${SYSTEMD_DIR}/esp-tunnel-${id}.service" \
          "${SYSTEMD_DIR}/esp-keepalive-${id}.service" \
          "${SYSTEMD_DIR}/esp-watchdog-${id}.service" \
          "${SYSTEMD_DIR}/esp-watchdog-${id}.timer"
    rm -f "${SCRIPTS_DIR}/esp${id}-up.sh" \
          "${SCRIPTS_DIR}/esp${id}-down.sh" \
          "${SCRIPTS_DIR}/esp${id}-watchdog.sh"
    rm -f "${SWANCTL_DIR}/esp-tun-${id}.conf" "${ESP_CFG_DIR}/esp${id}.psk"
    rm -f "${STATE_DIR}/esp${id}."*

    if [ ! "$(ls -A "${SWANCTL_DIR}" 2>/dev/null)" ]; then
        rm -f "${STRONGSWAN_DIR}/xmanager-esp.conf" "${STRONGSWAN_DIR}/xmanager-esp-port.conf"
    fi
    systemctl daemon-reload
    msg_ok "Deleted ESP tunnel esp${id} cleanly."
}

_ping_loss_pct() {
    local target="$1" count="${2:-10}" interval="${3:-0.2}" pct=""
    pct=$(ping -c "$count" -i "$interval" -W 1 "$target" 2>/dev/null | awk -F',' '/packet loss/{for(i=1;i<=NF;i++) if($i~/packet loss/){gsub(/[^0-9.]/,"",$i); if($i!="") printf "%d", ($i+0.5); exit}}')
    [ -z "$pct" ] && pct="100"
    printf '%s' "$pct"
}

diagnose_esp_health() {
    local tid="$1"
    local up_f="${SCRIPTS_DIR}/esp${tid}-up.sh"
    [ -f "$up_f" ] || return 0
    local remote_real remote_tun encap_mode ike_port tun_if
    remote_real=$(extract_up_var "REMOTE_REAL" "$up_f")
    remote_tun=$(extract_up_var "REMOTE_TUN" "$up_f")
    encap_mode=$(extract_up_var "ENCAP_MODE" "$up_f")
    ike_port=$(extract_up_var "IKE_PORT" "$up_f")
    tun_if=$(extract_up_var "TUN_IF" "$up_f")
    [ -z "$encap_mode" ] && encap_mode="no"
    [ -z "$ike_port" ] && ike_port="500"
    [ -z "$tun_if" ] && tun_if="esp${tid}"
    local remote_tun_ip="${remote_tun%/*}"

    # Wait briefly for IKEv2/CHILD_SA to reach INSTALLED and peer reload to settle
    local w=0 sa_installed=0
    while [ $w -lt 6 ]; do
        if swanctl --list-sas --ike "esp-tun-${tid}" 2>/dev/null | grep -q "INSTALLED"; then
            sa_installed=1
            sleep 1
            break
        fi
        sleep 1
        w=$((w + 1))
    done
    if [ -n "$remote_tun_ip" ]; then
        local pw=0
        while [ $pw -lt 4 ]; do
            ping -c 1 -W 1 "$remote_tun_ip" >/dev/null 2>&1 && break
            sleep 1
            pw=$((pw + 1))
        done
    fi

    local tun_loss="100" wan_loss="100"
    [ -n "$remote_tun_ip" ] && tun_loss=$(_ping_loss_pct "$remote_tun_ip" 10 0.2)
    [ -n "$remote_real" ] && wan_loss=$(_ping_loss_pct "$remote_real" 10 0.2)

    local charon_port port_conflict=0
    charon_port=$(read_charon_configured_port)
    if [ "$ike_port" != "$charon_port" ] && { [ -f "${STRONGSWAN_DIR}/xmanager-esp.conf" ] || [ -f "${STRONGSWAN_DIR}/xmanager-esp-port.conf" ]; }; then
        port_conflict=1
    fi

    local alt_encap=""
    # Only recommend encap switching when CHILD_SA is installed so handshake outages do not trigger false flips
    if [ "$port_conflict" -eq 0 ] && [ "$sa_installed" -eq 1 ] && [ "$tun_loss" -ge 10 ] && [ "$wan_loss" -le 3 ]; then
        [ "$encap_mode" = "yes" ] && alt_encap="no" || alt_encap="yes"
    fi
    if [ "$port_conflict" -eq 1 ]; then
        echo "XFWD_DIAG: id=${tid} encap=${encap_mode} ike_port=${ike_port} charon_port=${charon_port} sa_installed=${sa_installed} port_conflict=1 tun_loss=${tun_loss} wan_loss=${wan_loss}"
        msg_warn "esp${tid}: IKEv2 port (${ike_port}) differs from active charon port (${charon_port}) — align both servers with '--ike-port ${charon_port}' (or '${DEFAULT_IKE_PORT}')."
    elif [ "$sa_installed" -eq 0 ] && [ "$wan_loss" -le 3 ] && [ "$ike_port" = "500" ]; then
        echo "XFWD_DIAG: id=${tid} encap=${encap_mode} ike_port=${ike_port} charon_port=${charon_port} sa_installed=0 port_conflict=0 tun_loss=${tun_loss} wan_loss=${wan_loss}"
        msg_warn "esp${tid}: IKEv2 SA did not establish on UDP/500 while WAN ICMP is clean (${wan_loss}%) — ISP NAT/ALG on port 500 suspected; re-run with '--ike-port ${DEFAULT_IKE_PORT}' on both servers."
    elif [ -n "$alt_encap" ]; then
        echo "XFWD_DIAG: id=${tid} encap=${encap_mode} ike_port=${ike_port} charon_port=${charon_port} sa_installed=${sa_installed} port_conflict=0 tun_loss=${tun_loss} wan_loss=${wan_loss} suggest_encap=${alt_encap}"
        if [ "$encap_mode" = "yes" ]; then
            msg_warn "esp${tid}: UDP 4500 tunnel loss (${tun_loss}%) >> WAN ICMP loss (${wan_loss}%) — UDP-4500 throttling suspected; switching to Raw ESP (--encap no) recommended."
        else
            msg_warn "esp${tid}: Raw ESP Proto-50 loss (${tun_loss}%) >> WAN ICMP loss (${wan_loss}%) — Proto-50 filtering suspected; switching to ESP-in-UDP (--encap yes) recommended."
        fi
    else
        echo "XFWD_DIAG: id=${tid} encap=${encap_mode} ike_port=${ike_port} charon_port=${charon_port} sa_installed=${sa_installed} port_conflict=0 tun_loss=${tun_loss} wan_loss=${wan_loss}"
        if [ "$tun_loss" -le 3 ]; then
            msg_ok "esp${tid} post-optimize probe: tunnel loss=${tun_loss}%, WAN loss=${wan_loss}% (encap=${encap_mode})."
        elif [ "$wan_loss" -ge 5 ]; then
            local gw_ip gw_loss="N/A"
            gw_ip=$(ip route show default 2>/dev/null | awk '/default/{print $3; exit}')
            [ -n "$gw_ip" ] && gw_loss=$(_ping_loss_pct "$gw_ip" 10 0.1)
            msg_warn "esp${tid} upstream/ISP WAN loss=${wan_loss}% (tunnel=${tun_loss}%, gateway=${gw_loss}%)."
        fi
    fi
}

upgrade_single_tunnel() {
    local tid="$1"
    local up_f="${SCRIPTS_DIR}/esp${tid}-up.sh"
    local down_f="${SCRIPTS_DIR}/esp${tid}-down.sh"
    local wd_f="${SCRIPTS_DIR}/esp${tid}-watchdog.sh"
    local swan_f="${SWANCTL_DIR}/esp-tun-${tid}.conf"
    local psk_f="${ESP_CFG_DIR}/esp${tid}.psk"

    if [ ! -f "$up_f" ]; then
        msg_warn "Skipping esp${tid}: ${up_f} not found."
        return 1
    fi

    local role tun_if if_wan local_real remote_real local_tun remote_tun
    local tun_mtu if_id reqid dsr_mode encap_mode old_encap ike_port local_port remote_port nat_t_port
    local client_port backend_port route_table rule_prio route_mark direction
    role=$(extract_up_var "ROLE" "$up_f")
    direction=$(extract_up_var "DIRECTION" "$up_f")
    if [ "$direction" != "direct" ] && [ "$direction" != "reverse" ] && [ -f "$swan_f" ]; then
        local _sa
        _sa=$(grep -E '^[[:space:]]*start_action[[:space:]]*=' "$swan_f" 2>/dev/null | head -1 | sed -E 's/^[^=]+=[[:space:]]*//' | tr -d '\r\n[:space:]')
        if { [ "$role" = "iran" ] && [ "$_sa" = "none" ]; } || { [ "$role" = "kharej" ] && [ "$_sa" = "start" ]; }; then
            direction="reverse"
        fi
    fi
    [ "$direction" = "reverse" ] || direction="direct"
    tun_if=$(extract_up_var "TUN_IF" "$up_f")
    if_wan=$(extract_up_var "IF_WAN" "$up_f")
    local_real=$(extract_up_var "LOCAL_REAL" "$up_f")
    remote_real=$(extract_up_var "REMOTE_REAL" "$up_f")
    local_tun=$(extract_up_var "LOCAL_TUN" "$up_f")
    remote_tun=$(extract_up_var "REMOTE_TUN" "$up_f")
    tun_mtu=$(extract_up_var "TUN_MTU" "$up_f")
    if_id=$(extract_up_var "IF_ID" "$up_f")
    reqid=$(extract_up_var "REQ_ID" "$up_f")
    dsr_mode=$(extract_up_var "DSR_MODE" "$up_f")
    encap_mode=$(extract_up_var "ENCAP_MODE" "$up_f")
    ike_port=$(extract_up_var "IKE_PORT" "$up_f")
    local_port=$(extract_up_var "LOCAL_PORT" "$up_f")
    remote_port=$(extract_up_var "REMOTE_PORT" "$up_f")
    client_port=$(extract_up_var "CLIENT_PORT" "$up_f")
    backend_port=$(extract_up_var "BACKEND_PORT" "$up_f")
    route_table=$(extract_up_var "ROUTE_TABLE" "$up_f")
    rule_prio=$(extract_up_var "RULE_PRIORITY" "$up_f")
    route_mark=$(extract_up_var "ROUTE_MARK" "$up_f")

    [ -z "$tun_if" ] && tun_if="esp${tid}"
    [ -z "$if_wan" ] && { if_wan=$(detect_default_iface); [ -z "$if_wan" ] && if_wan="eth0"; }
    [ -z "$remote_tun" ] && [ -n "$local_tun" ] && remote_tun=$(derive_remote_tun_from_local "$local_tun")
    [ -z "$tun_mtu" ] && tun_mtu="1400"
    [ -z "$if_id" ] && if_id=$(printf '0x%x' $((0x4250 + tid)))
    [ -z "$reqid" ] && reqid=$((4251000 + tid))
    [ -z "$dsr_mode" ] && dsr_mode="xforwarder"
    if [ -z "$encap_mode" ] && [ -f "$swan_f" ]; then
        encap_mode=$(grep -E '^[[:space:]]*encap[[:space:]]*=' "$swan_f" 2>/dev/null | head -1 | sed -E 's/^[^=]+=[[:space:]]*//' | tr -d '\r\n[:space:]')
    fi
    [ "$encap_mode" = "yes" ] || encap_mode="no"
    old_encap="$encap_mode"
    if [ -n "${CLI_UPGRADE_ENCAP:-}" ]; then
        if [ "${CLI_UPGRADE_ENCAP}" != "yes" ] && [ "${CLI_UPGRADE_ENCAP}" != "no" ]; then
            msg_err "Invalid --encap '${CLI_UPGRADE_ENCAP}'. Must be 'yes' or 'no'."
            return 1
        fi
        encap_mode="${CLI_UPGRADE_ENCAP}"
        if [ "$encap_mode" != "$old_encap" ]; then
            local_port=""
            remote_port=""
        fi
    fi
    if [ -z "$local_port" ] && [ -f "$swan_f" ] && [ "$encap_mode" = "$old_encap" ]; then
        local_port=$(grep -E '^[[:space:]]*local_port[[:space:]]*=' "$swan_f" 2>/dev/null | head -1 | sed -E 's/^[^=]+=[[:space:]]*//' | tr -d '\r\n[:space:]')
    fi
    if [ -z "$remote_port" ] && [ -f "$swan_f" ] && [ "$encap_mode" = "$old_encap" ]; then
        remote_port=$(grep -E '^[[:space:]]*remote_port[[:space:]]*=' "$swan_f" 2>/dev/null | head -1 | sed -E 's/^[^=]+=[[:space:]]*//' | tr -d '\r\n[:space:]')
    fi
    if [ -n "${CLI_UPGRADE_LOCAL_PORT:-}" ]; then
        if [[ ! "${CLI_UPGRADE_LOCAL_PORT}" =~ ^[0-9]+$ ]] || [ "${CLI_UPGRADE_LOCAL_PORT}" -lt 1 ] || [ "${CLI_UPGRADE_LOCAL_PORT}" -gt 65535 ]; then
            msg_err "Invalid --local-port '${CLI_UPGRADE_LOCAL_PORT}'. Must be 1-65535."
            return 1
        fi
        local_port="${CLI_UPGRADE_LOCAL_PORT}"
    fi
    if [ -n "${CLI_UPGRADE_REMOTE_PORT:-}" ]; then
        if [[ ! "${CLI_UPGRADE_REMOTE_PORT}" =~ ^[0-9]+$ ]] || [ "${CLI_UPGRADE_REMOTE_PORT}" -lt 1 ] || [ "${CLI_UPGRADE_REMOTE_PORT}" -gt 65535 ]; then
            msg_err "Invalid --remote-port '${CLI_UPGRADE_REMOTE_PORT}'. Must be 1-65535."
            return 1
        fi
        remote_port="${CLI_UPGRADE_REMOTE_PORT}"
    fi
    if [ -n "${CLI_UPGRADE_IKE_PORT:-}" ]; then
        if [[ ! "${CLI_UPGRADE_IKE_PORT}" =~ ^[0-9]+$ ]] || [ "${CLI_UPGRADE_IKE_PORT}" -lt 1 ] || [ "${CLI_UPGRADE_IKE_PORT}" -gt 65535 ]; then
            msg_err "Invalid --ike-port '${CLI_UPGRADE_IKE_PORT}'. Must be 1-65535."
            return 1
        fi
        ike_port="${CLI_UPGRADE_IKE_PORT}"
    fi
    if [ -z "$ike_port" ] && [ -f "$swan_f" ]; then
        ike_port=$(resolve_swanctl_ike_port "$swan_f" "$encap_mode")
    fi
    if [ -z "$ike_port" ] && { [ -f "${STRONGSWAN_DIR}/xmanager-esp-port.conf" ] || [ -f "${STRONGSWAN_DIR}/xmanager-esp.conf" ]; }; then
        ike_port=$(read_charon_configured_port)
    fi
    [[ "$ike_port" =~ ^[0-9]+$ ]] && [ "$ike_port" -ge 1 ] && [ "$ike_port" -le 65535 ] || ike_port="500"
    if [ -z "${CLI_UPGRADE_IKE_PORT:-}" ] && [ "$encap_mode" = "yes" ] && command -v nft >/dev/null 2>&1; then
        local c_port
        c_port=$(read_charon_configured_port)
        if [ -n "$local_port" ] && [ "$local_port" != "$(calc_nat_t_port "$c_port")" ] && [ "$ike_port" -eq $((local_port - 1)) ] 2>/dev/null; then
            ike_port="${DEFAULT_IKE_PORT}"
        fi
    fi
    resolve_esp_ports "$tid" "$role" "$encap_mode" "$ike_port" "$local_port" "$remote_port"
    ike_port="$RESOLVED_IKE_PORT"
    local_port="$RESOLVED_LOCAL_PORT"
    remote_port="$RESOLVED_REMOTE_PORT"
    nat_t_port="$RESOLVED_NAT_T_PORT"
    local swan_local_port="$RESOLVED_SWAN_LOCAL_PORT"
    local swan_remote_port="$RESOLVED_SWAN_REMOTE_PORT"
    [ -z "$client_port" ] && client_port="1036"
    [ -z "$backend_port" ] && backend_port="24443"
    [ -z "$route_table" ] && route_table=$((42500 + tid))
    [ -z "$rule_prio" ] && rule_prio=$((12500 + tid))
    [ -z "$route_mark" ] && route_mark=$(printf '0x%08x' $((0x42510000 + tid)))

    if [ -z "$role" ] || [ -z "$local_real" ] || [ -z "$remote_real" ] || [ -z "$local_tun" ] || [ -z "$remote_tun" ]; then
        msg_err "Skipping esp${tid}: missing core variables in ${up_f}."
        return 1
    fi

    local psk_val=""
    if [ -f "$psk_f" ]; then
        psk_val=$(tr -d '\r\n[:space:]' < "$psk_f" 2>/dev/null || true)
    fi
    if [ -z "$psk_val" ] && [ -f "$swan_f" ]; then
        psk_val=$(grep -E '^[[:space:]]*secret[[:space:]]*=' "$swan_f" 2>/dev/null | head -1 | sed -E 's/^[^=]+=[[:space:]]*(0x)?//; s/[[:space:]]+$//' | tr -d '\r\n"'\''')
        if [[ "$psk_val" =~ ^[0-9a-fA-F]{64}$ ]]; then
            mkdir -p -m 700 "${ESP_CFG_DIR}"
            umask 077
            printf '%s\n' "$psk_val" > "$psk_f"
            chmod 600 "$psk_f"
        fi
    fi
    if [ -z "$psk_val" ]; then
        msg_err "Skipping esp${tid}: PSK not found in ${psk_f} or ${swan_f}."
        return 1
    fi

    local outside_tun_ip="$remote_tun"
    [ "$role" = "kharej" ] && outside_tun_ip="${local_tun%/*}"
    local role_label="Iran"
    [ "$role" = "kharej" ] && role_label="Kharej (Outside)"

    local was_active=0
    if systemctl is-active --quiet "esp-tunnel-${tid}" || ip link show "$tun_if" &>/dev/null; then
        [ ! -f "${STATE_DIR}/${tun_if}.stopped" ] && was_active=1
    fi

    TUNNEL_ID="$tid"
    ROLE="$role"
    DIRECTION="$direction"
    TUN_IF="$tun_if"
    IF_WAN="$if_wan"
    LOCAL_REAL="$local_real"
    REMOTE_REAL="$remote_real"
    LOCAL_TUN="$local_tun"
    REMOTE_TUN="$remote_tun"
    TUN_MTU="$tun_mtu"
    IF_ID="$if_id"
    REQ_ID="$reqid"
    DSR_MODE="$dsr_mode"
    ENCAP_MODE="$encap_mode"
    IKE_PORT="$ike_port"
    CHARON_NAT_T="$nat_t_port"
    LOCAL_PORT="$local_port"
    REMOTE_PORT="$remote_port"
    CLIENT_PORT="$client_port"
    BACKEND_PORT="$backend_port"
    ROUTE_TABLE="$route_table"
    RULE_PRIORITY="$rule_prio"
    ROUTE_MARK="$route_mark"

    local force_ike_port=0
    [ -n "${CLI_UPGRADE_IKE_PORT:-}" ] && force_ike_port=1
    ensure_charon_no_routes "$ike_port" "$tid" "$force_ike_port" "$nat_t_port"
    generate_swanctl_conf "$tid" "$role" "$local_real" "$remote_real" "$outside_tun_ip" "$if_id" "$reqid" "$psk_val" "$encap_mode" "$ike_port" "$swan_local_port" "$swan_remote_port" "$direction"
    generate_esp_up "$up_f"
    generate_esp_down "$down_f"
    generate_watchdog "$wd_f"
    write_systemd_units "$tid" "$up_f" "$down_f" "$wd_f" "$role_label" "$remote_tun"

    if [ "$was_active" -eq 1 ]; then
        rm -f "${STATE_DIR}/${tun_if}.fails" "${STATE_DIR}/${tun_if}.cooldown"
        if ip link show "$tun_if" &>/dev/null; then
            if command -v swanctl &>/dev/null && systemctl is-active --quiet strongswan; then
                # Load and validate updated swanctl config BEFORE terminating the live IKE_SA
                local load_err=""
                if ! load_err=$(swanctl --load-all 2>&1); then
                    msg_err "Aborting reload for esp${tid}: swanctl --load-all failed (${load_err})."
                    return 1
                fi
                swanctl --terminate --ike "esp-tun-${tid}" --timeout 3 >/dev/null 2>&1 || true
            fi
            # Re-run up-script to reconcile XForwarder routes and initiate once without deleting espN
            if ! bash "$up_f" >/dev/null 2>&1; then
                msg_warn "Warning: re-applying ${up_f} returned non-zero."
            fi
        else
            systemctl restart "esp-tunnel-${tid}" || true
        fi
        systemctl restart "esp-keepalive-${tid}" || true
        systemctl restart "esp-watchdog-${tid}.timer" || true
        apply_live_nic_tuning "$if_wan"
    fi

    msg_ok "Upgraded esp${tid} (${role}, ${dsr_mode}, encap=${encap_mode}, ike_port=${ike_port}, ports=${local_port}<->${remote_port}) to v${VERSION}: replay_window=1024, unique=replace, smart watchdog, XForwarder route sync."
    [ "$was_active" -eq 1 ] && diagnose_esp_health "$tid" || true
    return 0
}

do_upgrade_tunnels() {
    echo ""
    print_double_line
    echo -e " ${CYAN}${BOLD}Upgrade Existing ESP Tunnels to v${VERSION}${NC}"
    print_line
    msg_info "Preserves all IPs, subnets, ports, and PSKs while applying:"
    echo -e "   - ${GREEN}virtual espN offload off${NC} + ${GREEN}WAN gro off / auto-RPS${NC} + watchdog scrub"
    echo -e "   - ${GREEN}replay_window = 1024${NC} + ${GREEN}unique = replace${NC} + clean single CHILD_SA"
    echo -e "   - ${GREEN}Smart 2-stage watchdog${NC} + ${GREEN}XForwarder DSR Direct sync${NC}"
    echo -e "   - ${GREEN}Sysctl conflict reset${NC} + ${GREEN}post-optimize UDP-4500 vs Proto-50 check${NC}"
    print_line

    persist_sysctl_tuning
    local def_wan
    def_wan=$(detect_default_iface)
    [ -z "$def_wan" ] && def_wan="eth0"
    apply_live_nic_tuning "$def_wan"

    local ids=()
    if [ -n "${CLI_ID:-}" ]; then
        if [[ ! "${CLI_ID}" =~ ^[0-9]+$ ]] || [ "${CLI_ID}" -lt 1 ] || [ "${CLI_ID}" -gt 254 ]; then
            msg_err "Invalid --id '${CLI_ID}' for upgrade/optimize (must be 1-254)."
            return 1
        fi
        ids=("${CLI_ID}")
    else
        mapfile -t ids < <(get_all_tunnel_ids)
    fi
    if [ ${#ids[@]} -eq 0 ]; then
        msg_warn "No numbered ESP tunnels found to upgrade."
        if [ -f "${SCRIPTS_DIR}/esp-up.sh" ]; then
            msg_warn "Found unnumbered legacy 'esp' tunnel; recreate it with option 3/4 after cleaning."
        fi
        return 0
    fi

    local tid ok_cnt=0 fail_cnt=0
    for tid in "${ids[@]}"; do
        if upgrade_single_tunnel "$tid"; then
            ok_cnt=$(( ok_cnt + 1 ))
        else
            fail_cnt=$(( fail_cnt + 1 ))
        fi
    done

    if [ ${#ids[@]} -gt 1 ]; then
        local active_cport mismatch_list="" p_check=""
        active_cport=$(read_charon_configured_port)
        for tid in "${ids[@]}"; do
            p_check=$(extract_up_var "IKE_PORT" "${SCRIPTS_DIR}/esp${tid}-up.sh")
            if [ -n "$p_check" ] && [ "$p_check" != "$active_cport" ]; then
                mismatch_list="${mismatch_list:+${mismatch_list}, }esp${tid}:${p_check}"
            fi
        done
        if [ -n "$mismatch_list" ]; then
            msg_warn "IKEv2 port mismatch detected against active charon port ${active_cport}: ${mismatch_list}. Run '--action optimize --id <ID> --ike-port ${active_cport}' on BOTH servers for those tunnel(s)."
        fi
    fi

    echo ""
    if [ "$fail_cnt" -eq 0 ]; then
        msg_ok "Upgraded ${ok_cnt} tunnel(s) cleanly! Note: run --upgrade on BOTH Iran and Kharej servers for full effect."
    else
        msg_warn "Upgraded ${ok_cnt} tunnel(s), ${fail_cnt} skipped/failed."
    fi
}

# ─── Main Menu ────────────────────────────────────────────────────
main_menu() {
    while true; do
        print_header
        echo -e " ${BOLD}${WHITE}Overview${NC}"
        echo -e "  ${CYAN}1)${NC}  Dashboard"
        echo -e "  ${GREEN}2)${NC}  Health Check (ping all)"
        echo ""
        echo -e " ${BOLD}${WHITE}Setup ESP / XFRM Tunnel${NC}"
        echo -e "  ${GREEN}3)${NC}  Setup Iran Server"
        echo -e "  ${BLUE}4)${NC}  Setup Kharej Server"
        echo ""
        echo -e " ${BOLD}${WHITE}Single Tunnel${NC}"
        echo -e "  ${CYAN}5)${NC}  List Tunnels"
        echo -e "  ${GREEN}6)${NC}  Start a Tunnel"
        echo -e "  ${YELLOW}7)${NC}  Restart a Tunnel"
        echo -e "  ${YELLOW}8)${NC}  Stop a Tunnel"
        echo -e "  ${CYAN}9)${NC}  Tunnel Details & SA Status"
        echo -e "  ${MAGENTA}10)${NC} Rekey CHILD_SA (Rotate ESP SPI)"
        echo ""
        echo -e " ${BOLD}${WHITE}Bulk Operations${NC}"
        echo -e "  ${GREEN}11)${NC} Start All Tunnels"
        echo -e "  ${YELLOW}12)${NC} Restart All Tunnels"
        echo -e "  ${YELLOW}13)${NC} Stop All Tunnels"
        echo ""
        echo -e " ${BOLD}${WHITE}Logs & Danger${NC}"
        echo -e "  ${CYAN}14)${NC} View Logs"
        echo -e "  ${RED}15)${NC} Delete a Tunnel"
        echo ""
        echo -e " ${BOLD}${WHITE}Install, Tuning & Upgrade${NC}"
        echo -e "  ${MAGENTA}16)${NC} Install Prerequisites (strongSwan / nftables)"
        echo -e "  ${GREEN}17)${NC} Optimize Kernel & Network (BBR / fq / rp_filter=0)"
        echo -e "  ${YELLOW}18)${NC} Upgrade / Update Existing Tunnels (Apply Fixes)"
        echo ""
        echo -e "  ${DIM}0)${NC}  Exit"
        echo ""
        local choice=""
        read -p "  Select: " choice || exit 0

        case $choice in
            1)  do_dashboard ;;
            2)  do_health_check ;;
            3)  setup_iran ;;
            4)  setup_kharej ;;
            5)  list_tunnels ;;
            6)  do_start ;;
            7)  do_restart ;;
            8)  do_stop ;;
            9)  do_status ;;
            10) do_rekey ;;
            11) do_bulk_action "start" ;;
            12) do_bulk_action "restart" ;;
            13) do_bulk_action "stop" ;;
            14) do_logs ;;
            15) do_delete ;;
            16) install_prereqs ;;
            17) do_optimize_kernel ;;
            18) do_upgrade_tunnels ;;
            0)  echo -e "\n ${GREEN}Goodbye!${NC}\n"; exit 0 ;;
            *)  msg_err "Invalid option." ;;
        esac

        echo ""
        read -p "  Press Enter to continue..." || exit 0
    done
}

# ─── Non-Interactive CLI & JSON Helpers ───────────────────────────
esp_json_escape() {
    local s="$1"
    s="${s//\\/\\\\}"
    s="${s//\"/\\\"}"
    s="${s//$'\n'/\\n}"
    s="${s//$'\r'/}"
    printf '%s' "$s"
}

cli_esp_ensure_prereqs() {
    if ! check_strongswan_installed; then
        install_prereqs || return 1
    fi
    if ! systemctl is-active --quiet strongswan; then
        systemctl start strongswan &>/dev/null || true
    fi
    if ! modprobe xfrm_interface 2>/dev/null; then
        if grep -qw 'ipv6.disable=1' /proc/cmdline 2>/dev/null; then
            msg_err "Kernel boot parameter 'ipv6.disable=1' is active in /proc/cmdline (xfrm_interface requires IPv6 enabled in kernel)."
        else
            msg_err "Failed to load kernel module 'xfrm_interface'."
        fi
        return 1
    fi
    return 0
}

cli_esp_list_json() {
    local ids=() tid up_f swan_f tun_if role dir_val lreal rreal ltun rtun mtu dmode emode iport lport rport st link_up
    mapfile -t ids < <(get_all_tunnel_ids)
    printf '['
    local first=1
    for tid in "${ids[@]}"; do
        up_f="${SCRIPTS_DIR}/esp${tid}-up.sh"
        swan_f="${SWANCTL_DIR}/esp-tun-${tid}.conf"
        tun_if="esp${tid}"
        role=$(extract_up_var "ROLE" "$up_f")
        dir_val=$(extract_up_var "DIRECTION" "$up_f")
        if [ "$dir_val" != "direct" ] && [ "$dir_val" != "reverse" ] && [ -f "$swan_f" ]; then
            local _sa
            _sa=$(grep -E '^[[:space:]]*start_action[[:space:]]*=' "$swan_f" 2>/dev/null | head -1 | sed -E 's/^[^=]+=[[:space:]]*//' | tr -d '\r\n[:space:]')
            if { [ "$role" = "iran" ] && [ "$_sa" = "none" ]; } || { [ "$role" = "kharej" ] && [ "$_sa" = "start" ]; }; then
                dir_val="reverse"
            fi
        fi
        [ "$dir_val" = "reverse" ] || dir_val="direct"
        lreal=$(extract_up_var "LOCAL_REAL" "$up_f")
        rreal=$(extract_up_var "REMOTE_REAL" "$up_f")
        ltun=$(extract_up_var "LOCAL_TUN" "$up_f")
        rtun=$(extract_up_var "REMOTE_TUN" "$up_f")
        mtu=$(extract_up_var "TUN_MTU" "$up_f")
        dmode=$(extract_up_var "DSR_MODE" "$up_f")
        emode=$(extract_up_var "ENCAP_MODE" "$up_f")
        iport=$(extract_up_var "IKE_PORT" "$up_f")
        lport=$(extract_up_var "LOCAL_PORT" "$up_f")
        rport=$(extract_up_var "REMOTE_PORT" "$up_f")
        if [ -z "$emode" ] && [ -f "$swan_f" ]; then
            emode=$(grep -E '^[[:space:]]*encap[[:space:]]*=' "$swan_f" 2>/dev/null | head -1 | sed -E 's/^[^=]+=[[:space:]]*//' | tr -d '\r\n[:space:]')
        fi
        [ "$emode" = "yes" ] || emode="no"
        if [ -z "$iport" ] && [ -f "$swan_f" ]; then
            iport=$(resolve_swanctl_ike_port "$swan_f" "$emode")
        fi
        [[ "$iport" =~ ^[0-9]+$ ]] || iport="500"
        if [ -z "$lport" ] && [ -f "$swan_f" ]; then
            lport=$(grep -E '^[[:space:]]*local_port[[:space:]]*=' "$swan_f" 2>/dev/null | head -1 | sed -E 's/^[^=]+=[[:space:]]*//' | tr -d '\r\n[:space:]')
        fi
        if [ -z "$rport" ] && [ -f "$swan_f" ]; then
            rport=$(grep -E '^[[:space:]]*remote_port[[:space:]]*=' "$swan_f" 2>/dev/null | head -1 | sed -E 's/^[^=]+=[[:space:]]*//' | tr -d '\r\n[:space:]')
        fi
        local def_p="$iport"
        [ "$emode" = "yes" ] && def_p=$(calc_nat_t_port "$iport")
        [[ "$lport" =~ ^[0-9]+$ ]] || lport="$def_p"
        [[ "$rport" =~ ^[0-9]+$ ]] || rport="$def_p"
        [ -z "$rtun" ] && [ -n "$ltun" ] && rtun=$(derive_remote_tun_from_local "$ltun")
        st=$(systemctl is-active "esp-tunnel-${tid}.service" 2>/dev/null || echo "inactive")
        link_up="false"
        ip link show dev "$tun_if" 2>/dev/null | grep -q "UP" && link_up="true"
        [ $first -eq 0 ] && printf ','
        first=0
        printf '{"id":%s,"protocol":"esp_direct","ifname":"%s","role":"%s","direction":"%s","local_real":"%s","remote_real":"%s","local_tun":"%s","remote_tun":"%s","mtu":%s,"mode":"%s","encap":"%s","ike_port":%s,"local_port":%s,"remote_port":%s,"service":"esp-tunnel-%s.service","status":"%s","link_up":%s}' \
            "$tid" "$(esp_json_escape "$tun_if")" "$(esp_json_escape "$role")" "$(esp_json_escape "$dir_val")" \
            "$(esp_json_escape "$lreal")" "$(esp_json_escape "$rreal")" \
            "$(esp_json_escape "$ltun")" "$(esp_json_escape "$rtun")" \
            "${mtu:-1400}" "$(esp_json_escape "${dmode:-xforwarder}")" \
            "$(esp_json_escape "$emode")" "$iport" "$lport" "$rport" \
            "$tid" "$(esp_json_escape "$st")" "$link_up"
    done
    printf ']\n'
}

cli_esp_install() {
    local tid="$1" role="$2" dsr_mode="$3" local_real="$4" remote_real="$5"
    local custom_sub="$6" tun_mtu="$7" psk_val="$8" if_wan="$9"
    local client_port="${10:-1036}" backend_port="${11:-24443}" encap_mode="${12:-no}" ike_port="${13:-${DEFAULT_IKE_PORT}}"
    local local_port_arg="${14:-}" remote_port_arg="${15:-}" direction="${16:-direct}"
    [ -z "$direction" ] && direction="direct"
    if [ "$direction" != "direct" ] && [ "$direction" != "reverse" ]; then
        msg_err "Invalid --direction '${direction}'. Must be 'direct' or 'reverse'."
        return 1
    fi

    [[ "$tid" =~ ^[0-9]+$ ]] && [ "$tid" -ge 1 ] && [ "$tid" -le 254 ] || { msg_err "Invalid Tunnel ID: ${tid}"; return 1; }
    [ "$role" = "iran" ] || [ "$role" = "kharej" ] || { msg_err "Invalid role: ${role}"; return 1; }
    [ "$dsr_mode" = "xforwarder" ] || [ "$dsr_mode" = "standalone" ] || dsr_mode="xforwarder"
    [ -z "$encap_mode" ] && encap_mode="no"
    if [ "$encap_mode" != "yes" ] && [ "$encap_mode" != "no" ]; then
        msg_err "Invalid --encap '${encap_mode}'. Must be 'yes' or 'no'."
        return 1
    fi
    [ -z "$ike_port" ] && ike_port="${DEFAULT_IKE_PORT}"
    if [[ ! "$ike_port" =~ ^[0-9]+$ ]] || [ "$ike_port" -lt 1 ] || [ "$ike_port" -gt 65535 ]; then
        msg_err "Invalid --ike-port '${ike_port}'. Must be 1-65535."
        return 1
    fi
    if [ -n "$local_port_arg" ] && { [[ ! "$local_port_arg" =~ ^[0-9]+$ ]] || [ "$local_port_arg" -lt 1 ] || [ "$local_port_arg" -gt 65535 ]; }; then
        msg_err "Invalid --local-port '${local_port_arg}'. Must be 1-65535."
        return 1
    fi
    if [ -n "$remote_port_arg" ] && { [[ ! "$remote_port_arg" =~ ^[0-9]+$ ]] || [ "$remote_port_arg" -lt 1 ] || [ "$remote_port_arg" -gt 65535 ]; }; then
        msg_err "Invalid --remote-port '${remote_port_arg}'. Must be 1-65535."
        return 1
    fi

    cli_esp_ensure_prereqs || return 1

    if [ -z "$if_wan" ]; then
        if_wan=$(detect_default_iface)
        [ -z "$if_wan" ] && if_wan="eth0"
    fi
    if [ -z "$local_real" ]; then
        local_real=$(detect_iface_ip "$if_wan")
    fi
    validate_ipv4 "$local_real" || { msg_err "Invalid local_real IPv4: ${local_real}"; return 1; }
    validate_ipv4 "$remote_real" || { msg_err "Invalid remote_real IPv4: ${remote_real}"; return 1; }
    [ "$local_real" = "$remote_real" ] && { msg_err "local_real and remote_real cannot match."; return 1; }

    local tun_if="esp${tid}"
    if [ -z "$custom_sub" ]; then
        custom_sub=$(find_free_tunnel_subnet "10.87" "$tid")
    fi
    custom_sub=$(normalize_subnet_prefix "$custom_sub")
    validate_subnet_prefix "$custom_sub" || { msg_err "Invalid subnet prefix: ${custom_sub}"; return 1; }

    tun_mtu="${tun_mtu:-1400}"
    [[ "$tun_mtu" =~ ^[0-9]+$ ]] && [ "$tun_mtu" -ge 1200 ] && [ "$tun_mtu" -le 1440 ] || { msg_err "Invalid MTU: ${tun_mtu}"; return 1; }

    mkdir -p -m 700 "${ESP_CFG_DIR}"
    local psk_file="${ESP_CFG_DIR}/esp${tid}.psk"
    if [ -z "$psk_val" ]; then
        psk_val=$(openssl rand -hex 32)
    fi
    if [[ ! "$psk_val" =~ ^[0-9a-fA-F]{64}$ ]]; then
        msg_err "PSK must be exactly 64 hex characters."
        return 1
    fi
    umask 077
    printf '%s\n' "$psk_val" > "$psk_file"
    chmod 600 "$psk_file"

    local local_tun remote_tun outside_tun_ip role_label="Iran"
    if [ "$role" = "iran" ]; then
        local_tun="${custom_sub}.1/30"
        remote_tun="${custom_sub}.2"
        outside_tun_ip="${custom_sub}.2"
    else
        local_tun="${custom_sub}.2/30"
        remote_tun="${custom_sub}.1"
        outside_tun_ip="${custom_sub}.2"
        role_label="Kharej (Outside)"
    fi

    local if_id reqid route_table rule_prio route_mark
    if_id=$(printf '0x%x' $((0x4250 + tid)))
    reqid=$((4251000 + tid))
    route_table=$((42500 + tid))
    rule_prio=$((12500 + tid))
    route_mark=$(printf '0x%08x' $((0x42510000 + tid)))

    # Tear down prior instance cleanly if overwriting
    if [ -f "${SYSTEMD_DIR}/esp-tunnel-${tid}.service" ]; then
        systemctl stop "esp-watchdog-${tid}.timer" "esp-keepalive-${tid}" "esp-tunnel-${tid}" &>/dev/null || true
    fi

    resolve_esp_ports "$tid" "$role" "$encap_mode" "$ike_port" "$local_port_arg" "$remote_port_arg"
    ike_port="$RESOLVED_IKE_PORT"
    local nat_t_port_val="$RESOLVED_NAT_T_PORT"
    local local_port_val="$RESOLVED_LOCAL_PORT"
    local remote_port_val="$RESOLVED_REMOTE_PORT"
    local swan_local_port_val="$RESOLVED_SWAN_LOCAL_PORT"
    local swan_remote_port_val="$RESOLVED_SWAN_REMOTE_PORT"

    TUNNEL_ID="$tid"; ROLE="$role"; DIRECTION="$direction"; TUN_IF="$tun_if"; IF_WAN="$if_wan"
    LOCAL_REAL="$local_real"; REMOTE_REAL="$remote_real"
    LOCAL_TUN="$local_tun"; REMOTE_TUN="$remote_tun"; TUN_MTU="$tun_mtu"
    IF_ID="$if_id"; REQ_ID="$reqid"; DSR_MODE="$dsr_mode"; ENCAP_MODE="$encap_mode"
    IKE_PORT="$ike_port"; CHARON_NAT_T="$nat_t_port_val"; LOCAL_PORT="$local_port_val"; REMOTE_PORT="$remote_port_val"
    CLIENT_PORT="$client_port"; BACKEND_PORT="$backend_port"
    ROUTE_TABLE="$route_table"; RULE_PRIORITY="$rule_prio"; ROUTE_MARK="$route_mark"

    local up_script="${SCRIPTS_DIR}/${tun_if}-up.sh"
    local down_script="${SCRIPTS_DIR}/${tun_if}-down.sh"
    local wd_script="${SCRIPTS_DIR}/${tun_if}-watchdog.sh"

    persist_sysctl_tuning
    local force_ike_port=0
    [ -n "${CLI_UPGRADE_IKE_PORT:-}" ] && force_ike_port=1
    ensure_charon_no_routes "$ike_port" "$tid" "$force_ike_port" "$nat_t_port_val"
    generate_swanctl_conf "$tid" "$role" "$local_real" "$remote_real" "$outside_tun_ip" "$if_id" "$reqid" "$psk_val" "$encap_mode" "$ike_port" "$swan_local_port_val" "$swan_remote_port_val" "$direction"
    generate_esp_up "$up_script"
    generate_esp_down "$down_script"
    generate_watchdog "$wd_script"
    if ! create_systemd_units "$tid" "$up_script" "$down_script" "$wd_script" "$role_label" "$remote_tun"; then
        msg_err "ESP Tunnel ${tid} (${tun_if}) failed to start."
        return 1
    fi
    apply_live_nic_tuning "$if_wan"
    diagnose_esp_health "$tid" || true
    return 0
}

cli_esp_uninstall() {
    local id="$1"
    [[ "$id" =~ ^[0-9]+$ ]] || { msg_err "Invalid Tunnel ID: ${id}"; return 1; }
    systemctl disable "esp-watchdog-${id}.timer" "esp-watchdog-${id}.service" "esp-keepalive-${id}" "esp-tunnel-${id}" &>/dev/null || true
    systemctl stop "esp-watchdog-${id}.timer" &>/dev/null || true
    pkill -9 -f "esp${id}-watchdog\.sh([[:space:]]|$)" &>/dev/null || true
    pkill -9 -f "ping.*-I esp${id}([[:space:]]|$)" &>/dev/null || true
    if ! timeout 12 systemctl stop "esp-watchdog-${id}.service" "esp-keepalive-${id}" "esp-tunnel-${id}" &>/dev/null; then
        systemctl kill -s SIGKILL "esp-watchdog-${id}.service" "esp-keepalive-${id}" "esp-tunnel-${id}" &>/dev/null || true
    fi
    if [ -f "${SCRIPTS_DIR}/esp${id}-down.sh" ]; then
        bash "${SCRIPTS_DIR}/esp${id}-down.sh" &>/dev/null || true
    fi
    # Failsafe kernel/SA/nftables cleanup if down script was missing or partial
    if command -v swanctl &>/dev/null && systemctl is-active --quiet strongswan; then
        if swanctl --list-sas --ike "esp-tun-${id}" 2>/dev/null | grep -q .; then
            swanctl --terminate --ike "esp-tun-${id}" --timeout 3 &>/dev/null || true
        fi
        swanctl --unload-conn --name "esp-tun-${id}" &>/dev/null || true
    fi
    nft delete table ip "esp_dsr_${id}" &>/dev/null || true
    nft delete table ip "xfwd_esp_pmap_${id}" &>/dev/null || true
    ip link set dev "esp${id}" down &>/dev/null || true
    ip link del dev "esp${id}" &>/dev/null || true
    rm -f "${SYSTEMD_DIR}/esp-tunnel-${id}.service" \
          "${SYSTEMD_DIR}/esp-keepalive-${id}.service" \
          "${SYSTEMD_DIR}/esp-watchdog-${id}.service" \
          "${SYSTEMD_DIR}/esp-watchdog-${id}.timer" \
          "${SCRIPTS_DIR}/esp${id}-up.sh" \
          "${SCRIPTS_DIR}/esp${id}-down.sh" \
          "${SCRIPTS_DIR}/esp${id}-watchdog.sh" \
          "${SWANCTL_DIR}/esp-tun-${id}.conf" \
          "${ESP_CFG_DIR}/esp${id}.psk" \
          "${STATE_DIR}/esp${id}."*
    if [ -d "${SWANCTL_DIR}" ] && [ ! "$(ls -A "${SWANCTL_DIR}" 2>/dev/null)" ]; then
        rm -f "${STRONGSWAN_DIR}/xmanager-esp.conf" "${STRONGSWAN_DIR}/xmanager-esp-port.conf"
    fi
    swanctl --load-all &>/dev/null || true
    systemctl daemon-reload
    systemctl reset-failed &>/dev/null || true
    return 0
}

# ─── Entry Point ──────────────────────────────────────────────────
if [ "${1:-}" = "-v" ] || [ "${1:-}" = "--version" ]; then
    echo "ESP / XFRM Tunnel Manager v${VERSION}"
    exit 0
fi

check_root

if [ $# -gt 0 ]; then
    CLI_ACTION="" CLI_NONINTERACTIVE=0 CLI_JSON=0 CLI_ID="" CLI_ROLE="" CLI_MODE="xforwarder"
    CLI_LOCAL_IP="" CLI_REMOTE_IP="" CLI_SUBNET="" CLI_MTU="" CLI_PSK="" CLI_WAN=""
    CLI_CLIENT_PORT="1036" CLI_BACKEND_PORT="24443" CLI_ENCAP="no" CLI_UPGRADE_ENCAP=""
    CLI_IKE_PORT="${DEFAULT_IKE_PORT}" CLI_UPGRADE_IKE_PORT=""
    CLI_LOCAL_PORT="" CLI_UPGRADE_LOCAL_PORT="" CLI_REMOTE_PORT="" CLI_UPGRADE_REMOTE_PORT="" CLI_DIRECTION="direct"
    while [ $# -gt 0 ]; do
        case "$1" in
            --upgrade|upgrade) CLI_ACTION="upgrade"; shift ;;
            --non-interactive) CLI_NONINTERACTIVE=1; shift ;;
            --json) CLI_JSON=1; shift ;;
            --action) CLI_ACTION="${2:-}"; shift 2 ;;
            --id) CLI_ID="${2:-}"; shift 2 ;;
            --role) CLI_ROLE="${2:-}"; shift 2 ;;
            --mode) CLI_MODE="${2:-}"; shift 2 ;;
            --local-ip) CLI_LOCAL_IP="${2:-}"; shift 2 ;;
            --remote-ip) CLI_REMOTE_IP="${2:-}"; shift 2 ;;
            --subnet) CLI_SUBNET="${2:-}"; shift 2 ;;
            --mtu) CLI_MTU="${2:-}"; shift 2 ;;
            --psk) CLI_PSK="${2:-}"; shift 2 ;;
            --wan) CLI_WAN="${2:-}"; shift 2 ;;
            --client-port) CLI_CLIENT_PORT="${2:-}"; shift 2 ;;
            --backend-port) CLI_BACKEND_PORT="${2:-}"; shift 2 ;;
            --encap) CLI_ENCAP="${2:-}"; CLI_UPGRADE_ENCAP="${2:-}"; shift 2 ;;
            --ike-port) CLI_IKE_PORT="${2:-}"; CLI_UPGRADE_IKE_PORT="${2:-}"; shift 2 ;;
            --local-port) CLI_LOCAL_PORT="${2:-}"; CLI_UPGRADE_LOCAL_PORT="${2:-}"; shift 2 ;;
            --remote-port) CLI_REMOTE_PORT="${2:-}"; CLI_UPGRADE_REMOTE_PORT="${2:-}"; shift 2 ;;
            --direction) CLI_DIRECTION="${2:-direct}"; shift 2 ;;
            *) msg_err "Unknown argument: $1"; exit 2 ;;
        esac
    done
    case "$CLI_ACTION" in
        list)
            cli_esp_list_json
            exit 0 ;;
        install)
            cli_esp_install "$CLI_ID" "$CLI_ROLE" "$CLI_MODE" "$CLI_LOCAL_IP" "$CLI_REMOTE_IP" "$CLI_SUBNET" "$CLI_MTU" "$CLI_PSK" "$CLI_WAN" "$CLI_CLIENT_PORT" "$CLI_BACKEND_PORT" "$CLI_ENCAP" "$CLI_IKE_PORT" "$CLI_LOCAL_PORT" "$CLI_REMOTE_PORT" "$CLI_DIRECTION"
            rc=$?
            [ "$CLI_JSON" -eq 1 ] && [ $rc -eq 0 ] && cli_esp_list_json
            exit $rc ;;
        uninstall)
            cli_esp_uninstall "$CLI_ID"
            exit $? ;;
        start)
            [[ "$CLI_ID" =~ ^[0-9]+$ ]] || exit 1
            rm -f "${STATE_DIR}/esp${CLI_ID}.stopped"
            systemctl start "esp-tunnel-${CLI_ID}" "esp-keepalive-${CLI_ID}" "esp-watchdog-${CLI_ID}.timer"
            exit $? ;;
        stop)
            [[ "$CLI_ID" =~ ^[0-9]+$ ]] || exit 1
            mkdir -p -m 700 "${STATE_DIR}" && touch "${STATE_DIR}/esp${CLI_ID}.stopped"
            systemctl stop "esp-watchdog-${CLI_ID}.timer" "esp-keepalive-${CLI_ID}" "esp-tunnel-${CLI_ID}"
            exit $? ;;
        restart)
            [[ "$CLI_ID" =~ ^[0-9]+$ ]] || exit 1
            rm -f "${STATE_DIR}/esp${CLI_ID}.stopped"
            systemctl restart "esp-tunnel-${CLI_ID}" "esp-keepalive-${CLI_ID}" "esp-watchdog-${CLI_ID}.timer"
            exit $? ;;
        upgrade|optimize)
            do_upgrade_tunnels
            exit $? ;;
        diagnose)
            [[ "$CLI_ID" =~ ^[0-9]+$ ]] || { msg_err "Invalid --id '${CLI_ID}' for diagnose."; exit 1; }
            diagnose_esp_health "$CLI_ID"
            exit $? ;;
        *)
            msg_err "Unsupported --action '${CLI_ACTION}'"
            exit 2 ;;
    esac
fi

main_menu
