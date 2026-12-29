#!/bin/bash
# ==============================================================================
#  BPF-TUN (tc eBPF Kernel Stateless Anti-DPI Tunnel Manager)
#  Carriers: esp-slim (28B Proto-50) | quic-udp (33B RFC9000) | fake-tcp (45B TLS1.3)
#  Interface: bpftun<ID> | Default Subnet: 10.92.<ID>.0/30
# ==============================================================================

set -u
VERSION="1.1.0"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; CYAN='\033[0;36m'; NC='\033[0m'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BPF_SRC="${SCRIPT_DIR}/bpftun_kern.c"
CTL_SRC="${SCRIPT_DIR}/bpftun_ctl.c"
COMMON_HDR="${SCRIPT_DIR}/bpftun_common.h"

BPF_LIB_DIR="/usr/local/lib/bpftun"
BPF_OBJ_LEGACY="${BPF_LIB_DIR}/bpftun_kern_v2.o"
BPF_OBJ_BTF="${BPF_LIB_DIR}/bpftun_kern_btf_v2.o"
BPF_OBJ_LEGACY_FETCH="${BPF_LIB_DIR}/bpftun_kern_v2_f.o"
BPF_OBJ_BTF_FETCH="${BPF_LIB_DIR}/bpftun_kern_btf_v2_f.o"
CTL_BIN="/usr/local/bin/bpftun-ctl"
CFG_DIR="/etc/bpftun"
RUN_DIR="/run/bpftun"
SYSTEMD_DIR="/etc/systemd/system"
SCRIPTS_DIR="/usr/local/bin"

msg_info() { echo -e " ${BLUE}[INFO]${NC} $1"; }
msg_ok()   { echo -e " ${GREEN}[OK]${NC} $1"; }
msg_warn() { echo -e " ${YELLOW}[WARN]${NC} $1"; }
msg_err()  { echo -e " ${RED}[ERR]${NC} $1" >&2; }

