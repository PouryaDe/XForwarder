#!/usr/bin/env python3
"""
XForwarder - Native Python Stdlib SOCKS5 ProxyCommand Bridge for OpenSSH
Allows OpenSSH (`ssh -o ProxyCommand=...`) to reach remote Linux nodes through
unauthenticated or username/password-authenticated SOCKS5 proxies (including
3x-ui / Xray `socks://` share links) with zero external pip/OS dependencies.
"""

import base64
import ipaddress
import os
import selectors
import socket
import sys
import threading
import time
from typing import Any, Dict, Optional, Tuple
from urllib.parse import unquote, urlparse

VALID_SOCKS5_SCHEMES = ("socks5", "socks5h", "socks")
_UNSAFE_PROXY_CHARS = set("\r\n\x00")
_SOCKS5_ERRORS = {
    1: "General SOCKS server failure",
    2: "Connection not allowed by ruleset",
    3: "Network unreachable via proxy",
    4: "Target host unreachable via proxy",
    5: "Connection refused by target SSH port",
    6: "TTL expired via proxy",
    7: "SOCKS command not supported",
    8: "Address type not supported by proxy",
}


def _format_host_for_url(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _decode_userinfo(netloc_userinfo: str) -> Tuple[Optional[str], Optional[str]]:
    """Parses `user:pass` or 3x-ui Base64-encoded `userinfo` into `(user, password)`."""
    if ":" in netloc_userinfo:
        user_raw, pass_raw = netloc_userinfo.split(":", 1)
        return unquote(user_raw), unquote(pass_raw)
    raw_u = unquote(netloc_userinfo).strip()
    if raw_u:
        try:
            padded = raw_u + "=" * (-len(raw_u) % 4)
            decoded = base64.b64decode(padded, validate=True).decode("utf-8")
            if ":" in decoded:
                u, p = decoded.split(":", 1)
                return u, p
        except Exception:
            pass
        return raw_u, ""
    return None, None


def parse_socks5_proxy_url(raw_url: Any) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """
    Validates and normalizes a SOCKS5 proxy specification.
    Accepts `socks5://[user:pass@]host:port`, `socks5h://...`, 3x-ui `socks://...`,
    or shorthand `host:port`. Returns `(ok, err_msg, parsed_dict)`.
    """
    if raw_url is None:
        return True, "", None
    if not isinstance(raw_url, str):
        return False, "SOCKS5 proxy must be a string", None
    s = raw_url.strip()
    if not s:
        return True, "", None
    if len(s) > 512 or any(c in _UNSAFE_PROXY_CHARS for c in s) or any(ch.isspace() for ch in s):
        return False, "Invalid SOCKS5 proxy URL format", None

    # Strip share link fragment/tag (e.g. `#panel-proxy`)
    s_clean = s.split("#", 1)[0].strip()
    if "://" not in s_clean:
        s_clean = f"socks5://{s_clean}"

    try:
        parsed = urlparse(s_clean)
    except Exception:
        return False, "Malformed SOCKS5 proxy URL", None

    scheme = (parsed.scheme or "").lower()
    if scheme not in VALID_SOCKS5_SCHEMES:
        return False, "Proxy must use SOCKS5 scheme (socks5://, socks5h://, socks://, or host:port)", None

    netloc = parsed.netloc
    if not netloc:
        return False, "SOCKS5 proxy host and port are required", None

    userinfo = ""
    hostport = netloc
    if "@" in netloc:
        userinfo, hostport = netloc.rsplit("@", 1)

    if hostport.startswith("["):
        end_idx = hostport.find("]")
        if end_idx == -1:
            return False, "Invalid IPv6 host syntax in SOCKS5 proxy", None
        host = hostport[1:end_idx]
        rest = hostport[end_idx + 1:]
        if not rest.startswith(":"):
            return False, "SOCKS5 proxy port is required (e.g. socks5://[::1]:1080)", None
        port_str = rest[1:]
    else:
        if ":" not in hostport:
            return False, "SOCKS5 proxy port is required (e.g. socks5://127.0.0.1:1080)", None
        host, port_str = hostport.rsplit(":", 1)

    host = host.strip()
    if not host or host.startswith("-") or len(host) > 253:
        return False, "Invalid SOCKS5 proxy hostname or IP address", None
    try:
        port = int(port_str)
    except (TypeError, ValueError):
        return False, "SOCKS5 proxy port must be an integer between 1 and 65535", None
    if not (1 <= port <= 65535):
        return False, "SOCKS5 proxy port must be between 1 and 65535", None

    username, password = _decode_userinfo(userinfo) if userinfo else (None, None)
    norm_scheme = "socks5h" if scheme == "socks5h" else "socks5"
    host_fmt = _format_host_for_url(host)
    if username is not None:
        from urllib.parse import quote
        canonical = f"{norm_scheme}://{quote(username, safe='')}:{quote(password or '', safe='')}@{host_fmt}:{port}"
    else:
        canonical = f"{norm_scheme}://{host_fmt}:{port}"

    return True, "", {
        "scheme": norm_scheme,
        "host": host,
        "port": port,
        "username": username,
        "password": password,
        "canonical_url": canonical,
    }


def mask_socks5_proxy_url(raw_url: str) -> str:
    """Returns a UI/API-safe masked SOCKS5 endpoint string without exposing passwords."""
    ok, _, info = parse_socks5_proxy_url(raw_url)
    if not ok or not info:
        return ""
    host_fmt = _format_host_for_url(info["host"])
    if info.get("username") is not None:
        u = info["username"]
        user_prefix = f"{u}:***" if u else "***"
        return f"{info['scheme']}://{user_prefix}@{host_fmt}:{info['port']}"
    return f"{info['scheme']}://{host_fmt}:{info['port']}"


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("Unexpected EOF from SOCKS5 proxy")
        buf.extend(chunk)
    return bytes(buf)


def open_socks5_tunnel_socket(
    proxy_info: Dict[str, Any],
    target_host: str,
    target_port: int,
    timeout: float = 10.0,
) -> socket.socket:
    """Connects to `target_host:target_port` via an RFC 1928 / RFC 1929 SOCKS5 proxy."""
    sock = socket.create_connection((proxy_info["host"], int(proxy_info["port"])), timeout=timeout)
    try:
        sock.settimeout(timeout)
        username = proxy_info.get("username")
        password = proxy_info.get("password")
        if username is not None:
            sock.sendall(b"\x05\x02\x00\x02")
        else:
            sock.sendall(b"\x05\x01\x00")

        greeting = _recv_exact(sock, 2)
        if greeting[0] != 5:
            raise OSError("Invalid SOCKS5 proxy greeting response")
        method = greeting[1]
        if method == 2:
            if username is None:
                raise OSError("SOCKS5 proxy requires username/password authentication")
            u_b = username.encode("utf-8")[:255]
            p_b = (password or "").encode("utf-8")[:255]
            sock.sendall(bytes([1, len(u_b)]) + u_b + bytes([len(p_b)]) + p_b)
            auth_resp = _recv_exact(sock, 2)
            if auth_resp[1] != 0:
                raise OSError("SOCKS5 username/password authentication failed")
        elif method != 0:
            raise OSError(f"SOCKS5 proxy selected unsupported auth method {method}")

        clean_target = str(target_host).strip().strip("[]")
        addr_payload: bytes
        try:
            ip_obj = ipaddress.ip_address(clean_target)
            if ip_obj.version == 4:
                addr_payload = b"\x01" + ip_obj.packed
            else:
                addr_payload = b"\x04" + ip_obj.packed
        except ValueError:
            host_b = clean_target.encode("idna")
            if len(host_b) > 255:
                raise ValueError("Target hostname exceeds SOCKS5 255-byte limit")
            addr_payload = b"\x03" + bytes([len(host_b)]) + host_b

        sock.sendall(b"\x05\x01\x00" + addr_payload + int(target_port).to_bytes(2, "big"))
        hdr = _recv_exact(sock, 4)
        if hdr[0] != 5 or hdr[1] != 0:
            err_detail = _SOCKS5_ERRORS.get(hdr[1], f"SOCKS5 CONNECT failed with code {hdr[1]}")
            raise OSError(err_detail)

        atyp = hdr[3]
        if atyp == 1:
            _recv_exact(sock, 6)
        elif atyp == 3:
            alen = _recv_exact(sock, 1)[0]
            _recv_exact(sock, alen + 2)
        elif atyp == 4:
            _recv_exact(sock, 18)
        else:
            raise OSError(f"Unsupported SOCKS5 bound address type {atyp}")

        sock.settimeout(None)
        return sock
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        raise


def _pump_threaded_bridge(sock: socket.socket, stdin_fd: int, stdout_fd: int) -> int:
    """Thread-based full-duplex relay fallback (Windows/non-selectable pipes)."""
    done = threading.Event()

    def _in_to_sock() -> None:
        try:
            while True:
                data = os.read(stdin_fd, 65536)
                if not data:
                    try:
                        sock.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    break
                sock.sendall(data)
        except Exception:
            pass

    t = threading.Thread(target=_in_to_sock, daemon=True)
    t.start()
    try:
        while True:
            data = sock.recv(65536)
            if not data:
                break
            view = memoryview(data)
            written = 0
            while written < len(data):
                written += os.write(stdout_fd, view[written:])
    except Exception:
        pass
    finally:
        done.set()
        try:
            sock.close()
        except Exception:
            pass
    return 0


def relay_stdio_to_socket(sock: socket.socket) -> int:
    """Bidirectionally streams raw bytes between stdio and an open SOCKS5 tunnel socket."""
    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    if os.name == "nt":
        return _pump_threaded_bridge(sock, stdin_fd, stdout_fd)

    sel = selectors.DefaultSelector()
    os.set_blocking(stdin_fd, False)
    sock.setblocking(False)
    sel.register(stdin_fd, selectors.EVENT_READ, data="stdin")
    sel.register(sock, selectors.EVENT_READ, data="sock")

    stdin_open = True
    sock_open = True
    try:
        while sock_open:
            events = sel.select(timeout=30.0)
            for key, _ in events:
                if key.data == "stdin":
                    try:
                        data = os.read(stdin_fd, 65536)
                    except BlockingIOError:
                        continue
                    if not data:
                        stdin_open = False
                        try:
                            sel.unregister(stdin_fd)
                        except Exception:
                            pass
                        try:
                            sock.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        continue
                    # Temporarily block cleanly during write so large tar-over-SSH bursts don't drop bytes
                    sock.setblocking(True)
                    try:
                        sock.sendall(data)
                    finally:
                        sock.setblocking(False)
                elif key.data == "sock":
                    try:
                        data = sock.recv(65536)
                    except BlockingIOError:
                        continue
                    if not data:
                        sock_open = False
                        break
                    view = memoryview(data)
                    written = 0
                    while written < len(data):
                        try:
                            written += os.write(stdout_fd, view[written:])
                        except BlockingIOError:
                            time.sleep(0.005)
            if not stdin_open and not sock_open:
                break
    except Exception:
        return 1
    finally:
        try:
            sel.close()
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass
    return 0


def main() -> int:
    if len(sys.argv) < 3:
        sys.stderr.write("Usage: ssh_socks5_bridge.py <target_host> <target_port>\n")
        return 2
    target_host = sys.argv[1]
    try:
        target_port = int(sys.argv[2])
    except ValueError:
        sys.stderr.write("Invalid target port\n")
        return 2

    proxy_raw = os.environ.get("XFWD_SOCKS5_PROXY", "")
    ok, err, info = parse_socks5_proxy_url(proxy_raw)
    if not ok or not info:
        sys.stderr.write(f"Invalid SOCKS5 proxy configuration: {err or 'missing'}\n")
        return 2

    try:
        sock = open_socks5_tunnel_socket(info, target_host, target_port, timeout=10.0)
    except Exception as e:
        sys.stderr.write(f"SOCKS5 proxy connection failed: {e}\n")
        return 1
    return relay_stdio_to_socket(sock)


if __name__ == "__main__":
    raise SystemExit(main())
