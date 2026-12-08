#!/usr/bin/env python3
"""
XForwarder - Official Ookla Speedtest CLI Orchestrator
Measures real internet Download, Upload, Ping, Jitter, ISP, and shareable
speedtest.net result links for source and target tunnel servers in parallel.
"""

import json
import re
import secrets
import shlex
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

try:
    from core.ssh_nodes import list_all_nodes, run_node_command
    from core.tunnel_manager import _enqueue_tunnel_job, _format_node_command_error, _update_job
except ImportError:
    from ssh_nodes import list_all_nodes, run_node_command
    from tunnel_manager import _enqueue_tunnel_job, _format_node_command_error, _update_job


_NODE_ID_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
_OOKLA_VER = "1.2.0"
_OOKLA_ARCH_URLS = {
    "x86_64": f"https://install.speedtest.net/app/cli/ookla-speedtest-{_OOKLA_VER}-linux-x86_64.tgz",
    "amd64": f"https://install.speedtest.net/app/cli/ookla-speedtest-{_OOKLA_VER}-linux-x86_64.tgz",
    "aarch64": f"https://install.speedtest.net/app/cli/ookla-speedtest-{_OOKLA_VER}-linux-aarch64.tgz",
    "arm64": f"https://install.speedtest.net/app/cli/ookla-speedtest-{_OOKLA_VER}-linux-aarch64.tgz",
    "armv7l": f"https://install.speedtest.net/app/cli/ookla-speedtest-{_OOKLA_VER}-linux-armhf.tgz",
    "armhf": f"https://install.speedtest.net/app/cli/ookla-speedtest-{_OOKLA_VER}-linux-armhf.tgz",
    "i386": f"https://install.speedtest.net/app/cli/ookla-speedtest-{_OOKLA_VER}-linux-i386.tgz",
    "i686": f"https://install.speedtest.net/app/cli/ookla-speedtest-{_OOKLA_VER}-linux-i386.tgz",
}


def _sanitize_ookla_url(raw_url: Any) -> str:
    """Allows only genuine HTTPS/HTTP speedtest.net result links without spaces/quotes to prevent XSS."""
    url = str(raw_url or "").strip()
    if not url or any(ch.isspace() or ch in "\"'<>" for ch in url):
        return ""
    try:
        parsed = urlparse(url)
    except Exception:
        return ""
    if parsed.scheme not in ("https", "http"):
        return ""
    host = (parsed.hostname or "").lower()
    if host != "speedtest.net" and not host.endswith(".speedtest.net"):
        return ""
    return url


def parse_ookla_json_output(stdout: str) -> Tuple[bool, str, Dict[str, Any]]:
    """Parses official Ookla `speedtest -f json` output into normalized Mbps/ms metrics."""
    raw_lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
    data: Optional[Dict[str, Any]] = None
    last_err = ""
    for ln in reversed(raw_lines):
        if not ln.startswith("{"):
            continue
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                if obj.get("type") == "result" or ("download" in obj and "upload" in obj):
                    data = obj
                    break
                if obj.get("error") or obj.get("level") == "error":
                    last_err = str(obj.get("message") or obj.get("error") or "")
        except ValueError:
            continue

    if not data:
        return False, last_err or "Ookla speedtest did not return a valid result JSON", {}

    dl = data.get("download") if isinstance(data.get("download"), dict) else {}
    ul = data.get("upload") if isinstance(data.get("upload"), dict) else {}
    ping = data.get("ping") if isinstance(data.get("ping"), dict) else {}
    iface = data.get("interface") if isinstance(data.get("interface"), dict) else {}
    srv = data.get("server") if isinstance(data.get("server"), dict) else {}
    res_obj = data.get("result") if isinstance(data.get("result"), dict) else {}

    def _bw_mbps(section: Dict[str, Any]) -> float:
        bw = section.get("bandwidth")
        try:
            return round((float(bw) * 8.0) / 1_000_000.0, 2) if bw is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    def _opt_float(val: Any) -> Optional[float]:
        if val is None or isinstance(val, bool):
            return None
        try:
            return round(float(val), 2)
        except (TypeError, ValueError):
            return None

    return True, "", {
        "download_mbps": _bw_mbps(dl),
        "upload_mbps": _bw_mbps(ul),
        "download_bytes": int(dl.get("bytes") or 0),
        "upload_bytes": int(ul.get("bytes") or 0),
        "ping_ms": _opt_float(ping.get("latency")),
        "jitter_ms": _opt_float(ping.get("jitter")),
        "ping_low_ms": _opt_float(ping.get("low")),
        "ping_high_ms": _opt_float(ping.get("high")),
        "packet_loss_pct": _opt_float(data.get("packetLoss")),
        "isp": str(data.get("isp") or "").strip(),
        "external_ip": str(iface.get("externalIp") or "").strip(),
        "server": {
            "id": srv.get("id"),
            "name": str(srv.get("name") or "").strip(),
            "location": str(srv.get("location") or "").strip(),
            "country": str(srv.get("country") or "").strip(),
            "host": str(srv.get("host") or "").strip(),
        },
        "result_url": _sanitize_ookla_url(res_obj.get("url")),
        "timestamp": str(data.get("timestamp") or "").strip(),
    }


