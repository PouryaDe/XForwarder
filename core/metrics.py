#!/usr/bin/env python3
"""
XForwarder - Network Quality & Packet Loss Monitoring Subsystem.
Zero-pip dependency standard library module (sqlite3, subprocess, re, time).

Features:
- Precise 50-probe packet loss measurement: `ping [ip] -c 50 -i 0.2`
- Deduplicated target discovery across all configured ports and rules
- 15-minute background scheduled rounds
- SQLite time-series storage with automatic 30-day retention pruning
- Multi-tier timeline aggregation (24h, 7d, 30d) and disruption incident tracking
"""

import os
import sys
import re
import time
import json
import sqlite3
import threading
import subprocess
import ipaddress
import concurrent.futures
from typing import Dict, List, Any, Optional, Tuple, Set


DEFAULT_DB_DIR = "/etc/xforwarder"
LEGACY_DB_DIR = "/etc/forward-manager"
DB_FILENAME = "metrics.db"
RETENTION_DAYS = 30
LOSS_CHECK_INTERVAL_SECONDS = 900  # 15 minutes


def get_metrics_db_path() -> str:
    """Resolves the persistent SQLite database path for network metrics."""
    env_path = os.environ.get("XFWD_METRICS_PATH")
    if env_path:
        return env_path

    # Check if primary config directory exists
    if os.path.exists(DEFAULT_DB_DIR) and os.path.isdir(DEFAULT_DB_DIR):
        return os.path.join(DEFAULT_DB_DIR, DB_FILENAME)
    if os.path.exists(LEGACY_DB_DIR) and os.path.isdir(LEGACY_DB_DIR):
        return os.path.join(LEGACY_DB_DIR, DB_FILENAME)

    # Local fallback for development / test environments
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    config_dir = os.path.join(base_dir, "config")
    if os.path.exists(config_dir):
        return os.path.join(config_dir, DB_FILENAME)

    return os.path.join(DEFAULT_DB_DIR, DB_FILENAME)


def init_metrics_db(db_path: Optional[str] = None) -> None:
    """Initializes the SQLite schema with WAL journal mode and indexing."""
    path = db_path or get_metrics_db_path()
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
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS ping_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    target TEXT NOT NULL,
                    timestamp REAL NOT NULL,
                    latency_ms REAL,
                    min_lat REAL,
                    max_lat REAL,
                    packet_loss REAL NOT NULL,
                    packets_sent INTEGER NOT NULL,
                    packets_received INTEGER NOT NULL,
                    is_disrupted INTEGER NOT NULL,
                    error TEXT
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_ping_target_ts ON ping_history(target, timestamp);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_ping_ts ON ping_history(timestamp);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_ping_disrupted ON ping_history(is_disrupted, timestamp);")
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"[WARN] Failed to initialize metrics database at {path}: {e}", file=sys.stderr)


