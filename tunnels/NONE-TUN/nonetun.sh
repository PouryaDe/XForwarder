#!/usr/bin/env bash
# XForwarder NONE-TUN Manager (Raw IPX + Symmetric Spoof + Multi-Queue TUN)
# Zero-overhead raw IPX carrier (tcp/udp/icmp) with optional AES-256-GCM sealing.
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BIN_PATH="/usr/local/bin/nonetunnel"
SRC_HASH_FILE="/usr/local/bin/.nonetunnel.sha256"
CONF_DIR="/etc/nonetun"
SECRETS_DIR="/etc/nonetun/secrets"

NON_INTERACTIVE=0
ACTION="menu"
TUNNEL_ID="1"
ROLE=""
DIRECTION="direct"
LOCAL_REAL=""
REMOTE_REAL=""
IF_WAN=""
SUBNET_PREFIX=""
MTU="1320"
PORT="443"
IPX_PROFILE="tcp"
HEALTH_PORT="53"
ENCRYPT="0"
ALGORITHM="aes-256-gcm"
TPACKET_PROFILE="balanced"
PSK=""
LOCAL_SPOOF=""
REMOTE_SPOOF=""
WORKERS="0"
BUILD_FROM_SOURCE=0

log_info() { printf '[INFO] %s\n' "$*"; }
log_ok()   { printf '[OK] %s\n' "$*"; }
log_warn() { printf '[WARN] %s\n' "$*"; }
log_err()  { printf '[ERR] %s\n' "$*" >&2; }

require_root() {
    if [ "${EUID:-$(id -u)}" -ne 0 ]; then
        log_err "This script must be run as root."
        exit 1
    fi
}

detect_wan_iface() {
    ip -4 route show default 2>/dev/null | awk '/default/ {for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1); exit}}' || true
}

detect_wan_ip() {
    local ifn="${1:-}"
    if [ -n "$ifn" ]; then
        ip -4 -o addr show dev "$ifn" scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n1 || true
    else
        ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n1 || true
    fi
}

toml_escape() {
    printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'
}

validate_ipv4() {
    local ip="$1"
    python3 - "$ip" <<'PY'
import ipaddress, sys
try:
    ipaddress.IPv4Address(sys.argv[1].strip())
except Exception:
    sys.exit(1)
PY
}

