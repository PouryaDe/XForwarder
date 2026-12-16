#!/usr/bin/env bash
#
# XForwarder - Installer & CLI Controller
# Manages multi-path priority failover, HAProxy zero-tunnel relays, and NFTables tunnels.
# Features a 24/7 authenticated Web UI.
#

set -Eeuo pipefail

# Reconnect stdin to terminal only in interactive piped runs with a real controlling TTY
if [[ "${NONINTERACTIVE:-0}" != "1" && "${YES:-0}" != "1" && ! -t 0 && -r /dev/tty ]]; then
    if (exec < /dev/tty) 2>/dev/null; then
        exec < /dev/tty
    fi
fi

SCRIPT_VERSION="1.31.4"
INSTALL_DIR="/opt/xforwarder"
CONFIG_DIR="/etc/xforwarder"
CONFIG_FILE="$CONFIG_DIR/config.json"
LEGACY_CONFIG_DIR="/etc/forward-manager"
LEGACY_CONFIG_FILE="$LEGACY_CONFIG_DIR/config.json"

BIN_LINK="/usr/local/bin/xforwarder"
SHORT_LINK="/usr/local/bin/xfwd"
LEGACY_BIN_LINK="/usr/local/bin/forward-manager"
LEGACY_SHORT_LINK="/usr/local/bin/fwdman"

DAEMON_SERVICE="xforwarder"
WEB_SERVICE="xforwarder-web"

# ── Ovira Mint Terminal UI Engine (Zero External Dependencies) ──────────────
UI_FD=""
UI_ROWS=24
UI_COLS=80
UI_KEY=""
UTF=0
COLOR=0
MENU_ACTIVE=0
UPDATED_CLI=0
UNINSTALLED_CLI=0

# Legacy color variables mapped safely to Mint/Teal palette
CYAN='\033[38;5;44m'
GREEN='\033[38;5;84m'
YELLOW='\033[38;5;220m'
RED='\033[38;5;203m'
BOLD='\033[1m'
DIM='\033[2m'
NC='\033[0m'

ACC=""
RST=""
GRN=""
TEAL=""
PURPLE=""
GRAY=""
YEL=""
SEL_BG=""
LOGO_TINT=("" "" "" "" "")
G_TL="+" G_TR="+" G_BL="+" G_BR="+" G_V="|" G_H="-" G_LT="+" G_SEC="*"
G_OK="+" G_ERR="x" G_ON="*" G_OFF="o" G_HALF="~" G_ARR=">" G_SEL=">" G_MID="-"
G_UD="Up/Down" G_FLOW="->"

ui_init() {
    case "${LC_ALL:-${LC_CTYPE:-${LANG:-}}}" in *[Uu][Tt][Ff]-8*|*[Uu][Tt][Ff]8*) UTF=1 ;; esac
    if [[ -t 1 && -z "${NO_COLOR:-}" && "${TERM:-}" != "dumb" ]]; then
        COLOR=1
    fi

    if (( COLOR )); then
        if [[ "${COLORTERM:-}" == *truecolor* || "${COLORTERM:-}" == *24bit* ]]; then
            ACC=$'\033[38;2;52;224;161m'
        else
            ACC=$'\033[38;5;78m'
        fi
        BOLD=$'\033[1m'; DIM=$'\033[2m'; RST=$'\033[0m'; NC="$RST"
        GRN=$'\033[38;5;84m'; TEAL=$'\033[38;5;44m'; PURPLE=$'\033[38;5;141m'
        GRAY=$'\033[38;5;245m'; YEL=$'\033[38;5;220m'; RED=$'\033[38;5;203m'
        CYAN="$TEAL"; GREEN="$GRN"; YELLOW="$YEL"
        SEL_BG=$'\033[48;5;237m'
        LOGO_TINT=($'\033[38;5;154m' $'\033[38;5;118m' $'\033[38;5;84m' $'\033[38;5;79m' $'\033[38;5;44m')
    else
        ACC=""; BOLD=""; DIM=""; RST=""; GRN=""; TEAL=""; PURPLE=""; GRAY=""; YEL=""; RED=""; SEL_BG=""
        CYAN=""; GREEN=""; YELLOW=""; NC=""
        LOGO_TINT=("" "" "" "" "")
    fi

    if (( UTF )); then
        G_TL="╭"; G_TR="╮"; G_BL="╰"; G_BR="╯"; G_V="│"; G_H="─"; G_LT="├"; G_SEC="◆"
        G_OK="✓"; G_ERR="✗"; G_ON="●"; G_OFF="○"; G_HALF="◐"; G_ARR="›"; G_SEL="❯"; G_MID="·"
        G_UD="↑/↓"; G_FLOW="→"
    fi

    UI_FD=""
    if (( ${NONINTERACTIVE:-0} == 0 && ${YES:-0} == 0 )); then
        if [[ -t 0 ]]; then
            UI_FD=0
        elif [[ -r /dev/tty && -w /dev/tty ]] && (exec < /dev/tty) 2>/dev/null; then
            exec 3< /dev/tty
            UI_FD=3
        fi
    fi
}

ui_restore_terminal() {
    if [[ -t 1 ]]; then
        printf '\033[?25h\033[?7h'
    fi
    if [[ -n "${UI_FD:-}" ]]; then
        stty echo icanon <&"$UI_FD" 2>/dev/null || true
    fi
}

ui_has_input() { [[ -n "${UI_FD:-}" ]]; }
ui_rich() { [[ -n "${UI_FD:-}" && -t 1 ]]; }

ui_term_size() {
    local size=""
    [[ -n "${UI_FD:-}" ]] && size=$(stty size <&"$UI_FD" 2>/dev/null || true)
    UI_ROWS=${size%% *}
    UI_COLS=${size##* }
    [[ "$UI_ROWS" =~ ^[0-9]+$ ]] && (( UI_ROWS > 0 )) || UI_ROWS=${LINES:-24}
    [[ "$UI_COLS" =~ ^[0-9]+$ ]] && (( UI_COLS > 0 )) || UI_COLS=${COLUMNS:-80}
}

ui_width() {
    local w=$(( UI_COLS - 4 ))
    (( w > 72 )) && w=72
    (( w < 44 )) && w=44
    printf '%d' "$w"
}

ui_line() {
    local n="${1:-0}" line=""
    (( n < 0 )) && n=0
    printf -v line '%*s' "$n" ''
    printf '%s' "${line// /${2:-$G_H}}"
}

msg_info() { printf '  %s%s%s %s\n' "$TEAL" "$G_ARR" "$RST" "$*"; }
msg_ok()   { printf '  %s%s%s %s\n' "$GRN" "$G_OK" "$RST" "$*"; }
msg_warn() { printf '  %s!%s %s\n' "$YEL" "$RST" "$*"; }
msg_err()  { printf '  %s%s %s%s\n' "$RED" "$G_ERR" "$*" "$RST" >&2; }

ui_logo() {
    local -a art=(
        '__  _______ ___  ______        ___    ____  ____  _____ ____  '
        '\ \/ /  ___/ _ \|  _ \ \      / / \  |  _ \|  _ \| ____|  _ \ '
        ' \  /| |_ | | | | |_) \ \ /\ / / _ \ | |_) | | | |  _| | |_) |'
        ' /  \|  _|| |_| |  _ < \ V  V / ___ \|  _ <| |_| | |___|  _ < '
        '/_/\_\_|   \___/|_| \_\ \_/\_/_/   \_\_| \_\____/|_____|_| \_\'
    )
    local i
    for i in "${!art[@]}"; do
        printf '  %s%s%s\n' "$BOLD${LOGO_TINT[i]}" "${art[i]}" "$RST"
    done
    printf '  %sXForwarder Multi-Path Failover Engine%s  %s·  v%s  ·  Linux Relay%s\n' \
        "$ACC" "$RST" "$GRAY" "$SCRIPT_VERSION" "$RST"
}

ui_title_bar() {
    local w inner title="XForwarder" tag="${1:-Relay Panel}" ver="v${SCRIPT_VERSION}" pad
    w=$(ui_width); inner=$(( w - 2 ))
    pad=$(( inner - 4 - ${#title} - 2 - ${#tag} - ${#ver} - 2 ))
    (( pad < 1 )) && pad=1
    printf '  %s%s%s%s%s\n' "$DIM$TEAL" "$G_TL" "$(ui_line "$inner")" "$G_TR" "$RST"
    printf '  %s%s%s  %s%s %s%s  %s%s%s%*s%s%s%s  %s%s%s\n' \
        "$DIM$TEAL" "$G_V" "$RST" "$BOLD$ACC" "$G_SEC" "$title" "$RST" "$PURPLE" "$tag" "$RST" \
        "$pad" "" "$GRAY" "$ver" "$RST" "$DIM$TEAL" "$G_V" "$RST"
    printf '  %s%s%s%s%s\n' "$DIM$TEAL" "$G_BL" "$(ui_line "$inner")" "$G_BR" "$RST"
}

ui_header() {
    ui_term_size
    if ui_rich && (( ${MENU_ACTIVE:-0} )); then
        printf '\033[H\033[2J\033[3J'
    fi
    if [[ "${1:-}" == "big" ]] && (( UI_ROWS >= 28 && UI_COLS >= 66 )); then
        echo; ui_logo
    else
        echo; ui_title_bar "${2:-Multi-Path Failover Panel}"
    fi
}

section() {
    printf '\n  %s%s %s%s\n' "$BOLD$PURPLE" "$G_SEC" "$1" "$RST"
    printf '  %s%s%s\n' "$DIM$TEAL" "$(ui_line "$(ui_width)")" "$RST"
}

step() {
    printf '\n  %s%s Step %s/%s %s %s%s\n' "$BOLD$PURPLE" "$G_SEC" "$1" "$2" "$G_MID" "$3" "$RST"
    printf '  %s%s%s\n' "$DIM$TEAL" "$(ui_line "$(ui_width)")" "$RST"
}

card_top() {
    local rem=$(( $(ui_width) - ${#1} - 4 ))
    (( rem < 2 )) && rem=2
    printf '\n  %s%s%s %s%s%s %s%s%s\n' "$DIM$TEAL" "$G_TL" "$G_H" "$BOLD$ACC" "$1" "$RST" "$DIM$TEAL" "$(ui_line "$rem")" "$RST"
}
card_sep() {
    local rem=$(( $(ui_width) - ${#1} - 4 ))
    (( rem < 2 )) && rem=2
    printf '  %s%s%s %s %s%s\n' "$DIM$TEAL" "$G_LT" "$G_H" "$1" "$(ui_line "$rem")" "$RST"
}
card_text() { printf '  %s%s%s  %s\n' "$DIM$TEAL" "$G_V" "$RST" "$1"; }
card_kv()   { printf '  %s%s%s  %s%-16s%s %s%s%s\n' "$DIM$TEAL" "$G_V" "$RST" "$GRAY" "$1" "$RST" "${3:-}" "$2" "$RST"; }
card_copy() { printf '\n  %s%s%s\n\n' "$BOLD$ACC" "$1" "$RST"; }
card_end()  { printf '  %s%s%s%s\n' "$DIM$TEAL" "$G_BL" "$(ui_line $(( $(ui_width) - 1 )))" "$RST"; }

ui_read_key() {
    local key="" rest="" status=0
    UI_KEY=""
    IFS= read -rsn1 -t 1 key <&"$UI_FD" || status=$?
    (( status > 128 )) && return 2
    (( status == 0 )) || return 1
    case "$key" in
        "") UI_KEY="enter"; return 0 ;;
        $'\177'|$'\b') UI_KEY="backspace"; return 0 ;;
        $'\033') ;;
        *) UI_KEY="$key"; return 0 ;;
    esac
    IFS= read -rsn2 -t 0.05 rest <&"$UI_FD" || true
    case "$rest" in
        '[A'|'OA') UI_KEY="up" ;;
        '[B'|'OB') UI_KEY="down" ;;
        '[H'|'OH') UI_KEY="home" ;;
        '[F'|'OF') UI_KEY="end" ;;
        '') UI_KEY="esc" ;;
        *) UI_KEY="other"; IFS= read -rsn1 -t 0.05 _ <&"$UI_FD" || true ;;
    esac
    return 0
}

ui_choose() {
    local -n __uc_out="$1"
    local __uc_sel="$2" __uc_i __uc_n __uc_drawn=0 __uc_w __uc_pad __uc_line __uc_frame __uc_ans __uc_status __uc_num_pad
    shift 2
    local -a __uc_opts=("$@")
    __uc_n=${#__uc_opts[@]}
    (( __uc_sel >= 0 && __uc_sel < __uc_n )) || __uc_sel=0
    if [[ -z "${UI_FD:-}" ]]; then __uc_out=$__uc_sel; return 0; fi

    if ! ui_rich; then
        for __uc_i in "${!__uc_opts[@]}"; do
            printf '    [%d] %s\n' $(( __uc_i + 1 )) "${__uc_opts[__uc_i]}"
        done
        while :; do
            printf '  Select 1-%d [%d]: ' "$__uc_n" $(( __uc_sel + 1 ))
            IFS= read -r __uc_ans <&"$UI_FD" || return 1
            __uc_ans=${__uc_ans:-$(( __uc_sel + 1 ))}
            if [[ "$__uc_ans" =~ ^[0-9]+$ ]] && (( __uc_ans >= 1 && __uc_ans <= __uc_n )); then break; fi
        done
        __uc_out=$(( __uc_ans - 1 ))
        return 0
    fi

    ui_term_size
    __uc_w=$(ui_width)
    for __uc_i in "${!__uc_opts[@]}"; do
        (( ${#__uc_opts[__uc_i]} + 10 > __uc_w )) && __uc_w=$(( ${#__uc_opts[__uc_i]} + 10 ))
    done
    (( __uc_w > UI_COLS - 3 )) && __uc_w=$(( UI_COLS - 3 ))
    printf '\033[?25l\033[?7l'
    stty -echo <&"$UI_FD" 2>/dev/null || true
    while :; do
        __uc_frame=""
        (( __uc_drawn )) && __uc_frame+=$'\033'"[${__uc_drawn}A"$'\r'
        for __uc_i in "${!__uc_opts[@]}"; do
            __uc_num_pad=$(( __uc_i + 1 ))
            if (( __uc_i == __uc_sel )); then
                __uc_pad=$(( __uc_w - 9 - ${#__uc_opts[__uc_i]} ))
                (( __uc_pad < 1 )) && __uc_pad=1
                printf -v __uc_line '  %s%s%s %s %2d  %s%*s%s' "$ACC" "$G_SEL" "$RST" "$SEL_BG$BOLD" \
                    "$__uc_num_pad" "${__uc_opts[__uc_i]}" "$__uc_pad" "" "$RST"
            else
                printf -v __uc_line '    %s%2d%s  %s' "$GRAY" "$__uc_num_pad" "$RST" "${__uc_opts[__uc_i]}"
            fi
            __uc_frame+="${__uc_line}"$'\033[K\n'
        done
        __uc_frame+=$'\n'"  ${DIM}${GRAY}${G_UD} move ${G_MID} Enter select ${G_MID} q back${RST}"$'\033[K\n'
        printf '%s' "$__uc_frame"
        __uc_drawn=$(( __uc_n + 2 ))

        __uc_status=0
        ui_read_key || __uc_status=$?
        case $__uc_status in
            1) UI_KEY="esc" ;;
            2) continue ;;
        esac
        case "$UI_KEY" in
            up|k) (( __uc_sel = (__uc_sel - 1 + __uc_n) % __uc_n )) || true ;;
            down|j|$'\t') (( __uc_sel = (__uc_sel + 1) % __uc_n )) || true ;;
            home) __uc_sel=0 ;;
            end) __uc_sel=$(( __uc_n - 1 )) ;;
            [1-9]) (( UI_KEY <= __uc_n )) && __uc_sel=$(( UI_KEY - 1 )) ;;
            enter) break ;;
            esc|q|Q)
                printf '\033[%dA\r\033[J\033[?7h\033[?25h' "$__uc_drawn"
                stty echo <&"$UI_FD" 2>/dev/null || true
                return 1
                ;;
        esac
    done
    printf '\033[%dA\r\033[J\033[?7h\033[?25h' "$__uc_drawn"
    stty echo <&"$UI_FD" 2>/dev/null || true
    printf '  %s%s%s %s\n' "$GRN" "$G_OK" "$RST" "${__uc_opts[__uc_sel]}"
    __uc_out="$__uc_sel"
    return 0
}

pick_yesno() {
    local a def=0 d="${2:-n}"
    [[ "${d,,}" == y* ]] || def=1
    ui_has_input || { (( def == 0 )); return; }
    printf '\n  %s%s%s\n' "$BOLD" "$1" "$RST"
    ui_choose a "$def" "Yes" "No" || return 1
    (( a == 0 ))
}

