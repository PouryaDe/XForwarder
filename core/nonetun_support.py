#!/usr/bin/env python3
"""
XForwarder - NONE-TUN Support Module
Validation, CLI argument construction, rebuild metadata extraction, and
diagnostics for `tunnels/NONE-TUN/` (Raw IPX + Symmetric Spoof + Multi-Queue TUN).
"""

import re
import secrets
from typing import Any, Callable, Dict, List, Optional, Tuple

NONETUN_PROFILES = ("tcp", "udp", "icmp", "ipip", "gre", "bip")
NONETUN_ALGORITHMS = ("aes-256-gcm", "aes-128-gcm", "chacha20-poly1305")
NONETUN_TPACKET_PROFILES = ("lowlatency", "balanced", "fast", "capture")
NONETUN_DEFAULT_MTU = 1320
NONETUN_DEFAULT_PORT = 443
NONETUN_DEFAULT_HEALTH_PORT = 53


def _parse_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val in (None, ""):
        return default
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _parse_int(val: Any, default: int, min_val: int, max_val: int, label: str) -> Tuple[int, Optional[str]]:
    if val in (None, ""):
        return default, None
    if isinstance(val, bool):
        return default, f"{label} must be an integer"
    try:
        num = int(val)
    except (TypeError, ValueError):
        return default, f"{label} must be an integer"
    if not (min_val <= num <= max_val):
        return default, f"{label} must be between {min_val} and {max_val}"
    return num, None


def validate_nonetun_fields(
    raw: Dict[str, Any],
    clean: Dict[str, Any],
    tid: int,
    *,
    is_valid_ipv4: Callable[[str], bool],
    psk_regex: re.Pattern,
    half_spoof_allocator: Optional[Callable[[int], str]] = None,
) -> Tuple[bool, Optional[str]]:
    """Validates and normalizes `none_tun` payload fields into `clean`."""
    prof = str(raw.get("ipx_profile", "tcp") or "tcp").strip().lower()
    if prof not in NONETUN_PROFILES:
        return False, "NONE-TUN ipx_profile must be 'tcp', 'udp', 'icmp', 'ipip', 'gre', or 'bip'"
    clean["ipx_profile"] = prof

    alg = str(raw.get("algorithm", "aes-256-gcm") or "aes-256-gcm").strip().lower()
    if alg not in NONETUN_ALGORITHMS:
        return False, "NONE-TUN algorithm must be 'aes-256-gcm', 'aes-128-gcm', or 'chacha20-poly1305'"
    clean["algorithm"] = alg

    tp_prof = str(raw.get("tpacket_profile", "balanced") or "balanced").strip().lower()
    if tp_prof not in NONETUN_TPACKET_PROFILES:
        return False, "NONE-TUN tpacket_profile must be 'lowlatency', 'balanced', 'fast', or 'capture'"
    clean["tpacket_profile"] = tp_prof

    raw_dir = str(raw.get("direction", "direct") or "direct").strip().lower()
    if raw_dir not in ("direct", "reverse"):
        return False, "direction must be 'direct' or 'reverse'"
    clean["direction"] = raw_dir

    port, err_p = _parse_int(raw.get("port"), NONETUN_DEFAULT_PORT, 1, 65535, "NONE-TUN port")
    if err_p:
        return False, err_p
    clean["port"] = port

    hp, err_hp = _parse_int(raw.get("health_port"), NONETUN_DEFAULT_HEALTH_PORT, 0, 65535, "NONE-TUN health_port")
    if err_hp:
        return False, err_hp
    clean["health_port"] = hp

    if raw.get("mtu") in (None, ""):
        clean["mtu"] = NONETUN_DEFAULT_MTU

    encrypt = _parse_bool(raw.get("encrypt"), False)
    clean["encrypt"] = encrypt

    psk = str(raw.get("psk", "") or "").strip()
    if encrypt:
        psk = psk or f"xfwd-{secrets.token_hex(8)}"
        if not psk_regex.fullmatch(psk):
            return False, "NONE-TUN PSK must be 4-64 alphanumeric, '-' or '_' characters"
    clean["psk"] = psk

    ls = str(raw.get("local_spoof", "") or "").strip()
    rs = str(raw.get("remote_spoof", "") or "").strip()
    if bool(raw.get("half_spoof", False)):
        ls = ls or clean["iran_public_ip"]
        if not rs:
            rs = half_spoof_allocator(tid) if callable(half_spoof_allocator) else f"194.225.152.{tid}"
    elif ls and not rs:
        rs = clean["kharej_public_ip"]
    elif rs and not ls:
        ls = clean["iran_public_ip"]
    if ls and not is_valid_ipv4(ls):
        return False, "Invalid local_spoof IPv4"
    if rs and not is_valid_ipv4(rs):
        return False, "Invalid remote_spoof IPv4"
    clean["local_spoof"], clean["remote_spoof"] = ls, rs
    return True, None


def build_nonetun_install_args(role: str, cfg: Dict[str, Any]) -> List[str]:
    """Builds CLI flags for `tunnels/NONE-TUN/nonetun.sh --non-interactive --action install`."""
    encrypt = _parse_bool(cfg.get("encrypt"), False)
    args = [
        "--ipx-profile", str(cfg.get("ipx_profile", "tcp") or "tcp").lower(),
        "--direction", str(cfg.get("direction", "direct") or "direct").lower(),
        "--port", str(int(cfg.get("port") or NONETUN_DEFAULT_PORT)),
        "--health-port", str(int(cfg.get("health_port") if cfg.get("health_port") is not None else NONETUN_DEFAULT_HEALTH_PORT)),
        "--encrypt", "1" if encrypt else "0",
        "--tpacket-profile", str(cfg.get("tpacket_profile", "balanced") or "balanced").lower(),
    ]
    if encrypt and cfg.get("psk"):
        args.extend(["--psk", str(cfg["psk"])])
        if cfg.get("algorithm"):
            args.extend(["--algorithm", str(cfg["algorithm"]).lower()])
    ls = str(cfg.get("local_spoof", "") or "").strip()
    rs = str(cfg.get("remote_spoof", "") or "").strip()
    if ls and rs and (ls != cfg.get("iran_public_ip") or rs != cfg.get("kharej_public_ip")):
        args.extend([
            "--local-spoof", ls if role == "iran" else rs,
            "--remote-spoof", rs if role == "iran" else ls,
        ])
    return args


