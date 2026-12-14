#!/usr/bin/env bash
# XForwarder XHTTP Split-Upload Relay Manager (Open-Source Native Go Core)
# Splits VLESS/XHTTP uploads through an mTLS HTTP/2 backhaul while clients download directly from Kharej.
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BIN_PATH="/usr/local/bin/xhttp-split"
SRC_HASH_FILE="/usr/local/bin/.xhttp-split.sha256"
CONF_DIR="/etc/xhttp-split"
CERTS_BASE="/etc/xhttp-split/certs"

NON_INTERACTIVE=0
ACTION="menu"
TUNNEL_ID="1"
ROLE=""
DIRECTION="direct"
SECURITY_MODE="tls"
LOCAL_REAL=""
REMOTE_REAL=""
IF_WAN=""
SUBNET_PREFIX=""
MTU="1400"
PORT="9443"
PUBLIC_PORT="443"
DOWNLOAD_PORT="8445"
UPLOAD_DOMAIN=""
DOWNLOAD_DOMAIN=""
DOWNLOAD_TLS_NAME=""
ROUTE_PATH="/xhttp"
INBOUND_TARGET="127.0.0.1:19101"
CERT_FILE=""
KEY_FILE=""
MAX_AGE="300"
PREWARM="1"
MAX_STREAMS="0"
FRONT_CIDRS=""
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

compute_source_hash() {
    if ! command -v sha256sum >/dev/null 2>&1; then
        echo "none"
        return 0
    fi
    (cd "$SCRIPT_DIR" && find cmd internal -type f -name '*.go' -o -name 'go.mod' | sort | xargs sha256sum 2>/dev/null | sha256sum | awk '{print $1}') || echo "none"
}

parse_required_go_version() {
    local gomod="$SCRIPT_DIR/go.mod"
    local req=""
    if [ -f "$gomod" ]; then
        req="$(awk '/^go[[:space:]]+[0-9]+\.[0-9]+/ {print $2; exit}' "$gomod" | tr -d '\r')"
    fi
    printf '%s' "${req:-1.18}"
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
        log_info "Go compiler not found; attempting to install Go >= ${req_ver}..."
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
    if ! command -v go >/dev/null 2>&1 || ! go_version_ge "$cur_ver" "$req_ver"; then
        log_err "Go >= ${req_ver} is required to build xhttp-split from source on $(uname -m) (found: ${cur_ver:-none})."
        exit 1
    fi
}

build_binary_from_source() {
    local arch_go=""
    case "$(uname -m)" in
        x86_64|amd64) arch_go="amd64" ;;
        aarch64|arm64) arch_go="arm64" ;;
        *)
            log_err "Unsupported CPU architecture '$(uname -m)' for xhttp-split Go build."
            exit 1
            ;;
    esac
    if [ ! -f "$SCRIPT_DIR/go.mod" ] || [ ! -f "$SCRIPT_DIR/cmd/xhttp-split/main.go" ]; then
        log_err "xhttp-split Go source files not found in $SCRIPT_DIR"
        exit 1
    fi
    ensure_go_toolchain "$arch_go"
    log_info "Compiling xhttp-split from source for linux/$arch_go (stdlib-only)..."
    (
        cd "$SCRIPT_DIR"
        export CGO_ENABLED=0 GOTELEMETRY=off GOOS=linux GOARCH="$arch_go"
        go build -trimpath -buildvcs=false -ldflags='-s -w -buildid=' -o "$BIN_PATH.tmp.$$" ./cmd/xhttp-split
    )
    chmod 755 "$BIN_PATH.tmp.$$"
    mv -f "$BIN_PATH.tmp.$$" "$BIN_PATH"
    compute_source_hash > "$SRC_HASH_FILE" 2>/dev/null || true
    log_ok "Built and installed xhttp-split ($arch_go) from source."
}

