#!/usr/bin/env python3
"""
XForwarder - Tunnel Protocol Registry, Discovery & Hardware-Aware Recommendation
Discovers managed and pre-existing CLI tunnels across Primary and remote SSH nodes,
correlates Iran/Kharej endpoints, and recommends bottleneck-safe tunnel parameters.
"""

import ipaddress
import json
import secrets
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

try:
    from core.ssh_nodes import PRIMARY_NODE_ID, get_primary_node_record, list_all_nodes, run_node_command
    from core.bpftun_support import attach_bpftun_pair_fields
    from core.nonetun_support import attach_nonetun_pair_fields
except ImportError:
    from ssh_nodes import PRIMARY_NODE_ID, get_primary_node_record, list_all_nodes, run_node_command
    from bpftun_support import attach_bpftun_pair_fields
    from nonetun_support import attach_nonetun_pair_fields

_DISCOVERY_CACHE_LOCK = threading.Lock()
_DISCOVERY_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None, "stale": None, "ttl": 45.0}
_CACHE_GENERATION: int = 0
_DISCOVERY_CACHE_TTL = 45.0
_NODE_ERROR_CACHE_TTL = 15.0
_NODE_DISCOVERY_CACHE: Dict[str, Dict[str, Any]] = {}
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT_EVENT: Optional[threading.Event] = None


def _safe_int_id(val: Any) -> int:
    """Safely parses an endpoint tunnel ID as an int, returning 0 on malformed values."""
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def invalidate_tunnel_discovery_cache(node_ids: Optional[Iterable[str]] = None) -> None:
    """Clears cached tunnel discovery results globally or only for specific node IDs."""
    global _CACHE_GENERATION
    target_ids: Optional[Set[str]] = None
    if node_ids is not None:
        target_ids = {str(nid).strip() for nid in node_ids if str(nid or "").strip()}
    with _DISCOVERY_CACHE_LOCK:
        _CACHE_GENERATION += 1
        if target_ids is None:
            _DISCOVERY_CACHE["ts"] = 0.0
            _DISCOVERY_CACHE["data"] = None
            _DISCOVERY_CACHE["stale"] = None
            _DISCOVERY_CACHE["ttl"] = _DISCOVERY_CACHE_TTL
            _NODE_DISCOVERY_CACHE.clear()
        else:
            for nid in target_ids:
                _NODE_DISCOVERY_CACHE.pop(nid, None)
            _DISCOVERY_CACHE["ts"] = 0.0
            _DISCOVERY_CACHE["data"] = None
            _DISCOVERY_CACHE["ttl"] = _DISCOVERY_CACHE_TTL


def _patch_snapshot_node(snap: Dict[str, Any], node: Dict[str, Any]) -> None:
    nid = str(node.get("id") or "").strip()
    if not nid:
        return
    nodes_list = [dict(n) for n in (snap.get("nodes") or []) if isinstance(n, dict)]
    replaced = False
    for idx, existing in enumerate(nodes_list):
        if existing.get("id") == nid:
            nodes_list[idx] = dict(node)
            replaced = True
            break
    if not replaced:
        nodes_list.append(dict(node))
    snap["nodes"] = nodes_list
    if isinstance(snap.get("node_errors"), dict) and node.get("status") == "online":
        errs = dict(snap["node_errors"])
        errs.pop(nid, None)
        snap["node_errors"] = errs


def patch_discovery_cache_node(node: Dict[str, Any]) -> None:
    """Upserts a node record into in-memory discovery snapshots without an SSH rescan."""
    global _CACHE_GENERATION
    if not isinstance(node, dict) or not node.get("id"):
        return
    with _DISCOVERY_CACHE_LOCK:
        _CACHE_GENERATION += 1
        for key in ("data", "stale"):
            snap = _DISCOVERY_CACHE.get(key)
            if isinstance(snap, dict):
                _patch_snapshot_node(snap, node)


def patch_discovery_cache_remove_node(node_id: str) -> None:
    """Removes a deleted node and detaches/prunes its tunnel endpoints in cached snapshots."""
    global _CACHE_GENERATION
    nid = str(node_id or "").strip()
    if not nid:
        return
    with _DISCOVERY_CACHE_LOCK:
        _CACHE_GENERATION += 1
        _NODE_DISCOVERY_CACHE.pop(nid, None)
        for key in ("data", "stale"):
            snap = _DISCOVERY_CACHE.get(key)
            if not isinstance(snap, dict):
                continue
            snap["nodes"] = [n for n in (snap.get("nodes") or []) if isinstance(n, dict) and n.get("id") != nid]
            if isinstance(snap.get("node_errors"), dict):
                errs = dict(snap["node_errors"])
                errs.pop(nid, None)
                snap["node_errors"] = errs
            if isinstance(snap.get("raw_endpoints"), list):
                snap["raw_endpoints"] = [e for e in snap["raw_endpoints"] if isinstance(e, dict) and e.get("node_id") != nid]
            next_tuns: List[Dict[str, Any]] = []
            for tun in (snap.get("tunnels") or []):
                if not isinstance(tun, dict):
                    continue
                ir = tun.get("iran")
                kh = tun.get("kharej")
                ir_match = isinstance(ir, dict) and ir.get("node_id") == nid
                kh_match = isinstance(kh, dict) and kh.get("node_id") == nid
                if not ir_match and not kh_match:
                    next_tuns.append(tun)
                    continue
                updated = dict(tun)
                if ir_match:
                    updated["iran"] = None
                if kh_match:
                    updated["kharej"] = None
                if updated.get("iran") is None and updated.get("kharej") is None:
                    continue
                updated["paired"] = False
                next_tuns.append(updated)
            snap["tunnels"] = next_tuns


def patch_discovery_cache_remove_tunnel(
    pair_id: str = "",
    targets: Optional[List[Tuple[str, str, int]]] = None,
    protocol: str = "",
) -> None:
    """Removes a deleted tunnel pair and its endpoint records from cached discovery snapshots."""
    global _CACHE_GENERATION
    pid = str(pair_id or "").strip()
    proto_norm = str(protocol or "").strip()
    target_set: Set[Tuple[str, str, int]] = set()
    for item in (targets or []):
        if isinstance(item, (list, tuple)) and len(item) >= 3:
            tid_val = _safe_int_id(item[2])
            if tid_val > 0 or str(item[2]).strip() == "0":
                target_set.add((str(item[0]), str(item[1]), tid_val))

    def _ep_matches(ep: Any) -> bool:
        if not isinstance(ep, dict):
            return False
        ep_id = _safe_int_id(ep.get("id"))
        ep_proto = str(ep.get("protocol") or proto_norm)
        return (str(ep.get("node_id") or ""), ep_proto, ep_id) in target_set

    with _DISCOVERY_CACHE_LOCK:
        _CACHE_GENERATION += 1
        for nid, ep_proto, tid in target_set:
            node_entry = _NODE_DISCOVERY_CACHE.get(nid)
            if isinstance(node_entry, dict) and isinstance(node_entry.get("tunnels"), list):
                node_entry["tunnels"] = [
                    ep for ep in node_entry["tunnels"]
                    if not (isinstance(ep, dict) and str(ep.get("protocol") or "") == ep_proto and _safe_int_id(ep.get("id")) == tid)
                ]
        for key in ("data", "stale"):
            snap = _DISCOVERY_CACHE.get(key)
            if not isinstance(snap, dict):
                continue
            if isinstance(snap.get("raw_endpoints"), list) and target_set:
                snap["raw_endpoints"] = [ep for ep in snap["raw_endpoints"] if not _ep_matches(ep)]
            next_tuns: List[Dict[str, Any]] = []
            for tun in (snap.get("tunnels") or []):
                if not isinstance(tun, dict):
                    continue
                if pid and str(tun.get("pair_id") or "") == pid:
                    continue
                ir_m = _ep_matches(tun.get("iran"))
                kh_m = _ep_matches(tun.get("kharej"))
                if ir_m or kh_m:
                    if (ir_m and not tun.get("kharej")) or (kh_m and not tun.get("iran")) or (ir_m and kh_m):
                        continue
                    updated = dict(tun)
                    if ir_m:
                        updated["iran"] = None
                    if kh_m:
                        updated["kharej"] = None
                    updated["paired"] = False
                    next_tuns.append(updated)
                    continue
                next_tuns.append(tun)
            snap["tunnels"] = next_tuns


def get_cached_tunnel_count(managed_loader: Callable[[], List[Dict[str, Any]]]) -> int:
    """Returns fast tunnel count from discovery cache or managed store without SSH overhead."""
    with _DISCOVERY_CACHE_LOCK:
        cached = _DISCOVERY_CACHE.get("data")
        if isinstance(cached, dict) and isinstance(cached.get("tunnels"), list):
            return len(cached["tunnels"])
    try:
        return len(managed_loader() or [])
    except Exception:
        return 0


TUNNEL_PROTOCOLS: Dict[str, Dict[str, Any]] = {
    "ipip_fou": {
        "name": "IPIP over FOU",
        "dir": "IPIP-FOU",
        "script": "ipip-fou.sh",
        "if_prefix": "ipip",
        "svc_prefix": "ipip-tunnel",
        "subnet_base": "10.81",
        "overhead": 28,
        "default_mtu": 1400,
        "min_mtu": 1280,
        "max_mtu": 1472,
        "default_port": 1194,
        "uses_port": True,
        "transport": "UDP",
    },
    "gre_fou": {
        "name": "GRE (FOU / Direct Proto 47)",
        "dir": "GRE-FOU",
        "script": "fou.sh",
        "if_prefix": "gre",
        "svc_prefix": "gre-tunnel",
        "subnet_base": "10.80",
        "overhead": 36,
        "default_mtu": 1392,
        "min_mtu": 1280,
        "max_mtu": 1464,
        "default_port": 3478,
        "uses_port": True,
        "transport": "UDP (FOU) / Raw GRE (Proto 47)",
    },
    "esp_direct": {
        "name": "ESP-Direct (XFRM)",
        "dir": "ESP-Direct",
        "script": "esp-tunnel.sh",
        "if_prefix": "esp",
        "svc_prefix": "esp-tunnel",
        "subnet_base": "10.87",
        "overhead": 60,
        "default_mtu": 1400,
        "min_mtu": 1200,
        "max_mtu": 1440,
        "default_port": 4501,
        "uses_port": False,
        "transport": "ESP (Proto 50 / IKE 4501)",
    },
    "tcp_tun": {
        "name": "TCP-TUN (Multi-Stream)",
        "dir": "TCP-TUN",
        "script": "tcptun.sh",
        "if_prefix": "tcptun",
        "svc_prefix": "tcptun-tunnel",
        "subnet_base": "10.88",
        "overhead": 60,
        "default_mtu": 1400,
        "min_mtu": 1200,
        "max_mtu": 1460,
        "default_port": 4433,
        "uses_port": True,
        "transport": "TCP",
    },
    "udp_rotate": {
        "name": "UDP-ROTATE (Anti-Throttle)",
        "dir": "UDP-ROTATE",
        "script": "udptun.sh",
        "if_prefix": "udptun",
        "svc_prefix": "udptun-tunnel",
        "subnet_base": "10.89",
        "overhead": 40,
        "default_mtu": 1400,
        "min_mtu": 1200,
        "max_mtu": 1460,
        "default_port": 8450,
        "uses_port": True,
        "transport": "UDP (Rotating)",
    },
    "bpf_tun": {
        "name": "BPF-TUN",
        "dir": "BPF-TUN",
        "script": "bpftun.sh",
        "if_prefix": "bpftun",
        "svc_prefix": "bpftun-tunnel",
        "subnet_base": "10.92",
        "overhead": 28,
        "default_mtu": 1420,
        "min_mtu": 1200,
        "max_mtu": 1460,
        "default_port": 8443,
        "uses_port": True,
        "transport": "BPF-TUN (esp-slim / quic-udp / fake-tcp)",
    },
    "backhaul": {
        "name": "Backhaul (TUN/IPX/TCP)",
        "dir": "BACKHAUL",
        "script": "backhaul.sh",
        "if_prefix": "bh",
        "svc_prefix": "backhaul-bh",
        "subnet_base": "10.90",
        "overhead": 48,
        "default_mtu": 1320,
        "min_mtu": 1200,
        "max_mtu": 1500,
        "default_port": 8443,
        "uses_port": True,
        "transport": "IPX / TCP",
    },
    "none_tun": {
        "name": "NONE-TUN (Raw IPX)",
        "dir": "NONE-TUN",
        "script": "nonetun.sh",
        "if_prefix": "nonet",
        "svc_prefix": "none-tun",
        "subnet_base": "10.93",
        "overhead": 40,
        "default_mtu": 1320,
        "min_mtu": 1200,
        "max_mtu": 1500,
        "default_port": 443,
        "uses_port": True,
        "transport": "Raw IPX / TPACKET_V3",
    },
    "dagger_dcpi": {
        "name": "DaggerCore DCPI / IPX",
        "dir": "DAGGER-DCPI",
        "script": "dagger-dcpi.sh",
        "if_prefix": "dcvip",
        "svc_prefix": "dagger-dcpi",
        "subnet_base": "10.94",
        "overhead": 56,
        "default_mtu": 1280,
        "min_mtu": 576,
        "max_mtu": 1400,
        "default_port": 8443,
        "uses_port": False,
        "transport": "DX / AES-256-GCM / DCPI (ICMP/GRE/Proto58/IPIP)",
    },
    "xhttp_split": {
        "name": "XHTTP Split-Upload (L7 H2)",
        "dir": "XHTTP-SPLIT",
        "script": "xhttp-split.sh",
        "if_prefix": "xhttp",
        "svc_prefix": "xhttp-split",
        "subnet_base": "10.91",
        "overhead": 0,
        "default_mtu": 1400,
        "min_mtu": 1200,
        "max_mtu": 1500,
        "default_port": 9443,
        "uses_port": True,
        "transport": "HTTPS / mTLS H2",
        "is_l7": True,
    },
}

