#!/usr/bin/env python3
"""
XForwarder - Kernel & Network Performance Optimizer
Adaptive BBR, fq qdisc, conntrack scaling, MTU probing, and ESP/DSR-safe rp_filter=0 tuning.
Supports both incremental optimization and clean backup-first reset of legacy/conflicting configs.
Native Python Standard Library only.
"""

import os
import sys
import re
import glob
import json
import time
import uuid
import select
import socket
import struct
import shutil
import threading
import ipaddress
import subprocess
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

try:
    from core.firewall import _find_system_bin, ensure_fq_qdisc, IFACE_NAME_REGEX, DSR_SYSCTL_CONF_PATH
except ImportError:
    from firewall import _find_system_bin, ensure_fq_qdisc, IFACE_NAME_REGEX, DSR_SYSCTL_CONF_PATH


XFW_SYSCTL_CONF_PATH = "/etc/sysctl.d/99-xforwarder.conf"
SYSCTL_CONF_PATH = "/etc/sysctl.conf"
SYSCTL_D_DIR = "/etc/sysctl.d"
ETC_MODULES_PATH = "/etc/modules"
MODULES_LOAD_DIR = "/etc/modules-load.d"
HAPROXY_OVERRIDE_PATH = "/etc/systemd/system/haproxy.service.d/override.conf"
LIMITS_CONF_PATH = "/etc/security/limits.conf"
DEFAULT_BACKUP_DIR = "/etc/xforwarder/backups"

_LIMITS_BEGIN_MARKER = "# BEGIN XFORWARDER LIMITS"
_LIMITS_END_MARKER = "# END XFORWARDER LIMITS"
_XFW_LIMITS_SPECS: Tuple[Tuple[str, str, str, str], ...] = (
    ("*", "soft", "nofile", "1048576"),
    ("*", "hard", "nofile", "1048576"),
    ("*", "soft", "nproc", "65535"),
    ("*", "hard", "nproc", "65535"),
    ("root", "soft", "nofile", "1048576"),
    ("root", "hard", "nofile", "1048576"),
)

# Distro-owned sysctl drop-ins that must never be deleted during reset
_DISTRO_SYSCTL_PREFIXES = ("10-", "30-", "50-", "99-cloudimg", "99-sysctl", "README")
_MANAGED_CONFLICT_KEYS = (
    "net.ipv4.conf.all.rp_filter",
    "net.ipv4.conf.default.rp_filter",
    "net.ipv4.tcp_congestion_control",
    "net.core.default_qdisc",
    "net.ipv4.ip_forward",
    "net.netfilter.nf_conntrack_max",
    "net.netfilter.nf_conntrack_buckets",
    "net.core.rmem_max",
    "net.core.wmem_max",
    "net.ipv4.tcp_rmem",
    "net.ipv4.tcp_wmem",
    "net.ipv4.tcp_mem",
    "net.ipv4.tcp_orphan_retries",
    "net.ipv4.tcp_notsent_lowat",
    "net.ipv4.tcp_autocorking",
    "net.ipv4.tcp_mtu_probing",
    "net.ipv4.route.min_pmtu",
    "net.ipv4.route.mtu_expires",
    "net.core.rps_sock_flow_entries",
    "vm.min_free_kbytes",
)


