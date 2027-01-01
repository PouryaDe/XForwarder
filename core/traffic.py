#!/usr/bin/env python3
"""
XForwarder - Native Traffic Accounting & Bandwidth Monitoring Subsystem.
Zero-pip dependency standard library module (sqlite3, socket, subprocess, json, time, threading).

Features:
- Precision per-port traffic accounting across HAProxy, NFTables, and Nginx.
- Precision per-tunnel interface accounting (/proc/net/dev).
- Delta Engine: Immune to service reloads, server reboots, and counter resets.
- Pre-aggregated SQLite hourly rollups (traffic_hourly) in metrics.db.
- Fast analytical queries: 24h (Hourly), 7d/30d (Daily), 8w (Weekly), 12m (Monthly).
- Granular reset capability (billing cycle markers and optional historical wipe).
"""

import os
import re
import sys
import time
import json
import socket
import sqlite3
import threading
import subprocess
from datetime import datetime, timedelta
from typing import Dict, List, Any, Optional, Tuple, Set

try:
    from core.firewall import parse_dsr_ingress_counter_name
except ImportError:
    from firewall import parse_dsr_ingress_counter_name

DEFAULT_DB_DIR = "/etc/xforwarder"
LEGACY_DB_DIR = "/etc/forward-manager"
DB_FILENAME = "metrics.db"
TRAFFIC_RETENTION_DAYS = 90


def get_traffic_db_path() -> str:
    """Resolves the persistent SQLite database path for traffic metrics."""
    env_path = os.environ.get("XFWD_METRICS_PATH")
    if env_path:
        return env_path

    if os.path.exists(DEFAULT_DB_DIR) and os.path.isdir(DEFAULT_DB_DIR):
        return os.path.join(DEFAULT_DB_DIR, DB_FILENAME)
    if os.path.exists(LEGACY_DB_DIR) and os.path.isdir(LEGACY_DB_DIR):
        return os.path.join(LEGACY_DB_DIR, DB_FILENAME)

    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    config_dir = os.path.join(base_dir, "config")
    if os.path.exists(config_dir):
        return os.path.join(config_dir, DB_FILENAME)

    return os.path.join(DEFAULT_DB_DIR, DB_FILENAME)


def init_traffic_db(db_path: Optional[str] = None) -> None:
    """Initializes the traffic tables and indices in SQLite with WAL mode."""
    path = db_path or get_traffic_db_path()
    db_dir = os.path.dirname(path)
    if db_dir and not os.path.exists(db_dir):
        try:
            os.makedirs(db_dir, exist_ok=True)
        except OSError:
            pass

    try:
        conn = sqlite3.connect(path, timeout=10.0)
        try:
            cursor = conn.cursor()
            cursor.execute("PRAGMA journal_mode = WAL;")
            cursor.execute("PRAGMA synchronous = NORMAL;")

            # Hourly aggregated traffic rollup table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS traffic_hourly (
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    period_start INTEGER NOT NULL,
                    rx_bytes INTEGER DEFAULT 0,
                    tx_bytes INTEGER DEFAULT 0,
                    total_bytes INTEGER DEFAULT 0,
                    overhead_bytes INTEGER DEFAULT 0,
                    PRIMARY KEY (entity_type, entity_id, period_start)
                );
            """)

            # Billing cycle reset markers
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS traffic_resets (
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    reset_timestamp REAL NOT NULL,
                    reset_offset_rx INTEGER DEFAULT 0,
                    reset_offset_tx INTEGER DEFAULT 0,
                    reset_offset_overhead INTEGER DEFAULT 0,
                    PRIMARY KEY (entity_type, entity_id)
                );
            """)

            try:
                cursor.execute("ALTER TABLE traffic_hourly ADD COLUMN overhead_bytes INTEGER DEFAULT 0;")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE traffic_resets ADD COLUMN reset_offset_rx INTEGER DEFAULT 0;")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE traffic_resets ADD COLUMN reset_offset_tx INTEGER DEFAULT 0;")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE traffic_resets ADD COLUMN reset_offset_overhead INTEGER DEFAULT 0;")
            except Exception:
                pass

            cursor.execute("CREATE INDEX IF NOT EXISTS idx_traffic_period ON traffic_hourly(period_start);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_traffic_entity_lookup ON traffic_hourly(entity_type, entity_id, period_start);")
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"[WARN] Failed to initialize traffic tables at {path}: {e}", file=sys.stderr)


def parse_proc_net_dev(content: str) -> Dict[str, Dict[str, int]]:
    """
    Parses /proc/net/dev content string into a dictionary of interface statistics.
    Returns: {iface_name: {'rx_bytes': int, 'tx_bytes': int, 'rx_packets': int, 'tx_packets': int}}
    """
    result = {}
    for line in content.splitlines():
        if ":" not in line:
            continue
        parts = line.split(":", 1)
        iface = parts[0].strip()
        data = parts[1].split()
        if len(data) >= 9:
            try:
                rx_bytes = int(data[0])
                rx_packets = int(data[1])
                tx_bytes = int(data[8])
                tx_packets = int(data[9]) if len(data) > 9 else 0
                result[iface] = {
                    "rx_bytes": rx_bytes,
                    "tx_bytes": tx_bytes,
                    "rx_packets": rx_packets,
                    "tx_packets": tx_packets,
                }
            except (ValueError, IndexError):
                continue
    return result


def read_proc_net_dev() -> Dict[str, Dict[str, int]]:
    """Reads interface statistics directly from /proc/net/dev (kernel virtual filesystem)."""
    if sys.platform == "win32" or not os.path.exists("/proc/net/dev"):
        return {}
    try:
        with open("/proc/net/dev", "r", encoding="utf-8", errors="replace") as f:
            return parse_proc_net_dev(f.read())
    except Exception:
        return {}


def classify_tunnel_type(iface_name: str) -> str:
    """
    Classifies a tunnel network interface name into its canonical protocol type:
    - 'gre': GRE tunnels (gre*, gretap*)
    - 'ipip': IPIP tunnels (ipip*, tunl*)
    - 'wireguard': WireGuard / AmneziaWG (awg*, wg*)
    - 'faketcp': FakeTCP streams (ftcp*)
    - '6to4': IPv6 over IPv4 tunnels (sit*, ip6tnl*, ip6gre*)
    - 'vxlan': Overlay networks (vxlan*, gnv*)
    - 'tunnel_other': Generic/custom tunnel interface
    """
    name = (iface_name or "").lower().strip()
    if name.startswith("gre"):
        return "gre"
    elif name.startswith("ipip") or name.startswith("tunl"):
        return "ipip"
    elif name.startswith("awg") or name.startswith("wg"):
        return "wireguard"
    elif name.startswith("ftcp") or name.startswith("tcp"):
        return "faketcp"
    elif name.startswith("sit") or name.startswith("ip6"):
        return "6to4"
    elif name.startswith("gnv") or name.startswith("vxlan"):
        return "vxlan"
    elif name.startswith("esp") or name.startswith("xfrm"):
        return "ipsec_esp"
    elif re.match(r"^bh\d+$", name) or name.startswith("backhaul"):
        return "backhaul"
    elif name.startswith("bpftun"):
        return "bpf_tun"
    elif name.startswith("nonet"):
        return "none_tun"
    elif name.startswith("dcvip"):
        return "dagger_dcpi"
    elif name.startswith("xhttp"):
        return "xhttp_split"
    return "tunnel_other"


TUNNEL_TYPE_LABELS: Dict[str, str] = {
    "direct_ipv6": "Direct IPv6 Relay (HAProxy)",
    "tunnel_dnat": "Kernel Tunnel DNAT (NFTables)",
    "gre": "GRE Tunnel (gre*)",
    "ipip": "IPIP Tunnel (ipip*)",
    "wireguard": "WireGuard / AWG (awg*)",
    "faketcp": "FakeTCP Tunnel (ftcp*)",
    "ipsec_esp": "IPsec ESP / XFRM Tunnel",
    "backhaul": "Backhaul Tunnel (bh*)",
    "bpf_tun": "BPF-TUN Tunnel (bpftun*)",
    "none_tun": "NONE-TUN Raw IPX (nonet*)",
    "dagger_dcpi": "DaggerCore DCPI (dcvip*)",
    "xhttp_split": "XHTTP Split-Upload (xhttp*)",
    "6to4": "6to4 IPv6 Tunnel (sit*)",
    "vxlan": "VXLAN Overlay (vxlan*)",
    "tunnel_other": "Other Tunnel Interfaces"
}

TUNNEL_OVERHEAD_BYTES_PER_PKT: Dict[str, int] = {
    "ipsec_esp": 56,
    "wireguard": 60,
    "vxlan": 50,
    "faketcp": 40,
    "backhaul": 40,
    "bpf_tun": 28,
    "none_tun": 40,
    "dagger_dcpi": 56,
    "gre": 24,
    "ipip": 20,
    "6to4": 20,
    "tunnel_other": 24,
    "xhttp_split": 0,
    "direct_ipv6": 0,
    "tunnel_dnat": 0,
}


