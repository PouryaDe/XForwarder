// ============================================================================
// XForwarder Web UI - Port Forwarding Rules Renderer & Organizer (Native ES Module)
// ============================================================================

import { API_BASE } from "./api.js";
import { escapeHtml, safeInlineArg, encodeInlineParam, getRuleId, formatLatencyBadge, formatLoss50Badge, formatLoss50Inline, formatConciseReason, formatProtoBadge, formatBytes, showToast, askConfirm, compareNatural, compareCategoryKeys, formatPanelTime, formatPanelDateTime } from "./utils.js";
import { currentRules, lastRuntime, lastTrafficData, lastLatestLoss, lastNetwork } from "./state.js";
import { t } from "./i18n.js";
import { formatRulePolicyBadgeHtml, getGlobalFailoverConfigCache } from "./failover_policies.js";

let currentViewMode = localStorage.getItem("xfwd_rules_view") || "cards";
let currentSort = localStorage.getItem("xfwd_rules_sort") || "port_asc";
let activeFilter = "all";
let searchQuery = "";
let draggedPathInfo = null;
let isFlipAnimating = false;
let lastRenderedRulesFingerprint = null;
const pendingOverrides = new Map();
const pendingDestToggles = new Map();
const pendingReorders = new Map();
const expandedLbPools = new Set();
let collapsedCategories = new Set();
let bulkModeActive = false;
const selectedRuleIds = new Set();
let lastBulkAnchorRuleId = null;

export function isBulkModeActive() {
    return bulkModeActive;
}

export function setBulkModeActive(val) {
    bulkModeActive = Boolean(val);
    if (!bulkModeActive) lastBulkAnchorRuleId = null;
}

export function getSelectedRuleIds() {
    return Array.from(selectedRuleIds);
}

export function setSelectedRuleIds(ids) {
    selectedRuleIds.clear();
    if (Array.isArray(ids)) {
        ids.forEach(id => {
            if (id) selectedRuleIds.add(String(id));
        });
    }
}

export function clearSelectedRuleIds() {
    selectedRuleIds.clear();
    lastBulkAnchorRuleId = null;
}

/**
 * Returns visible rule IDs in DOM order, skipping cards inside collapsed category sections
 * so "Select All" and Shift+Click range selection only target visible rules.
 */
export function getVisibleRuleIdsInDom() {
    const cards = Array.from(document.querySelectorAll('#rulesContainer [id^="rule-card-"]'));
    return cards
        .filter(el => !el.closest(".rule-category-section.is-collapsed"))
        .map(el => {
            try {
                return decodeURIComponent(el.id.slice("rule-card-".length));
            } catch (_) {
                return "";
            }
        })
        .filter(Boolean);
}

/**
 * Toggles a rule's bulk selection state, supporting Shift+Click contiguous range selection.
 */
export function toggleRuleSelection(ruleId, event = null) {
    if (event) {
        event.stopPropagation();
    }
    const id = String(ruleId || "");
    if (!id) return;

    const isShift = Boolean(event && event.shiftKey && lastBulkAnchorRuleId && lastBulkAnchorRuleId !== id);
    if (isShift) {
        const visibleIds = getVisibleRuleIdsInDom();
        const aIdx = visibleIds.indexOf(lastBulkAnchorRuleId);
        const bIdx = visibleIds.indexOf(id);
        if (aIdx !== -1 && bIdx !== -1) {
            const [lo, hi] = aIdx < bIdx ? [aIdx, bIdx] : [bIdx, aIdx];
            const targetState = !selectedRuleIds.has(id);
            for (let i = lo; i <= hi; i += 1) {
                const rid = visibleIds[i];
                if (targetState) selectedRuleIds.add(rid);
                else selectedRuleIds.delete(rid);
                const cardEl = document.getElementById(`rule-card-${encodeInlineParam(rid)}`);
                if (cardEl) {
                    cardEl.classList.toggle("is-bulk-selected", targetState);
                    const chk = cardEl.querySelector(".rule-select-check input[type='checkbox']");
                    if (chk) chk.checked = targetState;
                }
            }
            lastBulkAnchorRuleId = id;
            if (typeof window !== "undefined" && typeof window.refreshBulkSelectionBar === "function") {
                window.refreshBulkSelectionBar();
            }
            return;
        }
    }

    if (selectedRuleIds.has(id)) {
        selectedRuleIds.delete(id);
    } else {
        selectedRuleIds.add(id);
    }
    lastBulkAnchorRuleId = id;
    const isSel = selectedRuleIds.has(id);
    const cardEl = document.getElementById(`rule-card-${encodeInlineParam(id)}`);
    if (cardEl) {
        cardEl.classList.toggle("is-bulk-selected", isSel);
        const chk = cardEl.querySelector(".rule-select-check input[type='checkbox']");
        if (chk) chk.checked = isSel;
    }
    if (typeof window !== "undefined" && typeof window.refreshBulkSelectionBar === "function") {
        window.refreshBulkSelectionBar();
    }
}

/**
 * Returns normalized 3rd-hop exit_target IP/host when destination uses `nftables_dsr_direct`, else "".
 * @param {Object} dest - Rule destination object
 * @returns {string} Trimmed exit_target or empty string
 */
function getDestExitTarget(dest) {
    if (!dest || String(dest.type || '').toLowerCase() !== 'nftables_dsr_direct' || !dest.exit_target) {
        return '';
    }
    return String(dest.exit_target).trim().replace(/^\[|\]$/g, '');
}

/**
 * Returns true iff `rule` has >= 2 enabled destinations and every enabled
 * destination is `nftables_dsr_direct` (passive always-on Exit mode).
 * @param {Object} rule - Forwarding rule object
 * @returns {boolean}
 */
export function isPassiveMultiIngressDsrDirectRule(rule) {
    if (!rule || !Array.isArray(rule.destinations)) return false;
    const enabledDests = rule.destinations.filter(d => d && d.enabled !== false);
    if (enabledDests.length < 2) return false;
    return enabledDests.every(d => String(d.type || '').toLowerCase().trim() === 'nftables_dsr_direct');
}

/**
 * Backward-compatible alias for `isPassiveMultiIngressDsrDirectRule`.
 */
export function isMultiIngressDsrDirectRule(rule) {
    return isPassiveMultiIngressDsrDirectRule(rule);
}

/**
 * Returns `{ target, port }` iff every enabled `nftables_dsr_direct` entry has a
 * non-empty `exit_target` and all share the exact same `(target, port)`.
 * @param {Object} rule - Forwarding rule object
 * @returns {{target: string, port: number}|null}
 */
export function getSharedDsrExit(rule) {
    if (!rule || !Array.isArray(rule.destinations)) return null;
    const enabledDirect = rule.destinations.filter(
        d => d && d.enabled !== false && String(d.type || '').toLowerCase().trim() === 'nftables_dsr_direct'
    );
    if (enabledDirect.length === 0) return null;
    const rulePort = parseInt(rule.port || 0, 10) || 0;
    let shared = null;
    for (const d of enabledDirect) {
        const rawExit = String(d.exit_target || '').trim().replace(/^\[|\]$/g, '').toLowerCase();
        if (!rawExit) return null;
        const exitPort = parseInt(d.exit_port || rulePort || 0, 10) || 0;
        if (exitPort <= 0 || exitPort > 65535) return null;
        if (!shared) {
            shared = { target: rawExit, port: exitPort };
        } else if (shared.target !== rawExit || shared.port !== exitPort) {
            return null;
        }
    }
    return shared;
}

/**
 * Formats bytes/sec into a compact human-readable rate string.
 * @param {number} bps - Bytes per second
 * @returns {string}
 */
export function formatCompactRate(bps) {
    const v = Number(bps || 0);
    if (!Number.isFinite(v) || v <= 0) return '0 B/s';
    if (v >= 1048576) return `${(v / 1048576).toFixed(1)} MB/s`;
    if (v >= 1024) {
        return v >= 102400 ? `${Math.round(v / 1024)} KB/s` : `${(v / 1024).toFixed(1)} KB/s`;
    }
    return `${Math.round(v)} B/s`;
}

/**
 * Counts duplicate single-ingress `nftables_dsr_direct` rule groups eligible for
 * `POST /api/rules/consolidate-dsr-direct`.
 * @param {Array<Object>} rulesList - Current forwarding rules
 * @returns {number}
 */
export function countConsolidatableDsrGroups(rulesList) {
    if (!Array.isArray(rulesList) || rulesList.length < 2) return 0;
    const groups = new Map();
    for (const r of rulesList) {
        if (!r || typeof r !== 'object') continue;
        if (r.port_range || (Array.isArray(r.excluded_ports) && r.excluded_ports.length > 0)) continue;
        const sp = parseInt(r.port || 0, 10) || 0;
        if (sp <= 0 || sp > 65535) continue;
        const proto = String(r.protocol || 'both').toLowerCase().trim();
        if (proto !== 'tcp' && proto !== 'both') continue;
        const enDests = (Array.isArray(r.destinations) ? r.destinations : []).filter(d => d && d.enabled !== false);
        if (enDests.length === 0) continue;
        if (!enDests.every(d => String(d.type || '').toLowerCase().trim() === 'nftables_dsr_direct')) continue;
        const sigs = new Set();
        let ok = true;
        for (const d of enDests) {
            const inIf = String(d.ingress_iface || '').trim();
            const spoof = String(d.spoof_ip || '').trim().replace(/^\[|\]$/g, '').toLowerCase();
            const exitT = String(d.exit_target || '').trim().replace(/^\[|\]$/g, '').toLowerCase();
            const tgt = String(d.target || '').trim().replace(/^\[|\]$/g, '');
            if (!inIf || !spoof || !tgt) {
                ok = false;
                break;
            }
            const exitP = exitT ? (parseInt(d.exit_port || sp, 10) || 0) : 0;
            if (exitT && (exitP <= 0 || exitP > 65535)) {
                ok = false;
                break;
            }
            sigs.add(`${spoof}|${exitT}|${exitP}`);
        }
        if (!ok || sigs.size !== 1) continue;
        const sig = Array.from(sigs)[0];
        const cat = String(r.category || '').trim().toLowerCase();
        const gkey = `${cat}|${sp}|${proto}|${sig}`;
        groups.set(gkey, (groups.get(gkey) || 0) + 1);
    }
    let count = 0;
    for (const sz of groups.values()) {
        if (sz >= 2) count += 1;
    }
    return count;
}

function updateMergeDsrButton(rulesList) {
    if (typeof document === "undefined") return;
    const btn = document.getElementById("btnMergeDsrRules");
    const label = document.getElementById("btnMergeDsrRulesLabel");
    if (!btn) return;
    const groupCount = countConsolidatableDsrGroups(rulesList);
    if (groupCount > 0) {
        btn.style.display = "";
        btn.title = t("dsr_merge.btn_title", {}, "Merge duplicate DSR Direct port rules into one always-on card");
        if (label) {
            label.textContent = t("dsr_merge.btn", { count: groupCount }, `Merge DSR (${groupCount})`);
        }
    } else {
        btn.style.display = "none";
    }
}

function formatSharedExitBadgeHtml(sharedExitInfo, rulePort = null) {
    if (!sharedExitInfo || !sharedExitInfo.target) return '';
    const hostDisp = String(sharedExitInfo.target).includes(':')
        ? `[${escapeHtml(sharedExitInfo.target)}]`
        : escapeHtml(sharedExitInfo.target);
    const portRaw = sharedExitInfo.port || '';
    const portDisp = escapeHtml(portRaw);
    const showPort = Boolean(portRaw) && (rulePort === null || rulePort === undefined || String(portRaw) !== String(rulePort));
    const addrShort = showPort ? `${hostDisp}:${portDisp}` : hostDisp;
    const addrFull = portRaw ? `${hostDisp}:${portDisp}` : hostDisp;
    const st = String(sharedExitInfo.status || 'unknown').toLowerCase();
    const lossVal = sharedExitInfo.packet_loss;
    const lossNum = (lossVal !== undefined && lossVal !== null) ? Math.round(Number(lossVal)) : null;
    const isDown = (st === 'failed' || st === 'critical' || st === 'down' || (lossNum !== null && lossNum >= 100));
    const isDegraded = !isDown && (st === 'degraded' || (lossNum !== null && lossNum > 0));
    const cls = isDown ? 'is-down' : (isDegraded ? 'is-degraded' : '');
    const latShort = (!isDown && sharedExitInfo.latency_ms !== null && sharedExitInfo.latency_ms !== undefined)
        ? `${Number(sharedExitInfo.latency_ms).toFixed(1)}ms`
        : '';
    const latFull = (!isDown && sharedExitInfo.latency_ms !== null && sharedExitInfo.latency_ms !== undefined)
        ? `${Number(sharedExitInfo.latency_ms).toFixed(1)} ms`
        : '';
    const lossShort = (lossNum !== null && (isDown || lossNum > 0)) ? `${lossNum}%` : '';
    const lossFull = (lossNum !== null) ? `${lossNum}%` : '';
    const label = isDown
        ? `${t("status.exit_down", {}, "DOWN")} · ${addrShort}${lossShort ? ` · ${lossShort}` : ''}`
        : `${addrShort}${latShort ? ` · ${latShort}` : ''}${lossShort ? ` · ${lossShort}` : ''}`;
    const fullLabel = isDown
        ? `${t("status.exit_down", {}, "EXIT DOWN")} · ${addrFull}${lossFull ? ` · ${lossFull}` : ''}`
        : `${t("rules.dsr_direct_shared_exit", { host: hostDisp, port: portDisp }, `Exit ${addrFull}`)}${latFull ? ` · ${latFull}` : ''}${lossFull ? ` · ${lossFull}` : ''}`;
    const tip = sharedExitInfo.reason ? `${fullLabel} — ${String(sharedExitInfo.reason)}` : fullLabel;
    return `<span class="exit-health-pill ${cls}" title="${escapeHtml(tip)}">${label}</span>`;
}

function getTargetIpRuleCountMap(rulesList) {
    const counts = new Map();
    (Array.isArray(rulesList) ? rulesList : []).forEach(r => {
        const seen = new Set();
        (Array.isArray(r.destinations) ? r.destinations : []).forEach(d => {
            const t = String(d.target || "").trim().replace(/^\[|\]$/g, "").toLowerCase();
            if (t && !seen.has(t)) {
                seen.add(t);
                counts.set(t, (counts.get(t) || 0) + 1);
            }
            if (d.lb_enabled && Array.isArray(d.lb_targets)) {
                d.lb_targets.forEach(m => {
                    const mt = String((m && m.target) || "").trim().replace(/^\[|\]$/g, "").toLowerCase();
                    if (mt && !seen.has(mt)) {
                        seen.add(mt);
                        counts.set(mt, (counts.get(mt) || 0) + 1);
                    }
                });
            }
        });
    });
    return counts;
}

if (typeof window !== "undefined") {
    window.toggleLbPoolExpand = function (poolKey) {
        if (!poolKey) return;
        if (expandedLbPools.has(poolKey)) {
            expandedLbPools.delete(poolKey);
        } else {
            expandedLbPools.add(poolKey);
        }
        renderRules(currentRules, lastRuntime);
    };
}
try {
    const savedCollapsed = JSON.parse(localStorage.getItem("xfwd_collapsed_cats") || "[]");
    if (Array.isArray(savedCollapsed)) collapsedCategories = new Set(savedCollapsed.map(String));
} catch (_) {
    collapsedCategories = new Set();
}

function saveCollapsedCategories() {
    try {
        localStorage.setItem("xfwd_collapsed_cats", JSON.stringify(Array.from(collapsedCategories)));
    } catch (_) {}
}

function getEyeIconSvg(isCollapsed) {
    if (isCollapsed) {
        return `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/><path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/><line x1="1" y1="1" x2="23" y2="23"/></svg>`;
    }
    return `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>`;
}

export function toggleCategoryVisibility(catKey, btnEl) {
    const key = String(catKey || "");
    const willCollapse = !collapsedCategories.has(key);
    if (willCollapse) {
        collapsedCategories.add(key);
    } else {
        collapsedCategories.delete(key);
    }
    saveCollapsedCategories();
    const section = btnEl ? btnEl.closest(".rule-category-section") : null;
    if (section) {
        section.classList.toggle("is-collapsed", willCollapse);
    }
    if (btnEl) {
        btnEl.innerHTML = getEyeIconSvg(willCollapse);
        const tipText = willCollapse
            ? t("rules.toggle_cat_show", {}, "Show category ports")
            : t("rules.toggle_cat_hide", {}, "Hide category ports");
        btnEl.title = tipText;
        btnEl.setAttribute("aria-expanded", willCollapse ? "false" : "true");
    }
}

