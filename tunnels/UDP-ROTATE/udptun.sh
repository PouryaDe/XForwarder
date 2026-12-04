#!/bin/bash

# ==============================================================================
#  UDP-ROTATE (Rotating-Port Obfuscated L3 TUN-over-UDP) Tunnel Manager
#  Bypasses per-flow / per-5-tuple DPI & byte-cap throttling via rapid
#  ephemeral source-port rotation, dual-socket small-packet racing, and XOR obfs
#  Interface: udptun<ID> | Default Subnet: 10.89.<ID>.0/30
# ==============================================================================

VERSION="1.0.0"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; CYAN='\033[0;36m'; WHITE='\033[1;37m'; BOLD='\033[1m'; NC='\033[0m'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UDPTUN_SRC="${SCRIPT_DIR}/udptun.c"
UDPTUN_BIN="/usr/local/bin/udptun"
SCRIPTS_DIR="/usr/local/bin"
SYSTEMD_DIR="/etc/systemd/system"
CFG_DIR="/etc/udptun"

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

ensure_udptun_binary() {
    if [ ! -f "$UDPTUN_SRC" ]; then
        msg_err "Source file not found: ${UDPTUN_SRC}"
        return 1
    fi
    local src_hash bin_hash_file="${UDPTUN_BIN}.sha256"
    src_hash=$(sha256sum "$UDPTUN_SRC" 2>/dev/null | awk '{print $1}')
    if [ -x "$UDPTUN_BIN" ] && [ -f "$bin_hash_file" ] && [ "$(cat "$bin_hash_file" 2>/dev/null)" = "$src_hash" ]; then
        return 0
    fi
    if ! command -v gcc >/dev/null 2>&1; then
        msg_info "Installing gcc..."
        apt-get update -qq && apt-get install -y -qq gcc >/dev/null 2>&1 || return 1
    fi
    msg_info "Compiling udptun binary..."
    gcc -O3 -Wall -Wextra -o "${UDPTUN_BIN}.tmp" "$UDPTUN_SRC" || return 1
    mv -f "${UDPTUN_BIN}.tmp" "$UDPTUN_BIN"
    chmod +x "$UDPTUN_BIN"
    [ -n "$src_hash" ] && printf '%s\n' "$src_hash" > "$bin_hash_file"
    msg_ok "Compiled ${UDPTUN_BIN}"
    return 0
}

apply_kernel_tuning() {
    sysctl -w net.core.rmem_max=16777216 >/dev/null 2>&1 || true
    sysctl -w net.core.wmem_max=16777216 >/dev/null 2>&1 || true
    sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true
}