ask() {
    local -n __ask_out="$1"
    local __ask_q="$2" __ask_def="${3-}" __ask_line="" __ask_p
    if [[ -z "${UI_FD:-}" ]]; then __ask_out=$__ask_def; return 0; fi
    __ask_p="  ${BOLD}${ACC}?${RST} ${__ask_q}"
    [[ -n "$__ask_def" ]] && __ask_p+=" ${GRAY}[${__ask_def}]${RST}"
    read -e -r -p "${__ask_p}: " __ask_line <&"$UI_FD" || __ask_line=""
    __ask_out="${__ask_line:-$__ask_def}"
}

ask_secret() {
    local -n __sec_out="$1"
    local __sec_q="$2" __sec_val=""
    while [[ -z "$__sec_val" ]]; do
        read -r -s -p "  ${BOLD}${ACC}?${RST} ${__sec_q}: " __sec_val <&"${UI_FD:-0}" || __sec_val=""
        echo
        if [[ -z "$__sec_val" ]]; then
            msg_warn "Password cannot be empty. Please enter a valid password."
        fi
    done
    __sec_out="$__sec_val"
}

read_ssl_path() {
    local -n __ssl_out="$1"
    local __label="$2" __default_path="$3" __val=""
    while true; do
        ask __val "$__label" "$__default_path"
        __val=$(echo "$__val" | tr -d '[:space:]')
        if [[ -z "$__val" ]]; then
            msg_warn "Path cannot be empty."
            continue
        fi
        if [[ ! -f "$__val" ]]; then
            msg_warn "File '$__val' does not exist on this server right now."
            if pick_yesno "Save path anyway?" n; then
                break
            fi
        else
            break
        fi
    done
    __ssl_out="$__val"
}

ui_init
trap ui_restore_terminal EXIT

check_root() {
    if [[ "$EUID" -ne 0 ]]; then
        msg_err "This command must be run as root."
        exit 1
    fi
}

detect_wan_ip() {
    local ip
    ip=$(curl -s4m 3 https://api.ipify.org || curl -s4m 3 https://icanhazip.com || echo "YOUR_SERVER_IP")
    echo "$ip"
}

detect_wan_iface() {
    local iface
    iface=$(ip -o route show default 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit }}')
    if [[ -z "$iface" ]]; then
        iface=$(ip -br link 2>/dev/null | awk '$1 !~ /lo|gre|ipip|tun|wg|awg/ {print $1; exit}')
    fi
    echo "${iface:-eth0}"
}

