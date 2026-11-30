#!/usr/bin/env python3
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import HTTPServer
from unittest.mock import patch

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

from core.auth import generate_api_key
from core.auto_updater import (
    AutoUpdateScheduler,
    get_auto_update_status,
    load_auto_update_state,
    reconcile_pending_update_state,
    reset_auto_update_backoff,
    save_auto_update_state,
)
from core.config_manager import (
    migrate_and_normalize_config,
    normalize_update_transport_config,
    validate_auto_update_config,
    validate_update_transport_config,
    load_config,
    save_config,
)
from core.web_server import ACTIVE_SESSIONS, SESSION_LOCK, XForwarderWebHandler


class TestAutoUpdater(unittest.TestCase):
    def test_schema_defaults_enabled_1h_and_validation(self):
        # Missing system_update -> auto_update=True, interval=1h by default
        cfg_empty, mod_empty = migrate_and_normalize_config({"schema_version": 3, "rules": []})
        self.assertTrue(mod_empty)
        self.assertTrue(cfg_empty["system_update"]["auto_update"])
        self.assertEqual(cfg_empty["system_update"]["auto_update_interval_hours"], 1)

        # Existing system_update without auto_update keys -> migrated to enabled=True, interval=1
        cfg_legacy, mod_legacy = migrate_and_normalize_config({
            "schema_version": 3,
            "system_update": {"transport_mode": "auto", "tunnel_iface": "", "proxy_url": "", "mirror_url": ""},
            "rules": [],
        })
        self.assertTrue(mod_legacy)
        self.assertTrue(cfg_legacy["system_update"]["auto_update"])
        self.assertEqual(cfg_legacy["system_update"]["auto_update_interval_hours"], 1)

        # Explicit False & valid interval preserved
        cfg_off, _ = migrate_and_normalize_config({
            "schema_version": 3,
            "system_update": {"transport_mode": "auto", "auto_update": False, "auto_update_interval_hours": 12},
            "rules": [],
        })
        self.assertFalse(cfg_off["system_update"]["auto_update"])
        self.assertEqual(cfg_off["system_update"]["auto_update_interval_hours"], 12)

        # Validation rejects invalid booleans, floats, non-allowed intervals, and bool-as-int trap
        for bad in [
            "invalid",
            {"auto_update": "maybe"},
            {"auto_update": []},
            {"auto_update_interval_hours": True},
            {"auto_update_interval_hours": False},
            {"auto_update_interval_hours": 0},
            {"auto_update_interval_hours": 2},
            {"auto_update_interval_hours": 1.5},
            {"auto_update_interval_hours": 99},
            {"auto_update_interval_hours": "6;id"},
        ]:
            ok, _, _ = validate_auto_update_config(bad)
            self.assertFalse(ok, f"Expected validation failure for {bad!r}")

        # Transport validation preserves existing auto_update settings when omitted
        ok_t, err_t, clean_t = validate_update_transport_config(
            {"transport_mode": "direct"},
            existing={"transport_mode": "auto", "auto_update": False, "auto_update_interval_hours": 24},
        )
        self.assertTrue(ok_t, err_t)
        self.assertFalse(clean_t["auto_update"])
        self.assertEqual(clean_t["auto_update_interval_hours"], 24)

    def test_scheduler_triggers_update_and_prevents_loop_on_missing_commit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = os.path.join(tmpdir, "auto_update_state.json")
            cfg = {
                "system_update": {
                    "transport_mode": "auto",
                    "auto_update": True,
                    "auto_update_interval_hours": 1,
                }
            }
            calls = {"start": 0, "poll": 0}

            def _ver(force=False):
                return {
                    "ok": True,
                    "current_commit": None,  # Simulate missing .commit metadata
                    "remote_commit": "abc1234",
                    "update_available": True,
                    "check_error": None,
                }

            def _start(transport_override=None):
                calls["start"] += 1
                return True, "Update initiated"

            def _upd_status():
                if calls["start"] == 0:
                    return {"ok": True, "status": "idle"}
                calls["poll"] += 1
                return {"ok": True, "status": "completed"}

            sched = AutoUpdateScheduler(
                config_loader_fn=lambda: cfg,
                state_path=state_file,
                version_status_fn=_ver,
                local_version_fn=lambda: {"commit": None},
                start_update_fn=_start,
                update_status_fn=_upd_status,
                startup_grace_seconds=0.0,
                poll_interval_seconds=0.05,
            )

            res1 = sched.run_once()
            self.assertEqual(res1, "updated")
            self.assertEqual(calls["start"], 1)

            # Force next due check immediately: same remote_commit with missing local commit must NOT re-update
            st = load_auto_update_state(state_file)
            st["last_check_at"] = time.time() - 7200
            save_auto_update_state(st, state_file)

            res2 = sched.run_once()
            self.assertEqual(res2, "up_to_date")
            self.assertEqual(calls["start"], 1)

    def test_scheduler_disabled_and_backoff_and_reconciliation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = os.path.join(tmpdir, "auto_update_state.json")
            cfg = {"system_update": {"auto_update": False, "auto_update_interval_hours": 1}}

            sched_off = AutoUpdateScheduler(
                config_loader_fn=lambda: cfg,
                state_path=state_file,
                version_status_fn=lambda force=False: self.fail("Should not check when disabled"),
                startup_grace_seconds=0.0,
            )
            self.assertEqual(sched_off.run_once(), "disabled")

            # Enable and simulate check error -> backoff applied
            cfg["system_update"]["auto_update"] = True
            err_calls = {"n": 0}

            def _ver_err(force=False):
                err_calls["n"] += 1
                return {"ok": True, "remote_commit": None, "check_error": "Network timeout"}

            sched_err = AutoUpdateScheduler(
                config_loader_fn=lambda: cfg,
                state_path=state_file,
                version_status_fn=_ver_err,
                update_status_fn=lambda: {"status": "idle"},
                startup_grace_seconds=0.0,
            )
            self.assertEqual(sched_err.run_once(), "error")
            self.assertEqual(err_calls["n"], 1)
            st_err = load_auto_update_state(state_file)
            self.assertEqual(st_err["consecutive_failures"], 1)
            self.assertGreater(st_err["backoff_until"], time.time() + 1000)

            # Immediate second run skips due to backoff
            self.assertEqual(sched_err.run_once(), "waiting")
            self.assertEqual(err_calls["n"], 1)

            # Startup reconciliation after systemctl restart xforwarder during update
            reconcile_state = {
                "last_status": "updating",
                "pending_commit": "deadbee",
                "last_update_started_at": time.time() - 10,
                "consecutive_failures": 1,
                "backoff_until": time.time() + 900,
            }
            rec, changed = reconcile_pending_update_state(
                reconcile_state,
                local_version_fn=lambda: {"commit": "deadbee"},
                update_status_fn=lambda: {"status": "completed"},
            )
            self.assertTrue(changed)
            self.assertEqual(rec["last_status"], "updated")
            self.assertEqual(rec["last_applied_commit"], "deadbee")
            self.assertEqual(rec["consecutive_failures"], 0)
            self.assertEqual(rec["backoff_until"], 0.0)

            # Stale commit guard: update completed but local commit stayed on old SHA -> error + backoff
            stale_state = {
                "last_status": "updating",
                "pending_commit": "new2222",
                "last_update_started_at": time.time() - 15,
                "consecutive_failures": 0,
            }
            rec_stale, changed_stale = reconcile_pending_update_state(
                stale_state,
                local_version_fn=lambda: {"commit": "old1111"},
                update_status_fn=lambda: {"status": "completed"},
            )
            self.assertTrue(changed_stale)
            self.assertEqual(rec_stale["last_status"], "error")
            self.assertGreater(rec_stale["backoff_until"], time.time() + 1000)

    def test_edge_cases_busy_clock_skew_failed_poll_and_readonly_status(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = os.path.join(tmpdir, "auto_update_state.json")
            cfg = {"system_update": {"auto_update": True, "auto_update_interval_hours": 1}}

            # 1. Busy manual update collision guard
            sched_busy = AutoUpdateScheduler(
                config_loader_fn=lambda: cfg,
                state_path=state_file,
                version_status_fn=lambda force=False: self.fail("Must not check GitHub while manual update runs"),
                update_status_fn=lambda: {"status": "running"},
                startup_grace_seconds=0.0,
            )
            self.assertEqual(sched_busy.run_once(), "busy")

            # 2. Forward clock-skew reset (last_check_at in future) + failed update poll triggers backoff
            save_auto_update_state({"last_check_at": time.time() + 999999}, state_file)
            calls = {"start": 0}

            def _start_ok(transport_override=None):
                calls["start"] += 1
                return True, "started"

            sched_fail = AutoUpdateScheduler(
                config_loader_fn=lambda: cfg,
                state_path=state_file,
                version_status_fn=lambda force=False: {
                    "ok": True,
                    "current_commit": "1111111",
                    "remote_commit": "2222222",
                    "update_available": True,
                    "check_error": None,
                },
                local_version_fn=lambda: {"commit": "1111111"},
                start_update_fn=_start_ok,
                update_status_fn=lambda: {"status": "failed"} if calls["start"] else {"status": "idle"},
                startup_grace_seconds=0.0,
                poll_interval_seconds=0.05,
            )
            self.assertEqual(sched_fail.run_once(), "error")
            self.assertEqual(calls["start"], 1)
            st_after = load_auto_update_state(state_file)
            self.assertEqual(st_after["consecutive_failures"], 1)
            self.assertGreater(st_after["backoff_until"], time.time() + 1000)

            # 3. reset_auto_update_backoff clears failure state cleanly
            reset_auto_update_backoff(enabled=True, interval_hours=6, path_override=state_file)
            st_reset = load_auto_update_state(state_file)
            self.assertEqual(st_reset["consecutive_failures"], 0)
            self.assertEqual(st_reset["backoff_until"], 0.0)
            self.assertEqual(st_reset["last_status"], "idle")

            # 4. get_auto_update_status reconciles in memory without writing to disk
            save_auto_update_state({
                "last_status": "updating",
                "pending_commit": "3333333",
                "last_update_started_at": time.time() - 5,
            }, state_file)
            view = get_auto_update_status(
                config=cfg,
                path_override=state_file,
                local_version_fn=lambda: {"commit": "3333333"},
                update_status_fn=lambda: {"status": "completed"},
            )
            self.assertEqual(view["last_status"], "updated")
            on_disk = load_auto_update_state(state_file)
            self.assertEqual(on_disk["last_status"], "updating")

    def test_api_auto_update_security_and_persistence(self):
        cfg_orig = load_config()
        orig_su = dict(cfg_orig.get("system_update") or {})
        orig_keys = list((cfg_orig.get("web") or {}).get("api_keys") or [])
        secret = str((cfg_orig.get("web") or {}).get("secret_path", "")).strip().strip("/")
        secret_prefix = f"/{secret}" if secret else ""

        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = os.path.join(tmpdir, "auto_update_state.json")
            os.environ["XFWD_AUTO_UPDATE_STATE_PATH"] = state_file

            # Create a 'write'-scoped API key to verify admin scope enforcement
            write_raw, write_rec = generate_api_key("writer", "write")
            cfg_setup = load_config()
            cfg_setup.setdefault("web", {})["api_keys"] = orig_keys + [write_rec]
            save_config(cfg_setup)

            server = HTTPServer(("127.0.0.1", 0), XForwarderWebHandler)
            port = server.server_port
            threading.Thread(target=server.serve_forever, daemon=True).start()

            token = "test_auto_update_admin_tok"
            with SESSION_LOCK:
                ACTIVE_SESSIONS[token] = {
                    "username": "admin",
                    "created_at": 9999999999.0,
                    "last_active": 9999999999.0,
                    "expires_at": 9999999999.0,
                }

            try:
                # 1. Unauthenticated -> 401
                with self.assertRaises(urllib.error.HTTPError) as ctx_401:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}{secret_prefix}/api/system/update/auto", timeout=3.0)
                self.assertEqual(ctx_401.exception.code, 401)

                # 2. Insufficient API key scope ('write' cannot change admin auto-update settings) -> 403
                req_scope = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/system/update/auto",
                    data=json.dumps({"auto_update": False}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {write_raw}"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_scope:
                    urllib.request.urlopen(req_scope, timeout=3.0)
                self.assertEqual(ctx_scope.exception.code, 403)

                # 3. CSRF bad Origin -> 403
                req_csrf = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/system/update/auto",
                    data=json.dumps({"auto_update": False}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Cookie": f"xfwd_session={token}",
                        "Origin": "https://evil.example",
                    },
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_csrf:
                    urllib.request.urlopen(req_csrf, timeout=3.0)
                self.assertEqual(ctx_csrf.exception.code, 403)

                # 4. Invalid interval -> 400
                req_bad = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/system/update/auto",
                    data=json.dumps({"auto_update": True, "auto_update_interval_hours": 99}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Cookie": f"xfwd_session={token}",
                        "Origin": f"http://127.0.0.1:{port}",
                    },
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_400:
                    urllib.request.urlopen(req_bad, timeout=3.0)
                self.assertEqual(ctx_400.exception.code, 400)

                # 5. Valid POST updates auto_update & interval and persists
                req_ok = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/system/update/auto",
                    data=json.dumps({"auto_update": False, "auto_update_interval_hours": 6}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Cookie": f"xfwd_session={token}",
                        "Origin": f"http://127.0.0.1:{port}",
                    },
                )
                with urllib.request.urlopen(req_ok, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertFalse(body["auto_update"])
                    self.assertEqual(body["auto_update_interval_hours"], 6)

                # 6. Transport-only POST must NOT clobber auto_update=False / interval=6
                req_tr = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/system/update/transports",
                    data=json.dumps({"transport_mode": "direct", "test": False}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Cookie": f"xfwd_session={token}",
                        "Origin": f"http://127.0.0.1:{port}",
                    },
                )
                with urllib.request.urlopen(req_tr, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    tbody = json.loads(resp.read().decode("utf-8"))
                    self.assertFalse(tbody["system_update"]["auto_update"])
                    self.assertEqual(tbody["system_update"]["auto_update_interval_hours"], 6)

                # 7. GET /api/system/version exposes auto_update_state
                with patch("core.web_server.get_full_version_status", return_value={"ok": True, "current_version": "1.14.0", "update_available": False}):
                    req_ver = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/system/version",
                        headers={"Cookie": f"xfwd_session={token}"},
                    )
                    with urllib.request.urlopen(req_ver, timeout=3.0) as resp:
                        vbody = json.loads(resp.read().decode("utf-8"))
                        self.assertIn("auto_update_state", vbody)
                        self.assertFalse(vbody["auto_update_state"]["enabled"])
                        self.assertEqual(vbody["auto_update_state"]["interval_hours"], 6)
            finally:
                os.environ.pop("XFWD_AUTO_UPDATE_STATE_PATH", None)
                cfg_restore = load_config()
                cfg_restore["system_update"] = orig_su or normalize_update_transport_config({})
                cfg_restore.setdefault("web", {})["api_keys"] = orig_keys
                save_config(cfg_restore)
                with SESSION_LOCK:
                    ACTIVE_SESSIONS.pop(token, None)
                server.shutdown()
                server.server_close()

    def test_ui_dom_css_and_i18n_wiring(self):
        with open(os.path.join(BASE_DIR, "web", "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(BASE_DIR, "web", "js", "modules", "system.js"), "r", encoding="utf-8") as f:
            sys_js = f.read()
        with open(os.path.join(BASE_DIR, "web", "js", "modules", "i18n.js"), "r", encoding="utf-8") as f:
            i18n_js = f.read()
        with open(os.path.join(BASE_DIR, "web", "style.css"), "r", encoding="utf-8") as f:
            style_css = f.read()

        self.assertIn('id="autoUpdateBox"', html)
        self.assertIn('id="chkAutoUpdate" checked="checked"', html)
        self.assertIn('id="selAutoUpdateInterval"', html)
        self.assertIn('<option value="1" selected="selected"', html)
        self.assertIn("/system/update/auto", sys_js)
        self.assertIn("renderAutoUpdateState", sys_js)
        self.assertIn("updates.auto_title", i18n_js)
        self.assertIn("آپدیت خودکار پنل", i18n_js)
        self.assertIn(".updates-auto-controls", style_css)


if __name__ == "__main__":
    unittest.main()
