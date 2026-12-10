#!/usr/bin/env bash
# XForwarder Backhaul Tunnel Manager (TCP / TUN-TCP / TUN-IPX + Spoof)
# Integrates independent Backhaul Go core (ir_spoof 0.1.0) with XForwarder CLI & Panel.
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BIN_PATH="/usr/local/bin/backhaul"
SRC_HASH_FILE="/usr/local/bin/.backhaul.sha256"
CONF_DIR="/etc/backhaul"
SECRETS_DIR="/etc/backhaul/secrets"

NON_INTERACTIVE=0
ACTION="menu"
TUNNEL_ID="1"
ROLE=""
DIRECTION="direct"
LOCAL_REAL=""
REMOTE_REAL=""
IF_WAN=""
SUBNET_PREFIX=""
MTU=""
PORT="8443"
TRANSPORT="tun"
ENCAPSULATION="ipx"
IPX_PROFILE="udp"
PSK=""
LOCAL_SPOOF=""
REMOTE_SPOOF=""
POOL="8"
ACCEPT_UDP=0
PORT_MAPS=""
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

normalize_ipx_psk() {
    local raw="$1"
    python3 - "$raw" <<'PY'
import base64, hashlib, sys
raw = sys.argv[1].strip()
try:
    dec = base64.b64decode(raw, validate=True)
    if len(dec) == 32:
        print(raw)
        sys.exit(0)
except Exception:
    pass
digest = hashlib.sha256(raw.encode("utf-8")).digest()
print(base64.b64encode(digest).decode("ascii"))
PY
}

