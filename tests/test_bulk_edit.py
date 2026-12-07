#!/usr/bin/env python3
"""
Unit & HTTP Integration Tests for XForwarder Smart Multi-Port Bulk Edit.
Verifies heterogeneous destination types (HAProxy, Nginx, NFTables, DSR UP/Spoof/Iran/Outside),
opt-in field isolation, LB pool IP replacement, stateless DSR conflict prevention,
strict vs skip_incompatible policies, API scopes, and UI/i18n integrity.
Standard Library unittest only.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.auth import generate_api_key, hash_password
from core.config_manager import apply_bulk_rules_patch
from core.openapi_spec import build_openapi_spec
from core.web_server import XForwarderWebHandler


def _make_mixed_config():
    return {
        "schema_version": 3,
        "web": {
            "bind_host": "127.0.0.1",
            "port": 8090,
            "secret_path": "xfwd-admin",
            "auth": {"username": "admin", "password_hash": hash_password("StrongPass123!")},
            "api_keys": [],
        },
        "rules": [
            {
                "id": "rule-443",
                "port": 443,
                "protocol": "both",
                "category": "Core",
                "active_priority": 1,
                "force_override": 0,
                "destinations": [
                    {"priority": 1, "type": "haproxy", "target": "2001:db8::1", "port": 443, "enabled": True, "proxy_protocol": True},
                    {"priority": 2, "type": "nftables", "target": "10.88.1.2", "port": 443, "tunnel_iface": "gre1", "enabled": True, "is_relay": True},
                ],
            },
            {
                "id": "rule-8443",
                "port": 8443,
                "protocol": "both",
                "category": "Core",
                "active_priority": 1,
                "force_override": 0,
                "destinations": [
                    {"priority": 1, "type": "nginx", "target": "198.51.100.10", "port": 8443, "enabled": True},
                    {"priority": 2, "type": "nftables", "target": "10.88.1.2", "port": 8443, "tunnel_iface": "gre1", "enabled": True},
                ],
            },
            {
                "id": "rule-2053",
                "port": 2053,
                "protocol": "tcp",
                "category": "DSR",
                "active_priority": 1,
                "force_override": 0,
                "destinations": [
                    {"priority": 1, "type": "nftables_dsr_synack", "target": "10.88.1.2", "port": 2053, "tunnel_iface": "gre1", "spoof_ip": "203.0.113.10", "enabled": True},
                ],
            },
            {
                "id": "rule-2083",
                "port": 2083,
                "protocol": "tcp",
                "category": "DSR",
                "active_priority": 1,
                "force_override": 0,
                "destinations": [
                    {"priority": 1, "type": "nftables_dsr_direct", "target": "10.250.50.1", "port": 2083, "ingress_iface": "gre1", "spoof_ip": "203.0.113.10", "exit_target": "198.51.100.50", "exit_port": 2083, "enabled": True},
                ],
            },
            {
                "id": "rule-10000-10010",
                "port": 10000,
                "port_range": "10000-10010",
                "protocol": "both",
                "category": "Ranges",
                "active_priority": 1,
                "force_override": 0,
                "destinations": [
                    {
                        "priority": 1,
                        "type": "nftables",
                        "target": "10.88.1.2",
                        "port": 10000,
                        "port_range": "10000-10010",
                        "lb_enabled": True,
                        "lb_mode": "ip_hash",
                        "lb_targets": [
                            {"target": "10.88.1.2", "port": 10000, "port_range": "10000-10010", "weight": 1, "tunnel_iface": "gre1", "enabled": True},
                            {"target": "10.88.1.3", "port": 10000, "port_range": "10000-10010", "weight": 1, "tunnel_iface": "gre1", "enabled": True},
                        ],
                        "enabled": True,
                    }
                ],
            },
        ],
    }


class TestBulkEdit(unittest.TestCase):

    def test_by_ip_heterogeneous_replace_and_lb_pool_sync(self):
        """Replaces target IP 10.88.1.2 -> 10.88.2.2 across mixed types, priorities, and LB pool."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            cfg = _make_mixed_config()
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)

            old_env = os.environ.get("XFWD_CONFIG_PATH")
            os.environ["XFWD_CONFIG_PATH"] = cfg_path
            try:
                ok, code, res = apply_bulk_rules_patch(cfg, {
                    "rule_ids": ["rule-443", "rule-8443", "rule-2053", "rule-2083", "rule-10000-10010"],
                    "match": {"mode": "by_ip", "target_ip": "10.88.1.2"},
                    "dest_action": "update",
                    "dest_patch": {"target": "10.88.2.2", "tunnel_iface": "gre2"},
                    "conflict_policy": "strict",
                }, dry_run=False)

                self.assertTrue(ok, res)
                self.assertEqual(code, 200)
                self.assertEqual(res["updated_count"], 4)
                self.assertEqual(res["unchanged_count"], 1)  # rule-2083 targets 10.250.50.1

                # Verify rule-443 kept HAProxy on P1 untouched and updated P2
                r443 = cfg["rules"][0]
                self.assertEqual(r443["destinations"][0]["type"], "haproxy")
                self.assertEqual(r443["destinations"][0]["target"], "2001:db8::1")
                self.assertEqual(r443["destinations"][1]["target"], "10.88.2.2")
                self.assertEqual(r443["destinations"][1]["tunnel_iface"], "gre2")

                # Verify rule-2053 (DSR SYN-ACK Iran) updated target & tunnel_iface preserving spoof_ip
                r2053 = cfg["rules"][2]
                self.assertEqual(r2053["destinations"][0]["target"], "10.88.2.2")
                self.assertEqual(r2053["destinations"][0]["tunnel_iface"], "gre2")
                self.assertEqual(r2053["destinations"][0]["spoof_ip"], "203.0.113.10")

                # Verify rule-10000-10010 LB member updated without touching 10.88.1.3
                r_rng = cfg["rules"][4]
                lb_ts = r_rng["destinations"][0]["lb_targets"]
                self.assertEqual(lb_ts[0]["target"], "10.88.2.2")
                self.assertEqual(lb_ts[0]["tunnel_iface"], "gre2")
                self.assertEqual(lb_ts[1]["target"], "10.88.1.3")
                self.assertEqual(r_rng["destinations"][0]["target"], "10.88.2.2")

                # Verify pre-bulk-edit backup created
                baks = [fn for fn in os.listdir(tmpdir) if fn.startswith("config.json.bak.")]
                self.assertEqual(len(baks), 1)
            finally:
                if old_env is None:
                    os.environ.pop("XFWD_CONFIG_PATH", None)
                else:
                    os.environ["XFWD_CONFIG_PATH"] = old_env

    def test_opt_in_field_not_applicable_is_safe_across_mixed_types(self):
        """Setting tunnel_iface across HAProxy, Nginx, NFTables, DSR Iran/Outside safely skips non-applicable models."""
        cfg = _make_mixed_config()
        ok, code, res = apply_bulk_rules_patch(cfg, {
            "rule_ids": ["rule-443", "rule-8443", "rule-2053", "rule-2083"],
            "match": {"mode": "by_priority", "priority": 1},
            "dest_action": "update",
            "dest_patch": {"tunnel_iface": "gre9", "comment": "Batch Label"},
            "conflict_policy": "strict",
        }, dry_run=True)
        self.assertTrue(ok, res)
        self.assertEqual(code, 200)
        self.assertEqual(res["summary"]["ready_count"], 4)
        self.assertEqual(res["summary"]["error_count"], 0)
        r443_res = next(x for x in res["results"] if x["rule_id"] == "rule-443")
        self.assertTrue(any("not used by haproxy" in n for n in r443_res["notes"]))

    def test_strict_rejects_incompatibilities_and_skip_incompatible_applies_valid(self):
        """Checks HAProxy IPv6 guard, port_range guard, DSR TCP-only guard, and skip_incompatible fallback."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            cfg = _make_mixed_config()
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)

            old_env = os.environ.get("XFWD_CONFIG_PATH")
            os.environ["XFWD_CONFIG_PATH"] = cfg_path
            try:
                # 1. Setting IPv4 target on P1 fails on rule-443 (HAProxy requires IPv6) under strict
                ok_s, code_s, res_s = apply_bulk_rules_patch(cfg, {
                    "rule_ids": ["rule-443", "rule-8443"],
                    "match": {"mode": "by_priority", "priority": 1},
                    "dest_patch": {"target": "192.0.2.55"},
                    "conflict_policy": "strict",
                }, dry_run=False)
                self.assertFalse(ok_s)
                self.assertEqual(code_s, 409)
                # Ensure config unchanged on strict abort
                self.assertEqual(cfg["rules"][1]["destinations"][0]["target"], "198.51.100.10")

                # 2. Same operation with skip_incompatible updates rule-8443 (Nginx) and skips rule-443 (HAProxy)
                ok_k, code_k, res_k = apply_bulk_rules_patch(cfg, {
                    "rule_ids": ["rule-443", "rule-8443"],
                    "match": {"mode": "by_priority", "priority": 1},
                    "dest_patch": {"target": "192.0.2.55"},
                    "conflict_policy": "skip_incompatible",
                }, dry_run=False)
                self.assertTrue(ok_k, res_k)
                self.assertEqual(code_k, 200)
                self.assertEqual(res_k["updated_count"], 1)
                self.assertEqual(res_k["skipped_count"], 1)
                self.assertEqual(cfg["rules"][0]["destinations"][0]["target"], "2001:db8::1")
                self.assertEqual(cfg["rules"][1]["destinations"][0]["target"], "192.0.2.55")

                # 3. Changing protocol to 'udp' rejects DSR SYN-ACK rule under strict
                ok_u, code_u, _ = apply_bulk_rules_patch(cfg, {
                    "rule_ids": ["rule-2053"],
                    "match": {"mode": "rule_only"},
                    "rule_patch": {"protocol": "udp"},
                    "conflict_policy": "strict",
                }, dry_run=True)
                self.assertTrue(ok_u)
                self.assertEqual(code_u, 200)
                # dry_run returns 200 with has_conflicts=True
                _, _, prev_u = apply_bulk_rules_patch(cfg, {
                    "rule_ids": ["rule-2053"],
                    "match": {"mode": "rule_only"},
                    "rule_patch": {"protocol": "udp"},
                    "conflict_policy": "strict",
                }, dry_run=True)
                self.assertTrue(prev_u["has_conflicts"])
                self.assertFalse(prev_u["can_apply"])

                # 4. Changing port_range rule type to nginx fails cleanly
                _, _, prev_rng = apply_bulk_rules_patch(cfg, {
                    "rule_ids": ["rule-10000-10010"],
                    "match": {"mode": "by_priority", "priority": 1},
                    "dest_patch": {"type": "nginx"},
                    "conflict_policy": "strict",
                }, dry_run=True)
                self.assertTrue(prev_rng["has_conflicts"])
            finally:
                if old_env is None:
                    os.environ.pop("XFWD_CONFIG_PATH", None)
                else:
                    os.environ["XFWD_CONFIG_PATH"] = old_env

    def test_stateless_dsr_cross_rule_backend_port_collision_blocked(self):
        """Prevents setting identical explicit backend port across multiple DSR Iran/Outside rules."""
        cfg = _make_mixed_config()
        cfg["rules"].append({
            "id": "rule-2054",
            "port": 2054,
            "protocol": "tcp",
            "category": "DSR",
            "active_priority": 1,
            "force_override": 0,
            "destinations": [
                {"priority": 1, "type": "nftables_dsr_synack", "target": "10.88.1.2", "port": 2054, "tunnel_iface": "gre1", "enabled": True},
            ],
        })
        # Trying to set explicit port 24443 on both rule-2053 and rule-2054 (same target 10.88.1.2) must fail strict!
        ok, code, res = apply_bulk_rules_patch(cfg, {
            "rule_ids": ["rule-2053", "rule-2054"],
            "match": {"mode": "by_priority", "priority": 1},
            "dest_patch": {"port_mode": "explicit", "port": 24443},
            "conflict_policy": "strict",
        }, dry_run=False)
        self.assertFalse(ok)
        self.assertEqual(code, 409)
        self.assertIn("Stateless DSR", res["error"])

        # Under skip_incompatible, first rule gets 24443 and colliding second rule is skipped!
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)
            old_env = os.environ.get("XFWD_CONFIG_PATH")
            os.environ["XFWD_CONFIG_PATH"] = cfg_path
            try:
                ok2, code2, res2 = apply_bulk_rules_patch(cfg, {
                    "rule_ids": ["rule-2053", "rule-2054"],
                    "match": {"mode": "by_priority", "priority": 1},
                    "dest_patch": {"port_mode": "explicit", "port": 24443},
                    "conflict_policy": "skip_incompatible",
                }, dry_run=False)
                self.assertTrue(ok2, res2)
                self.assertEqual(code2, 200)
                self.assertEqual(res2["updated_count"], 1)
                self.assertEqual(res2["skipped_count"], 1)
            finally:
                if old_env is None:
                    os.environ.pop("XFWD_CONFIG_PATH", None)
                else:
                    os.environ["XFWD_CONFIG_PATH"] = old_env

    def test_disable_active_priority_and_add_remove_priority_safety(self):
        """Verifies active_priority fallback, force_override clear, add_priority, and last-dest delete guard."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            cfg = _make_mixed_config()
            cfg["rules"][0]["force_override"] = 1
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)

            old_env = os.environ.get("XFWD_CONFIG_PATH")
            os.environ["XFWD_CONFIG_PATH"] = cfg_path
            try:
                # 1. Disable P1 on rule-443 -> force_override resets to 0, active_priority falls back to 2
                ok, _, res = apply_bulk_rules_patch(cfg, {
                    "rule_ids": ["rule-443"],
                    "match": {"mode": "by_priority", "priority": 1},
                    "dest_patch": {"enabled": False},
                    "conflict_policy": "strict",
                }, dry_run=False)
                self.assertTrue(ok, res)
                self.assertEqual(cfg["rules"][0]["force_override"], 0)
                self.assertEqual(cfg["rules"][0]["active_priority"], 2)
                self.assertIn("rule-443", res["state_updates"])
                self.assertIn(443, res["conntrack_flush_ports"])

                # 2. Cannot remove the only destination on rule-2053
                ok_rm, code_rm, _ = apply_bulk_rules_patch(cfg, {
                    "rule_ids": ["rule-2053"],
                    "match": {"mode": "by_priority", "priority": 1},
                    "dest_action": "remove_matching",
                    "conflict_policy": "strict",
                }, dry_run=False)
                self.assertFalse(ok_rm)
                self.assertEqual(code_rm, 409)

                # 3. Add backup priority across rule-2053 & rule-2083
                ok_add, _, res_add = apply_bulk_rules_patch(cfg, {
                    "rule_ids": ["rule-2053", "rule-2083"],
                    "dest_action": "add_priority",
                    "insert_position": "append",
                    "dest_patch": {"type": "nginx", "target": "203.0.113.99"},
                    "conflict_policy": "strict",
                }, dry_run=False)
                self.assertTrue(ok_add, res_add)
                self.assertEqual(len(cfg["rules"][2]["destinations"]), 2)
                self.assertEqual(cfg["rules"][2]["destinations"][1]["port"], 2053)
                self.assertEqual(cfg["rules"][3]["destinations"][1]["port"], 2083)
            finally:
                if old_env is None:
                    os.environ.pop("XFWD_CONFIG_PATH", None)
                else:
                    os.environ["XFWD_CONFIG_PATH"] = old_env

    def test_http_bulk_edit_endpoints_and_scopes(self):
        """Tests /api/v1/rules/bulk-edit/preview and /api/v1/rules/bulk-edit with Bearer auth & single sync."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            state_path = os.path.join(tmpdir, "state.json")
            write_raw, write_rec = generate_api_key("Bulk Writer", scope="write")
            read_raw, read_rec = generate_api_key("Read Only", scope="read")

            init_cfg = _make_mixed_config()
            init_cfg["web"]["api_keys"] = [write_rec, read_rec]
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(init_cfg, f)
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump({"runtime": {"rules_state": {}}}, f)

            class DummyServer:
                is_ssl = False

            old_cfg = os.environ.get("XFWD_CONFIG_PATH")
            old_st = os.environ.get("XFWD_STATE_PATH")
            os.environ["XFWD_CONFIG_PATH"] = cfg_path
            os.environ["XFWD_STATE_PATH"] = state_path
            XForwarderWebHandler.server_instance = DummyServer()
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()

            def req(method, path, body=None, token=None):
                headers = {}
                data = None
                if body is not None:
                    data = json.dumps(body).encode("utf-8")
                    headers["Content-Type"] = "application/json"
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
                try:
                    with urllib.request.urlopen(r, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode("utf-8"))

            try:
                # 1. Read-only key rejected with 403
                st, _ = req("POST", "/api/v1/rules/bulk-edit/preview", {
                    "rule_ids": ["rule-443"],
                    "match": {"mode": "rule_only"},
                    "rule_patch": {"category": "VIP"},
                }, token=read_raw)
                self.assertEqual(st, 403)

                # 2. Preview succeeds with 200
                st, body = req("POST", "/api/v1/rules/bulk-edit/preview", {
                    "rule_ids": ["rule-443", "rule-8443"],
                    "match": {"mode": "by_ip", "target_ip": "10.88.1.2"},
                    "dest_patch": {"target": "10.88.9.9"},
                    "rule_patch": {"category": "VIP"},
                }, token=write_raw)
                self.assertEqual(st, 200)
                self.assertTrue(body["ok"])
                self.assertEqual(body["summary"]["ready_count"], 2)

                # 3. Execute bulk edit triggers sync_rules_and_notify ONCE and flush_conntrack on changed active port
                with patch("core.web_server.sync_rules_and_notify", return_value=(True, [])) as mock_sync, \
                     patch("core.web_server.flush_conntrack") as mock_flush:
                    st2, body2 = req("POST", "/api/v1/rules/bulk-edit", {
                        "rule_ids": ["rule-8443", "rule-2053"],
                        "match": {"mode": "by_ip", "target_ip": "10.88.1.2"},
                        "dest_patch": {"target": "10.88.9.9"},
                        "rule_patch": {"category": "VIP"},
                    }, token=write_raw)
                    self.assertEqual(st2, 200, body2)
                    self.assertTrue(body2["ok"])
                    self.assertEqual(body2["updated_count"], 2)
                    self.assertEqual(mock_sync.call_count, 1)
                    # rule-2053's active priority (1) changed target, while rule-8443's active priority (1) is nginx (unchanged)
                    mock_flush.assert_called_once_with(2053)
            finally:
                httpd.shutdown()
                httpd.server_close()
                if old_cfg is None:
                    os.environ.pop("XFWD_CONFIG_PATH", None)
                else:
                    os.environ["XFWD_CONFIG_PATH"] = old_cfg
                if old_st is None:
                    os.environ.pop("XFWD_STATE_PATH", None)
                else:
                    os.environ["XFWD_STATE_PATH"] = old_st

    def test_openapi_and_ui_i18n_bulk_edit_integrity(self):
        """Verifies OpenAPI paths, DOM elements, ES module wiring, and EN/FA translations."""
        spec = build_openapi_spec()
        self.assertIn("/api/rules/bulk-edit/preview", spec["paths"])
        self.assertIn("/api/rules/bulk-edit", spec["paths"])

        with open(os.path.join(REPO_ROOT, "web", "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(REPO_ROOT, "web", "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "i18n.js"), "r", encoding="utf-8") as f:
            i18n_js = f.read()

        for dom_id in (
            "btnBulkModeToggle", "bulkSelectionBar", "bulkEditModal", "bulkPreviewList",
            "btnApplyBulkEdit", "bulkQuickGrid", "bulkAdvancedDetails", "bulkFieldTarget",
            "btnBulkDeleteSelected", "bulkActionSwitcher", "bulkScopeHint", "bulkTargetIpDatalist",
            "bulkKeepSelection", "bulkPreviewConflictHint", "bulkTabPathsBadge", "bulkTabRuleBadge",
        ):
            self.assertIn(f'id="{dom_id}"', html)
        self.assertIn("./js/modules/bulk_edit.js", app_js)
        self.assertIn("initBulkEdit(fetchStatus)", app_js)
        self.assertIn("enterBulkModeForCategory", app_js)
        self.assertIn('"bulk.mode_btn": "Bulk Edit"', i18n_js)
        self.assertIn('"bulk.mode_btn": "ویرایش گروهی"', i18n_js)
        self.assertIn('"bulk.keep_current": "— Keep Current —"', i18n_js)
        self.assertIn('"bulk.keep_current": "— بدون تغییر —"', i18n_js)
        self.assertIn('"bulk.action_update_short": "Update Paths"', i18n_js)
        self.assertIn('"bulk.action_update_short": "ویرایش مسیرها"', i18n_js)
        self.assertIn('"bulk.keep_selection": "Keep selected ports after apply"', i18n_js)
        self.assertIn('"bulk.keep_selection": "نگه داشتن انتخاب‌ها بعد از اعمال"', i18n_js)

    def test_rule_only_patch_with_by_ip_mode_and_missing_id_skip_incompatible(self):
        """Verifies rule_patch works even if match.mode='by_ip' has empty target_ip, and missing IDs skip cleanly."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            cfg = _make_mixed_config()
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)

            old_env = os.environ.get("XFWD_CONFIG_PATH")
            os.environ["XFWD_CONFIG_PATH"] = cfg_path
            try:
                ok, code, res = apply_bulk_rules_patch(cfg, {
                    "rule_ids": ["rule-443", "rule-missing-9999"],
                    "match": {"mode": "by_ip", "target_ip": ""},
                    "dest_action": "update",
                    "dest_patch": {},
                    "rule_patch": {"category": "EdgeCat", "max_primary_latency_ms": 200},
                    "conflict_policy": "skip_incompatible",
                }, dry_run=False)
                self.assertTrue(ok, res)
                self.assertEqual(code, 200)
                self.assertEqual(res["updated_count"], 1)
                self.assertEqual(res["skipped_count"], 1)
                self.assertEqual(cfg["rules"][0]["category"], "EdgeCat")
                self.assertEqual(cfg["rules"][0]["max_primary_latency_ms"], 200)
                miss_res = next(r for r in res["results"] if r["rule_id"] == "rule-missing-9999")
                self.assertEqual(miss_res["status"], "skipped")
            finally:
                if old_env is None:
                    os.environ.pop("XFWD_CONFIG_PATH", None)
                else:
                    os.environ["XFWD_CONFIG_PATH"] = old_env

    def test_dsr_type_switching_3rd_hop_clear_and_force_override_guards(self):
        """Covers DSR field stripping on type switch, clearing 3rd-hop exit_target, and force_override validation."""
        cfg = _make_mixed_config()

        # 1. Clear exit_target on nftables_dsr_direct also clears exit_port
        ok, code, res = apply_bulk_rules_patch(cfg, {
            "rule_ids": ["rule-2083"],
            "match": {"mode": "by_priority", "priority": 1},
            "dest_patch": {"exit_target": ""},
            "conflict_policy": "strict",
        }, dry_run=True)
        self.assertTrue(ok, res)
        self.assertEqual(code, 200)
        self.assertEqual(res["summary"]["ready_count"], 1)

        # 2. Converting nftables_dsr_direct -> haproxy with IPv6 strips DSR fields cleanly
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)
            old_env = os.environ.get("XFWD_CONFIG_PATH")
            os.environ["XFWD_CONFIG_PATH"] = cfg_path
            try:
                ok_sw, code_sw, res_sw = apply_bulk_rules_patch(cfg, {
                    "rule_ids": ["rule-2083"],
                    "match": {"mode": "by_priority", "priority": 1},
                    "dest_patch": {"type": "haproxy", "target": "2001:db8::99"},
                    "conflict_policy": "strict",
                }, dry_run=False)
                self.assertTrue(ok_sw, res_sw)
                self.assertEqual(code_sw, 200)
                d2083 = cfg["rules"][3]["destinations"][0]
                self.assertEqual(d2083["type"], "haproxy")
                self.assertNotIn("ingress_iface", d2083)
                self.assertNotIn("spoof_ip", d2083)
                self.assertNotIn("exit_target", d2083)
                self.assertNotIn("exit_port", d2083)

                # 3. Forcing a non-existent Priority #3 on rule-443 fails strict
                ok_fo, code_fo, _ = apply_bulk_rules_patch(cfg, {
                    "rule_ids": ["rule-443"],
                    "match": {"mode": "rule_only"},
                    "rule_patch": {"force_override": 3},
                    "conflict_policy": "strict",
                }, dry_run=False)
                self.assertFalse(ok_fo)
                self.assertEqual(code_fo, 409)
            finally:
                if old_env is None:
                    os.environ.pop("XFWD_CONFIG_PATH", None)
                else:
                    os.environ["XFWD_CONFIG_PATH"] = old_env

    def test_bulk_edit_all_i18n_keys_sticky_placement_and_safety_guards(self):
        """Ensures every bulk.* i18n key exists in EN & FA, sticky bar is outside header card, and race/drag guards exist."""
        with open(os.path.join(REPO_ROOT, "web", "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "bulk_edit.js"), "r", encoding="utf-8") as f:
            bulk_js = f.read()
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "i18n.js"), "r", encoding="utf-8") as f:
            i18n_js = f.read()

        # Every bulk.* key referenced in index.html or bulk_edit.js must appear >= 2 times in i18n.js (EN + FA)
        referenced_keys = set(re.findall(r'data-i18n(?:-placeholder)?="(bulk\.[^"]+)"', html))
        referenced_keys.update(re.findall(r'\bt\(\s*"(bulk\.[^"]+)"', bulk_js))
        self.assertGreaterEqual(len(referenced_keys), 30)
        for key in sorted(referenced_keys):
            count_in_i18n = i18n_js.count(f'"{key}":')
            self.assertGreaterEqual(count_in_i18n, 2, f"Missing EN or FA translation for {key}")

        # Sticky bulkSelectionBar must sit AFTER .rules-controls-bar and BEFORE #rulesContainer
        pos_header = html.find('class="rules-controls-bar"')
        pos_bar = html.find('id="bulkSelectionBar"')
        pos_grid = html.find('id="rulesContainer"')
        self.assertTrue(0 < pos_header < pos_bar < pos_grid)

        # Verify AbortController race guard, backdrop drag guard, priority clamp, and IP dropdown resync
        self.assertIn("new AbortController()", bulk_js)
        self.assertIn("_previewRequestSeq", bulk_js)
        self.assertIn("_backdropMouseDown", bulk_js)
        self.assertIn("getNormalizedMatchPriority", bulk_js)
        self.assertIn("syncMatchIpSelectOptions", bulk_js)

    def test_bulk_edit_js_module_unit_behavior(self):
        """Runs behavioral ES-module tests for bulk_edit.js and rules.js when Node.js is present."""
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("Node.js not installed in environment")

        bulk_uri = "file:///" + os.path.join(REPO_ROOT, "web", "js", "modules", "bulk_edit.js").replace("\\", "/")
        rules_uri = "file:///" + os.path.join(REPO_ROOT, "web", "js", "modules", "rules.js").replace("\\", "/")
        state_uri = "file:///" + os.path.join(REPO_ROOT, "web", "js", "modules", "state.js").replace("\\", "/")

        js_script = f"""
import assert from "node:assert/strict";

const store = new Map();
globalThis.localStorage = {{
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
}};

function makeEl(id, tag = "div", collapsed = false) {{
    const classes = new Set();
    const attrs = {{ _collapsed: collapsed }};
    return {{
        id,
        tagName: tag.toUpperCase(),
        type: tag === "input" ? "text" : "",
        value: "",
        checked: false,
        disabled: false,
        open: false,
        innerHTML: "",
        textContent: "",
        style: {{}},
        dataset: {{}},
        options: [],
        children: [],
        _listeners: {{}},
        _closestCollapsed: false,
        classList: {{
            add: (...cs) => cs.forEach(c => classes.add(c)),
            remove: (...cs) => cs.forEach(c => classes.delete(c)),
            toggle: (c, f) => {{
                const on = f === undefined ? !classes.has(c) : Boolean(f);
                if (on) classes.add(c); else classes.delete(c);
                return on;
            }},
            contains: (c) => classes.has(c),
        }},
        addEventListener(ev, fn) {{
            if (!this._listeners[ev]) this._listeners[ev] = [];
            this._listeners[ev].push(fn);
        }},
        querySelector: () => null,
        querySelectorAll: () => [],
        closest: (sel) => (sel.includes("is-collapsed") && attrs._collapsed ? {{}} : null),
        setAttribute: (k, v) => {{ attrs[k] = v; }},
        focus: () => {{}},
        _attrs: attrs,
    }};
}}

const domIds = [
    "bulkSelectionBar", "btnBulkModeToggle", "bulkSelectedCount", "btnOpenBulkEditModal",
    "btnBulkDeleteSelected", "btnBulkSelectAll", "bulkQuickIpSelect", "bulkQuickCatSelect",
    "bulkIpChips", "bulkEditModal", "bulkModalCountPill", "bulkTypeSummaryBadges",
    "bulkTabPaths", "bulkTabRule", "bulkFieldTarget", "bulkFieldType", "bulkFieldTunnelIface",
    "bulkFieldIngressIface", "bulkFieldEnabled", "bulkFieldPortMode", "bulkFieldPort",
    "bulkFieldProxyProto", "bulkFieldIsRelay", "bulkRuleProto", "bulkRuleOverride",
    "bulkRulePolicy", "bulkPolicyDescBox", "bulkPolicyParamsBox", "bulkAdvancedDetails",
    "bulkSkipIncompatible", "bulkDestAction", "bulkMatchMode", "bulkMatchIpSelect",
    "bulkMatchPriority", "bulkMatchModeGroup", "bulkMatchIpGroup", "bulkMatchPrioGroup",
    "bulkInsertPosGroup", "bulkQuickGrid", "bulkDestFieldsGrid", "bulkScopeHint",
    "bulkPreviewStats", "bulkPreviewList", "bulkPreviewConflictHint", "btnApplyBulkEdit",
    "bulkAdvActiveBadge", "bulkTabPathsBadge", "bulkTabRuleBadge", "bulkTargetIpDatalist",
    "bulkKeepSelection", "rulesContainer"
];
const elements = new Map(domIds.map(id => [id, makeEl(id, id.includes("Select") ? "select" : "div")]));
const cardEls = [
    makeEl("rule-card-r1", "div", false),
    makeEl("rule-card-r2", "div", false),
    makeEl("rule-card-r3", "div", true),
    makeEl("rule-card-r4", "div", false),
];
cardEls.forEach(c => elements.set(c.id, c));

globalThis.document = {{
    getElementById: (id) => elements.get(id) || null,
    querySelectorAll: (sel) => {{
        if (sel === '#rulesContainer [id^="rule-card-"]') return cardEls;
        return [];
    }},
    addEventListener: () => {{}},
}};
globalThis.window = globalThis;
globalThis.addEventListener = () => {{}};
globalThis.removeEventListener = () => {{}};
globalThis.dispatchEvent = () => true;
globalThis.location = {{ pathname: "/", search: "", origin: "http://127.0.0.1" }};
globalThis.requestAnimationFrame = (cb) => cb();

const stateMod = await import("{state_uri}");
const rulesMod = await import("{rules_uri}");
const bulkMod = await import("{bulk_uri}");

const sampleRules = [
    {{ id: "r1", port: 443, category: "A", destinations: [{{ priority: 1, type: "haproxy", target: "10.88.1.2" }}] }},
    {{ id: "r2", port: 8443, category: "A", destinations: [{{ priority: 1, type: "nftables", target: "10.88.1.3", lb_enabled: true, lb_targets: [{{ target: "10.88.1.2" }}, {{ target: "10.88.1.4" }}] }}] }},
    {{ id: "r4", port: 2053, category: "B", destinations: [{{ priority: 1, type: "haproxy", target: "2001:db8::1" }}] }},
];
stateMod.setCurrentRules(sampleRules);
stateMod.setLastNetwork({{ tunnel_interfaces: [{{ name: "gre1", type: "GRE", ip: "10.88.1.1", peer_ip: "10.88.1.2", state: "UP" }}], server_ips: [], primary_interface: "eth0" }});

// 1. collectTargetIpIndex deduplicates across LB pool and sorts by rule count
const idx = bulkMod.collectTargetIpIndex(sampleRules);
assert.equal(idx[0].ip, "10.88.1.2");
assert.equal(idx[0].count, 2);

// 2. getVisibleRuleIdsInDom skips collapsed card r3
const visible = rulesMod.getVisibleRuleIdsInDom();
assert.deepEqual(visible, ["r1", "r2", "r4"]);

// 3. Shift+Click range selection selects visible range [r1..r4] cleanly
rulesMod.setBulkModeActive(true);
rulesMod.clearSelectedRuleIds();
rulesMod.toggleRuleSelection("r1");
rulesMod.toggleRuleSelection("r4", {{ shiftKey: true, stopPropagation: () => {{}} }});
assert.deepEqual(rulesMod.getSelectedRuleIds().sort(), ["r1", "r2", "r4"]);

// 4. Smart default scope: mixed IPs -> by_priority (#1); single shared IP -> by_ip
bulkMod.openBulkEditModal("");
assert.equal(elements.get("bulkMatchMode").value, "by_priority");
rulesMod.setSelectedRuleIds(["r4"]);
bulkMod.openBulkEditModal("");
assert.equal(elements.get("bulkMatchMode").value, "by_ip");

// 5. Out-of-order preview abort/sequence guard drops stale response
let resolvers = [];
let abortCount = 0;
globalThis.AbortController = class {{
    constructor() {{ this.signal = {{ aborted: false }}; }}
    abort() {{ this.signal.aborted = true; abortCount += 1; }}
}};
globalThis.fetch = () => new Promise((resolve) => resolvers.push(resolve));
elements.get("bulkFieldTarget").value = "10.88.9.9";
bulkMod.scheduleBulkPreview();
await new Promise(r => setTimeout(r, 240));
elements.get("bulkFieldTarget").value = "10.88.9.10";
bulkMod.scheduleBulkPreview();
await new Promise(r => setTimeout(r, 240));
assert.equal(abortCount, 1);
assert.equal(resolvers.length, 2);
// Resolve stale request #1 with an error AFTER request #2 started, then resolve #2 with ready=1
resolvers[0]({{ ok: true, json: async () => ({{ ok: true, can_apply: false, summary: {{ ready_count: 0, unchanged_count: 0, error_count: 1 }}, results: [] }}) }});
resolvers[1]({{ ok: true, json: async () => ({{ ok: true, can_apply: true, summary: {{ ready_count: 1, unchanged_count: 0, error_count: 0 }}, results: [{{ rule_id: "r4", port: 2053, status: "ready", notes: ["ok"] }}] }}) }});
await new Promise(r => setTimeout(r, 20));
assert.equal(elements.get("btnApplyBulkEdit").disabled, false);
"""
        proc = subprocess.run(
            [node_bin, "--input-type=module", "-e", js_script],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"JS bulk_edit unit tests failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")



if __name__ == "__main__":
    unittest.main()