_NODE_DISCOVERY_SCRIPT = r"""
set +e
python3 - <<'PY' 2>/dev/null || true
import glob, json, os, re, shlex, subprocess, urllib.request

def extract_vars(path):
    vals = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(r"^\s*([A-Z0-9_]+)\s*=\s*(.+?)\s*$", line)
                if m:
                    vals[m.group(1)] = m.group(2).split("#", 1)[0].strip().strip('"').strip("'")
    except Exception:
        pass
    return vals

def svc_active(name):
    try:
        r = subprocess.run(["systemctl", "is-active", name], capture_output=True, text=True, timeout=2)
        return (r.stdout or "").strip() or "inactive"
    except Exception:
        return "unknown"

def link_info(ifname):
    try:
        r = subprocess.run(["ip", "-j", "link", "show", "dev", ifname], capture_output=True, text=True, timeout=2)
        if r.returncode == 0 and r.stdout.strip():
            arr = json.loads(r.stdout)
            if arr:
                flags = arr[0].get("flags", [])
                return ("UP" in flags) or (arr[0].get("operstate", "").upper() == "UP"), int(arr[0].get("mtu", 0) or 0)
    except Exception:
        pass
    return False, 0

def live_ipv4_cidr(ifname):
    try:
        r = subprocess.run(["ip", "-j", "-4", "addr", "show", "dev", ifname], capture_output=True, text=True, timeout=2)
        if r.returncode == 0 and r.stdout.strip():
            arr = json.loads(r.stdout)
            if arr:
                for ai in arr[0].get("addr_info", []):
                    if ai.get("family") == "inet" and ai.get("local"):
                        return f"{ai['local']}/{ai.get('prefixlen', 30)}"
    except Exception:
        pass
    return ""

def default_wan_ip():
    try:
        r = subprocess.run(["ip", "-4", "route", "get", "1.1.1.1"], capture_output=True, text=True, timeout=2)
        m = re.search(r"\bsrc\s+([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)", r.stdout or "")
        if m:
            return m.group(1)
    except Exception:
        pass
    return ""

def parse_tcptun_tokens(tokens):
    parsed = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in (
            "--mode", "--ifname", "--local-ip", "--remote", "--port", "--port-span", "--streams", "--race", "--race-small",
            "--stream-ttl", "--obfs", "--ecmp-guard", "--rotate-bytes", "--rotate-pkts", "--rotate-ms"
        ) and i + 1 < len(tokens):
            parsed[tok] = tokens[i + 1]
            i += 2
            continue
        i += 1
    return parsed

def extract_tcptun_up_info(paths, extra_text=""):
    ltun = ""
    mtu = 0
    extra = {}
    texts = [extra_text] if extra_text else []
    for p in paths:
        if p and os.path.isfile(p):
            v = extract_vars(p)
            if v.get("LOCAL_TUN") and not ltun:
                ltun = v["LOCAL_TUN"]
            if v.get("MTU") and not mtu:
                try:
                    mtu = int(v["MTU"])
                except Exception:
                    pass
            for ek in ("LOCAL_REAL", "REMOTE_REAL", "LOCAL_SPOOF", "REMOTE_SPOOF", "IF_WAN"):
                if v.get(ek) and not extra.get(ek):
                    extra[ek] = v[ek]
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    texts.append(f.read())
            except Exception:
                pass
    for txt in texts:
        if not ltun:
            m_ip = re.search(r"\bip\s+addr\s+(?:replace|add)\s+([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+)", txt)
            if m_ip:
                ltun = m_ip.group(1)
        if not mtu:
            m_mtu = re.search(r"\bmtu\s+([0-9]+)\b", txt)
            if m_mtu:
                try:
                    mtu = int(m_mtu.group(1))
                except Exception:
                    pass
    return ltun, mtu, extra

def derive_remote(ltun):
    parts = ltun.split("/")[0].strip().split(".")
    if len(parts) == 4 and parts[3].isdigit():
        last = int(parts[3])
        if last % 4 == 1:
            return f"{parts[0]}.{parts[1]}.{parts[2]}.{last + 1}"
        if last % 4 == 2:
            return f"{parts[0]}.{parts[1]}.{parts[2]}.{last - 1}"
    return ""

results = []

for up in sorted(glob.glob("/usr/local/bin/esp*-up.sh")):
    m = re.search(r"/esp(\d+)-up\.sh$", up.replace("\\", "/"))
    if not m:
        continue
    tid = int(m.group(1))
    v = extract_vars(up)
    ifn = f"esp{tid}"
    up_ok, live_mtu = link_info(ifn)
    ltun = v.get("LOCAL_TUN", "")
    ike_port = 0
    if (v.get("IKE_PORT") or "").isdigit():
        ike_port = int(v["IKE_PORT"])
    encap_val = str(v.get("ENCAP_MODE", "") or "").strip().lower()
    dir_val = str(v.get("DIRECTION", "") or "").strip().lower()
    role_val = v.get("ROLE") or ("kharej" if ltun.split("/")[0].endswith(".2") else "iran")
    lport = int(v["LOCAL_PORT"]) if (v.get("LOCAL_PORT") or "").isdigit() else 0
    rport = int(v["REMOTE_PORT"]) if (v.get("REMOTE_PORT") or "").isdigit() else 0
    swan_path = f"/etc/swanctl/conf.d/esp-tun-{tid}.conf"
    if os.path.isfile(swan_path):
        try:
            with open(swan_path, "r", encoding="utf-8", errors="replace") as sf:
                stxt = sf.read()
                if encap_val not in ("yes", "no"):
                    m_en = re.search(r"^\s*encap\s*=\s*(yes|no)\b", stxt, re.M)
                    if m_en:
                        encap_val = m_en.group(1).lower()
                if dir_val not in ("direct", "reverse"):
                    m_sa = re.search(r"^\s*start_action\s*=\s*(start|none)\b", stxt, re.M)
                    if m_sa:
                        sa = m_sa.group(1).lower()
                        if (role_val == "iran" and sa == "none") or (role_val == "kharej" and sa == "start"):
                            dir_val = "reverse"
                        else:
                            dir_val = "direct"
                if not (1 <= lport <= 65535):
                    m_lp = re.search(r"^\s*local_port\s*=\s*(\d+)\b", stxt, re.M)
                    if m_lp:
                        lport = int(m_lp.group(1))
                if not (1 <= rport <= 65535):
                    m_rp = re.search(r"^\s*remote_port\s*=\s*(\d+)\b", stxt, re.M)
                    if m_rp:
                        rport = int(m_rp.group(1))
        except Exception:
            pass
    if encap_val not in ("yes", "no"):
        encap_val = "no"
    if not (1 <= ike_port <= 65535) and (1 <= lport <= 65535):
        ike_port = (lport - 1) if (encap_val == "yes" and lport > 1 and lport != 4500) else (500 if encap_val == "yes" and lport == 4500 else lport)
    if not (1 <= ike_port <= 65535):
        ike_port = 500
    if not (1 <= lport <= 65535):
        lport = (ike_port + 1) if encap_val == "yes" else ike_port
    if not (1 <= rport <= 65535):
        rport = lport
    results.append({
        "id": tid, "protocol": "esp_direct", "ifname": ifn,
        "role": role_val,
        "mode": v.get("DSR_MODE", "xforwarder"),
        "direction": dir_val if dir_val in ("direct", "reverse") else "direct",
        "local_real": v.get("LOCAL_REAL", ""), "remote_real": v.get("REMOTE_REAL", ""),
        "if_wan": v.get("IF_WAN", ""), "if_id": v.get("IF_ID", ""),
        "local_tun": ltun, "remote_tun": v.get("REMOTE_TUN") or derive_remote(ltun),
        "mtu": int(v.get("TUN_MTU") or live_mtu or 1400), "port": ike_port,
        "encap": encap_val, "local_port": lport, "remote_port": rport,
        "service": f"esp-tunnel-{tid}.service", "status": svc_active(f"esp-tunnel-{tid}.service"), "link_up": up_ok,
    })

for proto, prefix, default_mtu in (("gre_fou", "gre", 1392), ("ipip_fou", "ipip", 1400)):
    for up in sorted(glob.glob(f"/usr/local/bin/{prefix}*-up.sh")):
        m = re.search(rf"/{prefix}(\d+)-up\.sh$", up.replace("\\", "/"))
        if not m:
            continue
        tid = int(m.group(1))
        v = extract_vars(up)
        ifn = f"{prefix}{tid}"
        up_ok, live_mtu = link_info(ifn)
        ltun = v.get("LOCAL_TUN", "")
        cm = (v.get("CARRIER_MODE") or ("direct" if v.get("FOU_ENABLE", "yes").lower() == "no" else "fou")).lower()
        if cm not in ("fou", "direct", "6to4", "4in6"):
            cm = "fou"
        raw_port = v.get("FOU_PORT", "")
        port_val = int(raw_port) if (cm == "fou" and str(raw_port).isdigit()) else (4500 if cm == "fou" else 0)
        item = {
            "id": tid, "protocol": proto, "carrier": cm, "ifname": ifn,
            "role": "kharej" if ltun.split("/")[0].endswith(".2") else "iran",
            "local_real": v.get("LOCAL_REAL", ""), "remote_real": v.get("REMOTE_REAL", ""),
            "local_v6": v.get("LOCAL_V6", ""), "remote_v6": v.get("REMOTE_V6", ""),
            "sit_if": v.get("SIT_IF", "") or (f"sit-{prefix}{tid}" if cm == "6to4" else ""),
            "if_wan": v.get("IF_WAN", ""),
            "local_tun": ltun, "remote_tun": derive_remote(ltun),
            "mtu": int(v.get("TUN_MTU") or live_mtu or default_mtu), "port": port_val,
            "local_spoof": v.get("LOCAL_SPOOF", ""), "remote_spoof": v.get("REMOTE_SPOOF", ""),
            "service": f"{prefix}-tunnel-{tid}.service", "status": svc_active(f"{prefix}-tunnel-{tid}.service"), "link_up": up_ok,
        }
        if proto == "gre_fou":
            item["gre_key"] = int(v.get("GRE_KEY") or tid)
        results.append(item)

seen_tcptun_ids = set()
seen_tcptun_ifaces = set()
wan_ip_cached = None
def get_wan_ip():
    global wan_ip_cached
    if wan_ip_cached is None:
        wan_ip_cached = default_wan_ip()
    return wan_ip_cached

for cfg in sorted(glob.glob("/etc/tcptun/tcptun-*.conf")):
    m = re.search(r"/tcptun-(\d+)\.conf$", cfg.replace("\\", "/"))
    if not m:
        continue
    tid = int(m.group(1))
    v = extract_vars(cfg)
    ifn = v.get("IFNAME") or f"tcptun{tid}"
    up_ok, live_mtu = link_info(ifn)
    ltun = v.get("LOCAL_TUN", "") or live_ipv4_cidr(ifn)
    mode = v.get("MODE", "client")
    role = "kharej" if ltun.split("/")[0].endswith(".2") or (not ltun and mode == "server") else "iran"
    direction = (v.get("DIRECTION") or ("reverse" if (role == "iran" and mode == "server") or (role == "kharej" and mode == "client") else "direct")).lower()
    seen_tcptun_ids.add(tid)
    seen_tcptun_ifaces.add(ifn)
    results.append({
        "id": tid, "protocol": "tcp_tun", "ifname": ifn,
        "role": role, "mode": mode, "direction": direction,
        "local_real": v.get("LOCAL_REAL", "") or get_wan_ip(), "remote_real": v.get("REMOTE_REAL", ""),
        "if_wan": v.get("IF_WAN", ""),
        "local_tun": ltun, "remote_tun": v.get("REMOTE_TUN") or derive_remote(ltun),
        "mtu": int(v.get("MTU") or live_mtu or 1400), "port": int(v.get("PORT") or 4433),
        "port_span": int(v.get("PORT_SPAN") or 1),
        "streams": int(v.get("STREAMS") or 8), "race": int(v.get("RACE_DATA") or 2), "race_small": int(v.get("RACE_SMALL") or 3),
        "stream_ttl": int(v.get("STREAM_TTL") or 0),
        "obfs": (v.get("OBFS") or "none").lower(), "ecmp_guard": int(v.get("ECMP_GUARD") if v.get("ECMP_GUARD") not in (None, "") else 1),
        "local_spoof": v.get("LOCAL_SPOOF", ""), "remote_spoof": v.get("REMOTE_SPOOF", ""),
        "service": f"tcptun-tunnel-{tid}.service", "status": svc_active(f"tcptun-tunnel-{tid}.service"), "link_up": up_ok,
    })

proc_tcptun = {}
for cmdline_path in glob.glob("/proc/[0-9]*/cmdline"):
    try:
        with open(cmdline_path, "rb") as f:
            raw_args = [x.decode("utf-8", "replace") for x in f.read().split(b"\x00") if x]
        if raw_args and os.path.basename(raw_args[0]) == "tcptun":
            p_args = parse_tcptun_tokens(raw_args[1:])
            p_ifn = p_args.get("--ifname") or "tcptun1"
            proc_tcptun[p_ifn] = p_args
    except Exception:
        pass

unit_patterns = (
    "/etc/systemd/system/tcptun-tunnel-*.service",
    "/lib/systemd/system/tcptun-tunnel-*.service",
    "/usr/lib/systemd/system/tcptun-tunnel-*.service",
    "/etc/systemd/system/tcptun-*.service",
    "/etc/systemd/system/tcptun[0-9]*.service",
)
unit_files = []
for pat in unit_patterns:
    unit_files.extend(glob.glob(pat))

for unit in sorted(set(unit_files)):
    unit_norm = unit.replace("\\", "/")
    m = re.search(r"/tcptun(?:-tunnel-|-)?(\d+)\.service$", unit_norm)
    if not m:
        continue
    tid = int(m.group(1))
    if tid in seen_tcptun_ids:
        continue
    exec_start = ""
    exec_post = ""
    try:
        with open(unit, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                ls = line.strip()
                if ls.startswith("ExecStart="):
                    exec_start = ls.split("=", 1)[1].lstrip("-@")
                elif ls.startswith("ExecStartPost="):
                    exec_post += " " + ls.split("=", 1)[1].lstrip("-@")
    except Exception:
        continue
    try:
        args = parse_tcptun_tokens(shlex.split(exec_start))
    except Exception:
        args = {}
    ifn = args.get("--ifname") or f"tcptun{tid}"
    for k, val in proc_tcptun.get(ifn, {}).items():
        args.setdefault(k, val)
    if ifn in seen_tcptun_ifaces:
        continue
    up_candidates = [f"/usr/local/bin/tcptun-up-{tid}.sh", f"/usr/local/bin/tcptun{tid}-up.sh", f"/usr/local/bin/{ifn}-up.sh"]
    m_up = re.search(r"(/[^\s'\"]+up[^\s'\"]*\.sh)", exec_post)
    if m_up:
        up_candidates.insert(0, m_up.group(1))
    up_ok, live_mtu = link_info(ifn)
    ltun, script_mtu, up_extra = extract_tcptun_up_info(up_candidates, exec_post)
    if not ltun:
        ltun = live_ipv4_cidr(ifn)
    mode = args.get("--mode") or ("server" if ltun.split("/")[0].endswith(".2") else "client")
    role = "kharej" if (mode == "server" or ltun.split("/")[0].endswith(".2")) else "iran"
    direction = "reverse" if ((role == "iran" and mode == "server") or (role == "kharej" and mode == "client")) else "direct"
    svc_name = os.path.basename(unit_norm)
    seen_tcptun_ids.add(tid)
    seen_tcptun_ifaces.add(ifn)
    results.append({
        "id": tid, "protocol": "tcp_tun", "ifname": ifn,
        "role": role, "mode": mode, "direction": direction,
        "local_real": up_extra.get("LOCAL_REAL") or get_wan_ip(),
        "remote_real": args.get("--remote", "") or up_extra.get("REMOTE_REAL", ""),
        "if_wan": up_extra.get("IF_WAN", ""),
        "local_spoof": up_extra.get("LOCAL_SPOOF", ""),
        "remote_spoof": up_extra.get("REMOTE_SPOOF", ""),
        "local_tun": ltun, "remote_tun": derive_remote(ltun),
        "mtu": int(live_mtu or script_mtu or 1400),
        "port": int(args.get("--port") or 4433),
        "streams": int(args.get("--streams") or 8),
        "race": int(args.get("--race") or 2),
        "race_small": int(args.get("--race-small") or 3),
        "stream_ttl": int(args.get("--stream-ttl") or 0),
        "obfs": (args.get("--obfs") or "none").lower(),
        "ecmp_guard": int(args.get("--ecmp-guard") if args.get("--ecmp-guard") not in (None, "") else 1),
        "service": svc_name, "status": svc_active(svc_name), "link_up": up_ok,
    })

for net_path in sorted(glob.glob("/sys/class/net/tcptun*")):
    ifn = os.path.basename(net_path)
    m = re.match(r"^tcptun(\d+)$", ifn)
    if not m:
        continue
    tid = int(m.group(1))
    if tid in seen_tcptun_ids or ifn in seen_tcptun_ifaces:
        continue
    args = proc_tcptun.get(ifn, {})
    up_ok, live_mtu = link_info(ifn)
    ltun = live_ipv4_cidr(ifn)
    mode = args.get("--mode") or ("server" if ltun.split("/")[0].endswith(".2") else "client")
    role = "kharej" if (mode == "server" or ltun.split("/")[0].endswith(".2")) else "iran"
    seen_tcptun_ids.add(tid)
    seen_tcptun_ifaces.add(ifn)
    results.append({
        "id": tid, "protocol": "tcp_tun", "ifname": ifn,
        "role": role, "mode": mode,
        "local_real": get_wan_ip(), "remote_real": args.get("--remote", ""),
        "local_tun": ltun, "remote_tun": derive_remote(ltun),
        "mtu": int(live_mtu or 1400),
        "port": int(args.get("--port") or 4433),
        "streams": int(args.get("--streams") or 8),
        "race": int(args.get("--race") or 2),
        "race_small": int(args.get("--race-small") or 3),
        "stream_ttl": int(args.get("--stream-ttl") or 0),
        "obfs": (args.get("--obfs") or "none").lower(),
        "ecmp_guard": int(args.get("--ecmp-guard") if args.get("--ecmp-guard") not in (None, "") else 1),
        "service": f"tcptun-tunnel-{tid}.service",
        "status": svc_active(f"tcptun-tunnel-{tid}.service"),
        "link_up": up_ok,
    })

seen_udptun_ids = set()
seen_udptun_ifaces = set()
for cfg in sorted(glob.glob("/etc/udptun/udptun-*.conf")):
    m = re.search(r"/udptun-(\d+)\.conf$", cfg.replace("\\", "/"))
    if not m:
        continue
    tid = int(m.group(1))
    v = extract_vars(cfg)
    ifn = v.get("IFNAME") or f"udptun{tid}"
    up_ok, live_mtu = link_info(ifn)
    ltun = v.get("LOCAL_TUN", "") or live_ipv4_cidr(ifn)
    mode = v.get("MODE", "client")
    role = "kharej" if ltun.split("/")[0].endswith(".2") or (not ltun and mode == "server") else "iran"
    direction = (v.get("DIRECTION") or ("reverse" if (role == "iran" and mode == "server") or (role == "kharej" and mode == "client") else "direct")).lower()
    seen_udptun_ids.add(tid)
    seen_udptun_ifaces.add(ifn)
    results.append({
        "id": tid, "protocol": "udp_rotate", "ifname": ifn,
        "role": role, "mode": mode, "direction": direction,
        "local_real": v.get("LOCAL_REAL", "") or get_wan_ip(), "remote_real": v.get("REMOTE_REAL", ""),
        "if_wan": v.get("IF_WAN", ""),
        "local_tun": ltun, "remote_tun": v.get("REMOTE_TUN") or derive_remote(ltun),
        "mtu": int(v.get("MTU") or live_mtu or 1400), "port": int(v.get("PORT") or 8450),
        "rotate_bytes": int(v.get("ROTATE_BYTES") or 16384),
        "rotate_pkts": int(v.get("ROTATE_PKTS") or 20),
        "rotate_ms": int(v.get("ROTATE_MS") or 1500),
        "race_small": int(v.get("RACE_SMALL") or 2),
        "obfs": (v.get("OBFS") or "xor").lower(),
        "local_spoof": v.get("LOCAL_SPOOF", ""), "remote_spoof": v.get("REMOTE_SPOOF", ""),
        "service": f"udptun-tunnel-{tid}.service", "status": svc_active(f"udptun-tunnel-{tid}.service"), "link_up": up_ok,
    })

proc_udptun = {}
for cmdline_path in glob.glob("/proc/[0-9]*/cmdline"):
    try:
        with open(cmdline_path, "rb") as f:
            raw_args = [x.decode("utf-8", "replace") for x in f.read().split(b"\x00") if x]
        if raw_args and os.path.basename(raw_args[0]) == "udptun":
            p_args = parse_tcptun_tokens(raw_args[1:])
            p_ifn = p_args.get("--ifname") or "udptun1"
            proc_udptun[p_ifn] = p_args
    except Exception:
        pass

for net_path in sorted(glob.glob("/sys/class/net/udptun*")):
    ifn = os.path.basename(net_path)
    m = re.match(r"^udptun(\d+)$", ifn)
    if not m:
        continue
    tid = int(m.group(1))
    if tid in seen_udptun_ids or ifn in seen_udptun_ifaces:
        continue
    args = proc_udptun.get(ifn, {})
    up_ok, live_mtu = link_info(ifn)
    ltun = live_ipv4_cidr(ifn)
    mode = args.get("--mode") or ("server" if ltun.split("/")[0].endswith(".2") else "client")
    role = "kharej" if (mode == "server" or ltun.split("/")[0].endswith(".2")) else "iran"
    seen_udptun_ids.add(tid)
    seen_udptun_ifaces.add(ifn)
    results.append({
        "id": tid, "protocol": "udp_rotate", "ifname": ifn,
        "role": role, "mode": mode,
        "local_real": get_wan_ip(), "remote_real": args.get("--remote", ""),
        "local_tun": ltun, "remote_tun": derive_remote(ltun),
        "mtu": int(live_mtu or 1400),
        "port": int(args.get("--port") or 8450),
        "rotate_bytes": int(args.get("--rotate-bytes") or 16384),
        "rotate_pkts": int(args.get("--rotate-pkts") or 20),
        "rotate_ms": int(args.get("--rotate-ms") or 1500),
        "race_small": int(args.get("--race-small") or 2),
        "obfs": (args.get("--obfs") or "xor").lower(),
        "service": f"udptun-tunnel-{tid}.service",
        "status": svc_active(f"udptun-tunnel-{tid}.service"),
        "link_up": up_ok,
    })

seen_bh_ids = set()
seen_bh_ifaces = set()
for cfg in sorted(glob.glob("/etc/backhaul/bh-*.env")):
    m = re.search(r"/bh-(\d+)\.env$", cfg.replace("\\", "/"))
    if not m:
        continue
    tid = int(m.group(1))
    v = extract_vars(cfg)
    ifn = v.get("IFNAME") or f"bh{tid}"
    up_ok, live_mtu = link_info(ifn)
    ltun = v.get("LOCAL_TUN", "") or live_ipv4_cidr(ifn)
    mode = v.get("MODE", "client")
    role = (v.get("ROLE") or ("kharej" if ltun.split("/")[0].endswith(".2") or (not ltun and mode == "server") else "iran")).lower()
    direction = (v.get("DIRECTION") or ("reverse" if (role == "iran" and mode == "server") or (role == "kharej" and mode == "client") else "direct")).lower()
    seen_bh_ids.add(tid)
    seen_bh_ifaces.add(ifn)
    results.append({
        "id": tid, "protocol": "backhaul", "ifname": ifn,
        "role": role, "mode": mode, "direction": direction,
        "encapsulation": (v.get("ENCAPSULATION") or "ipx").lower(),
        "ipx_profile": (v.get("IPX_PROFILE") or "udp").lower(),
        "local_real": v.get("LOCAL_REAL", "") or get_wan_ip(), "remote_real": v.get("REMOTE_REAL", ""),
        "if_wan": v.get("IF_WAN", ""),
        "local_tun": ltun, "remote_tun": v.get("REMOTE_TUN") or derive_remote(ltun),
        "mtu": int(v.get("MTU") or live_mtu or 1320), "port": int(v.get("PORT") or 8443),
        "local_spoof": v.get("LOCAL_SPOOF", ""), "remote_spoof": v.get("REMOTE_SPOOF", ""),
        "service": f"backhaul-bh-{tid}.service", "status": svc_active(f"backhaul-bh-{tid}.service"), "link_up": up_ok,
    })

for net_path in sorted(glob.glob("/sys/class/net/bh*")):
    ifn = os.path.basename(net_path)
    m = re.match(r"^bh(\d+)$", ifn)
    if not m:
        continue
    tid = int(m.group(1))
    if tid in seen_bh_ids or ifn in seen_bh_ifaces:
        continue
    up_ok, live_mtu = link_info(ifn)
    ltun = live_ipv4_cidr(ifn)
    role = "kharej" if ltun.split("/")[0].endswith(".2") else "iran"
    seen_bh_ids.add(tid)
    seen_bh_ifaces.add(ifn)
    results.append({
        "id": tid, "protocol": "backhaul", "ifname": ifn,
        "role": role, "mode": "server" if role == "kharej" else "client",
        "encapsulation": "ipx", "ipx_profile": "udp",
        "local_real": get_wan_ip(), "remote_real": "",
        "local_tun": ltun, "remote_tun": derive_remote(ltun),
        "mtu": int(live_mtu or 1320), "port": 8443,
        "service": f"backhaul-bh-{tid}.service",
        "status": svc_active(f"backhaul-bh-{tid}.service"),
        "link_up": up_ok,
    })

seen_bpftun_ids = set()
seen_bpftun_ifaces = set()
for cfg in sorted(glob.glob("/etc/bpftun/bpftun-*.conf")):
    m = re.search(r"/bpftun-(\d+)\.conf$", cfg.replace("\\", "/"))
    if not m:
        continue
    tid = int(m.group(1))
    v = extract_vars(cfg)
    ifn = v.get("IFNAME") or f"bpftun{tid}"
    up_ok, live_mtu = link_info(ifn)
    ltun = v.get("LOCAL_TUN", "") or live_ipv4_cidr(ifn)
    role = (v.get("ROLE") or ("kharej" if ltun.split("/")[0].endswith(".2") else "iran")).lower()
    direction = (v.get("DIRECTION") or "direct").lower()
    carrier = (v.get("CARRIER") or "esp-slim").lower()
    seen_bpftun_ids.add(tid)
    seen_bpftun_ifaces.add(ifn)
    results.append({
        "id": tid, "protocol": "bpf_tun", "ifname": ifn,
        "role": role, "mode": "server" if str(v.get("IS_SERVER", "0")) == "1" else "client",
        "direction": direction, "carrier": carrier,
        "local_real": v.get("LOCAL_REAL", "") or get_wan_ip(), "remote_real": v.get("REMOTE_REAL", ""),
        "if_wan": v.get("IF_WAN", ""),
        "local_tun": ltun, "remote_tun": v.get("REMOTE_TUN") or derive_remote(ltun),
        "mtu": int(v.get("MTU") or live_mtu or 1420),
        "port": 0 if carrier == "esp-slim" else int(v.get("PORT") or (4433 if carrier == "fake-tcp" else 8443)),
        "sni": v.get("SNI", "dl.google.com"),
        "local_spoof": v.get("LOCAL_SPOOF", ""), "remote_spoof": v.get("REMOTE_SPOOF", ""),
        "service": f"bpftun-tunnel-{tid}.service", "status": svc_active(f"bpftun-tunnel-{tid}.service"), "link_up": up_ok,
    })

for net_path in sorted(glob.glob("/sys/class/net/bpftun*")):
    ifn = os.path.basename(net_path)
    m = re.match(r"^bpftun(\d+)$", ifn)
    if not m:
        continue
    tid = int(m.group(1))
    if tid in seen_bpftun_ids or ifn in seen_bpftun_ifaces:
        continue
    up_ok, live_mtu = link_info(ifn)
    ltun = live_ipv4_cidr(ifn)
    role = "kharej" if ltun.split("/")[0].endswith(".2") else "iran"
    seen_bpftun_ids.add(tid)
    seen_bpftun_ifaces.add(ifn)
    results.append({
        "id": tid, "protocol": "bpf_tun", "ifname": ifn,
        "role": role, "mode": "server" if role == "kharej" else "client",
        "direction": "direct", "carrier": "esp-slim",
        "local_real": get_wan_ip(), "remote_real": "",
        "local_tun": ltun, "remote_tun": derive_remote(ltun),
        "mtu": int(live_mtu or 1420), "port": 0,
        "service": f"bpftun-tunnel-{tid}.service", "status": svc_active(f"bpftun-tunnel-{tid}.service"), "link_up": up_ok,
    })

seen_nonet_ids = set()
seen_nonet_ifaces = set()
for cfg in sorted(glob.glob("/etc/nonetun/nonetun-*.env")):
    m = re.search(r"/nonetun-(\d+)\.env$", cfg.replace("\\", "/"))
    if not m:
        continue
    tid = int(m.group(1))
    v = extract_vars(cfg)
    ifn = v.get("IFNAME") or f"nonet{tid}"
    up_ok, live_mtu = link_info(ifn)
    ltun = v.get("LOCAL_TUN", "") or live_ipv4_cidr(ifn)
    mode = (v.get("MODE") or "client").lower()
    role = (v.get("ROLE") or ("kharej" if ltun.split("/")[0].endswith(".2") or (not ltun and mode == "server") else "iran")).lower()
    direction = (v.get("DIRECTION") or ("reverse" if (role == "iran" and mode == "server") or (role == "kharej" and mode == "client") else "direct")).lower()
    seen_nonet_ids.add(tid)
    seen_nonet_ifaces.add(ifn)
    results.append({
        "id": tid, "protocol": "none_tun", "ifname": ifn,
        "role": role, "mode": mode, "direction": direction,
        "ipx_profile": (v.get("IPX_PROFILE") or "tcp").lower(),
        "local_real": v.get("LOCAL_REAL", "") or get_wan_ip(), "remote_real": v.get("REMOTE_REAL", ""),
        "if_wan": v.get("IF_WAN", ""),
        "local_tun": ltun, "remote_tun": v.get("REMOTE_TUN") or derive_remote(ltun),
        "mtu": int(v.get("MTU") or live_mtu or 1320), "port": int(v.get("PORT") or 443),
        "health_port": int(v.get("HEALTH_PORT") or 53),
        "encrypt": str(v.get("ENCRYPT", "0")).lower() in ("1", "true", "yes"),
        "algorithm": (v.get("ALGORITHM") or "aes-256-gcm").lower(),
        "tpacket_profile": (v.get("TPACKET_PROFILE") or "balanced").lower(),
        "local_spoof": v.get("LOCAL_SPOOF", ""), "remote_spoof": v.get("REMOTE_SPOOF", ""),
        "service": f"none-tun-{tid}.service", "status": svc_active(f"none-tun-{tid}.service"), "link_up": up_ok,
    })

for net_path in sorted(glob.glob("/sys/class/net/nonet*")):
    ifn = os.path.basename(net_path)
    m = re.match(r"^nonet(\d+)$", ifn)
    if not m:
        continue
    tid = int(m.group(1))
    if tid in seen_nonet_ids or ifn in seen_nonet_ifaces:
        continue
    up_ok, live_mtu = link_info(ifn)
    ltun = live_ipv4_cidr(ifn)
    role = "kharej" if ltun.split("/")[0].endswith(".2") else "iran"
    seen_nonet_ids.add(tid)
    seen_nonet_ifaces.add(ifn)
    results.append({
        "id": tid, "protocol": "none_tun", "ifname": ifn,
        "role": role, "mode": "server" if role == "kharej" else "client",
        "ipx_profile": "tcp",
        "local_real": get_wan_ip(), "remote_real": "",
        "local_tun": ltun, "remote_tun": derive_remote(ltun),
        "mtu": int(live_mtu or 1320), "port": 443,
        "health_port": 53, "encrypt": False,
        "service": f"none-tun-{tid}.service", "status": svc_active(f"none-tun-{tid}.service"), "link_up": up_ok,
    })

def tcp_listening(port_num):
    try:
        r = subprocess.run(["ss", "-Htlpn"], capture_output=True, text=True, timeout=2)
        pat = re.compile(r":" + str(int(port_num)) + r"\b")
        return bool(pat.search(r.stdout or ""))
    except Exception:
        return False

for cfg in sorted(glob.glob("/etc/xhttp-split/xhttp-*.env")):
    m = re.search(r"/xhttp-(\d+)\.env$", cfg.replace("\\", "/"))
    if not m:
        continue
    tid = int(m.group(1))
    v = extract_vars(cfg)
    ifn = v.get("IFNAME") or f"xhttp{tid}"
    role = (v.get("ROLE") or "iran").lower()
    mode = (v.get("MODE") or ("exit" if role == "kharej" else "upload")).lower()
    dir_val = (v.get("DIRECTION") or "direct").lower()
    sec_mode = (v.get("SECURITY_MODE") or "tls").lower()
    port = int(v.get("PORT") or 9443)
    pub_port = int(v.get("PUBLIC_PORT") or 443)
    raw_dlp = str(v.get("DOWNLOAD_PORT", "")).strip()
    dl_port = int(raw_dlp) if raw_dlp.isdigit() else 8445
    listen_p = pub_port if role == "iran" else ((dl_port or port) if dir_val == "reverse" else port)
    svc = f"xhttp-split-{tid}.service"
    st = svc_active(svc)
    status_p = int(v.get("STATUS_PORT") or (19180 + tid))
    st_json = {}
    if st == "active" and status_p > 0:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{status_p}/status", timeout=0.5) as resp:
                st_json = json.loads(resp.read().decode("utf-8", "replace"))
                if not isinstance(st_json, dict):
                    st_json = {}
        except Exception:
            st_json = {}
    ltun = v.get("LOCAL_TUN") or (f"10.91.{tid}.2/30" if role == "kharej" else f"10.91.{tid}.1/30")
    raw_ma = str(v.get("MAX_AGE", "")).strip()
    results.append({
        "id": tid, "protocol": "xhttp_split", "ifname": ifn,
        "role": role, "mode": mode, "direction": dir_val, "security_mode": sec_mode,
        "local_real": v.get("LOCAL_REAL", "") or get_wan_ip(),
        "remote_real": v.get("REMOTE_REAL", ""),
        "if_wan": v.get("IF_WAN", ""),
        "local_tun": ltun,
        "remote_tun": v.get("REMOTE_TUN") or derive_remote(ltun),
        "mtu": int(v.get("MTU") or 1400),
        "port": port,
        "public_port": pub_port,
        "download_port": dl_port,
        "upload_domain": v.get("UPLOAD_DOMAIN", ""),
        "download_domain": v.get("DOWNLOAD_DOMAIN", ""),
        "download_tls_name": v.get("DOWNLOAD_TLS_NAME", ""),
        "route_path": v.get("ROUTE_PATH", "/xhttp"),
        "inbound_target": v.get("INBOUND_TARGET", "127.0.0.1:19101"),
        "max_age": int(raw_ma) if raw_ma.isdigit() else 60,
        "prewarm": str(v.get("PREWARM", "1")).lower() in ("1", "true", "yes"),
        "max_streams": int(v.get("MAX_STREAMS") or 0),
        "front_cidrs": v.get("FRONT_CIDRS", ""),
        "cert_file": v.get("CERT_FILE", ""),
        "key_file": v.get("KEY_FILE", ""),
        "status_port": status_p,
        "upload_bytes": int(st_json.get("upload_bytes") or 0),
        "download_bytes": int(st_json.get("download_bytes") or 0),
        "active_streams": int(st_json.get("active_streams") or 0),
        "accepted_streams": int(st_json.get("accepted_streams") or 0),
        "upstream_errors": int(st_json.get("upstream_errors") or 0),
        "backhaul_rotations": int(st_json.get("backhaul_rotations") or 0),
        "uptime_seconds": int(st_json.get("uptime_seconds") or 0),
        "service": svc, "status": st,
        "link_up": (st == "active") and tcp_listening(listen_p),
    })

for cfg in sorted(glob.glob("/etc/dagger-dcpi/dcpi-*.env")):
    m = re.search(r"/dcpi-(\d+)\.env$", cfg.replace("\\", "/"))
    if not m:
        continue
    tid = int(m.group(1))
    v = extract_vars(cfg)
    ifn = v.get("IFNAME") or f"dcvip{tid}"
    up_ok, live_mtu = link_info(ifn)
    role = (v.get("ROLE") or "iran").lower()
    ltun = v.get("LOCAL_TUN") or (f"10.94.{tid}.2/30" if role == "kharej" else f"10.94.{tid}.1/30")
    raw_port = str(v.get("PORT") or "0").strip()
    im = (v.get("IPX_MODE") or "icmp").lower()
    lr = v.get("LOCAL_REAL", "")
    rr = v.get("REMOTE_REAL", "")
    svc = f"dagger-dcpi-{tid}.service"
    results.append({
        "id": tid, "protocol": "dagger_dcpi", "ifname": ifn,
        "role": role,
        "direction": (v.get("DIRECTION") or "direct").lower(),
        "ipx_mode": im,
        "dcpi_mode": str(v.get("DCPI_MODE", "1")).lower() in ("1", "true", "yes"),
        "local_real": ("" if im == "proto58" else (lr or get_wan_ip())),
        "remote_real": ("" if im == "proto58" else rr),
        "local_v6": (lr if im == "proto58" else ""),
        "remote_v6": (rr if im == "proto58" else ""),
        "if_wan": v.get("IF_WAN", ""),
        "local_tun": ltun,
        "remote_tun": v.get("REMOTE_TUN") or derive_remote(ltun),
        "mtu": int(v.get("MTU") or live_mtu or 1280),
        "port": int(raw_port) if raw_port.isdigit() else 0,
        "local_spoof": v.get("LOCAL_SPOOF", ""),
        "remote_spoof": v.get("REMOTE_SPOOF", ""),
        "service": svc, "status": svc_active(svc), "link_up": up_ok,
    })

print(json.dumps(results))
PY
""".strip()


