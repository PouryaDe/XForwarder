// ============================================================================
// XForwarder Web UI - Smart Multi-Port Bulk Edit & IP-Centric Batch Manager
// ============================================================================

import { API_BASE } from "./api.js";
import { escapeHtml, getRuleId, showToast, askConfirm, compareNatural, compareCategoryKeys } from "./utils.js";
import { currentRules, lastNetwork, setLastNetwork, lastRuntime } from "./state.js";
import {
    isBulkModeActive,
    setBulkModeActive,
    getSelectedRuleIds,
    setSelectedRuleIds,
    clearSelectedRuleIds,
    getVisibleRuleIdsInDom,
    renderRules
} from "./rules.js";
import { t } from "./i18n.js";
import {
    populatePolicySelect,
    renderPolicyDescriptionBox,
    renderPolicyParamsFields,
    readPolicyParamsFromContainer
} from "./failover_policies.js";
import {
    buildTargetIpMenuHtml,
    buildServerIpMenuHtml,
    filterIpComboMenu
} from "./rule_modal.js";

let _fetchStatusCb = null;
let _previewDebounceTimer = null;
let _previewAbortController = null;
let _previewRequestSeq = 0;
let _lastPreviewResponse = null;
let _openedFromShortcut = false;
let _wasBulkActiveBeforeShortcut = false;
let _backdropMouseDown = false;

const DSR_FIELD_MAP = {
    nftables_dsr: ["spoof_ip"],
    nftables_dsr_synack: ["spoof_ip"],
    nftables_dsr_relay: ["snat_ip", "ingress_iface"],
    nftables_dsr_direct: ["spoof_ip", "exit_target", "dsr_exit_engine", "ingress_iface"]
};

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

function getCategoryRuleIds(catKey) {
    const targetCat = String(catKey || "");
    return (Array.isArray(currentRules) ? currentRules : [])
        .filter(r => {
            const rc = String(r.category || "").trim();
            return targetCat === "__uncategorized__" ? !rc : rc === targetCat;
        })
        .map(r => getRuleId(r))
        .filter(Boolean);
}

/**
 * Returns true when arrays `a` and `b` contain the exact same unique rule IDs.
 * Used to avoid keeping stale dropdown filters when individual cards are toggled.
 */
function arraysHaveSameMembers(a, b) {
    if (a.length !== b.length) return false;
    const setB = new Set(b);
    return a.every(x => setB.has(x));
}

function getNormalizedMatchPriority() {
    const raw = parseInt(document.getElementById("bulkMatchPriority")?.value || "1", 10);
    if (!Number.isFinite(raw) || raw < 1) return 1;
    return Math.min(20, raw);
}

/**
 * Populates `#bulkMatchIpSelect` from the currently selected rules,
 * preserving `preferredIp` when still present.
 */
function syncMatchIpSelectOptions(selectedRules, preferredIp = "") {
    const ipIndex = collectTargetIpIndex(selectedRules);
    const matchIpSelect = document.getElementById("bulkMatchIpSelect");
    if (matchIpSelect) {
        const currentSel = preferredIp || cleanIp(matchIpSelect.value);
        matchIpSelect.innerHTML = ipIndex.map(item =>
            `<option value="${escapeHtml(item.ip)}">${escapeHtml(item.display)} (${item.count})</option>`
        ).join("");
        if (currentSel && ipIndex.some(x => x.ip === currentSel)) {
            matchIpSelect.value = currentSel;
        }
    }
    return ipIndex;
}

/**
 * Aggregates all destination IPs (including LB pool members) across rules,
 * returning sorted [{ ip, display, count, ruleIds, types }] descending by rule count.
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

/** Builds the IP suggestion dropdown HTML for a given Bulk Edit combobox kind. */
function buildBulkIpComboMenuHtml(kind, curVal = "") {
    const bulkType = document.getElementById("bulkFieldType")?.value || "__keep__";
    if (kind === "bulk_target") {
        const effType = bulkType === "__keep__" ? "haproxy" : bulkType;
        return buildTargetIpMenuHtml(effType, curVal, { mode: effType === "nftables_dsr_direct" ? "target" : "bulk", comboKind: "bulk_target" });
    }
    if (kind === "bulk_exit") {
        return buildTargetIpMenuHtml("nftables_dsr_direct", curVal, { mode: "exit", comboKind: "bulk_exit" });
    }
    if (kind === "bulk_spoof") {
        return buildServerIpMenuHtml(curVal, true, "bulk_spoof");
    }
    if (kind === "bulk_snat") {
        return buildServerIpMenuHtml(curVal, true, "bulk_snat");
    }
    return "";
}

