import unittest
import sys
import os

# Add project root to sys.path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.web_server import (
    get_network_interfaces_info,
    ping_target,
    is_ignored_interface,
    DEFAULT_IGNORED_INTERFACES,
)


class TestNetworkInterfaces(unittest.TestCase):
    def test_ping_target_safety(self):
        # Disallowed characters / injection vectors must return False, None immediately
        self.assertEqual(ping_target("127.0.0.1; rm -rf /"), (False, None))
        self.assertEqual(ping_target("10.0.0.1 && cat /etc/passwd"), (False, None))
        self.assertEqual(ping_target("$(whoami)"), (False, None))
        self.assertEqual(ping_target(""), (False, None))

    def test_ignored_interfaces_filter(self):
        # Default Linux kernel fallback devices must be ignored
        kernel_fallbacks = [
            "lo",
            "gre0",
            "gretap0",
            "erspan0",
            "tunl0",
            "sit0",
            "ip6tnl0",
            "ip6gre0",
            "ip6erspan0",
            "dummy0",
            "teql0",
        ]
        for dev in kernel_fallbacks:
            self.assertTrue(
                is_ignored_interface(dev),
                f"Kernel fallback device {dev} should be ignored"
            )
            self.assertIn(dev, DEFAULT_IGNORED_INTERFACES)

        # Container and hypervisor bridge devices must be ignored
        container_bridges = ["docker0", "docker_gwbridge", "veth89a12b", "virbr0", "virbr0-nic", "br-1234567890ab"]
        for dev in container_bridges:
            self.assertTrue(
                is_ignored_interface(dev),
                f"Container/hypervisor bridge {dev} should be ignored"
            )

        # Empty / whitespace must be ignored
        self.assertTrue(is_ignored_interface(""))
        self.assertTrue(is_ignored_interface("   "))

        # Actual legitimate user tunnel interfaces and WAN NICs must NOT be ignored
        valid_interfaces = [
            "gre1",
            "gre2",
            "gretap1",
            "ipip1",
            "tunl1",
            "ftcp0",
            "ftcp1",
            "awg0",
            "awg1",
            "wg0",
            "eth0",
            "ens18",
            "enp3s0",
        ]
        for dev in valid_interfaces:
            self.assertFalse(
                is_ignored_interface(dev),
                f"Legitimate interface {dev} should NOT be ignored"
            )

    def test_get_network_interfaces_structure(self):
        res = get_network_interfaces_info()
        self.assertIsInstance(res, dict)
        self.assertIn("primary_interface", res)
        self.assertIn("server_ips", res)
        self.assertIn("tunnel_interfaces", res)
        self.assertIn("updated_at", res)

        self.assertIsInstance(res["server_ips"], list)
        self.assertIsInstance(res["tunnel_interfaces"], list)

        # Server IPs should have expected structure
        for s_ip in res["server_ips"]:
            self.assertIn("ip", s_ip)
            self.assertIn("version", s_ip)
            self.assertIn(s_ip["version"], (4, 6))
            self.assertIn("interface", s_ip)
            self.assertTrue(s_ip.get("is_primary"))

        # Tunnel interfaces (if any) should have expected structure
        for t_if in res["tunnel_interfaces"]:
            self.assertIn("name", t_if)
            self.assertIn("ip", t_if)
            self.assertIn("state", t_if)
            self.assertIn("type", t_if)
            self.assertIn("reachable", t_if)
            # Primary WAN interface must never be inside tunnel_interfaces!
            self.assertNotEqual(t_if["name"], res["primary_interface"])
            # Fallback devices and loopback must never be in tunnel_interfaces
            self.assertFalse(
                is_ignored_interface(t_if["name"]),
                f"Ignored interface {t_if['name']} found in tunnel_interfaces!"
            )

    def test_bilateral_peer_resolution(self):
        import json
        from unittest.mock import patch

        # 1. Iran VPS local IP .1 -> resolves foreign peer .2
        mock_if_iran = [{
            "ifname": "gre1",
            "flags": ["UP"],
            "operstate": "UP",
            "link_type": "gre",
            "mtu": 1476,
            "addr_info": [{
                "family": "inet",
                "local": "10.81.15.1",
                "scope": "global"
            }]
        }]
        with patch("sys.platform", "linux"), \
             patch("subprocess.check_output", return_value=json.dumps(mock_if_iran)), \
             patch("core.web_server.load_config", return_value={"wan_interface": "eth0", "rules": []}), \
             patch.dict("core.web_server._NET_CACHE", {"data": None, "expires": 0}):
            info = get_network_interfaces_info()
            gre1 = next((t for t in info.get("tunnel_interfaces", []) if t["name"] == "gre1"), None)
            self.assertIsNotNone(gre1)
            self.assertEqual(gre1["ip"], "10.81.15.1")
            self.assertEqual(gre1["peer_ip"], "10.81.15.2")
            self.assertEqual(gre1["target_to_ping"], "10.81.15.2")

        # 2. Foreign VPS local IP .2 -> resolves Iran peer .1
        mock_if_foreign = [{
            "ifname": "gre1",
            "flags": ["UP"],
            "operstate": "UP",
            "link_type": "gre",
            "mtu": 1476,
            "addr_info": [{
                "family": "inet",
                "local": "10.81.15.2",
                "scope": "global"
            }]
        }]
        with patch("sys.platform", "linux"), \
             patch("subprocess.check_output", return_value=json.dumps(mock_if_foreign)), \
             patch("core.web_server.load_config", return_value={"wan_interface": "eth0", "rules": []}), \
             patch.dict("core.web_server._NET_CACHE", {"data": None, "expires": 0}):
            info = get_network_interfaces_info()
            gre1 = next((t for t in info.get("tunnel_interfaces", []) if t["name"] == "gre1"), None)
            self.assertIsNotNone(gre1)
            self.assertEqual(gre1["ip"], "10.81.15.2")
            self.assertEqual(gre1["peer_ip"], "10.81.15.1")
            self.assertEqual(gre1["target_to_ping"], "10.81.15.1")

        # 3. Subnet /30 pairs (.5 <-> .6)
        mock_if_sub30 = [{
            "ifname": "gre2",
            "flags": ["UP"],
            "operstate": "UP",
            "link_type": "gre",
            "mtu": 1476,
            "addr_info": [{
                "family": "inet",
                "local": "10.81.15.6",
                "scope": "global"
            }]
        }]
        with patch("sys.platform", "linux"), \
             patch("subprocess.check_output", return_value=json.dumps(mock_if_sub30)), \
             patch("core.web_server.load_config", return_value={"wan_interface": "eth0", "rules": []}), \
             patch.dict("core.web_server._NET_CACHE", {"data": None, "expires": 0}):
            info = get_network_interfaces_info()
            gre2 = next((t for t in info.get("tunnel_interfaces", []) if t["name"] == "gre2"), None)
            self.assertIsNotNone(gre2)
            self.assertEqual(gre2["peer_ip"], "10.81.15.5")
            self.assertEqual(gre2["target_to_ping"], "10.81.15.5")

        # 4. Explicit peer configured in kernel overrides calculation
        mock_if_explicit = [{
            "ifname": "tun1",
            "flags": ["UP"],
            "operstate": "UP",
            "link_type": "tun",
            "mtu": 1420,
            "addr_info": [{
                "family": "inet",
                "local": "10.81.15.1",
                "address": "10.81.15.99",
                "scope": "global"
            }]
        }]
        with patch("sys.platform", "linux"), \
             patch("subprocess.check_output", return_value=json.dumps(mock_if_explicit)), \
             patch("core.web_server.load_config", return_value={"wan_interface": "eth0", "rules": []}), \
             patch.dict("core.web_server._NET_CACHE", {"data": None, "expires": 0}):
            info = get_network_interfaces_info()
            tun1 = next((t for t in info.get("tunnel_interfaces", []) if t["name"] == "tun1"), None)
            self.assertIsNotNone(tun1)
            self.assertEqual(tun1["peer_ip"], "10.81.15.99")
            self.assertEqual(tun1["target_to_ping"], "10.81.15.99")

        # 5. Configured rule target matching /24 takes precedence over default bilateral calculation
        with patch("sys.platform", "linux"), \
             patch("subprocess.check_output", return_value=json.dumps(mock_if_iran)), \
             patch("core.web_server.load_config", return_value={
                 "wan_interface": "eth0",
                 "rules": [{"destinations": [{"target": "10.81.15.88"}]}]
             }), \
             patch.dict("core.web_server._NET_CACHE", {"data": None, "expires": 0}):
            info = get_network_interfaces_info()
            gre1 = next((t for t in info.get("tunnel_interfaces", []) if t["name"] == "gre1"), None)
            self.assertIsNotNone(gre1)
            self.assertEqual(gre1["peer_ip"], "10.81.15.88")
            self.assertEqual(gre1["target_to_ping"], "10.81.15.88")

        # 6. Non point-to-point host (e.g. .100) without known target remains unpeered
        mock_if_other = [{
            "ifname": "gre3",
            "flags": ["UP"],
            "operstate": "UP",
            "link_type": "gre",
            "mtu": 1476,
            "addr_info": [{
                "family": "inet",
                "local": "10.81.15.100",
                "scope": "global"
            }]
        }]
        with patch("sys.platform", "linux"), \
             patch("subprocess.check_output", return_value=json.dumps(mock_if_other)), \
             patch("core.web_server.load_config", return_value={"wan_interface": "eth0", "rules": []}), \
             patch.dict("core.web_server._NET_CACHE", {"data": None, "expires": 0}):
            info = get_network_interfaces_info()
            gre3 = next((t for t in info.get("tunnel_interfaces", []) if t["name"] == "gre3"), None)
            self.assertIsNotNone(gre3)
            self.assertEqual(gre3["peer_ip"], "")
            self.assertEqual(gre3["target_to_ping"], "")

        # 7. IPv6 bilateral pairs (::1 <-> ::2)
        mock_if_ipv6 = [{
            "ifname": "gre6",
            "flags": ["UP"],
            "operstate": "UP",
            "link_type": "gre",
            "mtu": 1476,
            "addr_info": [{
                "family": "inet6",
                "local": "fd00:81:15::1",
                "scope": "global"
            }]
        }]
        with patch("sys.platform", "linux"), \
             patch("subprocess.check_output", return_value=json.dumps(mock_if_ipv6)), \
             patch("core.web_server.load_config", return_value={"wan_interface": "eth0", "rules": []}), \
             patch.dict("core.web_server._NET_CACHE", {"data": None, "expires": 0}):
            info = get_network_interfaces_info()
            gre6 = next((t for t in info.get("tunnel_interfaces", []) if t["name"] == "gre6"), None)
            self.assertIsNotNone(gre6)
            self.assertEqual(gre6["peer_ip"], "fd00:81:15::2")
            self.assertEqual(gre6["target_to_ping"], "fd00:81:15::2")

    def test_topology_remote_endpoint_discovery_and_responsive_grid(self):
        """Verifies remote server IP/label discovery for topology cards, responsive auto-fill grid, and single-card cap."""
        import json
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from core.system_info import _discover_tunnel_remote_endpoints

        with tempfile.TemporaryDirectory() as tmp:
            up_dir = os.path.join(tmp, "bin")
            tcptun_dir = os.path.join(tmp, "tcptun")
            swan_dir = os.path.join(tmp, "swan")
            sysd_dir = os.path.join(tmp, "systemd")
            for d in (up_dir, tcptun_dir, swan_dir, sysd_dir):
                os.makedirs(d, exist_ok=True)

            with open(os.path.join(up_dir, "esp10-up.sh"), "w", encoding="utf-8") as f:
                f.write('LOCAL_REAL="79.175.189.52"\nREMOTE_REAL="64.118.156.49"\n')
            with open(os.path.join(tcptun_dir, "tcptun-10.conf"), "w", encoding="utf-8") as f:
                f.write('IFNAME="tcptun10"\nREMOTE_REAL="216.236.30.109"\n')
            with open(os.path.join(swan_dir, "esp-tun-12.conf"), "w", encoding="utf-8") as f:
                f.write('connections {\n  esp12 {\n    remote_addrs = 132.243.161.53\n  }\n}\n')
            with open(os.path.join(sysd_dir, "tcptun-tunnel-5.service"), "w", encoding="utf-8") as f:
                f.write('ExecStart=/usr/local/bin/tcptun --mode client --ifname tcptun5 --remote 143.246.202.2 --port 4433\n')

            mock_links = [
                {"ifname": "gre9", "linkinfo": {"info_data": {"remote": "191.40.4.93"}}},
                {"ifname": "esp13", "linkinfo": {"info_data": {"if_id": 13}}},
            ]
            mock_xfrm = [
                {"if_id": 13, "src": "191.40.4.154", "dst": "79.175.189.52"},
            ]

            def fake_run(cmd, **kwargs):
                if "link" in cmd:
                    return SimpleNamespace(returncode=0, stdout=json.dumps(mock_links))
                if "xfrm" in cmd:
                    return SimpleNamespace(returncode=0, stdout=json.dumps(mock_xfrm))
                return SimpleNamespace(returncode=1, stdout="")

            fake_nodes = [{"host": "64.118.156.49", "label": "Nube3"}]
            with patch("sys.platform", "linux"), \
                 patch("subprocess.run", side_effect=fake_run), \
                 patch("core.ssh_nodes.load_nodes_store", return_value=fake_nodes):
                rem_map, lbl_map = _discover_tunnel_remote_endpoints(
                    ["esp10", "esp12", "esp13", "gre9", "tcptun10", "tcptun5"],
                    {"79.175.189.52"},
                    up_bin_dir=up_dir,
                    tcptun_dir=tcptun_dir,
                    swan_dir=swan_dir,
                    systemd_dir=sysd_dir,
                )

            self.assertEqual(rem_map["esp10"], "64.118.156.49")
            self.assertEqual(rem_map["tcptun10"], "216.236.30.109")
            self.assertEqual(rem_map["esp12"], "132.243.161.53")
            self.assertEqual(rem_map["tcptun5"], "143.246.202.2")
            self.assertEqual(rem_map["gre9"], "191.40.4.93")
            self.assertEqual(rem_map["esp13"], "191.40.4.154")
            self.assertEqual(lbl_map.get("64.118.156.49"), "Nube3")

        # Verify UI CSS grid & stats.js rendering safeguards
        repo_root = Path(__file__).resolve().parent.parent
        comp_css = (repo_root / "web" / "css" / "components.css").read_text(encoding="utf-8")
        style_css = (repo_root / "web" / "style.css").read_text(encoding="utf-8")
        stats_js = (repo_root / "web" / "js" / "modules" / "stats.js").read_text(encoding="utf-8")

        for css in (comp_css, style_css):
            self.assertIn("repeat(auto-fill, minmax(min(100%, 340px), 1fr))", css)
            self.assertIn(".tunnel-grid.is-single", css)
            self.assertIn(".tunnel-remote-name", css)
        self.assertIn('tunnelGrid.classList.toggle("is-single", tunnels.length === 1)', stats_js)
        self.assertIn("compareNatural", stats_js)
        self.assertIn("remote_ip", stats_js)
        self.assertIn("overview.tunnel_remote", stats_js)


if __name__ == "__main__":
    unittest.main()