export async function deleteCategoryRules(catKey, fetchStatusCallback) {
    if (!Array.isArray(currentRules)) return;
    const isUncat = (catKey === "__uncategorized__");
    const categoryRules = currentRules.filter(r => {
        const cat = (r.category || "").trim();
        return isUncat ? !cat : cat === catKey;
    });
    if (categoryRules.length === 0) {
        showToast("No rules found in this category", "warning");
        return;
    }
    const catName = isUncat ? t("rules.uncategorized", {}, "Uncategorized") : catKey;
    const confirmed = await askConfirm(
        t("confirm.delete_category_title", {}, "Delete Category Ports?"),
        t("confirm.delete_category_msg", { count: categoryRules.length, cat: catName }, `Delete all ${categoryRules.length} ports in '${catName}'? Forwarding on these ports will stop immediately.`),
        { confirmText: t("confirm.delete_category_btn", {}, "Delete All"), variant: "danger" }
    );
    if (!confirmed) return;

    const ruleIds = categoryRules.map(r => getRuleId(r)).filter(Boolean);
    const catSection = Array.from(document.querySelectorAll(".rule-category-section"))
        .find(el => el.dataset.cat === String(catKey));
    if (catSection) catSection.classList.add("is-pending-delete");

    try {
        const res = await fetch(`${API_BASE}/rules/bulk-delete`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ rule_ids: ruleIds })
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.ok) {
            collapsedCategories.delete(String(catKey));
            saveCollapsedCategories();
            if (catSection) {
                catSection.style.maxHeight = `${catSection.offsetHeight}px`;
                void catSection.offsetHeight;
                catSection.classList.remove("is-pending-delete");
                catSection.classList.add("is-deleting");
                await new Promise(resolve => setTimeout(resolve, 360));
            }
            showToast(`Deleted ${data.deleted_count || ruleIds.length} ports from '${catName}'`, "success");
            if (fetchStatusCallback) await fetchStatusCallback();
        } else {
            if (catSection) catSection.classList.remove("is-pending-delete");
            showToast(data.error || "Failed to delete category rules", "error");
        }
    } catch (e) {
        if (catSection) catSection.classList.remove("is-pending-delete");
        showToast("Network error while deleting category", "error");
    }
}

let _renameSourceCatKey = null;
let _renameFetchStatusCb = null;

/**
 * Validates and trims a category name against reserved names, max length (48),
 * and HTML/shell injection characters before submitting to the API.
 * @param {string} rawVal - Raw category input string
 * @returns {{ok: boolean, value: string, error: string}}
 */
function validateCategoryNameClient(rawVal) {
    const trimmed = String(rawVal || "").trim();
    if (trimmed === "__uncategorized__") {
        return { ok: false, value: trimmed, error: t("modal.rename_cat_err_reserved", {}, "Reserved category name is not allowed.") };
    }
    if (trimmed.length > 48) {
        return { ok: false, value: trimmed, error: "Category name must not exceed 48 characters" };
    }
    for (let i = 0; i < trimmed.length; i++) {
        const ch = trimmed[i];
        if (trimmed.charCodeAt(i) < 32 || "<>\";`$\\".includes(ch)) {
            return { ok: false, value: trimmed, error: t("modal.rename_cat_err_chars", {}, 'Category name cannot contain < > " ; ` $ \\ or control characters.') };
        }
    }
    return { ok: true, value: trimmed, error: "" };
}

function getCategoryRuleCount(catValue) {
    if (!Array.isArray(currentRules)) return 0;
    const target = String(catValue || "").trim();
    return currentRules.filter(r => String((r && r.category) || "").trim() === target).length;
}

function updateRenameCategoryPreview() {
    const input = document.getElementById("renameCategoryInput");
    const noticeEl = document.getElementById("renameCatNotice");
    const errEl = document.getElementById("renameCatError");
    const saveBtn = document.getElementById("btnSaveRenameCategory");
    if (!input) return;

    const oldCat = (_renameSourceCatKey === "__uncategorized__") ? "" : String(_renameSourceCatKey || "").trim();
    const check = validateCategoryNameClient(input.value);
    const newCat = check.value;
    const movingCount = getCategoryRuleCount(oldCat);

    if (errEl) {
        if (!check.ok) {
            errEl.textContent = check.error;
            errEl.style.display = "block";
        } else {
            errEl.textContent = "";
            errEl.style.display = "none";
        }
    }

    const existingCount = (check.ok && newCat && newCat !== oldCat) ? getCategoryRuleCount(newCat) : 0;
    const isMerge = existingCount > 0;
    const isMovingToUncat = check.ok && !newCat && Boolean(oldCat);

    if (noticeEl) {
        if (isMerge) {
            noticeEl.className = "rename-cat-notice is-merge";
            noticeEl.textContent = t(
                "modal.rename_cat_merge_notice",
                { target: newCat, count: existingCount, moving: movingCount },
                `Category '${newCat}' already has ${existingCount} port(s). Saving will merge all ${movingCount} port(s) into '${newCat}'.`
            );
            noticeEl.style.display = "block";
        } else if (isMovingToUncat) {
            noticeEl.className = "rename-cat-notice";
            noticeEl.textContent = t(
                "modal.rename_cat_uncat_notice",
                { count: movingCount },
                `All ${movingCount} port(s) in this category will be moved to Uncategorized.`
            );
            noticeEl.style.display = "block";
        } else {
            noticeEl.style.display = "none";
            noticeEl.textContent = "";
        }
    }

    if (saveBtn) {
        saveBtn.textContent = isMerge
            ? t("modal.rename_cat_merge", {}, "Merge & Rename")
            : t("modal.rename_cat_save", {}, "Save Name");
    }
}

/**
 * Opens the Rename Category modal pre-populated for the selected category (or uncategorized group).
 * @param {string} catKey - Category name or "__uncategorized__" sentinel
 */
export function openRenameCategoryModal(catKey) {
    const modal = document.getElementById("renameCategoryModal");
    const input = document.getElementById("renameCategoryInput");
    const subtitle = document.getElementById("renameCatSubtitle");
    const errEl = document.getElementById("renameCatError");
    if (!modal || !input) return;

    updateCategoryDatalist(currentRules);

    _renameSourceCatKey = String(catKey || "__uncategorized__");
    const isUncat = (_renameSourceCatKey === "__uncategorized__");
    const oldCat = isUncat ? "" : _renameSourceCatKey.trim();
    const count = getCategoryRuleCount(oldCat);
    const catDisplay = isUncat ? t("rules.uncategorized", {}, "Uncategorized") : oldCat;

    if (subtitle) {
        subtitle.textContent = t("modal.rename_cat_subtitle", { cat: catDisplay, count }, `Updating '${catDisplay}' (${count} Ports)`);
    }
    if (errEl) {
        errEl.textContent = "";
        errEl.style.display = "none";
    }
    input.value = oldCat;
    updateRenameCategoryPreview();
    modal.classList.add("show");
    setTimeout(() => {
        input.focus();
        input.select();
    }, 30);
}

/** Closes the Rename Category modal and clears active target state. */
export function closeRenameCategoryModal() {
    const modal = document.getElementById("renameCategoryModal");
    if (modal) modal.classList.remove("show");
    _renameSourceCatKey = null;
}

function initRenameCategoryControls(fetchStatusCallback) {
    _renameFetchStatusCb = fetchStatusCallback;
    const modal = document.getElementById("renameCategoryModal");
    const form = document.getElementById("renameCategoryForm");
    const input = document.getElementById("renameCategoryInput");
    const btnClose = document.getElementById("btnCloseRenameCategory");
    const btnCancel = document.getElementById("btnCancelRenameCategory");
    const saveBtn = document.getElementById("btnSaveRenameCategory");
    const errEl = document.getElementById("renameCatError");

    if (modal && modal.dataset.boundRenameModal) return;
    if (modal) modal.dataset.boundRenameModal = "1";

    if (btnClose) btnClose.addEventListener("click", closeRenameCategoryModal);
    if (btnCancel) btnCancel.addEventListener("click", closeRenameCategoryModal);
    if (input) input.addEventListener("input", updateRenameCategoryPreview);

    if (modal) {
        modal.addEventListener("click", (e) => {
            if (e.target === modal) closeRenameCategoryModal();
        });
    }
    document.addEventListener("keydown", (e) => {
        if (e.key === "Escape" && modal && modal.classList.contains("show")) {
            closeRenameCategoryModal();
        }
    });

    if (form && !form.dataset.boundRename) {
        form.dataset.boundRename = "1";
        form.addEventListener("submit", async (e) => {
            e.preventDefault();
            if (!input || _renameSourceCatKey === null) return;

            const oldKey = String(_renameSourceCatKey);
            const oldCat = (oldKey === "__uncategorized__") ? "" : oldKey.trim();
            const check = validateCategoryNameClient(input.value);
            const showErr = (msg) => {
                if (errEl) {
                    errEl.textContent = msg;
                    errEl.style.display = "block";
                }
            };

            if (!check.ok) {
                showErr(check.error);
                return;
            }
            const newCat = check.value;
            if (!oldCat && !newCat) {
                showErr(t("modal.rename_cat_err_empty", {}, "Please enter a category name for uncategorized ports."));
                return;
            }
            if (oldCat === newCat) {
                showErr(t("modal.rename_cat_err_same", {}, "New name is identical to the current category."));
                return;
            }

            if (saveBtn) saveBtn.disabled = true;
            try {
                const res = await fetch(`${API_BASE}/categories/rename`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        old_category: oldCat,
                        new_category: newCat,
                        allow_merge: true
                    })
                });
                const data = await res.json().catch(() => ({}));
                if (res.ok && data.ok) {
                    if (collapsedCategories.has(oldKey)) {
                        collapsedCategories.delete(oldKey);
                        collapsedCategories.add(newCat || "__uncategorized__");
                        saveCollapsedCategories();
                    }
                    const oldLabel = oldCat || t("rules.uncategorized", {}, "Uncategorized");
                    const nextLabel = newCat || t("rules.uncategorized", {}, "Uncategorized");
                    const count = data.updated_count || 0;
                    closeRenameCategoryModal();
                    showToast(
                        data.merged
                            ? t("rules.rename_cat_merged", { old: oldLabel, next: nextLabel, count }, `Merged ${count} ports from '${oldLabel}' into '${nextLabel}'`)
                            : t("rules.rename_cat_success", { old: oldLabel, next: nextLabel, count }, `Renamed category '${oldLabel}' to '${nextLabel}' (${count} ports)`),
                        "success"
                    );
                    if (typeof _renameFetchStatusCb === "function") {
                        await _renameFetchStatusCb();
                    }
                } else {
                    showErr(data.error || "Failed to rename category");
                }
            } catch (_) {
                showErr("Network error while renaming category");
            } finally {
                if (saveBtn) saveBtn.disabled = false;
            }
        });
    }
}

function getPrioTagClass(prio) {
    if (prio === 1) return "prio-tag-1";
    if (prio === 2) return "prio-tag-2";
    if (prio === 3) return "prio-tag-3";
    return "prio-tag-other";
}

function formatDestTypeLabel(destType) {
    const s = String(destType || "haproxy").toLowerCase();
    if (s === "nftables_dsr") return "DSR CLASSIC · IRAN";
    if (s === "nftables_dsr_relay") return "DSR CLASSIC · OUTSIDE";
    if (s === "nftables_dsr_synack") return "DSR HYBRID · IRAN";
    if (s === "nftables_dsr_direct") return "DSR HYBRID · OUTSIDE";
    return s.toUpperCase();
}

function formatLbAlgoShort(lbMode) {
    const m = String(lbMode || "ip_hash").toLowerCase();
    if (m === "least_conn") return "Least Conn";
    if (m === "round_robin") return "Round-Robin";
    if (m === "random") return "Random";
    return "IP Hash";
}

export function sortRulesList(rulesList, sortMode, rulesState) {
    if (!Array.isArray(rulesList)) return [];
    const copy = [...rulesList];

    copy.sort((a, b) => {
        const portA = parseInt(a.port, 10) || 0;
        const portB = parseInt(b.port, 10) || 0;

        if (sortMode === "port_desc") return portB - portA;
        if (sortMode === "port_asc") return portA - portB;

        if (sortMode === "created_desc") {
            const timeA = parseFloat(a.created_at) || 0;
            const timeB = parseFloat(b.created_at) || 0;
            return timeB - timeA;
        }
        if (sortMode === "created_asc") {
            const timeA = parseFloat(a.created_at) || 0;
            const timeB = parseFloat(b.created_at) || 0;
            return timeA - timeB;
        }

        if (sortMode === "category") {
            const catCmp = compareCategoryKeys(a.category, b.category);
            if (catCmp !== 0) return catCmp;
            return portA - portB;
        }

        if (sortMode === "health") {
            const rStateA = rulesState ? (rulesState[getRuleId(a)] || {}) : {};
            const rStateB = rulesState ? (rulesState[getRuleId(b)] || {}) : {};
            const statA = (rStateA.dest_stats && rStateA.dest_stats[`prio_${a.active_priority || 1}`]) || {};
            const statB = (rStateB.dest_stats && rStateB.dest_stats[`prio_${b.active_priority || 1}`]) || {};

            const isDownA = statA.status === 'failed' || statA.status === 'down';
            const isDownB = statB.status === 'failed' || statB.status === 'down';
            if (isDownA && !isDownB) return -1;
            if (!isDownA && isDownB) return 1;
            return portA - portB;
        }

        return portA - portB;
    });
    return copy;
}

export function updateCategoryDatalist(rules) {
    const datalist = document.getElementById("categoryDatalist");
    const catInput = document.getElementById("formCategory");
    if (!datalist || !Array.isArray(rules)) return;
    const categories = new Set();
    rules.forEach(r => {
        if (r && r.category && String(r.category).trim()) {
            categories.add(String(r.category).trim());
        }
    });

    if (categories.size === 0) {
        datalist.innerHTML = "";
        if (catInput) {
            catInput.removeAttribute("list");
        }
    } else {
        datalist.innerHTML = Array.from(categories)
            .sort(compareNatural)
            .map(cat => `<option value="${escapeHtml(cat)}"></option>`)
            .join("");
        if (catInput) {
            catInput.setAttribute("list", "categoryDatalist");
        }
    }
}

export function computeRulesFingerprint(filteredRules, rulesState) {
    const ktcLive = lastRuntime?.dsr_exit_tc || {};
    const ktcPortsSig = Array.isArray(ktcLive.ports) ? ktcLive.ports.join(',') : '';
    const ktcEntriesSig = Array.isArray(ktcLive.entries)
        ? ktcLive.entries.map(e => `${e.tunnel_ip}:${e.backend_port}`).sort().join(',')
        : '';
    const globalDsrEngSig = String(getGlobalFailoverConfigCache()?.default_dsr_exit_engine || 'haproxy');
    const dsrAct = lastRuntime?.dsr_ingress_activity || {};
    const dsrActSig = Object.keys(dsrAct).sort().map(p => {
        const ifMap = dsrAct[p] || {};
        return `${p}:${Object.keys(ifMap).sort().map(iface => {
            const e = ifMap[iface] || {};
            const live = Boolean(e.is_live);
            const rateBucket = live ? formatCompactRate(e.rx_bps) : 'idle';
            return `${iface}=${live ? 1 : 0}:${rateBucket}`;
        }).join(',')}`;
    }).join('|');
    const parts = [
        `v:${currentViewMode}`,
        `s:${currentSort}`,
        `f:${activeFilter}`,
        `q:${searchQuery}`,
        `len:${filteredRules.length}`,
        `ktc:${globalDsrEngSig}:${ktcLive.active ? 1 : 0}:${ktcPortsSig}:${ktcEntriesSig}:${ktcLive.warning || ''}`,
        `dact:${dsrActSig}`
    ];
    filteredRules.forEach(r => {
        const id = getRuleId(r);
        const st = rulesState[id] || {};
        const activePrio = r.active_priority || 1;
        const ds = (st.dest_stats && st.dest_stats[`prio_${activePrio}`]) || {};
        const destSummary = (r.destinations || []).map(d => {
            const dStat = (st.dest_stats && st.dest_stats[`prio_${d.priority}`]) || {};
            const dLive = Boolean(dStat.ingress_live);
            const dRate = dLive ? formatCompactRate(dStat.ingress_rx_bps) : 'idle';
            const lbList = (d.lb_enabled && Array.isArray(d.lb_targets))
                ? d.lb_targets.map(m => `${m.target}:${m.port_range || m.port || ''}:${m.weight || 1}:${m.tunnel_iface || ''}:${m.enabled !== false}`).join(',')
                : '';
            const mStats = Array.isArray(dStat.lb_members)
                ? dStat.lb_members.map(ms => `${ms.target}:${ms.active_in_pool}:${ms.status}:${ms.latency_ms}`).join(',')
                : '';
            return `${d.priority}:${d.type || ''}:${d.target}:${d.port}:${d.spoof_ip || ''}:${d.ingress_iface || ''}:${d.tunnel_iface || ''}:${d.snat_ip || ''}:${d.exit_target || ''}:${d.exit_port || ''}:${d.dsr_exit_engine || 'inherit'}:${d.enabled !== false}:${Boolean(d.lb_enabled)}:${d.lb_mode || ''}:${dStat.iface_up === false ? 0 : 1}:${dLive ? 1 : 0}:${dRate}:${dStat.status || ''}:${dStat.latency_ms || ''}:${lbList}:${mStats}`;
        }).join('|');
        const se = st.shared_exit || null;
        const seSig = se ? `${se.target}:${se.port}:${se.status || ''}:${se.latency_ms || ''}:${se.packet_loss || 0}` : '';
        const polSig = `${r.failover_policy || 'inherit'}:${JSON.stringify(r.failover_params || {})}:${r.max_primary_latency_ms || ''}:${st.effective_policy || ''}`;
        parts.push(`${id}:${r.port}:${activePrio}:${r.force_override || 0}:${r.category || ''}:${polSig}:${ds.status || ''}:${ds.latency_ms || ''}:${seSig}:${destSummary}`);
    });
    return parts.join(';');
}

