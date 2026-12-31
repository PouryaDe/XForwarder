#!/usr/bin/env python3
"""Unit tests for DaggerCore 5.2 DCPI integration and GRE Direct highlighting."""

import json
import os
import shutil
import subprocess
import unittest

from core.system_info import is_virtual_tunnel_interface
from core.traffic import classify_tunnel_type, get_tunnel_overhead_bytes_per_packet
from core.tunnel_discovery import (
    TUNNEL_PROTOCOLS,
    parse_node_tunnels_output,
    pair_discovered_tunnels,
)
from core.tunnel_manager import (
    _GO_TUNNEL_BINARIES,
    _TUNNEL_PROTOCOL_FILES,
    _is_valid_https_binary_url,
    _parse_tunnel_action_spec,
    _read_endpoint_rebuild_metadata,
    build_install_command,
    test_tunnel_end_to_end,
    validate_create_tunnel_payload,
)


class TestDaggerDcpiAndGreDirect(unittest.TestCase):
    def test_protocol_registry_and_gre_direct_label(self):
        self.assertIn("dagger_dcpi", TUNNEL_PROTOCOLS)
        meta = TUNNEL_PROTOCOLS["dagger_dcpi"]
        self.assertEqual(meta["if_prefix"], "dcvip")
        self.assertEqual(meta["subnet_base"], "10.94")
        self.assertEqual(meta["default_mtu"], 1280)
        self.assertFalse(meta["uses_port"])
        self.assertIn("Direct", TUNNEL_PROTOCOLS["gre_fou"]["name"])
        self.assertIn("Proto 47", TUNNEL_PROTOCOLS["gre_fou"]["transport"])

    def test_manager_maps_and_no_windows_binary(self):
        self.assertEqual(_TUNNEL_PROTOCOL_FILES["dagger_dcpi"], ("dagger-dcpi.sh",))
        self.assertEqual(_GO_TUNNEL_BINARIES["dagger_dcpi"], ("daggercore", ".daggercore.sha256"))
        dcpi_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "tunnels",
            "DAGGER-DCPI",
        )
        self.assertTrue(os.path.isfile(os.path.join(dcpi_dir, "dagger-dcpi.sh")))
        for root, _, files in os.walk(dcpi_dir):
            for fname in files:
                self.assertFalse(fname.lower().endswith(".exe"), f"Unexpected Windows binary: {fname}")

    def test_virtual_iface_and_traffic_classification(self):
        self.assertTrue(is_virtual_tunnel_interface("dcvip1"))
        self.assertEqual(classify_tunnel_type("dcvip1"), "dagger_dcpi")
        self.assertEqual(get_tunnel_overhead_bytes_per_packet("dcvip1"), 56)

    def _base_spec(self, **overrides):
        spec = {
            "protocol": "dagger_dcpi",
            "iran_node_id": "primary",
            "kharej_node_id": "node-kh1",
            "tunnel_id": 5,
            "iran_public_ip": "203.0.113.10",
            "kharej_public_ip": "198.51.100.20",
            "subnet_prefix": "10.94.5",
            "mtu": 1280,
            "ipx_mode": "icmp",
            "dcpi_mode": True,
            "direction": "direct",
            "psk": "StrongTestKey1234",
        }
        spec.update(overrides)
        return spec

    def test_validate_tunnel_spec_dcpi_modes(self):
        ok, err, clean = validate_create_tunnel_payload(self._base_spec(ipx_mode="icmp"))
        self.assertTrue(ok, err)
        self.assertEqual(clean["port"], 0)
        self.assertEqual(clean["ipx_mode"], "icmp")
        self.assertTrue(clean["dcpi_mode"])

        ok, err, clean = validate_create_tunnel_payload(self._base_spec(ipx_mode="gre", dcpi_mode=False))
        self.assertTrue(ok, err)
        self.assertEqual(clean["port"], 0)
        self.assertFalse(clean["dcpi_mode"])

        ok, err, clean = validate_create_tunnel_payload(self._base_spec(ipx_mode="udp", port=8443))
        self.assertTrue(ok, err)
        self.assertEqual(clean["port"], 8443)

        ok, err, _ = validate_create_tunnel_payload(self._base_spec(ipx_mode="invalid_mode"))
        self.assertFalse(ok)
        self.assertIn("ipx_mode", err)

        ok, err, _ = validate_create_tunnel_payload(self._base_spec(binary_url="https://example.com/daggercore.exe"))
        self.assertFalse(ok)
        self.assertIn("HTTPS", err)

        for bad_url in (
            "http://example.com/daggercore-linux-amd64",
            "https://example.com/daggercore.exe?v=1",
            "https://example.com/daggercore.EXE#frag",
            "https://",
        ):
            self.assertFalse(_is_valid_https_binary_url(bad_url), f"Should reject {bad_url}")
        self.assertTrue(_is_valid_https_binary_url("https://github.com/PouryaDe/DaggerConnect/releases/latest/download/daggercore-linux-amd64"))

        ok, err, _ = validate_create_tunnel_payload(self._base_spec(ipx_mode="proto58"))
        self.assertFalse(ok)
        self.assertIn("IPv6", err)

        ok, err, clean_v6 = validate_create_tunnel_payload(
            self._base_spec(
                ipx_mode="proto58",
                iran_public_ipv6="2001:db8:1::10",
                kharej_public_ipv6="2001:db8:2::20",
            )
        )
        self.assertTrue(ok, err)
        self.assertEqual(clean_v6["port"], 0)
        cmd_v6 = build_install_command("/opt/xforwarder-tunnels/DAGGER-DCPI/dagger-dcpi.sh", "iran", clean_v6)
        self.assertIn("--local-ip 2001:db8:1::10", cmd_v6)
        self.assertIn("--remote-ip 2001:db8:2::20", cmd_v6)

        ok, err, _ = validate_create_tunnel_payload(self._base_spec(psk="short"))
        self.assertFalse(ok)
        self.assertIn("PSK", err)

    def test_build_install_command_dcpi(self):
        ok, err, clean = validate_create_tunnel_payload(
            self._base_spec(ipx_mode="gre", binary_url="https://example.com/daggercore-linux-amd64")
        )
        self.assertTrue(ok, err)
        cmd = build_install_command("/opt/xforwarder-tunnels/DAGGER-DCPI/dagger-dcpi.sh", "iran", clean)
        self.assertIn("--ipx-mode gre", cmd)
        self.assertIn("--dcpi 1", cmd)
        self.assertIn("--direction direct", cmd)
        self.assertIn("--binary-url https://example.com/daggercore-linux-amd64", cmd)

    def test_discovery_and_pairing_dcpi(self):
        ir_raw = json.dumps([{
            "id": 7,
            "protocol": "dagger_dcpi",
            "ifname": "dcvip7",
            "role": "iran",
            "direction": "direct",
            "ipx_mode": "icmp",
            "dcpi_mode": True,
            "local_real": "203.0.113.10",
            "remote_real": "198.51.100.20",
            "local_tun": "10.94.7.1/30",
            "remote_tun": "10.94.7.2/30",
            "mtu": 1280,
            "port": 0,
            "service": "dagger-dcpi-7.service",
            "status": "active",
            "link_up": True,
        }])
        kh_raw = json.dumps([{
            "id": 7,
            "protocol": "dagger_dcpi",
            "ifname": "dcvip7",
            "role": "kharej",
            "direction": "direct",
            "ipx_mode": "icmp",
            "dcpi_mode": True,
            "local_real": "198.51.100.20",
            "remote_real": "203.0.113.10",
            "local_tun": "10.94.7.2/30",
            "remote_tun": "10.94.7.1/30",
            "mtu": 1280,
            "port": 0,
            "service": "dagger-dcpi-7.service",
            "status": "active",
            "link_up": True,
        }])
        ir_eps = parse_node_tunnels_output(ir_raw, "primary", "IR-1")
        kh_eps = parse_node_tunnels_output(kh_raw, "node-kh1", "DE-1")
        self.assertEqual(ir_eps[0]["ipx_mode"], "icmp")
        self.assertEqual(ir_eps[0]["port"], 0)
        self.assertTrue(ir_eps[0]["dcpi_mode"])

        nodes_by_id = {
            "primary": {"id": "primary", "label": "IR-1", "host": "203.0.113.10", "is_primary": True},
            "node-kh1": {"id": "node-kh1", "label": "DE-1", "host": "198.51.100.20", "is_primary": False},
        }
        pairs = pair_discovered_tunnels(ir_eps + kh_eps, [], nodes_by_id)
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0]["protocol"], "dagger_dcpi")
        self.assertEqual(pairs[0]["port"], 0)
        self.assertEqual(pairs[0]["ipx_mode"], "icmp")
        self.assertTrue(pairs[0]["dcpi_mode"])
        self.assertEqual(pairs[0]["direction"], "direct")

    def test_rebuild_overrides_metadata_and_end_to_end_probe(self):
        ok, err, spec = _parse_tunnel_action_spec({
            "action": "rebuild",
            "protocol": "dagger_dcpi",
            "iran": {"node_id": "primary", "id": 3},
            "kharej": {"node_id": "node-kh1", "id": 3},
            "ipx_mode": "gre",
            "dcpi_mode": False,
            "binary_url": "https://example.com/daggercore-linux-amd64",
            "iran_public_ipv6": "2001:db8:1::1",
            "kharej_public_ipv6": "2001:db8:2::2",
        })
        self.assertTrue(ok, err)
        self.assertEqual(spec["overrides"]["ipx_mode"], "gre")
        self.assertFalse(spec["overrides"]["dcpi_mode"])
        self.assertEqual(spec["overrides"]["binary_url"], "https://example.com/daggercore-linux-amd64")

        ok_bad, err_bad, _ = _parse_tunnel_action_spec({
            "action": "rebuild",
            "protocol": "dagger_dcpi",
            "iran": {"node_id": "primary", "id": 3},
            "kharej": {"node_id": "node-kh1", "id": 3},
            "binary_url": "http://example.com/daggercore.exe?x=1",
        })
        self.assertFalse(ok_bad)
        self.assertIn("HTTPS", err_bad)

        from types import SimpleNamespace

        seen_cmds = []

        def fake_meta_runner(argv, **_kwargs):
            seen_cmds.append(argv[-1] if isinstance(argv, (list, tuple)) else str(argv))
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "ipx_mode": "gre",
                    "dcpi_mode": "1",
                    "psk": "PreservedKey1234",
                    "local_real": "203.0.113.10",
                    "remote_real": "198.51.100.20",
                }),
                stderr="",
            )

        meta = _read_endpoint_rebuild_metadata("primary", 3, "dagger_dcpi", runner=fake_meta_runner)
        self.assertEqual(meta["psk"], "PreservedKey1234")
        self.assertIn("tid=3;", seen_cmds[0])
        self.assertIn("/etc/dagger-dcpi/dcpi-{tid}.env", seen_cmds[0])
        self.assertIn("/etc/dagger-dcpi/dcpi-{tid}.yaml", seen_cmds[0])

        def fake_probe_runner(argv, **_kwargs):
            seen_cmds.append(argv[-1] if isinstance(argv, (list, tuple)) else str(argv))
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "SVC=active\nLINK=1\nDCPI_UP=1\nDCPI_NFT=1\nPMTU_OK=1\n"
                    "---PING---\n6 packets transmitted, 6 received, 0% packet loss\n"
                    "rtt min/avg/max/mdev = 30.0/32.5/35.0/1.5 ms\n"
                ),
                stderr="",
            )

        seen_cmds.clear()
        res = test_tunnel_end_to_end({
            "protocol": "dagger_dcpi",
            "iran": {
                "node_id": "primary", "id": 3, "ifname": "dcvip3",
                "port": 0, "mtu": 576, "ipx_mode": "gre", "remote_tun": "10.94.3.2",
            },
            "kharej": None,
        }, runner=fake_probe_runner)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["healthy"], res)
        self.assertTrue(all("pgrep -x daggercore" in c and "xfwd_dcpi_3" in c for c in seen_cmds))
        self.assertIn("-s 548", seen_cmds[0])

        v6_raw = json.dumps([{
            "id": 9,
            "protocol": "dagger_dcpi",
            "ifname": "dcvip9",
            "role": "iran",
            "direction": "direct",
            "ipx_mode": "proto58",
            "dcpi_mode": True,
            "local_real": "",
            "remote_real": "",
            "local_v6": "2001:db8:1::9",
            "remote_v6": "2001:db8:2::9",
            "local_tun": "10.94.9.1/30",
            "remote_tun": "10.94.9.2/30",
            "mtu": 1280,
            "port": 0,
            "service": "dagger-dcpi-9.service",
            "status": "active",
            "link_up": True,
        }])
        v6_eps = parse_node_tunnels_output(v6_raw, "primary", "IR-1")
        self.assertEqual(v6_eps[0]["local_v6"], "2001:db8:1::9")
        self.assertEqual(v6_eps[0]["remote_v6"], "2001:db8:2::9")
        v6_pairs = pair_discovered_tunnels(v6_eps, [], {
            "primary": {"id": "primary", "label": "IR-1", "host": "203.0.113.10", "is_primary": True},
        })
        self.assertEqual(v6_pairs[0]["iran_public_ipv6"], "2001:db8:1::9")
        self.assertEqual(v6_pairs[0]["kharej_public_ipv6"], "2001:db8:2::9")

    def test_dagger_dcpi_shell_syntax_refuses_exe(self):
        sh_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "tunnels",
            "DAGGER-DCPI",
            "dagger-dcpi.sh",
        )
        with open(sh_path, "r", encoding="utf-8") as f:
            txt = f.read()
        self.assertIn("xfwd_dcpi_", txt)
        self.assertNotIn("nft flush ruleset", txt)
        self.assertIn("Refusing to download Windows binary URL", txt)
        self.assertIn("virtual_ip:", txt)
        bash_bin = shutil.which("bash")
        if bash_bin:
            proc = subprocess.run([bash_bin, "-n", sh_path], capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
