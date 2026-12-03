// ============================================================================
// XForwarder Web UI - Smart Multi-Port Bulk Edit & IP-Centric Batch Manager
// ============================================================================

import { API_BASE } from "./api.js";
import { escapeHtml, getRuleId, showToast, compareNatural, compareCategoryKeys } from "./utils.js";
import { currentRules, lastNetwork, setLastNetwork } from "./state.js";
import {
    isBulkModeActive,
    setBulkModeActive,
    getSelectedRuleIds,
    setSelectedRuleIds,
    clearSelectedRuleIds,
    renderRules
} from "./rules.js";
import { lastRuntime } from "./state.js";
import { t } from "./i18n.js";
import {
    populatePolicySelect,
    renderPolicyDescriptionBox,
    renderPolicyParamsFields,
    readPolicyParamsFromContainer
} from "./failover_policies.js";

let _fetchStatusCb = null;
let _previewDebounceTimer = null;
let _lastPreviewResponse = null;
let _openedFromShortcut = false;
let _wasBulkActiveBeforeShortcut = false;

function cleanIp(val) {
    return String(val || "").trim().replace(/^\[|\]$/g, "").toLowerCase();
}

function getRulesMap() {
    const map = new Map();
    (Array.isArray(currentRules) ? currentRules : []).forEach(r => {
        const rid = getRuleId(r);
        if (rid) map.set(rid, r);
    });
    return map;
}

/**
 * Aggregates all destination IPs (including LB pool members) across rules,
 * returning sorted [{ ip, count, ruleIds, types }] descending by rule count.
 */
export function collectTargetIpIndex(rulesList = currentRules) {
    const byIp = new Map();
    (Array.isArray(rulesList) ? rulesList : []).forEach(r => {
        const rid = getRuleId(r);
        if (!rid) return;
        const seenInRule = new Set();
        (Array.isArray(r.destinations) ? r.destinations : []).forEach(d => {
            const dtype = String(d.type || "haproxy").toLowerCase();
            const candidates = [];
            if (d.target) candidates.push(d.target);
            if (d.lb_enabled && Array.isArray(d.lb_targets)) {
                d.lb_targets.forEach(m => {
                    if (m && m.target) candidates.push(m.target);
                });
            }
            candidates.forEach(rawT => {
                const ip = cleanIp(rawT);
                if (!ip || seenInRule.has(ip)) return;
                seenInRule.add(ip);
                if (!byIp.has(ip)) {
                    byIp.set(ip, { ip, display: String(rawT).trim().replace(/^\[|\]$/g, ""), ruleIds: [], types: new Set() });
                }
                const entry = byIp.get(ip);
                entry.ruleIds.push(rid);
                entry.types.add(dtype);
            });
        });
    });
    return Array.from(byIp.values())
        .map(item => ({ ...item, count: item.ruleIds.length, types: Array.from(item.types) }))
        .sort((a, b) => b.count - a.count || compareNatural(a.ip, b.ip));
}

export function refreshBulkSelectionBar() {
    const bar = document.getElementById("bulkSelectionBar");
    const toggleBtn = document.getElementById("btnBulkModeToggle");
    const active = isBulkModeActive();
    if (toggleBtn) toggleBtn.classList.toggle("active", active);
    if (!bar) return;

    bar.style.display = active ? "block" : "none";
    if (!active) return;

    const rulesMap = getRulesMap();
    const validSelected = getSelectedRuleIds().filter(id => rulesMap.has(id));
    if (validSelected.length !== getSelectedRuleIds().length) {
        setSelectedRuleIds(validSelected);
    }

    const countEl = document.getElementById("bulkSelectedCount");
    if (countEl) {
        countEl.textContent = t("bulk.selected_count", { count: validSelected.length }, `${validSelected.length} selected`);
    }

    const editBtn = document.getElementById("btnOpenBulkEditModal");
    if (editBtn) {
        editBtn.disabled = validSelected.length === 0;
    }

    // Populate Quick-Select Target IP dropdown and quick chips
    const ipIndex = collectTargetIpIndex(currentRules);
    const ipSelect = document.getElementById("bulkQuickIpSelect");
    if (ipSelect) {
        const curVal = ipSelect.value;
        ipSelect.innerHTML = `<option value="">${escapeHtml(t("bulk.select_by_ip", {}, "Select by Target IP..."))}</option>` +
            ipIndex.map(item => `<option value="${escapeHtml(item.ip)}">${escapeHtml(item.display)} (${item.count})</option>`).join("");
        if (curVal && ipIndex.some(x => x.ip === curVal)) ipSelect.value = curVal;
    }

    const chipsEl = document.getElementById("bulkIpChips");
    if (chipsEl) {
        const sharedIps = ipIndex.filter(item => item.count >= 2).slice(0, 8);
        if (sharedIps.length === 0) {
            chipsEl.style.display = "none";
            chipsEl.innerHTML = "";
        } else {
            chipsEl.style.display = "flex";
            const selSet = new Set(validSelected);
            chipsEl.innerHTML = `<span class="bulk-chips-label">${escapeHtml(t("bulk.shared_ips", {}, "Shared IPs:"))}</span>` +
                sharedIps.map(item => {
                    const allSelected = item.ruleIds.every(rid => selSet.has(rid));
                    return `<button type="button" class="bulk-ip-chip font-mono ${allSelected ? "is-active" : ""}" data-bulk-ip="${escapeHtml(item.ip)}" title="${escapeHtml(t("bulk.click_select_ip", { ip: item.display, count: item.count }, `Select ${item.count} ports forwarding to ${item.display}`))}">
                        <span>${escapeHtml(item.display)}</span>
                        <span class="bulk-chip-count">${item.count}</span>
                    </button>`;
                }).join("");
        }
    }

    // Populate Quick-Select Category dropdown
    const catSelect = document.getElementById("bulkQuickCatSelect");
    if (catSelect) {
        const cats = new Map();
        (Array.isArray(currentRules) ? currentRules : []).forEach(r => {
            const c = String(r.category || "").trim();
            const key = c || "__uncategorized__";
            cats.set(key, (cats.get(key) || 0) + 1);
        });
        const sortedCats = Array.from(cats.keys()).sort(compareCategoryKeys);
        catSelect.innerHTML = `<option value="">${escapeHtml(t("bulk.select_by_cat", {}, "Select by Category..."))}</option>` +
            sortedCats.map(k => {
                const lbl = k === "__uncategorized__" ? t("rules.uncategorized", {}, "Uncategorized") : k;
                return `<option value="${escapeHtml(k)}">${escapeHtml(lbl)} (${cats.get(k)})</option>`;
            }).join("");
    }
}