export function handlePathDragStart(e, ruleId, index) {
    if (e.target.closest("button, .btn-copy, .btn-path-test, input, select, a")) {
        e.preventDefault();
        return;
    }
    draggedPathInfo = { ruleId, index };
    e.dataTransfer.effectAllowed = "move";
    try {
        e.dataTransfer.setData("text/plain", JSON.stringify({ ruleId, index }));
    } catch (_) {}
    const box = e.currentTarget;
    setTimeout(() => {
        if (box) box.classList.add("is-dragging");
    }, 0);
}

export function handlePathDragOver(e, ruleId, index) {
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    if (!draggedPathInfo) return;
    if (draggedPathInfo.ruleId === ruleId && draggedPathInfo.index !== index) {
        const box = e.currentTarget;
        if (box && !box.classList.contains("drag-over")) {
            box.classList.add("drag-over");
        }
    }
}

export function handlePathDragLeave(e) {
    const box = e.currentTarget;
    if (box && !box.contains(e.relatedTarget)) {
        box.classList.remove("drag-over");
    }
}

export function handlePathDragEnd(e) {
    document.querySelectorAll(".path-box").forEach(el => {
        el.classList.remove("is-dragging");
        el.classList.remove("drag-over");
    });
    draggedPathInfo = null;
}

export async function handlePathDrop(e, ruleId, toIndex) {
    e.preventDefault();
    e.stopPropagation();
    document.querySelectorAll(".path-box").forEach(el => {
        el.classList.remove("is-dragging");
        el.classList.remove("drag-over");
    });

    if (!draggedPathInfo) return;
    const fromRuleId = draggedPathInfo.ruleId;
    const fromIndex = draggedPathInfo.index;
    draggedPathInfo = null;

    if (fromRuleId !== ruleId || fromIndex === toIndex) return;

    const rule = (currentRules || []).find(r => getRuleId(r) === ruleId);
    if (!rule || !rule.destinations) return;

    const prevDests = [...rule.destinations];
    const dests = [...rule.destinations].sort((a, b) => (a.priority || 1) - (b.priority || 1));
    if (fromIndex < 0 || toIndex < 0 || fromIndex >= dests.length || toIndex >= dests.length) return;

    const cardSelector = `#rule-card-${CSS.escape(encodeInlineParam(ruleId))}`;
    const oldCardEl = document.querySelector(cardSelector);
    const oldRectsByOrigIdx = new Map();
    if (oldCardEl) {
        oldCardEl.querySelectorAll(".path-box[data-prio]").forEach((el, idx) => {
            oldRectsByOrigIdx.set(idx, el.getBoundingClientRect().top);
        });
    }

    const indexed = dests.map((d, idx) => ({ d, origIdx: idx }));
    const [movedItem] = indexed.splice(fromIndex, 1);
    indexed.splice(toIndex, 0, movedItem);
    const reorderedDests = indexed.map((item, i) => ({ ...item.d, priority: i + 1 }));
    rule.destinations = reorderedDests;

    pendingReorders.set(ruleId, {
        destinations: reorderedDests,
        inFlight: true,
        ts: Date.now()
    });

    // Update only the affected card in-place (no full-page DOM wipe!)
    if (oldCardEl) {
        const tmp = document.createElement("div");
        const rulesState = (lastRuntime && lastRuntime.rules_state) ? lastRuntime.rules_state : {};
        tmp.innerHTML = renderRuleCard(rule, rulesState).trim();
        const freshCard = tmp.firstElementChild;
        if (freshCard) {
            const oldGrid = oldCardEl.querySelector(".paths-grid");
            const newGrid = freshCard.querySelector(".paths-grid");
            if (oldGrid && newGrid) {
                oldGrid.innerHTML = newGrid.innerHTML;
            }
            oldCardEl.classList.add("is-reordering");
            const newBoxes = Array.from(oldCardEl.querySelectorAll(".path-box[data-prio]"));
            isFlipAnimating = true;
            newBoxes.forEach((box, newIdx) => {
                const origIdx = indexed[newIdx] ? indexed[newIdx].origIdx : newIdx;
                const oldTop = oldRectsByOrigIdx.get(origIdx);
                if (oldTop !== undefined) {
                    const deltaY = oldTop - box.getBoundingClientRect().top;
                    if (Math.abs(deltaY) > 1) {
                        box.style.transition = "none";
                        box.style.transform = `translateY(${deltaY}px)`;
                    }
                }
            });

            void oldCardEl.offsetHeight;
            requestAnimationFrame(() => {
                newBoxes.forEach(box => {
                    box.style.transition = "transform 0.34s cubic-bezier(0.22, 1, 0.36, 1)";
                    box.style.transform = "translateY(0)";
                });
                setTimeout(() => {
                    newBoxes.forEach(box => {
                        box.style.transition = "";
                        box.style.transform = "";
                    });
                    isFlipAnimating = false;
                }, 360);
            });

            const movedBox = oldCardEl.querySelector(`.path-box[data-prio="${toIndex + 1}"]`);
            if (movedBox) movedBox.classList.add("is-pending");
        }
    } else {
        renderRules(currentRules, lastRuntime);
    }

    try {
        const res = await fetch(`${API_BASE}/rule`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(rule)
        });
        const data = await res.json().catch(() => ({}));
        const activeCardEl = document.querySelector(cardSelector);
        if (activeCardEl) {
            activeCardEl.classList.remove("is-reordering");
            activeCardEl.querySelectorAll(".path-box.is-pending").forEach(b => b.classList.remove("is-pending"));
        }
        if (res.ok && data.ok) {
            pendingReorders.set(ruleId, {
                destinations: reorderedDests,
                inFlight: false,
                ts: Date.now()
            });
            const settledBox = activeCardEl?.querySelector(`.path-box[data-prio="${toIndex + 1}"]`);
            if (settledBox) {
                settledBox.classList.add("is-saved");
                setTimeout(() => settledBox.classList.remove("is-saved"), 1100);
            }
            showToast(`Reordered: #${fromIndex + 1} -> #${toIndex + 1}`, "success");
        } else {
            pendingReorders.delete(ruleId);
            rule.destinations = prevDests;
            renderRules(currentRules, lastRuntime);
            showToast(data.error || "Failed to save reordered priority", "error");
        }
    } catch (_) {
        pendingReorders.delete(ruleId);
        const activeCardEl = document.querySelector(cardSelector);
        if (activeCardEl) {
            activeCardEl.classList.remove("is-reordering");
            activeCardEl.querySelectorAll(".path-box.is-pending").forEach(b => b.classList.remove("is-pending"));
        }
        rule.destinations = prevDests;
        renderRules(currentRules, lastRuntime);
        showToast("Network error reordering priority", "error");
    }
}