def _atomic_write_text(path: str, content: str) -> None:
    """Writes text file atomically using temporary file + os.replace."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    os.replace(tmp_path, path)


def _read_text_safe(path: str) -> Optional[str]:
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                return f.read().strip()
    except Exception:
        pass
    return None


def _read_sysctl_proc(key: str, proc_sys_root: str = "/proc/sys") -> Optional[str]:
    rel = key.replace(".", "/")
    return _read_text_safe(os.path.join(proc_sys_root, rel))


def _proc_sysctl_exists(key: str, proc_sys_root: str = "/proc/sys") -> bool:
    rel = key.replace(".", "/")
    return os.path.exists(os.path.join(proc_sys_root, rel))


def detect_system_capacity(meminfo_path: str = "/proc/meminfo") -> Tuple[int, int]:
    """Returns `(mem_mb, cpu_cores)` using /proc/meminfo with safe fallbacks."""
    mem_mb = 1024
    raw = _read_text_safe(meminfo_path)
    if raw:
        m = re.search(r"MemTotal:\s+(\d+)\s+kB", raw)
        if m:
            try:
                mem_mb = max(128, int(round(int(m.group(1)) / 1024.0)))
            except Exception:
                pass
    cores = max(1, int(os.cpu_count() or 1))
    return mem_mb, cores


def compute_tuning_profile(mem_mb: int, cpu_cores: int) -> Dict[str, Any]:
    """
    Computes adaptive kernel tuning parameters scaled by host RAM tier,
    including proportional global `tcp_mem` pressure bounds to prevent
    high-concurrency relay nodes from hitting kernel TCP memory pressure.
    """
    if isinstance(mem_mb, bool):
        mem_mb = 1024
    else:
        try:
            mem_mb = int(mem_mb)
        except (TypeError, ValueError):
            mem_mb = 1024
    if mem_mb <= 0:
        mem_mb = 1024
    mem_mb = max(128, mem_mb)

    if isinstance(cpu_cores, bool):
        cpu_cores = 1
    else:
        try:
            cpu_cores = int(cpu_cores)
        except (TypeError, ValueError):
            cpu_cores = 1
    cpu_cores = max(1, cpu_cores)

    if mem_mb < 1000:
        tier = "tier1_low"
        tier_label = "Small VPS (<1 GB RAM)"
        maxconn = 15000
        rmem_def = 131072
        rmem_max = 16777216       # 16 MB
        conntrack_max = 131072
        somaxconn = 32768
        syn_backlog = 8192
        tw_buckets = 262144
        min_free_kbytes = 32768   # 32 MB
    elif mem_mb < 2500:
        tier = "tier2_medium"
        tier_label = "Medium VPS (1-2.5 GB RAM)"
        maxconn = 35000
        rmem_def = 262144
        rmem_max = 33554432       # 32 MB
        conntrack_max = 262144
        somaxconn = 65535
        syn_backlog = 16384
        tw_buckets = 524288
        min_free_kbytes = 65536   # 64 MB
    elif mem_mb < 4500:
        tier = "tier3_large"
        tier_label = "Large VPS (2.5-4.5 GB RAM)"
        maxconn = 75000
        rmem_def = 262144
        rmem_max = 67108864       # 64 MB
        conntrack_max = 524288
        somaxconn = 65535
        syn_backlog = 32768
        tw_buckets = 1000000
        min_free_kbytes = 65536   # 64 MB
    else:
        tier = "tier4_high"
        tier_label = "High-Spec VPS (>=4.5 GB RAM)"
        maxconn = 150000
        rmem_def = 262144
        rmem_max = 67108864       # 64 MB
        conntrack_max = 1048576
        somaxconn = 65535
        syn_backlog = 32768
        tw_buckets = 1000000
        min_free_kbytes = 131072  # 128 MB

    # Scale global tcp_mem to 25%/37.5%/50% of 4KB RAM pages (without inflating <256MB hosts past 50% RAM).
    total_pages = mem_mb * 256
    tcp_mem_low = max(4096, int(total_pages * 0.25))
    tcp_mem_pressure = max(tcp_mem_low + 4096, int(total_pages * 0.375))
    tcp_mem_max = max(tcp_mem_pressure + 4096, int(total_pages * 0.50))

    return {
        "mem_mb": mem_mb,
        "cpu_cores": cpu_cores,
        "tier": tier,
        "tier_label": tier_label,
        "haproxy_maxconn": maxconn,
        "rmem_def": rmem_def,
        "wmem_def": rmem_def,
        "rmem_max": rmem_max,
        "wmem_max": rmem_max,
        "tcp_mem_low": tcp_mem_low,
        "tcp_mem_pressure": tcp_mem_pressure,
        "tcp_mem_max": tcp_mem_max,
        "conntrack_max": conntrack_max,
        "conntrack_buckets": conntrack_max // 4,
        "somaxconn": somaxconn,
        "syn_backlog": syn_backlog,
        "tw_buckets": tw_buckets,
        "min_free_kbytes": min_free_kbytes,
    }


def _parse_active_sysctl_directives(text: str) -> List[Tuple[str, str]]:
    """Extracts `(key, value)` pairs from non-comment lines of a sysctl config file."""
    pairs: List[Tuple[str, str]] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.split("#", 1)[0].split(";", 1)[0].strip()
        if not line or "=" not in line:
            continue
        k, v = line.split("=", 1)
        clean_k = k.strip()
        clean_v = v.strip()
        if clean_k:
            pairs.append((clean_k, clean_v))
    return pairs


def _detect_wan_iface(run_fn: Optional[Callable] = None) -> str:
    ip_bin = _find_system_bin("ip", ("/sbin", "/usr/sbin", "/bin", "/usr/bin"))
    if not ip_bin or sys.platform == "win32":
        return ""
    runner = run_fn or subprocess.run
    try:
        res = runner(
            [ip_bin, "-o", "-4", "route", "show", "to", "default"],
            capture_output=True, text=True, timeout=2.0, check=False
        )
        m = re.search(r"\bdev\s+([^\s]+)", res.stdout or "")
        if m and IFACE_NAME_REGEX.match(m.group(1)):
            return m.group(1)
    except Exception:
        pass
    return ""


def get_kernel_tuning_status(
    *,
    meminfo_path: str = "/proc/meminfo",
    proc_sys_root: str = "/proc/sys",
    sysctl_conf_path: str = SYSCTL_CONF_PATH,
    sysctl_d_dir: str = SYSCTL_D_DIR,
    xfw_sysctl_path: str = XFW_SYSCTL_CONF_PATH,
    dsr_sysctl_path: str = DSR_SYSCTL_CONF_PATH,
    modules_path: str = ETC_MODULES_PATH,
    limits_conf_path: str = LIMITS_CONF_PATH,
) -> Dict[str, Any]:
    """
    Inspects live kernel tuning metrics and detects legacy/conflicting configurations
    (e.g. `rp_filter=2`, custom `/etc/sysctl.conf`, conflicting `/etc/sysctl.d/*.conf`, duplicate `/etc/modules`).
    """
    mem_mb, cpu_cores = detect_system_capacity(meminfo_path=meminfo_path)
    profile = compute_tuning_profile(mem_mb, cpu_cores)

    ip_forward = _read_sysctl_proc("net.ipv4.ip_forward", proc_sys_root)
    ipv6_forward = _read_sysctl_proc("net.ipv6.conf.all.forwarding", proc_sys_root)
    cc = _read_sysctl_proc("net.ipv4.tcp_congestion_control", proc_sys_root) or "unknown"
    avail_cc = (_read_sysctl_proc("net.ipv4.tcp_available_congestion_control", proc_sys_root) or "").split()
    qdisc = _read_sysctl_proc("net.core.default_qdisc", proc_sys_root) or "unknown"
    rp_all = _read_sysctl_proc("net.ipv4.conf.all.rp_filter", proc_sys_root)
    rp_def = _read_sysctl_proc("net.ipv4.conf.default.rp_filter", proc_sys_root)
    mtu_probing = _read_sysctl_proc("net.ipv4.tcp_mtu_probing", proc_sys_root)
    ct_max = _read_sysctl_proc("net.netfilter.nf_conntrack_max", proc_sys_root)
    rmem_max = _read_sysctl_proc("net.core.rmem_max", proc_sys_root)
    somaxconn = _read_sysctl_proc("net.core.somaxconn", proc_sys_root)
    file_max = _read_sysctl_proc("fs.file-max", proc_sys_root)

    conflicts: List[Dict[str, str]] = []
    conflicting_files: List[str] = []

    if rp_all is not None and rp_all != "0":
        conflicts.append({
            "code": "rp_filter_nonzero",
            "message": f"net.ipv4.conf.all.rp_filter is {rp_all}; ESP Spoof / DSR tunnels require 0.",
        })
    if rp_def is not None and rp_def != "0":
        conflicts.append({
            "code": "rp_filter_default_nonzero",
            "message": f"net.ipv4.conf.default.rp_filter is {rp_def}; DSR recommends 0.",
        })

    # Inspect /etc/sysctl.conf for custom tuning or rp_filter overrides
    sysctl_conf_text = _read_text_safe(sysctl_conf_path)
    sysctl_pairs = _parse_active_sysctl_directives(sysctl_conf_text or "")
    if sysctl_pairs:
        conflicting_files.append(sysctl_conf_path)
        has_rp2 = any(k.endswith(".rp_filter") and v != "0" for k, v in sysctl_pairs)
        conflicts.append({
            "code": "legacy_sysctl_conf",
            "message": (
                f"{sysctl_conf_path} contains {len(sysctl_pairs)} active directive(s)"
                + (" including non-zero rp_filter" if has_rp2 else "")
                + "."
            ),
        })

    # Inspect /etc/sysctl.d/*.conf for third-party overrides
    if os.path.isdir(sysctl_d_dir):
        xfw_base = os.path.basename(xfw_sysctl_path)
        dsr_base = os.path.basename(dsr_sysctl_path)
        for fname in sorted(os.listdir(sysctl_d_dir)):
            if not fname.endswith(".conf"):
                continue
            if fname in (xfw_base, dsr_base) or fname.startswith(_DISTRO_SYSCTL_PREFIXES):
                continue
            fpath = os.path.join(sysctl_d_dir, fname)
            if os.path.islink(fpath) or not os.path.isfile(fpath):
                continue
            f_text = _read_text_safe(fpath) or ""
            f_pairs = _parse_active_sysctl_directives(f_text)
            matched_keys = [k for k, _ in f_pairs if k in _MANAGED_CONFLICT_KEYS or k.endswith(".rp_filter")]
            if matched_keys:
                conflicting_files.append(fpath)
                conflicts.append({
                    "code": "conflicting_sysctl_dropin",
                    "message": f"Conflicting drop-in {fpath} overrides {', '.join(sorted(set(matched_keys))[:3])}.",
                })

    # Inspect /etc/modules for duplicate nf_conntrack lines
    mod_text = _read_text_safe(modules_path)
    duplicate_modules = False
    if mod_text is not None:
        non_comment = [ln.strip() for ln in mod_text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        if non_comment.count("nf_conntrack") > 1:
            duplicate_modules = True
            conflicts.append({
                "code": "duplicate_etc_modules",
                "message": f"{modules_path} has duplicate 'nf_conntrack' entries ({non_comment.count('nf_conntrack')}x).",
            })

    xfw_tuned = os.path.isfile(xfw_sysctl_path)
    limits_info = _check_security_limits_configured(limits_conf_path)
    has_conflict = len(conflicts) > 0
    is_optimal = (
        xfw_tuned
        and ip_forward == "1"
        and (rp_all in (None, "0"))
        and (rp_def in (None, "0"))
        and cc == "bbr"
        and qdisc == "fq"
        and not has_conflict
    )

    return {
        "supported": sys.platform != "win32" and os.path.isdir(proc_sys_root),
        "tuned": xfw_tuned,
        "optimal": is_optimal,
        "previous_tuning_detected": bool(conflicting_files or duplicate_modules),
        "conflicting_files": conflicting_files,
        "duplicate_modules": duplicate_modules,
        "conflicts": conflicts,
        "profile": profile,
        "live": {
            "ip_forward": ip_forward == "1" if ip_forward is not None else None,
            "ipv6_forward": ipv6_forward == "1" if ipv6_forward is not None else None,
            "congestion_control": cc,
            "bbr_available": "bbr" in avail_cc or cc == "bbr",
            "default_qdisc": qdisc,
            "rp_filter_all": int(rp_all) if (rp_all is not None and rp_all.lstrip("-").isdigit()) else None,
            "rp_filter_default": int(rp_def) if (rp_def is not None and rp_def.lstrip("-").isdigit()) else None,
            "mtu_probing": int(mtu_probing) if (mtu_probing is not None and mtu_probing.isdigit()) else None,
            "conntrack_loaded": ct_max is not None,
            "conntrack_max": int(ct_max) if (ct_max is not None and ct_max.isdigit()) else None,
            "rmem_max": int(rmem_max) if (rmem_max is not None and rmem_max.isdigit()) else None,
            "somaxconn": int(somaxconn) if (somaxconn is not None and somaxconn.isdigit()) else None,
            "file_max": int(file_max) if (file_max is not None and file_max.isdigit()) else None,
            "limits_configured": limits_info["configured"],
        },
    }


def _parse_limits_rule(line: str) -> Optional[Tuple[str, str, str, str]]:
    """Parses a non-comment /etc/security/limits.conf rule `<domain> <type> <item> <value>`."""
    stripped = line.split("#", 1)[0].strip()
    if not stripped:
        return None
    parts = stripped.split()
    if len(parts) < 4:
        return None
    return parts[0], parts[1].lower(), parts[2].lower(), parts[3]


def _check_security_limits_configured(limits_conf_path: str) -> Dict[str, Any]:
    """Checks whether effective nofile/nproc limits in limits.conf satisfy XForwarder targets."""
    if not limits_conf_path or not os.path.isfile(limits_conf_path):
        return {"exists": False, "configured": False}
    raw = _read_text_safe(limits_conf_path)
    if raw is None:
        return {"exists": False, "configured": False}
    effective: Dict[Tuple[str, str, str], str] = {}
    for ln in raw.splitlines():
        parsed = _parse_limits_rule(ln)
        if parsed:
            domain, ltype, item, val = parsed
            effective[(domain, ltype, item)] = val
    ok = True
    for domain, ltype, item, target_val in _XFW_LIMITS_SPECS:
        cur = effective.get((domain, ltype, item))
        if cur is None:
            ok = False
            break
        if cur.lower() == "unlimited":
            continue
        if not cur.isdigit() or int(cur) < int(target_val):
            ok = False
            break
    return {"exists": True, "configured": ok}


def _apply_security_limits(
    limits_conf_path: str,
    *,
    reset_existing: bool = False,
    backup_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Idempotently writes XForwarder `nofile` / `nproc` settings into `/etc/security/limits.conf`.
    Uses `# BEGIN XFORWARDER LIMITS` .. `# END XFORWARDER LIMITS` markers at EOF so PAM
    last-match-wins honors `*` and `root` entries while preserving unrelated rules.
    """
    if not limits_conf_path:
        return {"changed": False, "backup_file": None, "removed_conflicts": 0}

    raw = _read_text_safe(limits_conf_path)
    existing_lines = raw.splitlines() if raw is not None else []
    cleaned: List[str] = []
    in_block = False
    removed_conflicts = 0
    # Only strip a managed block range when both BEGIN and END markers pair up; avoids swallowing user lines on malformed edits.
    has_end_marker = any(ln.strip() == _LIMITS_END_MARKER for ln in existing_lines)
    for ln in existing_lines:
        s = ln.strip()
        if s == _LIMITS_BEGIN_MARKER:
            if has_end_marker:
                in_block = True
            continue
        if s == _LIMITS_END_MARKER:
            in_block = False
            continue
        if in_block:
            continue
        if reset_existing:
            parsed = _parse_limits_rule(ln)
            if parsed and parsed[0] in ("*", "root") and parsed[2] in ("nofile", "nproc"):
                removed_conflicts += 1
                continue
        cleaned.append(ln)

    backup_file: Optional[str] = None
    if reset_existing and removed_conflicts > 0 and raw is not None and backup_dir:
        os.makedirs(backup_dir, exist_ok=True)
        backup_file = os.path.join(backup_dir, os.path.basename(limits_conf_path) + ".bak")
        _atomic_write_text(backup_file, raw + "\n")

    while cleaned and not cleaned[-1].strip():
        cleaned.pop()

    block_lines = [_LIMITS_BEGIN_MARKER]
    for domain, ltype, item, val in _XFW_LIMITS_SPECS:
        block_lines.append(f"{domain} {ltype} {item} {val}")
    block_lines.append(_LIMITS_END_MARKER)

    if cleaned:
        new_content = "\n".join(cleaned) + "\n\n" + "\n".join(block_lines) + "\n"
    else:
        new_content = "\n".join(block_lines) + "\n"

    changed = (raw is None) or (new_content.strip() != raw)
    if changed:
        _atomic_write_text(limits_conf_path, new_content)
    return {"changed": changed, "backup_file": backup_file, "removed_conflicts": removed_conflicts}


