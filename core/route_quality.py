#!/usr/bin/env python3
"""
XForwarder - Route Quality and Decision Module
Pure mathematical and state evaluation logic for intelligent, conservative multi-path switching.
Evaluates 10-ping ICMP metrics (latency, jitter, packet loss) across sliding windows.
Zero third-party dependencies (system standard library only).
"""

import math
import time
from typing import Dict, List, Any, Optional, Tuple, Union

VALID_FAILOVER_POLICIES: Tuple[str, ...] = (
    "balanced",
    "outage_only",
    "threshold",
    "sticky_primary",
    "best_quality",
    "zero_loss",
)

DEFAULT_FAILOVER_PARAMS: Dict[str, Any] = {
    "max_loss_pct": 20.0,
    "max_latency_ms": 200,
    "condition_mode": "or",
    "breach_confirm_seconds": 30,
    "recovery_confirm_seconds": 30,
    "outage_confirm_seconds": 0,
    "require_better_backup": True,
    "flush_on_threshold_breach": False,
}


_INT_PARAM_BOUNDS: Dict[str, Tuple[int, int, bool]] = {
    # key: (min_val, max_val, allow_zero_disabled)
    "max_latency_ms": (30, 5000, True),
    "breach_confirm_seconds": (0, 600, False),
    "recovery_confirm_seconds": (0, 600, False),
    "outage_confirm_seconds": (0, 300, False),
}


def validate_failover_policy_config(
    raw_policy: Any,
    raw_params: Any = None,
    allow_inherit: bool = True,
) -> Tuple[bool, str, str, Dict[str, Any]]:
    """
    Strictly validates failover_policy and failover_params for API/rule/bulk payloads.
    Returns (ok, error_msg, clean_policy, clean_params).
    """
    if raw_policy is None or str(raw_policy).strip() == "":
        policy = "inherit" if allow_inherit else "balanced"
    else:
        policy = str(raw_policy).strip().lower()

    allowed = (("inherit",) + VALID_FAILOVER_POLICIES) if allow_inherit else VALID_FAILOVER_POLICIES
    if policy not in allowed:
        return False, f"Invalid failover_policy '{policy}'. Allowed: {', '.join(allowed)}", "", {}

    if raw_params is None:
        return True, "", policy, {}
    if not isinstance(raw_params, dict):
        return False, "failover_params must be a JSON object", "", {}

    clean: Dict[str, Any] = {}
    for k, v in raw_params.items():
        if k not in DEFAULT_FAILOVER_PARAMS:
            return False, f"Unknown failover_params key '{k}'", "", {}
        if v is None or v == "":
            continue
        if k == "max_loss_pct":
            if isinstance(v, bool):
                return False, "failover_params.max_loss_pct must be numeric", "", {}
            try:
                fval = round(float(v), 1)
            except (ValueError, TypeError):
                return False, "failover_params.max_loss_pct must be numeric", "", {}
            if not math.isfinite(fval) or (fval != 0.0 and not (1.0 <= fval <= 99.0)):
                return False, "failover_params.max_loss_pct must be 0 (disabled) or between 1 and 99", "", {}
            clean[k] = fval
        elif k in _INT_PARAM_BOUNDS:
            lo, hi, allow_zero = _INT_PARAM_BOUNDS[k]
            if isinstance(v, bool):
                return False, f"failover_params.{k} must be an integer", "", {}
            if isinstance(v, float) and not math.isfinite(v):
                return False, f"failover_params.{k} must be finite", "", {}
            try:
                ival = int(v)
            except (ValueError, TypeError, OverflowError):
                return False, f"failover_params.{k} must be an integer", "", {}
            if not ((allow_zero and ival == 0) or (lo <= ival <= hi)):
                zero_hint = "0 (disabled) or " if allow_zero else ""
                return False, f"failover_params.{k} must be {zero_hint}between {lo} and {hi}", "", {}
            clean[k] = ival
        elif k == "condition_mode":
            cval = str(v).strip().lower()
            if cval not in ("or", "and"):
                return False, "failover_params.condition_mode must be 'or' or 'and'", "", {}
            clean[k] = cval
        elif k in ("require_better_backup", "flush_on_threshold_breach"):
            if isinstance(v, bool):
                clean[k] = v
            elif isinstance(v, str) and v.strip().lower() in ("true", "false", "1", "0"):
                clean[k] = v.strip().lower() in ("true", "1")
            else:
                return False, f"failover_params.{k} must be boolean", "", {}

    if policy == "threshold":
        eff_loss = clean.get("max_loss_pct", DEFAULT_FAILOVER_PARAMS["max_loss_pct"])
        eff_lat = clean.get("max_latency_ms", DEFAULT_FAILOVER_PARAMS["max_latency_ms"])
        if float(eff_loss or 0) <= 0 and int(eff_lat or 0) <= 0:
            return False, "Threshold policy requires max_loss_pct > 0 or max_latency_ms > 0", "", {}

    return True, "", policy, clean


def normalize_failover_policy_and_params(
    raw_policy: Any,
    raw_params: Any = None,
    allow_inherit: bool = True,
) -> Tuple[str, Dict[str, Any]]:
    """Self-healing normalizer for config migrations and runtime lookups (never raises)."""
    pol = str(raw_policy or "").strip().lower()
    if not pol or pol == "inherit":
        pol = "inherit" if allow_inherit else "balanced"
    elif pol not in VALID_FAILOVER_POLICIES:
        pol = "inherit" if allow_inherit else "balanced"

    src = raw_params if isinstance(raw_params, dict) else {}
    out: Dict[str, Any] = {}
    for k, default_v in DEFAULT_FAILOVER_PARAMS.items():
        if k not in src or src[k] is None or src[k] == "":
            continue
        v = src[k]
        try:
            if k == "max_loss_pct":
                if not isinstance(v, bool):
                    fv = round(float(v), 1)
                    if math.isfinite(fv):
                        out[k] = 0.0 if fv <= 0.0 else max(1.0, min(fv, 99.0))
            elif k in _INT_PARAM_BOUNDS:
                lo, hi, allow_zero = _INT_PARAM_BOUNDS[k]
                if not isinstance(v, bool) and not (isinstance(v, float) and not math.isfinite(v)):
                    iv = int(v)
                    out[k] = 0 if (allow_zero and iv <= 0) else max(lo, min(iv, hi))
            elif k == "condition_mode":
                cv = str(v).strip().lower()
                out[k] = cv if cv in ("or", "and") else default_v
            elif k in ("require_better_backup", "flush_on_threshold_breach"):
                if isinstance(v, bool):
                    out[k] = v
                elif isinstance(v, str):
                    out[k] = v.strip().lower() in ("true", "1", "yes")
        except (ValueError, TypeError, OverflowError):
            continue

    if pol == "threshold":
        eff_loss = out.get("max_loss_pct", DEFAULT_FAILOVER_PARAMS["max_loss_pct"])
        eff_lat = out.get("max_latency_ms", DEFAULT_FAILOVER_PARAMS["max_latency_ms"])
        if float(eff_loss or 0) <= 0 and int(eff_lat or 0) <= 0:
            out["max_loss_pct"] = DEFAULT_FAILOVER_PARAMS["max_loss_pct"]

    return pol, out