export function renderRuleCard(rule, rulesState, ipCountsMap = null) {
    const ruleId = getRuleId(rule);
    const encodedId = encodeInlineParam(ruleId);
    const rState = (rulesState && rulesState[ruleId]) ? rulesState[ruleId] : {};
    const destStats = rState.dest_stats || {};
    const activePriority = rule.active_priority || 1;
    const forceOverride = rule.force_override || 0;
    const isBulkSelected = selectedRuleIds.has(ruleId);
    const countsMap = ipCountsMap || getTargetIpRuleCountMap(currentRules);

    const sortedDests = (rule.destinations && rule.destinations.length > 0)
        ? [...rule.destinations].sort((a, b) => (a.priority || 1) - (b.priority || 1))
        : [{ priority: 1, type: 'haproxy', target: 'Not configured', port: rule.port }];
    const isPassiveMulti = isPassiveMultiIngressDsrDirectRule(rule);
    const multiDirectEnabledCount = isPassiveMulti
        ? sortedDests.filter(d => d.enabled !== false).length
        : 0;
    const localSharedExit = isPassiveMulti ? getSharedDsrExit(rule) : null;
    const sharedExitInfo = localSharedExit
        ? ((rState.shared_exit && String(rState.shared_exit.target || '').toLowerCase() === localSharedExit.target && Number(rState.shared_exit.port) === localSharedExit.port)
            ? rState.shared_exit
            : { target: localSharedExit.target, port: localSharedExit.port, status: 'unknown', reason: '', latency_ms: null, packet_loss: 0 })
        : null;
    const passiveLiveCount = isPassiveMulti
        ? sortedDests.reduce((acc, d, idx) => {
            if (d.enabled === false) return acc;
            const st = destStats[`prio_${d.priority || (idx + 1)}`] || {};
            return acc + (st.iface_up !== false && st.ingress_live ? 1 : 0);
        }, 0)
        : 0;

    const copyPortSvg = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2.5" ry="2.5"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>`;
    const bulkIpSvg = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg>`;

    const pathsHtml = sortedDests.map((dest, destIndex) => {
        const prio = dest.priority || (destIndex + 1);
        const isPrimary = prio === 1;
        const isActive = prio === activePriority;
        const isFailover = isActive && !isPrimary;
        const isForcedThis = forceOverride === prio;
        const isEnabled = dest.enabled !== undefined ? Boolean(dest.enabled) : true;
        const isDsrDirect = String(dest.type || '').toLowerCase() === 'nftables_dsr_direct';
        const isArmedDirect = Boolean(isPassiveMulti && isEnabled && isDsrDirect);

        const stat = destStats[`prio_${prio}`] || {};
        const ifaceUp = isDsrDirect ? (stat.iface_up !== false) : true;
        const isLiveIngress = isDsrDirect && isEnabled && ifaceUp && Boolean(stat.ingress_live);
        const rxBps = Number(stat.ingress_rx_bps || 0);
        const rateText = formatCompactRate(rxBps);
        const isHealthy = (stat.status === 'healthy');
        const isDown = (!ifaceUp) || (stat.status === 'failed' || stat.status === 'down' || (stat.packet_loss !== undefined && parseInt(stat.packet_loss) >= 100));

        let statusLabel = t("status.standby", {}, 'Standby');
        let statusClass = 'status-standby';
        if (!isEnabled) {
            statusLabel = t("status.off", {}, 'Off');
            statusClass = 'status-disabled';
        } else if (isArmedDirect) {
            if (!ifaceUp) {
                statusLabel = t("status.iface_down", {}, 'IFACE DOWN');
                statusClass = 'status-failed';
            } else if (isLiveIngress) {
                statusLabel = `${t("status.live", {}, 'LIVE')} · ${rateText}`;
                statusClass = 'status-live';
            } else {
                statusLabel = `${t("status.armed", {}, 'ARMED')} · ${t("status.idle", {}, 'Idle')}`;
                statusClass = 'status-armed';
            }
        } else if (isDsrDirect && !ifaceUp) {
            statusLabel = t("status.iface_down", {}, 'IFACE DOWN');
            statusClass = 'status-failed';
        } else if (isActive && !isDown) {
            statusLabel = isForcedThis ? t("status.forced", {}, 'Forced') : t("status.active", {}, 'Active');
            statusClass = isForcedThis ? 'status-degraded' : 'status-healthy';
        } else if (isHealthy) {
            statusLabel = t("status.healthy", {}, 'Healthy');
            statusClass = 'status-healthy';
        } else if (isDown) {
            statusLabel = t("status.down", {}, 'Down');
            statusClass = 'status-failed';
        } else if (stat.status === 'degraded') {
            statusLabel = t("status.degraded", {}, 'Degraded');
            statusClass = 'status-degraded';
        } else if (stat.status === 'critical') {
            statusLabel = t("status.critical", {}, 'Critical');
            statusClass = 'status-failed';
        } else if (stat.status) {
            statusLabel = String(stat.status);
        }

        const rawTarget = String(dest.target || '');
        const cleanTarget = rawTarget.toLowerCase().replace(/^\[|\]$/g, "");
        const rawExitTarget = getDestExitTarget(dest);
        const lossLookupTarget = (rawExitTarget || rawTarget).toLowerCase().replace(/^\[|\]$/g, "");
        const lossInfo = (stat && stat.loss_50) || (lastLatestLoss && lastLatestLoss[lossLookupTarget]) || null;
        const loss50Badge = formatLoss50Badge(lossInfo, stat.packet_loss);
        const targetDisplay = rawTarget.includes(':') ? `[${escapeHtml(rawTarget)}]` : escapeHtml(rawTarget);
        const latencyBadge = formatLatencyBadge(stat);

        const isDegraded = (stat.status === 'degraded');
        const isProblem = isDown || isDegraded || (stat.status === 'critical');
        const fullReason = (stat.reason && (isProblem || !ifaceUp)) ? String(stat.reason) : '';
        const conciseReason = fullReason ? formatConciseReason(fullReason) : '';
        const commentText = escapeHtml(dest.comment || '');
        let metaText = '';
        if (conciseReason && (!localSharedExit || !ifaceUp)) {
            const prefix = commentText ? `${commentText} · ` : '';
            const reasonClass = isDown ? 'text-rose' : 'text-amber';
            metaText = `<span class="${reasonClass}" title="${escapeHtml(fullReason)}">${prefix}${escapeHtml(conciseReason)}</span>`;
        } else if (commentText) {
            metaText = commentText;
        }

        const pathBoxClasses = ['path-box'];
        if (!isEnabled) {
            pathBoxClasses.push('is-disabled');
        } else if (isArmedDirect) {
            if (!ifaceUp) pathBoxClasses.push('is-down');
            else if (isLiveIngress) pathBoxClasses.push('is-live');
            else pathBoxClasses.push('is-armed');
        } else {
            if (isActive) {
                pathBoxClasses.push(isFailover ? 'is-failover' : 'is-active');
            }
            if (isDown) {
                pathBoxClasses.push('is-down');
            }
        }

        const nodeClasses = ['timeline-node'];
        if (!isEnabled) {
            nodeClasses.push('is-disabled');
        } else if (isArmedDirect) {
            if (!ifaceUp) nodeClasses.push('is-down');
            else if (isLiveIngress) nodeClasses.push('is-live');
            else nodeClasses.push('is-armed');
        } else if (isActive) {
            nodeClasses.push(isForcedThis ? 'is-forced' : 'is-active');
        } else if (isDown) {
            nodeClasses.push('is-down');
        }

        const showTimeline = sortedDests.length > 1;
        const canForceClick = showTimeline && isEnabled && !isPassiveMulti;
        const nodeAction = canForceClick
            ? `onclick="handleOverrideChange(decodeURIComponent('${encodedId}'), ${isForcedThis ? 0 : prio})"`
            : 'disabled';
        const nodeTitle = !isEnabled
            ? escapeHtml(t("status.off", {}, "Path is disabled"))
            : (isPassiveMulti
                ? escapeHtml(t("rules.dsr_direct_passive_node_tooltip", { prio }, `Passive always-on ingress #${prio}. Live traffic is detected automatically; manual override does not apply.`))
                : (showTimeline
                    ? (isForcedThis
                        ? escapeHtml(t("rules.auto_failover", {}, "Click to restore Auto"))
                        : escapeHtml(t("rules.force_prio", { prio }, `Click to Force #${prio}`)))
                    : `#${prio}`));

        const destPortText = escapeHtml(dest.port_range ? `${dest.port_range} (1:1)` : (dest.port || rule.port));
        const exitTargetDisplay = rawExitTarget ? (rawExitTarget.includes(':') ? `[${escapeHtml(rawExitTarget)}]` : escapeHtml(rawExitTarget)) : '';
        const exitPortText = rawExitTarget ? escapeHtml(dest.exit_port || rule.port) : '';
        const globalDsrEng = String(getGlobalFailoverConfigCache()?.default_dsr_exit_engine || 'haproxy').toLowerCase();
        const rawDestDsrEng = String(dest.dsr_exit_engine || 'inherit').toLowerCase();
        const effDsrEng = rawDestDsrEng === 'inherit' ? globalDsrEng : rawDestDsrEng;
        const isKtcBadge = Boolean(rawExitTarget && effDsrEng === 'kernel_tc' && !dest.proxy_protocol && !rawExitTarget.includes(':'));
        const ktcLive = lastRuntime?.dsr_exit_tc;
        const ktcLiveEntries = Array.isArray(ktcLive?.entries) ? ktcLive.entries : null;
        const ktcLivePorts = Array.isArray(ktcLive?.ports) ? ktcLive.ports.map(Number) : null;
        const destBackendPortNum = Number(dest.port || rule.port);
        const ktcIsActive = ktcLiveEntries
            ? ktcLiveEntries.some(e =>
                String(e.tunnel_ip || '').toLowerCase() === cleanTarget
                && Number(e.backend_port) === destBackendPortNum
            )
            : Boolean(ktcLivePorts && ktcLivePorts.includes(Number(rule.port)));
        const ktcIsFallback = Boolean(isKtcBadge && !ktcIsActive && ktcLive?.warning);
        const ktcBadgeHtml = isKtcBadge
            ? (ktcIsFallback
                ? `<span class="path-kv-item" title="${escapeHtml(ktcLive.warning)}"><span class="path-kv-k">eng:</span> <span class="path-kv-v" style="color:var(--accent-amber);">TC→HAProxy</span></span>`
                : `<span class="path-kv-item"><span class="path-kv-k">eng:</span> <span class="path-kv-v">TC-eBPF</span></span>`)
            : '';
        const metaKvItems = [
            dest.tunnel_iface ? `<span class="path-kv-item"><span class="path-kv-k">iface:</span> <span class="path-kv-v">${escapeHtml(dest.tunnel_iface)}</span></span>` : '',
            dest.ingress_iface ? `<span class="path-kv-item"><span class="path-kv-k">in:</span> <span class="path-kv-v">${escapeHtml(dest.ingress_iface)}</span></span>` : '',
            dest.spoof_ip ? `<span class="path-kv-item"><span class="path-kv-k">spoof:</span> <span class="path-kv-v">${escapeHtml(dest.spoof_ip)}</span></span>` : '',
            dest.proxy_protocol ? `<span class="path-kv-item"><span class="path-kv-k">proto:</span> <span class="path-kv-v">proxy-v2</span></span>` : '',
            ktcBadgeHtml
        ].filter(Boolean);
        const metaKvHtml = metaKvItems.length > 0
            ? `<div class="path-kv-list">${metaKvItems.join('<span class="path-kv-sep">·</span>')}</div>`
            : '';

        const isLbPool = Boolean(dest.lb_enabled && Array.isArray(dest.lb_targets) && dest.lb_targets.length > 0);
        const algoLabel = isLbPool ? formatLbAlgoShort(dest.lb_mode) : '';
        const lbRuntimeMembers = (isLbPool && Array.isArray(stat.lb_members) && stat.lb_members.length > 0)
            ? stat.lb_members
            : (isLbPool ? dest.lb_targets.map(m => ({
                target: m.target,
                port: m.port_range || m.port || rule.port,
                port_range: m.port_range || null,
                weight: m.weight || 1,
                tunnel_iface: m.tunnel_iface || '',
                comment: m.comment || '',
                enabled: m.enabled !== false,
                active_in_pool: m.enabled !== false,
                status: 'unknown',
                latency_ms: null,
                packet_loss: 0
            })) : []);
        const lbTotalEnabled = isLbPool ? lbRuntimeMembers.filter(m => m.enabled !== false).length : 0;
        const lbHealthyCount = isLbPool ? (stat.lb_healthy_count !== undefined ? stat.lb_healthy_count : lbRuntimeMembers.filter(m => m.enabled !== false && m.active_in_pool).length) : 0;
        const lbHealthCls = lbHealthyCount === 0 ? 'is-down' : (lbHealthyCount < lbTotalEnabled ? 'is-partial' : 'is-full');
        const lbPoolTip = isLbPool
            ? t("rules.lb_pool_tooltip", { algo: algoLabel, healthy: lbHealthyCount, total: lbTotalEnabled }, `Load-Balanced Pool (${algoLabel}) · ${lbHealthyCount}/${lbTotalEnabled} healthy nodes`)
            : '';

        let destBodyHtml = '';
        if (isLbPool) {
            const totalW = lbRuntimeMembers.reduce((acc, m) => acc + (m.enabled !== false ? (parseInt(m.weight || 1, 10) || 1) : 0), 0) || 1;
            const poolKey = `${ruleId}::${prio}`;
            const isExpanded = expandedLbPools.has(poolKey);
            const visibleLimit = 4;
            const visibleMembers = isExpanded ? lbRuntimeMembers : lbRuntimeMembers.slice(0, visibleLimit);
            const hiddenCount = Math.max(0, lbRuntimeMembers.length - visibleLimit);

            const memberRowsHtml = visibleMembers.map(m => {
                const mRawT = String(m.target || '');
                const mCleanT = mRawT.toLowerCase().replace(/^\[|\]$/g, "");
                const mDispT = mRawT.includes(':') ? `[${escapeHtml(mRawT)}]` : escapeHtml(mRawT);
                const mPortTxt = escapeHtml(m.port_range ? `${m.port_range} (1:1)` : (m.port || rule.port));
                const mEn = m.enabled !== false;
                const mDown = mEn && (m.status === 'failed' || m.status === 'down' || (m.packet_loss !== undefined && parseInt(m.packet_loss, 10) >= 100));
                const mDegraded = mEn && (m.status === 'degraded' || m.status === 'critical');
                const mPct = mEn ? Math.round(((parseInt(m.weight || 1, 10) || 1) / totalW) * 100) : 0;
                const mDotCls = !mEn ? 'is-off' : (mDown ? 'is-down' : (mDegraded ? 'is-degraded' : (m.active_in_pool ? 'is-up' : 'is-standby')));
                const mLossInfo = m.loss_50 || (lastLatestLoss && lastLatestLoss[mCleanT]) || null;
                const mLatBadge = mEn ? formatLatencyBadge(m) : `<span class="latency-pill latency-good">${escapeHtml(t("status.off", {}, "Off"))}</span>`;
                const mLossBadge = mEn ? formatLoss50Badge(mLossInfo, m.packet_loss) : '';
                const mSharedCount = countsMap.get(mCleanT) || 0;
                const mBulkBtn = mSharedCount >= 2
                    ? `<button type="button" class="btn-copy btn-bulk-ip" onclick="enterBulkModeForIp(decodeURIComponent('${encodeURIComponent(mCleanT)}'))" title="${escapeHtml(t("bulk.edit_same_ip_tip", { ip: mRawT, count: mSharedCount }, `Change ${mRawT} across all ${mSharedCount} ports`))}">${bulkIpSvg}</button>`
                    : '';
                const mTitle = [m.comment || '', m.reason || ''].filter(Boolean).join(' · ');

                return `
                    <div class="lb-node-row ${!mEn ? 'is-off' : (mDown ? 'is-down' : '')}" ${mTitle ? `title="${escapeHtml(mTitle)}"` : ''}>
                        <div class="lb-node-left">
                            <span class="lb-node-dot ${mDotCls}"></span>
                            <span class="lb-node-addr font-mono">${mDispT}:${mPortTxt}</span>
                            ${m.tunnel_iface ? `<span class="mono-tag lb-node-iface">${escapeHtml(m.tunnel_iface)}</span>` : ''}
                            <button class="btn-copy" onclick="copyText(decodeURIComponent('${encodeURIComponent(mRawT)}'), this)" title="${escapeHtml(t("rules.copy_dest_ip", {}, "Copy Destination IP"))}">${copyPortSvg}</button>
                            ${mBulkBtn}
                        </div>
                        <div class="lb-node-right">
                            ${mEn ? `<span class="lb-weight-badge font-mono">${mPct}%</span>` : ''}
                            <div class="telemetry-capsule lb-node-capsule">
                                ${mLatBadge}
                                ${mLossBadge}
                            </div>
                        </div>
                    </div>
                `;
            }).join('');

            const expandBtnHtml = hiddenCount > 0
                ? `<button type="button" class="btn-lb-expand" onclick="toggleLbPoolExpand(decodeURIComponent('${encodeInlineParam(poolKey)}'))">${escapeHtml(isExpanded ? t("rules.lb_show_less", {}, "Show less") : t("rules.lb_show_more", { count: hiddenCount }, `+${hiddenCount} more`))}</button>`
                : '';

            destBodyHtml = `
                <div class="lb-card-nodes">
                    ${memberRowsHtml}
                    ${expandBtnHtml}
                </div>
            `;
        } else {
            const hop1Role = rawExitTarget
                ? 'TUNNEL HOP'
                : (dest.is_relay ? 'RELAY NODE' : (prio === 1 ? 'PRIMARY TARGET' : `BACKUP #${prio}`));
            const exitHopHtml = rawExitTarget
                ? `<span class="dest-hop-arrow" title="HAProxy exit relay">→</span><div class="path-hop is-exit"><div class="path-hop-role is-accent">3RD-HOP EXIT</div><span class="path-dest-addr"><span class="dest-ip-host">${exitTargetDisplay}</span><span class="dest-colon">:</span><span class="dest-port ${isActive && isEnabled ? 'is-active' : ''}">${exitPortText}</span></span></div>`
                : '';
            const copyIpVal = rawExitTarget || rawTarget;
            const sharedIpCount = countsMap.get(cleanTarget) || 0;
            const bulkIpBtnHtml = sharedIpCount >= 2
                ? `<button type="button" class="btn-copy btn-bulk-ip path-act-btn" onclick="enterBulkModeForIp(decodeURIComponent('${encodeURIComponent(cleanTarget)}'))" title="${escapeHtml(t("bulk.edit_same_ip_tip", { ip: rawTarget, count: sharedIpCount }, `Bulk edit all ${sharedIpCount} ports forwarding to ${rawTarget}`))}">${bulkIpSvg}</button>`
                : '';
            destBodyHtml = `
                <div class="path-dest">
                    <div class="path-route-flow">
                        <div class="path-hop">
                            <div class="path-hop-role">${escapeHtml(hop1Role)}</div>
                            <span class="path-dest-addr"><span class="dest-ip-host">${targetDisplay}</span><span class="dest-colon">:</span><span class="dest-port ${isActive && isEnabled ? 'is-active' : ''}">${destPortText}</span></span>
                        </div>
                        ${exitHopHtml}
                    </div>
                    <div class="path-dest-actions">
                        <button type="button" class="btn-copy path-act-btn" onclick="copyText(decodeURIComponent('${encodeURIComponent(copyIpVal)}'), this)" title="${escapeHtml(t("rules.copy_dest_ip", {}, "Copy Destination IP"))}">${copyPortSvg}</button>
                        ${bulkIpBtnHtml}
                    </div>
                </div>
            `;
        }

        return `
            <div class="${pathBoxClasses.join(' ')}"
                 data-prio="${prio}"
                 draggable="true"
                 ondragstart="handlePathDragStart(event, decodeURIComponent('${encodedId}'), ${destIndex})"
                 ondragover="handlePathDragOver(event, decodeURIComponent('${encodedId}'), ${destIndex})"
                 ondragleave="handlePathDragLeave(event)"
                 ondrop="handlePathDrop(event, decodeURIComponent('${encodedId}'), ${destIndex})"
                 ondragend="handlePathDragEnd(event)">
                ${showTimeline ? `<button type="button" class="${nodeClasses.join(' ')}" ${nodeAction} title="${nodeTitle}" aria-label="${nodeTitle}">${prio}</button>` : ''}
                <div class="path-header">
                    <div class="path-header-left">
                        <span class="drag-handle" title="${escapeHtml(t("modal.drag_hint", {}, "Drag to reorder priority"))}">
                            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><circle cx="9" cy="6" r="1.5"/><circle cx="15" cy="6" r="1.5"/><circle cx="9" cy="12" r="1.5"/><circle cx="15" cy="12" r="1.5"/><circle cx="9" cy="18" r="1.5"/><circle cx="15" cy="18" r="1.5"/></svg>
                        </span>
                        <span class="path-type-label ${isActive && isEnabled ? 'is-accent' : ''}">${escapeHtml(formatDestTypeLabel(dest.type))}</span>
                        ${isArmedDirect ? `<span class="path-hop-tag" title="${escapeHtml(t("rules.dsr_direct_armed_tooltip", {}, "All enabled DSR Direct ingresses remain armed simultaneously on Exit so Origin failovers work with zero downtime."))}">${escapeHtml(t("rules.armed", {}, "ARMED"))}</span>` : ''}
                        ${rawExitTarget ? `<span class="path-hop-tag">3-HOP</span>` : ''}
                        ${isLbPool ? `<span class="lb-algo-pill" title="${escapeHtml(lbPoolTip)}">${escapeHtml(t("rules.lb_badge", {}, "LB"))} · ${escapeHtml(algoLabel)}</span><span class="lb-health-pill ${lbHealthCls}" title="${escapeHtml(lbPoolTip)}">${escapeHtml(t("rules.lb_pool_up", { healthy: lbHealthyCount, total: lbTotalEnabled }, `${lbHealthyCount}/${lbTotalEnabled} UP`))}</span>` : ''}
                        ${dest.is_relay ? `<span class="path-hop-tag" title="${escapeHtml(t("rules.relay_tooltip", {}, "Mid Server: The engine anchors on Priority 1 and only fails over here on outage, packet loss, or latency > 150ms."))}">${escapeHtml(t("rules.relay", {}, "RELAY"))}</span>` : ''}
                    </div>
                    <div class="path-header-right">
                        <span class="status-chip ${statusClass}" title="${escapeHtml(stat.reason || statusLabel)}">
                            <span class="status-indicator"></span>
                            <span>${escapeHtml(statusLabel)}</span>
                        </span>
                        <button type="button" 
                                class="btn-dest-toggle ${isEnabled ? 'is-enabled' : 'is-disabled'}" 
                                onclick="toggleDestinationEnabled(event, decodeURIComponent('${encodedId}'), ${prio})"
                                title="${isEnabled ? escapeHtml(t("rules.priority_on_tooltip", { prio }, `Priority #${prio} is ON (Click to turn OFF)`)) : escapeHtml(t("rules.priority_off_tooltip", { prio }, `Priority #${prio} is OFF (Click to turn ON)`))}"
                                aria-label="Toggle Priority #${prio}">
                            <span class="dest-toggle-slider"></span>
                        </button>
                    </div>
                </div>
                ${destBodyHtml}
                <div class="path-meta">
                    <div class="path-meta-left">
                        ${metaKvHtml}
                        ${metaText ? `<span class="path-meta-comment">${metaText}</span>` : ''}
                    </div>
                    <div class="path-meta-badges">
                        <div class="telemetry-capsule">
                            ${isArmedDirect && localSharedExit
                                ? (!ifaceUp
                                    ? `<span class="dsr-rate-pill is-down">${escapeHtml(t("status.iface_down", {}, "IFACE DOWN"))}</span>`
                                    : (isLiveIngress
                                        ? `<span class="dsr-rate-pill is-live">● ${escapeHtml(rateText)}</span>`
                                        : `<span class="dsr-rate-pill is-idle">${escapeHtml(t("status.idle", {}, "Idle"))}</span>`))
                                : `${isDsrDirect && isEnabled && ifaceUp && isLiveIngress ? `<span class="dsr-rate-pill is-live">● ${escapeHtml(rateText)}</span>` : ''}${latencyBadge}${loss50Badge}`}
                        </div>
                    </div>
                </div>
            </div>
        `;
    }).join('');

    const portKey = String(rule.port || "");
    const exclList = Array.isArray(rule.excluded_ports) ? rule.excluded_ports : [];
    const displayPort = exclList.length > 0
        ? `!= ${exclList.slice(0, 5).join(", ")}${exclList.length > 5 ? ` +${exclList.length - 5}` : ""}`
        : (rule.port_range || rule.port);
    const copyValue = exclList.length > 0 ? `!= { ${exclList.join(", ")} }` : String(rule.port_range || rule.port);
    const exclTitleAttr = exclList.length > 0
        ? ` title="${escapeHtml(`${rule.port_range || "1-65535"} except: ${exclList.join(", ")} (+ auto-protected SSH & panel port)`)}"`
        : "";
    const protoText = escapeHtml(String(rule.protocol || 'tcp+udp').replace('+', '/').toUpperCase());
    const modeChipHtml = sortedDests.length > 1
        ? (isPassiveMulti
            ? `<span class="mode-chip is-auto" title="${escapeHtml(t("rules.dsr_direct_armed_tooltip", {}, "All enabled DSR Direct ingresses remain armed simultaneously on Exit so Origin failovers work with zero downtime."))}">${escapeHtml(
                passiveLiveCount > 0
                    ? t("rules.dsr_direct_always_on_live", { count: multiDirectEnabledCount, live: passiveLiveCount }, `${passiveLiveCount}/${multiDirectEnabledCount} Live`)
                    : t("rules.dsr_direct_always_on_idle", { count: multiDirectEnabledCount }, `${multiDirectEnabledCount} Armed`)
            )}</span>`
            : (forceOverride > 0
                ? `<button type="button" class="mode-chip is-forced" onclick="handleOverrideChange(decodeURIComponent('${encodedId}'), 0)" title="${escapeHtml(t("rules.auto_failover", {}, "Click to restore Auto"))}">Forced #${forceOverride} ×</button>`
                : `<span class="mode-chip is-auto" title="${escapeHtml(t("rules.auto_failover", {}, "Auto Failover"))}">Auto</span>`))
        : '';
    const sharedExitBadgeHtml = sharedExitInfo ? formatSharedExitBadgeHtml(sharedExitInfo, rule.port) : '';
    const policyBadgeHtml = (sortedDests.length > 1 && !isPassiveMulti) ? formatRulePolicyBadgeHtml(rule, rState) : '';

    const bulkCheckHtml = bulkModeActive
        ? `<label class="rule-select-check" onclick="event.stopPropagation()" title="${escapeHtml(t("bulk.select_port", {}, "Select port for bulk edit"))}"><input type="checkbox" ${isBulkSelected ? "checked" : ""} onchange="toggleRuleSelection(decodeURIComponent('${encodedId}'), event)"><span class="rule-select-box"></span></label>`
        : '';

    return `
        <div class="rule-card${bulkModeActive ? " is-bulk-selectable" : ""}${isBulkSelected ? " is-bulk-selected" : ""}" id="rule-card-${encodedId}">
            <div class="rule-top">
                <div class="port-badge">
                    ${bulkCheckHtml}
                    <div class="port-capsule">
                        <span class="port-capsule-label">PORT</span>
                        <span class="port-num"${exclTitleAttr}>${escapeHtml(displayPort)}</span>
                        <button class="btn-copy port-capsule-copy" onclick="copyText(decodeURIComponent('${encodeURIComponent(copyValue)}'), this)" title="${escapeHtml(t("rules.copy_port_num", {}, "Copy Port Number"))}">${copyPortSvg}</button>
                    </div>
                    <span class="proto-pill">${protoText}</span>
                    ${modeChipHtml}
                    ${sharedExitBadgeHtml}
                    ${policyBadgeHtml}
                    ${(!isPassiveMulti && rState.switch_pending_seconds > 0) ? `<span class="badge-pending-switch" title="${escapeHtml(t("rules.switch_pending_tooltip", { prio: rState.candidate_priority || '' }, `Candidate P${rState.candidate_priority || ''} sustained quality advantage. Switching after streak confirmation.`))}"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>${escapeHtml(t("rules.switch_in", { sec: rState.switch_pending_seconds }, `Switch in ${rState.switch_pending_seconds}s`))}</span>` : ''}
                    ${(!isPassiveMulti && rState.hold_remaining > 0) ? `<span class="badge-cooldown" title="${escapeHtml(t("rules.min_hold_tooltip", {}, "Route held stable to prevent disruption (Min Hold: 10m)"))}"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 14 14"/></svg>${escapeHtml(t("rules.hold", { sec: rState.hold_remaining }, `Hold ${rState.hold_remaining}s`))}</span>` : ((!isPassiveMulti && rState.cooldown_remaining > 0) ? `<span class="badge-cooldown" title="${escapeHtml(t("rules.cooldown_tooltip", {}, "Post-Critical Cooldown active"))}"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 14 14"/></svg>${escapeHtml(t("rules.cooldown", { sec: rState.cooldown_remaining }, `Cooldown ${rState.cooldown_remaining}s`))}</span>` : '')}
                    ${(!isPassiveMulti && rState.is_flapping) ? `<span class="badge-flapping" title="${escapeHtml(t("rules.flapping_tooltip", {}, "Repeated route flapping detected. Cooldown extended."))}"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>${escapeHtml(t("rules.flap_guard", {}, "Flap Guard"))}</span>` : ''}
                </div>
                <div class="rule-actions">
                    <button class="btn btn-secondary btn-sm" onclick="openSwitchLogsModal(decodeURIComponent('${encodedId}'), '${escapeHtml(portKey)}')" title="${escapeHtml(t("rules.switch_logs_tooltip", {}, "Switch Decision Logs & History"))}">
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg>
                    </button>
                    <button class="btn btn-secondary btn-sm" onclick="openTrafficModal('port', '${escapeHtml(portKey)}')" title="${escapeHtml(t("rules.traffic_analytics_tooltip", {}, "Traffic & Bandwidth Analytics"))}">
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg>
                    </button>
                    <button class="btn btn-secondary btn-sm btn-rule-copy" onclick="copyRuleJson(decodeURIComponent('${encodedId}'))" title="${escapeHtml(t("rules.copy_rule_json", {}, "Copy Port Configuration (JSON)"))}">
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
                    </button>
                    <button class="btn btn-secondary btn-sm btn-rule-clone" onclick="openCloneRuleModal(decodeURIComponent('${encodedId}'))" title="${escapeHtml(t("rules.clone_rule", {}, "Clone Rule"))}">
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/><line x1="15.5" y1="12.5" x2="15.5" y2="18.5"/><line x1="12.5" y1="15.5" x2="18.5" y2="15.5"/></svg>
                    </button>
                    <button class="btn btn-secondary btn-sm" onclick="openEditRuleModal(decodeURIComponent('${encodedId}'))" title="${escapeHtml(t("rules.edit_rule", {}, "Edit Rule"))}">
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>
                    </button>
                    <button class="btn btn-secondary btn-sm" onclick="deleteRule(decodeURIComponent('${encodedId}'))" title="${escapeHtml(t("rules.delete_rule", {}, "Delete Rule"))}">
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>
                    </button>
                </div>
            </div>

            <div class="paths-grid ${sortedDests.length > 1 ? 'paths-timeline' : ''}">
                ${pathsHtml}
            </div>
        </div>
    `;
}