validate_inputs() {
    if ! [[ "$TUNNEL_ID" =~ ^[0-9]+$ ]] || [ "$TUNNEL_ID" -lt 1 ] || [ "$TUNNEL_ID" -gt 254 ]; then
        log_err "Tunnel ID must be an integer between 1 and 254."
        exit 1
    fi
    if ! [[ "$PORT" =~ ^[0-9]+$ ]] || [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
        log_err "Port must be an integer between 1 and 65535."
        exit 1
    fi
    if ! [[ "$HEALTH_PORT" =~ ^[0-9]+$ ]] || [ "$HEALTH_PORT" -lt 0 ] || [ "$HEALTH_PORT" -gt 65535 ]; then
        log_err "Health port must be an integer between 0 and 65535."
        exit 1
    fi
    if ! [[ "$MTU" =~ ^[0-9]+$ ]] || [ "$MTU" -lt 576 ] || [ "$MTU" -gt 1500 ]; then
        log_err "MTU must be an integer between 576 and 1500."
        exit 1
    fi
    if [ "$DIRECTION" != "direct" ] && [ "$DIRECTION" != "reverse" ]; then
        log_err "Direction must be 'direct' or 'reverse'."
        exit 1
    fi
    if ! [[ "$IPX_PROFILE" =~ ^(tcp|udp|icmp|ipip|gre|bip)$ ]]; then
        log_err "Invalid IPX profile '$IPX_PROFILE' (must be tcp, udp, icmp, ipip, gre, or bip)."
        exit 1
    fi
    if ! [[ "$ALGORITHM" =~ ^(aes-256-gcm|aes-128-gcm|chacha20-poly1305)$ ]]; then
        log_err "Invalid encryption algorithm '$ALGORITHM' (must be aes-256-gcm, aes-128-gcm, or chacha20-poly1305)."
        exit 1
    fi
    if ! [[ "$TPACKET_PROFILE" =~ ^(lowlatency|balanced|fast|capture)$ ]]; then
        log_err "Invalid TPACKET profile '$TPACKET_PROFILE' (must be lowlatency, balanced, fast, or capture)."
        exit 1
    fi
    if ! [[ "$WORKERS" =~ ^[0-9]+$ ]] || [ "$WORKERS" -gt 256 ]; then
        log_err "Workers must be an integer between 0 and 256."
        exit 1
    fi
    if ! validate_ipv4 "$LOCAL_REAL" || ! validate_ipv4 "$REMOTE_REAL"; then
        log_err "Both --local-ip and --remote-ip must be valid IPv4 addresses."
        exit 1
    fi
    if [ -n "$LOCAL_SPOOF" ] && ! validate_ipv4 "$LOCAL_SPOOF"; then
        log_err "Invalid --local-spoof IPv4 address."
        exit 1
    fi
    if [ -n "$REMOTE_SPOOF" ] && ! validate_ipv4 "$REMOTE_SPOOF"; then
        log_err "Invalid --remote-spoof IPv4 address."
        exit 1
    fi
}

apply_nonet_nft_guard() {
    local tid="$1" proto="$2" expected_src="$3" local_ip="$4" local_port="$5" peer_port="$6"
    local tbl="xfwd_nonet_${tid}"
    if command -v nft >/dev/null 2>&1; then
        nft delete table ip "$tbl" 2>/dev/null || true
        if [ "$proto" = "tcp" ]; then
            nft -f - <<EOF >/dev/null 2>&1 || true
table ip $tbl {
    chain prerouting {
        type filter hook prerouting priority raw; policy accept;
        ip saddr $expected_src ip daddr $local_ip tcp sport $peer_port tcp dport $local_port notrack
    }
    chain input {
        type filter hook input priority filter - 10; policy accept;
        ip saddr $expected_src ip daddr $local_ip tcp sport $peer_port tcp dport $local_port drop
    }
    chain output {
        type filter hook output priority filter - 10; policy accept;
        ip saddr $local_ip ip daddr $expected_src tcp sport $local_port tcp dport $peer_port tcp flags & rst == rst drop
    }
}
EOF
        elif [ "$proto" = "udp" ]; then
            nft -f - <<EOF >/dev/null 2>&1 || true
table ip $tbl {
    chain prerouting {
        type filter hook prerouting priority raw; policy accept;
        ip saddr $expected_src ip daddr $local_ip udp sport $peer_port udp dport $local_port notrack
    }
    chain input {
        type filter hook input priority filter - 10; policy accept;
        ip saddr $expected_src ip daddr $local_ip udp sport $peer_port udp dport $local_port drop
    }
}
EOF
        elif [ "$proto" = "ipip" ] || [ "$proto" = "gre" ] || [ "$proto" = "bip" ]; then
            local ip_proto_num=4
            [ "$proto" = "gre" ] && ip_proto_num=47
            [ "$proto" = "bip" ] && ip_proto_num=58
            nft -f - <<EOF >/dev/null 2>&1 || true
table ip $tbl {
    chain prerouting {
        type filter hook prerouting priority raw; policy accept;
        ip saddr $expected_src ip daddr $local_ip ip protocol $ip_proto_num notrack
    }
    chain input {
        type filter hook input priority filter - 10; policy accept;
        ip saddr $expected_src ip daddr $local_ip ip protocol $ip_proto_num drop
    }
}
EOF
        fi
        return 0
    fi
    if command -v iptables >/dev/null 2>&1 && [ "$proto" = "tcp" ]; then
        iptables -C OUTPUT -s "$local_ip" -d "$expected_src" -p tcp --sport "$local_port" --dport "$peer_port" --tcp-flags RST RST -j DROP 2>/dev/null \
            || iptables -A OUTPUT -s "$local_ip" -d "$expected_src" -p tcp --sport "$local_port" --dport "$peer_port" --tcp-flags RST RST -j DROP 2>/dev/null || true
    fi
}

remove_nonet_nft_guard() {
    local tid="$1"
    if command -v nft >/dev/null 2>&1; then
        nft delete table ip "xfwd_nonet_${tid}" 2>/dev/null || true
    fi
    if command -v iptables >/dev/null 2>&1 && [ -f "$CONF_DIR/nonetun-${tid}.env" ]; then
        (
            # shellcheck disable=SC1090
            source "$CONF_DIR/nonetun-${tid}.env"
            if [ "${IPX_PROFILE:-}" = "tcp" ] && [ -n "${LOCAL_REAL:-}" ] && [ -n "${PORT:-}" ]; then
                local rx_sp="${REMOTE_SPOOF:-${REMOTE_REAL:-}}"
                if [ -n "$rx_sp" ]; then
                    while iptables -D OUTPUT -s "$LOCAL_REAL" -d "$rx_sp" -p tcp --sport "$PORT" --dport "$PORT" --tcp-flags RST RST -j DROP 2>/dev/null; do :; done
                fi
            fi
        ) || true
    fi
}

ensure_tun_device() {
    if [ ! -e /dev/net/tun ]; then
        modprobe tun 2>/dev/null || true
        if [ ! -e /dev/net/tun ]; then
            mkdir -p /dev/net
            mknod /dev/net/tun c 10 200 2>/dev/null || true
            chmod 666 /dev/net/tun 2>/dev/null || true
        fi
    fi
    if [ ! -e /dev/net/tun ]; then
        log_err "/dev/net/tun is unavailable on this host."
        exit 1
    fi
}

compute_source_hash() {
    if ! command -v sha256sum >/dev/null 2>&1; then
        echo "none"
        return 0
    fi
    if [ ! -d "$SCRIPT_DIR/cmd" ] || [ ! -d "$SCRIPT_DIR/internal" ]; then
        echo "none"
        return 0
    fi
    (
        cd "$SCRIPT_DIR" || exit 1
        { find cmd internal -type f -name '*.go' 2>/dev/null; [ -f go.mod ] && echo "go.mod"; } \
            | LC_ALL=C sort \
            | xargs sha256sum 2>/dev/null \
            | sha256sum \
            | awk '{print $1}'
    ) || echo "none"
}

detect_go_arch() {
    case "$(uname -m)" in
        x86_64|amd64) printf 'amd64' ;;
        aarch64|arm64) printf 'arm64' ;;
        *)
            log_err "Unsupported CPU architecture '$(uname -m)'."
            return 1
            ;;
    esac
}