apt_install_safe() {
    local pkgs=("$@")
    local created_policy=0
    local rc=0
    local has_pending_dpkg=0
    local nginx_status=""

    nginx_status=$(dpkg-query -W -f='${Status}\n' nginx 2>/dev/null || true)
    if [[ -n "$(dpkg --audit 2>/dev/null || true)" ]] || [[ -n "$nginx_status" && "$nginx_status" != "install ok installed" ]]; then
        has_pending_dpkg=1
        # Unlink default Nginx site (`listen [::]:80`) before configuring half-installed packages
        rm -f /etc/nginx/sites-enabled/default /etc/nginx/conf.d/default.conf >/dev/null 2>&1 || true
    fi

    if [[ "$has_pending_dpkg" -eq 0 && ${#pkgs[@]} -eq 0 ]]; then
        return 0
    fi

    if [[ ${#pkgs[@]} -gt 0 ]]; then
        msg_info "Installing missing dependencies: ${pkgs[*]}..."
    fi

    # Temporarily defer daemon autostart via Debian policy-rc.d so default configs
    # (`listen [::]:80` on IPv6-disabled VPS or busy port 80) do not abort dpkg postinst.
    if [[ ! -e /usr/sbin/policy-rc.d ]]; then
        printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d
        chmod 755 /usr/sbin/policy-rc.d
        created_policy=1
    fi

    if [[ "$has_pending_dpkg" -eq 1 ]]; then
        msg_info "Completing pending dpkg configuration safely..."
        DEBIAN_FRONTEND=noninteractive dpkg --configure -a || rc=$?
    fi

    if [[ $rc -eq 0 && ${#pkgs[@]} -gt 0 ]]; then
        apt-get update -q || true
        DEBIAN_FRONTEND=noninteractive apt-get install -y -q "${pkgs[@]}" || rc=$?
    fi

    if [[ "$created_policy" -eq 1 ]]; then
        rm -f /usr/sbin/policy-rc.d
    fi

    # Strip default Nginx welcome site immediately so IPv6 `[::]:80` binds are never retained
    rm -f /etc/nginx/sites-enabled/default /etc/nginx/conf.d/default.conf >/dev/null 2>&1 || true

    return "$rc"
}

ensure_dependencies() {
    msg_info "Checking system dependencies (NFTables, HAProxy, Nginx, Python3)..."
    local pkgs=()
    command -v python3 >/dev/null 2>&1 || pkgs+=(python3)
    command -v haproxy >/dev/null 2>&1 || pkgs+=(haproxy)
    command -v nginx >/dev/null 2>&1 || pkgs+=(nginx)
    command -v nft >/dev/null 2>&1 || pkgs+=(nftables)
    command -v conntrack >/dev/null 2>&1 || pkgs+=(conntrack)
    command -v curl >/dev/null 2>&1 || pkgs+=(curl)
    command -v git >/dev/null 2>&1 || pkgs+=(git)
    command -v gcc >/dev/null 2>&1 || pkgs+=(gcc)

    # Ensure Layer 4 stream proxy module and C build headers are installed
    if command -v apt-get >/dev/null 2>&1; then
        dpkg -s libnginx-mod-stream >/dev/null 2>&1 || pkgs+=(libnginx-mod-stream)
        dpkg -s libc6-dev >/dev/null 2>&1 || pkgs+=(libc6-dev)
    elif command -v dnf >/dev/null 2>&1; then
        rpm -q nginx-mod-stream >/dev/null 2>&1 || pkgs+=(nginx-mod-stream)
    elif command -v yum >/dev/null 2>&1; then
        rpm -q nginx-mod-stream >/dev/null 2>&1 || pkgs+=(nginx-mod-stream)
    fi

    if command -v apt-get >/dev/null 2>&1; then
        apt_install_safe ${pkgs[@]+"${pkgs[@]}"}
    elif [[ ${#pkgs[@]} -gt 0 ]]; then
        msg_info "Installing missing dependencies: ${pkgs[*]}..."
        if command -v dnf >/dev/null 2>&1; then
            dnf install -y -q "${pkgs[@]}"
        elif command -v yum >/dev/null 2>&1; then
            yum install -y -q "${pkgs[@]}"
        elif command -v pacman >/dev/null 2>&1; then
            pacman -Sy --noconfirm "${pkgs[@]}"
        elif command -v apk >/dev/null 2>&1; then
            apk add --no-cache "${pkgs[@]}"
        else
            msg_warn "Could not auto-detect package manager. Please install manually: ${pkgs[*]}"
        fi
    fi

    # Apply dynamic high-performance kernel network tuning, BBR & system limits
    tune_network

    # Disable system nftables service to prevent boot-time flush conflicts with XForwarder
    systemctl disable --now nftables >/dev/null 2>&1 || true

    # Ensure runtime and configuration directories exist
    mkdir -p /run/haproxy /run/xforwarder /etc/nginx/modules-enabled /etc/nginx/conf.d /var/log/nginx

    # Enable proxy services so they are active on system boot
    if command -v haproxy >/dev/null 2>&1; then
        systemctl enable haproxy >/dev/null 2>&1 || true
    fi
    if command -v nginx >/dev/null 2>&1; then
        systemctl enable nginx >/dev/null 2>&1 || true
    fi

    # Unlink default Nginx welcome site to prevent it from holding port 80
    rm -f /etc/nginx/sites-enabled/default /etc/nginx/conf.d/default.conf >/dev/null 2>&1 || true

    # Verification of Core Relay Dependencies
    if command -v nft >/dev/null 2>&1; then
        msg_ok "NFTables is installed and available."
    else
        msg_warn "NFTables is NOT installed. Kernel DNAT tunnel forwarding may not work."
    fi

    if command -v haproxy >/dev/null 2>&1; then
        msg_ok "HAProxy is installed and available."
    else
        msg_warn "HAProxy is NOT installed. Direct IPv6 user-space relay may not work."
    fi

    if command -v nginx >/dev/null 2>&1; then
        msg_ok "Nginx is installed and available."
    else
        msg_warn "Nginx is NOT installed. Stream proxy forwarding may not work."
    fi
}

tune_network() {
    local mode="${1:---apply}"
    local tuner_root="$INSTALL_DIR"
    local self_dir
    self_dir="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)"
    if [[ ! -f "$tuner_root/core/kernel_tuner.py" && -n "$self_dir" && -f "$self_dir/core/kernel_tuner.py" ]]; then
        tuner_root="$self_dir"
    fi

    if command -v python3 >/dev/null 2>&1 && [[ -f "$tuner_root/core/kernel_tuner.py" ]]; then
        if [[ "$mode" == "--status" ]]; then
            msg_info "Inspecting live kernel network tuning & ESP/DSR compatibility..."
            PYTHONPATH="$tuner_root" python3 "$tuner_root/core/kernel_tuner.py" --status
            return $?
        fi
        msg_info "Applying ESP/DSR-safe kernel network tuning (BBR, fq, MTU probing, conntrack & limits)..."
        if [[ "$mode" == "--reset" ]]; then
            PYTHONPATH="$tuner_root" python3 "$tuner_root/core/kernel_tuner.py" --apply --reset
        else
            PYTHONPATH="$tuner_root" python3 "$tuner_root/core/kernel_tuner.py" --apply "$@"
        fi
        return $?
    fi

    # Fallback if core/kernel_tuner.py is not yet present on disk
    msg_info "Applying high-performance kernel network tuning & system limits..."
    if [[ "$mode" == "--reset" && -f /etc/sysctl.conf ]]; then
        mkdir -p /etc/xforwarder/backups
        cp /etc/sysctl.conf "/etc/xforwarder/backups/sysctl.conf.bak.$(date +%s)" 2>/dev/null || true
        printf "# Reset by XForwarder Kernel Optimizer\n" > /etc/sysctl.conf
    fi
    modprobe nf_conntrack >/dev/null 2>&1 || true
    if [[ -f /etc/modules ]] && ! grep -qxF "nf_conntrack" /etc/modules 2>/dev/null; then
        echo "nf_conntrack" >> /etc/modules
    fi
    local sys_mem_mb sys_cores
    sys_mem_mb=$(awk '/MemTotal/ { printf "%.0f", $2/1024 }' /proc/meminfo 2>/dev/null || echo 1024)
    sys_cores=$(nproc 2>/dev/null || echo 1)

    local dyn_maxconn dyn_rmem_def dyn_wmem_def dyn_rmem_max dyn_wmem_max dyn_conntrack_max dyn_somaxconn
    if (( sys_mem_mb < 1000 )); then
        # Tier 1: Small VPS (< 1 GB RAM)
        dyn_maxconn=15000
        dyn_rmem_def=131072       # 128 KB
        dyn_wmem_def=131072       # 128 KB
        dyn_rmem_max=33554432     # 32 MB
        dyn_wmem_max=33554432     # 32 MB
        dyn_conntrack_max=131072
        dyn_somaxconn=32768
    elif (( sys_mem_mb < 2500 )); then
        # Tier 2: Medium VPS (1 GB - 2.5 GB RAM)
        dyn_maxconn=35000
        dyn_rmem_def=262144       # 256 KB
        dyn_wmem_def=262144       # 256 KB
        dyn_rmem_max=33554432     # 32 MB
        dyn_wmem_max=33554432     # 32 MB
        dyn_conntrack_max=262144
        dyn_somaxconn=65535
    elif (( sys_mem_mb < 4500 )); then
        # Tier 3: Large VPS (2.5 GB - 4.5 GB RAM)
        dyn_maxconn=75000
        dyn_rmem_def=262144       # 256 KB
        dyn_wmem_def=262144       # 256 KB
        dyn_rmem_max=67108864     # 64 MB
        dyn_wmem_max=67108864     # 64 MB
        dyn_conntrack_max=524288
        dyn_somaxconn=65535
    else
        # Tier 4: High-End VPS / Dedicated (> 4.5 GB RAM)
        dyn_maxconn=150000
        dyn_rmem_def=262144       # 256 KB
        dyn_wmem_def=262144       # 256 KB
        dyn_rmem_max=67108864     # 64 MB
        dyn_wmem_max=67108864     # 64 MB
        dyn_conntrack_max=1048576
        dyn_somaxconn=65535
    fi

    # Congestion Control (BBR)
    local avail bbr=0
    avail=$(sysctl -n net.ipv4.tcp_available_congestion_control 2>/dev/null || true)
    if [[ " $avail " != *" bbr "* ]]; then
        modprobe tcp_bbr >/dev/null 2>&1 || true
        avail=$(sysctl -n net.ipv4.tcp_available_congestion_control 2>/dev/null || true)
    fi
    if [[ " $avail " == *" bbr "* ]]; then
        bbr=1
        mkdir -p /etc/modules-load.d
        echo "tcp_bbr" > /etc/modules-load.d/bbr.conf 2>/dev/null || true
    fi

    local sysctl_conf="/etc/sysctl.d/99-xforwarder.conf"
    mkdir -p /etc/sysctl.d
    {
        echo "# Generated by XForwarder - Dynamic High-Performance Network Tuning"
        echo "# Detected: ${sys_mem_mb} MB RAM, ${sys_cores} CPU core(s)"
        echo "net.ipv4.ip_forward = 1"
        if (( bbr )); then
            echo "# BBR Congestion Control: maximum throughput & low latency over lossy links"
            echo "net.core.default_qdisc = fq"
            echo "net.ipv4.tcp_congestion_control = bbr"
        fi
        cat <<EOF

# Connection backlog & socket queues
net.core.somaxconn = $dyn_somaxconn
net.core.netdev_max_backlog = 100000
net.ipv4.tcp_max_syn_backlog = $dyn_somaxconn

# Ephemeral outgoing port range & rapid connection recycling
net.ipv4.ip_local_port_range = 20000 65535
net.ipv4.ip_local_reserved_ports = 80,443,2053,2083,2087,2096,8443,9000-9999
net.ipv4.tcp_tw_reuse = 1
net.ipv4.tcp_fin_timeout = 15

# Faster handshakes, PMTU black hole mitigation, and no slow start after idle
net.ipv4.tcp_fastopen = 3
net.ipv4.tcp_mtu_probing = 0
net.ipv4.tcp_base_mss = 1024
net.ipv4.tcp_slow_start_after_idle = 0
net.ipv4.tcp_notsent_lowat = 131072
net.ipv4.tcp_autocorking = 1
net.ipv4.route.min_pmtu = 1280
net.ipv4.route.mtu_expires = 60

# Idle connection health checks & keepalive
net.ipv4.tcp_keepalive_time = 300
net.ipv4.tcp_keepalive_intvl = 30
net.ipv4.tcp_keepalive_probes = 5

# Dynamic socket buffer sizes
net.core.rmem_default = $dyn_rmem_def
net.core.wmem_default = $dyn_wmem_def
net.core.rmem_max = $dyn_rmem_max
net.core.wmem_max = $dyn_wmem_max
net.ipv4.tcp_rmem = 4096 $dyn_rmem_def $dyn_rmem_max
net.ipv4.tcp_wmem = 4096 $dyn_wmem_def $dyn_wmem_max
net.ipv4.udp_rmem_min = 16384
net.ipv4.udp_wmem_min = 16384
EOF
        local cur_files cur_nr_open
        cur_files=$(sysctl -n fs.file-max 2>/dev/null | tr -cd '0-9' || echo 0)
        if (( ${cur_files:-0} < 2097152 )); then
            echo "fs.file-max = 2097152"
        fi
        if [[ -e /proc/sys/fs/nr_open ]]; then
            cur_nr_open=$(sysctl -n fs.nr_open 2>/dev/null | tr -cd '0-9' || echo 0)
            if (( ${cur_nr_open:-0} < 2097152 )); then
                echo "fs.nr_open = 2097152"
            fi
        fi
        local _napi_written=0 _sk _sk_name _sk_path
        for _sk in net.core.netdev_budget=1200 net.core.netdev_budget_usecs=8000 net.core.dev_weight=128; do
            _sk_name="${_sk%%=*}"
            _sk_path="/proc/sys/${_sk_name//./\/}"
            if [[ -e "$_sk_path" ]]; then
                if (( _napi_written == 0 )); then
                    echo
                    echo "# NAPI SoftIRQ polling budget (reduces time_squeeze & NET_RX bottlenecks)"
                    _napi_written=1
                fi
                echo "${_sk_name} = ${_sk#*=}"
            fi
        done
        local cur_ct
        cur_ct=$(sysctl -n net.netfilter.nf_conntrack_max 2>/dev/null | tr -cd '0-9' || true)
        if [[ -n "$cur_ct" && "$cur_ct" =~ ^[0-9]+$ ]]; then
            echo
            echo "# Connection tracking scaling"
            if (( cur_ct < dyn_conntrack_max )); then
                echo "net.netfilter.nf_conntrack_max = $dyn_conntrack_max"
            fi
            echo "net.netfilter.nf_conntrack_tcp_timeout_established = 3600"
            if [[ -e /proc/sys/net/netfilter/nf_conntrack_udp_timeout ]]; then
                echo "net.netfilter.nf_conntrack_udp_timeout = 30"
            fi
            echo "net.netfilter.nf_conntrack_udp_timeout_stream = 60"
        fi
    } > "$sysctl_conf"

    # Apply sysctl settings safely
    sysctl -e -p "$sysctl_conf" >/dev/null 2>&1 || sysctl --system >/dev/null 2>&1 || true

    # Systemd LimitNOFILE override for HAProxy
    mkdir -p /etc/systemd/system/haproxy.service.d
    cat <<'EOF' > /etc/systemd/system/haproxy.service.d/override.conf
[Service]
LimitNOFILE=1048576
EOF
    systemctl daemon-reload >/dev/null 2>&1 || true

    # PAM /etc/security/limits.conf tuning (idempotent managed block at EOF)
    local limits_conf="/etc/security/limits.conf"
    mkdir -p /etc/security
    touch "$limits_conf"
    sed -i '/^# BEGIN XFORWARDER LIMITS$/,/^# END XFORWARDER LIMITS$/d' "$limits_conf" 2>/dev/null || true
    if [[ -s "$limits_conf" ]] && [[ -n "$(tail -c 1 "$limits_conf" 2>/dev/null || true)" ]]; then
        printf '\n' >> "$limits_conf"
    fi
    cat <<'EOF' >> "$limits_conf"
# BEGIN XFORWARDER LIMITS
* soft nofile 1048576
* hard nofile 1048576
* soft nproc 65535
* hard nproc 65535
root soft nofile 1048576
root hard nofile 1048576
# END XFORWARDER LIMITS
EOF

    local def_iface
    def_iface=$(detect_wan_iface)

    # Golden NIC offload tuning: TSO/GSO on for low CPU proxying, GRO off to prevent GRE/IPIP tunnel drops;
    # disable UDP tunnel segmentation offload to prevent virtual/NIC checksum & GSO bugs on FOU tunnels.
    # Check current offload state first so updates do not momentarily reset the live NIC datapath.
    if command -v ethtool >/dev/null 2>&1 && [[ -n "$def_iface" ]]; then
        local cur_offload
        cur_offload=$(ethtool -k "$def_iface" 2>/dev/null || true)
        if ! { grep -qE '^tcp-segmentation-offload:\s*on\b' <<<"$cur_offload" && \
               grep -qE '^generic-segmentation-offload:\s*on\b' <<<"$cur_offload" && \
               grep -qE '^generic-receive-offload:\s*off\b' <<<"$cur_offload"; }; then
            ethtool -K "$def_iface" tso on gso on gro off >/dev/null 2>&1 || true
        fi
        if grep -qE '^tx-udp_tnl(-csum)?-segmentation:\s*on\b' <<<"$cur_offload"; then
            ethtool -K "$def_iface" tx-udp_tnl-segmentation off tx-udp_tnl-csum-segmentation off >/dev/null 2>&1 || true
        fi
    fi

    # Raise fq limit/flow_limit/buckets (20000p / 1000p / 4096) to prevent tail drops and hash collisions;
    # skip replacing root qdisc if multi-queue mq+fq or matching fq parameters are already active.
    if (( bbr )) && command -v tc >/dev/null 2>&1 && [[ -n "$def_iface" ]]; then
        local cur_qdisc
        cur_qdisc=$(tc qdisc show dev "$def_iface" 2>/dev/null || true)
        if ! { grep -qE 'qdisc mq ' <<<"$cur_qdisc" && grep -qE 'qdisc fq ' <<<"$cur_qdisc"; } && \
           ! grep -qE 'qdisc fq .*limit 20000p.*flow_limit 1000p.*buckets 4096' <<<"$cur_qdisc"; then
            tc qdisc replace dev "$def_iface" root fq limit 20000 flow_limit 1000 buckets 4096 >/dev/null 2>&1 \
                || tc qdisc replace dev "$def_iface" root fq flow_limit 1000 >/dev/null 2>&1 \
                || tc qdisc replace dev "$def_iface" root fq >/dev/null 2>&1 || true
        fi
    fi

    msg_ok "Kernel network tuning and system limits applied (Profile: ${sys_mem_mb}MB RAM, BBR=$(( bbr )))."
}

tune_network_menu() {
    check_root
    local opt_choice=0
    while :; do
        ui_header "" "Kernel & Network Optimizer"
        ui_choose opt_choice "$opt_choice" \
            "Apply Optimized Profile (BBR, fq, Conntrack, rp_filter=0)" \
            "Reset Previous /etc/sysctl.conf & Conflicting Drop-ins + Apply (Backup First)" \
            "Show Live Kernel Status & ESP/DSR Conflict Check" \
            "Back to Main Menu" || break
        echo ""
        case "$opt_choice" in
            0)
                tune_network --apply
                ;;
            1)
                local confirm_reset=""
                read -r -p "  Back up & clear existing /etc/sysctl.conf, conflicting /etc/sysctl.d/*.conf, and duplicate /etc/modules? [y/N]: " confirm_reset <&"$UI_FD" || true
                if [[ "${confirm_reset,,}" == "y" || "${confirm_reset,,}" == "yes" ]]; then
                    tune_network --reset
                else
                    msg_info "Reset cancelled."
                fi
                ;;
            2)
                tune_network --status
                ;;
            3)
                break
                ;;
        esac
        echo ""
        read -r -p "  Press Enter to continue..." _ <&"$UI_FD" || break
    done
}

resolve_active_config() {
    if [[ -f "$CONFIG_FILE" ]]; then
        echo "$CONFIG_FILE"
    elif [[ -f "$LEGACY_CONFIG_FILE" ]]; then
        echo "$LEGACY_CONFIG_FILE"
    else
        echo "$CONFIG_FILE"
    fi
}

is_installed() {
    local active_cfg
    active_cfg=$(resolve_active_config)
    if [[ -f "$active_cfg" && -f "$INSTALL_DIR/core/engine.py" && -f "$INSTALL_DIR/core/web_server.py" ]]; then
        return 0
    elif [[ -f "$active_cfg" && -f "/opt/forward-manager/core/engine.py" ]]; then
        return 0
    fi
    return 1
}

# Resolve private-repo GitHub PAT from environment or root-only token file.
_xfwd_get_repo_token() {
    local tok="${XFWD_REPO_TOKEN:-${GITHUB_TOKEN:-${GH_TOKEN:-}}}"
    if [[ -z "$tok" ]]; then
        local f
        for f in "$CONFIG_DIR/.repo_token" "/etc/xforwarder/.repo_token" "/etc/forward-manager/.repo_token"; do
            if [[ -f "$f" ]]; then
                tok=$(tr -d ' \t\r\n' < "$f" 2>/dev/null || true)
                [[ -n "$tok" ]] && break
            fi
        done
    fi
    printf '%s' "$tok"
}

# Atomically persist env-supplied GitHub PAT with 0600 permissions for future updates.
_xfwd_save_repo_token() {
    local tok="${XFWD_REPO_TOKEN:-${GITHUB_TOKEN:-${GH_TOKEN:-}}}"
    tok="${tok//[[:space:]]/}"
    [[ -z "$tok" ]] && return 0
    mkdir -p "$CONFIG_DIR"
    local target="$CONFIG_DIR/.repo_token"
    local tmp_f="${target}.tmp.$$"
    (umask 077 && printf '%s\n' "$tok" > "$tmp_f") && chmod 600 "$tmp_f" && mv -f "$tmp_f" "$target"
}

# Build Git HTTP extraheader value without embedding the token inside repo URLs or .git/config.
_xfwd_git_basic_header() {
    local tok="$1"
    printf 'AUTHORIZATION: basic %s' "$(printf 'x-access-token:%s' "$tok" | base64 | tr -d '\r\n')"
}

install_xforwarder() {
    check_root
    ui_header big "Linux Multi-Path Relay Setup"

    step 1 4 "System Dependencies & Kernel Tuning"
    ensure_dependencies

    step 2 4 "Sync Repository & Backups"
    local script_dir
    script_dir=$(dirname "$(readlink -f "$0")")
    local cleanup_tmp=""

    if [[ ! -d "$script_dir/core" || ! -d "$script_dir/web" ]]; then
        msg_info "Remote installation detected. Fetching latest XForwarder repository..."
        local tmp_clone repo_tok
        tmp_clone=$(mktemp -d /tmp/xfwd_install.XXXXXX)
        repo_tok=$(_xfwd_get_repo_token)
        local git_clone_cmd=(git)
        if [[ -n "$repo_tok" ]]; then
            git_clone_cmd+=(-c "http.https://github.com/.extraheader=$(_xfwd_git_basic_header "$repo_tok")")
        fi
        git_clone_cmd+=(clone --depth 1 https://github.com/PouryaDe/XForwarder.git "$tmp_clone")
        if ! GIT_TERMINAL_PROMPT=0 "${git_clone_cmd[@]}"; then
            if command -v curl >/dev/null 2>&1 && command -v tar >/dev/null 2>&1; then
                local curl_inst=(curl -fsSL --connect-timeout 10 --max-time 45)
                local inst_tar_url="https://github.com/PouryaDe/XForwarder/archive/refs/heads/main.tar.gz"
                if [[ -n "$repo_tok" ]]; then
                    # GitHub web archive URLs reject Bearer PATs on private repos; use the REST API tarball endpoint.
                    inst_tar_url="https://api.github.com/repos/PouryaDe/XForwarder/tarball/main"
                    curl_inst+=(-H "Authorization: Bearer $repo_tok" -H "Accept: application/vnd.github+json")
                fi
                if ! "${curl_inst[@]}" "$inst_tar_url" | tar -xz --strip-components=1 -C "$tmp_clone" || [[ ! -d "$tmp_clone/core" || ! -d "$tmp_clone/web" ]]; then
                    rm -rf "$tmp_clone"
                    msg_err "Failed to fetch XForwarder repository."
                    exit 1
                fi
            else
                rm -rf "$tmp_clone"
                msg_err "Failed to fetch XForwarder repository."
                exit 1
            fi
        fi
        script_dir="$tmp_clone"
        cleanup_tmp="$tmp_clone"
    fi

    msg_info "Installing XForwarder into $INSTALL_DIR..."
    mkdir -p "$INSTALL_DIR" "$CONFIG_DIR"
    _xfwd_save_repo_token

    cp -r "$script_dir/core" "$INSTALL_DIR/"
    cp -r "$script_dir/web" "$INSTALL_DIR/"
    [[ -d "$script_dir/scripts" ]] && cp -r "$script_dir/scripts" "$INSTALL_DIR/" && chmod +x "$INSTALL_DIR/scripts/"*.sh 2>/dev/null || true
    [[ -d "$script_dir/tunnels" ]] && cp -r "$script_dir/tunnels" "$INSTALL_DIR/" && find "$INSTALL_DIR/tunnels" -type f -name "*.sh" -exec chmod +x {} + 2>/dev/null || true
    cp "$script_dir/xforwarder.sh" "$INSTALL_DIR/xforwarder.sh.tmp.$$"
    chmod +x "$INSTALL_DIR/xforwarder.sh.tmp.$$"
    mv -f "$INSTALL_DIR/xforwarder.sh.tmp.$$" "$INSTALL_DIR/xforwarder.sh"
    chmod +x "$INSTALL_DIR/core/engine.py" "$INSTALL_DIR/core/web_server.py"

    # Persist commit metadata for in-panel version tracking
    if command -v git >/dev/null 2>&1 && git -C "$script_dir" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        git -C "$script_dir" rev-parse --short HEAD > "$INSTALL_DIR/.commit" 2>/dev/null || true
        git -C "$script_dir" log -1 --format=%cd --date=short > "$INSTALL_DIR/.commit_date" 2>/dev/null || true
        git -C "$script_dir" log -1 --format=%s > "$INSTALL_DIR/.commit_msg" 2>/dev/null || true
    fi

    # Backup pre-existing configurations into $CONFIG_DIR/backups to avoid data loss or phantom re-discovery
    local timestamp
    timestamp=$(date +%Y%m%d_%H%M%S)
    mkdir -p "$CONFIG_DIR/backups"

    if [[ -f /etc/haproxy/haproxy.cfg ]] && ! grep -q "Generated by XForwarder" /etc/haproxy/haproxy.cfg 2>/dev/null; then
        msg_warn "Pre-existing HAProxy configuration found! Backing up to $CONFIG_DIR/backups/haproxy.cfg.bak.$timestamp..."
        cp /etc/haproxy/haproxy.cfg "$CONFIG_DIR/backups/haproxy.cfg.bak.$timestamp"
    fi

    if [[ -f /etc/nginx/nginx.conf ]] && ! grep -q "Generated by XForwarder" /etc/nginx/nginx.conf 2>/dev/null; then
        msg_warn "Pre-existing Nginx configuration found! Backing up to $CONFIG_DIR/backups/nginx.conf.bak.$timestamp..."
        cp /etc/nginx/nginx.conf "$CONFIG_DIR/backups/nginx.conf.bak.$timestamp"
    fi

    # Unlink default Nginx welcome site to prevent it from holding port 80
    rm -f /etc/nginx/sites-enabled/default /etc/nginx/conf.d/default.conf >/dev/null 2>&1 || true

    # Migrate legacy config if exists
    if [[ ! -f "$CONFIG_FILE" && -f "$LEGACY_CONFIG_FILE" ]]; then
        msg_info "Migrating configuration from $LEGACY_CONFIG_FILE to $CONFIG_FILE..."
        cp "$LEGACY_CONFIG_FILE" "$CONFIG_FILE"
    fi

    # Interactive Configuration Wizard (Step 3 & Step 4)
    if [[ ! -f "$CONFIG_FILE" ]]; then
        step 3 4 "Network & Web Dashboard Access"

        local default_iface user_iface
        default_iface=$(detect_wan_iface)
        ask user_iface "WAN interface name" "$default_iface"

        local default_port="8090" user_port
        ask user_port "Web management port" "$default_port"

        local default_user="admin" user_name
        ask user_name "Admin username" "$default_user"

        local user_pass=""
        ask_secret user_pass "Admin password"

        local default_secret="xfwd-admin" user_secret
        ask user_secret "Security secret path (URL slug)" "$default_secret"
        user_secret=$(echo "$user_secret" | sed -e 's/^[ \t\/]*//' -e 's/[ \t\/]*$//')
        user_secret="${user_secret:-xfwd-admin}"

        step 4 4 "HTTPS Certificate & Review"
        local user_ssl_cert="" user_ssl_key="" ssl_idx=1
        ui_choose ssl_idx 1 \
            "Enable HTTPS with existing TLS certificate & key files" \
            "Plain HTTP (default / behind reverse proxy)" || ssl_idx=1
        if (( ssl_idx == 0 )); then
            read_ssl_path user_ssl_cert "SSL certificate path" "/etc/letsencrypt/live/domain/fullchain.pem"
            read_ssl_path user_ssl_key "SSL private key path" "/etc/letsencrypt/live/domain/privkey.pem"
        fi

        card_top "CONFIGURATION SUMMARY"
        card_kv "WAN Interface" "$user_iface"
        card_kv "Web Port" "${user_port}/tcp"
        card_kv "Admin User" "$user_name"
        card_kv "Secret Path" "/${user_secret}/"
        card_kv "HTTPS / TLS" "$([[ -n "$user_ssl_cert" ]] && echo "Enabled" || echo "Disabled (HTTP)")"
        card_end

        if ui_has_input && ! pick_yesno "Write configuration and start XForwarder services?" y; then
            msg_warn "Setup cancelled before writing configuration."
            if [[ -n "$cleanup_tmp" && -d "$cleanup_tmp" ]]; then
                rm -rf "$cleanup_tmp"
            fi
            return 0
        fi

        local pass_hash
        pass_hash=$(python3 -c "import sys, hashlib, secrets; salt = secrets.token_hex(16); derived = hashlib.pbkdf2_hmac('sha256', sys.argv[1].encode('utf-8'), bytes.fromhex(salt), 100000).hex(); print(f'pbkdf2:sha256:100000\${salt}\${derived}')" "$user_pass")

        cat <<EOF > "$CONFIG_FILE"
{
  "wan_interface": "$user_iface",
  "check_interval_seconds": 8,
  "failure_threshold": 3,
  "recovery_threshold": 3,
  "web": {
    "bind_host": "0.0.0.0",
    "port": $user_port,
    "secret_path": "$user_secret",
    "ssl_cert": "$user_ssl_cert",
    "ssl_key": "$user_ssl_key",
    "auth": {
      "username": "$user_name",
      "password_hash": "$pass_hash"
    }
  },
  "rules": []
}
EOF
        msg_ok "Configuration initialized at $CONFIG_FILE"

        # Auto-discover and import pre-existing HAProxy & NFTables port rules if available
        python3 -c "
import sys
sys.path.insert(0, '$INSTALL_DIR')
from core.nftables_parser import import_all_relay_rules_into_config
count, ports, logs = import_all_relay_rules_into_config('$CONFIG_FILE', deactivate_legacy=True)
if count > 0:
    print(f'  \033[38;5;84m✓\033[0m Auto-imported {count} pre-existing relay port rules (HAProxy/NFTables): {ports}')
" 2>/dev/null || true
    fi

    # Install systemd service units
    cp "$script_dir/systemd/xforwarder.service" /etc/systemd/system/
    cp "$script_dir/systemd/xforwarder-web.service" /etc/systemd/system/
    systemctl daemon-reload

    # Disable old legacy services if active
    systemctl stop forward-manager.service forward-manager-web.service >/dev/null 2>&1 || true
    systemctl disable forward-manager.service forward-manager-web.service >/dev/null 2>&1 || true

    # Pre-build DSR conntrack lifecycle synchronizer binary (does not enable/start the service unless opted in)
    prebuild_dsr_ct_sync

    # Enable and start BOTH core daemon and web server 24/7
    systemctl enable --now "$DAEMON_SERVICE"
    systemctl enable --now "$WEB_SERVICE"
    msg_ok "XForwarder Engine & 24/7 Web Server started."

    # Symlink CLI (both xforwarder/xfwd and legacy forward-manager/fwdman)
    ln -sf "$INSTALL_DIR/xforwarder.sh" "$BIN_LINK"
    ln -sf "$INSTALL_DIR/xforwarder.sh" "$SHORT_LINK"
    ln -sf "$INSTALL_DIR/xforwarder.sh" "$LEGACY_BIN_LINK"
    ln -sf "$INSTALL_DIR/xforwarder.sh" "$LEGACY_SHORT_LINK"

    if [[ -n "$cleanup_tmp" && -d "$cleanup_tmp" ]]; then
        rm -rf "$cleanup_tmp"
    fi

    msg_ok "CLI commands ready: xforwarder / xfwd (aliases: forward-manager, fwdman)"
    show_web_access_info
}

prebuild_dsr_ct_sync() {
    # Pre-compile optional DSR conntrack synchronizer binary so enabling it later in Web UI needs zero extra setup.
    if ! command -v gcc >/dev/null 2>&1; then
        if command -v apt-get >/dev/null 2>&1; then
            msg_info "Installing gcc for DSR conntrack synchronizer..."
            apt_install_safe gcc libc6-dev || true
        elif command -v dnf >/dev/null 2>&1; then
            dnf install -y -q gcc glibc-headers >/dev/null 2>&1 || true
        elif command -v yum >/dev/null 2>&1; then
            yum install -y -q gcc glibc-headers >/dev/null 2>&1 || true
        elif command -v pacman >/dev/null 2>&1; then
            pacman -S --noconfirm --needed gcc >/dev/null 2>&1 || true
        elif command -v apk >/dev/null 2>&1; then
            apk add --no-cache gcc musl-dev >/dev/null 2>&1 || true
        fi
    fi

    if command -v gcc >/dev/null 2>&1 && [[ -f "$INSTALL_DIR/core/dsr_ct_sync.c" ]]; then
        local ct_dir="/usr/local/lib/xfwd-dsr-ct-sync"
        local ct_bin="${ct_dir}/xfwd_dsr_ct_sync"
        local ct_sha="${ct_dir}/xfwd_dsr_ct_sync.sha256"
        local src_sha cur_sha
        src_sha=$(sha256sum "$INSTALL_DIR/core/dsr_ct_sync.c" 2>/dev/null | awk '{print $1}')
        cur_sha=$(cat "$ct_sha" 2>/dev/null || true)
        if [[ ! -x "$ct_bin" || "$src_sha" != "$cur_sha" ]]; then
            mkdir -p "$ct_dir"
            if gcc -O2 -Wall -Wextra -Werror "$INSTALL_DIR/core/dsr_ct_sync.c" -o "${ct_bin}.tmp.$$" >/dev/null 2>&1; then
                chmod 755 "${ct_bin}.tmp.$$"
                mv -f "${ct_bin}.tmp.$$" "$ct_bin"
                printf '%s\n' "$src_sha" > "${ct_sha}.tmp.$$"
                mv -f "${ct_sha}.tmp.$$" "$ct_sha"
            else
                rm -f "${ct_bin}.tmp.$$" 2>/dev/null || true
            fi
        fi
    fi
}

xfwd_load_saved_update_transport() {
    # Populate XFWD_UPDATE_* env vars from config.json when not explicitly supplied by caller
    if [[ -n "${XFWD_UPDATE_MODE:-}" ]]; then
        return 0
    fi
    local cfg_file
    cfg_file=$(resolve_active_config)
    if [[ ! -f "$cfg_file" ]] || ! command -v python3 >/dev/null 2>&1; then
        XFWD_UPDATE_MODE="auto"
        return 0
    fi
    local parsed
    parsed=$(python3 - "$cfg_file" <<'PYEOF' 2>/dev/null || true
import json, shlex, sys
try:
    with open(sys.argv[1], "r", encoding="utf-8") as f:
        su = (json.load(f) or {}).get("system_update") or {}
    print("XFWD_UPDATE_MODE=" + shlex.quote(str(su.get("transport_mode", "auto") or "auto")))
    print("XFWD_UPDATE_IFACE=" + shlex.quote(str(su.get("tunnel_iface", "") or "")))
    print("XFWD_UPDATE_PROXY=" + shlex.quote(str(su.get("proxy_url", "") or "")))
    print("XFWD_UPDATE_MIRROR=" + shlex.quote(str(su.get("mirror_url", "") or "")))
except Exception:
    pass
PYEOF
)
    if [[ -n "$parsed" ]]; then
        eval "$parsed"
    fi
    XFWD_UPDATE_MODE="${XFWD_UPDATE_MODE:-auto}"
}

xfwd_is_public_ipv4() {
    local ip="$1"
    [[ "$ip" =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$ ]] || return 1
    local o1="${BASH_REMATCH[1]}" o2="${BASH_REMATCH[2]}" o3="${BASH_REMATCH[3]}" o4="${BASH_REMATCH[4]}"
    (( o1 <= 255 && o2 <= 255 && o3 <= 255 && o4 <= 255 )) || return 1
    (( o1 == 0 || o1 == 10 || o1 == 127 || o1 >= 224 )) && return 1
    (( o1 == 172 && o2 >= 16 && o2 <= 31 )) && return 1
    (( o1 == 192 && o2 == 168 )) && return 1
    (( o1 == 169 && o2 == 254 )) && return 1
    (( o1 == 100 && o2 >= 64 && o2 <= 127 )) && return 1
    return 0
}

xfwd_run_with_timeout() {
    local secs="$1"
    shift
    if command -v timeout >/dev/null 2>&1; then
        timeout "$secs" "$@"
    else
        "$@"
    fi
}

xfwd_try_fetch_repo() {
    local dest_dir="$1"
    local mode="$2"
    local target="${3:-}"
    local repo_url="https://github.com/PouryaDe/XForwarder.git"
    local archive_url="https://github.com/PouryaDe/XForwarder/archive/refs/heads/main.tar.gz"

    rm -rf "$dest_dir"
    mkdir -p "$dest_dir"

    export GIT_TERMINAL_PROMPT=0
    export GIT_HTTP_LOW_SPEED_LIMIT=1024
    export GIT_HTTP_LOW_SPEED_TIME=12

    local added_ips=()
    local iface_name=""

    _xfwd_cleanup_temp_routes() {
        local rip
        if [[ -n "$iface_name" && ${#added_ips[@]} -gt 0 ]]; then
            for rip in "${added_ips[@]}"; do
                ip route del "${rip}/32" dev "$iface_name" >/dev/null 2>&1 || true
            done
        fi
        added_ips=()
    }
    trap '_xfwd_cleanup_temp_routes' INT TERM EXIT

    if [[ "$mode" == "iface" ]]; then
        if [[ ! "$target" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}$ ]]; then
            msg_warn "Invalid tunnel interface name '$target'."
            return 1
        fi
        iface_name="$target"
        local local_ip="" peer_ip="" addr_line=""
        addr_line=$(ip -o -4 addr show dev "$iface_name" 2>/dev/null | head -n 1 || true)
        if [[ "$addr_line" =~ inet[[:space:]]+([0-9.]+)/ ]]; then
            local_ip="${BASH_REMATCH[1]}"
        fi
        if [[ "$addr_line" =~ peer[[:space:]]+([0-9.]+) ]]; then
            peer_ip="${BASH_REMATCH[1]}"
        fi

        local ip_list=""
        if [[ -f "$INSTALL_DIR/core/service_manager.py" ]] && command -v python3 >/dev/null 2>&1; then
            ip_list=$(python3 "$INSTALL_DIR/core/service_manager.py" --resolve-github-ips 2>/dev/null || true)
        fi
        if [[ -z "$ip_list" ]] && command -v getent >/dev/null 2>&1; then
            ip_list=$(getent ahostsv4 github.com codeload.github.com objects.githubusercontent.com 2>/dev/null | awk '{print $1}' | sort -u || true)
        fi

        local ip_cand
        while IFS= read -r ip_cand; do
            [[ -z "$ip_cand" ]] && continue
            xfwd_is_public_ipv4 "$ip_cand" || continue
            local cur_rt=""
            cur_rt=$(ip -o route get "$ip_cand" 2>/dev/null || true)
            if [[ " $cur_rt " == *" dev $iface_name "* ]]; then
                continue
            fi
            local rt_cmd=(ip route replace "${ip_cand}/32")
            [[ -n "$peer_ip" ]] && rt_cmd+=(via "$peer_ip")
            rt_cmd+=(dev "$iface_name")
            [[ -n "$local_ip" ]] && rt_cmd+=(src "$local_ip")
            if "${rt_cmd[@]}" >/dev/null 2>&1; then
                added_ips+=("$ip_cand")
            elif [[ -n "$peer_ip" ]]; then
                local rt_p2p=(ip route replace "${ip_cand}/32" dev "$iface_name")
                [[ -n "$local_ip" ]] && rt_p2p+=(src "$local_ip")
                "${rt_p2p[@]}" >/dev/null 2>&1 && added_ips+=("$ip_cand") || true
            fi
        done <<< "$ip_list"
    elif [[ "$mode" == "mirror" && -n "$target" ]]; then
        if [[ -f "$INSTALL_DIR/core/service_manager.py" ]] && command -v python3 >/dev/null 2>&1; then
            repo_url=$(python3 "$INSTALL_DIR/core/service_manager.py" --build-mirror-url "$target" 2>/dev/null || echo "$repo_url")
        elif [[ "$target" != *".git" ]]; then
            repo_url="${target%/}/https://github.com/PouryaDe/XForwarder.git"
        else
            repo_url="$target"
        fi
        if [[ "$target" != *".git" ]]; then
            archive_url="${target%/}/https://github.com/PouryaDe/XForwarder/archive/refs/heads/main.tar.gz"
        fi
    fi

    local fetch_ok=1
    local repo_tok
    repo_tok=$(_xfwd_get_repo_token)
    if command -v git >/dev/null 2>&1; then
        local git_cmd=(git)
        if [[ -n "$repo_tok" && "$repo_url" == https://github.com/* ]]; then
            git_cmd+=(-c "http.https://github.com/.extraheader=$(_xfwd_git_basic_header "$repo_tok")")
        fi
        if [[ "$mode" == "proxy" && -n "$target" ]]; then
            git_cmd+=(-c "http.proxy=$target")
        fi
        git_cmd+=(clone --depth 1 "$repo_url" "$dest_dir")
        if xfwd_run_with_timeout 35 "${git_cmd[@]}"; then
            fetch_ok=0
        fi
    fi

    if (( fetch_ok != 0 )) && command -v curl >/dev/null 2>&1 && command -v tar >/dev/null 2>&1; then
        rm -rf "$dest_dir"
        mkdir -p "$dest_dir"
        local curl_cmd=(curl -fsSL --connect-timeout 8 --max-time 35)
        if [[ -n "$repo_tok" && "$archive_url" == https://github.com/* ]]; then
            archive_url="https://api.github.com/repos/PouryaDe/XForwarder/tarball/main"
            curl_cmd+=(-H "Authorization: Bearer $repo_tok" -H "Accept: application/vnd.github+json")
        fi
        if [[ "$mode" == "proxy" && -n "$target" ]]; then
            curl_cmd+=(--proxy "$target")
        elif [[ "$mode" == "iface" && -n "$iface_name" ]]; then
            curl_cmd+=(--interface "$iface_name")
        fi
        if "${curl_cmd[@]}" "$archive_url" | tar -xz --strip-components=1 -C "$dest_dir" 2>/dev/null; then
            if [[ -d "$dest_dir/core" && -d "$dest_dir/web" ]]; then
                fetch_ok=0
            fi
        fi
    fi

    _xfwd_cleanup_temp_routes
    trap - INT TERM EXIT
    return "$fetch_ok"
}

xfwd_fetch_repo_with_fallback() {
    local dest_dir="$1"
    xfwd_load_saved_update_transport

    local mode="${XFWD_UPDATE_MODE:-auto}"
    local iface="${XFWD_UPDATE_IFACE:-}"
    local proxy="${XFWD_UPDATE_PROXY:-}"
    local mirror="${XFWD_UPDATE_MIRROR:-}"

    if [[ "$mode" == "direct" ]]; then
        msg_info "Fetching latest XForwarder release directly from GitHub..."
        xfwd_try_fetch_repo "$dest_dir" "direct" && return 0
        return 1
    elif [[ "$mode" == "iface" && -n "$iface" ]]; then
        msg_info "Fetching latest XForwarder release via tunnel interface '$iface'..."
        xfwd_try_fetch_repo "$dest_dir" "iface" "$iface" && return 0
        return 1
    elif [[ "$mode" == "proxy" && -n "$proxy" ]]; then
        msg_info "Fetching latest XForwarder release via proxy '$proxy'..."
        xfwd_try_fetch_repo "$dest_dir" "proxy" "$proxy" && return 0
        return 1
    elif [[ "$mode" == "mirror" && -n "$mirror" ]]; then
        msg_info "Fetching latest XForwarder release via mirror '$mirror'..."
        xfwd_try_fetch_repo "$dest_dir" "mirror" "$mirror" && return 0
        return 1
    fi

    # Auto mode: Direct -> saved/custom proxy/iface/mirror -> auto-discovered local proxies & UP tunnels
    msg_info "Fetching latest XForwarder release from GitHub..."
    if xfwd_try_fetch_repo "$dest_dir" "direct"; then
        return 0
    fi

    msg_warn "Direct GitHub connection failed or timed out. Scanning active server proxies & tunnels..."
    if [[ -n "$proxy" ]]; then
        msg_info "Trying configured proxy '$proxy'..."
        xfwd_try_fetch_repo "$dest_dir" "proxy" "$proxy" && { msg_ok "Connected via proxy '$proxy'."; return 0; }
    fi
    if [[ -n "$iface" ]]; then
        msg_info "Trying configured tunnel interface '$iface'..."
        xfwd_try_fetch_repo "$dest_dir" "iface" "$iface" && { msg_ok "Connected via tunnel '$iface'."; return 0; }
    fi
    if [[ -n "$mirror" ]]; then
        msg_info "Trying configured GitHub mirror '$mirror'..."
        xfwd_try_fetch_repo "$dest_dir" "mirror" "$mirror" && { msg_ok "Connected via mirror."; return 0; }
    fi

    local svc_mgr=""
    if [[ -f "$INSTALL_DIR/core/service_manager.py" ]]; then
        svc_mgr="$INSTALL_DIR/core/service_manager.py"
    elif [[ -f "$(dirname "$(readlink -f "$0")")/core/service_manager.py" ]]; then
        svc_mgr="$(dirname "$(readlink -f "$0")")/core/service_manager.py"
    fi

    if [[ -n "$svc_mgr" ]] && command -v python3 >/dev/null 2>&1; then
        local candidates
        candidates=$(python3 - "$svc_mgr" <<'PYEOF' 2>/dev/null || true
import importlib.util, sys
spec = importlib.util.spec_from_file_location("sm", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
disc = mod.discover_update_transports()
for p in disc.get("local_proxies", []):
    if p.get("url"):
        print("proxy|" + str(p["url"]))
for t in disc.get("tunnels", []):
    if t.get("usable") and t.get("name"):
        print("iface|" + str(t["name"]))
PYEOF
)
        local line c_mode c_target
        while IFS='|' read -r c_mode c_target; do
            [[ -z "$c_mode" || -z "$c_target" ]] && continue
            if [[ "$c_mode" == "proxy" && "$c_target" == "$proxy" ]]; then continue; fi
            if [[ "$c_mode" == "iface" && "$c_target" == "$iface" ]]; then continue; fi
            msg_info "Trying active $c_mode transport ($c_target)..."
            if xfwd_try_fetch_repo "$dest_dir" "$c_mode" "$c_target"; then
                msg_ok "Fetched update cleanly via $c_mode ($c_target)."
                return 0
            fi
        done <<< "$candidates"
    fi

    return 1
}

update_xforwarder() {
    check_root
    msg_info "Starting XForwarder update & automatic migration..."
    _xfwd_save_repo_token

    local script_dir
    script_dir=$(dirname "$(readlink -f "$0")")
    local cleanup_tmp=""

    # If running from installed location (/opt/xforwarder) or a non-git directory, fetch from GitHub (with tunnel/proxy fallback)
    if [[ "$script_dir" == "$INSTALL_DIR" || ! -d "$script_dir/core" || ! -d "$script_dir/web" ]] || ! (command -v git >/dev/null 2>&1 && git -C "$script_dir" rev-parse --is-inside-work-tree >/dev/null 2>&1); then
        local tmp_clone
        tmp_clone=$(mktemp -d /tmp/xfwd_update.XXXXXX)
        cleanup_tmp="$tmp_clone"
        if ! xfwd_fetch_repo_with_fallback "$tmp_clone"; then
            rm -rf "$tmp_clone" 2>/dev/null || true
            msg_err "Failed to pull updates from GitHub (Direct & active tunnels/proxies unreachable). Configure a working tunnel or proxy in Updates settings."
            return 1
        fi
        script_dir="$tmp_clone"
    else
        msg_info "Checking for remote updates via Git in $script_dir..."
        if git -C "$script_dir" remote >/dev/null 2>&1; then
            xfwd_load_saved_update_transport
            local pull_cmd=(git -C "$script_dir")
            if [[ "${XFWD_UPDATE_MODE:-auto}" == "proxy" && -n "${XFWD_UPDATE_PROXY:-}" ]]; then
                pull_cmd+=(-c "http.proxy=${XFWD_UPDATE_PROXY}")
            fi
            GIT_TERMINAL_PROMPT=0 GIT_HTTP_LOW_SPEED_LIMIT=1024 GIT_HTTP_LOW_SPEED_TIME=12 \
                xfwd_run_with_timeout 30 "${pull_cmd[@]}" pull --rebase origin main >/dev/null 2>&1 \
                || msg_warn "Could not pull updates; proceeding with current source files."
        fi
    fi

    local active_cfg
    active_cfg=$(resolve_active_config)
    local timestamp
    timestamp=$(date +%Y%m%d_%H%M%S)

    # Backup existing configuration to prevent any data loss
    if [[ -f "$active_cfg" ]]; then
        local backup_cfg="${active_cfg}.bak.${timestamp}"
        cp "$active_cfg" "$backup_cfg"
        msg_ok "Configuration safely backed up to $backup_cfg"
    fi

    # Ensure required runtime packages
    ensure_dependencies

    msg_info "Synchronizing core components to $INSTALL_DIR..."
    mkdir -p "$INSTALL_DIR" "$CONFIG_DIR"
    cp -r "$script_dir/core" "$INSTALL_DIR/"
    cp -r "$script_dir/web" "$INSTALL_DIR/"
    [[ -d "$script_dir/scripts" ]] && cp -r "$script_dir/scripts" "$INSTALL_DIR/" && chmod +x "$INSTALL_DIR/scripts/"*.sh 2>/dev/null || true
    [[ -d "$script_dir/tunnels" ]] && cp -r "$script_dir/tunnels" "$INSTALL_DIR/" && find "$INSTALL_DIR/tunnels" -type f -name "*.sh" -exec chmod +x {} + 2>/dev/null || true
    cp "$script_dir/xforwarder.sh" "$INSTALL_DIR/xforwarder.sh.tmp.$$"
    chmod +x "$INSTALL_DIR/xforwarder.sh.tmp.$$"
    mv -f "$INSTALL_DIR/xforwarder.sh.tmp.$$" "$INSTALL_DIR/xforwarder.sh"
    chmod +x "$INSTALL_DIR/core/engine.py" "$INSTALL_DIR/core/web_server.py"

    # Persist commit metadata for in-panel version tracking
    if command -v git >/dev/null 2>&1 && git -C "$script_dir" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        git -C "$script_dir" rev-parse --short HEAD > "$INSTALL_DIR/.commit" 2>/dev/null || true
        git -C "$script_dir" log -1 --format=%cd --date=short > "$INSTALL_DIR/.commit_date" 2>/dev/null || true
        git -C "$script_dir" log -1 --format=%s > "$INSTALL_DIR/.commit_msg" 2>/dev/null || true
    fi

    # Migrate legacy configuration path if applicable
    if [[ ! -f "$CONFIG_FILE" && -f "$LEGACY_CONFIG_FILE" ]]; then
        msg_info "Migrating configuration file from $LEGACY_CONFIG_FILE to $CONFIG_FILE..."
        cp "$LEGACY_CONFIG_FILE" "$CONFIG_FILE"
        active_cfg="$CONFIG_FILE"
    fi

    # Unlink default Nginx welcome site to prevent it from holding port 80
    rm -f /etc/nginx/sites-enabled/default /etc/nginx/conf.d/default.conf >/dev/null 2>&1 || true

    # Execute automated Python schema migration & normalization
    if [[ -f "$active_cfg" ]]; then
        msg_info "Running schema migration on $active_cfg..."
        python3 "$INSTALL_DIR/core/engine.py" --migrate "$active_cfg"
    else
        msg_info "Initializing configuration at $CONFIG_FILE..."
        python3 "$INSTALL_DIR/core/engine.py" --migrate "$CONFIG_FILE"
        active_cfg="$CONFIG_FILE"
    fi

    # Update systemd service units
    if [[ -d "$script_dir/systemd" ]]; then
        cp "$script_dir/systemd/xforwarder.service" /etc/systemd/system/ 2>/dev/null || true
        cp "$script_dir/systemd/xforwarder-web.service" /etc/systemd/system/ 2>/dev/null || true
        systemctl daemon-reload
    fi

    # Disable old legacy services if active
    systemctl stop forward-manager.service forward-manager-web.service >/dev/null 2>&1 || true
    systemctl disable forward-manager.service forward-manager-web.service >/dev/null 2>&1 || true

    # Refresh CLI symlinks
    ln -sf "$INSTALL_DIR/xforwarder.sh" "$BIN_LINK"
    ln -sf "$INSTALL_DIR/xforwarder.sh" "$SHORT_LINK"
    ln -sf "$INSTALL_DIR/xforwarder.sh" "$LEGACY_BIN_LINK"
    ln -sf "$INSTALL_DIR/xforwarder.sh" "$LEGACY_SHORT_LINK"

    if [[ -n "$cleanup_tmp" && -d "$cleanup_tmp" ]]; then
        rm -rf "$cleanup_tmp"
    fi

    # Pre-install build tools & pre-compile DSR conntrack synchronizer binary (service remains off by default unless enabled in UI/config)
    prebuild_dsr_ct_sync

    # Apply latest kernel network tuning & NIC offloads automatically on update
    tune_network

    # Restart services cleanly
    msg_info "Restarting XForwarder services..."
    systemctl restart "$DAEMON_SERVICE" 2>/dev/null || true

    # Restart HAProxy so new LimitNOFILE and zero-copy splice take effect immediately
    if systemctl is-active --quiet haproxy 2>/dev/null; then
        systemctl restart haproxy 2>/dev/null || true
    fi
    if systemctl is-active --quiet nginx 2>/dev/null; then
        systemctl reload nginx 2>/dev/null || true
    fi

    # Verify active daemon status and log successful completion
    sleep 1
    if systemctl is-active --quiet "$DAEMON_SERVICE" 2>/dev/null; then
        msg_ok "XForwarder updated successfully! All services are active and running."
    else
        msg_warn "Services restarted, but status check reported a potential issue. Run: xfwd status"
    fi

    # Smoothly reload/restart web dashboard service
    if systemctl is-active --quiet "$WEB_SERVICE" 2>/dev/null; then
        systemctl restart "$WEB_SERVICE" 2>/dev/null || true
    fi

    UPDATED_CLI=1

    if [[ -n "$cleanup_tmp" && -d "$cleanup_tmp" ]]; then
        rm -rf "$cleanup_tmp"
    fi

    show_web_access_info
}

change_web_port() {
    check_root
    local active_cfg
    active_cfg=$(resolve_active_config)
    if [[ ! -f "$active_cfg" ]]; then
        msg_err "Configuration not found. Please install first."
        return 1
    fi

    ui_header "" "Web Panel Port"
    local current_port new_port
    current_port=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('port', 8090))" 2>/dev/null || echo "8090")

    ask new_port "New web management port" "$current_port"

    if ! [[ "$new_port" =~ ^[0-9]+$ ]] || (( new_port < 1 || new_port > 65535 )); then
        msg_err "Invalid port number. Must be between 1 and 65535."
        return 1
    fi

    python3 - "$active_cfg" "$new_port" << 'PYEOF'
import sys, json, os

cfg_path = sys.argv[1]
port = int(sys.argv[2])

with open(cfg_path, 'r', encoding='utf-8') as f:
    cfg = json.load(f)

if 'web' not in cfg:
    cfg['web'] = {}
cfg['web']['port'] = port

tmp_path = f"{cfg_path}.tmp.{os.getpid()}"
with open(tmp_path, 'w', encoding='utf-8') as f:
    json.dump(cfg, f, indent=2, ensure_ascii=False)
os.replace(tmp_path, cfg_path)
PYEOF

    # Wake core failover engine immediately so any wide port ranges split around the new web port
    if systemctl is-active --quiet "$DAEMON_SERVICE" 2>/dev/null; then
        systemctl kill -s SIGUSR1 "$DAEMON_SERVICE" >/dev/null 2>&1 || true
    fi
    if command -v conntrack >/dev/null 2>&1; then
        conntrack -D -p tcp --dport "$new_port" >/dev/null 2>&1 || true
    fi

    systemctl restart "$WEB_SERVICE"
    msg_ok "Web management port updated to $new_port. Service restarted."
    show_web_access_info
}

change_web_username() {
    check_root
    local active_cfg
    active_cfg=$(resolve_active_config)
    if [[ ! -f "$active_cfg" ]]; then
        msg_err "Configuration not found. Please install first."
        return 1
    fi

    ui_header "" "Admin Username"
    local current_user new_user
    current_user=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('auth', {}).get('username', 'admin'))" 2>/dev/null || echo "admin")

    ask new_user "New admin username" "$current_user"
    new_user=$(echo "$new_user" | tr -d '[:space:]')

    if [[ -z "$new_user" ]]; then
        msg_err "Username cannot be empty."
        return 1
    fi

    python3 - "$active_cfg" "$new_user" << 'PYEOF'
import sys, json, os

cfg_path = sys.argv[1]
user = sys.argv[2]

with open(cfg_path, 'r', encoding='utf-8') as f:
    cfg = json.load(f)

if 'web' not in cfg:
    cfg['web'] = {}
if 'auth' not in cfg['web']:
    cfg['web']['auth'] = {}
cfg['web']['auth']['username'] = user

tmp_path = f"{cfg_path}.tmp.{os.getpid()}"
with open(tmp_path, 'w', encoding='utf-8') as f:
    json.dump(cfg, f, indent=2, ensure_ascii=False)
os.replace(tmp_path, cfg_path)
PYEOF

    systemctl restart "$WEB_SERVICE"
    msg_ok "Admin username updated to '$new_user'. Service restarted."
    show_web_access_info
}

change_web_password() {
    check_root
    local active_cfg
    active_cfg=$(resolve_active_config)
    if [[ ! -f "$active_cfg" ]]; then
        msg_err "Configuration not found. Please install first."
        return 1
    fi

    ui_header "" "Admin Password"
    local new_pass=""
    ask_secret new_pass "New admin password"

    python3 - "$active_cfg" "$new_pass" << 'PYEOF'
import sys, json, hashlib, secrets, os

cfg_path = sys.argv[1]
password = sys.argv[2]

with open(cfg_path, 'r', encoding='utf-8') as f:
    cfg = json.load(f)

if 'web' not in cfg:
    cfg['web'] = {}
if 'auth' not in cfg['web']:
    cfg['web']['auth'] = {}

salt = secrets.token_hex(16)
derived = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), bytes.fromhex(salt), 100000).hex()
cfg['web']['auth']['password_hash'] = f"pbkdf2:sha256:100000${salt}${derived}"

tmp_path = f"{cfg_path}.tmp.{os.getpid()}"
with open(tmp_path, 'w', encoding='utf-8') as f:
    json.dump(cfg, f, indent=2, ensure_ascii=False)
os.replace(tmp_path, cfg_path)
PYEOF

    systemctl restart "$WEB_SERVICE"
    msg_ok "Admin password updated successfully. Service restarted."
}

change_web_secret_path() {
    check_root
    local active_cfg
    active_cfg=$(resolve_active_config)
    if [[ ! -f "$active_cfg" ]]; then
        msg_err "Configuration not found. Please install first."
        return 1
    fi

    ui_header "" "Security URL Slug"
    local current_secret new_secret
    current_secret=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('secret_path', 'xfwd-admin'))" 2>/dev/null || echo "xfwd-admin")

    ask new_secret "New security path (e.g. xfwd-admin, panel)" "$current_secret"
    new_secret=$(echo "$new_secret" | sed -e 's/^[ \t\/]*//' -e 's/[ \t\/]*$//')
    new_secret="${new_secret:-xfwd-admin}"

    python3 - "$active_cfg" "$new_secret" << 'PYEOF'
import sys, json, os

cfg_path = sys.argv[1]
secret = sys.argv[2].strip().strip('/')

with open(cfg_path, 'r', encoding='utf-8') as f:
    cfg = json.load(f)

if 'web' not in cfg:
    cfg['web'] = {}
cfg['web']['secret_path'] = secret

tmp_path = f"{cfg_path}.tmp.{os.getpid()}"
with open(tmp_path, 'w', encoding='utf-8') as f:
    json.dump(cfg, f, indent=2, ensure_ascii=False)
os.replace(tmp_path, cfg_path)
PYEOF

    systemctl restart "$WEB_SERVICE"
    msg_ok "Security path updated to '/$new_secret/'. Service restarted."
    show_web_access_info
}

change_web_ssl() {
    check_root
    local active_cfg
    active_cfg=$(resolve_active_config)
    if [[ ! -f "$active_cfg" ]]; then
        msg_err "Configuration not found. Please install first."
        return 1
    fi

    ui_header "" "HTTPS / TLS Certificates"
    local current_cert current_key
    current_cert=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('ssl_cert', ''))" 2>/dev/null || echo "")
    current_key=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('ssl_key', ''))" 2>/dev/null || echo "")

    section "TLS CERTIFICATE PATHS"
    msg_info "Provide paths to your certificate (fullchain.pem) and private key (privkey.pem)."

    local new_cert new_key
    read_ssl_path new_cert "SSL certificate file path" "${current_cert:-/etc/letsencrypt/live/domain/fullchain.pem}"
    read_ssl_path new_key "SSL private key file path" "${current_key:-/etc/letsencrypt/live/domain/privkey.pem}"

    python3 - "$active_cfg" "$new_cert" "$new_key" << 'PYEOF'
import sys, json, os

cfg_path = sys.argv[1]
cert = sys.argv[2].strip()
key = sys.argv[3].strip()

with open(cfg_path, 'r', encoding='utf-8') as f:
    cfg = json.load(f)

if 'web' not in cfg:
    cfg['web'] = {}
cfg['web']['ssl_cert'] = cert
cfg['web']['ssl_key'] = key

tmp_path = f"{cfg_path}.tmp.{os.getpid()}"
with open(tmp_path, 'w', encoding='utf-8') as f:
    json.dump(cfg, f, indent=2, ensure_ascii=False)
os.replace(tmp_path, cfg_path)
PYEOF

    systemctl restart "$WEB_SERVICE"
    msg_ok "SSL/TLS certificates configured successfully. Web service restarted."
    show_web_access_info
}

disable_web_ssl() {
    check_root
    local active_cfg
    active_cfg=$(resolve_active_config)
    if [[ ! -f "$active_cfg" ]]; then
        msg_err "Configuration not found. Please install first."
        return 1
    fi

    python3 - "$active_cfg" << 'PYEOF'
import sys, json, os

cfg_path = sys.argv[1]
with open(cfg_path, 'r', encoding='utf-8') as f:
    cfg = json.load(f)

if 'web' in cfg:
    cfg['web']['ssl_cert'] = ""
    cfg['web']['ssl_key'] = ""

tmp_path = f"{cfg_path}.tmp.{os.getpid()}"
with open(tmp_path, 'w', encoding='utf-8') as f:
    json.dump(cfg, f, indent=2, ensure_ascii=False)
os.replace(tmp_path, cfg_path)
PYEOF

    systemctl restart "$WEB_SERVICE"
    msg_ok "SSL/TLS disabled. Web panel reverted to HTTP."
    show_web_access_info
}

change_all_web_settings() {
    check_root
    local active_cfg
    active_cfg=$(resolve_active_config)
    if [[ ! -f "$active_cfg" ]]; then
        msg_err "Configuration not found. Please install first."
        return 1
    fi

    ui_header "" "Web Panel Setup Wizard"
    local current_port current_user current_secret current_cert current_key
    current_port=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('port', 8090))" 2>/dev/null || echo "8090")
    current_user=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('auth', {}).get('username', 'admin'))" 2>/dev/null || echo "admin")
    current_secret=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('secret_path', 'xfwd-admin'))" 2>/dev/null || echo "xfwd-admin")
    current_cert=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('ssl_cert', ''))" 2>/dev/null || echo "")
    current_key=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('ssl_key', ''))" 2>/dev/null || echo "")

    local new_port new_user new_pass="" new_secret
    ask new_port "Web management port" "$current_port"
    if ! [[ "$new_port" =~ ^[0-9]+$ ]] || (( new_port < 1 || new_port > 65535 )); then
        msg_err "Invalid port number. Must be between 1 and 65535."
        return 1
    fi

    ask new_user "Admin username" "$current_user"
    new_user=$(echo "$new_user" | tr -d '[:space:]')
    if [[ -z "$new_user" ]]; then
        msg_err "Username cannot be empty."
        return 1
    fi

    ask_secret new_pass "Admin password"

    ask new_secret "Security secret path" "$current_secret"
    new_secret=$(echo "$new_secret" | sed -e 's/^[ \t\/]*//' -e 's/[ \t\/]*$//')
    new_secret="${new_secret:-xfwd-admin}"

    local new_cert="$current_cert"
    local new_key="$current_key"
    if pick_yesno "Configure SSL/TLS (HTTPS) certificates?" n; then
        read_ssl_path new_cert "SSL certificate path" "${current_cert:-/etc/letsencrypt/live/domain/fullchain.pem}"
        read_ssl_path new_key "SSL private key path" "${current_key:-/etc/letsencrypt/live/domain/privkey.pem}"
    fi

    python3 - "$active_cfg" "$new_port" "$new_user" "$new_pass" "$new_secret" "$new_cert" "$new_key" << 'PYEOF'
import sys, json, hashlib, secrets, os

cfg_path = sys.argv[1]
port = int(sys.argv[2])
user = sys.argv[3]
password = sys.argv[4]
secret = sys.argv[5].strip().strip('/')
cert = sys.argv[6].strip()
key = sys.argv[7].strip()

with open(cfg_path, 'r', encoding='utf-8') as f:
    cfg = json.load(f)

if 'web' not in cfg:
    cfg['web'] = {}
cfg['web']['port'] = port
cfg['web']['secret_path'] = secret
cfg['web']['ssl_cert'] = cert
cfg['web']['ssl_key'] = key
if 'auth' not in cfg['web']:
    cfg['web']['auth'] = {}
cfg['web']['auth']['username'] = user

salt = secrets.token_hex(16)
derived = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), bytes.fromhex(salt), 100000).hex()
cfg['web']['auth']['password_hash'] = f"pbkdf2:sha256:100000${salt}${derived}"

tmp_path = f"{cfg_path}.tmp.{os.getpid()}"
with open(tmp_path, 'w', encoding='utf-8') as f:
    json.dump(cfg, f, indent=2, ensure_ascii=False)
os.replace(tmp_path, cfg_path)
PYEOF

    if systemctl is-active --quiet "$DAEMON_SERVICE" 2>/dev/null; then
        systemctl kill -s SIGUSR1 "$DAEMON_SERVICE" >/dev/null 2>&1 || true
    fi
    if command -v conntrack >/dev/null 2>&1; then
        conntrack -D -p tcp --dport "$new_port" >/dev/null 2>&1 || true
    fi

    systemctl restart "$WEB_SERVICE"
    msg_ok "All Web settings updated successfully. Service restarted."
    show_web_access_info
}

modify_web_settings_menu() {
    check_root
    local active_cfg
    active_cfg=$(resolve_active_config)
    if [[ ! -f "$active_cfg" ]]; then
        msg_err "Configuration not found. Please install first."
        return 1
    fi

    local current_port current_user current_secret current_cert current_key current_ssl_status
    current_port=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('port', 8090))" 2>/dev/null || echo "8090")
    current_user=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('auth', {}).get('username', 'admin'))" 2>/dev/null || echo "admin")
    current_secret=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('secret_path', 'xfwd-admin'))" 2>/dev/null || echo "xfwd-admin")
    current_cert=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('ssl_cert', ''))" 2>/dev/null || echo "")
    current_key=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('ssl_key', ''))" 2>/dev/null || echo "")

    if [[ -n "$current_cert" && -n "$current_key" ]]; then
        current_ssl_status="Enabled (HTTPS)"
    else
        current_ssl_status="Disabled (HTTP)"
    fi

    ui_header "" "Web Panel Settings"
    card_top "CURRENT WEB SETTINGS"
    card_kv "Port" "${current_port}/tcp"
    card_kv "Username" "$current_user"
    card_kv "Security Path" "/${current_secret:-}/"
    card_kv "SSL / TLS" "$current_ssl_status"
    if [[ -n "$current_cert" ]]; then
        card_kv "SSL Cert" "$current_cert"
        card_kv "SSL Key" "$current_key"
    fi
    card_end
    echo

    local web_idx=0
    ui_choose web_idx 0 \
        "Change Web Port" \
        "Change Admin Username" \
        "Change Admin Password" \
        "Change Security Path (URL Slug)" \
        "Configure SSL/TLS Certificates (HTTPS)" \
        "Disable SSL/TLS (Revert to HTTP)" \
        "Run Full Web Settings Wizard" \
        "Back to Main Menu" || return 0

    case "$web_idx" in
        0) change_web_port ;;
        1) change_web_username ;;
        2) change_web_password ;;
        3) change_web_secret_path ;;
        4) change_web_ssl ;;
        5) disable_web_ssl ;;
        6) change_all_web_settings ;;
        7) return 0 ;;
    esac
}