normalize_token() {
    local raw="$1"
    python3 - "$raw" <<'PY'
import hashlib, sys
raw = sys.argv[1].strip()
if len(raw.encode("utf-8")) >= 16:
    print(raw)
else:
    print(hashlib.sha256(raw.encode("utf-8")).hexdigest())
PY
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
    if ! [[ "$TUNNEL_ID" =~ ^[0-9]+$ ]] || [ "$TUNNEL_ID" -lt 1 ] || [ "$TUNNEL_ID" -gt 249 ]; then
        log_err "Tunnel ID must be an integer between 1 and 249."
        exit 1
    fi
    if ! [[ "$PORT" =~ ^[0-9]+$ ]] || [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
        log_err "Port must be an integer between 1 and 65535."
        exit 1
    fi
    if [ "$DIRECTION" != "direct" ] && [ "$DIRECTION" != "reverse" ]; then
        log_err "Direction must be 'direct' or 'reverse'."
        exit 1
    fi
    if [ "$TRANSPORT" != "tun" ] && [ "$TRANSPORT" != "tcp" ]; then
        log_err "Transport must be 'tun' or 'tcp'."
        exit 1
    fi
    if [ "$ENCAPSULATION" != "ipx" ] && [ "$ENCAPSULATION" != "tcp" ]; then
        log_err "Encapsulation must be 'ipx' or 'tcp'."
        exit 1
    fi
    if ! [[ "$IPX_PROFILE" =~ ^(udp|tcp|icmp|ipip|gre|bip)$ ]]; then
        log_err "Invalid IPX profile '$IPX_PROFILE'."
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

apply_ipx_nft_guard() {
    local tid="$1" proto="$2" expected_src="$3" local_ip="$4" local_port="$5" remote_port="${6:-$5}"
    local tbl="xfwd_bh_${tid}"
    command -v nft >/dev/null 2>&1 || return 0
    nft delete table ip "$tbl" 2>/dev/null || true
    # Suppress kernel TCP RST / ICMP Port Unreachable replies on raw IPX carrier flows;
    # AF_PACKET receives packets before Netfilter hooks, so dropping in input preserves RX.
    if [ "$proto" != "tcp" ] && [ "$proto" != "udp" ]; then
        return 0
    fi
    nft -f - <<EOF >/dev/null 2>&1 || true
table ip $tbl {
    chain prerouting {
        type filter hook prerouting priority raw; policy accept;
        ip saddr $expected_src ip daddr $local_ip $proto sport $remote_port $proto dport $local_port notrack
    }
    chain input {
        type filter hook input priority filter - 10; policy accept;
        ip saddr $expected_src ip daddr $local_ip $proto sport $remote_port $proto dport $local_port drop
    }
}
EOF
}

remove_ipx_nft_guard() {
    local tid="$1"
    command -v nft >/dev/null 2>&1 || return 0
    nft delete table ip "xfwd_bh_${tid}" 2>/dev/null || true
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
    (cd "$SCRIPT_DIR" && find cmd internal -type f -name '*.go' -o -name 'go.mod' -o -name 'go.sum' | sort | xargs sha256sum 2>/dev/null | sha256sum | awk '{print $1}') || echo "none"
}

parse_required_go_version() {
    local gomod="$SCRIPT_DIR/go.mod"
    local req=""
    if [ -f "$gomod" ]; then
        req="$(awk '/^go[[:space:]]+[0-9]+\.[0-9]+/ {print $2; exit}' "$gomod" | tr -d '\r')"
    fi
    printf '%s' "${req:-1.26.0}"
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
    if command -v python3 >/dev/null 2>&1; then
        python3 - "$url" "$dest" <<'PY'
import sys, urllib.request
req = urllib.request.Request(sys.argv[1], headers={"User-Agent": "xforwarder-go-installer"})
with urllib.request.urlopen(req, timeout=45) as r, open(sys.argv[2], "wb") as f:
    while True:
        chunk = r.read(65536)
        if not chunk:
            break
        f.write(chunk)
PY
        return $?
    fi
    return 1
}

install_official_go_tarball() {
    local req_ver="$1" arch_go="$2"
    local dl_ver="$req_ver"
    if [[ "$dl_ver" =~ ^[0-9]+\.[0-9]+$ ]]; then
        dl_ver="${dl_ver}.0"
    fi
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
    if [ "$ok_dl" -ne 1 ]; then
        local latest_ver="" ver_tmp
        ver_tmp="$(mktemp /tmp/xfwd-go-ver.XXXXXX)"
        if download_go_file "https://go.dev/VERSION?m=text" "$ver_tmp" 2>/dev/null; then
            latest_ver="$(head -n1 "$ver_tmp" | sed 's/^go//' | tr -d '[:space:]' || true)"
        fi
        rm -f "$ver_tmp"
        if [ -n "$latest_ver" ] && go_version_ge "$latest_ver" "$req_ver"; then
            for base_url in "https://dl.google.com/go" "https://go.dev/dl" "https://golang.google.cn/dl" "https://mirrors.aliyun.com/golang"; do
                : > "$tmp_tgz"
                if download_go_file "${base_url}/go${latest_ver}.linux-${arch_go}.tar.gz" "$tmp_tgz" && tar -tzf "$tmp_tgz" >/dev/null 2>&1; then
                    ok_dl=1
                    break
                fi
            done
        fi
    fi
    if [ "$ok_dl" -ne 1 ]; then
        rm -rf "$stage_dir" "$tmp_tgz"
        return 1
    fi
    if ! tar -C "$stage_dir" -xzf "$tmp_tgz" || [ ! -x "$stage_dir/go/bin/go" ]; then
        rm -rf "$stage_dir" "$tmp_tgz"
        return 1
    fi
    rm -rf /usr/local/go
    mv "$stage_dir/go" /usr/local/go
    rm -rf "$stage_dir" "$tmp_tgz"
    ln -sf /usr/local/go/bin/go /usr/local/bin/go 2>/dev/null || true
    ln -sf /usr/local/go/bin/gofmt /usr/local/bin/gofmt 2>/dev/null || true
    export PATH="/usr/local/go/bin:$PATH"
    return 0
}

ensure_go_toolchain() {
    local arch_go="${1:-}"
    if [ -z "$arch_go" ]; then
        case "$(uname -m)" in
            x86_64|amd64) arch_go="amd64" ;;
            aarch64|arm64) arch_go="arm64" ;;
            *) arch_go="amd64" ;;
        esac
    fi
    export PATH="/usr/local/go/bin:$PATH"
    local req_ver cur_ver=""
    req_ver="$(parse_required_go_version)"
    if command -v go >/dev/null 2>&1; then
        cur_ver="$(go version 2>/dev/null || true)"
        if go_version_ge "$cur_ver" "$req_ver"; then
            return 0
        fi
        log_info "Installed Go ($cur_ver) is older than required go${req_ver}; installing official Go ${req_ver}..."
    else
        log_info "Go compiler not found; installing official Go ${req_ver}..."
    fi
    if ! install_official_go_tarball "$req_ver" "$arch_go"; then
        if ! command -v go >/dev/null 2>&1; then
            if command -v apt-get >/dev/null 2>&1; then
                DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null 2>&1 || true
                DEBIAN_FRONTEND=noninteractive apt-get install -y -qq golang-go >/dev/null 2>&1 || true
            elif command -v dnf >/dev/null 2>&1; then
                dnf install -y -q golang >/dev/null 2>&1 || true
            elif command -v yum >/dev/null 2>&1; then
                yum install -y -q golang >/dev/null 2>&1 || true
            fi
        fi
    fi
    cur_ver="$(go version 2>/dev/null || true)"
    if command -v go >/dev/null 2>&1 && go_version_ge "$cur_ver" "$req_ver"; then
        return 0
    fi
    if command -v go >/dev/null 2>&1 && go_version_ge "$cur_ver" "1.21.0"; then
        log_warn "Using $cur_ver with GOTOOLCHAIN=auto fallback after tarball download failed."
        return 0
    fi
    log_err "Go >= ${req_ver} is required to build Backhaul on $(uname -m) (found: ${cur_ver:-none})."
    exit 1
}