parse_required_go_version() {
    local gomod="$SCRIPT_DIR/go.mod"
    local req=""
    if [ -f "$gomod" ]; then
        req="$(awk '/^go[[:space:]]+[0-9]+\.[0-9]+/ {print $2; exit}' "$gomod" | tr -d '\r')"
    fi
    printf '%s' "${req:-1.20}"
}

go_version_ge() {
    python3 - "$1" "$2" <<'PY'
import re, sys
def parse(v):
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", v or "")
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))
sys.exit(0 if parse(sys.argv[1]) >= parse(sys.argv[2]) else 1)
PY
}

download_go_file() {
    local url="$1" dest="$2"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --connect-timeout 8 --speed-time 15 --speed-limit 20480 --max-time 90 -o "$dest" "$url"
        return $?
    fi
    if command -v wget >/dev/null 2>&1; then
        if command -v timeout >/dev/null 2>&1; then
            timeout 90 wget -q --timeout=15 --tries=1 -O "$dest" "$url"
        else
            wget -q --timeout=15 --tries=1 -O "$dest" "$url"
        fi
        return $?
    fi
    return 1
}

install_official_go_tarball() {
    local req_ver="$1" arch_go="$2"
    local dl_ver="1.22.5"
    local tmp_tgz stage_dir
    tmp_tgz="$(mktemp /tmp/xfwd-go.XXXXXX.tar.gz)"
    stage_dir="$(mktemp -d /usr/local/go.stage.XXXXXX)"
    local base_url ok_dl=0
    for base_url in "https://dl.google.com/go" "https://go.dev/dl" "https://golang.google.cn/dl" "https://mirrors.aliyun.com/golang"; do
        : > "$tmp_tgz"
        if download_go_file "${base_url}/go${dl_ver}.linux-${arch_go}.tar.gz" "$tmp_tgz" && tar -tzf "$tmp_tgz" >/dev/null 2>&1; then
            ok_dl=1
            break
        fi
    done
    if [ "$ok_dl" -ne 1 ] || ! tar -C "$stage_dir" -xzf "$tmp_tgz" || [ ! -x "$stage_dir/go/bin/go" ]; then
        rm -rf "$stage_dir" "$tmp_tgz"
        return 1
    fi
    rm -rf /usr/local/go
    mv "$stage_dir/go" /usr/local/go
    rm -rf "$stage_dir" "$tmp_tgz"
    ln -sf /usr/local/go/bin/go /usr/local/bin/go 2>/dev/null || true
    export PATH="/usr/local/go/bin:$PATH"
    go version 2>/dev/null | grep -q "$req_ver" || true
    return 0
}

