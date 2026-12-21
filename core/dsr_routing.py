#!/usr/bin/env python3
"""
XForwarder - DSR Return Routing & Detour Manager
Manages temporary/RAM-only `proto 53` IPv4 detour routes across registered SSH nodes
with strict Zero-Loop preflight verification, live IP/CIDR hop & socket diagnostics,
broken prefix scanning, and atomic snapshot save/re-apply.

Native Python 3 Standard Library only. Never touches `table ip xfwd_orchestrator`,
non-`proto 53` routes, HAProxy/Nginx configs, production tunnels, or disk/systemd files.
"""

import concurrent.futures
import ipaddress
import json
import os
import re
import shlex
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from core.ssh_nodes import (
        PRIMARY_NODE_ID,
        _atomic_write_json,
        _get_storage_dir,
        list_all_nodes,
        run_node_command,
    )
except ImportError:
    from ssh_nodes import (
        PRIMARY_NODE_ID,
        _atomic_write_json,
        _get_storage_dir,
        list_all_nodes,
        run_node_command,
    )

DETOUR_PROTO = 53
_IFACE_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,15}$")
_NODE_ID_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,64}$")
_FLEET_CACHE_TTL = 30.0
_FLEET_CACHE_LOCK = threading.Lock()
_MUTATION_LOCK = threading.Lock()
_FLEET_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_SNAPSHOT_FILENAME = "dsr_detours_snapshot.json"
_MAX_WORKERS = 8
_BLOCKED_CIDRS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
)

_REMOTE_FLEET_PROBE = r"""
echo '===ROUTES==='
ip -4 route show proto 53 2>/dev/null || true
echo '===LINKS==='
ip -br link show 2>/dev/null | grep -E '^detour' || true
echo '===LINKD==='
ip -4 -d link show 2>/dev/null | awk '/^[0-9]+: /{hdr=""} /^[0-9]+: detour/{hdr=$0; print "HDR " hdr} /remote /{if(hdr) print "DET " $0}' || true
echo '===STATS==='
for p in /sys/class/net/detour*; do
  [ -e "$p" ] || continue
  d=${p##*/}
  rx_b=$(cat "$p/statistics/rx_bytes" 2>/dev/null || echo 0)
  tx_b=$(cat "$p/statistics/tx_bytes" 2>/dev/null || echo 0)
  rx_d=$(cat "$p/statistics/rx_dropped" 2>/dev/null || echo 0)
  tx_d=$(cat "$p/statistics/tx_dropped" 2>/dev/null || echo 0)
  echo "STAT $d rx_b=$rx_b tx_b=$tx_b rx_d=$rx_d tx_d=$tx_d"
done
echo '===NFT==='
nft list chain ip xfwd_mci_detour postrouting 2>/dev/null || true
"""

_REMOTE_TEST_SCRIPT_TMPL = r"""
python3 - <<'PY'
import concurrent.futures, json, re, subprocess
probe_ip = "__PROBE_IP__"
slash16 = "__SLASH16__"
pfx = ".".join(probe_ip.split(".")[:2]) + "."

def run_cmd(args, timeout=6):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""

rget = run_cmd(["ip", "-4", "route", "get", probe_ip]).strip().splitlines()
rget_line = rget[0] if rget else ""

def probe_ttl(ttl):
    try:
        p = subprocess.run(
            ["ping", "-n", "-c", "1", "-W", "1", "-t", str(ttl), probe_ip],
            capture_output=True, text=True, timeout=3,
        )
        out = (p.stdout or "") + "\n" + (p.stderr or "")
    except Exception:
        return ttl, "*"
    m = re.search(r"From\s+([\d.]+)", out, re.IGNORECASE)
    if m:
        return ttl, m.group(1)
    m2 = re.search(r"bytes from\s+([\d.]+):", out)
    if m2:
        return ttl, m2.group(1)
    return ttl, "*"

with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
    futs = [ex.submit(probe_ttl, t) for t in range(2, 10)]
    hops = [h for _, h in sorted(f.result() for f in futs)]

est_out = run_cmd(["ss", "-tinH", "state", "established"], timeout=8)
lines = est_out.splitlines()
est = 0; bsent = 0; bret = 0; bo2 = 0; rtts = []
i = 0
while i < len(lines):
    line = lines[i]
    info = lines[i + 1] if i + 1 < len(lines) and (lines[i + 1].startswith("\t") or lines[i + 1].startswith(" ")) else ""
    i += 2 if info else 1
    parts = line.split()
    if len(parts) < 4:
        continue
    peer = parts[3].rsplit(":", 1)[0].strip("[]")
    if not peer.startswith(pfx):
        continue
    est += 1
    m = re.search(r"bytes_sent:(\d+)", info)
    if m: bsent += int(m.group(1))
    m = re.search(r"bytes_retrans:(\d+)", info)
    if m: bret += int(m.group(1))
    m = re.search(r"backoff:(\d+)", info)
    if m and int(m.group(1)) >= 2: bo2 += 1
    m = re.search(r"rtt:([\d.]+)/", info)
    if m: rtts.append(float(m.group(1)))

syn_out = run_cmd(["ss", "-tnH", "state", "syn-recv"], timeout=6)
synr = 0
for line in syn_out.splitlines():
    parts = line.split()
    if len(parts) >= 4 and parts[3].rsplit(":", 1)[0].strip("[]").startswith(pfx):
        synr += 1

ret_pct = (bret / bsent * 100.0) if bsent > 0 else 0.0
rtt_med = sorted(rtts)[len(rtts) // 2] if rtts else 0.0
print("JSON:" + json.dumps({
    "route_get": rget_line,
    "hops": hops,
    "slash16": slash16,
    "est": est,
    "syn_recv": synr,
    "bytes_sent": bsent,
    "bytes_retrans": bret,
    "retrans_pct": round(ret_pct, 2),
    "backoff_ge2": bo2,
    "rtt_med_ms": round(rtt_med, 1),
}))
PY
"""

