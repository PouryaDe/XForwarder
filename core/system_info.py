#!/usr/bin/env python3
"""
XForwarder - Host Telemetry & Topology Inspector
Provides real-time system resource metrics, services lifecycle states,
and network interface & tunnel topology discovery.
"""

import os
import re
import sys
import glob
import json
import time
import socket
import shutil
import threading
import subprocess
import urllib.request
from typing import Dict, Any, Tuple, Optional, List, Set, Callable

from core.config_manager import load_config

_VERSION_CACHE: Dict[str, str] = {}
_PREV_NET_IO: Dict[str, Any] = {"rx": 0, "tx": 0, "time": 0.0}
_PREV_TUN_TOTAL_IO: Dict[str, Any] = {"rx": 0, "tx": 0, "time": 0.0}
_NET_IO_LOCK = threading.Lock()
_TUNNEL_IO_PREV: Dict[str, Tuple[int, int, float]] = {}
_TUNNEL_IO_LOCK = threading.Lock()
DSR_CT_SYNC_STATS_PATH = "/run/xforwarder/dsr_ct_sync_stats.json"

_SERVICES_CACHE: Dict[str, Any] = {"data": None, "expires": 0}
_SERVICES_LOCK = threading.Lock()

_NET_CACHE: Dict[str, Any] = {"data": None, "expires": 0}
_NET_LOCK = threading.Lock()

# Linux kernel fallback devices and container bridges that must never appear in topology
DEFAULT_IGNORED_INTERFACES = frozenset({
    "lo",
    # Linux kernel fallback tunnel devices (created automatically on module load)
    "gre0",
    "gretap0",
    "erspan0",
    "tunl0",
    "sit0",
    "ip6tnl0",
    "ip6gre0",
    "ip6erspan0",
    # System dummy / traffic control fallback devices
    "dummy0",
    "teql0",
})


VIRTUAL_TUNNEL_PREFIXES = (
    "gre", "ipip", "tunl", "awg", "wg", "ftcp", "sit",
    "ip6tnl", "ip6gre", "gnv", "vxlan", "tun", "tap", "backhaul", "esp", "xfrm",
    "tcptun",
    "udptun",
    "bpftun",
    "nonet",
    "dcvip",
)


_BH_IFACE_RE = re.compile(r"^bh\d+$")
_BPFTUN_PEER_RE = re.compile(r"^bpftun\d+p$")
_SAFE_IFNAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

# Linux ARPHRD_* kernel link types for virtual L3/overlay tunnel netdevs (sysfs /sys/class/net/<if>/type).
# Catches arbitrarily named tunnels (e.g. detourch0, detourfra1) without relying solely on name prefixes.
_VIRTUAL_TUNNEL_ARPHRD_TYPES = frozenset({
    768,    # ARPHRD_TUNNEL (IPIP)
    769,    # ARPHRD_TUNNEL6 (IP6IP6)
    776,    # ARPHRD_SIT (SIT / 6to4)
    778,    # ARPHRD_IPGRE (GRE)
    823,    # ARPHRD_IP6GRE (IP6GRE)
    65534,  # ARPHRD_NONE (TUN / WireGuard / XFRM / FakeTCP / etc.)
})


def _is_kernel_virtual_tunnel_type(ifname: str) -> bool:
    """Checks Linux sysfs to detect virtual tunnel interfaces regardless of custom naming."""
    clean = (ifname or "").strip()
    if not clean or not _SAFE_IFNAME_RE.match(clean):
        return False
    sys_dir = f"/sys/class/net/{clean}"
    type_path = f"{sys_dir}/type"
    if not os.path.isfile(type_path):
        return False
    # Never classify hardware/virtio NICs that expose a backing PCI/bus device
    if os.path.exists(f"{sys_dir}/device"):
        return False
    try:
        with open(type_path, "r", encoding="utf-8") as f:
            arphrd = int(f.read().strip())
        return arphrd in _VIRTUAL_TUNNEL_ARPHRD_TYPES
    except (OSError, ValueError):
        return False


def is_virtual_tunnel_interface(ifname: str) -> bool:
    """Returns True for virtual overlay/tunnel interfaces that traverse a physical NIC."""
    if not ifname:
        return False
    lower = ifname.lower().strip()
    if _BPFTUN_PEER_RE.match(lower):
        return False
    if bool(_BH_IFACE_RE.match(lower)) or lower.startswith(VIRTUAL_TUNNEL_PREFIXES):
        return True
    return _is_kernel_virtual_tunnel_type(ifname)


def is_ignored_interface(ifname: str) -> bool:
    """Returns True if the interface is a system loopback, default kernel fallback tunnel, or container bridge."""
    if not ifname:
        return True
    lower = ifname.lower().strip()
    if not lower:
        return True
    if lower in DEFAULT_IGNORED_INTERFACES or _BPFTUN_PEER_RE.match(lower):
        return True
    if lower.startswith(("docker", "veth", "virbr", "br-")):
        return True
    return False


