#!/usr/bin/env python3
"""
Unit & Integration Tests for NONE-TUN (`tunnels/NONE-TUN/` + `core/nonetun_support.py`).
Covers raw IPX validation, symmetric spoof & CLI args, discovery/pairing, rebuild,
diagnostics, traffic classification, LF hygiene, and UI/i18n wiring.
"""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core import nonetun_support, system_info, traffic, tunnel_discovery, tunnel_manager  # noqa: E402


class TestNoneTunSuite(unittest.TestCase):
    def _base_payload(self, **overrides):
        base = {
            "label": "NONE-TUN #1",
            "protocol": "none_tun",
            "iran_node_id": "primary",
            "kharej_node_id": "node-de",
            "tunnel_id": 1,
            "iran_public_ip": "198.51.100.10",
            "kharej_public_ip": "203.0.113.20",
            "subnet_prefix": "10.93.1",
        }
        base.update(overrides)
        return base

    def test_validation_raw_and_encrypted_modes(self):
        ok, err, clean = tunnel_manager.validate_create_tunnel_payload(self._base_payload())
        self.assertTrue(ok, err)
        self.assertEqual(clean["ipx_profile"], "tcp")
        self.assertEqual(clean["port"], 443)
        self.assertEqual(clean["mtu"], 1320)
        self.assertEqual(clean["health_port"], 53)
        self.assertFalse(clean["encrypt"])
        self.assertEqual(clean["direction"], "direct")

        ok2, err2, clean2 = tunnel_manager.validate_create_tunnel_payload(
            self._base_payload(
                ipx_profile="icmp",
                direction="reverse",
                encrypt=True,
                algorithm="aes-128-gcm",
                tpacket_profile="fast",
                psk="secret_key_1234",
                local_spoof="192.0.2.10",
                remote_spoof="192.0.2.20",
                health_port=0,
            )
        )
        self.assertTrue(ok2, err2)
        self.assertEqual(clean2["ipx_profile"], "icmp")
        self.assertEqual(clean2["direction"], "reverse")
        self.assertTrue(clean2["encrypt"])
        self.assertEqual(clean2["algorithm"], "aes-128-gcm")
        self.assertEqual(clean2["tpacket_profile"], "fast")
        self.assertEqual(clean2["psk"], "secret_key_1234")
        self.assertEqual(clean2["local_spoof"], "192.0.2.10")
        self.assertEqual(clean2["remote_spoof"], "192.0.2.20")
        self.assertEqual(clean2["health_port"], 0)

        for ok_prof in ("ipip", "gre", "bip"):
            ok_p, err_p, clean_p = tunnel_manager.validate_create_tunnel_payload(self._base_payload(ipx_profile=ok_prof))
            self.assertTrue(ok_p, err_p)
            self.assertEqual(clean_p["ipx_profile"], ok_prof)

        ok_cc, err_cc, clean_cc = tunnel_manager.validate_create_tunnel_payload(
            self._base_payload(encrypt=True, algorithm="chacha20-poly1305", psk="secret_key_1234")
        )
        self.assertTrue(ok_cc, err_cc)
        self.assertEqual(clean_cc["algorithm"], "chacha20-poly1305")

        for bad in (
            {"ipx_profile": "sctp"},
            {"algorithm": "des-cbc"},
            {"tpacket_profile": "unknown"},
            {"direction": "loop"},
            {"port": 70000},
            {"health_port": -1},
            {"encrypt": True, "psk": "ab"},
            {"local_spoof": "not-an-ip"},
        ):
            ok_bad, _, _ = tunnel_manager.validate_create_tunnel_payload(self._base_payload(**bad))
            self.assertFalse(ok_bad, f"Expected failure for {bad}")

    def test_install_command_and_symmetric_spoof_orientation(self):
        ok, err, cfg = tunnel_manager.validate_create_tunnel_payload(
            self._base_payload(
                ipx_profile="tcp",
                port=443,
                direction="direct",
                encrypt=False,
                local_spoof="192.0.2.10",
                remote_spoof="192.0.2.20",
            )
        )
        self.assertTrue(ok, err)
        ir_cmd = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/NONE-TUN/nonetun.sh", "iran", cfg)
        kh_cmd = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/NONE-TUN/nonetun.sh", "kharej", cfg)

        self.assertIn("--ipx-profile tcp", ir_cmd)
        self.assertIn("--encrypt 0", ir_cmd)
        self.assertIn("--health-port 53", ir_cmd)
        self.assertIn("--local-spoof 192.0.2.10", ir_cmd)
        self.assertIn("--remote-spoof 192.0.2.20", ir_cmd)
        self.assertIn("--local-spoof 192.0.2.20", kh_cmd)
        self.assertIn("--remote-spoof 192.0.2.10", kh_cmd)

    def test_discovery_pairing_and_rebuild_overrides(self):
        ir_raw = json.dumps([
            {
                "id": 2, "protocol": "none_tun", "ifname": "nonet2",
                "role": "iran", "mode": "server", "direction": "reverse",
                "ipx_profile": "tcp", "health_port": 53, "encrypt": True,
                "algorithm": "chacha20-poly1305", "tpacket_profile": "fast",
                "local_real": "198.51.100.10", "remote_real": "203.0.113.20",
                "local_tun": "10.93.2.1/30", "remote_tun": "10.93.2.2",
                "mtu": 1320, "port": 443,
                "local_spoof": "192.0.2.10", "remote_spoof": "192.0.2.20",
                "service": "none-tun-2.service", "status": "active", "link_up": True,
            }
        ])
        kh_raw = json.dumps([
            {
                "id": 2, "protocol": "none_tun", "ifname": "nonet2",
                "role": "kharej", "mode": "client", "direction": "reverse",
                "ipx_profile": "tcp", "health_port": 53, "encrypt": True,
                "algorithm": "chacha20-poly1305", "tpacket_profile": "fast",
                "local_real": "203.0.113.20", "remote_real": "198.51.100.10",
                "local_tun": "10.93.2.2/30", "remote_tun": "10.93.2.1",
                "mtu": 1320, "port": 443,
                "local_spoof": "192.0.2.20", "remote_spoof": "192.0.2.10",
                "service": "none-tun-2.service", "status": "active", "link_up": True,
            }
        ])
        ir_eps = tunnel_discovery.parse_node_tunnels_output(ir_raw, "primary", "Iran")
        kh_eps = tunnel_discovery.parse_node_tunnels_output(kh_raw, "node-de", "Germany")
        pairs = tunnel_discovery.pair_discovered_tunnels(ir_eps + kh_eps, [], {})
        self.assertEqual(len(pairs), 1)
        pair = pairs[0]
        self.assertEqual(pair["protocol"], "none_tun")
        self.assertEqual(pair["ipx_profile"], "tcp")
        self.assertEqual(pair["health_port"], 53)
        self.assertTrue(pair["encrypt"])
        self.assertEqual(pair["algorithm"], "chacha20-poly1305")
        self.assertEqual(pair["tpacket_profile"], "fast")
        self.assertEqual(pair["local_spoof"], "192.0.2.10")
        self.assertEqual(pair["remote_spoof"], "192.0.2.20")

        rec = tunnel_discovery.recommend_tunnel_params(
            "none_tun",
            {"id": "primary", "host": "198.51.100.10"},
            {"id": "node-de", "host": "203.0.113.20"},
            existing_endpoints=ir_eps + kh_eps,
        )
        self.assertNotEqual(rec["port"], 443)

        raw_cfg = {
            "protocol": "none_tun",
            "iran_node_id": "primary",
            "kharej_node_id": "node-de",
            "tunnel_id": 2,
            "iran_public_ip": "198.51.100.10",
            "kharej_public_ip": "203.0.113.20",
            "subnet_prefix": "10.93.2",
            "mtu": 1320,
        }
        nonetun_support.populate_nonetun_rebuild_cfg(
            raw_cfg,
            {"ipx_profile": "udp", "encrypt": True, "health_port": 5353},
            {"ipx_profile": "tcp", "psk": "old_psk_1234"},
            {"ipx_profile": "tcp", "psk": "old_psk_1234"},
            ir_eps[0],
            pair,
            lambda *vals: next((v for v in vals if v not in (None, "")), None),
        )
        self.assertEqual(raw_cfg["ipx_profile"], "udp")
        self.assertTrue(raw_cfg["encrypt"])
        self.assertEqual(raw_cfg["health_port"], 5353)
        self.assertEqual(raw_cfg["psk"], "old_psk_1234")

    def test_diagnostics_traffic_and_system_info(self):
        self.assertEqual(traffic.classify_tunnel_type("nonet1"), "none_tun")
        self.assertEqual(traffic.get_tunnel_overhead_bytes_per_packet("nonet1"), 40)
        self.assertIn("nonet", system_info.VIRTUAL_TUNNEL_PREFIXES)
        self.assertEqual(tunnel_discovery.TUNNEL_PROTOCOLS["none_tun"]["subnet_base"], "10.93")

        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "nonetun-1.env"), "w", encoding="utf-8") as f:
                f.write("TUNNEL_ID=1\nIFNAME=nonet1\nIPX_PROFILE=tcp\nREMOTE_REAL=203.0.113.20\n")
            parsed = system_info._discover_nonetun_env_map(tmpdir)
            self.assertEqual(parsed["nonet1"]["IPX_PROFILE"], "tcp")

        diag = []
        nonetun_support.evaluate_nonetun_diag("NONETUN_UP=0", "Iran", 443, "none-tun-1.service", diag)
        self.assertTrue(any("not running" in d for d in diag))

        diag2 = []
        nonetun_support.evaluate_nonetun_diag("NONETUN_UP=1", "Kharej", 443, "none-tun-1.service", diag2)
        self.assertTrue(any("peer unreachable" in d for d in diag2))

    def test_files_lf_hygiene_and_ui_wiring(self):
        nt_dir = os.path.join(REPO_ROOT, "tunnels", "NONE-TUN")
        for rel in (
            "go.mod",
            "nonetun.sh",
            "README.md",
            "cmd/nonetunnel/main.go",
            "internal/config/config.go",
            "internal/config/config_test.go",
            "internal/ipx/codec.go",
            "internal/ipx/codec_test.go",
            "internal/ipx/chacha20poly1305.go",
            "internal/ipx/tpacket_profiles.go",
            "internal/ipx/raw_linux.go",
            "internal/ipx/raw_other.go",
            "internal/ipx/sendmmsg_amd64.go",
            "internal/ipx/sendmmsg_arm64.go",
            "internal/ipx/sendmmsg_other.go",
            "internal/forwarder/forwarder.go",
            "internal/forwarder/forwarder_test.go",
            "internal/forwarder/iptables_linux.go",
            "internal/forwarder/iptables_other.go",
            "internal/tun/tun_linux.go",
            "internal/tun/tun_other.go",
            "internal/engine/engine.go",
            "internal/engine/sysctl_linux.go",
            "internal/engine/sysctl_other.go",
        ):
            fpath = os.path.join(nt_dir, rel)
            self.assertTrue(os.path.isfile(fpath), f"Missing {fpath}")
            with open(fpath, "rb") as f:
                raw = f.read()
            self.assertNotIn(b"\r\n", raw, f"CRLF detected in {rel}")

        with open(os.path.join(REPO_ROOT, "web", "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        for token in ('data-proto="none_tun"', 'id="wizNonetunGroup"', 'id="wizNtProfile"', 'id="rebNonetunGroup"', 'id="rebNtProfile"'):
            self.assertIn(token, html)

        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "i18n.js"), "r", encoding="utf-8") as f:
            i18n_js = f.read()
        for key in ("tunnels.proto_nonetun_name", "tunnels.proto_nonetun_desc", "tunnels.wiz_nt_profile", "tunnels.wiz_nt_encrypt", "tunnels.wiz_nt_health_port"):
            self.assertEqual(i18n_js.count(f'"{key}"'), 2, f"Expected EN+FA key for {key}")


if __name__ == "__main__":
    unittest.main()