def _deduplicate_etc_modules(modules_path: str, backup_dir: Optional[str] = None) -> bool:
    """Ensures `nf_conntrack` appears cleanly once in /etc/modules without duplicates."""
    raw = _read_text_safe(modules_path)
    if raw is None:
        # On modern systemd-only hosts /etc/modules may not exist; /etc/modules-load.d handles persistence
        return False

    lines = raw.splitlines()
    if backup_dir:
        os.makedirs(backup_dir, exist_ok=True)
        _atomic_write_text(os.path.join(backup_dir, os.path.basename(modules_path) + ".bak"), raw + "\n")

    seen_modules: Set[str] = set()
    cleaned: List[str] = []
    for ln in lines:
        stripped = ln.strip()
        if not stripped or stripped.startswith("#"):
            cleaned.append(ln)
            continue
        mod_name = stripped.split()[0]
        if mod_name in seen_modules:
            continue
        seen_modules.add(mod_name)
        cleaned.append(stripped)

    if "nf_conntrack" not in seen_modules:
        cleaned.append("nf_conntrack")

    new_content = "\n".join(cleaned).rstrip() + "\n"
    changed = (new_content.strip() != raw.strip())
    if changed:
        _atomic_write_text(modules_path, new_content)
    return changed


def _cleanup_previous_sysctl(
    *,
    sysctl_conf_path: str,
    sysctl_d_dir: str,
    xfw_sysctl_path: str,
    dsr_sysctl_path: str,
    modules_path: str,
    backup_dir: str,
) -> Dict[str, Any]:
    """Backs up and cleans previous conflicting /etc/sysctl.conf, /etc/sysctl.d/*.conf, and duplicate /etc/modules."""
    ts = time.strftime("%Y%m%d-%H%M%S")
    session_bak = os.path.join(backup_dir, f"sysctl_reset_{ts}_{os.getpid()}")
    backed_up: List[str] = []
    removed: List[str] = []

    raw_main = _read_text_safe(sysctl_conf_path)
    if raw_main is not None and _parse_active_sysctl_directives(raw_main):
        os.makedirs(session_bak, exist_ok=True)
        bak_main = os.path.join(session_bak, "sysctl.conf.bak")
        _atomic_write_text(bak_main, raw_main + "\n")
        backed_up.append(bak_main)
        _atomic_write_text(
            sysctl_conf_path,
            "# Reset by XForwarder Kernel Optimizer\n"
            "# Persistent kernel network tuning is managed in /etc/sysctl.d/99-xforwarder.conf\n",
        )
        removed.append(sysctl_conf_path)

    if os.path.isdir(sysctl_d_dir):
        xfw_base = os.path.basename(xfw_sysctl_path)
        dsr_base = os.path.basename(dsr_sysctl_path)
        d_bak_dir = os.path.join(session_bak, "sysctl.d")
        for fname in sorted(os.listdir(sysctl_d_dir)):
            if not fname.endswith(".conf"):
                continue
            if fname in (xfw_base, dsr_base) or fname.startswith(_DISTRO_SYSCTL_PREFIXES):
                continue
            fpath = os.path.join(sysctl_d_dir, fname)
            if os.path.islink(fpath) or not os.path.isfile(fpath):
                continue
            raw_d = _read_text_safe(fpath) or ""
            pairs = _parse_active_sysctl_directives(raw_d)
            if any(k in _MANAGED_CONFLICT_KEYS or k.endswith(".rp_filter") for k, _ in pairs):
                os.makedirs(d_bak_dir, exist_ok=True)
                bak_d = os.path.join(d_bak_dir, fname)
                _atomic_write_text(bak_d, raw_d + "\n")
                backed_up.append(bak_d)
                os.remove(fpath)
                removed.append(fpath)

    mod_deduped = _deduplicate_etc_modules(modules_path, backup_dir=session_bak)
    return {
        "backup_dir": session_bak if backed_up or mod_deduped else None,
        "backed_up_files": backed_up,
        "cleaned_files": removed,
        "modules_deduplicated": mod_deduped,
    }


def _render_xforwarder_sysctl(
    profile: Dict[str, Any],
    *,
    bbr_ok: bool,
    proc_sys_root: str = "/proc/sys",
    active_ifaces: Optional[List[str]] = None,
) -> str:
    """Builds the authoritative ESP/DSR-safe high-performance `/etc/sysctl.d/99-xforwarder.conf` text."""
    lines: List[str] = [
        "# Generated by XForwarder Kernel & Network Optimizer",
        f"# Host Profile: {profile['mem_mb']} MB RAM, {profile['cpu_cores']} vCPU ({profile['tier_label']})",
        "",
        "# --- Forwarding & RP Filter (MUST stay 0 for ESP Spoof / DSR tunnels) ---",
        "net.ipv4.ip_forward = 1",
        "net.ipv4.conf.all.rp_filter = 0",
        "net.ipv4.conf.default.rp_filter = 0",
    ]
    for iface in sorted(set(active_ifaces or [])):
        if IFACE_NAME_REGEX.match(iface):
            lines.append(f"net.ipv4.conf.{iface}.rp_filter = 0")

    if _proc_sysctl_exists("net.ipv6.conf.all.forwarding", proc_sys_root):
        lines.append("net.ipv6.conf.all.forwarding = 1")
    if _proc_sysctl_exists("net.ipv6.conf.default.forwarding", proc_sys_root):
        lines.append("net.ipv6.conf.default.forwarding = 1")

    lines += [
        "",
        "# --- Security & Redirect Hardening ---",
        "net.ipv4.conf.all.accept_source_route = 0",
        "net.ipv4.conf.default.accept_source_route = 0",
        "net.ipv4.conf.all.accept_redirects = 0",
        "net.ipv4.conf.default.accept_redirects = 0",
        "net.ipv4.conf.all.send_redirects = 0",
        "net.ipv4.conf.default.send_redirects = 0",
        "net.ipv4.icmp_echo_ignore_broadcasts = 1",
        "net.ipv4.icmp_ignore_bogus_error_responses = 1",
    ]
    if _proc_sysctl_exists("net.ipv6.conf.all.accept_source_route", proc_sys_root):
        lines += [
            "net.ipv6.conf.all.accept_source_route = 0",
            "net.ipv6.conf.default.accept_source_route = 0",
            "net.ipv6.conf.all.accept_redirects = 0",
            "net.ipv6.conf.default.accept_redirects = 0",
        ]

    if bbr_ok:
        lines += [
            "",
            "# --- TCP Congestion Control (BBR + fq) ---",
            "net.core.default_qdisc = fq",
            "net.ipv4.tcp_congestion_control = bbr",
        ]

    lines += [
        "",
        "# --- Socket Buffers & Queues ---",
        f"net.core.somaxconn = {profile['somaxconn']}",
        "net.core.netdev_max_backlog = 100000",
        f"net.ipv4.tcp_max_syn_backlog = {profile['syn_backlog']}",
        f"net.ipv4.tcp_max_tw_buckets = {profile['tw_buckets']}",
        "net.ipv4.tcp_max_orphans = 262144",
        # Reap FIN-WAIT-1 orphans quickly and raise tcp_mem ceilings to prevent snd_wnd/rcv_ssthresh stalls.
        "net.ipv4.tcp_orphan_retries = 2",
        f"net.core.rmem_default = {profile['rmem_def']}",
        f"net.core.wmem_default = {profile['wmem_def']}",
        f"net.core.rmem_max = {profile['rmem_max']}",
        f"net.core.wmem_max = {profile['wmem_max']}",
        f"net.ipv4.tcp_mem = {profile['tcp_mem_low']} {profile['tcp_mem_pressure']} {profile['tcp_mem_max']}",
        f"net.ipv4.tcp_rmem = 4096 {profile['rmem_def']} {profile['rmem_max']}",
        f"net.ipv4.tcp_wmem = 4096 {profile['wmem_def']} {profile['wmem_max']}",
        "net.ipv4.udp_rmem_min = 16384",
        "net.ipv4.udp_wmem_min = 16384",
        "",
        "# --- TCP Optimization & PMTU Discovery ---",
        "net.ipv4.ip_local_port_range = 20000 65535",
        "net.ipv4.ip_local_reserved_ports = 80,443,2053,2083,2087,2096,8443,9000-9999",
        "net.ipv4.tcp_fastopen = 3",
        "net.ipv4.tcp_fin_timeout = 15",
        "net.ipv4.tcp_tw_reuse = 1",
        "net.ipv4.tcp_window_scaling = 1",
        "net.ipv4.tcp_timestamps = 1",
        "net.ipv4.tcp_sack = 1",
        "net.ipv4.tcp_dsack = 1",
        "net.ipv4.tcp_slow_start_after_idle = 0",
        "net.ipv4.tcp_notsent_lowat = 131072",
        "net.ipv4.tcp_autocorking = 1",
        "net.ipv4.tcp_no_metrics_save = 1",
        "net.ipv4.tcp_moderate_rcvbuf = 1",
        "net.ipv4.tcp_mtu_probing = 0",
        "net.ipv4.route.min_pmtu = 1280",
        "net.ipv4.route.mtu_expires = 60",
        "net.ipv4.tcp_base_mss = 1024",
        "net.ipv4.tcp_keepalive_time = 300",
        "net.ipv4.tcp_keepalive_intvl = 15",
        "net.ipv4.tcp_keepalive_probes = 5",
    ]

    napi_lines = []
    for k, v in (
        ("net.core.netdev_budget", 1200),
        ("net.core.netdev_budget_usecs", 8000),
        ("net.core.dev_weight", 128),
        ("net.core.rps_sock_flow_entries", 32768),
    ):
        if _proc_sysctl_exists(k, proc_sys_root):
            napi_lines.append(f"{k} = {v}")
    if napi_lines:
        lines += ["", "# --- NAPI SoftIRQ Polling Budget ---"] + napi_lines

    jit_lines = []
    for k, v in (
        ("net.core.bpf_jit_enable", 1),
        ("net.core.bpf_jit_kallsyms", 1),
        ("net.core.bpf_jit_harden", 0),
    ):
        if _proc_sysctl_exists(k, proc_sys_root):
            jit_lines.append(f"{k} = {v}")
    if jit_lines:
        lines += ["", "# --- BPF JIT ---"] + jit_lines

    if _proc_sysctl_exists("net.netfilter.nf_conntrack_max", proc_sys_root):
        lines += [
            "",
            "# --- Conntrack Scaling (does not block DSR notrack rules) ---",
            f"net.netfilter.nf_conntrack_max = {profile['conntrack_max']}",
            "net.netfilter.nf_conntrack_tcp_timeout_established = 3600",
            "net.netfilter.nf_conntrack_tcp_timeout_time_wait = 30",
            "net.netfilter.nf_conntrack_tcp_timeout_close_wait = 15",
            "net.netfilter.nf_conntrack_tcp_timeout_fin_wait = 30",
            "net.netfilter.nf_conntrack_udp_timeout = 30",
            "net.netfilter.nf_conntrack_udp_timeout_stream = 60",
        ]

    lines += [
        "",
        "# --- Virtual Memory & File Descriptors ---",
        "vm.swappiness = 10",
        "vm.dirty_ratio = 15",
        "vm.dirty_background_ratio = 5",
        "vm.vfs_cache_pressure = 50",
        f"vm.min_free_kbytes = {profile['min_free_kbytes']}",
        "vm.overcommit_memory = 0",
        "fs.file-max = 2097152",
    ]
    for k, v in (
        ("fs.nr_open", 2097152),
        ("fs.inotify.max_user_watches", 524288),
        ("fs.inotify.max_user_instances", 512),
    ):
        if _proc_sysctl_exists(k, proc_sys_root):
            lines.append(f"{k} = {v}")

    return "\n".join(lines) + "\n"


