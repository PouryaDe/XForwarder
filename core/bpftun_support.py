#!/usr/bin/env python3
"""
XForwarder - BPF-TUN Support Module
Validation, CLI argument construction, rebuild metadata extraction, diagnostics,
and cross-node precompiled eBPF/control-binary synchronization for `tunnels/BPF-TUN/`.
"""

import base64
import io
import os
import re
import secrets
import shlex
import shutil
import tarfile
import tempfile
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from core.ssh_nodes import PRIMARY_NODE_ID, run_node_command, sync_directory_to_node
except ImportError:
    from ssh_nodes import PRIMARY_NODE_ID, run_node_command, sync_directory_to_node

BPFTUN_CARRIERS = ("esp-slim", "quic-udp", "fake-tcp")
BPFTUN_OVERHEAD_BY_CARRIER: Dict[str, int] = {
    "esp-slim": 28,
    "quic-udp": 33,
    "fake-tcp": 45,
}
BPFTUN_DEFAULT_MTU_BY_CARRIER: Dict[str, int] = {
    "esp-slim": 1420,
    "quic-udp": 1420,
    "fake-tcp": 1400,
}
BPFTUN_DEFAULT_PORT_BY_CARRIER: Dict[str, int] = {
    "esp-slim": 0,
    "quic-udp": 8443,
    "fake-tcp": 4433,
}

_SNI_SAFE_REGEX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,126}[A-Za-z0-9]$")
_KERNEL_REL_REGEX = re.compile(r"^(\d+)\.(\d+)")

_BPFTUN_V2_BASE_FILES = (
    "bpftun_kern_v2.o",
    "bpftun_kern_v2.o.sha256",
    "bpftun_kern_btf_v2.o",
    "bpftun_kern_btf_v2.o.sha256",
)
_BPFTUN_V2_FETCH_FILES = (
    "bpftun_kern_v2_f.o",
    "bpftun_kern_v2_f.o.sha256",
    "bpftun_kern_btf_v2_f.o",
    "bpftun_kern_btf_v2_f.o.sha256",
)
_BPFTUN_MAX_ARTIFACT_BYTES = 8 * 1024 * 1024


def _kernel_supports_bpf_fetch(kernel_release: str) -> bool:
    """Returns True when Linux kernel release is >= 5.12 (supports BPF_ATOMIC | BPF_FETCH)."""
    m = _KERNEL_REL_REGEX.match(str(kernel_release or "").strip())
    if not m:
        return False
    major, minor = int(m.group(1)), int(m.group(2))
    return (major, minor) >= (5, 12)


def _atomic_install_file(src_path: str, dst_path: str, mode: Optional[int] = None) -> None:
    """Stages into dst_path's directory before os.replace to avoid EXDEV across /tmp tmpfs."""
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    stage_path = f"{dst_path}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    try:
        shutil.copy2(src_path, stage_path)
        if mode is not None:
            os.chmod(stage_path, mode)
        os.replace(stage_path, dst_path)
    except Exception:
        try:
            if os.path.exists(stage_path):
                os.unlink(stage_path)
        except OSError:
            pass
        raise


def validate_bpftun_fields(
    raw: Dict[str, Any],
    clean: Dict[str, Any],
    tid: int,
    *,
    is_valid_ipv4: Callable[[str], bool],
    psk_regex: re.Pattern,
    half_spoof_allocator: Optional[Callable[[int], str]] = None,
) -> Tuple[bool, Optional[str]]:
    """Validates and normalizes `bpf_tun` payload fields into `clean`."""
    carrier = str(raw.get("carrier", "esp-slim") or "esp-slim").strip().lower()
    if carrier not in BPFTUN_CARRIERS:
        return False, "BPF-TUN carrier must be 'esp-slim', 'quic-udp', or 'fake-tcp'"
    clean["carrier"] = carrier

    raw_dir = str(raw.get("direction", "direct") or "direct").strip().lower()
    if raw_dir not in ("direct", "reverse"):
        return False, "direction must be 'direct' or 'reverse'"
    clean["direction"] = raw_dir

    sni = str(raw.get("sni", "dl.google.com") or "dl.google.com").strip()
    if not _SNI_SAFE_REGEX.fullmatch(sni):
        return False, "BPF-TUN SNI must be a valid hostname (e.g. dl.google.com)"
    clean["sni"] = sni

    psk = str(raw.get("psk", "") or "").strip() or f"xfwd-{secrets.token_hex(8)}"
    if not psk_regex.fullmatch(psk):
        return False, "BPF-TUN PSK must be 4-64 alphanumeric, '-' or '_' characters"
    clean["psk"] = psk

    if carrier == "esp-slim":
        clean["port"] = 0
    else:
        raw_port = raw.get("port")
        if raw_port in (None, "", 0, "0"):
            clean["port"] = BPFTUN_DEFAULT_PORT_BY_CARRIER[carrier]
        else:
            if isinstance(raw_port, bool):
                return False, "BPF-TUN port must be an integer between 1 and 65535"
            try:
                pv = int(raw_port)
            except (TypeError, ValueError):
                return False, "BPF-TUN port must be an integer between 1 and 65535"
            if not (1 <= pv <= 65535):
                return False, "BPF-TUN port must be between 1 and 65535"
            clean["port"] = pv

    if raw.get("mtu") in (None, ""):
        clean["mtu"] = BPFTUN_DEFAULT_MTU_BY_CARRIER[carrier]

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


