// ============================================================================
// XForwarder Web UI - Multi-Mode Failover Policy Registry, Descriptions & UI
// ============================================================================

import { API_BASE } from "./api.js";
import { escapeHtml, showToast, askConfirm } from "./utils.js";
import { currentRules } from "./state.js";
import { t, getCurrentLang } from "./i18n.js";

export const POLICY_IDS = [
    "balanced",
    "outage_only",
    "threshold",
    "sticky_primary",
    "best_quality",
    "zero_loss"
];

export const DEFAULT_FAILOVER_PARAMS = {
    max_loss_pct: 20,
    max_latency_ms: 200,
    condition_mode: "or",
    breach_confirm_seconds: 30,
    recovery_confirm_seconds: 30,
    outage_confirm_seconds: 0,
    require_better_backup: true,
    flush_on_threshold_breach: false
};

let _globalConfigCache = {
    default_failover_policy: "balanced",
    default_failover_params: { ...DEFAULT_FAILOVER_PARAMS },
    max_primary_latency_ms: 150,
    critical_loss_percent: 30,
    min_hold_seconds: 600,
    switch_confirm_seconds: 120,
    hysteresis_percent: 20,
    dsr_ct_sync_enabled: false,
    dsr_ct_sync_idle_seconds: 180,
    default_dsr_exit_engine: "haproxy"
};

export function setGlobalFailoverConfigCache(cfg) {
    if (!cfg || typeof cfg !== "object") return;
    _globalConfigCache = {
        default_failover_policy: cfg.default_failover_policy || "balanced",
        default_failover_params: {
            ...DEFAULT_FAILOVER_PARAMS,
            ...(cfg.default_failover_params && typeof cfg.default_failover_params === "object" ? cfg.default_failover_params : {})
        },
        max_primary_latency_ms: cfg.max_primary_latency_ms ?? 150,
        critical_loss_percent: cfg.critical_loss_percent ?? 30,
        min_hold_seconds: cfg.min_hold_seconds ?? 600,
        switch_confirm_seconds: cfg.switch_confirm_seconds ?? 120,
        hysteresis_percent: cfg.hysteresis_percent ?? 20,
        dsr_ct_sync_enabled: Boolean(cfg.dsr_ct_sync_enabled === true),
        dsr_ct_sync_idle_seconds: cfg.dsr_ct_sync_idle_seconds ?? 180,
        default_dsr_exit_engine: (String(cfg.default_dsr_exit_engine || "haproxy").toLowerCase() === "kernel_tc") ? "kernel_tc" : "haproxy"
    };
}

export function getGlobalFailoverConfigCache() {
    return _globalConfigCache;
}