export function renderRuleListRow(rule, rulesState) {
    const ruleId = getRuleId(rule);
    const encodedId = encodeInlineParam(ruleId);
    const rState = (rulesState && rulesState[ruleId]) ? rulesState[ruleId] : {};
    const destStats = rState.dest_stats || {};
    const activePriority = rule.active_priority || 1;
    const forceOverride = rule.force_override || 0;

    const sortedDests = (rule.destinations && rule.destinations.length > 0)
        ? [...rule.destinations].sort((a, b) => (a.priority || 1) - (b.priority || 1))
        : [{ priority: 1, type: 'haproxy', target: 'Not configured', port: rule.port }];
    const isPassiveMulti = isPassiveMultiIngressDsrDirectRule(rule);
    const localSharedExit = isPassiveMulti ? getSharedDsrExit(rule) : null;
    const sharedExitInfo = localSharedExit
        ? ((rState.shared_exit && String(rState.shared_exit.target || '').toLowerCase() === localSharedExit.target && Number(rState.shared_exit.port) === localSharedExit.port)
            ? rState.shared_exit
            : { target: localSharedExit.target, port: localSharedExit.port, status: 'unknown', reason: '', latency_ms: null, packet_loss: 0 })
        : null;

    const copyPortSvg = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>`;

    // Build concise destination path pills
    const pathsHtml = sortedDests.map((dest, idx) => {
        const prio = dest.priority || (idx + 1);
        const isActive = prio === activePriority;
        const isPrimary = prio === 1;
        const isFailover = isActive && !isPrimary;
        const stat = destStats[`prio_${prio}`] || {};
        const isDsrDirect = String(dest.type || '').toLowerCase() === 'nftables_dsr_direct';
        const isEnabled = dest.enabled !== undefined ? Boolean(dest.enabled) : true;
        const isArmedDirect = Boolean(isPassiveMulti && isEnabled && isDsrDirect);
        const ifaceUp = isDsrDirect ? (stat.iface_up !== false) : true;
        const isLiveIngress = isDsrDirect && isEnabled && ifaceUp && Boolean(stat.ingress_live);
        const rateText = formatCompactRate(stat.ingress_rx_bps);
        const isHealthy = (stat.status === 'healthy');
        const isDown = (!ifaceUp) || (stat.status === 'failed' || stat.status === 'down' || (stat.packet_loss !== undefined && parseInt(stat.packet_loss) >= 100));

        let pillClass = 'rule-list-path-pill';
        if (!isEnabled) pillClass += ' is-disabled';
        else if (isArmedDirect) {
            if (!ifaceUp) pillClass += ' is-down';
            else if (isLiveIngress) pillClass += ' is-live';
            else pillClass += ' is-armed';
        } else {
            if (isActive) pillClass += (isFailover ? ' is-failover' : ' is-active');
            if (isDown) pillClass += ' is-down';
        }

        let latText = '';
        if (!localSharedExit && stat.latency_ms !== null && stat.latency_ms !== undefined && stat.latency_ms > 0) {
            latText = ` · ${stat.latency_ms}ms`;
        }

        const rawTarget = String(dest.target || '');
        const cleanTarget = rawTarget.toLowerCase().replace(/^\[|\]$/g, "");
        const rawExitTarget = getDestExitTarget(dest);
        const lossLookupTarget = (rawExitTarget || rawTarget).toLowerCase().replace(/^\[|\]$/g, "");
        const lossInfo = (stat && stat.loss_50) || (lastLatestLoss && lastLatestLoss[lossLookupTarget]) || null;
        const loss50Inline = localSharedExit ? '' : formatLoss50Inline(lossInfo, stat.packet_loss);
        const targetDisplay = rawTarget.includes(':') ? `[${escapeHtml(rawTarget)}]` : escapeHtml(rawTarget);

        let dotColor = 'var(--accent-emerald)';
        if (!isEnabled) dotColor = 'var(--text-muted)';
        else if (isArmedDirect) dotColor = !ifaceUp ? 'var(--accent-rose)' : (isLiveIngress ? 'var(--good)' : 'var(--text-muted)');
        else if (isDown) dotColor = 'var(--accent-rose)';
        else if (!isHealthy) dotColor = 'var(--accent-amber)';

        const statusDetail = stat.reason ? ` · ${stat.reason}` : (stat.status ? ` · ${String(stat.status).toUpperCase()}` : '');

        const destPortLabel = dest.port_range ? `${dest.port_range} (1:1)` : (dest.port || rule.port);
        const exitSuffix = (!localSharedExit && rawExitTarget) ? ` → ${rawExitTarget.includes(':') ? `[${escapeHtml(rawExitTarget)}]` : escapeHtml(rawExitTarget)}:${escapeHtml(dest.exit_port || rule.port)}` : '';
        const destExtraNote = [
            dest.tunnel_iface || "",
            dest.ingress_iface ? `in:${dest.ingress_iface}` : "",
            dest.spoof_ip ? `spoof:${dest.spoof_ip}` : ""
        ].filter(Boolean).join(" · ");
        const isLbPool = Boolean(dest.lb_enabled && Array.isArray(dest.lb_targets) && dest.lb_targets.length > 0);
        const lbSummaryLabel = isLbPool
            ? `LB (${stat.lb_healthy_count !== undefined ? stat.lb_healthy_count : dest.lb_targets.filter(m => m.enabled !== false).length}/${dest.lb_targets.filter(m => m.enabled !== false).length}) · ${formatLbAlgoShort(dest.lb_mode)} · ${targetDisplay} +${Math.max(0, dest.lb_targets.length - 1)}`
            : `${targetDisplay}:${escapeHtml(destPortLabel)}${exitSuffix}${destExtraNote ? ` (${escapeHtml(destExtraNote)})` : ''}`;
        const lbTitleDetail = isLbPool
            ? ` | Pool: ${dest.lb_targets.map(m => `${m.target}:${m.port_range || m.port || rule.port}(w=${m.weight || 1})`).join(', ')}`
            : '';
        const stateTagHtml = isArmedDirect
            ? (!ifaceUp
                ? `<span style="font-size:0.68rem; font-weight:700; color:var(--bad); text-transform:uppercase;">${escapeHtml(t("status.iface_down", {}, "IFACE DOWN"))}</span>`
                : (isLiveIngress
                    ? `<span style="font-size:0.68rem; font-weight:700; color:var(--good); text-transform:uppercase; direction:ltr; unicode-bidi:embed;">${escapeHtml(`${t("status.live", {}, "LIVE")} · ${rateText}`)}</span>`
                    : `<span style="font-size:0.68rem; font-weight:600; color:var(--text-muted); text-transform:uppercase;">${escapeHtml(t("status.armed", {}, "ARMED"))}</span>`))
            : (isDsrDirect && isEnabled && !ifaceUp
                ? `<span style="font-size:0.68rem; font-weight:700; color:var(--bad); text-transform:uppercase;">${escapeHtml(t("status.iface_down", {}, "IFACE DOWN"))}</span>`
                : (isActive && isEnabled ? `<span style="font-size:0.68rem; font-weight:700; color:${isFailover ? 'var(--accent-amber)' : 'var(--accent-mint)'}; text-transform:uppercase;">${isFailover ? escapeHtml(t("status.failover", {}, "FAILOVER")) : escapeHtml(t("status.active", {}, "ACTIVE"))}</span>` : ''));
        return `
            <div class="${pillClass}" title="Priority #${prio}: ${escapeHtml(formatDestTypeLabel(dest.type))} ${targetDisplay}:${escapeHtml(destPortLabel)}${destExtraNote ? ` (${escapeHtml(destExtraNote)})` : ''}${escapeHtml(lbTitleDetail)}${latText}${escapeHtml(statusDetail)}">
                <span style="width:7px; height:7px; border-radius:50%; background:${dotColor}; display:inline-block;"></span>
                <span style="font-weight:700; color:var(--text-primary); font-family:var(--font-mono);">#${prio}</span>
                ${dest.is_relay ? `<span class="badge-relay-pill" style="font-size:0.62rem; padding:1px 4px;" title="${escapeHtml(t("rules.relay_tooltip", {}, "Mid Server"))}">${escapeHtml(t("rules.relay", {}, "Mid Server"))}</span>` : ''}
                <span class="font-mono" style="color:var(--text-secondary); font-size:0.75rem;">${lbSummaryLabel}</span>
                ${latText && isEnabled ? `<span class="font-mono" style="color:var(--accent-mint); font-size:0.72rem;">${latText}</span>` : ''}
                ${isEnabled ? loss50Inline : ''}
                ${stateTagHtml}
                <button type="button" 
                        class="btn-list-dest-toggle ${isEnabled ? 'is-enabled' : 'is-disabled'}" 
                        onclick="toggleDestinationEnabled(event, decodeURIComponent('${encodedId}'), ${prio})"
                        title="${isEnabled ? escapeHtml(t("rules.priority_on_tooltip", { prio }, `Priority #${prio} is ON (Click to turn OFF)`)) : escapeHtml(t("rules.priority_off_tooltip", { prio }, `Priority #${prio} is OFF (Click to turn ON)`))}"
                        aria-label="Toggle Priority #${prio}">
                    <span class="dest-toggle-slider"></span>
                </button>
            </div>
        `;
    }).join("");

    const portKey = String(rule.port || "");
    const exclList = Array.isArray(rule.excluded_ports) ? rule.excluded_ports : [];
    const displayPort = exclList.length > 0
        ? `!= ${exclList.slice(0, 5).join(", ")}${exclList.length > 5 ? ` +${exclList.length - 5}` : ""}`
        : (rule.port_range || rule.port);
    const copyValue = exclList.length > 0 ? `!= { ${exclList.join(", ")} }` : String(rule.port_range || rule.port);
    const exclTitleAttr = exclList.length > 0
        ? ` title="${escapeHtml(`${rule.port_range || "1-65535"} except: ${exclList.join(", ")} (+ auto-protected SSH & panel port)`)}"`
        : "";
    const isBulkSelected = selectedRuleIds.has(ruleId);
    const bulkCheckHtml = bulkModeActive
        ? `<label class="rule-select-check" onclick="event.stopPropagation()" title="${escapeHtml(t("bulk.select_port", {}, "Select port for bulk edit"))}"><input type="checkbox" ${isBulkSelected ? "checked" : ""} onchange="toggleRuleSelection(decodeURIComponent('${encodedId}'), event)"><span class="rule-select-box"></span></label>`
        : '';
    return `
        <div class="rule-list-row${bulkModeActive ? " is-bulk-selectable" : ""}${isBulkSelected ? " is-bulk-selected" : ""}" id="rule-card-${encodedId}">
            <div class="rule-list-left">
                ${bulkCheckHtml}
                <span class="rule-list-port"${exclTitleAttr}>:${escapeHtml(displayPort)}</span>
                <button class="btn-copy" onclick="copyText(decodeURIComponent('${encodeURIComponent(copyValue)}'))" title="${escapeHtml(t("rules.copy_port_num", {}, "Copy Port"))}">${copyPortSvg}</button>
                ${sharedExitInfo ? formatSharedExitBadgeHtml(sharedExitInfo, rule.port) : ''}
                ${!isPassiveMulti && rState.switch_pending_seconds > 0 ? `<span class="badge-pending-switch" style="font-size:0.68rem; padding:2px 6px;" title="${escapeHtml(t("rules.switch_pending_tooltip", { prio: rState.candidate_priority || '' }, `Switching to P${rState.candidate_priority || ''} in ${rState.switch_pending_seconds}s`))}">${escapeHtml(t("rules.switch_in", { sec: rState.switch_pending_seconds }, `Switch in ${rState.switch_pending_seconds}s`))}</span>` : ''}
                ${!isPassiveMulti && rState.hold_remaining > 0 ? `<span class="badge-cooldown" style="font-size:0.68rem; padding:2px 6px;" title="${escapeHtml(t("rules.min_hold_tooltip", {}, "Min Hold 10m"))}">${escapeHtml(t("rules.hold", { sec: rState.hold_remaining }, `Hold ${rState.hold_remaining}s`))}</span>` : (!isPassiveMulti && rState.cooldown_remaining > 0 ? `<span class="badge-cooldown" style="font-size:0.68rem; padding:2px 6px;" title="${escapeHtml(t("rules.cooldown_tooltip", {}, "Post-Critical Cooldown active"))}">${escapeHtml(t("rules.cooldown", { sec: rState.cooldown_remaining }, `Cooldown ${rState.cooldown_remaining}s`))}</span>` : '')}
                ${!isPassiveMulti && rState.is_flapping ? `<span class="badge-flapping" style="font-size:0.68rem; padding:2px 6px;" title="${escapeHtml(t("rules.flapping_tooltip", {}, "Repeated route flapping detected. Cooldown extended."))}">${escapeHtml(t("rules.flap_guard", {}, "Flap"))}</span>` : ''}
            </div>

            <div class="rule-list-mid">
                <div class="rule-list-paths">
                    ${pathsHtml}
                </div>
            </div>

            <div class="rule-list-right">
                <button class="btn btn-secondary btn-sm" onclick="openSwitchLogsModal(decodeURIComponent('${encodedId}'), '${escapeHtml(portKey)}')" title="${escapeHtml(t("rules.switch_logs_tooltip", {}, "Switch Decision Logs & History"))}">
                    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg>
                </button>
                <button class="btn btn-secondary btn-sm" onclick="openTrafficModal('port', '${escapeHtml(portKey)}')" title="${escapeHtml(t("rules.traffic_analytics_tooltip", {}, "Traffic & Bandwidth Analytics"))}">
                    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg>
                </button>
                <button class="btn btn-secondary btn-sm btn-rule-copy" onclick="copyRuleJson(decodeURIComponent('${encodedId}'))" title="${escapeHtml(t("rules.copy_rule_json", {}, "Copy Port Configuration (JSON)"))}">
                    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
                </button>
                <button class="btn btn-secondary btn-sm btn-rule-clone" onclick="openCloneRuleModal(decodeURIComponent('${encodedId}'))" title="${escapeHtml(t("rules.clone_rule", {}, "Clone Rule"))}">
                    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/><line x1="15.5" y1="12.5" x2="15.5" y2="18.5"/><line x1="12.5" y1="15.5" x2="18.5" y2="15.5"/></svg>
                </button>
                <button class="btn btn-secondary btn-sm" onclick="openEditRuleModal(decodeURIComponent('${encodedId}'))" title="${escapeHtml(t("rules.edit_rule", {}, "Edit Rule"))}">
                    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>
                </button>
                <button class="btn btn-secondary btn-sm" onclick="deleteRule(decodeURIComponent('${encodedId}'))" title="${escapeHtml(t("rules.delete_rule", {}, "Delete Rule"))}">
                    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>
                </button>
            </div>
        </div>
    `;
}

export function renderRulesSkeleton(count = 3) {
    const rulesContainer = document.getElementById("rulesContainer");
    if (!rulesContainer) return;
    if (lastRenderedRulesFingerprint !== "" && lastRenderedRulesFingerprint !== "__skeleton__") return;
    lastRenderedRulesFingerprint = "__skeleton__";
    rulesContainer.className = "rules-container";
    rulesContainer.setAttribute("aria-busy", "true");
    const cards = Array.from({ length: count }, () => `
        <div class="rule-card rule-card-skeleton" aria-hidden="true">
            <div class="rule-skel-head">
                <div class="rule-skel-head-left">
                    <span class="n8n-skel-btn rule-skel-port"></span>
                    <span class="n8n-skel-pill"></span>
                </div>
                <span class="n8n-skel-pill"></span>
            </div>
            <div class="rule-skel-paths">
                <div class="rule-skel-path">
                    <div class="rule-skel-path-left">
                        <span class="n8n-skel-btn rule-skel-prio"></span>
                        <span class="n8n-skel-line is-w65"></span>
                    </div>
                    <span class="n8n-skel-pill"></span>
                </div>
                <div class="rule-skel-path">
                    <div class="rule-skel-path-left">
                        <span class="n8n-skel-btn rule-skel-prio"></span>
                        <span class="n8n-skel-line is-w45"></span>
                    </div>
                    <span class="n8n-skel-pill"></span>
                </div>
            </div>
            <div class="rule-skel-foot">
                <span class="n8n-skel-line is-w45 is-sm"></span>
                <div class="rule-skel-actions">
                    <span class="n8n-skel-btn is-sm"></span>
                    <span class="n8n-skel-btn is-sm"></span>
                </div>
            </div>
        </div>
    `).join("");
    rulesContainer.innerHTML = cards;
}

export function renderRules(rules, runtime) {
    const rulesContainer = document.getElementById("rulesContainer");
    if (!rulesContainer) return;
    rulesContainer.removeAttribute("aria-busy");

    if (draggedPathInfo !== null || isFlipAnimating) {
        return;
    }

    // Preserve any in-flight or recently completed toggles, overrides, and reorders so 3.5s polling never flashes stale state
    const nowTs = Date.now();
    if (Array.isArray(rules) && pendingDestToggles.size > 0) {
        for (const [tKey, tInfo] of pendingDestToggles.entries()) {
            if (!tInfo.inFlight && (nowTs - tInfo.ts > 2000)) {
                pendingDestToggles.delete(tKey);
                continue;
            }
            const rMatch = rules.find(r => getRuleId(r) === tInfo.ruleId);
            const dMatch = rMatch && Array.isArray(rMatch.destinations)
                ? rMatch.destinations.find(d => (d.priority || 1) === tInfo.prio)
                : null;
            if (dMatch) dMatch.enabled = tInfo.enabled;
        }
    }
    if (Array.isArray(rules) && pendingOverrides.size > 0) {
        for (const [oRuleId, oInfo] of pendingOverrides.entries()) {
            if (!oInfo.inFlight && (nowTs - oInfo.timestamp > 2000)) {
                pendingOverrides.delete(oRuleId);
                continue;
            }
            const rMatch = rules.find(r => getRuleId(r) === oRuleId);
            if (rMatch) {
                rMatch.force_override = oInfo.force_override;
                if (oInfo.active_priority !== undefined) {
                    rMatch.active_priority = oInfo.active_priority;
                }
            }
        }
    }
    if (Array.isArray(rules) && pendingReorders.size > 0) {
        for (const [rId, rInfo] of pendingReorders.entries()) {
            if (!rInfo.inFlight && (nowTs - rInfo.ts > 2000)) {
                pendingReorders.delete(rId);
                continue;
            }
            const rMatch = rules.find(r => getRuleId(r) === rId);
            if (rMatch && Array.isArray(rInfo.destinations)) {
                rMatch.destinations = rInfo.destinations;
            }
        }
    }

    if (!rules || rules.length === 0) {
        updateMergeDsrButton([]);
        lastRenderedRulesFingerprint = "__empty__";
        rulesContainer.className = "rules-container";
        rulesContainer.innerHTML = `
            <div style="text-align:center;padding:48px 20px;color:var(--text-secondary);border:1px dashed var(--border-color);border-radius:18px;width:100%;grid-column:1/-1;background:var(--bg-card);backdrop-filter:blur(16px);box-shadow:var(--panel-shadow);">
                <p style="font-size:1.1rem;margin-bottom:8px;font-weight:600;color:var(--text-primary);">${t("rules.empty_title", {}, "No port forwarding rules configured yet.")}</p>
                <p style="font-size:0.85rem;color:var(--text-muted);">${t("rules.empty_desc", {}, "Click \"Add Port Rule\" above to specify your ports and priority uplinks.")}</p>
            </div>
        `;
        return;
    }

    updateMergeDsrButton(rules);
    const rulesState = (runtime && runtime.rules_state) ? runtime.rules_state : {};

    const matchedTunnelIps = new Set();
    if (searchQuery && lastNetwork && Array.isArray(lastNetwork.tunnels)) {
        for (const tun of lastNetwork.tunnels) {
            if (String((tun && tun.name) || "").toLowerCase().includes(searchQuery)) {
                const lip = String(tun.ip || "").split("/")[0].trim();
                const pip = String(tun.peer_ip || "").split("/")[0].trim();
                if (lip && lip !== "-") matchedTunnelIps.add(lip);
                if (pip && pip !== "-") matchedTunnelIps.add(pip);
            }
        }
    }

    const filtered = rules.filter(rule => {
        const ruleId = getRuleId(rule).toLowerCase();
        const portStr = String(rule.port_range || rule.port || "");
        const protoStr = String(rule.protocol || "both").toLowerCase();
        const protoSearchStr = protoStr === "both" ? "tcp udp both tcp+udp" : protoStr;
        const catStr = String(rule.category || "").toLowerCase();

        if (searchQuery) {
            const matchesBasic = 
                portStr.includes(searchQuery) ||
                ruleId.includes(searchQuery) ||
                protoSearchStr.includes(searchQuery) ||
                catStr.includes(searchQuery);
            const matchesDest = (rule.destinations || []).some(d =>
                String(d.target || "").toLowerCase().includes(searchQuery) ||
                String(d.comment || "").toLowerCase().includes(searchQuery) ||
                String(d.type || "").toLowerCase().includes(searchQuery) ||
                String(d.tunnel_iface || "").toLowerCase().includes(searchQuery) ||
                String(d.ingress_iface || "").toLowerCase().includes(searchQuery) ||
                String(d.spoof_ip || "").toLowerCase().includes(searchQuery) ||
                matchedTunnelIps.has(String(d.target || "").trim()) ||
                (Array.isArray(d.lb_targets) && d.lb_targets.some(m =>
                    String(m.target || "").toLowerCase().includes(searchQuery) ||
                    String(m.comment || "").toLowerCase().includes(searchQuery) ||
                    String(m.tunnel_iface || "").toLowerCase().includes(searchQuery) ||
                    String(m.ingress_iface || "").toLowerCase().includes(searchQuery) ||
                    matchedTunnelIps.has(String(m.target || "").trim())
                ))
            );
            if (!matchesBasic && !matchesDest) return false;
        }

        const rState = rulesState[getRuleId(rule)] || {};
        const destStats = rState.dest_stats || {};
        const activePriority = rule.active_priority || 1;
        const activeStat = destStats[`prio_${activePriority}`] || {};
        const activeHealthy = (activeStat.status === 'healthy');

        if (activeFilter === "p1") {
            return activePriority === 1 && activeHealthy;
        } else if (activeFilter === "p2") {
            return activePriority > 1;
        } else if (activeFilter === "down") {
            return !activeHealthy;
        }

        return true;
    });

    if (filtered.length === 0) {
        lastRenderedRulesFingerprint = `__nofilter__${activeFilter}__${searchQuery}__v:${currentViewMode}__srt:${currentSort}`;
        rulesContainer.className = "rules-container";
        rulesContainer.innerHTML = `
            <div style="text-align:center;padding:40px 20px;color:var(--text-secondary);border:1px dashed var(--border-color);border-radius:18px;width:100%;grid-column:1/-1;background:var(--bg-card);backdrop-filter:blur(16px);box-shadow:var(--panel-shadow);">
                <p style="font-size:1rem;margin-bottom:6px;font-weight:600;color:var(--text-primary);">No rules matching your search or active filter.</p>
                <p style="font-size:0.8rem;color:var(--text-muted);">Try clearing the search input or switching filter tabs.</p>
            </div>
        `;
        return;
    }

    const sorted = sortRulesList(filtered, currentSort, rulesState);
    const hasAnyCategory = sorted.some(r => Boolean((r.category || "").trim()));
    const ipCountsMap = getTargetIpRuleCountMap(rules);

    if (!hasAnyCategory) {
        const itemsHtml = sorted.map(rule => currentViewMode === "list" ? renderRuleListRow(rule, rulesState) : renderRuleCard(rule, rulesState, ipCountsMap)).join("");
        rulesContainer.className = currentViewMode === "list" ? "rules-list-container" : "rules-container";
        rulesContainer.innerHTML = itemsHtml;
    } else {
        const groups = new Map();
        sorted.forEach(r => {
            const cat = (r.category || "").trim();
            const key = cat ? cat : "__uncategorized__";
            if (!groups.has(key)) groups.set(key, []);
            groups.get(key).push(r);
        });

        const sortedKeys = Array.from(groups.keys()).sort(compareCategoryKeys);

        rulesContainer.className = "rules-categories-wrapper";
        rulesContainer.innerHTML = sortedKeys.map(catKey => {
            const groupRules = groups.get(catKey);
            const isUncat = catKey === "__uncategorized__";
            const catTitle = isUncat ? t("rules.uncategorized", {}, "General / Uncategorized") : escapeHtml(catKey);
            const isCollapsed = collapsedCategories.has(String(catKey));
            const toggleTip = isCollapsed
                ? t("rules.toggle_cat_show", {}, "Show category ports")
                : t("rules.toggle_cat_hide", {}, "Hide category ports");
            const editCatTip = t("bulk.edit_category_tip", { cat: catTitle }, `Quick bulk edit all ports in '${catTitle}'`);
            const renameCatTip = t("rules.rename_category_tooltip", { cat: catTitle }, `Rename category '${catTitle}'`);
            const copyTip = t("rules.copy_category_json_tooltip", { cat: catTitle }, `Copies all '${catTitle}' ports as JSON`);
            const deleteTip = t("rules.delete_category_tooltip", { cat: catTitle }, `Delete all ports in '${catTitle}'`);
            const encodedCat = encodeURIComponent(catKey);
            const itemsHtml = groupRules.map(r => currentViewMode === "list" ? renderRuleListRow(r, rulesState) : renderRuleCard(r, rulesState, ipCountsMap)).join("");

            return `
                <div class="rule-category-section${isCollapsed ? " is-collapsed" : ""}" data-cat="${escapeHtml(catKey)}">
                    <div class="rule-category-header">
                        <div class="rule-category-title-group">
                            <span class="rule-category-icon">
                                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                                    <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path>
                                </svg>
                            </span>
                            <span class="rule-category-name">${catTitle}</span>
                            <span class="rule-category-count">${t("rules.ports_count", { count: groupRules.length }, `${groupRules.length} Port${groupRules.length === 1 ? '' : 's'}`)}</span>
                        </div>
                        <div class="rule-category-line"></div>
                        <div class="rule-category-actions">
                            <button type="button" class="btn-cat-action is-rename" onclick="openRenameCategoryModal(decodeURIComponent('${encodedCat}'))" title="${escapeHtml(renameCatTip)}" aria-label="${escapeHtml(renameCatTip)}">
                                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                                    <path d="M12 20h9"/>
                                    <path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/>
                                </svg>
                            </button>
                            <button type="button" class="btn-cat-action is-edit" onclick="enterBulkModeForCategory(decodeURIComponent('${encodedCat}'))" title="${escapeHtml(editCatTip)}" aria-label="${escapeHtml(editCatTip)}">
                                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                                    <path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/>
                                    <path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/>
                                </svg>
                            </button>
                            <button type="button" class="btn-cat-action is-toggle" onclick="toggleCategoryVisibility(decodeURIComponent('${encodedCat}'), this)" title="${escapeHtml(toggleTip)}" aria-expanded="${isCollapsed ? "false" : "true"}">
                                ${getEyeIconSvg(isCollapsed)}
                            </button>
                            <button type="button" class="btn-cat-action is-copy" onclick="copyCategoryJson(decodeURIComponent('${encodedCat}'))" title="${escapeHtml(copyTip)}" aria-label="${escapeHtml(copyTip)}">
                                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                                    <rect x="9" y="9" width="13" height="13" rx="2" ry="2"/>
                                    <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>
                                </svg>
                            </button>
                            <button type="button" class="btn-cat-action is-delete" onclick="deleteCategoryRules(decodeURIComponent('${encodedCat}'))" title="${escapeHtml(deleteTip)}" aria-label="${escapeHtml(deleteTip)}">
                                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                                    <polyline points="3 6 5 6 21 6"/>
                                    <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>
                                </svg>
                            </button>
                        </div>
                    </div>
                    <div class="rule-category-body">
                        <div class="rule-category-body-inner">
                            <div class="${currentViewMode === 'list' ? 'rules-list-container' : 'rules-container'}">
                                ${itemsHtml}
                            </div>
                        </div>
                    </div>
                </div>
            `;
        }).join("");
    }

    requestAnimationFrame(() => syncModeSliderThumbs(rulesContainer, false));
    if (bulkModeActive && typeof window !== "undefined" && typeof window.refreshBulkSelectionBar === "function") {
        window.refreshBulkSelectionBar();
    }
}

function syncModeSliderThumbs(root = document, animate = false) {
    if (!root || typeof root.querySelectorAll !== "function") return;
    root.querySelectorAll(".mode-btn-group").forEach(group => {
        const thumb = group.querySelector(".mode-slider-thumb");
        const activeBtn = group.querySelector(".btn-mode-pill.is-active");
        if (!thumb || !activeBtn) {
            if (thumb) thumb.style.opacity = "0";
            return;
        }
        if (!animate) thumb.classList.add("no-transition");
        thumb.style.opacity = "1";
        thumb.style.width = `${activeBtn.offsetWidth}px`;
        thumb.style.transform = `translateX(${activeBtn.offsetLeft}px)`;
        thumb.classList.toggle("is-forced", activeBtn.classList.contains("forced"));
        thumb.classList.toggle("is-auto", activeBtn.classList.contains("auto"));
        if (!animate) {
            void thumb.offsetWidth;
            thumb.classList.remove("no-transition");
        }
    });
}

if (typeof window !== "undefined") {
    window.addEventListener("resize", () => syncModeSliderThumbs(document, false));
}

export async function handleOverrideChange(ruleId, val, fetchStatusCallback) {
    const prioVal = parseInt(val, 10);
    const existingPending = pendingOverrides.get(ruleId);
    if (existingPending && existingPending.inFlight) return;

    const rule = (currentRules || []).find(x => getRuleId(x) === ruleId);
    if (rule && isPassiveMultiIngressDsrDirectRule(rule)) {
        showToast(
            t("rules.dsr_direct_override_noop_toast", {}, "All enabled DSR Direct ingresses are armed simultaneously; manual override is disabled."),
            "info"
        );
        return;
    }
    const prevForce = rule ? (rule.force_override || 0) : 0;
    const prevActive = rule ? (rule.active_priority || 1) : 1;

    pendingOverrides.set(ruleId, {
        force_override: prioVal,
        active_priority: prioVal > 0 ? prioVal : undefined,
        inFlight: true,
        timestamp: Date.now()
    });

    if (rule) {
        rule.force_override = prioVal;
        if (prioVal > 0) {
            rule.active_priority = prioVal;
        }
    }

    // Smooth in-place segmented pill slide + path-box highlight + timeline-node spinner & checkmark feedback
    let activeBar = null;
    document.querySelectorAll(".rule-test-bar").forEach(bar => {
        if (bar.dataset.ruleId === ruleId) activeBar = bar;
    });
    const cardEl = document.getElementById(`rule-card-${encodeInlineParam(ruleId)}`);
    const targetPrio = prioVal > 0 ? prioVal : (rule ? (rule.active_priority || 1) : 1);
    let targetPillBtn = null;
    let targetPathBox = cardEl ? cardEl.querySelector(`.path-box[data-prio="${targetPrio}"]`) : null;

    if (activeBar) {
        activeBar.dataset.mode = prioVal > 0 ? "forced" : "auto";
        activeBar.classList.add("is-switching");
        activeBar.querySelectorAll(".btn-mode-pill").forEach(btn => {
            const bPrio = parseInt(btn.dataset.prio || "0", 10);
            const isMatch = bPrio === prioVal;
            btn.classList.toggle("is-active", isMatch);
            btn.classList.toggle("auto", isMatch && prioVal === 0);
            btn.classList.toggle("forced", isMatch && prioVal > 0);
            btn.classList.remove("is-pending", "is-saved");
            if (isMatch) {
                btn.classList.add("is-pending");
                targetPillBtn = btn;
            }
        });
        syncModeSliderThumbs(activeBar, true);
    }
    if (cardEl) {
        cardEl.querySelectorAll(".path-box[data-prio]").forEach(box => {
            const bPrio = parseInt(box.dataset.prio || "0", 10);
            const isTarget = bPrio === targetPrio;
            box.classList.remove("is-pending", "is-saved", "is-just-activated");
            if (!box.classList.contains("is-disabled")) {
                box.classList.toggle("is-active", isTarget);
                box.classList.toggle("is-failover", isTarget && targetPrio > 1);
                const node = box.querySelector(".timeline-node");
                if (node) {
                    node.classList.toggle("is-active", isTarget && !(prioVal > 0));
                    node.classList.toggle("is-forced", isTarget && prioVal > 0);
                }
            }
            if (isTarget) {
                box.classList.add("is-pending");
                targetPathBox = box;
            }
        });
    } else if (!activeBar && rule) {
        renderRules(currentRules, lastRuntime);
        const reCardEl = document.getElementById(`rule-card-${encodeInlineParam(ruleId)}`);
        if (reCardEl) {
            reCardEl.classList.add("is-switching");
            targetPathBox = reCardEl.querySelector(`.path-box[data-prio="${targetPrio}"]`);
            if (targetPathBox) targetPathBox.classList.add("is-pending");
        }
    }

    try {
        const res = await fetch(`${API_BASE}/override`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ rule_id: ruleId, force_override: prioVal })
        });
        const data = await res.json().catch(() => ({}));
        if (targetPillBtn) targetPillBtn.classList.remove("is-pending");
        if (targetPathBox) targetPathBox.classList.remove("is-pending");
        if (res.ok && data.ok) {
            pendingOverrides.set(ruleId, {
                force_override: prioVal,
                active_priority: prioVal > 0 ? prioVal : undefined,
                inFlight: false,
                timestamp: Date.now()
            });
            if (targetPillBtn) {
                targetPillBtn.classList.add("is-saved");
                setTimeout(() => targetPillBtn.classList.remove("is-saved"), 1100);
            }
            if (targetPathBox) {
                targetPathBox.classList.add("is-saved");
                setTimeout(() => targetPathBox.classList.remove("is-saved"), 1100);
            }
            showToast(
                isMultiIngressDsrDirectRule(rule)
                    ? (prioVal > 0
                        ? t("rules.dsr_direct_multi_override_toast", { prio: prioVal }, `Reference priority set to #${prioVal} (all enabled Exit ingresses remain armed)`)
                        : t("rules.dsr_direct_multi_auto_toast", {}, "Restored reference priority to Auto (all enabled Exit ingresses remain armed)"))
                    : (prioVal > 0 ? `Manually forced Priority #${prioVal}` : "Restored to Automatic Failover")
            );
            if (typeof fetchStatusCallback === "function") {
                setTimeout(() => fetchStatusCallback(), 1150);
            }
        } else {
            pendingOverrides.delete(ruleId);
            if (rule) {
                rule.force_override = prevForce;
                rule.active_priority = prevActive;
                renderRules(currentRules, lastRuntime);
            }
            showToast(data.error || "Failed to update override mode", "error");
        }
    } catch (_) {
        if (targetPillBtn) targetPillBtn.classList.remove("is-pending");
        if (targetPathBox) targetPathBox.classList.remove("is-pending");
        pendingOverrides.delete(ruleId);
        if (rule) {
            rule.force_override = prevForce;
            rule.active_priority = prevActive;
            renderRules(currentRules, lastRuntime);
        }
        showToast("Network error updating override mode", "error");
    } finally {
        if (activeBar) {
            setTimeout(() => activeBar.classList.remove("is-switching"), 320);
        }
    }
}