build_backhaul_from_source() {
    local arch_go=""
    case "$(uname -m)" in
        x86_64|amd64) arch_go="amd64" ;;
        aarch64|arm64) arch_go="arm64" ;;
        *)
            log_err "Unsupported CPU architecture '$(uname -m)' for Backhaul Go build."
            exit 1
            ;;
    esac
    if [ ! -f "$SCRIPT_DIR/go.mod" ] || [ ! -f "$SCRIPT_DIR/cmd/backhaul/main.go" ]; then
        log_err "Backhaul Go source files not found in $SCRIPT_DIR"
        exit 1
    fi
    ensure_go_toolchain "$arch_go"

    local mod_flag=""
    if [ -f "$SCRIPT_DIR/vendor/modules.txt" ]; then
        mod_flag="-mod=vendor"
    fi
    log_info "Compiling Backhaul from source for linux/$arch_go..."
    (
        cd "$SCRIPT_DIR"
        export CGO_ENABLED=0 GOTOOLCHAIN="${GOTOOLCHAIN:-auto}" GOTELEMETRY=off GOOS=linux GOARCH="$arch_go"
        export GOPROXY="${GOPROXY:-https://proxy.golang.org,https://goproxy.cn,direct}"
        go build $mod_flag -trimpath -buildvcs=false -ldflags='-s -w -buildid=' -o "$BIN_PATH.tmp.$$" ./cmd/backhaul
    )
    chmod 755 "$BIN_PATH.tmp.$$"
    mv -f "$BIN_PATH.tmp.$$" "$BIN_PATH"
    compute_source_hash > "$SRC_HASH_FILE" 2>/dev/null || true
    log_ok "Built and installed Backhaul ($arch_go) from source."
}

ensure_backhaul_binary() {
    local cur_hash prev_hash=""
    cur_hash="$(compute_source_hash)"
    [ -f "$SRC_HASH_FILE" ] && prev_hash="$(cat "$SRC_HASH_FILE" 2>/dev/null || true)"
    if [ "$BUILD_FROM_SOURCE" -eq 0 ] && [ -x "$BIN_PATH" ] && [ "$cur_hash" != "none" ] && [ "$cur_hash" = "$prev_hash" ]; then
        return 0
    fi
    build_backhaul_from_source
}