def _subnet_prefix_from_cidr(local_tun: str) -> str:
    parts = str(local_tun or "").split("/", 1)[0].strip().split(".")
    return ".".join(parts[:3]) if len(parts) == 4 else ""


def _is_valid_ipv4(val: str) -> bool:
    try:
        ipaddress.IPv4Address(str(val or "").strip())
        return True
    except ValueError:
        return False


def parse_node_tunnels_output(stdout: str, node_id: str, node_label: str = "") -> List[Dict[str, Any]]:
    """Parses JSON discovery output into normalized per-endpoint tunnel records."""
    raw = (stdout or "").strip()
    if not raw:
        return []
    parsed = None
    for line in reversed(raw.splitlines()):
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            try:
                parsed = json.loads(s)
                break
            except Exception:
                continue
    if not isinstance(parsed, list):
        return []

    items: List[Dict[str, Any]] = []
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        proto = str(entry.get("protocol", "")).strip()
        if proto not in TUNNEL_PROTOCOLS:
            continue
        tid = int(entry.get("id", 0) or 0)
        if tid <= 0:
            continue
        meta = TUNNEL_PROTOCOLS[proto]
        item = {
            "node_id": node_id,
            "node_label": node_label or node_id,
            "id": tid,
            "protocol": proto,
            "ifname": str(entry.get("ifname", f"{meta['if_prefix']}{tid}")),
            "role": str(entry.get("role", "iran")).lower(),
            "mode": str(entry.get("mode", "")),
            "local_real": str(entry.get("local_real", "")),
            "remote_real": str(entry.get("remote_real", "")),
            "local_tun": str(entry.get("local_tun", "")),
            "remote_tun": str(entry.get("remote_tun", "")),
            "subnet_prefix": _subnet_prefix_from_cidr(str(entry.get("local_tun", ""))),
            "mtu": int(entry.get("mtu", meta["default_mtu"]) or meta["default_mtu"]),
            "port": int(meta["default_port"] if entry.get("port") in (None, "") else entry.get("port")),
            "port_span": entry.get("port_span"),
            "gre_key": entry.get("gre_key"),
            "streams": entry.get("streams"),
            "race": entry.get("race"),
            "race_small": entry.get("race_small"),
            "stream_ttl": entry.get("stream_ttl"),
            "obfs": entry.get("obfs"),
            "ecmp_guard": entry.get("ecmp_guard"),
            "local_spoof": entry.get("local_spoof", ""),
            "remote_spoof": entry.get("remote_spoof", ""),
            "service": str(entry.get("service", "")),
            "status": str(entry.get("status", "unknown")),
            "link_up": bool(entry.get("link_up", False)),
        }
        if proto == "esp_direct" or entry.get("encap") in ("yes", "no"):
            item["encap"] = "yes" if str(entry.get("encap", "")).lower() == "yes" else "no"
        if proto == "backhaul" or entry.get("encapsulation") in ("ipx", "tcp"):
            item["encapsulation"] = "tcp" if str(entry.get("encapsulation", "")).lower() == "tcp" else "ipx"
            item["ipx_profile"] = str(entry.get("ipx_profile") or "udp").lower()
        if proto == "none_tun":
            item["ipx_profile"] = str(entry.get("ipx_profile") or "tcp").lower()
            if entry.get("health_port") is not None:
                item["health_port"] = int(entry.get("health_port") or 53)
            if entry.get("encrypt") is not None:
                item["encrypt"] = bool(entry.get("encrypt"))
            if entry.get("algorithm"):
                item["algorithm"] = str(entry.get("algorithm")).lower()
            if entry.get("tpacket_profile"):
                item["tpacket_profile"] = str(entry.get("tpacket_profile")).lower()
        if proto == "dagger_dcpi":
            item["ipx_mode"] = str(entry.get("ipx_mode") or "icmp").lower()
            item["dcpi_mode"] = bool(entry.get("dcpi_mode", True))
            if entry.get("local_v6"):
                item["local_v6"] = str(entry["local_v6"])
            if entry.get("remote_v6"):
                item["remote_v6"] = str(entry["remote_v6"])
        if proto in ("esp_direct", "tcp_tun", "udp_rotate", "bpf_tun", "backhaul", "none_tun", "dagger_dcpi") or entry.get("direction") in ("direct", "reverse"):
            item["direction"] = "reverse" if str(entry.get("direction", "")).lower() == "reverse" else "direct"
        if proto == "bpf_tun" or entry.get("carrier") in ("esp-slim", "quic-udp", "fake-tcp"):
            item["carrier"] = str(entry.get("carrier") or "esp-slim").lower()
            if entry.get("sni"):
                item["sni"] = str(entry.get("sni"))
        if proto == "xhttp_split":
            item["public_port"] = int(entry.get("public_port") or 443)
            item["download_port"] = int(entry.get("download_port") or 8445)
            item["upload_domain"] = str(entry.get("upload_domain") or "")
            item["download_domain"] = str(entry.get("download_domain") or "")
            item["download_tls_name"] = str(entry.get("download_tls_name") or "")
            item["route_path"] = str(entry.get("route_path") or "/xhttp")
            item["inbound_target"] = str(entry.get("inbound_target") or "127.0.0.1:19101")
            item["max_age"] = int(entry.get("max_age") if entry.get("max_age") is not None else 60)
            item["prewarm"] = bool(entry.get("prewarm", True))
            item["max_streams"] = int(entry.get("max_streams") or 0)
            item["front_cidrs"] = str(entry.get("front_cidrs") or "")
            item["cert_file"] = str(entry.get("cert_file") or "")
            item["key_file"] = str(entry.get("key_file") or "")
            if entry.get("status_port"):
                item["status_port"] = int(entry["status_port"])
            for sk in ("upload_bytes", "download_bytes", "active_streams", "accepted_streams", "upstream_errors", "backhaul_rotations", "uptime_seconds"):
                if entry.get(sk) is not None and not isinstance(entry.get(sk), bool):
                    try:
                        item[sk] = int(entry[sk])
                    except (TypeError, ValueError):
                        pass
        for pk in ("local_port", "remote_port"):
            pv = entry.get(pk)
            if pv is not None and not isinstance(pv, bool):
                try:
                    pi = int(pv)
                    if 1 <= pi <= 65535:
                        item[pk] = pi
                except (TypeError, ValueError):
                    pass
        items.append(item)
    return items