def get_tunnel_overhead_bytes_per_packet(iface_or_type: str) -> int:
    """
    Returns estimated per-packet tunnel encapsulation overhead in bytes.
    Excludes physical NICs and loopback devices so non-tunnel egress stays at 0.
    """
    raw = (iface_or_type or "").lower().strip()
    if not raw or raw in ("lo", "none") or raw.startswith(("eth", "ens", "enp", "eno", "em", "wl", "docker", "veth", "virbr", "br-")):
        return 0
    if raw in TUNNEL_OVERHEAD_BYTES_PER_PKT:
        return TUNNEL_OVERHEAD_BYTES_PER_PKT[raw]
    ttype = classify_tunnel_type(raw)
    return TUNNEL_OVERHEAD_BYTES_PER_PKT.get(ttype, 0)


def read_xhttp_tunnel_stats(env_dir: str = "/etc/xhttp-split") -> Dict[str, Dict[str, int]]:
    """
    Samples cumulative upload/download byte counters for L7 XHTTP-SPLIT relays.
    Maps client upload to rx_bytes (Inbound) and client download to tx_bytes (Outbound).
    """
    try:
        from core.system_info import discover_local_xhttp_relays
        relays = discover_local_xhttp_relays(env_dir=env_dir)
    except Exception:
        return {}
    stats: Dict[str, Dict[str, int]] = {}
    for rel in relays:
        ifname = str(rel.get("ifname") or "").strip()
        if not ifname:
            continue
        rx_val = rel.get("local_upload_bytes")
        if rx_val is None:
            rx_val = rel.get("upload_bytes")
        tx_val = rel.get("local_download_bytes")
        if tx_val is None:
            tx_val = rel.get("download_bytes")
        stats[ifname] = {
            "rx_bytes": max(0, int(rx_val or 0)),
            "tx_bytes": max(0, int(tx_val or 0)),
        }
    return stats


def parse_haproxy_backend_csv(csv_text: str) -> Dict[int, Dict[str, Any]]:
    """
    Parses HAProxy CSV output specifically extracting backend server status and check details for srv_<port>.
    """
    results: Dict[int, Dict[str, Any]] = {}
    lines = csv_text.strip().splitlines()
    if not lines:
        return results

    header = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            header = [h.strip() for h in line.lstrip("#").split(",")]
            continue

        parts = [p.strip() for p in line.split(",")]
        if not header or len(parts) < 10:
            continue

        row = dict(zip(header, parts))
        pxname = row.get("pxname", "")
        svname = row.get("svname", "")

        if pxname.startswith("fwd_") and svname.startswith("srv_"):
            try:
                port = int(pxname.split("_", 1)[1])
                status = row.get("status", "UP").upper()
                check_status = row.get("check_status", "")
                econ = int(row.get("econ", 0) or 0)
                stot = int(row.get("stot", 0) or 0)
                chkfail = int(row.get("chkfail", 0) or 0)
                results[port] = {
                    "status": status,
                    "check_status": check_status,
                    "econ": econ,
                    "stot": stot,
                    "chkfail": chkfail
                }
            except (ValueError, IndexError):
                continue

    return results


def read_haproxy_backend_health(sock_path: str = "/run/haproxy/admin.sock") -> Dict[int, Dict[str, Any]]:
    """Communicates with HAProxy Runtime API socket to read backend server status and health check results."""
    if sys.platform == "win32" or not os.path.exists(sock_path):
        return {}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.6)
            s.connect(sock_path)
            s.sendall(b"show stat\n")
            chunks = []
            while True:
                data = s.recv(8192)
                if not data:
                    break
                chunks.append(data)
            raw_csv = b"".join(chunks).decode("utf-8", errors="replace")
            return parse_haproxy_backend_csv(raw_csv)
    except Exception:
        return {}


def parse_haproxy_stats_csv(csv_text: str) -> Dict[int, Dict[str, int]]:
    """
    Parses HAProxy CSV output from 'show stat' command.
    Looks for listen blocks named 'fwd_<port>' and extracts bin (Bytes In) and bout (Bytes Out).
    In HAProxy perspective:
    - bin (bytes in) = data uploaded by client to HAProxy (RX)
    - bout (bytes out) = data downloaded by client from HAProxy (TX)
    Returns: {port: {'rx_bytes': int, 'tx_bytes': int}}
    """
    port_stats: Dict[int, Dict[str, int]] = {}
    lines = csv_text.strip().splitlines()
    if not lines:
        return port_stats

    header = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            header = [h.strip() for h in line.lstrip("#").split(",")]
            continue

        parts = [p.strip() for p in line.split(",")]
        if not header or len(parts) < 10:
            continue

        row = dict(zip(header, parts))
        pxname = row.get("pxname", "")
        svname = row.get("svname", "")

        # Look for listener or frontend/backend matching fwd_<port>
        if pxname.startswith("fwd_"):
            try:
                port_str = pxname.split("_", 1)[1]
                port = int(port_str)
            except (ValueError, IndexError):
                continue

            # In HAProxy 'listen' block, svname is typically 'FRONTEND' or 'BACKEND'
            # FRONTEND provides client-side bin and bout accurately
            if svname in ("FRONTEND", "srv_" + str(port)) or svname.startswith("srv_"):
                bin_bytes = int(row.get("bin", 0) or 0)
                bout_bytes = int(row.get("bout", 0) or 0)

                if port not in port_stats:
                    port_stats[port] = {"rx_bytes": 0, "tx_bytes": 0}

                if svname == "FRONTEND":
                    port_stats[port]["rx_bytes"] = bin_bytes
                    port_stats[port]["tx_bytes"] = bout_bytes
                elif port_stats[port]["rx_bytes"] == 0 and port_stats[port]["tx_bytes"] == 0:
                    port_stats[port]["rx_bytes"] = bin_bytes
                    port_stats[port]["tx_bytes"] = bout_bytes

    return port_stats


def read_haproxy_port_stats(sock_path: str = "/run/haproxy/admin.sock") -> Dict[int, Dict[str, int]]:
    """Communicates with HAProxy Runtime API socket to read per-port byte counters."""
    if sys.platform == "win32" or not os.path.exists(sock_path):
        return {}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.6)
            s.connect(sock_path)
            s.sendall(b"show stat\n")
            chunks = []
            while True:
                data = s.recv(8192)
                if not data:
                    break
                chunks.append(data)
                if len(data) < 8192:
                    break
            raw_csv = b"".join(chunks).decode("utf-8", errors="replace")
            return parse_haproxy_stats_csv(raw_csv)
    except Exception:
        return {}


def parse_nftables_counters_json(json_text: str, include_packets: bool = False) -> Dict[int, Dict[str, int]]:
    """
    Parses 'nft -j list counters' JSON output.
    Looks for named counters 'cnt_in_<port>' (RX) and 'cnt_out_<port>' (TX).
    Returns: {port: {'rx_bytes': int, 'tx_bytes': int}} (or with 'rx_packets'/'tx_packets' when include_packets=True).
    """
    port_stats: Dict[int, Dict[str, int]] = {}
    if not json_text or not json_text.strip():
        return port_stats

    def _init_entry() -> Dict[str, int]:
        entry = {"rx_bytes": 0, "tx_bytes": 0}
        if include_packets:
            entry["rx_packets"] = 0
            entry["tx_packets"] = 0
        return entry

    try:
        data = json.loads(json_text)
        items = data.get("nftables", [])
        for item in items:
            c = item.get("counter")
            if not isinstance(c, dict):
                continue
            name = c.get("name", "")
            try:
                bytes_cnt = max(0, int(c.get("bytes") or 0))
                pkts_cnt = max(0, int(c.get("packets") or 0))
            except (TypeError, ValueError):
                continue

            if name.startswith("cnt_in_"):
                try:
                    suffix = name.split("cnt_in_", 1)[1]
                    port = int(suffix.split("_", 1)[0])
                    if port not in port_stats:
                        port_stats[port] = _init_entry()
                    port_stats[port]["rx_bytes"] += bytes_cnt
                    if include_packets:
                        port_stats[port]["rx_packets"] += pkts_cnt
                except ValueError:
                    pass
            elif name.startswith("cnt_out_"):
                try:
                    suffix = name.split("cnt_out_", 1)[1]
                    port = int(suffix.split("_", 1)[0])
                    if port not in port_stats:
                        port_stats[port] = _init_entry()
                    port_stats[port]["tx_bytes"] += bytes_cnt
                    if include_packets:
                        port_stats[port]["tx_packets"] += pkts_cnt
                except ValueError:
                    pass
    except Exception:
        pass

    return port_stats


def read_nftables_port_stats() -> Dict[int, Dict[str, int]]:
    """Runs 'nft -j list counters table ip xfwd_orchestrator' to read kernel DNAT byte counters."""
    if sys.platform == "win32":
        return {}
    combined: Dict[int, Dict[str, int]] = {}
    for table_family in ("ip", "ip6"):
        try:
            cmd = ["nft", "-j", "list", "counters", "table", table_family, "xfwd_orchestrator"]
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=1.5)
            if res.returncode == 0 and res.stdout:
                parsed = parse_nftables_counters_json(res.stdout, include_packets=True)
                for port, stats in parsed.items():
                    if port not in combined:
                        combined[port] = {"rx_bytes": 0, "tx_bytes": 0, "rx_packets": 0, "tx_packets": 0}
                    combined[port]["rx_bytes"] += stats["rx_bytes"]
                    combined[port]["tx_bytes"] += stats["tx_bytes"]
                    combined[port]["rx_packets"] += stats.get("rx_packets", 0)
                    combined[port]["tx_packets"] += stats.get("tx_packets", 0)
        except Exception:
            pass
    return combined