change_password() {
    change_web_password
}

show_web_access_info() {
    local active_cfg
    active_cfg=$(resolve_active_config)
    if [[ ! -f "$active_cfg" ]]; then
        msg_err "Configuration file not found. Run: xforwarder install"
        return 1
    fi

    local port username secret_path wan_ip cert key scheme
    port=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('port', 8090))" 2>/dev/null || echo "8090")
    username=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('auth', {}).get('username', 'admin'))" 2>/dev/null || echo "admin")
    secret_path=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('secret_path', 'xfwd-admin'))" 2>/dev/null || echo "xfwd-admin")
    secret_path=$(echo "$secret_path" | sed -e 's/^[ \t\/]*//' -e 's/[ \t\/]*$//')
    cert=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('ssl_cert', ''))" 2>/dev/null || echo "")
    key=$(python3 -c "import json; print(json.load(open('$active_cfg')).get('web', {}).get('ssl_key', ''))" 2>/dev/null || echo "")
    wan_ip=$(detect_wan_ip)

    scheme="http"
    if [[ -n "$cert" && -n "$key" ]]; then
        scheme="https"
    fi

    local access_url
    if [[ -n "$secret_path" ]]; then
        access_url="${scheme}://${wan_ip}:${port}/${secret_path}/"
    else
        access_url="${scheme}://${wan_ip}:${port}/"
    fi

    card_top "READY · XForwarder v${SCRIPT_VERSION}"
    card_kv "Username" "$username" "$BOLD"
    card_kv "Port" "${port}/tcp"
    card_kv "Security Path" "/${secret_path:-}/"
    card_kv "SSL / TLS" "$([[ "$scheme" == "https" ]] && echo "Enabled (HTTPS)" || echo "Disabled (HTTP)")"
    card_kv "Status" "Active (24/7 Online)" "$GRN"
    card_sep "Dashboard URL (open in browser)"
    card_copy "$access_url"
    card_sep "Quick guide"
    card_text "Run ${BOLD}xfwd${RST} or ${BOLD}xforwarder${RST} any time for interactive management."
    card_end
}