export function enterBulkModeForIp(targetIp) {
    const clean = cleanIp(targetIp);
    if (!clean) return;
    const ipIndex = collectTargetIpIndex(currentRules);
    const match = ipIndex.find(item => item.ip === clean);
    _wasBulkActiveBeforeShortcut = isBulkModeActive();
    _openedFromShortcut = true;
    setBulkModeActive(true);
    if (match && match.ruleIds.length > 0) {
        setSelectedRuleIds(match.ruleIds);
    }
    renderRules(currentRules, lastRuntime);
    refreshBulkSelectionBar();
    if (match && match.ruleIds.length > 0) {
        openBulkEditModal(clean);
    }
}

export function enterBulkModeForCategory(catKey) {
    const targetCat = String(catKey || "");
    const ids = (Array.isArray(currentRules) ? currentRules : [])
        .filter(r => {
            const rc = String(r.category || "").trim();
            return targetCat === "__uncategorized__" ? !rc : rc === targetCat;
        })
        .map(r => getRuleId(r))
        .filter(Boolean);
    if (ids.length === 0) {
        showToast(t("bulk.select_first", {}, "Select at least one port rule first"), "warn");
        return;
    }
    _wasBulkActiveBeforeShortcut = isBulkModeActive();
    _openedFromShortcut = true;
    setBulkModeActive(true);
    setSelectedRuleIds(ids);
    renderRules(currentRules, lastRuntime);
    refreshBulkSelectionBar();
    openBulkEditModal("");
}

function populateNetworkInterfaceSelects() {
    const net = lastNetwork || {};
    const tunnels = Array.isArray(net.tunnel_interfaces) ? net.tunnel_interfaces : [];
    const serverIps = Array.isArray(net.server_ips) ? net.server_ips : [];
    const primaryWan = String(net.primary_interface || "").trim();

    const options = [];
    const seen = new Set();
    tunnels.forEach(tObj => {
        const name = String((tObj && tObj.name) || "").trim();
        if (!name || seen.has(name)) return;
        seen.add(name);
        const ip = (tObj.ip && tObj.ip !== "No IP assigned") ? ` · ${tObj.ip}` : "";
        const state = String(tObj.state || "UP").toUpperCase();
        options.push({ name, label: `${name} (${tObj.type || "Tunnel"}${ip} · ${state})` });
    });
    serverIps.forEach(sObj => {
        const name = String((sObj && sObj.interface) || "").trim();
        if (!name || seen.has(name)) return;
        seen.add(name);
        options.push({ name, label: `${name} (WAN${sObj.ip ? ` · ${sObj.ip}` : ""})` });
    });
    if (primaryWan && !seen.has(primaryWan)) {
        options.push({ name: primaryWan, label: `${primaryWan} (Primary WAN)` });
    }

    const keepLabel = escapeHtml(t("bulk.keep_current", {}, "— Keep Current —"));

    const outSel = document.getElementById("bulkFieldTunnelIface");
    if (outSel) {
        const prev = outSel.value;
        outSel.innerHTML = `<option value="__keep__">${keepLabel}</option>` +
            `<option value="__auto__">${escapeHtml(t("modal.tunnel_iface_auto", {}, "Auto (Kernel Route)"))}</option>` +
            options.map(o => `<option value="${escapeHtml(o.name)}">${escapeHtml(o.label)}</option>`).join("");
        if (prev && Array.from(outSel.options).some(o => o.value === prev)) {
            outSel.value = prev;
        } else {
            outSel.value = "__keep__";
        }
    }

    const inSel = document.getElementById("bulkFieldIngressIface");
    if (inSel) {
        const prev = inSel.value;
        inSel.innerHTML = `<option value="__keep__">${keepLabel}</option>` +
            `<option value="__auto__">${escapeHtml(t("modal.ingress_iface_auto", {}, "Auto (All Non-WAN)"))}</option>` +
            options.map(o => `<option value="${escapeHtml(o.name)}">${escapeHtml(o.label)}</option>`).join("");
        if (prev && Array.from(inSel.options).some(o => o.value === prev)) {
            inSel.value = prev;
        } else {
            inSel.value = "__keep__";
        }
    }
}