HOSTNAME_REGEX = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(\.[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*$")


def sanitize_target_host(target: str) -> str:
    """
    Strictly validates and sanitizes destination target to prevent command/argument injection.
    Allows only valid IPv4, IPv6, or RFC-compliant hostnames.
    Rejects strings with leading dashes, quotes, semicolons, or invalid formats.
    """
    clean = (target or "").strip().strip("[]")
    if not clean or clean.startswith("-") or clean.startswith("."):
        return ""

    # 1. Validate IPv4 or IPv6
    try:
        ipaddress.ip_address(clean)
        return clean
    except ValueError:
        pass

    # 2. Reject all-numeric dotted quad that failed IP validation
    parts = clean.split(".")
    if all(p.isdigit() for p in parts):
        return ""

    # 3. Check RFC hostname (TLD cannot be purely numeric per RFC 3696)
    if HOSTNAME_REGEX.match(clean):
        if len(parts) > 1 and parts[-1].isdigit():
            return ""
        return clean

    return ""


def parse_ping_output(stdout_text: str, returncode: int, sent_default: int = 50) -> Dict[str, Any]:
    """
    Robust regex parser for standard Linux (iputils) and Windows ping statistics.
    Extracts sent, received, loss percentage, and min/avg/max latencies.
    """
    text = stdout_text or ""

    # 1. Packet statistics
    sent = sent_default
    received = 0
    loss_pct = 100.0

    # Linux: "50 packets transmitted, 49 received, 2% packet loss"
    m_pkts = re.search(r'(\d+)\s+packets transmitted,\s+(\d+)\s+(?:packets\s+)?received', text)
    if m_pkts:
        sent = int(m_pkts.group(1))
        received = int(m_pkts.group(2))
    else:
        # Windows: "Packets: Sent = 50, Received = 48, Lost = 2 (4% loss)"
        m_win_pkts = re.search(r'Sent\s*=\s*(\d+),\s*Received\s*=\s*(\d+)', text)
        if m_win_pkts:
            sent = int(m_win_pkts.group(1))
            received = int(m_win_pkts.group(2))

    # Loss percentage
    m_loss = re.search(r'(\d+(?:\.\d+)?)%\s+(?:packet\s+)?loss', text, re.IGNORECASE)
    if m_loss:
        loss_pct = float(m_loss.group(1))
    elif sent > 0:
        loss_pct = round(((sent - received) / sent) * 100.0, 1)

    # 2. Round-trip Latency & Jitter
    avg_lat: Optional[float] = None
    min_lat: Optional[float] = None
    max_lat: Optional[float] = None
    jitter_ms: float = 0.0

    # Linux: "rtt min/avg/max/mdev = 13.912/14.502/16.120/0.450 ms"
    m_rtt = re.search(r'min/avg/max(?:/mdev)?\s*=\s*([\d.]+)/([\d.]+)/([\d.]+)(?:/([\d.]+))?', text)
    if m_rtt:
        try:
            min_lat = round(float(m_rtt.group(1)), 1)
            avg_lat = round(float(m_rtt.group(2)), 1)
            max_lat = round(float(m_rtt.group(3)), 1)
            if m_rtt.group(4):
                jitter_ms = round(float(m_rtt.group(4)), 1)
            elif max_lat is not None and min_lat is not None:
                jitter_ms = round((max_lat - min_lat) / 2.0, 1)
        except ValueError:
            pass
    else:
        # Windows: "Minimum = 12ms, Maximum = 18ms, Average = 14ms"
        m_win_rtt = re.search(r'Minimum\s*=\s*(\d+)ms,\s*Maximum\s*=\s*(\d+)ms,\s*Average\s*=\s*(\d+)ms', text, re.IGNORECASE)
        if m_win_rtt:
            try:
                min_lat = float(m_win_rtt.group(1))
                max_lat = float(m_win_rtt.group(2))
                avg_lat = float(m_win_rtt.group(3))
                jitter_ms = round((max_lat - min_lat) / 2.0, 1)
            except ValueError:
                pass
        else:
            # Single sample Windows: "Average = 14ms"
            m_avg = re.search(r'Average\s*=\s*(\d+)ms', text, re.IGNORECASE)
            if m_avg:
                try:
                    avg_lat = float(m_avg.group(1))
                except ValueError:
                    pass

    # Determine health & disruption state
    healthy = (received > 0 and loss_pct < 100.0)
    is_disrupted = 1 if (loss_pct > 0.0 or not healthy or returncode != 0) else 0

    return {
        "healthy": healthy,
        "packets_sent": sent,
        "packets_received": received,
        "packet_loss": loss_pct,
        "latency_ms": avg_lat,
        "min_lat": min_lat,
        "max_lat": max_lat,
        "jitter_ms": jitter_ms,
        "is_disrupted": is_disrupted
    }


def _c_locale_env() -> Dict[str, str]:
    """Environment forcing the C locale so ping statistics are always English/parseable."""
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    return env


def _ip_family_flag(target: str) -> Optional[str]:
    """
    Returns '-4' / '-6' for literal IP addresses and None for hostnames.
    Forcing '-4' on a hostname breaks AAAA-only names (reported as 100% loss),
    so hostnames are left to the resolver.
    """
    try:
        return "-6" if ipaddress.ip_address(target).version == 6 else "-4"
    except ValueError:
        return None


# iputils: "64 bytes from 10.0.0.2: icmp_seq=3 ttl=64 time=12.3 ms" (1-based)
# BusyBox: "64 bytes from 10.0.0.2: seq=2 ttl=64 time=12.3 ms" (0-based)
_PING_REPLY_RE = re.compile(r'\b(icmp_seq|seq)=(\d+)\b[^\n]*?\btime[=<]\s*([\d.]+)\s*ms', re.IGNORECASE)


def parse_ping_replies(stdout_text: str, expected_count: int) -> Optional[Dict[str, Any]]:
    """
    Per-reply ping parser that evaluates ONLY the first `expected_count` sequence numbers.

    iputils ping exits max(2*maxRTT, interval) after the last echo request, so a slightly
    late final reply is reported as lost even though the path delivered it. By sending a
    few trailing padding probes and counting distinct reply sequence numbers within the
    measured range, loss reflects the real path instead of the tool's exit timer.
    Returns None when no per-reply lines are recognized (caller keeps summary stats).
    """
    matches = _PING_REPLY_RE.findall(stdout_text or "")
    if not matches or expected_count <= 0:
        return None

    first_seq = 0 if any(m[0].lower() == "seq" for m in matches) else 1
    last_seq = first_seq + expected_count - 1
    rtts: Dict[int, float] = {}
    for _, seq_s, rtt_s in matches:
        try:
            seq = int(seq_s)
            if first_seq <= seq <= last_seq and seq not in rtts:  # ignore padding & DUPs
                rtts[seq] = float(rtt_s)
        except ValueError:
            continue

    received = len(rtts)
    loss_pct = round(((expected_count - received) / expected_count) * 100.0, 1)
    if rtts:
        values = list(rtts.values())
        mean = sum(values) / len(values)
        mdev = (sum((v - mean) ** 2 for v in values) / len(values)) ** 0.5
        avg_lat: Optional[float] = round(mean, 1)
        min_lat: Optional[float] = round(min(values), 1)
        max_lat: Optional[float] = round(max(values), 1)
        jitter_ms = round(mdev, 1)
    else:
        avg_lat = min_lat = max_lat = None
        jitter_ms = 0.0

    healthy = received > 0
    return {
        "healthy": healthy,
        "packets_sent": expected_count,
        "packets_received": received,
        "packet_loss": loss_pct,
        "latency_ms": avg_lat,
        "min_lat": min_lat,
        "max_lat": max_lat,
        "jitter_ms": jitter_ms,
        "is_disrupted": 1 if (loss_pct > 0.0 or not healthy) else 0
    }


def measure_packet_loss_50(
    target: str,
    iface: Optional[str] = None,
    count: int = 50,
    interval: float = 0.2,
    timeout_sec: int = 25,
    save_to_db: bool = True,
    db_path: Optional[str] = None
) -> Dict[str, Any]:
    """
    Executes precise packet loss test using `ping [ip] -c 50 -i 0.2`.
    On Linux, strictly uses `-c 50 -i 0.2 -W 1`.
    Returns complete metrics dictionary and automatically records into SQLite when save_to_db is True.
    """
    clean_target = sanitize_target_host(target)
    # Enforce safe parameter boundaries
    safe_count = max(1, min(int(count) if str(count).isdigit() else 50, 200))
    safe_interval = max(0.1, min(float(interval) if str(interval).replace('.', '', 1).isdigit() else 0.2, 5.0))
    safe_timeout = max(2, min(int(timeout_sec) if str(timeout_sec).isdigit() else 25, 120))

    if not clean_target:
        return {
            "target": target,
            "healthy": False,
            "packet_loss": 100.0,
            "latency_ms": None,
            "min_lat": None,
            "max_lat": None,
            "packets_sent": safe_count,
            "packets_received": 0,
            "is_disrupted": 1,
            "error": "Invalid target host or IP address"
        }

    # Construct the ping command
    if sys.platform == "win32":
        # Windows ping does not support sub-second interval -i; use -n and fast timeout
        cmd = ["ping", "-n", str(safe_count), "-w", "500", clean_target]
    else:
        # Standard Linux iputils ping with -c 50 -i 0.2 -W 1
        cmd = ["ping", "-c", str(safe_count), "-i", str(safe_interval), "-W", "1"]
        family_flag = _ip_family_flag(clean_target)
        if family_flag:
            cmd.insert(1, family_flag)
        if iface:
            clean_iface = str(iface).strip()
            if clean_iface and not clean_iface.startswith("-") and re.match(r'^[a-zA-Z0-9_.-]+$', clean_iface):
                cmd.extend(["-I", clean_iface])
        cmd.append(clean_target)

    start_t = time.time()
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=max(safe_timeout, int(safe_count * safe_interval) + 5),
            env=_c_locale_env()
        )
        parsed = parse_ping_output(proc.stdout, proc.returncode, sent_default=safe_count)
        error_msg = ""
        if proc.returncode != 0 and parsed["packets_received"] == 0:
            error_msg = proc.stderr.strip() or "Destination host unreachable"
    except subprocess.TimeoutExpired:
        parsed = {
            "healthy": False,
            "packets_sent": count,
            "packets_received": 0,
            "packet_loss": 100.0,
            "latency_ms": None,
            "min_lat": None,
            "max_lat": None,
            "is_disrupted": 1
        }
        error_msg = f"Ping probe timed out after {timeout_sec}s"
    except Exception as e:
        parsed = {
            "healthy": False,
            "packets_sent": count,
            "packets_received": 0,
            "packet_loss": 100.0,
            "latency_ms": None,
            "min_lat": None,
            "max_lat": None,
            "is_disrupted": 1
        }
        error_msg = str(e)

    result = {
        "target": clean_target,
        "healthy": parsed["healthy"],
        "packet_loss": parsed["packet_loss"],
        "latency_ms": parsed["latency_ms"],
        "min_lat": parsed["min_lat"],
        "max_lat": parsed["max_lat"],
        "packets_sent": parsed["packets_sent"],
        "packets_received": parsed["packets_received"],
        "is_disrupted": parsed["is_disrupted"],
        "timestamp": time.time(),
        "duration_sec": round(time.time() - start_t, 2),
        "error": error_msg
    }

    if save_to_db:
        record_ping_result(clean_target, result, db_path=db_path)

    return result


_LATEST_METRICS_CACHE: Dict[str, Any] = {}
_LATEST_METRICS_LAST_QUERY: float = 0.0
_LATEST_METRICS_LOCK = threading.Lock()


def record_ping_result(target: str, res: Dict[str, Any], db_path: Optional[str] = None) -> None:
    """Inserts a ping metric probe result into SQLite database and invalidates latest cache."""
    path = db_path or get_metrics_db_path()
    init_metrics_db(path)

    try:
        conn = sqlite3.connect(path, timeout=10.0)
        try:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO ping_history (
                    target, timestamp, latency_ms, min_lat, max_lat,
                    packet_loss, packets_sent, packets_received, is_disrupted, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """, (
                target,
                res.get("timestamp", time.time()),
                res.get("latency_ms"),
                res.get("min_lat"),
                res.get("max_lat"),
                float(res.get("packet_loss", 0.0)),
                int(res.get("packets_sent", 50)),
                int(res.get("packets_received", 0)),
                int(res.get("is_disrupted", 0)),
                res.get("error", "")
            ))
            conn.commit()
            global _LATEST_METRICS_LAST_QUERY
            with _LATEST_METRICS_LOCK:
                _LATEST_METRICS_LAST_QUERY = 0.0
                _LATEST_METRICS_CACHE.clear()
        finally:
            conn.close()
    except Exception as e:
        print(f"[WARN] Failed to record ping metric for {target}: {e}", file=sys.stderr)


def get_latest_metrics_per_target(db_path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """
    Returns the most recent 50-probe packet loss result for every tracked target from SQLite.
    In-memory caching for 10 seconds to avoid disk reads on every /api/status poll.
    """
    global _LATEST_METRICS_CACHE, _LATEST_METRICS_LAST_QUERY
    now = time.time()
    with _LATEST_METRICS_LOCK:
        if not db_path and _LATEST_METRICS_CACHE and (now - _LATEST_METRICS_LAST_QUERY < 10.0):
            return dict(_LATEST_METRICS_CACHE)

    path = db_path or get_metrics_db_path()
    if not os.path.exists(path):
        return {}

    latest_map: Dict[str, Dict[str, Any]] = {}
    try:
        conn = sqlite3.connect(path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT p.target, p.timestamp, p.latency_ms, p.packet_loss, p.packets_sent, p.packets_received, p.is_disrupted
                FROM ping_history p
                INNER JOIN (
                    SELECT target, MAX(timestamp) as max_ts
                    FROM ping_history
                    GROUP BY target
                ) latest ON p.target = latest.target AND p.timestamp = latest.max_ts;
            """)
            for row in cursor.fetchall():
                t = str(row["target"]).lower().strip().strip("[]")
                ts = float(row["timestamp"])
                ago_sec = max(0, int(now - ts))
                if ago_sec < 60:
                    ago_str = "just now"
                elif ago_sec < 3600:
                    m = ago_sec // 60
                    ago_str = f"{m}m ago"
                else:
                    h = ago_sec // 3600
                    ago_str = f"{h}h ago"

                latest_map[t] = {
                    "target": t,
                    "timestamp": ts,
                    "tested_ago_seconds": ago_sec,
                    "tested_ago_str": ago_str,
                    "packet_loss": float(row["packet_loss"]),
                    "latency_ms": row["latency_ms"],
                    "packets_sent": int(row["packets_sent"]),
                    "packets_received": int(row["packets_received"]),
                    "is_disrupted": int(row["is_disrupted"])
                }
        finally:
            conn.close()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            init_metrics_db(path)
        else:
            print(f"[WARN] Failed to query latest target metrics: {e}", file=sys.stderr)
    except Exception as e:
        print(f"[WARN] Failed to query latest target metrics: {e}", file=sys.stderr)

    with _LATEST_METRICS_LOCK:
        _LATEST_METRICS_CACHE = dict(latest_map)
        _LATEST_METRICS_LAST_QUERY = now

    return latest_map


def prune_old_metrics(retention_days: int = RETENTION_DAYS, db_path: Optional[str] = None) -> int:
    """Prunes records older than retention_days (default: 30 days) to prevent disk bloat."""
    path = db_path or get_metrics_db_path()
    if not os.path.exists(path):
        return 0

    cutoff_ts = time.time() - (retention_days * 86400)
    pruned = 0
    try:
        conn = sqlite3.connect(path, timeout=10.0)
        try:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM ping_history WHERE timestamp < ?;", (cutoff_ts,))
            pruned = cursor.rowcount
            conn.commit()
        finally:
            conn.close()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            init_metrics_db(path)
        else:
            print(f"[WARN] Failed to prune old metrics: {e}", file=sys.stderr)
    except Exception as e:
        print(f"[WARN] Failed to prune old metrics: {e}", file=sys.stderr)
    return pruned


def _resolve_dest_probe_target(dest: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """
    Resolves the remote host and tunnel interface to probe for a destination.
    For 3-hop `nftables_dsr_direct`, probes the remote `exit_target` over WAN (`iface=None`)
    rather than the local tunnel bind IP (`target`).
    """
    if not isinstance(dest, dict):
        return None, None
    d_type = str(dest.get("type") or "").lower().strip()
    if d_type == "nftables_dsr_direct":
        raw_exit = sanitize_target_host(dest.get("exit_target"))
        if raw_exit:
            return raw_exit, None
    clean = sanitize_target_host(dest.get("target"))
    raw_iface = str(dest.get("tunnel_iface") or "").strip() or None
    return clean, raw_iface


def _infer_iface_label(iface: Optional[str]) -> str:
    """Produces a concise human-readable label for a tunnel/network interface."""
    if not iface:
        return "WAN"
    low = iface.lower().strip()
    m = re.match(r"^([a-z]+)(\d+)$", low)
    if m:
        prefix, num = m.group(1), m.group(2)
        names = {
            "tcptun": "TCP-TUN",
            "udptun": "UDP-ROTATE",
            "bpftun": "BPF-TUN",
            "esp": "ESP",
            "gre": "GRE",
            "ipip": "IPIP",
            "awg": "AWG",
            "wg": "WG",
            "ftcp": "FakeTCP",
        }
        return f"{names.get(prefix, prefix.upper())} #{num}"
    return iface


def get_target_metadata_map(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
    """
    Maps each configured destination target IP to its tunnel interface, friendly label,
    active rule count, and whether at least one enabled rule/destination uses it.
    """
    meta: Dict[str, Dict[str, Any]] = {}
    if not isinstance(cfg, dict):
        return meta

    rules = cfg.get("rules", [])
    if not isinstance(rules, list):
        return meta

    for rule in rules:
        if not isinstance(rule, dict):
            continue
        rule_enabled = rule.get("enabled", True) is not False
        for dest in rule.get("destinations", []):
            if not isinstance(dest, dict):
                continue
            dest_enabled = rule_enabled and (dest.get("enabled", True) is not False)
            dest_iface = str(dest.get("tunnel_iface") or "").strip() or None
            clean, resolved_iface = _resolve_dest_probe_target(dest)
            if clean:
                entry = meta.setdefault(clean, {
                    "iface": resolved_iface or dest_iface or "",
                    "label": _infer_iface_label(resolved_iface or dest_iface),
                    "rule_count": 0,
                    "active": False,
                })
                if (resolved_iface or dest_iface) and not entry["iface"]:
                    entry["iface"] = resolved_iface or dest_iface or ""
                    entry["label"] = _infer_iface_label(entry["iface"])
                if dest_enabled:
                    entry["rule_count"] += 1
                    entry["active"] = True

            if dest.get("lb_enabled") and isinstance(dest.get("lb_targets"), list):
                for m in dest["lb_targets"]:
                    if not isinstance(m, dict):
                        continue
                    m_enabled = dest_enabled and (m.get("enabled", True) is not False)
                    m_clean = sanitize_target_host(m.get("target"))
                    if m_clean:
                        m_iface = str(m.get("tunnel_iface") or dest_iface or "").strip() or None
                        m_entry = meta.setdefault(m_clean, {
                            "iface": m_iface or "",
                            "label": _infer_iface_label(m_iface),
                            "rule_count": 0,
                            "active": False,
                        })
                        if m_iface and not m_entry["iface"]:
                            m_entry["iface"] = m_iface
                            m_entry["label"] = _infer_iface_label(m_iface)
                        if m_enabled:
                            m_entry["rule_count"] += 1
                            m_entry["active"] = True

    return meta


def get_unique_targets_from_config(cfg: Dict[str, Any]) -> List[str]:
    """
    Extracts all unique enabled destination targets across all forwarding rules (including LB pools).
    Guarantees that an IP referenced across multiple ports is tested only ONCE.
    """
    unique_targets: Set[str] = set()
    rules = cfg.get("rules", [])
    if not isinstance(rules, list):
        return []

    for rule in rules:
        if not isinstance(rule, dict) or rule.get("enabled", True) is False:
            continue
        destinations = rule.get("destinations", [])
        if not isinstance(destinations, list):
            continue
        for dest in destinations:
            if not isinstance(dest, dict) or dest.get("enabled", True) is False:
                continue
            clean, _ = _resolve_dest_probe_target(dest)
            if clean:
                unique_targets.add(clean)
            if dest.get("lb_enabled") and isinstance(dest.get("lb_targets"), list):
                for m in dest["lb_targets"]:
                    if isinstance(m, dict) and m.get("enabled", True) is not False:
                        m_clean = sanitize_target_host(m.get("target"))
                        if m_clean:
                            unique_targets.add(m_clean)

    return sorted(list(unique_targets))


def run_scheduled_ping_round(cfg: Dict[str, Any], db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    Executes one 15-minute scheduled round across all unique enabled targets in parallel.
    Automatically prunes entries older than 30 days.
    """
    targets = get_unique_targets_from_config(cfg)
    results: List[Dict[str, Any]] = []

    # Map each target to its tunnel interface if explicitly configured on any destination or LB member
    target_ifaces: Dict[str, Optional[str]] = {}
    rules = cfg.get("rules", []) if isinstance(cfg, dict) else []
    for rule in rules:
        if not isinstance(rule, dict) or rule.get("enabled", True) is False:
            continue
        for dest in rule.get("destinations", []):
            if not isinstance(dest, dict) or dest.get("enabled", True) is False:
                continue
            dest_iface = dest.get("tunnel_iface")
            clean, resolved_iface = _resolve_dest_probe_target(dest)
            if clean:
                if resolved_iface and not target_ifaces.get(clean):
                    target_ifaces[clean] = resolved_iface
                elif clean not in target_ifaces:
                    target_ifaces[clean] = None
            if dest.get("lb_enabled") and isinstance(dest.get("lb_targets"), list):
                for m in dest["lb_targets"]:
                    if not isinstance(m, dict) or m.get("enabled", True) is False:
                        continue
                    m_clean = sanitize_target_host(m.get("target"))
                    if m_clean:
                        m_iface = m.get("tunnel_iface") or dest_iface
                        if m_iface and not target_ifaces.get(m_clean):
                            target_ifaces[m_clean] = str(m_iface).strip()
                        elif m_clean not in target_ifaces:
                            target_ifaces[m_clean] = None

    def _probe_one(t: str) -> Optional[Dict[str, Any]]:
        iface = target_ifaces.get(t)
        try:
            return measure_packet_loss_50(t, iface=iface, count=50, interval=0.2, save_to_db=True, db_path=db_path)
        except Exception as e:
            print(f"[ERROR] Error probing target {t} in scheduled round: {e}", file=sys.stderr)
            return None

    if targets:
        workers = min(4, len(targets))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for res in pool.map(_probe_one, targets):
                if res is not None:
                    results.append(res)

    # Prune data older than 30 days
    prune_old_metrics(RETENTION_DAYS, db_path=db_path)

    return results


def _compute_weighted_quality(total_probes: int, avg_loss_pct: float, outage_probes: int) -> float:
    """
    Computes a transparent, severity-weighted network quality percentage:
    100 - avg_loss_pct - 15 * (outage_probes / total_probes), clamped to [0, 100].
    """
    if total_probes <= 0:
        return 100.0
    outage_penalty = 15.0 * (float(outage_probes) / float(total_probes))
    score = 100.0 - float(avg_loss_pct) - outage_penalty
    return round(max(0.0, min(100.0, score)), 1)


def _classify_loss_status(loss_pct: float, probe_count: int = 1) -> str:
    """Maps packet loss percentage to UI health tier: clean, degraded (1-20%), disrupted (>20%), or empty."""
    if probe_count <= 0:
        return "empty"
    if loss_pct <= 0.0:
        return "clean"
    if loss_pct <= 20.0:
        return "degraded"
    return "disrupted"


def _empty_metrics_response(time_range_hours: int, target: Optional[str] = None, error: Optional[str] = None) -> Dict[str, Any]:
    resp: Dict[str, Any] = {
        "targets": [],
        "target_meta": {},
        "per_target": [],
        "summary": {
            "total_probes": 0,
            "disrupted_probes": 0,
            "degraded_probes": 0,
            "outage_probes": 0,
            "clean_probes": 0,
            "quality_pct": 100.0,
            "avg_latency_ms": 0.0,
            "avg_loss_pct": 0.0,
            "peak_loss_pct": 0.0,
            "disruption_count": 0,
            "severe_disruption_count": 0,
        },
        "timeline": [],
        "recent_disruptions": [],
        "hours": time_range_hours,
        "active_target": target or "all",
    }
    if error:
        resp["error"] = error
    return resp


def get_metrics_history(
    target: Optional[str] = None,
    time_range_hours: int = 24,
    db_path: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
    active_only: bool = False,
) -> Dict[str, Any]:
    """
    Queries historical metrics for visualization in dashboard.
    Returns:
    - Tracked targets list & interface metadata (`target_meta`)
    - Per-target / per-interface health breakdown (`per_target`) with mini-timelines
    - Weighted KPIs (quality score %, average latency, avg/peak loss, true disruption counts)
    - Time-bucketed timeline slots with gap filling & severity (`clean`, `degraded`, `disrupted`, `empty`)
    - Recent disruption events list enriched with interface labels
    """
    path = db_path or get_metrics_db_path()
    if not os.path.exists(path):
        return _empty_metrics_response(time_range_hours, target)

    now_ts = time.time()
    since_ts = now_ts - (time_range_hours * 3600)
    meta_map = get_target_metadata_map(cfg)

    try:
        conn = sqlite3.connect(path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            cursor = conn.cursor()

            # 1. Distinct targets in DB
            cursor.execute("SELECT DISTINCT target FROM ping_history ORDER BY target;")
            all_targets = [row["target"] for row in cursor.fetchall()]

            target_meta: Dict[str, Dict[str, Any]] = {}
            for t in all_targets:
                m = meta_map.get(t)
                if m:
                    target_meta[t] = dict(m)
                else:
                    target_meta[t] = {
                        "iface": "",
                        "label": "Legacy / Unassigned",
                        "rule_count": 0,
                        "active": False if cfg is not None else True,
                    }

            # 2. Filter query
            is_all_mode = not target or target == "all"
            query_base = "FROM ping_history WHERE timestamp >= ?"
            params: List[Any] = [since_ts]
            if not is_all_mode:
                clean_target = sanitize_target_host(target)
                if clean_target:
                    query_base += " AND target = ?"
                    params.append(clean_target)
            elif active_only and cfg is not None:
                active_targets = [t for t, m in meta_map.items() if m.get("active")]
                if not active_targets:
                    empty_resp = _empty_metrics_response(time_range_hours, target)
                    empty_resp["targets"] = all_targets
                    empty_resp["target_meta"] = target_meta
                    empty_resp["active_only"] = True
                    return empty_resp
                placeholders = ",".join("?" for _ in active_targets)
                query_base += f" AND target IN ({placeholders})"
                params.extend(active_targets)

            # 3. Overall Summary Stats (severity-aware)
            cursor.execute(f"""
                SELECT
                    COUNT(*) as total_probes,
                    SUM(CASE WHEN packet_loss <= 0.0 AND is_disrupted = 0 THEN 1 ELSE 0 END) as clean_probes,
                    SUM(CASE WHEN packet_loss > 0.0 AND packet_loss <= 20.0 THEN 1 ELSE 0 END) as degraded_probes,
                    SUM(CASE WHEN packet_loss > 20.0 THEN 1 ELSE 0 END) as severe_probes,
                    SUM(CASE WHEN packet_loss >= 50.0 THEN 1 ELSE 0 END) as outage_probes,
                    SUM(CASE WHEN is_disrupted = 1 OR packet_loss > 0.0 THEN 1 ELSE 0 END) as any_loss_probes,
                    AVG(latency_ms) as avg_latency_ms,
                    AVG(packet_loss) as avg_loss_pct,
                    MAX(packet_loss) as peak_loss_pct
                {query_base}
            """, params)
            sum_row = cursor.fetchone()

            total_probes = (sum_row["total_probes"] or 0) if sum_row else 0
            clean_probes = (sum_row["clean_probes"] or 0) if sum_row else 0
            degraded_probes = (sum_row["degraded_probes"] or 0) if sum_row else 0
            severe_probes = (sum_row["severe_probes"] or 0) if sum_row else 0
            outage_probes = (sum_row["outage_probes"] or 0) if sum_row else 0
            any_loss_probes = (sum_row["any_loss_probes"] or 0) if sum_row else 0

            avg_lat = round(sum_row["avg_latency_ms"], 1) if sum_row and sum_row["avg_latency_ms"] is not None else 0.0
            avg_loss = round(sum_row["avg_loss_pct"], 1) if sum_row and sum_row["avg_loss_pct"] is not None else 0.0
            peak_loss = round(sum_row["peak_loss_pct"], 1) if sum_row and sum_row["peak_loss_pct"] is not None else 0.0
            quality_pct = _compute_weighted_quality(total_probes, avg_loss, outage_probes)

            # 4. Recent Disruption Events (latest 50, enriched with interface metadata)
            cursor.execute(f"""
                SELECT id, target, timestamp, latency_ms, min_lat, max_lat,
                       packet_loss, packets_sent, packets_received, error
                {query_base} AND (is_disrupted = 1 OR packet_loss > 0.0)
                ORDER BY timestamp DESC
                LIMIT 50;
            """, params)
            disruptions = []
            for r in cursor.fetchall():
                ts = r["timestamp"]
                r_target = r["target"]
                t_info = target_meta.get(r_target, {})
                disruptions.append({
                    "id": r["id"],
                    "target": r_target,
                    "iface": t_info.get("iface", ""),
                    "label": t_info.get("label", ""),
                    "timestamp": ts,
                    "time_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
                    "latency_ms": r["latency_ms"],
                    "packet_loss": r["packet_loss"],
                    "packets_sent": r["packets_sent"],
                    "packets_received": r["packets_received"],
                    "error": r["error"] or ("Packet loss detected" if r["packet_loss"] > 0 else "Unreachable")
                })

            # 5. Timeline grouping + gap filling
            bucket_sec = 900 if time_range_hours <= 24 else (3600 if time_range_hours <= 168 else 21600)

            cursor.execute(f"""
                SELECT
                    (CAST(timestamp / {bucket_sec} AS INTEGER) * {bucket_sec}) as bucket_ts,
                    COUNT(*) as count,
                    SUM(CASE WHEN packet_loss > 20.0 THEN 1 ELSE 0 END) as severe_count,
                    SUM(CASE WHEN packet_loss > 0.0 AND packet_loss <= 20.0 THEN 1 ELSE 0 END) as degraded_count,
                    COUNT(DISTINCT CASE WHEN packet_loss > 0.0 THEN target END) as affected_targets,
                    COUNT(DISTINCT target) as total_bucket_targets,
                    AVG(latency_ms) as avg_lat,
                    AVG(packet_loss) as avg_loss,
                    MAX(packet_loss) as peak_loss
                {query_base}
                GROUP BY bucket_ts
                ORDER BY bucket_ts ASC;
            """, params)

            bucket_rows = {int(b["bucket_ts"]): b for b in cursor.fetchall()}
            timeline = []
            if bucket_rows:
                sorted_keys = sorted(bucket_rows.keys())
                max_slots = 144

                def _append_empty_slot(ts_val: int) -> None:
                    timeline.append({
                        "timestamp": ts_val,
                        "time_str": time.strftime("%H:%M" if time_range_hours <= 24 else "%m-%d %H:%M", time.localtime(ts_val)),
                        "date_str": time.strftime("%Y-%m-%d", time.localtime(ts_val)),
                        "probe_count": 0,
                        "disrupted_count": 0,
                        "degraded_count": 0,
                        "affected_targets": 0,
                        "total_targets": 0,
                        "is_disrupted": False,
                        "status": "empty",
                        "avg_latency_ms": None,
                        "avg_loss_pct": 0.0,
                        "peak_loss_pct": 0.0,
                    })

                for idx, b_ts in enumerate(sorted_keys):
                    # Only insert empty gap slots for real downtime (> 2x bucket_sec), not 15m+probe-duration drift
                    if idx > 0 and len(timeline) < max_slots:
                        prev_ts = sorted_keys[idx - 1]
                        if (b_ts - prev_ts) > (2 * bucket_sec):
                            gap_ts = prev_ts + bucket_sec
                            while gap_ts < b_ts and len(timeline) < max_slots:
                                _append_empty_slot(gap_ts)
                                gap_ts += bucket_sec

                    b = bucket_rows[b_ts]
                    avg_b_loss = round(b["avg_loss"] or 0.0, 1)
                    peak_b_loss = round(b["peak_loss"] or 0.0, 1)
                    # In All-Targets view, use average loss across targets so 1 dead target doesn't paint everything red
                    effective_loss = avg_b_loss if is_all_mode else peak_b_loss
                    status = _classify_loss_status(effective_loss, b["count"])
                    timeline.append({
                        "timestamp": b_ts,
                        "time_str": time.strftime("%H:%M" if time_range_hours <= 24 else "%m-%d %H:%M", time.localtime(b_ts)),
                        "date_str": time.strftime("%Y-%m-%d", time.localtime(b_ts)),
                        "probe_count": b["count"],
                        "disrupted_count": b["severe_count"] or 0,
                        "degraded_count": b["degraded_count"] or 0,
                        "affected_targets": b["affected_targets"] or 0,
                        "total_targets": b["total_bucket_targets"] or 0,
                        "is_disrupted": status == "disrupted",
                        "status": status,
                        "avg_latency_ms": round(b["avg_lat"], 1) if b["avg_lat"] is not None else None,
                        "avg_loss_pct": avg_b_loss,
                        "peak_loss_pct": peak_b_loss,
                    })

            # 6. Per-Target / Per-Interface Health Breakdown (always across tracked targets)
            per_target_query_base = "FROM ping_history WHERE timestamp >= ?"
            per_target_params: List[Any] = [since_ts]
            if active_only and cfg is not None:
                active_targets = [t for t, m in meta_map.items() if m.get("active")]
                if active_targets:
                    placeholders = ",".join("?" for _ in active_targets)
                    per_target_query_base += f" AND target IN ({placeholders})"
                    per_target_params.extend(active_targets)

            cursor.execute(f"""
                SELECT
                    target,
                    COUNT(*) as total_probes,
                    SUM(CASE WHEN packet_loss >= 50.0 THEN 1 ELSE 0 END) as outage_probes,
                    AVG(latency_ms) as avg_lat,
                    AVG(packet_loss) as avg_loss,
                    MAX(packet_loss) as peak_loss
                {per_target_query_base}
                GROUP BY target;
            """, per_target_params)
            per_target_stats = {row["target"]: row for row in cursor.fetchall()}

            # Latest sample per target
            cursor.execute(f"""
                SELECT p1.target, p1.packet_loss, p1.latency_ms, p1.timestamp
                FROM ping_history p1
                INNER JOIN (
                    SELECT target, MAX(timestamp) as max_ts
                    {per_target_query_base}
                    GROUP BY target
                ) p2 ON p1.target = p2.target AND p1.timestamp = p2.max_ts;
            """, per_target_params)
            latest_by_target = {row["target"]: row for row in cursor.fetchall()}

            # Mini-timeline buckets per target (up to 32 recent buckets)
            cursor.execute(f"""
                SELECT
                    target,
                    (CAST(timestamp / {bucket_sec} AS INTEGER) * {bucket_sec}) as bucket_ts,
                    AVG(packet_loss) as avg_loss,
                    MAX(packet_loss) as peak_loss
                {per_target_query_base}
                GROUP BY target, bucket_ts
                ORDER BY bucket_ts ASC;
            """, per_target_params)
            spark_by_target: Dict[str, List[Dict[str, Any]]] = {}
            for sb in cursor.fetchall():
                t_key = sb["target"]
                s_loss = round(sb["peak_loss"] or 0.0, 1)
                spark_by_target.setdefault(t_key, []).append({
                    "timestamp": int(sb["bucket_ts"]),
                    "loss": s_loss,
                    "status": _classify_loss_status(s_loss, 1),
                })

            per_target_list: List[Dict[str, Any]] = []
            for t_ip, row in per_target_stats.items():
                t_total = row["total_probes"] or 0
                t_outage = row["outage_probes"] or 0
                t_avg_loss = round(row["avg_loss"] or 0.0, 1)
                t_peak_loss = round(row["peak_loss"] or 0.0, 1)
                t_avg_lat = round(row["avg_lat"], 1) if row["avg_lat"] is not None else None
                t_qual = _compute_weighted_quality(t_total, t_avg_loss, t_outage)
                lat_row = latest_by_target.get(t_ip)
                latest_loss = round(lat_row["packet_loss"], 1) if lat_row and lat_row["packet_loss"] is not None else t_avg_loss
                latest_lat = round(lat_row["latency_ms"], 1) if lat_row and lat_row["latency_ms"] is not None else t_avg_lat
                t_status = _classify_loss_status(latest_loss, t_total)
                t_info = target_meta.get(t_ip, {})
                per_target_list.append({
                    "target": t_ip,
                    "iface": t_info.get("iface", ""),
                    "label": t_info.get("label", "Unassigned"),
                    "rule_count": t_info.get("rule_count", 0),
                    "active": bool(t_info.get("active", True)),
                    "total_probes": t_total,
                    "quality_pct": t_qual,
                    "avg_latency_ms": t_avg_lat,
                    "avg_loss_pct": t_avg_loss,
                    "peak_loss_pct": t_peak_loss,
                    "latest_loss_pct": latest_loss,
                    "latest_latency_ms": latest_lat,
                    "status": t_status,
                    "sparkline": spark_by_target.get(t_ip, [])[-32:],
                })

            # Sort worst-health first, then active, then target IP
            severity_rank = {"disrupted": 3, "degraded": 2, "clean": 1, "empty": 0}
            per_target_list.sort(
                key=lambda item: (
                    -severity_rank.get(item["status"], 0),
                    -item["avg_loss_pct"],
                    0 if item["active"] else 1,
                    item["target"],
                )
            )

            return {
                "targets": all_targets,
                "target_meta": target_meta,
                "per_target": per_target_list,
                "summary": {
                    "total_probes": total_probes,
                    "disrupted_probes": any_loss_probes,
                    "severe_disruption_count": severe_probes,
                    "degraded_probes": degraded_probes,
                    "outage_probes": outage_probes,
                    "clean_probes": clean_probes,
                    "quality_pct": quality_pct,
                    "avg_latency_ms": avg_lat,
                    "avg_loss_pct": avg_loss,
                    "peak_loss_pct": peak_loss,
                    "disruption_count": any_loss_probes,
                },
                "timeline": timeline,
                "recent_disruptions": disruptions,
                "hours": time_range_hours,
                "active_target": target or "all",
                "active_only": bool(active_only),
            }
        finally:
            conn.close()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            init_metrics_db(path)
            return _empty_metrics_response(time_range_hours, target)
        print(f"[ERROR] Failed to query metrics history: {e}", file=sys.stderr)
        return _empty_metrics_response(time_range_hours, target, error=str(e))
    except Exception as e:
        print(f"[ERROR] Failed to query metrics history: {e}", file=sys.stderr)
        return _empty_metrics_response(time_range_hours, target, error=str(e))


class LossMonitorScheduler:
    """
    Background daemon thread that triggers 50-probe packet loss rounds every 15 minutes.
    Deduplicates target testing across all rules and retains 30 days of data.
    """

    def __init__(self, config_loader_fn, interval_seconds: int = LOSS_CHECK_INTERVAL_SECONDS, db_path: Optional[str] = None):
        self.config_loader_fn = config_loader_fn
        self.interval_seconds = interval_seconds
        self.db_path = db_path
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="LossMonitorScheduler")
        self._thread.start()
        print(f"[INFO] 15-Minute Packet Loss Monitor started (Interval: {self.interval_seconds}s, Retention: {RETENTION_DAYS} days).")

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    def trigger_now(self) -> None:
        """Triggers an immediate round out of schedule without terminating the worker."""
        self._wake_event.set()

    def _run_loop(self) -> None:
        # Initial wait of 10s to let main engine finish startup sync, wakeable early or stoppable
        if self._wake_event.wait(timeout=10):
            if self._stop_event.is_set():
                return
            self._wake_event.clear()

        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                cfg = self.config_loader_fn() if callable(self.config_loader_fn) else {}
                if not isinstance(cfg, dict) or not cfg:
                    # Defensive fallback 1: Check bound method's self.config
                    bound_self = getattr(self.config_loader_fn, "__self__", None)
                    if bound_self and isinstance(getattr(bound_self, "config", None), dict) and bound_self.config:
                        cfg = bound_self.config
                    else:
                        # Defensive fallback 2: Try direct config loader
                        try:
                            from core.config_manager import load_config as cm_load
                            cfg = cm_load()
                        except Exception:
                            try:
                                from config_manager import load_config as cm_load
                                cfg = cm_load()
                            except Exception:
                                cfg = {}

                if isinstance(cfg, dict) and cfg:
                    run_scheduled_ping_round(cfg, db_path=self.db_path)
            except Exception as e:
                print(f"[ERROR] Exception in LossMonitorScheduler round: {e}", file=sys.stderr)

            # Wait for next 15-minute interval or early manual trigger or shutdown
            if self._stop_event.is_set():
                break
            self._wake_event.wait(timeout=self.interval_seconds)