def apply_kernel_tuning(
    reset_existing: bool = False,
    *,
    meminfo_path: str = "/proc/meminfo",
    proc_sys_root: str = "/proc/sys",
    sysctl_conf_path: str = SYSCTL_CONF_PATH,
    sysctl_d_dir: str = SYSCTL_D_DIR,
    xfw_sysctl_path: str = XFW_SYSCTL_CONF_PATH,
    dsr_sysctl_path: str = DSR_SYSCTL_CONF_PATH,
    modules_path: str = ETC_MODULES_PATH,
    modules_load_dir: str = MODULES_LOAD_DIR,
    haproxy_override_path: str = HAPROXY_OVERRIDE_PATH,
    limits_conf_path: Optional[str] = None,
    backup_dir: str = DEFAULT_BACKUP_DIR,
    hashsize_param_path: str = "/sys/module/nf_conntrack/parameters/hashsize",
    run_fn: Optional[Callable] = None,
) -> Dict[str, Any]:
    """
    Applies the XForwarder ESP/DSR-safe kernel & network optimization profile.
    When `reset_existing=True`, backs up and clears conflicting `/etc/sysctl.conf`,
    third-party `/etc/sysctl.d/*.conf`, and duplicate `/etc/modules` entries first.
    """
    if sys.platform == "win32" and proc_sys_root == "/proc/sys":
        return {"ok": False, "error": "Kernel sysctl optimization requires a Linux host."}

    runner = run_fn or subprocess.run
    warnings: List[str] = []
    reset_report: Dict[str, Any] = {
        "performed": bool(reset_existing),
        "backup_dir": None,
        "backed_up_files": [],
        "cleaned_files": [],
        "modules_deduplicated": False,
    }

    if reset_existing:
        reset_report = {
            "performed": True,
            **_cleanup_previous_sysctl(
                sysctl_conf_path=sysctl_conf_path,
                sysctl_d_dir=sysctl_d_dir,
                xfw_sysctl_path=xfw_sysctl_path,
                dsr_sysctl_path=dsr_sysctl_path,
                modules_path=modules_path,
                backup_dir=backup_dir,
            ),
        }

    # 1. Load nf_conntrack + tcp_bbr safely & deduplicate module persistence
    modprobe_bin = _find_system_bin("modprobe", ("/sbin", "/usr/sbin", "/bin", "/usr/bin"))
    if modprobe_bin:
        for mod_name in ("nf_conntrack", "tcp_bbr"):
            try:
                runner([modprobe_bin, mod_name], capture_output=True, text=True, timeout=3.0, check=False)
            except Exception:
                pass

    # Always deduplicate /etc/modules if nf_conntrack is duplicated, or ensure clean single entry
    if _deduplicate_etc_modules(modules_path):
        reset_report["modules_deduplicated"] = True

    avail_cc_raw = _read_sysctl_proc("net.ipv4.tcp_available_congestion_control", proc_sys_root) or ""
    bbr_ok = "bbr" in avail_cc_raw.split()

    try:
        os.makedirs(modules_load_dir, exist_ok=True)
        _atomic_write_text(os.path.join(modules_load_dir, "xforwarder-conntrack.conf"), "nf_conntrack\n")
        if bbr_ok:
            _atomic_write_text(os.path.join(modules_load_dir, "bbr.conf"), "tcp_bbr\n")
    except Exception as e:
        warnings.append(f"modules-load.d write warning: {e}")

    mem_mb, cpu_cores = detect_system_capacity(meminfo_path=meminfo_path)
    profile = compute_tuning_profile(mem_mb, cpu_cores)

    # Set conntrack hashsize safely via sysfs instead of read-only sysctl key
    if os.path.isfile(hashsize_param_path):
        try:
            with open(hashsize_param_path, "w", encoding="utf-8") as hf:
                hf.write(str(profile["conntrack_buckets"]))
        except Exception:
            pass

    active_ifaces: List[str] = []
    proc_net_conf = os.path.join(proc_sys_root, "net", "ipv4", "conf")
    if os.path.isdir(proc_net_conf):
        for name in os.listdir(proc_net_conf):
            if name not in ("all", "default", "lo") and IFACE_NAME_REGEX.match(name):
                active_ifaces.append(name)

    # 2. Write /etc/sysctl.d/99-xforwarder.conf atomically
    sysctl_content = _render_xforwarder_sysctl(
        profile,
        bbr_ok=bbr_ok,
        proc_sys_root=proc_sys_root,
        active_ifaces=active_ifaces,
    )
    try:
        _atomic_write_text(xfw_sysctl_path, sysctl_content)
    except Exception as e:
        return {"ok": False, "error": f"Failed to write {xfw_sysctl_path}: {e}"}

    # 3. Apply sysctl settings (use --system so DSR drop-in 99-xforwarder-dsr.conf is preserved too)
    sysctl_bin = _find_system_bin("sysctl", ("/sbin", "/usr/sbin", "/bin", "/usr/bin"))
    if sysctl_bin:
        try:
            runner([sysctl_bin, "-e", "--system"], capture_output=True, text=True, timeout=6.0, check=False)
            runner([sysctl_bin, "-e", "-p", xfw_sysctl_path], capture_output=True, text=True, timeout=4.0, check=False)
            if os.path.isfile(dsr_sysctl_path):
                runner([sysctl_bin, "-e", "-p", dsr_sysctl_path], capture_output=True, text=True, timeout=4.0, check=False)
        except Exception as e:
            warnings.append(f"sysctl apply warning: {e}")

    # 4. Systemd LimitNOFILE override for HAProxy + /etc/security/limits.conf
    try:
        _atomic_write_text(haproxy_override_path, "[Service]\nLimitNOFILE=1048576\n")
        systemctl_bin = _find_system_bin("systemctl", ("/bin", "/usr/bin", "/sbin"))
        if systemctl_bin:
            runner([systemctl_bin, "daemon-reload"], capture_output=True, text=True, timeout=4.0, check=False)
    except Exception as e:
        warnings.append(f"HAProxy LimitNOFILE warning: {e}")

    effective_limits_path = limits_conf_path if limits_conf_path is not None else (
        LIMITS_CONF_PATH if proc_sys_root == "/proc/sys" else ""
    )
    limits_applied = False
    if effective_limits_path:
        try:
            limits_bak_dir = reset_report.get("backup_dir") or (
                os.path.join(backup_dir, f"limits_reset_{time.strftime('%Y%m%d-%H%M%S')}_{os.getpid()}")
                if reset_existing else None
            )
            limits_res = _apply_security_limits(
                effective_limits_path,
                reset_existing=reset_existing,
                backup_dir=limits_bak_dir,
            )
            limits_applied = True
            if limits_res.get("backup_file"):
                reset_report["backed_up_files"].append(limits_res["backup_file"])
                if not reset_report.get("backup_dir") and limits_bak_dir:
                    reset_report["backup_dir"] = limits_bak_dir
        except Exception as e:
            warnings.append(f"security limits.conf warning: {e}")

    # 5. WAN NIC offload tuning + fq flow_limit 1000
    wan_iface = _detect_wan_iface(run_fn=runner)
    if wan_iface:
        ethtool_bin = _find_system_bin("ethtool", ("/sbin", "/usr/sbin", "/bin", "/usr/bin"))
        if ethtool_bin:
            # Check current offload state first so updates do not unnecessarily reset live NIC datapaths.
            tx_off = False
            k_out = ""
            try:
                k_res = runner([ethtool_bin, "-k", wan_iface], capture_output=True, text=True, timeout=2.0, check=False)
                if k_res.returncode == 0:
                    k_out = k_res.stdout or ""
                    if re.search(r"^\s*tx-checksumming:\s*off\b", k_out, re.M):
                        tx_off = True
            except Exception:
                pass
            offload_cmds = []
            if not re.search(r"^\s*generic-receive-offload:\s*off\b", k_out, re.M):
                offload_cmds.append(["-K", wan_iface, "gro", "off"])
            if not re.search(r"^\s*generic-segmentation-offload:\s*on\b", k_out, re.M):
                offload_cmds.append(["-K", wan_iface, "gso", "on"])
            if not k_out or re.search(r"^\s*tx-udp_tnl(?:-csum)?-segmentation:\s*on\b", k_out, re.M):
                offload_cmds.append(["-K", wan_iface, "tx-udp_tnl-segmentation", "off", "tx-udp_tnl-csum-segmentation", "off"])
            if not tx_off and not re.search(r"^\s*tcp-segmentation-offload:\s*on\b", k_out, re.M):
                offload_cmds.append(["-K", wan_iface, "tso", "on"])
            for offload_args in offload_cmds:
                try:
                    runner([ethtool_bin] + offload_args, capture_output=True, text=True, timeout=2.0, check=False)
                except Exception:
                    pass
    if bbr_ok:
        try:
            ensure_fq_qdisc(wan_iface, flow_limit=1000)
        except Exception:
            pass

    if proc_sys_root == "/proc/sys" and sys.platform != "win32":
        try:
            heal_res = heal_legacy_tunnel_mss_and_sysctls(
                sysctl_d_dir=sysctl_d_dir,
                apply_live_nft=True,
                run_fn=runner,
            )
            if heal_res.get("warnings"):
                warnings.extend(heal_res["warnings"])
        except Exception as e:
            warnings.append(f"tunnel MSS heal warning: {e}")

    status_after = get_kernel_tuning_status(
        meminfo_path=meminfo_path,
        proc_sys_root=proc_sys_root,
        sysctl_conf_path=sysctl_conf_path,
        sysctl_d_dir=sysctl_d_dir,
        xfw_sysctl_path=xfw_sysctl_path,
        dsr_sysctl_path=dsr_sysctl_path,
        modules_path=modules_path,
        limits_conf_path=effective_limits_path,
    )

    msg = f"Applied {profile['tier_label']} optimization ({'BBR + fq' if bbr_ok else 'no BBR'}, rp_filter=0)"
    if reset_report.get("cleaned_files"):
        msg += f" after backing up & cleaning {len(reset_report['cleaned_files'])} previous file(s)"

    return {
        "ok": True,
        "message": msg,
        "wan_interface": wan_iface or None,
        "bbr_enabled": bbr_ok,
        "limits_applied": limits_applied,
        "sysctl_file": xfw_sysctl_path,
        "reset": reset_report,
        "warnings": warnings,
        "status": status_after,
    }


