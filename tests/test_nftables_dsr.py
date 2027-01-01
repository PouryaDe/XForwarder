#!/usr/bin/env python3
"""
Unit tests for NFTables DSR (Direct Server Return) forwarding methods:
- nftables_dsr (Iran Ingress: stateless raw prerouting `notrack ip daddr set`)
- nftables_dsr_relay (Spoof-Capable Relay: raw daddr restore + DNAT + SNAT + MSS 1380)
Standard Library unittest only.
"""

import os
import sys
import json
import tempfile
import unittest
from unittest.mock import patch, MagicMock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.config_manager import (
    validate_rule, migrate_and_normalize_config, is_nftables_type,
    find_dsr_backend_conflict, suggest_free_dsr_port, import_config_data,
    rules_ports_overlap, apply_bulk_rules_patch
)
from core.firewall import generate_nftables_ruleset
from core.engine import XForwarderEngine
from core.prober import validate_probe_route, check_destination
from core.traffic import TrafficCollector, get_traffic_summary


class TestNFTablesDSRMethods(unittest.TestCase):

    def test_is_nftables_type_helper(self):
        for t in (
            "nftables", "nftables_dsr", "nftables_dsr_relay",
            "nftables_dsr_synack", "nftables_dsr_direct", "NFTABLES_DSR", "NFTABLES_DSR_SYNACK"
        ):
            self.assertTrue(is_nftables_type(t))
        for t in ("haproxy", "nginx", "", None):
            self.assertFalse(is_nftables_type(t))

    def test_validate_and_migrate_dsr_iran(self):
        rule = {
            "port": 1001,
            "protocol": "tcp",
            "destinations": [
                {
                    "priority": 1,
                    "type": "nftables_dsr",
                    "target": "10.10.10.2",
                    "tunnel_iface": "tun1",
                    "spoof_ip": "185.215.229.193",
                    "comment": "FOU Upload-Only to NL"
                }
            ]
        }
        ok, err = validate_rule(rule)
        self.assertTrue(ok, f"Expected valid nftables_dsr rule, got: {err}")
        self.assertEqual(rule["destinations"][0]["type"], "nftables_dsr")
        self.assertEqual(rule["destinations"][0]["tunnel_iface"], "tun1")
        self.assertEqual(rule["destinations"][0]["spoof_ip"], "185.215.229.193")

        # Port range and excluded_ports are allowed on nftables_dsr
        range_rule = {
            "port": "2000-2010",
            "protocol": "both",
            "destinations": [{"priority": 1, "type": "nftables_dsr", "target": "10.10.10.2"}]
        }
        ok_r, err_r = validate_rule(range_rule)
        self.assertTrue(ok_r, f"Expected valid DSR range rule, got: {err_r}")

        # Stateless nftables_dsr must reject port translation (mismatched single port or range->single port)
        bad_port_trans = {
            "port": 1001,
            "protocol": "tcp",
            "destinations": [{"priority": 1, "type": "nftables_dsr", "target": "10.10.10.2", "port": 2001}]
        }
        ok_bad, err_bad = validate_rule(bad_port_trans)
        self.assertFalse(ok_bad)
        self.assertIn("match inbound port", err_bad.lower())

        bad_range_trans = {
            "port": "2000-2010",
            "protocol": "tcp",
            "destinations": [{"priority": 1, "type": "nftables_dsr", "target": "10.10.10.2", "port": 443}]
        }
        ok_br, _ = validate_rule(bad_range_trans)
        self.assertFalse(ok_br)

        # Normalization idempotence
        cfg = {"schema_version": 3, "rules": [rule]}
        norm1, _ = migrate_and_normalize_config(cfg)
        norm2, modified2 = migrate_and_normalize_config(norm1)
        self.assertFalse(modified2, "Second normalization pass must be idempotent")
        self.assertEqual(norm2["rules"][0]["destinations"][0]["type"], "nftables_dsr")

    def test_validate_dsr_relay_constraints(self):
        # Missing spoof_ip must fail
        missing_spoof = {
            "port": 1001,
            "protocol": "tcp",
            "destinations": [
                {"priority": 1, "type": "nftables_dsr_relay", "target": "5.199.136.72"}
            ]
        }
        ok, err = validate_rule(missing_spoof)
        self.assertFalse(ok)
        self.assertIn("spoof_ip", err.lower())

        # IPv4/IPv6 mismatch between target and spoof_ip must fail
        mismatch = {
            "port": 1001,
            "protocol": "tcp",
            "destinations": [
                {
                    "priority": 1,
                    "type": "nftables_dsr_relay",
                    "target": "5.199.136.72",
                    "spoof_ip": "2001:db8::1"
                }
            ]
        }
        ok, err = validate_rule(mismatch)
        self.assertFalse(ok)
        self.assertIn("version", err.lower())

        # Valid DSR relay rule
        valid_relay = {
            "port": 1001,
            "protocol": "tcp",
            "destinations": [
                {
                    "priority": 1,
                    "type": "nftables_dsr_relay",
                    "target": "5.199.136.72",
                    "port": 1001,
                    "spoof_ip": "185.215.229.193",
                    "ingress_iface": "tun1",
                    "snat_ip": "81.180.93.42"
                }
            ]
        }
        ok, err = validate_rule(valid_relay)
        self.assertTrue(ok, f"Expected valid nftables_dsr_relay rule, got: {err}")
        self.assertEqual(valid_relay["destinations"][0]["ingress_iface"], "tun1")
        self.assertEqual(valid_relay["destinations"][0]["snat_ip"], "81.180.93.42")

    def test_engine_generates_dsr_iran_ruleset(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            cfg = {
                "schema_version": 3,
                "wan_interface": "eth0",
                "rules": [
                    {
                        "id": "rule-1001",
                        "port": 1001,
                        "protocol": "tcp",
                        "active_priority": 1,
                        "destinations": [
                            {
                                "priority": 1,
                                "type": "nftables_dsr",
                                "target": "10.10.10.2",
                                "port": 1001,
                                "spoof_ip": "185.215.229.193",
                                "tunnel_iface": "tun1"
                            }
                        ]
                    }
                ]
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)

            captured = {}
            def fake_apply_nft(dnat_rules, **kwargs):
                captured["dnat"] = dnat_rules
                captured["kwargs"] = kwargs
                captured["ruleset"] = generate_nftables_ruleset(
                    dnat_rules,
                    rule_ports=kwargs.get("rule_ports"),
                    enable_ipv6=True,
                    rule_ranges=kwargs.get("rule_ranges"),
                    custom_oifs=kwargs.get("custom_oifs"),
                    raw_rules=kwargs.get("raw_rules"),
                    snat_rules=kwargs.get("snat_rules"),
                    dsr_mss_rules=kwargs.get("dsr_mss_rules"),
                    has_untracked=kwargs.get("has_untracked", False),
                )
                return True, None, captured["ruleset"]

            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            with patch("core.engine.apply_nftables", side_effect=fake_apply_nft), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)), \
                 patch("core.engine.apply_nginx", return_value=(True, None)):
                ok, errs = eng.sync_firewall_and_proxies()

            self.assertTrue(ok, f"Sync failed: {errs}")
            self.assertEqual(captured["dnat"], [])
            rs = captured["ruleset"]
            self.assertIn("chain raw_prerouting", rs)
            self.assertIn("type filter hook prerouting priority raw; policy accept;", rs)
            self.assertIn('iifname "eth0" ip daddr 185.215.229.193 tcp dport 1001 notrack ip daddr set 10.10.10.2', rs)
            self.assertIn("ct state { established, related, untracked } accept", rs)
            self.assertIn("counter cnt_in_1001", rs)
            self.assertTrue(eng.runtime_state["active_services"]["nftables"])

    def test_engine_generates_dsr_relay_ruleset(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            cfg = {
                "schema_version": 3,
                "wan_interface": "eth0",
                "rules": [
                    {
                        "id": "rule-1001",
                        "port": 1001,
                        "protocol": "tcp",
                        "active_priority": 1,
                        "destinations": [
                            {
                                "priority": 1,
                                "type": "nftables_dsr_relay",
                                "target": "5.199.136.72",
                                "port": 1001,
                                "spoof_ip": "185.215.229.193",
                                "ingress_iface": "tun1",
                                "snat_ip": "81.180.93.42"
                            }
                        ]
                    }
                ]
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)

            captured = {}
            def fake_apply_nft(dnat_rules, **kwargs):
                captured["ruleset"] = generate_nftables_ruleset(
                    dnat_rules,
                    rule_ports=kwargs.get("rule_ports"),
                    enable_ipv6=False,
                    rule_ranges=kwargs.get("rule_ranges"),
                    custom_oifs=kwargs.get("custom_oifs"),
                    raw_rules=kwargs.get("raw_rules"),
                    snat_rules=kwargs.get("snat_rules"),
                    dsr_mss_rules=kwargs.get("dsr_mss_rules"),
                    has_untracked=kwargs.get("has_untracked", False),
                )
                return True, None, captured["ruleset"]

            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            with patch("core.engine.apply_nftables", side_effect=fake_apply_nft), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)), \
                 patch("core.engine.apply_nginx", return_value=(True, None)):
                ok, errs = eng.sync_firewall_and_proxies()

            self.assertTrue(ok, f"Sync failed: {errs}")
            rs = captured["ruleset"]
            self.assertIn("chain raw_prerouting", rs)
            self.assertIn('iifname "tun1" tcp dport 1001 ip daddr set 185.215.229.193', rs)
            self.assertNotIn("notrack", rs)
            self.assertIn('iifname "tun1" ip daddr 185.215.229.193 tcp dport 1001 dnat to 5.199.136.72:1001', rs)
            self.assertIn('oifname "eth0" ip daddr 5.199.136.72 snat to 81.180.93.42', rs)
            self.assertIn("chain syn_mss", rs)
            self.assertIn("tcp flags & (syn|rst) == syn jump syn_mss", rs)
            self.assertIn("tcp option maxseg size set rt mtu", rs)
            self.assertIn("ip daddr 5.199.136.72 tcp option maxseg size > 1340 tcp option maxseg size set 1340", rs)
            self.assertIn("ip daddr 5.199.136.72 return", rs)
            self.assertLess(
                rs.index("ip daddr 5.199.136.72 return"),
                rs.index("tcp option maxseg size set rt mtu"),
            )
            self.assertIn("ip saddr 5.199.136.72 tcp option maxseg size > 1340 tcp option maxseg size set 1340", rs)
            self.assertIn("ip saddr 5.199.136.72 return", rs)
            self.assertLess(
                rs.index("ip saddr 5.199.136.72 return"),
                rs.index("tcp option maxseg size set rt mtu"),
            )

    def test_coexistence_standard_nftables_with_dsr_and_dsr_relay(self):
        """Standard nftables DNAT, nftables_dsr, and nftables_dsr_relay coexist in table xfwd_orchestrator without collision."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            cfg = {
                "schema_version": 3,
                "wan_interface": "eth0",
                "rules": [
                    {
                        "id": "rule-443",
                        "port": 443,
                        "protocol": "both",
                        "active_priority": 1,
                        "destinations": [
                            {"priority": 1, "type": "nftables", "target": "10.88.1.2", "port": 443, "tunnel_iface": "gre1"}
                        ]
                    },
                    {
                        "id": "rule-1001",
                        "port": 1001,
                        "protocol": "tcp",
                        "active_priority": 1,
                        "destinations": [
                            {"priority": 1, "type": "nftables_dsr", "target": "10.10.10.2", "port": 1001, "tunnel_iface": "fou0"}
                        ]
                    },
                    {
                        "id": "rule-1002",
                        "port": 1002,
                        "protocol": "tcp",
                        "active_priority": 1,
                        "destinations": [
                            {
                                "priority": 1,
                                "type": "nftables_dsr_relay",
                                "target": "5.199.136.72",
                                "port": 1002,
                                "spoof_ip": "185.215.229.193",
                                "ingress_iface": "tun1",
                                "snat_ip": "81.180.93.42"
                            }
                        ]
                    },
                    {
                        "id": "rule-excl",
                        "port": 1,
                        "port_range": "1-65535",
                        "excluded_ports": [22, 443, 1001, 1002],
                        "protocol": "tcp",
                        "active_priority": 1,
                        "destinations": [
                            {"priority": 1, "type": "nftables_dsr", "target": "10.10.10.2"}
                        ]
                    }
                ]
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)

            captured = {}
            def fake_apply_nft(dnat_rules, **kwargs):
                captured["kwargs"] = kwargs
                captured["ruleset"] = generate_nftables_ruleset(
                    dnat_rules,
                    rule_ports=kwargs.get("rule_ports"),
                    enable_ipv6=False,
                    rule_ranges=kwargs.get("rule_ranges"),
                    custom_oifs=kwargs.get("custom_oifs"),
                    raw_rules=kwargs.get("raw_rules"),
                    snat_rules=kwargs.get("snat_rules"),
                    dsr_mss_rules=kwargs.get("dsr_mss_rules"),
                    has_untracked=kwargs.get("has_untracked", False),
                )
                return True, None, captured["ruleset"]

            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            with patch("core.engine.apply_nftables", side_effect=fake_apply_nft), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)), \
                 patch("core.engine.apply_nginx", return_value=(True, None)):
                ok, errs = eng.sync_firewall_and_proxies()

            self.assertTrue(ok, f"Sync failed: {errs}")
            rs = captured["ruleset"]
            # Standard nftables rule keeps normal DNAT + gre1 masquerade + rt mtu (omitting iifname for tunnel multi-hop)
            self.assertIn('tcp dport 443 dnat to 10.88.1.2:443', rs)
            self.assertNotIn('iifname "eth0" tcp dport 443 dnat to 10.88.1.2:443', rs)
            self.assertIn('oifname "gre1" masquerade', rs)
            self.assertNotIn('oifname "fou0" masquerade', rs)
            self.assertIn("chain syn_mss", rs)
            self.assertIn("tcp flags & (syn|rst) == syn jump syn_mss", rs)
            self.assertIn("tcp option maxseg size set rt mtu", rs)
            # Stateless DSR rule uses raw notrack + untracked counter for excluded_ports
            self.assertIn('iifname "eth0" tcp dport 1001 notrack ip daddr set 10.10.10.2', rs)
            self.assertIn("ct state untracked counter name cnt_in_1_excl", rs)
            # DSR Relay keeps its own raw/dnat/snat/scoped MSS without overriding standard rt mtu
            self.assertIn('iifname "tun1" tcp dport 1002 ip daddr set 185.215.229.193', rs)
            self.assertIn('iifname "tun1" ip daddr 185.215.229.193 tcp dport 1002 dnat to 5.199.136.72:1002', rs)
            self.assertIn('oifname "eth0" ip daddr 5.199.136.72 snat to 81.180.93.42', rs)
            self.assertIn("ip daddr 5.199.136.72 tcp option maxseg size > 1340 tcp option maxseg size set 1340", rs)
            self.assertIn("ip daddr 5.199.136.72 return", rs)
            self.assertLess(
                rs.index("ip daddr 5.199.136.72 return"),
                rs.index("tcp option maxseg size set rt mtu"),
            )
            self.assertIn("ip saddr 5.199.136.72 tcp option maxseg size > 1340 tcp option maxseg size set 1340", rs)
            self.assertIn("ip saddr 5.199.136.72 return", rs)
            self.assertLess(
                rs.index("ip saddr 5.199.136.72 return"),
                rs.index("tcp option maxseg size set rt mtu"),
            )

    def test_ipv6_and_malformed_config_defense_in_depth(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            cfg = {
                "schema_version": 3,
                "wan_interface": "eth0",
                "rules": [
                    {
                        "id": "rule-2001",
                        "port": 2001,
                        "protocol": "tcp",
                        "active_priority": 1,
                        "destinations": [
                            {"priority": 1, "type": "nftables_dsr", "target": "2001:db8::2", "port": 2001}
                        ]
                    },
                    {
                        "id": "rule-2002",
                        "port": 2002,
                        "protocol": "tcp",
                        "active_priority": 1,
                        "destinations": [
                            {
                                "priority": 1,
                                "type": "nftables_dsr_relay",
                                "target": "5.199.136.72",
                                "port": 2002,
                                "spoof_ip": "1.2.3.4; drop table ip filter",
                                "ingress_iface": "tun1"
                            }
                        ]
                    }
                ]
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)

            captured = {}
            def fake_apply_nft(dnat_rules, **kwargs):
                captured["ruleset"] = generate_nftables_ruleset(
                    dnat_rules,
                    rule_ports=kwargs.get("rule_ports"),
                    enable_ipv6=True,
                    rule_ranges=kwargs.get("rule_ranges"),
                    custom_oifs=kwargs.get("custom_oifs"),
                    raw_rules=kwargs.get("raw_rules"),
                    snat_rules=kwargs.get("snat_rules"),
                    dsr_mss_rules=kwargs.get("dsr_mss_rules"),
                    has_untracked=kwargs.get("has_untracked", False),
                )
                return True, None, captured["ruleset"]

            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            with patch("core.engine.apply_nftables", side_effect=fake_apply_nft), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)), \
                 patch("core.engine.apply_nginx", return_value=(True, None)):
                ok, _ = eng.sync_firewall_and_proxies()

            self.assertTrue(ok)
            rs = captured["ruleset"]
            # Valid IPv6 DSR emitted cleanly without brackets around ip6 daddr set
            self.assertIn('iifname "eth0" tcp dport 2001 notrack ip6 daddr set 2001:db8::2', rs)
            # Malformed spoof_ip injected into config.json must be dropped cleanly
            self.assertNotIn("drop table", rs)

    def test_hot_toggle_between_dsr_and_dnat_queues_conntrack_flush(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            rule = {
                "id": "rule-1001",
                "port": 1001,
                "protocol": "both",
                "active_priority": 1,
                "destinations": [
                    {"priority": 1, "type": "nftables_dsr", "target": "10.10.10.2"},
                    {"priority": 2, "type": "nftables", "target": "10.10.10.2"}
                ]
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"schema_version": 3, "rules": [rule]}, f)

            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            eng._hot_toggle_rule_priority(rule, old_prio=1, new_prio=2, is_critical=False)
            self.assertIn((1001, None), eng._pending_conntrack_flushes)

    def test_dsr_iran_skips_blackhole_false_positive(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            cfg = {
                "schema_version": 3,
                "wan_interface": "eth0",
                "rules": [
                    {
                        "id": "rule-1001",
                        "port": 1001,
                        "protocol": "tcp",
                        "active_priority": 1,
                        "destinations": [
                            {"priority": 1, "type": "nftables_dsr", "target": "10.10.10.2", "port": 1001, "tunnel_iface": "tun1"},
                            {"priority": 2, "type": "nftables", "target": "10.10.10.2", "port": 1001, "tunnel_iface": "tun1"}
                        ]
                    }
                ]
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)

            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            mock_tc = MagicMock()
            mock_tc.check_traffic_blackhole.return_value = (True, "Traffic blackhole on port 1001")
            eng._traffic_collector = mock_tc

            probe_cache = {
                "10.10.10.2": {"healthy": True, "packets_sent": 10, "packets_received": 10, "packet_loss": 0.0, "latency_ms": 20.0, "jitter_ms": 1.0}
            }
            with patch.object(eng, "_validate_probe_route", return_value=(True, "tun1", "")):
                changed = eng.evaluate_rule(eng.config["rules"][0], probe_cache=probe_cache)

            self.assertFalse(changed, "Upload-only DSR must not trigger blackhole failover when TX is 0")
            mock_tc.check_traffic_blackhole.assert_not_called()

    def test_prober_route_isolation_for_dsr_types(self):
        # Private DSR target routing via WAN must fail with WAN leak
        valid, iface, reason = validate_probe_route(
            {"type": "nftables_dsr", "target": "10.10.10.2"},
            wan_iface="eth0",
            is_interface_up_fn=lambda i: True,
            get_route_interface_fn=lambda t: "eth0"
        )
        self.assertFalse(valid)
        self.assertIn("WAN leak", reason)

        # DSR relay targets public exit IP via WAN; must not require tunnel_iface
        valid_relay, iface_relay, _ = validate_probe_route(
            {"type": "nftables_dsr_relay", "target": "5.199.136.72", "ingress_iface": "tun1"},
            wan_iface="eth0",
            is_interface_up_fn=lambda i: True,
            get_route_interface_fn=lambda t: "eth0"
        )
        self.assertTrue(valid_relay)
        self.assertIsNone(iface_relay)

        # check_destination uses ICMP for both DSR modes
        with patch("core.prober.probe_destination_icmp", return_value={"healthy": True, "latency_ms": 15.0, "packet_loss": 0.0}) as mock_icmp:
            res = check_destination(
                {"type": "nftables_dsr", "target": "10.10.10.2", "port": 1001, "tunnel_iface": "tun1"},
                validate_route_fn=lambda d: (True, "tun1", "")
            )
            self.assertTrue(res["healthy"])
            mock_icmp.assert_called_once()

    def test_traffic_collector_records_dsr_methods(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "metrics.db")
            tc = TrafficCollector(db_path=db_path)

            nft_samples = [
                {1001: {"rx_bytes": 1000, "tx_bytes": 0}, 1002: {"rx_bytes": 2000, "tx_bytes": 5000}},
                {1001: {"rx_bytes": 6000, "tx_bytes": 0}, 1002: {"rx_bytes": 7000, "tx_bytes": 15000}},
            ]
            idx = {"i": 0}
            def fake_nft():
                val = nft_samples[idx["i"]]
                idx["i"] = min(idx["i"] + 1, len(nft_samples) - 1)
                return val

            method_map = {1001: "nftables_dsr", 1002: "nftables_dsr_relay"}
            with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
                 patch("core.traffic.read_nftables_port_stats", side_effect=fake_nft), \
                 patch("core.traffic.read_proc_net_dev", return_value={}):
                tc.collect_cycle(ports=[1001, 1002], port_method_map=method_map)
                tc.collect_cycle(ports=[1001, 1002], port_method_map=method_map)

            summary = get_traffic_summary(period="24h", db_path=db_path)
            keys = {item["key"]: item for item in summary.get("type_breakdown", [])}
            self.assertIn("method:nftables_dsr", keys)
            self.assertIn("method:nftables_dsr_relay", keys)
            self.assertEqual(keys["method:nftables_dsr"]["total_bytes"], 5000)
            self.assertEqual(keys["method:nftables_dsr_relay"]["total_bytes"], 15000)

    def test_dsr_sysctl_persistence_pmtu_icmp_and_symmetric_mss(self):
        """Verifies persistent 99-xforwarder-dsr.conf drop-in, ICMP PMTU allowance on untracked DSR,
        and symmetric 1380 MSS clamping for nftables_dsr targets."""
        from core.firewall import ensure_dsr_sysctl, cleanup_dsr_sysctl, generate_nftables_ruleset

        # 1. ICMP PMTU rules appear only when has_untracked=True (and IPv6 chains only when IPv6 rules exist)
        rs_untracked = generate_nftables_ruleset(
            [
                '        tcp dport 443 dnat to 10.10.10.2:443',
                '        tcp dport 8443 dnat to [2001:db8::2]:8443',
            ],
            rule_ports={443, 8443},
            enable_ipv6=True,
            has_untracked=True
        )
        self.assertIn("icmp type destination-unreachable accept", rs_untracked)
        self.assertIn("icmpv6 type packet-too-big accept", rs_untracked)

        rs_normal = generate_nftables_ruleset(
            [
                '        tcp dport 443 dnat to 10.10.10.2:443',
                '        tcp dport 8443 dnat to [2001:db8::2]:8443',
            ],
            rule_ports={443, 8443},
            enable_ipv6=True,
            has_untracked=False
        )
        self.assertNotIn("icmp type destination-unreachable accept", rs_normal)
        self.assertNotIn("icmpv6 type packet-too-big accept", rs_normal)

        # 2. Persistent sysctl drop-in write & cleanup (cross-platform mocked linux)
        with tempfile.TemporaryDirectory() as tmp:
            conf_file = os.path.join(tmp, "99-xforwarder-dsr.conf")
            proc_conf_dir = os.path.join(tmp, "proc_conf")
            os.makedirs(os.path.join(proc_conf_dir, "tun99"), exist_ok=True)
            os.makedirs(os.path.join(proc_conf_dir, "esp6"), exist_ok=True)
            os.makedirs(os.path.join(proc_conf_dir, "erspan0"), exist_ok=True)
            os.makedirs(os.path.join(proc_conf_dir, "all"), exist_ok=True)
            os.makedirs(os.path.join(proc_conf_dir, "lo"), exist_ok=True)
            with patch("core.firewall.sys.platform", "linux"), \
                 patch("core.firewall.shutil.which", return_value=None):
                ensure_dsr_sysctl({"eth0", "gre15"}, sysctl_conf_path=conf_file, proc_net_conf_dir=proc_conf_dir)
                self.assertTrue(os.path.isfile(conf_file))
                with open(conf_file, "r", encoding="utf-8") as f:
                    body = f.read()
                self.assertIn("net.ipv4.ip_forward=1", body)
                self.assertIn("net.ipv4.conf.all.rp_filter=0", body)
                self.assertIn("net.ipv4.conf.default.rp_filter=0", body)
                self.assertIn("net.ipv4.tcp_mtu_probing=0", body)
                self.assertIn("net.ipv4.tcp_notsent_lowat=131072", body)
                self.assertIn("net.ipv4.route.min_pmtu=1280", body)
                self.assertIn("net.ipv4.conf.eth0.rp_filter=0", body)
                self.assertIn("net.ipv4.conf.gre15.rp_filter=0", body)
                self.assertIn("net.ipv4.conf.tun99.rp_filter=0", body)
                self.assertIn("net.ipv4.conf.esp6.rp_filter=0", body)
                self.assertIn("net.ipv4.conf.esp6.disable_policy=1", body)
                self.assertNotIn("net.ipv4.conf.eth0.disable_policy=1", body)
                self.assertNotIn("net.ipv4.conf.gre15.disable_policy=1", body)
                self.assertNotIn("net.ipv4.conf.erspan0.disable_policy=1", body)
                self.assertNotIn("net.ipv4.conf.lo.rp_filter=0", body)

                cleanup_dsr_sysctl(sysctl_conf_path=conf_file)
                self.assertFalse(os.path.isfile(conf_file))

    def test_xfrm_iface_detection_and_disable_policy_edge_cases(self):
        """Tests XFRM interface discovery, trailing-slash sysctl paths, IPv6 disable_policy, and error resilience."""
        from core.firewall import _detect_xfrm_ifaces, ensure_dsr_sysctl

        with tempfile.TemporaryDirectory() as tmp:
            net_root = os.path.join(tmp, "net")
            v4_conf = os.path.join(net_root, "ipv4", "conf")
            v6_esp_conf = os.path.join(net_root, "ipv6", "conf", "esp6")
            os.makedirs(os.path.join(v4_conf, "esp6"), exist_ok=True)
            os.makedirs(os.path.join(v4_conf, "xfrm0"), exist_ok=True)
            os.makedirs(v6_esp_conf, exist_ok=True)
            with open(os.path.join(v6_esp_conf, "disable_policy"), "w", encoding="utf-8") as f:
                f.write("0\n")

            conf_file = os.path.join(tmp, "99-xforwarder-dsr.conf")
            # Trailing slash on proc_net_conf_dir must still resolve ipv6/conf/esp6/disable_policy
            with patch("core.firewall.sys.platform", "linux"), \
                 patch("core.firewall.shutil.which", return_value=None):
                ensure_dsr_sysctl(
                    {"eth0", "esp6", "xfrm0"},
                    sysctl_conf_path=conf_file,
                    proc_net_conf_dir=v4_conf + os.sep
                )
            with open(conf_file, "r", encoding="utf-8") as f:
                body = f.read()
            self.assertIn("net.ipv4.conf.esp6.disable_policy=1", body)
            self.assertIn("net.ipv6.conf.esp6.disable_policy=1", body)
            self.assertIn("net.ipv4.conf.xfrm0.disable_policy=1", body)
            self.assertNotIn("net.ipv6.conf.xfrm0.disable_policy=1", body)
            self.assertNotIn("net.ipv4.conf.eth0.disable_policy=1", body)

            # Custom-named XFRM interface discovered via `ip -o link show type xfrm` with invalid-name guard
            ip_output = (
                "23: tun_ipsec@eth0: <NOARP,UP> mtu 1400 link/none xfrm if_id 0x42\n"
                "24: way_too_long_interface_name_invalid@eth0: <NOARP> mtu 1400\n"
            )
            fake_proc = MagicMock(returncode=0, stdout=ip_output)
            with patch("core.firewall.sys.platform", "linux"), \
                 patch("core.firewall._find_system_bin", return_value="/sbin/ip"), \
                 patch("core.firewall.subprocess.run", return_value=fake_proc):
                detected = _detect_xfrm_ifaces({"eth0", "esp6"}, proc_net_conf_dir="/proc/sys/net/ipv4/conf")
            self.assertIn("esp6", detected)
            self.assertIn("tun_ipsec", detected)
            self.assertNotIn("way_too_long_interface_name_invalid", detected)
            self.assertNotIn("eth0", detected)

            # Subprocess failure / timeout falls back cleanly to prefix detection
            with patch("core.firewall.sys.platform", "linux"), \
                 patch("core.firewall._find_system_bin", return_value="/sbin/ip"), \
                 patch("core.firewall.subprocess.run", side_effect=OSError("boom")):
                detected_fallback = _detect_xfrm_ifaces({"xfrm9", "eth0"}, proc_net_conf_dir="/proc/sys/net/ipv4/conf")
            self.assertEqual(detected_fallback, {"xfrm9"})

            # Windows platform guard: no sysctl drop-in written
            win_conf = os.path.join(tmp, "win.conf")
            with patch("core.firewall.sys.platform", "win32"):
                ensure_dsr_sysctl({"esp6"}, sysctl_conf_path=win_conf, proc_net_conf_dir=v4_conf)
            self.assertFalse(os.path.isfile(win_conf))

    def test_detect_dsr_mss_uses_iface_hint_and_ip_family(self):
        with tempfile.TemporaryDirectory() as tmp:
            net_dir = os.path.join(tmp, "net")
            os.makedirs(os.path.join(net_dir, "tun1"), exist_ok=True)
            with open(os.path.join(net_dir, "tun1", "mtu"), "w", encoding="utf-8") as f:
                f.write("1320\n")

            eng = XForwarderEngine(config_path=os.path.join(tmp, "c.json"), state_file_path=os.path.join(tmp, "s.json"))
            orig_isdir = os.path.isdir
            orig_open = open
            with patch("core.engine.os.path.isdir", side_effect=lambda p: True if p == "/sys/class/net" else orig_isdir(p)), \
                 patch("builtins.open", side_effect=lambda p, *a, **kw: orig_open(os.path.join(net_dir, "tun1", "mtu"), *a, **kw) if str(p).replace("\\", "/") == "/sys/class/net/tun1/mtu" else orig_open(p, *a, **kw)):
                self.assertEqual(eng._detect_dsr_mss("eth0", "tun1", "ip"), 1280)
                self.assertEqual(eng._detect_dsr_mss("eth0", "tun1", "ip6"), 1260)

    def test_validate_and_migrate_dsr_synack_and_direct(self):
        # Valid nftables_dsr_synack with port translation (443 -> 24443)
        synack_rule = {
            "port": 443,
            "protocol": "tcp",
            "destinations": [
                {
                    "priority": 1,
                    "type": "nftables_dsr_synack",
                    "target": "10.250.50.1",
                    "port": 24443,
                    "tunnel_iface": "esp-link",
                    "spoof_ip": "198.51.100.25",
                    "comment": "ESP SYN-ACK Return"
                }
            ]
        }
        ok, err = validate_rule(synack_rule)
        self.assertTrue(ok, f"Expected valid nftables_dsr_synack rule, got: {err}")
        self.assertEqual(synack_rule["destinations"][0]["port"], 24443)
        self.assertEqual(synack_rule["destinations"][0]["tunnel_iface"], "esp-link")

        # Valid nftables_dsr_direct (Outside server)
        direct_rule = {
            "port": 443,
            "protocol": "tcp",
            "destinations": [
                {
                    "priority": 1,
                    "type": "nftables_dsr_direct",
                    "target": "10.250.50.1",
                    "port": 24443,
                    "spoof_ip": "198.51.100.25",
                    "ingress_iface": "esp-link"
                }
            ]
        }
        ok_d, err_d = validate_rule(direct_rule)
        self.assertTrue(ok_d, f"Expected valid nftables_dsr_direct rule, got: {err_d}")

        # Normalization idempotence
        cfg = {"schema_version": 3, "rules": [synack_rule, direct_rule]}
        norm1, _ = migrate_and_normalize_config(cfg)
        norm2, mod2 = migrate_and_normalize_config(norm1)
        self.assertFalse(mod2, "Second normalization pass for SYN-ACK/Direct must be idempotent")

        # Hybrid TCP+UDP ('both') is valid for nftables_dsr_synack and nftables_dsr_direct
        for hybrid_rule in (
            {
                "port": 1000,
                "protocol": "both",
                "destinations": [{"priority": 1, "type": "nftables_dsr_synack", "target": "10.250.51.2", "port": 1000, "tunnel_iface": "esp1", "spoof_ip": "198.51.100.25"}]
            },
            {
                "port": 1000,
                "protocol": "both",
                "destinations": [{"priority": 1, "type": "nftables_dsr_direct", "target": "10.250.51.2", "port": 1000, "spoof_ip": "198.51.100.25", "ingress_iface": "esp1"}]
            },
        ):
            ok_h, err_h = validate_rule(hybrid_rule)
            self.assertTrue(ok_h, f"Expected valid hybrid TCP+UDP rule, got: {err_h}")

        # Reject UDP-only, IPv6, ranges, excluded_ports, missing spoof_ip / ingress_iface
        for bad_rule in (
            {
                "port": 443,
                "protocol": "udp",
                "destinations": [{"priority": 1, "type": "nftables_dsr_synack", "target": "10.250.50.1", "port": 24443}]
            },
            {
                "port": 443,
                "protocol": "udp",
                "destinations": [{"priority": 1, "type": "nftables_dsr_direct", "target": "10.250.50.1", "port": 24443, "spoof_ip": "198.51.100.25", "ingress_iface": "esp-link"}]
            },
            {
                "port": "2000-2010",
                "protocol": "tcp",
                "destinations": [{"priority": 1, "type": "nftables_dsr_synack", "target": "10.250.50.1"}]
            },
            {
                "port": 443,
                "protocol": "tcp",
                "destinations": [{"priority": 1, "type": "nftables_dsr_synack", "target": "2001:db8::1"}]
            },
            {
                "port": 443,
                "protocol": "tcp",
                "destinations": [{"priority": 1, "type": "nftables_dsr_direct", "target": "10.250.50.1", "port": 24443, "ingress_iface": "esp-link"}]
            },
            {
                "port": 443,
                "protocol": "tcp",
                "destinations": [{"priority": 1, "type": "nftables_dsr_direct", "target": "10.250.50.1", "port": 24443, "spoof_ip": "198.51.100.25"}]
            },
        ):
            ok_b, _ = validate_rule(bad_rule)
            self.assertFalse(ok_b, f"Expected validation failure for {bad_rule}")

    def test_engine_generates_dsr_synack_iran_ruleset(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            cfg = {
                "schema_version": 3,
                "wan_interface": "eth0",
                "rules": [
                    {
                        "id": "rule-443",
                        "port": 443,
                        "protocol": "tcp",
                        "active_priority": 1,
                        "destinations": [
                            {
                                "priority": 1,
                                "type": "nftables_dsr_synack",
                                "target": "10.250.50.1",
                                "port": 24443,
                                "tunnel_iface": "esp-link",
                                "spoof_ip": "198.51.100.25"
                            }
                        ]
                    }
                ]
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)

            captured = {}
            def fake_apply_nft(dnat_rules, **kwargs):
                captured["kwargs"] = kwargs
                captured["ruleset"] = generate_nftables_ruleset(
                    dnat_rules,
                    rule_ports=kwargs.get("rule_ports"),
                    enable_ipv6=False,
                    rule_ranges=kwargs.get("rule_ranges"),
                    custom_oifs=kwargs.get("custom_oifs"),
                    raw_rules=kwargs.get("raw_rules"),
                    snat_rules=kwargs.get("snat_rules"),
                    dsr_mss_rules=kwargs.get("dsr_mss_rules"),
                    has_untracked=kwargs.get("has_untracked", False),
                    input_rules=kwargs.get("input_rules"),
                    raw_output_rules=kwargs.get("raw_output_rules"),
                    route_output_rules=kwargs.get("route_output_rules"),
                    raw_postrouting_rules=kwargs.get("raw_postrouting_rules"),
                    extra_forward_rules=kwargs.get("extra_forward_rules"),
                )
                return True, None, captured["ruleset"]

            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            with patch("core.engine.apply_nftables", side_effect=fake_apply_nft), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)), \
                 patch("core.engine.apply_nginx", return_value=(True, None)), \
                 patch("core.engine.ensure_dsr_ct_sync", return_value=(True, None)) as mock_sync:
                ok, errs = eng.sync_firewall_and_proxies()

            self.assertTrue(ok, f"Sync failed: {errs}")
            rs = captured["ruleset"]
            self.assertIn("chain raw_prerouting", rs)
            self.assertIn('iifname "eth0" ip daddr 198.51.100.25 tcp dport 443 notrack ip daddr set 10.250.50.1 tcp dport set 24443', rs)
            self.assertIn('iifname "esp-link" ip saddr 10.250.50.1 tcp sport 24443 notrack', rs)
            self.assertIn("chain dsr_postrouting", rs)
            self.assertIn("type filter hook postrouting priority 300; policy accept;", rs)
            self.assertIn('iifname "esp-link" oifname "eth0" ip saddr 10.250.50.1 tcp sport 24443 tcp flags & (syn | ack) == (syn | ack) ip saddr set 198.51.100.25 tcp sport set 443', rs)
            self.assertIn('iifname "eth0" ip daddr 10.250.50.1 tcp dport 24443 counter name cnt_in_443', rs)
            self.assertIn('iifname "esp-link" ip saddr 10.250.50.1 tcp sport 24443 tcp flags & (syn | ack) == (syn | ack) counter name cnt_out_443', rs)
            self.assertIn("chain syn_mss", rs)
            self.assertNotIn("chain dsr_input", rs)
            # Default: dsr_ct_sync_enabled is False, so raw_output/notrack is NOT emitted and bindings=[]
            self.assertNotIn("chain raw_output", rs)
            self.assertNotIn("meta mark 0x4273 notrack", rs)
            mock_sync.assert_called_once()
            self.assertEqual(mock_sync.call_args.kwargs.get("bindings"), [])
            self.assertNotIn("chain dsr_route_output", rs)

            # Opt-in: toggling dsr_ct_sync_enabled / idle_seconds must invalidate engine fingerprint
            fp_off = eng._get_rules_fingerprint()
            eng.config["dsr_ct_sync_enabled"] = True
            eng.config["dsr_ct_sync_idle_seconds"] = 420
            fp_on = eng._get_rules_fingerprint()
            self.assertNotEqual(fp_off, fp_on)
            eng.config["dsr_ct_sync_idle_seconds"] = 600
            self.assertNotEqual(fp_on, eng._get_rules_fingerprint())
            eng.config["dsr_ct_sync_idle_seconds"] = 420

            captured.clear()
            with patch("core.engine.apply_nftables", side_effect=fake_apply_nft), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)), \
                 patch("core.engine.apply_nginx", return_value=(True, None)), \
                 patch("core.engine.ensure_dsr_ct_sync", return_value=(True, None)) as mock_sync_on:
                ok_on, errs_on = eng.sync_firewall_and_proxies()

            self.assertTrue(ok_on, f"Sync failed: {errs_on}")
            rs_on = captured["ruleset"]
            self.assertIn("chain raw_output", rs_on)
            self.assertIn("meta mark 0x4273 notrack", rs_on)
            mock_sync_on.assert_called_once()
            self.assertEqual(mock_sync_on.call_args.kwargs.get("bindings"), [("198.51.100.25", 443)])
            self.assertEqual(mock_sync_on.call_args.kwargs.get("idle_sec"), 420)

    def test_engine_generates_dsr_direct_outside_ruleset(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            cfg = {
                "schema_version": 3,
                "wan_interface": "eth0",
                "rules": [
                    {
                        "id": "rule-443",
                        "port": 443,
                        "protocol": "tcp",
                        "active_priority": 1,
                        "destinations": [
                            {
                                "priority": 1,
                                "type": "nftables_dsr_direct",
                                "target": "10.250.50.1",
                                "port": 24443,
                                "spoof_ip": "198.51.100.25",
                                "ingress_iface": "esp-link"
                            }
                        ]
                    }
                ]
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)

            captured = {}
            def fake_apply_nft(dnat_rules, **kwargs):
                captured["kwargs"] = kwargs
                captured["ruleset"] = generate_nftables_ruleset(
                    dnat_rules,
                    rule_ports=kwargs.get("rule_ports"),
                    enable_ipv6=False,
                    rule_ranges=kwargs.get("rule_ranges"),
                    custom_oifs=kwargs.get("custom_oifs"),
                    raw_rules=kwargs.get("raw_rules"),
                    snat_rules=kwargs.get("snat_rules"),
                    dsr_mss_rules=kwargs.get("dsr_mss_rules"),
                    has_untracked=kwargs.get("has_untracked", False),
                    input_rules=kwargs.get("input_rules"),
                    raw_output_rules=kwargs.get("raw_output_rules"),
                    route_output_rules=kwargs.get("route_output_rules"),
                    raw_postrouting_rules=kwargs.get("raw_postrouting_rules"),
                    extra_forward_rules=kwargs.get("extra_forward_rules"),
                )
                return True, None, captured["ruleset"]

            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            with patch("core.engine.apply_nftables", side_effect=fake_apply_nft), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)), \
                 patch("core.engine.apply_nginx", return_value=(True, None)):
                ok, errs = eng.sync_firewall_and_proxies()

            self.assertTrue(ok, f"Sync failed: {errs}")
            rs = captured["ruleset"]
            self.assertIn('iifname "esp-link" ip daddr 10.250.50.1 tcp dport 24443 notrack', rs)
            self.assertIn("chain dsr_input", rs)
            self.assertIn("type filter hook input priority -20; policy accept;", rs)
            self.assertIn('ip daddr 10.250.50.1 tcp dport 24443 iifname != "esp-link" drop', rs)
            self.assertIn('iifname "esp-link" ip daddr 10.250.50.1 tcp flags & (syn | rst) == syn tcp option maxseg size > 1340 tcp option maxseg size set 1340', rs)
            self.assertIn('iifname "esp-link" ip daddr 10.250.50.1 tcp dport 24443 counter name cnt_in_443', rs)
            self.assertIn("chain raw_output", rs)
            self.assertIn("type filter hook output priority raw; policy accept;", rs)
            self.assertIn("ip saddr 10.250.50.1 tcp sport 24443 notrack", rs)
            self.assertIn("chain dsr_route_output", rs)
            self.assertIn("type route hook output priority -149; policy accept;", rs)
            self.assertIn("ip saddr 10.250.50.1 tcp sport 24443 tcp flags & (syn | ack) == (syn | ack) meta mark set 0x42600001", rs)
            self.assertIn("chain dsr_postrouting", rs)
            self.assertIn('oifname "eth0" ip saddr 10.250.50.1 tcp sport 24443 tcp flags & (syn | ack) != (syn | ack) counter name cnt_out_443 ip saddr set 198.51.100.25 tcp sport set 443', rs)
            routes = captured["kwargs"].get("dsr_direct_routes", [])
            self.assertEqual(len(routes), 1)
            self.assertEqual(routes[0]["iface"], "esp-link")
            self.assertEqual(routes[0]["table_id"], 42600)
            self.assertEqual(routes[0]["priority"], 12600)
            self.assertEqual(routes[0]["fwmark"], "0x42600001")
            self.assertEqual(routes[0]["throw_ips"], ["198.51.100.25"])
            self.assertTrue(eng.runtime_state["active_services"]["nftables"])

    def test_dsr_direct_policy_routing_helpers_collision_and_cleanup(self):
        from core.firewall import ensure_dsr_direct_policy_routing, cleanup_dsr_direct_policy_routing

        with tempfile.TemporaryDirectory() as tmp:
            st_file = os.path.join(tmp, "dsr_direct_routes.json")
            cmds_seen = []

            def fake_run(cmd, **kwargs):
                cmds_seen.append(cmd[1:])
                res = MagicMock()
                res.returncode = 0
                res.stderr = ""
                if cmd[1:4] == ["-4", "rule", "show"]:
                    res.stdout = "0:\tfrom all lookup local\n32766:\tfrom all lookup main\n"
                elif cmd[1:5] == ["-j", "-4", "route", "show"]:
                    res.returncode = 2
                    res.stdout = ""
                    res.stderr = "Error: ipv4: FIB table does not exist.\nDump terminated"
                else:
                    res.stdout = ""
                return res

            slot = [{
                "iface": "esp-link",
                "table_id": 42600,
                "priority": 12600,
                "fwmark": "0x42600001",
                "throw_ips": ["198.51.100.25"]
            }]
            with patch("core.firewall.sys.platform", "linux"), \
                 patch("core.firewall._find_system_bin", return_value="/sbin/ip"), \
                 patch("core.firewall.subprocess.run", side_effect=fake_run):
                ok, err = ensure_dsr_direct_policy_routing(slot, state_path=st_file)
                self.assertTrue(ok, err)
                self.assertTrue(os.path.isfile(st_file))
                self.assertIn(["route", "replace", "throw", "198.51.100.25/32", "table", "42600"], cmds_seen)
                self.assertIn(["route", "replace", "default", "dev", "esp-link", "table", "42600"], cmds_seen)
                self.assertIn(["rule", "add", "priority", "12600", "fwmark", "0x42600001/0xffffffff", "lookup", "42600"], cmds_seen)

                cmds_seen.clear()
                cleanup_dsr_direct_policy_routing(state_path=st_file)
                self.assertFalse(os.path.isfile(st_file))
                self.assertIn(["rule", "del", "priority", "12600", "fwmark", "0x42600001/0xffffffff", "lookup", "42600"], cmds_seen)
                self.assertIn(["route", "del", "default", "dev", "esp-link", "table", "42600"], cmds_seen)
                self.assertIn(["route", "del", "throw", "198.51.100.25/32", "table", "42600"], cmds_seen)

                # Collision with foreign priority rule must fail cleanly without mutating
                def fake_run_collision(cmd, **kwargs):
                    res = MagicMock()
                    res.returncode = 0
                    res.stderr = ""
                    if cmd[1:4] == ["-4", "rule", "show"]:
                        res.stdout = "12600:\tfrom all fwmark 0x999 lookup 99\n"
                    else:
                        res.stdout = ""
                    return res

                with patch("core.firewall.subprocess.run", side_effect=fake_run_collision):
                    ok_col, err_col = ensure_dsr_direct_policy_routing(slot, state_path=st_file)
                    self.assertFalse(ok_col)
                    self.assertIn("12600", err_col)

    def test_dsr_synack_direct_prober_blackhole_hot_toggle_and_traffic(self):
        from core.traffic import classify_tunnel_type

        # 1. Prober route validation for nftables_dsr_direct allows local tunnel IP without WAN leak failure
        ok_p, iface_p, _ = validate_probe_route(
            {"type": "nftables_dsr_direct", "target": "10.250.50.1", "ingress_iface": "esp-link"},
            wan_iface="eth0",
            is_interface_up_fn=lambda i: i == "esp-link",
            get_route_interface_fn=lambda t: "lo"
        )
        self.assertTrue(ok_p)
        self.assertIsNone(iface_p)

        ok_down, _, reason_down = validate_probe_route(
            {"type": "nftables_dsr_direct", "target": "10.250.50.1", "ingress_iface": "esp-link"},
            wan_iface="eth0",
            is_interface_up_fn=lambda i: False,
            get_route_interface_fn=lambda t: "lo"
        )
        self.assertFalse(ok_down)
        self.assertIn("esp-link", reason_down)

        # 2. Hot-toggle between nftables_dsr_synack and haproxy on TCP-only rule still queues full conntrack flush
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            rule = {
                "id": "rule-443",
                "port": 443,
                "protocol": "tcp",
                "active_priority": 1,
                "destinations": [
                    {"priority": 1, "type": "nftables_dsr_synack", "target": "10.250.50.1", "port": 24443, "tunnel_iface": "esp-link"},
                    {"priority": 2, "type": "haproxy", "target": "2001:db8::1", "port": 443}
                ]
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"schema_version": 3, "rules": [rule]}, f)

            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            eng._hot_toggle_rule_priority(rule, old_prio=1, new_prio=2, is_critical=False)
            self.assertIn((443, None), eng._pending_conntrack_flushes)

            # 3. nftables_dsr_synack skips traffic blackhole check (download bypasses Iran)
            mock_tc = MagicMock()
            eng._traffic_collector = mock_tc
            probe_cache = {
                "10.250.50.1": {"healthy": True, "packets_sent": 10, "packets_received": 10, "packet_loss": 0.0, "latency_ms": 20.0, "jitter_ms": 1.0}
            }
            with patch.object(eng, "_validate_probe_route", return_value=(True, "esp-link", "")):
                changed = eng.evaluate_rule(eng.config["rules"][0], probe_cache=probe_cache)
            self.assertFalse(changed)
            mock_tc.check_traffic_blackhole.assert_not_called()

        # 4. Traffic accounting & IPsec ESP tunnel classification
        self.assertEqual(classify_tunnel_type("esp-link"), "ipsec_esp")
        self.assertEqual(classify_tunnel_type("xfrm0"), "ipsec_esp")
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "metrics.db")
            tc = TrafficCollector(db_path=db_path)
            samples = [
                {443: {"rx_bytes": 1000, "tx_bytes": 200}, 8443: {"rx_bytes": 1000, "tx_bytes": 5000}},
                {443: {"rx_bytes": 3500, "tx_bytes": 400}, 8443: {"rx_bytes": 2500, "tx_bytes": 25000}},
            ]
            idx = {"i": 0}
            def fake_nft():
                val = samples[idx["i"]]
                idx["i"] = min(idx["i"] + 1, len(samples) - 1)
                return val

            method_map = {443: "nftables_dsr_synack", 8443: "nftables_dsr_direct"}
            with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
                 patch("core.traffic.read_nftables_port_stats", side_effect=fake_nft), \
                 patch("core.traffic.read_proc_net_dev", return_value={}):
                tc.collect_cycle(ports=[443, 8443], port_method_map=method_map)
                tc.collect_cycle(ports=[443, 8443], port_method_map=method_map)

            summary = get_traffic_summary(period="24h", db_path=db_path)
            keys = {item["key"]: item for item in summary.get("type_breakdown", [])}
            self.assertIn("method:nftables_dsr_synack", keys)
            self.assertIn("method:nftables_dsr_direct", keys)
            self.assertEqual(keys["method:nftables_dsr_synack"]["total_bytes"], 2700)
            self.assertEqual(keys["method:nftables_dsr_direct"]["total_bytes"], 21500)

    def test_dsr_direct_third_hop_exit_relay_validation_haproxy_and_probe(self):
        from core.config_manager import validate_rule
        from core.engine import XForwarderEngine

        ok_r, err_r = validate_rule({
            "port": 1036,
            "protocol": "tcp",
            "destinations": [{
                "priority": 1,
                "type": "nftables_dsr_direct",
                "target": "10.250.51.2",
                "port": 24443,
                "spoof_ip": "198.51.100.99",
                "ingress_iface": "esp1",
                "exit_target": "203.0.113.50",
                "exit_port": 1036,
            }]
        })
        self.assertTrue(ok_r, f"Expected valid 3rd-hop DSR Direct rule, got: {err_r}")

        ok_bad, err_bad = validate_rule({
            "port": 1036,
            "protocol": "tcp",
            "destinations": [{
                "priority": 1,
                "type": "nftables_dsr_direct",
                "target": "10.250.51.2",
                "port": 24443,
                "spoof_ip": "198.51.100.99",
                "ingress_iface": "esp1",
                "exit_target": "not-an-ip",
            }]
        })
        self.assertFalse(ok_bad)
        self.assertIn("Exit", err_bad)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "schema_version": 3,
                    "wan_interface": "eth0",
                    "rules": [{
                        "id": "rule-1036",
                        "port": 1036,
                        "protocol": "tcp",
                        "active_priority": 1,
                        "destinations": [{
                            "priority": 1,
                            "type": "nftables_dsr_direct",
                            "target": "10.250.51.2",
                            "port": 24443,
                            "spoof_ip": "198.51.100.99",
                            "ingress_iface": "esp1",
                            "exit_target": "203.0.113.50",
                            "exit_port": 1036,
                            "enabled": True,
                        }]
                    }]
                }, f)

            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            ha_captured = {}
            def fake_ha(haproxy_entries, udp_entries):
                ha_captured["haproxy"] = list(haproxy_entries)
                return True, None

            with patch.object(eng, "_detect_wan_interface", return_value="eth0"), \
                 patch.object(eng, "_detect_dsr_mss", return_value=1340), \
                 patch.object(eng, "_apply_nftables", return_value=(True, None)), \
                 patch.object(eng, "_apply_haproxy", side_effect=fake_ha), \
                 patch.object(eng, "_apply_nginx", return_value=(True, None)):
                ok_sync, errs = eng.sync_firewall_and_proxies()

            self.assertTrue(ok_sync, f"Sync failed: {errs}")
            joined_ha = "\n".join(ha_captured.get("haproxy", []))
            self.assertIn("listen dsr_exit_1036_24443", joined_ha)
            self.assertIn("bind 10.250.51.2:24443 transparent", joined_ha)
            self.assertIn("server srv_exit_1036_24443 203.0.113.50:1036 check inter 3s fall 2 rise 2", joined_ha)

    def test_dsr_direct_parallel_same_port_unique_haproxy_names(self):
        def _sync_rules(rules):
            with tempfile.TemporaryDirectory() as tmp:
                cfg_path = os.path.join(tmp, "config.json")
                state_path = os.path.join(tmp, "state.json")
                with open(cfg_path, "w", encoding="utf-8") as f:
                    json.dump({
                        "schema_version": 3,
                        "wan_interface": "eth0",
                        "rules": rules,
                    }, f)

                eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
                ha_captured = {}

                def fake_ha(haproxy_entries, udp_entries):
                    ha_captured["haproxy"] = list(haproxy_entries)
                    return True, None

                with patch.object(eng, "_detect_wan_interface", return_value="eth0"), \
                     patch.object(eng, "_detect_dsr_mss", return_value=1340), \
                     patch.object(eng, "_apply_nftables", return_value=(True, None)), \
                     patch.object(eng, "_apply_haproxy", side_effect=fake_ha), \
                     patch.object(eng, "_apply_nginx", return_value=(True, None)):
                    ok_sync, errs = eng.sync_firewall_and_proxies()

                self.assertTrue(ok_sync, f"Sync failed: {errs}")
                return ha_captured.get("haproxy", [])

        def _mk_rule(rule_id, target, ingress_iface, enabled=True):
            return {
                "id": rule_id,
                "port": 9115,
                "protocol": "tcp",
                "active_priority": 1,
                "destinations": [{
                    "priority": 1,
                    "type": "nftables_dsr_direct",
                    "target": target,
                    "port": 9115,
                    "spoof_ip": "198.51.100.10",
                    "ingress_iface": ingress_iface,
                    "exit_target": "203.0.113.20",
                    "exit_port": 9115,
                    "enabled": enabled,
                }],
            }

        rule_a = _mk_rule("rule-9115-a", "10.92.26.2", "tun26")
        rule_b = _mk_rule("rule-9115-b", "10.92.96.2", "tun96")
        rule_c = _mk_rule("rule-9115-c", "10.92.97.2", "tun97")

        # Parallel same-port rules get deterministic target-slugged names independent of order.
        entries_ab = _sync_rules([rule_a, rule_b])
        entries_ba = _sync_rules([rule_b, rule_a])
        self.assertEqual(entries_ab, entries_ba)
        self.assertEqual(len(entries_ab), 2)
        listen_names = [line for entry in entries_ab for line in entry.splitlines() if line.startswith("listen ")]
        server_names = [line.split()[1] for entry in entries_ab for line in entry.splitlines() if line.strip().startswith("server ")]
        self.assertEqual(listen_names, ["listen dsr_exit_9115_9115_10_92_26_2", "listen dsr_exit_9115_9115_10_92_96_2"])
        self.assertEqual(server_names, ["srv_exit_9115_9115_10_92_26_2", "srv_exit_9115_9115_10_92_96_2"])
        joined_ha = "\n".join(entries_ab)
        self.assertIn("bind 10.92.26.2:9115 transparent", joined_ha)
        self.assertIn("bind 10.92.96.2:9115 transparent", joined_ha)

        # Removing one rule from a 3-rule group preserves the surviving listeners' names.
        entries_abc = _sync_rules([rule_a, rule_b, rule_c])
        entries_bc = _sync_rules([_mk_rule("rule-9115-a", "10.92.26.2", "tun26", enabled=False), rule_b, rule_c])
        self.assertEqual(len(entries_abc), 3)
        self.assertEqual(entries_bc, entries_abc[1:])

        # Two rules sharing the same (client_p, backend_p, target) deduplicate without adding a slug.
        dup_target_entries = _sync_rules([rule_a, _mk_rule("rule-9115-dup", "10.92.26.2", "tun96")])
        self.assertEqual(len(dup_target_entries), 1)
        self.assertIn("listen dsr_exit_9115_9115\n", dup_target_entries[0])
        self.assertIn("server srv_exit_9115_9115 203.0.113.20:9115", dup_target_entries[0])

    def test_dsr_direct_third_hop_edge_cases_and_fib_error_guard(self):
        from core.config_manager import validate_rule
        from core.engine import XForwarderEngine
        from core.firewall import ensure_dsr_direct_policy_routing

        # 1. Self-loop exit_target == target on same port must be rejected
        ok_loop, err_loop = validate_rule({
            "port": 1036,
            "protocol": "tcp",
            "destinations": [{
                "priority": 1,
                "type": "nftables_dsr_direct",
                "target": "10.250.51.2",
                "port": 24443,
                "spoof_ip": "198.51.100.99",
                "ingress_iface": "esp1",
                "exit_target": "10.250.51.2",
                "exit_port": 24443,
            }]
        })
        self.assertFalse(ok_loop)
        self.assertIn("self-loop", err_loop.lower())

        # 2. Invalid exit_port (range / out of bounds) rejected; empty exit_port defaults to rule port
        ok_bad_ep, _ = validate_rule({
            "port": 1036,
            "protocol": "tcp",
            "destinations": [{
                "priority": 1,
                "type": "nftables_dsr_direct",
                "target": "10.250.51.2",
                "port": 24443,
                "spoof_ip": "198.51.100.99",
                "ingress_iface": "esp1",
                "exit_target": "203.0.113.50",
                "exit_port": "1000-2000",
            }]
        })
        self.assertFalse(ok_bad_ep)

        def_rule = {
            "port": 1036,
            "protocol": "tcp",
            "destinations": [{
                "priority": 1,
                "type": "nftables_dsr_direct",
                "target": "10.250.51.2",
                "port": 24443,
                "spoof_ip": "198.51.100.99",
                "ingress_iface": "esp1",
                "exit_target": "203.0.113.50",
            }]
        }
        ok_def, err_def = validate_rule(def_rule)
        self.assertTrue(ok_def, err_def)
        self.assertEqual(def_rule["destinations"][0]["exit_port"], 1036)

        # 3. Stale exit_target/exit_port stripped when destination type is not nftables_dsr_direct
        syn_rule = {
            "port": 1036,
            "protocol": "tcp",
            "destinations": [{
                "priority": 1,
                "type": "nftables_dsr_synack",
                "target": "10.250.51.2",
                "port": 24443,
                "tunnel_iface": "esp1",
                "exit_target": "203.0.113.50",
                "exit_port": 1036,
            }]
        }
        self.assertTrue(validate_rule(syn_rule)[0])
        self.assertNotIn("exit_target", syn_rule["destinations"][0])
        self.assertNotIn("exit_port", syn_rule["destinations"][0])

        # 4. Genuine kernel route inspection failure (other than missing FIB table) still aborts cleanly
        with tempfile.TemporaryDirectory() as tmp:
            st_file = os.path.join(tmp, "dsr_direct_routes.json")
            def fake_run_perm_err(cmd, **kwargs):
                res = MagicMock()
                res.returncode = 0
                res.stderr = ""
                if cmd[1:4] == ["-4", "rule", "show"]:
                    res.stdout = "0:\tfrom all lookup local\n"
                elif cmd[1:5] == ["-j", "-4", "route", "show"]:
                    res.returncode = 1
                    res.stdout = ""
                    res.stderr = "RTNETLINK answers: Operation not permitted"
                else:
                    res.stdout = ""
                return res

            with patch("core.firewall.sys.platform", "linux"), \
                 patch("core.firewall._find_system_bin", return_value="/sbin/ip"), \
                 patch("core.firewall.subprocess.run", side_effect=fake_run_perm_err):
                ok_perm, err_perm = ensure_dsr_direct_policy_routing([{
                    "iface": "esp1", "table_id": 42600, "priority": 12600, "fwmark": "0x42600001", "throw_ips": ["198.51.100.99"]
                }], state_path=st_file)
                self.assertFalse(ok_perm)
                self.assertIn("Operation not permitted", err_perm)

        # 5. Bind guard prevents HAProxy port conflict with wildcard rule or web dashboard port (8090),
        #    and L4 TCP failure on 3rd-hop exit_target marks DSR Direct unhealthy
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "schema_version": 3,
                    "wan_interface": "eth0",
                    "web": {"port": 8090},
                    "rules": [
                        {
                            "id": "rule-1036",
                            "port": 1036,
                            "protocol": "tcp",
                            "active_priority": 1,
                            "destinations": [{
                                "priority": 1,
                                "type": "nftables_dsr_direct",
                                "target": "10.250.51.2",
                                "port": 8090,
                                "spoof_ip": "198.51.100.99",
                                "ingress_iface": "esp1",
                                "exit_target": "203.0.113.50",
                                "exit_port": 1036,
                                "enabled": True,
                            }]
                        }
                    ]
                }, f)
            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            ha_cap = {}
            with patch.object(eng, "_detect_wan_interface", return_value="eth0"), \
                 patch.object(eng, "_detect_dsr_mss", return_value=1340), \
                 patch.object(eng, "_apply_nftables", return_value=(True, None)), \
                 patch.object(eng, "_apply_haproxy", side_effect=lambda ha, udp: ha_cap.update({"ha": list(ha)}) or (True, None)), \
                 patch.object(eng, "_apply_nginx", return_value=(True, None)):
                eng.sync_firewall_and_proxies()
            self.assertEqual(ha_cap.get("ha"), [])

            # L4 check failing on 203.0.113.50:1036 marks dest failed despite healthy ICMP ping
            eng.config["rules"][0]["destinations"][0]["port"] = 24443
            probe_cache = {"203.0.113.50": {"healthy": True, "packets_sent": 10, "packets_received": 10, "packet_loss": 0.0, "latency_ms": 12.0, "jitter_ms": 0.5}}
            with patch.object(eng, "_validate_probe_route", return_value=(True, None, "")), \
                 patch.object(eng, "_check_l4_port_cached", return_value={"healthy": False, "reason": "Connection refused"}) as mock_l4:
                eng.evaluate_rule(eng.config["rules"][0], probe_cache=probe_cache)
            mock_l4.assert_called_once_with("203.0.113.50", 1036, iface=None)
            stat = eng.runtime_state["rules_state"]["rule-1036"]["dest_stats"]["prio_1"]
            self.assertEqual(stat["status"], "failed")
            self.assertEqual(stat["packet_loss"], 100.0)

        # 6. UI Regression: openEditRuleModal preserves exit_target/exit_port and CSS row aligns from top & wraps on mobile
        modal_js_path = os.path.join(REPO_ROOT, "web", "js", "modules", "rule_modal.js")
        modals_css_path = os.path.join(REPO_ROOT, "web", "css", "modals.css")
        with open(modal_js_path, "r", encoding="utf-8") as mf:
            modal_js = mf.read()
        with open(modals_css_path, "r", encoding="utf-8") as cf:
            modals_css = cf.read()
        self.assertIn("exit_target: d.exit_target", modal_js)
        self.assertIn("exit_port:", modal_js)
        self.assertIn("align-items: start;", modals_css)
        self.assertIn(".dest-exit-port-group", modals_css)

    def test_dsr_backend_port_conflict_detection_import_and_api(self):
        """Ensure stateless DSR rules cannot silently share (type, target, backend_port) across rules."""
        rule_1036_synack = {
            "id": "rule-1036",
            "port": 1036,
            "protocol": "tcp",
            "destinations": [{
                "priority": 1,
                "type": "nftables_dsr_synack",
                "target": "10.250.51.2",
                "port": 24443,
                "tunnel_iface": "esp1",
                "enabled": True,
            }],
        }
        rule_2036_conflict = {
            "id": "rule-2036",
            "port": 2036,
            "protocol": "tcp",
            "destinations": [{
                "priority": 1,
                "type": "nftables_dsr_synack",
                "target": "10.250.51.2",
                "port": 24443,
                "tunnel_iface": "esp1",
                "enabled": True,
            }],
        }
        err = find_dsr_backend_conflict(rule_2036_conflict, [rule_1036_synack])
        self.assertIsNotNone(err)
        self.assertIn("24443", err)
        self.assertIn("24444", err)
        self.assertEqual(suggest_free_dsr_port("nftables_dsr_synack", "10.250.51.2", [rule_1036_synack]), 24444)

        # Updating the same rule on 24443 is allowed
        self.assertIsNone(find_dsr_backend_conflict(rule_1036_synack, [rule_1036_synack]))

        # Distinct backend port 24444, distinct tunnel IP, or disabled destination are allowed
        rule_2036_ok = {
            **rule_2036_conflict,
            "destinations": [{**rule_2036_conflict["destinations"][0], "port": 24444}],
        }
        self.assertIsNone(find_dsr_backend_conflict(rule_2036_ok, [rule_1036_synack]))

        rule_2036_other_ip = {
            **rule_2036_conflict,
            "destinations": [{**rule_2036_conflict["destinations"][0], "target": "10.250.52.2"}],
        }
        self.assertIsNone(find_dsr_backend_conflict(rule_2036_other_ip, [rule_1036_synack]))

        rule_2036_disabled = {
            **rule_2036_conflict,
            "destinations": [{**rule_2036_conflict["destinations"][0], "enabled": False}],
        }
        self.assertIsNone(find_dsr_backend_conflict(rule_2036_disabled, [rule_1036_synack]))

        # nftables_dsr_direct collision check (including omitted port -> defaults to inbound rule port)
        rule_direct_a = {
            "id": "rule-1036",
            "port": 1036,
            "protocol": "tcp",
            "destinations": [{
                "priority": 1,
                "type": "nftables_dsr_direct",
                "target": "10.250.51.2",
                "port": 24443,
                "spoof_ip": "198.51.100.99",
                "ingress_iface": "esp1",
                "enabled": True,
            }],
        }
        rule_direct_b = {
            "id": "rule-2036",
            "port": 2036,
            "protocol": "tcp",
            "destinations": [{
                "priority": 1,
                "type": "nftables_dsr_direct",
                "target": "10.250.51.2",
                "port": 24443,
                "spoof_ip": "198.51.100.99",
                "ingress_iface": "esp1",
                "enabled": True,
            }],
        }
        self.assertIsNotNone(find_dsr_backend_conflict(rule_direct_b, [rule_direct_a]))

        # import_config_data rejects conflicting DSR rules and accepts unique backend ports
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"schema_version": 3, "wan_interface": "eth0", "rules": []}, f)
            with patch("core.config_manager.get_config_path", return_value=cfg_path):
                ok_bad, msg_bad, _ = import_config_data(json.dumps([rule_direct_a, rule_direct_b]), mode="replace")
                self.assertFalse(ok_bad)
                self.assertIn("24443", msg_bad)

                rule_direct_b_ok = {
                    **rule_direct_b,
                    "destinations": [{**rule_direct_b["destinations"][0], "port": 24444}],
                }
                ok_good, msg_good, info = import_config_data(json.dumps([rule_direct_a, rule_direct_b_ok]), mode="replace")
                self.assertTrue(ok_good, msg_good)
                self.assertEqual(info["count"], 2)

            # _save_rule_payload API enforces 409 on backend DSR collision
            from core import web_server
            sent = []
            handler = web_server.XForwarderWebHandler.__new__(web_server.XForwarderWebHandler)
            handler.send_json = lambda obj, status=200: sent.append((status, obj))

            def _load_tmp_cfg():
                with open(cfg_path, encoding="utf-8") as fp:
                    return json.load(fp)

            def _save_tmp_cfg(cfg):
                with open(cfg_path, "w", encoding="utf-8") as fp:
                    json.dump(cfg, fp)
                return True

            with patch.object(web_server, "load_config", side_effect=_load_tmp_cfg), \
                 patch.object(web_server, "save_config", side_effect=_save_tmp_cfg), \
                 patch.object(web_server, "is_port_in_use_by_external_service", return_value=False), \
                 patch.object(web_server, "sync_rules_and_notify", return_value=(True, [])):
                # Attempt conflicting port 24443 on new rule 3036
                handler._save_rule_payload({
                    "id": "rule-3036",
                    "port": 3036,
                    "protocol": "tcp",
                    "destinations": [{
                        "priority": 1,
                        "type": "nftables_dsr_direct",
                        "target": "10.250.51.2",
                        "port": 24443,
                        "spoof_ip": "198.51.100.99",
                        "ingress_iface": "esp1",
                        "enabled": True,
                    }],
                })
                self.assertEqual(sent[-1][0], 409)
                self.assertIn("24445", sent[-1][1]["error"])

                # Unique port 24445 succeeds with 200
                handler._save_rule_payload({
                    "id": "rule-3036",
                    "port": 3036,
                    "protocol": "tcp",
                    "destinations": [{
                        "priority": 1,
                        "type": "nftables_dsr_direct",
                        "target": "10.250.51.2",
                        "port": 24445,
                        "spoof_ip": "198.51.100.99",
                        "ingress_iface": "esp1",
                        "enabled": True,
                    }],
                })
                self.assertEqual(sent[-1][0], 200)

        # UI includes conflict guard and quick-apply action
        modal_js_path = os.path.join(REPO_ROOT, "web", "js", "modules", "rule_modal.js")
        with open(modal_js_path, "r", encoding="utf-8") as mf:
            modal_js = mf.read()
        self.assertIn("findConflictingDsrRule", modal_js)
        self.assertIn("applySuggestedDsrPort", modal_js)
        self.assertIn("exitPortVal", modal_js)
        self.assertIn("suggestFreeDsrPort(type, target, inboundStart", modal_js)

    def test_reconcile_dsr_direct_kernel_routes_heals_missing_routes_rules_and_rp_filter(self):
        from core.firewall import reconcile_dsr_direct_kernel_routes, apply_nftables
        import core.firewall as fw_mod

        with tempfile.TemporaryDirectory() as tmp:
            st_file = os.path.join(tmp, "dsr_direct_routes.json")
            sys_net = os.path.join(tmp, "sys_net")
            proc_conf = os.path.join(tmp, "proc_conf")
            os.makedirs(os.path.join(sys_net, "esp3"), exist_ok=True)
            os.makedirs(os.path.join(proc_conf, "esp3"), exist_ok=True)
            rp_file = os.path.join(proc_conf, "esp3", "rp_filter")
            with open(rp_file, "w", encoding="utf-8") as f:
                f.write("2\n")
            with open(st_file, "w", encoding="utf-8") as f:
                json.dump({
                    "slots": [{
                        "iface": "esp3",
                        "table_id": 42600,
                        "priority": 12600,
                        "fwmark": "0x42600001",
                        "throw_ips": ["109.122.251.101"]
                    }]
                }, f)

            cmds = []
            def fake_run(cmd, **kwargs):
                cmds.append(cmd[1:])
                res = MagicMock()
                res.returncode = 0
                res.stderr = ""
                if cmd[1:4] == ["-4", "rule", "show"]:
                    res.stdout = "0:\tfrom all lookup local\n32766:\tfrom all lookup main\n"
                elif cmd[1:5] == ["-4", "route", "show", "table"]:
                    # Simulate kernel deleting default & throw routes when esp3 was deleted
                    res.returncode = 2
                    res.stdout = ""
                    res.stderr = "Error: ipv4: FIB table does not exist.\nDump terminated"
                else:
                    res.stdout = ""
                return res

            with patch("core.firewall._find_system_bin", return_value="/sbin/ip"), \
                 patch("core.firewall.subprocess.run", side_effect=fake_run):
                reconcile_dsr_direct_kernel_routes(
                    state_path=st_file,
                    proc_net_conf_dir=proc_conf,
                    sys_net_dir=sys_net,
                )

            self.assertIn(["route", "replace", "default", "dev", "esp3", "table", "42600"], cmds)
            self.assertIn(["route", "replace", "throw", "109.122.251.101/32", "table", "42600"], cmds)
            self.assertIn(["rule", "add", "priority", "12600", "fwmark", "0x42600001/0xffffffff", "lookup", "42600"], cmds)
            with open(rp_file, "r", encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "0")

            # Verify no redundant writes when routes, rule, and rp_filter=0 are already intact
            cmds.clear()
            def fake_run_healthy(cmd, **kwargs):
                cmds.append(cmd[1:])
                res = MagicMock()
                res.returncode = 0
                res.stderr = ""
                if cmd[1:4] == ["-4", "rule", "show"]:
                    res.stdout = "0:\tfrom all lookup local\n12600:\tfrom all fwmark 0x42600001 lookup 42600\n"
                elif cmd[1:5] == ["-4", "route", "show", "table"]:
                    res.stdout = "default dev esp3 scope link \nthrow 109.122.251.101 \n"
                else:
                    res.stdout = ""
                return res

            with patch("core.firewall._find_system_bin", return_value="/sbin/ip"), \
                 patch("core.firewall.subprocess.run", side_effect=fake_run_healthy):
                reconcile_dsr_direct_kernel_routes(
                    state_path=st_file,
                    proc_net_conf_dir=proc_conf,
                    sys_net_dir=sys_net,
                )
            self.assertEqual(
                [c for c in cmds if c[0] in ("route", "rule") and c[1] in ("replace", "add")],
                []
            )

            # apply_nftables with unchanged content must call ensure_dsr_direct_policy_routing if state file disappeared
            prev_applied = fw_mod._DSR_DIRECT_POLICY_APPLIED
            try:
                fw_mod._DSR_DIRECT_POLICY_APPLIED = True
                slot_list = [{
                    "iface": "esp3",
                    "table_id": 42600,
                    "priority": 12600,
                    "fwmark": "0x42600001",
                    "throw_ips": ["109.122.251.101"]
                }]
                fake_proc = MagicMock()
                fake_proc.returncode = 0
                fake_proc.communicate.return_value = ("", "")
                with patch("core.firewall.shutil.which", return_value="/usr/sbin/nft"), \
                     patch("core.firewall.subprocess.run", return_value=MagicMock(returncode=0)), \
                     patch("core.firewall.subprocess.Popen", return_value=fake_proc), \
                     patch("core.firewall.os.path.isfile", return_value=False), \
                     patch("core.firewall.ensure_dsr_direct_policy_routing", return_value=(True, None)) as mock_ensure:
                    ok_1, err_1, content_1 = apply_nftables([], dsr_direct_routes=slot_list)
                    self.assertTrue(ok_1, err_1)
                    # Call again with last_content == content_1 while state file is missing
                    mock_ensure.reset_mock()
                    ok_re, err_re, _ = apply_nftables([], last_content=content_1, dsr_direct_routes=slot_list)
                    self.assertTrue(ok_re, err_re)
                    mock_ensure.assert_called_once_with(slot_list)
            finally:
                fw_mod._DSR_DIRECT_POLICY_APPLIED = prev_applied

    def test_parse_dsr_direct_ids_and_reconcile_edge_cases(self):
        """Verify range/path-traversal guards and missing-state fallbacks in DSR Direct route reconciliation."""
        from core.firewall import _parse_dsr_direct_ids, reconcile_dsr_direct_kernel_routes

        ids, err = _parse_dsr_direct_ids(42600, 12600, "0x42600001")
        self.assertIsNone(err)
        self.assertEqual(ids, (42600, 12600, 0x42600001))

        for args in [
            ("bad", 12600, "0x42600001"),
            (42599, 12600, "0x42600001"),
            (42664, 12600, "0x42600001"),
            (42600, 12599, "0x42600001"),
            (42600, 12664, "0x42600001"),
            (42600, 12600, "0x42600000"),
            (42600, 12600, "0x42600041"),
        ]:
            bad_ids, bad_err = _parse_dsr_direct_ids(*args)
            self.assertIsNone(bad_ids)
            self.assertIsNotNone(bad_err)

        with tempfile.TemporaryDirectory() as tmp:
            # Missing state file -> safe no-op
            with patch("core.firewall._find_system_bin", return_value="/sbin/ip"), \
                 patch("core.firewall.subprocess.run") as mock_sub:
                reconcile_dsr_direct_kernel_routes(
                    state_path=os.path.join(tmp, "missing.json"),
                    proc_net_conf_dir=tmp,
                    sys_net_dir=tmp,
                )
                mock_sub.assert_not_called()

            # Unsafe/nonexistent interface or out-of-range IDs in state file -> skip mutations
            st_file = os.path.join(tmp, "dsr_direct_routes.json")
            sys_net = os.path.join(tmp, "sys_net")
            os.makedirs(os.path.join(sys_net, "esp3"), exist_ok=True)
            with open(st_file, "w", encoding="utf-8") as f:
                json.dump({
                    "slots": [
                        {"iface": "../etc", "table_id": 42600, "priority": 12600, "fwmark": "0x42600001"},
                        {"iface": "esp99", "table_id": 42601, "priority": 12601, "fwmark": "0x42600002"},
                        {"iface": "esp3", "table_id": 42600, "priority": 99999, "fwmark": "0x42600001"},
                        {"iface": "esp3", "table_id": 42600, "priority": 12600, "fwmark": "0xdeadbeef"},
                    ]
                }, f)

            cmds = []
            def fake_rules_only(cmd, **kwargs):
                cmds.append(cmd[1:])
                return MagicMock(returncode=0, stdout="", stderr="")

            with patch("core.firewall._find_system_bin", return_value="/sbin/ip"), \
                 patch("core.firewall.subprocess.run", side_effect=fake_rules_only):
                reconcile_dsr_direct_kernel_routes(
                    state_path=st_file,
                    proc_net_conf_dir=tmp,
                    sys_net_dir=sys_net,
                )
            # Only the initial read-only `ip -4 rule show` may execute; zero route/rule writes
            self.assertEqual([c for c in cmds if c[0] != "-4" or c[1] != "rule" or c[2] != "show"], [])

    def test_engine_run_loop_rebuilds_or_reconciles_dsr_direct_routes(self):
        """Verify XForwarderEngine.run_loop triggers DSR Direct rebuild/reconcile on steady-state ticks."""
        eng = XForwarderEngine.__new__(XForwarderEngine)
        eng.config = {"check_interval_seconds": 3, "rules": []}
        eng.runtime_state = {"rules_state": {}, "active_services": {}}
        eng.running = True
        eng._last_applied_rules = "fp"
        eng._last_dsr_direct_routes = [{"iface": "esp3", "table_id": 42600, "priority": 12600, "fwmark": "0x42600001"}]
        eng._traffic_collector = None
        eng._loss_scheduler = None
        eng._probe_executor = None
        eng._wake_event = MagicMock()
        eng._wake_event.wait.side_effect = lambda timeout=0: setattr(eng, "running", False)
        eng.load_config = MagicMock(return_value=eng.config)
        eng._detect_wan_interface = MagicMock(return_value="eth0")
        eng._probe_all_destinations = MagicMock(return_value={})
        eng.evaluate_rule = MagicMock(return_value=False)
        eng._get_rules_fingerprint = MagicMock(return_value="fp")
        eng._save_state_file = MagicMock()
        eng._write_pid_file = MagicMock()
        eng._remove_pid_file = MagicMock()
        eng.sync_firewall_and_proxies = MagicMock()

        with patch("core.engine.LossMonitorScheduler", None), \
             patch("core.engine.TrafficCollector", None), \
             patch("core.engine.ensure_fq_qdisc"), \
             patch("core.engine.os.path.isfile", return_value=False), \
             patch("core.engine.ensure_dsr_direct_policy_routing") as mock_ensure, \
             patch("core.engine.reconcile_dsr_direct_kernel_routes") as mock_reconcile:
            eng.run_loop()
            mock_ensure.assert_called_once_with(eng._last_dsr_direct_routes)
            mock_reconcile.assert_not_called()

        eng.running = True
        with patch("core.engine.LossMonitorScheduler", None), \
             patch("core.engine.TrafficCollector", None), \
             patch("core.engine.ensure_fq_qdisc"), \
             patch("core.engine.os.path.isfile", return_value=True), \
             patch("core.engine.ensure_dsr_direct_policy_routing") as mock_ensure, \
             patch("core.engine.reconcile_dsr_direct_kernel_routes") as mock_reconcile:
            eng.run_loop()
            mock_ensure.assert_not_called()
            mock_reconcile.assert_called_once_with()

    def test_deleted_tunnel_isolation_and_proxy_self_healing(self):
        """Missing DSR Direct tunnel interface must not roll back healthy tunnels or lock out HAProxy."""
        from core.firewall import ensure_dsr_direct_policy_routing, reconcile_dsr_direct_kernel_routes
        from core.proxy_gen import ensure_proxy_service_active
        import subprocess

        # 1. Missing esp7 does not abort or roll back healthy esp8 policy route
        with tempfile.TemporaryDirectory() as tmp:
            st_file = os.path.join(tmp, "dsr_direct_routes.json")
            cmds_seen = []

            def fake_run_missing_esp7(cmd, **kwargs):
                cmds_seen.append(cmd[1:])
                res = MagicMock()
                res.returncode = 0
                res.stderr = ""
                if cmd[1:4] == ["-4", "rule", "show"]:
                    res.stdout = "0:\tfrom all lookup local\n32766:\tfrom all lookup main\n"
                elif cmd[1:5] == ["-j", "-4", "route", "show"]:
                    res.returncode = 2
                    res.stdout = ""
                    res.stderr = "Error: ipv4: FIB table does not exist."
                elif cmd[1:6] == ["route", "replace", "default", "dev", "esp7"]:
                    res.returncode = 1
                    res.stdout = ""
                    res.stderr = 'Cannot find device "esp7"'
                else:
                    res.stdout = ""
                return res

            slots = [
                {"iface": "esp7", "table_id": 42600, "priority": 12600, "fwmark": "0x42600001", "throw_ips": ["198.51.100.1"]},
                {"iface": "esp8", "table_id": 42601, "priority": 12601, "fwmark": "0x42600002", "throw_ips": ["198.51.100.2"]},
            ]
            with patch("core.firewall.sys.platform", "linux"), \
                 patch("core.firewall._find_system_bin", return_value="/sbin/ip"), \
                 patch("core.firewall.subprocess.run", side_effect=fake_run_missing_esp7):
                ok_pr, err_pr = ensure_dsr_direct_policy_routing(slots, state_path=st_file)

            self.assertTrue(ok_pr, err_pr)
            self.assertIsNone(err_pr)
            self.assertIn(["route", "replace", "default", "dev", "esp8", "table", "42601"], cmds_seen)
            self.assertIn(["rule", "add", "priority", "12601", "fwmark", "0x42600002/0xffffffff", "lookup", "42601"], cmds_seen)
            # esp8 must NOT be rolled back and esp7 must not add orphan throw/rule
            self.assertNotIn(["rule", "del", "priority", "12601", "fwmark", "0x42600002/0xffffffff", "lookup", "42601"], cmds_seen)
            self.assertNotIn(["rule", "add", "priority", "12600", "fwmark", "0x42600001/0xffffffff", "lookup", "42600"], cmds_seen)

            # 2. reconcile_dsr_direct_kernel_routes heals disable_policy=1 on esp* interfaces
            sys_net = os.path.join(tmp, "sys_net")
            proc_conf = os.path.join(tmp, "proc_conf")
            os.makedirs(os.path.join(sys_net, "esp8"), exist_ok=True)
            os.makedirs(os.path.join(proc_conf, "esp8"), exist_ok=True)
            with open(os.path.join(proc_conf, "esp8", "rp_filter"), "w", encoding="utf-8") as f:
                f.write("0\n")
            dis_path = os.path.join(proc_conf, "esp8", "disable_policy")
            with open(dis_path, "w", encoding="utf-8") as f:
                f.write("0\n")

            def fake_healthy_esp8(cmd, **kwargs):
                res = MagicMock()
                res.returncode = 0
                res.stderr = ""
                if cmd[1:4] == ["-4", "rule", "show"]:
                    res.stdout = "0:\tfrom all lookup local\n12601:\tfrom all fwmark 0x42600002 lookup 42601\n"
                elif cmd[1:5] == ["-4", "route", "show", "table"]:
                    res.stdout = "default dev esp8 scope link \nthrow 198.51.100.2 \n"
                else:
                    res.stdout = ""
                return res

            with patch("core.firewall._find_system_bin", return_value="/sbin/ip"), \
                 patch("core.firewall.subprocess.run", side_effect=fake_healthy_esp8):
                reconcile_dsr_direct_kernel_routes(state_path=st_file, proc_net_conf_dir=proc_conf, sys_net_dir=sys_net)
            with open(dis_path, "r", encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "1")

        # 3. sync_firewall_and_proxies keeps _last_applied_rules dirty on sync failure so run_loop retries
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"schema_version": 3, "wan_interface": "eth0", "rules": []}, f)
            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            eng._last_applied_rules = "old_fp"
            with patch.object(eng, "_detect_wan_interface", return_value="eth0"), \
                 patch.object(eng, "_apply_nftables", return_value=(True, None)), \
                 patch.object(eng, "_apply_haproxy", return_value=(False, "HAProxy service start failed")), \
                 patch.object(eng, "_apply_nginx", return_value=(True, None)):
                ok_s, errs_s = eng.sync_firewall_and_proxies()
            self.assertFalse(ok_s)
            self.assertIn("HAProxy service start failed", errs_s)
            self.assertEqual(eng._last_applied_rules, "old_fp")

        # 4. ensure_proxy_service_active recovers failed/StartLimitBurst haproxy service and handles TimeoutExpired
        with patch("core.proxy_gen.sys.platform", "linux"), \
             patch("core.proxy_gen.shutil.which", return_value="/bin/systemctl"), \
             patch("core.proxy_gen.subprocess.run") as mock_run:
            mock_run.side_effect = [
                subprocess.CompletedProcess(args=[], returncode=3),
                subprocess.CompletedProcess(args=[], returncode=1, stderr="Start request repeated too quickly"),
                subprocess.CompletedProcess(args=[], returncode=0),
                subprocess.CompletedProcess(args=[], returncode=0),
            ]
            ok_act, err_act = ensure_proxy_service_active("haproxy")
            self.assertTrue(ok_act, err_act)
            self.assertIsNone(err_act)

        with patch("core.proxy_gen.sys.platform", "linux"), \
             patch("core.proxy_gen.shutil.which", return_value="/bin/systemctl"), \
             patch("core.proxy_gen.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["systemctl"], timeout=5.0)):
            ok_to, err_to = ensure_proxy_service_active("haproxy")
            self.assertFalse(ok_to)
            self.assertIn("timed out", err_to)

        # 5. Unprivileged container without IP_TRANSPARENT skips unbindable tunnel IP and omits transparent flag
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "schema_version": 3,
                    "wan_interface": "eth0",
                    "rules": [
                        {
                            "id": "rule-9107",
                            "port": 9107,
                            "protocol": "tcp",
                            "active_priority": 1,
                            "destinations": [{
                                "priority": 1, "type": "nftables_dsr_direct",
                                "target": "10.87.7.2", "port": 9107, "spoof_ip": "198.51.100.1",
                                "ingress_iface": "esp7", "exit_target": "203.0.113.50", "exit_port": 9107, "enabled": True,
                            }]
                        },
                        {
                            "id": "rule-9108",
                            "port": 9108,
                            "protocol": "tcp",
                            "active_priority": 1,
                            "destinations": [{
                                "priority": 1, "type": "nftables_dsr_direct",
                                "target": "10.87.8.2", "port": 9108, "spoof_ip": "198.51.100.1",
                                "ingress_iface": "esp8", "exit_target": "203.0.113.50", "exit_port": 9108, "enabled": True,
                            }]
                        }
                    ]
                }, f)
            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            ha_cap = {}
            with patch("core.engine._supports_ip_transparent", return_value=False), \
                 patch("core.engine._is_ip_locally_bindable", side_effect=lambda ip_s: ip_s == "10.87.8.2"), \
                 patch.object(eng, "_detect_wan_interface", return_value="eth0"), \
                 patch.object(eng, "_detect_dsr_mss", return_value=1340), \
                 patch.object(eng, "_apply_nftables", return_value=(True, None)), \
                 patch.object(eng, "_apply_haproxy", side_effect=lambda ha, udp: ha_cap.update({"ha": list(ha)}) or (True, None)), \
                 patch.object(eng, "_apply_nginx", return_value=(True, None)):
                ok_c, errs_c = eng.sync_firewall_and_proxies()
            self.assertTrue(ok_c, errs_c)
            joined_c = "\n".join(ha_cap.get("ha", []))
            self.assertNotIn("10.87.7.2:9107", joined_c)
            self.assertIn("bind 10.87.8.2:9108\n", joined_c)
            self.assertNotIn("transparent", joined_c)

        # 6. run_loop retry throttling prevents LossMonitorScheduler spam on persistent sync error
        import time
        eng_retry = XForwarderEngine.__new__(XForwarderEngine)
        eng_retry.config = {"check_interval_seconds": 3, "rules": []}
        eng_retry.runtime_state = {"rules_state": {}, "active_services": {}}
        eng_retry.running = True
        eng_retry._last_applied_rules = "old_fp"
        eng_retry._last_sync_error_fp = "cur_fp"
        eng_retry._last_sync_error_ts = time.time()
        eng_retry._last_dsr_direct_routes = []
        eng_retry._traffic_collector = None
        loss_sched = MagicMock()
        eng_retry._loss_scheduler = loss_sched
        eng_retry._probe_executor = None
        eng_retry._wake_event = MagicMock()
        eng_retry._wake_event.wait.side_effect = lambda timeout=0: setattr(eng_retry, "running", False)
        eng_retry.load_config = MagicMock(return_value=eng_retry.config)
        eng_retry._detect_wan_interface = MagicMock(return_value="eth0")
        eng_retry._probe_all_destinations = MagicMock(return_value={})
        eng_retry.evaluate_rule = MagicMock(return_value=False)
        eng_retry._get_rules_fingerprint = MagicMock(return_value="cur_fp")
        eng_retry._save_state_file = MagicMock()
        eng_retry._write_pid_file = MagicMock()
        eng_retry._remove_pid_file = MagicMock()
        eng_retry.sync_firewall_and_proxies = MagicMock(return_value=(False, ["err"]))
        eng_retry._flush_pending_conntrack = MagicMock()
        eng_retry._reconcile_proxy_services_health = MagicMock()

        with patch("core.engine.LossMonitorScheduler", None), \
             patch("core.engine.TrafficCollector", None), \
             patch("core.engine.ensure_fq_qdisc"), \
             patch("core.engine.reconcile_dsr_direct_kernel_routes"):
            eng_retry.run_loop()
            # Initial startup sync runs once; steady-state tick (<30s) skips retry and never calls trigger_now()
            self.assertEqual(eng_retry.sync_firewall_and_proxies.call_count, 1)
            loss_sched.trigger_now.assert_not_called()

            # Once >= 30s elapsed, steady-state tick retries sync once without re-triggering loss scheduler
            eng_retry.running = True
            eng_retry._loss_scheduler = loss_sched
            eng_retry._last_sync_error_ts = time.time() - 35.0
            eng_retry.run_loop()
            self.assertEqual(eng_retry.sync_firewall_and_proxies.call_count, 3)
            loss_sched.trigger_now.assert_not_called()

    def test_engine_generates_hybrid_tcp_udp_dsr_synack_and_direct_rulesets(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Iran (nftables_dsr_synack) with protocol='both' (1:1 port 1000 and translated port 1001->24443)
            cfg_path = os.path.join(tmp, "config_iran.json")
            state_path = os.path.join(tmp, "state_iran.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "schema_version": 3,
                    "wan_interface": "eth0",
                    "rules": [
                        {
                            "id": "rule-1000",
                            "port": 1000,
                            "protocol": "both",
                            "active_priority": 1,
                            "destinations": [{
                                "priority": 1, "type": "nftables_dsr_synack",
                                "target": "10.250.51.2", "port": 1000,
                                "tunnel_iface": "esp1", "spoof_ip": "198.51.100.25",
                            }],
                        },
                        {
                            "id": "rule-1001",
                            "port": 1001,
                            "protocol": "both",
                            "active_priority": 1,
                            "destinations": [{
                                "priority": 1, "type": "nftables_dsr_synack",
                                "target": "10.250.51.2", "port": 24443,
                                "tunnel_iface": "esp1", "spoof_ip": "198.51.100.25",
                            }],
                        },
                    ],
                }, f)

            captured_iran = {}
            def fake_apply_iran(dnat_rules, **kwargs):
                captured_iran["kwargs"] = kwargs
                captured_iran["ruleset"] = generate_nftables_ruleset(
                    dnat_rules,
                    rule_ports=kwargs.get("rule_ports"),
                    enable_ipv6=False,
                    rule_ranges=kwargs.get("rule_ranges"),
                    custom_oifs=kwargs.get("custom_oifs"),
                    raw_rules=kwargs.get("raw_rules"),
                    snat_rules=kwargs.get("snat_rules"),
                    dsr_mss_rules=kwargs.get("dsr_mss_rules"),
                    has_untracked=kwargs.get("has_untracked", False),
                    raw_postrouting_rules=kwargs.get("raw_postrouting_rules"),
                    extra_forward_rules=kwargs.get("extra_forward_rules"),
                )
                return True, None, captured_iran["ruleset"]

            eng_iran = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            with patch("core.engine.apply_nftables", side_effect=fake_apply_iran), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)), \
                 patch("core.engine.apply_nginx", return_value=(True, None)):
                ok_i, errs_i = eng_iran.sync_firewall_and_proxies()
            self.assertTrue(ok_i, errs_i)
            rs_i = captured_iran["ruleset"]
            # TCP keeps DSR SYN-ACK rules
            self.assertIn('iifname "eth0" ip daddr 198.51.100.25 tcp dport 1000 notrack ip daddr set 10.250.51.2', rs_i)
            self.assertIn('iifname "eth0" ip daddr 198.51.100.25 tcp dport 1001 notrack ip daddr set 10.250.51.2 tcp dport set 24443', rs_i)
            # UDP uses stateful NFTables DNAT + masquerade
            self.assertIn('iifname "eth0" ip daddr 198.51.100.25 udp dport 1000 dnat to 10.250.51.2:1000', rs_i)
            self.assertIn('iifname "eth0" ip daddr 198.51.100.25 udp dport 1001 dnat to 10.250.51.2:24443', rs_i)
            self.assertIn('oifname "esp1" masquerade', rs_i)
            self.assertIn('iifname "eth0" ip daddr 10.250.51.2 udp dport 24443 counter name cnt_in_1001', rs_i)
            self.assertIn('iifname "esp1" ip saddr 10.250.51.2 udp sport 24443 counter name cnt_out_1001', rs_i)

            # 2. Outside (nftables_dsr_direct) with protocol='both': local service & 3rd-hop exit_target
            cfg_out = os.path.join(tmp, "config_out.json")
            state_out = os.path.join(tmp, "state_out.json")
            with open(cfg_out, "w", encoding="utf-8") as f:
                json.dump({
                    "schema_version": 3,
                    "wan_interface": "eth0",
                    "rules": [
                        {
                            "id": "rule-1000",
                            "port": 1000,
                            "protocol": "both",
                            "active_priority": 1,
                            "destinations": [{
                                "priority": 1, "type": "nftables_dsr_direct",
                                "target": "10.250.51.2", "port": 1000,
                                "spoof_ip": "198.51.100.25", "ingress_iface": "esp1",
                            }],
                        },
                        {
                            "id": "rule-1002",
                            "port": 1002,
                            "protocol": "both",
                            "active_priority": 1,
                            "destinations": [{
                                "priority": 1, "type": "nftables_dsr_direct",
                                "target": "10.250.51.2", "port": 24444,
                                "spoof_ip": "198.51.100.25", "ingress_iface": "esp1",
                                "exit_target": "203.0.113.50", "exit_port": 1002,
                            }],
                        },
                        {
                            "id": "rule-1003",
                            "port": 1003,
                            "protocol": "both",
                            "active_priority": 1,
                            "destinations": [{
                                "priority": 1, "type": "nftables_dsr_direct",
                                "target": "10.250.51.2", "port": 24445,
                                "spoof_ip": "198.51.100.25", "ingress_iface": "esp1",
                                "exit_target": "203.0.113.51", "exit_port": 8443,
                            }],
                        },
                    ],
                }, f)

            captured_out = {}
            def fake_apply_out(dnat_rules, **kwargs):
                captured_out["ruleset"] = generate_nftables_ruleset(
                    dnat_rules,
                    rule_ports=kwargs.get("rule_ports"),
                    enable_ipv6=False,
                    rule_ranges=kwargs.get("rule_ranges"),
                    custom_oifs=kwargs.get("custom_oifs"),
                    raw_rules=kwargs.get("raw_rules"),
                    dsr_mss_rules=kwargs.get("dsr_mss_rules"),
                    has_untracked=kwargs.get("has_untracked", False),
                    input_rules=kwargs.get("input_rules"),
                    raw_output_rules=kwargs.get("raw_output_rules"),
                    route_output_rules=kwargs.get("route_output_rules"),
                    raw_postrouting_rules=kwargs.get("raw_postrouting_rules"),
                    extra_forward_rules=kwargs.get("extra_forward_rules"),
                )
                return True, None, captured_out["ruleset"]

            ha_out = []
            eng_out = XForwarderEngine(config_path=cfg_out, state_file_path=state_out)
            with patch("core.engine._supports_ip_transparent", return_value=True), \
                 patch("core.engine.apply_nftables", side_effect=fake_apply_out), \
                 patch("core.engine.apply_haproxy", side_effect=lambda ha, **kw: ha_out.extend(ha) or (True, None)), \
                 patch("core.engine.apply_nginx", return_value=(True, None)):
                ok_o, errs_o = eng_out.sync_firewall_and_proxies()
            self.assertTrue(ok_o, errs_o)
            rs_o = captured_out["ruleset"]
            # Local UDP protection & counters on Outside
            self.assertIn('ip daddr 10.250.51.2 udp dport 1000 iifname != "esp1" drop', rs_o)
            self.assertIn('iifname "esp1" ip daddr 10.250.51.2 udp dport 1000 counter name cnt_in_1000', rs_o)
            self.assertIn('oifname "esp1" ip saddr 10.250.51.2 udp sport 1000 counter name cnt_out_1000', rs_o)
            # 3rd-hop UDP DNAT + counters alongside HAProxy TCP listener (no duplicate forward rule when exit_port == client_p)
            self.assertIn('iifname "esp1" ip daddr 10.250.51.2 udp dport 24444 dnat to 203.0.113.50:1002', rs_o)
            self.assertNotIn('ip daddr 203.0.113.50 udp dport 1002 counter name cnt_in_1002', rs_o)
            self.assertIn('iifname "esp1" ip daddr 10.250.51.2 udp dport 24445 dnat to 203.0.113.51:8443', rs_o)
            self.assertIn('iifname "esp1" ip daddr 203.0.113.51 udp dport 8443 counter name cnt_in_1003', rs_o)
            self.assertIn('oifname "esp1" ip saddr 203.0.113.51 udp sport 8443 counter name cnt_out_1003', rs_o)
            self.assertIn("listen dsr_exit_1002_24444", "\n".join(ha_out))
            self.assertIn("listen dsr_exit_1003_24445", "\n".join(ha_out))

    def test_dsr_direct_third_hop_both_udp_and_l4_reason_preservation(self):
        """
        1. Hybrid TCP+UDP ('both') 3rd-hop DSR Direct carrying UDP-only services (e.g. WireGuard) relies on
           ICMP + blackhole checks and stays healthy when ICMP is clean even if TCP exit_port is closed (idle or busy).
        2. Dead ICMP still fails 'both' mode immediately.
        3. TCP-only ('tcp') 3rd-hop DSR Direct runs L4 TCP probe, fails on refusal, and preserves exact l4_fail_reason.
        """
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "schema_version": 3,
                    "wan_interface": "eth0",
                    "rules": [{
                        "id": "rule-1000",
                        "port": 1000,
                        "protocol": "both",
                        "active_priority": 1,
                        "destinations": [{
                            "priority": 1,
                            "type": "nftables_dsr_direct",
                            "target": "10.250.51.2",
                            "port": 1000,
                            "spoof_ip": "198.51.100.99",
                            "ingress_iface": "esp1",
                            "exit_target": "203.0.113.50",
                            "exit_port": 1000,
                            "enabled": True,
                        }],
                    }],
                }, f)

            probe_cache = {
                "203.0.113.50": {
                    "healthy": True, "packets_sent": 10, "packets_received": 10,
                    "packet_loss": 0.0, "latency_ms": 18.5, "jitter_ms": 0.4,
                }
            }

            # 1. Idle or active WireGuard on 'both' must stay healthy without probing TCP exit_port
            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            with patch.object(eng, "_validate_probe_route", return_value=(True, None, "")), \
                 patch.object(eng, "_check_l4_port_cached", return_value={"healthy": False, "reason": "TCP port 1000 connection failed: Connection refused"}) as mock_l4_both:
                eng.evaluate_rule(eng.config["rules"][0], probe_cache=probe_cache)
            mock_l4_both.assert_not_called()
            stat_ok = eng.runtime_state["rules_state"]["rule-1000"]["dest_stats"]["prio_1"]
            self.assertEqual(stat_ok["status"], "healthy")
            self.assertEqual(stat_ok["packet_loss"], 0.0)

            # 2. Dead ICMP on 'both' must still fail immediately
            dead_cache = {
                "203.0.113.50": {
                    "healthy": False, "packets_sent": 10, "packets_received": 0,
                    "packet_loss": 100.0, "latency_ms": None, "jitter_ms": 0.0,
                }
            }
            eng_dead = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            with patch.object(eng_dead, "_validate_probe_route", return_value=(True, None, "")), \
                 patch.object(eng_dead, "_fast_confirm_burst", return_value={"all_failed": True, "successes": 0, "packet_loss": 100}):
                eng_dead.evaluate_rule(eng_dead.config["rules"][0], probe_cache=dead_cache)
            self.assertEqual(eng_dead.runtime_state["rules_state"]["rule-1000"]["dest_stats"]["prio_1"]["status"], "failed")

            # 3. TCP-only rule runs L4 TCP check, marks failed on refusal, and preserves exact reason
            tcp_rule = json.loads(json.dumps(eng.config["rules"][0]))
            tcp_rule["protocol"] = "tcp"
            eng_tcp = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            with patch.object(eng_tcp, "_validate_probe_route", return_value=(True, None, "")), \
                 patch.object(eng_tcp, "_check_l4_port_cached", return_value={"healthy": False, "reason": "TCP port 1000 connection failed: Connection refused"}) as mock_l4_tcp:
                eng_tcp.evaluate_rule(tcp_rule, probe_cache=probe_cache)
            mock_l4_tcp.assert_called_once_with("203.0.113.50", 1000, iface=None)
            stat_tcp = eng_tcp.runtime_state["rules_state"]["rule-1000"]["dest_stats"]["prio_1"]
            self.assertEqual(stat_tcp["status"], "failed")
            self.assertEqual(stat_tcp["packet_loss"], 100.0)
            self.assertEqual(stat_tcp["reason"], "TCP port 1000 connection failed: Connection refused")

            # 4. Traffic blackhole on 'both' 3rd-hop DSR Direct still triggers failure and preserves bh_reason
            eng_bh = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            mock_tc_bh = MagicMock()
            mock_tc_bh.check_traffic_blackhole.return_value = (True, "Traffic blackhole on port 1000: 30000 bytes RX, 0 bytes TX across 2 cycles")
            eng_bh._traffic_collector = mock_tc_bh
            with patch.object(eng_bh, "_validate_probe_route", return_value=(True, None, "")):
                eng_bh.evaluate_rule(eng_bh.config["rules"][0], probe_cache=probe_cache)
            stat_bh = eng_bh.runtime_state["rules_state"]["rule-1000"]["dest_stats"]["prio_1"]
            self.assertEqual(stat_bh["status"], "failed")
            self.assertEqual(stat_bh["packet_loss"], 100.0)
            self.assertIn("Traffic blackhole on port 1000", stat_bh["reason"])

    def test_dsr_ct_sync_helpers_and_lifecycle(self):
        from core.dsr_ct_sync import (
            DSR_CT_SYNC_MARK,
            build_systemd_unit,
            ensure_dsr_ct_sync,
            write_dsr_ports_file,
        )

        with tempfile.TemporaryDirectory() as tmp:
            ports_file = os.path.join(tmp, "dsr_synack_ports.txt")
            changed1 = write_dsr_ports_file([9111, 22, 2053, 443, 9111], ports_path=ports_file, exclude_ports={22, 2053})
            self.assertTrue(changed1)
            with open(ports_file, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "443\n9111\n")

            # Idempotent second write returns False
            changed2 = write_dsr_ports_file([443, 9111], ports_path=ports_file, exclude_ports={22, 2053})
            self.assertFalse(changed2)

            # Multi-IP (iran_ip, port) bindings + invalid IP/port filtering
            changed_multi = write_dsr_ports_file(
                [("198.51.100.25", 9111), ("bad-ip", 9112), ("198.51.100.26", 443), ("198.51.100.25", 22)],
                ports_path=ports_file,
                exclude_ports={22, 2053},
            )
            self.assertTrue(changed_multi)
            with open(ports_file, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "198.51.100.26 443\n198.51.100.25 9111\n")

            # Strict input validation on build_systemd_unit
            with self.assertRaises(ValueError):
                build_systemd_unit("eth0; rm -rf /", "198.51.100.25")
            with self.assertRaises(ValueError):
                build_systemd_unit("eth0", "198.51.100.25", mark="0x4273\nUser=nobody")
            with self.assertRaises(ValueError):
                build_systemd_unit("eth0", "not-an-ip")

            with self.assertRaises(ValueError):
                build_systemd_unit("eth0", "198.51.100.25", idle_sec=10)

            unit_txt = build_systemd_unit("eth0", "", ports_path=ports_file, mark=DSR_CT_SYNC_MARK)
            self.assertIn("--iface eth0", unit_txt)
            self.assertNotIn("--ip ", unit_txt)
            self.assertIn(f"--ports-file {ports_file}", unit_txt)
            self.assertIn(f"--mark {DSR_CT_SYNC_MARK}", unit_txt)
            self.assertIn("--idle-sec 180", unit_txt)
            self.assertIn("MemoryMax=128M", unit_txt)
            self.assertIn("CPUQuota=15%", unit_txt)

            # Empty bindings triggers clean stop
            with patch("core.dsr_ct_sync.stop_dsr_ct_sync") as mock_stop:
                ok_empty, err_empty = ensure_dsr_ct_sync("eth0", bindings=[], web_port=2053)
                self.assertTrue(ok_empty)
                self.assertIsNone(err_empty)
                mock_stop.assert_called_once()

            # Mocked Linux compile + unit install + restart with multi-IP bindings
            src_c = os.path.join(tmp, "dsr_ct_sync.c")
            with open(src_c, "w", encoding="utf-8") as f:
                f.write("int main(void) { return 0; }\n")
            bin_p = os.path.join(tmp, "xfwd_dsr_ct_sync")
            sha_p = os.path.join(tmp, "xfwd_dsr_ct_sync.sha256")
            unit_p = os.path.join(tmp, "xfwd-dsr-ct-sync.service")

            cmds = []
            def fake_subproc_run(cmd, **kwargs):
                cmds.append(cmd)
                if cmd[0] == "/usr/bin/gcc":
                    out_idx = cmd.index("-o") + 1
                    with open(cmd[out_idx], "wb") as bf:
                        bf.write(b"ELF")
                res = MagicMock()
                res.returncode = 0
                res.stdout = ""
                res.stderr = ""
                return res

            def fake_which(name):
                if name == "systemctl":
                    return "/bin/systemctl"
                if name == "gcc":
                    return "/usr/bin/gcc"
                if name == "nft":
                    return "/sbin/nft"
                return None

            with patch("core.dsr_ct_sync.sys.platform", "linux"), \
                 patch("core.dsr_ct_sync.shutil.which", side_effect=fake_which), \
                 patch("core.dsr_ct_sync.subprocess.run", side_effect=fake_subproc_run):
                ok_lin, err_lin = ensure_dsr_ct_sync(
                    "eth0",
                    bindings=[("198.51.100.25", 443), ("198.51.100.26", 9111)],
                    web_port=2053,
                    src_path=src_c,
                    bin_path=bin_p,
                    sha_path=sha_p,
                    ports_path=ports_file,
                    unit_path=unit_p,
                )
            self.assertTrue(ok_lin, err_lin)
            self.assertTrue(os.path.isfile(bin_p))
            self.assertTrue(os.path.isfile(sha_p))
            self.assertTrue(os.path.isfile(unit_p))
            with open(ports_file, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "198.51.100.25 443\n198.51.100.26 9111\n")
            self.assertTrue(any(c[:2] == ["/bin/systemctl", "restart"] for c in cmds))

            # Migration normalization guarantees opt-in False default & bounded 180s idle timeout
            from core.config_manager import migrate_and_normalize_config
            migrated, _ = migrate_and_normalize_config({})
            self.assertFalse(migrated["dsr_ct_sync_enabled"])
            self.assertEqual(migrated["dsr_ct_sync_idle_seconds"], 180)

            # Live telemetry snapshot reader validates freshness & fields for Active Sockets toggle
            import time
            from core.system_info import _read_dsr_ct_sync_stats, get_system_stats
            stats_p = os.path.join(tmp, "dsr_ct_sync_stats.json")
            fresh_payload = {
                "tracked_synack": 51516,
                "synced_on_rst": 22306,
                "synced_on_fin": 1439,
                "synced_on_idle": 0,
                "active_slots": 21492,
                "dropped_full": 3,
                "rx_drops": 1,
                "tx_err": 0,
                "idle_sec": 180,
                "ts": int(time.time()),
            }
            with open(stats_p, "w", encoding="utf-8") as f:
                json.dump(fresh_payload, f)
            fresh = _read_dsr_ct_sync_stats(stats_p)
            self.assertTrue(fresh["active"])
            self.assertEqual(fresh["tracked_synack"], 51516)
            self.assertEqual(fresh["synced_on_rst"], 22306)
            self.assertEqual(fresh["synced_on_fin"], 1439)
            self.assertEqual(fresh["active_slots"], 21492)
            self.assertEqual(fresh["dropped_full"], 3)
            self.assertEqual(fresh["rx_drops"], 1)
            self.assertEqual(fresh["idle_sec"], 180)

            stale_payload = dict(fresh_payload, ts=int(time.time()) - 120)
            with open(stats_p, "w", encoding="utf-8") as f:
                json.dump(stale_payload, f)
            stale = _read_dsr_ct_sync_stats(stats_p)
            self.assertFalse(stale["active"])
            self.assertIn("dsr_ct_sync", get_system_stats())

            # Verify TPACKET_V3 ring, activity/ack_seq tracking, dual-RST sync_close & PACKET_HOST guard
            c_src_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "core", "dsr_ct_sync.c")
            with open(c_src_path, "r", encoding="utf-8") as cf:
                c_src = cf.read()
            self.assertIn("TPACKET_V3", c_src)
            self.assertIn("PACKET_RX_RING", c_src)
            self.assertIn("cli_ack", c_src)
            self.assertIn("stat_dropped_full", c_src)
            self.assertIn("stat_rx_drops", c_src)
            self.assertIn("sync_close", c_src)
            self.assertIn("isn_next", c_src)
            self.assertIn("peer_ack", c_src)
            self.assertIn("PACKET_HOST", c_src)

            # Verify xforwarder.sh pre-installs gcc & prebuilds dsr_ct_sync binary on both install & update
            sh_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "xforwarder.sh")
            with open(sh_path, "r", encoding="utf-8") as shf:
                sh_src = shf.read()
            self.assertIn("prebuild_dsr_ct_sync()", sh_src)
            self.assertGreaterEqual(sh_src.count("prebuild_dsr_ct_sync"), 3)
            self.assertIn("pkgs+=(gcc)", sh_src)
            self.assertIn("pkgs+=(libc6-dev)", sh_src)


class TestDsrMultiPanelOverlapExemption(unittest.TestCase):

    @staticmethod
    def _make_relay_rule(port_spec, ingress_iface, spoof_ip, target, rule_id=None, dest_type="nftables_dsr_relay"):
        rule = {
            "protocol": "udp",
            "enabled": True,
            "active_priority": 1,
            "destinations": [{
                "priority": 1,
                "type": dest_type,
                "target": target,
                "spoof_ip": spoof_ip,
                "enabled": True,
            }],
        }
        if "-" in str(port_spec):
            sp = int(str(port_spec).split("-", 1)[0])
            rule["port"] = sp
            rule["port_range"] = str(port_spec)
            rule["destinations"][0]["port"] = sp
            rule["destinations"][0]["port_range"] = str(port_spec)
        else:
            sp = int(port_spec)
            rule["port"] = sp
            rule["destinations"][0]["port"] = sp
        if ingress_iface:
            rule["destinations"][0]["ingress_iface"] = ingress_iface
        if dest_type == "nftables_dsr_relay":
            rule["destinations"][0]["snat_ip"] = "198.51.100.50"
        if rule_id:
            rule["id"] = rule_id
        return rule

    def test_rules_ports_overlap_disjoint_ingress_iface(self):
        r1 = self._make_relay_rule("10000-65535", "bpftun1", "203.0.113.1", "192.0.2.1")
        r2 = self._make_relay_rule("10000-65535", "bpftun2", "203.0.113.2", "192.0.2.2")
        same_if = self._make_relay_rule("10000-65535", "bpftun1", "203.0.113.3", "192.0.2.3")
        wildcard = self._make_relay_rule("10000-65535", "", "203.0.113.4", "192.0.2.4")
        std_nft = {
            "port": 10000, "port_range": "10000-65535", "protocol": "udp",
            "destinations": [{"priority": 1, "type": "nftables", "target": "192.0.2.5", "port": 10000, "port_range": "10000-65535", "enabled": True}],
        }
        std_hap = {
            "port": 10500, "protocol": "tcp",
            "destinations": [{"priority": 1, "type": "haproxy", "target": "192.0.2.6", "port": 10500, "enabled": True}],
        }
        std_dsr_ir = {
            "port": 10000, "port_range": "10000-65535", "protocol": "udp",
            "destinations": [{"priority": 1, "type": "nftables_dsr", "target": "10.92.1.2", "port": 10000, "port_range": "10000-65535", "tunnel_iface": "bpftun1", "enabled": True}],
        }

        self.assertFalse(rules_ports_overlap(r1, r2))
        self.assertTrue(rules_ports_overlap(r1, same_if))
        self.assertTrue(rules_ports_overlap(r1, wildcard))
        self.assertTrue(rules_ports_overlap(r1, std_nft))
        self.assertTrue(rules_ports_overlap(r1, std_hap))
        self.assertTrue(rules_ports_overlap(r1, std_dsr_ir))

    def test_multi_panel_api_import_and_migration_rule_ids(self):
        r1 = self._make_relay_rule("10000-65535", "bpftun1", "203.0.113.1", "192.0.2.1")
        r2 = self._make_relay_rule("10000-65535", "bpftun2", "203.0.113.2", "192.0.2.2")
        r_dup = self._make_relay_rule("10000-65535", "bpftun1", "203.0.113.3", "192.0.2.3")

        # migrate_and_normalize_config assigns distinct auto IDs when IDs omitted
        mig_cfg, _ = migrate_and_normalize_config({
            "schema_version": 3,
            "wan_interface": "eth0",
            "rules": [json.loads(json.dumps(r1)), json.loads(json.dumps(r2))],
        })
        self.assertEqual([r["id"] for r in mig_cfg["rules"]], ["rule-10000-65535", "rule-10000-65535-2"])

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"schema_version": 3, "wan_interface": "eth0", "web": {"port": 2053}, "rules": []}, f)

            # import_config_data accepts two disjoint relay rules and disambiguates IDs
            with patch("core.config_manager.get_config_path", return_value=cfg_path):
                ok_imp, err_imp, info = import_config_data(json.dumps([r1, r2]), mode="replace")
                self.assertTrue(ok_imp, err_imp)
                self.assertEqual(info["count"], 2)
            with open(cfg_path, "r", encoding="utf-8") as f:
                imp_cfg = json.load(f)
            self.assertEqual([r["id"] for r in imp_cfg["rules"]], ["rule-10000-65535", "rule-10000-65535-2"])

            # POST /api/rules (_save_rule_payload create_only=True) allows disjoint ingress_iface and blocks same ingress_iface
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"schema_version": 3, "wan_interface": "eth0", "web": {"port": 2053}, "rules": []}, f)
            from core import web_server
            sent = []
            handler = web_server.XForwarderWebHandler.__new__(web_server.XForwarderWebHandler)
            handler.send_json = lambda obj, status=200: sent.append((status, obj))

            def _load_tmp():
                with open(cfg_path, encoding="utf-8") as fp:
                    return json.load(fp)

            def _save_tmp(cfg):
                with open(cfg_path, "w", encoding="utf-8") as fp:
                    json.dump(cfg, fp)
                return True

            with patch.object(web_server, "load_config", side_effect=_load_tmp), \
                 patch.object(web_server, "save_config", side_effect=_save_tmp), \
                 patch.object(web_server, "is_port_in_use_by_external_service", return_value=False), \
                 patch.object(web_server, "sync_rules_and_notify", return_value=(True, [])):
                handler._save_rule_payload(r1, create_only=True)
                self.assertIn(sent[-1][0], (200, 201))
                handler._save_rule_payload(r2, create_only=True)
                self.assertIn(sent[-1][0], (200, 201))
                handler._save_rule_payload(r_dup, create_only=True)
                self.assertEqual(sent[-1][0], 409)

            saved_rules = _load_tmp()["rules"]
            self.assertEqual([r["id"] for r in saved_rules], ["rule-10000-65535", "rule-10000-65535-2"])

    def test_multi_panel_nftables_generation_and_ui_scope(self):
        r1 = self._make_relay_rule("10000-65535", "bpftun1", "203.0.113.1", "192.0.2.1", rule_id="rule-10000-65535")
        r2 = self._make_relay_rule("10000-65535", "bpftun2", "203.0.113.2", "192.0.2.2", rule_id="rule-10000-65535-2")

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            cfg = {"schema_version": 3, "wan_interface": "eth0", "web": {"port": 2053}, "rules": [r1, r2]}
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)

            captured = {}

            def fake_apply_nft(dnat_rules, **kwargs):
                captured["ruleset"] = generate_nftables_ruleset(
                    dnat_rules,
                    rule_ports=kwargs.get("rule_ports"),
                    enable_ipv6=False,
                    rule_ranges=kwargs.get("rule_ranges"),
                    custom_oifs=kwargs.get("custom_oifs"),
                    raw_rules=kwargs.get("raw_rules"),
                    snat_rules=kwargs.get("snat_rules"),
                    dsr_mss_rules=kwargs.get("dsr_mss_rules"),
                    has_untracked=kwargs.get("has_untracked", False),
                )
                return True, None, captured["ruleset"]

            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            with patch("core.engine.apply_nftables", side_effect=fake_apply_nft), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)), \
                 patch("core.engine.apply_nginx", return_value=(True, None)):
                ok, errs = eng.sync_firewall_and_proxies()

            self.assertTrue(ok, f"Sync failed: {errs}")
            rs = captured["ruleset"]
            self.assertEqual(rs.count("counter cnt_in_10000_65535 {"), 1)
            self.assertEqual(rs.count("counter cnt_out_10000_65535 {"), 1)
            self.assertIn('iifname "bpftun1" udp dport 10000-65535 ip daddr set 203.0.113.1', rs)
            self.assertIn('iifname "bpftun2" udp dport 10000-65535 ip daddr set 203.0.113.2', rs)
            self.assertIn('iifname "bpftun1" ip daddr 203.0.113.1 udp dport 10000-65535 dnat to 192.0.2.1', rs)
            self.assertIn('iifname "bpftun2" ip daddr 203.0.113.2 udp dport 10000-65535 dnat to 192.0.2.2', rs)

        modal_js_path = os.path.join(REPO_ROOT, "web", "js", "modules", "rule_modal.js")
        with open(modal_js_path, "r", encoding="utf-8") as mf:
            modal_js = mf.read()
        self.assertIn("getDsrIngressScope", modal_js)
        self.assertIn("getLiveModalConflictDestinations", modal_js)
        self.assertGreaterEqual(modal_js.count("refreshInboundPortConflictAlert()"), 5)

    def test_import_merge_preserves_disjoint_and_replaces_same_ingress_iface(self):
        r1 = self._make_relay_rule("10000-65535", "bpftun1", "203.0.113.1", "192.0.2.1", rule_id="rule-10000-65535")
        r2_no_id = self._make_relay_rule("10000-65535", "bpftun2", "203.0.113.2", "192.0.2.2")
        r_8080 = {
            "port": 8080, "protocol": "tcp",
            "destinations": [{"priority": 1, "type": "haproxy", "target": "2001:db8::80", "port": 8080, "enabled": True}],
        }
        r1_updated_no_id = self._make_relay_rule("10000-65535", "bpftun1", "203.0.113.1", "192.0.2.99")

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"schema_version": 3, "wan_interface": "eth0", "web": {"port": 2053}, "rules": [r1]}, f)

            with patch("core.config_manager.get_config_path", return_value=cfg_path):
                # Merge r2 (disjoint bpftun2, no id) -> keeps r1 AND appends r2 with -2 suffix
                ok1, err1, info1 = import_config_data(json.dumps([r2_no_id]), mode="merge")
                self.assertTrue(ok1, err1)
                self.assertEqual(info1["count"], 2)

                # Merge unrelated port 8080 -> must NOT collapse r1 or r2 sharing 10000-65535
                ok2, err2, info2 = import_config_data(json.dumps([r_8080]), mode="merge")
                self.assertTrue(ok2, err2)
                self.assertEqual(info2["count"], 3)

                # Merge updated bpftun1 rule -> replaces bpftun1 while preserving bpftun2 and 8080
                ok3, err3, info3 = import_config_data(json.dumps([r1_updated_no_id]), mode="merge")
                self.assertTrue(ok3, err3)
                self.assertEqual(info3["count"], 3)

            with open(cfg_path, "r", encoding="utf-8") as f:
                final_rules = json.load(f)["rules"]
            ids = [r["id"] for r in final_rules]
            self.assertEqual(len(ids), len(set(ids)))
            bpftun1_rule = next(r for r in final_rules if r["destinations"][0].get("ingress_iface") == "bpftun1")
            bpftun2_rule = next(r for r in final_rules if r["destinations"][0].get("ingress_iface") == "bpftun2")
            self.assertEqual(bpftun1_rule["destinations"][0]["target"], "192.0.2.99")
            self.assertEqual(bpftun2_rule["destinations"][0]["target"], "192.0.2.2")

    def test_bulk_edit_rejects_colliding_ingress_iface(self):
        r1 = self._make_relay_rule("10000-65535", "bpftun1", "203.0.113.1", "192.0.2.1", rule_id="rule-10000-65535")
        r2 = self._make_relay_rule("10000-65535", "bpftun2", "203.0.113.2", "192.0.2.2", rule_id="rule-10000-65535-2")
        cfg = {"schema_version": 3, "wan_interface": "eth0", "web": {"port": 2053}, "rules": [r1, r2]}

        # Strict bulk edit changing r2 ingress_iface to bpftun1 must fail with 409 overlap
        ok_s, st_s, res_s = apply_bulk_rules_patch(cfg, {
            "rule_ids": ["rule-10000-65535-2"],
            "conflict_policy": "strict",
            "match": {"mode": "all_paths"},
            "dest_patch": {"ingress_iface": "bpftun1"},
        }, dry_run=False)
        self.assertFalse(ok_s)
        self.assertEqual(st_s, 409)
        self.assertIn("overlaps", res_s.get("error", "").lower())

        # Both [bpftun2, bpftun3] bulk-edited to bpftun1 with skip_incompatible -> one applied, one skipped
        r_a = self._make_relay_rule("10000-65535", "bpftun2", "203.0.113.2", "192.0.2.2", rule_id="rule-10000-65535")
        r_b = self._make_relay_rule("10000-65535", "bpftun3", "203.0.113.3", "192.0.2.3", rule_id="rule-10000-65535-2")
        cfg2 = {"schema_version": 3, "wan_interface": "eth0", "web": {"port": 2053}, "rules": [r_a, r_b]}
        ok_k, st_k, res_k = apply_bulk_rules_patch(cfg2, {
            "rule_ids": ["rule-10000-65535", "rule-10000-65535-2"],
            "conflict_policy": "skip_incompatible",
            "match": {"mode": "all_paths"},
            "dest_patch": {"ingress_iface": "bpftun1"},
        }, dry_run=False)
        self.assertTrue(ok_k)
        self.assertEqual(st_k, 200)
        ifaces_after = [r["destinations"][0]["ingress_iface"] for r in cfg2["rules"]]
        self.assertEqual(len(set(ifaces_after)), 2)

    def test_mixed_and_malformed_destinations_overlap_edge_cases(self):
        r_valid = self._make_relay_rule("10000-65535", "bpftun1", "203.0.113.1", "192.0.2.1")
        r_malformed = {"port": 10000, "port_range": "10000-65535", "destinations": "invalid"}
        r_empty = {"port": 10000, "port_range": "10000-65535", "destinations": []}
        r_mixed_active = {
            "port": 10000, "port_range": "10000-65535", "protocol": "both",
            "destinations": [
                {"priority": 1, "type": "nftables_dsr_relay", "target": "192.0.2.2", "spoof_ip": "203.0.113.2", "ingress_iface": "bpftun2", "enabled": True},
                {"priority": 2, "type": "nftables", "target": "192.0.2.3", "port_range": "10000-65535", "enabled": True},
            ],
        }
        r_disabled_fallback = {
            "port": 10000, "port_range": "10000-65535", "protocol": "both",
            "destinations": [
                {"priority": 1, "type": "nftables_dsr_relay", "target": "192.0.2.2", "spoof_ip": "203.0.113.2", "ingress_iface": "bpftun2", "enabled": True},
                {"priority": 2, "type": "nftables", "target": "192.0.2.3", "port_range": "10000-65535", "enabled": False},
            ],
        }
        self.assertTrue(rules_ports_overlap(r_valid, r_malformed))
        self.assertTrue(rules_ports_overlap(r_valid, r_empty))
        self.assertTrue(rules_ports_overlap(r_valid, r_mixed_active))
        self.assertFalse(rules_ports_overlap(r_valid, r_disabled_fallback))


class TestDSRExitKernelTC(unittest.TestCase):
    def _make_direct_rule(self, port, target_port=None, exit_target="198.51.100.50", exit_port=None,
                          engine="kernel_tc", proxy_protocol=False, proto="tcp", ingress_iface="bpftun4",
                          tunnel_ip="10.92.4.2", spoof_ip="109.122.251.102"):
        dest = {
            "priority": 1,
            "type": "nftables_dsr_direct",
            "target": tunnel_ip,
            "port": target_port if target_port is not None else port,
            "spoof_ip": spoof_ip,
            "ingress_iface": ingress_iface,
            "exit_target": exit_target,
            "exit_port": exit_port if exit_port is not None else port,
            "proxy_protocol": proxy_protocol,
            "dsr_exit_engine": engine,
        }
        return {
            "id": f"rule-{port}",
            "port": port,
            "protocol": proto,
            "active_priority": 1,
            "destinations": [dest],
        }

    def test_config_migration_validation_and_bulk_edit_dsr_exit_engine(self):
        cfg = {
            "schema_version": 3,
            "rules": [
                self._make_direct_rule(443, engine="kernel_tc"),
                {
                    "id": "rule-8443",
                    "port": 8443,
                    "protocol": "tcp",
                    "destinations": [{"priority": 1, "type": "haproxy", "target": "2001:db8::1", "dsr_exit_engine": "kernel_tc"}],
                },
            ],
        }
        norm1, _ = migrate_and_normalize_config(cfg)
        self.assertEqual(norm1["default_dsr_exit_engine"], "haproxy")
        self.assertEqual(norm1["rules"][0]["destinations"][0]["dsr_exit_engine"], "kernel_tc")
        self.assertNotIn("dsr_exit_engine", norm1["rules"][1]["destinations"][0])

        _, modified2 = migrate_and_normalize_config(norm1)
        self.assertFalse(modified2)

        bad_rule = self._make_direct_rule(9443, engine="invalid_eng")
        ok_bad, err_bad = validate_rule(bad_rule)
        self.assertFalse(ok_bad)
        self.assertIn("dsr_exit_engine", err_bad)

        ok_b, st_b, _ = apply_bulk_rules_patch(norm1, {
            "rule_ids": ["rule-443"],
            "match": {"mode": "all_paths"},
            "dest_patch": {"dsr_exit_engine": "haproxy"},
        }, dry_run=False)
        self.assertTrue(ok_b)
        self.assertEqual(st_b, 200)
        self.assertEqual(norm1["rules"][0]["destinations"][0]["dsr_exit_engine"], "haproxy")

    def test_engine_generates_pure_kernel_tc_and_mixed_canary_rulesets(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            cfg = {
                "schema_version": 3,
                "wan_interface": "eth0",
                "default_dsr_exit_engine": "haproxy",
                "rules": [
                    self._make_direct_rule(443, engine="kernel_tc"),
                    self._make_direct_rule(8443, exit_port=9443, engine="kernel_tc"),
                ],
            }
            open(cfg_path, "w", encoding="utf-8").write(json.dumps(cfg))
            captured = {}

            def fake_apply_nft(dnat_rules, **kwargs):
                captured["kwargs"] = kwargs
                captured["dnat"] = dnat_rules
                captured["ruleset"] = generate_nftables_ruleset(
                    dnat_rules,
                    rule_ports=kwargs.get("rule_ports"),
                    enable_ipv6=False,
                    rule_ranges=kwargs.get("rule_ranges"),
                    custom_oifs=kwargs.get("custom_oifs"),
                    raw_rules=kwargs.get("raw_rules"),
                    snat_rules=kwargs.get("snat_rules"),
                    dsr_mss_rules=kwargs.get("dsr_mss_rules"),
                    has_untracked=kwargs.get("has_untracked", False),
                    input_rules=kwargs.get("input_rules"),
                    raw_output_rules=kwargs.get("raw_output_rules"),
                    route_output_rules=kwargs.get("route_output_rules"),
                    raw_postrouting_rules=kwargs.get("raw_postrouting_rules"),
                    extra_forward_rules=kwargs.get("extra_forward_rules"),
                    mangle_prerouting_rules=kwargs.get("mangle_prerouting_rules"),
                )
                return True, None, captured["ruleset"]

            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            with patch("core.engine.ensure_dsr_exit_tc", return_value=(True, None)) as mock_tc, \
                 patch("core.engine.apply_nftables", side_effect=fake_apply_nft), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)) as mock_ha, \
                 patch("core.engine.apply_nginx", return_value=(True, None)), \
                 patch.object(eng, "_detect_wan_ip", return_value="143.246.202.211"):
                ok, errs = eng.sync_firewall_and_proxies()

            self.assertTrue(ok, errs)
            mock_tc.assert_called_once()
            self.assertEqual(mock_ha.call_args[0][0], [])  # No HAProxy listeners in 100% kernel_tc mode
            rs = captured["ruleset"]
            self.assertNotIn("notrack", rs)
            self.assertNotIn("chain raw_output", rs)
            self.assertNotIn("chain dsr_route_output", rs)
            self.assertNotIn("chain dsr_postrouting", rs)
            self.assertIn("chain dsr_ktc_prerouting", rs)
            self.assertIn("ct state new iifname \"bpftun4\" ip daddr 10.92.4.2 tcp dport { 443, 8443 } ct mark set 0x42600001", rs)
            self.assertIn("ct direction reply tcp flags & (syn | ack) == (syn | ack) ct mark 0x42600001 meta mark set ct mark", rs)
            self.assertIn("dnat to 198.51.100.50:443", rs)
            self.assertIn("dnat to 198.51.100.50:9443", rs)
            self.assertIn('oifname "eth0" ip daddr 198.51.100.50 ct status dnat snat to 143.246.202.211', rs)
            self.assertIn('iifname "bpftun4" tcp option maxseg size >', rs)
            self.assertIn('oifname "bpftun4" tcp option maxseg size >', rs)
            # Same-port 443 counted by vmap only (no duplicate extra_forward rule); translated 8443->9443 gets explicit rule
            extra_fwd = "\n".join(captured["kwargs"].get("extra_forward_rules") or [])
            self.assertNotIn("cnt_in_443", extra_fwd)
            self.assertIn("cnt_in_8443", extra_fwd)
            self.assertIn("cnt_out_8443", extra_fwd)

            # Mixed Canary: 443 on kernel_tc, 8443 on haproxy sharing the SAME bpftun4 & 10.92.4.2
            cfg["rules"][1]["destinations"][0]["dsr_exit_engine"] = "haproxy"
            open(cfg_path, "w", encoding="utf-8").write(json.dumps(cfg))
            eng.load_config()
            with patch("core.engine.ensure_dsr_exit_tc", return_value=(True, None)), \
                 patch("core.engine.apply_nftables", side_effect=fake_apply_nft), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)) as mock_ha2, \
                 patch("core.engine.apply_nginx", return_value=(True, None)), \
                 patch.object(eng, "_detect_wan_ip", return_value="143.246.202.211"):
                ok2, errs2 = eng.sync_firewall_and_proxies()
            self.assertTrue(ok2, errs2)
            ha_entries = "\n".join(mock_ha2.call_args[0][0])
            self.assertIn("listen dsr_exit_8443_8443", ha_entries)
            self.assertNotIn("listen dsr_exit_443", ha_entries)
            self.assertIn("chain dsr_ktc_prerouting", captured["ruleset"])
            self.assertIn("chain raw_prerouting", captured["ruleset"])

    def test_auto_fallback_and_rollback_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            cfg = {
                "schema_version": 3,
                "wan_interface": "eth0",
                "rules": [
                    self._make_direct_rule(443, engine="kernel_tc", proxy_protocol=True),
                    self._make_direct_rule(8443, exit_target="2001:db8::50", engine="kernel_tc"),
                ],
            }
            open(cfg_path, "w", encoding="utf-8").write(json.dumps(cfg))
            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            with patch("core.engine.ensure_dsr_exit_tc") as mock_tc, \
                 patch("core.engine.apply_nftables", return_value=(True, None, "")), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)) as mock_ha, \
                 patch("core.engine.apply_nginx", return_value=(True, None)):
                ok, _ = eng.sync_firewall_and_proxies()
            self.assertTrue(ok)
            mock_tc.assert_not_called()
            self.assertEqual(len(mock_ha.call_args[0][0]), 2)

            # Fallback when ensure_dsr_exit_tc returns (False, "clang not found")
            cfg["rules"] = [self._make_direct_rule(443, engine="kernel_tc")]
            open(cfg_path, "w", encoding="utf-8").write(json.dumps(cfg))
            eng.load_config()
            with patch("core.engine.ensure_dsr_exit_tc", return_value=(False, "clang not found")), \
                 patch("core.engine.apply_nftables", return_value=(True, None, "")), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)) as mock_ha2, \
                 patch("core.engine.apply_nginx", return_value=(True, None)):
                eng.sync_firewall_and_proxies()
            self.assertIn("listen dsr_exit_443_443", "\n".join(mock_ha2.call_args[0][0]))
            self.assertEqual(eng.runtime_state.get("dsr_exit_tc_warning"), "clang not found")

            # Rollback from active kernel_tc -> haproxy flushes conntrack and cleans up TC filters
            with patch("core.engine.ensure_dsr_exit_tc", return_value=(True, None)), \
                 patch("core.engine.apply_nftables", return_value=(True, None, "")), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)), \
                 patch("core.engine.apply_nginx", return_value=(True, None)):
                eng.sync_firewall_and_proxies()
            self.assertEqual(eng._last_dsr_ktc_ports, {443})

            cfg["rules"][0]["destinations"][0]["dsr_exit_engine"] = "haproxy"
            open(cfg_path, "w", encoding="utf-8").write(json.dumps(cfg))
            eng.load_config()
            with patch("core.engine.apply_nftables", return_value=(True, None, "")), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)), \
                 patch("core.engine.apply_nginx", return_value=(True, None)), \
                 patch("core.engine.flush_conntrack") as mock_flush, \
                 patch("core.engine.cleanup_dsr_exit_tc") as mock_clean:
                eng.sync_firewall_and_proxies()
            mock_flush.assert_called_once_with(443, proto="tcp")
            mock_clean.assert_called_once()
            self.assertEqual(eng._last_dsr_ktc_ports, set())

    def test_ensure_dsr_sysctl_kernel_tc_conntrack_keys(self):
        from core.firewall import ensure_dsr_sysctl
        with tempfile.TemporaryDirectory() as tmp:
            conf_path = os.path.join(tmp, "99-xforwarder-dsr.conf")
            with patch("core.firewall.sys.platform", "linux"), \
                 patch("core.firewall._find_system_bin", return_value=None):
                ensure_dsr_sysctl({"eth0"}, sysctl_conf_path=conf_path, proc_net_conf_dir=tmp, enable_kernel_tc=True)
            txt = open(conf_path, "r", encoding="utf-8").read()
            self.assertIn("net.netfilter.nf_conntrack_tcp_be_liberal=1", txt)
            self.assertIn("net.netfilter.nf_conntrack_tcp_timeout_established=3600", txt)
            self.assertIn("net.netfilter.nf_conntrack_tcp_timeout_time_wait=30", txt)

    def test_kernel_tc_two_phase_failure_fresh_instance_rollback_and_bulk_export(self):
        from core.config_manager import (
            export_config_data,
            import_config_data,
            apply_bulk_rules_patch,
        )
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            missing_tc_state = os.path.join(tmp, "no_dsr_tc.json")
            r_diff = self._make_direct_rule(443, engine="kernel_tc")
            r_diff["destinations"][0]["port"] = 24443
            cfg = {
                "schema_version": 3,
                "wan_interface": "eth0",
                "default_dsr_exit_engine": "kernel_tc",
                "rules": [r_diff],
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write(json.dumps(cfg))

            # 1) Fresh enable where apply_nftables fails must clean up TC and NOT report active=True
            eng_fail = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            with patch("core.engine.DSR_TC_STATE_PATH", missing_tc_state), \
                 patch("core.engine.ensure_dsr_exit_tc", return_value=(True, None)) as mock_tc, \
                 patch("core.engine.apply_nftables", return_value=(False, "nft fail", "")), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)), \
                 patch("core.engine.apply_nginx", return_value=(True, None)), \
                 patch("core.engine.cleanup_dsr_exit_tc") as mock_clean:
                ok_f, _ = eng_fail.sync_firewall_and_proxies()
            self.assertFalse(ok_f)
            self.assertFalse(mock_tc.call_args.kwargs.get("prune_stale", True))
            mock_clean.assert_called_once()
            self.assertFalse(eng_fail.runtime_state["active_services"]["dsr_exit_tc"])

            # 2) Fallback sets _dsr_ktc_fallback_pending for automatic retry once clang appears
            eng_fb = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            with patch("core.engine.ensure_dsr_exit_tc", return_value=(False, "clang not found")), \
                 patch("core.engine.apply_nftables", return_value=(True, None, "")), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)), \
                 patch("core.engine.apply_nginx", return_value=(True, None)):
                eng_fb.sync_firewall_and_proxies()
            self.assertTrue(eng_fb._dsr_ktc_fallback_pending)

            # 3) Successful sync persists port_pairs [[443, 24443]] so a FRESH engine flushes BOTH on rollback
            with patch("core.engine.ensure_dsr_exit_tc", return_value=(True, None)), \
                 patch("core.engine.prune_dsr_exit_tc_map", return_value=(True, None)) as mock_prune, \
                 patch("core.engine.apply_nftables", return_value=(True, None, "")), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)), \
                 patch("core.engine.apply_nginx", return_value=(True, None)):
                eng_fb.sync_firewall_and_proxies()
            self.assertFalse(eng_fb._dsr_ktc_fallback_pending)
            mock_prune.assert_called_once()
            self.assertEqual(eng_fb.runtime_state["dsr_exit_tc"]["port_pairs"], [[443, 24443]])

            cfg["rules"][0]["destinations"][0]["dsr_exit_engine"] = "haproxy"
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write(json.dumps(cfg))
            eng_fresh = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            self.assertEqual(eng_fresh._last_dsr_ktc_pairs, {(443, 24443)})
            with patch("core.engine.apply_nftables", return_value=(True, None, "")), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)), \
                 patch("core.engine.apply_nginx", return_value=(True, None)), \
                 patch("core.engine.flush_conntrack") as mock_flush, \
                 patch("core.engine.cleanup_dsr_exit_tc") as mock_clean2:
                eng_fresh.sync_firewall_and_proxies()
            flushed_ports = [c.args[0] for c in mock_flush.call_args_list]
            self.assertEqual(flushed_ports, [443, 24443])
            mock_clean2.assert_called_once()

            # 4) bulk_edit switching dsr_exit_engine populates conntrack_flush_ports
            bulk_cfg = {
                "schema_version": 3,
                "default_dsr_exit_engine": "haproxy",
                "rules": [self._make_direct_rule(443, engine="kernel_tc")],
            }
            ok_b, code_b, res_b = apply_bulk_rules_patch(bulk_cfg, {
                "rule_ids": ["rule-443"],
                "match": {"mode": "by_priority", "priority": 1},
                "dest_patch": {"dsr_exit_engine": "haproxy"},
            }, dry_run=False)
            self.assertTrue(ok_b, res_b)
            self.assertEqual(code_b, 200)
            self.assertIn(443, res_b.get("conntrack_flush_ports") or [])

            # 5) export_config_data / import_config_data(mode="replace") preserves default_dsr_exit_engine
            with patch("core.config_manager.load_config", return_value={"schema_version": 3, "default_dsr_exit_engine": "kernel_tc", "rules": []}):
                exp = export_config_data()
            self.assertEqual(exp.get("default_dsr_exit_engine"), "kernel_tc")
            saved_box = {}
            with patch("core.config_manager.load_config", return_value={"schema_version": 3, "default_dsr_exit_engine": "haproxy", "rules": []}), \
                 patch("core.config_manager.save_config", side_effect=lambda c: saved_box.update(c) or True), \
                 patch("core.config_manager.get_config_path", return_value=cfg_path):
                ok_imp, msg_imp, _ = import_config_data(
                    {"default_dsr_exit_engine": "kernel_tc", "rules": [self._make_direct_rule(443, engine="inherit")]},
                    mode="replace",
                )
            self.assertTrue(ok_imp, msg_imp)
            self.assertEqual(saved_box.get("default_dsr_exit_engine"), "kernel_tc")


class TestDSRDirectMultiIngress(unittest.TestCase):
    def _make_multi_rule(self, port=4001, engine="kernel_tc", exit_port=None, proto="tcp", active_priority=1):
        ep = exit_port if exit_port is not None else port
        return {
            "id": f"rule-{port}",
            "port": port,
            "protocol": proto,
            "category": "KINGX",
            "active_priority": active_priority,
            "created_at": 1700000000.0,
            "destinations": [
                {
                    "priority": 1,
                    "type": "nftables_dsr_direct",
                    "target": "10.80.27.2",
                    "port": port,
                    "spoof_ip": "79.175.189.52",
                    "ingress_iface": "gre27",
                    "exit_target": "152.53.154.167",
                    "exit_port": ep,
                    "dsr_exit_engine": engine,
                    "enabled": True,
                },
                {
                    "priority": 2,
                    "type": "nftables_dsr_direct",
                    "target": "10.92.27.2",
                    "port": port,
                    "spoof_ip": "79.175.189.52",
                    "ingress_iface": "bpftun27",
                    "exit_target": "152.53.154.167",
                    "exit_port": ep,
                    "dsr_exit_engine": engine,
                    "enabled": True,
                },
                {
                    "priority": 3,
                    "type": "nftables_dsr_direct",
                    "target": "10.88.27.2",
                    "port": port,
                    "spoof_ip": "79.175.189.52",
                    "ingress_iface": "tcptun27",
                    "exit_target": "152.53.154.167",
                    "exit_port": ep,
                    "dsr_exit_engine": engine,
                    "enabled": True,
                },
            ],
        }

    def _capture_sync(self, cfg, engine_override=None):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)
            captured = {}

            def fake_apply_nft(dnat_rules, **kwargs):
                captured["dnat"] = dnat_rules
                captured["kwargs"] = kwargs
                captured["ruleset"] = generate_nftables_ruleset(
                    dnat_rules,
                    rule_ports=kwargs.get("rule_ports"),
                    enable_ipv6=False,
                    rule_ranges=kwargs.get("rule_ranges"),
                    custom_oifs=kwargs.get("custom_oifs"),
                    raw_rules=kwargs.get("raw_rules"),
                    snat_rules=kwargs.get("snat_rules"),
                    dsr_mss_rules=kwargs.get("dsr_mss_rules"),
                    has_untracked=kwargs.get("has_untracked", False),
                    input_rules=kwargs.get("input_rules"),
                    raw_output_rules=kwargs.get("raw_output_rules"),
                    route_output_rules=kwargs.get("route_output_rules"),
                    raw_postrouting_rules=kwargs.get("raw_postrouting_rules"),
                    extra_forward_rules=kwargs.get("extra_forward_rules"),
                    mangle_prerouting_rules=kwargs.get("mangle_prerouting_rules"),
                )
                return True, None, captured["ruleset"]

            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            tc_ret = engine_override if engine_override is not None else (True, None)
            with patch("core.engine.ensure_dsr_exit_tc", return_value=tc_ret) as mock_tc, \
                 patch("core.engine.prune_dsr_exit_tc_map", return_value=(True, None)) as mock_prune, \
                 patch("core.engine.apply_nftables", side_effect=fake_apply_nft), \
                 patch("core.engine.apply_haproxy", return_value=(True, None)) as mock_ha, \
                 patch("core.engine.apply_nginx", return_value=(True, None)), \
                 patch("core.engine._supports_ip_transparent", return_value=True), \
                 patch.object(eng, "_detect_wan_ip", return_value="206.71.158.25"):
                ok, errs = eng.sync_firewall_and_proxies()
            captured["ok"] = ok
            captured["errs"] = errs
            captured["tc_calls"] = mock_tc.call_args_list
            captured["prune_calls"] = mock_prune.call_args_list
            captured["ha_entries"] = mock_ha.call_args[0][0]
            captured["dsr_exit_tc"] = eng.runtime_state.get("dsr_exit_tc", {})
            return captured

    def test_multi_ingress_kernel_tc_arms_all_three_simultaneously(self):
        cfg = {
            "schema_version": 3,
            "wan_interface": "eth0",
            "default_dsr_exit_engine": "kernel_tc",
            "rules": [self._make_multi_rule(port=4001, engine="kernel_tc", active_priority=1)],
        }
        res = self._capture_sync(cfg)
        self.assertTrue(res["ok"], res["errs"])
        self.assertEqual(res["ha_entries"], [])

        rs = res["ruleset"]
        routes = res["kwargs"]["dsr_direct_routes"]
        self.assertEqual({r["iface"] for r in routes}, {"bpftun27", "gre27", "tcptun27"})
        marks = {r["iface"]: r["fwmark"] for r in routes}
        self.assertEqual(len(set(marks.values())), 3)

        for iface, tun_ip in (("gre27", "10.80.27.2"), ("bpftun27", "10.92.27.2"), ("tcptun27", "10.88.27.2")):
            self.assertIn(f'iifname "{iface}" ip daddr {tun_ip} tcp dport 4001 dnat to 152.53.154.167:4001', rs)
            self.assertIn(f'ip daddr {tun_ip} tcp dport 4001 iifname != "{iface}" drop', rs)
            self.assertIn(f'iifname "{iface}" tcp option maxseg size >', rs)
            self.assertIn(f'oifname "{iface}" tcp option maxseg size >', rs)
            self.assertIn(
                f'ct state new iifname "{iface}" ip daddr {tun_ip} tcp dport 4001 ct mark set {marks[iface]}',
                rs,
            )

        # All 3 tunnel IPs sent to ensure_dsr_exit_tc and prune_dsr_exit_tc_map despite active_priority=1
        self.assertEqual(len(res["tc_calls"]), 1)
        tc_entries = res["tc_calls"][0].args[1]
        self.assertEqual({e["tunnel_ip"] for e in tc_entries}, {"10.80.27.2", "10.92.27.2", "10.88.27.2"})
        prune_entries = res["prune_calls"][0].args[0]
        self.assertEqual({e["tunnel_ip"] for e in prune_entries}, {"10.80.27.2", "10.92.27.2", "10.88.27.2"})

        ktc_rt = res["dsr_exit_tc"]
        self.assertTrue(ktc_rt["active"])
        self.assertEqual(ktc_rt["entry_count"], 3)
        self.assertEqual(ktc_rt["ports"], [4001])
        self.assertEqual(ktc_rt["tunnel_ips"], ["10.80.27.2", "10.88.27.2", "10.92.27.2"])
        self.assertEqual(len(ktc_rt["entries"]), 3)
        self.assertEqual(rs.count("counter cnt_in_4001 { }"), 1)
        self.assertEqual(rs.count("counter cnt_out_4001 { }"), 1)

    def test_multi_ingress_port_translation_and_hybrid_both_no_counter_collision(self):
        cfg = {
            "schema_version": 3,
            "wan_interface": "eth0",
            "default_dsr_exit_engine": "kernel_tc",
            "rules": [self._make_multi_rule(port=4001, engine="kernel_tc", exit_port=5001, proto="both")],
        }
        res = self._capture_sync(cfg)
        self.assertTrue(res["ok"], res["errs"])
        rs = res["ruleset"]
        self.assertEqual(rs.count("counter cnt_in_4001 { }"), 1)
        self.assertEqual(rs.count("counter cnt_out_4001 { }"), 1)
        for iface, tun_ip in (("gre27", "10.80.27.2"), ("bpftun27", "10.92.27.2"), ("tcptun27", "10.88.27.2")):
            self.assertIn(f'iifname "{iface}" ip daddr {tun_ip} tcp dport 4001 dnat to 152.53.154.167:5001', rs)
            self.assertIn(f'iifname "{iface}" ip daddr {tun_ip} udp dport 4001 dnat to 152.53.154.167:5001', rs)

    def test_multi_ingress_haproxy_fallback_distinct_listeners_and_counters(self):
        cfg = {
            "schema_version": 3,
            "wan_interface": "eth0",
            "default_dsr_exit_engine": "kernel_tc",
            "rules": [self._make_multi_rule(port=4001, engine="kernel_tc")],
        }
        res = self._capture_sync(cfg, engine_override=(False, "clang missing"))
        self.assertTrue(res["ok"], res["errs"])
        ha_txt = "\n".join(res["ha_entries"])
        for tun_ip, slug in (("10.80.27.2", "10_80_27_2"), ("10.88.27.2", "10_88_27_2"), ("10.92.27.2", "10_92_27_2")):
            self.assertIn(f"listen dsr_exit_4001_4001_{slug}", ha_txt)
            self.assertIn(f"bind {tun_ip}:4001 transparent", ha_txt)
        rs = res["ruleset"]
        self.assertEqual(rs.count("counter cnt_in_4001 { }"), 1)
        self.assertEqual(rs.count("counter cnt_out_4001 { }"), 1)
        for iface, tun_ip in (("gre27", "10.80.27.2"), ("bpftun27", "10.92.27.2"), ("tcptun27", "10.88.27.2")):
            self.assertIn(f'iifname "{iface}" ip daddr {tun_ip} tcp dport 4001 notrack', rs)
            self.assertIn(f'ip daddr {tun_ip} tcp dport 4001 iifname != "{iface}" drop', rs)
            self.assertIn(f'oifname "eth0" ip saddr {tun_ip} tcp sport 4001', rs)

    def test_validation_overlap_and_intra_rule_conflict_checks(self):
        multi = self._make_multi_rule(port=4001, engine="kernel_tc")
        ok_v, err_v = validate_rule(multi)
        self.assertTrue(ok_v, err_v)
        self.assertIsNone(find_dsr_backend_conflict(multi, []))

        # Disjoint ingress_iface coexists; overlapping legacy single rule conflicts
        other_panel = {
            "id": "rule-4001-other",
            "port": 4001,
            "protocol": "tcp",
            "destinations": [{
                "priority": 1, "type": "nftables_dsr_direct", "target": "10.99.1.2", "port": 4001,
                "spoof_ip": "198.51.100.77", "ingress_iface": "esp99", "enabled": True,
            }],
        }
        legacy_gre = {
            "id": "rule-4001-gre27",
            "port": 4001,
            "protocol": "tcp",
            "destinations": [{
                "priority": 1, "type": "nftables_dsr_direct", "target": "10.80.27.2", "port": 4001,
                "spoof_ip": "79.175.189.52", "ingress_iface": "gre27", "enabled": True,
            }],
        }
        self.assertFalse(rules_ports_overlap(multi, other_panel))
        self.assertTrue(rules_ports_overlap(multi, legacy_gre))

        # Intra-rule duplicate (target, backend_port) must be rejected
        dup_multi = json.loads(json.dumps(multi))
        dup_multi["destinations"][1]["target"] = "10.80.27.2"
        self.assertIsNotNone(find_dsr_backend_conflict(dup_multi, []))

    def test_non_direct_active_dest_keeps_single_active_priority_behavior(self):
        cfg = {
            "schema_version": 3,
            "wan_interface": "eth0",
            "rules": [{
                "id": "rule-4001",
                "port": 4001,
                "protocol": "tcp",
                "active_priority": 1,
                "destinations": [
                    {"priority": 1, "type": "nftables_dsr_synack", "target": "10.80.27.2", "port": 4001, "spoof_ip": "79.175.189.52", "tunnel_iface": "gre27", "enabled": True},
                    {"priority": 2, "type": "nftables_dsr_direct", "target": "10.92.27.2", "port": 4001, "spoof_ip": "79.175.189.52", "ingress_iface": "bpftun27", "exit_target": "152.53.154.167", "enabled": True},
                ],
            }],
        }
        res = self._capture_sync(cfg)
        self.assertTrue(res["ok"], res["errs"])
        self.assertEqual(res["kwargs"].get("dsr_direct_routes") or [], [])
        self.assertEqual(res["tc_calls"], [])

    def test_consolidate_dsr_direct_rules_dry_run_apply_and_skip_conflict(self):
        from core.config_manager import consolidate_dsr_direct_rules

        def _legacy(rid, tun_ip, iface, created_at):
            return {
                "id": rid,
                "port": 4001,
                "protocol": "tcp",
                "category": "KINGX",
                "active_priority": 1,
                "created_at": created_at,
                "destinations": [{
                    "priority": 1,
                    "type": "nftables_dsr_direct",
                    "target": tun_ip,
                    "port": 4001,
                    "spoof_ip": "79.175.189.52",
                    "ingress_iface": iface,
                    "exit_target": "152.53.154.167",
                    "exit_port": 4001,
                    "dsr_exit_engine": "kernel_tc",
                    "enabled": True,
                }],
            }

        cfg = {
            "schema_version": 3,
            "rules": [
                _legacy("rule-4001", "10.88.27.2", "tcptun27", 1700000010.0),
                _legacy("rule-4001-bpf27", "10.92.27.2", "bpftun27", 1700000020.0),
                _legacy("rule-4001-gre27", "10.80.27.2", "gre27", 1700000005.0),
            ],
        }
        ok_dry, st_dry, res_dry = consolidate_dsr_direct_rules(
            cfg, dry_run=True, priority_order=["gre27", "bpftun27", "tcptun27"]
        )
        self.assertTrue(ok_dry)
        self.assertEqual(st_dry, 200)
        self.assertEqual(res_dry["merged_count"], 1)
        self.assertEqual(res_dry["before_count"], 3)
        self.assertEqual(res_dry["after_count"], 1)
        self.assertEqual([d["ingress_iface"] for d in res_dry["merged_groups"][0]["destinations"]], ["gre27", "bpftun27", "tcptun27"])
        # dry_run must not mutate cfg
        self.assertEqual(len(cfg["rules"]), 3)

        with patch("core.config_manager._write_pre_mutation_backup", return_value="config.json.bak.1"), \
             patch("core.config_manager.save_config", return_value=True):
            ok_ap, st_ap, res_ap = consolidate_dsr_direct_rules(
                cfg, dry_run=False, priority_order=["gre27", "bpftun27", "tcptun27"]
            )
        self.assertTrue(ok_ap)
        self.assertEqual(st_ap, 200)
        self.assertEqual(res_ap["backup"], "config.json.bak.1")
        self.assertEqual(len(cfg["rules"]), 1)
        merged = cfg["rules"][0]
        self.assertEqual(merged["id"], "rule-4001")
        self.assertEqual(merged["category"], "KINGX")
        self.assertEqual(merged["created_at"], 1700000005.0)
        self.assertEqual(
            [(d["priority"], d["ingress_iface"], d["target"]) for d in merged["destinations"]],
            [(1, "gre27", "10.80.27.2"), (2, "bpftun27", "10.92.27.2"), (3, "tcptun27", "10.88.27.2")],
        )

        # Duplicate endpoint across rules must be skipped safely
        bad_cfg = {
            "schema_version": 3,
            "rules": [
                _legacy("rule-4001", "10.80.27.2", "gre27", 1.0),
                _legacy("rule-4001-dup", "10.80.27.2", "bpftun27", 2.0),
            ],
        }
        ok_sk, _, res_sk = consolidate_dsr_direct_rules(bad_cfg, dry_run=True)
        self.assertTrue(ok_sk)
        self.assertEqual(res_sk["merged_count"], 0)
        self.assertEqual(res_sk["skipped_count"], 1)

    def test_multi_ingress_passive_always_on_never_switches_or_flushes(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            rule = self._make_multi_rule(port=4001, engine="kernel_tc", active_priority=2)
            rule["force_override"] = 2
            cfg = {"schema_version": 3, "wan_interface": "eth0", "rules": [rule]}
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)
            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            eng.config = cfg
            with patch.object(eng, "_validate_probe_route", return_value=(True, None, "")), \
                 patch.object(
                     eng,
                     "_lookup_probe_result",
                     return_value={"healthy": True, "packet_loss": 0.0, "packets_sent": 10, "packets_received": 10, "latency_ms": 14.3, "jitter_ms": 0.5},
                 ), \
                 patch("core.engine.decide_route") as mock_decide, \
                 patch("core.engine.flush_conntrack") as mock_flush:
                changed = eng.evaluate_rule(rule, probe_cache={}, now=1000.0)
            self.assertFalse(changed)
            self.assertEqual(rule["active_priority"], 1)
            self.assertEqual(rule["force_override"], 0)
            mock_decide.assert_not_called()
            mock_flush.assert_not_called()
            self.assertEqual(eng._pending_conntrack_flushes, [])
            rs = eng.runtime_state["rules_state"][rule["id"]]
            self.assertTrue(rs["passive_multi_ingress"])
            self.assertEqual(rs["last_switch_reason"], "passive_always_on")
            self.assertEqual(rs["switch_events"], [])
            self.assertFalse(rs["is_flapping"])
            self.assertEqual(rs["shared_exit"]["target"], "152.53.154.167")
            self.assertEqual(rs["shared_exit"]["port"], 4001)

    def test_dsr_passive_helpers_and_bijective_counter_names(self):
        from core.config_manager import is_passive_multi_ingress_dsr_direct, has_shared_dsr_exit
        from core.firewall import dsr_ingress_counter_name, parse_dsr_ingress_counter_name

        multi = self._make_multi_rule(port=4001, engine="kernel_tc")
        self.assertTrue(is_passive_multi_ingress_dsr_direct(multi))
        self.assertEqual(has_shared_dsr_exit(multi), ("152.53.154.167", 4001))

        # S6: differing exit_port returns None from has_shared_dsr_exit
        diff_exit = json.loads(json.dumps(multi))
        diff_exit["destinations"][1]["exit_port"] = 4002
        self.assertTrue(is_passive_multi_ingress_dsr_direct(diff_exit))
        self.assertIsNone(has_shared_dsr_exit(diff_exit))

        # Missing exit_target on any enabled dest returns None
        no_exit = json.loads(json.dumps(multi))
        no_exit["destinations"][1]["exit_target"] = ""
        self.assertIsNone(has_shared_dsr_exit(no_exit))

        # S7: mixed rule returns False
        mixed = json.loads(json.dumps(multi))
        mixed["destinations"].append({"priority": 4, "type": "haproxy", "target": "203.0.113.5", "port": 4001, "enabled": True})
        self.assertFalse(is_passive_multi_ingress_dsr_direct(mixed))

        # S8: single-ingress rule returns False
        single = json.loads(json.dumps(multi))
        single["destinations"] = [single["destinations"][0]]
        self.assertFalse(is_passive_multi_ingress_dsr_direct(single))

        # Disabled non-direct entry does not disqualify passive multi-ingress
        disabled_mix = json.loads(json.dumps(multi))
        disabled_mix["destinations"].append({"priority": 4, "type": "haproxy", "target": "203.0.113.5", "port": 4001, "enabled": False})
        self.assertTrue(is_passive_multi_ingress_dsr_direct(disabled_mix))

        # Bijective round-trip on all required interface names
        ifaces = ["gre27", "bpftun27", "tcptun27", "eth0.10", "tun-1", "a_b", "a__h", "x-1.2_3"]
        seen_names = set()
        for iface in ifaces:
            cname = dsr_ingress_counter_name(4001, iface)
            self.assertTrue(cname.startswith("cnt_dsr_4001_"), iface)
            self.assertNotIn(cname, seen_names)
            seen_names.add(cname)
            self.assertEqual(parse_dsr_ingress_counter_name(cname), (4001, iface))
        self.assertEqual(dsr_ingress_counter_name(4001, "bad;iface"), "")
        self.assertEqual(dsr_ingress_counter_name(0, "gre27"), "")
        self.assertIsNone(parse_dsr_ingress_counter_name("cnt_in_4001"))
        self.assertIsNone(parse_dsr_ingress_counter_name("cnt_dsr_4001_bad_x"))

    def test_dsr_counters_emitted_across_all_three_compilation_paths(self):
        # Path 1: kernel_tc same-port with >=2 ports (O(1) vmap c_in_4001) and optimize_maps=False
        rs_opt = generate_nftables_ruleset(
            [],
            rule_ports={4001, 4002},
            enable_ipv6=False,
            optimize_maps=True,
            dsr_ingress_counters={4001: {"gre27", "bpftun27", "eth0.10"}},
        )
        self.assertIn("counter cnt_dsr_4001_gre27 { }", rs_opt)
        self.assertIn("counter cnt_dsr_4001_bpftun27 { }", rs_opt)
        self.assertIn("counter cnt_dsr_4001_eth0_d10 { }", rs_opt)
        self.assertIn('chain c_in_4001 { counter name cnt_in_4001; iifname "bpftun27" counter name cnt_dsr_4001_bpftun27; iifname "eth0.10" counter name cnt_dsr_4001_eth0_d10; iifname "gre27" counter name cnt_dsr_4001_gre27; }', rs_opt)

        rs_lin = generate_nftables_ruleset(
            [],
            rule_ports={4001},
            enable_ipv6=False,
            optimize_maps=False,
            dsr_ingress_counters={4001: {"tun-1"}},
        )
        self.assertIn('tcp dport 4001 iifname "tun-1" counter name cnt_dsr_4001_tun_h1', rs_lin)
        self.assertIn('udp dport 4001 iifname "tun-1" counter name cnt_dsr_4001_tun_h1', rs_lin)

        # Path 1/2/3 via engine sync_firewall_and_proxies (translated + protocol='both' + haproxy 2-hop)
        cfg_multi = {
            "schema_version": 3,
            "wan_interface": "eth0",
            "rules": [
                {
                    "id": "rule-4001",
                    "port": 4001,
                    "protocol": "both",
                    "active_priority": 1,
                    "destinations": [
                        {
                            "priority": 1, "type": "nftables_dsr_direct",
                            "target": "10.80.27.2", "port": 4001, "spoof_ip": "79.175.189.52",
                            "ingress_iface": "gre27", "exit_target": "152.53.154.167",
                            "exit_port": 5001, "dsr_exit_engine": "kernel_tc", "enabled": True,
                        },
                        {
                            "priority": 2, "type": "nftables_dsr_direct",
                            "target": "10.92.27.2", "port": 4001, "spoof_ip": "79.175.189.52",
                            "ingress_iface": "bpftun27", "exit_target": "152.53.154.167",
                            "exit_port": 5001, "dsr_exit_engine": "haproxy", "enabled": True,
                        },
                        {
                            "priority": 3, "type": "nftables_dsr_direct",
                            "target": "10.88.27.2", "port": 4001, "spoof_ip": "79.175.189.52",
                            "ingress_iface": "tcptun27", "exit_target": "", "enabled": True,
                        },
                    ],
                },
            ],
        }
        res = self._capture_sync(cfg_multi)
        self.assertTrue(res["ok"], res["errs"])
        efwd = "\n".join(res["kwargs"].get("extra_forward_rules") or [])
        in_r = "\n".join(res["kwargs"].get("input_rules") or [])
        self.assertIn('iifname "gre27" ip daddr 152.53.154.167 tcp dport 5001 ct mark', efwd)
        self.assertIn("counter name cnt_dsr_4001_gre27", efwd)
        self.assertIn('iifname "gre27" ip daddr 152.53.154.167 udp dport 5001 counter name cnt_dsr_4001_gre27', efwd)
        self.assertIn('iifname "bpftun27" ip daddr 10.92.27.2 tcp dport 4001 counter name cnt_dsr_4001_bpftun27', in_r)
        self.assertIn('iifname "bpftun27" ip daddr 152.53.154.167 udp dport 5001 counter name cnt_dsr_4001_bpftun27', efwd)
        self.assertIn('iifname "tcptun27" ip daddr 10.88.27.2 tcp dport 4001 counter name cnt_dsr_4001_tcptun27', in_r)
        self.assertIn('iifname "tcptun27" ip daddr 10.88.27.2 udp dport 4001 counter name cnt_dsr_4001_tcptun27', in_r)
        dsr_cnt = res["kwargs"].get("dsr_ingress_counters") or {}
        self.assertEqual(dsr_cnt.get(4001), {"gre27", "bpftun27", "tcptun27"})

        # ip6 table must NOT declare cnt_dsr_* counters
        rs_v6 = generate_nftables_ruleset([], rule_ports={4001}, enable_ipv6=True, dsr_ingress_counters={4001: {"gre27"}})
        v4_part, v6_part = rs_v6.split("table ip6 xfwd_orchestrator", 1)
        self.assertIn("counter cnt_dsr_4001_gre27 { }", v4_part)
        self.assertNotIn("cnt_dsr_", v6_part)

    def test_s4_down_ingress_never_masked_by_shared_exit_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            rule = self._make_multi_rule(port=4001, engine="kernel_tc", active_priority=1)
            cfg = {"schema_version": 3, "wan_interface": "eth0", "rules": [rule]}
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)
            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            eng.config = cfg
            eng.runtime_state["dsr_ingress_activity"] = {
                "4001": {
                    "gre27": {"is_live": True, "rx_bps": 512000.0, "rx_pps": 400.0, "last_active_ts": 999.0},
                    "bpftun27": {"is_live": True, "rx_bps": 12000.0, "rx_pps": 10.0, "last_active_ts": 999.0},
                    "tcptun27": {"is_live": False, "rx_bps": 0.0, "rx_pps": 0.0, "last_active_ts": 0.0},
                }
            }

            def _fake_validate(dest):
                if dest.get("ingress_iface") == "bpftun27":
                    return False, None, "Interface bpftun27 is DOWN"
                return True, None, ""

            healthy_exit = {"healthy": True, "packet_loss": 0.0, "packets_sent": 10, "packets_received": 10, "latency_ms": 14.3, "jitter_ms": 0.4}
            with patch.object(eng, "_validate_probe_route", side_effect=_fake_validate), \
                 patch.object(eng, "probe_destination_icmp", return_value=healthy_exit):
                probe_cache = eng._probe_all_destinations([rule], now=1000.0)
                changed = eng.evaluate_rule(rule, probe_cache=probe_cache, now=1000.0)

            self.assertFalse(changed)
            ds = eng.runtime_state["rules_state"][rule["id"]]["dest_stats"]
            # Healthy sibling stays healthy & live
            self.assertTrue(ds["prio_1"]["iface_up"])
            self.assertTrue(ds["prio_1"]["ingress_live"])
            self.assertEqual(ds["prio_1"]["status"], "healthy")
            self.assertAlmostEqual(ds["prio_1"]["latency_ms"], 14.3, places=1)
            # Down ingress MUST NOT be masked by shared exit ICMP cache/history
            self.assertFalse(ds["prio_2"]["iface_up"])
            self.assertFalse(ds["prio_2"]["ingress_live"])
            self.assertEqual(ds["prio_2"]["ingress_rx_bps"], 0.0)
            self.assertEqual(ds["prio_2"]["status"], "failed")
            self.assertEqual(ds["prio_2"]["reason"], "Interface bpftun27 is DOWN")
            self.assertEqual(ds["prio_2"]["packet_loss"], 100.0)
            self.assertIsNone(ds["prio_2"]["latency_ms"])
            # Shared exit stays healthy via healthy sibling
            self.assertEqual(eng.runtime_state["rules_state"][rule["id"]]["shared_exit"]["status"], "healthy")

    def test_s5_shared_exit_down_no_switch_or_log_spam(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            rule = self._make_multi_rule(port=4001, engine="kernel_tc", active_priority=1)
            cfg = {"schema_version": 3, "wan_interface": "eth0", "rules": [rule]}
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)
            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            eng.config = cfg
            down_exit = {"healthy": False, "packet_loss": 100.0, "packets_sent": 10, "packets_received": 0, "latency_ms": None, "jitter_ms": 0.0, "reason": "100% loss"}
            with patch.object(eng, "_validate_probe_route", return_value=(True, None, "")), \
                 patch.object(eng, "_lookup_probe_result", return_value=down_exit), \
                 patch.object(eng, "_fast_confirm_burst", return_value={"all_failed": True}), \
                 patch("core.engine.flush_conntrack") as mock_flush:
                changed = eng.evaluate_rule(rule, probe_cache={}, now=1000.0)
            self.assertFalse(changed)
            mock_flush.assert_not_called()
            rs = eng.runtime_state["rules_state"][rule["id"]]
            self.assertEqual(rs["active_priority"], 1)
            self.assertEqual(rs["switch_events"], [])
            self.assertEqual(rs["shared_exit"]["status"], "failed")
            self.assertEqual(rs["shared_exit"]["packet_loss"], 100.0)

    def test_s7_mixed_rule_override_between_direct_entries_no_flush(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            rule = self._make_multi_rule(port=4001, engine="kernel_tc", active_priority=1)
            rule["destinations"].append({"priority": 4, "type": "haproxy", "target": "203.0.113.5", "port": 4001, "enabled": True})
            rule["force_override"] = 2
            cfg = {"schema_version": 3, "wan_interface": "eth0", "rules": [rule]}
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)
            eng = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            eng.config = cfg
            healthy = {"healthy": True, "packet_loss": 0.0, "packets_sent": 10, "packets_received": 10, "latency_ms": 15.0, "jitter_ms": 0.5}
            with patch.object(eng, "_validate_probe_route", return_value=(True, None, "")), \
                 patch.object(eng, "_lookup_probe_result", return_value=healthy), \
                 patch("core.engine.flush_conntrack") as mock_flush:
                changed = eng.evaluate_rule(rule, probe_cache={}, now=1000.0)
            self.assertTrue(changed)
            self.assertEqual(rule["active_priority"], 2)
            mock_flush.assert_not_called()
            self.assertEqual(eng._pending_conntrack_flushes, [])


if __name__ == "__main__":
    unittest.main()