const POLICY_META = {
    inherit: {
        id: "inherit",
        labelKey: "policy.inherit_label",
        labelFallback: "Inherit Global Default",
        shortKey: "policy.inherit_short",
        shortFallback: "Global",
        descKey: "policy.inherit_desc",
        descFallback: "Automatically follows the server-wide default policy configured in Settings.",
        bestForKey: "policy.inherit_best",
        bestForFallback: "Recommended when you want one central policy for most ports."
    },
    balanced: {
        id: "balanced",
        labelKey: "policy.balanced_label",
        labelFallback: "Smart Balanced (Default)",
        shortKey: "policy.balanced_short",
        shortFallback: "Balanced",
        descKey: "policy.balanced_desc",
        descFallback: "Two-tier engine: switches immediately on outage or >=30% sustained loss; keeps Priority #1 up to its latency ceiling and avoids flapping with 10m hold & 20% hysteresis.",
        bestForKey: "policy.balanced_best",
        bestForFallback: "General VLESS/Reality/VMess relays needing stability."
    },
    outage_only: {
        id: "outage_only",
        labelKey: "policy.outage_only_label",
        labelFallback: "Strict Outage-Only",
        shortKey: "policy.outage_only_short",
        shortFallback: "Outage Only",
        descKey: "policy.outage_only_desc",
        descFallback: "Never leaves Priority #1 unless it is 100% disconnected (full ping/TCP failure), ignoring high ping or partial loss. Automatically returns to Priority #1 once alive.",
        bestForKey: "policy.outage_only_best",
        bestForFallback: "Direct/IPv6 routes that must stay primary until complete outage."
    },
    threshold: {
        id: "threshold",
        labelKey: "policy.threshold_label",
        labelFallback: "Custom SLA Threshold",
        shortKey: "policy.threshold_short",
        shortFallback: "SLA",
        descKey: "policy.threshold_desc",
        descFallback: "Switches to a healthier backup whenever Priority #1 breaches your exact Packet Loss (%) or Ping (ms) limit, and returns with safe hysteresis once recovered.",
        bestForKey: "policy.threshold_best",
        bestForFallback: "Strict ping/loss SLA limits (e.g. Loss > 20% or Ping > 200ms)."
    },
    sticky_primary: {
        id: "sticky_primary",
        labelKey: "policy.sticky_primary_label",
        labelFallback: "Primary-First (Clean Link)",
        shortKey: "policy.sticky_primary_short",
        shortFallback: "Primary Clean",
        descKey: "policy.sticky_primary_desc",
        descFallback: "Ignores higher latency on Priority #1 and keeps it active as long as packet loss stays clean (<10%). Fails back immediately when Priority #1 has <=1% loss.",
        bestForKey: "policy.sticky_primary_best",
        bestForFallback: "High-capacity primary servers paired with metered backup tunnels."
    },
    best_quality: {
        id: "best_quality",
        labelKey: "policy.best_quality_label",
        labelFallback: "Best Quality (Low Latency)",
        shortKey: "policy.best_quality_short",
        shortFallback: "Best Ping",
        descKey: "policy.best_quality_desc",
        descFallback: "No Priority #1 lock: continuously prefers whichever clean path delivers the lowest latency and jitter, using shorter hold (2m) and faster confirmation (45s).",
        bestForKey: "policy.best_quality_best",
        bestForFallback: "Gaming, VoIP calls, or equal-cost multi-path routes."
    },
    zero_loss: {
        id: "zero_loss",
        labelKey: "policy.zero_loss_label",
        labelFallback: "Loss-Sensitive (Anti-Drop)",
        shortKey: "policy.zero_loss_short",
        shortFallback: "Zero Loss",
        descKey: "policy.zero_loss_desc",
        descFallback: "Tolerates higher ping (up to 350ms+) without switching, but rapidly moves to a clean backup if sustained packet loss reaches >=10%.",
        bestForKey: "policy.zero_loss_best",
        bestForFallback: "SSH, remote desktop, live streaming, and trading."
    }
};

export function getPolicyMeta(policyId) {
    const key = String(policyId || "balanced").toLowerCase();
    return POLICY_META[key] || POLICY_META.balanced;
}

export function getPolicyLabel(policyId) {
    const meta = getPolicyMeta(policyId);
    return t(meta.labelKey, {}, meta.labelFallback);
}

export function populatePolicySelect(selectEl, options = {}) {
    if (!selectEl) return;
    const {
        includeInherit = true,
        includeKeep = false,
        globalPolicy = _globalConfigCache.default_failover_policy || "balanced"
    } = options;
    const prev = selectEl.value;
    const opts = [];
    if (includeKeep) {
        opts.push(`<option value="__keep__">${escapeHtml(t("bulk.keep_current", {}, "— Keep Current —"))}</option>`);
    }
    if (includeInherit) {
        const gLabel = getPolicyLabel(globalPolicy);
        opts.push(`<option value="inherit">${escapeHtml(t("policy.inherit_with_name", { name: gLabel }, `Inherit Global (${gLabel})`))}</option>`);
    }
    POLICY_IDS.forEach(pid => {
        opts.push(`<option value="${pid}">${escapeHtml(getPolicyLabel(pid))}</option>`);
    });
    selectEl.innerHTML = opts.join("");
    if (prev && Array.from(selectEl.options).some(o => o.value === prev)) {
        selectEl.value = prev;
    }
}