def _atomic_write_preserving_mode(path: str, content: str, default_mode: int = 0o755) -> None:
    """Atomically writes text while preserving original Unix file permissions (e.g. 0755 on scripts)."""
    mode = default_mode
    try:
        mode = os.stat(path).st_mode & 0o7777
    except OSError:
        pass
    tmp_path = f"{path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    try:
        os.chmod(tmp_path, mode)
    except OSError:
        pass
    os.replace(tmp_path, path)


def heal_legacy_tunnel_mss_and_sysctls(
    *,
    sysctl_d_dir: str = SYSCTL_D_DIR,
    bpftun_dir: str = "/etc/bpftun",
    bin_dir: str = "/usr/local/bin",
    apply_live_nft: bool = True,
    run_fn: Optional[Callable] = None,
) -> Dict[str, Any]:
    """
    Heals stale tunnel *-up.sh scripts, standalone 90-xmanager-tunnel.conf sysctls,
    and live per-tunnel nftables MSS chains without restarting active tunnel interfaces.
    """
    runner = run_fn or subprocess.run
    healed_files: List[str] = []
    healed_tables: List[str] = []
    warnings: List[str] = []

    # 1. Heal standalone tunnel sysctl drop-ins when present
    if sysctl_d_dir:
        for fname in ("90-xmanager-tunnel.conf", "90-xmanager-tcptun.conf"):
            standalone_conf = os.path.join(sysctl_d_dir, fname)
            if not os.path.isfile(standalone_conf):
                continue
            try:
                with open(standalone_conf, "r", encoding="utf-8", errors="replace") as rf:
                    raw_conf = rf.read()
                new_conf = re.sub(
                    r"^(\s*net\.ipv4\.tcp_mtu_probing\s*=\s*)1\b",
                    r"\g<1>0",
                    raw_conf,
                    flags=re.M,
                )
                new_conf = re.sub(
                    r"^(\s*net\.ipv4\.tcp_notsent_lowat\s*=\s*)16384\b",
                    r"\g<1>131072",
                    new_conf,
                    flags=re.M,
                )
                new_conf = re.sub(
                    r"^(\s*net\.ipv4\.route\.min_pmtu\s*=\s*)1440\b",
                    r"\g<1>1280",
                    new_conf,
                    flags=re.M,
                )
                if new_conf != raw_conf:
                    _atomic_write_preserving_mode(standalone_conf, new_conf, default_mode=0o644)
                    healed_files.append(standalone_conf)
            except Exception as e:
                warnings.append(f"{standalone_conf}: {e}")

    # 2. Heal existing tunnel *-up.sh scripts on disk
    script_patterns: List[Tuple[str, str]] = []
    if bpftun_dir and os.path.isdir(bpftun_dir):
        script_patterns.append((os.path.join(bpftun_dir, "bpftun-*_up.sh"), "synack_to_synrst"))
        script_patterns.append((os.path.join(bpftun_dir, "bpftun-up-*.sh"), "synack_to_synrst"))
    if bin_dir and os.path.isdir(bin_dir):
        script_patterns.append((os.path.join(bin_dir, "bpftun-up-*.sh"), "synack_to_synrst"))
        script_patterns.append((os.path.join(bin_dir, "ipip*-up.sh"), "synack_to_synrst"))
        script_patterns.append((os.path.join(bin_dir, "gre*-up.sh"), "synack_to_synrst"))
        script_patterns.append((os.path.join(bin_dir, "esp*-up.sh"), "esp_1440_to_1340"))

    seen_scripts: Set[str] = set()
    for pattern, kind in script_patterns:
        for script_path in sorted(glob.glob(pattern)):
            norm_sp = os.path.normpath(script_path)
            if norm_sp in seen_scripts or not os.path.isfile(script_path):
                continue
            seen_scripts.add(norm_sp)
            try:
                with open(script_path, "r", encoding="utf-8", errors="replace") as rf:
                    raw_txt = rf.read()
                lines_out: List[str] = []
                changed = False
                for ln in raw_txt.splitlines(True):
                    new_ln = ln
                    if "maxseg size" in ln:
                        if kind == "synack_to_synrst":
                            new_ln = re.sub(
                                r"tcp\s+flags\s+&\s*\(\s*syn\s*\|\s*ack\s*\)\s*==\s*\(\s*syn\s*\|\s*ack\s*\)",
                                "tcp flags & (syn | rst) == syn",
                                ln,
                            )
                        elif kind == "esp_1440_to_1340":
                            new_ln = re.sub(
                                r"tcp\s+flags\s+&\s*\(\s*syn\s*\|\s*ack\s*\)\s*==\s*syn\s+tcp\s+option\s+maxseg\s+size\s*>\s*1440\s+tcp\s+option\s+maxseg\s+size\s+set\s+1440",
                                "tcp flags & (syn | rst) == syn tcp option maxseg size > 1340 tcp option maxseg size set 1340",
                                ln,
                            )
                    if new_ln != ln:
                        changed = True
                    lines_out.append(new_ln)
                if changed:
                    _atomic_write_preserving_mode(script_path, "".join(lines_out), default_mode=0o755)
                    healed_files.append(script_path)
            except Exception as e:
                warnings.append(f"{script_path}: {e}")

    # 3. Heal live per-tunnel nftables MSS chains without touching active tunnel links
    if apply_live_nft:
        nft_bin = _find_system_bin("nft", ("/sbin", "/usr/sbin", "/bin", "/usr/bin"))
        if nft_bin:
            try:
                tbl_res = runner([nft_bin, "list", "tables"], capture_output=True, text=True, timeout=3.0, check=False)
                if tbl_res.returncode == 0 and tbl_res.stdout:
                    for raw_ln in tbl_res.stdout.splitlines():
                        m = re.match(r"^\s*table\s+(inet|ip)\s+((?:fw_ipip|fw_gre|xfwd_bpftun)_\d+)\s*$", raw_ln)
                        if not m:
                            continue
                        family, tbl_name = m.group(1), m.group(2)
                        show_res = runner(
                            [nft_bin, "list", "table", family, tbl_name],
                            capture_output=True, text=True, timeout=3.0, check=False
                        )
                        if show_res.returncode != 0 or not show_res.stdout:
                            continue
                        tbl_txt = show_res.stdout
                        has_stale_synack = any(
                            "maxseg size" in tl and ("syn,ack" in tl or "(syn | ack) == (syn | ack)" in tl or "(syn|ack) == (syn|ack)" in tl)
                            for tl in tbl_txt.splitlines()
                        )
                        if not has_stale_synack:
                            continue
                        if_mss_match = re.search(
                            r'[io]ifname\s+"([^"]+)".*?tcp\s+option\s+maxseg\s+size\s+set\s+(\d+)',
                            tbl_txt,
                        )
                        if not if_mss_match:
                            continue
                        tun_if = if_mss_match.group(1).strip()
                        mss_val = int(if_mss_match.group(2))
                        if not IFACE_NAME_REGEX.match(tun_if) or not (1000 <= mss_val <= 1460):
                            continue
                        if tbl_name.startswith("xfwd_bpftun_"):
                            nft_script = (
                                f"flush chain {family} {tbl_name} forward_mss\n"
                                f'add rule {family} {tbl_name} forward_mss iifname "{tun_if}" tcp flags & (syn | rst) == syn tcp option maxseg size > {mss_val} tcp option maxseg size set {mss_val}\n'
                                f'add rule {family} {tbl_name} forward_mss oifname "{tun_if}" tcp flags & (syn | rst) == syn tcp option maxseg size > {mss_val} tcp option maxseg size set {mss_val}\n'
                            )
                        else:
                            script_lines: List[str] = []
                            if "chain fwd_mss" in tbl_txt:
                                script_lines += [
                                    f"flush chain {family} {tbl_name} fwd_mss",
                                    f'add rule {family} {tbl_name} fwd_mss oifname "{tun_if}" tcp flags & (syn | rst) == syn tcp option maxseg size > {mss_val} tcp option maxseg size set {mss_val}',
                                    f'add rule {family} {tbl_name} fwd_mss iifname "{tun_if}" tcp flags & (syn | rst) == syn tcp option maxseg size > {mss_val} tcp option maxseg size set {mss_val}',
                                ]
                            if "chain in_mss" in tbl_txt:
                                script_lines += [
                                    f"flush chain {family} {tbl_name} in_mss",
                                    f'add rule {family} {tbl_name} in_mss iifname "{tun_if}" tcp flags & (syn | rst) == syn tcp option maxseg size > {mss_val} tcp option maxseg size set {mss_val}',
                                ]
                            nft_script = "\n".join(script_lines) + "\n" if script_lines else ""
                        if nft_script:
                            apply_res = runner(
                                [nft_bin, "-f", "-"],
                                input=nft_script, capture_output=True, text=True, timeout=3.0, check=False
                            )
                            if apply_res.returncode == 0:
                                healed_tables.append(f"{family}:{tbl_name}")
                            else:
                                warnings.append(f"nft heal {family} {tbl_name}: {(apply_res.stderr or '').strip()}")
            except Exception as e:
                warnings.append(f"nft live heal error: {e}")

    return {
        "healed_files": healed_files,
        "healed_tables": healed_tables,
        "warnings": warnings,
    }


