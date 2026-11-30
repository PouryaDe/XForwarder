#!/usr/bin/env python3
"""
XForwarder - Unattended Automatic Update Scheduler
Periodically checks GitHub for new releases via configured/auto-discovered transports
and triggers decoupled background upgrades with anti-loop and exponential backoff guards.
"""

import os
import sys
import json
import time
import tempfile
import threading
from typing import Any, Callable, Dict, Optional, Tuple

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

try:
    from core.config_manager import (
        load_config as cm_load_config,
        normalize_update_transport_config,
        DEFAULT_AUTO_UPDATE_INTERVAL_HOURS,
    )
    from core.service_manager import (
        get_full_version_status,
        get_local_version_info,
        start_system_update,
        get_update_status,
    )
except ImportError:
    from config_manager import (
        load_config as cm_load_config,
        normalize_update_transport_config,
        DEFAULT_AUTO_UPDATE_INTERVAL_HOURS,
    )
    from service_manager import (
        get_full_version_status,
        get_local_version_info,
        start_system_update,
        get_update_status,
    )

DEFAULT_STARTUP_GRACE_SECONDS = 120.0
MIN_BACKOFF_SECONDS = 1800.0   # 30 minutes
MAX_BACKOFF_SECONDS = 86400.0  # 24 hours
DEFAULT_UPDATE_POLL_SECONDS = 3.0
DEFAULT_UPDATE_TIMEOUT_SECONDS = 360.0

_STATE_IO_LOCK = threading.Lock()


def _default_state() -> Dict[str, Any]:
    return {
        "last_check_at": 0.0,
        "next_check_at": 0.0,
        "last_update_at": 0.0,
        "last_update_started_at": 0.0,
        "last_remote_commit": "",
        "last_applied_commit": "",
        "pending_commit": "",
        "last_status": "idle",
        "last_error": "",
        "consecutive_failures": 0,
        "backoff_until": 0.0,
    }


def get_auto_update_state_path(override: Optional[str] = None) -> str:
    """Resolves persistent state file path for the auto-update scheduler."""
    if override:
        return override
    env_path = os.environ.get("XFWD_AUTO_UPDATE_STATE_PATH")
    if env_path:
        return env_path
    if os.name != "nt":
        for d in ("/etc/xforwarder", "/run/xforwarder"):
            if os.path.isdir(d) and os.access(d, os.W_OK):
                return os.path.join(d, "auto_update_state.json")
    return os.path.join(tempfile.gettempdir(), "xfwd_auto_update_state.json")


def load_auto_update_state(path_override: Optional[str] = None) -> Dict[str, Any]:
    """Loads persisted auto-update scheduler state from disk."""
    path = get_auto_update_state_path(path_override)
    state = _default_state()
    with _STATE_IO_LOCK:
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    for k in state:
                        if k in raw and raw[k] is not None:
                            state[k] = raw[k]
            except Exception:
                pass
    return state


def save_auto_update_state(state: Dict[str, Any], path_override: Optional[str] = None) -> bool:
    """Atomically persists auto-update scheduler state to disk."""
    path = get_auto_update_state_path(path_override)
    clean = _default_state()
    for k in clean:
        if k in state and state[k] is not None:
            clean[k] = state[k]
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with _STATE_IO_LOCK:
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(clean, f, indent=2)
            os.replace(tmp, path)
            return True
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass
            return False


def _compute_backoff(failures: int) -> float:
    """Computes bounded exponential retry backoff in seconds (30m -> 24h)."""
    exp = max(0, int(failures) - 1)
    return min(MAX_BACKOFF_SECONDS, MIN_BACKOFF_SECONDS * (2 ** min(exp, 8)))


