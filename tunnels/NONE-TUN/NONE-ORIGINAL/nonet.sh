#!/usr/bin/env bash
set -Eeuo pipefail

# ╔════════════════════════════════════════════════════════════════╗
# ║  NONE TUNNEL SETUP - Raw IPX + Spoof + Multi-Queue TUN        ║
# ║  Iran (Server) & Kharej (Client) Interactive Manager          ║
# ╚════════════════════════════════════════════════════════════════╝

SCRIPT_VERSION="2.0"

# ─── Colors ───────────────────────────────────────────────────────
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
MAGENTA='\033[0;35m'
WHITE='\033[1;37m'
DIM='\033[2m'
BOLD='\033[1m'
NC='\033[0m'

# ─── Paths ────────────────────────────────────────────────────────
SCRIPT_DIR=""
if [[ "${BASH_SOURCE[0]:-}" != /dev/fd/* ]] && [[ "${BASH_SOURCE[0]:-}" != /proc/*/fd/* ]] && [ -f "${BASH_SOURCE[0]:-}" ]; then
    SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null && pwd || true)"
fi
CORE_DIR="/usr/local/none-tunnel"
BINARY_PATH="/usr/local/bin/nonetunnel-linux-amd64"
SYSTEMD_DIR="/etc/systemd/system"
RAW_BIN_URL="https://raw.githubusercontent.com/PouryaDe/XForwarder/refs/heads/main/tunnels/NONE-TUN/NONE-ORIGINAL/nonetunnel-linux-amd64"

# ─── Helpers ──────────────────────────────────────────────────────

print_line() {
    echo -e "${CYAN}────────────────────────────────────────────────────${NC}"
}

print_double_line() {
    echo -e "${CYAN}════════════════════════════════════════════════════${NC}"
}

print_header() {
    clear 2>/dev/null || true
    echo ""
    echo -e "${CYAN}${BOLD}"
    echo " ╔════════════════════════════════════════════════╗"
    echo " ║       NONE TUNNEL SETUP - IPX / SPOOF v2.0     ║"
    echo " ╚════════════════════════════════════════════════╝"
    echo -e "${NC}"
    if [ -f "${BINARY_PATH}" ] && [ -x "${BINARY_PATH}" ]; then
        echo -e "  ${DIM}Binary Status:${NC} ${GREEN}●${NC} ${GREEN}Installed${NC} ${DIM}(${BINARY_PATH})${NC}"
    else
        echo -e "  ${DIM}Binary Status:${NC} ${RED}●${NC} ${YELLOW}Not Found${NC} ${DIM}(Use option 19 to install/download)${NC}"
    fi
    echo ""
}

msg_info() {
    echo -e " ${BLUE}[INFO]${NC} $1"
}

msg_ok() {
    echo -e " ${GREEN}[OK]${NC} $1"
}

msg_warn() {
    echo -e " ${YELLOW}[WARN]${NC} $1"
}

msg_err() {
    echo -e " ${RED}[ERR]${NC} $1"
}

check_root() {
    if [ "${EUID:-$(id -u)}" -ne 0 ]; then
        msg_err "This script must be run as root."
        exit 1
    fi
}

check_binary() {
    if [ ! -f "${BINARY_PATH}" ]; then
        return 1
    fi
    if [ ! -x "${BINARY_PATH}" ]; then
        chmod 755 "${BINARY_PATH}" 2>/dev/null || true
    fi
    return 0
}

generate_random_psk() {
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -base64 32 2>/dev/null | tr -d '\n'
    elif [ -r /dev/urandom ]; then
        head -c 32 /dev/urandom | base64 2>/dev/null | tr -d '\n'
    else
        printf 'nonet-%s-%s' "$(date +%s)" "$$"
    fi
}

# ─── Install / Download Binary ────────────────────────────────────

find_local_binary_candidate() {
    local cand=""
    for cand in \
        "${SCRIPT_DIR:+${SCRIPT_DIR}/nonetunnel-linux-amd64}" \
        "$(pwd)/nonetunnel-linux-amd64" \
        "/opt/xforwarder/tunnels/NONE-TUN/NONE-ORIGINAL/nonetunnel-linux-amd64" \
        "/opt/forward-manager/tunnels/NONE-TUN/NONE-ORIGINAL/nonetunnel-linux-amd64"; do
        [ -n "${cand}" ] && [ -s "${cand}" ] && { printf '%s' "${cand}"; return 0; }
    done
    return 1
}

is_elf_binary() {
    local path="$1"
    [ -s "$path" ] || return 1
    if command -v od >/dev/null 2>&1; then
        local magic
        magic="$(od -An -tx1 -N4 "$path" 2>/dev/null | tr -d ' \n')"
        [ "$magic" = "7f454c46" ]
        return $?
    fi
    return 0
}

install_binary() {
    echo ""
    echo -e " ${GREEN}${BOLD}>>> Install NONE Tunnel Original Binary (linux/amd64)${NC}"
    print_line

    local arch
    arch="$(uname -m 2>/dev/null || echo unknown)"
    if [ "$arch" != "x86_64" ] && [ "$arch" != "amd64" ]; then
        msg_err "The archived original binary only supports linux/amd64 (detected: ${arch})."
        return 1
    fi

    local local_cand=""
    local_cand="$(find_local_binary_candidate || true)"

    echo ""
    if [ -n "${local_cand}" ]; then
        echo -e "  ${WHITE}1)${NC} Copy from local repository  ${DIM}(${local_cand})${NC}"
        echo -e "  ${WHITE}2)${NC} Download from GitHub  ${DIM}(${RAW_BIN_URL})${NC}"
    else
        echo -e "  ${WHITE}1)${NC} Download from ${BLUE}GitHub Mirror${NC}  ${DIM}(tunnels/NONE-TUN/NONE-ORIGINAL/nonetunnel-linux-amd64)${NC}"
    fi
    echo -e "  ${DIM}0)${NC} Cancel"
    echo ""

    local dl_choice
    read -r -p "  Select: " dl_choice

    mkdir -p "$(dirname "${BINARY_PATH}")" "${CORE_DIR}/cert_files"

    if [ -n "${local_cand}" ] && [ "${dl_choice}" = "1" ]; then
        if ! is_elf_binary "${local_cand}"; then
            msg_err "Local file is not a valid ELF binary: ${local_cand}"
            return 1
        fi
        install -m 755 "${local_cand}" "${BINARY_PATH}.tmp.$$"
        mv -f "${BINARY_PATH}.tmp.$$" "${BINARY_PATH}"
        msg_ok "Binary installed from local folder: ${BINARY_PATH}"
        return 0
    fi

    if [ "${dl_choice}" = "1" ] || { [ -n "${local_cand}" ] && [ "${dl_choice}" = "2" ]; }; then
        if ! command -v curl >/dev/null 2>&1; then
            msg_err "curl is required to download ${RAW_BIN_URL}."
            return 1
        fi
        msg_info "Downloading: ${RAW_BIN_URL}"
        echo ""
        local tmp_bin="${BINARY_PATH}.tmp.$$"
        if curl -fL --connect-timeout 15 --max-time 180 --progress-bar -o "${tmp_bin}" "${RAW_BIN_URL}"; then
            local fsize
            fsize="$(stat -c%s "${tmp_bin}" 2>/dev/null || stat -f%z "${tmp_bin}" 2>/dev/null || echo 0)"
            if [ "${fsize:-0}" -gt 1000000 ] && is_elf_binary "${tmp_bin}"; then
                chmod 755 "${tmp_bin}"
                mv -f "${tmp_bin}" "${BINARY_PATH}"
                msg_ok "Binary installed: ${BINARY_PATH} (${fsize} bytes)"
                return 0
            fi
            msg_err "Downloaded file is invalid or too small (${fsize} bytes); verify repo push and retry."
            rm -f "${tmp_bin}" 2>/dev/null || true
        else
            rm -f "${tmp_bin}" 2>/dev/null || true
            msg_err "Download failed from ${RAW_BIN_URL} (ensure repo is pushed to main)."
        fi
        return 1
    fi

    if [ "${dl_choice}" = "0" ]; then
        return 0
    fi
    msg_err "Invalid option."
    return 1
}

# ─── Auto-Detect Network Interface & Public IP ────────────────────

detect_interface() {
    local iface=""
    iface="$(ip -4 route show default 2>/dev/null | awk '/default/ {for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1); exit}}')"
    if [ -z "$iface" ]; then
        iface="$(ip -o link show up 2>/dev/null | awk -F': ' '{print $2}' | grep -v '^lo$' | head -1)"
    fi
    echo "${iface:-eth0}"
}

detect_public_ip() {
    local ip="" iface
    iface="$(detect_interface)"
    if [ -n "$iface" ]; then
        ip="$(ip -4 addr show "$iface" 2>/dev/null | awk '/inet / {print $2}' | cut -d/ -f1 | head -1)"
    fi
    if [ -z "$ip" ]; then
        ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
    fi
    if [ -z "$ip" ]; then
        ip="$(ip -4 addr show 2>/dev/null | awk '/inet / {print $2}' | cut -d/ -f1 | grep -v '^127\.' | head -1)"
    fi
    echo "$ip"
}

is_valid_ipv4() {
    local ip="$1"
    local regex='^([0-9]{1,3}\.){3}[0-9]{1,3}$'
    [[ $ip =~ $regex ]] || return 1
    local o1 o2 o3 o4
    IFS='.' read -r o1 o2 o3 o4 <<< "$ip"
    [ "$o1" -le 255 ] && [ "$o2" -le 255 ] && [ "$o3" -le 255 ] && [ "$o4" -le 255 ]
}

# ─── Duplicate Tunnel ID Checker ──────────────────────────────────

toml_escape() {
    printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'
}

get_tunnel_conflict() {
    local tid="$1"
    local hp=$((52 + 10#$tid))
    local name_pat="\"(NONET|nonet)${tid}\""
    [ "$tid" = "1" ] && name_pat="\"(NONET|NONET1|nonet|nonet1)\""
    if [ -d "${CORE_DIR}" ]; then
        for cfg in "${CORE_DIR}"/*.toml; do
            [ -f "$cfg" ] || continue
            if grep -qE "10\.10\.${tid}\.[0-9]+/" "$cfg" 2>/dev/null; then
                basename "$cfg"
                return 0
            fi
            if grep -qE "name[[:space:]]*=[[:space:]]*${name_pat}" "$cfg" 2>/dev/null; then
                basename "$cfg"
                return 0
            fi
        done
    fi
    if [ -f "${SYSTEMD_DIR}/none-iran${hp}.service" ]; then
        echo "none-iran${hp}.service"
        return 0
    elif [ -f "${SYSTEMD_DIR}/none-kharej${hp}.service" ]; then
        echo "none-kharej${hp}.service"
        return 0
    fi
    return 0
}

# ─── Input Helpers ────────────────────────────────────────────────

read_input() {
    local prompt="$1"
    local default="$2"
    local var_name="$3"
    local input_val=""
    if [ -n "$default" ]; then
        read -r -p "  ${prompt} [${default}]: " input_val
        printf -v "$var_name" "%s" "${input_val:-$default}"
    else
        read -r -p "  ${prompt}: " input_val
        printf -v "$var_name" "%s" "${input_val}"
    fi
}

# ─── Review Box ───────────────────────────────────────────────────

show_review_box() {
    local mode="$1"
    echo ""
    print_double_line
    echo -e " ${WHITE}${BOLD}  REVIEW YOUR SETTINGS${NC}"
    print_double_line
    echo ""
    echo -e "  ${MAGENTA}Tunnel ID:${NC}       ${WHITE}${BOLD}${TUNNEL_ID}${NC}"
    echo -e "  ${MAGENTA}TUN Interface:${NC}   ${WHITE}${BOLD}${TUN_NAME}${NC}"
    echo -e "  ${MAGENTA}Health Port:${NC}     ${WHITE}${BOLD}${HEALTH_PORT}${NC}"
    echo ""
    print_line
    echo -e "  ${CYAN}TUN Network:${NC}"
    echo -e "    Local:           ${GREEN}${BOLD}${LOCAL_TUN_ADDR}${NC}"
    echo -e "    Remote:          ${BLUE}${BOLD}${REMOTE_TUN_ADDR}${NC}"
    echo -e "    MTU:             ${WHITE}${MTU}${NC}"
    echo ""
    print_line
    echo -e "  ${CYAN}IPX Network:${NC}"
    echo -e "    Listen IP:       ${GREEN}${BOLD}${LISTEN_IP}${NC}"
    echo -e "    Dest IP:         ${BLUE}${BOLD}${DST_IP}${NC}"
    echo -e "    Profile:         ${YELLOW}${BOLD}${PROFILE}${NC}"
    echo -e "    Interface:       ${WHITE}${BOLD}${INTERFACE}${NC}"
    echo -e "    Mode:            ${YELLOW}${BOLD}$([ "$mode" = "iran" ] && echo 'server' || echo 'client')${NC}"
    if [ -n "$SPOOF_SRC_IP" ] || [ -n "$SPOOF_DST_IP" ]; then
        echo ""
        print_line
        echo -e "  ${CYAN}Spoof:${NC}"
        [ -n "$SPOOF_SRC_IP" ] && echo -e "    Spoof Src IP:    ${MAGENTA}${BOLD}${SPOOF_SRC_IP}${NC}"
        [ -n "$SPOOF_DST_IP" ] && echo -e "    Spoof Dst IP:    ${MAGENTA}${BOLD}${SPOOF_DST_IP}${NC}"
    fi
    echo ""
    print_line
    echo -e "  ${CYAN}Security:${NC}"
    echo -e "    Encryption:      ${WHITE}${ENCRYPTION}${NC}"
    if [ "$ENCRYPTION" = "true" ]; then
        echo -e "    Algorithm:       ${WHITE}${ALGORITHM}${NC}"
        echo -e "    PSK:             ${YELLOW}${BOLD}${PSK}${NC}"
        echo -e "    KDF Iterations:  ${WHITE}${KDF_ITERATIONS}${NC}"
    fi
    if [ "$mode" = "kharej" ] && [ -n "${LICENSE_KEY}" ]; then
        echo -e "    License Key:     ${CYAN}${LICENSE_KEY}${NC}"
    fi
    echo ""
    print_line
    echo -e "  ${CYAN}Transport & Tuning:${NC}"
    echo -e "    Heartbeat:       ${WHITE}${HEARTBEAT_INTERVAL}s / ${HEARTBEAT_TIMEOUT}s${NC}"
    echo -e "    Tuning Profile:  ${YELLOW}${BOLD}${TUNING_PROFILE}${NC}"
    echo -e "    Workers:         ${WHITE}${WORKERS}${NC}"
    echo -e "    Channel Size:    ${WHITE}100_000${NC}"
    echo -e "    Batch Size:      ${WHITE}2048${NC}"
    echo ""
    print_double_line
    echo ""
}

# ─── Config & Systemd Generators ──────────────────────────────────

generate_iran_config() {
    local config_file="$1"
    {
        echo "# NONE Tunnel Config — Generated by nonet.sh v${SCRIPT_VERSION}"
        echo "# $(date '+%Y-%m-%d %H:%M:%S')"
        echo ""
        echo "[transport]"
        echo "type = \"tun\""
        echo "heartbeat_interval = ${HEARTBEAT_INTERVAL}"
        echo "heartbeat_timeout = ${HEARTBEAT_TIMEOUT}"
        echo ""
        echo "[tun]"
        echo "encapsulation = \"ipx\""
        echo "name = \"$(toml_escape "${TUN_NAME}")\""
        echo "local_addr = \"${LOCAL_TUN_ADDR}\""
        echo "remote_addr = \"${REMOTE_TUN_ADDR}\""
        echo "health_port = ${HEALTH_PORT}"
        echo "mtu = ${MTU}"
        echo ""
        echo "[ipx]"
        echo "mode = \"server\""
        echo "profile = \"${PROFILE}\""
        echo "listen_ip = \"${LISTEN_IP}\""
        echo "dst_ip = \"${DST_IP}\""
        [ -n "${SPOOF_SRC_IP}" ] && echo "spoof_src_ip = \"${SPOOF_SRC_IP}\""
        [ -n "${SPOOF_DST_IP}" ] && echo "spoof_dst_ip = \"${SPOOF_DST_IP}\""
        echo "interface = \"$(toml_escape "${INTERFACE}")\""
        echo ""
        echo "[security]"
        echo "enable_encryption = ${ENCRYPTION}"
        if [ "${ENCRYPTION}" = "true" ]; then
            echo "algorithm = \"${ALGORITHM}\""
            echo "psk = \"$(toml_escape "${PSK}")\""
            echo "kdf_iterations = ${KDF_ITERATIONS}"
        fi
        echo ""
        echo "[tuning]"
        echo "auto_tuning = true"
        echo "tuning_profile = \"${TUNING_PROFILE}\""
        echo "workers = ${WORKERS}"
        echo "channel_size = 100_000"
        echo "so_sndbuf = 0"
        echo "batch_size = 2048"
        echo ""
        echo "[logging]"
        echo "log_level = \"${LOG_LEVEL}\""
        echo ""
        echo "[ports]"
        echo "forwarder = \"nonet\""
        echo "mapping = ["
        echo "]"
    } > "${config_file}"
    chmod 600 "${config_file}"
}

generate_kharej_config() {
    local config_file="$1"
    {
        echo "# NONE Tunnel Config — Generated by nonet.sh v${SCRIPT_VERSION}"
        echo "# $(date '+%Y-%m-%d %H:%M:%S')"
        echo ""
        echo "[transport]"
        echo "type = \"tun\""
        echo "heartbeat_interval = ${HEARTBEAT_INTERVAL}"
        echo "heartbeat_timeout = ${HEARTBEAT_TIMEOUT}"
        echo ""
        echo "[tun]"
        echo "encapsulation = \"ipx\""
        echo "name = \"$(toml_escape "${TUN_NAME}")\""
        echo "local_addr = \"${LOCAL_TUN_ADDR}\""
        echo "remote_addr = \"${REMOTE_TUN_ADDR}\""
        echo "health_port = ${HEALTH_PORT}"
        echo "mtu = ${MTU}"
        echo ""
        echo "[ipx]"
        echo "mode = \"client\""
        echo "profile = \"${PROFILE}\""
        echo "listen_ip = \"${LISTEN_IP}\""
        echo "dst_ip = \"${DST_IP}\""
        [ -n "${SPOOF_SRC_IP}" ] && echo "spoof_src_ip = \"${SPOOF_SRC_IP}\""
        [ -n "${SPOOF_DST_IP}" ] && echo "spoof_dst_ip = \"${SPOOF_DST_IP}\""
        echo "interface = \"$(toml_escape "${INTERFACE}")\""
        echo ""
        echo "[security]"
        echo "enable_encryption = ${ENCRYPTION}"
        if [ "${ENCRYPTION}" = "true" ]; then
            echo "algorithm = \"${ALGORITHM}\""
            echo "psk = \"$(toml_escape "${PSK}")\""
            echo "kdf_iterations = ${KDF_ITERATIONS}"
        fi
        echo ""
        echo "[tuning]"
        echo "auto_tuning = true"
        echo "tuning_profile = \"${TUNING_PROFILE}\""
        echo "workers = ${WORKERS}"
        echo "channel_size = 100_000"
        echo "so_sndbuf = 0"
        echo "batch_size = 2048"
        echo ""
        echo "[logging]"
        echo "log_level = \"${LOG_LEVEL}\""
        if [ -n "${LICENSE_KEY}" ]; then
            echo ""
            echo "[license]"
            echo "key = \"$(toml_escape "${LICENSE_KEY}")\""
        fi
    } > "${config_file}"
    chmod 600 "${config_file}"
}

create_systemd_service() {
    local service_name="$1"
    local config_file="$2"
    local description="$3"
    local is_kharej="${4:-0}"
    local service_path="${SYSTEMD_DIR}/${service_name}.service"
    local extra_restart=""
    if [ "${is_kharej}" = "1" ]; then
        extra_restart=$'RestartPreventExitStatus=10\n'
    fi

    cat > "${service_path}" <<EOF
[Unit]
Description=${description}
After=network.target

[Service]
Type=simple
User=root
ExecStart=${BINARY_PATH} -c ${config_file}
Restart=on-failure
RestartSec=3
${extra_restart}LimitNOFILE=1048576
TasksMax=infinity
LimitMEMLOCK=infinity
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

    systemctl daemon-reload
    systemctl enable "${service_name}" >/dev/null 2>&1 || true
    if ! systemctl restart "${service_name}"; then
        msg_warn "Service ${service_name} reported a startup failure (check: journalctl -u ${service_name} -n 30)."
    fi
}

ensure_setup_prerequisites() {
    if [ ! -f "${BINARY_PATH}" ]; then
        msg_warn "NONE Tunnel binary not found at ${BINARY_PATH}."
        local dl_confirm
        read -r -p "  Would you like to install/download it now? (Y/n): " dl_confirm
        if [[ ! "$dl_confirm" =~ ^[Nn]$ ]]; then
            install_binary || true
            if [ ! -f "${BINARY_PATH}" ]; then
                msg_err "Binary is required to continue setup."
                return 1
            fi
        else
            msg_err "Cannot proceed without binary."
            return 1
        fi
    fi

    if [ ! -e /dev/net/tun ]; then
        modprobe tun >/dev/null 2>&1 || true
    fi

    if [ "$(cat /proc/sys/net/ipv4/ip_forward 2>/dev/null)" != "1" ]; then
        sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true
        if [ -f /etc/sysctl.conf ] && ! grep -q '^net.ipv4.ip_forward=1' /etc/sysctl.conf 2>/dev/null; then
            echo 'net.ipv4.ip_forward=1' >> /etc/sysctl.conf 2>/dev/null || true
        fi
        msg_ok "Kernel IP forwarding enabled."
    fi
    return 0
}

prompt_identity_and_network() {
    local mode="$1" # iran or kharej
    INTERFACE="$(detect_interface)"
    local AUTO_IP
    AUTO_IP="$(detect_public_ip)"

    echo -e "\n ${MAGENTA}${BOLD}[1/5] Tunnel Identity${NC}"
    while true; do
        read_input "Tunnel ID (e.g. 1, 2, 10)" "1" TUNNEL_ID
        [[ "$TUNNEL_ID" =~ ^(q|quit|cancel)$ ]] && { msg_warn "Setup cancelled."; return 1; }
        if ! [[ "$TUNNEL_ID" =~ ^[0-9]+$ ]] || [ "$TUNNEL_ID" -lt 1 ] || [ "$TUNNEL_ID" -gt 254 ]; then
            msg_err "Tunnel ID must be a number between 1 and 254."
            continue
        fi
        local conflict
        conflict="$(get_tunnel_conflict "$TUNNEL_ID")"
        if [ -n "$conflict" ]; then
            msg_err "Tunnel ID '${TUNNEL_ID}' conflicts with '${conflict}'."
            continue
        fi
        break
    done

    local def_name="NONET"
    [ "$TUNNEL_ID" != "1" ] && def_name="NONET${TUNNEL_ID}"
    read_input "TUN interface name" "${def_name}" TUN_NAME

    local def_hp=$((52 + 10#$TUNNEL_ID))
    while true; do
        read_input "Health port" "${def_hp}" HEALTH_PORT
        [[ "$HEALTH_PORT" =~ ^(q|quit|cancel)$ ]] && { msg_warn "Setup cancelled."; return 1; }
        if ! [[ "$HEALTH_PORT" =~ ^[0-9]+$ ]] || [ "$HEALTH_PORT" -lt 1 ] || [ "$HEALTH_PORT" -gt 65535 ]; then
            msg_err "Health port must be between 1 and 65535."
        elif [ -f "${CORE_DIR}/iran${HEALTH_PORT}.toml" ] || [ -f "${CORE_DIR}/kharej${HEALTH_PORT}.toml" ]; then
            msg_err "Health port ${HEALTH_PORT} already exists in ${CORE_DIR}/."
        else
            break
        fi
    done
    while true; do
        read_input "MTU" "1320" MTU
        [[ "$MTU" =~ ^(q|quit|cancel)$ ]] && { msg_warn "Setup cancelled."; return 1; }
        if [[ "$MTU" =~ ^[0-9]+$ ]] && [ "$MTU" -ge 576 ] && [ "$MTU" -le 1500 ]; then
            break
        fi
        msg_err "MTU must be between 576 and 1500."
    done

    if [ "$mode" = "iran" ]; then
        LOCAL_TUN_ADDR="10.10.${TUNNEL_ID}.1/24"
        REMOTE_TUN_ADDR="10.10.${TUNNEL_ID}.2/24"
    else
        LOCAL_TUN_ADDR="10.10.${TUNNEL_ID}.2/24"
        REMOTE_TUN_ADDR="10.10.${TUNNEL_ID}.1/24"
    fi

    echo -e "\n ${MAGENTA}${BOLD}[2/5] IPX Network${NC}"
    msg_info "Interface auto-detected: ${BOLD}${INTERFACE}${NC}"
    read_input "WAN Interface" "${INTERFACE}" INTERFACE
    [ -n "$AUTO_IP" ] && msg_info "Public IP auto-detected: ${BOLD}${AUTO_IP}${NC}"
    while true; do
        read_input "Listen IP (this server's public IP)" "${AUTO_IP}" LISTEN_IP
        [[ "$LISTEN_IP" =~ ^(q|quit|cancel)$ ]] && { msg_warn "Setup cancelled."; return 1; }
        is_valid_ipv4 "$LISTEN_IP" && break
        msg_err "Invalid IPv4 address '${LISTEN_IP}'."
    done
    local peer_label="Kharej"
    [ "$mode" = "kharej" ] && peer_label="Iran"
    while true; do
        read_input "Destination IP (${peer_label} public IP)" "" DST_IP
        [[ "$DST_IP" =~ ^(q|quit|cancel)$ ]] && { msg_warn "Setup cancelled."; return 1; }
        is_valid_ipv4 "$DST_IP" && break
        msg_err "Invalid IPv4 address '${DST_IP}'."
    done
    return 0
}

prompt_profile_security_tuning() {
    local mode="$1"
    echo -e "\n ${MAGENTA}${BOLD}[3/5] IPX Profile & Spoof${NC}"
    echo -e "  ${WHITE}1)${NC} tcp  ${DIM}(default)${NC}"
    echo -e "  ${WHITE}2)${NC} udp"
    echo -e "  ${WHITE}3)${NC} icmp"
    echo -e "  ${WHITE}4)${NC} bip"
    echo -e "  ${WHITE}5)${NC} ipip"
    echo -e "  ${WHITE}6)${NC} gre"
    local pchoice
    read_input "Select profile (1-6)" "1" pchoice
    case "$pchoice" in
        2) PROFILE="udp" ;;
        3) PROFILE="icmp" ;;
        4) PROFILE="bip" ;;
        5) PROFILE="ipip" ;;
        6) PROFILE="gre" ;;
        *) PROFILE="tcp" ;;
    esac

    SPOOF_SRC_IP=""
    SPOOF_DST_IP=""
    if [ "$PROFILE" = "tcp" ] || [ "$PROFILE" = "udp" ] || [ "$PROFILE" = "icmp" ]; then
        [ "$mode" = "kharej" ] && msg_info "Note: In Kharej, spoof src/dst are SWAPPED vs Iran side."
        while true; do
            read_input "Spoof Source IP (optional, Enter to skip)" "" SPOOF_SRC_IP
            [ -z "$SPOOF_SRC_IP" ] || is_valid_ipv4 "$SPOOF_SRC_IP" && break
            msg_err "Invalid IPv4 '${SPOOF_SRC_IP}'."
        done
        while true; do
            read_input "Spoof Destination IP (optional, Enter to skip)" "" SPOOF_DST_IP
            [ -z "$SPOOF_DST_IP" ] || is_valid_ipv4 "$SPOOF_DST_IP" && break
            msg_err "Invalid IPv4 '${SPOOF_DST_IP}'."
        done
    fi

    echo -e "\n ${MAGENTA}${BOLD}[4/5] Security${NC}"
    LICENSE_KEY=""
    read_input "Enable encryption (true/false)" "false" ENCRYPTION
    if [[ "$ENCRYPTION" =~ ^([Tt]|true|TRUE|1|[Yy]|yes|YES)$ ]]; then
        ENCRYPTION="true"
        while true; do
            read_input "Algorithm (aes-256-gcm/aes-128-gcm/chacha20-poly1305)" "aes-256-gcm" ALGORITHM
            [[ "$ALGORITHM" =~ ^(aes-256-gcm|aes-128-gcm|chacha20-poly1305)$ ]] && break
            msg_err "Invalid algorithm '${ALGORITHM}'."
        done
        local gen_psk=""
        [ "$mode" = "iran" ] && gen_psk="$(generate_random_psk)"
        read_input "PSK" "${gen_psk}" PSK
        while true; do
            read_input "KDF iterations" "100000" KDF_ITERATIONS
            [[ "$KDF_ITERATIONS" =~ ^[0-9]+$ ]] && [ "$KDF_ITERATIONS" -ge 1000 ] && break
            msg_err "KDF iterations must be an integer >= 1000."
        done
    else
        ENCRYPTION="false"
        ALGORITHM="aes-256-gcm"
        PSK=""
        KDF_ITERATIONS="100000"
    fi
    if [ "$mode" = "kharej" ]; then
        read_input "License Key (optional if required by original binary)" "" LICENSE_KEY
    fi

    echo -e "\n ${MAGENTA}${BOLD}[5/5] Transport & Tuning${NC}"
    HEARTBEAT_INTERVAL="10"
    HEARTBEAT_TIMEOUT="25"
    read_input "Workers (0 = auto CPU cores)" "0" WORKERS
    ! [[ "$WORKERS" =~ ^[0-9]+$ ]] && WORKERS="0"

    echo -e "  Tuning Profile:"
    echo -e "    ${WHITE}1)${NC} balanced"
    echo -e "    ${WHITE}2)${NC} fast  ${DIM}(default)${NC}"
    local tchoice
    read_input "Select tuning profile (1 or 2)" "2" tchoice
    [ "$tchoice" = "1" ] && TUNING_PROFILE="balanced" || TUNING_PROFILE="fast"
    LOG_LEVEL="info"
}

setup_server() {
    local mode="$1" # iran or kharej
    print_header
    if [ "$mode" = "iran" ]; then
        echo -e " ${GREEN}${BOLD}>>> Setup Iran Server (NONE IPX Server)${NC}"
    else
        echo -e " ${GREEN}${BOLD}>>> Setup Kharej Client (NONE IPX Client)${NC}"
    fi
    echo ""
    print_line
    ensure_setup_prerequisites || return

    prompt_identity_and_network "$mode" || return
    prompt_profile_security_tuning "$mode"
    show_review_box "$mode"

    local confirm
    read -r -p "  Proceed with setup? (Y/n): " confirm
    [[ "$confirm" =~ ^[Nn]$ ]] && { msg_warn "Setup cancelled."; return; }

    mkdir -p "${CORE_DIR}/cert_files"
    local config_file="${CORE_DIR}/${mode}${HEALTH_PORT}.toml"
    local service_name="none-${mode}${HEALTH_PORT}"
    local desc="NONE Tunnel $([ "$mode" = "iran" ] && echo "Iran" || echo "Kharej") Port ${HEALTH_PORT}"

    if [ "$mode" = "iran" ]; then
        generate_iran_config "${config_file}"
        create_systemd_service "${service_name}" "${config_file}" "${desc}" "0"
    else
        generate_kharej_config "${config_file}"
        create_systemd_service "${service_name}" "${config_file}" "${desc}" "1"
    fi

    msg_ok "Config saved: ${config_file}"
    msg_ok "Service started: ${service_name}.service"
    echo ""
    systemctl status "${service_name}" --no-pager -l 2>/dev/null | head -n 6 || true
}

fast_setup_server() {
    local mode="$1"
    print_header
    echo -e " ${GREEN}${BOLD}>>> Fast Setup $([ "$mode" = "iran" ] && echo "Iran Server" || echo "Kharej Client")${NC}"
    echo ""
    print_line
    ensure_setup_prerequisites || return

    INTERFACE="$(detect_interface)"
    local AUTO_IP
    AUTO_IP="$(detect_public_ip)"
    echo -e "\n ${CYAN}${BOLD}[Fast Setup] Only core inputs required:${NC}\n"

    while true; do
        read_input "Tunnel ID (e.g. 1, 2, 10)" "1" TUNNEL_ID
        [[ "$TUNNEL_ID" =~ ^(q|quit|cancel)$ ]] && { msg_warn "Setup cancelled."; return; }
        ! [[ "$TUNNEL_ID" =~ ^[0-9]+$ ]] || [ "$TUNNEL_ID" -lt 1 ] || [ "$TUNNEL_ID" -gt 254 ] && {
            msg_err "Tunnel ID must be 1..254."; continue
        }
        local conflict
        conflict="$(get_tunnel_conflict "$TUNNEL_ID")"
        [ -n "$conflict" ] && { msg_err "Conflict with '${conflict}'."; continue; }
        break
    done

    TUN_NAME="NONET"
    [ "$TUNNEL_ID" != "1" ] && TUN_NAME="NONET${TUNNEL_ID}"
    HEALTH_PORT=$((52 + 10#$TUNNEL_ID))
    if [ -f "${CORE_DIR}/iran${HEALTH_PORT}.toml" ] || [ -f "${CORE_DIR}/kharej${HEALTH_PORT}.toml" ]; then
        msg_err "Config for health port ${HEALTH_PORT} already exists in ${CORE_DIR}/."
        return
    fi
    MTU="1320"
    if [ "$mode" = "iran" ]; then
        LOCAL_TUN_ADDR="10.10.${TUNNEL_ID}.1/24"
        REMOTE_TUN_ADDR="10.10.${TUNNEL_ID}.2/24"
    else
        LOCAL_TUN_ADDR="10.10.${TUNNEL_ID}.2/24"
        REMOTE_TUN_ADDR="10.10.${TUNNEL_ID}.1/24"
    fi

    [ -n "$AUTO_IP" ] && msg_info "Public IP auto-detected: ${BOLD}${AUTO_IP}${NC}"
    while true; do
        read_input "Listen IP (this server's public IP)" "${AUTO_IP}" LISTEN_IP
        is_valid_ipv4 "$LISTEN_IP" && break
        msg_err "Invalid IPv4 '${LISTEN_IP}'."
    done
    while true; do
        read_input "Destination IP (Peer public IP)" "" DST_IP
        is_valid_ipv4 "$DST_IP" && break
        msg_err "Invalid IPv4 '${DST_IP}'."
    done

    LICENSE_KEY=""
    if [ "$mode" = "kharej" ]; then
        read_input "License Key (optional)" "" LICENSE_KEY
    fi

    PROFILE="tcp"
    SPOOF_SRC_IP=""
    SPOOF_DST_IP=""
    ENCRYPTION="false"
    ALGORITHM="aes-256-gcm"
    PSK=""
    KDF_ITERATIONS="100000"
    HEARTBEAT_INTERVAL="10"
    HEARTBEAT_TIMEOUT="25"
    WORKERS="0"
    TUNING_PROFILE="fast"
    LOG_LEVEL="info"

    show_review_box "$mode"
    local confirm
    read -r -p "  Proceed with setup? (Y/n): " confirm
    [[ "$confirm" =~ ^[Nn]$ ]] && { msg_warn "Setup cancelled."; return; }

    mkdir -p "${CORE_DIR}/cert_files"
    local config_file="${CORE_DIR}/${mode}${HEALTH_PORT}.toml"
    local service_name="none-${mode}${HEALTH_PORT}"
    local desc="NONE Tunnel $([ "$mode" = "iran" ] && echo "Iran" || echo "Kharej") Port ${HEALTH_PORT}"

    if [ "$mode" = "iran" ]; then
        generate_iran_config "${config_file}"
        create_systemd_service "${service_name}" "${config_file}" "${desc}" "0"
    else
        generate_kharej_config "${config_file}"
        create_systemd_service "${service_name}" "${config_file}" "${desc}" "1"
    fi

    msg_ok "Config saved: ${config_file}"
    msg_ok "Service started: ${service_name}.service"
}

# ─── Management Helpers ───────────────────────────────────────────

list_tunnels() {
    echo ""
    echo -e " ${CYAN}${BOLD}NONE Tunnels:${NC}"
    print_line

    local found=0 i=1
    TUNNEL_LIST=()
    local all_svcs=()

    for sfile in "${SYSTEMD_DIR}"/none-*.service; do
        [ -f "$sfile" ] || continue
        local bname
        bname="$(basename "$sfile" .service)"
        [ "$bname" = "none-watchdog" ] && continue
        [[ "$bname" == none-tun-* ]] && continue
        all_svcs+=("$bname")
    done

    while IFS= read -r svc; do
        [ -z "$svc" ] && continue
        local bname="${svc%.service}"
        [ "$bname" = "none-watchdog" ] && continue
        [[ "$bname" == none-tun-* ]] && continue
        all_svcs+=("$bname")
    done < <(systemctl list-units --type=service --all --no-legend --plain 2>/dev/null | awk '$1 ~ /^none-/ {print $1}')

    local unique_svcs
    unique_svcs="$(printf "%s\n" "${all_svcs[@]}" 2>/dev/null | sort -u || true)"

    while IFS= read -r name; do
        [ -z "$name" ] && continue
        found=1
        local status
        status="$(systemctl is-active "${name}" 2>/dev/null || echo "inactive")"
        TUNNEL_LIST+=("${name}")
        if [ "$status" = "active" ]; then
            echo -e "  ${GREEN}●${NC} ${BOLD}${i})${NC} ${name}  ${GREEN}[active]${NC}"
        else
            echo -e "  ${RED}●${NC} ${BOLD}${i})${NC} ${name}  ${RED}[${status}]${NC}"
        fi
        i=$((i + 1))
    done <<< "$unique_svcs"

    if [ $found -eq 0 ]; then
        msg_warn "No NONE tunnels found."
        return 1
    fi
    echo ""
    return 0
}

pick_tunnel() {
    list_tunnels || return 1
    local pick
    read -r -p "  Enter number or service name: " pick
    if [[ "$pick" =~ ^[0-9]+$ ]] && [ "$pick" -ge 1 ] && [ "$pick" -le "${#TUNNEL_LIST[@]}" ]; then
        SELECTED_TUNNEL="${TUNNEL_LIST[$((pick-1))]}"
    else
        SELECTED_TUNNEL="${pick%.service}"
    fi
    if [ -z "${SELECTED_TUNNEL}" ]; then
        msg_err "Invalid selection."
        return 1
    fi
    if [ ! -f "${SYSTEMD_DIR}/${SELECTED_TUNNEL}.service" ] && ! systemctl status "${SELECTED_TUNNEL}.service" >/dev/null 2>&1; then
        msg_err "Service '${SELECTED_TUNNEL}' not found."
        return 1
    fi
    return 0
}

resolve_config_for_service() {
    local svc="$1"
    local unit_path="${SYSTEMD_DIR}/${svc}.service"
    local cfg=""
    if [ -f "${unit_path}" ]; then
        cfg="$(sed -n 's/^ExecStart=.*-c[[:space:]]\+\([^[:space:]]\+\).*/\1/p' "${unit_path}" | head -n1 | tr -d '"'"'"'\r')"
    fi
    if [ -z "${cfg}" ]; then
        cfg="${CORE_DIR}/${svc#none-}.toml"
    fi
    printf '%s' "${cfg}"
}

do_restart() { pick_tunnel || return; if systemctl restart "${SELECTED_TUNNEL}"; then msg_ok "${SELECTED_TUNNEL} restarted."; else msg_err "Failed to restart ${SELECTED_TUNNEL}."; fi; }
do_stop()    { pick_tunnel || return; if systemctl stop "${SELECTED_TUNNEL}"; then msg_ok "${SELECTED_TUNNEL} stopped."; else msg_err "Failed to stop ${SELECTED_TUNNEL}."; fi; }
do_start()   { pick_tunnel || return; if systemctl start "${SELECTED_TUNNEL}"; then systemctl enable "${SELECTED_TUNNEL}" >/dev/null 2>&1 || true; msg_ok "${SELECTED_TUNNEL} started & enabled."; else msg_err "Failed to start ${SELECTED_TUNNEL}."; fi; }
do_disable() { pick_tunnel || return; systemctl stop "${SELECTED_TUNNEL}" 2>/dev/null || true; systemctl disable "${SELECTED_TUNNEL}" 2>/dev/null || true; msg_ok "${SELECTED_TUNNEL} stopped & disabled."; }
do_logs()      { pick_tunnel || return; echo ""; journalctl -u "${SELECTED_TUNNEL}" -n 50 --no-pager || true; }
do_live_logs() { pick_tunnel || return; msg_info "Live logs for ${SELECTED_TUNNEL} (Ctrl+C to exit):"; journalctl -u "${SELECTED_TUNNEL}" -f || true; }

do_view_config() {
    pick_tunnel || return
    local cfg
    cfg="$(resolve_config_for_service "${SELECTED_TUNNEL}")"
    if [ -f "$cfg" ]; then
        echo ""; print_line; cat "$cfg"; print_line
    else
        msg_err "Config file not found at ${cfg}."
    fi
}

do_edit_config() {
    pick_tunnel || return
    local cfg ed="nano"
    cfg="$(resolve_config_for_service "${SELECTED_TUNNEL}")"
    command -v nano >/dev/null 2>&1 || ed="${EDITOR:-vi}"
    if [ -f "$cfg" ]; then
        "$ed" "$cfg"
        msg_ok "Configuration updated. Restart ${SELECTED_TUNNEL} to apply changes."
    else
        msg_err "Config file not found at ${cfg}."
    fi
}

do_delete() {
    pick_tunnel || return
    echo ""
    echo -e " ${RED}${BOLD}This will permanently delete ${SELECTED_TUNNEL} and its config.${NC}"
    echo -e "  ${WHITE}1)${NC} Yes, delete"
    echo -e "  ${WHITE}2)${NC} Cancel"
    local confirm
    read -r -p "  Confirm (1 or 2): " confirm
    if [ "$confirm" = "1" ]; then
        local cfg
        cfg="$(resolve_config_for_service "${SELECTED_TUNNEL}")"
        systemctl stop "${SELECTED_TUNNEL}" 2>/dev/null || true
        systemctl disable "${SELECTED_TUNNEL}" 2>/dev/null || true
        rm -f "${SYSTEMD_DIR}/${SELECTED_TUNNEL}.service"
        if [ -f "$cfg" ]; then
            rm -f "$cfg"
            msg_ok "${SELECTED_TUNNEL} and ${cfg} deleted."
        else
            msg_ok "${SELECTED_TUNNEL} deleted."
        fi
        systemctl daemon-reload
    else
        msg_warn "Cancelled."
    fi
}

# ─── Watchdog (Kharej Only) ────────────────────────────────────────

WATCHDOG_SCRIPT="/usr/local/bin/none-watchdog.sh"
WATCHDOG_SERVICE="none-watchdog"
WATCHDOG_SERVICE_FILE="${SYSTEMD_DIR}/${WATCHDOG_SERVICE}.service"
WATCHDOG_LOG="/var/log/none-watchdog.log"

build_watchdog_targets() {
    local targets=()
    for toml_file in "${CORE_DIR}"/kharej*.toml; do
        [ -f "$toml_file" ] || continue
        local filename svc_name="" matched_unit="" remote_addr="" in_tun=0
        filename="$(basename "$toml_file")"
        matched_unit="$(grep -lF -- "${toml_file}" "${SYSTEMD_DIR}"/none-*.service 2>/dev/null | head -n1 || true)"
        if [ -n "${matched_unit}" ]; then
            svc_name="$(basename "${matched_unit}" .service)"
        else
            svc_name="none-${filename%.toml}"
        fi
        while IFS= read -r line; do
            line="$(printf '%s' "$line" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
            [[ -z "$line" || "$line" == \#* ]] && continue
            if [[ "$line" == "[tun]" ]]; then in_tun=1; continue;
            elif [[ "$line" == \[* ]]; then in_tun=0; continue; fi
            if [ $in_tun -eq 1 ] && [[ "$line" == remote_addr* ]]; then
                remote_addr="$(printf '%s' "$line" | cut -d'=' -f2 | tr -d ' "'"'"' ' | cut -d'/' -f1)"
            fi
        done < "$toml_file"
        [ -n "$remote_addr" ] && targets+=("${remote_addr}|${svc_name}")
    done
    echo "${targets[@]}"
}

deploy_watchdog() {
    echo ""
    echo -e " ${GREEN}${BOLD}>>> Deploy Watchdog (Kharej Only)${NC}"
    print_line
    local raw_targets
    raw_targets="$(build_watchdog_targets)"
    if [ -z "$raw_targets" ]; then
        msg_err "No kharej tunnel configs found in ${CORE_DIR}/"
        msg_warn "Watchdog only runs on Kharej (client) side."
        return
    fi

    local targets_formatted=""
    for t in $raw_targets; do
        targets_formatted="${targets_formatted} \"${t}\""
        msg_info "Target: ${BOLD}${t#*|}${NC} -> ping ${CYAN}${t%%|*}${NC}"
    done

    cat > "${WATCHDOG_SCRIPT}" <<EOF
#!/usr/bin/env bash
TARGETS=(${targets_formatted})
LOG_FILE="${WATCHDOG_LOG}"
mkdir -p "\$(dirname "\$LOG_FILE")"
echo "[\$(date)] NONE Watchdog started with \${#TARGETS[@]} target(s)." >> "\$LOG_FILE"
while true; do
  for item in "\${TARGETS[@]}"; do
    IP="\${item%%|*}"
    SVC="\${item#*|}"
    LOSS_COUNT=0
    for i in 1 2 3 4 5 6; do
      ping -c 1 -W 2 "\$IP" >/dev/null 2>&1 || LOSS_COUNT=\$((LOSS_COUNT + 1))
    done
    if [ "\$LOSS_COUNT" -ge 3 ]; then
      echo "[\$(date)] FAIL: \$IP had \$LOSS_COUNT/6 loss. Restarting \$SVC..." >> "\$LOG_FILE"
      systemctl restart "\$SVC"
      sleep 5
    fi
  done
  sleep 60
done
EOF
    chmod 755 "${WATCHDOG_SCRIPT}"

    cat > "${WATCHDOG_SERVICE_FILE}" <<EOF
[Unit]
Description=NONE Tunnel Connectivity Watchdog
After=network.target

[Service]
Type=simple
ExecStart=${WATCHDOG_SCRIPT}
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable --now "${WATCHDOG_SERVICE}" >/dev/null 2>&1
    msg_ok "Watchdog deployed and started."
}

remove_watchdog() {
    echo ""
    if [ ! -f "${WATCHDOG_SERVICE_FILE}" ]; then
        msg_warn "Watchdog is not installed."
        return
    fi
    local confirm
    read -r -p "  Remove Watchdog? (1=Yes, 2=Cancel): " confirm
    if [ "$confirm" = "1" ]; then
        systemctl stop "${WATCHDOG_SERVICE}" 2>/dev/null || true
        systemctl disable "${WATCHDOG_SERVICE}" 2>/dev/null || true
        rm -f "${WATCHDOG_SERVICE_FILE}" "${WATCHDOG_SCRIPT}"
        systemctl daemon-reload
        msg_ok "Watchdog removed."
    fi
}

watchdog_status() {
    echo ""
    if [ ! -f "${WATCHDOG_SERVICE_FILE}" ]; then
        msg_warn "Watchdog is not installed."
        return
    fi
    systemctl status "${WATCHDOG_SERVICE}" --no-pager -l 2>/dev/null | head -n 10 || true
    echo ""
    if [ -f "${WATCHDOG_LOG}" ]; then
        tail -n 20 "${WATCHDOG_LOG}"
    else
        msg_info "No watchdog log file yet."
    fi
}

scan_and_sync_configs() {
    echo ""
    echo -e " ${GREEN}${BOLD}>>> Scan & Sync Services for TOML Configs${NC}"
    print_line
    [ -d "${CORE_DIR}" ] || { msg_err "Core directory not found: ${CORE_DIR}"; return; }

    local found=0 total=0
    for toml_file in "${CORE_DIR}"/*.toml; do
        [ -f "$toml_file" ] || continue
        total=$((total + 1))
        local filename svc_name svc_path is_kh=0 desc_mode="Tunnel"
        filename="$(basename "$toml_file")"
        svc_name="none-${filename%.toml}"
        svc_path="${SYSTEMD_DIR}/${svc_name}.service"
        if [ ! -f "$svc_path" ]; then
            found=1
            [[ "$filename" == iran* ]] && desc_mode="Iran"
            if [[ "$filename" == kharej* ]]; then desc_mode="Kharej"; is_kh=1; fi
            msg_info "Creating service ${svc_name} for ${filename}..."
            create_systemd_service "${svc_name}" "${toml_file}" "NONE Tunnel ${desc_mode} - ${filename%.toml}" "${is_kh}"
            msg_ok "Service started: ${svc_name}"
        fi
    done

    if [ $total -eq 0 ]; then
        msg_warn "No TOML configs found in ${CORE_DIR}."
    elif [ $found -eq 0 ]; then
        msg_ok "All TOML configs (${total}) already have services."
    fi
}

# ─── Main Menu ────────────────────────────────────────────────────

main_menu() {
    local choice
    while true; do
        print_header
        echo -e " ${BOLD}${WHITE}Setup${NC}"
        echo -e "  ${GREEN}1)${NC} Setup Iran Server (IPX Server)"
        echo -e "  ${BLUE}2)${NC} Setup Kharej Client (IPX Client)"
        echo ""
        echo -e " ${BOLD}${WHITE}Fast Setup${NC}"
        echo -e "  ${GREEN}3)${NC} Fast Setup Iran Server"
        echo -e "  ${BLUE}4)${NC} Fast Setup Kharej Client"
        echo ""
        echo -e " ${BOLD}${WHITE}Tunnels${NC}"
        echo -e "  ${CYAN}5)${NC} List All Tunnels"
        echo -e "  ${GREEN}6)${NC} Start a Tunnel"
        echo -e "  ${YELLOW}7)${NC} Restart a Tunnel"
        echo -e "  ${YELLOW}8)${NC} Stop a Tunnel"
        echo -e "  ${MAGENTA}9)${NC} Stop & Disable (keep files)"
        echo -e "  ${BLUE}10)${NC} Scan Configs & Auto-Create Services"
        echo ""
        echo -e " ${BOLD}${WHITE}Info & Logs${NC}"
        echo -e "  ${CYAN}11)${NC} View Last 50 Logs"
        echo -e "  ${CYAN}12)${NC} View Live Logs"
        echo -e "  ${BLUE}13)${NC} View Config"
        echo -e "  ${YELLOW}14)${NC} Edit Config"
        echo ""
        echo -e " ${BOLD}${WHITE}Watchdog (Kharej)${NC}"
        echo -e "  ${GREEN}15)${NC} Deploy Watchdog"
        echo -e "  ${CYAN}16)${NC} Watchdog Status & Logs"
        echo -e "  ${RED}17)${NC} Remove Watchdog"
        echo ""
        echo -e " ${BOLD}${WHITE}Danger${NC}"
        echo -e "  ${RED}18)${NC} Delete a Tunnel"
        echo ""
        echo -e " ${BOLD}${WHITE}Install${NC}"
        echo -e "  ${MAGENTA}19)${NC} Install / Download NONE Binary"
        echo ""
        echo -e "  ${DIM}0)${NC} Exit"
        echo ""
        read -r -p "  Select: " choice

        case "$choice" in
            1)  setup_server "iran" ;;
            2)  setup_server "kharej" ;;
            3)  fast_setup_server "iran" ;;
            4)  fast_setup_server "kharej" ;;
            5)  list_tunnels ;;
            6)  do_start ;;
            7)  do_restart ;;
            8)  do_stop ;;
            9)  do_disable ;;
            10) scan_and_sync_configs ;;
            11) do_logs ;;
            12) do_live_logs ;;
            13) do_view_config ;;
            14) do_edit_config ;;
            15) deploy_watchdog ;;
            16) watchdog_status ;;
            17) remove_watchdog ;;
            18) do_delete ;;
            19) install_binary ;;
            0)  echo -e "\n ${GREEN}Goodbye!${NC}\n"; exit 0 ;;
            *)  msg_err "Invalid option." ;;
        esac

        echo ""
        read -r -p "  Press Enter to continue..."
    done
}

# ─── Entry Point ──────────────────────────────────────────────────

check_root
if [ ! -t 0 ] && [ -r /dev/tty ]; then
    exec < /dev/tty
fi
check_binary || true
main_menu