export function renderPolicyDescriptionBox(containerEl, policyId, globalPolicy = _globalConfigCache.default_failover_policy || "balanced") {
    if (!containerEl) return;
    if (!policyId || policyId === "__keep__") {
        containerEl.style.display = "none";
        containerEl.innerHTML = "";
        return;
    }
    const isInherit = (policyId === "inherit");
    const effectiveId = isInherit ? globalPolicy : policyId;
    const meta = getPolicyMeta(effectiveId);
    const title = isInherit
        ? t("policy.inherit_banner_title", { name: getPolicyLabel(effectiveId) }, `Inherits Global: ${getPolicyLabel(effectiveId)}`)
        : t(meta.labelKey, {}, meta.labelFallback);
    const desc = t(meta.descKey, {}, meta.descFallback);
    const bestFor = t(meta.bestForKey, {}, meta.bestForFallback);

    containerEl.style.display = "block";
    containerEl.innerHTML = `
        <div class="policy-desc-head">
            <span class="policy-desc-title">${escapeHtml(title)}</span>
            <span class="policy-desc-tag">${escapeHtml(t(meta.shortKey, {}, meta.shortFallback))}</span>
        </div>
        <p class="policy-desc-body">${escapeHtml(desc)}</p>
        <div class="policy-desc-best"><strong>${escapeHtml(t("policy.best_for", {}, "Best for:"))}</strong> ${escapeHtml(bestFor)}</div>
    `;
}