check_root() {
    if [ "${EUID:-$(id -u)}" -ne 0 ]; then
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
    for o in "${octets[@]}"; do
        (( 10#$o >= 0 && 10#$o <= 255 )) || return 1
    done
    return 0
}

slot_tag_2c() {
    local tid="$1"
    if (( tid >= 0 && tid <= 99 )); then
        printf '%02d' "$tid"
    else
        printf '%02x' "$(( tid & 255 ))"
    fi
}

compute_src_hash() {
    cat "$COMMON_HDR" "$1" 2>/dev/null | sha256sum | awk '{print $1}'
}

ensure_bpftun_artifacts() {
    if [ ! -f "$BPF_SRC" ] || [ ! -f "$CTL_SRC" ] || [ ! -f "$COMMON_HDR" ]; then
        msg_err "BPF-TUN source files missing in ${SCRIPT_DIR}"
        return 1
    fi
    mkdir -p "$BPF_LIB_DIR"

    local bpf_hash ctl_hash
    bpf_hash=$(compute_src_hash "$BPF_SRC")
    ctl_hash=$(compute_src_hash "$CTL_SRC")

    local need_bpf=0 need_ctl=0
    local use_btf=0
    if command -v tc >/dev/null 2>&1 && ldd "$(command -v tc)" 2>/dev/null | grep -q libbpf; then
        use_btf=1
    fi

    # Only gate compilation on mandatory universal v2 objects so restricted Iran hosts
    # without clang never attempt apt-get solely because optional _v2_f.o is absent.
    if [ "$use_btf" -eq 1 ]; then
        if [ ! -f "$BPF_OBJ_BTF" ] || [ "$(cat "${BPF_OBJ_BTF}.sha256" 2>/dev/null)" != "$bpf_hash" ]; then
            need_bpf=1
        fi
    else
        if [ ! -f "$BPF_OBJ_LEGACY" ] || [ "$(cat "${BPF_OBJ_LEGACY}.sha256" 2>/dev/null)" != "$bpf_hash" ]; then
            need_bpf=1
        fi
    fi

    if [ ! -x "$CTL_BIN" ] || [ "$(cat "${CTL_BIN}.sha256" 2>/dev/null)" != "$ctl_hash" ]; then
        need_ctl=1
    fi

    if [ "$need_bpf" -eq 1 ]; then
        if ! command -v clang >/dev/null 2>&1; then
            msg_info "Installing clang & iproute2..."
            apt-get update -qq && apt-get install -y -qq clang llvm iproute2 >/dev/null 2>&1 || return 1
        fi
        msg_info "Compiling eBPF v2 universal kernel objects (legacy + BTF)..."
        clang -O2 -g -Wall -Wextra -Werror -target bpf -c "$BPF_SRC" -o "${BPF_OBJ_LEGACY}.tmp" || return 1
        mv -f "${BPF_OBJ_LEGACY}.tmp" "$BPF_OBJ_LEGACY"
        printf '%s\n' "$bpf_hash" > "${BPF_OBJ_LEGACY}.sha256"

        clang -O2 -g -Wall -Wextra -Werror -DBPFTUN_LIBBPF -target bpf -c "$BPF_SRC" -o "${BPF_OBJ_BTF}.tmp" || return 1
        mv -f "${BPF_OBJ_BTF}.tmp" "$BPF_OBJ_BTF"
        printf '%s\n' "$bpf_hash" > "${BPF_OBJ_BTF}.sha256"

        if clang -O2 -g -Wall -Wextra -Werror -mcpu=v3 -DBPFTUN_USE_BPF_FETCH -target bpf -c "$BPF_SRC" -o "${BPF_OBJ_LEGACY_FETCH}.tmp" >/dev/null 2>&1 && \
           clang -O2 -g -Wall -Wextra -Werror -mcpu=v3 -DBPFTUN_USE_BPF_FETCH -DBPFTUN_LIBBPF -target bpf -c "$BPF_SRC" -o "${BPF_OBJ_BTF_FETCH}.tmp" >/dev/null 2>&1; then
            mv -f "${BPF_OBJ_LEGACY_FETCH}.tmp" "$BPF_OBJ_LEGACY_FETCH"
            printf '%s\n' "$bpf_hash" > "${BPF_OBJ_LEGACY_FETCH}.sha256"
            mv -f "${BPF_OBJ_BTF_FETCH}.tmp" "$BPF_OBJ_BTF_FETCH"
            printf '%s\n' "$bpf_hash" > "${BPF_OBJ_BTF_FETCH}.sha256"
            msg_ok "Compiled eBPF v2 + atomic BPF_FETCH objects in ${BPF_LIB_DIR}"
        else
            rm -f "${BPF_OBJ_LEGACY_FETCH}.tmp" "${BPF_OBJ_BTF_FETCH}.tmp" \
                  "$BPF_OBJ_LEGACY_FETCH" "${BPF_OBJ_LEGACY_FETCH}.sha256" \
                  "$BPF_OBJ_BTF_FETCH" "${BPF_OBJ_BTF_FETCH}.sha256"
            msg_warn "clang does not support -mcpu=v3 BPF_FETCH; using universal v2 eBPF objects"
        fi
    fi

    if [ "$need_ctl" -eq 1 ]; then
        if ! command -v gcc >/dev/null 2>&1; then
            msg_info "Installing gcc..."
            apt-get update -qq && apt-get install -y -qq gcc >/dev/null 2>&1 || return 1
        fi
        msg_info "Compiling bpftun-ctl..."
        gcc -O2 -Wall -Wextra -Werror -o "${CTL_BIN}.tmp" "$CTL_SRC" || return 1
        mv -f "${CTL_BIN}.tmp" "$CTL_BIN"
        chmod +x "$CTL_BIN"
        printf '%s\n' "$ctl_hash" > "${CTL_BIN}.sha256"
        msg_ok "Compiled ${CTL_BIN}"
    fi
    return 0
}

apply_kernel_tuning() {
    sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true
    sysctl -w net.ipv4.conf.all.rp_filter=0 >/dev/null 2>&1 || true
    sysctl -w net.ipv4.conf.default.rp_filter=0 >/dev/null 2>&1 || true
    if [ ! -d /sys/fs/bpf/tc ]; then
        mount -t bpf bpf /sys/fs/bpf >/dev/null 2>&1 || true
        mkdir -p /sys/fs/bpf/tc/globals 2>/dev/null || true
    fi
}

cli_bpftun_list_json() {
    python3 - <<'PY'
import glob, json, os, re, subprocess
out = []
for cf in sorted(glob.glob("/etc/bpftun/bpftun-*.conf")):
    m = re.search(r"/bpftun-(\d+)\.conf$", cf)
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
    svc = f"bpftun-tunnel-{tid}.service"
    rc = subprocess.run(["systemctl", "is-active", "--quiet", svc]).returncode
    out.append({"id": tid, "ifname": vals.get("IFNAME", f"bpftun{tid}"), "active": rc == 0, "config": vals})
print(json.dumps(out))
PY
}

_write_bpftun_scripts_and_service() {
    local TUN_ID="$1" IFNAME="$2" ROLE="$3" LOCAL_REAL="$4" REMOTE_REAL="$5" IF_WAN="$6"
    local CARRIER="$7" PORT="$8" PSK="$9" SNI="${10}" DIRECTION="${11}"
    local LOCAL_SPOOF="${12}" REMOTE_SPOOF="${13}" LOCAL_TUN="${14}" REMOTE_TUN="${15}" MTU="${16}"
    local CLIENT_PORT="${17:-0}"

    ensure_bpftun_artifacts || return 1
    apply_kernel_tuning
    mkdir -p "$CFG_DIR" "$RUN_DIR"

    local PEER_IF="${IFNAME}p"
    local ID2
    ID2=$(slot_tag_2c "$TUN_ID")
    local IS_SERVER=0
    if { [ "$DIRECTION" = "direct" ] && [ "$ROLE" = "kharej" ]; } || \
       { [ "$DIRECTION" = "reverse" ] && [ "$ROLE" = "iran" ]; }; then
        IS_SERVER=1
    fi

    local CFG_PATH="${CFG_DIR}/bpftun-${TUN_ID}.conf"
    cat > "$CFG_PATH" <<EOF
TUN_ID=${TUN_ID}
IFNAME=${IFNAME}
PEER_IF=${PEER_IF}
ROLE=${ROLE}
DIRECTION=${DIRECTION}
IS_SERVER=${IS_SERVER}
CARRIER=${CARRIER}
PORT=${PORT}
PSK=${PSK}
SNI=${SNI}
LOCAL_REAL=${LOCAL_REAL}
REMOTE_REAL=${REMOTE_REAL}
LOCAL_SPOOF=${LOCAL_SPOOF}
REMOTE_SPOOF=${REMOTE_SPOOF}
IF_WAN=${IF_WAN}
LOCAL_TUN=${LOCAL_TUN}
REMOTE_TUN=${REMOTE_TUN}
MTU=${MTU}
CLIENT_PORT=${CLIENT_PORT}
EOF
    chmod 600 "$CFG_PATH"

    local UP_SCRIPT="${SCRIPTS_DIR}/bpftun-up-${TUN_ID}.sh"
    local DOWN_SCRIPT="${SCRIPTS_DIR}/bpftun-down-${TUN_ID}.sh"
    local WD_SCRIPT="${SCRIPTS_DIR}/bpftun-watchdog-${TUN_ID}.sh"

    cat > "$UP_SCRIPT" <<EOF
#!/bin/bash
set -euo pipefail
source "${CFG_PATH}"
ID2="${ID2}"
MAP_NAME="bpftun_sl_\${ID2}"
STAT_NAME="bpftun_st_\${ID2}"
PREF_WAN=\$(( 100 + TUN_ID ))
OBJ_TMP="/run/bpftun/bpftun_\${TUN_ID}.o"
mkdir -p /run/bpftun

kernel_supports_bpf_fetch() {
    local krel major minor
    krel="\$(uname -r 2>/dev/null || true)"
    major="\${krel%%.*}"
    minor="\${krel#*.}"
    minor="\${minor%%[^0-9]*}"
    [[ "\$major" =~ ^[0-9]+\$ && "\$minor" =~ ^[0-9]+\$ ]] || return 1
    (( 10#\$major > 5 || (10#\$major == 5 && 10#\$minor >= 12) ))
}

mountpoint -q /sys/fs/bpf || mount -t bpf bpf /sys/fs/bpf || true
mkdir -p /sys/fs/bpf/tc/globals

tc filter del dev "\${IF_WAN}" ingress pref "\${PREF_WAN}" >/dev/null 2>&1 || true
ip link del "\${IFNAME}" >/dev/null 2>&1 || true
rm -f "/sys/fs/bpf/tc/globals/\${MAP_NAME}" "/sys/fs/bpf/\${MAP_NAME}" \
      "/sys/fs/bpf/tc/globals/\${STAT_NAME}" "/sys/fs/bpf/\${STAT_NAME}"

BASE_OBJ="${BPF_OBJ_LEGACY}"
FETCH_OBJ="${BPF_OBJ_LEGACY_FETCH}"
if ldd "\$(command -v tc)" 2>/dev/null | grep -q libbpf && [ -f "${BPF_OBJ_BTF}" ]; then
    BASE_OBJ="${BPF_OBJ_BTF}"
    FETCH_OBJ="${BPF_OBJ_BTF_FETCH}"
fi

HEX_ID=\$(printf '%02x' "\$(( TUN_ID & 255 ))")
ip link add "\${IFNAME}" address "02:bf:70:00:01:\${HEX_ID}" type veth peer name "\${PEER_IF}" address "02:bf:70:00:02:\${HEX_ID}"
sysctl -w "net.ipv6.conf.\${IFNAME}.disable_ipv6=1" >/dev/null 2>&1 || true
sysctl -w "net.ipv6.conf.\${PEER_IF}.disable_ipv6=1" >/dev/null 2>&1 || true
ip link set "\${IFNAME}" mtu "\${MTU}" arp off txqueuelen 1000
ip link set "\${PEER_IF}" mtu "\${MTU}" arp off txqueuelen 1000
ip addr add "\${LOCAL_TUN}" dev "\${IFNAME}"
ip link set "\${IFNAME}" up
ip link set "\${PEER_IF}" up
command -v udevadm >/dev/null 2>&1 && udevadm settle --timeout=2 >/dev/null 2>&1 || true

if command -v ethtool >/dev/null 2>&1; then
    ethtool -K "\${IFNAME}" tso off gso off gro off tx off rx off >/dev/null 2>&1 || true
    ethtool -K "\${PEER_IF}" tso off gso off gro off tx off rx off >/dev/null 2>&1 || true
fi

sysctl -w "net.ipv4.conf.all.rp_filter=0" >/dev/null 2>&1 || true
sysctl -w "net.ipv4.conf.default.rp_filter=0" >/dev/null 2>&1 || true
sysctl -w "net.ipv4.conf.\${IF_WAN}.rp_filter=0" >/dev/null 2>&1 || true
sysctl -w "net.ipv4.conf.\${IFNAME}.rp_filter=0" >/dev/null 2>&1 || true
sysctl -w "net.ipv4.conf.\${PEER_IF}.rp_filter=0" >/dev/null 2>&1 || true

patch_and_attach_bpf_obj() {
    local src_obj="\$1"
    tc filter del dev "\${PEER_IF}" ingress pref 10 >/dev/null 2>&1 || true
    tc filter del dev "\${IF_WAN}" ingress pref "\${PREF_WAN}" >/dev/null 2>&1 || true
    rm -f "\${OBJ_TMP}" "/sys/fs/bpf/tc/globals/\${MAP_NAME}" "/sys/fs/bpf/\${MAP_NAME}" \
          "/sys/fs/bpf/tc/globals/\${STAT_NAME}" "/sys/fs/bpf/\${STAT_NAME}"
    python3 - "\${src_obj}" "\${OBJ_TMP}" "\${MAP_NAME}" "\${STAT_NAME}" <<'PY' || return 1
import sys
src, dst, mname, sname = sys.argv[1], sys.argv[2], sys.argv[3].encode(), sys.argv[4].encode()
data = open(src, "rb").read()
assert len(mname) == 12 and len(sname) == 12
assert b"bpftun_sl_00" in data and b"bpftun_st_00" in data
data = data.replace(b"bpftun_sl_00", mname).replace(b"bpftun_st_00", sname)
open(dst, "wb").write(data)
PY
    tc qdisc replace dev "\${PEER_IF}" clsact || return 1
    tc filter replace dev "\${PEER_IF}" ingress pref 10 bpf da obj "\${OBJ_TMP}" sec tc_encap || return 1
    tc qdisc replace dev "\${IF_WAN}" clsact || return 1
    tc filter replace dev "\${IF_WAN}" ingress pref "\${PREF_WAN}" bpf da obj "\${OBJ_TMP}" sec tc_decap || return 1
}

USE_FETCH=0
if kernel_supports_bpf_fetch && [ -f "\${FETCH_OBJ}" ] && [ -f "\${FETCH_OBJ}.sha256" ] && [ -f "\${BASE_OBJ}.sha256" ]; then
    FETCH_HASH="\$(cat "\${FETCH_OBJ}.sha256" 2>/dev/null || true)"
    BASE_HASH="\$(cat "\${BASE_OBJ}.sha256" 2>/dev/null || true)"
    if [ -n "\${FETCH_HASH}" ] && [ "\${FETCH_HASH}" = "\${BASE_HASH}" ]; then
        USE_FETCH=1
    fi
fi

if [ "\${USE_FETCH}" -eq 1 ]; then
    if ! patch_and_attach_bpf_obj "\${FETCH_OBJ}"; then
        echo "[WARN] BPF_FETCH object rejected on \$(uname -r); falling back to universal v2 object" >&2
        patch_and_attach_bpf_obj "\${BASE_OBJ}"
    fi
else
    patch_and_attach_bpf_obj "\${BASE_OBJ}"
fi

PIN_PATH=""
for cand in "/sys/fs/bpf/tc/globals/\${MAP_NAME}" "/sys/fs/bpf/\${MAP_NAME}"; do
    if [ -e "\${cand}" ]; then
        PIN_PATH="\${cand}"
        break
    fi
done
[ -n "\${PIN_PATH}" ] || { echo "Pinned BPF map not found for \${MAP_NAME}" >&2; exit 1; }
printf '%s\n' "\${PIN_PATH}" > "/run/bpftun/pin_\${TUN_ID}"

STAT_PIN_PATH=""
for cand in "/sys/fs/bpf/tc/globals/\${STAT_NAME}" "/sys/fs/bpf/\${STAT_NAME}"; do
    if [ -e "\${cand}" ]; then
        STAT_PIN_PATH="\${cand}"
        break
    fi
done
if [ -n "\${STAT_PIN_PATH}" ]; then
    printf '%s\n' "\${STAT_PIN_PATH}" > "/run/bpftun/stat_pin_\${TUN_ID}"
else
    rm -f "/run/bpftun/stat_pin_\${TUN_ID}"
fi

WAN_IDX=\$(cat "/sys/class/net/\${IF_WAN}/ifindex")
PEER_IDX=\$(cat "/sys/class/net/\${PEER_IF}/ifindex")
TUN_MAC=\$(cat "/sys/class/net/\${IFNAME}/address")
WAN_MAC=\$(cat "/sys/class/net/\${IF_WAN}/address")

"${CTL_BIN}" --init-map "\${PIN_PATH}" \\
    --carrier "\${CARRIER}" --direction "\${DIRECTION}" --is-server "\${IS_SERVER}" \\
    --local-ip "\${LOCAL_REAL}" --remote-ip "\${REMOTE_REAL}" \\
    --local-spoof "\${LOCAL_SPOOF}" --remote-spoof "\${REMOTE_SPOOF}" \\
    --wan-ifindex "\${WAN_IDX}" --peer-ifindex "\${PEER_IDX}" \\
    --tun-mac "\${TUN_MAC}" --wan-mac "\${WAN_MAC}" \\
    --port "\${PORT}" --client-port "\${CLIENT_PORT:-0}" --psk "\${PSK}"

if command -v nft >/dev/null 2>&1; then
    MSS=\$(( MTU - 40 ))
    IN_SADDR="\${REMOTE_REAL}"
    if [ -n "\${REMOTE_SPOOF:-}" ] && [ "\${REMOTE_SPOOF}" != "\${REMOTE_REAL}" ]; then
        IN_SADDR="{ \${REMOTE_REAL}, \${REMOTE_SPOOF} }"
    fi
    NOTRACK_IN=""
    NOTRACK_OUT=""
    if [ "\${CARRIER}" = "esp-slim" ]; then
        NOTRACK_IN="ip protocol esp ip saddr \${IN_SADDR} ip daddr \${LOCAL_REAL} notrack"
        NOTRACK_OUT="ip protocol esp ip daddr \${REMOTE_REAL} notrack"
    elif [ "\${CARRIER}" = "quic-udp" ]; then
        if [ "\${IS_SERVER}" = "1" ]; then
            NOTRACK_IN="ip saddr \${IN_SADDR} ip daddr \${LOCAL_REAL} udp dport \${PORT} notrack"
            NOTRACK_OUT="ip daddr \${REMOTE_REAL} udp sport \${PORT} notrack"
        else
            NOTRACK_IN="ip saddr \${IN_SADDR} ip daddr \${LOCAL_REAL} udp sport \${PORT} notrack"
            NOTRACK_OUT="ip daddr \${REMOTE_REAL} udp dport \${PORT} notrack"
        fi
    fi
    nft delete table ip "xfwd_bpftun_\${TUN_ID}" >/dev/null 2>&1 || true
    nft -f - <<NFT
table ip xfwd_bpftun_\${TUN_ID} {
    chain prerouting {
        type filter hook prerouting priority raw; policy accept;
        \${NOTRACK_IN}
    }
    chain output {
        type filter hook output priority raw; policy accept;
        \${NOTRACK_OUT}
    }
    chain forward_mss {
        type filter hook forward priority mangle; policy accept;
        iifname "\${IFNAME}" tcp flags & (syn|rst) == syn tcp option maxseg size > \${MSS} tcp option maxseg size set \${MSS}
        oifname "\${IFNAME}" tcp flags & (syn|rst) == syn tcp option maxseg size > \${MSS} tcp option maxseg size set \${MSS}
    }
}
NFT
fi
EOF
    chmod +x "$UP_SCRIPT"

    cat > "$DOWN_SCRIPT" <<EOF
#!/bin/bash
set +e
source "${CFG_PATH}" 2>/dev/null || true
ID2="${ID2}"
PREF_WAN=\$(( 100 + TUN_ID ))
[ -n "\${IF_WAN:-}" ] && tc filter del dev "\${IF_WAN}" ingress pref "\${PREF_WAN}" >/dev/null 2>&1 || true
[ -n "\${IFNAME:-}" ] && ip link del "\${IFNAME}" >/dev/null 2>&1 || true
nft delete table ip "xfwd_bpftun_${TUN_ID}" >/dev/null 2>&1 || true
rm -f "/sys/fs/bpf/tc/globals/bpftun_sl_\${ID2}" "/sys/fs/bpf/bpftun_sl_\${ID2}" \
      "/sys/fs/bpf/tc/globals/bpftun_st_\${ID2}" "/sys/fs/bpf/bpftun_st_\${ID2}" \
      "/run/bpftun/bpftun_${TUN_ID}.o" "/run/bpftun/pin_${TUN_ID}" "/run/bpftun/stat_pin_${TUN_ID}"
exit 0
EOF
    chmod +x "$DOWN_SCRIPT"

    cat > "$WD_SCRIPT" <<EOF
#!/bin/bash
source "${CFG_PATH}" 2>/dev/null || exit 0
PREF_WAN=\$(( 100 + TUN_ID ))
if ! ip link show dev "\${IFNAME}" 2>/dev/null | grep -q "UP" || \
   ! tc filter show dev "\${IF_WAN}" ingress 2>/dev/null | grep -q "pref \${PREF_WAN} "; then
    systemctl restart "bpftun-tunnel-${TUN_ID}.service"
    exit 0
fi
if [ -n "\${REMOTE_TUN:-}" ]; then
    ping -c 2 -W 1 -I "\${IFNAME}" "\${REMOTE_TUN%/*}" >/dev/null 2>&1 || true
fi
EOF
    chmod +x "$WD_SCRIPT"

    systemctl stop "bpftun-tunnel-${TUN_ID}.service" >/dev/null 2>&1 || true

    local SVC_FILE="${SYSTEMD_DIR}/bpftun-tunnel-${TUN_ID}.service"
    if [ "$CARRIER" = "fake-tcp" ]; then
        cat > "$SVC_FILE" <<EOF
[Unit]
Description=XForwarder BPF-TUN FakeTCP Tunnel (${IFNAME})
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStartPre=${UP_SCRIPT}
ExecStart=/bin/bash -c 'PIN=\$\$(cat /run/bpftun/pin_${TUN_ID}); exec ${CTL_BIN} --daemon "\$\${PIN}" --local-ip "${LOCAL_REAL}" --remote-ip "${REMOTE_REAL}" --port "${PORT}" --is-server "${IS_SERVER}" --sni "${SNI}" --psk "${PSK}"'
ExecStopPost=${DOWN_SCRIPT}
Restart=always
RestartSec=3
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
EOF
    else
        cat > "$SVC_FILE" <<EOF
[Unit]
Description=XForwarder BPF-TUN Kernel Tunnel (${IFNAME} · ${CARRIER})
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=${UP_SCRIPT}
ExecStop=${DOWN_SCRIPT}

[Install]
WantedBy=multi-user.target
EOF
    fi

    cat > "${SYSTEMD_DIR}/bpftun-watchdog-${TUN_ID}.service" <<EOF
[Unit]
Description=XForwarder BPF-TUN Watchdog (${IFNAME})

[Service]
Type=oneshot
ExecStart=${WD_SCRIPT}
EOF

    cat > "${SYSTEMD_DIR}/bpftun-watchdog-${TUN_ID}.timer" <<EOF
[Unit]
Description=XForwarder BPF-TUN Watchdog Timer (${IFNAME})

[Timer]
OnBootSec=20s
OnUnitActiveSec=25s

[Install]
WantedBy=timers.target
EOF

    systemctl daemon-reload
    systemctl enable "bpftun-tunnel-${TUN_ID}.service" >/dev/null 2>&1 || true
    systemctl restart "bpftun-tunnel-${TUN_ID}.service" || return 1
    systemctl enable --now "bpftun-watchdog-${TUN_ID}.timer" >/dev/null 2>&1 || true
    msg_ok "BPF-TUN ${IFNAME} (${CARRIER}) active on ${LOCAL_TUN%/*} <-> ${REMOTE_TUN%/*}"
    return 0
}

uninstall_bpftun_id() {
    local TUN_ID="$1"
    systemctl disable --now "bpftun-watchdog-${TUN_ID}.timer" >/dev/null 2>&1 || true
    systemctl disable --now "bpftun-tunnel-${TUN_ID}.service" >/dev/null 2>&1 || true
    [ -x "${SCRIPTS_DIR}/bpftun-down-${TUN_ID}.sh" ] && bash "${SCRIPTS_DIR}/bpftun-down-${TUN_ID}.sh" || true
    rm -f \
        "${SYSTEMD_DIR}/bpftun-tunnel-${TUN_ID}.service" \
        "${SYSTEMD_DIR}/bpftun-watchdog-${TUN_ID}.service" \
        "${SYSTEMD_DIR}/bpftun-watchdog-${TUN_ID}.timer" \
        "${SCRIPTS_DIR}/bpftun-up-${TUN_ID}.sh" \
        "${SCRIPTS_DIR}/bpftun-down-${TUN_ID}.sh" \
        "${SCRIPTS_DIR}/bpftun-watchdog-${TUN_ID}.sh" \
        "${CFG_DIR}/bpftun-${TUN_ID}.conf"
    systemctl daemon-reload >/dev/null 2>&1 || true
    msg_ok "Uninstalled BPF-TUN #${TUN_ID}"
}

NON_INTERACTIVE=0
ACTION=""
ARG_ID=""
ARG_ROLE=""
ARG_LOCAL_IP=""
ARG_REMOTE_IP=""
ARG_SUBNET=""
ARG_MTU=""
ARG_WAN=""
ARG_CARRIER="esp-slim"
ARG_PORT=""
ARG_PSK=""
ARG_SNI="dl.google.com"
ARG_DIRECTION="direct"
ARG_LOCAL_SPOOF=""
ARG_REMOTE_SPOOF=""
ARG_HALF_SPOOF=0
ARG_CLIENT_PORT="0"

pick_free_half_spoof_ip() {
    local pref="${1:-1}"
    local excl_id="${2:-}"
    python3 - "$pref" "$excl_id" <<'PY'
import glob, os, re, sys

pref = int(sys.argv[1]) if sys.argv[1].isdigit() else 1
pref = max(1, min(254, pref))
excl_id = str(sys.argv[2] or "").strip()
used = set()
pat = re.compile(r"194\.225\.152\.(\d{1,3})\b")
patterns = [
    "/etc/bpftun/bpftun-*.conf",
    "/etc/tcptun/tcptun-*.conf",
    "/etc/udptun/udptun-*.conf",
    "/etc/backhaul/bh-*.env",
    "/usr/local/bin/ipip*-up.sh",
    "/usr/local/bin/gre*-up.sh",
    "/usr/local/bin/esp*-up.sh",
]
for g in patterns:
    for p in glob.glob(g):
        if excl_id and os.path.basename(p) == f"bpftun-{excl_id}.conf":
            continue
        try:
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                txt = f.read(65536)
            for m in pat.finditer(txt):
                val = int(m.group(1))
                if 1 <= val <= 254:
                    used.add(val)
        except Exception:
            pass

for cand in [pref] + list(range(1, 255)):
    if cand not in used:
        print(f"194.225.152.{cand}")
        sys.exit(0)
print(f"194.225.152.{pref}")
PY
}

while [ $# -gt 0 ]; do
    case "$1" in
        --non-interactive) NON_INTERACTIVE=1; shift ;;
        --action) ACTION="$2"; shift 2 ;;
        --id) ARG_ID="$2"; shift 2 ;;
        --role) ARG_ROLE="$2"; shift 2 ;;
        --local-ip) ARG_LOCAL_IP="$2"; shift 2 ;;
        --remote-ip) ARG_REMOTE_IP="$2"; shift 2 ;;
        --subnet) ARG_SUBNET="$2"; shift 2 ;;
        --mtu) ARG_MTU="$2"; shift 2 ;;
        --wan) ARG_WAN="$2"; shift 2 ;;
        --carrier) ARG_CARRIER="$2"; shift 2 ;;
        --port) ARG_PORT="$2"; shift 2 ;;
        --client-port) ARG_CLIENT_PORT="$2"; shift 2 ;;
        --psk) ARG_PSK="$2"; shift 2 ;;
        --sni) ARG_SNI="$2"; shift 2 ;;
        --direction) ARG_DIRECTION="$2"; shift 2 ;;
        --local-spoof) ARG_LOCAL_SPOOF="$2"; shift 2 ;;
        --remote-spoof) ARG_REMOTE_SPOOF="$2"; shift 2 ;;
        --half-spoof) ARG_HALF_SPOOF=1; shift ;;
        --list-json) ACTION="list-json"; shift ;;
        *) shift ;;
    esac