/** Refreshes `has-combo` state and menu contents for all Bulk Edit IP comboboxes. */
function refreshBulkIpComboStates() {
    const modal = document.getElementById("bulkEditModal");
    if (!modal) return;
    modal.querySelectorAll(".ip-combo-wrap").forEach(wrap => {
        const kind = wrap.dataset.comboKind || "";
        const inp = wrap.querySelector("input");
        const curVal = inp ? inp.value.trim() : "";
        const html = buildBulkIpComboMenuHtml(kind, curVal);
        const menu = wrap.querySelector(".ip-combo-menu");
        if (menu) menu.innerHTML = html;
        wrap.classList.toggle("has-combo", Boolean(html));
        wrap.classList.remove("open");
    });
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
    if (editBtn) editBtn.disabled = validSelected.length === 0;
    const delBtn = document.getElementById("btnBulkDeleteSelected");
    if (delBtn) delBtn.disabled = validSelected.length === 0;

    // Update Select All toggle label based on visible uncollapsed cards
    const selectAllBtn = document.getElementById("btnBulkSelectAll");
    if (selectAllBtn) {
        const visibleIds = getVisibleRuleIdsInDom();
        const selSet = new Set(validSelected);
        const allVisibleSelected = visibleIds.length > 0 && visibleIds.every(id => selSet.has(id));
        selectAllBtn.textContent = allVisibleSelected
            ? t("bulk.deselect_all", {}, "Deselect All")
            : t("bulk.select_all", {}, "Select All");
    }

    // Populate Quick-Select Target IP dropdown and only preserve value if selection still matches that IP
    const ipIndex = collectTargetIpIndex(currentRules);
    const ipSelect = document.getElementById("bulkQuickIpSelect");
    if (ipSelect) {
        const curVal = ipSelect.value;
        ipSelect.innerHTML = `<option value="">${escapeHtml(t("bulk.select_by_ip", {}, "Select by Target IP..."))}</option>` +
            ipIndex.map(item => `<option value="${escapeHtml(item.ip)}">${escapeHtml(item.display)} (${item.count})</option>`).join("");
        const matchedEntry = curVal ? ipIndex.find(x => x.ip === curVal) : null;
        if (matchedEntry && arraysHaveSameMembers(validSelected, matchedEntry.ruleIds)) {
            ipSelect.value = curVal;
        } else {
            ipSelect.value = "";
        }
    }

    // Populate Quick-Select Category dropdown and preserve value when selection matches that category
    const catSelect = document.getElementById("bulkQuickCatSelect");
    if (catSelect) {
        const curCat = catSelect.value;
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
        if (curCat && cats.has(curCat) && arraysHaveSameMembers(validSelected, getCategoryRuleIds(curCat))) {
            catSelect.value = curCat;
        } else {
            catSelect.value = "";
        }
    }

    const chipsEl = document.getElementById("bulkIpChips");
    if (chipsEl) {
        const sharedIps = ipIndex.filter(item => item.count >= 2).slice(0, 10);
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
    const ids = getCategoryRuleIds(catKey);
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
        outSel.value = (prev && Array.from(outSel.options).some(o => o.value === prev)) ? prev : "__keep__";
    }

    const inSel = document.getElementById("bulkFieldIngressIface");
    if (inSel) {
        const prev = inSel.value;
        inSel.innerHTML = `<option value="__keep__">${keepLabel}</option>` +
            `<option value="__auto__">${escapeHtml(t("modal.ingress_iface_auto", {}, "Auto (All Non-WAN)"))}</option>` +
            options.map(o => `<option value="${escapeHtml(o.name)}">${escapeHtml(o.label)}</option>`).join("");
        inSel.value = (prev && Array.from(inSel.options).some(o => o.value === prev)) ? prev : "__keep__";
    }
}

