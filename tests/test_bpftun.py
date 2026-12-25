#!/usr/bin/env python3
"""
Unit & Integration Tests for BPF-TUN (`tunnels/BPF-TUN/` + `core/bpftun_support.py`).
Covers carrier validation, CLI arg building, discovery/pairing, rebuild carrier
switching, diagnostics, artifact sync, traffic classification, C/LF hygiene, and UI/i18n wiring.
"""

import base64
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core import bpftun_support, system_info, traffic, tunnel_discovery, tunnel_manager  # noqa: E402


class TestBpfTunSuite(unittest.TestCase):
    def _base_payload(self, **overrides):
        base = {
            "label": "BPF Edge #1",
            "protocol": "bpf_tun",
            "iran_node_id": "primary",
            "kharej_node_id": "node-de",
            "tunnel_id": 1,
            "iran_public_ip": "198.51.100.10",
            "kharej_public_ip": "203.0.113.20",
            "subnet_prefix": "10.92.1",
            "psk": "xfwd_bpf_test_key_1",
        }
        base.update(overrides)
        return base

    def test_validation_all_three_carriers_and_rejections(self):
        # 1. Default / esp-slim -> port 0, default MTU 1420
        ok, err, clean = tunnel_manager.validate_create_tunnel_payload(
            self._base_payload(carrier="esp-slim")
        )
        self.assertTrue(ok, err)
        self.assertEqual(clean["carrier"], "esp-slim")
        self.assertEqual(clean["port"], 0)
        self.assertEqual(clean["mtu"], 1420)
        self.assertEqual(clean["sni"], "dl.google.com")

        # 2. quic-udp -> default port 8443, MTU 1420, custom port allowed
        ok, err, clean_q = tunnel_manager.validate_create_tunnel_payload(
            self._base_payload(carrier="quic-udp", port=9445, half_spoof=True)
        )
        self.assertTrue(ok, err)
        self.assertEqual(clean_q["carrier"], "quic-udp")
        self.assertEqual(clean_q["port"], 9445)
        self.assertEqual(clean_q["mtu"], 1420)
        self.assertEqual(clean_q["local_spoof"], "198.51.100.10")
        self.assertEqual(clean_q["remote_spoof"], "194.225.152.1")

        # 3. fake-tcp -> default port 4433, MTU 1400, reverse direction, custom SNI
        ok, err, clean_t = tunnel_manager.validate_create_tunnel_payload(
            self._base_payload(
                carrier="fake-tcp",
                direction="reverse",
                sni="cdn.cloudflare.net",
            )
        )
        self.assertTrue(ok, err)
        self.assertEqual(clean_t["carrier"], "fake-tcp")
        self.assertEqual(clean_t["port"], 4433)
        self.assertEqual(clean_t["mtu"], 1400)
        self.assertEqual(clean_t["direction"], "reverse")
        self.assertEqual(clean_t["sni"], "cdn.cloudflare.net")

        # 4. Invalid carrier / SNI / PSK / direction rejected
        for bad in (
            {"carrier": "wireguard"},
            {"sni": "bad sni; rm -rf /"},
            {"psk": "ab"},
            {"direction": "sideways"},
            {"carrier": "quic-udp", "port": 99999},
        ):
            ok_bad, _, _ = tunnel_manager.validate_create_tunnel_payload(self._base_payload(**bad))
            self.assertFalse(ok_bad, f"Expected failure for {bad}")

    def test_install_command_and_half_spoof_orientation(self):
        ok, err, cfg = tunnel_manager.validate_create_tunnel_payload(
            self._base_payload(
                carrier="quic-udp",
                port=8443,
                direction="reverse",
                half_spoof=True,
            )
        )
        self.assertTrue(ok, err)
        ir_cmd = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/BPF-TUN/bpftun.sh", "iran", cfg)
        kh_cmd = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/BPF-TUN/bpftun.sh", "kharej", cfg)

        self.assertIn("--carrier quic-udp", ir_cmd)
        self.assertIn("--direction reverse", ir_cmd)
        self.assertIn("--port 8443", ir_cmd)
        self.assertIn("--local-spoof 198.51.100.10", ir_cmd)
        self.assertIn("--remote-spoof 194.225.152.1", ir_cmd)
        self.assertIn("--local-spoof 194.225.152.1", kh_cmd)
        self.assertIn("--remote-spoof 198.51.100.10", kh_cmd)

        # esp-slim omits --port
        _, _, cfg_esp = tunnel_manager.validate_create_tunnel_payload(self._base_payload(carrier="esp-slim"))
        esp_cmd = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/BPF-TUN/bpftun.sh", "iran", cfg_esp)
        self.assertIn("--carrier esp-slim", esp_cmd)
        self.assertNotIn("--port", esp_cmd)

    def test_discovery_pairing_and_rebuild_carrier_switch(self):
        ir_raw = json.dumps([
            {
                "id": 3, "protocol": "bpf_tun", "ifname": "bpftun3",
                "role": "iran", "mode": "client", "direction": "direct",
                "carrier": "esp-slim", "sni": "dl.google.com",
                "local_real": "198.51.100.10", "remote_real": "203.0.113.20",
                "local_tun": "10.92.3.1/30", "remote_tun": "10.92.3.2",
                "mtu": 1420, "port": 0,
                "local_spoof": "198.51.100.10", "remote_spoof": "194.225.152.3",
                "service": "bpftun-tunnel-3.service", "status": "active", "link_up": True,
            }
        ])
        kh_raw = json.dumps([
            {
                "id": 3, "protocol": "bpf_tun", "ifname": "bpftun3",
                "role": "kharej", "mode": "server", "direction": "direct",
                "carrier": "esp-slim", "sni": "dl.google.com",
                "local_real": "203.0.113.20", "remote_real": "198.51.100.10",
                "local_tun": "10.92.3.2/30", "remote_tun": "10.92.3.1",
                "mtu": 1420, "port": 0,
                "local_spoof": "194.225.152.3", "remote_spoof": "198.51.100.10",
                "service": "bpftun-tunnel-3.service", "status": "active", "link_up": True,
            }
        ])
        ir_eps = tunnel_discovery.parse_node_tunnels_output(ir_raw, "primary", "Iran")
        kh_eps = tunnel_discovery.parse_node_tunnels_output(kh_raw, "node-de", "Germany")
        pairs = tunnel_discovery.pair_discovered_tunnels(ir_eps + kh_eps, [], {})
        self.assertEqual(len(pairs), 1)
        pair = pairs[0]
        self.assertEqual(pair["protocol"], "bpf_tun")
        self.assertEqual(pair["carrier"], "esp-slim")
        self.assertEqual(pair["port"], 0)
        self.assertEqual(pair["remote_spoof"], "194.225.152.3")

        # Rebuild switching carrier from esp-slim to fake-tcp
        raw_cfg = {
            "protocol": "bpf_tun",
            "iran_node_id": "primary",
            "kharej_node_id": "node-de",
            "tunnel_id": 3,
            "iran_public_ip": "198.51.100.10",
            "kharej_public_ip": "203.0.113.20",
            "subnet_prefix": "10.92.3",
            "mtu": 1400,
        }
        bpftun_support.populate_bpftun_rebuild_cfg(
            raw_cfg,
            {"carrier": "fake-tcp", "sni": "www.bing.com", "direction": "reverse"},
            {"carrier": "esp-slim", "psk": "old_psk_1234"},
            {"carrier": "esp-slim", "psk": "old_psk_1234"},
            ir_eps[0],
            pair,
            lambda *vals: next((v for v in vals if v not in (None, "")), None),
        )
        self.assertEqual(raw_cfg["carrier"], "fake-tcp")
        self.assertEqual(raw_cfg["port"], 4433)
        self.assertEqual(raw_cfg["sni"], "www.bing.com")
        self.assertEqual(raw_cfg["direction"], "reverse")
        self.assertEqual(raw_cfg["psk"], "old_psk_1234")

    def test_diagnostics_and_traffic_classification(self):
        self.assertEqual(traffic.classify_tunnel_type("bpftun1"), "bpf_tun")
        self.assertEqual(traffic.get_tunnel_overhead_bytes_per_packet("bpftun1"), 28)
        self.assertIn("bpftun", system_info.VIRTUAL_TUNNEL_PREFIXES)
        self.assertEqual(tunnel_discovery.TUNNEL_PROTOCOLS["bpf_tun"]["subnet_base"], "10.92")

        cmd_ftcp = bpftun_support.build_bpftun_diag_command("bpftun2", "ens33", 2, "fake-tcp", 4433)
        self.assertIn("tc_encap", cmd_ftcp)
        self.assertIn("pref 102 ", cmd_ftcp)
        self.assertIn("ens33", cmd_ftcp)
        self.assertIn("TCP_ESTAB=1", cmd_ftcp)

        cmd_auto_wan = bpftun_support.build_bpftun_diag_command("bpftun10", "", 10, "esp-slim", 0)
        self.assertIn("/etc/bpftun/bpftun-10.conf", cmd_auto_wan)
        self.assertIn("ip -4 route show default", cmd_auto_wan)
        self.assertIn('dev "$_BPFTUN_WAN" ingress', cmd_auto_wan)
        self.assertNotIn("TCP_ESTAB=1", cmd_auto_wan)

        diag_bad = []
        ok_bad = bpftun_support.evaluate_bpftun_diag(
            {"BPF_UP": "1", "TCP_ESTAB": "0"}, True, "Iran", "fake-tcp", 4433, {"loss_pct": 100.0}, diag_bad
        )
        self.assertFalse(ok_bad)
        self.assertTrue(any("FakeTCP" in msg for msg in diag_bad))

        diag_ok = []
        ok_good = bpftun_support.evaluate_bpftun_diag(
            {"BPF_UP": "1"}, True, "Iran", "esp-slim", 0, {"loss_pct": 0.0}, diag_ok
        )
        self.assertTrue(ok_good)
        self.assertEqual(diag_ok, [])

    def test_artifact_sync_between_kharej_and_iran(self):
        # Build a valid tar.gz payload mimicking compiled BPF bytecode + sha256
        buf_lib = io.BytesIO()
        with tarfile.open(fileobj=buf_lib, mode="w:gz") as tf:
            for name, content in (
                ("bpftun_kern.o", b"\x7fELF-legacy"),
                ("bpftun_kern.o.sha256", b"hash-123\n"),
                ("bpftun_kern_btf.o", b"\x7fELF-btf"),
                ("bpftun_kern_btf.o.sha256", b"hash-123\n"),
            ):
                ti = tarfile.TarInfo(name=name)
                ti.size = len(content)
                tf.addfile(ti, io.BytesIO(content))
        b64_lib = base64.b64encode(buf_lib.getvalue()).decode("ascii")

        buf_ctl = io.BytesIO()
        with tarfile.open(fileobj=buf_ctl, mode="w:gz") as tf:
            for name, content in (("bpftun-ctl", b"\x7fELF-ctl"), ("bpftun-ctl.sha256", b"ctl-456\n")):
                ti = tarfile.TarInfo(name=name)
                ti.size = len(content)
                tf.addfile(ti, io.BytesIO(content))
        b64_ctl = base64.b64encode(buf_ctl.getvalue()).decode("ascii")

        synced_dirs = []

        def fake_run(nid, cmd, **_kw):
            if "HAS_OBJ=" in cmd:
                if nid == "node-de":
                    return {"ok": True, "stdout": "x86_64\nhash-123\nctl-456\nHAS_OBJ=1\n"}
                return {"ok": True, "stdout": "x86_64\n\n\nHAS_OBJ=0\n"}
            if "/usr/local/lib/bpftun" in cmd:
                return {"ok": True, "stdout": b64_lib}
            if "/usr/local/bin" in cmd and "tar -czf" in cmd:
                return {"ok": True, "stdout": b64_ctl}
            return {"ok": True, "stdout": ""}

        def fake_sync(nid, local_dir, remote_dir, **_kw):
            synced_dirs.append((nid, remote_dir, sorted(os.listdir(local_dir))))
            return {"ok": True}

        with patch("core.bpftun_support.run_node_command", side_effect=fake_run), \
             patch("core.bpftun_support.sync_directory_to_node", side_effect=fake_sync):
            ok = bpftun_support.sync_compiled_bpftun_artifacts("node-de", "node-ir")
        self.assertTrue(ok)
        self.assertEqual(len(synced_dirs), 2)
        self.assertEqual(synced_dirs[0][1], "/usr/local/lib/bpftun")
        self.assertIn("bpftun_kern.o", synced_dirs[0][2])
        self.assertEqual(synced_dirs[1][1], "/usr/local/bin")
        self.assertIn("bpftun-ctl", synced_dirs[1][2])

    def test_bpftun_files_lf_hygiene_and_ui_wiring(self):
        bpf_dir = os.path.join(REPO_ROOT, "tunnels", "BPF-TUN")
        for fname in ("bpftun_common.h", "bpftun_kern.c", "bpftun_ctl.c", "bpftun.sh", "README.md"):
            fpath = os.path.join(bpf_dir, fname)
            self.assertTrue(os.path.isfile(fpath), f"Missing {fpath}")
            with open(fpath, "rb") as f:
                raw = f.read()
            self.assertGreater(len(raw), 500, f"Unexpectedly small file: {fname}")
            self.assertNotIn(b"\r\n", raw, f"CRLF detected in {fname}")

        with open(os.path.join(REPO_ROOT, "web", "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        for token in ('data-proto="bpf_tun"', 'id="wizBpftunGroup"', 'id="wizBpfCarrier"', 'id="rebBpftunGroup"', 'id="rebBpfCarrier"'):
            self.assertIn(token, html)

        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "i18n.js"), "r", encoding="utf-8") as f:
            i18n_js = f.read()
        for key in ("tunnels.proto_bpftun_name", "tunnels.wiz_bpf_carrier", "tunnels.bpf_carrier_esp", "tunnels.bpf_carrier_quic", "tunnels.bpf_carrier_tcp"):
            self.assertEqual(i18n_js.count(f'"{key}"'), 2, f"Expected EN+FA key for {key}")

    def test_bpftun_peer_interface_ignored_and_hardening(self):
        self.assertTrue(system_info.is_ignored_interface("bpftun1p"))
        self.assertTrue(system_info.is_ignored_interface("bpftun12p"))
        self.assertFalse(system_info.is_ignored_interface("bpftun1"))
        self.assertFalse(system_info.is_virtual_tunnel_interface("bpftun1p"))
        self.assertTrue(system_info.is_virtual_tunnel_interface("bpftun1"))

        with open(os.path.join(REPO_ROOT, "tunnels", "BPF-TUN", "bpftun.sh"), "r", encoding="utf-8") as f:
            sh_src = f.read()
        self.assertIn("disable_ipv6=1", sh_src)
        self.assertIn("tcp flags & (syn|rst) == syn", sh_src)
        self.assertIn("Invalid --psk characters", sh_src)
        self.assertIn("--half-spoof", sh_src)
        self.assertIn("pick_free_half_spoof_ip", sh_src)

    def test_collision_free_half_spoof_allocator(self):
        managed = [
            {"id": "rec-1", "protocol": "bpf_tun", "tunnel_id": 1, "local_spoof": "198.51.100.10", "remote_spoof": "194.225.152.1"},
            {"id": "rec-2", "protocol": "ipip_fou", "tunnel_id": 2, "local_spoof": "198.51.100.10", "remote_spoof": "194.225.152.2"},
        ]
        with patch("core.tunnel_manager.load_managed_tunnels", return_value=managed), \
             patch.dict(tunnel_discovery._DISCOVERY_CACHE, {"data": None, "stale": None}):
            self.assertEqual(tunnel_manager.allocate_free_half_spoof_ip(1), "194.225.152.3")
            # Excluding rec-1 preserves its own .1 during rebuild
            self.assertEqual(tunnel_manager.allocate_free_half_spoof_ip(1, exclude_record_id="rec-1"), "194.225.152.1")

            ok_b, err_b, clean_b = tunnel_manager.validate_create_tunnel_payload(
                self._base_payload(tunnel_id=1, carrier="quic-udp", half_spoof=True)
            )
            self.assertTrue(ok_b, err_b)
            self.assertEqual(clean_b["remote_spoof"], "194.225.152.3")

            ok_i, err_i, clean_i = tunnel_manager.validate_create_tunnel_payload({
                "label": "IPIP #1",
                "protocol": "ipip_fou",
                "iran_node_id": "primary",
                "kharej_node_id": "node-de",
                "tunnel_id": 1,
                "iran_public_ip": "198.51.100.10",
                "kharej_public_ip": "203.0.113.20",
                "subnet_prefix": "10.81.1",
                "carrier": "fou",
                "port": 51820,
                "half_spoof": True,
            })
            self.assertTrue(ok_i, err_i)
            self.assertEqual(clean_i["remote_spoof"], "194.225.152.3")

    def test_bpftun_friendly_type_displays_carrier_without_ebpf(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            for fname, body in (
                ("bpftun-1.conf", "TUN_ID=1\nIFNAME=bpftun1\nCARRIER=quic-udp\nPORT=8443\n"),
                ("bpftun-2.conf", "TUN_ID=2\nIFNAME=bpftun2\nCARRIER=esp-slim\nPORT=8443\n"),
                ("bpftun-3.conf", "TUN_ID=3\nIFNAME=bpftun3\nCARRIER=fake-tcp\nPORT=4433\n"),
                ("bpftun-4.conf", "TUN_ID=4\nIFNAME=bpftun4\nCARRIER=unknown\n"),
            ):
                with open(os.path.join(tmpdir, fname), "w", encoding="utf-8") as f:
                    f.write(body)

            parsed = system_info._discover_bpftun_conf_map(tmpdir)
            self.assertEqual(parsed["bpftun1"]["CARRIER"], "quic-udp")
            self.assertEqual(parsed["bpftun2"]["CARRIER"], "esp-slim")
            self.assertEqual(parsed["bpftun3"]["CARRIER"], "fake-tcp")

            ip_j_addrs = json.dumps([
                {"ifname": "eth0", "flags": ["UP"], "operstate": "UP", "mtu": 1500, "addr_info": [
                    {"family": "inet", "local": "198.51.100.10", "scope": "global"}
                ]},
                {"ifname": "bpftun1", "flags": ["UP"], "operstate": "UP", "mtu": 1420, "addr_info": [
                    {"family": "inet", "local": "10.92.1.1", "scope": "global"}
                ]},
                {"ifname": "bpftun2", "flags": ["UP"], "operstate": "UP", "mtu": 1420, "addr_info": [
                    {"family": "inet", "local": "10.92.2.1", "scope": "global"}
                ]},
                {"ifname": "bpftun3", "flags": ["UP"], "operstate": "UP", "mtu": 1400, "addr_info": [
                    {"family": "inet", "local": "10.92.3.1", "scope": "global"}
                ]},
                {"ifname": "bpftun4", "flags": ["UP"], "operstate": "UP", "mtu": 1420, "addr_info": [
                    {"family": "inet", "local": "10.92.4.1", "scope": "global"}
                ]},
            ])

            system_info.invalidate_network_cache()
            with patch.object(system_info.sys, "platform", "linux"), \
                 patch.object(system_info.subprocess, "check_output", side_effect=["default via 198.51.100.1 dev eth0", ip_j_addrs]), \
                 patch("core.system_info._discover_bpftun_conf_map", return_value=parsed), \
                 patch("core.system_info._discover_tunnel_remote_endpoints", return_value=({}, {})), \
                 patch("core.system_info._discover_tunnel_directions", return_value={}), \
                 patch("core.system_info.ping_target", return_value=(True, 25.0)):
                info = system_info.get_network_interfaces_info(config_loader_fn=lambda: {"wan_interface": "auto", "rules": []})
            system_info.invalidate_network_cache()

        by_name = {t["name"]: t for t in info["tunnel_interfaces"]}
        self.assertEqual(by_name["bpftun1"]["type"], "BPF-TUN / quic-udp Tunnel")
        self.assertEqual(by_name["bpftun1"]["carrier"], "quic-udp")
        self.assertEqual(by_name["bpftun2"]["type"], "BPF-TUN / esp-slim Tunnel")
        self.assertEqual(by_name["bpftun3"]["type"], "BPF-TUN / fake-tcp Tunnel")
        self.assertEqual(by_name["bpftun4"]["type"], "BPF-TUN Tunnel")
        self.assertNotIn("carrier", by_name["bpftun4"])
        for t_entry in by_name.values():
            self.assertNotIn("eBPF", t_entry["type"])

        with open(os.path.join(REPO_ROOT, "core", "traffic.py"), "r", encoding="utf-8") as f:
            self.assertIn('"bpf_tun": "BPF-TUN Tunnel (bpftun*)"', f.read())
        self.assertEqual(tunnel_discovery.TUNNEL_PROTOCOLS["bpf_tun"]["name"], "BPF-TUN")

        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "i18n.js"), "r", encoding="utf-8") as f:
            i18n_src = f.read()
        self.assertEqual(i18n_src.count('"tunnels.proto_bpftun_name": "BPF-TUN"'), 2)

        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "tunnels_canvas.js"), "r", encoding="utf-8") as f:
            canvas_src = f.read()
        self.assertIn("`BPF-TUN / ${bpfCarrier}`", canvas_src)
        self.assertIn("`quic-udp :${port || 8443} · 33B`", canvas_src)


if __name__ == "__main__":
    unittest.main()