function resetBulkModalForm(preselectedIp = "") {
    _lastPreviewResponse = null;

    document.querySelectorAll("#bulkModalTabs .btn-range-tab").forEach(btn => {
        btn.classList.toggle("active", btn.dataset.bulkTab === "paths");
    });
    const tabPaths = document.getElementById("bulkTabPaths");
    const tabRule = document.getElementById("bulkTabRule");
    if (tabPaths) tabPaths.style.display = "block";
    if (tabRule) tabRule.style.display = "none";

    // Reset quick fields (no checkboxes needed)
    const targetInp = document.getElementById("bulkFieldTarget");
    if (targetInp) targetInp.value = "";
    ["bulkFieldType", "bulkFieldTunnelIface", "bulkFieldIngressIface", "bulkFieldEnabled", "bulkFieldPortMode", "bulkFieldProxyProto", "bulkFieldIsRelay", "bulkRuleProto", "bulkRuleOverride"].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.value = "__keep__";
    });
    const bulkPolicySel = document.getElementById("bulkRulePolicy");
    const bulkPolicyDesc = document.getElementById("bulkPolicyDescBox");
    const bulkPolicyParams = document.getElementById("bulkPolicyParamsBox");
    if (bulkPolicySel) {
        populatePolicySelect(bulkPolicySel, { includeInherit: true, includeKeep: true });
        bulkPolicySel.value = "__keep__";
        renderPolicyDescriptionBox(bulkPolicyDesc, "__keep__");
        renderPolicyParamsFields(bulkPolicyParams, "__keep__", {}, "bfp");
    }
    const portInp = document.getElementById("bulkFieldPort");
    if (portInp) {
        portInp.value = "";
        portInp.style.display = "none";
        portInp.disabled = true;
    }

    // Reset clearable advanced checkbox fields & collapse Advanced drawer
    document.querySelectorAll("#bulkEditModal .bulk-opt-toggle").forEach(chk => {
        chk.checked = false;
        const row = chk.closest(".bulk-field-row");
        if (row) {
            row.classList.remove("is-enabled");
            row.querySelectorAll(".bulk-opt-input").forEach(el => {
                el.value = "";
                el.disabled = true;
            });
        }
    });
    const advDetails = document.getElementById("bulkAdvancedDetails");
    if (advDetails) advDetails.open = false;

    const skipChk = document.getElementById("bulkSkipIncompatible");
    if (skipChk) skipChk.checked = false;

    const actionSel = document.getElementById("bulkDestAction");
    if (actionSel) actionSel.value = "update";

    const selectedRules = getSelectedRuleObjects();
    const ipIndex = collectTargetIpIndex(selectedRules);

    const matchIpSelect = document.getElementById("bulkMatchIpSelect");
    if (matchIpSelect) {
        matchIpSelect.innerHTML = ipIndex.map(item =>
            `<option value="${escapeHtml(item.ip)}">${escapeHtml(item.display)} (${item.count})</option>`
        ).join("");
        if (preselectedIp && ipIndex.some(x => x.ip === preselectedIp)) {
            matchIpSelect.value = preselectedIp;
        }
    }

    const matchModeSel = document.getElementById("bulkMatchMode");
    if (matchModeSel) {
        if (preselectedIp && ipIndex.some(x => x.ip === preselectedIp)) {
            matchModeSel.value = "by_ip";
        } else if (ipIndex.length > 0 && ipIndex[0].count >= 1) {
            matchModeSel.value = "by_ip";
        } else {
            matchModeSel.value = "by_priority";
        }
    }

    syncBulkActionScopeVisibility();
    populateNetworkInterfaceSelects();
    updateAdvancedActiveBadge();

    if (!lastNetwork) {
        fetch(`${API_BASE}/network/interfaces`)
            .then(r => (r.ok ? r.json() : null))
            .then(net => {
                if (net && typeof net === "object") {
                    setLastNetwork(net);
                    populateNetworkInterfaceSelects();
                }
            })
            .catch(() => {});
    }

    renderBulkSummaryHeader(selectedRules);
    renderBulkPreviewEmpty();
}