ensure_go_toolchain() {
    local arch_go="${1:-amd64}"
    export PATH="/usr/local/go/bin:$PATH"
    local req_ver cur_ver=""
    req_ver="$(parse_required_go_version)"
    if command -v go >/dev/null 2>&1; then
        cur_ver="$(go version 2>/dev/null || true)"
        if go_version_ge "$cur_ver" "$req_ver"; then
            return 0
        fi
    fi
    if command -v apt-get >/dev/null 2>&1; then
        DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null 2>&1 || true
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq golang-go >/dev/null 2>&1 || true
    elif command -v dnf >/dev/null 2>&1; then
        dnf install -y -q golang >/dev/null 2>&1 || true
    fi
    cur_ver="$(go version 2>/dev/null || true)"
    if command -v go >/dev/null 2>&1 && go_version_ge "$cur_ver" "$req_ver"; then
        return 0
    fi
    install_official_go_tarball "$req_ver" "$arch_go" || true
    cur_ver="$(go version 2>/dev/null || true)"
    if command -v go >/dev/null 2>&1 && go_version_ge "$cur_ver" "$req_ver"; then
        return 0
    fi
    log_err "Go >= ${req_ver} is required to compile NONE-TUN on $(uname -m) (found: ${cur_ver:-none})."
    exit 1
}

build_from_source() {
    local arch_go=""
    arch_go="$(detect_go_arch)" || exit 1
    if [ ! -f "$SCRIPT_DIR/go.mod" ] || [ ! -f "$SCRIPT_DIR/cmd/nonetunnel/main.go" ]; then
        log_err "NONE-TUN Go source files not found in $SCRIPT_DIR"
        exit 1
    fi
    ensure_go_toolchain "$arch_go"

    log_info "Compiling nonetunnel (zero-dependency Go) for linux/$arch_go..."
    (
        cd "$SCRIPT_DIR"
        export CGO_ENABLED=0 GOTELEMETRY=off GOOS=linux GOARCH="$arch_go"
        go build -trimpath -buildvcs=false -ldflags='-s -w -buildid=' -o "$BIN_PATH.tmp.$$" ./cmd/nonetunnel
    )
    chmod 755 "$BIN_PATH.tmp.$$"
    mv -f "$BIN_PATH.tmp.$$" "$BIN_PATH"
    compute_source_hash > "$SRC_HASH_FILE" 2>/dev/null || true
    log_ok "Built and installed nonetunnel ($arch_go)."
}