_REMOTE_SCAN_SCRIPT = r"""
python3 - <<'PY'
import ipaddress, json, re, subprocess
from collections import defaultdict

_PRIVATE_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("0.0.0.0/8"),
)

def parse_public_ipv4(raw_peer):
    try:
        addr = ipaddress.IPv4Address(raw_peer)
    except ValueError:
        return None
    if any(addr in n for n in _PRIVATE_NETS):
        return None
    return str(addr)

def run_cmd(args, timeout=10):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""

est_out = run_cmd(["ss", "-tinH", "state", "established"])
syn_out = run_cmd(["ss", "-tnH", "state", "syn-recv"])
by16 = defaultdict(lambda: {"est": 0, "syn": 0, "bs": 0, "br": 0, "bo2": 0, "sample_ip": "", "rtts": []})

lines = est_out.splitlines()
i = 0
while i < len(lines):
    line = lines[i]
    info = lines[i + 1] if i + 1 < len(lines) and (lines[i + 1].startswith("\t") or lines[i + 1].startswith(" ")) else ""
    i += 2 if info else 1
    parts = line.split()
    if len(parts) < 4:
        continue
    peer = parse_public_ipv4(parts[3].rsplit(":", 1)[0].strip("[]"))
    if not peer:
        continue
    octs = peer.split(".")
    pfx = f"{octs[0]}.{octs[1]}.0.0/16"
    st = by16[pfx]
    st["est"] += 1
    if not st["sample_ip"]:
        st["sample_ip"] = peer
    m = re.search(r"bytes_sent:(\d+)", info)
    if m: st["bs"] += int(m.group(1))
    m = re.search(r"bytes_retrans:(\d+)", info)
    if m: st["br"] += int(m.group(1))
    m = re.search(r"backoff:(\d+)", info)
    if m and int(m.group(1)) >= 2: st["bo2"] += 1
    m = re.search(r"rtt:([\d.]+)/", info)
    if m and len(st["rtts"]) < 40: st["rtts"].append(float(m.group(1)))

for line in syn_out.splitlines():
    parts = line.split()
    if len(parts) < 4:
        continue
    peer = parse_public_ipv4(parts[3].rsplit(":", 1)[0].strip("[]"))
    if not peer:
        continue
    octs = peer.split(".")
    pfx = f"{octs[0]}.{octs[1]}.0.0/16"
    st = by16[pfx]
    st["syn"] += 1
    if not st["sample_ip"]:
        st["sample_ip"] = peer

out = {}
for pfx, st in by16.items():
    ret_pct = (st["br"] / st["bs"] * 100.0) if st["bs"] > 0 else 0.0
    rtt_med = sorted(st["rtts"])[len(st["rtts"]) // 2] if st["rtts"] else 0.0
    out[pfx] = {
        "est": st["est"],
        "syn_recv": st["syn"],
        "bytes_sent": st["bs"],
        "bytes_retrans": st["br"],
        "retrans_pct": round(ret_pct, 2),
        "backoff_ge2": st["bo2"],
        "rtt_med_ms": round(rtt_med, 1),
        "sample_ip": st["sample_ip"],
    }
print("JSON:" + json.dumps(out))
PY
"""

_REMOTE_HOP_CHECK_TMPL = r"""
python3 - <<'PY'
import concurrent.futures, ipaddress, json, re, subprocess
raw_targets = __TARGETS_JSON__
targets = []
for raw_ip in raw_targets:
    try:
        targets.append(str(ipaddress.IPv4Address(raw_ip)))
    except ValueError:
        continue

def check_one(ip):
    def probe(ttl):
        try:
            p = subprocess.run(["ping", "-n", "-c", "1", "-W", "1", "-t", str(ttl), ip], capture_output=True, text=True, timeout=3)
            txt = (p.stdout or "") + "\n" + (p.stderr or "")
        except Exception:
            return ttl, "*"
        m = re.search(r"From\s+([\d.]+)", txt, re.IGNORECASE)
        if m: return ttl, m.group(1)
        m2 = re.search(r"bytes from\s+([\d.]+):", txt)
        if m2: return ttl, m2.group(1)
        return ttl, "*"
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        hops = [h for _, h in sorted(ex.map(probe, range(2, 8)))]
    return ip, hops

res = {}
with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
    for ip, hops in ex.map(check_one, targets):
        res[ip] = hops
print("JSON:" + json.dumps(res))
PY
"""


def get_snapshot_path(path_override: Optional[str] = None) -> str:
    """Returns path to persisted DSR detour snapshot JSON."""
    return path_override or os.path.join(_get_storage_dir(), _SNAPSHOT_FILENAME)


def invalidate_dsr_fleet_cache() -> None:
    """Clears cached DSR fleet discovery results."""
    with _FLEET_CACHE_LOCK:
        _FLEET_CACHE["ts"] = 0.0
        _FLEET_CACHE["data"] = None


def validate_dsr_cidr(raw: str) -> Tuple[bool, str, str]:
    """Validates an IPv4 IP or CIDR prefix, blocking wildcards/reserved ranges (< /8)."""
    text = str(raw or "").strip()
    if not text:
        return False, "IP address or CIDR prefix is required", ""
    try:
        net = ipaddress.ip_network(text, strict=False)
    except ValueError:
        return False, f"Invalid IPv4 IP or CIDR prefix: {text}", ""
    if not isinstance(net, ipaddress.IPv4Network):
        return False, "Only IPv4 addresses and prefixes are supported", ""
    if net.prefixlen < 8:
        return False, "Prefix length must be /8 or narrower to prevent blackholing", ""
    if net.is_loopback or net.is_multicast or net.is_link_local or net.is_unspecified:
        return False, f"Reserved or non-routable IPv4 range is not allowed: {net}", ""
    if any(net.overlaps(blk) for blk in _BLOCKED_CIDRS):
        return False, f"Internal/private/CGNAT IPv4 range is not allowed: {net}", ""
    return True, "", str(net)


def validate_detour_iface(dev: str) -> bool:
    """Validates interface name format to prevent command injection."""
    text = str(dev or "").strip()
    return bool(_IFACE_RE.fullmatch(text)) and text.startswith("detour")


def _derive_probe_target(canonical_cidr: str) -> Tuple[str, str]:
    """Returns (probe_ip, slash16_cidr) from a validated canonical IPv4 CIDR."""
    net = ipaddress.ip_network(canonical_cidr, strict=False)
    if net.prefixlen == 32:
        probe_ip = str(net.network_address)
    else:
        probe_ip = str(net.network_address + 1)
    octs = probe_ip.split(".")
    slash16 = f"{octs[0]}.{octs[1]}.0.0/16"
    return probe_ip, slash16


def classify_transit_hops(hops: List[str]) -> Dict[str, Any]:
    """Classifies transit router IPs into human-readable carrier labels."""
    clean_hops = [str(h or "*").strip() for h in (hops or [])]
    labels: List[str] = []
    is_decix_delta = False
    for h in clean_hops:
        if h.startswith("80.81.") or h.startswith("85.132.90."):
            is_decix_delta = True
            lbl = "DE-CIX / Delta Telecom"
        elif h.startswith("213.144.") or h.startswith("89.221."):
            lbl = "Sparkle (TI)"
        elif h.startswith("87.245."):
            lbl = "RETN"
        elif h.startswith("154.54.") or h.startswith("130.117.") or h.startswith("149.6."):
            lbl = "Cogent"
        elif h.startswith("4.68.") or h.startswith("4.69."):
            lbl = "Lumen / Level3"
        elif h.startswith("185.1.32.") or h.startswith("81.27."):
            lbl = "Frankfurt Alt Transit"
        else:
            continue
        if lbl not in labels:
            labels.append(lbl)
    primary_label = "DE-CIX / Delta Telecom" if is_decix_delta else (labels[0] if labels else "Unknown / Direct")
    return {
        "hops": clean_hops,
        "labels": labels,
        "primary_carrier": primary_label,
        "is_decix_delta": is_decix_delta,
    }