def validate_ookla_payload(
    raw: Any,
    *,
    nodes_path_override: Optional[str] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Validates an Ookla server speedtest request for 1 or 2 registered SSH nodes."""
    if not isinstance(raw, dict):
        return False, "Payload must be a JSON object", {}

    raw_ids = raw.get("node_ids")
    targets: List[Tuple[str, str]] = []
    if isinstance(raw_ids, list) and raw_ids:
        for idx, nid in enumerate(raw_ids[:2]):
            clean_id = str(nid or "").strip()
            if not clean_id or not _NODE_ID_RE.fullmatch(clean_id):
                return False, f"Invalid node_id '{clean_id}'", {}
            if all(existing_id != clean_id for existing_id, _ in targets):
                targets.append((clean_id, "source" if idx == 0 else "target"))
    else:
        iran_ep = raw.get("iran") if isinstance(raw.get("iran"), dict) else {}
        kharej_ep = raw.get("kharej") if isinstance(raw.get("kharej"), dict) else {}
        src_id = str(raw.get("source_node_id") or iran_ep.get("node_id") or "").strip()
        dst_id = str(raw.get("target_node_id") or kharej_ep.get("node_id") or "").strip()
        if src_id:
            if not _NODE_ID_RE.fullmatch(src_id):
                return False, "Invalid source node_id", {}
            targets.append((src_id, "source"))
        if dst_id and dst_id != src_id:
            if not _NODE_ID_RE.fullmatch(dst_id):
                return False, "Invalid target node_id", {}
            targets.append((dst_id, "target"))

    if not targets:
        return False, "At least one valid registered server node_id is required", {}

    nodes = list_all_nodes(probe_primary=False, nodes_path_override=nodes_path_override)
    nodes_map = {n.get("id"): n for n in nodes if isinstance(n, dict) and n.get("id")}
    resolved_targets: List[Dict[str, Any]] = []
    for nid, role in targets:
        node = nodes_map.get(nid)
        if not node:
            return False, f"Server node '{nid}' is not registered", {}
        resolved_targets.append({
            "node_id": nid,
            "role": role,
            "label": str(node.get("label") or node.get("host") or nid),
            "host": str(node.get("host") or ""),
            "is_primary": bool(node.get("is_primary", False)),
        })

    raw_srv_id = raw.get("server_id")
    server_id = 0
    if raw_srv_id not in (None, "", 0):
        if isinstance(raw_srv_id, bool):
            return False, "server_id must be an integer", {}
        try:
            server_id = int(raw_srv_id)
        except (TypeError, ValueError):
            return False, "server_id must be an integer", {}
        if not (1 <= server_id <= 9_999_999):
            return False, "server_id must be between 1 and 9999999", {}

    return True, "", {"targets": resolved_targets, "server_id": server_id}


def _find_or_install_ookla_cli(
    node_id: str,
    relay_peer_id: Optional[str],
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Tuple[bool, str, str]:
    """Ensures official Ookla `speedtest` CLI binary is installed on the target node."""
    check_cmd = (
        "BIN=$(command -v speedtest 2>/dev/null || ([ -x /usr/local/bin/speedtest ] && echo /usr/local/bin/speedtest) || true); "
        "if [ -n \"$BIN\" ] && \"$BIN\" --version 2>/dev/null | grep -qi 'Ookla'; then "
        "  echo \"READY:$BIN\"; exit 0; "
        "fi; "
        "echo \"NEED_INSTALL:$(uname -m 2>/dev/null || echo x86_64)\""
    )
    chk = run_node_command(
        node_id, check_cmd, timeout=15.0,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )
    if not chk.get("ok"):
        return False, _format_node_command_error(chk, "SSH connection failed while checking Ookla CLI"), ""

    out = chk.get("stdout", "")
    m_ready = re.search(r"READY:(\S+)", out)
    if m_ready:
        return True, "", m_ready.group(1)

    m_arch = re.search(r"NEED_INSTALL:(\S+)", out)
    arch = (m_arch.group(1) if m_arch else "x86_64").lower()
    url = _OOKLA_ARCH_URLS.get(arch)
    if not url:
        return False, f"Unsupported CPU architecture '{arch}' for official Ookla CLI", ""

    # Try direct download on the node first.
    direct_cmd = (
        "set -e; TMP=$(mktemp -d); trap 'rm -rf \"$TMP\"' EXIT; "
        f"URL={shlex.quote(url)}; "
        "if command -v curl >/dev/null 2>&1; then curl -fsSL --connect-timeout 8 --max-time 25 \"$URL\" -o \"$TMP/st.tgz\"; "
        "elif command -v wget >/dev/null 2>&1; then wget -q -T 25 \"$URL\" -O \"$TMP/st.tgz\"; "
        "else exit 2; fi; "
        "tar -xzf \"$TMP/st.tgz\" -C \"$TMP\"; "
        "BIN=$(find \"$TMP\" -maxdepth 2 -type f -name speedtest | head -n1); [ -n \"$BIN\" ]; "
        "install -m 0755 \"$BIN\" /usr/local/bin/speedtest; "
        "/usr/local/bin/speedtest --version | grep -qi 'Ookla' && echo INSTALLED:/usr/local/bin/speedtest"
    )
    ins = run_node_command(
        node_id, direct_cmd, timeout=35.0,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )
    if ins.get("ok") and "INSTALLED:" in ins.get("stdout", ""):
        return True, "", "/usr/local/bin/speedtest"

    # Relay static binary archive from peer node (e.g., Kharej -> Iran) if direct download is blocked.
    relay_err = ""
    if relay_peer_id and relay_peer_id != node_id:
        fetch_cmd = (
            f"URL={shlex.quote(url)}; "
            "(curl -fsSL --connect-timeout 8 --max-time 25 \"$URL\" || wget -q -T 25 \"$URL\" -O -) | base64 | tr -d '\\n'"
        )
        rel = run_node_command(
            relay_peer_id, fetch_cmd, timeout=35.0,
            nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
        )
        b64_tgz = re.sub(r"\s+", "", rel.get("stdout", "")) if rel.get("ok") else ""
        if b64_tgz and len(b64_tgz) > 1000:
            push_cmd = (
                "set -e; TMP=$(mktemp -d); trap 'rm -rf \"$TMP\"' EXIT; "
                "base64 -d > \"$TMP/st.tgz\" && tar -xzf \"$TMP/st.tgz\" -C \"$TMP\" && "
                "BIN=$(find \"$TMP\" -maxdepth 2 -type f -name speedtest | head -n1) && [ -n \"$BIN\" ] && "
                "install -m 0755 \"$BIN\" /usr/local/bin/speedtest && "
                "/usr/local/bin/speedtest --version | grep -qi 'Ookla' && echo INSTALLED:/usr/local/bin/speedtest"
            )
            pushed = run_node_command(
                node_id, push_cmd, timeout=30.0, stdin_text=b64_tgz,
                nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
            )
            if pushed.get("ok") and "INSTALLED:" in pushed.get("stdout", ""):
                return True, "", "/usr/local/bin/speedtest"
            relay_err = _format_node_command_error(pushed, "Peer SSH relay install failed on target host")
        elif not rel.get("ok"):
            relay_err = _format_node_command_error(rel, "Peer SSH relay download failed")

    direct_err = _format_node_command_error(ins, "Failed to download/install official Ookla speedtest CLI")
    return False, (f"{direct_err}; relay fallback: {relay_err}" if relay_err else direct_err), ""


def _run_node_ookla(
    target: Dict[str, Any],
    relay_peer_id: Optional[str],
    server_id: int,
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Dict[str, Any]:
    """Installs (if missing) and executes official Ookla speedtest on a single server node."""
    nid = target["node_id"]
    base = {
        "node_id": nid,
        "role": target["role"],
        "label": target["label"],
        "host": target["host"],
        "is_primary": target["is_primary"],
    }
    ok_bin, err_bin, bin_path = _find_or_install_ookla_cli(
        nid, relay_peer_id,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )
    if not ok_bin:
        return {**base, "ok": False, "error": err_bin}

    srv_flag = f" --server-id={int(server_id)}" if server_id > 0 else ""
    cmd = f"{shlex.quote(bin_path)} --accept-license --accept-gdpr --format=json{srv_flag} 2>&1"
    res = run_node_command(
        nid, cmd, timeout=80.0,
        nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
    )
    stdout = res.get("stdout", "") or ""
    ok_p, err_p, parsed = parse_ookla_json_output(stdout)
    if not ok_p:
        err_msg = err_p if err_p != "Ookla speedtest did not return a valid result JSON" else _format_node_command_error(res, err_p)
        return {**base, "ok": False, "error": err_msg}
    return {**base, "ok": True, **parsed}


def run_ookla_speedtest_sync(
    cfg: Dict[str, Any],
    *,
    job_id: Optional[str] = None,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Executes Ookla speedtest across 1 or 2 nodes in parallel and returns combined results."""
    def _log(step: str, msg: str) -> None:
        if job_id:
            _update_job(job_id, step=step, log=msg)

    targets: List[Dict[str, Any]] = cfg["targets"]
    server_id = int(cfg.get("server_id") or 0)
    names = " & ".join(t["label"] for t in targets)
    _log("running_ookla", f"Running official Ookla Speedtest on {names}...")

    results_by_id: Dict[str, Dict[str, Any]] = {}
    lock = threading.Lock()

    def _worker(t: Dict[str, Any]) -> None:
        peer = next((other["node_id"] for other in targets if other["node_id"] != t["node_id"]), None)
        out = _run_node_ookla(
            t, peer, server_id,
            nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
        )
        with lock:
            results_by_id[t["node_id"]] = out
        if out.get("ok"):
            _log(
                "running_ookla",
                f"{t['label']}: ↓ {out['download_mbps']} Mbps · ↑ {out['upload_mbps']} Mbps · Ping {out['ping_ms']} ms · Jitter {out['jitter_ms']} ms",
            )
        else:
            _log("running_ookla", f"{t['label']} failed: {out.get('error')}")

    threads = [threading.Thread(target=_worker, args=(t,), daemon=True) for t in targets]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=160.0)

    ordered = [results_by_id.get(t["node_id"], {"node_id": t["node_id"], "role": t["role"], "label": t["label"], "ok": False, "error": "Timed out"}) for t in targets]
    any_ok = any(r.get("ok") for r in ordered)
    if not any_ok:
        errs = "; ".join(f"{r['label']}: {r.get('error', 'Failed')}" for r in ordered)
        return False, errs or "Ookla speedtest failed on all target servers", {"servers": ordered}

    return True, "", {
        "servers": ordered,
        "tested_at": int(time.time()),
    }


