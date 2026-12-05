#!/usr/bin/env python3
"""
XForwarder DSR Upstream Conntrack Lifecycle Synchronizer Manager.
Compiles, configures, and reconciles `xfwd-dsr-ct-sync.service` whenever
`nftables_dsr_synack` rules are active on Linux, and cleanly stops it when unused.
"""

import hashlib
import ipaddress
import os
import re
import shutil
import subprocess
import sys
from typing import Iterable, List, Optional, Set, Tuple, Union

try:
    from core.config_manager import IFACE_NAME_REGEX
except ImportError:
    IFACE_NAME_REGEX = re.compile(r"^[a-zA-Z0-9_.\-]{1,15}$")

_MARK_REGEX = re.compile(r"^0x[0-9a-fA-F]{1,8}$")

DSR_CT_SYNC_MARK = "0x4273"
DSR_CT_SYNC_INSTALL_DIR = "/usr/local/lib/xfwd-dsr-ct-sync"
DSR_CT_SYNC_BIN = os.path.join(DSR_CT_SYNC_INSTALL_DIR, "xfwd_dsr_ct_sync")
DSR_CT_SYNC_SHA = os.path.join(DSR_CT_SYNC_INSTALL_DIR, "xfwd_dsr_ct_sync.sha256")
DSR_CT_SYNC_PORTS_PATH = "/run/xforwarder/dsr_synack_ports.txt"
DSR_CT_SYNC_UNIT_PATH = "/etc/systemd/system/xfwd-dsr-ct-sync.service"
DSR_CT_SYNC_SERVICE = "xfwd-dsr-ct-sync.service"
DSR_CT_SYNC_LEGACY_NFT_TABLE = "xfwd_dsr_ct_sync"
DSR_CT_SYNC_LEGACY_NFT_CONF = "/etc/nftables-dsr-ct-sync.nft"

_SRC_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dsr_ct_sync.c")


def _find_bin(name: str) -> Optional[str]:
    """Locate a system binary even when systemd restricts PATH."""
    found = shutil.which(name)
    if found:
        return found
    for d in ("/usr/bin", "/bin", "/usr/sbin", "/sbin"):
        candidate = f"{d}/{name}"
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _validate_safe_path(path: str, label: str) -> str:
    s = str(path or "").strip()
    if not s or any(ch.isspace() or ord(ch) < 32 for ch in s):
        raise ValueError(f"Invalid {label}: {path!r}")
    return s


def _validate_ipv4(ip_str: str) -> str:
    ip_obj = ipaddress.IPv4Address(str(ip_str or "").strip().strip("[]"))
    return str(ip_obj)