def _apply_success_state(
    state: Dict[str, Any],
    applied_commit: str,
    now: float,
    next_check_at: Optional[float] = None,
) -> None:
    """Mutates state dict to record a completed upgrade and reset failure backoff."""
    state["last_status"] = "updated"
    if applied_commit:
        state["last_applied_commit"] = applied_commit
    state["last_update_at"] = now
    state["pending_commit"] = ""
    state["last_error"] = ""
    state["consecutive_failures"] = 0
    state["backoff_until"] = 0.0
    if next_check_at is not None:
        state["next_check_at"] = next_check_at


def _apply_failure_state(state: Dict[str, Any], message: str, now: float) -> float:
    """Mutates state dict to record a failed check/upgrade and returns backoff seconds."""
    failures = int(state.get("consecutive_failures") or 0) + 1
    backoff = _compute_backoff(failures)
    state["consecutive_failures"] = failures
    state["backoff_until"] = now + backoff
    state["next_check_at"] = state["backoff_until"]
    state["last_status"] = "error"
    state["last_error"] = str(message or "Update check failed")[:300]
    state["pending_commit"] = ""
    return backoff


def reconcile_pending_update_state(
    state: Dict[str, Any],
    local_version_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    update_status_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    now_ts: Optional[float] = None,
) -> Tuple[Dict[str, Any], bool]:
    """
    Reconciles an interrupted 'updating' state after daemon restart caused by xforwarder.sh update.
    Returns (updated_state, changed).
    """
    if state.get("last_status") != "updating":
        return state, False

    now = time.time() if now_ts is None else now_ts
    pending = str(state.get("pending_commit") or "").strip().lower()
    started_at = float(state.get("last_update_started_at") or 0.0)
    lv_fn = local_version_fn or get_local_version_info
    us_fn = update_status_fn or get_update_status

    local_commit = ""
    try:
        local_commit = str((lv_fn() or {}).get("commit") or "").strip().lower()
    except Exception:
        pass

    upd_status = ""
    try:
        upd_status = str((us_fn() or {}).get("status") or "").strip().lower()
    except Exception:
        pass

    if pending and local_commit and local_commit == pending:
        _apply_success_state(state, pending, now)
        return state, True

    if upd_status == "completed":
        # Guard against xforwarder.sh completing when git pull fell back to stale source
        if pending and local_commit and local_commit != pending:
            _apply_failure_state(
                state,
                f"Update completed without advancing commit ({local_commit} != {pending})",
                now,
            )
            return state, True
        _apply_success_state(state, pending or local_commit, now)
        return state, True

    if upd_status == "running" and (now - started_at) < DEFAULT_UPDATE_TIMEOUT_SECONDS:
        return state, False

    if upd_status == "failed" or (now - started_at) >= DEFAULT_UPDATE_TIMEOUT_SECONDS:
        _apply_failure_state(state, "Automatic update failed or did not complete in time", now)
        return state, True

    return state, False