export async function toggleDestinationEnabled(event, ruleId, prio, fetchStatusCallback) {
    if (event) {
        event.stopPropagation();
        event.preventDefault();
    }
    const toggleKey = `${ruleId}::${prio}`;
    const existingPending = pendingDestToggles.get(toggleKey);
    if (existingPending && existingPending.inFlight) return;

    const cardEl = document.getElementById(`rule-card-${encodeInlineParam(ruleId)}`);
    const pathBox = cardEl ? cardEl.querySelector(`.path-box[data-prio="${prio}"]`) : null;
    const toggleBtn = pathBox ? pathBox.querySelector('.btn-dest-toggle') : null;
    if (pathBox && pathBox.classList.contains('is-pending')) return;

    const rule = (currentRules || []).find(r => getRuleId(r) === ruleId);
    if (!rule || !Array.isArray(rule.destinations)) return;

    const dest = rule.destinations.find(d => (d.priority || 1) === prio);
    if (!dest) return;

    const currentEnabled = dest.enabled !== undefined ? Boolean(dest.enabled) : true;
    const newEnabled = !currentEnabled;
    const prevForceOverride = rule.force_override || 0;
    const prevActivePriority = rule.active_priority || 1;

    pendingDestToggles.set(toggleKey, {
        ruleId,
        prio,
        enabled: newEnabled,
        inFlight: true,
        ts: Date.now()
    });

    // Optimistic in-place DOM update so the toggle slider animates smoothly without wiping or jumping
    dest.enabled = newEnabled;
    if (!newEnabled && rule.force_override === prio) {
        rule.force_override = 0;
    }
    if (!newEnabled && rule.active_priority === prio) {
        const nextEnabled = rule.destinations.find(d => (d.priority || 1) !== prio && (d.enabled !== false));
        if (nextEnabled) {
            rule.active_priority = nextEnabled.priority || 1;
        }
    }

    if (cardEl && pathBox && toggleBtn) {
        toggleBtn.classList.toggle('is-enabled', newEnabled);
        toggleBtn.classList.toggle('is-disabled', !newEnabled);
        toggleBtn.disabled = true;
        pathBox.classList.remove('is-saved');
        pathBox.classList.add('is-pending', 'is-toggling');
        pathBox.classList.toggle('is-disabled', !newEnabled);
        if (!newEnabled) {
            pathBox.classList.remove('is-active', 'is-failover');
        }
        const nodeBtn = pathBox.querySelector('.timeline-node');
        if (nodeBtn) {
            nodeBtn.classList.toggle('is-disabled', !newEnabled);
            nodeBtn.disabled = !newEnabled;
        }
        const statusChip = pathBox.querySelector('.status-chip');
        if (statusChip) {
            const labelSpan = statusChip.querySelector('span:last-child');
            if (!newEnabled) {
                statusChip.className = 'status-chip status-disabled';
                if (labelSpan) labelSpan.textContent = t("status.off", {}, 'Off');
            } else if (isMultiIngressDsrDirectRule(rule) && String(dest.type || '').toLowerCase() === 'nftables_dsr_direct') {
                statusChip.className = 'status-chip status-healthy';
                if (labelSpan) labelSpan.textContent = t("status.always_on", {}, 'ALWAYS-ON');
            } else {
                statusChip.className = 'status-chip status-standby';
                if (labelSpan) labelSpan.textContent = t("status.standby", {}, 'Standby');
            }
        }
    } else {
        renderRules(currentRules, lastRuntime);
    }

    try {
        const res = await fetch(`${API_BASE}/rule/toggle-destination`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                rule_id: ruleId,
                priority: prio,
                enabled: newEnabled
            })
        });
        const data = await res.json().catch(() => ({}));
        if (toggleBtn) {
            toggleBtn.disabled = false;
        }
        if (pathBox) {
            pathBox.classList.remove('is-pending', 'is-toggling');
        }
        if (res.ok && data.ok) {
            pendingDestToggles.set(toggleKey, {
                ruleId,
                prio,
                enabled: newEnabled,
                inFlight: false,
                ts: Date.now()
            });
            if (pathBox) {
                pathBox.classList.add('is-saved', 'is-just-activated');
                setTimeout(() => pathBox.classList.remove('is-just-activated'), 440);
                setTimeout(() => pathBox.classList.remove('is-saved'), 1000);
            }
            showToast(`Priority #${prio} turned ${newEnabled ? "ON" : "OFF"}`);
            if (typeof fetchStatusCallback === "function") setTimeout(() => fetchStatusCallback(), 950);
        } else {
            pendingDestToggles.delete(toggleKey);
            // Revert on failure
            dest.enabled = currentEnabled;
            rule.force_override = prevForceOverride;
            rule.active_priority = prevActivePriority;
            renderRules(currentRules, lastRuntime);
            showToast(data.error || "Failed to update priority status", "error");
        }
    } catch (_) {
        pendingDestToggles.delete(toggleKey);
        if (toggleBtn) {
            toggleBtn.disabled = false;
        }
        if (pathBox) {
            pathBox.classList.remove('is-pending', 'is-toggling');
        }
        dest.enabled = currentEnabled;
        rule.force_override = prevForceOverride;
        rule.active_priority = prevActivePriority;
        renderRules(currentRules, lastRuntime);
        showToast("Network error updating priority status", "error");
    }
}