def attach_nonetun_pair_fields(pair_rec: Dict[str, Any], ep: Dict[str, Any], mrec_row: Optional[Dict[str, Any]]) -> None:
    """Copies `none_tun` metadata from discovered endpoints or managed records onto pair output."""
    pair_rec["ipx_profile"] = str(ep.get("ipx_profile") or (mrec_row or {}).get("ipx_profile") or "tcp").lower()
    hp = ep.get("health_port") if ep.get("health_port") is not None else (mrec_row or {}).get("health_port")
    pair_rec["health_port"] = int(hp) if hp not in (None, "") else NONETUN_DEFAULT_HEALTH_PORT
    enc = ep.get("encrypt") if ep.get("encrypt") is not None else (mrec_row or {}).get("encrypt")
    pair_rec["encrypt"] = _parse_bool(enc, False)
    pair_rec["algorithm"] = str(ep.get("algorithm") or (mrec_row or {}).get("algorithm") or "aes-256-gcm").lower()
    pair_rec["tpacket_profile"] = str(ep.get("tpacket_profile") or (mrec_row or {}).get("tpacket_profile") or "balanced").lower()


def attach_nonetun_record_fields(record: Dict[str, Any], deploy_cfg: Dict[str, Any]) -> None:
    """Persists `none_tun` attributes in `/etc/xforwarder/tunnels.json`."""
    record["ipx_profile"] = str(deploy_cfg.get("ipx_profile", "tcp") or "tcp").lower()
    record["health_port"] = int(deploy_cfg.get("health_port") if deploy_cfg.get("health_port") is not None else NONETUN_DEFAULT_HEALTH_PORT)
    record["encrypt"] = _parse_bool(deploy_cfg.get("encrypt"), False)
    record["algorithm"] = str(deploy_cfg.get("algorithm", "aes-256-gcm") or "aes-256-gcm").lower()
    record["tpacket_profile"] = str(deploy_cfg.get("tpacket_profile", "balanced") or "balanced").lower()


def populate_nonetun_rebuild_cfg(
    raw_cfg: Dict[str, Any],
    overrides: Dict[str, Any],
    ir_meta: Dict[str, Any],
    kh_meta: Dict[str, Any],
    ir_ep: Dict[str, Any],
    mrec: Optional[Dict[str, Any]],
    pick_fn: Callable[..., Any],
) -> None:
    """Populates `raw_cfg` for `none_tun` rebuild from live metadata and user overrides."""
    raw_cfg["ipx_profile"] = str(
        pick_fn(overrides.get("ipx_profile"), (mrec or {}).get("ipx_profile"), ir_meta.get("ipx_profile"), kh_meta.get("ipx_profile"), ir_ep.get("ipx_profile"), "tcp")
    ).lower()
    raw_cfg["health_port"] = pick_fn(
        overrides.get("health_port"), (mrec or {}).get("health_port"), ir_meta.get("health_port"), kh_meta.get("health_port"), ir_ep.get("health_port"), NONETUN_DEFAULT_HEALTH_PORT
    )
    if "encrypt" in overrides:
        raw_cfg["encrypt"] = _parse_bool(overrides.get("encrypt"), False)
    else:
        raw_cfg["encrypt"] = _parse_bool(
            pick_fn((mrec or {}).get("encrypt"), ir_meta.get("encrypt"), kh_meta.get("encrypt"), ir_ep.get("encrypt"), False),
            False,
        )
    raw_cfg["algorithm"] = str(
        pick_fn(overrides.get("algorithm"), (mrec or {}).get("algorithm"), ir_meta.get("algorithm"), kh_meta.get("algorithm"), ir_ep.get("algorithm"), "aes-256-gcm")
    ).lower()
    raw_cfg["tpacket_profile"] = str(
        pick_fn(overrides.get("tpacket_profile"), (mrec or {}).get("tpacket_profile"), ir_meta.get("tpacket_profile"), kh_meta.get("tpacket_profile"), ir_ep.get("tpacket_profile"), "balanced")
    ).lower()
    raw_cfg["psk"] = str(pick_fn(ir_meta.get("psk"), kh_meta.get("psk"), f"xfwd-{secrets.token_hex(8)}"))


def build_nonetun_diag_command() -> str:
    """Returns a shell check for the active `nonetunnel` daemon."""
    return "pgrep -x nonetunnel >/dev/null 2>&1 && echo NONETUN_UP=1 || echo NONETUN_UP=0"


def evaluate_nonetun_diag(stdout: str, side_label: str, port: int, svc_name: str, diagnosis: List[str]) -> None:
    """Appends human-readable diagnostic hints for `none_tun`."""
    up = "NONETUN_UP=1" in (stdout or "")
    if not up:
        diagnosis.append(f"{side_label}: nonetunnel daemon is not running — check journalctl -u {svc_name}.")
    else:
        diagnosis.append(f"{side_label}: nonetunnel active but peer unreachable — verify IPX profile/port {port}, spoof IPs, and firewall.")