function getSelectedRuleObjects() {
    const map = getRulesMap();
    return getSelectedRuleIds().map(id => map.get(id)).filter(Boolean);
}

function renderBulkSummaryHeader(selectedRules) {
    const countPill = document.getElementById("bulkModalCountPill");
    if (countPill) {
        countPill.textContent = t("rules.ports_count", { count: selectedRules.length }, `${selectedRules.length} Ports`);
    }
    const badgesEl = document.getElementById("bulkTypeSummaryBadges");
    if (!badgesEl) return;

    const typeCounts = new Map();
    selectedRules.forEach(r => {
        (Array.isArray(r.destinations) ? r.destinations : []).forEach(d => {
            const dt = String(d.type || "haproxy").toLowerCase();
            typeCounts.set(dt, (typeCounts.get(dt) || 0) + 1);
        });
    });

    const labelMap = {
        haproxy: "HAProxy",
        nginx: "Nginx",
        nftables: "NFTables",
        nftables_dsr: "DSR Classic · Iran",
        nftables_dsr_relay: "DSR Classic · Outside",
        nftables_dsr_synack: "DSR Hybrid · Iran",
        nftables_dsr_direct: "DSR Hybrid · Outside"
    };
    badgesEl.innerHTML = Array.from(typeCounts.entries())
        .map(([dt, cnt]) => `<span class="mono-tag">${cnt}× ${escapeHtml(labelMap[dt] || dt.toUpperCase())}</span>`)
        .join("");
}

function syncBulkActionScopeVisibility() {
    const action = document.getElementById("bulkDestAction")?.value || "update";
    const matchMode = document.getElementById("bulkMatchMode")?.value || "by_ip";

    const matchModeGrp = document.getElementById("bulkMatchModeGroup");
    const matchIpGrp = document.getElementById("bulkMatchIpGroup");
    const matchPrioGrp = document.getElementById("bulkMatchPrioGroup");
    const insertPosGrp = document.getElementById("bulkInsertPosGroup");
    const quickGrid = document.getElementById("bulkQuickGrid");
    const fieldsGrid = document.getElementById("bulkDestFieldsGrid");

    const isAdd = action === "add_priority";
    const isRemove = action === "remove_matching";

    if (matchModeGrp) matchModeGrp.style.display = isAdd ? "none" : "block";
    if (insertPosGrp) insertPosGrp.style.display = isAdd ? "block" : "none";
    if (matchIpGrp) matchIpGrp.style.display = (!isAdd && matchMode === "by_ip") ? "block" : "none";
    if (matchPrioGrp) matchPrioGrp.style.display = (!isAdd && matchMode === "by_priority") ? "block" : "none";
    if (quickGrid) quickGrid.style.display = isRemove ? "none" : "grid";
    if (fieldsGrid) {
        fieldsGrid.querySelectorAll(".bulk-quick-field, .bulk-field-row").forEach(el => {
            if (el.dataset.field !== "action") {
                el.style.display = isRemove ? "none" : "";
            }
        });
    }
}

function updateAdvancedActiveBadge() {
    const badge = document.getElementById("bulkAdvActiveBadge");
    if (!badge) return;
    let cnt = 0;
    const action = document.getElementById("bulkDestAction")?.value || "update";
    if (action !== "update") cnt += 1;
    ["bulkFieldPortMode", "bulkFieldIngressIface", "bulkFieldProxyProto", "bulkFieldIsRelay"].forEach(id => {
        const val = document.getElementById(id)?.value;
        if (val && val !== "__keep__") cnt += 1;
    });
    document.querySelectorAll("#bulkAdvancedDetails .bulk-opt-toggle").forEach(chk => {
        if (chk.checked) cnt += 1;
    });
    badge.textContent = String(cnt);
    badge.style.display = cnt > 0 ? "inline-flex" : "none";
}

