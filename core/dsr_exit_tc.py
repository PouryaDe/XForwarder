#!/usr/bin/env python3
"""
XForwarder - Exit Server DSR Kernel TC (eBPF) Controller.

Compiles `core/dsr_exit_spoof.c` with SHA-256 caching (dual BTF/libbpf & legacy
iproute2 ELF support), attaches `tc clsact egress` filters at dedicated priority
`pref 50` on the WAN NIC (`tc_egress_eth`) and raw L3 `detour*` IPIP tunnels
(`tc_egress_l3`), and synchronizes the pinned BPF hash map directly through the
Linux `bpf()` syscall using Python standard library `ctypes` (zero pip deps,
zero `gcc`/`bpftool` requirement).

Safety invariants:
- NEVER runs `tc qdisc del dev <iface> clsact` (coexists with `bpftun` ingress).
- Always closes BPF file descriptors via `try/finally`.
- Validates interface names and IPv4/port tuples before touching kernel state.
"""

import argparse
import ctypes
import hashlib
import ipaddress
import json
import os
import platform
import shutil
import socket
import struct
import subprocess
import sys
import threading
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    from core.config_manager import IFACE_NAME_REGEX
except ImportError:
    import re
    IFACE_NAME_REGEX = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.\-]{0,14}$")

DSR_TC_LIB_DIR = "/usr/local/lib/xfwd-dsr-tc"
DSR_TC_OBJ_LEGACY = os.path.join(DSR_TC_LIB_DIR, "dsr_exit_spoof.o")
DSR_TC_OBJ_BTF = os.path.join(DSR_TC_LIB_DIR, "dsr_exit_spoof_btf.o")
DSR_TC_STATE_PATH = "/run/xforwarder/dsr_exit_tc.json"
DSR_TC_PREF = 50
DSR_TC_MAP_NAME = "xfwd_dsr_spoof"
DSR_TC_STAT_MAP_NAME = "xfwd_dsr_stat"

_SRC_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dsr_exit_spoof.c")

_BPF_MAP_LOOKUP_ELEM = 1
_BPF_MAP_UPDATE_ELEM = 2
_BPF_MAP_DELETE_ELEM = 3
_BPF_MAP_GET_NEXT_KEY = 4
_BPF_OBJ_GET = 7
_BPF_ANY = 0
_BPF_ATTR_SIZE = 128

_BPF_SYSCALL_NR: Dict[str, int] = {
    "x86_64": 321,
    "amd64": 321,
    "aarch64": 280,
    "arm64": 280,
    "riscv64": 280,
}

_PIN_DIRS = ("/sys/fs/bpf/tc/globals", "/sys/fs/bpf")
_LIBC_CACHE: Optional[Any] = None


def _find_bin(name: str) -> Optional[str]:
    found = shutil.which(name)
    if found:
        return found
    for d in ("/usr/sbin", "/sbin", "/usr/bin", "/bin"):
        cand = os.path.join(d, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, sort_keys=True)
    os.replace(tmp_path, path)


def _load_state(state_path: str = DSR_TC_STATE_PATH) -> Dict[str, Any]:
    if not state_path or not os.path.isfile(state_path):
        return {}
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _get_libc():
    global _LIBC_CACHE
    if _LIBC_CACHE is not None:
        return _LIBC_CACHE
    lib = ctypes.CDLL(None, use_errno=True)
    lib.syscall.restype = ctypes.c_long
    _LIBC_CACHE = lib
    return _LIBC_CACHE


def _get_bpf_syscall_nr() -> Optional[int]:
    return _BPF_SYSCALL_NR.get(platform.machine().lower())


def _bpf_syscall(cmd: int, attr_buf: ctypes.Array) -> int:
    nr = _get_bpf_syscall_nr()
    if nr is None:
        raise OSError(f"Unsupported architecture for sys_bpf: {platform.machine()}")
    libc = _get_libc()
    res = int(libc.syscall(ctypes.c_long(nr), ctypes.c_int(cmd), ctypes.byref(attr_buf), ctypes.c_uint(len(attr_buf))))
    if res < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err) if err else "bpf syscall failed")
    return res


