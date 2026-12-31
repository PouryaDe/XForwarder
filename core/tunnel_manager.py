#!/usr/bin/env python3
"""
XForwarder - Multi-Node Tunnel Lifecycle Orchestration & Diagnostics
Validates tunnel specifications, executes two-sided atomic deployments with
automatic rollback, manages lifecycle actions, and runs ICMP/PMTU diagnostics.
"""

import base64
import glob
import io
import ipaddress
import json
import math
import os
import re
import secrets
import shlex
import shutil
import socket
import struct
import tarfile
import tempfile
import threading
import time
import urllib.parse
import uuid
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

try:
    from core.ssh_nodes import (
        BASE_DIR,
        PRIMARY_NODE_ID,
        _atomic_write_json,
        _get_storage_dir,
        _resolve_node_proxy,
        get_primary_node_record,
        list_all_nodes,
        load_nodes_store,
        run_node_command,
        sync_directory_to_node,
    )
    from core.tunnel_discovery import (
        TUNNEL_PROTOCOLS,
        _DISCOVERY_CACHE,
        _DISCOVERY_CACHE_LOCK,
        _pick_node_public_ipv4,
        build_managed_tunnel_pair_preview,
        discover_all_tunnels as _discover_all_tunnels_impl,
        discover_tunnels_fast as _discover_tunnels_fast_impl,
        discover_node_tunnels,
        get_cached_tunnel_count as _get_cached_tunnel_count_impl,
        invalidate_tunnel_discovery_cache,
        pair_discovered_tunnels,
        parse_node_tunnels_output,
        patch_discovery_cache_node,
        patch_discovery_cache_remove_node,
        patch_discovery_cache_remove_tunnel,
        recommend_tunnel_params,
    )
    from core.bpftun_support import (
        attach_bpftun_record_fields,
        build_bpftun_diag_command,
        build_bpftun_install_args,
        evaluate_bpftun_diag,
        populate_bpftun_rebuild_cfg,
        sync_compiled_bpftun_artifacts,
        validate_bpftun_fields,
    )
    from core.nonetun_support import (
        attach_nonetun_record_fields,
        build_nonetun_diag_command,
        build_nonetun_install_args,
        evaluate_nonetun_diag,
        populate_nonetun_rebuild_cfg,
        validate_nonetun_fields,
    )
except ImportError:
    from ssh_nodes import (
        BASE_DIR,
        PRIMARY_NODE_ID,
        _atomic_write_json,
        _get_storage_dir,
        _resolve_node_proxy,
        get_primary_node_record,
        list_all_nodes,
        load_nodes_store,
        run_node_command,
        sync_directory_to_node,
    )
    from tunnel_discovery import (
        TUNNEL_PROTOCOLS,
        _DISCOVERY_CACHE,
        _DISCOVERY_CACHE_LOCK,
        _pick_node_public_ipv4,
        build_managed_tunnel_pair_preview,
        discover_all_tunnels as _discover_all_tunnels_impl,
        discover_tunnels_fast as _discover_tunnels_fast_impl,
        discover_node_tunnels,
        get_cached_tunnel_count as _get_cached_tunnel_count_impl,
        invalidate_tunnel_discovery_cache,
        pair_discovered_tunnels,
        parse_node_tunnels_output,
        patch_discovery_cache_node,
        patch_discovery_cache_remove_node,
        patch_discovery_cache_remove_tunnel,
        recommend_tunnel_params,
    )
    from bpftun_support import (
        attach_bpftun_record_fields,
        build_bpftun_diag_command,
        build_bpftun_install_args,
        evaluate_bpftun_diag,
        populate_bpftun_rebuild_cfg,
        sync_compiled_bpftun_artifacts,
        validate_bpftun_fields,
    )
    from nonetun_support import (
        attach_nonetun_record_fields,
        build_nonetun_diag_command,
        build_nonetun_install_args,
        evaluate_nonetun_diag,
        populate_nonetun_rebuild_cfg,
        validate_nonetun_fields,
    )


_PSK_SAFE_REGEX = re.compile(r"^[a-zA-Z0-9_-]{4,64}$")
_HEX_64_REGEX = re.compile(r"^[0-9a-fA-F]{64}$")
_SUBNET_PREFIX_REGEX = re.compile(r"^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$")
_IFACE_REGEX = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}$")
_HOST_DOMAIN_REGEX = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,251}[a-zA-Z0-9]$|^[a-zA-Z0-9]$")
_ROUTE_PATH_REGEX = re.compile(r"^/[a-zA-Z0-9._/-]{1,64}$")
_ABS_FILE_PATH_REGEX = re.compile(r"^/[a-zA-Z0-9_./+-]{1,256}$")
_REALITY_PBK_REGEX = re.compile(r"^[A-Za-z0-9_-]{40,48}={0,2}$")
_HEX_SID_REGEX = re.compile(r"^[0-9a-fA-F]{0,16}$")


_HALF_SPOOF_OCTET_REGEX = re.compile(r"194\.225\.152\.(\d{1,3})\b")


def allocate_free_half_spoof_ip(
    preferred_octet: int = 1,
    exclude_record_id: str = "",
    extra_used: Optional[Set[str]] = None,
    tunnels_path_override: Optional[str] = None,
) -> str:
    """
    Returns the first unused `194.225.152.<X>` Half-Spoof IP across managed tunnels,
    cached discovered pairs, and local tunnel configuration files, starting at
    `preferred_octet` (falling back sequentially from .1 to .254 on collision).
    """
    try:
        pref = max(1, min(254, int(preferred_octet or 1)))
    except (TypeError, ValueError):
        pref = 1

    excl = str(exclude_record_id or "").strip()
    used: Set[int] = set()

    def _add_ip(val: Any) -> None:
        m = _HALF_SPOOF_OCTET_REGEX.search(str(val or ""))
        if m:
            oct_val = int(m.group(1))
            if 1 <= oct_val <= 254:
                used.add(oct_val)

    for ip_str in extra_used or ():
        _add_ip(ip_str)

    try:
        for rec in load_managed_tunnels(tunnels_path_override):
            rec_id = str(rec.get("id") or "").strip()
            rec_key = f"{rec.get('protocol', '')}:{rec.get('tunnel_id', '')}"
            if excl and excl in (rec_id, rec_key):
                continue
            _add_ip(rec.get("local_spoof"))
            _add_ip(rec.get("remote_spoof"))
    except Exception:
        pass

    try:
        with _DISCOVERY_CACHE_LOCK:
            cached = _DISCOVERY_CACHE.get("data") or _DISCOVERY_CACHE.get("stale") or {}
            cached_tuns = list(cached.get("tunnels") or [])
        for pair in cached_tuns:
            if not isinstance(pair, dict):
                continue
            ir = pair.get("iran") or {}
            kh = pair.get("kharej") or {}
            pair_id = str(pair.get("record_id") or "").strip()
            pair_key = f"{pair.get('protocol', '')}:{ir.get('id') or kh.get('id') or ''}"
            if excl and excl in (pair_id, pair_key):
                continue
            _add_ip(pair.get("local_spoof"))
            _add_ip(pair.get("remote_spoof"))
            _add_ip(ir.get("local_spoof"))
            _add_ip(ir.get("remote_spoof"))
            _add_ip(kh.get("local_spoof"))
            _add_ip(kh.get("remote_spoof"))
    except Exception:
        pass

    if os.name != "nt":
        excl_bpftun_file = ""
        if excl.startswith("bpf_tun:") and excl.split(":", 1)[1].isdigit():
            excl_bpftun_file = f"bpftun-{excl.split(':', 1)[1]}.conf"
        for pattern in (
            "/etc/bpftun/bpftun-*.conf",
            "/etc/tcptun/tcptun-*.conf",
            "/etc/udptun/udptun-*.conf",
            "/etc/backhaul/bh-*.env",
            "/etc/nonetun/nonetun-*.env",
            "/usr/local/bin/ipip*-up.sh",
            "/usr/local/bin/gre*-up.sh",
            "/usr/local/bin/esp*-up.sh",
        ):
            for path in glob.glob(pattern):
                if excl_bpftun_file and os.path.basename(path) == excl_bpftun_file:
                    continue
                try:
                    with open(path, "r", encoding="utf-8", errors="ignore") as f:
                        for m in _HALF_SPOOF_OCTET_REGEX.finditer(f.read(65536)):
                            oct_val = int(m.group(1))
                            if 1 <= oct_val <= 254:
                                used.add(oct_val)
                except Exception:
                    pass

    for cand in [pref] + list(range(1, 255)):
        if cand not in used:
            return f"194.225.152.{cand}"
    return f"194.225.152.{pref}"


def _validate_host_port(val: str) -> bool:
    host, sep, port_str = str(val or "").strip().rpartition(":")
    if not sep or not host or not port_str.isdigit():
        return False
    port_num = int(port_str)
    if not (1 <= port_num <= 65535):
        return False
    if host.startswith("[") and host.endswith("]"):
        try:
            ipaddress.IPv6Address(host[1:-1])
            return True
        except ValueError:
            return False
    return bool(_HOST_DOMAIN_REGEX.fullmatch(host)) or _is_valid_ipv4(host)

_TUNNELS_LOCK = threading.RLock()
_STAGE_FETCH_LOCK = threading.Lock()
_JOBS_LOCK = threading.Lock()
_JOBS: Dict[str, Dict[str, Any]] = {}
_MAX_JOBS = 30
_ECMP_PROBE_ROUNDS = 25


def get_tunnels_file_path(path_override: Optional[str] = None) -> str:
    """Returns path to managed tunnels.json metadata store."""
    return path_override or os.path.join(_get_storage_dir(), "tunnels.json")


def load_managed_tunnels(path_override: Optional[str] = None) -> List[Dict[str, Any]]:
    """Loads panel-managed tunnel pair metadata from disk."""
    path = get_tunnels_file_path(path_override)
    with _TUNNELS_LOCK:
        if not os.path.isfile(path):
            return []
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("tunnels"), list):
                return [t for t in data["tunnels"] if isinstance(t, dict)]
        except Exception:
            pass
    return []


def save_managed_tunnels(
    tunnels: List[Dict[str, Any]],
    path_override: Optional[str] = None,
    *,
    affected_node_ids: Optional[Iterable[str]] = None,
) -> bool:
    """Atomically persists managed tunnel pair metadata."""
    path = get_tunnels_file_path(path_override)
    with _TUNNELS_LOCK:
        ok = _atomic_write_json(path, {"schema_version": 1, "tunnels": tunnels})
    if ok and path_override is None:
        invalidate_tunnel_discovery_cache(node_ids=affected_node_ids)
    return ok


def get_fast_tunnels_count(path_override: Optional[str] = None) -> int:
    """Returns fast tunnel count from discovery cache or managed store without SSH."""
    return _get_cached_tunnel_count_impl(lambda: load_managed_tunnels(path_override))