install_prebuilt_binary() {
    local arch_go="$1" cur_hash="$2"
    local cand="" prebuilt_hash=""
    for p in "$SCRIPT_DIR/nonetunnel-linux-${arch_go}" "$SCRIPT_DIR/bin/nonetunnel-linux-${arch_go}"; do
        if [ -s "$p" ]; then
            cand="$p"
            break
        fi
    done
    [ -n "$cand" ] || return 1

    if [ -f "$SCRIPT_DIR/.nonetunnel.src.sha256" ]; then
        prebuilt_hash="$(tr -d ' \t\r\n' < "$SCRIPT_DIR/.nonetunnel.src.sha256" 2>/dev/null || true)"
    fi
    if [ -f "$SCRIPT_DIR/cmd/nonetunnel/main.go" ] && [ "$cur_hash" != "none" ]; then
        if [ -z "$prebuilt_hash" ] || [ "$cur_hash" != "$prebuilt_hash" ]; then
            return 1
        fi
    fi

    install -m 755 "$cand" "$BIN_PATH.tmp.$$" 2>/dev/null || return 1
    if ! "$BIN_PATH.tmp.$$" -v >/dev/null 2>&1; then
        rm -f "$BIN_PATH.tmp.$$" 2>/dev/null || true
        return 1
    fi
    mv -f "$BIN_PATH.tmp.$$" "$BIN_PATH"
    if [ "$cur_hash" != "none" ]; then
        printf '%s\n' "$cur_hash" > "$SRC_HASH_FILE" 2>/dev/null || true
    elif [ -n "$prebuilt_hash" ]; then
        printf '%s\n' "$prebuilt_hash" > "$SRC_HASH_FILE" 2>/dev/null || true
    fi
    log_ok "Installed prebuilt nonetunnel ($arch_go)."
    return 0
}

ensure_binary() {
    local arch_go="" cur_hash="" prev_hash=""
    arch_go="$(detect_go_arch)" || exit 1
    cur_hash="$(compute_source_hash)"
    [ -f "$SRC_HASH_FILE" ] && prev_hash="$(tr -d ' \t\r\n' < "$SRC_HASH_FILE" 2>/dev/null || true)"
    if [ "$BUILD_FROM_SOURCE" -eq 0 ] && [ -x "$BIN_PATH" ] && [ "$cur_hash" != "none" ] && [ "$cur_hash" = "$prev_hash" ]; then
        return 0
    fi
    if [ "$BUILD_FROM_SOURCE" -eq 0 ] && install_prebuilt_binary "$arch_go" "$cur_hash"; then
        return 0
    fi
    build_from_source
}

