#!/usr/bin/env python3
"""
Unit tests for XForwarder Multi-Mode Failover Policies:
1. outage_only: never leaves P1 unless 100% failed; auto-failbacks regardless of P1 latency; backup-to-backup escape.
2. threshold: custom max_loss_pct / max_latency_ms (OR/AND), breach confirmation, require_better_backup, recovery hysteresis.
3. sticky_primary: ignores latency on P1, switches on >=10% sustained loss, instant failback on <=1% loss.
4. best_quality: disables P1 latency lock, prefers lowest latency/jitter with shorter hold/confirm.
5. zero_loss: tolerates high latency, switches fast on >=10% packet loss.
6. Per-rule isolation when sharing the same target IP in XForwarderEngine._evaluate_rule.
7. Config migration, validation, bulk edit, and export preservation.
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
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.route_quality import (
    decide_route,
    resolve_rule_policy,
    validate_failover_policy_config,
    normalize_failover_policy_and_params,
)
from core.config_manager import (
    migrate_and_normalize_config,
    validate_rule,
    apply_bulk_rules_patch,
    export_config_data,
)
from core.auth import generate_api_key, hash_password
from core.engine import XForwarderEngine
from core.web_server import XForwarderWebHandler


class TestFailoverPolicies(unittest.TestCase):

    def test_outage_only_holds_through_high_ping_and_partial_loss(self):
        now = 1000.0
        rule_state = {"failover_policy": "outage_only", "failover_params": {"recovery_confirm_seconds": 30}}
        config = {"min_hold_seconds": 600, "max_primary_latency_ms": 150}

        # P1 has 50% packet loss and 500ms ping (status=critical), NOT 100% failed
        dest_metrics = {
            1: {"status": "critical", "short_loss": 50.0, "long_loss": 50.0, "short_score": 1500.0, "long_score": 1500.0, "short_latency_ms": 500.0, "fill_ratio": 1.0},
            2: {"status": "healthy", "short_loss": 0.0, "long_loss": 0.0, "short_score": 40.0, "long_score": 40.0, "short_latency_ms": 40.0, "fill_ratio": 1.0},
        }
        target, reason, pending = decide_route(rule_state, dest_metrics, current_active=1, config=config, now=now)
        self.assertEqual(target, 1)
        self.assertEqual(reason, "hold")
        self.assertEqual(pending, 0)

        # Now P1 is 100% failed -> immediate switch to P2
        dest_metrics[1] = {"status": "failed", "short_loss": 100.0, "long_loss": 100.0, "short_score": 3000.0, "long_score": 3000.0, "fill_ratio": 1.0}
        target, reason, pending = decide_route(rule_state, dest_metrics, current_active=1, config=config, now=now + 10)
        self.assertEqual(target, 2)
        self.assertEqual(reason, "critical")

        # P1 recovers to alive with 240ms latency (>150ms!) -> outage_only must still failback after recovery_confirm_seconds!
        dest_metrics[1] = {"status": "healthy", "short_loss": 0.0, "long_loss": 0.0, "short_score": 240.0, "long_score": 240.0, "short_latency_ms": 240.0, "fill_ratio": 1.0}
        t1, r1, rem1 = decide_route(rule_state, dest_metrics, current_active=2, config=config, now=now + 20)
        self.assertEqual(t1, 2)
        self.assertEqual(r1, "pending")
        self.assertEqual(rem1, 30)

        t2, r2, rem2 = decide_route(rule_state, dest_metrics, current_active=2, config=config, now=now + 50)
        self.assertEqual(t2, 1)
        self.assertEqual(r2, "failback_recovery")
        self.assertEqual(rem2, 0)

    def test_threshold_or_and_hysteresis_and_better_backup_guard(self):
        now = 2000.0
        config = {"min_hold_seconds": 600, "hysteresis_percent": 20, "switch_confirm_seconds": 120}
        rule_state = {
            "failover_policy": "threshold",
            "failover_params": {
                "max_loss_pct": 20.0,
                "max_latency_ms": 200,
                "condition_mode": "or",
                "breach_confirm_seconds": 30,
                "recovery_confirm_seconds": 30,
                "require_better_backup": True,
            },
            "last_switch_time": now - 10.0,  # Inside 600s min_hold (must bypass!)
        }

        # Case A: P1=210ms (>200ms) and P2=190ms (not 20% better, but cleaner than 210ms) -> switches after 30s!
        dm = {
            1: {"status": "healthy", "short_loss": 0.0, "long_loss": 0.0, "short_latency_ms": 210.0, "short_score": 210.0, "long_score": 210.0, "fill_ratio": 0.5},
            2: {"status": "healthy", "short_loss": 0.0, "long_loss": 0.0, "short_latency_ms": 190.0, "short_score": 190.0, "long_score": 190.0, "fill_ratio": 0.5},
        }
        t1, r1, rem1 = decide_route(rule_state, dm, 1, config, now=now)
        self.assertEqual((t1, r1, rem1), (1, "pending", 30))

        t2, r2, rem2 = decide_route(rule_state, dm, 1, config, now=now + 30)
        self.assertEqual((t2, r2, rem2), (2, "sla_breach", 0))

        # Case B: Recovery hysteresis: P1=190ms (> 200*0.85=170ms) -> stay on P2 (do not flap!)
        dm[1]["short_latency_ms"] = 190.0
        t3, r3, _ = decide_route(rule_state, dm, 2, config, now=now + 40)
        self.assertEqual((t3, r3), (2, "hold"))

        # P1=160ms (<= 170ms) -> starts recovery confirm, then returns to P1
        dm[1]["short_latency_ms"] = 160.0
        t4, r4, _ = decide_route(rule_state, dm, 2, config, now=now + 50)
        self.assertEqual((t4, r4), (2, "pending"))
        t5, r5, _ = decide_route(rule_state, dm, 2, config, now=now + 80)
        self.assertEqual((t5, r5), (1, "failback_recovery"))

        # Case C: Guard against switching to a worse backup (P1=25% loss, P2=35% loss) -> hold P1
        dm_worse = {
            1: {"status": "degraded", "short_loss": 25.0, "long_loss": 25.0, "short_latency_ms": 90.0, "short_score": 590.0, "long_score": 590.0},
            2: {"status": "critical", "short_loss": 35.0, "long_loss": 35.0, "short_latency_ms": 80.0, "short_score": 780.0, "long_score": 780.0},
        }
        t6, r6, _ = decide_route(rule_state, dm_worse, 1, config, now=now + 100)
        self.assertEqual((t6, r6), (1, "hold"))

    def test_threshold_and_mode_requires_both_metrics(self):
        now = 3000.0
        rule_state = {
            "failover_policy": "threshold",
            "failover_params": {
                "max_loss_pct": 20.0,
                "max_latency_ms": 200,
                "condition_mode": "and",
                "breach_confirm_seconds": 0,
            },
        }
        # Only latency breached (250ms), loss is 5% -> AND mode holds
        dm = {
            1: {"status": "healthy", "short_loss": 5.0, "short_latency_ms": 250.0, "short_score": 350.0},
            2: {"status": "healthy", "short_loss": 0.0, "short_latency_ms": 60.0, "short_score": 60.0},
        }
        t1, r1, _ = decide_route(rule_state, dm, 1, {}, now=now)
        self.assertEqual((t1, r1), (1, "hold"))

        # Both breached -> switches immediately
        dm[1]["short_loss"] = 22.0
        t2, r2, _ = decide_route(rule_state, dm, 1, {}, now=now + 5)
        self.assertEqual((t2, r2), (2, "sla_breach"))

    def test_sticky_primary_best_quality_and_zero_loss(self):
        now = 4000.0
        # 1) sticky_primary: ignores 280ms latency on P1 when loss is 0%
        rs_sticky = {"failover_policy": "sticky_primary"}
        dm_lat = {
            1: {"status": "healthy", "short_loss": 0.0, "long_loss": 0.0, "short_latency_ms": 280.0, "avg_latency_ms": 280.0, "long_score": 280.0, "fill_ratio": 1.0},
            2: {"status": "healthy", "short_loss": 0.0, "long_loss": 0.0, "short_latency_ms": 40.0, "avg_latency_ms": 40.0, "long_score": 40.0, "fill_ratio": 1.0},
        }
        t_st, r_st, _ = decide_route(rs_sticky, dm_lat, 1, {"max_primary_latency_ms": 150}, now=now)
        self.assertEqual((t_st, r_st), (1, "hold"))

        # 2) best_quality: switches from P1 (110ms) to P2 (40ms) even though P1 < 150ms!
        rs_bq = {"failover_policy": "best_quality", "last_switch_time": 0.0}
        dm_bq = {
            1: {"status": "healthy", "short_loss": 0.0, "long_loss": 0.0, "avg_latency_ms": 110.0, "long_score": 110.0, "fill_ratio": 0.5},
            2: {"status": "healthy", "short_loss": 0.0, "long_loss": 0.0, "avg_latency_ms": 40.0, "long_score": 40.0, "fill_ratio": 0.5},
        }
        t_bq1, r_bq1, rem_bq = decide_route(rs_bq, dm_bq, 1, {"switch_confirm_seconds": 45, "min_hold_seconds": 600}, now=now)
        self.assertEqual((t_bq1, r_bq1, rem_bq), (1, "pending", 45))
        t_bq2, r_bq2, _ = decide_route(rs_bq, dm_bq, 1, {"switch_confirm_seconds": 45, "min_hold_seconds": 600}, now=now + 45)
        self.assertEqual((t_bq2, r_bq2), (2, "planned"))

        # 3) zero_loss: switches fast on 12% loss when clean 0% backup exists
        rs_zl = {"failover_policy": "zero_loss", "failover_params": {"breach_confirm_seconds": 15}}
        dm_zl = {
            1: {"status": "degraded", "short_loss": 12.0, "long_loss": 12.0, "short_score": 300.0},
            2: {"status": "healthy", "short_loss": 0.0, "long_loss": 0.0, "short_score": 120.0},
        }
        t_zl1, r_zl1, rem_zl = decide_route(rs_zl, dm_zl, 1, {}, now=now)
        self.assertEqual((t_zl1, r_zl1, rem_zl), (1, "pending", 15))
        t_zl2, r_zl2, _ = decide_route(rs_zl, dm_zl, 1, {}, now=now + 15)
        self.assertEqual((t_zl2, r_zl2), (2, "sla_breach"))

    def test_per_rule_isolation_with_shared_target_ip(self):
        """
        Two rules sharing the exact same P1 IP (198.51.100.10):
        - Rule 443 uses 'outage_only'
        - Rule 8443 uses 'threshold' (max_loss_pct=20)
        At 25% loss (not 100% dead), Rule 443 MUST stay on P1 while Rule 8443 MUST switch to P2.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            state_path = os.path.join(tmpdir, "state.json")
            cfg = {
                "schema_version": 3,
                "default_failover_policy": "balanced",
                "rules": [
                    {
                        "id": "rule-443",
                        "port": 443,
                        "protocol": "tcp",
                        "active_priority": 1,
                        "failover_policy": "outage_only",
                        "destinations": [
                            {"priority": 1, "type": "nftables", "target": "198.51.100.10", "port": 443, "enabled": True},
                            {"priority": 2, "type": "nftables", "target": "198.51.100.20", "port": 443, "enabled": True},
                        ],
                    },
                    {
                        "id": "rule-8443",
                        "port": 8443,
                        "protocol": "tcp",
                        "active_priority": 1,
                        "failover_policy": "threshold",
                        "failover_params": {"max_loss_pct": 20.0, "max_latency_ms": 0, "breach_confirm_seconds": 0},
                        "destinations": [
                            {"priority": 1, "type": "nftables", "target": "198.51.100.10", "port": 8443, "enabled": True},
                            {"priority": 2, "type": "nftables", "target": "198.51.100.20", "port": 8443, "enabled": True},
                        ],
                    },
                ],
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                import json
                json.dump(cfg, f)

            engine = XForwarderEngine(config_path=cfg_path, state_file_path=state_path)
            now = 5000.0
            # Seed shared target history as if 198.51.100.10 had 35% loss (critical!) and 198.51.100.20 is 0% loss
            engine._target_history["198.51.100.10"] = {
                "samples": [[now - 60, 10, 6, 70.0, 2.0], [now - 5, 10, 7, 75.0, 2.0]],
                "short_agg": {"packet_loss": 35.0, "avg_latency_ms": 72.5, "jitter_ms": 3.0, "fill_ratio": 1.0},
                "long_agg": {"packet_loss": 35.0, "avg_latency_ms": 72.5, "jitter_ms": 3.0, "fill_ratio": 1.0},
                "lossy_cycles": 2,
                "status": "critical",
                "reason": "Critical packet loss (35.0%)",
            }
            engine._target_history["198.51.100.20"] = {
                "samples": [[now - 60, 10, 10, 80.0, 1.0], [now - 5, 10, 10, 80.0, 1.0]],
                "short_agg": {"packet_loss": 0.0, "avg_latency_ms": 80.0, "jitter_ms": 1.0, "fill_ratio": 1.0},
                "long_agg": {"packet_loss": 0.0, "avg_latency_ms": 80.0, "jitter_ms": 1.0, "fill_ratio": 1.0},
                "lossy_cycles": 0,
                "status": "healthy",
                "reason": "Clean connectivity",
            }
            probe_cache = {
                "198.51.100.10": {"healthy": True, "packets_sent": 10, "packets_received": 7, "packet_loss": 30.0, "latency_ms": 75.0, "jitter_ms": 2.0},
                "198.51.100.20": {"healthy": True, "packets_sent": 10, "packets_received": 10, "packet_loss": 0.0, "latency_ms": 80.0, "jitter_ms": 1.0},
            }

            with patch.object(engine, "_validate_probe_route", return_value=(True, None, "")), \
                 patch.object(engine, "_hot_toggle_rule_priority"):
                engine.evaluate_rule(engine.config["rules"][0], probe_cache, now=now)
                engine.evaluate_rule(engine.config["rules"][1], probe_cache, now=now)

            self.assertEqual(engine.config["rules"][0]["active_priority"], 1)  # outage_only stays on P1!
            self.assertEqual(engine.config["rules"][1]["active_priority"], 2)  # threshold switches to P2!

    def test_config_migration_validation_bulk_and_export(self):
        # Validation rejects invalid combinations
        ok_bad, _, _, _ = validate_failover_policy_config("threshold", {"max_loss_pct": 0, "max_latency_ms": 0})
        self.assertFalse(ok_bad)

        ok_good, _, pol, params = validate_failover_policy_config("threshold", {"max_loss_pct": 20, "max_latency_ms": 200})
        self.assertTrue(ok_good)
        self.assertEqual(pol, "threshold")
        self.assertEqual(params["max_loss_pct"], 20.0)

        # Inheritance resolution
        resolved = resolve_rule_policy({"failover_policy": "inherit"}, {"default_failover_policy": "outage_only"})
        self.assertEqual(resolved["policy"], "outage_only")
        self.assertEqual(resolved["source"], "global")

        # Migration idempotence
        cfg = {
            "schema_version": 3,
            "default_failover_policy": "threshold",
            "rules": [
                {
                    "id": "rule-443",
                    "port": 443,
                    "protocol": "tcp",
                    "failover_policy": "outage_only",
                    "failover_params": {"recovery_confirm_seconds": 45},
                    "destinations": [{"priority": 1, "type": "haproxy", "target": "2001:db8::10", "port": 443}],
                }
            ],
        }
        m1, _ = migrate_and_normalize_config(cfg)
        _, mod2 = migrate_and_normalize_config(m1)
        self.assertFalse(mod2)

        # Export preserves policy
        exported = export_config_data(m1)
        self.assertEqual(exported["default_failover_policy"], "threshold")
        self.assertEqual(exported["rules"][0]["failover_policy"], "outage_only")

        # Bulk edit applies policy and resets to inherit
        ok_b, code_b, res_b = apply_bulk_rules_patch(
            m1,
            {
                "rule_ids": ["rule-443"],
                "match": {"mode": "rule_only"},
                "dest_action": "update",
                "rule_patch": {"failover_policy": "threshold", "failover_params": {"max_loss_pct": 15, "max_latency_ms": 180}},
            },
            dry_run=True,
        )
        self.assertTrue(ok_b)
        self.assertEqual(code_b, 200)
        self.assertEqual(res_b["summary"]["ready_count"], 1)

        # Rule validation preserves policy
        valid, err = validate_rule(m1["rules"][0])
        self.assertTrue(valid, err)

    def test_validation_error_handling_and_edge_cases(self):
        """Verifies strict rejection of NaN/Inf/booleans/unknown keys and self-healing normalization."""
        bad_cases = [
            ("unknown_mode", None),
            ("outage_only", "not-a-dict"),
            ("threshold", {"unknown_key": 1}),
            ("threshold", {"max_loss_pct": True}),
            ("threshold", {"max_loss_pct": "nan"}),
            ("threshold", {"max_loss_pct": "inf"}),
            ("threshold", {"max_loss_pct": 150}),
            ("threshold", {"max_latency_ms": float("inf")}),
            ("threshold", {"max_latency_ms": True}),
            ("threshold", {"max_latency_ms": 10}),
            ("threshold", {"condition_mode": "xor"}),
            ("threshold", {"breach_confirm_seconds": -5}),
            ("outage_only", {"outage_confirm_seconds": 999}),
            ("threshold", {"require_better_backup": "maybe"}),
            ("threshold", {"max_loss_pct": 0, "max_latency_ms": 0}),
        ]
        for pol, prm in bad_cases:
            ok, msg, _, _ = validate_failover_policy_config(pol, prm, allow_inherit=True)
            self.assertFalse(ok, f"Expected rejection for ({pol}, {prm}), got ok=True")
            self.assertTrue(len(msg) > 0)

        # allow_inherit=False rejects inherit
        ok_inh, _, _, _ = validate_failover_policy_config("inherit", {}, allow_inherit=False)
        self.assertFalse(ok_inh)

        # Self-healing normalizer handles NaN/Inf/out-of-range without raising
        n_pol, n_prm = normalize_failover_policy_and_params(
            "invalid_pol",
            {"max_loss_pct": "nan", "max_latency_ms": 99999, "outage_confirm_seconds": "inf"},
            allow_inherit=False,
        )
        self.assertEqual(n_pol, "balanced")
        self.assertNotIn("max_loss_pct", n_prm)
        self.assertEqual(n_prm["max_latency_ms"], 5000)
        self.assertNotIn("outage_confirm_seconds", n_prm)

    def test_outage_only_confirm_wait_and_backup_escape(self):
        """Tests outage_only outage_confirm_seconds and P2->P3 escape when P1 remains dead."""
        now = 6000.0
        rs = {"failover_policy": "outage_only", "failover_params": {"outage_confirm_seconds": 15, "recovery_confirm_seconds": 20}}
        dm = {
            1: {"status": "failed", "short_loss": 100.0, "short_score": 3000.0},
            2: {"status": "healthy", "short_loss": 0.0, "short_score": 50.0},
            3: {"status": "healthy", "short_loss": 0.0, "short_score": 70.0},
        }
        t1, r1, rem1 = decide_route(rs, dm, 1, {}, now=now)
        self.assertEqual((t1, r1, rem1), (1, "pending", 15))
        t2, r2, _ = decide_route(rs, dm, 1, {}, now=now + 15)
        self.assertEqual((t2, r2), (2, "critical"))

        # While P1 stays failed, P2 turns critical (40% loss) -> escapes to healthy P3
        dm[2] = {"status": "critical", "short_loss": 40.0, "short_score": 900.0}
        t3, r3, _ = decide_route(rs, dm, 2, {}, now=now + 20)
        self.assertEqual((t3, r3), (3, "critical"))

    def test_threshold_backup_breach_failback_with_minor_p1_noise(self):
        """If backup P2 breaches latency (250ms) and P1 is below SLA (185ms, 1% loss), failback to P1."""
        now = 7000.0
        rs = {
            "failover_policy": "threshold",
            "failover_params": {
                "max_loss_pct": 20.0,
                "max_latency_ms": 200,
                "breach_confirm_seconds": 10,
                "recovery_confirm_seconds": 30,
            },
        }
        dm = {
            1: {"status": "healthy", "short_loss": 1.0, "short_latency_ms": 185.0, "short_score": 205.0},
            2: {"status": "healthy", "short_loss": 0.0, "short_latency_ms": 250.0, "short_score": 250.0},
        }
        t1, r1, rem1 = decide_route(rs, dm, 2, {}, now=now)
        self.assertEqual((t1, r1, rem1), (2, "pending", 10))
        t2, r2, _ = decide_route(rs, dm, 2, {}, now=now + 10)
        self.assertEqual((t2, r2), (1, "failback_recovery"))

    def test_http_rest_api_settings_rules_and_bulk_policy(self):
        """End-to-end HTTP REST API test for settings, rule policy preservation, bulk apply & OpenAPI."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            state_path = os.path.join(tmpdir, "state.json")
            admin_raw, admin_rec = generate_api_key("Admin", scope="admin")
            write_raw, write_rec = generate_api_key("Writer", scope="write")

            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "schema_version": 3,
                    "web": {
                        "bind_host": "127.0.0.1",
                        "port": 8090,
                        "secret_path": "xfwd-admin",
                        "auth": {"username": "admin", "password_hash": hash_password("Pass1234!")},
                        "api_keys": [admin_rec, write_rec],
                    },
                    "rules": [],
                }, f)
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump({"runtime": {"rules_state": {}, "recent_switches": []}}, f)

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

            def call_api(method, path, body=None, key=admin_raw):
                data = json.dumps(body).encode("utf-8") if body is not None else None
                hdrs = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
                if body is not None:
                    hdrs["Content-Type"] = "application/json"
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=hdrs)
                try:
                    with urllib.request.urlopen(req, timeout=5.0) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    try:
                        return e.code, json.loads(e.read().decode("utf-8"))
                    finally:
                        e.close()

            try:
                with patch("core.web_server.sync_rules_and_notify", return_value=(True, [])), \
                     patch("core.web_server._safe_flush_port_conntrack"), \
                     patch("core.web_server.is_port_in_use_by_external_service", return_value=False):

                    # 1. Invalid global policy -> 400; write key -> 403
                    c_forb, _ = call_api("PATCH", "/api/v1/settings", {"default_failover_policy": "outage_only"}, key=write_raw)
                    self.assertEqual(c_forb, 403)
                    c_bad, _ = call_api("PATCH", "/api/v1/settings", {"default_failover_policy": "bogus"})
                    self.assertEqual(c_bad, 400)

                    # 2. Valid global policy update
                    c_ok, st_res = call_api("PATCH", "/api/v1/settings", {
                        "default_failover_policy": "threshold",
                        "default_failover_params": {"max_loss_pct": 20, "max_latency_ms": 200},
                    })
                    self.assertEqual(c_ok, 200)
                    self.assertEqual(st_res["settings"]["default_failover_policy"], "threshold")

                    # 3. Create two rules and bulk-apply outage_only then reset to inherit
                    for r_port in (443, 8443):
                        c_cr, _ = call_api("POST", "/api/v1/rules", {
                            "port": r_port,
                            "protocol": "tcp",
                            "failover_policy": "outage_only",
                            "failover_params": {"recovery_confirm_seconds": 45},
                            "destinations": [
                                {"priority": 1, "type": "nftables", "target": "198.51.100.10", "port": r_port},
                                {"priority": 2, "type": "nftables", "target": "198.51.100.20", "port": r_port},
                            ],
                        }, key=write_raw)
                        self.assertEqual(c_cr, 201)

                    c_bulk, bulk_res = call_api("POST", "/api/v1/rules/bulk-edit", {
                        "rule_ids": ["rule-443", "rule-8443"],
                        "match": {"mode": "rule_only"},
                        "dest_action": "update",
                        "rule_patch": {"failover_policy": "zero_loss", "failover_params": {"breach_confirm_seconds": 25}},
                    }, key=write_raw)
                    self.assertEqual(c_bulk, 200)
                    self.assertEqual(bulk_res["updated_count"], 2)

                    c_get, g_res = call_api("GET", "/api/v1/rules/rule-443")
                    self.assertEqual(c_get, 200)
                    self.assertEqual(g_res["rule"]["failover_policy"], "zero_loss")
                    self.assertEqual(g_res["rule"]["failover_params"]["breach_confirm_seconds"], 25)

                    # Bulk reset back to inherit global
                    c_rst, rst_res = call_api("POST", "/api/v1/rules/bulk-edit", {
                        "rule_ids": ["rule-443", "rule-8443"],
                        "match": {"mode": "rule_only"},
                        "dest_action": "update",
                        "rule_patch": {"failover_policy": "inherit", "failover_params": {}},
                    }, key=write_raw)
                    self.assertEqual(c_rst, 200)
                    self.assertEqual(rst_res["updated_count"], 2)
                    c_get2, g_res2 = call_api("GET", "/api/v1/rules/rule-443")
                    self.assertEqual(c_get2, 200)
                    self.assertNotIn("failover_policy", g_res2["rule"])

                    # 4. OpenAPI schema exposes failover_policy & default_failover_policy
                    c_oa, oa_res = call_api("GET", "/api/v1/openapi.json")
                    self.assertEqual(c_oa, 200)
                    self.assertIn("failover_policy", oa_res["components"]["schemas"]["Rule"]["properties"])
                    self.assertIn("default_failover_policy", oa_res["components"]["schemas"]["GlobalSettings"]["properties"])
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


if __name__ == "__main__":
    unittest.main()
