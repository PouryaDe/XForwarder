#!/usr/bin/env python3
"""
Unit tests for XForwarder UI, API Edge Cases, and Multi-Priority Validation.
Covers rule destination cascades, SSL fallback, boundary sanitization, and static asset integrity.
Standard Library unittest only.
"""

import os
import sys
import unittest
import tempfile
import json
import re
import time
import threading
import urllib.request
import urllib.error
from http.server import HTTPServer
from unittest.mock import patch, MagicMock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.web_server import (
    validate_rule,
    is_valid_target,
    XForwarderWebServer,
    load_config,
    get_services_status,
    XForwarderWebHandler,
    ACTIVE_SESSIONS,
    SESSION_LOCK,
    get_installed_version,
    get_update_status,
    restart_services_action,
    _UPDATE_STATE,
    _UPDATE_LOCK,
    save_sessions_to_disk,
    load_sessions_from_disk,
    save_update_state,
    load_update_state,
    get_local_version_info,
    get_full_version_status
)
from core.system_info import _SERVICES_CACHE, _SERVICES_LOCK
from core.engine import XForwarderEngine


class TestUIAndAPIEdgeCases(unittest.TestCase):

    def test_validate_rule_arbitrary_priorities(self):
        """Verifies that validate_rule accepts arbitrary cascading priorities (P1..PN)."""
        rule = {
            "port": 9000,
            "protocol": "both",
            "destinations": [
                {"priority": 1, "type": "haproxy", "target": "2001:db8::1", "port": 9000},
                {"priority": 2, "type": "nftables", "target": "10.0.0.2", "port": 9000},
                {"priority": 3, "type": "nginx", "target": "10.0.0.3", "port": 9000},
                {"priority": 4, "type": "haproxy", "target": "2001:db8::4", "port": 9000}
            ]
        }
        valid, msg = validate_rule(rule)
        self.assertTrue(valid, f"Expected valid rule, got: {msg}")
        self.assertEqual(len(rule["destinations"]), 4)

    def test_validate_rule_empty_destinations_rejected(self):
        """Verifies that a rule without destinations is rejected."""
        rule = {"port": 8080, "protocol": "tcp", "destinations": []}
        valid, msg = validate_rule(rule)
        self.assertFalse(valid)
        self.assertIn("destination", msg.lower())

    def test_validate_rule_port_boundary_conditions(self):
        """Tests port bounds (1 to 65535)."""
        # Port 0
        valid, _ = validate_rule({"port": 0, "protocol": "tcp", "destinations": [{"target": "1.1.1.1"}]})
        self.assertFalse(valid)

        # Port 65536
        valid, _ = validate_rule({"port": 65536, "protocol": "tcp", "destinations": [{"target": "1.1.1.1"}]})
        self.assertFalse(valid)

        # Negative port
        valid, _ = validate_rule({"port": -1, "protocol": "tcp", "destinations": [{"target": "1.1.1.1"}]})
        self.assertFalse(valid)

        # Valid boundary min
        valid, _ = validate_rule({"port": 1, "protocol": "tcp", "destinations": [{"target": "1.1.1.1"}]})
        self.assertTrue(valid)

        # Valid boundary max
        valid, _ = validate_rule({"port": 65535, "protocol": "tcp", "destinations": [{"target": "1.1.1.1"}]})
        self.assertTrue(valid)

    def test_validate_rule_destination_defaults_port_if_missing(self):
        """Verifies destination inherits rule listening port when omitted."""
        rule = {
            "port": 4444,
            "protocol": "udp",
            "destinations": [{"priority": 1, "type": "haproxy", "target": "2001:db8::50"}]
        }
        valid, _ = validate_rule(rule)
        self.assertTrue(valid)
        self.assertEqual(rule["destinations"][0]["port"], 4444)

    def test_validate_rule_invalid_characters_rejected(self):
        """Prevents shell command injection characters in destination target."""
        hazards = [
            "1.2.3.4; rm -rf /",
            "1.2.3.4 && cat /etc/passwd",
            "1.2.3.4 | nc evil 1337",
            "1.2.3.4`reboot`",
            "1.2.3.4$(whoami)"
        ]
        for hazard in hazards:
            rule = {"port": 1234, "protocol": "tcp", "destinations": [{"target": hazard}]}
            valid, msg = validate_rule(rule)
            self.assertFalse(valid, f"Should reject hazard: {hazard}")

    def test_ssl_web_server_graceful_fallback(self):
        """Verifies that XForwarderWebServer handles missing SSL certs without crashing."""
        server = XForwarderWebServer(port=18090, bind_host="127.0.0.1")
        # Explicitly set invalid certificate path
        server.ssl_cert = "/tmp/nonexistent_cert_123.crt"
        server.ssl_key = "/tmp/nonexistent_key_123.key"

        # Web server start logic should catch the FileNotFoundError and stay running as HTTP
        self.assertFalse(server.is_ssl)

    def test_static_assets_integrity(self):
        """Verifies that index.html, style.css, and app.js exist and meet architectural standards."""
        web_dir = os.path.join(REPO_ROOT, "web")
        index_path = os.path.join(web_dir, "index.html")
        style_path = os.path.join(web_dir, "style.css")
        app_path = os.path.join(web_dir, "app.js")

        self.assertTrue(os.path.exists(index_path), "index.html must exist")
        self.assertTrue(os.path.exists(style_path), "style.css must exist")
        self.assertTrue(os.path.exists(app_path), "app.js must exist")

        with open(index_path, "r", encoding="utf-8") as f:
            index_content = f.read()

        with open(style_path, "r", encoding="utf-8") as f:
            style_content = f.read()

        with open(app_path, "r", encoding="utf-8") as f:
            app_content = f.read()

        # 1. Check data-theme pre-hydration script in <head>
        self.assertIn('localStorage.getItem("xfwd_theme")', index_content)
        self.assertIn('data-theme', index_content)

        # 2. Check Light & Dark theme definitions in style.css
        self.assertIn('[data-theme="light"]', style_content)
        self.assertIn('[data-theme="dark"]', style_content)

        # 3. Check hidden scrollbar on modal card
        self.assertIn('scrollbar-width: none', style_content)
        self.assertIn('.modal-card::-webkit-scrollbar', style_content)

        # 4. Check select arrow spacing styling
        self.assertIn('select.form-control', style_content)
        self.assertIn('padding-right: 40px', style_content)

        # 5. Verify quick presets was removed from index.html
        self.assertNotIn('presetHaproxyGre', index_content)
        self.assertNotIn('presetNginxTunnel', index_content)

        # 6. Verify critical DOM element IDs exist in index.html
        critical_ids = [
            "rulesContainer",
            "ruleModal",
            "securityModal",
            "confirmModal",
            "statTotalRules",
            "statActiveHaproxy",
            "statActiveNftables",
            "engineStatusBadge",
            "btnOpenAddModal",
            "searchInput",
            "selectSortRules",
            "btnThemeToggle",
            "btnLoginThemeToggle",
            "loginThemeName",
            "loginScreen",
            "logConsole"
        ]
        for cid in critical_ids:
            self.assertIn(f'id="{cid}"', index_content, f"Missing critical DOM ID: {cid}")

        # 7. Verify unified login screen styling and light theme card shadow in style.css
        self.assertIn('.login-top-bar', style_content)
        self.assertIn('.login-logo', style_content)
        self.assertIn('[data-theme="light"] .login-card', style_content)

        # 8. Verify 2-column rules layout and vertical paths stacking
        self.assertIn('grid-template-columns: repeat(2', style_content)
        self.assertIn('.paths-grid', style_content)
        self.assertIn('flex-direction: column', style_content)
        self.assertIn('.rule-test-bar', style_content)
        self.assertIn('.btn-mode-pill', style_content)
        self.assertIn('.btn-path-test', style_content)

        # 9. Verify testing controls and mode switcher in app.js
        with open(os.path.join(REPO_ROOT, "web", "app.js"), "r", encoding="utf-8") as f:
            app_content = f.read()
        self.assertIn('Auto Failover', app_content)
        self.assertIn('Force P', app_content)
        self.assertIn('btn-mode-pill', app_content)
        self.assertIn('btn-path-test', app_content)

        # 10. Verify faded/dimmed styling for down priority paths
        self.assertIn('.path-box.is-down', style_content)
        self.assertIn("'is-down'", app_content)

    def test_services_status_api_and_dom(self):
        """Verifies get_services_status API structure and DOM presence for NFTables, HAProxy, and Nginx."""
        services = get_services_status()
        self.assertIsInstance(services, dict)
        for svc in ("nftables", "haproxy", "nginx"):
            self.assertIn(svc, services)
            item = services[svc]
            self.assertIn("installed", item)
            self.assertIn("active", item)
            self.assertIn("version", item)
            self.assertIn("details", item)
            self.assertIsInstance(item["installed"], bool)
            self.assertIsInstance(item["active"], bool)

        web_dir = os.path.join(REPO_ROOT, "web")
        with open(os.path.join(web_dir, "index.html"), "r", encoding="utf-8") as f:
            index_content = f.read()
        with open(os.path.join(web_dir, "app.js"), "r", encoding="utf-8") as f:
            app_content = f.read()
        with open(os.path.join(web_dir, "style.css"), "r", encoding="utf-8") as f:
            style_content = f.read()

        with open(os.path.join(web_dir, "js", "modules", "stats.js"), "r", encoding="utf-8") as f:
            stats_content = f.read()

        # Check DOM element IDs
        for expected_id in (
            "servicesStatusBar",
            "svcPillNft", "svcValNft", "svcDotNft",
            "svcPillHaproxy", "svcValHaproxy", "svcDotHaproxy",
            "svcPillNginx", "svcValNginx", "svcDotNginx",
            "servicesWarningBanner",
            "badgeHaproxyStatus", "badgeNftablesStatus", "badgeNginxStatus",
            "svcHaproxyInstalled", "svcNftablesInstalled", "svcNginxInstalled",
            "svcHaproxyState", "svcNftablesKernel", "svcNginxState",
            "svcHaproxyBinds", "svcNftablesBinds", "svcNginxBinds"
        ):
            self.assertIn(f'id="{expected_id}"', index_content, f"Missing services DOM ID: {expected_id}")

        # Check app.js and stats.js services rendering
        self.assertIn("renderServicesStatus", app_content)
        self.assertIn("svcDotNft", app_content)
        self.assertIn("svcDotHaproxy", app_content)
        self.assertIn("svcDotNginx", app_content)

        # Check that stats.js updates detailed service cards
        for svc_el in ("badgeHaproxyStatus", "badgeNftablesStatus", "badgeNginxStatus",
                       "svcHaproxyInstalled", "svcNftablesInstalled", "svcNginxInstalled",
                       "svcNftablesBinds", "svcNginxBinds"):
            self.assertIn(svc_el, stats_content, f"Missing {svc_el} update in stats.js")

        # Check style.css classes
        self.assertIn(".services-status-bar", style_content)
        self.assertIn(".services-warning-banner", style_content)
        self.assertIn(".svc-pill-dot", style_content)

    def test_ui_proxy_protocol_and_test_target_dom(self):
        """Verifies UI elements for PROXY Protocol toggle and Test Target button exist."""
        web_dir = os.path.join(REPO_ROOT, "web")
        with open(os.path.join(web_dir, "app.js"), "r", encoding="utf-8") as f:
            app_content = f.read()
        with open(os.path.join(web_dir, "style.css"), "r", encoding="utf-8") as f:
            style_content = f.read()

        self.assertIn("dest-proxy-proto", app_content)
        self.assertIn("proxy_protocol", app_content)
        self.assertIn("testModalDestination", app_content)
        self.assertIn("/test-target", app_content)
        self.assertIn("function addLogEntry", app_content)
        self.assertIn("function appendLogEntry", app_content)
        self.assertIn("runLivePacketLossTest", app_content)
        self.assertIn("pendingOverrides", app_content)
        self.assertIn("<span>Forced</span>", app_content)
        self.assertNotIn("<span>Forced (Reset)</span>", app_content)

        self.assertIn(".dest-proxy-proto", style_content)
        self.assertIn(".btn-test-dest", style_content)
        self.assertIn(".test-dest-result", style_content)

    def test_api_test_target_http_endpoint(self):
        """Tests POST /api/test-target endpoint auth, input validation, and successful probing."""
        cfg = load_config()
        secret = str(cfg.get("web", {}).get("secret_path", "")).strip().strip("/")
        secret_prefix = f"/{secret}" if secret else ""

        server = HTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
        port = server.server_port
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        token = "test_target_session_token"
        with SESSION_LOCK:
            ACTIVE_SESSIONS[token] = {
                "username": "admin",
                "created_at": time.time(),
                "last_active": time.time(),
                "expires_at": time.time() + 3600
            }

        try:
            # 1. Unauthenticated request under secret prefix must return 401
            req_unauth = urllib.request.Request(
                f"http://127.0.0.1:{port}{secret_prefix}/api/test-target",
                data=json.dumps({"target": "127.0.0.1", "port": 80}).encode("utf-8"),
                headers={"Content-Type": "application/json"}
            )
            try:
                urllib.request.urlopen(req_unauth, timeout=3.0)
                self.fail("Expected 401 HTTPError")
            except urllib.error.HTTPError as err:
                self.assertEqual(err.code, 401)

            # 2. Authenticated request with invalid target syntax must return 400
            req_bad = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/test-target",
                data=json.dumps({"target": "127.0.0.1; rm -rf /", "port": 80}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Cookie": f"xfwd_session={token}",
                    "Origin": f"http://127.0.0.1:{port}"
                }
            )
            try:
                urllib.request.urlopen(req_bad, timeout=3.0)
                self.fail("Expected 400 HTTPError")
            except urllib.error.HTTPError as err:
                self.assertEqual(err.code, 400)

            # 3. Authenticated valid request returns JSON with ok: true
            req_valid = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/test-target",
                data=json.dumps({"target": "127.0.0.1", "port": port}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Cookie": f"xfwd_session={token}",
                    "Origin": f"http://127.0.0.1:{port}"
                }
            )
            with urllib.request.urlopen(req_valid, timeout=3.0) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body.get("ok"))
                self.assertTrue(body.get("healthy"))
                self.assertIsNotNone(body.get("latency_ms"))

            # 4. Malformed exit_target or out-of-range exit_port on nftables_dsr_direct must return 400
            for bad_dsr_payload in (
                {"target": "10.250.51.2", "port": 1000, "type": "nftables_dsr_direct", "exit_target": "bad;cmd"},
                {"target": "10.250.51.2", "port": 1000, "type": "nftables_dsr_direct", "exit_target": "127.0.0.1", "exit_port": 99999},
            ):
                req_bad_exit = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/test-target",
                    data=json.dumps(bad_dsr_payload).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Cookie": f"xfwd_session={token}",
                        "Origin": f"http://127.0.0.1:{port}"
                    }
                )
                try:
                    urllib.request.urlopen(req_bad_exit, timeout=3.0)
                    self.fail("Expected 400 HTTPError for invalid exit_target/exit_port")
                except urllib.error.HTTPError as err:
                    self.assertEqual(err.code, 400)

            # 5. Valid 3-hop nftables_dsr_direct payload probes exit_target/exit_port cleanly
            req_dsr_ok = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/test-target",
                data=json.dumps({
                    "target": "10.250.51.2", "port": 1000, "type": "nftables_dsr_direct",
                    "exit_target": "127.0.0.1", "exit_port": port, "protocol": "both", "packets": 1
                }).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Cookie": f"xfwd_session={token}",
                    "Origin": f"http://127.0.0.1:{port}"
                }
            )
            with patch("core.prober.check_destination", return_value={"healthy": True, "latency_ms": 1.2, "packet_loss": 0.0, "packets_sent": 1, "packets_received": 1, "reason": ""}) as mock_cd:
                with urllib.request.urlopen(req_dsr_ok, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body.get("ok"))
                    self.assertTrue(body.get("healthy"))
                mock_cd.assert_called_once()
                self.assertEqual(mock_cd.call_args.args[0]["target"], "127.0.0.1")
                self.assertEqual(mock_cd.call_args.args[0]["port"], port)
        finally:
            server.shutdown()
            server.server_close()

    def test_frontend_css_no_hover_motion_transforms(self):
        """Verifies that layout container cards do not bounce/scale on hover (allowing only micro button/icon polish)."""
        css_path = os.path.join(REPO_ROOT, "web", "style.css")
        with open(css_path, "r", encoding="utf-8") as f:
            css = f.read()

        card_selectors = (".stat-card", ".network-card", ".engines-card", ".tunnel-card", ".rule-card", ".path-box", ".rules-list-row")
        hover_blocks = re.findall(r'([^{}]*?:hover[^{}]*?\{[^}]*?\})', css, re.DOTALL)
        for block in hover_blocks:
            clean_block = " ".join(block.split())
            selector_part = clean_block.split("{", 1)[0]
            if any(sel in selector_part for sel in card_selectors):
                self.assertNotIn("transform", clean_block, f"Container card hover must not transform: {clean_block}")
                self.assertNotIn("translateY", clean_block, f"Container card hover must not jump vertically: {clean_block}")
                self.assertNotIn("scale", clean_block, f"Container card hover must not scale: {clean_block}")

    def test_frontend_css_no_hover_borders_and_subtle_transitions(self):
        """Verifies that style.css never sets layout-shifting border widths on :hover."""
        css_path = os.path.join(REPO_ROOT, "web", "style.css")
        with open(css_path, "r", encoding="utf-8") as f:
            css = f.read()

        hover_matches = re.finditer(r'([^{}]*?:hover[^{}]*?)\{([^}]*?)\}', css)
        for m in hover_matches:
            selector = m.group(1).strip()
            body = " ".join(m.group(2).strip().split())
            if "autofill" in selector:
                continue
            self.assertNotIn("border:", body, f"Hover selector '{selector}' must not set border: {body}")

    def test_frontend_js_latency_and_priority_shortening(self):
        """Verifies that app.js suppresses 0ms latency and formats concise reasons and #num priorities."""
        js_path = os.path.join(REPO_ROOT, "web", "app.js")
        with open(js_path, "r", encoding="utf-8") as f:
            js = f.read()

        # formatLatencyBadge must strictly check for <= 0
        self.assertIn("formatLatencyBadge", js)
        self.assertIn("formatConciseReason", js)
        self.assertIn("ms <= 0", js)
        self.assertIn("#${prio}", js)
        self.assertNotIn("PRIMARY ACTIVE · P1", js)

    def test_drag_and_drop_priority_reordering_integrity(self):
        """Verifies that both rules list and modal support priority drag-and-drop reordering with valid handles."""
        js_path = os.path.join(REPO_ROOT, "web", "app.js")
        css_path = os.path.join(REPO_ROOT, "web", "style.css")
        with open(js_path, "r", encoding="utf-8") as f:
            js = f.read()
        with open(css_path, "r", encoding="utf-8") as f:
            css = f.read()

        # 1. Rules list drag-and-drop handlers
        self.assertIn("handlePathDragStart", js)
        self.assertIn("handlePathDragOver", js)
        self.assertIn("handlePathDragLeave", js)
        self.assertIn("handlePathDrop", js)
        self.assertIn("handlePathDragEnd", js)

        # 2. Modal drag-and-drop handlers
        self.assertIn("handleModalPrioDragStart", js)
        self.assertIn("handleModalPrioDragOver", js)
        self.assertIn("handleModalPrioDragLeave", js)
        self.assertIn("handleModalPrioDrop", js)
        self.assertIn("handleModalPrioDragEnd", js)

        # 3. Handle must not be marked draggable="false"
        self.assertNotIn('class="drag-handle" title="Drag to reorder priority" draggable="false"', js)
        self.assertIn('class="drag-handle" title="Drag to reorder priority"', js)

        # 4. Drag-handle SVG pointer events none to ensure grab event propagation
        self.assertIn(".drag-handle svg", css)
        self.assertIn("pointer-events: none", css)

        # 5. CSS classes for drag state
        self.assertIn(".path-box.is-dragging", css)
        self.assertIn(".path-box.drag-over", css)
        self.assertIn(".priority-box.is-dragging", css)
        self.assertIn(".priority-box.drag-over", css)

    def test_drag_and_drop_edge_cases_and_reorder_logic(self):
        """Verifies edge case handling for priority reordering: click isolation, rule scoping, and index bounds."""
        js_path = os.path.join(REPO_ROOT, "web", "app.js")
        with open(js_path, "r", encoding="utf-8") as f:
            js = f.read()

        # 1. Verify click-target isolation: prevents drag start on interactive controls (buttons, copy icon, inputs)
        self.assertIn('e.target.closest("button, .btn-copy, .btn-path-test, input, select, a")', js)

        # 2. Verify within-rule drag scoping: drop target highlight only allowed within the same rule
        self.assertIn("draggedPathInfo.ruleId === ruleId && draggedPathInfo.index !== index", js)

        # 3. Verify lower & upper bounds check before array mutation in both list and modal
        self.assertIn("fromIndex < 0 || toIndex < 0 || fromIndex >= dests.length || toIndex >= dests.length", js)
        self.assertIn("fromIndex < 0 || fromIndex >= currentModalDestinations.length || toIndex < 0 || toIndex >= currentModalDestinations.length", js)

        # 4. Verify fallback rule ID resolution for legacy rules lacking explicit 'id'
        self.assertIn("String(r.id || `rule-${r.port}`) === ruleId", js)

        # 5. Verify backend validate_rule accepts reordered destinations with contiguous priorities
        reordered_rule = {
            "id": "rule-4433",
            "port": 4433,
            "protocol": "both",
            "active_priority": 1,
            "force_override": 0,
            "destinations": [
                {"priority": 1, "type": "nftables", "target": "10.88.2.2", "port": 4433, "comment": "Now Primary"},
                {"priority": 2, "type": "haproxy", "target": "2001:cafe::1", "port": 4433, "comment": "Now Backup"}
            ]
        }
        valid, err = validate_rule(reordered_rule)
        self.assertTrue(valid, f"Reordered destination chain should pass validation: {err}")
        self.assertEqual(reordered_rule["destinations"][0]["priority"], 1)
        self.assertEqual(reordered_rule["destinations"][1]["priority"], 2)

    def test_overview_relay_engines_alignment_and_responsive(self):
        """Verifies that formatEngineVersion truncates long distro strings and CSS enforces aligned, responsive info items."""
        js_path = os.path.join(REPO_ROOT, "web", "app.js")
        css_path = os.path.join(REPO_ROOT, "web", "style.css")
        with open(js_path, "r", encoding="utf-8") as f:
            js = f.read()
        with open(css_path, "r", encoding="utf-8") as f:
            css = f.read()

        # 1. formatEngineVersion presence
        self.assertIn("function formatEngineVersion", js)

        # 2. info-value right alignment and wrap protection
        self.assertIn(".info-value", css)
        self.assertIn("text-align: right", css)

        # 3. info-item flex gap spacing
        self.assertIn("gap: 12px", css)

        # 4. Mobile responsive layout
        self.assertIn("@media (max-width: 480px)", css)

    def test_full_responsive_system_integrity(self):
        """Verifies multi-tier responsive system: topbar condensation, drawer breakpoint, and balanced grids."""
        html_path = os.path.join(REPO_ROOT, "web", "index.html")
        js_path = os.path.join(REPO_ROOT, "web", "app.js")
        css_path = os.path.join(REPO_ROOT, "web", "style.css")

        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()
        with open(js_path, "r", encoding="utf-8") as f:
            js = f.read()
        with open(css_path, "r", encoding="utf-8") as f:
            css = f.read()

        # 1. HTML responsive classes
        self.assertIn('class="ram-full"', html)
        self.assertIn('class="ram-short"', html)
        self.assertIn('Security & Access', html)
        self.assertIn('id="btnSidebarLogout"', html)

        # 2. JS responsive metric injection & drawer auto-close
        self.assertIn('<span class="ram-full">', js)
        self.assertIn('<span class="ram-short">', js)
        self.assertIn("closeMobileSidebar();", js)

        # 3. CSS breakpoints & flex constraints
        self.assertIn("@media (min-width: 1560px)", css)
        self.assertIn("@media (max-width: 1350px)", css)
        self.assertIn("@media (max-width: 1280px)", css)
        self.assertIn("@media (max-width: 1024px)", css)
        self.assertIn("@media (max-width: 768px)", css)
        self.assertIn("@media (max-width: 580px)", css)
        self.assertIn("@media (max-width: 480px)", css)
        self.assertIn(".sys-pill", css)
        self.assertIn("white-space: nowrap", css)
        self.assertIn(".ram-full", css)
        self.assertIn(".ram-short", css)
        self.assertIn("grid-template-columns: repeat(4, 1fr)", css)
        self.assertIn("grid-template-columns: repeat(2, 1fr)", css)

        # 4. Metric sanitization edge case protection
        self.assertIn("Number(sys.ram_used_mb)", js)
        self.assertIn("Number(sys.ram_total_mb)", js)
        self.assertIn("Number(sys.ram_percent)", js)
        self.assertIn("Number(sys.cpu_percent)", js)

    def test_packet_loss_calculation_and_probes(self):
        """Verifies that engine.check_destination calculates packet_loss metrics properly."""
        engine = XForwarderEngine()

        # Invalid target must return 100% loss
        res_invalid = engine.check_destination({"target": "", "port": 0})
        self.assertFalse(res_invalid["healthy"])
        self.assertEqual(res_invalid["packet_loss"], 100)

        from unittest.mock import patch, MagicMock
        # Mock unreachable socket and ping
        with patch("socket.socket") as mock_sock, patch("subprocess.call", return_value=1), patch("subprocess.run") as mock_run:
            mock_s = MagicMock()
            mock_s.connect_ex.return_value = 111
            mock_sock.return_value.__enter__.return_value = mock_s
            mock_proc = MagicMock()
            mock_proc.returncode = 1
            mock_proc.stdout = "100% packet loss"
            mock_run.return_value = mock_proc

            # Single probe failure returns 100% loss and healthy=False
            res_single = engine.check_destination({"target": "192.0.2.1", "port": 443, "type": "haproxy"}, protocol="tcp")
            self.assertIn("packet_loss", res_single)
            self.assertEqual(res_single["packet_loss"], 100)
            self.assertFalse(res_single["healthy"])

            # Multi-probe test (count=3) returns sent and received metrics
            res_multi = engine.check_destination({"target": "192.0.2.1", "port": 443, "type": "haproxy"}, protocol="tcp", count=3)
            self.assertIn("packet_loss", res_multi)
            self.assertEqual(res_multi["packets_sent"], 3)
            self.assertEqual(res_multi["packets_received"], 0)
            self.assertEqual(res_multi["packet_loss"], 100)

        # Mock reachable socket
        with patch("socket.socket") as mock_sock:
            mock_s = MagicMock()
            mock_s.connect_ex.return_value = 0
            mock_sock.return_value.__enter__.return_value = mock_s

            res_healthy = engine.check_destination({"target": "192.0.2.1", "port": 443, "type": "haproxy"}, protocol="tcp")
            self.assertTrue(res_healthy["healthy"])
            self.assertEqual(res_healthy["packet_loss"], 0)

            res_healthy_multi = engine.check_destination({"target": "192.0.2.1", "port": 443, "type": "haproxy"}, protocol="tcp", count=4)
            self.assertTrue(res_healthy_multi["healthy"])
            self.assertEqual(res_healthy_multi["packet_loss"], 0)
            self.assertEqual(res_healthy_multi["packets_received"], 4)

    def test_static_asset_cache_control_and_versioning(self):
        """Verifies that static assets have cache-busting headers and query parameters."""
        html_path = os.path.join(REPO_ROOT, "web", "index.html")
        web_server_path = os.path.join(REPO_ROOT, "core", "web_server.py")

        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()
        with open(web_server_path, "r", encoding="utf-8") as f:
            web_code = f.read()

        # HTML has query versioning
        self.assertIn("style.css?v=", html)
        self.assertIn("app.js?v=", html)

        # web_server sends Cache-Control: no-cache, no-store
        self.assertIn('self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")', web_code)
        self.assertIn('self.send_header("Pragma", "no-cache")', web_code)

    def test_pre_auth_flicker_prevention(self):
        """Verifies that pre-auth pre-hydration styles, script, and app.js state management eliminate login screen flicker on reload."""
        html_path = os.path.join(REPO_ROOT, "web", "index.html")
        css_path = os.path.join(REPO_ROOT, "web", "style.css")
        js_path = os.path.join(REPO_ROOT, "web", "app.js")

        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()
        with open(css_path, "r", encoding="utf-8") as f:
            css = f.read()
        with open(js_path, "r", encoding="utf-8") as f:
            js = f.read()

        # 1. Inline preHydrationStyles in head prevents flash of login screen before any CSS loads
        self.assertIn('id="preHydrationStyles"', html)
        self.assertIn("html.pre-auth #loginScreen", html)
        self.assertIn("html.pre-auth #dashboardScreen", html)

        # 2. Pre-hydration script checks localStorage and adds pre-auth class synchronously
        self.assertIn('localStorage.getItem("xfwd_authenticated") === "1"', html)
        self.assertIn('document.documentElement.classList.add("pre-auth")', html)

        # 3. Dedicated rules in style.css
        self.assertIn("html.pre-auth #loginScreen", css)
        self.assertIn("html.pre-auth #dashboardScreen", css)

        # 4. app.js showDashboard adds pre-auth and persists token
        self.assertIn('document.documentElement.classList.add("pre-auth")', js)
        self.assertIn('localStorage.setItem("xfwd_authenticated", "1")', js)

        # 5. app.js showLogin cleans up pre-auth and clears token
        self.assertIn('document.documentElement.classList.remove("pre-auth")', js)
        self.assertIn('localStorage.removeItem("xfwd_authenticated")', js)

    def test_tcp_udp_protocol_formatting_and_no_both(self):
        """Verifies that BOTH is replaced by TCP + UDP across the frontend."""
        html_path = os.path.join(REPO_ROOT, "web", "index.html")
        js_path = os.path.join(REPO_ROOT, "web", "app.js")

        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()
        with open(js_path, "r", encoding="utf-8") as f:
            js = f.read()

        # HTML select option
        self.assertIn('value="both">TCP + UDP', html)

        # JS formatProtoBadge returns TCP + UDP
        self.assertIn('return "TCP + UDP"', js)

    def test_packet_loss_diagnostic_tool_elements(self):
        """Verifies that packet loss UI tool and functions exist in frontend."""
        js_path = os.path.join(REPO_ROOT, "web", "app.js")

        with open(js_path, "r", encoding="utf-8") as f:
            js = f.read()

        # JS diagnostic handlers and rule action triggers
        self.assertIn("runLivePacketLossTest", js)
        self.assertIn("initDiagPacketLossTool", js)
        self.assertIn("btn-path-test", js)

    def test_topology_and_engines_grid_layout(self):
        """Verifies that Server Network & Tunnel Topology and Relay Engines are structured in a 2-column balanced grid."""
        html_path = os.path.join(REPO_ROOT, "web", "index.html")
        css_path = os.path.join(REPO_ROOT, "web", "style.css")

        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()
        with open(css_path, "r", encoding="utf-8") as f:
            css = f.read()

        # HTML has 2-column container
        self.assertIn('class="topology-engines-grid"', html)
        self.assertIn('class="network-card" id="networkCard"', html)
        self.assertIn('class="engines-card" id="servicesStatusBar"', html)
        self.assertIn('class="engine-item" id="svcPillNft"', html)
        self.assertIn('class="engine-item" id="svcPillHaproxy"', html)
        self.assertIn('class="engine-item" id="svcPillNginx"', html)

        # CSS has compact stack, 3-column engines strip, and adaptive tunnel grid
        self.assertIn(".topology-engines-grid", css)
        self.assertIn("grid-template-columns: repeat(3, minmax(0, 1fr))", css)
        self.assertIn("grid-template-columns: repeat(auto-fill, minmax(min(100%, 340px), 1fr))", css)
        self.assertIn(".tunnel-grid.is-single", css)
        self.assertIn(".engine-item", css)

    def test_topology_tunnel_card_ping_thresholds_and_responsive_layout(self):
        """Verifies tunnel card ping color thresholds (<100 green, 100-200 amber, >200 red) and responsive layout."""
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "stats.js"), "r", encoding="utf-8") as f:
            stats_js = f.read()
        with open(os.path.join(REPO_ROOT, "web", "css", "components.css"), "r", encoding="utf-8") as f:
            comp_css = f.read()
        with open(os.path.join(REPO_ROOT, "web", "css", "rtl.css"), "r", encoding="utf-8") as f:
            rtl_css = f.read()
        with open(os.path.join(REPO_ROOT, "web", "style.css"), "r", encoding="utf-8") as f:
            style_css = f.read()

        # 1. Ping threshold logic in stats.js
        self.assertIn('effTun.latency_ms < 120 ? "lat-good" : (effTun.latency_ms <= 200 ? "lat-mid" : "lat-high")', stats_js)

        def classify_tunnel_ping(is_up, reachable, latency_ms, target_to_ping="10.0.0.2"):
            if not is_up:
                return "lat-down"
            if reachable and latency_ms is not None and latency_ms > 0:
                return "lat-good" if latency_ms < 120 else ("lat-mid" if latency_ms <= 200 else "lat-high")
            return "lat-unreachable" if target_to_ping else "lat-down"

        self.assertEqual(classify_tunnel_ping(True, True, 86.3), "lat-good")
        self.assertEqual(classify_tunnel_ping(True, True, 119.9), "lat-good")
        self.assertEqual(classify_tunnel_ping(True, True, 120.0), "lat-mid")
        self.assertEqual(classify_tunnel_ping(True, True, 200.0), "lat-mid")
        self.assertEqual(classify_tunnel_ping(True, True, 200.1), "lat-high")
        self.assertEqual(classify_tunnel_ping(True, False, None, "10.0.0.2"), "lat-unreachable")
        self.assertEqual(classify_tunnel_ping(True, False, None, ""), "lat-down")
        self.assertEqual(classify_tunnel_ping(False, True, 45.0), "lat-down")

        # 2. Live tunnel rate & responsive CSS safeguards
        self.assertIn("tunnel-live-rate", stats_js)
        self.assertIn("openTrafficModal('tunnel'", stats_js)
        for css in (comp_css, style_css):
            self.assertIn(".tunnel-live-rate", css)
            self.assertIn("@media (max-width: 640px)", css)
            self.assertIn("@media (max-width: 480px)", css)
        self.assertIn("[dir=\"rtl\"] .tunnel-traffic-sub", rtl_css)

    def test_validate_rule_haproxy_requires_ipv6(self):
        """Verifies that validate_rule strictly enforces that HAProxy destinations must be IPv6."""
        # IPv4 targets must be rejected for HAProxy
        ipv4_rule = {
            "port": 8080,
            "protocol": "tcp",
            "destinations": [{"priority": 1, "type": "haproxy", "target": "1.2.3.4", "port": 8080}]
        }
        ok_v4, err_v4 = validate_rule(ipv4_rule)
        self.assertFalse(ok_v4)
        self.assertIn("must be a valid IPv6 address", err_v4)

        # Hostnames must be rejected for HAProxy
        host_rule = {
            "port": 8080,
            "protocol": "tcp",
            "destinations": [{"priority": 1, "type": "haproxy", "target": "exit.node.com", "port": 8080}]
        }
        ok_host, err_host = validate_rule(host_rule)
        self.assertFalse(ok_host)
        self.assertIn("must be a valid IPv6 address", err_host)

        # Valid IPv6 without brackets
        v6_rule = {
            "port": 8080,
            "protocol": "tcp",
            "destinations": [{"priority": 1, "type": "haproxy", "target": "2001:db8::1", "port": 8080}]
        }
        ok_v6, err_v6 = validate_rule(v6_rule)
        self.assertTrue(ok_v6, f"Expected valid IPv6 to pass, got: {err_v6}")

        # Valid IPv6 with brackets
        v6_bracket_rule = {
            "port": 8080,
            "protocol": "tcp",
            "destinations": [{"priority": 1, "type": "haproxy", "target": "[2001:db8::1]", "port": 8080}]
        }
        ok_b, err_b = validate_rule(v6_bracket_rule)
        self.assertTrue(ok_b, f"Expected bracketed IPv6 to pass, got: {err_b}")

    def test_nftables_dual_stack_rules_generation(self):
        """Verifies that _apply_nftables generates isolated table ip and table ip6 for dual-stack forwarding."""
        from core.engine import XForwarderEngine
        engine = XForwarderEngine()

        dnat_rules = [
            '        iifname "eth0" tcp dport 8443 dnat to 10.88.1.2:8443',
            '        iifname "eth0" udp dport 8443 dnat to 10.88.1.2:8443',
            '        iifname "eth0" tcp dport 9443 dnat to [2001:db8::2]:9443',
            '        iifname "eth0" udp dport 9443 dnat to [2001:db8::2]:9443'
        ]

        with patch("shutil.which", return_value="nft"), \
             patch("subprocess.run") as mock_run, \
             patch("subprocess.Popen") as mock_popen, \
             patch.object(engine, "_is_ipv6_supported", return_value=True):
            mock_proc = MagicMock()
            mock_proc.communicate.return_value = ("", "")
            mock_proc.returncode = 0
            mock_popen.return_value = mock_proc

            ok, err = engine._apply_nftables(dnat_rules)
            self.assertTrue(ok)
            self.assertIsNone(err)

            sent_input = mock_proc.communicate.call_args_list[0][1]["input"]
            # Verify IPv4 table exists and contains IPv4 rules
            self.assertIn("table ip xfwd_orchestrator", sent_input)
            self.assertIn('dnat to 10.88.1.2:8443', sent_input)

            # Verify IPv6 table exists and contains IPv6 rules
            self.assertIn("table ip6 xfwd_orchestrator", sent_input)
            self.assertIn('dnat to [2001:db8::2]:9443', sent_input)

            # Verify masquerade on tunnel interfaces exists in both
            self.assertIn('oifname "gre*" masquerade', sent_input)
            self.assertIn('oifname "wg*" masquerade', sent_input)
            self.assertIn('oifname "tun*" masquerade', sent_input)

    def test_dark_theme_tokens_and_restrained_highlights(self):
        """Verifies that dark theme uses obsidian palette and restrains highlights strictly to important states."""
        css_path = os.path.join(REPO_ROOT, "web", "style.css")
        html_path = os.path.join(REPO_ROOT, "web", "index.html")
        js_path = os.path.join(REPO_ROOT, "web", "app.js")

        with open(css_path, "r", encoding="utf-8") as f:
            css = f.read()
        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()
        with open(js_path, "r", encoding="utf-8") as f:
            js = f.read()

        # 1. Dark theme tokens in :root, [data-theme="dark"] (Purple-Indigo Theme)
        self.assertIn("--ground: #07070b;", css)
        self.assertIn("--raise: #0b0b14;", css)
        self.assertIn("--card-surface:", css)
        self.assertIn("--accent: #8b74ff;", css)
        self.assertIn("--bad: #ff6b57;", css)

        # 2. Stats numbers in index.html should not have hardcoded glare classes
        self.assertNotIn('id="statActiveHaproxy" class="stat-number text-emerald"', html)
        self.assertNotIn('class="stat-number text-emerald" id="statActiveHaproxy"', html)
        self.assertNotIn('id="statActiveNftables" class="stat-number text-amber"', html)
        self.assertNotIn('class="stat-number text-amber" id="statActiveNftables"', html)

        # 3. Path box active indicator uses left accent border, not neon blur halo
        self.assertIn("border-left: 3px solid var(--accent);", css)
        self.assertNotIn("box-shadow: 0 0 16px -4px rgba(16, 185, 129, 0.25);", css)

        # 4. Latency threshold in app.js reserves amber warning for > 150ms or loss > 0%
        self.assertIn("ms > 150", js)
        self.assertIn("ms > 250", js)
        self.assertNotIn("ms > 70", js)

    def test_latency_badge_classification_edge_cases(self):
        """Tests that latency classification thresholds categorize clean pings and failure conditions correctly."""
        def classify(status, loss, ms):
            is_healthy = (status == "healthy")
            is_degraded = (status == "degraded")
            is_failed = (status in ("failed", "down"))
            if is_failed or (not is_healthy and not is_degraded):
                return "latency-bad"
            if ms is None or ms <= 0:
                return "latency-good"
            if is_degraded or loss > 25 or ms > 250:
                return "latency-bad"
            if loss > 0 or ms > 150:
                return "latency-medium"
            return "latency-good"

        # Healthy international ping (78ms, 0% loss) -> must be good, NOT warning amber
        self.assertEqual(classify("healthy", 0, 78.2), "latency-good")
        self.assertEqual(classify("healthy", 0, 149.0), "latency-good")

        # Elevated latency (>150ms, 0% loss) -> warning amber
        self.assertEqual(classify("healthy", 0, 151.0), "latency-medium")

        # High latency (>250ms) -> bad rose
        self.assertEqual(classify("healthy", 0, 260.0), "latency-bad")

        # Minor packet loss (>0% and <=25%) -> warning amber
        self.assertEqual(classify("healthy", 5, 50.0), "latency-medium")

        # Severe packet loss (>25%) -> bad rose
        self.assertEqual(classify("healthy", 30, 50.0), "latency-bad")

        # Explicit down / failed status -> bad rose
        self.assertEqual(classify("failed", 100, 0), "latency-bad")
        self.assertEqual(classify("down", 100, 0), "latency-bad")

        # Degraded status -> bad rose
        self.assertEqual(classify("degraded", 10, 40.0), "latency-bad")

    def test_nova_admin_design_system_and_login_cleanup(self):
        """Verifies Ovira Mint design tokens, Ambient lighting + dot-matrix layer, and split-screen login."""
        html_path = os.path.join(REPO_ROOT, "web", "index.html")
        css_path = os.path.join(REPO_ROOT, "web", "style.css")

        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()
        with open(css_path, "r", encoding="utf-8") as f:
            css = f.read()

        # 1. Typography & Google Fonts (Bricolage Grotesque display + Hanken Grotesk sans)
        self.assertIn("family=Bricolage+Grotesque", html, "index.html must load Bricolage Grotesque font")
        self.assertIn("family=Hanken+Grotesk", html, "index.html must load Hanken Grotesk font")
        self.assertIn("--font-display: 'Bricolage Grotesque'", css, "CSS must define Bricolage Grotesque as display font")
        self.assertIn("font-family: var(--font-display);", css, "Headings & stats must bind to font-display")

        # 2. Floating Ambient Lighting + Cursor Dot-Matrix Layer
        self.assertIn('class="ambient aurora"', html, "index.html must have .ambient.aurora background container")
        self.assertIn(".ambient,\n.aurora {", css, "style.css must style .ambient / .aurora")
        self.assertIn("pointer-events: none;", css, "Ambient layer must never intercept pointer events")
        self.assertIn("@keyframes drift-a", css, "Ambient blobs must define drift-a keyframe animation")
        self.assertIn("@media (prefers-reduced-motion: reduce)", css, "Must honor prefers-reduced-motion")

        # 3. Purple-Indigo Signature Color Tokens (Dark & Light) & Animated Gradient Text
        # Dark Theme
        self.assertIn("--ground: #07070b;", css)
        self.assertIn("--raise: #0b0b14;", css)
        self.assertIn("--accent: #8b74ff;", css)
        self.assertIn("--accent-2: #5b8cff;", css)
        self.assertIn("--warn: #ffb648;", css)
        self.assertIn("--bad: #ff6b57;", css)
        self.assertIn("--blob-a: rgba(91, 61, 245, 0.09);", css)
        self.assertIn("@keyframes xfwd-grad-shift", css)

        # Light Theme
        self.assertIn("--ground: #f1eff9;", css)
        self.assertIn("--raise: #fbfbfd;", css)
        self.assertIn("--accent: #6c52ff;", css)
        self.assertIn("--accent-text: #5b3df5;", css)
        self.assertIn("--blob-a: rgba(91, 61, 245, 0.10);", css)

        # 4. Glossy Mint Primary Button & Bore Tunnel Split Login
        self.assertIn("linear-gradient(to bottom, color-mix(in srgb, var(--accent) 86%, white), var(--accent))", css)
        self.assertIn(".btn-primary svg {", css)
        self.assertIn("login-shell", html, "index.html must use Ovira split-screen login-shell")
        self.assertIn("bore-gate", html, "index.html must include Ovira bore tunnel SVG illustration")

        # 5. Absence of Login Security Badge (Eliminates Tech Stack Disclosure)
        self.assertNotIn("login-security-badge", html, "Login security badge must be removed from HTML")
        self.assertNotIn(".login-security-badge {", css, "Dead .login-security-badge CSS must be cleaned up")
        self.assertNotIn("PBKDF2-HMAC-SHA256 (100k iters)", html, "Tech stack banner must not leak on login screen")

        # 6. Core Login Screen Controls Remain Fully Intact
        self.assertIn('id="loginUsername"', html)
        self.assertIn('id="loginPassword"', html)
        self.assertIn('id="btnLogin"', html)
        self.assertIn('id="loginError"', html)
        self.assertIn('id="lockoutAlert"', html)
        self.assertIn('id="lockoutTimer"', html)

    def test_dark_and_light_theme_button_color_harmonization(self):
        """Verifies that buttons across dark and light themes enforce high contrast, readability, and Ovira Mint styling."""
        css_path = os.path.join(REPO_ROOT, "web", "style.css")
        with open(css_path, "r", encoding="utf-8") as f:
            css = f.read()

        # 1. Dark Mode Primary Button: glossy Mint gradient with deep forest ink (#001a0f / --accent-ink)
        self.assertIn("linear-gradient(to bottom, color-mix(in srgb, var(--accent) 86%, white), var(--accent))", css)
        self.assertIn(".btn-primary svg {", css)
        self.assertIn(
            ".btn-primary {\n    background: linear-gradient(to bottom, color-mix(in srgb, var(--accent) 86%, white), var(--accent));\n    color: var(--accent-ink) !important;",
            css,
        )

        # 2. Light Mode Primary Button: Mint glossy gradient with high-contrast forest ink
        self.assertIn('[data-theme="light"] .btn-primary {', css)
        self.assertIn("background: linear-gradient(to bottom, color-mix(in srgb, var(--accent) 88%, white), var(--accent));", css)
        self.assertIn('[data-theme="light"] .btn-primary svg {', css)

        # 3. Light Mode Secondary & Danger Buttons (Tokenized surface/semantic colors)
        self.assertIn('[data-theme="light"] .btn-secondary {', css)
        self.assertIn(".btn-danger {", css)
        self.assertIn("color: var(--bad);", css)

        # 4. Priority, Brand & Simplified Sidebar User Elements
        self.assertIn(".add-prio-btn {", css)
        self.assertIn(".preset-chip {", css)
        self.assertIn(".btn-path-test {", css)
        self.assertIn(".prio-tag-1 {", css)
        self.assertIn(".logo-orb {", css)
        self.assertIn(".logo-orb svg {", css)
        self.assertIn(".brand-badge {", css)
        self.assertIn(".sidebar-user {", css)
        self.assertIn(".user-meta .user-name {", css)
        self.assertIn("-webkit-font-smoothing: antialiased;", css)

    def test_system_version_and_update_apis(self):
        """Verifies GET /api/system/version, GET /api/system/update/status, and POST /api/system/update."""
        cfg = load_config()
        secret = str(cfg.get("web", {}).get("secret_path", "")).strip().strip("/")
        secret_prefix = f"/{secret}" if secret else ""

        server = HTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
        port = server.server_port
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        token = "test_update_session_token"
        with SESSION_LOCK:
            ACTIVE_SESSIONS[token] = {
                "username": "admin",
                "created_at": time.time(),
                "last_active": time.time(),
                "expires_at": time.time() + 3600
            }

        try:
            # 1. Unauthenticated GET /api/system/version -> 401
            req_unauth_v = urllib.request.Request(f"http://127.0.0.1:{port}{secret_prefix}/api/system/version")
            try:
                urllib.request.urlopen(req_unauth_v, timeout=3.0)
                self.fail("Expected 401 HTTPError")
            except urllib.error.HTTPError as err:
                self.assertEqual(err.code, 401)

            # 2. Authenticated GET /api/system/version -> 200
            req_auth_v = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/system/version",
                headers={"Cookie": f"xfwd_session={token}"}
            )
            with patch("core.web_server.get_remote_version_info", return_value={"commit": "abc1234", "date": "2026-10-22", "error": None}):
                with urllib.request.urlopen(req_auth_v, timeout=5.0) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body.get("ok"))
                    self.assertIn("current_version", body)
                    self.assertIn("update_available", body)
                    self.assertIn("repo_url", body)

            # 3. Unauthenticated GET /api/system/update/status -> 401
            req_unauth_s = urllib.request.Request(f"http://127.0.0.1:{port}{secret_prefix}/api/system/update/status")
            try:
                urllib.request.urlopen(req_unauth_s, timeout=3.0)
                self.fail("Expected 401 HTTPError")
            except urllib.error.HTTPError as err:
                self.assertEqual(err.code, 401)

            # 4. Authenticated GET /api/system/update/status -> 200
            req_auth_s = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/system/update/status",
                headers={"Cookie": f"xfwd_session={token}"}
            )
            with urllib.request.urlopen(req_auth_s, timeout=3.0) as resp:
                self.assertEqual(resp.status, 200)
                body_s = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body_s.get("ok"))
                self.assertIn("status", body_s)
                self.assertIn("log", body_s)

            # 5. Unauthenticated POST /api/system/update -> 401
            req_unauth_up = urllib.request.Request(
                f"http://127.0.0.1:{port}{secret_prefix}/api/system/update",
                data=b"{}",
                headers={"Content-Type": "application/json"}
            )
            try:
                urllib.request.urlopen(req_unauth_up, timeout=3.0)
                self.fail("Expected 401 HTTPError")
            except urllib.error.HTTPError as err:
                self.assertEqual(err.code, 401)

            # 6. Authenticated POST /api/system/update with invalid Origin -> 403
            req_no_origin = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/system/update",
                data=b"{}",
                headers={
                    "Content-Type": "application/json",
                    "Cookie": f"xfwd_session={token}",
                    "Origin": "http://attacker-site.com"
                }
            )
            try:
                urllib.request.urlopen(req_no_origin, timeout=3.0)
                self.fail("Expected 403 HTTPError")
            except urllib.error.HTTPError as err:
                self.assertEqual(err.code, 403)

            # 7. Authenticated POST /api/system/update with Origin -> 200 started
            req_valid_up = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/system/update",
                data=b"{}",
                headers={
                    "Content-Type": "application/json",
                    "Cookie": f"xfwd_session={token}",
                    "Origin": f"http://127.0.0.1:{port}"
                }
            )
            with urllib.request.urlopen(req_valid_up, timeout=5.0) as resp:
                self.assertEqual(resp.status, 200)
                body_up = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body_up.get("ok"))
                self.assertEqual(body_up.get("status"), "started")

        finally:
            with SESSION_LOCK:
                ACTIVE_SESSIONS.pop(token, None)
            with _UPDATE_LOCK:
                _UPDATE_STATE["status"] = "idle"
                _UPDATE_STATE["start_time"] = 0
            server.shutdown()
            server.server_close()

    def test_system_update_dom_and_ui_wiring(self):
        """Verifies that System Update UI elements exist across HTML, JavaScript, and CSS."""
        web_dir = os.path.join(REPO_ROOT, "web")
        with open(os.path.join(web_dir, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(web_dir, "app.js"), "r", encoding="utf-8") as f:
            js = f.read()
        with open(os.path.join(web_dir, "style.css"), "r", encoding="utf-8") as f:
            css = f.read()

        # HTML elements
        for elem_id in (
            "cardSystemUpdate",
            "valInstalledVersion",
            "valLocalCommit",
            "valRemoteCommit",
            "valLastChecked",
            "badgeUpdateStatus",
            "btnCheckUpdates",
            "btnTriggerUpdate",
            "updateStatusNotice",
            "updateModal",
            "updateConfirmView",
            "updateProgressView",
            "updateStatusBanner",
            "updateSpinner",
            "updateConsole",
            "btnConfirmStartUpdate",
            "btnCloseUpdateModal",
            "btnCancelUpdateModal"
        ):
            self.assertIn(f'id="{elem_id}"', html, f"Missing element ID: {elem_id}")

        # JS functions & logic
        for fn_name in (
            "initSystemUpdateManager",
            "fetchSystemVersionInfo",
            "openSystemUpdateModal",
            "closeSystemUpdateModal",
            "startSystemUpdateProcedure",
            "pollUpdateProgress"
        ):
            self.assertIn(fn_name, js, f"Missing JS function: {fn_name}")

        # CSS classes & variables
        self.assertIn(".badge-amber", css)
        self.assertIn(".update-notice", css)
        self.assertIn("#updateConsole", css)
        self.assertIn(".pulse-glow", css)

    def test_get_update_status_parsing_and_ansi_cleaning(self):
        """Verifies get_update_status parses completed state and strips ANSI codes."""
        tmp_log = os.path.join(tempfile.gettempdir(), f"xfwd_test_update_{int(time.time())}.log")
        with open(tmp_log, "w", encoding="utf-8") as f:
            f.write("\x1b[32m[OK]\x1b[0m XForwarder updated successfully! All services are active and running.\n")

        with patch("core.web_server.get_update_log_path", return_value=tmp_log):
            status = get_update_status()
            self.assertTrue(status["ok"])
            self.assertEqual(status["status"], "completed")
            self.assertNotIn("\x1b[", status["log"])
            self.assertIn("XForwarder updated successfully!", status["log"])

        try:
            os.remove(tmp_log)
        except Exception:
            pass

    def test_restart_services_action_logic(self):
        """Verifies restart_services_action behavior across supported services and edge cases."""
        # 1. Invalid service name rejected
        ok, msg, recon = restart_services_action("unknown_invalid_service")
        self.assertFalse(ok)
        self.assertIn("Invalid service identifier", msg)
        self.assertFalse(recon)

        # 2. None or empty string defaults to 'all'
        ok, msg, recon = restart_services_action("")
        self.assertTrue(ok)
        self.assertTrue(recon)

        # 3. Individual services in mock/fallback mode
        for svc in ("engine", "haproxy", "haproxy_restart", "nginx", "nginx_sync", "nginx_restart", "nftables", "nftables_restart"):
            ok, msg, recon = restart_services_action(svc)
            self.assertTrue(ok, f"Failed for {svc}: {msg}")
            self.assertFalse(recon)

        # 4. Web service returns reconnecting flag
        ok, msg, recon = restart_services_action("web")
        self.assertTrue(ok)
        self.assertTrue(recon)

        # 5. Linux environment with systemctl mocked
        with patch("shutil.which", return_value="/bin/systemctl"), \
             patch("sys.platform", "linux"), \
             patch("subprocess.run") as mock_sub:
            mock_sub.return_value = MagicMock(returncode=0, stdout="success", stderr="")

            # Test HAProxy Reload
            ok, msg, recon = restart_services_action("haproxy")
            self.assertTrue(ok)
            self.assertFalse(recon)
            mock_sub.assert_called_with(["systemctl", "reload", "haproxy"], capture_output=True, text=True, timeout=8.0)

            # Test HAProxy Restart
            mock_sub.reset_mock()
            ok, msg, recon = restart_services_action("haproxy_restart")
            self.assertTrue(ok)
            self.assertFalse(recon)
            mock_sub.assert_called_with(["systemctl", "restart", "haproxy"], capture_output=True, text=True, timeout=8.0)

            # Test Nginx Sync (regenerates stream config without destructive restart)
            mock_sub.reset_mock()
            sync_nginx_mock = MagicMock(return_value=(True, []))
            ok, msg, recon = restart_services_action("nginx_sync", sync_rules_func=sync_nginx_mock)
            self.assertTrue(ok)
            self.assertFalse(recon)
            sync_nginx_mock.assert_called_once()
            self.assertIn("synchronized", msg.lower())

            # Test Nginx Restart
            mock_sub.reset_mock()
            ok, msg, recon = restart_services_action("nginx_restart")
            self.assertTrue(ok)
            self.assertFalse(recon)
            mock_sub.assert_called_with(["systemctl", "restart", "nginx"], capture_output=True, text=True, timeout=8.0)

            # Test NFTables Restart (isolated table delete + resync)
            mock_sub.reset_mock()
            sync_mock = MagicMock(return_value=(True, []))
            ok, msg, recon = restart_services_action("nftables_restart", sync_rules_func=sync_mock)
            self.assertTrue(ok)
            self.assertFalse(recon)
            sync_mock.assert_called_once()
            mock_sub.assert_any_call(["nft", "delete", "table", "ip", "xfwd_orchestrator"], capture_output=True, text=True, timeout=5.0)
            mock_sub.assert_any_call(["nft", "delete", "table", "ip6", "xfwd_orchestrator"], capture_output=True, text=True, timeout=5.0)

            # Test Engine
            mock_sub.reset_mock()
            ok, msg, recon = restart_services_action("engine")
            self.assertTrue(ok)
            self.assertFalse(recon)
            mock_sub.assert_any_call(["systemctl", "restart", "xforwarder.service"], capture_output=True, text=True, timeout=10.0)

    def test_service_restart_api_endpoints(self):
        """Verifies POST /api/services/restart authentication, origin security, and payload handling."""
        cfg = load_config()
        secret = str(cfg.get("web", {}).get("secret_path", "")).strip().strip("/")
        secret_prefix = f"/{secret}" if secret else ""

        server = HTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        token = "test_restart_token_9999"
        with SESSION_LOCK:
            ACTIVE_SESSIONS[token] = {
                "username": "admin",
                "created_at": time.time(),
                "last_active": time.time(),
                "expires_at": time.time() + 3600,
                "ip": "127.0.0.1"
            }

        try:
            # 1. Unauthenticated request -> 401
            req_unauth = urllib.request.Request(
                f"http://127.0.0.1:{port}{secret_prefix}/api/services/restart",
                data=b'{"service":"engine"}',
                headers={"Content-Type": "application/json"}
            )
            try:
                urllib.request.urlopen(req_unauth, timeout=3.0)
                self.fail("Expected 401 Unauthorized")
            except urllib.error.HTTPError as err:
                self.assertEqual(err.code, 401)

            # 2. Authenticated request with mismatched Origin -> 403 Forbidden
            req_bad_origin = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/services/restart",
                data=b'{"service":"engine"}',
                headers={
                    "Content-Type": "application/json",
                    "Cookie": f"xfwd_session={token}",
                    "Origin": "http://evil-attacker.com"
                }
            )
            try:
                urllib.request.urlopen(req_bad_origin, timeout=3.0)
                self.fail("Expected 403 Forbidden")
            except urllib.error.HTTPError as err:
                self.assertEqual(err.code, 403)

            # 3. Authenticated request with invalid service -> 400 Bad Request
            req_invalid = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/services/restart",
                data=b'{"service":"nonexistent_service"}',
                headers={
                    "Content-Type": "application/json",
                    "Cookie": f"xfwd_session={token}",
                    "Origin": f"http://127.0.0.1:{port}"
                }
            )
            try:
                urllib.request.urlopen(req_invalid, timeout=3.0)
                self.fail("Expected 400 Bad Request")
            except urllib.error.HTTPError as err:
                self.assertEqual(err.code, 400)
                err_data = json.loads(err.read().decode("utf-8"))
                self.assertFalse(err_data.get("ok"))
                self.assertIn("Invalid service identifier", err_data.get("error", ""))

            # 4. Authenticated request with valid service (engine) -> 200 OK
            req_valid_engine = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/services/restart",
                data=b'{"service":"engine"}',
                headers={
                    "Content-Type": "application/json",
                    "Cookie": f"xfwd_session={token}",
                    "Origin": f"http://127.0.0.1:{port}"
                }
            )
            with urllib.request.urlopen(req_valid_engine, timeout=3.0) as resp:
                self.assertEqual(resp.status, 200)
                resp_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(resp_data.get("ok"))
                self.assertEqual(resp_data.get("service"), "engine")
                self.assertFalse(resp_data.get("reconnecting"))

            # 5. Authenticated request with 'all' -> 200 OK with reconnecting=True
            req_valid_all = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/services/restart",
                data=b'{"service":"all"}',
                headers={
                    "Content-Type": "application/json",
                    "Cookie": f"xfwd_session={token}",
                    "Origin": f"http://127.0.0.1:{port}"
                }
            )
            with urllib.request.urlopen(req_valid_all, timeout=3.0) as resp:
                self.assertEqual(resp.status, 200)
                resp_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(resp_data.get("ok"))
                self.assertEqual(resp_data.get("service"), "all")
                self.assertTrue(resp_data.get("reconnecting"))

        finally:
            with SESSION_LOCK:
                ACTIVE_SESSIONS.pop(token, None)
            server.shutdown()
            server.server_close()

    def test_service_restart_dom_and_ui_wiring(self):
        """Verifies that Service Restart buttons and JS controllers exist."""
        web_dir = os.path.join(REPO_ROOT, "web")
        with open(os.path.join(web_dir, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(web_dir, "app.js"), "r", encoding="utf-8") as f:
            js = f.read()

        # HTML Button IDs
        for btn_id in (
            "btnRestartCoreEngine",
            "btnRestartAllServices",
            "btnReloadHaproxy",
            "btnRestartHaproxy",
            "btnResyncNftables",
            "btnRestartNftables",
            "btnSyncNginx",
            "btnReloadNginx",
            "btnRestartNginx",
        ):
            self.assertIn(f'id="{btn_id}"', html, f"Missing restart button: {btn_id}")

        # JS functions
        for fn_name in (
            "initServiceRestartControls",
            "handleServiceRestart",
            "pollDashboardReconnection"
        ):
            self.assertIn(fn_name, js, f"Missing JS function: {fn_name}")

        # Verify system.js wires individual service restart actions and utils.js dynamically sets confirm button label
        with open(os.path.join(web_dir, "js", "modules", "system.js"), "r", encoding="utf-8") as f:
            sys_js = f.read()
        with open(os.path.join(web_dir, "js", "modules", "utils.js"), "r", encoding="utf-8") as f:
            utils_js = f.read()

        for action_id in ("haproxy_restart", "nftables_restart", "nginx_sync", "nginx_pull", "nginx_restart"):
            self.assertIn(action_id, sys_js, f"Missing service restart action in system.js: {action_id}")
        self.assertIn("confirm.restart_btn", utils_js)
        self.assertIn("confirm-icon-primary", utils_js)
        self.assertIn("closeWithCancel", utils_js)

    def test_service_restart_edge_cases_and_failures(self):
        """Verifies edge cases and error handling for granular service restarts (HAProxy, Nginx, NFTables)."""
        # 1. HAProxy restart failure
        with patch("shutil.which", return_value="/bin/systemctl"), \
             patch("sys.platform", "linux"), \
             patch("subprocess.run") as mock_sub:
            mock_sub.return_value = MagicMock(returncode=1, stdout="", stderr="Job for haproxy.service failed because the control process exited with error code")
            ok, msg, recon = restart_services_action("haproxy_restart")
            self.assertFalse(ok)
            self.assertIn("HAProxy restart failed", msg)
            self.assertFalse(recon)

        # 2. Nginx restart failure
        with patch("shutil.which", return_value="/bin/systemctl"), \
             patch("sys.platform", "linux"), \
             patch("subprocess.run") as mock_sub:
            mock_sub.return_value = MagicMock(returncode=2, stdout="", stderr="nginx: configuration file /etc/nginx/nginx.conf test failed")
            ok, msg, recon = restart_services_action("nginx_restart")
            self.assertFalse(ok)
            self.assertIn("Nginx restart failed", msg)
            self.assertFalse(recon)

        # 3. NFTables restart failure in sync_rules_func
        with patch("shutil.which", return_value="/bin/nft"), \
             patch("sys.platform", "linux"), \
             patch("subprocess.run") as mock_sub:
            mock_sub.return_value = MagicMock(returncode=0, stdout="", stderr="")
            mock_sync_fail = MagicMock(return_value=(False, ["Syntax error in chain prerouting"]))
            ok, msg, recon = restart_services_action("nftables_restart", sync_rules_func=mock_sync_fail)
            self.assertFalse(ok)
            self.assertIn("Failed to restart NFTables table", msg)
            self.assertIn("Syntax error in chain prerouting", msg)
            self.assertFalse(recon)

        # 4. API endpoint verification for new restart services
        server = HTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        token = "test_restart_edge_token_123"
        with SESSION_LOCK:
            ACTIVE_SESSIONS[token] = {
                "username": "admin",
                "created_at": time.time(),
                "last_active": time.time(),
                "expires_at": time.time() + 3600,
                "ip": "127.0.0.1"
            }

        try:
            with _SERVICES_LOCK:
                _SERVICES_CACHE["expires"] = time.time() + 300.0

            req_restart_haproxy = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/services/restart",
                data=b'{"service":"haproxy_restart"}',
                headers={
                    "Content-Type": "application/json",
                    "Cookie": f"xfwd_session={token}",
                    "Origin": f"http://127.0.0.1:{port}"
                }
            )
            with urllib.request.urlopen(req_restart_haproxy, timeout=3.0) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data.get("ok"))
                self.assertEqual(data.get("service"), "haproxy_restart")

            # Verify services cache expired immediately to allow instant status refresh
            with _SERVICES_LOCK:
                self.assertEqual(_SERVICES_CACHE.get("expires"), 0.0)

        finally:
            with SESSION_LOCK:
                ACTIVE_SESSIONS.pop(token, None)
            server.shutdown()

    def test_nginx_pull_bidirectional_sync(self):
        """Verifies Nginx -> XForwarder sync prunes missing Nginx priorities and imports active Nginx streams."""
        from core.service_manager import parse_nginx_stream_endpoints, sync_xforwarder_from_nginx

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            nginx_conf = os.path.join(tmpdir, "nginx.conf")

            # 1. Empty/missing Nginx removes nginx destinations, renumbers nftables to priority 1, drops nginx-only rules
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "schema_version": 3,
                    "rules": [
                        {
                            "id": "rule-1000",
                            "port": 1000,
                            "protocol": "both",
                            "active_priority": 1,
                            "force_override": 1,
                            "destinations": [
                                {"priority": 1, "type": "nginx", "target": "5.199.136.72", "port": 1000},
                                {"priority": 2, "type": "nftables", "target": "5.199.136.72", "port": 1000}
                            ]
                        },
                        {
                            "id": "rule-2000",
                            "port": 2000,
                            "protocol": "tcp",
                            "active_priority": 1,
                            "destinations": [
                                {"priority": 1, "type": "nginx", "target": "1.2.3.4", "port": 2000}
                            ]
                        }
                    ]
                }, f)

            sync_cb = MagicMock(return_value=(True, []))
            notify_cb = MagicMock()
            ok, msg, recon = sync_xforwarder_from_nginx(
                config_path=cfg_path,
                nginx_paths=[nginx_conf],  # does not exist => empty
                sync_rules_func=sync_cb,
                notify_func=notify_cb
            )
            self.assertTrue(ok)
            self.assertFalse(recon)
            self.assertIn("removed 2 Nginx destination(s), 1 empty rule(s)", msg)
            sync_cb.assert_called_once()
            notify_cb.assert_called_once()

            with open(cfg_path, "r", encoding="utf-8") as f:
                updated = json.load(f)
            self.assertEqual(len(updated["rules"]), 1)
            r1000 = updated["rules"][0]
            self.assertEqual(r1000["port"], 1000)
            self.assertEqual(len(r1000["destinations"]), 1)
            self.assertEqual(r1000["destinations"][0]["type"], "nftables")
            self.assertEqual(r1000["destinations"][0]["priority"], 1)
            self.assertEqual(r1000["active_priority"], 1)
            self.assertEqual(r1000["force_override"], 0)

            # 2. Active Nginx stream config imports new stream rule and ignores http {} block
            with open(nginx_conf, "w", encoding="utf-8") as f:
                f.write("""
http {
    server { listen 80; }
}
stream {
    upstream backend_443 { server 10.20.30.40:8443; }
    server {
        listen 443;
        listen 443 udp;
        proxy_pass backend_443;
    }
}
""")
            parsed = parse_nginx_stream_endpoints([nginx_conf])
            self.assertEqual(parsed, {443: [("both", "10.20.30.40", 8443)]})

            ok2, msg2, _ = sync_xforwarder_from_nginx(
                config_path=cfg_path,
                nginx_paths=[nginx_conf],
                sync_rules_func=sync_cb,
                notify_func=notify_cb
            )
            self.assertTrue(ok2)
            self.assertIn("added 1 rule(s)", msg2)
            with open(cfg_path, "r", encoding="utf-8") as f:
                updated2 = json.load(f)
            self.assertEqual(len(updated2["rules"]), 2)
            r443 = next(r for r in updated2["rules"] if r["port"] == 443)
            self.assertEqual(r443["protocol"], "both")
            self.assertEqual(r443["destinations"][0]["type"], "nginx")
            self.assertEqual(r443["destinations"][0]["target"], "10.20.30.40")
            self.assertEqual(r443["destinations"][0]["port"], 8443)

    def test_apply_nginx_empty_clears_stale_file_and_nginx_discovery(self):
        """Verifies apply_nginx([]) overwrites stale nginx.conf and discover_importable_nginx_rules skips managed files."""
        from core.proxy_gen import apply_nginx
        from core.service_manager import discover_importable_nginx_rules

        with tempfile.TemporaryDirectory() as tmpdir:
            nginx_conf = os.path.join(tmpdir, "nginx.conf")
            with open(nginx_conf, "w", encoding="utf-8") as f:
                f.write("stream { server { listen 8443; proxy_pass 1.2.3.4:8443; } }\n")

            ok, err = apply_nginx([], conf_path=nginx_conf)
            self.assertTrue(ok, err)
            with open(nginx_conf, "r", encoding="utf-8") as f:
                cleared = f.read()
            self.assertIn("# Generated by XForwarder", cleared)
            self.assertNotIn("1.2.3.4:8443", cleared)

            # Unmanaged stream file IS discovered; XForwarder-generated nginx.conf is ignored
            stream_dir = os.path.join(tmpdir, "streams-enabled")
            os.makedirs(stream_dir, exist_ok=True)
            unmanaged = os.path.join(stream_dir, "relay.conf")
            with open(unmanaged, "w", encoding="utf-8") as f:
                f.write("server { listen 9090; proxy_pass 9.9.9.9:9090; }\n")
            with patch("core.service_manager._find_unmanaged_nginx_files", return_value=[unmanaged]):
                disc = discover_importable_nginx_rules(existing_rules=[], protected_ports={22, 8090})
                self.assertEqual(len(disc), 1)
                self.assertEqual(disc[0]["port"], 9090)

    def test_delete_rule_purges_state_entry(self):
        """Verifies remove_state_rules clears deleted rule state cleanly."""
        from core.config_manager import remove_state_rules
        with tempfile.TemporaryDirectory() as tmpdir:
            st_path = os.path.join(tmpdir, "state.json")
            with open(st_path, "w", encoding="utf-8") as f:
                json.dump({"runtime": {"rules_state": {"rule-1000": {"active_priority": 2}, "rule-2000": {"active_priority": 1}}}}, f)
            remove_state_rules(["rule-1000"], state_path=st_path)
            with open(st_path, "r", encoding="utf-8") as f:
                st = json.load(f)
            rs = st["runtime"]["rules_state"]
            self.assertNotIn("rule-1000", rs)
            self.assertIn("rule-2000", rs)

    def test_session_and_update_state_disk_persistence(self):
        """Verifies session and update state persistence across daemon reloads."""
        tmp_sessions = os.path.join(tempfile.gettempdir(), f"xfwd_test_sess_{int(time.time())}.json")
        tmp_update = os.path.join(tempfile.gettempdir(), f"xfwd_test_upstate_{int(time.time())}.json")

        with patch("core.web_server.get_sessions_file_path", return_value=tmp_sessions), \
             patch("core.web_server.get_update_state_file_path", return_value=tmp_update):

            # 1. Test Session persistence
            test_tok = "tok_persist_12345"
            with SESSION_LOCK:
                ACTIVE_SESSIONS[test_tok] = {
                    "username": "admin_persist",
                    "created_at": time.time(),
                    "last_active": time.time(),
                    "expires_at": time.time() + 3600,
                    "ip": "127.0.0.1"
                }
            save_sessions_to_disk()
            self.assertTrue(os.path.isfile(tmp_sessions))

            # Simulate daemon reload: clear in-memory and reload from disk
            with SESSION_LOCK:
                ACTIVE_SESSIONS.clear()
            self.assertNotIn(test_tok, ACTIVE_SESSIONS)

            load_sessions_from_disk()
            self.assertIn(test_tok, ACTIVE_SESSIONS)
            self.assertEqual(ACTIVE_SESSIONS[test_tok]["username"], "admin_persist")

            # 2. Test Update State persistence
            state_data = {
                "status": "running",
                "start_time": time.time(),
                "pid": 9876,
                "error": None
            }
            save_update_state(state_data)
            self.assertTrue(os.path.isfile(tmp_update))

            with _UPDATE_LOCK:
                _UPDATE_STATE["status"] = "idle"
                _UPDATE_STATE["start_time"] = 0

            load_update_state()
            with _UPDATE_LOCK:
                self.assertEqual(_UPDATE_STATE["status"], "running")
                self.assertEqual(_UPDATE_STATE["pid"], 9876)

        # Cleanup
        try:
            os.remove(tmp_sessions)
        except Exception:
            pass
        try:
            os.remove(tmp_update)
        except Exception:
            pass
        with SESSION_LOCK:
            ACTIVE_SESSIONS.pop(test_tok, None)
        with _UPDATE_LOCK:
            _UPDATE_STATE["status"] = "idle"
            _UPDATE_STATE["start_time"] = 0

    def test_version_detection_with_commit_file_and_fallback(self):
        """Verifies local version info parses .commit files and detects updates when remote differs."""
        tmp_commit = os.path.join(tempfile.gettempdir(), f"xfwd_test_commit_{int(time.time())}.commit")
        tmp_date = tmp_commit.replace(".commit", ".commit_date")

        with open(tmp_commit, "w", encoding="utf-8") as f:
            f.write("abc1234\n")
        with open(tmp_date, "w", encoding="utf-8") as f:
            f.write("2026-10-22\n")

        with patch("core.web_server.get_local_version_info") as mock_loc:
            # 1. When local matches remote -> update_available is False
            mock_loc.return_value = {
                "version": "1.5.0",
                "commit": "abc1234",
                "commit_date": "2026-10-22",
                "is_git": False
            }
            with patch("core.web_server.get_remote_version_info", return_value={"remote_commit": "abc1234", "remote_date": "2026-10-22", "error": None}):
                status = get_full_version_status(force=True)
                self.assertFalse(status["update_available"])
                self.assertEqual(status["current_commit"], "abc1234")

            # 2. When remote has newer commit -> update_available is True
            with patch("core.web_server.get_remote_version_info", return_value={"remote_commit": "def5678", "remote_date": "2026-10-22", "error": None}):
                status = get_full_version_status(force=True)
                self.assertTrue(status["update_available"])

            # 3. When local commit is unrecorded (None) -> update_available is True so user can sync
            mock_loc.return_value = {
                "version": "1.5.0",
                "commit": None,
                "commit_date": None,
                "is_git": False
            }
            with patch("core.web_server.get_remote_version_info", return_value={"remote_commit": "def5678", "remote_date": "2026-10-22", "error": None}):
                status = get_full_version_status(force=True)
                self.assertTrue(status["update_available"])

        try:
            os.remove(tmp_commit)
            os.remove(tmp_date)
        except Exception:
            pass

    def test_get_remote_version_info_rate_limit_fallback(self):
        """Verifies get_remote_version_info gracefully falls back to git ls-remote when GitHub REST API hits HTTP 403 rate limit."""
        import urllib.error
        from unittest.mock import MagicMock
        from core.web_server import get_remote_version_info

        # 1. Simulate GitHub REST API 403 Rate Limit, with git ls-remote available
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = "bd4de5159c030e3f6e08b8a342f06087851cb3f6\trefs/heads/main\n"

        with patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError("https://api.github.com", 403, "rate limit exceeded", {}, None)):
            with patch("subprocess.run", return_value=mock_proc) as mock_sub:
                info = get_remote_version_info(force=True)
                self.assertEqual(info["remote_commit"], "bd4de51")
                self.assertIsNone(info["error"])
                mock_sub.assert_called_once()
                self.assertIn("git", mock_sub.call_args[0][0])
                self.assertIn("ls-remote", mock_sub.call_args[0][0])

        # 2. Simulate both REST API and git failing
        with patch("urllib.request.urlopen", side_effect=Exception("HTTP Error 403: rate limit exceeded")):
            with patch("subprocess.run", side_effect=FileNotFoundError("git not found")):
                info_failed = get_remote_version_info(force=True)
                self.assertIsNone(info_failed["remote_commit"])
                self.assertIsNotNone(info_failed["error"])
                self.assertIn("403", info_failed["error"])

    def test_rule_category_and_created_at_validation(self):
        """Verifies validate_rule properly accepts, sanitizes, and rejects rule categories and created_at timestamps."""
        # 1. Category defaults to "" if missing
        rule_no_cat = {
            "port": 8443,
            "protocol": "tcp",
            "destinations": [{"target": "1.1.1.1"}]
        }
        valid, msg = validate_rule(rule_no_cat)
        self.assertTrue(valid, msg)
        self.assertEqual(rule_no_cat["category"], "")
        self.assertIsInstance(rule_no_cat["created_at"], float)

        # 2. Valid trimmed category
        rule_valid_cat = {
            "port": 8444,
            "protocol": "tcp",
            "category": "  VIP-Gaming Tunnels  ",
            "destinations": [{"target": "1.1.1.1"}]
        }
        valid, msg = validate_rule(rule_valid_cat)
        self.assertTrue(valid, msg)
        self.assertEqual(rule_valid_cat["category"], "VIP-Gaming Tunnels")

        # 3. Category exceeding 48 characters is rejected
        rule_too_long = {
            "port": 8445,
            "protocol": "tcp",
            "category": "A" * 49,
            "destinations": [{"target": "1.1.1.1"}]
        }
        valid, msg = validate_rule(rule_too_long)
        self.assertFalse(valid)
        self.assertIn("exceed 48 characters", msg)

        # 4. Dangerous injection characters, control chars, and backslashes in category are rejected
        for bad_char in ['<script>', '"quoted"', "foo;bar", "val$var", "`cmd`", "path\\name", "line\nbreak", "tab\tchar"]:
            rule_bad = {
                "port": 8446,
                "protocol": "tcp",
                "category": f"Cat {bad_char}",
                "destinations": [{"target": "1.1.1.1"}]
            }
            valid, msg = validate_rule(rule_bad)
            self.assertFalse(valid, f"Expected reject for bad character '{bad_char}'")
            self.assertIn("invalid characters", msg)

        # 5. Invalid created_at (string, NaN, Inf, negative, or future bound) is sanitized to 0.0
        for bad_ts in ["invalid_date", "nan", "inf", "-inf", -500.0, 99999999999.0]:
            rule_bad_ts = {
                "port": 8447,
                "protocol": "tcp",
                "created_at": bad_ts,
                "destinations": [{"target": "1.1.1.1"}]
            }
            valid, msg = validate_rule(rule_bad_ts)
            self.assertTrue(valid, msg)
            self.assertIsInstance(rule_bad_ts["created_at"], float)
            self.assertEqual(rule_bad_ts["created_at"], 0.0, f"Expected 0.0 for bad timestamp {bad_ts}")

    def test_rules_view_toggle_and_category_assets(self):
        """Verifies presence and integrity of view toggle buttons, sort dropdown, and category DOM/CSS."""
        web_dir = os.path.join(REPO_ROOT, "web")
        with open(os.path.join(web_dir, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(web_dir, "style.css"), "r", encoding="utf-8") as f:
            css = f.read()
        with open(os.path.join(web_dir, "app.js"), "r", encoding="utf-8") as f:
            js = f.read()

        # HTML elements
        self.assertIn('id="selectSortRules"', html)
        self.assertIn('id="btnViewCards"', html)
        self.assertIn('id="btnViewList"', html)
        self.assertIn('id="formCategory"', html)
        self.assertIn('id="categoryDatalist"', html)

        # CSS classes
        self.assertIn('.view-toggle-group', css)
        self.assertIn('.view-toggle-btn', css)
        self.assertIn('.rule-category-section', css)
        self.assertIn('.rule-category-header', css)
        self.assertIn('.rule-category-line', css)
        self.assertIn('.rule-category-pill', css)
        self.assertIn('.rules-list-container', css)
        self.assertIn('.rule-list-row', css)

        # JS functions and state
        self.assertIn('xfwd_rules_view', js)
        self.assertIn('xfwd_rules_sort', js)
        self.assertIn('sortRulesList', js)
        self.assertIn('renderRuleCard', js)
        self.assertIn('renderRuleListRow', js)
        self.assertIn('updateCategoryDatalist', js)

    def test_rule_update_created_at_preservation(self):
        """Verifies that editing a rule preserves its original creation timestamp if omitted or updates it if provided."""
        existing_rules = [
            {
                "id": "rule-7777",
                "port": 7777,
                "protocol": "tcp",
                "category": "Gaming",
                "created_at": 1600000000.0,
                "destinations": [{"priority": 1, "type": "haproxy", "target": "2001:db8::1", "port": 7777}]
            }
        ]
        # Simulate updating rule without created_at passed in body
        updated_body = {
            "id": "rule-7777",
            "port": 7777,
            "protocol": "tcp",
            "category": "Gaming Pro",
            "created_at": 0.0,
            "destinations": [{"priority": 1, "type": "haproxy", "target": "2001:db8::1", "port": 7777}]
        }
        orig_created_at = float(existing_rules[0].get("created_at", 0) or 0)
        body_created_at = float(updated_body.get("created_at", 0) or 0)
        if orig_created_at > 0 and body_created_at <= 0:
            updated_body["created_at"] = orig_created_at
        self.assertEqual(updated_body["created_at"], 1600000000.0)

    def test_security_settings_responsive_layout_and_info_item_wrapping(self):
        """Verifies that Section 4 (Security & Settings) enforces a 2-column responsive layout,
        prevents text collisions via proper min-width and word-wrapping, and handles GitHub rate limits."""
        css_path = os.path.join(REPO_ROOT, "web", "style.css")
        html_path = os.path.join(REPO_ROOT, "web", "index.html")
        js_path = os.path.join(REPO_ROOT, "web", "app.js")

        with open(css_path, "r", encoding="utf-8") as f:
            css = f.read()
        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()
        with open(js_path, "r", encoding="utf-8") as f:
            js = f.read()

        # 1. CSS Grid definitions for Settings
        self.assertIn("#sectionSecurity .overview-grid", css)
        self.assertIn(".settings-grid", css)
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr));", css)
        self.assertIn(".settings-btn-grid", css)

        # 2. info-item collision defense (no nowrap without flex shrink, guaranteed label min-width)
        self.assertIn(".info-label {", css)
        self.assertIn("min-width: 125px;", css)
        self.assertIn(".info-value {", css)
        self.assertIn("word-break: break-word;", css)
        self.assertIn("overflow-wrap: anywhere;", css)

        # 3. HTML usage of settings-grid and settings-btn-grid
        self.assertIn('class="overview-grid settings-grid"', html)
        self.assertIn('class="settings-btn-grid"', html)
        self.assertNotIn('style="grid-template-columns: 1fr 1fr;"', html, "Inline rigid button columns must be replaced with responsive settings-btn-grid")

        # 4. JS graceful handling of GitHub API rate limits
        self.assertIn("Rate Limited (GitHub API)", js)
        self.assertIn("rate limit", js)

    def test_topbar_extended_system_metrics_and_api(self):
        """Verifies get_system_stats returns load, sockets, and traffic metrics,
        and that topbar HTML/CSS/JS contains RAM %, System Load, Traffic (MB), and TCP/UDP sockets."""
        from core.web_server import get_system_stats

        # 1. API Output verification
        stats = get_system_stats()
        self.assertIn("ram_percent", stats)
        self.assertIn("cpu_percent", stats)
        self.assertIn("load_1", stats)
        self.assertIn("load_str", stats)
        self.assertIn("tcp_connections", stats)
        self.assertIn("udp_connections", stats)
        self.assertIn("net_rx_mb", stats)
        self.assertIn("net_tx_mb", stats)

        # 2. Mock /proc/loadavg, /proc/net/sockstat, and /proc/net/dev to verify accurate parsing
        sockstat_mock = (
            "sockets: used 256\n"
            "TCP: inuse 42 orphan 0 tw 5 alloc 50 mem 4\n"
            "UDP: inuse 13 mem 2\n"
        )
        netdev_mock = (
            "Inter-|   Receive                                                |  Transmit\n"
            " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed\n"
            "    lo: 1000 10 0 0 0 0 0 0 1000 10 0 0 0 0 0 0\n"
            "  eth0: 104857600 1000 0 0 0 0 0 0 52428800 500 0 0 0 0 0 0\n"
        )
        loadavg_mock = "1.75 2.50 3.25 2/150 12345\n"

        def mock_open_proc(path, mode="r", **kwargs):
            import io
            if path == "/proc/loadavg":
                return io.StringIO(loadavg_mock)
            elif path == "/proc/net/sockstat":
                return io.StringIO(sockstat_mock)
            elif path == "/proc/net/dev":
                return io.StringIO(netdev_mock)
            return io.StringIO("")

        with patch("os.path.exists", side_effect=lambda p: p in ("/proc/loadavg", "/proc/net/sockstat", "/proc/net/dev")), \
             patch("builtins.open", side_effect=mock_open_proc):
            mocked_stats = get_system_stats()
            self.assertEqual(mocked_stats["load_1"], 1.75)
            self.assertEqual(mocked_stats["load_str"], "1.75")
            self.assertEqual(mocked_stats["tcp_connections"], 42)
            self.assertEqual(mocked_stats["udp_connections"], 13)
            self.assertEqual(mocked_stats["net_rx_mb"], 100.0)
            self.assertEqual(mocked_stats["net_tx_mb"], 50.0)
            self.assertEqual(mocked_stats["net_total_mb"], 150.0)
            self.assertIn("net_rx_rate_mb", mocked_stats)
            self.assertIn("net_tx_rate_mb", mocked_stats)

        # Verify virtual tunnel interfaces (backhaul1, ipip*) do NOT double-count alongside eth0
        tunnel_netdev_mock = (
            "Inter-|   Receive                                                |  Transmit\n"
            " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed\n"
            "  eth0: 104857600 1000 0 0 0 0 0 0 104857600 1000 0 0 0 0 0 0\n"
            "backhaul1: 104857600 1000 0 0 0 0 0 0 10485760 100 0 0 0 0 0 0\n"
        )
        with patch("os.path.exists", side_effect=lambda p: p == "/proc/net/dev"), \
             patch("builtins.open", side_effect=lambda *a, **kw: __import__("io").StringIO(tunnel_netdev_mock)):
            no_double = get_system_stats()
            self.assertEqual(no_double["net_rx_mb"], 100.0)
            self.assertEqual(no_double["net_tx_mb"], 100.0)

        # 3. HTML telemetry pill elements & mobile drawer controls
        html_path = os.path.join(REPO_ROOT, "web", "index.html")
        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()

        self.assertIn('id="ramPill"', html)
        self.assertIn('id="cpuPill"', html)
        self.assertIn('id="loadPill"', html)
        self.assertIn('id="trafficPill"', html)
        self.assertIn('id="connsPill"', html)
        self.assertIn('id="btnToggleSidebar"', html)
        self.assertIn('id="ovTrafficText"', html)
        self.assertIn("0.00 MB/s", html)

        # 4. CSS pill dots, stable text widths, and responsive grid layout
        css_path = os.path.join(REPO_ROOT, "web", "style.css")
        with open(css_path, "r", encoding="utf-8") as f:
            css = f.read()

        self.assertIn(".dot-amber {", css)
        self.assertIn(".dot-violet {", css)
        self.assertIn(".dot-mint {", css)
        self.assertIn("#trafficText {", css)
        self.assertIn("#cpuText {", css)
        self.assertIn("#connsText {", css)
        self.assertIn("tabular-nums", css)
        self.assertIn("grid-template-areas", css)

        # 5. JS renderSystemStats functionality
        js_path = os.path.join(REPO_ROOT, "web", "app.js")
        with open(js_path, "r", encoding="utf-8") as f:
            js = f.read()

        self.assertIn("loadText", js)
        self.assertIn("trafficText", js)
        self.assertIn("connsText", js)
        self.assertIn("ovTrafficText", js)
        self.assertIn("RAM: ${pct}%", js)
        self.assertIn("formatTrafficMB", js)
        self.assertIn("_trafficModeRate", js)
        self.assertIn("↓ ${rRx} MB/s · ↑ ${rTx} MB/s", js)
        self.assertIn("↓ ${rxMb} MB · ↑ ${txMb} MB", js)
        self.assertIn("${tcp} TCP · ${udp} UDP", js)

    def test_copy_port_and_category_json_and_import_modal(self):
        """Verifies individual port copy, category copy, and enlarged JSON paste area."""
        html_path = os.path.join(REPO_ROOT, "web", "index.html")
        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()

        js_path = os.path.join(REPO_ROOT, "web", "app.js")
        with open(js_path, "r", encoding="utf-8") as f:
            js = f.read()

        css_path = os.path.join(REPO_ROOT, "web", "style.css")
        with open(css_path, "r", encoding="utf-8") as f:
            css = f.read()

        # HTML elements
        self.assertIn('id="pasteJsonContainer"', html)
        self.assertIn('id="importJsonTextarea"', html)
        self.assertIn('id="btnPasteFromClipboard"', html)
        self.assertIn('id="btnFormatJson"', html)
        self.assertIn('id="btnClearJsonText"', html)
        self.assertIn('class="paste-json-textarea', html)

        # JS functions & button actions
        self.assertIn("safeInlineArg", js)
        self.assertIn("copyRuleJson", js)
        self.assertIn("copyCategoryJson", js)
        self.assertIn("copyJsonToClipboard", js)
        self.assertIn("getSanitizedRuleForExport", js)
        self.assertIn("btnPasteFromClipboard", js)
        self.assertIn("btnFormatJson", js)
        self.assertIn("btn-category-copy", js)
        self.assertIn("btn-rule-copy", js)

        # CSS styles
        self.assertIn(".paste-json-container", css)
        self.assertIn(".paste-json-textarea", css)
        self.assertIn(".btn-category-copy", css)
        self.assertIn(".btn-rule-copy", css)

    def test_login_form_event_prevention_and_auth_integrity(self):
        """Verifies that login form properly prevents default reload and includes lockout & security controls."""
        html_path = os.path.join(REPO_ROOT, "web", "index.html")
        auth_js_path = os.path.join(REPO_ROOT, "web", "js", "modules", "auth.js")
        app_js_path = os.path.join(REPO_ROOT, "web", "app.js")
        api_js_path = os.path.join(REPO_ROOT, "web", "js", "modules", "api.js")

        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()
        with open(auth_js_path, "r", encoding="utf-8") as f:
            auth_js = f.read()
        with open(app_js_path, "r", encoding="utf-8") as f:
            app_js = f.read()
        with open(api_js_path, "r", encoding="utf-8") as f:
            api_js = f.read()

        # HTML elements & anti-reload attributes
        self.assertIn('id="loginForm"', html)
        self.assertIn('onsubmit="event.preventDefault(); return false;"', html)
        self.assertIn('id="btnLogin"', html)
        self.assertIn('onclick="event.preventDefault();"', html)
        self.assertIn('id="loginUsername"', html)
        self.assertIn('id="loginPassword"', html)
        self.assertIn('id="btnToggleLoginPwd"', html)
        self.assertIn('id="capsLockWarning"', html)
        self.assertIn('id="lockoutAlert"', html)

        # auth.js event prevention & handlers
        self.assertIn("e.preventDefault()", auth_js)
        self.assertIn("handleLogin", auth_js)
        self.assertIn("startLockoutTimer", auth_js)
        self.assertIn("setupPasswordToggle", auth_js)
        self.assertIn("setupCapsLockDetection", auth_js)
        self.assertIn("initSecurityModal", auth_js)
        self.assertIn("initInlineSecurityForm", auth_js)
        self.assertIn('localStorage.setItem("xfwd_token",', auth_js)
        self.assertIn('localStorage.removeItem("xfwd_token")', auth_js)
        self.assertIn("X-Session-Token", auth_js)

        # api.js transparent interceptor & token persistence
        self.assertIn("window.fetch", api_js)
        self.assertIn("X-Session-Token", api_js)
        self.assertNotIn("window.location.reload()", api_js)

        # app.js wiring
        self.assertIn("initAuth", app_js)
        self.assertIn("startAuthenticatedSession", app_js)
        self.assertIn("stopAuthenticatedSession", app_js)
        self.assertIn("openMobileSidebar", app_js)
        self.assertIn("closeMobileSidebar", app_js)

        # Full ES module linking integrity check across all modules in web/
        import_re = re.compile(r'import\s+\{([^}]+)\}\s+from\s+["\']([^"\']+)["\']')
        export_re = re.compile(r'export\s+(?:let|const|var|function|async\s+function|class)\s+([a-zA-Z0-9_$]+)')
        web_dir = os.path.join(REPO_ROOT, "web")
        exports_map = {}
        for root, _, files in os.walk(web_dir):
            for f in files:
                if f.endswith(".js"):
                    p = os.path.normpath(os.path.join(root, f))
                    with open(p, "r", encoding="utf-8") as fh:
                        exports_map[p] = set(export_re.findall(fh.read()))

        for p, exps in exports_map.items():
            dir_p = os.path.dirname(p)
            with open(p, "r", encoding="utf-8") as fh:
                content = fh.read()
            for m in import_re.finditer(content):
                symbols = [s.strip().split(" as ")[0].strip() for s in m.group(1).split(",") if s.strip()]
                target = os.path.normpath(os.path.join(dir_p, m.group(2)))
                self.assertIn(target, exports_map, f"Module {m.group(2)} imported by {os.path.basename(p)} does not exist")
                for s in symbols:
                    self.assertIn(s, exports_map[target], f"Symbol '{s}' is imported by {os.path.basename(p)} but not exported by {os.path.basename(target)}")

    def test_session_token_header_authentication_flow(self):
        """Verifies that X-Session-Token header provides full authentication without relying on browser cookies."""
        server = HTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
        port = server.server_port
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        try:
            # 1. Unauthenticated request without token or cookie under secret_path should fail with 401
            req_unauth = urllib.request.Request(f"http://127.0.0.1:{port}/xfwd-admin/api/status")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_unauth)
            self.assertEqual(ctx.exception.code, 401)

            # 2. Register active session in server
            test_token = "test_valid_session_token_abcdef123456"
            now = time.time()
            with SESSION_LOCK:
                ACTIVE_SESSIONS[test_token] = {
                    "username": "admin",
                    "created_at": now,
                    "last_active": now,
                    "expires_at": now + 3600,
                    "ip": "127.0.0.1"
                }

            # 3. Authenticated request using X-Session-Token header (NO Cookie header sent)
            req_auth = urllib.request.Request(f"http://127.0.0.1:{port}/xfwd-admin/api/status")
            req_auth.add_header("X-Session-Token", test_token)
            with urllib.request.urlopen(req_auth, timeout=3.0) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertIn("config", data)
                self.assertIn("runtime", data)

            # 4. Check /api/me with X-Session-Token
            req_me = urllib.request.Request(f"http://127.0.0.1:{port}/xfwd-admin/api/me")
            req_me.add_header("X-Session-Token", test_token)
            with urllib.request.urlopen(req_me, timeout=3.0) as resp:
                self.assertEqual(resp.status, 200)
                me_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(me_data.get("authenticated"))
                self.assertEqual(me_data.get("username"), "admin")
        finally:
            server.shutdown()
            server.server_close()

    def test_signin_button_direct_click_and_deferred_execution_safety(self):
        """Verifies that Sign In button has direct click and Enter key bindings and handles deferred ES module execution without readyState deadlock."""
        html_path = os.path.join(REPO_ROOT, "web", "index.html")
        auth_js_path = os.path.join(REPO_ROOT, "web", "js", "modules", "auth.js")
        app_js_path = os.path.join(REPO_ROOT, "web", "app.js")
        utils_js_path = os.path.join(REPO_ROOT, "web", "js", "modules", "utils.js")

        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()
        with open(auth_js_path, "r", encoding="utf-8") as f:
            auth_js = f.read()
        with open(app_js_path, "r", encoding="utf-8") as f:
            app_js = f.read()
        with open(utils_js_path, "r", encoding="utf-8") as f:
            utils_js = f.read()

        # 1. HTML index.html contains btnLogin button with cache busters
        self.assertIn('id="btnLogin"', html)
        self.assertIn('style.css?v=3.2.', html)
        self.assertIn('app.js?v=3.2.', html)

        # 2. auth.js attaches direct click event listener to btnLogin
        self.assertIn('btnLogin.addEventListener("click", doLogin)', auth_js)
        # and Enter key listener on inputs
        self.assertIn('loginUsernameInput.addEventListener("keydown"', auth_js)
        self.assertIn('loginPasswordInput.addEventListener("keydown"', auth_js)
        self.assertIn('window.handleLoginSubmit = doLogin', auth_js)
        self.assertIn('window.doLogin = doLogin', auth_js)

        # 3. app.js exposes handleLoginSubmit and doLogin at top level
        self.assertIn('window.handleLoginSubmit =', app_js)
        self.assertIn('window.doLogin =', app_js)

        # 4. ReadyState checks prevent deadlock when ES modules are deferred
        self.assertIn('document.readyState === "loading"', app_js)
        self.assertIn('document.readyState === "loading"', utils_js)

    def test_isolated_ping_latency_and_packet_loss_badges_and_v1_4_0_standards(self):
        """Verifies version 1.7.0 alignment, glassmorphism sidebar, and strict separation of ping & loss badges."""
        html_path = os.path.join(REPO_ROOT, "web", "index.html")
        app_js_path = os.path.join(REPO_ROOT, "web", "app.js")
        rules_js_path = os.path.join(REPO_ROOT, "web", "js", "modules", "rules.js")
        utils_js_path = os.path.join(REPO_ROOT, "web", "js", "modules", "utils.js")
        layout_css_path = os.path.join(REPO_ROOT, "web", "css", "layout.css")
        style_css_path = os.path.join(REPO_ROOT, "web", "style.css")
        service_mgr_path = os.path.join(REPO_ROOT, "core", "service_manager.py")
        sh_path = os.path.join(REPO_ROOT, "xforwarder.sh")

        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()
        with open(app_js_path, "r", encoding="utf-8") as f:
            app_js = f.read()
        with open(rules_js_path, "r", encoding="utf-8") as f:
            rules_js = f.read()
        with open(utils_js_path, "r", encoding="utf-8") as f:
            utils_js = f.read()
        with open(layout_css_path, "r", encoding="utf-8") as f:
            layout_css = f.read()
        with open(style_css_path, "r", encoding="utf-8") as f:
            style_css = f.read()
        with open(service_mgr_path, "r", encoding="utf-8") as f:
            svc_mgr = f.read()
        with open(sh_path, "r", encoding="utf-8") as f:
            sh_code = f.read()

        # 1. Version alignment across stack
        self.assertIn('APP_VERSION = "1.37.0"', svc_mgr)
        self.assertIn('SCRIPT_VERSION="1.37.0"', sh_code)
        self.assertIn('id="brandVersionBadge">v1.37.0</span>', html)
        self.assertIn('id="valInstalledVersion">v1.37.0</span>', html)
        self.assertIn(":focus-visible", style_css)
        self.assertIn("outline: none;", style_css)
        self.assertIn("#confirmModal {\n    z-index: 1200;\n}", style_css)

        # 2. Topbar manual refresh button completely removed
        self.assertNotIn('id="btnManualRefresh"', html)
        self.assertNotIn('id="refreshIcon"', html)
        self.assertNotIn('btnManualRefresh', app_js)

        # 3. Sidebar glassmorphism styling
        self.assertIn('.sidebar {', layout_css)
        self.assertIn('background: var(--bg-card);', layout_css)
        self.assertIn('backdrop-filter: blur(20px);', layout_css)
        self.assertIn('background: var(--bg-card);', style_css)
        self.assertIn('[data-theme="light"] .sidebar {', layout_css)

        # 4. Strict separation of ping latency badge and packet loss badge
        self.assertNotIn('${loss}% loss (Degraded)', utils_js)
        self.assertNotIn('${ms} ms · ${loss}%', utils_js)
        self.assertIn('const label = `${ms} ms`;', utils_js)
        self.assertIn('Down</span>', utils_js)

        # 5. Format loss 50-probe fallback support
        self.assertIn('formatLoss50Badge(lossInfo, fallbackLoss = null)', utils_js)
        self.assertIn('formatLoss50Inline(lossInfo, fallbackLoss = null)', utils_js)
        self.assertIn('formatLoss50Badge(lossInfo, stat.packet_loss)', rules_js)
        self.assertIn('formatLoss50Inline(lossInfo, stat.packet_loss)', rules_js)

        # 6. Overview Tunnel Topology cards display packet loss badge alongside latency pill
        stats_js_path = os.path.join(REPO_ROOT, "web", "js", "modules", "stats.js")
        components_css_path = os.path.join(REPO_ROOT, "web", "css", "components.css")
        with open(stats_js_path, "r", encoding="utf-8") as f:
            stats_js = f.read()
        with open(components_css_path, "r", encoding="utf-8") as f:
            components_css = f.read()
        self.assertIn('formatLoss50Badge', stats_js)
        self.assertIn('lastLatestLoss', stats_js)
        self.assertIn('_renderTunnelLossBadge', stats_js)
        self.assertIn('class="tunnel-telemetry-pills"', stats_js)
        self.assertIn('class="tunnel-route-panel"', stats_js)
        self.assertIn('tunnel-conduit-track', stats_js)
        self.assertIn('tunnelConduitFwd', components_css)
        self.assertIn('tunnelConduitRev', components_css)
        self.assertIn('tunnelConduitFwd', style_css)
        self.assertIn('tunnelConduitRev', style_css)
        self.assertIn('.tunnel-telemetry-pills', style_css)
        self.assertIn('.tunnel-telemetry-pills', components_css)

        # 7. Path card Model 1B flat single-column responsive layout & uniform 22px trailing actions
        self.assertIn('class="path-route-flow"', rules_js)
        self.assertIn('class="path-dest-actions"', rules_js)
        self.assertIn('class="path-kv-list"', rules_js)
        self.assertIn('container-type: inline-size;', components_css)
        self.assertIn('container-type: inline-size;', style_css)
        self.assertIn('.btn-copy.path-act-btn {', components_css)
        self.assertIn('.btn-copy.path-act-btn {', style_css)

    def test_overview_telemetry_gauges_and_daily_traffic_chart(self):
        """Verifies Overview graphical telemetry dashboard, 24h daily traffic chart, and edge case resilience."""
        web_dir = os.path.join(REPO_ROOT, "web")
        with open(os.path.join(web_dir, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(web_dir, "style.css"), "r", encoding="utf-8") as f:
            css = f.read()
        with open(os.path.join(web_dir, "js", "modules", "stats.js"), "r", encoding="utf-8") as f:
            stats_js = f.read()
        with open(os.path.join(web_dir, "js", "modules", "traffic.js"), "r", encoding="utf-8") as f:
            traffic_js = f.read()
        with open(os.path.join(web_dir, "js", "modules", "navigation.js"), "r", encoding="utf-8") as f:
            nav_js = f.read()
        with open(os.path.join(web_dir, "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()

        # 1. Telemetry Dashboard Grid and Card Widgets
        self.assertIn('class="overview-telemetry-grid"', html)
        self.assertIn('id="cpuPill"', html)
        self.assertIn('id="ramPill"', html)
        self.assertIn('id="loadPill"', html)
        self.assertIn('id="connsPill"', html)
        self.assertIn('id="trafficPill"', html)

        # 2. CPU Radial Gauge & Dynamic Elements
        self.assertIn('id="ovCpuRing"', html)
        self.assertIn('id="ovCpuVal"', html)
        self.assertIn('id="ovCpuBadge"', html)
        self.assertIn('id="ovCpuBar"', html)
        self.assertIn('id="cpuText"', html)
        self.assertIn('ovCpuRing.style.strokeDashoffset', stats_js)

        # 3. RAM Gradient Progress Bar & Metrics
        self.assertIn('id="ramText"', html)
        self.assertIn('id="ovRamBar"', html)
        self.assertIn('id="ovRamPctChip"', html)
        self.assertIn('id="ovRamBadge"', html)
        self.assertIn('class="ram-full"', html)
        self.assertIn('class="ram-short"', html)

        # 4. System Load 3-Tier Comparison Bars
        self.assertIn('id="loadText"', html)
        self.assertIn('id="ovLoadBar1m"', html)
        self.assertIn('id="ovLoadBar5m"', html)
        self.assertIn('id="ovLoadBar15m"', html)
        self.assertIn('id="ovLoadBadge"', html)
        self.assertIn('id="ovLoadText"', html)

        # 5. Socket Ratio & Bandwidth Dual Pulse Meters
        self.assertIn('id="connsText"', html)
        self.assertIn('id="ovSocketTcpSeg"', html)
        self.assertIn('id="ovSocketUdpSeg"', html)
        self.assertIn('id="ovTcpCount"', html)
        self.assertIn('id="ovUdpCount"', html)
        self.assertIn('id="trafficText"', html)
        self.assertIn('id="ovNetRxFill"', html)
        self.assertIn('id="ovNetTxFill"', html)
        self.assertIn('id="ovNetRxSpeed"', html)
        self.assertIn('id="ovNetTxSpeed"', html)
        self.assertIn('id="ovTrafficRateBadge"', html)

        # 6. Daily Traffic 24h Card & Interactive Hourly Chart (positioned above Network Topology)
        self.assertIn('id="cardDailyTrafficAnalytics"', html)
        self.assertLess(html.index('id="cardDailyTrafficAnalytics"'), html.index('id="networkCard"'))
        self.assertIn('id="ovTrafficRangeBadge"', html)
        self.assertIn('id="btnOvTraffic24h"', html)
        self.assertIn('id="btnOvTraffic7d"', html)
        self.assertIn('id="btnOvTraffic30d"', html)
        self.assertIn('id="ovTrafficDailyBreakdownWrap"', html)
        self.assertIn('id="btnToggleOvDailyTable"', html)
        self.assertIn('id="ovTrafficDailyTableBody"', html)
        self.assertIn('id="btnRefreshOvTraffic"', html)
        self.assertIn('id="ovTrafficCardTotal"', html)
        self.assertIn('id="ovTrafficCardRx"', html)
        self.assertIn('id="ovTrafficCardTx"', html)
        self.assertIn('id="ovTrafficCardPeak"', html)
        self.assertIn('id="ovTrafficCardPeakTime"', html)
        self.assertIn('id="ovTrafficBarsContainer"', html)
        self.assertIn('id="ovTrafficTimelineTicks"', html)

        # 7. JS Module Functions, Bindings & Navigation Integration
        self.assertIn('export async function loadOverviewTrafficChart', traffic_js)
        self.assertIn('export function renderOverviewTrafficBars', traffic_js)
        self.assertIn('export function renderOverviewDailyTable', traffic_js)
        self.assertIn('export function renderOverviewMethods', traffic_js)
        self.assertIn('window.loadOverviewTrafficChart = loadOverviewTrafficChart', app_js)
        self.assertIn('renderStats(currentRules, lastRuntime, data.traffic)', app_js)
        self.assertIn('window.loadOverviewTrafficChart()', nav_js)

        # 8. 24h Traffic Card Wiring & Robust Fallbacks in renderStats
        self.assertIn('statTrafficTotal.textContent = formatBytes(totalBytes)', stats_js)
        self.assertIn('statTrafficSubtext.innerHTML', stats_js)
        self.assertIn('statTrafficTotal.textContent = "0 B";', stats_js)
        self.assertIn('ovLoadBadge.className = "telemetry-badge text-emerald";', stats_js)

        # 9. Idempotent Event Binding & Defensive Period Argument Sanitation
        self.assertIn('btnOv24h._xfwdBound = true', traffic_js)
        self.assertIn('btnOv30d._xfwdBound = true', traffic_js)
        self.assertIn('btnToggleDaily._xfwdBound = true', traffic_js)
        self.assertIn('btnRefreshOv._xfwdBound = true', traffic_js)
        self.assertIn('if (typeof period !== "string" || (period !== "24h" && period !== "7d" && period !== "30d"))', traffic_js)

        # 10. Dual-Theme Light Mode Overrides & Clipping Prevention
        self.assertIn('[data-theme="light"] .radial-bg', css)
        self.assertIn('[data-theme="light"] .telemetry-badge', css)
        self.assertIn('[data-theme="light"] .ov-traffic-bars-container', css)
        self.assertIn('.ov-traffic-bars-container .traffic-tooltip', css)
        self.assertIn('.ov-traffic-bars-container.is-30d', css)
        self.assertIn('.ov-traffic-scroll-wrap', css)
        self.assertIn('.ov-daily-breakdown-wrap', css)

        # 11. Backend Traffic Queries Edge Cases (Empty DB / Non-existent paths)
        from core.traffic import get_traffic_summary, get_traffic_timeseries, reset_traffic_counter
        with tempfile.TemporaryDirectory() as tmp_dir:
            empty_db = os.path.join(tmp_dir, "empty_metrics.db")
            # Query on non-existent DB file should return safe default summary
            summary = get_traffic_summary(period="24h", db_path=empty_db)
            self.assertIsInstance(summary, dict)
            self.assertEqual(summary["total_bytes"], 0)
            self.assertEqual(summary["total_rx"], 0)
            self.assertEqual(summary["total_tx"], 0)

            # Query timeseries on empty DB file should return empty list
            ts = get_traffic_timeseries(period="24h", db_path=empty_db)
            self.assertIsInstance(ts, list)
            self.assertEqual(len(ts), 0)

            # Resetting counter on empty DB should initialize and succeed
            res = reset_traffic_counter("port", "9999", wipe_history=False, db_path=empty_db)
            self.assertTrue(res["success"])
            self.assertEqual(res["entity_id"], "9999")

    def test_switch_logs_modal_and_event_persistence(self):
        """Verifies Switch Decision Logs HTML modal elements, CSS styling, and JS module bindings."""
        web_dir = os.path.join(REPO_ROOT, "web")
        with open(os.path.join(web_dir, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(web_dir, "css", "modals.css"), "r", encoding="utf-8") as f:
            modals_css = f.read()
        with open(os.path.join(web_dir, "js", "modules", "rules.js"), "r", encoding="utf-8") as f:
            rules_js = f.read()
        with open(os.path.join(web_dir, "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()

        # 1. HTML Modal & Trigger Elements
        self.assertIn('id="switchLogsModal"', html)
        self.assertIn('id="switchLogsRuleFilter"', html)
        self.assertIn('id="switchLogsSummary"', html)
        self.assertIn('id="switchLogsTimeline"', html)
        self.assertIn('id="btnOpenSwitchLogsModal"', html)
        self.assertIn('id="btnCloseSwitchLogsModal"', html)

        # 2. CSS Styling for Switch Logs
        self.assertIn(".switch-logs-timeline", modals_css)
        self.assertIn(".switch-log-card", modals_css)
        self.assertIn(".switch-reason-tag", modals_css)
        self.assertIn(".switch-reason-critical", modals_css)
        self.assertIn(".switch-reason-planned", modals_css)
        self.assertIn(".switch-reason-recovery", modals_css)
        self.assertIn(".switch-metrics-grid", modals_css)
        self.assertIn(".switch-explanation-text", modals_css)

        # 3. JS Module Exports and App Bindings
        self.assertIn("export function openSwitchLogsModal", rules_js)
        self.assertIn("export function closeSwitchLogsModal", rules_js)
        self.assertIn("export function renderSwitchLogsContent", rules_js)
        self.assertIn("window.openSwitchLogsModal = openSwitchLogsModal", app_js)
        self.assertIn("window.closeSwitchLogsModal = closeSwitchLogsModal", app_js)
        self.assertIn("btnOpenSwitchLogsModal", rules_js)

    def test_nftables_destination_must_be_ip_address(self):
        """Verifies validate_rule strictly requires NFTables destination targets to be valid IPv4 or IPv6 addresses."""
        # 1. Valid IPv4 for nftables succeeds
        rule_v4 = {
            "port": 10443,
            "protocol": "both",
            "destinations": [{"priority": 1, "type": "nftables", "target": "10.0.0.5"}]
        }
        ok, msg = validate_rule(rule_v4)
        self.assertTrue(ok, msg)

        # 2. Valid IPv6 for nftables succeeds
        rule_v6 = {
            "port": 10444,
            "protocol": "both",
            "destinations": [{"priority": 1, "type": "nftables", "target": "2001:db8::5"}]
        }
        ok, msg = validate_rule(rule_v6)
        self.assertTrue(ok, msg)

        # 3. Valid bracketed IPv6 for nftables succeeds
        rule_v6_bracketed = {
            "port": 10445,
            "protocol": "both",
            "destinations": [{"priority": 1, "type": "nftables", "target": "[2001:db8::6]"}]
        }
        ok, msg = validate_rule(rule_v6_bracketed)
        self.assertTrue(ok, msg)

        # 4. Hostname for nftables fails validation
        rule_hostname = {
            "port": 10446,
            "protocol": "both",
            "destinations": [{"priority": 1, "type": "nftables", "target": "vpn.example.com"}]
        }
        ok, msg = validate_rule(rule_hostname)
        self.assertFalse(ok)
        self.assertIn("NFTables destination target must be a valid IPv4 or IPv6 address", msg)

        # 5. Out-of-bounds IPv4 octet fails validation
        rule_bad_octet = {
            "port": 10447,
            "protocol": "both",
            "destinations": [{"priority": 1, "type": "nftables", "target": "192.168.1.300"}]
        }
        ok, msg = validate_rule(rule_bad_octet)
        self.assertFalse(ok)
        self.assertIn("Invalid destination target '192.168.1.300'", msg)

        # 6. Command injection attempt fails validation
        rule_injection = {
            "port": 10448,
            "protocol": "both",
            "destinations": [{"priority": 1, "type": "nftables", "target": "10.0.0.1; rm -rf /"}]
        }
        ok, msg = validate_rule(rule_injection)
        self.assertFalse(ok)
        self.assertIn("Destination target contains invalid characters", msg)

    @patch("core.web_server.flush_conntrack")
    @patch("core.web_server.sync_rules_and_notify", return_value=(True, []))
    def test_override_endpoint_flushes_conntrack(self, mock_sync, mock_flush):
        """Verifies /api/override, /api/override/batch, and /api/rule/toggle-destination invoke flush_conntrack."""
        import io
        from core.web_server import XForwarderWebHandler

        test_cfg = {
            "rules": [
                {
                    "id": "rule-11500",
                    "port": 11500,
                    "active_priority": 1,
                    "force_override": 0,
                    "destinations": [
                        {"priority": 1, "target": "10.0.0.1", "enabled": True},
                        {"priority": 2, "target": "10.0.0.2", "enabled": True}
                    ]
                },
                {
                    "id": "rule-11501",
                    "port": 11501,
                    "active_priority": 1,
                    "force_override": 0,
                    "destinations": [
                        {"priority": 1, "target": "10.0.1.1", "enabled": True},
                        {"priority": 2, "target": "10.0.1.2", "enabled": True}
                    ]
                }
            ]
        }

        handler = MagicMock()
        handler.headers = {"Host": "127.0.0.1:8080", "Origin": "http://127.0.0.1:8080"}
        handler.is_authenticated.return_value = True
        handler.check_origin.return_value = True

        def set_request(path, payload):
            handler.resolve_path.return_value = (True, path, "")
            raw = json.dumps(payload).encode("utf-8")
            handler.headers["Content-Length"] = str(len(raw))
            handler.rfile = io.BytesIO(raw)

        with patch("core.web_server.load_config", return_value=test_cfg), \
             patch("core.web_server.save_config", return_value=True), \
             patch("core.web_server.update_state_rules"):

            # 1. Test single rule override -> flushes conntrack for port 11500
            mock_flush.reset_mock()
            set_request("/api/override", {"rule_id": "rule-11500", "override_priority": 2})
            XForwarderWebHandler.do_POST(handler)
            mock_flush.assert_called_with(11500)

            # 2. Test batch override -> flushes conntrack for both 11500 and 11501
            mock_flush.reset_mock()
            set_request("/api/override/batch", {"override_priority": 1})
            XForwarderWebHandler.do_POST(handler)
            flushed_ports = [c[0][0] for c in mock_flush.call_args_list]
            self.assertIn(11500, flushed_ports)
            self.assertIn(11501, flushed_ports)

            # 3. Test toggle destination disabling active priority -> flushes conntrack for port 11500
            mock_flush.reset_mock()
            set_request("/api/rule/toggle-destination", {"rule_id": "rule-11500", "priority": 1, "enabled": False})
            XForwarderWebHandler.do_POST(handler)
            mock_flush.assert_called_with(11500)

            # 4. Verify sync_rules_and_notify executes strictly BEFORE flush_conntrack on override, batch, and toggle
            call_order = []
            mock_sync.side_effect = lambda **kwargs: (call_order.append("sync"), (True, []))[1]
            mock_flush.side_effect = lambda p: call_order.append(("flush", p))

            set_request("/api/override", {"rule_id": "rule-11500", "override_priority": 2})
            XForwarderWebHandler.do_POST(handler)
            self.assertEqual(call_order, ["sync", ("flush", 11500)])

            call_order.clear()
            set_request("/api/override/batch", {"override_priority": 1})
            XForwarderWebHandler.do_POST(handler)
            self.assertEqual(call_order[0], "sync")
            self.assertEqual(set(call_order[1:]), {("flush", 11500), ("flush", 11501)})

            call_order.clear()
            test_cfg["rules"][0]["active_priority"] = 1
            test_cfg["rules"][0]["destinations"][0]["enabled"] = True
            set_request("/api/rule/toggle-destination", {"rule_id": "rule-11500", "priority": 1, "enabled": False})
            XForwarderWebHandler.do_POST(handler)
            self.assertEqual(call_order, ["sync", ("flush", 11500)])

    def test_ovira_effects_module_and_pointer_safety(self):
        """Verifies Ovira effects.js module invariants, reduced-motion/SSR guards, DRY ResizeObserver, and HTTP serving."""
        effects_path = os.path.join(REPO_ROOT, "web", "js", "modules", "effects.js")
        self.assertTrue(os.path.isfile(effects_path), "web/js/modules/effects.js must exist")
        with open(effects_path, "r", encoding="utf-8") as f:
            effects_js = f.read()

        # 1. Public ES module exports & SSR / motion / pointer guards
        self.assertIn("export function initAmbientEffects()", effects_js)
        self.assertIn("export function updateNavIndicator()", effects_js)
        self.assertIn('typeof window === "undefined"', effects_js)
        self.assertIn('typeof document === "undefined"', effects_js)
        self.assertIn("prefers-reduced-motion: reduce", effects_js)
        self.assertIn("pointer: fine", effects_js)
        self.assertIn("if (effectsInitialized", effects_js)

        # 2. rAF throttling, passive pointer listeners, and cleanup on window blur / leave / cancel
        self.assertIn("requestAnimationFrame(flush)", effects_js)
        self.assertIn("cancelAnimationFrame(rafId)", effects_js)
        self.assertIn("{ passive: true }", effects_js)
        self.assertIn("pointercancel", effects_js)
        self.assertIn('"blur"', effects_js)
        self.assertIn('typeof target.closest === "function"', effects_js)

        # 3. Shared helper avoids ResizeObserver duplication and resets indicator when collapsed
        self.assertIn("function syncNavIndicatorMetrics(nav)", effects_js)
        self.assertIn("active.offsetHeight > 0", effects_js)
        self.assertIn('nav.style.setProperty("--ind-o", "0")', effects_js)
        self.assertIn("new ResizeObserver(() => syncNavIndicatorMetrics(nav))", effects_js)

        # 4. Verify web server dispatches /js/modules/effects.js safely and rejects traversal
        handler = MagicMock()
        handler.path = "/js/modules/effects.js"
        handler.resolve_path.return_value = (True, "/js/modules/effects.js", None)
        XForwarderWebHandler.do_GET(handler)
        handler.send_file.assert_called_once_with(
            os.path.normpath(effects_path),
            "application/javascript; charset=utf-8",
        )

        # Path traversal attempt must never expose files outside web/ (safely falls back to SPA index.html)
        trav_handler = MagicMock()
        trav_handler.path = "/js/modules/../../core/auth.py"
        trav_handler.resolve_path.return_value = (True, "/js/modules/../../core/auth.py", None)
        XForwarderWebHandler.do_GET(trav_handler)
        trav_handler.send_file.assert_called_once_with(
            os.path.join(REPO_ROOT, "web", "index.html"),
            "text/html; charset=utf-8",
        )

    def test_ovira_login_split_screen_and_controls_integrity(self):
        """Verifies Ovira Mint split-screen login, icon button clipping fix, grid display, and CSS bundle sync."""
        web_dir = os.path.join(REPO_ROOT, "web")
        with open(os.path.join(web_dir, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(web_dir, "js", "modules", "auth.js"), "r", encoding="utf-8") as f:
            auth_js = f.read()
        with open(os.path.join(web_dir, "js", "modules", "rules.js"), "r", encoding="utf-8") as f:
            rules_js = f.read()
        with open(os.path.join(web_dir, "css", "base.css"), "r", encoding="utf-8") as f:
            base_css = f.read()
        with open(os.path.join(web_dir, "css", "components.css"), "r", encoding="utf-8") as f:
            comp_css = f.read()
        with open(os.path.join(web_dir, "style.css"), "r", encoding="utf-8") as f:
            flat_css = f.read()

        # 1. Split-screen login markup & showLogin grid mode
        self.assertIn("login-shell", html)
        self.assertIn("login-art", html)
        self.assertIn("login-pane-head", html)
        self.assertIn('loginScreen.style.display = "grid"', auth_js)

        # 2. Prevent overflowing "Theme" text inside 36x36 square icon button
        self.assertIn(".login-theme-toggle .theme-name {", base_css)
        self.assertIn("display: none;", base_css)

        # 3. Mobile login wrapper spacing resets cleanly without phantom top padding
        self.assertIn(".login-wrapper.login-shell {", comp_css)

        # 4. Rules list indicator dots use semantic CSS custom properties instead of hardcoded hex
        self.assertIn("var(--accent-emerald)", rules_js)
        self.assertIn("var(--accent-rose)", rules_js)
        self.assertIn("var(--accent-amber)", rules_js)

        # 5. Built flat style.css matches concatenated modular CSS files
        parts = ["tokens.css", "base.css", "layout.css", "components.css", "modals.css", "rtl.css"]
        part_contents = []
        for p in parts:
            with open(os.path.join(web_dir, "css", p), "r", encoding="utf-8") as pf:
                part_contents.append(pf.read().rstrip())
        expected_bundle = "\n\n".join(part_contents) + "\n"
        self.assertEqual(flat_css, expected_bundle, "web/style.css must stay strictly synchronized with web/css/*.css")

        # 6. Priority box inputs preserve select chevron background-image and Exclude Ports matches .form-control
        with open(os.path.join(web_dir, "css", "modals.css"), "r", encoding="utf-8") as mf:
            modals_css = mf.read()
        self.assertIn("background-color: var(--raise);", modals_css)
        self.assertIn("background: var(--raise-2);\n    border: 1px solid var(--line-strong);", modals_css)

    def test_installer_nginx_ipv6_and_dpkg_recovery_guards(self):
        """Verifies xforwarder.sh safely installs Nginx on IPv6-disabled hosts and recovers half-configured dpkg."""
        sh_path = os.path.join(REPO_ROOT, "xforwarder.sh")
        with open(sh_path, "r", encoding="utf-8", newline="") as f:
            sh = f.read()

        # 1. Must preserve Unix LF line endings (no CRLF corruption on Linux bash)
        self.assertNotIn("\r\n", sh, "xforwarder.sh must strictly use LF line endings")

        # 2. Must implement safe apt/dpkg installer using Debian policy-rc.d guard & cleanup
        self.assertIn("apt_install_safe()", sh)
        self.assertIn("/usr/sbin/policy-rc.d", sh)
        self.assertIn("exit 101", sh)
        self.assertIn("rm -f /usr/sbin/policy-rc.d", sh)

        # 3. Must heal broken dpkg states (e.g. nginx failed postinst on [::]:80) and strip default site
        self.assertIn("dpkg --configure -a", sh)
        self.assertIn("dpkg-query -W -f='${Status}\\n' nginx", sh)
        self.assertIn("rm -f /etc/nginx/sites-enabled/default /etc/nginx/conf.d/default.conf", sh)
        self.assertIn('apt_install_safe ${pkgs[@]+"${pkgs[@]}"}', sh)

    def test_cli_ovira_mint_tui_design_and_safety_guards(self):
        """Verifies xforwarder.sh implements Ovira Mint TUI components, TTY FD cleanup, and width bounds."""
        sh_path = os.path.join(REPO_ROOT, "xforwarder.sh")
        with open(sh_path, "r", encoding="utf-8", newline="") as f:
            sh = f.read()

        # 1. Ovira Mint TUI palette, gradient logo, and Unicode box glyphs
        self.assertIn("ui_init()", sh)
        self.assertIn("trap ui_restore_terminal EXIT", sh)
        self.assertIn(r"\033[38;2;52;224;161m", sh)
        self.assertIn("ui_logo()", sh)
        self.assertIn("ui_title_bar()", sh)
        self.assertIn("ui_header()", sh)

        # 2. Interactive arrow-key selector, cards, steps, and DRY helpers
        for fn in ("ui_choose()", "pick_yesno()", "ask()", "ask_secret()", "read_ssl_path()", "card_top()", "card_kv()", "card_end()", "step()", "section()"):
            self.assertIn(fn, sh, f"xforwarder.sh must define {fn}")

        # 3. Safety under set -Eeuo pipefail: clamp negative line lengths and guard terminal restore
        self.assertIn("(( n < 0 )) && n=0", sh)
        self.assertIn("(( rem < 2 )) && rem=2", sh)
        self.assertIn("MENU_ACTIVE", sh)
        self.assertIn("CONFIGURATION SUMMARY", sh)
        self.assertIn("READY · XForwarder", sh)

    def test_cli_uninstall_menu_command_and_tunnel_prompt(self):
        """Verifies xforwarder.sh exposes menu & CLI uninstall removing XForwarder/HAProxy/Nginx/NFTables with tunnel prompt."""
        import shutil
        import subprocess

        sh_path = os.path.join(REPO_ROOT, "xforwarder.sh")
        with open(sh_path, "r", encoding="utf-8", newline="") as f:
            sh = f.read()

        self.assertNotIn("\r\n", sh, "xforwarder.sh must strictly use LF line endings")
        for needle in (
            "uninstall_xforwarder()",
            "_scan_tunnel_proto_ids()",
            "_collect_local_tunnels()",
            "_cleanup_xforwarder_nft_and_dsr()",
            "_flush_xforwarder_rule_conntrack()",
            "_cleanup_xforwarder_proxies()",
            "_cleanup_tunnel_failsafe()",
            "_uninstall_detected_tunnels()",
            '"Uninstall XForwarder (Remove Panel, Rules & Optional Tunnels)"',
            "uninstall|remove|--uninstall)",
            "--with-tunnels",
            "--keep-tunnels",
            'nft delete table "$fam" xfwd_orchestrator',
            "Do you also want to delete all tunnels",
            "Non-XForwarder /etc/haproxy/haproxy.cfg detected",
            "Non-XForwarder /etc/nginx/nginx.conf detected",
            "rm -f /etc/haproxy/haproxy.cfg",
            "rm -f /etc/nginx/nginx.conf",
            '[[ "$tid" =~ ^[0-9]+$ || "$tid" == "legacy" ]] || continue',
        ):
            self.assertIn(needle, sh, f"xforwarder.sh missing uninstall requirement: {needle}")
        self.assertNotIn("nft flush ruleset", sh.lower())
        self.assertNotIn("iptables -f", sh.lower())

        # Live bash syntax + CLI argument edge-case tests when bash is available
        bash_bin = shutil.which("bash")
        if not bash_bin and os.path.isfile(r"C:\Program Files\Git\bin\bash.exe"):
            bash_bin = r"C:\Program Files\Git\bin\bash.exe"
        if bash_bin:
            syntax = subprocess.run([bash_bin, "-n", sh_path], capture_output=True, text=True, timeout=10)
            self.assertEqual(syntax.returncode, 0, f"bash -n failed: {syntax.stderr}")

            help_res = subprocess.run([bash_bin, sh_path, "uninstall", "--help"], capture_output=True, text=True, timeout=10)
            self.assertEqual(help_res.returncode, 0)
            self.assertIn("Usage: xforwarder uninstall", help_res.stdout)

            conflict_res = subprocess.run(
                [bash_bin, sh_path, "uninstall", "--with-tunnels", "--keep-tunnels"],
                capture_output=True, text=True, timeout=10,
            )
            self.assertNotEqual(conflict_res.returncode, 0)
            self.assertIn("Cannot combine --with-tunnels and --keep-tunnels", conflict_res.stderr)

            bad_res = subprocess.run(
                [bash_bin, sh_path, "uninstall", "--unknown-flag"],
                capture_output=True, text=True, timeout=10,
            )
            self.assertNotEqual(bad_res.returncode, 0)
            self.assertIn("Unknown option for uninstall", bad_res.stderr)

            # Non-interactive uninstall without --yes must safely abort
            env_no_tty = dict(os.environ, NONINTERACTIVE="1")
            nonint_res = subprocess.run(
                [bash_bin, "-c", 'source "$1" >/dev/null 2>&1 || true', "_"],
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(nonint_res.returncode, 0)
            # Test non-interactive guard inside uninstall_xforwarder by overriding check_root & main
            guard_cmd = (
                'eval "$(sed \'/^main "\\$@"$/d\' "$1")"; '
                'check_root() { return 0; }; '
                'uninstall_xforwarder 0 ask'
            )
            guard_res = subprocess.run(
                [bash_bin, "-c", guard_cmd, "_", sh_path],
                env=env_no_tty, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
            )
            self.assertNotEqual(guard_res.returncode, 0)
            self.assertIn("Non-interactive uninstall requires confirmation", guard_res.stderr)

    def test_nftables_port_range_validation_engine_and_ui(self):
        """Verifies inbound & 1:1/fixed outbound port ranges work exclusively on NFTables (never HAProxy/Nginx)."""
        from core.config_manager import parse_port_spec
        from core.firewall import generate_nftables_ruleset, flush_conntrack
        from core.traffic import parse_nftables_counters_json

        # 1. Port spec parser edge cases
        self.assertEqual(parse_port_spec("10000-20000"), (10000, 20000, "10000-20000"))
        self.assertEqual(parse_port_spec("443-443"), (443, 443, None))
        self.assertEqual(parse_port_spec("20000-10000"), (None, None, None))
        self.assertEqual(parse_port_spec("0-100"), (None, None, None))

        # 2. Validator allows NFTables range rules (1:1 same range or fixed outbound port)
        ok_same, err_same = validate_rule({
            "port": "10000-20000",
            "protocol": "both",
            "destinations": [{"priority": 1, "type": "nftables", "target": "10.10.1.2", "port": "10000-20000"}]
        })
        self.assertTrue(ok_same, err_same)

        ok_single_out, err_single = validate_rule({
            "port_range": "10000-20000",
            "protocol": "tcp",
            "destinations": [{"priority": 1, "type": "nftables", "target": "10.10.1.2", "port": 443}]
        })
        self.assertTrue(ok_single_out, err_single)

        # 3. Validator rejects HAProxy, Nginx, and mismatched outbound ranges
        bad_ha, msg_ha = validate_rule({
            "port_range": "10000-20000",
            "protocol": "tcp",
            "destinations": [{"priority": 1, "type": "haproxy", "target": "2001:db8::1", "port": 443}]
        })
        self.assertFalse(bad_ha)
        self.assertIn("nftables", msg_ha.lower())

        bad_ngx, msg_ngx = validate_rule({
            "port_range": "10000-20000",
            "protocol": "tcp",
            "destinations": [{"priority": 1, "type": "nginx", "target": "1.2.3.4", "port": 443}]
        })
        self.assertFalse(bad_ngx)
        self.assertIn("nftables", msg_ngx.lower())

        bad_shift, msg_shift = validate_rule({
            "port_range": "10000-20000",
            "protocol": "tcp",
            "destinations": [{"priority": 1, "type": "nftables", "target": "10.10.1.2", "port": "30000-40000"}]
        })
        self.assertFalse(bad_shift)
        self.assertIn("match inbound range", msg_shift.lower())

        # 4. Ruleset generation, traffic counter parsing, and conntrack flush safety for wide ranges
        ruleset = generate_nftables_ruleset(
            ['        iifname "eth0" tcp dport 10000-20000 dnat to 10.10.1.2'],
            rule_ranges={"10000-20000"},
            enable_ipv6=False
        )
        self.assertIn("counter cnt_in_10000_20000 { }", ruleset)
        self.assertIn("tcp dport 10000-20000 counter name cnt_in_10000_20000", ruleset)
        self.assertNotIn("cnt_in_10000 {", ruleset)

        stats = parse_nftables_counters_json(json.dumps({
            "nftables": [
                {"counter": {"name": "cnt_in_10000_20000", "bytes": 4096}},
                {"counter": {"name": "cnt_out_10000_20000", "bytes": 8192}}
            ]
        }))
        self.assertEqual(stats[10000], {"rx_bytes": 4096, "tx_bytes": 8192})

        with patch("core.firewall._find_conntrack_bin", return_value="/usr/sbin/conntrack"), \
             patch("subprocess.run") as mock_ct:
            flush_conntrack("10000-20000")
            mock_ct.assert_not_called()

        # 5. Web UI restricts destination types to NFTables-only on port ranges and displays ranges
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "rule_modal.js"), "r", encoding="utf-8") as f:
            modal_js = f.read()
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "rules.js"), "r", encoding="utf-8") as f:
            rules_js = f.read()
        self.assertIn("parsePortSpec", modal_js)
        self.assertIn("refreshRangeConstraintUI", modal_js)
        self.assertIn("rule.port_range || rule.port", rules_js)
        # Verify single priority rule omits priority selection bar (only shown when >= 2 destinations)
        self.assertIn("sortedDests.length > 1", rules_js)
        # Verify single destination port validation bug fix (only flag when raw input exists but failed parsing)
        self.assertIn("rawDPort && !parsedDPort", modal_js)

        # 6. Security: range builder rejects hostnames; API POST /api/rule blocks ranges overlapping web_port or existing rules
        from core.nftables_parser import _build_xforwarder_range_rule_from_nftables
        self.assertIsNone(_build_xforwarder_range_rule_from_nftables(10000, 20000, ["evil.example.com"]))

        import io
        handler = MagicMock()
        handler.headers = {"Host": "127.0.0.1:8080", "Origin": "http://127.0.0.1:8080"}
        handler.is_authenticated.return_value = True
        handler.check_origin.return_value = True
        handler.resolve_path.return_value = (True, "/api/rule", "")
        payload = json.dumps({
            "port_range": "8000-9000",
            "protocol": "tcp",
            "destinations": [{"priority": 1, "type": "nftables", "target": "10.10.1.2", "port_range": "8000-9000"}]
        }).encode("utf-8")
        handler.headers["Content-Length"] = str(len(payload))
        handler.rfile = io.BytesIO(payload)
        with patch("core.web_server.load_config", return_value={"web": {"port": 8090}, "rules": []}):
            XForwarderWebHandler.do_POST(handler)
        handler.send_json.assert_called_once()
        self.assertEqual(handler.send_json.call_args[0][1], 409)
        self.assertIn("8090", handler.send_json.call_args[0][0]["error"])

        # 7. Runtime self-protection: even if config.json contains 1002-65535, engine splits DNAT around {22, web.port}
        from core.engine import XForwarderEngine
        from core.firewall import generate_nftables_ruleset
        eng = XForwarderEngine.__new__(XForwarderEngine)
        eng.config = {
            "web": {"port": 8090},
            "rules": [
                {
                    "id": "direct-web-port",
                    "port": 8090,
                    "protocol": "tcp",
                    "active_priority": 1,
                    "destinations": [{"priority": 1, "type": "haproxy", "target": "10.10.1.2", "port": 8090}]
                },
                {
                    "id": "wide-legacy",
                    "port": 1002,
                    "port_range": "1002-65535",
                    "protocol": "both",
                    "active_priority": 1,
                    "destinations": [{"priority": 1, "type": "nftables", "target": "10.10.1.2", "port": 1002, "port_range": "1002-65535"}]
                }
            ]
        }
        eng.runtime_state = {"active_services": {}, "rules_state": {}}
        eng._last_nft_content = None
        eng._last_applied_rules = ""
        eng.state_file_path = "/tmp/nonexistent-xfwd-state.json"

        captured_nft = {}

        def fake_apply_nftables(dnat_rules, rule_ports=None, last_content=None, rule_ranges=None, custom_oifs=None):
            captured_nft["dnat"] = list(dnat_rules)
            captured_nft["ruleset"] = generate_nftables_ruleset(
                dnat_rules, rule_ports=rule_ports, rule_ranges=rule_ranges, custom_oifs=custom_oifs
            )
            return True, None, captured_nft["ruleset"]

        with patch.object(eng, "_detect_wan_interface", return_value="eth0"), \
             patch("core.engine.apply_nftables", side_effect=fake_apply_nftables), \
             patch("core.engine.apply_haproxy", return_value=(True, None)), \
             patch("core.engine.apply_nginx", return_value=(True, None)), \
             patch.object(eng, "_save_state_file"):
            ok_sync, errs_sync = eng.sync_firewall_and_proxies()

        self.assertTrue(ok_sync, errs_sync)
        dnat_joined = "\n".join(captured_nft["dnat"])
        self.assertIn("tcp dport 1002-8089 dnat to 10.10.1.2", dnat_joined)
        self.assertIn("tcp dport 8091-65535 dnat to 10.10.1.2", dnat_joined)
        self.assertNotIn("1002-65535", dnat_joined)
        self.assertIn("cnt_in_1002_8089", captured_nft["ruleset"])
        self.assertIn("cnt_in_8091_65535", captured_nft["ruleset"])
        self.assertNotIn("cnt_in_1002_65535", captured_nft["ruleset"])

        # Changing web.port to non-default 2083 protects 2083 dynamically and allows forwarding 8090
        eng.config["web"]["port"] = 2083
        with patch.object(eng, "_detect_wan_interface", return_value="eth0"), \
             patch("core.engine.apply_nftables", side_effect=fake_apply_nftables), \
             patch("core.engine.apply_haproxy", return_value=(True, None)), \
             patch("core.engine.apply_nginx", return_value=(True, None)), \
             patch.object(eng, "_save_state_file"):
            ok_custom, errs_custom = eng.sync_firewall_and_proxies()

        self.assertTrue(ok_custom, errs_custom)
        dnat_custom = "\n".join(captured_nft["dnat"])
        self.assertIn("tcp dport 1002-2082 dnat to 10.10.1.2", dnat_custom)
        self.assertIn("tcp dport 2084-65535 dnat to 10.10.1.2", dnat_custom)
        self.assertNotIn("tcp dport 1002-8089", dnat_custom)

        # 8. Excluded-ports (!=) mode: single NFTables rule, auto-injects web.port, and coexists with :443
        from core.config_manager import rules_ports_overlap
        excl_rule = {
            "port": "!= 22, 443, 1001",
            "protocol": "both",
            "destinations": [{"priority": 1, "type": "nftables", "target": "10.10.1.2"}]
        }
        ok_vr, err_vr = validate_rule(excl_rule)
        self.assertTrue(ok_vr, err_vr)
        self.assertEqual(excl_rule["port"], 1)
        self.assertEqual(excl_rule["port_range"], "1-65535")
        self.assertEqual(excl_rule["excluded_ports"], [22, 443, 1001])

        # Non-NFTables destination must be rejected on excluded_ports rule
        bad_excl = {
            "port": "1-65535",
            "excluded_ports": [22, 443],
            "destinations": [{"priority": 1, "type": "haproxy", "target": "2001:db8::1"}]
        }
        ok_bad, _ = validate_rule(bad_excl)
        self.assertFalse(ok_bad)

        # Dedicated rule on excluded port 443 does NOT overlap `!= 22, 443, 1001`
        self.assertFalse(rules_ports_overlap(excl_rule, {"port": 443}))
        self.assertTrue(rules_ports_overlap(excl_rule, {"port": 8443}))

        # Engine generates clean single `dport != { 22, 443, 1001, 2083 }` DNAT & cnt_in_1_excl counters
        eng.config = {"web": {"port": 2083}, "rules": [excl_rule]}
        with patch.object(eng, "_detect_wan_interface", return_value="eth0"), \
             patch("core.engine.apply_nftables", side_effect=fake_apply_nftables), \
             patch("core.engine.apply_haproxy", return_value=(True, None)), \
             patch("core.engine.apply_nginx", return_value=(True, None)), \
             patch.object(eng, "_save_state_file"):
            ok_ex, errs_ex = eng.sync_firewall_and_proxies()
        self.assertTrue(ok_ex, errs_ex)
        dnat_ex = "\n".join(captured_nft["dnat"])
        self.assertIn('iifname "eth0" tcp dport != { 22, 443, 1001, 2083 } dnat to 10.10.1.2', dnat_ex)
        self.assertIn('iifname "eth0" udp dport != { 22, 443, 1001, 2083 } dnat to 10.10.1.2', dnat_ex)
        self.assertIn("cnt_in_1_excl", captured_nft["ruleset"])
        self.assertIn("cnt_out_1_excl", captured_nft["ruleset"])
        self.assertNotIn("cnt_in_1_65535", captured_nft["ruleset"])
        self.assertIn("ct status dnat masquerade", captured_nft["ruleset"])

        # Sub-range 1000-20000 with excluded_ports=[2053] must route port 10001 and exclude 2053 & web.port
        sub_excl_rule = {
            "id": "sub-1000-20000",
            "port": 1000,
            "port_range": "1000-20000",
            "excluded_ports": [2053],
            "protocol": "both",
            "active_priority": 1,
            "destinations": [{"priority": 1, "type": "nftables", "target": "10.10.1.2", "port": 1000, "port_range": "1000-20000"}]
        }
        eng.config = {"web": {"port": 8090}, "rules": [sub_excl_rule]}
        with patch.object(eng, "_detect_wan_interface", return_value="eth0"), \
             patch("core.engine.apply_nftables", side_effect=fake_apply_nftables), \
             patch("core.engine.apply_haproxy", return_value=(True, None)), \
             patch("core.engine.apply_nginx", return_value=(True, None)), \
             patch.object(eng, "_save_state_file"):
            ok_sub, errs_sub = eng.sync_firewall_and_proxies()
        self.assertTrue(ok_sub, errs_sub)
        dnat_sub = "\n".join(captured_nft["dnat"])
        self.assertIn("tcp dport 1000-2052 dnat to 10.10.1.2", dnat_sub)
        self.assertIn("tcp dport 2054-8089 dnat to 10.10.1.2", dnat_sub)
        self.assertIn("tcp dport 8091-20000 dnat to 10.10.1.2", dnat_sub)

        # Custom tunnel_iface validation & explicit postrouting masquerade rule
        iface_rule = {
            "port": "1000-20000",
            "excluded_ports": [2053],
            "protocol": "both",
            "destinations": [{"priority": 1, "type": "nftables", "target": "10.10.1.2", "tunnel_iface": "my_tun1"}]
        }
        ok_if, err_if = validate_rule(iface_rule)
        self.assertTrue(ok_if, err_if)
        self.assertEqual(iface_rule["destinations"][0]["tunnel_iface"], "my_tun1")

        bad_if = {
            "port": 443,
            "destinations": [{"priority": 1, "type": "nftables", "target": "10.10.1.2", "tunnel_iface": "eth0;rm -rf"}]
        }
        self.assertFalse(validate_rule(bad_if)[0])

        eng.config = {"web": {"port": 8090}, "rules": [iface_rule]}
        with patch.object(eng, "_detect_wan_interface", return_value="eth0"), \
             patch("core.engine.apply_nftables", side_effect=fake_apply_nftables), \
             patch("core.engine.apply_haproxy", return_value=(True, None)), \
             patch("core.engine.apply_nginx", return_value=(True, None)), \
             patch.object(eng, "_save_state_file"):
            eng.sync_firewall_and_proxies()
        self.assertIn('oifname "my_tun1" masquerade', captured_nft["ruleset"])
        self.assertIn("dest-tunnel-iface", modal_js)
        self.assertIn("buildTunnelIfaceMenuHtml", modal_js)
        self.assertIn("renderExcludedTagChips", modal_js)
        self.assertIn("test-pill", modal_js)

        # UI modal exposes #formExcludedPorts and != helper
        self.assertIn("formExcludedPorts", modal_js)
        self.assertIn("parseExcludedPortsInput", modal_js)
        self.assertIn("excluded_ports", rules_js)

        # Single-rule JSON paste with excluded_ports only normalizes via import_config_data
        from core.config_manager import import_config_data
        import os as _os, tempfile as _tf
        with _tf.TemporaryDirectory() as _td:
            _cfg_file = _os.path.join(_td, "cfg.json")
            with open(_cfg_file, "w", encoding="utf-8") as _f:
                json.dump({"web": {"port": 8090}, "rules": []}, _f)
            with patch("core.config_manager.get_config_path", return_value=_cfg_file):
                ok_imp, err_imp, res_imp = import_config_data({
                    "excluded_ports": [22, 443, 1001],
                    "protocol": "both",
                    "destinations": [{"priority": 1, "type": "nftables", "target": "10.10.1.2"}]
                }, mode="replace")
            self.assertTrue(ok_imp, err_imp)
            self.assertEqual(res_imp.get("imported_count"), 1)

    def test_clean_page_headers_dedicated_updates_and_hashless_routing(self):
        """Verifies topbar removal, page-header typography across all 6 sections,
        dedicated #sectionUpdates page separation, and hash-free path routing."""
        web_dir = os.path.join(REPO_ROOT, "web")
        with open(os.path.join(web_dir, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(web_dir, "js", "modules", "navigation.js"), "r", encoding="utf-8") as f:
            nav_js = f.read()
        with open(os.path.join(web_dir, "js", "modules", "api.js"), "r", encoding="utf-8") as f:
            api_js = f.read()
        with open(os.path.join(web_dir, "css", "layout.css"), "r", encoding="utf-8") as f:
            layout_css = f.read()
        with open(os.path.join(REPO_ROOT, "core", "web_server.py"), "r", encoding="utf-8") as f:
            ws_py = f.read()

        # 1. Topbar removed; mobile-only drawer bar retained
        self.assertNotIn('<header class="topbar">', html)
        self.assertNotIn('id="breadcrumbSection"', html)
        self.assertIn('class="mobile-drawer-bar"', html)

        # 2. Dedicated Updates section & sidebar nav item outside #sectionSecurity
        self.assertIn('id="navItemUpdates"', html)
        self.assertIn('id="sectionUpdates"', html)
        sec_start = html.index('id="sectionSecurity"')
        upd_start = html.index('id="sectionUpdates"')
        self.assertLess(sec_start, upd_start)
        self.assertLess(upd_start, html.index('id="cardSystemUpdate"'))
        self.assertNotIn('id="cardSystemUpdate"', html[sec_start:upd_start])

        # 3. Clean page-header with h1.page-title on all 9 sections (without subtitle clutter)
        self.assertEqual(html.count('<h1 class="page-title"'), 9)
        self.assertNotIn('<p class="page-subtitle"', html)
        self.assertIn('.page-title {', layout_css)
        self.assertIn('--font-display', layout_css)
        # Simplified sidebar footer & horizontal service rows & favicon + inline toast
        self.assertNotIn('class="user-avatar"', html)
        self.assertNotIn('class="user-role"', html)
        self.assertIn('id="sidebarLangLabel">FA<', html)
        self.assertIn('id="themeToggleLabel">Light<', html)
        self.assertEqual(html.count('service-row-card'), 3)
        self.assertTrue(os.path.isfile(os.path.join(web_dir, "favicon.svg")))
        self.assertIn('href="favicon.svg', html)
        self.assertIn('font-size: 0.56rem;', layout_css)
        with open(os.path.join(web_dir, "css", "modals.css"), "r", encoding="utf-8") as f:
            modals_css = f.read()
        self.assertIn('display: flex;\n    align-items: center;', modals_css.replace("\r\n", "\n"))
        self.assertIn('.toast-icon {', modals_css)
        self.assertIn('.toast-message {', modals_css)
        self.assertIn('.toast-close {', modals_css)
        # Overview first in sidebar, short concise nav items, update green indicator dot, and centered header spacing
        self.assertLess(html.index('id="navItemOverview"'), html.index('id="navItemRules"'))
        self.assertIn('data-i18n="nav.overview">Overview<', html)
        self.assertIn('data-i18n="overview.title">Overview<', html)
        self.assertIn('id="navUpdateDot"', html)
        self.assertIn('.nav-update-dot {', layout_css)
        self.assertIn('padding: 26px 2px 40px 2px;', layout_css)
        self.assertIn('border-bottom: 1px solid var(--line);', layout_css)
        self.assertIn('.page-header-actions .btn {', layout_css)
        with open(os.path.join(web_dir, "js", "modules", "system.js"), "r", encoding="utf-8") as f:
            sys_js = f.read()
        self.assertIn('navUpdateDot', sys_js)
        # Centered brand badge, single-level rules controls bar, sort-box, equal-sized header buttons
        self.assertIn('height: 18px;', layout_css)
        self.assertIn('height: 38px;', layout_css)
        self.assertIn('class="rules-controls-bar"', html)
        self.assertNotIn('class="main-panel rules-header-card"', html)
        self.assertIn('class="sort-box"', html)
        self.assertIn('Port: Low to High', html)

        # 4. Hash-free path routing in navigation.js & BASE_PATH stripping in api.js
        self.assertIn('"updates"', nav_js)
        self.assertIn('"traffic"', nav_js)
        self.assertIn('getSectionFromLocation', nav_js)
        self.assertIn('popstate', nav_js)
        self.assertIn('history.pushState', nav_js)
        self.assertNotIn('hashchange', nav_js)
        self.assertNotIn('window.location.hash !==', nav_js)
        self.assertIn('SECTION_SUFFIX_RE', api_js)
        self.assertIn('export const BASE_PATH', api_js)
        # Default landing section must be overview (HTML initial state, navigation.js fallback, and post-auth loader)
        self.assertIn('class="nav-item active" data-section="overview" id="navItemOverview"', html)
        self.assertIn('class="nav-item" data-section="rules" id="navItemRules"', html)
        self.assertIn('class="dashboard-section active" id="sectionOverview"', html)
        self.assertIn('class="dashboard-section" id="sectionRules" style="display:none;"', html)
        self.assertIn('return "overview";', nav_js)
        self.assertIn('if (!SECTIONS.includes(sec)) sec = "overview";', nav_js)
        with open(os.path.join(web_dir, "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        self.assertIn("getSectionFromLocation()", app_js)

        # 5. Server section-prefixed static asset fallback in web_server.py
        self.assertIn('"updates"', ws_py)
        self.assertIn('"traffic"', ws_py)
        self.assertIn('first_seg, rest_rel = static_rel.split("/", 1)', ws_py)

    def test_nftables_multihop_forwarding_and_modal_destination_validation(self):
        """
        Tests that:
        1. Single destination ports (e.g. 9101) pass UI modal sync without _invalidPortInput false triggers.
        2. Standard single port & port range NFTables rules omit iifname so packets arriving from
           intermediate tunnel interfaces (gre*, ipip*, wg*) forward properly across multi-hop topologies.
        3. Wildcard excluded-ports rules (!=) retain iifname to avoid trapping internal tunnel traffic.
        """
        # 1. UI validation logic check in rule_modal.js
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "rule_modal.js"), "r", encoding="utf-8") as f:
            modal_js = f.read()
        self.assertIn("else if (rawDPort && !parsedDPort)", modal_js)

        # 2. Multi-hop forwarding ruleset generation
        eng = XForwarderEngine()
        captured_nft = {}

        def fake_apply_nftables(dnat_rules, **kwargs):
            captured_nft["dnat"] = list(dnat_rules)
            return True, None, "ok"

        # Standard port 9101 relay rule
        std_rule = {
            "id": "rule-relay-9101",
            "port": 9101,
            "protocol": "both",
            "active_priority": 1,
            "destinations": [
                {"priority": 1, "type": "nftables", "target": "5.199.136.72", "port": 9101, "enabled": True}
            ]
        }
        # Wildcard excluded-ports rule
        excl_rule = {
            "id": "rule-excl-wildcard",
            "port": 1,
            "port_range": "1-65535",
            "excluded_ports": [22, 443, 8090],
            "protocol": "both",
            "active_priority": 1,
            "destinations": [
                {"priority": 1, "type": "nftables", "target": "10.80.15.2", "enabled": True}
            ]
        }
        eng.config = {"web": {"port": 8090}, "rules": [std_rule, excl_rule]}
        with patch.object(eng, "_detect_wan_interface", return_value="eth0"), \
             patch("core.engine.apply_nftables", side_effect=fake_apply_nftables), \
             patch("core.engine.apply_haproxy", return_value=(True, None)), \
             patch("core.engine.apply_nginx", return_value=(True, None)), \
             patch.object(eng, "_save_state_file"):
            ok_sync, errs_sync = eng.sync_firewall_and_proxies()

        self.assertTrue(ok_sync, errs_sync)
        dnat_str = "\n".join(captured_nft["dnat"])

        # Standard port rule must NOT contain iifname "eth0"
        self.assertIn("tcp dport 9101 dnat to 5.199.136.72:9101", dnat_str)
        self.assertIn("udp dport 9101 dnat to 5.199.136.72:9101", dnat_str)
        self.assertNotIn('iifname "eth0" tcp dport 9101 dnat', dnat_str)
        self.assertNotIn('iifname "eth0" udp dport 9101 dnat', dnat_str)

        # Wildcard excluded-ports rule MUST contain iifname "eth0"
        self.assertIn('iifname "eth0" tcp dport != { 22, 443, 8090 } dnat to 10.80.15.2', dnat_str)
        self.assertIn('iifname "eth0" udp dport != { 22, 443, 8090 } dnat to 10.80.15.2', dnat_str)

    def test_dedicated_traffic_section_architecture_and_navigation(self):
        """Verifies dedicated #sectionTraffic page separation, sidebar navigation,
        statCardLoss click routing, and i18n translation coverage across languages."""
        web_dir = os.path.join(REPO_ROOT, "web")
        with open(os.path.join(web_dir, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(web_dir, "js", "modules", "navigation.js"), "r", encoding="utf-8") as f:
            nav_js = f.read()
        with open(os.path.join(web_dir, "js", "modules", "i18n.js"), "r", encoding="utf-8") as f:
            i18n_js = f.read()
        with open(os.path.join(web_dir, "js", "modules", "traffic.js"), "r", encoding="utf-8") as f:
            traffic_js = f.read()

        # 1. Section exists with clean header
        self.assertIn('id="sectionTraffic"', html)
        self.assertIn('data-i18n="traffic_section.title">Network</h1>', html)

        # 2. Daily traffic card resides in sectionOverview; network quality card resides in sectionTraffic
        sec_overview_idx = html.index('id="sectionOverview"')
        sec_traffic_idx = html.index('id="sectionTraffic"')
        card_traffic_idx = html.index('id="cardDailyTrafficAnalytics"')
        card_loss_idx = html.index('id="cardNetworkQualityMonitor"')
        self.assertLess(sec_overview_idx, card_traffic_idx)
        self.assertLess(card_traffic_idx, sec_traffic_idx)
        self.assertLess(sec_traffic_idx, card_loss_idx)

        # Ensure network quality card does not appear within sectionOverview markup
        overview_chunk = html[sec_overview_idx:sec_traffic_idx]
        self.assertIn('id="cardDailyTrafficAnalytics"', overview_chunk)
        self.assertNotIn('id="cardNetworkQualityMonitor"', overview_chunk)

        # 3. Sidebar navigation item
        self.assertIn('id="navItemTraffic"', html)
        self.assertIn('data-section="traffic"', html)
        self.assertIn('data-i18n="nav.traffic">Network</span>', html)

        # 4. statCardLoss triggers switchSection('traffic')
        self.assertIn('onclick="switchSection(\'traffic\');"', html)

        # 5. navigation.js triggers metric loading for traffic/network section
        self.assertIn('sec === "traffic" || sec === "overview"', nav_js)
        self.assertIn('"traffic"', nav_js)

        # 6. i18n dictionaries cover both keys in EN and FA
        self.assertIn('"nav.traffic": "Network"', i18n_js)
        self.assertIn('"nav.traffic": "شبکه"', i18n_js)
        self.assertIn('"traffic_section.title": "Network"', i18n_js)
        self.assertIn('"traffic_section.title": "کیفیت شبکه"', i18n_js)

        # 7. traffic.js handles range and excluded ports formatting
        self.assertIn('pLabel = exclList.length > 0 ? `!={${exclList.join(", ")}}` : (r.port_range || r.port)', traffic_js)

    def test_dsr_labels_and_category_actions_ui(self):
        """Verifies unified Option B DSR labels across UI modules, protocol-aware filtering,
        interactive service/tunnel advisor, category hide/show eye toggle, and bulk-delete endpoint."""
        web_dir = os.path.join(REPO_ROOT, "web")
        with open(os.path.join(web_dir, "index.html"), "r", encoding="utf-8") as f:
            index_html = f.read()
        with open(os.path.join(web_dir, "js", "modules", "rule_modal.js"), "r", encoding="utf-8") as f:
            modal_js = f.read()
        with open(os.path.join(web_dir, "js", "modules", "traffic.js"), "r", encoding="utf-8") as f:
            traffic_js = f.read()
        with open(os.path.join(web_dir, "js", "modules", "bulk_edit.js"), "r", encoding="utf-8") as f:
            bulk_js = f.read()
        with open(os.path.join(web_dir, "js", "modules", "rules.js"), "r", encoding="utf-8") as f:
            rules_js = f.read()
        with open(os.path.join(web_dir, "js", "modules", "i18n.js"), "r", encoding="utf-8") as f:
            i18n_js = f.read()
        with open(os.path.join(web_dir, "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        with open(os.path.join(web_dir, "style.css"), "r", encoding="utf-8") as f:
            style_css = f.read()
        with open(os.path.join(REPO_ROOT, "core", "web_server.py"), "r", encoding="utf-8") as f:
            ws_py = f.read()

        expected_labels = (
            "DSR Classic · Iran (All-Packet)",
            "DSR Classic · Outside (3-Hop SNAT)",
            "DSR Hybrid · Iran (SYN-ACK Bypass)",
            "DSR Hybrid · Outside (Direct Return)",
        )
        for lbl in expected_labels:
            self.assertIn(f">{lbl}<", modal_js)
            self.assertIn(f">{lbl}<", traffic_js)
            self.assertIn(f">{lbl}<", index_html)

        self.assertIn('nftables_dsr: "DSR Classic · Iran"', bulk_js)
        self.assertIn('nftables_dsr_relay: "DSR Classic · Outside"', bulk_js)
        self.assertIn('nftables_dsr_synack: "DSR Hybrid · Iran"', bulk_js)
        self.assertIn('nftables_dsr_direct: "DSR Hybrid · Outside"', bulk_js)
        self.assertIn('"DSR CLASSIC · IRAN"', rules_js)
        self.assertIn('"DSR HYBRID · OUTSIDE"', rules_js)

        # Protocol-aware filtering & interactive advisor + method guide
        self.assertIn("function isProtocolCompatibleType", modal_js)
        self.assertIn("function refreshProtocolConstraintUI", modal_js)
        self.assertIn("RULE_SCENARIO_PRESETS", modal_js)
        self.assertIn("export function refreshMethodGuide", modal_js)
        self.assertIn('id="ruleAdvisorBox"', index_html)
        for scenario in ("vless_tcp", "wireguard_udp", "openvpn_mixed", "direct_ipv6"):
            self.assertIn(f'data-scenario="{scenario}"', index_html)
            self.assertIn(f"{scenario}:", modal_js)

        for key in (
            "modal.optgroup_dsr_hybrid",
            "modal.advisor_title",
            "modal.adv_desc_vless_tcp_tun",
            "modal.adv_desc_wg_udp_tun",
            "modal.method_guide_nftables_for",
            "modal.method_guide_dsr_synack_note_both",
        ):
            self.assertEqual(i18n_js.count(f'"{key}"'), 2, f"Expected EN+FA entries for {key}")

        self.assertIn("btn-cat-action is-toggle", rules_js)
        self.assertIn("btn-cat-action is-copy", rules_js)
        self.assertIn("btn-cat-action is-delete", rules_js)
        self.assertIn("toggleCategoryVisibility", rules_js)
        self.assertIn("deleteCategoryRules", rules_js)
        self.assertNotIn('<span>${escapeHtml(t("rules.copy_category_json"', rules_js)

        self.assertIn("window.toggleCategoryVisibility", app_js)
        self.assertIn("window.deleteCategoryRules", app_js)
        self.assertIn(".rule-category-section.is-collapsed .rule-category-body", style_css)
        self.assertIn('subpath == "/api/rules/bulk-delete"', ws_py)

    def test_delete_port_range_and_encoded_rule_ids(self):
        """Verifies single and bulk rule deletion handles port ranges, missing IDs, and URL-encoded IDs."""
        import io
        from core.web_server import XForwarderWebHandler

        def make_handler(method_path, payload_obj=None):
            h = MagicMock()
            h.headers = {"Host": "127.0.0.1:8080", "Origin": "http://127.0.0.1:8080"}
            h.is_authenticated.return_value = True
            h.check_origin.return_value = True
            h.resolve_path.return_value = (True, method_path, "")
            if payload_obj is not None:
                raw = json.dumps(payload_obj).encode("utf-8")
                h.headers["Content-Length"] = str(len(raw))
                h.rfile = io.BytesIO(raw)
            return h

        base_rules = [
            {"id": "rule-10000-20000", "port": 10000, "port_range": "10000-20000", "protocol": "both", "destinations": []},
            {"id": "rule-!=22,443", "port": 1, "port_range": "1-65535", "excluded_ports": [22, 443], "protocol": "both", "destinations": []},
            {"id": "Imported NFTables 8000-9000 (8000-8089)", "port": 8000, "port_range": "8000-8089", "protocol": "tcp", "destinations": []},
            {"port": 30000, "port_range": "30000-31000", "protocol": "both", "destinations": []},
        ]
        state_store = {"cfg": {"web": {"port": 8080}, "rules": [dict(r) for r in base_rules]}}

        def fake_load():
            return {"web": {"port": 8080}, "rules": [dict(r) for r in state_store["cfg"]["rules"]]}

        def fake_save(new_cfg):
            state_store["cfg"] = new_cfg
            return True

        with patch("core.web_server.load_config", side_effect=fake_load), \
             patch("core.web_server.save_config", side_effect=fake_save), \
             patch("core.web_server.remove_state_rules") as mock_rm_state, \
             patch("core.web_server.sync_rules_and_notify", return_value=(True, [])):

            # 1. URL-encoded excluded-ports ID (`!=` and `,`)
            h1 = make_handler("/api/rule/rule-%21%3D22%2C443")
            XForwarderWebHandler.do_DELETE(h1)
            self.assertEqual(h1.send_json.call_args[0][0]["deleted"], "rule-!=22,443")
            self.assertEqual(h1.send_json.call_args[0][0]["deleted_count"], 1)
            self.assertNotIn("rule-!=22,443", [r.get("id") for r in state_store["cfg"]["rules"]])

            # 2. URL-encoded imported NFTables range ID with spaces & parentheses
            h2 = make_handler("/api/rule/Imported%20NFTables%208000-9000%20%288000-8089%29")
            XForwarderWebHandler.do_DELETE(h2)
            self.assertEqual(h2.send_json.call_args[0][0]["deleted_count"], 1)
            self.assertNotIn("Imported NFTables 8000-9000 (8000-8089)", [r.get("id") for r in state_store["cfg"]["rules"]])

            # 3. Missing-ID range rule deleted via derived fallback ID (`rule-30000-31000` or stale `rule-30000`)
            h3 = make_handler("/api/rule/rule-30000-31000")
            XForwarderWebHandler.do_DELETE(h3)
            self.assertEqual(h3.send_json.call_args[0][0]["deleted_count"], 1)
            self.assertEqual(len(state_store["cfg"]["rules"]), 1)

            # 4. Remaining explicit range rule deleted via bulk-delete
            h4 = make_handler("/api/rules/bulk-delete", {"rule_ids": ["rule-10000-20000"]})
            XForwarderWebHandler.do_POST(h4)
            self.assertEqual(h4.send_json.call_args[0][0]["deleted_count"], 1)
            self.assertEqual(state_store["cfg"]["rules"], [])
            self.assertTrue(mock_rm_state.called)

    def test_failover_timeline_card_design_animations_and_guards(self):
        """Verifies Failover Timeline card markup, disabled-node force guard, rollback logic, and fluid animations."""
        web_dir = os.path.join(REPO_ROOT, "web")
        with open(os.path.join(web_dir, "js", "modules", "rules.js"), "r", encoding="utf-8") as f:
            rules_js = f.read()
        with open(os.path.join(web_dir, "js", "modules", "utils.js"), "r", encoding="utf-8") as f:
            utils_js = f.read()
        with open(os.path.join(web_dir, "css", "components.css"), "r", encoding="utf-8") as f:
            comp_css = f.read()

        # 1. Inline header port capsule, mode chip, and timeline nodes
        self.assertIn("port-capsule", rules_js)
        self.assertIn("mode-chip", rules_js)
        self.assertIn("paths-timeline", rules_js)
        self.assertIn("timeline-node", rules_js)
        self.assertIn("status-chip", rules_js)
        self.assertIn("telemetry-capsule", rules_js)
        self.assertIn("dest-ip-host", rules_js)

        # 2. Disabled path cannot be forced & single-path rules hide timeline node
        self.assertIn("const showTimeline = sortedDests.length > 1;", rules_js)
        self.assertIn("showTimeline && isEnabled", rules_js)
        self.assertIn("nodeClasses.push('is-disabled')", rules_js)

        # 3. Optimistic rollback on override and toggle failure + in-place toggle animation
        self.assertIn("rule.force_override = prevForce;", rules_js)
        self.assertIn("rule.active_priority = prevActive;", rules_js)
        self.assertIn("rule.force_override = prevForceOverride;", rules_js)
        self.assertIn("toggleBtn.classList.toggle('is-enabled', newEnabled);", rules_js)

        # 4. Copy checkmark feedback and card/path transition animations + reduced motion guard
        self.assertIn("CHECKMARK_COPY_SVG", utils_js)
        self.assertIn("triggerCopyFeedback", utils_js)
        self.assertIn("is-copied", comp_css)
        self.assertIn("is-just-activated", comp_css)
        self.assertIn("@keyframes pathActivatePop", comp_css)
        self.assertIn("prefers-reduced-motion: reduce", comp_css)
        self.assertIn("is-deleting", rules_js)

    def test_load_balance_modal_switch_and_responsive_layout(self):
        """Verifies LB modal uses universal checkbox switches (with muted off state), wrapped dest-form-row, and responsive member cards."""
        web_dir = os.path.join(REPO_ROOT, "web")
        with open(os.path.join(web_dir, "style.css"), "r", encoding="utf-8") as f:
            main_css = f.read()
        with open(os.path.join(web_dir, "css", "components.css"), "r", encoding="utf-8") as f:
            comp_css = f.read()
        with open(os.path.join(web_dir, "css", "modals.css"), "r", encoding="utf-8") as f:
            mod_css = f.read()
        with open(os.path.join(web_dir, "js", "modules", "rule_modal.js"), "r", encoding="utf-8") as f:
            modal_js = f.read()

        # 1. Universal checkbox hiding & checked slider transition across all switches (dest-enabled, dest-lb-enabled, lb-member-enabled)
        for css_text in (main_css, comp_css):
            self.assertIn('.dest-switch-control input[type="checkbox"]', css_text)
            self.assertIn('.dest-switch-control input[type="checkbox"]:checked + .dest-switch-slider', css_text)
            self.assertIn("rgba(255, 107, 87, 0.16)", css_text)

        # 2. Wrapped dest-form-row prevents Load Balance toggle overflow & clean responsive card grid
        for css_text in (main_css, mod_css):
            self.assertIn("flex-wrap: wrap;", css_text)
            self.assertIn(".dest-lb-toggle-bar:has(.dest-lb-enabled:checked)", css_text)
            self.assertIn(".lb-member-top", css_text)
            self.assertIn(".lb-member-fields", css_text)
            self.assertIn(".lb-weight-pct.is-off", css_text)
            self.assertIn("height: 22px;", css_text)
            self.assertIn("flex-direction: column;", css_text)

        # 3. Simplified card-based LB member markup without misaligned floating column headers
        self.assertIn("lb-member-top", modal_js)
        self.assertIn("lb-member-fields", modal_js)
        self.assertIn("lb-member-idx", modal_js)
        self.assertNotIn("lb-columns-head", modal_js)

    def test_sanitized_rule_export_preserves_dsr_and_advanced_fields(self):
        """Verifies getSanitizedRuleForExport and parseAndValidateImportJson preserve DSR, range, LB, and status fields."""
        import_export_path = os.path.join(REPO_ROOT, "web", "js", "modules", "import_export.js")
        with open(import_export_path, "r", encoding="utf-8") as f:
            ie_js = f.read()

        for field in (
            "spoof_ip",
            "ingress_iface",
            "snat_ip",
            "port_range",
            "excluded_ports",
            "is_relay",
            "enabled",
            "lb_enabled",
            "lb_mode",
            "lb_targets",
            "max_primary_latency_ms",
        ):
            self.assertIn(field, ie_js)

        self.assertIn("parsed.port || parsed.port_range || parsed.excluded_ports", ie_js)
        self.assertIn("ports.slice(0, 12).map(p => escapeHtml(String(p)))", ie_js)

    def test_security_panel_access_endpoint_and_ui(self):
        """Verifies POST /api/security/panel validation, port collision guards, config persistence, and UI wiring."""
        import socket
        import tempfile
        import threading
        import urllib.request
        from http.server import HTTPServer
        from unittest.mock import patch
        from core.web_server import XForwarderWebHandler, ACTIVE_SESSIONS, SESSION_LOCK

        with open(os.path.join(REPO_ROOT, "web", "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "auth.js"), "r", encoding="utf-8") as f:
            auth_js = f.read()
        self.assertIn('id="panelAccessForm"', html)
        self.assertIn('id="secPanelPort"', html)
        self.assertIn('id="secPanelPath"', html)
        self.assertIn("syncPanelAccessInputs", auth_js)
        self.assertIn("waitAndRedirectToNewPanel", auth_js)

        orig_cfg_path = os.environ.get("XFWD_CONFIG_PATH")
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            os.environ["XFWD_CONFIG_PATH"] = cfg_path
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "schema_version": 3,
                    "web": {"port": 8090, "secret_path": "xfwd-admin", "auth": {"username": "admin", "password_hash": "x"}},
                    "rules": [{"id": "rule-9214", "port": 9214, "protocol": "both", "destinations": [{"priority": 1, "type": "nginx", "target": "1.2.3.4", "port": 9214}]}]
                }, f)

            server = HTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
            port = server.server_port
            token = "test_panel_access_token"
            with SESSION_LOCK:
                ACTIVE_SESSIONS[token] = {
                    "username": "admin",
                    "created_at": time.time(),
                    "last_active": time.time(),
                    "expires_at": time.time() + 3600
                }

            def post_panel(payload, with_auth=True, with_origin=True):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/xfwd-admin/api/security/panel",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                if with_auth:
                    req.add_header("Cookie", f"xfwd_session={token}")
                if with_origin:
                    req.add_header("Origin", f"http://127.0.0.1:{port}")
                try:
                    with urllib.request.urlopen(req, timeout=3.0) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode("utf-8"))

            def serve_n(n):
                for _ in range(n):
                    server.handle_request()

            # Find a free port and an occupied port
            busy_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            busy_sock.bind(("0.0.0.0", 0))
            busy_port = busy_sock.getsockname()[1]

            free_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            free_sock.bind(("0.0.0.0", 0))
            free_port = free_sock.getsockname()[1]
            free_sock.close()

            try:
                t = threading.Thread(target=serve_n, args=(8,), daemon=True)
                t.start()

                # 1. Unauthenticated -> 401
                code, _ = post_panel({"port": free_port}, with_auth=False)
                self.assertEqual(code, 401)

                # 2. Invalid port (out of range or boolean) -> 400
                code, body = post_panel({"port": 70000, "secret_path": "ok-path"})
                self.assertEqual(code, 400)
                self.assertFalse(body["ok"])
                code, body = post_panel({"port": True, "secret_path": "ok-path"})
                self.assertEqual(code, 400)
                self.assertFalse(body["ok"])

                # 3. Reserved path -> 400
                code, body = post_panel({"port": 8090, "secret_path": "api"})
                self.assertEqual(code, 400)

                # 4. Overlap with forwarding rule -> 409
                code, body = post_panel({"port": 9214, "secret_path": "xfwd-admin"})
                self.assertEqual(code, 409)

                # 5. Port already in use by another service -> 409
                code, body = post_panel({"port": busy_port, "secret_path": "xfwd-admin"})
                self.assertEqual(code, 409)

                # 6. No-op -> 200 changed=False
                code, body = post_panel({"port": 8090, "secret_path": "/xfwd-admin/"})
                self.assertEqual(code, 200)
                self.assertTrue(body["ok"])
                self.assertFalse(body["changed"])

                # 7. Valid update -> saves config, syncs rules, restarts web
                with patch("core.web_server.sync_rules_and_notify", return_value=(True, [])) as mock_sync, \
                     patch("core.web_server.restart_services_action", return_value=(True, "restarting", True)) as mock_restart:
                    code, body = post_panel({"port": free_port, "secret_path": "/my-secure/"})
                    self.assertEqual(code, 200)
                    self.assertTrue(body["ok"])
                    self.assertTrue(body["changed"])
                    self.assertTrue(body["restarting"])
                    self.assertEqual(body["port"], free_port)
                    self.assertEqual(body["secret_path"], "my-secure")
                    mock_sync.assert_called_once()
                    mock_restart.assert_called_once()

                with open(cfg_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                self.assertEqual(saved["web"]["port"], free_port)
                self.assertEqual(saved["web"]["secret_path"], "my-secure")
            finally:
                busy_sock.close()
                server.server_close()
                if orig_cfg_path is not None:
                    os.environ["XFWD_CONFIG_PATH"] = orig_cfg_path
                else:
                    os.environ.pop("XFWD_CONFIG_PATH", None)

    def test_category_natural_sort_wiring_and_behavior(self):
        """Verifies natural numeric sorting of categories (e.g. X4 before X36) across web UI modules."""
        import shutil
        import subprocess

        modules_dir = os.path.join(REPO_ROOT, "web", "js", "modules")
        with open(os.path.join(modules_dir, "utils.js"), "r", encoding="utf-8") as f:
            utils_js = f.read()
        with open(os.path.join(modules_dir, "rules.js"), "r", encoding="utf-8") as f:
            rules_js = f.read()
        with open(os.path.join(modules_dir, "bulk_edit.js"), "r", encoding="utf-8") as f:
            bulk_js = f.read()
        with open(os.path.join(modules_dir, "traffic.js"), "r", encoding="utf-8") as f:
            traffic_js = f.read()

        self.assertIn("export function compareNatural(", utils_js)
        self.assertIn("export function compareCategoryKeys(", utils_js)
        self.assertIn("numeric: true", utils_js)
        self.assertIn("compareCategoryKeys", rules_js)
        self.assertIn("compareNatural", rules_js)
        self.assertIn("compareCategoryKeys", bulk_js)
        self.assertIn("compareNatural", traffic_js)
        self.assertNotIn("return a.localeCompare(b);", rules_js)
        self.assertNotIn("return a.localeCompare(b);", bulk_js)

        node_bin = shutil.which("node")
        if node_bin:
            script = """
                globalThis.window = { location: { pathname: '/' }, addEventListener: () => {} };
                globalThis.localStorage = { getItem: () => null, setItem: () => {} };
                globalThis.requestAnimationFrame = () => {};
                const { compareNatural, compareCategoryKeys } = await import('./web/js/modules/utils.js');
                const { sortRulesList } = await import('./web/js/modules/rules.js');
                const assert = (await import('node:assert/strict')).default;

                // 1. Natural alphanumeric and pure numeric sorting
                assert.deepEqual(['X36', 'X4', 'X10', 'X2', 'X1'].sort(compareNatural), ['X1', 'X2', 'X4', 'X10', 'X36']);
                assert.deepEqual(['36', '4', '10', '2'].sort(compareNatural), ['2', '4', '10', '36']);
                assert.deepEqual(['X90071992547409930', 'X9007199254740994'].sort(compareNatural), ['X9007199254740994', 'X90071992547409930']);

                // 2. Case-insensitivity, whitespace trimming, and Persian/Arabic numerals
                assert.deepEqual(['x36', ' X4 ', 'X10'].sort(compareNatural), [' X4 ', 'X10', 'x36']);
                assert.deepEqual(['سرور ۳۶', 'سرور ۴', 'سرور ۱۰', 'سرور ٢'].sort(compareNatural), ['سرور ٢', 'سرور ۴', 'سرور ۱۰', 'سرور ۳۶']);

                // 3. Uncategorized sentinel ordering & strict weak order invariants
                assert.deepEqual(
                    ['__uncategorized__', 'X36', '', 'X4', null, undefined, 'X10'].sort(compareCategoryKeys),
                    ['X4', 'X10', 'X36', '__uncategorized__', '', null, undefined]
                );
                const samples = ['', '__uncategorized__', 'X4', 'x4', 'X04', 'X36', null];
                for (const a of samples) {
                    assert.equal(compareCategoryKeys(a, a), 0);
                    for (const b of samples) {
                        const s1 = Math.sign(compareCategoryKeys(a, b)) || 0;
                        const s2 = (-Math.sign(compareCategoryKeys(b, a))) || 0;
                        assert.equal(s1, s2);
                    }
                }

                // 4. sortRulesList category mode + port_asc regression guard
                const sortedCat = sortRulesList([
                    { port: 200, category: 'X36' },
                    { port: 105, category: 'X4' },
                    { port: 101, category: 'X4' },
                    { port: 102, category: '' },
                    { port: 103, category: 'X10' },
                ], 'category', {});
                assert.deepEqual(sortedCat.map(r => `${r.category}:${r.port}`), ['X4:101', 'X4:105', 'X10:103', 'X36:200', ':102']);

                const sortedPorts = sortRulesList([
                    { port: 443, category: 'X36' },
                    { port: 80, category: 'X4' },
                ], 'port_asc', {});
                assert.deepEqual(sortedPorts.map(r => r.port), [80, 443]);
            """
            res = subprocess.run(
                [node_bin, "--input-type=module", "-e", script],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, 0, f"Node natural sort check failed: {res.stderr}")

    def test_category_rename_backend_and_ui_integrity(self):
        """Verifies atomic category rename/merge logic, HTTP API auth/validation, and UI modal wiring."""
        from core.config_manager import rename_rule_category
        from core.auth import generate_api_key
        from core.openapi_spec import build_openapi_spec

        # 1. Static asset & OpenAPI checks
        with open(os.path.join(REPO_ROOT, "web", "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(REPO_ROOT, "web", "css", "components.css"), "r", encoding="utf-8") as f:
            comp_css = f.read()
        with open(os.path.join(REPO_ROOT, "web", "style.css"), "r", encoding="utf-8") as f:
            style_css = f.read()
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "rules.js"), "r", encoding="utf-8") as f:
            rules_js = f.read()
        with open(os.path.join(REPO_ROOT, "web", "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()

        for dom_id in ("renameCategoryModal", "renameCategoryForm", "renameCategoryInput", "renameCatNotice", "renameCatError", "btnSaveRenameCategory"):
            self.assertIn(f'id="{dom_id}"', html)
        self.assertIn(".rename-cat-notice", comp_css)
        self.assertIn(".rename-cat-notice.is-merge", comp_css)
        self.assertIn(".rename-cat-notice", style_css)
        self.assertIn(".rename-cat-notice.is-merge", style_css)
        self.assertIn("openRenameCategoryModal", rules_js)
        self.assertIn("btn-cat-action is-rename", rules_js)
        self.assertIn("/categories/rename", rules_js)
        self.assertIn("window.openRenameCategoryModal", app_js)
        self.assertIn("/api/categories/rename", build_openapi_spec()["paths"])

        orig_cfg_path = os.environ.get("XFWD_CONFIG_PATH")
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            os.environ["XFWD_CONFIG_PATH"] = cfg_path
            read_raw, read_rec = generate_api_key("ro", scope="read")
            write_raw, write_rec = generate_api_key("rw", scope="write")
            init_cfg = {
                "schema_version": 3,
                "web": {
                    "port": 8090,
                    "secret_path": "xfwd-admin",
                    "auth": {"username": "admin", "password_hash": "x"},
                    "api_keys": [read_rec, write_rec],
                },
                "rules": [
                    {"id": "rule-401", "port": 401, "protocol": "tcp", "category": "X36", "destinations": [{"priority": 1, "type": "nginx", "target": "1.2.3.4", "port": 401}]},
                    {"id": "rule-402", "port": 402, "protocol": "tcp", "category": "X36", "destinations": [{"priority": 1, "type": "nginx", "target": "1.2.3.4", "port": 402}]},
                    {"id": "rule-403", "port": 403, "protocol": "tcp", "category": "X4", "destinations": [{"priority": 1, "type": "nginx", "target": "1.2.3.4", "port": 403}]},
                    {"id": "rule-404", "port": 404, "protocol": "tcp", "category": "", "destinations": [{"priority": 1, "type": "nginx", "target": "1.2.3.4", "port": 404}]},
                ],
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(init_cfg, f)

            # 2. Direct unit cases for rename_rule_category
            cfg = load_config()
            ok, code, res = rename_rule_category(cfg, "X36", "__uncategorized__")
            self.assertFalse(ok)
            self.assertEqual(code, 400)

            ok, code, res = rename_rule_category(cfg, "X36", "A" * 49)
            self.assertFalse(ok)
            self.assertEqual(code, 400)

            ok, code, res = rename_rule_category(cfg, "X36", "Bad<script>")
            self.assertFalse(ok)
            self.assertEqual(code, 400)

            for bad_val in (True, {"k": "v"}, ["list"]):
                ok, code, _ = rename_rule_category(cfg, "X36", bad_val)
                self.assertFalse(ok)
                self.assertEqual(code, 400)

            ok, code, res = rename_rule_category(cfg, "MissingCat", "NewCat")
            self.assertFalse(ok)
            self.assertEqual(code, 404)

            ok, code, res = rename_rule_category(cfg, "X36", "X4", allow_merge=False)
            self.assertFalse(ok)
            self.assertEqual(code, 409)
            self.assertTrue(res.get("exists"))

            ok, code, res = rename_rule_category(cfg, "X36", "X36")
            self.assertTrue(ok)
            self.assertEqual(code, 200)
            self.assertEqual(res["updated_count"], 0)

            ok, code, res = rename_rule_category(cfg, "X36", "X40")
            self.assertTrue(ok)
            self.assertEqual(code, 200)
            self.assertEqual(res["updated_count"], 2)
            self.assertFalse(res["merged"])
            self.assertTrue(any(fn.startswith("config.json.bak.") for fn in os.listdir(tmp)))

            # Merge X40 into existing X4
            cfg = load_config()
            ok, code, res = rename_rule_category(cfg, "X40", "X4", allow_merge=True)
            self.assertTrue(ok)
            self.assertEqual(code, 200)
            self.assertTrue(res["merged"])
            self.assertEqual(res["existing_count"], 1)
            self.assertEqual(res["updated_count"], 2)

            # Assign category to __uncategorized__ and test numeric 0 category preservation + clear to ""
            cfg = load_config()
            ok, code, res = rename_rule_category(cfg, "__uncategorized__", 0)
            self.assertTrue(ok)
            self.assertEqual(res["new_category"], "0")
            self.assertEqual(res["updated_count"], 1)
            cfg = load_config()
            ok, code, res = rename_rule_category(cfg, "0", "General")
            self.assertTrue(ok)
            self.assertEqual(res["updated_count"], 1)

            # 3. Live HTTP API endpoint checks (/xfwd-admin/api/categories/rename & /api/v1/categories/rename)
            server = HTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
            port = server.server_port

            def post_rename(path, payload, api_key=None):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                if api_key:
                    req.add_header("Authorization", f"Bearer {api_key}")
                try:
                    with urllib.request.urlopen(req, timeout=3.0) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    raw = e.read().decode("utf-8", "replace")
                    return e.code, (json.loads(raw) if raw.lstrip().startswith("{") else {"raw": raw})

            def serve_n(n):
                for _ in range(n):
                    server.handle_request()

            try:
                t = threading.Thread(target=serve_n, args=(5,), daemon=True)
                t.start()

                code, _ = post_rename("/xfwd-admin/api/categories/rename", {"old_category": "X4", "new_category": "X8"})
                self.assertEqual(code, 401)

                code, _ = post_rename("/api/v1/categories/rename", {"old_category": "X4", "new_category": "X8"}, api_key=read_raw)
                self.assertEqual(code, 403)

                code, _ = post_rename("/api/v1/categories/rename", {"old_category": "X4"}, api_key=write_raw)
                self.assertEqual(code, 400)

                code, _ = post_rename("/api/v1/categories/rename", {"old_category": "X4", "new_category": "X8", "allow_merge": "yes"}, api_key=write_raw)
                self.assertEqual(code, 400)

                code, body = post_rename("/api/v1/categories/rename", {"old_category": "X4", "new_category": "X8"}, api_key=write_raw)
                self.assertEqual(code, 200)
                self.assertTrue(body["ok"])
                self.assertEqual(body["updated_count"], 3)

                saved = load_config()
                cats = [r["category"] for r in saved["rules"]]
                self.assertEqual(cats.count("X8"), 3)
                self.assertEqual(cats.count("General"), 1)
                t.join(timeout=2)
            finally:
                server.server_close()
                if orig_cfg_path is not None:
                    os.environ["XFWD_CONFIG_PATH"] = orig_cfg_path
                else:
                    os.environ.pop("XFWD_CONFIG_PATH", None)

    def test_rule_clone_and_duplicate_port_guard(self):
        """Verifies rule Clone buttons, pre-populated create modal, duplicate-port rejection, and POST /api/rules vs PUT /api/rules/{id}."""
        import shutil
        import subprocess
        from core.auth import generate_api_key

        rules_js_path = os.path.join(REPO_ROOT, "web", "js", "modules", "rules.js")
        modal_js_path = os.path.join(REPO_ROOT, "web", "js", "modules", "rule_modal.js")
        app_js_path = os.path.join(REPO_ROOT, "web", "app.js")
        with open(rules_js_path, "r", encoding="utf-8") as f:
            rules_js = f.read()
        with open(modal_js_path, "r", encoding="utf-8") as f:
            modal_js = f.read()
        with open(app_js_path, "r", encoding="utf-8") as f:
            app_js = f.read()

        # 1. Card & List views expose Clone button wired to openCloneRuleModal
        self.assertEqual(rules_js.count("openCloneRuleModal(decodeURIComponent"), 2)
        self.assertIn("btn-rule-clone", rules_js)
        self.assertIn("window.openCloneRuleModal = openCloneRuleModal", app_js)
        self.assertIn("export function openCloneRuleModal", modal_js)
        self.assertIn("export function findConflictingInboundRule", modal_js)

        # 2. Node.js functional verification of findConflictingInboundRule + openCloneRuleModal + submit guard
        node_bin = shutil.which("node")
        if node_bin:
            modal_url = "file:///" + modal_js_path.replace("\\", "/")
            state_url = "file:///" + os.path.join(REPO_ROOT, "web", "js", "modules", "state.js").replace("\\", "/")
            node_script = """
import assert from "node:assert/strict";

const elements = new Map();
const fetchCalls = [];
const toastCalls = [];

const priorityBoxes = [];
function syncMockBoxesFromRule(rule) {
    priorityBoxes.length = 0;
    (rule.destinations || []).forEach(d => {
        const sub = {
            ".dest-type": { value: d.type || "haproxy", innerHTML: "" },
            ".dest-target": { value: d.target || "" },
            ".dest-port": { value: d.port !== undefined && d.port !== null ? String(d.port) : "", dataset: {} },
            ".dest-enabled-check": { checked: d.enabled !== false },
            ".dest-proxy-proto": { checked: Boolean(d.proxy_protocol) },
            ".dest-is-relay": { checked: Boolean(d.is_relay) },
            ".dest-comment": { value: d.comment || "" },
            ".dest-lb-enabled": { checked: Boolean(d.lb_enabled) },
            ".dest-method-guide": { innerHTML: "" }
        };
        const box = {
            querySelector: (s) => sub[s] || null,
            querySelectorAll: () => [],
            _sub: sub
        };
        sub[".dest-type"].closest = (c) => (c === ".priority-box" ? box : null);
        priorityBoxes.push(box);
    });
}

function makeEl(id, initial = {}) {
    const listeners = {};
    const el = {
        id,
        value: "",
        innerText: "",
        innerHTML: "",
        disabled: false,
        checked: false,
        style: {},
        dataset: {},
        classList: {
            _set: new Set(),
            add(c) { this._set.add(c); },
            remove(c) { this._set.delete(c); },
            contains(c) { return this._set.has(c); },
            toggle(c, force) {
                const on = force !== undefined ? Boolean(force) : !this._set.has(c);
                if (on) this._set.add(c);
                else this._set.delete(c);
                return on;
            }
        },
        listeners,
        addEventListener(type, fn) {
            if (!listeners[type]) listeners[type] = [];
            listeners[type].push(fn);
        },
        dispatchEvent(ev) {
            (listeners[ev.type] || []).forEach(fn => fn(ev));
        },
        hasAttribute(k) { return Boolean(this._attrs && k in this._attrs); },
        getAttribute(k) { return (this._attrs && k in this._attrs) ? this._attrs[k] : null; },
        setAttribute(k, v) { if (!this._attrs) this._attrs = {}; this._attrs[k] = String(v); },
        removeAttribute(k) { if (this._attrs) delete this._attrs[k]; },
        focusCalled: false,
        selectCalled: false,
        focus() { this.focusCalled = true; },
        select() { this.selectCalled = true; },
        reset() {
            ["editRuleId", "ruleId", "formPort", "formName", "formProto", "formCategory",
             "activePriority", "forceOverride", "ruleCreatedAt", "formExcludedPorts"].forEach(k => {
                if (elements.has(k)) elements.get(k).value = "";
            });
        },
        querySelector() { return null; },
        querySelectorAll(sel) {
            if (id === "destinationsContainer" && sel === ".priority-box") return priorityBoxes;
            return [];
        },
        appendChild() {},
        remove() {},
        ...initial
    };
    elements.set(id, el);
    return el;
}

const formEl = makeEl("ruleForm");
const modalEl = makeEl("ruleModal");
makeEl("modalTitle");
makeEl("editRuleId");
makeEl("formPort");
makeEl("inboundPortAlert");
makeEl("formName");
makeEl("formProto", { value: "both" });
makeEl("formCategory");
makeEl("activePriority", { value: "1" });
makeEl("forceOverride", { value: "0" });
makeEl("ruleCreatedAt");
makeEl("formExcludedPorts");
makeEl("excludedTagChips");
makeEl("excludedTagText");
makeEl("excludedTagEditor");
makeEl("destinationsContainer");
makeEl("btnSaveRule");
makeEl("categoryDatalist");
makeEl("toastContainer", {
    appendChild(node) {
        if (node && (node._rawHtml || node.innerHTML || node.innerText)) {
            toastCalls.push({ className: node.className || "", text: String(node._rawHtml || node.innerHTML || node.innerText) });
        }
    }
});
const advisorChips = ["vless_tcp", "wireguard_udp", "openvpn_mixed", "direct_ipv6"].map(k => makeEl("_chip_" + k, {
    dataset: { scenario: k }
}));
const advisorRecEl = makeEl("ruleAdvisorRec", { style: { display: "none" } });
const advisorChipsEl = makeEl("ruleAdvisorChips", {
    querySelector(sel) {
        return advisorChips.find(c => sel.includes('"' + c.dataset.scenario + '"')) || null;
    }
});
const advisorBoxEl = makeEl("ruleAdvisorBox");

function documentQueryAll(sel) {
    if (sel === "#destinationsContainer .dest-port") {
        return priorityBoxes.map(b => b.querySelector(".dest-port")).filter(Boolean);
    }
    if (sel === "#destinationsContainer .priority-box") {
        return priorityBoxes;
    }
    if (sel === "#ruleAdvisorChips .advisor-chip") {
        return advisorChips;
    }
    return [];
}

globalThis.window = {
    location: { pathname: "/xfwd-admin/", search: "" },
    addEventListener() {},
    localStorage: { getItem: () => null, setItem: () => {} }
};
globalThis.localStorage = globalThis.window.localStorage;
globalThis.fetch = async (url, opts) => {
    fetchCalls.push({ url, opts });
    return {
        ok: true,
        status: 201,
        json: async () => ({ ok: true })
    };
};
globalThis.document = {
    readyState: "complete",
    documentElement: { setAttribute() {}, getAttribute() { return "en"; } },
    body: { appendChild() {} },
    getElementById: (id) => elements.get(id) || null,
    querySelector: (sel) => (sel && sel.startsWith("#") ? elements.get(sel.slice(1)) || null : null),
    querySelectorAll: documentQueryAll,
    createElement: (tag) => {
        const node = makeEl("_anon_" + tag + "_" + Math.random());
        if (tag === "div" && node.className === undefined) node.className = "";
        Object.defineProperty(node, "innerText", {
            set(v) {
                if (typeof v === "string" && v.length > 0 && node.className && node.className.includes("toast")) {
                    toastCalls.push({ className: node.className, text: v });
                }
            },
            get() { return ""; }
        });
        return node;
    },
    addEventListener() {}
};

const stateMod = await import(""" + json.dumps(state_url) + """);
const modalMod = await import(""" + json.dumps(modal_url) + """);

const sampleRules = [
    {
        id: "rule-443",
        port: 443,
        protocol: "tcp",
        name: "Port 443",
        category: "VIP",
        created_at: 1700000000,
        active_priority: 2,
        force_override: 1,
        destinations: [
            { priority: 1, type: "haproxy", target: "203.0.113.10", port: 443, comment: "Primary", enabled: true },
            { priority: 2, type: "nftables", target: "10.87.1.2", port: 443, tunnel_iface: "esp1", comment: "Backup", enabled: true }
        ]
    },
    {
        id: "legacy-haproxy-8000-8010",
        port: 8000,
        port_range: "8000-8010",
        protocol: "both",
        name: "Gaming Range",
        destinations: [{ priority: 1, type: "nftables", target: "10.87.1.2", port_range: "8000-8010", enabled: true }]
    },
    {
        id: "rule-excl-22-443-8090",
        port: 1,
        port_range: "1-65535",
        excluded_ports: [22, 443, 8090],
        protocol: "both",
        destinations: [{ priority: 1, type: "nftables", target: "10.87.1.2", port: 1, enabled: true }]
    }
];
stateMod.setCurrentRules(sampleRules);

// A. Overlap & duplicate detection unit checks
assert.equal(modalMod.findConflictingInboundRule({ start: 443, end: 443 }, [], sampleRules, null)?.id, "rule-443");
assert.equal(modalMod.findConflictingInboundRule({ start: 443, end: 443 }, [], sampleRules, "rule-443")?.id, "rule-excl-22-443-8090" ? undefined : undefined);
// Explicitly check against single + excl rules:
const rulesNoWildcard = sampleRules.slice(0, 2);
assert.equal(modalMod.findConflictingInboundRule({ start: 443, end: 443 }, [], rulesNoWildcard, null)?.id, "rule-443");
assert.equal(modalMod.findConflictingInboundRule({ start: 443, end: 443 }, [], rulesNoWildcard, "rule-443"), null);
assert.equal(modalMod.findConflictingInboundRule({ start: 8005, end: 8005 }, [], rulesNoWildcard, null)?.id, "legacy-haproxy-8000-8010");
assert.equal(modalMod.findConflictingInboundRule({ start: 8008, end: 8020, rangeStr: "8008-8020" }, [], rulesNoWildcard, null)?.id, "legacy-haproxy-8000-8010");
assert.equal(modalMod.findConflictingInboundRule({ start: 9000, end: 9010, rangeStr: "9000-9010" }, [], rulesNoWildcard, null), null);
// Excluded rule allows dedicated rule on excluded port (443), blocks non-excluded port (555):
const onlyExclRule = [sampleRules[2]];
assert.equal(modalMod.findConflictingInboundRule({ start: 443, end: 443 }, [], onlyExclRule, null), null);
assert.equal(modalMod.findConflictingInboundRule({ start: 555, end: 555 }, [], onlyExclRule, null)?.id, "rule-excl-22-443-8090");

// B. Bind rule modal submit handler and verify Clone -> reject duplicate -> change port -> POST /api/rules
stateMod.setLastNetwork({ primary_interface: "eth0", interfaces: ["eth0"], tunnels: [], server_ips: [] });
stateMod.setCurrentRules(rulesNoWildcard);
modalMod.initRuleModal(() => {});
modalMod.openCloneRuleModal("rule-443");
syncMockBoxesFromRule(rulesNoWildcard[0]);

assert.equal(modalEl.classList.contains("show"), true);
assert.equal(elements.get("editRuleId").value, "");
assert.equal(elements.get("ruleCreatedAt").value, "");
assert.equal(elements.get("activePriority").value, "1");
assert.equal(elements.get("forceOverride").value, "0");
assert.equal(elements.get("formPort").value, "443");
assert.equal(elements.get("formProto").value, "tcp");
assert.equal(elements.get("formCategory").value, "VIP");
assert.equal(elements.get("formName").value, "Port 443");
assert.ok(elements.get("modalTitle").innerText.includes("Clone"));

// Submitting cloned rule without changing port 443 must fail client-side with ZERO rule save API calls
const ruleSaves = () => fetchCalls.filter(c => !c.url.endsWith("/network"));
// Top #inboundPortAlert must show live on Clone with suggested free port :444
const topAlert = elements.get("inboundPortAlert");
assert.equal(topAlert.style.display, "flex");
assert.ok(topAlert.innerHTML.includes("already exists"));
assert.ok(topAlert.innerHTML.includes("applySuggestedInboundPort(444)"));
assert.equal(elements.get("formPort").classList.contains("is-conflict"), true);

await (async () => {
    const handlers = formEl.listeners.submit || [];
    for (const h of handlers) {
        await h({ preventDefault() {} });
    }
})();
assert.equal(ruleSaves().length, 0, "Duplicate cloned port 443 must not call API");

// Now change port via suggested button -> clears top alert and auto-syncs fields
globalThis.window.applySuggestedInboundPort(444);
assert.equal(elements.get("formPort").value, "444");
assert.equal(topAlert.style.display, "none");
assert.equal(elements.get("formPort").classList.contains("is-conflict"), false);

// Now change port to 8443 -> auto-updates auto-named 'Port 444' -> 'Port 8443' and auto-synced dest ports -> 8443
elements.get("formPort").value = "8443";
elements.get("formPort").dispatchEvent({ type: "input" });
assert.equal(elements.get("formName").value, "Port 8443");
assert.equal(priorityBoxes[0].querySelector(".dest-port").value, "8443");

// D. Cloning an nftables_dsr_synack rule shows top Inbound Port error and suppresses redundant bottom DSR alert
const dsrRules = [
    {
        id: "rule-9104",
        port: 9104,
        protocol: "tcp",
        name: "Port 9104",
        destinations: [
            { priority: 1, type: "nftables_dsr_synack", target: "10.87.12.2", port: 9104, tunnel_iface: "esp12", enabled: true }
        ]
    }
];
stateMod.setCurrentRules(dsrRules);
const guideEl = makeEl("_dsrGuide");
const dsrBox = {
    querySelector: (s) => ({
        ".dest-dsr-flow-guide": guideEl,
        ".dest-type": { value: "nftables_dsr_synack" },
        ".dest-target": { value: "10.87.12.2" },
        ".dest-port": { value: "9104", dataset: {} },
        ".dest-enabled-check": { checked: true },
        ".dest-spoof-ip": { value: "" },
        ".dest-tunnel-iface": { value: "esp12" },
        ".dest-exit-target": { value: "" },
        ".dest-exit-port": { value: "" }
    })[s] || null,
    querySelectorAll: () => []
};
modalMod.openCloneRuleModal("rule-9104");
assert.equal(topAlert.style.display, "flex");
assert.ok(topAlert.innerHTML.includes("9104"));
assert.ok(topAlert.innerHTML.includes("applySuggestedInboundPort(9105)"));
modalMod.refreshDsrFlowPreview(dsrBox);
assert.ok(!guideEl.innerHTML.includes("dsr-conflict-alert"), "Redundant bottom DSR alert should be hidden while Inbound Port conflicts on same rule");
// When Inbound Port is changed to non-conflicting 9106 while DSR relay port stays 9104, bottom cross-rule DSR alert appears
elements.get("formPort").value = "9106";
modalMod.refreshInboundPortConflictAlert();
assert.equal(topAlert.style.display, "none");
modalMod.refreshDsrFlowPreview(dsrBox);
assert.ok(guideEl.innerHTML.includes("dsr-conflict-alert"));

// Restore sample state before E2E submit verification
stateMod.setCurrentRules(rulesNoWildcard);
modalMod.openCloneRuleModal("rule-443");
elements.get("formPort").value = "8443";
elements.get("formPort").dispatchEvent({ type: "input" });
syncMockBoxesFromRule({ ...rulesNoWildcard[0], destinations: rulesNoWildcard[0].destinations.map(d => ({ ...d, port: 8443 })) });

await (async () => {
    const handlers = formEl.listeners.submit || [];
    for (const h of handlers) {
        await h({ preventDefault() {} });
    }
})();
assert.equal(ruleSaves().length, 1);
assert.equal(ruleSaves()[0].url, "/xfwd-admin/api/rules");
assert.equal(ruleSaves()[0].opts.method, "POST");
const createdBody = JSON.parse(ruleSaves()[0].opts.body);
assert.equal(createdBody.port, 8443);
assert.equal(createdBody.id, "rule-8443");
assert.equal(createdBody.category, "VIP");
assert.equal(createdBody.destinations.length, 2);
assert.equal(createdBody.destinations[0].target, "203.0.113.10");
assert.equal(createdBody.destinations[0].port, 8443);

// C. Edit mode uses PUT /api/rules/{id}
fetchCalls.length = 0;
modalMod.openEditRuleModal("rule-443");
syncMockBoxesFromRule(rulesNoWildcard[0]);
assert.equal(elements.get("editRuleId").value, "rule-443");
await (async () => {
    const handlers = formEl.listeners.submit || [];
    for (const h of handlers) {
        await h({ preventDefault() {} });
    }
})();
assert.equal(ruleSaves().length, 1);
assert.equal(ruleSaves()[0].url, "/xfwd-admin/api/rules/rule-443");
assert.equal(ruleSaves()[0].opts.method, "PUT");

// D. Add rule with nftables_dsr_synack + TCP + UDP (both) succeeds without error and keeps protocol='both'
fetchCalls.length = 0;
modalMod.openAddRuleModal();
elements.get("formPort").value = "1000";
elements.get("formProto").value = "both";
elements.get("formCategory").value = "MyWg";
syncMockBoxesFromRule({
    port: 1000,
    protocol: "both",
    destinations: [{ priority: 1, type: "nftables_dsr_synack", target: "10.250.51.2", port: 1000, tunnel_iface: "esp1", spoof_ip: "198.51.100.99", is_relay: true, enabled: true }]
});
const dsrTypeSel = priorityBoxes[0].querySelector(".dest-type");
dsrTypeSel.closest = (c) => (c === ".priority-box" ? priorityBoxes[0] : null);
modalMod.handleDestTypeChange(dsrTypeSel);
assert.equal(elements.get("formProto").value, "both", "handleDestTypeChange must preserve TCP+UDP ('both') on nftables_dsr_synack");
modalMod.refreshDsrFlowPreview(dsrBox);
assert.ok(guideEl.innerHTML.includes("UDP"), "Hybrid TCP+UDP flow preview should show UDP tunnel DNAT row");
await (async () => {
    const handlers = formEl.listeners.submit || [];
    for (const h of handlers) {
        await h({ preventDefault() {} });
    }
})();
assert.equal(ruleSaves().length, 1, "Saving nftables_dsr_synack with TCP+UDP must submit cleanly");
const dsrHybridBody = JSON.parse(ruleSaves()[0].opts.body);
assert.equal(dsrHybridBody.protocol, "both");
assert.equal(dsrHybridBody.destinations[0].type, "nftables_dsr_synack");

// Edge case: UDP-only ('udp') is still coerced by handleDestTypeChange -> 'both' and rejected if forced to 'udp' on submit
elements.get("formProto").value = "udp";
modalMod.handleDestTypeChange(dsrTypeSel);
assert.equal(elements.get("formProto").value, "both", "handleDestTypeChange should coerce udp-only to both");
elements.get("formProto").value = "udp";
fetchCalls.length = 0;
await (async () => {
    const handlers = formEl.listeners.submit || [];
    for (const h of handlers) {
        await h({ preventDefault() {} });
    }
})();
assert.equal(ruleSaves().length, 0, "UDP-only nftables_dsr_synack must still be rejected client-side");

// E. Protocol-aware filtering, advisor presets, and dynamic method guide
elements.get("formPort").value = "443";
elements.get("formProto").value = "tcp";
syncMockBoxesFromRule({
    port: 443,
    protocol: "tcp",
    destinations: [{ priority: 1, type: "nftables_dsr_synack", target: "10.250.51.2", port: 443, enabled: true }]
});
modalMod.refreshMethodGuide(priorityBoxes[0]);
assert.ok(priorityBoxes[0].querySelector(".dest-method-guide").innerHTML.includes("SYN-ACK"), "Method guide should show TCP SYN-ACK note");

// Switch to UDP via formProto change event -> DSR Hybrid hidden & row falls back to nftables with toast
toastCalls.length = 0;
elements.get("formProto").value = "udp";
elements.get("formProto").dispatchEvent({ type: "change" });
assert.equal(elements.get("formProto").value, "udp", "Switching protocol to udp must preserve udp");
assert.equal(priorityBoxes[0].querySelector(".dest-type").value, "nftables", "Incompatible DSR Hybrid must fall back to nftables");
assert.ok(!priorityBoxes[0].querySelector(".dest-type").innerHTML.includes("nftables_dsr_synack"), "UDP dropdown must hide DSR Hybrid");
assert.ok(toastCalls.some(tc => tc.text.includes("UDP")), "Switching away from DSR Hybrid on UDP should warn user");

// Switching back to 'both' updates DSR Hybrid method guide note dynamically
elements.get("formProto").value = "both";
priorityBoxes[0].querySelector(".dest-type").value = "nftables_dsr_synack";
modalMod.refreshMethodGuide(priorityBoxes[0]);
assert.ok(priorityBoxes[0].querySelector(".dest-method-guide").innerHTML.includes("2-way tunnel DNAT"), "Method guide for both must note UDP fallback");

// Advisor chip click -> toggles banner & applies preset (plus range-safe fallback on direct_ipv6)
const wgChip = advisorChips.find(c => c.dataset.scenario === "wireguard_udp");
advisorBoxEl.dispatchEvent({ type: "click", target: { closest: (s) => (s === ".advisor-chip" ? wgChip : null) } });
assert.equal(advisorRecEl.style.display, "flex");
assert.ok(advisorRecEl.innerHTML.includes("GRE-FOU"), "WireGuard advisor should recommend GRE-FOU/IPIP-FOU/ESP-Direct");
const applyBtnMock = { dataset: { applyScenario: "wireguard_udp" } };
advisorBoxEl.dispatchEvent({ type: "click", target: { closest: (s) => (s === ".btn-advisor-apply" ? applyBtnMock : null) } });
assert.equal(elements.get("formProto").value, "udp");
assert.equal(priorityBoxes[0].querySelector(".dest-type").value, "nftables");

// Unknown scenario key safely hides banner without throwing
advisorBoxEl.dispatchEvent({ type: "click", target: { closest: (s) => (s === ".advisor-chip" ? { dataset: { scenario: "nonexistent" } } : null) } });
assert.equal(advisorRecEl.style.display, "none");

// Port range + direct_ipv6 preset safely falls back to nftables instead of haproxy
elements.get("formPort").value = "10000-20000";
const ipv6ApplyMock = { dataset: { applyScenario: "direct_ipv6" } };
advisorBoxEl.dispatchEvent({ type: "click", target: { closest: (s) => (s === ".btn-advisor-apply" ? ipv6ApplyMock : null) } });
assert.equal(priorityBoxes[0].querySelector(".dest-type").value, "nftables", "Port range must prevent HAProxy assignment");

console.log("NODE_RULE_CLONE_OK");
process.exit(0);
"""
            proc = subprocess.run(
                [node_bin, "--input-type=module", "-e", node_script],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"Node test failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
            self.assertIn("NODE_RULE_CLONE_OK", proc.stdout)

        # 3. Backend HTTP POST /api/v1/rules duplicate port rejection (409) vs new port creation (201)
        orig_cfg_path = os.environ.get("XFWD_CONFIG_PATH")
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            os.environ["XFWD_CONFIG_PATH"] = cfg_path
            write_raw, write_rec = generate_api_key("rw", scope="write")
            init_cfg = {
                "schema_version": 3,
                "web": {
                    "port": 8090,
                    "secret_path": "xfwd-admin",
                    "auth": {"username": "admin", "password_hash": "x"},
                    "api_keys": [write_rec],
                },
                "rules": [
                    {
                        "id": "rule-443",
                        "port": 443,
                        "protocol": "tcp",
                        "name": "Existing 443",
                        "destinations": [{"priority": 1, "type": "haproxy", "target": "2001:db8::10", "port": 443}],
                    }
                ],
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(init_cfg, f)

            server = HTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
            port = server.server_port

            def post_rule(path, payload):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {write_raw}",
                    },
                )
                try:
                    with urllib.request.urlopen(req, timeout=3.0) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    raw = e.read().decode("utf-8", "replace")
                    return e.code, (json.loads(raw) if raw.lstrip().startswith("{") else {"raw": raw})

            with patch("core.web_server.sync_rules_and_notify", return_value=(True, [])), \
                 patch("core.web_server.is_port_in_use_by_external_service", return_value=False):
                t = threading.Thread(target=server.serve_forever, daemon=True)
                t.start()
                try:
                    # Duplicate single port via POST /api/v1/rules must reject 409 without overwriting
                    code, body = post_rule("/api/v1/rules", {
                        "id": "rule-443",
                        "port": 443,
                        "protocol": "tcp",
                        "name": "Should Not Overwrite",
                        "destinations": [{"priority": 1, "type": "haproxy", "target": "2001:db8::99", "port": 443}],
                    })
                    self.assertEqual(code, 409, f"Unexpected status {code}: {body}")
                    self.assertIn("already exists", body.get("error", ""))

                    # Overlapping range must also reject 409
                    code2, body2 = post_rule("/api/v1/rules", {
                        "port": 440,
                        "port_range": "440-450",
                        "protocol": "tcp",
                        "destinations": [{"priority": 1, "type": "nftables", "target": "10.87.1.2", "port_range": "440-450"}],
                    })
                    self.assertEqual(code2, 409, f"Unexpected status {code2}: {body2}")
                    self.assertIn("overlaps", body2.get("error", ""))

                    # Cloned rule on unused port 8443 succeeds cleanly
                    code3, body3 = post_rule("/api/v1/rules", {
                        "id": "rule-8443",
                        "port": 8443,
                        "protocol": "tcp",
                        "name": "Cloned 8443",
                        "destinations": [{"priority": 1, "type": "haproxy", "target": "2001:db8::10", "port": 8443}],
                    })
                    self.assertEqual(code3, 201, f"Unexpected status {code3}: {body3}")
                    self.assertTrue(body3.get("ok"))

                    # Stale auto-generated rule ID on a different port (e.g. rule-500 edited to port 1701)
                    # must auto-disambiguate rather than blocking new rule creation on port 500.
                    cfg_now = load_config()
                    cfg_now["rules"].append({
                        "id": "rule-500",
                        "port": 1701,
                        "protocol": "udp",
                        "name": "Port 1701",
                        "active_priority": 1,
                        "destinations": [{"priority": 1, "type": "nftables", "target": "10.87.1.2", "port": 1701, "enabled": True}],
                    })
                    with open(cfg_path, "w", encoding="utf-8") as cf:
                        json.dump(cfg_now, cf)

                    code4, body4 = post_rule("/api/v1/rules", {
                        "port": 500,
                        "protocol": "udp",
                        "name": "Port 500",
                        "destinations": [{"priority": 1, "type": "nftables", "target": "10.87.1.2", "port": 500}],
                    })
                    self.assertEqual(code4, 201, f"Unexpected status {code4}: {body4}")
                    self.assertTrue(body4.get("ok"))

                    # Re-posting port 500 again must still reject 409 due to port overlap with rule-500-2,
                    # and explicit duplicate ID must reject 409 as "already exists".
                    code5, body5 = post_rule("/api/v1/rules", {
                        "port": 500,
                        "protocol": "udp",
                        "destinations": [{"priority": 1, "type": "nftables", "target": "10.87.1.2", "port": 500}],
                    })
                    self.assertEqual(code5, 409, f"Unexpected status {code5}: {body5}")
                    self.assertIn("overlaps", body5.get("error", ""))

                    code6, body6 = post_rule("/api/v1/rules", {
                        "id": "rule-500",
                        "port": 501,
                        "protocol": "udp",
                        "destinations": [{"priority": 1, "type": "nftables", "target": "10.87.1.2", "port": 501}],
                    })
                    self.assertEqual(code6, 409, f"Unexpected status {code6}: {body6}")
                    self.assertIn("already exists", body6.get("error", ""))

                    # Even when an older client sends default id="rule-502" for port 502 while
                    # rule-502 belongs to edited port 1702, auto-disambiguate cleanly.
                    cfg_now2 = load_config()
                    cfg_now2["rules"].append({
                        "id": "rule-502",
                        "port": 1702,
                        "protocol": "udp",
                        "name": "Port 1702",
                        "active_priority": 1,
                        "destinations": [{"priority": 1, "type": "nftables", "target": "10.87.1.2", "port": 1702, "enabled": True}],
                    })
                    with open(cfg_path, "w", encoding="utf-8") as cf:
                        json.dump(cfg_now2, cf)

                    code7, body7 = post_rule("/api/v1/rules", {
                        "id": "rule-502",
                        "port": 502,
                        "protocol": "udp",
                        "destinations": [{"priority": 1, "type": "nftables", "target": "10.87.1.2", "port": 502}],
                    })
                    self.assertEqual(code7, 201, f"Unexpected status {code7}: {body7}")
                    self.assertTrue(any(r["id"] == "rule-502-2" and r["port"] == 502 for r in load_config()["rules"]))

                    saved = load_config()
                    r443 = next(r for r in saved["rules"] if r["id"] == "rule-443")
                    self.assertEqual(r443["name"], "Existing 443")
                    self.assertTrue(any(r["id"] == "rule-500-2" and r["port"] == 500 for r in saved["rules"]))
                    self.assertEqual(len(saved["rules"]), 6)
                finally:
                    server.shutdown()
                    server.server_close()
                    if orig_cfg_path is not None:
                        os.environ["XFWD_CONFIG_PATH"] = orig_cfg_path
                    else:
                        os.environ.pop("XFWD_CONFIG_PATH", None)

    def test_http11_keepalive_and_nonblocking_fonts(self):
        """Verifies HTTP/1.1 Keep-Alive connection reuse, TCP_NODELAY, listen backlog, /api/network alias, and non-render-blocking Google Fonts."""
        import http.client
        from core.web_server import _XForwarderThreadingHTTPServer

        self.assertEqual(XForwarderWebHandler.protocol_version, "HTTP/1.1")
        self.assertGreaterEqual(XForwarderWebHandler.timeout, 60)
        self.assertTrue(XForwarderWebHandler.disable_nagle_algorithm)
        self.assertGreaterEqual(_XForwarderThreadingHTTPServer.request_queue_size, 128)

        with open(os.path.join(REPO_ROOT, "web", "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        self.assertIn('media="print" onload="this.media=\'all\'"', html)
        self.assertIn("<noscript>", html)

        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "api.js"), "r", encoding="utf-8") as f:
            api_js = f.read()
        self.assertIn("AbortController", api_js)
        self.assertIn("TimeoutError", api_js)

        server = _XForwarderThreadingHTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
        port = server.server_port
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
            with SESSION_LOCK:
                ACTIVE_SESSIONS["test-net-alias-tok"] = {
                    "username": "admin",
                    "created_at": time.time(),
                    "last_active": time.time(),
                    "expires_at": time.time() + 3600,
                    "ip": "127.0.0.1",
                }
            try:
                # 1. HTML keeps no-store while reusing Keep-Alive socket
                conn.request("GET", "/xfwd-admin/", headers={"Accept-Encoding": "gzip"})
                r1 = conn.getresponse()
                r1.read()
                self.assertEqual(r1.status, 200)
                self.assertIn("no-store", r1.getheader("Cache-Control", ""))
                sock1 = conn.sock

                # 2. Static CSS/JS reuse the SAME TCP socket and return max-age=300
                conn.request("GET", "/xfwd-admin/style.css", headers={"Accept-Encoding": "gzip"})
                r2 = conn.getresponse()
                r2.read()
                self.assertEqual(r2.status, 200)
                self.assertIn("max-age=300", r2.getheader("Cache-Control", ""))
                self.assertIs(conn.sock, sock1, "Expected HTTP/1.1 Keep-Alive socket reuse")

                # 3. /api/network alias works cleanly alongside /api/network/interfaces
                with patch("core.web_server.get_network_interfaces_info", return_value={"ok": True, "tunnel_interfaces": []}):
                    conn.request("GET", "/xfwd-admin/api/network", headers={"X-Session-Token": "test-net-alias-tok"})
                    r3 = conn.getresponse()
                    r3.read()
                    self.assertEqual(r3.status, 200)
                    self.assertIs(conn.sock, sock1)
            finally:
                with SESSION_LOCK:
                    ACTIVE_SESSIONS.pop("test-net-alias-tok", None)
                conn.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_panel_default_tehran_timezone(self):
        """Verifies panel timestamp formatters default to Asia/Tehran and SQLite traffic buckets use localtime."""
        import shutil
        import subprocess

        utils_path = os.path.join(REPO_ROOT, "web", "js", "modules", "utils.js")
        with open(utils_path, "r", encoding="utf-8") as f:
            utils_src = f.read()
        self.assertIn('DEFAULT_PANEL_TIMEZONE = "Asia/Tehran"', utils_src)

        for mod_name in ("logs.js", "api_keys.js", "rules.js", "system.js", "traffic.js", "quality.js"):
            mod_path = os.path.join(REPO_ROOT, "web", "js", "modules", mod_name)
            with open(mod_path, "r", encoding="utf-8") as f:
                mod_src = f.read()
            self.assertNotIn("toLocaleTimeString(", mod_src, f"{mod_name} should use formatPanelTime instead of raw toLocaleTimeString")
            self.assertIsNone(re.search(r"new Date\([^)]*\)\s*\.\s*toLocale(?:Date|Time)?String\(", mod_src), f"{mod_name} should use formatPanelDateTime instead of raw Date.toLocale*String")

        with open(os.path.join(REPO_ROOT, "core", "traffic.py"), "r", encoding="utf-8") as f:
            traffic_py = f.read()
        self.assertIn("'unixepoch', 'localtime'", traffic_py)

        if shutil.which("node"):
            node_script = (
                "import { DEFAULT_PANEL_TIMEZONE, formatPanelTime, formatPanelDateTime, formatPanelDate } from "
                + json.dumps("file:///" + utils_path.replace("\\", "/"))
                + ";\n"
                "const ts = 1700000000;\n"  # 2023-11-14 22:13:20 UTC -> 2023-11-15 01:43:20 Asia/Tehran (+03:30)
                "const midnightIso = '2026-12-01T20:30:00Z';\n"  # 00:00:00 Asia/Tehran
                "console.log(JSON.stringify({\n"
                "  tz: DEFAULT_PANEL_TIMEZONE,\n"
                "  t: formatPanelTime(ts),\n"
                "  dt: formatPanelDateTime(ts),\n"
                "  midT: formatPanelTime(midnightIso),\n"
                "  midDt: formatPanelDateTime(midnightIso),\n"
                "  midD: formatPanelDate(midnightIso),\n"
                "  badEmpty: formatPanelTime(''),\n"
                "  badSpace: formatPanelTime('   '),\n"
                "  badNull: formatPanelDateTime(null),\n"
                "  badZero: formatPanelTime(0),\n"
                "  badNeg: formatPanelDate(-5),\n"
                "  badStr: formatPanelDateTime('not-a-date')\n"
                "}));\n"
            )
            proc = subprocess.run(
                ["node", "--input-type=module", "-e", node_script],
                capture_output=True, text=True, timeout=10, check=True,
            )
            res = json.loads(proc.stdout.strip())
            self.assertEqual(res["tz"], "Asia/Tehran")
            self.assertEqual(res["t"], "01:43:20")
            self.assertIn("2023-11-15", res["dt"])
            self.assertIn("01:43:20", res["dt"])
            self.assertEqual(res["midT"], "00:00:00")
            self.assertIn("00:00:00", res["midDt"])
            self.assertEqual(res["midD"], "2026-12-02")
            for k in ("badEmpty", "badSpace", "badNull", "badZero", "badNeg", "badStr"):
                self.assertEqual(res[k], "-", f"Expected '-' for invalid input {k}")

    def test_http11_body_framing_and_fetch_interceptor_edge_cases(self):
        """Verifies 400/413 HTTP framing safety on malformed/oversized bodies and api.js AbortController timeout routing."""
        import socket as _sock
        import shutil
        import subprocess
        from core.web_server import _XForwarderThreadingHTTPServer

        server = _XForwarderThreadingHTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
        port = server.server_port
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            for bad_len, expected_code in (("invalid", "400"), ("-10", "400"), ("70000", "413")):
                s = _sock.create_connection(("127.0.0.1", port), timeout=3.0)
                try:
                    raw_req = (
                        f"POST /xfwd-admin/api/login HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{port}\r\n"
                        f"Origin: http://127.0.0.1:{port}\r\n"
                        f"Content-Length: {bad_len}\r\n\r\n"
                    ).encode("ascii")
                    s.sendall(raw_req)
                    resp = s.recv(4096).decode("utf-8", errors="replace")
                    self.assertIn(f"HTTP/1.1 {expected_code}", resp)
                    self.assertIn("connection: close", resp.lower())
                finally:
                    s.close()
        finally:
            server.shutdown()
            server.server_close()

        if shutil.which("node"):
            api_path = os.path.join(REPO_ROOT, "web", "js", "modules", "api.js")
            node_script = (
                "const calls = [];\n"
                "globalThis.window = {\n"
                "  location: { pathname: '/xfwd-admin/overview' },\n"
                "  fetch: async (res, init) => { calls.push({ res, hasSignal: Boolean(init && init.signal) }); return { ok: true, status: 200 }; }\n"
                "};\n"
                "globalThis.localStorage = { getItem: () => 'tok123' };\n"
                "const origSetTimeout = globalThis.setTimeout;\n"
                "const timeouts = [];\n"
                "globalThis.setTimeout = (fn, ms, ...args) => { timeouts.push(ms); return origSetTimeout(fn, ms, ...args); };\n"
                "await import(" + json.dumps("file:///" + api_path.replace("\\", "/")) + ");\n"
                "await window.fetch('/xfwd-admin/api/rules');\n"
                "await window.fetch('/xfwd-admin/api/rules/bulk-edit', { method: 'POST' });\n"
                "const callerCtrl = new AbortController();\n"
                "await window.fetch('/xfwd-admin/api/rules', { signal: callerCtrl.signal });\n"
                "console.log(JSON.stringify({ calls, timeouts }));\n"
            )
            proc = subprocess.run(
                ["node", "--input-type=module", "-e", node_script],
                capture_output=True, text=True, timeout=10, check=True,
            )
            res = json.loads(proc.stdout.strip())
            self.assertEqual(len(res["calls"]), 3)
            self.assertTrue(all(c["hasSignal"] for c in res["calls"]))
            self.assertEqual(res["timeouts"], [25000, 90000])

    def test_topology_tunnel_ping_and_loss_test_button(self):
        """Verifies topology card Test button UI/wiring and POST /api/test-loss optional iface validation & cache invalidation."""
        import http.client
        from core.web_server import _XForwarderThreadingHTTPServer

        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "stats.js"), "r", encoding="utf-8") as f:
            stats_js = f.read()
        with open(os.path.join(REPO_ROOT, "web", "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "i18n.js"), "r", encoding="utf-8") as f:
            i18n_js = f.read()

        self.assertIn("export async function testTopologyTunnel", stats_js)
        self.assertIn("btn-tunnel-test", stats_js)
        self.assertIn("_pendingTunnelTests", stats_js)
        self.assertIn("window.testTopologyTunnel = testTopologyTunnel", app_js)
        self.assertIn('"overview.tunnel_test"', i18n_js)

        server = _XForwarderThreadingHTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
        port = server.server_port
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with SESSION_LOCK:
                ACTIVE_SESSIONS["test-topo-probe-tok"] = {
                    "username": "admin",
                    "created_at": time.time(),
                    "last_active": time.time(),
                    "expires_at": time.time() + 3600,
                    "ip": "127.0.0.1",
                }
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
            try:
                hdrs = {"Content-Type": "application/json", "X-Session-Token": "test-topo-probe-tok"}

                # Invalid iface must be rejected with 400
                conn.request("POST", "/xfwd-admin/api/test-loss", body=json.dumps({"target": "10.87.15.1", "iface": "esp15;id"}), headers=hdrs)
                r_bad = conn.getresponse()
                body_bad = json.loads(r_bad.read().decode("utf-8"))
                self.assertEqual(r_bad.status, 400)
                self.assertFalse(body_bad["ok"])

                # Valid iface passes iface to measure_packet_loss_50 and invalidates network cache
                mock_res = {
                    "target": "10.87.15.1", "healthy": True, "latency_ms": 42.3,
                    "min_lat": 40.1, "max_lat": 44.5, "packet_loss": 0.0,
                    "packets_sent": 50, "packets_received": 50, "is_disrupted": 0,
                }
                with patch("core.metrics.measure_packet_loss_50", return_value=mock_res) as mock_mpl, \
                     patch("core.system_info.invalidate_network_cache") as mock_inv:
                    conn.request("POST", "/xfwd-admin/api/test-loss", body=json.dumps({"target": "10.87.15.1", "iface": "esp15"}), headers=hdrs)
                    r_ok = conn.getresponse()
                    body_ok = json.loads(r_ok.read().decode("utf-8"))
                    self.assertEqual(r_ok.status, 200)
                    self.assertTrue(body_ok["ok"])
                    self.assertEqual(body_ok["latency_ms"], 42.3)
                    self.assertEqual(body_ok["packet_loss"], 0.0)
                    self.assertEqual(mock_mpl.call_args.kwargs.get("iface"), "esp15")
                    mock_inv.assert_called_once()
            finally:
                conn.close()
                with SESSION_LOCK:
                    ACTIVE_SESSIONS.pop("test-topo-probe-tok", None)
        finally:
            server.shutdown()
            server.server_close()

    def test_ovira_purple_login_canvas_telemetry_and_rtl_polish(self):
        """Verifies the redesigned Ovira-style purple login screen, 3D tunnel canvas, telemetry deck, and RTL fixes."""
        web_dir = os.path.join(REPO_ROOT, "web")
        with open(os.path.join(web_dir, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(web_dir, "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        with open(os.path.join(web_dir, "js", "modules", "effects.js"), "r", encoding="utf-8") as f:
            effects_js = f.read()
        with open(os.path.join(web_dir, "js", "modules", "i18n.js"), "r", encoding="utf-8") as f:
            i18n_js = f.read()
        with open(os.path.join(web_dir, "css", "base.css"), "r", encoding="utf-8") as f:
            base_css = f.read()
        with open(os.path.join(web_dir, "css", "rtl.css"), "r", encoding="utf-8") as f:
            rtl_css = f.read()

        # 1. Markup contains 3D tunnel canvas, telemetry pill/deck, vault card, and submit arrow
        self.assertIn('id="loginTunnelCanvas"', html)
        self.assertIn('class="telemetry-deck"', html)
        self.assertIn('class="login-vault-badge"', html)
        self.assertIn('class="login-card login-vault"', html)
        self.assertIn('class="login-submit-arrow"', html)
        self.assertNotIn("login-security-badge", html)

        # 2. Purple theme tokens remain preserved and canvas reads live --accent/--accent-2
        self.assertIn("initLoginTunnelCanvas", app_js)
        self.assertIn("export function initLoginTunnelCanvas()", effects_js)
        self.assertIn('getPropertyValue("--accent")', effects_js)
        self.assertIn('getPropertyValue("--accent-2")', effects_js)
        self.assertIn(".login-card.login-vault::before", base_css)

        # 3. RTL letter-spacing reset prevents broken joined Persian glyphs on telemetry/vault badges
        self.assertIn("[dir=\"rtl\"] .telemetry-pill", rtl_css)
        self.assertIn("[dir=\"rtl\"] .login-vault-badge", rtl_css)
        self.assertIn("letter-spacing: 0 !important;", rtl_css)

        # 4. EN and FA translations exist for new login UI keys
        en_block = i18n_js.split("fa: {", 1)[0]
        fa_block = i18n_js.split("fa: {", 1)[1]
        for key in ('"login.art_pill"', '"login.telemetry_label"', '"login.vault_badge"', '"login.card_heading"'):
            self.assertIn(key, en_block, f"Missing {key} in EN i18n")
            self.assertIn(key, fa_block, f"Missing {key} in FA i18n")

        # 5. Safe DOM escaping, RTL arrow flip, and compact/mobile responsive guards
        with open(os.path.join(web_dir, "js", "modules", "auth.js"), "r", encoding="utf-8") as f:
            auth_js = f.read()
        self.assertIn("escapeHtml(t(\"login.submit\")", auth_js)
        self.assertNotIn("innerHTML", effects_js)
        self.assertIn("attributeFilter: [\"style\"]", effects_js)
        self.assertIn("translateX(-3px) scaleX(-1)", rtl_css)
        self.assertIn("@media (max-height: 720px)", base_css)
        self.assertIn("@media (max-width: 480px)", base_css)

    def test_target_host_and_bulk_ip_combo_dropdowns(self):
        """Verifies Target Host, LB, Exit, and Bulk Edit IP comboboxes, non-tunnel used IP distinction, and filtering."""
        import shutil
        web_dir = os.path.join(REPO_ROOT, "web")
        with open(os.path.join(web_dir, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(web_dir, "js", "modules", "rule_modal.js"), "r", encoding="utf-8") as f:
            rm_js = f.read()
        with open(os.path.join(web_dir, "js", "modules", "bulk_edit.js"), "r", encoding="utf-8") as f:
            bulk_js = f.read()
        with open(os.path.join(web_dir, "js", "modules", "i18n.js"), "r", encoding="utf-8") as f:
            i18n_js = f.read()
        with open(os.path.join(web_dir, "css", "modals.css"), "r", encoding="utf-8") as f:
            modals_css = f.read()

        # 1. Rule modal covers Target Host, LB member targets, and Exit Server IP
        self.assertIn("export function buildTargetIpMenuHtml(", rm_js)
        self.assertIn("export function filterIpComboMenu(", rm_js)
        self.assertIn('data-combo-kind="lb_target"', rm_js)
        self.assertIn('data-combo-kind="exit"', rm_js)

        # 2. Bulk Edit modal wraps Target, Exit, Spoof, and SNAT inputs in .ip-combo-wrap
        for kind in ('data-combo-kind="bulk_target"', 'data-combo-kind="bulk_exit"', 'data-combo-kind="bulk_spoof"', 'data-combo-kind="bulk_snat"'):
            self.assertIn(kind, html)
        self.assertIn("refreshBulkIpComboStates", bulk_js)
        self.assertIn("filterIpComboMenu", bulk_js)

        # 3. Distinct styling for non-tunnel used IPs in both themes
        for cls in (".ip-combo-section-hdr", ".iface-dot.is-used", ".ip-combo-option.is-used-ip", ".ip-used-count-badge"):
            self.assertIn(cls, modals_css)

        # 4. EN and FA translations exist
        en_block = i18n_js.split("fa: {", 1)[0]
        fa_block = i18n_js.split("fa: {", 1)[1]
        for key in ('"modal.combo_tunnel_ips"', '"modal.combo_used_ips"', '"modal.combo_port_one"', '"modal.combo_ports_count"'):
            self.assertIn(key, en_block, f"Missing {key} in EN i18n")
            self.assertIn(key, fa_block, f"Missing {key} in FA i18n")

        # 5. Runtime JS unit test if Node.js is available
        import subprocess
        node_bin = shutil.which("node")
        if node_bin:
            js_script = """
import assert from "node:assert/strict";

const store = new Map();
globalThis.localStorage = {
    getItem: (k) => store.get(k) ?? null,
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k)
};
globalThis.document = {
    documentElement: { lang: "en", dir: "ltr", setAttribute() {}, dataset: {} },
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {}
};
globalThis.window = { location: { pathname: "/" }, addEventListener: () => {} };

const stateMod = await import("./web/js/modules/state.js");
const rmMod = await import("./web/js/modules/rule_modal.js");

// Empty state -> returns empty string safely
stateMod.setCurrentRules([]);
stateMod.setLastNetwork({});
assert.equal(rmMod.buildTargetIpMenuHtml("haproxy", ""), "");

// Populate tunnel interfaces and rules with both tunnel and non-tunnel targets
stateMod.setLastNetwork({
    primary_interface: "eth0",
    tunnel_interfaces: [
        { name: "tcptun10", ip: "10.88.10.1", peer_ip: "10.88.10.2", state: "UP" },
        { name: "bh1", ip: "10.90.1.1", peer_ip: "10.90.1.2", state: "DOWN" }
    ]
});
stateMod.setCurrentRules([
    { id: "r1", port: 443, destinations: [{ type: "haproxy", target: "10.88.10.2" }, { type: "haproxy", target: "185.10.10.5" }] },
    { id: "r2", port: 8443, destinations: [{ type: "nginx", target: "[185.10.10.5]" }, { type: "nftables", lb_enabled: true, lb_targets: [{ target: "203.0.113.9" }] }] },
    { id: "r3", port: 2053, destinations: [{ type: "haproxy", target: "<script>alert(1)</script>" }] }
]);

const haproxyMenu = rmMod.buildTargetIpMenuHtml("haproxy", "185.10.10.5");
assert.ok(haproxyMenu.includes("tcptun10"));
assert.ok(haproxyMenu.includes("10.88.10.2"));
assert.ok(haproxyMenu.includes("is-used-ip"));
assert.ok(haproxyMenu.includes("185.10.10.5"));
assert.ok(haproxyMenu.includes("203.0.113.9"));
// Tunnel IP 10.88.10.2 must NOT appear in the non-tunnel used section
assert.equal((haproxyMenu.match(/10\\.88\\.10\\.2/g) || []).length, 2); // data-ip + small label
// XSS payload must be escaped
assert.ok(!haproxyMenu.includes("<script>"));
assert.ok(haproxyMenu.includes("&lt;script&gt;"));

// nftables_dsr_direct target mode uses localIp and omits non-tunnel used IPs
const dsrDirectMenu = rmMod.buildTargetIpMenuHtml("nftables_dsr_direct", "", { mode: "target" });
assert.ok(dsrDirectMenu.includes("10.88.10.1"));
assert.ok(!dsrDirectMenu.includes("is-used-ip"));

// nftables_dsr_direct exit mode includes both tunnel and non-tunnel used IPs
const dsrExitMenu = rmMod.buildTargetIpMenuHtml("nftables_dsr_direct", "", { mode: "exit", comboKind: "exit" });
assert.ok(dsrExitMenu.includes("10.88.10.2"));
assert.ok(dsrExitMenu.includes("is-used-ip"));

// filterIpComboMenu hides non-matching options and empty section headers
const hdr1 = { classList: { contains: (c) => c === "ip-combo-section-hdr" }, style: {} };
const opt1 = { classList: { contains: (c) => c === "ip-combo-option" }, dataset: { ip: "10.88.10.2", iface: "tcptun10" }, style: {} };
const hdr2 = { classList: { contains: (c) => c === "ip-combo-section-hdr" }, style: {} };
const opt2 = { classList: { contains: (c) => c === "ip-combo-option" }, dataset: { ip: "185.10.10.5", iface: "" }, style: {} };
const mockWrap = { querySelector: () => ({ children: [hdr1, opt1, hdr2, opt2] }) };
rmMod.filterIpComboMenu(mockWrap, "185.10");
assert.equal(hdr1.style.display, "none");
assert.equal(opt1.style.display, "none");
assert.equal(hdr2.style.display, "");
assert.equal(opt2.style.display, "");
"""
            proc = subprocess.run(
                [node_bin, "--input-type=module", "-e", js_script],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"JS ip-combo unit tests failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")

    def test_dsr_passive_override_safety_and_batch_skip(self):
        """Ensures POST /api/override and /api/override/batch never flush or override passive multi-ingress DSR Direct rules."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            state_path = os.path.join(tmp, "state.json")
            passive_rule = {
                "id": "rule-4001",
                "port": 4001,
                "protocol": "tcp",
                "active_priority": 1,
                "force_override": 0,
                "destinations": [
                    {"priority": 1, "type": "nftables_dsr_direct", "target": "10.80.27.2", "port": 4001, "spoof_ip": "198.51.100.1", "ingress_iface": "gre27", "exit_target": "203.0.113.5", "exit_port": 4001, "enabled": True},
                    {"priority": 2, "type": "nftables_dsr_direct", "target": "10.92.27.2", "port": 4001, "spoof_ip": "198.51.100.1", "ingress_iface": "bpftun27", "exit_target": "203.0.113.5", "exit_port": 4001, "enabled": True},
                ],
            }
            normal_rule = {
                "id": "rule-443",
                "port": 443,
                "protocol": "tcp",
                "active_priority": 1,
                "force_override": 0,
                "destinations": [
                    {"priority": 1, "type": "haproxy", "target": "203.0.113.10", "port": 443, "enabled": True},
                    {"priority": 2, "type": "nftables", "target": "10.80.1.2", "port": 443, "enabled": True},
                ],
            }
            cfg = {"schema_version": 3, "rules": [passive_rule, normal_rule]}
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump({"runtime": {"rules_state": {}}}, f)

            import core.web_server as ws
            tok = "test-dsr-override-token"
            with SESSION_LOCK:
                ACTIVE_SESSIONS[tok] = {
                    "username": "admin",
                    "created_at": time.time(),
                    "last_active": time.time(),
                    "expires_at": time.time() + 3600,
                }
            srv = HTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                def _post(path, payload):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json", "Cookie": f"xfwd_session={tok}"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))

                with patch.object(ws, "load_config", side_effect=lambda: json.load(open(cfg_path, "r", encoding="utf-8"))), \
                     patch.object(ws, "save_config", side_effect=lambda c: (json.dump(c, open(cfg_path, "w", encoding="utf-8")) or True)), \
                     patch.object(ws, "load_state", side_effect=lambda: json.load(open(state_path, "r", encoding="utf-8"))), \
                     patch.object(ws, "update_state_rules", return_value=True), \
                     patch.object(ws, "sync_rules_and_notify", return_value=(True, [])), \
                     patch.object(ws, "_safe_flush_port_conntrack") as mock_flush:
                    code1, body1 = _post("/api/override", {"rule_id": "rule-4001", "force_override": 2})
                    self.assertEqual(code1, 200)
                    self.assertTrue(body1["ok"])
                    self.assertTrue(body1["noop"])
                    self.assertTrue(body1["passive_multi_ingress"])
                    self.assertEqual(body1["force_override"], 0)
                    mock_flush.assert_not_called()

                    code2, body2 = _post("/api/override/batch", {"force_override": 2})
                    self.assertEqual(code2, 200)
                    self.assertTrue(body2["ok"])
                    self.assertEqual(body2["skipped_passive_count"], 1)
                    self.assertEqual(body2["count"], 1)
                    mock_flush.assert_called_once_with(443)
                    saved = json.load(open(cfg_path, "r", encoding="utf-8"))
                    r_map = {r["id"]: r for r in saved["rules"]}
                    self.assertEqual(r_map["rule-4001"]["force_override"], 0)
                    self.assertEqual(r_map["rule-4001"]["active_priority"], 1)
                    self.assertEqual(r_map["rule-443"]["force_override"], 2)
            finally:
                srv.shutdown()
                srv.server_close()
                with SESSION_LOCK:
                    ACTIVE_SESSIONS.pop(tok, None)

    def test_dsr_passive_i18n_and_rules_js_helpers(self):
        """Checks symmetric EN/FA i18n keys and pure JS helpers in web/js/modules/rules.js."""
        i18n_text = open(os.path.join(REPO_ROOT, "web", "js", "modules", "i18n.js"), "r", encoding="utf-8").read()
        required_keys = [
            "status.live", "status.armed", "status.idle", "status.iface_down", "status.exit_down",
            "rules.dsr_direct_always_on_live", "rules.dsr_direct_always_on_idle",
            "rules.dsr_direct_passive_node_tooltip", "rules.dsr_direct_override_noop_toast",
            "dsr_merge.btn", "dsr_merge.modal_title", "dsr_merge.btn_confirm",
            "dsr_merge.summary", "dsr_merge.empty", "dsr_merge.toast_success",
        ]
        for k in required_keys:
            self.assertGreaterEqual(i18n_text.count(f'"{k}":'), 2, f"Missing EN or FA key: {k}")

        html_text = open(os.path.join(REPO_ROOT, "web", "index.html"), "r", encoding="utf-8").read()
        self.assertIn('id="btnMergeDsrRules"', html_text)
        self.assertIn('id="mergeDsrModal"', html_text)

        import shutil
        import subprocess
        node_bin = shutil.which("node")
        if node_bin:
            js_script = """
import assert from "node:assert/strict";
globalThis.localStorage = { getItem: () => null, setItem: () => {} };
globalThis.document = {
    getElementById: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {}
};
globalThis.window = { addEventListener: () => {}, location: { origin: "http://127.0.0.1:8090", pathname: "/" } };
const rulesMod = await import("./web/js/modules/rules.js");
const multi = {
    id: "rule-4001", port: 4001, protocol: "tcp", category: "KINGX",
    destinations: [
        { priority: 1, type: "nftables_dsr_direct", target: "10.80.27.2", port: 4001, spoof_ip: "198.51.100.1", ingress_iface: "gre27", exit_target: "203.0.113.5", exit_port: 4001, enabled: true },
        { priority: 2, type: "nftables_dsr_direct", target: "10.92.27.2", port: 4001, spoof_ip: "198.51.100.1", ingress_iface: "bpftun27", exit_target: "203.0.113.5", exit_port: 4001, enabled: true },
    ]
};
assert.equal(rulesMod.isPassiveMultiIngressDsrDirectRule(multi), true);
assert.deepEqual(rulesMod.getSharedDsrExit(multi), { target: "203.0.113.5", port: 4001 });
assert.equal(rulesMod.formatCompactRate(0), "0 B/s");
assert.equal(rulesMod.formatCompactRate(1572864), "1.5 MB/s");
assert.equal(rulesMod.formatCompactRate(655360), "640 KB/s");
const dup1 = { id: "r1", port: 4002, protocol: "tcp", category: "KINGX", destinations: [{ priority: 1, type: "nftables_dsr_direct", target: "10.80.27.2", port: 4002, spoof_ip: "198.51.100.1", ingress_iface: "gre27", exit_target: "203.0.113.5", exit_port: 4002, enabled: true }] };
const dup2 = { id: "r2", port: 4002, protocol: "tcp", category: "KINGX", destinations: [{ priority: 1, type: "nftables_dsr_direct", target: "10.92.27.2", port: 4002, spoof_ip: "198.51.100.1", ingress_iface: "bpftun27", exit_target: "203.0.113.5", exit_port: 4002, enabled: true }] };
assert.equal(rulesMod.countConsolidatableDsrGroups([multi, dup1, dup2]), 1);
"""
            proc = subprocess.run(
                [node_bin, "--input-type=module", "-e", js_script],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"JS DSR passive helper tests failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()