show_status() {
    check_root
    ui_header "" "Live Relay Status"
    local state_file="/run/xforwarder/state.json"
    if [[ ! -f "$state_file" ]]; then
        state_file="/run/forward-manager/state.json"
    fi

    if [[ ! -f "$state_file" ]]; then
        msg_warn "State file not available yet. Checking systemd services..."
        systemctl status "$DAEMON_SERVICE" "$WEB_SERVICE" --no-pager 2>/dev/null || true
        return 0
    fi

    python3 - "$state_file" << 'PYEOF'
import json, shutil, subprocess, sys

state_file = sys.argv[1]
MINT = "\033[38;2;52;224;161m"
TEAL = "\033[38;5;44m"
GRN  = "\033[38;5;84m"
GRAY = "\033[38;5;245m"
BOLD = "\033[1m"
RST  = "\033[0m"
if not sys.stdout.isatty():
    MINT = TEAL = GRN = GRAY = BOLD = RST = ""

try:
    with open(state_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    cfg = data.get("config", {})
    rt = data.get("runtime", {})
    rules = cfg.get("rules", [])

    nft_ok = "Active" if (shutil.which("nft") and subprocess.run(["nft", "list", "tables"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0) else ("Installed" if shutil.which("nft") else "Missing")
    ha_ok  = "Running" if (shutil.which("haproxy") and subprocess.run(["systemctl", "is-active", "haproxy"], stdout=subprocess.PIPE, text=True).stdout.strip() == "active") else ("Installed" if shutil.which("haproxy") else "Missing")
    ngx_ok = "Running" if (shutil.which("nginx") and subprocess.run(["systemctl", "is-active", "nginx"], stdout=subprocess.PIPE, text=True).stdout.strip() == "active") else ("Installed" if shutil.which("nginx") else "Missing")
    svcs = rt.get("active_services", {})

    print(f"\n  {TEAL}╭─ {BOLD}{MINT}RUNTIME & SYSTEM ENGINES{RST} {TEAL}{'─'*42}{RST}")
    print(f"  {TEAL}│{RST}  {GRAY}{'WAN Interface':18s}{RST} {rt.get('wan_interface', 'unknown')}")
    print(f"  {TEAL}│{RST}  {GRAY}{'Active Routing':18s}{RST} HAProxy: {svcs.get('haproxy')} · Nginx: {svcs.get('nginx')} · NFTables: {svcs.get('nftables')}")
    print(f"  {TEAL}│{RST}  {GRAY}{'System Engines':18s}{RST} NFTables: {nft_ok} · HAProxy: {ha_ok} · Nginx: {ngx_ok}")
    print(f"  {TEAL}│{RST}  {GRAY}{'Rules Configured':18s}{RST} {len(rules)}")
    print(f"  {TEAL}╰{'─'*69}{RST}\n")

    if not rules:
        print(f"  {GRAY}› No port forwarding rules configured yet. Login to the Web UI to add rules.{RST}\n")
    else:
        fmt = "  {:<14} {:<9} {:<11} {:<30} {}"
        print(f"{BOLD}" + fmt.format("PORT / RANGE", "PROTO", "ACTIVE", "CURRENT DESTINATION", "STATE") + f"{RST}")
        print(f"  {GRAY}{'─'*74}{RST}")
        for r in rules:
            p_disp = r.get("port_range") or r.get("port")
            proto = r.get("protocol", "both")
            proto_str = "TCP+UDP" if str(proto).lower() == "both" else str(proto).upper()
            act_prio = r.get("active_priority", 1)
            dest = next((d for d in r.get("destinations", []) if d.get("priority") == act_prio), None)
            if dest:
                d_port = dest.get("port_range") or dest.get("port", p_disp)
                dest_str = f"{dest.get('type')}: {dest.get('target')}:{d_port}"
            else:
                dest_str = "None"
            print(fmt.format(f":{p_disp}", proto_str, f"Priority #{act_prio}", dest_str, f"{GRN}● HEALTHY{RST}"))
        print()
except Exception as e:
    print(f"  Error parsing state: {e}")
PYEOF
}

import_relay_rules() {
    check_root
    ui_header "" "Import Pre-Existing Rules"
    local active_cfg
    active_cfg=$(resolve_active_config)
    msg_info "Scanning for pre-existing HAProxy & NFTables relay rules on this server..."
    python3 -c "
import sys
sys.path.insert(0, '$INSTALL_DIR')
from core.nftables_parser import import_all_relay_rules_into_config
count, ports, logs = import_all_relay_rules_into_config('$active_cfg', deactivate_legacy=True)
for log in logs:
    print(f'   \033[38;5;44m·\033[0m {log}')
if count > 0:
    print(f'  \033[38;5;84m✓\033[0m Successfully imported {count} relay port rule(s) into XForwarder: {ports}')
else:
    print('  \033[38;5;220m!\033[0m No new unimported HAProxy or NFTables forwarding rules found.')
"
    systemctl restart "$DAEMON_SERVICE" "$WEB_SERVICE" >/dev/null 2>&1 || true
    msg_ok "XForwarder services synced with imported rules."
    show_status
}

import_haproxy_rules() {
    import_relay_rules
}

export_config_cli() {
    check_root
    local target_path="${1:-}"
    if [[ -z "$target_path" ]]; then
        local ts
        ts=$(date +%Y%m%d_%H%M%S)
        target_path="./xforwarder-backup-$ts.json"
    fi

    local active_cfg
    active_cfg=$(resolve_active_config)
    export XFWD_CONFIG_PATH="$active_cfg"

    msg_info "Exporting configuration from $active_cfg..."
    python3 -c "
import sys, json, os
target_path = sys.argv[1]
sys.path.insert(0, '$INSTALL_DIR')
from core.web_server import export_config_data
try:
    data = export_config_data()
    out_dir = os.path.dirname(os.path.abspath(target_path))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    tmp_path = f'{target_path}.tmp.{os.getpid()}'
    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, target_path)
    rule_count = len(data.get('rules', []))
    print(f'  \033[38;5;84m✓\033[0m Successfully exported configuration ({rule_count} rules) to {target_path}')
except Exception as e:
    print(f'  \033[38;5;203m✗\033[0m Failed to export configuration: {e}', file=sys.stderr)
    sys.exit(1)
" "$target_path"
}

import_config_cli() {
    check_root
    local file_path="${1:-}"
    local mode="${2:---merge}"

    if [[ -z "$file_path" ]]; then
        ask file_path "Path to backup JSON file to import" ""
    fi

    if [[ ! -f "$file_path" ]]; then
        msg_err "File not found: $file_path"
        return 1
    fi

    local clean_mode="merge"
    if [[ "$mode" == "--replace" || "$mode" == "replace" ]]; then
        clean_mode="replace"
    fi

    local active_cfg
    active_cfg=$(resolve_active_config)
    export XFWD_CONFIG_PATH="$active_cfg"

    msg_info "Importing configuration from $file_path (mode: $clean_mode)..."
    python3 -c "
import sys, json
file_path = sys.argv[1]
import_mode = sys.argv[2]
sys.path.insert(0, '$INSTALL_DIR')
from core.web_server import import_config_data

try:
    with open(file_path, 'r', encoding='utf-8') as f:
        payload = json.load(f)
except Exception as e:
    print(f'  \033[38;5;203m✗\033[0m Failed to read JSON file: {e}', file=sys.stderr)
    sys.exit(1)

ok, err, info = import_config_data(payload, mode=import_mode)
if ok:
    imported_cnt = info.get('imported_count', 0)
    total_cnt = info.get('count', 0)
    backup_file = info.get('backup', '')
    print(f'  \033[38;5;84m✓\033[0m Imported {imported_cnt} rule(s) in {info.get(\"mode\")} mode (total: {total_cnt}).')
    if backup_file:
        print(f'  \033[38;5;44m›\033[0m Pre-restore atomic backup saved to: {backup_file}')
else:
    print(f'  \033[38;5;203m✗\033[0m Import failed: {err}', file=sys.stderr)
    sys.exit(1)
" "$file_path" "$clean_mode" || return 1

    systemctl restart "$DAEMON_SERVICE" "$WEB_SERVICE" >/dev/null 2>&1 || true
    msg_ok "XForwarder services restarted and synced with imported rules."
    show_status
}

backup_restore_menu() {
    ui_header "" "Backup & Restore (JSON)"
    local b_idx=0 dest="" src=""
    ui_choose b_idx 0 \
        "Export configuration to JSON file" \
        "Import configuration (Merge — preserve non-conflicting rules)" \
        "Import configuration (Replace — overwrite all existing rules)" \
        "Back to Main Menu" || return 0

    case "$b_idx" in
        0)
            ask dest "Export file path (blank = timestamped file)" ""
            export_config_cli "$dest"
            ;;
        1)
            ask src "Path to backup JSON file to import" ""
            import_config_cli "$src" "--merge"
            ;;
        2)
            msg_warn "Replace mode will overwrite all existing port forwarding rules!"
            ask src "Path to backup JSON file to import" ""
            if pick_yesno "Proceed with REPLACE mode?" n; then
                import_config_cli "$src" "--replace"
            else
                msg_info "Import cancelled."
            fi
            ;;
        3)
            return 0
            ;;
    esac
}