write_configs_and_unit() {
    local tid="$1"
    local name="bh-$tid"
    local ifname="bh$tid"
    local toml_path="$CONF_DIR/$name.toml"
    local env_path="$CONF_DIR/$name.env"
    local svc_name="backhaul-$name.service"
    local unit_path="/etc/systemd/system/$svc_name"

    mkdir -p "$CONF_DIR" "$SECRETS_DIR"
    chmod 700 "$SECRETS_DIR"

    local mode="client"
    if [ "$ROLE" = "kharej" ] && [ "$DIRECTION" = "direct" ]; then
        mode="server"
    elif [ "$ROLE" = "iran" ] && [ "$DIRECTION" = "reverse" ]; then
        mode="server"
    fi

    local subnet="${SUBNET_PREFIX:-10.90.$tid}"
    local local_tun remote_tun
    if [ "$ROLE" = "iran" ]; then
        local_tun="${subnet}.1/30"
        remote_tun="${subnet}.2/30"
    else
        local_tun="${subnet}.2/30"
        remote_tun="${subnet}.1/30"
    fi

    local eff_mtu="$MTU"
    if [ -z "$eff_mtu" ]; then
        if [ "$TRANSPORT" = "tun" ] && [ "$ENCAPSULATION" = "ipx" ]; then
            eff_mtu="1320"
        else
            eff_mtu="1400"
        fi
    fi

    local eff_psk="$PSK"
    if [ -z "$eff_psk" ]; then
        eff_psk="xfwd-bh-${tid}-$(hostname -s 2>/dev/null || echo node)"
    fi

    local is_ipx=0
    if [ "$TRANSPORT" = "tun" ] && [ "$ENCAPSULATION" = "ipx" ]; then
        is_ipx=1
    fi

    local ipx_psk=""
    local bh_token=""
    local secret_file=""
    local ipx_local_port="$PORT"
    local ipx_peer_port="$PORT"
    local client_port=""
    if [ "$is_ipx" -eq 1 ]; then
        ipx_psk="$(normalize_ipx_psk "$eff_psk")"
        secret_file="$SECRETS_DIR/$name.psk"
        printf '%s\n' "$ipx_psk" > "$secret_file"
        chmod 600 "$secret_file"
        if [ "$IPX_PROFILE" = "tcp" ] || [ "$IPX_PROFILE" = "udp" ]; then
            client_port="$(python3 - "$eff_psk" "$tid" "$PORT" <<'PY'
import hashlib, sys
psk, tid, srv = sys.argv[1].strip(), sys.argv[2].strip(), int(sys.argv[3])
val = int.from_bytes(hashlib.sha256(f"{psk}:{tid}:ephemeral".encode("utf-8")).digest()[:4], "big")
p = 49152 + (val % (60999 - 49152 + 1))
if p == srv:
    p = 49152 + ((val + 1) % (60999 - 49152 + 1))
print(p)
PY
)"
            if [ "$mode" = "server" ]; then
                ipx_local_port="$PORT"
                ipx_peer_port="$client_port"
            else
                ipx_local_port="$client_port"
                ipx_peer_port="$PORT"
            fi
        fi
    else
        bh_token="$(normalize_token "$eff_psk")"
        secret_file="$SECRETS_DIR/$name.token"
        printf '%s\n' "$bh_token" > "$secret_file"
        chmod 600 "$secret_file"
    fi

    # Write TOML config
    {
        echo "# XForwarder Backhaul Config ($name)"
        echo "[transport]"
        echo "type = \"$TRANSPORT\""
        echo "heartbeat_interval = 10"
        echo "heartbeat_timeout = 25"
        if [ "$is_ipx" -eq 0 ]; then
            echo "nodelay = true"
            echo "keepalive_period = 40"
            if [ "$mode" = "server" ] && [ "$TRANSPORT" = "tcp" ] && [ "$ACCEPT_UDP" -eq 1 ]; then
                echo "accept_udp = true"
            fi
            if [ "$mode" = "client" ] && [ "$TRANSPORT" != "tun" ]; then
                echo "connection_pool = $POOL"
            fi
        fi

        echo ""
        echo "[security]"
        if [ "$is_ipx" -eq 1 ]; then
            echo "enable_encryption = true"
            echo "algorithm = \"aes-256-gcm\""
            echo "psk = \"$(toml_escape "$ipx_psk")\""
            echo "kdf_iterations = 100000"
        else
            echo "token = \"$(toml_escape "$bh_token")\""
        fi

        if [ "$is_ipx" -eq 1 ]; then
            echo ""
            echo "[ipx]"
            echo "mode = \"$mode\""
            echo "profile = \"$IPX_PROFILE\""
            echo "listen_ip = \"$LOCAL_REAL\""
            echo "dst_ip = \"$REMOTE_REAL\""
            echo "local_port = $ipx_local_port"
            echo "peer_port = $ipx_peer_port"
            echo "interface = \"$(toml_escape "$IF_WAN")\""
            if [ -n "$LOCAL_SPOOF" ]; then
                echo "spoof_src_ip = \"$LOCAL_SPOOF\""
            fi
            if [ -n "$REMOTE_SPOOF" ]; then
                echo "spoof_dst_ip = \"$REMOTE_SPOOF\""
            fi
            if [ "$IPX_PROFILE" = "icmp" ]; then
                echo "icmp_type = 0"
                echo "icmp_code = 0"
            fi
        else
            if [ "$mode" = "server" ]; then
                echo ""
                echo "[listener]"
                echo "bind_addr = \"0.0.0.0:$PORT\""
                if [ "$TRANSPORT" = "tcp" ] && [ "$ACCEPT_UDP" -eq 1 ]; then
                    echo ""
                    echo "[accept_udp]"
                    echo "ring_size = 64"
                    echo "frame_size = 2048"
                    echo "peer_idle_timeout_s = 120"
                    echo "write_timeout_ms = 3"
                fi
            else
                echo ""
                echo "[dialer]"
                echo "remote_addr = \"$REMOTE_REAL:$PORT\""
                echo "dial_timeout = 10"
                echo "retry_interval = 3"
            fi
        fi

        if [ "$TRANSPORT" = "tun" ]; then
            echo ""
            echo "[tun]"
            echo "encapsulation = \"$ENCAPSULATION\""
            echo "name = \"$ifname\""
            echo "local_addr = \"$local_tun\""
            echo "remote_addr = \"$remote_tun\""
            echo "health_port = 0"
            echo "mtu = $eff_mtu"
        fi

        if [ "$mode" = "server" ]; then
            echo ""
            echo "[ports]"
            if [ "$TRANSPORT" = "tun" ]; then
                echo "forwarder = \"backhaul\""
                echo "mapping = []"
            else
                python3 - "$PORT_MAPS" <<'PY'
import json, sys
raw = [p.strip() for p in sys.argv[1].split(",") if p.strip()]
print("mapping = " + json.dumps(raw))
PY
            fi
        fi

        echo ""
        echo "[tuning]"
        echo "auto_tuning = false"
        echo "tuning_profile = \"balanced\""
        echo "workers = 0"
        echo ""
        echo "[logging]"
        echo "log_level = \"info\""
    } > "$toml_path.tmp.$$"
    chmod 600 "$toml_path.tmp.$$"
    mv -f "$toml_path.tmp.$$" "$toml_path"

    # Write XForwarder metadata env file safely shell-quoted
    {
        printf 'TUNNEL_ID=%q\n' "$tid"
        printf 'IFNAME=%q\n' "$ifname"
        printf 'ROLE=%q\n' "$ROLE"
        printf 'MODE=%q\n' "$mode"
        printf 'DIRECTION=%q\n' "$DIRECTION"
        printf 'TRANSPORT=%q\n' "$TRANSPORT"
        printf 'ENCAPSULATION=%q\n' "$ENCAPSULATION"
        printf 'IPX_PROFILE=%q\n' "$IPX_PROFILE"
        printf 'LOCAL_REAL=%q\n' "$LOCAL_REAL"
        printf 'REMOTE_REAL=%q\n' "$REMOTE_REAL"
        printf 'IF_WAN=%q\n' "$IF_WAN"
        printf 'LOCAL_TUN=%q\n' "$local_tun"
        printf 'REMOTE_TUN=%q\n' "$remote_tun"
        printf 'MTU=%q\n' "$eff_mtu"
        printf 'PORT=%q\n' "$PORT"
        printf 'CLIENT_PORT=%q\n' "$client_port"
        printf 'PSK=%q\n' "$eff_psk"
        printf 'LOCAL_SPOOF=%q\n' "$LOCAL_SPOOF"
        printf 'REMOTE_SPOOF=%q\n' "$REMOTE_SPOOF"
        printf 'POOL=%q\n' "$POOL"
        printf 'ACCEPT_UDP=%q\n' "$ACCEPT_UDP"
        printf 'PORTS=%q\n' "$PORT_MAPS"
    } > "$env_path.tmp.$$"
    chmod 600 "$env_path.tmp.$$"
    mv -f "$env_path.tmp.$$" "$env_path"

    # Validate candidate config with core
    if ! "$BIN_PATH" -c "$toml_path" -check >/dev/null 2>&1; then
        log_err "Backhaul config validation failed for $toml_path"
        "$BIN_PATH" -c "$toml_path" -check || true
        exit 1
    fi

    if [ "$is_ipx" -eq 1 ]; then
        local exp_src="${REMOTE_SPOOF:-$REMOTE_REAL}"
        apply_ipx_nft_guard "$tid" "$IPX_PROFILE" "$exp_src" "$LOCAL_REAL" "$ipx_local_port" "$ipx_peer_port"
    else
        remove_ipx_nft_guard "$tid"
    fi

    # Write systemd unit
    cat > "$unit_path.tmp.$$" <<EOF