def resolve_rule_policy(
    rule_or_state: Optional[Dict[str, Any]],
    config: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Resolves the effective failover policy and merged parameters for a rule (or rule_state).
    Returns {"policy": str, "source": "global"|"custom", "params": dict}.
    """
    cfg = config if isinstance(config, dict) else {}
    rs = rule_or_state if isinstance(rule_or_state, dict) else {}

    global_pol, global_params = normalize_failover_policy_and_params(
        cfg.get("default_failover_policy"),
        cfg.get("default_failover_params"),
        allow_inherit=False,
    )
    rule_pol, rule_params = normalize_failover_policy_and_params(
        rs.get("failover_policy"),
        rs.get("failover_params"),
        allow_inherit=True,
    )

    if rule_pol == "inherit":
        eff_pol = global_pol
        source = "global"
    else:
        eff_pol = rule_pol
        source = "custom"

    merged = dict(DEFAULT_FAILOVER_PARAMS)
    merged.update(global_params)
    merged.update(rule_params)
    if eff_pol == "threshold" and float(merged.get("max_loss_pct") or 0) <= 0 and int(merged.get("max_latency_ms") or 0) <= 0:
        merged["max_loss_pct"] = DEFAULT_FAILOVER_PARAMS["max_loss_pct"]

    return {
        "policy": eff_pol,
        "source": source,
        "params": merged,
    }


def summarize_cycle(parsed_ping: Dict[str, Any], timestamp: Optional[float] = None) -> List[Any]:
    """
    Summarizes a single probe cycle into a compact list format:
    [timestamp, packets_sent, packets_received, avg_latency_ms, jitter_ms]
    """
    ts = timestamp if timestamp is not None else time.time()
    sent = int(parsed_ping.get("packets_sent", 10))
    if "packets_received" in parsed_ping:
        recv = int(parsed_ping["packets_received"])
    else:
        loss = float(parsed_ping.get("packet_loss", 0.0 if parsed_ping.get("healthy") else 100.0))
        recv = max(0, round(sent * (1.0 - (loss / 100.0))))
    lat = parsed_ping.get("latency_ms")
    avg_lat = float(lat) if lat is not None else None
    jit = parsed_ping.get("jitter_ms")
    jitter = float(jit) if jit is not None else 0.0
    return [ts, sent, recv, avg_lat, jitter]


def aggregate_window(samples: List[List[Any]], window_seconds: float, now: Optional[float] = None) -> Dict[str, Any]:
    """
    Aggregates historical cycle samples within window_seconds.
    Calculates composite packet loss, sample-weighted latency, and root-mean-square jitter.
    """
    curr_time = now if now is not None else time.time()
    valid_samples = [s for s in (samples or []) if len(s) >= 5 and (curr_time - float(s[0])) <= window_seconds]

    if not valid_samples:
        # Fallback to most recent valid sample if available and within extended window tolerance (e.g. probe interval jitter)
        all_valid = [s for s in (samples or []) if len(s) >= 5]
        if all_valid and (curr_time - float(all_valid[-1][0])) <= max(window_seconds * 1.5, window_seconds + 30.0):
            valid_samples = [all_valid[-1]]
        else:
            return {
                "samples_count": 0,
                "packets_sent": 0,
                "packets_received": 0,
                "packet_loss": 100.0,
                "avg_latency_ms": None,
                "jitter_ms": 0.0,
                "fill_ratio": 0.0,
                "span_seconds": 0.0
            }

    total_sent = sum(int(s[1]) for s in valid_samples)
    total_recv = sum(int(s[2]) for s in valid_samples)
    loss_pct = round(((total_sent - total_recv) / total_sent) * 100.0, 1) if total_sent > 0 else 100.0

    # Weighted latency across received packets
    lat_samples = [s for s in valid_samples if s[3] is not None and int(s[2]) > 0]
    if lat_samples and total_recv > 0:
        weighted_lat = sum(float(s[3]) * int(s[2]) for s in lat_samples) / sum(int(s[2]) for s in lat_samples)
        avg_lat = round(weighted_lat, 1)
    else:
        avg_lat = None

    # Jitter calculation: RMS of within-cycle mdev + standard deviation across cycles
    if lat_samples:
        # 1. Within-cycle jitter (mean of squares)
        mdev_sq_sum = sum((float(s[4]) ** 2) * int(s[2]) for s in lat_samples)
        mdev_rms = math.sqrt(mdev_sq_sum / sum(int(s[2]) for s in lat_samples))

        # 2. Between-cycle variance
        mean_l = avg_lat or 0.0
        var_between = sum(int(s[2]) * ((float(s[3]) - mean_l) ** 2) for s in lat_samples) / sum(int(s[2]) for s in lat_samples)
        std_between = math.sqrt(max(0.0, var_between))

        combined_jitter = round(math.sqrt((mdev_rms ** 2) + (std_between ** 2)), 1)
    else:
        combined_jitter = 0.0

    earliest = min(float(s[0]) for s in valid_samples)
    span = max(0.0, curr_time - earliest)
    fill_ratio = round(min(1.0, span / max(1.0, window_seconds)), 2)

    return {
        "samples_count": len(valid_samples),
        "packets_sent": total_sent,
        "packets_received": total_recv,
        "packet_loss": loss_pct,
        "avg_latency_ms": avg_lat,
        "jitter_ms": combined_jitter,
        "fill_ratio": fill_ratio,
        "span_seconds": round(span, 1)
    }


def compute_score(
    avg_lat: Optional[float],
    jitter: Optional[float],
    loss_pct: float,
    loss_weight: float = 20.0,
    jitter_weight: float = 2.0,
    priority_bias: float = 0.0
) -> float:
    """
    Computes route quality score:
    Score = Latency + (2 * Jitter) + (20 * Loss%) - PriorityBias
    Lower score is strictly better.
    """
    lat = avg_lat if avg_lat is not None else 1000.0
    jit = jitter if jitter is not None else 0.0
    loss = max(0.0, min(100.0, float(loss_pct)))
    score = lat + (jit * float(jitter_weight)) + (loss * float(loss_weight)) - float(priority_bias)
    return round(max(0.0, score), 1)


def classify_status(
    short_loss: float,
    long_loss: float,
    last_cycle_loss: float,
    burst_confirmed_dead: bool,
    route_invalid: bool,
    max_acceptable_loss: float = 25.0,
    critical_loss: float = 30.0,
    lossy_cycles: Optional[int] = None,
    return_reason: bool = False
) -> Union[str, Tuple[str, str]]:
    """
    Determines route health classification:
    - 'failed': Target unreachable / route invalid / 100% loss confirmed by burst.
    - 'critical': Severe sustained packet loss (>= critical_loss over short window).
    - 'degraded': Noticeable packet loss (>= max_acceptable_loss / 2 or long-term loss >= 5%).
    - 'healthy': Clean operational health.

    When return_reason=True, returns (status: str, reason: str) tuple.
    """
    if route_invalid:
        status, reason = "failed", "Invalid route (leaks to WAN or missing interface)"
    elif burst_confirmed_dead:
        status, reason = "failed", "Target unreachable (100% loss confirmed by fast burst)"
    elif last_cycle_loss >= 100.0 and short_loss >= 100.0:
        status, reason = "failed", "Target host unresponsive (100% packet loss)"
    else:
        sustained = (lossy_cycles is None or lossy_cycles >= 2)
        if short_loss >= critical_loss and sustained:
            cycles_str = f" across {lossy_cycles} cycles" if lossy_cycles else ""
            status, reason = "critical", f"Critical packet loss ({short_loss:.1f}%{cycles_str})"
        elif short_loss >= min(10.0, max_acceptable_loss / 2.0) or (short_loss >= 5.0 and sustained):
            status, reason = "degraded", f"Active probe loss: {short_loss:.1f}% in rolling window"
        elif long_loss >= 5.0 and (short_loss >= 5.0 or (short_loss > 1.0 and sustained)):
            status, reason = "degraded", f"Sustained 5m packet loss: {long_loss:.1f}%"
        elif (short_loss >= 5.0 or last_cycle_loss >= 15.0) and sustained:
            status, reason = "degraded", f"Intermittent packet loss ({max(short_loss, last_cycle_loss):.1f}%)"
        elif (short_loss > 0.0 or long_loss > 0.0 or last_cycle_loss > 0.0):
            # Transient, isolated, or <5% single-packet drops remain healthy with informative note
            status, reason = "healthy", f"Clean operational health ({max(short_loss, long_loss, last_cycle_loss):.1f}% transient drop)"
        else:
            status, reason = "healthy", "Clean connectivity (0% loss)"

    if return_reason:
        return status, reason
    return status


def pick_best_now(
    dest_stats: Dict[str, Any],
    destinations: List[Dict[str, Any]],
    current_active: int = 1
) -> int:
    """
    Picks the best available route priority for immediate manual override resets.
    Filters out 'failed' and 'critical' routes, selecting lowest composite score.
    If all routes have loss, selects the enabled route with lowest packet loss.
    """
    if not destinations:
        return 1

    dests = sorted(destinations, key=lambda d: d.get("priority", 99))
    eligible: List[Tuple[float, int]] = []

    for d in dests:
        if not d.get("enabled", True):
            continue
        p = d.get("priority", 1)
        st = dest_stats.get(f"prio_{p}", {})
        status = st.get("status", "unknown")
        loss = float(st.get("packet_loss", 100.0))
        score = float(st.get("composite_score", 999.0))

        if status not in ("failed", "critical", "disabled") and loss < 100.0:
            # Healthy routes get bonus priority
            adj_score = score if status == "healthy" else score + 50.0
            is_relay = bool(d.get("is_relay", False) or st.get("is_relay", False))
            if is_relay and p > 1:
                # Penalize intermediate relay hop so it does not falsely beat a healthy direct route
                adj_score += 100.0
            eligible.append((adj_score, p))

    if eligible:
        eligible.sort(key=lambda x: x[0])
        return eligible[0][1]

    # If all routes are degraded or failed, return first enabled priority or 1
    enabled_dests = [d for d in dests if d.get("enabled", True)]
    if enabled_dests:
        return enabled_dests[0].get("priority", 1)
    return dests[0].get("priority", 1)


def _extract_metric_latency(m: Optional[Dict[str, Any]], prefer_short: bool = False) -> Optional[float]:
    """Extracts numeric latency (ms) from a destination metric dict."""
    if not isinstance(m, dict):
        return None
    keys = ("short_latency_ms", "avg_latency_ms", "latency_ms") if prefer_short else ("avg_latency_ms", "latency_ms", "short_latency_ms")
    for k in keys:
        val = m.get(k)
        if val is not None and not isinstance(val, bool):
            try:
                return float(val)
            except (ValueError, TypeError):
                continue
    return None


def _reset_streak(rule_state: Dict[str, Any]) -> None:
    rule_state["switch_candidate"] = None
    rule_state["switch_streak_start"] = 0.0


def _confirm_candidate_streak(
    rule_state: Dict[str, Any],
    cand_prio: int,
    confirm_sec: float,
    curr_time: float,
    current_active: int,
    switch_reason: str,
) -> Tuple[int, str, int]:
    """Tracks streak confirmation duration before returning switch decision."""
    if confirm_sec <= 0.0:
        _reset_streak(rule_state)
        return cand_prio, switch_reason, 0

    tracked_cand = rule_state.get("switch_candidate")
    streak_start = float(rule_state.get("switch_streak_start", 0.0))
    if tracked_cand != cand_prio or streak_start <= 0.0:
        rule_state["switch_candidate"] = cand_prio
        rule_state["switch_streak_start"] = curr_time
        return current_active, "pending", max(1, round(confirm_sec))

    elapsed = curr_time - streak_start
    if elapsed >= confirm_sec:
        _reset_streak(rule_state)
        return cand_prio, switch_reason, 0

    return current_active, "pending", max(1, round(confirm_sec - elapsed))


def _pick_emergency_candidate(
    dest_metrics: Dict[int, Dict[str, Any]],
    current_active: int,
    curr_status: str,
    curr_short_loss: float,
    allow_critical_diff: bool = True,
) -> Optional[int]:
    """Selects the best non-failed backup candidate during Tier 1 emergency or deadlock recovery."""
    is_curr_failed = (curr_status == "failed")
    is_curr_critical = (curr_status == "critical")
    best_emerg_cand = None
    best_emerg_score = 999999.0

    for p, m in dest_metrics.items():
        if p == current_active:
            continue
        cand_status = m.get("status", "unknown")
        cand_short_loss = float(m.get("short_loss", 100.0))
        if cand_status not in ("failed", "critical") and cand_short_loss < 100.0:
            score = float(m.get("short_score", 999.0))
            if cand_status == "healthy":
                score -= 50.0
            if score < best_emerg_score:
                best_emerg_score = score
                best_emerg_cand = p

    is_severe_critical = (is_curr_critical and curr_short_loss >= 60.0)
    if best_emerg_cand is None and (is_curr_failed or is_severe_critical):
        lowest_cand_loss = 100.0
        best_cand_emerg_score = 999999.0
        for p in sorted(dest_metrics.keys()):
            if p == current_active:
                continue
            m = dest_metrics[p]
            cand_loss = float(m.get("short_loss", 100.0))
            cand_status = m.get("status", "unknown")
            cand_score = float(m.get("short_score", 999.0))
            if is_severe_critical and not is_curr_failed and (curr_short_loss - cand_loss < 20.0):
                continue
            if cand_status != "failed" and (
                cand_loss < lowest_cand_loss
                or (cand_loss == lowest_cand_loss and cand_score < best_cand_emerg_score)
            ):
                lowest_cand_loss = cand_loss
                best_cand_emerg_score = cand_score
                best_emerg_cand = p

    if best_emerg_cand is not None and allow_critical_diff and is_curr_critical and not is_curr_failed:
        cand_short_loss = float(dest_metrics[best_emerg_cand].get("short_loss", 100.0))
        if curr_short_loss - cand_short_loss < 15.0:
            return None
    return best_emerg_cand


def _is_threshold_breached(
    m: Dict[str, Any],
    max_loss_pct: float,
    max_latency_ms: int,
    condition_mode: str,
) -> bool:
    """Evaluates whether a destination violates custom SLA packet-loss / latency thresholds."""
    m_loss = float(m.get("short_loss", m.get("long_loss", 100.0)))
    m_lat = _extract_metric_latency(m, prefer_short=True)
    loss_on = float(max_loss_pct or 0.0) > 0.0
    lat_on = int(max_latency_ms or 0) > 0
    loss_bad = (m_loss >= float(max_loss_pct)) if loss_on else False
    lat_bad = (m_lat is not None and m_lat >= float(max_latency_ms)) if lat_on else False

    if condition_mode == "and" and loss_on and lat_on:
        return loss_bad and lat_bad
    return loss_bad or lat_bad


def _decide_outage_only(
    rule_state: Dict[str, Any],
    dest_metrics: Dict[int, Dict[str, Any]],
    current_active: int,
    params: Dict[str, Any],
    curr_time: float,
) -> Tuple[int, str, int]:
    """
    Strict Outage-Only policy:
    - Never leaves Priority 1 unless Priority 1 is completely failed (status == 'failed').
    - When on backup (current_active > 1), escapes failed/critical backup to a cleaner backup,
      and automatically fails back to Priority 1 as soon as Priority 1 is alive (!= 'failed').
    """
    curr_m = dest_metrics.get(current_active, {})
    curr_status = curr_m.get("status", "unknown")
    curr_short_loss = float(curr_m.get("short_loss", 100.0))
    is_curr_failed = (curr_status == "failed")
    is_curr_critical = (curr_status == "critical")
    outage_confirm = float(params.get("outage_confirm_seconds", 0))
    recovery_confirm = float(params.get("recovery_confirm_seconds", 30))

    if current_active == 1:
        if not is_curr_failed:
            _reset_streak(rule_state)
            return 1, "hold", 0
        emerg = _pick_emergency_candidate(dest_metrics, 1, curr_status, curr_short_loss, allow_critical_diff=False)
        if emerg is None:
            _reset_streak(rule_state)
            return 1, "hold", 0
        return _confirm_candidate_streak(rule_state, emerg, outage_confirm, curr_time, 1, "critical")

    # Currently on a backup path (current_active > 1)
    prio1_m = dest_metrics.get(1)
    prio1_alive = bool(
        prio1_m
        and prio1_m.get("status", "unknown") != "failed"
        and float(prio1_m.get("short_loss", 100.0)) < 100.0
    )

    if is_curr_failed:
        if prio1_alive:
            _reset_streak(rule_state)
            return 1, "critical", 0
        emerg = _pick_emergency_candidate(dest_metrics, current_active, curr_status, curr_short_loss, allow_critical_diff=False)
        if emerg is not None:
            _reset_streak(rule_state)
            return emerg, "critical", 0

    if prio1_alive:
        return _confirm_candidate_streak(rule_state, 1, recovery_confirm, curr_time, current_active, "failback_recovery")

    # P1 is still dead: allow escaping a critically degraded backup (P2 -> P3)
    if is_curr_critical:
        emerg = _pick_emergency_candidate(dest_metrics, current_active, curr_status, curr_short_loss, allow_critical_diff=True)
        if emerg is not None:
            _reset_streak(rule_state)
            return emerg, "critical", 0

    _reset_streak(rule_state)
    return current_active, "hold", 0


def _decide_threshold(
    rule_state: Dict[str, Any],
    dest_metrics: Dict[int, Dict[str, Any]],
    current_active: int,
    params: Dict[str, Any],
    curr_time: float,
) -> Tuple[int, str, int]:
    """
    Custom SLA Threshold policy:
    - Hard outage ('failed') switches immediately.
    - Breaching custom max_loss_pct or/and max_latency_ms switches after breach_confirm_seconds
      without being blocked by 20% hysteresis or 10m hold, provided candidate is better.
    - Recovers to Priority 1 with safe hysteresis margin (85% latency ceiling, <=5% or half loss).
    """
    curr_m = dest_metrics.get(current_active, {})
    curr_status = curr_m.get("status", "unknown")
    curr_short_loss = float(curr_m.get("short_loss", 100.0))
    curr_short_lat = _extract_metric_latency(curr_m, prefer_short=True)

    max_loss_pct = float(params.get("max_loss_pct", 20.0) or 0.0)
    max_latency_ms = int(params.get("max_latency_ms", 200) or 0)
    cond_mode = str(params.get("condition_mode", "or")).lower()
    breach_confirm = float(params.get("breach_confirm_seconds", 30))
    recovery_confirm = float(params.get("recovery_confirm_seconds", 30))
    require_better = bool(params.get("require_better_backup", True))

    # Immediate switch on complete disconnect
    if curr_status == "failed":
        emerg = _pick_emergency_candidate(dest_metrics, current_active, curr_status, curr_short_loss, allow_critical_diff=False)
        if emerg is not None:
            _reset_streak(rule_state)
            return emerg, "critical", 0

    def _pick_better_sla_cand(exclude_prio: int) -> Optional[int]:
        clean_cands: List[Tuple[int, float, int]] = []
        fallback_cands: List[Tuple[int, float, int]] = []
        for p in sorted(dest_metrics.keys()):
            if p == exclude_prio:
                continue
            m = dest_metrics[p]
            c_stat = m.get("status", "unknown")
            c_loss = float(m.get("short_loss", 100.0))
            if c_stat == "failed" or c_loss >= 100.0:
                continue
            c_lat = _extract_metric_latency(m, prefer_short=True)
            c_score = float(m.get("short_score", 999.0))
            c_breached = _is_threshold_breached(m, max_loss_pct, max_latency_ms, cond_mode)

            if require_better:
                if c_loss > (curr_short_loss + 0.5):
                    continue
                loss_breach = (max_loss_pct > 0 and curr_short_loss >= max_loss_pct)
                lat_breach = (max_latency_ms > 0 and curr_short_lat is not None and curr_short_lat >= max_latency_ms)
                if loss_breach and not lat_breach and c_loss >= curr_short_loss:
                    continue
                if lat_breach and not loss_breach:
                    if c_lat is None or curr_short_lat is None or c_lat >= curr_short_lat:
                        continue
                if loss_breach and lat_breach:
                    if c_loss >= curr_short_loss and (c_lat is None or curr_short_lat is None or c_lat >= curr_short_lat):
                        continue

            entry = (0 if not c_breached else 1, c_score, p)
            if not c_breached:
                clean_cands.append(entry)
            else:
                fallback_cands.append(entry)

        pool = clean_cands or fallback_cands
        if not pool:
            return None
        pool.sort()
        return pool[0][2]

    curr_breached = _is_threshold_breached(curr_m, max_loss_pct, max_latency_ms, cond_mode)

    if current_active == 1:
        if not curr_breached:
            _reset_streak(rule_state)
            return 1, "hold", 0
        cand = _pick_better_sla_cand(1)
        if cand is None:
            _reset_streak(rule_state)
            return 1, "hold", 0
        return _confirm_candidate_streak(rule_state, cand, breach_confirm, curr_time, 1, "sla_breach")

    # On backup (current_active > 1): check if Priority 1 recovered with hysteresis margin
    prio1_m = dest_metrics.get(1)
    if prio1_m and prio1_m.get("status", "unknown") != "failed":
        p1_loss = float(prio1_m.get("short_loss", 100.0))
        p1_lat = _extract_metric_latency(prio1_m, prefer_short=True)
        rec_loss_ceil = min(5.0, max(1.0, max_loss_pct * 0.5)) if max_loss_pct > 0 else 5.0
        rec_lat_ceil = (max_latency_ms * 0.85) if max_latency_ms > 0 else None

        p1_loss_ok = (p1_loss <= rec_loss_ceil)
        p1_lat_ok = True if rec_lat_ceil is None else (p1_lat is not None and p1_lat <= rec_lat_ceil)

        if p1_loss_ok and p1_lat_ok:
            if curr_breached and curr_short_loss > p1_loss:
                _reset_streak(rule_state)
                return 1, "failback_degraded", 0
            return _confirm_candidate_streak(rule_state, 1, recovery_confirm, curr_time, current_active, "failback_recovery")

        # If current backup itself breached SLA while P1 isn't breaching, failback to P1
        # Allow minor background noise (<=2% loss) on P1 when P1 is strictly below SLA thresholds
        if curr_breached and not _is_threshold_breached(prio1_m, max_loss_pct, max_latency_ms, cond_mode):
            if p1_loss <= max(curr_short_loss + 0.5, 2.0):
                return _confirm_candidate_streak(rule_state, 1, min(breach_confirm, 15.0), curr_time, current_active, "failback_recovery")

    if curr_breached:
        cand = _pick_better_sla_cand(current_active)
        if cand is not None:
            return _confirm_candidate_streak(rule_state, cand, breach_confirm, curr_time, current_active, "sla_breach")

    _reset_streak(rule_state)
    return current_active, "hold", 0


def _decide_sticky_primary(
    rule_state: Dict[str, Any],
    dest_metrics: Dict[int, Dict[str, Any]],
    current_active: int,
    config: Dict[str, Any],
    params: Dict[str, Any],
    curr_time: float,
) -> Tuple[int, str, int]:
    """
    Primary-First Clean policy:
    - Keeps Priority 1 regardless of latency as long as Priority 1 is clean (loss < 10% and not critical/failed).
    - Fails back to Priority 1 immediately once Priority 1 is healthy/clean (<= 1% loss), ignoring latency ceiling.
    """
    curr_m = dest_metrics.get(current_active, {})
    curr_status = curr_m.get("status", "unknown")
    curr_short_loss = float(curr_m.get("short_loss", 100.0))

    if curr_status in ("failed", "critical"):
        emerg = _pick_emergency_candidate(dest_metrics, current_active, curr_status, curr_short_loss)
        if emerg is not None:
            _reset_streak(rule_state)
            return emerg, "critical", 0

    if current_active == 1:
        if curr_short_loss >= 10.0:
            clean_cands = [
                (float(m.get("short_score", 999.0)), p)
                for p, m in dest_metrics.items()
                if p != 1 and m.get("status", "unknown") not in ("failed", "critical")
                and float(m.get("short_loss", 100.0)) <= 1.0
            ]
            if clean_cands:
                clean_cands.sort()
                confirm = min(float(config.get("switch_confirm_seconds", 120)), 30.0)
                return _confirm_candidate_streak(rule_state, clean_cands[0][1], confirm, curr_time, 1, "planned")
        _reset_streak(rule_state)
        return 1, "hold", 0

    # On backup: immediate failback when P1 is clean
    prio1_m = dest_metrics.get(1)
    if prio1_m and prio1_m.get("status", "unknown") not in ("failed", "critical"):
        p1_loss = float(prio1_m.get("short_loss", 100.0))
        if p1_loss <= 1.0:
            _reset_streak(rule_state)
            reason = "failback_degraded" if curr_short_loss > 0.0 else "failback_recovery"
            return 1, reason, 0
        if curr_short_loss >= 5.0 and p1_loss < curr_short_loss:
            _reset_streak(rule_state)
            return 1, "failback_degraded", 0

    if curr_short_loss >= 5.0:
        for hp in range(2, current_active):
            hm = dest_metrics.get(hp)
            if hm and hm.get("status", "unknown") not in ("failed", "critical"):
                if float(hm.get("short_loss", 100.0)) < curr_short_loss and float(hm.get("short_loss", 100.0)) <= 5.0:
                    _reset_streak(rule_state)
                    return hp, "failback_degraded", 0

    _reset_streak(rule_state)
    return current_active, "hold", 0


def _decide_zero_loss(
    rule_state: Dict[str, Any],
    dest_metrics: Dict[int, Dict[str, Any]],
    current_active: int,
    params: Dict[str, Any],
    curr_time: float,
) -> Tuple[int, str, int]:
    """
    Loss-Sensitive policy:
    - Tolerates high latency (up to >= 350ms), but switches rapidly when packet loss >= 10%
      and a significantly cleaner path (<= 2% loss, >= 5% lower) is available.
    """
    curr_m = dest_metrics.get(current_active, {})
    curr_status = curr_m.get("status", "unknown")
    curr_short_loss = float(curr_m.get("short_loss", 100.0))
    curr_long_loss = float(curr_m.get("long_loss", 100.0))

    if curr_status in ("failed", "critical"):
        emerg = _pick_emergency_candidate(dest_metrics, current_active, curr_status, curr_short_loss)
        if emerg is not None:
            _reset_streak(rule_state)
            return emerg, "critical", 0

    if curr_short_loss >= 10.0:
        cleaner = [
            (float(m.get("short_loss", 100.0)), float(m.get("short_score", 999.0)), p)
            for p, m in dest_metrics.items()
            if p != current_active
            and m.get("status", "unknown") not in ("failed", "critical")
            and float(m.get("short_loss", 100.0)) <= 2.0
            and (curr_short_loss - float(m.get("short_loss", 100.0))) >= 5.0
        ]
        if cleaner:
            cleaner.sort()
            raw_explicit = (rule_state.get("failover_params") or {}).get("breach_confirm_seconds") if isinstance(rule_state.get("failover_params"), dict) else None
            confirm = float(raw_explicit) if raw_explicit is not None else min(float(params.get("breach_confirm_seconds", 30)), 15.0)
            return _confirm_candidate_streak(rule_state, cleaner[0][2], confirm, curr_time, current_active, "sla_breach")

    if current_active > 1:
        prio1_m = dest_metrics.get(1)
        if prio1_m and prio1_m.get("status", "unknown") not in ("failed", "critical"):
            p1_short = float(prio1_m.get("short_loss", 100.0))
            p1_long = float(prio1_m.get("long_loss", 100.0))
            if p1_short <= 1.0 and p1_long <= 2.0:
                if curr_short_loss >= 5.0 or curr_long_loss >= 5.0:
                    _reset_streak(rule_state)
                    return 1, "failback_degraded", 0
                rec_confirm = float(params.get("recovery_confirm_seconds", 30))
                return _confirm_candidate_streak(rule_state, 1, rec_confirm, curr_time, current_active, "failback_recovery")

    _reset_streak(rule_state)
    return current_active, "hold", 0


def decide_route(
    rule_state: Dict[str, Any],
    dest_metrics: Dict[int, Dict[str, Any]],
    current_active: int,
    config: Dict[str, Any],
    now: Optional[float] = None
) -> Tuple[int, str, int]:
    """
    Master route decision engine supporting per-rule & global failover policies:
    - 'balanced': Default two-tier conservative quality engine (P1 stickiness, 10m hold, 20% hysteresis)
    - 'outage_only': Switch off P1 ONLY on complete outage ('failed'), auto-failback on P1 recovery
    - 'threshold': Custom SLA max_loss_pct / max_latency_ms (OR/AND) with recovery hysteresis
    - 'sticky_primary': Primary-first clean link; ignores latency, instant failback when P1 is clean
    - 'best_quality': Aggressive low-latency/jitter switching without P1 latency lock
    - 'zero_loss': High latency tolerance, aggressive switch on >=10% packet loss

    Returns:
    (target_priority: int, reason: str, switch_pending_seconds: int)
    reason values: 'hold', 'critical', 'planned', 'sla_breach', 'failback_degraded', 'failback_recovery', 'warmup', 'pending'
    """
    curr_time = now if now is not None else time.time()
    resolved = resolve_rule_policy(rule_state, config)
    policy = resolved["policy"]
    policy_params = resolved["params"]

    if policy == "outage_only":
        return _decide_outage_only(rule_state, dest_metrics, current_active, policy_params, curr_time)
    if policy == "threshold":
        return _decide_threshold(rule_state, dest_metrics, current_active, policy_params, curr_time)
    if policy == "sticky_primary":
        return _decide_sticky_primary(rule_state, dest_metrics, current_active, config, policy_params, curr_time)
    if policy == "zero_loss":
        return _decide_zero_loss(rule_state, dest_metrics, current_active, policy_params, curr_time)

    is_best_quality = (policy == "best_quality")
    last_switch = float(rule_state.get("last_switch_time", 0.0))
    time_since_switch = max(0.0, curr_time - last_switch)

    min_hold = float(config.get("min_hold_seconds", 600))
    cooldown = float(config.get("cooldown_seconds", 60))
    hysteresis_pct = float(config.get("hysteresis_percent", 20))
    confirm_sec = float(config.get("switch_confirm_seconds", 120))
    if is_best_quality:
        min_hold = min(min_hold, 120.0)
        hysteresis_pct = min(hysteresis_pct, 10.0)
        confirm_sec = min(confirm_sec, 45.0)
    try:
        prio1_max_lat = float(rule_state.get("max_primary_latency_ms") or config.get("max_primary_latency_ms", 150.0))
        if prio1_max_lat <= 0:
            prio1_max_lat = 150.0
    except (ValueError, TypeError):
        prio1_max_lat = 150.0
    is_flapping = bool(rule_state.get("is_flapping", False))

    if is_flapping:
        min_hold = min(3600.0, min_hold * 2.0)
        cooldown = min(600.0, cooldown * 2.0)

    # 1. Inspect Current Active Route State
    curr_m = dest_metrics.get(current_active, {})
    curr_status = curr_m.get("status", "unknown")
    curr_short_loss = float(curr_m.get("short_loss", 100.0))
    curr_long_score = float(curr_m.get("long_score", 999.0))
    curr_long_loss = float(curr_m.get("long_loss", 100.0))

    is_curr_failed = (curr_status == "failed")
    is_curr_critical = (curr_status == "critical")

    # ── Tier 1: Emergency / Critical Outage Bypass ──
    if is_curr_failed or is_curr_critical:
        best_emerg_cand = _pick_emergency_candidate(dest_metrics, current_active, curr_status, curr_short_loss)
        if best_emerg_cand is not None:
            return best_emerg_cand, "critical", 0

    # Scenario 2: Degraded Backup Escape (Immediate Failback to viable higher priority)
    # If active route is a backup (current_active > 1) and suffers packet loss (degraded/loss >= 5%)
    # while Priority 1 (or any higher priority) is viable or cleaner:
    # Immediately failback bypassing hold-down guards!
    prio1_m = dest_metrics.get(1, {})
    prio1_status = prio1_m.get("status", "unknown")
    prio1_short_loss = float(prio1_m.get("short_loss", prio1_m.get("long_loss", 100.0)))
    prio1_long_loss = float(prio1_m.get("long_loss", 100.0))
    prio1_lat = prio1_m.get("avg_latency_ms")
    if prio1_lat is None:
        prio1_lat = prio1_m.get("latency_ms")
    prio1_lat_val = float(prio1_lat) if prio1_lat is not None else float(prio1_m.get("short_score", 999.0))

    # Priority 1 is viable for failback if it is not failed/critical, has low loss (<=5%),
    # latency <= ceiling, and is clean (<= 1%) or strictly cleaner than current backup.
    prio1_is_viable = (
        prio1_status not in ("failed", "critical")
        and prio1_short_loss <= 5.0
        and prio1_lat_val <= prio1_max_lat
        and (prio1_short_loss <= 1.0 or prio1_short_loss < curr_short_loss)
    )

    backup_has_loss = False
    if current_active > 1:
        backup_has_loss = (
            curr_status in ("failed", "critical", "degraded")
            or curr_short_loss > 0.0
            or curr_long_loss > 0.0
        )
        # Check higher priorities in ascending order (1, 2, ... current_active - 1)
        for higher_p in range(1, current_active):
            hp_m = dest_metrics.get(higher_p)
            if not hp_m:
                continue
            hp_status = hp_m.get("status", "unknown")
            hp_short_loss = float(hp_m.get("short_loss", hp_m.get("long_loss", 100.0)))
            hp_lat = hp_m.get("avg_latency_ms")
            if hp_lat is None:
                hp_lat = hp_m.get("latency_ms")
            hp_lat_val = float(hp_lat) if hp_lat is not None else float(hp_m.get("short_score", 999.0))
            if higher_p == 1:
                # Priority 1 is the Primary Anchor (direct path). Viable if loss <= 5%, latency <= ceiling,
                # and Priority 1 is clean (<= 1%) or strictly cleaner than current backup.
                hp_strictly_better = (
                    hp_status not in ("failed", "critical")
                    and hp_lat_val <= prio1_max_lat
                    and (hp_short_loss <= 1.0 or hp_short_loss < curr_short_loss)
                )
                if backup_has_loss and (prio1_is_viable or hp_strictly_better):
                    return 1, "failback_degraded", 0
            else:
                # Higher backup paths (e.g. P2 when active is P3):
                # Must be strictly cleaner than current backup to avoid jumping to another lossy backup!
                # Backup paths naturally have higher latency than P1; do not gate by prio1_max_lat.
                hp_strictly_better = (
                    hp_status not in ("failed", "critical")
                    and hp_short_loss < curr_short_loss
                    and hp_short_loss <= 5.0
                )
                if backup_has_loss and hp_strictly_better:
                    return higher_p, "failback_degraded", 0

    # ── Tier 2: Conservative Quality Switching ──
    # Check hold-down guards
    in_post_crit_cooldown = (time_since_switch < cooldown and rule_state.get("last_switch_reason") in ("critical", "failback_degraded"))
    in_min_hold = (time_since_switch < min_hold)

    curr_is_relay = bool(curr_m.get("is_relay", False))
    # When on a backup route, NEVER lock traffic to the backup if Priority 1 is viable
    # or if the current backup route has packet loss / is degraded or is an intermediate relay!
    if current_active > 1 and ((not is_best_quality and prio1_is_viable) or backup_has_loss or curr_is_relay or curr_short_loss >= 5.0 or curr_long_loss >= 5.0):
        in_min_hold = False

    # NEVER lock traffic in min_hold if the currently active route suffers packet loss
    # and a cleaner candidate route is available!
    curr_effective_loss = max(curr_short_loss, curr_long_loss)
    curr_has_loss = (
        curr_status in ("failed", "critical", "degraded")
        or curr_effective_loss >= 5.0
    )
    if curr_has_loss:
        for p, m in dest_metrics.items():
            if p == current_active:
                continue
            cand_loss = float(m.get("long_loss", m.get("short_loss", 100.0)))
            cand_status = m.get("status", "unknown")
            if cand_status not in ("failed", "critical") and cand_loss < (curr_effective_loss - 2.0):
                in_min_hold = False
                break

    if in_post_crit_cooldown or in_min_hold:
        # Hold route to prevent flapping
        rule_state["switch_candidate"] = None
        rule_state["switch_streak_start"] = 0.0
        return current_active, "hold", 0

    # Minimum window warm-up check: need at least 60% fill ratio (30% for best_quality) unless test mode
    is_test_mode = (min_hold == 0.0 and confirm_sec == 0.0)
    min_fill = 0.30 if is_best_quality else 0.60
    curr_fill = float(curr_m.get("fill_ratio", 0.0))
    if not is_test_mode and curr_fill < min_fill and not (current_active > 1 and curr_is_relay and prio1_is_viable) and not curr_has_loss:
        rule_state["switch_candidate"] = None
        rule_state["switch_streak_start"] = 0.0
        return current_active, "warmup", 0

    # Evaluate all candidate alternatives on 5-minute aggregated quality
    best_cand = None
    best_cand_score = curr_long_score

    # Check Priority 1 failback when active route is an intermediate relay
    if current_active > 1 and prio1_is_viable and curr_is_relay:
        best_cand = 1
        best_cand_score = prio1_lat_val
    else:
        for p, m in dest_metrics.items():
            if p == current_active:
                continue
            cand_status = m.get("status", "unknown")
            if cand_status in ("failed", "critical"):
                continue

            cand_fill = float(m.get("fill_ratio", 0.0))
            if not is_test_mode and cand_fill < min_fill and not curr_has_loss:
                continue

            cand_loss = float(m.get("long_loss", 100.0))
            # Never trade lower latency for higher packet loss!
            if cand_loss > (curr_effective_loss + 0.5):
                continue

            cand_is_relay = bool(m.get("is_relay", False))
            # Intermediate Relay (Mid-Server) Ping Rule:
            # Mid-server ping is only hop-1 (fake low ping). It must NEVER beat a healthy
            # direct route based on latency! Only eligible if current route has packet loss or latency > 150ms.
            if cand_is_relay and current_active == 1:
                curr_lat = curr_m.get("avg_latency_ms")
                if curr_lat is None:
                    curr_lat = curr_m.get("latency_ms")
                curr_lat_val = float(curr_lat) if curr_lat is not None else float(curr_m.get("long_score", 0.0))
                if not curr_has_loss and curr_lat_val <= prio1_max_lat:
                    continue

            # ── Primary Route (Priority 1) Stickiness Rule (disabled in best_quality) ──
            if current_active == 1 and p > 1 and not is_best_quality:
                curr_lat = curr_m.get("avg_latency_ms")
                if curr_lat is None:
                    curr_lat = curr_m.get("latency_ms")
                curr_lat_val = float(curr_lat) if curr_lat is not None else float(curr_m.get("long_score", 0.0))
                loss_is_worse = (curr_effective_loss >= 5.0 and (curr_effective_loss > cand_loss + 2.0))
                latency_exceeded = (curr_lat_val > prio1_max_lat)

                if not loss_is_worse and not latency_exceeded:
                    # Priority 1 is healthy and <= 150ms with clean loss; keep Priority 1 active!
                    continue

            cand_score = float(m.get("long_score", 999.0))
            if cand_is_relay and p > 1:
                # Neutralize fake low hop-1 ping for mid-servers
                cand_score += 100.0

            # Hysteresis requirement: candidate must beat current score by at least hysteresis_percent% AND >= 15 points (or 10 in test/best_quality mode)
            min_adv = 10.0 if (is_test_mode or is_best_quality) else 15.0
            required_advantage = max(min_adv, curr_long_score * (hysteresis_pct / 100.0))
            if (curr_long_score - cand_score) >= required_advantage:
                if cand_score < best_cand_score:
                    best_cand_score = cand_score
                    best_cand = p

    # Anti-Reset Guard (LOGIC-02):
    # If tracked_cand is already undergoing streak confirmation and is still a valid candidate
    # that beats current_active, do NOT abort/reset streak just because another backup fluctuated by 1ms!
    tracked_cand = rule_state.get("switch_candidate")
    streak_start = float(rule_state.get("switch_streak_start", 0.0))

    if tracked_cand is not None and tracked_cand in dest_metrics and tracked_cand != current_active:
        tc_m = dest_metrics[tracked_cand]
        tc_status = tc_m.get("status", "unknown")
        tc_loss = float(tc_m.get("long_loss", 100.0))
        tc_is_relay = bool(tc_m.get("is_relay", False))

        # Check relay eligibility: if tracked_cand is a relay and current_active is 1,
        # but Priority 1 is healthy (no loss, lat <= 150), relay cannot be tracked
        tc_relay_eligible = True
        if tc_is_relay and current_active == 1:
            curr_lat = curr_m.get("avg_latency_ms")
            if curr_lat is None:
                curr_lat = curr_m.get("latency_ms")
            curr_lat_val = float(curr_lat) if curr_lat is not None else float(curr_m.get("long_score", 0.0))
            if not curr_has_loss and curr_lat_val <= prio1_max_lat:
                tc_relay_eligible = False

        if tc_relay_eligible and tc_status not in ("failed", "critical") and tc_loss <= (curr_effective_loss + 0.5):
            tc_score = float(tc_m.get("long_score", 999.0))
            if tc_is_relay and tracked_cand > 1:
                tc_score += 100.0
            min_adv = 10.0 if (is_test_mode or is_best_quality) else 15.0
            req_adv = max(min_adv, curr_long_score * (hysteresis_pct / 100.0))
            if (curr_long_score - tc_score) >= req_adv:
                # Tracked candidate is still valid and superior! Keep tracking it to prevent reset trap!
                best_cand = tracked_cand

    if best_cand is None:
        rule_state["switch_candidate"] = None
        rule_state["switch_streak_start"] = 0.0
        return current_active, "hold", 0

    if confirm_sec == 0.0:
        rule_state["switch_candidate"] = None
        rule_state["switch_streak_start"] = 0.0
        return best_cand, "planned", 0

    # Sustained advantage streak confirmation
    if tracked_cand != best_cand or streak_start <= 0.0:
        rule_state["switch_candidate"] = best_cand
        rule_state["switch_streak_start"] = curr_time
        remaining = int(confirm_sec)
        return current_active, "pending", remaining

    elapsed_streak = curr_time - streak_start
    if elapsed_streak >= confirm_sec:
        # Candidate has maintained superiority for full confirmation duration!
        rule_state["switch_candidate"] = None
        rule_state["switch_streak_start"] = 0.0
        return best_cand, "planned", 0

    remaining = max(1, round(confirm_sec - elapsed_streak))
    return current_active, "pending", remaining

