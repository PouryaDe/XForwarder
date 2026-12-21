#!/usr/bin/env python3
"""
Unit & Integration tests for XForwarder DSR Return Routing & Detour Manager
(`core/dsr_routing.py`, REST API `/api/dsr-routing/*`, and UI integration).
Uses strictly fictional RFC 5737 documentation IPs and native unittest stdlib.
"""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from http.server import HTTPServer
from core import dsr_routing as dr
from core.ssh_nodes import save_nodes_store
from core.web_server import XForwarderWebHandler


def _make_fake_nodes(tmp_dir: str):
    """Creates two mutual mock SSH nodes in a temporary nodes.json file."""
    nodes_path = os.path.join(tmp_dir, "nodes.json")
    nodes = [
        {
            "id": "node-mac1",
            "label": "Edge-A",
            "host": "198.51.100.10",
            "port": 22,
            "username": "root",
            "auth_mode": "enrolled_key",
            "key_enrolled": True,
            "is_primary": False,
            "role_hint": "kharej",
            "status": "online",
            "profile": {"wan_ips": ["198.51.100.10"]},
        },
        {
            "id": "node-alex1",
            "label": "Edge-B",
            "host": "203.0.113.20",
            "port": 22,
            "username": "root",
            "auth_mode": "enrolled_key",
            "key_enrolled": True,
            "is_primary": False,
            "role_hint": "kharej",
            "status": "online",
            "profile": {"wan_ips": ["203.0.113.20"]},
        },
    ]
    save_nodes_store(nodes, path_override=nodes_path)
    return nodes_path


def _fleet_stdout_mac1():
    return """===ROUTES===
192.0.2.0/24 dev detourpeer0 scope link
198.51.100.0/24 dev detourfra1 scope link
===LINKS===
detourpeer0@NONE UNKNOWN 198.51.100.10 <POINTOPOINT,NOARP,UP,LOWER_UP>
detourfra1@NONE UNKNOWN 198.51.100.10 <POINTOPOINT,NOARP,UP,LOWER_UP>
===LINKD===
HDR 11: detourpeer0@NONE: <POINTOPOINT,UP> mtu 1480 qdisc noqueue
DET     link/ipip 198.51.100.10 peer 203.0.113.20 remote 203.0.113.20 local 198.51.100.10
HDR 12: detourfra1@NONE: <POINTOPOINT,UP> mtu 1480 qdisc noqueue
DET     link/ipip 198.51.100.10 peer 203.0.113.99 remote 203.0.113.99 local 198.51.100.10
===STATS===
STAT detourpeer0 rx_b=1000 tx_b=5000 rx_d=0 tx_d=0
STAT detourfra1 rx_b=2000 tx_b=9000 rx_d=0 tx_d=2
===NFT===
table ip xfwd_mci_detour {
    chain postrouting {
        type filter hook postrouting priority 300; policy accept;
        oifname { "detourpeer0", "detourfra1" } ip saddr 10.99.1.2 counter packets 120 bytes 102400 ip saddr set 198.51.100.250
    }
}
"""


def _fleet_stdout_alex1(overlap=False):
    extra = "192.0.2.0/24 dev detourpeer0 scope link\n" if overlap else "198.19.10.0/24 dev detourpeer0 scope link\n"
    return f"""===ROUTES===
{extra}===LINKS===
detourpeer0@NONE UNKNOWN 203.0.113.20 <POINTOPOINT,NOARP,UP,LOWER_UP>
detourfra2@NONE UNKNOWN 203.0.113.20 <POINTOPOINT,NOARP,UP,LOWER_UP>
===LINKD===
HDR 21: detourpeer0@NONE: <POINTOPOINT,UP> mtu 1480 qdisc noqueue
DET     link/ipip 203.0.113.20 peer 198.51.100.10 remote 198.51.100.10 local 203.0.113.20
HDR 22: detourfra2@NONE: <POINTOPOINT,UP> mtu 1480 qdisc noqueue
DET     link/ipip 203.0.113.20 peer 203.0.113.99 remote 203.0.113.99 local 203.0.113.20
===STATS===
STAT detourpeer0 rx_b=4000 tx_b=1200 rx_d=0 tx_d=0
STAT detourfra2 rx_b=100 tx_b=3000 rx_d=0 tx_d=0
===NFT===
table ip xfwd_mci_detour {{
    chain postrouting {{
        type filter hook postrouting priority 300; policy accept;
        oifname {{ "detourpeer0", "detourfra2" }} ip saddr 10.99.2.2 counter packets 50 bytes 40960 ip saddr set 203.0.113.250
    }}
}}
"""