def parse_nftables_dsr_ingress_counters_json(json_text: str) -> Dict[Tuple[int, str], Dict[str, int]]:
    """
    Parses 'nft -j list counters' JSON output extracting ONLY per-ingress `cnt_dsr_*`
    counters via `parse_dsr_ingress_counter_name()`.
    Returns: {(port, iface): {"rx_bytes": int, "rx_packets": int}}.
    """
    out: Dict[Tuple[int, str], Dict[str, int]] = {}
    if not json_text or not json_text.strip():
        return out
    try:
        data = json.loads(json_text)
        for item in data.get("nftables", []):
            c = item.get("counter")
            if not isinstance(c, dict):
                continue
            parsed = parse_dsr_ingress_counter_name(str(c.get("name") or ""))
            if parsed is None:
                continue
            try:
                bytes_cnt = max(0, int(c.get("bytes") or 0))
                pkts_cnt = max(0, int(c.get("packets") or 0))
            except (TypeError, ValueError):
                continue
            out[parsed] = {"rx_bytes": bytes_cnt, "rx_packets": pkts_cnt}
    except Exception:
        pass
    return out


def read_nftables_dsr_ingress_stats() -> Dict[Tuple[int, str], Dict[str, int]]:
    """Reads `cnt_dsr_*` counters from `table ip xfwd_orchestrator` (returns {} on Windows/errors)."""
    if sys.platform == "win32":
        return {}
    try:
        cmd = ["nft", "-j", "list", "counters", "table", "ip", "xfwd_orchestrator"]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=1.5)
        if res.returncode == 0 and res.stdout:
            return parse_nftables_dsr_ingress_counters_json(res.stdout)
    except Exception:
        pass
    return {}


class DsrIngressActivityTracker:
    """
    Pure in-memory per-(port, ingress_iface) DSR Direct activity tracker.
    Never writes to SQLite; immune to nftables reload/counter resets.
    """

    def __init__(
        self,
        active_window_seconds: float = 15.0,
        min_byte_delta: int = 64,
        min_pkt_delta: int = 1,
        stale_prune_seconds: float = 300.0,
    ):
        self.active_window_seconds = float(active_window_seconds)
        self.min_byte_delta = int(min_byte_delta)
        self.min_pkt_delta = int(min_pkt_delta)
        self.stale_prune_seconds = float(stale_prune_seconds)
        self._lock = threading.Lock()
        self._entries: Dict[Tuple[int, str], Dict[str, Any]] = {}

    def update(
        self,
        raw_stats: Dict[Tuple[int, str], Dict[str, int]],
        now: Optional[float] = None,
    ) -> Dict[str, Dict[str, Dict[str, Any]]]:
        ts = time.time() if now is None else float(now)
        with self._lock:
            seen_keys: Set[Tuple[int, str]] = set()
            for key, vals in (raw_stats or {}).items():
                if not isinstance(key, tuple) or len(key) != 2 or not isinstance(vals, dict):
                    continue
                try:
                    port_int = int(key[0])
                except (TypeError, ValueError):
                    continue
                iface = str(key[1] or "").strip()
                if port_int <= 0 or not iface:
                    continue
                try:
                    cur_bytes = max(0, int(vals.get("rx_bytes") or 0))
                    cur_pkts = max(0, int(vals.get("rx_packets") or 0))
                except (TypeError, ValueError):
                    continue

                norm_key = (port_int, iface)
                seen_keys.add(norm_key)
                entry = self._entries.get(norm_key)
                if entry is None:
                    self._entries[norm_key] = {
                        "last_bytes": cur_bytes,
                        "last_packets": cur_pkts,
                        "last_read_ts": ts,
                        "last_seen_ts": ts,
                        "last_active_ts": 0.0,
                        "rx_bps": 0.0,
                        "rx_pps": 0.0,
                    }
                    continue

                dt = ts - float(entry["last_read_ts"])
                prev_bytes = int(entry["last_bytes"])
                prev_pkts = int(entry["last_packets"])
                if cur_bytes < prev_bytes or cur_pkts < prev_pkts:
                    # Counter reset / nft table reload: reset baseline cleanly with zero fake spike
                    rx_d = 0
                    pkt_d = 0
                else:
                    rx_d = cur_bytes - prev_bytes
                    pkt_d = cur_pkts - prev_pkts

                if dt > 0.0:
                    entry["rx_bps"] = rx_d / dt
                    entry["rx_pps"] = pkt_d / dt
                    if rx_d >= self.min_byte_delta or pkt_d >= self.min_pkt_delta:
                        entry["last_active_ts"] = ts
                else:
                    entry["rx_bps"] = 0.0
                    entry["rx_pps"] = 0.0

                entry["last_bytes"] = cur_bytes
                entry["last_packets"] = cur_pkts
                entry["last_read_ts"] = ts
                entry["last_seen_ts"] = ts

            for k in list(self._entries.keys()):
                if k not in seen_keys:
                    if (ts - float(self._entries[k]["last_seen_ts"])) > self.stale_prune_seconds:
                        del self._entries[k]
                    else:
                        self._entries[k]["rx_bps"] = 0.0
                        self._entries[k]["rx_pps"] = 0.0

            snapshot: Dict[str, Dict[str, Dict[str, Any]]] = {}
            for (port_int, iface), entry in sorted(self._entries.items()):
                last_active = float(entry["last_active_ts"])
                is_live = (last_active > 0.0) and ((ts - last_active) <= self.active_window_seconds)
                port_key = str(port_int)
                if port_key not in snapshot:
                    snapshot[port_key] = {}
                snapshot[port_key][iface] = {
                    "rx_bps": round(float(entry["rx_bps"]), 2),
                    "rx_pps": round(float(entry["rx_pps"]), 2),
                    "is_live": bool(is_live),
                    "last_active_ts": last_active,
                }
            return snapshot