function setBulkActionMode(actionVal) {
    const val = ["update", "add_priority", "remove_matching"].includes(actionVal) ? actionVal : "update";
    const actionSel = document.getElementById("bulkDestAction");
    if (actionSel && actionSel.value !== val) {
        actionSel.value = val;
    }
    document.querySelectorAll("#bulkActionSwitcher .bulk-action-pill").forEach(btn => {
        btn.classList.toggle("active", btn.dataset.bulkAction === val);
    });
}

function updateDsrFieldHighlights(typeVal) {
    const relevant = new Set(DSR_FIELD_MAP[typeVal] || []);
    document.querySelectorAll("#bulkDestFieldsGrid [data-field]").forEach(el => {
        el.classList.toggle("is-dsr-relevant", relevant.has(el.dataset.field));
    });
    if (relevant.size > 0) {
        const adv = document.getElementById("bulkAdvancedDetails");
        if (adv && !adv.open) adv.open = true;
    }
}

function updateBulkScopeHint() {
    const hintEl = document.getElementById("bulkScopeHint");
    if (!hintEl) return;

    const selected = getSelectedRuleObjects();
    const total = selected.length;
    if (total === 0) {
        hintEl.style.display = "none";
        return;
    }

    const action = document.getElementById("bulkDestAction")?.value || "update";
    const mode = document.getElementById("bulkMatchMode")?.value || "by_ip";
    hintEl.classList.remove("is-warn");

    if (action === "add_priority") {
        hintEl.textContent = t("bulk.scope_hint_add", { count: total }, `Adds a new priority path to all ${total} selected port(s).`);
        hintEl.style.display = "block";
        return;
    }

    if (action === "remove_matching") {
        hintEl.classList.add("is-warn");
        hintEl.textContent = t("bulk.scope_hint_remove", { count: total }, `Removes matching paths across ${total} port(s). At least 1 path must remain on each port.`);
        hintEl.style.display = "block";
        return;
    }

    if (mode === "by_ip") {
        const selIp = cleanIp(document.getElementById("bulkMatchIpSelect")?.value || "");
        const ipIndex = collectTargetIpIndex(selected);
        const matched = ipIndex.find(x => x.ip === selIp);
        const hitCount = matched ? matched.count : 0;
        if (hitCount < total) hintEl.classList.add("is-warn");
        hintEl.textContent = t("bulk.scope_hint_ip", { matched: hitCount, total }, `Matches ${hitCount} of ${total} selected port(s).`);
        hintEl.style.display = "block";
    } else if (mode === "by_priority") {
        const prio = getNormalizedMatchPriority();
        const prioCounts = new Map();
        let hitCount = 0;
        selected.forEach(r => {
            const dests = Array.isArray(r.destinations) ? r.destinations : [];
            if (dests.some(d => (parseInt(d.priority, 10) || 1) === prio)) hitCount += 1;
            dests.forEach(d => {
                const p = parseInt(d.priority, 10) || 1;
                prioCounts.set(p, (prioCounts.get(p) || 0) + 1);
            });
        });
        const breakdown = Array.from(prioCounts.entries())
            .sort((a, b) => a[0] - b[0])
            .map(([p, c]) => `P#${p} (${c})`)
            .join(" · ");
        if (hitCount < total) hintEl.classList.add("is-warn");
        hintEl.textContent = t("bulk.scope_hint_prio", { prio, matched: hitCount, total, breakdown }, `P#${prio} matches ${hitCount}/${total} port(s)${breakdown ? ` · Available: ${breakdown}` : ""}`);
        hintEl.style.display = "block";
    } else {
        hintEl.textContent = t("bulk.scope_hint_all", { count: total }, `Updates every path on all ${total} selected port(s).`);
        hintEl.style.display = "block";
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
    ["bulkFieldType", "bulkFieldTunnelIface", "bulkFieldIngressIface", "bulkFieldDsrExitEngine", "bulkFieldEnabled", "bulkFieldPortMode", "bulkFieldProxyProto", "bulkFieldIsRelay", "bulkRuleProto", "bulkRuleOverride"].forEach(id => {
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
    updateDsrFieldHighlights("__keep__");
    const advDetails = document.getElementById("bulkAdvancedDetails");
    if (advDetails) advDetails.open = false;

    const skipChk = document.getElementById("bulkSkipIncompatible");
    if (skipChk) skipChk.checked = false;

    setBulkActionMode("update");

    const selectedRules = getSelectedRuleObjects();
    const ipIndex = syncMatchIpSelectOptions(selectedRules, preselectedIp);

    // Smart default scope: by_ip only when preselected or all selected rules share one IP; otherwise P#1
    const matchModeSel = document.getElementById("bulkMatchMode");
    const matchPrioInp = document.getElementById("bulkMatchPriority");
    if (matchPrioInp) matchPrioInp.value = "1";
    if (matchModeSel) {
        if (preselectedIp && ipIndex.some(x => x.ip === preselectedIp)) {
            matchModeSel.value = "by_ip";
        } else if (ipIndex.length === 1) {
            matchModeSel.value = "by_ip";
        } else if (selectedRules.length > 0) {
            matchModeSel.value = "by_priority";
        } else {
            matchModeSel.value = "all_paths";
        }
    }

    syncBulkActionScopeVisibility();
    populateNetworkInterfaceSelects();
    refreshBulkIpComboStates();
    updateBulkScopeHint();
    updateAdvancedActiveBadge();

    if (!lastNetwork) {
        fetch(`${API_BASE}/network/interfaces`)
            .then(r => (r.ok ? r.json() : null))
            .then(net => {
                if (net && typeof net === "object") {
                    setLastNetwork(net);
                    populateNetworkInterfaceSelects();
                    refreshBulkIpComboStates();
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
    const advDetails = document.getElementById("bulkAdvancedDetails");
    const fieldsGrid = document.getElementById("bulkDestFieldsGrid");

    const isAdd = action === "add_priority";
    const isRemove = action === "remove_matching";

    if (matchModeGrp) matchModeGrp.style.display = isAdd ? "none" : "block";
    if (insertPosGrp) insertPosGrp.style.display = isAdd ? "block" : "none";
    if (matchIpGrp) matchIpGrp.style.display = (!isAdd && matchMode === "by_ip") ? "block" : "none";
    if (matchPrioGrp) matchPrioGrp.style.display = (!isAdd && matchMode === "by_priority") ? "block" : "none";
    if (quickGrid) quickGrid.style.display = isRemove ? "none" : "grid";
    if (advDetails) advDetails.style.display = isRemove ? "none" : "block";
    if (fieldsGrid) {
        fieldsGrid.querySelectorAll(".bulk-quick-field, .bulk-field-row").forEach(el => {
            if (el.dataset.field !== "action") {
                el.style.display = isRemove ? "none" : "";
            }
        });
    }
}

function updateAdvancedActiveBadge() {
    let advCnt = 0;
    const action = document.getElementById("bulkDestAction")?.value || "update";
    ["bulkFieldPortMode", "bulkFieldIngressIface", "bulkFieldDsrExitEngine", "bulkFieldProxyProto", "bulkFieldIsRelay"].forEach(id => {
        const val = document.getElementById(id)?.value;
        if (val && val !== "__keep__") advCnt += 1;
    });
    document.querySelectorAll("#bulkAdvancedDetails .bulk-opt-toggle").forEach(chk => {
        if (chk.checked) advCnt += 1;
    });

    const badge = document.getElementById("bulkAdvActiveBadge");
    if (badge) {
        badge.textContent = String(advCnt);
        badge.style.display = advCnt > 0 ? "inline-flex" : "none";
    }

    // Also update tab-level change counters so users never miss edits in the inactive tab
    let pathsCnt = advCnt + (action !== "update" ? 1 : 0);
    if (action !== "remove_matching") {
        if ((document.getElementById("bulkFieldTarget")?.value || "").trim()) pathsCnt += 1;
        ["bulkFieldType", "bulkFieldTunnelIface", "bulkFieldEnabled"].forEach(id => {
            const val = document.getElementById(id)?.value;
            if (val && val !== "__keep__") pathsCnt += 1;
        });
    }
    const pathsBadge = document.getElementById("bulkTabPathsBadge");
    if (pathsBadge) {
        pathsBadge.textContent = String(pathsCnt);
        pathsBadge.style.display = pathsCnt > 0 ? "inline-flex" : "none";
    }

    let ruleCnt = 0;
    ["bulkRuleProto", "bulkRuleOverride", "bulkRulePolicy"].forEach(id => {
        const val = document.getElementById(id)?.value;
        if (val && val !== "__keep__") ruleCnt += 1;
    });
    document.querySelectorAll("#bulkTabRule .bulk-opt-toggle").forEach(chk => {
        if (chk.checked) ruleCnt += 1;
    });
    const ruleBadge = document.getElementById("bulkTabRuleBadge");
    if (ruleBadge) {
        ruleBadge.textContent = String(ruleCnt);
        ruleBadge.style.display = ruleCnt > 0 ? "inline-flex" : "none";
    }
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
        match.priority = getNormalizedMatchPriority();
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
        const dsrEngVal = document.getElementById("bulkFieldDsrExitEngine")?.value || "__keep__";
        if (dsrEngVal !== "__keep__") {
            destPatch.dsr_exit_engine = dsrEngVal;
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
    const hintEl = document.getElementById("bulkPreviewConflictHint");
    const applyBtn = document.getElementById("btnApplyBulkEdit");
    if (statsEl) statsEl.innerHTML = "";
    if (hintEl) {
        hintEl.style.display = "none";
        hintEl.innerHTML = "";
    }
    if (listEl) {
        listEl.innerHTML = `<div class="bulk-preview-empty">${escapeHtml(t("bulk.preview_empty", {}, "Enter a new Target IP or choose a change above to preview per-port updates."))}</div>`;
    }
    if (applyBtn) applyBtn.disabled = true;
}

function renderBulkPreviewResult(data) {
    _lastPreviewResponse = data;
    const statsEl = document.getElementById("bulkPreviewStats");
    const listEl = document.getElementById("bulkPreviewList");
    const hintEl = document.getElementById("bulkPreviewConflictHint");
    const applyBtn = document.getElementById("btnApplyBulkEdit");
    const summary = (data && data.summary) || {};
    const results = (data && Array.isArray(data.results)) ? data.results : [];

    const readyCount = summary.ready_count || 0;
    const unchangedCount = summary.unchanged_count || 0;
    const errCount = (summary.error_count || 0) + (summary.skipped_count || 0);
    const canExclude = getSelectedRuleIds().length > 1;

    if (statsEl) {
        statsEl.innerHTML = `
            <span class="bulk-stat-pill is-ready">${escapeHtml(t("bulk.stat_ready", { count: readyCount }, `Ready: ${readyCount}`))}</span>
            <span class="bulk-stat-pill is-unchanged">${escapeHtml(t("bulk.stat_unchanged", { count: unchangedCount }, `Unchanged: ${unchangedCount}`))}</span>
            ${errCount > 0 ? `<span class="bulk-stat-pill is-error">${escapeHtml(t("bulk.stat_conflicts", { count: errCount }, `Conflicts: ${errCount}`))}</span>` : ""}
        `;
    }

    if (hintEl) {
        const strictErrs = summary.error_count || 0;
        if (strictErrs > 0 && !data.can_apply) {
            hintEl.style.display = "flex";
            hintEl.innerHTML = `
                <span>${escapeHtml(t("bulk.conflict_hint_msg", { count: strictErrs }, `${strictErrs} port(s) have conflicts blocking apply.`))}</span>
                <button type="button" class="btn-bulk-enable-skip" id="btnBulkQuickEnableSkip">${escapeHtml(t("bulk.enable_skip_btn", {}, "Skip Incompatible"))}</button>
            `;
        } else {
            hintEl.style.display = "none";
            hintEl.innerHTML = "";
        }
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
            const excludeBtn = canExclude && r.rule_id && r.rule_id !== "batch"
                ? `<button type="button" class="bulk-preview-exclude" data-exclude-rule-id="${escapeHtml(r.rule_id)}" title="${escapeHtml(t("bulk.exclude_port_tip", {}, "Exclude this port from batch"))}" aria-label="Exclude">&times;</button>`
                : "";
            return `
                <div class="bulk-preview-item ${cls}">
                    <span class="bulk-preview-port font-mono">:${escapeHtml(String(r.port || r.rule_id))}</span>
                    <span class="bulk-preview-detail">${detail}</span>
                    <span class="bulk-preview-right">
                        <span class="bulk-preview-badge ${cls}">${escapeHtml(badgeTxt)}</span>
                        ${excludeBtn}
                    </span>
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
    if (_previewAbortController) {
        _previewAbortController.abort();
        _previewAbortController = null;
    }
    const seq = ++_previewRequestSeq;

    const { hasMutation, payload } = buildBulkPayloadFromModal();
    if (!hasMutation || !payload.rule_ids || payload.rule_ids.length === 0) {
        renderBulkPreviewEmpty();
        return;
    }
    const applyBtn = document.getElementById("btnApplyBulkEdit");
    if (applyBtn) applyBtn.disabled = true;

    _previewDebounceTimer = setTimeout(async () => {
        const controller = typeof AbortController === "function" ? new AbortController() : null;
        _previewAbortController = controller;
        try {
            const fetchOpts = {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload)
            };
            if (controller) fetchOpts.signal = controller.signal;
            const res = await fetch(`${API_BASE}/rules/bulk-edit/preview`, fetchOpts);
            const data = await res.json().catch(() => ({}));
            if (seq !== _previewRequestSeq) return; // Discard out-of-order response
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
            if (err && err.name === "AbortError") return;
            if (seq !== _previewRequestSeq) return;
            renderBulkPreviewEmpty();
        } finally {
            if (_previewAbortController === controller) {
                _previewAbortController = null;
            }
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
    if (_previewAbortController) {
        _previewAbortController.abort();
        _previewAbortController = null;
    }
    _previewRequestSeq += 1;
    _backdropMouseDown = false;
    const modal = document.getElementById("bulkEditModal");
    if (modal) {
        modal.querySelectorAll(".ip-combo-wrap.open").forEach(w => w.classList.remove("open"));
        modal.classList.remove("show");
    }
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

    const keepSelection = Boolean(document.getElementById("bulkKeepSelection")?.checked);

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
            if (keepSelection) {
                _openedFromShortcut = false;
            }
            closeBulkEditModal();
            if (!keepSelection) {
                clearSelectedRuleIds();
                setBulkModeActive(false);
            }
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

async function deleteSelectedBulkRules() {
    const selectedIds = getSelectedRuleIds();
    if (selectedIds.length === 0) {
        showToast(t("bulk.select_first", {}, "Select at least one port rule first"), "warn");
        return;
    }
    const confirmed = await askConfirm(
        t("bulk.delete_confirm_title", {}, "Delete Selected Ports?"),
        t("bulk.delete_confirm_msg", { count: selectedIds.length }, `Delete ${selectedIds.length} selected port rule(s)? Forwarding on these ports will stop immediately.`),
        { confirmText: t("bulk.delete_confirm_btn", {}, "Delete Selected"), variant: "danger" }
    );
    if (!confirmed) return;

    const delBtn = document.getElementById("btnBulkDeleteSelected");
    if (delBtn) delBtn.disabled = true;

    try {
        const res = await fetch(`${API_BASE}/rules/bulk-delete`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ rule_ids: selectedIds })
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.ok) {
            clearSelectedRuleIds();
            renderRules(currentRules, lastRuntime);
            refreshBulkSelectionBar();
            showToast(t("bulk.deleted_ok", { count: data.deleted_count || selectedIds.length }, `Deleted ${data.deleted_count || selectedIds.length} port(s)`), "success");
            if (typeof _fetchStatusCb === "function") {
                await _fetchStatusCb();
            }
        } else {
            showToast(data.error || t("bulk.delete_failed", {}, "Failed to delete selected ports"), "error");
        }
    } catch (err) {
        showToast(t("bulk.network_error", {}, "Network error deleting selected ports"), "error");
    } finally {
        refreshBulkSelectionBar();
    }
}

export function initBulkEdit(fetchStatusCallback) {
    _fetchStatusCb = fetchStatusCallback;

    const btnToggle = document.getElementById("btnBulkModeToggle");
    const btnExit = document.getElementById("btnExitBulkMode");
    const btnSelectAll = document.getElementById("btnBulkSelectAll");
    const btnClear = document.getElementById("btnBulkClearSelection");
    const btnDeleteSel = document.getElementById("btnBulkDeleteSelected");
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
            const visibleIds = getVisibleRuleIdsInDom();
            const targetIds = visibleIds.length > 0
                ? visibleIds
                : (Array.isArray(currentRules) ? currentRules : []).map(r => getRuleId(r)).filter(Boolean);
            const currentSet = new Set(getSelectedRuleIds());
            const allSelected = targetIds.length > 0 && targetIds.every(id => currentSet.has(id));
            if (allSelected) {
                targetIds.forEach(id => currentSet.delete(id));
                setSelectedRuleIds(Array.from(currentSet));
            } else {
                targetIds.forEach(id => currentSet.add(id));
                setSelectedRuleIds(Array.from(currentSet));
            }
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

    if (btnDeleteSel) {
        btnDeleteSel.addEventListener("click", deleteSelectedBulkRules);
    }

    if (ipSelect) {
        ipSelect.addEventListener("change", () => {
            const ip = ipSelect.value;
            if (catSelect) catSelect.value = "";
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
            if (ipSelect) ipSelect.value = "";
            if (!cat) return;
            setSelectedRuleIds(getCategoryRuleIds(cat));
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
            if (!match) return;
            const curSet = new Set(getSelectedRuleIds());
            const allAlready = match.ruleIds.every(id => curSet.has(id));
            if (allAlready && curSet.size === match.ruleIds.length) {
                clearSelectedRuleIds();
            } else {
                setSelectedRuleIds(match.ruleIds);
            }
            renderRules(currentRules, lastRuntime);
            refreshBulkSelectionBar();
        });
    }

    if (btnOpenModal) {
        btnOpenModal.addEventListener("click", () => {
            const selectedIp = (ipSelect && ipSelect.value) ? ipSelect.value : "";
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

    const actionSwitcher = document.getElementById("bulkActionSwitcher");
    if (actionSwitcher) {
        actionSwitcher.addEventListener("click", (ev) => {
            const pill = ev.target.closest(".bulk-action-pill");
            if (!pill) return;
            setBulkActionMode(pill.dataset.bulkAction || "update");
            syncBulkActionScopeVisibility();
            updateBulkScopeHint();
            updateAdvancedActiveBadge();
            scheduleBulkPreview();
        });
    }

    const modal = document.getElementById("bulkEditModal");
    if (modal) {
        // Track mousedown on backdrop so text-selection drags released outside don't accidentally close modal
        modal.addEventListener("mousedown", (ev) => {
            _backdropMouseDown = (ev.target === modal);
        });
        modal.addEventListener("click", (ev) => {
            if (_backdropMouseDown && ev.target === modal) closeBulkEditModal();
            _backdropMouseDown = false;
        });

        // Exclude single port directly from preview or 1-click enable Skip Incompatible
        modal.addEventListener("click", (ev) => {
            const openBulkIpCombo = (wrap) => {
                if (!wrap || !wrap.classList.contains("has-combo")) return;
                const inp = wrap.querySelector("input");
                if (inp && inp.disabled) return;
                document.querySelectorAll(".iface-multiselect.open, .ip-combo-wrap.open").forEach(el => {
                    if (el !== wrap) el.classList.remove("open");
                });
                const kind = wrap.dataset.comboKind || "";
                const menu = wrap.querySelector(".ip-combo-menu");
                if (menu) {
                    menu.innerHTML = buildBulkIpComboMenuHtml(kind, inp ? inp.value.trim() : "");
                }
                wrap.classList.add("open");
            };

            const comboInput = ev.target.closest(".ip-combo-wrap.has-combo > input");
            if (comboInput && !comboInput.disabled) {
                ev.stopPropagation();
                openBulkIpCombo(comboInput.closest(".ip-combo-wrap"));
                return;
            }

            const comboToggle = ev.target.closest(".ip-combo-toggle");
            if (comboToggle) {
                ev.stopPropagation();
                const wrap = comboToggle.closest(".ip-combo-wrap");
                const inp = wrap ? wrap.querySelector("input") : null;
                if (!wrap || (inp && inp.disabled)) return;
                if (wrap.classList.contains("open")) {
                    wrap.classList.remove("open");
                } else {
                    openBulkIpCombo(wrap);
                }
                return;
            }

            const comboOpt = ev.target.closest(".ip-combo-option");
            if (comboOpt) {
                ev.stopPropagation();
                const wrap = comboOpt.closest(".ip-combo-wrap");
                if (!wrap) return;
                const ip = comboOpt.dataset.ip || "";
                const inp = wrap.querySelector("input");
                if (inp && !inp.disabled) {
                    inp.value = ip;
                    inp.dispatchEvent(new Event("input", { bubbles: true }));
                    inp.dispatchEvent(new Event("change", { bubbles: true }));
                }
                wrap.classList.remove("open");
                return;
            }

            const skipQuickBtn = ev.target.closest("#btnBulkQuickEnableSkip");
            if (skipQuickBtn) {
                const skipChk = document.getElementById("bulkSkipIncompatible");
                if (skipChk) {
                    skipChk.checked = true;
                    scheduleBulkPreview();
                }
                return;
            }
            const exclBtn = ev.target.closest(".bulk-preview-exclude");
            if (exclBtn) {
                const rid = exclBtn.dataset.excludeRuleId;
                if (!rid) return;
                const remaining = getSelectedRuleIds().filter(id => id !== rid);
                if (remaining.length === 0) return;
                setSelectedRuleIds(remaining);
                renderRules(currentRules, lastRuntime);
                refreshBulkSelectionBar();
                const remainingRules = getSelectedRuleObjects();
                renderBulkSummaryHeader(remainingRules);
                syncMatchIpSelectOptions(remainingRules);
                updateBulkScopeHint();
                scheduleBulkPreview();
            }
        });

        modal.addEventListener("change", (ev) => {
            const target = ev.target;
            if (target.classList?.contains("bulk-opt-toggle")) {
                const row = target.closest(".bulk-field-row");
                if (row) {
                    const on = Boolean(target.checked);
                    row.classList.toggle("is-enabled", on);
                    row.querySelectorAll(".bulk-opt-input").forEach(el => {
                        el.disabled = !on;
                        if (!on) el.value = "";
                    });
                    if (!on) {
                        row.querySelectorAll(".ip-combo-wrap.open").forEach(w => w.classList.remove("open"));
                    }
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
            if (target.id === "bulkFieldType") {
                updateDsrFieldHighlights(target.value);
                refreshBulkIpComboStates();
            }
            if (target.id === "bulkDestAction") {
                setBulkActionMode(target.value);
                syncBulkActionScopeVisibility();
            }
            if (target.id === "bulkMatchMode" || target.id === "bulkMatchIpSelect" || target.id === "bulkMatchPriority") {
                syncBulkActionScopeVisibility();
                updateBulkScopeHint();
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
            const comboWrap = ev.target && ev.target.closest ? ev.target.closest(".ip-combo-wrap.open") : null;
            if (comboWrap && ev.target.parentElement === comboWrap) {
                filterIpComboMenu(comboWrap, ev.target.value);
            }
            if (ev.target.id === "bulkMatchPriority") {
                updateBulkScopeHint();
            }
            if (ev.target.closest(".bulk-quick-field, .bulk-field-row, .bulk-scope-box, .rule-policy-card")) {
                updateAdvancedActiveBadge();
                scheduleBulkPreview();
            }
        });

        modal.addEventListener("keydown", (ev) => {
            if (ev.key === "Enter" && ev.target.tagName === "INPUT" && ev.target.type !== "checkbox") {
                ev.preventDefault();
                const { hasMutation } = buildBulkPayloadFromModal();
                const applyNow = document.getElementById("btnApplyBulkEdit");
                if (hasMutation && applyNow && !applyNow.disabled) {
                    applyBulkEditChanges();
                } else if (hasMutation) {
                    scheduleBulkPreview();
                }
            }
        });
    }

    document.addEventListener("keydown", (ev) => {
        if (ev.key !== "Escape") return;
        const confirmModal = document.getElementById("confirmModal");
        if (confirmModal && confirmModal.classList.contains("show")) return;
        const bulkModal = document.getElementById("bulkEditModal");
        if (bulkModal && bulkModal.classList.contains("show")) {
            closeBulkEditModal();
        }
    });
}
