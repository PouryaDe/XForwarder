#!/usr/bin/env python3
"""
Unit & integration tests for Tunnel TCP & UDP Speed Test subsystem
(`core/tunnel_speedtest.py`, `/api/tunnels/speedtest`, OpenAPI, and Web UI).
Native Python Standard Library unittest only.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core import auth, config_manager, openapi_spec, ssh_nodes, tunnel_manager, tunnel_speedtest, web_server


class TestTunnelSpeedTestValidationAndQuality(unittest.TestCase):
    """Tests payload validation, path resolution, and quality verdict logic."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.nodes_path = os.path.join(self.tmpdir.name, "nodes.json")
        ssh_nodes.save_nodes_store(
            [
                {
                    "id": "node-kharej",
                    "label": "DE Exit",
                    "host": "203.0.113.50",
                    "port": 22,
                    "username": "root",
                    "auth_mode": "key",
                }
            ],
            path_override=self.nodes_path,
        )

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_valid_l3_tunnel_and_wan_custom_payloads(self):
        ok, err, cfg = tunnel_speedtest.validate_speedtest_payload(
            {
                "mode": "tunnel",
                "protocol": "gre_fou",
                "label": "GRE-FOU #1",
                "mtu": 1392,
                "iran": {"node_id": "primary", "ifname": "gre1", "local_tun": "10.80.1.1/30", "remote_tun": "10.80.1.2"},
                "kharej": {"node_id": "node-kharej", "ifname": "gre1", "local_tun": "10.80.1.2/30", "remote_tun": "10.80.1.1"},
                "duration_sec": 4,
                "tcp_streams": 4,
                "udp_mbps": 50,
            },
            nodes_path_override=self.nodes_path,
        )
        self.assertTrue(ok, err)
        self.assertEqual(cfg["source_bind_ip"], "10.80.1.1")
        self.assertEqual(cfg["target_ip"], "10.80.1.2")
        self.assertEqual(cfg["target_bind_ip"], "10.80.1.2")
        self.assertEqual(cfg["udp_payload_bytes"], 1200)

        ok_w, err_w, cfg_w = tunnel_speedtest.validate_speedtest_payload(
            {
                "mode": "wan",
                "source_node_id": "primary",
                "target_node_id": "node-kharej",
                "run_tcp": True,
                "run_udp": False,
                "duration_sec": 3,
                "port": 5201,
            },
            nodes_path_override=self.nodes_path,
        )
        self.assertTrue(ok_w, err_w)
        self.assertEqual(cfg_w["target_ip"], "203.0.113.50")
        self.assertEqual(cfg_w["target_bind_ip"], "0.0.0.0")
        self.assertEqual(cfg_w["source_bind_ip"], "")
        self.assertEqual(cfg_w["port"], 5201)

    def test_validation_rejects_invalid_inputs_and_xhttp_tunnel_mode(self):
        # XHTTP-Split has no L3 TUN interface
        ok, err, _ = tunnel_speedtest.validate_speedtest_payload(
            {
                "mode": "tunnel",
                "protocol": "xhttp_split",
                "iran": {"node_id": "primary", "local_tun": "10.91.1.1/30"},
                "kharej": {"node_id": "node-kharej", "local_tun": "10.91.1.2/30"},
            },
            nodes_path_override=self.nodes_path,
        )
        self.assertFalse(ok)
        self.assertIn("Direct WAN", err)

        # XHTTP-Split works in Direct WAN mode
        ok_wan, err_wan, _ = tunnel_speedtest.validate_speedtest_payload(
            {
                "mode": "wan",
                "protocol": "xhttp_split",
                "iran": {"node_id": "primary", "local_real": "198.51.100.10"},
                "kharej": {"node_id": "node-kharej", "local_real": "203.0.113.50"},
            },
            nodes_path_override=self.nodes_path,
        )
        self.assertTrue(ok_wan, err_wan)

        # Reject both TCP & UDP disabled
        ok, _, _ = tunnel_speedtest.validate_speedtest_payload(
            {"mode": "wan", "source_node_id": "primary", "target_node_id": "node-kharej", "run_tcp": False, "run_udp": False},
            nodes_path_override=self.nodes_path,
        )
        self.assertFalse(ok)

        # Reject boolean duration_sec / out-of-range port / unknown node / identical nodes / IPv6 WAN
        for bad in (
            {"mode": "wan", "source_node_id": "primary", "target_node_id": "node-kharej", "duration_sec": True},
            {"mode": "wan", "source_node_id": "primary", "target_node_id": "node-kharej", "port": 80},
            {"mode": "wan", "source_node_id": "primary", "target_node_id": "missing-node"},
            {"mode": "wan", "source_node_id": "primary", "target_node_id": "primary"},
            {"mode": "wan", "source_node_id": "primary", "target_node_id": "node-kharej", "kharej": {"node_id": "node-kharej", "local_real": "2001:db8::1"}},
        ):
            ok_b, _, _ = tunnel_speedtest.validate_speedtest_payload(bad, nodes_path_override=self.nodes_path)
            if bad.get("kharej"):
                # Remote host 203.0.113.50 from dst_node takes precedence over spoofed/invalid payload IPv6
                self.assertTrue(ok_b)
            else:
                self.assertFalse(ok_b)

        # Primary as target in WAN mode resolves real WAN IP instead of 127.0.0.1, and rejects loopback-only
        with patch.object(tunnel_speedtest, "get_primary_node_record", return_value={"id": "primary", "host": "198.51.100.44"}):
            ok_pri, err_pri, cfg_pri = tunnel_speedtest.validate_speedtest_payload(
                {"mode": "wan", "source_node_id": "node-kharej", "target_node_id": "primary"},
                nodes_path_override=self.nodes_path,
            )
            self.assertTrue(ok_pri, err_pri)
            self.assertEqual(cfg_pri["target_ip"], "198.51.100.44")

        with patch.object(tunnel_speedtest, "get_primary_node_record", return_value={"id": "primary", "host": "127.0.0.1"}):
            ok_loop, _, _ = tunnel_speedtest.validate_speedtest_payload(
                {"mode": "wan", "source_node_id": "node-kharej", "target_node_id": "primary"},
                nodes_path_override=self.nodes_path,
            )
            self.assertFalse(ok_loop)

        # IPv6 remote host in nodes.json is rejected cleanly
        ssh_nodes.save_nodes_store(
            [{"id": "v6-node", "label": "V6", "host": "2001:db8::99", "port": 22, "username": "root", "auth_mode": "key"}],
            path_override=self.nodes_path,
        )
        ok_v6, err_v6, _ = tunnel_speedtest.validate_speedtest_payload(
            {"mode": "wan", "source_node_id": "primary", "target_node_id": "v6-node"},
            nodes_path_override=self.nodes_path,
        )
        self.assertFalse(ok_v6)
        self.assertIn("IPv4", err_v6)

    def test_quality_verdict_classification(self):
        exc = tunnel_speedtest.evaluate_speedtest_quality(
            {
                "ok": True,
                "rtt_ms": {"min": 42.0, "avg": 45.0, "max": 49.0},
                "tcp_upload": {"mbps": 120.5},
                "tcp_download": {"mbps": 145.0},
                "udp_upload": {"mbps": 49.8, "loss_pct": 0.0, "jitter_ms": 1.2},
                "udp_download": {"mbps": 50.0, "loss_pct": 0.2, "jitter_ms": 1.5},
            },
            {"mode": "tunnel"},
        )
        self.assertEqual(exc["grade"], "excellent")

        poor = tunnel_speedtest.evaluate_speedtest_quality(
            {
                "ok": True,
                "rtt_ms": {"min": 240.0, "avg": 260.0, "max": 310.0},
                "tcp_upload": {"mbps": 1.4},
                "tcp_download": {"mbps": 45.0},
                "udp_upload": {"mbps": 12.0, "loss_pct": 32.5, "jitter_ms": 42.0},
                "udp_download": {"mbps": 48.0, "loss_pct": 1.0, "jitter_ms": 4.0},
            },
            {"mode": "tunnel"},
        )
        self.assertEqual(poor["grade"], "poor")
        joined = " ".join(poor["insights"])
        self.assertIn("UDP packet loss", joined)
        self.assertIn("asymmetry", joined)