function buildBulkPayloadFromModal() {
    const ruleIds = getSelectedRuleIds();
    const action = document.getElementById("bulkDestAction")?.value || "update";
    const matchMode = document.getElementById("bulkMatchMode")?.value || "by_ip";
    const skipIncompat = Boolean(document.getElementById("bulkSkipIncompatible")?.checked);

    const match = { mode: matchMode };
    if (action === "add_priority") {
        match.mode = "all_paths";
    } else if (matchMode === "by_ip") {
        match.target_ip = document.getElementById("bulkMatchIpSelect")?.value || "";
    } else if (matchMode === "by_priority") {
        match.priority = parseInt(document.getElementById("bulkMatchPriority")?.value || "1", 10) || 1;
    }

    const destPatch = {};
    if (action !== "remove_matching") {
        const newTarget = (document.getElementById("bulkFieldTarget")?.value || "").trim();
        if (newTarget) {
            destPatch.target = newTarget;
        }
        const typeVal = document.getElementById("bulkFieldType")?.value || "__keep__";
        if (typeVal && typeVal !== "__keep__") {
            destPatch.type = typeVal;
        }
        const portMode = document.getElementById("bulkFieldPortMode")?.value || "__keep__";
        if (portMode && portMode !== "__keep__") {
            destPatch.port_mode = portMode;
            if (portMode === "explicit") {
                destPatch.port = (document.getElementById("bulkFieldPort")?.value || "").trim();
            }
        }
        const outIf = document.getElementById("bulkFieldTunnelIface")?.value || "__keep__";
        if (outIf !== "__keep__") {
            destPatch.tunnel_iface = (outIf === "__auto__") ? "" : outIf.trim();
        }
        const inIf = document.getElementById("bulkFieldIngressIface")?.value || "__keep__";
        if (inIf !== "__keep__") {
            destPatch.ingress_iface = (inIf === "__auto__") ? "" : inIf.trim();
        }
        if (document.getElementById("bulkFieldSpoofIpToggle")?.checked) {
            destPatch.spoof_ip = (document.getElementById("bulkFieldSpoofIp")?.value || "").trim();
        }
        if (document.getElementById("bulkFieldSnatIpToggle")?.checked) {
            destPatch.snat_ip = (document.getElementById("bulkFieldSnatIp")?.value || "").trim();
        }
        if (document.getElementById("bulkFieldExitTargetToggle")?.checked) {
            destPatch.exit_target = (document.getElementById("bulkFieldExitTarget")?.value || "").trim();
            const ep = (document.getElementById("bulkFieldExitPort")?.value || "").trim();
            if (ep) destPatch.exit_port = ep;
        }
        const enabledVal = document.getElementById("bulkFieldEnabled")?.value || "__keep__";
        if (enabledVal !== "__keep__") {
            destPatch.enabled = (enabledVal !== "false");
        }
        const proxyVal = document.getElementById("bulkFieldProxyProto")?.value || "__keep__";
        if (proxyVal !== "__keep__") {
            destPatch.proxy_protocol = (proxyVal === "true");
        }
        const relayVal = document.getElementById("bulkFieldIsRelay")?.value || "__keep__";
        if (relayVal !== "__keep__") {
            destPatch.is_relay = (relayVal === "true");
        }
        if (document.getElementById("bulkFieldCommentToggle")?.checked) {
            destPatch.comment = (document.getElementById("bulkFieldComment")?.value || "").trim();
        }
    }

    const rulePatch = {};
    const protoVal = document.getElementById("bulkRuleProto")?.value || "__keep__";
    if (protoVal !== "__keep__") {
        rulePatch.protocol = protoVal;
    }
    if (document.getElementById("bulkRuleCatToggle")?.checked) {
        rulePatch.category = (document.getElementById("bulkRuleCategory")?.value || "").trim();
    }
    const overrideVal = document.getElementById("bulkRuleOverride")?.value || "__keep__";
    if (overrideVal !== "__keep__") {
        rulePatch.force_override = parseInt(overrideVal, 10) || 0;
    }
    if (document.getElementById("bulkRuleMaxLatToggle")?.checked) {
        const rawLat = (document.getElementById("bulkRuleMaxLat")?.value || "").trim();
        rulePatch.max_primary_latency_ms = rawLat ? parseInt(rawLat, 10) : null;
    }
    const bulkPolVal = document.getElementById("bulkRulePolicy")?.value || "__keep__";
    if (bulkPolVal && bulkPolVal !== "__keep__") {
        rulePatch.failover_policy = bulkPolVal;
        const bParamsBox = document.getElementById("bulkPolicyParamsBox");
        if (bulkPolVal === "inherit") {
            rulePatch.failover_params = {};
        } else {
            const { params, maxPrimaryLatency } = readPolicyParamsFromContainer(bParamsBox, bulkPolVal, "bfp");
            rulePatch.failover_params = params;
            if (!("max_primary_latency_ms" in rulePatch) && maxPrimaryLatency !== undefined && maxPrimaryLatency !== null && !isNaN(maxPrimaryLatency)) {
                rulePatch.max_primary_latency_ms = maxPrimaryLatency;
            }
        }
    }

    const hasMutation = (
        action === "remove_matching"
        || Object.keys(destPatch).length > 0
        || Object.keys(rulePatch).length > 0
    );

    return {
        hasMutation,
        payload: {
            rule_ids: ruleIds,
            match,
            dest_action: action,
            insert_position: document.getElementById("bulkInsertPos")?.value || "append",
            dest_patch: destPatch,
            rule_patch: rulePatch,
            conflict_policy: skipIncompat ? "skip_incompatible" : "strict"
        }
    };
}

function renderBulkPreviewEmpty() {
    const statsEl = document.getElementById("bulkPreviewStats");
    const listEl = document.getElementById("bulkPreviewList");
    const applyBtn = document.getElementById("btnApplyBulkEdit");
    if (statsEl) statsEl.innerHTML = "";
    if (listEl) {
        listEl.innerHTML = `<div class="bulk-preview-empty">${escapeHtml(t("bulk.preview_empty", {}, "Check one or more fields above to preview exact per-port changes."))}</div>`;
    }
    if (applyBtn) applyBtn.disabled = true;
}