export function renderPolicyParamsFields(containerEl, policyId, currentParams = {}, idPrefix = "fp", options = {}) {
    if (!containerEl) return;
    const {
        isGlobal = false,
        maxPrimaryLatencyMs = null
    } = options;

    if (!policyId || policyId === "__keep__" || policyId === "inherit") {
        containerEl.style.display = "none";
        containerEl.innerHTML = "";
        return;
    }

    const p = {
        ...DEFAULT_FAILOVER_PARAMS,
        ...(_globalConfigCache.default_failover_params || {}),
        ...(currentParams && typeof currentParams === "object" ? currentParams : {})
    };

    const pid = (name) => `${idPrefix}_${name}`;
    let html = "";

    if (policyId === "threshold") {
        html = `
            <div class="policy-params-grid">
                <div class="form-group">
                    <label for="${pid("max_loss_pct")}">${escapeHtml(t("policy.param_max_loss", {}, "Max Packet Loss (%)"))}</label>
                    <input type="number" id="${pid("max_loss_pct")}" class="form-control font-mono ltr-mono policy-param-input" min="0" max="99" step="1" value="${escapeHtml(String(p.max_loss_pct ?? 20))}" placeholder="20 (0 = off)">
                    <small class="text-muted">${escapeHtml(t("policy.param_zero_off", {}, "0 = ignore this metric"))}</small>
                </div>
                <div class="form-group">
                    <label for="${pid("max_latency_ms")}">${escapeHtml(t("policy.param_max_lat", {}, "Max Ping Latency (ms)"))}</label>
                    <input type="number" id="${pid("max_latency_ms")}" class="form-control font-mono ltr-mono policy-param-input" min="0" max="5000" step="10" value="${escapeHtml(String(p.max_latency_ms ?? 200))}" placeholder="200 (0 = off)">
                    <small class="text-muted">${escapeHtml(t("policy.param_zero_off", {}, "0 = ignore this metric"))}</small>
                </div>
                <div class="form-group">
                    <label for="${pid("condition_mode")}">${escapeHtml(t("policy.param_cond_mode", {}, "Trigger Condition"))}</label>
                    <select id="${pid("condition_mode")}" class="form-control policy-param-input">
                        <option value="or" ${p.condition_mode !== "and" ? "selected" : ""}>${escapeHtml(t("policy.cond_or", {}, "OR (Either Loss or Ping breaches)"))}</option>
                        <option value="and" ${p.condition_mode === "and" ? "selected" : ""}>${escapeHtml(t("policy.cond_and", {}, "AND (Both must breach together)"))}</option>
                    </select>
                </div>
                <div class="form-group">
                    <label for="${pid("breach_confirm_seconds")}">${escapeHtml(t("policy.param_breach_sec", {}, "Breach Confirm (sec)"))}</label>
                    <input type="number" id="${pid("breach_confirm_seconds")}" class="form-control font-mono ltr-mono policy-param-input" min="0" max="600" step="5" value="${escapeHtml(String(p.breach_confirm_seconds ?? 30))}">
                </div>
                <div class="form-group">
                    <label for="${pid("recovery_confirm_seconds")}">${escapeHtml(t("policy.param_recovery_sec", {}, "Failback Confirm (sec)"))}</label>
                    <input type="number" id="${pid("recovery_confirm_seconds")}" class="form-control font-mono ltr-mono policy-param-input" min="0" max="600" step="5" value="${escapeHtml(String(p.recovery_confirm_seconds ?? 30))}">
                </div>
            </div>
            <div class="policy-checks-row">
                <label class="policy-check-label">
                    <input type="checkbox" id="${pid("require_better_backup")}" class="policy-param-input" ${p.require_better_backup !== false ? "checked" : ""}>
                    <span>${escapeHtml(t("policy.param_require_better", {}, "Only switch if backup route is actually cleaner/faster"))}</span>
                </label>
                <label class="policy-check-label">
                    <input type="checkbox" id="${pid("flush_on_threshold_breach")}" class="policy-param-input" ${p.flush_on_threshold_breach ? "checked" : ""}>
                    <span>${escapeHtml(t("policy.param_flush_breach", {}, "Drop existing TCP connections immediately on ping breach (flush conntrack)"))}</span>
                </label>
            </div>
        `;
    } else if (policyId === "outage_only") {
        html = `
            <div class="policy-params-grid">
                <div class="form-group">
                    <label for="${pid("outage_confirm_seconds")}">${escapeHtml(t("policy.param_outage_confirm", {}, "Outage Confirm Wait (sec)"))}</label>
                    <input type="number" id="${pid("outage_confirm_seconds")}" class="form-control font-mono ltr-mono policy-param-input" min="0" max="300" step="5" value="${escapeHtml(String(p.outage_confirm_seconds ?? 0))}">
                    <small class="text-muted">${escapeHtml(t("policy.param_outage_confirm_hint", {}, "0 = instant switch once 100% dead"))}</small>
                </div>
                <div class="form-group">
                    <label for="${pid("recovery_confirm_seconds")}">${escapeHtml(t("policy.param_recovery_sec", {}, "Failback Confirm (sec)"))}</label>
                    <input type="number" id="${pid("recovery_confirm_seconds")}" class="form-control font-mono ltr-mono policy-param-input" min="0" max="600" step="5" value="${escapeHtml(String(p.recovery_confirm_seconds ?? 30))}">
                    <small class="text-muted">${escapeHtml(t("policy.param_recovery_hint", {}, "Wait before restoring Priority #1"))}</small>
                </div>
            </div>
        `;
    } else if (policyId === "zero_loss") {
        const explicitZeroConfirm = (currentParams && currentParams.breach_confirm_seconds !== undefined && currentParams.breach_confirm_seconds !== null)
            ? currentParams.breach_confirm_seconds
            : Math.min(15, Number(p.breach_confirm_seconds ?? 15));
        html = `
            <div class="policy-params-grid">
                <div class="form-group">
                    <label for="${pid("breach_confirm_seconds")}">${escapeHtml(t("policy.param_loss_confirm", {}, "Loss Confirm Wait (sec)"))}</label>
                    <input type="number" id="${pid("breach_confirm_seconds")}" class="form-control font-mono ltr-mono policy-param-input" min="0" max="60" step="5" value="${escapeHtml(String(explicitZeroConfirm))}">
                </div>
                <div class="form-group">
                    <label for="${pid("recovery_confirm_seconds")}">${escapeHtml(t("policy.param_recovery_sec", {}, "Failback Confirm (sec)"))}</label>
                    <input type="number" id="${pid("recovery_confirm_seconds")}" class="form-control font-mono ltr-mono policy-param-input" min="0" max="600" step="5" value="${escapeHtml(String(p.recovery_confirm_seconds ?? 30))}">
                </div>
            </div>
        `;
    } else if (policyId === "balanced" && !isGlobal) {
        const latVal = (maxPrimaryLatencyMs !== null && maxPrimaryLatencyMs !== undefined && maxPrimaryLatencyMs !== "")
            ? String(maxPrimaryLatencyMs)
            : "";
        html = `
            <div class="policy-params-grid">
                <div class="form-group">
                    <label for="${pid("max_primary_latency_ms")}">${escapeHtml(t("bulk.field_max_lat", {}, "Max Primary Latency (ms)"))}</label>
                    <input type="number" id="${pid("max_primary_latency_ms")}" class="form-control font-mono ltr-mono policy-param-input" min="50" max="1000" value="${escapeHtml(latVal)}" placeholder="${escapeHtml(String(_globalConfigCache.max_primary_latency_ms || 150))} (default)">
                    <small class="text-muted">${escapeHtml(t("policy.balanced_lat_hint", {}, "Optional per-port Priority #1 latency ceiling (50–1000ms)"))}</small>
                </div>
            </div>
        `;
    }

    if (!html) {
        containerEl.style.display = "none";
        containerEl.innerHTML = "";
        return;
    }
    containerEl.style.display = "block";
    containerEl.innerHTML = html;
}

