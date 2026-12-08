#!/usr/bin/env python3
"""
XForwarder - Multi-Node Tunnel TCP & UDP Speed Test Orchestrator
Runs ephemeral, zero-dependency Python 3 stdlib bidirectional TCP/UDP throughput,
jitter, packet-loss, and RTT benchmarks across tunnel or direct WAN paths.
"""

import ipaddress
import json
import re
import secrets
import shlex
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from core.ssh_nodes import PRIMARY_NODE_ID, get_primary_node_record, list_all_nodes, run_node_command
    from core.tunnel_discovery import TUNNEL_PROTOCOLS
    from core.tunnel_manager import _enqueue_tunnel_job, _format_node_command_error, _update_job
except ImportError:
    from ssh_nodes import PRIMARY_NODE_ID, get_primary_node_record, list_all_nodes, run_node_command
    from tunnel_discovery import TUNNEL_PROTOCOLS
    from tunnel_manager import _enqueue_tunnel_job, _format_node_command_error, _update_job


_NODE_ID_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
_HOST_RE = re.compile(r"^[a-zA-Z0-9._-]{1,253}$")
_SPEEDTEST_MARKER = "XFWD_SPEEDTEST_JSON:"


def _is_valid_ipv4(val: Any) -> bool:
    try:
        ipaddress.IPv4Address(str(val or "").strip())
        return True
    except ValueError:
        return False


def _strip_cidr(val: Any) -> str:
    raw = str(val or "").strip()
    return raw.split("/", 1)[0].strip() if "/" in raw else raw


def _parse_bounded_int(
    raw: Any, name: str, default: int, min_val: int, max_val: int, *, allow_zero: bool = False
) -> Tuple[bool, str, int]:
    """Parses an integer parameter within [min_val, max_val], rejecting booleans."""
    if raw is None or raw == "":
        return True, "", default
    if isinstance(raw, bool):
        return False, f"'{name}' must be an integer", default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return False, f"'{name}' must be an integer", default
    if allow_zero and val == 0:
        return True, "", 0
    if not (min_val <= val <= max_val):
        return False, f"'{name}' must be between {min_val} and {max_val}", default
    return True, "", val