function renderBulkPreviewResult(data) {
    _lastPreviewResponse = data;
    const statsEl = document.getElementById("bulkPreviewStats");
    const listEl = document.getElementById("bulkPreviewList");
    const applyBtn = document.getElementById("btnApplyBulkEdit");
    const summary = (data && data.summary) || {};
    const results = (data && Array.isArray(data.results)) ? data.results : [];

    const readyCount = summary.ready_count || 0;
    const unchangedCount = summary.unchanged_count || 0;
    const errCount = (summary.error_count || 0) + (summary.skipped_count || 0);

    if (statsEl) {
        statsEl.innerHTML = `
            <span class="bulk-stat-pill is-ready">${escapeHtml(t("bulk.stat_ready", { count: readyCount }, `Ready: ${readyCount}`))}</span>
            <span class="bulk-stat-pill is-unchanged">${escapeHtml(t("bulk.stat_unchanged", { count: unchangedCount }, `Unchanged: ${unchangedCount}`))}</span>
            ${errCount > 0 ? `<span class="bulk-stat-pill is-error">${escapeHtml(t("bulk.stat_conflicts", { count: errCount }, `Conflicts: ${errCount}`))}</span>` : ""}
        `;
    }

    if (listEl) {
        listEl.innerHTML = results.map(r => {
            const st = r.status || "unchanged";
            const cls = (st === "error" || st === "skipped") ? "is-error" : (st === "ready" ? "is-ready" : "is-unchanged");
            const badgeTxt = st === "ready"
                ? t("bulk.badge_ready", {}, "READY")
                : (st === "skipped"
                    ? t("bulk.badge_skipped", {}, "SKIPPED")
                    : (st === "error" ? t("bulk.badge_error", {}, "CONFLICT") : t("bulk.badge_unchanged", {}, "NO CHANGE")));
            const detail = r.error
                ? `<span class="bulk-preview-err">${escapeHtml(r.error)}</span>`
                : `<span class="bulk-preview-notes">${escapeHtml((r.notes || []).join(" · "))}</span>`;
            return `
                <div class="bulk-preview-item ${cls}">
                    <span class="bulk-preview-port font-mono">:${escapeHtml(String(r.port || r.rule_id))}</span>
                    <span class="bulk-preview-detail">${detail}</span>
                    <span class="bulk-preview-badge ${cls}">${escapeHtml(badgeTxt)}</span>
                </div>
            `;
        }).join("");
    }

    if (applyBtn) {
        const canApply = Boolean(data && data.can_apply) && readyCount > 0;
        applyBtn.disabled = !canApply;
    }
}

export function scheduleBulkPreview() {
    clearTimeout(_previewDebounceTimer);
    const { hasMutation, payload } = buildBulkPayloadFromModal();
    if (!hasMutation || !payload.rule_ids || payload.rule_ids.length === 0) {
        renderBulkPreviewEmpty();
        return;
    }
    const applyBtn = document.getElementById("btnApplyBulkEdit");
    if (applyBtn) applyBtn.disabled = true;

    _previewDebounceTimer = setTimeout(async () => {
        try {
            const res = await fetch(`${API_BASE}/rules/bulk-edit/preview`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload)
            });
            const data = await res.json().catch(() => ({}));
            if (res.ok && data.ok) {
                renderBulkPreviewResult(data);
            } else {
                renderBulkPreviewResult({
                    ok: false,
                    can_apply: false,
                    summary: { ready_count: 0, unchanged_count: 0, error_count: 1 },
                    results: [{ rule_id: "batch", port: "batch", status: "error", error: data.error || "Preview failed" }]
                });
            }
        } catch (err) {
            renderBulkPreviewEmpty();
        }
    }, 220);
}

export function openBulkEditModal(preselectedIp = "") {
    const selected = getSelectedRuleObjects();
    if (selected.length === 0) {
        showToast(t("bulk.select_first", {}, "Select at least one port rule first"), "warn");
        return;
    }
    const modal = document.getElementById("bulkEditModal");
    if (!modal) return;
    resetBulkModalForm(preselectedIp);
    modal.classList.add("show");
    setTimeout(() => {
        const inp = document.getElementById("bulkFieldTarget");
        if (inp) inp.focus();
    }, 45);
}

export function closeBulkEditModal() {
    clearTimeout(_previewDebounceTimer);
    const modal = document.getElementById("bulkEditModal");
    if (modal) modal.classList.remove("show");
    if (_openedFromShortcut) {
        _openedFromShortcut = false;
        if (!_wasBulkActiveBeforeShortcut) {
            clearSelectedRuleIds();
            setBulkModeActive(false);
            renderRules(currentRules, lastRuntime);
            refreshBulkSelectionBar();
        }
    }
}