def discover_node_tunnels(
    node_id: str,
    node_label: str = "",
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Dict[str, Any]:
    """Runs read-only tunnel discovery on a single Primary or remote node."""
    if node_id == PRIMARY_NODE_ID and sys.platform == "win32" and runner is None:
        return {"ok": True, "node_id": node_id, "tunnels": []}
    res = run_node_command(
        node_id, _NODE_DISCOVERY_SCRIPT, timeout=25.0,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )
    if not res.get("ok"):
        return {"ok": False, "node_id": node_id, "error": res.get("error", "Discovery failed"), "tunnels": []}
    return {"ok": True, "node_id": node_id, "tunnels": parse_node_tunnels_output(res.get("stdout", ""), node_id, node_label)}


def _attach_protocol_pair_fields(pair_rec: Dict[str, Any], ep: Dict[str, Any], mrec_row: Optional[Dict[str, Any]]) -> None:
    p = ep["protocol"]
    is_kh_only = ep.get("role") == "kharej" and pair_rec.get("iran") is None
    if p == "esp_direct":
        pair_rec["encap"] = ep.get("encap") or (mrec_row or {}).get("encap") or "no"
        if ep.get("local_port") or (mrec_row or {}).get("local_port"):
            pair_rec["local_port"] = ep.get("local_port") or (mrec_row or {}).get("local_port")
        if ep.get("remote_port") or (mrec_row or {}).get("remote_port"):
            pair_rec["remote_port"] = ep.get("remote_port") or (mrec_row or {}).get("remote_port")
        if ep.get("mode") or (mrec_row or {}).get("mode"):
            pair_rec["mode"] = ep.get("mode") or (mrec_row or {}).get("mode")
        if ep.get("if_id"):
            pair_rec["if_id"] = ep.get("if_id")
    elif p in ("gre_fou", "ipip_fou"):
        cm = str(ep.get("carrier") or (mrec_row or {}).get("carrier") or "fou").lower()
        if cm not in ("fou", "direct", "6to4", "4in6"):
            cm = "fou"
        pair_rec["carrier"] = cm
        if cm != "fou":
            pair_rec["port"] = 0
        if ep.get("sit_if"):
            pair_rec["sit_if"] = ep["sit_if"]
        ir_v6 = ep.get("remote_v6") if is_kh_only else (ep.get("local_v6") or (mrec_row or {}).get("iran_public_ipv6"))
        kh_v6 = ep.get("local_v6") if is_kh_only else (ep.get("remote_v6") or (mrec_row or {}).get("kharej_public_ipv6"))
        if ir_v6:
            pair_rec["iran_public_ipv6"] = ir_v6
        if kh_v6:
            pair_rec["kharej_public_ipv6"] = kh_v6
        if p == "gre_fou" and (ep.get("gre_key") or (mrec_row or {}).get("gre_key")):
            pair_rec["gre_key"] = ep.get("gre_key") or (mrec_row or {}).get("gre_key")
    elif p == "tcp_tun":
        pair_rec["port_span"] = ep.get("port_span") or (mrec_row or {}).get("port_span") or 1
        pair_rec["streams"] = ep.get("streams") or (mrec_row or {}).get("streams")
        pair_rec["race"] = ep.get("race") or (mrec_row or {}).get("race")
        pair_rec["race_small"] = ep.get("race_small") or (mrec_row or {}).get("race_small")
        pair_rec["stream_ttl"] = ep.get("stream_ttl") if ep.get("stream_ttl") is not None else (mrec_row or {}).get("stream_ttl", 0)
        pair_rec["obfs"] = ep.get("obfs") or (mrec_row or {}).get("obfs") or "none"
        pair_rec["ecmp_guard"] = ep.get("ecmp_guard") if ep.get("ecmp_guard") is not None else (mrec_row or {}).get("ecmp_guard", 1)
    elif p == "udp_rotate":
        pair_rec["rotate_bytes"] = ep.get("rotate_bytes") or (mrec_row or {}).get("rotate_bytes") or 16384
        pair_rec["rotate_pkts"] = ep.get("rotate_pkts") or (mrec_row or {}).get("rotate_pkts") or 20
        pair_rec["rotate_ms"] = ep.get("rotate_ms") or (mrec_row or {}).get("rotate_ms") or 1500
        pair_rec["race_small"] = ep.get("race_small") or (mrec_row or {}).get("race_small") or 2
        pair_rec["obfs"] = ep.get("obfs") or (mrec_row or {}).get("obfs") or "xor"
    elif p == "bpf_tun":
        attach_bpftun_pair_fields(pair_rec, ep, mrec_row)
    elif p == "backhaul":
        pair_rec["encapsulation"] = ep.get("encapsulation") or (mrec_row or {}).get("encapsulation") or "ipx"
        pair_rec["ipx_profile"] = ep.get("ipx_profile") or (mrec_row or {}).get("ipx_profile") or "udp"
    elif p == "none_tun":
        attach_nonetun_pair_fields(pair_rec, ep, mrec_row)
    elif p == "dagger_dcpi":
        im = str(ep.get("ipx_mode") or (mrec_row or {}).get("ipx_mode") or "icmp").lower()
        pair_rec["ipx_mode"] = im
        pair_rec["dcpi_mode"] = bool(ep.get("dcpi_mode") if ep.get("dcpi_mode") is not None else (mrec_row or {}).get("dcpi_mode", True))
        if im not in ("udp", "tcp", "bip"):
            pair_rec["port"] = 0
        if im == "proto58":
            ir_v6 = ep.get("remote_v6") if is_kh_only else (ep.get("local_v6") or (mrec_row or {}).get("iran_public_ipv6"))
            kh_v6 = ep.get("local_v6") if is_kh_only else (ep.get("remote_v6") or (mrec_row or {}).get("kharej_public_ipv6"))
            if ir_v6:
                pair_rec["iran_public_ipv6"] = ir_v6
            if kh_v6:
                pair_rec["kharej_public_ipv6"] = kh_v6
    elif p == "xhttp_split":
        for xk in (
            "security_mode", "public_port", "download_port", "upload_domain", "download_domain", "download_tls_name",
            "route_path", "inbound_target", "max_age", "prewarm", "max_streams",
            "front_cidrs", "cert_file", "key_file",
        ):
            val = ep.get(xk) if ep.get(xk) not in (None, "") else (mrec_row or {}).get(xk)
            if val not in (None, ""):
                pair_rec[xk] = val
    if p in ("esp_direct", "tcp_tun", "udp_rotate", "bpf_tun", "backhaul", "none_tun", "dagger_dcpi", "xhttp_split"):
        pair_rec["direction"] = ep.get("direction") or (mrec_row or {}).get("direction") or "direct"
    if p == "esp_direct" and pair_rec.get("direction") == "reverse":
        pair_rec["protocol_name"] = "ESP-Reverse (XFRM)"
        if str(pair_rec.get("label") or "").startswith("ESP-Direct"):
            pair_rec["label"] = str(pair_rec["label"]).replace("ESP-Direct", "ESP-Reverse", 1)
    if p in ("gre_fou", "ipip_fou", "tcp_tun", "udp_rotate", "bpf_tun", "backhaul", "none_tun", "dagger_dcpi"):
        # Pair schema always stores Iran-side spoof in local_spoof and Kharej-side spoof in remote_spoof
        ls = ep.get("remote_spoof") if is_kh_only else (ep.get("local_spoof") or (mrec_row or {}).get("local_spoof"))
        rs = ep.get("local_spoof") if is_kh_only else (ep.get("remote_spoof") or (mrec_row or {}).get("remote_spoof"))
        if ls:
            pair_rec["local_spoof"] = ls
        if rs:
            pair_rec["remote_spoof"] = rs


def pair_discovered_tunnels(
    endpoints: List[Dict[str, Any]],
    managed_records: Optional[List[Dict[str, Any]]] = None,
    nodes_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Correlates Iran and Kharej endpoints across registered nodes and merges managed metadata."""
    managed_map: Dict[tuple, Dict[str, Any]] = {}
    for mr in (managed_records or []):
        if isinstance(mr, dict):
            key = (
                str(mr.get("protocol", "")), str(mr.get("iran_node_id", "")),
                int(mr.get("tunnel_id", 0) or 0), str(mr.get("kharej_node_id", "")),
                int(mr.get("kharej_tunnel_id", mr.get("tunnel_id", 0)) or 0),
            )
            managed_map[key] = mr

    irans = [e for e in endpoints if e.get("role") == "iran"]
    kharejs = [e for e in endpoints if e.get("role") != "iran"]
    used_kharej: Set[tuple] = set()
    paired_list: List[Dict[str, Any]] = []

    def _node_ips(nid: str) -> Set[str]:
        n = (nodes_by_id or {}).get(nid, {})
        ips = set(n.get("profile", {}).get("wan_ips", []) or [])
        if n.get("host"):
            ips.add(str(n["host"]))
        return ips

    def _match_score(ir: Dict[str, Any], kh: Dict[str, Any]) -> int:
        if ir.get("protocol") != kh.get("protocol") or ir.get("node_id") == kh.get("node_id"):
            return -1
        if not ir.get("subnet_prefix") or ir.get("subnet_prefix") != kh.get("subnet_prefix"):
            return -1
        score = 50
        if ir.get("remote_real") and ir["remote_real"] in _node_ips(kh["node_id"]):
            score += 30
        if kh.get("remote_real") and kh["remote_real"] in _node_ips(ir["node_id"]):
            score += 20
        if ir.get("id") == kh.get("id"):
            score += 10
        if TUNNEL_PROTOCOLS[ir["protocol"]]["uses_port"] and ir.get("port") == kh.get("port"):
            score += 10
        return score

    for ir in irans:
        best_kh = None
        best_score = -1
        for kh in kharejs:
            kkey = (kh["node_id"], kh["protocol"], kh["id"])
            if kkey in used_kharej:
                continue
            sc = _match_score(ir, kh)
            if sc > best_score:
                best_score, best_kh = sc, kh

        if best_kh is not None:
            used_kharej.add((best_kh["node_id"], best_kh["protocol"], best_kh["id"]))
            mrec = managed_map.get((ir["protocol"], ir["node_id"], ir["id"], best_kh["node_id"], best_kh["id"]))
            both_up = ir.get("status") == "active" and best_kh.get("status") == "active" and ir.get("link_up") and best_kh.get("link_up")
            either_up = ir.get("status") == "active" or best_kh.get("status") == "active"
            pair_rec = {
                "pair_id": (mrec or {}).get("pair_id") or f"{ir['protocol']}:{ir['node_id']}:{ir['id']}->{best_kh['node_id']}:{best_kh['id']}",
                "label": (mrec or {}).get("label") or f"{TUNNEL_PROTOCOLS[ir['protocol']]['name']} #{ir['id']}",
                "protocol": ir["protocol"],
                "protocol_name": TUNNEL_PROTOCOLS[ir["protocol"]]["name"],
                "paired": True,
                "source": "managed" if mrec else "discovered",
                "status": "up" if both_up else ("degraded" if either_up else "down"),
                "mtu": ir.get("mtu"), "port": ir.get("port"), "subnet_prefix": ir.get("subnet_prefix"),
                "iran": ir, "kharej": best_kh, "created_at": (mrec or {}).get("created_at"),
            }
            _attach_protocol_pair_fields(pair_rec, ir, mrec)
            if ir["protocol"] == "xhttp_split":
                for xk in (
                    "cert_file", "key_file", "inbound_target", "download_domain", "download_tls_name",
                ):
                    if not pair_rec.get(xk) and best_kh.get(xk) not in (None, ""):
                        pair_rec[xk] = best_kh[xk]
                if best_kh.get("download_port") is not None:
                    pair_rec["download_port"] = best_kh["download_port"]
                pair_rec["upload_bytes"] = max(int(ir.get("upload_bytes") or 0), int(best_kh.get("upload_bytes") or 0))
                pair_rec["download_bytes"] = max(int(best_kh.get("download_bytes") or 0), int(ir.get("download_bytes") or 0))
                pair_rec["active_streams"] = int(ir.get("active_streams") or 0) + int(best_kh.get("active_streams") or 0)
                pair_rec["accepted_streams"] = max(int(ir.get("accepted_streams") or 0), int(best_kh.get("accepted_streams") or 0))
                pair_rec["upstream_errors"] = int(ir.get("upstream_errors") or 0) + int(best_kh.get("upstream_errors") or 0)
                pair_rec["backhaul_rotations"] = int(ir.get("backhaul_rotations") or 0)
            paired_list.append(pair_rec)
        else:
            mrec = next(
                (mr for mr in (managed_records or [])
                 if mr.get("protocol") == ir["protocol"] and mr.get("iran_node_id") == ir["node_id"] and int(mr.get("tunnel_id", 0) or 0) == ir["id"]),
                None,
            )
            pair_rec = {
                "pair_id": (mrec or {}).get("pair_id") or f"{ir['protocol']}:{ir['node_id']}:{ir['id']}",
                "label": (mrec or {}).get("label") or f"{TUNNEL_PROTOCOLS[ir['protocol']]['name']} #{ir['id']}",
                "protocol": ir["protocol"], "protocol_name": TUNNEL_PROTOCOLS[ir["protocol"]]["name"],
                "paired": False, "source": "managed" if mrec else "discovered",
                "status": "up" if (ir.get("status") == "active" and ir.get("link_up")) else "down",
                "mtu": ir.get("mtu"), "port": ir.get("port"), "subnet_prefix": ir.get("subnet_prefix"),
                "iran": ir, "kharej": None, "created_at": (mrec or {}).get("created_at"),
            }
            _attach_protocol_pair_fields(pair_rec, ir, mrec)
            if ir["protocol"] == "xhttp_split":
                for sk in ("upload_bytes", "download_bytes", "active_streams", "accepted_streams", "upstream_errors", "backhaul_rotations"):
                    pair_rec[sk] = int(ir.get(sk) or 0)
            paired_list.append(pair_rec)

    for kh in kharejs:
        if (kh["node_id"], kh["protocol"], kh["id"]) in used_kharej:
            continue
        pair_rec = {
            "pair_id": f"{kh['protocol']}:{kh['node_id']}:{kh['id']}",
            "label": f"{TUNNEL_PROTOCOLS[kh['protocol']]['name']} #{kh['id']} (Kharej)",
            "protocol": kh["protocol"], "protocol_name": TUNNEL_PROTOCOLS[kh["protocol"]]["name"],
            "paired": False, "source": "discovered",
            "status": "up" if (kh.get("status") == "active" and kh.get("link_up")) else "down",
            "mtu": kh.get("mtu"), "port": kh.get("port"), "subnet_prefix": kh.get("subnet_prefix"),
            "iran": None, "kharej": kh, "created_at": None,
        }
        _attach_protocol_pair_fields(pair_rec, kh, None)
        if kh["protocol"] == "xhttp_split":
            for sk in ("upload_bytes", "download_bytes", "active_streams", "accepted_streams", "upstream_errors", "backhaul_rotations"):
                pair_rec[sk] = int(kh.get(sk) or 0)
        paired_list.append(pair_rec)

    return paired_list


def build_managed_tunnel_pair_preview(
    mr: Dict[str, Any],
    nodes_by_id: Dict[str, Dict[str, Any]],
    *,
    status: str = "up",
) -> Optional[Dict[str, Any]]:
    """Constructs a topology pair dictionary from a managed tunnel record and node map."""
    if not isinstance(mr, dict):
        return None
    proto = str(mr.get("protocol") or "ipip_fou").strip()
    meta = TUNNEL_PROTOCOLS.get(proto)
    if not meta:
        return None
    ir_nid = str(mr.get("iran_node_id") or "")
    kh_nid = str(mr.get("kharej_node_id") or "")
    try:
        tid = max(1, int(mr.get("tunnel_id") or 1))
    except (TypeError, ValueError):
        tid = 1
    try:
        kh_tid = max(1, int(mr.get("kharej_tunnel_id") or tid))
    except (TypeError, ValueError):
        kh_tid = tid
    sub = str(mr.get("subnet_prefix") or f"{meta['subnet_base']}.{tid}")
    ifname = f"{meta['if_prefix']}{tid}"
    kh_ifname = f"{meta['if_prefix']}{kh_tid}"
    ir_node = nodes_by_id.get(ir_nid, {})
    kh_node = nodes_by_id.get(kh_nid, {})
    ir_real = str(ir_node.get("host") or "")
    kh_real = str(kh_node.get("host") or "")
    ir_ep = {
        "node_id": ir_nid, "node_label": ir_node.get("label", ir_nid),
        "id": tid, "protocol": proto, "role": "iran", "ifname": ifname,
        "subnet_prefix": sub, "local_tun": f"{sub}.1/30", "remote_tun": f"{sub}.2",
        "local_real": ir_real, "remote_real": kh_real,
        "mtu": mr.get("mtu", meta["default_mtu"]), "port": mr.get("port", meta["default_port"]),
        "status": "active", "link_up": True,
    }
    kh_ep = {
        "node_id": kh_nid, "node_label": kh_node.get("label", kh_nid),
        "id": kh_tid, "protocol": proto, "role": "kharej", "ifname": kh_ifname,
        "subnet_prefix": sub, "local_tun": f"{sub}.2/30", "remote_tun": f"{sub}.1",
        "local_real": kh_real, "remote_real": ir_real,
        "mtu": mr.get("mtu", meta["default_mtu"]), "port": mr.get("port", meta["default_port"]),
        "status": "active", "link_up": True,
    }
    pair_rec = {
        "pair_id": mr.get("pair_id") or f"{proto}:{ir_nid}:{tid}->{kh_nid}:{kh_tid}",
        "label": mr.get("label") or f"{meta['name']} #{tid}",
        "protocol": proto, "protocol_name": meta["name"],
        "paired": bool(ir_nid and kh_nid), "source": "managed", "status": status,
        "mtu": mr.get("mtu", meta["default_mtu"]), "port": mr.get("port", meta["default_port"]),
        "subnet_prefix": sub, "iran": ir_ep, "kharej": kh_ep, "created_at": mr.get("created_at"),
    }
    _attach_protocol_pair_fields(pair_rec, ir_ep, mr)
    return pair_rec


def discover_all_tunnels(
    managed_loader: Callable[[], List[Dict[str, Any]]],
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
    force_refresh: bool = False,
    refresh_node_ids: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Discovers tunnels in parallel across Primary and all (or targeted) registered nodes."""
    global _INFLIGHT_EVENT
    is_default_scope = nodes_path_override is None and ssh_dir_override is None and runner is None
    refresh_set: Set[str] = (
        {str(x).strip() for x in refresh_node_ids if str(x or "").strip()}
        if refresh_node_ids is not None else set()
    )
    wait_ev: Optional[threading.Event] = None
    own_ev: Optional[threading.Event] = None

    if is_default_scope and not force_refresh and not refresh_set:
        now = time.monotonic()
        with _DISCOVERY_CACHE_LOCK:
            cached = _DISCOVERY_CACHE.get("data")
            cache_ttl = float(_DISCOVERY_CACHE.get("ttl") or _DISCOVERY_CACHE_TTL)
            if isinstance(cached, dict) and (now - float(_DISCOVERY_CACHE.get("ts", 0.0))) < cache_ttl:
                return dict(cached)
        with _INFLIGHT_LOCK:
            if _INFLIGHT_EVENT is not None:
                wait_ev = _INFLIGHT_EVENT
            else:
                own_ev = threading.Event()
                _INFLIGHT_EVENT = own_ev

    if wait_ev is not None:
        wait_ev.wait(timeout=34.0)
        with _DISCOVERY_CACHE_LOCK:
            cached = _DISCOVERY_CACHE.get("data") or _DISCOVERY_CACHE.get("stale")
            if isinstance(cached, dict):
                return dict(cached)

    try:
        nodes = list_all_nodes(probe_primary=False, nodes_path_override=nodes_path_override, runner=runner)
        nodes_by_id = {n["id"]: n for n in nodes}
        node_results: Dict[str, Dict[str, Any]] = {}
        probed_ids: Set[str] = set()
        primary_holder: Dict[str, Any] = {}
        lock = threading.Lock()

        cached_node_snapshots: Dict[str, Dict[str, Any]] = {}
        start_gen = 0
        with _DISCOVERY_CACHE_LOCK:
            start_gen = _CACHE_GENERATION
            if is_default_scope and not force_refresh:
                now_mono = time.monotonic()
                for nid in nodes_by_id:
                    entry = _NODE_DISCOVERY_CACHE.get(nid)
                    if (
                        nid not in refresh_set
                        and isinstance(entry, dict)
                        and entry.get("ok")
                        and (now_mono - float(entry.get("ts", 0.0))) < _DISCOVERY_CACHE_TTL
                    ):
                        cached_node_snapshots[nid] = {
                            "ok": True,
                            "node_id": nid,
                            "tunnels": [dict(ep) for ep in (entry.get("tunnels") or [])],
                        }

        def _worker(n: Dict[str, Any]) -> None:
            res = discover_node_tunnels(
                n["id"], n.get("label", n["id"]),
                nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
            )
            with lock:
                node_results[n["id"]] = res

        def _probe_primary_worker() -> None:
            rec = get_primary_node_record(probe_live=True, runner=runner, force_refresh=force_refresh)
            with lock:
                primary_holder["rec"] = rec

        threads: List[threading.Thread] = []
        for n in nodes:
            nid = n["id"]
            if nid in cached_node_snapshots:
                node_results[nid] = cached_node_snapshots[nid]
            else:
                probed_ids.add(nid)
                threads.append(threading.Thread(target=_worker, args=(n,), daemon=True))

        primary_node = nodes_by_id.get(PRIMARY_NODE_ID)
        if primary_node is not None and not primary_node.get("profile") and (
            PRIMARY_NODE_ID in probed_ids or PRIMARY_NODE_ID in refresh_set
        ):
            threads.append(threading.Thread(target=_probe_primary_worker, daemon=True))

        for th in threads:
            th.start()
        # Share a bounded parallel wait budget (covers 5s direct + 25s proxy fallback without N-sequential stalls)
        deadline = time.monotonic() + 32.0
        for th in threads:
            th.join(timeout=max(0.0, deadline - time.monotonic()))

        with lock:
            if "rec" in primary_holder:
                for idx, n in enumerate(nodes):
                    if n.get("id") == PRIMARY_NODE_ID:
                        nodes[idx] = primary_holder["rec"]
                        nodes_by_id[PRIMARY_NODE_ID] = primary_holder["rec"]
                        break
            results_snapshot = dict(node_results)

        all_endpoints: List[Dict[str, Any]] = []
        node_errors: Dict[str, str] = {}
        now_finish = time.monotonic()
        for n in nodes:
            nid = n["id"]
            res = results_snapshot.get(nid)
            if res is None:
                node_errors[nid] = "Tunnel discovery timed out after 32s"
            elif res.get("ok"):
                all_endpoints.extend(res.get("tunnels", []))
            else:
                node_errors[nid] = res.get("error", "Discovery failed")

        paired = pair_discovered_tunnels(all_endpoints, managed_loader(), nodes_by_id)
        result = {"ok": True, "nodes": nodes, "tunnels": paired, "raw_endpoints": all_endpoints, "node_errors": node_errors}
        if is_default_scope:
            with _DISCOVERY_CACHE_LOCK:
                # Skip cache write if a concurrent mutation/invalidation happened while SSH discovery was in flight.
                if _CACHE_GENERATION == start_gen:
                    for stale_nid in list(_NODE_DISCOVERY_CACHE.keys()):
                        if stale_nid not in nodes_by_id:
                            _NODE_DISCOVERY_CACHE.pop(stale_nid, None)
                    for nid in probed_ids:
                        res = results_snapshot.get(nid)
                        if isinstance(res, dict) and res.get("ok"):
                            _NODE_DISCOVERY_CACHE[nid] = {
                                "ts": now_finish,
                                "ok": True,
                                "tunnels": [dict(ep) for ep in (res.get("tunnels") or [])],
                            }
                        else:
                            _NODE_DISCOVERY_CACHE.pop(nid, None)
                    _DISCOVERY_CACHE["stale"] = dict(result)
                    # Cache healthy fleets for 45s and partial-error fleets (at least 1 node OK) for 15s;
                    # never cache total discovery failures so full outages retry immediately.
                    if not node_errors:
                        _DISCOVERY_CACHE["ts"] = now_finish
                        _DISCOVERY_CACHE["ttl"] = _DISCOVERY_CACHE_TTL
                        _DISCOVERY_CACHE["data"] = dict(result)
                    elif len(nodes) > 0 and len(node_errors) < len(nodes):
                        _DISCOVERY_CACHE["ts"] = now_finish
                        _DISCOVERY_CACHE["ttl"] = _NODE_ERROR_CACHE_TTL
                        _DISCOVERY_CACHE["data"] = dict(result)
        return result
    finally:
        if own_ev is not None:
            with _INFLIGHT_LOCK:
                if _INFLIGHT_EVENT is own_ev:
                    _INFLIGHT_EVENT = None
            own_ev.set()


def discover_tunnels_fast(
    managed_loader: Callable[[], List[Dict[str, Any]]],
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Dict[str, Any]:
    """Returns fresh cache, stale snapshot, or instant local-only bootstrap while refreshing in background."""
    is_default_scope = nodes_path_override is None and ssh_dir_override is None and runner is None
    if is_default_scope:
        now = time.monotonic()
        with _DISCOVERY_CACHE_LOCK:
            cached = _DISCOVERY_CACHE.get("data")
            cache_ttl = float(_DISCOVERY_CACHE.get("ttl") or _DISCOVERY_CACHE_TTL)
            if isinstance(cached, dict) and (now - float(_DISCOVERY_CACHE.get("ts", 0.0))) < cache_ttl:
                out = dict(cached)
                out["syncing"] = False
                return out
            stale = _DISCOVERY_CACHE.get("stale")

        def _bg_sync() -> None:
            try:
                discover_all_tunnels(managed_loader)
            except Exception:
                pass

        with _INFLIGHT_LOCK:
            already_running = _INFLIGHT_EVENT is not None
        if not already_running:
            threading.Thread(target=_bg_sync, daemon=True).start()

        if isinstance(stale, dict):
            out = dict(stale)
            try:
                latest_nodes = list_all_nodes(probe_primary=False, nodes_path_override=nodes_path_override, runner=runner)
                prev_primary = next((n for n in (out.get("nodes") or []) if isinstance(n, dict) and n.get("id") == PRIMARY_NODE_ID), None)
                if prev_primary and prev_primary.get("profile"):
                    for idx, n in enumerate(latest_nodes):
                        if n.get("id") == PRIMARY_NODE_ID and not n.get("profile"):
                            latest_nodes[idx] = {**n, "profile": prev_primary["profile"]}
                            break
                out["nodes"] = latest_nodes
            except Exception:
                pass
            out["syncing"] = True
            out["stale"] = True
            return out

    nodes = list_all_nodes(probe_primary=False, nodes_path_override=nodes_path_override, runner=runner)
    nodes_by_id = {n["id"]: n for n in nodes}
    pairs: List[Dict[str, Any]] = []
    for mr in (managed_loader() or []):
        pair_rec = build_managed_tunnel_pair_preview(mr, nodes_by_id)
        if pair_rec is not None:
            pairs.append(pair_rec)
    return {
        "ok": True,
        "nodes": nodes,
        "tunnels": pairs,
        "raw_endpoints": [],
        "node_errors": {},
        "syncing": True,
        "fast_bootstrap": True,
    }


def _find_next_free_tunnel_id(protocol: str, endpoints: List[Dict[str, Any]], iran_id: str, kharej_id: str) -> int:
    used_ids: Set[int] = set()
    used_subnets: Set[str] = set()
    base = TUNNEL_PROTOCOLS[protocol]["subnet_base"]
    for ep in endpoints:
        if ep.get("node_id") in (iran_id, kharej_id):
            if ep.get("protocol") == protocol:
                used_ids.add(int(ep.get("id", 0) or 0))
            if ep.get("subnet_prefix"):
                used_subnets.add(str(ep["subnet_prefix"]))
    for tid in range(1, 250):
        if tid not in used_ids and f"{base}.{tid}" not in used_subnets:
            return tid
    return 1


def _find_next_free_port(protocol: str, endpoints: List[Dict[str, Any]], iran_id: str, kharej_id: str) -> int:
    used_ports: Set[int] = set()
    for ep in endpoints:
        if ep.get("node_id") in (iran_id, kharej_id):
            base_p = int(ep.get("port", 0) or 0)
            if base_p > 0:
                span = max(1, min(32, int(ep.get("port_span", 1) or 1)))
                used_ports.update(range(base_p, min(65536, base_p + span)))
    if protocol == "tcp_tun":
        candidates = [8443, 8453, 8463, 8473, 4433, 2096, 2087, 9443]
        for c in candidates:
            if all((c + off) not in used_ports for off in range(8)):
                return c
        return 14000 + ((len(used_ports) * 10) % 1000)
    elif protocol == "udp_rotate":
        candidates = [8450, 8451, 8452, 3478, 2096, 4500]
    elif protocol == "bpf_tun":
        candidates = [8443, 4433, 2096, 2087, 9443, 8450]
    elif protocol == "backhaul":
        candidates = [8443, 8444, 2096, 2087, 443, 9443]
    elif protocol == "none_tun":
        candidates = [443, 8443, 2096, 2087, 9443, 4433]
    elif protocol == "xhttp_split":
        candidates = [9443, 9444, 9445, 8443, 2096, 2087]
    else:
        candidates = [1194, 3478, 8443, 2083, 2096, 4500]
    return next((c for c in candidates if c not in used_ports), 14000 + (len(used_ports) % 1000))


def _pick_node_public_ipv4(node: Dict[str, Any], profile: Dict[str, Any]) -> str:
    """Prefers the node's configured non-loopback IPv4 `host` over secondary-sorted `wan_ips[0]`."""
    host = str(node.get("host", "") or "").strip()
    if _is_valid_ipv4(host):
        addr = ipaddress.IPv4Address(host)
        if not addr.is_loopback and not addr.is_unspecified:
            return host
    for candidate in (profile.get("wan_ips") or []):
        c = str(candidate or "").strip()
        if _is_valid_ipv4(c):
            return c
    return host


def recommend_tunnel_params(
    protocol: str,
    iran_node: Dict[str, Any],
    kharej_node: Dict[str, Any],
    existing_endpoints: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Computes bottleneck-scaled, conflict-free tunnel parameters from both nodes' hardware profiles."""
    if protocol not in TUNNEL_PROTOCOLS:
        raise ValueError(f"Unsupported protocol '{protocol}'")

    meta = TUNNEL_PROTOCOLS[protocol]
    prof_ir = iran_node.get("profile") or {}
    prof_kh = kharej_node.get("profile") or {}

    min_ram = min(int(prof_ir.get("ram_mb", 1024) or 1024), int(prof_kh.get("ram_mb", 1024) or 1024))
    min_cores = min(int(prof_ir.get("cpu_cores", 1) or 1), int(prof_kh.get("cpu_cores", 1) or 1))
    min_wan_mtu = min(int(prof_ir.get("wan_mtu", 1500) or 1500), int(prof_kh.get("wan_mtu", 1500) or 1500))

    safe_mtu = meta["default_mtu"]
    if min_wan_mtu < 1500:
        safe_mtu = max(meta["min_mtu"], min(meta["default_mtu"], min_wan_mtu - meta["overhead"] - 12))

    endpoints = existing_endpoints or []
    tid = _find_next_free_tunnel_id(protocol, endpoints, iran_node["id"], kharej_node["id"])
    port = (
        meta["default_port"]
        if not meta.get("uses_port", True)
        else _find_next_free_port(protocol, endpoints, iran_node["id"], kharej_node["id"])
    )

    warnings: List[str] = []
    blocking_errors: List[str] = []
    if iran_node["id"] == kharej_node["id"]:
        blocking_errors.append("Source (Iran) and Destination (Kharej) nodes must be different servers.")

    for role_name, prof in (("Iran", prof_ir), ("Kharej", prof_kh)):
        cap = (prof.get("capabilities") or {}).get(protocol)
        if cap == "unsupported":
            if protocol == "esp_direct" and prof.get("ipv6_disabled_boot"):
                blocking_errors.append(f"{role_name} node has 'ipv6.disable=1' at boot; xfrm_interface requires IPv6 enabled in kernel.")
            elif (prof.get("virt") or "").lower() == "openvz" and protocol not in ("tcp_tun", "udp_rotate", "backhaul", "xhttp_split"):
                blocking_errors.append(f"{role_name} node uses OpenVZ virtualization which blocks kernel {meta['name']}. Use TCP-TUN instead.")
            else:
                warnings.append(f"{role_name} node did not confirm kernel module readiness for {meta['name']}; setup will attempt modprobe.")
        elif cap == "needs_packages":
            warnings.append(f"{role_name} node will automatically install required packages during deployment.")

    if min_ram < 1000:
        warnings.append(f"Low-RAM server detected ({min_ram} MB); tuned buffers and stream concurrency conservatively to avoid OOM.")
    if min_wan_mtu < 1500:
        warnings.append(f"WAN MTU is {min_wan_mtu} bytes; tunnel MTU adjusted to {safe_mtu} to prevent packet fragmentation.")

    iran_ip = _pick_node_public_ipv4(iran_node, prof_ir)
    kharej_ip = _pick_node_public_ipv4(kharej_node, prof_kh)

    rec: Dict[str, Any] = {
        "protocol": protocol,
        "tunnel_id": tid,
        "subnet_prefix": f"{meta['subnet_base']}.{tid}",
        "mtu": safe_mtu,
        "port": port,
        "iran_public_ip": iran_ip,
        "kharej_public_ip": kharej_ip,
        "iran_wan_iface": prof_ir.get("wan_iface", ""),
        "kharej_wan_iface": prof_kh.get("wan_iface", ""),
        "bottleneck": {"min_ram_mb": min_ram, "min_cpu_cores": min_cores, "min_wan_mtu": min_wan_mtu},
        "warnings": warnings,
        "blocking_errors": blocking_errors,
    }
    if protocol == "gre_fou":
        rec["gre_key"] = tid
    elif protocol == "esp_direct":
        rec["mode"] = "xforwarder"
        rec["encap"] = "no"
        rec["local_port"] = 4502
        rec["remote_port"] = (45100 + tid) if (45100 + tid) <= 65535 else 45200
        rec["psk"] = secrets.token_hex(32)
        mismatched_esp: List[str] = []
        for ep in endpoints:
            if ep.get("protocol") != "esp_direct" or ep.get("node_id") not in (iran_node["id"], kharej_node["id"]):
                continue
            raw_ep_port = ep.get("port")
            if isinstance(raw_ep_port, bool):
                continue
            try:
                ep_port = int(raw_ep_port) if raw_ep_port not in (None, "") else 4501
            except (TypeError, ValueError):
                continue
            if 1 <= ep_port <= 65535 and ep_port != port:
                mismatched_esp.append(f"{ep.get('ifname') or ('esp' + str(ep.get('id', '?')))} (port {ep_port})")
        if mismatched_esp:
            warnings.append(
                f"Existing ESP-Direct tunnel(s) {', '.join(mismatched_esp)} use a different IKEv2 port than {port}; strongSwan shares one global port per server. Run Rebuild on existing tunnel(s) after creation to align all ESP tunnels to {port}."
            )
    elif protocol == "tcp_tun":
        if min_ram < 1000 or min_cores <= 1:
            rec["streams"], rec["race"], rec["race_small"] = 4, 1, 2
        else:
            rec["streams"], rec["race"], rec["race_small"] = 8, 1, 2
        rec["port_span"] = 8
        rec["stream_ttl"] = 60
        rec["obfs"] = "xor"
        rec["ecmp_guard"] = 1
        rec["direction"] = "reverse"
        rec["half_spoof"] = True
        rec["local_spoof"] = iran_ip
        rec["remote_spoof"] = f"194.225.152.{tid}"
        rec["psk"] = f"xfwd-{secrets.token_hex(8)}"
    elif protocol == "udp_rotate":
        rec["rotate_bytes"] = 16384
        rec["rotate_pkts"] = 20
        rec["rotate_ms"] = 1500
        rec["race_small"] = 2
        rec["obfs"] = "xor"
        rec["psk"] = f"xfwd-{secrets.token_hex(8)}"
    elif protocol == "bpf_tun":
        rec["carrier"] = "esp-slim"
        rec["port"] = 0
        rec["sni"] = "dl.google.com"
        rec["direction"] = "direct"
        rec["psk"] = f"xfwd-{secrets.token_hex(8)}"
    elif protocol == "backhaul":
        rec["encapsulation"] = "ipx"
        rec["ipx_profile"] = "udp"
        rec["psk"] = f"xfwd-{secrets.token_hex(8)}"
    elif protocol == "none_tun":
        rec["ipx_profile"] = "tcp"
        rec["port"] = port
        rec["health_port"] = 53
        rec["encrypt"] = False
        rec["direction"] = "direct"
        rec["psk"] = ""
    elif protocol == "dagger_dcpi":
        rec["ipx_mode"] = "icmp"
        rec["dcpi_mode"] = True
        rec["direction"] = "direct"
        rec["port"] = 0
        rec["mtu"] = min(safe_mtu, 1280)
        rec["psk"] = f"xfwd-{secrets.token_hex(12)}"
    elif protocol == "xhttp_split":
        rec["public_port"] = 443
        rec["download_port"] = 8445
        rec["upload_domain"] = ""
        rec["download_domain"] = ""
        rec["download_tls_name"] = ""
        rec["route_path"] = "/xhttp"
        rec["inbound_target"] = "127.0.0.1:19101"
        rec["max_age"] = 60
        rec["prewarm"] = True
        rec["max_streams"] = 0
        rec["front_cidrs"] = ""
        rec["cert_file"] = ""
        rec["key_file"] = ""
    return rec