def build_bpftun_install_args(role: str, cfg: Dict[str, Any]) -> List[str]:
    """Builds CLI flags for `tunnels/BPF-TUN/bpftun.sh --non-interactive --action install`."""
    carrier = str(cfg.get("carrier", "esp-slim") or "esp-slim").strip().lower()
    args = [
        "--carrier", carrier,
        "--direction", str(cfg.get("direction", "direct") or "direct"),
        "--psk", str(cfg.get("psk", "")),
        "--sni", str(cfg.get("sni", "dl.google.com") or "dl.google.com"),
    ]
    port = int(cfg.get("port") or 0)
    if carrier != "esp-slim" and port > 0:
        args.extend(["--port", str(port)])
    ls, rs = cfg.get("local_spoof", ""), cfg.get("remote_spoof", "")
    if ls and rs and (ls != cfg["iran_public_ip"] or rs != cfg["kharej_public_ip"]):
        args.extend([
            "--local-spoof", ls if role == "iran" else rs,
            "--remote-spoof", rs if role == "iran" else ls,
        ])
    return args


def attach_bpftun_record_fields(record: Dict[str, Any], deploy_cfg: Dict[str, Any]) -> None:
    """Persists BPF-TUN fields on managed tunnel records."""
    record["carrier"] = str(deploy_cfg.get("carrier", "esp-slim") or "esp-slim")
    record["sni"] = str(deploy_cfg.get("sni", "dl.google.com") or "dl.google.com")
    record["direction"] = str(deploy_cfg.get("direction", "direct") or "direct")
    if deploy_cfg.get("local_spoof"):
        record["local_spoof"] = deploy_cfg["local_spoof"]
    if deploy_cfg.get("remote_spoof"):
        record["remote_spoof"] = deploy_cfg["remote_spoof"]


def attach_bpftun_pair_fields(
    pair_rec: Dict[str, Any],
    ep: Dict[str, Any],
    mrec_row: Optional[Dict[str, Any]],
) -> None:
    """Attaches BPF-TUN metadata onto correlated tunnel pair summaries."""
    cm = str(ep.get("carrier") or (mrec_row or {}).get("carrier") or "esp-slim").lower()
    if cm not in BPFTUN_CARRIERS:
        cm = "esp-slim"
    pair_rec["carrier"] = cm
    if cm == "esp-slim":
        pair_rec["port"] = 0
    sni = ep.get("sni") or (mrec_row or {}).get("sni")
    if sni:
        pair_rec["sni"] = sni


def populate_bpftun_rebuild_cfg(
    raw_cfg: Dict[str, Any],
    overrides: Dict[str, Any],
    ir_meta: Dict[str, Any],
    kh_meta: Dict[str, Any],
    ir_ep: Dict[str, Any],
    mrec: Optional[Dict[str, Any]],
    pick_fn: Callable[..., Any],
) -> None:
    """Populates BPF-TUN defaults and overrides for tunnel Rebuild."""
    carrier = str(
        overrides.get("carrier")
        or (mrec or {}).get("carrier")
        or ir_meta.get("carrier")
        or kh_meta.get("carrier")
        or ir_ep.get("carrier")
        or "esp-slim"
    ).strip().lower()
    if carrier not in BPFTUN_CARRIERS:
        carrier = "esp-slim"
    raw_cfg["carrier"] = carrier
    if carrier == "esp-slim":
        raw_cfg["port"] = 0
    elif not raw_cfg.get("port"):
        raw_cfg["port"] = BPFTUN_DEFAULT_PORT_BY_CARRIER[carrier]
    raw_cfg["sni"] = str(
        overrides.get("sni")
        or pick_fn(ir_meta.get("sni"), kh_meta.get("sni"), ir_ep.get("sni"), (mrec or {}).get("sni"), "dl.google.com")
        or "dl.google.com"
    )
    raw_cfg["direction"] = str(
        overrides.get("direction")
        or (mrec or {}).get("direction")
        or ir_meta.get("direction")
        or kh_meta.get("direction")
        or ir_ep.get("direction")
        or "direct"
    ).lower()
    raw_cfg["psk"] = str(pick_fn(ir_meta.get("psk"), kh_meta.get("psk"), f"xfwd-{secrets.token_hex(8)}"))