export function readPolicyParamsFromContainer(containerEl, policyId, idPrefix = "fp") {
    const params = {};
    let maxPrimaryLatency = undefined;
    if (!containerEl || !policyId || policyId === "__keep__" || policyId === "inherit") {
        return { params, maxPrimaryLatency };
    }
    const getEl = (name) => containerEl.querySelector(`#${idPrefix}_${name}`);

    if (policyId === "threshold") {
        const lossEl = getEl("max_loss_pct");
        const latEl = getEl("max_latency_ms");
        const condEl = getEl("condition_mode");
        const breachEl = getEl("breach_confirm_seconds");
        const recEl = getEl("recovery_confirm_seconds");
        const betterEl = getEl("require_better_backup");
        const flushEl = getEl("flush_on_threshold_breach");
        if (lossEl) params.max_loss_pct = lossEl.value === "" ? 20 : Number(lossEl.value);
        if (latEl) params.max_latency_ms = latEl.value === "" ? 200 : parseInt(latEl.value, 10);
        if (condEl) params.condition_mode = condEl.value || "or";
        if (breachEl) params.breach_confirm_seconds = breachEl.value === "" ? 30 : parseInt(breachEl.value, 10);
        if (recEl) params.recovery_confirm_seconds = recEl.value === "" ? 30 : parseInt(recEl.value, 10);
        if (betterEl) params.require_better_backup = Boolean(betterEl.checked);
        if (flushEl) params.flush_on_threshold_breach = Boolean(flushEl.checked);
    } else if (policyId === "outage_only") {
        const outEl = getEl("outage_confirm_seconds");
        const recEl = getEl("recovery_confirm_seconds");
        if (outEl) params.outage_confirm_seconds = outEl.value === "" ? 0 : parseInt(outEl.value, 10);
        if (recEl) params.recovery_confirm_seconds = recEl.value === "" ? 30 : parseInt(recEl.value, 10);
    } else if (policyId === "zero_loss") {
        const breachEl = getEl("breach_confirm_seconds");
        const recEl = getEl("recovery_confirm_seconds");
        if (breachEl) params.breach_confirm_seconds = breachEl.value === "" ? 15 : parseInt(breachEl.value, 10);
        if (recEl) params.recovery_confirm_seconds = recEl.value === "" ? 30 : parseInt(recEl.value, 10);
    } else if (policyId === "balanced") {
        const mplEl = getEl("max_primary_latency_ms");
        if (mplEl) {
            const raw = String(mplEl.value || "").trim();
            maxPrimaryLatency = raw ? parseInt(raw, 10) : null;
        }
    }
    return { params, maxPrimaryLatency };
}