def _atomic_write_text(path: str, content: str, mode: int = 0o644) -> bool:
    """Atomically writes text only if existing content differs. Returns True if written."""
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                if f.read() == content:
                    return False
    except OSError:
        pass
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(content)
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.isfile(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise
    return True


def _normalize_bindings(
    bindings: Iterable[Union[int, Tuple[str, int]]],
    fallback_ip: str = "",
    exclude_ports: Optional[Set[int]] = None,
) -> List[Tuple[str, int]]:
    excluded = set(exclude_ports) if exclude_ports is not None else {22}
    excluded.add(22)

    fb_ip = ""
    if fallback_ip:
        try:
            fb_ip = _validate_ipv4(fallback_ip)
        except ValueError:
            fb_ip = ""

    by_port = {}
    for item in (bindings or []):
        ip_s = ""
        port_raw = None
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            try:
                ip_s = _validate_ipv4(str(item[0]))
            except ValueError:
                continue
            port_raw = item[1]
        elif isinstance(item, int) and not isinstance(item, bool):
            ip_s = fb_ip
            port_raw = item
        else:
            continue

        try:
            p = int(port_raw)
        except (TypeError, ValueError):
            continue
        if 1 <= p <= 65535 and p not in excluded:
            by_port[p] = ip_s

    return [(by_port[p], p) for p in sorted(by_port)]


def write_dsr_ports_file(
    bindings: Iterable[Union[int, Tuple[str, int]]],
    ports_path: str = DSR_CT_SYNC_PORTS_PATH,
    exclude_ports: Optional[Set[int]] = None,
    fallback_ip: str = "",
) -> bool:
    """Atomically writes sorted active nftables_dsr_synack `(ip, port)` bindings, excluding protected ports."""
    norm = _normalize_bindings(bindings, fallback_ip=fallback_ip, exclude_ports=exclude_ports)
    lines = [f"{ip_s} {p}\n" if ip_s else f"{p}\n" for ip_s, p in norm]
    return _atomic_write_text(ports_path, "".join(lines), mode=0o644)


def build_systemd_unit(
    wan_iface: str,
    iran_ip: str = "",
    ports_path: str = DSR_CT_SYNC_PORTS_PATH,
    mark: str = DSR_CT_SYNC_MARK,
    bin_path: str = DSR_CT_SYNC_BIN,
    idle_sec: int = 300,
) -> str:
    """Builds the systemd unit definition for xfwd-dsr-ct-sync.service with strict input validation."""
    clean_iface = str(wan_iface or "").strip()
    if not IFACE_NAME_REGEX.match(clean_iface):
        raise ValueError(f"Invalid interface name: {wan_iface!r}")

    clean_mark = str(mark or "").strip()
    if not _MARK_REGEX.match(clean_mark):
        raise ValueError(f"Invalid fwmark: {mark!r}")

    try:
        idle_val = int(idle_sec)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid idle_sec: {idle_sec!r}")
    if not (60 <= idle_val <= 86400):
        raise ValueError(f"idle_sec out of range (60..86400): {idle_sec!r}")

    clean_bin = _validate_safe_path(bin_path, "bin_path")
    clean_ports_path = _validate_safe_path(ports_path, "ports_path")

    ip_arg = ""
    if iran_ip and str(iran_ip).strip():
        ip_arg = f" --ip {_validate_ipv4(iran_ip)}"

    return (
        "[Unit]\n"
        "Description=XForwarder DSR Upstream Conntrack Lifecycle Synchronizer\n"
        "After=network-online.target xforwarder.service\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={clean_bin} --iface {clean_iface}{ip_arg} --ports-file {clean_ports_path} --mark {clean_mark} --idle-sec {idle_val}\n"
        "Restart=always\n"
        "RestartSec=2\n"
        "MemoryMax=128M\n"
        "CPUQuota=15%\n"
        "StandardOutput=journal\n"
        "StandardError=journal\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _cleanup_legacy_standalone_table() -> None:
    """Removes legacy standalone table ip xfwd_dsr_ct_sync once xfwd_orchestrator owns raw_output."""
    nft_bin = _find_bin("nft")
    if nft_bin:
        subprocess.run(
            [nft_bin, "delete", "table", "ip", DSR_CT_SYNC_LEGACY_NFT_TABLE],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    try:
        if os.path.isfile(DSR_CT_SYNC_LEGACY_NFT_CONF):
            os.remove(DSR_CT_SYNC_LEGACY_NFT_CONF)
    except OSError:
        pass


def stop_dsr_ct_sync(
    ports_path: str = DSR_CT_SYNC_PORTS_PATH,
    unit_path: str = DSR_CT_SYNC_UNIT_PATH,
) -> None:
    """Stops and disables xfwd-dsr-ct-sync.service if installed and cleans ports file."""
    if sys.platform != "linux":
        return
    try:
        sctl = _find_bin("systemctl")
        if os.path.isfile(unit_path) and sctl:
            subprocess.run(
                [sctl, "stop", DSR_CT_SYNC_SERVICE],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
            subprocess.run(
                [sctl, "disable", DSR_CT_SYNC_SERVICE],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
    except Exception:
        pass
    try:
        if os.path.isfile(ports_path):
            os.remove(ports_path)
    except OSError:
        pass


def ensure_dsr_ct_sync(
    wan_iface: str,
    iran_ip: str = "",
    ports: Optional[Iterable[Union[int, Tuple[str, int]]]] = None,
    web_port: int = 2053,
    *,
    bindings: Optional[Iterable[Union[int, Tuple[str, int]]]] = None,
    idle_sec: int = 300,
    src_path: str = _SRC_PATH,
    bin_path: str = DSR_CT_SYNC_BIN,
    sha_path: str = DSR_CT_SYNC_SHA,
    ports_path: str = DSR_CT_SYNC_PORTS_PATH,
    unit_path: str = DSR_CT_SYNC_UNIT_PATH,
) -> Tuple[bool, Optional[str]]:
    """Compiles, configures, and ensures xfwd-dsr-ct-sync.service is active for DSR SYN-ACK bindings."""
    raw_items = bindings if bindings is not None else (ports or [])
    excluded = {22, int(web_port or 2053)}
    norm = _normalize_bindings(raw_items, fallback_ip=iran_ip, exclude_ports=excluded)
    # Require an explicit IPv4 source IP on every active binding
    valid_bindings = [(ip_s, p) for ip_s, p in norm if ip_s]

    if not valid_bindings or not wan_iface or not IFACE_NAME_REGEX.match(str(wan_iface).strip()):
        stop_dsr_ct_sync(ports_path=ports_path, unit_path=unit_path)
        return True, None

    sctl = _find_bin("systemctl") if sys.platform == "linux" else None
    if sys.platform != "linux" or not sctl:
        return True, None

    try:
        write_dsr_ports_file(valid_bindings, ports_path=ports_path, exclude_ports=excluded)
    except OSError as exc:
        return False, f"Failed writing DSR ports file: {exc}"

    rebuilt = False
    try:
        if os.path.isfile(src_path):
            src_hash = _file_sha256(src_path)
            cur_hash = ""
            if os.path.isfile(sha_path):
                with open(sha_path, "r", encoding="utf-8") as f:
                    cur_hash = f.read().strip()
            if not os.path.isfile(bin_path) or cur_hash != src_hash:
                gcc_bin = _find_bin("gcc")
                if not gcc_bin:
                    if not os.path.isfile(bin_path):
                        print("[WARN] gcc not installed; cannot build xfwd_dsr_ct_sync", file=sys.stderr)
                        return False, "gcc not installed"
                else:
                    os.makedirs(os.path.dirname(bin_path), exist_ok=True)
                    tmp_bin = f"{bin_path}.tmp.{os.getpid()}"
                    res = subprocess.run(
                        [gcc_bin, "-O2", "-Wall", "-Wextra", "-Werror", src_path, "-o", tmp_bin],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    if res.returncode != 0:
                        try:
                            if os.path.isfile(tmp_bin):
                                os.remove(tmp_bin)
                        except OSError:
                            pass
                        err_msg = (res.stderr or res.stdout or "gcc failed").strip()
                        return False, f"Compile xfwd_dsr_ct_sync failed: {err_msg}"
                    os.chmod(tmp_bin, 0o755)
                    os.replace(tmp_bin, bin_path)
                    _atomic_write_text(sha_path, src_hash + "\n", mode=0o644)
                    rebuilt = True
        elif not os.path.isfile(bin_path):
            return False, f"Missing source and binary for xfwd_dsr_ct_sync ({src_path})"

        unit_text = build_systemd_unit(
            wan_iface=wan_iface,
            iran_ip="",
            ports_path=ports_path,
            bin_path=bin_path,
            idle_sec=idle_sec,
        )
        unit_changed = _atomic_write_text(unit_path, unit_text, mode=0o644)
        _cleanup_legacy_standalone_table()

        if unit_changed:
            subprocess.run([sctl, "daemon-reload"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
            subprocess.run([sctl, "enable", DSR_CT_SYNC_SERVICE], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
            res = subprocess.run([sctl, "restart", DSR_CT_SYNC_SERVICE], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15, check=False)
            if res.returncode != 0:
                return False, (res.stderr or "systemctl restart failed").strip()
        elif rebuilt:
            res = subprocess.run([sctl, "restart", DSR_CT_SYNC_SERVICE], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15, check=False)
            if res.returncode != 0:
                return False, (res.stderr or "systemctl restart failed").strip()
        else:
            chk = subprocess.run([sctl, "is-active", "--quiet", DSR_CT_SYNC_SERVICE], timeout=5, check=False)
            if chk.returncode != 0:
                subprocess.run([sctl, "enable", DSR_CT_SYNC_SERVICE], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
                res = subprocess.run([sctl, "start", DSR_CT_SYNC_SERVICE], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15, check=False)
                if res.returncode != 0:
                    return False, (res.stderr or "systemctl start failed").strip()
        return True, None
    except ValueError as exc:
        return False, f"Invalid xfwd-dsr-ct-sync config: {exc}"
    except OSError as exc:
        return False, f"OS error reconciling xfwd-dsr-ct-sync: {exc}"
    except Exception as exc:
        return False, f"Error reconciling xfwd-dsr-ct-sync: {exc}"