def ping_target(target: str, iface: Optional[str] = None) -> Tuple[bool, Optional[float]]:
    """Safe bounded ping probe with strict character whitelisting."""
    if not target or not all(c in "0123456789abcdefABCDEF:.-" for c in target):
        return False, None
    try:
        start = time.perf_counter()
        if sys.platform == "win32":
            cmd = ["ping", "-n", "1", "-w", "1000", target]
        else:
            cmd = ["ping", "-c", "1", "-W", "1"]
            if iface:
                cmd.extend(["-I", iface])
            cmd.append(target)
        res = subprocess.call(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if res == 0:
            elapsed = round((time.perf_counter() - start) * 1000, 1)
            return True, elapsed
    except Exception:
        pass
    return False, None


_CPU_HW_CACHE: Optional[Dict[str, Any]] = None


def _get_cpu_hardware_info() -> Dict[str, Any]:
    """Reads and caches static CPU model, core count, and clock frequency from /proc/cpuinfo."""
    global _CPU_HW_CACHE
    if _CPU_HW_CACHE is not None:
        return _CPU_HW_CACHE
    info: Dict[str, Any] = {
        "cpu_count": os.cpu_count() or 1,
        "cpu_model": "",
        "cpu_mhz": 0.0,
    }
    if os.path.exists("/proc/cpuinfo"):
        try:
            with open("/proc/cpuinfo", "r", encoding="utf-8") as f:
                for line in f:
                    if ":" not in line:
                        continue
                    k, v = line.split(":", 1)
                    k_clean = k.strip().lower()
                    v_clean = v.strip()
                    if k_clean == "model name" and not info["cpu_model"]:
                        info["cpu_model"] = " ".join(v_clean.split())
                    elif k_clean == "cpu mhz" and info["cpu_mhz"] == 0.0:
                        try:
                            info["cpu_mhz"] = round(float(v_clean), 1)
                        except ValueError:
                            pass
                    if info["cpu_model"] and info["cpu_mhz"] > 0.0:
                        break
        except Exception:
            pass
    _CPU_HW_CACHE = info
    return info


def _read_dsr_ct_sync_stats(stats_path: str = DSR_CT_SYNC_STATS_PATH) -> Dict[str, Any]:
    """Reads live telemetry counters emitted by xfwd_dsr_ct_sync from tmpfs."""
    res: Dict[str, Any] = {
        "active": False,
        "tracked_synack": 0,
        "synced_on_rst": 0,
        "synced_on_fin": 0,
        "synced_on_idle": 0,
        "active_slots": 0,
        "dropped_full": 0,
        "rx_drops": 0,
        "tx_err": 0,
        "idle_sec": 180,
        "ts": 0,
    }
    try:
        if not stats_path or not os.path.isfile(stats_path):
            return res
        with open(stats_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return res
        ts = int(raw.get("ts", 0) or 0)
        age = time.time() - float(ts)
        res.update({
            "active": (-5.0 <= age <= 30.0),
            "tracked_synack": max(0, int(raw.get("tracked_synack", 0) or 0)),
            "synced_on_rst": max(0, int(raw.get("synced_on_rst", 0) or 0)),
            "synced_on_fin": max(0, int(raw.get("synced_on_fin", 0) or 0)),
            "synced_on_idle": max(0, int(raw.get("synced_on_idle", 0) or 0)),
            "active_slots": max(0, int(raw.get("active_slots", 0) or 0)),
            "dropped_full": max(0, int(raw.get("dropped_full", 0) or 0)),
            "rx_drops": max(0, int(raw.get("rx_drops", 0) or 0)),
            "tx_err": max(0, int(raw.get("tx_err", 0) or 0)),
            "idle_sec": max(60, int(raw.get("idle_sec", 180) or 180)),
            "ts": ts,
        })
    except Exception:
        pass
    return res


def get_system_stats() -> dict:
    """Collects host hardware metrics (RAM, CPU, sockets, network rate)."""
    cpu_hw = _get_cpu_hardware_info()
    stats = {
        "ram_used_mb": 0,
        "ram_total_mb": 0,
        "ram_percent": 0,
        "disk_used_gb": 0.0,
        "disk_total_gb": 0.0,
        "disk_percent": 0.0,
        "cpu_percent": 0,
        "cpu_count": cpu_hw["cpu_count"],
        "cpu_model": cpu_hw["cpu_model"],
        "cpu_mhz": cpu_hw["cpu_mhz"],
        "load_1": 0.0,
        "load_5": 0.0,
        "load_15": 0.0,
        "load_str": "0.00",
        "uptime_seconds": 0,
        "tcp_connections": 0,
        "udp_connections": 0,
        "net_rx_mb": 0.0,
        "net_tx_mb": 0.0,
        "net_total_mb": 0.0,
        "net_rx_rate_kb": 0.0,
        "net_tx_rate_kb": 0.0,
        "net_rx_rate_mb": 0.0,
        "net_tx_rate_mb": 0.0,
        "net_traffic_scope": "physical",
        "tunnel_rx_mb": 0.0,
        "tunnel_tx_mb": 0.0,
        "tunnel_total_mb": 0.0,
        "tunnel_rx_rate_kb": 0.0,
        "tunnel_tx_rate_kb": 0.0,
        "tunnel_rx_rate_mb": 0.0,
        "tunnel_tx_rate_mb": 0.0,
    }
    # 1. RAM Usage
    if os.path.exists("/proc/meminfo"):
        try:
            mem = {}
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.split(":")
                    if len(parts) == 2:
                        mem[parts[0].strip()] = parts[1].strip().split()[0]
            total_kb = float(mem.get("MemTotal", 0))
            avail_kb = float(mem.get("MemAvailable", mem.get("MemFree", 0)))
            used_kb = max(0.0, total_kb - avail_kb)
            if total_kb > 0:
                stats["ram_total_mb"] = int(round(total_kb / 1024))
                stats["ram_used_mb"] = int(round(used_kb / 1024))
                stats["ram_percent"] = round((used_kb / total_kb) * 100, 1)
        except Exception:
            pass

    # 1b. Root Disk Usage
    try:
        du = shutil.disk_usage("/")
        if du.total > 0:
            gb_div = 1024 ** 3
            stats["disk_total_gb"] = round(du.total / gb_div, 1)
            stats["disk_used_gb"] = round(du.used / gb_div, 1)
            stats["disk_percent"] = round((du.used / du.total) * 100, 1)
    except Exception:
        pass

    # 2. System Load & CPU Usage
    if os.path.exists("/proc/loadavg"):
        try:
            with open("/proc/loadavg", "r", encoding="utf-8") as f:
                parts = f.read().split()
                if len(parts) >= 3:
                    l1 = float(parts[0])
                    l5 = float(parts[1])
                    l15 = float(parts[2])
                    stats["load_1"] = l1
                    stats["load_5"] = l5
                    stats["load_15"] = l15
                    stats["load_str"] = f"{l1:.2f}"
                    cpu_count = os.cpu_count() or 1
                    stats["cpu_percent"] = min(100.0, round((l1 / cpu_count) * 100, 1))
        except Exception:
            pass

    # 2b. System Uptime (/proc/uptime)
    if os.path.exists("/proc/uptime"):
        try:
            with open("/proc/uptime", "r", encoding="utf-8") as f:
                raw_up = f.read().split()
                if raw_up:
                    stats["uptime_seconds"] = max(0, int(float(raw_up[0])))
        except Exception:
            pass

    # 3. Active TCP & UDP Socket Counts (via /proc/net/sockstat and sockstat6)
    tcp_count = 0
    udp_count = 0
    for s_path in ("/proc/net/sockstat", "/proc/net/sockstat6"):
        if os.path.exists(s_path):
            try:
                with open(s_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line.startswith("TCP:") or line.startswith("TCP6:"):
                            kvs = line.split()
                            for idx in range(1, len(kvs) - 1, 2):
                                if kvs[idx] == "inuse":
                                    tcp_count += int(kvs[idx + 1])
                        elif line.startswith("UDP:") or line.startswith("UDP6:"):
                            kvs = line.split()
                            for idx in range(1, len(kvs) - 1, 2):
                                if kvs[idx] == "inuse":
                                    udp_count += int(kvs[idx + 1])
            except Exception:
                pass
    stats["tcp_connections"] = tcp_count
    stats["udp_connections"] = udp_count

    # 4. Total Network Traffic & Live Speed (RX & TX in MB, avoiding physical + tunnel double counting)
    if os.path.exists("/proc/net/dev"):
        try:
            phys_rx_bytes = 0
            phys_tx_bytes = 0
            phys_count = 0
            virt_rx_bytes = 0
            virt_tx_bytes = 0
            with open("/proc/net/dev", "r", encoding="utf-8") as f:
                for line in f:
                    if ":" not in line:
                        continue
                    iface, data = line.split(":", 1)
                    iface_clean = iface.strip()
                    if is_ignored_interface(iface_clean):
                        continue
                    fields = data.split()
                    if len(fields) >= 9:
                        try:
                            rx_b = int(fields[0])
                            tx_b = int(fields[8])
                            if is_virtual_tunnel_interface(iface_clean):
                                virt_rx_bytes += rx_b
                                virt_tx_bytes += tx_b
                            else:
                                phys_rx_bytes += rx_b
                                phys_tx_bytes += tx_b
                                phys_count += 1
                        except (ValueError, IndexError):
                            continue

            # Prefer physical NIC totals so virtual tunnel traffic is not double-counted alongside WAN RX/TX
            if phys_count > 0:
                total_rx_bytes = phys_rx_bytes
                total_tx_bytes = phys_tx_bytes
                stats["net_traffic_scope"] = "physical"
            else:
                total_rx_bytes = virt_rx_bytes
                total_tx_bytes = virt_tx_bytes
                stats["net_traffic_scope"] = "virtual_fallback"

            # Convert cumulative transfer strictly to Megabytes (1 MB = 1024 * 1024 bytes)
            stats["net_rx_mb"] = round(total_rx_bytes / (1024 * 1024), 2)
            stats["net_tx_mb"] = round(total_tx_bytes / (1024 * 1024), 2)
            stats["net_total_mb"] = round((total_rx_bytes + total_tx_bytes) / (1024 * 1024), 2)
            stats["tunnel_rx_mb"] = round(virt_rx_bytes / (1024 * 1024), 2)
            stats["tunnel_tx_mb"] = round(virt_tx_bytes / (1024 * 1024), 2)
            stats["tunnel_total_mb"] = round((virt_rx_bytes + virt_tx_bytes) / (1024 * 1024), 2)

            now = time.time()
            with _NET_IO_LOCK:
                if _PREV_NET_IO["time"] > 0:
                    dt = max(0.2, now - _PREV_NET_IO["time"])
                    drx = max(0, total_rx_bytes - _PREV_NET_IO["rx"])
                    dtx = max(0, total_tx_bytes - _PREV_NET_IO["tx"])
                    stats["net_rx_rate_kb"] = round((drx / 1024) / dt, 1)
                    stats["net_tx_rate_kb"] = round((dtx / 1024) / dt, 1)
                    stats["net_rx_rate_mb"] = round((drx / (1024 * 1024)) / dt, 2)
                    stats["net_tx_rate_mb"] = round((dtx / (1024 * 1024)) / dt, 2)
                else:
                    stats["net_rx_rate_kb"] = 0.0
                    stats["net_tx_rate_kb"] = 0.0
                    stats["net_rx_rate_mb"] = 0.0
                    stats["net_tx_rate_mb"] = 0.0

                _PREV_NET_IO["rx"] = total_rx_bytes
                _PREV_NET_IO["tx"] = total_tx_bytes
                _PREV_NET_IO["time"] = now

                if _PREV_TUN_TOTAL_IO["time"] > 0:
                    dt_t = max(0.2, now - _PREV_TUN_TOTAL_IO["time"])
                    drx_t = max(0, virt_rx_bytes - _PREV_TUN_TOTAL_IO["rx"])
                    dtx_t = max(0, virt_tx_bytes - _PREV_TUN_TOTAL_IO["tx"])
                    stats["tunnel_rx_rate_kb"] = round((drx_t / 1024) / dt_t, 1)
                    stats["tunnel_tx_rate_kb"] = round((dtx_t / 1024) / dt_t, 1)
                    stats["tunnel_rx_rate_mb"] = round((drx_t / (1024 * 1024)) / dt_t, 2)
                    stats["tunnel_tx_rate_mb"] = round((dtx_t / (1024 * 1024)) / dt_t, 2)
                else:
                    stats["tunnel_rx_rate_kb"] = 0.0
                    stats["tunnel_tx_rate_kb"] = 0.0
                    stats["tunnel_rx_rate_mb"] = 0.0
                    stats["tunnel_tx_rate_mb"] = 0.0

                _PREV_TUN_TOTAL_IO["rx"] = virt_rx_bytes
                _PREV_TUN_TOTAL_IO["tx"] = virt_tx_bytes
                _PREV_TUN_TOTAL_IO["time"] = now
        except Exception:
            pass
    stats["dsr_ct_sync"] = _read_dsr_ct_sync_stats()

    return stats


def get_services_status() -> Dict[str, Any]:
    """
    Inspects whether NFTables, HAProxy, and Nginx are installed and active on the host system.
    Cached for 6.0 seconds to prevent unnecessary subprocess spawning on low-resource relay servers.
    """
    now = time.time()
    with _SERVICES_LOCK:
        if _SERVICES_CACHE["data"] and now < _SERVICES_CACHE["expires"]:
            return _SERVICES_CACHE["data"]

    status = {
        "nftables": {
            "installed": False,
            "active": False,
            "table_active": False,
            "version": None,
            "details": "Not Installed"
        },
        "haproxy": {
            "installed": False,
            "active": False,
            "version": None,
            "details": "Not Installed"
        },
        "nginx": {
            "installed": False,
            "active": False,
            "version": None,
            "details": "Not Installed"
        }
    }

    # 1. NFTables Check
    nft_bin = shutil.which("nft")
    if not nft_bin:
        for p in ("/usr/sbin/nft", "/sbin/nft", "/usr/bin/nft"):
            if os.path.exists(p) and os.access(p, os.X_OK):
                nft_bin = p
                break

    if nft_bin:
        status["nftables"]["installed"] = True
        if "nftables" in _VERSION_CACHE:
            status["nftables"]["version"] = _VERSION_CACHE["nftables"]
        else:
            try:
                res_v = subprocess.run([nft_bin, "--version"], capture_output=True, text=True, timeout=1.0)
                if res_v.returncode == 0:
                    v_line = res_v.stdout.strip().split("\n")[0]
                    v_val = v_line.replace("nftables", "").strip().split()[0]
                    status["nftables"]["version"] = v_val
                    _VERSION_CACHE["nftables"] = v_val
            except Exception:
                pass

        try:
            res_t = subprocess.run([nft_bin, "list", "tables"], capture_output=True, text=True, timeout=1.0)
            if res_t.returncode == 0:
                status["nftables"]["active"] = True
                if "table ip xfwd_orchestrator" in res_t.stdout or "table ip6 xfwd_orchestrator" in res_t.stdout:
                    status["nftables"]["table_active"] = True
                    status["nftables"]["details"] = "Active & Orchestrator Loaded"
                else:
                    status["nftables"]["details"] = "Active (Table Idle)"
            else:
                status["nftables"]["details"] = "Installed (Inactive)"
        except Exception:
            status["nftables"]["details"] = "Installed (Check Failed)"
    else:
        status["nftables"]["details"] = "Not Installed"

    # 2. HAProxy Check
    haproxy_bin = shutil.which("haproxy")
    if not haproxy_bin:
        for p in ("/usr/sbin/haproxy", "/sbin/haproxy", "/usr/bin/haproxy"):
            if os.path.exists(p) and os.access(p, os.X_OK):
                haproxy_bin = p
                break

    if haproxy_bin:
        status["haproxy"]["installed"] = True
        if "haproxy" in _VERSION_CACHE:
            status["haproxy"]["version"] = _VERSION_CACHE["haproxy"]
        else:
            try:
                res_v = subprocess.run([haproxy_bin, "-v"], capture_output=True, text=True, timeout=1.0)
                if res_v.returncode == 0:
                    v_line = res_v.stdout.strip().split("\n")[0]
                    for token in v_line.split():
                        if token.replace(".", "").isdigit() or "dev" in token:
                            status["haproxy"]["version"] = token
                            _VERSION_CACHE["haproxy"] = token
                            break
            except Exception:
                pass

        is_active = False
        try:
            res_s = subprocess.run(["systemctl", "is-active", "haproxy"], capture_output=True, text=True, timeout=1.0)
            if res_s.returncode == 0 and res_s.stdout.strip() == "active":
                is_active = True
        except Exception:
            pass

        if not is_active:
            try:
                res_p = subprocess.run(["pgrep", "-x", "haproxy"], capture_output=True, text=True, timeout=1.0)
                if res_p.returncode == 0 and res_p.stdout.strip():
                    is_active = True
            except Exception:
                pass

        status["haproxy"]["active"] = is_active
        ver_str = f" ({status['haproxy']['version']})" if status["haproxy"]["version"] else ""
        status["haproxy"]["details"] = f"Active & Running{ver_str}" if is_active else f"Installed (Stopped / Standby){ver_str}"
    else:
        status["haproxy"]["details"] = "Not Installed"

    # 3. Nginx Check
    nginx_bin = shutil.which("nginx")
    if not nginx_bin:
        for p in ("/usr/sbin/nginx", "/sbin/nginx", "/usr/bin/nginx"):
            if os.path.exists(p) and os.access(p, os.X_OK):
                nginx_bin = p
                break

    if nginx_bin:
        status["nginx"]["installed"] = True
        if "nginx" in _VERSION_CACHE:
            status["nginx"]["version"] = _VERSION_CACHE["nginx"]
        else:
            try:
                res_v = subprocess.run([nginx_bin, "-v"], capture_output=True, text=True, timeout=1.0)
                v_out = (res_v.stderr or res_v.stdout or "").strip()
                if "nginx/" in v_out:
                    v_val = v_out.split("nginx/")[1].split()[0]
                    status["nginx"]["version"] = v_val
                    _VERSION_CACHE["nginx"] = v_val
            except Exception:
                pass

        is_active = False
        try:
            res_s = subprocess.run(["systemctl", "is-active", "nginx"], capture_output=True, text=True, timeout=1.0)
            if res_s.returncode == 0 and res_s.stdout.strip() == "active":
                is_active = True
        except Exception:
            pass

        if not is_active:
            try:
                res_p = subprocess.run(["pgrep", "-x", "nginx"], capture_output=True, text=True, timeout=1.0)
                if res_p.returncode == 0 and res_p.stdout.strip():
                    is_active = True
            except Exception:
                pass

        status["nginx"]["active"] = is_active
        ver_str = f" ({status['nginx']['version']})" if status["nginx"]["version"] else ""
        status["nginx"]["details"] = f"Active & Running{ver_str}" if is_active else f"Installed (Stopped / Standby){ver_str}"
    else:
        status["nginx"]["details"] = "Not Installed"

    with _SERVICES_LOCK:
        _SERVICES_CACHE["data"] = status
        _SERVICES_CACHE["expires"] = now + 6.0

    return status


def invalidate_network_cache() -> None:
    """Clears cached network interfaces & tunnel topology snapshot."""
    with _NET_LOCK:
        _NET_CACHE["data"] = None
        _NET_CACHE["expires"] = 0


_REMOTE_REAL_RE = re.compile(r'^\s*REMOTE_REAL\s*=\s*["\']?([^"\'\s#]+)', re.MULTILINE)
_TCPTUN_IFNAME_RE = re.compile(r'^\s*IFNAME\s*=\s*["\']?([^"\'\s#]+)', re.MULTILINE)
_SWAN_REMOTE_RE = re.compile(r'^\s*remote_addrs\s*=\s*([^\s#,]+)', re.MULTILINE)
_UNIT_IFNAME_RE = re.compile(r'--ifname(?:=|\s+)([^\s\'"]+)')
_UNIT_REMOTE_RE = re.compile(r'--remote(?:=|\s+)([^\s\'"]+)')


def _read_text_quiet(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(65536)
    except Exception:
        return ""


def _discover_backhaul_env_map(backhaul_dir: str = "/etc/backhaul") -> Dict[str, Dict[str, str]]:
    """Parses /etc/backhaul/bh-*.env metadata keyed by interface name (e.g. bh1)."""
    out: Dict[str, Dict[str, str]] = {}
    if not backhaul_dir or not os.path.isdir(backhaul_dir):
        return out
    for env_path in glob.glob(os.path.join(backhaul_dir, "bh-*.env")):
        m_id = re.match(r"^bh-(\d+)\.env$", os.path.basename(env_path))
        if not m_id:
            continue
        vals = _parse_xhttp_env_file(env_path)
        ifname = (vals.get("IFNAME") or f"bh{m_id.group(1)}").strip()
        if ifname:
            out[ifname] = vals
    return out


def _discover_bpftun_conf_map(bpftun_dir: str = "/etc/bpftun") -> Dict[str, Dict[str, str]]:
    """Parses /etc/bpftun/bpftun-*.conf metadata keyed by interface name (e.g. bpftun1)."""
    out: Dict[str, Dict[str, str]] = {}
    if not bpftun_dir or not os.path.isdir(bpftun_dir):
        return out
    for cfg_path in glob.glob(os.path.join(bpftun_dir, "bpftun-*.conf")):
        m_id = re.match(r"^bpftun-(\d+)\.conf$", os.path.basename(cfg_path))
        if not m_id:
            continue
        vals = _parse_xhttp_env_file(cfg_path)
        ifname = (vals.get("IFNAME") or f"bpftun{m_id.group(1)}").strip()
        if ifname:
            out[ifname] = vals
    return out


def _discover_dcpi_env_map(dcpi_dir: str = "/etc/dagger-dcpi") -> Dict[str, Dict[str, str]]:
    """Parses /etc/dagger-dcpi/dcpi-*.env metadata keyed by interface name (e.g. dcvip1)."""
    out: Dict[str, Dict[str, str]] = {}
    if not dcpi_dir or not os.path.isdir(dcpi_dir):
        return out
    for env_path in glob.glob(os.path.join(dcpi_dir, "dcpi-*.env")):
        m_id = re.match(r"^dcpi-(\d+)\.env$", os.path.basename(env_path))
        if not m_id:
            continue
        vals = _parse_xhttp_env_file(env_path)
        ifname = (vals.get("IFNAME") or f"dcvip{m_id.group(1)}").strip()
        if ifname:
            out[ifname] = vals
    return out


def _discover_nonetun_env_map(nonetun_dir: str = "/etc/nonetun") -> Dict[str, Dict[str, str]]:
    """Parses /etc/nonetun/nonetun-*.env metadata keyed by interface name (e.g. nonet1)."""
    out: Dict[str, Dict[str, str]] = {}
    if not nonetun_dir or not os.path.isdir(nonetun_dir):
        return out
    for env_path in glob.glob(os.path.join(nonetun_dir, "nonetun-*.env")):
        m_id = re.match(r"^nonetun-(\d+)\.env$", os.path.basename(env_path))
        if not m_id:
            continue
        vals = _parse_xhttp_env_file(env_path)
        ifname = (vals.get("IFNAME") or f"nonet{m_id.group(1)}").strip()
        if ifname:
            out[ifname] = vals
    return out


def _discover_tunnel_remote_endpoints(
    tunnel_names: List[str],
    local_wan_ips: Set[str],
    up_bin_dir: str = "/usr/local/bin",
    tcptun_dir: str = "/etc/tcptun",
    swan_dir: str = "/etc/swanctl/conf.d",
    systemd_dir: str = "/etc/systemd/system",
    backhaul_dir: str = "/etc/backhaul",
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """
    Discovers the remote underlay server IP for each local tunnel interface using
    tunnel config scripts, kernel netlink metadata (`ip -j -d link` / `ip -j xfrm`),
    and registered SSH nodes for friendly server labels.
    """
    remote_by_if: Dict[str, str] = {}
    if not tunnel_names:
        return remote_by_if, {}

    wanted = set(tunnel_names)

    # 1. Local standalone/panel scripts & configs (fast zero-subprocess lookup)
    for prefix in ("esp", "gre", "ipip"):
        for up_path in glob.glob(os.path.join(up_bin_dir, f"{prefix}*-up.sh")):
            m_id = re.search(rf"/{prefix}(\d+)-up\.sh$", up_path.replace("\\", "/"))
            if not m_id:
                continue
            ifname = f"{prefix}{m_id.group(1)}"
            if ifname not in wanted or ifname in remote_by_if:
                continue
            m_rem = _REMOTE_REAL_RE.search(_read_text_quiet(up_path))
            if m_rem and m_rem.group(1):
                remote_by_if[ifname] = m_rem.group(1).strip()

    for tid_cfg in glob.glob(os.path.join(tcptun_dir, "tcptun-*.conf")) + glob.glob("/etc/udptun/udptun-*.conf") + glob.glob("/etc/bpftun/bpftun-*.conf"):
        m_id = re.search(r"/(?:tcp|udp|bpf)tun-(\d+)\.conf$", tid_cfg.replace("\\", "/"))
        if not m_id:
            continue
        txt = _read_text_quiet(tid_cfg)
        m_if = _TCPTUN_IFNAME_RE.search(txt)
        norm_p = tid_cfg.replace("\\", "/")
        default_prefix = "bpftun" if "/bpftun-" in norm_p else ("udptun" if "/udptun-" in norm_p else "tcptun")
        ifname = (m_if.group(1).strip() if m_if else f"{default_prefix}{m_id.group(1)}")
        if ifname in wanted and ifname not in remote_by_if:
            m_rem = _REMOTE_REAL_RE.search(txt)
            if m_rem and m_rem.group(1):
                remote_by_if[ifname] = m_rem.group(1).strip()

    for swan_cfg in glob.glob(os.path.join(swan_dir, "esp-tun-*.conf")):
        m_id = re.search(r"/esp-tun-(\d+)\.conf$", swan_cfg.replace("\\", "/"))
        if not m_id:
            continue
        ifname = f"esp{m_id.group(1)}"
        if ifname in wanted and ifname not in remote_by_if:
            m_rem = _SWAN_REMOTE_RE.search(_read_text_quiet(swan_cfg))
            if m_rem and m_rem.group(1):
                remote_by_if[ifname] = m_rem.group(1).strip()

    for unit_path in glob.glob(os.path.join(systemd_dir, "tcptun*.service")):
        txt = _read_text_quiet(unit_path)
        m_rem = _UNIT_REMOTE_RE.search(txt)
        if not m_rem:
            continue
        m_if = _UNIT_IFNAME_RE.search(txt)
        if m_if:
            ifname = m_if.group(1).strip()
        else:
            m_id = re.search(r"/tcptun(?:-tunnel-|-)?(\d+)\.service$", unit_path.replace("\\", "/"))
            ifname = f"tcptun{m_id.group(1)}" if m_id else ""
        if ifname and ifname in wanted and ifname not in remote_by_if:
            remote_by_if[ifname] = m_rem.group(1).strip()

    for ifname, bh_vals in _discover_backhaul_env_map(backhaul_dir).items():
        if ifname in wanted and ifname not in remote_by_if:
            rem = (bh_vals.get("REMOTE_REAL") or "").strip()
            if rem:
                remote_by_if[ifname] = rem

    for ifname, nt_vals in _discover_nonetun_env_map().items():
        if ifname in wanted and ifname not in remote_by_if:
            rem = (nt_vals.get("REMOTE_REAL") or "").strip()
            if rem:
                remote_by_if[ifname] = rem

    for ifname, dc_vals in _discover_dcpi_env_map().items():
        if ifname in wanted and ifname not in remote_by_if:
            rem = (dc_vals.get("REMOTE_REAL") or "").strip()
            if rem:
                remote_by_if[ifname] = rem

    # 2. Kernel fallback via ip -j -d link show & ip -j xfrm state show
    missing = [n for n in tunnel_names if n not in remote_by_if]
    if missing and sys.platform != "win32":
        xfrm_if_ids: Dict[int, str] = {}
        try:
            proc = subprocess.run(["ip", "-j", "-d", "link", "show"], capture_output=True, text=True, timeout=1.5)
            if proc.returncode == 0 and proc.stdout.strip():
                links = json.loads(proc.stdout)
                if isinstance(links, list):
                    for lnk in links:
                        if not isinstance(lnk, dict):
                            continue
                        ifname = lnk.get("ifname", "")
                        if ifname not in wanted or ifname in remote_by_if:
                            continue
                        info_data = (lnk.get("linkinfo") or {}).get("info_data") or {}
                        if not isinstance(info_data, dict):
                            continue
                        rem = str(info_data.get("remote") or "").strip()
                        if rem and rem not in local_wan_ips and rem not in ("0.0.0.0", "::", "any"):
                            remote_by_if[ifname] = rem
                        elif info_data.get("if_id") is not None:
                            try:
                                xfrm_if_ids[int(info_data["if_id"])] = ifname
                            except (ValueError, TypeError):
                                pass
        except Exception:
            pass

        if xfrm_if_ids:
            try:
                proc = subprocess.run(["ip", "-j", "xfrm", "state", "show"], capture_output=True, text=True, timeout=1.5)
                if proc.returncode == 0 and proc.stdout.strip():
                    states = json.loads(proc.stdout)
                    if isinstance(states, list):
                        for st in states:
                            if not isinstance(st, dict):
                                continue
                            raw_ifid = st.get("if_id")
                            if raw_ifid is None:
                                continue
                            try:
                                if_id = int(raw_ifid, 0) if isinstance(raw_ifid, str) else int(raw_ifid)
                            except (ValueError, TypeError):
                                continue
                            ifname = xfrm_if_ids.get(if_id)
                            if not ifname or ifname in remote_by_if:
                                continue
                            saddr = str((st.get("id") or {}).get("saddr") or st.get("src") or "").strip()
                            daddr = str((st.get("id") or {}).get("daddr") or st.get("dst") or "").strip()
                            candidate = ""
                            if daddr and daddr not in local_wan_ips and daddr not in ("0.0.0.0", "::"):
                                candidate = daddr
                            elif saddr and saddr not in local_wan_ips and saddr not in ("0.0.0.0", "::"):
                                candidate = saddr
                            if candidate:
                                remote_by_if[ifname] = candidate
            except Exception:
                pass

    # 3. Enrich with friendly node label from registered SSH nodes if available
    label_by_ip: Dict[str, str] = {}
    if remote_by_if:
        try:
            from core.ssh_nodes import load_nodes_store
            for node in load_nodes_store():
                host = str(node.get("host") or "").strip().strip("[]")
                lbl = str(node.get("label") or "").strip()
                if host and lbl:
                    label_by_ip[host] = lbl
        except Exception:
            pass

    return remote_by_if, label_by_ip


def _discover_tunnel_directions(
    tunnel_names: List[str],
    local_ips_by_name: Dict[str, str],
    backhaul_dir: str = "/etc/backhaul",
) -> Dict[str, str]:
    """Detects 'direct' or 'reverse' mode for ESP, TCP-TUN, and UDP-ROTATE interfaces."""
    wanted = {n for n in tunnel_names if n}
    directions: Dict[str, str] = {}
    if not wanted:
        return directions

    swan_dir = "/etc/swanctl/conf.d"
    for swan_cfg in glob.glob(os.path.join(swan_dir, "esp-tun-*.conf")):
        m_id = re.search(r"/esp-tun-(\d+)\.conf$", swan_cfg.replace("\\", "/"))
        if not m_id:
            continue
        ifname = f"esp{m_id.group(1)}"
        if ifname not in wanted:
            continue
        txt = _read_text_quiet(swan_cfg)
        m_sa = re.search(r"^\s*start_action\s*=\s*(start|none)\b", txt, re.M)
        m_lt = re.search(r"^\s*local_ts\s*=\s*(\S+)", txt, re.M)
        if m_sa:
            sa = m_sa.group(1).lower()
            is_iran = (m_lt and m_lt.group(1).strip() == "0.0.0.0/0") or local_ips_by_name.get(ifname, "").endswith(".1")
            directions[ifname] = "reverse" if ((is_iran and sa == "none") or (not is_iran and sa == "start")) else "direct"

    for cfg_glob in ("/etc/tcptun/tcptun-*.conf", "/etc/udptun/udptun-*.conf", "/etc/bpftun/bpftun-*.conf"):
        for cfg_path in glob.glob(cfg_glob):
            txt = _read_text_quiet(cfg_path)
            m_if = re.search(r"^\s*IFNAME\s*=\s*([^\s#]+)", txt, re.M)
            m_dir = re.search(r"^\s*DIRECTION\s*=\s*(direct|reverse)\b", txt, re.M)
            if m_if and m_dir and m_if.group(1) in wanted:
                directions[m_if.group(1)] = m_dir.group(1).lower()

    for unit_glob, pfx in (("/etc/systemd/system/tcptun*.service", "tcptun"), ("/etc/systemd/system/udptun*.service", "udptun")):
        for unit_path in glob.glob(unit_glob):
            txt = _read_text_quiet(unit_path)
            m_if = _UNIT_IFNAME_RE.search(txt)
            if m_if:
                ifname = m_if.group(1).strip()
            else:
                m_id = re.search(rf"/{pfx}(?:-tunnel-|-)?(\d+)\.service$", unit_path.replace("\\", "/"))
                ifname = f"{pfx}{m_id.group(1)}" if m_id else ""
            if not ifname or ifname not in wanted or ifname in directions:
                continue
            m_mode = re.search(r"--mode\s+(server|client)\b", txt)
            if m_mode:
                local_ip = local_ips_by_name.get(ifname, "")
                if not local_ip or not (local_ip.endswith(".1") or local_ip.endswith(".2")):
                    continue
                mode = m_mode.group(1).lower()
                is_iran = local_ip.endswith(".1")
                directions[ifname] = "reverse" if ((is_iran and mode == "server") or (not is_iran and mode == "client")) else "direct"

    for ifname, bh_vals in _discover_backhaul_env_map(backhaul_dir).items():
        if ifname in wanted and ifname not in directions:
            d_val = (bh_vals.get("DIRECTION") or "").strip().lower()
            if d_val in ("direct", "reverse"):
                directions[ifname] = d_val

    for ifname, dc_vals in _discover_dcpi_env_map().items():
        if ifname in wanted and ifname not in directions:
            d_val = (dc_vals.get("DIRECTION") or "").strip().lower()
            if d_val in ("direct", "reverse"):
                directions[ifname] = d_val
    return directions


def _parse_xhttp_env_file(path: str) -> Dict[str, str]:
    """Parses KEY=VALUE entries from an XHTTP-SPLIT environment file."""
    vals: Dict[str, str] = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(r"^\s*([A-Z0-9_]+)\s*=\s*(.+?)\s*$", line)
                if m:
                    vals[m.group(1)] = m.group(2).split("#", 1)[0].strip().strip('"').strip("'")
    except Exception:
        pass
    return vals


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def get_local_xhttp_reserved_ports(
    env_dir: str = "/etc/xhttp-split",
    exclude_tunnel_id: Optional[int] = None,
    tunnels_path_override: Optional[str] = None,
) -> Dict[int, Dict[str, Any]]:
    """Returns host TCP ports bound by local XHTTP-SPLIT relays, mapped to relay metadata."""
    reserved: Dict[int, Dict[str, Any]] = {}
    if env_dir and os.path.isdir(env_dir):
        for cfg_path in sorted(glob.glob(os.path.join(env_dir, "xhttp-*.env"))):
            m = re.search(r"/xhttp-(\d+)\.env$", cfg_path.replace("\\", "/"))
            if not m:
                continue
            tid = int(m.group(1))
            if exclude_tunnel_id is not None and tid == exclude_tunnel_id:
                continue
            v = _parse_xhttp_env_file(cfg_path)
            role = (v.get("ROLE") or "iran").lower()
            dir_val = (v.get("DIRECTION") or "direct").lower()
            ifn = v.get("IFNAME") or f"xhttp{tid}"
            if role == "kharej":
                b_port = _safe_int(v.get("PORT"), 9443)
                d_port = _safe_int(v.get("DOWNLOAD_PORT"), 8445)
                if dir_val != "reverse" and 1 <= b_port <= 65535:
                    reserved[b_port] = {"id": tid, "ifname": ifn, "role": role, "port_role": "backhaul_port"}
                if 1 <= d_port <= 65535:
                    reserved[d_port] = {"id": tid, "ifname": ifn, "role": role, "port_role": "download_port"}
            else:
                p_port = _safe_int(v.get("PUBLIC_PORT"), 443)
                b_port = _safe_int(v.get("PORT"), 9443)
                if 1 <= p_port <= 65535:
                    reserved[p_port] = {"id": tid, "ifname": ifn, "role": role, "port_role": "public_port"}
                if dir_val == "reverse" and 1 <= b_port <= 65535:
                    reserved[b_port] = {"id": tid, "ifname": ifn, "role": role, "port_role": "backhaul_port"}

    # Include managed primary records in case a relay is configured/pending restart.
    tunnels_file = tunnels_path_override or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "tunnels.json")
    for candidate in ([tunnels_path_override] if tunnels_path_override else ["/etc/xforwarder/tunnels.json", tunnels_file]):
        if not candidate or not os.path.isfile(candidate):
            continue
        try:
            with open(candidate, "r", encoding="utf-8") as tf:
                rows = json.load(tf)
            if isinstance(rows, list):
                for rec in rows:
                    if not isinstance(rec, dict) or rec.get("protocol") != "xhttp_split":
                        continue
                    tid = _safe_int(rec.get("tunnel_id"), 0)
                    if exclude_tunnel_id is not None and tid == exclude_tunnel_id:
                        continue
                    ifn = f"xhttp{tid}" if tid > 0 else "xhttp"
                    dir_val = str(rec.get("direction") or "direct").lower()
                    if rec.get("iran_node_id") == "primary":
                        pp = _safe_int(rec.get("public_port"), 443)
                        bp = _safe_int(rec.get("port"), 9443)
                        if 1 <= pp <= 65535 and pp not in reserved:
                            reserved[pp] = {"id": tid, "ifname": ifn, "role": "iran", "port_role": "public_port"}
                        if dir_val == "reverse" and 1 <= bp <= 65535 and bp not in reserved:
                            reserved[bp] = {"id": tid, "ifname": ifn, "role": "iran", "port_role": "backhaul_port"}
                    if rec.get("kharej_node_id") == "primary":
                        bp = _safe_int(rec.get("port"), 9443)
                        dp = _safe_int(rec.get("download_port"), 8445)
                        if dir_val != "reverse" and 1 <= bp <= 65535 and bp not in reserved:
                            reserved[bp] = {"id": tid, "ifname": ifn, "role": "kharej", "port_role": "backhaul_port"}
                        if 1 <= dp <= 65535 and dp not in reserved:
                            reserved[dp] = {"id": tid, "ifname": ifn, "role": "kharej", "port_role": "download_port"}
            break
        except Exception:
            continue
    return reserved


def _fetch_local_xhttp_status(status_port: int) -> Dict[str, Any]:
    """Queries the local xhttp-split loopback /status endpoint with a 0.5s ceiling."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{status_port}/status", timeout=0.5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def discover_local_xhttp_relays(
    env_dir: str = "/etc/xhttp-split",
    status_fetcher: Optional[Callable[[int], Dict[str, Any]]] = None,
    svc_checker: Optional[Callable[[str], str]] = None,
) -> List[Dict[str, Any]]:
    """Discovers local L7 XHTTP Split-Upload relay services with live upload/download telemetry."""
    if not env_dir or not os.path.isdir(env_dir):
        return []
    fetcher = status_fetcher or _fetch_local_xhttp_status

    def _default_svc_check(svc_name: str) -> str:
        if sys.platform == "win32":
            return "unknown"
        try:
            r = subprocess.run(["systemctl", "is-active", svc_name], capture_output=True, text=True, timeout=1.5)
            return (r.stdout or "").strip() or "inactive"
        except Exception:
            return "unknown"

    svc_fn = svc_checker or _default_svc_check

    # Opportunistically read cached paired remote endpoints (zero SSH calls) to enrich download volume.
    cached_by_id: Dict[int, Dict[str, Any]] = {}
    td_mod = sys.modules.get("core.tunnel_discovery")
    if td_mod is not None:
        try:
            with td_mod._DISCOVERY_CACHE_LOCK:
                c_data = td_mod._DISCOVERY_CACHE.get("data")
                for pt in (c_data or {}).get("tunnels") or []:
                    if isinstance(pt, dict) and pt.get("protocol") == "xhttp_split":
                        kh_ep = pt.get("kharej") or {}
                        ir_ep = pt.get("iran") or {}
                        eid = _safe_int(ir_ep.get("id") or kh_ep.get("id"), 0)
                        if eid > 0:
                            cached_by_id[eid] = pt
        except Exception:
            pass

    relays: List[Dict[str, Any]] = []
    now_mono = time.monotonic()
    for cfg_path in sorted(glob.glob(os.path.join(env_dir, "xhttp-*.env"))):
        m = re.search(r"/xhttp-(\d+)\.env$", cfg_path.replace("\\", "/"))
        if not m:
            continue
        tid = int(m.group(1))
        v = _parse_xhttp_env_file(cfg_path)
        role = (v.get("ROLE") or "iran").lower()
        mode = (v.get("MODE") or ("exit" if role == "kharej" else "upload")).lower()
        ifname = v.get("IFNAME") or f"xhttp{tid}"
        svc_name = f"xhttp-split-{tid}.service"
        status_p = _safe_int(v.get("STATUS_PORT"), 19180 + tid)
        st_state = svc_fn(svc_name)
        live = fetcher(status_p) if status_p > 0 else {}

        local_up_bytes = _safe_int(live.get("upload_bytes"), 0)
        local_dl_bytes = _safe_int(live.get("download_bytes"), 0)
        peer_up_bytes = _safe_int(live.get("peer_upload_bytes"), 0)
        peer_dl_bytes = _safe_int(live.get("peer_download_bytes"), 0)
        # Keep local server telemetry strictly scoped to this host's own traffic.
        up_bytes = local_up_bytes
        dl_bytes = local_dl_bytes
        act_streams = _safe_int(live.get("active_streams"), 0)

        rate_key = f"xhttp:{tid}"
        rx_rate = 0.0
        tx_rate = 0.0
        with _TUNNEL_IO_LOCK:
            prev = _TUNNEL_IO_PREV.get(rate_key)
            if prev and now_mono > prev[2]:
                dt = now_mono - prev[2]
                rx_rate = round(max(0.0, (dl_bytes - prev[0]) / dt), 1)
                tx_rate = round(max(0.0, (up_bytes - prev[1]) / dt), 1)
            _TUNNEL_IO_PREV[rate_key] = (dl_bytes, up_bytes, now_mono)

        relays.append({
            "id": tid,
            "ifname": ifname,
            "protocol": "xhttp_split",
            "role": role,
            "mode": mode,
            "service": svc_name,
            "state": "UP" if (st_state == "active" or live.get("ok")) else "DOWN",
            "status": st_state,
            "public_port": _safe_int(v.get("PUBLIC_PORT"), 443),
            "port": _safe_int(v.get("PORT"), 9443),
            "download_port": _safe_int(v.get("DOWNLOAD_PORT"), 8445),
            "route_path": v.get("ROUTE_PATH", "/xhttp"),
            "inbound_target": v.get("INBOUND_TARGET", "127.0.0.1:19101"),
            "local_real": v.get("LOCAL_REAL", ""),
            "remote_real": v.get("REMOTE_REAL", ""),
            "upload_domain": v.get("UPLOAD_DOMAIN", ""),
            "download_domain": v.get("DOWNLOAD_DOMAIN", ""),
            "active_streams": act_streams,
            "accepted_streams": _safe_int(live.get("accepted_streams"), 0),
            "upstream_errors": _safe_int(live.get("upstream_errors"), 0),
            "backhaul_rotations": _safe_int(live.get("backhaul_rotations"), 0),
            "uptime_seconds": _safe_int(live.get("uptime_seconds"), 0),
            "upload_bytes": up_bytes,
            "download_bytes": dl_bytes,
            "local_upload_bytes": local_up_bytes,
            "local_download_bytes": local_dl_bytes,
            "peer_upload_bytes": peer_up_bytes,
            "peer_download_bytes": peer_dl_bytes,
            "rx_rate_bps": rx_rate,
            "tx_rate_bps": tx_rate,
        })
    return relays


def get_network_interfaces_info(config_loader_fn: Optional[Any] = None) -> Dict[str, Any]:
    """
    Discovers all network interfaces, identifying server WAN IPs and all tunnel/virtual interfaces
    (e.g. ipip, gre, ftcp, awg, wireguard) with real-time ping probes and caching.
    """
    now = time.time()
    with _NET_LOCK:
        if _NET_CACHE["data"] and now < _NET_CACHE["expires"]:
            return _NET_CACHE["data"]

    server_ips: List[Dict[str, Any]] = []
    tunnel_interfaces: List[Dict[str, Any]] = []
    bh_env_map: Optional[Dict[str, Dict[str, str]]] = None
    bpftun_conf_map: Optional[Dict[str, Dict[str, str]]] = None
    nonetun_env_map: Optional[Dict[str, Dict[str, str]]] = None
    primary_iface = "eth0"

    # 1. Detect primary WAN interface
    cfg_fn = config_loader_fn or load_config
    cfg = cfg_fn()
    cfg_wan = cfg.get("wan_interface", "auto")
    if cfg_wan and cfg_wan != "auto":
        primary_iface = cfg_wan
    elif sys.platform != "win32":
        try:
            out = subprocess.check_output(["ip", "-o", "route", "show", "default"], text=True, stderr=subprocess.DEVNULL).strip()
            parts = out.split()
            if "dev" in parts:
                idx = parts.index("dev")
                if idx + 1 < len(parts):
                    primary_iface = parts[idx + 1]
        except Exception:
            pass

    # 2. Get interface list via ip -j addr show (modern iproute2)
    if_data = []
    if sys.platform != "win32":
        try:
            out = subprocess.check_output(["ip", "-j", "addr", "show"], text=True, stderr=subprocess.DEVNULL)
            if_data = json.loads(out)
        except Exception:
            pass

        # Fallback to ip -o addr show if ip -j failed
        if not if_data:
            try:
                out = subprocess.check_output(["ip", "-o", "addr", "show"], text=True, stderr=subprocess.DEVNULL)
                for line in out.splitlines():
                    tokens = line.split()
                    if len(tokens) >= 4:
                        ifname = tokens[1].strip()
                        if is_ignored_interface(ifname):
                            continue
                        family = tokens[2].strip()
                        if family not in ("inet", "inet6"):
                            continue
                        local = ""
                        peer = ""
                        if "peer" in tokens:
                            p_idx = tokens.index("peer")
                            local = tokens[p_idx - 1].split("/")[0]
                            peer = tokens[p_idx + 1].split("/")[0]
                        else:
                            local = tokens[3].split("/")[0]

                        found = next((x for x in if_data if x["ifname"] == ifname), None)
                        if not found:
                            found = {"ifname": ifname, "flags": ["UP"], "operstate": "UP", "addr_info": []}
                            if_data.append(found)
                        found["addr_info"].append({
                            "family": family,
                            "local": local,
                            "address": peer,
                            "scope": "global" if "scope global" in line else "local"
                        })
            except Exception:
                pass

    # Collect known rule destination targets to match unpeered tunnels
    known_targets = []
    for r in cfg.get("rules", []):
        for d in r.get("destinations", []):
            t = str(d.get("target", "")).strip()
            if t and t not in known_targets:
                known_targets.append(t)

    # Process discovered interfaces
    for item in if_data:
        ifname = item.get("ifname", "")
        if is_ignored_interface(ifname):
            continue

        flags = item.get("flags", [])
        is_up = ("UP" in flags) or (item.get("operstate", "").upper() == "UP")
        addr_info = item.get("addr_info", [])

        # Filter and categorize
        if ifname == primary_iface:
            # Server WAN interface IP(s)
            for a in addr_info:
                ip = a.get("local", "")
                family = a.get("family", "")
                scope = a.get("scope", "")
                if ip and scope == "global" and not ip.startswith("fe80:") and not ip.startswith("127."):
                    server_ips.append({
                        "ip": ip,
                        "version": 6 if family == "inet6" else 4,
                        "interface": ifname,
                        "is_primary": True
                    })
        else:
            # Secondary / Tunnel Interface
            local_ip = ""
            peer_ip = ""
            ip_version = 4
            for a in addr_info:
                if a.get("scope") == "global" or not local_ip:
                    local_ip = a.get("local", "")
                    addr = a.get("address", "")
                    if addr and addr != local_ip:
                        peer_ip = addr
                    if a.get("family") == "inet6":
                        ip_version = 6

            # Determine tunnel friendly type
            link_type = item.get("link_type", "")
            lower_name = ifname.lower()
            bpf_carrier = ""
            if "ipip" in lower_name or link_type == "ipip":
                friendly_type = "IPIP Tunnel"
            elif "gre" in lower_name or link_type == "gre":
                friendly_type = "GRE Tunnel"
            elif "ftcp" in lower_name:
                friendly_type = "FakeTCP Tunnel"
            elif "awg" in lower_name:
                friendly_type = "AmneziaWG Tunnel"
            elif "wg" in lower_name or link_type == "wireguard":
                friendly_type = "WireGuard Tunnel"
            elif "tcptun" in lower_name:
                friendly_type = "TCP-TUN Tunnel"
            elif "udptun" in lower_name:
                friendly_type = "UDP-ROTATE Tunnel"
            elif "bpftun" in lower_name:
                if bpftun_conf_map is None:
                    bpftun_conf_map = _discover_bpftun_conf_map()
                bpf_meta = bpftun_conf_map.get(ifname) or {}
                raw_carrier = (bpf_meta.get("CARRIER") or "").strip().lower()
                if raw_carrier in ("esp-slim", "quic-udp", "fake-tcp"):
                    bpf_carrier = raw_carrier
                    friendly_type = f"BPF-TUN / {bpf_carrier} Tunnel"
                else:
                    friendly_type = "BPF-TUN Tunnel"
            elif "nonet" in lower_name:
                if nonetun_env_map is None:
                    nonetun_env_map = _discover_nonetun_env_map()
                nt_meta = nonetun_env_map.get(ifname) or {}
                nt_prof = (nt_meta.get("IPX_PROFILE") or "").strip().upper()
                friendly_type = f"NONE-TUN / IPX-{nt_prof}" if nt_prof else "NONE-TUN (Raw IPX)"
            elif lower_name.startswith("dcvip"):
                friendly_type = "DaggerCore DCPI"
            elif "tun" in lower_name:
                friendly_type = "L3 Tunnel"
            elif "tap" in lower_name:
                friendly_type = "L2 TAP"
            elif "gnv" in lower_name or "geneve" in link_type:
                friendly_type = "Geneve Tunnel"
            elif "vxlan" in lower_name or "vxlan" in link_type:
                friendly_type = "VXLAN Tunnel"
            elif "esp" in lower_name or "xfrm" in lower_name or link_type == "xfrm":
                friendly_type = "IPsec ESP / XFRM Tunnel"
            elif _BH_IFACE_RE.match(lower_name) or "backhaul" in lower_name:
                if bh_env_map is None:
                    bh_env_map = _discover_backhaul_env_map()
                bh_meta = bh_env_map.get(ifname) or {}
                bh_encap = (bh_meta.get("ENCAPSULATION") or "").strip().lower()
                bh_prof = (bh_meta.get("IPX_PROFILE") or "").strip().upper()
                if bh_encap == "ipx":
                    friendly_type = f"Backhaul / IPX-{bh_prof or 'RAW'} Tunnel"
                elif bh_encap == "tcp":
                    friendly_type = "Backhaul / TCP Tunnel"
                else:
                    friendly_type = "Backhaul Tunnel"
            else:
                friendly_type = "Virtual Tunnel"

            # Determine best ping target and peer endpoint
            target_to_ping = peer_ip
            if not target_to_ping and local_ip:
                if ip_version == 4:
                    parts = local_ip.split(".")
                    if len(parts) == 4:
                        prefix = f"{parts[0]}.{parts[1]}.{parts[2]}."
                        matched = next((kt for kt in known_targets if kt.startswith(prefix) and kt != local_ip), None)
                        if matched:
                            target_to_ping = matched
                        else:
                            try:
                                last_oct = int(parts[3])
                                if last_oct % 4 == 1:
                                    target_to_ping = f"{prefix}{last_oct + 1}"
                                elif last_oct % 4 == 2:
                                    target_to_ping = f"{prefix}{last_oct - 1}"
                            except ValueError:
                                pass
                elif ip_version == 6:
                    matched = next((kt for kt in known_targets if kt != local_ip and kt.split("::")[0] == local_ip.split("::")[0]), None)
                    if matched:
                        target_to_ping = matched
                    elif local_ip.endswith("::1"):
                        target_to_ping = local_ip[:-1] + "2"
                    elif local_ip.endswith("::2"):
                        target_to_ping = local_ip[:-1] + "1"

            if target_to_ping and not peer_ip:
                peer_ip = target_to_ping

            if not local_ip and not peer_ip and not is_up:
                continue

            tun_entry: Dict[str, Any] = {
                "name": ifname,
                "ip": local_ip or "No IP assigned",
                "peer_ip": peer_ip,
                "remote_ip": "",
                "remote_label": "",
                "version": ip_version,
                "state": "UP" if is_up else "DOWN",
                "type": friendly_type,
                "mtu": item.get("mtu", 1500),
                "target_to_ping": target_to_ping,
                "reachable": False,
                "latency_ms": None
            }
            if bpf_carrier:
                tun_entry["carrier"] = bpf_carrier
            tunnel_interfaces.append(tun_entry)

    if tunnel_interfaces:
        wan_ip_set = {str(s.get("ip") or "").strip() for s in server_ips if s.get("ip")}
        remote_by_if, label_by_ip = _discover_tunnel_remote_endpoints(
            [str(t["name"]) for t in tunnel_interfaces if t.get("name")],
            wan_ip_set,
        )
        dir_by_if = _discover_tunnel_directions(
            [str(t["name"]) for t in tunnel_interfaces if t.get("name")],
            {str(t["name"]): str(t.get("ip") or "") for t in tunnel_interfaces if t.get("name")},
        )
        for t_info in tunnel_interfaces:
            rem_ip = remote_by_if.get(t_info["name"], "")
            t_info["remote_ip"] = rem_ip
            t_info["remote_label"] = label_by_ip.get(rem_ip, "") if rem_ip else ""
            if t_info["name"] in dir_by_if:
                t_info["direction"] = dir_by_if[t_info["name"]]

    # Ping tunnels in parallel (bounded timeout)
    threads = []
    def do_ping(tunnel):
        target = tunnel.get("target_to_ping")
        if target and tunnel.get("state") == "UP":
            ok, lat = ping_target(target, tunnel.get("name"))
            tunnel["reachable"] = ok
            tunnel["latency_ms"] = lat
        else:
            tunnel["reachable"] = False
            tunnel["latency_ms"] = None

    for t_info in tunnel_interfaces:
        th = threading.Thread(target=do_ping, args=(t_info,), daemon=True)
        threads.append(th)
        th.start()

    for th in threads:
        th.join(timeout=1.2)

    # Sample per-tunnel live RX/TX byte rates from /proc/net/dev
    if tunnel_interfaces and os.path.exists("/proc/net/dev"):
        try:
            now_ts = time.monotonic()
            dev_bytes: Dict[str, Tuple[int, int]] = {}
            with open("/proc/net/dev", "r", encoding="utf-8") as f:
                for line in f:
                    if ":" not in line:
                        continue
                    iface, data = line.split(":", 1)
                    ifname = iface.strip()
                    fields = data.split()
                    if len(fields) >= 9:
                        try:
                            dev_bytes[ifname] = (int(fields[0]), int(fields[8]))
                        except ValueError:
                            pass
            with _TUNNEL_IO_LOCK:
                for t_info in tunnel_interfaces:
                    ifname = str(t_info.get("name") or "")
                    cur = dev_bytes.get(ifname)
                    if not cur:
                        t_info["rx_rate_bps"] = 0.0
                        t_info["tx_rate_bps"] = 0.0
                        continue
                    rx_b, tx_b = cur
                    prev = _TUNNEL_IO_PREV.get(ifname)
                    if prev and now_ts > prev[2]:
                        dt = now_ts - prev[2]
                        t_info["rx_rate_bps"] = round(max(0.0, (rx_b - prev[0]) / dt), 1)
                        t_info["tx_rate_bps"] = round(max(0.0, (tx_b - prev[1]) / dt), 1)
                    else:
                        t_info["rx_rate_bps"] = 0.0
                        t_info["tx_rate_bps"] = 0.0
                    _TUNNEL_IO_PREV[ifname] = (rx_b, tx_b, now_ts)
        except Exception:
            pass

    if not server_ips:
        try:
            hostname = socket.gethostname()
            host_ips = socket.gethostbyname_ex(hostname)[2]
            for hip in host_ips:
                if not hip.startswith("127.") and not hip.startswith("169.254."):
                    server_ips.append({
                        "ip": hip,
                        "version": 4,
                        "interface": primary_iface,
                        "is_primary": True
                    })
        except Exception:
            pass

    result = {
        "primary_interface": primary_iface,
        "server_ips": server_ips,
        "tunnel_interfaces": tunnel_interfaces,
        "xhttp_relays": discover_local_xhttp_relays(),
        "updated_at": now
    }

    with _NET_LOCK:
        _NET_CACHE["data"] = result
        _NET_CACHE["expires"] = now + 20.0  # 20-second cache TTL

    return result