export function formatRulePolicyBadgeHtml(rule, rState) {
    const rawRulePol = String(rule.failover_policy || "inherit").toLowerCase();
    const effPol = String((rState && rState.effective_policy) || (rawRulePol === "inherit" ? (_globalConfigCache.default_failover_policy || "balanced") : rawRulePol)).toLowerCase();
    const isCustom = (rawRulePol !== "inherit" && rawRulePol !== "");
    if (effPol === "balanced" && !isCustom) {
        return "";
    }
    const meta = getPolicyMeta(effPol);
    let label = t(meta.shortKey, {}, meta.shortFallback);
    if (effPol === "threshold") {
        const merged = {
            ...DEFAULT_FAILOVER_PARAMS,
            ...(_globalConfigCache.default_failover_params || {}),
            ...(rule.failover_params || {})
        };
        const parts = [];
        if (Number(merged.max_loss_pct) > 0) parts.push(`>${merged.max_loss_pct}%`);
        if (Number(merged.max_latency_ms) > 0) parts.push(`>${merged.max_latency_ms}ms`);
        if (parts.length > 0) {
            const sep = merged.condition_mode === "and" ? " & " : " / ";
            label = `SLA ${parts.join(sep)}`;
        }
    }
    const tip = `${getPolicyLabel(effPol)} — ${t(meta.descKey, {}, meta.descFallback)}`;
    return `<span class="policy-pill ${isCustom ? "is-custom" : "is-global"} ltr-mono" title="${escapeHtml(tip)}">${escapeHtml(label)}</span>`;
}

export function renderAllPoliciesGuideHtml() {
    return POLICY_IDS.map(pid => {
        const m = getPolicyMeta(pid);
        return `
            <div class="policy-guide-item" data-policy="${pid}">
                <div class="policy-guide-head">
                    <span class="policy-guide-name">${escapeHtml(t(m.labelKey, {}, m.labelFallback))}</span>
                    <span class="policy-desc-tag">${escapeHtml(t(m.shortKey, {}, m.shortFallback))}</span>
                </div>
                <p class="policy-guide-desc">${escapeHtml(t(m.descKey, {}, m.descFallback))}</p>
            </div>
        `;
    }).join("");
}

let _globalFormDirty = false;
let _lastSyncedGuideLang = "";