def start_ookla_speedtest_job(
    raw_payload: Dict[str, Any],
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Queues an asynchronous Ookla speedtest job for 1 or 2 server nodes."""
    ok_v, err_v, cfg = validate_ookla_payload(raw_payload, nodes_path_override=nodes_path_override)
    if not ok_v:
        return False, err_v, {}

    node_sig = tuple(t["node_id"] for t in cfg["targets"])
    sig = ("ookla_speedtest", node_sig)
    names = " & ".join(t["label"] for t in cfg["targets"])
    ok_q, _err_q, job_id = _enqueue_tunnel_job(sig, "starting", f"Queued Ookla Speedtest for {names}")
    if not ok_q:
        return False, "An Ookla Speedtest for these server(s) is already running.", {}

    def _run() -> None:
        try:
            ok_okl, err_okl, res_okl = run_ookla_speedtest_sync(
                cfg, job_id=job_id,
                nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
            )
            if ok_okl:
                _update_job(job_id, status="succeeded", step="done", result=res_okl, log="Ookla Speedtest completed")
            else:
                _update_job(job_id, status="failed", step="failed", error=err_okl, result=res_okl or None, log=f"ERROR: {err_okl}")
        except Exception as exc:
            _update_job(job_id, status="failed", step="failed", error=str(exc), log=f"ERROR: {exc}")

    threading.Thread(target=_run, daemon=True).start()
    return True, "", {"job_id": job_id}