[Unit]
Description=XForwarder Backhaul Tunnel ($name - $TRANSPORT/$ENCAPSULATION)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=$BIN_PATH -c $toml_path
ExecStartPost=/bin/sh -c 'sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true; if [ -d /sys/class/net/$ifname ]; then sysctl -w net.ipv4.conf.$ifname.rp_filter=0 >/dev/null 2>&1 || true; ip link set dev $ifname txqueuelen 2000 >/dev/null 2>&1 || true; fi'
Restart=always
RestartSec=3
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
EOF
    mv -f "$unit_path.tmp.$$" "$unit_path"
    systemctl daemon-reload
    systemctl enable "$svc_name" >/dev/null 2>&1 || true
    systemctl restart "$svc_name"

    if [ "$TRANSPORT" = "tun" ]; then
        for _ in $(seq 1 20); do
            if ip link show dev "$ifname" >/dev/null 2>&1; then
                sysctl -w "net.ipv4.ip_forward=1" >/dev/null 2>&1 || true
                sysctl -w "net.ipv4.conf.$ifname.rp_filter=0" >/dev/null 2>&1 || true
                ip link set dev "$ifname" txqueuelen 2000 >/dev/null 2>&1 || true
                break
            fi
            sleep 0.25
        done
        if ! ip link show dev "$ifname" >/dev/null 2>&1; then
            log_warn "Service started, but interface $ifname is still initializing."
        else
            log_ok "Backhaul tunnel $ifname ($TRANSPORT/$ENCAPSULATION) is UP."
        fi
    else
        log_ok "Backhaul TCP service $svc_name is active."
    fi
}