write_configs_and_unit() {
    local tid="$1"
    local name="nonetun-$tid"
    local ifname="nonet$tid"
    local toml_path="$CONF_DIR/$name.toml"
    local env_path="$CONF_DIR/$name.env"
    local svc_name="none-tun-$tid.service"
    local unit_path="/etc/systemd/system/$svc_name"

    mkdir -p "$CONF_DIR" "$SECRETS_DIR"
    chmod 700 "$SECRETS_DIR"

    local mode="client"
    if [ "$ROLE" = "kharej" ] && [ "$DIRECTION" = "direct" ]; then
        mode="server"
    elif [ "$ROLE" = "iran" ] && [ "$DIRECTION" = "reverse" ]; then
        mode="server"
    fi

    local subnet="${SUBNET_PREFIX:-10.93.$tid}"
    local local_tun remote_tun
    if [ "$ROLE" = "iran" ]; then
        local_tun="${subnet}.1/30"
        remote_tun="${subnet}.2/30"
    else
        local_tun="${subnet}.2/30"
        remote_tun="${subnet}.1/30"
    fi

    local enc_bool="false"
    local eff_psk="$PSK"
    if [ "$ENCRYPT" = "1" ] || [ "$ENCRYPT" = "true" ]; then
        enc_bool="true"
        if [ -z "$eff_psk" ]; then
            eff_psk="xfwd-nonet-${tid}-$(hostname -s 2>/dev/null || echo node)"
        fi
    fi

    local tx_spoof="${LOCAL_SPOOF:-$LOCAL_REAL}"
    local rx_spoof="${REMOTE_SPOOF:-$REMOTE_REAL}"

    {
        echo "# XForwarder NONE-TUN Config ($name)"
        echo "[transport]"
        echo "type = \"tun\""
        echo "heartbeat_interval = 10"
        echo "heartbeat_timeout = 25"
        echo ""
        echo "[tun]"
        echo "encapsulation = \"ipx\""
        echo "name = \"$ifname\""
        echo "local_addr = \"$local_tun\""
        echo "remote_addr = \"$remote_tun\""
        echo "health_port = $HEALTH_PORT"
        echo "mtu = $MTU"
        echo ""
        echo "[ipx]"
        echo "mode = \"$mode\""
        echo "profile = \"$IPX_PROFILE\""
        echo "listen_ip = \"$LOCAL_REAL\""
        echo "dst_ip = \"$REMOTE_REAL\""
        echo "spoof_src_ip = \"$tx_spoof\""
        echo "spoof_dst_ip = \"$rx_spoof\""
        echo "local_port = $PORT"
        echo "peer_port = $PORT"
        echo "interface = \"$(toml_escape "$IF_WAN")\""
        echo ""
        echo "[security]"
        echo "enable_encryption = $enc_bool"
        echo "algorithm = \"$ALGORITHM\""
        echo "kdf_iterations = 100000"
        if [ "$enc_bool" = "true" ]; then
            echo "psk = \"$(toml_escape "$eff_psk")\""
        fi
        echo ""
        echo "[tuning]"
        echo "auto_tuning = true"
        echo "tuning_profile = \"fast\""
        echo "tpacket_profile = \"$TPACKET_PROFILE\""
        echo "workers = $WORKERS"
        echo "channel_size = 2048"
        echo "so_sndbuf = 0"
        echo "batch_size = 64"
        echo "batch_timeout_ms = 2"
        echo ""
        echo "[logging]"
        echo "log_level = \"info\""
    } > "$toml_path.tmp.$$"
    chmod 600 "$toml_path.tmp.$$"
    mv -f "$toml_path.tmp.$$" "$toml_path"

    {
        printf 'TUNNEL_ID=%q\n' "$tid"
        printf 'IFNAME=%q\n' "$ifname"
        printf 'ROLE=%q\n' "$ROLE"
        printf 'MODE=%q\n' "$mode"
        printf 'DIRECTION=%q\n' "$DIRECTION"
        printf 'IPX_PROFILE=%q\n' "$IPX_PROFILE"
        printf 'LOCAL_REAL=%q\n' "$LOCAL_REAL"
        printf 'REMOTE_REAL=%q\n' "$REMOTE_REAL"
        printf 'IF_WAN=%q\n' "$IF_WAN"
        printf 'LOCAL_TUN=%q\n' "$local_tun"
        printf 'REMOTE_TUN=%q\n' "$remote_tun"
        printf 'MTU=%q\n' "$MTU"
        printf 'PORT=%q\n' "$PORT"
        printf 'HEALTH_PORT=%q\n' "$HEALTH_PORT"
        printf 'ENCRYPT=%q\n' "$ENCRYPT"
        printf 'ALGORITHM=%q\n' "$ALGORITHM"
        printf 'TPACKET_PROFILE=%q\n' "$TPACKET_PROFILE"
        printf 'PSK=%q\n' "$eff_psk"
        printf 'LOCAL_SPOOF=%q\n' "$LOCAL_SPOOF"
        printf 'REMOTE_SPOOF=%q\n' "$REMOTE_SPOOF"
        printf 'WORKERS=%q\n' "$WORKERS"
    } > "$env_path.tmp.$$"
    chmod 600 "$env_path.tmp.$$"
    mv -f "$env_path.tmp.$$" "$env_path"

    if ! "$BIN_PATH" -c "$toml_path" -check >/dev/null 2>&1; then
        log_err "NONE-TUN config validation failed for $toml_path"
        "$BIN_PATH" -c "$toml_path" -check || true
        exit 1
    fi

    apply_nonet_nft_guard "$tid" "$IPX_PROFILE" "$rx_spoof" "$LOCAL_REAL" "$PORT" "$PORT"

    cat > "$unit_path.tmp.$$" <<EOF
[Unit]
Description=XForwarder NONE-TUN ($name - Raw IPX/$IPX_PROFILE)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
ExecStart=$BIN_PATH -c $toml_path
ExecStartPost=/bin/sh -c 'sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true; if [ -d /sys/class/net/$ifname ]; then sysctl -w net.ipv4.conf.$ifname.rp_filter=0 >/dev/null 2>&1 || true; ip link set dev $ifname txqueuelen 1000 >/dev/null 2>&1 || true; fi'
Restart=on-failure
RestartSec=3
LimitNOFILE=1048576
TasksMax=infinity
LimitMEMLOCK=infinity
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF
    mv -f "$unit_path.tmp.$$" "$unit_path"
    systemctl daemon-reload
    systemctl enable "$svc_name" >/dev/null 2>&1 || true
    systemctl restart "$svc_name"

    for _ in $(seq 1 20); do
        if ip link show dev "$ifname" >/dev/null 2>&1; then
            sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true
            sysctl -w "net.ipv4.conf.$ifname.rp_filter=0" >/dev/null 2>&1 || true
            ip link set dev "$ifname" txqueuelen 1000 >/dev/null 2>&1 || true
            break
        fi
        sleep 0.25
    done
    if ! ip link show dev "$ifname" >/dev/null 2>&1; then
        log_warn "Service started, but interface $ifname is still initializing."
    else
        log_ok "NONE-TUN $ifname (profile=$IPX_PROFILE, enc=$enc_bool) is UP."
    fi
}