def _parse_fleet_probe(stdout: str) -> Dict[str, Any]:
    """Parses sectioned stdout returned by `_REMOTE_FLEET_PROBE`."""
    sections = {"ROUTES": "", "LINKS": "", "LINKD": "", "STATS": "", "NFT": ""}
    current = None
    for line in (stdout or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("===") and stripped.endswith("==="):
            key = stripped.strip("=").strip()
            current = key if key in sections else None
            continue
        if current:
            sections[current] += line + "\n"

    routes: List[Dict[str, str]] = []
    for line in sections["ROUTES"].splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        try:
            net = ipaddress.ip_network(parts[0], strict=False)
        except ValueError:
            continue
        if not isinstance(net, ipaddress.IPv4Network):
            continue
        dev = ""
        if "dev" in parts:
            idx = parts.index("dev")
            if idx + 1 < len(parts):
                dev = parts[idx + 1]
        if dev and _IFACE_RE.fullmatch(dev):
            routes.append({"cidr": str(net), "dev": dev})

    ifaces_map: Dict[str, Dict[str, Any]] = {}
    for line in sections["LINKS"].splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        name = parts[0].split("@", 1)[0]
        if not name.startswith("detour"):
            continue
        state = parts[1] if len(parts) > 1 else "UNKNOWN"
        ifaces_map[name] = {
            "name": name,
            "state": state,
            "mtu": 0,
            "local_ip": "",
            "remote_ip": "",
            "rx_bytes": 0,
            "tx_bytes": 0,
            "rx_dropped": 0,
            "tx_dropped": 0,
            "route_count": 0,
        }

    cur_iface = ""
    for line in sections["LINKD"].splitlines():
        s = line.strip()
        if s.startswith("HDR "):
            m_name = re.search(r"^\S+\s+\d+:\s+([^:@\s]+)", s)
            m_mtu = re.search(r"\bmtu\s+(\d+)", s)
            cur_iface = m_name.group(1) if m_name else ""
            if cur_iface and cur_iface.startswith("detour"):
                if cur_iface not in ifaces_map:
                    ifaces_map[cur_iface] = {
                        "name": cur_iface,
                        "state": "UNKNOWN",
                        "mtu": 0,
                        "local_ip": "",
                        "remote_ip": "",
                        "rx_bytes": 0,
                        "tx_bytes": 0,
                        "rx_dropped": 0,
                        "tx_dropped": 0,
                        "route_count": 0,
                    }
                if m_mtu:
                    ifaces_map[cur_iface]["mtu"] = int(m_mtu.group(1))
        elif s.startswith("DET ") and cur_iface in ifaces_map:
            m_rem = re.search(r"\bremote\s+(\d+\.\d+\.\d+\.\d+)", s)
            m_loc = re.search(r"\blocal\s+(\d+\.\d+\.\d+\.\d+)", s)
            if m_rem:
                ifaces_map[cur_iface]["remote_ip"] = m_rem.group(1)
            if m_loc:
                ifaces_map[cur_iface]["local_ip"] = m_loc.group(1)

    for line in sections["STATS"].splitlines():
        parts = line.strip().split()
        if len(parts) < 2 or parts[0] != "STAT":
            continue
        dev = parts[1]
        if dev not in ifaces_map:
            continue
        for tok in parts[2:]:
            if "=" not in tok:
                continue
            k, v = tok.split("=", 1)
            try:
                val = int(v)
            except ValueError:
                val = 0
            if k == "rx_b":
                ifaces_map[dev]["rx_bytes"] = val
            elif k == "tx_b":
                ifaces_map[dev]["tx_bytes"] = val
            elif k == "rx_d":
                ifaces_map[dev]["rx_dropped"] = val
            elif k == "tx_d":
                ifaces_map[dev]["tx_dropped"] = val

    for rt in routes:
        dev = rt["dev"]
        if dev in ifaces_map:
            ifaces_map[dev]["route_count"] += 1

    nft_txt = sections["NFT"]
    nft_active = "chain postrouting" in nft_txt
    nft_ifaces: List[str] = []
    for m_oif in re.finditer(r'oifname\s+\{([^}]+)\}', nft_txt):
        for name in re.findall(r'"([^"]+)"', m_oif.group(1)):
            if name not in nft_ifaces:
                nft_ifaces.append(name)
    for m_single in re.finditer(r'oifname\s+"([^"]+)"', nft_txt):
        if m_single.group(1) not in nft_ifaces:
            nft_ifaces.append(m_single.group(1))
    nft_packets = sum(int(x) for x in re.findall(r"\bpackets\s+(\d+)", nft_txt))
    nft_bytes = sum(int(x) for x in re.findall(r"\bbytes\s+(\d+)", nft_txt))

    detour_ifaces = [ifaces_map[k] for k in sorted(ifaces_map)]
    return {
        "detour_ifaces": detour_ifaces,
        "routes": routes,
        "nft_active": nft_active,
        "nft_ifaces": sorted(nft_ifaces),
        "nft_packets": nft_packets,
        "nft_bytes": nft_bytes,
        "is_ready": len(detour_ifaces) > 0,
    }


def _extract_route_dev_from_rget(route_get: str) -> str:
    parts = (route_get or "").split()
    if "dev" in parts:
        idx = parts.index("dev")
        if idx + 1 < len(parts):
            return parts[idx + 1]
    return ""


def _build_node_ip_index(nodes_data: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Maps every known public IP of each node back to its node record."""
    idx: Dict[str, Dict[str, Any]] = {}
    for nd in nodes_data:
        host = str(nd.get("host") or "").strip()
        if host:
            idx[host] = nd
        profile = nd.get("profile") or {}
        for wip in (profile.get("wan_ips") or []):
            w = str(wip).strip()
            if w:
                idx[w] = nd
    return idx


def _link_peer_interfaces(nodes_data: List[Dict[str, Any]]) -> None:
    """Annotates each node's detour interface with matched peer_node_id and peer_label."""
    ip_index = _build_node_ip_index(nodes_data)
    for nd in nodes_data:
        for iface in nd.get("detour_ifaces", []):
            rem = str(iface.get("remote_ip") or "").strip()
            peer = ip_index.get(rem)
            if peer and peer["id"] != nd["id"]:
                iface["peer_node_id"] = peer["id"]
                iface["peer_label"] = peer.get("label") or peer["id"]
            else:
                iface["peer_node_id"] = ""
                iface["peer_label"] = rem or ""


def _get_reverse_peer_ifaces(nd_peer: Dict[str, Any], local_node_id: str, fallback_dev: str) -> List[str]:
    """Finds peer detour interface(s) pointing back to local_node_id (supports asymmetric link names)."""
    matched = [
        i["name"] for i in nd_peer.get("detour_ifaces", [])
        if i.get("peer_node_id") == local_node_id
    ]
    if matched:
        return matched
    return [fallback_dev] if any(i["name"] == fallback_dev for i in nd_peer.get("detour_ifaces", [])) else []


def detect_detour_loops(nodes_data: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Detects overlapping `proto 53` routes on mutual node pairs sharing a detour link."""
    by_id = {nd["id"]: nd for nd in nodes_data}
    seen_pairs = set()
    loops: List[Dict[str, str]] = []
    for nd_a in nodes_data:
        id_a = nd_a["id"]
        for iface_a in nd_a.get("detour_ifaces", []):
            dev_a = iface_a["name"]
            id_b = iface_a.get("peer_node_id") or ""
            if not id_b or id_b not in by_id or id_b == id_a:
                continue
            nd_b = by_id[id_b]
            b_devs = _get_reverse_peer_ifaces(nd_b, id_a, dev_a)
            if not b_devs:
                continue
            for dev_b in b_devs:
                pair_key = tuple(sorted(((id_a, dev_a), (id_b, dev_b))))
                if pair_key in seen_pairs:
                    continue
                seen_pairs.add(pair_key)
                rts_a = [ipaddress.ip_network(r["cidr"], strict=False) for r in nd_a.get("routes", []) if r.get("dev") == dev_a]
                rts_b = [ipaddress.ip_network(r["cidr"], strict=False) for r in nd_b.get("routes", []) if r.get("dev") == dev_b]
                for na in rts_a:
                    for nb in rts_b:
                        if na.overlaps(nb):
                            loops.append({
                                "node_a": id_a,
                                "node_a_label": nd_a.get("label") or id_a,
                                "node_b": id_b,
                                "node_b_label": nd_b.get("label") or id_b,
                                "dev": dev_a if dev_a == dev_b else f"{dev_a}<->{dev_b}",
                                "cidr_a": str(na),
                                "cidr_b": str(nb),
                            })
    return loops


def _build_exit_groups(nodes_data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Derives quick-apply exit presets (e.g., Exit Hub detourfra*) from discovered nodes."""
    fra_mapping: Dict[str, str] = {}
    for nd in nodes_data:
        if not nd.get("is_ready"):
            continue
        fra_ifaces = [i["name"] for i in nd.get("detour_ifaces", []) if i["name"].startswith("detourfra")]
        if fra_ifaces:
            fra_mapping[nd["id"]] = fra_ifaces[0]
    groups: List[Dict[str, Any]] = []
    if fra_mapping:
        groups.append({
            "id": "exit_hub_fra",
            "label": "Exit Hub (detourfra*)",
            "kind": "hub",
            "mapping": fra_mapping,
        })
    return groups


def _build_prefixes_index(
    nodes_data: List[Dict[str, Any]],
    loops: List[Dict[str, str]],
) -> List[Dict[str, Any]]:
    """Aggregates active `proto 53` routes grouped by CIDR across all nodes."""
    loop_cidrs = set()
    for lp in loops:
        loop_cidrs.add(lp["cidr_a"])
        loop_cidrs.add(lp["cidr_b"])

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for nd in nodes_data:
        iface_map = {i["name"]: i for i in nd.get("detour_ifaces", [])}
        for rt in nd.get("routes", []):
            cidr = rt["cidr"]
            dev = rt["dev"]
            info = iface_map.get(dev, {})
            group = "hub" if dev.startswith("detourfra") else "peer"
            grouped.setdefault(cidr, []).append({
                "node_id": nd["id"],
                "node_label": nd.get("label") or nd["id"],
                "host": nd.get("host") or "",
                "dev": dev,
                "peer_node_id": info.get("peer_node_id") or "",
                "peer_label": info.get("peer_label") or "",
                "group": group,
            })

    def _sort_key(cidr_str: str) -> Tuple[int, int]:
        n = ipaddress.ip_network(cidr_str, strict=False)
        return (int(n.network_address), n.prefixlen)

    out: List[Dict[str, Any]] = []
    for cidr in sorted(grouped, key=_sort_key):
        targets = grouped[cidr]
        groups_present = {t["group"] for t in targets}
        out.append({
            "cidr": cidr,
            "node_count": len(targets),
            "targets": targets,
            "has_loop": cidr in loop_cidrs,
            "has_hub": "hub" in groups_present,
            "has_peer": "peer" in groups_present,
        })
    return out


def load_detour_snapshot(path_override: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Loads the persisted DSR detour snapshot if present."""
    path = get_snapshot_path(path_override)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _get_candidate_nodes(
    node_ids: Optional[List[str]] = None,
    nodes_path_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> List[Dict[str, Any]]:
    nodes = list_all_nodes(probe_primary=False, nodes_path_override=nodes_path_override)
    filtered = []
    allow = set(node_ids) if node_ids else None
    for nd in nodes:
        nid = str(nd.get("id") or "")
        if allow is not None and nid not in allow:
            continue
        if nid == PRIMARY_NODE_ID and sys.platform == "win32" and runner is None:
            continue
        filtered.append(nd)
    return filtered


def _extract_json_marker(stdout: str) -> Optional[Any]:
    for line in reversed((stdout or "").splitlines()):
        s = line.strip()
        if s.startswith("JSON:"):
            try:
                return json.loads(s[5:])
            except json.JSONDecodeError:
                return None
    return None


def discover_dsr_fleet(
    *,
    force_refresh: bool = False,
    node_ids: Optional[List[str]] = None,
    runner: Optional[Callable] = None,
    nodes_path_override: Optional[str] = None,
    snapshot_path_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Discovers live `detour*` interfaces, `proto 53` routes, nft counters, and loops across SSH nodes."""
    use_cache = (not force_refresh) and (not node_ids) and (runner is None) and (nodes_path_override is None)
    if use_cache:
        with _FLEET_CACHE_LOCK:
            if _FLEET_CACHE["data"] is not None and (time.monotonic() - _FLEET_CACHE["ts"]) < _FLEET_CACHE_TTL:
                return _FLEET_CACHE["data"]

    candidates = _get_candidate_nodes(node_ids=node_ids, nodes_path_override=nodes_path_override, runner=runner)

    def _probe_one(nd: Dict[str, Any]) -> Dict[str, Any]:
        base = {
            "id": nd["id"],
            "label": nd.get("label") or nd["id"],
            "host": nd.get("host") or "",
            "is_primary": bool(nd.get("is_primary")),
            "role_hint": nd.get("role_hint") or "auto",
            "status": "online",
            "error": "",
            "detour_ifaces": [],
            "routes": [],
            "nft_active": False,
            "nft_ifaces": [],
            "nft_packets": 0,
            "nft_bytes": 0,
            "is_ready": False,
            "profile": nd.get("profile") or {},
        }
        res = run_node_command(nd["id"], _REMOTE_FLEET_PROBE, timeout=20.0, nodes_path_override=nodes_path_override, runner=runner)
        if not res.get("ok"):
            base["status"] = "error"
            base["error"] = str(res.get("error") or "SSH command failed")
            return base
        parsed = _parse_fleet_probe(res.get("stdout", ""))
        base.update(parsed)
        return base

    nodes_data: List[Dict[str, Any]] = []
    if candidates:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(candidates))) as ex:
            futs = [ex.submit(_probe_one, nd) for nd in candidates]
            nodes_data = [f.result() for f in futs]

    _link_peer_interfaces(nodes_data)
    loops = detect_detour_loops(nodes_data)
    prefixes = _build_prefixes_index(nodes_data, loops)
    exit_groups = _build_exit_groups(nodes_data)
    snap = load_detour_snapshot(snapshot_path_override)
    snap_routes = snap.get("routes") if isinstance(snap, dict) and isinstance(snap.get("routes"), list) else []

    total_routes = sum(len(nd.get("routes", [])) for nd in nodes_data)
    total_tx_drops = sum(
        int(i.get("tx_dropped") or 0)
        for nd in nodes_data
        for i in nd.get("detour_ifaces", [])
    )
    ready_nodes = sum(1 for nd in nodes_data if nd.get("is_ready"))

    payload: Dict[str, Any] = {
        "ok": True,
        "fetched_at": int(time.time()),
        "nodes": nodes_data,
        "prefixes": prefixes,
        "exit_groups": exit_groups,
        "loops": loops,
        "summary": {
            "total_nodes": len(nodes_data),
            "ready_nodes": ready_nodes,
            "unique_prefixes": len(prefixes),
            "total_routes": total_routes,
            "loop_count": len(loops),
            "total_tx_drops": total_tx_drops,
            "snapshot_saved_at": snap.get("saved_at") if isinstance(snap, dict) else None,
            "snapshot_prefix_count": len({r.get("cidr") for r in snap_routes if isinstance(r, dict) and r.get("cidr")}),
        },
    }
    if use_cache:
        with _FLEET_CACHE_LOCK:
            _FLEET_CACHE["ts"] = time.monotonic()
            _FLEET_CACHE["data"] = payload
    return payload


def _normalize_assignments(assignments: Any) -> Tuple[bool, str, List[Dict[str, str]]]:
    """Normalizes dict `{node_id: dev}` or list `[{node_id, dev}]` assignments."""
    items: List[Dict[str, str]] = []
    if isinstance(assignments, dict):
        for nid, dev in assignments.items():
            items.append({"node_id": str(nid).strip(), "dev": str(dev).strip()})
    elif isinstance(assignments, list):
        for row in assignments:
            if not isinstance(row, dict):
                return False, "Each assignment must be an object with node_id and dev", []
            items.append({"node_id": str(row.get("node_id") or "").strip(), "dev": str(row.get("dev") or "").strip()})
    else:
        return False, "assignments must be an object or array", []

    if not items:
        return False, "At least one node/interface assignment is required", []

    seen = set()
    normalized: List[Dict[str, str]] = []
    for it in items:
        nid = it["node_id"]
        dev = it["dev"]
        if not _NODE_ID_RE.fullmatch(nid):
            return False, f"Invalid node_id: {nid}", []
        if not validate_detour_iface(dev):
            return False, f"Invalid detour interface name: {dev}", []
        if nid in seen:
            return False, f"Duplicate assignment for node: {nid}", []
        seen.add(nid)
        normalized.append({"node_id": nid, "dev": dev})
    return True, "", normalized


def preflight_route_changes(
    cidr: str,
    assignments: List[Dict[str, str]],
    nodes_data: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Checks proposed assignments for bidirectional peer loops and narrower stale routes."""
    ok_c, err_c, canonical = validate_dsr_cidr(cidr)
    if not ok_c:
        return {"ok": False, "error": err_c, "loops": [], "conflicts_to_clean": [], "summary": err_c}

    target_net = ipaddress.ip_network(canonical, strict=False)
    by_id = {nd["id"]: nd for nd in nodes_data}
    batch_map = {a["node_id"]: a["dev"] for a in assignments}

    loops: List[Dict[str, str]] = []
    conflicts_to_clean: List[Dict[str, str]] = []
    invalid_targets: List[str] = []

    for a in assignments:
        nid = a["node_id"]
        dev = a["dev"]
        nd = by_id.get(nid)
        if not nd:
            invalid_targets.append(f"Node '{nid}' not found")
            continue
        iface_map = {i["name"]: i for i in nd.get("detour_ifaces", [])}
        if dev not in iface_map:
            invalid_targets.append(f"Interface '{dev}' not found on '{nd.get('label') or nid}'")
            continue

        # Flag narrower proto 53 subnets strictly inside target_net on a different interface
        for rt in nd.get("routes", []):
            rn = ipaddress.ip_network(rt["cidr"], strict=False)
            if rt["dev"] != dev and rn.subnet_of(target_net) and rn != target_net:
                conflicts_to_clean.append({
                    "node_id": nid,
                    "node_label": nd.get("label") or nid,
                    "cidr": str(rn),
                    "old_dev": rt["dev"],
                })

        # Check mutual peer for loop overlap (fail closed if peer node is unreachable)
        peer_id = iface_map[dev].get("peer_node_id") or ""
        if peer_id and peer_id in by_id:
            peer_nd = by_id[peer_id]
            if peer_nd.get("status") != "online":
                invalid_targets.append(
                    f"Peer node '{peer_nd.get('label') or peer_id}' is unreachable; cannot verify Zero-Loop safety"
                )
                continue
            peer_devs = set(_get_reverse_peer_ifaces(peer_nd, nid, dev))
            # Check against peer's existing proto 53 routes on matching reverse link(s)
            for prt in peer_nd.get("routes", []):
                if prt.get("dev") not in peer_devs:
                    continue
                pnet = ipaddress.ip_network(prt["cidr"], strict=False)
                if pnet.overlaps(target_net):
                    p_dev = prt.get("dev") or dev
                    loops.append({
                        "node_a": nid,
                        "node_a_label": nd.get("label") or nid,
                        "node_b": peer_id,
                        "node_b_label": peer_nd.get("label") or peer_id,
                        "dev": dev if dev == p_dev else f"{dev}<->{p_dev}",
                        "cidr_a": canonical,
                        "cidr_b": str(pnet),
                    })
            # Check against peer's assignment in the same batch
            if batch_map.get(peer_id) in peer_devs:
                p_dev = batch_map[peer_id]
                loops.append({
                    "node_a": nid,
                    "node_a_label": nd.get("label") or nid,
                    "node_b": peer_id,
                    "node_b_label": peer_nd.get("label") or peer_id,
                    "dev": dev if dev == p_dev else f"{dev}<->{p_dev}",
                    "cidr_a": canonical,
                    "cidr_b": canonical,
                })

    if invalid_targets:
        msg = "; ".join(invalid_targets)
        return {"ok": False, "error": msg, "loops": loops, "conflicts_to_clean": conflicts_to_clean, "summary": msg}
    if loops:
        return {
            "ok": False,
            "error": f"Blocked: {len(loops)} potential routing loop(s) detected",
            "loops": loops,
            "conflicts_to_clean": conflicts_to_clean,
            "summary": f"{len(loops)} loop overlap(s) detected",
        }
    return {
        "ok": True,
        "error": "",
        "loops": [],
        "conflicts_to_clean": conflicts_to_clean,
        "summary": "Zero-loop verified",
    }


def apply_detour_routes(
    cidr: str,
    assignments: Any,
    *,
    replace_conflicts: bool = True,
    dry_run: bool = False,
    runner: Optional[Callable] = None,
    nodes_path_override: Optional[str] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Applies a `proto 53` CIDR route across specified nodes after strict Zero-Loop preflight."""
    ok_c, err_c, canonical = validate_dsr_cidr(cidr)
    if not ok_c:
        return False, err_c, {"code": "invalid_cidr"}

    ok_a, err_a, norm = _normalize_assignments(assignments)
    if not ok_a:
        return False, err_a, {"code": "invalid_assignments"}

    with _MUTATION_LOCK:
        fleet = discover_dsr_fleet(force_refresh=True, runner=runner, nodes_path_override=nodes_path_override)
        preflight = preflight_route_changes(canonical, norm, fleet.get("nodes", []))
        if not preflight.get("ok"):
            code = "loop_detected" if preflight.get("loops") else "invalid_target"
            return False, preflight.get("error") or "Preflight failed", {"code": code, "preflight": preflight}

        if dry_run:
            return True, "", {"dry_run": True, "cidr": canonical, "preflight": preflight}

        probe_ip, _ = _derive_probe_target(canonical)
        conflicts_by_node: Dict[str, List[Dict[str, str]]] = {}
        for cf in preflight.get("conflicts_to_clean", []):
            conflicts_by_node.setdefault(cf["node_id"], []).append(cf)

        def _apply_one(item: Dict[str, str]) -> Dict[str, Any]:
            nid = item["node_id"]
            dev = item["dev"]
            q_cidr = shlex.quote(canonical)
            q_dev = shlex.quote(dev)
            q_probe = shlex.quote(probe_ip)
            # Replace target route FIRST to prevent traffic drop if replace fails, then clean narrower stale routes.
            parts = [f"ip route replace {q_cidr} dev {q_dev} proto {DETOUR_PROTO}"]
            if replace_conflicts:
                for cf in conflicts_by_node.get(nid, []):
                    if validate_detour_iface(cf.get("old_dev", "")):
                        parts.append(
                            f"ip route del {shlex.quote(cf['cidr'])} dev {shlex.quote(cf['old_dev'])} proto {DETOUR_PROTO} 2>/dev/null || true"
                        )
            parts.append(f"echo \"RGET=$(ip -4 route get {q_probe} | head -n1)\"")
            cmd = " && ".join(parts)
            res = run_node_command(nid, cmd, timeout=20.0, nodes_path_override=nodes_path_override, runner=runner)
            rget = ""
            for line in (res.get("stdout") or "").splitlines():
                if line.startswith("RGET="):
                    rget = line[5:].strip()
            return {
                "node_id": nid,
                "dev": dev,
                "ok": bool(res.get("ok")),
                "route_get": rget,
                "error": "" if res.get("ok") else str(res.get("error") or "Failed"),
            }

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(norm))) as ex:
            results = [f.result() for f in [ex.submit(_apply_one, a) for a in norm]]

        invalidate_dsr_fleet_cache()
        all_ok = all(r["ok"] for r in results)
        msg = "" if all_ok else f"{sum(1 for r in results if not r['ok'])} node(s) failed"
        return all_ok, msg, {
            "cidr": canonical,
            "preflight": preflight,
            "results": results,
        }


def delete_detour_routes(
    cidr: str,
    node_ids: Optional[List[str]] = None,
    *,
    runner: Optional[Callable] = None,
    nodes_path_override: Optional[str] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Deletes a `proto 53` CIDR route across target (or all ready) nodes."""
    ok_c, err_c, canonical = validate_dsr_cidr(cidr)
    if not ok_c:
        return False, err_c, {"code": "invalid_cidr"}

    with _MUTATION_LOCK:
        fleet = discover_dsr_fleet(force_refresh=False, runner=runner, nodes_path_override=nodes_path_override)
        allow = set(node_ids) if node_ids else None
        targets = [
            nd["id"] for nd in fleet.get("nodes", [])
            if nd.get("status") == "online"
            and (allow is None or nd["id"] in allow)
            and (nd.get("is_ready") or any(rt.get("cidr") == canonical for rt in nd.get("routes", [])))
        ]
        if not targets:
            return False, "No eligible online nodes found", {"code": "no_nodes"}

        q_cidr = shlex.quote(canonical)

        def _del_one(nid: str) -> Dict[str, Any]:
            cmd = f"ip route del {q_cidr} proto {DETOUR_PROTO} 2>/dev/null || true; echo DEL_OK"
            res = run_node_command(nid, cmd, timeout=15.0, nodes_path_override=nodes_path_override, runner=runner)
            return {"node_id": nid, "ok": bool(res.get("ok")), "error": "" if res.get("ok") else str(res.get("error") or "")}

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(targets))) as ex:
            results = [f.result() for f in [ex.submit(_del_one, nid) for nid in targets]]

        invalidate_dsr_fleet_cache()
        all_ok = all(r["ok"] for r in results)
        return all_ok, ("" if all_ok else "Failed on one or more nodes"), {"cidr": canonical, "results": results}


def rollback_node_detours(
    node_ids: Optional[List[str]] = None,
    *,
    runner: Optional[Callable] = None,
    nodes_path_override: Optional[str] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Flushes ONLY `proto 53` routes on specified (or all ready) nodes."""
    with _MUTATION_LOCK:
        fleet = discover_dsr_fleet(force_refresh=True, runner=runner, nodes_path_override=nodes_path_override)
        allow = set(node_ids) if node_ids else None
        targets = [
            nd["id"] for nd in fleet.get("nodes", [])
            if nd.get("is_ready") and (allow is None or nd["id"] in allow)
        ]
        if not targets:
            return False, "No detour-ready nodes selected", {"code": "no_nodes"}

        def _flush_one(nid: str) -> Dict[str, Any]:
            cmd = f"ip -4 route flush proto {DETOUR_PROTO} && echo FLUSH_OK"
            res = run_node_command(nid, cmd, timeout=15.0, nodes_path_override=nodes_path_override, runner=runner)
            return {"node_id": nid, "ok": bool(res.get("ok")), "error": "" if res.get("ok") else str(res.get("error") or "")}

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(targets))) as ex:
            results = [f.result() for f in [ex.submit(_flush_one, nid) for nid in targets]]

        invalidate_dsr_fleet_cache()
        all_ok = all(r["ok"] for r in results)
        return all_ok, ("" if all_ok else "Rollback failed on one or more nodes"), {"results": results}


