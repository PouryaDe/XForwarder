#!/usr/bin/env bash
# XForwarder DaggerCore 5.2 DCPI / IPX L3 Tunnel Manager
# Downloads Linux-only daggercore binary (amd64/arm64) from GitHub at install time,
# configures virtual_ip (dcvip<ID>, /30, MTU 1280) with DX + AES-256-GCM + DCPI XOR mask,
# and isolates dcpi/gre ICMP-unreachable suppression inside table ip xfwd_dcpi_<ID>.
set -Eeuo pipefail

BIN_PATH="/usr/local/bin/daggercore"
BIN_HASH_FILE="/usr/local/bin/.daggercore.sha256"
CONF_DIR="/etc/dagger-dcpi"
DEFAULT_REPO_URL="${DAGGERCORE_REPO_URL:-https://github.com/PouryaDe/DaggerConnect}"
DEFAULT_VERSION="${DAGGERCORE_VERSION:-latest}"

NON_INTERACTIVE=0
ACTION="menu"
TUNNEL_ID="1"
ROLE=""
DIRECTION="direct"
LOCAL_REAL=""
REMOTE_REAL=""
IF_WAN=""
SUBNET_PREFIX=""
MTU="1280"
IPX_MODE="icmp"
DCPI_MODE=1
PORT="8443"
PSK=""
LOCAL_SPOOF=""
REMOTE_SPOOF=""
BINARY_URL="${DAGGERCORE_BINARY_URL:-}"
BINARY_PATH=""
REPO_URL="$DEFAULT_REPO_URL"

_DCPI_WORK_DIR=""
cleanup_dcpi_workdir() {
    if [ -n "$_DCPI_WORK_DIR" ] && [ -d "$_DCPI_WORK_DIR" ]; then
        rm -rf "$_DCPI_WORK_DIR"
    fi
    _DCPI_WORK_DIR=""
}

validate_https_linux_url() {
    python3 - "$1" <<'PY'
import sys, urllib.parse
u = urllib.parse.urlparse(sys.argv[1].strip())
if u.scheme.lower() != "https" or not u.hostname:
    sys.exit(1)
if u.path.lower().endswith(".exe"):
    sys.exit(1)
PY
}

validate_psk_safe() {
    local psk="$1"
    python3 - "$psk" <<'PY'
import sys
s = sys.argv[1]
if not (8 <= len(s) <= 128):
    sys.exit(1)
if any(c in s for c in ('"', "'", "\\", "\n", "\r")):
    sys.exit(1)
PY
}

validate_subnet_prefix() {
    python3 - "$1" <<'PY'
import ipaddress, sys
s = sys.argv[1].strip()
if not s:
    sys.exit(0)
if s.count(".") == 2:
    s = s + ".0/30"
try:
    net = ipaddress.IPv4Network(s, strict=False)
except Exception:
    sys.exit(1)
if net.prefixlen != 30:
    sys.exit(1)
PY
}

format_addr_port() {
    local ip="$1"
    local p="$2"
    if [[ "$ip" == *:* ]]; then
        printf '[%s]:%s' "$ip" "$p"
    else
        printf '%s:%s' "$ip" "$p"
    fi
}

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

detect_arch() {
    local m
    m="$(uname -m)"
    case "$m" in
        x86_64|amd64) echo "amd64" ;;
        aarch64|arm64) echo "arm64" ;;
        *)
            log_err "Unsupported architecture '${m}'. Only Linux amd64 and arm64 are supported."
            exit 1
            ;;
    esac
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

validate_ipv6() {
    local ip="$1"
    python3 - "$ip" <<'PY'
import ipaddress, sys
try:
    ipaddress.IPv6Address(sys.argv[1].strip())
except Exception:
    sys.exit(1)
PY
}

verify_linux_elf() {
    local file="$1"
    local expected_arch="$2"
    python3 - "$file" "$expected_arch" <<'PY'
import os, struct, sys
path, arch = sys.argv[1], sys.argv[2]
if not os.path.isfile(path) or os.path.getsize(path) < 1048576:
    sys.exit(1)
with open(path, "rb") as f:
    hdr = f.read(20)
if len(hdr) < 20 or hdr[:4] != b"\x7fELF":
    sys.exit(1)
if hdr[4] != 2 or hdr[5] != 1:  # ELF64 little-endian
    sys.exit(1)
e_machine = struct.unpack("<H", hdr[18:20])[0]
expected = 0x3E if arch == "amd64" else 0xB7
if e_machine != expected:
    sys.exit(1)
PY
}