done

check_root

if [ "$ACTION" = "list-json" ]; then
    cli_bpftun_list_json
    exit 0
fi

if [ "$NON_INTERACTIVE" -eq 1 ]; then
    [ -z "$ARG_ID" ] && { msg_err "--id required"; exit 1; }
    [[ "$ARG_ID" =~ ^[0-9]+$ ]] && [ "$ARG_ID" -ge 1 ] && [ "$ARG_ID" -le 250 ] || {
        msg_err "Invalid --id (must be 1..250): $ARG_ID"; exit 1;
    }
    case "$ACTION" in
        install)
            [ -z "$ARG_ROLE" ] || [ -z "$ARG_LOCAL_IP" ] || [ -z "$ARG_REMOTE_IP" ] && {
                msg_err "--role, --local-ip, and --remote-ip are required"; exit 1;
            }
            case "$ARG_ROLE" in iran|kharej) ;; *) msg_err "Invalid --role: $ARG_ROLE"; exit 1 ;; esac
            case "$ARG_CARRIER" in esp-slim|quic-udp|fake-tcp) ;; *) msg_err "Invalid --carrier: $ARG_CARRIER"; exit 1 ;; esac
            case "$ARG_DIRECTION" in direct|reverse) ;; *) msg_err "Invalid --direction: $ARG_DIRECTION"; exit 1 ;; esac
            validate_ipv4 "$ARG_LOCAL_IP" || { msg_err "Invalid local IP: $ARG_LOCAL_IP"; exit 1; }
            validate_ipv4 "$ARG_REMOTE_IP" || { msg_err "Invalid remote IP: $ARG_REMOTE_IP"; exit 1; }
            if [ "$ARG_HALF_SPOOF" -eq 1 ]; then
                if [ "$ARG_ROLE" = "iran" ]; then
                    ARG_LOCAL_SPOOF="${ARG_LOCAL_SPOOF:-$ARG_LOCAL_IP}"
                    if [ -z "$ARG_REMOTE_SPOOF" ]; then
                        ARG_REMOTE_SPOOF="$(pick_free_half_spoof_ip "$ARG_ID" "$ARG_ID")"
                    fi
                else
                    if [ -z "$ARG_LOCAL_SPOOF" ]; then
                        ARG_LOCAL_SPOOF="$(pick_free_half_spoof_ip "$ARG_ID" "$ARG_ID")"
                    fi
                    ARG_REMOTE_SPOOF="${ARG_REMOTE_SPOOF:-$ARG_REMOTE_IP}"
                fi
                msg_info "Half-Spoof enabled (local_spoof=${ARG_LOCAL_SPOOF}, remote_spoof=${ARG_REMOTE_SPOOF})"
            fi
            if [ -n "$ARG_LOCAL_SPOOF" ]; then
                validate_ipv4 "$ARG_LOCAL_SPOOF" || { msg_err "Invalid local spoof IP: $ARG_LOCAL_SPOOF"; exit 1; }
            fi
            if [ -n "$ARG_REMOTE_SPOOF" ]; then
                validate_ipv4 "$ARG_REMOTE_SPOOF" || { msg_err "Invalid remote spoof IP: $ARG_REMOTE_SPOOF"; exit 1; }
            fi
            if [ -n "$ARG_WAN" ] && ! [[ "$ARG_WAN" =~ ^[A-Za-z0-9._-]+$ ]]; then
                msg_err "Invalid --wan interface: $ARG_WAN"; exit 1;
            fi
            IF_WAN="${ARG_WAN:-$(ip -4 route show default | awk '/default/ {for(i=1;i<=NF;i++) if($i=="dev") {print $(i+1); exit}}')}"
            [ -n "$IF_WAN" ] || { msg_err "Could not auto-detect WAN interface"; exit 1; }
            SUBNET="${ARG_SUBNET:-10.92.${ARG_ID}}"
            if ! [[ "$SUBNET" =~ ^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$ ]]; then
                msg_err "Invalid --subnet: $SUBNET"; exit 1;
            fi
            if [ "$ARG_ROLE" = "iran" ]; then
                L_TUN="${SUBNET}.1/30"; R_TUN="${SUBNET}.2"
            else
                L_TUN="${SUBNET}.2/30"; R_TUN="${SUBNET}.1"
            fi
            DEF_MTU=1420
            DEF_PORT=8443
            if [ "$ARG_CARRIER" = "fake-tcp" ]; then
                DEF_MTU=1400; DEF_PORT=4433
            fi
            MTU="${ARG_MTU:-$DEF_MTU}"
            [[ "$MTU" =~ ^[0-9]+$ ]] && [ "$MTU" -ge 1200 ] && [ "$MTU" -le 1460 ] || {
                msg_err "Invalid --mtu (1200..1460): $MTU"; exit 1;
            }
            PORT="${ARG_PORT:-$DEF_PORT}"
            [[ "$PORT" =~ ^[0-9]+$ ]] && [ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || {
                msg_err "Invalid --port (1..65535): $PORT"; exit 1;
            }
            CLIENT_PORT="${ARG_CLIENT_PORT:-0}"
            [[ "$CLIENT_PORT" =~ ^[0-9]+$ ]] && [ "$CLIENT_PORT" -ge 0 ] && [ "$CLIENT_PORT" -le 65535 ] || {
                msg_err "Invalid --client-port (0..65535): $CLIENT_PORT"; exit 1;
            }
            if ! [[ "$ARG_SNI" =~ ^[A-Za-z0-9.-]+$ ]]; then
                msg_err "Invalid --sni: $ARG_SNI"; exit 1;
            fi
            PSK="${ARG_PSK:-xfwd-bpftun-${ARG_ID}}"
            if ! [[ "$PSK" =~ ^[A-Za-z0-9._:-]+$ ]]; then
                msg_err "Invalid --psk characters"; exit 1;
            fi
            _write_bpftun_scripts_and_service \
                "$ARG_ID" "bpftun${ARG_ID}" "$ARG_ROLE" "$ARG_LOCAL_IP" "$ARG_REMOTE_IP" "$IF_WAN" \
                "$ARG_CARRIER" "$PORT" "$PSK" "$ARG_SNI" "$ARG_DIRECTION" \
                "$ARG_LOCAL_SPOOF" "$ARG_REMOTE_SPOOF" "$L_TUN" "$R_TUN" "$MTU" "$CLIENT_PORT"
            exit $?
            ;;
        uninstall)
            uninstall_bpftun_id "$ARG_ID"
            exit 0
            ;;
        start|stop|restart|status)
            systemctl "$ACTION" "bpftun-tunnel-${ARG_ID}.service"
            exit $?
            ;;
        *)
            msg_err "Unknown --action: $ACTION"
            exit 1
            ;;
    esac
fi

echo -e "${CYAN}=== XForwarder BPF-TUN Manager v${VERSION} ===${NC}"
cli_bpftun_list_json
