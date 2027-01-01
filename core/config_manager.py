#!/usr/bin/env python3
"""
XForwarder - Configuration & State Manager
Provides centralized schema migrations, atomic persistence, validation, and import/export capabilities.
"""

import os
import sys
import json
import time
import tempfile
import re
import base64
import ipaddress
import socket
import subprocess
import threading
from urllib.parse import urlparse, unquote, quote
from typing import Dict, Any, Tuple, Optional, List, Set

try:
    from core.route_quality import (
        VALID_FAILOVER_POLICIES,
        DEFAULT_FAILOVER_PARAMS,
        validate_failover_policy_config,
        normalize_failover_policy_and_params,
    )
except ImportError:
    from route_quality import (
        VALID_FAILOVER_POLICIES,
        DEFAULT_FAILOVER_PARAMS,
        validate_failover_policy_config,
        normalize_failover_policy_and_params,
    )

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = "/etc/xforwarder/config.json"
LEGACY_CONFIG_PATH = "/etc/forward-manager/config.json"
LOCAL_CONFIG_PATH = os.path.join(BASE_DIR, "config", "config.json")
STATE_FILE_PATH = "/run/xforwarder/state.json"
LEGACY_STATE_FILE_PATH = "/run/forward-manager/state.json"

HOSTNAME_REGEX = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(\.[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*$")
IFACE_NAME_REGEX = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.\-]{0,14}$")
NFTABLES_TYPES = ("nftables", "nftables_dsr", "nftables_dsr_relay", "nftables_dsr_synack", "nftables_dsr_direct")
VALID_DEST_TYPES = ("haproxy", "nftables", "nftables_dsr", "nftables_dsr_relay", "nftables_dsr_synack", "nftables_dsr_direct", "nginx")
VALID_DSR_EXIT_ENGINES = ("haproxy", "kernel_tc")
VALID_DSR_EXIT_ENGINE_OVERRIDES = ("inherit", "haproxy", "kernel_tc")
LB_SUPPORTED_TYPES = ("nftables", "nginx")
VALID_LB_MODES_NFT = ("ip_hash", "round_robin", "random")
VALID_LB_MODES_NGINX = ("ip_hash", "least_conn", "round_robin", "random")
MAX_LB_TARGETS = 16
VALID_UPDATE_TRANSPORT_MODES = ("auto", "direct", "iface", "proxy", "mirror")
VALID_PROXY_SCHEMES = ("http", "https", "socks5", "socks5h", "socks4", "socks")
VALID_AUTO_UPDATE_INTERVALS = (1, 6, 12, 24)
DEFAULT_AUTO_UPDATE_INTERVAL_HOURS = 1
_UNSAFE_URL_CHARS = set(";`$\\\"'<>|&\r\n\t ")


def _has_unsafe_url_chars(val: str) -> bool:
    """Returns True if a URL/proxy string contains control chars or shell metacharacters."""
    return any(ord(c) < 32 or ord(c) == 127 or c in _UNSAFE_URL_CHARS for c in val)


def _parse_strict_bool(val: Any) -> Tuple[bool, Optional[bool]]:
    """Parses strict boolean values for API validation without accepting arbitrary strings/lists."""
    if isinstance(val, bool):
        return True, val
    if isinstance(val, int) and val in (0, 1):
        return True, bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True, True
        if low in ("false", "0", "no", "off"):
            return True, False
    return False, None


def _parse_auto_update_interval(val: Any) -> Tuple[bool, Optional[int]]:
    """Validates auto_update_interval_hours against allowed choices while rejecting booleans."""
    if isinstance(val, bool):
        return False, None
    try:
        if isinstance(val, float) and not val.is_integer():
            return False, None
        iv = int(val)
    except (ValueError, TypeError):
        return False, None
    if iv not in VALID_AUTO_UPDATE_INTERVALS:
        return False, None
    return True, iv


def validate_auto_update_config(raw: Any, existing: Optional[Dict[str, Any]] = None) -> Tuple[bool, str, Dict[str, Any]]:
    """Validates auto_update toggle and interval fields, preserving existing transport settings."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return False, "auto_update configuration must be an object", {}

    base = normalize_update_transport_config(existing)
    auto_update = base["auto_update"]
    interval_hours = base["auto_update_interval_hours"]

    if "auto_update" in raw:
        ok_b, parsed_b = _parse_strict_bool(raw.get("auto_update"))
        if not ok_b or parsed_b is None:
            return False, "auto_update must be a boolean", {}
        auto_update = parsed_b

    if "auto_update_interval_hours" in raw:
        ok_iv, parsed_iv = _parse_auto_update_interval(raw.get("auto_update_interval_hours"))
        if not ok_iv or parsed_iv is None:
            allowed = ", ".join(str(x) for x in VALID_AUTO_UPDATE_INTERVALS)
            return False, f"auto_update_interval_hours must be one of: {allowed}", {}
        interval_hours = parsed_iv

    clean = dict(base)
    clean["auto_update"] = auto_update
    clean["auto_update_interval_hours"] = interval_hours
    return True, "", clean


def normalize_update_proxy_url(raw_url: str) -> Tuple[bool, str, str]:
    """
    Validates and normalizes `proxy_url`, supporting 3x-ui/Xray `socks://` and Base64
    `user:pass` share links while stripping URL fragments like `#IRAN%20Socks`.
    """
    if _has_unsafe_url_chars(raw_url):
        return False, "Invalid characters in proxy_url", ""
    try:
        parsed = urlparse(raw_url)
        scheme = parsed.scheme.lower()
        if scheme not in VALID_PROXY_SCHEMES:
            return False, "proxy_url scheme must be socks5h, socks5, socks, socks4, http, or https", ""
        if not parsed.hostname:
            return False, "proxy_url must include a valid host", ""
        if parsed.port is not None and not (1 <= parsed.port <= 65535):
            return False, "proxy_url port must be between 1 and 65535", ""
    except ValueError as e:
        return False, f"Invalid proxy_url: {e}", ""

    canon_scheme = "socks5h" if scheme == "socks" else scheme
    decoded_creds: Optional[Tuple[str, str]] = None
    if scheme in ("socks", "socks5", "socks5h") and parsed.username is not None and parsed.password is None:
        raw_u = unquote(parsed.username).strip()
        if raw_u:
            try:
                padded = raw_u + "=" * (-len(raw_u) % 4)
                decoded = base64.b64decode(padded, validate=True).decode("utf-8")
            except Exception:
                decoded = ""
            if decoded and ":" in decoded:
                if any(ord(c) < 32 or ord(c) == 127 for c in decoded):
                    return False, "Invalid credentials in proxy_url", ""
                u_part, p_part = decoded.split(":", 1)
                if len(u_part.encode("utf-8")) > 255 or len(p_part.encode("utf-8")) > 255:
                    return False, "Invalid credentials in proxy_url", ""
                decoded_creds = (u_part, p_part)

    if decoded_creds is None and not parsed.fragment and scheme != "socks":
        return True, "", raw_url

    host = parsed.hostname
    host_fmt = f"[{host}]" if ":" in host else host
    port_part = f":{parsed.port}" if parsed.port is not None else ""
    if decoded_creds is not None:
        auth_part = f"{quote(decoded_creds[0], safe='')}:{quote(decoded_creds[1], safe='')}@"
    elif parsed.username is not None:
        u_dec = unquote(parsed.username)
        if parsed.password is not None:
            auth_part = f"{quote(u_dec, safe='')}:{quote(unquote(parsed.password), safe='')}@"
        else:
            auth_part = f"{quote(u_dec, safe='')}@"
    else:
        auth_part = ""
    path_part = parsed.path or ""
    normalized = f"{canon_scheme}://{auth_part}{host_fmt}{port_part}{path_part}"
    if len(normalized) > 256:
        return False, "Normalized proxy_url exceeds 256 characters", ""
    return True, "", normalized


def validate_update_transport_config(
    raw: Any,
    require_target: bool = True,
    existing: Optional[Dict[str, Any]] = None
) -> Tuple[bool, str, Dict[str, Any]]:
    """Validates and normalizes `system_update` configuration against injection and malformed URLs."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return False, "system_update configuration must be an object", {}

    mode = str(raw.get("transport_mode", "auto") or "auto").strip().lower()
    if mode not in VALID_UPDATE_TRANSPORT_MODES:
        return False, f"Invalid transport_mode '{mode}'. Allowed: {', '.join(VALID_UPDATE_TRANSPORT_MODES)}", {}

    tunnel_iface = str(raw.get("tunnel_iface", "") or "").strip()
    if tunnel_iface:
        if not IFACE_NAME_REGEX.fullmatch(tunnel_iface):
            return False, f"Invalid tunnel_iface '{tunnel_iface}'", {}
    elif require_target and mode == "iface":
        return False, "tunnel_iface is required when transport_mode is 'iface'", {}

    proxy_url = str(raw.get("proxy_url", "") or "").strip()[:256]
    if proxy_url:
        ok_p, err_p, norm_p = normalize_update_proxy_url(proxy_url)
        if not ok_p:
            return False, err_p, {}
        proxy_url = norm_p
    elif require_target and mode == "proxy":
        return False, "proxy_url is required when transport_mode is 'proxy'", {}

    mirror_url = str(raw.get("mirror_url", "") or "").strip()[:256]
    if mirror_url:
        if _has_unsafe_url_chars(mirror_url):
            return False, "Invalid characters in mirror_url", {}
        try:
            parsed = urlparse(mirror_url)
            if parsed.scheme.lower() not in ("http", "https"):
                return False, "mirror_url scheme must be http or https", {}
            if not parsed.hostname:
                return False, "mirror_url must include a valid host", {}
            if parsed.port is not None and not (1 <= parsed.port <= 65535):
                return False, "mirror_url port must be between 1 and 65535", {}
        except ValueError as e:
            return False, f"Invalid mirror_url: {e}", {}
    elif require_target and mode == "mirror":
        return False, "mirror_url is required when transport_mode is 'mirror'", {}

    base = normalize_update_transport_config(existing) if isinstance(existing, dict) else {
        "auto_update": True,
        "auto_update_interval_hours": DEFAULT_AUTO_UPDATE_INTERVAL_HOURS,
    }
    auto_update = bool(base.get("auto_update", True))
    interval_hours = int(base.get("auto_update_interval_hours", DEFAULT_AUTO_UPDATE_INTERVAL_HOURS))

    if "auto_update" in raw:
        ok_b, parsed_b = _parse_strict_bool(raw.get("auto_update"))
        if not ok_b or parsed_b is None:
            return False, "auto_update must be a boolean", {}
        auto_update = parsed_b

    if "auto_update_interval_hours" in raw:
        ok_iv, parsed_iv = _parse_auto_update_interval(raw.get("auto_update_interval_hours"))
        if not ok_iv or parsed_iv is None:
            allowed = ", ".join(str(x) for x in VALID_AUTO_UPDATE_INTERVALS)
            return False, f"auto_update_interval_hours must be one of: {allowed}", {}
        interval_hours = parsed_iv

    clean = {
        "transport_mode": mode,
        "tunnel_iface": tunnel_iface,
        "proxy_url": proxy_url,
        "mirror_url": mirror_url,
        "auto_update": auto_update,
        "auto_update_interval_hours": interval_hours,
    }
    return True, "", clean


def normalize_update_transport_config(raw: Any) -> Dict[str, Any]:
    """Self-healing normalizer for `system_update` block inside config.json (auto_update enabled by default)."""
    default_cfg: Dict[str, Any] = {
        "transport_mode": "auto",
        "tunnel_iface": "",
        "proxy_url": "",
        "mirror_url": "",
        "auto_update": True,
        "auto_update_interval_hours": DEFAULT_AUTO_UPDATE_INTERVAL_HOURS,
    }
    if not isinstance(raw, dict):
        return default_cfg
    mode = str(raw.get("transport_mode", "auto") or "auto").strip().lower()
    if mode not in VALID_UPDATE_TRANSPORT_MODES:
        mode = "auto"

    iface = str(raw.get("tunnel_iface", "") or "").strip()
    if iface and not IFACE_NAME_REGEX.fullmatch(iface):
        iface = ""

    proxy_url = str(raw.get("proxy_url", "") or "").strip()[:256]
    if proxy_url:
        ok_p, _, clean_p = validate_update_transport_config({"transport_mode": "proxy", "proxy_url": proxy_url}, require_target=False)
        proxy_url = clean_p.get("proxy_url", "") if ok_p else ""

    mirror_url = str(raw.get("mirror_url", "") or "").strip()[:256]
    if mirror_url:
        ok_m, _, _ = validate_update_transport_config({"transport_mode": "mirror", "mirror_url": mirror_url}, require_target=False)
        if not ok_m:
            mirror_url = ""

    auto_update = _coerce_bool(raw.get("auto_update"), True)
    ok_iv, parsed_iv = _parse_auto_update_interval(raw.get("auto_update_interval_hours"))
    interval_hours = parsed_iv if (ok_iv and parsed_iv is not None) else DEFAULT_AUTO_UPDATE_INTERVAL_HOURS

    return {
        "transport_mode": mode,
        "tunnel_iface": iface,
        "proxy_url": proxy_url,
        "mirror_url": mirror_url,
        "auto_update": auto_update,
        "auto_update_interval_hours": interval_hours,
    }


def is_nftables_type(dest_type: Any) -> bool:
    """Returns True for standard NFTables DNAT as well as NFTables DSR modes."""
    return str(dest_type or "").lower().strip() in NFTABLES_TYPES


def is_passive_multi_ingress_dsr_direct(rule: Dict[str, Any]) -> bool:
    """
    Returns True iff `rule` has >= 2 enabled destinations and every enabled
    destination uses `nftables_dsr_direct` (simultaneous always-on Exit mode).
    """
    if not isinstance(rule, dict):
        return False
    dests = rule.get("destinations")
    if not isinstance(dests, list):
        return False
    enabled_dests = [d for d in dests if isinstance(d, dict) and d.get("enabled", True)]
    if len(enabled_dests) < 2:
        return False
    return all(
        str(d.get("type", "")).lower().strip() == "nftables_dsr_direct"
        for d in enabled_dests
    )


def has_shared_dsr_exit(rule: Dict[str, Any]) -> Optional[Tuple[str, int]]:
    """
    Inspects all enabled `nftables_dsr_direct` destinations on `rule`.
    Returns `(normalized_exit_target, exit_port)` iff every enabled entry has a
    non-empty `exit_target` and all share the exact same `(exit_target, exit_port)`.
    """
    if not isinstance(rule, dict):
        return None
    dests = rule.get("destinations")
    if not isinstance(dests, list):
        return None
    enabled_direct = [
        d for d in dests
        if isinstance(d, dict)
        and d.get("enabled", True)
        and str(d.get("type", "")).lower().strip() == "nftables_dsr_direct"
    ]
    if not enabled_direct:
        return None
    try:
        rule_port = int(rule.get("port") or 0)
    except (TypeError, ValueError):
        rule_port = 0
    shared: Optional[Tuple[str, int]] = None
    for d in enabled_direct:
        raw_exit = str(d.get("exit_target") or "").strip().strip("[]").lower()
        if not raw_exit:
            return None
        try:
            exit_port = int(d.get("exit_port") or rule_port or 0)
        except (TypeError, ValueError):
            return None
        if exit_port <= 0 or exit_port > 65535:
            return None
        cur = (raw_exit, exit_port)
        if shared is None:
            shared = cur
        elif cur != shared:
            return None
    return shared


def sanitize_comment(raw: Any, max_len: int = 64) -> str:
    """Sanitizes user comments/labels against control chars and config/HTML delimiters."""
    s = str(raw or "").strip()[:max_len]
    return "".join(c for c in s if ord(c) >= 32 and c not in "<>\";`$\\{}")


def get_destination_backends(
    dest: Dict[str, Any],
    default_port: Optional[int] = None,
    default_port_range: Optional[str] = None,
    only_enabled: bool = True
) -> List[Dict[str, Any]]:
    """
    Returns normalized backend target entries for a destination.
    Supports both single-target destinations and load-balanced pools (`lb_enabled=True`).
    """
    if not isinstance(dest, dict):
        return []

    d_type = str(dest.get("type", "")).lower().strip()
    d_port = dest.get("port") if dest.get("port") is not None else default_port
    d_range = dest.get("port_range") or default_port_range
    d_iface = str(dest.get("tunnel_iface") or "").strip()

    if _coerce_bool(dest.get("lb_enabled"), False) and d_type in LB_SUPPORTED_TYPES:
        raw_members = dest.get("lb_targets")
        if isinstance(raw_members, list) and len(raw_members) > 0:
            members: List[Dict[str, Any]] = []
            for m in raw_members:
                if not isinstance(m, dict):
                    continue
                m_enabled = _coerce_bool(m.get("enabled"), True)
                if only_enabled and not m_enabled:
                    continue
                m_target = str(m.get("target", "")).strip().strip("[]")
                if not m_target:
                    continue
                m_port = m.get("port") if m.get("port") is not None else d_port
                try:
                    m_port_int = int(m_port) if m_port is not None and str(m_port).strip() != "" else None
                except (ValueError, TypeError):
                    m_port_int = None
                m_range = m.get("port_range")
                if not m_range and m.get("port") is None and d_range:
                    m_range = d_range
                try:
                    w = max(1, min(int(m.get("weight", 1)), 100))
                except (ValueError, TypeError):
                    w = 1
                m_iface = str(m.get("tunnel_iface") or "").strip()
                if d_type == "nftables" and not m_iface:
                    m_iface = d_iface
                elif d_type != "nftables":
                    m_iface = ""
                members.append({
                    "target": m_target,
                    "port": m_port_int,
                    "port_range": m_range,
                    "weight": w,
                    "tunnel_iface": m_iface,
                    "enabled": m_enabled,
                    "comment": sanitize_comment(m.get("comment", ""))
                })
            if members or only_enabled:
                return members

    d_enabled = _coerce_bool(dest.get("enabled"), True)
    if only_enabled and not d_enabled:
        return []
    raw_t = str(dest.get("target", "")).strip().strip("[]")
    if not raw_t:
        return []
    try:
        d_port_int = int(d_port) if d_port is not None and str(d_port).strip() != "" else None
    except (ValueError, TypeError):
        d_port_int = None
    return [{
        "target": raw_t,
        "port": d_port_int,
        "port_range": d_range,
        "weight": 1,
        "tunnel_iface": d_iface if d_type in ("nftables", "nftables_dsr", "nftables_dsr_synack") else "",
        "enabled": d_enabled,
        "comment": sanitize_comment(dest.get("comment", ""))
    }]


def get_config_path(override_path: Optional[str] = None) -> str:
    """Resolves active configuration file path with environmental and fallback precedence."""
    if override_path:
        return override_path
    env_override = os.environ.get("XFWD_CONFIG_PATH")
    if env_override:
        return env_override
    if os.path.exists(CONFIG_PATH):
        return CONFIG_PATH
    if os.path.exists(LEGACY_CONFIG_PATH):
        return LEGACY_CONFIG_PATH
    if os.path.exists(LOCAL_CONFIG_PATH):
        return LOCAL_CONFIG_PATH
    return CONFIG_PATH


def get_state_file_path(override_path: Optional[str] = None) -> str:
    """Resolves active state file path with legacy and system temp fallbacks."""
    if override_path:
        return override_path
    env_override = os.environ.get("XFWD_STATE_PATH")
    if env_override:
        return env_override
    for path in [STATE_FILE_PATH, LEGACY_STATE_FILE_PATH]:
        if os.path.exists(path) or os.path.exists(os.path.dirname(path)):
            return path
    return os.path.join(tempfile.gettempdir(), "xforwarder_state.json")


def _coerce_bool(val: Any, default: bool = False) -> bool:
    """Safely converts boolean, string, or numeric values to bool, preventing 'false'/'0' string pitfalls."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        clean = val.strip().lower()
        if clean in ("true", "1", "yes", "on"):
            return True
        if clean in ("false", "0", "no", "off", ""):
            return False
    return bool(val)


def _disambiguate_rule_id(base_id: str, seen_ids: Set[str]) -> str:
    """Returns `base_id` or `base_id-<n>` (starting at 2) unused in `seen_ids`, registering it."""
    cand_id = base_id
    suffix_num = 2
    while cand_id in seen_ids:
        cand_id = f"{base_id}-{suffix_num}"
        suffix_num += 1
    seen_ids.add(cand_id)
    return cand_id


def migrate_and_normalize_config(cfg: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    """Automatically migrates and normalizes legacy configuration schemas for seamless backward compatibility."""
    if not isinstance(cfg, dict):
        cfg = {}

    modified = False

    current_version = int(cfg.get("schema_version", 1))
    if current_version < 3:
        # Upgrade defaults from v2 to v3 if untouched by user
        if cfg.get("hysteresis_percent") == 10:
            cfg["hysteresis_percent"] = 20
        if cfg.get("loss_penalty_weight") == 10:
            cfg["loss_penalty_weight"] = 20
        cfg["schema_version"] = 3
        modified = True
    elif cfg.get("schema_version") != 3:
        cfg["schema_version"] = 3
        modified = True

    defaults = {
        "wan_interface": "auto",
        "check_interval_seconds": 8,
        "probe_count": 10,
        "probe_interval_ms": 200,
        "quality_window_seconds": 300,
        "failure_threshold": 3,
        "recovery_threshold": 3,
        "fast_failover_enabled": True,
        "max_acceptable_loss": 25,
        "critical_loss_percent": 30,
        "cooldown_seconds": 60,
        "min_hold_seconds": 600,
        "switch_confirm_seconds": 120,
        "hysteresis_percent": 20,
        "loss_penalty_weight": 20,
        "jitter_penalty_weight": 2,
        "priority_bias_ms": 0,
        "fast_probe_burst": 5,
        "target_probe_interval_seconds": 60,
        "fast_liveness_interval_seconds": 15,
        "max_primary_latency_ms": 150,
        "dsr_ct_sync_enabled": False,
        "dsr_ct_sync_idle_seconds": 180,
        "default_dsr_exit_engine": "haproxy",
        "default_failover_policy": "balanced",
        "default_failover_params": dict(DEFAULT_FAILOVER_PARAMS)
    }
    for k, v in defaults.items():
        if k not in cfg:
            cfg[k] = v
            modified = True

    # Normalize failover & anti-flap parameters
    try:
        val = max(2, min(int(cfg.get("check_interval_seconds", 8)), 120))
        if cfg.get("check_interval_seconds") != val:
            cfg["check_interval_seconds"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["check_interval_seconds"] = 8
        modified = True

    try:
        val = max(5, min(int(cfg.get("target_probe_interval_seconds", 60)), 3600))
        if cfg.get("target_probe_interval_seconds") != val:
            cfg["target_probe_interval_seconds"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["target_probe_interval_seconds"] = 60
        modified = True

    try:
        val = max(5, min(int(cfg.get("fast_liveness_interval_seconds", 15)), 300))
        if cfg.get("fast_liveness_interval_seconds") != val:
            cfg["fast_liveness_interval_seconds"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["fast_liveness_interval_seconds"] = 15
        modified = True

    try:
        val = max(5, min(int(cfg.get("probe_count", 10)), 20))
        if cfg.get("probe_count") != val:
            cfg["probe_count"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["probe_count"] = 10
        modified = True

    try:
        val = max(200, min(int(cfg.get("probe_interval_ms", 200)), 1000))
        if cfg.get("probe_interval_ms") != val:
            cfg["probe_interval_ms"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["probe_interval_ms"] = 200
        modified = True

    try:
        val = max(60, min(int(cfg.get("quality_window_seconds", 300)), 1800))
        if cfg.get("quality_window_seconds") != val:
            cfg["quality_window_seconds"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["quality_window_seconds"] = 300
        modified = True

    try:
        val = max(1, min(int(cfg.get("failure_threshold", 3)), 10))
        if cfg.get("failure_threshold") != val:
            cfg["failure_threshold"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["failure_threshold"] = 3
        modified = True

    try:
        val = max(1, min(int(cfg.get("recovery_threshold", 3)), 10))
        if cfg.get("recovery_threshold") != val:
            cfg["recovery_threshold"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["recovery_threshold"] = 3
        modified = True

    try:
        val = max(5, min(int(cfg.get("max_acceptable_loss", 25)), 90))
        if cfg.get("max_acceptable_loss") != val:
            cfg["max_acceptable_loss"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["max_acceptable_loss"] = 25
        modified = True

    try:
        val = max(10, min(int(cfg.get("critical_loss_percent", 30)), 90))
        if cfg.get("critical_loss_percent") != val:
            cfg["critical_loss_percent"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["critical_loss_percent"] = 30
        modified = True

    try:
        val = max(10, min(int(cfg.get("cooldown_seconds", 60)), 600))
        if cfg.get("cooldown_seconds") != val:
            cfg["cooldown_seconds"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["cooldown_seconds"] = 60
        modified = True

    try:
        val = max(60, min(int(cfg.get("min_hold_seconds", 600)), 3600))
        if cfg.get("min_hold_seconds") != val:
            cfg["min_hold_seconds"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["min_hold_seconds"] = 600
        modified = True

    try:
        val = max(30, min(int(cfg.get("switch_confirm_seconds", 120)), 900))
        if cfg.get("switch_confirm_seconds") != val:
            cfg["switch_confirm_seconds"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["switch_confirm_seconds"] = 120
        modified = True

    try:
        val = max(0, min(float(cfg.get("hysteresis_percent", 20)), 50))
        if cfg.get("hysteresis_percent") != val:
            cfg["hysteresis_percent"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["hysteresis_percent"] = 20
        modified = True

    try:
        val = max(1, min(int(cfg.get("loss_penalty_weight", 20)), 50))
        if cfg.get("loss_penalty_weight") != val:
            cfg["loss_penalty_weight"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["loss_penalty_weight"] = 20
        modified = True

    try:
        val = max(0, min(int(cfg.get("jitter_penalty_weight", 2)), 10))
        if cfg.get("jitter_penalty_weight") != val:
            cfg["jitter_penalty_weight"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["jitter_penalty_weight"] = 2
        modified = True

    try:
        val = max(0, min(int(cfg.get("priority_bias_ms", 0)), 200))
        if cfg.get("priority_bias_ms") != val:
            cfg["priority_bias_ms"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["priority_bias_ms"] = 0
        modified = True

    try:
        val = max(1, min(int(cfg.get("fast_probe_burst", 5)), 10))
        if cfg.get("fast_probe_burst") != val:
            cfg["fast_probe_burst"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["fast_probe_burst"] = 5
        modified = True

    try:
        val = max(50, min(int(cfg.get("max_primary_latency_ms", 150)), 1000))
        if cfg.get("max_primary_latency_ms") != val:
            cfg["max_primary_latency_ms"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["max_primary_latency_ms"] = 150
        modified = True

    if not isinstance(cfg.get("fast_failover_enabled"), bool):
        cfg["fast_failover_enabled"] = bool(cfg.get("fast_failover_enabled", True))
        modified = True

    if not isinstance(cfg.get("dsr_ct_sync_enabled"), bool):
        raw_dsr_sync = cfg.get("dsr_ct_sync_enabled", False)
        if isinstance(raw_dsr_sync, str):
            cfg["dsr_ct_sync_enabled"] = raw_dsr_sync.strip().lower() in ("1", "true", "yes", "on")
        else:
            cfg["dsr_ct_sync_enabled"] = bool(raw_dsr_sync)
        modified = True

    try:
        raw_idle = cfg.get("dsr_ct_sync_idle_seconds", 180)
        if isinstance(raw_idle, bool):
            raise ValueError("bool not allowed")
        val = max(60, min(int(raw_idle), 86400))
        if cfg.get("dsr_ct_sync_idle_seconds") != val:
            cfg["dsr_ct_sync_idle_seconds"] = val
            modified = True
    except (ValueError, TypeError):
        cfg["dsr_ct_sync_idle_seconds"] = 180
        modified = True

    raw_def_dsr_eng = str(cfg.get("default_dsr_exit_engine", "haproxy") or "haproxy").strip().lower()
    if raw_def_dsr_eng not in VALID_DSR_EXIT_ENGINES:
        raw_def_dsr_eng = "haproxy"
    if cfg.get("default_dsr_exit_engine") != raw_def_dsr_eng:
        cfg["default_dsr_exit_engine"] = raw_def_dsr_eng
        modified = True

    g_pol, g_params_norm = normalize_failover_policy_and_params(
        cfg.get("default_failover_policy"),
        cfg.get("default_failover_params"),
        allow_inherit=False,
    )
    g_params_full = dict(DEFAULT_FAILOVER_PARAMS)
    g_params_full.update(g_params_norm)
    if cfg.get("default_failover_policy") != g_pol:
        cfg["default_failover_policy"] = g_pol
        modified = True
    if cfg.get("default_failover_params") != g_params_full:
        cfg["default_failover_params"] = g_params_full
        modified = True

    if "web" not in cfg or not isinstance(cfg["web"], dict):
        cfg["web"] = {}
        modified = True
    web = cfg["web"]

    web_defaults = {
        "bind_host": "0.0.0.0",
        "port": 8090,
        "secret_path": "xfwd-admin",
        "ssl_cert": "",
        "ssl_key": ""
    }
    for k, v in web_defaults.items():
        if k not in web:
            web[k] = v
            modified = True

    # Normalize secret path (strip leading/trailing slashes and whitespace)
    clean_secret = str(web.get("secret_path", "xfwd-admin") or "").strip().strip("/")
    if web.get("secret_path") != clean_secret:
        web["secret_path"] = clean_secret
        modified = True

    # Normalize web port
    try:
        web_port = int(web.get("port", 8090))
        if web.get("port") != web_port:
            web["port"] = web_port
            modified = True
    except (ValueError, TypeError):
        web["port"] = 8090
        modified = True

    # Normalize SSL cert/key paths
    clean_cert = str(web.get("ssl_cert", "") or "").strip()
    if web.get("ssl_cert") != clean_cert:
        web["ssl_cert"] = clean_cert
        modified = True

    clean_key = str(web.get("ssl_key", "") or "").strip()
    if web.get("ssl_key") != clean_key:
        web["ssl_key"] = clean_key
        modified = True

    if "auth" not in web or not isinstance(web["auth"], dict):
        web["auth"] = {}
        modified = True
    auth = web["auth"]
    if "username" not in auth:
        auth["username"] = "admin"
        modified = True
    if "password_hash" not in auth:
        auth["password_hash"] = ""
        modified = True

    if "api_keys" not in web or not isinstance(web["api_keys"], list):
        web["api_keys"] = []
        modified = True
    else:
        norm_keys = []
        for idx, k_item in enumerate(web["api_keys"]):
            if not isinstance(k_item, dict):
                modified = True
                continue
            k_id = str(k_item.get("id") or f"key_{idx + 1}").strip()
            k_name = sanitize_comment(k_item.get("name", "API Key")) or "API Key"
            k_prefix = str(k_item.get("prefix") or "xfwd_...").strip()[:32]
            k_hash = str(k_item.get("key_hash") or "").strip()
            if not k_hash:
                modified = True
                continue
            k_scope = str(k_item.get("scope") or "admin").strip().lower()
            if k_scope not in ("read", "write", "admin"):
                k_scope = "admin"
            k_enabled = _coerce_bool(k_item.get("enabled"), True)
            try:
                k_created = float(k_item.get("created_at") or 0.0)
            except (ValueError, TypeError):
                k_created = 0.0
            try:
                k_expires = float(k_item.get("expires_at") or 0.0)
            except (ValueError, TypeError):
                k_expires = 0.0
            try:
                k_last = float(k_item.get("last_used_at") or 0.0)
            except (ValueError, TypeError):
                k_last = 0.0
            norm_entry = {
                "id": k_id,
                "name": k_name,
                "prefix": k_prefix,
                "key_hash": k_hash,
                "scope": k_scope,
                "enabled": k_enabled,
                "created_at": k_created,
                "expires_at": k_expires,
                "last_used_at": k_last,
            }
            if norm_entry != k_item:
                modified = True
            norm_keys.append(norm_entry)
        if web["api_keys"] != norm_keys:
            web["api_keys"] = norm_keys
            modified = True

    if "rules" not in cfg or not isinstance(cfg["rules"], list):
        cfg["rules"] = []
        modified = True

    seen_rule_ids = {
        str(r.get("id")) for r in cfg["rules"]
        if isinstance(r, dict) and r.get("id")
    }
    for rule in cfg["rules"]:
        if not isinstance(rule, dict):
            continue

        # Normalize excluded_ports (optional NFTables != exception list) and shorthand `!= ...`
        raw_port_val = str(rule.get("port") or "").strip()
        if raw_port_val.startswith("!="):
            shorthand_excl, _ = parse_excluded_ports(raw_port_val)
            if shorthand_excl:
                rule["excluded_ports"] = shorthand_excl
                rule["port"] = 1
                rule["port_range"] = "1-65535"
                modified = True
        if "excluded_ports" in rule:
            parsed_excl, _ = parse_excluded_ports(rule.get("excluded_ports"))
            if parsed_excl:
                if rule.get("excluded_ports") != parsed_excl:
                    rule["excluded_ports"] = parsed_excl
                    modified = True
                if not rule.get("port_range") and not rule.get("port"):
                    rule["port"] = 1
                    rule["port_range"] = "1-65535"
                    modified = True
            else:
                rule.pop("excluded_ports", None)
                modified = True

        # Normalize port / port_range
        sp, ep, prange = get_rule_port_bounds(rule)
        if sp is not None:
            port = sp
            if rule.get("port") != port:
                rule["port"] = port
                modified = True
            if prange and rule.get("port_range") != prange:
                rule["port_range"] = prange
                modified = True
            elif not prange and "port_range" in rule:
                rule.pop("port_range", None)
                modified = True
        else:
            try:
                port = int(rule.get("port", 0))
                if rule.get("port") != port:
                    rule["port"] = port
                    modified = True
            except (ValueError, TypeError):
                port = 0

        if not rule.get("id"):
            rule["id"] = _disambiguate_rule_id(f"rule-{prange or port}", seen_rule_ids)
            modified = True

        proto = str(rule.get("protocol", "both")).lower()
        if proto not in ("tcp", "udp", "both"):
            proto = "both"
        if rule.get("protocol") != proto:
            rule["protocol"] = proto
            modified = True

        try:
            act_prio = int(rule.get("active_priority", 1))
        except (ValueError, TypeError):
            act_prio = 1
        if rule.get("active_priority") != act_prio:
            rule["active_priority"] = act_prio
            modified = True

        try:
            force_ovr = int(rule.get("force_override", 0))
        except (ValueError, TypeError):
            force_ovr = 0
        if rule.get("force_override") != force_ovr:
            rule["force_override"] = force_ovr
            modified = True

        if "failover_policy" in rule or "failover_params" in rule:
            r_pol, r_params = normalize_failover_policy_and_params(
                rule.get("failover_policy"),
                rule.get("failover_params"),
                allow_inherit=True,
            )
            if "failover_policy" in rule and rule.get("failover_policy") != r_pol:
                rule["failover_policy"] = r_pol
                modified = True
            if r_params:
                if rule.get("failover_params") != r_params:
                    rule["failover_params"] = r_params
                    modified = True
            elif "failover_params" in rule:
                rule.pop("failover_params", None)
                modified = True

        # Normalize category (default empty string, max 48 chars, sanitize control/dangerous chars)
        raw_category = str(rule.get("category", "") or "").strip()[:48]
        clean_category = "".join(c for c in raw_category if ord(c) >= 32 and c not in "<>\";`$\\")
        if "category" not in rule:
            rule["category"] = clean_category
            modified = True
        elif rule.get("category") != clean_category:
            rule["category"] = clean_category
            modified = True

        # Normalize registration timestamp (created_at with NaN, Inf, and boundary protection)
        try:
            created_at = float(rule.get("created_at", 0))
            if created_at != created_at or created_at < 0 or created_at > 4102444800 or abs(created_at) == float("inf"):
                created_at = 0.0
        except (ValueError, TypeError):
            created_at = 0.0
        if "created_at" not in rule:
            rule["created_at"] = created_at
            modified = True
        elif rule.get("created_at") != created_at:
            rule["created_at"] = created_at
            modified = True

        dests = rule.get("destinations", [])
        if not isinstance(dests, list):
            dests = []
            rule["destinations"] = dests
            modified = True

        for d in dests:
            if not isinstance(d, dict):
                continue

            try:
                prio = int(d.get("priority", 1))
            except (ValueError, TypeError):
                prio = 1
            if d.get("priority") != prio:
                d["priority"] = prio
                modified = True

            raw_dport = d.get("port_range") or d.get("port")
            if raw_dport is not None and str(raw_dport).strip() != "":
                dsp, dep, drange = parse_port_spec(raw_dport)
                if dsp is not None:
                    d_port = dsp
                    if d.get("port") != d_port:
                        d["port"] = d_port
                        modified = True
                    if drange and d.get("port_range") != drange:
                        d["port_range"] = drange
                        modified = True
                    elif not drange and "port_range" in d:
                        d.pop("port_range", None)
                        modified = True
                else:
                    if d.get("port") != port:
                        d["port"] = port
                        modified = True
            else:
                if d.get("port") != port:
                    d["port"] = port
                    modified = True
                if prange and d.get("port_range") != prange:
                    d["port_range"] = prange
                    modified = True

            if "comment" not in d:
                d["comment"] = ""
                modified = True
            else:
                clean_c = sanitize_comment(d.get("comment", ""))
                if d.get("comment") != clean_c:
                    d["comment"] = clean_c
                    modified = True

            dtype = str(d.get("type", "")).lower().strip()
            if not dtype:
                target = str(d.get("target", "")).strip()
                if ":" in target:
                    dtype = "haproxy"
                elif target.startswith("10.") or target.startswith("192.168.") or target.startswith("172."):
                    dtype = "nftables"
                else:
                    dtype = "nginx"
                d["type"] = dtype
                modified = True
            elif d.get("type") != dtype:
                d["type"] = dtype
                modified = True

            if "target" in d:
                clean_target = str(d["target"]).strip().strip("[]")
                if d["target"] != clean_target:
                    d["target"] = clean_target
                    modified = True

            for ip_key in ("spoof_ip", "snat_ip", "exit_target"):
                if ip_key in d:
                    clean_ip = str(d.get(ip_key) or "").strip().strip("[]")
                    if not clean_ip or (ip_key == "exit_target" and dtype != "nftables_dsr_direct"):
                        d.pop(ip_key, None)
                        modified = True
                    elif d.get(ip_key) != clean_ip:
                        d[ip_key] = clean_ip
                        modified = True

            if "exit_port" in d and (dtype != "nftables_dsr_direct" or not d.get("exit_target")):
                d.pop("exit_port", None)
                modified = True

            if "dsr_exit_engine" in d:
                if dtype != "nftables_dsr_direct" or not d.get("exit_target"):
                    d.pop("dsr_exit_engine", None)
                    modified = True
                else:
                    clean_eng = str(d.get("dsr_exit_engine") or "inherit").strip().lower()
                    if clean_eng not in VALID_DSR_EXIT_ENGINE_OVERRIDES:
                        clean_eng = "inherit"
                    if d.get("dsr_exit_engine") != clean_eng:
                        d["dsr_exit_engine"] = clean_eng
                        modified = True

            if "ingress_iface" in d:
                clean_in_if = str(d.get("ingress_iface") or "").strip()
                if not clean_in_if:
                    d.pop("ingress_iface", None)
                    modified = True
                elif d.get("ingress_iface") != clean_in_if:
                    d["ingress_iface"] = clean_in_if
                    modified = True

            has_pp = _coerce_bool(d.get("proxy_protocol", False) or d.get("send_proxy", False), False)
            if d.get("proxy_protocol") != has_pp:
                d["proxy_protocol"] = has_pp
                modified = True

            is_enabled = _coerce_bool(d.get("enabled"), True)
            if "enabled" not in d:
                d["enabled"] = is_enabled
                modified = True
            elif d.get("enabled") != is_enabled:
                d["enabled"] = is_enabled
                modified = True

            is_relay = _coerce_bool(d.get("is_relay"), False)
            if "is_relay" not in d:
                d["is_relay"] = is_relay
                modified = True
            elif d.get("is_relay") != is_relay:
                d["is_relay"] = is_relay
                modified = True

            # Normalize load-balancing pool fields (backward-compatible opt-in)
            lb_enabled = _coerce_bool(d.get("lb_enabled"), False)
            if lb_enabled and dtype in LB_SUPPORTED_TYPES and isinstance(d.get("lb_targets"), list) and len(d["lb_targets"]) > 0:
                valid_modes = VALID_LB_MODES_NFT if dtype == "nftables" else VALID_LB_MODES_NGINX
                lb_mode = str(d.get("lb_mode") or "ip_hash").lower().strip()
                if lb_mode not in valid_modes:
                    lb_mode = "ip_hash"
                if d.get("lb_enabled") is not True:
                    d["lb_enabled"] = True
                    modified = True
                if d.get("lb_mode") != lb_mode:
                    d["lb_mode"] = lb_mode
                    modified = True
                norm_members: List[Dict[str, Any]] = []
                for m in d["lb_targets"][:MAX_LB_TARGETS]:
                    if not isinstance(m, dict):
                        modified = True
                        continue
                    m_target = str(m.get("target", "")).strip().strip("[]")
                    if not m_target:
                        modified = True
                        continue
                    m_obj: Dict[str, Any] = {
                        "target": m_target,
                        "weight": 1,
                        "enabled": _coerce_bool(m.get("enabled"), True),
                        "comment": sanitize_comment(m.get("comment", ""))
                    }
                    try:
                        m_obj["weight"] = max(1, min(int(m.get("weight", 1)), 100))
                    except (ValueError, TypeError):
                        m_obj["weight"] = 1
                    raw_mport = m.get("port_range") or m.get("port")
                    if raw_mport is not None and str(raw_mport).strip() != "":
                        msp, _, mrange = parse_port_spec(raw_mport)
                        if msp is not None:
                            m_obj["port"] = msp
                            if mrange:
                                m_obj["port_range"] = mrange
                        else:
                            m_obj["port"] = d.get("port", port)
                            if prange:
                                m_obj["port_range"] = prange
                    else:
                        m_obj["port"] = d.get("port", port)
                        if prange:
                            m_obj["port_range"] = prange
                    m_iface = str(m.get("tunnel_iface") or "").strip()
                    if dtype == "nftables" and m_iface:
                        m_obj["tunnel_iface"] = m_iface
                    norm_members.append(m_obj)
                if norm_members:
                    if d.get("lb_targets") != norm_members:
                        d["lb_targets"] = norm_members
                        modified = True
                    primary_m = next((x for x in norm_members if x.get("enabled", True)), norm_members[0])
                    if d.get("target") != primary_m["target"]:
                        d["target"] = primary_m["target"]
                        modified = True
                    if d.get("port") != primary_m.get("port"):
                        d["port"] = primary_m.get("port")
                        modified = True
                else:
                    for lb_k in ("lb_enabled", "lb_mode", "lb_targets"):
                        if lb_k in d:
                            d.pop(lb_k, None)
                            modified = True
            else:
                for lb_k in ("lb_enabled", "lb_mode", "lb_targets"):
                    if lb_k in d:
                        d.pop(lb_k, None)
                        modified = True

    norm_update = normalize_update_transport_config(cfg.get("system_update"))
    if cfg.get("system_update") != norm_update:
        cfg["system_update"] = norm_update
        modified = True

    return cfg, modified


def load_config(config_path: Optional[str] = None) -> dict:
    """Loads configuration with automated self-healing schema migration."""
    path = get_config_path(config_path)
    cfg = None
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            pass
    if not isinstance(cfg, dict):
        cfg = {
            "schema_version": 3,
            "wan_interface": "auto",
            "check_interval_seconds": 8,
            "failure_threshold": 3,
            "recovery_threshold": 3,
            "web": {
                "bind_host": "0.0.0.0",
                "port": 8090,
                "secret_path": "xfwd-admin",
                "auth": {
                    "username": "admin",
                    "password_hash": "8c6976e5b5410415bde908bd4dee15dfb167a9c873fc4bb8a81f6f2ab448a918"  # admin
                }
            },
            "rules": []
        }
    cfg, modified = migrate_and_normalize_config(cfg)
    if modified and os.path.exists(path):
        save_config(cfg, config_path=path)
    return cfg


def save_config(cfg: dict, config_path: Optional[str] = None) -> bool:
    """Atomically writes configuration to disk using a temporary file and os.replace."""
    path = get_config_path(config_path)
    try:
        dir_name = os.path.dirname(path)
        if dir_name:
            os.makedirs(dir_name, exist_ok=True)
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except Exception as e:
        print(f"[ERROR] Failed to save config: {e}", file=sys.stderr)
        return False


def load_state(state_path: Optional[str] = None) -> dict:
    """Loads ephemeral runtime state from disk."""
    path = get_state_file_path(state_path)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _mutate_state_rules(mutator, state_path: Optional[str] = None) -> None:
    """Atomically loads, mutates, and persists runtime.rules_state in state.json."""
    path = get_state_file_path(state_path)
    s_dir = os.path.dirname(path)
    if not os.path.exists(path) and not os.path.exists(s_dir):
        return
    try:
        st = {}
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                st = json.load(f)
        if not isinstance(st, dict):
            st = {}
        rt = st.setdefault("runtime", {})
        rs = rt.setdefault("rules_state", {})
        mutator(rs)
        tmp_p = f"{path}.tmp.{os.getpid()}"
        with open(tmp_p, "w", encoding="utf-8") as tf:
            json.dump(st, tf, indent=2, ensure_ascii=False)
        os.replace(tmp_p, path)
    except Exception:
        pass


def update_state_rules(rule_updates: Dict[str, dict], state_path: Optional[str] = None) -> None:
    """Synchronizes active_priority and force_override in state.json atomically."""
    def _apply(rs: dict) -> None:
        for r_id, vals in rule_updates.items():
            r_entry = rs.setdefault(r_id, {})
            r_entry.update(vals)
    _mutate_state_rules(_apply, state_path=state_path)


def remove_state_rules(rule_ids: List[str], state_path: Optional[str] = None) -> None:
    """Purges deleted rule IDs from runtime.rules_state atomically so future rules start clean."""
    if not rule_ids:
        return
    def _purge(rs: dict) -> None:
        for r_id in rule_ids:
            rs.pop(r_id, None)
    _mutate_state_rules(_purge, state_path=state_path)


from typing import Dict, Any, Optional, Tuple, List

PORT_RANGE_REGEX = re.compile(r"^\s*(\d{1,5})\s*-\s*(\d{1,5})\s*$")


def parse_port_spec(val: Any) -> Tuple[Optional[int], Optional[int], Optional[str]]:
    """
    Parses a single port (int/str) or port range ('start-end').
    Returns (start_port, end_port, range_str_or_None).
    Normalizes single-port ranges ('443-443') to (443, 443, None).
    Returns (None, None, None) when invalid.
    """
    if val is None or isinstance(val, bool):
        return None, None, None
    if isinstance(val, int):
        return (val, val, None) if 1 <= val <= 65535 else (None, None, None)

    s = str(val).strip()
    if not s:
        return None, None, None

    m = PORT_RANGE_REGEX.match(s)
    if m:
        sp, ep = int(m.group(1)), int(m.group(2))
        if not (1 <= sp <= ep <= 65535):
            return None, None, None
        if sp == ep:
            return sp, sp, None
        return sp, ep, f"{sp}-{ep}"

    try:
        p = int(s)
        if 1 <= p <= 65535:
            return p, p, None
    except ValueError:
        pass
    return None, None, None


def get_rule_port_bounds(rule: dict) -> Tuple[Optional[int], Optional[int], Optional[str]]:
    """Extracts canonical (start_port, end_port, port_range_str) from a rule dict."""
    if not isinstance(rule, dict):
        return None, None, None
    raw_range = rule.get("port_range")
    if raw_range:
        sp, ep, rstr = parse_port_spec(raw_range)
        if sp is not None:
            return sp, ep, rstr
    return parse_port_spec(rule.get("port"))


def ports_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    """Returns True when two closed port intervals [a_start, a_end] and [b_start, b_end] intersect."""
    return not (a_end < b_start or b_end < a_start)


def split_port_interval_excluding(start_p: int, end_p: int, excluded: Set[int]) -> List[Tuple[int, int]]:
    """
    Splits closed interval [start_p, end_p] into maximal contiguous sub-intervals
    excluding any port in `excluded`, clamped to valid ports 1..65535.
    """
    lo = max(1, int(start_p))
    hi = min(65535, int(end_p))
    if lo > hi:
        return []
    cuts = sorted(
        p for p in (excluded or set())
        if isinstance(p, int) and not isinstance(p, bool) and lo <= p <= hi
    )
    if not cuts:
        return [(lo, hi)]
    intervals: List[Tuple[int, int]] = []
    cursor = lo
    for p in cuts:
        if p > cursor:
            intervals.append((cursor, p - 1))
        if p + 1 > cursor:
            cursor = p + 1
    if cursor <= hi:
        intervals.append((cursor, hi))
    return intervals


def get_protected_ports(config: Optional[Dict[str, Any]] = None) -> Set[int]:
    """Returns system-critical ports (SSH 22 and configured Web UI port) that must never be DNAT-hijacked."""
    protected: Set[int] = {22}
    web_port = 8090
    if isinstance(config, dict):
        try:
            web_port = int((config.get("web") or {}).get("port", 8090) or 8090)
        except (TypeError, ValueError):
            web_port = 8090
    if 1 <= web_port <= 65535:
        protected.add(web_port)
    else:
        protected.add(8090)
    return protected


def parse_excluded_ports(raw_excl: Any, expand_limit: int = 1000) -> Tuple[Optional[List[int]], Optional[str]]:
    """
    Parses excluded ports from a list of ints/strings or comma/space-separated text
    (e.g. '22, 443, 1001' or '!= { 22, 443 }'). Returns (sorted_unique_ports, error_msg).
    """
    if raw_excl is None or raw_excl == "" or raw_excl == []:
        return [], None

    tokens: List[str] = []
    if isinstance(raw_excl, list):
        for item in raw_excl:
            if isinstance(item, bool):
                return None, "Invalid boolean port in excluded_ports"
            tokens.append(str(item).strip())
    elif isinstance(raw_excl, str):
        cleaned = raw_excl.strip()
        if cleaned.startswith("!="):
            cleaned = cleaned[2:].strip()
        cleaned = cleaned.strip("{}").strip()
        if not cleaned:
            return [], None
        tokens = [tok.strip() for tok in re.split(r"[,\s]+", cleaned) if tok.strip()]
    else:
        return None, "excluded_ports must be a list of ports or comma-separated string"

    ports: Set[int] = set()
    for tok in tokens:
        if "-" in tok:
            parts = tok.split("-", 1)
            try:
                sp, ep = int(parts[0].strip()), int(parts[1].strip())
            except ValueError:
                return None, f"Invalid excluded port range '{tok}'"
            if not (1 <= sp <= ep <= 65535):
                return None, f"Excluded port range '{tok}' must be within 1-65535"
            if (ep - sp) > expand_limit:
                return None, f"Excluded port range '{tok}' is too large (max {expand_limit} ports)"
            ports.update(range(sp, ep + 1))
        else:
            if not tok.isdigit():
                return None, f"Invalid excluded port '{tok}'"
            p = int(tok)
            if not (1 <= p <= 65535):
                return None, f"Excluded port {p} must be between 1 and 65535"
            ports.add(p)

    return sorted(ports), None


DSR_INGRESS_SCOPED_TYPES = ("nftables_dsr_relay", "nftables_dsr_direct")


def _get_dsr_ingress_scope(rule: dict) -> Optional[Set[str]]:
    """
    Returns the set of non-empty `ingress_iface` names if every active destination
    in `rule` uses an ingress-scoped DSR mode (`nftables_dsr_relay` / `nftables_dsr_direct`)
    and specifies `ingress_iface`; otherwise returns None.
    """
    if not isinstance(rule, dict):
        return None
    dests = [d for d in (rule.get("destinations") or []) if isinstance(d, dict)]
    if not dests:
        return None
    enabled_dests = [d for d in dests if d.get("enabled", True)]
    target_dests = enabled_dests if enabled_dests else dests
    ifaces: Set[str] = set()
    for d in target_dests:
        if str(d.get("type") or "").strip().lower() not in DSR_INGRESS_SCOPED_TYPES:
            return None
        iface = str(d.get("ingress_iface") or "").strip()
        if not iface:
            return None
        ifaces.add(iface)
    return ifaces if ifaces else None


def rules_ports_overlap(rule_a: dict, rule_b: dict) -> bool:
    """
    Returns True if two rules actually conflict on any active port, respecting
    excluded_ports so e.g. a dedicated rule on :443 coexists cleanly with `1-65535 != [22, 443, 1001]`,
    and disjoint `ingress_iface` scopes for multi-panel DSR relay/direct hubs.
    """
    sa, ea, _ = get_rule_port_bounds(rule_a)
    sb, eb, _ = get_rule_port_bounds(rule_b)
    if sa is None or ea is None or sb is None or eb is None:
        return False
    if not ports_overlap(sa, ea, sb, eb):
        return False

    excl_a = set(rule_a.get("excluded_ports") or [])
    excl_b = set(rule_b.get("excluded_ports") or [])
    if excl_a and (eb - sb) <= 2000 and all(p in excl_a for p in range(sb, eb + 1)):
        return False
    if excl_b and (ea - sa) <= 2000 and all(p in excl_b for p in range(sa, ea + 1)):
        return False

    scope_a = _get_dsr_ingress_scope(rule_a)
    scope_b = _get_dsr_ingress_scope(rule_b)
    if scope_a and scope_b and scope_a.isdisjoint(scope_b):
        return False
    return True


DSR_STATELESS_MAP_TYPES = ("nftables_dsr_synack", "nftables_dsr_direct")


def _clean_dsr_target(target: str) -> str:
    return str(target or "").strip().strip("[]").lower()


def _collect_used_dsr_ports(d_type: str, target: str, rules: List[dict], exclude_rule_id: Optional[str] = None) -> dict:
    """Returns mapping of effective backend port -> conflicting rule dict for `(d_type, clean_target)`."""
    clean_t = _clean_dsr_target(target)
    used: dict = {}
    if d_type not in DSR_STATELESS_MAP_TYPES or not clean_t or not isinstance(rules, list):
        return used
    for r in rules:
        if not isinstance(r, dict):
            continue
        rid = str(r.get("id") or "")
        if exclude_rule_id and rid == str(exclude_rule_id):
            continue
        r_start, _, _ = get_rule_port_bounds(r)
        if r_start is None:
            continue
        for d in (r.get("destinations") or []):
            if not isinstance(d, dict) or not d.get("enabled", True):
                continue
            if str(d.get("type") or "") != d_type:
                continue
            if _clean_dsr_target(d.get("target")) != clean_t:
                continue
            try:
                eff_port = int(d.get("port") or r_start)
            except (TypeError, ValueError):
                continue
            if 1 <= eff_port <= 65535 and eff_port not in used:
                used[eff_port] = r
    return used


def suggest_free_dsr_port(
    d_type: str,
    target: str,
    existing_rules: List[dict],
    start_port: int = 24443,
    exclude_rule_id: Optional[str] = None,
) -> int:
    """Returns the first unused backend port for a stateless DSR `(d_type, target)` starting at `start_port`."""
    used = _collect_used_dsr_ports(d_type, target, existing_rules, exclude_rule_id=exclude_rule_id)
    base = start_port if (isinstance(start_port, int) and 1 <= start_port <= 65535) else 24443
    for candidate in range(base, 65536):
        if candidate not in used:
            return candidate
    for candidate in range(1024, base):
        if candidate not in used:
            return candidate
    return base


def find_dsr_backend_conflict(rule: dict, existing_rules: List[dict]) -> Optional[str]:
    """
    Checks whether any enabled stateless DSR destination (`nftables_dsr_synack` or `nftables_dsr_direct`)
    shares the exact same `(type, target, effective_backend_port)` with another rule.
    Because `notrack` DSR bypasses Linux conntrack, two rules sharing a backend port cause
    return SYN-ACK sport ambiguity and Outside HAProxy bind collisions.
    """
    if not isinstance(rule, dict) or not isinstance(existing_rules, list):
        return None
    r_start, _, _ = get_rule_port_bounds(rule)
    if r_start is None:
        return None
    rid = str(rule.get("id") or "")
    seen_intra: Dict[Tuple[str, str, int], int] = {}
    for idx, d in enumerate(rule.get("destinations") or [], start=1):
        if not isinstance(d, dict) or not d.get("enabled", True):
            continue
        d_type = str(d.get("type") or "")
        if d_type not in DSR_STATELESS_MAP_TYPES:
            continue
        raw_target = str(d.get("target") or "").strip()
        if not raw_target:
            continue
        try:
            eff_port = int(d.get("port") or r_start)
        except (TypeError, ValueError):
            continue
        intra_key = (d_type, _clean_dsr_target(raw_target), eff_port)
        if intra_key in seen_intra:
            prev_idx = seen_intra[intra_key]
            suggested = suggest_free_dsr_port(
                d_type,
                raw_target,
                existing_rules,
                start_port=(eff_port + 1 if eff_port < 65535 else 24443),
                exclude_rule_id=rid or None,
            )
            return (
                f"Priority #{idx} ({d_type}): duplicate backend endpoint {raw_target}:{eff_port} "
                f"conflicts with Priority #{prev_idx} in the same rule. Stateless DSR requires a unique "
                f"(target, backend_port) per destination (try {suggested})."
            )
        seen_intra[intra_key] = idx
        used = _collect_used_dsr_ports(d_type, raw_target, existing_rules, exclude_rule_id=rid or None)
        conflict_rule = used.get(eff_port)
        if conflict_rule is not None:
            ex_label = conflict_rule.get("port_range") or conflict_rule.get("port") or conflict_rule.get("id")
            suggested = suggest_free_dsr_port(
                d_type,
                raw_target,
                existing_rules,
                start_port=(eff_port + 1 if eff_port < 65535 else 24443),
                exclude_rule_id=rid or None,
            )
            return (
                f"Priority #{idx} ({d_type}): backend port {eff_port} on {raw_target} is already used by rule "
                f"'{conflict_rule.get('id')}' (:{ex_label}). Stateless DSR requires a unique backend port per rule "
                f"(try {suggested})."
            )
    return None


def is_valid_target(target: str) -> bool:
    """Strictly validates if a destination target is a valid IPv4, IPv6, or RFC hostname."""
    if not target or not isinstance(target, str):
        return False
    clean = target.strip().strip("[]")
    if not clean:
        return False
    # Check IPv4 or IPv6
    try:
        ipaddress.ip_address(clean)
        return True
    except ValueError:
        pass

    # If it is an all-numeric dotted quad that failed IP validation, it is invalid
    parts = clean.split(".")
    if all(p.isdigit() for p in parts):
        return False

    # Check RFC hostname (TLD cannot be purely numeric per RFC 3696)
    if HOSTNAME_REGEX.match(clean):
        if len(parts) > 1 and parts[-1].isdigit():
            return False
        return True
    return False


def validate_rule(body: dict) -> Tuple[bool, str]:
    """Validates forwarding rule schema and destination attributes (single port or NFTables range)."""
    if not isinstance(body, dict):
        return False, "Invalid JSON body"

    raw_port = body.get("port_range") if body.get("port_range") else body.get("port")
    raw_port_str = str(raw_port).strip() if raw_port is not None else ""
    if raw_port_str.startswith("!="):
        # Support shorthand `!= 22, 443, 1001` syntax -> normalize to all ports 1-65535 with exclusions
        shorthand_excl, excl_err = parse_excluded_ports(raw_port_str)
        if excl_err or not shorthand_excl:
            return False, excl_err or "Specify at least one valid port to exclude (e.g. '!= 22, 443')"
        start_p, end_p, port_range_str = 1, 65535, "1-65535"
        body["excluded_ports"] = shorthand_excl
    elif "excluded_ports" in body and body.get("excluded_ports") not in (None, "", []):
        parsed_excl, excl_err = parse_excluded_ports(body.get("excluded_ports"))
        if excl_err:
            return False, excl_err
        body["excluded_ports"] = parsed_excl
        if not raw_port_str:
            start_p, end_p, port_range_str = 1, 65535, "1-65535"
        else:
            start_p, end_p, port_range_str = parse_port_spec(raw_port)
            if start_p is None:
                return False, "Port must be between 1 and 65535 (or a valid range 'start-end')"
            if not port_range_str:
                return False, "Excluded ports (!=) require an inbound port range (e.g. 1-65535)"
    else:
        body.pop("excluded_ports", None)
        start_p, end_p, port_range_str = parse_port_spec(raw_port)
        if start_p is None:
            return False, "Port must be between 1 and 65535 (or a valid range 'start-end')"

    body["port"] = start_p
    if port_range_str:
        body["port_range"] = port_range_str
    else:
        body.pop("port_range", None)

    proto = str(body.get("protocol", "both")).lower()
    if proto not in ("tcp", "udp", "both"):
        return False, "Protocol must be 'tcp', 'udp', or 'both'"
    body["protocol"] = proto

    # Normalize and sanitize category (optional group name, max 48 chars, reject shell/injection chars)
    ok_cat, category, cat_err = validate_category_name(body.get("category", ""))
    if not ok_cat:
        return False, cat_err
    body["category"] = category

    # Sanitize created_at timestamp with NaN, Inf, and boundary protection
    try:
        created_at = float(body.get("created_at", 0))
        if created_at != created_at or created_at < 0 or created_at > 4102444800 or abs(created_at) == float("inf"):
            created_at = 0.0
    except (ValueError, TypeError):
        created_at = 0.0
    body["created_at"] = created_at

    # Validate optional per-rule failover/latency overrides
    if "force_override" in body and body.get("force_override") is not None:
        if isinstance(body.get("force_override"), bool):
            return False, "force_override must be a non-negative integer"
        try:
            fov = int(body.get("force_override", 0))
            if fov < 0:
                return False, "force_override cannot be negative"
            body["force_override"] = fov
        except (ValueError, TypeError):
            return False, "force_override must be a non-negative integer"

    if "active_priority" in body and body.get("active_priority") is not None:
        if isinstance(body.get("active_priority"), bool):
            return False, "active_priority must be a positive integer"
        try:
            ap = int(body.get("active_priority", 1))
            if ap < 1:
                return False, "active_priority must be 1 or greater"
            body["active_priority"] = ap
        except (ValueError, TypeError):
            return False, "active_priority must be a positive integer"

    if "max_primary_latency_ms" in body:
        raw_mpl = body.get("max_primary_latency_ms")
        if raw_mpl is None or raw_mpl == "":
            body.pop("max_primary_latency_ms", None)
        elif isinstance(raw_mpl, bool):
            return False, "max_primary_latency_ms must be an integer between 50 and 1000"
        else:
            try:
                mpl = int(raw_mpl)
                if not (50 <= mpl <= 1000):
                    return False, "max_primary_latency_ms must be between 50 and 1000"
                body["max_primary_latency_ms"] = mpl
            except (ValueError, TypeError):
                return False, "max_primary_latency_ms must be an integer between 50 and 1000"

    if "failover_policy" in body or "failover_params" in body:
        ok_fp, err_fp, clean_fp, clean_fparams = validate_failover_policy_config(
            body.get("failover_policy"),
            body.get("failover_params"),
            allow_inherit=True,
        )
        if not ok_fp:
            return False, err_fp
        if clean_fp == "inherit" and "failover_policy" not in body:
            body.pop("failover_policy", None)
        else:
            body["failover_policy"] = clean_fp
        if clean_fparams:
            body["failover_params"] = clean_fparams
        else:
            body.pop("failover_params", None)

    dests = body.get("destinations", [])
    if not isinstance(dests, list) or len(dests) == 0:
        return False, "At least one destination is required"

    for d in dests:
        if not isinstance(d, dict):
            return False, "Invalid destination item"
        d["comment"] = sanitize_comment(d.get("comment", ""))
        lb_enabled = _coerce_bool(d.get("lb_enabled"), False)

        # Peek at type early so LB pools can auto-sync primary target before top-level validation
        raw_d_type = str(d.get("type", "")).lower().strip()
        if lb_enabled:
            if not raw_d_type:
                raw_d_type = "nftables" if port_range_str else "nginx"
            if raw_d_type not in LB_SUPPORTED_TYPES:
                return False, f"Load balancing is only supported for 'nftables' and 'nginx' (not '{raw_d_type}')"
            d["type"] = raw_d_type
            raw_lb_targets = d.get("lb_targets")
            if not isinstance(raw_lb_targets, list) or len(raw_lb_targets) < 2:
                return False, "Load balancing requires at least 2 backend targets"
            if len(raw_lb_targets) > MAX_LB_TARGETS:
                return False, f"Load-balanced pool cannot exceed {MAX_LB_TARGETS} targets"

            valid_modes = VALID_LB_MODES_NFT if raw_d_type == "nftables" else VALID_LB_MODES_NGINX
            lb_mode = str(d.get("lb_mode") or "ip_hash").lower().strip()
            if lb_mode not in valid_modes:
                return False, f"Invalid load-balancing mode '{lb_mode}' for {raw_d_type}. Allowed: {', '.join(valid_modes)}"
            d["lb_enabled"] = True
            d["lb_mode"] = lb_mode

            seen_endpoints: Set[Tuple[str, Any]] = set()
            nft_ip_versions: Set[int] = set()
            range_port_modes: Set[str] = set()
            enabled_members_count = 0
            sanitized_members: List[Dict[str, Any]] = []

            for m_idx, m in enumerate(raw_lb_targets):
                if not isinstance(m, dict):
                    return False, f"Invalid load-balance target item at #{m_idx + 1}"
                m_target = str(m.get("target", "")).strip()
                if not m_target:
                    return False, f"Load-balance target #{m_idx + 1} cannot be empty"
                if any(c in m_target for c in ";&|`$ \t\n\r<>\"'"):
                    return False, f"Load-balance target #{m_idx + 1} contains invalid characters"
                if not is_valid_target(m_target):
                    return False, f"Invalid load-balance target '{m_target}'. Must be a valid IPv4, IPv6, or hostname"

                clean_m_target = m_target.strip("[]")
                if raw_d_type == "nftables":
                    try:
                        m_ip_obj = ipaddress.ip_address(clean_m_target)
                        nft_ip_versions.add(m_ip_obj.version)
                    except ValueError:
                        return False, f"NFTables load-balance target must be a valid IPv4 or IPv6 address (got '{m_target}')"
                    if len(nft_ip_versions) > 1:
                        return False, "NFTables load-balanced pool requires all targets to use the same IP version (all IPv4 or all IPv6)"

                raw_mport = m.get("port_range") if m.get("port_range") else m.get("port")
                m_obj: Dict[str, Any] = {
                    "target": clean_m_target,
                    "enabled": _coerce_bool(m.get("enabled"), True),
                    "comment": sanitize_comment(m.get("comment", ""))
                }
                if m_obj["enabled"]:
                    enabled_members_count += 1

                if raw_mport is None or str(raw_mport).strip() == "":
                    m_obj["port"] = start_p
                    if port_range_str:
                        m_obj["port_range"] = port_range_str
                        range_port_modes.add("range")
                else:
                    m_sp, _, m_range_str = parse_port_spec(raw_mport)
                    if m_sp is None:
                        return False, f"Load-balance target #{m_idx + 1} port must be between 1 and 65535 (or a valid matching range)"
                    if m_range_str:
                        if raw_d_type != "nftables":
                            return False, f"Destination port range '{m_range_str}' is only supported for 'nftables'"
                        if not port_range_str or m_range_str != port_range_str:
                            return False, f"NFTables outbound port range must match inbound range ({port_range_str or start_p}) or be a single target port"
                        m_obj["port"] = m_sp
                        m_obj["port_range"] = m_range_str
                        range_port_modes.add("range")
                    else:
                        m_obj["port"] = m_sp
                        if port_range_str:
                            range_port_modes.add("fixed")

                if port_range_str and raw_d_type == "nftables" and len(range_port_modes) > 1:
                    return False, "NFTables range load-balanced pool requires all targets to either preserve the 1:1 range or target a single port"

                ep_key = (clean_m_target.lower(), m_obj.get("port_range") or m_obj["port"])
                if ep_key in seen_endpoints:
                    return False, f"Duplicate backend endpoint '{clean_m_target}:{ep_key[1]}' in load-balanced pool"
                seen_endpoints.add(ep_key)

                try:
                    m_weight = int(m.get("weight", 1))
                except (ValueError, TypeError):
                    return False, f"Load-balance target #{m_idx + 1} weight must be an integer"
                if m_weight < 1 or m_weight > 100:
                    return False, f"Load-balance target #{m_idx + 1} weight must be between 1 and 100"
                m_obj["weight"] = m_weight

                raw_m_iface = str(m.get("tunnel_iface") or "").strip()
                if raw_m_iface and raw_d_type == "nftables":
                    if not IFACE_NAME_REGEX.match(raw_m_iface):
                        return False, f"Invalid tunnel interface '{raw_m_iface}' on load-balance target #{m_idx + 1}"
                    m_obj["tunnel_iface"] = raw_m_iface

                sanitized_members.append(m_obj)

            if enabled_members_count < 1:
                return False, "Load-balanced pool must have at least 1 enabled target"

            d["lb_targets"] = sanitized_members
            primary_m = next((x for x in sanitized_members if x["enabled"]), sanitized_members[0])
            d["target"] = primary_m["target"]
            d["port"] = primary_m["port"]
            if primary_m.get("port_range"):
                d["port_range"] = primary_m["port_range"]
            else:
                d.pop("port_range", None)
            if primary_m.get("tunnel_iface") and not d.get("tunnel_iface"):
                d["tunnel_iface"] = primary_m["tunnel_iface"]
        else:
            d.pop("lb_enabled", None)
            d.pop("lb_mode", None)
            d.pop("lb_targets", None)

        target = str(d.get("target", "")).strip()
        if not target:
            return False, "Destination target cannot be empty"

        # Disallow control characters or shell injection hazards
        if any(c in target for c in ";&|`$ \t\n\r<>\"'"):
            return False, "Destination target contains invalid characters"

        if not is_valid_target(target):
            return False, f"Invalid destination target '{target}'. Must be a valid IPv4, IPv6, or hostname"

        d_type = str(d.get("type", "")).lower().strip()
        if not d_type:
            clean_t = target.strip("[]")
            if port_range_str:
                d_type = "nftables"
            elif ":" in clean_t:
                d_type = "haproxy"
            elif clean_t.startswith("10.") or clean_t.startswith("192.168.") or clean_t.startswith("172."):
                d_type = "nftables"
            else:
                d_type = "nginx"
            d["type"] = d_type
        elif d_type not in VALID_DEST_TYPES:
            return False, "Destination type must be 'haproxy', 'nftables', 'nftables_dsr', 'nftables_dsr_relay', 'nftables_dsr_synack', 'nftables_dsr_direct', or 'nginx'"
        d["type"] = d_type

        if port_range_str and not is_nftables_type(d_type):
            return False, f"Port ranges / exclusions ({port_range_str}) are only supported for 'nftables' destinations (not '{d_type}')"

        if d_type in ("nftables_dsr_synack", "nftables_dsr_direct"):
            if port_range_str or body.get("excluded_ports"):
                return False, f"Port ranges / exclusions are not supported for '{d_type}' (single TCP or TCP+UDP port only)"
            if proto not in ("tcp", "both"):
                return False, "NFTables DSR (SYN-ACK / Direct) supports TCP or TCP+UDP only — set rule protocol to 'tcp' or 'both'"

        target_ip_obj = None
        if d_type == "haproxy":
            clean_target = target.strip("[]")
            try:
                ip_obj = ipaddress.ip_address(clean_target)
                if ip_obj.version != 6:
                    return False, f"HAProxy destination target must be a valid IPv6 address (got IPv4 '{target}')"
            except ValueError:
                return False, f"HAProxy destination target must be a valid IPv6 address (got '{target}')"
        elif is_nftables_type(d_type):
            # NFTables kernel rules require raw numeric IPv4 or IPv6 addresses.
            # Hostnames/domains cause syntax errors during atomic ruleset commit ('nft -c -f').
            clean_target = target.strip("[]")
            try:
                target_ip_obj = ipaddress.ip_address(clean_target)
            except ValueError:
                return False, f"NFTables destination target must be a valid IPv4 or IPv6 address (got '{target}')"
            if d_type in ("nftables_dsr_synack", "nftables_dsr_direct") and target_ip_obj.version != 4:
                return False, f"'{d_type}' currently supports IPv4 targets only (got IPv6 '{target}')"

        raw_dport = d.get("port_range") if d.get("port_range") else d.get("port")
        if raw_dport is None or str(raw_dport).strip() == "":
            d["port"] = start_p
            if port_range_str:
                d["port_range"] = port_range_str
            else:
                d.pop("port_range", None)
        else:
            d_sp, d_ep, d_range_str = parse_port_spec(raw_dport)
            if d_sp is None:
                return False, "Destination port must be between 1 and 65535 (or a valid matching range)"
            if d_range_str:
                if not is_nftables_type(d_type):
                    return False, f"Destination port range '{d_range_str}' is only supported for 'nftables' (not '{d_type}')"
                if not port_range_str or d_range_str != port_range_str:
                    return False, f"NFTables outbound port range must match inbound range ({port_range_str or start_p}) or be a single target port"
                d["port"] = d_sp
                d["port_range"] = d_range_str
            else:
                if d_type == "nftables_dsr" and (port_range_str or d_sp != start_p):
                    return False, f"NFTables DSR (stateless) requires destination port to match inbound port ({port_range_str or start_p})"
                d["port"] = d_sp
                d.pop("port_range", None)

        prio = d.get("priority", 1)
        try:
            prio = int(prio)
            if prio < 1:
                return False, "Destination priority must be 1 or greater"
            d["priority"] = prio
        except (ValueError, TypeError):
            return False, "Destination priority must be a valid integer"

        d["enabled"] = _coerce_bool(d.get("enabled"), True)
        d["is_relay"] = _coerce_bool(d.get("is_relay"), False)

        # Optional custom outbound tunnel interface (NFTables masquerade + ping -I isolation)
        raw_iface = str(d.get("tunnel_iface") or "").strip()
        if raw_iface:
            if d_type not in ("nftables", "nftables_dsr", "nftables_dsr_synack"):
                d.pop("tunnel_iface", None)
            elif not IFACE_NAME_REGEX.match(raw_iface):
                return False, f"Invalid tunnel interface '{raw_iface}'. Must be 1-15 alphanumeric, '.', '_', or '-' characters"
            else:
                d["tunnel_iface"] = raw_iface
        else:
            d.pop("tunnel_iface", None)

        # DSR fields: spoof_ip (required for nftables_dsr_relay / nftables_dsr_direct,
        # optional ingress IP filter/rewrite for nftables_dsr / nftables_dsr_synack),
        # ingress_iface (optional for nftables_dsr_relay, required for nftables_dsr_direct),
        # snat_ip (optional explicit SNAT IP for nftables_dsr_relay).
        raw_spoof_ip = str(d.get("spoof_ip") or "").strip().strip("[]")
        if d_type in ("nftables_dsr", "nftables_dsr_relay", "nftables_dsr_synack", "nftables_dsr_direct"):
            if raw_spoof_ip:
                try:
                    spoof_obj = ipaddress.ip_address(raw_spoof_ip)
                except ValueError:
                    return False, f"Invalid Spoof/Ingress IP '{raw_spoof_ip}'. Must be a valid IPv4 or IPv6 address"
                if target_ip_obj is not None and spoof_obj.version != target_ip_obj.version:
                    return False, f"Spoof/Ingress IP '{raw_spoof_ip}' must match target IP version (IPv{target_ip_obj.version})"
                d["spoof_ip"] = raw_spoof_ip
            elif d_type == "nftables_dsr_relay":
                return False, "NFTables DSR Relay requires 'spoof_ip' (the Iran/ingress server public IP)"
            elif d_type == "nftables_dsr_direct":
                return False, "NFTables DSR Direct requires 'spoof_ip' (the Iran/ingress server public IP)"
            else:
                d.pop("spoof_ip", None)
        else:
            d.pop("spoof_ip", None)

        raw_in_iface = str(d.get("ingress_iface") or "").strip()
        if d_type in ("nftables_dsr_relay", "nftables_dsr_direct"):
            if raw_in_iface:
                if not IFACE_NAME_REGEX.match(raw_in_iface):
                    return False, f"Invalid inbound tunnel interface '{raw_in_iface}'. Must be 1-15 alphanumeric, '.', '_', or '-' characters"
                d["ingress_iface"] = raw_in_iface
            elif d_type == "nftables_dsr_direct":
                return False, "NFTables DSR Direct (Outside) requires 'ingress_iface' (the tunnel interface receiving traffic from Iran)"
            else:
                d.pop("ingress_iface", None)
        else:
            d.pop("ingress_iface", None)

        raw_snat_ip = str(d.get("snat_ip") or "").strip().strip("[]")
        if d_type == "nftables_dsr_relay" and raw_snat_ip:
            try:
                snat_obj = ipaddress.ip_address(raw_snat_ip)
            except ValueError:
                return False, f"Invalid SNAT IP '{raw_snat_ip}'. Must be a valid IPv4 or IPv6 address"
            if target_ip_obj is not None and snat_obj.version != target_ip_obj.version:
                return False, f"SNAT IP '{raw_snat_ip}' must match target IP version (IPv{target_ip_obj.version})"
            d["snat_ip"] = raw_snat_ip
        else:
            d.pop("snat_ip", None)

        # Optional 3rd-hop Exit Server relay (used on Outside DSR Direct to splice local tunnel traffic to a remote exit node)
        raw_exit_target = str(d.get("exit_target") or "").strip().strip("[]")
        if d_type == "nftables_dsr_direct" and raw_exit_target:
            try:
                ipaddress.ip_address(raw_exit_target)
            except ValueError:
                return False, f"Invalid 3rd-hop Exit Server IP '{raw_exit_target}'. Must be a valid IPv4 or IPv6 address"
            d["exit_target"] = raw_exit_target
            raw_exit_port = d.get("exit_port")
            if raw_exit_port is None or str(raw_exit_port).strip() == "":
                d["exit_port"] = start_p
            else:
                ep_val, _, ep_range = parse_port_spec(raw_exit_port)
                if ep_val is None or ep_range:
                    return False, "3rd-hop Exit Port must be a valid single port (1-65535)"
                d["exit_port"] = ep_val
            local_bind_p = int(d.get("port") or start_p)
            if raw_exit_target == clean_target and int(d["exit_port"]) == local_bind_p:
                return False, "3rd-hop Exit Server cannot point to the same local tunnel IP and port (self-loop)"
            raw_dsr_eng = d.get("dsr_exit_engine")
            if raw_dsr_eng is not None and str(raw_dsr_eng).strip() != "":
                clean_eng = str(raw_dsr_eng).strip().lower()
                if clean_eng not in VALID_DSR_EXIT_ENGINE_OVERRIDES:
                    return False, f"Invalid dsr_exit_engine '{raw_dsr_eng}'. Allowed: inherit, haproxy, kernel_tc"
                d["dsr_exit_engine"] = clean_eng
            else:
                d.pop("dsr_exit_engine", None)
        else:
            d.pop("exit_target", None)
            d.pop("exit_port", None)
            d.pop("dsr_exit_engine", None)

    return True, ""


def is_haproxy_listening(port: int) -> bool:
    """Returns True if the process currently listening on port is HAProxy (which XForwarder manages)."""
    try:
        res = subprocess.run(["ss", "-tlpn", f"sport = :{port}"], capture_output=True, text=True, timeout=1.0)
        if "haproxy" in res.stdout.lower():
            return True
    except Exception:
        pass
    return False


def is_nginx_listening(port: int) -> bool:
    """Returns True if the process currently listening on port is Nginx (which XForwarder manages)."""
    try:
        res = subprocess.run(["ss", "-tlpn", f"sport = :{port}"], capture_output=True, text=True, timeout=1.0)
        if "nginx" in res.stdout.lower():
            return True
    except Exception:
        pass
    return False


def is_port_in_use_by_external_service(port: int, current_rule_id: str, existing_rules: list) -> bool:
    """Checks if a port is actively bound by an external non-managed process."""
    for r in existing_rules:
        if r.get("id") == current_rule_id and r.get("port") == port:
            return False
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.2)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                if is_haproxy_listening(port) or is_nginx_listening(port):
                    return False
                return True
    except Exception:
        pass
    return False


def sanitize_config_for_api(cfg: Optional[dict]) -> dict:
    """Returns a copy of configuration with password hashes and API key hashes redacted."""
    if not isinstance(cfg, dict):
        return {}
    clean = json.loads(json.dumps(cfg))
    web = clean.get("web")
    if isinstance(web, dict):
        auth = web.get("auth")
        if isinstance(auth, dict) and "password_hash" in auth:
            auth.pop("password_hash", None)
        if isinstance(web.get("api_keys"), list):
            safe_keys = []
            for k in web["api_keys"]:
                if isinstance(k, dict):
                    k_copy = {fn: fv for fn, fv in k.items() if fn != "key_hash"}
                    safe_keys.append(k_copy)
            web["api_keys"] = safe_keys
    return clean


def export_config_data(cfg: Optional[dict] = None) -> dict:
    """Returns a sanitized export representation of the configuration, omitting sensitive credentials."""
    if cfg is None:
        cfg = load_config()
    return {
        "_comment": "XForwarder Configuration Backup",
        "exported_at": int(time.time()),
        "version": cfg.get("schema_version", 3),
        "wan_interface": cfg.get("wan_interface", "auto"),
        "check_interval_seconds": cfg.get("check_interval_seconds", 8),
        "probe_count": cfg.get("probe_count", 10),
        "probe_interval_ms": cfg.get("probe_interval_ms", 200),
        "quality_window_seconds": cfg.get("quality_window_seconds", 300),
        "failure_threshold": cfg.get("failure_threshold", 3),
        "recovery_threshold": cfg.get("recovery_threshold", 3),
        "fast_failover_enabled": cfg.get("fast_failover_enabled", True),
        "max_acceptable_loss": cfg.get("max_acceptable_loss", 25),
        "critical_loss_percent": cfg.get("critical_loss_percent", 30),
        "cooldown_seconds": cfg.get("cooldown_seconds", 60),
        "min_hold_seconds": cfg.get("min_hold_seconds", 600),
        "switch_confirm_seconds": cfg.get("switch_confirm_seconds", 120),
        "hysteresis_percent": cfg.get("hysteresis_percent", 20),
        "loss_penalty_weight": cfg.get("loss_penalty_weight", 20),
        "jitter_penalty_weight": cfg.get("jitter_penalty_weight", 2),
        "priority_bias_ms": cfg.get("priority_bias_ms", 0),
        "fast_probe_burst": cfg.get("fast_probe_burst", 5),
        "target_probe_interval_seconds": cfg.get("target_probe_interval_seconds", 60),
        "fast_liveness_interval_seconds": cfg.get("fast_liveness_interval_seconds", 15),
        "max_primary_latency_ms": cfg.get("max_primary_latency_ms", 150),
        "dsr_ct_sync_enabled": bool(cfg.get("dsr_ct_sync_enabled", False)),
        "dsr_ct_sync_idle_seconds": cfg.get("dsr_ct_sync_idle_seconds", 180),
        "default_dsr_exit_engine": cfg.get("default_dsr_exit_engine", "haproxy"),
        "default_failover_policy": cfg.get("default_failover_policy", "balanced"),
        "default_failover_params": cfg.get("default_failover_params", dict(DEFAULT_FAILOVER_PARAMS)),
        "rules": cfg.get("rules", [])
    }


def import_config_data(imported_raw: Any, mode: str = "merge") -> Tuple[bool, str, dict]:
    """Validates, migrates, backs up, and applies an imported configuration dictionary or rules list."""
    if mode not in ("merge", "replace"):
        mode = "merge"

    # Support raw JSON string, rules array, or single rule dict as valid import payload
    if isinstance(imported_raw, str):
        try:
            imported_raw = json.loads(imported_raw)
        except Exception as e:
            return False, f"Invalid JSON string payload: Must be a valid JSON object or rules array ({e})", {}

    if isinstance(imported_raw, list):
        imported_raw = {"rules": imported_raw}
    elif isinstance(imported_raw, dict) and "rules" not in imported_raw and (
        "port" in imported_raw or "port_range" in imported_raw or "excluded_ports" in imported_raw
    ):
        imported_raw = {"rules": [imported_raw]}
    elif not isinstance(imported_raw, dict):
        return False, "Invalid configuration payload. Must be a JSON object, rules array, or rule object.", {}

    raw_rules_input = imported_raw.get("rules") if isinstance(imported_raw.get("rules"), list) else []
    explicit_ids_by_idx = [
        str(item.get("id") or "").strip() if isinstance(item, dict) else ""
        for item in raw_rules_input
    ]
    imported_cfg, _ = migrate_and_normalize_config(imported_raw)
    imported_rules = imported_cfg.get("rules", [])
    if not isinstance(imported_rules, list):
        return False, "'rules' property must be a list", {}

    current_cfg = load_config()
    web_port = current_cfg.get("web", {}).get("port", 8090)

    validated_rules = []
    seen_rules: List[dict] = []
    seen_ids: Set[str] = {
        str(r.get("id")) for r in imported_rules
        if isinstance(r, dict) and r.get("id")
    }
    for r_idx, r in enumerate(imported_rules):
        if not isinstance(r, dict):
            continue
        sp, ep, prange = get_rule_port_bounds(r)
        if sp is None:
            return False, f"Invalid port number/range: {r.get('port_range') or r.get('port')}", {}
        label = f"!={','.join(map(str, r['excluded_ports']))}" if r.get("excluded_ports") else (prange or str(sp))
        if not r.get("excluded_ports") and sp <= web_port <= ep:
            return False, f"Port {web_port} is reserved for the XForwarder Web Dashboard", {}
        if any(rules_ports_overlap(r, existing_r) for existing_r in seen_rules):
            if sp == ep and any(get_rule_port_bounds(er)[:2] == (sp, ep) for er in seen_rules):
                return False, f"Duplicate port {label} found in imported rules", {}
            return False, f"Duplicate port range {label} overlaps another rule in imported rules", {}
        seen_rules.append(r)

        # Preserve whether caller explicitly pinned an ID before migrate_and_normalize_config auto-filled one
        explicit_id = explicit_ids_by_idx[r_idx] if r_idx < len(explicit_ids_by_idx) else ""
        if not r.get("id"):
            r["id"] = _disambiguate_rule_id(f"rule-{label}", seen_ids)
        r["_explicit_id"] = explicit_id
        if "active_priority" not in r:
            r["active_priority"] = 1

        valid, err = validate_rule(r)
        if not valid:
            return False, f"Rule for port {label} is invalid: {err}", {}
        validated_rules.append(r)

    if mode == "replace":
        for vr in validated_rules:
            vr.pop("_explicit_id", None)
        candidate_rules = list(validated_rules)
    else:  # merge
        current_rules = current_cfg.get("rules", [])
        candidate_rules = [json.loads(json.dumps(r)) for r in current_rules if isinstance(r, dict)]
        merge_ids: Set[str] = {str(r.get("id")) for r in candidate_rules if r.get("id")}
        for vr in validated_rules:
            explicit_id = str(vr.pop("_explicit_id", "") or "")
            conflict_indices = [
                idx for idx, existing_r in enumerate(candidate_rules)
                if rules_ports_overlap(vr, existing_r)
                or (explicit_id and str(existing_r.get("id") or "") == explicit_id)
            ]
            if conflict_indices:
                first_idx = conflict_indices[0]
                for drop_idx in reversed(conflict_indices[1:]):
                    dropped_id = str(candidate_rules[drop_idx].get("id") or "")
                    candidate_rules.pop(drop_idx)
                    if dropped_id:
                        merge_ids.discard(dropped_id)
                old_id = str(candidate_rules[first_idx].get("id") or "")
                if not explicit_id:
                    if old_id:
                        merge_ids.discard(old_id)
                    vr["id"] = _disambiguate_rule_id(str(vr.get("id") or f"rule-{vr.get('port_range') or vr.get('port')}"), merge_ids)
                else:
                    if old_id and old_id != explicit_id:
                        merge_ids.discard(old_id)
                    merge_ids.add(explicit_id)
                candidate_rules[first_idx] = vr
            else:
                vr_id = str(vr.get("id") or "")
                if not vr_id or vr_id in merge_ids:
                    sp, _, prange = get_rule_port_bounds(vr)
                    lbl = (
                        f"!={','.join(map(str, vr['excluded_ports']))}"
                        if vr.get("excluded_ports") else (prange or str(sp or vr.get("port") or "0"))
                    )
                    vr["id"] = _disambiguate_rule_id(f"rule-{lbl}", merge_ids)
                else:
                    merge_ids.add(vr_id)
                candidate_rules.append(vr)

    for idx, cr in enumerate(candidate_rules):
        other_rules = candidate_rules[:idx] + candidate_rules[idx + 1:]
        dsr_err = find_dsr_backend_conflict(cr, other_rules)
        if dsr_err:
            return False, dsr_err, {}

    # Atomic Pre-Update Backup
    cfg_path = get_config_path()
    bak_path = f"{cfg_path}.bak.{int(time.time())}"
    try:
        bak_tmp = f"{bak_path}.tmp.{os.getpid()}"
        with open(bak_tmp, "w", encoding="utf-8") as bf:
            json.dump(current_cfg, bf, indent=2, ensure_ascii=False)
        os.replace(bak_tmp, bak_path)
    except Exception as e:
        print(f"[WARN] Failed to write pre-import backup {bak_path}: {e}", file=sys.stderr)

    current_cfg["rules"] = candidate_rules
    if mode == "replace":
        if "wan_interface" in imported_cfg and imported_cfg["wan_interface"]:
            current_cfg["wan_interface"] = imported_cfg["wan_interface"]
        for param in (
            "check_interval_seconds", "failure_threshold", "recovery_threshold",
            "fast_failover_enabled", "max_acceptable_loss", "cooldown_seconds",
            "hysteresis_percent", "loss_penalty_weight", "fast_probe_burst",
            "probe_count", "probe_interval_ms", "quality_window_seconds",
            "critical_loss_percent", "min_hold_seconds", "switch_confirm_seconds",
            "jitter_penalty_weight", "priority_bias_ms",
            "target_probe_interval_seconds", "fast_liveness_interval_seconds",
            "max_primary_latency_ms", "dsr_ct_sync_enabled", "dsr_ct_sync_idle_seconds",
            "default_dsr_exit_engine",
            "default_failover_policy", "default_failover_params",
        ):
            if param in imported_cfg:
                current_cfg[param] = imported_cfg[param]

    if save_config(current_cfg):
        return True, "", {
            "mode": mode,
            "count": len(current_cfg.get("rules", [])),
            "imported_count": len(validated_rules),
            "backup": os.path.basename(bak_path)
        }
    return False, "Failed to save configuration", {}


_BULK_TUNNEL_IFACE_TYPES = ("nftables", "nftables_dsr", "nftables_dsr_synack")
_BULK_INGRESS_IFACE_TYPES = ("nftables_dsr_relay", "nftables_dsr_direct")
_BULK_SPOOF_IP_TYPES = ("nftables_dsr", "nftables_dsr_relay", "nftables_dsr_synack", "nftables_dsr_direct")
_CONFIG_MUTATION_LOCK = threading.RLock()


def get_rule_effective_id(rule: dict) -> str:
    """Returns canonical rule ID, deriving a deterministic fallback when id is missing."""
    if not isinstance(rule, dict):
        return ""
    raw_id = str(rule.get("id") or "").strip()
    if raw_id:
        return raw_id
    excl = rule.get("excluded_ports")
    if isinstance(excl, list) and excl:
        return f"rule-excl-{'-'.join(str(p) for p in excl[:5])}"
    label = str(rule.get("port_range") or rule.get("port") or "").strip()
    return f"rule-{label}" if label else ""


def get_rule_all_ids(rule: dict) -> List[str]:
    """Collects explicit and derived rule IDs for matching and runtime state cleanup."""
    if not isinstance(rule, dict):
        return []
    ids: List[str] = []
    raw_id = str(rule.get("id") or "").strip()
    if raw_id:
        ids.append(raw_id)
    excl = rule.get("excluded_ports")
    prange = str(rule.get("port_range") or "").strip()
    port = rule.get("port")
    if isinstance(excl, list) and excl:
        ids.append(f"rule-excl-{'-'.join(str(p) for p in excl[:5])}")
        ids.append(f"rule-!={','.join(str(p) for p in excl[:4])}")
    if prange:
        ids.append(f"rule-{prange}")
    if port is not None and str(port).strip():
        ids.append(f"rule-{port}")
    return [i for i in dict.fromkeys(ids) if i]


def rule_matches_target_id(rule: dict, target_id: str) -> bool:
    """Matches a rule by explicit ID or, when explicit ID is missing/empty, by fallback IDs."""
    if not isinstance(rule, dict):
        return False
    target = unquote(str(target_id or "")).strip()
    if not target:
        return False
    raw_id = str(rule.get("id") or "").strip()
    if raw_id:
        return raw_id == target
    candidates = set(get_rule_all_ids(rule))
    prange = str(rule.get("port_range") or "").strip()
    port = rule.get("port")
    if prange:
        candidates.add(prange)
    if port is not None and str(port).strip():
        candidates.add(str(port).strip())
    return target in candidates


def find_rule_index(rules: List[dict], target_id: str) -> Optional[int]:
    """Finds a rule index by exact ID first, then derived ID, then port/range fallback."""
    target = unquote(str(target_id or "")).strip()
    if not target or not isinstance(rules, list):
        return None
    for idx, r in enumerate(rules):
        if isinstance(r, dict) and str(r.get("id") or "").strip() == target:
            return idx
    for idx, r in enumerate(rules):
        if isinstance(r, dict) and rule_matches_target_id(r, target):
            return idx
    for idx, r in enumerate(rules):
        if not isinstance(r, dict):
            continue
        if str(r.get("port") or "").strip() == target or str(r.get("port_range") or "").strip() == target:
            return idx
    return None


def _bulk_active_dest_sig(rule: dict) -> Tuple[Any, ...]:
    """Captures active forwarding signature of a rule to decide if conntrack flush is required."""
    ap = int(rule.get("active_priority", 1) or 1)
    dests = rule.get("destinations") or []
    active_d = next((d for d in dests if int(d.get("priority", 1) or 1) == ap and d.get("enabled", True)), None)
    if not active_d:
        active_d = next((d for d in dests if d.get("enabled", True)), None)
    if not active_d:
        return (str(rule.get("protocol", "both")), ap, int(rule.get("force_override", 0) or 0), None)
    lb_sig = tuple(
        (str(m.get("target") or ""), m.get("port_range") or m.get("port"), bool(m.get("enabled", True)))
        for m in (active_d.get("lb_targets") or [])
        if isinstance(m, dict)
    ) if active_d.get("lb_enabled") else ()
    return (
        str(rule.get("protocol", "both")),
        ap,
        int(rule.get("force_override", 0) or 0),
        str(active_d.get("type") or ""),
        str(active_d.get("target") or ""),
        active_d.get("port_range") or active_d.get("port"),
        str(active_d.get("spoof_ip") or ""),
        str(active_d.get("tunnel_iface") or ""),
        str(active_d.get("ingress_iface") or ""),
        str(active_d.get("exit_target") or ""),
        active_d.get("exit_port"),
        str(active_d.get("dsr_exit_engine") or "inherit"),
        bool(active_d.get("proxy_protocol", False)),
        bool(active_d.get("enabled", True)),
        lb_sig,
    )


def _bulk_strip_incompatible_fields(dest: dict, new_type: str) -> None:
    """Strips destination fields that are structurally invalid for `new_type`."""
    if new_type not in _BULK_TUNNEL_IFACE_TYPES:
        dest.pop("tunnel_iface", None)
    if new_type not in _BULK_SPOOF_IP_TYPES:
        dest.pop("spoof_ip", None)
    if new_type not in _BULK_INGRESS_IFACE_TYPES:
        dest.pop("ingress_iface", None)
    if new_type != "nftables_dsr_relay":
        dest.pop("snat_ip", None)
    if new_type != "nftables_dsr_direct":
        dest.pop("exit_target", None)
        dest.pop("exit_port", None)
        dest.pop("dsr_exit_engine", None)


def _bulk_dest_matches(dest: dict, match_mode: str, match_ip: str, match_prio: Optional[int]) -> bool:
    """Determines whether a destination entry matches the bulk selector."""
    if match_mode == "all_paths":
        return True
    if match_mode == "by_priority":
        return match_prio is not None and int(dest.get("priority", 1) or 1) == match_prio
    if match_mode == "by_ip":
        if not match_ip:
            return False
        if _clean_dsr_target(dest.get("target")) == match_ip:
            return True
        if dest.get("lb_enabled") and isinstance(dest.get("lb_targets"), list):
            return any(_clean_dsr_target(m.get("target")) == match_ip for m in dest["lb_targets"] if isinstance(m, dict))
        return False
    return False


def _bulk_apply_dest_patch(
    dest: dict,
    rule: dict,
    dest_patch: Dict[str, Any],
    match_mode: str,
    match_ip: str,
) -> Tuple[bool, Optional[str], List[str]]:
    """Applies opt-in `dest_patch` fields onto a single destination dict. Returns (ok, err, notes)."""
    notes: List[str] = []
    old_type = str(dest.get("type") or "haproxy").lower().strip()
    type_changed = False
    eff_type = old_type

    if "type" in dest_patch and dest_patch["type"] is not None:
        req_type = str(dest_patch["type"]).lower().strip()
        if req_type not in VALID_DEST_TYPES:
            return False, f"Invalid destination type '{req_type}'", notes
        if req_type != old_type:
            if _coerce_bool(dest.get("lb_enabled"), False) and req_type not in LB_SUPPORTED_TYPES:
                return False, f"Cannot convert Load-Balanced pool to '{req_type}' (LB supports nftables and nginx only)", notes
            dest["type"] = req_type
            eff_type = req_type
            type_changed = True
            _bulk_strip_incompatible_fields(dest, eff_type)

    is_lb = _coerce_bool(dest.get("lb_enabled"), False) and eff_type in LB_SUPPORTED_TYPES
    matched_lb_indices: List[int] = []
    if is_lb and match_mode == "by_ip" and match_ip:
        matched_lb_indices = [
            mi for mi, m in enumerate(dest.get("lb_targets") or [])
            if isinstance(m, dict) and _clean_dsr_target(m.get("target")) == match_ip
        ]

    if "target" in dest_patch and dest_patch["target"] is not None:
        new_target = str(dest_patch["target"]).strip()
        if not new_target:
            return False, "Destination target cannot be empty", notes
        if is_lb:
            if match_mode == "by_ip" and match_ip:
                replaced_any = False
                for mi in matched_lb_indices:
                    dest["lb_targets"][mi]["target"] = new_target.strip("[]")
                    replaced_any = True
                if replaced_any:
                    primary_m = next((m for m in dest["lb_targets"] if isinstance(m, dict) and m.get("enabled", True)), dest["lb_targets"][0])
                    dest["target"] = str(primary_m.get("target") or new_target).strip("[]")
                    notes.append(f"LB member {match_ip} -> {new_target}")
            else:
                return False, "Destination uses Load Balancing; match by specific IP to replace a backend IP", notes
        else:
            dest["target"] = new_target

    port_mode = str(dest_patch.get("port_mode") or "").lower().strip()
    if not port_mode and ("port" in dest_patch or "port_range" in dest_patch):
        port_mode = "explicit"

    rule_sp, _, rule_prange = get_rule_port_bounds(rule)
    if port_mode == "match_inbound":
        dest["port"] = rule_sp
        if rule_prange:
            dest["port_range"] = rule_prange
        else:
            dest.pop("port_range", None)
    elif port_mode == "explicit":
        raw_p = dest_patch.get("port_range") if dest_patch.get("port_range") else dest_patch.get("port")
        if raw_p is None or str(raw_p).strip() == "":
            dest["port"] = rule_sp
            if rule_prange:
                dest["port_range"] = rule_prange
            else:
                dest.pop("port_range", None)
        else:
            p_sp, _, p_range = parse_port_spec(raw_p)
            if p_sp is None:
                return False, f"Invalid destination port '{raw_p}'", notes
            dest["port"] = p_sp
            if p_range:
                dest["port_range"] = p_range
            else:
                dest.pop("port_range", None)

    if "tunnel_iface" in dest_patch:
        raw_if = str(dest_patch.get("tunnel_iface") or "").strip()
        if eff_type in _BULK_TUNNEL_IFACE_TYPES:
            if is_lb and eff_type == "nftables" and match_mode == "by_ip" and matched_lb_indices:
                for mi in matched_lb_indices:
                    m = dest["lb_targets"][mi]
                    if raw_if:
                        m["tunnel_iface"] = raw_if
                    else:
                        m.pop("tunnel_iface", None)
            if raw_if:
                dest["tunnel_iface"] = raw_if
            else:
                dest.pop("tunnel_iface", None)
        elif not type_changed:
            notes.append(f"tunnel_iface skipped (not used by {eff_type})")

    if "ingress_iface" in dest_patch:
        raw_in_if = str(dest_patch.get("ingress_iface") or "").strip()
        if eff_type in _BULK_INGRESS_IFACE_TYPES:
            if raw_in_if:
                dest["ingress_iface"] = raw_in_if
            else:
                dest.pop("ingress_iface", None)
        elif not type_changed:
            notes.append(f"ingress_iface skipped (not used by {eff_type})")

    if "spoof_ip" in dest_patch:
        raw_sp_ip = str(dest_patch.get("spoof_ip") or "").strip()
        if eff_type in _BULK_SPOOF_IP_TYPES:
            if raw_sp_ip:
                dest["spoof_ip"] = raw_sp_ip
            else:
                dest.pop("spoof_ip", None)
        elif not type_changed:
            notes.append(f"spoof_ip skipped (not used by {eff_type})")

    if "snat_ip" in dest_patch:
        raw_sn_ip = str(dest_patch.get("snat_ip") or "").strip()
        if eff_type == "nftables_dsr_relay":
            if raw_sn_ip:
                dest["snat_ip"] = raw_sn_ip
            else:
                dest.pop("snat_ip", None)
        elif not type_changed:
            notes.append(f"snat_ip skipped (not used by {eff_type})")

    if "exit_target" in dest_patch or "exit_port" in dest_patch:
        if eff_type == "nftables_dsr_direct":
            if "exit_target" in dest_patch:
                raw_et = str(dest_patch.get("exit_target") or "").strip()
                if raw_et:
                    dest["exit_target"] = raw_et
                else:
                    dest.pop("exit_target", None)
                    dest.pop("exit_port", None)
                    dest.pop("dsr_exit_engine", None)
            if "exit_port" in dest_patch and dest.get("exit_target"):
                raw_ep = dest_patch.get("exit_port")
                if raw_ep is None or str(raw_ep).strip() == "":
                    dest["exit_port"] = rule_sp
                else:
                    dest["exit_port"] = raw_ep
        elif not type_changed:
            notes.append(f"exit_target skipped (not used by {eff_type})")

    if "dsr_exit_engine" in dest_patch and dest_patch["dsr_exit_engine"] is not None:
        req_eng = str(dest_patch.get("dsr_exit_engine") or "").strip().lower()
        if req_eng not in VALID_DSR_EXIT_ENGINE_OVERRIDES:
            return False, f"Invalid dsr_exit_engine '{req_eng}'", notes
        if eff_type == "nftables_dsr_direct" and dest.get("exit_target"):
            dest["dsr_exit_engine"] = req_eng
        elif not type_changed:
            notes.append("dsr_exit_engine skipped (requires nftables_dsr_direct with exit_target)")

    if "enabled" in dest_patch and dest_patch["enabled"] is not None:
        dest["enabled"] = _coerce_bool(dest_patch["enabled"], True)

    if "proxy_protocol" in dest_patch and dest_patch["proxy_protocol"] is not None:
        dest["proxy_protocol"] = _coerce_bool(dest_patch["proxy_protocol"], False)

    if "is_relay" in dest_patch and dest_patch["is_relay"] is not None:
        dest["is_relay"] = _coerce_bool(dest_patch["is_relay"], False)

    if "comment" in dest_patch and dest_patch["comment"] is not None:
        dest["comment"] = sanitize_comment(dest_patch["comment"])

    return True, None, notes


def apply_bulk_rules_patch(cfg: Dict[str, Any], payload: Any, dry_run: bool = False) -> Tuple[bool, int, Dict[str, Any]]:
    """
    Validates and applies heterogeneous bulk rule/destination edits across selected rules.
    Supports live preflight dry-run preview, atomic strict mode, and skip_incompatible mode.
    Returns (ok, http_status, result_dict).
    """
    if not isinstance(cfg, dict):
        return False, 500, {"ok": False, "error": "Invalid configuration state"}
    if not isinstance(payload, dict):
        return False, 400, {"ok": False, "error": "Invalid JSON body"}

    raw_ids = payload.get("rule_ids")
    if not isinstance(raw_ids, list) or len(raw_ids) == 0:
        return False, 400, {"ok": False, "error": "rule_ids list is required"}
    if len(raw_ids) > 5000:
        return False, 400, {"ok": False, "error": "Too many rule_ids in single batch (max 5000)"}

    conflict_policy = str(payload.get("conflict_policy") or "strict").strip().lower()
    if conflict_policy not in ("strict", "skip_incompatible"):
        return False, 400, {"ok": False, "error": "conflict_policy must be 'strict' or 'skip_incompatible'"}

    dest_action = str(payload.get("dest_action") or "update").strip().lower()
    if dest_action not in ("update", "add_priority", "remove_matching"):
        return False, 400, {"ok": False, "error": "dest_action must be 'update', 'add_priority', or 'remove_matching'"}

    match_cfg = payload.get("match") if isinstance(payload.get("match"), dict) else {}
    match_mode = str(match_cfg.get("mode") or "by_ip").strip().lower()
    if match_mode not in ("by_ip", "by_priority", "all_paths", "rule_only"):
        return False, 400, {"ok": False, "error": "match.mode must be 'by_ip', 'by_priority', 'all_paths', or 'rule_only'"}

    dest_patch = payload.get("dest_patch") if isinstance(payload.get("dest_patch"), dict) else {}
    rule_patch = payload.get("rule_patch") if isinstance(payload.get("rule_patch"), dict) else {}

    match_ip = _clean_dsr_target(match_cfg.get("target_ip"))
    match_prio: Optional[int] = None
    if match_mode == "by_priority":
        try:
            match_prio = int(match_cfg.get("priority", 1))
            if match_prio < 1:
                raise ValueError()
        except (ValueError, TypeError):
            return False, 400, {"ok": False, "error": "match.priority must be a positive integer"}
    elif match_mode == "by_ip" and (dest_action == "remove_matching" or (dest_action == "update" and bool(dest_patch))) and not match_ip:
        return False, 400, {"ok": False, "error": "match.target_ip is required when match.mode is 'by_ip'"}

    insert_pos = str(payload.get("insert_position") or "append").strip().lower()
    if insert_pos not in ("append", "primary"):
        insert_pos = "append"

    orig_rules = cfg.get("rules", [])
    if not isinstance(orig_rules, list):
        orig_rules = []

    working_rules = json.loads(json.dumps(orig_rules))
    selected_indices: List[int] = []
    seen_idx: Set[int] = set()
    missing_ids: List[str] = []

    for rid in raw_ids:
        rid_str = str(rid or "").strip()
        if not rid_str:
            continue
        idx = find_rule_index(working_rules, rid_str)
        if idx is None:
            missing_ids.append(rid_str)
        elif idx not in seen_idx:
            seen_idx.add(idx)
            selected_indices.append(idx)

    if not selected_indices:
        return False, 404, {"ok": False, "error": "No matching rules found for rule_ids", "missing_ids": missing_ids}

    results: List[Dict[str, Any]] = []
    for mid in missing_ids:
        results.append({
            "rule_id": mid,
            "port": mid,
            "status": "skipped" if conflict_policy == "skip_incompatible" else "error",
            "error": f"Rule '{mid}' not found",
            "notes": [],
        })

    candidate_by_idx: Dict[int, dict] = {}
    meta_by_idx: Dict[int, Dict[str, Any]] = {}

    for idx in selected_indices:
        orig_rule = orig_rules[idx]
        cand = json.loads(json.dumps(orig_rule))
        rid = get_rule_effective_id(cand) or str(cand.get("port") or idx)
        port_lbl = (
            f"!={','.join(str(p) for p in cand['excluded_ports'][:4])}"
            if cand.get("excluded_ports")
            else str(cand.get("port_range") or cand.get("port") or rid)
        )

        notes: List[str] = []
        rule_err: Optional[str] = None
        mutated = False

        # 1. Apply rule-level patches (protocol, category, max_primary_latency_ms)
        if "protocol" in rule_patch and rule_patch["protocol"] is not None:
            new_proto = str(rule_patch["protocol"]).strip().lower()
            if str(cand.get("protocol", "both")).lower() != new_proto:
                cand["protocol"] = new_proto
                mutated = True
                notes.append(f"protocol={new_proto}")

        if "category" in rule_patch and rule_patch["category"] is not None:
            new_cat = str(rule_patch["category"]).strip()
            if str(cand.get("category") or "") != new_cat:
                cand["category"] = new_cat
                mutated = True
                notes.append(f"category='{new_cat}'" if new_cat else "category cleared")

        if "max_primary_latency_ms" in rule_patch:
            raw_mpl = rule_patch["max_primary_latency_ms"]
            if raw_mpl is None or str(raw_mpl).strip() == "":
                if "max_primary_latency_ms" in cand:
                    cand.pop("max_primary_latency_ms", None)
                    mutated = True
                    notes.append("max_primary_latency_ms reset")
            else:
                if cand.get("max_primary_latency_ms") != raw_mpl:
                    cand["max_primary_latency_ms"] = raw_mpl
                    mutated = True
                    notes.append(f"max_primary_latency_ms={raw_mpl}")

        if "failover_policy" in rule_patch or "failover_params" in rule_patch:
            eff_pol_arg = rule_patch.get("failover_policy") if "failover_policy" in rule_patch else cand.get("failover_policy", "inherit")
            eff_params_arg = rule_patch.get("failover_params") if "failover_params" in rule_patch else cand.get("failover_params")
            ok_fp, err_fp, clean_fp, clean_fparams = validate_failover_policy_config(
                eff_pol_arg,
                eff_params_arg,
                allow_inherit=True,
            )
            if not ok_fp:
                rule_err = err_fp
            else:
                if clean_fp == "inherit" and not clean_fparams:
                    if "failover_policy" in cand or "failover_params" in cand:
                        cand.pop("failover_policy", None)
                        cand.pop("failover_params", None)
                        mutated = True
                        notes.append("policy=inherit")
                else:
                    if cand.get("failover_policy", "inherit") != clean_fp:
                        cand["failover_policy"] = clean_fp
                        mutated = True
                        notes.append(f"policy={clean_fp}")
                    if clean_fparams:
                        if cand.get("failover_params") != clean_fparams:
                            cand["failover_params"] = clean_fparams
                            mutated = True
                            if f"policy={clean_fp}" not in notes:
                                notes.append("policy params updated")
                    elif "failover_params" in cand:
                        cand.pop("failover_params", None)
                        mutated = True

        # 2. Apply destination mutations
        dests = cand.get("destinations")
        if not isinstance(dests, list):
            dests = []
            cand["destinations"] = dests

        if dest_action == "add_priority":
            if not dest_patch.get("target"):
                rule_err = "Target IP/host is required when adding a new priority path"
            else:
                r_sp, _, r_prange = get_rule_port_bounds(cand)
                new_d: Dict[str, Any] = {
                    "priority": 1,
                    "type": str(dest_patch.get("type") or ("nftables" if r_prange else "haproxy")).lower().strip(),
                    "target": str(dest_patch.get("target") or "").strip(),
                    "port": r_sp,
                    "comment": sanitize_comment(dest_patch.get("comment", "")),
                    "proxy_protocol": _coerce_bool(dest_patch.get("proxy_protocol"), False),
                    "is_relay": _coerce_bool(dest_patch.get("is_relay"), False),
                    "enabled": _coerce_bool(dest_patch.get("enabled"), True),
                }
                if r_prange:
                    new_d["port_range"] = r_prange
                patch_copy = dict(dest_patch)
                if "port_mode" not in patch_copy and "port" not in patch_copy and "port_range" not in patch_copy:
                    patch_copy["port_mode"] = "match_inbound"
                ok_d, err_d, d_notes = _bulk_apply_dest_patch(new_d, cand, patch_copy, "all_paths", "")
                notes.extend(d_notes)
                if not ok_d:
                    rule_err = err_d
                else:
                    if insert_pos == "primary":
                        dests.insert(0, new_d)
                        # Shift active_priority/force_override so live sessions stay on the existing path until probed.
                        if int(cand.get("active_priority", 1) or 1) >= 1:
                            cand["active_priority"] = int(cand.get("active_priority", 1) or 1) + 1
                        if int(cand.get("force_override", 0) or 0) > 0:
                            cand["force_override"] = int(cand.get("force_override", 0) or 0) + 1
                    else:
                        dests.append(new_d)
                    for di, dd in enumerate(dests, start=1):
                        dd["priority"] = di
                    mutated = True
                    notes.append(f"added priority #{1 if insert_pos == 'primary' else len(dests)}")

        elif dest_action == "remove_matching":
            if match_mode == "rule_only":
                notes.append("No destination matched (rule_only)")
            else:
                kept: List[dict] = []
                removed_prios: Set[int] = set()
                for dd in sorted(dests, key=lambda x: int(x.get("priority", 1) or 1)):
                    p_num = int(dd.get("priority", 1) or 1)
                    if _bulk_dest_matches(dd, match_mode, match_ip, match_prio):
                        removed_prios.add(p_num)
                    else:
                        kept.append(dd)
                if removed_prios:
                    if len(kept) == 0:
                        rule_err = f"Cannot remove all destinations from port :{port_lbl} (at least 1 required)"
                    else:
                        old_ap = int(cand.get("active_priority", 1) or 1)
                        old_fo = int(cand.get("force_override", 0) or 0)
                        prio_remap: Dict[int, int] = {}
                        for new_p, dd in enumerate(kept, start=1):
                            prio_remap[int(dd.get("priority", 1) or 1)] = new_p
                            dd["priority"] = new_p
                        cand["destinations"] = kept
                        if old_fo > 0:
                            cand["force_override"] = prio_remap.get(old_fo, 0)
                        if old_ap in prio_remap:
                            cand["active_priority"] = prio_remap[old_ap]
                        else:
                            first_en = next((d for d in kept if d.get("enabled", True)), kept[0])
                            cand["active_priority"] = int(first_en.get("priority", 1) or 1)
                        mutated = True
                        notes.append(f"removed {len(removed_prios)} path(s)")
                else:
                    notes.append("No matching path on rule")

        else:  # "update"
            if match_mode != "rule_only" and dest_patch:
                matched_count = 0
                for dd in dests:
                    if _bulk_dest_matches(dd, match_mode, match_ip, match_prio):
                        matched_count += 1
                        ok_d, err_d, d_notes = _bulk_apply_dest_patch(dd, cand, dest_patch, match_mode, match_ip)
                        for dn in d_notes:
                            if dn not in notes:
                                notes.append(dn)
                        if not ok_d:
                            rule_err = err_d
                            break
                        mutated = True
                if matched_count == 0:
                    notes.append("No matching path on rule")

        # 3. Apply force_override & ensure active_priority / force_override integrity
        if not rule_err and "force_override" in rule_patch and rule_patch["force_override"] is not None:
            try:
                fv = int(rule_patch["force_override"])
                if fv < 0:
                    raise ValueError()
            except (ValueError, TypeError):
                rule_err = "force_override must be a non-negative integer"
            else:
                if fv > 0:
                    target_d = next((d for d in dests if int(d.get("priority", 1) or 1) == fv), None)
                    if not target_d:
                        rule_err = f"Cannot force Priority #{fv} on :{port_lbl} (priority does not exist)"
                    elif not _coerce_bool(target_d.get("enabled"), True):
                        rule_err = f"Cannot force Priority #{fv} on :{port_lbl} (priority is disabled)"
                    else:
                        if cand.get("force_override") != fv or cand.get("active_priority") != fv:
                            cand["force_override"] = fv
                            cand["active_priority"] = fv
                            mutated = True
                            notes.append(f"forced P#{fv}")
                else:
                    if int(cand.get("force_override", 0) or 0) != 0:
                        cand["force_override"] = 0
                        mutated = True
                        notes.append("auto failover")

        if not rule_err:
            # Guard against active_priority or force_override pointing to a disabled destination
            fo_now = int(cand.get("force_override", 0) or 0)
            if fo_now > 0:
                fo_dest = next((d for d in dests if int(d.get("priority", 1) or 1) == fo_now), None)
                if not fo_dest or not _coerce_bool(fo_dest.get("enabled"), True):
                    cand["force_override"] = 0
                    mutated = True
                    notes.append("cleared force_override on disabled path")

            ap_now = int(cand.get("active_priority", 1) or 1)
            ap_dest = next((d for d in dests if int(d.get("priority", 1) or 1) == ap_now), None)
            if not ap_dest or not _coerce_bool(ap_dest.get("enabled"), True):
                enabled_dest = next((d for d in sorted(dests, key=lambda x: int(x.get("priority", 1) or 1)) if _coerce_bool(d.get("enabled"), True)), None)
                if enabled_dest:
                    cand["active_priority"] = int(enabled_dest.get("priority", 1) or 1)
                    mutated = True
                    notes.append(f"fallback to P#{cand['active_priority']}")
                else:
                    notes.append("all paths disabled (traffic paused)")

        # 4. Run authoritative per-rule validator
        if not rule_err:
            is_valid, val_err = validate_rule(cand)
            if not is_valid:
                rule_err = val_err

        if rule_err:
            meta_by_idx[idx] = {
                "rule_id": rid,
                "port": port_lbl,
                "status": "error",
                "error": rule_err,
                "notes": notes,
            }
        elif cand == orig_rule or not mutated:
            meta_by_idx[idx] = {
                "rule_id": rid,
                "port": port_lbl,
                "status": "unchanged",
                "error": None,
                "notes": notes or ["No changes needed"],
            }
        else:
            candidate_by_idx[idx] = cand
            meta_by_idx[idx] = {
                "rule_id": rid,
                "port": port_lbl,
                "status": "ready",
                "error": None,
                "notes": notes,
            }

    # 5. Cross-rule port-overlap & DSR backend collision check across the post-edit ruleset
    final_rules = json.loads(json.dumps(working_rules))
    for idx, cand in candidate_by_idx.items():
        final_rules[idx] = cand

    for idx in list(candidate_by_idx.keys()):
        cand = final_rules[idx]
        other_rules = [r for j, r in enumerate(final_rules) if j != idx and isinstance(r, dict)]
        overlap_rule = next((ov for ov in other_rules if rules_ports_overlap(cand, ov)), None)
        if overlap_rule is not None:
            ov_lbl = overlap_rule.get("port_range") or overlap_rule.get("port")
            meta_by_idx[idx]["status"] = "error"
            meta_by_idx[idx]["error"] = (
                f"Port / range {meta_by_idx[idx]['port']} overlaps with rule "
                f"'{overlap_rule.get('id')}' ({ov_lbl})"
            )
            if conflict_policy == "skip_incompatible":
                final_rules[idx] = json.loads(json.dumps(orig_rules[idx]))
                candidate_by_idx.pop(idx, None)
            continue
        dsr_err = find_dsr_backend_conflict(cand, other_rules)
        if dsr_err:
            meta_by_idx[idx]["status"] = "error"
            meta_by_idx[idx]["error"] = dsr_err
            if conflict_policy == "skip_incompatible":
                # Revert this colliding rule in final_rules so earlier accepted rules stay conflict-free
                final_rules[idx] = json.loads(json.dumps(orig_rules[idx]))
                candidate_by_idx.pop(idx, None)

    for idx in selected_indices:
        info = dict(meta_by_idx[idx])
        if conflict_policy == "skip_incompatible" and info["status"] == "error":
            info["status"] = "skipped"
        results.append(info)

    ready_count = sum(1 for r in results if r["status"] == "ready")
    unchanged_count = sum(1 for r in results if r["status"] == "unchanged")
    error_count = sum(1 for r in results if r["status"] in ("error", "skipped"))

    if dry_run:
        # Preflight always returns HTTP 200 for structurally valid requests so UI renders per-port errors cleanly.
        first_err = next((r["error"] for r in results if r.get("error")), None)
        return True, 200, {
            "ok": True,
            "dry_run": True,
            "conflict_policy": conflict_policy,
            "has_conflicts": error_count > 0,
            "can_apply": (error_count == 0 or conflict_policy == "skip_incompatible"),
            "first_error": first_err,
            "summary": {
                "total_selected": len(selected_indices) + len(missing_ids),
                "ready_count": ready_count,
                "unchanged_count": unchanged_count,
                "error_count": sum(1 for r in results if r["status"] == "error"),
                "skipped_count": sum(1 for r in results if r["status"] == "skipped"),
                "updated_count": ready_count,
            },
            "results": results,
        }

    if conflict_policy == "strict" and error_count > 0:
        first_err = next((r["error"] for r in results if r.get("error")), "Bulk validation failed")
        summary = {
            "total_selected": len(selected_indices) + len(missing_ids),
            "ready_count": ready_count,
            "unchanged_count": unchanged_count,
            "error_count": error_count,
            "skipped_count": 0,
            "updated_count": 0,
        }
        return False, 409, {
            "ok": False,
            "error": first_err,
            "dry_run": False,
            "conflict_policy": conflict_policy,
            "summary": summary,
            "results": results,
        }

    # Track state updates & conntrack flushes for accepted mutations
    state_updates: Dict[str, dict] = {}
    conntrack_flush_ports: List[Any] = []
    for idx, cand in candidate_by_idx.items():
        orig_r = orig_rules[idx]
        rid = get_rule_effective_id(cand)
        if (
            cand.get("active_priority") != orig_r.get("active_priority")
            or cand.get("force_override") != orig_r.get("force_override")
        ):
            state_updates[rid] = {
                "active_priority": cand.get("active_priority", 1),
                "force_override": cand.get("force_override", 0),
                "last_switch_time": 0,
                "cooldown_remaining": 0,
            }
        if _bulk_active_dest_sig(cand) != _bulk_active_dest_sig(orig_r):
            p_spec = cand.get("port_range") or cand.get("port")
            if p_spec is not None:
                conntrack_flush_ports.append(p_spec)

    if ready_count == 0:
        return True, 200, {
            "ok": True,
            "dry_run": False,
            "conflict_policy": conflict_policy,
            "updated_count": 0,
            "unchanged_count": unchanged_count,
            "skipped_count": sum(1 for r in results if r["status"] == "skipped"),
            "results": results,
            "state_updates": {},
            "conntrack_flush_ports": [],
        }

    # Atomic pre-bulk-edit backup before persisting changes
    bak_name = _write_pre_mutation_backup(cfg)

    cfg["rules"] = final_rules
    if not save_config(cfg):
        return False, 500, {"ok": False, "error": "Failed to save configuration"}

    return True, 200, {
        "ok": True,
        "dry_run": False,
        "conflict_policy": conflict_policy,
        "updated_count": ready_count,
        "unchanged_count": unchanged_count,
        "skipped_count": sum(1 for r in results if r["status"] == "skipped"),
        "backup": bak_name,
        "results": results,
        "state_updates": state_updates,
        "conntrack_flush_ports": conntrack_flush_ports,
    }


def validate_category_name(raw_value: Any, allow_empty: bool = True, allow_reserved: bool = True) -> Tuple[bool, str, str]:
    """Normalizes and validates a rule category name against length and injection guards."""
    if isinstance(raw_value, (dict, list, bool)):
        return False, "", "Category name must be a string"
    category = "" if raw_value is None else str(raw_value).strip()
    if not allow_reserved and category == "__uncategorized__":
        return False, "", "Reserved category name"
    if len(category) > 48:
        return False, "", "Category name must not exceed 48 characters"
    if any(c in category for c in "<>\";`$\\") or any(ord(c) < 32 for c in category):
        return False, "", "Category name contains invalid characters"
    if not allow_empty and not category:
        return False, "", "Category name cannot be empty"
    return True, category, ""


def _write_pre_mutation_backup(cfg: dict) -> str:
    """Writes an atomic timestamped backup of cfg before bulk/category mutations."""
    cfg_path = get_config_path()
    bak_path = f"{cfg_path}.bak.{int(time.time())}"
    try:
        bak_dir = os.path.dirname(bak_path)
        if bak_dir:
            os.makedirs(bak_dir, exist_ok=True)
        bak_tmp = f"{bak_path}.tmp.{os.getpid()}"
        with open(bak_tmp, "w", encoding="utf-8") as bf:
            json.dump(cfg, bf, indent=2, ensure_ascii=False)
        os.replace(bak_tmp, bak_path)
    except Exception as e:
        print(f"[WARN] Failed to write pre-mutation backup {bak_path}: {e}", file=sys.stderr)
    return os.path.basename(bak_path)


def rename_rule_category(
    cfg: dict,
    old_category: Any,
    new_category: Any,
    allow_merge: bool = True,
) -> Tuple[bool, int, Dict[str, Any]]:
    """Atomically renames (or merges) a rule category across all matching rules."""
    if isinstance(old_category, (dict, list, bool)):
        return False, 400, {"ok": False, "error": "old_category must be a string"}

    raw_old = "" if old_category is None else str(old_category).strip()
    old_cat = "" if raw_old == "__uncategorized__" else raw_old

    ok_new, new_cat, err_msg = validate_category_name(new_category, allow_empty=True, allow_reserved=False)
    if not ok_new:
        return False, 400, {"ok": False, "error": err_msg}

    rules = cfg.get("rules")
    if not isinstance(rules, list):
        rules = []

    matching_indices = [
        idx for idx, r in enumerate(rules)
        if isinstance(r, dict) and str(r.get("category") or "").strip() == old_cat
    ]
    if not matching_indices:
        label = old_cat or "Uncategorized"
        return False, 404, {"ok": False, "error": f"No rules found in category '{label}'"}

    if old_cat == new_cat:
        return True, 200, {
            "ok": True,
            "updated_count": 0,
            "merged": False,
            "existing_count": 0,
            "old_category": old_cat,
            "new_category": new_cat,
        }

    existing_count = 0
    if new_cat:
        existing_count = sum(
            1 for idx, r in enumerate(rules)
            if isinstance(r, dict) and idx not in matching_indices and str(r.get("category") or "").strip() == new_cat
        )
    if existing_count > 0 and not allow_merge:
        return False, 409, {
            "ok": False,
            "error": f"Category '{new_cat}' already exists ({existing_count} ports)",
            "exists": True,
            "existing_count": existing_count,
        }

    bak_name = _write_pre_mutation_backup(cfg)
    for idx in matching_indices:
        rules[idx]["category"] = new_cat

    cfg["rules"] = rules
    if not save_config(cfg):
        return False, 500, {"ok": False, "error": "Failed to save configuration"}

    return True, 200, {
        "ok": True,
        "updated_count": len(matching_indices),
        "merged": bool(new_cat and existing_count > 0),
        "existing_count": existing_count,
        "old_category": old_cat,
        "new_category": new_cat,
        "backup": bak_name,
    }


def consolidate_dsr_direct_rules(
    cfg: Dict[str, Any],
    dry_run: bool = True,
    priority_order: Optional[List[str]] = None,
    category: Optional[str] = None,
    port: Optional[int] = None,
    exit_target: Optional[str] = None,
) -> Tuple[bool, int, Dict[str, Any]]:
    """
    Safely merges duplicate single-mode `nftables_dsr_direct` rules sharing the same
    `(category, port, protocol, spoof_ip, exit_target, exit_port)` into one multi-ingress rule
    with distinct `(ingress_iface, target, backend_port)` entries.
    Defaults to `dry_run=True` and writes an atomic backup before saving when `dry_run=False`.
    """
    if not isinstance(cfg, dict):
        return False, 400, {"ok": False, "error": "Invalid configuration object"}
    rules = cfg.get("rules", [])
    if not isinstance(rules, list):
        return False, 400, {"ok": False, "error": "Configuration rules must be a list"}

    norm_order: List[str] = []
    if priority_order is not None:
        if not isinstance(priority_order, list) or not all(isinstance(x, str) for x in priority_order):
            return False, 400, {"ok": False, "error": "priority_order must be a list of strings (ingress_iface or target IP)"}
        norm_order = [x.strip().strip("[]").lower() for x in priority_order if x.strip()]

    filter_cat = str(category).strip().lower() if category is not None else None
    filter_exit = str(exit_target).strip().strip("[]").lower() if exit_target is not None else None
    filter_port: Optional[int] = None
    if port is not None:
        if isinstance(port, bool):
            return False, 400, {"ok": False, "error": "Invalid port filter"}
        try:
            filter_port = int(port)
        except (TypeError, ValueError):
            return False, 400, {"ok": False, "error": "Invalid port filter"}
        if not (1 <= filter_port <= 65535):
            return False, 400, {"ok": False, "error": "port filter must be between 1 and 65535"}

    groups: Dict[Tuple[str, int, str, str, str, int], List[int]] = {}
    for idx, r in enumerate(rules):
        if not isinstance(r, dict):
            continue
        sp, ep, prange = get_rule_port_bounds(r)
        if sp is None or ep is None or prange or r.get("excluded_ports"):
            continue
        proto = str(r.get("protocol", "both")).lower().strip()
        if proto not in ("tcp", "both"):
            continue
        cat_clean = str(r.get("category") or "").strip()
        if filter_cat is not None and cat_clean.lower() != filter_cat:
            continue
        if filter_port is not None and sp != filter_port:
            continue
        dests = [d for d in (r.get("destinations") or []) if isinstance(d, dict)]
        en_dests = [d for d in dests if d.get("enabled", True)]
        if not en_dests:
            continue
        if not all(str(d.get("type") or "").lower().strip() == "nftables_dsr_direct" for d in en_dests):
            continue
        sig_set: Set[Tuple[str, str, int]] = set()
        valid_rule = True
        for d in en_dests:
            d_in = str(d.get("ingress_iface") or "").strip()
            d_spoof = str(d.get("spoof_ip") or "").strip().strip("[]").lower()
            d_exit = str(d.get("exit_target") or "").strip().strip("[]").lower()
            d_tgt = str(d.get("target") or "").strip().strip("[]")
            if not d_in or not d_spoof or not d_tgt:
                valid_rule = False
                break
            try:
                d_exit_p = int(d.get("exit_port") or sp) if d_exit else 0
            except (TypeError, ValueError):
                valid_rule = False
                break
            sig_set.add((d_spoof, d_exit, d_exit_p))
        if not valid_rule or len(sig_set) != 1:
            continue
        d_spoof, d_exit, d_exit_p = next(iter(sig_set))
        if filter_exit is not None and d_exit != filter_exit:
            continue
        gkey = (cat_clean.lower(), sp, proto, d_spoof, d_exit, d_exit_p)
        groups.setdefault(gkey, []).append(idx)

    merged_groups: List[Dict[str, Any]] = []
    skipped_groups: List[Dict[str, Any]] = []
    replacements: Dict[int, dict] = {}
    drop_indices: Set[int] = set()
    removed_rule_ids: List[str] = []
    state_updates: Dict[str, Dict[str, Any]] = {}

    for gkey, idx_list in groups.items():
        if len(idx_list) < 2:
            continue
        _, port_int, _, _, exit_tgt_key, _ = gkey
        canonical_id = f"rule-{port_int}"
        group_rules = [rules[i] for i in idx_list]
        canonical_idx = next(
            (i for i in idx_list if str(rules[i].get("id") or "") == canonical_id),
            idx_list[0],
        )
        canonical_rule = rules[canonical_idx]

        # Ensure every enabled destination across the group has distinct (target, backend_port) and ingress_iface
        seen_ep: Set[Tuple[str, int]] = set()
        seen_if: Set[str] = set()
        collision_reason = ""
        dest_entries: List[Tuple[Tuple[Any, ...], dict]] = []
        for pos, r_idx in enumerate(idx_list):
            r_obj = rules[r_idx]
            rid = str(r_obj.get("id") or f"rule-{port_int}-{pos}")
            try:
                c_at = float(r_obj.get("created_at", 0) or 0)
            except (TypeError, ValueError):
                c_at = 0.0
            is_canon = 0 if r_idx == canonical_idx else 1
            for d_pos, d in enumerate(r_obj.get("destinations") or []):
                if not isinstance(d, dict):
                    continue
                d_copy = json.loads(json.dumps(d))
                d_tgt_low = _clean_dsr_target(d_copy.get("target"))
                d_in_low = str(d_copy.get("ingress_iface") or "").strip().lower()
                try:
                    d_bp = int(d_copy.get("port") or port_int)
                except (TypeError, ValueError):
                    d_bp = port_int
                if d_copy.get("enabled", True):
                    if (d_tgt_low, d_bp) in seen_ep:
                        collision_reason = f"Duplicate endpoint {d_tgt_low}:{d_bp} in group for port {port_int}"
                        break
                    if d_in_low in seen_if:
                        collision_reason = f"Duplicate ingress_iface '{d_in_low}' in group for port {port_int}"
                        break
                    seen_ep.add((d_tgt_low, d_bp))
                    seen_if.add(d_in_low)
                if norm_order:
                    if d_in_low in norm_order:
                        ord_rank = (0, norm_order.index(d_in_low))
                    elif d_tgt_low in norm_order:
                        ord_rank = (0, norm_order.index(d_tgt_low))
                    else:
                        ord_rank = (1, len(norm_order))
                else:
                    ord_rank = (0, 0)
                try:
                    orig_p = int(d_copy.get("priority", d_pos + 1) or (d_pos + 1))
                except (TypeError, ValueError):
                    orig_p = d_pos + 1
                sort_key = (ord_rank, is_canon, c_at if c_at > 0 else float("inf"), rid, orig_p, d_pos)
                dest_entries.append((sort_key, d_copy))
            if collision_reason:
                break

        if collision_reason:
            skipped_groups.append({
                "port": port_int,
                "category": str(canonical_rule.get("category") or ""),
                "exit_target": exit_tgt_key,
                "rule_ids": [str(r.get("id") or "") for r in group_rules],
                "reason": collision_reason,
            })
            continue

        dest_entries.sort(key=lambda item: item[0])
        merged_dests = []
        for new_p, (_, d_copy) in enumerate(dest_entries, start=1):
            d_copy["priority"] = new_p
            merged_dests.append(d_copy)

        pos_created = [
            float(r.get("created_at", 0) or 0)
            for r in group_rules
            if isinstance(r.get("created_at", 0), (int, float)) and not isinstance(r.get("created_at"), bool) and float(r.get("created_at") or 0) > 0
        ]
        merged_rule = json.loads(json.dumps(canonical_rule))
        merged_rule["id"] = str(canonical_rule.get("id") or canonical_id)
        merged_rule["active_priority"] = 1
        merged_rule["force_override"] = 0
        merged_rule["created_at"] = min(pos_created) if pos_created else 0
        merged_rule["destinations"] = merged_dests

        ok_val, val_err = validate_rule(merged_rule)
        if not ok_val:
            skipped_groups.append({
                "port": port_int,
                "category": str(canonical_rule.get("category") or ""),
                "exit_target": exit_tgt_key,
                "rule_ids": [str(r.get("id") or "") for r in group_rules],
                "reason": f"Merged rule validation failed: {val_err}",
            })
            continue

        other_rules = [
            replacements.get(i, rules[i])
            for i in range(len(rules))
            if i not in idx_list and i not in drop_indices and isinstance(rules[i], dict)
        ]
        ov_rule = next((ov for ov in other_rules if rules_ports_overlap(merged_rule, ov)), None)
        if ov_rule is not None:
            skipped_groups.append({
                "port": port_int,
                "category": str(canonical_rule.get("category") or ""),
                "exit_target": exit_tgt_key,
                "rule_ids": [str(r.get("id") or "") for r in group_rules],
                "reason": f"Merged rule overlaps existing rule '{ov_rule.get('id')}'",
            })
            continue
        dsr_err = find_dsr_backend_conflict(merged_rule, other_rules)
        if dsr_err:
            skipped_groups.append({
                "port": port_int,
                "category": str(canonical_rule.get("category") or ""),
                "exit_target": exit_tgt_key,
                "rule_ids": [str(r.get("id") or "") for r in group_rules],
                "reason": dsr_err,
            })
            continue

        absorbed_ids = [
            str(rules[i].get("id") or "")
            for i in idx_list
            if i != canonical_idx and rules[i].get("id")
        ]
        replacements[canonical_idx] = merged_rule
        for i in idx_list:
            if i != canonical_idx:
                drop_indices.add(i)
        removed_rule_ids.extend(absorbed_ids)
        state_updates[merged_rule["id"]] = {
            "active_priority": 1,
            "last_force_override": 0,
            "last_switch_time": 0,
            "cooldown_remaining": 0,
        }
        merged_groups.append({
            "rule_id": merged_rule["id"],
            "port": port_int,
            "category": str(merged_rule.get("category") or ""),
            "exit_target": exit_tgt_key,
            "source_rule_ids": [str(r.get("id") or "") for r in group_rules],
            "removed_rule_ids": absorbed_ids,
            "destinations": [
                {
                    "priority": d.get("priority"),
                    "ingress_iface": d.get("ingress_iface", ""),
                    "target": d.get("target", ""),
                    "port": d.get("port", port_int),
                    "enabled": bool(d.get("enabled", True)),
                }
                for d in merged_dests
            ],
        })

    before_count = len(rules)
    after_count = before_count - len(drop_indices)
    payload: Dict[str, Any] = {
        "ok": True,
        "dry_run": bool(dry_run),
        "merged_count": len(merged_groups),
        "skipped_count": len(skipped_groups),
        "before_count": before_count,
        "after_count": after_count,
        "removed_rule_ids": removed_rule_ids,
        "merged_groups": merged_groups,
        "skipped_groups": skipped_groups,
        "backup": "",
    }
    if dry_run or not merged_groups:
        return True, 200, payload

    bak_name = _write_pre_mutation_backup(cfg)
    new_rules = [
        replacements.get(i, rules[i])
        for i in range(len(rules))
        if i not in drop_indices
    ]
    cfg["rules"] = new_rules
    if not save_config(cfg):
        return False, 500, {"ok": False, "error": "Failed to save configuration"}

    payload["backup"] = bak_name
    payload["state_updates"] = state_updates
    return True, 200, payload