def build_bpftun_diag_command(ifname: str, wan_iface: str, tid: int, carrier: str, port: int) -> str:
    """Builds endpoint shell check verifying attached tc eBPF filters and optional FakeTCP socket."""
    tid_i = int(tid)
    pref = 100 + tid_i
    peer_if = f"{ifname}p"
    clean_wan = str(wan_iface or "").strip()
    if clean_wan:
        wan_resolve = f"_BPFTUN_WAN={shlex.quote(clean_wan)}"
    else:
        conf_q = shlex.quote(f"/etc/bpftun/bpftun-{tid_i}.conf")
        wan_resolve = (
            f"_BPFTUN_WAN=$(awk -F= '/^IF_WAN=/ {{gsub(/[\\042\\047\\r ]/, \"\", $2); print $2; exit}}' {conf_q} 2>/dev/null)\n"
            f'[ -n "$_BPFTUN_WAN" ] || _BPFTUN_WAN=$(ip -4 route show default 2>/dev/null | awk \'/default/ {{for(i=1;i<=NF;i++) if($i=="dev") {{print $(i+1); exit}}}}\')\n'
            f'[ -n "$_BPFTUN_WAN" ] || _BPFTUN_WAN=eth0'
        )
    cmd = (
        f"{wan_resolve}\n"
        f"(tc filter show dev {shlex.quote(peer_if)} ingress 2>/dev/null | grep -q tc_encap "
        f"&& tc filter show dev \"$_BPFTUN_WAN\" ingress 2>/dev/null | grep -q 'pref {pref} ') "
        f"&& echo BPF_UP=1 || echo BPF_UP=0"
    )
    if carrier == "fake-tcp" and port > 0:
        cmd += (
            f"\nss -Htn state established '( sport = :{int(port)} or dport = :{int(port)} )' "
            f"2>/dev/null | grep -q . && echo TCP_ESTAB=1 || echo TCP_ESTAB=0"
        )
    return cmd


def evaluate_bpftun_diag(
    kv: Dict[str, str],
    svc_ok: bool,
    side_label: str,
    carrier: str,
    port: int,
    ping_stats: Dict[str, Any],
    diagnosis: List[str],
) -> bool:
    """Evaluates BPF-TUN diagnostic probe flags and appends actionable root causes."""
    bpf_ok = kv.get("BPF_UP") == "1"
    if svc_ok and not bpf_ok:
        diagnosis.append(f"{side_label}: tc eBPF encap/decap filters are not attached to veth/WAN.")
    if carrier == "fake-tcp" and port > 0:
        tcp_ok = kv.get("TCP_ESTAB") == "1"
        if svc_ok and bpf_ok and not tcp_ok:
            diagnosis.append(
                f"{side_label}: FakeTCP control handshake on TCP/{port} is not established yet."
            )
        return bpf_ok and tcp_ok
    if svc_ok and bpf_ok and ping_stats.get("loss_pct") == 100.0:
        proto_lbl = "IP Proto 50 (ESP)" if carrier == "esp-slim" else f"UDP/{port} (QUIC-UDP)"
        diagnosis.append(
            f"{side_label}: tc eBPF filters active but peer unreachable — verify {proto_lbl} firewall & matching PSK/carrier."
        )
    return bpf_ok