_resolve_tunnel_script_path() {
    local proto="$1"
    local rel=""
    case "$proto" in
        esp_direct) rel="ESP-Direct/esp-tunnel.sh" ;;
        gre_fou)    rel="GRE-FOU/fou.sh" ;;
        ipip_fou)   rel="IPIP-FOU/ipip-fou.sh" ;;
        tcp_tun)    rel="TCP-TUN/tcptun.sh" ;;
        udp_rotate) rel="UDP-ROTATE/udptun.sh" ;;
        bpf_tun)    rel="BPF-TUN/bpftun.sh" ;;
        *) return 1 ;;
    esac
    local self_dir
    self_dir="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)"
    local cand
    for cand in \
        "$INSTALL_DIR/tunnels/$rel" \
        "/opt/forward-manager/tunnels/$rel" \
        "${self_dir:+$self_dir/tunnels/$rel}" \
        "/opt/xforwarder-tunnels/$rel"; do
        [[ -n "$cand" && -f "$cand" ]] && { echo "$cand"; return 0; }
    done
    return 1
}

_scan_tunnel_proto_ids() {
    local proto="$1" if_prefix="$2" svc_prefix="$3"
    local -n _seen_ref="$4"
    local f base tid
    local -a candidates=(
        /usr/local/bin/"${if_prefix}"[0-9]*-up.sh
        /etc/systemd/system/"${svc_prefix}"-[0-9]*.service
    )
    if [[ "$if_prefix" == "tcptun" ]]; then
        candidates+=(/usr/local/bin/tcptun-up-[0-9]*.sh)
    fi
    for f in "${candidates[@]}"; do
        [[ -e "$f" ]] || continue
        base=$(basename "$f")
        tid=""
        if [[ "$base" =~ ^${if_prefix}([0-9]+)-up\.sh$ ]]; then
            tid="${BASH_REMATCH[1]}"
        elif [[ "$base" =~ ^${svc_prefix}-([0-9]+)\.service$ ]]; then
            tid="${BASH_REMATCH[1]}"
        elif [[ "$if_prefix" == "tcptun" && "$base" =~ ^tcptun-up-([0-9]+)\.sh$ ]]; then
            tid="${BASH_REMATCH[1]}"
        fi
        if [[ -n "$tid" && -z "${_seen_ref["${proto}:${tid}"]:-}" ]]; then
            _seen_ref["${proto}:${tid}"]=1
            echo "${proto}:${tid}:${if_prefix}${tid}"
        fi
    done
}