def discover_all_tunnels(
    *,
    nodes_path_override: Optional[str] = None,
    tunnels_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
    force_refresh: bool = False,
    refresh_node_ids: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Discovers and pairs tunnels across Primary and all remote nodes."""
    return _discover_all_tunnels_impl(
        lambda: load_managed_tunnels(tunnels_path_override),
        nodes_path_override=nodes_path_override,
        ssh_dir_override=ssh_dir_override,
        runner=runner,
        force_refresh=force_refresh,
        refresh_node_ids=refresh_node_ids,
    )


def discover_tunnels_fast(
    *,
    nodes_path_override: Optional[str] = None,
    tunnels_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Dict[str, Any]:
    """Returns instant cached/bootstrap tunnel state while live discovery runs in background."""
    return _discover_tunnels_fast_impl(
        lambda: load_managed_tunnels(tunnels_path_override),
        nodes_path_override=nodes_path_override,
        ssh_dir_override=ssh_dir_override,
        runner=runner,
    )


def _invalidate_local_network_cache() -> None:
    try:
        from core.system_info import invalidate_network_cache
        invalidate_network_cache()
    except Exception:
        try:
            from system_info import invalidate_network_cache
            invalidate_network_cache()
        except Exception:
            pass


def _is_valid_ipv4(val: str) -> bool:
    try:
        ipaddress.IPv4Address(str(val or "").strip())
        return True
    except ValueError:
        return False


def _is_valid_https_binary_url(val: str) -> bool:
    """Validate an HTTPS Linux binary download URL (rejects non-HTTPS, missing host, and .exe paths)."""
    s = str(val or "").strip()
    if not s or any(ch.isspace() for ch in s):
        return False
    parsed = urllib.parse.urlparse(s)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False
    if parsed.path.lower().endswith(".exe"):
        return False
    return True


def _is_valid_ipv6(val: str) -> bool:
    """Validate a public unicast IPv6 address (rejects unspecified, loopback, link-local, multicast, and IPv4-mapped)."""
    s = str(val or "").strip()
    if not s or "/" in s or "%" in s:
        return False
    try:
        addr = ipaddress.IPv6Address(s)
    except ValueError:
        return False
    if addr.is_unspecified or addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.ipv4_mapped is not None:
        return False
    return True


def _is_valid_subnet_prefix(val: str) -> bool:
    m = _SUBNET_PREFIX_REGEX.fullmatch(str(val or "").strip())
    return bool(m) and all(0 <= int(g) <= 255 for g in m.groups())


_TUNNEL_PROTOCOL_FILES: Dict[str, Tuple[str, ...]] = {
    "esp_direct": ("esp-tunnel.sh",),
    "gre_fou": ("fou.sh",),
    "ipip_fou": ("ipip-fou.sh",),
    "tcp_tun": ("tcptun.sh", "tcptun.c"),
    "udp_rotate": ("udptun.sh", "udptun.c"),
    "bpf_tun": ("bpftun.sh", "bpftun_common.h", "bpftun_kern.c", "bpftun_ctl.c"),
    "backhaul": ("backhaul.sh",),
    "none_tun": ("nonetun.sh",),
    "dagger_dcpi": ("dagger-dcpi.sh",),
    "xhttp_split": ("xhttp-split.sh",),
}
_RAW_TUNNELS_BASE_URL = "https://raw.githubusercontent.com/PouryaDe/XForwarder/main/tunnels"


def _resolve_local_tunnel_dir(protocol: str) -> str:
    meta = TUNNEL_PROTOCOLS[protocol]
    for root in (BASE_DIR, "/opt/xforwarder", "/opt/forward-manager"):
        cand = os.path.join(root, "tunnels", meta["dir"])
        if os.path.isfile(os.path.join(cand, meta["script"])):
            return cand
    return os.path.join(BASE_DIR, "tunnels", meta["dir"])


def _read_ok_utf8(resp: Any, max_bytes: int = 2_097_152) -> str:
    if resp.status != 200:
        raise OSError(f"HTTP {resp.status}")
    return resp.read(max_bytes).decode("utf-8", errors="replace")


def _fetch_raw_url_text(url: str, proxy_url: str = "", timeout: float = 8.0) -> str:
    """Fetches UTF-8 text from an HTTP/HTTPS URL directly or through an HTTP/SOCKS5 proxy."""
    import urllib.parse
    import urllib.request

    headers = {"User-Agent": "XForwarder-TunnelSync/1.0"}
    if proxy_url:
        try:
            from core.ssh_socks5_bridge import parse_socks5_proxy_url
        except ImportError:
            from ssh_socks5_bridge import parse_socks5_proxy_url

        ok_s, _, socks_info = parse_socks5_proxy_url(proxy_url)
        if ok_s and socks_info:
            try:
                from core.service_manager import _HttpsViaSocks5Connection
            except ImportError:
                from service_manager import _HttpsViaSocks5Connection
            parsed_u = urllib.parse.urlparse(url)
            conn = _HttpsViaSocks5Connection(
                parsed_u.hostname,
                proxy_host=socks_info["host"],
                proxy_port=int(socks_info["port"]),
                proxy_user=socks_info.get("username"),
                proxy_pass=socks_info.get("password"),
                port=parsed_u.port or 443,
                timeout=timeout,
            )
            try:
                path = parsed_u.path + (f"?{parsed_u.query}" if parsed_u.query else "")
                conn.request("GET", path, headers=headers)
                return _read_ok_utf8(conn.getresponse())
            finally:
                conn.close()

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
        with opener.open(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:
            return _read_ok_utf8(resp)

    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:
        return _read_ok_utf8(resp)


def _ensure_local_tunnel_dir(
    protocol: str,
    *,
    node_ids: Tuple[str, ...] = (),
    nodes_path_override: Optional[str] = None,
    fetcher: Optional[Callable[[str, str], str]] = None,
) -> Tuple[bool, str]:
    """
    Returns an existing local tunnel script directory, or self-heals missing `/opt/xforwarder/tunnels/<dir>`
    by downloading the protocol's files from GitHub (direct, system proxies, or node SOCKS5 fallbacks).
    """
    cand = _resolve_local_tunnel_dir(protocol)
    meta = TUNNEL_PROTOCOLS[protocol]
    req_files = _TUNNEL_PROTOCOL_FILES.get(protocol, (meta["script"],))
    if all(os.path.isfile(os.path.join(cand, fn)) for fn in req_files):
        return True, cand

    # Build deduplicated transport attempts: (url_prefix, proxy_url)
    proxies: List[str] = [""]
    mirror_prefix = ""
    try:
        try:
            from core.service_manager import discover_update_transports
        except ImportError:
            from service_manager import discover_update_transports
        disc = discover_update_transports()
        u_cfg = disc.get("config") or {}
        if u_cfg.get("proxy_url"):
            proxies.append(str(u_cfg["proxy_url"]))
        if u_cfg.get("mirror_url"):
            mirror_prefix = str(u_cfg["mirror_url"]).rstrip("/")
        for lp in disc.get("local_proxies") or []:
            if isinstance(lp, dict) and lp.get("url"):
                proxies.append(str(lp["url"]))
    except Exception:
        pass

    if node_ids:
        try:
            nodes_by_id = {n.get("id"): n for n in load_nodes_store(nodes_path_override)}
            for nid in node_ids:
                p = _resolve_node_proxy(nodes_by_id.get(nid, {}))
                if p:
                    proxies.append(p)
        except Exception:
            pass

    seen_p = set()
    uniq_proxies = [p for p in proxies if not (p in seen_p or seen_p.add(p))]
    attempts: List[Tuple[str, str]] = [("", p) for p in uniq_proxies]
    if mirror_prefix:
        attempts.append((f"{mirror_prefix}/", ""))

    fetch_fn = fetcher or _fetch_raw_url_text
    last_err = "unknown error"

    with _STAGE_FETCH_LOCK:
        for fname in req_files:
            dest = os.path.join(cand, fname)
            if os.path.isfile(dest):
                continue
            raw_url = f"{_RAW_TUNNELS_BASE_URL}/{meta['dir']}/{fname}"
            fetched_txt: Optional[str] = None
            for prefix, p_url in attempts:
                full_url = f"{prefix}{raw_url}"
                try:
                    txt = fetch_fn(full_url, p_url)
                    if not txt or (fname.endswith(".sh") and not txt.lstrip().startswith("#!")):
                        raise ValueError("Downloaded file is not a valid tunnel script")
                    fetched_txt = txt.replace("\r\n", "\n")
                    break
                except Exception as ex:
                    last_err = str(ex)
            if fetched_txt is None:
                return False, f"Source directory not found: {cand} (auto-fetch failed: {last_err}; run 'xforwarder update' to restore /opt/xforwarder/tunnels)"

            os.makedirs(cand, exist_ok=True)
            tmp = f"{dest}.tmp.{os.getpid()}.{threading.get_ident()}"
            try:
                with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(fetched_txt)
                if os.name == "posix":
                    os.chmod(tmp, 0o755 if fname.endswith(".sh") else 0o644)
                os.replace(tmp, dest)
            except Exception as ex:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except Exception:
                    pass
                return False, f"Failed to write restored tunnel script '{dest}': {ex}"

    return True, cand


def _resolve_node_script_path(node_id: str, protocol: str) -> str:
    meta = TUNNEL_PROTOCOLS[protocol]
    if node_id == PRIMARY_NODE_ID:
        return os.path.join(_resolve_local_tunnel_dir(protocol), meta["script"]).replace("\\", "/")
    return f"/opt/xforwarder-tunnels/{meta['dir']}/{meta['script']}"


def validate_create_tunnel_payload(raw: Any) -> Tuple[bool, str, Dict[str, Any]]:
    """Validates and normalizes a tunnel creation request payload."""
    if not isinstance(raw, dict):
        return False, "Request body must be a JSON object", {}
    proto = str(raw.get("protocol", "") or "").strip()
    if proto not in TUNNEL_PROTOCOLS:
        return False, f"Unsupported protocol '{proto}'", {}
    meta = TUNNEL_PROTOCOLS[proto]

    iran_node_id = str(raw.get("iran_node_id", "") or "").strip()
    kharej_node_id = str(raw.get("kharej_node_id", "") or "").strip()
    if not iran_node_id or not kharej_node_id:
        return False, "Both iran_node_id and kharej_node_id are required", {}
    if iran_node_id == kharej_node_id:
        return False, "Iran and Kharej nodes cannot be the same server", {}

    if isinstance(raw.get("tunnel_id"), bool):
        return False, "tunnel_id must be an integer between 1 and 254", {}
    try:
        tid = int(raw.get("tunnel_id", 1))
    except (TypeError, ValueError):
        return False, "tunnel_id must be an integer between 1 and 254", {}
    if not (1 <= tid <= 254):
        return False, "tunnel_id must be between 1 and 254", {}

    iran_ip = str(raw.get("iran_public_ip", "") or "").strip()
    kharej_ip = str(raw.get("kharej_public_ip", "") or "").strip()
    if not _is_valid_ipv4(iran_ip) or not _is_valid_ipv4(kharej_ip):
        return False, "Valid IPv4 addresses are required for both Iran and Kharej public IPs", {}
    if iran_ip == kharej_ip:
        return False, "Iran and Kharej public IPs cannot be identical", {}

    subnet = str(raw.get("subnet_prefix", f"{meta['subnet_base']}.{tid}") or "").strip()
    if not _is_valid_subnet_prefix(subnet):
        return False, "subnet_prefix must be in X.X.X format (e.g. 10.81.1)", {}

    try:
        mtu = int(raw.get("mtu", meta["default_mtu"]))
    except (TypeError, ValueError):
        return False, "mtu must be a valid integer", {}
    if not (meta["min_mtu"] <= mtu <= meta["max_mtu"]):
        return False, f"mtu for {meta['name']} must be between {meta['min_mtu']} and {meta['max_mtu']}", {}

    clean: Dict[str, Any] = {
        "label": str(raw.get("label", "") or "").strip()[:64],
        "protocol": proto,
        "iran_node_id": iran_node_id,
        "kharej_node_id": kharej_node_id,
        "tunnel_id": tid,
        "iran_public_ip": iran_ip,
        "kharej_public_ip": kharej_ip,
        "subnet_prefix": subnet,
        "mtu": mtu,
        "iran_wan_iface": str(raw.get("iran_wan_iface", "") or "").strip(),
        "kharej_wan_iface": str(raw.get("kharej_wan_iface", "") or "").strip(),
    }
    for k in ("iran_wan_iface", "kharej_wan_iface"):
        if clean[k] and not _IFACE_REGEX.fullmatch(clean[k]):
            return False, f"Invalid interface name '{clean[k]}'", {}

    if proto in ("gre_fou", "ipip_fou"):
        carrier = str(raw.get("carrier", "fou") or "fou").strip().lower()
        if carrier not in ("fou", "direct", "6to4", "4in6"):
            return False, "carrier must be one of: fou, direct, 6to4, 4in6", {}
        clean["carrier"] = carrier
        if carrier != "fou":
            clean["port"] = 0
        if carrier == "4in6":
            ir_v6 = str(raw.get("iran_public_ipv6", "") or "").strip()
            kh_v6 = str(raw.get("kharej_public_ipv6", "") or "").strip()
            if not _is_valid_ipv6(ir_v6) or not _is_valid_ipv6(kh_v6):
                return False, "Valid public IPv6 addresses are required for both Iran and Kharej in 4in6 carrier mode", {}
            if ipaddress.IPv6Address(ir_v6) == ipaddress.IPv6Address(kh_v6):
                return False, "Iran and Kharej public IPv6 addresses cannot be identical", {}
            clean["iran_public_ipv6"] = ir_v6
            clean["kharej_public_ipv6"] = kh_v6
            clean["local_spoof"], clean["remote_spoof"] = "", ""

    if meta["uses_port"] and proto != "bpf_tun" and not (proto in ("gre_fou", "ipip_fou") and clean.get("carrier") != "fou"):
        raw_port_val = raw.get("port", meta["default_port"])
        if isinstance(raw_port_val, bool):
            return False, "port must be an integer between 1 and 65535", {}
        try:
            port = int(meta["default_port"] if raw_port_val in (None, "", 0, "0") else raw_port_val)
        except (TypeError, ValueError):
            return False, "port must be an integer between 1 and 65535", {}
        if not (1 <= port <= 65535):
            return False, "port must be between 1 and 65535", {}
        clean["port"] = port

    if proto == "gre_fou":
        try:
            gkey = int(raw.get("gre_key", tid))
        except (TypeError, ValueError):
            return False, "gre_key must be a positive integer", {}
        if not (1 <= gkey <= 4294967295):
            return False, "gre_key must be between 1 and 4294967295", {}
        clean["gre_key"] = gkey

    exclude_rec_id = str(raw.get("_exclude_record_id") or raw.get("id") or raw.get("record_id") or "").strip()

    if proto in ("gre_fou", "ipip_fou", "tcp_tun", "udp_rotate", "backhaul", "dagger_dcpi") and clean.get("carrier") != "4in6":
        ls = str(raw.get("local_spoof", "") or "").strip()
        rs = str(raw.get("remote_spoof", "") or "").strip()
        half_spoof = bool(raw.get("half_spoof", False))
        if half_spoof:
            ls = ls or clean["iran_public_ip"]
            rs = rs or allocate_free_half_spoof_ip(tid, exclude_record_id=exclude_rec_id)
        elif ls and not rs:
            rs = clean["kharej_public_ip"]
        elif rs and not ls:
            ls = clean["iran_public_ip"]
        if ls and not _is_valid_ipv4(ls):
            return False, "Invalid local_spoof IPv4", {}
        if rs and not _is_valid_ipv4(rs):
            return False, "Invalid remote_spoof IPv4", {}
        clean["local_spoof"], clean["remote_spoof"] = ls, rs

    if proto == "esp_direct":
        mode = str(raw.get("mode", "xforwarder") or "xforwarder").strip().lower()
        if mode not in ("xforwarder", "standalone"):
            return False, "ESP-Direct mode must be 'xforwarder' or 'standalone'", {}
        raw_encap = raw.get("encap")
        if isinstance(raw_encap, bool):
            return False, "ESP-Direct encap must be 'yes' or 'no'", {}
        encap = "no" if raw_encap is None or raw_encap == "" else str(raw_encap).strip().lower()
        if encap not in ("yes", "no"):
            return False, "ESP-Direct encap must be 'yes' or 'no'", {}
        psk = str(raw.get("psk", "") or "").strip() or secrets.token_hex(32)
        if not _HEX_64_REGEX.fullmatch(psk):
            return False, "ESP-Direct PSK must be exactly 64 hex characters", {}
        try:
            ike_port = int(raw.get("port") or 4501)
        except (TypeError, ValueError):
            return False, "ESP-Direct IKE port must be an integer between 1 and 65535", {}
        if not (1 <= ike_port <= 65535):
            return False, "ESP-Direct IKE port must be between 1 and 65535", {}
        clean["mode"], clean["encap"], clean["psk"], clean["port"] = mode, encap, psk, ike_port
        for pk in ("local_port", "remote_port"):
            raw_pv = raw.get(pk)
            if raw_pv is not None and raw_pv != "":
                if isinstance(raw_pv, bool):
                    return False, f"ESP-Direct {pk} must be an integer between 1 and 65535", {}
                try:
                    pv = int(raw_pv)
                except (TypeError, ValueError):
                    return False, f"ESP-Direct {pk} must be an integer between 1 and 65535", {}
                if not (1 <= pv <= 65535):
                    return False, f"ESP-Direct {pk} must be between 1 and 65535", {}
                clean[pk] = pv
        if "auto_probe_ports" in raw:
            clean["auto_probe_ports"] = bool(raw.get("auto_probe_ports"))

    if proto in ("esp_direct", "tcp_tun", "udp_rotate", "backhaul"):
        raw_dir = str(raw.get("direction", "direct") or "direct").strip().lower()
        if raw_dir not in ("direct", "reverse"):
            return False, "direction must be 'direct' or 'reverse'", {}
        clean["direction"] = raw_dir

    if proto == "tcp_tun":
        raw_tcp_ints = (
            raw.get("streams", 8),
            raw.get("race", 1),
            raw.get("race_small", 2),
            raw.get("stream_ttl", 0) or 0,
            raw.get("port_span", 1) or 1,
        )
        if any(isinstance(v, bool) for v in raw_tcp_ints):
            return False, "streams, race, race_small, stream_ttl, and port_span must be integers", {}
        try:
            streams, race, race_small, stream_ttl, port_span = (int(v) for v in raw_tcp_ints)
        except (TypeError, ValueError):
            return False, "streams, race, race_small, stream_ttl, and port_span must be integers", {}
        if not (1 <= streams <= 16) or not (1 <= race <= 4) or not (1 <= race_small <= 6) or not (0 <= stream_ttl <= 3600) or not (1 <= port_span <= 32):
            return False, "Invalid TCP-TUN stream/race/ttl/port_span counts", {}
        if clean["port"] + port_span - 1 > 65535:
            return False, "TCP-TUN port + port_span - 1 exceeds 65535", {}
        raw_obfs = str(raw.get("obfs", "none") or "none").strip().lower()
        if raw_obfs not in ("none", "xor"):
            return False, "TCP-TUN obfs must be 'none' or 'xor'", {}
        raw_ecmp = raw.get("ecmp_guard", 1)
        if isinstance(raw_ecmp, bool):
            ecmp_guard = 1 if raw_ecmp else 0
        else:
            try:
                ecmp_guard = 1 if int(raw_ecmp) != 0 else 0
            except (TypeError, ValueError):
                return False, "TCP-TUN ecmp_guard must be 0 or 1", {}
        psk = str(raw.get("psk", "") or "").strip() or f"xfwd-{secrets.token_hex(8)}"
        if not _PSK_SAFE_REGEX.fullmatch(psk):
            return False, "TCP-TUN PSK must be 4-64 alphanumeric, '-' or '_' characters", {}
        clean["streams"], clean["race"], clean["race_small"], clean["stream_ttl"], clean["port_span"], clean["psk"] = (
            streams, race, race_small, stream_ttl, port_span, psk
        )
        clean["obfs"], clean["ecmp_guard"] = raw_obfs, ecmp_guard

    if proto == "udp_rotate":
        raw_udp_ints = (
            raw.get("rotate_bytes", 16384),
            raw.get("rotate_pkts", 20),
            raw.get("rotate_ms", 1500),
            raw.get("race_small", 2),
        )
        if any(isinstance(v, bool) for v in raw_udp_ints):
            return False, "rotate_bytes, rotate_pkts, rotate_ms, and race_small must be integers", {}
        try:
            rot_bytes, rot_pkts, rot_ms, race_small = (int(v) for v in raw_udp_ints)
        except (TypeError, ValueError):
            return False, "rotate_bytes, rotate_pkts, rotate_ms, and race_small must be integers", {}
        if not (1024 <= rot_bytes <= 1048576) or not (2 <= rot_pkts <= 1000) or not (100 <= rot_ms <= 60000) or race_small not in (1, 2):
            return False, "Invalid UDP-ROTATE rotation or race_small parameters", {}
        raw_obfs = str(raw.get("obfs", "xor") or "xor").strip().lower()
        if raw_obfs not in ("none", "xor"):
            return False, "UDP-ROTATE obfs must be 'none' or 'xor'", {}
        psk = str(raw.get("psk", "") or "").strip() or f"xfwd-{secrets.token_hex(8)}"
        if not _PSK_SAFE_REGEX.fullmatch(psk):
            return False, "UDP-ROTATE PSK must be 4-64 alphanumeric, '-' or '_' characters", {}
        clean["rotate_bytes"], clean["rotate_pkts"], clean["rotate_ms"] = rot_bytes, rot_pkts, rot_ms
        clean["race_small"], clean["obfs"], clean["psk"] = race_small, raw_obfs, psk

    if proto == "bpf_tun":
        ok_b, err_b = validate_bpftun_fields(
            raw,
            clean,
            tid,
            is_valid_ipv4=_is_valid_ipv4,
            psk_regex=_PSK_SAFE_REGEX,
            half_spoof_allocator=lambda pref: allocate_free_half_spoof_ip(pref, exclude_record_id=exclude_rec_id),
        )
        if not ok_b:
            return False, err_b or "Invalid BPF-TUN parameters", {}

    if proto == "backhaul":
        encap = str(raw.get("encapsulation", "ipx") or "ipx").strip().lower()
        if encap not in ("ipx", "tcp"):
            return False, "Backhaul encapsulation must be 'ipx' or 'tcp'", {}
        ipx_prof = str(raw.get("ipx_profile", "udp") or "udp").strip().lower()
        if ipx_prof not in ("udp", "tcp", "icmp", "ipip", "gre", "bip"):
            return False, "Backhaul ipx_profile must be udp, tcp, icmp, ipip, gre, or bip", {}
        if encap == "tcp" and (clean.get("local_spoof") or clean.get("remote_spoof")):
            if raw.get("half_spoof"):
                clean["local_spoof"], clean["remote_spoof"] = "", ""
            else:
                return False, "Raw IP spoofing requires Backhaul IPX encapsulation", {}
        psk = str(raw.get("psk", "") or "").strip() or f"xfwd-{secrets.token_hex(8)}"
        if not _PSK_SAFE_REGEX.fullmatch(psk):
            return False, "Backhaul PSK must be 4-64 alphanumeric, '-' or '_' characters", {}
        clean["encapsulation"], clean["ipx_profile"], clean["psk"] = encap, ipx_prof, psk

    if proto == "none_tun":
        ok_nt, err_nt = validate_nonetun_fields(
            raw,
            clean,
            tid,
            is_valid_ipv4=_is_valid_ipv4,
            psk_regex=_PSK_SAFE_REGEX,
            half_spoof_allocator=lambda pref: allocate_free_half_spoof_ip(pref, exclude_record_id=exclude_rec_id),
        )
        if not ok_nt:
            return False, err_nt or "Invalid NONE-TUN parameters", {}

    if proto == "dagger_dcpi":
        ipx_mode = str(raw.get("ipx_mode", "icmp") or "icmp").strip().lower()
        if ipx_mode not in ("icmp", "gre", "proto58", "ipip", "udp", "tcp", "bip"):
            return False, "DaggerCore DCPI ipx_mode must be icmp, gre, proto58, ipip, udp, tcp, or bip", {}
        dir_val = str(raw.get("direction", "direct") or "direct").strip().lower()
        if dir_val not in ("direct", "reverse"):
            return False, "DaggerCore DCPI direction must be 'direct' or 'reverse'", {}
        dcpi_on = True if raw.get("dcpi_mode") is None else bool(raw.get("dcpi_mode"))
        psk = str(raw.get("psk", "") or "").strip() or f"xfwd-{secrets.token_hex(12)}"
        if not (8 <= len(psk) <= 128) or any(ch in psk for ch in ('"', "\\", "\n", "\r", "'")):
            return False, "DaggerCore DCPI PSK must be 8-128 characters without quotes or backslashes", {}
        if ipx_mode in ("udp", "tcp", "bip"):
            raw_p = raw.get("port", 8443)
            if isinstance(raw_p, bool):
                return False, "DaggerCore DCPI port must be an integer between 1 and 65535", {}
            try:
                p_int = int(8443 if raw_p in (None, "", 0, "0") else raw_p)
            except (TypeError, ValueError):
                return False, "DaggerCore DCPI port must be an integer between 1 and 65535", {}
            if not (1 <= p_int <= 65535):
                return False, "DaggerCore DCPI port must be between 1 and 65535", {}
            clean["port"] = p_int
        else:
            clean["port"] = 0
        if ipx_mode == "proto58":
            ir_v6 = str(raw.get("iran_public_ipv6", "") or "").strip()
            kh_v6 = str(raw.get("kharej_public_ipv6", "") or "").strip()
            if not _is_valid_ipv6(ir_v6) or not _is_valid_ipv6(kh_v6):
                return False, "Valid public IPv6 addresses are required for both Iran and Kharej in proto58 mode", {}
            if ipaddress.IPv6Address(ir_v6) == ipaddress.IPv6Address(kh_v6):
                return False, "Iran and Kharej public IPv6 addresses cannot be identical", {}
            clean["iran_public_ipv6"] = ir_v6
            clean["kharej_public_ipv6"] = kh_v6
            clean["local_spoof"], clean["remote_spoof"] = "", ""
        clean["ipx_mode"] = ipx_mode
        clean["dcpi_mode"] = dcpi_on
        clean["direction"] = dir_val
        clean["psk"] = psk
        clean["mtu"] = max(256, min(1400, int(clean.get("mtu") or 1280)))
        bin_url = str(raw.get("binary_url", "") or "").strip()
        if bin_url:
            if not _is_valid_https_binary_url(bin_url):
                return False, "DaggerCore binary_url must be a valid HTTPS Linux URL (not .exe)", {}
            clean["binary_url"] = bin_url

    if proto == "xhttp_split":
        sec_mode = str(raw.get("security_mode", "tls") or "tls").strip().lower()
        if sec_mode not in ("tls", "reality"):
            return False, "XHTTP Split security_mode must be 'tls' or 'reality'", {}
        dir_val = str(raw.get("direction", "direct") or "direct").strip().lower()
        if dir_val not in ("direct", "reverse"):
            return False, "XHTTP Split direction must be 'direct' or 'reverse'", {}

        raw_pp = raw.get("public_port", 443)
        if isinstance(raw_pp, bool):
            return False, "XHTTP Split public_port must be an integer between 1 and 65535", {}
        try:
            pub_port = int(raw_pp if raw_pp not in (None, "") else 443)
        except (TypeError, ValueError):
            return False, "XHTTP Split public_port must be an integer between 1 and 65535", {}
        if not (1 <= pub_port <= 65535):
            return False, "XHTTP Split public_port must be between 1 and 65535", {}

        default_dp = 0 if sec_mode == "reality" else 8445
        raw_dp = raw.get("download_port", default_dp)
        if isinstance(raw_dp, bool):
            return False, "XHTTP Split download_port must be an integer between 1 and 65535", {}
        try:
            dl_port = int(raw_dp if raw_dp not in (None, "") else default_dp)
        except (TypeError, ValueError):
            return False, "XHTTP Split download_port must be an integer between 1 and 65535", {}
        min_dp = 0 if sec_mode == "reality" else 1
        if not (min_dp <= dl_port <= 65535):
            return False, f"XHTTP Split download_port must be between {min_dp} and 65535", {}

        for dk in ("upload_domain", "download_domain", "download_tls_name"):
            dv = str(raw.get(dk, "") or "").strip()
            if dv and not (_HOST_DOMAIN_REGEX.fullmatch(dv) or _is_valid_ipv4(dv)):
                return False, f"Invalid {dk} host/domain '{dv}'", {}
            clean[dk] = dv

        route_path = str(raw.get("route_path", "/xhttp") or "/xhttp").strip()
        if not _ROUTE_PATH_REGEX.fullmatch(route_path) or ".." in route_path:
            return False, "XHTTP Split route_path must start with '/' and use safe URL characters", {}

        inbound_target = str(raw.get("inbound_target", "127.0.0.1:19101") or "127.0.0.1:19101").strip()
        if not _validate_host_port(inbound_target):
            return False, "XHTTP Split inbound_target must be a valid host:port (e.g. 127.0.0.1:19101)", {}

        raw_ma = raw.get("max_age", 300)
        if isinstance(raw_ma, bool):
            return False, "XHTTP Split max_age must be an integer (0 or 30-86400)", {}
        try:
            max_age = int(raw_ma if raw_ma not in (None, "") else 300)
        except (TypeError, ValueError):
            return False, "XHTTP Split max_age must be an integer (0 or 30-86400)", {}
        if max_age != 0 and not (30 <= max_age <= 86400):
            return False, "XHTTP Split max_age must be 0 (disabled) or between 30 and 86400 seconds", {}

        raw_ms = raw.get("max_streams", 0)
        if isinstance(raw_ms, bool):
            return False, "XHTTP Split max_streams must be a non-negative integer", {}
        try:
            max_streams = int(raw_ms if raw_ms not in (None, "") else 0)
        except (TypeError, ValueError):
            return False, "XHTTP Split max_streams must be a non-negative integer", {}
        if not (0 <= max_streams <= 1000000):
            return False, "XHTTP Split max_streams must be between 0 and 1000000", {}

        raw_cidrs = raw.get("front_cidrs", "")
        if isinstance(raw_cidrs, list):
            cidr_tokens = [str(x).strip() for x in raw_cidrs if str(x).strip()]
        else:
            cidr_tokens = [x.strip() for x in str(raw_cidrs or "").split(",") if x.strip()]
        norm_cidrs: List[str] = []
        for tok in cidr_tokens:
            try:
                net_obj = ipaddress.ip_network(tok, strict=False)
                norm_cidrs.append(str(net_obj))
            except ValueError:
                return False, f"Invalid front_cidrs entry '{tok}'", {}

        cert_file = str(raw.get("cert_file", "") or "").strip()
        key_file = str(raw.get("key_file", "") or "").strip()
        if bool(cert_file) != bool(key_file):
            return False, "Both cert_file and key_file must be provided together", {}
        for fp_name, fp_val in (("cert_file", cert_file), ("key_file", key_file)):
            if fp_val and (not _ABS_FILE_PATH_REGEX.fullmatch(fp_val) or ".." in fp_val):
                return False, f"Invalid {fp_name} path '{fp_val}'", {}

        clean["public_port"] = pub_port
        clean["download_port"] = dl_port
        clean["route_path"] = route_path
        clean["inbound_target"] = inbound_target
        clean["max_age"] = max_age
        clean["prewarm"] = bool(raw.get("prewarm", True))
        clean["max_streams"] = max_streams
        clean["front_cidrs"] = ",".join(norm_cidrs)
        clean["cert_file"] = cert_file
        clean["key_file"] = key_file
        clean["security_mode"] = sec_mode
        clean["direction"] = dir_val

    return True, "", clean


def build_install_command(script_path: str, role: str, cfg: Dict[str, Any]) -> str:
    """Builds a shell-quoted non-interactive install command for one tunnel endpoint."""
    proto = cfg["protocol"]
    local_ip = cfg["iran_public_ip"] if role == "iran" else cfg["kharej_public_ip"]
    remote_ip = cfg["kharej_public_ip"] if role == "iran" else cfg["iran_public_ip"]
    wan = cfg.get("iran_wan_iface") if role == "iran" else cfg.get("kharej_wan_iface")

    args = [
        "bash", script_path, "--non-interactive", "--action", "install",
        "--id", str(cfg["tunnel_id"]), "--role", role,
        "--local-ip", local_ip, "--remote-ip", remote_ip,
        "--subnet", cfg["subnet_prefix"], "--mtu", str(cfg["mtu"]),
    ]
    if wan:
        args.extend(["--wan", wan])

    if proto in ("gre_fou", "ipip_fou"):
        carrier = str(cfg.get("carrier", "fou") or "fou").strip().lower()
        args.extend(["--carrier", carrier])
        if carrier == "fou":
            args.extend(["--port", str(cfg["port"])])
        elif carrier == "4in6":
            lv6 = cfg["iran_public_ipv6"] if role == "iran" else cfg["kharej_public_ipv6"]
            rv6 = cfg["kharej_public_ipv6"] if role == "iran" else cfg["iran_public_ipv6"]
            args.extend(["--local-v6", lv6, "--remote-v6", rv6])
        if proto == "gre_fou":
            args.extend(["--key", str(cfg["gre_key"])])
        if carrier != "4in6":
            ls, rs = cfg.get("local_spoof", ""), cfg.get("remote_spoof", "")
            if ls and rs:
                args.extend(["--local-spoof", ls if role == "iran" else rs, "--remote-spoof", rs if role == "iran" else ls])
    elif proto == "esp_direct":
        ike_port = int(cfg.get("port", 4501) or 4501)
        local_port = cfg.get("local_port")
        remote_port = cfg.get("remote_port")
        encap_mode = cfg.get("encap", "no")
        role_lp = local_port if role == "iran" else remote_port
        role_rp = remote_port if role == "iran" else local_port
        args.extend([
            "--mode", cfg.get("mode", "xforwarder"),
            "--encap", encap_mode,
            "--ike-port", str(ike_port),
            "--psk", cfg["psk"],
            "--direction", str(cfg.get("direction", "direct") or "direct"),
        ])
        if role_lp and role_rp:
            args.extend(["--local-port", str(role_lp), "--remote-port", str(role_rp)])
    elif proto == "tcp_tun":
        args.extend([
            "--port", str(cfg["port"]), "--streams", str(cfg["streams"]),
            "--race", str(cfg["race"]), "--race-small", str(cfg["race_small"]), "--psk", cfg["psk"],
            "--direction", str(cfg.get("direction", "direct") or "direct"),
        ])
        if int(cfg.get("port_span", 1) or 1) > 1:
            args.extend(["--port-span", str(int(cfg["port_span"]))])
        if int(cfg.get("stream_ttl", 0) or 0) > 0:
            args.extend(["--stream-ttl", str(int(cfg["stream_ttl"]))])
        if str(cfg.get("obfs", "none") or "none").lower() == "xor":
            args.extend(["--obfs", "xor"])
        if int(cfg.get("ecmp_guard", 1)) == 0:
            args.extend(["--ecmp-guard", "0"])
        ls, rs = cfg.get("local_spoof", ""), cfg.get("remote_spoof", "")
        if ls and rs and (ls != cfg["iran_public_ip"] or rs != cfg["kharej_public_ip"]):
            args.extend(["--local-spoof", ls if role == "iran" else rs, "--remote-spoof", rs if role == "iran" else ls])
    elif proto == "none_tun":
        args.extend(build_nonetun_install_args(role, cfg))
    elif proto == "dagger_dcpi":
        ipx_mode = str(cfg.get("ipx_mode", "icmp") or "icmp").strip().lower()
        if ipx_mode == "proto58" and cfg.get("iran_public_ipv6") and cfg.get("kharej_public_ipv6"):
            lv6 = cfg["iran_public_ipv6"] if role == "iran" else cfg["kharej_public_ipv6"]
            rv6 = cfg["kharej_public_ipv6"] if role == "iran" else cfg["iran_public_ipv6"]
            for idx_flag, flag_val in (("--local-ip", lv6), ("--remote-ip", rv6)):
                if idx_flag in args:
                    args[args.index(idx_flag) + 1] = flag_val
        args.extend([
            "--ipx-mode", ipx_mode,
            "--dcpi", "1" if cfg.get("dcpi_mode", True) else "0",
            "--direction", str(cfg.get("direction", "direct") or "direct"),
            "--psk", cfg["psk"],
        ])
        if ipx_mode in ("udp", "tcp", "bip"):
            args.extend(["--port", str(cfg.get("port", 8443))])
        if cfg.get("binary_url"):
            args.extend(["--binary-url", str(cfg["binary_url"])])
        ls, rs = cfg.get("local_spoof", ""), cfg.get("remote_spoof", "")
        if ipx_mode != "proto58" and ls and rs and (ls != cfg["iran_public_ip"] or rs != cfg["kharej_public_ip"]):
            args.extend(["--local-spoof", ls if role == "iran" else rs, "--remote-spoof", rs if role == "iran" else ls])
    elif proto == "udp_rotate":
        args.extend([
            "--port", str(cfg["port"]),
            "--rotate-bytes", str(cfg.get("rotate_bytes", 16384)),
            "--rotate-pkts", str(cfg.get("rotate_pkts", 20)),
            "--rotate-ms", str(cfg.get("rotate_ms", 1500)),
            "--race-small", str(cfg.get("race_small", 2)),
            "--obfs", str(cfg.get("obfs", "xor") or "xor"),
            "--psk", cfg["psk"],
            "--direction", str(cfg.get("direction", "direct") or "direct"),
        ])
        ls, rs = cfg.get("local_spoof", ""), cfg.get("remote_spoof", "")
        if ls and rs and (ls != cfg["iran_public_ip"] or rs != cfg["kharej_public_ip"]):
            args.extend(["--local-spoof", ls if role == "iran" else rs, "--remote-spoof", rs if role == "iran" else ls])
    elif proto == "bpf_tun":
        args.extend(build_bpftun_install_args(role, cfg))
    elif proto == "backhaul":
        args.extend([
            "--transport", "tun",
            "--encapsulation", str(cfg.get("encapsulation", "ipx") or "ipx"),
            "--ipx-profile", str(cfg.get("ipx_profile", "udp") or "udp"),
            "--port", str(cfg.get("port", 8443)),
            "--psk", cfg["psk"],
            "--direction", str(cfg.get("direction", "direct") or "direct"),
        ])
        ls, rs = cfg.get("local_spoof", ""), cfg.get("remote_spoof", "")
        if ls and rs and (ls != cfg["iran_public_ip"] or rs != cfg["kharej_public_ip"]):
            args.extend(["--local-spoof", ls if role == "iran" else rs, "--remote-spoof", rs if role == "iran" else ls])
    elif proto == "xhttp_split":
        sec_mode = str(cfg.get("security_mode", "tls") or "tls").strip().lower()
        if sec_mode not in ("tls", "reality"):
            sec_mode = "tls"
        dir_val = str(cfg.get("direction", "direct") or "direct").strip().lower()
        if dir_val not in ("direct", "reverse"):
            dir_val = "direct"
        args.extend([
            "--direction", dir_val,
            "--security-mode", sec_mode,
            "--port", str(cfg.get("port", 9443)),
            "--public-port", str(cfg.get("public_port", 443)),
            "--download-port", str(cfg.get("download_port", 8445)),
            "--route-path", str(cfg.get("route_path", "/xhttp")),
            "--inbound-target", str(cfg.get("inbound_target", "127.0.0.1:19101")),
            "--max-age", str(cfg.get("max_age", 300)),
            "--prewarm", "1" if cfg.get("prewarm", True) else "0",
            "--max-streams", str(cfg.get("max_streams", 0)),
        ])
        if cfg.get("upload_domain"):
            args.extend(["--upload-domain", str(cfg["upload_domain"])])
        if cfg.get("download_domain"):
            args.extend(["--download-domain", str(cfg["download_domain"])])
        if cfg.get("download_tls_name"):
            args.extend(["--download-tls-name", str(cfg["download_tls_name"])])
        if cfg.get("front_cidrs"):
            args.extend(["--front-cidrs", str(cfg["front_cidrs"])])
        dl_p = int(cfg.get("download_port", 8445) if cfg.get("download_port") is not None else 8445)
        if sec_mode != "reality" and cfg.get("cert_file") and cfg.get("key_file") and (role == "iran" or dl_p > 0):
            args.extend(["--cert-file", str(cfg["cert_file"]), "--key-file", str(cfg["key_file"])])
    return " ".join(shlex.quote(a) for a in args)


def build_lifecycle_command(
    script_path: str,
    action: str,
    tunnel_id: int,
    *,
    encap: Optional[str] = None,
    ike_port: Optional[int] = None,
    local_port: Optional[int] = None,
    remote_port: Optional[int] = None,
) -> str:
    """Builds a shell-quoted non-interactive lifecycle command."""
    args = ["bash", script_path, "--non-interactive", "--action", action, "--id", str(tunnel_id)]
    if encap in ("yes", "no"):
        args.extend(["--encap", encap])
    for flag, val in (("--ike-port", ike_port), ("--local-port", local_port), ("--remote-port", remote_port)):
        if val is not None and not isinstance(val, bool):
            try:
                port_num = int(val)
                if 1 <= port_num <= 65535:
                    args.extend([flag, str(port_num)])
            except (TypeError, ValueError):
                pass
    return " ".join(shlex.quote(a) for a in args)


def _parse_xfwd_diag(stdout: str) -> Optional[Dict[str, Any]]:
    """Extracts structured `XFWD_DIAG:` metrics emitted by `esp-tunnel.sh` optimize/diagnose."""
    parsed: Optional[Dict[str, Any]] = None
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("XFWD_DIAG:"):
            continue
        kv: Dict[str, str] = {}
        for tok in line[len("XFWD_DIAG:"):].split():
            if "=" in tok:
                k, v = tok.split("=", 1)
                kv[k.strip()] = v.strip()
        try:
            parsed = {
                "encap": kv.get("encap", ""),
                "ike_port": int(kv["ike_port"]) if kv.get("ike_port", "").isdigit() else None,
                "charon_port": int(kv["charon_port"]) if kv.get("charon_port", "").isdigit() else None,
                "sa_installed": int(kv["sa_installed"]) if kv.get("sa_installed", "").isdigit() else None,
                "port_conflict": kv.get("port_conflict") == "1",
                "tun_loss": int(kv["tun_loss"]) if kv.get("tun_loss", "").isdigit() else None,
                "wan_loss": int(kv["wan_loss"]) if kv.get("wan_loss", "").isdigit() else None,
                "suggest_encap": kv.get("suggest_encap", ""),
            }
        except (ValueError, KeyError):
            continue
    return parsed


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _format_node_command_error(res: Any, default_msg: str) -> str:
    """Extracts a clean human-readable error from a node command result, surfacing `[ERR]` stdout lines."""
    if not isinstance(res, dict):
        return default_msg
    raw_err = _ANSI_ESCAPE_RE.sub("", str(res.get("error") or res.get("stderr") or "")).strip()
    raw_out = _ANSI_ESCAPE_RE.sub("", str(res.get("stdout") or "")).strip()
    err_lines = [ln.strip() for ln in raw_out.splitlines() if "[ERR]" in ln]
    if err_lines:
        last_err = err_lines[-1]
        if not raw_err or raw_err.startswith("Exit ") or raw_err.startswith("SSH command failed with exit code"):
            return last_err[:500]
        if last_err not in raw_err:
            return f"{last_err} ({raw_err})"[:500]
    return (raw_err or raw_out or default_msg)[:500]


def _update_job(job_id: str, **updates: Any) -> None:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return
        for k, v in updates.items():
            if k == "log" and isinstance(v, str):
                job["logs"].append({"ts": round(time.time(), 2), "msg": v})
            else:
                job[k] = v


def get_tunnel_job(job_id: str) -> Optional[Dict[str, Any]]:
    """Returns a snapshot copy of an asynchronous tunnel deployment job."""
    with _JOBS_LOCK:
        j = _JOBS.get(job_id)
        return json.loads(json.dumps(j)) if j else None


def _provision_xhttp_mtls_certs(
    iran_id: str,
    kharej_id: str,
    tid: int,
    kharej_ip: str,
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
) -> Tuple[bool, str]:
    """Generates an internal ECDSA P-256 mTLS bundle on Kharej and installs role certs on both nodes."""
    san_ext = "DNS:xhttp-exit.internal,DNS:xhttp-upload.internal"
    if _is_valid_ipv4(kharej_ip):
        san_ext += f",IP:{kharej_ip}"
    gen_script = (
        "python3 - <<'PY'\n"
        "import json, os, shutil, subprocess, tempfile\n"
        f"san = {('subjectAltName=' + san_ext)!r}\n"
        "d = tempfile.mkdtemp()\n"
        "try:\n"
        "    def run(*args):\n"
        "        subprocess.run(list(args), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)\n"
        "    run('openssl', 'ecparam', '-name', 'prime256v1', '-genkey', '-noout', '-out', f'{d}/ca.key')\n"
        "    run('openssl', 'req', '-new', '-x509', '-days', '1825', '-key', f'{d}/ca.key', '-subj', '/CN=XForwarder XHTTP Internal CA', '-out', f'{d}/ca.pem')\n"
        "    for role_cn, ext_line, ku in [\n"
        "        ('exit', f'{san}\\nextendedKeyUsage=serverAuth,clientAuth', 'server'),\n"
        "        ('upload', f'{san}\\nextendedKeyUsage=clientAuth,serverAuth', 'client'),\n"
        "    ]:\n"
        "        with open(f'{d}/{role_cn}.ext', 'w') as ef:\n"
        "            ef.write(ext_line + '\\n')\n"
        "        cn = 'xhttp-exit.internal' if ku == 'server' else 'xhttp-upload.internal'\n"
        "        run('openssl', 'ecparam', '-name', 'prime256v1', '-genkey', '-noout', '-out', f'{d}/{role_cn}.key')\n"
        "        run('openssl', 'req', '-new', '-key', f'{d}/{role_cn}.key', '-subj', f'/CN={cn}', '-out', f'{d}/{role_cn}.csr')\n"
        "        run('openssl', 'x509', '-req', '-days', '1825', '-in', f'{d}/{role_cn}.csr', '-CA', f'{d}/ca.pem', '-CAkey', f'{d}/ca.key', '-CAcreateserial', '-extfile', f'{d}/{role_cn}.ext', '-out', f'{d}/{role_cn}.pem')\n"
        "    out = {\n"
        "        'ca': open(f'{d}/ca.pem').read(),\n"
        "        'exit_cert': open(f'{d}/exit.pem').read(),\n"
        "        'exit_key': open(f'{d}/exit.key').read(),\n"
        "        'upload_cert': open(f'{d}/upload.pem').read(),\n"
        "        'upload_key': open(f'{d}/upload.key').read(),\n"
        "    }\n"
        "    print(json.dumps(out))\n"
        "finally:\n"
        "    shutil.rmtree(d, ignore_errors=True)\n"
        "PY\n"
    )
    gen_res = run_node_command(
        kharej_id, gen_script, timeout=30.0,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override,
    )
    if not gen_res.get("ok") or not gen_res.get("stdout"):
        return False, _format_node_command_error(gen_res, "openssl mTLS bundle generation failed on Kharej")
    bundle = None
    for ln in reversed(str(gen_res["stdout"]).splitlines()):
        ln = ln.strip()
        if ln.startswith("{") and ln.endswith("}"):
            try:
                bundle = json.loads(ln)
                break
            except Exception:
                pass
    if not isinstance(bundle, dict) or not bundle.get("ca"):
        return False, "Invalid mTLS certificate bundle returned from Kharej"

    cert_dir = f"/etc/xhttp-split/certs/xhttp-{tid}"
    for nid, c_key, k_key in (
        (kharej_id, "exit_cert", "exit_key"),
        (iran_id, "upload_cert", "upload_key"),
    ):
        install_cmd = (
            f"mkdir -p {shlex.quote(cert_dir)} && chmod 700 {shlex.quote(cert_dir)} && "
            f"cat > {shlex.quote(cert_dir + '/link-ca.pem')} <<'EOF_CA'\n{bundle['ca'].strip()}\nEOF_CA\n"
            f"cat > {shlex.quote(cert_dir + '/link-cert.pem')} <<'EOF_CERT'\n{bundle[c_key].strip()}\nEOF_CERT\n"
            f"cat > {shlex.quote(cert_dir + '/link-key.pem')} <<'EOF_KEY'\n{bundle[k_key].strip()}\nEOF_KEY\n"
            f"chmod 644 {shlex.quote(cert_dir + '/link-ca.pem')} {shlex.quote(cert_dir + '/link-cert.pem')} && "
            f"chmod 600 {shlex.quote(cert_dir + '/link-key.pem')}"
        )
        wr_res = run_node_command(
            nid, install_cmd, timeout=20.0,
            nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override,
        )
        if not wr_res.get("ok"):
            return False, f"Failed writing mTLS certs on {nid}: {_format_node_command_error(wr_res, 'write failed')}"
    return True, ""


def check_xhttp_local_port_conflicts(
    cfg: Dict[str, Any],
    *,
    exclude_tunnel_id: Optional[int] = None,
    config_loader: Optional[Callable[[], Dict[str, Any]]] = None,
    env_dir: str = "/etc/xhttp-split",
    tunnels_path_override: Optional[str] = None,
) -> Optional[str]:
    """Checks whether local XHTTP-SPLIT bound ports collide with port rules, web port, SSH, or sibling XHTTP relays."""
    if cfg.get("protocol") != "xhttp_split":
        return None
    from core.config_manager import load_config as _cm_load_config, rules_ports_overlap as _cm_rules_overlap
    from core.system_info import get_local_xhttp_reserved_ports as _sys_xhttp_reserved

    local_ports: List[Tuple[str, int]] = []
    dir_val = str(cfg.get("direction") or "direct").strip().lower()
    if cfg.get("iran_node_id") == PRIMARY_NODE_ID:
        pp = int(cfg.get("public_port") or 443)
        local_ports.append(("Iran Public HTTPS Port", pp))
        if dir_val == "reverse":
            bp = int(cfg.get("port") or 9443)
            local_ports.append(("Backhaul mTLS Port", bp))
    if cfg.get("kharej_node_id") == PRIMARY_NODE_ID:
        if dir_val != "reverse":
            bp = int(cfg.get("port") or 9443)
            local_ports.append(("Backhaul mTLS Port", bp))
        dp = int(cfg.get("download_port") or 0)
        if dp > 0:
            local_ports.append(("Kharej Download HTTPS Port", dp))
    if not local_ports:
        return None

    if config_loader is not None:
        panel_cfg = config_loader() or {}
    elif tunnels_path_override is not None:
        # Isolated test storage without a config loader skips host config/config.json rules.
        panel_cfg = {"web": {"port": 8090}, "rules": []}
    else:
        panel_cfg = _cm_load_config() or {}
    web_port = int((panel_cfg.get("web") or {}).get("port", 8090) or 8090)
    rules = [r for r in (panel_cfg.get("rules") or []) if isinstance(r, dict)]
    reserved = _sys_xhttp_reserved(
        env_dir=env_dir,
        exclude_tunnel_id=exclude_tunnel_id,
        tunnels_path_override=tunnels_path_override,
    )

    for label, port in local_ports:
        if port == 22:
            return f"{label} ({port}) conflicts with SSH (port 22)."
        if port == web_port:
            return f"{label} ({port}) conflicts with the XForwarder Web Dashboard port ({web_port})."
        for r in rules:
            if _cm_rules_overlap({"port": port}, r):
                r_lbl = r.get("port_range") or r.get("port")
                return f"{label} ({port}) conflicts with existing Port Rule '{r.get('id', r_lbl)}' ({r_lbl}). Remove/exclude that rule first."
        if port in reserved:
            xm = reserved[port]
            return f"{label} ({port}) is already used by XHTTP-SPLIT relay #{xm.get('id', '?')} ({xm.get('port_role', 'port')})."
    return None


_GO_TUNNEL_BINARIES = {
    "backhaul": ("backhaul", ".backhaul.sha256"),
    "none_tun": ("nonetunnel", ".nonetunnel.sha256"),
    "dagger_dcpi": ("daggercore", ".daggercore.sha256"),
    "xhttp_split": ("xhttp-split", ".xhttp-split.sha256"),
}


def _sync_compiled_go_binary(
    proto: str,
    kharej_id: str,
    iran_id: str,
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    log_fn: Optional[Callable[[str, str], None]] = None,
) -> bool:
    """Best-effort reuse of static CGO=0 Go binary compiled on Kharej onto matching-arch Iran."""
    spec = _GO_TUNNEL_BINARIES.get(proto)
    if not spec or kharej_id == iran_id:
        return False
    bin_name, hash_name = spec
    try:
        probe_cmd = (
            f"uname -m; "
            f"cat /usr/local/bin/{shlex.quote(hash_name)} 2>/dev/null || echo ''; "
            f"test -x /usr/local/bin/{shlex.quote(bin_name)} && echo HAS_BIN=1 || echo HAS_BIN=0"
        )
        kh_chk = run_node_command(
            kharej_id, probe_cmd, timeout=15.0,
            nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override,
        )
        ir_chk = run_node_command(
            iran_id, probe_cmd, timeout=15.0,
            nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override,
        )
        if not kh_chk.get("ok") or not ir_chk.get("ok"):
            return False

        def _parse_probe(txt: str) -> Tuple[str, str, bool]:
            lines = [ln.strip() for ln in (txt or "").splitlines()]
            arch = lines[0] if len(lines) >= 1 else ""
            hval = lines[1] if len(lines) >= 2 else ""
            has_bin = any(ln == "HAS_BIN=1" for ln in lines[2:])
            return arch, hval, has_bin

        kh_arch, kh_hash, kh_has = _parse_probe(kh_chk.get("stdout", ""))
        ir_arch, ir_hash, ir_has = _parse_probe(ir_chk.get("stdout", ""))
        if not kh_has or not kh_arch or kh_arch != ir_arch:
            return False
        if not kh_hash or kh_hash == "none":
            return False
        if kh_arch not in ("x86_64", "amd64", "aarch64", "arm64"):
            return False
        if ir_has and ir_hash == kh_hash:
            return True

        if log_fn:
            log_fn("stage", f"Reusing precompiled {bin_name} ({kh_arch}) binary on Iran endpoint...")

        pull_cmd = (
            f"tar -czf - -C /usr/local/bin {shlex.quote(bin_name)} {shlex.quote(hash_name)} 2>/dev/null "
            f"| base64 | tr -d '\\n'"
        )
        pull_res = run_node_command(
            kharej_id, pull_cmd, timeout=60.0,
            nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override,
        )
        if not pull_res.get("ok"):
            return False
        raw_b64 = "".join((pull_res.get("stdout") or "").split())
        if not raw_b64:
            return False
        tgz_bytes = base64.b64decode(raw_b64, validate=True)

        with tempfile.TemporaryDirectory() as tmpdir:
            with tarfile.open(fileobj=io.BytesIO(tgz_bytes), mode="r:gz") as tf:
                allowed = {bin_name, hash_name}
                max_member_bytes = 64 * 1024 * 1024
                members = [
                    m for m in tf.getmembers()
                    if m.isfile() and 0 <= m.size <= max_member_bytes
                    and m.name.lstrip("./") in allowed and ".." not in m.name
                ]
                if not any(m.name.lstrip("./") == bin_name for m in members):
                    return False
                for m in members:
                    dst = os.path.join(tmpdir, m.name.lstrip("./"))
                    src_f = tf.extractfile(m)
                    if src_f is None:
                        continue
                    with src_f, open(dst, "wb") as out_f:
                        shutil.copyfileobj(src_f, out_f)
            bin_tmp = os.path.join(tmpdir, bin_name)
            if not os.path.isfile(bin_tmp) or os.path.getsize(bin_tmp) < 1024:
                return False
            os.chmod(bin_tmp, 0o755)
            if iran_id == PRIMARY_NODE_ID:
                os.makedirs("/usr/local/bin", exist_ok=True)
                for fn in os.listdir(tmpdir):
                    src_p = os.path.join(tmpdir, fn)
                    dst_p = os.path.join("/usr/local/bin", fn)
                    stage_p = f"{dst_p}.tmp.{os.getpid()}"
                    shutil.copy2(src_p, stage_p)
                    if fn == bin_name:
                        os.chmod(stage_p, 0o755)
                    os.replace(stage_p, dst_p)
                return True
            sync_res = sync_directory_to_node(
                iran_id, tmpdir, "/usr/local/bin", timeout=60.0,
                nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override,
            )
            if sync_res.get("ok"):
                run_node_command(
                    iran_id, f"chmod 755 /usr/local/bin/{shlex.quote(bin_name)}", timeout=15.0,
                    nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override,
                )
                return True
    except Exception:
        return False
    return False


def _sync_tunnel_stage_dir(
    nid: str,
    proto: str,
    local_dir: str,
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Stages local tunnel scripts to a remote node with protocol-appropriate timeouts and exclusions."""
    meta = TUNNEL_PROTOCOLS[proto]
    stage_timeout = 90.0 if proto == "none_tun" else 30.0
    stage_excl = ("NONE-ORIGINAL",) if proto == "none_tun" else ()
    return sync_directory_to_node(
        nid, local_dir, f"/opt/xforwarder-tunnels/{meta['dir']}",
        timeout=stage_timeout, exclude_names=stage_excl,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override,
    )


def deploy_tunnel_pair_sync(
    cfg: Dict[str, Any],
    *,
    job_id: Optional[str] = None,
    nodes_path_override: Optional[str] = None,
    tunnels_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
    port_prober: Optional[Callable[..., Optional[int]]] = None,
    is_rebuild: bool = False,
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Executes two-sided tunnel deployment (stage -> Kharej -> Iran -> verify)
    with automatic rollback on Kharej if Iran installation fails.
    """
    proto = cfg["protocol"]
    meta = TUNNEL_PROTOCOLS[proto]
    iran_id, kharej_id, tid = cfg["iran_node_id"], cfg["kharej_node_id"], cfg["tunnel_id"]
    if runner is None and proto == "xhttp_split":
        conflict_err = check_xhttp_local_port_conflicts(
            cfg,
            exclude_tunnel_id=(tid if is_rebuild else None),
            tunnels_path_override=tunnels_path_override,
        )
        if conflict_err:
            return False, conflict_err, {}
    deploy_cfg = dict(cfg)

    def _log(step: str, msg: str) -> None:
        if job_id:
            _update_job(job_id, step=step, log=msg)

    probe_note: Optional[str] = None
    if proto == "esp_direct" and deploy_cfg.get("encap") == "yes":
        ike_base = int(deploy_cfg.get("port", 4501) or 4501)
        default_ir_port = 4500 if ike_base == 500 else (ike_base + 1 if ike_base < 65535 else 4502)
        if not deploy_cfg.get("local_port"):
            deploy_cfg["local_port"] = default_ir_port
        if not deploy_cfg.get("remote_port") and deploy_cfg.get("auto_probe_ports", True):
            _log("probe", "Probing clean asymmetric ESP-in-UDP ECMP port between Iran and Kharej...")
            picked_port, probe_note = _probe_clean_esp_remote_port(
                iran_id, kharej_id, tid, deploy_cfg,
                nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override,
                runner=runner, port_prober=port_prober,
            )
            deploy_cfg["remote_port"] = picked_port
            if probe_note:
                _log("probe", probe_note)
        elif not deploy_cfg.get("remote_port"):
            deploy_cfg["remote_port"] = (45100 + tid) if (45100 + tid) <= 65535 else 45200

    _log("stage", f"Staging {meta['name']} scripts to endpoints...")
    ok_dir, local_dir_or_err = _ensure_local_tunnel_dir(
        proto, node_ids=(kharej_id, iran_id), nodes_path_override=nodes_path_override,
    )
    if not ok_dir:
        return False, f"Failed to stage tunnel scripts: {local_dir_or_err}", {}
    local_dir = local_dir_or_err
    for nid in (kharej_id, iran_id):
        if nid != PRIMARY_NODE_ID and runner is None:
            st_res = _sync_tunnel_stage_dir(
                nid, proto, local_dir,
                nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override,
            )
            if not st_res.get("ok"):
                return False, f"Failed to stage tunnel scripts on node '{nid}': {st_res.get('error')}", {}

    kh_script = _resolve_node_script_path(kharej_id, proto)
    ir_script = _resolve_node_script_path(iran_id, proto)

    if proto == "xhttp_split" and runner is None:
        _log("certs", "Provisioning dedicated mTLS certificates for Iran <-> Kharej HTTP/2 backhaul...")
        ok_certs, err_certs = _provision_xhttp_mtls_certs(
            iran_id, kharej_id, tid, deploy_cfg.get("kharej_public_ip", ""),
            nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override,
        )
        if not ok_certs:
            return False, f"Failed to provision mTLS backhaul certificates: {err_certs}", {}

    install_timeout = 240.0 if proto in ("backhaul", "none_tun", "xhttp_split", "dagger_dcpi") else 120.0
    _log("deploy_kharej", f"Installing {meta['name']} (Kharej/Exit) on {kharej_id}...")
    kh_res = run_node_command(
        kharej_id, build_install_command(kh_script, "kharej", deploy_cfg), timeout=install_timeout,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )
    if not kh_res.get("ok"):
        return False, f"Kharej setup failed: {_format_node_command_error(kh_res, 'Kharej installation failed')}", {}

    if runner is None and proto in _GO_TUNNEL_BINARIES:
        _sync_compiled_go_binary(
            proto, kharej_id, iran_id,
            nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, log_fn=_log,
        )
    elif runner is None and proto == "bpf_tun":
        sync_compiled_bpftun_artifacts(
            kharej_id, iran_id,
            nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, log_fn=_log,
        )

    _log("deploy_iran", f"Installing {meta['name']} (Iran/Relay) on {iran_id}...")
    ir_res = run_node_command(
        iran_id, build_install_command(ir_script, "iran", deploy_cfg), timeout=install_timeout,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )
    if not ir_res.get("ok"):
        _log("rollback", "Iran installation failed; rolling back Kharej tunnel...")
        run_node_command(
            kharej_id, build_lifecycle_command(kh_script, "uninstall", tid), timeout=30.0,
            nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
        )
        err_detail = _format_node_command_error(ir_res, "Iran installation failed")
        return False, f"Iran setup failed (Kharej rolled back cleanly): {err_detail}", {"rolled_back": True}

    if proto == "esp_direct" and deploy_cfg.get("direction") == "reverse" and runner is None:
        # Kharej's swanctl unit may load before Iran's passive listener is ready; nudge initiation once Iran is up.
        _log("verify", "Triggering reverse IKEv2 initiation from Kharej to Iran...")
        run_node_command(
            kharej_id,
            (
                f"swanctl --list-sas --ike {shlex.quote(f'esp-tun-{tid}')} 2>/dev/null | grep -q INSTALLED "
                f"|| swanctl --initiate --child {shlex.quote(f'esp-tun-{tid}-child')} --timeout 6 >/dev/null 2>&1 || true"
            ),
            timeout=12.0,
            nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override,
        )

    pair_id = f"{proto}:{iran_id}:{tid}->{kharej_id}:{tid}"
    record = {
        "pair_id": pair_id,
        "label": deploy_cfg.get("label") or f"{meta['name']} #{tid}",
        "protocol": proto,
        "iran_node_id": iran_id,
        "kharej_node_id": kharej_id,
        "tunnel_id": tid,
        "kharej_tunnel_id": tid,
        "subnet_prefix": deploy_cfg["subnet_prefix"],
        "mtu": deploy_cfg["mtu"],
        "port": deploy_cfg.get("port", meta["default_port"]),
        "created_at": int(time.time()),
    }
    if proto in ("esp_direct", "tcp_tun", "udp_rotate", "backhaul", "none_tun", "dagger_dcpi", "xhttp_split"):
        record["direction"] = deploy_cfg.get("direction", "direct")
    if proto == "esp_direct":
        record["encap"] = deploy_cfg["encap"]
        if deploy_cfg.get("local_port"):
            record["local_port"] = int(deploy_cfg["local_port"])
        if deploy_cfg.get("remote_port"):
            record["remote_port"] = int(deploy_cfg["remote_port"])
    if proto in ("gre_fou", "ipip_fou"):
        record["carrier"] = deploy_cfg.get("carrier", "fou")
        if deploy_cfg.get("iran_public_ipv6"):
            record["iran_public_ipv6"] = deploy_cfg["iran_public_ipv6"]
        if deploy_cfg.get("kharej_public_ipv6"):
            record["kharej_public_ipv6"] = deploy_cfg["kharej_public_ipv6"]
    if proto in ("gre_fou", "ipip_fou", "tcp_tun", "udp_rotate", "bpf_tun", "backhaul", "none_tun", "dagger_dcpi"):
        if deploy_cfg.get("local_spoof"):
            record["local_spoof"] = deploy_cfg["local_spoof"]
        if deploy_cfg.get("remote_spoof"):
            record["remote_spoof"] = deploy_cfg["remote_spoof"]
    if proto == "tcp_tun":
        record["port_span"] = int(deploy_cfg.get("port_span", 1) or 1)
        record["streams"] = int(deploy_cfg["streams"])
        record["race"] = int(deploy_cfg["race"])
        record["race_small"] = int(deploy_cfg["race_small"])
        record["stream_ttl"] = int(deploy_cfg.get("stream_ttl", 0) or 0)
        record["obfs"] = str(deploy_cfg.get("obfs", "none") or "none")
        record["ecmp_guard"] = int(deploy_cfg.get("ecmp_guard", 1))
    elif proto == "udp_rotate":
        record["rotate_bytes"] = int(deploy_cfg.get("rotate_bytes", 16384))
        record["rotate_pkts"] = int(deploy_cfg.get("rotate_pkts", 20))
        record["rotate_ms"] = int(deploy_cfg.get("rotate_ms", 1500))
        record["race_small"] = int(deploy_cfg.get("race_small", 2))
        record["obfs"] = str(deploy_cfg.get("obfs", "xor") or "xor")
    elif proto == "bpf_tun":
        attach_bpftun_record_fields(record, deploy_cfg)
    elif proto == "backhaul":
        record["encapsulation"] = str(deploy_cfg.get("encapsulation", "ipx") or "ipx")
        record["ipx_profile"] = str(deploy_cfg.get("ipx_profile", "udp") or "udp")
    elif proto == "none_tun":
        attach_nonetun_record_fields(record, deploy_cfg)
    elif proto == "dagger_dcpi":
        record["ipx_mode"] = str(deploy_cfg.get("ipx_mode", "icmp") or "icmp")
        record["dcpi_mode"] = bool(deploy_cfg.get("dcpi_mode", True))
        if deploy_cfg.get("iran_public_ipv6"):
            record["iran_public_ipv6"] = deploy_cfg["iran_public_ipv6"]
        if deploy_cfg.get("kharej_public_ipv6"):
            record["kharej_public_ipv6"] = deploy_cfg["kharej_public_ipv6"]
    elif proto == "xhttp_split":
        for xk in (
            "security_mode", "public_port", "download_port", "upload_domain", "download_domain", "download_tls_name",
            "route_path", "inbound_target", "max_age", "prewarm", "max_streams",
            "front_cidrs", "cert_file", "key_file",
        ):
            if deploy_cfg.get(xk) not in (None, ""):
                record[xk] = deploy_cfg[xk]
    with _TUNNELS_LOCK:
        managed = [m for m in load_managed_tunnels(tunnels_path_override) if m.get("pair_id") != pair_id]
        managed.append(record)
        save_managed_tunnels(managed, tunnels_path_override, affected_node_ids=[iran_id, kharej_id])

    if PRIMARY_NODE_ID in (iran_id, kharej_id):
        _invalidate_local_network_cache()

    _log("verify", "Verifying tunnel handshake and connectivity...")
    if runner is None:
        time.sleep(1.2)
    try:
        diag = test_tunnel_end_to_end(
            {
                "protocol": proto,
                "iran": {
                    "node_id": iran_id, "id": tid, "ifname": f"{meta['if_prefix']}{tid}",
                    "remote_tun": f"{deploy_cfg['subnet_prefix']}.2", "mtu": deploy_cfg["mtu"],
                    "port": deploy_cfg.get("port", meta["default_port"]),
                    "carrier": deploy_cfg.get("carrier", ""),
                    "ipx_mode": deploy_cfg.get("ipx_mode", ""),
                    "encap": deploy_cfg.get("encap", ""),
                    "if_wan": deploy_cfg.get("wan_iface", ""),
                    "public_port": deploy_cfg.get("public_port", 443),
                    "download_port": deploy_cfg.get("download_port", 8445),
                    "remote_real": deploy_cfg.get("kharej_public_ip", ""),
                },
                "kharej": {
                    "node_id": kharej_id, "id": tid, "ifname": f"{meta['if_prefix']}{tid}",
                    "remote_tun": f"{deploy_cfg['subnet_prefix']}.1", "mtu": deploy_cfg["mtu"],
                    "port": deploy_cfg.get("port", meta["default_port"]),
                    "carrier": deploy_cfg.get("carrier", ""),
                    "ipx_mode": deploy_cfg.get("ipx_mode", ""),
                    "encap": deploy_cfg.get("encap", ""),
                    "if_wan": deploy_cfg.get("wan_iface", ""),
                    "public_port": deploy_cfg.get("public_port", 443),
                    "download_port": deploy_cfg.get("download_port", 8445),
                    "remote_real": deploy_cfg.get("iran_public_ip", ""),
                },
            },
            nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
        )
    except Exception as exc:
        diag = {"ok": False, "healthy": False, "error": f"Verification check exception: {exc}", "diagnosis": []}

    if diag.get("ok") and diag.get("healthy"):
        _log("verify", "Verification passed: control-plane, tunnel ICMP, and PMTU checks are healthy.")
    elif diag.get("ok") and not diag.get("healthy"):
        diag_msgs = [str(d) for d in (diag.get("diagnosis") or []) if d]
        if diag_msgs:
            for d_msg in diag_msgs[:3]:
                _log("verify", f"Verification warning: {d_msg}")
        else:
            _log("verify", "Verification warning: tunnel deployed, but end-to-end health check reported issues.")
    elif diag.get("error"):
        _log("verify", f"Verification incomplete: {diag['error']}")

    preview_status = "up"
    if isinstance(diag, dict) and diag.get("ok") and diag.get("healthy") is False:
        preview_status = "degraded"
    tunnel_pair: Optional[Dict[str, Any]] = None
    try:
        nodes_map = {
            n["id"]: n
            for n in list_all_nodes(probe_primary=False, nodes_path_override=nodes_path_override, runner=runner)
            if isinstance(n, dict) and n.get("id")
        }
        tunnel_pair = build_managed_tunnel_pair_preview(record, nodes_map, status=preview_status)
    except Exception:
        tunnel_pair = None

    extra: Dict[str, Any] = {"pair": record, "diagnostics": diag}
    if tunnel_pair is not None:
        extra["tunnel_pair"] = tunnel_pair
    if probe_note:
        extra["probe_note"] = probe_note
    return True, "", extra


def _enqueue_tunnel_job(sig: tuple, step: str, initial_log: str) -> Tuple[bool, str, str]:
    """Registers a new background tunnel job if no matching job is running."""
    job_id = f"job-{secrets.token_hex(6)}"
    with _JOBS_LOCK:
        for existing_job in _JOBS.values():
            if existing_job.get("status") == "running" and existing_job.get("sig") == sig:
                return False, "A matching tunnel operation is already running.", ""
        if len(_JOBS) >= _MAX_JOBS:
            oldest = sorted(_JOBS.keys(), key=lambda k: _JOBS[k].get("created_at", 0))[: len(_JOBS) - _MAX_JOBS + 1]
            for old_k in oldest:
                _JOBS.pop(old_k, None)
        _JOBS[job_id] = {
            "job_id": job_id,
            "sig": sig,
            "status": "running",
            "step": step,
            "error": "",
            "result": None,
            "created_at": time.time(),
            "logs": [{"ts": round(time.time(), 2), "msg": initial_log}],
        }
    return True, "", job_id


def start_create_tunnel_job(raw_payload: Dict[str, Any]) -> Tuple[bool, str, Dict[str, Any]]:
    """Queues an asynchronous two-node tunnel deployment job, guarding against duplicate active jobs."""
    ok, err, clean = validate_create_tunnel_payload(raw_payload)
    if not ok:
        return False, err, {}
    conflict_err = check_xhttp_local_port_conflicts(clean)
    if conflict_err:
        return False, conflict_err, {}

    target_sig = (clean["protocol"], clean["tunnel_id"], clean["iran_node_id"], clean["kharej_node_id"])
    ok_q, err_q, job_id = _enqueue_tunnel_job(target_sig, "starting", "Deployment job queued")
    if not ok_q:
        return False, "A deployment job for this exact tunnel ID and server pair is already running.", {}

    def _run() -> None:
        try:
            ok_dep, dep_err, dep_res = deploy_tunnel_pair_sync(clean, job_id=job_id)
            if ok_dep:
                invalidate_tunnel_discovery_cache(node_ids=[clean["iran_node_id"], clean["kharej_node_id"]])
                diag_res = dep_res.get("diagnostics") if isinstance(dep_res, dict) else None
                final_log = (
                    "Tunnel pair deployed with verification warnings"
                    if isinstance(diag_res, dict) and diag_res.get("ok") and diag_res.get("healthy") is False
                    else "Tunnel pair active and verified"
                )
                _update_job(job_id, status="succeeded", step="done", result=dep_res, log=final_log)
            else:
                _update_job(job_id, status="failed", step="failed", error=dep_err, log=f"ERROR: {dep_err}")
        except Exception as exc:
            _update_job(job_id, status="failed", step="failed", error=str(exc), log=f"ERROR: {exc}")

    threading.Thread(target=_run, daemon=True).start()
    return True, "", {"job_id": job_id}


def _probe_clean_esp_remote_port(
    iran_id: str,
    kharej_id: str,
    tid: int,
    cfg: Dict[str, Any],
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
    port_prober: Optional[Callable[..., Optional[int]]] = None,
) -> Tuple[int, Optional[str]]:
    """
    Selects a clean Kharej UDP port for ESP-in-UDP asymmetric ECMP bypass.
    Excludes active sibling ports via `used_ports` (charon remains unified on
    4501/4502 via per-tunnel xfwd_esp_pmap_<id>) and runs a 25-round 1.1KB probe
    scoring packet delivery and latency+jitter spread (falling back to 45100+tid).
    """
    default_port = (45100 + tid) if (45100 + tid) <= 65535 else 45200
    iran_lp = int(cfg.get("local_port") or 4502)
    ike_base = int(cfg.get("port") or 4501)
    used_ports: Set[int] = set()

    try:
        disc = discover_node_tunnels(
            kharej_id,
            nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
        )
    except Exception:
        disc = {}
    if isinstance(disc, dict) and disc.get("ok"):
        for ep in disc.get("tunnels") or []:
            try:
                ep_id = int(ep.get("id") or 0)
            except (TypeError, ValueError):
                ep_id = 0
            if ep_id == tid and ep.get("protocol") == "esp_direct":
                continue
            for pk in ("port", "local_port"):
                pv = ep.get(pk)
                if pv and not isinstance(pv, bool):
                    try:
                        used_ports.add(int(pv))
                    except (TypeError, ValueError):
                        pass

    if port_prober is not None:
        picked = port_prober(iran_id, kharej_id, tid, cfg, set(used_ports))
        if isinstance(picked, int) and 1 <= picked <= 65535 and picked not in used_ports:
            return picked, f"Selected probed clean Kharej ESP-in-UDP port {picked}."

    raw_candidates = [
        45240, 45141, 45142, 45220, 45150, 45160, 45180,
        45190, 45300, 45140, 45260, 45280, default_port,
    ]
    blocked = used_ports | {iran_lp, ike_base}
    candidates: List[int] = []
    for p in raw_candidates:
        if 1024 <= p <= 65535 and p not in blocked and p not in candidates:
            candidates.append(p)
    if not candidates:
        candidates = [default_port]

    if runner is not None:
        return candidates[0], None

    iran_ip = str(cfg.get("iran_public_ip") or "").strip()
    kharej_ip = str(cfg.get("kharej_public_ip") or "").strip()
    if not (_is_valid_ipv4(iran_ip) and _is_valid_ipv4(kharej_ip)):
        return candidates[0], f"Using deterministic Kharej ESP-in-UDP port {candidates[0]}."

    probe_ports = candidates[:12]
    nonce = secrets.token_hex(4)
    kh_code = (
        "import select,socket,time\n"
        f"ports={probe_ports!r}; nonce={nonce!r}; bind_ip={kharej_ip!r}; socks={{}}\n"
        "try:\n"
        " for p in ports:\n"
        "  s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)\n"
        "  try:\n"
        "   try: s.bind((bind_ip,p))\n"
        "   except OSError: s.bind(('0.0.0.0',p))\n"
        "   s.setblocking(False); socks[s]=p\n"
        "  except Exception:\n"
        "   s.close()\n"
        " dl=time.monotonic()+15.0\n"
        " while socks and time.monotonic()<dl:\n"
        "  r,_,_=select.select(list(socks),[],[],0.25)\n"
        "  for s in r:\n"
        "   try:\n"
        "    data,addr=s.recvfrom(2048)\n"
        "    if nonce.encode() in data:\n"
        "     s.sendto(data[:4]+f'XFWD_PONG:{nonce}:{socks[s]}'.encode(),addr)\n"
        "   except Exception: pass\n"
        "finally:\n"
        " for s in socks: s.close()\n"
    )
    kh_probe_res = run_node_command(
        kharej_id,
        f"nohup python3 -c {shlex.quote(kh_code)} </dev/null >/dev/null 2>&1 &",
        timeout=10.0,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override,
    )
    if not kh_probe_res.get("ok"):
        return candidates[0], (
            f"ECMP probe skipped (Kharej probe start failed: {_format_node_command_error(kh_probe_res, 'SSH error')}); "
            f"using deterministic Kharej port {candidates[0]}."
        )
    time.sleep(0.25)

    ir_code = (
        "import json,select,socket,struct,time\n"
        f"dst={kharej_ip!r}; src={iran_ip!r}; sport={iran_lp}; ports={probe_ports!r}; nonce={nonce!r}\n"
        "def csum(b):\n"
        " if len(b)%2: b+=b'\\x00'\n"
        " s=sum((b[i]<<8)+b[i+1] for i in range(0,len(b),2))\n"
        " while s>>16: s=(s&0xffff)+(s>>16)\n"
        " return (~s)&0xffff\n"
        "tx=rx=None\n"
        "try:\n"
        " tx=socket.socket(socket.AF_INET,socket.SOCK_RAW,socket.IPPROTO_UDP)\n"
        " rx=socket.socket(socket.AF_INET,socket.SOCK_RAW,socket.IPPROTO_UDP); rx.setblocking(False)\n"
        " sent={}; stats={p:[0,0.0,9999.0,0.0] for p in ports}\n"
        " sip=socket.inet_aton(src); dip=socket.inet_aton(dst); pad=b'p'*1100\n"
        f" for rnd in range({_ECMP_PROBE_ROUNDS}):\n"
        "  for dp in ports:\n"
        "   tok=f'{nonce}:{dp}:{rnd}'.encode(); pay=b'\\xde\\xad\\xbe\\xefXFWD_ECMP:'+tok+b':'+pad\n"
        "   ulen=8+len(pay); uh=struct.pack('!HHHH',sport,dp,ulen,0)\n"
        "   pseudo=sip+dip+struct.pack('!BBH',0,socket.IPPROTO_UDP,ulen)+uh+pay\n"
        "   ck=csum(pseudo) or 0xffff; pkt=struct.pack('!HHHH',sport,dp,ulen,ck)+pay\n"
        "   try:\n"
        "    tx.sendto(pkt,(dst,0)); sent[(dp,rnd)]=time.monotonic()\n"
        "   except Exception: pass\n"
        "   while True:\n"
        "    r,_,_=select.select([rx],[],[],0)\n"
        "    if not r: break\n"
        "    try:\n"
        "     raw,addr=rx.recvfrom(2048)\n"
        "     if addr[0]!=dst or len(raw)<28: continue\n"
        "     ihl=(raw[0]&0x0f)*4\n"
        "     if len(raw)<ihl+8: continue\n"
        "     rs,rd=struct.unpack('!HH',raw[ihl:ihl+4]); body=raw[ihl+8:]\n"
        "     if rd==sport and rs in stats and f'XFWD_PONG:{nonce}:{rs}'.encode() in body:\n"
        "      t0=sent.pop((rs,rnd),None)\n"
        "      if t0 is None:\n"
        f"       for kr in range({_ECMP_PROBE_ROUNDS}):\n"
        "        if (rs,kr) in sent: t0=sent.pop((rs,kr)); break\n"
        "      if t0 is not None:\n"
        "       rtt=(time.monotonic()-t0)*1000.0; st=stats[rs]\n"
        "       st[0]+=1; st[1]+=rtt; st[2]=min(st[2],rtt); st[3]=max(st[3],rtt)\n"
        "    except Exception: break\n"
        "  time.sleep(0.05)\n"
        " dl=time.monotonic()+0.5\n"
        " while time.monotonic()<dl:\n"
        "  r,_,_=select.select([rx],[],[],0.04)\n"
        "  if not r: continue\n"
        "  try:\n"
        "   raw,addr=rx.recvfrom(2048)\n"
        "   if addr[0]!=dst or len(raw)<28: continue\n"
        "   ihl=(raw[0]&0x0f)*4\n"
        "   if len(raw)<ihl+8: continue\n"
        "   rs,rd=struct.unpack('!HH',raw[ihl:ihl+4]); body=raw[ihl+8:]\n"
        "   if rd==sport and rs in stats and f'XFWD_PONG:{nonce}:{rs}'.encode() in body:\n"
        f"    for kr in range({_ECMP_PROBE_ROUNDS}):\n"
        "     if (rs,kr) in sent:\n"
        "      rtt=(time.monotonic()-sent.pop((rs,kr)))*1000.0; st=stats[rs]\n"
        "      st[0]+=1; st[1]+=rtt; st[2]=min(st[2],rtt); st[3]=max(st[3],rtt); break\n"
        "  except Exception: pass\n"
        " out={str(p):{'rx':v[0],'avg':round((v[1]/v[0])+(v[3]-v[2])*0.5,2) if v[0] else 9999.0} for p,v in stats.items()}\n"
        " print(json.dumps(out))\n"
        "except Exception as e:\n"
        " print(json.dumps({'err':str(e)}))\n"
        "finally:\n"
        " if tx: tx.close()\n"
        " if rx: rx.close()\n"
    )
    pr_res = run_node_command(
        iran_id,
        f"python3 -c {shlex.quote(ir_code)}",
        timeout=12.0,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override,
    )
    probe_err_note = ""
    if pr_res.get("ok") and pr_res.get("stdout"):
        try:
            data = json.loads(str(pr_res["stdout"]).strip().splitlines()[-1])
            if isinstance(data, dict) and not data.get("err"):
                ranked: List[Tuple[int, float, int]] = []
                for p in probe_ports:
                    st = data.get(str(p)) or {}
                    rx = min(_ECMP_PROBE_ROUNDS, max(0, int(st.get("rx", 0) or 0)))
                    raw_avg = float(st.get("avg", 9999.0) or 9999.0)
                    avg = raw_avg if math.isfinite(raw_avg) and raw_avg >= 0.0 else 9999.0
                    if rx > 0:
                        ranked.append((-rx, avg, p))
                if ranked:
                    ranked.sort()
                    best_rx = -ranked[0][0]
                    best_avg = ranked[0][1]
                    best_port = ranked[0][2]
                    return best_port, (
                        f"ECMP probe selected Kharej UDP port {best_port} ({best_rx}/{_ECMP_PROBE_ROUNDS} 1.1KB replies, {best_avg:.1f} ms score)."
                    )
            elif isinstance(data, dict) and data.get("err"):
                probe_err_note = f" ({str(data['err'])[:120]})"
        except Exception:
            pass
    elif not pr_res.get("ok"):
        probe_err_note = f" ({_format_node_command_error(pr_res, 'probe command failed')[:120]})"

    return candidates[0], f"ECMP probe unavailable or blocked{probe_err_note}; using deterministic Kharej port {candidates[0]}."


def _read_endpoint_rebuild_metadata(
    nid: str,
    tid: int,
    proto: str,
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Dict[str, Any]:
    """Reads full tunnel parameters (including PSK and WAN iface) from a live node for Rebuild."""
    meta = TUNNEL_PROTOCOLS[proto]
    ifn = f"{meta['if_prefix']}{tid}"
    snip = (
        "import json,os,re\n"
        f"proto={proto!r}; tid={tid}; ifn={ifn!r}; d={{}}\n"
        "def kv(p):\n"
        " r={}\n"
        " if os.path.isfile(p):\n"
        "  for ln in open(p,'r',encoding='utf-8',errors='replace'):\n"
        "   m=re.match(r'^\\s*([A-Z0-9_]+)\\s*=\\s*\"?([^\"]*?)\"?\\s*(?:#.*)?$',ln.strip())\n"
        "   if m: r[m.group(1)]=m.group(2)\n"
        " return r\n"
        "if proto in ('tcp_tun','udp_rotate'):\n"
        " cf=f'/etc/tcptun/tcptun-{tid}.conf' if proto=='tcp_tun' else f'/etc/udptun/udptun-{tid}.conf'\n"
        " if proto=='tcp_tun' and not os.path.isfile(cf): cf=f'/etc/xforwarder-tcptun/tcptun-{tid}.conf'\n"
        " c=kv(cf)\n"
        " d={'local_real':c.get('LOCAL_REAL',''),'remote_real':c.get('REMOTE_REAL',''),'wan_iface':c.get('IF_WAN',''),"
        "'local_tun':c.get('LOCAL_TUN',''),'remote_tun':c.get('REMOTE_TUN',''),'mtu':c.get('MTU') or c.get('TUN_MTU',''),"
        "'port':c.get('PORT') or c.get('SERVER_PORT',''),'port_span':c.get('PORT_SPAN',''),'psk':c.get('PSK',''),'streams':c.get('STREAMS',''),"
        "'race':c.get('RACE_DATA') or c.get('RACE',''),'race_small':c.get('RACE_SMALL',''),"
        "'stream_ttl':c.get('STREAM_TTL',''),'obfs':c.get('OBFS',''),'ecmp_guard':c.get('ECMP_GUARD',''),"
        "'rotate_bytes':c.get('ROTATE_BYTES',''),'rotate_pkts':c.get('ROTATE_PKTS',''),'rotate_ms':c.get('ROTATE_MS',''),"
        "'local_spoof':c.get('LOCAL_SPOOF',''),'remote_spoof':c.get('REMOTE_SPOOF',''),'direction':c.get('DIRECTION','')}\n"
        " if not d.get('direction'):\n"
        "  m=c.get('MODE','').lower(); lt=d.get('local_tun','').split('/')[0]\n"
        "  if (m=='server' and lt.endswith('.1')) or (m=='client' and lt.endswith('.2')): d['direction']='reverse'\n"
        "  elif m in ('server','client'): d['direction']='direct'\n"
        "elif proto=='bpf_tun':\n"
        " c=kv(f'/etc/bpftun/bpftun-{tid}.conf')\n"
        " d={'local_real':c.get('LOCAL_REAL',''),'remote_real':c.get('REMOTE_REAL',''),'wan_iface':c.get('IF_WAN',''),"
        "'local_tun':c.get('LOCAL_TUN',''),'remote_tun':c.get('REMOTE_TUN',''),'mtu':c.get('MTU',''),"
        "'port':c.get('PORT',''),'psk':c.get('PSK',''),'carrier':c.get('CARRIER','esp-slim'),"
        "'sni':c.get('SNI','dl.google.com'),'direction':c.get('DIRECTION','direct'),"
        "'local_spoof':c.get('LOCAL_SPOOF',''),'remote_spoof':c.get('REMOTE_SPOOF','')}\n"
        "elif proto=='backhaul':\n"
        " c=kv(f'/etc/backhaul/bh-{tid}.env')\n"
        " d={'local_real':c.get('LOCAL_REAL',''),'remote_real':c.get('REMOTE_REAL',''),'wan_iface':c.get('IF_WAN',''),"
        "'local_tun':c.get('LOCAL_TUN',''),'remote_tun':c.get('REMOTE_TUN',''),'mtu':c.get('MTU',''),"
        "'port':c.get('PORT',''),'psk':c.get('PSK',''),'encapsulation':c.get('ENCAPSULATION',''),"
        "'ipx_profile':c.get('IPX_PROFILE',''),'direction':c.get('DIRECTION',''),"
        "'local_spoof':c.get('LOCAL_SPOOF',''),'remote_spoof':c.get('REMOTE_SPOOF','')}\n"
        "elif proto=='none_tun':\n"
        " c=kv(f'/etc/nonetun/nonetun-{tid}.env')\n"
        " d={'local_real':c.get('LOCAL_REAL',''),'remote_real':c.get('REMOTE_REAL',''),'wan_iface':c.get('IF_WAN',''),"
        "'local_tun':c.get('LOCAL_TUN',''),'remote_tun':c.get('REMOTE_TUN',''),'mtu':c.get('MTU',''),"
        "'port':c.get('PORT',''),'health_port':c.get('HEALTH_PORT','53'),'encrypt':c.get('ENCRYPT','0'),"
        "'psk':c.get('PSK',''),'ipx_profile':c.get('IPX_PROFILE','tcp'),'direction':c.get('DIRECTION','direct'),"
        "'local_spoof':c.get('LOCAL_SPOOF',''),'remote_spoof':c.get('REMOTE_SPOOF','')}\n"
        "elif proto=='dagger_dcpi':\n"
        " c=kv(f'/etc/dagger-dcpi/dcpi-{tid}.env')\n"
        " psk_val=''\n"
        " yf=f'/etc/dagger-dcpi/dcpi-{tid}.yaml'\n"
        " if os.path.isfile(yf):\n"
        "  yt=open(yf,'r',encoding='utf-8',errors='replace').read()\n"
        "  mp=re.search(r'^psk:\\s*\"([^\"]*)\"\\s*$',yt,re.M)\n"
        "  if mp: psk_val=mp.group(1)\n"
        " lr=c.get('LOCAL_REAL',''); rr=c.get('REMOTE_REAL',''); im=(c.get('IPX_MODE') or 'icmp').lower()\n"
        " d={'local_real':'' if im=='proto58' else lr,'remote_real':'' if im=='proto58' else rr,"
        "'local_v6':lr if im=='proto58' else '','remote_v6':rr if im=='proto58' else '',"
        "'wan_iface':c.get('IF_WAN',''),'local_tun':c.get('LOCAL_TUN',''),'remote_tun':c.get('REMOTE_TUN',''),"
        "'mtu':c.get('MTU','1280'),'port':c.get('PORT','0'),'ipx_mode':im,'dcpi_mode':c.get('DCPI_MODE','1'),"
        "'direction':c.get('DIRECTION','direct'),'psk':psk_val,"
        "'local_spoof':c.get('LOCAL_SPOOF',''),'remote_spoof':c.get('REMOTE_SPOOF','')}\n"
        "elif proto=='xhttp_split':\n"
        " c=kv(f'/etc/xhttp-split/xhttp-{tid}.env')\n"
        " d={'local_real':c.get('LOCAL_REAL',''),'remote_real':c.get('REMOTE_REAL',''),'wan_iface':c.get('IF_WAN',''),"
        "'local_tun':c.get('LOCAL_TUN',''),'remote_tun':c.get('REMOTE_TUN',''),'mtu':c.get('MTU',''),"
        "'port':c.get('PORT',''),'public_port':c.get('PUBLIC_PORT',''),'download_port':c.get('DOWNLOAD_PORT',''),'upload_domain':c.get('UPLOAD_DOMAIN',''),"
        "'download_domain':c.get('DOWNLOAD_DOMAIN',''),'download_tls_name':c.get('DOWNLOAD_TLS_NAME',''),"
        "'route_path':c.get('ROUTE_PATH',''),'inbound_target':c.get('INBOUND_TARGET',''),"
        "'direction':c.get('DIRECTION','direct'),"
        "'security_mode':c.get('SECURITY_MODE','tls'),"
        "'max_age':c.get('MAX_AGE',''),'prewarm':c.get('PREWARM',''),'max_streams':c.get('MAX_STREAMS',''),"
        "'front_cidrs':c.get('FRONT_CIDRS',''),'cert_file':c.get('CERT_FILE',''),'key_file':c.get('KEY_FILE','')}\n"
        "else:\n"
        " v=kv(f'/usr/local/bin/{ifn}-up.sh')\n"
        " cm=(v.get('CARRIER_MODE') or ('direct' if v.get('FOU_ENABLE','yes').lower()=='no' else 'fou')).lower()\n"
        " d={'local_real':v.get('LOCAL_REAL',''),'remote_real':v.get('REMOTE_REAL',''),'wan_iface':v.get('IF_WAN',''),"
        "'carrier':cm,'local_v6':v.get('LOCAL_V6',''),'remote_v6':v.get('REMOTE_V6',''),'sit_if':v.get('SIT_IF',''),"
        "'local_tun':v.get('LOCAL_TUN',''),'remote_tun':v.get('REMOTE_TUN',''),'mtu':v.get('TUN_MTU',''),"
        "'port':v.get('IKE_PORT') or v.get('FOU_PORT',''),'mode':v.get('DSR_MODE',''),'encap':v.get('ENCAP_MODE',''),"
        "'direction':v.get('DIRECTION',''),"
        "'local_port':v.get('LOCAL_PORT',''),'remote_port':v.get('REMOTE_PORT',''),'gre_key':v.get('GRE_KEY',''),"
        "'local_spoof':v.get('LOCAL_SPOOF',''),'remote_spoof':v.get('REMOTE_SPOOF','')}\n"
        " if proto=='esp_direct':\n"
        "  pf=f'/etc/xforwarder-esp/esp{tid}.psk'\n"
        "  sf=f'/etc/swanctl/conf.d/esp-tun-{tid}.conf'\n"
        "  if os.path.isfile(pf): d['psk']=open(pf,'r',encoding='utf-8',errors='replace').read().strip()\n"
        "  if os.path.isfile(sf):\n"
        "   st=open(sf,'r',encoding='utf-8',errors='replace').read()\n"
        "   if not d.get('psk'):\n"
        "    ms=re.search(r'secret\\s*=\\s*(?:0x)?([0-9a-fA-F]{64})',st)\n"
        "    if ms: d['psk']=ms.group(1)\n"
        "   if not d.get('encap'):\n"
        "    me=re.search(r'^\\s*encap\\s*=\\s*(yes|no)\\b',st,re.M)\n"
        "    if me: d['encap']=me.group(1)\n"
        "   if not d.get('direction'):\n"
        "    msa=re.search(r'^\\s*start_action\\s*=\\s*(start|none)\\b',st,re.M)\n"
        "    if msa:\n"
        "     sa=msa.group(1).lower(); rv=(v.get('ROLE','') or ('kharej' if d.get('local_tun','').split('/')[0].endswith('.2') else 'iran')).lower()\n"
        "     d['direction']='reverse' if ((rv=='iran' and sa=='none') or (rv=='kharej' and sa=='start')) else 'direct'\n"
        "   if not d.get('local_port'):\n"
        "    mlp=re.search(r'^\\s*local_port\\s*=\\s*(\\d+)\\b',st,re.M)\n"
        "    if mlp: d['local_port']=mlp.group(1)\n"
        "   if not d.get('remote_port'):\n"
        "    mrp=re.search(r'^\\s*remote_port\\s*=\\s*(\\d+)\\b',st,re.M)\n"
        "    if mrp: d['remote_port']=mrp.group(1)\n"
        "print(json.dumps(d))\n"
    )
    res = run_node_command(
        nid, f"python3 -c {shlex.quote(snip)}", timeout=15.0,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )
    if res.get("ok") and res.get("stdout"):
        for line in reversed(str(res["stdout"]).splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        return obj
                except Exception:
                    pass
    return {}


def _collect_rebuild_cfg(
    payload: Dict[str, Any],
    targets: List[Tuple[str, int]],
    proto: str,
    pair_id: str,
    overrides: Dict[str, Any],
    *,
    nodes_path_override: Optional[str] = None,
    tunnels_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Collects and validates a complete two-sided deployment configuration for tunnel rebuild."""
    iran_nid, iran_tid = targets[0]
    kharej_nid, kharej_tid = targets[1]
    nodes_by_id = {n["id"]: n for n in load_nodes_store(nodes_path_override)}
    ir_node = nodes_by_id.get(iran_nid, {})
    kh_node = nodes_by_id.get(kharej_nid, {})

    managed = load_managed_tunnels(tunnels_path_override)
    mrec = next((m for m in managed if pair_id and m.get("pair_id") == pair_id), None) or next(
        (
            m for m in managed
            if m.get("protocol") == proto
            and m.get("iran_node_id") == iran_nid
            and m.get("kharej_node_id") == kharej_nid
            and int(m.get("tunnel_id", 0) or 0) == iran_tid
        ),
        None,
    )

    ir_meta = _read_endpoint_rebuild_metadata(
        iran_nid, iran_tid, proto,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )
    kh_meta = _read_endpoint_rebuild_metadata(
        kharej_nid, kharej_tid, proto,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )

    # Also pull live node discovery info if direct metadata had gaps (e.g. mocked tests)
    ir_ep: Dict[str, Any] = dict(payload.get("iran") or {}) if isinstance(payload.get("iran"), dict) else {}
    kh_ep: Dict[str, Any] = dict(payload.get("kharej") or {}) if isinstance(payload.get("kharej"), dict) else {}
    if not ir_meta.get("local_tun") or not kh_meta.get("local_tun"):
        d_ir = discover_node_tunnels(iran_nid, nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner)
        for ep in d_ir.get("tunnels") or []:
            if ep.get("protocol") == proto and int(ep.get("id") or 0) == iran_tid:
                ir_ep = {**ep, **ir_ep}
                break
        d_kh = discover_node_tunnels(kharej_nid, nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner)
        for ep in d_kh.get("tunnels") or []:
            if ep.get("protocol") == proto and int(ep.get("id") or 0) == kharej_tid:
                kh_ep = {**ep, **kh_ep}
                break

    def _pick(*vals: Any) -> Any:
        for v in vals:
            if v not in (None, ""):
                return v
        return None

    local_tun = str(_pick(ir_meta.get("local_tun"), ir_ep.get("local_tun"), "") or "")
    subnet_prefix = str(
        _pick(
            (mrec or {}).get("subnet_prefix"),
            ".".join(local_tun.split("/")[0].split(".")[:3]) if local_tun.count(".") >= 2 else "",
            ir_ep.get("subnet_prefix"),
            kh_ep.get("subnet_prefix"),
        ) or ""
    )
    if not subnet_prefix:
        return False, "Could not determine existing tunnel subnet_prefix for safe rebuild.", {}

    ir_ips = (ir_node.get("profile") or {}).get("wan_ips") or []
    kh_ips = (kh_node.get("profile") or {}).get("wan_ips") or []
    iran_pub = str(_pick(ir_meta.get("local_real"), ir_ep.get("local_real"), kh_meta.get("remote_real"), ir_node.get("host"), ir_ips[0] if ir_ips else "") or "")
    kharej_pub = str(_pick(kh_meta.get("local_real"), kh_ep.get("local_real"), ir_meta.get("remote_real"), kh_node.get("host"), kh_ips[0] if kh_ips else "") or "")

    meta = TUNNEL_PROTOCOLS[proto]
    raw_cfg: Dict[str, Any] = {
        "_exclude_record_id": str((mrec or {}).get("id") or f"{proto}:{iran_tid}"),
        "protocol": proto,
        "iran_node_id": iran_nid,
        "kharej_node_id": kharej_nid,
        "tunnel_id": iran_tid,
        "label": str(_pick((mrec or {}).get("label"), payload.get("label"), f"{meta['name']} #{iran_tid}")),
        "subnet_prefix": subnet_prefix,
        "mtu": _pick(overrides.get("mtu"), (mrec or {}).get("mtu"), ir_meta.get("mtu"), ir_ep.get("mtu"), meta["default_mtu"]),
        "port": _pick(overrides.get("port"), (mrec or {}).get("port"), ir_meta.get("port"), ir_ep.get("port"), meta["default_port"]),
        "iran_public_ip": iran_pub,
        "kharej_public_ip": kharej_pub,
        "iran_wan_iface": str(_pick(ir_meta.get("wan_iface"), (ir_node.get("profile") or {}).get("wan_iface"), "") or ""),
        "kharej_wan_iface": str(_pick(kh_meta.get("wan_iface"), (kh_node.get("profile") or {}).get("wan_iface"), "") or ""),
    }

    if proto in ("gre_fou", "ipip_fou"):
        # Prefer live endpoint metadata over potentially stale managed_tunnels record (consistent with gre_key/local_spoof)
        raw_cfg["carrier"] = str(
            overrides.get("carrier")
            or ir_meta.get("carrier")
            or kh_meta.get("carrier")
            or ir_ep.get("carrier")
            or kh_ep.get("carrier")
            or (mrec or {}).get("carrier")
            or "fou"
        ).strip().lower()
        if "iran_public_ipv6" in overrides:
            raw_cfg["iran_public_ipv6"] = str(overrides["iran_public_ipv6"] or "").strip()
        else:
            raw_cfg["iran_public_ipv6"] = str(_pick(ir_meta.get("local_v6"), ir_ep.get("local_v6"), kh_meta.get("remote_v6"), kh_ep.get("remote_v6"), (mrec or {}).get("iran_public_ipv6"), "") or "")
        if "kharej_public_ipv6" in overrides:
            raw_cfg["kharej_public_ipv6"] = str(overrides["kharej_public_ipv6"] or "").strip()
        else:
            raw_cfg["kharej_public_ipv6"] = str(_pick(kh_meta.get("local_v6"), kh_ep.get("local_v6"), ir_meta.get("remote_v6"), ir_ep.get("remote_v6"), (mrec or {}).get("kharej_public_ipv6"), "") or "")
    if proto == "gre_fou":
        raw_cfg["gre_key"] = _pick(ir_meta.get("gre_key"), kh_meta.get("gre_key"), ir_ep.get("gre_key"), (mrec or {}).get("gre_key"), iran_tid)
    if proto in ("gre_fou", "ipip_fou", "tcp_tun", "udp_rotate", "bpf_tun", "backhaul", "none_tun", "dagger_dcpi"):
        # Honor explicit override keys (including "" to clear spoofing back to real IPs)
        if "half_spoof" in overrides:
            raw_cfg["half_spoof"] = bool(overrides["half_spoof"])
        if "local_spoof" in overrides:
            raw_cfg["local_spoof"] = str(overrides["local_spoof"] or "").strip()
        else:
            raw_cfg["local_spoof"] = str(_pick(ir_meta.get("local_spoof"), ir_ep.get("local_spoof"), (mrec or {}).get("local_spoof"), "") or "")
        if "remote_spoof" in overrides:
            raw_cfg["remote_spoof"] = str(overrides["remote_spoof"] or "").strip()
        else:
            raw_cfg["remote_spoof"] = str(_pick(ir_meta.get("remote_spoof"), ir_ep.get("remote_spoof"), (mrec or {}).get("remote_spoof"), "") or "")
    if proto in ("esp_direct", "tcp_tun", "udp_rotate", "backhaul", "none_tun", "dagger_dcpi"):
        raw_cfg["direction"] = str(overrides.get("direction") or (mrec or {}).get("direction") or ir_meta.get("direction") or kh_meta.get("direction") or ir_ep.get("direction") or "direct").lower()
    if proto == "esp_direct":
        old_encap = str(_pick(ir_meta.get("encap"), ir_ep.get("encap"), (mrec or {}).get("encap"), "no") or "no").lower()
        new_encap = str(_pick(overrides.get("encap"), old_encap) or "no").lower()
        raw_cfg["mode"] = str(_pick(ir_meta.get("mode"), ir_ep.get("mode"), "xforwarder") or "xforwarder")
        raw_cfg["encap"] = new_encap
        raw_cfg["psk"] = str(_pick(ir_meta.get("psk"), kh_meta.get("psk"), secrets.token_hex(32)))

        if "local_port" in overrides:
            raw_cfg["local_port"] = overrides["local_port"]
        elif new_encap == "yes" and old_encap == "yes":
            lp_val = _pick(ir_meta.get("local_port"), ir_ep.get("local_port"), (mrec or {}).get("local_port"))
            if lp_val:
                raw_cfg["local_port"] = lp_val

        if "remote_port" in overrides:
            raw_cfg["remote_port"] = overrides["remote_port"]
        raw_cfg["auto_probe_ports"] = bool(overrides.get("auto_probe_ports", "remote_port" not in overrides))
    elif proto == "tcp_tun":
        raw_cfg["port_span"] = _pick(overrides.get("port_span"), (mrec or {}).get("port_span"), ir_meta.get("port_span"), kh_meta.get("port_span"), ir_ep.get("port_span"), 1)
        raw_cfg["streams"] = _pick(overrides.get("streams"), (mrec or {}).get("streams"), ir_meta.get("streams"), kh_meta.get("streams"), ir_ep.get("streams"), 8)
        raw_cfg["race"] = _pick(overrides.get("race"), (mrec or {}).get("race"), ir_meta.get("race"), kh_meta.get("race"), ir_ep.get("race"), 2)
        raw_cfg["race_small"] = _pick(overrides.get("race_small"), (mrec or {}).get("race_small"), ir_meta.get("race_small"), kh_meta.get("race_small"), ir_ep.get("race_small"), 3)
        raw_cfg["stream_ttl"] = (
            overrides["stream_ttl"]
            if "stream_ttl" in overrides
            else _pick(ir_meta.get("stream_ttl"), kh_meta.get("stream_ttl"), ir_ep.get("stream_ttl"), (mrec or {}).get("stream_ttl"), 0)
        )
        raw_cfg["obfs"] = str(
            overrides["obfs"]
            if "obfs" in overrides
            else (_pick(ir_meta.get("obfs"), kh_meta.get("obfs"), ir_ep.get("obfs"), (mrec or {}).get("obfs"), "none") or "none")
        )
        raw_cfg["ecmp_guard"] = (
            overrides["ecmp_guard"]
            if "ecmp_guard" in overrides
            else _pick(ir_meta.get("ecmp_guard"), kh_meta.get("ecmp_guard"), ir_ep.get("ecmp_guard"), (mrec or {}).get("ecmp_guard"), 1)
        )
        raw_cfg["psk"] = str(_pick(ir_meta.get("psk"), kh_meta.get("psk"), f"xfwd-{secrets.token_hex(8)}"))
    elif proto == "udp_rotate":
        raw_cfg["rotate_bytes"] = _pick(overrides.get("rotate_bytes"), (mrec or {}).get("rotate_bytes"), ir_meta.get("rotate_bytes"), kh_meta.get("rotate_bytes"), ir_ep.get("rotate_bytes"), 16384)
        raw_cfg["rotate_pkts"] = _pick(overrides.get("rotate_pkts"), (mrec or {}).get("rotate_pkts"), ir_meta.get("rotate_pkts"), kh_meta.get("rotate_pkts"), ir_ep.get("rotate_pkts"), 20)
        raw_cfg["rotate_ms"] = _pick(overrides.get("rotate_ms"), (mrec or {}).get("rotate_ms"), ir_meta.get("rotate_ms"), kh_meta.get("rotate_ms"), ir_ep.get("rotate_ms"), 1500)
        raw_cfg["race_small"] = _pick(overrides.get("race_small"), (mrec or {}).get("race_small"), ir_meta.get("race_small"), kh_meta.get("race_small"), ir_ep.get("race_small"), 2)
        raw_cfg["obfs"] = str(overrides["obfs"] if "obfs" in overrides else (_pick(ir_meta.get("obfs"), kh_meta.get("obfs"), ir_ep.get("obfs"), (mrec or {}).get("obfs"), "xor") or "xor"))
        raw_cfg["psk"] = str(_pick(ir_meta.get("psk"), kh_meta.get("psk"), f"xfwd-{secrets.token_hex(8)}"))
    elif proto == "backhaul":
        raw_cfg["encapsulation"] = str(overrides.get("encapsulation") or (mrec or {}).get("encapsulation") or ir_meta.get("encapsulation") or kh_meta.get("encapsulation") or ir_ep.get("encapsulation") or "ipx").lower()
        raw_cfg["ipx_profile"] = str(overrides.get("ipx_profile") or (mrec or {}).get("ipx_profile") or ir_meta.get("ipx_profile") or kh_meta.get("ipx_profile") or ir_ep.get("ipx_profile") or "udp").lower()
        raw_cfg["psk"] = str(_pick(ir_meta.get("psk"), kh_meta.get("psk"), f"xfwd-{secrets.token_hex(8)}"))
    elif proto == "bpf_tun":
        populate_bpftun_rebuild_cfg(raw_cfg, overrides, ir_meta, kh_meta, ir_ep, mrec, _pick)
    elif proto == "none_tun":
        populate_nonetun_rebuild_cfg(raw_cfg, overrides, ir_meta, kh_meta, ir_ep, mrec, _pick)
    elif proto == "dagger_dcpi":
        raw_cfg["ipx_mode"] = str(overrides.get("ipx_mode") or (mrec or {}).get("ipx_mode") or ir_meta.get("ipx_mode") or kh_meta.get("ipx_mode") or ir_ep.get("ipx_mode") or "icmp").lower()
        if "dcpi_mode" in overrides:
            raw_cfg["dcpi_mode"] = bool(overrides["dcpi_mode"])
        else:
            raw_d = _pick((mrec or {}).get("dcpi_mode"), ir_meta.get("dcpi_mode"), ir_ep.get("dcpi_mode"), True)
            raw_cfg["dcpi_mode"] = raw_d if isinstance(raw_d, bool) else str(raw_d).lower() in ("1", "true", "yes")
        if "iran_public_ipv6" in overrides:
            raw_cfg["iran_public_ipv6"] = str(overrides["iran_public_ipv6"] or "").strip()
        else:
            raw_cfg["iran_public_ipv6"] = str(_pick(ir_meta.get("local_v6"), ir_ep.get("local_v6"), kh_meta.get("remote_v6"), kh_ep.get("remote_v6"), (mrec or {}).get("iran_public_ipv6"), "") or "")
        if "kharej_public_ipv6" in overrides:
            raw_cfg["kharej_public_ipv6"] = str(overrides["kharej_public_ipv6"] or "").strip()
        else:
            raw_cfg["kharej_public_ipv6"] = str(_pick(kh_meta.get("local_v6"), kh_ep.get("local_v6"), ir_meta.get("remote_v6"), ir_ep.get("remote_v6"), (mrec or {}).get("kharej_public_ipv6"), "") or "")
        raw_cfg["psk"] = str(_pick(ir_meta.get("psk"), kh_meta.get("psk"), f"xfwd-{secrets.token_hex(12)}"))
        if overrides.get("binary_url"):
            raw_cfg["binary_url"] = str(overrides["binary_url"])
    elif proto == "xhttp_split":
        raw_cfg["public_port"] = _pick(overrides.get("public_port"), (mrec or {}).get("public_port"), ir_meta.get("public_port"), ir_ep.get("public_port"), 443)
        raw_cfg["download_port"] = _pick(overrides.get("download_port"), (mrec or {}).get("download_port"), kh_meta.get("download_port"), ir_meta.get("download_port"), kh_ep.get("download_port"), ir_ep.get("download_port"), 8445)
        raw_cfg["max_age"] = overrides["max_age"] if "max_age" in overrides else _pick((mrec or {}).get("max_age"), ir_meta.get("max_age"), ir_ep.get("max_age"), 60)
        raw_cfg["max_streams"] = overrides["max_streams"] if "max_streams" in overrides else _pick((mrec or {}).get("max_streams"), ir_meta.get("max_streams"), ir_ep.get("max_streams"), 0)
        if "prewarm" in overrides:
            raw_cfg["prewarm"] = bool(overrides["prewarm"])
        else:
            raw_pre = _pick((mrec or {}).get("prewarm"), ir_meta.get("prewarm"), ir_ep.get("prewarm"), True)
            raw_cfg["prewarm"] = raw_pre if isinstance(raw_pre, bool) else str(raw_pre).lower() in ("1", "true", "yes")
        for xsk, default_v in (
            ("direction", "direct"),
            ("security_mode", "tls"),
            ("upload_domain", ""), ("download_domain", ""), ("download_tls_name", ""),
            ("route_path", "/xhttp"), ("inbound_target", "127.0.0.1:19101"),
            ("front_cidrs", ""), ("cert_file", ""), ("key_file", ""),
        ):
            if xsk in overrides:
                raw_cfg[xsk] = overrides[xsk]
            else:
                raw_cfg[xsk] = str(_pick((mrec or {}).get(xsk), ir_meta.get(xsk), kh_meta.get(xsk), ir_ep.get(xsk), kh_ep.get(xsk), default_v) or default_v)

    ok_val, err_val, clean_val = validate_create_tunnel_payload(raw_cfg)
    if not ok_val:
        return False, err_val, {}
    if runner is None and proto == "xhttp_split":
        conflict_err = check_xhttp_local_port_conflicts(
            clean_val, exclude_tunnel_id=iran_tid, tunnels_path_override=tunnels_path_override,
        )
        if conflict_err:
            return False, conflict_err, {}
    return True, "", clean_val


def _execute_rebuild_tunnel(
    payload: Dict[str, Any],
    spec: Dict[str, Any],
    local_dir: str,
    *,
    job_id: Optional[str] = None,
    nodes_path_override: Optional[str] = None,
    tunnels_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
    port_prober: Optional[Callable[..., Optional[int]]] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Atomically tears down both tunnel endpoints and redeploys from scratch with preserved/updated settings."""
    proto = spec["protocol"]
    targets = spec["targets"]
    pair_id = spec["pair_id"]
    if len(targets) < 2:
        return False, "Rebuild requires both Iran and Kharej tunnel endpoints to be registered and paired.", {}

    if job_id:
        _update_job(job_id, step="inspect", log="Inspecting live tunnel parameters across both endpoints...")
    ok_cfg, err_cfg, clean_cfg = _collect_rebuild_cfg(
        payload, targets, proto, pair_id, spec.get("overrides", {}),
        nodes_path_override=nodes_path_override, tunnels_path_override=tunnels_path_override,
        ssh_dir_override=ssh_dir_override, runner=runner,
    )
    if not ok_cfg:
        return False, err_cfg, {}

    if job_id:
        _update_job(job_id, step="teardown", log="Removing previous tunnel instance from Iran and Kharej...")
    un_errs, _ = _run_tunnel_targets(
        targets, proto, "uninstall", local_dir,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )
    if un_errs:
        return False, f"Failed to clean up existing tunnel before rebuild: {'; '.join(un_errs)}", {}

    if pair_id:
        affected_nids = sorted({nid for nid, _ in targets if nid})
        with _TUNNELS_LOCK:
            managed = [m for m in load_managed_tunnels(tunnels_path_override) if m.get("pair_id") != pair_id]
            save_managed_tunnels(managed, tunnels_path_override, affected_node_ids=affected_nids)

    return deploy_tunnel_pair_sync(
        clean_cfg,
        job_id=job_id,
        nodes_path_override=nodes_path_override,
        tunnels_path_override=tunnels_path_override,
        ssh_dir_override=ssh_dir_override,
        runner=runner,
        port_prober=port_prober,
        is_rebuild=True,
    )


def _parse_tunnel_action_spec(payload: Any) -> Tuple[bool, str, Dict[str, Any]]:
    """Validates and normalizes a tunnel lifecycle action payload."""
    if not isinstance(payload, dict):
        return False, "Payload must be a JSON object", {}
    action = str(payload.get("action", "") or "").strip().lower()
    if action not in ("start", "stop", "restart", "optimize", "upgrade", "rebuild", "recreate", "delete", "uninstall"):
        return False, f"Unsupported tunnel action '{action}'", {}
    cli_action = (
        "uninstall" if action == "delete"
        else ("optimize" if action == "upgrade" else ("rebuild" if action == "recreate" else action))
    )

    proto = str(payload.get("protocol", "") or "").strip()
    if proto not in TUNNEL_PROTOCOLS:
        return False, f"Unsupported protocol '{proto}'", {}

    targets: List[Tuple[str, int]] = []
    seen_targets = set()

    def _append_target(raw_nid: Any, raw_tid: Any, label: str) -> Optional[str]:
        if not isinstance(raw_nid, str) or not raw_nid.strip() or len(raw_nid.strip()) > 64:
            return f"Invalid {label} node ID"
        if isinstance(raw_tid, bool):
            return f"Invalid {label} tunnel endpoint ID (must be 1-254)"
        try:
            tid = int(raw_tid)
            if not (1 <= tid <= 254):
                raise ValueError()
        except (TypeError, ValueError):
            return f"Invalid {label} tunnel endpoint ID (must be 1-254)"
        pair = (raw_nid.strip(), tid)
        if pair not in seen_targets:
            seen_targets.add(pair)
            targets.append(pair)
        return None

    for side in ("iran", "kharej"):
        ep = payload.get(side)
        if isinstance(ep, dict) and ep.get("node_id") is not None and ep.get("id") is not None:
            err_ep = _append_target(ep.get("node_id"), ep.get("id"), side)
            if err_ep:
                return False, err_ep, {}
    if not targets and payload.get("node_id") is not None and payload.get("id") is not None:
        err_single = _append_target(payload.get("node_id"), payload.get("id"), "tunnel")
        if err_single:
            return False, err_single, {}
    if not targets:
        return False, "At least one tunnel endpoint is required", {}

    overrides: Dict[str, Any] = {}
    if cli_action == "rebuild":
        if len(targets) < 2:
            return False, "Rebuild requires both Iran and Kharej tunnel endpoints to be registered and paired.", {}
        if payload.get("encap") not in (None, ""):
            ev = payload.get("encap")
            if isinstance(ev, bool) or str(ev).strip().lower() not in ("yes", "no"):
                return False, "Rebuild encap override must be 'yes' or 'no'", {}
            overrides["encap"] = str(ev).strip().lower()
        if payload.get("direction") not in (None, ""):
            dv = payload.get("direction")
            if isinstance(dv, bool) or str(dv).strip().lower() not in ("direct", "reverse"):
                return False, "Rebuild direction override must be 'direct' or 'reverse'", {}
            overrides["direction"] = str(dv).strip().lower()
        if payload.get("encapsulation") not in (None, ""):
            ev_bh = payload.get("encapsulation")
            if isinstance(ev_bh, bool) or str(ev_bh).strip().lower() not in ("ipx", "tcp"):
                return False, "Rebuild encapsulation override must be 'ipx' or 'tcp'", {}
            overrides["encapsulation"] = str(ev_bh).strip().lower()
        if payload.get("ipx_profile") not in (None, ""):
            ip_bh = payload.get("ipx_profile")
            if isinstance(ip_bh, bool) or str(ip_bh).strip().lower() not in ("udp", "tcp", "icmp", "ipip", "gre", "bip"):
                return False, "Rebuild ipx_profile override must be udp, tcp, icmp, ipip, gre, or bip", {}
            overrides["ipx_profile"] = str(ip_bh).strip().lower()
        if payload.get("ipx_mode") not in (None, ""):
            im_v = payload.get("ipx_mode")
            if isinstance(im_v, bool) or str(im_v).strip().lower() not in ("icmp", "gre", "proto58", "ipip", "udp", "tcp", "bip"):
                return False, "Rebuild ipx_mode override must be icmp, gre, proto58, ipip, udp, tcp, or bip", {}
            overrides["ipx_mode"] = str(im_v).strip().lower()
        if "dcpi_mode" in payload and payload.get("dcpi_mode") is not None:
            overrides["dcpi_mode"] = bool(payload["dcpi_mode"]) if isinstance(payload["dcpi_mode"], bool) else str(payload["dcpi_mode"]).lower() in ("1", "true", "yes")
        if payload.get("binary_url") not in (None, ""):
            bu_v = str(payload.get("binary_url")).strip()
            if not _is_valid_https_binary_url(bu_v):
                return False, "Rebuild binary_url override must be a valid HTTPS Linux URL (not .exe)", {}
            overrides["binary_url"] = bu_v
        for v6k in ("iran_public_ipv6", "kharej_public_ipv6"):
            if v6k in payload and payload.get(v6k) is not None:
                if not isinstance(payload[v6k], str):
                    return False, f"Rebuild {v6k} override must be a string", {}
                overrides[v6k] = payload[v6k].strip()
        for ik in ("mtu", "port", "local_port", "remote_port", "port_span", "streams", "race", "race_small", "stream_ttl", "public_port", "download_port", "max_age", "max_streams", "health_port"):
            if payload.get(ik) not in (None, ""):
                if isinstance(payload.get(ik), bool):
                    return False, f"Rebuild {ik} override must be an integer", {}
                try:
                    overrides[ik] = int(payload[ik])
                except (TypeError, ValueError):
                    return False, f"Rebuild {ik} override must be an integer", {}
        if "encrypt" in payload and payload.get("encrypt") is not None:
            overrides["encrypt"] = bool(payload["encrypt"]) if isinstance(payload["encrypt"], bool) else str(payload["encrypt"]).lower() in ("1", "true", "yes")
        if "prewarm" in payload and payload.get("prewarm") is not None:
            overrides["prewarm"] = bool(payload["prewarm"]) if isinstance(payload["prewarm"], bool) else str(payload["prewarm"]).lower() in ("1", "true", "yes")
        for xsk in ("security_mode", "upload_domain", "download_domain", "download_tls_name", "route_path", "inbound_target", "front_cidrs", "cert_file", "key_file"):
            if xsk in payload and payload[xsk] is not None:
                if not isinstance(payload[xsk], str):
                    return False, f"Rebuild {xsk} override must be a string", {}
                overrides[xsk] = payload[xsk].strip()
        if payload.get("obfs") not in (None, ""):
            ov_obfs = str(payload["obfs"]).strip().lower()
            if isinstance(payload.get("obfs"), bool) or ov_obfs not in ("none", "xor"):
                return False, "Rebuild obfs override must be 'none' or 'xor'", {}
            overrides["obfs"] = ov_obfs
        if payload.get("ecmp_guard") not in (None, ""):
            eg_v = payload["ecmp_guard"]
            if isinstance(eg_v, bool):
                overrides["ecmp_guard"] = 1 if eg_v else 0
            else:
                try:
                    overrides["ecmp_guard"] = 1 if int(eg_v) != 0 else 0
                except (TypeError, ValueError):
                    return False, "Rebuild ecmp_guard override must be 0 or 1", {}
        for sk in ("local_spoof", "remote_spoof"):
            if sk in payload and payload[sk] is not None:
                if not isinstance(payload[sk], str):
                    return False, f"Rebuild {sk} override must be a string", {}
                overrides[sk] = payload[sk].strip()
        if "half_spoof" in payload:
            overrides["half_spoof"] = bool(payload.get("half_spoof"))
        if "auto_probe_ports" in payload:
            overrides["auto_probe_ports"] = bool(payload.get("auto_probe_ports"))

    return True, "", {
        "action": action,
        "cli_action": cli_action,
        "protocol": proto,
        "targets": targets,
        "pair_id": str(payload.get("pair_id", "") or "").strip(),
        "overrides": overrides,
    }


def _execute_single_tunnel_endpoint(
    nid: str,
    tid: int,
    proto: str,
    cli_action: str,
    local_dir: str,
    *,
    encap: Optional[str] = None,
    ike_port: Optional[int] = None,
    local_port: Optional[int] = None,
    remote_port: Optional[int] = None,
    skip_sync: bool = False,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Dict[str, Any]:
    """Stages scripts when required and runs the lifecycle action on one tunnel endpoint."""
    meta = TUNNEL_PROTOCOLS[proto]
    script_path = _resolve_node_script_path(nid, proto)
    if not skip_sync and nid != PRIMARY_NODE_ID and runner is None:
        # Always re-stage scripts on optimize/uninstall so remote nodes never run stale or interactive scripts
        need_sync = cli_action in ("optimize", "uninstall")
        if not need_sync:
            chk = run_node_command(
                nid, f"test -f {shlex.quote(script_path)}", timeout=10.0,
                nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override,
            )
            if not chk.get("ok"):
                # Do not waste 30s attempting tar-over-SSH if SSH connectivity/auth itself failed
                if chk.get("code") != "command_failed":
                    return chk
                need_sync = True
        if need_sync:
            sync_res = _sync_tunnel_stage_dir(
                nid, proto, local_dir,
                nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override,
            )
            if not sync_res.get("ok"):
                return sync_res
    action_timeout = 180.0 if (cli_action == "reconfigure" and proto in ("backhaul", "xhttp_split")) else 45.0
    return run_node_command(
        nid,
        build_lifecycle_command(
            script_path, cli_action, tid,
            encap=encap, ike_port=ike_port, local_port=local_port, remote_port=remote_port,
        ),
        timeout=action_timeout,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )


def _run_tunnel_targets(
    targets: List[Tuple[str, int]],
    proto: str,
    cli_action: str,
    local_dir: str,
    *,
    encap: Optional[str] = None,
    ike_port: Optional[int] = None,
    esp_ports_by_node: Optional[Dict[str, Tuple[int, int]]] = None,
    skip_sync: bool = False,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Tuple[List[str], Dict[str, Any]]:
    """Executes lifecycle command sequentially (1 target or ESP optimize Kharej->Iran) or in parallel."""
    per_target_res: Dict[int, Dict[str, Any]] = {}
    ports_map = esp_ports_by_node or {}
    if len(targets) == 1:
        nid, tid = targets[0]
        lp, rp = ports_map.get(nid, (None, None))
        per_target_res[0] = _execute_single_tunnel_endpoint(
            nid, tid, proto, cli_action, local_dir,
            encap=encap, ike_port=ike_port, local_port=lp, remote_port=rp, skip_sync=skip_sync,
            nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
        )
    elif cli_action == "optimize" and proto == "esp_direct" and len(targets) == 2:
        # Run responder (Kharej, idx 1) before initiator (Iran, idx 0) so port/encap changes converge before probing
        for i in (1, 0):
            nid, tid = targets[i]
            lp, rp = ports_map.get(nid, (None, None))
            per_target_res[i] = _execute_single_tunnel_endpoint(
                nid, tid, proto, cli_action, local_dir,
                encap=encap, ike_port=ike_port, local_port=lp, remote_port=rp, skip_sync=skip_sync,
                nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
            )
    else:
        res_lock = threading.Lock()

        def _worker(idx_t: int, target_nid: str, target_tid: int) -> None:
            lp, rp = ports_map.get(target_nid, (None, None))
            r = _execute_single_tunnel_endpoint(
                target_nid, target_tid, proto, cli_action, local_dir,
                encap=encap, ike_port=ike_port, local_port=lp, remote_port=rp, skip_sync=skip_sync,
                nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
            )
            with res_lock:
                per_target_res[idx_t] = r

        threads = [
            threading.Thread(target=_worker, args=(i, nid, tid), daemon=True)
            for i, (nid, tid) in enumerate(targets)
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=85.0)

    errors: List[str] = []
    results: Dict[str, Any] = {}
    for i, (nid, tid) in enumerate(targets):
        res = per_target_res.get(i) or {"ok": False, "code": "timeout", "error": "Endpoint execution timed out"}
        results[f"{nid}:{tid}"] = res
        if not res.get("ok"):
            errors.append(f"{nid} (#{tid}): {res.get('error', 'failed')}")
    return errors, results


def _update_managed_tunnel_fields(
    pair_id: str,
    updates: Dict[str, Any],
    tunnels_path_override: Optional[str] = None,
) -> None:
    if not pair_id or not updates:
        return
    with _TUNNELS_LOCK:
        managed = load_managed_tunnels(tunnels_path_override)
        changed = False
        affected_nids: Set[str] = set()
        for m in managed:
            if m.get("pair_id") == pair_id:
                m.update(updates)
                if m.get("iran_node_id"):
                    affected_nids.add(str(m["iran_node_id"]))
                if m.get("kharej_node_id"):
                    affected_nids.add(str(m["kharej_node_id"]))
                changed = True
        if changed:
            save_managed_tunnels(managed, tunnels_path_override, affected_node_ids=(sorted(affected_nids) or None))


def _collect_node_esp_endpoints(
    node_ids: List[str],
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Discovers ESP-Direct endpoints across unique node IDs in parallel."""
    unique_nids: List[str] = []
    for nid in node_ids:
        if nid and nid not in unique_nids:
            unique_nids.append(nid)
    by_node: Dict[str, List[Dict[str, Any]]] = {nid: [] for nid in unique_nids}
    if not unique_nids:
        return by_node

    lock = threading.Lock()

    def _probe(nid: str) -> None:
        try:
            res = discover_node_tunnels(
                nid, nid,
                nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
            )
            eps = [ep for ep in (res.get("tunnels") or []) if isinstance(ep, dict) and ep.get("protocol") == "esp_direct"] if res.get("ok") else []
            with lock:
                by_node[nid] = eps
        except Exception:
            pass

    if len(unique_nids) == 1:
        _probe(unique_nids[0])
    else:
        threads = [threading.Thread(target=_probe, args=(nid,), daemon=True) for nid in unique_nids]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=14.0)
    return by_node


def _resolve_esp_optimize_ike_port(
    targets: List[Tuple[str, int]],
    *,
    pair_id: str = "",
    nodes_path_override: Optional[str] = None,
    tunnels_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Tuple[Optional[int], Optional[str], List[Dict[str, Any]]]:
    """
    Detects IKEv2 port mismatches across both endpoints of an ESP-Direct pair and sibling
    ESP tunnels sharing either host, returning `(aligned_ike_port, note, sibling_pairs_to_align)`.
    """
    if len(targets) != 2:
        return None, None, []

    by_node = _collect_node_esp_endpoints(
        [nid for nid, _ in targets],
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )
    target_set = set(targets)
    this_eps: List[Dict[str, Any]] = []
    this_ports: List[int] = []
    siblings: List[Tuple[str, Dict[str, Any]]] = []
    for nid, eps in by_node.items():
        for ep in eps:
            try:
                ep_tid = int(ep.get("id") or 0)
                ep_port = int(ep.get("port") or 0)
            except (TypeError, ValueError):
                continue
            if not (1 <= ep_port <= 65535):
                continue
            if (nid, ep_tid) in target_set:
                this_eps.append(ep)
                this_ports.append(ep_port)
            else:
                siblings.append((nid, ep))

    sibling_ports = [int(ep["port"]) for _, ep in siblings]
    active_sibling_ports = [
        int(ep["port"]) for _, ep in siblings
        if ep.get("status") == "active" or ep.get("link_up")
    ]
    has_ep_mismatch = len(set(this_ports)) > 1
    has_sibling_conflict = bool(this_ports) and any(p not in this_ports for p in sibling_ports)
    if not has_ep_mismatch and not has_sibling_conflict:
        return None, None, []

    def _pick_canonical(ports: List[int]) -> int:
        counts: Dict[int, int] = {}
        for p in ports:
            counts[p] = counts.get(p, 0) + 1
        return sorted(counts.keys(), key=lambda p: (counts[p], 1 if p == 4501 else 0, p), reverse=True)[0]

    this_active = any(ep.get("status") == "active" or ep.get("link_up") for ep in this_eps)
    if (
        4501 in active_sibling_ports
        or (4501 in sibling_ports and not active_sibling_ports)
        or (4501 in this_ports and (this_active or not active_sibling_ports))
    ):
        target_port = 4501
    elif active_sibling_ports:
        target_port = _pick_canonical(active_sibling_ports)
    elif this_active and this_ports:
        target_port = _pick_canonical(this_ports)
    elif sibling_ports:
        target_port = _pick_canonical(sibling_ports)
    else:
        target_port = 4501

    align_port: Optional[int] = target_port if set(this_ports) != {target_port} else None
    managed = load_managed_tunnels(tunnels_path_override)
    sibling_pairs: List[Dict[str, Any]] = []
    seen_pair_ids = {pair_id} if pair_id else set()
    unmanaged_conflicts: List[str] = []

    for sib_nid, sib_ep in siblings:
        sib_port = int(sib_ep.get("port") or 0)
        if sib_port == target_port:
            continue
        sib_tid = int(sib_ep.get("id") or 0)
        matched_pair = next(
            (
                m for m in managed
                if m.get("protocol") == "esp_direct"
                and (
                    (m.get("iran_node_id") == sib_nid and int(m.get("tunnel_id") or 0) == sib_tid)
                    or (m.get("kharej_node_id") == sib_nid and int(m.get("kharej_tunnel_id") or m.get("tunnel_id") or 0) == sib_tid)
                )
            ),
            None,
        )
        if matched_pair and matched_pair.get("iran_node_id") and matched_pair.get("kharej_node_id"):
            mpid = str(matched_pair.get("pair_id") or "")
            if mpid not in seen_pair_ids:
                seen_pair_ids.add(mpid)
                sibling_pairs.append(matched_pair)
        else:
            iface = str(sib_ep.get("ifname") or f"esp{sib_tid}")
            peer_ip = str(sib_ep.get("remote_real") or sib_nid)
            unmanaged_conflicts.append(f"{iface} ({peer_ip}, port {sib_port})")

    notes: List[str] = []
    if align_port is not None:
        old_desc = "/".join(str(p) for p in sorted(set(this_ports))) or "legacy"
        notes.append(f"Aligned ESP-Direct IKEv2 port {old_desc} -> {align_port} on both endpoints to match sibling tunnel(s).")
    if unmanaged_conflicts:
        notes.append(
            f"Sibling tunnel(s) {', '.join(unmanaged_conflicts)} use a different port while strongSwan listens on {target_port}; run Optimize on those tunnel pair(s) to align them to {target_port}."
        )
    return align_port, (" ".join(notes) if notes else None), sibling_pairs


def _effective_esp_tun_loss(diags: List[Dict[str, Any]]) -> int:
    """Returns worst-case tunnel loss across converged (sa_installed=1) endpoints, falling back to all diags."""
    converged = [d["tun_loss"] for d in diags if d.get("sa_installed") == 1 and d.get("tun_loss") is not None]
    if converged:
        return max(converged)
    return max((d["tun_loss"] for d in diags if d.get("tun_loss") is not None), default=100)


def _maybe_auto_switch_esp_ike_port(
    targets: List[Tuple[str, int]],
    proto: str,
    cli_action: str,
    local_dir: str,
    results: Dict[str, Any],
    *,
    aligned_port: Optional[int] = None,
    pair_id: str = "",
    nodes_path_override: Optional[str] = None,
    tunnels_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Tuple[Dict[str, Any], Optional[int], Optional[str]]:
    """
    If `optimize` ran on IKEv2 port 500 without conflict and `XFWD_DIAG` shows SA failed to
    establish while WAN ICMP is clean, tests migrating both endpoints to port 4501.
    """
    if cli_action != "optimize" or proto != "esp_direct" or len(targets) != 2 or aligned_port is not None:
        return results, aligned_port, None
    diags = [d for d in (_parse_xfwd_diag(str(r.get("stdout", ""))) for r in results.values()) if d]
    if any(d.get("port_conflict") for d in diags):
        return results, aligned_port, "IKEv2 port conflict detected on endpoint(s); optimize both sides of the conflicting tunnel pair to align ports."
    blocked_500 = any(
        d.get("ike_port") == 500 and d.get("sa_installed") == 0 and d.get("wan_loss") is not None and d["wan_loss"] <= 3
        for d in diags
    )
    if not blocked_500:
        return results, aligned_port, None

    alt_errors, alt_results = _run_tunnel_targets(
        targets, proto, "optimize", local_dir, ike_port=4501, skip_sync=True,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )
    alt_diags = [d for d in (_parse_xfwd_diag(str(r.get("stdout", ""))) for r in alt_results.values()) if d]
    orig_loss = _effective_esp_tun_loss(diags)
    alt_loss = _effective_esp_tun_loss(alt_diags)
    alt_sa_ok = any(d.get("sa_installed") == 1 for d in alt_diags)
    if not alt_errors and alt_diags and (alt_sa_ok or alt_loss <= orig_loss - 5):
        _update_managed_tunnel_fields(pair_id, {"port": 4501}, tunnels_path_override)
        return alt_results, 4501, f"Auto-switched ESP-Direct IKEv2 port 500 -> 4501 (tunnel loss {orig_loss}% -> {alt_loss}%)."

    _run_tunnel_targets(
        targets, proto, "optimize", local_dir, ike_port=500, skip_sync=True,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )
    return results, aligned_port, None


def _maybe_auto_switch_esp_encap(
    targets: List[Tuple[str, int]],
    proto: str,
    cli_action: str,
    local_dir: str,
    results: Dict[str, Any],
    *,
    ike_port: Optional[int] = None,
    pair_id: str = "",
    nodes_path_override: Optional[str] = None,
    tunnels_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
    port_prober: Optional[Callable[..., Optional[int]]] = None,
) -> Tuple[Dict[str, Any], Optional[str]]:
    """
    When `optimize` runs cleanly on an ESP-Direct pair and `XFWD_DIAG` reports severe
    tunnel-only loss (`tun_loss >= 10%`, `wan_loss <= 3%`), tests switching both endpoints to
    the alternate `encap` (`yes` <-> `no`) and rolls back automatically if loss does not improve.
    """
    if cli_action != "optimize" or proto != "esp_direct" or len(targets) != 2:
        return results, None
    diags = [d for d in (_parse_xfwd_diag(str(r.get("stdout", ""))) for r in results.values()) if d]
    # If the converged endpoint (typically Iran running second) already has an installed SA and clean ping, keep current encap
    if any(d.get("sa_installed") == 1 and d.get("tun_loss") is not None and d["tun_loss"] <= 5 for d in diags):
        return results, None
    suggested = next(
        (d for d in diags if d.get("suggest_encap") in ("yes", "no") and d.get("sa_installed") != 0),
        None,
    ) or next((d for d in diags if d.get("suggest_encap") in ("yes", "no")), None)
    if not suggested:
        return results, None

    orig_encap = suggested.get("encap") if suggested.get("encap") in ("yes", "no") else ("yes" if suggested["suggest_encap"] == "no" else "no")
    alt_encap = suggested["suggest_encap"]
    orig_loss = _effective_esp_tun_loss(diags)

    esp_ports_by_node: Optional[Dict[str, Tuple[int, int]]] = None
    persisted_ports: Dict[str, Any] = {}
    if alt_encap == "yes" and (runner is None or port_prober is not None):
        iran_nid, iran_tid = targets[0]
        kharej_nid, _ = targets[1]
        nodes_by_id = {n["id"]: n for n in load_nodes_store(nodes_path_override)}
        if iran_nid == PRIMARY_NODE_ID and PRIMARY_NODE_ID not in nodes_by_id:
            try:
                nodes_by_id[PRIMARY_NODE_ID] = get_primary_node_record()
            except Exception:
                pass
        ir_node = nodes_by_id.get(iran_nid, {})
        kh_node = nodes_by_id.get(kharej_nid, {})
        iran_ip = _pick_node_public_ipv4(ir_node, ir_node.get("profile") or {})
        kharej_ip = _pick_node_public_ipv4(kh_node, kh_node.get("profile") or {})
        if _is_valid_ipv4(iran_ip) and _is_valid_ipv4(kharej_ip):
            ike_base = int(ike_port or suggested.get("ike_port") or 4501)
            iran_lp = 4500 if ike_base == 500 else (ike_base + 1 if ike_base < 65535 else 4502)
            picked_port, _ = _probe_clean_esp_remote_port(
                iran_nid, kharej_nid, iran_tid,
                {
                    "iran_public_ip": iran_ip,
                    "kharej_public_ip": kharej_ip,
                    "port": ike_base,
                    "local_port": iran_lp,
                },
                nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override,
                runner=runner, port_prober=port_prober,
            )
            esp_ports_by_node = {
                iran_nid: (iran_lp, picked_port),
                kharej_nid: (picked_port, iran_lp),
            }
            persisted_ports = {"local_port": iran_lp, "remote_port": picked_port}

    alt_errors, alt_results = _run_tunnel_targets(
        targets, proto, "optimize", local_dir,
        encap=alt_encap, ike_port=ike_port, esp_ports_by_node=esp_ports_by_node, skip_sync=True,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )
    alt_diags = [d for d in (_parse_xfwd_diag(str(r.get("stdout", ""))) for r in alt_results.values()) if d]
    alt_loss = _effective_esp_tun_loss(alt_diags)
    alt_sa_values = [d.get("sa_installed") for d in alt_diags if d.get("sa_installed") is not None]
    # Accept alt_encap if at least one endpoint established SA and converged loss dropped by >=5% (or no sa_installed telemetry)
    alt_sa_ok = (not alt_sa_values) or (1 in alt_sa_values)

    if not alt_errors and alt_diags and alt_sa_ok and alt_loss <= orig_loss - 5:
        _update_managed_tunnel_fields(pair_id, {"encap": alt_encap, **persisted_ports}, tunnels_path_override)
        return alt_results, f"Auto-switched ESP encap '{orig_encap}' -> '{alt_encap}' (tunnel loss {orig_loss}% -> {alt_loss}%)."

    _run_tunnel_targets(
        targets, proto, "optimize", local_dir, encap=orig_encap, ike_port=ike_port, skip_sync=True,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )
    return results, f"Kept ESP encap '{orig_encap}' (alternate '{alt_encap}' did not improve loss: {alt_loss}% vs {orig_loss}%)."


def execute_tunnel_action(
    payload: Dict[str, Any],
    *,
    job_id: Optional[str] = None,
    nodes_path_override: Optional[str] = None,
    tunnels_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
    port_prober: Optional[Callable[..., Optional[int]]] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Executes start, stop, restart, rebuild/recreate, optimize/upgrade, or delete on tunnel endpoints."""
    ok_spec, err_spec, spec = _parse_tunnel_action_spec(payload)
    if not ok_spec:
        return False, err_spec, {}

    cli_action = spec["cli_action"]
    proto = spec["protocol"]
    targets = spec["targets"]
    pair_id = spec["pair_id"]
    ok_dir, local_dir_or_err = _ensure_local_tunnel_dir(
        proto,
        node_ids=tuple(nid for nid, _ in targets),
        nodes_path_override=nodes_path_override,
    )
    if not ok_dir:
        return False, local_dir_or_err, {}
    local_dir = local_dir_or_err

    if cli_action == "rebuild":
        return _execute_rebuild_tunnel(
            payload,
            spec,
            local_dir,
            job_id=job_id,
            nodes_path_override=nodes_path_override,
            tunnels_path_override=tunnels_path_override,
            ssh_dir_override=ssh_dir_override,
            runner=runner,
            port_prober=port_prober,
        )

    aligned_port: Optional[int] = None
    port_note: Optional[str] = None
    sibling_pairs_to_align: List[Dict[str, Any]] = []
    if cli_action == "optimize" and proto == "esp_direct":
        aligned_port, port_note, sibling_pairs_to_align = _resolve_esp_optimize_ike_port(
            targets,
            pair_id=pair_id,
            nodes_path_override=nodes_path_override,
            tunnels_path_override=tunnels_path_override,
            ssh_dir_override=ssh_dir_override,
            runner=runner,
        )

    errors, results = _run_tunnel_targets(
        targets, proto, cli_action, local_dir, ike_port=aligned_port,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )

    if not errors and aligned_port is not None:
        _update_managed_tunnel_fields(pair_id, {"port": aligned_port}, tunnels_path_override)

    auto_note: Optional[str] = None
    if not errors:
        results, aligned_port, port_auto_note = _maybe_auto_switch_esp_ike_port(
            targets, proto, cli_action, local_dir, results,
            aligned_port=aligned_port, pair_id=pair_id,
            nodes_path_override=nodes_path_override, tunnels_path_override=tunnels_path_override,
            ssh_dir_override=ssh_dir_override, runner=runner,
        )
        if port_auto_note:
            port_note = f"{port_note} {port_auto_note}".strip() if port_note else port_auto_note
        results, auto_note = _maybe_auto_switch_esp_encap(
            targets, proto, cli_action, local_dir, results,
            ike_port=aligned_port, pair_id=pair_id,
            nodes_path_override=nodes_path_override, tunnels_path_override=tunnels_path_override,
            ssh_dir_override=ssh_dir_override, runner=runner, port_prober=port_prober,
        )
        if cli_action == "optimize" and proto == "esp_direct" and len(targets) == 2 and pair_id and not auto_note:
            final_diags = [d for d in (_parse_xfwd_diag(str(r.get("stdout", ""))) for r in results.values()) if d]
            encap_vals = {d.get("encap") for d in final_diags if d.get("encap") in ("yes", "no")}
            port_vals = {d.get("ike_port") for d in final_diags if isinstance(d.get("ike_port"), int)}
            sync_fields: Dict[str, Any] = {}
            if len(encap_vals) == 1:
                sync_fields["encap"] = next(iter(encap_vals))
            if len(port_vals) == 1:
                sync_fields["port"] = next(iter(port_vals))
            if sync_fields:
                _update_managed_tunnel_fields(pair_id, sync_fields, tunnels_path_override)
        if sibling_pairs_to_align:
            sib_port = aligned_port or 4501
            aligned_labels: List[str] = []
            failed_siblings: List[str] = []
            for sp in sibling_pairs_to_align:
                sp_targets = [
                    (str(sp["iran_node_id"]), int(sp["tunnel_id"])),
                    (str(sp["kharej_node_id"]), int(sp.get("kharej_tunnel_id") or sp["tunnel_id"])),
                ]
                sp_label = str(sp.get("label") or f"esp{sp['tunnel_id']}")
                sp_errs, _ = _run_tunnel_targets(
                    sp_targets, "esp_direct", "optimize", local_dir, ike_port=sib_port,
                    nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
                )
                if not sp_errs:
                    _update_managed_tunnel_fields(str(sp.get("pair_id") or ""), {"port": sib_port}, tunnels_path_override)
                    aligned_labels.append(sp_label)
                else:
                    failed_siblings.append(f"{sp_label}: {'; '.join(sp_errs)}")
            if aligned_labels:
                msg_sib = f"Also aligned managed sibling(s) {', '.join(aligned_labels)} to IKEv2 port {sib_port}."
                port_note = f"{port_note} {msg_sib}".strip() if port_note else msg_sib
            if failed_siblings:
                msg_fail = f"Failed to align sibling(s) to port {sib_port}: {' | '.join(failed_siblings)}."
                port_note = f"{port_note} {msg_fail}".strip() if port_note else msg_fail

    if not errors and not port_note and cli_action == "optimize" and proto == "esp_direct" and len(targets) == 1:
        diags = [d for d in (_parse_xfwd_diag(str(r.get("stdout", ""))) for r in results.values()) if d]
        if any(d.get("port_conflict") for d in diags):
            c_port = next((d["charon_port"] for d in diags if d.get("charon_port")), 4501)
            port_note = f"Endpoint IKEv2 port differs from active charon port ({c_port}); optimize the paired tunnel on both servers with '--ike-port {c_port}'."

    if cli_action == "uninstall":
        any_ok = any(isinstance(r, dict) and r.get("ok") for r in results.values())
        if not errors or any_ok:
            affected_nids = sorted({nid for nid, _ in targets if nid})
            if pair_id:
                with _TUNNELS_LOCK:
                    managed = [m for m in load_managed_tunnels(tunnels_path_override) if m.get("pair_id") != pair_id]
                    save_managed_tunnels(managed, tunnels_path_override, affected_node_ids=affected_nids)
            if tunnels_path_override is None:
                patch_discovery_cache_remove_tunnel(
                    pair_id=pair_id,
                    targets=[(nid, proto, tid) for nid, tid in targets],
                    protocol=proto,
                )

    if any(nid == PRIMARY_NODE_ID for nid, _ in targets):
        _invalidate_local_network_cache()

    extra: Dict[str, Any] = {"results": results}
    if auto_note:
        extra["auto_encap_note"] = auto_note
    if port_note:
        extra["auto_port_note"] = port_note
    return (False, "; ".join(errors), extra) if errors else (True, "", extra)


def start_tunnel_action_job(
    raw_payload: Dict[str, Any],
    *,
    nodes_path_override: Optional[str] = None,
    tunnels_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Queues an asynchronous tunnel lifecycle action job so slow SSH operations never block HTTP."""
    ok_spec, err_spec, spec = _parse_tunnel_action_spec(raw_payload)
    if not ok_spec:
        return False, err_spec, {}

    target_sig = ("action", spec["cli_action"], spec["protocol"], tuple(spec["targets"]))
    ok_q, err_q, job_id = _enqueue_tunnel_job(
        target_sig,
        spec["cli_action"],
        f"Running '{spec['action']}' on {len(spec['targets'])} endpoint(s)...",
    )
    if not ok_q:
        return False, "An action for this tunnel is already in progress.", {}

    def _run() -> None:
        try:
            ok_act, err_act, act_res = execute_tunnel_action(
                raw_payload,
                job_id=job_id,
                nodes_path_override=nodes_path_override,
                tunnels_path_override=tunnels_path_override,
                ssh_dir_override=ssh_dir_override,
                runner=runner,
            )
            if ok_act:
                affected_nids = sorted({nid for nid, _ in spec["targets"] if nid})
                invalidate_tunnel_discovery_cache(node_ids=affected_nids or None)
                if spec["cli_action"] == "uninstall" and tunnels_path_override is None:
                    patch_discovery_cache_remove_tunnel(
                        pair_id=spec["pair_id"],
                        targets=[(nid, spec["protocol"], tid) for nid, tid in spec["targets"]],
                        protocol=spec["protocol"],
                    )
                _update_job(job_id, status="succeeded", step="done", result=act_res, log=f"Action '{spec['action']}' completed")
            else:
                _update_job(job_id, status="failed", step="failed", error=err_act, result=act_res, log=f"ERROR: {err_act}")
        except Exception as exc:
            _update_job(job_id, status="failed", step="failed", error=str(exc), log=f"ERROR: {exc}")

    threading.Thread(target=_run, daemon=True).start()
    return True, "", {"job_id": job_id}


def _parse_ping_summary(stdout: str) -> Dict[str, Any]:
    loss_pct = 100.0
    avg_ms = None
    jitter_ms = None
    m_loss = re.search(r"(\d+(?:\.\d+)?)%\s+packet loss", stdout or "")
    if m_loss:
        loss_pct = float(m_loss.group(1))
    m_rtt = re.search(r"=\s*[\d.]+/([\d.]+)/[\d.]+/([\d.]+)\s*ms", stdout or "")
    if m_rtt:
        avg_ms = round(float(m_rtt.group(1)), 2)
        jitter_ms = round(float(m_rtt.group(2)), 2)
    return {"loss_pct": loss_pct, "avg_ms": avg_ms, "jitter_ms": jitter_ms}


def test_tunnel_end_to_end(
    spec: Dict[str, Any],
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Dict[str, Any]:
    """Runs control-plane, ICMP burst, and PMTU (DF) checks across available tunnel endpoints."""
    if not isinstance(spec, dict):
        return {"ok": False, "error": "Payload must be a JSON object"}
    proto = str(spec.get("protocol", "") or "").strip()
    if proto not in TUNNEL_PROTOCOLS:
        return {"ok": False, "error": f"Unsupported protocol '{proto}'"}
    meta = TUNNEL_PROTOCOLS[proto]

    checks: List[Dict[str, Any]] = []
    diagnosis: List[str] = []
    iran_ep = spec.get("iran") if isinstance(spec.get("iran"), dict) else None
    kharej_ep = spec.get("kharej") if isinstance(spec.get("kharej"), dict) else None

    for side_label, ep in (("Iran", iran_ep), ("Kharej", kharej_ep)):
        if not ep or not ep.get("node_id") or ep.get("id") is None:
            continue
        try:
            tid = int(ep["id"])
            mtu = int(ep.get("mtu") or meta["default_mtu"])
            raw_port = ep.get("port")
            port = int(0 if (raw_port in (None, "") and not meta["uses_port"]) else (raw_port if raw_port not in (None, "") else meta["default_port"]))
        except (TypeError, ValueError):
            return {"ok": False, "error": f"Invalid numeric parameter in {side_label} endpoint"}
        min_test_mtu = min(1000, int(meta.get("min_mtu", 1000)))
        is_portless_kernel = proto in ("gre_fou", "ipip_fou") and (
            str(ep.get("carrier") or ("direct" if str(ep.get("encap", "")).lower() == "no" else "fou")).strip().lower() != "fou"
        )
        port_ok = (0 <= port <= 65535) if (proto == "dagger_dcpi" or is_portless_kernel or not meta["uses_port"]) else (1 <= port <= 65535)
        if not (1 <= tid <= 254) or not port_ok or not (min_test_mtu <= mtu <= 1500):
            return {"ok": False, "error": f"Out-of-range id/port/mtu in {side_label} endpoint"}

        nid = str(ep["node_id"])
        ifname = str(ep.get("ifname") or f"{meta['if_prefix']}{tid}")
        remote_tun = str(ep.get("remote_tun") or "").strip()
        if not _IFACE_REGEX.fullmatch(ifname):
            return {"ok": False, "error": f"Invalid interface name '{ifname}'"}

        svc_name = f"{meta['svc_prefix']}-{tid}.service"
        if proto == "xhttp_split":
            x_dir = str(ep.get("direction") or "direct").strip().lower()
            pub_port = int(ep.get("public_port") or 443)
            dl_port = int(ep.get("download_port") or 8445)
            listen_p = pub_port if side_label == "Iran" else ((dl_port or port) if x_dir == "reverse" else port)
            status_p = int(ep.get("status_port") or (19180 + tid))
            remote_real = str(ep.get("remote_real") or "").strip()
            cert_dir = f"/etc/xhttp-split/certs/xhttp-{tid}"
            mtls_cmd = ""
            dl_cmd = "echo DL_LISTEN=1\n"
            if side_label == "Kharej" and dl_port > 0:
                dl_cmd = f"ss -Htlpn 2>/dev/null | grep -Eq ':{dl_port}\\b' && echo DL_LISTEN=1 || echo DL_LISTEN=0\n"
            if x_dir == "reverse":
                if side_label == "Iran":
                    mtls_cmd = (
                        f"ss -Htlpn 2>/dev/null | grep -Eq ':{port}\\b' "
                        f"&& python3 -c \"import json,urllib.request; d=json.loads(urllib.request.urlopen('http://127.0.0.1:{status_p}/status',timeout=2).read().decode()); print('MTLS_OK=' + ('1' if d.get('peer_ok') else '0'))\" 2>/dev/null "
                        f"|| echo MTLS_OK=0\n"
                    )
                else:
                    mtls_cmd = "echo MTLS_OK=1\n"
            elif side_label == "Iran" and _is_valid_ipv4(remote_real):
                mtls_cmd = (
                    f"curl -sf --max-time 4 --cacert {shlex.quote(cert_dir + '/link-ca.pem')} "
                    f"--cert {shlex.quote(cert_dir + '/link-cert.pem')} --key {shlex.quote(cert_dir + '/link-key.pem')} "
                    f"--resolve {shlex.quote(f'xhttp-exit.internal:{port}:{remote_real}')} "
                    f"-o /dev/null -w 'MTLS_OK=1 MTLS_MS=%{{time_total}}\n' "
                    f"{shlex.quote(f'https://xhttp-exit.internal:{port}/_xfwd_health')} 2>/dev/null || echo 'MTLS_OK=0 MTLS_MS=0'\n"
                )
            else:
                mtls_cmd = "echo MTLS_OK=1\n"
            probe_script = (
                f"SVC=$(systemctl is-active {shlex.quote(svc_name)} 2>/dev/null || echo inactive)\n"
                f"echo SVC=$SVC\n"
                f"ss -Htlpn 2>/dev/null | grep -Eq ':{listen_p}\\b' && echo LISTEN=1 || echo LISTEN=0\n"
                f"{dl_cmd}"
                f"curl -sf --max-time 2 http://127.0.0.1:{status_p}/status >/dev/null 2>&1 && echo STATUS_OK=1 || echo STATUS_OK=0\n"
                f"{mtls_cmd}"
            )
            res = run_node_command(nid, probe_script, timeout=15.0, nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner)
            if not res.get("ok") and not res.get("stdout"):
                checks.append({"side": side_label, "node_id": nid, "ok": False, "error": res.get("error", "SSH probe failed")})
                diagnosis.append(f"{side_label} node unreachable over SSH: {res.get('error')}")
                continue
            kv = {k.strip(): v.strip() for line in (res.get("stdout", "")).splitlines() for tok in line.split() if "=" in tok for k, v in [tok.split("=", 1)]}
            svc_ok = kv.get("SVC") == "active"
            listen_ok = kv.get("LISTEN") == "1"
            dl_listen_ok = kv.get("DL_LISTEN", "1") == "1"
            status_ok = kv.get("STATUS_OK") == "1"
            mtls_ok = kv.get("MTLS_OK") == "1"
            lat_ms = None
            try:
                if kv.get("MTLS_MS") and float(kv["MTLS_MS"]) > 0:
                    lat_ms = round(float(kv["MTLS_MS"]) * 1000.0, 2)
            except (TypeError, ValueError):
                lat_ms = None
            if svc_ok and not listen_ok:
                diagnosis.append(f"{side_label}: xhttp-split service active but TCP/{listen_p} is not listening.")
            if side_label == "Kharej" and svc_ok and not dl_listen_ok:
                diagnosis.append(f"Kharej: xhttp-split public download listener TCP/{dl_port} is not listening.")
            if side_label == "Iran" and svc_ok and listen_ok and not mtls_ok:
                diagnosis.append(f"Iran: mTLS HTTP/2 backhaul probe to Kharej TCP/{port} failed — verify firewall port {port} and link certificates.")
            checks.append({
                "side": side_label, "node_id": nid, "ifname": ifname, "remote_tun": remote_tun,
                "service_active": svc_ok, "link_up": listen_ok and dl_listen_ok, "protocol_ready": status_ok and mtls_ok,
                "pmtu_ok": True, "mtu": mtu, "latency_ms": lat_ms, "jitter_ms": None,
                "loss_pct": 0.0 if (svc_ok and listen_ok and dl_listen_ok and mtls_ok) else 100.0,
                "ok": svc_ok and listen_ok and dl_listen_ok and status_ok and mtls_ok,
            })
            continue

        eff_carrier = "fou"
        if proto == "esp_direct":
            extra_cmd = f"swanctl --list-sas --ike {shlex.quote(f'esp-tun-{tid}')} 2>/dev/null | grep -q INSTALLED && echo SA_UP=1 || echo SA_UP=0"
        elif proto in ("gre_fou", "ipip_fou"):
            eff_carrier = str(ep.get("carrier") or ("direct" if str(ep.get("encap", "")).lower() == "no" else "fou")).strip().lower()
            prefix_tbl = "fw_gre" if proto == "gre_fou" else "fw_ipip"
            default_sit = f"sit-{'gre' if proto == 'gre_fou' else 'ipip'}{tid}"
            raw_sit = str(ep.get("sit_if") or default_sit).strip()
            sit_if = raw_sit if _IFACE_REGEX.fullmatch(raw_sit) else default_sit
            if eff_carrier == "fou":
                extra_cmd = f"ip fou show 2>/dev/null | awk -v p={port} '$2 == p {{ok=1}} END{{exit !ok}}' && echo FOU_UP=1 || echo FOU_UP=0"
            elif eff_carrier == "6to4":
                extra_cmd = (
                    f"ip link show dev {shlex.quote(sit_if)} 2>/dev/null | grep -q UP && echo SIT_UP=1 || echo SIT_UP=0\n"
                    f"(nft list table inet {shlex.quote(f'{prefix_tbl}_{tid}')} >/dev/null 2>&1 || nft list table ip {shlex.quote(f'{prefix_tbl}_{tid}')} >/dev/null 2>&1) && echo NFT_UP=1 || echo NFT_UP=0"
                )
            else:
                extra_cmd = f"(nft list table inet {shlex.quote(f'{prefix_tbl}_{tid}')} >/dev/null 2>&1 || nft list table ip {shlex.quote(f'{prefix_tbl}_{tid}')} >/dev/null 2>&1) && echo NFT_UP=1 || echo NFT_UP=0"
        elif proto == "udp_rotate":
            extra_cmd = f"ss -Hunp 2>/dev/null | grep -q udptun && echo UDP_UP=1 || echo UDP_UP=0"
        elif proto == "bpf_tun":
            eff_carrier = str(ep.get("carrier") or "esp-slim").strip().lower()
            extra_cmd = build_bpftun_diag_command(ifname, str(ep.get("if_wan") or ""), tid, eff_carrier, port)
        elif proto == "backhaul":
            extra_cmd = "pgrep -x backhaul >/dev/null 2>&1 && echo BH_UP=1 || echo BH_UP=0"
        elif proto == "dagger_dcpi":
            dcpi_mode = str(ep.get("ipx_mode") or "icmp").strip().lower()
            extra_cmd = "pgrep -x daggercore >/dev/null 2>&1 && echo DCPI_UP=1 || echo DCPI_UP=0"
            if dcpi_mode == "gre":
                extra_cmd += f"\nnft list table ip {shlex.quote(f'xfwd_dcpi_{tid}')} >/dev/null 2>&1 && echo DCPI_NFT=1 || echo DCPI_NFT=0"
        elif proto == "none_tun":
            extra_cmd = build_nonetun_diag_command()
        else:
            extra_cmd = f"ss -Htn state established '( sport = :{port} or dport = :{port} )' 2>/dev/null | grep -q . && echo TCP_ESTAB=1 || echo TCP_ESTAB=0"

        pmtu_payload = max(256, mtu - 28)
        ping_cmd = f"ping -c 6 -i 0.2 -W 1 -I {shlex.quote(ifname)} {shlex.quote(remote_tun)} 2>&1" if _is_valid_ipv4(remote_tun) else "echo NO_TARGET"
        pmtu_cmd = f"ping -c 2 -M do -s {pmtu_payload} -W 1 -I {shlex.quote(ifname)} {shlex.quote(remote_tun)} >/dev/null 2>&1 && echo PMTU_OK=1 || echo PMTU_OK=0" if _is_valid_ipv4(remote_tun) else "echo PMTU_OK=0"

        probe_script = (
            f"SVC=$(systemctl is-active {shlex.quote(svc_name)} 2>/dev/null || echo inactive)\n"
            f"echo SVC=$SVC\n"
            f"ip link show dev {shlex.quote(ifname)} 2>/dev/null | grep -q UP && echo LINK=1 || echo LINK=0\n"
            f"{extra_cmd}\n{pmtu_cmd}\necho ---PING---\n{ping_cmd}\n"
        )
        res = run_node_command(nid, probe_script, timeout=15.0, nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner)
        if not res.get("ok") and not res.get("stdout"):
            checks.append({"side": side_label, "node_id": nid, "ok": False, "error": res.get("error", "SSH probe failed")})
            diagnosis.append(f"{side_label} node unreachable over SSH: {res.get('error')}")
            continue

        head, _, ping_out = (res.get("stdout", "")).partition("---PING---")
        kv = {k.strip(): v.strip() for line in head.splitlines() if "=" in line for k, v in [line.split("=", 1)]}
        ping_stats = _parse_ping_summary(ping_out) if _is_valid_ipv4(remote_tun) else {"loss_pct": 100.0, "avg_ms": None, "jitter_ms": None}
        svc_ok, link_ok, pmtu_ok = kv.get("SVC") == "active", kv.get("LINK") == "1", kv.get("PMTU_OK") == "1"

        proto_ok = True
        if proto == "esp_direct":
            proto_ok = kv.get("SA_UP") == "1"
            if svc_ok and not proto_ok:
                nat_t = 4500 if port == 500 else (4502 if port >= 65535 else port + 1)
                diagnosis.append(f"{side_label}: IKEv2/ESP SA not established — ensure UDP {port}/{nat_t} or IP Proto 50 (ESP) are open between both servers.")
        elif proto in ("gre_fou", "ipip_fou"):
            if eff_carrier == "fou":
                proto_ok = kv.get("FOU_UP") == "1"
                if svc_ok and not proto_ok:
                    diagnosis.append(f"{side_label}: Kernel FOU listener on UDP/{port} is missing.")
                elif svc_ok and ping_stats["loss_pct"] == 100.0:
                    diagnosis.append(f"{side_label}: FOU listener active but peer unreachable — verify UDP/{port} firewall & matching GRE/IPIP settings.")
            elif eff_carrier == "6to4":
                sit_ok = kv.get("SIT_UP") == "1"
                nft_ok = kv.get("NFT_UP", "1") == "1"
                proto_ok = sit_ok and nft_ok
                if svc_ok and not sit_ok:
                    diagnosis.append(f"{side_label}: 6to4 SIT underlay interface is down or missing (check IPv6 kernel support & IP Proto 41).")
                elif svc_ok and not nft_ok:
                    diagnosis.append(f"{side_label}: Kernel nftables table for 6to4 carrier is missing.")
                elif svc_ok and ping_stats["loss_pct"] == 100.0:
                    diagnosis.append(f"{side_label}: 6to4 tunnel active but peer unreachable — ensure IP Protocol 41 is permitted between both servers.")
            else:
                proto_ok = kv.get("NFT_UP") == "1"
                if svc_ok and not proto_ok:
                    diagnosis.append(f"{side_label}: Kernel nftables table for {eff_carrier} carrier is missing.")
                elif svc_ok and ping_stats["loss_pct"] == 100.0:
                    proto_hint = "IP Protocol 47/4" if eff_carrier == "direct" else "public IPv6 connectivity & ip6gre/ip6tnl"
                    diagnosis.append(f"{side_label}: {eff_carrier} carrier active but peer unreachable — verify {proto_hint} between both servers.")
        elif proto == "backhaul":
            proto_ok = kv.get("BH_UP") == "1"
            if svc_ok and not proto_ok:
                diagnosis.append(f"{side_label}: Backhaul core process is not running — check journalctl -u {svc_name}.")
            elif svc_ok and ping_stats["loss_pct"] == 100.0:
                diagnosis.append(f"{side_label}: Backhaul process active but peer unreachable — verify PSK, IPX profile/port {port}, and peer firewall.")
        elif proto == "dagger_dcpi":
            dcpi_mode = str(ep.get("ipx_mode") or "icmp").strip().lower()
            proc_ok = kv.get("DCPI_UP") == "1"
            nft_ok = (dcpi_mode != "gre") or (kv.get("DCPI_NFT", "1") == "1")
            proto_ok = proc_ok and nft_ok
            if svc_ok and not proc_ok:
                diagnosis.append(f"{side_label}: DaggerCore process is not running — check journalctl -u {svc_name}.")
            elif svc_ok and dcpi_mode == "gre" and not nft_ok:
                diagnosis.append(f"{side_label}: Isolated NFTables guard table ip xfwd_dcpi_{tid} is missing for dcpi/gre.")
            elif svc_ok and ping_stats["loss_pct"] == 100.0:
                mode_hint = f"{dcpi_mode} port {port}" if port > 0 else f"{dcpi_mode} mode"
                diagnosis.append(f"{side_label}: DaggerCore active but peer unreachable — verify PSK, {mode_hint}, and peer firewall.")
        elif proto == "none_tun":
            proto_ok = kv.get("NONETUN_UP") == "1"
            if svc_ok and (not proto_ok or ping_stats["loss_pct"] == 100.0):
                evaluate_nonetun_diag(head, side_label, port, svc_name, diagnosis)
        elif proto == "bpf_tun":
            proto_ok = evaluate_bpftun_diag(kv, svc_ok, side_label, eff_carrier, port, ping_stats, diagnosis)
        else:
            proto_ok = kv.get("TCP_ESTAB") == "1"
            if svc_ok and not proto_ok:
                diagnosis.append(f"{side_label}: No established TCP-TUN streams on TCP/{port} — check firewall, PSK match, and server listener.")

        if link_ok and ping_stats["loss_pct"] < 100.0 and not pmtu_ok:
            diagnosis.append(f"{side_label}: Tunnel responds to small pings, but DF MTU={mtu} test failed (risk of TCP blackhole). Lower tunnel MTU by 20-40 bytes.")

        checks.append({
            "side": side_label, "node_id": nid, "ifname": ifname, "remote_tun": remote_tun,
            "service_active": svc_ok, "link_up": link_ok, "protocol_ready": proto_ok, "pmtu_ok": pmtu_ok,
            "mtu": mtu, "latency_ms": ping_stats["avg_ms"], "jitter_ms": ping_stats["jitter_ms"],
            "loss_pct": ping_stats["loss_pct"], "ok": svc_ok and link_ok and proto_ok and (ping_stats["loss_pct"] < 50.0),
        })

    if not checks:
        return {"ok": False, "error": "At least one valid tunnel endpoint is required"}
    return {"ok": True, "healthy": all(c.get("ok") for c in checks), "protocol": proto, "checks": checks, "diagnosis": diagnosis}


def build_xhttp_split_client_profile(
    cfg: Dict[str, Any],
    user_uuid: str,
    remark: str = "XForwarder-XHTTP",
) -> Tuple[bool, str, Dict[str, Any]]:
    """Builds a VLESS/XHTTP URI and full Xray JSON client profile with downloadSettings split."""
    if not isinstance(cfg, dict):
        return False, "Configuration payload must be a JSON object", {}
    try:
        parsed_uuid = str(uuid.UUID(str(user_uuid or "").strip()))
    except ValueError:
        return False, "Invalid VLESS UUID format", {}

    raw_up_dom = str(cfg.get("upload_domain") or "").strip()
    raw_dl_dom = str(cfg.get("download_domain") or "").strip()
    iran_ip = str(cfg.get("iran_public_ip") or "").strip()
    kharej_ip = str(cfg.get("kharej_public_ip") or "").strip()
    upload_sni = str(cfg.get("upload_tls_name") or raw_up_dom or iran_ip).strip()
    if raw_up_dom and iran_ip and raw_up_dom != iran_ip and (
        (raw_dl_dom and raw_up_dom.lower() == raw_dl_dom.lower()) or raw_up_dom == kharej_ip
    ):
        # Single domain pointing to Kharej: dial Iran's IP directly while sending the domain SNI.
        upload_host = iran_ip
    else:
        upload_host = raw_up_dom or iran_ip
    if not upload_host:
        return False, "upload_domain (or Iran public IP) is required", {}
    try:
        upload_port = int(cfg.get("public_port") or 443)
        if not (1 <= upload_port <= 65535):
            raise ValueError()
    except (TypeError, ValueError):
        return False, "public_port must be between 1 and 65535", {}

    sec_mode = str(cfg.get("security_mode") or "").strip().lower()
    pbk = str(cfg.get("reality_public_key") or "").strip()
    if not sec_mode:
        sec_mode = "reality" if pbk else "tls"
    if sec_mode not in ("tls", "reality"):
        return False, "security_mode must be 'tls' or 'reality'", {}

    download_host = str(raw_dl_dom or kharej_ip or upload_host).strip()
    raw_dp = cfg.get("download_port")
    if raw_dp in (None, ""):
        download_port = 0 if sec_mode == "reality" else 8445
    elif isinstance(raw_dp, bool):
        return False, "download_port must be between 0 and 65535", {}
    else:
        try:
            download_port = int(raw_dp)
            if not (0 <= download_port <= 65535):
                raise ValueError()
        except (TypeError, ValueError):
            return False, "download_port must be between 0 and 65535", {}
    download_tls_name = str(cfg.get("download_tls_name") or download_host).strip()
    route_path = str(cfg.get("route_path") or "/xhttp").strip() or "/xhttp"
    if not route_path.startswith("/"):
        route_path = "/" + route_path
    clean_remark = str(remark or "XForwarder-XHTTP").strip()[:64] or "XForwarder-XHTTP"

    use_split = download_port > 0
    xhttp_mode = "stream-up" if use_split else "auto"

    if sec_mode == "reality":
        if not pbk or not _REALITY_PBK_REGEX.fullmatch(pbk):
            return False, "reality_public_key (pbk) must be a valid base64 X25519 key in reality mode", {}
        sid = str(cfg.get("reality_short_id") or "").strip()
        if sid and not _HEX_SID_REGEX.fullmatch(sid):
            return False, "reality_short_id (sid) must be hex characters (0-16 chars)", {}
        sni = str(cfg.get("reality_server_name") or cfg.get("download_tls_name") or "www.speedtest.net").strip()
        if not (_HOST_DOMAIN_REGEX.fullmatch(sni) or _is_valid_ipv4(sni)):
            return False, f"Invalid reality_server_name '{sni}'", {}
        reality_settings = {
            "serverName": sni,
            "fingerprint": "firefox",
            "publicKey": pbk,
            "shortId": sid,
        }
        xhttp_up_cfg: Dict[str, Any] = {"path": route_path, "mode": xhttp_mode}
        params_dict = {
            "encryption": "none",
            "security": "reality",
            "type": "xhttp",
            "mode": xhttp_mode,
            "sni": sni,
            "fp": "firefox",
            "pbk": pbk,
            "path": route_path,
        }
        if use_split:
            download_settings = {
                "address": download_host,
                "port": download_port,
                "network": "xhttp",
                "security": "reality",
                "realitySettings": dict(reality_settings),
                "xhttpSettings": {
                    "path": route_path,
                    "mode": "auto",
                },
            }
            extra_obj = {"downloadSettings": download_settings}
            xhttp_up_cfg["extra"] = extra_obj
            params_dict["extra"] = json.dumps(extra_obj, separators=(",", ":"))
        if sid:
            params_dict["sid"] = sid
        params = urllib.parse.urlencode(params_dict)
        uri = f"vless://{parsed_uuid}@{upload_host}:{upload_port}?{params}#{urllib.parse.quote(clean_remark)}"
        upload_stream_settings = {
            "network": "xhttp",
            "security": "reality",
            "realitySettings": reality_settings,
            "xhttpSettings": xhttp_up_cfg,
        }
    else:
        xhttp_up_cfg = {"path": route_path, "mode": xhttp_mode}
        params_dict = {
            "encryption": "none",
            "security": "tls",
            "type": "xhttp",
            "mode": xhttp_mode,
            "sni": upload_sni,
            "fp": "firefox",
            "alpn": "h2,http/1.1",
            "path": route_path,
        }
        if use_split:
            download_settings = {
                "address": download_host,
                "port": download_port,
                "network": "xhttp",
                "security": "tls",
                "tlsSettings": {
                    "serverName": download_tls_name,
                    "alpn": ["h2", "http/1.1"],
                    "fingerprint": "firefox",
                },
                "xhttpSettings": {
                    "path": route_path,
                    "mode": "auto",
                },
            }
            extra_obj = {"downloadSettings": download_settings}
            xhttp_up_cfg["extra"] = extra_obj
            params_dict["extra"] = json.dumps(extra_obj, separators=(",", ":"))
        params = urllib.parse.urlencode(params_dict)
        uri = f"vless://{parsed_uuid}@{upload_host}:{upload_port}?{params}#{urllib.parse.quote(clean_remark)}"
        upload_stream_settings = {
            "network": "xhttp",
            "security": "tls",
            "tlsSettings": {
                "serverName": upload_sni,
                "alpn": ["h2", "http/1.1"],
                "fingerprint": "firefox",
            },
            "xhttpSettings": xhttp_up_cfg,
        }

    json_profile = {
        "log": {"loglevel": "warning"},
        "inbounds": [
            {
                "tag": "socks-in",
                "listen": "127.0.0.1",
                "port": 10808,
                "protocol": "socks",
                "settings": {"udp": True},
            }
        ],
        "outbounds": [
            {
                "tag": "xhttp-split-out",
                "protocol": "vless",
                "settings": {
                    "vnext": [
                        {
                            "address": upload_host,
                            "port": upload_port,
                            "users": [{"id": parsed_uuid, "encryption": "none"}],
                        }
                    ]
                },
                "streamSettings": upload_stream_settings,
            }
        ],
    }
    return True, "", {"uri": uri, "json_profile": json_profile}