def save_detour_snapshot(
    *,
    allow_partial: bool = False,
    runner: Optional[Callable] = None,
    nodes_path_override: Optional[str] = None,
    snapshot_path_override: Optional[str] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Saves all active fleet `proto 53` routes to an atomic JSON snapshot."""
    fleet = discover_dsr_fleet(force_refresh=True, runner=runner, nodes_path_override=nodes_path_override)
    failed_nodes = [nd.get("label") or nd["id"] for nd in fleet.get("nodes", []) if nd.get("status") != "online"]
    if failed_nodes and not allow_partial:
        return (
            False,
            f"Refusing to overwrite snapshot while node(s) are unreachable: {', '.join(failed_nodes)}",
            {"code": "partial_fleet", "failed_nodes": failed_nodes},
        )
    routes = []
    for nd in fleet.get("nodes", []):
        for rt in nd.get("routes", []):
            routes.append({"node_id": nd["id"], "cidr": rt["cidr"], "dev": rt["dev"]})
    snap = {
        "version": 1,
        "saved_at": int(time.time()),
        "routes": routes,
    }
    path = get_snapshot_path(snapshot_path_override)
    ok = _atomic_write_json(path, snap)
    if not ok:
        return False, "Failed to write snapshot file", {}
    invalidate_dsr_fleet_cache()
    return True, "", {"saved_at": snap["saved_at"], "route_count": len(routes), "prefix_count": len({r["cidr"] for r in routes})}


def apply_detour_snapshot(
    *,
    node_ids: Optional[List[str]] = None,
    runner: Optional[Callable] = None,
    nodes_path_override: Optional[str] = None,
    snapshot_path_override: Optional[str] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Re-applies saved `proto 53` snapshot routes (e.g. after a reboot) with validation."""
    snap = load_detour_snapshot(snapshot_path_override)
    if not snap or not isinstance(snap.get("routes"), list):
        return False, "No saved detour snapshot found", {"code": "not_found"}

    with _MUTATION_LOCK:
        fleet = discover_dsr_fleet(force_refresh=True, runner=runner, nodes_path_override=nodes_path_override)
        ready_map = {nd["id"]: {i["name"] for i in nd.get("detour_ifaces", [])} for nd in fleet.get("nodes", []) if nd.get("is_ready")}
        allow = set(node_ids) if node_ids else None

        cmds_by_node: Dict[str, List[str]] = {}
        for entry in snap["routes"]:
            if not isinstance(entry, dict):
                continue
            nid = str(entry.get("node_id") or "")
            dev = str(entry.get("dev") or "")
            ok_c, _, canonical = validate_dsr_cidr(entry.get("cidr", ""))
            if not ok_c or not validate_detour_iface(dev):
                continue
            if allow is not None and nid not in allow:
                continue
            if nid not in ready_map or dev not in ready_map[nid]:
                continue
            cmds_by_node.setdefault(nid, []).append(
                f"ip route replace {shlex.quote(canonical)} dev {shlex.quote(dev)} proto {DETOUR_PROTO}"
            )

        if not cmds_by_node:
            return False, "Snapshot has no routes matching currently ready nodes/interfaces", {"code": "empty"}

        def _restore_one(nid: str, cmds: List[str]) -> Dict[str, Any]:
            script = "\n".join(cmds) + "\necho RESTORE_OK"
            res = run_node_command(nid, script, timeout=45.0, nodes_path_override=nodes_path_override, runner=runner)
            return {"node_id": nid, "count": len(cmds), "ok": bool(res.get("ok")), "error": "" if res.get("ok") else str(res.get("error") or "")}

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(cmds_by_node))) as ex:
            results = [f.result() for f in [ex.submit(_restore_one, nid, cmds) for nid, cmds in cmds_by_node.items()]]

        invalidate_dsr_fleet_cache()
        all_ok = all(r["ok"] for r in results)
        return all_ok, ("" if all_ok else "Failed to restore snapshot on one or more nodes"), {"results": results}