export async function deleteRule(ruleId, fetchStatusCallback) {
    const confirmed = await askConfirm(
        t("confirm.delete_title", {}, "Delete Port Forwarding Rule?"),
        t("confirm.delete_rule_msg", { id: ruleId }, `Are you sure you want to delete forwarding rule '${ruleId}'? Routing on this port will stop immediately.`),
        { confirmText: t("confirm.delete_btn", {}, "Delete Rule"), variant: "danger" }
    );
    if (!confirmed) return;

    const cardEl = document.getElementById(`rule-card-${encodeInlineParam(ruleId)}`);
    if (cardEl) cardEl.classList.add("is-pending-delete");

    try {
        const res = await fetch(`${API_BASE}/rule/${encodeURIComponent(ruleId)}`, { method: "DELETE" });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.ok) {
            if (cardEl) {
                cardEl.style.maxHeight = `${cardEl.offsetHeight}px`;
                void cardEl.offsetHeight;
                cardEl.classList.remove("is-pending-delete");
                cardEl.classList.add("is-deleting");
                await new Promise(resolve => setTimeout(resolve, 340));
            }
            showToast(`Rule '${ruleId}' removed`);
            if (typeof fetchStatusCallback === "function") fetchStatusCallback();
        } else {
            if (cardEl) cardEl.classList.remove("is-pending-delete");
            showToast(data.error || "Failed to delete rule", "error");
        }
    } catch (_) {
        if (cardEl) cardEl.classList.remove("is-pending-delete");
        showToast("Error deleting rule", "error");
    }
}

/** Programmatically sets the rules search query, resets tab filter to All, and re-renders. */
export function setRulesSearch(query) {
    const raw = String(query || "").trim();
    searchQuery = raw.toLowerCase();
    activeFilter = "all";
    document.querySelectorAll(".filter-tab").forEach(t => {
        t.classList.toggle("active", t.dataset.filter === "all");
    });
    const searchInput = document.getElementById("searchInput") || document.getElementById("searchRulesInput");
    const btnClearSearch = document.getElementById("btnClearSearch");
    if (searchInput) searchInput.value = raw;
    if (btnClearSearch) btnClearSearch.style.display = searchQuery ? "block" : "none";
    renderRules(currentRules, lastRuntime);
}

let _mergeDsrFetchCb = null;

function _parseMergeOrderInput() {
    const inp = document.getElementById("mergeDsrOrderInput");
    if (!inp) return null;
    const items = String(inp.value || "")
        .split(",")
        .map(s => s.trim())
        .filter(Boolean);
    return items.length > 0 ? items : null;
}

export function closeMergeDsrModal() {
    const modal = document.getElementById("mergeDsrModal");
    if (modal) modal.classList.remove("open");
}

export async function refreshMergeDsrPreview() {
    const body = document.getElementById("mergeDsrPreviewBody");
    const btnConfirm = document.getElementById("btnConfirmMergeDsrModal");
    if (!body) return;
    body.innerHTML = `<div class="merge-dsr-summary">${escapeHtml(t("status.checking", {}, "Checking..."))}</div>`;
    if (btnConfirm) btnConfirm.disabled = true;
    try {
        const payload = { dry_run: true };
        const order = _parseMergeOrderInput();
        if (order) payload.priority_order = order;
        const res = await fetch(`${API_BASE}/rules/consolidate-dsr-direct`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) {
            body.innerHTML = `<div class="merge-dsr-skipped">${escapeHtml(data.error || "Preview failed")}</div>`;
            return;
        }
        const groups = Array.isArray(data.merged_groups) ? data.merged_groups : [];
        const skipped = Array.isArray(data.skipped_groups) ? data.skipped_groups : [];
        if (groups.length === 0) {
            body.innerHTML = `<div class="merge-dsr-summary">${escapeHtml(t("dsr_merge.empty", {}, "No duplicate DSR Direct rule groups found to merge."))}</div>`;
            return;
        }
        const summaryHtml = `<div class="merge-dsr-summary">${escapeHtml(
            t("dsr_merge.summary", {
                before: data.before_count,
                after: data.after_count,
                count: data.merged_count
            }, `${data.before_count} rules → ${data.after_count} rules (${data.merged_count} group(s) merged)`)
        )}</div>`;
        const groupsHtml = groups.map(g => {
            const cat = g.category ? `${escapeHtml(g.category)} · ` : '';
            const exitTxt = g.exit_target ? ` → ${escapeHtml(g.exit_target)}` : '';
            const destChips = (Array.isArray(g.destinations) ? g.destinations : []).map(d =>
                `<span class="merge-dsr-group-chip">#${escapeHtml(d.priority)} ${escapeHtml(d.ingress_iface || '')} (${escapeHtml(d.target || '')}:${escapeHtml(d.port || g.port)})</span>`
            ).join('');
            return `
                <div class="merge-dsr-group">
                    <div class="merge-dsr-group-head">
                        <span>${cat}:${escapeHtml(g.port)}${exitTxt}</span>
                        <span>${escapeHtml((g.source_rule_ids || []).length)} → 1</span>
                    </div>
                    <div class="merge-dsr-group-list">${destChips}</div>
                </div>
            `;
        }).join('');
        const skippedHtml = skipped.length > 0
            ? `<div class="merge-dsr-skipped"><strong>${escapeHtml(t("dsr_merge.skipped_title", {}, "Skipped (conflicts)"))}:</strong> ${skipped.map(s => `:${escapeHtml(s.port)} (${escapeHtml(s.reason || '')})`).join(', ')}</div>`
            : '';
        body.innerHTML = summaryHtml + groupsHtml + skippedHtml;
        if (btnConfirm) btnConfirm.disabled = false;
    } catch (err) {
        body.innerHTML = `<div class="merge-dsr-skipped">${escapeHtml(String(err || "Network error"))}</div>`;
    }
}