ensure_daggercore_binary() {
    local arch
    arch="$(detect_arch)"
    local asset="daggercore-linux-${arch}"

    # 1. Explicit local binary path override
    if [ -n "$BINARY_PATH" ]; then
        if [ ! -f "$BINARY_PATH" ]; then
            log_err "Specified --binary-path does not exist: ${BINARY_PATH}"
            exit 1
        fi
        if ! verify_linux_elf "$BINARY_PATH" "$arch"; then
            log_err "Binary at ${BINARY_PATH} is not a valid Linux ${arch} ELF executable."
            exit 1
        fi
        local tmp="${BIN_PATH}.tmp.$$"
        install -m 0755 "$BINARY_PATH" "$tmp"
        mv -f "$tmp" "$BIN_PATH"
        sha256sum "$BIN_PATH" | awk '{print $1}' > "$BIN_HASH_FILE"
        log_ok "Installed ${BIN_PATH} from local path (${arch})."
        return 0
    fi

    # 2. Reuse already-installed verified Linux binary when no explicit URL override is forced
    if [ -z "$BINARY_URL" ] && [ -x "$BIN_PATH" ] && verify_linux_elf "$BIN_PATH" "$arch"; then
        if [ ! -s "$BIN_HASH_FILE" ] && command -v sha256sum >/dev/null 2>&1; then
            sha256sum "$BIN_PATH" | awk '{print $1}' > "$BIN_HASH_FILE"
        fi
        log_info "Reusing existing Linux ${arch} binary at ${BIN_PATH}."
        return 0
    fi

    # 3. Download Linux-only binary from GitHub release (never Windows .exe)
    if ! command -v curl >/dev/null 2>&1; then
        log_err "curl is required to download ${asset} from GitHub."
        exit 1
    fi

    local dl_url="$BINARY_URL"
    local sums_url=""
    local clean_repo="${REPO_URL%/}"
    if [ -z "$dl_url" ]; then
        if [ "$DEFAULT_VERSION" = "latest" ]; then
            dl_url="${clean_repo}/releases/latest/download/${asset}"
            sums_url="${clean_repo}/releases/latest/download/SHA256SUMS"
        else
            dl_url="${clean_repo}/releases/download/${DEFAULT_VERSION}/${asset}"
            sums_url="${clean_repo}/releases/download/${DEFAULT_VERSION}/SHA256SUMS"
        fi
    fi

    if ! validate_https_linux_url "$dl_url"; then
        if printf '%s' "$dl_url" | grep -iqE '\.exe([?#]|$)'; then
            log_err "Refusing to download Windows binary URL: ${dl_url}"
        else
            log_err "Refusing non-HTTPS or invalid binary URL: ${dl_url}"
        fi
        exit 1
    fi

    local -a curl_hdr=()
    local gh_token="${DAGGERCORE_TOKEN:-}"
    if [ -z "$gh_token" ] && [ -f /etc/xforwarder/.repo_token ]; then
        gh_token="$(tr -d '\r\n' < /etc/xforwarder/.repo_token || true)"
    fi
    if [ -n "$gh_token" ] && printf '%s' "$dl_url" | grep -qE '^https://(api\.)?github\.com/'; then
        curl_hdr=(-H "Authorization: Bearer ${gh_token}")
    fi

    _DCPI_WORK_DIR="$(mktemp -d)"
    trap cleanup_dcpi_workdir EXIT
    local tmp_bin="${_DCPI_WORK_DIR}/${asset}"
    local tmp_sums="${_DCPI_WORK_DIR}/SHA256SUMS"

    log_info "Downloading ${asset} from ${dl_url} ..."
    if ! curl -fL --proto '=https' --proto-redir '=https' --retry 2 --connect-timeout 15 --max-time 70 "${curl_hdr[@]}" -o "$tmp_bin" "$dl_url"; then
        log_err "Failed to download ${asset} from ${dl_url}. Pass --binary-url <url> or --binary-path <local_file>."
        exit 1
    fi

    if ! verify_linux_elf "$tmp_bin" "$arch"; then
        log_err "Downloaded file from ${dl_url} is not a valid Linux ${arch} ELF binary (>=1MiB)."
        exit 1
    fi

    # SHA256SUMS verification when release publishes checksums (fail on network/mismatch; warn on 404)
    if [ -n "$sums_url" ]; then
        local http_code
        http_code="$(curl -sSL --proto '=https' --proto-redir '=https' --connect-timeout 10 --max-time 30 "${curl_hdr[@]}" -w '%{http_code}' -o "$tmp_sums" "$sums_url" || true)"
        http_code="${http_code:-000}"
        if [ "$http_code" = "200" ]; then
            local expected_sha actual_sha
            expected_sha="$(awk -v a="$asset" '$2 == a || $2 == "*"a {print $1; exit}' "$tmp_sums" || true)"
            if [ -z "$expected_sha" ]; then
                log_err "SHA256SUMS fetched but missing entry for ${asset}."
                exit 1
            fi
            if command -v sha256sum >/dev/null 2>&1; then
                actual_sha="$(sha256sum "$tmp_bin" | awk '{print $1}')"
                if [ "$expected_sha" != "$actual_sha" ]; then
                    log_err "SHA-256 mismatch for ${asset}: expected ${expected_sha}, got ${actual_sha}"
                    exit 1
                fi
                log_ok "Verified SHA-256 checksum for ${asset}."
            fi
        elif [ "$http_code" = "404" ]; then
            log_warn "SHA256SUMS not published for this release (HTTP 404); skipping checksum verification."
        else
            log_err "Failed to fetch SHA256SUMS from ${sums_url} (HTTP ${http_code})."
            exit 1
        fi
    fi

    local stage="${BIN_PATH}.tmp.$$"
    install -m 0755 "$tmp_bin" "$stage"
    mv -f "$stage" "$BIN_PATH"
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$BIN_PATH" | awk '{print $1}' > "$BIN_HASH_FILE"
    fi
    cleanup_dcpi_workdir
    trap - EXIT
    log_ok "Installed ${BIN_PATH} (${arch})."
}