do_lifecycle() {
    local tid="$1"
    local act="$2"
    local name="bh-$tid"
    local svc="backhaul-$name.service"
    case "$act" in
        start|stop|restart)
            systemctl "$act" "$svc"
            log_ok "Service $svc $act succeeded."
            ;;
        status)
            systemctl status "$svc" --no-pager || true
            ip -brief addr show dev "bh$tid" 2>/dev/null || true
            ;;
        optimize)
            sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true
            if [ -d "/sys/class/net/bh$tid" ]; then
                sysctl -w "net.ipv4.conf.bh$tid.rp_filter=0" >/dev/null 2>&1 || true
                ip link set dev "bh$tid" txqueuelen 2000 2>/dev/null || true
            fi
            log_ok "Optimized kernel sysctl & txqueuelen for bh$tid."
            ;;
        uninstall)
            systemctl stop "$svc" 2>/dev/null || true
            systemctl disable "$svc" 2>/dev/null || true
            remove_ipx_nft_guard "$tid"
            rm -f "/etc/systemd/system/$svc" "$CONF_DIR/$name.toml" "$CONF_DIR/$name.env" "$SECRETS_DIR/$name.psk" "$SECRETS_DIR/$name.token"
            systemctl daemon-reload
            log_ok "Uninstalled Backhaul tunnel $name."
            ;;
        reconfigure)
            if [ -f "$CONF_DIR/$name.env" ]; then
                # shellcheck disable=SC1090
                source "$CONF_DIR/$name.env"
            fi
            validate_inputs
            ensure_tun_device
            ensure_backhaul_binary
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
            --accept-udp) ACCEPT_UDP=1; shift ;;
            --build-from-source) BUILD_FROM_SOURCE=1; shift ;;
            --action|--id|--role|--direction|--local-ip|--remote-ip|--wan|--subnet|--mtu|--port|--transport|--encapsulation|--ipx-profile|--psk|--local-spoof|--remote-spoof|--pool|--ports)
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
                    --transport) TRANSPORT="$2" ;;
                    --encapsulation) ENCAPSULATION="$2" ;;
                    --ipx-profile) IPX_PROFILE="$2" ;;
                    --psk) PSK="$2" ;;
                    --local-spoof) LOCAL_SPOOF="$2" ;;
                    --remote-spoof) REMOTE_SPOOF="$2" ;;
                    --pool) POOL="$2" ;;
                    --ports) PORT_MAPS="$2" ;;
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
    echo "=============================================="
    echo "  XForwarder Backhaul Manager (TCP / IPX / TUN)"
    echo "=============================================="
    echo "1) Install / Update Backhaul TUN (IPX or TCP)"
    echo "2) Install Backhaul TCP Port-Forwarder"
    echo "3) Tunnel Status"
    echo "4) Restart Tunnel"
    echo "5) Uninstall Tunnel"
    echo "0) Exit"
    read -rp "Select [0-5]: " choice
    case "$choice" in
        1|2)
            read -rp "Tunnel ID [1]: " in_id; TUNNEL_ID="${in_id:-1}"
            read -rp "Role (iran/kharej) [iran]: " in_role; ROLE="${in_role:-iran}"
            read -rp "Direction (direct/reverse) [direct]: " in_dir; DIRECTION="${in_dir:-direct}"
            local def_wan def_ip
            def_wan="$(detect_wan_iface)"
            def_ip="$(detect_wan_ip "$def_wan")"
            read -rp "WAN Interface [$def_wan]: " in_wan; IF_WAN="${in_wan:-$def_wan}"
            read -rp "Local Public IPv4 [$def_ip]: " in_lip; LOCAL_REAL="${in_lip:-$def_ip}"
            read -rp "Remote Public IPv4: " REMOTE_REAL
            if [ "$choice" = "1" ]; then
                TRANSPORT="tun"
                read -rp "Encapsulation (ipx/tcp) [ipx]: " in_enc; ENCAPSULATION="${in_enc:-ipx}"
                if [ "$ENCAPSULATION" = "ipx" ]; then
                    read -rp "IPX Profile (udp/tcp/icmp/ipip/gre/bip) [udp]: " in_prof; IPX_PROFILE="${in_prof:-udp}"
                    read -rp "Local Spoof IPv4 (optional): " LOCAL_SPOOF
                    read -rp "Expected Peer Spoof IPv4 (optional): " REMOTE_SPOOF
                else
                    read -rp "Transport Port [8443]: " in_port; PORT="${in_port:-8443}"
                fi
            else
                TRANSPORT="tcp"
                ENCAPSULATION="tcp"
                read -rp "Transport Port [8443]: " in_port; PORT="${in_port:-8443}"
                read -rp "Port Mappings (e.g. 8080=9000,443=443): " PORT_MAPS
            fi
            read -rp "Shared PSK / Token: " PSK
            ACTION="install"
            ;;
        3) read -rp "Tunnel ID [1]: " in_id; TUNNEL_ID="${in_id:-1}"; ACTION="status" ;;
        4) read -rp "Tunnel ID [1]: " in_id; TUNNEL_ID="${in_id:-1}"; ACTION="restart" ;;
        5) read -rp "Tunnel ID [1]: " in_id; TUNNEL_ID="${in_id:-1}"; ACTION="uninstall" ;;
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
        [ "$TRANSPORT" = "tun" ] && ensure_tun_device
        ensure_backhaul_binary
        write_configs_and_unit "$TUNNEL_ID"
    else
        do_lifecycle "$TUNNEL_ID" "$ACTION"
    fi
}

main "$@"