export function syncGlobalFailoverSettings(cfg) {
    setGlobalFailoverConfigCache(cfg);
    const sel = document.getElementById("globalFailoverPolicy");
    const descBox = document.getElementById("globalPolicyDescBox");
    const paramsBox = document.getElementById("globalPolicyParamsBox");
    const guideBox = document.getElementById("globalPoliciesGuideGrid");
    const form = document.getElementById("globalFailoverForm");
    const curLang = getCurrentLang();

    if (guideBox && (_lastSyncedGuideLang !== curLang || !guideBox.innerHTML)) {
        guideBox.innerHTML = renderAllPoliciesGuideHtml();
        _lastSyncedGuideLang = curLang;
    }

    const userEditing = Boolean(
        _globalFormDirty
        || (form && document.activeElement && form.contains(document.activeElement))
    );
    if (userEditing) {
        return;
    }

    if (sel) {
        populatePolicySelect(sel, { includeInherit: false, includeKeep: false });
        sel.value = _globalConfigCache.default_failover_policy;
    }
    if (descBox) {
        renderPolicyDescriptionBox(descBox, _globalConfigCache.default_failover_policy, _globalConfigCache.default_failover_policy);
    }
    if (paramsBox) {
        renderPolicyParamsFields(paramsBox, _globalConfigCache.default_failover_policy, _globalConfigCache.default_failover_params, "gfp", { isGlobal: true });
    }

    const maxLatEl = document.getElementById("globalMaxPrimaryLatency");
    const critLossEl = document.getElementById("globalCriticalLossPct");
    const minHoldEl = document.getElementById("globalMinHoldSec");
    const confirmEl = document.getElementById("globalSwitchConfirmSec");
    const hystEl = document.getElementById("globalHysteresisPct");
    const dsrSyncEl = document.getElementById("globalDsrCtSyncEnabled");
    const dsrIdleEl = document.getElementById("globalDsrCtSyncIdleSec");
    const dsrExitEngEl = document.getElementById("globalDsrExitEngine");
    if (maxLatEl) maxLatEl.value = String(_globalConfigCache.max_primary_latency_ms);
    if (critLossEl) critLossEl.value = String(_globalConfigCache.critical_loss_percent);
    if (minHoldEl) minHoldEl.value = String(_globalConfigCache.min_hold_seconds);
    if (confirmEl) confirmEl.value = String(_globalConfigCache.switch_confirm_seconds);
    if (hystEl) hystEl.value = String(_globalConfigCache.hysteresis_percent);
    if (dsrSyncEl) dsrSyncEl.checked = Boolean(_globalConfigCache.dsr_ct_sync_enabled);
    if (dsrIdleEl) {
        dsrIdleEl.value = String(_globalConfigCache.dsr_ct_sync_idle_seconds);
        dsrIdleEl.disabled = !Boolean(_globalConfigCache.dsr_ct_sync_enabled);
    }
    if (dsrExitEngEl) dsrExitEngEl.value = _globalConfigCache.default_dsr_exit_engine || "haproxy";
}