ensure_binary() {
    local cur_hash prev_hash=""
    cur_hash="$(compute_source_hash)"
    [ -f "$SRC_HASH_FILE" ] && prev_hash="$(cat "$SRC_HASH_FILE" 2>/dev/null || true)"
    if [ "$BUILD_FROM_SOURCE" -eq 0 ] && [ -x "$BIN_PATH" ] && [ "$cur_hash" != "none" ] && [ "$cur_hash" = "$prev_hash" ]; then
        return 0
    fi
    build_binary_from_source
}

validate_inputs() {
    if ! [[ "$TUNNEL_ID" =~ ^[0-9]+$ ]] || [ "$TUNNEL_ID" -lt 1 ] || [ "$TUNNEL_ID" -gt 254 ]; then
        log_err "Tunnel ID must be an integer between 1 and 254."
        exit 1
    fi
    if ! [[ "$PORT" =~ ^[0-9]+$ ]] || [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
        log_err "Backhaul port must be between 1 and 65535."
        exit 1
    fi
    if ! [[ "$PUBLIC_PORT" =~ ^[0-9]+$ ]] || [ "$PUBLIC_PORT" -lt 1 ] || [ "$PUBLIC_PORT" -gt 65535 ]; then
        log_err "Public HTTPS port must be between 1 and 65535."
        exit 1
    fi
    if ! [[ "$DOWNLOAD_PORT" =~ ^[0-9]+$ ]] || [ "$DOWNLOAD_PORT" -lt 0 ] || [ "$DOWNLOAD_PORT" -gt 65535 ]; then
        log_err "Download HTTPS port must be between 0 and 65535."
        exit 1
    fi
    if [ "$ROLE" != "iran" ] && [ "$ROLE" != "kharej" ]; then
        log_err "Role must be 'iran' or 'kharej'."
        exit 1
    fi
    DIRECTION="$(printf '%s' "$DIRECTION" | tr '[:upper:]' '[:lower:]')"
    if [ "$DIRECTION" != "direct" ] && [ "$DIRECTION" != "reverse" ]; then
        log_err "Direction must be 'direct' or 'reverse'."
        exit 1
    fi
    SECURITY_MODE="$(printf '%s' "$SECURITY_MODE" | tr '[:upper:]' '[:lower:]')"
    if [ "$SECURITY_MODE" != "tls" ] && [ "$SECURITY_MODE" != "reality" ]; then
        log_err "Security mode must be 'tls' or 'reality'."
        exit 1
    fi
    if ! validate_ipv4 "$LOCAL_REAL" || ! validate_ipv4 "$REMOTE_REAL"; then
        log_err "Both --local-ip and --remote-ip must be valid IPv4 addresses."
        exit 1
    fi
    if [[ "$ROUTE_PATH" != /* ]]; then
        log_err "Route path must start with '/'."
        exit 1
    fi
    if ! [[ "$MAX_AGE" =~ ^[0-9]+$ ]] || { [ "$MAX_AGE" -ne 0 ] && { [ "$MAX_AGE" -lt 30 ] || [ "$MAX_AGE" -gt 86400 ]; }; }; then
        log_err "Max age must be 0 or between 30 and 86400 seconds."
        exit 1
    fi
    if ! [[ "$MAX_STREAMS" =~ ^[0-9]+$ ]]; then
        log_err "Max streams must be a non-negative integer."
        exit 1
    fi
}

write_configs_and_unit() {
    local tid="$1"
    local name="xhttp-$tid"
    local certs_dir="$CERTS_BASE/$name"
    local json_path="$CONF_DIR/$name.json"
    local env_path="$CONF_DIR/$name.env"
    local svc_name="xhttp-split-$tid.service"
    local unit_path="/etc/systemd/system/$svc_name"

    mkdir -p "$CONF_DIR" "$certs_dir"
    chmod 700 "$certs_dir"

    local relay_role="upload"
    local listen_addr="0.0.0.0:${PUBLIC_PORT}"
    local backhaul_addr="${REMOTE_REAL}:${PORT}"
    local backhaul_listen_addr=""
    if [ "$ROLE" = "kharej" ]; then
        relay_role="exit"
        if [ "$DIRECTION" = "reverse" ]; then
            listen_addr=""
            backhaul_addr="${REMOTE_REAL}:${PORT}"
        else
            listen_addr="0.0.0.0:${PORT}"
            backhaul_addr=""
        fi
    elif [ "$DIRECTION" = "reverse" ]; then
        backhaul_addr=""
        backhaul_listen_addr="0.0.0.0:${PORT}"
    fi

    local subnet="${SUBNET_PREFIX:-10.91.$tid}"
    local local_tun remote_tun
    if [ "$ROLE" = "iran" ]; then
        local_tun="${subnet}.1/30"
        remote_tun="${subnet}.2/30"
    else
        local_tun="${subnet}.2/30"
        remote_tun="${subnet}.1/30"
    fi

    local status_port=$((19180 + tid))

    if [ ! -s "$certs_dir/link-ca.pem" ] || [ ! -s "$certs_dir/link-cert.pem" ] || [ ! -s "$certs_dir/link-key.pem" ]; then
        log_warn "Pre-provisioned mTLS certs missing in $certs_dir; generating local mTLS bundle (standalone mode)..."
        local bundle_tmp
        bundle_tmp=$(mktemp -d)
        "$BIN_PATH" init-certs --out "$bundle_tmp" --host "xhttp-exit.internal" --ip "$([ "$ROLE" = "kharej" ] && echo "$LOCAL_REAL" || echo "$REMOTE_REAL")"
        cp -f "$bundle_tmp/link-ca.pem" "$certs_dir/link-ca.pem"
        if [ "$ROLE" = "kharej" ]; then
            cp -f "$bundle_tmp/exit-cert.pem" "$certs_dir/link-cert.pem"
            cp -f "$bundle_tmp/exit-key.pem" "$certs_dir/link-key.pem"
        else
            cp -f "$bundle_tmp/upload-cert.pem" "$certs_dir/link-cert.pem"
            cp -f "$bundle_tmp/upload-key.pem" "$certs_dir/link-key.pem"
        fi
        chmod 644 "$certs_dir/link-ca.pem" "$certs_dir/link-cert.pem"
        chmod 600 "$certs_dir/link-key.pem"
        rm -rf -- "$bundle_tmp"
    fi

    local eff_cert="$CERT_FILE"
    local eff_key="$KEY_FILE"
    if [ "$SECURITY_MODE" = "tls" ] && { [ "$ROLE" = "iran" ] || { [ "$ROLE" = "kharej" ] && [ "$DOWNLOAD_PORT" -gt 0 ]; }; }; then
        local target_dom="$UPLOAD_DOMAIN"
        if [ "$ROLE" = "kharej" ]; then
            target_dom="${DOWNLOAD_TLS_NAME:-$DOWNLOAD_DOMAIN}"
        fi
        if [ -n "$eff_cert" ] && [ -n "$eff_key" ] && [ -s "$eff_cert" ] && [ -s "$eff_key" ]; then
            :
        else
            eff_cert=""
            eff_key=""
            if [ -n "$target_dom" ] && ! validate_ipv4 "$target_dom"; then
                if [ -s "/root/cert/$target_dom/fullchain.pem" ] && [ -s "/root/cert/$target_dom/privkey.pem" ]; then
                    eff_cert="/root/cert/$target_dom/fullchain.pem"
                    eff_key="/root/cert/$target_dom/privkey.pem"
                elif [ -s "/etc/letsencrypt/live/$target_dom/fullchain.pem" ] && [ -s "/etc/letsencrypt/live/$target_dom/privkey.pem" ]; then
                    eff_cert="/etc/letsencrypt/live/$target_dom/fullchain.pem"
                    eff_key="/etc/letsencrypt/live/$target_dom/privkey.pem"
                fi
            fi
            if { [ -z "$eff_cert" ] || [ -z "$eff_key" ]; } && { [ -z "$target_dom" ] || [ "$target_dom" = "$LOCAL_REAL" ]; }; then
                if [ -s "/root/cert/ip/fullchain.pem" ] && [ -s "/root/cert/ip/privkey.pem" ]; then
                    eff_cert="/root/cert/ip/fullchain.pem"
                    eff_key="/root/cert/ip/privkey.pem"
                fi
            fi
        fi
        if [ -z "$eff_cert" ] || [ -z "$eff_key" ] || [ ! -s "$eff_cert" ] || [ ! -s "$eff_key" ]; then
            eff_cert="$certs_dir/public.pem"
            eff_key="$certs_dir/public.key"
            if [ ! -s "$eff_cert" ] || [ ! -s "$eff_key" ]; then
                log_warn "Public TLS cert/key not provided or missing; generating fallback self-signed cert in $eff_cert"
                local fb_dom="${target_dom:-$LOCAL_REAL}"
                "$BIN_PATH" self-signed --cert "$eff_cert" --key "$eff_key" --domain "$fb_dom"
            fi
        fi
    fi

    python3 - "$json_path" "$relay_role" "$listen_addr" "$backhaul_addr" "$status_port" \
        "$eff_cert" "$eff_key" "$certs_dir/link-ca.pem" "$certs_dir/link-cert.pem" "$certs_dir/link-key.pem" \
        "$ROUTE_PATH" "$INBOUND_TARGET" "$MAX_AGE" "$PREWARM" "$MAX_STREAMS" "$FRONT_CIDRS" "$DOWNLOAD_PORT" "$SECURITY_MODE" "$DIRECTION" "$backhaul_listen_addr" <<'PY'
import json, sys
(
    out_path, role, listen_addr, backhaul_addr, status_port,
    pub_cert, pub_key, ca_file, link_cert, link_key,
    route_path, inbound_target, max_age, prewarm, max_streams, front_cidrs, dl_port, sec_mode, direction, bh_listen
) = sys.argv[1:]

cidrs = [c.strip() for c in front_cidrs.split(",") if c.strip()]
routes = {route_path: (inbound_target if role == "exit" else "")}
cfg = {
    "role": role,
    "direction": direction,
    "security_mode": sec_mode,
    "status_listen": f"127.0.0.1:{int(status_port)}",
    "link_ca_file": ca_file,
    "link_cert_file": link_cert,
    "link_key_file": link_key,
    "link_server_name": "xhttp-exit.internal",
    "inbound_routes": routes,
    "backhaul_max_age_seconds": int(max_age),
    "backhaul_prewarm": prewarm in ("1", "true", "yes"),
    "max_streams": int(max_streams),
}
if listen_addr:
    cfg["listen_addr"] = listen_addr
if cidrs:
    cfg["allowed_front_cidrs"] = cidrs
if role == "upload":
    if direction == "reverse":
        cfg["backhaul_listen_addr"] = bh_listen
    else:
        cfg["backhaul_addr"] = backhaul_addr
    if sec_mode != "reality":
        cfg["public_cert_file"] = pub_cert
        cfg["public_key_file"] = pub_key
else:
    if direction == "reverse":
        cfg["backhaul_addr"] = backhaul_addr
    if int(dl_port) > 0:
        cfg["download_listen_addr"] = f"0.0.0.0:{int(dl_port)}"
        if sec_mode != "reality":
            cfg["public_cert_file"] = pub_cert
            cfg["public_key_file"] = pub_key

with open(out_path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2)
PY
    chmod 640 "$json_path"

    cat > "$env_path" <<EOF
TUNNEL_ID="$tid"
ROLE="$ROLE"
MODE="$relay_role"
DIRECTION="$DIRECTION"
SECURITY_MODE="$SECURITY_MODE"
IFNAME="xhttp$tid"
LOCAL_REAL="$LOCAL_REAL"
REMOTE_REAL="$REMOTE_REAL"
IF_WAN="$IF_WAN"
LOCAL_TUN="$local_tun"
REMOTE_TUN="$remote_tun"
MTU="$MTU"
PORT="$PORT"
PUBLIC_PORT="$PUBLIC_PORT"
DOWNLOAD_PORT="$DOWNLOAD_PORT"
UPLOAD_DOMAIN="$UPLOAD_DOMAIN"
DOWNLOAD_DOMAIN="$DOWNLOAD_DOMAIN"
DOWNLOAD_TLS_NAME="$DOWNLOAD_TLS_NAME"
ROUTE_PATH="$ROUTE_PATH"
INBOUND_TARGET="$INBOUND_TARGET"
CERT_FILE="$eff_cert"
KEY_FILE="$eff_key"
MAX_AGE="$MAX_AGE"
PREWARM="$PREWARM"
MAX_STREAMS="$MAX_STREAMS"
FRONT_CIDRS="$FRONT_CIDRS"
STATUS_PORT="$status_port"
EOF
    chmod 640 "$env_path"

    cat > "$unit_path" <<EOF
[Unit]
Description=XForwarder XHTTP Split-Upload Relay (#$tid)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
LimitNOFILE=1048576
ExecStart=$BIN_PATH serve -c $json_path
Restart=on-failure
RestartSec=2s
TimeoutStopSec=10s

[Install]
WantedBy=multi-user.target
EOF

    systemctl daemon-reload
    systemctl enable "$svc_name" >/dev/null 2>&1 || true
    systemctl restart "$svc_name"

    for _ in 1 2 3 4 5 6 7 8 9 10; do
        if systemctl is-active --quiet "$svc_name" && "$BIN_PATH" status -c "$json_path" >/dev/null 2>&1; then
            log_ok "xhttp-split #$tid ($relay_role) is active on $listen_addr"
            return 0
        fi
        sleep 0.5
    done
    journalctl -u "$svc_name" -n 20 --no-pager >&2 || true
    log_err "Service $svc_name failed readiness check."
    exit 1
}

lifecycle_action() {
    local tid="$1"
    local act="$2"
    local svc="xhttp-split-${tid}.service"
    case "$act" in
        start|stop|restart)
            systemctl "$act" "$svc"
            log_ok "Executed systemctl $act $svc"
            ;;
        status)
            systemctl status "$svc" --no-pager || true
            if [ -f "$CONF_DIR/xhttp-${tid}.json" ] && [ -x "$BIN_PATH" ]; then
                "$BIN_PATH" status -c "$CONF_DIR/xhttp-${tid}.json" || true
            fi
            ;;
        optimize)
            if [ -f "$CONF_DIR/xhttp-${tid}.env" ]; then
                ensure_binary
                systemctl restart "$svc"
                log_ok "Rebuilt/restarted $svc"
            else
                log_err "Config $CONF_DIR/xhttp-${tid}.env not found."
                exit 1
            fi
            ;;
        uninstall)
            systemctl disable --now "$svc" >/dev/null 2>&1 || true
            rm -f "/etc/systemd/system/$svc"
            rm -f "$CONF_DIR/xhttp-${tid}.json" "$CONF_DIR/xhttp-${tid}.env"
            rm -rf "$CERTS_BASE/xhttp-${tid}"
            systemctl daemon-reload >/dev/null 2>&1 || true
            log_ok "Removed xhttp-split #$tid"
            ;;
        *)
            log_err "Unknown action '$act'"
            exit 1
            ;;
    esac
}

parse_args() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --non-interactive) NON_INTERACTIVE=1 ;;
            --action) ACTION="${2:-}"; shift ;;
            --id) TUNNEL_ID="${2:-}"; shift ;;
            --role) ROLE="${2:-}"; shift ;;
            --direction) DIRECTION="${2:-}"; shift ;;
            --security-mode) SECURITY_MODE="${2:-}"; shift ;;
            --local-ip) LOCAL_REAL="${2:-}"; shift ;;
            --remote-ip) REMOTE_REAL="${2:-}"; shift ;;
            --wan) IF_WAN="${2:-}"; shift ;;
            --subnet) SUBNET_PREFIX="${2:-}"; shift ;;
            --mtu) MTU="${2:-}"; shift ;;
            --port) PORT="${2:-}"; shift ;;
            --public-port) PUBLIC_PORT="${2:-}"; shift ;;
            --download-port) DOWNLOAD_PORT="${2:-}"; shift ;;
            --upload-domain) UPLOAD_DOMAIN="${2:-}"; shift ;;
            --download-domain) DOWNLOAD_DOMAIN="${2:-}"; shift ;;
            --download-tls-name) DOWNLOAD_TLS_NAME="${2:-}"; shift ;;
            --route-path) ROUTE_PATH="${2:-}"; shift ;;
            --inbound-target) INBOUND_TARGET="${2:-}"; shift ;;
            --cert-file) CERT_FILE="${2:-}"; shift ;;
            --key-file) KEY_FILE="${2:-}"; shift ;;
            --max-age) MAX_AGE="${2:-}"; shift ;;
            --prewarm) PREWARM="${2:-}"; shift ;;
            --max-streams) MAX_STREAMS="${2:-}"; shift ;;
            --front-cidrs) FRONT_CIDRS="${2:-}"; shift ;;
            --build) BUILD_FROM_SOURCE=1 ;;
            *) log_err "Unknown flag: $1"; exit 2 ;;
        esac
        shift
    done
}

interactive_menu() {
    echo "=== XForwarder XHTTP Split-Upload Relay ==="
    echo "1) Install Iran (Upload Relay)"
    echo "2) Install Kharej (Exit Relay)"
    echo "3) Status"
    echo "4) Uninstall"
    read -r -p "Select option [1-4]: " choice
    case "$choice" in
        1|2)
            ROLE=$([ "$choice" = "1" ] && echo "iran" || echo "kharej")
            read -r -p "Tunnel ID [1]: " in_id; TUNNEL_ID="${in_id:-1}"
            IF_WAN=$(detect_wan_iface)
            def_ip=$(detect_wan_ip "$IF_WAN")
            read -r -p "Local Public IPv4 [$def_ip]: " in_lip; LOCAL_REAL="${in_lip:-$def_ip}"
            read -r -p "Remote Public IPv4: " REMOTE_REAL
            read -r -p "Backhaul mTLS Port [9443]: " in_port; PORT="${in_port:-9443}"
            read -r -p "Route Path [/xhttp]: " in_rp; ROUTE_PATH="${in_rp:-/xhttp}"
            if [ "$ROLE" = "iran" ]; then
                read -r -p "Public HTTPS Port [443]: " in_pp; PUBLIC_PORT="${in_pp:-443}"
                read -r -p "Upload Domain: " UPLOAD_DOMAIN
                read -r -p "TLS Fullchain Path (optional): " CERT_FILE
                read -r -p "TLS Privkey Path (optional): " KEY_FILE
            else
                read -r -p "Local Xray XHTTP Target [127.0.0.1:19101]: " in_tgt; INBOUND_TARGET="${in_tgt:-127.0.0.1:19101}"
            fi
            ACTION="install"
            ;;
        3)
            read -r -p "Tunnel ID [1]: " in_id; TUNNEL_ID="${in_id:-1}"
            ACTION="status"
            ;;
        4)
            read -r -p "Tunnel ID [1]: " in_id; TUNNEL_ID="${in_id:-1}"
            ACTION="uninstall"
            ;;
        *) exit 0 ;;
    esac
}

require_root
parse_args "$@"
if [ "$NON_INTERACTIVE" -eq 0 ] && [ "$ACTION" = "menu" ]; then
    interactive_menu
fi

case "$ACTION" in
    install)
        [ -n "$IF_WAN" ] || IF_WAN="$(detect_wan_iface)"
        validate_inputs
        ensure_binary
        write_configs_and_unit "$TUNNEL_ID"
        ;;
    start|stop|restart|status|optimize|uninstall)
        if ! [[ "$TUNNEL_ID" =~ ^[0-9]+$ ]] || [ "$TUNNEL_ID" -lt 1 ] || [ "$TUNNEL_ID" -gt 254 ]; then
            log_err "Invalid Tunnel ID '$TUNNEL_ID'"
            exit 1
        fi
        lifecycle_action "$TUNNEL_ID" "$ACTION"
        ;;
    *)
        log_err "Unsupported action '$ACTION'"
        exit 2
        ;;
esac
