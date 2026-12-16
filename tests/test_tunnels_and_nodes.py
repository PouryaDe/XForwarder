#!/usr/bin/env python3
"""
Unit & integration tests for Multi-Node SSH Orchestration and Tunnel Management
(ESP-Direct, GRE-FOU, IPIP-FOU, TCP-TUN), standalone tunnels/ CLI, and REST API v1.
Native Python Standard Library unittest only.
"""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core import auth, config_manager, openapi_spec, ssh_nodes, tunnel_discovery, tunnel_manager, web_server


class TestStandaloneTunnelsSuite(unittest.TestCase):
    """Verify tunnels/ standalone scripts and CLI flags exist and stay self-contained."""

    def test_tunnels_directory_structure_and_cli_flags(self):
        expected = [
            os.path.join("tunnels", "README.md"),
            os.path.join("tunnels", "ESP-Direct", "esp-tunnel.sh"),
            os.path.join("tunnels", "ESP-Direct", "README.md"),
            os.path.join("tunnels", "GRE-FOU", "fou.sh"),
            os.path.join("tunnels", "GRE-FOU", "test_fou.sh"),
            os.path.join("tunnels", "GRE-FOU", "README.md"),
            os.path.join("tunnels", "IPIP-FOU", "ipip-fou.sh"),
            os.path.join("tunnels", "IPIP-FOU", "test_ipip_fou.sh"),
            os.path.join("tunnels", "IPIP-FOU", "README.md"),
            os.path.join("tunnels", "TCP-TUN", "tcptun.sh"),
            os.path.join("tunnels", "TCP-TUN", "tcptun.c"),
            os.path.join("tunnels", "TCP-TUN", "README.md"),
        ]
        for rel in expected:
            full = os.path.join(REPO_ROOT, rel)
            self.assertTrue(os.path.isfile(full), f"Missing standalone tunnel file: {rel}")

        for script_rel in (
            os.path.join("tunnels", "ESP-Direct", "esp-tunnel.sh"),
            os.path.join("tunnels", "GRE-FOU", "fou.sh"),
            os.path.join("tunnels", "IPIP-FOU", "ipip-fou.sh"),
            os.path.join("tunnels", "TCP-TUN", "tcptun.sh"),
        ):
            with open(os.path.join(REPO_ROOT, script_rel), "rb") as f:
                raw = f.read()
            self.assertNotIn(b"\r\n", raw, f"{script_rel} must use LF line endings only")
            txt = raw.decode("utf-8")
            self.assertIn("--non-interactive", txt)
            self.assertIn("--action", txt)
            self.assertIn("--json", txt)
            self.assertIn("main_menu", txt)
            self.assertIn("systemctl reset-failed", txt)

        with open(os.path.join(REPO_ROOT, "tunnels", "ESP-Direct", "esp-tunnel.sh"), "r", encoding="utf-8") as ef:
            esp_txt = ef.read()
        self.assertIn('ip link del dev "esp${id}"', esp_txt)
        self.assertIn('nft delete table ip "esp_dsr_${id}"', esp_txt)
        self.assertIn("--encap", esp_txt)
        self.assertIn("encap = ${encap_mode}", esp_txt)
        self.assertIn('ethtool -K "\\${TUN_IF}" tso off gso off gro off', esp_txt)
        self.assertIn('ids=("${CLI_ID}")', esp_txt)
        with open(os.path.join(REPO_ROOT, "tunnels", "TCP-TUN", "tcptun.sh"), "r", encoding="utf-8") as tf:
            tcp_txt = tf.read()
        self.assertIn("tcptun${TUN_ID}-up.sh", tcp_txt)

        with open(os.path.join(REPO_ROOT, "xforwarder.sh"), "r", encoding="utf-8") as xf:
            xf_txt = xf.read()
        self.assertIn("$script_dir/tunnels", xf_txt)


class TestSshNodesSubsystem(unittest.TestCase):
    """Tests validation, encrypted fallback secrets, hardware profiling, and key enrollment."""

    def test_node_payload_validation(self):
        ok, err, _ = ssh_nodes.validate_node_payload({"label": "DE", "host": "-bad", "username": "root", "auth_mode": "password", "password": "pw"})
        self.assertFalse(ok)
        self.assertIn("host", err.lower())

        ok, err, _ = ssh_nodes.validate_node_payload({"label": "DE", "host": "203.0.113.10", "port": True, "username": "root", "auth_mode": "password", "password": "pw"})
        self.assertFalse(ok)

        ok, err, _ = ssh_nodes.validate_node_payload({"label": "DE", "host": "203.0.113.10", "port": 2222, "username": "root", "auth_mode": "password"})
        self.assertFalse(ok)

        ok, err, clean = ssh_nodes.validate_node_payload({"label": "DE Exit", "host": "203.0.113.10", "port": "2222", "username": "ubuntu", "auth_mode": "password", "password": "secret"})
        self.assertTrue(ok, err)
        self.assertEqual(clean["port"], 2222)
        self.assertEqual(clean["username"], "ubuntu")

    def test_secret_encryption_roundtrip_and_tamper_rejection(self):
        key = b"\x11" * 32
        token = ssh_nodes.encrypt_node_secret("SuperSecretSSH!123", key_bytes=key)
        self.assertTrue(token.startswith("v1$"))
        self.assertNotIn("SuperSecretSSH", token)
        self.assertEqual(ssh_nodes.decrypt_node_secret(token, key_bytes=key), "SuperSecretSSH!123")

        tampered = token[:-2] + ("00" if token[-2:] != "00" else "ff")
        with self.assertRaises(ValueError):
            ssh_nodes.decrypt_node_secret(tampered, key_bytes=key)

    def test_probe_output_parsing_and_capabilities(self):
        sample_low_ovz = "\n".join([
            "HOSTNAME=de-ovz",
            "OS_PRETTY=Ubuntu 22.04 LTS",
            "KERNEL=5.15.0",
            "ARCH=x86_64",
            "VIRT=openvz",
            "CPU_CORES=1",
            "RAM_MB=512",
            "WAN_IFACE=venet0",
            "WAN_MTU=1492",
            "WAN_IPS=198.51.100.10",
            "RX_QUEUES=1",
            "TX_QUEUES=1",
            "NIC_DRIVER=venet",
            "BBR_AVAIL=0",
            "HAS_NFT=1",
            "HAS_SWANCTL=0",
            "HAS_GCC=1",
            "HAS_ETHTOOL=0",
            "MOD_XFRM=0",
            "MOD_GRE=0",
            "MOD_IPIP=0",
            "MOD_FOU=0",
            "HAS_TUN=1",
            "IPV6_DISABLED=1",
            "IS_ROOT=1",
        ])
        prof = ssh_nodes.parse_probe_output(sample_low_ovz)
        self.assertEqual(prof["mem_tier"], "low")
        self.assertEqual(prof["wan_mtu"], 1492)
        self.assertTrue(prof["is_container"])
        self.assertEqual(prof["capabilities"]["esp_direct"], "unsupported")
        self.assertEqual(prof["capabilities"]["gre_fou"], "unsupported")
        self.assertEqual(prof["capabilities"]["tcp_tun"], "ready")

    def test_connect_and_enroll_node_purges_password_and_redacts(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_path = os.path.join(tmpdir, "nodes.json")
            ssh_dir = os.path.join(tmpdir, "ssh")
            os.makedirs(ssh_dir, exist_ok=True)
            with open(os.path.join(ssh_dir, "id_ed25519"), "w", encoding="utf-8") as f:
                f.write("MOCK_PRIV")
            with open(os.path.join(ssh_dir, "id_ed25519.pub"), "w", encoding="utf-8") as f:
                f.write("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMock xforwarder-panel")

            probe_out = "HOSTNAME=kharej-1\nOS_PRETTY=Debian 12\nKERNEL=6.1.0\nARCH=x86_64\nVIRT=kvm\nCPU_CORES=2\nRAM_MB=2048\nWAN_IFACE=eth0\nWAN_MTU=1500\nWAN_IPS=203.0.113.50\nMOD_XFRM=1\nMOD_GRE=1\nMOD_IPIP=1\nMOD_FOU=1\nHAS_TUN=1\nHAS_NFT=1\nHAS_SWANCTL=1\nHAS_GCC=1\nIS_ROOT=1\n"

            def fake_runner(args, **kwargs):
                cmd_str = " ".join(args)
                if "xfwd_key_ok" in cmd_str:
                    return SimpleNamespace(returncode=0, stdout="xfwd_key_ok\n", stderr="")
                if "authorized_keys" in cmd_str:
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                return SimpleNamespace(returncode=0, stdout=probe_out, stderr="")

            with patch("core.ssh_nodes.shutil.which", return_value="/usr/bin/ssh"):
                ok, err, res = ssh_nodes.connect_and_enroll_node(
                    {
                        "label": "Germany Exit",
                        "host": "203.0.113.50",
                        "port": 22,
                        "username": "root",
                        "auth_mode": "password",
                        "password": "TempRootPassword99",
                        "keep_password": False,
                    },
                    nodes_path_override=nodes_path,
                    ssh_dir_override=ssh_dir,
                    runner=fake_runner,
                )
            self.assertTrue(ok, err)
            node = res["node"]
            self.assertTrue(node["key_enrolled"])
            self.assertFalse(node["has_saved_password"])
            self.assertNotIn("enc_password", node)

            # Verify stored JSON also purged password
            stored = ssh_nodes.load_nodes_store(nodes_path)
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0]["enc_password"], "")

            # Primary cannot be deleted
            ok_del, err_del = ssh_nodes.delete_node_record("primary", nodes_path_override=nodes_path)
            self.assertFalse(ok_del)
            self.assertIn("Primary", err_del)

    def test_ssh_error_classification_and_update_resets_key_on_host_change(self):
        self.assertEqual(ssh_nodes._classify_ssh_error("REMOTE HOST IDENTIFICATION HAS CHANGED", 255)[0], "host_key_mismatch")
        self.assertEqual(ssh_nodes._classify_ssh_error("Permission denied (publickey,password).", 255)[0], "auth_failed")
        self.assertEqual(ssh_nodes._classify_ssh_error("ssh: connect to host x port 22: Connection refused", 255)[0], "connection_refused")
        self.assertEqual(ssh_nodes._classify_ssh_error("Operation timed out", 255)[0], "timeout")

        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_path = os.path.join(tmpdir, "nodes.json")
            ssh_dir = os.path.join(tmpdir, "ssh")
            os.makedirs(ssh_dir, exist_ok=True)
            ssh_nodes.save_nodes_store([{
                "id": "node-1", "label": "Old", "host": "203.0.113.10", "port": 22,
                "username": "root", "key_enrolled": True, "auth_mode": "enrolled_key",
                "keep_password": False, "enc_password": "bad_corrupt_token",
            }], path_override=nodes_path)

            # Corrupt secret token on fallback auth returns clean secret_corrupt error
            with patch("core.ssh_nodes.shutil.which", return_value="/usr/bin/ssh"):
                res_sync = ssh_nodes.sync_directory_to_node(
                    "node-1", tmpdir, "/opt/xforwarder-tunnels/IPIP-FOU",
                    nodes_path_override=nodes_path, ssh_dir_override=ssh_dir,
                )
            self.assertFalse(res_sync["ok"])
            self.assertEqual(res_sync["code"], "secret_corrupt")

            # Changing host invalidates key_enrolled cleanly
            ok_u, err_u, updated = ssh_nodes.update_node_record(
                "node-1", {"host": "203.0.113.99", "label": "Reinstalled"},
                nodes_path_override=nodes_path, ssh_dir_override=ssh_dir,
            )
            self.assertTrue(ok_u, err_u)
            self.assertFalse(updated["key_enrolled"])
            self.assertEqual(updated["label"], "Reinstalled")


class TestTunnelManagerAndDiscovery(unittest.TestCase):
    """Tests hardware-aware tuning, pre-existing CLI discovery pairing, rollback, and diagnostics."""

    def test_recommend_params_adapts_to_bottleneck_hardware(self):
        iran_node = {
            "id": "primary",
            "host": "198.51.100.10",
            "profile": {
                "ram_mb": 4096,
                "cpu_cores": 4,
                "wan_mtu": 1500,
                "wan_ips": ["198.51.100.10"],
                "wan_iface": "eth0",
                "virt": "kvm",
                "capabilities": {"ipip_fou": "ready", "gre_fou": "ready", "esp_direct": "ready", "tcp_tun": "ready"},
            },
        }
        weak_kharej = {
            "id": "node-weak",
            "host": "203.0.113.20",
            "profile": {
                "ram_mb": 512,
                "cpu_cores": 1,
                "wan_mtu": 1492,
                "wan_ips": ["203.0.113.20"],
                "wan_iface": "ens3",
                "virt": "kvm",
                "capabilities": {"ipip_fou": "ready", "gre_fou": "ready", "esp_direct": "ready", "tcp_tun": "needs_packages"},
            },
        }
        existing = [
            {"node_id": "primary", "protocol": "tcp_tun", "id": 1, "port": 4433, "subnet_prefix": "10.88.1"},
        ]
        rec = tunnel_manager.recommend_tunnel_params("tcp_tun", iran_node, weak_kharej, existing_endpoints=existing)
        self.assertEqual(rec["tunnel_id"], 2)
        self.assertEqual(rec["subnet_prefix"], "10.88.2")
        self.assertNotEqual(rec["port"], 4433)
        # Low-RAM/1-CPU scaling + low WAN MTU clamping
        self.assertEqual(rec["streams"], 4)
        self.assertEqual(rec["race"], 1)
        self.assertLessEqual(rec["mtu"], 1420)
        self.assertTrue(any("Low-RAM" in w for w in rec["warnings"]))
        self.assertTrue(any("MTU" in w for w in rec["warnings"]))

    def test_discovery_pairs_preexisting_cli_tunnels(self):
        iran_eps = tunnel_manager.parse_node_tunnels_output(
            json.dumps([{
                "id": 3, "protocol": "ipip_fou", "ifname": "ipip3", "role": "iran",
                "local_real": "198.51.100.10", "remote_real": "203.0.113.20",
                "local_tun": "10.81.3.1/30", "remote_tun": "10.81.3.2",
                "mtu": 1400, "port": 1194, "status": "active", "link_up": True,
            }]),
            "primary", "Primary Server",
        )
        kharej_eps = tunnel_manager.parse_node_tunnels_output(
            json.dumps([{
                "id": 3, "protocol": "ipip_fou", "ifname": "ipip3", "role": "kharej",
                "local_real": "203.0.113.20", "remote_real": "198.51.100.10",
                "local_tun": "10.81.3.2/30", "remote_tun": "10.81.3.1",
                "mtu": 1400, "port": 1194, "status": "active", "link_up": True,
            }]),
            "node-de", "Germany Exit",
        )
        nodes_map = {
            "primary": {"id": "primary", "host": "198.51.100.10", "profile": {"wan_ips": ["198.51.100.10"]}},
            "node-de": {"id": "node-de", "host": "203.0.113.20", "profile": {"wan_ips": ["203.0.113.20"]}},
        }
        pairs = tunnel_manager.pair_discovered_tunnels(iran_eps + kharej_eps, managed_records=[], nodes_by_id=nodes_map)
        self.assertEqual(len(pairs), 1)
        p = pairs[0]
        self.assertTrue(p["paired"])
        self.assertEqual(p["source"], "discovered")
        self.assertEqual(p["status"], "up")
        self.assertEqual(p["iran"]["ifname"], "ipip3")
        self.assertEqual(p["kharej"]["ifname"], "ipip3")

    def test_tcptun_discovery_without_conf_via_systemd_unit(self):
        from core import tunnel_discovery
        with tempfile.TemporaryDirectory() as tmpdir:
            unit_dir = os.path.join(tmpdir, "systemd")
            bin_dir = os.path.join(tmpdir, "bin")
            os.makedirs(unit_dir, exist_ok=True)
            os.makedirs(bin_dir, exist_ok=True)

            esp_up = os.path.join(bin_dir, "esp10-up.sh")
            with open(esp_up, "w", encoding="utf-8") as f:
                f.write("ROLE=iran\nLOCAL_REAL=198.51.100.10\nREMOTE_REAL=203.0.113.20\nLOCAL_TUN=10.87.10.1/30\nTUN_MTU=1400\n")

            tcp_unit = os.path.join(unit_dir, "tcptun-tunnel-10.service")
            with open(tcp_unit, "w", encoding="utf-8") as f:
                f.write(
                    "[Service]\n"
                    "ExecStart=/usr/local/bin/tcptun --mode client --ifname tcptun10 --port 4433 "
                    "--streams 8 --race 2 --race-small 3 --psk sec --remote 203.0.113.99\n"
                    "ExecStartPost=/bin/bash -c 'ip link set dev tcptun10 mtu 1380 up && ip addr replace 10.88.10.1/30 dev tcptun10'\n"
                )

            script = tunnel_discovery._NODE_DISCOVERY_SCRIPT
            py_body = script.split("python3 - <<'PY' 2>/dev/null || true\n", 1)[1].rsplit("\nPY", 1)[0]
            py_body = (
                py_body
                .replace("/usr/local/bin/esp*-up.sh", os.path.join(bin_dir, "esp*-up.sh").replace("\\", "/"))
                .replace("/etc/systemd/system/tcptun-tunnel-*.service", os.path.join(unit_dir, "tcptun-tunnel-*.service").replace("\\", "/"))
                .replace("/etc/tcptun/tcptun-*.conf", os.path.join(tmpdir, "none", "tcptun-*.conf").replace("\\", "/"))
                .replace("/usr/local/bin/gre*-up.sh", os.path.join(tmpdir, "none", "gre*-up.sh").replace("\\", "/"))
                .replace("/usr/local/bin/ipip*-up.sh", os.path.join(tmpdir, "none", "ipip*-up.sh").replace("\\", "/"))
                .replace("/lib/systemd/system/tcptun-tunnel-*.service", os.path.join(tmpdir, "none", "a*.service").replace("\\", "/"))
                .replace("/usr/lib/systemd/system/tcptun-tunnel-*.service", os.path.join(tmpdir, "none", "b*.service").replace("\\", "/"))
                .replace("/etc/systemd/system/tcptun-*.service", os.path.join(tmpdir, "none", "c*.service").replace("\\", "/"))
                .replace("/etc/systemd/system/tcptun[0-9]*.service", os.path.join(tmpdir, "none", "d*.service").replace("\\", "/"))
                .replace("/sys/class/net/tcptun*", os.path.join(tmpdir, "none", "tcptun*").replace("\\", "/"))
            )

            def fake_subproc_run(args, capture_output=True, text=True, timeout=2):
                cmd_s = " ".join(args)
                if "is-active" in cmd_s:
                    return SimpleNamespace(returncode=0, stdout="active\n", stderr="")
                if "link" in cmd_s and "show" in cmd_s:
                    return SimpleNamespace(returncode=0, stdout=json.dumps([{"flags": ["UP"], "operstate": "UNKNOWN", "mtu": 1380}]), stderr="")
                if "addr" in cmd_s and "show" in cmd_s:
                    return SimpleNamespace(returncode=0, stdout=json.dumps([{"addr_info": [{"family": "inet", "local": "10.88.10.1", "prefixlen": 30}]}]), stderr="")
                if "route" in cmd_s and "1.1.1.1" in cmd_s:
                    return SimpleNamespace(returncode=0, stdout="1.1.1.1 via 198.51.100.1 dev eth0 src 198.51.100.10\n", stderr="")
                return SimpleNamespace(returncode=1, stdout="", stderr="")

            import io, contextlib
            buf = io.StringIO()
            with patch("subprocess.run", side_effect=fake_subproc_run), contextlib.redirect_stdout(buf):
                exec(compile(py_body, "<discovery>", "exec"), {"__builtins__": __builtins__})
            parsed = tunnel_discovery.parse_node_tunnels_output(buf.getvalue(), "primary", "Primary")
            by_proto = {item["protocol"]: item for item in parsed}
            self.assertIn("esp_direct", by_proto)
            self.assertIn("tcp_tun", by_proto)
            tcp_ep = by_proto["tcp_tun"]
            self.assertEqual(tcp_ep["id"], 10)
            self.assertEqual(tcp_ep["ifname"], "tcptun10")
            self.assertEqual(tcp_ep["role"], "iran")
            self.assertEqual(tcp_ep["local_real"], "198.51.100.10")
            self.assertEqual(tcp_ep["remote_real"], "203.0.113.99")
            self.assertEqual(tcp_ep["local_tun"], "10.88.10.1/30")
            self.assertEqual(tcp_ep["remote_tun"], "10.88.10.2")
            self.assertEqual(tcp_ep["port"], 4433)
            self.assertEqual(tcp_ep["mtu"], 1380)
            self.assertTrue(tcp_ep["link_up"])

    def test_deploy_rolls_back_kharej_on_iran_failure(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_path = os.path.join(tmpdir, "nodes.json")
            tunnels_path = os.path.join(tmpdir, "tunnels.json")
            ssh_dir = os.path.join(tmpdir, "ssh")
            os.makedirs(ssh_dir, exist_ok=True)
            with open(os.path.join(ssh_dir, "id_ed25519"), "w", encoding="utf-8") as f:
                f.write("MOCK_KEY")
            ssh_nodes.save_nodes_store([
                {"id": "node-kh", "label": "KH", "host": "203.0.113.20", "port": 22, "username": "root", "key_enrolled": True}
            ], path_override=nodes_path)

            commands_seen = []

            def fake_runner(args, **kwargs):
                cmd = " ".join(args)
                commands_seen.append(cmd)
                if "--action install" in cmd and "--role iran" in cmd:
                    return SimpleNamespace(returncode=1, stdout="", stderr="Iran modprobe failed")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with patch("core.ssh_nodes.shutil.which", return_value="/usr/bin/ssh"):
                ok_cfg, err_cfg, cfg = tunnel_manager.validate_create_tunnel_payload({
                    "protocol": "ipip_fou",
                    "iran_node_id": "primary",
                    "kharej_node_id": "node-kh",
                    "tunnel_id": 5,
                    "iran_public_ip": "198.51.100.10",
                    "kharej_public_ip": "203.0.113.20",
                    "subnet_prefix": "10.81.5",
                    "mtu": 1400,
                    "port": 1194,
                })
                self.assertTrue(ok_cfg, err_cfg)
                ok_dep, err_dep, res_dep = tunnel_manager.deploy_tunnel_pair_sync(
                    cfg,
                    nodes_path_override=nodes_path,
                    tunnels_path_override=tunnels_path,
                    ssh_dir_override=ssh_dir,
                    runner=fake_runner,
                )

            self.assertFalse(ok_dep)
            self.assertTrue(res_dep.get("rolled_back"))
            self.assertIn("rolled back", err_dep.lower())
            self.assertTrue(any("--action uninstall" in c for c in commands_seen))
            self.assertEqual(tunnel_manager.load_managed_tunnels(tunnels_path), [])

    def test_end_to_end_diagnostics_parses_pmtu_and_ping(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_path = os.path.join(tmpdir, "nodes.json")
            ssh_dir = os.path.join(tmpdir, "ssh")
            os.makedirs(ssh_dir, exist_ok=True)
            with open(os.path.join(ssh_dir, "id_ed25519"), "w", encoding="utf-8") as f:
                f.write("MOCK_KEY")
            ssh_nodes.save_nodes_store([
                {"id": "node-kh", "label": "KH", "host": "203.0.113.20", "port": 22, "username": "root", "key_enrolled": True}
            ], path_override=nodes_path)

            ok_out = (
                "SVC=active\nLINK=1\nFOU_UP=1\nPMTU_OK=0\n"
                "---PING---\n"
                "6 packets transmitted, 6 received, 0% packet loss, time 1005ms\n"
                "rtt min/avg/max/mdev = 41.200/42.500/44.100/0.950 ms\n"
            )

            def fake_runner(args, **kwargs):
                return SimpleNamespace(returncode=0, stdout=ok_out, stderr="")

            with patch("core.ssh_nodes.shutil.which", return_value="/usr/bin/ssh"):
                res = tunnel_manager.test_tunnel_end_to_end(
                    {
                        "protocol": "ipip_fou",
                        "iran": {"node_id": "primary", "id": 1, "ifname": "ipip1", "remote_tun": "10.81.1.2", "mtu": 1400, "port": 1194},
                        "kharej": {"node_id": "node-kh", "id": 1, "ifname": "ipip1", "remote_tun": "10.81.1.1", "mtu": 1400, "port": 1194},
                    },
                    nodes_path_override=nodes_path,
                    ssh_dir_override=ssh_dir,
                    runner=fake_runner,
                )
            self.assertTrue(res["ok"])
            self.assertTrue(res["healthy"])
            self.assertEqual(res["checks"][0]["latency_ms"], 42.5)
            self.assertFalse(res["checks"][0]["pmtu_ok"])
            self.assertTrue(any("MTU" in d for d in res["diagnosis"]))

    def test_validation_edge_cases_duplicate_jobs_and_tcp_estab_probe(self):
        # Boolean tunnel_id, identical IPs, bad ESP PSK, out-of-range MTU
        self.assertFalse(tunnel_manager.validate_create_tunnel_payload({
            "protocol": "ipip_fou", "iran_node_id": "primary", "kharej_node_id": "n2",
            "tunnel_id": True, "iran_public_ip": "198.51.100.1", "kharej_public_ip": "203.0.113.2",
        })[0])
        self.assertFalse(tunnel_manager.validate_create_tunnel_payload({
            "protocol": "ipip_fou", "iran_node_id": "primary", "kharej_node_id": "n2",
            "tunnel_id": 1, "iran_public_ip": "198.51.100.1", "kharej_public_ip": "198.51.100.1",
        })[0])
        self.assertFalse(tunnel_manager.validate_create_tunnel_payload({
            "protocol": "esp_direct", "iran_node_id": "primary", "kharej_node_id": "n2",
            "tunnel_id": 1, "iran_public_ip": "198.51.100.1", "kharej_public_ip": "203.0.113.2",
            "psk": "short-psk",
        })[0])
        ok_esp, err_esp, clean_esp = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "esp_direct", "iran_node_id": "primary", "kharej_node_id": "n2",
            "tunnel_id": 8, "iran_public_ip": "198.51.100.1", "kharej_public_ip": "203.0.113.2",
        })
        self.assertTrue(ok_esp, err_esp)
        self.assertEqual(clean_esp["encap"], "no")
        esp_cmd = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/ESP-Direct/esp-tunnel.sh", "iran", clean_esp)
        self.assertIn("--encap no", esp_cmd)
        self.assertFalse(tunnel_manager.validate_create_tunnel_payload({
            "protocol": "tcp_tun", "iran_node_id": "primary", "kharej_node_id": "n2",
            "tunnel_id": 1, "iran_public_ip": "198.51.100.1", "kharej_public_ip": "203.0.113.2",
            "streams": 99,
        })[0])

        # Invalid numeric id/mtu in test_tunnel_end_to_end returns clean error instead of ValueError
        bad_test = tunnel_manager.test_tunnel_end_to_end({
            "protocol": "tcp_tun",
            "iran": {"node_id": "primary", "id": "not-an-int", "mtu": 1400, "port": 4433},
        })
        self.assertFalse(bad_test["ok"])

        # Verify tcp_tun diagnostic script uses exact ss established filter and awk FOU filter
        cmds_captured = []

        def fake_tcp_runner(args, **kwargs):
            cmds_captured.append(" ".join(args))
            return SimpleNamespace(returncode=0, stdout="SVC=active\nLINK=1\nTCP_ESTAB=1\nPMTU_OK=1\n---PING---\n6 packets transmitted, 6 received, 0% packet loss\nrtt min/avg/max/mdev = 10/12/15/1 ms\n", stderr="")

        with patch("core.ssh_nodes.shutil.which", return_value="/usr/bin/ssh"):
            tcp_res = tunnel_manager.test_tunnel_end_to_end(
                {"protocol": "tcp_tun", "iran": {"node_id": "primary", "id": 10, "ifname": "tcptun10", "remote_tun": "10.88.10.2", "mtu": 1400, "port": 4433}},
                runner=fake_tcp_runner,
            )
        self.assertTrue(tcp_res["healthy"])
        self.assertIn("ss -Htn state established", cmds_captured[0])

        # Duplicate active job guard
        with tunnel_manager._JOBS_LOCK:
            tunnel_manager._JOBS["job-existing"] = {
                "job_id": "job-existing",
                "sig": ("ipip_fou", 7, "primary", "node-kh"),
                "status": "running",
                "created_at": 9999999999.0,
                "logs": [],
            }
        try:
            ok_dup, err_dup, _ = tunnel_manager.start_create_tunnel_job({
                "protocol": "ipip_fou", "iran_node_id": "primary", "kharej_node_id": "node-kh",
                "tunnel_id": 7, "iran_public_ip": "198.51.100.1", "kharej_public_ip": "203.0.113.2",
            })
            self.assertFalse(ok_dup)
            self.assertIn("already running", err_dup.lower())
        finally:
            with tunnel_manager._JOBS_LOCK:
                tunnel_manager._JOBS.pop("job-existing", None)