cli_udptun_list_json() {
    python3 - <<'PY'
import glob, json, os, re, subprocess
out = []
for cf in sorted(glob.glob("/etc/udptun/udptun-*.conf")):
    m = re.search(r"/udptun-(\d+)\.conf$", cf)
    if not m:
        continue
    tid = int(m.group(1))
    vals = {}
    with open(cf, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip().strip('"').strip("'")
    svc = f"udptun-tunnel-{tid}.service"
    rc = subprocess.run(["systemctl", "is-active", "--quiet", svc]).returncode
    out.append({"id": tid, "ifname": vals.get("IFNAME", f"udptun{tid}"), "active": rc == 0, "config": vals})
print(json.dumps(out))
PY
}

_write_and_start_udptun_service() {
    local TUN_ID="$1" IFNAME="$2" MODE_STR="$3" LOCAL_REAL="$4" REMOTE_REAL="$5" IF_WAN="$6"
    local PORT="$7" ROT_BYTES="$8" ROT_PKTS="$9" ROT_MS="${10}" RACE_SMALL="${11}" OBFS="${12}"
    local LOCAL_SPOOF="${13}" REMOTE_SPOOF="${14}" PSK="${15}" LOCAL_TUN="${16}" REMOTE_TUN="${17}" MTU="${18}" DIRECTION="${19:-direct}"

    ensure_udptun_binary || return 1
    apply_kernel_tuning
    mkdir -p "$CFG_DIR"

    local DO_IN_SPOOF=0 DO_OUT_SPOOF=0
    if [ -n "$LOCAL_SPOOF" ] && [ -n "$REMOTE_SPOOF" ]; then
        [ "$REMOTE_SPOOF" != "$REMOTE_REAL" ] && DO_IN_SPOOF=1
        [ "$LOCAL_SPOOF" != "$LOCAL_REAL" ] && DO_OUT_SPOOF=1
    fi

    local IN_PORT_MATCH="udp dport ${PORT}"
    local OUT_PORT_MATCH="udp sport ${PORT}"
    if [ "$MODE_STR" = "client" ]; then
        IN_PORT_MATCH="udp sport ${PORT}"
        OUT_PORT_MATCH="udp dport ${PORT}"
    fi

    cat <<EOF > "${CFG_DIR}/udptun-${TUN_ID}.conf"
TUN_ID=${TUN_ID}
IFNAME=${IFNAME}
MODE=${MODE_STR}
DIRECTION=${DIRECTION}
LOCAL_REAL=${LOCAL_REAL}
REMOTE_REAL=${REMOTE_REAL}
IF_WAN=${IF_WAN}
PORT=${PORT}
ROTATE_BYTES=${ROT_BYTES}
ROTATE_PKTS=${ROT_PKTS}
ROTATE_MS=${ROT_MS}
RACE_SMALL=${RACE_SMALL}
OBFS=${OBFS}
LOCAL_SPOOF=${LOCAL_SPOOF}
REMOTE_SPOOF=${REMOTE_SPOOF}
PSK=${PSK}
LOCAL_TUN=${LOCAL_TUN}
REMOTE_TUN=${REMOTE_TUN}
MTU=${MTU}
EOF
    chmod 600 "${CFG_DIR}/udptun-${TUN_ID}.conf"

    local UP_SCRIPT="${SCRIPTS_DIR}/udptun-up-${TUN_ID}.sh"
    local DOWN_SCRIPT="${SCRIPTS_DIR}/udptun-down-${TUN_ID}.sh"

    cat <<EOF > "$UP_SCRIPT"
#!/bin/bash
set -e
ip link set dev ${IFNAME} mtu ${MTU} up
ip link set dev ${IFNAME} txqueuelen 5000 >/dev/null 2>&1 || true
[ -n "${IF_WAN}" ] && ip link set dev "${IF_WAN}" txqueuelen 10000 >/dev/null 2>&1 || true
if command -v ethtool >/dev/null 2>&1; then
    ethtool -K ${IFNAME} tso off gso off gro off >/dev/null 2>&1 || true
fi
ip addr replace ${LOCAL_TUN} dev ${IFNAME}
sysctl -w net.ipv4.conf.${IFNAME}.rp_filter=0 >/dev/null 2>&1 || true
if [ "${DO_IN_SPOOF}" -eq 1 ] || [ "${DO_OUT_SPOOF}" -eq 1 ]; then
    if [ "${DO_OUT_SPOOF}" -eq 1 ] && [ -n "${IF_WAN}" ]; then
        ethtool -K "${IF_WAN}" tx off >/dev/null 2>&1 || true
    fi
    IFS= read -r -d '' NFT_SPOOF_RULES <<'NFTEOF' || true
table ip xfwd_udptun_${TUN_ID}_spoof
delete table ip xfwd_udptun_${TUN_ID}_spoof
table ip xfwd_udptun_${TUN_ID}_spoof {
    chain prerouting {
        type filter hook prerouting priority -300; policy accept;
$(if [ "$DO_IN_SPOOF" -eq 1 ]; then
    echo "        ${IN_PORT_MATCH} iifname \"${IF_WAN}\" ip saddr ${REMOTE_SPOOF} ip daddr ${LOCAL_REAL} ip saddr set ${REMOTE_REAL} notrack"
    echo "        ${IN_PORT_MATCH} iifname \"${IF_WAN}\" ip saddr ${REMOTE_REAL} ip daddr ${LOCAL_REAL} notrack"
else
    echo "        ${IN_PORT_MATCH} iifname \"${IF_WAN}\" ip saddr ${REMOTE_REAL} ip daddr ${LOCAL_REAL} notrack"
fi)
    }
    chain output {
        type filter hook output priority -300; policy accept;
        ${OUT_PORT_MATCH} oifname "${IF_WAN}" ip saddr ${LOCAL_REAL} ip daddr ${REMOTE_REAL} notrack
    }
$(if [ "$DO_OUT_SPOOF" -eq 1 ]; then
cat <<POSTEOF
    chain postrouting {
        type filter hook postrouting priority 300; policy accept;
        ${OUT_PORT_MATCH} oifname "${IF_WAN}" ip saddr ${LOCAL_REAL} ip daddr ${REMOTE_REAL} ip saddr set ${LOCAL_SPOOF}
    }
POSTEOF
fi)
}
NFTEOF
    printf '%s\n' "\$NFT_SPOOF_RULES" | nft -c -f -
    printf '%s\n' "\$NFT_SPOOF_RULES" | nft -f -
else
    nft delete table ip xfwd_udptun_${TUN_ID}_spoof 2>/dev/null || true
fi
if [ -f /run/xforwarder/dsr_direct_routes.json ]; then
    XFWD_TID=\$(python3 -c "import json; d=json.load(open('/run/xforwarder/dsr_direct_routes.json')); print(next((s['table_id'] for s in d.get('slots',[]) if s.get('iface')=='${IFNAME}'), ''))" 2>/dev/null || true)
    if [ -n "\$XFWD_TID" ]; then
        ip route replace default dev ${IFNAME} table "\$XFWD_TID" >/dev/null 2>&1 || true
    fi
fi
EOF
    chmod +x "$UP_SCRIPT"

    cat <<EOF > "$DOWN_SCRIPT"
#!/bin/bash
nft delete table ip xfwd_udptun_${TUN_ID}_spoof 2>/dev/null || true
EOF
    chmod +x "$DOWN_SCRIPT"

    local EXEC_CMD="${UDPTUN_BIN} --mode ${MODE_STR} --ifname ${IFNAME} --port ${PORT} --rotate-bytes ${ROT_BYTES} --rotate-pkts ${ROT_PKTS} --rotate-ms ${ROT_MS} --race-small ${RACE_SMALL} --obfs ${OBFS} --psk ${PSK}"
    [ "$MODE_STR" = "client" ] && EXEC_CMD="${EXEC_CMD} --remote ${REMOTE_REAL}"

    cat <<EOF > "${SYSTEMD_DIR}/udptun-tunnel-${TUN_ID}.service"
[Unit]
Description=XForwarder UDP-ROTATE Tunnel (${IFNAME})
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=${EXEC_CMD}
ExecStartPost=/bin/bash -c 'sleep 1 && ${UP_SCRIPT}'
ExecStopPost=-${DOWN_SCRIPT}
Restart=always
RestartSec=2
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
EOF

    systemctl daemon-reload
    systemctl enable "udptun-tunnel-${TUN_ID}.service" >/dev/null 2>&1 || true
    systemctl restart "udptun-tunnel-${TUN_ID}.service" || return 1
    msg_ok "Started udptun-tunnel-${TUN_ID}.service (${IFNAME})"
    return 0
}

cli_udptun_install() {
    local TUN_ID="$1" ROLE="$2" LOCAL_REAL="$3" REMOTE_REAL="$4" PORT="$5"
    local ROT_BYTES="$6" ROT_PKTS="$7" ROT_MS="$8" RACE_SMALL="$9" OBFS="${10}"
    local PSK="${11}" SUBNET_PREFIX="${12}" MTU="${13}" LOCAL_SPOOF="${14}" REMOTE_SPOOF="${15}" IF_WAN="${16}" HALF_SPOOF="${17}" DIRECTION="${18:-direct}"
    DIRECTION=$(echo "$DIRECTION" | tr '[:upper:]' '[:lower:]')
    [ "$DIRECTION" != "reverse" ] && DIRECTION="direct"

    [[ "$TUN_ID" =~ ^[0-9]+$ ]] && [ "$TUN_ID" -ge 1 ] && [ "$TUN_ID" -le 254 ] || { msg_err "Invalid Tunnel ID: ${TUN_ID}"; return 1; }
    [[ "$PORT" =~ ^[0-9]+$ ]] && [ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || { msg_err "Invalid UDP port: ${PORT}"; return 1; }
    [[ "$ROT_BYTES" =~ ^[0-9]+$ ]] && [ "$ROT_BYTES" -ge 1024 ] && [ "$ROT_BYTES" -le 1048576 ] || ROT_BYTES=16384
    [[ "$ROT_PKTS" =~ ^[0-9]+$ ]] && [ "$ROT_PKTS" -ge 2 ] && [ "$ROT_PKTS" -le 1000 ] || ROT_PKTS=20
    [[ "$ROT_MS" =~ ^[0-9]+$ ]] && [ "$ROT_MS" -ge 100 ] && [ "$ROT_MS" -le 60000 ] || ROT_MS=1500
    [ "$RACE_SMALL" = "1" ] || RACE_SMALL=2
    [ "$OBFS" = "none" ] || OBFS="xor"
    validate_ipv4 "$LOCAL_REAL" || { msg_err "Invalid local IP"; return 1; }
    validate_ipv4 "$REMOTE_REAL" || { msg_err "Invalid remote IP"; return 1; }
    [ -z "$IF_WAN" ] && IF_WAN=$(ip route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="dev") print $(i+1)}' | head -n 1)
    [ -z "$SUBNET_PREFIX" ] && SUBNET_PREFIX="10.89.${TUN_ID}"
    [[ "$SUBNET_PREFIX" =~ ^([0-9]{1,3}\.){2}[0-9]{1,3}$ ]] || { msg_err "Invalid subnet prefix: ${SUBNET_PREFIX}"; return 1; }
    [[ "$MTU" =~ ^[0-9]+$ ]] && [ "$MTU" -ge 1200 ] && [ "$MTU" -le 1460 ] || MTU="1400"
    [ -z "$PSK" ] && PSK="xfwd-udptun-${TUN_ID}"
    [[ "$PSK" =~ ^[A-Za-z0-9_-]{4,64}$ ]] || { msg_err "Invalid PSK format (4-64 chars: A-Za-z0-9_-)"; return 1; }

    local IS_IRAN=0
    if [ "$ROLE" = "iran" ] || [ "$ROLE" = "client" ]; then
        IS_IRAN=1
    fi
    if [ "$HALF_SPOOF" = "1" ] && [ -z "$LOCAL_SPOOF" ] && [ -z "$REMOTE_SPOOF" ]; then
        if [ "$IS_IRAN" -eq 1 ]; then
            LOCAL_SPOOF="$LOCAL_REAL"; REMOTE_SPOOF="194.225.152.${TUN_ID}"
        else
            LOCAL_SPOOF="194.225.152.${TUN_ID}"; REMOTE_SPOOF="$REMOTE_REAL"
        fi
    fi
    [ -n "$LOCAL_SPOOF" ] && { validate_ipv4 "$LOCAL_SPOOF" || { msg_err "Invalid local_spoof IPv4"; return 1; }; }
    [ -n "$REMOTE_SPOOF" ] && { validate_ipv4 "$REMOTE_SPOOF" || { msg_err "Invalid remote_spoof IPv4"; return 1; }; }
    if [ -n "$LOCAL_SPOOF" ] || [ -n "$REMOTE_SPOOF" ]; then
        [[ "$IF_WAN" =~ ^[a-zA-Z0-9_.:-]+$ ]] || { msg_err "Invalid WAN interface for Half-Spoof: ${IF_WAN}"; return 1; }
        command -v nft >/dev/null 2>&1 || { msg_err "nftables ('nft') is required for Half-Spoof"; return 1; }
    fi

    local IFNAME="udptun${TUN_ID}" LOCAL_TUN REMOTE_TUN MODE_STR
    if [ "$IS_IRAN" -eq 1 ]; then
        LOCAL_TUN="${SUBNET_PREFIX}.1/30"; REMOTE_TUN="${SUBNET_PREFIX}.2"
        MODE_STR=$([ "$DIRECTION" = "reverse" ] && echo "server" || echo "client")
    else
        LOCAL_TUN="${SUBNET_PREFIX}.2/30"; REMOTE_TUN="${SUBNET_PREFIX}.1"
        MODE_STR=$([ "$DIRECTION" = "reverse" ] && echo "client" || echo "server")
    fi

    _write_and_start_udptun_service \
        "$TUN_ID" "$IFNAME" "$MODE_STR" "$LOCAL_REAL" "$REMOTE_REAL" "$IF_WAN" \
        "$PORT" "$ROT_BYTES" "$ROT_PKTS" "$ROT_MS" "$RACE_SMALL" "$OBFS" \
        "$LOCAL_SPOOF" "$REMOTE_SPOOF" "$PSK" "$LOCAL_TUN" "$REMOTE_TUN" "$MTU" "$DIRECTION"
}

cli_udptun_uninstall() {
    local TUN_ID="$1"
    [[ "$TUN_ID" =~ ^[0-9]+$ ]] || { msg_err "Invalid Tunnel ID"; return 1; }
    systemctl disable "udptun-tunnel-${TUN_ID}.service" 2>/dev/null || true
    systemctl stop "udptun-tunnel-${TUN_ID}.service" 2>/dev/null || true
    pkill -9 -f "udptun.*--ifname udptun${TUN_ID}([[:space:]]|$)" 2>/dev/null || true
    nft delete table ip "xfwd_udptun_${TUN_ID}_spoof" 2>/dev/null || true
    rm -f "${SYSTEMD_DIR}/udptun-tunnel-${TUN_ID}.service" \
          "${SCRIPTS_DIR}/udptun-up-${TUN_ID}.sh" \
          "${SCRIPTS_DIR}/udptun-down-${TUN_ID}.sh" \
          "${CFG_DIR}/udptun-${TUN_ID}.conf"
    ip link set dev "udptun${TUN_ID}" down 2>/dev/null || true
    ip link del "udptun${TUN_ID}" 2>/dev/null || true
    systemctl daemon-reload
    systemctl reset-failed 2>/dev/null || true
    return 0
}

if [ "${1:-}" = "-v" ] || [ "${1:-}" = "--version" ]; then
    echo "UDP-ROTATE Tunnel Manager v${VERSION}"
    exit 0
fi

check_root

if [ $# -gt 0 ]; then
    CLI_ACTION="" CLI_NONINTERACTIVE=0 CLI_JSON=0 CLI_ID="" CLI_ROLE=""
    CLI_LOCAL_IP="" CLI_REMOTE_IP="" CLI_PORT="8450"
    CLI_ROT_BYTES="16384" CLI_ROT_PKTS="20" CLI_ROT_MS="1500"
    CLI_RACE_SMALL="2" CLI_OBFS="xor"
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
            --rotate-bytes) CLI_ROT_BYTES="${2:-16384}"; shift 2 ;;
            --rotate-pkts) CLI_ROT_PKTS="${2:-20}"; shift 2 ;;
            --rotate-ms) CLI_ROT_MS="${2:-1500}"; shift 2 ;;
            --race-small) CLI_RACE_SMALL="${2:-2}"; shift 2 ;;
            --obfs) CLI_OBFS="${2:-xor}"; shift 2 ;;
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
        list) cli_udptun_list_json; exit 0 ;;
        install)
            cli_udptun_install "$CLI_ID" "$CLI_ROLE" "$CLI_LOCAL_IP" "$CLI_REMOTE_IP" "$CLI_PORT" \
                "$CLI_ROT_BYTES" "$CLI_ROT_PKTS" "$CLI_ROT_MS" "$CLI_RACE_SMALL" "$CLI_OBFS" \
                "$CLI_PSK" "$CLI_SUBNET" "$CLI_MTU" "$CLI_LOCAL_SPOOF" "$CLI_REMOTE_SPOOF" "$CLI_WAN" "$CLI_HALF_SPOOF" "$CLI_DIRECTION"
            rc=$?
            [ "$CLI_JSON" -eq 1 ] && [ $rc -eq 0 ] && cli_udptun_list_json
            exit $rc ;;
        uninstall) cli_udptun_uninstall "$CLI_ID"; exit $? ;;
        start) [[ "$CLI_ID" =~ ^[0-9]+$ ]] || exit 1; systemctl start "udptun-tunnel-${CLI_ID}.service"; exit $? ;;
        stop) [[ "$CLI_ID" =~ ^[0-9]+$ ]] || exit 1; systemctl stop "udptun-tunnel-${CLI_ID}.service"; exit $? ;;
        restart) [[ "$CLI_ID" =~ ^[0-9]+$ ]] || exit 1; systemctl restart "udptun-tunnel-${CLI_ID}.service"; exit $? ;;
        optimize)
            ensure_udptun_binary || exit 1
            apply_kernel_tuning
            if [[ "$CLI_ID" =~ ^[0-9]+$ ]] && systemctl is-active --quiet "udptun-tunnel-${CLI_ID}.service" 2>/dev/null; then
                systemctl restart "udptun-tunnel-${CLI_ID}.service" || true
            fi
            exit 0 ;;
        *) msg_err "Unsupported --action '${CLI_ACTION}'"; exit 2 ;;
    esac
fi

echo "Use --non-interactive --action install|uninstall|start|stop|restart|list"
exit 0