class TrafficCollector:
    """
    Thread-safe delta traffic accounting collector.
    Periodically samples HAProxy, NFTables, and Tunnel interfaces,
    computes deltas, and updates SQLite hourly pre-aggregated rollups.
    """

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or get_traffic_db_path()
        self.lock = threading.Lock()
        self._last_counters: Dict[str, Dict[str, int]] = {}
        self._last_collect_time: float = 0.0
        self._port_recent_deltas: Dict[int, Dict[str, int]] = {}
        self._port_blackhole_streaks: Dict[int, int] = {}
        self._collect_seq: int = 0
        self._port_last_blackhole_seq: Dict[int, int] = {}
        init_traffic_db(self.db_path)

    def collect_cycle(
        self,
        ports: Optional[List[int]] = None,
        tunnel_ifaces: Optional[List[str]] = None,
        haproxy_sock: str = "/run/haproxy/admin.sock",
        port_range_map: Optional[Dict[int, int]] = None,
        port_method_map: Optional[Dict[int, str]] = None,
        xhttp_stats: Optional[Dict[str, Dict[str, int]]] = None,
        port_tunnel_map: Optional[Dict[int, str]] = None
    ) -> Dict[str, Any]:
        """
        Executes one collection cycle:
        1. Reads current raw counters from HAProxy, NFTables, /proc/net/dev, and L7 XHTTP relays.
        2. Calculates delta bytes and tunnel encapsulation overhead for each entity source since the previous cycle.
        3. Upserts deltas into SQLite traffic_hourly table.
        Returns a summary dictionary of recorded deltas.
        """
        now = time.time()
        hour_start = int(now // 3600) * 3600

        # Sample raw counters
        raw_haproxy = read_haproxy_port_stats(haproxy_sock)
        raw_nft = read_nftables_port_stats()
        raw_net_dev = read_proc_net_dev()
        raw_xhttp = xhttp_stats if xhttp_stats is not None else read_xhttp_tunnel_stats()

        deltas: Dict[Tuple[str, str], Dict[str, int]] = {}

        def _record_delta(etype: str, eid: str, rx_d: int, tx_d: int, ovh_d: int = 0) -> None:
            if rx_d <= 0 and tx_d <= 0 and ovh_d <= 0:
                return
            ekey = (etype, str(eid))
            if ekey not in deltas:
                deltas[ekey] = {"rx": 0, "tx": 0, "ovh": 0}
            deltas[ekey]["rx"] += max(0, rx_d)
            deltas[ekey]["tx"] += max(0, tx_d)
            deltas[ekey]["ovh"] += max(0, ovh_d)

        def _compute_counter_deltas(key: str, stats: Dict[str, Any]) -> Tuple[int, int, int, int]:
            rx_val = int(stats.get("rx_bytes") or 0)
            tx_val = int(stats.get("tx_bytes") or 0)
            rx_pkts = int(stats.get("rx_packets") or 0)
            tx_pkts = int(stats.get("tx_packets") or 0)
            prev = self._last_counters.get(key)
            if prev is None:
                rx_d = tx_d = rx_pd = tx_pd = 0
            else:
                rx_d = rx_val - prev["rx_bytes"] if rx_val >= prev["rx_bytes"] else rx_val
                tx_d = tx_val - prev["tx_bytes"] if tx_val >= prev["tx_bytes"] else tx_val
                prev_rp = int(prev.get("rx_packets") or 0)
                prev_tp = int(prev.get("tx_packets") or 0)
                rx_pd = rx_pkts - prev_rp if rx_pkts >= prev_rp else rx_pkts
                tx_pd = tx_pkts - prev_tp if tx_pkts >= prev_tp else tx_pkts
            self._last_counters[key] = {
                "rx_bytes": rx_val,
                "tx_bytes": tx_val,
                "rx_packets": rx_pkts,
                "tx_packets": tx_pkts,
            }
            return rx_d, tx_d, rx_pd, tx_pd

        with self.lock:
            # 1. Process Ports (HAProxy source - Direct IPv6 Relay)
            for port, stats in raw_haproxy.items():
                if ports is not None and port not in ports:
                    continue
                rx_delta, tx_delta, _, _ = _compute_counter_deltas(f"port:{port}:haproxy", stats)

                _record_delta("port", str(port), rx_delta, tx_delta)
                _record_delta("port_path", f"{port}:haproxy", rx_delta, tx_delta)
                _record_delta("method", "haproxy", rx_delta, tx_delta)
                _record_delta("tunnel_type", "direct_ipv6", rx_delta, tx_delta)

            # 2. Process Ports (NFTables source - Kernel Tunnel DNAT)
            for raw_port, stats in raw_nft.items():
                target_port = (port_range_map or {}).get(raw_port, raw_port)
                if ports is not None and target_port not in ports and raw_port not in ports:
                    continue
                rx_delta, tx_delta, rx_pkt_delta, tx_pkt_delta = _compute_counter_deltas(f"port:{raw_port}:nftables", stats)

                iface = (port_tunnel_map or {}).get(target_port) or (port_tunnel_map or {}).get(raw_port) or ""
                ovh_per_pkt = get_tunnel_overhead_bytes_per_packet(iface)
                ovh_delta = (rx_pkt_delta + tx_pkt_delta) * ovh_per_pkt

                nft_method = (port_method_map or {}).get(target_port) or (port_method_map or {}).get(raw_port) or "nftables"
                if nft_method not in ("nftables", "nftables_dsr", "nftables_dsr_relay", "nftables_dsr_synack", "nftables_dsr_direct"):
                    nft_method = "nftables"
                _record_delta("port", str(target_port), rx_delta, tx_delta, ovh_delta)
                _record_delta("port_path", f"{target_port}:{nft_method}", rx_delta, tx_delta, ovh_delta)
                _record_delta("method", nft_method, rx_delta, tx_delta, ovh_delta)
                _record_delta("tunnel_type", "tunnel_dnat", rx_delta, tx_delta, ovh_delta)

            # Resolve shared interface classifiers once for sections 3 and 3b (zero duplication)
            try:
                from core.system_info import is_ignored_interface as _is_ign_if, is_virtual_tunnel_interface as _is_vt_if
            except Exception:
                def _is_ign_if(name: str) -> bool:
                    ln = (name or "").lower().strip()
                    return (
                        not ln
                        or ln in ("lo", "gre0", "gretap0", "erspan0", "tunl0", "sit0", "ip6tnl0", "ip6gre0", "ip6erspan0", "dummy0", "teql0")
                        or bool(re.match(r"^bpftun\d+p$", ln))
                        or ln.startswith(("docker", "veth", "virbr", "br-"))
                    )
                def _is_vt_if(name: str) -> bool:
                    ln = (name or "").lower().strip()
                    return bool(re.match(r"^bh\d+$", ln)) or ln.startswith((
                        "gre", "ipip", "tunl", "awg", "wg", "ftcp", "sit", "ip6tnl", "ip6gre",
                        "gnv", "vxlan", "tun", "tap", "backhaul", "esp", "xfrm",
                        "tcptun", "udptun", "bpftun", "nonet", "dcvip",
                    ))

            # 3. Process Tunnels from /proc/net/dev
            for iface, stats in raw_net_dev.items():
                if tunnel_ifaces is not None and iface not in tunnel_ifaces:
                    continue
                if tunnel_ifaces is None:
                    if _is_ign_if(iface) or not _is_vt_if(iface):
                        continue
                    if os.path.exists(f"/sys/class/net/{iface}/device"):
                        continue

                rx_delta, tx_delta, rx_pkt_delta, tx_pkt_delta = _compute_counter_deltas(f"tunnel:{iface}", stats)
                ovh_per_pkt = get_tunnel_overhead_bytes_per_packet(iface)
                ovh_delta = (rx_pkt_delta + tx_pkt_delta) * ovh_per_pkt

                _record_delta("tunnel", iface, rx_delta, tx_delta, ovh_delta)
                ttype = classify_tunnel_type(iface)
                _record_delta("tunnel_type", ttype, rx_delta, tx_delta, ovh_delta)

            # 3b. Process Total Server Physical NICs from /proc/net/dev (zero double-counting with virtual tunnels)
            srv_rx_d = 0
            srv_tx_d = 0
            for iface, stats in raw_net_dev.items():
                if _is_ign_if(iface) or _is_vt_if(iface):
                    continue
                rx_d, tx_d, _, _ = _compute_counter_deltas(f"server_nic:{iface}", stats)
                srv_rx_d += rx_d
                srv_tx_d += tx_d
            _record_delta("server", "total", srv_rx_d, srv_tx_d)

            # 4. Process L7 XHTTP-SPLIT relays (upload -> rx_bytes, download -> tx_bytes)
            for iface, stats in (raw_xhttp or {}).items():
                if tunnel_ifaces is not None and iface not in tunnel_ifaces:
                    continue
                rx_delta, tx_delta, _, _ = _compute_counter_deltas(f"tunnel:{iface}", stats)
                _record_delta("tunnel", iface, rx_delta, tx_delta)
                _record_delta("tunnel_type", "xhttp_split", rx_delta, tx_delta)

            self._last_collect_time = now
            self._collect_seq += 1

            # Record per-port combined delta for traffic anomaly and blackhole detection
            seen_ports = set()
            for (etype, eid), d in deltas.items():
                if etype == "port":
                    try:
                        p_int = int(eid)
                        seen_ports.add(p_int)
                        self._port_recent_deltas[p_int] = {
                            "rx": d["rx"],
                            "tx": d["tx"],
                            "seq": self._collect_seq,
                        }
                    except ValueError:
                        pass

            # Ensure silent/idle ports are explicitly zeroed so stale deltas never persist
            tracked_ports = set(self._port_recent_deltas.keys())
            if ports is not None:
                tracked_ports.update(ports)
            for p_int in tracked_ports:
                if p_int not in seen_ports:
                    self._port_recent_deltas[p_int] = {
                        "rx": 0,
                        "tx": 0,
                        "seq": self._collect_seq,
                    }

        # Upsert deltas into SQLite
        recorded_count = 0
        if deltas:
            try:
                conn = sqlite3.connect(self.db_path, timeout=5.0)
                try:
                    cursor = conn.cursor()
                    for (etype, eid), d in deltas.items():
                        rx_val = d["rx"]
                        tx_val = d["tx"]
                        ovh_val = d["ovh"]
                        total_val = rx_val + tx_val
                        if total_val <= 0 and ovh_val <= 0:
                            continue
                        cursor.execute("""
                            INSERT INTO traffic_hourly (entity_type, entity_id, period_start, rx_bytes, tx_bytes, total_bytes, overhead_bytes)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(entity_type, entity_id, period_start) DO UPDATE SET
                                rx_bytes = rx_bytes + excluded.rx_bytes,
                                tx_bytes = tx_bytes + excluded.tx_bytes,
                                total_bytes = total_bytes + excluded.total_bytes,
                                overhead_bytes = COALESCE(overhead_bytes, 0) + excluded.overhead_bytes;
                        """, (etype, eid, hour_start, rx_val, tx_val, total_val, ovh_val))
                        recorded_count += 1
                    conn.commit()
                finally:
                    conn.close()
            except Exception as e:
                print(f"[WARN] Failed to write traffic deltas to SQLite: {e}", file=sys.stderr)

        return {
            "timestamp": now,
            "period_start": hour_start,
            "entities_updated": recorded_count,
            "deltas": {
                f"{k[0]}:{k[1]}": (
                    {"rx": v["rx"], "tx": v["tx"], "ovh": v["ovh"]}
                    if v.get("ovh", 0) > 0
                    else {"rx": v["rx"], "tx": v["tx"]}
                )
                for k, v in deltas.items()
            },
        }

    def reset_port_blackhole(self, port: int) -> None:
        """Clears cached traffic delta and blackhole streak for a port after a priority switch."""
        with self.lock:
            self._port_recent_deltas.pop(port, None)
            self._port_blackhole_streaks.pop(port, None)
            self._port_last_blackhole_seq.pop(port, None)

    def check_traffic_blackhole(
        self,
        port: int,
        min_rx_bytes: int = 20480,
        max_tx_ratio: float = 0.01,
        min_consecutive_cycles: int = 2
    ) -> Tuple[bool, str]:
        """
        Detects whether an active port is suffering an asymmetric traffic blackhole:
        Client data is arriving (RX >= min_rx_bytes), but server is returning 0 or < 1% bytes.
        Deduplicates repeated checks against the same collection cycle sequence number.
        Returns (is_blackhole: bool, reason: str).
        """
        with self.lock:
            pdata = self._port_recent_deltas.get(port)
            if not pdata:
                return False, ""
            rx = pdata.get("rx", 0)
            tx = pdata.get("tx", 0)
            seq = pdata.get("seq")

            # Prevent rapid engine loops from re-counting the same traffic collection sample
            if seq is not None and self._port_last_blackhole_seq.get(port) == seq:
                streak = self._port_blackhole_streaks.get(port, 0)
                if streak >= min_consecutive_cycles and rx >= min_rx_bytes and (tx == 0 or tx < (rx * max_tx_ratio)):
                    return True, f"Traffic blackhole on port {port}: {rx} bytes RX, {tx} bytes TX across {streak} cycles"
                return False, ""

            if seq is not None:
                self._port_last_blackhole_seq[port] = seq

            # Cold-start / low traffic guard: if RX < min_rx_bytes, not enough traffic to evaluate
            if rx < min_rx_bytes:
                self._port_blackhole_streaks[port] = 0
                return False, ""

            # Check asymmetric condition: RX high but TX <= max_tx_ratio * RX
            if tx == 0 or tx < (rx * max_tx_ratio):
                self._port_blackhole_streaks[port] = self._port_blackhole_streaks.get(port, 0) + 1
                if self._port_blackhole_streaks[port] >= min_consecutive_cycles:
                    return True, f"Traffic blackhole on port {port}: {rx} bytes RX, {tx} bytes TX across {self._port_blackhole_streaks[port]} cycles"
            else:
                self._port_blackhole_streaks[port] = 0

            return False, ""


def _ensure_traffic_columns(conn: sqlite3.Connection) -> None:
    """Idempotently adds overhead columns to legacy SQLite databases on demand."""
    cur = conn.cursor()
    for ddl in (
        "ALTER TABLE traffic_hourly ADD COLUMN overhead_bytes INTEGER DEFAULT 0;",
        "ALTER TABLE traffic_resets ADD COLUMN reset_offset_overhead INTEGER DEFAULT 0;",
    ):
        try:
            cur.execute(ddl)
        except Exception:
            pass
    conn.commit()


def get_traffic_resets(db_path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """Returns a map of { 'entity_type:entity_id': {'reset_timestamp': float, 'offset_rx': int, 'offset_tx': int, 'offset_overhead': int} }."""
    path = db_path or get_traffic_db_path()
    resets: Dict[str, Dict[str, Any]] = {}
    if not os.path.exists(path):
        return resets
    try:
        conn = sqlite3.connect(path, timeout=5.0)
        try:
            cursor = conn.cursor()
            try:
                cursor.execute("SELECT entity_type, entity_id, reset_timestamp, reset_offset_rx, reset_offset_tx, COALESCE(reset_offset_overhead, 0) FROM traffic_resets;")
            except sqlite3.OperationalError:
                _ensure_traffic_columns(conn)
                cursor.execute("SELECT entity_type, entity_id, reset_timestamp, reset_offset_rx, reset_offset_tx, COALESCE(reset_offset_overhead, 0) FROM traffic_resets;")
            for etype, eid, r_ts, off_rx, off_tx, off_ovh in cursor.fetchall():
                resets[f"{etype}:{eid}"] = {
                    "reset_timestamp": float(r_ts or 0.0),
                    "offset_rx": int(off_rx or 0),
                    "offset_tx": int(off_tx or 0),
                    "offset_overhead": int(off_ovh or 0),
                }
        finally:
            conn.close()
    except Exception:
        pass
    return resets


def _normalize_traffic_entity_id(entity_type: str, entity_id: str) -> str:
    """Resolves port-range strings (e.g. '8000-9000') and exclusion labels ('!={...}') to canonical DB port IDs."""
    clean_id = entity_id.strip() if entity_id else ""
    if entity_type == "port" and clean_id and clean_id.lower() != "all":
        if clean_id.startswith("!="):
            return "1"
        if "-" in clean_id:
            start_part = clean_id.split("-")[0].strip()
            if start_part.isdigit():
                return start_part
    return clean_id


def reset_traffic_counter(
    entity_type: str,
    entity_id: str,
    wipe_history: bool = False,
    db_path: Optional[str] = None
) -> Dict[str, Any]:
    """
    Resets traffic counter for a port or tunnel.
    - Default (wipe_history=False): Stores current total usage as a baseline offset.
      Current cycle usage drops to 0, while historical analytical charts remain intact.
    - Wipe history (wipe_history=True): Sets reset_timestamp AND deletes records from traffic_hourly.
    Supports entity_id = 'all' to reset all entities of that type.
    """
    path = db_path or get_traffic_db_path()
    init_traffic_db(path)
    now = time.time()

    clean_type = entity_type.strip().lower()
    clean_id = _normalize_traffic_entity_id(clean_type, entity_id)

    try:
        conn = sqlite3.connect(path, timeout=5.0)
        try:
            cursor = conn.cursor()

            if clean_id.lower() == "all" or clean_type == "all":
                if clean_type == "all":
                    cursor.execute("SELECT sum(rx_bytes), sum(tx_bytes), sum(COALESCE(overhead_bytes, 0)) FROM traffic_hourly;")
                    row = cursor.fetchone()
                    tot_rx = int(row[0] or 0) if row else 0
                    tot_tx = int(row[1] or 0) if row else 0
                    tot_ovh = int(row[2] or 0) if row else 0

                    cursor.execute("DELETE FROM traffic_resets;")
                    if wipe_history:
                        cursor.execute("DELETE FROM traffic_hourly;")
                        cursor.execute("""
                            INSERT INTO traffic_resets (entity_type, entity_id, reset_timestamp, reset_offset_rx, reset_offset_tx, reset_offset_overhead)
                            VALUES ('all', 'all', ?, 0, 0, 0);
                        """, (now,))
                    else:
                        cursor.execute("""
                            INSERT INTO traffic_resets (entity_type, entity_id, reset_timestamp, reset_offset_rx, reset_offset_tx, reset_offset_overhead)
                            VALUES ('all', 'all', ?, ?, ?, ?);
                        """, (now, tot_rx, tot_tx, tot_ovh))
                        # Record individual baseline offsets so single entity queries remain accurate
                        cursor.execute("SELECT entity_type, entity_id, sum(rx_bytes), sum(tx_bytes), sum(COALESCE(overhead_bytes, 0)) FROM traffic_hourly GROUP BY entity_type, entity_id;")
                        for et, ei, erx, etx, eovh in cursor.fetchall():
                            cursor.execute("""
                                INSERT INTO traffic_resets (entity_type, entity_id, reset_timestamp, reset_offset_rx, reset_offset_tx, reset_offset_overhead)
                                VALUES (?, ?, ?, ?, ?, ?)
                                ON CONFLICT(entity_type, entity_id) DO UPDATE SET
                                    reset_timestamp = excluded.reset_timestamp,
                                    reset_offset_rx = excluded.reset_offset_rx,
                                    reset_offset_tx = excluded.reset_offset_tx,
                                    reset_offset_overhead = excluded.reset_offset_overhead;
                            """, (et, ei, now, int(erx or 0), int(etx or 0), int(eovh or 0)))
                else:
                    cursor.execute("SELECT sum(rx_bytes), sum(tx_bytes), sum(COALESCE(overhead_bytes, 0)) FROM traffic_hourly WHERE entity_type = ?;", (clean_type,))
                    row = cursor.fetchone()
                    tot_rx = int(row[0] or 0) if row else 0
                    tot_tx = int(row[1] or 0) if row else 0
                    tot_ovh = int(row[2] or 0) if row else 0

                    cursor.execute("DELETE FROM traffic_resets WHERE entity_type = ?;", (clean_type,))
                    if wipe_history:
                        cursor.execute("DELETE FROM traffic_hourly WHERE entity_type = ?;", (clean_type,))
                        cursor.execute("""
                            INSERT INTO traffic_resets (entity_type, entity_id, reset_timestamp, reset_offset_rx, reset_offset_tx, reset_offset_overhead)
                            VALUES (?, 'all', ?, 0, 0, 0);
                        """, (clean_type, now))
                    else:
                        cursor.execute("""
                            INSERT INTO traffic_resets (entity_type, entity_id, reset_timestamp, reset_offset_rx, reset_offset_tx, reset_offset_overhead)
                            VALUES (?, 'all', ?, ?, ?, ?);
                        """, (clean_type, now, tot_rx, tot_tx, tot_ovh))
                        cursor.execute("SELECT entity_id, sum(rx_bytes), sum(tx_bytes), sum(COALESCE(overhead_bytes, 0)) FROM traffic_hourly WHERE entity_type = ? GROUP BY entity_id;", (clean_type,))
                        for ei, erx, etx, eovh in cursor.fetchall():
                            cursor.execute("""
                                INSERT INTO traffic_resets (entity_type, entity_id, reset_timestamp, reset_offset_rx, reset_offset_tx, reset_offset_overhead)
                                VALUES (?, ?, ?, ?, ?, ?)
                                ON CONFLICT(entity_type, entity_id) DO UPDATE SET
                                    reset_timestamp = excluded.reset_timestamp,
                                    reset_offset_rx = excluded.reset_offset_rx,
                                    reset_offset_tx = excluded.reset_offset_tx,
                                    reset_offset_overhead = excluded.reset_offset_overhead;
                            """, (clean_type, ei, now, int(erx or 0), int(etx or 0), int(eovh or 0)))
            else:
                cursor.execute("SELECT sum(rx_bytes), sum(tx_bytes), sum(COALESCE(overhead_bytes, 0)) FROM traffic_hourly WHERE entity_type = ? AND entity_id = ?;", (clean_type, clean_id))
                row = cursor.fetchone()
                tot_rx = int(row[0] or 0) if row else 0
                tot_tx = int(row[1] or 0) if row else 0
                tot_ovh = int(row[2] or 0) if row else 0
                off_rx = 0 if wipe_history else tot_rx
                off_tx = 0 if wipe_history else tot_tx
                off_ovh = 0 if wipe_history else tot_ovh

                cursor.execute("""
                    INSERT INTO traffic_resets (entity_type, entity_id, reset_timestamp, reset_offset_rx, reset_offset_tx, reset_offset_overhead)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(entity_type, entity_id) DO UPDATE SET
                        reset_timestamp = excluded.reset_timestamp,
                        reset_offset_rx = excluded.reset_offset_rx,
                        reset_offset_tx = excluded.reset_offset_tx,
                        reset_offset_overhead = excluded.reset_offset_overhead;
                """, (clean_type, clean_id, now, off_rx, off_tx, off_ovh))
                if clean_type == "port":
                    cursor.execute("SELECT entity_id, sum(rx_bytes), sum(tx_bytes), sum(COALESCE(overhead_bytes, 0)) FROM traffic_hourly WHERE entity_type = 'port_path' AND entity_id LIKE ? GROUP BY entity_id;", (f"{clean_id}:%",))
                    for sub_eid, s_rx, s_tx, s_ovh in cursor.fetchall():
                        s_off_rx = 0 if wipe_history else int(s_rx or 0)
                        s_off_tx = 0 if wipe_history else int(s_tx or 0)
                        s_off_ovh = 0 if wipe_history else int(s_ovh or 0)
                        cursor.execute("""
                            INSERT INTO traffic_resets (entity_type, entity_id, reset_timestamp, reset_offset_rx, reset_offset_tx, reset_offset_overhead)
                            VALUES ('port_path', ?, ?, ?, ?, ?)
                            ON CONFLICT(entity_type, entity_id) DO UPDATE SET
                                reset_timestamp = excluded.reset_timestamp,
                                reset_offset_rx = excluded.reset_offset_rx,
                                reset_offset_tx = excluded.reset_offset_tx,
                                reset_offset_overhead = excluded.reset_offset_overhead;
                        """, (sub_eid, now, s_off_rx, s_off_tx, s_off_ovh))
                    if wipe_history:
                        cursor.execute("DELETE FROM traffic_hourly WHERE entity_type = 'port_path' AND entity_id LIKE ?;", (f"{clean_id}:%",))

                if wipe_history:
                    cursor.execute("DELETE FROM traffic_hourly WHERE entity_type = ? AND entity_id = ?;", (clean_type, clean_id))

            conn.commit()
            return {
                "success": True,
                "entity_type": clean_type,
                "entity_id": clean_id,
                "reset_timestamp": now,
                "wiped_history": wipe_history
            }
        finally:
            conn.close()
    except Exception as e:
        return {"success": False, "error": str(e)}


def _get_calendar_daily_window(period: str) -> Optional[Tuple[datetime, int, int]]:
    """Returns (start_day_midnight, days_count, cutoff_ts) for calendar-aligned 7d/30d queries."""
    daily_days = 7 if period == "7d" else (30 if period == "30d" else 0)
    if daily_days <= 0:
        return None
    today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    start_day = today_start - timedelta(days=daily_days - 1)
    return start_day, daily_days, int(start_day.timestamp())


def get_traffic_summary(
    period: str = "24h",
    entity_type: Optional[str] = None,
    entity_id: Optional[str] = None,
    db_path: Optional[str] = None,
    align_calendar: bool = False,
) -> Dict[str, Any]:
    """
    Queries traffic summary and per-entity metrics across specified period:
    - '24h': Last 24 hours
    - '7d': Last 7 days
    - '30d': Last 30 days
    - '12m': Last 12 months (365 days)
    Returns:
    - total_rx, total_tx, total_bytes
    - cycle_rx, cycle_tx, cycle_bytes (calculated since reset_timestamp)
    - entities: { entity_key: { rx, tx, total, cycle_total, reset_timestamp } }
    """
    path = db_path or get_traffic_db_path()
    now = time.time()

    period_seconds_map = {
        "24h": 86400,
        "7d": 7 * 86400,
        "30d": 30 * 86400,
        "12m": 365 * 86400
    }
    p_sec = period_seconds_map.get(period, 86400)
    cal_win = _get_calendar_daily_window(period) if align_calendar else None
    cutoff_ts = cal_win[2] if cal_win is not None else int(now - p_sec)

    resets = get_traffic_resets(path)
    global_reset = resets.get("all:all", {})

    summary = {
        "period": period,
        "cutoff_timestamp": cutoff_ts,
        "now_timestamp": now,
        "total_rx": 0,
        "total_tx": 0,
        "total_bytes": 0,
        "cycle_rx": 0,
        "cycle_tx": 0,
        "cycle_bytes": 0,
        "total_overhead_bytes": 0,
        "cycle_overhead_bytes": 0,
        "wire_total_bytes": 0,
        "cycle_wire_bytes": 0,
        "overhead_pct": 0.0,
        "entities": {}
    }

    if not os.path.exists(path):
        return summary

    try:
        conn = sqlite3.connect(path, timeout=5.0)
        try:
            cursor = conn.cursor()

            query = """
                SELECT entity_type, entity_id, period_start, rx_bytes, tx_bytes, total_bytes, COALESCE(overhead_bytes, 0)
                FROM traffic_hourly
                WHERE period_start >= ?
            """
            params: List[Any] = [cutoff_ts]

            clean_etype = entity_type.strip().lower() if entity_type else ""
            clean_eid = _normalize_traffic_entity_id(clean_etype, entity_id or "")
            if clean_etype == "server" and (not clean_eid or clean_eid.lower() == "all"):
                clean_eid = "total"

            if clean_etype and clean_etype != "all":
                query += " AND entity_type = ?"
                params.append(clean_etype)
            else:
                # When all entities requested, limit main summary query to 'port' and 'tunnel' so we don't double count sub-rollups
                query += " AND entity_type IN ('port', 'tunnel')"

            if clean_eid and clean_eid.lower() != "all":
                query += " AND entity_id = ?"
                params.append(clean_eid)

            query += " ORDER BY period_start ASC;"

            try:
                cursor.execute(query, params)
            except sqlite3.OperationalError:
                _ensure_traffic_columns(conn)
                cursor.execute(query, params)
            rows = cursor.fetchall()

            summary["total_port_rx"] = 0
            summary["total_port_tx"] = 0
            summary["total_port_bytes"] = 0
            summary["total_port_overhead_bytes"] = 0
            summary["total_tunnel_rx"] = 0
            summary["total_tunnel_tx"] = 0
            summary["total_tunnel_bytes"] = 0
            summary["total_tunnel_overhead_bytes"] = 0

            for etype, eid, p_start, rx, tx, tot, ovh in rows:
                ovh = int(ovh or 0)
                key = f"{etype}:{eid}"

                if key not in summary["entities"]:
                    e_reset_info = resets.get(key, resets.get(f"{etype}:all", global_reset))
                    r_ts = e_reset_info.get("reset_timestamp", 0.0) if isinstance(e_reset_info, dict) else float(e_reset_info or 0.0)
                    off_rx = e_reset_info.get("offset_rx", 0) if isinstance(e_reset_info, dict) else 0
                    off_tx = e_reset_info.get("offset_tx", 0) if isinstance(e_reset_info, dict) else 0
                    off_ovh = e_reset_info.get("offset_overhead", 0) if isinstance(e_reset_info, dict) else 0

                    summary["entities"][key] = {
                        "entity_type": etype,
                        "entity_id": eid,
                        "rx_bytes": 0,
                        "tx_bytes": 0,
                        "total_bytes": 0,
                        "overhead_bytes": 0,
                        "cycle_rx": 0,
                        "cycle_tx": 0,
                        "cycle_bytes": 0,
                        "cycle_total": 0,
                        "cycle_overhead_bytes": 0,
                        "wire_total_bytes": 0,
                        "cycle_wire_bytes": 0,
                        "overhead_pct": 0.0,
                        "reset_timestamp": r_ts,
                        "_offset_rx": off_rx,
                        "_offset_tx": off_tx,
                        "_offset_overhead": off_ovh,
                    }

                e_entry = summary["entities"][key]
                e_entry["rx_bytes"] += rx
                e_entry["tx_bytes"] += tx
                e_entry["total_bytes"] += tot
                e_entry["overhead_bytes"] += ovh

                summary["total_rx"] += rx
                summary["total_tx"] += tx
                summary["total_bytes"] += tot

                if etype == "port":
                    summary["total_port_rx"] += rx
                    summary["total_port_tx"] += tx
                    summary["total_port_bytes"] += tot
                    summary["total_port_overhead_bytes"] += ovh
                elif etype == "tunnel":
                    summary["total_tunnel_rx"] += rx
                    summary["total_tunnel_tx"] += tx
                    summary["total_tunnel_bytes"] += tot
                    summary["total_tunnel_overhead_bytes"] += ovh

            tunnel_cycle_overhead = 0
            port_cycle_overhead = 0

            # Compute cycle values after all bucket rows are aggregated
            for key, e_entry in summary["entities"].items():
                c_rx = max(0, e_entry["rx_bytes"] - e_entry["_offset_rx"])
                c_tx = max(0, e_entry["tx_bytes"] - e_entry["_offset_tx"])
                c_ovh = max(0, e_entry["overhead_bytes"] - e_entry["_offset_overhead"])
                e_entry["cycle_rx"] = c_rx
                e_entry["cycle_tx"] = c_tx
                e_entry["cycle_bytes"] = c_rx + c_tx
                e_entry["cycle_total"] = c_rx + c_tx
                e_entry["cycle_overhead_bytes"] = c_ovh
                e_entry["wire_total_bytes"] = e_entry["total_bytes"] + e_entry["overhead_bytes"]
                e_entry["cycle_wire_bytes"] = e_entry["cycle_bytes"] + c_ovh
                e_entry["overhead_pct"] = round((e_entry["overhead_bytes"] / e_entry["total_bytes"]) * 100.0, 1) if e_entry["total_bytes"] > 0 else 0.0
                del e_entry["_offset_rx"]
                del e_entry["_offset_tx"]
                del e_entry["_offset_overhead"]

                summary["cycle_rx"] += c_rx
                summary["cycle_tx"] += c_tx
                summary["cycle_bytes"] += (c_rx + c_tx)

                if e_entry["entity_type"] == "tunnel":
                    tunnel_cycle_overhead += c_ovh
                elif e_entry["entity_type"] == "port":
                    port_cycle_overhead += c_ovh

            # Populate convenience lookup dictionaries for ports and tunnels
            summary["ports"] = {}
            summary["tunnels"] = {}
            for key, e_entry in summary["entities"].items():
                if e_entry["entity_type"] == "port":
                    summary["ports"][e_entry["entity_id"]] = e_entry
                elif e_entry["entity_type"] == "tunnel":
                    summary["tunnels"][e_entry["entity_id"]] = e_entry

            # If a specific entity was requested, reflect that entity's stats directly in top-level fields
            if clean_etype and clean_eid and clean_eid.lower() != "all":
                target_key = f"{clean_etype}:{clean_eid}"
                ent = summary["entities"].get(target_key)
                if ent:
                    summary["cycle_rx"] = ent["cycle_rx"]
                    summary["cycle_tx"] = ent["cycle_tx"]
                    summary["cycle_bytes"] = ent["cycle_bytes"]
                    summary["cycle_total"] = ent["cycle_bytes"]
                    summary["total_rx"] = ent["rx_bytes"]
                    summary["total_tx"] = ent["tx_bytes"]
                    summary["total_bytes"] = ent["total_bytes"]
                    summary["total_overhead_bytes"] = ent["overhead_bytes"]
                    summary["cycle_overhead_bytes"] = ent["cycle_overhead_bytes"]
                    summary["wire_total_bytes"] = ent["wire_total_bytes"]
                    summary["cycle_wire_bytes"] = ent["cycle_wire_bytes"]
                    summary["overhead_pct"] = ent["overhead_pct"]
                    summary["reset_timestamp"] = ent.get("reset_timestamp", 0.0)
            else:
                summary["cycle_total"] = summary["cycle_bytes"]
                summary["reset_timestamp"] = global_reset.get("reset_timestamp", 0.0) if isinstance(global_reset, dict) else float(global_reset or 0.0)
                if clean_etype and clean_etype not in ("all", "port", "tunnel"):
                    # Aggregate directly across matched non-port/non-tunnel entity types (e.g. 'method', 'tunnel_type')
                    summary["total_overhead_bytes"] = sum(int(e.get("overhead_bytes") or 0) for e in summary["entities"].values())
                    summary["cycle_overhead_bytes"] = sum(int(e.get("cycle_overhead_bytes") or 0) for e in summary["entities"].values())
                    base_for_pct = summary["total_bytes"]
                else:
                    # Prefer tunnel overhead over port overhead on global view to prevent double counting
                    summary["total_overhead_bytes"] = (
                        summary["total_tunnel_overhead_bytes"]
                        if summary["total_tunnel_overhead_bytes"] > 0
                        else summary["total_port_overhead_bytes"]
                    )
                    summary["cycle_overhead_bytes"] = (
                        tunnel_cycle_overhead
                        if tunnel_cycle_overhead > 0
                        else port_cycle_overhead
                    )
                    base_for_pct = (
                        summary["total_tunnel_bytes"]
                        if summary["total_tunnel_overhead_bytes"] > 0
                        else (summary["total_port_bytes"] or summary["total_bytes"])
                    )
                summary["wire_total_bytes"] = summary["total_bytes"] + summary["total_overhead_bytes"]
                summary["cycle_wire_bytes"] = summary["cycle_bytes"] + summary["cycle_overhead_bytes"]
                summary["overhead_pct"] = round((summary["total_overhead_bytes"] / base_for_pct) * 100.0, 1) if base_for_pct > 0 else 0.0

            # 1. Path breakdown for a specific port (HAProxy vs NFTables)
            if clean_etype == "port" and clean_eid and clean_eid != "all":
                cursor.execute("""
                    SELECT entity_id, sum(rx_bytes), sum(tx_bytes), sum(total_bytes), sum(COALESCE(overhead_bytes, 0))
                    FROM traffic_hourly
                    WHERE entity_type = 'port_path' AND entity_id LIKE ? AND period_start >= ?
                    GROUP BY entity_id;
                """, (f"{clean_eid}:%", cutoff_ts))
                p_tot_sum = summary["total_bytes"]
                path_list = []
                method_labels = {
                    "haproxy": "Direct IPv6 (HAProxy Relay)",
                    "nftables": "Kernel Tunnel DNAT (NFTables)",
                    "nftables_dsr": "NFTables DSR (Upload-Only)",
                    "nftables_dsr_relay": "NFTables DSR Relay (Spoof)",
                    "nftables_dsr_synack": "NFTables DSR (SYN-ACK · Iran)",
                    "nftables_dsr_direct": "NFTables DSR (Direct · Outside)",
                }
                for peid, prx, ptx, ptot, povh in cursor.fetchall():
                    sub_key = peid.split(":", 1)[1] if ":" in peid else peid
                    lbl = method_labels.get(sub_key, sub_key)
                    ptot_int = int(ptot or 0)
                    povh_int = int(povh or 0)
                    pct = round((float(ptot_int) / p_tot_sum * 100.0), 1) if p_tot_sum > 0 else 0.0
                    ovh_pct = round((float(povh_int) / ptot_int * 100.0), 1) if ptot_int > 0 else 0.0
                    path_list.append({
                        "key": sub_key,
                        "label": lbl,
                        "rx_bytes": int(prx or 0),
                        "tx_bytes": int(ptx or 0),
                        "total_bytes": ptot_int,
                        "overhead_bytes": povh_int,
                        "overhead_pct": ovh_pct,
                        "percentage": pct
                    })
                summary["path_breakdown"] = path_list

            # 2. Global Breakdown by Forwarding Method & Tunnel Type
            elif not clean_etype or clean_etype == "all":
                type_breakdown = []
                port_sum = sum(e["total_bytes"] for k, e in summary["entities"].items() if e["entity_type"] == "port")
                cursor.execute("""
                    SELECT entity_id, sum(rx_bytes), sum(tx_bytes), sum(total_bytes), sum(COALESCE(overhead_bytes, 0))
                    FROM traffic_hourly
                    WHERE entity_type = 'method' AND period_start >= ?
                    GROUP BY entity_id;
                """, (cutoff_ts,))
                global_method_labels = {
                    "haproxy": "Direct IPv6 Relay (HAProxy)",
                    "nftables": "Kernel Tunnel DNAT (NFTables)",
                    "nftables_dsr": "NFTables DSR (Upload-Only)",
                    "nftables_dsr_relay": "NFTables DSR Relay (Spoof)",
                    "nftables_dsr_synack": "NFTables DSR (SYN-ACK · Iran)",
                    "nftables_dsr_direct": "NFTables DSR (Direct · Outside)",
                }
                for meid, mrx, mtx, mtot, movh in cursor.fetchall():
                    lbl = global_method_labels.get(meid, meid)
                    mtot_int = int(mtot or 0)
                    movh_int = int(movh or 0)
                    pct = round((float(mtot_int) / port_sum * 100.0), 1) if port_sum > 0 else 0.0
                    ovh_pct = round((float(movh_int) / mtot_int * 100.0), 1) if mtot_int > 0 else 0.0
                    type_breakdown.append({
                        "key": f"method:{meid}",
                        "label": lbl,
                        "rx_bytes": int(mrx or 0),
                        "tx_bytes": int(mtx or 0),
                        "total_bytes": mtot_int,
                        "overhead_bytes": movh_int,
                        "overhead_pct": ovh_pct,
                        "percentage": pct
                    })

                cursor.execute("""
                    SELECT entity_id, sum(rx_bytes), sum(tx_bytes), sum(total_bytes), sum(COALESCE(overhead_bytes, 0))
                    FROM traffic_hourly
                    WHERE entity_type = 'tunnel_type' AND entity_id NOT IN ('direct_ipv6', 'tunnel_dnat') AND period_start >= ?
                    GROUP BY entity_id;
                """, (cutoff_ts,))
                tunnel_sum = sum(e["total_bytes"] for k, e in summary["entities"].items() if e["entity_type"] == "tunnel")
                for teid, trx, ttx, ttot, tovh in cursor.fetchall():
                    lbl = TUNNEL_TYPE_LABELS.get(teid, f"Tunnel ({teid})")
                    ttot_int = int(ttot or 0)
                    tovh_int = int(tovh or 0)
                    pct = round((float(ttot_int) / tunnel_sum * 100.0), 1) if tunnel_sum > 0 else 0.0
                    ovh_pct = round((float(tovh_int) / ttot_int * 100.0), 1) if ttot_int > 0 else 0.0
                    type_breakdown.append({
                        "key": f"tunnel_type:{teid}",
                        "label": lbl,
                        "rx_bytes": int(trx or 0),
                        "tx_bytes": int(ttx or 0),
                        "total_bytes": ttot_int,
                        "overhead_bytes": tovh_int,
                        "overhead_pct": ovh_pct,
                        "percentage": pct
                    })
                summary["type_breakdown"] = type_breakdown

            # 3. Always attach lightweight physical-NIC server summary on global 'all' view
            if not clean_etype or clean_etype == "all":
                cursor.execute("""
                    SELECT COALESCE(sum(rx_bytes), 0), COALESCE(sum(tx_bytes), 0), COALESCE(sum(total_bytes), 0)
                    FROM traffic_hourly
                    WHERE entity_type = 'server' AND entity_id = 'total' AND period_start >= ?;
                """, (cutoff_ts,))
                s_row = cursor.fetchone() or (0, 0, 0)
                s_rx, s_tx, s_tot = int(s_row[0] or 0), int(s_row[1] or 0), int(s_row[2] or 0)
                summary["server_summary"] = {
                    "rx_bytes": s_rx,
                    "tx_bytes": s_tx,
                    "total_bytes": s_tot,
                }

        finally:
            conn.close()
    except Exception as e:
        print(f"[WARN] Failed to query traffic summary: {e}", file=sys.stderr)

    return summary


def _fill_daily_timeseries_gaps(
    rows: List[Dict[str, Any]],
    start_day: datetime,
    days: int,
) -> List[Dict[str, Any]]:
    """Pads missing calendar days in a 7d/30d daily timeseries with zero-byte buckets."""
    by_label = {str(r.get("label") or ""): r for r in rows if r.get("label")}
    filled: List[Dict[str, Any]] = []
    for i in range(days):
        day_dt = start_day + timedelta(days=i)
        day_label = day_dt.strftime("%Y-%m-%d")
        existing = by_label.get(day_label)
        if existing is not None:
            filled.append(existing)
        else:
            filled.append({
                "label": day_label,
                "period": day_label,
                "timestamp": int(day_dt.timestamp()),
                "rx_bytes": 0,
                "tx_bytes": 0,
                "total_bytes": 0,
                "overhead_bytes": 0,
                "wire_total_bytes": 0,
            })
    return filled


def get_traffic_timeseries(
    period: str = "24h",
    entity_type: Optional[str] = None,
    entity_id: Optional[str] = None,
    db_path: Optional[str] = None,
    fill_gaps: bool = False,
) -> List[Dict[str, Any]]:
    """
    Returns grouped time-series buckets for interactive charts:
    - '24h': 24 hourly buckets
    - '7d' / '30d': Daily buckets (strftime %Y-%m-%d), optionally zero-filled via fill_gaps=True
    - '12m': Monthly buckets (strftime %Y-%m)
    """
    path = db_path or get_traffic_db_path()
    now = time.time()

    period_seconds_map = {
        "24h": 86400,
        "7d": 7 * 86400,
        "30d": 30 * 86400,
        "12m": 365 * 86400
    }
    p_sec = period_seconds_map.get(period, 86400)

    cal_win = _get_calendar_daily_window(period) if fill_gaps else None
    fill_daily = cal_win is not None
    start_day: Optional[datetime] = None
    daily_days = 0
    if cal_win is not None:
        start_day, daily_days, cutoff_ts = cal_win
    else:
        cutoff_ts = int(now - p_sec)

    timeseries: List[Dict[str, Any]] = []
    if not os.path.exists(path):
        if fill_daily and start_day is not None:
            return _fill_daily_timeseries_gaps(timeseries, start_day, daily_days)
        return timeseries

    try:
        conn = sqlite3.connect(path, timeout=5.0)
        try:
            cursor = conn.cursor()

            # Choose grouping bucket by period
            if period == "24h":
                group_fmt = "%Y-%m-%d %H:00"
            elif period in ("7d", "30d"):
                group_fmt = "%Y-%m-%d"
            else:  # 12m
                group_fmt = "%Y-%m"

            # Group SQLite buckets in host localtime (Asia/Tehran on managed relays) so day/hour rollups match panel display
            query = f"""
                SELECT
                    strftime('{group_fmt}', period_start, 'unixepoch', 'localtime') AS bucket_label,
                    min(period_start) AS bucket_start,
                    sum(rx_bytes) AS rx,
                    sum(tx_bytes) AS tx,
                    sum(total_bytes) AS tot,
                    sum(COALESCE(overhead_bytes, 0)) AS ovh
                FROM traffic_hourly
                WHERE period_start >= ?
            """
            params: List[Any] = [cutoff_ts]

            clean_etype = entity_type.strip().lower() if entity_type else ""
            clean_eid = _normalize_traffic_entity_id(clean_etype, entity_id or "")
            if clean_etype == "server" and (not clean_eid or clean_eid.lower() == "all"):
                clean_eid = "total"

            if clean_etype and clean_etype != "all":
                query += " AND entity_type = ?"
                params.append(clean_etype)
            else:
                # Group by forwarded ports to prevent double counting tunnels with ports in the timeline chart
                cursor.execute("SELECT count(*) FROM traffic_hourly WHERE period_start >= ? AND entity_type = 'port';", (cutoff_ts,))
                has_ports = bool((cursor.fetchone() or [0])[0] > 0)
                if has_ports:
                    query += " AND entity_type = 'port'"
                else:
                    query += " AND entity_type = 'tunnel'"

            if clean_eid and clean_eid.lower() != "all":
                query += " AND entity_id = ?"
                params.append(clean_eid)

            query += f" GROUP BY strftime('{group_fmt}', period_start, 'unixepoch', 'localtime') ORDER BY bucket_start ASC;"

            try:
                cursor.execute(query, params)
            except sqlite3.OperationalError:
                _ensure_traffic_columns(conn)
                cursor.execute(query, params)
            for label, b_start, rx, tx, tot, ovh in cursor.fetchall():
                tot_int = int(tot or 0)
                ovh_int = int(ovh or 0)
                timeseries.append({
                    "label": label,
                    "period": label,
                    "timestamp": b_start,
                    "rx_bytes": int(rx or 0),
                    "tx_bytes": int(tx or 0),
                    "total_bytes": tot_int,
                    "overhead_bytes": ovh_int,
                    "wire_total_bytes": tot_int + ovh_int,
                })
        finally:
            conn.close()
    except Exception as e:
        print(f"[WARN] Failed to query traffic timeseries: {e}", file=sys.stderr)

    if fill_daily and start_day is not None:
        return _fill_daily_timeseries_gaps(timeseries, start_day, daily_days)
    return timeseries


def prune_old_traffic_records(retention_days: int = TRAFFIC_RETENTION_DAYS, db_path: Optional[str] = None) -> int:
    """Removes traffic records older than retention_days (default 90 days)."""
    path = db_path or get_traffic_db_path()
    if not os.path.exists(path):
        return 0
    cutoff = int(time.time() - (retention_days * 86400))
    deleted = 0
    try:
        conn = sqlite3.connect(path, timeout=5.0)
        try:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM traffic_hourly WHERE period_start < ?;", (cutoff,))
            deleted = cursor.rowcount
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass
    return deleted