async function applyBulkEditChanges() {
    const { hasMutation, payload } = buildBulkPayloadFromModal();
    if (!hasMutation) {
        showToast(t("bulk.no_fields_selected", {}, "Check at least one field to update"), "warn");
        return;
    }
    const applyBtn = document.getElementById("btnApplyBulkEdit");
    const origText = applyBtn ? applyBtn.textContent : "";
    if (applyBtn) {
        applyBtn.disabled = true;
        applyBtn.textContent = t("bulk.applying", {}, "Applying...");
    }

    try {
        const res = await fetch(`${API_BASE}/rules/bulk-edit`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.ok) {
            const upd = data.updated_count || 0;
            const skp = data.skipped_count || 0;
            closeBulkEditModal();
            clearSelectedRuleIds();
            setBulkModeActive(false);
            refreshBulkSelectionBar();
            if (skp > 0) {
                showToast(t("bulk.applied_partial", { updated: upd, skipped: skp }, `Updated ${upd} port(s), skipped ${skp} incompatible`), "warn");
            } else {
                showToast(t("bulk.applied_ok", { updated: upd }, `Successfully updated ${upd} port(s)`), "success");
            }
            if (data.sync_ok === false && Array.isArray(data.sync_errors) && data.sync_errors.length > 0) {
                const syncModal = document.getElementById("syncErrorModal");
                const syncList = document.getElementById("syncErrorList");
                if (syncList) syncList.innerHTML = data.sync_errors.map(e => `<div>• ${escapeHtml(e)}</div>`).join("");
                if (syncModal) syncModal.classList.add("show");
            }
            if (typeof _fetchStatusCb === "function") {
                await _fetchStatusCb();
            }
        } else {
            if (Array.isArray(data.results)) {
                renderBulkPreviewResult({ ...data, can_apply: false });
            }
            showToast(data.error || t("bulk.apply_failed", {}, "Bulk update failed"), "error");
        }
    } catch (err) {
        showToast(t("bulk.network_error", {}, "Network error applying bulk changes"), "error");
    } finally {
        if (applyBtn) {
            applyBtn.textContent = origText || t("bulk.apply_btn", {}, "Apply Bulk Changes");
            applyBtn.disabled = !Boolean(_lastPreviewResponse && _lastPreviewResponse.can_apply);
        }
    }
}