def _ip_checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\x00"
    s = sum(struct.unpack("!%dH" % (len(data) // 2), data))
    s = (s >> 16) + (s & 0xFFFF)
    s += s >> 16
    return (~s) & 0xFFFF


def detect_wan_ipv4(target: str = "1.1.1.1") -> str:
    """Returns primary local outbound IPv4 address without transmitting packets."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect((target, 80))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except Exception:
        return ""


def pick_default_spoof_ip(dst_ip: str, wan_ip: str = "") -> str:
    """Picks a routable, non-self IPv4 near `dst_ip` to avoid Martian self-source drops on the listener."""
    try:
        parts = [int(x) for x in str(dst_ip).strip().split(".")]
        if len(parts) != 4:
            raise ValueError()
    except ValueError:
        return "198.51.100.77"
    d = parts[3]
    for delta in (2, -2, 1, -1, 3, -3):
        cand = d + delta
        if 2 <= cand <= 253 and cand != d:
            candidate_ip = f"{parts[0]}.{parts[1]}.{parts[2]}.{cand}"
            if candidate_ip != wan_ip and candidate_ip != dst_ip:
                return candidate_ip
    return "198.51.100.77" if dst_ip != "198.51.100.77" else "198.51.100.78"


def send_raw_udp_probe(src_ip: str, dst_ip: str, sport: int, dport: int, payload: bytes) -> None:
    """Transmits a single UDP/IPv4 datagram with explicit `src_ip` via `SOCK_RAW` + `IP_HDRINCL`."""
    udp_len = 8 + len(payload)
    udp_hdr = struct.pack("!HHHH", sport, dport, udp_len, 0)
    ip_id = os.getpid() & 0xFFFF
    ip_hdr_zero = struct.pack(
        "!BBHHHBBH4s4s",
        0x45, 0, 20 + udp_len, ip_id, 0, 64,
        socket.IPPROTO_UDP, 0, socket.inet_aton(src_ip), socket.inet_aton(dst_ip),
    )
    ck = _ip_checksum(ip_hdr_zero)
    ip_hdr = struct.pack(
        "!BBHHHBBH4s4s",
        0x45, 0, 20 + udp_len, ip_id, 0, 64,
        socket.IPPROTO_UDP, ck, socket.inet_aton(src_ip), socket.inet_aton(dst_ip),
    )
    raw = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_RAW)
    try:
        raw.setsockopt(socket.IPPROTO_IP, socket.IP_HDRINCL, 1)
        raw.sendto(ip_hdr + udp_hdr + payload, (dst_ip, 0))
    finally:
        raw.close()


def check_local_spoof_capabilities(proc_sys_root: str = "/proc/sys") -> Dict[str, Any]:
    """Checks whether this host supports raw IP_HDRINCL sockets and basic DSR routing primitives."""
    raw_ok = False
    raw_err: Optional[str] = None
    try:
        rs = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_RAW)
        try:
            rs.setsockopt(socket.IPPROTO_IP, socket.IP_HDRINCL, 1)
            raw_ok = True
        finally:
            rs.close()
    except Exception as e:
        raw_err = str(e)

    ip_fwd = _read_sysctl_proc("net.ipv4.ip_forward", proc_sys_root)
    rp_all = _read_sysctl_proc("net.ipv4.conf.all.rp_filter", proc_sys_root)
    rp_def = _read_sysctl_proc("net.ipv4.conf.default.rp_filter", proc_sys_root)
    nft_ok = bool(_find_system_bin("nft", ("/usr/sbin", "/sbin", "/usr/bin", "/bin")))
    ip_ok = bool(_find_system_bin("ip", ("/sbin", "/usr/sbin", "/bin", "/usr/bin")))

    return {
        "raw_socket_ok": raw_ok,
        "raw_socket_error": raw_err,
        "ip_forward": (ip_fwd == "1") if ip_fwd is not None else None,
        "rp_filter_all": int(rp_all) if (rp_all is not None and rp_all.lstrip("-").isdigit()) else None,
        "rp_filter_default": int(rp_def) if (rp_def is not None and rp_def.lstrip("-").isdigit()) else None,
        "nft_ok": nft_ok,
        "iproute_ok": ip_ok,
        "wan_ip": detect_wan_ipv4() or None,
    }


def _parse_ipv4_udp_packet(pkt: bytes, expected_port: int) -> Optional[Tuple[str, int, bytes]]:
    """Extracts `(src_ip, sport, payload)` from an IPv4 datagram destined to `expected_port`/udp."""
    if len(pkt) < 28 or (pkt[0] >> 4) != 4 or pkt[9] != 17:
        return None
    ihl = (pkt[0] & 0x0F) * 4
    if ihl < 20 or len(pkt) < ihl + 8:
        return None
    sport, dport, ulen, _ = struct.unpack("!HHHH", pkt[ihl:ihl + 8])
    if dport != expected_port:
        return None
    end_idx = min(len(pkt), ihl + ulen) if ulen >= 8 else len(pkt)
    src_ip = socket.inet_ntoa(pkt[12:16])
    return src_ip, sport, pkt[ihl + 8:end_idx]


class _SpoofTestListenerManager:
    """Singleton bounded UDP receiver with AF_PACKET L2 fallback for `accept_local=0` self-source probes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = False
        self._port = 55199
        self._expires_at = 0.0
        self._stop_event = threading.Event()
        self._sock: Optional[socket.socket] = None
        self._pkt_sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._recent_events: List[Dict[str, Any]] = []
        self._total_ctrl = 0
        self._total_spoof = 0

    def start(self, port: int = 55199, timeout_sec: int = 180) -> Tuple[bool, str, Dict[str, Any]]:
        if not (1024 <= int(port) <= 65535):
            return False, "Port must be between 1024 and 65535.", self.status()
        safe_timeout = max(15, min(int(timeout_sec or 180), 600))
        self.stop()

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("0.0.0.0", int(port)))
        except Exception as e:
            sock.close()
            return False, f"Failed to bind UDP port {port}: {e}", self.status()
        sock.settimeout(0.5)

        # Open AF_PACKET L2 socket (ETH_P_IP) so incoming packets with spoof_ip == local_ip
        # are captured before Linux kernel accept_local=0 / rp_filter drops them at L3.
        pkt_sock: Optional[socket.socket] = None
        if hasattr(socket, "AF_PACKET"):
            try:
                pkt_sock = socket.socket(socket.AF_PACKET, socket.SOCK_DGRAM, socket.htons(0x0800))
                pkt_sock.setblocking(False)
            except Exception:
                if pkt_sock is not None:
                    try:
                        pkt_sock.close()
                    except Exception:
                        pass
                pkt_sock = None

        with self._lock:
            self._sock = sock
            self._pkt_sock = pkt_sock
            self._port = int(port)
            self._expires_at = time.time() + safe_timeout
            self._stop_event.clear()
            self._sessions = {}
            self._recent_events = []
            self._total_ctrl = 0
            self._total_spoof = 0
            self._active = True
            t = threading.Thread(target=self._serve_loop, name="xfwd-spoof-listener", daemon=True)
            self._thread = t
            t.start()
        return True, f"UDP spoof test listener started on port {port} for {safe_timeout}s.", self.status()

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            self._stop_event.set()
            sock = self._sock
            pkt_sock = self._pkt_sock
            self._sock = None
            self._pkt_sock = None
            t = self._thread
            self._thread = None
            self._active = False
        for s in (sock, pkt_sock):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
        if t is not None and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=1.5)
        return self.status()

    def _record_probe(self, kind: str, token: str, src_ip: str, sport: int) -> None:
        if kind not in ("CTRL", "SPOOF") or not token:
            return
        key_seen = "ctrl_seen" if kind == "CTRL" else "spoof_seen"
        key_ips = "ctrl" if kind == "CTRL" else "spoof"
        dedup_key = (src_ip, int(sport))
        st = self._sessions.setdefault(token, {"ctrl": [], "spoof": [], "ctrl_seen": set(), "spoof_seen": set()})
        if dedup_key in st[key_seen]:
            return
        st[key_seen].add(dedup_key)
        st[key_ips].append(src_ip)
        if kind == "CTRL":
            self._total_ctrl += 1
        else:
            self._total_spoof += 1
        self._recent_events.append({"kind": kind.lower(), "src": src_ip, "ts": int(time.time())})
        self._recent_events = self._recent_events[-12:]

    def _serve_loop(self) -> None:
        try:
            while not self._stop_event.is_set() and time.time() < self._expires_at:
                with self._lock:
                    sock = self._sock
                    pkt_sock = self._pkt_sock
                    listen_port = self._port
                if sock is None:
                    break
                if pkt_sock is not None:
                    try:
                        readable, _, _ = select.select([sock, pkt_sock], [], [], 0.5)
                    except (OSError, ValueError):
                        break
                else:
                    readable = [sock]

                for s_ready in readable:
                    if s_ready is pkt_sock:
                        # Drain currently queued AF_PACKET frames cleanly
                        for _ in range(32):
                            try:
                                pkt, p_addr = pkt_sock.recvfrom(4096)
                            except (BlockingIOError, socket.timeout):
                                break
                            except OSError:
                                break
                            # Ignore local loopback or outgoing frames; accept incoming PACKET_HOST (0)
                            if len(p_addr) >= 3 and (p_addr[0] == "lo" or p_addr[2] != 0):
                                continue
                            parsed = _parse_ipv4_udp_packet(pkt, listen_port)
                            if not parsed:
                                continue
                            src_ip, sport, payload = parsed
                            msg = payload.decode("utf-8", "replace").strip()
                            parts = msg.split(":")
                            kind = parts[0] if parts else ""
                            token = parts[1] if len(parts) > 1 else ""
                            if kind in ("CTRL", "SPOOF") and token:
                                with self._lock:
                                    self._record_probe(kind, token, src_ip, sport)
                        continue

                    try:
                        data, addr = sock.recvfrom(2048)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    msg = data.decode("utf-8", "replace").strip()
                    parts = msg.split(":")
                    kind = parts[0] if parts else ""
                    token = parts[1] if len(parts) > 1 else ""
                    with self._lock:
                        if kind == "PING":
                            try:
                                sock.sendto(f"PONG:{token}".encode("utf-8"), addr)
                            except Exception:
                                pass
                        elif kind in ("CTRL", "SPOOF") and token:
                            self._record_probe(kind, token, addr[0], addr[1])
                        elif kind == "QUERY" and token:
                            st = self._sessions.get(token, {"ctrl": [], "spoof": []})
                            payload = json.dumps({
                                "ok": True,
                                "ctrl_count": len(st["ctrl"]),
                                "ctrl_ips": list(set(st["ctrl"])),
                                "spoof_count": len(st["spoof"]),
                                "spoof_ips": list(set(st["spoof"])),
                            }).encode("utf-8")
                            try:
                                sock.sendto(payload, addr)
                            except Exception:
                                pass
        finally:
            with self._lock:
                sock = self._sock
                pkt_sock = self._pkt_sock
                self._sock = None
                self._pkt_sock = None
                self._active = False
            for s in (sock, pkt_sock):
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass

    def status(self) -> Dict[str, Any]:
        with self._lock:
            rem = max(0, int(self._expires_at - time.time())) if self._active else 0
            return {
                "active": bool(self._active and rem > 0),
                "port": self._port,
                "remaining_seconds": rem,
                "sessions_count": len(self._sessions),
                "total_ctrl": self._total_ctrl,
                "total_spoof": self._total_spoof,
                "recent_events": list(self._recent_events),
            }


_SPOOF_LISTENER = _SpoofTestListenerManager()


def get_spoof_test_status(proc_sys_root: str = "/proc/sys") -> Dict[str, Any]:
    """Returns combined local DSR readiness and temporary UDP test listener state."""
    return {
        "local": check_local_spoof_capabilities(proc_sys_root=proc_sys_root),
        "listener": _SPOOF_LISTENER.status(),
    }


def start_spoof_test_listener(port: int = 55199, timeout_sec: int = 180) -> Tuple[bool, str, Dict[str, Any]]:
    return _SPOOF_LISTENER.start(port=port, timeout_sec=timeout_sec)


def stop_spoof_test_listener() -> Dict[str, Any]:
    return _SPOOF_LISTENER.stop()


def run_spoof_egress_test(
    peer_ip: str,
    spoof_ip: str = "",
    port: int = 55199,
    count: int = 5,
    *,
    send_fn: Optional[Callable[[str, str, int, int, bytes], None]] = None,
    proc_sys_root: str = "/proc/sys",
) -> Dict[str, Any]:
    """
    Executes a live control-vs-spoofed UDP egress test against a peer running the listener
    (`scripts/test-dsr-spoof.sh --listen` or the panel UDP Test Listener).
    """
    clean_peer = str(peer_ip or "").strip().strip("[]")
    try:
        peer_obj = ipaddress.ip_address(clean_peer)
        if peer_obj.version != 4:
            return {"ok": False, "error": "Peer IP must be an IPv4 address."}
    except ValueError:
        return {"ok": False, "error": f"Invalid Peer IPv4 address '{peer_ip}'."}

    if not (1024 <= int(port) <= 65535):
        return {"ok": False, "error": "Port must be between 1024 and 65535."}
    safe_count = max(2, min(int(count or 5), 10))
    safe_port = int(port)

    local = check_local_spoof_capabilities(proc_sys_root=proc_sys_root)
    wan_ip = local.get("wan_ip") or detect_wan_ipv4(clean_peer)
    if not local.get("raw_socket_ok") and send_fn is None:
        return {
            "ok": True,
            "verdict": "local_failed",
            "peer_ip": clean_peer,
            "wan_ip": wan_ip,
            "spoof_ip": "",
            "port": safe_port,
            "count": safe_count,
            "ctrl_delivered": 0,
            "spoof_delivered": 0,
            "local": local,
            "message": f"Raw socket (CAP_NET_RAW / IP_HDRINCL) failed: {local.get('raw_socket_error')}",
        }

    clean_spoof = str(spoof_ip or "").strip().strip("[]")
    if clean_spoof:
        try:
            sp_obj = ipaddress.ip_address(clean_spoof)
            if sp_obj.version != 4:
                return {"ok": False, "error": "Spoof IP must be an IPv4 address."}
        except ValueError:
            return {"ok": False, "error": f"Invalid Spoof IPv4 address '{spoof_ip}'."}
    else:
        clean_spoof = pick_default_spoof_ip(clean_peer, wan_ip or "")

    if not wan_ip:
        return {"ok": False, "error": "Could not determine local outbound WAN IPv4."}

    token = uuid.uuid4().hex[:12]
    probe_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe_sock.settimeout(1.5)
    try:
        reachable = False
        for _ in range(2):
            try:
                probe_sock.sendto(f"PING:{token}".encode("utf-8"), (clean_peer, safe_port))
                reply, _ = probe_sock.recvfrom(1024)
                if reply.decode("utf-8", "replace").startswith(f"PONG:{token}"):
                    reachable = True
                    break
            except Exception:
                time.sleep(0.2)

        if not reachable:
            return {
                "ok": True,
                "verdict": "unreachable",
                "peer_ip": clean_peer,
                "wan_ip": wan_ip,
                "spoof_ip": clean_spoof,
                "port": safe_port,
                "count": safe_count,
                "ctrl_delivered": 0,
                "spoof_delivered": 0,
                "local": local,
                "message": f"Listener not reachable at {clean_peer}:{safe_port}/udp. Start UDP Test Listener on the peer first and allow UDP/{safe_port}.",
            }

        sender = send_fn or send_raw_udp_probe
        for i in range(safe_count):
            sender(wan_ip, clean_peer, 41000 + i, safe_port, f"CTRL:{token}".encode("utf-8"))
            sender(clean_spoof, clean_peer, 42000 + i, safe_port, f"SPOOF:{token}:{clean_spoof}".encode("utf-8"))
            time.sleep(0.05)

        time.sleep(0.8)

        result = None
        for _ in range(2):
            try:
                probe_sock.sendto(f"QUERY:{token}".encode("utf-8"), (clean_peer, safe_port))
                raw_resp, _ = probe_sock.recvfrom(4096)
                result = json.loads(raw_resp.decode("utf-8", "replace"))
                break
            except Exception:
                time.sleep(0.25)
    finally:
        probe_sock.close()

    if not result or not result.get("ok"):
        return {
            "ok": True,
            "verdict": "unreachable",
            "peer_ip": clean_peer,
            "wan_ip": wan_ip,
            "spoof_ip": clean_spoof,
            "port": safe_port,
            "count": safe_count,
            "ctrl_delivered": 0,
            "spoof_delivered": 0,
            "local": local,
            "message": f"Could not retrieve probe query result from {clean_peer}:{safe_port}.",
        }

    ctrl_ok = int(result.get("ctrl_count", 0))
    spoof_ok = int(result.get("spoof_count", 0))
    if ctrl_ok > 0 and spoof_ok > 0:
        verdict = "supported"
        msg = f"SPOOF / DSR SUPPORTED: {ctrl_ok}/{safe_count} control and {spoof_ok}/{safe_count} spoofed packets delivered."
    elif ctrl_ok > 0 and spoof_ok == 0:
        verdict = "blocked"
        msg = (
            f"SPOOF / DSR BLOCKED by datacenter (uRPF / BCP38): {ctrl_ok}/{safe_count} control arrived, "
            f"0/{safe_count} spoofed ({clean_spoof}) escaped."
        )
    else:
        verdict = "unreachable"
        msg = f"Inconclusive: 0/{safe_count} control packets delivered."

    return {
        "ok": True,
        "verdict": verdict,
        "peer_ip": clean_peer,
        "wan_ip": wan_ip,
        "spoof_ip": clean_spoof,
        "port": safe_port,
        "count": safe_count,
        "ctrl_delivered": ctrl_ok,
        "spoof_delivered": spoof_ok,
        "local": local,
        "message": msg,
    }


def _probe_icmp_burst(target_ip: str, count: int = 15, interval: float = 0.2) -> Dict[str, Any]:
    ping_bin = _find_system_bin("ping")
    if not ping_bin:
        return {"ok": False, "loss_pct": 100.0, "avg_ms": None, "jitter_ms": None, "received": 0, "sent": count}
    safe_cnt = max(3, min(int(count), 30))
    cmd = [ping_bin, "-c", str(safe_cnt), "-i", str(interval), "-W", "1", target_ip]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=safe_cnt * interval + 6)
        out = res.stdout or ""
    except Exception:
        return {"ok": False, "loss_pct": 100.0, "avg_ms": None, "jitter_ms": None, "received": 0, "sent": safe_cnt}

    loss_m = re.search(r"(\d+(?:\.\d+)?)%\s*packet loss", out)
    rx_m = re.search(r"(\d+)\s+received", out)
    rtt_m = re.search(r"=\s*[\d.]+/([\d.]+)/[\d.]+/([\d.]+)\s*ms", out)
    loss_pct = float(loss_m.group(1)) if loss_m else 100.0
    received = int(rx_m.group(1)) if rx_m else 0
    avg_ms = round(float(rtt_m.group(1)), 2) if rtt_m else None
    jitter_ms = round(float(rtt_m.group(2)), 2) if rtt_m else None
    return {
        "ok": received > 0,
        "loss_pct": round(loss_pct, 1),
        "avg_ms": avg_ms,
        "jitter_ms": jitter_ms,
        "received": received,
        "sent": safe_cnt,
    }