nft_table_name() {
    echo "xfwd_dcpi_${TUNNEL_ID}"
}

apply_gre_icmp_guard() {
    local tbl
    tbl="$(nft_table_name)"
    remove_gre_icmp_guard
    if [ "$IPX_MODE" != "gre" ]; then
        return 0
    fi
    if ! command -v nft >/dev/null 2>&1; then
        log_warn "nft not found; skipping isolated ICMP proto-47 unreachable guard."
        return 0
    fi
    local ruleset
    ruleset=$(cat <<EOF
table ip ${tbl} {
    chain output {
        type filter hook output priority filter; policy accept;
        ip daddr ${REMOTE_REAL} icmp type destination-unreachable icmp code { prot-unreachable, port-unreachable } drop
    }
}
EOF
)
    if printf '%s\n' "$ruleset" | nft -c -f - >/dev/null 2>&1; then
        printf '%s\n' "$ruleset" | nft -f -
        log_ok "Applied isolated NFTables guard: table ip ${tbl}"
    else
        log_warn "Could not validate NFTables guard for table ip ${tbl}; continuing."
    fi
}

remove_gre_icmp_guard() {
    local tbl
    tbl="$(nft_table_name)"
    if command -v nft >/dev/null 2>&1; then
        nft delete table ip "$tbl" 2>/dev/null || true
    fi
}

