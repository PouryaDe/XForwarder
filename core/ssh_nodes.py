#!/usr/bin/env python3
"""
XForwarder - Multi-Node SSH Orchestration & Hardware Profiler
Manages Primary and Remote server nodes using native Python stdlib + OpenSSH.
Supports ephemeral SSH_ASKPASS login, automatic Ed25519 key enrollment,
optional encrypted credential fallback, and hardware/kernel capability profiling.
"""

import hashlib
import hmac
import io
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from core.ssh_socks5_bridge import mask_socks5_proxy_url, parse_socks5_proxy_url
except ImportError:
    from ssh_socks5_bridge import mask_socks5_proxy_url, parse_socks5_proxy_url

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRIDGE_SCRIPT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ssh_socks5_bridge.py")
PRIMARY_NODE_ID = "primary"
USERNAME_REGEX = re.compile(r"^[a-z_][a-z0-9_.-]{0,31}$")
HOSTNAME_REGEX = re.compile(
    r"^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(\.[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*$"
)
_UNSAFE_CONTROL_CHARS = set("\r\n\x00")
_NODES_LOCK = threading.RLock()
_KEYGEN_LOCK = threading.Lock()
_PRIMARY_PROFILE_LOCK = threading.Lock()
_PRIMARY_PROFILE_CACHE: Dict[str, Any] = {"ts": 0.0, "profile": None, "status": "online"}
_PRIMARY_PROFILE_TTL = 60.0


def _get_storage_dir() -> str:
    """Returns persistent configuration directory (/etc/xforwarder or temp dir on Windows)."""
    if sys.platform == "win32":
        d = os.path.join(tempfile.gettempdir(), "xforwarder_test_state")
        os.makedirs(d, exist_ok=True)
        return d
    for candidate in ("/etc/xforwarder", "/etc/forward-manager"):
        if os.path.isdir(candidate):
            return candidate
    try:
        os.makedirs("/etc/xforwarder", mode=0o755, exist_ok=True)
        return "/etc/xforwarder"
    except Exception:
        d = os.path.join(tempfile.gettempdir(), "xforwarder_state")
        os.makedirs(d, exist_ok=True)
        return d


def get_nodes_file_path(path_override: Optional[str] = None) -> str:
    """Returns path to nodes.json store."""
    return path_override or os.path.join(_get_storage_dir(), "nodes.json")