def sync_compiled_bpftun_artifacts(
    kharej_id: str,
    iran_id: str,
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    log_fn: Optional[Callable[[str, str], None]] = None,
) -> bool:
    """
    Reuses compiled v2 BPF bytecode (`bpftun_kern_v2*.o`) across any Linux arch and
    `bpftun-ctl` across matching-arch nodes so restricted Iran servers do not require
    `clang`. Leaves legacy v1 `bpftun_kern*.o` files untouched on Iran.
    """
    if kharej_id == iran_id:
        return False
    try:
        probe_cmd = (
            "uname -m; "
            "uname -r; "
            "cat /usr/local/lib/bpftun/bpftun_kern_v2.o.sha256 2>/dev/null || echo ''; "
            "cat /usr/local/lib/bpftun/bpftun_kern_btf_v2.o.sha256 2>/dev/null || echo ''; "
            "cat /usr/local/lib/bpftun/bpftun_kern_v2_f.o.sha256 2>/dev/null || echo ''; "
            "cat /usr/local/lib/bpftun/bpftun_kern_btf_v2_f.o.sha256 2>/dev/null || echo ''; "
            "cat /usr/local/bin/bpftun-ctl.sha256 2>/dev/null || echo ''; "
            "(test -f /usr/local/lib/bpftun/bpftun_kern_v2.o && test -f /usr/local/lib/bpftun/bpftun_kern_btf_v2.o) "
            "&& echo HAS_OBJ=1 || echo HAS_OBJ=0; "
            "(test -f /usr/local/lib/bpftun/bpftun_kern_v2_f.o && test -f /usr/local/lib/bpftun/bpftun_kern_btf_v2_f.o) "
            "&& echo HAS_FETCH=1 || echo HAS_FETCH=0"
        )
        kh_chk = run_node_command(kharej_id, probe_cmd, timeout=15.0, nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override)
        ir_chk = run_node_command(iran_id, probe_cmd, timeout=15.0, nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override)
        if not kh_chk.get("ok") or not ir_chk.get("ok"):
            return False

        def _parse(txt: str) -> Tuple[str, str, str, str, str, str, str, bool, bool]:
            lns = [ln.strip() for ln in (txt or "").splitlines()]
            tail = lns[7:]
            return (
                lns[0] if len(lns) >= 1 else "",
                lns[1] if len(lns) >= 2 else "",
                lns[2] if len(lns) >= 3 else "",
                lns[3] if len(lns) >= 4 else "",
                lns[4] if len(lns) >= 5 else "",
                lns[5] if len(lns) >= 6 else "",
                lns[6] if len(lns) >= 7 else "",
                any(ln == "HAS_OBJ=1" for ln in tail),
                any(ln == "HAS_FETCH=1" for ln in tail),
            )

        kh_arch, _kh_krel, kh_v2_h, kh_btf_v2_h, kh_v2_f_h, kh_btf_v2_f_h, kh_ctl_h, kh_has_obj, kh_has_fetch = _parse(kh_chk.get("stdout", ""))
        ir_arch, ir_krel, ir_v2_h, ir_btf_v2_h, ir_v2_f_h, ir_btf_v2_f_h, ir_ctl_h, ir_has_obj, ir_has_fetch = _parse(ir_chk.get("stdout", ""))
        if not kh_has_obj or not kh_v2_h or not kh_btf_v2_h:
            return False

        ir_wants_fetch = (
            _kernel_supports_bpf_fetch(ir_krel)
            and kh_has_fetch
            and bool(kh_v2_f_h and kh_btf_v2_f_h and kh_v2_f_h == kh_v2_h and kh_btf_v2_f_h == kh_btf_v2_h)
        )
        same_arch = bool(kh_arch and kh_arch == ir_arch and kh_ctl_h)
        lib_up_to_date = (
            ir_has_obj
            and ir_v2_h == kh_v2_h
            and ir_btf_v2_h == kh_btf_v2_h
            and (
                not ir_wants_fetch
                or (ir_has_fetch and ir_v2_f_h == kh_v2_f_h and ir_btf_v2_f_h == kh_btf_v2_f_h)
            )
        )
        ctl_up_to_date = (not same_arch) or (ir_ctl_h == kh_ctl_h)
        if lib_up_to_date and ctl_up_to_date:
            return True

        if log_fn:
            log_fn("stage", "Syncing precompiled BPF-TUN v2 kernel bytecode to Iran endpoint...")

        overall_ok = True
        if not lib_up_to_date:
            candidate_files = _BPFTUN_V2_BASE_FILES + (_BPFTUN_V2_FETCH_FILES if ir_wants_fetch else ())
            allowed_lib = set(candidate_files)
            quoted_candidates = " ".join(shlex.quote(fn) for fn in candidate_files)
            pull_cmd = (
                f"cd /usr/local/lib/bpftun && files=\"\"; "
                f"for f in {quoted_candidates}; do [ -f \"$f\" ] && files=\"$files $f\"; done; "
                f"[ -n \"$files\" ] && tar -czf - $files | base64 | tr -d '\\n'"
            )
            pull_res = run_node_command(kharej_id, pull_cmd, timeout=45.0, nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override)
            if not pull_res.get("ok") or not (pull_res.get("stdout") or "").strip():
                overall_ok = False
            else:
                raw_b64 = "".join(pull_res["stdout"].split())
                tgz_bytes = base64.b64decode(raw_b64, validate=True)
                with tempfile.TemporaryDirectory() as tmpdir:
                    extracted_names: List[str] = []
                    with tarfile.open(fileobj=io.BytesIO(tgz_bytes), mode="r:gz") as tf:
                        for m in tf.getmembers():
                            norm_name = m.name[2:] if m.name.startswith("./") else m.name
                            if (
                                not m.isfile()
                                or m.size < 0
                                or m.size > _BPFTUN_MAX_ARTIFACT_BYTES
                                or ".." in m.name
                                or "/" in norm_name
                                or norm_name not in allowed_lib
                            ):
                                continue
                            src_f = tf.extractfile(m)
                            if src_f is None:
                                continue
                            with src_f, open(os.path.join(tmpdir, norm_name), "wb") as out_f:
                                shutil.copyfileobj(src_f, out_f)
                            extracted_names.append(norm_name)
                    if not extracted_names:
                        overall_ok = False
                    elif iran_id == PRIMARY_NODE_ID:
                        for fn in extracted_names:
                            _atomic_install_file(os.path.join(tmpdir, fn), os.path.join("/usr/local/lib/bpftun", fn))
                    else:
                        sync_res = sync_directory_to_node(iran_id, tmpdir, "/usr/local/lib/bpftun", timeout=30.0, nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override)
                        if not sync_res.get("ok"):
                            overall_ok = False

        if not ctl_up_to_date:
            ctl_res = run_node_command(
                kharej_id,
                "cd /usr/local/bin && tar -czf - bpftun-ctl bpftun-ctl.sha256 2>/dev/null | base64 | tr -d '\\n'",
                timeout=45.0,
                nodes_path_override=nodes_path_override,
                ssh_dir_override=ssh_dir_override,
            )
            if not ctl_res.get("ok") or not (ctl_res.get("stdout") or "").strip():
                overall_ok = False
            else:
                ctl_bytes = base64.b64decode("".join(ctl_res["stdout"].split()), validate=True)
                allowed_ctl = {"bpftun-ctl", "bpftun-ctl.sha256"}
                with tempfile.TemporaryDirectory() as tmpdir:
                    extracted_ctl: List[str] = []
                    with tarfile.open(fileobj=io.BytesIO(ctl_bytes), mode="r:gz") as tf:
                        for m in tf.getmembers():
                            norm_name = m.name[2:] if m.name.startswith("./") else m.name
                            if (
                                not m.isfile()
                                or m.size < 0
                                or m.size > _BPFTUN_MAX_ARTIFACT_BYTES
                                or ".." in m.name
                                or "/" in norm_name
                                or norm_name not in allowed_ctl
                            ):
                                continue
                            src_f = tf.extractfile(m)
                            if src_f is None:
                                continue
                            with src_f, open(os.path.join(tmpdir, norm_name), "wb") as out_f:
                                shutil.copyfileobj(src_f, out_f)
                            extracted_ctl.append(norm_name)
                    if not extracted_ctl:
                        overall_ok = False
                    elif iran_id == PRIMARY_NODE_ID:
                        for fn in extracted_ctl:
                            _atomic_install_file(
                                os.path.join(tmpdir, fn),
                                os.path.join("/usr/local/bin", fn),
                                mode=(0o755 if fn == "bpftun-ctl" else None),
                            )
                    else:
                        ctl_sync = sync_directory_to_node(iran_id, tmpdir, "/usr/local/bin", timeout=30.0, nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override)
                        if not ctl_sync.get("ok"):
                            overall_ok = False
                        else:
                            chmod_res = run_node_command(iran_id, "chmod +x /usr/local/bin/bpftun-ctl", timeout=10.0, nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override)
                            if not chmod_res.get("ok"):
                                overall_ok = False
        return overall_ok
    except Exception:
        return False