def _probe_tcp_burst(target_ip: str, port: int, attempts: int = 6, timeout: float = 2.0) -> Dict[str, Any]:
    safe_attempts = max(2, min(int(attempts), 12))
    latencies: List[float] = []
    for _ in range(safe_attempts):
        sock = None
        t0 = time.monotonic()
        try:
            sock = socket.create_connection((target_ip, int(port)), timeout=timeout)
            latencies.append(round((time.monotonic() - t0) * 1000.0, 2))
        except Exception:
            pass
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
    connected = len(latencies)
    loss_pct = round(((safe_attempts - connected) / float(safe_attempts)) * 100.0, 1)
    avg_ms = round(sum(latencies) / len(latencies), 2) if latencies else None
    return {
        "ok": connected > 0,
        "loss_pct": loss_pct,
        "avg_ms": avg_ms,
        "connected": connected,
        "attempts": safe_attempts,
    }


def _probe_dsr_return_path(target_ip: str, port: int, timeout: float = 2.0) -> Dict[str, Any]:
    sock = None
    t0 = time.monotonic()
    try:
        sock = socket.create_connection((target_ip, int(port)), timeout=timeout)
    except Exception as exc:
        return {"status": "connect_failed", "connect_ms": None, "detail": str(exc)}

    connect_ms = round((time.monotonic() - t0) * 1000.0, 2)
    try:
        sock.settimeout(1.8)
        sock.sendall(b"HEAD / HTTP/1.0\r\n\r\n")
        unacked = 0
        retrans = 0
        try:
            data = sock.recv(512)
            # Any reply (even HTTP error/FIN/reset) proves return-path data reached us
            if data is not None:
                return {"status": "ok", "connect_ms": connect_ms, "detail": f"Handshake + return data verified ({len(data)}B)"}
        except socket.timeout:
            # Inspect Linux TCP_INFO to see if payload ACK never returned (BCP38 drop)
            tcp_info_opt = getattr(socket, "TCP_INFO", None)
            if tcp_info_opt is not None:
                try:
                    raw_info = sock.getsockopt(socket.IPPROTO_TCP, tcp_info_opt, 104)
                    if len(raw_info) >= 40:
                        # On Linux x86_64/arm64, tcpi_retransmits is byte 2 and tcpi_unacked is u32 at offset 32
                        retrans = int(raw_info[2])
                        unacked = struct.unpack_from("=I", raw_info, 32)[0]
                except Exception:
                    pass
            if unacked > 0 or retrans > 0:
                return {
                    "status": "bcp38_blocked",
                    "connect_ms": connect_ms,
                    "detail": f"TCP handshake succeeded ({connect_ms}ms) but return data timed out (unacked={unacked}, retrans={retrans}); Direct-Return spoofed packets are likely dropped by BCP38/Anti-Spoofing.",
                }
            return {
                "status": "ok",
                "connect_ms": connect_ms,
                "detail": f"Handshake and payload ACK succeeded ({connect_ms}ms; peer kept idle socket open).",
            }
        except Exception:
            # Connection reset by peer after sendall means return packet arrived
            return {"status": "ok", "connect_ms": connect_ms, "detail": f"Handshake + peer response verified ({connect_ms}ms)"}
    except Exception as exc:
        return {"status": "bcp38_blocked", "connect_ms": connect_ms, "detail": f"Connected ({connect_ms}ms) but return transfer failed: {exc}"}
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def _discover_active_tunnel_peers() -> List[Dict[str, str]]:
    ip_bin = _find_system_bin("ip")
    if not ip_bin or not os.path.isdir("/sys/class/net"):
        return []
    prefixes = ("esp", "tcptun", "udptun", "ipip", "gre", "awg", "wg", "ftcp")
    try:
        res = subprocess.run([ip_bin, "-4", "-j", "addr", "show"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=3)
        if res.returncode != 0:
            return []
        ifaces = json.loads(res.stdout or "[]")
    except Exception:
        return []
    peers: List[Dict[str, str]] = []
    for item in ifaces:
        ifname = str(item.get("ifname") or "")
        if not ifname.startswith(prefixes):
            continue
        for addr_info in item.get("addr_info") or []:
            local_ip = str(addr_info.get("local") or "")
            plen = int(addr_info.get("prefixlen") or 0)
            if plen != 30:
                continue
            parts = local_ip.split(".")
            if len(parts) != 4:
                continue
            last_o = int(parts[3])
            peer_last = last_o + 1 if (last_o % 4) == 1 else (last_o - 1 if (last_o % 4) == 2 else None)
            if peer_last is not None:
                peers.append({"iface": ifname, "local_ip": local_ip, "peer_ip": f"{parts[0]}.{parts[1]}.{parts[2]}.{peer_last}"})
                break
    return peers[:4]


def run_transport_capability_test(
    peer_ip: str,
    port: int = 443,
    mode: str = "protocol",
    *,
    icmp_fn: Optional[Callable[[str, int], Dict[str, Any]]] = None,
    tcp_fn: Optional[Callable[[str, int], Dict[str, Any]]] = None,
    dsr_fn: Optional[Callable[[str, int], Dict[str, Any]]] = None,
    tunnels_fn: Optional[Callable[[], List[Dict[str, str]]]] = None,
) -> Dict[str, Any]:
    """
    Tests underlay ICMP vs TCP stability, compares active L3 tunnels (esp/tcptun/ipip),
    and optionally verifies end-to-end DSR Direct-Return survival against BCP38 filtering.
    """
    clean_peer = str(peer_ip or "").strip().strip("[]")
    try:
        ipaddress.ip_address(clean_peer)
    except ValueError:
        return {"ok": False, "error": f"Invalid Target IP address '{peer_ip}'."}

    try:
        safe_port = int(port)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Invalid TCP port."}
    if not (1 <= safe_port <= 65535):
        return {"ok": False, "error": "Port must be between 1 and 65535."}

    clean_mode = str(mode or "protocol").strip().lower()
    if clean_mode not in ("protocol", "dsr_return"):
        clean_mode = "protocol"

    probe_icmp = icmp_fn or (lambda ip, cnt: _probe_icmp_burst(ip, count=cnt))
    probe_tcp = tcp_fn or (lambda ip, p: _probe_tcp_burst(ip, p, attempts=6))
    probe_dsr = dsr_fn or (lambda ip, p: _probe_dsr_return_path(ip, p))
    discover_tunnels = tunnels_fn or _discover_active_tunnel_peers

    icmp_res = probe_icmp(clean_peer, 15)
    tcp_res = probe_tcp(clean_peer, safe_port)

    tunnel_results: List[Dict[str, Any]] = []
    if clean_mode == "protocol":
        for tun in discover_tunnels():
            t_res = probe_icmp(tun["peer_ip"], 10)
            tunnel_results.append({
                "iface": tun["iface"],
                "peer_ip": tun["peer_ip"],
                "loss_pct": t_res.get("loss_pct", 100.0),
                "avg_ms": t_res.get("avg_ms"),
            })

    dsr_res = probe_dsr(clean_peer, safe_port) if clean_mode == "dsr_return" else None

    icmp_loss = float(icmp_res.get("loss_pct", 100.0))
    tcp_loss = float(tcp_res.get("loss_pct", 100.0))
    bad_esp = [t for t in tunnel_results if not t["iface"].startswith("tcptun") and float(t.get("loss_pct", 0.0)) >= 10.0]

    if dsr_res and dsr_res.get("status") == "bcp38_blocked":
        verdict = "bcp38_blocked"
        msg = "Direct-Return (DSR) return packets dropped by BCP38 / Anti-Spoofing. Use symmetric forwarding (HAProxy or standard NFTables over TCP-TUN)."
    elif dsr_res and dsr_res.get("status") == "connect_failed":
        verdict = "unreachable"
        msg = f"TCP handshake failed on {clean_peer}:{safe_port} ({dsr_res.get('detail')})."
    elif dsr_res and dsr_res.get("status") == "ok":
        verdict = "dsr_ready"
        msg = f"End-to-End DSR Direct-Return verified on {clean_peer}:{safe_port} ({dsr_res.get('connect_ms')}ms)."
    elif bad_esp and tcp_loss <= 5.0:
        ifaces_str = ", ".join(f"{t['iface']} ({t['loss_pct']}%)" for t in bad_esp)
        verdict = "esp_udp_throttled"
        msg = f"Tunnel loss detected on {ifaces_str} while underlay TCP ({tcp_loss}% loss) and ICMP ({icmp_loss}% loss) are clean. Switch to TCP-TUN or HAProxy."
    elif icmp_loss == 0.0 and tcp_loss >= 30.0:
        verdict = "tcp_blocked"
        msg = f"ICMP is clean (0% loss) but TCP :{safe_port} has {tcp_loss}% failure. Port :{safe_port} may be closed or throttled."
    elif icmp_loss >= 100.0 and tcp_loss >= 100.0:
        verdict = "unreachable"
        msg = f"Target {clean_peer} is unreachable on both ICMP and TCP :{safe_port}."
    elif icmp_loss <= 5.0 and tcp_loss <= 5.0:
        verdict = "clean"
        msg = f"Underlay path to {clean_peer}:{safe_port} is clean (ICMP {icmp_loss}% loss, TCP {tcp_loss}% loss)."
    else:
        verdict = "degraded"
        msg = f"Degraded path to {clean_peer}:{safe_port} (ICMP {icmp_loss}% loss, TCP {tcp_loss}% loss)."

    return {
        "ok": True,
        "mode": clean_mode,
        "peer_ip": clean_peer,
        "port": safe_port,
        "verdict": verdict,
        "message": msg,
        "icmp": icmp_res,
        "tcp": tcp_res,
        "tunnels": tunnel_results,
        "dsr_return": dsr_res,
    }


def _print_cli_status(status: Dict[str, Any]) -> None:
    prof = status.get("profile", {})
    live = status.get("live", {})
    print(f"  Host Capacity   : {prof.get('mem_mb', '?')} MB RAM, {prof.get('cpu_cores', '?')} vCPU ({prof.get('tier_label', '')})")
    print(f"  TCP / Qdisc     : {live.get('congestion_control')} / {live.get('default_qdisc')} (BBR available: {live.get('bbr_available')})")
    print(f"  IPv4/IPv6 Fwd   : {live.get('ip_forward')} / {live.get('ipv6_forward')}")
    print(f"  RP Filter       : all={live.get('rp_filter_all')}, default={live.get('rp_filter_default')} (ESP/DSR requires 0)")
    print(f"  Conntrack       : loaded={live.get('conntrack_loaded')}, max={live.get('conntrack_max')}")
    print(f"  Buffers / Queue : rmem_max={live.get('rmem_max')}, somaxconn={live.get('somaxconn')}")
    conflicts = status.get("conflicts") or []
    if conflicts:
        print("  [!] Conflicts / Legacy Tuning Detected:")
        for c in conflicts:
            print(f"      - {c.get('message')}")
    else:
        print("  [OK] No rp_filter or legacy sysctl conflicts detected.")


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--status" in args:
        st = get_kernel_tuning_status()
        if "--json" in args:
            print(json.dumps(st, indent=2, ensure_ascii=False))
        else:
            _print_cli_status(st)
    elif "--apply" in args:
        res = apply_kernel_tuning(reset_existing=("--reset" in args))
        if "--json" in args:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            if res.get("ok"):
                print(f"[OK] {res.get('message')}")
                if res.get("reset", {}).get("backup_dir"):
                    print(f"[INFO] Backups saved to: {res['reset']['backup_dir']}")
                _print_cli_status(res.get("status", {}))
            else:
                print(f"[ERR] {res.get('error')}", file=sys.stderr)
                sys.exit(1)