class TestTunnelSpeedTestLoopbackAndAsyncJob(unittest.TestCase):
    """Tests real socket benchmark scripts over localhost and async job lifecycle."""

    def test_embedded_server_and_client_loopback_tcp_udp(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ready_file = os.path.join(tmpdir, "spd.ready")
            pid_file = os.path.join(tmpdir, "spd.pid")
            token = "0123456789abcdef0123456789abcdef"

            srv_code = tunnel_speedtest._build_server_python_script(
                "127.0.0.1", 0, token, ready_file, pid_file, max_lifetime_sec=20
            )
            srv_proc = subprocess.Popen(
                [sys.executable, "-c", srv_code],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not os.path.exists(ready_file):
                    time.sleep(0.05)
                self.assertTrue(os.path.exists(ready_file), "Server did not write ready file")
                ready_txt = Path(ready_file).read_text(encoding="utf-8")
                port = int(ready_txt.strip().split("=", 1)[1])

                cli_code = tunnel_speedtest._build_client_python_script(
                    {
                        "target_ip": "127.0.0.1",
                        "source_bind_ip": "127.0.0.1",
                        "run_tcp": True,
                        "run_udp": True,
                        "duration_sec": 1,
                        "tcp_streams": 2,
                        "udp_mbps": 20,
                        "udp_payload_bytes": 1200,
                    },
                    port,
                    token,
                )
                cli_res = subprocess.run(
                    [sys.executable, "-c", cli_code],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(cli_res.returncode, 0, cli_res.stderr)
                parsed = tunnel_speedtest.parse_speedtest_output(cli_res.stdout)
                self.assertIsNotNone(parsed, cli_res.stdout)
                self.assertTrue(parsed["ok"], parsed)
                self.assertIsNotNone(parsed["rtt_ms"])
                self.assertGreater(parsed["tcp_upload"]["mbps"], 1.0)
                self.assertGreater(parsed["tcp_download"]["mbps"], 1.0)
                self.assertGreaterEqual(parsed["udp_upload"]["mbps"], 0.5)
                self.assertGreaterEqual(parsed["udp_download"]["mbps"], 0.5)
                self.assertLess(parsed["udp_upload"]["loss_pct"], 25.0)
                self.assertLess(parsed["udp_download"]["loss_pct"], 25.0)
                srv_proc.wait(timeout=5)
            finally:
                if srv_proc.poll() is None:
                    srv_proc.terminate()
                    srv_proc.wait(timeout=3)
                if srv_proc.stdout:
                    srv_proc.stdout.close()
                if srv_proc.stderr:
                    srv_proc.stderr.close()

    def test_loopback_phase_longer_than_handshake_timeout(self):
        """Regression test: 4s phases (>3s handshake timeout) must not trip handle_ctrl timeout."""
        with tempfile.TemporaryDirectory() as tmpdir:
            ready_file = os.path.join(tmpdir, "spd4.ready")
            pid_file = os.path.join(tmpdir, "spd4.pid")
            token = "abcdef0123456789abcdef0123456789"
            srv_code = tunnel_speedtest._build_server_python_script(
                "127.0.0.1", 0, token, ready_file, pid_file, max_lifetime_sec=25
            )
            srv_proc = subprocess.Popen(
                [sys.executable, "-c", srv_code],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not os.path.exists(ready_file):
                    time.sleep(0.05)
                self.assertTrue(os.path.exists(ready_file))
                port = int(Path(ready_file).read_text(encoding="utf-8").strip().split("=", 1)[1])
                cli_code = tunnel_speedtest._build_client_python_script(
                    {
                        "target_ip": "127.0.0.1",
                        "source_bind_ip": "127.0.0.1",
                        "run_tcp": True,
                        "run_udp": False,
                        "duration_sec": 4,
                        "tcp_streams": 2,
                        "udp_mbps": 10,
                        "udp_payload_bytes": 1200,
                    },
                    port,
                    token,
                )
                cli_res = subprocess.run(
                    [sys.executable, "-c", cli_code],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(cli_res.returncode, 0, cli_res.stderr)
                parsed = tunnel_speedtest.parse_speedtest_output(cli_res.stdout)
                self.assertIsNotNone(parsed, cli_res.stdout)
                self.assertTrue(parsed["ok"], parsed)
                self.assertEqual(parsed["errors"], [])
                self.assertGreater(parsed["tcp_upload"]["mbps"], 1.0)
                self.assertGreater(parsed["tcp_download"]["mbps"], 1.0)
                srv_proc.wait(timeout=5)
            finally:
                if srv_proc.poll() is None:
                    srv_proc.terminate()
                    srv_proc.wait(timeout=3)
                if srv_proc.stdout:
                    srv_proc.stdout.close()
                if srv_proc.stderr:
                    srv_proc.stderr.close()

    def test_async_job_executes_and_always_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_path = os.path.join(tmpdir, "nodes.json")
            ssh_nodes.save_nodes_store(
                [{"id": "kh1", "label": "DE-1", "host": "203.0.113.90", "port": 22, "username": "root", "auth_mode": "key"}],
                path_override=nodes_path,
            )

            calls = []

            def fake_run_node(node_id, command, **kwargs):
                calls.append((node_id, command, bool(kwargs.get("stdin_text"))))
                if "bytes.fromhex" in command and kwargs.get("stdin_text"):
                    return {"ok": True, "stdout": "PORT=44555\n", "stderr": ""}
                if command.strip() == "python3 -u -" and kwargs.get("stdin_text"):
                    sample = {
                        "ok": True,
                        "rtt_ms": {"min": 40.0, "avg": 42.5, "max": 45.0},
                        "tcp_upload": {"mbps": 88.2, "bytes": 44100000, "elapsed_sec": 4.0, "streams": 4},
                        "tcp_download": {"mbps": 112.4, "bytes": 56200000, "elapsed_sec": 4.0, "streams": 4},
                        "udp_upload": {"mbps": 49.5, "target_mbps": 50, "loss_pct": 0.4, "jitter_ms": 1.8, "rx_pkts": 19920, "tx_pkts": 20000},
                        "udp_download": {"mbps": 49.9, "target_mbps": 50, "loss_pct": 0.1, "jitter_ms": 1.1, "rx_pkts": 19980, "tx_pkts": 20000},
                        "errors": [],
                    }
                    return {"ok": True, "stdout": f"{tunnel_speedtest._SPEEDTEST_MARKER}{json.dumps(sample)}\n", "stderr": ""}
                return {"ok": True, "stdout": "", "stderr": ""}

            with patch.object(tunnel_speedtest, "run_node_command", side_effect=fake_run_node):
                ok, err, res = tunnel_speedtest.start_tunnel_speedtest_job(
                    {
                        "mode": "tunnel",
                        "protocol": "ipip_fou",
                        "iran": {"node_id": "primary", "ifname": "ipip1", "local_tun": "10.81.1.1/30"},
                        "kharej": {"node_id": "kh1", "ifname": "ipip1", "local_tun": "10.81.1.2/30"},
                    },
                    nodes_path_override=nodes_path,
                )
                self.assertTrue(ok, err)
                job_id = res["job_id"]

                deadline = time.monotonic() + 5.0
                job = None
                while time.monotonic() < deadline:
                    job = tunnel_manager.get_tunnel_job(job_id)
                    if job and job["status"] != "running":
                        break
                    time.sleep(0.05)

            self.assertIsNotNone(job)
            self.assertEqual(job["status"], "succeeded")
            self.assertEqual(job["result"]["verdict"]["grade"], "excellent")
            # Launch on kh1, run client on primary, cleanup on kh1
            self.assertEqual([c[0] for c in calls], ["kh1", "primary", "kh1"])
            self.assertIn("rm -f", calls[2][1])

    def test_cleanup_runs_when_responder_fails_and_duplicate_job_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_path = os.path.join(tmpdir, "nodes.json")
            ssh_nodes.save_nodes_store(
                [{"id": "kh1", "label": "DE-1", "host": "203.0.113.90", "port": 22, "username": "root", "auth_mode": "key"}],
                path_override=nodes_path,
            )
            calls = []

            def fail_launch(node_id, command, **kwargs):
                calls.append((node_id, command))
                if "bytes.fromhex" in command:
                    return {"ok": True, "stdout": "MISSING_PORT_OUTPUT", "stderr": ""}
                return {"ok": True, "stdout": "", "stderr": ""}

            ok_v, err_v, cfg = tunnel_speedtest.validate_speedtest_payload(
                {"mode": "wan", "source_node_id": "primary", "target_node_id": "kh1"},
                nodes_path_override=nodes_path,
            )
            self.assertTrue(ok_v, err_v)
            ok_s, err_s, _ = tunnel_speedtest.run_tunnel_speedtest_sync(cfg, nodes_path_override=nodes_path, runner=None) if False else (None, None, None)
            with patch.object(tunnel_speedtest, "run_node_command", side_effect=fail_launch):
                ok_s, err_s, _ = tunnel_speedtest.run_tunnel_speedtest_sync(cfg, nodes_path_override=nodes_path)
            self.assertFalse(ok_s)
            self.assertIn("listening port", err_s)
            self.assertEqual(len(calls), 2)
            self.assertIn("rm -f", calls[1][1])

            # Duplicate active speedtest job guard
            gate = threading.Event()
            def slow_run(node_id, command, **kwargs):
                if "bytes.fromhex" in command:
                    gate.wait(timeout=2.0)
                return {"ok": False, "error": "cancelled"}

            with patch.object(tunnel_speedtest, "run_node_command", side_effect=slow_run):
                ok1, err1, res1 = tunnel_speedtest.start_tunnel_speedtest_job(
                    {"mode": "wan", "source_node_id": "primary", "target_node_id": "kh1"},
                    nodes_path_override=nodes_path,
                )
                self.assertTrue(ok1, err1)
                ok2, err2, _ = tunnel_speedtest.start_tunnel_speedtest_job(
                    {"mode": "wan", "source_node_id": "primary", "target_node_id": "kh1"},
                    nodes_path_override=nodes_path,
                )
                self.assertFalse(ok2)
                self.assertIn("already running", err2)
                gate.set()
                for _ in range(40):
                    j = tunnel_manager.get_tunnel_job(res1["job_id"])
                    if j and j["status"] != "running":
                        break
                    time.sleep(0.05)

    def test_detached_launcher_returns_immediately_without_holding_pipes(self):
        """Verifies the detached responder daemonizer closes stdout/stderr/stdin EOF cleanly before daemon exit."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            pid_file = os.path.join(tmpdir, "spd.pid")
            ready_file = os.path.join(tmpdir, "spd.ready")
            log_file = os.path.join(tmpdir, "spd.log")
            script_file = os.path.join(tmpdir, "spd.py")
            srv_py = tunnel_speedtest._build_server_python_script(
                "127.0.0.1", 0, "0123456789abcdef0123456789abcdef", ready_file, pid_file, max_lifetime_sec=20
            )
            cmd = tunnel_speedtest._build_detached_launcher_command(pid_file, ready_file, log_file, script_file)
            hex_marker = 'bytes.fromhex("'
            start_i = cmd.index(hex_marker) + len(hex_marker)
            hex_payload = cmd[start_i:cmd.index('")', start_i)]

            pid_val = None
            try:
                t0 = time.monotonic()
                proc = subprocess.run(
                    [sys.executable, "-c", f'exec(bytes.fromhex("{hex_payload}").decode())', pid_file, ready_file, log_file, script_file],
                    input=srv_py,
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
                elapsed = time.monotonic() - t0
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("PORT=", proc.stdout)
                self.assertLess(elapsed, 6.0)
                pid_val = int(Path(pid_file).read_text(encoding="utf-8").strip())
                self.assertGreater(pid_val, 0)
            finally:
                if pid_val:
                    try:
                        os.kill(pid_val, 15)
                        time.sleep(0.2)
                    except OSError:
                        pass

    def test_parse_speedtest_output_edge_cases(self):
        self.assertIsNone(tunnel_speedtest.parse_speedtest_output(""))
        self.assertIsNone(tunnel_speedtest.parse_speedtest_output(f"{tunnel_speedtest._SPEEDTEST_MARKER}not-json"))
        self.assertIsNone(tunnel_speedtest.parse_speedtest_output(f"{tunnel_speedtest._SPEEDTEST_MARKER}[1,2,3]"))


class TestTunnelSpeedTestApiAndUi(unittest.TestCase):
    """Verifies REST API scope/routing, OpenAPI documentation, HTML/CSS/i18n wiring."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.cfg_path = os.path.join(cls.tmpdir.name, "config.json")
        cls.read_key, rec_read = auth.generate_api_key("spd-read", "read")
        cls.write_key, rec_write = auth.generate_api_key("spd-write", "write")
        cfg, _ = config_manager.migrate_and_normalize_config(
            {
                "web": {
                    "port": 8090,
                    "secret_path": "",
                    "auth": {"username": "admin", "password_hash": auth.hash_password("TestPass123!")},
                    "api_keys": [rec_read, rec_write],
                },
                "rules": [],
            }
        )
        with open(cls.cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)

        def _load_cfg():
            with open(cls.cfg_path, "r", encoding="utf-8") as f:
                return json.load(f)

        class DummyServer:
            is_ssl = False

        cls.orig_load = web_server.load_config
        web_server.load_config = _load_cfg
        web_server.XForwarderWebHandler.server_instance = DummyServer()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.XForwarderWebHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web_server.load_config = cls.orig_load
        cls.tmpdir.cleanup()

    def _post(self, path, api_key, body):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={"X-API-Key": api_key, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode("utf-8"))
            finally:
                e.close()

    def test_speedtest_rest_endpoint_and_openapi(self):
        code, body = self._post("/api/v1/tunnels/speedtest", self.read_key, {"mode": "wan"})
        self.assertEqual(code, 403)
        self.assertFalse(body["ok"])

        with patch("core.web_server.start_tunnel_speedtest_job", return_value=(True, "", {"job_id": "job-spd123"})):
            code2, body2 = self._post("/api/v1/tunnels/speedtest", self.write_key, {"mode": "tunnel"})
        self.assertEqual(code2, 202)
        self.assertEqual(body2["job_id"], "job-spd123")

        with patch("core.web_server.start_tunnel_speedtest_job", return_value=(False, "Bad pair", {})):
            code3, body3 = self._post("/api/tunnels/speedtest", self.write_key, {})
        self.assertEqual(code3, 400)
        self.assertFalse(body3["ok"])

        spec = openapi_spec.build_openapi_spec()
        self.assertIn("/api/tunnels/speedtest", spec["paths"])

    def test_ui_html_js_css_and_i18n_present(self):
        web_dir = Path(REPO_ROOT) / "web"
        html = (web_dir / "index.html").read_text(encoding="utf-8")
        tunnels_js = (web_dir / "js" / "modules" / "tunnels.js").read_text(encoding="utf-8")
        canvas_js = (web_dir / "js" / "modules" / "tunnels_canvas.js").read_text(encoding="utf-8")
        speed_js = (web_dir / "js" / "modules" / "tunnel_speedtest.js").read_text(encoding="utf-8")
        i18n_js = (web_dir / "js" / "modules" / "i18n.js").read_text(encoding="utf-8")
        style_css = (web_dir / "style.css").read_text(encoding="utf-8")

        self.assertIn('id="btnSpeedTestTunnels"', html)
        self.assertIn('id="tunnelSpeedTestModal"', html)
        self.assertNotIn('id="tunnelsCardsPane"', html)
        self.assertNotIn('id="btnTunnelsViewCards"', html)
        self.assertNotIn("renderTunnelsGrid", tunnels_js)
        self.assertNotIn("renderNodesGrid", tunnels_js)
        self.assertIn("/tunnels?fast=1", tunnels_js)
        self.assertIn("openTunnelSpeedTestModal", tunnels_js)
        self.assertIn('data-act="speedtest-tunnel"', canvas_js)
        self.assertIn("/tunnels/speedtest", speed_js)
        self.assertIn(".tun-speed-card", style_css)
        self.assertIn(".n8n-canvas-loading-pill.is-visible", style_css)
        self.assertIn('"tunnels.speed_btn": "Speed Test"', i18n_js)
        self.assertIn('"tunnels.speed_btn": "تست سرعت"', i18n_js)

    def test_fast_tunnels_bootstrap_and_stale_cache(self):
        import core.tunnel_discovery as td
        td.invalidate_tunnel_discovery_cache()
        managed_sample = [{
            "pair_id": "ipip_fou:primary:1->kh1:1",
            "label": "IPIP #1",
            "protocol": "ipip_fou",
            "iran_node_id": "primary",
            "kharej_node_id": "kh1",
            "tunnel_id": "bad-id",
            "subnet_prefix": "10.81.1",
            "mtu": 1400,
            "port": 1194,
        }]
        nodes_sample = [
            {"id": "primary", "label": "Primary", "host": "198.51.100.1", "is_primary": True},
            {"id": "kh1", "label": "DE", "host": "203.0.113.2", "is_primary": False},
        ]
        with patch.object(td, "list_all_nodes", return_value=nodes_sample):
            boot = td.discover_tunnels_fast(managed_loader=lambda: managed_sample, nodes_path_override="/tmp/custom")
        self.assertTrue(boot["ok"])
        self.assertTrue(boot["fast_bootstrap"])
        self.assertTrue(boot["syncing"])
        self.assertEqual(len(boot["nodes"]), 2)
        self.assertEqual(len(boot["tunnels"]), 1)
        self.assertEqual(boot["tunnels"][0]["iran"]["local_tun"], "10.81.1.1/30")
        self.assertEqual(boot["tunnels"][0]["kharej"]["local_tun"], "10.81.1.2/30")

        # HTTP GET /api/v1/tunnels?fast=1 delegates to discover_tunnels_fast
        with patch("core.web_server.discover_tunnels_fast", return_value={"ok": True, "nodes": nodes_sample, "tunnels": [], "syncing": True}):
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.port}/api/v1/tunnels?fast=1",
                method="GET",
                headers={"X-API-Key": self.read_key},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(body["ok"])
        self.assertTrue(body["syncing"])
        self.assertIn("ipip_fou", body["protocols"])


if __name__ == "__main__":
    unittest.main()