_collect_local_tunnels() {
    local -A seen=()
    _scan_tunnel_proto_ids "esp_direct" "esp" "esp-tunnel" seen
    if [[ -f /usr/local/bin/esp-up.sh || -f /etc/systemd/system/esp-tunnel-.service ]]; then
        echo "esp_direct:legacy:esp"
    fi
    _scan_tunnel_proto_ids "gre_fou" "gre" "gre-tunnel" seen
    _scan_tunnel_proto_ids "ipip_fou" "ipip" "ipip-tunnel" seen
    _scan_tunnel_proto_ids "tcp_tun" "tcptun" "tcptun-tunnel" seen
    return 0
}

_cleanup_xforwarder_nft_and_dsr() {
    # Only delete XForwarder's isolated tables; never touch unrelated firewall tables
    if command -v nft >/dev/null 2>&1; then
        local fam
        for fam in ip ip6; do
            if nft list table "$fam" xfwd_orchestrator >/dev/null 2>&1; then
                nft delete table "$fam" xfwd_orchestrator >/dev/null 2>&1 || true
            fi
        done
    fi

    if command -v python3 >/dev/null 2>&1 && [[ -f "$INSTALL_DIR/core/firewall.py" ]]; then
        PYTHONPATH="$INSTALL_DIR" python3 -c "from core.firewall import cleanup_dsr_direct_policy_routing; cleanup_dsr_direct_policy_routing()" >/dev/null 2>&1 || true
    fi

    # Sweep any remaining reserved DSR Direct policy slots (prio 12600..12663 / table 42600..42663)
    if command -v ip >/dev/null 2>&1; then
        local line prio tid
        while IFS= read -r line; do
            [[ -z "$line" ]] && continue
            if [[ "$line" =~ ^([0-9]+):.*fwmark[[:space:]]+0x426000([0-9a-fA-F]{2}).*lookup[[:space:]]+([0-9]+) ]]; then
                prio="${BASH_REMATCH[1]}"
                tid="${BASH_REMATCH[3]}"
                if (( prio >= 12600 && prio < 12664 && tid >= 42600 && tid < 42664 )); then
                    ip -4 rule del priority "$prio" >/dev/null 2>&1 || true
                    ip -4 route flush table "$tid" >/dev/null 2>&1 || true
                fi
            fi
        done < <(ip -4 rule show 2>/dev/null || true)
        for (( tid = 42600; tid < 42664; tid++ )); do
            ip -4 route flush table "$tid" >/dev/null 2>&1 || true
        done
    fi
}

_flush_xforwarder_rule_conntrack() {
    local cfg_file="$1"
    command -v conntrack >/dev/null 2>&1 || return 0
    command -v python3 >/dev/null 2>&1 || return 0
    [[ -f "$cfg_file" ]] || return 0

    local port_list
    port_list=$(python3 - "$cfg_file" <<'PYEOF' 2>/dev/null || true
import json, sys
try:
    with open(sys.argv[1], "r", encoding="utf-8") as f:
        cfg = json.load(f) or {}
    ports = set()
    for r in (cfg.get("rules") or []):
        p = r.get("port")
        if isinstance(p, int) and 1 <= p <= 65535 and p != 22:
            ports.add(p)
        pr = str(r.get("port_range") or "").strip()
        if "-" in pr:
            a, b = pr.split("-", 1)
            if a.isdigit() and b.isdigit():
                lo, hi = int(a), int(b)
                if 1 <= lo <= hi <= 65535 and (hi - lo) <= 64:
                    for x in range(lo, hi + 1):
                        if x != 22:
                            ports.add(x)
    for x in sorted(ports):
        print(x)
except Exception:
    pass
PYEOF
)
    local p
    while IFS= read -r p; do
        [[ "$p" =~ ^[0-9]+$ ]] || continue
        conntrack -D -p tcp --dport "$p" >/dev/null 2>&1 || true
        conntrack -D -p udp --dport "$p" >/dev/null 2>&1 || true
    done <<< "$port_list"
}

