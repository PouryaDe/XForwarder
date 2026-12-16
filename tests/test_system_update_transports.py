#!/usr/bin/env python3
import os
import sys
import json
import socket
import tempfile
import threading
import unittest
import urllib.request
import urllib.error
from http.server import HTTPServer
from unittest.mock import patch

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

from core.config_manager import (
    validate_update_transport_config,
    normalize_update_transport_config,
    migrate_and_normalize_config,
    load_config,
    save_config,
)
from core.service_manager import (
    build_mirror_git_url,
    build_mirror_api_url,
    discover_local_proxies,
    discover_update_transports,
    get_remote_version_info,
    invalidate_remote_version_cache,
    _open_socks5_socket,
    start_system_update,
)
from core.web_server import XForwarderWebHandler, ACTIVE_SESSIONS, SESSION_LOCK, _UPDATE_LOCK, _UPDATE_STATE


class TestSystemUpdateTransports(unittest.TestCase):
    def test_validate_and_normalize_update_transport_config(self):
        ok, err, clean = validate_update_transport_config({
            "transport_mode": "proxy",
            "proxy_url": "socks5h://127.0.0.1:10808",
            "tunnel_iface": "wg0",
            "mirror_url": "https://ghproxy.net/",
        })
        self.assertTrue(ok, err)
        self.assertEqual(clean["transport_mode"], "proxy")
        self.assertEqual(clean["proxy_url"], "socks5h://127.0.0.1:10808")

        # Reject invalid mode, missing required targets, unsafe chars, bad schemes
        for bad_payload in [
            {"transport_mode": "bgp"},
            {"transport_mode": "iface", "tunnel_iface": ""},
            {"transport_mode": "iface", "tunnel_iface": "wg0;rm -rf /"},
            {"transport_mode": "proxy", "proxy_url": ""},
            {"transport_mode": "proxy", "proxy_url": "ftp://127.0.0.1:21"},
            {"transport_mode": "proxy", "proxy_url": "socks5h://127.0.0.1:10808;id"},
            {"transport_mode": "mirror", "mirror_url": "javascript:alert(1)"},
            {"transport_mode": "mirror", "mirror_url": "https://ghproxy.net/$(id)"},
        ]:
            ok_bad, _, _ = validate_update_transport_config(bad_payload, require_target=True)
            self.assertFalse(ok_bad, f"Expected validation failure for {bad_payload}")

        # Schema migration normalizes missing or corrupted system_update safely
        cfg = {"schema_version": 3, "system_update": {"transport_mode": "invalid", "proxy_url": "socks5h://127.0.0.1:10808;bad"}, "rules": []}
        norm_cfg, modified = migrate_and_normalize_config(cfg)
        self.assertTrue(modified)
        self.assertEqual(norm_cfg["system_update"]["transport_mode"], "auto")
        self.assertEqual(norm_cfg["system_update"]["proxy_url"], "")

        # Mirror URL helpers
        self.assertEqual(
            build_mirror_git_url("https://ghproxy.net/"),
            "https://ghproxy.net/https://github.com/PouryaDe/XForwarder.git",
        )
        self.assertEqual(
            build_mirror_api_url("https://ghproxy.net"),
            "https://ghproxy.net/https://api.github.com/repos/PouryaDe/XForwarder/commits/main",
        )

    def test_discover_local_proxies_and_exclude_relay_ports(self):
        # Start a local mock SOCKS5 server on an ephemeral port
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        proxy_port = srv.getsockname()[1]

        # Also start a second listener representing a relay port (to verify exclusion)
        relay_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        relay_srv.bind(("127.0.0.1", 0))
        relay_srv.listen(5)
        relay_port = relay_srv.getsockname()[1]

        stop_flag = threading.Event()

        def _serve_socks():
            srv.settimeout(0.2)
            while not stop_flag.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    greet = conn.recv(16)
                    if greet.startswith(b"\x05"):
                        conn.sendall(b"\x05\x00")
                        req = conn.recv(256)
                        if len(req) >= 4 and req[0] == 5 and req[1] == 1:
                            conn.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x01\xbb")

        th = threading.Thread(target=_serve_socks, daemon=True)
        th.start()

        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                tcp4 = os.path.join(tmpdir, "tcp")
                tcp6 = os.path.join(tmpdir, "tcp6")
                with open(tcp4, "w", encoding="utf-8") as f:
                    f.write("  sl  local_address rem_address   st\n")
                    f.write(f"   0: 0100007F:{proxy_port:04X} 00000000:0000 0A\n")
                    f.write(f"   1: 0100007F:{relay_port:04X} 00000000:0000 0A\n")
                    f.write("   2: 0100007F:1F9A 00000000:0000 0A\n")  # 8090 web port
                with open(tcp6, "w", encoding="utf-8") as f:
                    f.write("  sl  local_address rem_address   st\n")

                fake_cfg = {
                    "web": {"port": 8090},
                    "rules": [{"id": "rule-relay", "port": relay_port, "destinations": []}],
                }
                found = discover_local_proxies(config=fake_cfg, proc_tcp_paths=(tcp4, tcp6))
                urls = [p["url"] for p in found]
                self.assertIn(f"socks5h://127.0.0.1:{proxy_port}", urls)
                self.assertNotIn(f"socks5h://127.0.0.1:{relay_port}", urls)
                self.assertNotIn("http://127.0.0.1:8090", urls)

                # Verify RFC 1928 SOCKS5 CONNECT handshake helper end-to-end
                s = _open_socks5_socket("127.0.0.1", proxy_port, "api.github.com", 443, timeout=2.0)
                s.close()
        finally:
            stop_flag.set()
            srv.close()
            relay_srv.close()

    def test_auto_mode_remote_version_fallback_to_tunnel_or_proxy(self):
        invalidate_remote_version_cache()
        fake_cfg = {
            "schema_version": 3,
            "web": {"port": 8090},
            "system_update": {"transport_mode": "auto", "tunnel_iface": "", "proxy_url": "", "mirror_url": ""},
            "rules": [],
        }
        fake_disc = {
            "ok": True,
            "config": fake_cfg["system_update"],
            "tunnels": [{"name": "wg0", "type": "WireGuard Tunnel", "state": "UP", "ip": "10.0.0.1", "peer_ip": "10.0.0.2", "usable": True, "reachable": True, "latency_ms": 40.0}],
            "local_proxies": [{"url": "socks5h://127.0.0.1:10808", "port": 10808, "proto": "socks5h", "label": "SOCKS5 Local (127.0.0.1:10808)", "verified": True}],
        }
        calls = []

        def _fake_fetch(mode, tunnel_iface="", proxy_url="", mirror_url="", timeout=4.0, allow_git_fallback=True):
            calls.append((mode, tunnel_iface, proxy_url, mirror_url))
            if mode == "direct":
                return False, {}, "Timed out"
            if mode == "proxy" and proxy_url == "socks5h://127.0.0.1:10808":
                return False, {}, "Proxy offline"
            if mode == "iface" and tunnel_iface == "wg0":
                return True, {
                    "remote_commit": "abc9876",
                    "remote_commit_msg": "Via tunnel",
                    "remote_date": "2026-11-24",
                    "repo_url": "https://github.com/PouryaDe/XForwarder",
                }, None
            return False, {}, "Unsupported"

        with patch("core.config_manager.load_config", return_value=fake_cfg), \
             patch("core.service_manager.discover_update_transports", return_value=fake_disc), \
             patch("core.service_manager._fetch_github_commit_single", side_effect=_fake_fetch):
            res = get_remote_version_info(force=True)

        self.assertEqual(res["remote_commit"], "abc9876")
        self.assertIsNone(res["error"])
        self.assertEqual(res["used_transport"]["mode"], "iface")
        self.assertEqual(res["used_transport"]["target"], "wg0")
        self.assertEqual([c[0] for c in calls], ["direct", "proxy", "iface"])

    def test_update_transports_endpoints_and_security(self):
        cfg_orig = load_config()
        orig_su = dict(cfg_orig.get("system_update") or {})
        secret = str(cfg_orig.get("web", {}).get("secret_path", "")).strip().strip("/")
        secret_prefix = f"/{secret}" if secret else ""
        server = HTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
        port = server.server_port
        threading.Thread(target=server.serve_forever, daemon=True).start()

        token = "test_update_transports_tok"
        with SESSION_LOCK:
            ACTIVE_SESSIONS[token] = {
                "username": "admin",
                "created_at": 9999999999.0,
                "last_active": 9999999999.0,
                "expires_at": 9999999999.0,
            }

        try:
            # Unauth GET -> 401
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}{secret_prefix}/api/system/update/transports", timeout=3.0)
            self.assertEqual(ctx.exception.code, 401)

            # Auth GET -> 200
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/system/update/transports",
                headers={"Cookie": f"xfwd_session={token}"}
            )
            with patch("core.web_server.discover_update_transports", return_value={
                "ok": True,
                "config": {"transport_mode": "auto", "tunnel_iface": "", "proxy_url": "", "mirror_url": ""},
                "tunnels": [{"name": "awg0", "type": "AmneziaWG Tunnel", "state": "UP", "usable": True}],
                "local_proxies": [],
            }):
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["tunnels"][0]["name"], "awg0")

            # Invalid Origin POST -> 403
            bad_csrf = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/system/update/transports",
                data=json.dumps({"transport_mode": "iface", "tunnel_iface": "awg0"}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Cookie": f"xfwd_session={token}",
                    "Origin": "https://evil.example",
                }
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_csrf:
                urllib.request.urlopen(bad_csrf, timeout=3.0)
            self.assertEqual(ctx_csrf.exception.code, 403)

            # Malicious iface POST -> 400
            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/system/update/transports",
                data=json.dumps({"transport_mode": "iface", "tunnel_iface": "wg0;id"}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Cookie": f"xfwd_session={token}",
                    "Origin": f"http://127.0.0.1:{port}",
                }
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_400:
                urllib.request.urlopen(bad_req, timeout=3.0)
            self.assertEqual(ctx_400.exception.code, 400)

            # Valid POST saves transport safely
            good_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/system/update/transports",
                data=json.dumps({"transport_mode": "iface", "tunnel_iface": "awg0", "test": False}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Cookie": f"xfwd_session={token}",
                    "Origin": f"http://127.0.0.1:{port}",
                }
            )
            with urllib.request.urlopen(good_req, timeout=3.0) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["system_update"]["tunnel_iface"], "awg0")
        finally:
            cfg_restore = load_config()
            cfg_restore["system_update"] = orig_su or {"transport_mode": "auto", "tunnel_iface": "", "proxy_url": "", "mirror_url": ""}
            save_config(cfg_restore)
            invalidate_remote_version_cache()
            with SESSION_LOCK:
                ACTIVE_SESSIONS.pop(token, None)
            with _UPDATE_LOCK:
                _UPDATE_STATE["status"] = "idle"
                _UPDATE_STATE["start_time"] = 0.0
            server.shutdown()
            server.server_close()

    def test_xforwarder_sh_tty_guard_and_update_helpers(self):
        sh_path = os.path.join(BASE_DIR, "xforwarder.sh")
        with open(sh_path, "r", encoding="utf-8") as f:
            sh = f.read()
        self.assertIn('(exec < /dev/tty) 2>/dev/null', sh)
        self.assertNotIn('exec < /dev/tty 2>/dev/null || true', sh)
        self.assertIn("xfwd_fetch_repo_with_fallback", sh)
        self.assertIn("GIT_HTTP_LOW_SPEED_TIME=12", sh)
        self.assertIn("_xfwd_cleanup_temp_routes", sh)
        with open(os.path.join(BASE_DIR, "core", "service_manager.py"), "r", encoding="utf-8") as smf:
            self.assertIn("NONINTERACTIVE=1", smf.read())
        self.assertIn("_xfwd_get_repo_token", sh)
        self.assertIn("_xfwd_save_repo_token", sh)
        self.assertIn("_xfwd_git_basic_header", sh)
        self.assertIn("https://api.github.com/repos/PouryaDe/XForwarder/tarball/main", sh)
        self.assertIn("uninstall_xforwarder()", sh)
        self.assertNotIn("github_pat_", sh)

    def test_private_repo_token_resolution_and_git_auth(self):
        import tempfile
        from unittest import mock
        from core import service_manager as sm

        # 1. File fallback when env vars are absent
        with tempfile.TemporaryDirectory() as td:
            tok_file = os.path.join(td, ".repo_token")
            with open(tok_file, "w", encoding="utf-8") as f:
                f.write("  test_pat_from_file  \n")
            with mock.patch.dict(os.environ, {}, clear=False):
                for k in ("XFWD_REPO_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
                    os.environ.pop(k, None)
                with mock.patch.object(sm, "_REPO_TOKEN_PATHS", (tok_file,)):
                    self.assertEqual(sm._get_repo_token(), "test_pat_from_file")

        # 2. _fetch_github_commit_single passes Bearer header & git extraheader on direct mode, not mirror
        captured = {"headers": None, "git_cmd": None}

        class _FakeResp:
            status = 200
            def read(self):
                return b'{"sha": "abcdef1234567", "commit": {"message": "ok", "author": {"date": "2026-12-15T00:00:00Z"}}}'
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def _fake_urlopen(req, timeout=4.0):
            captured["headers"] = dict(req.header_items())
            return _FakeResp()

        with mock.patch.dict(os.environ, {"XFWD_REPO_TOKEN": "tok_secret_123"}):
            with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                ok, data, err = sm._fetch_github_commit_single("direct", timeout=2.0)
                self.assertTrue(ok)
                self.assertIsNone(err)
                self.assertEqual(data["remote_commit"], "abcdef1")
                self.assertEqual(captured["headers"].get("Authorization"), "Bearer tok_secret_123")

            # Git ls-remote fallback should include extraheader and scrub token from errors
            def _fake_run(cmd, **kwargs):
                captured["git_cmd"] = cmd
                return mock.Mock(returncode=1, stdout="", stderr="fatal: auth failed for tok_secret_123")

            with mock.patch("urllib.request.urlopen", side_effect=OSError("api down")):
                with mock.patch("subprocess.run", side_effect=_fake_run):
                    ok2, _, err2 = sm._fetch_github_commit_single("direct", timeout=2.0)
                    self.assertFalse(ok2)
                    self.assertTrue(any("http.https://github.com/.extraheader=AUTHORIZATION: basic " in c for c in captured["git_cmd"]))
                    self.assertNotIn("tok_secret_123", err2 or "")

            # Mirror mode must not leak GitHub PAT to third-party mirror
            captured["headers"] = None
            with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                ok3, _, _ = sm._fetch_github_commit_single("mirror", mirror_url="https://mirror.example.com", timeout=2.0)
                self.assertTrue(ok3)
                self.assertNotIn("Authorization", captured["headers"])

    def test_write_only_repo_token_helpers_api_and_ui(self):
        import tempfile
        from unittest import mock
        from core import service_manager as sm

        secret_val = "github_pat_11TESTVALUE_0123456789abcdef"
        with tempfile.TemporaryDirectory() as td:
            tok_file = os.path.join(td, ".repo_token")
            with mock.patch.dict(os.environ, {}, clear=False):
                for k in ("XFWD_REPO_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
                    os.environ.pop(k, None)
                with mock.patch.object(sm, "_REPO_TOKEN_PATHS", (tok_file,)):
                    # Validation rejections
                    self.assertFalse(sm.save_repo_token("short")[0])
                    self.assertFalse(sm.save_repo_token("bad token with space")[0])
                    self.assertEqual(sm.get_repo_token_status(), {"configured": False, "source": "none"})

                    # Save, inspect status (must never include secret), and clear
                    ok_s, _ = sm.save_repo_token(f"  {secret_val}  ")
                    self.assertTrue(ok_s)
                    st = sm.get_repo_token_status()
                    self.assertEqual(st, {"configured": True, "source": "file"})
                    self.assertEqual(sm._get_repo_token(), secret_val)

                    # HTTP API verification
                    cfg_tok = load_config()
                    sec_tok = str(cfg_tok.get("web", {}).get("secret_path", "")).strip().strip("/")
                    sec_prefix = f"/{sec_tok}" if sec_tok else ""
                    server = HTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
                    port = server.server_port
                    threading.Thread(target=server.serve_forever, daemon=True).start()
                    sess_tok = "test_repo_token_api_sess"
                    with SESSION_LOCK:
                        ACTIVE_SESSIONS[sess_tok] = {
                            "username": "admin",
                            "created_at": 9999999999.0,
                            "last_active": 9999999999.0,
                            "expires_at": 9999999999.0,
                        }
                    try:
                        # Unauth GET -> 401
                        with self.assertRaises(urllib.error.HTTPError) as ctx_unauth:
                            urllib.request.urlopen(f"http://127.0.0.1:{port}{sec_prefix}/api/system/update/token", timeout=3.0)
                        self.assertEqual(ctx_unauth.exception.code, 401)

                        # Bad Origin CSRF on POST & DELETE -> 403
                        bad_post_csrf = urllib.request.Request(
                            f"http://127.0.0.1:{port}/api/system/update/token",
                            data=json.dumps({"token": secret_val}).encode("utf-8"),
                            headers={
                                "Content-Type": "application/json",
                                "Cookie": f"xfwd_session={sess_tok}",
                                "Origin": "https://evil.example",
                            },
                        )
                        with self.assertRaises(urllib.error.HTTPError) as ctx_pcsrf:
                            urllib.request.urlopen(bad_post_csrf, timeout=3.0)
                        self.assertEqual(ctx_pcsrf.exception.code, 403)

                        bad_del_csrf = urllib.request.Request(
                            f"http://127.0.0.1:{port}/api/system/update/token",
                            method="DELETE",
                            headers={
                                "Cookie": f"xfwd_session={sess_tok}",
                                "Origin": "https://evil.example",
                            },
                        )
                        with self.assertRaises(urllib.error.HTTPError) as ctx_dcsrf:
                            urllib.request.urlopen(bad_del_csrf, timeout=3.0)
                        self.assertEqual(ctx_dcsrf.exception.code, 403)

                        # Invalid payloads on POST -> 400
                        for bad_tok in ("short", "has space inside", "\ncontrol"):
                            bad_tok_req = urllib.request.Request(
                                f"http://127.0.0.1:{port}/api/system/update/token",
                                data=json.dumps({"token": bad_tok}).encode("utf-8"),
                                headers={
                                    "Content-Type": "application/json",
                                    "Cookie": f"xfwd_session={sess_tok}",
                                    "Origin": f"http://127.0.0.1:{port}",
                                },
                            )
                            with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                                urllib.request.urlopen(bad_tok_req, timeout=3.0)
                            self.assertEqual(ctx_bad.exception.code, 400)

                        # POST save
                        post_req = urllib.request.Request(
                            f"http://127.0.0.1:{port}/api/system/update/token",
                            data=json.dumps({"token": secret_val}).encode("utf-8"),
                            headers={
                                "Content-Type": "application/json",
                                "Cookie": f"xfwd_session={sess_tok}",
                                "Origin": f"http://127.0.0.1:{port}",
                            },
                        )
                        with urllib.request.urlopen(post_req, timeout=3.0) as r_post:
                            raw_post = r_post.read().decode("utf-8")
                            self.assertNotIn(secret_val, raw_post)
                            d_post = json.loads(raw_post)
                            self.assertTrue(d_post["ok"])
                            self.assertTrue(d_post["configured"])
                            self.assertEqual(d_post["source"], "file")

                        # GET token status, version, transports -> all report configured without leaking secret
                        for ep in ("/api/system/update/token", "/api/system/update/transports", "/api/system/version"):
                            g_req = urllib.request.Request(
                                f"http://127.0.0.1:{port}{ep}",
                                headers={"Cookie": f"xfwd_session={sess_tok}"},
                            )
                            with patch("core.web_server.get_remote_version_info", return_value={"remote_commit": None, "error": None}):
                                with urllib.request.urlopen(g_req, timeout=3.0) as r_get:
                                    raw_get = r_get.read().decode("utf-8")
                                    self.assertNotIn(secret_val, raw_get)
                                    self.assertNotIn("github_pat_", raw_get)
                                    d_get = json.loads(raw_get)
                                    if ep == "/api/system/update/token":
                                        self.assertTrue(d_get["configured"])
                                    else:
                                        self.assertTrue(d_get["repo_token_configured"])

                        # POST {"clear": true} clears token
                        clr_post_req = urllib.request.Request(
                            f"http://127.0.0.1:{port}/api/system/update/token",
                            data=json.dumps({"clear": True}).encode("utf-8"),
                            headers={
                                "Content-Type": "application/json",
                                "Cookie": f"xfwd_session={sess_tok}",
                                "Origin": f"http://127.0.0.1:{port}",
                            },
                        )
                        with urllib.request.urlopen(clr_post_req, timeout=3.0) as r_clr:
                            d_clr = json.loads(r_clr.read().decode("utf-8"))
                            self.assertTrue(d_clr["ok"])
                            self.assertFalse(d_clr["configured"])
                            self.assertEqual(d_clr["source"], "none")

                        # Re-save then DELETE clears token
                        with urllib.request.urlopen(post_req, timeout=3.0) as r_post2:
                            self.assertTrue(json.loads(r_post2.read().decode("utf-8"))["configured"])

                        del_req = urllib.request.Request(
                            f"http://127.0.0.1:{port}/api/system/update/token",
                            method="DELETE",
                            headers={
                                "Cookie": f"xfwd_session={sess_tok}",
                                "Origin": f"http://127.0.0.1:{port}",
                            },
                        )
                        with urllib.request.urlopen(del_req, timeout=3.0) as r_del:
                            d_del = json.loads(r_del.read().decode("utf-8"))
                            self.assertTrue(d_del["ok"])
                            self.assertFalse(d_del["configured"])
                            self.assertEqual(d_del["source"], "none")

                        # Env-var precedence check
                        with mock.patch.dict(os.environ, {"XFWD_REPO_TOKEN": "env_pat_precedence_123"}):
                            self.assertEqual(sm.get_repo_token_status(), {"configured": True, "source": "env"})
                            self.assertEqual(sm._get_repo_token(), "env_pat_precedence_123")
                    finally:
                        with SESSION_LOCK:
                            ACTIVE_SESSIONS.pop(sess_tok, None)
                        server.shutdown()
                        server.server_close()

        # Verify write-only password field and status badge exist in web/index.html
        with open(os.path.join(BASE_DIR, "web", "index.html"), "r", encoding="utf-8") as hf:
            html = hf.read()
        for needle in (
            'id="updateRepoTokenBox"',
            'id="badgeRepoTokenStatus"',
            'id="inpUpdateRepoToken"',
            'type="password"',
            'id="btnSaveRepoToken"',
            'id="btnClearRepoToken"',
        ):
            self.assertIn(needle, html)

    def test_refresh_query_param_and_auto_budget_and_socks5_unquote(self):
        # 1. Verify ?refresh=1 forwards force_refresh=True to discover_update_transports
        server = HTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
        port = server.server_port
        threading.Thread(target=server.serve_forever, daemon=True).start()
        token = "test_refresh_flag_tok"
        with SESSION_LOCK:
            ACTIVE_SESSIONS[token] = {
                "username": "admin",
                "created_at": 9999999999.0,
                "last_active": 9999999999.0,
                "expires_at": 9999999999.0,
            }
        try:
            with patch("core.web_server.discover_update_transports", return_value={
                "ok": True,
                "config": {"transport_mode": "auto", "tunnel_iface": "", "proxy_url": "", "mirror_url": ""},
                "tunnels": [],
                "local_proxies": [],
            }) as mock_disc:
                req_default = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/system/update/transports",
                    headers={"Cookie": f"xfwd_session={token}"},
                )
                with urllib.request.urlopen(req_default, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                self.assertEqual(mock_disc.call_args.kwargs.get("force_refresh"), False)

                req_refresh = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/system/update/transports?refresh=1",
                    headers={"Cookie": f"xfwd_session={token}"},
                )
                with urllib.request.urlopen(req_refresh, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                self.assertEqual(mock_disc.call_args.kwargs.get("force_refresh"), True)
        finally:
            with SESSION_LOCK:
                ACTIVE_SESSIONS.pop(token, None)
            server.shutdown()
            server.server_close()

        # 2. Verify auto mode caps attempts and disables git fallback per attempt
        invalidate_remote_version_cache()
        fake_cfg = {"system_update": {"transport_mode": "auto", "tunnel_iface": "", "proxy_url": "", "mirror_url": ""}}
        fake_disc = {
            "ok": True,
            "tunnels": [{"name": f"wg{i}", "usable": True} for i in range(8)],
            "local_proxies": [{"url": f"socks5h://127.0.0.1:{10800 + i}", "label": f"P{i}"} for i in range(4)],
        }
        recorded_calls = []

        def _fail_fetch(mode, tunnel_iface="", proxy_url="", mirror_url="", timeout=4.0, allow_git_fallback=True):
            recorded_calls.append((mode, tunnel_iface, proxy_url, timeout, allow_git_fallback))
            return False, {}, "Timed out"

        with patch("core.config_manager.load_config", return_value=fake_cfg), \
             patch("core.service_manager.discover_update_transports", return_value=fake_disc), \
             patch("core.service_manager._fetch_github_commit_single", side_effect=_fail_fetch):
            res = get_remote_version_info(force=True)

        self.assertIsNotNone(res["error"])
        self.assertLessEqual(len(recorded_calls), 5)
        self.assertTrue(all(call[4] is False for call in recorded_calls))

        # 3. Verify percent-encoded SOCKS5 credentials are unquoted
        from core.service_manager import _fetch_github_commit_single

        captured_conn_kwargs = {}

        class _MockResp:
            status = 200
            def read(self):
                return json.dumps({"sha": "deadbeef1234", "commit": {"message": "ok"}}).encode("utf-8")

        class _MockHttpsConn:
            def __init__(self, host, **kwargs):
                captured_conn_kwargs.update(kwargs)
            def request(self, method, path, headers=None):
                pass
            def getresponse(self):
                return _MockResp()
            def close(self):
                pass

        with patch("core.service_manager._HttpsViaSocks5Connection", _MockHttpsConn):
            ok, data, err = _fetch_github_commit_single(
                "proxy",
                proxy_url="socks5h://user%40x:p%40ss%3A1@127.0.0.1:10808",
                timeout=2.0,
            )
        self.assertTrue(ok, err)
        self.assertEqual(data["remote_commit"], "deadbee")
        self.assertEqual(captured_conn_kwargs.get("proxy_user"), "user@x")
        self.assertEqual(captured_conn_kwargs.get("proxy_pass"), "p@ss:1")

        # 4. Verify updated UI feedback & scan icon elements exist in web/index.html
        with open(os.path.join(BASE_DIR, "web", "index.html"), "r", encoding="utf-8") as hf:
            html = hf.read()
        for needle in (
            'id="btnScanUpdateTunnels"',
            'id="iconScanUpdateTunnels"',
            'id="btnSaveUpdateTransport"',
            'id="updateTransportStatusBar"',
            'id="valDetectedTransportCounts"',
            'id="valUpdateTransportFeedback"',
        ):
            self.assertIn(needle, html)

    def test_3xui_base64_proxy_normalization_and_auth_handshake(self):
        import base64 as _b64

        b64_creds = _b64.b64encode(b"demo_user:demo_pass@1").decode("ascii")
        ok_s, err_s, clean_s = validate_update_transport_config({
            "transport_mode": "proxy",
            "proxy_url": f"socks://{b64_creds}@198.51.100.10:27979#IRAN%20Socks",
        })
        self.assertTrue(ok_s, err_s)
        self.assertEqual(clean_s["proxy_url"], "socks5h://demo_user:demo_pass%401@198.51.100.10:27979")

        ok_s5, err_s5, clean_s5 = validate_update_transport_config({
            "transport_mode": "proxy",
            "proxy_url": f"socks5://{b64_creds}@198.51.100.10:27979#IRAN%20Socks",
        })
        self.assertTrue(ok_s5, err_s5)
        self.assertEqual(clean_s5["proxy_url"], "socks5://demo_user:demo_pass%401@198.51.100.10:27979")

        # Stored legacy Base64+fragment proxy_url self-heals via normalize_update_transport_config
        healed = normalize_update_transport_config({
            "transport_mode": "proxy",
            "proxy_url": f"socks://{b64_creds}@198.51.100.10:27979#NodeTag",
        })
        self.assertEqual(healed["proxy_url"], "socks5h://demo_user:demo_pass%401@198.51.100.10:27979")

        # Verify _open_socks5_socket proposes strictly 0x02 (auth-only) and completes RFC 1929 handshake
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(2)
        proxy_port = srv.getsockname()[1]
        observed = {}

        def _serve_auth_socks():
            conn, _ = srv.accept()
            with conn:
                greet = conn.recv(16)
                observed["greet"] = greet
                if greet != b"\x05\x01\x02":
                    conn.sendall(b"\x05\xff")
                    return
                for b_idx in range(2):
                    conn.sendall(b"\x05\x02"[b_idx:b_idx + 1])
                auth_pkt = conn.recv(256)
                observed["auth"] = auth_pkt
                conn.sendall(b"\x01")
                conn.sendall(b"\x00")
                req = conn.recv(256)
                observed["req"] = req
                rep_bytes = b"\x05\x00\x00\x01\x7f\x00\x00\x01\x01\xbb"
                for b_idx in range(len(rep_bytes)):
                    conn.sendall(rep_bytes[b_idx:b_idx + 1])

        th = threading.Thread(target=_serve_auth_socks, daemon=True)
        th.start()
        try:
            s = _open_socks5_socket(
                "127.0.0.1",
                proxy_port,
                "api.github.com",
                443,
                timeout=2.0,
                username="demo_user",
                password="demo_pass@1",
            )
            s.close()
        finally:
            srv.close()
            th.join(timeout=2.0)

        self.assertEqual(observed.get("greet"), b"\x05\x01\x02")
        self.assertIn(b"demo_user", observed.get("auth", b""))
        self.assertIn(b"demo_pass@1", observed.get("auth", b""))

        # Reject Base64 credentials containing control characters
        bad_ctrl_b64 = _b64.b64encode(b"demo_user:bad\r\npass").decode("ascii")
        ok_ctrl, _, _ = validate_update_transport_config({
            "transport_mode": "proxy",
            "proxy_url": f"socks://{bad_ctrl_b64}@198.51.100.10:27979",
        })
        self.assertFalse(ok_ctrl)

        # Reject normalized proxy_url exceeding 256 chars instead of truncating
        long_b64 = _b64.b64encode(("u" * 90 + ":" + "@" * 80).encode("utf-8")).decode("ascii")
        ok_long, err_long, _ = validate_update_transport_config({
            "transport_mode": "proxy",
            "proxy_url": f"socks://{long_b64}@198.51.100.10:27979",
        })
        self.assertFalse(ok_long)
        self.assertIn("256", err_long)

        # Verify get_remote_version_info masks proxy passwords in label, target, and error text
        invalidate_remote_version_cache()
        fake_cfg = {
            "schema_version": 3,
            "web": {"port": 8090},
            "system_update": {
                "transport_mode": "proxy",
                "tunnel_iface": "",
                "proxy_url": "socks5h://demo_user:SuperSecretPass99@198.51.100.10:27979",
                "mirror_url": "",
            },
            "rules": [],
        }
        with patch("core.config_manager.load_config", return_value=fake_cfg), \
             patch("core.service_manager._fetch_github_commit_single", return_value=(
                 True,
                 {"remote_commit": "1234abc", "remote_commit_msg": "ok", "remote_date": "2026-12-16", "repo_url": "https://github.com/PouryaDe/XForwarder"},
                 None,
             )):
            res_masked = get_remote_version_info(force=True)
        self.assertNotIn("SuperSecretPass99", json.dumps(res_masked))
        self.assertIn("demo_user:***@198.51.100.10:27979", res_masked["used_transport"]["target"])
        self.assertIn("demo_user:***@198.51.100.10:27979", res_masked["used_transport"]["label"])


if __name__ == "__main__":
    unittest.main()