class TestDsrRoutingCore(unittest.TestCase):
    def setUp(self):
        dr.invalidate_dsr_fleet_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.nodes_path = _make_fake_nodes(self.tmp.name)
        self.snap_path = os.path.join(self.tmp.name, "dsr_snap.json")

    def tearDown(self):
        dr.invalidate_dsr_fleet_cache()
        self.tmp.cleanup()

    def test_validate_dsr_cidr_and_iface(self):
        ok, _, c = dr.validate_dsr_cidr("198.51.100.42/24")
        self.assertTrue(ok)
        self.assertEqual(c, "198.51.100.0/24")

        ok, _, c = dr.validate_dsr_cidr("198.51.100.42")
        self.assertTrue(ok)
        self.assertEqual(c, "198.51.100.42/32")

        # Reject wildcards < /8, loopback, RFC 1918, CGNAT, IPv6, invalid text
        for bad in ("0.0.0.0/0", "10.0.0.0/4", "10.99.1.0/24", "172.16.0.0/16", "192.168.1.0/24", "100.64.0.0/16", "127.0.0.1/32", "2001:db8::/32", "not-an-ip", ""):
            ok_b, err_b, _ = dr.validate_dsr_cidr(bad)
            self.assertFalse(ok_b, f"Expected reject for {bad}")
            self.assertTrue(err_b)

        self.assertTrue(dr.validate_detour_iface("detourfra1"))
        self.assertTrue(dr.validate_detour_iface("detourch0"))
        self.assertFalse(dr.validate_detour_iface("eth0"))
        self.assertFalse(dr.validate_detour_iface("detour1; rm -rf /"))

    def test_classify_transit_hops(self):
        decix = dr.classify_transit_hops(["80.81.192.72", "85.132.90.170", "*"])
        self.assertTrue(decix["is_decix_delta"])
        self.assertEqual(decix["primary_carrier"], "DE-CIX / Delta Telecom")

        sparkle = dr.classify_transit_hops(["213.144.161.250", "89.221.34.225"])
        self.assertFalse(sparkle["is_decix_delta"])
        self.assertEqual(sparkle["primary_carrier"], "Sparkle (TI)")

        retn = dr.classify_transit_hops(["87.245.233.1"])
        self.assertFalse(retn["is_decix_delta"])
        self.assertEqual(retn["primary_carrier"], "RETN")

    def test_discover_fleet_and_loop_detection(self):
        def _fake_cmd(nid, cmd, **kwargs):
            if nid == "node-mac1":
                return {"ok": True, "stdout": _fleet_stdout_mac1(), "stderr": ""}
            return {"ok": True, "stdout": _fleet_stdout_alex1(overlap=False), "stderr": ""}

        with patch("core.dsr_routing.run_node_command", side_effect=_fake_cmd):
            fleet = dr.discover_dsr_fleet(
                force_refresh=True,
                nodes_path_override=self.nodes_path,
                snapshot_path_override=self.snap_path,
            )
        self.assertTrue(fleet["ok"])
        self.assertEqual(fleet["summary"]["ready_nodes"], 2)
        self.assertEqual(fleet["summary"]["loop_count"], 0)
        self.assertEqual(fleet["summary"]["total_tx_drops"], 2)
        self.assertEqual(len(fleet["exit_groups"]), 1)
        self.assertEqual(fleet["exit_groups"][0]["id"], "exit_hub_fra")

        # Now simulate an overlapping route on peer node
        def _fake_overlap(nid, cmd, **kwargs):
            if nid == "node-mac1":
                return {"ok": True, "stdout": _fleet_stdout_mac1(), "stderr": ""}
            return {"ok": True, "stdout": _fleet_stdout_alex1(overlap=True), "stderr": ""}

        with patch("core.dsr_routing.run_node_command", side_effect=_fake_overlap):
            fleet_ov = dr.discover_dsr_fleet(
                force_refresh=True,
                nodes_path_override=self.nodes_path,
                snapshot_path_override=self.snap_path,
            )
        self.assertEqual(fleet_ov["summary"]["loop_count"], 1)
        self.assertTrue(any(p["has_loop"] for p in fleet_ov["prefixes"] if p["cidr"] == "192.0.2.0/24"))

    def test_preflight_blocks_loop_and_applies_safe_route(self):
        calls = []

        def _fake_cmd(nid, cmd, **kwargs):
            calls.append((nid, cmd))
            if "===ROUTES===" in cmd:
                if nid == "node-mac1":
                    return {"ok": True, "stdout": _fleet_stdout_mac1(), "stderr": ""}
                return {"ok": True, "stdout": _fleet_stdout_alex1(overlap=False), "stderr": ""}
            return {"ok": True, "stdout": "RGET=198.19.10.1 dev detourfra1 src 10.99.61.1\n", "stderr": ""}

        # 1. Loop check: trying to route 198.19.10.0/24 on mac1->detourpeer0 (peer already routes it back!)
        with patch("core.dsr_routing.run_node_command", side_effect=_fake_cmd):
            ok, err, res = dr.apply_detour_routes(
                "198.19.10.0/24",
                {"node-mac1": "detourpeer0"},
                nodes_path_override=self.nodes_path,
            )
        self.assertFalse(ok)
        self.assertEqual(res.get("code"), "loop_detected")
        self.assertIn("loop", err.lower())
        self.assertFalse(any("ip route replace" in c for _, c in calls))

        # 2. Same-batch mutual peer loop blocked
        with patch("core.dsr_routing.run_node_command", side_effect=_fake_cmd):
            ok2, _, res2 = dr.apply_detour_routes(
                "203.0.113.0/24",
                {"node-mac1": "detourpeer0", "node-alex1": "detourpeer0"},
                nodes_path_override=self.nodes_path,
            )
        self.assertFalse(ok2)
        self.assertEqual(res2.get("code"), "loop_detected")

        # 3. Safe Exit Hub route applies cleanly
        calls.clear()
        with patch("core.dsr_routing.run_node_command", side_effect=_fake_cmd):
            ok3, err3, res3 = dr.apply_detour_routes(
                "203.0.113.0/24",
                {"node-mac1": "detourfra1", "node-alex1": "detourfra2"},
                nodes_path_override=self.nodes_path,
            )
        self.assertTrue(ok3, err3)
        self.assertEqual(len(res3["results"]), 2)
        self.assertTrue(any("ip route replace 203.0.113.0/24 dev detourfra1 proto 53" in c for _, c in calls))

    def test_test_target_and_broken_scanner(self):
        def _fake_cmd(nid, cmd, **kwargs):
            if "===ROUTES===" in cmd:
                if nid == "node-mac1":
                    return {"ok": True, "stdout": _fleet_stdout_mac1(), "stderr": ""}
                return {"ok": True, "stdout": _fleet_stdout_alex1(overlap=False), "stderr": ""}
            if "probe_ip" in cmd:
                if nid == "node-mac1":
                    return {"ok": True, "stdout": "JSON:" + json.dumps({
                        "route_get": "198.51.100.5 via 198.51.100.1 dev eth0",
                        "hops": ["80.81.192.72", "85.132.90.170"],
                        "slash16": "198.51.0.0/16",
                        "est": 0, "syn_recv": 12, "bytes_sent": 0, "bytes_retrans": 0,
                        "retrans_pct": 0.0, "backoff_ge2": 0, "rtt_med_ms": 0.0,
                    }), "stderr": ""}
                return {"ok": True, "stdout": "JSON:" + json.dumps({
                    "route_get": "198.51.100.5 via 203.0.113.1 dev eth0",
                    "hops": ["213.144.161.250"],
                    "slash16": "198.51.0.0/16",
                    "est": 10, "syn_recv": 0, "bytes_sent": 500000, "bytes_retrans": 1000,
                    "retrans_pct": 0.2, "backoff_ge2": 0, "rtt_med_ms": 88.0,
                }), "stderr": ""}
            if "by16 =" in cmd:
                return {"ok": True, "stdout": "JSON:" + json.dumps({
                    "203.0.0.0/16": {
                        "est": 25, "syn_recv": 4, "bytes_sent": 1000000, "bytes_retrans": 120000,
                        "retrans_pct": 12.0, "backoff_ge2": 3, "rtt_med_ms": 140.0, "sample_ip": "203.0.113.5",
                    }
                }), "stderr": ""}
            return {"ok": True, "stdout": "JSON:" + json.dumps({"203.0.113.5": ["80.81.192.69", "85.132.90.166"]}), "stderr": ""}

        with patch("core.dsr_routing.run_node_command", side_effect=_fake_cmd):
            ok_t, _, res_t = dr.test_dsr_target("198.51.100.5", nodes_path_override=self.nodes_path)
            self.assertTrue(ok_t)
            self.assertEqual(res_t["verdict"], "disrupted")
            self.assertEqual(res_t["recommended_action"], "peer_detour")

            ok_s, _, res_s = dr.scan_broken_dsr_prefixes(min_retrans_pct=5.0, min_sockets=5, nodes_path_override=self.nodes_path)
            self.assertTrue(ok_s)
            self.assertEqual(len(res_s["items"]), 1)
            self.assertEqual(res_s["items"][0]["cidr"], "203.0.0.0/16")
            self.assertTrue(res_s["items"][0]["transit"]["is_decix_delta"])

    def test_snapshot_save_apply_and_delete_rollback(self):
        cmds = []

        def _fake_cmd(nid, cmd, **kwargs):
            cmds.append((nid, cmd))
            if "===ROUTES===" in cmd:
                if nid == "node-mac1":
                    return {"ok": True, "stdout": _fleet_stdout_mac1(), "stderr": ""}
                return {"ok": True, "stdout": _fleet_stdout_alex1(overlap=False), "stderr": ""}
            return {"ok": True, "stdout": "OK\n", "stderr": ""}

        with patch("core.dsr_routing.run_node_command", side_effect=_fake_cmd):
            ok_sv, _, res_sv = dr.save_detour_snapshot(
                nodes_path_override=self.nodes_path,
                snapshot_path_override=self.snap_path,
            )
            self.assertTrue(ok_sv)
            self.assertEqual(res_sv["route_count"], 3)

            ok_ap, _, res_ap = dr.apply_detour_snapshot(
                nodes_path_override=self.nodes_path,
                snapshot_path_override=self.snap_path,
            )
            self.assertTrue(ok_ap)
            self.assertEqual(len(res_ap["results"]), 2)

            ok_del, _, _ = dr.delete_detour_routes("192.0.2.0/24", nodes_path_override=self.nodes_path)
            self.assertTrue(ok_del)
            self.assertTrue(any("ip route del 192.0.2.0/24 proto 53" in c for _, c in cmds))

            ok_rb, _, _ = dr.rollback_node_detours(node_ids=["node-mac1"], nodes_path_override=self.nodes_path)
            self.assertTrue(ok_rb)
            self.assertTrue(any("ip -4 route flush proto 53" in c and n == "node-mac1" for n, c in cmds))

    def test_security_and_edge_case_hardening(self):
        # 1. Partial fleet refuses to overwrite snapshot
        def _fake_partial(nid, cmd, **kwargs):
            if nid == "node-mac1":
                return {"ok": True, "stdout": _fleet_stdout_mac1(), "stderr": ""}
            return {"ok": False, "error": "SSH timeout", "stdout": "", "stderr": "timeout"}

        with patch("core.dsr_routing.run_node_command", side_effect=_fake_partial):
            ok_s, err_s, res_s = dr.save_detour_snapshot(
                nodes_path_override=self.nodes_path,
                snapshot_path_override=self.snap_path,
            )
            self.assertFalse(ok_s)
            self.assertEqual(res_s.get("code"), "partial_fleet")
            self.assertFalse(os.path.exists(self.snap_path))

            # 2. Unreachable peer fails closed on preflight (never falsely reports Zero-Loop OK)
            ok_p, err_p, res_p = dr.apply_detour_routes(
                "203.0.113.0/24",
                {"node-mac1": "detourpeer0"},
                nodes_path_override=self.nodes_path,
            )
            self.assertFalse(ok_p)
            self.assertIn("unreachable", err_p.lower())

        # 3. Replace-before-delete order + malformed interface name stripped by _parse_fleet_probe
        parsed = dr._parse_fleet_probe("===ROUTES===\n198.51.100.0/24 dev detourpeer0\n198.51.101.0/24 dev bad;rm\n")
        self.assertEqual(len(parsed["routes"]), 1)
        self.assertEqual(parsed["routes"][0]["dev"], "detourpeer0")

        # 4. Asymmetric peer interface names still detect loops
        nodes_asym = [
            {
                "id": "a", "label": "A", "status": "online",
                "detour_ifaces": [{"name": "detour_to_b", "peer_node_id": "b"}],
                "routes": [{"cidr": "203.0.113.0/24", "dev": "detour_to_b"}],
            },
            {
                "id": "b", "label": "B", "status": "online",
                "detour_ifaces": [{"name": "detour_to_a", "peer_node_id": "a"}],
                "routes": [{"cidr": "203.0.113.0/25", "dev": "detour_to_a"}],
            },
        ]
        loops = dr.detect_detour_loops(nodes_asym)
        self.assertEqual(len(loops), 1)
        self.assertEqual(loops[0]["dev"], "detour_to_b<->detour_to_a")

        # 5. Narrower stale route cleanup happens AFTER ip route replace
        cmds_order = []
        def _fake_narrow(nid, cmd, **kwargs):
            cmds_order.append((nid, cmd))
            if "===ROUTES===" in cmd:
                if nid == "node-mac1":
                    return {"ok": True, "stdout": _fleet_stdout_mac1().replace("192.0.2.0/24 dev detourpeer0", "203.0.113.128/25 dev detourpeer0"), "stderr": ""}
                return {"ok": True, "stdout": _fleet_stdout_alex1(overlap=False), "stderr": ""}
            return {"ok": True, "stdout": "RGET=ok\n", "stderr": ""}

        with patch("core.dsr_routing.run_node_command", side_effect=_fake_narrow):
            ok_rep, _, _ = dr.apply_detour_routes(
                "203.0.113.0/24",
                {"node-mac1": "detourfra1"},
                nodes_path_override=self.nodes_path,
            )
        self.assertTrue(ok_rep)
        apply_cmd = next(c for n, c in cmds_order if "ip route replace" in c)
        self.assertLess(apply_cmd.index("ip route replace"), apply_cmd.index("ip route del"))