_cleanup_xforwarder_proxies() {
    # Preserve user-customized proxy configs; only stop/remove XForwarder-generated rules
    local haproxy_managed=0
    if [[ ! -f /etc/haproxy/haproxy.cfg ]] || grep -qE "Generated by (XForwarder|Forward-Manager)|xfwd_standby|/run/haproxy/admin\.sock" /etc/haproxy/haproxy.cfg 2>/dev/null; then
        haproxy_managed=1
    fi
    if (( haproxy_managed )); then
        if command -v systemctl >/dev/null 2>&1; then
            systemctl stop haproxy >/dev/null 2>&1 || true
            systemctl disable haproxy >/dev/null 2>&1 || true
        fi
        rm -f /etc/haproxy/haproxy.cfg 2>/dev/null || true
    else
        msg_warn "Non-XForwarder /etc/haproxy/haproxy.cfg detected; leaving it untouched."
    fi
    rm -f /etc/haproxy/forwarder-udp.conf /run/haproxy/admin.sock 2>/dev/null || true
    rm -f /etc/systemd/system/haproxy.service.d/override.conf 2>/dev/null || true
    rmdir /etc/systemd/system/haproxy.service.d >/dev/null 2>&1 || true

    local nf
    for nf in /etc/nginx/streams-enabled/* /etc/nginx/stream.d/*; do
        [[ -f "$nf" ]] || continue
        if grep -qiE "Generated by (XForwarder|Forward-Manager|XManager)" "$nf" 2>/dev/null; then
            rm -f "$nf"
        fi
    done

    local nginx_managed=0
    if [[ ! -f /etc/nginx/nginx.conf ]] || grep -qE "Generated by (XForwarder|Forward-Manager)" /etc/nginx/nginx.conf 2>/dev/null; then
        nginx_managed=1
    fi
    if (( nginx_managed )); then
        if command -v systemctl >/dev/null 2>&1; then
            systemctl stop nginx >/dev/null 2>&1 || true
            systemctl disable nginx >/dev/null 2>&1 || true
        fi
        rm -f /etc/nginx/nginx.conf 2>/dev/null || true
    else
        msg_warn "Non-XForwarder /etc/nginx/nginx.conf detected; leaving it untouched."
    fi
}

_cleanup_tunnel_failsafe() {
    local svc_prefix="$1" if_prefix="$2" tid="$3" nft_table="$4"
    local id_suffix="-${tid}" ifname="${if_prefix}${tid}"
    if [[ "$tid" == "legacy" ]]; then
        id_suffix="-"
        ifname="$if_prefix"
    fi

    local fou_port=""
    local up_f="/usr/local/bin/${ifname}-up.sh"
    if [[ "$if_prefix" == "gre" || "$if_prefix" == "ipip" ]] && [[ -f "$up_f" ]]; then
        fou_port=$(grep -E '^FOU_PORT=' "$up_f" 2>/dev/null | head -1 | sed -E 's/^FOU_PORT=//; s/[[:space:]]+#.*$//; s/^["'\'']//; s/["'\''][[:space:]]*$//' | tr -d '\r')
    fi

    if command -v systemctl >/dev/null 2>&1; then
        systemctl disable "${svc_prefix}-watchdog${id_suffix}.timer" "${svc_prefix}-watchdog${id_suffix}.service" \
            "${svc_prefix}-keepalive${id_suffix}.service" "${svc_prefix}-tunnel${id_suffix}.service" >/dev/null 2>&1 || true
        systemctl stop "${svc_prefix}-watchdog${id_suffix}.timer" "${svc_prefix}-watchdog${id_suffix}.service" \
            "${svc_prefix}-keepalive${id_suffix}.service" "${svc_prefix}-tunnel${id_suffix}.service" >/dev/null 2>&1 || true
    fi

    if [[ "$if_prefix" == "tcptun" ]]; then
        pkill -9 -f "tcptun.*--ifname ${ifname}([[:space:]]|$)" >/dev/null 2>&1 || true
    else
        pkill -9 -f "${ifname}-watchdog\.sh([[:space:]]|$)" >/dev/null 2>&1 || true
    fi

    if [[ -n "$nft_table" ]] && command -v nft >/dev/null 2>&1; then
        nft delete table ip "$nft_table" >/dev/null 2>&1 || true
    fi
    if [[ "$if_prefix" == "esp" ]] && [[ "$tid" == "legacy" ]] && command -v swanctl >/dev/null 2>&1 && systemctl is-active --quiet strongswan 2>/dev/null; then
        swanctl --terminate --ike "esp-tun-" --timeout 2 >/dev/null 2>&1 || true
        swanctl --unload-conn --name "esp-tun-" >/dev/null 2>&1 || true
    fi

    ip link set dev "$ifname" down >/dev/null 2>&1 || true
    if [[ "$if_prefix" == "gre" || "$if_prefix" == "ipip" ]]; then
        ip tunnel del "$ifname" >/dev/null 2>&1 || true
    fi
    ip link del dev "$ifname" >/dev/null 2>&1 || true

    if [[ "$fou_port" =~ ^[0-9]+$ ]]; then
        local other_using=0 s
        for s in /usr/local/bin/*-up.sh; do
            [[ -f "$s" && "$s" != "$up_f" ]] || continue
            if grep -Eq "^FOU_PORT=[\"']?${fou_port}[\"']?$" "$s" 2>/dev/null; then
                other_using=1
                break
            fi
        done
        (( other_using == 0 )) && ip fou del port "$fou_port" >/dev/null 2>&1 || true
    fi

    rm -f /etc/systemd/system/"${svc_prefix}-tunnel${id_suffix}".service \
          /etc/systemd/system/"${svc_prefix}-keepalive${id_suffix}".service \
          /etc/systemd/system/"${svc_prefix}-watchdog${id_suffix}".service \
          /etc/systemd/system/"${svc_prefix}-watchdog${id_suffix}".timer \
          /usr/local/bin/"${ifname}"-up.sh /usr/local/bin/"${ifname}"-down.sh /usr/local/bin/"${ifname}"-watchdog.sh 2>/dev/null || true
}

_uninstall_detected_tunnels() {
    local -a items=("$@")
    local entry proto tid ifname script_path=""
    local removed_esp=0 removed_gre=0 removed_ipip=0 removed_tcp=0

    for entry in "${items[@]}"; do
        IFS=':' read -r proto tid ifname <<< "$entry"
        [[ -z "$proto" ]] && continue
        # Reject unexpected IDs so glob/path construction stays strictly bounded
        [[ "$tid" =~ ^[0-9]+$ || "$tid" == "legacy" ]] || continue
        msg_info "Removing tunnel ${ifname} (${proto}, id=${tid})..."

        if [[ "$tid" != "legacy" ]] && script_path=$(_resolve_tunnel_script_path "$proto"); then
            bash "$script_path" --non-interactive --action uninstall --id "$tid" >/dev/null 2>&1 || true
        fi

        case "$proto" in
            esp_direct)
                removed_esp=1
                if [[ "$tid" == "legacy" ]]; then
                    _cleanup_tunnel_failsafe "esp" "esp" "legacy" "esp_dsr_"
                    rm -f /etc/swanctl/conf.d/esp-tun-.conf /etc/xmanager-esp/esp.psk /run/xmanager-esp/esp.* 2>/dev/null || true
                else
                    _cleanup_tunnel_failsafe "esp" "esp" "$tid" "esp_dsr_${tid}"
                    rm -f /etc/swanctl/conf.d/esp-tun-"${tid}".conf /etc/xmanager-esp/esp"${tid}".psk /run/xmanager-esp/esp"${tid}".* 2>/dev/null || true
                fi
                ;;
            gre_fou)
                removed_gre=1
                _cleanup_tunnel_failsafe "gre" "gre" "$tid" "fw_gre_${tid}"
                rm -f /run/xmanager-gre/gre"${tid}".* "/tmp/.wd_gre${tid}" 2>/dev/null || true
                ;;
            ipip_fou)
                removed_ipip=1
                _cleanup_tunnel_failsafe "ipip" "ipip" "$tid" "fw_ipip_${tid}"
                rm -f /run/xmanager-ipip/ipip"${tid}".* "/tmp/.wd_ipip${tid}" 2>/dev/null || true
                ;;
            tcp_tun)
                removed_tcp=1
                _cleanup_tunnel_failsafe "tcptun" "tcptun" "$tid" ""
                rm -f /usr/local/bin/tcptun-up-"${tid}".sh /etc/tcptun/tcptun-"${tid}".conf 2>/dev/null || true
                ;;
        esac
    done

    if (( removed_esp )); then
        if [[ ! -d /etc/swanctl/conf.d ]] || ! ls -A /etc/swanctl/conf.d/*.conf >/dev/null 2>&1; then
            rm -f /etc/strongswan.d/xmanager-esp.conf /etc/strongswan.d/xmanager-esp-port.conf 2>/dev/null || true
            systemctl stop strongswan >/dev/null 2>&1 || true
            systemctl disable strongswan >/dev/null 2>&1 || true
        else
            swanctl --load-all >/dev/null 2>&1 || true
        fi
        rm -rf /etc/xmanager-esp /run/xmanager-esp 2>/dev/null || true
    fi
    (( removed_gre )) && rm -rf /run/xmanager-gre 2>/dev/null || true
    (( removed_ipip )) && rm -rf /run/xmanager-ipip 2>/dev/null || true
    if (( removed_tcp )); then
        if [[ ! -d /etc/tcptun ]] || ! ls -A /etc/tcptun/*.conf >/dev/null 2>&1; then
            rm -rf /etc/tcptun /usr/local/bin/tcptun 2>/dev/null || true
        fi
    fi

    rm -f /etc/sysctl.d/90-xmanager-tunnel.conf /etc/sysctl.d/99-xmanager-tunnel.conf \
          /etc/sysctl.d/99-xfwd-rps.conf /etc/udev/rules.d/99-xfwd-rps.rules 2>/dev/null || true
    msg_ok "All selected tunnels removed cleanly."
}

uninstall_xforwarder() {
    check_root
    local auto_yes="${1:-0}"
    local tunnel_mode="${2:-ask}"

    ui_header "" "Uninstall XForwarder"
    card_top "COMPLETE XFORWARDER REMOVAL"
    card_text "This will remove XForwarder and its forwarding rules from this server:"
    card_kv "Services" "xforwarder, xforwarder-web (and legacy forward-manager units)"
    card_kv "Proxy Rules" "HAProxy & Nginx rules/configs generated by XForwarder"
    card_kv "NFTables" "table ip/ip6 xfwd_orchestrator & DSR policy routes"
    card_kv "Files" "/opt/xforwarder, /etc/xforwarder, /run/xforwarder, CLI symlinks"
    card_kv "Packages" "System apt/dnf packages (haproxy, nginx, nftables, etc.) are kept"
    card_end
    echo ""

    if (( auto_yes == 0 )); then
        if ! ui_has_input; then
            msg_err "Non-interactive uninstall requires confirmation. Re-run with: xforwarder uninstall --yes [--with-tunnels|--keep-tunnels]"
            return 1
        fi
        if ! pick_yesno "Are you sure you want to completely uninstall XForwarder from this server?" n; then
            msg_info "Uninstall cancelled."
            return 0
        fi
    fi

    local -a tunnel_items=()
    local -a tunnel_names=()
    local t_entry t_proto t_id t_if
    while IFS= read -r t_entry; do
        [[ -z "$t_entry" ]] && continue
        tunnel_items+=("$t_entry")
        IFS=':' read -r t_proto t_id t_if <<< "$t_entry"
        tunnel_names+=("$t_if")
    done < <(_collect_local_tunnels)

    local remove_tunnels=0
    if [[ "$tunnel_mode" == "with" ]]; then
        remove_tunnels=1
    elif [[ "$tunnel_mode" == "keep" ]]; then
        remove_tunnels=0
    else
        if (( ${#tunnel_items[@]} > 0 )); then
            msg_warn "Detected ${#tunnel_items[@]} tunnel(s) on this server: ${tunnel_names[*]}"
            if ui_has_input; then
                if pick_yesno "Do you also want to delete all tunnels (${tunnel_names[*]})?" n; then
                    remove_tunnels=1
                fi
            else
                msg_info "Non-interactive mode without --with-tunnels: preserving existing tunnels."
            fi
        else
            msg_info "No local tunnels (ESP / GRE-FOU / IPIP-FOU / TCP-TUN) detected."
        fi
    fi

    local active_cfg
    active_cfg=$(resolve_active_config)

    echo ""
    msg_info "Stopping and disabling XForwarder services..."
    systemctl stop xfwd-restart-job.service xforwarder-update.service xfwd-dsr-ct-sync.service \
        "$DAEMON_SERVICE" "$WEB_SERVICE" \
        forward-manager.service forward-manager-web.service >/dev/null 2>&1 || true
    systemctl disable "$DAEMON_SERVICE" "$WEB_SERVICE" xfwd-dsr-ct-sync.service \
        forward-manager.service forward-manager-web.service >/dev/null 2>&1 || true
    rm -f /etc/systemd/system/xforwarder.service \
          /etc/systemd/system/xforwarder-web.service \
          /etc/systemd/system/xfwd-dsr-ct-sync.service \
          /etc/nftables-dsr-ct-sync.nft \
          /etc/systemd/system/forward-manager.service \
          /etc/systemd/system/forward-manager-web.service 2>/dev/null || true
    rm -rf /usr/local/lib/xfwd-dsr-ct-sync /run/xforwarder/dsr_synack_ports.txt 2>/dev/null || true

    msg_info "Removing XForwarder NFTables tables & DSR Direct kernel policy routes..."
    _cleanup_xforwarder_nft_and_dsr
    _flush_xforwarder_rule_conntrack "$active_cfg"

    msg_info "Stopping HAProxy / Nginx and removing XForwarder forwarding rules..."
    _cleanup_xforwarder_proxies

    # Uninstall tunnels BEFORE deleting $INSTALL_DIR so $INSTALL_DIR/tunnels/* scripts remain available
    if (( remove_tunnels == 1 )); then
        if (( ${#tunnel_items[@]} > 0 )); then
            _uninstall_detected_tunnels "${tunnel_items[@]}"
        else
            msg_info "No local tunnels found to remove."
        fi
    elif (( ${#tunnel_items[@]} > 0 )); then
        msg_info "Preserved ${#tunnel_items[@]} existing tunnel(s): ${tunnel_names[*]}"
    fi

    msg_info "Cleaning XForwarder sysctl tuning & limits..."
    rm -f /etc/sysctl.d/99-xforwarder.conf /etc/sysctl.d/99-xforwarder-dsr.conf 2>/dev/null || true
    if [[ -f /etc/security/limits.conf ]]; then
        sed -i '/^# BEGIN XFORWARDER LIMITS$/,/^# END XFORWARDER LIMITS$/d' /etc/security/limits.conf 2>/dev/null || true
    fi
    sysctl --system >/dev/null 2>&1 || true

    msg_info "Removing XForwarder installation, configuration, databases, and CLI commands..."
    rm -f "$BIN_LINK" "$SHORT_LINK" "$LEGACY_BIN_LINK" "$LEGACY_SHORT_LINK" 2>/dev/null || true
    rm -rf "$INSTALL_DIR" /opt/forward-manager /opt/xforwarder-tunnels \
           "$CONFIG_DIR" "$LEGACY_CONFIG_DIR" \
           /run/xforwarder /run/forward-manager 2>/dev/null || true

    systemctl daemon-reload >/dev/null 2>&1 || true
    systemctl reset-failed >/dev/null 2>&1 || true

    UNINSTALLED_CLI=1
    echo ""
    msg_ok "XForwarder and all HAProxy, Nginx, and NFTables rules have been completely removed."
}

show_menu() {
    ui_has_input || { show_status; return 0; }
    MENU_ACTIVE=1
    local choice=0
    while :; do
        ui_header big "Control Menu"
        ui_choose choice "$choice" \
            "Show Web Dashboard Access URL" \
            "Show Live Status & Active Port Routes" \
            "Web Panel Settings (Port, User, Password, Path, SSL)" \
            "Restart XForwarder Services" \
            "View Core Engine Live Logs (Ctrl+C exits)" \
            "Update XForwarder (Auto-Migrate & Preserve Rules)" \
            "Re-install / Run Setup Wizard" \
            "Import Pre-existing Relay Rules (HAProxy & NFTables)" \
            "Backup & Restore (Export / Import JSON)" \
            "Check & Install System Dependencies" \
            "Kernel & Network Optimizer (BBR, Conntrack, ESP/DSR & Reset)" \
            "Uninstall XForwarder (Remove Panel, Rules & Optional Tunnels)" \
            "Exit" || break

        MENU_ACTIVE=0
        UPDATED_CLI=0
        UNINSTALLED_CLI=0
        echo ""
        case "$choice" in
            0) show_web_access_info ;;
            1) show_status ;;
            2) modify_web_settings_menu ;;
            3) check_root && systemctl restart "$DAEMON_SERVICE" "$WEB_SERVICE" && msg_ok "Services restarted." ;;
            4) check_root && journalctl -u "$DAEMON_SERVICE" -f || true ;;
            5) update_xforwarder ;;
            6) install_xforwarder ;;
            7) import_relay_rules ;;
            8) backup_restore_menu ;;
            9) check_root; ensure_dependencies ;;
            10) tune_network_menu ;;
            11) uninstall_xforwarder || true ;;
            12) break ;;
        esac
        if (( UNINSTALLED_CLI )); then
            echo ""
            read -r -p "  Press Enter to exit..." _ <&"$UI_FD" || true
            return 0
        fi
        echo ""
        read -r -p "  Press Enter to return to menu..." _ <&"$UI_FD" || break
        if (( UPDATED_CLI )) && [[ -x "$BIN_LINK" ]]; then
            ui_restore_terminal
            exec "$BIN_LINK"
        fi
        MENU_ACTIVE=1
    done
}

# CLI dispatcher
main() {
case "${1:-}" in
    install)
        install_xforwarder
        ;;
    import|import-rules|import-all|import-haproxy|import-nftables)
        import_relay_rules
        ;;
    update|upgrade)
        shift || true
        while [[ $# -gt 0 ]]; do
            case "${1:-}" in
                --via)
                    via_val="${2:-}"
                    shift 2 || { msg_err "--via requires a value (auto|direct|<iface>|<proxy_url>|<mirror_url>)"; exit 1; }
                    if [[ "$via_val" == "auto" || "$via_val" == "direct" ]]; then
                        export XFWD_UPDATE_MODE="$via_val"
                    elif [[ "$via_val" =~ ^(socks5h|socks5|socks4):// ]]; then
                        export XFWD_UPDATE_MODE="proxy"
                        export XFWD_UPDATE_PROXY="$via_val"
                    elif [[ "$via_val" =~ ^https?:// ]]; then
                        local after_scheme="${via_val#*://}"
                        if [[ "$via_val" == *"github"* || "$via_val" == *"ghproxy"* || "$via_val" == *"mirror"* || "${after_scheme%%/*}" != *:* ]]; then
                            export XFWD_UPDATE_MODE="mirror"
                            export XFWD_UPDATE_MIRROR="$via_val"
                        else
                            export XFWD_UPDATE_MODE="proxy"
                            export XFWD_UPDATE_PROXY="$via_val"
                        fi
                    else
                        export XFWD_UPDATE_MODE="iface"
                        export XFWD_UPDATE_IFACE="$via_val"
                    fi
                    ;;
                *)
                    shift
                    ;;
            esac
        done
        if ! is_installed; then
            ui_header big "Initial Setup"
            msg_warn "XForwarder is not installed on this system. Starting setup wizard..."
            install_xforwarder
        else
            ui_header "" "System Update"
            update_xforwarder
        fi
        ;;
    status)
        if ! is_installed; then
            msg_err "XForwarder is not installed. Please run installation first."
            exit 1
        fi
        show_status
        ;;
    url|web)
        if ! is_installed; then
            msg_err "XForwarder is not installed. Please run installation first."
            exit 1
        fi
        show_web_access_info
        ;;
    port)
        if ! is_installed; then
            msg_err "XForwarder is not installed. Please run installation first."
            exit 1
        fi
        change_web_port
        ;;
    username)
        if ! is_installed; then
            msg_err "XForwarder is not installed. Please run installation first."
            exit 1
        fi
        change_web_username
        ;;
    password)
        if ! is_installed; then
            msg_err "XForwarder is not installed. Please run installation first."
            exit 1
        fi
        change_web_password
        ;;
    path|secret)
        if ! is_installed; then
            msg_err "XForwarder is not installed. Please run installation first."
            exit 1
        fi
        change_web_secret_path
        ;;
    settings|web-config)
        if ! is_installed; then
            msg_err "XForwarder is not installed. Please run installation first."
            exit 1
        fi
        modify_web_settings_menu
        ;;
    restart)
        if ! is_installed; then
            msg_err "XForwarder is not installed. Please run installation first."
            exit 1
        fi
        systemctl restart "$DAEMON_SERVICE" "$WEB_SERVICE"
        msg_ok "XForwarder services restarted."
        ;;
    log|logs)
        if ! is_installed; then
            msg_err "XForwarder is not installed. Please run installation first."
            exit 1
        fi
        journalctl -u "$DAEMON_SERVICE" -f
        ;;
    export|export-config)
        if ! is_installed; then
            msg_err "XForwarder is not installed. Please run installation first."
            exit 1
        fi
        shift
        export_config_cli "${1:-}"
        ;;
    import-config)
        if ! is_installed; then
            msg_err "XForwarder is not installed. Please run installation first."
            exit 1
        fi
        shift
        import_config_cli "$@"
        ;;
    check-deps|install-deps|deps)
        check_root
        ui_header "" "System Dependencies"
        ensure_dependencies
        ;;
    optimize|tune|tune-network)
        check_root
        shift || true
        case "${1:-}" in
            --reset|reset)
                ui_header "" "Kernel & BBR Reset + Tuning"
                tune_network --reset
                ;;
            --status|status)
                ui_header "" "Kernel Optimization Status"
                tune_network --status
                ;;
            *)
                ui_header "" "Kernel & BBR Tuning"
                tune_network --apply
                ;;
        esac
        ;;
    test-spoof|spoof-test)
        shift || true
        if [[ -f "$INSTALL_DIR/scripts/test-dsr-spoof.sh" ]]; then
            bash "$INSTALL_DIR/scripts/test-dsr-spoof.sh" "$@"
        else
            local_script_dir="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)"
            if [[ -n "$local_script_dir" && -f "$local_script_dir/scripts/test-dsr-spoof.sh" ]]; then
                bash "$local_script_dir/scripts/test-dsr-spoof.sh" "$@"
            else
                msg_err "scripts/test-dsr-spoof.sh not found. Run: xforwarder update"
                exit 1
            fi
        fi
        ;;
    uninstall|remove|--uninstall)
        shift || true
        local auto_yes=0 tunnel_mode=""
        if [[ "${YES:-0}" == "1" ]]; then
            auto_yes=1
        fi
        while [[ $# -gt 0 ]]; do
            case "${1:-}" in
                -y|--yes|--force)
                    auto_yes=1
                    shift
                    ;;
                --with-tunnels|--remove-tunnels|--purge-tunnels)
                    if [[ "$tunnel_mode" == "keep" ]]; then
                        msg_err "Cannot combine --with-tunnels and --keep-tunnels."
                        exit 1
                    fi
                    tunnel_mode="with"
                    shift
                    ;;
                --keep-tunnels|--no-tunnels)
                    if [[ "$tunnel_mode" == "with" ]]; then
                        msg_err "Cannot combine --with-tunnels and --keep-tunnels."
                        exit 1
                    fi
                    tunnel_mode="keep"
                    shift
                    ;;
                -h|--help)
                    echo "Usage: xforwarder uninstall [-y|--yes] [--with-tunnels|--keep-tunnels]"
                    exit 0
                    ;;
                *)
                    msg_err "Unknown option for uninstall: $1"
                    echo "Usage: xforwarder uninstall [-y|--yes] [--with-tunnels|--keep-tunnels]"
                    exit 1
                    ;;
            esac
        done
        uninstall_xforwarder "$auto_yes" "${tunnel_mode:-ask}"
        ;;
    "")
        if ! is_installed; then
            install_xforwarder
        else
            show_menu
        fi
        ;;
    *)
        echo "Usage: xforwarder {install|update [--via auto|direct|iface|proxy]|uninstall [-y] [--with-tunnels|--keep-tunnels]|tune|check-deps|status|url|port|username|password|path|settings|export|import-config|restart|logs}"
        exit 1
        ;;
esac
}

main "$@"