export function initGlobalFailoverSettings(fetchStatusCb) {
    const sel = document.getElementById("globalFailoverPolicy");
    const descBox = document.getElementById("globalPolicyDescBox");
    const paramsBox = document.getElementById("globalPolicyParamsBox");
    const form = document.getElementById("globalFailoverForm");
    const guideBox = document.getElementById("globalPoliciesGuideGrid");

    if (sel) {
        populatePolicySelect(sel, { includeInherit: false, includeKeep: false });
        sel.addEventListener("change", () => {
            _globalFormDirty = true;
            const val = sel.value || "balanced";
            renderPolicyDescriptionBox(descBox, val, val);
            renderPolicyParamsFields(paramsBox, val, _globalConfigCache.default_failover_params, "gfp", { isGlobal: true });
        });
    }
    if (guideBox) {
        guideBox.innerHTML = renderAllPoliciesGuideHtml();
        _lastSyncedGuideLang = getCurrentLang();
    }

    if (form) {
        form.addEventListener("input", () => { _globalFormDirty = true; });
        form.addEventListener("change", () => {
            _globalFormDirty = true;
            const dsrSyncEl = document.getElementById("globalDsrCtSyncEnabled");
            const dsrIdleEl = document.getElementById("globalDsrCtSyncIdleSec");
            if (dsrSyncEl && dsrIdleEl) {
                dsrIdleEl.disabled = !dsrSyncEl.checked;
            }
        });
        form.addEventListener("submit", async (e) => {
            e.preventDefault();
            const pol = (sel && sel.value) || "balanced";
            const { params } = readPolicyParamsFromContainer(paramsBox, pol, "gfp");
            const mergedParams = { ..._globalConfigCache.default_failover_params, ...params };
            const dsrSyncChecked = Boolean(document.getElementById("globalDsrCtSyncEnabled")?.checked);
            const rawIdleVal = parseInt(document.getElementById("globalDsrCtSyncIdleSec")?.value || "180", 10);
            const safeIdleVal = Number.isFinite(rawIdleVal) ? Math.max(60, Math.min(86400, rawIdleVal)) : 180;
            const payload = {
                default_failover_policy: pol,
                default_failover_params: mergedParams,
                max_primary_latency_ms: parseInt(document.getElementById("globalMaxPrimaryLatency")?.value || "150", 10),
                critical_loss_percent: parseInt(document.getElementById("globalCriticalLossPct")?.value || "30", 10),
                min_hold_seconds: parseInt(document.getElementById("globalMinHoldSec")?.value || "600", 10),
                switch_confirm_seconds: parseInt(document.getElementById("globalSwitchConfirmSec")?.value || "120", 10),
                hysteresis_percent: parseFloat(document.getElementById("globalHysteresisPct")?.value || "20"),
                dsr_ct_sync_enabled: dsrSyncChecked,
                dsr_ct_sync_idle_seconds: safeIdleVal,
                default_dsr_exit_engine: (document.getElementById("globalDsrExitEngine")?.value || "haproxy")
            };

            const btn = document.getElementById("btnSaveGlobalFailover");
            if (btn) btn.disabled = true;
            try {
                const res = await fetch(`${API_BASE}/settings`, {
                    method: "PATCH",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload)
                });
                const data = await res.json().catch(() => ({}));
                if (res.ok && data.ok) {
                    _globalFormDirty = false;
                    syncGlobalFailoverSettings(data.settings || payload);
                    showToast(t("policy.global_saved", {}, "Global failover policy & engine settings saved!"), "success");
                    if (typeof fetchStatusCb === "function") await fetchStatusCb();
                } else {
                    showToast(data.error || t("policy.global_save_failed", {}, "Failed to save global failover settings"), "error");
                }
            } catch (err) {
                showToast("Network error: " + err.message, "error");
            } finally {
                if (btn) btn.disabled = false;
            }
        });
    }

    const btnResetAll = document.getElementById("btnResetAllRulesPolicy");
    if (btnResetAll) {
        btnResetAll.addEventListener("click", async () => {
            const allIds = (Array.isArray(currentRules) ? currentRules : []).map(r => String(r.id || `rule-${r.port}`)).filter(Boolean);
            if (allIds.length === 0) {
                showToast(t("policy.no_rules_to_reset", {}, "No port rules configured"), "warn");
                return;
            }
            const ok = await askConfirm(
                t("policy.reset_all_title", {}, "Reset All Ports to Global Policy?"),
                t("policy.reset_all_msg", { count: allIds.length, policy: getPolicyLabel(_globalConfigCache.default_failover_policy) },
                    `This will switch all ${allIds.length} port rule(s) back to "Inherit Global (${getPolicyLabel(_globalConfigCache.default_failover_policy)})".`),
                { confirmText: t("policy.reset_all_confirm", {}, "Apply to All Ports"), danger: false }
            );
            if (!ok) return;

            btnResetAll.disabled = true;
            try {
                const res = await fetch(`${API_BASE}/rules/bulk-edit`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        rule_ids: allIds,
                        match: { mode: "rule_only" },
                        dest_action: "update",
                        dest_patch: {},
                        rule_patch: { failover_policy: "inherit", failover_params: {} },
                        conflict_policy: "skip_incompatible"
                    })
                });
                const data = await res.json().catch(() => ({}));
                if (res.ok && data.ok) {
                    showToast(t("policy.reset_all_done", { count: allIds.length }, `Global policy applied to ${allIds.length} port(s)`), "success");
                    if (typeof fetchStatusCb === "function") await fetchStatusCb();
                } else {
                    showToast(data.error || "Failed to update ports", "error");
                }
            } catch (err) {
                showToast("Network error: " + err.message, "error");
            } finally {
                btnResetAll.disabled = false;
            }
        });
    }
}