write_configs() {
    local ifname="dcvip${TUNNEL_ID}"
    local base_prefix="${SUBNET_PREFIX:-10.94.${TUNNEL_ID}.0/30}"
    if [[ "$base_prefix" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        base_prefix="${base_prefix}.0/30"
    fi
    local net_base="${base_prefix%/*}"
    local oct1 oct2 oct3 oct4
    IFS='.' read -r oct1 oct2 oct3 oct4 <<< "$net_base"
    local base_oct=$(( 10#$oct4 & 252 ))
    local ir_tun="${oct1}.${oct2}.${oct3}.$(( base_oct + 1 ))"
    local kh_tun="${oct1}.${oct2}.${oct3}.$(( base_oct + 2 ))"
    local local_tun peer_tun dc_mode
    if [ "$ROLE" = "iran" ]; then
        local_tun="${ir_tun}/30"
        peer_tun="${kh_tun}"
        dc_mode="server"
    else
        local_tun="${kh_tun}/30"
        peer_tun="${ir_tun}"
        dc_mode="client"
    fi

    local transport_name="dcpi"
    local dcpi_bool="true"
    if [ "$DCPI_MODE" -eq 0 ]; then
        transport_name="ipx"
        dcpi_bool="false"
    fi

    local proto58_bool="false"
    local ipx_mode_yaml="$IPX_MODE"
    if [ "$IPX_MODE" = "proto58" ]; then
        proto58_bool="true"
    fi

    mkdir -p "$CONF_DIR"
    chmod 0700 "$CONF_DIR"
    local env_file="${CONF_DIR}/dcpi-${TUNNEL_ID}.env"
    local yaml_file="${CONF_DIR}/dcpi-${TUNNEL_ID}.yaml"
    local tmp_env="${env_file}.tmp.$$"
    local tmp_yaml="${yaml_file}.tmp.$$"

    cat > "$tmp_env" <<EOF
TUNNEL_ID=${TUNNEL_ID}
ROLE=${ROLE}
IFNAME=${ifname}
DIRECTION=${DIRECTION}
TRANSPORT=${transport_name}
IPX_MODE=${IPX_MODE}
DCPI_MODE=${DCPI_MODE}
LOCAL_REAL=${LOCAL_REAL}
REMOTE_REAL=${REMOTE_REAL}
LOCAL_TUN=${local_tun}
REMOTE_TUN=${peer_tun}
SUBNET_PREFIX=${base_prefix}
MTU=${MTU}
PORT=${PORT}
IF_WAN=${IF_WAN}
LOCAL_SPOOF=${LOCAL_SPOOF}
REMOTE_SPOOF=${REMOTE_SPOOF}
EOF
    chmod 0600 "$tmp_env"
    mv -f "$tmp_env" "$env_file"

    local listen_addr peer_addr
    listen_addr="$(format_addr_port "0.0.0.0" "$PORT")"
    peer_addr="$(format_addr_port "$REMOTE_REAL" "$PORT")"
    if [ "$IPX_MODE" = "icmp" ] || [ "$IPX_MODE" = "gre" ] || [ "$IPX_MODE" = "proto58" ] || [ "$IPX_MODE" = "ipip" ]; then
        listen_addr="$(format_addr_port "$LOCAL_REAL" "0")"
        peer_addr="$(format_addr_port "$REMOTE_REAL" "0")"
    fi

    local spoof_yaml=""
    if [ "$IPX_MODE" != "proto58" ] && { [ -n "$LOCAL_SPOOF" ] || [ -n "$REMOTE_SPOOF" ]; }; then
        spoof_yaml=$(printf '  spoof_src_ip: "%s"\n  spoof_dst_ip: "%s"' "$LOCAL_SPOOF" "$REMOTE_SPOOF")
    fi

    local role_block=""
    if [ "$dc_mode" = "server" ]; then
        if [ "$DIRECTION" = "direct" ]; then
            role_block=$(cat <<EOF
listeners:
  - id: "dcpi-${TUNNEL_ID}"
    addr: "${peer_addr}"
    direction: "direct"
    transport: "${transport_name}"
    psk: "${PSK}"
EOF
)
        else
            role_block=$(cat <<EOF
listen: "${listen_addr}"
listeners:
  - id: "dcpi-${TUNNEL_ID}"
    addr: "${listen_addr}"
    direction: "reverse"
    transport: "${transport_name}"
    psk: "${PSK}"
EOF
)
        fi
    else
        if [ "$DIRECTION" = "direct" ]; then
            role_block=$(cat <<EOF
listen: "${listen_addr}"
paths:
  - id: "dcpi-${TUNNEL_ID}"
    transport: "${transport_name}"
    addr: "${peer_addr}"
    listen_addr: "${listen_addr}"
    direction: "direct"
    psk: "${PSK}"
    connection_pool: 1
    retry_interval: 2
    dial_timeout: 10
EOF
)
        else
            role_block=$(cat <<EOF
paths:
  - id: "dcpi-${TUNNEL_ID}"
    transport: "${transport_name}"
    addr: "${peer_addr}"
    direction: "reverse"
    psk: "${PSK}"
    connection_pool: 1
    aggressive_pool: true
    retry_interval: 2
    dial_timeout: 10
EOF
)
        fi
    fi

    cat > "$tmp_yaml" <<EOF
profile_id: "xfwd-dcpi-${TUNNEL_ID}"
mode: "${dc_mode}"
direction: "${DIRECTION}"
transport: "${transport_name}"
psk: "${PSK}"
log_level: "info"
${role_block}
ipx:
  mode: "${ipx_mode_yaml}"
  profile: "${ipx_mode_yaml}"
  dcpi_mode: ${dcpi_bool}
  proto58: ${proto58_bool}
  listen_ip: "${LOCAL_REAL}"
  dst_ip: "${REMOTE_REAL}"
  interface: "${IF_WAN}"
  sock_buf: 4194304
${spoof_yaml}
kcp:
  nodelay: 1
  interval: 15
  resend: 2
  nc: 1
  sndwnd: 256
  rcvwnd: 256
virtual_ip:
  enabled: true
  name: "${ifname}"
  local: "${local_tun}"
  peer: "${peer_tun}"
  mtu: ${MTU}
EOF
    chmod 0600 "$tmp_yaml"
    mv -f "$tmp_yaml" "$yaml_file"

    if ! "$BIN_PATH" -c "$yaml_file" -check >/dev/null 2>&1; then
        log_err "DaggerCore config validation failed for ${yaml_file}:"
        "$BIN_PATH" -c "$yaml_file" -check >&2 || true
        rm -f "$env_file" "$yaml_file"
        exit 1
    fi
    log_ok "Validated DaggerCore configuration: ${yaml_file}"
}

write_systemd_unit() {
    local svc_name="dagger-dcpi-${TUNNEL_ID}"
    local unit_path="/etc/systemd/system/${svc_name}.service"
    local yaml_file="${CONF_DIR}/dcpi-${TUNNEL_ID}.yaml"
    local tmp_unit="${unit_path}.tmp.$$"

    cat > "$tmp_unit" <<EOF
[Unit]
Description=XForwarder DaggerCore DCPI Tunnel #${TUNNEL_ID} (dcvip${TUNNEL_ID})
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=${BIN_PATH} -c ${yaml_file}
Restart=always
RestartSec=3
LimitNOFILE=65536
MemoryMax=128M
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF
    chmod 0644 "$tmp_unit"
    mv -f "$tmp_unit" "$unit_path"
    systemctl daemon-reload
    systemctl enable "${svc_name}.service" >/dev/null 2>&1 || true
    systemctl restart "${svc_name}.service"
    sleep 1
    if ! systemctl is-active --quiet "${svc_name}.service"; then
        log_err "Service ${svc_name}.service failed to start."
        journalctl -u "${svc_name}.service" -n 20 --no-pager >&2 || true
        systemctl disable "${svc_name}.service" >/dev/null 2>&1 || true
        rm -f "$unit_path"
        remove_gre_icmp_guard
        exit 1
    fi
    log_ok "Service ${svc_name}.service is active (interface dcvip${TUNNEL_ID})."
}

do_install() {
    require_root
    if [ -z "$ROLE" ] || { [ "$ROLE" != "iran" ] && [ "$ROLE" != "kharej" ]; }; then
        log_err "--role must be 'iran' or 'kharej'"
        exit 1
    fi
    if ! [[ "$TUNNEL_ID" =~ ^[0-9]+$ ]] || [ "$TUNNEL_ID" -lt 1 ] || [ "$TUNNEL_ID" -gt 254 ]; then
        log_err "--id must be between 1 and 254"
        exit 1
    fi
    if [ -z "$IF_WAN" ]; then
        IF_WAN="$(detect_wan_iface)"
    fi
    if [ -z "$LOCAL_REAL" ]; then
        LOCAL_REAL="$(detect_wan_ip "$IF_WAN")"
    fi
    if [ "$IPX_MODE" = "proto58" ]; then
        if ! validate_ipv6 "$LOCAL_REAL" || ! validate_ipv6 "$REMOTE_REAL"; then
            log_err "Valid IPv6 --local-ip and --remote-ip are required for proto58 mode."
            exit 1
        fi
    else
        if ! validate_ipv4 "$LOCAL_REAL" || ! validate_ipv4 "$REMOTE_REAL"; then
            log_err "Valid IPv4 --local-ip and --remote-ip are required."
            exit 1
        fi
    fi
    if [ -n "$IF_WAN" ] && ! [[ "$IF_WAN" =~ ^[a-zA-Z0-9_.-]+$ ]]; then
        log_err "Invalid interface name '${IF_WAN}'."
        exit 1
    fi
    if ! validate_psk_safe "$PSK"; then
        log_err "--psk must be 8-128 characters without quotes, backslashes, or newlines."
        exit 1
    fi
    if [ "$DCPI_MODE" != "0" ] && [ "$DCPI_MODE" != "1" ]; then
        log_err "--dcpi must be 0 or 1."
        exit 1
    fi
    if [ -n "$SUBNET_PREFIX" ] && ! validate_subnet_prefix "$SUBNET_PREFIX"; then
        log_err "Invalid --subnet '${SUBNET_PREFIX}' (expected A.B.C or A.B.C.D/30)."
        exit 1
    fi
    if [ -n "$LOCAL_SPOOF" ] && ! validate_ipv4 "$LOCAL_SPOOF"; then
        log_err "Invalid --local-spoof IPv4 '${LOCAL_SPOOF}'."
        exit 1
    fi
    if [ -n "$REMOTE_SPOOF" ] && ! validate_ipv4 "$REMOTE_SPOOF"; then
        log_err "Invalid --remote-spoof IPv4 '${REMOTE_SPOOF}'."
        exit 1
    fi
    case "$IPX_MODE" in
        icmp|gre|proto58|ipip|udp|tcp|bip) ;;
        *)
            log_err "Unsupported --ipx-mode '${IPX_MODE}'."
            exit 1
            ;;
    esac
    case "$DIRECTION" in
        direct|reverse) ;;
        *)
            log_err "Unsupported --direction '${DIRECTION}' (expected direct or reverse)."
            exit 1
            ;;
    esac

    if [ "$IPX_MODE" = "icmp" ] || [ "$IPX_MODE" = "gre" ] || [ "$IPX_MODE" = "proto58" ] || [ "$IPX_MODE" = "ipip" ]; then
        PORT="0"
    elif ! [[ "$PORT" =~ ^[0-9]+$ ]] || [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
        log_err "--port must be 1..65535 for ipx-mode '${IPX_MODE}'."
        exit 1
    fi

    if ! [[ "$MTU" =~ ^[0-9]+$ ]] || [ "$MTU" -lt 576 ] || [ "$MTU" -gt 1400 ]; then
        log_err "--mtu must be between 576 and 1400."
        exit 1
    fi

    ensure_daggercore_binary
    write_configs
    apply_gre_icmp_guard
    write_systemd_unit
    log_ok "DaggerCore DCPI tunnel #${TUNNEL_ID} (dcvip${TUNNEL_ID}, ${IPX_MODE}, dcpi=${DCPI_MODE}) ready."
}

do_uninstall() {
    require_root
    local svc_name="dagger-dcpi-${TUNNEL_ID}"
    systemctl stop "${svc_name}.service" 2>/dev/null || true
    systemctl disable "${svc_name}.service" 2>/dev/null || true
    rm -f "/etc/systemd/system/${svc_name}.service"
    rm -f "${CONF_DIR}/dcpi-${TUNNEL_ID}.env" "${CONF_DIR}/dcpi-${TUNNEL_ID}.yaml"
    systemctl daemon-reload 2>/dev/null || true
    remove_gre_icmp_guard
    ip link del "dcvip${TUNNEL_ID}" 2>/dev/null || true
    log_ok "Removed DaggerCore DCPI tunnel #${TUNNEL_ID}."
}

do_status() {
    local svc_name="dagger-dcpi-${TUNNEL_ID}"
    systemctl status "${svc_name}.service" --no-pager || true
    ip addr show dev "dcvip${TUNNEL_ID}" 2>/dev/null || true
}

do_service_action() {
    require_root
    local act="$1"
    local svc_name="dagger-dcpi-${TUNNEL_ID}"
    systemctl "$act" "${svc_name}.service"
    log_ok "Executed '${act}' on ${svc_name}.service"
}

parse_args() {
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --non-interactive) NON_INTERACTIVE=1; shift ;;
            --action|--id|--role|--direction|--local-ip|--remote-ip|--wan|--subnet|--mtu|--ipx-mode|--dcpi|--port|--psk|--local-spoof|--remote-spoof|--binary-url|--binary-path|--repo-url)
                if [ "$#" -lt 2 ]; then
                    log_err "Missing value for argument: $1"
                    exit 1
                fi
                case "$1" in
                    --action) ACTION="$2" ;;
                    --id) TUNNEL_ID="$2" ;;
                    --role) ROLE="$2" ;;
                    --direction) DIRECTION="$2" ;;
                    --local-ip) LOCAL_REAL="$2" ;;
                    --remote-ip) REMOTE_REAL="$2" ;;
                    --wan) IF_WAN="$2" ;;
                    --subnet) SUBNET_PREFIX="$2" ;;
                    --mtu) MTU="$2" ;;
                    --ipx-mode) IPX_MODE="${2,,}" ;;
                    --dcpi) DCPI_MODE="$2" ;;
                    --port) PORT="$2" ;;
                    --psk) PSK="$2" ;;
                    --local-spoof) LOCAL_SPOOF="$2" ;;
                    --remote-spoof) REMOTE_SPOOF="$2" ;;
                    --binary-url) BINARY_URL="$2" ;;
                    --binary-path) BINARY_PATH="$2" ;;
                    --repo-url) REPO_URL="$2" ;;
                esac
                shift 2
                ;;
            -h|--help)
                echo "Usage: $0 --non-interactive --action install|uninstall|reconfigure|start|stop|restart|status --id <1-254> --role iran|kharej --local-ip <ip> --remote-ip <ip> --ipx-mode icmp|gre|proto58|ipip|udp|tcp|bip --dcpi 0|1 --psk <secret> [--mtu 1280] [--direction direct|reverse] [--port 8443] [--binary-url <url>] [--binary-path <file>]"
                exit 0
                ;;
            *)
                log_err "Unknown argument: $1"
                exit 1
                ;;
        esac
    done
}