def _bpf_obj_get(pin_path: str) -> int:
    raw_path = pin_path.encode("utf-8") + b"\x00"
    path_buf = ctypes.create_string_buffer(raw_path)
    attr = (ctypes.c_uint8 * _BPF_ATTR_SIZE)()
    struct.pack_into("Q", attr, 0, ctypes.addressof(path_buf))
    return _bpf_syscall(_BPF_OBJ_GET, attr)


def _bpf_map_update(map_fd: int, key_bytes: bytes, val_bytes: bytes, flags: int = _BPF_ANY) -> None:
    k_buf = ctypes.create_string_buffer(key_bytes, len(key_bytes))
    v_buf = ctypes.create_string_buffer(val_bytes, len(val_bytes))
    attr = (ctypes.c_uint8 * _BPF_ATTR_SIZE)()
    struct.pack_into("I", attr, 0, map_fd)
    struct.pack_into("Q", attr, 8, ctypes.addressof(k_buf))
    struct.pack_into("Q", attr, 16, ctypes.addressof(v_buf))
    struct.pack_into("Q", attr, 24, flags)
    _bpf_syscall(_BPF_MAP_UPDATE_ELEM, attr)


def _bpf_map_delete(map_fd: int, key_bytes: bytes) -> None:
    k_buf = ctypes.create_string_buffer(key_bytes, len(key_bytes))
    attr = (ctypes.c_uint8 * _BPF_ATTR_SIZE)()
    struct.pack_into("I", attr, 0, map_fd)
    struct.pack_into("Q", attr, 8, ctypes.addressof(k_buf))
    try:
        _bpf_syscall(_BPF_MAP_DELETE_ELEM, attr)
    except OSError as exc:
        if exc.errno != 2:  # Ignore ENOENT
            raise


def _bpf_map_get_next_key(map_fd: int, key_bytes: Optional[bytes], key_size: int = 8) -> Optional[bytes]:
    k_buf = ctypes.create_string_buffer(key_bytes, key_size) if key_bytes is not None else None
    nk_buf = ctypes.create_string_buffer(key_size)
    attr = (ctypes.c_uint8 * _BPF_ATTR_SIZE)()
    struct.pack_into("I", attr, 0, map_fd)
    struct.pack_into("Q", attr, 8, ctypes.addressof(k_buf) if k_buf is not None else 0)
    struct.pack_into("Q", attr, 16, ctypes.addressof(nk_buf))
    try:
        _bpf_syscall(_BPF_MAP_GET_NEXT_KEY, attr)
    except OSError as exc:
        if exc.errno == 2:  # ENOENT = end of iteration
            return None
        raise
    return bytes(nk_buf.raw[:key_size])


def _get_possible_cpu_count(possible_path: str = "/sys/devices/system/cpu/possible") -> int:
    try:
        if os.path.isfile(possible_path):
            with open(possible_path, "r", encoding="utf-8") as f:
                raw = f.read().strip()
            total = 0
            for part in raw.split(","):
                part = part.strip()
                if not part:
                    continue
                if "-" in part:
                    a, b = part.split("-", 1)
                    total += (int(b) - int(a) + 1)
                else:
                    total += 1
            if total > 0:
                return total
    except Exception:
        pass
    return max(1, int(os.cpu_count() or 1))


def _bpf_map_lookup_percpu_sum(map_fd: int, index: int, num_cpus: Optional[int] = None) -> int:
    cpus = int(num_cpus) if (num_cpus and num_cpus > 0) else _get_possible_cpu_count()
    k_buf = ctypes.create_string_buffer(struct.pack("<I", int(index)), 4)
    v_buf = ctypes.create_string_buffer(cpus * 8)
    attr = (ctypes.c_uint8 * _BPF_ATTR_SIZE)()
    struct.pack_into("I", attr, 0, map_fd)
    struct.pack_into("Q", attr, 8, ctypes.addressof(k_buf))
    struct.pack_into("Q", attr, 16, ctypes.addressof(v_buf))
    _bpf_syscall(_BPF_MAP_LOOKUP_ELEM, attr)
    vals = struct.unpack(f"<{cpus}Q", bytes(v_buf.raw[: cpus * 8]))
    return int(sum(vals))