def validate_speedtest_payload(
    raw: Any,
    *,
    nodes_path_override: Optional[str] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Validates and normalizes a tunnel or custom two-node TCP+UDP speed test payload."""
    if not isinstance(raw, dict):
        return False, "Payload must be a JSON object", {}

    mode = str(raw.get("mode") or "tunnel").strip().lower()
    if mode not in ("tunnel", "wan"):
        return False, "mode must be 'tunnel' or 'wan'", {}

    run_tcp = True if raw.get("run_tcp") is None else bool(raw.get("run_tcp"))
    run_udp = True if raw.get("run_udp") is None else bool(raw.get("run_udp"))
    if not run_tcp and not run_udp:
        return False, "At least one of run_tcp or run_udp must be enabled", {}

    for param, key, default, lo, hi, allow_z in (
        ("duration_sec", "duration_sec", 4, 2, 15, False),
        ("tcp_streams", "tcp_streams", 4, 1, 8, False),
        ("udp_mbps", "udp_mbps", 50, 1, 500, False),
        ("port", "port", 0, 1024, 65535, True),
    ):
        ok_v, err_v, parsed_v = _parse_bounded_int(raw.get(key), param, default, lo, hi, allow_zero=allow_z)
        if not ok_v:
            return False, err_v, {}
        if key == "duration_sec":
            duration_sec = parsed_v
        elif key == "tcp_streams":
            tcp_streams = parsed_v
        elif key == "udp_mbps":
            udp_mbps = parsed_v
        else:
            port = parsed_v

    protocol = str(raw.get("protocol") or "").strip().lower()
    if protocol and protocol not in TUNNEL_PROTOCOLS:
        return False, f"Unsupported protocol '{protocol}'", {}

    iran_ep = raw.get("iran") if isinstance(raw.get("iran"), dict) else {}
    kharej_ep = raw.get("kharej") if isinstance(raw.get("kharej"), dict) else {}
    src_id = str(raw.get("source_node_id") or iran_ep.get("node_id") or "").strip()
    dst_id = str(raw.get("target_node_id") or kharej_ep.get("node_id") or "").strip()
    if not src_id or not _NODE_ID_RE.fullmatch(src_id):
        return False, "Valid source (Iran) server node_id is required", {}
    if not dst_id or not _NODE_ID_RE.fullmatch(dst_id):
        return False, "Valid target (Kharej) server node_id is required", {}
    if src_id == dst_id:
        return False, "Source and target nodes must be different servers", {}

    nodes = list_all_nodes(probe_primary=False, nodes_path_override=nodes_path_override)
    nodes_map = {n.get("id"): n for n in nodes if isinstance(n, dict) and n.get("id")}
    src_node, dst_node = nodes_map.get(src_id), nodes_map.get(dst_id)
    if not src_node or not dst_node:
        return False, "Both endpoints must be registered SSH nodes in Nodes & Tunnels", {}

    default_mtu = TUNNEL_PROTOCOLS.get(protocol, {}).get("default_mtu", 1400)
    raw_mtu = raw.get("mtu") or iran_ep.get("mtu") or kharej_ep.get("mtu") or default_mtu
    ok_m, err_m, mtu = _parse_bounded_int(raw_mtu, "mtu", default_mtu, 1000, 1500)
    if not ok_m:
        return False, err_m, {}

    ifname = str(iran_ep.get("ifname") or kharej_ep.get("ifname") or "").strip()
    label = str(raw.get("label") or "").strip()[:80]

    if mode == "tunnel":
        if protocol == "xhttp_split":
            return False, "XHTTP-Split is an L7 HTTP/2 tunnel without an L3 TUN interface; use Direct WAN mode", {}
        source_bind_ip = _strip_cidr(iran_ep.get("local_tun") or kharej_ep.get("remote_tun"))
        target_ip = _strip_cidr(kharej_ep.get("local_tun") or iran_ep.get("remote_tun"))
        if not _is_valid_ipv4(source_bind_ip) or not _is_valid_ipv4(target_ip):
            return False, "Valid tunnel IPv4 addresses are required on both sides for Through-Tunnel speed test", {}
        if source_bind_ip == target_ip:
            return False, "Source and target tunnel IPs cannot be identical", {}
        target_bind_ip = target_ip
    else:
        source_bind_ip = ""
        # Prefer registered node host for remote nodes; resolve Primary WAN IP if Primary is selected as target.
        cand_target = str(
            (dst_node.get("host") if dst_id != PRIMARY_NODE_ID else "")
            or kharej_ep.get("local_real")
            or iran_ep.get("remote_real")
            or dst_node.get("host")
            or ""
        ).strip()
        if dst_id == PRIMARY_NODE_ID and (not cand_target or cand_target == "127.0.0.1"):
            try:
                pri = get_primary_node_record(probe_live=True)
                pri_host = str(pri.get("host") or "").strip()
                if pri_host and pri_host != "127.0.0.1":
                    cand_target = pri_host
            except Exception:
                pass
        if (
            not cand_target
            or cand_target == "127.0.0.1"
            or ":" in cand_target
            or not (_is_valid_ipv4(cand_target) or _HOST_RE.fullmatch(cand_target))
        ):
            return False, "Valid target public IPv4 or hostname is required for Direct WAN speed test", {}
        target_ip = cand_target
        target_bind_ip = "0.0.0.0"

    # Keep UDP payload safely below inner tunnel MTU to avoid tunnel-level fragmentation distortion.
    udp_payload_bytes = min(1200, max(512, mtu - 80)) if mode == "tunnel" else 1200

    return True, "", {
        "mode": mode,
        "protocol": protocol,
        "label": label or f"{src_node.get('label', src_id)} -> {dst_node.get('label', dst_id)}",
        "ifname": ifname,
        "source_node_id": src_id,
        "target_node_id": dst_id,
        "source_label": str(src_node.get("label") or src_id),
        "target_label": str(dst_node.get("label") or dst_id),
        "source_bind_ip": source_bind_ip,
        "target_ip": target_ip,
        "target_bind_ip": target_bind_ip,
        "run_tcp": run_tcp,
        "run_udp": run_udp,
        "duration_sec": duration_sec,
        "tcp_streams": tcp_streams,
        "udp_mbps": udp_mbps,
        "port": port,
        "mtu": mtu,
        "udp_payload_bytes": udp_payload_bytes,
    }


def _build_server_python_script(
    bind_ip: str, port: int, token: str, ready_file: str, pid_file: str, max_lifetime_sec: int
) -> str:
    """Returns a self-contained stdlib Python 3 responder script for TCP/UDP benchmarks."""
    cfg = {
        "bind_ip": bind_ip,
        "port": port,
        "token": token,
        "ready_file": ready_file,
        "pid_file": pid_file,
        "max_lifetime_sec": max_lifetime_sec,
    }
    cfg_lit = json.dumps(json.dumps(cfg))
    return f"""import hashlib, hmac, json, os, signal, socket, struct, sys, threading, time
CFG = json.loads({cfg_lit})
TOK = CFG["token"]
MAGIC = hashlib.sha256(TOK.encode()).digest()[:8]
STOP = threading.Event()
signal.signal(signal.SIGTERM, lambda *_: STOP.set())
signal.signal(signal.SIGINT, lambda *_: STOP.set())
threading.Thread(target=lambda: None if STOP.wait(CFG["max_lifetime_sec"]) else os._exit(0), daemon=True).start()

tcp_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
tcp_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
tcp_srv.bind((CFG["bind_ip"], int(CFG["port"])))
tcp_srv.listen(64)
actual_port = tcp_srv.getsockname()[1]

udp_srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
udp_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
for opt in (socket.SO_RCVBUF, socket.SO_SNDBUF):
    try: udp_srv.setsockopt(socket.SOL_SOCKET, opt, 4 * 1024 * 1024)
    except OSError: pass
try:
    udp_srv.bind((CFG["bind_ip"], actual_port))
except OSError:
    tcp_srv.close()
    raise
udp_srv.settimeout(0.2)

with open(CFG["pid_file"], "w", encoding="utf-8") as f: f.write(str(os.getpid()))
with open(CFG["ready_file"], "w", encoding="utf-8") as f: f.write(f"PORT={{actual_port}}\\n")

udp_lock = threading.Lock()
udp_st = {{"active": False, "rx_p": 0, "rx_b": 0, "max_sq": -1, "ooo": 0, "jit": 0.0, "pt": None, "t0": None, "t1": None, "peer": None}}

def udp_loop():
    while not STOP.is_set():
        try:
            data, addr = udp_srv.recvfrom(65535)
        except socket.timeout:
            continue
        except OSError:
            break
        if len(data) < 24: continue
        sq, tx_ns, mag = struct.unpack("!QQ8s", data[:24])
        if mag != MAGIC: continue
        now = time.perf_counter()
        with udp_lock:
            if sq == 0xFFFFFFFFFFFFFFFF:
                udp_st["peer"] = addr
                continue
            if not udp_st["active"]: continue
            if udp_st["t0"] is None: udp_st["t0"] = now
            udp_st["t1"] = now
            udp_st["rx_p"] += 1
            udp_st["rx_b"] += len(data)
            if sq < udp_st["max_sq"]: udp_st["ooo"] += 1
            elif sq > udp_st["max_sq"]: udp_st["max_sq"] = sq
            tr = now - (tx_ns / 1e9)
            if udp_st["pt"] is not None:
                udp_st["jit"] += (abs(tr - udp_st["pt"]) - udp_st["jit"]) / 16.0
            udp_st["pt"] = tr

threading.Thread(target=udp_loop, daemon=True).start()
up_lock, up_ev = threading.Lock(), threading.Event()
up_st = {{"bytes": 0, "t0": None, "t1": None, "done": 0, "exp": 0}}
dn_lock, dn_ev, dn_conns, dn_exp = threading.Lock(), threading.Event(), [], [0]

def drain_up(c):
    try:
        c.settimeout(5.0)
        while not STOP.is_set():
            chunk = c.recv(131072)
            if not chunk: break
            now = time.perf_counter()
            with up_lock:
                if up_st["t0"] is None: up_st["t0"] = now
                up_st["t1"] = now
                up_st["bytes"] += len(chunk)
    except OSError:
        pass
    finally:
        try: c.close()
        except OSError: pass
        with up_lock:
            up_st["done"] += 1
            if up_st["exp"] > 0 and up_st["done"] >= up_st["exp"]: up_ev.set()

def handle_ctrl(conn):
    f = conn.makefile("r", encoding="utf-8", errors="replace")
    def send(obj): conn.sendall((json.dumps(obj) + "\\n").encode("utf-8"))
    try:
        while not STOP.is_set():
            line = f.readline()
            if not line: break
            try: msg = json.loads(line)
            except Exception: break
            cmd = msg.get("cmd")
            if cmd == "PING":
                send({{"ok": True, "i": msg.get("i", 0)}})
            elif cmd == "TCP_UP":
                with up_lock: up_st.update({{"bytes": 0, "t0": None, "t1": None, "done": 0, "exp": int(msg.get("streams", 1))}})
                up_ev.clear()
                send({{"ok": True}})
            elif cmd == "TCP_UP_STAT":
                up_ev.wait(2.5)
                with up_lock: b, t0, t1 = up_st["bytes"], up_st["t0"], up_st["t1"]
                el = max(0.05, (t1 - t0) if (t0 is not None and t1 is not None and t1 > t0) else float(msg.get("duration", 1)))
                send({{"ok": True, "bytes": b, "elapsed_sec": round(el, 3), "mbps": round((b * 8.0) / (el * 1e6), 2)}})
            elif cmd == "TCP_DOWN":
                dur, exp = float(msg.get("duration", 4)), int(msg.get("streams", 1))
                with dn_lock:
                    dn_conns.clear()
                    dn_exp[0] = exp
                dn_ev.clear()
                send({{"ok": True}})
                dn_ev.wait(3.0)
                with dn_lock: conns = list(dn_conns)
                payload, end_at = b"\\x5a" * 131072, time.perf_counter() + dur
                def blast(c):
                    try:
                        while not STOP.is_set() and time.perf_counter() < end_at: c.sendall(payload)
                    except OSError: pass
                    finally:
                        try: c.close()
                        except OSError: pass
                ts = [threading.Thread(target=blast, args=(c,), daemon=True) for c in conns]
                for t in ts: t.start()
                for t in ts: t.join()
                send({{"ok": True, "streams_served": len(conns)}})
            elif cmd == "UDP_UP":
                with udp_lock:
                    udp_st.update({{"active": True, "rx_p": 0, "rx_b": 0, "max_sq": -1, "ooo": 0, "jit": 0.0, "pt": None, "t0": None, "t1": None}})
                send({{"ok": True}})
            elif cmd == "UDP_UP_STAT":
                time.sleep(0.2)
                with udp_lock:
                    udp_st["active"] = False
                    rx_p, rx_b, t0, t1, ooo = udp_st["rx_p"], udp_st["rx_b"], udp_st["t0"], udp_st["t1"], udp_st["ooo"]
                    jit = round(udp_st["jit"] * 1000.0, 2) if rx_p > 1 else None
                tx_p, dur = max(1, int(msg.get("tx_pkts", 0))), float(msg.get("duration", 4))
                el = max(0.05, (t1 - t0) if (t0 is not None and t1 is not None and t1 > t0) else dur)
                loss = round(max(0.0, min(100.0, (1.0 - (rx_p / tx_p)) * 100.0)), 2)
                mbps = round((rx_b * 8.0) / (el * 1e6), 2) if rx_p > 0 else 0.0
                send({{"ok": True, "rx_pkts": rx_p, "tx_pkts": tx_p, "rx_bytes": rx_b, "ooo_pkts": ooo, "loss_pct": loss, "jitter_ms": jit, "mbps": mbps, "elapsed_sec": round(el, 3)}})
            elif cmd == "UDP_DOWN_REG":
                with udp_lock: peer = udp_st["peer"]
                send({{"ok": peer is not None}})
            elif cmd == "UDP_DOWN":
                dur, target_mbps, plen = float(msg.get("duration", 4)), float(msg.get("mbps", 50)), max(64, min(1400, int(msg.get("payload", 1200))))
                with udp_lock: peer = udp_st["peer"]
                if not peer:
                    send({{"ok": False, "error": "UDP registration packet did not arrive from source"}})
                    continue
                send({{"ok": True}})
                buf = bytearray(b"\\x55" * plen)
                buf[16:24] = MAGIC
                bps, t0, seq, sent_b = target_mbps * 1e6, time.perf_counter(), 0, 0
                end_at = t0 + dur
                while not STOP.is_set() and time.perf_counter() < end_at:
                    struct.pack_into("!QQ", buf, 0, seq, time.perf_counter_ns())
                    try: udp_srv.sendto(buf, peer)
                    except OSError: break
                    seq += 1
                    sent_b += plen
                    ahead = (t0 + (sent_b * 8.0) / bps) - time.perf_counter()
                    if ahead > 0.0015: time.sleep(min(ahead, 0.01))
                time.sleep(0.15)
                send({{"ok": True, "tx_pkts": seq, "tx_bytes": sent_b}})
            elif cmd == "QUIT":
                send({{"ok": True}})
                STOP.set()
                break
    finally:
        try: conn.close()
        except OSError: pass

tcp_srv.settimeout(0.3)
try:
    while not STOP.is_set():
        try: c, _ = tcp_srv.accept()
        except socket.timeout: continue
        except OSError: break
        try:
            c.settimeout(3.0)
            head = b""
            while len(head) < 512:
                ch = c.recv(1)
                if not ch or ch == b"\\n": break
                head += ch
            meta = json.loads(head.decode("utf-8", errors="replace"))
            if not hmac.compare_digest(str(meta.get("token", "")), TOK):
                c.close(); continue
            role = meta.get("role")
            if role == "ctrl":
                c.settimeout(max(60.0, float(CFG["max_lifetime_sec"])))
                threading.Thread(target=handle_ctrl, args=(c,), daemon=True).start()
            elif role == "up": threading.Thread(target=drain_up, args=(c,), daemon=True).start()
            elif role == "down":
                c.settimeout(max(15.0, float(CFG["max_lifetime_sec"])))
                with dn_lock:
                    dn_conns.append(c)
                    if len(dn_conns) >= dn_exp[0]: dn_ev.set()
            else: c.close()
        except Exception:
            try: c.close()
            except OSError: pass
finally:
    for s in (tcp_srv, udp_srv):
        try: s.close()
        except OSError: pass
"""


def _build_client_python_script(cfg: Dict[str, Any], port: int, token: str) -> str:
    """Returns a self-contained stdlib Python 3 client benchmark script."""
    client_cfg = {
        "target_ip": cfg["target_ip"],
        "source_bind_ip": cfg.get("source_bind_ip", ""),
        "port": int(port),
        "token": token,
        "run_tcp": bool(cfg.get("run_tcp", True)),
        "run_udp": bool(cfg.get("run_udp", True)),
        "duration_sec": int(cfg.get("duration_sec", 4)),
        "tcp_streams": int(cfg.get("tcp_streams", 4)),
        "udp_mbps": int(cfg.get("udp_mbps", 50)),
        "udp_payload_bytes": int(cfg.get("udp_payload_bytes", 1200)),
        "marker": _SPEEDTEST_MARKER,
    }
    cfg_lit = json.dumps(json.dumps(client_cfg))
    return f"""import hashlib, json, socket, struct, sys, threading, time
CFG = json.loads({cfg_lit})
TOK, SRC_BIND = CFG["token"], CFG["source_bind_ip"]
MAGIC = hashlib.sha256(TOK.encode()).digest()[:8]
TARGET = (CFG["target_ip"], int(CFG["port"]))

def new_tcp(timeout=8.0):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    if SRC_BIND: s.bind((SRC_BIND, 0))
    s.connect(TARGET)
    return s

def new_udp():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for opt in (socket.SO_RCVBUF, socket.SO_SNDBUF):
        try: s.setsockopt(socket.SOL_SOCKET, opt, 4 * 1024 * 1024)
        except OSError: pass
    if SRC_BIND: s.bind((SRC_BIND, 0))
    return s

out = {{"ok": False, "rtt_ms": None, "tcp_upload": None, "tcp_download": None, "udp_upload": None, "udp_download": None, "errors": []}}
try:
    ctrl = new_tcp(8.0)
    ctrl.settimeout(max(15.0, float(CFG["duration_sec"]) + 12.0))
    ctrl.sendall((json.dumps({{"token": TOK, "role": "ctrl"}}) + "\\n").encode())
    ctrl_f = ctrl.makefile("r", encoding="utf-8", errors="replace")
except Exception as e:
    out["error"] = f"Control connection to {{TARGET[0]}}:{{TARGET[1]}} failed: {{e}}"
    print(CFG["marker"] + json.dumps(out))
    sys.exit(0)

def rpc(obj):
    ctrl.sendall((json.dumps(obj) + "\\n").encode())
    line = ctrl_f.readline()
    if not line: raise RuntimeError("Control channel closed unexpectedly")
    return json.loads(line)

try:
    rtts = []
    for i in range(5):
        t0 = time.perf_counter()
        rpc({{"cmd": "PING", "i": i}})
        rtts.append((time.perf_counter() - t0) * 1000.0)
    out["rtt_ms"] = {{"min": round(min(rtts), 2), "avg": round(sum(rtts) / len(rtts), 2), "max": round(max(rtts), 2)}}
    dur, streams = CFG["duration_sec"], CFG["tcp_streams"]

    if CFG["run_tcp"]:
        try:
            rpc({{"cmd": "TCP_UP", "streams": streams, "duration": dur}})
            barrier, payload = threading.Barrier(streams), b"\\x5a" * 131072
            def up_w():
                s = None
                try:
                    s = new_tcp(8.0)
                    s.sendall((json.dumps({{"token": TOK, "role": "up"}}) + "\\n").encode())
                    try: barrier.wait(timeout=2.0)
                    except threading.BrokenBarrierError: pass
                    end_at = time.perf_counter() + dur
                    while time.perf_counter() < end_at: s.sendall(payload)
                except Exception: pass
                finally:
                    if s:
                        try: s.close()
                        except OSError: pass
            ts = [threading.Thread(target=up_w, daemon=True) for _ in range(streams)]
            for t in ts: t.start()
            for t in ts: t.join()
            st = rpc({{"cmd": "TCP_UP_STAT", "duration": dur}})
            out["tcp_upload"] = {{"mbps": st.get("mbps", 0.0), "bytes": st.get("bytes", 0), "elapsed_sec": st.get("elapsed_sec", dur), "streams": streams}}
        except Exception as e:
            out["errors"].append(f"TCP upload failed: {{e}}")

        try:
            rpc({{"cmd": "TCP_DOWN", "streams": streams, "duration": dur}})
            rx_lock, rx_st = threading.Lock(), {{"bytes": 0, "t0": None, "t1": None}}
            def dn_w():
                s = None
                try:
                    s = new_tcp(8.0)
                    s.settimeout(dur + 6.0)
                    s.sendall((json.dumps({{"token": TOK, "role": "down"}}) + "\\n").encode())
                    while True:
                        chunk = s.recv(131072)
                        if not chunk: break
                        now = time.perf_counter()
                        with rx_lock:
                            if rx_st["t0"] is None: rx_st["t0"] = now
                            rx_st["t1"] = now
                            rx_st["bytes"] += len(chunk)
                except Exception: pass
                finally:
                    if s:
                        try: s.close()
                        except OSError: pass
            ts = [threading.Thread(target=dn_w, daemon=True) for _ in range(streams)]
            for t in ts: t.start()
            for t in ts: t.join()
            ctrl.settimeout(dur + 8.0)
            ack = json.loads(ctrl_f.readline() or "{{}}")
            b, t0, t1 = rx_st["bytes"], rx_st["t0"], rx_st["t1"]
            el = max(0.05, (t1 - t0) if (t0 is not None and t1 is not None and t1 > t0) else dur)
            out["tcp_download"] = {{"mbps": round((b * 8.0) / (el * 1e6), 2), "bytes": b, "elapsed_sec": round(el, 3), "streams": ack.get("streams_served", streams)}}
        except Exception as e:
            out["errors"].append(f"TCP download failed: {{e}}")

    if CFG["run_udp"]:
        plen, um = CFG["udp_payload_bytes"], CFG["udp_mbps"]
        try:
            rpc({{"cmd": "UDP_UP"}})
            us = new_udp()
            buf = bytearray(b"\\x55" * plen)
            buf[16:24] = MAGIC
            bps, t0, seq, sent_b = um * 1e6, time.perf_counter(), 0, 0
            end_at = t0 + dur
            while time.perf_counter() < end_at:
                struct.pack_into("!QQ", buf, 0, seq, time.perf_counter_ns())
                try: us.sendto(buf, TARGET)
                except OSError: break
                seq += 1
                sent_b += plen
                ahead = (t0 + (sent_b * 8.0) / bps) - time.perf_counter()
                if ahead > 0.0015: time.sleep(min(ahead, 0.01))
            us.close()
            st = rpc({{"cmd": "UDP_UP_STAT", "tx_pkts": seq, "duration": dur}})
            out["udp_upload"] = {{
                "mbps": st.get("mbps", 0.0), "target_mbps": um, "loss_pct": st.get("loss_pct", 100.0),
                "jitter_ms": st.get("jitter_ms"), "rx_pkts": st.get("rx_pkts", 0), "tx_pkts": seq,
                "ooo_pkts": st.get("ooo_pkts", 0), "elapsed_sec": st.get("elapsed_sec", dur),
            }}
        except Exception as e:
            out["errors"].append(f"UDP upload failed: {{e}}")

        try:
            ur = new_udp()
            ur.settimeout(0.2)
            reg_pkt = struct.pack("!QQ8s", 0xFFFFFFFFFFFFFFFF, 0, MAGIC)
            reg_ok = False
            for _ in range(5):
                ur.sendto(reg_pkt, TARGET)
                time.sleep(0.05)
                if rpc({{"cmd": "UDP_DOWN_REG"}}).get("ok"):
                    reg_ok = True
                    break
            if not reg_ok:
                ur.close()
                out["errors"].append("UDP download registration failed — UDP path may be blocked")
            else:
                rx_done = threading.Event()
                ust = {{"rx_p": 0, "rx_b": 0, "max_sq": -1, "ooo": 0, "jit": 0.0, "pt": None, "t0": None, "t1": None}}
                def udp_rx():
                    while not rx_done.is_set():
                        try: data, _ = ur.recvfrom(65535)
                        except socket.timeout: continue
                        except OSError: break
                        if len(data) < 24: continue
                        sq, tx_ns, mag = struct.unpack("!QQ8s", data[:24])
                        if mag != MAGIC or sq == 0xFFFFFFFFFFFFFFFF: continue
                        now = time.perf_counter()
                        if ust["t0"] is None: ust["t0"] = now
                        ust["t1"] = now
                        ust["rx_p"] += 1
                        ust["rx_b"] += len(data)
                        if sq < ust["max_sq"]: ust["ooo"] += 1
                        elif sq > ust["max_sq"]: ust["max_sq"] = sq
                        tr = now - (tx_ns / 1e9)
                        if ust["pt"] is not None:
                            ust["jit"] += (abs(tr - ust["pt"]) - ust["jit"]) / 16.0
                        ust["pt"] = tr
                rt = threading.Thread(target=udp_rx, daemon=True)
                rt.start()
                ctrl.settimeout(dur + 8.0)
                udp_dn_ack = rpc({{"cmd": "UDP_DOWN", "duration": dur, "mbps": um, "payload": plen}})
                if not udp_dn_ack.get("ok"):
                    rx_done.set(); rt.join(timeout=1.0); ur.close()
                    out["errors"].append(udp_dn_ack.get("error") or "UDP download failed to start")
                else:
                    srv_done = json.loads(ctrl_f.readline() or "{{}}")
                    time.sleep(0.25)
                    rx_done.set(); rt.join(timeout=1.0); ur.close()
                    tx_p, rx_p = max(1, int(srv_done.get("tx_pkts", 0))), ust["rx_p"]
                    el = max(0.05, (ust["t1"] - ust["t0"]) if (ust["t0"] is not None and ust["t1"] is not None and ust["t1"] > ust["t0"]) else dur)
                    loss = round(max(0.0, min(100.0, (1.0 - (rx_p / tx_p)) * 100.0)), 2)
                    jit = round(ust["jit"] * 1000.0, 2) if rx_p > 1 else None
                    mbps = round((ust["rx_b"] * 8.0) / (el * 1e6), 2) if rx_p > 0 else 0.0
                    out["udp_download"] = {{
                        "mbps": mbps, "target_mbps": um, "loss_pct": loss, "jitter_ms": jit,
                        "rx_pkts": rx_p, "tx_pkts": tx_p, "ooo_pkts": ust["ooo"], "elapsed_sec": round(el, 3),
                    }}
        except Exception as e:
            out["errors"].append(f"UDP download failed: {{e}}")

    try: rpc({{"cmd": "QUIT"}})
    except Exception: pass
    out["ok"] = any(out.get(k) is not None for k in ("tcp_upload", "tcp_download", "udp_upload", "udp_download"))
finally:
    try: ctrl.close()
    except OSError: pass

print(CFG["marker"] + json.dumps(out))
"""


def parse_speedtest_output(stdout: str) -> Optional[Dict[str, Any]]:
    """Extracts the structured speedtest JSON payload from client stdout."""
    for line in reversed((stdout or "").splitlines()):
        if _SPEEDTEST_MARKER in line:
            raw = line.split(_SPEEDTEST_MARKER, 1)[1].strip()
            try:
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, dict) else None
            except ValueError:
                return None
    return None


def evaluate_speedtest_quality(result: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Computes an overall link quality grade and diagnostic insights from TCP/UDP metrics."""
    tcp_up = (result.get("tcp_upload") or {}).get("mbps")
    tcp_dn = (result.get("tcp_download") or {}).get("mbps")
    udp_up = result.get("udp_upload") or {}
    udp_dn = result.get("udp_download") or {}
    rtt_avg = (result.get("rtt_ms") or {}).get("avg")

    insights: List[str] = []
    losses = [float(x["loss_pct"]) for x in (udp_up, udp_dn) if isinstance(x.get("loss_pct"), (int, float))]
    max_loss = max(losses) if losses else 0.0
    jitters = [float(x["jitter_ms"]) for x in (udp_up, udp_dn) if isinstance(x.get("jitter_ms"), (int, float))]
    max_jitter = max(jitters) if jitters else 0.0
    tcp_vals = [float(v) for v in (tcp_up, tcp_dn) if isinstance(v, (int, float))]
    min_tcp = min(tcp_vals) if tcp_vals else None
    max_tcp = max(tcp_vals) if tcp_vals else None

    if max_loss >= 20.0:
        insights.append(f"Severe UDP packet loss ({max_loss:.1f}%) — check ISP UDP throttling, tunnel MTU, or switch to TCP-TUN / XHTTP-Split.")
    elif max_loss >= 3.0:
        insights.append(f"Moderate UDP packet loss ({max_loss:.1f}%) — consider lowering tunnel MTU by 20-40 bytes or testing another UDP target rate.")
    if max_jitter >= 25.0:
        insights.append(f"Elevated UDP jitter ({max_jitter:.1f} ms) — transit route may experience queuing or ECMP path variance.")
    if isinstance(tcp_up, (int, float)) and isinstance(tcp_dn, (int, float)) and max(tcp_up, tcp_dn) > 5.0:
        if min(tcp_up, tcp_dn) / max(tcp_up, tcp_dn) < 0.25:
            weak_dir = "upload" if tcp_up < tcp_dn else "download"
            insights.append(f"Strong TCP asymmetry ({weak_dir} is much slower) — inspect directional shaping, Half-Spoof return path, or BBR tuning.")
    udp_vals = [float(x["mbps"]) for x in (udp_up, udp_dn) if isinstance(x.get("mbps"), (int, float))]
    if min_tcp is not None and udp_vals and max(udp_vals) >= 20.0 and min_tcp < 5.0 and max_loss < 5.0:
        insights.append("UDP flows cleanly while TCP is heavily limited — possible TCP window/pacing bottleneck or MSS clamping mismatch.")
    if rtt_avg is not None and rtt_avg >= 220.0:
        insights.append(f"High baseline RTT ({rtt_avg:.1f} ms) — higher TCP parallel streams (4-8) help sustain throughput across long BDP paths.")

    if not result.get("ok") or max_loss >= 25.0 or (min_tcp is not None and min_tcp < 2.0):
        grade = "poor"
    elif max_loss >= 5.0 or max_jitter >= 30.0 or (min_tcp is not None and min_tcp < 10.0):
        grade = "fair"
    elif max_loss >= 1.0 or max_jitter >= 12.0 or (min_tcp is not None and min_tcp < 35.0):
        grade = "good"
    else:
        grade = "excellent"

    if not insights and result.get("ok"):
        insights.append("TCP and UDP streams completed with low loss and stable jitter across the tested path.")

    return {
        "grade": grade,
        "max_udp_loss_pct": round(max_loss, 2) if losses else None,
        "max_udp_jitter_ms": round(max_jitter, 2) if jitters else None,
        "min_tcp_mbps": round(min_tcp, 2) if min_tcp is not None else None,
        "max_tcp_mbps": round(max_tcp, 2) if max_tcp is not None else None,
        "insights": insights,
        "mode": cfg["mode"],
    }


def _build_detached_launcher_command(
    pid_file: str, ready_file: str, log_file: str, script_file: str
) -> str:
    """Builds a detached Python daemonizer command that closes inherited FDs so SSH exits cleanly."""
    launcher_src = (
        "import os, subprocess, sys, time\n"
        "p, r, l, s = sys.argv[1:5]\n"
        "for x in (p, r, l, s):\n"
        "    if os.path.exists(x): os.remove(x)\n"
        "with open(s, 'wb') as sf:\n"
        "    sf.write(sys.stdin.buffer.read())\n"
        "with open(l, 'wb') as lf:\n"
        "    proc = subprocess.Popen([sys.executable, '-u', s], stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)\n"
        "dl = time.time() + 8.0\n"
        "while time.time() < dl:\n"
        "    if os.path.exists(r) and os.path.getsize(r) > 0:\n"
        "        with open(r, 'r', encoding='utf-8') as rf: sys.stdout.write(rf.read())\n"
        "        sys.exit(0)\n"
        "    if proc.poll() is not None:\n"
        "        break\n"
        "    time.sleep(0.05)\n"
        "if os.path.exists(l):\n"
        "    with open(l, 'r', encoding='utf-8', errors='replace') as lf: sys.stderr.write(lf.read()[-800:])\n"
        "sys.exit(1)\n"
    )
    launch_hex = launcher_src.encode("utf-8").hex()
    return (
        f"python3 -c 'exec(bytes.fromhex(\"{launch_hex}\").decode())' "
        f"{shlex.quote(pid_file)} {shlex.quote(ready_file)} {shlex.quote(log_file)} {shlex.quote(script_file)}"
    )


def run_tunnel_speedtest_sync(
    cfg: Dict[str, Any],
    *,
    job_id: Optional[str] = None,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Executes the ephemeral server+client speedtest across two registered SSH nodes."""
    def _log(step: str, msg: str) -> None:
        if job_id:
            _update_job(job_id, step=step, log=msg)

    token = secrets.token_hex(16)
    tag = token[:10]
    script_file = f"/tmp/xfwd_spd_{tag}.py"
    ready_file = f"/tmp/xfwd_spd_{tag}.ready"
    pid_file = f"/tmp/xfwd_spd_{tag}.pid"
    log_file = f"/tmp/xfwd_spd_{tag}.log"

    phases = (2 if cfg["run_tcp"] else 0) + (2 if cfg["run_udp"] else 0)
    total_dur = cfg["duration_sec"] * max(1, phases)
    srv_py = _build_server_python_script(
        cfg["target_bind_ip"], cfg["port"], token, ready_file, pid_file, total_dur + 35
    )
    launch_cmd = _build_detached_launcher_command(pid_file, ready_file, log_file, script_file)

    try:
        _log("starting_server", f"Starting ephemeral benchmark responder on {cfg['target_label']} ({cfg['target_bind_ip']})...")
        srv_res = run_node_command(
            cfg["target_node_id"], launch_cmd, timeout=30.0, stdin_text=srv_py,
            nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
        )
        if not srv_res.get("ok"):
            return False, _format_node_command_error(srv_res, "Failed to start speedtest responder on target server"), {}

        m_port = re.search(r"PORT=(\d+)", srv_res.get("stdout", ""))
        if not m_port:
            return False, "Target responder did not report a listening port", {}
        bound_port = int(m_port.group(1))

        _log(
            "running_benchmark",
            f"Running {'TCP + ' if cfg['run_tcp'] else ''}{'UDP ' if cfg['run_udp'] else ''}upload/download from {cfg['source_label']} -> {cfg['target_ip']}:{bound_port} ({cfg['mode']})...",
        )
        cli_py = _build_client_python_script(cfg, bound_port, token)
        cli_res = run_node_command(
            cfg["source_node_id"], "python3 -u -",
            timeout=float(total_dur + 35), stdin_text=cli_py, nodes_path_override=nodes_path_override,
            ssh_dir_override=ssh_dir_override, runner=runner,
        )
        if not cli_res.get("ok") and not cli_res.get("stdout"):
            return False, _format_node_command_error(cli_res, "Speedtest client execution failed on source node"), {}

        parsed = parse_speedtest_output(cli_res.get("stdout", ""))
        if not parsed:
            return False, _format_node_command_error(cli_res, "Speedtest client returned invalid or incomplete output"), {}
        if not parsed.get("ok"):
            err_msg = parsed.get("error") or "; ".join(parsed.get("errors") or []) or "Speedtest failed across both protocols"
            return False, err_msg, {"raw": parsed}

        return True, "", {
            "mode": cfg["mode"], "protocol": cfg["protocol"], "label": cfg["label"], "ifname": cfg["ifname"],
            "source_node_id": cfg["source_node_id"], "target_node_id": cfg["target_node_id"],
            "source_label": cfg["source_label"], "target_label": cfg["target_label"],
            "source_bind_ip": cfg["source_bind_ip"], "target_ip": cfg["target_ip"], "port": bound_port,
            "duration_sec": cfg["duration_sec"], "tcp_streams": cfg["tcp_streams"],
            "udp_mbps": cfg["udp_mbps"], "udp_payload_bytes": cfg["udp_payload_bytes"],
            "rtt_ms": parsed.get("rtt_ms"),
            "tcp_upload": parsed.get("tcp_upload"), "tcp_download": parsed.get("tcp_download"),
            "udp_upload": parsed.get("udp_upload"), "udp_download": parsed.get("udp_download"),
            "errors": parsed.get("errors") or [],
            "verdict": evaluate_speedtest_quality(parsed, cfg),
            "tested_at": int(time.time()),
        }
    finally:
        cleanup_cmd = (
            f"if [ -f {shlex.quote(pid_file)} ]; then kill \"$(cat {shlex.quote(pid_file)})\" 2>/dev/null || true; fi; "
            f"rm -f {shlex.quote(script_file)} {shlex.quote(ready_file)} {shlex.quote(pid_file)} {shlex.quote(log_file)}"
        )
        try:
            run_node_command(
                cfg["target_node_id"], cleanup_cmd, timeout=10.0,
                nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner,
            )
        except Exception:
            pass


def start_tunnel_speedtest_job(
    raw_payload: Dict[str, Any],
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Queues an asynchronous two-node TCP+UDP speedtest job."""
    ok_v, err_v, cfg = validate_speedtest_payload(raw_payload, nodes_path_override=nodes_path_override)
    if not ok_v:
        return False, err_v, {}

    sig = ("speedtest", cfg["source_node_id"], cfg["target_node_id"], cfg["target_ip"])
    ok_q, _err_q, job_id = _enqueue_tunnel_job(
        sig, "starting", f"Queued {cfg['mode'].upper()} speedtest ({cfg['source_label']} <-> {cfg['target_label']})"
    )
    if not ok_q:
        return False, "A speed test between these servers is already running.", {}

    def _run() -> None:
        try:
            ok_st, err_st, res_st = run_tunnel_speedtest_sync(
                cfg, job_id=job_id, nodes_path_override=nodes_path_override,
                ssh_dir_override=ssh_dir_override, runner=runner,
            )
            if ok_st:
                _update_job(job_id, status="succeeded", step="done", result=res_st, log="Speed test completed")
            else:
                _update_job(job_id, status="failed", step="failed", error=err_st, result=res_st or None, log=f"ERROR: {err_st}")
        except Exception as exc:
            _update_job(job_id, status="failed", step="failed", error=str(exc), log=f"ERROR: {exc}")

    threading.Thread(target=_run, daemon=True).start()
    return True, "", {"job_id": job_id}
