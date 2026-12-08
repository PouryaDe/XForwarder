#!/usr/bin/env python3
"""
Unit & integration tests for Official Ookla Server Speedtest subsystem
(`core/ookla_speedtest.py`, `/api/tunnels/ookla`, OpenAPI, and Web UI).
Native Python Standard Library unittest only.
"""

import json
import os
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

from core import auth, config_manager, ookla_speedtest, openapi_spec, ssh_nodes, tunnel_manager, web_server


class TestOoklaParsingAndValidation(unittest.TestCase):
    """Tests Ookla JSON parsing, URL XSS sanitization, and payload validation."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.nodes_path = os.path.join(self.tmpdir.name, "nodes.json")
        ssh_nodes.save_nodes_store(
            [{"id": "kh1", "label": "DE Exit", "host": "203.0.113.50", "port": 22, "username": "root", "auth_mode": "key"}],
            path_override=self.nodes_path,
        )

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_parse_ookla_json_and_url_sanitization(self):
        sample = json.dumps({
            "type": "result",
            "timestamp": "2026-12-08T06:00:00Z",
            "ping": {"jitter": 1.45, "latency": 12.84, "low": 11.2, "high": 15.1},
            "download": {"bandwidth": 125_000_000, "bytes": 1_500_000_000},
            "upload": {"bandwidth": 62_500_000, "bytes": 750_000_000},
            "packetLoss": 0.25,
            "isp": "Hetzner Online GmbH",
            "interface": {"externalIp": "203.0.113.50"},
            "server": {"id": 44012, "name": "Vodafone DE", "location": "Frankfurt", "country": "Germany", "host": "st.example:8080"},
            "result": {"url": "https://www.speedtest.net/result/c/abc-123-xyz"},
        })
        ok, err, parsed = ookla_speedtest.parse_ookla_json_output("License accepted\n" + sample)
        self.assertTrue(ok, err)
        self.assertEqual(parsed["download_mbps"], 1000.0)
        self.assertEqual(parsed["upload_mbps"], 500.0)
        self.assertEqual(parsed["ping_ms"], 12.84)
        self.assertEqual(parsed["jitter_ms"], 1.45)
        self.assertEqual(parsed["packet_loss_pct"], 0.25)
        self.assertEqual(parsed["isp"], "Hetzner Online GmbH")
        self.assertEqual(parsed["server"]["location"], "Frankfurt")
        self.assertEqual(parsed["result_url"], "https://www.speedtest.net/result/c/abc-123-xyz")

        # Reject unsafe or non-speedtest.net result links
        evil = json.loads(sample)
        evil["result"]["url"] = "javascript:alert(1)"
        ok2, _, p2 = ookla_speedtest.parse_ookla_json_output(json.dumps(evil))
        self.assertTrue(ok2)
        self.assertEqual(p2["result_url"], "")

        evil["result"]["url"] = "https://evil.example/result/1"
        ok3, _, p3 = ookla_speedtest.parse_ookla_json_output(json.dumps(evil))
        self.assertTrue(ok3)
        self.assertEqual(p3["result_url"], "")

        ok_bad, err_bad, _ = ookla_speedtest.parse_ookla_json_output('{"level":"error","message":"No servers found"}')
        self.assertFalse(ok_bad)
        self.assertIn("No servers found", err_bad)

    def test_validate_ookla_payload_variants(self):
        ok1, err1, cfg1 = ookla_speedtest.validate_ookla_payload(
            {"iran": {"node_id": "primary"}, "kharej": {"node_id": "kh1"}, "server_id": 12345},
            nodes_path_override=self.nodes_path,
        )
        self.assertTrue(ok1, err1)
        self.assertEqual([t["node_id"] for t in cfg1["targets"]], ["primary", "kh1"])
        self.assertEqual(cfg1["server_id"], 12345)

        ok2, err2, cfg2 = ookla_speedtest.validate_ookla_payload(
            {"node_ids": ["kh1"]},
            nodes_path_override=self.nodes_path,
        )
        self.assertTrue(ok2, err2)
        self.assertEqual(len(cfg2["targets"]), 1)

        for bad in (
            {},
            {"node_ids": ["missing"]},
            {"node_ids": ["../bad"]},
            {"node_ids": ["primary"], "server_id": True},
            {"node_ids": ["primary"], "server_id": -5},
        ):
            ok_b, _, _ = ookla_speedtest.validate_ookla_payload(bad, nodes_path_override=self.nodes_path)
            self.assertFalse(ok_b)


class TestOoklaExecutionAndRelayFallback(unittest.TestCase):
    """Tests parallel execution, Kharej->Iran relay binary install, and partial failure tolerance."""

    def test_parallel_run_with_relay_install_and_partial_failure(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_path = os.path.join(tmpdir, "nodes.json")
            ssh_nodes.save_nodes_store(
                [{"id": "kh1", "label": "DE Exit", "host": "203.0.113.50", "port": 22, "username": "root", "auth_mode": "key"}],
                path_override=nodes_path,
            )
            seen = []

            def fake_run(node_id, command, **kwargs):
                seen.append((node_id, command[:60], bool(kwargs.get("stdin_text"))))
                if "READY:" in command:
                    if node_id == "kh1":
                        return {"ok": True, "stdout": "READY:/usr/local/bin/speedtest\n", "stderr": ""}
                    return {"ok": True, "stdout": "NEED_INSTALL:x86_64\n", "stderr": ""}
                if "curl -fsSL" in command and "base64 | tr" not in command:
                    return {"ok": False, "error": "Direct download timed out"}
                if "base64 | tr" in command:
                    return {"ok": True, "stdout": "A" * 2000, "stderr": ""}
                if "base64 -d >" in command:
                    return {"ok": True, "stdout": "INSTALLED:/usr/local/bin/speedtest\n", "stderr": ""}
                if "--format=json" in command:
                    if node_id == "kh1":
                        return {
                            "ok": True,
                            "stdout": json.dumps({
                                "type": "result",
                                "ping": {"jitter": 0.9, "latency": 4.2},
                                "download": {"bandwidth": 250_000_000},
                                "upload": {"bandwidth": 200_000_000},
                                "isp": "Hetzner",
                                "interface": {"externalIp": "203.0.113.50"},
                                "server": {"id": 1, "name": "DE", "location": "Frankfurt", "country": "Germany"},
                                "result": {"url": "https://www.speedtest.net/result/c/de1"},
                            }),
                            "stderr": "",
                        }
                    return {"ok": True, "stdout": '{"level":"error","message":"Iran ISP blocked"}', "stderr": ""}
                return {"ok": True, "stdout": "", "stderr": ""}

            with patch.object(ookla_speedtest, "run_node_command", side_effect=fake_run):
                ok, err, res = ookla_speedtest.start_ookla_speedtest_job(
                    {"iran": {"node_id": "primary"}, "kharej": {"node_id": "kh1"}},
                    nodes_path_override=nodes_path,
                )
                self.assertTrue(ok, err)
                deadline = time.monotonic() + 5.0
                job = None
                while time.monotonic() < deadline:
                    job = tunnel_manager.get_tunnel_job(res["job_id"])
                    if job and job["status"] != "running":
                        break
                    time.sleep(0.05)

            self.assertIsNotNone(job)
            self.assertEqual(job["status"], "succeeded")
            srvs = {s["node_id"]: s for s in job["result"]["servers"]}
            self.assertTrue(srvs["kh1"]["ok"])
            self.assertEqual(srvs["kh1"]["download_mbps"], 2000.0)
            self.assertEqual(srvs["kh1"]["result_url"], "https://www.speedtest.net/result/c/de1")
            self.assertFalse(srvs["primary"]["ok"])
            self.assertIn("Iran ISP blocked", srvs["primary"]["error"])
            # Confirmed relay install pushed binary via stdin_text to primary
            self.assertTrue(any(nid == "primary" and has_stdin for nid, _, has_stdin in seen))


class TestOoklaApiAndUi(unittest.TestCase):
    """Tests /api/tunnels/ookla REST endpoint, OpenAPI schema, and Web UI assets."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.cfg_path = os.path.join(cls.tmpdir.name, "config.json")
        cls.read_key, rec_read = auth.generate_api_key("okl-read", "read")
        cls.write_key, rec_write = auth.generate_api_key("okl-write", "write")
        cfg, _ = config_manager.migrate_and_normalize_config({
            "web": {
                "port": 8090,
                "secret_path": "",
                "auth": {"username": "admin", "password_hash": auth.hash_password("TestPass123!")},
                "api_keys": [rec_read, rec_write],
            },
            "rules": [],
        })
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

    def test_ookla_endpoint_and_ui_wiring(self):
        code, _ = self._post("/api/v1/tunnels/ookla", self.read_key, {"node_ids": ["primary"]})
        self.assertEqual(code, 403)

        with patch("core.web_server.start_ookla_speedtest_job", return_value=(True, "", {"job_id": "job-okl1"})):
            code2, body2 = self._post("/api/v1/tunnels/ookla", self.write_key, {"node_ids": ["primary"]})
        self.assertEqual(code2, 202)
        self.assertEqual(body2["job_id"], "job-okl1")

        spec = openapi_spec.build_openapi_spec()
        self.assertIn("/api/tunnels/ookla", spec["paths"])

        web_dir = Path(REPO_ROOT) / "web"
        html = (web_dir / "index.html").read_text(encoding="utf-8")
        ookla_js = (web_dir / "js" / "modules" / "ookla_speedtest.js").read_text(encoding="utf-8")
        spd_js = (web_dir / "js" / "modules" / "tunnel_speedtest.js").read_text(encoding="utf-8")
        canvas_js = (web_dir / "js" / "modules" / "tunnels_canvas.js").read_text(encoding="utf-8")
        style_css = (web_dir / "style.css").read_text(encoding="utf-8")
        i18n_js = (web_dir / "js" / "modules" / "i18n.js").read_text(encoding="utf-8")

        self.assertIn('id="spdOoklaResultsPane"', html)
        self.assertIn('data-spd-tab="ookla"', html)
        self.assertIn("/tunnels/ookla", ookla_js)
        self.assertIn("isSafeOoklaUrl", ookla_js)
        self.assertIn("runOoklaSpeedtestJob", spd_js)
        self.assertIn('data-act="node-ookla"', canvas_js)
        self.assertIn(".ookla-server-card", style_css)
        self.assertIn('"tunnels.ookla_btn": "Ookla Test"', i18n_js)
        self.assertIn('"tunnels.ookla_btn": "تست Ookla"', i18n_js)

    def test_ookla_security_and_install_edge_cases(self):
        """Covers XSS/quote rejection in URL sanitizer, payload validation errors, unsupported arch, and relay error surfacing."""
        self.assertEqual(ookla_speedtest._sanitize_ookla_url('https://www.speedtest.net/result/c/123" onclick="alert(1)'), "")
        self.assertEqual(ookla_speedtest._sanitize_ookla_url("https://www.speedtest.net/result/c/123 extra"), "")
        self.assertEqual(ookla_speedtest._sanitize_ookla_url("javascript:alert(1)//speedtest.net/"), "")
        self.assertEqual(ookla_speedtest._sanitize_ookla_url("https://speedtest.net/result/c/abc"), "https://speedtest.net/result/c/abc")

        ok_nd, err_nd, _ = ookla_speedtest.validate_ookla_payload(["primary"])
        self.assertFalse(ok_nd)
        self.assertIn("JSON", err_nd)

        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_path = os.path.join(tmpdir, "nodes.json")
            with open(nodes_path, "w", encoding="utf-8") as f:
                json.dump([{"id": "kh1", "label": "DE", "host": "203.0.113.10", "port": 22}], f)

            ok_bad_id, _, _ = ookla_speedtest.validate_ookla_payload({"node_ids": ["../bad"]}, nodes_path_override=nodes_path)
            self.assertFalse(ok_bad_id)

            ok_bool_srv, _, _ = ookla_speedtest.validate_ookla_payload({"node_ids": ["primary"], "server_id": True}, nodes_path_override=nodes_path)
            self.assertFalse(ok_bool_srv)

            ok_big_srv, _, _ = ookla_speedtest.validate_ookla_payload({"node_ids": ["primary"], "server_id": 99_999_999}, nodes_path_override=nodes_path)
            self.assertFalse(ok_big_srv)

            # Unsupported CPU arch stops cleanly with clear error
            with patch("core.ookla_speedtest.run_node_command", return_value={"ok": True, "stdout": "NEED_INSTALL:mips64\n"}):
                ok_arch, err_arch, _ = ookla_speedtest._find_or_install_ookla_cli("primary", None, nodes_path_override=nodes_path)
            self.assertFalse(ok_arch)
            self.assertIn("mips64", err_arch)

            # Direct failure + peer relay failure surfaces both diagnostics cleanly
            seq = [
                {"ok": True, "stdout": "NEED_INSTALL:x86_64\n"},
                {"ok": False, "error": "curl timeout on primary"},
                {"ok": False, "error": "relay curl error on kh1"},
            ]
            with patch("core.ookla_speedtest.run_node_command", side_effect=seq):
                ok_rel, err_rel, _ = ookla_speedtest._find_or_install_ookla_cli("primary", "kh1", nodes_path_override=nodes_path)
            self.assertFalse(ok_rel)
            self.assertIn("curl timeout on primary", err_rel)
            self.assertIn("relay curl error on kh1", err_rel)


if __name__ == "__main__":
    unittest.main()