main() {
    parse_args "$@"
    if [ "$NON_INTERACTIVE" -eq 0 ] && [ "$ACTION" = "menu" ]; then
        echo "=== XForwarder DaggerCore DCPI Tunnel Manager ==="
        read -rp "Action [install/uninstall/status/restart]: " ACTION
        read -rp "Tunnel ID [1]: " in_id
        TUNNEL_ID="${in_id:-1}"
        if [ "$ACTION" = "install" ]; then
            read -rp "Role [iran/kharej]: " ROLE
            read -rp "Local public IP: " LOCAL_REAL
            read -rp "Remote public IP: " REMOTE_REAL
            read -rp "IPX mode [icmp/gre/proto58/ipip/udp/tcp/bip] (default icmp): " in_mode
            IPX_MODE="${in_mode:-icmp}"
            read -rp "Direction [direct/reverse] (default direct): " in_dir
            DIRECTION="${in_dir:-direct}"
            read -rp "PSK (min 8 chars): " PSK
        fi
    fi

    case "$ACTION" in
        install|reconfigure) do_install ;;
        uninstall|remove) do_uninstall ;;
        start|stop|restart) do_service_action "$ACTION" ;;
        status) do_status ;;
        *)
            log_err "Unsupported action '${ACTION}'"
            exit 1
            ;;
    esac
}

main "$@"