export async function openMergeDsrModal(fetchStatusCallback) {
    if (typeof fetchStatusCallback === "function") _mergeDsrFetchCb = fetchStatusCallback;
    const modal = document.getElementById("mergeDsrModal");
    if (!modal) return;
    modal.classList.add("open");
    await refreshMergeDsrPreview();
}

export async function confirmMergeDsr() {
    const btnConfirm = document.getElementById("btnConfirmMergeDsrModal");
    if (btnConfirm) btnConfirm.disabled = true;
    try {
        const payload = { dry_run: false };
        const order = _parseMergeOrderInput();
        if (order) payload.priority_order = order;
        const res = await fetch(`${API_BASE}/rules/consolidate-dsr-direct`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) {
            showToast(
                t("dsr_merge.toast_error", { error: data.error || "Unknown error" }, `Failed to merge DSR Direct rules: ${data.error || "Unknown error"}`),
                "error"
            );
            if (btnConfirm) btnConfirm.disabled = false;
            return;
        }
        closeMergeDsrModal();
        if (data.merged_count > 0) {
            showToast(
                t("dsr_merge.toast_success", {
                    count: data.merged_count,
                    before: data.before_count,
                    after: data.after_count,
                    backup: data.backup || "saved"
                }, `Merged ${data.merged_count} group(s) (${data.before_count} → ${data.after_count}). Backup: ${data.backup || "saved"}`)
            );
        } else {
            showToast(t("dsr_merge.toast_none", {}, "No groups needed merging."), "info");
        }
        if (typeof _mergeDsrFetchCb === "function") {
            await _mergeDsrFetchCb();
        }
    } catch (err) {
        showToast(
            t("dsr_merge.toast_error", { error: String(err || "Network error") }, `Failed to merge DSR Direct rules: ${String(err || "Network error")}`),
            "error"
        );
        if (btnConfirm) btnConfirm.disabled = false;
    }
}

function initMergeDsrControls(fetchStatusCallback) {
    _mergeDsrFetchCb = fetchStatusCallback || null;
    const btnOpen = document.getElementById("btnMergeDsrRules");
    const btnClose = document.getElementById("btnCloseMergeDsrModal");
    const btnCancel = document.getElementById("btnCancelMergeDsrModal");
    const btnPreview = document.getElementById("btnMergeDsrPreview");
    const btnConfirm = document.getElementById("btnConfirmMergeDsrModal");
    const modal = document.getElementById("mergeDsrModal");
    if (btnOpen) btnOpen.addEventListener("click", () => openMergeDsrModal(fetchStatusCallback));
    if (btnClose) btnClose.addEventListener("click", closeMergeDsrModal);
    if (btnCancel) btnCancel.addEventListener("click", closeMergeDsrModal);
    if (btnPreview) btnPreview.addEventListener("click", refreshMergeDsrPreview);
    if (btnConfirm) btnConfirm.addEventListener("click", confirmMergeDsr);
    if (modal) {
        modal.addEventListener("click", (e) => {
            if (e.target === modal) closeMergeDsrModal();
        });
    }
}

export function initRulesViewControls(fetchStatusCallback) {
    renderRulesSkeleton();
    initMergeDsrControls(fetchStatusCallback);
    const btnViewCards = document.getElementById("btnViewCards");
    const btnViewList = document.getElementById("btnViewList");
    const selectSort = document.getElementById("selectSortRules");
    const searchInput = document.getElementById("searchInput") || document.getElementById("searchRulesInput");
    const btnClearSearch = document.getElementById("btnClearSearch");

    if (btnViewCards && btnViewList) {
        if (currentViewMode === "list") {
            btnViewList.classList.add("active");
            btnViewCards.classList.remove("active");
        } else {
            btnViewCards.classList.add("active");
            btnViewList.classList.remove("active");
        }

        btnViewCards.addEventListener("click", () => {
            currentViewMode = "cards";
            localStorage.setItem("xfwd_rules_view", "cards");
            btnViewCards.classList.add("active");
            btnViewList.classList.remove("active");
            renderRules(currentRules, lastRuntime);
        });

        btnViewList.addEventListener("click", () => {
            currentViewMode = "list";
            localStorage.setItem("xfwd_rules_view", "list");
            btnViewList.classList.add("active");
            btnViewCards.classList.remove("active");
            renderRules(currentRules, lastRuntime);
        });
    }

    if (selectSort) {
        selectSort.value = currentSort;
        selectSort.addEventListener("change", (e) => {
            currentSort = e.target.value;
            localStorage.setItem("xfwd_rules_sort", currentSort);
            renderRules(currentRules, lastRuntime);
        });
    }

    if (searchInput) {
        searchInput.addEventListener("input", (e) => {
            searchQuery = e.target.value.toLowerCase().trim();
            if (btnClearSearch) btnClearSearch.style.display = searchQuery ? "block" : "none";
            renderRules(currentRules, lastRuntime);
        });
    }

    if (btnClearSearch && searchInput) {
        btnClearSearch.addEventListener("click", () => {
            searchInput.value = "";
            searchQuery = "";
            btnClearSearch.style.display = "none";
            renderRules(currentRules, lastRuntime);
        });
    }

    const filterTabs = document.querySelectorAll(".filter-tab");
    filterTabs.forEach(tab => {
        tab.addEventListener("click", () => {
            filterTabs.forEach(t => t.classList.remove("active"));
            tab.classList.add("active");
            activeFilter = tab.getAttribute("data-filter") || "all";
            renderRules(currentRules, lastRuntime);
        });
    });

    // Switch Decision Logs Modal controls
    const btnOpenSwitchLogs = document.getElementById("btnOpenSwitchLogsModal");
    if (btnOpenSwitchLogs) {
        btnOpenSwitchLogs.addEventListener("click", () => openSwitchLogsModal("all"));
    }

    const btnCloseSwitchLogs = document.getElementById("btnCloseSwitchLogsModal");
    if (btnCloseSwitchLogs) {
        btnCloseSwitchLogs.addEventListener("click", closeSwitchLogsModal);
    }

    const btnCloseSwitchLogsFooter = document.getElementById("btnCloseSwitchLogsModalFooter");
    if (btnCloseSwitchLogsFooter) {
        btnCloseSwitchLogsFooter.addEventListener("click", closeSwitchLogsModal);
    }

    const btnCopySwitchLogs = document.getElementById("btnCopySwitchLogs");
    if (btnCopySwitchLogs) {
        btnCopySwitchLogs.addEventListener("click", copySwitchLogsToClipboard);
    }

    const selectFilter = document.getElementById("switchLogsRuleFilter");
    if (selectFilter) {
        selectFilter.addEventListener("change", (e) => {
            renderSwitchLogsContent(e.target.value);
        });
    }

    initRenameCategoryControls(fetchStatusCallback);
}

export function openSwitchLogsModal(targetRuleId = "all", port = "") {
    const modal = document.getElementById("switchLogsModal");
    if (!modal) return;

    const select = document.getElementById("switchLogsRuleFilter");
    if (select) {
        select.innerHTML = '<option value="all">All Port Rules</option>';
        if (Array.isArray(currentRules)) {
            currentRules.forEach(r => {
                const rid = getRuleId(r);
                const opt = document.createElement("option");
                opt.value = rid;
                opt.textContent = `Port :${r.port_range || r.port} (${rid})`;
                if (rid === targetRuleId) opt.selected = true;
                select.appendChild(opt);
            });
        }
        if (targetRuleId === "all") select.value = "all";
    }

    renderSwitchLogsContent(targetRuleId);
    modal.classList.add("show");
}

export function closeSwitchLogsModal() {
    const modal = document.getElementById("switchLogsModal");
    if (modal) modal.classList.remove("show");
}

export function renderSwitchLogsContent(filterRuleId = "all") {
    const timeline = document.getElementById("switchLogsTimeline");
    const summary = document.getElementById("switchLogsSummary");
    if (!timeline) return;

    let events = [];
    const rulesState = (lastRuntime && lastRuntime.rules_state) ? lastRuntime.rules_state : {};

    if (filterRuleId === "all") {
        if (lastRuntime && Array.isArray(lastRuntime.recent_switches) && lastRuntime.recent_switches.length > 0) {
            events = [...lastRuntime.recent_switches];
        } else {
            Object.values(rulesState).forEach(rs => {
                if (Array.isArray(rs.switch_events)) {
                    events.push(...rs.switch_events);
                }
            });
        }
    } else {
        const rs = rulesState[filterRuleId] || {};
        if (Array.isArray(rs.switch_events)) {
            events = [...rs.switch_events];
        }
    }

    // Sort descending by timestamp
    events.sort((a, b) => (parseFloat(b.timestamp) || 0) - (parseFloat(a.timestamp) || 0));

    if (summary) {
        summary.textContent = `Showing ${events.length} recorded switch event${events.length === 1 ? '' : 's'}`;
    }

    if (events.length === 0) {
        timeline.innerHTML = `
            <div class="switch-logs-empty">
                <svg width="32" height="32" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" style="margin-bottom:8px; opacity:0.5;"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg>
                <p style="margin-bottom:4px; font-weight:600;">No switch events recorded yet.</p>
                <p style="font-size:0.8rem; color:var(--text-muted);">The engine is operating stably on active forwarding priorities.</p>
            </div>
        `;
        return;
    }

    const html = events.map(ev => {
        const timeStr = escapeHtml(ev.timestamp ? formatPanelDateTime(ev.timestamp) : (ev.time_str || 'N/A'));
        const portStr = escapeHtml(String(ev.port || ''));
        const fromP = ev.from_priority || 1;
        const toP = ev.to_priority || 1;
        const reason = String(ev.reason || 'switch');

        let reasonClass = 'switch-reason-planned';
        let reasonLabel = 'Quality Confirmed';
        if (reason === 'critical') {
            reasonClass = 'switch-reason-critical';
            reasonLabel = 'Emergency Outage';
        } else if (reason === 'sla_breach') {
            reasonClass = 'switch-reason-critical';
            reasonLabel = 'SLA Threshold';
        } else if (reason === 'failback_degraded' || reason === 'failback_recovery' || reason === 'auto_reset') {
            reasonClass = 'switch-reason-recovery';
            reasonLabel = 'Priority Recovery';
        } else if (reason === 'override') {
            reasonClass = 'switch-reason-override';
            reasonLabel = 'Manual Override';
        } else if (reason.includes('disabled')) {
            reasonClass = 'switch-reason-fallback';
            reasonLabel = 'Destination Disabled';
        }

        const fromLoss = ev.from_loss !== undefined ? `${parseFloat(ev.from_loss).toFixed(1)}%` : 'N/A';
        const toLoss = ev.to_loss !== undefined ? `${parseFloat(ev.to_loss).toFixed(1)}%` : '0.0%';
        const fromLat = (ev.from_latency !== undefined && ev.from_latency !== null) ? `${parseFloat(ev.from_latency).toFixed(1)}ms` : 'Down';
        const toLat = (ev.to_latency !== undefined && ev.to_latency !== null) ? `${parseFloat(ev.to_latency).toFixed(1)}ms` : 'N/A';
        const explanation = escapeHtml(ev.explanation || `Switched Priority #${fromP} -> #${toP}`);

        return `
            <div class="switch-log-card">
                <div class="switch-log-header">
                    <div class="switch-log-header-left">
                        <span class="switch-time-pill"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="opacity:0.75;"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg><span>${timeStr}</span></span>
                        ${portStr ? `<span class="switch-port-badge">:${portStr}</span>` : ''}
                        <div class="switch-prio-flow">
                            <span>P#${fromP}</span>
                            <span class="switch-prio-arrow">&rarr;</span>
                            <span style="color:var(--accent-mint);">P#${toP}</span>
                        </div>
                    </div>
                    <span class="switch-reason-tag ${reasonClass}">${escapeHtml(reasonLabel)}</span>
                </div>

                <div class="switch-metrics-grid">
                    <div class="switch-metrics-side">
                        <span class="switch-metrics-label">Previous Path (P#${fromP})</span>
                        <div class="switch-metrics-values">
                            <span style="color:${ev.from_status === 'failed' ? '#FB7185' : 'var(--text-secondary)'}; font-weight:600;">${escapeHtml(String(ev.from_status || '').toUpperCase())}</span>
                            <span>·</span>
                            <span>Loss: ${fromLoss}</span>
                            <span>·</span>
                            <span>${fromLat}</span>
                        </div>
                    </div>
                    <div class="switch-metrics-arrow">&rarr;</div>
                    <div class="switch-metrics-side target">
                        <span class="switch-metrics-label">Active Path (P#${toP})</span>
                        <div class="switch-metrics-values">
                            <span style="color:var(--accent-mint); font-weight:600;">${escapeHtml(String(ev.to_status || 'healthy').toUpperCase())}</span>
                            <span>·</span>
                            <span>Loss: ${toLoss}</span>
                            <span>·</span>
                            <span>${toLat}</span>
                        </div>
                    </div>
                </div>

                <div class="switch-explanation-text">
                    ${explanation}
                </div>
            </div>
        `;
    }).join("");

    timeline.innerHTML = html;
}

export function copySwitchLogsToClipboard() {
    const select = document.getElementById("switchLogsRuleFilter");
    const filterRuleId = select ? select.value : "all";
    let events = [];
    const rulesState = (lastRuntime && lastRuntime.rules_state) ? lastRuntime.rules_state : {};

    if (filterRuleId === "all") {
        if (lastRuntime && Array.isArray(lastRuntime.recent_switches) && lastRuntime.recent_switches.length > 0) {
            events = [...lastRuntime.recent_switches];
        } else {
            Object.values(rulesState).forEach(rs => {
                if (Array.isArray(rs.switch_events)) {
                    events.push(...rs.switch_events);
                }
            });
        }
    } else {
        const rs = rulesState[filterRuleId] || {};
        if (Array.isArray(rs.switch_events)) {
            events = [...rs.switch_events];
        }
    }

    events.sort((a, b) => (parseFloat(b.timestamp) || 0) - (parseFloat(a.timestamp) || 0));

    if (events.length === 0) {
        showToast("No switch decision logs available to copy", "warn");
        return;
    }

    const lines = [
        `=== XForwarder Switch Decision Logs (${filterRuleId === 'all' ? 'All Port Rules' : 'Rule: ' + filterRuleId}) ===`,
        `Exported at: ${formatPanelDateTime(new Date())} (Asia/Tehran)`,
        `Total switch events: ${events.length}`,
        ""
    ];

    events.forEach((ev, idx) => {
        const timeStr = ev.timestamp ? formatPanelDateTime(ev.timestamp) : (ev.time_str || 'N/A');
        const portStr = ev.port ? `Port :${ev.port}` : (ev.rule_id || 'Global');
        const fromP = ev.from_priority || 1;
        const toP = ev.to_priority || 1;
        const reason = ev.reason || 'switch';
        const explanation = ev.explanation || `Switched Priority #${fromP} -> #${toP}`;
        const fromLoss = ev.from_loss !== undefined ? `${parseFloat(ev.from_loss).toFixed(1)}%` : 'N/A';
        const toLoss = ev.to_loss !== undefined ? `${parseFloat(ev.to_loss).toFixed(1)}%` : '0.0%';
        const fromLat = (ev.from_latency !== undefined && ev.from_latency !== null) ? `${parseFloat(ev.from_latency).toFixed(1)}ms` : 'Down';
        const toLat = (ev.to_latency !== undefined && ev.to_latency !== null) ? `${parseFloat(ev.to_latency).toFixed(1)}ms` : 'N/A';

        lines.push(`[${idx + 1}] ${timeStr} | ${portStr} | Switch: #${fromP} -> #${toP} | Reason: ${reason}`);
        lines.push(`    Explanation: ${explanation}`);
        lines.push(`    Metrics: From [${ev.from_status || 'down'} | Loss: ${fromLoss} | Lat: ${fromLat}] -> To [${ev.to_status || 'healthy'} | Loss: ${toLoss} | Lat: ${toLat}]`);
        lines.push("");
    });

    const fullText = lines.join("\n");
    const doToast = () => showToast(`Copied ${events.length} switch log events to clipboard!`);

    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        navigator.clipboard.writeText(fullText).then(doToast).catch(() => {
            fallbackCopy(fullText, doToast);
        });
    } else {
        fallbackCopy(fullText, doToast);
    }
}

function fallbackCopy(text, onSuccess) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.select();
    try {
        document.execCommand("copy");
        if (typeof onSuccess === "function") onSuccess();
    } catch (_) {
        showToast("Unable to copy logs to clipboard", "error");
    }
    document.body.removeChild(ta);
}