do_lifecycle() {
    local tid="$1"
    local act="$2"
    local name="nonetun-$tid"
    local svc="none-tun-$tid.service"
    case "$act" in
        start|stop|restart)
            systemctl "$act" "$svc"
            log_ok "Service $svc $act succeeded."
            ;;
        status)
            systemctl status "$svc" --no-pager || true
            ip -brief addr show dev "nonet$tid" 2>/dev/null || true
            ;;
        optimize)
            sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true
            if [ -d "/sys/class/net/nonet$tid" ]; then
                sysctl -w "net.ipv4.conf.nonet$tid.rp_filter=0" >/dev/null 2>&1 || true
                ip link set dev "nonet$tid" txqueuelen 1000 2>/dev/null || true
            fi
            log_ok "Optimized kernel sysctl & txqueuelen for nonet$tid."
            ;;
        uninstall)
            systemctl stop "$svc" 2>/dev/null || true
            systemctl disable "$svc" 2>/dev/null || true
            remove_nonet_nft_guard "$tid"
            rm -f "/etc/systemd/system/$svc" "$CONF_DIR/$name.toml" "$CONF_DIR/$name.env"
            systemctl daemon-reload
            log_ok "Uninstalled NONE-TUN $name."
            ;;
        reconfigure)
            if [ -f "$CONF_DIR/$name.env" ]; then
                # shellcheck disable=SC1090
                source "$CONF_DIR/$name.env"
            fi
            validate_inputs
            ensure_tun_device
            ensure_binary
            write_configs_and_unit "$tid"
            ;;
        *)
            log_err "Unknown action: $act"
            exit 1
            ;;
    esac
}

parse_args() {
    local flag
    while [ "$#" -gt 0 ]; do
        flag="$1"
        case "$flag" in
            --non-interactive) NON_INTERACTIVE=1; shift ;;
            --build-from-source) BUILD_FROM_SOURCE=1; shift ;;
            --action|--id|--role|--direction|--local-ip|--remote-ip|--wan|--subnet|--mtu|--port|--ipx-profile|--health-port|--encrypt|--algorithm|--tpacket-profile|--psk|--local-spoof|--remote-spoof|--workers)
                if [ "$#" -lt 2 ]; then
                    log_err "Option $flag requires an argument."
                    exit 1
                fi
                case "$flag" in
                    --action) ACTION="$2" ;;
                    --id) TUNNEL_ID="$2" ;;
                    --role) ROLE="$2" ;;
                    --direction) DIRECTION="$2" ;;
                    --local-ip) LOCAL_REAL="$2" ;;
                    --remote-ip) REMOTE_REAL="$2" ;;
                    --wan) IF_WAN="$2" ;;
                    --subnet) SUBNET_PREFIX="$2" ;;
                    --mtu) MTU="$2" ;;
                    --port) PORT="$2" ;;
                    --ipx-profile) IPX_PROFILE="$2" ;;
                    --health-port) HEALTH_PORT="$2" ;;
                    --encrypt) ENCRYPT="$2" ;;
                    --algorithm) ALGORITHM="$2" ;;
                    --tpacket-profile) TPACKET_PROFILE="$2" ;;
                    --psk) PSK="$2" ;;
                    --local-spoof) LOCAL_SPOOF="$2" ;;
                    --remote-spoof) REMOTE_SPOOF="$2" ;;
                    --workers) WORKERS="$2" ;;
                esac
                shift 2
                ;;
            *)
                log_err "Unknown option: $1"
                exit 1
                ;;
        esac
    done
}