export function initBulkEdit(fetchStatusCallback) {
    _fetchStatusCb = fetchStatusCallback;

    const btnToggle = document.getElementById("btnBulkModeToggle");
    const btnExit = document.getElementById("btnExitBulkMode");
    const btnSelectAll = document.getElementById("btnBulkSelectAll");
    const btnClear = document.getElementById("btnBulkClearSelection");
    const btnOpenModal = document.getElementById("btnOpenBulkEditModal");
    const ipSelect = document.getElementById("bulkQuickIpSelect");
    const catSelect = document.getElementById("bulkQuickCatSelect");
    const chipsContainer = document.getElementById("bulkIpChips");
    const rulesContainer = document.getElementById("rulesContainer");

    if (rulesContainer) {
        rulesContainer.addEventListener("click", (ev) => {
            if (!isBulkModeActive()) return;
            if (ev.target.closest("button, a, input, select, label, .drag-handle, .timeline-node, .btn-dest-toggle, .btn-list-dest-toggle")) return;
            const card = ev.target.closest(".rule-card, .rule-list-row");
            if (!card || !card.id || !card.id.startsWith("rule-card-")) return;
            const rawId = decodeURIComponent(card.id.slice("rule-card-".length));
            if (rawId && typeof window.toggleRuleSelection === "function") {
                window.toggleRuleSelection(rawId, ev);
            }
        });
    }

    if (btnToggle) {
        btnToggle.addEventListener("click", () => {
            const next = !isBulkModeActive();
            setBulkModeActive(next);
            if (!next) clearSelectedRuleIds();
            renderRules(currentRules, lastRuntime);
            refreshBulkSelectionBar();
        });
    }

    if (btnExit) {
        btnExit.addEventListener("click", () => {
            setBulkModeActive(false);
            clearSelectedRuleIds();
            renderRules(currentRules, lastRuntime);
            refreshBulkSelectionBar();
        });
    }

    if (btnSelectAll) {
        btnSelectAll.addEventListener("click", () => {
            // Select visible rendered rules so active search/filters are respected.
            const visibleCards = Array.from(document.querySelectorAll('#rulesContainer [id^="rule-card-"]'));
            const visibleIds = visibleCards
                .map(el => decodeURIComponent(el.id.slice("rule-card-".length)))
                .filter(Boolean);
            const targetIds = visibleIds.length > 0
                ? visibleIds
                : (Array.isArray(currentRules) ? currentRules : []).map(r => getRuleId(r)).filter(Boolean);
            setSelectedRuleIds(targetIds);
            renderRules(currentRules, lastRuntime);
            refreshBulkSelectionBar();
        });
    }

    if (btnClear) {
        btnClear.addEventListener("click", () => {
            clearSelectedRuleIds();
            renderRules(currentRules, lastRuntime);
            refreshBulkSelectionBar();
        });
    }

    if (ipSelect) {
        ipSelect.addEventListener("change", () => {
            const ip = ipSelect.value;
            if (!ip) return;
            const match = collectTargetIpIndex(currentRules).find(x => x.ip === ip);
            if (match) {
                setSelectedRuleIds(match.ruleIds);
                renderRules(currentRules, lastRuntime);
                refreshBulkSelectionBar();
            }
        });
    }

    if (catSelect) {
        catSelect.addEventListener("change", () => {
            const cat = catSelect.value;
            if (!cat) return;
            const ids = (Array.isArray(currentRules) ? currentRules : [])
                .filter(r => {
                    const rc = String(r.category || "").trim();
                    return cat === "__uncategorized__" ? !rc : rc === cat;
                })
                .map(r => getRuleId(r))
                .filter(Boolean);
            setSelectedRuleIds(ids);
            renderRules(currentRules, lastRuntime);
            refreshBulkSelectionBar();
        });
    }

    if (chipsContainer) {
        chipsContainer.addEventListener("click", (ev) => {
            const chip = ev.target.closest(".bulk-ip-chip");
            if (!chip) return;
            const ip = chip.dataset.bulkIp || "";
            const match = collectTargetIpIndex(currentRules).find(x => x.ip === ip);
            if (match) {
                setSelectedRuleIds(match.ruleIds);
                renderRules(currentRules, lastRuntime);
                refreshBulkSelectionBar();
            }
        });
    }

    if (btnOpenModal) {
        btnOpenModal.addEventListener("click", () => {
            const selectedIp = ipSelect ? ipSelect.value : "";
            openBulkEditModal(selectedIp);
        });
    }

    const btnClose = document.getElementById("btnCloseBulkModal");
    const btnCancel = document.getElementById("btnCancelBulkEdit");
    const btnApply = document.getElementById("btnApplyBulkEdit");
    if (btnClose) btnClose.addEventListener("click", closeBulkEditModal);
    if (btnCancel) btnCancel.addEventListener("click", closeBulkEditModal);
    if (btnApply) btnApply.addEventListener("click", applyBulkEditChanges);

    const tabs = document.getElementById("bulkModalTabs");
    if (tabs) {
        tabs.addEventListener("click", (ev) => {
            const btn = ev.target.closest(".btn-range-tab");
            if (!btn) return;
            const tabName = btn.dataset.bulkTab || "paths";
            tabs.querySelectorAll(".btn-range-tab").forEach(b => b.classList.toggle("active", b === btn));
            const pTab = document.getElementById("bulkTabPaths");
            const rTab = document.getElementById("bulkTabRule");
            if (pTab) pTab.style.display = tabName === "paths" ? "block" : "none";
            if (rTab) rTab.style.display = tabName === "rule" ? "block" : "none";
        });
    }

    const modal = document.getElementById("bulkEditModal");
    if (modal) {
        modal.addEventListener("change", (ev) => {
            const target = ev.target;
            if (target.classList?.contains("bulk-opt-toggle")) {
                const row = target.closest(".bulk-field-row");
                if (row) {
                    const on = Boolean(target.checked);
                    row.classList.toggle("is-enabled", on);
                    row.querySelectorAll(".bulk-opt-input").forEach(el => {
                        el.disabled = !on;
                    });
                    if (on) {
                        const firstInp = row.querySelector(".bulk-opt-input");
                        if (firstInp) firstInp.focus();
                    }
                }
            }
            if (target.id === "bulkFieldPortMode") {
                const portInp = document.getElementById("bulkFieldPort");
                if (portInp) {
                    const isExplicit = target.value === "explicit";
                    portInp.style.display = isExplicit ? "block" : "none";
                    portInp.disabled = !isExplicit;
                    if (isExplicit) portInp.focus();
                }
            }
            if (target.id === "bulkDestAction" || target.id === "bulkMatchMode") {
                syncBulkActionScopeVisibility();
            }
            if (target.id === "bulkRulePolicy") {
                const bVal = target.value || "__keep__";
                renderPolicyDescriptionBox(document.getElementById("bulkPolicyDescBox"), bVal);
                renderPolicyParamsFields(document.getElementById("bulkPolicyParamsBox"), bVal, {}, "bfp");
            }
            updateAdvancedActiveBadge();
            scheduleBulkPreview();
        });

        modal.addEventListener("input", (ev) => {
            if (ev.target.closest(".bulk-quick-field, .bulk-field-row, .bulk-scope-box, .rule-policy-card")) {
                updateAdvancedActiveBadge();
                scheduleBulkPreview();
            }
        });

        const targetIpInp = document.getElementById("bulkFieldTarget");
        if (targetIpInp) {
            targetIpInp.addEventListener("keydown", (ev) => {
                if (ev.key === "Enter") {
                    ev.preventDefault();
                    const { hasMutation } = buildBulkPayloadFromModal();
                    if (hasMutation) {
                        applyBulkEditChanges();
                    }
                }
            });
        }
    }
}