class TestTunnelsRestApiAndOpenApi(unittest.TestCase):
    """Tests REST API v1 endpoints, admin/write scopes, and OpenAPI schema coverage."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.cfg_path = os.path.join(cls.tmpdir.name, "config.json")
        cls.read_key, rec_read = auth.generate_api_key("read-key", "read")
        cls.write_key, rec_write = auth.generate_api_key("write-key", "write")
        cls.admin_key, rec_admin = auth.generate_api_key("admin-key", "admin")

        cfg, _ = config_manager.migrate_and_normalize_config({
            "web": {
                "port": 8090,
                "secret_path": "",
                "auth": {"username": "admin", "password_hash": auth.hash_password("TestPass123!")},
                "api_keys": [rec_read, rec_write, rec_admin],
            },
            "rules": [],
        })
        cls.cfg = cfg
        with open(cls.cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)

        def _load_test_cfg():
            with open(cls.cfg_path, "r", encoding="utf-8") as f:
                return json.load(f)

        class DummyServer:
            is_ssl = False

        cls.orig_load = web_server.load_config
        web_server.load_config = _load_test_cfg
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

    def _req(self, method, path, api_key, body=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"X-API-Key": api_key}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_nodes_scope_and_v1_endpoints(self):
        # write key must get 403 on admin-only /api/v1/nodes/test
        code, body = self._req("POST", "/api/v1/nodes/test", self.write_key, {"host": "203.0.113.10"})
        self.assertEqual(code, 403)
        self.assertFalse(body["ok"])

        # read key can list nodes (primary only, no secrets)
        with patch("core.web_server.list_all_nodes", return_value=[{"id": "primary", "label": "Primary", "is_primary": True}]):
            code, body = self._req("GET", "/api/v1/nodes?probe=0", self.read_key)
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["nodes"][0]["id"], "primary")

        # read key can fetch /api/v1/tunnels
        with patch("core.web_server.discover_all_tunnels", return_value={"ok": True, "nodes": [], "tunnels": [], "node_errors": {}}):
            code, body = self._req("GET", "/api/v1/tunnels", self.read_key)
        self.assertEqual(code, 200)
        self.assertIn("ipip_fou", body["protocols"])
        self.assertIn("xhttp_split", body["protocols"])

        # read key can build xhttp-split client profile URI & Xray JSON
        code, link_body = self._req("POST", "/api/v1/tunnels/xhttp-link", self.read_key, {
            "uuid": "11111111-2222-3333-4444-555555555555",
            "upload_domain": "up.example.org",
            "public_port": 443,
            "download_domain": "down.example.org",
            "download_tls_name": "tls.example.org",
            "route_path": "/xhttp",
            "remark": "SplitTest",
        })
        self.assertEqual(code, 200)
        self.assertTrue(link_body["ok"])
        self.assertIn("up.example.org:443", link_body["uri"])
        code_bad, body_bad = self._req("POST", "/api/v1/tunnels/xhttp-link", self.read_key, {"uuid": "bad", "upload_domain": "up.example.org"})
        self.assertEqual(code_bad, 400)
        self.assertFalse(body_bad["ok"])

        # OpenAPI spec documents new routes
        spec = openapi_spec.build_openapi_spec(version="1.13.0")
        self.assertIn("/api/nodes", spec["paths"])
        self.assertIn("/api/nodes/{id}/test-ssh", spec["paths"])
        self.assertIn("/api/tunnels", spec["paths"])
        self.assertIn("/api/tunnels/test", spec["paths"])
        self.assertIn("/api/tunnels/xhttp-link", spec["paths"])

        # write key cannot trigger /api/v1/nodes/{id}/test-ssh (requires admin)
        code, body = self._req("POST", "/api/v1/nodes/node-1/test-ssh", self.write_key, {})
        self.assertEqual(code, 403)

        # admin key can test live SSH connectivity via /api/v1/nodes/{id}/test-ssh (online, offline, 404)
        with patch("core.web_server.test_registered_node_ssh", return_value=(
            True, "", {"id": "node-1", "label": "S3", "status": "online", "host": "198.51.100.30", "port": 22},
            {"ok": True, "node_id": "node-1", "latency_ms": 42.5, "via_proxy": False, "has_root": True, "status": "online", "error": ""},
        )):
            code, body = self._req("POST", "/api/v1/nodes/node-1/test-ssh", self.admin_key, {})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["ssh_test"]["latency_ms"], 42.5)
        self.assertTrue(body["ssh_test"]["has_root"])

        with patch("core.web_server.test_registered_node_ssh", return_value=(
            False, "Connection refused", {"id": "node-1", "label": "S3", "status": "offline", "last_error": "Connection refused"},
            {"ok": False, "node_id": "node-1", "latency_ms": 200.1, "via_proxy": False, "has_root": False, "status": "offline", "error": "Connection refused"},
        )):
            code, body = self._req("POST", "/api/v1/nodes/node-1/test-ssh", self.admin_key, {})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"], "Connection refused")
        self.assertFalse(body["ssh_test"]["ok"])

        with patch("core.web_server.test_registered_node_ssh", return_value=(False, "Node not found", {}, {"ok": False, "error": "Node not found"})):
            code, body = self._req("POST", "/api/v1/nodes/missing-node/test-ssh", self.admin_key, {})
        self.assertEqual(code, 404)

        # write key gets 400 on invalid /api/v1/tunnels payload and 404 on unknown job
        code, body = self._req("POST", "/api/v1/tunnels", self.write_key, {"protocol": "bad_proto"})
        self.assertEqual(code, 400)
        code, body = self._req("GET", "/api/v1/tunnels/jobs/job-missing", self.read_key)
        self.assertEqual(code, 404)

        # admin key can invoke /api/v1/nodes/test and delete
        with patch("core.web_server.test_ssh_credentials_and_profile", return_value={"ok": True, "profile": {"cpu_cores": 2}}):
            code, body = self._req("POST", "/api/v1/nodes/test", self.admin_key, {"label": "DE", "host": "203.0.113.10", "password": "pw"})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])

        with patch("core.web_server.delete_node_record", return_value=(False, "Primary panel host node cannot be deleted")):
            code, body = self._req("DELETE", "/api/v1/nodes/primary", self.admin_key)
        self.assertEqual(code, 400)

    def test_canvas_topology_kharej_primary_placement(self):
        import shutil
        import subprocess
        from pathlib import Path

        canvas_path = Path(__file__).resolve().parent.parent / "web" / "js" / "modules" / "tunnels_canvas.js"
        content = canvas_path.read_text(encoding="utf-8")
        self.assertIn("export function buildCanvasTopology", content)
        self.assertIn("const showInPort = columnKind === \"exit\";", content)
        self.assertIn("const showOutPort = columnKind === \"source\";", content)

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("Node.js not available for ES module execution test")

        js_script = (
            "globalThis.window = { addEventListener: () => {}, location: { search: '' } };"
            "globalThis.document = { addEventListener: () => {}, documentElement: { setAttribute: () => {} }, getElementById: () => null, querySelectorAll: () => [] };"
            "globalThis.localStorage = { getItem: () => null, setItem: () => {} };"
            f"import({json.dumps(canvas_path.as_uri())}).then(m => {{"
            "  const khOnly = m.buildCanvasTopology("
            "    [{ id: 'primary', is_primary: true, role_hint: 'iran', host: '191.40.4.93' }],"
            "    [{ pair_id: 'esp_direct:primary:7', protocol: 'esp_direct', status: 'up', iran: null, kharej: { node_id: 'primary', remote_real: '109.122.251.101', remote_tun: '10.87.7.1' } }]"
            "  );"
            "  const bothRoles = m.buildCanvasTopology("
            "    [{ id: 'primary', is_primary: true, role_hint: 'iran', host: '191.40.4.93' }, { id: 'n2', is_primary: false, role_hint: 'auto', host: '203.0.113.5' }],"
            "    ["
            "      { pair_id: 'esp_direct:primary:7', protocol: 'esp_direct', status: 'up', iran: null, kharej: { node_id: 'primary', remote_real: '109.122.251.101', remote_tun: '10.87.7.1' } },"
            "      { pair_id: 'ipip_fou:primary:1->n2:1', protocol: 'ipip_fou', status: 'up', iran: { node_id: 'primary' }, kharej: { node_id: 'n2' } }"
            "    ]"
            "  );"
            "  console.log(JSON.stringify({"
            "    khOnly: { sources: khOnly.sources.map(n=>n.id), exits: khOnly.exits.map(n=>n.id), unregSources: khOnly.unregSources.map(u=>u.host), dst: khOnly.edges[0]?.dstDomId },"
            "    bothRoles: { sources: bothRoles.sources.map(n=>n.id), exits: bothRoles.exits.map(n=>n.id) }"
            "  }));"
            "});"
        )
        proc = subprocess.run([node_bin, "--input-type=module", "-e", js_script], capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["khOnly"]["sources"], [])
        self.assertEqual(out["khOnly"]["exits"], ["primary"])
        self.assertEqual(out["khOnly"]["unregSources"], ["109.122.251.101"])
        self.assertEqual(out["khOnly"]["dst"], "node:primary")
        self.assertEqual(out["bothRoles"]["sources"], ["primary"])
        # n2 connects to the top registered tunnel, primary connects to the bottom unlinked tunnel (0 wire crossings)
        self.assertEqual(out["bothRoles"]["exits"], ["n2", "primary"])

    def test_tunnels_canvas_zero_crossing_ordering(self):
        """Verifies crossing-free 3-column canvas ordering (natural tunnel order, aligned exits, disconnected nodes last)."""
        import shutil
        import subprocess
        from pathlib import Path

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("Node.js not available for ES module execution test")

        canvas_path = Path(__file__).resolve().parent.parent / "web" / "js" / "modules" / "tunnels_canvas.js"
        js_script = (
            "globalThis.window = { addEventListener: () => {}, location: { search: '' } };"
            "globalThis.document = { addEventListener: () => {}, documentElement: { setAttribute: () => {} }, getElementById: () => null, querySelectorAll: () => [] };"
            "globalThis.localStorage = { getItem: () => null, setItem: () => {} };"
            f"import({json.dumps(canvas_path.as_uri())}).then(m => {{"
            "  const assert = (a, b) => { if (a !== b) throw new Error(`Expected ${b}, got ${a}`); };"
            "  const countCrossings = (edges, leftOrder, rightOrder) => {"
            "    let c = 0;"
            "    for (let i = 0; i < edges.length; i++) {"
            "      for (let j = i + 1; j < edges.length; j++) {"
            "        const li = leftOrder.indexOf(edges[i].left), lj = leftOrder.indexOf(edges[j].left);"
            "        const ri = rightOrder.indexOf(edges[i].right), rj = rightOrder.indexOf(edges[j].right);"
            "        if ((li - lj) * (ri - rj) < 0) c++;"
            "      }"
            "    }"
            "    return c;"
            "  };"
            "  const nodes = ["
            "    { id: 'primary', is_primary: true, label: 'Primary Server', host: '79.175.189.52' },"
            "    { id: 'nube1', label: 'Nube1', host: '191.40.4.93' },"
            "    { id: 'nube2', label: 'Nube2', host: '216.236.30.109' },"
            "    { id: 'nube3', label: 'Nube3', host: '64.118.156.49' },"
            "    { id: 'nube4', label: 'Nube4', host: '191.40.4.154' },"
            "    { id: 'alex4', label: 'AlexSW4', host: '132.243.161.53' },"
            "    { id: 'alex5', label: 'AlexSW5', host: '143.246.202.2' },"
            "  ];"
            "  const tunnels = ["
            "    { pair_id: 'esp:10', protocol: 'esp_direct', label: 'ESP-Direct (XFRM) #10', status: 'up', iran: { node_id: 'primary', ifname: 'esp10' }, kharej: { node_id: 'nube3' } },"
            "    { pair_id: 'esp:12', protocol: 'esp_direct', label: 'ESP-Direct (XFRM) #12', status: 'up', iran: { node_id: 'primary', ifname: 'esp12' }, kharej: { node_id: 'alex4' } },"
            "    { pair_id: 'esp:13', protocol: 'esp_direct', label: 'ESP-Direct (XFRM) #13', status: 'up', iran: { node_id: 'primary', ifname: 'esp13' }, kharej: { node_id: 'nube2' } },"
            "    { pair_id: 'esp:9', protocol: 'esp_direct', label: 'ESP-Direct (XFRM) #9', status: 'up', iran: { node_id: 'primary', ifname: 'esp9' }, kharej: { node_id: 'alex5' } },"
            "    { pair_id: 'esp:8', protocol: 'esp_direct', label: 'ESP-Direct (XFRM) #8', status: 'down', iran: { node_id: 'primary', ifname: 'esp8', remote_real: '191.40.4.93' }, kharej: null },"
            "    { pair_id: 'gre:9', protocol: 'gre_fou', label: 'GRE-FOU #9', status: 'up', iran: { node_id: 'primary', ifname: 'gre9' }, kharej: { node_id: 'alex5' } },"
            "  ];"
            "  const layout = m.buildCanvasTopology(nodes, tunnels);"
            "  const srcOrder = layout.sourceColumns.map(e => e.domId);"
            "  const tunOrder = layout.tunnelItems.map(t => t.tunDomId);"
            "  const dstOrder = layout.exitColumns.map(e => e.domId);"
            "  const leftCross = countCrossings(layout.edges.map(e => ({ left: e.srcDomId, right: e.tunDomId })), srcOrder, tunOrder);"
            "  const rightCross = countCrossings(layout.edges.map(e => ({ left: e.tunDomId, right: e.dstDomId })), tunOrder, dstOrder);"
            "  assert(leftCross, 0);"
            "  assert(rightCross, 0);"
            "  const multiSrc = m.buildCanvasTopology("
            "    ["
            "      { id: 'iran1', is_primary: true, role_hint: 'iran', label: 'Iran 1', host: '198.51.100.1' },"
            "      { id: 'iran2', is_primary: false, role_hint: 'iran', label: 'Iran 2', host: '198.51.100.2' },"
            "      { id: 'exitZ', role_hint: 'kharej', label: 'Exit Z', host: '203.0.113.10' },"
            "      { id: 'exitA', role_hint: 'kharej', label: 'Exit A', host: '203.0.113.20' },"
            "    ],"
            "    ["
            "      { pair_id: 'p1', protocol: 'ipip_fou', label: 'Link 1', status: 'up', iran: { node_id: 'iran1' }, kharej: { node_id: 'exitZ' } },"
            "      { pair_id: 'p2', protocol: 'ipip_fou', label: 'Link 2', status: 'up', iran: { node_id: 'iran2' }, kharej: { node_id: 'exitA' } },"
            "    ]"
            "  );"
            "  const msLeft = countCrossings(multiSrc.edges.map(e => ({ left: e.srcDomId, right: e.tunDomId })), multiSrc.sourceColumns.map(e => e.domId), multiSrc.tunnelItems.map(t => t.tunDomId));"
            "  const msRight = countCrossings(multiSrc.edges.map(e => ({ left: e.tunDomId, right: e.dstDomId })), multiSrc.tunnelItems.map(t => t.tunDomId), multiSrc.exitColumns.map(e => e.domId));"
            "  assert(msLeft, 0);"
            "  assert(msRight, 0);"
            "  const emptyLayout = m.buildCanvasTopology(nodes, []);"
            "  assert(emptyLayout.tunnelItems.length, 0);"
            "  assert(emptyLayout.exitColumns.length, 6);"
            "  console.log(JSON.stringify({ tunOrder, dstOrder, leftCross, rightCross }));"
            "});"
        )
        proc = subprocess.run([node_bin, "--input-type=module", "-e", js_script], capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["leftCross"], 0)
        self.assertEqual(out["rightCross"], 0)
        # Connected exits + connected unreg exit must precede disconnected Nube1 & Nube4
        self.assertEqual(out["dstOrder"][-2:], ["node:nube1", "node:nube4"])
        # Shared exit alex5 keeps esp9 and gre9 adjacent
        alex5_tuns = [out["tunOrder"].index("tun:esp:9"), out["tunOrder"].index("tun:gre:9")]
        self.assertEqual(abs(alex5_tuns[0] - alex5_tuns[1]), 1)

    def test_tunnels_and_nodes_loading_and_exit_animations(self):
        """Verifies smooth loading, pending-delete, exit, and enter animations across tunnels & nodes UI."""
        from pathlib import Path

        web_dir = Path(REPO_ROOT) / "web"
        tunnels_js = (web_dir / "js" / "modules" / "tunnels.js").read_text(encoding="utf-8")
        canvas_js = (web_dir / "js" / "modules" / "tunnels_canvas.js").read_text(encoding="utf-8")
        comp_css = (web_dir / "css" / "components.css").read_text(encoding="utf-8")
        modals_css = (web_dir / "css" / "modals.css").read_text(encoding="utf-8")
        style_css = (web_dir / "style.css").read_text(encoding="utf-8")

        for helper in ("setModalLoading", "setNodeVisualState", "setNodeActionButtonBusy", "setTunnelVisualState", "animateCanvasTransition", "setCanvasLoadingState"):
            self.assertIn(helper, tunnels_js)
        self.assertIn("wiz-step-spinner", tunnels_js)
        self.assertIn("enteringNodeIds", tunnels_js)
        self.assertIn("xfwd-enter-pop", canvas_js)
        self.assertIn("enteringNodeIds", canvas_js)
        self.assertIn("enteringTunnelKeys", canvas_js)

        for cls in (".node-card.is-busy", ".node-card.is-pending-delete", ".node-card.is-deleting", ".n8n-canvas-loading-pill", ".xfwd-enter-pop", ".modal-card.is-loading"):
            self.assertIn(cls, comp_css)
            self.assertIn(cls, style_css)
        self.assertIn(".wiz-step-spinner", modals_css)
        self.assertIn(".wiz-step-spinner", style_css)

    def test_esp_encap_validation_recommendation_and_remote_optimize_sync(self):
        # 1. Strict encap validation (bools & invalid strings rejected, empty defaults to 'no')
        for bad_encap in (True, False, "invalid", "off", 1):
            ok, err, _ = tunnel_manager.validate_create_tunnel_payload({
                "protocol": "esp_direct", "iran_node_id": "primary", "kharej_node_id": "n2",
                "tunnel_id": 8, "iran_public_ip": "198.51.100.1", "kharej_public_ip": "203.0.113.2",
                "encap": bad_encap,
            })
            self.assertFalse(ok, f"Expected failure for encap={bad_encap!r}")
            self.assertIn("encap", err.lower())

        ok_yes, err_yes, clean_yes = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "esp_direct", "iran_node_id": "primary", "kharej_node_id": "n2",
            "tunnel_id": 8, "iran_public_ip": "198.51.100.1", "kharej_public_ip": "203.0.113.2",
            "encap": "YES",
        })
        self.assertTrue(ok_yes, err_yes)
        self.assertEqual(clean_yes["encap"], "yes")
        self.assertEqual(clean_yes["port"], 4501)
        install_cmd_yes = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/ESP-Direct/esp-tunnel.sh", "kharej", clean_yes)
        self.assertIn("--encap yes", install_cmd_yes)
        self.assertIn("--ike-port 4501", install_cmd_yes)

        # 2. recommend_tunnel_params for esp_direct should return default_port=4501 (bypasses ISP UDP-500 NAT/ALG) & encap='no' without claiming GRE port 1194
        from core import tunnel_discovery
        fake_iran = {"id": "primary", "host": "198.51.100.1", "profile": {"ram_mb": 4096, "cpu_cores": 4, "wan_mtu": 1500, "capabilities": {"esp_direct": "ready"}}}
        fake_kh = {"id": "n2", "host": "203.0.113.2", "profile": {"ram_mb": 4096, "cpu_cores": 4, "wan_mtu": 1500, "capabilities": {"esp_direct": "ready"}}}
        rec = tunnel_discovery.recommend_tunnel_params("esp_direct", fake_iran, fake_kh, existing_endpoints=[])
        self.assertEqual(rec["port"], 4501)
        self.assertEqual(rec["encap"], "no")

        # 3. execute_tunnel_action('optimize') must re-sync scripts on remote nodes even if old script exists
        synced = []
        ran = []

        def fake_run(nid, cmd, timeout=45.0, **kwargs):
            ran.append((nid, cmd))
            return {"ok": True, "returncode": 0, "stdout": "", "stderr": ""}

        def fake_sync(nid, local_dir, remote_dir, timeout=30.0, **kwargs):
            synced.append((nid, local_dir, remote_dir))
            return {"ok": True}

        with patch("core.tunnel_manager.run_node_command", side_effect=fake_run), \
             patch("core.tunnel_manager.sync_directory_to_node", side_effect=fake_sync):
            ok_opt, err_opt, _ = tunnel_manager.execute_tunnel_action({
                "action": "optimize",
                "protocol": "esp_direct",
                "iran": {"node_id": "primary", "id": 8},
                "kharej": {"node_id": "node-kh", "id": 8},
            })
        self.assertTrue(ok_opt, err_opt)
        self.assertEqual(len(synced), 1)
        self.assertEqual(synced[0][0], "node-kh")
        self.assertEqual(synced[0][2], "/opt/xforwarder-tunnels/ESP-Direct")
        self.assertEqual(len(ran), 2)
        self.assertIn("--action optimize", ran[0][1])
        self.assertIn("--action optimize", ran[1][1])

        # 4. Sync failure on remote optimize must abort cleanly without executing stale remote script
        ran_after_fail = []

        def fake_run_fail(nid, cmd, timeout=45.0, **kwargs):
            ran_after_fail.append((nid, cmd))
            return {"ok": True, "returncode": 0, "stdout": "", "stderr": ""}

        with patch("core.tunnel_manager.run_node_command", side_effect=fake_run_fail), \
             patch("core.tunnel_manager.sync_directory_to_node", return_value={"ok": False, "error": "SSH upload failed"}):
            ok_fail, err_fail, _ = tunnel_manager.execute_tunnel_action({
                "action": "optimize",
                "protocol": "esp_direct",
                "kharej": {"node_id": "node-kh", "id": 8},
            })
        self.assertFalse(ok_fail)
        self.assertIn("SSH upload failed", err_fail)
        self.assertEqual(ran_after_fail, [])

    def test_tunnel_delete_routing_confirm_parallel_and_async_job(self):
        from pathlib import Path
        import time

        # 1. Verify /secure/tunnels routing is registered in api.js and askConfirm calls are positional
        api_js = (Path(REPO_ROOT) / "web" / "js" / "modules" / "api.js").read_text(encoding="utf-8")
        self.assertIn('"tunnels"', api_js)
        self.assertIn("tunnels", api_js.split("SECTION_SUFFIX_RE", 1)[1].split(";", 1)[0])

        tunnels_js = (Path(REPO_ROOT) / "web" / "js" / "modules" / "tunnels.js").read_text(encoding="utf-8")
        self.assertNotIn("askConfirm({", tunnels_js)
        self.assertIn("async: true", tunnels_js)

        # 2. Parallel uninstall re-syncs remote node and cleans managed pair_id even on partial failure
        with tempfile.TemporaryDirectory() as tmpdir:
            tunnels_path = os.path.join(tmpdir, "tunnels.json")
            pair_id = "ipip_fou:primary:3->node-kh:3"
            tunnel_manager.save_managed_tunnels([{"pair_id": pair_id, "protocol": "ipip_fou", "tunnel_id": 3}], tunnels_path)

            active_threads = []
            synced = []

            def fake_sync(nid, local_dir, remote_dir, timeout=30.0, **kwargs):
                synced.append(nid)
                return {"ok": True}

            def fake_run(nid, cmd, timeout=45.0, **kwargs):
                active_threads.append(nid)
                time.sleep(0.05)
                if nid == "node-kh":
                    return {"ok": False, "code": "timeout", "error": "SSH command timed out after 45s"}
                return {"ok": True, "returncode": 0, "stdout": "", "stderr": ""}

            with patch("core.tunnel_manager.run_node_command", side_effect=fake_run), \
                 patch("core.tunnel_manager.sync_directory_to_node", side_effect=fake_sync):
                ok_del, err_del, res_del = tunnel_manager.execute_tunnel_action(
                    {
                        "action": "delete",
                        "pair_id": pair_id,
                        "protocol": "ipip_fou",
                        "iran": {"node_id": "primary", "id": 3},
                        "kharej": {"node_id": "node-kh", "id": 3},
                    },
                    tunnels_path_override=tunnels_path,
                )
            self.assertFalse(ok_del)
            self.assertIn("node-kh", err_del)
            self.assertEqual(synced, ["node-kh"])
            self.assertEqual(set(active_threads), {"primary", "node-kh"})
            self.assertTrue(res_del["results"]["primary:3"]["ok"])
            self.assertEqual(tunnel_manager.load_managed_tunnels(tunnels_path), [])

        # 3. On start/restart, SSH timeout during test -f must NOT waste time calling sync_directory_to_node
        sync_called = []
        with patch("core.tunnel_manager.run_node_command", return_value={"ok": False, "code": "timeout", "error": "SSH timed out"}), \
             patch("core.tunnel_manager.sync_directory_to_node", side_effect=lambda *a, **kw: sync_called.append(a)):
            ok_rst, err_rst, _ = tunnel_manager.execute_tunnel_action({
                "action": "restart",
                "protocol": "ipip_fou",
                "kharej": {"node_id": "node-kh", "id": 3},
            })
        self.assertFalse(ok_rst)
        self.assertIn("timed out", err_rst.lower())
        self.assertEqual(sync_called, [])

        # 4. Edge-case validation: boolean id, invalid node_id, duplicate endpoint dedup, job exception safety
        self.assertFalse(tunnel_manager.execute_tunnel_action({
            "action": "delete", "protocol": "ipip_fou", "iran": {"node_id": "primary", "id": True},
        })[0])
        self.assertFalse(tunnel_manager.execute_tunnel_action({
            "action": "delete", "protocol": "ipip_fou", "iran": {"node_id": 123, "id": 3},
        })[0])

        dedup_calls = []
        with patch("core.tunnel_manager.run_node_command", side_effect=lambda nid, cmd, **kw: dedup_calls.append(nid) or {"ok": True}):
            ok_dedup, err_dedup, _ = tunnel_manager.execute_tunnel_action({
                "action": "delete",
                "protocol": "ipip_fou",
                "iran": {"node_id": "primary", "id": 4},
                "kharej": {"node_id": "primary", "id": 4},
            })
        self.assertTrue(ok_dedup, err_dedup)
        self.assertEqual(dedup_calls, ["primary"])

        # 5. Async POST /api/v1/tunnels/action: success, duplicate guard, and exception recovery
        with patch("core.tunnel_manager.execute_tunnel_action", return_value=(True, "", {"results": {"primary:3": {"ok": True}}})):
            code, body = self._req("POST", "/api/v1/tunnels/action", self.write_key, {
                "action": "delete",
                "async": True,
                "protocol": "ipip_fou",
                "iran": {"node_id": "primary", "id": 3},
            })
            self.assertEqual(code, 202)
            self.assertTrue(body["ok"])
            job_id = body["job_id"]
            final_job = None
            for _ in range(30):
                jcode, jbody = self._req("GET", f"/api/v1/tunnels/jobs/{job_id}", self.read_key)
                self.assertEqual(jcode, 200)
                final_job = jbody["job"]
                if final_job["status"] != "running":
                    break
                time.sleep(0.02)
            self.assertIsNotNone(final_job)
            self.assertEqual(final_job["status"], "succeeded")

        with patch("core.tunnel_manager.execute_tunnel_action", side_effect=RuntimeError("unexpected crash")):
            ok_q, err_q, q_res = tunnel_manager.start_tunnel_action_job({
                "action": "delete",
                "protocol": "ipip_fou",
                "iran": {"node_id": "primary", "id": 9},
            })
            self.assertTrue(ok_q, err_q)
            # Duplicate in-flight job guard (only while running; verify exception transitions to failed cleanly)
            err_job = None
            for _ in range(30):
                j = tunnel_manager.get_tunnel_job(q_res["job_id"])
                if j and j["status"] != "running":
                    err_job = j
                    break
                time.sleep(0.02)
            self.assertIsNotNone(err_job)
            self.assertEqual(err_job["status"], "failed")
            self.assertIn("unexpected crash", err_job["error"])

        # 6. Verify unauthenticated access to /api/v1/tunnels/action is rejected (401)
        req_unauth = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/v1/tunnels/action",
            data=json.dumps({"action": "delete", "protocol": "ipip_fou", "iran": {"node_id": "primary", "id": 3}}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx_unauth:
            urllib.request.urlopen(req_unauth, timeout=5)
        self.assertEqual(ctx_unauth.exception.code, 401)

    def test_esp_auto_remediation_and_encap_fallback(self):
        from pathlib import Path

        esp_txt = (Path(REPO_ROOT) / "tunnels" / "ESP-Direct" / "esp-tunnel.sh").read_text(encoding="utf-8")
        for needle in (
            'VERSION="1.1.7"',
            'DEFAULT_IKE_PORT="4501"',
            'ENCAP_MODE="${ENCAP_MODE:-no}"',
            'IKE_PORT="${IKE_PORT:-${DEFAULT_IKE_PORT}}"',
            'CLI_ENCAP="no"',
            'CLI_IKE_PORT="${DEFAULT_IKE_PORT}"',
            "resolve_esp_ports",
            "port_nat_t = ${nat_t_port}",
            'conn_port="$ike_port"',
            '[ "$encap_mode" = "yes" ] && conn_port=$(calc_nat_t_port "$ike_port")',
            "local_port = ${conn_local_port}",
            "remote_port = ${conn_remote_port}",
            "--local-port)",
            "--remote-port)",
            'apply_live_nic_tuning "$if_wan"',
            "resolve_swanctl_ike_port",
            '[ "$sa_installed" -eq 1 ] && [ "$tun_loss" -ge 10 ]',
            "--ike-port)",
            "sanitize_watchdog_gro",
            "configure_rps_for_iface",
            "99-xfwd-rps.rules",
            "kernel_tuner.py --apply",
            "_ping_loss_pct",
            "diagnose_esp_health",
            "XFWD_DIAG:",
            "suggest_encap=",
            'if [ -z "$encap_mode" ] && [ -f "$swan_f" ]; then',
        ):
            self.assertIn(needle, esp_txt)

        # 1) Auto-switch 'yes' -> 'no' when optimize XFWD_DIAG detects UDP-4500 throttling and Raw ESP drops loss to 0%
        with tempfile.TemporaryDirectory() as tmpdir:
            tunnels_path = os.path.join(tmpdir, "tunnels.json")
            pair_id = "esp_direct:primary:9->node-kh:9"
            tunnel_manager.save_managed_tunnels(
                [{"pair_id": pair_id, "protocol": "esp_direct", "tunnel_id": 9, "encap": "yes"}],
                tunnels_path,
            )
            calls = []

            def fake_run_improve(nid, cmd, timeout=45.0, **kwargs):
                calls.append((nid, cmd))
                if "--encap no" in cmd:
                    return {"ok": True, "returncode": 0, "stdout": "XFWD_DIAG: id=9 encap=no tun_loss=0 wan_loss=0\n", "stderr": ""}
                return {"ok": True, "returncode": 0, "stdout": "XFWD_DIAG: id=9 encap=yes tun_loss=18 wan_loss=0 suggest_encap=no\n", "stderr": ""}

            with patch("core.tunnel_manager.run_node_command", side_effect=fake_run_improve), \
                 patch("core.tunnel_manager.sync_directory_to_node", return_value={"ok": True}):
                ok_sw, err_sw, res_sw = tunnel_manager.execute_tunnel_action(
                    {
                        "action": "optimize",
                        "pair_id": pair_id,
                        "protocol": "esp_direct",
                        "iran": {"node_id": "primary", "id": 9},
                        "kharej": {"node_id": "node-kh", "id": 9},
                    },
                    tunnels_path_override=tunnels_path,
                )
            self.assertTrue(ok_sw, err_sw)
            self.assertIn("Auto-switched ESP encap 'yes' -> 'no'", res_sw.get("auto_encap_note", ""))
            self.assertEqual(len(calls), 4)
            saved = tunnel_manager.load_managed_tunnels(tunnels_path)
            self.assertEqual(saved[0]["encap"], "no")

        # 2) Roll back cleanly to original 'yes' when alternate encap does not improve loss
        rb_calls = []

        def fake_run_rollback(nid, cmd, timeout=45.0, **kwargs):
            rb_calls.append((nid, cmd))
            if "--encap no" in cmd:
                return {"ok": True, "returncode": 0, "stdout": "XFWD_DIAG: id=9 encap=no tun_loss=25 wan_loss=0 suggest_encap=yes\n", "stderr": ""}
            return {"ok": True, "returncode": 0, "stdout": "XFWD_DIAG: id=9 encap=yes tun_loss=20 wan_loss=0 suggest_encap=no\n", "stderr": ""}

        with patch("core.tunnel_manager.run_node_command", side_effect=fake_run_rollback), \
             patch("core.tunnel_manager.sync_directory_to_node", return_value={"ok": True}):
            ok_rb, err_rb, res_rb = tunnel_manager.execute_tunnel_action({
                "action": "optimize",
                "protocol": "esp_direct",
                "iran": {"node_id": "primary", "id": 9},
                "kharej": {"node_id": "node-kh", "id": 9},
            })
        self.assertTrue(ok_rb, err_rb)
        self.assertIn("Kept ESP encap 'yes'", res_rb.get("auto_encap_note", ""))
        self.assertEqual(len(rb_calls), 6)
        self.assertIn("--encap yes", rb_calls[-1][1])

        # 3) Single-endpoint optimize never attempts auto-encap switching (requires peer orchestration)
        single_calls = []

        def fake_single(nid, cmd, timeout=45.0, **kwargs):
            single_calls.append((nid, cmd))
            return {"ok": True, "returncode": 0, "stdout": "XFWD_DIAG: id=9 encap=yes tun_loss=20 wan_loss=0 suggest_encap=no\n", "stderr": ""}

        with patch("core.tunnel_manager.run_node_command", side_effect=fake_single):
            ok_sg, _, res_sg = tunnel_manager.execute_tunnel_action({
                "action": "optimize",
                "protocol": "esp_direct",
                "iran": {"node_id": "primary", "id": 9},
            })
        self.assertTrue(ok_sg)
        self.assertEqual(len(single_calls), 1)
        self.assertNotIn("auto_encap_note", res_sg)

        # 4) Failed alternate encap execution rolls back cleanly to original encap
        fail_alt_calls = []

        def fake_alt_fail(nid, cmd, timeout=45.0, **kwargs):
            fail_alt_calls.append((nid, cmd))
            if "--encap no" in cmd and nid == "node-kh":
                return {"ok": False, "code": "command_failed", "error": "swanctl timeout"}
            return {"ok": True, "returncode": 0, "stdout": "XFWD_DIAG: id=9 encap=yes tun_loss=22 wan_loss=0 suggest_encap=no\n", "stderr": ""}

        with patch("core.tunnel_manager.run_node_command", side_effect=fake_alt_fail), \
             patch("core.tunnel_manager.sync_directory_to_node", return_value={"ok": True}):
            ok_fa, _, res_fa = tunnel_manager.execute_tunnel_action({
                "action": "optimize",
                "protocol": "esp_direct",
                "iran": {"node_id": "primary", "id": 9},
                "kharej": {"node_id": "node-kh", "id": 9},
            })
        self.assertTrue(ok_fa)
        self.assertIn("Kept ESP encap 'yes'", res_fa.get("auto_encap_note", ""))
        self.assertEqual(len(fail_alt_calls), 6)
        self.assertIn("--encap yes", fail_alt_calls[-1][1])

        # 5) Auto-switch 'no' -> 'yes' when default Raw ESP encounters Proto-50 filtering and UDP-4500 drops loss to 0%
        with tempfile.TemporaryDirectory() as tmpdir2:
            tunnels_path2 = os.path.join(tmpdir2, "tunnels.json")
            pair_id2 = "esp_direct:primary:12->node-kh:12"
            tunnel_manager.save_managed_tunnels(
                [{"pair_id": pair_id2, "protocol": "esp_direct", "tunnel_id": 12, "encap": "no"}],
                tunnels_path2,
            )

            def fake_run_no_to_yes(nid, cmd, timeout=45.0, **kwargs):
                if "--encap yes" in cmd:
                    return {"ok": True, "returncode": 0, "stdout": "XFWD_DIAG: id=12 encap=yes tun_loss=0 wan_loss=0\n", "stderr": ""}
                return {"ok": True, "returncode": 0, "stdout": "XFWD_DIAG: id=12 encap=no tun_loss=25 wan_loss=0 suggest_encap=yes\n", "stderr": ""}

            with patch("core.tunnel_manager.run_node_command", side_effect=fake_run_no_to_yes), \
                 patch("core.tunnel_manager.sync_directory_to_node", return_value={"ok": True}):
                ok_ny, err_ny, res_ny = tunnel_manager.execute_tunnel_action(
                    {
                        "action": "optimize",
                        "pair_id": pair_id2,
                        "protocol": "esp_direct",
                        "iran": {"node_id": "primary", "id": 12},
                        "kharej": {"node_id": "node-kh", "id": 12},
                    },
                    tunnels_path_override=tunnels_path2,
                )
            self.assertTrue(ok_ny, err_ny)
            self.assertIn("Auto-switched ESP encap 'no' -> 'yes'", res_ny.get("auto_encap_note", ""))
            self.assertEqual(tunnel_manager.load_managed_tunnels(tunnels_path2)[0]["encap"], "yes")

        # 6) ESP optimize runs Kharej before Iran, ignores transient Kharej loss if converged Iran has 0% loss, and syncs encap
        with tempfile.TemporaryDirectory() as tmpdir3:
            tunnels_path3 = os.path.join(tmpdir3, "tunnels.json")
            pair_id3 = "esp_direct:primary:8->node-kh:8"
            tunnel_manager.save_managed_tunnels(
                [{"pair_id": pair_id3, "protocol": "esp_direct", "tunnel_id": 8, "encap": "yes", "port": 500}],
                tunnels_path3,
            )
            order_calls = []

            def fake_ordered(nid, cmd, timeout=45.0, **kwargs):
                order_calls.append(nid)
                if nid == "node-kh":
                    return {"ok": True, "returncode": 0, "stdout": "XFWD_DIAG: id=8 encap=no ike_port=4501 charon_port=4501 sa_installed=0 port_conflict=0 tun_loss=100 wan_loss=0\n", "stderr": ""}
                return {"ok": True, "returncode": 0, "stdout": "XFWD_DIAG: id=8 encap=no ike_port=4501 charon_port=4501 sa_installed=1 port_conflict=0 tun_loss=0 wan_loss=0\n", "stderr": ""}

            with patch("core.tunnel_manager.run_node_command", side_effect=fake_ordered), \
                 patch("core.tunnel_manager.sync_directory_to_node", return_value={"ok": True}):
                ok_ord, err_ord, res_ord = tunnel_manager.execute_tunnel_action(
                    {
                        "action": "optimize",
                        "pair_id": pair_id3,
                        "protocol": "esp_direct",
                        "iran": {"node_id": "primary", "id": 8},
                        "kharej": {"node_id": "node-kh", "id": 8},
                    },
                    tunnels_path_override=tunnels_path3,
                )
            self.assertTrue(ok_ord, err_ord)
            self.assertEqual(order_calls, ["node-kh", "primary"])
            self.assertNotIn("auto_encap_note", res_ord)
            synced = tunnel_manager.load_managed_tunnels(tunnels_path3)[0]
            self.assertEqual(synced["encap"], "no")
            self.assertEqual(synced["port"], 4501)

        # 7) Converged Iran (sa_installed=1, tun_loss=0) accepts alt_encap even if pre-convergence Kharej had sa_installed=0
        with tempfile.TemporaryDirectory() as tmpdir4:
            tunnels_path4 = os.path.join(tmpdir4, "tunnels.json")
            pair_id4 = "esp_direct:primary:12->node-kh:12"
            tunnel_manager.save_managed_tunnels(
                [{"pair_id": pair_id4, "protocol": "esp_direct", "tunnel_id": 12, "encap": "no", "port": 4501}],
                tunnels_path4,
            )

            def fake_alt_conv(nid, cmd, timeout=45.0, **kwargs):
                if "--encap yes" in cmd:
                    if nid == "node-kh":
                        return {"ok": True, "returncode": 0, "stdout": "XFWD_DIAG: id=12 encap=yes ike_port=4501 sa_installed=0 port_conflict=0 tun_loss=100 wan_loss=0\n", "stderr": ""}
                    return {"ok": True, "returncode": 0, "stdout": "XFWD_DIAG: id=12 encap=yes ike_port=4501 sa_installed=1 port_conflict=0 tun_loss=0 wan_loss=0\n", "stderr": ""}
                return {"ok": True, "returncode": 0, "stdout": "XFWD_DIAG: id=12 encap=no ike_port=4501 sa_installed=1 port_conflict=0 tun_loss=30 wan_loss=0 suggest_encap=yes\n", "stderr": ""}

            with patch("core.tunnel_manager.run_node_command", side_effect=fake_alt_conv), \
                 patch("core.tunnel_manager.sync_directory_to_node", return_value={"ok": True}):
                ok_c, err_c, res_c = tunnel_manager.execute_tunnel_action(
                    {
                        "action": "optimize", "pair_id": pair_id4, "protocol": "esp_direct",
                        "iran": {"node_id": "primary", "id": 12}, "kharej": {"node_id": "node-kh", "id": 12},
                    },
                    tunnels_path_override=tunnels_path4,
                )
            self.assertTrue(ok_c, err_c)
            self.assertIn("Auto-switched ESP encap 'no' -> 'yes'", res_c.get("auto_encap_note", ""))
            self.assertEqual(tunnel_manager.load_managed_tunnels(tunnels_path4)[0]["encap"], "yes")

        # 8) If alt_encap fails to establish SA on both sides (sa_installed=0), reject and roll back even if tun_loss < orig_loss
        rb_sa0_calls = []

        def fake_alt_sa0(nid, cmd, timeout=45.0, **kwargs):
            rb_sa0_calls.append((nid, cmd))
            if "--encap yes" in cmd:
                return {"ok": True, "returncode": 0, "stdout": "XFWD_DIAG: id=12 encap=yes ike_port=4501 sa_installed=0 port_conflict=0 tun_loss=10 wan_loss=0\n", "stderr": ""}
            return {"ok": True, "returncode": 0, "stdout": "XFWD_DIAG: id=12 encap=no ike_port=4501 sa_installed=1 port_conflict=0 tun_loss=40 wan_loss=0 suggest_encap=yes\n", "stderr": ""}

        with patch("core.tunnel_manager.run_node_command", side_effect=fake_alt_sa0), \
             patch("core.tunnel_manager.sync_directory_to_node", return_value={"ok": True}):
            ok_s0, err_s0, res_s0 = tunnel_manager.execute_tunnel_action({
                "action": "optimize", "protocol": "esp_direct",
                "iran": {"node_id": "primary", "id": 12}, "kharej": {"node_id": "node-kh", "id": 12},
            })
        self.assertTrue(ok_s0, err_s0)
        self.assertIn("Kept ESP encap 'no'", res_s0.get("auto_encap_note", ""))
        self.assertIn("--encap no", rb_sa0_calls[-1][1])

    def test_esp_rps_and_txqueuelen_persistence(self):
        """Verify esp-tunnel.sh configures RPS, txqueuelen, and persistence for WAN and virtual esp* devices."""
        from pathlib import Path
        import re
        import shutil
        import subprocess

        esp_path = Path(REPO_ROOT) / "tunnels" / "ESP-Direct" / "esp-tunnel.sh"
        esp_txt = esp_path.read_text(encoding="utf-8")

        # 1) Input validation & safe guards in configure_rps_for_iface
        self.assertIn('[[ "$target_if" =~ ^[a-zA-Z0-9_.-]+$ ]] || return 0', esp_txt)
        self.assertIn('[ "$cpus" -le 1 ] && return 0', esp_txt)
        self.assertIn('if [ "$is_wan" = "1" ]; then', esp_txt)
        self.assertIn("/etc/sysctl.d/99-xfwd-rps.conf", esp_txt)
        self.assertIn("net.core.rps_sock_flow_entries = 32768", esp_txt)
        self.assertIn('KERNEL=="esp*", ATTR{queues/rx-*/rps_cpus}="${rps_mask}", ATTR{queues/rx-*/rps_flow_cnt}="32768", ATTR{tx_queue_len}="5000"', esp_txt)
        self.assertIn('ATTR{tx_queue_len}="10000"', esp_txt)

        # 2) apply_live_nic_tuning applies qlen 5000 & non-WAN RPS to all existing esp* devices
        self.assertIn('configure_rps_for_iface "${if_wan}" 1', esp_txt)
        self.assertIn('ip link set dev "$vdev" txqueuelen 5000 2>/dev/null || true', esp_txt)
        self.assertIn('configure_rps_for_iface "$vdev" 0', esp_txt)

        # 3) generate_esp_up embeds safe (|| true) RPS + txqueuelen setup into espN-up.sh
        m = re.search(r"generate_esp_up\(\)\s*\{.*?^\}", esp_txt, re.S | re.M)
        self.assertIsNotNone(m, "generate_esp_up function not found")
        up_fn = m.group(0)
        for needle in (
            r'ip link set dev "\${IF_WAN}" txqueuelen 10000 >/dev/null 2>&1 || true',
            r'ip link set dev "\${TUN_IF}" txqueuelen 5000 >/dev/null 2>&1 || true',
            r'sysctl -qw net.core.rps_sock_flow_entries=32768 >/dev/null 2>&1 || true',
            r'[ -w "\${_q}/rps_cpus" ] && echo "\$_xfwd_mask" > "\${_q}/rps_cpus" 2>/dev/null || true',
            r'[ -w "\${_q}/rps_flow_cnt" ] && echo 32768 > "\${_q}/rps_flow_cnt" 2>/dev/null || true',
        ):
            self.assertIn(needle, up_fn)

        # 4) Bash syntax check when bash is available
        bash_bin = shutil.which("bash")
        if not bash_bin and os.name == "nt":
            git_bash = r"C:\Program Files\Git\bin\bash.exe"
            if os.path.exists(git_bash):
                bash_bin = git_bash
        if bash_bin:
            proc = subprocess.run([bash_bin, "-n", str(esp_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, f"bash -n failed: {proc.stderr}")


class TestSshSocks5ProxyFallback(unittest.TestCase):
    """Unit and integration tests for SOCKS5 ProxyCommand bridge, encrypted storage, fallback, and UI."""

    def test_parse_and_mask_socks5_proxy_urls(self):
        from core.ssh_socks5_bridge import mask_socks5_proxy_url, parse_socks5_proxy_url

        ok, err, info = parse_socks5_proxy_url("socks5://198.51.100.10:1080")
        self.assertTrue(ok, err)
        self.assertEqual(info["scheme"], "socks5")
        self.assertEqual(info["host"], "198.51.100.10")
        self.assertEqual(info["port"], 1080)
        self.assertIsNone(info["username"])
        self.assertEqual(mask_socks5_proxy_url("socks5://198.51.100.10:1080"), "socks5://198.51.100.10:1080")

        # Shorthand bare IP:Port and authenticated URL with special chars
        ok2, err2, info2 = parse_socks5_proxy_url("127.0.0.1:10808")
        self.assertTrue(ok2, err2)
        self.assertEqual(info2["canonical_url"], "socks5://127.0.0.1:10808")

        ok3, err3, info3 = parse_socks5_proxy_url("socks5h://alice:s%40cr3t@198.51.100.20:1080")
        self.assertTrue(ok3, err3)
        self.assertEqual(info3["scheme"], "socks5h")
        self.assertEqual(info3["username"], "alice")
        self.assertEqual(info3["password"], "s@cr3t")
        masked = mask_socks5_proxy_url("socks5h://alice:s%40cr3t@198.51.100.20:1080")
        self.assertEqual(masked, "socks5h://alice:***@198.51.100.20:1080")
        self.assertNotIn("cr3t", masked)

        # 3x-ui Base64 userinfo format + IPv6 + fragment tag
        import base64
        b64_cred = base64.b64encode(b"xuser:xpass").decode("ascii")
        ok4, err4, info4 = parse_socks5_proxy_url(f"socks://{b64_cred}@[::1]:10808#TehranProxy")
        self.assertTrue(ok4, err4)
        self.assertEqual(info4["username"], "xuser")
        self.assertEqual(info4["password"], "xpass")
        self.assertEqual(info4["host"], "::1")
        self.assertEqual(info4["port"], 10808)

        # Invalid inputs rejected
        for bad in (
            "http://127.0.0.1:8080",
            "socks5://127.0.0.1",
            "socks5://127.0.0.1:99999",
            "socks5://127.0.0.1:1080\nwhoami",
            "socks5://user pass@127.0.0.1:1080",
        ):
            ok_bad, _, _ = parse_socks5_proxy_url(bad)
            self.assertFalse(ok_bad, f"Expected reject for {bad!r}")

    def test_socks5_bridge_subprocess_live_relay_and_auth(self):
        """Exercises core/ssh_socks5_bridge.py live over loopback against an authenticated SOCKS5 server."""
        import socket
        import socketserver
        import subprocess

        # 1. Echo server acting as remote SSH daemon target
        class EchoHandler(socketserver.BaseRequestHandler):
            def handle(self):
                while True:
                    chunk = self.request.recv(4096)
                    if not chunk:
                        break
                    self.request.sendall(chunk)

        class ThreadedTCP(socketserver.ThreadingMixIn, socketserver.TCPServer):
            allow_reuse_address = True
            daemon_threads = True

        echo_srv = ThreadedTCP(("127.0.0.1", 0), EchoHandler)
        echo_port = echo_srv.server_address[1]
        threading.Thread(target=echo_srv.serve_forever, daemon=True).start()

        # 2. RFC 1928/1929 SOCKS5 mock server requiring user/pass ("u1", "p1")
        class Socks5Handler(socketserver.BaseRequestHandler):
            def handle(self):
                hdr = self.request.recv(2)
                if len(hdr) < 2 or hdr[0] != 5:
                    return
                methods = self.request.recv(hdr[1])
                if 2 in methods:
                    self.request.sendall(b"\x05\x02")
                    sub = self.request.recv(2)
                    u = self.request.recv(sub[1]).decode("utf-8")
                    plen = self.request.recv(1)[0]
                    p = self.request.recv(plen).decode("utf-8")
                    if u != "u1" or p != "p1":
                        self.request.sendall(b"\x01\x01")
                        return
                    self.request.sendall(b"\x01\x00")
                else:
                    self.request.sendall(b"\x05\xff")
                    return

                req_hdr = self.request.recv(4)
                atyp = req_hdr[3]
                if atyp == 1:
                    t_host = socket.inet_ntoa(self.request.recv(4))
                elif atyp == 3:
                    ln = self.request.recv(1)[0]
                    t_host = self.request.recv(ln).decode("utf-8")
                else:
                    return
                t_port = int.from_bytes(self.request.recv(2), "big")
                upstream = socket.create_connection((t_host, t_port), timeout=3.0)
                self.request.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")

                def forward(src, dst):
                    try:
                        while True:
                            d = src.recv(4096)
                            if not d:
                                try:
                                    dst.shutdown(socket.SHUT_WR)
                                except OSError:
                                    pass
                                break
                            dst.sendall(d)
                    except OSError:
                        pass

                t1 = threading.Thread(target=forward, args=(self.request, upstream), daemon=True)
                t2 = threading.Thread(target=forward, args=(upstream, self.request), daemon=True)
                t1.start()
                t2.start()
                t1.join(timeout=3)
                t2.join(timeout=3)
                upstream.close()

        socks_srv = ThreadedTCP(("127.0.0.1", 0), Socks5Handler)
        socks_port = socks_srv.server_address[1]
        threading.Thread(target=socks_srv.serve_forever, daemon=True).start()

        bridge_path = os.path.join(REPO_ROOT, "core", "ssh_socks5_bridge.py")
        try:
            # A. Valid credentials stream binary bytes end-to-end
            env_ok = os.environ.copy()
            env_ok["XFWD_SOCKS5_PROXY"] = f"socks5://u1:p1@127.0.0.1:{socks_port}"
            payload = b"SSH-2.0-OpenSSH_9.6\r\n\x00\x01\xfftar-stream-test"
            proc = subprocess.run(
                [sys.executable, bridge_path, "127.0.0.1", str(echo_port)],
                input=payload,
                capture_output=True,
                timeout=10,
                env=env_ok,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            self.assertEqual(proc.stdout, payload)

            # B. Wrong SOCKS5 password fails with non-zero exit & error message
            env_bad = os.environ.copy()
            env_bad["XFWD_SOCKS5_PROXY"] = f"socks5://u1:wrong@127.0.0.1:{socks_port}"
            proc_bad = subprocess.run(
                [sys.executable, bridge_path, "127.0.0.1", str(echo_port)],
                input=b"hi",
                capture_output=True,
                timeout=10,
                env=env_bad,
            )
            self.assertNotEqual(proc_bad.returncode, 0)
            self.assertIn("authentication failed", proc_bad.stderr.decode("utf-8", "replace").lower())
        finally:
            socks_srv.shutdown()
            socks_srv.server_close()
            echo_srv.shutdown()
            echo_srv.server_close()

    def test_ssh_nodes_direct_first_fallback_and_encryption(self):
        """Verifies direct-first SSH fallback to SOCKS5, secret redaction, key enrollment, update, and UI assets."""
        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_path = os.path.join(tmpdir, "nodes.json")
            ssh_dir = os.path.join(tmpdir, "ssh")
            secret_file = os.path.join(tmpdir, ".node_secret")
            os.makedirs(ssh_dir, exist_ok=True)
            priv = os.path.join(ssh_dir, "id_ed25519")
            pub = os.path.join(ssh_dir, "id_ed25519.pub")
            with open(priv, "w", encoding="utf-8") as f:
                f.write("PRIVATE")
            with open(pub, "w", encoding="utf-8") as f:
                f.write("ssh-ed25519 AAAATESTKEY xforwarder-panel")

            probe_out = (
                "HOSTNAME=exit-proxied\nOS_PRETTY=Ubuntu 24.04 LTS\nKERNEL=6.8.0\nARCH=x86_64\n"
                "VIRT=kvm\nCPU_CORES=4\nRAM_MB=4096\nWAN_IFACE=eth0\nWAN_MTU=1500\n"
                "WAN_IPS=198.51.100.77\nIS_ROOT=1\n"
                "CAP_IPIP=1\nCAP_GRE=1\nCAP_ESP=1\nCAP_TCP=1\nCAP_STRONGSWAN=1\nCAP_FOU=1\n"
            )
            invocations = []

            def fallback_runner(args, **kwargs):
                env = kwargs.get("env") or {}
                has_proxy_cmd = any("ProxyCommand=" in str(a) for a in args)
                invocations.append((has_proxy_cmd, env.get("XFWD_SOCKS5_PROXY")))
                # Simulate direct connection blocked, SOCKS5 proxy succeeding
                if not has_proxy_cmd:
                    return SimpleNamespace(returncode=255, stdout="", stderr="ssh: connect to host 198.51.100.77 port 22: Connection timed out")
                cmd_str = str(args[-1])
                if "echo xfwd_key_ok" in cmd_str:
                    return SimpleNamespace(returncode=0, stdout="xfwd_key_ok\n", stderr="")
                if "authorized_keys" in cmd_str:
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                return SimpleNamespace(returncode=0, stdout=probe_out, stderr="")

            orig_secret = ssh_nodes._get_or_create_master_secret
            with patch.object(ssh_nodes, "_get_or_create_master_secret", return_value=orig_secret(secret_file)):
                ok, err, res = ssh_nodes.connect_and_enroll_node(
                    {
                        "label": "Proxied Exit",
                        "host": "198.51.100.77",
                        "port": 22,
                        "username": "root",
                        "auth_mode": "password",
                        "password": "ssh_secret_pw",
                        "socks5_proxy": "socks5://proxyu:proxy_secret_pw@198.51.100.9:10808",
                    },
                    nodes_path_override=nodes_path,
                    ssh_dir_override=ssh_dir,
                    runner=fallback_runner,
                )
                self.assertTrue(ok, err)
                self.assertTrue(res.get("via_proxy"))
                node = res["node"]
                self.assertTrue(node["has_socks5_proxy"])
                self.assertEqual(node["socks5_proxy_masked"], "socks5://proxyu:***@198.51.100.9:10808")
                self.assertNotIn("proxy_secret_pw", json.dumps(node))

                # Step 1 tried direct -> failed -> fell back to proxy (2 calls); steps 2 & 3 forced proxy (2 calls) = 4 total
                self.assertEqual(len(invocations), 4)
                self.assertFalse(invocations[0][0])
                self.assertTrue(invocations[1][0])
                self.assertEqual(invocations[1][1], "socks5://proxyu:proxy_secret_pw@198.51.100.9:10808")
                self.assertTrue(invocations[2][0])
                self.assertTrue(invocations[3][0])

                # Ensure plaintext proxy password is encrypted on disk
                with open(nodes_path, "r", encoding="utf-8") as f:
                    disk_raw = f.read()
                self.assertNotIn("proxy_secret_pw", disk_raw)

                # Subsequent run_node_command also inherits fallback cleanly
                invocations.clear()
                cmd_res = ssh_nodes.run_node_command(
                    node["id"], "uname -r",
                    nodes_path_override=nodes_path, ssh_dir_override=ssh_dir, runner=fallback_runner,
                )
                self.assertTrue(cmd_res["ok"])
                self.assertTrue(cmd_res["via_proxy"])
                self.assertEqual(len(invocations), 2)

                # Auth failure on direct path must NOT retry via proxy
                def auth_fail_runner(args, **kwargs):
                    invocations.append((any("ProxyCommand=" in str(a) for a in args), None))
                    return SimpleNamespace(returncode=255, stdout="", stderr="Permission denied, please try again.")

                invocations.clear()
                bad_test = ssh_nodes.test_ssh_credentials_and_profile(
                    {
                        "label": "Bad Auth",
                        "host": "198.51.100.77",
                        "port": 22,
                        "username": "root",
                        "auth_mode": "password",
                        "password": "wrong",
                        "socks5_proxy": "socks5://198.51.100.9:10808",
                    },
                    ssh_dir_override=ssh_dir,
                    runner=auth_fail_runner,
                )
                self.assertFalse(bad_test["ok"])
                self.assertEqual(bad_test["code"], "auth_failed")
                self.assertEqual(len(invocations), 1)

                # Remote script exit code != 255 (SSH already connected) must NOT re-execute via proxy
                observed_timeouts = []
                def remote_cmd_fail_runner(args, **kwargs):
                    invocations.append((any("ProxyCommand=" in str(a) for a in args), kwargs.get("timeout")))
                    observed_timeouts.append(kwargs.get("timeout"))
                    return SimpleNamespace(returncode=1, stdout="", stderr="tunnel script error")

                invocations.clear()
                rem_res = ssh_nodes.run_node_command(
                    node["id"], "false", timeout=45.0,
                    nodes_path_override=nodes_path, ssh_dir_override=ssh_dir, runner=remote_cmd_fail_runner,
                )
                self.assertFalse(rem_res["ok"])
                self.assertEqual(rem_res["code"], "ssh_error")
                self.assertEqual(len(invocations), 1)
                self.assertEqual(observed_timeouts[0], 45.0)

                # Clearing SOCKS5 proxy via update_node_record
                ok_u, err_u, upd = ssh_nodes.update_node_record(
                    node["id"], {"clear_socks5_proxy": True},
                    nodes_path_override=nodes_path, ssh_dir_override=ssh_dir,
                )
                self.assertTrue(ok_u, err_u)
                self.assertFalse(upd["has_socks5_proxy"])
                self.assertEqual(upd["socks5_proxy_masked"], "")

        # Verify UI assets expose nodeSocks5Proxy field & handler wiring
        with open(os.path.join(REPO_ROOT, "web", "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "tunnels.js"), "r", encoding="utf-8") as f:
            t_js = f.read()
        self.assertIn('id="nodeSocks5Proxy"', html)
        self.assertIn('id="nodeClearProxy"', html)
        self.assertIn("socks5_proxy", t_js)
        self.assertIn("clear_socks5_proxy", t_js)

    def test_missing_local_tunnels_dir_self_heals_via_node_proxy_and_curl_array_fix(self):
        """Verifies _ensure_local_tunnel_dir auto-restores missing tunnels/ using proxies and xforwarder.sh expands curl_cmd."""
        with open(os.path.join(REPO_ROOT, "xforwarder.sh"), "r", encoding="utf-8") as f:
            sh_txt = f.read()
        self.assertIn('if "${curl_cmd[@]}" "$archive_url"', sh_txt)

        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_path = os.path.join(tmpdir, "nodes.json")
            secret_file = os.path.join(tmpdir, ".node_secret")
            orig_secret = ssh_nodes._get_or_create_master_secret
            with patch.object(ssh_nodes, "_get_or_create_master_secret", return_value=orig_secret(secret_file)):
                enc_p = ssh_nodes.encrypt_node_secret("socks5://u:p@198.51.100.5:1080")
                ssh_nodes.save_nodes_store([{"id": "node-test", "host": "198.51.100.7", "enc_socks5_proxy": enc_p}], nodes_path)

                calls = []
                def fake_fetcher(url, proxy_url):
                    calls.append((url, proxy_url))
                    if not proxy_url:
                        raise OSError("direct blocked")
                    return "#!/usr/bin/env bash\r\necho esp_ready\r\n"

                with patch.object(tunnel_manager, "BASE_DIR", tmpdir), \
                     patch("os.path.isfile", side_effect=lambda p: (False if str(p).startswith("/opt/") else os.path.exists(p))):
                    ok, resolved = tunnel_manager._ensure_local_tunnel_dir(
                        "esp_direct",
                        node_ids=("node-test",),
                        nodes_path_override=nodes_path,
                        fetcher=fake_fetcher,
                    )
                self.assertTrue(ok, resolved)
                script_file = os.path.join(tmpdir, "tunnels", "ESP-Direct", "esp-tunnel.sh")
                self.assertEqual(resolved, os.path.join(tmpdir, "tunnels", "ESP-Direct"))
                self.assertTrue(os.path.isfile(script_file))
                with open(script_file, "rb") as f:
                    raw = f.read()
                self.assertNotIn(b"\r\n", raw)
                self.assertIn(b"echo esp_ready", raw)
                self.assertTrue(any(p == "socks5://u:p@198.51.100.5:1080" for _, p in calls))

                # Invalid HTML error response or offline failure must NOT leave empty dir behind
                empty_base = os.path.join(tmpdir, "offline_base")
                def bad_fetcher(url, proxy_url):
                    return "<html>404 Not Found</html>"

                with patch.object(tunnel_manager, "BASE_DIR", empty_base), \
                     patch("os.path.isfile", return_value=False):
                    ok_bad, err_bad = tunnel_manager._ensure_local_tunnel_dir("esp_direct", fetcher=bad_fetcher)
                self.assertFalse(ok_bad)
                self.assertIn("xforwarder update", err_bad)
                self.assertFalse(os.path.exists(os.path.join(empty_base, "tunnels", "ESP-Direct")))

                # Verify _fetch_raw_url_text unquotes percent-encoded SOCKS5 password & supports socks://
                captured_socks = {}
                class FakeConn:
                    def __init__(self, host, proxy_host=None, proxy_port=None, proxy_user=None, proxy_pass=None, port=443, timeout=8.0):
                        captured_socks.update({"user": proxy_user, "pass": proxy_pass, "phost": proxy_host, "pport": proxy_port})
                    def request(self, method, path, headers=None):
                        pass
                    def getresponse(self):
                        return SimpleNamespace(status=200, read=lambda *_a: b"#!/usr/bin/env bash\n")
                    def close(self):
                        pass

                with patch("core.service_manager._HttpsViaSocks5Connection", FakeConn):
                    txt = tunnel_manager._fetch_raw_url_text(
                        "https://raw.githubusercontent.com/PouryaDe/XForwarder/main/tunnels/ESP-Direct/esp-tunnel.sh",
                        proxy_url="socks5://u%40x:p%40ss@198.51.100.5:1080",
                    )
                self.assertIn("#!/usr/bin/env bash", txt)
                self.assertEqual(captured_socks["user"], "u@x")
                self.assertEqual(captured_socks["pass"], "p@ss")

    def test_esp_optimize_aligns_mismatched_sibling_ike_ports_and_auto_upgrades_500(self):
        """Verifies Optimize aligns ESP IKEv2 ports across both endpoints instead of ping-ponging charon."""
        with open(os.path.join(REPO_ROOT, "tunnels", "ESP-Direct", "esp-tunnel.sh"), "r", encoding="utf-8") as ef:
            esp_txt = ef.read()
        self.assertIn("get_sibling_esp_port_conflicts", esp_txt)
        self.assertIn("port_conflict=", esp_txt)
        self.assertIn('ensure_charon_no_routes "$ike_port" "$tid" "$force_ike_port"', esp_txt)

        # Recommend warns when a node already has an ESP tunnel on a different IKEv2 port
        rec = tunnel_manager.recommend_tunnel_params(
            "esp_direct",
            {"id": "primary", "host": "198.51.100.1", "profile": {"wan_ips": ["198.51.100.1"]}},
            {"id": "kh-1", "host": "203.0.113.2", "profile": {"wan_ips": ["203.0.113.2"]}},
            existing_endpoints=[{"node_id": "kh-1", "protocol": "esp_direct", "id": 13, "ifname": "esp13", "port": 500}],
        )
        self.assertTrue(any("port 500" in w and "4501" in w for w in rec["warnings"]), rec["warnings"])

        # Malformed existing endpoint ports must not crash recommend_tunnel_params or build_lifecycle_command
        rec_malformed = tunnel_manager.recommend_tunnel_params(
            "esp_direct",
            {"id": "primary", "host": "198.51.100.1", "profile": {"wan_ips": ["198.51.100.1"]}},
            {"id": "kh-1", "host": "203.0.113.2", "profile": {"wan_ips": ["203.0.113.2"]}},
            existing_endpoints=[
                {"node_id": "kh-1", "protocol": "esp_direct", "id": 15, "port": "bad"},
                {"node_id": "kh-1", "protocol": "esp_direct", "id": 16, "port": True},
                {"node_id": "kh-1", "protocol": "esp_direct", "id": 17, "port": None},
            ],
        )
        self.assertEqual(rec_malformed["port"], 4501)
        self.assertNotIn("--ike-port", tunnel_manager.build_lifecycle_command("/tmp/esp.sh", "optimize", 13, ike_port=True))
        self.assertNotIn("--ike-port", tunnel_manager.build_lifecycle_command("/tmp/esp.sh", "optimize", 13, ike_port=99999))
        self.assertIn("--ike-port 4501", tunnel_manager.build_lifecycle_command("/tmp/esp.sh", "optimize", 13, ike_port=4501))

        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_path = os.path.join(tmpdir, "nodes.json")
            tunnels_path = os.path.join(tmpdir, "tunnels.json")
            ssh_dir = os.path.join(tmpdir, "ssh")
            os.makedirs(ssh_dir, exist_ok=True)
            with open(os.path.join(ssh_dir, "id_ed25519"), "w", encoding="utf-8") as kf:
                kf.write("MOCK_PRIV")
            ssh_nodes.save_nodes_store([
                {"id": "ir-1", "host": "198.51.100.10", "username": "root", "port": 22, "key_enrolled": True},
                {"id": "kh-1", "host": "203.0.113.10", "username": "root", "port": 22, "key_enrolled": True},
            ], nodes_path)
            pair_13 = "esp_direct:ir-1:13->kh-1:13"
            tunnel_manager.save_managed_tunnels([{
                "pair_id": pair_13, "label": "ESP #13", "protocol": "esp_direct",
                "iran_node_id": "ir-1", "kharej_node_id": "kh-1", "tunnel_id": 13, "port": 500,
            }], tunnels_path)

            # Case 1: esp13 on 500 shares kh-1 with active sibling esp14 on 4501 -> Optimize aligns both sides of esp13 to 4501
            opt_cmds = []
            def align_runner(args, **kwargs):
                cmd = " ".join(str(a) for a in args)
                if "198.51.100.10" in cmd and "esp-tunnel.sh" not in cmd:
                    return SimpleNamespace(returncode=0, stdout=json.dumps([
                        {"id": 13, "protocol": "esp_direct", "ifname": "esp13", "port": 500, "status": "inactive", "link_up": False},
                    ]), stderr="")
                if "203.0.113.10" in cmd and "esp-tunnel.sh" not in cmd:
                    return SimpleNamespace(returncode=0, stdout=json.dumps([
                        {"id": 13, "protocol": "esp_direct", "ifname": "esp13", "port": 500, "status": "active", "link_up": True, "remote_real": "198.51.100.10"},
                        {"id": 14, "protocol": "esp_direct", "ifname": "esp14", "port": 4501, "status": "active", "link_up": True, "remote_real": "198.51.100.20"},
                    ]), stderr="")
                opt_cmds.append(cmd)
                return SimpleNamespace(
                    returncode=0,
                    stdout="XFWD_DIAG: id=13 encap=no ike_port=4501 charon_port=4501 sa_installed=1 port_conflict=0 tun_loss=0 wan_loss=0\n",
                    stderr="",
                )

            with patch("core.ssh_nodes.shutil.which", return_value="/usr/bin/ssh"):
                ok, err, res = tunnel_manager.execute_tunnel_action(
                    {
                        "action": "optimize",
                        "protocol": "esp_direct",
                        "pair_id": pair_13,
                        "iran": {"node_id": "ir-1", "id": 13},
                        "kharej": {"node_id": "kh-1", "id": 13},
                    },
                    nodes_path_override=nodes_path,
                    tunnels_path_override=tunnels_path,
                    ssh_dir_override=ssh_dir,
                    runner=align_runner,
                )
            self.assertTrue(ok, err)
            self.assertEqual(len(opt_cmds), 2)
            for c in opt_cmds:
                self.assertIn("--ike-port 4501", c)
            self.assertIn("500 -> 4501", res.get("auto_port_note", ""))
            stored_13 = tunnel_manager.load_managed_tunnels(tunnels_path)[0]
            self.assertEqual(stored_13["port"], 4501)

            # Case 2: No sibling conflict, but port 500 fails SA while WAN is clean -> auto-switches 500 -> 4501
            tunnel_manager.save_managed_tunnels([{
                "pair_id": pair_13, "label": "ESP #13", "protocol": "esp_direct",
                "iran_node_id": "ir-1", "kharej_node_id": "kh-1", "tunnel_id": 13, "port": 500,
            }], tunnels_path)
            retry_cmds = []
            def blocked_500_runner(args, **kwargs):
                cmd = " ".join(str(a) for a in args)
                if "esp-tunnel.sh" not in cmd:
                    return SimpleNamespace(returncode=0, stdout=json.dumps([
                        {"id": 13, "protocol": "esp_direct", "ifname": "esp13", "port": 500, "status": "active", "link_up": True},
                    ]), stderr="")
                retry_cmds.append(cmd)
                if "--ike-port 4501" in cmd:
                    return SimpleNamespace(
                        returncode=0,
                        stdout="XFWD_DIAG: id=13 encap=no ike_port=4501 charon_port=4501 sa_installed=1 port_conflict=0 tun_loss=0 wan_loss=0\n",
                        stderr="",
                    )
                return SimpleNamespace(
                    returncode=0,
                    stdout="XFWD_DIAG: id=13 encap=no ike_port=500 charon_port=500 sa_installed=0 port_conflict=0 tun_loss=100 wan_loss=0\n",
                    stderr="",
                )

            with patch("core.ssh_nodes.shutil.which", return_value="/usr/bin/ssh"):
                ok2, err2, res2 = tunnel_manager.execute_tunnel_action(
                    {
                        "action": "optimize",
                        "protocol": "esp_direct",
                        "pair_id": pair_13,
                        "iran": {"node_id": "ir-1", "id": 13},
                        "kharej": {"node_id": "kh-1", "id": 13},
                    },
                    nodes_path_override=nodes_path,
                    tunnels_path_override=tunnels_path,
                    ssh_dir_override=ssh_dir,
                    runner=blocked_500_runner,
                )
            self.assertTrue(ok2, err2)
            self.assertEqual(len(retry_cmds), 4)
            self.assertIn("500 -> 4501", res2.get("auto_port_note", ""))
            self.assertEqual(tunnel_manager.load_managed_tunnels(tunnels_path)[0]["port"], 4501)

            # Case 3: Optimizing esp14 (4501) when unmanaged esp13 (500) exists keeps 4501 & reports conflict
            tunnel_manager.save_managed_tunnels([{
                "pair_id": "esp_direct:ir-2:14->kh-1:14", "label": "ESP #14", "protocol": "esp_direct",
                "iran_node_id": "ir-2", "kharej_node_id": "kh-1", "tunnel_id": 14, "port": 4501,
            }], tunnels_path)
            ssh_nodes.save_nodes_store([
                {"id": "ir-1", "host": "198.51.100.10", "username": "root", "port": 22, "key_enrolled": True},
                {"id": "ir-2", "host": "198.51.100.20", "username": "root", "port": 22, "key_enrolled": True},
                {"id": "kh-1", "host": "203.0.113.10", "username": "root", "port": 22, "key_enrolled": True},
            ], nodes_path)
            esp14_cmds = []
            def unm_sibling_runner(args, **kwargs):
                cmd = " ".join(str(a) for a in args)
                if "198.51.100.20" in cmd and "esp-tunnel.sh" not in cmd:
                    return SimpleNamespace(returncode=0, stdout=json.dumps([
                        {"id": 14, "protocol": "esp_direct", "ifname": "esp14", "port": 4501, "status": "active", "link_up": True},
                    ]), stderr="")
                if "203.0.113.10" in cmd and "esp-tunnel.sh" not in cmd:
                    return SimpleNamespace(returncode=0, stdout=json.dumps([
                        {"id": 13, "protocol": "esp_direct", "ifname": "esp13", "port": 500, "status": "inactive", "link_up": False, "remote_real": "198.51.100.10"},
                        {"id": 14, "protocol": "esp_direct", "ifname": "esp14", "port": 4501, "status": "active", "link_up": True, "remote_real": "198.51.100.20"},
                    ]), stderr="")
                esp14_cmds.append(cmd)
                return SimpleNamespace(
                    returncode=0,
                    stdout="XFWD_DIAG: id=14 encap=no ike_port=4501 charon_port=4501 sa_installed=1 port_conflict=0 tun_loss=0 wan_loss=0\n",
                    stderr="",
                )

            with patch("core.ssh_nodes.shutil.which", return_value="/usr/bin/ssh"):
                ok3, err3, res3 = tunnel_manager.execute_tunnel_action(
                    {
                        "action": "optimize",
                        "protocol": "esp_direct",
                        "pair_id": "esp_direct:ir-2:14->kh-1:14",
                        "iran": {"node_id": "ir-2", "id": 14},
                        "kharej": {"node_id": "kh-1", "id": 14},
                    },
                    nodes_path_override=nodes_path,
                    tunnels_path_override=tunnels_path,
                    ssh_dir_override=ssh_dir,
                    runner=unm_sibling_runner,
                )
            self.assertTrue(ok3, err3)
            self.assertEqual(len(esp14_cmds), 2)
            self.assertIn("esp13", res3.get("auto_port_note", ""))
            self.assertIn("port 500", res3.get("auto_port_note", ""))

            # Case 4: Single-endpoint optimize reports port_conflict=1 cleanly without changing port alone
            def single_conflict_runner(args, **kwargs):
                return SimpleNamespace(
                    returncode=0,
                    stdout="XFWD_DIAG: id=13 encap=yes ike_port=500 charon_port=4501 sa_installed=0 port_conflict=1 tun_loss=100 wan_loss=0\n",
                    stderr="",
                )
            with patch("core.ssh_nodes.shutil.which", return_value="/usr/bin/ssh"):
                ok4, err4, res4 = tunnel_manager.execute_tunnel_action(
                    {"action": "optimize", "protocol": "esp_direct", "node_id": "kh-1", "id": 13},
                    nodes_path_override=nodes_path,
                    tunnels_path_override=tunnels_path,
                    ssh_dir_override=ssh_dir,
                    runner=single_conflict_runner,
                )
            self.assertTrue(ok4, err4)
            self.assertIn("4501", res4.get("auto_port_note", ""))

    def test_ssh_gssapi_disabled_and_discovery_timeout_resilience(self):
        """Verifies GSSAPIAuthentication=no is passed to OpenSSH, discovery/probe timeouts are >=25s/20s, and UI refresh handles failures without loop."""
        captured = {}

        def fake_ssh_runner(args, **kwargs):
            captured["args"] = list(args)
            captured["timeout"] = kwargs.get("timeout")
            return SimpleNamespace(returncode=0, stdout="[]\n", stderr="")

        with patch("core.ssh_nodes.shutil.which", return_value="/usr/bin/ssh"):
            with tempfile.TemporaryDirectory() as tmpdir:
                res = ssh_nodes._execute_ssh_attempt(
                    "198.51.100.40", 22, "root", "echo ok",
                    password="secret", timeout=20.0, ssh_dir_override=tmpdir, runner=fake_ssh_runner,
                )
        self.assertTrue(res["ok"])
        self.assertIn("GSSAPIAuthentication=no", captured["args"])

        with patch("core.tunnel_discovery.run_node_command", return_value={"ok": True, "stdout": "[]"}) as mock_cmd:
            d_res = tunnel_manager.discover_node_tunnels("node-x", "Node X")
            self.assertTrue(d_res["ok"])
            self.assertGreaterEqual(float(mock_cmd.call_args.kwargs.get("timeout", 0)), 25.0)

        with patch("core.ssh_nodes.run_node_command", return_value={"ok": True, "stdout": "HAS_NFT=1\nIS_ROOT=1\n"}) as mock_probe:
            p_res = ssh_nodes.probe_node_profile("node-x")
            self.assertTrue(p_res["ok"])
            self.assertGreaterEqual(float(mock_probe.call_args.kwargs.get("timeout", 0)), 20.0)

        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "tunnels.js"), "r", encoding="utf-8") as tf:
            tunnels_js = tf.read()
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "tunnels_canvas.js"), "r", encoding="utf-8") as cf:
            canvas_js = cf.read()
        self.assertIn("if (!res.ok || !data.ok)", tunnels_js)
        self.assertIn("delete cachedNodeErrors[nodeId]", tunnels_js)
        self.assertIn("cachedNodeErrors[nodeId] = errMsg", tunnels_js)
        self.assertIn("selectedItem?.kind === nextKind && selectedItem?.id === nextId", canvas_js)

        # Edge cases in discover_all_tunnels: error propagation + shared-deadline timeout attribution
        import core.tunnel_discovery as tunnel_discovery
        nodes_sample = [
            {"id": "primary", "label": "Primary", "is_primary": True, "profile": {}},
            {"id": "kh-ok", "label": "Kharej OK", "profile": {}},
            {"id": "kh-err", "label": "Kharej Err", "profile": {}},
        ]

        def fake_discover(nid, label="", **kwargs):
            if nid == "kh-err":
                return {"ok": False, "node_id": nid, "error": "SSH command timed out after 25s", "tunnels": []}
            return {"ok": True, "node_id": nid, "tunnels": []}

        with patch("core.tunnel_discovery.list_all_nodes", return_value=nodes_sample), \
             patch("core.tunnel_discovery.discover_node_tunnels", side_effect=fake_discover):
            all_res = tunnel_discovery.discover_all_tunnels(managed_loader=lambda: [])
        self.assertTrue(all_res["ok"])
        self.assertEqual(all_res["node_errors"].get("kh-err"), "SSH command timed out after 25s")
        self.assertNotIn("kh-ok", all_res["node_errors"])

        gate = threading.Event()
        def stalled_discover(nid, label="", **kwargs):
            if nid == "kh-err":
                gate.wait(timeout=1.5)
            return {"ok": True, "node_id": nid, "tunnels": []}

        # Simulate elapsed deadline during join so stalled worker is attributed cleanly without waiting 32s
        mono_calls = iter([0.0, 100.0, 100.0, 100.0, 100.0])
        try:
            with patch("core.tunnel_discovery.list_all_nodes", return_value=nodes_sample), \
                 patch("core.tunnel_discovery.discover_node_tunnels", side_effect=stalled_discover), \
                 patch("core.tunnel_discovery.time.monotonic", side_effect=lambda: next(mono_calls, 100.0)):
                stalled_res = tunnel_discovery.discover_all_tunnels(managed_loader=lambda: [], force_refresh=True)
        finally:
            gate.set()
        self.assertEqual(stalled_res["node_errors"].get("kh-err"), "Tunnel discovery timed out after 32s")

    def test_tunnel_discovery_cache_fast_count_and_ports_skeleton(self):
        """Verifies tunnel discovery TTL caching, invalidation, fast count, and Ports page skeleton UI."""
        import core.tunnel_discovery as tunnel_discovery
        tunnel_discovery.invalidate_tunnel_discovery_cache()

        calls = {"n": 0}
        nodes_sample = [{"id": "primary", "label": "Primary", "is_primary": True, "profile": {"hostname": "ir"}}]

        def count_discover(nid, label="", **kwargs):
            calls["n"] += 1
            return {
                "ok": True,
                "node_id": nid,
                "tunnels": [{"node_id": nid, "id": 1, "protocol": "ipip_fou", "role": "iran", "subnet_prefix": "10.81.1", "status": "active", "link_up": True}],
            }

        with patch("core.tunnel_discovery.list_all_nodes", return_value=nodes_sample), \
             patch("core.tunnel_discovery.discover_node_tunnels", side_effect=count_discover):
            r1 = tunnel_discovery.discover_all_tunnels(managed_loader=lambda: [{"pair_id": "p1"}])
            r2 = tunnel_discovery.discover_all_tunnels(managed_loader=lambda: [{"pair_id": "p1"}])
            self.assertEqual(calls["n"], 1)
            self.assertEqual(r1["tunnels"], r2["tunnels"])

            tunnel_discovery.discover_all_tunnels(managed_loader=lambda: [{"pair_id": "p1"}], force_refresh=True)
            self.assertEqual(calls["n"], 2)

            self.assertEqual(tunnel_discovery.get_cached_tunnel_count(lambda: [{"pair_id": "p1"}]), 1)
            tunnel_discovery.invalidate_tunnel_discovery_cache()
            self.assertEqual(tunnel_discovery.get_cached_tunnel_count(lambda: [{"pair_id": "p1"}, {"pair_id": "p2"}]), 2)

            # Partial/error discovery results must NOT be cached
            err_calls = {"n": 0}
            def err_discover(nid, label="", **kwargs):
                err_calls["n"] += 1
                return {"ok": False, "node_id": nid, "error": "SSH timeout", "tunnels": []}
            with patch("core.tunnel_discovery.discover_node_tunnels", side_effect=err_discover):
                tunnel_discovery.discover_all_tunnels(managed_loader=lambda: [])
                tunnel_discovery.discover_all_tunnels(managed_loader=lambda: [])
            self.assertEqual(err_calls["n"], 2)

        # Verify prefer_proxy tries proxy first and falls back to direct on proxy network failure
        proxy_calls = []
        def prefer_proxy_runner(args, **kwargs):
            has_proxy = any("ProxyCommand=" in str(a) for a in args)
            proxy_calls.append(has_proxy)
            if has_proxy:
                return SimpleNamespace(returncode=255, stdout="", stderr="Connection timed out")
            return SimpleNamespace(returncode=0, stdout="ok\n", stderr="")

        with tempfile.TemporaryDirectory() as tmpdir:
            key_p = os.path.join(tmpdir, "id_ed25519")
            with open(key_p, "w", encoding="utf-8") as kf:
                kf.write("KEY")
            p_res = ssh_nodes._run_ssh_command(
                "198.51.100.88", 22, "root", "echo ok",
                private_key_path=key_p,
                socks5_proxy="socks5://127.0.0.1:10808",
                prefer_proxy=True,
                ssh_dir_override=tmpdir,
                runner=prefer_proxy_runner,
            )
            self.assertTrue(p_res["ok"])
            self.assertFalse(p_res["via_proxy"])
            self.assertEqual(proxy_calls, [True, False])

        web_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
        with open(os.path.join(web_dir, "js", "modules", "rules.js"), "r", encoding="utf-8") as f:
            rules_js = f.read()
        with open(os.path.join(web_dir, "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        with open(os.path.join(web_dir, "style.css"), "r", encoding="utf-8") as f:
            style_css = f.read()
        with open(os.path.join(os.path.dirname(web_dir), "core", "web_server.py"), "r", encoding="utf-8") as f:
            web_py = f.read()

        self.assertIn("export function renderRulesSkeleton", rules_js)
        self.assertIn("rule-card-skeleton", rules_js)
        self.assertIn(".rule-card-skeleton", style_css)
        self.assertIn("syncSidebarTunnelsCount", app_js)
        self.assertIn("resetTunnelsWorkspaceState", app_js)
        self.assertIn("loadTunnelsWorkspace(false)", app_js)
        self.assertIn('"tunnels_count": get_fast_tunnels_count()', web_py)

        # Verify ControlMaster/ControlPersist is not used (avoids subprocess.run pipe hang) and canvas deduplicates registered node IPs
        with open(os.path.join(os.path.dirname(web_dir), "core", "ssh_nodes.py"), "r", encoding="utf-8") as f:
            ssh_nodes_py = f.read()
        with open(os.path.join(web_dir, "js", "modules", "tunnels_canvas.js"), "r", encoding="utf-8") as f:
            canvas_js = f.read()
        self.assertNotIn("ControlPersist", ssh_nodes_py)
        self.assertIn("nodeByIp", canvas_js)

    def test_asymmetric_esp_ports_install_tunings_and_rebuild_flow(self):
        from pathlib import Path
        from core import ssh_nodes, tunnel_discovery, tunnel_manager

        repo = Path(REPO_ROOT)
        # 1. GRE-FOU & IPIP-FOU cli install paths invoke apply_live_nic_tuning
        gre_sh = (repo / "tunnels" / "GRE-FOU" / "fou.sh").read_text(encoding="utf-8")
        ipip_sh = (repo / "tunnels" / "IPIP-FOU" / "ipip-fou.sh").read_text(encoding="utf-8")
        self.assertIn('apply_live_nic_tuning "${IF_WAN}" "${TUN_IF}"', gre_sh)
        self.assertIn('apply_live_nic_tuning "${IF_WAN}" "${TUN_IF}"', ipip_sh)

        # 2. Default recommendation stays encap=no while exposing default asymmetric candidate ports
        rec = tunnel_discovery.recommend_tunnel_params(
            "esp_direct",
            {"id": "primary", "host": "198.51.100.1", "profile": {"cpu_cores": 2, "ram_mb": 2048, "wan_mtu": 1500, "wan_iface": "eth0"}},
            {"id": "kh-1", "host": "203.0.113.2", "profile": {"cpu_cores": 2, "ram_mb": 2048, "wan_mtu": 1500, "wan_iface": "ens3"}},
            [],
        )
        self.assertEqual(rec["encap"], "no")
        self.assertEqual(rec["local_port"], 4502)
        self.assertEqual(rec["remote_port"], 45100 + rec["tunnel_id"])

        # 3. build_install_command swaps local_port/remote_port and sets matching Kharej IKE base port
        ok_v, err_v, clean_cfg = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "esp_direct",
            "iran_node_id": "primary",
            "kharej_node_id": "kh-1",
            "tunnel_id": 15,
            "iran_public_ip": "198.51.100.1",
            "kharej_public_ip": "203.0.113.2",
            "subnet_prefix": "10.87.15",
            "mtu": 1400,
            "port": 4501,
            "encap": "yes",
            "local_port": 4502,
            "remote_port": 45140,
            "psk": "a" * 64,
        })
        self.assertTrue(ok_v, err_v)
        ir_cmd = tunnel_manager.build_install_command("/opt/x/esp-tunnel.sh", "iran", clean_cfg)
        kh_cmd = tunnel_manager.build_install_command("/opt/x/esp-tunnel.sh", "kharej", clean_cfg)
        self.assertIn("--encap yes --ike-port 4501", ir_cmd)
        self.assertIn("--local-port 4502 --remote-port 45140", ir_cmd)
        self.assertIn("--encap yes --ike-port 4501", kh_cmd)
        self.assertIn("--local-port 45140 --remote-port 4502", kh_cmd)

        # 4. Active Kharej sibling excludes used ports via used_ports without hijacking charon.port_nat_t
        with patch(
            "core.tunnel_manager.discover_node_tunnels",
            return_value={
                "ok": True,
                "tunnels": [{"id": 14, "protocol": "esp_direct", "status": "active", "encap": "yes", "local_port": 45240, "port": 4501}],
            },
        ):
            picked_sib, _ = tunnel_manager._probe_clean_esp_remote_port(
                "primary", "kh-1", 15, clean_cfg, runner=lambda *a, **kw: None
            )
            self.assertNotEqual(picked_sib, 45240)
            self.assertEqual(picked_sib, 45141)

        # 5. Deployment with port_prober persists asymmetric ports & rebuild toggles encap cleanly
        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_path = os.path.join(tmpdir, "nodes.json")
            tunnels_path = os.path.join(tmpdir, "tunnels.json")
            ssh_dir = os.path.join(tmpdir, "ssh")
            ssh_nodes.save_nodes_store([
                {"id": "primary", "label": "Iran", "host": "198.51.100.1", "port": 22, "username": "root", "is_primary": True, "profile": {"wan_ips": ["198.51.100.1"], "wan_iface": "eth0"}},
                {"id": "kh-1", "label": "Kharej", "host": "203.0.113.2", "port": 22, "username": "root", "auth_mode": "password", "password": "pw", "is_primary": False, "profile": {"wan_ips": ["203.0.113.2"], "wan_iface": "ens3"}},
            ], nodes_path)

            # Unpaired rebuild must fail fast without tearing down anything
            ok_unp, err_unp, _ = tunnel_manager.execute_tunnel_action(
                {"action": "rebuild", "protocol": "esp_direct", "iran": {"node_id": "primary", "id": 15}},
                nodes_path_override=nodes_path, tunnels_path_override=tunnels_path, ssh_dir_override=ssh_dir,
                runner=lambda *a, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
            )
            self.assertFalse(ok_unp)
            self.assertIn("both Iran and Kharej", err_unp)

            commands = []

            def fake_rebuild_run(nid, cmd, timeout=45.0, **kwargs):
                commands.append((nid, cmd))
                if "python3 -c" in cmd and "esp15" in cmd:
                    is_ir = (nid == "primary")
                    return {
                        "ok": True,
                        "returncode": 0,
                        "stdout": json.dumps({
                            "local_real": "198.51.100.1" if is_ir else "203.0.113.2",
                            "remote_real": "203.0.113.2" if is_ir else "198.51.100.1",
                            "wan_iface": "eth0" if is_ir else "ens3",
                            "local_tun": "10.87.15.1/30" if is_ir else "10.87.15.2/30",
                            "remote_tun": "10.87.15.2" if is_ir else "10.87.15.1",
                            "mtu": "1400",
                            "port": "4501",
                            "mode": "xforwarder",
                            "encap": "no",
                            "psk": "b" * 64,
                        }) + "\n",
                        "stderr": "",
                    }
                if "ping " in cmd:
                    return {"ok": True, "returncode": 0, "stdout": "5 packets transmitted, 5 received, 0% packet loss\nrtt min/avg/max/mdev = 77.0/78.4/79.1/0.6 ms\n", "stderr": ""}
                return {"ok": True, "returncode": 0, "stdout": "active\nESTABLISHED\n", "stderr": ""}

            with patch("core.tunnel_manager.discover_node_tunnels", return_value={"ok": True, "tunnels": []}), \
                 patch("core.tunnel_manager.run_node_command", side_effect=fake_rebuild_run), \
                 patch("core.tunnel_manager.sync_directory_to_node", return_value={"ok": True}):
                ok_reb, err_reb, res_reb = tunnel_manager.execute_tunnel_action(
                    {
                        "action": "rebuild",
                        "protocol": "esp_direct",
                        "pair_id": "esp_direct:primary:15->kh-1:15",
                        "iran": {"node_id": "primary", "id": 15},
                        "kharej": {"node_id": "kh-1", "id": 15},
                        "encap": "yes",
                    },
                    nodes_path_override=nodes_path,
                    tunnels_path_override=tunnels_path,
                    ssh_dir_override=ssh_dir,
                    port_prober=lambda *a, **kw: 45142,
                )
            self.assertTrue(ok_reb, err_reb)
            pair_rec = res_reb["pair"]
            self.assertEqual(pair_rec["encap"], "yes")
            self.assertEqual(pair_rec["local_port"], 4502)
            self.assertEqual(pair_rec["remote_port"], 45142)
            joined = "\n".join(c for _, c in commands)
            self.assertIn("--action uninstall --id 15", joined)
            self.assertIn("--local-port 45142 --remote-port 4502", joined)
            self.assertIn("--local-port 4502 --remote-port 45142", joined)

        # 6. Web UI exposes Rebuild (بازسازی) + encap selector defaulting to 'no' on Create & Rebuild modals
        html = (repo / "web" / "index.html").read_text(encoding="utf-8")
        tun_js = (repo / "web" / "js" / "modules" / "tunnels.js").read_text(encoding="utf-8")
        canv_js = (repo / "web" / "js" / "modules" / "tunnels_canvas.js").read_text(encoding="utf-8")
        i18n_js = (repo / "web" / "js" / "modules" / "i18n.js").read_text(encoding="utf-8")
        self.assertIn('id="wizEspEncap"', html)
        self.assertIn('id="rebuildTunnelModal"', html)
        self.assertIn('option value="no" selected', html)
        self.assertIn('openRebuildTunnelModal', tun_js)
        self.assertNotIn("triggerTunnelAction(${idx}, 'optimize')", tun_js)
        self.assertIn('data-act="rebuild-tunnel"', canv_js)
        self.assertNotIn('data-op="optimize"', canv_js)
        self.assertIn('"tunnels.btn_rebuild": "Rebuild"', i18n_js)
        self.assertIn('"tunnels.btn_rebuild": "بازسازی"', i18n_js)

        # 7. Edge cases: port validation, missing subnet guard on rebuild, encap yes->no cleanup, discovery pairing
        self.assertFalse(tunnel_manager.validate_create_tunnel_payload({
            **clean_cfg, "local_port": True,
        })[0])
        self.assertFalse(tunnel_manager.validate_create_tunnel_payload({
            **clean_cfg, "remote_port": 70000,
        })[0])
        self.assertFalse(tunnel_manager.execute_tunnel_action({
            "action": "rebuild", "protocol": "esp_direct",
            "iran": {"node_id": "primary", "id": 15},
            "kharej": {"node_id": "kh-1", "id": 15},
            "encap": True,
        })[0])
        self.assertFalse(tunnel_manager.execute_tunnel_action({
            "action": "rebuild", "protocol": "esp_direct",
            "iran": {"node_id": "primary", "id": 15},
            "kharej": {"node_id": "kh-1", "id": 15},
            "mtu": "bad",
        })[0])

        # Missing subnet_prefix must abort before uninstalling live endpoints
        uninstall_called = []
        with patch("core.tunnel_manager.discover_node_tunnels", return_value={"ok": True, "tunnels": []}), \
             patch("core.tunnel_manager.run_node_command", side_effect=lambda nid, cmd, **kw: (uninstall_called.append(cmd) if "uninstall" in cmd else None) or {"ok": True, "stdout": "{}"}):
            ok_nosub, err_nosub, _ = tunnel_manager.execute_tunnel_action({
                "action": "rebuild", "protocol": "esp_direct",
                "iran": {"node_id": "primary", "id": 15},
                "kharej": {"node_id": "kh-1", "id": 15},
            })
        self.assertFalse(ok_nosub)
        self.assertIn("subnet_prefix", err_nosub)
        self.assertEqual(uninstall_called, [])

        # Discovery parser & pairing preserve encap, local_port, remote_port
        parsed_ep = tunnel_discovery.parse_node_tunnels_output(
            json.dumps([{
                "id": 15, "protocol": "esp_direct", "role": "iran", "status": "active", "link_up": True,
                "local_tun": "10.87.15.1/30", "remote_tun": "10.87.15.2", "port": 4501,
                "encap": "yes", "local_port": 4502, "remote_port": 45140,
            }]),
            "primary",
            "Iran",
        )
        self.assertEqual(parsed_ep[0]["encap"], "yes")
        self.assertEqual(parsed_ep[0]["local_port"], 4502)
        self.assertEqual(parsed_ep[0]["remote_port"], 45140)
        paired = tunnel_discovery.pair_discovered_tunnels(
            parsed_ep + [{
                "node_id": "kh-1", "node_label": "Kharej", "id": 15, "protocol": "esp_direct",
                "role": "kharej", "status": "active", "link_up": True, "subnet_prefix": "10.87.15",
                "local_tun": "10.87.15.2/30", "remote_tun": "10.87.15.1", "port": 45139,
                "encap": "yes", "local_port": 45140, "remote_port": 4502,
            }],
            [],
        )
        self.assertEqual(paired[0]["encap"], "yes")
        self.assertEqual(paired[0]["local_port"], 4502)
        self.assertEqual(paired[0]["remote_port"], 45140)

        # Socket safety & 25-round 1.1KB probe + stateless nftables portmap + UI auth modal cleanup
        tm_src = (repo / "core" / "tunnel_manager.py").read_text(encoding="utf-8")
        esp_sh = (repo / "tunnels" / "ESP-Direct" / "esp-tunnel.sh").read_text(encoding="utf-8")
        base_css = (repo / "web" / "css" / "base.css").read_text(encoding="utf-8")
        auth_js = (repo / "web" / "js" / "modules" / "auth.js").read_text(encoding="utf-8")
        api_js = (repo / "web" / "js" / "modules" / "api.js").read_text(encoding="utf-8")
        self.assertIn("if tx: tx.close()", tm_src)
        self.assertIn("if rx: rx.close()", tm_src)
        self.assertIn("for s in socks: s.close()", tm_src)
        self.assertIn("b'p'*1100", tm_src)
        self.assertIn("_ECMP_PROBE_ROUNDS = 25", tm_src)
        self.assertIn("for rnd in range({_ECMP_PROBE_ROUNDS}):", tm_src)
        self.assertIn("xfwd_esp_pmap_", esp_sh)
        self.assertIn("udp checksum 0 notrack udp dport set", esp_sh)
        self.assertIn("RESOLVED_SWAN_LOCAL_PORT", esp_sh)
        self.assertIn("html:not(.pre-auth) .modal-backdrop", base_css)
        self.assertIn('.modal-backdrop.show', auth_js)
        self.assertIn('.modal-backdrop.show', api_js)
        self.assertIn('loginScreen.style.display = "grid"', api_js)

        # Overview topology Test prioritizes fresh manual 50-probe result over stale rolling probe_loss
        stats_js = (repo / "web" / "js" / "modules" / "stats.js").read_text(encoding="utf-8")
        self.assertIn("function _renderTunnelLossBadge(t, isUp, useRecent = false)", stats_js)
        self.assertIn('_renderTunnelLossBadge(effTun, isUp, useRecent)', stats_js)

    def test_esp_pmap_probe_ranking_and_login_modal_guard(self):
        """Verifies ECMP probe scoring/error handling, nftables pmap invariants, and login modal guard."""
        from pathlib import Path
        from unittest.mock import patch
        from core import tunnel_manager

        repo = Path(__file__).resolve().parent.parent
        base_cfg = {
            "protocol": "esp_direct",
            "iran_node_id": "primary",
            "kharej_node_id": "kh-1",
            "tunnel_id": 20,
            "iran_public_ip": "198.51.100.1",
            "kharej_public_ip": "203.0.113.2",
            "subnet_prefix": "10.87.20",
            "mtu": 1400,
            "port": 4501,
            "encap": "yes",
            "local_port": 4502,
            "psk": "c" * 64,
        }

        # 1. Probe picks 25/25 port over lower-RTT lossy port, formats /25, and excludes sibling ports
        probe_payload = json.dumps({
            "45240": {"rx": 25, "avg": 90.2},
            "45141": {"rx": 20, "avg": 85.0},
            "45142": {"rx": 25, "avg": 88.7},
            "45220": {"rx": 999, "avg": float("nan")},
        })
        def fake_probe_cmd(nid, cmd, timeout=12.0, **kwargs):
            if nid == "primary":
                return {"ok": True, "returncode": 0, "stdout": probe_payload + "\n", "stderr": ""}
            return {"ok": True, "returncode": 0, "stdout": "", "stderr": ""}

        with patch(
            "core.tunnel_manager.discover_node_tunnels",
            return_value={
                "ok": True,
                "tunnels": [{"id": 21, "protocol": "esp_direct", "status": "active", "encap": "no", "port": 4501}],
            },
        ), patch("core.tunnel_manager.run_node_command", side_effect=fake_probe_cmd):
            picked, note = tunnel_manager._probe_clean_esp_remote_port("primary", "kh-1", 20, base_cfg)
        self.assertEqual(picked, 45142)
        self.assertIn("25/25 1.1KB replies", note)

        # 2. Malformed JSON / probe failure falls back safely to deterministic port
        with patch("core.tunnel_manager.discover_node_tunnels", return_value={"ok": False, "tunnels": []}), \
             patch("core.tunnel_manager.run_node_command", return_value={"ok": True, "returncode": 0, "stdout": "not-json\n"}):
            fallback_port, fb_note = tunnel_manager._probe_clean_esp_remote_port(
                "primary", "kh-1", 20, base_cfg, port_prober=lambda *a, **kw: 99999
            )
        self.assertEqual(fallback_port, 45240)
        self.assertIn("deterministic Kharej port", fb_note)

        # 3. esp-tunnel.sh emits full checksum-safe prerouting/output/postrouting pmap and conntrack cleanup
        esp_sh = (repo / "tunnels" / "ESP-Direct" / "esp-tunnel.sh").read_text(encoding="utf-8")
        self.assertIn("type filter hook output priority -305; policy accept;", esp_sh)
        self.assertIn(r"udp checksum 0 udp sport set \${LOCAL_PORT} udp checksum set 0", esp_sh)
        self.assertIn(r'conntrack -D -s "\${REMOTE_REAL}" -p udp', esp_sh)
        self.assertIn(r'nft delete table ip "xfwd_esp_pmap_\${TUNNEL_ID}"', esp_sh)
        self.assertIn('nft delete table ip "xfwd_esp_pmap_${id}"', esp_sh)

        # 4. Web UI auth expiration closes modals, stops action & wizard pollers, and keeps grid login
        app_js = (repo / "web" / "app.js").read_text(encoding="utf-8")
        auth_js = (repo / "web" / "js" / "modules" / "auth.js").read_text(encoding="utf-8")
        api_js = (repo / "web" / "js" / "modules" / "api.js").read_text(encoding="utf-8")
        tun_js = (repo / "web" / "js" / "modules" / "tunnels.js").read_text(encoding="utf-8")
        self.assertIn('window.addEventListener("xfwd:auth-expired", stopAuthenticatedSession)', app_js)
        self.assertIn("res.status >= 500 && attempt === 0 && hadSession", auth_js)
        self.assertIn('new CustomEvent("xfwd:auth-expired")', auth_js)
        self.assertIn('new CustomEvent("xfwd:auth-expired")', api_js)
        self.assertIn('window.addEventListener("xfwd:auth-expired"', tun_js)
        self.assertIn('return { authExpired: true };', tun_js)
        self.assertIn('if (res.status === 401 || !document.documentElement.classList.contains("pre-auth"))', tun_js)

    def test_esp_deployment_error_handling_probe_resilience_and_polling_retries(self):
        from pathlib import Path

        # 1) _format_node_command_error surfaces [ERR] stdout lines & handles edge inputs cleanly
        self.assertEqual(tunnel_manager._format_node_command_error(None, "fallback"), "fallback")
        err_msg = tunnel_manager._format_node_command_error(
            {
                "ok": False,
                "error": "SSH command failed with exit code 1",
                "stderr": "Warning: Permanently added '1.2.3.4' (ED25519) to the list of known hosts.",
                "stdout": "\x1b[0;31m[ERR]\x1b[0m Failed to load kernel module 'xfrm_interface'.",
            },
            "fallback",
        )
        self.assertIn("[ERR] Failed to load kernel module 'xfrm_interface'.", err_msg)
        dual_err = tunnel_manager._format_node_command_error(
            {"ok": False, "error": "SSH connection timed out", "stdout": "[ERR] Pre-check failed"},
            "fallback",
        )
        self.assertIn("[ERR] Pre-check failed", dual_err)
        self.assertIn("SSH connection timed out", dual_err)

        # 2) _probe_clean_esp_remote_port skips Iran probe if Kharej responder launch fails & uses 15s deadline
        calls = []
        def fake_run_kh_fail(nid, cmd, **kwargs):
            calls.append((nid, cmd))
            return {"ok": False, "code": "timeout", "error": "SSH connection timed out"}

        with patch.object(tunnel_manager, "discover_node_tunnels", return_value={"ok": True, "tunnels": []}), \
             patch.object(tunnel_manager, "run_node_command", side_effect=fake_run_kh_fail):
            picked, note = tunnel_manager._probe_clean_esp_remote_port(
                "primary", "kh1", 1,
                {"iran_public_ip": "198.51.100.1", "kharej_public_ip": "203.0.113.2", "local_port": 4502, "port": 4501},
            )
        self.assertEqual(picked, 45240)
        self.assertEqual(len(calls), 1)
        self.assertIn("Kharej probe start failed", note)
        self.assertIn("time.monotonic()+15.0", calls[0][1])

        # 3) _probe_clean_esp_remote_port surfaces ir_code error detail in fallback note
        def fake_run_ir_err(nid, cmd, **kwargs):
            if nid == "kh1":
                return {"ok": True, "stdout": ""}
            return {"ok": True, "stdout": json.dumps({"err": "Operation not permitted"})}

        with patch.object(tunnel_manager, "discover_node_tunnels", return_value={"ok": True, "tunnels": []}), \
             patch.object(tunnel_manager, "run_node_command", side_effect=fake_run_ir_err), \
             patch.object(tunnel_manager.time, "sleep"):
            picked2, note2 = tunnel_manager._probe_clean_esp_remote_port(
                "primary", "kh1", 1,
                {"iran_public_ip": "198.51.100.1", "kharej_public_ip": "203.0.113.2", "local_port": 4502, "port": 4501},
            )
        self.assertEqual(picked2, 45240)
        self.assertIn("Operation not permitted", note2)

        # 4) deploy_tunnel_pair_sync survives verification exception and logs unhealthy diagnosis warnings
        with tempfile.TemporaryDirectory() as tmp:
            tun_file = os.path.join(tmp, "tunnels.json")
            nodes_file = os.path.join(tmp, "nodes.json")
            ssh_dir = os.path.join(tmp, "ssh")
            os.makedirs(ssh_dir, exist_ok=True)
            with open(os.path.join(ssh_dir, "id_ed25519"), "w", encoding="utf-8") as kf:
                kf.write("MOCK_KEY")
            ssh_nodes.save_nodes_store([
                {"id": "kh1", "host": "203.0.113.2", "port": 22, "username": "root", "key_enrolled": True}
            ], path_override=nodes_file)
            job_ok, _, job_id = tunnel_manager._enqueue_tunnel_job(("esp_direct", 1, "primary", "kh1"), "starting", "Deployment job queued")
            self.assertTrue(job_ok)

            def ok_runner(cmd, **kwargs):
                return SimpleNamespace(returncode=0, stdout="OK", stderr="")

            cfg = {
                "protocol": "esp_direct",
                "iran_node_id": "primary",
                "kharej_node_id": "kh1",
                "tunnel_id": 1,
                "iran_public_ip": "198.51.100.1",
                "kharej_public_ip": "203.0.113.2",
                "subnet_prefix": "10.87.1",
                "mtu": 1400,
                "mode": "xforwarder",
                "encap": "no",
                "psk": "a" * 64,
                "port": 4501,
            }
            with patch("core.ssh_nodes.shutil.which", return_value="/usr/bin/ssh"), \
                 patch.object(tunnel_manager, "test_tunnel_end_to_end", side_effect=RuntimeError("SSH verify glitch")):
                ok_dep, err_dep, extra_dep = tunnel_manager.deploy_tunnel_pair_sync(
                    cfg, job_id=job_id, nodes_path_override=nodes_file,
                    tunnels_path_override=tun_file, ssh_dir_override=ssh_dir, runner=ok_runner,
                )
            self.assertTrue(ok_dep, err_dep)
            self.assertFalse(extra_dep["diagnostics"]["ok"])
            snap = tunnel_manager.get_tunnel_job(job_id)
            self.assertTrue(any("Verification incomplete" in ln["msg"] for ln in snap["logs"]))

            job_ok2, _, job_id2 = tunnel_manager._enqueue_tunnel_job(("esp_direct", 2, "primary", "kh1"), "starting", "Deployment job queued")
            self.assertTrue(job_ok2)
            cfg2 = {**cfg, "tunnel_id": 2, "subnet_prefix": "10.87.2"}
            with patch("core.ssh_nodes.shutil.which", return_value="/usr/bin/ssh"), \
                 patch.object(tunnel_manager, "test_tunnel_end_to_end", return_value={
                     "ok": True, "healthy": False, "diagnosis": ["Iran: IKEv2/ESP SA not established"]
                 }):
                ok_dep2, err_dep2, extra_dep2 = tunnel_manager.deploy_tunnel_pair_sync(
                    cfg2, job_id=job_id2, nodes_path_override=nodes_file,
                    tunnels_path_override=tun_file, ssh_dir_override=ssh_dir, runner=ok_runner,
                )
            self.assertTrue(ok_dep2, err_dep2)
            self.assertFalse(extra_dep2["diagnostics"]["healthy"])
            snap2 = tunnel_manager.get_tunnel_job(job_id2)
            self.assertTrue(any("Verification warning: Iran: IKEv2/ESP SA not established" in ln["msg"] for ln in snap2["logs"]))

            # 4b) Kharej failure surfaces ANSI [ERR] stdout reason cleanly
            def fail_kh_runner(cmd, **kwargs):
                return SimpleNamespace(returncode=1, stdout="\x1b[0;31m[ERR]\x1b[0m Invalid MTU: 1490", stderr="")

            with patch("core.ssh_nodes.shutil.which", return_value="/usr/bin/ssh"):
                ok_kh_fail, err_kh_fail, _ = tunnel_manager.deploy_tunnel_pair_sync(
                    {**cfg, "tunnel_id": 3, "subnet_prefix": "10.87.3"},
                    nodes_path_override=nodes_file, tunnels_path_override=tun_file,
                    ssh_dir_override=ssh_dir, runner=fail_kh_runner,
                )
            self.assertFalse(ok_kh_fail)
            self.assertIn("Invalid MTU: 1490", err_kh_fail)

        # 5) Frontend polling retry resilience, DRY helpers & workspace refresh on close/Done
        repo = Path(__file__).resolve().parent.parent
        tun_js = (repo / "web" / "js" / "modules" / "tunnels.js").read_text(encoding="utf-8")
        i18n_js = (repo / "web" / "js" / "modules" / "i18n.js").read_text(encoding="utf-8")
        modals_css = (repo / "web" / "css" / "modals.css").read_text(encoding="utf-8")
        style_css = (repo / "web" / "style.css").read_text(encoding="utf-8")

        self.assertIn("function isRetryableJobPollError(", tun_js)
        self.assertIn("function beginModalJobTracking(", tun_js)
        self.assertIn("function closeJobProgressModal(", tun_js)
        self.assertIn("isRetryableJobPollError(e) && retryCount < maxRetries", tun_js)
        self.assertIn("isRetryableJobPollError(err) && consecutiveErrors < maxTransientErrors", tun_js)
        self.assertIn('modal.dataset.jobPendingRefresh = "1"', tun_js)
        self.assertIn("lastTunnelsFetchTs > prevFetchTs", tun_js)
        self.assertIn("const needsRefresh = modal.dataset.jobPendingRefresh === \"1\";", tun_js)
        self.assertIn("wiz-job-status is-warn", tun_js)
        self.assertIn(".wiz-job-status.is-warn", modals_css)
        self.assertIn(".wiz-job-status.is-warn", style_css)
        self.assertIn('"tunnels.job_retrying":', i18n_js)
        self.assertIn('"tunnels.job_done_warn":', i18n_js)
        self.assertIn('"tunnels.job_lost_conn":', i18n_js)

    def test_secondary_ip_recommendation_and_auto_encap_port_probe(self):
        """Verifies secondary-IP host preference, Kharej IP-bound ECMP probing, and optimize encap port probing."""
        from pathlib import Path
        from unittest.mock import patch
        from core import ssh_nodes, tunnel_discovery, tunnel_manager

        # 1) Secondary IP configured as node['host'] must not be overridden by primary wan_ips[0]
        iran_primary = {"id": "primary", "host": "127.0.0.1", "profile": {"wan_ips": ["198.51.100.1"], "wan_iface": "eth0"}}
        kh_secondary = {
            "id": "kh-sec",
            "host": "203.0.113.26",
            "profile": {"wan_ips": ["203.0.113.10", "203.0.113.26"], "wan_iface": "ens3"},
        }
        rec = tunnel_discovery.recommend_tunnel_params("esp_direct", iran_primary, kh_secondary, existing_endpoints=[])
        self.assertEqual(rec["iran_public_ip"], "198.51.100.1")
        self.assertEqual(rec["kharej_public_ip"], "203.0.113.26")

        # 2) _probe_clean_esp_remote_port binds kharej_ip first (with OSError fallback) and probes >=12 ports incl. 45260
        seen_cmds = []
        def fake_probe_cmd(nid, cmd, timeout=12.0, **kwargs):
            seen_cmds.append((nid, cmd))
            if nid == "primary":
                return {"ok": True, "returncode": 0, "stdout": json.dumps({"45260": {"rx": 25, "avg": 88.0}}) + "\n"}
            return {"ok": True, "returncode": 0, "stdout": ""}

        with patch("core.tunnel_manager.discover_node_tunnels", return_value={"ok": True, "tunnels": []}), \
             patch("core.tunnel_manager.run_node_command", side_effect=fake_probe_cmd), \
             patch.object(tunnel_manager.time, "sleep"):
            picked, note = tunnel_manager._probe_clean_esp_remote_port(
                "primary", "kh-sec", 28,
                {"iran_public_ip": "198.51.100.1", "kharej_public_ip": "203.0.113.26", "local_port": 4502, "port": 4501},
            )
        self.assertEqual(picked, 45260)
        kh_cmd = next(c for nid, c in seen_cmds if nid == "kh-sec")
        self.assertIn("203.0.113.26", kh_cmd)
        self.assertIn("bind_ip=", kh_cmd)
        self.assertIn("s.bind((bind_ip,p))", kh_cmd)
        self.assertIn("45260", kh_cmd)

        # 3) _maybe_auto_switch_esp_encap probes & passes symmetric --local-port/--remote-port when switching no -> yes
        with tempfile.TemporaryDirectory() as tmp:
            tun_file = os.path.join(tmp, "tunnels.json")
            nodes_file = os.path.join(tmp, "nodes.json")
            ssh_dir = os.path.join(tmp, "ssh")
            os.makedirs(ssh_dir, exist_ok=True)
            with open(os.path.join(ssh_dir, "id_ed25519"), "w", encoding="utf-8") as kf:
                kf.write("MOCK_KEY")
            ssh_nodes.save_nodes_store([kh_secondary], nodes_file)
            pair_id = "esp_direct:primary:28->kh-sec:28"
            tunnel_manager.save_managed_tunnels([{
                "pair_id": pair_id, "protocol": "esp_direct", "iran_node_id": "primary",
                "kharej_node_id": "kh-sec", "tunnel_id": 28, "kharej_tunnel_id": 28,
                "encap": "no", "port": 4501,
            }], tun_file)
            exec_cmds = []
            def fake_switch_cmd(nid, cmd, **kwargs):
                exec_cmds.append((nid, cmd))
                return {"ok": True, "stdout": "XFWD_DIAG: id=28 encap=yes ike_port=4501 charon_port=4501 sa_installed=1 port_conflict=0 tun_loss=0 wan_loss=0\n"}

            orig_results = {
                "primary:28": {"ok": True, "stdout": "XFWD_DIAG: id=28 encap=no ike_port=4501 charon_port=4501 sa_installed=1 port_conflict=0 tun_loss=30 wan_loss=0 suggest_encap=yes\n"},
                "kh-sec:28": {"ok": True, "stdout": "XFWD_DIAG: id=28 encap=no ike_port=4501 charon_port=4501 sa_installed=1 port_conflict=0 tun_loss=20 wan_loss=0\n"},
            }
            with patch("core.tunnel_manager.get_primary_node_record", return_value=iran_primary), \
                 patch("core.tunnel_manager.discover_node_tunnels", return_value={"ok": True, "tunnels": []}), \
                 patch("core.tunnel_manager.run_node_command", side_effect=fake_switch_cmd):
                _, auto_note = tunnel_manager._maybe_auto_switch_esp_encap(
                    [("primary", 28), ("kh-sec", 28)], "esp_direct", "optimize", tmp, orig_results,
                    ike_port=4501, pair_id=pair_id, nodes_path_override=nodes_file,
                    tunnels_path_override=tun_file, ssh_dir_override=ssh_dir,
                    port_prober=lambda *a, **kw: 45260,
                )
            self.assertIn("Auto-switched ESP encap 'no' -> 'yes'", auto_note)
            kh_opt = next(c for nid, c in exec_cmds if nid == "kh-sec")
            ir_opt = next(c for nid, c in exec_cmds if nid == "primary")
            self.assertIn("--local-port 45260 --remote-port 4502", kh_opt)
            self.assertIn("--local-port 4502 --remote-port 45260", ir_opt)
            saved = tunnel_manager.load_managed_tunnels(tun_file)[0]
            self.assertEqual(saved["encap"], "yes")
            self.assertEqual(saved["local_port"], 4502)
            self.assertEqual(saved["remote_port"], 45260)

        # 4) TCP-TUN stream_ttl validation, install CLI flag, and tcptun.c batch/epoll/stream-ttl invariants
        ok_tcp, err_tcp, clean_tcp = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "tcp_tun", "iran_node_id": "primary", "kharej_node_id": "kh-sec",
            "tunnel_id": 28, "iran_public_ip": "198.51.100.1", "kharej_public_ip": "203.0.113.26",
            "port": 8443, "streams": 4, "race": 1, "race_small": 2, "stream_ttl": 12,
        })
        self.assertTrue(ok_tcp, err_tcp)
        self.assertEqual(clean_tcp["stream_ttl"], 12)
        cmd_tcp = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/TCP-TUN/tcptun.sh", "iran", clean_tcp)
        self.assertIn("--stream-ttl 12", cmd_tcp)
        ok_bad_ttl, _, _ = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "tcp_tun", "iran_node_id": "primary", "kharej_node_id": "kh-sec",
            "tunnel_id": 28, "iran_public_ip": "198.51.100.1", "kharej_public_ip": "203.0.113.26",
            "stream_ttl": 99999,
        })
        self.assertFalse(ok_bad_ttl)

        repo = Path(__file__).resolve().parent.parent
        tcptun_c = (repo / "tunnels" / "TCP-TUN" / "tcptun.c").read_text(encoding="utf-8")
        tcptun_sh = (repo / "tunnels" / "TCP-TUN" / "tcptun.sh").read_text(encoding="utf-8")
        self.assertIn("epoll_out_armed", tcptun_c)
        self.assertIn("TUN_BATCH_MAX", tcptun_c)
        self.assertIn("--stream-ttl", tcptun_c)
        self.assertIn("start_stream_drain", tcptun_c)
        self.assertIn(".sha256", tcptun_sh)
        self.assertIn("--stream-ttl", tcptun_sh)

    def test_tcptun_stream_ttl_discovery_rebuild_and_edge_cases(self):
        """Verifies TCP-TUN validation edge cases, stream_ttl discovery/rebuild preservation, and C safety invariants."""
        import json
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from core import tunnel_discovery, tunnel_manager

        base_payload = {
            "protocol": "tcp_tun",
            "iran_node_id": "primary",
            "kharej_node_id": "kh-sec",
            "tunnel_id": 28,
            "iran_public_ip": "198.51.100.1",
            "kharej_public_ip": "203.0.113.26",
            "port": 8443,
            "streams": 4,
            "race": 1,
            "race_small": 2,
        }

        # 1. Default stream_ttl=0 works cleanly and omits --stream-ttl for backward compatibility
        ok0, err0, clean0 = tunnel_manager.validate_create_tunnel_payload(dict(base_payload, stream_ttl=0))
        self.assertTrue(ok0, err0)
        self.assertEqual(clean0["stream_ttl"], 0)
        cmd0 = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/TCP-TUN/tcptun.sh", "iran", clean0)
        self.assertNotIn("--stream-ttl", cmd0)

        # 2. Boundary & invalid/boolean rejection on TCP-TUN integer parameters
        ok_max, err_max, clean_max = tunnel_manager.validate_create_tunnel_payload(dict(base_payload, stream_ttl=3600))
        self.assertTrue(ok_max, err_max)
        self.assertEqual(clean_max["stream_ttl"], 3600)

        for bad_patch in (
            {"stream_ttl": -1},
            {"stream_ttl": 3601},
            {"stream_ttl": "abc"},
            {"stream_ttl": True},
            {"streams": False},
            {"race": True},
        ):
            ok_bad, msg_bad, _ = tunnel_manager.validate_create_tunnel_payload({**base_payload, **bad_patch})
            self.assertFalse(ok_bad, f"Expected failure for {bad_patch}")
            self.assertTrue(bool(msg_bad))

        # 3. Token parsing, endpoint normalization, and rebuild config preservation for stream_ttl
        self.assertIn("--stream-ttl", tunnel_discovery._NODE_DISCOVERY_SCRIPT)
        ns = {}
        script_prefix = tunnel_discovery._NODE_DISCOVERY_SCRIPT.split("def parse_tcptun_tokens", 1)[1].split("\ndef ", 1)[0]
        exec("def parse_tcptun_tokens" + script_prefix, ns)
        parsed = ns["parse_tcptun_tokens"](
            ["--mode", "client", "--ifname", "tcptun28", "--port", "8443", "--streams", "4", "--race", "1", "--race-small", "2", "--stream-ttl", "12"]
        )
        self.assertEqual(parsed["--stream-ttl"], "12")
        self.assertEqual(parsed["--streams"], "4")

        with tempfile.TemporaryDirectory() as tmp:
            nodes_file = os.path.join(tmp, "nodes.json")
            tun_file = os.path.join(tmp, "tunnels.json")
            ssh_dir = os.path.join(tmp, "ssh")
            os.makedirs(ssh_dir, exist_ok=True)
            with open(nodes_file, "w", encoding="utf-8") as f:
                json.dump([
                    {"id": "primary", "label": "primary", "host": "198.51.100.1", "profile": {"wan_iface": "eth0"}},
                    {"id": "kh-sec", "label": "kh-sec", "host": "203.0.113.26", "auth_type": "key", "profile": {"wan_iface": "ens3"}},
                ], f)
            with open(tun_file, "w", encoding="utf-8") as f:
                json.dump([], f)

            raw_ep = [{
                "id": 28, "protocol": "tcp_tun", "ifname": "tcptun28", "role": "iran", "mode": "client",
                "local_real": "198.51.100.1", "remote_real": "203.0.113.26",
                "local_tun": "10.88.28.1/30", "remote_tun": "10.88.28.2", "mtu": 1400, "port": 8443,
                "streams": 4, "race": 1, "race_small": 2, "stream_ttl": 12,
                "service": "tcptun-tunnel-28.service", "status": "active", "link_up": True,
            }]
            res = tunnel_discovery.discover_node_tunnels(
                "primary", "primary",
                nodes_path_override=nodes_file, ssh_dir_override=ssh_dir,
                runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(raw_ep), stderr=""),
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["tunnels"][0]["stream_ttl"], 12)

            pair = {
                "pair_id": "tcp_tun:primary:28->kh-sec:28",
                "label": "TCP-TUN #28",
                "protocol": "tcp_tun",
                "subnet_prefix": "10.88.28",
                "iran": res["tunnels"][0],
                "kharej": {
                    **res["tunnels"][0], "node_id": "kh-sec", "role": "kharej", "mode": "server",
                    "local_real": "203.0.113.26", "remote_real": "198.51.100.1",
                },
            }
            with patch("core.tunnel_manager._read_endpoint_rebuild_metadata", side_effect=[
                {"local_tun": "10.88.28.1/30", "streams": "4", "race": "1", "race_small": "2", "stream_ttl": "12", "psk": "xfwd-test-key"},
                {"local_tun": "10.88.28.2/30", "streams": "4", "race": "1", "race_small": "2", "stream_ttl": "12", "psk": "xfwd-test-key"},
            ]):
                ok_rb, err_rb, rb_cfg = tunnel_manager._collect_rebuild_cfg(
                    pair, [("primary", 28), ("kh-sec", 28)], "tcp_tun", pair["pair_id"], {},
                    nodes_path_override=nodes_file, tunnels_path_override=tun_file, ssh_dir_override=ssh_dir,
                )
            self.assertTrue(ok_rb, err_rb)
            self.assertEqual(rb_cfg["stream_ttl"], 12)
            self.assertEqual(rb_cfg["streams"], 4)
            self.assertEqual(rb_cfg["race"], 1)

            # Fallback to empty metadata should cleanly default stream_ttl from endpoint (or 0 if absent)
            pair_no_ttl = {
                **pair,
                "iran": {**res["tunnels"][0], "stream_ttl": None},
                "kharej": {**pair["kharej"], "stream_ttl": None},
            }
            with patch("core.tunnel_manager._read_endpoint_rebuild_metadata", side_effect=[
                {"local_tun": "10.88.28.1/30", "psk": "xfwd-test-key"},
                {"local_tun": "10.88.28.2/30", "psk": "xfwd-test-key"},
            ]):
                ok_fb, err_fb, fb_cfg = tunnel_manager._collect_rebuild_cfg(
                    pair_no_ttl, [("primary", 28), ("kh-sec", 28)], "tcp_tun", pair["pair_id"], {},
                    nodes_path_override=nodes_file, tunnels_path_override=tun_file, ssh_dir_override=ssh_dir,
                )
            self.assertTrue(ok_fb, err_fb)
            self.assertEqual(fb_cfg["stream_ttl"], 0)

        # 4. C/Bash structural & LF line-ending safety invariants
        repo = Path(__file__).resolve().parent.parent
        tcptun_c_raw = (repo / "tunnels" / "TCP-TUN" / "tcptun.c").read_bytes()
        tcptun_sh_raw = (repo / "tunnels" / "TCP-TUN" / "tcptun.sh").read_bytes()
        self.assertNotIn(b"\r\n", tcptun_c_raw)
        self.assertNotIn(b"\r\n", tcptun_sh_raw)
        tcptun_c = tcptun_c_raw.decode("utf-8")
        self.assertIn("g_server_excess_since", tcptun_c)
        self.assertIn("CONNECT_TIMEOUT_SECS", tcptun_c)
        self.assertIn("ready_cnt = new_cnt;", tcptun_c)
        self.assertIn("g_port < 1 || g_port > 65535", tcptun_c)
        self.assertNotIn("setsockopt(st->fd, IPPROTO_TCP, TCP_QUICKACK", tcptun_c)

    def test_c_syntax_checker_and_ide_stubs(self):
        """Verifies C syntax/static checker catches C defects & CRLF while passing clean repo C sources."""
        import importlib.util
        import tempfile
        from pathlib import Path

        repo = Path(__file__).resolve().parent.parent
        self.assertTrue((repo / ".clangd").is_file())
        self.assertTrue((repo / ".agents" / "c_linux_stubs" / "posix_compat.h").is_file())

        checker_path = repo / ".agents" / "scripts" / "check_c_syntax.py"
        spec = importlib.util.spec_from_file_location("check_c_syntax", str(checker_path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        c_files = mod.discover_c_files(str(repo))
        self.assertTrue(any(p.replace("\\", "/").endswith("tunnels/TCP-TUN/tcptun.c") for p in c_files))
        res_clean = mod.check_c_files(c_files, run_analyzer=True)
        self.assertEqual(res_clean["errors"], [], f"Unexpected C errors: {res_clean['errors']}")

        # Synthetic bad C file with typo IFF_NOPI and unsafe strcpy must fail hygiene & compiler checks
        with tempfile.TemporaryDirectory() as tmp:
            bad_c = os.path.join(tmp, "bad_test.c")
            with open(bad_c, "w", encoding="utf-8") as f:
                f.write("int main(void) { int x = IFF_NOPI; return x; }\n")
            res_bad = mod.check_c_files([bad_c], run_analyzer=False)
            self.assertTrue(res_bad["errors"])

    def test_tcptun_half_spoof_obfs_and_ecmp_guard(self):
        """Verifies TCP-TUN Half-Spoof (194.225.152.<id>), --obfs xor, --ecmp-guard validation, discovery, and rebuild."""
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from core import tunnel_discovery, tunnel_manager

        ok, err, clean = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "tcp_tun",
            "iran_node_id": "primary",
            "kharej_node_id": "kh-sec",
            "tunnel_id": 10,
            "iran_public_ip": "198.51.100.1",
            "kharej_public_ip": "203.0.113.26",
            "port": 8443,
            "streams": 4,
            "race": 1,
            "race_small": 2,
            "stream_ttl": 12,
            "obfs": "xor",
            "ecmp_guard": 1,
            "half_spoof": True,
        })
        self.assertTrue(ok, err)
        self.assertEqual(clean["local_spoof"], "198.51.100.1")
        self.assertEqual(clean["remote_spoof"], "194.225.152.10")
        self.assertEqual(clean["obfs"], "xor")
        self.assertEqual(clean["ecmp_guard"], 1)

        cmd_ir = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/TCP-TUN/tcptun.sh", "iran", clean)
        cmd_kh = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/TCP-TUN/tcptun.sh", "kharej", clean)
        self.assertIn("--obfs xor", cmd_ir)
        self.assertIn("--local-spoof 198.51.100.1 --remote-spoof 194.225.152.10", cmd_ir)
        self.assertIn("--local-spoof 194.225.152.10 --remote-spoof 198.51.100.1", cmd_kh)

        ok_bad_obfs, _, _ = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "tcp_tun", "iran_node_id": "primary", "kharej_node_id": "kh-sec",
            "tunnel_id": 10, "iran_public_ip": "198.51.100.1", "kharej_public_ip": "203.0.113.26",
            "obfs": "invalid",
        })
        self.assertFalse(ok_bad_obfs)

        with tempfile.TemporaryDirectory() as tmp:
            nodes_file = os.path.join(tmp, "nodes.json")
            tun_file = os.path.join(tmp, "tunnels.json")
            ssh_dir = os.path.join(tmp, "ssh")
            os.makedirs(ssh_dir, exist_ok=True)
            with open(nodes_file, "w", encoding="utf-8") as f:
                json.dump([
                    {"id": "primary", "label": "primary", "host": "198.51.100.1", "profile": {"wan_iface": "eth0"}},
                    {"id": "kh-sec", "label": "kh-sec", "host": "203.0.113.26", "auth_type": "key", "profile": {"wan_iface": "ens3"}},
                ], f)
            with open(tun_file, "w", encoding="utf-8") as f:
                json.dump([], f)

            pair = {
                "pair_id": "tcp_tun:primary:10->kh-sec:10",
                "label": "TCP-TUN #10",
                "protocol": "tcp_tun",
                "subnet_prefix": "10.88.10",
                "iran": {"id": 10, "node_id": "primary", "local_real": "198.51.100.1", "mtu": 1400, "port": 8443},
                "kharej": {"id": 10, "node_id": "kh-sec", "local_real": "203.0.113.26", "mtu": 1400, "port": 8443},
            }
            with patch("core.tunnel_manager._read_endpoint_rebuild_metadata", side_effect=[
                {"local_tun": "10.88.10.1/30", "streams": "4", "race": "1", "race_small": "2", "stream_ttl": "12", "obfs": "xor", "ecmp_guard": "1", "local_spoof": "198.51.100.1", "remote_spoof": "194.225.152.10", "psk": "xfwd-test-key"},
                {"local_tun": "10.88.10.2/30", "streams": "4", "race": "1", "race_small": "2", "stream_ttl": "12", "obfs": "xor", "ecmp_guard": "1", "local_spoof": "194.225.152.10", "remote_spoof": "198.51.100.1", "psk": "xfwd-test-key"},
            ]):
                ok_rb, err_rb, rb_cfg = tunnel_manager._collect_rebuild_cfg(
                    pair, [("primary", 10), ("kh-sec", 10)], "tcp_tun", pair["pair_id"], {},
                    nodes_path_override=nodes_file, tunnels_path_override=tun_file, ssh_dir_override=ssh_dir,
                )
            self.assertTrue(ok_rb, err_rb)
            self.assertEqual(rb_cfg["obfs"], "xor")
            self.assertEqual(rb_cfg["local_spoof"], "198.51.100.1")
            self.assertEqual(rb_cfg["remote_spoof"], "194.225.152.10")

        repo = Path(__file__).resolve().parent.parent
        tcptun_c = (repo / "tunnels" / "TCP-TUN" / "tcptun.c").read_text(encoding="utf-8")
        tcptun_sh = (repo / "tunnels" / "TCP-TUN" / "tcptun.sh").read_text(encoding="utf-8")
        self.assertIn("refresh_stream_rtts", tcptun_c)
        self.assertIn("obfs_xor_inplace", tcptun_c)
        self.assertIn("xfwd_tcptun_", tcptun_sh)
        self.assertIn("tcp flags & (syn|rst) == 0", tcptun_sh)
        self.assertIn("--half-spoof", tcptun_sh)
        self.assertIn("tcptun-down-", tcptun_sh)
        self.assertIn("--obfs", tunnel_discovery._NODE_DISCOVERY_SCRIPT)

    def test_tcptun_non_syn_half_spoof_up_script_and_validation(self):
        """Verifies Non-SYN Half-Spoof up-script generation, nft -c pre-validation, spoof input guards, and uninstall cleanup."""
        import os
        import shutil
        import subprocess
        import tempfile
        from pathlib import Path

        repo = Path(__file__).resolve().parent.parent
        tcptun_sh_path = repo / "tunnels" / "TCP-TUN" / "tcptun.sh"
        tcptun_sh = tcptun_sh_path.read_text(encoding="utf-8")

        # Structural & security invariants in tcptun.sh
        self.assertIn('validate_ipv4 "$LOCAL_REAL"', tcptun_sh)
        self.assertIn('validate_ipv4 "$LOCAL_SPOOF"', tcptun_sh)
        self.assertIn('validate_ipv4 "$REMOTE_SPOOF"', tcptun_sh)
        self.assertIn('[[ "$IF_WAN" =~ ^[a-zA-Z0-9_.:-]+$ ]]', tcptun_sh)
        self.assertIn("nft -c -f -", tcptun_sh)
        self.assertIn("tcp flags & (syn|rst) == 0", tcptun_sh)
        self.assertIn('nft delete table ip "xfwd_tcptun_${TUN_ID}_spoof"', tcptun_sh)
        # Interactive uninstall must clean up spoof table and down-script just like cli_tcptun_uninstall
        uninstall_block = tcptun_sh.split("uninstall_tunnel() {", 1)[1].split("\nmain_menu()", 1)[0]
        self.assertIn('xfwd_tcptun_${TUN_ID}_spoof', uninstall_block)
        self.assertIn('tcptun-down-${TUN_ID}.sh', uninstall_block)

        bash_bin = shutil.which("bash")
        if not bash_bin and os.name == "nt":
            git_bash = r"C:\Program Files\Git\bin\bash.exe"
            if os.path.isfile(git_bash):
                bash_bin = git_bash
        if not bash_bin:
            return

        # Syntax check full script
        syn = subprocess.run([bash_bin, "-n", str(tcptun_sh_path)], capture_output=True, text=True, timeout=15)
        self.assertEqual(syn.returncode, 0, syn.stderr)

        # Render the $UP_SCRIPT heredoc in bash across Iran Half-Spoof, Kharej Half-Spoof, and No-Spoof
        heredoc_start = '    cat <<EOF >"$UP_SCRIPT"\n'
        heredoc_end = "\nEOF\n    chmod +x"
        self.assertIn(heredoc_start, tcptun_sh)
        up_template = tcptun_sh.split(heredoc_start, 1)[1].split(heredoc_end, 1)[0]

        def _render_up(mode_str, do_in, do_out, if_wan, local_real, remote_real, local_spoof, remote_spoof):
            in_m = f"tcp sport 8443" if mode_str == "client" else f"tcp dport 8443"
            out_m = f"tcp dport 8443" if mode_str == "client" else f"tcp sport 8443"
            with tempfile.TemporaryDirectory() as tmp:
                out_file = Path(tmp) / "up.sh"
                driver = (
                    f'TUN_ID=28\nIFNAME=tcptun28\nMTU=1400\nLOCAL_TUN="10.88.28.1/30"\n'
                    f'IF_WAN="{if_wan}"\nPORT=8443\nLOCAL_REAL="{local_real}"\nREMOTE_REAL="{remote_real}"\n'
                    f'LOCAL_SPOOF="{local_spoof}"\nREMOTE_SPOOF="{remote_spoof}"\n'
                    f'IN_PORT_MATCH="{in_m}"\nOUT_PORT_MATCH="{out_m}"\n'
                    f'NFT_SPOOF_TABLE="xfwd_tcptun_28_spoof"\n'
                    f'DO_IN_SPOOF={do_in}\nDO_OUT_SPOOF={do_out}\n'
                    f'UP_SCRIPT="{out_file.as_posix()}"\n'
                    f'cat <<EOF >"$UP_SCRIPT"\n{up_template}\nEOF\n'
                )
                r = subprocess.run([bash_bin, "-e"], input=driver, capture_output=True, text=True, timeout=15)
                self.assertEqual(r.returncode, 0, r.stderr)
                chk = subprocess.run([bash_bin, "-n", str(out_file)], capture_output=True, text=True, timeout=15)
                self.assertEqual(chk.returncode, 0, chk.stderr)
                return out_file.read_text(encoding="utf-8")

        iran_up = _render_up("client", 1, 0, "eth0", "79.175.189.52", "206.71.158.26", "79.175.189.52", "194.225.152.28")
        self.assertIn('tcp sport 8443 iifname "eth0" ip saddr 194.225.152.28 ip daddr 79.175.189.52 ip saddr set 206.71.158.26 notrack', iran_up)
        self.assertIn('tcp sport 8443 iifname "eth0" ip saddr 206.71.158.26 ip daddr 79.175.189.52 notrack', iran_up)
        self.assertNotIn("chain postrouting", iran_up)
        self.assertIn("nft -c -f -", iran_up)
        self.assertIn("XFWD_TID=$(python3", iran_up)
        self.assertIn("ip link set dev tcptun28 txqueuelen 5000", iran_up)
        self.assertIn("ethtool -K tcptun28 tso off gso off gro off", iran_up)
        self.assertIn("net.core.rps_sock_flow_entries=32768", iran_up)
        self.assertIn('[ -z "$_cur" ] && [ -w "${_q}/rps_cpus" ]', iran_up)

        kharej_up = _render_up("server", 0, 1, "ens3", "206.71.158.26", "79.175.189.52", "194.225.152.28", "79.175.189.52")
        self.assertIn('tcp dport 8443 iifname "ens3" ip saddr 79.175.189.52 ip daddr 206.71.158.26 notrack', kharej_up)
        self.assertIn('tcp sport 8443 oifname "ens3" ip saddr 206.71.158.26 ip daddr 79.175.189.52 tcp flags & (syn|rst) == 0 ip saddr set 194.225.152.28', kharej_up)
        self.assertIn('ethtool -K "ens3" tx off', kharej_up)
        self.assertIn('ip link set dev "ens3" txqueuelen 10000', kharej_up)

        # Edge-case: empty IF_WAN still renders valid bash without syntax errors
        empty_wan_up = _render_up("client", 0, 0, "", "79.175.189.52", "206.71.158.29", "79.175.189.52", "206.71.158.29")
        self.assertIn('if [ -n "" ]; then', empty_wan_up)

        # Kernel tuning function invariants for optimize / install
        tuning_block = tcptun_sh.split("apply_kernel_tuning() {", 1)[1].split("\ninstall_tunnel()", 1)[0]
        self.assertIn("net.core.rps_sock_flow_entries = 32768", tuning_block)
        self.assertIn('ip link set dev "$_tdev" txqueuelen 5000', tuning_block)
        self.assertIn('ethtool -K "$_tdev" tso off gso off gro off', tuning_block)
        self.assertIn('[ -z "$_cur" ] && [ -w "${_q}/rps_cpus" ]', tuning_block)

        # All 4 tunnel scripts must avoid writing 99-xmanager-*.conf and delegate to XForwarder kernel_tuner.py
        for rel_path in (
            ("tunnels", "TCP-TUN", "tcptun.sh"),
            ("tunnels", "GRE-FOU", "fou.sh"),
            ("tunnels", "IPIP-FOU", "ipip-fou.sh"),
            ("tunnels", "ESP-Direct", "esp-tunnel.sh"),
        ):
            txt = (repo.joinpath(*rel_path)).read_text(encoding="utf-8")
            self.assertNotIn("> /etc/sysctl.d/99-xmanager-", txt, f"{rel_path} must not write 99-xmanager-*")
            self.assertNotIn(">/etc/sysctl.d/99-xmanager-", txt, f"{rel_path} must not write 99-xmanager-*")
            self.assertIn("kernel_tuner.py --apply", txt, f"{rel_path} must delegate to kernel_tuner.py --apply")
            self.assertIn("99-xforwarder.conf", txt, f"{rel_path} must respect 99-xforwarder.conf")
            self.assertIn("90-xmanager-", txt, f"{rel_path} must use 90- prefix on standalone hosts")

        for rel_path in (("tunnels", "GRE-FOU", "fou.sh"), ("tunnels", "IPIP-FOU", "ipip-fou.sh")):
            txt = (repo.joinpath(*rel_path)).read_text(encoding="utf-8")
            self.assertNotIn("tso on gso on gro on", txt, f"{rel_path} must enforce gro off, not gro on")
            self.assertIn('ethtool -K "${IF_WAN}" gro off', txt)
            self.assertIn("tx-checksumming:", txt)

        plain_up = _render_up("client", 0, 0, "eth0", "79.175.189.52", "206.71.158.29", "79.175.189.52", "206.71.158.29")
        self.assertIn('if [ "0" -eq 1 ] || [ "0" -eq 1 ]; then', plain_up)
        self.assertIn("nft delete table ip xfwd_tcptun_28_spoof", plain_up)

        # Edge-case validation: malformed IF_WAN or invalid spoof IPv4 must be rejected by _write_and_start_tcptun_service
        fn_body = tcptun_sh.split("validate_ipv4() {", 1)[1].split("\nread_input()", 1)[0]
        svc_fn = tcptun_sh.split("_write_and_start_tcptun_service() {", 1)[1].split("\nstatus_tunnel()", 1)[0]
        bad_wan_cmd = (
            'msg_err() { echo "$*" >&2; }\n'
            'validate_ipv4() {\n' + fn_body + '\n'
            '_write_and_start_tcptun_service() {\n' + svc_fn + '\n'
            '_write_and_start_tcptun_service 28 tcptun28 client 79.175.189.52 206.71.158.26 "eth0;bad" 8443 4 1 2 12 xor 1 79.175.189.52 194.225.152.28 psk "10.88.28.1/30" 10.88.28.2 1400\n'
        )
        r_bad_wan = subprocess.run([bash_bin], input=bad_wan_cmd, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(r_bad_wan.returncode, 0)
        self.assertIn("WAN interface", r_bad_wan.stderr)

        bad_spoof_cmd = (
            'msg_err() { echo "$*" >&2; }\n'
            'validate_ipv4() {\n' + fn_body + '\n'
            '_write_and_start_tcptun_service() {\n' + svc_fn + '\n'
            '_write_and_start_tcptun_service 28 tcptun28 server 206.71.158.26 79.175.189.52 ens3 8443 4 1 2 12 xor 1 "999.1.1.1" 79.175.189.52 psk "10.88.28.2/30" 10.88.28.1 1400\n'
        )
        r_bad_spoof = subprocess.run([bash_bin], input=bad_spoof_cmd, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(r_bad_spoof.returncode, 0)
        self.assertIn("local spoof IPv4", r_bad_spoof.stderr)

    def test_tcptun_rebuild_overrides_clear_spoof_and_ui_forms(self):
        """Verifies Rebuild modal/API overrides, explicit spoof clearing, paired discovery fields, and Create/Rebuild UI forms."""
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from core import tunnel_discovery, tunnel_manager

        # 1. _parse_tunnel_action_spec validates and forwards all TCP-TUN & spoof overrides
        ok_spec, err_spec, spec = tunnel_manager._parse_tunnel_action_spec({
            "action": "rebuild",
            "protocol": "tcp_tun",
            "pair_id": "tcp_tun:primary:10->kh-sec:10",
            "iran": {"node_id": "primary", "id": 10},
            "kharej": {"node_id": "kh-sec", "id": 10},
            "mtu": 1380, "port": 8443,
            "streams": 4, "race": 1, "race_small": 2, "stream_ttl": 12,
            "obfs": "xor", "ecmp_guard": 1,
            "local_spoof": "198.51.100.1", "remote_spoof": "194.225.152.10",
        })
        self.assertTrue(ok_spec, err_spec)
        self.assertEqual(spec["overrides"]["obfs"], "xor")
        self.assertEqual(spec["overrides"]["remote_spoof"], "194.225.152.10")

        for bad_ov in (
            {"obfs": "rc4"},
            {"ecmp_guard": "not_int"},
            {"local_spoof": 12345},
            {"streams": True},
        ):
            ok_b, _, _ = tunnel_manager._parse_tunnel_action_spec({
                "action": "rebuild", "protocol": "tcp_tun",
                "iran": {"node_id": "primary", "id": 10},
                "kharej": {"node_id": "kh-sec", "id": 10},
                **bad_ov,
            })
            self.assertFalse(ok_b, f"Expected override rejection for {bad_ov}")

        # 2. _collect_rebuild_cfg honors explicit "" spoof clear AND preserves pair_discovered_tunnels fields
        with tempfile.TemporaryDirectory() as tmp:
            nodes_file = os.path.join(tmp, "nodes.json")
            tun_file = os.path.join(tmp, "tunnels.json")
            ssh_dir = os.path.join(tmp, "ssh")
            os.makedirs(ssh_dir, exist_ok=True)
            with open(nodes_file, "w", encoding="utf-8") as f:
                json.dump([
                    {"id": "primary", "label": "primary", "host": "198.51.100.1", "profile": {"wan_iface": "eth0"}},
                    {"id": "kh-sec", "label": "kh-sec", "host": "203.0.113.26", "auth_type": "key", "profile": {"wan_iface": "ens3"}},
                ], f)
            with open(tun_file, "w", encoding="utf-8") as f:
                json.dump([], f)

            ir_ep = {
                "node_id": "primary", "id": 10, "protocol": "tcp_tun", "ifname": "tcptun10", "role": "iran",
                "local_real": "198.51.100.1", "remote_real": "203.0.113.26",
                "local_tun": "10.88.10.1/30", "remote_tun": "10.88.10.2", "subnet_prefix": "10.88.10",
                "mtu": 1400, "port": 8443,
                "streams": 4, "race": 1, "race_small": 2, "stream_ttl": 12, "obfs": "xor", "ecmp_guard": 1,
                "local_spoof": "198.51.100.1", "remote_spoof": "194.225.152.10",
                "status": "active", "link_up": True,
            }
            kh_ep = {
                **ir_ep, "node_id": "kh-sec", "role": "kharej",
                "local_real": "203.0.113.26", "remote_real": "198.51.100.1",
                "local_tun": "10.88.10.2/30", "remote_tun": "10.88.10.1",
                "local_spoof": "194.225.152.10", "remote_spoof": "198.51.100.1",
            }
            paired = tunnel_discovery.pair_discovered_tunnels(
                [ir_ep, kh_ep], [],
                {"primary": {"id": "primary", "host": "198.51.100.1"}, "kh-sec": {"id": "kh-sec", "host": "203.0.113.26"}},
            )
            self.assertEqual(len(paired), 1)
            self.assertEqual(paired[0]["obfs"], "xor")
            self.assertEqual(paired[0]["stream_ttl"], 12)
            self.assertEqual(paired[0]["remote_spoof"], "194.225.152.10")

            # Explicitly clearing spoof in Rebuild modal ("" + "") must override old metadata and clear spoof
            with patch("core.tunnel_manager._read_endpoint_rebuild_metadata", side_effect=[
                {"local_tun": "10.88.10.1/30", "local_spoof": "198.51.100.1", "remote_spoof": "194.225.152.10", "obfs": "xor", "ecmp_guard": "1", "stream_ttl": "12", "psk": "xfwd-test-key"},
                {"local_tun": "10.88.10.2/30", "local_spoof": "194.225.152.10", "remote_spoof": "198.51.100.1", "obfs": "xor", "ecmp_guard": "1", "stream_ttl": "12", "psk": "xfwd-test-key"},
            ]):
                ok_clr, err_clr, clr_cfg = tunnel_manager._collect_rebuild_cfg(
                    paired[0], [("primary", 10), ("kh-sec", 10)], "tcp_tun", paired[0]["pair_id"],
                    {"local_spoof": "", "remote_spoof": "", "obfs": "none", "ecmp_guard": 0, "stream_ttl": 0},
                    nodes_path_override=nodes_file, tunnels_path_override=tun_file, ssh_dir_override=ssh_dir,
                )
            self.assertTrue(ok_clr, err_clr)
            self.assertEqual(clr_cfg["local_spoof"], "")
            self.assertEqual(clr_cfg["remote_spoof"], "")
            self.assertEqual(clr_cfg["obfs"], "none")
            self.assertEqual(clr_cfg["ecmp_guard"], 0)
            self.assertEqual(clr_cfg["stream_ttl"], 0)

        # 3. Create Wizard & Rebuild Modal HTML/JS/i18n invariants
        repo = Path(__file__).resolve().parent.parent
        html = (repo / "web" / "index.html").read_text(encoding="utf-8")
        tunnels_js = (repo / "web" / "js" / "modules" / "tunnels.js").read_text(encoding="utf-8")
        i18n_js = (repo / "web" / "js" / "modules" / "i18n.js").read_text(encoding="utf-8")
        for el_id in (
            "btnWizHalfSpoof", "wizTcpObfs", "wizStreamTtl", "wizEcmpGuard",
            "rebSpoofGroup", "rebLocalSpoof", "rebRemoteSpoof", "btnRebHalfSpoof", "btnRebClearSpoof",
            "rebTcpTunGroup", "rebStreams", "rebRace", "rebRaceSmall", "rebStreamTtl", "rebTcpObfs", "rebEcmpGuard",
        ):
            self.assertIn(el_id, html)
            self.assertIn(el_id, tunnels_js)
        for key in ("tunnels.wiz_fill_half_spoof", "tunnels.reb_clear_spoof", "tunnels.wiz_stream_ttl", "tunnels.wiz_tcp_obfs", "tunnels.wiz_ecmp_guard"):
            self.assertEqual(i18n_js.count(f'"{key}"'), 2)

    def test_tunnel_specs_details_discovery_and_ui(self):
        """Verifies enriched protocol/spoof/WAN discovery and Tunnel Details UI across Canvas, Cards, Modal, CSS, and i18n."""
        from pathlib import Path
        from core import tunnel_discovery

        # 1. Discovery script & pairing attach all spec fields without exposing raw secrets
        script = tunnel_discovery._NODE_DISCOVERY_SCRIPT
        for expected_field in ('"if_wan"', '"if_id"', '"gre_key"', '"local_spoof"', '"remote_spoof"'):
            self.assertIn(expected_field, script)
        self.assertNotIn('"psk"', script)

        gre_ir = {
            "node_id": "primary", "id": 14, "protocol": "gre_fou", "ifname": "gre14", "role": "iran",
            "local_real": "198.51.100.1", "remote_real": "203.0.113.14", "if_wan": "eth0",
            "local_tun": "10.89.14.1/30", "remote_tun": "10.89.14.2", "subnet_prefix": "10.89.14",
            "mtu": 1392, "port": 4514, "gre_key": 14,
            "local_spoof": "198.51.100.1", "remote_spoof": "194.225.152.14",
            "service": "gre-tunnel-14.service", "status": "active", "link_up": True,
        }
        gre_kh_unpaired = {
            "node_id": "kh-only", "id": 15, "protocol": "tcp_tun", "ifname": "tcptun15", "role": "kharej",
            "mode": "server", "local_real": "203.0.113.99", "remote_real": "198.51.100.99", "if_wan": "ens3",
            "local_tun": "10.88.15.2/30", "remote_tun": "10.88.15.1", "subnet_prefix": "10.88.15",
            "mtu": 1400, "port": 8443, "streams": 4, "race": 1, "race_small": 2,
            "stream_ttl": 12, "obfs": "xor", "ecmp_guard": 1,
            "local_spoof": "194.225.152.15", "remote_spoof": "198.51.100.99",
            "service": "tcptun-tunnel-15.service", "status": "active", "link_up": True,
        }
        esp_ir = {
            "node_id": "primary", "id": 22, "protocol": "esp_direct", "ifname": "esp22", "role": "iran",
            "mode": "xforwarder", "if_id": "0x4266", "if_wan": "eth0",
            "local_real": "198.51.100.1", "remote_real": "203.0.113.22",
            "local_tun": "10.87.22.1/30", "remote_tun": "10.87.22.2", "subnet_prefix": "10.87.22",
            "mtu": 1400, "port": 4501, "encap": "yes", "local_port": 4502, "remote_port": 45260,
            "service": "esp-tunnel-22.service", "status": "active", "link_up": True,
        }
        paired = tunnel_discovery.pair_discovered_tunnels(
            [gre_ir, gre_kh_unpaired, esp_ir], [],
            {
                "primary": {"id": "primary", "host": "198.51.100.1"},
                "kh-only": {"id": "kh-only", "host": "203.0.113.99"},
            },
        )
        by_id = {p["pair_id"]: p for p in paired}
        self.assertEqual(by_id["gre_fou:primary:14"].get("gre_key"), 14)
        self.assertEqual(by_id["gre_fou:primary:14"].get("remote_spoof"), "194.225.152.14")
        # Unpaired Kharej endpoints also inherit protocol-specific fields cleanly and preserve Iran/Kharej spoof direction
        self.assertEqual(by_id["tcp_tun:kh-only:15"].get("streams"), 4)
        self.assertEqual(by_id["tcp_tun:kh-only:15"].get("obfs"), "xor")
        self.assertEqual(by_id["tcp_tun:kh-only:15"].get("local_spoof"), "198.51.100.99")
        self.assertEqual(by_id["tcp_tun:kh-only:15"].get("remote_spoof"), "194.225.152.15")
        self.assertEqual(by_id["esp_direct:primary:22"].get("mode"), "xforwarder")
        self.assertEqual(by_id["esp_direct:primary:22"].get("if_id"), "0x4266")

        # Unit fallback extracts LOCAL_SPOOF / REMOTE_SPOOF / IF_WAN safely via extract_tcptun_up_info
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            up_file = os.path.join(tmp, "tcptun-up-28.sh")
            with open(up_file, "w", encoding="utf-8") as uf:
                uf.write("LOCAL_TUN='10.88.28.1/30'\nMTU=1400\nLOCAL_SPOOF='198.51.100.1'\nREMOTE_SPOOF='194.225.152.28'\nIF_WAN='eth0'\n")
            ns = {}
            script_body = script.split("python3 - <<'PY' 2>/dev/null || true\n", 1)[1].split("\nresults = []", 1)[0]
            exec(script_body, ns)
            ltun, mtu_val, extra = ns["extract_tcptun_up_info"]([up_file])
            self.assertEqual(ltun, "10.88.28.1/30")
            self.assertEqual(mtu_val, 1400)
            self.assertEqual(extra.get("REMOTE_SPOOF"), "194.225.152.28")
            self.assertEqual(extra.get("IF_WAN"), "eth0")

        # 2. UI elements, Canvas node details button, Inspector chips, Card footer, Modal, CSS, and i18n parity
        repo = Path(__file__).resolve().parent.parent
        html = (repo / "web" / "index.html").read_text(encoding="utf-8")
        app_js = (repo / "web" / "app.js").read_text(encoding="utf-8")
        tunnels_js = (repo / "web" / "js" / "modules" / "tunnels.js").read_text(encoding="utf-8")
        canvas_js = (repo / "web" / "js" / "modules" / "tunnels_canvas.js").read_text(encoding="utf-8")
        modals_css = (repo / "web" / "css" / "modals.css").read_text(encoding="utf-8")
        comp_css = (repo / "web" / "css" / "components.css").read_text(encoding="utf-8")
        rtl_css = (repo / "web" / "css" / "rtl.css").read_text(encoding="utf-8")
        i18n_js = (repo / "web" / "js" / "modules" / "i18n.js").read_text(encoding="utf-8")

        for el_id in (
            "tunnelDetailsModal", "tunnelDetailsTitle", "tunnelDetailsSub",
            "tunnelDetailsBody", "btnCloseTunnelDetails", "btnDoneTunnelDetails",
            "btnCopyTunnelSpecs", "btnDetailsRebuildTunnel",
        ):
            self.assertIn(el_id, html)
            self.assertIn(el_id, tunnels_js)

        self.assertIn("openTunnelDetailsModal", app_js)
        self.assertIn("window.openTunnelDetailsModal", app_js)
        self.assertIn("openTunnelDetailsModal", tunnels_js)
        self.assertIn("export function buildTunnelSpecModel", canvas_js)
        self.assertIn("n8n-node-spec-btn", canvas_js)
        self.assertIn('data-act="tunnel-details"', canvas_js)
        self.assertIn("onInspectTunnel", canvas_js)
        self.assertIn("onInspectTunnel", tunnels_js)
        self.assertIn("stripSecretFields", canvas_js)

        self.assertIn(".n8n-node-spec-btn", comp_css)
        self.assertIn(".tun-spec-grid", modals_css)
        self.assertIn(".tun-spec-ep-card", modals_css)
        self.assertIn(".tun-spec-v.ltr-mono", rtl_css)

        for key in (
            "tunnels.btn_details", "tunnels.btn_details_hint", "tunnels.details_title",
            "tunnels.details_sub", "tunnels.details_sub_named", "tunnels.details_copy_json",
            "tunnels.spec_iran_spoof", "tunnels.spec_kharej_spoof", "tunnels.spec_gre_key",
            "tunnels.spec_ike_port",
        ):
            self.assertEqual(i18n_js.count(f'"{key}"'), 2)


class TestUdpRotateProtocol(unittest.TestCase):
    def test_udp_rotate_registry_and_files_exist(self):
        from pathlib import Path
        from core import tunnel_discovery
        self.assertIn("udp_rotate", tunnel_discovery.TUNNEL_PROTOCOLS)
        meta = tunnel_discovery.TUNNEL_PROTOCOLS["udp_rotate"]
        self.assertEqual(meta["if_prefix"], "udptun")
        self.assertEqual(meta["subnet_base"], "10.89")
        self.assertEqual(meta["default_port"], 8450)
        repo = Path(__file__).resolve().parent.parent
        self.assertTrue((repo / "tunnels" / "UDP-ROTATE" / "udptun.c").is_file())
        self.assertTrue((repo / "tunnels" / "UDP-ROTATE" / "udptun.sh").is_file())

    def test_udp_rotate_validation_and_install_command(self):
        from core import tunnel_manager
        ok, err, clean = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "udp_rotate",
            "iran_node_id": "primary",
            "kharej_node_id": "node-1",
            "iran_public_ip": "198.51.100.10",
            "kharej_public_ip": "203.0.113.20",
            "tunnel_id": 25,
            "port": 8450,
            "half_spoof": True,
            "rotate_bytes": 16384,
            "rotate_pkts": 20,
            "rotate_ms": 1500,
            "race_small": 2,
            "obfs": "xor",
            "psk": "xfwd-test-25",
        })
        self.assertTrue(ok, err)
        self.assertEqual(clean["subnet_prefix"], "10.89.25")
        self.assertEqual(clean["remote_spoof"], "194.225.152.25")

        cmd_ir = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/UDP-ROTATE/udptun.sh", "iran", clean)
        cmd_kh = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/UDP-ROTATE/udptun.sh", "kharej", clean)
        self.assertIn("--rotate-bytes 16384", cmd_ir)
        self.assertIn("--race-small 2", cmd_ir)
        self.assertIn("--obfs xor", cmd_ir)
        self.assertIn("--remote-spoof 194.225.152.25", cmd_ir)
        self.assertIn("--local-spoof 194.225.152.25", cmd_kh)

    def test_reverse_direction_and_half_spoof_both_protocols(self):
        from core import tunnel_manager
        for proto, port in (("tcp_tun", 8451), ("udp_rotate", 8450)):
            ok, err, clean = tunnel_manager.validate_create_tunnel_payload({
                "protocol": proto,
                "direction": "reverse",
                "iran_node_id": "primary",
                "kharej_node_id": "node-1",
                "iran_public_ip": "198.51.100.10",
                "kharej_public_ip": "203.0.113.20",
                "tunnel_id": 25,
                "port": port,
                "half_spoof": True,
                "psk": "xfwd-rev-25",
            })
            self.assertTrue(ok, f"{proto}: {err}")
            self.assertEqual(clean["direction"], "reverse")
            self.assertEqual(clean["remote_spoof"], "194.225.152.25")
            cmd_ir = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/x.sh", "iran", clean)
            cmd_kh = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/x.sh", "kharej", clean)
            self.assertIn("--direction reverse", cmd_ir)
            self.assertIn("--direction reverse", cmd_kh)
            self.assertIn("--remote-spoof 194.225.152.25", cmd_ir)
            self.assertIn("--local-spoof 194.225.152.25", cmd_kh)

    def test_udp_rotate_and_direction_edge_cases(self):
        from core import tunnel_manager
        base = {
            "protocol": "udp_rotate",
            "iran_node_id": "primary",
            "kharej_node_id": "node-1",
            "iran_public_ip": "198.51.100.10",
            "kharej_public_ip": "203.0.113.20",
            "tunnel_id": 25,
            "port": 8450,
            "psk": "xfwd-valid-25",
        }
        # Invalid direction
        ok, err, _ = tunnel_manager.validate_create_tunnel_payload({**base, "direction": "invalid"})
        self.assertFalse(ok)
        self.assertIn("direction", err)

        # Invalid rotate_bytes (too small / bool)
        ok, _, _ = tunnel_manager.validate_create_tunnel_payload({**base, "rotate_bytes": 512})
        self.assertFalse(ok)
        ok, _, _ = tunnel_manager.validate_create_tunnel_payload({**base, "rotate_bytes": True})
        self.assertFalse(ok)

        # Invalid race_small / obfs / PSK injection
        ok, _, _ = tunnel_manager.validate_create_tunnel_payload({**base, "race_small": 3})
        self.assertFalse(ok)
        ok, _, _ = tunnel_manager.validate_create_tunnel_payload({**base, "obfs": "aes"})
        self.assertFalse(ok)
        ok, _, _ = tunnel_manager.validate_create_tunnel_payload({**base, "psk": "bad;rm -rf /"})
        self.assertFalse(ok)

        # i18n parity check for new keys
        from pathlib import Path
        i18n_js = (Path(__file__).resolve().parent.parent / "web" / "js" / "modules" / "i18n.js").read_text(encoding="utf-8")
        for key in ("tunnels.proto_udprotate_name", "tunnels.proto_udprotate_desc", "tunnels.wiz_direction", "tunnels.dir_direct", "tunnels.dir_reverse"):
            self.assertEqual(i18n_js.count(f'"{key}"'), 2)

    def test_esp_direct_reverse_direction_and_ui_sync(self):
        from core import tunnel_manager
        ok, err, clean = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "esp_direct",
            "iran_node_id": "primary",
            "kharej_node_id": "node-1",
            "iran_public_ip": "198.51.100.10",
            "kharej_public_ip": "203.0.113.20",
            "tunnel_id": 27,
            "encap": "yes",
            "direction": "reverse",
            "psk": "a" * 64,
        })
        self.assertTrue(ok, err)
        self.assertEqual(clean["direction"], "reverse")
        cmd = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/ESP-Direct/esp-tunnel.sh", "kharej", clean)
        self.assertIn("--direction reverse", cmd)

        from pathlib import Path
        root = Path(__file__).resolve().parent.parent
        esp_sh = (root / "tunnels" / "ESP-Direct" / "esp-tunnel.sh").read_text(encoding="utf-8")
        self.assertIn("--direction)", esp_sh)
        stats_js = (root / "web" / "js" / "modules" / "stats.js").read_text(encoding="utf-8")
        self.assertIn("tunnel-dir-tag", stats_js)
        canvas_js = (root / "web" / "js" / "modules" / "tunnels_canvas.js").read_text(encoding="utf-8")
        self.assertIn("⇄ Reverse", canvas_js)

        # Invalid direction on esp_direct must be rejected
        ok_bad, err_bad, _ = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "esp_direct",
            "iran_node_id": "primary",
            "kharej_node_id": "node-1",
            "iran_public_ip": "198.51.100.10",
            "kharej_public_ip": "203.0.113.20",
            "tunnel_id": 27,
            "direction": "sideways",
            "psk": "a" * 64,
        })
        self.assertFalse(ok_bad)
        self.assertIn("direction", err_bad)

        # Overview _discover_tunnel_directions edge cases (un-IP'd iface skipped, empty input safe)
        from core import system_info, tunnel_discovery
        self.assertEqual(system_info._discover_tunnel_directions([], {}), {})
        self.assertIn("Invalid --direction", esp_sh)

        # parse_node_tunnels_output + merge_tunnel_pairs must preserve direction="reverse"
        eps = tunnel_discovery.parse_node_tunnels_output(
            '[{"id": 27, "protocol": "esp_direct", "role": "iran", "local_tun": "10.87.27.1/30", "direction": "reverse", "encap": "yes", "status": "active", "link_up": true}]',
            "primary",
            "Iran",
        )
        self.assertEqual(eps[0]["direction"], "reverse")
        merged = tunnel_discovery.pair_discovered_tunnels(eps, [])
        self.assertEqual(merged[0]["direction"], "reverse")

    def test_esp_pmap_local_real_scoping_and_tcptun_rx_watchdog(self):
        """Verifies multi-IP xfwd_esp_pmap scoping in esp-tunnel.sh and runtime-escaped rx_bytes guard in tcptun.sh."""
        from pathlib import Path
        import re

        root = Path(__file__).resolve().parent.parent
        esp_sh = (root / "tunnels" / "ESP-Direct" / "esp-tunnel.sh").read_text(encoding="utf-8")

        # 1) xfwd_esp_pmap must validate LOCAL_REAL and scope prerouting/output/postrouting + conntrack to LOCAL_REAL
        self.assertIn(r'[[ "\${LOCAL_REAL:-}" =~ ^[0-9]+(\.[0-9]+){3}$ ]]', esp_sh)
        self.assertIn(r'ip saddr \${REMOTE_REAL} ip daddr \${LOCAL_REAL} udp sport \${REMOTE_PORT} udp dport \${LOCAL_PORT}', esp_sh)
        self.assertIn(r'ip saddr \${LOCAL_REAL} ip daddr \${REMOTE_REAL} udp sport \${CHARON_NAT_T} udp dport \${REMOTE_PORT} notrack', esp_sh)
        self.assertIn(r'ip saddr \${LOCAL_REAL} ip daddr \${REMOTE_REAL} udp sport \${CHARON_NAT_T} udp dport \${REMOTE_PORT} udp checksum 0', esp_sh)
        self.assertIn(r'conntrack -D -s "\${REMOTE_REAL}" -p udp -d "\${LOCAL_REAL}" --dport "\${LOCAL_PORT}"', esp_sh)
        self.assertIn(r'conntrack -D -s "\${REMOTE_REAL}" -p udp -d "\${LOCAL_REAL}" --dport "\${CHARON_NAT_T}"', esp_sh)
        self.assertIn(r'conntrack -D -d "\${REMOTE_REAL}" -p udp -s "\${LOCAL_REAL}" --dport "\${REMOTE_PORT}"', esp_sh)

        # 2) tcptun.sh watchdog heredoc (unquoted <<EOF) must escape $(cat ...) and $rx1/$rx2 for runtime execution
        tcptun_sh = (root / "tunnels" / "TCP-TUN" / "tcptun.sh").read_text(encoding="utf-8")
        wd_match = re.search(
            r'cat <<EOF >"\$\{SYSTEMD_DIR\}/tcptun-watchdog-\$\{TUN_ID\}\.service"(.*?)^EOF$',
            tcptun_sh,
            re.DOTALL | re.MULTILINE,
        )
        self.assertIsNotNone(wd_match, "tcptun-watchdog systemd heredoc block not found")
        wd_block = wd_match.group(1)
        self.assertIn(r'rx1=\$(cat /sys/class/net/${IFNAME}/statistics/rx_bytes 2>/dev/null || echo 0)', wd_block)
        self.assertIn(r'rx2=\$(cat /sys/class/net/${IFNAME}/statistics/rx_bytes 2>/dev/null || echo 0)', wd_block)
        self.assertNotIn("rx1=$(cat", wd_block)
        self.assertNotIn("rx2=$(cat", wd_block)
        self.assertIn(r'[[ "\$rx1" =~ ^[0-9]+$ && "\$rx2" =~ ^[0-9]+$ && "\$rx2" -gt "\$rx1" ]]', wd_block)
        self.assertIn("if ! ip link show ${IFNAME}", wd_block)
        self.assertIn("systemctl restart tcptun-tunnel-${TUN_ID}.service", wd_block)

        # 3) tcptun.c stability invariants: TCP_USER_TIMEOUT, uncongested spillover, ICMP RR, ECMP min-age, server grace, tcp_max_orphans
        tcptun_c = (root / "tunnels" / "TCP-TUN" / "tcptun.c").read_text(encoding="utf-8")
        self.assertIn("#define TCP_USER_TIMEOUT_MS 10000", tcptun_c)
        self.assertIn("setsockopt(fd, IPPROTO_TCP, TCP_USER_TIMEOUT", tcptun_c)
        self.assertIn("if (proto != 6 && proto != 17)", tcptun_c)
        self.assertIn("pick_uncongested_pos(", tcptun_c)
        self.assertIn("#define SERVER_EXCESS_GRACE_SECS 5", tcptun_c)
        self.assertIn("#define ECMP_MIN_AGE_SECS 2", tcptun_c)
        self.assertIn("if (g_num_streams >= 4 && fast_cnt < 2)", tcptun_c)
        self.assertIn("net.ipv4.tcp_max_orphans=262144", tcptun_sh)
        kt_py = (root / "core" / "kernel_tuner.py").read_text(encoding="utf-8")
        self.assertIn('"net.ipv4.tcp_max_orphans = 262144"', kt_py)

    def test_tcptun_dpi_padding_jitter_xor64_and_monotonic_clock(self):
        """Verifies anti-DPI handshake padding, TTL jitter, 64-bit XOR fast path, monotonic timers, and LF endings."""
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        raw_bytes = (root / "tunnels" / "TCP-TUN" / "tcptun.c").read_bytes()
        self.assertNotIn(b"\r\n", raw_bytes, "tcptun.c must keep LF-only line endings")
        tcptun_c = raw_bytes.decode("utf-8")

        # 1) Monotonic clock helper for timers (only fill_random_nonce retains time(NULL) entropy fallback)
        self.assertIn("static time_t monotonic_secs(void)", tcptun_c)
        self.assertIn("clock_gettime(CLOCK_MONOTONIC", tcptun_c)
        self.assertGreaterEqual(tcptun_c.count("monotonic_secs()"), 4)
        self.assertEqual(tcptun_c.count("time(NULL)"), 2)  # monotonic_secs fallback + fill_random_nonce

        # 2) 64-bit little-endian fast path in obfs_xor_inplace
        self.assertIn("__ORDER_LITTLE_ENDIAN__", tcptun_c)
        self.assertIn("w ^= ctx->state;", tcptun_c)

        # 3) Variable zero-length handshake padding under OBFS_XOR + TTL rotation jitter
        self.assertIn("size_t pad_frames = (size_t)((r % 40U) + 1U);", tcptun_c)
        self.assertIn("uint8_t pad[40 * PKT_HDR_LEN];", tcptun_c)
        self.assertIn("static uint64_t g_jitter_seq = 0;", tcptun_c)

    def test_tcptun_multiport_span_cooldown_and_dedup_resync(self):
        """Verifies --port-span multi-port spreading, cooldown blacklisting, dedup stale_streak recovery, and tcptun.sh support."""
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        c_bytes = (root / "tunnels" / "TCP-TUN" / "tcptun.c").read_bytes()
        sh_bytes = (root / "tunnels" / "TCP-TUN" / "tcptun.sh").read_bytes()
        self.assertNotIn(b"\r\n", c_bytes, "tcptun.c must keep LF-only line endings")
        self.assertNotIn(b"\r\n", sh_bytes, "tcptun.sh must keep LF-only line endings")

        tcptun_c = c_bytes.decode("utf-8")
        tcptun_sh = sh_bytes.decode("utf-8")

        for marker in (
            "#define MAX_PORTS 16",
            "#define PORT_COOLDOWN_SECS 120",
            "#define PORT_HIGH_RTT_US 350000U",
            "static int pick_port_idx(time_t now, int avoid_idx)",
            "static void mark_port_bad(int port_idx, time_t now)",
            '"--port-span"',
            "g_port + g_port_span - 1 > 65535",
            "g_dedup.stale_streak",
            "(seq < 16384U && g_dedup.max_seq > 32768U) || g_dedup.stale_streak >= 128",
        ):
            self.assertIn(marker, tcptun_c)

        for sh_marker in (
            'PORT_SPAN="${21:-1}"',
            "PORT_SPAN=${PORT_SPAN}",
            'PORT_MATCH_EXPR="${PORT}-$((PORT + PORT_SPAN - 1))"',
            "--port-span ${PORT_SPAN}",
            '--port-span) CLI_PORT_SPAN="${2:-1}"; shift 2 ;;',
            '"port_span":%s',
            "--local-ip ${LOCAL_REAL}",
        ):
            self.assertIn(sh_marker, tcptun_sh)

        self.assertIn('"--local-ip"', tcptun_c)
        self.assertIn("bind(fd, (struct sockaddr *)&laddr, sizeof(laddr))", tcptun_c)
        disc_py = (root / "core" / "tunnel_discovery.py").read_text(encoding="utf-8")
        self.assertIn('"--mode", "--ifname", "--local-ip", "--remote", "--port", "--port-span"', disc_py)


class TestBackhaulProtocol(unittest.TestCase):
    def test_backhaul_registry_and_files_exist(self):
        from pathlib import Path
        from core import tunnel_discovery
        self.assertIn("backhaul", tunnel_discovery.TUNNEL_PROTOCOLS)
        meta = tunnel_discovery.TUNNEL_PROTOCOLS["backhaul"]
        self.assertEqual(meta["if_prefix"], "bh")
        self.assertEqual(meta["subnet_base"], "10.90")
        self.assertEqual(meta["default_port"], 8443)
        repo = Path(__file__).resolve().parent.parent
        self.assertTrue((repo / "tunnels" / "BACKHAUL" / "backhaul.sh").is_file())
        self.assertTrue((repo / "tunnels" / "BACKHAUL" / "go.mod").is_file())
        self.assertTrue((repo / "tunnels" / "BACKHAUL" / "cmd" / "backhaul" / "main.go").is_file())
        self.assertTrue((repo / "tunnels" / "BACKHAUL" / "internal" / "ipx" / "runtime_linux.go").is_file())

    def test_backhaul_validation_and_install_command(self):
        from core import tunnel_manager
        ok, err, clean = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "backhaul",
            "iran_node_id": "primary",
            "kharej_node_id": "node-1",
            "iran_public_ip": "198.51.100.10",
            "kharej_public_ip": "203.0.113.20",
            "tunnel_id": 12,
            "port": 8443,
            "encapsulation": "ipx",
            "ipx_profile": "udp",
            "half_spoof": True,
            "direction": "reverse",
            "psk": "xfwd-bh-12",
        })
        self.assertTrue(ok, err)
        self.assertEqual(clean["subnet_prefix"], "10.90.12")
        self.assertEqual(clean["encapsulation"], "ipx")
        self.assertEqual(clean["ipx_profile"], "udp")
        self.assertEqual(clean["remote_spoof"], "194.225.152.12")

        cmd_ir = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/BACKHAUL/backhaul.sh", "iran", clean)
        cmd_kh = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/BACKHAUL/backhaul.sh", "kharej", clean)
        self.assertIn("--encapsulation ipx", cmd_ir)
        self.assertIn("--ipx-profile udp", cmd_ir)
        self.assertIn("--direction reverse", cmd_ir)
        self.assertIn("--remote-spoof 194.225.152.12", cmd_ir)
        self.assertIn("--local-spoof 194.225.152.12", cmd_kh)

    def test_backhaul_invalid_options_rejected(self):
        from core import tunnel_manager
        base = {
            "protocol": "backhaul",
            "iran_node_id": "primary",
            "kharej_node_id": "node-1",
            "iran_public_ip": "198.51.100.10",
            "kharej_public_ip": "203.0.113.20",
            "tunnel_id": 12,
            "port": 8443,
            "psk": "xfwd-bh-12",
        }
        ok, _, _ = tunnel_manager.validate_create_tunnel_payload({**base, "encapsulation": "quic"})
        self.assertFalse(ok)
        ok, _, _ = tunnel_manager.validate_create_tunnel_payload({**base, "ipx_profile": "sctp"})
        self.assertFalse(ok)
        ok, _, _ = tunnel_manager.validate_create_tunnel_payload({**base, "psk": "bad;rm -rf /"})
        self.assertFalse(ok)
        # Explicit raw IP spoof must be rejected when encapsulation is 'tcp'
        ok, err, _ = tunnel_manager.validate_create_tunnel_payload({
            **base, "encapsulation": "tcp", "local_spoof": "194.225.152.12",
        })
        self.assertFalse(ok)
        self.assertIn("IPX", err)
        # half_spoof with encapsulation='tcp' clears spoof cleanly
        ok, err, clean = tunnel_manager.validate_create_tunnel_payload({
            **base, "encapsulation": "tcp", "half_spoof": True,
        })
        self.assertTrue(ok, err)
        self.assertEqual(clean["local_spoof"], "")
        self.assertEqual(clean["remote_spoof"], "")

    def test_backhaul_discovery_pairing_recommendation_and_diagnostics(self):
        from core import tunnel_discovery, tunnel_manager
        stdout = json.dumps([{
            "id": 12, "protocol": "backhaul", "ifname": "bh12", "role": "iran", "mode": "client",
            "direction": "direct", "encapsulation": "ipx", "ipx_profile": "udp",
            "local_real": "198.51.100.10", "remote_real": "203.0.113.20",
            "local_tun": "10.90.12.1/30", "remote_tun": "10.90.12.2",
            "mtu": 1320, "port": 8443, "local_spoof": "198.51.100.10", "remote_spoof": "194.225.152.12",
            "service": "backhaul-bh-12.service", "status": "active", "link_up": True,
        }])
        eps = tunnel_discovery.parse_node_tunnels_output(stdout, "primary", "Iran")
        self.assertEqual(len(eps), 1)
        self.assertEqual(eps[0]["encapsulation"], "ipx")
        self.assertEqual(eps[0]["ipx_profile"], "udp")
        paired = tunnel_discovery.pair_discovered_tunnels(eps, [], {"primary": {"id": "primary", "label": "Iran"}})
        self.assertEqual(len(paired), 1)
        self.assertEqual(paired[0]["encapsulation"], "ipx")
        self.assertEqual(paired[0]["remote_spoof"], "194.225.152.12")

        rec = tunnel_discovery.recommend_tunnel_params(
            "backhaul",
            {"id": "primary", "host": "198.51.100.10", "profile": {"ram_mb": 2048, "cpu_cores": 2, "wan_mtu": 1500, "capabilities": {"backhaul": "ready"}}},
            {"id": "node-1", "host": "203.0.113.20", "profile": {"ram_mb": 2048, "cpu_cores": 2, "wan_mtu": 1500, "capabilities": {"backhaul": "ready"}}},
            [],
        )
        self.assertEqual(rec["encapsulation"], "ipx")
        self.assertEqual(rec["ipx_profile"], "udp")
        self.assertEqual(rec["subnet_prefix"], "10.90.1")

        # End-to-end diagnostic check: BH_UP=1 passes, BH_UP=0 fails with clear diagnosis
        def fake_runner_ok(*_a, **_kw):
            return SimpleNamespace(returncode=0, stdout="SVC=active\nLINK=1\nBH_UP=1\nPMTU_OK=1\n---PING---\n6 packets transmitted, 6 received, 0% packet loss\nrtt min/avg/max/mdev = 10.0/12.0/14.0/1.0 ms\n", stderr="")

        diag_ok = tunnel_manager.test_tunnel_end_to_end({
            "protocol": "backhaul",
            "iran": {"node_id": "primary", "id": 12, "ifname": "bh12", "remote_tun": "10.90.12.2", "mtu": 1320, "port": 8443},
        }, runner=fake_runner_ok)
        self.assertTrue(diag_ok["ok"])
        self.assertTrue(diag_ok["healthy"])

        def fake_runner_down(*_a, **_kw):
            return SimpleNamespace(returncode=0, stdout="SVC=active\nLINK=1\nBH_UP=0\nPMTU_OK=0\n---PING---\n6 packets transmitted, 0 received, 100% packet loss\n", stderr="")

        diag_down = tunnel_manager.test_tunnel_end_to_end({
            "protocol": "backhaul",
            "iran": {"node_id": "primary", "id": 12, "ifname": "bh12", "remote_tun": "10.90.12.2", "mtu": 1320, "port": 8443},
        }, runner=fake_runner_down)
        self.assertTrue(diag_down["ok"])
        self.assertFalse(diag_down["healthy"])
        self.assertTrue(any("Backhaul core process is not running" in d for d in diag_down["diagnosis"]))

    def test_tcptun_reverse_half_spoof_and_port_span_defaults(self):
        from core import tunnel_discovery, tunnel_manager
        rec = tunnel_discovery.recommend_tunnel_params(
            "tcp_tun",
            {"id": "primary", "host": "198.51.100.10", "profile": {"ram_mb": 2048, "cpu_cores": 2, "wan_mtu": 1500, "capabilities": {"tcp_tun": "ready"}}},
            {"id": "node-1", "host": "203.0.113.20", "profile": {"ram_mb": 2048, "cpu_cores": 2, "wan_mtu": 1500, "capabilities": {"tcp_tun": "ready"}}},
            [{"node_id": "primary", "protocol": "tcp_tun", "id": 20, "port": 8443, "port_span": 8, "subnet_prefix": "10.88.20"}],
        )
        self.assertEqual(rec["direction"], "reverse")
        self.assertTrue(rec["half_spoof"])
        self.assertEqual(rec["port_span"], 8)
        self.assertEqual(rec["streams"], 8)
        self.assertEqual(rec["race"], 1)
        self.assertEqual(rec["race_small"], 2)
        self.assertEqual(rec["stream_ttl"], 60)
        self.assertEqual(rec["obfs"], "xor")
        self.assertEqual(rec["ecmp_guard"], 1)
        self.assertEqual(rec["local_spoof"], "198.51.100.10")
        self.assertEqual(rec["remote_spoof"], "194.225.152.1")
        # Next free port must skip 8443..8450 span
        self.assertEqual(rec["port"], 8453)

        ok, err, clean = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "tcp_tun",
            "iran_node_id": "primary",
            "kharej_node_id": "node-1",
            "iran_public_ip": "198.51.100.10",
            "kharej_public_ip": "203.0.113.20",
            "tunnel_id": 20,
            "port": 8443,
            "port_span": 8,
            "streams": 8,
            "race": 1,
            "race_small": 2,
            "stream_ttl": 60,
            "obfs": "xor",
            "ecmp_guard": 1,
            "direction": "reverse",
            "half_spoof": True,
            "psk": "xfwd-test-20",
        })
        self.assertTrue(ok, err)
        self.assertEqual(clean["port_span"], 8)
        cmd = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/TCP-TUN/tcptun.sh", "iran", clean)
        self.assertIn("--port-span 8", cmd)
        self.assertIn("--stream-ttl 60", cmd)
        self.assertIn("--obfs xor", cmd)
        self.assertIn("--direction reverse", cmd)
        self.assertIn("--remote-spoof 194.225.152.20", cmd)

        # Reject out-of-range port_span or port overflow
        self.assertFalse(tunnel_manager.validate_create_tunnel_payload({
            "protocol": "tcp_tun", "iran_node_id": "primary", "kharej_node_id": "node-1",
            "iran_public_ip": "198.51.100.10", "kharej_public_ip": "203.0.113.20",
            "tunnel_id": 20, "port": 65530, "port_span": 8,
        })[0])

    def test_rebuild_direction_reverse_override_and_watchdog_env(self):
        """Verifies Rebuild preserves/switches direction to reverse across parse, deploy, managed JSON, and watchdog."""
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from core import ssh_nodes, tunnel_manager

        # 1. _parse_tunnel_action_spec must forward direction, port_span, encapsulation, ipx_profile
        ok_s, err_s, spec = tunnel_manager._parse_tunnel_action_spec({
            "action": "rebuild",
            "protocol": "esp_direct",
            "pair_id": "esp_direct:primary:8->kh-1:8",
            "iran": {"node_id": "primary", "id": 8},
            "kharej": {"node_id": "kh-1", "id": 8},
            "direction": "reverse",
            "encap": "no",
            "mtu": 1400,
        })
        self.assertTrue(ok_s, err_s)
        self.assertEqual(spec["overrides"]["direction"], "reverse")

        ok_bh, err_bh, spec_bh = tunnel_manager._parse_tunnel_action_spec({
            "action": "rebuild",
            "protocol": "backhaul",
            "iran": {"node_id": "primary", "id": 8},
            "kharej": {"node_id": "kh-1", "id": 8},
            "direction": "reverse",
            "encapsulation": "ipx",
            "ipx_profile": "gre",
        })
        self.assertTrue(ok_bh, err_bh)
        self.assertEqual(spec_bh["overrides"]["direction"], "reverse")
        self.assertEqual(spec_bh["overrides"]["encapsulation"], "ipx")
        self.assertEqual(spec_bh["overrides"]["ipx_profile"], "gre")

        for bad_ov in ({"direction": "sideways"}, {"direction": True}, {"encapsulation": "quic"}, {"ipx_profile": "sctp"}):
            ok_b, _, _ = tunnel_manager._parse_tunnel_action_spec({
                "action": "rebuild", "protocol": "esp_direct",
                "iran": {"node_id": "primary", "id": 8},
                "kharej": {"node_id": "kh-1", "id": 8},
                **bad_ov,
            })
            self.assertFalse(ok_b, f"Expected failure for {bad_ov}")

        # 2. Rebuild switching an existing direct ESP-Direct pair -> reverse must override managed & metadata
        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_path = os.path.join(tmpdir, "nodes.json")
            tunnels_path = os.path.join(tmpdir, "tunnels.json")
            ssh_dir = os.path.join(tmpdir, "ssh")
            os.makedirs(ssh_dir, exist_ok=True)
            ssh_nodes.save_nodes_store([
                {"id": "primary", "label": "Iran", "host": "198.51.100.1", "port": 22, "username": "root", "is_primary": True, "profile": {"wan_ips": ["198.51.100.1"], "wan_iface": "eth0"}},
                {"id": "kh-1", "label": "Kharej", "host": "203.0.113.2", "port": 22, "username": "root", "auth_mode": "password", "password": "pw", "is_primary": False, "profile": {"wan_ips": ["203.0.113.2"], "wan_iface": "ens3"}},
            ], nodes_path)
            pair_id = "esp_direct:primary:8->kh-1:8"
            tunnel_manager.save_managed_tunnels([{
                "pair_id": pair_id, "protocol": "esp_direct", "iran_node_id": "primary",
                "kharej_node_id": "kh-1", "tunnel_id": 8, "kharej_tunnel_id": 8,
                "subnet_prefix": "10.87.8", "mtu": 1400, "port": 4501, "encap": "no", "direction": "direct",
            }], tunnels_path)

            commands = []

            def fake_rebuild_run(nid, cmd, timeout=45.0, **kwargs):
                commands.append((nid, cmd))
                if "python3 -c" in cmd and "esp8" in cmd:
                    is_ir = (nid == "primary")
                    return {
                        "ok": True, "returncode": 0,
                        "stdout": json.dumps({
                            "local_real": "198.51.100.1" if is_ir else "203.0.113.2",
                            "remote_real": "203.0.113.2" if is_ir else "198.51.100.1",
                            "wan_iface": "eth0" if is_ir else "ens3",
                            "local_tun": "10.87.8.1/30" if is_ir else "10.87.8.2/30",
                            "remote_tun": "10.87.8.2" if is_ir else "10.87.8.1",
                            "mtu": "1400", "port": "4501", "mode": "xforwarder", "encap": "no",
                            "direction": "direct", "psk": "c" * 64,
                        }) + "\n",
                        "stderr": "",
                    }
                if "ping " in cmd:
                    return {"ok": True, "returncode": 0, "stdout": "5 packets transmitted, 5 received, 0% packet loss\nrtt min/avg/max/mdev = 40.0/41.0/42.0/0.5 ms\n", "stderr": ""}
                return {"ok": True, "returncode": 0, "stdout": "active\nESTABLISHED\n", "stderr": ""}

            with patch("core.tunnel_manager.discover_node_tunnels", return_value={"ok": True, "tunnels": []}), \
                 patch("core.tunnel_manager.run_node_command", side_effect=fake_rebuild_run), \
                 patch("core.tunnel_manager.sync_directory_to_node", return_value={"ok": True}):
                ok_reb, err_reb, res_reb = tunnel_manager.execute_tunnel_action(
                    {
                        "action": "rebuild",
                        "protocol": "esp_direct",
                        "pair_id": pair_id,
                        "iran": {"node_id": "primary", "id": 8},
                        "kharej": {"node_id": "kh-1", "id": 8},
                        "encap": "no",
                        "direction": "reverse",
                    },
                    nodes_path_override=nodes_path, tunnels_path_override=tunnels_path, ssh_dir_override=ssh_dir,
                )
            self.assertTrue(ok_reb, err_reb)
            self.assertEqual(res_reb["pair"]["direction"], "reverse")
            saved = tunnel_manager.load_managed_tunnels(tunnels_path)[0]
            self.assertEqual(saved["direction"], "reverse")
            ir_inst = [c for nid, c in commands if nid == "primary" and "--action install" in c]
            kh_inst = [c for nid, c in commands if nid == "kh-1" and "--action install" in c]
            self.assertTrue(ir_inst and "--direction reverse" in ir_inst[0])
            self.assertTrue(kh_inst and "--direction reverse" in kh_inst[0])

        # 3. esp-tunnel.sh watchdog & CLI JSON list must expose direction accurately
        repo = Path(__file__).resolve().parent.parent
        esp_raw = (repo / "tunnels" / "ESP-Direct" / "esp-tunnel.sh").read_bytes()
        self.assertNotIn(b"\r\n", esp_raw)
        esp_txt = esp_raw.decode("utf-8")
        wd_block = esp_txt.split("generate_watchdog()", 1)[1].split("write_systemd_units()", 1)[0]
        self.assertIn('DIRECTION="${DIRECTION:-direct}"', wd_block)
        list_block = esp_txt.split("cli_esp_list_json()", 1)[1].split("cli_esp_install()", 1)[0]
        self.assertIn('"direction":"%s"', list_block)
        self.assertIn("start_action", list_block)

        # 4. Transient swanctl initiate nudge failure on reverse ESP deploy must stay non-fatal
        def _fake_cmd_nudge_fail(nid, cmd, timeout=30.0, **kwargs):
            if "swanctl --initiate" in cmd:
                return {"ok": False, "returncode": 1, "stdout": "", "stderr": "initiate timed out"}
            return {"ok": True, "returncode": 0, "stdout": "active\n0% packet loss\nrtt min/avg/max/mdev = 20.0/21.0/22.0/0.5 ms\n", "stderr": ""}

        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_path = os.path.join(tmpdir, "nodes.json")
            tunnels_path = os.path.join(tmpdir, "tunnels.json")
            ssh_dir = os.path.join(tmpdir, "ssh")
            os.makedirs(ssh_dir, exist_ok=True)
            ssh_nodes.save_nodes_store([
                {"id": "primary", "label": "Iran", "host": "198.51.100.1", "port": 22, "username": "root", "is_primary": True, "profile": {"wan_ips": ["198.51.100.1"], "wan_iface": "eth0"}},
                {"id": "kh-1", "label": "Kharej", "host": "203.0.113.2", "port": 22, "username": "root", "auth_mode": "password", "password": "pw", "is_primary": False, "profile": {"wan_ips": ["203.0.113.2"], "wan_iface": "ens3"}},
            ], nodes_path)
            ok_v, err_v, clean_dep = tunnel_manager.validate_create_tunnel_payload({
                "protocol": "esp_direct", "iran_node_id": "primary", "kharej_node_id": "kh-1",
                "tunnel_id": 11, "subnet_prefix": "10.87.11", "mtu": 1400, "encap": "no", "direction": "reverse",
                "iran_public_ip": "198.51.100.1", "kharej_public_ip": "203.0.113.2",
            })
            self.assertTrue(ok_v, err_v)
            with patch("core.tunnel_manager.run_node_command", side_effect=_fake_cmd_nudge_fail), \
                 patch("core.tunnel_manager.sync_directory_to_node", return_value={"ok": True}):
                ok_dep, err_dep, res_dep = tunnel_manager.deploy_tunnel_pair_sync(
                    clean_dep,
                    nodes_path_override=nodes_path, tunnels_path_override=tunnels_path, ssh_dir_override=ssh_dir,
                )
            self.assertTrue(ok_dep, err_dep)
            self.assertEqual(res_dep["pair"]["direction"], "reverse")


class TestXhttpSplitRelay(unittest.TestCase):
    def test_xhttp_split_script_lf_and_go_files(self):
        repo = Path(__file__).resolve().parent.parent
        sh_raw = (repo / "tunnels" / "XHTTP-SPLIT" / "xhttp-split.sh").read_bytes()
        self.assertGreater(len(sh_raw), 1000)
        self.assertNotIn(b"\r\n", sh_raw)
        self.assertTrue((repo / "tunnels" / "XHTTP-SPLIT" / "go.mod").is_file())
        self.assertTrue((repo / "tunnels" / "XHTTP-SPLIT" / "cmd" / "xhttp-split" / "main.go").is_file())

    def test_recommend_and_validate_xhttp_split(self):
        self.assertIn("xhttp_split", tunnel_discovery.TUNNEL_PROTOCOLS)
        iran = {
            "id": "primary", "host": "198.51.100.10",
            "profile": {"ram_mb": 1024, "cpu_cores": 2, "wan_mtu": 1500, "virt": "openvz", "wan_iface": "eth0", "capabilities": {"xhttp_split": "ready"}},
        }
        kharej = {
            "id": "kh-1", "host": "203.0.113.20",
            "profile": {"ram_mb": 2048, "cpu_cores": 2, "wan_mtu": 1500, "virt": "kvm", "wan_iface": "ens3", "capabilities": {"xhttp_split": "ready"}},
        }
        rec = tunnel_discovery.recommend_tunnel_params("xhttp_split", iran, kharej)
        self.assertEqual(rec["blocking_errors"], [])
        self.assertEqual(rec["port"], 9443)
        self.assertEqual(rec["public_port"], 443)
        self.assertEqual(rec["download_port"], 8445)
        self.assertEqual(rec["route_path"], "/xhttp")
        self.assertEqual(rec["inbound_target"], "127.0.0.1:19101")
        self.assertEqual(rec["max_age"], 60)
        self.assertTrue(rec["prewarm"])

        ok, err, clean = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "xhttp_split",
            "iran_node_id": "primary",
            "kharej_node_id": "kh-1",
            "tunnel_id": 2,
            "iran_public_ip": "198.51.100.10",
            "kharej_public_ip": "203.0.113.20",
            "port": 9443,
            "public_port": 8443,
            "download_port": 9445,
            "upload_domain": "up.example.org",
            "download_domain": "down.example.org",
            "download_tls_name": "tls.example.org",
            "route_path": "/connect/shop",
            "inbound_target": "127.0.0.1:19101",
            "max_age": 180,
            "prewarm": True,
            "max_streams": 500,
            "front_cidrs": "192.0.2.1/32, 198.51.100.0/24",
            "cert_file": "/etc/letsencrypt/live/up.example.org/fullchain.pem",
            "key_file": "/etc/letsencrypt/live/up.example.org/privkey.pem",
        })
        self.assertTrue(ok, err)
        self.assertEqual(clean["public_port"], 8443)
        self.assertEqual(clean["download_port"], 9445)
        self.assertEqual(clean["max_age"], 180)
        self.assertEqual(clean["front_cidrs"], "192.0.2.1/32,198.51.100.0/24")

        for bad_patch in (
            {"route_path": "no-leading-slash"},
            {"route_path": "/bad/../path"},
            {"inbound_target": "not-a-host-port"},
            {"download_port": 0},
            {"download_port": 70000},
            {"download_port": True},
            {"max_age": 15},
            {"front_cidrs": "not-a-cidr"},
            {"cert_file": "/etc/ssl/fullchain.pem", "key_file": ""},
        ):
            bad_req = {
                "protocol": "xhttp_split", "iran_node_id": "primary", "kharej_node_id": "kh-1",
                "tunnel_id": 2, "iran_public_ip": "198.51.100.10", "kharej_public_ip": "203.0.113.20",
                **bad_patch,
            }
            ok_bad, _, _ = tunnel_manager.validate_create_tunnel_payload(bad_req)
            self.assertFalse(ok_bad, f"Expected failure for {bad_patch}")

    def test_install_cmd_deploy_rollback_and_discovery_xhttp_split(self):
        ok, err, cfg = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "xhttp_split", "iran_node_id": "primary", "kharej_node_id": "kh-1",
            "tunnel_id": 3, "iran_public_ip": "198.51.100.10", "kharej_public_ip": "203.0.113.20",
            "port": 9443, "public_port": 443, "upload_domain": "up.example.org",
            "download_domain": "down.example.org", "download_tls_name": "tls.example.org",
            "route_path": "/xhttp", "inbound_target": "127.0.0.1:19101", "max_age": 120,
        })
        self.assertTrue(ok, err)
        cmd_ir = tunnel_manager.build_install_command("/opt/xhttp-split.sh", "iran", cfg)
        cmd_kh = tunnel_manager.build_install_command("/opt/xhttp-split.sh", "kharej", cfg)
        self.assertIn("--public-port 443", cmd_ir)
        self.assertIn("--upload-domain up.example.org", cmd_ir)
        self.assertIn("--inbound-target 127.0.0.1:19101", cmd_kh)

        ok_cert, err_cert, cfg_cert = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "xhttp_split", "iran_node_id": "primary", "kharej_node_id": "kh-1",
            "tunnel_id": 8, "iran_public_ip": "198.51.100.10", "kharej_public_ip": "203.0.113.20",
            "port": 9445, "public_port": 2095, "download_port": 8445,
            "upload_domain": "api.example.org", "download_domain": "api.example.org",
            "cert_file": "/root/cert/api.example.org/fullchain.pem",
            "key_file": "/root/cert/api.example.org/privkey.pem",
        })
        self.assertTrue(ok_cert, err_cert)
        cmd_cert_kh = tunnel_manager.build_install_command("/opt/xhttp-split.sh", "kharej", cfg_cert)
        self.assertIn("--cert-file /root/cert/api.example.org/fullchain.pem", cmd_cert_kh)
        self.assertIn("--key-file /root/cert/api.example.org/privkey.pem", cmd_cert_kh)

        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_path = os.path.join(tmpdir, "nodes.json")
            tunnels_path = os.path.join(tmpdir, "tunnels.json")
            ssh_dir = os.path.join(tmpdir, "ssh")
            os.makedirs(ssh_dir, exist_ok=True)
            ssh_nodes.save_nodes_store([
                {"id": "primary", "label": "Iran", "host": "198.51.100.10", "port": 22, "username": "root", "is_primary": True, "profile": {"wan_ips": ["198.51.100.10"], "wan_iface": "eth0"}},
                {"id": "kh-1", "label": "Kharej", "host": "203.0.113.20", "port": 22, "username": "root", "auth_mode": "password", "password": "pw", "is_primary": False, "profile": {"wan_ips": ["203.0.113.20"], "wan_iface": "ens3"}},
            ], nodes_path)

            seen = []

            def fake_deploy_runner(nid, cmd, timeout=30.0, **kwargs):
                seen.append((nid, cmd))
                if "openssl" in cmd and "prime256v1" in cmd:
                    return {"ok": True, "returncode": 0, "stdout": json.dumps({"ca": "CA", "exit_cert": "EC", "exit_key": "EK", "upload_cert": "UC", "upload_key": "UK"}) + "\n", "stderr": ""}
                if nid == "primary" and "--action install" in cmd:
                    return {"ok": False, "returncode": 1, "stdout": "[ERR] Port 443 already in use\n", "stderr": ""}
                return {"ok": True, "returncode": 0, "stdout": "OK\n", "stderr": ""}

            with patch("core.tunnel_manager.run_node_command", side_effect=fake_deploy_runner), \
                 patch("core.tunnel_manager.sync_directory_to_node", return_value={"ok": True}):
                ok_rb, err_rb, res_rb = tunnel_manager.deploy_tunnel_pair_sync(
                    cfg, nodes_path_override=nodes_path, tunnels_path_override=tunnels_path,
                    ssh_dir_override=ssh_dir,
                )
            self.assertFalse(ok_rb)
            self.assertTrue(res_rb.get("rolled_back"))
            self.assertIn("Port 443 already in use", err_rb)
            self.assertTrue(any(nid == "kh-1" and "--action uninstall" in c for nid, c in seen))

            def fake_ok_runner(nid, cmd, timeout=30.0, **kwargs):
                if "openssl" in cmd and "prime256v1" in cmd:
                    return {"ok": True, "returncode": 0, "stdout": json.dumps({"ca": "CA", "exit_cert": "EC", "exit_key": "EK", "upload_cert": "UC", "upload_key": "UK"}) + "\n", "stderr": ""}
                if "STATUS_OK=" in cmd:
                    return {"ok": True, "returncode": 0, "stdout": "SVC=active\nLISTEN=1\nSTATUS_OK=1\nMTLS_OK=1 MTLS_MS=0.042\n", "stderr": ""}
                return {"ok": True, "returncode": 0, "stdout": "OK\n", "stderr": ""}

            with patch("core.tunnel_manager.run_node_command", side_effect=fake_ok_runner), \
                 patch("core.tunnel_manager.sync_directory_to_node", return_value={"ok": True}):
                ok_dep, err_dep, res_dep = tunnel_manager.deploy_tunnel_pair_sync(
                    cfg, nodes_path_override=nodes_path, tunnels_path_override=tunnels_path,
                    ssh_dir_override=ssh_dir,
                )
            self.assertTrue(ok_dep, err_dep)
            self.assertEqual(res_dep["pair"]["protocol"], "xhttp_split")
            self.assertTrue(res_dep["diagnostics"]["healthy"])
            self.assertEqual(res_dep["diagnostics"]["checks"][0]["latency_ms"], 42.0)

        ep_ir = json.dumps([{
            "id": 3, "protocol": "xhttp_split", "ifname": "xhttp3", "role": "iran", "mode": "upload",
            "local_real": "198.51.100.10", "remote_real": "203.0.113.20",
            "local_tun": "10.91.3.1/30", "remote_tun": "10.91.3.2/30",
            "mtu": 1400, "port": 9443, "public_port": 443,
            "upload_domain": "up.example.org", "download_domain": "down.example.org",
            "download_tls_name": "tls.example.org", "route_path": "/xhttp",
            "inbound_target": "127.0.0.1:19101", "max_age": 120, "prewarm": True,
            "service": "xhttp-split-3.service", "status": "active", "link_up": True,
        }])
        ep_kh = json.dumps([{
            "id": 3, "protocol": "xhttp_split", "ifname": "xhttp3", "role": "kharej", "mode": "exit",
            "local_real": "203.0.113.20", "remote_real": "198.51.100.10",
            "local_tun": "10.91.3.2/30", "remote_tun": "10.91.3.1/30",
            "mtu": 1400, "port": 9443, "public_port": 443, "download_port": 8445,
            "route_path": "/xhttp", "inbound_target": "127.0.0.1:19101",
            "service": "xhttp-split-3.service", "status": "active", "link_up": True,
        }])
        eps = tunnel_discovery.parse_node_tunnels_output(ep_ir, "primary", "Iran") + tunnel_discovery.parse_node_tunnels_output(ep_kh, "kh-1", "Kharej")
        nodes = [
            {"id": "primary", "label": "Iran", "host": "198.51.100.10", "profile": {"wan_ips": ["198.51.100.10"]}},
            {"id": "kh-1", "label": "Kharej", "host": "203.0.113.20", "profile": {"wan_ips": ["203.0.113.20"]}},
        ]
        paired = tunnel_discovery.pair_discovered_tunnels(eps, nodes, [])
        self.assertEqual(len(paired), 1)
        self.assertTrue(paired[0]["paired"])
        self.assertEqual(paired[0]["upload_domain"], "up.example.org")
        self.assertEqual(paired[0]["download_tls_name"], "tls.example.org")
        self.assertEqual(paired[0]["download_port"], 8445)

    def test_build_xhttp_split_client_profile_and_rebuild(self):
        ok, err, res = tunnel_manager.build_xhttp_split_client_profile(
            {
                "upload_domain": "up.example.org",
                "public_port": 443,
                "download_domain": "down.example.org",
                "download_port": 8446,
                "download_tls_name": "tls.example.org",
                "route_path": "/connect/shop",
            },
            "11111111-2222-3333-4444-555555555555",
            "ShopSplit",
        )
        self.assertTrue(ok, err)
        self.assertTrue(res["uri"].startswith("vless://11111111-2222-3333-4444-555555555555@up.example.org:443?"))
        self.assertIn("type=xhttp", res["uri"])
        self.assertIn("mode=stream-up", res["uri"])
        up_extra = res["json_profile"]["outbounds"][0]["streamSettings"]["xhttpSettings"]["extra"]
        self.assertEqual(set(up_extra.keys()), {"downloadSettings"})
        dl = up_extra["downloadSettings"]
        self.assertEqual(dl["address"], "down.example.org")
        self.assertEqual(dl["port"], 8446)
        self.assertEqual(dl["tlsSettings"]["serverName"], "tls.example.org")
        self.assertEqual(dl["xhttpSettings"]["path"], "/connect/shop")
        self.assertEqual(dl["xhttpSettings"]["mode"], "auto")
        self.assertNotIn("extra", dl["xhttpSettings"])

        ok_bad, _, _ = tunnel_manager.build_xhttp_split_client_profile({"upload_domain": "up.example.org"}, "bad-uuid")
        self.assertFalse(ok_bad)
        ok_bad_dp, _, _ = tunnel_manager.build_xhttp_split_client_profile(
            {"upload_domain": "up.example.org", "download_port": 99999},
            "11111111-2222-3333-4444-555555555555",
        )
        self.assertFalse(ok_bad_dp)

        # Verify VLESS + XHTTP + REALITY support in payload, install command, and clean client profile
        ok_r_val, err_r_val, cfg_r = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "xhttp_split", "iran_node_id": "primary", "kharej_node_id": "kh-1",
            "tunnel_id": 5, "iran_public_ip": "198.51.100.10", "kharej_public_ip": "203.0.113.20",
            "port": 9443, "public_port": 2087, "download_port": 0,
            "route_path": "/connect/reality", "inbound_target": "127.0.0.1:19101",
            "security_mode": "reality",
        })
        self.assertTrue(ok_r_val, err_r_val)
        self.assertEqual(cfg_r["security_mode"], "reality")
        self.assertEqual(cfg_r["download_port"], 0)
        ok_bad_sec, _, _ = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "xhttp_split", "iran_node_id": "primary", "kharej_node_id": "kh-1",
            "tunnel_id": 5, "iran_public_ip": "198.51.100.10", "kharej_public_ip": "203.0.113.20",
            "security_mode": "invalid",
        })
        self.assertFalse(ok_bad_sec)
        cmd_r_ir = tunnel_manager.build_install_command("/opt/xhttp-split.sh", "iran", cfg_r)
        self.assertIn("--security-mode reality", cmd_r_ir)
        self.assertIn("--direction direct", cmd_r_ir)
        self.assertNotIn("--cert-file", cmd_r_ir)

        # Shared upload/download domain pointing to Kharej dials Iran IP directly while keeping domain SNI
        ok_sh, err_sh, res_sh = tunnel_manager.build_xhttp_split_client_profile(
            {
                "upload_domain": "api.example.org",
                "iran_public_ip": "198.51.100.10",
                "public_port": 2095,
                "download_domain": "api.example.org",
                "download_port": 8445,
                "kharej_public_ip": "203.0.113.20",
                "route_path": "/connect/xfwd-test",
            },
            "11111111-2222-3333-4444-555555555555",
            "SharedDomain",
        )
        self.assertTrue(ok_sh, err_sh)
        self.assertTrue(res_sh["uri"].startswith("vless://11111111-2222-3333-4444-555555555555@198.51.100.10:2095?"))
        self.assertIn("sni=api.example.org", res_sh["uri"])
        self.assertEqual(res_sh["json_profile"]["outbounds"][0]["streamSettings"]["tlsSettings"]["serverName"], "api.example.org")

        # Single-path REALITY (download_port=0) omits downloadSettings and uses mode=auto
        ok_sp, err_sp, res_sp = tunnel_manager.build_xhttp_split_client_profile(
            {
                "security_mode": "reality",
                "iran_public_ip": "198.51.100.10",
                "kharej_public_ip": "203.0.113.20",
                "public_port": 2097,
                "download_port": 0,
                "route_path": "/",
                "reality_public_key": "F1Yw-R_mtJm5rU1xUtqkF_x16V9b3RUrFGNtMM87OQs",
                "reality_short_id": "6f",
                "reality_server_name": "www.speedtest.net",
            },
            "11111111-2222-3333-4444-555555555555",
            "RealitySingle",
        )
        self.assertTrue(ok_sp, err_sp)
        self.assertIn("mode=auto", res_sp["uri"])
        self.assertNotIn("downloadSettings", res_sp["uri"])
        sp_xss = res_sp["json_profile"]["outbounds"][0]["streamSettings"]["xhttpSettings"]
        self.assertEqual(sp_xss["mode"], "auto")
        self.assertNotIn("extra", sp_xss)

        # Verify direction='reverse' validation & install flag
        ok_rev, err_rev, cfg_rev = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "xhttp_split", "iran_node_id": "primary", "kharej_node_id": "kh-1",
            "tunnel_id": 6, "iran_public_ip": "198.51.100.10", "kharej_public_ip": "203.0.113.20",
            "port": 9443, "public_port": 2087, "download_port": 8445,
            "route_path": "/connect/reality", "inbound_target": "127.0.0.1:19101",
            "security_mode": "reality", "direction": "reverse",
        })
        self.assertTrue(ok_rev, err_rev)
        self.assertEqual(cfg_rev["direction"], "reverse")
        cmd_rev_ir = tunnel_manager.build_install_command("/opt/xhttp-split.sh", "iran", cfg_rev)
        cmd_rev_kh = tunnel_manager.build_install_command("/opt/xhttp-split.sh", "kharej", cfg_rev)
        self.assertIn("--direction reverse", cmd_rev_ir)
        self.assertIn("--direction reverse", cmd_rev_kh)
        ok_bad_dir, _, _ = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "xhttp_split", "iran_node_id": "primary", "kharej_node_id": "kh-1",
            "tunnel_id": 6, "iran_public_ip": "198.51.100.10", "kharej_public_ip": "203.0.113.20",
            "direction": "sideways",
        })
        self.assertFalse(ok_bad_dir)

        ok_rp, err_rp, res_rp = tunnel_manager.build_xhttp_split_client_profile(
            {
                "security_mode": "reality",
                "iran_public_ip": "198.51.100.10",
                "kharej_public_ip": "203.0.113.20",
                "public_port": 2087,
                "download_port": 8445,
                "route_path": "/connect/reality",
                "reality_public_key": "F1Yw-R_mtJm5rU1xUtqkF_x16V9b3RUrFGNtMM87OQs",
                "reality_short_id": "a1b2c3d4",
                "reality_server_name": "www.speedtest.net",
            },
            "11111111-2222-3333-4444-555555555555",
            "RealitySplit",
        )
        self.assertTrue(ok_rp, err_rp)
        self.assertIn("security=reality", res_rp["uri"])
        self.assertIn("sni=www.speedtest.net", res_rp["uri"])
        self.assertIn("pbk=F1Yw-R_mtJm5rU1xUtqkF_x16V9b3RUrFGNtMM87OQs", res_rp["uri"])
        self.assertIn("sid=a1b2c3d4", res_rp["uri"])
        up_ss = res_rp["json_profile"]["outbounds"][0]["streamSettings"]
        self.assertEqual(up_ss["security"], "reality")
        self.assertEqual(up_ss["realitySettings"]["serverName"], "www.speedtest.net")
        self.assertEqual(set(up_ss["xhttpSettings"]["extra"].keys()), {"downloadSettings"})
        dl_r = up_ss["xhttpSettings"]["extra"]["downloadSettings"]
        self.assertEqual(dl_r["security"], "reality")
        self.assertEqual(dl_r["realitySettings"]["publicKey"], "F1Yw-R_mtJm5rU1xUtqkF_x16V9b3RUrFGNtMM87OQs")
        self.assertNotIn("xmux", up_ss["xhttpSettings"]["extra"])

        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_path = os.path.join(tmpdir, "nodes.json")
            tunnels_path = os.path.join(tmpdir, "tunnels.json")
            ssh_dir = os.path.join(tmpdir, "ssh")
            os.makedirs(ssh_dir, exist_ok=True)
            ssh_nodes.save_nodes_store([
                {"id": "primary", "label": "Iran", "host": "198.51.100.10", "port": 22, "username": "root", "is_primary": True, "profile": {"wan_ips": ["198.51.100.10"], "wan_iface": "eth0"}},
                {"id": "kh-1", "label": "Kharej", "host": "203.0.113.20", "port": 22, "username": "root", "auth_mode": "password", "password": "pw", "is_primary": False, "profile": {"wan_ips": ["203.0.113.20"], "wan_iface": "ens3"}},
            ], nodes_path)
            pair_id = "xhttp_split:primary:4->kh-1:4"
            tunnel_manager.save_managed_tunnels([{
                "pair_id": pair_id, "protocol": "xhttp_split", "iran_node_id": "primary",
                "kharej_node_id": "kh-1", "tunnel_id": 4, "kharej_tunnel_id": 4,
                "subnet_prefix": "10.91.4", "mtu": 1400, "port": 9443, "public_port": 443,
                "route_path": "/xhttp", "inbound_target": "127.0.0.1:19101", "max_age": 120,
            }], tunnels_path)
            seen_cmds = []

            def fake_reb(nid, cmd, timeout=45.0, **kwargs):
                seen_cmds.append((nid, cmd))
                if "openssl" in cmd and "prime256v1" in cmd:
                    return {"ok": True, "returncode": 0, "stdout": json.dumps({"ca": "CA", "exit_cert": "EC", "exit_key": "EK", "upload_cert": "UC", "upload_key": "UK"}) + "\n", "stderr": ""}
                if "python3 -c" in cmd:
                    is_ir = (nid == "primary")
                    return {"ok": True, "returncode": 0, "stdout": json.dumps({
                        "local_real": "198.51.100.10" if is_ir else "203.0.113.20",
                        "remote_real": "203.0.113.20" if is_ir else "198.51.100.10",
                        "wan_iface": "eth0" if is_ir else "ens3",
                        "local_tun": "10.91.4.1/30" if is_ir else "10.91.4.2/30",
                        "remote_tun": "10.91.4.2" if is_ir else "10.91.4.1",
                        "mtu": "1400", "port": "9443", "public_port": "443",
                        "route_path": "/xhttp", "inbound_target": "127.0.0.1:19101", "max_age": "120",
                    }) + "\n", "stderr": ""}
                if "STATUS_OK=" in cmd:
                    return {"ok": True, "returncode": 0, "stdout": "SVC=active\nLISTEN=1\nSTATUS_OK=1\nMTLS_OK=1 MTLS_MS=0.030\n", "stderr": ""}
                return {"ok": True, "returncode": 0, "stdout": "OK\n", "stderr": ""}

            with patch("core.tunnel_manager.discover_node_tunnels", return_value={"ok": True, "tunnels": []}), \
                 patch("core.tunnel_manager.run_node_command", side_effect=fake_reb), \
                 patch("core.tunnel_manager.sync_directory_to_node", return_value={"ok": True}):
                ok_r, err_r, res_r = tunnel_manager.execute_tunnel_action({
                    "action": "rebuild", "protocol": "xhttp_split", "pair_id": pair_id,
                    "iran": {"node_id": "primary", "id": 4},
                    "kharej": {"node_id": "kh-1", "id": 4},
                    "max_age": 240, "route_path": "/v2/xhttp", "download_port": 8450,
                }, nodes_path_override=nodes_path, tunnels_path_override=tunnels_path, ssh_dir_override=ssh_dir)
            self.assertTrue(ok_r, err_r)
            self.assertEqual(res_r["pair"]["max_age"], 240)
            self.assertEqual(res_r["pair"]["route_path"], "/v2/xhttp")
            self.assertEqual(res_r["pair"]["download_port"], 8450)

            # Verify E2E diagnostics flags Kharej missing download_port listener
            def fake_dl_down(nid, cmd, timeout=15.0, **kwargs):
                return {"ok": True, "returncode": 0, "stdout": "SVC=active\nLISTEN=1\nDL_LISTEN=0\nSTATUS_OK=1\nMTLS_OK=1\n", "stderr": ""}

            with patch("core.tunnel_manager.run_node_command", side_effect=fake_dl_down):
                e2e_diag = tunnel_manager.test_tunnel_end_to_end(
                    {
                        "protocol": "xhttp_split",
                        "iran": {"node_id": "primary", "id": 4, "ifname": "xhttp4", "port": 9443, "public_port": 443, "remote_real": "203.0.113.20"},
                        "kharej": {"node_id": "kh-1", "id": 4, "ifname": "xhttp4", "port": 9443, "download_port": 8450},
                    },
                    nodes_path_override=nodes_path, ssh_dir_override=ssh_dir,
                )
            self.assertFalse(e2e_diag["healthy"])
            self.assertTrue(any("8450" in d for d in e2e_diag["diagnosis"]))

    def test_xhttp_split_shell_lf_and_go118_compat(self):
        sh_path = os.path.join(REPO_ROOT, "tunnels", "XHTTP-SPLIT", "xhttp-split.sh")
        with open(sh_path, "rb") as f:
            sh_raw = f.read()
        self.assertGreater(len(sh_raw), 1000)
        self.assertNotIn(b"\r\n", sh_raw)
        go_root = os.path.join(REPO_ROOT, "tunnels", "XHTTP-SPLIT")
        for dirpath, _, filenames in os.walk(go_root):
            for fn in filenames:
                if fn.endswith(".go"):
                    with open(os.path.join(dirpath, fn), "r", encoding="utf-8") as gf:
                        src = gf.read()
                    for sym in ("atomic.Bool", "atomic.Int64", "atomic.Uint64", "Rewrite:"):
                        self.assertNotIn(sym, src, f"{fn} uses Go >1.18 symbol {sym}")

        srv_path = os.path.join(REPO_ROOT, "tunnels", "XHTTP-SPLIT", "internal", "relay", "server.go")
        with open(srv_path, "r", encoding="utf-8") as sf:
            srv_txt = sf.read()
        self.assertIn("DownloadBytes", srv_txt)
        self.assertIn("countedResponseWriter", srv_txt)
        self.assertIn("func (c *countedResponseWriter) Flush()", srv_txt)
        self.assertIn("streamIdleTimeout", srv_txt)

        tcpi_path = os.path.join(REPO_ROOT, "tunnels", "XHTTP-SPLIT", "internal", "relay", "tcpinfo_linux.go")
        with open(tcpi_path, "r", encoding="utf-8") as tf:
            tcpi_txt = tf.read()
        self.assertIn("tuneTCPSocket", tcpi_txt)
        self.assertIn("linuxTCPNotsentLowat", tcpi_txt)

        pool_path = os.path.join(REPO_ROOT, "tunnels", "XHTTP-SPLIT", "internal", "relay", "pool.go")
        with open(pool_path, "r", encoding="utf-8") as pf:
            pool_txt = pf.read()
        self.assertIn("transportConnTracker", pool_txt)

        obfs_path = os.path.join(REPO_ROOT, "tunnels", "XHTTP-SPLIT", "internal", "relay", "obfs.go")
        with open(obfs_path, "r", encoding="utf-8") as of:
            obfs_txt = of.read()
        self.assertIn("newClientObfsConn", obfs_txt)
        self.assertIn("newServerObfsListener", obfs_txt)

        mux_path = os.path.join(REPO_ROOT, "tunnels", "XHTTP-SPLIT", "internal", "relay", "mux_backhaul.go")
        with open(mux_path, "r", encoding="utf-8") as mf:
            mux_txt = mf.read()
        self.assertIn("NewMuxPool", mux_txt)
        self.assertIn("newExitMuxServer", mux_txt)
        self.assertIn("xfwd-mux1", mux_txt)

    def test_xhttp_local_discovery_stats_and_bidirectional_port_collision(self):
        from core import system_info
        with tempfile.TemporaryDirectory() as tmpdir:
            env_dir = os.path.join(tmpdir, "xhttp")
            os.makedirs(env_dir, exist_ok=True)
            tunnels_json = os.path.join(tmpdir, "tunnels.json")
            with open(tunnels_json, "w", encoding="utf-8") as tf:
                json.dump([], tf)

            with open(os.path.join(env_dir, "xhttp-1.env"), "w", encoding="utf-8") as ef:
                ef.write(
                    "ROLE=iran\nMODE=upload\nIFNAME=xhttp1\n"
                    "PORT=9443\nPUBLIC_PORT=2087\nDOWNLOAD_PORT=8445\n"
                    "STATUS_PORT=19181\nROUTE_PATH=/connect/test\nINBOUND_TARGET=127.0.0.1:19101\n"
                )
            with open(os.path.join(env_dir, "xhttp-2.env"), "w", encoding="utf-8") as ef:
                ef.write(
                    "ROLE=kharej\nMODE=exit\nIFNAME=xhttp2\n"
                    "PORT=9444\nPUBLIC_PORT=443\nDOWNLOAD_PORT=8446\n"
                    "STATUS_PORT=19182\nROUTE_PATH=/xhttp2\nINBOUND_TARGET=127.0.0.1:19102\n"
                )

            reserved = system_info.get_local_xhttp_reserved_ports(env_dir=env_dir, tunnels_path_override=tunnels_json)
            self.assertIn(2087, reserved)
            self.assertNotIn(9443, reserved)  # Iran role only binds public_port locally
            self.assertIn(9444, reserved)
            self.assertIn(8446, reserved)

            reserved_ex1 = system_info.get_local_xhttp_reserved_ports(
                env_dir=env_dir, exclude_tunnel_id=1, tunnels_path_override=tunnels_json,
            )
            self.assertNotIn(2087, reserved_ex1)
            self.assertIn(9444, reserved_ex1)

            def fake_status(sp):
                return {"ok": True, "active_streams": 4, "upload_bytes": 12000, "download_bytes": 48000}

            relays = system_info.discover_local_xhttp_relays(
                env_dir=env_dir, status_fetcher=fake_status, svc_checker=lambda _s: "active",
            )
            self.assertEqual(len(relays), 2)
            self.assertEqual(relays[0]["public_port"], 2087)
            self.assertEqual(relays[0]["upload_bytes"], 12000)
            self.assertEqual(relays[0]["download_bytes"], 48000)
            self.assertEqual(relays[0]["active_streams"], 4)

            mock_panel_cfg = {
                "web": {"port": 8090},
                "rules": [
                    {"id": "rule-443", "port": 443, "destinations": []},
                    {"id": "rule-range", "port": 2000, "port_range": "2000-2050", "destinations": []},
                    {"id": "rule-excl", "port": 1, "port_range": "1-65535", "excluded_ports": [22, 2088, 8090], "destinations": []},
                ],
            }
            # Direct port rule conflict
            err_rule = tunnel_manager.check_xhttp_local_port_conflicts(
                {"protocol": "xhttp_split", "iran_node_id": "primary", "kharej_node_id": "kh-1", "public_port": 443, "port": 9443, "download_port": 8445},
                config_loader=lambda: mock_panel_cfg, env_dir=env_dir, tunnels_path_override=tunnels_json,
            )
            self.assertIsNotNone(err_rule)
            self.assertIn("443", err_rule)

            # Range overlap conflict
            err_range = tunnel_manager.check_xhttp_local_port_conflicts(
                {"protocol": "xhttp_split", "iran_node_id": "primary", "kharej_node_id": "kh-1", "public_port": 2020, "port": 9443, "download_port": 8445},
                config_loader=lambda: mock_panel_cfg, env_dir=env_dir, tunnels_path_override=tunnels_json,
            )
            self.assertIsNotNone(err_range)
            self.assertIn("2000-2050", err_range)

            # Web port conflict & SSH conflict
            err_web = tunnel_manager.check_xhttp_local_port_conflicts(
                {"protocol": "xhttp_split", "iran_node_id": "primary", "kharej_node_id": "kh-1", "public_port": 8090, "port": 9443, "download_port": 8445},
                config_loader=lambda: mock_panel_cfg, env_dir=env_dir, tunnels_path_override=tunnels_json,
            )
            self.assertIsNotNone(err_web)
            self.assertIn("8090", err_web)

            # Sibling XHTTP port conflict (without exclude) vs allowed on rebuild (with exclude_tunnel_id=1)
            cfg_same = {"protocol": "xhttp_split", "iran_node_id": "primary", "kharej_node_id": "kh-1", "public_port": 2087, "port": 9443, "download_port": 8445}
            err_sib = tunnel_manager.check_xhttp_local_port_conflicts(
                cfg_same, config_loader=lambda: {"web": {"port": 8090}, "rules": []}, env_dir=env_dir, tunnels_path_override=tunnels_json,
            )
            self.assertIsNotNone(err_sib)
            err_self = tunnel_manager.check_xhttp_local_port_conflicts(
                cfg_same, exclude_tunnel_id=1, config_loader=lambda: {"web": {"port": 8090}, "rules": []}, env_dir=env_dir, tunnels_path_override=tunnels_json,
            )
            self.assertIsNone(err_self)

            # Excluded port in wildcard rule (2088 excluded from 1-65535) must be permitted
            err_ok = tunnel_manager.check_xhttp_local_port_conflicts(
                {"protocol": "xhttp_split", "iran_node_id": "primary", "kharej_node_id": "kh-1", "public_port": 2088, "port": 9443, "download_port": 8445},
                config_loader=lambda: mock_panel_cfg, env_dir=env_dir, tunnels_path_override=tunnels_json,
            )
            self.assertIsNone(err_ok)

            # Port Rule API upsert must also reject (409) ports bound by XHTTP-SPLIT
            from core import web_server
            import threading, urllib.request, urllib.error

            cfg_data = {"web": {"port": 8090, "admin_path": "/"}, "rules": []}
            srv = web_server._XForwarderThreadingHTTPServer(("127.0.0.1", 0), web_server.XForwarderWebHandler)
            port_srv = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                with patch("core.web_server.load_config", side_effect=lambda: cfg_data), \
                     patch("core.web_server.save_config", lambda c: None), \
                     patch("core.web_server._require_scope", lambda *_a, **_kw: True), \
                     patch("core.web_server.get_local_xhttp_reserved_ports", return_value={2087: {"id": 1, "role": "iran", "port_role": "public_port"}}):
                    body = json.dumps({
                        "port": 2087,
                        "destinations": [{"priority": 1, "type": "haproxy", "target": "2001:db8:1::10", "port": 2087}],
                    }).encode("utf-8")
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port_srv}/api/v1/rules",
                        data=body,
                        method="POST",
                        headers={"Content-Type": "application/json", "Authorization": "Bearer test"},
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req, timeout=5)
                    self.assertEqual(ctx.exception.code, 409)
                    err_payload = json.loads(ctx.exception.read().decode("utf-8"))
                    self.assertIn("XHTTP-SPLIT", err_payload.get("error", ""))
                    ctx.exception.close()
            finally:
                srv.shutdown()
                srv.server_close()

    def test_xhttp_traffic_sqlite_rollup_and_summary(self):
        from core import system_info, traffic
        self.assertEqual(traffic.classify_tunnel_type("xhttp1"), "xhttp_split")
        self.assertIn("xhttp_split", traffic.TUNNEL_TYPE_LABELS)

        with tempfile.TemporaryDirectory() as tmpdir:
            env_dir = os.path.join(tmpdir, "xhttp")
            os.makedirs(env_dir, exist_ok=True)
            with open(os.path.join(env_dir, "xhttp-1.env"), "w", encoding="utf-8") as ef:
                ef.write("ROLE=iran\nMODE=upload\nIFNAME=xhttp1\nPORT=9443\nPUBLIC_PORT=2087\nDOWNLOAD_PORT=8445\nSTATUS_PORT=19181\n")

            # Verify local XHTTP relay telemetry stays strictly scoped to this server
            # (never mixing Kharej peer_download_bytes into Iran's local download_bytes or TrafficCollector).
            relays = system_info.discover_local_xhttp_relays(
                env_dir=env_dir,
                status_fetcher=lambda _p: {
                    "ok": True, "active_streams": 1, "upload_bytes": 50000, "download_bytes": 1200,
                    "peer_active_streams": 3, "peer_upload_bytes": 51000, "peer_download_bytes": 950000, "peer_ok": True,
                },
                svc_checker=lambda _s: "active",
            )
            self.assertEqual(len(relays), 1)
            self.assertEqual(relays[0]["upload_bytes"], 50000)
            self.assertEqual(relays[0]["download_bytes"], 1200)
            self.assertEqual(relays[0]["local_upload_bytes"], 50000)
            self.assertEqual(relays[0]["local_download_bytes"], 1200)
            self.assertEqual(relays[0]["peer_download_bytes"], 950000)
            self.assertEqual(relays[0]["active_streams"], 1)

            with patch("core.system_info.discover_local_xhttp_relays", return_value=relays):
                local_xhttp_stats = traffic.read_xhttp_tunnel_stats(env_dir=env_dir)
            self.assertEqual(local_xhttp_stats, {"xhttp1": {"rx_bytes": 50000, "tx_bytes": 1200}})

            db_path = os.path.join(tmpdir, "metrics.db")
            col = traffic.TrafficCollector(db_path=db_path)
            with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
                 patch("core.traffic.read_nftables_port_stats", return_value={}), \
                 patch("core.traffic.read_proc_net_dev", return_value={}):
                # Cycle 1: baseline
                c1 = col.collect_cycle(ports=[], xhttp_stats={"xhttp1": {"rx_bytes": 1000, "tx_bytes": 2000}})
                self.assertEqual(c1["entities_updated"], 0)
                # Cycle 2: real upload + download deltas persisted to SQLite
                c2 = col.collect_cycle(ports=[], xhttp_stats={"xhttp1": {"rx_bytes": 16000, "tx_bytes": 502000}})
                self.assertEqual(c2["deltas"]["tunnel:xhttp1"], {"rx": 15000, "tx": 500000})

            summary = traffic.get_traffic_summary(period="24h", db_path=db_path)
            self.assertIn("xhttp1", summary["tunnels"])
            self.assertEqual(summary["tunnels"]["xhttp1"]["rx_bytes"], 15000)
            self.assertEqual(summary["tunnels"]["xhttp1"]["tx_bytes"], 500000)
            self.assertTrue(any(it["key"] == "tunnel_type:xhttp_split" for it in summary.get("type_breakdown", [])))

            # Verify entity-specific query and reset counter work cleanly
            t_sum = traffic.get_traffic_summary(period="24h", entity_type="tunnel", entity_id="xhttp1", db_path=db_path)
            self.assertEqual(t_sum["total_rx"], 15000)
            self.assertEqual(t_sum["total_tx"], 500000)
            res_rst = traffic.reset_traffic_counter("tunnel", "xhttp1", db_path=db_path)
            self.assertTrue(res_rst.get("success", True))
            t_sum_after = traffic.get_traffic_summary(period="24h", entity_type="tunnel", entity_id="xhttp1", db_path=db_path)
            self.assertEqual(t_sum_after["cycle_bytes"], 0)

    def test_go_toolchain_version_upgrade_guards_and_timeouts(self):
        from core import tunnel_manager

        for rel in ("tunnels/BACKHAUL/backhaul.sh", "tunnels/XHTTP-SPLIT/xhttp-split.sh"):
            fpath = os.path.join(REPO_ROOT, rel)
            with open(fpath, "rb") as fh:
                raw = fh.read()
            self.assertNotIn(b"\r\n", raw, f"{rel} must use LF line endings")
            txt = raw.decode("utf-8")
            self.assertIn("parse_required_go_version()", txt)
            self.assertIn("go_version_ge()", txt)
            self.assertIn("install_official_go_tarball()", txt)
            self.assertIn('export PATH="/usr/local/go/bin:$PATH"', txt)
            self.assertIn("https://dl.google.com/go", txt)

        # Verify deploy_tunnel_pair_sync grants >=240s install timeout for Go-compiled Backhaul
        seen_timeouts = []

        def fake_node_cmd(nid, cmd, timeout=30.0, **kwargs):
            seen_timeouts.append((nid, cmd, timeout))
            if "SVC=" in cmd or "BH_UP=" in cmd:
                return {"ok": True, "returncode": 0, "stdout": "SVC=active\nLINK=1\nBH_UP=1\nPMTU_OK=1\n---PING---\n6 packets transmitted, 6 received, 0% packet loss\n", "stderr": ""}
            return {"ok": True, "returncode": 0, "stdout": "[OK] ok\n", "stderr": ""}

        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_json = os.path.join(tmpdir, "nodes.json")
            tunnels_json = os.path.join(tmpdir, "tunnels.json")
            with open(nodes_json, "w", encoding="utf-8") as nf:
                json.dump({"schema_version": 1, "nodes": [
                    {"id": "kh-1", "label": "DE", "host": "203.0.113.20", "port": 22, "username": "root", "auth_mode": "password", "password": "pw"},
                ]}, nf)
            with open(tunnels_json, "w", encoding="utf-8") as tf:
                json.dump({"schema_version": 1, "tunnels": []}, tf)

            with patch("core.tunnel_manager.run_node_command", side_effect=fake_node_cmd), \
                 patch("core.tunnel_manager.sync_directory_to_node", return_value={"ok": True}):
                ok, err, _ = tunnel_manager.deploy_tunnel_pair_sync(
                    {
                        "protocol": "backhaul",
                        "iran_node_id": "primary",
                        "kharej_node_id": "kh-1",
                        "iran_public_ip": "198.51.100.10",
                        "kharej_public_ip": "203.0.113.20",
                        "tunnel_id": 1,
                        "subnet_prefix": "10.90.1",
                        "mtu": 1320,
                        "port": 1006,
                        "direction": "reverse",
                        "encapsulation": "ipx",
                        "ipx_profile": "tcp",
                        "psk": "xfwd-test-key",
                    },
                    nodes_path_override=nodes_json,
                    tunnels_path_override=tunnels_json,
                    ssh_dir_override=tmpdir,
                )
            self.assertTrue(ok, err)
            install_timeouts = [t for _, cmd, t in seen_timeouts if "--action install" in cmd]
            self.assertEqual(install_timeouts, [240.0, 240.0])

        # Verify _sync_compiled_go_binary skips mismatching arch and reuses matching static binary
        import base64 as _b64
        import io as _io
        import tarfile as _tarfile
        buf = _io.BytesIO()
        with _tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, data in (("backhaul", b"\x7fELF" + b"0" * 2048), (".backhaul.sha256", b"abc123\n")):
                ti = _tarfile.TarInfo(name)
                ti.size = len(data)
                tf.addfile(ti, _io.BytesIO(data))
        b64_tgz = _b64.b64encode(buf.getvalue()).decode("ascii")

        def fake_sync_cmd(nid, cmd, **kwargs):
            if "tar -czf" in cmd:
                return {"ok": True, "stdout": b64_tgz}
            if "HAS_BIN=" in cmd:
                if nid == "kh-1":
                    return {"ok": True, "stdout": "x86_64\nabc123\nHAS_BIN=1\n"}
                return {"ok": True, "stdout": "x86_64\noldhash\nHAS_BIN=0\n"}
            return {"ok": True, "stdout": ""}

        with patch("core.tunnel_manager.run_node_command", side_effect=fake_sync_cmd), \
             patch("core.tunnel_manager.sync_directory_to_node", return_value={"ok": True}) as mock_sync:
            reused = tunnel_manager._sync_compiled_go_binary("backhaul", "kh-1", "ir-1")
            self.assertTrue(reused)
            mock_sync.assert_called_once()

        # Edge cases: empty kh_hash, arch mismatch, and tar path-traversal must return False safely
        def fake_missing_hash(nid, cmd, **kwargs):
            return {"ok": True, "stdout": "x86_64\n\nHAS_BIN=1\n"}

        with patch("core.tunnel_manager.run_node_command", side_effect=fake_missing_hash):
            self.assertFalse(tunnel_manager._sync_compiled_go_binary("backhaul", "kh-1", "ir-1"))

        def fake_arch_mismatch(nid, cmd, **kwargs):
            arch = "x86_64" if nid == "kh-1" else "aarch64"
            return {"ok": True, "stdout": f"{arch}\nabc123\nHAS_BIN=1\n"}

        with patch("core.tunnel_manager.run_node_command", side_effect=fake_arch_mismatch):
            self.assertFalse(tunnel_manager._sync_compiled_go_binary("backhaul", "kh-1", "ir-1"))

        evil_buf = _io.BytesIO()
        with _tarfile.open(fileobj=evil_buf, mode="w:gz") as tf:
            ti = _tarfile.TarInfo("../evil")
            ti.size = 4
            tf.addfile(ti, _io.BytesIO(b"evil"))
        evil_b64 = _b64.b64encode(evil_buf.getvalue()).decode("ascii")

        def fake_evil_tar(nid, cmd, **kwargs):
            if "tar -czf" in cmd:
                return {"ok": True, "stdout": evil_b64}
            return {"ok": True, "stdout": "x86_64\nabc123\nHAS_BIN=1\n" if nid == "kh-1" else "x86_64\nold\nHAS_BIN=0\n"}

        with patch("core.tunnel_manager.run_node_command", side_effect=fake_evil_tar), \
             patch("core.tunnel_manager.sync_directory_to_node") as mock_evil_sync:
            self.assertFalse(tunnel_manager._sync_compiled_go_binary("backhaul", "kh-1", "ir-1"))
            mock_evil_sync.assert_not_called()

    def test_backhaul_interface_discovery_direction_and_type(self):
        from core import system_info, traffic

        self.assertEqual(traffic.classify_tunnel_type("bh1"), "backhaul")
        self.assertIn("backhaul", traffic.TUNNEL_TYPE_LABELS)

        with tempfile.TemporaryDirectory() as tmpdir:
            bh_dir = os.path.join(tmpdir, "backhaul")
            os.makedirs(bh_dir, exist_ok=True)
            with open(os.path.join(bh_dir, "bh-1.env"), "w", encoding="utf-8") as f:
                f.write(
                    "IFNAME=bh1\n"
                    "DIRECTION=reverse\n"
                    "ENCAPSULATION=ipx\n"
                    "IPX_PROFILE=tcp\n"
                    "REMOTE_REAL=203.0.113.55\n"
                )

            env_map = system_info._discover_backhaul_env_map(bh_dir)
            self.assertIn("bh1", env_map)
            rem, _ = system_info._discover_tunnel_remote_endpoints(["bh1"], {"198.51.100.1"}, backhaul_dir=bh_dir)
            self.assertEqual(rem.get("bh1"), "203.0.113.55")
            dirs = system_info._discover_tunnel_directions(["bh1"], {"bh1": "10.90.1.1"}, backhaul_dir=bh_dir)
            self.assertEqual(dirs.get("bh1"), "reverse")

            fake_ip_addr = json.dumps([
                {
                    "ifname": "eth0",
                    "flags": ["UP", "LOWER_UP"],
                    "operstate": "UP",
                    "mtu": 1500,
                    "addr_info": [{"family": "inet", "local": "198.51.100.1", "scope": "global"}],
                },
                {
                    "ifname": "bh1",
                    "flags": ["POINTOPOINT", "UP", "LOWER_UP"],
                    "operstate": "UNKNOWN",
                    "link_type": "none",
                    "mtu": 1320,
                    "addr_info": [{"family": "inet", "local": "10.90.1.1", "scope": "global"}],
                },
            ])
            def fake_check_output(cmd, **_kw):
                if "route" in cmd:
                    return "default via 198.51.100.254 dev eth0\n"
                return fake_ip_addr

            with patch.object(system_info, "_NET_CACHE", {"data": None, "expires": 0}), \
                 patch("core.system_info.sys.platform", "linux"), \
                 patch("core.system_info.subprocess.check_output", side_effect=fake_check_output), \
                 patch("core.system_info._discover_backhaul_env_map", return_value=env_map), \
                 patch("core.system_info._discover_tunnel_remote_endpoints", return_value=({"bh1": "203.0.113.55"}, {"203.0.113.55": "DE-Exit"})), \
                 patch("core.system_info._discover_tunnel_directions", return_value={"bh1": "reverse"}), \
                 patch("core.system_info.ping_target", return_value=(True, 90.4)):
                net = system_info.get_network_interfaces_info(config_loader_fn=lambda: {})

            bh_rows = [t for t in net["tunnel_interfaces"] if t["name"] == "bh1"]
            self.assertEqual(len(bh_rows), 1)
            self.assertEqual(bh_rows[0]["type"], "Backhaul / IPX-TCP Tunnel")
            self.assertEqual(bh_rows[0]["direction"], "reverse")
            self.assertEqual(bh_rows[0]["remote_ip"], "203.0.113.55")
            self.assertEqual(bh_rows[0]["remote_label"], "DE-Exit")

    def test_registered_node_ssh_diagnostics_and_ui_wiring(self):
        """Verifies test_registered_node_ssh latency/status telemetry (online, offline, missing) and Canvas/JS SSH test wiring."""
        with tempfile.TemporaryDirectory() as tmpdir:
            nodes_path = os.path.join(tmpdir, "nodes.json")
            ssh_dir = os.path.join(tmpdir, "ssh")
            os.makedirs(ssh_dir, exist_ok=True)
            with open(os.path.join(ssh_dir, "id_ed25519"), "w", encoding="utf-8") as f:
                f.write("MOCK_KEY")
            with open(nodes_path, "w", encoding="utf-8") as f:
                json.dump([{
                    "id": "node-s3",
                    "label": "S3",
                    "host": "198.51.100.30",
                    "port": 22,
                    "username": "root",
                    "auth_mode": "key",
                    "key_enrolled": True,
                    "status": "offline",
                }], f)

            # Unknown node returns 4-tuple cleanly without crashing
            ok_miss, err_miss, node_miss, diag_miss = ssh_nodes.test_registered_node_ssh(
                "no-such-node", nodes_path_override=nodes_path, ssh_dir_override=ssh_dir
            )
            self.assertFalse(ok_miss)
            self.assertEqual(err_miss, "Node not found")
            self.assertEqual(node_miss, {})
            self.assertFalse(diag_miss["ok"])

            # Online node updates nodes.json and measures latency + capabilities
            with patch("core.ssh_nodes.probe_node_profile", return_value={
                "ok": True,
                "via_proxy": True,
                "profile": {"cpu_cores": 4, "ram_mb": 8192, "wan_mtu": 1500, "has_root": True},
            }):
                ok_on, err_on, node_on, diag_on = ssh_nodes.test_registered_node_ssh(
                    "node-s3", nodes_path_override=nodes_path, ssh_dir_override=ssh_dir
                )
            self.assertTrue(ok_on)
            self.assertEqual(err_on, "")
            self.assertEqual(node_on["status"], "online")
            self.assertGreaterEqual(diag_on["latency_ms"], 0.0)
            self.assertTrue(diag_on["via_proxy"])
            self.assertTrue(diag_on["has_root"])
            self.assertEqual(diag_on["auth_mode"], "enrolled_key")

            # Unreachable node marks offline and surfaces error details
            with patch("core.ssh_nodes.probe_node_profile", return_value={
                "ok": False,
                "error": "SSH connection timed out",
            }):
                ok_off, err_off, node_off, diag_off = ssh_nodes.test_registered_node_ssh(
                    "node-s3", nodes_path_override=nodes_path, ssh_dir_override=ssh_dir
                )
            self.assertFalse(ok_off)
            self.assertEqual(err_off, "SSH connection timed out")
            self.assertEqual(node_off["status"], "offline")
            self.assertFalse(diag_off["ok"])
            self.assertEqual(diag_off["error"], "SSH connection timed out")

            # Primary node returns local host diagnostics cleanly without touching nodes store
            with patch("core.ssh_nodes.get_primary_node_record", return_value={
                "id": "primary",
                "label": "Primary",
                "host": "198.51.100.1",
                "port": 22,
                "username": "root",
                "is_primary": True,
                "status": "online",
                "profile": {"has_root": True},
            }):
                ok_pri, _, node_pri, diag_pri = ssh_nodes.test_registered_node_ssh("primary")
            self.assertTrue(ok_pri)
            self.assertTrue(node_pri["is_primary"])
            self.assertEqual(diag_pri["auth_mode"], "local")
            self.assertGreaterEqual(diag_pri["latency_ms"], 0.0)

        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "tunnels_canvas.js"), "r", encoding="utf-8") as cf:
            canvas_js = cf.read()
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "tunnels.js"), "r", encoding="utf-8") as tf:
            tunnels_js = tf.read()
        self.assertIn('data-act="test-node-ssh"', canvas_js)
        self.assertIn("n8n-node-ssh-btn", canvas_js)
        self.assertIn("actionHandlers.onTestNodeSsh?.(nodeId)", canvas_js)
        self.assertIn("export function testNodeSsh(nodeId)", tunnels_js)
        self.assertIn("/test-ssh", tunnels_js)
        self.assertIn("data.node.id", tunnels_js)

    def test_multi_carrier_gre_ipip_validation_cli_discovery_diagnostics_and_ui(self):
        """Verifies multi-carrier GRE/IPIP (fou, direct, 6to4, 4in6) validation, CLI flags, discovery, diagnostics, and Web UI wiring."""
        # 1. Validation: fou, direct, 6to4, 4in6 + rejection of invalid carrier / bad IPv6
        ok_dir, err_dir, cfg_dir = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "ipip_fou",
            "carrier": "direct",
            "iran_node_id": "primary",
            "kharej_node_id": "kh-1",
            "tunnel_id": 21,
            "iran_public_ip": "198.51.100.1",
            "kharej_public_ip": "203.0.113.2",
            "mtu": 1420,
        })
        self.assertTrue(ok_dir, err_dir)
        self.assertEqual(cfg_dir["carrier"], "direct")
        self.assertEqual(cfg_dir["port"], 0)
        cmd_dir = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/IPIP-FOU/ipip-fou.sh", "iran", cfg_dir)
        self.assertIn("--carrier direct", cmd_dir)
        self.assertNotIn("--port", cmd_dir)

        ok_6to4, err_6to4, cfg_6to4 = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "gre_fou",
            "carrier": "6to4",
            "iran_node_id": "primary",
            "kharej_node_id": "kh-1",
            "tunnel_id": 22,
            "iran_public_ip": "198.51.100.1",
            "kharej_public_ip": "203.0.113.2",
            "local_spoof": "198.51.100.1",
            "remote_spoof": "194.225.152.22",
            "mtu": 1380,
            "gre_key": 22,
        })
        self.assertTrue(ok_6to4, err_6to4)
        self.assertEqual(cfg_6to4["carrier"], "6to4")
        cmd_6to4 = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/GRE-FOU/fou.sh", "iran", cfg_6to4)
        self.assertIn("--carrier 6to4", cmd_6to4)
        self.assertIn("--remote-spoof 194.225.152.22", cmd_6to4)

        ok_4in6, err_4in6, cfg_4in6 = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "gre_fou",
            "carrier": "4in6",
            "iran_node_id": "primary",
            "kharej_node_id": "kh-1",
            "tunnel_id": 23,
            "iran_public_ip": "198.51.100.1",
            "kharej_public_ip": "203.0.113.2",
            "iran_public_ipv6": "2001:db8:1::1",
            "kharej_public_ipv6": "2001:db8:2::2",
            "local_spoof": "198.51.100.1",
            "remote_spoof": "194.225.152.23",
            "mtu": 1380,
            "gre_key": 23,
        })
        self.assertTrue(ok_4in6, err_4in6)
        self.assertEqual(cfg_4in6["carrier"], "4in6")
        self.assertEqual(cfg_4in6["local_spoof"], "")
        self.assertEqual(cfg_4in6["remote_spoof"], "")
        cmd_4in6 = tunnel_manager.build_install_command("/opt/xforwarder/tunnels/GRE-FOU/fou.sh", "kharej", cfg_4in6)
        self.assertIn("--carrier 4in6", cmd_4in6)
        self.assertIn("--local-v6 2001:db8:2::2", cmd_4in6)
        self.assertIn("--remote-v6 2001:db8:1::1", cmd_4in6)
        self.assertNotIn("--remote-spoof", cmd_4in6)

        ok_bad_c, _, _ = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "gre_fou",
            "carrier": "wss",
            "iran_node_id": "primary",
            "kharej_node_id": "kh-1",
            "iran_public_ip": "198.51.100.1",
            "kharej_public_ip": "203.0.113.2",
        })
        self.assertFalse(ok_bad_c)

        ok_bad_v6, _, _ = tunnel_manager.validate_create_tunnel_payload({
            "protocol": "ipip_fou",
            "carrier": "4in6",
            "iran_node_id": "primary",
            "kharej_node_id": "kh-1",
            "iran_public_ip": "198.51.100.1",
            "kharej_public_ip": "203.0.113.2",
            "iran_public_ipv6": "fe80::1",
            "kharej_public_ipv6": "2001:db8:2::2",
        })
        self.assertFalse(ok_bad_v6)
        self.assertFalse(tunnel_manager._is_valid_ipv6("::ffff:192.0.2.1"))
        self.assertFalse(tunnel_manager._is_valid_ipv6("fe80::1"))

        for bool_port in (True, False):
            ok_bool_port, _, _ = tunnel_manager.validate_create_tunnel_payload({
                "protocol": "gre_fou",
                "carrier": "fou",
                "iran_node_id": "primary",
                "kharej_node_id": "kh-1",
                "iran_public_ip": "198.51.100.1",
                "kharej_public_ip": "203.0.113.2",
                "port": bool_port,
            })
            self.assertFalse(ok_bool_port, f"Boolean port={bool_port} must be rejected")

        # 2. Discovery script parsing & pairing
        self.assertIn("CARRIER_MODE", tunnel_discovery._NODE_DISCOVERY_SCRIPT)
        self.assertIn("LOCAL_V6", tunnel_discovery._NODE_DISCOVERY_SCRIPT)
        self.assertIn("SIT_IF", tunnel_discovery._NODE_DISCOVERY_SCRIPT)
        paired = tunnel_discovery.pair_discovered_tunnels([
            {
                "node_id": "primary", "node_label": "Iran", "id": 23, "protocol": "gre_fou",
                "carrier": "4in6", "ifname": "gre23", "role": "iran",
                "local_real": "", "remote_real": "", "local_v6": "2001:db8:1::1", "remote_v6": "2001:db8:2::2",
                "subnet_prefix": "10.80.23", "local_tun": "10.80.23.1/30", "remote_tun": "10.80.23.2",
                "mtu": 1380, "port": 0, "gre_key": 23, "status": "active", "link_up": True,
            },
            {
                "node_id": "kh-1", "node_label": "Kharej", "id": 23, "protocol": "gre_fou",
                "carrier": "4in6", "ifname": "gre23", "role": "kharej",
                "local_real": "", "remote_real": "", "local_v6": "2001:db8:2::2", "remote_v6": "2001:db8:1::1",
                "subnet_prefix": "10.80.23", "local_tun": "10.80.23.2/30", "remote_tun": "10.80.23.1",
                "mtu": 1380, "port": 0, "gre_key": 23, "status": "active", "link_up": True,
            },
        ])
        self.assertEqual(len(paired), 1)
        self.assertTrue(paired[0]["paired"])
        self.assertEqual(paired[0]["carrier"], "4in6")
        self.assertEqual(paired[0]["iran_public_ipv6"], "2001:db8:1::1")
        self.assertEqual(paired[0]["kharej_public_ipv6"], "2001:db8:2::2")

        # 3. Carrier-aware diagnostics (no false-positive FOU missing error on 6to4 / direct)
        from types import SimpleNamespace

        def fake_diag_runner(*_a, **_kw):
            return SimpleNamespace(
                returncode=0,
                stdout="SVC=active\nLINK=1\nSIT_UP=1\nNFT_UP=1\nPMTU_OK=1\n---PING---\n6 packets transmitted, 6 received, 0% packet loss, rtt min/avg/max/mdev = 40.1/41.2/42.3/0.4 ms\n",
                stderr="",
            )

        diag = tunnel_manager.test_tunnel_end_to_end(
            {
                "protocol": "ipip_fou",
                "iran": {"node_id": "primary", "id": 22, "ifname": "ipip22", "remote_tun": "10.81.22.2", "mtu": 1380, "port": 0, "carrier": "6to4", "sit_if": "sit-ipip22"},
                "kharej": None,
            },
            runner=fake_diag_runner,
        )
        self.assertTrue(diag["ok"])
        self.assertTrue(diag["healthy"])
        self.assertEqual(diag["diagnosis"], [])

        # Edge cases: legacy encap='no' resolves to direct, and 6to4 missing nftables produces explicit diagnosis
        diag_legacy_direct = tunnel_manager.test_tunnel_end_to_end(
            {
                "protocol": "gre_fou",
                "iran": {"node_id": "primary", "id": 22, "ifname": "gre22", "remote_tun": "10.80.22.2", "mtu": 1400, "port": 0, "encap": "no"},
                "kharej": None,
            },
            runner=fake_diag_runner,
        )
        self.assertTrue(diag_legacy_direct["ok"])
        self.assertTrue(diag_legacy_direct["healthy"])

        def fake_missing_nft_runner(*_a, **_kw):
            return SimpleNamespace(
                returncode=0,
                stdout="SVC=active\nLINK=1\nSIT_UP=1\nNFT_UP=0\nPMTU_OK=1\n---PING---\n6 packets transmitted, 6 received, 0% packet loss, rtt min/avg/max/mdev = 40.1/41.2/42.3/0.4 ms\n",
                stderr="",
            )

        diag_missing_nft = tunnel_manager.test_tunnel_end_to_end(
            {
                "protocol": "ipip_fou",
                "iran": {"node_id": "primary", "id": 22, "ifname": "ipip22", "remote_tun": "10.81.22.2", "mtu": 1380, "port": 0, "carrier": "6to4"},
                "kharej": None,
            },
            runner=fake_missing_nft_runner,
        )
        self.assertTrue(diag_missing_nft["ok"])
        self.assertFalse(diag_missing_nft["healthy"])
        self.assertTrue(any("nftables table for 6to4" in d for d in diag_missing_nft["diagnosis"]))

        # Rebuild config collector prefers live endpoint metadata over stale managed_tunnels record
        import json as _json
        import tempfile as _tempfile
        with _tempfile.TemporaryDirectory() as td:
            npath = os.path.join(td, "nodes.json")
            tpath = os.path.join(td, "tunnels.json")
            with open(npath, "w", encoding="utf-8") as nf:
                _json.dump([
                    {"id": "primary", "host": "198.51.100.1", "profile": {"wan_iface": "eth0"}},
                    {"id": "kh-1", "host": "203.0.113.2", "profile": {"wan_iface": "eth0"}},
                ], nf)
            with open(tpath, "w", encoding="utf-8") as tfp:
                _json.dump([
                    {"pair_id": "pair-22", "protocol": "gre_fou", "iran_node_id": "primary", "kharej_node_id": "kh-1", "tunnel_id": 22, "carrier": "fou", "port": 4500},
                ], tfp)

            def fake_reb_runner(*_a, **_kw):
                return SimpleNamespace(
                    returncode=0,
                    stdout=_json.dumps({
                        "local_real": "198.51.100.1", "remote_real": "203.0.113.2", "wan_iface": "eth0",
                        "carrier": "direct", "local_v6": "", "remote_v6": "", "sit_if": "",
                        "local_tun": "10.80.22.1/30", "remote_tun": "10.80.22.2", "mtu": "1400", "port": "",
                    }),
                    stderr="",
                )

            ok_reb, err_reb, cfg_reb = tunnel_manager._collect_rebuild_cfg(
                {"iran": {"node_id": "primary", "id": 22}, "kharej": {"node_id": "kh-1", "id": 22}},
                [("primary", 22), ("kh-1", 22)],
                "gre_fou",
                "pair-22",
                {},
                nodes_path_override=npath,
                tunnels_path_override=tpath,
                runner=fake_reb_runner,
            )
            self.assertTrue(ok_reb, err_reb)
            self.assertEqual(cfg_reb["carrier"], "direct")
            self.assertEqual(cfg_reb["port"], 0)

        # 4. Web UI & i18n wiring
        with open(os.path.join(REPO_ROOT, "web", "index.html"), "r", encoding="utf-8") as hf:
            html = hf.read()
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "tunnels.js"), "r", encoding="utf-8") as tf:
            tjs = tf.read()
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "tunnels_canvas.js"), "r", encoding="utf-8") as cf:
            cjs = cf.read()
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "i18n.js"), "r", encoding="utf-8") as inf:
            ijs = inf.read()
        for tok in ("wizCarrier", "wizCarrierHint", "wizIranIpv6", "rebCarrier", "rebCarrierHint", "rebIranIpv6"):
            self.assertIn(tok, html)
            self.assertIn(tok, tjs)
        self.assertIn("syncWizardCarrierVisibility", tjs)
        self.assertIn("syncRebuildCarrierVisibility", tjs)
        self.assertIn("tunnels.spec_carrier", cjs)
        for key in ("tunnels.carrier_desc_fou", "tunnels.carrier_desc_direct", "tunnels.carrier_desc_6to4", "tunnels.carrier_desc_4in6"):
            self.assertEqual(ijs.count(f'"{key}"'), 2, f"Expected EN+FA i18n key for {key}")

    def test_per_node_discovery_cache_scoped_invalidation_and_patch_helpers(self):
        """Verifies per-node caching, partial error tolerance, targeted node_ids refresh, and instant cache patching."""
        import core.tunnel_discovery as td

        td.invalidate_tunnel_discovery_cache()
        try:
            nodes_sample = [
                {"id": "primary", "label": "Primary", "is_primary": True, "host": "198.51.100.1", "status": "online", "profile": {"hostname": "ir"}},
                {"id": "kh-ok", "label": "Kharej OK", "is_primary": False, "host": "203.0.113.10", "status": "online", "profile": {"hostname": "de"}},
                {"id": "kh-err", "label": "Kharej Offline", "is_primary": False, "host": "203.0.113.99", "status": "offline", "profile": {}},
            ]
            probed = []

            def fake_discover(nid, label="", **kwargs):
                probed.append(nid)
                if nid == "kh-err":
                    return {"ok": False, "node_id": nid, "error": "SSH timeout", "tunnels": []}
                role = "iran" if nid == "primary" else "kharej"
                return {
                    "ok": True,
                    "node_id": nid,
                    "tunnels": [{"node_id": nid, "id": 1, "protocol": "ipip_fou", "role": role, "subnet_prefix": "10.81.1", "status": "active", "link_up": True}],
                }

            with patch("core.tunnel_discovery.list_all_nodes", return_value=nodes_sample), \
                 patch("core.tunnel_discovery.discover_node_tunnels", side_effect=fake_discover):
                r1 = td.discover_all_tunnels(managed_loader=lambda: [])
                self.assertEqual(sorted(probed), ["kh-err", "kh-ok", "primary"])
                self.assertEqual(len(r1["node_errors"]), 1)
                self.assertEqual(len(r1["tunnels"]), 1)

                # Partial error result IS cached for 15s so repeated page opens don't stall
                probed.clear()
                r2 = td.discover_all_tunnels(managed_loader=lambda: [])
                self.assertEqual(probed, [])
                self.assertEqual(r2["tunnels"], r1["tunnels"])

                # Targeted refresh of a single node only probes that node (and any uncached failed node), reusing healthy nodes
                probed.clear()
                td.discover_all_tunnels(managed_loader=lambda: [], refresh_node_ids=["kh-ok"])
                self.assertIn("kh-ok", probed)
                self.assertNotIn("primary", probed)

                # Scoped invalidation keeps untouched nodes cached
                td.invalidate_tunnel_discovery_cache(node_ids=["primary"])
                probed.clear()
                td.discover_all_tunnels(managed_loader=lambda: [])
                self.assertIn("primary", probed)
                self.assertNotIn("kh-ok", probed)

            # Instant cache patch helpers
            new_node = {"id": "kh-new", "label": "FR", "is_primary": False, "host": "203.0.113.55", "status": "online", "profile": {}}
            td.patch_discovery_cache_node(new_node)
            with td._DISCOVERY_CACHE_LOCK:
                snap = td._DISCOVERY_CACHE.get("data") or {}
                node_ids = [n["id"] for n in snap.get("nodes", [])]
            self.assertIn("kh-new", node_ids)

            td.patch_discovery_cache_remove_tunnel(
                pair_id="ipip_fou:primary:1->kh-ok:1",
                targets=[("primary", "ipip_fou", 1), ("kh-ok", "ipip_fou", 1)],
                protocol="ipip_fou",
            )
            with td._DISCOVERY_CACHE_LOCK:
                snap = td._DISCOVERY_CACHE.get("data") or {}
                self.assertEqual(snap.get("tunnels"), [])

            td.patch_discovery_cache_remove_node("kh-new")
            with td._DISCOVERY_CACHE_LOCK:
                snap = td._DISCOVERY_CACHE.get("data") or {}
                self.assertNotIn("kh-new", [n["id"] for n in snap.get("nodes", [])])
        finally:
            td.invalidate_tunnel_discovery_cache()

    def test_tunnels_realtime_canvas_reconciliation_and_optimistic_ui(self):
        """Verifies zero-flicker keyed canvas reconciliation, hover SVG optimization, and optimistic CRUD in tunnels.js."""
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        tunnels_js = (root / "web" / "js" / "modules" / "tunnels.js").read_text(encoding="utf-8")
        canvas_js = (root / "web" / "js" / "modules" / "tunnels_canvas.js").read_text(encoding="utf-8")
        web_py = (root / "core" / "web_server.py").read_text(encoding="utf-8")

        # Canvas must support keyed reconciliation, in-place selection, and non-destructive hover wire highlights
        for token in ("function reconcileColumn(", "function applySelectionChange(", "export function updateWireHighlights(", "data-wire-group"):
            self.assertIn(token, canvas_js)

        # Hover handlers must call updateWireHighlights instead of drawCanvasWires
        hover_block = canvas_js.split('stage.addEventListener("mouseover"', 1)[1].split("document.getElementById(\"n8nInspectorBar\")", 1)[0]
        self.assertIn("updateWireHighlights()", hover_block)
        self.assertNotIn("drawCanvasWires()", hover_block)

        # Click selection handlers must call applySelectionChange instead of full renderTunnelsCanvas
        click_block = canvas_js.split('stage.addEventListener("click"', 1)[1].split('stage.addEventListener("mouseover"', 1)[0]
        self.assertIn("applySelectionChange(", click_block)
        self.assertNotIn("renderTunnelsCanvas(", click_block)

        # Frontend tunnels.js must enforce sequence guard, session snapshot, and optimistic delete without blocking refresh=1
        for token in ("workspaceFetchSeq", "applyLocalWorkspaceMutation", "saveTunnelsSessionSnapshot", "loadTunnelsSessionSnapshot"):
            self.assertIn(token, tunnels_js)

        del_node_block = tunnels_js.split("export async function deleteNodeItem", 1)[1].split("// ── Create Tunnel Wizard", 1)[0]
        self.assertIn("applyLocalWorkspaceMutation(", del_node_block)
        self.assertNotIn("force: true", del_node_block)

        # Backend GET /api/tunnels supports targeted ?node_ids=...
        self.assertIn('params.get("node_ids"', web_py)
        self.assertIn("refresh_node_ids=refresh_node_ids", web_py)

        # Animation polish: smooth wire tracking, enter/exit lifecycle, inspector diffing, and busy cleanup
        for token in ("export function animateWiresForDuration(", "export function flashCanvasEntity(", "is-wire-entering", "inspSig", "n8n-insp-enter"):
            self.assertIn(token, canvas_js)

        for token in ("animateWiresForDuration(", "flashCanvasEntity(", "g[data-wire-group]", "animateCanvasTransition(", "is-exiting-ghost", "data-wire-exiting-clone"):
            self.assertIn(token, tunnels_js)

        trig_finally = tunnels_js.split("export async function triggerTunnelAction", 1)[1].split("} finally {", 1)[1].split("export async function runTunnelTest", 1)[0]
        self.assertIn('setTunnelVisualState(idx, actionKey, visualCls, false)', trig_finally)

        for css_rel in (("web", "css", "components.css"), ("web", "style.css")):
            css_text = root.joinpath(*css_rel).read_text(encoding="utf-8")
            for token in ("xfwdBgSweep", "xfwdFlashOk", "xfwdInspFade", "is-wire-exiting", "prefers-reduced-motion"):
                self.assertIn(token, css_text)

        # Audited UI/canvas fixes: cancelWireAnimation, langKey signature, deferred wire-enter clear, seq-guarded loading clear, secret scrub
        self.assertIn("export function cancelWireAnimation(", canvas_js)
        self.assertIn("cancelWireAnimation();", tunnels_js)
        self.assertIn("langKey", canvas_js)
        for ghost_tok in ("ghost:add-node-src|${langKey}", "ghost:create-tunnel|${langKey}", "ghost:add-exit|${langKey}"):
            self.assertIn(ghost_tok, canvas_js)
        draw_wires_body = canvas_js.split("export function drawCanvasWires()", 1)[1].split("export function renderTunnelsCanvasSkeleton()", 1)[0]
        self.assertIn("recentEnteringTunnelKeys.clear();", draw_wires_body)
        render_canvas_body = canvas_js.split("export function renderTunnelsCanvas(", 1)[1].split("export function initTunnelsCanvas(", 1)[0]
        self.assertNotIn("recentEnteringTunnelKeys.clear();", render_canvas_body)
        self.assertIn("clearCanvasSyncPill(mySeq);", tunnels_js)
        for sync_tok in ("showCanvasSyncPill", "clearCanvasSyncPill", "activeVisibleSyncTimers", "pendingDeleteNodeIds", "findMatchingTunnelIndex", "replacePairKey"):
            self.assertIn(sync_tok, tunnels_js)
        self.assertNotIn("is-pending-delete", del_node_block)
        self.assertIn("animateCanvasTransition(", del_node_block)
        self.assertIn("parseJsonSafe(res)", del_node_block)
        self.assertIn("affectedTunnels", del_node_block)
        save_node_block = tunnels_js.split("async function handleSaveNodeForm", 1)[1].split("async function _probeExistingNode", 1)[0]
        self.assertIn("animateCanvasTransition(", save_node_block)
        poll_job_block = tunnels_js.split("async function pollModalJobProgress", 1)[1].split("function pollTunnelDeploymentJob", 1)[0]
        self.assertIn("animateCanvasTransition(", poll_job_block)
        self.assertIn("findMatchingTunnelIndex(", poll_job_block)
        for sec_tok in ('"ca_pem"', '"uuid"', '"api_key"'):
            self.assertIn(sec_tok, tunnels_js)

        # Optimistic delete + zero-reflow out-of-flow GPU exit + sibling FLIP
        self.assertIn("pendingDeleteTunnelKeys", tunnels_js)
        self.assertIn("translate(${dx}px, ${dy}px)", tunnels_js)
        for css_rel in (("web", "css", "components.css"), ("web", "style.css")):
            css_text = root.joinpath(*css_rel).read_text(encoding="utf-8")
            n8n_del = css_text.split(".n8n-node.is-deleting {", 1)[1].split("}", 1)[0]
            self.assertNotIn("max-height", n8n_del)

    def test_discovery_cache_generation_prevents_inflight_resurrection(self):
        """Verifies concurrent node removal during an in-flight discovery prevents stale cache resurrection."""
        import threading
        import core.tunnel_discovery as td

        td.invalidate_tunnel_discovery_cache()
        try:
            started_ev = threading.Event()
            release_ev = threading.Event()
            nodes_initial = [
                {"id": "primary", "label": "Primary", "is_primary": True, "host": "198.51.100.1", "status": "online", "profile": {"hostname": "ir"}},
                {"id": "kh-del", "label": "DeleteMe", "is_primary": False, "host": "203.0.113.77", "status": "online", "profile": {"hostname": "de"}},
            ]

            def slow_discover(nid, label="", **kwargs):
                if nid == "kh-del":
                    started_ev.set()
                    release_ev.wait(timeout=3.0)
                return {"ok": True, "node_id": nid, "tunnels": []}

            holder = {}

            def run_disc():
                with patch("core.tunnel_discovery.list_all_nodes", return_value=nodes_initial), \
                     patch("core.tunnel_discovery.discover_node_tunnels", side_effect=slow_discover):
                    holder["res"] = td.discover_all_tunnels(managed_loader=lambda: [])

            th = threading.Thread(target=run_disc, daemon=True)
            th.start()
            self.assertTrue(started_ev.wait(timeout=2.0), "In-flight discovery did not reach kh-del worker")
            td.patch_discovery_cache_remove_node("kh-del")
            release_ev.set()
            th.join(timeout=3.0)

            with td._DISCOVERY_CACHE_LOCK:
                self.assertIsNone(td._DISCOVERY_CACHE.get("data"))
                self.assertIsNone(td._DISCOVERY_CACHE.get("stale"))
                self.assertNotIn("kh-del", td._NODE_DISCOVERY_CACHE)
        finally:
            td.invalidate_tunnel_discovery_cache()

    def test_patch_discovery_cache_remove_tunnel_malformed_id_and_unmanaged(self):
        """Verifies patch_discovery_cache_remove_tunnel handles malformed IDs and unmanaged tunnels safely."""
        import core.tunnel_discovery as td

        td.invalidate_tunnel_discovery_cache()
        try:
            with td._DISCOVERY_CACHE_LOCK:
                td._NODE_DISCOVERY_CACHE["primary"] = {
                    "ts": 999999999.0,
                    "ok": True,
                    "tunnels": [
                        {"node_id": "primary", "protocol": "gre_fou", "id": "bad-id"},
                        {"node_id": "primary", "protocol": "gre_fou", "id": 7},
                    ],
                }
                td._DISCOVERY_CACHE["data"] = {
                    "ok": True,
                    "nodes": [{"id": "primary"}],
                    "raw_endpoints": [
                        {"node_id": "primary", "protocol": "gre_fou", "id": "bad-id"},
                        {"node_id": "primary", "protocol": "gre_fou", "id": 7},
                    ],
                    "tunnels": [
                        {
                            "pair_id": "",
                            "protocol": "gre_fou",
                            "iran": {"node_id": "primary", "protocol": "gre_fou", "id": 7},
                            "kharej": None,
                        },
                        {
                            "pair_id": "gre_fou:primary:9->kh-1:9",
                            "protocol": "gre_fou",
                            "iran": {"node_id": "primary", "protocol": "gre_fou", "id": 9},
                            "kharej": {"node_id": "kh-1", "protocol": "gre_fou", "id": 9},
                        },
                    ],
                }
                td._DISCOVERY_CACHE["stale"] = dict(td._DISCOVERY_CACHE["data"])

            td.patch_discovery_cache_remove_tunnel(
                pair_id="",
                targets=[("primary", "gre_fou", 7), ("primary", "gre_fou", "not-a-num")],
                protocol="gre_fou",
            )

            with td._DISCOVERY_CACHE_LOCK:
                node_tuns = td._NODE_DISCOVERY_CACHE["primary"]["tunnels"]
                self.assertEqual(len(node_tuns), 1)
                self.assertEqual(node_tuns[0]["id"], "bad-id")
                snap = td._DISCOVERY_CACHE["data"]
                self.assertEqual(len(snap["raw_endpoints"]), 1)
                self.assertEqual(len(snap["tunnels"]), 1)
                self.assertEqual(snap["tunnels"][0]["pair_id"], "gre_fou:primary:9->kh-1:9")
        finally:
            td.invalidate_tunnel_discovery_cache()

    def test_tunnels_crud_helpers_and_sync_pill_edge_cases(self):
        """Verifies sync pill tracking, modal reset hygiene, and node/tunnel CRUD helper edge cases."""
        import shutil
        import subprocess
        from pathlib import Path

        root = Path(REPO_ROOT)
        tunnels_js = (root / "web" / "js" / "modules" / "tunnels.js").read_text(encoding="utf-8")

        begin_block = tunnels_js.split("function beginModalJobTracking(", 1)[1].split("function closeJobProgressModal(", 1)[0]
        self.assertIn('modal.dataset.completedPairId = "";', begin_block)
        self.assertIn('modal.dataset.rebuildPairKey = "";', begin_block)

        reset_block = tunnels_js.split("export function resetTunnelsWorkspaceState()", 1)[1].split("function _stripSnapshotSecrets(", 1)[0]
        self.assertIn("clearCanvasSyncPill();", reset_block)
        self.assertIn("pendingDeleteNodeIds.clear();", reset_block)
        self.assertIn("pendingDeleteTunnelKeys.clear();", reset_block)

        node_bin = shutil.which("node")
        if node_bin:
            pair_key_fn = "function getTunnelPairKey(" + tunnels_js.split("function getTunnelPairKey(", 1)[1].split("function _stripDeletedNodesFromTunnels(", 1)[0]
            strip_fn = "function _stripDeletedNodesFromTunnels(" + tunnels_js.split("function _stripDeletedNodesFromTunnels(", 1)[1].split("function findMatchingTunnelIndex(", 1)[0]
            find_fn = "function findMatchingTunnelIndex(" + tunnels_js.split("function findMatchingTunnelIndex(", 1)[1].split("function setModalLoading(", 1)[0]

            js_script = (
                f"{pair_key_fn}\n{strip_fn}\n{find_fn}\n"
                "const assertEq = (a, b, label) => {"
                "  if (JSON.stringify(a) !== JSON.stringify(b)) throw new Error(label + ': ' + JSON.stringify(a) + ' != ' + JSON.stringify(b));"
                "};"
                "assertEq(_stripDeletedNodesFromTunnels(null, new Set(['n1'])), [], 'null list');"
                "const tuns = ["
                "  { pair_id: 'p1', protocol: 'gre_fou', paired: true, iran: { node_id: 'primary', id: 1 }, kharej: { node_id: 'kh1', id: 1 } },"
                "  { pair_id: 'p2', protocol: 'ipip_fou', paired: false, iran: null, kharej: { node_id: 'kh1', id: 2 } },"
                "  { pair_id: 'p3', protocol: 'tcp_tun', paired: true, iran: { node_id: 'primary', id: 3 }, kharej: { node_id: 'kh2', id: 3 } },"
                "];"
                "const stripped = _stripDeletedNodesFromTunnels(tuns, new Set(['kh1']));"
                "assertEq(stripped.length, 2, 'drops kh1-only tunnel while unpairing paired p1');"
                "assertEq(stripped[0].paired, false, 'p1 becomes unpaired');"
                "assertEq(stripped[0].kharej, null, 'p1 kharej nulled');"
                "assertEq(stripped[0].iran.node_id, 'primary', 'p1 iran preserved');"
                "assertEq(stripped[1].pair_id, 'p3', 'p3 untouched');"
                "const list = ["
                "  { protocol: 'gre_fou', iran: { node_id: 'primary', id: 5 }, kharej: { node_id: 'kh1', id: 5 } },"
                "  { pair_id: 'ipip_fou:primary:2->kh2:2', protocol: 'ipip_fou', iran: { node_id: 'primary', id: 2 }, kharej: { node_id: 'kh2', id: 2 } },"
                "];"
                "assertEq(findMatchingTunnelIndex(list, { pair_id: 'gre_fou:primary:5->kh1:5', protocol: 'gre_fou', iran: { node_id: 'primary', id: 5 }, kharej: { node_id: 'kh1', id: 5 } }, 'gre_fou:0'), 0, 'replacePairKey match');"
                "assertEq(findMatchingTunnelIndex(list, { pair_id: 'gre_fou:primary:5->kh1:5', protocol: 'gre_fou', iran: { node_id: 'primary', id: 5 }, kharej: { node_id: 'kh1', id: 5 } }, ''), 0, 'endpoint identity match');"
                "assertEq(findMatchingTunnelIndex(list, { pair_id: 'ipip_fou:primary:2->kh2:2' }, ''), 1, 'pair_id match');"
                "assertEq(findMatchingTunnelIndex(list, { pair_id: 'missing', protocol: 'udp_rotate', iran: { node_id: 'primary', id: 9 }, kharej: { node_id: 'kh2', id: 9 } }, ''), -1, 'unmatched returns -1');"
                "console.log('OK');"
            )
            proc = subprocess.run([node_bin, "-e", js_script], capture_output=True, text=True, check=True)
            self.assertEqual(proc.stdout.strip(), "OK")


if __name__ == "__main__":
    unittest.main()