interactive_menu() {
    echo "==================================================="
    echo "  XForwarder NONE-TUN (Raw IPX + Symmetric Spoof)"
    echo "==================================================="
    echo "1) Install / Update NONE-TUN"
    echo "2) Tunnel Status"
    echo "3) Restart Tunnel"
    echo "4) Uninstall Tunnel"
    echo "0) Exit"
    read -rp "Select [0-4]: " choice
    case "$choice" in
        1)
            read -rp "Tunnel ID [1]: " in_id; TUNNEL_ID="${in_id:-1}"
            read -rp "Role (iran/kharej) [iran]: " in_role; ROLE="${in_role:-iran}"
            read -rp "Direction (direct/reverse) [direct]: " in_dir; DIRECTION="${in_dir:-direct}"
            local def_wan def_ip
            def_wan="$(detect_wan_iface)"
            def_ip="$(detect_wan_ip "$def_wan")"
            read -rp "WAN Interface [$def_wan]: " in_wan; IF_WAN="${in_wan:-$def_wan}"
            read -rp "Local Public IPv4 [$def_ip]: " in_lip; LOCAL_REAL="${in_lip:-$def_ip}"
            read -rp "Remote Public IPv4: " REMOTE_REAL
            read -rp "IPX Profile (tcp/udp/icmp/ipip/gre/bip) [tcp]: " in_prof; IPX_PROFILE="${in_prof:-tcp}"
            read -rp "Outer Port [443]: " in_port; PORT="${in_port:-443}"
            read -rp "Local Spoof IPv4 (blank = real IP): " LOCAL_SPOOF
            read -rp "Peer Expected Spoof IPv4 (blank = peer real IP): " REMOTE_SPOOF
            read -rp "Enable AES-256-GCM Encryption? (0/1) [0]: " in_enc; ENCRYPT="${in_enc:-0}"
            if [ "$ENCRYPT" = "1" ]; then
                read -rp "Shared PSK: " PSK
            fi
            ACTION="install"
            ;;
        2) read -rp "Tunnel ID [1]: " in_id; TUNNEL_ID="${in_id:-1}"; ACTION="status" ;;
        3) read -rp "Tunnel ID [1]: " in_id; TUNNEL_ID="${in_id:-1}"; ACTION="restart" ;;
        4) read -rp "Tunnel ID [1]: " in_id; TUNNEL_ID="${in_id:-1}"; ACTION="uninstall" ;;
        0) exit 0 ;;
        *) log_err "Invalid choice"; exit 1 ;;
    esac
}

main() {
    require_root
    parse_args "$@"
    if [ "$NON_INTERACTIVE" -eq 0 ] && [ "$ACTION" = "menu" ]; then
        interactive_menu
    fi
    if [ "$ACTION" = "install" ]; then
        if [ "$ROLE" != "iran" ] && [ "$ROLE" != "kharej" ]; then
            log_err "--role must be 'iran' or 'kharej'."
            exit 1
        fi
        if [ -z "$IF_WAN" ]; then
            IF_WAN="$(detect_wan_iface)"
        fi
        if [ -z "$LOCAL_REAL" ]; then
            LOCAL_REAL="$(detect_wan_ip "$IF_WAN")"
        fi
        if [ -z "$LOCAL_REAL" ] || [ -z "$REMOTE_REAL" ]; then
            log_err "Both --local-ip and --remote-ip are required."
            exit 1
        fi
        validate_inputs
        ensure_tun_device
        ensure_binary
        write_configs_and_unit "$TUNNEL_ID"
    else
        do_lifecycle "$TUNNEL_ID" "$ACTION"
    fi
}

main "$@"