def pack_spoof_key(tunnel_ip: str, backend_port: int) -> bytes:
    """Packs `(saddr, sport, pad)` in network byte order (8 bytes)."""
    ip_obj = ipaddress.IPv4Address(str(tunnel_ip).strip())
    port_i = int(backend_port)
    if not (1 <= port_i <= 65535):
        raise ValueError(f"Invalid backend_port: {backend_port}")
    return struct.pack("!4sHH", socket.inet_aton(str(ip_obj)), port_i, 0)


def pack_spoof_val(spoof_ip: str, client_port: int, backend_port: int) -> bytes:
    """Packs `(spoof_ip, rewrite_sport, flags)` (IPv4 & sport network order, flags host u16)."""
    ip_obj = ipaddress.IPv4Address(str(spoof_ip).strip())
    cp_i = int(client_port)
    bp_i = int(backend_port)
    if not (1 <= cp_i <= 65535 and 1 <= bp_i <= 65535):
        raise ValueError(f"Invalid ports: client={client_port}, backend={backend_port}")
    rewrite_sport = cp_i if cp_i != bp_i else 0
    return struct.pack("!4sH", socket.inet_aton(str(ip_obj)), rewrite_sport) + struct.pack("=H", 1)


def _normalize_entries(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_key: Dict[Tuple[str, int], Dict[str, Any]] = {}
    for raw in (entries or []):
        if not isinstance(raw, dict):
            continue
        try:
            tun_ip = str(ipaddress.IPv4Address(str(raw.get("tunnel_ip") or "").strip()))
            spoof_ip = str(ipaddress.IPv4Address(str(raw.get("spoof_ip") or "").strip()))
            bp = int(raw.get("backend_port") or 0)
            cp = int(raw.get("client_port") or bp)
        except (ValueError, TypeError):
            continue
        if not (1 <= bp <= 65535 and 1 <= cp <= 65535):
            continue
        by_key[(tun_ip, bp)] = {
            "tunnel_ip": tun_ip,
            "backend_port": bp,
            "spoof_ip": spoof_ip,
            "client_port": cp,
        }
    return [by_key[k] for k in sorted(by_key)]


def detect_tc_uses_libbpf(tc_bin: str) -> bool:
    """Returns True if `tc` binary is linked against `libbpf` (requires BTF SEC('.maps'))."""
    ldd_bin = _find_bin("ldd")
    if not ldd_bin or not tc_bin:
        return False
    try:
        res = subprocess.run(
            [ldd_bin, tc_bin],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5.0,
            check=False,
        )
        return "libbpf" in (res.stdout or "")
    except Exception:
        return False


def is_l3_interface(iface: str, sys_net_dir: str = "/sys/class/net") -> bool:
    """Returns False for Ethernet (ARPHRD_ETHER == 1), True for raw L3 tunnels (IPIP detour*)."""
    clean = str(iface or "").strip()
    if not clean or "/" in clean or ".." in clean or not IFACE_NAME_REGEX.match(clean):
        return False
    type_path = os.path.join(sys_net_dir, clean, "type")
    if not os.path.isfile(type_path):
        return False
    try:
        with open(type_path, "r", encoding="utf-8") as f:
            arp_type = int(f.read().strip())
        return arp_type != 1
    except Exception:
        return False


def discover_detour_ifaces(sys_net_dir: str = "/sys/class/net") -> List[str]:
    """Discovers active RAM-only `detour*` IPIP tunnel interfaces."""
    if not sys_net_dir or not os.path.isdir(sys_net_dir):
        return []
    found: List[str] = []
    try:
        for name in os.listdir(sys_net_dir):
            if name.startswith("detour") and IFACE_NAME_REGEX.match(name):
                found.append(name)
    except OSError:
        return []
    return sorted(found)


def ensure_bpffs_mounted() -> bool:
    """Ensures BPF filesystem is mounted at `/sys/fs/bpf` with `tc/globals` ready."""
    globals_dir = "/sys/fs/bpf/tc/globals"
    if os.path.isdir(globals_dir):
        return True
    mount_bin = _find_bin("mount")
    if mount_bin:
        try:
            subprocess.run(
                [mount_bin, "-t", "bpf", "bpf", "/sys/fs/bpf"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                check=False,
            )
        except Exception:
            pass
    try:
        os.makedirs(globals_dir, exist_ok=True)
        return os.path.isdir(globals_dir)
    except OSError:
        return False


def ensure_bpf_object_compiled(
    use_btf: bool,
    *,
    src_path: str = _SRC_PATH,
    lib_dir: str = DSR_TC_LIB_DIR,
) -> Tuple[bool, str]:
    """
    Compiles `core/dsr_exit_spoof.c` with SHA-256 caching.
    Returns `(True, obj_path)` on success or `(False, error_msg)` on failure.
    """
    if not os.path.isfile(src_path):
        return False, f"eBPF source file missing: {src_path}"
    obj_name = "dsr_exit_spoof_btf.o" if use_btf else "dsr_exit_spoof.o"
    obj_path = os.path.join(lib_dir, obj_name)
    sha_path = f"{obj_path}.sha256"

    try:
        src_hash = _file_sha256(src_path)
    except OSError as exc:
        return False, f"Unable to hash eBPF source: {exc}"

    tag = f"{src_hash}:{'btf' if use_btf else 'legacy'}"
    if os.path.isfile(obj_path) and os.path.isfile(sha_path):
        try:
            with open(sha_path, "r", encoding="utf-8") as f:
                if f.read().strip() == tag:
                    return True, obj_path
        except OSError:
            pass

    clang_bin = _find_bin("clang")
    if not clang_bin:
        return False, "clang not found (required to compile dsr_exit_spoof.c)"

    try:
        os.makedirs(lib_dir, exist_ok=True)
    except OSError as exc:
        return False, f"Cannot create {lib_dir}: {exc}"

    tmp_obj = f"{obj_path}.tmp.{os.getpid()}.{threading.get_ident()}"
    cmd = [clang_bin, "-O2", "-g", "-Wall", "-Wextra", "-Werror"]
    if use_btf:
        cmd.append("-DXFWD_LIBBPF")
    cmd.extend(["-target", "bpf", "-c", src_path, "-o", tmp_obj])

    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30.0, check=False)
    except Exception as exc:
        if os.path.isfile(tmp_obj):
            try:
                os.remove(tmp_obj)
            except OSError:
                pass
        return False, f"clang execution error: {exc}"

    if res.returncode != 0:
        if os.path.isfile(tmp_obj):
            try:
                os.remove(tmp_obj)
            except OSError:
                pass
        err_msg = (res.stderr or res.stdout or "clang failed").strip()
        return False, f"eBPF compile failed: {err_msg}"

    try:
        os.replace(tmp_obj, obj_path)
        sha_tmp = f"{sha_path}.tmp.{os.getpid()}.{threading.get_ident()}"
        with open(sha_tmp, "w", encoding="utf-8") as f:
            f.write(tag + "\n")
        os.replace(sha_tmp, sha_path)
    except OSError as exc:
        return False, f"Failed installing compiled eBPF object: {exc}"
    return True, obj_path


def _tc_has_clsact(tc_bin: str, iface: str) -> bool:
    res = subprocess.run(
        [tc_bin, "qdisc", "show", "dev", iface],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=5.0,
        check=False,
    )
    return "qdisc clsact " in (res.stdout or "")


def _tc_has_egress_pref(tc_bin: str, iface: str, pref: int = DSR_TC_PREF) -> bool:
    res = subprocess.run(
        [tc_bin, "filter", "show", "dev", iface, "egress"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=5.0,
        check=False,
    )
    out = res.stdout or ""
    pref_tok = f"pref {int(pref)} "
    return any(pref_tok in ln and "bpf" in ln for ln in out.splitlines())


def attach_tc_egress_filter(
    tc_bin: str,
    iface: str,
    obj_path: str,
    pref: int = DSR_TC_PREF,
    sys_net_dir: str = "/sys/class/net",
) -> Tuple[bool, Optional[str]]:
    """
    Adds `clsact` qdisc ONLY if missing, then replaces the `egress` eBPF filter
    at `pref` (`tc_egress_eth` for Ethernet NICs, `tc_egress_l3` for raw L3 tunnels).
    """
    clean_if = str(iface or "").strip()
    if not clean_if or not IFACE_NAME_REGEX.match(clean_if):
        return False, f"Invalid interface name: {iface!r}"

    if not _tc_has_clsact(tc_bin, clean_if):
        add_res = subprocess.run(
            [tc_bin, "qdisc", "add", "dev", clean_if, "clsact"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5.0,
            check=False,
        )
        if add_res.returncode != 0:
            err_txt = (add_res.stderr or "").strip()
            if "file exists" not in err_txt.lower():
                return False, f"tc qdisc add clsact failed on {clean_if}: {err_txt}"

    sec = "tc_egress_l3" if is_l3_interface(clean_if, sys_net_dir=sys_net_dir) else "tc_egress_eth"
    rep_res = subprocess.run(
        [tc_bin, "filter", "replace", "dev", clean_if, "egress", "pref", str(int(pref)), "bpf", "da", "obj", obj_path, "sec", sec],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        timeout=10.0,
        check=False,
    )
    if rep_res.returncode != 0:
        err_txt = (rep_res.stderr or "").strip()
        return False, f"tc filter replace failed on {clean_if} ({sec}): {err_txt}"
    return True, None


def detach_tc_egress_filter(tc_bin: str, iface: str, pref: int = DSR_TC_PREF) -> None:
    """
    Detaches ONLY the XForwarder egress filter at `pref`.
    NEVER deletes the `clsact` qdisc so coexisting `bpftun` ingress filters remain untouched.
    """
    clean_if = str(iface or "").strip()
    if not clean_if or not IFACE_NAME_REGEX.match(clean_if):
        return
    subprocess.run(
        [tc_bin, "filter", "del", "dev", clean_if, "egress", "pref", str(int(pref))],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=5.0,
        check=False,
    )


def _locate_pin_path(map_name: str) -> Optional[str]:
    for d in _PIN_DIRS:
        cand = os.path.join(d, map_name)
        if os.path.exists(cand):
            return cand
    return None


def sync_spoof_map(
    pin_path: str,
    entries: List[Dict[str, Any]],
    *,
    prune_stale: bool = True,
) -> Tuple[bool, Optional[str]]:
    """Diff-synchronizes the pinned `xfwd_dsr_spoof` BPF hash map without dropping live entries."""
    norm = _normalize_entries(entries)
    desired: Dict[bytes, bytes] = {
        pack_spoof_key(e["tunnel_ip"], e["backend_port"]): pack_spoof_val(e["spoof_ip"], e["client_port"], e["backend_port"])
        for e in norm
    }
    fd = -1
    try:
        fd = _bpf_obj_get(pin_path)
        existing_keys: Set[bytes] = set()
        if prune_stale:
            prev_key: Optional[bytes] = None
            while True:
                nxt = _bpf_map_get_next_key(fd, prev_key, key_size=8)
                if nxt is None or nxt in existing_keys:
                    break
                existing_keys.add(nxt)
                prev_key = nxt

        for k_bytes, v_bytes in desired.items():
            _bpf_map_update(fd, k_bytes, v_bytes, _BPF_ANY)

        if prune_stale:
            for stale_k in existing_keys - set(desired.keys()):
                _bpf_map_delete(fd, stale_k)
        return True, None
    except Exception as exc:
        return False, f"BPF map sync failed ({pin_path}): {exc}"
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def are_dsr_exit_tc_prereqs_present() -> bool:
    """Fast check (no compilation) for whether `tc`, `clang`, and `sys_bpf` are present."""
    return bool(_find_bin("tc") and _find_bin("clang") and _get_bpf_syscall_nr() is not None)


def prune_dsr_exit_tc_map(
    entries: List[Dict[str, Any]],
    state_path: str = DSR_TC_STATE_PATH,
) -> Tuple[bool, Optional[str]]:
    """
    Prunes stale keys from the pinned BPF spoof map and updates `state.json`
    after `nftables`/`haproxy` apply succeeds (two-phase safe rollback).
    """
    if sys.platform != "linux":
        return True, None
    norm = _normalize_entries(entries)
    state = _load_state(state_path)
    pin_path = str(state.get("pin_path") or "") or _locate_pin_path(DSR_TC_MAP_NAME) or ""
    if not pin_path:
        return False, f"Pinned BPF map '{DSR_TC_MAP_NAME}' not found"
    ok_sync, err_sync = sync_spoof_map(pin_path, norm, prune_stale=True)
    if not ok_sync:
        return False, err_sync
    if state:
        state["entries"] = norm
        try:
            _atomic_write_json(state_path, state)
        except OSError:
            pass
    return True, None


def _read_stat_counters(stat_pin_path: Optional[str]) -> Tuple[int, int]:
    if not stat_pin_path or not os.path.exists(stat_pin_path):
        return 0, 0
    fd = -1
    try:
        fd = _bpf_obj_get(stat_pin_path)
        pkts = _bpf_map_lookup_percpu_sum(fd, 0)
        nbytes = _bpf_map_lookup_percpu_sum(fd, 1)
        return pkts, nbytes
    except Exception:
        return 0, 0
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _cleanup_pinned_maps() -> None:
    for d in _PIN_DIRS:
        for mname in (DSR_TC_MAP_NAME, DSR_TC_STAT_MAP_NAME):
            p = os.path.join(d, mname)
            try:
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass


def cleanup_dsr_exit_tc(state_path: str = DSR_TC_STATE_PATH) -> None:
    """
    Removes XForwarder's `egress pref 50` TC filters and pinned maps without ever
    removing the `clsact` qdisc (preserving `bpftun` ingress filters).
    """
    prev = _load_state(state_path)
    tc_bin = _find_bin("tc")
    if tc_bin:
        ifaces: Set[str] = set()
        for cand in (prev.get("attached_ifaces") or []):
            s = str(cand or "").strip()
            if s and IFACE_NAME_REGEX.match(s):
                ifaces.add(s)
        wan_prev = str(prev.get("wan_iface") or "").strip()
        if wan_prev and IFACE_NAME_REGEX.match(wan_prev):
            ifaces.add(wan_prev)
        for iface in sorted(ifaces):
            detach_tc_egress_filter(tc_bin, iface, pref=DSR_TC_PREF)
    _cleanup_pinned_maps()
    try:
        if state_path and os.path.isfile(state_path):
            os.remove(state_path)
    except OSError:
        pass


def ensure_dsr_exit_tc(
    wan_iface: str,
    entries: List[Dict[str, Any]],
    detour_ifaces: Optional[List[str]] = None,
    state_path: str = DSR_TC_STATE_PATH,
    *,
    prune_stale: bool = True,
    sys_net_dir: str = "/sys/class/net",
    src_path: str = _SRC_PATH,
    lib_dir: str = DSR_TC_LIB_DIR,
) -> Tuple[bool, Optional[str]]:
    """
    Ensures the `kernel_tc` eBPF spoofer is compiled, attached on `wan_iface` +
    all `detour*` interfaces, and synchronized with `entries`.
    When `prune_stale=False`, existing map entries are retained until the caller
    commits nftables/HAProxy and invokes `prune_dsr_exit_tc_map()`.
    """
    norm_entries = _normalize_entries(entries)
    if not norm_entries:
        if prune_stale:
            cleanup_dsr_exit_tc(state_path=state_path)
        return True, None

    clean_wan = str(wan_iface or "").strip()
    if not clean_wan or not IFACE_NAME_REGEX.match(clean_wan):
        return False, f"Invalid WAN interface: {wan_iface!r}"

    if sys.platform != "linux":
        return True, None

    tc_bin = _find_bin("tc")
    if not tc_bin:
        return False, "iproute2 'tc' binary not found"

    if _get_bpf_syscall_nr() is None:
        return False, f"Unsupported architecture for sys_bpf: {platform.machine()}"

    use_btf = detect_tc_uses_libbpf(tc_bin)
    ok_obj, obj_or_err = ensure_bpf_object_compiled(use_btf, src_path=src_path, lib_dir=lib_dir)
    if not ok_obj:
        return False, obj_or_err

    if not ensure_bpffs_mounted():
        return False, "Failed to mount /sys/fs/bpf/tc/globals"

    prev = _load_state(state_path)
    prev_ifaces: Set[str] = {
        str(x).strip() for x in (prev.get("attached_ifaces") or [])
        if str(x).strip() and IFACE_NAME_REGEX.match(str(x).strip())
    }

    raw_detours = detour_ifaces if detour_ifaces is not None else discover_detour_ifaces(sys_net_dir=sys_net_dir)
    target_ifaces: List[str] = [clean_wan]
    for dif in sorted(set(str(x).strip() for x in raw_detours if str(x).strip())):
        if dif != clean_wan and IFACE_NAME_REGEX.match(dif):
            target_ifaces.append(dif)

    newly_attached: List[str] = []

    def _rollback_newly_attached() -> None:
        for rolled in newly_attached:
            if rolled not in prev_ifaces:
                detach_tc_egress_filter(tc_bin, rolled, pref=DSR_TC_PREF)

    for iface in target_ifaces:
        ok_att, err_att = attach_tc_egress_filter(tc_bin, iface, obj_or_err, pref=DSR_TC_PREF, sys_net_dir=sys_net_dir)
        if not ok_att:
            _rollback_newly_attached()
            return False, err_att
        newly_attached.append(iface)

    pin_path = _locate_pin_path(DSR_TC_MAP_NAME)
    if not pin_path:
        _rollback_newly_attached()
        return False, f"Pinned BPF map '{DSR_TC_MAP_NAME}' not found after tc filter attach"

    ok_sync, err_sync = sync_spoof_map(pin_path, norm_entries, prune_stale=prune_stale)
    if not ok_sync:
        _rollback_newly_attached()
        return False, err_sync

    for stale_if in sorted(prev_ifaces - set(target_ifaces)):
        detach_tc_egress_filter(tc_bin, stale_if, pref=DSR_TC_PREF)

    recorded_entries = norm_entries
    if not prune_stale and prev.get("entries"):
        recorded_entries = _normalize_entries(list(prev.get("entries") or []) + norm_entries)

    stat_pin = _locate_pin_path(DSR_TC_STAT_MAP_NAME) or ""
    state_payload: Dict[str, Any] = {
        "wan_iface": clean_wan,
        "attached_ifaces": target_ifaces,
        "obj_path": obj_or_err,
        "pin_path": pin_path,
        "stat_pin_path": stat_pin,
        "use_btf": use_btf,
        "entries": recorded_entries,
    }
    try:
        _atomic_write_json(state_path, state_payload)
    except OSError:
        pass
    return True, None


def reconcile_dsr_exit_tc(
    state_path: str = DSR_TC_STATE_PATH,
    sys_net_dir: str = "/sys/class/net",
) -> bool:
    """
    Idempotently re-attaches `egress pref 50` filters if a WAN/detour interface
    flapped or a new RAM-only `detour*` tunnel appeared, and refreshes the BPF map.
    Returns True if any repair action was executed.
    """
    if sys.platform != "linux":
        return False
    state = _load_state(state_path)
    entries = state.get("entries") or []
    wan_iface = str(state.get("wan_iface") or "").strip()
    obj_path = str(state.get("obj_path") or "").strip()
    if not entries or not wan_iface or not obj_path or not os.path.isfile(obj_path):
        return False
    tc_bin = _find_bin("tc")
    if not tc_bin:
        return False

    desired_ifaces: List[str] = [wan_iface]
    for dif in discover_detour_ifaces(sys_net_dir=sys_net_dir):
        if dif != wan_iface:
            desired_ifaces.append(dif)

    repaired = False
    confirmed_ifaces: List[str] = []
    for iface in desired_ifaces:
        if not os.path.exists(os.path.join(sys_net_dir, iface)):
            continue
        if _tc_has_egress_pref(tc_bin, iface, pref=DSR_TC_PREF):
            confirmed_ifaces.append(iface)
            continue
        ok_att, err_att = attach_tc_egress_filter(tc_bin, iface, obj_path, pref=DSR_TC_PREF, sys_net_dir=sys_net_dir)
        if ok_att:
            confirmed_ifaces.append(iface)
            repaired = True
        elif err_att:
            print(f"[WARN] DSR kernel_tc reconcile attach failed on {iface}: {err_att}", file=sys.stderr)

    pin_path = str(state.get("pin_path") or "") or _locate_pin_path(DSR_TC_MAP_NAME) or ""
    if not pin_path or not os.path.exists(pin_path):
        ok_re, _ = ensure_dsr_exit_tc(wan_iface, entries, state_path=state_path, sys_net_dir=sys_net_dir)
        return ok_re

    if repaired or set(confirmed_ifaces) != set(state.get("attached_ifaces") or []):
        ok_sync, err_sync = sync_spoof_map(pin_path, entries, prune_stale=True)
        if not ok_sync:
            print(f"[WARN] DSR kernel_tc reconcile map sync failed: {err_sync}", file=sys.stderr)
            return False
        state["attached_ifaces"] = confirmed_ifaces
        try:
            _atomic_write_json(state_path, state)
        except OSError:
            pass
    return repaired


def get_dsr_exit_tc_status(state_path: str = DSR_TC_STATE_PATH) -> Dict[str, Any]:
    """Returns diagnostic telemetry and availability info for `kernel_tc`."""
    tc_bin = _find_bin("tc")
    clang_bin = _find_bin("clang")
    libbpf = detect_tc_uses_libbpf(tc_bin) if (tc_bin and sys.platform == "linux") else False
    state = _load_state(state_path)
    entries = state.get("entries") or []
    attached = state.get("attached_ifaces") or []
    stat_pin = str(state.get("stat_pin_path") or "") or (_locate_pin_path(DSR_TC_STAT_MAP_NAME) if sys.platform == "linux" else "") or ""
    pkts, nbytes = _read_stat_counters(stat_pin) if (sys.platform == "linux" and stat_pin) else (0, 0)
    return {
        "active": bool(entries and attached),
        "available": bool(tc_bin and clang_bin and _get_bpf_syscall_nr() is not None),
        "has_clang": bool(clang_bin),
        "has_tc": bool(tc_bin),
        "libbpf": bool(libbpf),
        "wan_iface": str(state.get("wan_iface") or ""),
        "attached_ifaces": list(attached),
        "entry_count": len(entries),
        "entries": list(entries),
        "spoofed_pkts": pkts,
        "spoofed_bytes": nbytes,
        "error": "",
    }


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="XForwarder DSR Exit Kernel TC (eBPF) Controller")
    parser.add_argument("--status", action="store_true", help="Print JSON status and per-CPU spoof counters")
    parser.add_argument("--check", action="store_true", help="Run preflight check for clang, tc, bpffs, and compile")
    parser.add_argument("--cleanup", action="store_true", help="Detach egress pref 50 filters and remove pinned maps")
    args = parser.parse_args(argv)

    if args.cleanup:
        cleanup_dsr_exit_tc()
        print(json.dumps({"ok": True, "action": "cleanup"}))
        return 0

    if args.check:
        tc_bin = _find_bin("tc")
        clang_bin = _find_bin("clang")
        use_btf = detect_tc_uses_libbpf(tc_bin) if (tc_bin and sys.platform == "linux") else False
        out: Dict[str, Any] = {
            "has_tc": bool(tc_bin),
            "has_clang": bool(clang_bin),
            "arch_supported": _get_bpf_syscall_nr() is not None,
            "libbpf": use_btf,
            "detour_ifaces": discover_detour_ifaces() if sys.platform == "linux" else [],
        }
        if sys.platform == "linux" and clang_bin:
            ok_c, msg = ensure_bpf_object_compiled(use_btf)
            out["compile_ok"] = ok_c
            out["compile_result"] = msg
            out["bpffs_ok"] = ensure_bpffs_mounted()
        print(json.dumps(out, indent=2))
        return 0 if (out["has_tc"] and out["has_clang"] and out["arch_supported"] and out.get("compile_ok", True)) else 1

    print(json.dumps(get_dsr_exit_tc_status(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