def get_ssh_dir(dir_override: Optional[str] = None) -> str:
    """Ensures and returns the panel SSH directory with 0700 permissions."""
    ssh_dir = dir_override or os.path.join(_get_storage_dir(), "ssh")
    os.makedirs(ssh_dir, mode=0o700, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(ssh_dir, 0o700)
        except Exception:
            pass
    return ssh_dir


def get_panel_key_paths(ssh_dir_override: Optional[str] = None) -> Tuple[str, str]:
    """Returns (private_key_path, public_key_path) for the panel Ed25519 keypair."""
    ssh_dir = get_ssh_dir(ssh_dir_override)
    return os.path.join(ssh_dir, "id_ed25519"), os.path.join(ssh_dir, "id_ed25519.pub")


def get_known_hosts_path(ssh_dir_override: Optional[str] = None) -> str:
    """Returns path to the panel-isolated SSH known_hosts file (0600)."""
    kh = os.path.join(get_ssh_dir(ssh_dir_override), "known_hosts")
    if not os.path.exists(kh):
        try:
            if os.name == "posix":
                os.close(os.open(kh, os.O_WRONLY | os.O_CREAT, 0o600))
            else:
                with open(kh, "a", encoding="utf-8"):
                    pass
        except Exception:
            pass
    return kh


def _remove_known_host_entries(host: str, port: int, ssh_dir_override: Optional[str] = None) -> None:
    """Removes stale host key entries when a remote node is deleted or its host/port changes."""
    keygen_bin = shutil.which("ssh-keygen")
    kh = get_known_hosts_path(ssh_dir_override)
    if not keygen_bin or not os.path.isfile(kh) or not host:
        return
    targets = [host] if int(port or 22) == 22 else [f"[{host}]:{int(port)}", host]
    for target in targets:
        try:
            subprocess.run([keygen_bin, "-R", target, "-f", kh], capture_output=True, timeout=5)
        except Exception:
            pass


def _atomic_write_restricted(path: str, content: str) -> bool:
    """Atomically writes sensitive file content with 0600 permissions."""
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if os.name == "posix":
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
            os.chmod(tmp, 0o600)
        else:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(content)
        os.replace(tmp, path)
        return True
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False


def _atomic_write_json(path: str, data: Any) -> bool:
    """Atomically persists JSON data with 0600 permissions."""
    return _atomic_write_restricted(path, json.dumps(data, indent=2, ensure_ascii=False))


def _get_or_create_master_secret(secret_path_override: Optional[str] = None) -> bytes:
    """Loads or lazily creates the 32-byte host-local key for optional fallback password encryption."""
    path = secret_path_override or os.path.join(_get_storage_dir(), ".node_secret")
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = f.read().strip()
            if len(raw) >= 64:
                return bytes.fromhex(raw[:64])
        except Exception:
            pass
    key_bytes = secrets.token_bytes(32)
    _atomic_write_restricted(path, key_bytes.hex())
    return key_bytes


def _derive_keystream(key_bytes: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hashlib.sha256(key_bytes + nonce + counter.to_bytes(4, "big")).digest())
        counter += 1
    return bytes(out[:length])


def encrypt_node_secret(plaintext: str, key_bytes: Optional[bytes] = None) -> str:
    """Encrypts optional fallback SSH secret using stdlib SHA-256 CTR + HMAC-SHA256."""
    if not plaintext:
        return ""
    k = key_bytes or _get_or_create_master_secret()
    nonce = secrets.token_bytes(16)
    pt = plaintext.encode("utf-8")
    ct = bytes(a ^ b for a, b in zip(pt, _derive_keystream(k, nonce, len(pt))))
    mac = hmac.new(k, b"xfwd-node-secret-v1" + nonce + ct, hashlib.sha256).digest()
    return f"v1${nonce.hex()}${ct.hex()}${mac.hex()}"


def decrypt_node_secret(token: str, key_bytes: Optional[bytes] = None) -> str:
    """Verifies HMAC and decrypts optional fallback SSH secret. Raises ValueError on tamper."""
    if not token:
        return ""
    parts = str(token).split("$")
    if len(parts) != 4 or parts[0] != "v1":
        raise ValueError("Unsupported encrypted secret format")
    k = key_bytes or _get_or_create_master_secret()
    nonce, ct, mac = bytes.fromhex(parts[1]), bytes.fromhex(parts[2]), bytes.fromhex(parts[3])
    expected_mac = hmac.new(k, b"xfwd-node-secret-v1" + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(mac, expected_mac):
        raise ValueError("Secret integrity verification failed")
    pt = bytes(a ^ b for a, b in zip(ct, _derive_keystream(k, nonce, len(ct))))
    return pt.decode("utf-8")


def _validate_host(host: str) -> bool:
    if not host or len(host) > 253 or host.startswith("-") or any(c in _UNSAFE_CONTROL_CHARS for c in host):
        return False
    clean = host.strip("[]")
    try:
        ipaddress.ip_address(clean)
        return True
    except ValueError:
        return bool(HOSTNAME_REGEX.fullmatch(clean))


def validate_node_payload(raw: Any, is_create: bool = True) -> Tuple[bool, str, Dict[str, Any]]:
    """Validates remote SSH node registration or partial update payload."""
    if not isinstance(raw, dict):
        return False, "Payload must be a JSON object", {}

    clean: Dict[str, Any] = {}
    if is_create or "label" in raw:
        label = str(raw.get("label", "") or "").strip()
        if not label or len(label) > 64 or any(ord(c) < 32 for c in label):
            return False, "Node label is required (1-64 printable characters)", {}
        clean["label"] = label

    if is_create or "host" in raw:
        host = str(raw.get("host", "") or "").strip().strip("[]")
        if not _validate_host(host):
            return False, "Valid IPv4, IPv6, or hostname is required", {}
        clean["host"] = host

    if is_create or "port" in raw:
        raw_port = raw.get("port", 22)
        if isinstance(raw_port, bool):
            return False, "SSH port must be an integer between 1 and 65535", {}
        try:
            port = int(raw_port)
        except (TypeError, ValueError):
            return False, "SSH port must be an integer between 1 and 65535", {}
        if not (1 <= port <= 65535):
            return False, "SSH port must be between 1 and 65535", {}
        clean["port"] = port

    if is_create or "username" in raw:
        username = str(raw.get("username", "root") or "root").strip()
        if not USERNAME_REGEX.fullmatch(username):
            return False, "Invalid SSH username format", {}
        clean["username"] = username

    if is_create or any(k in raw for k in ("auth_mode", "password", "private_key")):
        auth_mode = str(raw.get("auth_mode", "password") or "password").strip().lower()
        if auth_mode not in ("password", "key", "enrolled_key"):
            return False, "auth_mode must be 'password' or 'key'", {}
        clean["auth_mode"] = auth_mode
        password, private_key = raw.get("password"), raw.get("private_key")
        if password is not None:
            if not isinstance(password, str) or "\x00" in password or len(password) > 512:
                return False, "Invalid SSH password format or length", {}
            clean["password"] = password
        if private_key is not None:
            if not isinstance(private_key, str) or len(private_key) > 16384:
                return False, "Invalid SSH private key", {}
            clean["private_key"] = private_key.strip()
        if is_create:
            if auth_mode == "password" and not clean.get("password"):
                return False, "SSH password is required when auth_mode is 'password'", {}
            if auth_mode == "key" and not clean.get("private_key"):
                return False, "SSH private key is required when auth_mode is 'key'", {}

    if "keep_password" in raw or is_create:
        clean["keep_password"] = bool(raw.get("keep_password", False))
    if "role_hint" in raw or is_create:
        rh = str(raw.get("role_hint", "auto") or "auto").strip().lower()
        clean["role_hint"] = rh if rh in ("auto", "iran", "kharej") else "auto"

    if "socks5_proxy" in raw:
        ok_p, err_p, parsed_p = parse_socks5_proxy_url(raw.get("socks5_proxy"))
        if not ok_p:
            return False, err_p, {}
        clean["socks5_proxy"] = parsed_p["canonical_url"] if parsed_p else ""
    elif is_create:
        clean["socks5_proxy"] = ""

    if "clear_socks5_proxy" in raw:
        clean["clear_socks5_proxy"] = bool(raw.get("clear_socks5_proxy"))

    return True, "", clean


def ensure_panel_ssh_keypair(ssh_dir_override: Optional[str] = None) -> Tuple[str, str]:
    """Generates and returns (private_key_path, public_key_str) for XForwarder panel SSH auth."""
    priv_path, pub_path = get_panel_key_paths(ssh_dir_override)
    with _KEYGEN_LOCK:
        if os.path.isfile(priv_path) and os.path.isfile(pub_path):
            with open(pub_path, "r", encoding="utf-8") as pf:
                pub_text = pf.read().strip()
            if pub_text:
                return priv_path, pub_text

        keygen_bin = shutil.which("ssh-keygen")
        if not keygen_bin:
            raise RuntimeError("ssh-keygen binary not found on panel host")
        for stale in (priv_path, pub_path):
            if os.path.exists(stale):
                try:
                    os.remove(stale)
                except Exception:
                    pass
        res = subprocess.run(
            [keygen_bin, "-t", "ed25519", "-N", "", "-C", "xforwarder-panel", "-f", priv_path],
            capture_output=True, text=True, timeout=15,
        )
        if res.returncode != 0 or not os.path.isfile(pub_path):
            raise RuntimeError(f"Failed to generate Ed25519 SSH keypair: {(res.stderr or res.stdout).strip()}")
        if os.name == "posix":
            os.chmod(priv_path, 0o600)
            os.chmod(pub_path, 0o644)
        with open(pub_path, "r", encoding="utf-8") as pf:
            return priv_path, pf.read().strip()


def load_nodes_store(path_override: Optional[str] = None) -> List[Dict[str, Any]]:
    """Loads registered remote SSH nodes from disk."""
    path = get_nodes_file_path(path_override)
    with _NODES_LOCK:
        if not os.path.isfile(path):
            return []
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("nodes"), list):
                return [n for n in data["nodes"] if isinstance(n, dict)]
            if isinstance(data, list):
                return [n for n in data if isinstance(n, dict)]
        except Exception:
            pass
    return []


def save_nodes_store(nodes: List[Dict[str, Any]], path_override: Optional[str] = None) -> bool:
    """Atomically saves remote SSH nodes list to disk."""
    path = get_nodes_file_path(path_override)
    with _NODES_LOCK:
        return _atomic_write_json(path, {"schema_version": 1, "nodes": nodes})


def _classify_ssh_error(stderr: str, returncode: int) -> Tuple[str, str]:
    low = (stderr or "").lower()
    if "remote host identification has changed" in low or "host key verification failed" in low:
        return "host_key_mismatch", "SSH host key changed or failed verification. Remove stale known_hosts entry and retry."
    if "permission denied" in low or "authentication failed" in low or "too many authentication failures" in low:
        return "auth_failed", "SSH authentication failed. Verify username, password, or private key."
    if "connection refused" in low:
        return "connection_refused", "SSH connection refused (verify SSH daemon is running and port is open)."
    if "timed out" in low or "operation timed out" in low:
        return "timeout", "SSH connection timed out (host unreachable or firewall blocked)."
    if "no route to host" in low or "could not resolve hostname" in low or "name or service not known" in low:
        return "unreachable", "Remote host is unreachable or hostname could not be resolved."
    return "ssh_error", (stderr or f"SSH command failed with exit code {returncode}").strip()[:400]


_NO_PROXY_RETRY_CODES = {"auth_failed", "host_key_mismatch", "missing_ssh", "no_credentials"}


def _should_fallback_to_proxy(res: Dict[str, Any]) -> bool:
    """
    Returns True only when a failed direct SSH attempt failed at the transport/network layer
    (e.g. ConnectTimeout, connection refused, unreachable host, or OpenSSH exit 255),
    and False when SSH already connected and executed the remote command (exit 1..254)
    or failed authentication/host-key verification.
    """
    if res.get("ok"):
        return False
    code = str(res.get("code") or "")
    if code in _NO_PROXY_RETRY_CODES:
        return False
    if code == "ssh_error":
        rc = res.get("returncode")
        if rc is not None and int(rc) != 255:
            return False
    return True


def _execute_ssh_attempt(
    host: str,
    port: int,
    username: str,
    remote_cmd: str,
    *,
    password: Optional[str] = None,
    private_key_path: Optional[str] = None,
    private_key_content: Optional[str] = None,
    stdin_data: Optional[Any] = None,
    timeout: float = 20.0,
    connect_timeout: int = 10,
    socks5_proxy: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Dict[str, Any]:
    """Executes a single OpenSSH attempt (direct or tunneled via stdlib SOCKS5 ProxyCommand)."""
    ssh_bin = shutil.which("ssh")
    if not ssh_bin:
        return {"ok": False, "code": "missing_ssh", "error": "OpenSSH client ('ssh') is not installed on panel server", "stdout": "", "stderr": ""}

    known_hosts = get_known_hosts_path(ssh_dir_override)
    base_args = [
        ssh_bin, "-p", str(port),
        "-o", f"ConnectTimeout={int(connect_timeout)}", "-o", "ConnectionAttempts=1",
        "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2",
        # Skip Kerberos/GSSAPI negotiation to prevent 2-10s handshake stalls on remote Ubuntu/Debian VPS nodes
        "-o", "GSSAPIAuthentication=no",
        "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={known_hosts}",
        "-o", "PubkeyAuthentication=yes",
    ]
    if socks5_proxy:
        py_bin = shlex.quote(sys.executable or "python3")
        bridge_q = shlex.quote(BRIDGE_SCRIPT_PATH)
        base_args.extend(["-o", f"ProxyCommand={py_bin} {bridge_q} %h %p"])

    exec_fn = runner or subprocess.run
    is_binary = isinstance(stdin_data, (bytes, bytearray))

    with tempfile.TemporaryDirectory(prefix="xfwd_ssh_") as tmpdir:
        env = os.environ.copy()
        if socks5_proxy:
            env["XFWD_SOCKS5_PROXY"] = socks5_proxy

        key_file = private_key_path
        if private_key_content:
            key_file = os.path.join(tmpdir, "id_tmp")
            with open(key_file, "w", encoding="utf-8", newline="\n") as kf:
                kf.write(private_key_content.strip() + "\n")
            if os.name == "posix":
                os.chmod(key_file, 0o600)

        if key_file and not password:
            base_args.extend(["-i", key_file, "-o", "BatchMode=yes", "-o", "PasswordAuthentication=no"])
        elif password:
            askpass = os.path.join(tmpdir, "askpass.sh")
            with open(askpass, "w", encoding="utf-8", newline="\n") as af:
                # Read password from child env so secrets never touch the askpass file on disk
                af.write("#!/bin/sh\nprintenv XFWD_SSH_PASS\n")
            if os.name == "posix":
                os.chmod(askpass, 0o700)
            env["XFWD_SSH_PASS"] = password
            env["SSH_ASKPASS"] = askpass
            env["SSH_ASKPASS_REQUIRE"] = "force"
            env["DISPLAY"] = env.get("DISPLAY") or ":0"
            base_args.extend([
                "-o", "BatchMode=no",
                "-o", "PreferredAuthentications=password,keyboard-interactive",
                "-o", "PubkeyAuthentication=no",
                "-o", "NumberOfPasswordPrompts=1",
            ])
        else:
            return {"ok": False, "code": "no_credentials", "error": "No SSH key or password available for node", "stdout": "", "stderr": ""}

        base_args.extend([f"{username}@{host}", remote_cmd])
        try:
            kwargs: Dict[str, Any] = {"input": stdin_data, "capture_output": True, "text": not is_binary, "timeout": timeout, "env": env}
            if password and os.name == "posix":
                kwargs["start_new_session"] = True
            res = exec_fn(base_args, **kwargs)
            stdout = res.stdout.decode("utf-8", errors="replace") if is_binary and isinstance(res.stdout, bytes) else (res.stdout or "")
            stderr = res.stderr.decode("utf-8", errors="replace") if is_binary and isinstance(res.stderr, bytes) else (res.stderr or "")
            if res.returncode == 0:
                return {"ok": True, "code": "ok", "stdout": stdout, "stderr": stderr, "returncode": 0}
            err_code, err_msg = _classify_ssh_error(stderr or stdout, res.returncode)
            return {"ok": False, "code": err_code, "error": err_msg, "stdout": stdout, "stderr": stderr, "returncode": res.returncode}
        except subprocess.TimeoutExpired:
            return {"ok": False, "code": "timeout", "error": f"SSH command timed out after {int(timeout)}s", "stdout": "", "stderr": ""}
        except Exception as e:
            return {"ok": False, "code": "ssh_error", "error": str(e), "stdout": "", "stderr": ""}


def _run_ssh_command(
    host: str,
    port: int,
    username: str,
    remote_cmd: str,
    *,
    password: Optional[str] = None,
    private_key_path: Optional[str] = None,
    private_key_content: Optional[str] = None,
    stdin_data: Optional[Any] = None,
    timeout: float = 20.0,
    socks5_proxy: Optional[str] = None,
    force_proxy: bool = False,
    prefer_proxy: bool = False,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Dict[str, Any]:
    """
    Executes an OpenSSH command directly first, automatically falling back to `socks5_proxy`
    on network/reachability failures unless `force_proxy` skips the direct attempt or
    `prefer_proxy` tries the known-working proxy first.
    """
    common = dict(
        password=password,
        private_key_path=private_key_path,
        private_key_content=private_key_content,
        stdin_data=stdin_data,
        ssh_dir_override=ssh_dir_override,
        runner=runner,
    )
    if socks5_proxy and force_proxy:
        res = _execute_ssh_attempt(host, port, username, remote_cmd, timeout=timeout, connect_timeout=10, socks5_proxy=socks5_proxy, **common)
        res["via_proxy"] = True
        return res

    if socks5_proxy and prefer_proxy:
        proxy_res = _execute_ssh_attempt(
            host, port, username, remote_cmd, timeout=timeout, connect_timeout=10, socks5_proxy=socks5_proxy, **common
        )
        if proxy_res.get("ok") or not _should_fallback_to_proxy(proxy_res):
            proxy_res["via_proxy"] = True
            return proxy_res
        direct_res = _execute_ssh_attempt(
            host, port, username, remote_cmd, timeout=timeout, connect_timeout=5, socks5_proxy=None, **common
        )
        direct_res["via_proxy"] = False
        return direct_res

    direct_connect_to = 5 if socks5_proxy else 10
    direct_res = _execute_ssh_attempt(
        host, port, username, remote_cmd, timeout=timeout, connect_timeout=direct_connect_to, socks5_proxy=None, **common
    )
    if direct_res.get("ok") or not socks5_proxy or not _should_fallback_to_proxy(direct_res):
        direct_res["via_proxy"] = False
        return direct_res

    proxy_res = _execute_ssh_attempt(
        host, port, username, remote_cmd, timeout=timeout, connect_timeout=10, socks5_proxy=socks5_proxy, **common
    )
    proxy_res["via_proxy"] = True
    if not proxy_res.get("ok"):
        proxy_res["error"] = f"Direct SSH failed ({direct_res.get('error', 'unreachable')}); SOCKS5 proxy fallback failed ({proxy_res.get('error', 'error')})"
    return proxy_res


def _build_remote_wrapper(cmd: str, username: str) -> str:
    if username == "root":
        return cmd
    escaped = cmd.replace("'", "'\"'\"'")
    return f"if [ \"$(id -u)\" -eq 0 ]; then {cmd}; else sudo -n sh -c '{escaped}'; fi"


def _resolve_node_proxy(node: Dict[str, Any]) -> str:
    """Decrypts optional SOCKS5 proxy fallback URL stored on a node record."""
    enc_p = node.get("enc_socks5_proxy") or ""
    if not enc_p:
        return ""
    try:
        return decrypt_node_secret(enc_p)
    except ValueError:
        return ""


def _resolve_node_auth(node: Dict[str, Any], ssh_dir_override: Optional[str] = None) -> Tuple[bool, str, Optional[str], Optional[str]]:
    """Resolves (ok, error_code_or_msg, priv_path, password) for an existing remote node."""
    priv_path, _ = get_panel_key_paths(ssh_dir_override)
    if bool(node.get("key_enrolled")) and os.path.isfile(priv_path):
        return True, "", priv_path, None
    if node.get("enc_password"):
        try:
            return True, "", None, decrypt_node_secret(node["enc_password"])
        except ValueError as e:
            return False, str(e), None, None
    return False, "No SSH key or password available for node", None, None


def _compute_mem_tier(ram_mb: int) -> Tuple[str, str]:
    if ram_mb < 1000:
        return "low", "Small (<1 GB)"
    if ram_mb < 2500:
        return "medium", "Medium (1-2.5 GB)"
    if ram_mb < 4500:
        return "large", "Large (2.5-4.5 GB)"
    return "high", "High-Spec (>=4.5 GB)"


_PROBE_SCRIPT = r"""
set +e
echo "HOSTNAME=$(hostname 2>/dev/null || echo unknown)"
echo "OS_PRETTY=$(. /etc/os-release 2>/dev/null && printf '%s' "${PRETTY_NAME:-Linux}" || uname -s)"
echo "KERNEL=$(uname -r 2>/dev/null || echo unknown)"
echo "ARCH=$(uname -m 2>/dev/null || echo unknown)"
echo "VIRT=$(systemd-detect-virt 2>/dev/null || echo none)"
echo "CPU_CORES=$(nproc 2>/dev/null || grep -c '^processor' /proc/cpuinfo 2>/dev/null || echo 1)"
echo "RAM_MB=$(awk '/MemTotal:/ {printf "%d", $2/1024}' /proc/meminfo 2>/dev/null || echo 1024)"
WAN_IF=$(ip -o -4 route show to default 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1); exit}}')
echo "WAN_IFACE=${WAN_IF}"
echo "WAN_MTU=$(cat "/sys/class/net/${WAN_IF}/mtu" 2>/dev/null || echo 1500)"
echo "WAN_IPS=$(ip -o -4 addr show dev "${WAN_IF}" scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | tr '\n' ',' | sed 's/,$//')"
echo "RX_QUEUES=$(ls -d "/sys/class/net/${WAN_IF}/queues"/rx-* 2>/dev/null | wc -l | tr -d ' ')"
echo "TX_QUEUES=$(ls -d "/sys/class/net/${WAN_IF}/queues"/tx-* 2>/dev/null | wc -l | tr -d ' ')"
echo "NIC_DRIVER=$(basename "$(readlink -f "/sys/class/net/${WAN_IF}/device/driver" 2>/dev/null)" 2>/dev/null || echo unknown)"
echo "BBR_AVAIL=$(grep -qw bbr /proc/sys/net/ipv4/tcp_available_congestion_control 2>/dev/null && echo 1 || echo 0)"
echo "HAS_NFT=$(command -v nft >/dev/null 2>&1 && echo 1 || echo 0)"
echo "HAS_SWANCTL=$(command -v swanctl >/dev/null 2>&1 && echo 1 || echo 0)"
echo "HAS_GCC=$(command -v gcc >/dev/null 2>&1 && echo 1 || echo 0)"
echo "HAS_CLANG=$(command -v clang >/dev/null 2>&1 && echo 1 || echo 0)"
echo "HAS_TC=$(command -v tc >/dev/null 2>&1 && echo 1 || echo 0)"
echo "HAS_ETHTOOL=$(command -v ethtool >/dev/null 2>&1 && echo 1 || echo 0)"
echo "MOD_XFRM=$(modprobe -n xfrm_interface >/dev/null 2>&1 || [ -d /sys/module/xfrm_interface ] && echo 1 || echo 0)"
echo "MOD_GRE=$(modprobe -n ip_gre >/dev/null 2>&1 || [ -d /sys/module/ip_gre ] && echo 1 || echo 0)"
echo "MOD_IPIP=$(modprobe -n ipip >/dev/null 2>&1 || [ -d /sys/module/ipip ] && echo 1 || echo 0)"
echo "MOD_FOU=$(modprobe -n fou >/dev/null 2>&1 || [ -d /sys/module/fou ] && echo 1 || echo 0)"
echo "HAS_TUN=$([ -c /dev/net/tun ] && echo 1 || modprobe -n tun >/dev/null 2>&1 && echo 1 || echo 0)"
echo "IPV6_DISABLED=$(grep -qw 'ipv6.disable=1' /proc/cmdline 2>/dev/null && echo 1 || echo 0)"
echo "IS_ROOT=$([ "$(id -u)" -eq 0 ] && echo 1 || (sudo -n true >/dev/null 2>&1 && echo 1 || echo 0))"
""".strip()


def parse_probe_output(stdout: str) -> Dict[str, Any]:
    """Parses probe key=value lines into structured hardware and tunnel readiness data."""
    kv = {k.strip(): v.strip() for line in (stdout or "").splitlines() if "=" in line for k, v in [line.split("=", 1)]}
    to_int = lambda key, default: max(1, int(kv[key])) if str(kv.get(key, "")).isdigit() else default
    flag = lambda key: kv.get(key, "0") == "1"

    ram_mb = to_int("RAM_MB", 1024)
    cpu_cores = to_int("CPU_CORES", 1)
    tier, tier_label = _compute_mem_tier(ram_mb)
    virt = kv.get("VIRT", "none") or "none"
    is_ovz = virt.lower() == "openvz"
    ipv6_disabled = flag("IPV6_DISABLED")

    esp_ready = flag("MOD_XFRM") and not ipv6_disabled and not is_ovz
    gre_ready = flag("MOD_GRE") and flag("MOD_FOU") and not is_ovz
    ipip_ready = flag("MOD_IPIP") and flag("MOD_FOU") and not is_ovz
    tun_ready = flag("HAS_TUN")
    bpftun_ready = not is_ovz

    return {
        "hostname": kv.get("HOSTNAME", "unknown"),
        "os_pretty": kv.get("OS_PRETTY", "Linux"),
        "kernel": kv.get("KERNEL", "unknown"),
        "arch": kv.get("ARCH", "x86_64"),
        "virt": virt,
        "is_container": virt.lower() in ("openvz", "lxc", "docker", "podman"),
        "cpu_cores": cpu_cores,
        "ram_mb": ram_mb,
        "mem_tier": tier,
        "mem_tier_label": tier_label,
        "wan_iface": kv.get("WAN_IFACE", "eth0") or "eth0",
        "wan_mtu": to_int("WAN_MTU", 1500),
        "wan_ips": [ip.strip() for ip in (kv.get("WAN_IPS", "") or "").split(",") if ip.strip()],
        "rx_queues": to_int("RX_QUEUES", 1),
        "tx_queues": to_int("TX_QUEUES", 1),
        "nic_driver": kv.get("NIC_DRIVER", "unknown"),
        "bbr_available": flag("BBR_AVAIL"),
        "has_root": flag("IS_ROOT"),
        "ipv6_disabled_boot": ipv6_disabled,
        "tools": {"nft": flag("HAS_NFT"), "swanctl": flag("HAS_SWANCTL"), "gcc": flag("HAS_GCC"), "ethtool": flag("HAS_ETHTOOL")},
        "modules": {"xfrm_interface": flag("MOD_XFRM"), "ip_gre": flag("MOD_GRE"), "ipip": flag("MOD_IPIP"), "fou": flag("MOD_FOU"), "tun": tun_ready},
        "capabilities": {
            "esp_direct": "ready" if (esp_ready and flag("HAS_SWANCTL")) else ("needs_packages" if esp_ready else "unsupported"),
            "gre_fou": "ready" if (gre_ready and flag("HAS_NFT")) else ("needs_packages" if gre_ready else "unsupported"),
            "ipip_fou": "ready" if (ipip_ready and flag("HAS_NFT")) else ("needs_packages" if ipip_ready else "unsupported"),
            "tcp_tun": "ready" if (tun_ready and flag("HAS_GCC")) else ("needs_packages" if tun_ready else "unsupported"),
            "udp_rotate": "ready" if (tun_ready and flag("HAS_GCC")) else ("needs_packages" if tun_ready else "unsupported"),
            "bpf_tun": "ready" if (bpftun_ready and flag("HAS_TC") and flag("HAS_GCC") and flag("HAS_CLANG")) else ("needs_packages" if bpftun_ready else "unsupported"),
            "backhaul": "ready" if tun_ready else "unsupported",
            "none_tun": "ready" if tun_ready else "unsupported",
            "xhttp_split": "ready",
        },
        "probed_at": int(time.time()),
    }


def _probe_local_windows_fallback() -> Dict[str, Any]:
    return {
        "hostname": socket.gethostname() or "local-dev",
        "os_pretty": "Windows (Dev Preview)",
        "kernel": sys.version.split()[0],
        "arch": "x86_64",
        "virt": "none",
        "is_container": False,
        "cpu_cores": max(1, int(os.cpu_count() or 2)),
        "ram_mb": 4096,
        "mem_tier": "large",
        "mem_tier_label": "Large (2.5-4.5 GB)",
        "wan_iface": "eth0",
        "wan_mtu": 1500,
        "wan_ips": [],
        "rx_queues": 1,
        "tx_queues": 1,
        "nic_driver": "virtual",
        "bbr_available": True,
        "has_root": True,
        "ipv6_disabled_boot": False,
        "tools": {"nft": True, "swanctl": True, "gcc": True, "ethtool": True},
        "modules": {"xfrm_interface": True, "ip_gre": True, "ipip": True, "fou": True, "tun": True},
        "capabilities": {"esp_direct": "ready", "gre_fou": "ready", "ipip_fou": "ready", "tcp_tun": "ready", "udp_rotate": "ready", "bpf_tun": "ready", "backhaul": "ready", "none_tun": "ready", "xhttp_split": "ready"},
        "probed_at": int(time.time()),
    }


def run_node_command(
    node_id: str,
    command: str,
    *,
    timeout: float = 30.0,
    stdin_text: Optional[str] = None,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Dict[str, Any]:
    """Executes a shell command locally for Primary or over SSH for a registered remote node."""
    if node_id == PRIMARY_NODE_ID:
        if sys.platform == "win32" and runner is None:
            return {"ok": False, "code": "windows_unsupported", "error": "Local Linux shell execution requires Linux host", "stdout": "", "stderr": ""}
        exec_fn = runner or subprocess.run
        try:
            res = exec_fn(["bash", "-c", command], input=stdin_text, capture_output=True, text=True, timeout=timeout)
            if res.returncode == 0:
                return {"ok": True, "code": "ok", "stdout": res.stdout or "", "stderr": res.stderr or "", "returncode": 0}
            return {"ok": False, "code": "command_failed", "error": (res.stderr or res.stdout or f"Exit {res.returncode}").strip()[:500], "stdout": res.stdout or "", "stderr": res.stderr or "", "returncode": res.returncode}
        except subprocess.TimeoutExpired:
            return {"ok": False, "code": "timeout", "error": f"Local command timed out after {int(timeout)}s", "stdout": "", "stderr": ""}
        except Exception as e:
            return {"ok": False, "code": "exec_error", "error": str(e), "stdout": "", "stderr": ""}

    node = next((n for n in load_nodes_store(nodes_path_override) if n.get("id") == node_id), None)
    if not node:
        return {"ok": False, "code": "not_found", "error": f"Node '{node_id}' not found", "stdout": "", "stderr": ""}

    ok_auth, auth_err, priv_path, password = _resolve_node_auth(node, ssh_dir_override)
    if not ok_auth:
        return {"ok": False, "code": "secret_corrupt", "error": auth_err, "stdout": "", "stderr": ""}

    return _run_ssh_command(
        node["host"], int(node.get("port", 22)), node.get("username", "root"),
        _build_remote_wrapper(command, node.get("username", "root")),
        password=password, private_key_path=priv_path, stdin_data=stdin_text,
        timeout=timeout, socks5_proxy=_resolve_node_proxy(node) or None,
        prefer_proxy=bool(node.get("last_via_proxy")) and runner is None,
        ssh_dir_override=ssh_dir_override, runner=runner,
    )


def sync_directory_to_node(
    node_id: str,
    local_dir: str,
    remote_dir: str,
    *,
    timeout: float = 30.0,
    exclude_names: Tuple[str, ...] = (),
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Dict[str, Any]:
    """Stages a local directory (e.g. tunnels/IPIP-FOU) to a remote node via tar-over-SSH."""
    if node_id == PRIMARY_NODE_ID:
        return {"ok": True, "path": local_dir}
    if not os.path.isdir(local_dir):
        return {"ok": False, "code": "missing_source", "error": f"Source directory not found: {local_dir}"}

    node = next((n for n in load_nodes_store(nodes_path_override) if n.get("id") == node_id), None)
    if not node:
        return {"ok": False, "code": "not_found", "error": f"Node '{node_id}' not found"}

    ok_auth, auth_err, priv_path, password = _resolve_node_auth(node, ssh_dir_override)
    if not ok_auth:
        return {"ok": False, "code": "secret_corrupt", "error": auth_err}

    excl = set(exclude_names or ())
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for entry in os.listdir(local_dir):
            if entry in excl:
                continue
            tf.add(os.path.join(local_dir, entry), arcname=entry)

    remote_q = remote_dir.replace("'", "'\"'\"'")
    remote_cmd = _build_remote_wrapper(
        f"mkdir -p '{remote_q}' && tar -xzf - -C '{remote_q}' && find '{remote_q}' -type f -name '*.sh' -exec chmod +x {{}} +",
        node.get("username", "root"),
    )
    res = _run_ssh_command(
        node["host"], int(node.get("port", 22)), node.get("username", "root"),
        remote_cmd, password=password, private_key_path=priv_path, stdin_data=buf.getvalue(),
        timeout=timeout, socks5_proxy=_resolve_node_proxy(node) or None,
        ssh_dir_override=ssh_dir_override, runner=runner,
    )
    return {"ok": True, "path": remote_dir, "via_proxy": bool(res.get("via_proxy", False))} if res.get("ok") else res


def probe_node_profile(
    node_id: str,
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Dict[str, Any]:
    """Probes live OS, hardware resources, WAN MTU, and kernel tunnel readiness for a node."""
    if node_id == PRIMARY_NODE_ID and sys.platform == "win32" and runner is None:
        return {"ok": True, "profile": _probe_local_windows_fallback()}
    res = run_node_command(node_id, _PROBE_SCRIPT, timeout=20.0, nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner)
    if not res.get("ok"):
        return res
    profile = parse_probe_output(res.get("stdout", ""))
    if not profile.get("has_root"):
        return {"ok": False, "code": "privilege_required", "error": "SSH login succeeded, but user lacks root or passwordless sudo privileges.", "profile": profile}
    return {"ok": True, "profile": profile, "via_proxy": bool(res.get("via_proxy", False))}


def get_primary_node_record(
    *,
    probe_live: bool = True,
    runner: Optional[Callable] = None,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Synthesizes the built-in Primary (local panel server) node record."""
    profile: Dict[str, Any] = {}
    status = "online"
    if probe_live:
        now = time.monotonic()
        use_cache = runner is None and not force_refresh
        if use_cache:
            with _PRIMARY_PROFILE_LOCK:
                if (
                    _PRIMARY_PROFILE_CACHE["profile"] is not None
                    and (now - _PRIMARY_PROFILE_CACHE["ts"]) < _PRIMARY_PROFILE_TTL
                ):
                    profile = dict(_PRIMARY_PROFILE_CACHE["profile"])
                    status = str(_PRIMARY_PROFILE_CACHE["status"])
        if not profile:
            res = probe_node_profile(PRIMARY_NODE_ID, runner=runner)
            if res.get("ok"):
                profile = res.get("profile", {})
            else:
                status = "degraded"
                profile = _probe_local_windows_fallback() if sys.platform == "win32" else {}
            if runner is None:
                with _PRIMARY_PROFILE_LOCK:
                    _PRIMARY_PROFILE_CACHE["ts"] = time.monotonic()
                    _PRIMARY_PROFILE_CACHE["profile"] = dict(profile)
                    _PRIMARY_PROFILE_CACHE["status"] = status

    wan_ips = profile.get("wan_ips", [])
    return {
        "id": PRIMARY_NODE_ID,
        "label": "Primary Server (Panel Host)",
        "host": wan_ips[0] if wan_ips else "127.0.0.1",
        "port": 22,
        "username": "root",
        "auth_mode": "local",
        "key_enrolled": True,
        "keep_password": False,
        "is_primary": True,
        "role_hint": "iran",
        "status": status,
        "last_seen": int(time.time()),
        "profile": profile,
    }


def sanitize_node_for_api(node: Dict[str, Any]) -> Dict[str, Any]:
    """Redacts any encrypted secret material before returning node objects via HTTP API."""
    if not isinstance(node, dict):
        return {}
    raw_proxy = _resolve_node_proxy(node)
    masked_proxy = mask_socks5_proxy_url(raw_proxy) if raw_proxy else ""
    return {
        "id": node.get("id"),
        "label": node.get("label", ""),
        "host": node.get("host", ""),
        "port": int(node.get("port", 22) or 22),
        "username": node.get("username", "root"),
        "auth_mode": node.get("auth_mode", "enrolled_key"),
        "key_enrolled": bool(node.get("key_enrolled", False)),
        "has_saved_password": bool(node.get("enc_password")),
        "keep_password": bool(node.get("keep_password", False)),
        "has_socks5_proxy": bool(node.get("enc_socks5_proxy")),
        "socks5_proxy_masked": masked_proxy,
        "last_via_proxy": bool(node.get("last_via_proxy", False)),
        "is_primary": bool(node.get("is_primary", False)),
        "role_hint": node.get("role_hint", "auto"),
        "status": node.get("status", "unknown"),
        "last_error": node.get("last_error", ""),
        "last_seen": node.get("last_seen"),
        "created_at": node.get("created_at"),
        "profile": node.get("profile") or {},
    }


def list_all_nodes(
    *,
    probe_primary: bool = True,
    nodes_path_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> List[Dict[str, Any]]:
    """Returns Primary node followed by sanitized remote SSH nodes."""
    primary = get_primary_node_record(probe_live=probe_primary, runner=runner)
    remotes = [sanitize_node_for_api(n) for n in load_nodes_store(nodes_path_override)]
    return [primary] + remotes


def test_ssh_credentials_and_profile(
    payload: Dict[str, Any],
    *,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Dict[str, Any]:
    """Tests SSH connectivity, root/sudo rights, and hardware specs without modifying remote server."""
    ok, err, clean = validate_node_payload(payload, is_create=True)
    if not ok:
        return {"ok": False, "code": "validation_error", "error": err}

    res = _run_ssh_command(
        clean["host"], clean["port"], clean["username"], _build_remote_wrapper(_PROBE_SCRIPT, clean["username"]),
        password=clean.get("password") if clean["auth_mode"] == "password" else None,
        private_key_content=clean.get("private_key") if clean["auth_mode"] == "key" else None,
        timeout=15.0, socks5_proxy=clean.get("socks5_proxy") or None,
        ssh_dir_override=ssh_dir_override, runner=runner,
    )
    if not res.get("ok"):
        return res
    profile = parse_probe_output(res.get("stdout", ""))
    if not profile.get("has_root"):
        return {"ok": False, "code": "privilege_required", "error": "SSH login succeeded, but user does not have root or passwordless sudo access.", "profile": profile}
    return {"ok": True, "profile": profile, "via_proxy": bool(res.get("via_proxy", False))}


def connect_and_enroll_node(
    payload: Dict[str, Any],
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Validates SSH access, auto-enrolls XForwarder Ed25519 key into remote authorized_keys,
    verifies key-based login, probes hardware specs, and discards plaintext password by default.
    """
    ok, err, clean = validate_node_payload(payload, is_create=True)
    if not ok:
        return False, err, {}

    with _NODES_LOCK:
        for n in load_nodes_store(nodes_path_override):
            if n.get("host") == clean["host"] and int(n.get("port", 22)) == clean["port"] and n.get("username") == clean["username"]:
                return False, f"Node {clean['username']}@{clean['host']}:{clean['port']} is already registered", {}

    test_res = test_ssh_credentials_and_profile(clean, ssh_dir_override=ssh_dir_override, runner=runner)
    if not test_res.get("ok"):
        return False, test_res.get("error", "SSH connection failed"), {"code": test_res.get("code")}

    profile = test_res.get("profile", {})
    socks5_proxy = clean.get("socks5_proxy") or None
    used_proxy = bool(test_res.get("via_proxy", False))
    key_enrolled = False
    enroll_warning = ""
    try:
        priv_path, pub_key = ensure_panel_ssh_keypair(ssh_dir_override)
        install_cmd = (
            "umask 077 && mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
            "touch ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys && "
            "KEY=$(cat) && "
            "if ! grep -Fqx \"$KEY\" ~/.ssh/authorized_keys 2>/dev/null; then printf '%s\\n' \"$KEY\" >> ~/.ssh/authorized_keys; fi"
        )
        enr = _run_ssh_command(
            clean["host"], clean["port"], clean["username"], install_cmd,
            password=clean.get("password") if clean["auth_mode"] == "password" else None,
            private_key_content=clean.get("private_key") if clean["auth_mode"] == "key" else None,
            stdin_data=pub_key + "\n", timeout=15.0,
            socks5_proxy=socks5_proxy, force_proxy=used_proxy,
            ssh_dir_override=ssh_dir_override, runner=runner,
        )
        used_proxy = used_proxy or bool(enr.get("via_proxy", False))
        if enr.get("ok"):
            verify_res = _run_ssh_command(
                clean["host"], clean["port"], clean["username"], "echo xfwd_key_ok",
                private_key_path=priv_path, timeout=10.0,
                socks5_proxy=socks5_proxy, force_proxy=used_proxy,
                ssh_dir_override=ssh_dir_override, runner=runner,
            )
            used_proxy = used_proxy or bool(verify_res.get("via_proxy", False))
            if verify_res.get("ok") and "xfwd_key_ok" in verify_res.get("stdout", ""):
                key_enrolled = True
            else:
                enroll_warning = "SSH key added to authorized_keys, but key-based login verification failed."
        else:
            enroll_warning = enr.get("error", "Failed to write authorized_keys")
    except Exception as e:
        enroll_warning = str(e)

    enc_password = ""
    if clean.get("password") and (clean.get("keep_password") or not key_enrolled):
        enc_password = encrypt_node_secret(clean["password"])
    if not key_enrolled and not enc_password:
        return False, f"SSH key enrollment failed ({enroll_warning}) and no fallback password is available.", {}

    enc_socks5_proxy = encrypt_node_secret(socks5_proxy) if socks5_proxy else ""
    now = int(time.time())
    record = {
        "id": f"node-{secrets.token_hex(4)}",
        "label": clean["label"],
        "host": clean["host"],
        "port": clean["port"],
        "username": clean["username"],
        "auth_mode": "enrolled_key" if key_enrolled else clean["auth_mode"],
        "key_enrolled": key_enrolled,
        "keep_password": bool(clean.get("keep_password")),
        "enc_password": enc_password,
        "enc_socks5_proxy": enc_socks5_proxy,
        "last_via_proxy": used_proxy,
        "is_primary": False,
        "role_hint": clean.get("role_hint", "auto"),
        "status": "online",
        "last_error": enroll_warning if not key_enrolled else "",
        "last_seen": now,
        "created_at": now,
        "profile": profile,
    }
    # Re-check under lock after network I/O to avoid overwriting concurrent registrations
    with _NODES_LOCK:
        existing = load_nodes_store(nodes_path_override)
        for n in existing:
            if n.get("host") == clean["host"] and int(n.get("port", 22)) == clean["port"] and n.get("username") == clean["username"]:
                return False, f"Node {clean['username']}@{clean['host']}:{clean['port']} is already registered", {}
        existing.append(record)
        if not save_nodes_store(existing, nodes_path_override):
            return False, "Failed to persist node configuration", {}
    return True, "", {"node": sanitize_node_for_api(record), "warning": enroll_warning, "via_proxy": used_proxy}


def update_node_record(
    node_id: str,
    payload: Dict[str, Any],
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Updates remote node metadata and optionally rotates/clears saved fallback password."""
    if node_id == PRIMARY_NODE_ID:
        return False, "Primary node properties cannot be edited here", {}
    ok, err, clean = validate_node_payload(payload, is_create=False)
    if not ok:
        return False, err, {}

    with _NODES_LOCK:
        nodes = load_nodes_store(nodes_path_override)
        idx = next((i for i, n in enumerate(nodes) if n.get("id") == node_id), None)
        if idx is None:
            return False, "Node not found", {}
        node = dict(nodes[idx])
        endpoint_changed = (
            ("host" in clean and clean["host"] != node.get("host"))
            or ("port" in clean and clean["port"] != int(node.get("port", 22) or 22))
            or ("username" in clean and clean["username"] != node.get("username"))
        )
        if endpoint_changed:
            _remove_known_host_entries(node.get("host", ""), int(node.get("port", 22) or 22), ssh_dir_override)
            node["key_enrolled"] = False
            node["auth_mode"] = clean.get("auth_mode", "password")

        for field in ("label", "host", "port", "username", "role_hint", "keep_password"):
            if field in clean:
                node[field] = clean[field]
        if clean.get("password"):
            node["enc_password"] = encrypt_node_secret(clean["password"])
        elif "keep_password" in clean and not clean["keep_password"] and node.get("key_enrolled"):
            node["enc_password"] = ""
        if clean.get("clear_socks5_proxy"):
            node["enc_socks5_proxy"] = ""
            node["last_via_proxy"] = False
        elif clean.get("socks5_proxy"):
            node["enc_socks5_proxy"] = encrypt_node_secret(clean["socks5_proxy"])
        nodes[idx] = node
        if not save_nodes_store(nodes, nodes_path_override):
            return False, "Failed to save updated node", {}
        return True, "", sanitize_node_for_api(node)


def refresh_node_status(
    node_id: str,
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Re-probes node reachability, root access, and hardware/kernel capabilities."""
    if node_id == PRIMARY_NODE_ID:
        return True, "", get_primary_node_record(probe_live=True, runner=runner)

    res = probe_node_profile(node_id, nodes_path_override=nodes_path_override, ssh_dir_override=ssh_dir_override, runner=runner)
    with _NODES_LOCK:
        nodes = load_nodes_store(nodes_path_override)
        idx = next((i for i, n in enumerate(nodes) if n.get("id") == node_id), None)
        if idx is None:
            return False, "Node not found", {}
        node = dict(nodes[idx])
        if res.get("ok"):
            node["status"] = "online"
            node["last_error"] = ""
            node["last_seen"] = int(time.time())
            node["last_via_proxy"] = bool(res.get("via_proxy", False))
            node["profile"] = res.get("profile", {})
        else:
            node["status"] = "offline"
            node["last_error"] = res.get("error", "Probe failed")
        nodes[idx] = node
        save_nodes_store(nodes, nodes_path_override)
    return bool(res.get("ok")), res.get("error", ""), sanitize_node_for_api(node)


def test_registered_node_ssh(
    node_id: str,
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
    runner: Optional[Callable] = None,
) -> Tuple[bool, str, Dict[str, Any], Dict[str, Any]]:
    """Tests live SSH connectivity & root capability for a saved node, returning diagnostic telemetry."""
    t0 = time.perf_counter()
    ok, err, node_obj = refresh_node_status(
        node_id,
        nodes_path_override=nodes_path_override,
        ssh_dir_override=ssh_dir_override,
        runner=runner,
    )
    latency_ms = round(max(0.0, (time.perf_counter() - t0) * 1000.0), 1)
    prof = node_obj.get("profile") if isinstance(node_obj.get("profile"), dict) else {}
    auth_mode = (
        "local"
        if node_obj.get("is_primary")
        else ("enrolled_key" if node_obj.get("key_enrolled") else str(node_obj.get("auth_mode") or "password"))
    )
    ssh_test = {
        "ok": bool(ok),
        "node_id": str(node_id),
        "label": str(node_obj.get("label") or node_id),
        "host": str(node_obj.get("host") or ""),
        "port": int(node_obj.get("port") or 22),
        "username": str(node_obj.get("username") or "root"),
        "is_primary": bool(node_obj.get("is_primary", False)),
        "status": str(node_obj.get("status") or ("online" if ok else "offline")),
        "latency_ms": latency_ms,
        "via_proxy": bool(node_obj.get("last_via_proxy", False)),
        "auth_mode": auth_mode,
        "has_root": bool(prof.get("has_root", False)),
        "error": str(err or node_obj.get("last_error") or ""),
    }
    return bool(ok), str(err or ""), node_obj, ssh_test


def delete_node_record(
    node_id: str,
    *,
    nodes_path_override: Optional[str] = None,
    ssh_dir_override: Optional[str] = None,
) -> Tuple[bool, str]:
    """Removes a registered remote SSH node and cleans up its isolated known_hosts entry."""
    if node_id == PRIMARY_NODE_ID:
        return False, "Primary panel host node cannot be deleted"
    with _NODES_LOCK:
        nodes = load_nodes_store(nodes_path_override)
        target = next((n for n in nodes if n.get("id") == node_id), None)
        if not target:
            return False, "Node not found"
        filtered = [n for n in nodes if n.get("id") != node_id]
        if not save_nodes_store(filtered, nodes_path_override):
            return False, "Failed to save updated nodes list"
        # Only remove known_hosts entry if no other registered node shares the same host:port
        still_used = any(
            n.get("host") == target.get("host") and int(n.get("port", 22) or 22) == int(target.get("port", 22) or 22)
            for n in filtered
        )
        if not still_used:
            _remove_known_host_entries(target.get("host", ""), int(target.get("port", 22) or 22), ssh_dir_override)
        return True, ""