class TestDsrRoutingApiAndUI(unittest.TestCase):
    def test_api_auth_and_scopes(self):
        server = HTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
        port = server.server_port
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            # Unauthenticated GET /api/dsr-routing/fleet -> 401
            with patch("core.web_server.XForwarderWebHandler.resolve_path", return_value=(True, "/api/dsr-routing/fleet", False)):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/dsr-routing/fleet", timeout=5)
                self.assertEqual(ctx.exception.code, 401)
                ctx.exception.close()

            # Authenticated GET /api/dsr-routing/fleet -> 200
            with patch("core.web_server.XForwarderWebHandler.is_authenticated", return_value=True), \
                 patch("core.web_server.XForwarderWebHandler.resolve_path", return_value=(True, "/api/dsr-routing/fleet", False)), \
                 patch("core.web_server.discover_dsr_fleet", return_value={"ok": True, "nodes": [], "prefixes": [], "exit_groups": [], "loops": [], "summary": {}}):
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/dsr-routing/fleet")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["ok"])

            # POST /api/dsr-routing/routes returns 409 on loop_detected
            with patch("core.web_server.XForwarderWebHandler.is_authenticated", return_value=True), \
                 patch("core.web_server.XForwarderWebHandler.resolve_path", return_value=(True, "/api/dsr-routing/routes", False)), \
                 patch("core.web_server._require_scope", return_value=True), \
                 patch("core.web_server.XForwarderWebHandler.check_origin", return_value=True), \
                 patch("core.web_server.apply_detour_routes", return_value=(False, "Loop detected", {"code": "loop_detected"})):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/dsr-routing/routes",
                    data=json.dumps({"cidr": "192.0.2.0/24", "assignments": {"a": "detourpeer0"}}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx2.exception.code, 409)
                ctx2.exception.close()

            # POST /api/dsr-routing/rollback checks admin scope (403 when denied)
            def _deny_admin(handler, required="read"):
                if required == "admin":
                    handler.send_json({"ok": False, "error": "Forbidden"}, 403)
                    return False
                return True

            with patch("core.web_server.XForwarderWebHandler.is_authenticated", return_value=True), \
                 patch("core.web_server.XForwarderWebHandler.resolve_path", return_value=(True, "/api/dsr-routing/rollback", False)), \
                 patch("core.web_server._require_scope", side_effect=_deny_admin), \
                 patch("core.web_server.XForwarderWebHandler.check_origin", return_value=True):
                req3 = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/dsr-routing/rollback",
                    data=json.dumps({}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx3:
                    urllib.request.urlopen(req3, timeout=5)
                self.assertEqual(ctx3.exception.code, 403)
                ctx3.exception.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_ui_assets_and_wiring(self):
        with open(os.path.join(REPO_ROOT, "web", "index.html"), encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "navigation.js"), encoding="utf-8") as f:
            nav = f.read()
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "api.js"), encoding="utf-8") as f:
            api = f.read()
        with open(os.path.join(REPO_ROOT, "web", "app.js"), encoding="utf-8") as f:
            app = f.read()
        with open(os.path.join(REPO_ROOT, "web", "css", "style.css"), encoding="utf-8") as f:
            css_idx = f.read()
        self.assertIn('id="navItemRouting"', html)
        self.assertIn('id="sectionRouting"', html)
        self.assertIn('id="dsrRouteModal"', html)
        self.assertIn('href="css/dsr_routing.css?v=1.32.0"', html)
        self.assertIn('"routing"', nav)
        self.assertIn('"routing"', api)
        self.assertIn("dsr-routing", api)
        self.assertIn("initDsrRoutingSection()", app)
        self.assertIn('@import "dsr_routing.css";', css_idx)
        self.assertTrue(os.path.isfile(os.path.join(REPO_ROOT, "web", "css", "dsr_routing.css")))
        self.assertTrue(os.path.isfile(os.path.join(REPO_ROOT, "web", "js", "modules", "dsr_routing.js")))


if __name__ == "__main__":
    unittest.main()