def reset_auto_update_backoff(
    enabled: Optional[bool] = None,
    interval_hours: Optional[int] = None,
    path_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Clears failure backoff and aligns scheduler state when settings change."""
    state = load_auto_update_state(path_override)
    now = time.time()
    state["consecutive_failures"] = 0
    state["backoff_until"] = 0.0
    if enabled is False:
        if state.get("last_status") != "updating":
            state["last_status"] = "disabled"
        state["next_check_at"] = 0.0
    elif enabled is True:
        if state.get("last_status") in ("disabled", "error"):
            state["last_status"] = "idle"
            state["last_error"] = ""
        iv = int(interval_hours or DEFAULT_AUTO_UPDATE_INTERVAL_HOURS) * 3600
        last_chk = float(state.get("last_check_at") or 0.0)
        state["next_check_at"] = max(now, last_chk + iv) if last_chk > 0 else now
    save_auto_update_state(state, path_override)
    return state


def get_auto_update_status(
    config: Optional[Dict[str, Any]] = None,
    path_override: Optional[str] = None,
    local_version_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    update_status_fn: Optional[Callable[[], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Returns combined auto-update config and read-only reconciled state (engine owns disk writes)."""
    cfg = config if isinstance(config, dict) else cm_load_config()
    su_cfg = normalize_update_transport_config(cfg.get("system_update"))
    state = load_auto_update_state(path_override)
    # Reconcile in memory only so GET handlers never race with engine state persistence
    state, _ = reconcile_pending_update_state(
        state,
        local_version_fn=local_version_fn,
        update_status_fn=update_status_fn,
    )

    enabled = bool(su_cfg.get("auto_update", True))
    interval_hours = int(su_cfg.get("auto_update_interval_hours", DEFAULT_AUTO_UPDATE_INTERVAL_HOURS))
    if not enabled and state.get("last_status") != "updating":
        state["last_status"] = "disabled"
        state["next_check_at"] = 0.0

    return {
        "enabled": enabled,
        "interval_hours": interval_hours,
        **state,
    }


class AutoUpdateScheduler:
    """
    Background daemon thread that checks for XForwarder updates on a configurable
    hourly schedule and triggers unattended upgrades when a newer commit is available.
    """

    def __init__(
        self,
        config_loader_fn: Callable[[], Dict[str, Any]],
        state_path: Optional[str] = None,
        version_status_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        local_version_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        start_update_fn: Optional[Callable[..., Tuple[bool, str]]] = None,
        update_status_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        startup_grace_seconds: float = DEFAULT_STARTUP_GRACE_SECONDS,
        poll_interval_seconds: float = DEFAULT_UPDATE_POLL_SECONDS,
        update_timeout_seconds: float = DEFAULT_UPDATE_TIMEOUT_SECONDS,
    ):
        self.config_loader_fn = config_loader_fn
        self.state_path = state_path
        self._version_status_fn = version_status_fn or get_full_version_status
        self._local_version_fn = local_version_fn or get_local_version_info
        self._start_update_fn = start_update_fn or start_system_update
        self._update_status_fn = update_status_fn or get_update_status
        self.startup_grace_seconds = max(0.0, float(startup_grace_seconds))
        self.poll_interval_seconds = max(0.05, float(poll_interval_seconds))
        self.update_timeout_seconds = max(5.0, float(update_timeout_seconds))

        self._started_at = time.time()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._state_lock = threading.Lock()

    def _load_effective_config(self) -> Dict[str, Any]:
        cfg: Any = {}
        try:
            cfg = self.config_loader_fn() if callable(self.config_loader_fn) else {}
        except Exception:
            cfg = {}
        if not isinstance(cfg, dict) or not cfg:
            bound_self = getattr(self.config_loader_fn, "__self__", None)
            if bound_self and isinstance(getattr(bound_self, "config", None), dict) and bound_self.config:
                cfg = bound_self.config
            else:
                try:
                    cfg = cm_load_config()
                except Exception:
                    cfg = {}
        return normalize_update_transport_config(cfg.get("system_update") if isinstance(cfg, dict) else None)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._started_at = time.time()
        self._reconcile_on_boot()
        su_cfg = self._load_effective_config()
        iv_h = su_cfg["auto_update_interval_hours"]
        state_str = f"enabled, every {iv_h}h" if su_cfg["auto_update"] else "disabled"
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="AutoUpdateScheduler")
        self._thread.start()
        print(f"[AUTO-UPDATE] Scheduler started ({state_str}).")

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    def notify_config_changed(self) -> None:
        """Wakes scheduler immediately when auto-update settings are updated."""
        self._wake_event.set()

    def _reconcile_on_boot(self) -> None:
        with self._state_lock:
            state = load_auto_update_state(self.state_path)
            state, changed = reconcile_pending_update_state(
                state,
                local_version_fn=self._local_version_fn,
                update_status_fn=self._update_status_fn,
            )
            if changed:
                save_auto_update_state(state, self.state_path)
                if state["last_status"] == "updated":
                    print(f"[AUTO-UPDATE] Previous upgrade to #{state.get('last_applied_commit') or 'latest'} verified after restart.")
                elif state["last_status"] == "error":
                    print(f"[AUTO-UPDATE] Previous upgrade check: {state.get('last_error')}", file=sys.stderr)

    def _record_failure(self, state: Dict[str, Any], message: str, now: float) -> None:
        backoff = _apply_failure_state(state, message, now)
        save_auto_update_state(state, self.state_path)
        print(f"[AUTO-UPDATE] {state['last_error']} (retry in {int(backoff // 60)}m).", file=sys.stderr)

    def _poll_until_finished(self, target_commit: str, interval_seconds: float) -> None:
        deadline = time.time() + self.update_timeout_seconds
        while not self._stop_event.is_set() and time.time() < deadline:
            if self._stop_event.wait(timeout=self.poll_interval_seconds):
                return
            try:
                upd = self._update_status_fn() or {}
            except Exception:
                continue
            status = str(upd.get("status") or "").lower()
            if status == "completed":
                now = time.time()
                local_commit = ""
                try:
                    local_commit = str((self._local_version_fn() or {}).get("commit") or "").strip().lower()
                except Exception:
                    pass
                with self._state_lock:
                    state = load_auto_update_state(self.state_path)
                    if target_commit and local_commit and local_commit != target_commit:
                        self._record_failure(
                            state,
                            f"Update finished without advancing commit ({local_commit} != {target_commit})",
                            now,
                        )
                        return
                    _apply_success_state(state, target_commit, now, next_check_at=now + interval_seconds)
                    save_auto_update_state(state, self.state_path)
                print(f"[AUTO-UPDATE] Panel updated successfully to #{target_commit}.")
                return
            if status == "failed":
                with self._state_lock:
                    state = load_auto_update_state(self.state_path)
                    self._record_failure(state, "Background update script reported failure", time.time())
                return

        with self._state_lock:
            state = load_auto_update_state(self.state_path)
            if state.get("last_status") == "updating":
                self._record_failure(state, "Update execution timed out awaiting completion", time.time())

    def run_once(self) -> str:
        """
        Executes a single due-evaluation cycle (check + optional unattended update).
        Returns resulting status string.
        """
        su_cfg = self._load_effective_config()
        now = time.time()
        interval_seconds = max(3600.0, float(su_cfg["auto_update_interval_hours"]) * 3600.0)

        with self._state_lock:
            state = load_auto_update_state(self.state_path)
            state, rec_changed = reconcile_pending_update_state(
                state,
                local_version_fn=self._local_version_fn,
                update_status_fn=self._update_status_fn,
                now_ts=now,
            )
            if rec_changed:
                save_auto_update_state(state, self.state_path)

            if not su_cfg["auto_update"]:
                if state.get("last_status") != "disabled" or state.get("next_check_at", 0) != 0.0:
                    if state.get("last_status") != "updating":
                        state["last_status"] = "disabled"
                    state["next_check_at"] = 0.0
                    save_auto_update_state(state, self.state_path)
                return "disabled"

            if state.get("last_status") == "updating":
                return "updating"

            # Guard against forward clock skew
            if float(state.get("last_check_at") or 0.0) > now:
                state["last_check_at"] = 0.0
            if float(state.get("backoff_until") or 0.0) > now + MAX_BACKOFF_SECONDS:
                state["backoff_until"] = now + MAX_BACKOFF_SECONDS

            last_chk = float(state.get("last_check_at") or 0.0)
            backoff_until = float(state.get("backoff_until") or 0.0)
            grace_until = self._started_at + self.startup_grace_seconds
            due_at = max(grace_until, (last_chk + interval_seconds) if last_chk > 0 else 0.0, backoff_until)

            if now < due_at:
                if abs(float(state.get("next_check_at") or 0.0) - due_at) > 5.0:
                    state["next_check_at"] = due_at
                    save_auto_update_state(state, self.state_path)
                return "waiting"

            # Avoid collision with an already-running manual update
            try:
                cur_upd = self._update_status_fn() or {}
                if str(cur_upd.get("status") or "").lower() == "running":
                    state["next_check_at"] = now + interval_seconds
                    save_auto_update_state(state, self.state_path)
                    return "busy"
            except Exception:
                pass

            state["last_status"] = "checking"
            state["last_error"] = ""
            save_auto_update_state(state, self.state_path)

        # Perform network version check outside _state_lock
        try:
            ver = self._version_status_fn(force=True) or {}
        except Exception as e:
            with self._state_lock:
                state = load_auto_update_state(self.state_path)
                state["last_check_at"] = time.time()
                self._record_failure(state, f"Version check exception: {e}", time.time())
            return "error"

        now = time.time()
        remote_commit = str(ver.get("remote_commit") or "").strip().lower()
        local_commit = str(ver.get("current_commit") or "").strip().lower()
        check_error = ver.get("check_error")

        if check_error or not remote_commit:
            with self._state_lock:
                state = load_auto_update_state(self.state_path)
                state["last_check_at"] = now
                self._record_failure(state, str(check_error or "Could not resolve remote commit"), now)
            return "error"

        with self._state_lock:
            state = load_auto_update_state(self.state_path)
            state["last_check_at"] = now
            state["last_remote_commit"] = remote_commit
            state["consecutive_failures"] = 0
            state["backoff_until"] = 0.0

            update_needed = bool(ver.get("update_available"))
            if local_commit and local_commit == remote_commit:
                update_needed = False
            elif not local_commit and str(state.get("last_applied_commit") or "").strip().lower() == remote_commit:
                # Prevents infinite loop on release packages lacking .commit metadata
                update_needed = False

            if not update_needed:
                state["last_status"] = "up_to_date"
                state["last_error"] = ""
                state["next_check_at"] = now + interval_seconds
                save_auto_update_state(state, self.state_path)
                return "up_to_date"

            # Persist pending commit BEFORE calling start_system_update (which may restart this daemon)
            state["last_status"] = "updating"
            state["pending_commit"] = remote_commit
            state["last_update_started_at"] = now
            state["last_error"] = ""
            state["next_check_at"] = now + interval_seconds
            save_auto_update_state(state, self.state_path)

        print(
            f"[AUTO-UPDATE] New release #{remote_commit} detected "
            f"(current: #{local_commit or 'none'}). Initiating automatic upgrade..."
        )

        try:
            ok, msg = self._start_update_fn(transport_override=None)
        except Exception as e:
            ok, msg = False, str(e)

        if not ok:
            with self._state_lock:
                state = load_auto_update_state(self.state_path)
                self._record_failure(state, f"Failed to launch auto-update: {msg}", time.time())
            return "error"

        self._poll_until_finished(remote_commit, interval_seconds)
        return load_auto_update_state(self.state_path).get("last_status", "updating")

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                self.run_once()
            except Exception as e:
                print(f"[ERROR] Exception in AutoUpdateScheduler: {e}", file=sys.stderr)

            if self._stop_event.is_set():
                break

            su_cfg = self._load_effective_config()
            if not su_cfg["auto_update"]:
                wait_sec = 300.0
            else:
                state = load_auto_update_state(self.state_path)
                if state.get("last_status") == "updating":
                    wait_sec = 10.0
                else:
                    now = time.time()
                    next_at = float(state.get("next_check_at") or 0.0)
                    if next_at <= now:
                        iv = max(3600.0, float(su_cfg["auto_update_interval_hours"]) * 3600.0)
                        next_at = max(self._started_at + self.startup_grace_seconds, now + min(60.0, iv))
                    wait_sec = min(60.0, max(1.0, next_at - now))

            self._wake_event.wait(timeout=wait_sec)