def test_dsr_target(
    target: str,
    *,
    node_ids: Optional[List[str]] = None,
    runner: Optional[Callable] = None,
    nodes_path_override: Optional[str] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Tests an IP/CIDR across ready nodes for active route, transit hops, DE-CIX/Delta, and ss health."""
    ok_c, err_c, canonical = validate_dsr_cidr(target)
    if not ok_c:
        return False, err_c, {"code": "invalid_cidr"}

    probe_ip, slash16 = _derive_probe_target(canonical)
    fleet = discover_dsr_fleet(force_refresh=False, node_ids=node_ids, runner=runner, nodes_path_override=nodes_path_override)
    targets = [nd for nd in fleet.get("nodes", []) if nd.get("status") == "online" and nd.get("is_ready")]
    if not targets:
        return False, "No detour-ready online nodes available", {"code": "no_nodes"}

    script = _REMOTE_TEST_SCRIPT_TMPL.replace("__PROBE_IP__", probe_ip).replace("__SLASH16__", slash16)

    def _test_one(nd: Dict[str, Any]) -> Dict[str, Any]:
        res = run_node_command(nd["id"], script, timeout=25.0, nodes_path_override=nodes_path_override, runner=runner)
        if not res.get("ok"):
            return {"node_id": nd["id"], "label": nd.get("label") or nd["id"], "host": nd.get("host") or "", "ok": False, "error": str(res.get("error") or "Probe failed")}
        parsed = _extract_json_marker(res.get("stdout", ""))
        if not isinstance(parsed, dict):
            return {"node_id": nd["id"], "label": nd.get("label") or nd["id"], "host": nd.get("host") or "", "ok": False, "error": "Invalid probe output"}
        dev = _extract_route_dev_from_rget(parsed.get("route_get", ""))
        hop_info = classify_transit_hops(parsed.get("hops", []))
        path_kind = "direct"
        if dev.startswith("detourfra"):
            path_kind = "hub"
        elif dev.startswith("detour"):
            path_kind = "peer"
        return {
            "node_id": nd["id"],
            "label": nd.get("label") or nd["id"],
            "host": nd.get("host") or "",
            "ok": True,
            "egress_dev": dev,
            "path_kind": path_kind,
            "route_get": parsed.get("route_get", ""),
            "est": int(parsed.get("est") or 0),
            "syn_recv": int(parsed.get("syn_recv") or 0),
            "bytes_sent": int(parsed.get("bytes_sent") or 0),
            "bytes_retrans": int(parsed.get("bytes_retrans") or 0),
            "retrans_pct": float(parsed.get("retrans_pct") or 0.0),
            "backoff_ge2": int(parsed.get("backoff_ge2") or 0),
            "rtt_med_ms": float(parsed.get("rtt_med_ms") or 0.0),
            "transit": hop_info,
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(targets))) as ex:
        node_results = [f.result() for f in [ex.submit(_test_one, nd) for nd in targets]]

    ok_nodes = [r for r in node_results if r.get("ok")]
    disrupted_nodes = [
        r for r in ok_nodes
        if r["path_kind"] == "direct"
        and r["transit"]["is_decix_delta"]
        and (r["est"] == 0 or r["retrans_pct"] >= 5.0 or r["syn_recv"] >= 20)
    ]
    warning_nodes = [
        r for r in ok_nodes
        if r["retrans_pct"] >= 3.0 or (r["path_kind"] == "direct" and r["transit"]["is_decix_delta"])
    ]
    clean_direct_nodes = [
        r for r in ok_nodes
        if r["path_kind"] == "direct" and not r["transit"]["is_decix_delta"] and r["retrans_pct"] < 3.0
    ]

    if disrupted_nodes:
        verdict = "disrupted"
        recommended_action = "exit_hub_fra" if (len(disrupted_nodes) >= 2 or not clean_direct_nodes) else "peer_detour"
    elif warning_nodes:
        verdict = "warning"
        recommended_action = "exit_hub_fra" if any(r["retrans_pct"] >= 5.0 for r in warning_nodes) else "monitor"
    else:
        verdict = "healthy"
        recommended_action = "none"

    existing_detour = next((p for p in fleet.get("prefixes", []) if p["cidr"] == slash16 or p["cidr"] == canonical), None)
    return True, "", {
        "target": canonical,
        "probe_ip": probe_ip,
        "slash16": slash16,
        "verdict": verdict,
        "recommended_action": recommended_action,
        "existing_detour": existing_detour,
        "nodes": node_results,
        "exit_groups": fleet.get("exit_groups", []),
    }


def scan_broken_dsr_prefixes(
    *,
    min_retrans_pct: float = 5.0,
    min_sockets: int = 5,
    check_hops: bool = True,
    node_ids: Optional[List[str]] = None,
    runner: Optional[Callable] = None,
    nodes_path_override: Optional[str] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Scans live `ss` sockets across ready nodes and ranks problematic `/16` prefixes."""
    try:
        min_ret = max(0.0, min(100.0, float(min_retrans_pct)))
        min_est = max(1, min(10000, int(min_sockets)))
    except (TypeError, ValueError):
        return False, "Invalid threshold values", {}

    fleet = discover_dsr_fleet(force_refresh=False, node_ids=node_ids, runner=runner, nodes_path_override=nodes_path_override)
    targets = [nd for nd in fleet.get("nodes", []) if nd.get("status") == "online" and nd.get("is_ready")]
    if not targets:
        return False, "No detour-ready online nodes available", {"code": "no_nodes"}

    def _scan_one(nd: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        res = run_node_command(nd["id"], _REMOTE_SCAN_SCRIPT, timeout=25.0, nodes_path_override=nodes_path_override, runner=runner)
        if not res.get("ok"):
            return nd, None
        parsed = _extract_json_marker(res.get("stdout", ""))
        return nd, parsed if isinstance(parsed, dict) else None

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(targets))) as ex:
        scans = [f.result() for f in [ex.submit(_scan_one, nd) for nd in targets]]

    existing_map = {p["cidr"]: p for p in fleet.get("prefixes", [])}
    agg: Dict[str, Dict[str, Any]] = {}
    for nd, data in scans:
        if not data:
            continue
        for pfx, st in data.items():
            est = int(st.get("est") or 0)
            syn = int(st.get("syn_recv") or 0)
            ret = float(st.get("retrans_pct") or 0.0)
            if est < min_est and syn < max(10, min_est * 2):
                continue
            if ret < min_ret and syn < 25:
                continue
            rec = agg.setdefault(pfx, {
                "cidr": pfx,
                "total_est": 0,
                "total_syn_recv": 0,
                "max_retrans_pct": 0.0,
                "bytes_sent": 0,
                "bytes_retrans": 0,
                "sample_ip": st.get("sample_ip") or "",
                "sample_node_id": nd["id"],
                "affected_nodes": [],
                "already_detoured": pfx in existing_map,
                "detour_targets": existing_map[pfx]["targets"] if pfx in existing_map else [],
                "transit": None,
            })
            rec["total_est"] += est
            rec["total_syn_recv"] += syn
            rec["bytes_sent"] += int(st.get("bytes_sent") or 0)
            rec["bytes_retrans"] += int(st.get("bytes_retrans") or 0)
            if ret > rec["max_retrans_pct"]:
                rec["max_retrans_pct"] = ret
                rec["sample_node_id"] = nd["id"]
                if st.get("sample_ip"):
                    rec["sample_ip"] = st["sample_ip"]
            rec["affected_nodes"].append({
                "node_id": nd["id"],
                "label": nd.get("label") or nd["id"],
                "est": est,
                "syn_recv": syn,
                "retrans_pct": ret,
            })

    items = list(agg.values())
    for it in items:
        it["avg_retrans_pct"] = round((it["bytes_retrans"] / it["bytes_sent"] * 100.0), 2) if it["bytes_sent"] > 0 else it["max_retrans_pct"]
    items.sort(key=lambda x: (not x["already_detoured"], x["max_retrans_pct"], x["total_syn_recv"], x["total_est"]), reverse=True)
    items = items[:40]

    if check_hops and items:
        top = [it for it in items[:8] if it.get("sample_ip")]
        by_sample_node: Dict[str, List[str]] = {}
        for it in top:
            by_sample_node.setdefault(it["sample_node_id"], []).append(it["sample_ip"])
        hop_results: Dict[str, List[str]] = {}
        if by_sample_node:
            def _check_node_hops(item: Tuple[str, List[str]]) -> Optional[Dict[str, List[str]]]:
                nid, ips = item
                hop_script = _REMOTE_HOP_CHECK_TMPL.replace("__TARGETS_JSON__", json.dumps(ips))
                res = run_node_command(nid, hop_script, timeout=20.0, nodes_path_override=nodes_path_override, runner=runner)
                parsed = _extract_json_marker(res.get("stdout", "")) if res.get("ok") else None
                return parsed if isinstance(parsed, dict) else None

            with concurrent.futures.ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(by_sample_node))) as ex:
                for parsed in ex.map(_check_node_hops, by_sample_node.items()):
                    if parsed:
                        hop_results.update(parsed)
        for it in top:
            sip = it["sample_ip"]
            if sip in hop_results:
                it["transit"] = classify_transit_hops(hop_results[sip])

    return True, "", {
        "scanned_nodes": len(targets),
        "min_retrans_pct": min_ret,
        "min_sockets": min_est,
        "items": items,
        "exit_groups": fleet.get("exit_groups", []),
    }
