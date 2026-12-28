// ============================================================================
// XForwarder Web UI - Rule Modal & Destination Editor Subsystem (Native ES Module)
// ============================================================================

import { API_BASE } from "./api.js";
import { escapeHtml, showToast, getRuleId } from "./utils.js";
import { currentRules, lastNetwork, setLastNetwork } from "./state.js";
import { updateCategoryDatalist } from "./rules.js";
import { t, onLanguageChanged } from "./i18n.js";
import {
    populatePolicySelect,
    renderPolicyDescriptionBox,
    renderPolicyParamsFields,
    readPolicyParamsFromContainer
} from "./failover_policies.js";

let currentModalDestinations = [];
let draggedModalPrioIndex = null;
let currentEditingRuleId = null;
let lastAutoInboundPort = "";
let lastAutoRuleName = "";
let activeAdvisorScenario = null;
let advisorLangHookRegistered = false;

/**
 * Parses comma/space separated excluded ports or small sub-ranges (e.g. "22, 443, 1001").
 * Returns sorted array of unique ints, [] if empty, or null if invalid.
 */
function parseExcludedPortsInput(rawVal) {
    if (rawVal === null || rawVal === undefined) return [];
    let s = String(rawVal).trim();
    if (!s) return [];
    if (s.startsWith("!=")) s = s.slice(2).trim();
    s = s.replace(/^\{|\}$/g, "").trim();
    if (!s) return [];

    const set = new Set();
    for (const tok of s.split(/[\s,]+/)) {
        if (!tok) continue;
        const rm = /^(\d{1,5})-(\d{1,5})$/.exec(tok);
        if (rm) {
            const sp = parseInt(rm[1], 10);
            const ep = parseInt(rm[2], 10);
            if (isNaN(sp) || isNaN(ep) || sp < 1 || ep > 65535 || sp > ep || (ep - sp) > 1000) return null;
            for (let p = sp; p <= ep; p++) set.add(p);
        } else if (/^\d{1,5}$/.test(tok)) {
            const p = parseInt(tok, 10);
            if (isNaN(p) || p < 1 || p > 65535) return null;
            set.add(p);
        } else {
            return null;
        }
    }
    return Array.from(set).sort((a, b) => a - b);
}

/**
 * Parses a single port ("443"), range ("10000-20000"), or wildcard exclusion ("!= 22, 443, 1001").
 * Returns { start, end, rangeStr, excludedPorts? }.
 */
function parsePortSpec(rawVal) {
    if (rawVal === null || rawVal === undefined) return null;
    const s = String(rawVal).trim();
    if (!s) return null;
    if (s.startsWith("!=")) {
        const excl = parseExcludedPortsInput(s);
        if (!excl || excl.length === 0) return null;
        return { start: 1, end: 65535, rangeStr: "1-65535", excludedPorts: excl };
    }
    const rangeMatch = /^(\d{1,5})\s*-\s*(\d{1,5})$/.exec(s);
    if (rangeMatch) {
        const sp = parseInt(rangeMatch[1], 10);
        const ep = parseInt(rangeMatch[2], 10);
        if (isNaN(sp) || isNaN(ep) || sp < 1 || ep > 65535 || sp > ep) return null;
        if (sp === ep) return { start: sp, end: sp, rangeStr: null };
        return { start: sp, end: ep, rangeStr: `${sp}-${ep}` };
    }
    if (!/^\d{1,5}$/.test(s)) return null;
    const p = parseInt(s, 10);
    if (isNaN(p) || p < 1 || p > 65535) return null;
    return { start: p, end: p, rangeStr: null };
}

function getCurrentInboundSpec() {
    const portInput = document.getElementById("formPort");
    const exclInput = document.getElementById("formExcludedPorts");
    const parsedPort = portInput ? parsePortSpec(portInput.value) : null;
    const rawExcl = exclInput ? exclInput.value.trim() : "";
    if (parsedPort && parsedPort.excludedPorts) return parsedPort;
    if (rawExcl) {
        const excl = parseExcludedPortsInput(rawExcl);
        if (parsedPort && parsedPort.rangeStr) {
            return { ...parsedPort, excludedPorts: excl || [] };
        }
        return { start: 1, end: 65535, rangeStr: "1-65535", excludedPorts: excl || [] };
    }
    return parsedPort;
}

function isNftablesType(destType) {
    const s = String(destType || "").toLowerCase().trim();
    return (
        s === "nftables"
        || s === "nftables_dsr"
        || s === "nftables_dsr_relay"
        || s === "nftables_dsr_synack"
        || s === "nftables_dsr_direct"
    );
}

function isRangeCompatibleType(destType) {
    const s = String(destType || "").toLowerCase().trim();
    return s === "nftables" || s === "nftables_dsr" || s === "nftables_dsr_relay";
}

function isLbSupportedType(destType) {
    const s = String(destType || "").toLowerCase().trim();
    return s === "nftables" || s === "nginx";
}

const LB_MODES_NFT = ["ip_hash", "round_robin", "random"];
const LB_MODES_NGINX = ["ip_hash", "least_conn", "round_robin", "random"];
const LB_SPLIT_COLORS = [
    "var(--accent, #34e0a1)",
    "var(--accent-2, #46d6e6)",
    "#f59e0b",
    "#a78bfa",
    "#fb7185",
    "#38bdf8"
];

function getLbModeOptions(destType) {
    return String(destType || "").toLowerCase().trim() === "nginx" ? LB_MODES_NGINX : LB_MODES_NFT;
}

function normalizeLbModeForType(destType, mode) {
    const allowed = getLbModeOptions(destType);
    const clean = String(mode || "ip_hash").toLowerCase().trim();
    return allowed.includes(clean) ? clean : "ip_hash";
}

function buildLbModeOptionsHtml(destType, selectedMode) {
    const allowed = getLbModeOptions(destType);
    const sel = normalizeLbModeForType(destType, selectedMode);
    const labels = {
        ip_hash: t("modal.lb_algo_ip_hash", {}, "IP Hash (Sticky Session)"),
        least_conn: t("modal.lb_algo_least_conn", {}, "Least Connections"),
        round_robin: t("modal.lb_algo_round_robin", {}, "Round-Robin"),
        random: t("modal.lb_algo_random", {}, "Random")
    };
    return allowed.map(m => `<option value="${m}" ${sel === m ? "selected" : ""}>${escapeHtml(labels[m] || m)}</option>`).join("");
}

function getLbModeHintText(mode) {
    const clean = String(mode || "ip_hash").toLowerCase().trim();
    if (clean === "least_conn") return t("modal.lb_hint_least_conn", {}, "Routes each new connection to the backend with the fewest active connections (weighted).");
    if (clean === "round_robin") return t("modal.lb_hint_round_robin", {}, "Distributes each new connection sequentially across healthy backends according to their weights.");
    if (clean === "random") return t("modal.lb_hint_random", {}, "Randomly selects a healthy backend per new connection according to weights.");
    return t("modal.lb_hint_ip_hash", {}, "Sticky per client IP — recommended for VPN, Xray, Reality & WireGuard so active sessions never jump servers.");
}

function detectIpVersion(rawIp) {
    const s = String(rawIp || "").trim().replace(/^\[|\]$/g, "");
    if (!s) return 0;
    if (/^\d{1,3}(\.\d{1,3}){3}$/.test(s)) {
        const octs = s.split(".").map(Number);
        return octs.every(o => o >= 0 && o <= 255) ? 4 : 0;
    }
    if (s.includes(":")) return 6;
    return 0;
}

function refreshLbBoxState(box) {
    if (!box) return;
    const panel = box.querySelector(".lb-pool-panel");
    if (!panel) return;
    const destType = (box.querySelector(".dest-type")?.value || "nftables").toLowerCase();
    const modeSelect = panel.querySelector(".lb-mode-select");
    const hintEl = panel.querySelector(".lb-mode-hint");
    if (modeSelect && hintEl) {
        hintEl.textContent = getLbModeHintText(modeSelect.value);
    }
    const noteEl = panel.querySelector(".lb-pool-note");
    if (noteEl) {
        noteEl.textContent = destType === "nftables"
            ? t("modal.lb_nft_family_note", {}, "NFTables requires all pool IPs to be the same family (all IPv4 or all IPv6). Down nodes are auto-excluded.")
            : t("modal.lb_nginx_note", {}, "Nginx passively skips failed TCP targets (max_fails=2) and the engine auto-prunes dead nodes every 15s.");
    }

    const rows = Array.from(panel.querySelectorAll(".lb-target-row"));
    const countEl = panel.querySelector(".lb-count-pill");
    if (countEl) countEl.textContent = `${rows.length} / 16`;

    const addBtn = panel.querySelector(".btn-add-lb-target");
    if (addBtn) addBtn.disabled = rows.length >= 16;

    let totalWeight = 0;
    const ipVersions = new Set();
    const rowMeta = rows.map((row, idx) => {
        const enabled = row.querySelector(".lb-member-enabled")?.checked !== false;
        const rawW = parseInt(row.querySelector(".lb-member-weight")?.value || "1", 10);
        const weight = isNaN(rawW) ? 1 : Math.max(1, Math.min(100, rawW));
        const target = (row.querySelector(".lb-member-target")?.value || "").trim();
        const rmBtn = row.querySelector(".btn-remove-lb-member");
        if (rmBtn) rmBtn.disabled = rows.length <= 2;
        if (enabled) {
            totalWeight += weight;
            const ver = detectIpVersion(target);
            if (ver > 0) ipVersions.add(ver);
        }
        return { row, idx, enabled, weight, target };
    });

    const splitBar = panel.querySelector(".lb-split-bar");
    const segmentsHtml = [];
    rowMeta.forEach((item) => {
        const idxEl = item.row.querySelector(".lb-member-idx");
        if (idxEl) idxEl.textContent = `#${item.idx + 1}`;
        const pctEl = item.row.querySelector(".lb-weight-pct");
        if (!item.enabled || totalWeight <= 0) {
            if (pctEl) {
                pctEl.textContent = t("status.off", {}, "Off");
                pctEl.classList.add("is-off");
            }
            item.row.classList.add("is-member-disabled");
        } else {
            item.row.classList.remove("is-member-disabled");
            const pct = Math.round((item.weight / totalWeight) * 100);
            if (pctEl) {
                pctEl.textContent = `${pct}%`;
                pctEl.classList.remove("is-off");
            }
            const color = LB_SPLIT_COLORS[item.idx % LB_SPLIT_COLORS.length];
            const label = escapeHtml(item.target || `#${item.idx + 1}`);
            segmentsHtml.push(`<div class="lb-split-seg" style="flex:${item.weight}; background:${color};" title="${label}: ${pct}%"><span>${pct >= 12 ? `${pct}%` : ""}</span></div>`);
        }
    });
    if (splitBar) {
        splitBar.innerHTML = segmentsHtml.join("");
    }

    const warnEl = panel.querySelector(".lb-family-warning");
    if (warnEl) {
        const hasMixed = (destType === "nftables" && ipVersions.size > 1);
        warnEl.style.display = hasMixed ? "flex" : "none";
    }
}

function buildLbMemberRowHtml(member, mIdx, destType, isRangeRule, totalCount) {
    const mTarget = member.target || "";
    const mPort = member.port_range || (member.port !== undefined && member.port !== null ? member.port : "");
    const mWeight = Math.max(1, Math.min(100, parseInt(member.weight || 1, 10) || 1));
    const mComment = member.comment || "";
    const mIface = member.tunnel_iface || "";
    const mEnabled = member.enabled !== false;
    const isNft = (destType === "nftables");
    const targetPh = isNft ? "10.88.1.2 / 2001:db8::2" : "192.0.2.1 or host";
    const portPh = isRangeRule ? t("modal.dest_port_range_placeholder", {}, "Same range or port") : "Default";

    const targetLbl = escapeHtml(t("modal.dest_target", {}, "Target Host"));
    const portLbl = escapeHtml(t("modal.dest_port", {}, "Port"));
    const weightLbl = escapeHtml(t("modal.lb_weight_label", {}, "Weight"));
    const ifaceLbl = escapeHtml(t("modal.tunnel_iface", {}, "Outbound Interface"));
    const commentLbl = escapeHtml(t("modal.comment_label", {}, "Label"));

    const chevronSvg = `<svg class="iface-chevron" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><polyline points="6 9 12 15 18 9"/></svg>`;
    const lbMenuHtml = buildTargetIpMenuHtml(destType, mTarget, { mode: "lb" });
    const hasLbCombo = Boolean(lbMenuHtml);

    return `
        <div class="lb-target-row ${mEnabled ? "" : "is-member-disabled"}" data-member-index="${mIdx}">
            <div class="lb-member-top">
                <div class="lb-member-top-left">
                    <span class="lb-member-idx font-mono">#${mIdx + 1}</span>
                    <label class="dest-switch-control lb-member-switch" title="Enable or disable this backend IP">
                        <input type="checkbox" class="lb-member-enabled" ${mEnabled ? "checked" : ""}>
                        <span class="dest-switch-slider"></span>
                    </label>
                    <span class="lb-weight-pct font-mono ${mEnabled ? "" : "is-off"}">${mEnabled ? "--%" : escapeHtml(t("status.off", {}, "Off"))}</span>
                </div>
                <div class="lb-member-top-right">
                    <div class="lb-member-test-wrap">
                        <span class="test-dest-result lb-member-test-result"></span>
                        <button type="button" class="btn-test-dest btn-test-lb-member">
                            <span class="test-pulse-ring"></span>
                            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M22 12h-4l-3 9L9 3l-3 9H2"/></svg>
                            <span>${escapeHtml(t("common.test", {}, "Test"))}</span>
                        </button>
                    </div>
                    <button type="button" class="btn-remove-lb-member" title="Remove backend IP" ${totalCount <= 2 ? "disabled" : ""}>&times;</button>
                </div>
            </div>
            <div class="lb-member-fields">
                <div class="lb-field lb-col-target">
                    <label class="lb-field-label">${targetLbl}</label>
                    <div class="ip-combo-wrap ${hasLbCombo ? "has-combo" : ""}" data-combo-kind="lb_target">
                        <input type="text" class="form-control font-mono lb-member-target" placeholder="${escapeHtml(targetPh)}" value="${escapeHtml(mTarget)}">
                        <button type="button" class="ip-combo-toggle" title="${escapeHtml(t("modal.suggested", {}, "Suggested"))}" aria-label="Show IP suggestions">
                            ${chevronSvg}
                        </button>
                        <div class="iface-dropdown-menu ip-combo-menu">${lbMenuHtml}</div>
                    </div>
                </div>
                <div class="lb-field lb-col-port">
                    <label class="lb-field-label">${portLbl}</label>
                    <input type="text" inputmode="numeric" class="form-control font-mono lb-member-port" placeholder="${escapeHtml(portPh)}" value="${escapeHtml(mPort)}">
                </div>
                <div class="lb-field lb-col-weight">
                    <label class="lb-field-label">${weightLbl}</label>
                    <input type="number" min="1" max="100" class="form-control font-mono lb-member-weight" value="${mWeight}" title="${escapeHtml(t("modal.tip_lb_weight", {}, "Relative traffic share (1-100)"))}">
                </div>
            </div>
            <div class="lb-member-extra">
                <div class="lb-field lb-member-iface-group" style="display:${isNft ? "block" : "none"};">
                    <label class="lb-field-label">${ifaceLbl}</label>
                    <input type="hidden" class="lb-member-iface" value="${escapeHtml(mIface)}">
                    <div class="iface-multiselect" data-auto-mode="outbound">
                        <button type="button" class="form-control iface-select-trigger">
                            <span class="iface-trigger-text">${buildTunnelIfaceTriggerHtml(mIface, false)}</span>
                            <svg class="iface-chevron" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><polyline points="6 9 12 15 18 9"/></svg>
                        </button>
                        <div class="iface-dropdown-menu">${buildTunnelIfaceMenuHtml(mIface, false, mTarget)}</div>
                    </div>
                </div>
                <div class="lb-field lb-member-comment-wrap">
                    <label class="lb-field-label">${commentLbl}</label>
                    <input type="text" class="form-control lb-member-comment" placeholder="${escapeHtml(t("modal.comment_placeholder", {}, "e.g. Node 1"))}" value="${escapeHtml(mComment)}">
                </div>
            </div>
        </div>
    `;
}

/**
 * Reads the currently selected inbound rule protocol ('tcp', 'udp', or 'both').
 */
function getCurrentProtocol() {
    const protoEl = document.getElementById("formProto");
    const val = String((protoEl && protoEl.value) || "both").toLowerCase().trim();
    return (val === "tcp" || val === "udp" || val === "both") ? val : "both";
}

/**
 * Returns false when a forwarding method is incompatible with the selected protocol.
 * DSR Hybrid relies on TCP SYN-ACK return and cannot operate in UDP-only mode.
 */
function isProtocolCompatibleType(destType, proto) {
    const s = String(destType || "").toLowerCase().trim();
    const p = String(proto || "both").toLowerCase().trim();
    if (p === "udp" && (s === "nftables_dsr_synack" || s === "nftables_dsr_direct")) {
        return false;
    }
    return true;
}

/**
 * Builds grouped `<optgroup>` `<option>` HTML for destination forwarding methods,
 * filtered by port-range compatibility and selected protocol.
 */
function buildDestTypeOptionsHtml(selectedType, isRange, protocol = null) {
    const proto = String(protocol || getCurrentProtocol()).toLowerCase();
    let sel = String(selectedType || "haproxy").toLowerCase();
    if (isRange && !isRangeCompatibleType(sel)) {
        sel = "nftables";
    } else if (!isProtocolCompatibleType(sel, proto)) {
        sel = "nftables";
    }

    const optStdLbl = escapeHtml(t("modal.optgroup_standard", {}, "Standard Relay & Proxy"));
    const optClassicLbl = escapeHtml(t("modal.optgroup_dsr_classic", {}, "DSR Classic · Full Return (TCP / UDP / Range / IPv6)"));
    const optHybridLbl = escapeHtml(t("modal.optgroup_dsr_hybrid", {}, "DSR Hybrid · SYN-ACK Tunnel (Single TCP IPv4)"));

    const stdOpts = isRange
        ? `<option value="nftables" ${sel === "nftables" ? "selected" : ""}>NFTables (Kernel DNAT)</option>`
        : `
            <option value="haproxy" ${sel === "haproxy" ? "selected" : ""}>HAProxy (IPv6)</option>
            <option value="nginx" ${sel === "nginx" ? "selected" : ""}>Nginx (Stream)</option>
            <option value="nftables" ${sel === "nftables" ? "selected" : ""}>NFTables (Kernel DNAT)</option>
        `;

    const dsrClassicOpts = `
        <option value="nftables_dsr" ${sel === "nftables_dsr" ? "selected" : ""}>DSR Classic · Iran (All-Packet)</option>
        <option value="nftables_dsr_relay" ${sel === "nftables_dsr_relay" ? "selected" : ""}>DSR Classic · Outside (3-Hop SNAT)</option>
    `;

    const showHybrid = !isRange && proto !== "udp";
    const dsrHybridGroup = showHybrid ? `
        <optgroup label="${optHybridLbl}">
            <option value="nftables_dsr_synack" ${sel === "nftables_dsr_synack" ? "selected" : ""}>DSR Hybrid · Iran (SYN-ACK Bypass)</option>
            <option value="nftables_dsr_direct" ${sel === "nftables_dsr_direct" ? "selected" : ""}>DSR Hybrid · Outside (Direct Return)</option>
        </optgroup>
    ` : "";

    return `
        <optgroup label="${optStdLbl}">
            ${stdOpts}
        </optgroup>
        <optgroup label="${optClassicLbl}">
            ${dsrClassicOpts}
        </optgroup>
        ${dsrHybridGroup}
    `;
}

/**
 * Rebuilds destination type dropdowns when protocol or range constraints change,
 * gracefully falling back incompatible rows to NFTables Kernel DNAT.
 */
function refreshProtocolConstraintUI(showNotice = false) {
    const inbound = getCurrentInboundSpec();
    const isRange = Boolean(inbound && inbound.rangeStr);
    const proto = getCurrentProtocol();
    const boxes = document.querySelectorAll("#destinationsContainer .priority-box");
    const switchedPrios = [];

    boxes.forEach((box, idx) => {
        const selectEl = box.querySelector(".dest-type");
        if (!selectEl) return;
        const prev = String(selectEl.value || "nftables").toLowerCase();
        selectEl.innerHTML = buildDestTypeOptionsHtml(prev, isRange, proto);
        if (isRange && !isRangeCompatibleType(prev)) {
            selectEl.value = "nftables";
            if (currentModalDestinations[idx]) {
                currentModalDestinations[idx].type = "nftables";
            }
        } else if (!isProtocolCompatibleType(prev, proto)) {
            selectEl.value = "nftables";
            switchedPrios.push(idx + 1);
            if (currentModalDestinations[idx]) {
                currentModalDestinations[idx].type = "nftables";
            }
        }
        handleDestTypeChange(selectEl);
    });

    if (showNotice && switchedPrios.length > 0) {
        const prioStr = switchedPrios.join(", ");
        showToast(
            t("modal.udp_hybrid_switched", { prio: prioStr }, `DSR Hybrid is TCP-only; Priority #${prioStr} switched to NFTables (Kernel DNAT) for UDP.`),
            "warning"
        );
    }
}

function refreshRangeConstraintUI() {
    const inbound = getCurrentInboundSpec();
    const isRange = Boolean(inbound && inbound.rangeStr);
    const hintEl = document.getElementById("portRangeHint");
    if (hintEl) {
        hintEl.style.display = isRange ? "inline-flex" : "none";
    }

    refreshProtocolConstraintUI(false);

    const boxes = document.querySelectorAll("#destinationsContainer .priority-box");
    boxes.forEach((box) => {
        const portEl = box.querySelector(".dest-port");
        if (portEl && !box.querySelector(".dest-type")) {
            portEl.placeholder = isRange
                ? (t("modal.dest_port_range_placeholder", {}, "Same range or single port"))
                : "Default";
        }
        box.querySelectorAll(".lb-member-port").forEach(mpEl => {
            mpEl.placeholder = isRange
                ? t("modal.dest_port_range_placeholder", {}, "Same range or port")
                : "Default";
        });
    });

    refreshInboundPortConflictAlert();
}

function getPrioTagClass(prio) {
    if (prio === 1) return "prio-tag-1";
    if (prio === 2) return "prio-tag-2";
    if (prio === 3) return "prio-tag-3";
    return "prio-tag-other";
}

export function openAddRuleModal() {
    currentEditingRuleId = null;
    const modal = document.getElementById("ruleModal");
    const title = document.getElementById("modalTitle");
    const form = document.getElementById("ruleForm");
    if (!modal) return;

    if (form) form.reset();
    resetRuleAdvisorUI();
    if (title) title.innerText = t("modal.rule_title_add");
    updateCategoryDatalist(currentRules);

    const ruleIdInput = document.getElementById("editRuleId") || document.getElementById("ruleId");
    if (ruleIdInput) ruleIdInput.value = "";

    const activePriorityInput = document.getElementById("activePriority");
    if (activePriorityInput) activePriorityInput.value = "1";

    const forceOverrideInput = document.getElementById("forceOverride");
    if (forceOverrideInput) forceOverrideInput.value = "0";

    const ruleCreatedAtInput = document.getElementById("ruleCreatedAt");
    if (ruleCreatedAtInput) ruleCreatedAtInput.value = "";

    const policySel = document.getElementById("formFailoverPolicy");
    const policyDescBox = document.getElementById("rulePolicyDescBox");
    const policyParamsBox = document.getElementById("rulePolicyParamsBox");
    if (policySel) {
        populatePolicySelect(policySel, { includeInherit: true, includeKeep: false });
        policySel.value = "inherit";
        renderPolicyDescriptionBox(policyDescBox, "inherit");
        renderPolicyParamsFields(policyParamsBox, "inherit", {}, "rfp", { maxPrimaryLatencyMs: null });
    }

    setExcludedTags([]);
    lastAutoInboundPort = "";
    lastAutoRuleName = "";

    currentModalDestinations = [
        { priority: 1, type: "haproxy", target: "", port: "", comment: "", proxy_protocol: false, is_relay: false, enabled: true },
        { priority: 2, type: "nftables", target: "", port: "", comment: "", proxy_protocol: false, is_relay: false, enabled: true }
    ];

    renderDestinationsList();
    refreshRangeConstraintUI();
    modal.classList.add("show");
    setTimeout(() => {
        const portInput = document.getElementById("formPort");
        if (portInput) portInput.focus();
    }, 50);
}

export function prefillRuleModalFromTunnel({ type = "nftables", target = "", tunnel_iface = "", ingress_iface = "", spoof_ip = "", comment = "" } = {}) {
    currentModalDestinations = [
        {
            priority: 1,
            type,
            target,
            port: "",
            tunnel_iface,
            ingress_iface,
            spoof_ip,
            comment,
            proxy_protocol: false,
            is_relay: false,
            enabled: true,
        },
        { priority: 2, type: "haproxy", target: "", port: "", comment: "", proxy_protocol: false, is_relay: false, enabled: true }
    ];
    renderDestinationsList();
    refreshRangeConstraintUI();
}

const DSR_INGRESS_SCOPED_TYPES = new Set(["nftables_dsr_relay", "nftables_dsr_direct"]);

/**
 * Returns the Set of trimmed `ingress_iface` names if every active destination uses
 * an ingress-scoped DSR mode (`nftables_dsr_relay` or `nftables_dsr_direct`) and defines
 * a non-empty `ingress_iface`; otherwise returns null.
 */
export function getDsrIngressScope(destinations) {
    if (!Array.isArray(destinations) || destinations.length === 0) return null;
    const valid = destinations.filter(d => d && typeof d === "object");
    if (valid.length === 0) return null;
    const enabled = valid.filter(d => d.enabled !== false);
    const targetList = enabled.length > 0 ? enabled : valid;
    const ifaces = new Set();
    for (const d of targetList) {
        const dType = String(d.type || "").trim().toLowerCase();
        if (!DSR_INGRESS_SCOPED_TYPES.has(dType)) return null;
        const iface = String(d.ingress_iface || "").trim();
        if (!iface) return null;
        ifaces.add(iface);
    }
    return ifaces.size > 0 ? ifaces : null;
}

function getLiveModalConflictDestinations() {
    if (typeof document === "undefined") return currentModalDestinations;
    const boxes = document.querySelectorAll("#destinationsContainer .priority-box");
    if (!boxes || boxes.length === 0) return currentModalDestinations;
    const live = [];
    boxes.forEach(box => {
        const dType = box.querySelector(".dest-type")?.value || "haproxy";
        const ingressIface = box.querySelector(".dest-ingress-iface")?.value?.trim() || "";
        const enabledEl = box.querySelector(".dest-enabled-check");
        live.push({
            type: dType,
            ingress_iface: ingressIface,
            enabled: enabledEl ? enabledEl.checked : true
        });
    });
    return live;
}

/**
 * Detects whether a candidate inbound port/range/excluded spec overlaps any existing rule
 * (mirroring core/config_manager.py:rules_ports_overlap).
 */
export function findConflictingInboundRule(inbound, excludedPorts, rulesList, excludeRuleId = null, candidateDestinations = null) {
    if (!inbound || !Array.isArray(rulesList)) return null;
    const exclCandidate = Array.isArray(excludedPorts)
        ? excludedPorts.map(Number).filter(n => !isNaN(n))
        : [];
    const candStart = exclCandidate.length > 0 && !inbound.rangeStr ? 1 : Number(inbound.start);
    const candEnd = exclCandidate.length > 0 && !inbound.rangeStr ? 65535 : Number(inbound.end);
    if (isNaN(candStart) || isNaN(candEnd)) return null;
    const exclCandSet = new Set(exclCandidate);
    const candScope = getDsrIngressScope(candidateDestinations);

    for (const r of rulesList) {
        if (!r || typeof r !== "object") continue;
        const rid = getRuleId(r);
        if (excludeRuleId && rid === String(excludeRuleId)) continue;

        const rExcl = Array.isArray(r.excluded_ports)
            ? r.excluded_ports.map(Number).filter(n => !isNaN(n))
            : [];
        const rSpec = parsePortSpec(r.port_range || r.port);
        const rStart = rSpec ? rSpec.start : (rExcl.length > 0 ? 1 : parseInt(r.port, 10));
        const rEnd = rSpec ? rSpec.end : (rExcl.length > 0 ? 65535 : rStart);
        if (isNaN(rStart) || isNaN(rEnd)) continue;

        if (!(candStart <= rEnd && rStart <= candEnd)) continue;

        if (exclCandSet.size > 0 && (rEnd - rStart) <= 2000) {
            let allCovered = true;
            for (let p = rStart; p <= rEnd; p++) {
                if (!exclCandSet.has(p)) {
                    allCovered = false;
                    break;
                }
            }
            if (allCovered) continue;
        }
        if (rExcl.length > 0 && (candEnd - candStart) <= 2000) {
            const rExclSet = new Set(rExcl);
            let allCovered = true;
            for (let p = candStart; p <= candEnd; p++) {
                if (!rExclSet.has(p)) {
                    allCovered = false;
                    break;
                }
            }
            if (allCovered) continue;
        }
        if (candScope) {
            const rScope = getDsrIngressScope(r.destinations);
            if (rScope) {
                let disjoint = true;
                for (const iface of candScope) {
                    if (rScope.has(iface)) {
                        disjoint = false;
                        break;
                    }
                }
                if (disjoint) continue;
            }
        }
        return r;
    }
    return null;
}

/**
 * Checks whether a candidate inbound port/range/excluded spec overlaps any local XHTTP-SPLIT port.
 */
function findConflictingXhttpRelay(inbound, excludedPorts, relaysList) {
    if (!inbound || !Array.isArray(relaysList) || relaysList.length === 0) return null;
    const exclCandidate = Array.isArray(excludedPorts)
        ? excludedPorts.map(Number).filter(n => !isNaN(n))
        : [];
    const candStart = exclCandidate.length > 0 && !inbound.rangeStr ? 1 : Number(inbound.start);
    const candEnd = exclCandidate.length > 0 && !inbound.rangeStr ? 65535 : Number(inbound.end);
    if (isNaN(candStart) || isNaN(candEnd)) return null;
    const exclCandSet = new Set(exclCandidate);

    for (const rel of relaysList) {
        if (!rel || typeof rel !== "object") continue;
        const ports = rel.role === "kharej"
            ? [[Number(rel.port) || 0, "backhaul"], [Number(rel.download_port) || 0, "download"]]
            : [[Number(rel.public_port) || 0, "public"]];
        for (const [xp, xRole] of ports) {
            if (xp < 1 || xp > 65535) continue;
            if (candStart <= xp && xp <= candEnd && !exclCandSet.has(xp)) {
                return { _xhttpRelay: rel, port: xp, id: rel.id || 1, _xhttpRole: xRole };
            }
        }
    }
    return null;
}

function findAnyInboundConflict(inbound, excludedPorts, rulesList, excludeRuleId = null, candidateDestinations = null) {
    return findConflictingInboundRule(inbound, excludedPorts, rulesList, excludeRuleId, candidateDestinations)
        || findConflictingXhttpRelay(inbound, excludedPorts, lastNetwork?.xhttp_relays);
}

/**
 * Formats a localized duplicate/overlap conflict message for a candidate inbound rule.
 */
function formatInboundConflictMessage(inbound, excludedPorts, conflictRule) {
    if (conflictRule && conflictRule._xhttpRelay) {
        return t(
            "modal.xhttp_port_conflict",
            { port: conflictRule.port, id: conflictRule.id, role: conflictRule._xhttpRole || "xhttp" },
            `Port :${conflictRule.port} is reserved by XHTTP-SPLIT relay #${conflictRule.id} (${conflictRule._xhttpRole || "xhttp"})`
        );
    }
    const excl = Array.isArray(excludedPorts) ? excludedPorts : [];
    const inboundLabel = excl.length > 0
        ? `!=${excl.slice(0, 4).join(",")}`
        : String(inbound.rangeStr || inbound.start);
    const ovExcl = Array.isArray(conflictRule.excluded_ports) ? conflictRule.excluded_ports : [];
    const ovLabel = ovExcl.length > 0
        ? `!= ${ovExcl.join(", ")}`
        : String(conflictRule.port_range || conflictRule.port || "");
    return (ovLabel === inboundLabel && !inbound.rangeStr && excl.length === 0)
        ? t("modal.port_already_exists", { port: inboundLabel }, `Port :${inboundLabel} already exists`)
        : t("modal.range_already_exists", { port: inboundLabel, existing: ovLabel }, `Port / range :${inboundLabel} overlaps with existing rule :${ovLabel}`);
}

/**
 * Finds the next available single inbound port starting near `startFrom`.
 */
function suggestFreeInboundPort(startFrom, rulesList, excludeRuleId = null) {
    const raw = parseInt(startFrom || "0", 10);
    const base = (raw >= 1 && raw <= 65535) ? raw : 1024;
    const panelPort = (typeof window !== "undefined" && window.location && window.location.port)
        ? (parseInt(window.location.port, 10) || 0)
        : 0;
    const isReserved = (p) => p === 22 || (panelPort > 0 && p === panelPort);
    for (let p = base; p <= 65535; p++) {
        if (isReserved(p)) continue;
        if (!findAnyInboundConflict({ start: p, end: p }, [], rulesList, excludeRuleId)) {
            return p;
        }
    }
    for (let p = 1024; p < base; p++) {
        if (isReserved(p)) continue;
        if (!findAnyInboundConflict({ start: p, end: p }, [], rulesList, excludeRuleId)) {
            return p;
        }
    }
    return null;
}

/**
 * Updates the inline top Inbound Port conflict banner and input highlight live.
 */
export function refreshInboundPortConflictAlert() {
    const alertEl = document.getElementById("inboundPortAlert");
    const portEl = document.getElementById("formPort");
    const spec = getCurrentInboundSpec();
    const excl = (spec && Array.isArray(spec.excludedPorts)) ? spec.excludedPorts : [];
    const liveDests = getLiveModalConflictDestinations();
    const conflict = spec
        ? findAnyInboundConflict(spec, excl, currentRules, currentEditingRuleId, liveDests)
        : null;

    if (portEl) {
        portEl.classList.toggle("is-conflict", Boolean(conflict));
    }
    if (!alertEl) return conflict;
    if (!conflict) {
        alertEl.style.display = "none";
        alertEl.innerHTML = "";
        return null;
    }

    const msg = formatInboundConflictMessage(spec, excl, conflict);
    let btnHtml = "";
    if (!spec.rangeStr && excl.length === 0) {
        const sug = suggestFreeInboundPort(spec.start + 1, currentRules, currentEditingRuleId);
        if (sug) {
            const btnTxt = t("modal.dsr_use_port", { port: sug }, `Use :${sug}`);
            btnHtml = `<button type="button" class="btn-dsr-use-port font-mono" onclick="window.applySuggestedInboundPort(${sug})">${escapeHtml(btnTxt)}</button>`;
        }
    }

    alertEl.innerHTML = `<span class="dsr-conflict-text">${escapeHtml(msg)}</span>${btnHtml}`;
    alertEl.style.display = "flex";
    return conflict;
}

if (typeof window !== "undefined") {
    window.applySuggestedInboundPort = function (portNum) {
        const portEl = document.getElementById("formPort");
        if (!portEl || !portNum) return;
        portEl.value = String(portNum);
        portEl.dispatchEvent(new Event("input", { bubbles: true }));
        portEl.dispatchEvent(new Event("change", { bubbles: true }));
        portEl.focus();
    };
}

/**
 * Deep-clones a rule's destination chain into modal-editable objects.
 */
function cloneRuleDestinationsForModal(rule) {
    const dests = (rule.destinations || []).map(d => {
        const normType = (rule.port_range && !isNftablesType(d.type)) ? "nftables" : (d.type || "haproxy");
        return {
            priority: d.priority || 1,
            type: normType,
            target: d.target || "",
            port: d.port_range ? d.port_range : (d.port !== undefined && d.port !== null ? d.port : ""),
            port_range: d.port_range || null,
            tunnel_iface: d.tunnel_iface || "",
            ingress_iface: d.ingress_iface || "",
            spoof_ip: d.spoof_ip || "",
            snat_ip: d.snat_ip || "",
            exit_target: d.exit_target || "",
            exit_port: (d.exit_port !== undefined && d.exit_port !== null) ? d.exit_port : "",
            dsr_exit_engine: d.dsr_exit_engine || "inherit",
            comment: d.comment || "",
            proxy_protocol: Boolean(d.proxy_protocol),
            is_relay: Boolean(d.is_relay),
            enabled: d.enabled !== undefined ? Boolean(d.enabled) : true,
            lb_enabled: Boolean(d.lb_enabled) && isLbSupportedType(normType),
            lb_mode: normalizeLbModeForType(normType, d.lb_mode || "ip_hash"),
            lb_targets: Array.isArray(d.lb_targets) ? d.lb_targets.map(m => ({
                target: m.target || "",
                port: m.port_range ? m.port_range : (m.port !== undefined && m.port !== null ? m.port : ""),
                port_range: m.port_range || null,
                weight: parseInt(m.weight || 1, 10) || 1,
                tunnel_iface: m.tunnel_iface || "",
                comment: m.comment || "",
                enabled: m.enabled !== undefined ? Boolean(m.enabled) : true
            })) : []
        };
    });

    if (dests.length === 0) {
        dests.push({
            priority: 1,
            type: rule.port_range ? "nftables" : "haproxy",
            target: "",
            port: "",
            comment: "",
            proxy_protocol: false,
            is_relay: false,
            enabled: true
        });
    }
    return dests;
}

/**
 * Shared modal populator for Edit (isClone=false) and Clone/Create (isClone=true).
 */
function _populateRuleModalFromRule(rule, { isClone = false } = {}) {
    const modal = document.getElementById("ruleModal");
    const title = document.getElementById("modalTitle");
    const form = document.getElementById("ruleForm");
    if (!modal) return;

    const ruleId = getRuleId(rule);
    currentEditingRuleId = isClone ? null : ruleId;

    const displayPort = (Array.isArray(rule.excluded_ports) && rule.excluded_ports.length > 0)
        ? `!= ${rule.excluded_ports.join(", ")}`
        : (rule.port_range || rule.port);
    if (form) form.reset();
    resetRuleAdvisorUI();
    if (title) {
        title.innerText = isClone
            ? t("modal.rule_title_clone", { port: displayPort }, `Clone Port Rule :${displayPort}`)
            : `${t("modal.rule_title_configure")} :${displayPort}`;
    }
    updateCategoryDatalist(currentRules);

    const ruleIdInput = document.getElementById("editRuleId") || document.getElementById("ruleId");
    if (ruleIdInput) ruleIdInput.value = isClone ? "" : ruleId;

    const portInput = document.getElementById("formPort");
    const portValStr = String(rule.port_range || rule.port || "1-65535");
    if (portInput) portInput.value = portValStr;
    lastAutoInboundPort = String(rule.port_range || rule.port || "");

    setExcludedTags(Array.isArray(rule.excluded_ports) ? rule.excluded_ports : []);

    const nameInput = document.getElementById("formName");
    const rawName = rule.name || "";
    if (nameInput) nameInput.value = rawName;
    lastAutoRuleName = (lastAutoInboundPort && rawName === `Port ${lastAutoInboundPort}`) ? rawName : "";

    const protoInput = document.getElementById("formProto");
    if (protoInput) protoInput.value = rule.protocol || "both";

    const catInput = document.getElementById("formCategory");
    if (catInput) catInput.value = rule.category || "";

    const activePriorityInput = document.getElementById("activePriority");
    if (activePriorityInput) activePriorityInput.value = isClone ? "1" : (rule.active_priority || 1);

    const forceOverrideInput = document.getElementById("forceOverride");
    if (forceOverrideInput) forceOverrideInput.value = isClone ? "0" : (rule.force_override !== undefined ? rule.force_override : 0);

    const ruleCreatedAtInput = document.getElementById("ruleCreatedAt");
    if (ruleCreatedAtInput) ruleCreatedAtInput.value = isClone ? "" : (rule.created_at !== undefined ? String(rule.created_at) : "");

    const policySel = document.getElementById("formFailoverPolicy");
    const policyDescBox = document.getElementById("rulePolicyDescBox");
    const policyParamsBox = document.getElementById("rulePolicyParamsBox");
    const rulePol = rule.failover_policy || "inherit";
    const rulePolParams = (rule.failover_params && typeof rule.failover_params === "object") ? rule.failover_params : {};
    if (policySel) {
        populatePolicySelect(policySel, { includeInherit: true, includeKeep: false });
        policySel.value = rulePol;
        renderPolicyDescriptionBox(policyDescBox, rulePol);
        renderPolicyParamsFields(policyParamsBox, rulePol, rulePolParams, "rfp", {
            maxPrimaryLatencyMs: rule.max_primary_latency_ms
        });
    }

    currentModalDestinations = cloneRuleDestinationsForModal(rule);
    renderDestinationsList();
    refreshRangeConstraintUI();
    modal.classList.add("show");

    if (isClone) {
        setTimeout(() => {
            if (portInput) {
                portInput.focus();
                if (typeof portInput.select === "function") portInput.select();
            }
        }, 50);
    }
}

export function openEditRuleModal(ruleId) {
    const idStr = String(ruleId);
    const rule = (currentRules || []).find(r => getRuleId(r) === idStr);
    if (!rule) {
        showToast("Rule not found", "error");
        return;
    }
    _populateRuleModalFromRule(rule, { isClone: false });
}

/**
 * Opens the Rule Modal in Create mode pre-populated with all settings from an existing rule.
 */
export function openCloneRuleModal(ruleId) {
    const idStr = String(ruleId);
    const rule = (currentRules || []).find(r => getRuleId(r) === idStr);
    if (!rule) {
        showToast("Rule not found", "error");
        return;
    }
    _populateRuleModalFromRule(rule, { isClone: true });
}

export function closeRuleModal() {
    const modal = document.getElementById("ruleModal");
    if (modal) modal.classList.remove("show");
    currentEditingRuleId = null;
    resetRuleAdvisorUI();
    const portEl = document.getElementById("formPort");
    if (portEl) portEl.classList.remove("is-conflict");
    const alertEl = document.getElementById("inboundPortAlert");
    if (alertEl) {
        alertEl.style.display = "none";
        alertEl.innerHTML = "";
    }
}

export function renderDestinationsList() {
    const container = document.getElementById("destinationsContainer");
    if (!container) return;
    container.innerHTML = "";
    currentModalDestinations.forEach((dest, idx) => {
        const row = renderDestinationRow(dest, idx, currentModalDestinations.length);
        container.appendChild(row);
    });
    if (!lastNetwork) {
        ensureNetworkInterfacesLoaded();
    }
}

let networkFetchPromise = null;
function ensureNetworkInterfacesLoaded() {
    if (networkFetchPromise) return;
    networkFetchPromise = fetch(`${API_BASE}/network/interfaces`)
        .then(r => (r.ok ? r.json() : null))
        .then(net => {
            if (net && typeof net === "object") {
                setLastNetwork(net);
                document.querySelectorAll("#destinationsContainer .iface-multiselect").forEach(ms => {
                    const grp = ms.parentElement;
                    const hidden = grp ? grp.querySelector("input[type='hidden']") : null;
                    const menu = ms.querySelector(".iface-dropdown-menu");
                    const triggerText = ms.querySelector(".iface-trigger-text");
                    const prevVal = (hidden && hidden.value) || "";
                    const isIngress = ms.dataset.autoMode === "ingress";
                    if (menu) menu.innerHTML = buildTunnelIfaceMenuHtml(prevVal, isIngress);
                    if (triggerText) triggerText.innerHTML = buildTunnelIfaceTriggerHtml(prevVal, isIngress);
                });
                document.querySelectorAll("#destinationsContainer .priority-box").forEach(box => {
                    const sel = box.querySelector(".dest-type");
                    if (sel) handleDestTypeChange(sel);
                    refreshDsrFlowPreview(box);
                });
            }
        })
        .catch(() => {})
        .finally(() => { networkFetchPromise = null; });
}

function getAvailableServerInterfaces() {
    const entries = [];
    const seen = new Set();
    const net = lastNetwork || {};

    (Array.isArray(net.tunnel_interfaces) ? net.tunnel_interfaces : []).forEach(tObj => {
        const name = String((tObj && tObj.name) || "").trim();
        if (!name || seen.has(name)) return;
        seen.add(name);
        const ipPart = tObj.ip && tObj.ip !== "No IP assigned" ? tObj.ip : "";
        const peerPart = String((tObj && tObj.peer_ip) || "").trim();
        const pingPart = String((tObj && tObj.target_to_ping) || "").trim();
        const statePart = String(tObj.state || "UP").toUpperCase();
        entries.push({
            name,
            ip: ipPart,
            peerIp: peerPart,
            targetToPing: pingPart,
            isTunnel: true,
            up: statePart === "UP",
            label: `${name} (${tObj.type || "Tunnel"}${ipPart ? ` · ${ipPart}` : ""}${peerPart ? ` -> ${peerPart}` : ""} · ${statePart})`
        });
    });

    (Array.isArray(net.server_ips) ? net.server_ips : []).forEach(sObj => {
        const name = String((sObj && sObj.interface) || "").trim();
        if (!name || seen.has(name)) return;
        seen.add(name);
        const ipPart = sObj.ip || "";
        entries.push({
            name,
            ip: ipPart,
            peerIp: "",
            targetToPing: "",
            isTunnel: false,
            up: true,
            label: `${name} (WAN${ipPart ? ` · ${ipPart}` : ""})`
        });
    });

    const primaryName = String(net.primary_interface || "").trim();
    if (primaryName && !seen.has(primaryName)) {
        seen.add(primaryName);
        entries.push({ name: primaryName, ip: "", peerIp: "", targetToPing: "", isTunnel: false, up: true, label: `${primaryName} (Primary WAN)` });
    }
    return entries;
}

function findSuggestedTunnelInterface(list, targetHost = "", isIngress = false) {
    if (!list || list.length === 0) return null;
    const cleanTarget = String(targetHost || "").trim().toLowerCase();

    // 1. Direct match on peer IP, ping target, or local IP
    if (cleanTarget) {
        const direct = list.find(item =>
            item.isTunnel && (
                (item.peerIp && item.peerIp.toLowerCase() === cleanTarget) ||
                (item.targetToPing && item.targetToPing.toLowerCase() === cleanTarget) ||
                (item.ip && item.ip.toLowerCase() === cleanTarget)
            )
        );
        if (direct) return direct.name;

        // 2. Subnet match (/24 or /30, e.g. 10.80.15.x)
        const parts = cleanTarget.split(".");
        if (parts.length === 4) {
            const prefix = `${parts[0]}.${parts[1]}.${parts[2]}.`;
            const subnetMatch = list.find(item => item.isTunnel && item.ip && item.ip.startsWith(prefix));
            if (subnetMatch) return subnetMatch.name;
        }
    }

    // 3. For Inbound Tunnel Interface (DSR Relay), suggest the first active/UP tunnel
    if (isIngress) {
        const upTunnel = list.find(item => item.isTunnel && item.up);
        if (upTunnel) return upTunnel.name;
    }

    return null;
}

function buildTunnelIfaceTriggerHtml(selectedVal = "", isIngress = false) {
    const cur = String(selectedVal || "").trim();
    if (!cur) {
        const autoText = isIngress
            ? t("modal.ingress_iface_auto", {}, "Auto (All Non-WAN)")
            : t("modal.tunnel_iface_auto", {}, "Auto (Kernel Route)");
        return `<span class="iface-trigger-auto">${escapeHtml(autoText)}</span>`;
    }
    const list = getAvailableServerInterfaces();
    const match = list.find(item => item.name === cur);
    const up = match ? match.up : true;
    const ip = match && match.ip ? ` <small>${escapeHtml(match.ip)}</small>` : "";
    return `<span class="iface-dot ${up ? "is-up" : "is-down"}"></span><span class="iface-trigger-name font-mono">${escapeHtml(cur)}</span>${ip}`;
}

function buildTunnelIfaceMenuHtml(selectedVal = "", isIngress = false, targetHost = "") {
    const cur = String(selectedVal || "").trim();
    const autoLabel = escapeHtml(
        isIngress
            ? t("modal.ingress_iface_auto", {}, "Auto (All Non-WAN)")
            : t("modal.tunnel_iface_auto", {}, "Auto (Kernel Route)")
    );
    const checkSvg = `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg>`;
    const list = getAvailableServerInterfaces();
    const suggestedName = findSuggestedTunnelInterface(list, targetHost, isIngress);

    let html = `
        <button type="button" class="iface-option ${!cur ? "is-checked" : ""}" data-iface="">
            <span class="iface-checkbox">${!cur ? checkSvg : ""}</span>
            <span class="iface-opt-name">${autoLabel}</span>
        </button>`;

    // Sort list so that the suggested interface appears right after Auto
    const sortedList = [...list].sort((a, b) => {
        if (a.name === suggestedName) return -1;
        if (b.name === suggestedName) return 1;
        return 0;
    });

    let foundSelected = !cur;
    sortedList.forEach(item => {
        const isSel = Boolean(cur && cur === item.name);
        const isSugg = Boolean(suggestedName && item.name === suggestedName);
        if (isSel) foundSelected = true;
        html += `
        <button type="button" class="iface-option ${isSel ? "is-checked" : ""} ${isSugg ? "is-suggested" : ""}" data-iface="${escapeHtml(item.name)}" title="${escapeHtml(item.label)}">
            <span class="iface-checkbox">${isSel ? checkSvg : ""}</span>
            <span class="iface-dot ${item.up ? "is-up" : "is-down"}"></span>
            <span class="iface-opt-name font-mono">${escapeHtml(item.name)}</span>
            ${item.ip ? `<small class="iface-opt-ip font-mono">${escapeHtml(item.ip)}</small>` : ""}
            ${isSugg ? `<span class="iface-suggest-badge">${escapeHtml(t("modal.suggested", {}, "Suggested"))}</span>` : ""}
        </button>`;
    });
    if (cur && !foundSelected) {
        html += `
        <button type="button" class="iface-option is-checked" data-iface="${escapeHtml(cur)}" title="Saved interface">
            <span class="iface-checkbox">${checkSvg}</span>
            <span class="iface-dot is-up"></span>
            <span class="iface-opt-name font-mono">${escapeHtml(cur)}</span>
            <small class="iface-opt-ip font-mono">saved</small>
        </button>`;
    }
    return html;
}

let currentExcludedTags = [];

function renderExcludedTagChips() {
    const chipsEl = document.getElementById("exclTagChips");
    const hiddenEl = document.getElementById("formExcludedPorts");
    if (hiddenEl) {
        hiddenEl.value = currentExcludedTags.join(", ");
    }
    if (!chipsEl) return;
    chipsEl.innerHTML = currentExcludedTags.map(p => (
        `<span class="xfwd-tag-chip" data-port="${escapeHtml(p)}"><span>${escapeHtml(p)}</span><button type="button" class="xfwd-tag-remove" data-remove-port="${escapeHtml(p)}" aria-label="Remove ${escapeHtml(p)}">&times;</button></span>`
    )).join("");
}

function setExcludedTags(portsArr) {
    const parsed = parseExcludedPortsInput(Array.isArray(portsArr) ? portsArr.join(",") : String(portsArr || ""));
    currentExcludedTags = parsed || [];
    const inlineEl = document.getElementById("exclTagText");
    if (inlineEl) inlineEl.value = "";
    renderExcludedTagChips();
}

function addExcludedTokens(rawText, triggerRangeFill = true) {
    const tokens = String(rawText || "").split(/[\s,]+/).filter(Boolean);
    if (tokens.length === 0) return true;
    const next = new Set(currentExcludedTags);
    for (const tok of tokens) {
        const parsed = parseExcludedPortsInput(tok);
        if (parsed === null || parsed.length === 0) {
            showToast(`Invalid port token '${tok}'`, "warn");
            return false;
        }
        parsed.forEach(p => next.add(p));
    }
    currentExcludedTags = Array.from(next).sort((a, b) => a - b);
    renderExcludedTagChips();
    if (triggerRangeFill && currentExcludedTags.length > 0) {
        const formPortInput = document.getElementById("formPort");
        if (formPortInput) {
            const cur = parsePortSpec(formPortInput.value);
            if (!cur || !cur.rangeStr || cur.excludedPorts) {
                formPortInput.value = "1-65535";
            }
        }
        refreshRangeConstraintUI();
        if (!currentEditingRuleId) {
            document.querySelectorAll("#destinationsContainer .dest-port").forEach(input => {
                if (!input.value) input.value = "1-65535";
            });
        }
    }
    return true;
}

function getDetectedServerIps() {
    const net = lastNetwork || {};
    const list = [];
    const seen = new Set();

    (Array.isArray(net.server_ips) ? net.server_ips : []).forEach(sObj => {
        const ip = String((sObj && sObj.ip) || "").trim();
        if (!ip || seen.has(ip)) return;
        seen.add(ip);
        list.push({
            ip,
            iface: String((sObj && sObj.interface) || "WAN").trim(),
            isPrimary: Boolean(sObj && sObj.is_primary),
            version: sObj && sObj.version === 6 ? 6 : 4
        });
    });

    return list;
}

function getDetectedTunnelPresets() {
    const net = lastNetwork || {};
    const primaryIface = String(net.primary_interface || "eth0").trim();
    const list = [];
    const seen = new Set();
    (Array.isArray(net.tunnel_interfaces) ? net.tunnel_interfaces : []).forEach(tObj => {
        const name = String((tObj && tObj.name) || "").trim();
        if (!name || name === primaryIface || seen.has(name)) return;
        seen.add(name);
        const localIp = (tObj.ip && tObj.ip !== "No IP assigned") ? String(tObj.ip).trim() : "";
        const peerIp = String((tObj && (tObj.peer_ip || tObj.target_to_ping || tObj.remote_ip)) || "").trim();
        list.push({ name, localIp, peerIp, state: String(tObj.state || "UP").toUpperCase() });
    });
    return list;
}

function normalizeComboIp(val) {
    return String(val || "").trim().replace(/^\[|\]$/g, "").toLowerCase();
}

/**
 * Collects unique destination IPs used across all existing rules, excluding tunnel IPs,
 * sorted descending by port usage count.
 */
function collectUsedNonTunnelIps(tunnelIpSet) {
    const byIp = new Map();
    (Array.isArray(currentRules) ? currentRules : []).forEach(r => {
        if (!r || typeof r !== "object") return;
        const seenInRule = new Set();
        (Array.isArray(r.destinations) ? r.destinations : []).forEach(d => {
            if (!d || typeof d !== "object") return;
            const candidates = [];
            if (d.target) candidates.push(d.target);
            if (d.exit_target) candidates.push(d.exit_target);
            if (d.lb_enabled && Array.isArray(d.lb_targets)) {
                d.lb_targets.forEach(m => {
                    if (m && m.target) candidates.push(m.target);
                });
            }
            candidates.forEach(rawT => {
                const display = String(rawT || "").trim().replace(/^\[|\]$/g, "");
                const ip = normalizeComboIp(display);
                if (!ip || seenInRule.has(ip) || (tunnelIpSet && tunnelIpSet.has(ip))) return;
                seenInRule.add(ip);
                if (!byIp.has(ip)) {
                    byIp.set(ip, { ip, display, count: 0 });
                }
                byIp.get(ip).count += 1;
            });
        });
    });
    return Array.from(byIp.values())
        .sort((a, b) => b.count - a.count || a.ip.localeCompare(b.ip, undefined, { numeric: true }));
}

/** Builds dropdown options for Target Host / Tunnel IP combobox (Tunnel IPs + Used Non-Tunnel IPs). */
export function buildTargetIpMenuHtml(type, currentVal = "", options = {}) {
    const mode = options.mode || "target";
    const comboKind = options.comboKind || (mode === "lb" ? "lb_target" : (mode === "exit" ? "exit" : "tunnel"));
    const isDsrDirectLocal = (type === "nftables_dsr_direct" && mode === "target");
    const isDsrSynack = (type === "nftables_dsr_synack" && mode === "target");
    const cur = normalizeComboIp(currentVal);
    const checkSvg = `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg>`;

    const allPresets = getDetectedTunnelPresets();
    const tunnelIpSet = new Set();
    allPresets.forEach(p => {
        if (p.localIp) tunnelIpSet.add(normalizeComboIp(p.localIp));
        if (p.peerIp) tunnelIpSet.add(normalizeComboIp(p.peerIp));
    });

    const tunnelPresets = allPresets.filter(p => isDsrDirectLocal ? Boolean(p.localIp) : Boolean(p.peerIp));
    const firstUp = tunnelPresets.find(p => p.state === "UP");
    let html = "";

    if (tunnelPresets.length > 0) {
        html += `<div class="ip-combo-section-hdr">${escapeHtml(t("modal.combo_tunnel_ips", {}, "Tunnel IPs"))}</div>`;
        html += tunnelPresets.map(p => {
            const chipIp = isDsrDirectLocal ? p.localIp : p.peerIp;
            const isSel = Boolean(cur && cur === normalizeComboIp(chipIp));
            const isSugg = Boolean((isDsrDirectLocal || isDsrSynack) && firstUp && firstUp.name === p.name);
            const isUp = p.state === "UP";
            return `
            <button type="button" class="iface-option ip-combo-option ${isSel ? "is-checked" : ""} ${isSugg ? "is-suggested" : ""}" data-combo-kind="${escapeHtml(comboKind)}" data-ip="${escapeHtml(chipIp)}" data-iface="${escapeHtml(p.name)}">
                <span class="iface-checkbox">${isSel ? checkSvg : ""}</span>
                <span class="iface-dot ${isUp ? "is-up" : "is-down"}"></span>
                <span class="iface-opt-name font-mono">${escapeHtml(p.name)}</span>
                <small class="iface-opt-ip font-mono">${escapeHtml(chipIp)}</small>
                ${isSugg ? `<span class="iface-suggest-badge">${escapeHtml(t("modal.suggested", {}, "Suggested"))}</span>` : ""}
            </button>`;
        }).join("");
    }

    if (!isDsrDirectLocal) {
        const usedIps = collectUsedNonTunnelIps(tunnelIpSet);
        if (usedIps.length > 0) {
            html += `<div class="ip-combo-section-hdr is-used-hdr">${escapeHtml(t("modal.combo_used_ips", {}, "Used in Other Ports (Non-Tunnel)"))}</div>`;
            html += usedIps.map(item => {
                const isSel = Boolean(cur && cur === item.ip);
                const countText = item.count === 1
                    ? t("modal.combo_port_one", {}, "1 port")
                    : t("modal.combo_ports_count", { count: item.count }, `${item.count} ports`);
                return `
                <button type="button" class="iface-option ip-combo-option is-used-ip ${isSel ? "is-checked" : ""}" data-combo-kind="${escapeHtml(comboKind)}" data-ip="${escapeHtml(item.display)}" data-iface="">
                    <span class="iface-checkbox">${isSel ? checkSvg : ""}</span>
                    <span class="iface-dot is-used"></span>
                    <span class="iface-opt-name font-mono">${escapeHtml(item.display)}</span>
                    <span class="ip-used-count-badge">${escapeHtml(countText)}</span>
                </button>`;
            }).join("");
        }
    }

    return html;
}

/** Filters visible `.ip-combo-option` items inside `wrap` and hides empty section headers. */
export function filterIpComboMenu(wrap, rawQuery = "") {
    if (!wrap) return;
    const menu = wrap.querySelector(".ip-combo-menu");
    if (!menu) return;
    const q = String(rawQuery || "").trim().toLowerCase();
    const children = Array.from(menu.children);
    let currentHeader = null;
    let visibleInSection = 0;

    const flushHeader = () => {
        if (currentHeader) {
            currentHeader.style.display = visibleInSection > 0 ? "" : "none";
        }
    };

    children.forEach(el => {
        if (el.classList.contains("ip-combo-section-hdr")) {
            flushHeader();
            currentHeader = el;
            visibleInSection = 0;
            return;
        }
        if (el.classList.contains("ip-combo-option")) {
            const ip = (el.dataset.ip || "").toLowerCase();
            const iface = (el.dataset.iface || "").toLowerCase();
            const matches = !q || ip.includes(q) || iface.includes(q);
            el.style.display = matches ? "" : "none";
            if (matches) visibleInSection += 1;
        }
    });
    flushHeader();
}

function buildDsrTunnelMenuHtml(type, currentVal = "") {
    return buildTargetIpMenuHtml(type, currentVal, { mode: "target", comboKind: "tunnel" });
}

/** Builds dropdown options for Server WAN IP combobox (Iran Public IP / SNAT IP). */
export function buildServerIpMenuHtml(currentVal = "", allowAuto = true, comboKind = "spoof") {
    const ips = getDetectedServerIps();
    if (ips.length === 0) return "";
    const cur = String(currentVal || "").trim().toLowerCase();
    const checkSvg = `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg>`;
    let html = "";
    if (allowAuto) {
        const isAuto = !cur;
        html += `
        <button type="button" class="iface-option ip-combo-option ${isAuto ? "is-checked" : ""}" data-combo-kind="${comboKind}" data-ip="">
            <span class="iface-checkbox">${isAuto ? checkSvg : ""}</span>
            <span class="iface-opt-name">${escapeHtml(t("modal.tunnel_iface_auto_tag", {}, "Auto"))} (WAN)</span>
        </button>`;
    }
    ips.forEach(s => {
        const isSel = Boolean(cur && cur === s.ip.toLowerCase());
        const isSugg = Boolean(s.isPrimary);
        html += `
        <button type="button" class="iface-option ip-combo-option ${isSel ? "is-checked" : ""} ${isSugg ? "is-suggested" : ""}" data-combo-kind="${comboKind}" data-ip="${escapeHtml(s.ip)}">
            <span class="iface-checkbox">${isSel ? checkSvg : ""}</span>
            <span class="iface-dot is-up"></span>
            <span class="iface-opt-name font-mono">${escapeHtml(s.ip)}</span>
            <small class="iface-opt-ip font-mono">${escapeHtml(s.iface)}</small>
            ${isSugg ? `<span class="iface-suggest-badge">${escapeHtml(t("common.primary", {}, "Primary"))}</span>` : ""}
        </button>`;
    });
    return html;
}

const DSR_STATELESS_TYPES = new Set(["nftables_dsr_synack", "nftables_dsr_direct"]);

function normalizeDsrTarget(target) {
    return String(target || "").trim().replace(/^\[|\]$/g, "").toLowerCase();
}

function getModalEditingRuleId() {
    const idEl = document.getElementById("editRuleId") || document.getElementById("ruleId");
    const raw = (idEl && idEl.value) ? idEl.value.trim() : "";
    return raw || currentEditingRuleId || "";
}

function collectUsedDsrPorts(dType, target) {
    const used = new Map();
    if (!DSR_STATELESS_TYPES.has(dType)) return used;
    const cleanT = normalizeDsrTarget(target);
    const editId = getModalEditingRuleId();
    (Array.isArray(currentRules) ? currentRules : []).forEach(r => {
        if (!r || typeof r !== "object") return;
        const rid = String(getRuleId(r) || r.id || "");
        if (editId && rid === editId) return;
        const rPort = parseInt(r.port || "0", 10);
        if (!rPort) return;
        (Array.isArray(r.destinations) ? r.destinations : []).forEach(d => {
            if (!d || d.enabled === false || d.type !== dType) return;
            const dT = normalizeDsrTarget(d.target);
            if (cleanT && dT !== cleanT) return;
            const effPort = parseInt(d.port || rPort, 10);
            if (effPort >= 1 && effPort <= 65535 && !used.has(effPort)) {
                used.set(effPort, r);
            }
        });
    });
    return used;
}

function suggestFreeDsrPort(dType, target, preferredPort = null) {
    const used = collectUsedDsrPorts(dType, target);
    const parsedPref = parseInt(preferredPort || "0", 10);
    const startFrom = (parsedPref >= 1 && parsedPref <= 65535) ? parsedPref : 24443;
    if (!used.has(startFrom)) return startFrom;
    for (let p = 24443; p <= 65535; p++) {
        if (!used.has(p)) return p;
    }
    for (let p = startFrom + 1; p <= 65535; p++) {
        if (!used.has(p)) return p;
    }
    for (let p = 1024; p < 24443; p++) {
        if (!used.has(p)) return p;
    }
    return startFrom;
}

function findConflictingDsrRule(dType, target, backendPort) {
    if (!DSR_STATELESS_TYPES.has(dType)) return null;
    const cleanT = normalizeDsrTarget(target);
    const effPort = parseInt(backendPort || "0", 10);
    if (!cleanT || !effPort) return null;
    const used = collectUsedDsrPorts(dType, cleanT);
    const conflict = used.get(effPort) || null;
    if (!conflict) return null;
    const inboundSpec = getCurrentInboundSpec();
    const fallbackPref = (inboundSpec && inboundSpec.start && inboundSpec.start !== effPort)
        ? inboundSpec.start
        : (effPort < 65535 ? effPort + 1 : 24443);
    return {
        conflictRule: conflict,
        effPort,
        suggestedPort: suggestFreeDsrPort(dType, cleanT, fallbackPref)
    };
}

function buildDsrFlowPreviewHtml(opts) {
    const type = opts.type || "";
    if (!DSR_STATELESS_TYPES.has(type)) return "";
    const inPort = escapeHtml(String(opts.inboundPort || "1036"));
    const target = escapeHtml(opts.target || "10.250.51.2");
    const port = escapeHtml(String(opts.port || opts.inboundPort || "1036"));
    const spoofIp = escapeHtml(opts.spoofIp || (opts.wanIp || "Iran-IP"));
    const tunIface = escapeHtml(opts.iface || "esp1");
    const wanIface = escapeHtml(opts.wanIface || "eth0");
    const exitTarget = escapeHtml(opts.exitTarget || "");
    const exitPort = escapeHtml(String(opts.exitPort || opts.inboundPort || "1036"));

    let conflictHtml = "";
    if (opts.conflictInfo && opts.conflictInfo.conflictRule) {
        const cr = opts.conflictInfo.conflictRule;
        const ruleLbl = String(cr.port_range || cr.port || getRuleId(cr) || cr.id || "");
        const sug = opts.conflictInfo.suggestedPort;
        const msg = t("modal.dsr_conflict_msg", {
            port: opts.conflictInfo.effPort,
            target: opts.target || "",
            rule: ruleLbl
        }, `Port ${opts.conflictInfo.effPort} on ${opts.target || ""} is already used by rule :${ruleLbl}. Stateless DSR requires a unique backend port per rule.`);
        const btnTxt = t("modal.dsr_use_port", { port: sug }, `Use :${sug}`);
        conflictHtml = `
            <div class="dsr-conflict-alert">
                <span class="dsr-conflict-text">${escapeHtml(msg)}</span>
                <button type="button" class="btn-dsr-use-port font-mono" onclick="window.applySuggestedDsrPort(this, ${sug})">${escapeHtml(btnTxt)}</button>
            </div>
        `;
    }

    const flowIcon = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M5 12h14"/><path d="M13 6l6 6-6 6"/></svg>`;
    const arrowSvg = `<span class="dsr-arrow" aria-hidden="true">→</span>`;
    const isHybridUdp = (String(opts.proto || "tcp").toLowerCase() === "both");
    const udpLabel = escapeHtml(t("modal.dsr_udp_dnat", {}, "2-Way Tunnel DNAT"));

    if (type === "nftables_dsr_synack") {
        const modeLabel = escapeHtml(t("modal.dsr_mode_synack", {}, "SYN-ACK Bypass"));
        const directLabel = escapeHtml(t("modal.dsr_direct_outside", {}, "Download Direct from Outside"));
        const udpRow = isHybridUdp ? `
                <div class="dsr-flow-row">
                    <span class="dsr-flow-tag is-up">UDP</span>
                    <div class="dsr-flow-hops">
                        <span class="dsr-hop is-client">Client</span>
                        ${arrowSvg}
                        <span class="dsr-hop is-iface font-mono">${tunIface}</span>
                        ${arrowSvg}
                        <span class="dsr-hop is-endpoint font-mono">${target}:${port}</span>
                        <span class="dsr-hop-sep">·</span>
                        <span class="dsr-hop is-label">${udpLabel}</span>
                    </div>
                </div>` : "";
        return `
            ${conflictHtml}
            <div class="dsr-flow-header">
                <span class="dsr-flow-title">${flowIcon}<span>${escapeHtml(t("modal.dsr_flow_label", {}, "Traffic Flow Preview"))}</span></span>
                <span class="dsr-flow-mode-pill">${modeLabel}</span>
            </div>
            <div class="dsr-flow-rows">
                <div class="dsr-flow-row">
                    <span class="dsr-flow-tag is-up">↑ UP</span>
                    <div class="dsr-flow-hops">
                        <span class="dsr-hop is-client">Client</span>
                        ${arrowSvg}
                        <span class="dsr-hop is-endpoint font-mono">${spoofIp}:${inPort}</span>
                        ${arrowSvg}
                        <span class="dsr-hop is-iface font-mono">${tunIface}</span>
                        ${arrowSvg}
                        <span class="dsr-hop is-endpoint font-mono">${target}:${port}</span>
                    </div>
                </div>
                <div class="dsr-flow-row">
                    <span class="dsr-flow-tag is-ret">↓ RET</span>
                    <div class="dsr-flow-hops">
                        <span class="dsr-hop is-label">SYN-ACK</span>
                        ${arrowSvg}
                        <span class="dsr-hop is-iface font-mono">${tunIface}</span>
                        <span class="dsr-hop-sep">·</span>
                        <span class="dsr-hop is-direct">${directLabel}</span>
                    </div>
                </div>
                ${udpRow}
            </div>
        `;
    }
    const modeLabel = exitTarget
        ? escapeHtml(t("modal.dsr_mode_direct_3hop", {}, "3-Server Relay"))
        : escapeHtml(t("modal.dsr_mode_direct_local", {}, "Local Service"));
    const hop2 = exitTarget
        ? `${arrowSvg}<span class="dsr-hop is-label">HAProxy</span>${arrowSvg}<span class="dsr-hop is-endpoint font-mono">${exitTarget}:${exitPort}</span>`
        : `${arrowSvg}<span class="dsr-hop is-client">Local Service</span>`;
    const directUdpTarget = exitTarget
        ? `${arrowSvg}<span class="dsr-hop is-endpoint font-mono">${exitTarget}:${exitPort}</span>`
        : `${arrowSvg}<span class="dsr-hop is-client">Local Service</span>`;
    const directUdpRow = isHybridUdp ? `
            <div class="dsr-flow-row">
                <span class="dsr-flow-tag is-up">UDP</span>
                <div class="dsr-flow-hops">
                    <span class="dsr-hop is-iface font-mono">${tunIface}</span>
                    ${arrowSvg}
                    <span class="dsr-hop is-endpoint font-mono">${target}:${port}</span>
                    ${directUdpTarget}
                    <span class="dsr-hop-sep">·</span>
                    <span class="dsr-hop is-label">${udpLabel}</span>
                </div>
            </div>` : "";
    return `
        ${conflictHtml}
        <div class="dsr-flow-header">
            <span class="dsr-flow-title">${flowIcon}<span>${escapeHtml(t("modal.dsr_flow_label", {}, "Traffic Flow Preview"))}</span></span>
            <span class="dsr-flow-mode-pill">${modeLabel}</span>
        </div>
        <div class="dsr-flow-rows">
            <div class="dsr-flow-row">
                <span class="dsr-flow-tag is-up">→ IN</span>
                <div class="dsr-flow-hops">
                    <span class="dsr-hop is-iface font-mono">${tunIface}</span>
                    ${arrowSvg}
                    <span class="dsr-hop is-endpoint font-mono">${target}:${port}</span>
                    ${hop2}
                </div>
            </div>
            <div class="dsr-flow-row">
                <span class="dsr-flow-tag is-ret">↓ RET</span>
                <div class="dsr-flow-hops">
                    <span class="dsr-hop is-label">SYN-ACK</span>
                    ${arrowSvg}
                    <span class="dsr-hop is-iface font-mono">${tunIface}</span>
                    <span class="dsr-hop-sep">·</span>
                    <span class="dsr-hop is-label">Download</span>
                    ${arrowSvg}
                    <span class="dsr-hop is-iface font-mono">${wanIface}</span>
                    <span class="dsr-hop-sep">as</span>
                    <span class="dsr-hop is-endpoint font-mono">${spoofIp}:${inPort}</span>
                </div>
            </div>
            ${directUdpRow}
        </div>
    `;
}

const RULE_SCENARIO_PRESETS = {
    vless_tcp: {
        proto: "tcp",
        type: "nftables",
        typeLabel: "NFTables (Kernel DNAT) / DSR Hybrid",
        tunKey: "modal.adv_desc_vless_tcp_tun",
        tunFallback: "ESP-Direct, GRE-FOU, or IPIP-FOU (use TCP-TUN if UDP/ESP is throttled)",
        typeKey: "modal.adv_desc_vless_tcp_type",
        typeFallback: "NFTables (Kernel DNAT) for safest 2-way stability, or DSR Hybrid (Iran + Outside) for direct Outside download (requires BCP38 check)."
    },
    wireguard_udp: {
        proto: "udp",
        type: "nftables",
        typeLabel: "NFTables (Kernel DNAT)",
        tunKey: "modal.adv_desc_wg_udp_tun",
        tunFallback: "GRE-FOU, IPIP-FOU, or ESP-Direct (avoid TCP-TUN for UDP-heavy VPNs)",
        typeKey: "modal.adv_desc_wg_udp_type",
        typeFallback: "NFTables (Kernel DNAT) — reliable 2-way UDP behind CGNAT. Use DSR Classic · Iran only if Outside ISP permits UDP spoofing."
    },
    openvpn_mixed: {
        proto: "both",
        type: "nftables",
        typeLabel: "NFTables (Kernel DNAT)",
        tunKey: "modal.adv_desc_ovpn_tun",
        tunFallback: "ESP-Direct or GRE-FOU (for TCP+UDP & ranges); TCP-TUN on strict networks",
        typeKey: "modal.adv_desc_ovpn_type",
        typeFallback: "NFTables (Kernel DNAT) — supports TCP+UDP, 1:1 port ranges, exclusions, and Load Balancing seamlessly."
    },
    direct_ipv6: {
        proto: "tcp",
        type: "haproxy",
        typeLabel: "HAProxy (IPv6)",
        tunKey: "modal.adv_desc_ipv6_tun",
        tunFallback: "No Tunnel needed (direct IPv6 between Iran & Outside)",
        typeKey: "modal.adv_desc_ipv6_type",
        typeFallback: "HAProxy (IPv6) — zero-copy kernel splice, native PROXY v2 & L4 health probing (Priority #1 recommended)."
    }
};

/**
 * Clears active advisor chip selection and hides the recommendation banner.
 */
function resetRuleAdvisorUI() {
    activeAdvisorScenario = null;
    document.querySelectorAll("#ruleAdvisorChips .advisor-chip").forEach(btn => btn.classList.remove("is-active"));
    const recEl = document.getElementById("ruleAdvisorRec");
    if (recEl) {
        recEl.style.display = "none";
        recEl.innerHTML = "";
    }
}

/**
 * Toggles or renders the tunnel & forwarding recommendation banner for a workload preset.
 */
function selectRuleAdvisorScenario(scenarioKey, forceOpen = false) {
    const chipsWrap = document.getElementById("ruleAdvisorChips");
    const recEl = document.getElementById("ruleAdvisorRec");
    if (!chipsWrap || !recEl) return;
    const targetBtn = chipsWrap.querySelector(`.advisor-chip[data-scenario="${scenarioKey}"]`);
    const wasActive = Boolean(targetBtn && targetBtn.classList.contains("is-active"));
    chipsWrap.querySelectorAll(".advisor-chip").forEach(btn => btn.classList.remove("is-active"));

    if ((!forceOpen && wasActive) || !RULE_SCENARIO_PRESETS[scenarioKey]) {
        activeAdvisorScenario = null;
        recEl.style.display = "none";
        recEl.innerHTML = "";
        return;
    }

    activeAdvisorScenario = scenarioKey;
    const spec = RULE_SCENARIO_PRESETS[scenarioKey];
    if (targetBtn) targetBtn.classList.add("is-active");
    const tunLbl = escapeHtml(t("modal.adv_tunnel_lbl", {}, "Best Tunnel"));
    const typeLbl = escapeHtml(t("modal.adv_method_lbl", {}, "Best Type"));
    const tunDesc = escapeHtml(t(spec.tunKey, {}, spec.tunFallback));
    const typeDesc = escapeHtml(t(spec.typeKey, {}, spec.typeFallback));
    const applyLbl = escapeHtml(t("modal.adv_apply_btn", {}, "Apply Protocol & Type"));

    recEl.innerHTML = `
        <div class="advisor-rec-lines">
            <div class="advisor-rec-row">
                <span class="advisor-rec-key">${tunLbl}</span>
                <span class="advisor-rec-val">${tunDesc}</span>
            </div>
            <div class="advisor-rec-row">
                <span class="advisor-rec-key">${typeLbl}</span>
                <span class="advisor-rec-val">${typeDesc}</span>
            </div>
        </div>
        <div class="advisor-rec-actions">
            <button type="button" class="btn-advisor-apply" data-apply-scenario="${escapeHtml(scenarioKey)}">${applyLbl}</button>
        </div>
    `;
    recEl.style.display = "flex";
}

/**
 * Applies a recommended protocol and Priority #1 forwarding type without overwriting user IPs.
 */
function applyRuleAdvisorPreset(scenarioKey) {
    const spec = RULE_SCENARIO_PRESETS[scenarioKey];
    if (!spec) return;
    const protoEl = document.getElementById("formProto");
    if (protoEl) {
        protoEl.value = spec.proto;
    }
    const inbound = getCurrentInboundSpec();
    const isRange = Boolean(inbound && inbound.rangeStr);
    const firstBox = document.querySelector("#destinationsContainer .priority-box");
    const targetType = (isRange && !isRangeCompatibleType(spec.type)) ? "nftables" : spec.type;
    const appliedTypeLabel = (targetType === "nftables" && spec.type !== "nftables") ? "NFTables (Kernel DNAT)" : spec.typeLabel;
    if (firstBox) {
        const typeSelect = firstBox.querySelector(".dest-type");
        if (typeSelect) {
            typeSelect.innerHTML = buildDestTypeOptionsHtml(targetType, isRange, spec.proto);
            typeSelect.value = targetType;
            if (currentModalDestinations[0]) {
                currentModalDestinations[0].type = targetType;
            }
            handleDestTypeChange(typeSelect);
        }
    }
    refreshProtocolConstraintUI(true);
    showToast(
        t("modal.adv_applied_toast", { proto: spec.proto.toUpperCase(), type: appliedTypeLabel }, `Applied ${spec.proto.toUpperCase()} + ${appliedTypeLabel} recommendation to Priority #1`),
        "success"
    );
}

function getMethodGuideData(type, proto) {
    const p = String(proto || "both").toLowerCase();
    const map = {
        haproxy: {
            forKey: "modal.method_guide_haproxy_for",
            forFb: "Direct IPv6 VLESS / Trojan / Reality (TCP or Mixed)",
            tunKey: "modal.method_guide_haproxy_tun",
            tunFb: "None (Direct IPv6)",
            noteKey: "modal.method_guide_haproxy_note",
            noteFb: "Zero-copy splice, supports PROXY v2 & L4 health check; UDP auto-uses Nginx."
        },
        nginx: {
            forKey: "modal.method_guide_nginx_for",
            forFb: "IPv4 / Domain direct proxy, Mixed TCP+UDP & Least-Conn LB",
            tunKey: "modal.method_guide_nginx_tun",
            tunFb: "None or any Tunnel IP",
            noteKey: "modal.method_guide_nginx_note",
            noteFb: "Single port only; supports up to 16 LB backends with passive fail detection."
        },
        nftables: {
            forKey: "modal.method_guide_nftables_for",
            forFb: "WireGuard, OpenVPN, Hysteria2, VLESS & Port Ranges",
            tunKey: "modal.method_guide_nftables_tun",
            tunFb: "ESP-Direct, GRE-FOU, IPIP-FOU, TCP-TUN, AWG",
            noteKey: "modal.method_guide_nftables_note",
            noteFb: "2-way Kernel DNAT (O(1) maps + MSS clamp); works everywhere with zero BCP38 issues."
        },
        nftables_dsr: {
            forKey: "modal.method_guide_dsr_for",
            forFb: "Full-return UDP/TCP/IPv6/Range DSR on Iran (no conntrack)",
            tunKey: "modal.method_guide_dsr_tun",
            tunFb: "ESP-Direct, GRE-FOU, IPIP-FOU (Iran → Outside)",
            noteKey: "modal.method_guide_dsr_note",
            noteFb: "Requires 1:1 identical port and Outside DSR return/Spoof setup (no conntrack on Iran)."
        },
        nftables_dsr_relay: {
            forKey: "modal.method_guide_dsr_relay_for",
            forFb: "3-Server Outside intermediate relay (SNAT to 3rd server)",
            tunKey: "modal.method_guide_dsr_relay_tun",
            tunFb: "Receives from DSR Classic · Iran",
            noteKey: "modal.method_guide_dsr_relay_note",
            noteFb: "Uses conntrack+SNAT on Outside; returns directly to client with Iran IP (hides client IP from 3rd server)."
        },
        nftables_dsr_synack: {
            forKey: "modal.method_guide_dsr_synack_for",
            forFb: "High-speed TCP VLESS / Reality / SSH on Iran (single IPv4 port)",
            tunKey: "modal.method_guide_dsr_synack_tun",
            tunFb: "ESP-Direct, GRE-FOU, IPIP-FOU (paired with DSR Hybrid · Outside)",
            noteKey: p === "both" ? "modal.method_guide_dsr_synack_note_both" : "modal.method_guide_dsr_synack_note_tcp",
            noteFb: p === "both"
                ? "TCP uses SYN-ACK DSR; UDP falls back to 2-way tunnel DNAT. For UDP-only services (e.g. WireGuard), use NFTables (Kernel DNAT) + UDP."
                : "Only SYN-ACK returns through tunnel; bulk download comes direct from Outside WAN."
        },
        nftables_dsr_direct: {
            forKey: "modal.method_guide_dsr_direct_for",
            forFb: "Outside receiver for DSR Hybrid (Local Xray or 3-Hop HAProxy)",
            tunKey: "modal.method_guide_dsr_direct_tun",
            tunFb: "Receives from DSR Hybrid · Iran (single IPv4 port)",
            noteKey: p === "both" ? "modal.method_guide_dsr_direct_note_both" : "modal.method_guide_dsr_direct_note_tcp",
            noteFb: p === "both"
                ? "TCP returns direct via WAN (3-Hop probes Exit TCP port); UDP uses 2-way DNAT. For UDP-only services (WireGuard), use NFTables (Kernel DNAT) + UDP."
                : "Zero conntrack TCP, drops non-tunnel access, optional 3rd-hop Exit with PROXY v2."
        }
    };
    return map[String(type || "nftables").toLowerCase()] || map.nftables;
}

export function refreshMethodGuide(box) {
    if (!box) return;
    const guideEl = box.querySelector(".dest-method-guide");
    if (!guideEl) return;
    const type = box.querySelector(".dest-type")?.value || "haproxy";
    const proto = getCurrentProtocol();
    const info = getMethodGuideData(type, proto);

    const lblFor = escapeHtml(t("modal.guide_best_for", {}, "Best for"));
    const lblTun = escapeHtml(t("modal.guide_tunnel", {}, "Tunnel"));
    const lblNote = escapeHtml(t("modal.guide_note", {}, "Note"));

    const txtFor = escapeHtml(t(info.forKey, {}, info.forFb));
    const txtTun = escapeHtml(t(info.tunKey, {}, info.tunFb));
    const txtNote = escapeHtml(t(info.noteKey, {}, info.noteFb));

    guideEl.innerHTML = `
        <div class="method-guide-line">
            <span class="method-guide-pill">${lblFor}</span>
            <span class="method-guide-text">${txtFor}</span>
            <span class="method-guide-sep">·</span>
            <span class="method-guide-pill is-tun">${lblTun}</span>
            <span class="method-guide-text">${txtTun}</span>
        </div>
        <div class="method-guide-note">
            <strong>${lblNote}:</strong> ${txtNote}
        </div>
    `;
}

export function refreshDsrFlowPreview(box) {
    if (!box) return;
    const guideEl = box.querySelector(".dest-dsr-flow-guide");
    if (!guideEl) return;
    const type = box.querySelector(".dest-type")?.value || "";
    if (!DSR_STATELESS_TYPES.has(type)) {
        guideEl.style.display = "none";
        guideEl.innerHTML = "";
        return;
    }
    const inboundSpec = getCurrentInboundSpec();
    const inboundPort = inboundSpec ? (inboundSpec.rangeStr || inboundSpec.start) : (document.getElementById("formPort")?.value.trim() || "1036");
    const target = box.querySelector(".dest-target")?.value.trim() || "";
    const port = box.querySelector(".dest-port")?.value.trim() || "";
    const spoofIp = box.querySelector(".dest-spoof-ip")?.value.trim() || "";
    const iface = type === "nftables_dsr_direct"
        ? (box.querySelector(".dest-ingress-iface")?.value.trim() || "")
        : (box.querySelector(".dest-tunnel-iface")?.value.trim() || "");
    const exitTarget = box.querySelector(".dest-exit-target")?.value.trim() || "";
    const exitPort = box.querySelector(".dest-exit-port")?.value.trim() || "";
    const net = lastNetwork || {};
    const primaryWanIp = ((net.server_ips || []).find(s => s && s.is_primary && s.version === 4) || {}).ip || "";
    const isEnabled = box.querySelector(".dest-enabled-check")?.checked ?? true;
    const effPortNum = parseInt(port || (inboundSpec ? inboundSpec.start : inboundPort) || "0", 10);
    const rawDsrConflict = isEnabled ? findConflictingDsrRule(type, target, effPortNum) : null;
    const inboundExcl = (inboundSpec && Array.isArray(inboundSpec.excludedPorts)) ? inboundSpec.excludedPorts : [];
    const liveDests = getLiveModalConflictDestinations();
    const inboundConflict = inboundSpec
        ? findConflictingInboundRule(inboundSpec, inboundExcl, currentRules, currentEditingRuleId, liveDests)
        : null;
    // Suppress redundant bottom DSR warning when Inbound Port itself is already flagged for that same rule.
    const conflictInfo = (
        rawDsrConflict && rawDsrConflict.conflictRule && inboundConflict
        && getRuleId(rawDsrConflict.conflictRule) === getRuleId(inboundConflict)
    ) ? null : rawDsrConflict;
    const proto = (document.getElementById("formProto")?.value || "both").toLowerCase();
    guideEl.innerHTML = buildDsrFlowPreviewHtml({
        type,
        proto,
        inboundPort,
        target,
        port,
        spoofIp,
        iface,
        exitTarget,
        exitPort,
        wanIp: primaryWanIp,
        wanIface: net.primary_interface || "eth0",
        conflictInfo
    });
    guideEl.style.display = "block";
}

if (typeof window !== "undefined") {
    window.fillDestSpoofIp = function (btn, ip) {
        if (!btn || !ip) return;
        const group = btn.closest(".dest-spoof-ip-group");
        if (!group) return;
        const input = group.querySelector(".dest-spoof-ip");
        if (input) {
            input.value = ip;
            input.dispatchEvent(new Event("input", { bubbles: true }));
            input.dispatchEvent(new Event("change", { bubbles: true }));
            input.focus();
        }
    };
    window.fillDsrTunnelPreset = function (btn, ifaceName, ip) {
        if (!btn) return;
        const box = btn.closest(".priority-box");
        if (!box) return;
        const dType = box.querySelector(".dest-type")?.value || "";
        const tgtEl = box.querySelector(".dest-target");
        if (tgtEl && ip) {
            tgtEl.value = ip;
        }
        const ifaceClass = dType === "nftables_dsr_direct" ? ".dest-ingress-iface" : ".dest-tunnel-iface";
        const isIngress = (dType === "nftables_dsr_direct");
        const hidden = box.querySelector(ifaceClass);
        const ms = hidden ? hidden.parentElement.querySelector(".iface-multiselect") : null;
        if (hidden && ifaceName) {
            hidden.value = ifaceName;
            if (ms) {
                const menu = ms.querySelector(".iface-dropdown-menu");
                const triggerText = ms.querySelector(".iface-trigger-text");
                if (menu) menu.innerHTML = buildTunnelIfaceMenuHtml(ifaceName, isIngress, ip || "");
                if (triggerText) triggerText.innerHTML = buildTunnelIfaceTriggerHtml(ifaceName, isIngress);
            }
        }
        refreshDsrFlowPreview(box);
        refreshInboundPortConflictAlert();
    };
    window.applySuggestedDsrPort = function (btn, port) {
        if (!btn || !port) return;
        const box = btn.closest(".priority-box");
        if (!box) return;
        const portInput = box.querySelector(".dest-port");
        if (portInput) {
            portInput.value = String(port);
            portInput.dataset.autoSynced = "false";
            portInput.dispatchEvent(new Event("input", { bubbles: true }));
            portInput.dispatchEvent(new Event("change", { bubbles: true }));
            portInput.focus();
        }
        refreshDsrFlowPreview(box);
        refreshInboundPortConflictAlert();
    };
}

export function renderDestinationRow(dest, index, totalCount) {
    const prio = index + 1;
    const isPrimary = prio === 1;
    const inboundSpec = getCurrentInboundSpec();
    const isRangeRule = Boolean(inboundSpec && inboundSpec.rangeStr);
    const rawType = (isRangeRule && !isNftablesType(dest.type))
        ? "nftables"
        : (dest.type || (isPrimary ? "haproxy" : "nftables"));
    const effProto = getCurrentProtocol();
    const type = isProtocolCompatibleType(rawType, effProto) ? rawType : "nftables";
    const target = dest.target || "";
    const port = dest.port_range || (dest.port !== undefined && dest.port !== null ? dest.port : "");
    const comment = dest.comment || "";
    const canRemove = totalCount > 1;

    const div = document.createElement("div");
    div.className = `priority-box priority-${prio}`;
    div.dataset.index = index;
    div.draggable = true;
    div.ondragstart = (e) => handleModalPrioDragStart(e, index);
    div.ondragover = (e) => handleModalPrioDragOver(e, index);
    div.ondragleave = (e) => handleModalPrioDragLeave(e);
    div.ondrop = (e) => handleModalPrioDrop(e, index);
    div.ondragend = (e) => handleModalPrioDragEnd(e);

    const targetPlaceholder = type === "haproxy"
        ? "2001:db8:cafe::1 (IPv6 only)"
        : (type === "nftables_dsr_relay"
            ? "198.51.100.10 (Exit Server IP)"
            : (type === "nftables_dsr_synack"
                ? "10.250.50.1 (Outside Tunnel IP)"
                : (type === "nftables_dsr_direct"
                    ? "10.250.50.1 (Local Tunnel IP)"
                    : (isNftablesType(type) ? "10.88.1.2 (IPv4) or 2001:db8::2 (IPv6)" : "192.0.2.1 or 2001:db8::1"))));
    const isDsrSynack = (type === "nftables_dsr_synack");
    const isDsrDirect = (type === "nftables_dsr_direct");
    const isDsrRelay = (type === "nftables_dsr_relay");
    const showOutIface = (type === "nftables" || type === "nftables_dsr" || isDsrSynack);
    const showDsrRow = (type === "nftables_dsr" || isDsrRelay || isDsrSynack || isDsrDirect);
    const showIngressIface = (isDsrRelay || isDsrDirect);
    const spoofRequired = (isDsrRelay || isDsrDirect);
    const lbSupported = isLbSupportedType(type);
    const lbEnabled = lbSupported && Boolean(dest.lb_enabled);
    const lbMode = normalizeLbModeForType(type, dest.lb_mode || "ip_hash");
    const defaultMemberPort = port || (inboundSpec ? (inboundSpec.rangeStr || inboundSpec.start) : "");
    const lbMembers = (Array.isArray(dest.lb_targets) && dest.lb_targets.length >= 2)
        ? dest.lb_targets
        : [
            { target: target, port: defaultMemberPort, weight: 1, tunnel_iface: dest.tunnel_iface || "", comment: "", enabled: true },
            { target: "", port: defaultMemberPort, weight: 1, tunnel_iface: dest.tunnel_iface || "", comment: "", enabled: true }
        ];
    const lbMembersHtml = lbMembers.map((m, mIdx) => buildLbMemberRowHtml(m, mIdx, type, isRangeRule, lbMembers.length)).join("");
    const spoofLabelText = spoofRequired
        ? t("modal.spoof_ip", {}, "Iran / Spoof IP")
        : (isDsrSynack ? t("modal.spoof_ip_iran_opt", {}, "Iran Public IP (Optional)") : t("modal.spoof_ip_opt", {}, "Ingress IP (Optional)"));
    const targetLabelText = isDsrSynack
        ? t("modal.target_outside_tunnel", {}, "Outside Tunnel IP")
        : (isDsrDirect ? t("modal.target_local_tunnel", {}, "Local Tunnel IP") : t("modal.dest_target", {}, "Target Host"));
    const portLabelText = isDsrSynack
        ? t("modal.port_tunnel_relay", {}, "Tunnel Relay Port")
        : (isDsrDirect ? t("modal.port_tunnel_listen", {}, "Tunnel Listen Port") : t("modal.dest_port", {}, "Port"));
    const inboundStart = (inboundSpec && !inboundSpec.rangeStr && inboundSpec.start) ? String(inboundSpec.start) : "";
    const dsrHintPort = (isDsrSynack || isDsrDirect) ? suggestFreeDsrPort(type, target, inboundStart || 24443) : 24443;
    const portPlaceholder = isRangeRule
        ? escapeHtml(t("modal.dest_port_range_placeholder", {}, "Same range or single port"))
        : ((isDsrSynack || isDsrDirect) ? String(dsrHintPort) : (inboundStart || "Default"));
    const exitPortPlaceholder = inboundStart || "Default";
    const hasSavedExitPort = (dest.exit_port !== undefined && dest.exit_port !== null && String(dest.exit_port).trim() !== "");
    const exitPortVal = hasSavedExitPort ? String(dest.exit_port) : inboundStart;
    const exitPortAutoSynced = !hasSavedExitPort;
    const tunnelMenuHtml = buildTargetIpMenuHtml(type, target);
    const hasTunnelCombo = Boolean(tunnelMenuHtml);
    const exitMenuHtml = buildTargetIpMenuHtml(type, dest.exit_target || "", { mode: "exit", comboKind: "exit" });
    const hasExitCombo = Boolean(exitMenuHtml);
    const spoofMenuHtml = buildServerIpMenuHtml(dest.spoof_ip || "", !spoofRequired, "spoof");
    const hasSpoofCombo = Boolean(spoofMenuHtml);
    const snatMenuHtml = buildServerIpMenuHtml(dest.snat_ip || "", true, "snat");
    const hasSnatCombo = Boolean(snatMenuHtml);
    const chevronSvg = `<svg class="iface-chevron" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><polyline points="6 9 12 15 18 9"/></svg>`;

    div.innerHTML = `
        <div class="priority-header">
            <div class="prio-title-group">
                <span class="drag-handle" title="${escapeHtml(t('modal.drag_hint'))}">
                    <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><circle cx="9" cy="6" r="1.5"/><circle cx="15" cy="6" r="1.5"/><circle cx="9" cy="12" r="1.5"/><circle cx="15" cy="12" r="1.5"/><circle cx="9" cy="18" r="1.5"/><circle cx="15" cy="18" r="1.5"/></svg>
                </span>
                <span class="prio-tag ${getPrioTagClass(prio)}">#${prio}</span>
                <span class="prio-sub">${isPrimary ? escapeHtml(t("modal.primary_path")) : escapeHtml(t("modal.backup_path"))}</span>
            </div>
            <div class="prio-header-actions">
                <div class="dest-lb-toggle-bar" style="display:${lbSupported ? "flex" : "none"};">
                    <label class="dest-lb-switch-label">
                        <span class="dest-switch-control">
                            <input type="checkbox" class="dest-lb-enabled" ${lbEnabled ? "checked" : ""}>
                            <span class="dest-switch-slider"></span>
                        </span>
                        <span>${escapeHtml(t("modal.lb_toggle", {}, "Load Balance"))}</span>
                    </label>
                    <span class="xfwd-info-tip" tabindex="0" data-tip="${escapeHtml(t("modal.tip_lb_toggle", {}, "Distribute traffic across multiple backend IPs within this priority."))}" aria-label="Info">
                        <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>
                    </span>
                </div>
                <label class="dest-switch-control" title="Enable or disable this priority path">
                    <input type="checkbox" class="dest-enabled-check" ${dest.enabled !== false ? "checked" : ""}>
                    <span class="dest-switch-slider"></span>
                </label>
                <button type="button" class="btn-prio-move" title="Move Priority Up" ${index === 0 ? "disabled" : ""} onclick="moveDestinationRow(${index}, -1)">
                    <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="18 15 12 9 6 15"/></svg>
                </button>
                <button type="button" class="btn-prio-move" title="Move Priority Down" ${index === totalCount - 1 ? "disabled" : ""} onclick="moveDestinationRow(${index}, 1)">
                    <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="6 9 12 15 18 9"/></svg>
                </button>
                ${canRemove ? `
                <button type="button" class="btn-remove-prio" title="Remove this priority path" onclick="removeDestinationRow(${index})">
                    &times;
                </button>` : ""}
            </div>
        </div>
        <div class="dest-form-row">
            <div class="form-group dest-col-type">
                <label>${escapeHtml(t("modal.dest_type"))}</label>
                <select class="form-control dest-type" onchange="handleDestTypeChange(this)">
                    ${buildDestTypeOptionsHtml(type, isRangeRule, effProto)}
                </select>
            </div>
            <div class="form-group dest-col-target" style="display:${lbEnabled ? "none" : "block"};">
                <label class="dest-target-label">${escapeHtml(targetLabelText)}</label>
                <div class="ip-combo-wrap ${hasTunnelCombo ? "has-combo" : ""}" data-combo-kind="tunnel">
                    <input type="text" class="form-control dest-target" placeholder="${targetPlaceholder}" value="${escapeHtml(target)}" ${lbEnabled ? "" : "required"}>
                    <button type="button" class="ip-combo-toggle" title="${escapeHtml(t("modal.suggested", {}, "Suggested"))}" aria-label="Show tunnel IP suggestions">
                        ${chevronSvg}
                    </button>
                    <div class="iface-dropdown-menu ip-combo-menu">${tunnelMenuHtml}</div>
                </div>
            </div>
            <div class="form-group dest-col-port" style="display:${lbEnabled ? "none" : "block"};">
                <label class="dest-port-label">${escapeHtml(portLabelText)}</label>
                <input type="text" inputmode="numeric" class="form-control dest-port" placeholder="${portPlaceholder}" value="${escapeHtml(port)}">
            </div>
        </div>
        <div class="lb-pool-panel" style="display:${lbEnabled ? "block" : "none"};">
            <div class="lb-pool-header">
                <div class="lb-mode-wrap">
                    <label class="label-with-tip">
                        <span>${escapeHtml(t("modal.lb_mode_label", {}, "Distribution Algorithm"))}</span>
                        <span class="xfwd-info-tip" tabindex="0" data-tip="${escapeHtml(t("modal.tip_lb_mode", {}, "Choose how connections are distributed across healthy servers."))}" aria-label="Info">
                            <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>
                        </span>
                    </label>
                    <select class="form-control lb-mode-select">
                        ${buildLbModeOptionsHtml(type, lbMode)}
                    </select>
                </div>
                <div class="lb-header-tools">
                    <button type="button" class="btn btn-secondary btn-sm btn-lb-equalize">${escapeHtml(t("modal.lb_equalize", {}, "Equalize"))}</button>
                    <span class="lb-count-pill font-mono">${lbMembers.length} / 16</span>
                </div>
            </div>
            <div class="lb-mode-hint">${escapeHtml(getLbModeHintText(lbMode))}</div>
            <div class="lb-split-bar" aria-label="Traffic split preview"></div>
            <div class="lb-family-warning" style="display:none;">
                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>
                <span>${escapeHtml(t("rules.lb_ip_family_warn", {}, "NFTables LB pool cannot mix IPv4 and IPv6 addresses"))}</span>
            </div>
            <div class="lb-targets-list">${lbMembersHtml}</div>
            <div class="lb-pool-footer">
                <button type="button" class="btn btn-secondary btn-sm btn-add-lb-target">
                    <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>
                    <span>${escapeHtml(t("modal.lb_add_target", {}, "Add Backend IP"))}</span>
                </button>
                <span class="lb-pool-note">${escapeHtml(type === "nftables" ? t("modal.lb_nft_family_note", {}, "NFTables requires all pool IPs to be the same family.") : t("modal.lb_nginx_note", {}, "Nginx passively skips failed TCP targets (max_fails=2)."))}</span>
            </div>
        </div>
        <div class="dest-method-guide"></div>
        <div class="dest-meta-row dest-dsr-row" style="display:${showDsrRow ? "grid" : "none"};">
            <div class="form-group flex-1 dest-spoof-ip-group">
                <label class="label-with-tip">
                    <span class="dest-spoof-label">${escapeHtml(spoofLabelText)}</span><span class="dest-spoof-required required" style="display:${spoofRequired ? "inline" : "none"};"> *</span>
                    <span class="xfwd-info-tip" tabindex="0" data-tip="${escapeHtml(t("modal.tip_spoof_ip", {}, "Iran server public IP used as spoofed source on direct download return packets."))}" aria-label="Info">
                        <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>
                    </span>
                </label>
                <div class="ip-combo-wrap ${hasSpoofCombo ? "has-combo" : ""}" data-combo-kind="spoof">
                    <input type="text" class="form-control font-mono dest-spoof-ip" placeholder="${spoofRequired ? "198.51.100.25 (Required)" : "Auto (WAN Interface)"}" value="${escapeHtml(dest.spoof_ip || "")}">
                    <button type="button" class="ip-combo-toggle" title="${escapeHtml(t("modal.suggested", {}, "Suggested"))}" aria-label="Show server IP suggestions">
                        ${chevronSvg}
                    </button>
                    <div class="iface-dropdown-menu ip-combo-menu">${spoofMenuHtml}</div>
                </div>
            </div>
            <div class="form-group flex-1 dest-ingress-iface-group" style="display:${showIngressIface ? "block" : "none"};">
                <label class="label-with-tip">
                    <span>${escapeHtml(t("modal.ingress_iface", {}, "Inbound Tunnel Interface"))}</span><span class="dest-ingress-required required" style="display:${isDsrDirect ? "inline" : "none"};"> *</span>
                    <span class="xfwd-info-tip" tabindex="0" data-tip="${escapeHtml(t("modal.tip_ingress_iface", {}, "Tunnel interface receiving packets from the Iran server (e.g. esp-link, gre15, ipip1)."))}" aria-label="Info">
                        <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>
                    </span>
                </label>
                <input type="hidden" class="dest-ingress-iface" value="${escapeHtml(dest.ingress_iface || "")}">
                <div class="iface-multiselect" data-auto-mode="ingress">
                    <button type="button" class="form-control iface-select-trigger">
                        <span class="iface-trigger-text">${buildTunnelIfaceTriggerHtml(dest.ingress_iface || "", true)}</span>
                        <svg class="iface-chevron" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><polyline points="6 9 12 15 18 9"/></svg>
                    </button>
                    <div class="iface-dropdown-menu">${buildTunnelIfaceMenuHtml(dest.ingress_iface || "", true, target)}</div>
                </div>
            </div>
            <div class="form-group flex-1 dest-snat-ip-group" style="display:${isDsrRelay ? "block" : "none"};">
                <label class="label-with-tip">
                    <span>${escapeHtml(t("modal.snat_ip", {}, "Relay SNAT IP"))}</span>
                    <span class="xfwd-info-tip" tabindex="0" data-tip="${escapeHtml(t("modal.tip_snat_ip", {}, "Optional public WAN IP of this relay server used for SNAT toward exit nodes."))}" aria-label="Info">
                        <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>
                    </span>
                </label>
                <div class="ip-combo-wrap ${hasSnatCombo ? "has-combo" : ""}" data-combo-kind="snat">
                    <input type="text" class="form-control font-mono dest-snat-ip" placeholder="Auto (WAN IP)" value="${escapeHtml(dest.snat_ip || "")}">
                    <button type="button" class="ip-combo-toggle" title="${escapeHtml(t("modal.suggested", {}, "Suggested"))}" aria-label="Show server IP suggestions">
                        ${chevronSvg}
                    </button>
                    <div class="iface-dropdown-menu ip-combo-menu">${snatMenuHtml}</div>
                </div>
            </div>
        </div>
        <div class="dest-exit-relay-box" style="display:${isDsrDirect ? "block" : "none"};">
            <div class="dest-exit-relay-head">
                <label class="label-with-tip">
                    <span>${escapeHtml(t("modal.exit_relay_title", {}, "3rd Exit Server Relay (Optional · 3-Server Mode)"))}</span>
                    <span class="xfwd-info-tip" tabindex="0" data-tip="${escapeHtml(t("modal.tip_exit_relay", {}, "XForwarder will automatically start an isolated HAProxy listener on the Local Tunnel IP:Port and splice traffic onward to this Exit Server."))}" aria-label="Info">
                        <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>
                    </span>
                </label>
                <div class="dest-exit-relay-sub">${escapeHtml(t("modal.exit_relay_sub", {}, "Leave empty if Xray/3x-ui runs on this server. Fill if Xray/3x-ui runs on a 3rd server (e.g. Germany)."))}</div>
            </div>
            <div class="dest-meta-row">
                <div class="form-group flex-1">
                    <label>${escapeHtml(t("modal.exit_target", {}, "Exit Server IP"))}</label>
                    <div class="ip-combo-wrap ${hasExitCombo ? "has-combo" : ""}" data-combo-kind="exit">
                        <input type="text" class="form-control font-mono dest-exit-target" placeholder="203.0.113.50 (e.g. Germany 3x-ui)" value="${escapeHtml(dest.exit_target || "")}">
                        <button type="button" class="ip-combo-toggle" title="${escapeHtml(t("modal.suggested", {}, "Suggested"))}" aria-label="Show IP suggestions">
                            ${chevronSvg}
                        </button>
                        <div class="iface-dropdown-menu ip-combo-menu">${exitMenuHtml}</div>
                    </div>
                </div>
                <div class="form-group dest-exit-port-group">
                    <label>${escapeHtml(t("modal.exit_port", {}, "Exit Port"))}</label>
                    <input type="text" inputmode="numeric" class="form-control font-mono dest-exit-port" placeholder="${escapeHtml(exitPortPlaceholder)}" value="${escapeHtml(exitPortVal)}" data-auto-synced="${exitPortAutoSynced ? "true" : "false"}">
                </div>
                <div class="form-group dest-dsr-exit-engine-group">
                    <label class="label-with-tip">
                        <span>${escapeHtml(t("modal.dsr_exit_engine", {}, "3rd-Hop Engine"))}</span>
                        <span class="xfwd-info-tip" tabindex="0" data-tip="${escapeHtml(t("modal.tip_dsr_exit_engine", {}, "Kernel TC (eBPF) eliminates HAProxy CPU overhead on 3-hop IPv4 Exit nodes without PROXY Protocol v2. Auto-falls back to HAProxy when unavailable."))}" aria-label="Info">
                            <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>
                        </span>
                    </label>
                    <select class="form-control dest-dsr-exit-engine">
                        <option value="inherit" ${(!dest.dsr_exit_engine || dest.dsr_exit_engine === "inherit") ? "selected" : ""}>${escapeHtml(t("modal.dsr_eng_inherit", {}, "Inherit (Global)"))}</option>
                        <option value="haproxy" ${dest.dsr_exit_engine === "haproxy" ? "selected" : ""}>${escapeHtml(t("modal.dsr_eng_haproxy", {}, "HAProxy (Default)"))}</option>
                        <option value="kernel_tc" ${dest.dsr_exit_engine === "kernel_tc" ? "selected" : ""}>${escapeHtml(t("modal.dsr_eng_kernel_tc", {}, "Kernel TC · eBPF (Zero-Copy)"))}</option>
                    </select>
                </div>
            </div>
        </div>
        <div class="dest-dsr-flow-guide" style="display:none;"></div>
        <div class="dest-meta-row">
            <div class="form-group dest-iface-group" style="display:${(showOutIface && !lbEnabled) ? "block" : "none"};">
                <label class="label-with-tip">
                    <span>${escapeHtml(t("modal.tunnel_iface", {}, "Outbound Interface"))}</span>
                    <span class="xfwd-info-tip" tabindex="0" data-tip="${escapeHtml(t("modal.tip_outbound_iface", {}, "Optional (NFTables). Bind probes & routing to a specific tunnel or WAN interface."))}" aria-label="Info">
                        <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>
                    </span>
                </label>
                <input type="hidden" class="dest-tunnel-iface" value="${escapeHtml(dest.tunnel_iface || "")}">
                <div class="iface-multiselect" data-auto-mode="outbound">
                    <button type="button" class="form-control iface-select-trigger">
                        <span class="iface-trigger-text">${buildTunnelIfaceTriggerHtml(dest.tunnel_iface || "", false)}</span>
                        <svg class="iface-chevron" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><polyline points="6 9 12 15 18 9"/></svg>
                    </button>
                    <div class="iface-dropdown-menu">${buildTunnelIfaceMenuHtml(dest.tunnel_iface || "", false, target)}</div>
                </div>
            </div>
            <div class="form-group dest-comment-group">
                <label class="label-with-tip">
                    <span>${escapeHtml(t("modal.comment_label", {}, "Label"))}</span>
                    <span class="xfwd-info-tip" tabindex="0" data-tip="${escapeHtml(t("modal.tip_comment", {}, "Optional note for this path. Example: Foreign Server 1 - IPv6"))}" aria-label="Info">
                        <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>
                    </span>
                </label>
                <input type="text" class="form-control dest-comment" placeholder="${escapeHtml(t("modal.comment_placeholder", {}, "e.g. Foreign Node 1"))}" value="${escapeHtml(comment)}">
            </div>
        </div>
        <div class="dest-extra-row" style="flex-wrap: wrap; gap: 10px;">
            <label class="dest-toggle-label">
                <input type="checkbox" class="dest-proxy-proto" ${dest.proxy_protocol ? "checked" : ""}>
                <span>${escapeHtml(t("modal.send_proxy_v2", {}, "PROXY v2"))}</span>
                <span class="xfwd-info-tip" tabindex="0" data-tip="${escapeHtml(t("modal.tip_proxy_v2", {}, "Send PROXY Protocol v2 header. Enable only if upstream expects it."))}" aria-label="Info">
                    <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>
                </span>
            </label>
            <label class="dest-toggle-label">
                <input type="checkbox" class="dest-is-relay" ${dest.is_relay ? "checked" : ""}>
                <span>${escapeHtml(t("modal.mid_server", {}, "Mid Server"))}</span>
                <span class="xfwd-info-tip" tabindex="0" data-tip="${escapeHtml(t("modal.tip_mid_server", {}, "Partial hop node: anchors on Priority #1 unless #1 fails, has loss, or exceeds 150ms."))}" aria-label="Info">
                    <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>
                </span>
            </label>
            <div class="dest-test-group" style="display:${lbEnabled ? "none" : "inline-flex"};">
                <button type="button" class="btn-test-dest" id="btnTestDest_${index}" onclick="testModalDestination(${index})">
                    <span class="test-pulse-ring"></span>
                    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M22 12h-4l-3 9L9 3l-3 9H2"/></svg>
                    <span>${escapeHtml(t("modal.test_target"))}</span>
                </button>
                <span class="test-dest-result" id="testDestResult_${index}"></span>
            </div>
        </div>
    `;

    const targetInput = div.querySelector(".dest-target");
    if (targetInput && prio > 1) {
        targetInput.addEventListener("input", () => {
            const val = targetInput.value.trim().toLowerCase();
            const relayCheck = div.querySelector(".dest-is-relay");
            if (relayCheck && (val.startsWith("10.") || val.startsWith("172.") || val.startsWith("192.168.") || val.startsWith("fc") || val.startsWith("fd"))) {
                relayCheck.checked = true;
            }
        });
    }

    if (lbEnabled) {
        refreshLbBoxState(div);
    }
    refreshMethodGuide(div);
    refreshDsrFlowPreview(div);

    return div;
}

export function handleDestTypeChange(selectEl) {
    const row = selectEl.closest(".priority-box");
    if (!row) return;
    const targetInput = row.querySelector(".dest-target");
    const targetCol = row.querySelector(".dest-col-target");
    const portCol = row.querySelector(".dest-col-port");
    const ifaceGroup = row.querySelector(".dest-iface-group");
    const dsrRow = row.querySelector(".dest-dsr-row");
    const exitRelayBox = row.querySelector(".dest-exit-relay-box");
    const targetCombo = row.querySelector('.ip-combo-wrap[data-combo-kind="tunnel"]');
    const targetLabel = row.querySelector(".dest-target-label");
    const portLabel = row.querySelector(".dest-port-label");
    const ingressGroup = row.querySelector(".dest-ingress-iface-group");
    const snatGroup = row.querySelector(".dest-snat-ip-group");
    const spoofLabel = row.querySelector(".dest-spoof-label");
    const spoofInput = row.querySelector(".dest-spoof-ip");
    const testGroup = row.querySelector(".dest-test-group");
    const lbBar = row.querySelector(".dest-lb-toggle-bar");
    const lbCheck = row.querySelector(".dest-lb-enabled");
    const lbPanel = row.querySelector(".lb-pool-panel");
    const lbModeSelect = row.querySelector(".lb-mode-select");
    const val = selectEl.value;
    const isDsrSynack = (val === "nftables_dsr_synack");
    const isDsrDirect = (val === "nftables_dsr_direct");
    const isDsrRelay = (val === "nftables_dsr_relay");
    const showOutIface = (val === "nftables" || val === "nftables_dsr" || isDsrSynack);
    const showDsrRow = (val === "nftables_dsr" || isDsrRelay || isDsrSynack || isDsrDirect);
    const showIngressIface = (isDsrRelay || isDsrDirect);
    const spoofRequired = (isDsrRelay || isDsrDirect);
    const lbSupported = isLbSupportedType(val);
    const spoofReqStar = row.querySelector(".dest-spoof-required");
    const ingressReqStar = row.querySelector(".dest-ingress-required");
    const singlePortInput = row.querySelector(".dest-port");

    if (lbBar) {
        lbBar.style.display = lbSupported ? "flex" : "none";
    }
    let lbActive = Boolean(lbSupported && lbCheck && lbCheck.checked);
    if (!lbSupported && lbCheck && lbCheck.checked) {
        // Restore first LB target into single-target input before disabling LB
        const firstT = row.querySelector(".lb-member-target")?.value?.trim() || "";
        const firstP = row.querySelector(".lb-member-port")?.value?.trim() || "";
        if (targetInput && !targetInput.value.trim() && firstT) {
            targetInput.value = firstT;
        }
        const singlePortEl = row.querySelector(".dest-port");
        if (singlePortEl && !singlePortEl.value.trim() && firstP) {
            singlePortEl.value = firstP;
        }
        lbCheck.checked = false;
        lbActive = false;
    }

    if (lbPanel) {
        lbPanel.style.display = lbActive ? "block" : "none";
    }
    if (targetCol) {
        targetCol.style.display = lbActive ? "none" : "block";
    }
    if (portCol) {
        portCol.style.display = lbActive ? "none" : "block";
    }
    if (targetInput) {
        targetInput.required = !lbActive;
    }
    if (testGroup) {
        testGroup.style.display = lbActive ? "none" : "inline-flex";
    }
    if (lbModeSelect) {
        const prevMode = lbModeSelect.value;
        lbModeSelect.innerHTML = buildLbModeOptionsHtml(val, prevMode);
    }
    row.querySelectorAll(".lb-member-iface-group").forEach(grp => {
        grp.style.display = (val === "nftables") ? "block" : "none";
    });

    if (ifaceGroup) {
        ifaceGroup.style.display = (showOutIface && !lbActive) ? "block" : "none";
    }
    if (dsrRow) {
        dsrRow.style.display = showDsrRow ? "grid" : "none";
    }
    if (ingressGroup) {
        ingressGroup.style.display = showIngressIface ? "block" : "none";
    }
    if (snatGroup) {
        snatGroup.style.display = isDsrRelay ? "block" : "none";
    }
    if (exitRelayBox) {
        exitRelayBox.style.display = isDsrDirect ? "block" : "none";
    }
    if (targetLabel) {
        targetLabel.textContent = isDsrSynack
            ? t("modal.target_outside_tunnel", {}, "Outside Tunnel IP")
            : (isDsrDirect ? t("modal.target_local_tunnel", {}, "Local Tunnel IP") : t("modal.dest_target", {}, "Target Host"));
    }
    if (portLabel) {
        portLabel.textContent = isDsrSynack
            ? t("modal.port_tunnel_relay", {}, "Tunnel Relay Port")
            : (isDsrDirect ? t("modal.port_tunnel_listen", {}, "Tunnel Listen Port") : t("modal.dest_port", {}, "Port"));
    }
    if (targetCombo) {
        const menuHtml = buildTargetIpMenuHtml(val, targetInput ? targetInput.value.trim() : "");
        const menuEl = targetCombo.querySelector(".ip-combo-menu");
        if (menuEl) menuEl.innerHTML = menuHtml;
        targetCombo.classList.toggle("has-combo", Boolean(menuHtml));
        targetCombo.classList.remove("open");
    }
    row.querySelectorAll('.ip-combo-wrap[data-combo-kind="lb_target"]').forEach(lbCombo => {
        const lbInp = lbCombo.querySelector("input");
        const menuHtml = buildTargetIpMenuHtml(val, lbInp ? lbInp.value.trim() : "", { mode: "lb", comboKind: "lb_target" });
        const menuEl = lbCombo.querySelector(".ip-combo-menu");
        if (menuEl) menuEl.innerHTML = menuHtml;
        lbCombo.classList.toggle("has-combo", Boolean(menuHtml));
        lbCombo.classList.remove("open");
    });
    const exitCombo = row.querySelector('.ip-combo-wrap[data-combo-kind="exit"]');
    if (exitCombo) {
        const exitInp = exitCombo.querySelector("input");
        const menuHtml = buildTargetIpMenuHtml(val, exitInp ? exitInp.value.trim() : "", { mode: "exit", comboKind: "exit" });
        const menuEl = exitCombo.querySelector(".ip-combo-menu");
        if (menuEl) menuEl.innerHTML = menuHtml;
        exitCombo.classList.toggle("has-combo", Boolean(menuHtml));
        exitCombo.classList.remove("open");
    }
    const spoofCombo = row.querySelector('.ip-combo-wrap[data-combo-kind="spoof"]');
    if (spoofCombo) {
        const menuEl = spoofCombo.querySelector(".ip-combo-menu");
        if (menuEl) menuEl.innerHTML = buildServerIpMenuHtml(spoofInput ? spoofInput.value.trim() : "", !spoofRequired, "spoof");
    }
    if (spoofReqStar) {
        spoofReqStar.style.display = spoofRequired ? "inline" : "none";
    }
    if (ingressReqStar) {
        ingressReqStar.style.display = isDsrDirect ? "inline" : "none";
    }
    if (spoofLabel) {
        spoofLabel.textContent = spoofRequired
            ? t("modal.spoof_ip", {}, "Iran / Spoof IP")
            : (isDsrSynack ? t("modal.spoof_ip_iran_opt", {}, "Iran Public IP (Optional)") : t("modal.spoof_ip_opt", {}, "Ingress IP (Optional)"));
    }
    if (spoofInput) {
        spoofInput.placeholder = spoofRequired ? "198.51.100.25 (Required)" : "Auto (WAN Interface)";
        spoofInput.required = spoofRequired;
    }
    if (singlePortInput) {
        const inboundSpec = getCurrentInboundSpec();
        const isRangeRule = Boolean(inboundSpec && inboundSpec.rangeStr);
        const inSingleStr = (!isRangeRule && inboundSpec && inboundSpec.start) ? String(inboundSpec.start) : "";
        const curTarget = targetInput ? targetInput.value.trim() : "";
        const suggestedDsrPort = (isDsrSynack || isDsrDirect) ? suggestFreeDsrPort(val, curTarget, inSingleStr || 24443) : 24443;
        singlePortInput.placeholder = isRangeRule
            ? t("modal.dest_port_range_placeholder", {}, "Same range or single port")
            : ((isDsrSynack || isDsrDirect) ? String(suggestedDsrPort) : (inSingleStr || "Default"));
        if ((isDsrSynack || isDsrDirect) && inSingleStr && !singlePortInput.value.trim() && singlePortInput.dataset.autoSynced !== "false") {
            singlePortInput.value = String(suggestedDsrPort);
            singlePortInput.dataset.autoSynced = (String(suggestedDsrPort) === inSingleStr) ? "true" : "false";
        }
    }
    const exitPortInput = row.querySelector(".dest-exit-port");
    if (exitPortInput) {
        const inboundSpec = getCurrentInboundSpec();
        const inExitStr = (inboundSpec && !inboundSpec.rangeStr && inboundSpec.start) ? String(inboundSpec.start) : "";
        exitPortInput.placeholder = inExitStr || "Default";
        if (isDsrDirect && inExitStr && !exitPortInput.value.trim() && exitPortInput.dataset.autoSynced !== "false") {
            exitPortInput.value = inExitStr;
            exitPortInput.dataset.autoSynced = "true";
        }
    }
    if (isDsrSynack || isDsrDirect) {
        const protoEl = document.getElementById("formProto");
        if (protoEl && protoEl.value === "udp") {
            protoEl.value = "both";
        }
    }
    if (lbActive) {
        refreshLbBoxState(row);
    }
    refreshMethodGuide(row);
    if (!targetInput) {
        refreshDsrFlowPreview(row);
        return;
    }
    if (val === "haproxy") {
        targetInput.placeholder = "2001:db8:cafe::1 (IPv6 only)";
    } else if (val === "nftables_dsr_relay") {
        targetInput.placeholder = "198.51.100.10 (Exit Server IP)";
    } else if (val === "nftables_dsr_synack") {
        targetInput.placeholder = "10.250.50.1 (Outside Tunnel IP)";
    } else if (val === "nftables_dsr_direct") {
        targetInput.placeholder = "10.250.50.1 (Local Tunnel IP)";
    } else if (isNftablesType(val)) {
        targetInput.placeholder = "10.88.1.2 (IPv4) or 2001:db8::2 (IPv6)";
    } else {
        targetInput.placeholder = "192.0.2.1 or 2001:db8::1";
    }
    refreshDsrFlowPreview(row);
    refreshInboundPortConflictAlert();
}

export function syncDestinationsFromDom() {
    const container = document.getElementById("destinationsContainer");
    if (!container) return;
    const boxes = container.querySelectorAll(".priority-box");
    const updated = [];
    boxes.forEach((box, i) => {
        const typeEl = box.querySelector(".dest-type");
        const targetEl = box.querySelector(".dest-target");
        const portEl = box.querySelector(".dest-port");
        const ifaceEl = box.querySelector(".dest-tunnel-iface");
        const ingressIfaceEl = box.querySelector(".dest-ingress-iface");
        const spoofIpEl = box.querySelector(".dest-spoof-ip");
        const snatIpEl = box.querySelector(".dest-snat-ip");
        const commentEl = box.querySelector(".dest-comment");
        const proxyProtoEl = box.querySelector(".dest-proxy-proto");
        const relayEl = box.querySelector(".dest-is-relay");
        const enabledEl = box.querySelector(".dest-enabled-check");
        const lbCheckEl = box.querySelector(".dest-lb-enabled");
        const lbModeEl = box.querySelector(".lb-mode-select");

        const rawDPort = portEl ? portEl.value.trim() : "";
        const parsedDPort = rawDPort ? parsePortSpec(rawDPort) : null;
        const dType = typeEl ? typeEl.value : "haproxy";
        const rawIface = ifaceEl ? ifaceEl.value.trim() : "";
        const rawIngressIface = ingressIfaceEl ? ingressIfaceEl.value.trim() : "";
        const rawSpoofIp = spoofIpEl ? spoofIpEl.value.trim() : "";
        const rawSnatIp = snatIpEl ? snatIpEl.value.trim() : "";
        const exitTargetEl = box.querySelector(".dest-exit-target");
        const exitPortEl = box.querySelector(".dest-exit-port");
        const rawExitTarget = exitTargetEl ? exitTargetEl.value.trim() : "";
        const rawExitPort = exitPortEl ? exitPortEl.value.trim() : "";
        const lbEnabled = Boolean(isLbSupportedType(dType) && lbCheckEl && lbCheckEl.checked);

        const destObj = {
            priority: i + 1,
            type: dType,
            target: targetEl ? targetEl.value.trim() : "",
            port: parsedDPort ? parsedDPort.start : null,
            comment: commentEl ? commentEl.value.trim() : "",
            proxy_protocol: proxyProtoEl ? proxyProtoEl.checked : false,
            is_relay: relayEl ? relayEl.checked : false,
            enabled: enabledEl ? enabledEl.checked : true
        };
        if ((dType === "nftables" || dType === "nftables_dsr" || dType === "nftables_dsr_synack") && rawIface) {
            destObj.tunnel_iface = rawIface;
        }
        if ((dType === "nftables_dsr" || dType === "nftables_dsr_relay" || dType === "nftables_dsr_synack" || dType === "nftables_dsr_direct") && rawSpoofIp) {
            destObj.spoof_ip = rawSpoofIp;
        }
        if (dType === "nftables_dsr_relay" || dType === "nftables_dsr_direct") {
            if (rawIngressIface) destObj.ingress_iface = rawIngressIface;
            if (dType === "nftables_dsr_relay" && rawSnatIp) destObj.snat_ip = rawSnatIp;
        }
        if (dType === "nftables_dsr_direct" && rawExitTarget) {
            destObj.exit_target = rawExitTarget;
            if (rawExitPort) {
                const parsedExitP = parsePortSpec(rawExitPort);
                if (parsedExitP && !parsedExitP.rangeStr) {
                    destObj.exit_port = parsedExitP.start;
                } else {
                    destObj._invalidExitPortInput = rawExitPort;
                }
            }
            const dsrEngEl = box.querySelector(".dest-dsr-exit-engine");
            if (dsrEngEl && dsrEngEl.value) {
                destObj.dsr_exit_engine = dsrEngEl.value;
            }
        }
        if (parsedDPort && parsedDPort.rangeStr) {
            destObj.port_range = parsedDPort.rangeStr;
        } else if (rawDPort && !parsedDPort) {
            destObj._invalidPortInput = rawDPort;
        }

        if (lbEnabled) {
            const members = [];
            box.querySelectorAll(".lb-targets-list .lb-target-row").forEach(mRow => {
                const mTarget = mRow.querySelector(".lb-member-target")?.value.trim() || "";
                const rawMPort = mRow.querySelector(".lb-member-port")?.value.trim() || "";
                const parsedMPort = rawMPort ? parsePortSpec(rawMPort) : null;
                const rawW = parseInt(mRow.querySelector(".lb-member-weight")?.value || "1", 10);
                const mWeight = isNaN(rawW) ? 1 : Math.max(1, Math.min(100, rawW));
                const mIface = mRow.querySelector(".lb-member-iface")?.value.trim() || "";
                const mComment = mRow.querySelector(".lb-member-comment")?.value.trim() || "";
                const mEnabled = mRow.querySelector(".lb-member-enabled")?.checked !== false;
                const mObj = {
                    target: mTarget,
                    port: parsedMPort ? parsedMPort.start : null,
                    weight: mWeight,
                    comment: mComment,
                    enabled: mEnabled
                };
                if (dType === "nftables" && mIface) {
                    mObj.tunnel_iface = mIface;
                }
                if (parsedMPort && parsedMPort.rangeStr) {
                    mObj.port_range = parsedMPort.rangeStr;
                } else if (rawMPort && !parsedMPort) {
                    mObj._invalidPortInput = rawMPort;
                }
                members.push(mObj);
            });
            destObj.lb_enabled = true;
            destObj.lb_mode = normalizeLbModeForType(dType, lbModeEl ? lbModeEl.value : "ip_hash");
            destObj.lb_targets = members;
            const firstEn = members.find(m => m.enabled && m.target) || members[0];
            if (firstEn) {
                if (firstEn.target) destObj.target = firstEn.target;
                if (firstEn.port !== null) destObj.port = firstEn.port;
                if (firstEn.port_range) destObj.port_range = firstEn.port_range;
                if (firstEn.tunnel_iface) destObj.tunnel_iface = firstEn.tunnel_iface;
            }
        }
        updated.push(destObj);
    });
    currentModalDestinations = updated;
}

export function moveDestinationRow(index, delta) {
    syncDestinationsFromDom();
    const newIndex = index + delta;
    if (newIndex < 0 || newIndex >= currentModalDestinations.length) return;
    const moved = currentModalDestinations.splice(index, 1)[0];
    currentModalDestinations.splice(newIndex, 0, moved);
    currentModalDestinations.forEach((d, i) => d.priority = i + 1);
    renderDestinationsList();
}

export function removeDestinationRow(index) {
    syncDestinationsFromDom();
    if (currentModalDestinations.length <= 1) return;
    currentModalDestinations.splice(index, 1);
    currentModalDestinations.forEach((d, i) => d.priority = i + 1);
    renderDestinationsList();
    refreshInboundPortConflictAlert();
}

export function handleModalPrioDragStart(e, index) {
    if (e.target.closest("input, select, textarea, button, .btn-prio-move, .btn-remove-prio, .iface-tag-chip")) {
        e.preventDefault();
        return;
    }
    syncDestinationsFromDom();
    draggedModalPrioIndex = index;
    e.dataTransfer.effectAllowed = "move";
    try {
        e.dataTransfer.setData("text/plain", String(index));
    } catch (_) {}
    const box = e.currentTarget;
    setTimeout(() => {
        if (box) box.classList.add("is-dragging");
    }, 0);
}

export function handleModalPrioDragOver(e, index) {
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    if (draggedModalPrioIndex === null || draggedModalPrioIndex === index) return;
    const box = e.currentTarget;
    if (box && !box.classList.contains("drag-over")) {
        box.classList.add("drag-over");
    }
}

export function handleModalPrioDragLeave(e) {
    const box = e.currentTarget;
    if (box && !box.contains(e.relatedTarget)) {
        box.classList.remove("drag-over");
    }
}

export function handleModalPrioDragEnd(e) {
    document.querySelectorAll(".priority-box").forEach(el => {
        el.classList.remove("is-dragging");
        el.classList.remove("drag-over");
    });
    draggedModalPrioIndex = null;
}

export function handleModalPrioDrop(e, toIndex) {
    e.preventDefault();
    e.stopPropagation();
    document.querySelectorAll(".priority-box").forEach(el => {
        el.classList.remove("is-dragging");
        el.classList.remove("drag-over");
    });
    if (draggedModalPrioIndex === null || draggedModalPrioIndex === toIndex) return;
    syncDestinationsFromDom();
    const fromIndex = draggedModalPrioIndex;
    draggedModalPrioIndex = null;
    if (fromIndex < 0 || fromIndex >= currentModalDestinations.length || toIndex < 0 || toIndex >= currentModalDestinations.length) return;
    const moved = currentModalDestinations.splice(fromIndex, 1)[0];
    currentModalDestinations.splice(toIndex, 0, moved);
    currentModalDestinations.forEach((d, i) => d.priority = i + 1);
    renderDestinationsList();
}

export async function testModalDestination(index) {
    syncDestinationsFromDom();
    const dest = currentModalDestinations[index];
    if (!dest) return;
    const isDirectWithExit = (dest.type === "nftables_dsr_direct" && Boolean(dest.exit_target && dest.exit_target.trim()));
    const target = isDirectWithExit
        ? dest.exit_target.trim().replace(/^\[|\]$/g, '')
        : (dest.target || "").trim().replace(/^\[|\]$/g, '');
    const listenRaw = document.getElementById("formPort") ? document.getElementById("formPort").value.trim() : "";
    const portParsed = parsePortSpec(isDirectWithExit ? (dest.exit_port || listenRaw) : (dest.port_range || dest.port || listenRaw));
    const port = portParsed ? portParsed.start : null;
    const resEl = document.getElementById(`testDestResult_${index}`);
    const btnEl = document.getElementById(`btnTestDest_${index}`);
    const setResultPill = (kind, htmlText, titleText = "") => {
        if (!resEl) return;
        const titleAttr = titleText ? ` title="${escapeHtml(titleText)}"` : "";
        resEl.innerHTML = `<span class="test-pill is-${kind}"${titleAttr}><span class="test-pill-dot"></span><span>${htmlText}</span></span>`;
    };

    if (!target) {
        showToast("Please enter a destination target IP or host", "warn");
        setResultPill("warn", escapeHtml(t("status.enter_target", {}, "Enter target IP")));
        return;
    }
    if ((dest.type || "haproxy") === "haproxy" && !target.includes(':')) {
        showToast("HAProxy destination target must be a valid IPv6 address", "warn");
        setResultPill("warn", escapeHtml(t("status.ipv6_required", {}, "IPv6 required")));
        return;
    }
    if (!port) {
        showToast("Please specify a port to test", "warn");
        setResultPill("warn", escapeHtml(t("status.enter_port", {}, "Enter port")));
        return;
    }

    if (btnEl) {
        btnEl.disabled = true;
        btnEl.classList.add("is-probing");
    }
    setResultPill("probing", escapeHtml(t("status.probing", {}, "Probing...")));

    try {
        const res = await fetch(`${API_BASE}/test-target`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                target: target,
                port: parseInt(port),
                type: dest.type || "haproxy",
                tunnel_iface: dest.tunnel_iface || "",
                ingress_iface: dest.ingress_iface || "",
                protocol: document.getElementById("formProto") ? document.getElementById("formProto").value : "both",
                packets: 10
            })
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.ok) {
            const loss = data.packet_loss !== undefined ? data.packet_loss : (data.healthy ? 0 : 100);
            if (data.healthy) {
                const latStr = (data.latency_ms !== null && data.latency_ms !== undefined && data.latency_ms > 0) ? ` · ${data.latency_ms}ms · ${loss}%` : ` · ${loss}% loss`;
                setResultPill("ok", `${escapeHtml(t("status.reachable", {}, "Reachable"))}${latStr}`);
                showToast(`Destination [${target}]:${port} reachable${latStr}`);
            } else {
                const reason = data.reason ? `: ${data.reason}` : "";
                setResultPill("fail", `${escapeHtml(t("status.unreachable", {}, "Unreachable"))} (${loss}%)`, data.reason || "");
                showToast(`Destination [${target}]:${port} failed health probe${reason}`, "error");
            }
            setTimeout(() => window.dispatchEvent(new CustomEvent("xfwd:refresh-status")), 350);
        } else {
            const errMsg = data.error || "Connection test failed";
            setResultPill("fail", escapeHtml(errMsg));
            showToast(`Target test error: ${errMsg}`, "error");
        }
    } catch (err) {
        setResultPill("fail", escapeHtml(t("status.network_error", {}, "Network Error")));
        showToast("Error executing target probe: " + err.message, "error");
    } finally {
        if (btnEl) {
            btnEl.disabled = false;
            btnEl.classList.remove("is-probing");
        }
    }
}

export function initRuleModal(fetchStatusCallback) {
    const btnOpenAddModal = document.getElementById("btnOpenAddModal") || document.getElementById("btnOpenAddRuleModal");
    const btnCloseModal = document.getElementById("btnCloseModal") || document.getElementById("btnCloseRuleModal");
    const btnCancelModal = document.getElementById("btnCancelModal") || document.getElementById("btnCancelRuleModal");
    const btnAddDestination = document.getElementById("btnAddDestination");
    const ruleForm = document.getElementById("ruleForm");

    if (btnOpenAddModal) btnOpenAddModal.addEventListener("click", openAddRuleModal);
    if (btnCloseModal) btnCloseModal.addEventListener("click", closeRuleModal);
    if (btnCancelModal) btnCancelModal.addEventListener("click", closeRuleModal);

    if (btnAddDestination) {
        btnAddDestination.addEventListener("click", () => {
            syncDestinationsFromDom();
            const inboundSpec = getCurrentInboundSpec();
            const isRange = Boolean(inboundSpec && inboundSpec.rangeStr);
            const defaultPort = inboundSpec ? (inboundSpec.rangeStr || inboundSpec.start) : "";
            const nextPrio = currentModalDestinations.length + 1;
            const nextType = isRange ? "nftables" : (nextPrio === 1 ? "haproxy" : "nftables");
            const newDest = {
                priority: nextPrio,
                type: nextType,
                target: "",
                port: defaultPort,
                comment: "",
                proxy_protocol: false,
                is_relay: false,
                enabled: true
            };
            if (isRange) newDest.port_range = inboundSpec.rangeStr;
            currentModalDestinations.push(newDest);
            renderDestinationsList();
            refreshInboundPortConflictAlert();
        });
    }

    const formPortInput = document.getElementById("formPort");
    const formExclInput = document.getElementById("formExcludedPorts");
    const exclTagBox = document.getElementById("exclTagInputBox");
    const exclTagText = document.getElementById("exclTagText");
    const exclTagChips = document.getElementById("exclTagChips");
    const destContainer = document.getElementById("destinationsContainer");

    if (destContainer) {
        destContainer.addEventListener("click", async (ev) => {
            const addLbBtn = ev.target.closest(".btn-add-lb-target");
            if (addLbBtn) {
                ev.stopPropagation();
                const box = addLbBtn.closest(".priority-box");
                const listEl = box?.querySelector(".lb-targets-list");
                if (!box || !listEl) return;
                const curRows = listEl.querySelectorAll(".lb-target-row");
                if (curRows.length >= 16) return;
                const dType = (box.querySelector(".dest-type")?.value || "nftables").toLowerCase();
                const inboundSpec = getCurrentInboundSpec();
                const isRangeRule = Boolean(inboundSpec && inboundSpec.rangeStr);
                const defPort = inboundSpec ? (inboundSpec.rangeStr || inboundSpec.start) : "";
                const tmp = document.createElement("div");
                tmp.innerHTML = buildLbMemberRowHtml(
                    { target: "", port: defPort, weight: 1, tunnel_iface: "", comment: "", enabled: true },
                    curRows.length,
                    dType,
                    isRangeRule,
                    curRows.length + 1
                );
                if (tmp.firstElementChild) {
                    listEl.appendChild(tmp.firstElementChild);
                    refreshLbBoxState(box);
                }
                return;
            }

            const rmLbBtn = ev.target.closest(".btn-remove-lb-member");
            if (rmLbBtn) {
                ev.stopPropagation();
                const box = rmLbBtn.closest(".priority-box");
                const listEl = box?.querySelector(".lb-targets-list");
                const mRow = rmLbBtn.closest(".lb-target-row");
                if (!box || !listEl || !mRow) return;
                if (listEl.querySelectorAll(".lb-target-row").length <= 2) return;
                mRow.remove();
                refreshLbBoxState(box);
                return;
            }

            const eqBtn = ev.target.closest(".btn-lb-equalize");
            if (eqBtn) {
                ev.stopPropagation();
                const box = eqBtn.closest(".priority-box");
                if (!box) return;
                box.querySelectorAll(".lb-member-weight").forEach(inp => { inp.value = "1"; });
                refreshLbBoxState(box);
                return;
            }

            const testMemberBtn = ev.target.closest(".btn-test-lb-member");
            if (testMemberBtn) {
                ev.stopPropagation();
                const box = testMemberBtn.closest(".priority-box");
                const mRow = testMemberBtn.closest(".lb-target-row");
                if (!box || !mRow) return;
                const dType = (box.querySelector(".dest-type")?.value || "nftables").toLowerCase();
                const target = (mRow.querySelector(".lb-member-target")?.value || "").trim().replace(/^\[|\]$/g, "");
                const rawMPort = (mRow.querySelector(".lb-member-port")?.value || "").trim();
                const listenRaw = document.getElementById("formPort")?.value.trim() || "";
                const parsedP = parsePortSpec(rawMPort || listenRaw);
                const port = parsedP ? parsedP.start : null;
                const mIface = (mRow.querySelector(".lb-member-iface")?.value || "").trim();
                const resEl = mRow.querySelector(".lb-member-test-result");
                const setRes = (kind, txt, title = "") => {
                    if (!resEl) return;
                    const tAttr = title ? ` title="${escapeHtml(title)}"` : "";
                    resEl.innerHTML = `<span class="test-pill is-${kind}"${tAttr}><span class="test-pill-dot"></span><span>${txt}</span></span>`;
                };
                if (!target) {
                    setRes("warn", escapeHtml(t("status.enter_target", {}, "Enter IP")));
                    return;
                }
                if (!port) {
                    setRes("warn", escapeHtml(t("status.enter_port", {}, "Enter port")));
                    return;
                }
                testMemberBtn.disabled = true;
                testMemberBtn.classList.add("is-probing");
                setRes("probing", escapeHtml(t("status.probing", {}, "Probing...")));
                try {
                    const res = await fetch(`${API_BASE}/test-target`, {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({
                            target,
                            port: parseInt(port, 10),
                            type: dType,
                            tunnel_iface: mIface,
                            protocol: document.getElementById("formProto")?.value || "both",
                            packets: 10
                        })
                    });
                    const data = await res.json().catch(() => ({}));
                    if (res.ok && data.ok) {
                        const loss = data.packet_loss !== undefined ? data.packet_loss : (data.healthy ? 0 : 100);
                        if (data.healthy) {
                            const lat = (data.latency_ms !== null && data.latency_ms !== undefined && data.latency_ms > 0) ? `${data.latency_ms}ms · ${loss}%` : `${loss}%`;
                            setRes("ok", escapeHtml(lat));
                        } else {
                            setRes("fail", `${escapeHtml(t("status.down", {}, "DOWN"))} (${loss}%)`, data.reason || "");
                        }
                        setTimeout(() => window.dispatchEvent(new CustomEvent("xfwd:refresh-status")), 350);
                    } else {
                        setRes("fail", escapeHtml(data.error || "Error"));
                    }
                } catch (_) {
                    setRes("fail", escapeHtml(t("status.network_error", {}, "Error")));
                } finally {
                    testMemberBtn.disabled = false;
                    testMemberBtn.classList.remove("is-probing");
                }
                return;
            }

            const openIpComboWrap = (wrap) => {
                if (!wrap || !wrap.classList.contains("has-combo")) return;
                document.querySelectorAll(".iface-multiselect.open, .ip-combo-wrap.open").forEach(el => {
                    if (el !== wrap) el.classList.remove("open");
                });
                const box = wrap.closest(".priority-box");
                const kind = wrap.dataset.comboKind || "";
                const menu = wrap.querySelector(".ip-combo-menu");
                const inputEl = wrap.querySelector("input");
                const curVal = inputEl ? inputEl.value.trim() : "";
                if (menu) {
                    if (kind === "tunnel") {
                        const dType = box?.querySelector(".dest-type")?.value || "";
                        menu.innerHTML = buildTargetIpMenuHtml(dType, curVal);
                    } else if (kind === "lb_target") {
                        const dType = box?.querySelector(".dest-type")?.value || "nftables";
                        menu.innerHTML = buildTargetIpMenuHtml(dType, curVal, { mode: "lb", comboKind: "lb_target" });
                    } else if (kind === "exit") {
                        const dType = box?.querySelector(".dest-type")?.value || "nftables_dsr_direct";
                        menu.innerHTML = buildTargetIpMenuHtml(dType, curVal, { mode: "exit", comboKind: "exit" });
                    } else if (kind === "spoof") {
                        const dType = box?.querySelector(".dest-type")?.value || "";
                        const req = (dType === "nftables_dsr_relay" || dType === "nftables_dsr_direct");
                        menu.innerHTML = buildServerIpMenuHtml(curVal, !req, "spoof");
                    } else if (kind === "snat") {
                        menu.innerHTML = buildServerIpMenuHtml(curVal, true, "snat");
                    }
                }
                wrap.classList.add("open");
            };

            const comboInput = ev.target.closest(".ip-combo-wrap.has-combo > input");
            if (comboInput) {
                ev.stopPropagation();
                openIpComboWrap(comboInput.closest(".ip-combo-wrap"));
                return;
            }

            const comboToggle = ev.target.closest(".ip-combo-toggle");
            if (comboToggle) {
                ev.stopPropagation();
                const wrap = comboToggle.closest(".ip-combo-wrap");
                if (!wrap) return;
                if (wrap.classList.contains("open")) {
                    wrap.classList.remove("open");
                } else {
                    openIpComboWrap(wrap);
                }
                return;
            }

            const comboOpt = ev.target.closest(".ip-combo-option");
            if (comboOpt) {
                ev.stopPropagation();
                const wrap = comboOpt.closest(".ip-combo-wrap");
                const box = comboOpt.closest(".priority-box");
                if (!wrap) return;
                const kind = comboOpt.dataset.comboKind || wrap.dataset.comboKind || "";
                const ip = comboOpt.dataset.ip || "";
                const ifaceName = comboOpt.dataset.iface || "";
                const inputEl = wrap.querySelector("input");
                if (inputEl) {
                    inputEl.value = ip;
                    inputEl.dispatchEvent(new Event("input", { bubbles: true }));
                    inputEl.dispatchEvent(new Event("change", { bubbles: true }));
                }
                if (kind === "tunnel" && box && ifaceName) {
                    const dType = box.querySelector(".dest-type")?.value || "";
                    const isIngress = (dType === "nftables_dsr_direct");
                    const ifaceClass = isIngress ? ".dest-ingress-iface" : ".dest-tunnel-iface";
                    const hidden = box.querySelector(ifaceClass);
                    const ms = hidden ? hidden.parentElement.querySelector(".iface-multiselect") : null;
                    if (hidden) {
                        hidden.value = ifaceName;
                        if (ms) {
                            const msMenu = ms.querySelector(".iface-dropdown-menu");
                            const triggerText = ms.querySelector(".iface-trigger-text");
                            if (msMenu) msMenu.innerHTML = buildTunnelIfaceMenuHtml(ifaceName, isIngress, ip);
                            if (triggerText) triggerText.innerHTML = buildTunnelIfaceTriggerHtml(ifaceName, isIngress);
                        }
                    }
                } else if (kind === "lb_target" && box && ifaceName) {
                    const dType = box.querySelector(".dest-type")?.value || "";
                    const lbRow = wrap.closest(".lb-target-row");
                    if (dType === "nftables" && lbRow) {
                        const hidden = lbRow.querySelector(".lb-member-iface");
                        const ms = hidden ? hidden.parentElement.querySelector(".iface-multiselect") : null;
                        if (hidden) {
                            hidden.value = ifaceName;
                            if (ms) {
                                const msMenu = ms.querySelector(".iface-dropdown-menu");
                                const triggerText = ms.querySelector(".iface-trigger-text");
                                if (msMenu) msMenu.innerHTML = buildTunnelIfaceMenuHtml(ifaceName, false, ip);
                                if (triggerText) triggerText.innerHTML = buildTunnelIfaceTriggerHtml(ifaceName, false);
                            }
                        }
                    }
                }
                wrap.classList.remove("open");
                if (box) refreshDsrFlowPreview(box);
                return;
            }

            const trigger = ev.target.closest(".iface-select-trigger");
            if (trigger) {
                ev.stopPropagation();
                const ms = trigger.closest(".iface-multiselect");
                if (!ms) return;
                const wasOpen = ms.classList.contains("open");
                document.querySelectorAll(".iface-multiselect.open, .ip-combo-wrap.open").forEach(el => el.classList.remove("open"));
                if (!wasOpen) {
                    const mRow = ms.closest(".lb-target-row");
                    const box = ms.closest(".priority-box");
                    const targetVal = mRow
                        ? (mRow.querySelector(".lb-member-target")?.value || "")
                        : ((box && box.querySelector(".dest-target")) ? box.querySelector(".dest-target").value : "");
                    const hidden = ms.parentElement ? ms.parentElement.querySelector("input[type='hidden']") : null;
                    const curVal = (hidden && hidden.value) || "";
                    const menu = ms.querySelector(".iface-dropdown-menu");
                    const isIngress = ms.dataset.autoMode === "ingress";
                    if (menu) menu.innerHTML = buildTunnelIfaceMenuHtml(curVal, isIngress, targetVal);
                    ms.classList.add("open");
                }
                return;
            }
            const opt = ev.target.closest(".iface-option");
            if (!opt) return;
            ev.stopPropagation();
            const ms = opt.closest(".iface-multiselect");
            const grp = ms ? ms.parentElement : null;
            if (!grp || !ms) return;
            const hidden = grp.querySelector("input[type='hidden']");
            const menu = ms.querySelector(".iface-dropdown-menu");
            const triggerText = ms.querySelector(".iface-trigger-text");
            const isIngress = ms.dataset.autoMode === "ingress";
            const clickedVal = opt.dataset.iface || "";
            const prevVal = (hidden && hidden.value) || "";
            const nextVal = (clickedVal && clickedVal === prevVal) ? "" : clickedVal;
            const mRow = ms.closest(".lb-target-row");
            const box = ms.closest(".priority-box");
            const targetVal = mRow
                ? (mRow.querySelector(".lb-member-target")?.value || "")
                : ((box && box.querySelector(".dest-target")) ? box.querySelector(".dest-target").value : "");
            if (hidden) hidden.value = nextVal;
            if (menu) menu.innerHTML = buildTunnelIfaceMenuHtml(nextVal, isIngress, targetVal);
            if (triggerText) triggerText.innerHTML = buildTunnelIfaceTriggerHtml(nextVal, isIngress);
            ms.classList.remove("open");
            if (box) refreshDsrFlowPreview(box);
            refreshInboundPortConflictAlert();
        });

        destContainer.addEventListener("change", (ev) => {
            if (ev.target.classList?.contains("dest-lb-enabled")) {
                const box = ev.target.closest(".priority-box");
                const typeSel = box?.querySelector(".dest-type");
                if (box && ev.target.checked) {
                    // Seed first LB row from single target if empty
                    const singleT = box.querySelector(".dest-target")?.value.trim() || "";
                    const singleP = box.querySelector(".dest-port")?.value.trim() || "";
                    const singleI = box.querySelector(".dest-tunnel-iface")?.value.trim() || "";
                    const firstRow = box.querySelector(".lb-targets-list .lb-target-row");
                    if (firstRow) {
                        const mT = firstRow.querySelector(".lb-member-target");
                        const mP = firstRow.querySelector(".lb-member-port");
                        const mI = firstRow.querySelector(".lb-member-iface");
                        if (mT && !mT.value.trim() && singleT) mT.value = singleT;
                        if (mP && !mP.value.trim() && singleP) mP.value = singleP;
                        if (mI && !mI.value.trim() && singleI) {
                            mI.value = singleI;
                            const tTxt = firstRow.querySelector(".iface-trigger-text");
                            if (tTxt) tTxt.innerHTML = buildTunnelIfaceTriggerHtml(singleI, false);
                        }
                    }
                }
                if (typeSel) handleDestTypeChange(typeSel);
                return;
            }
            if (ev.target.classList?.contains("lb-mode-select") || ev.target.classList?.contains("lb-member-enabled")) {
                const box = ev.target.closest(".priority-box");
                if (box) refreshLbBoxState(box);
            }
            if (ev.target.classList?.contains("dest-enabled-check")) {
                const box = ev.target.closest(".priority-box");
                if (box) refreshDsrFlowPreview(box);
                refreshInboundPortConflictAlert();
            }
        });

        destContainer.addEventListener("input", (ev) => {
            if (ev.target.classList?.contains("lb-member-weight") || ev.target.classList?.contains("lb-member-target")) {
                const box = ev.target.closest(".priority-box");
                if (box) refreshLbBoxState(box);
            }
            const targetInput = ev.target.closest(".dest-target, .lb-member-target");
            if (!targetInput) return;
            const mRow = targetInput.closest(".lb-target-row");
            const scopeEl = mRow || targetInput.closest(".priority-box");
            if (!scopeEl) return;
            const newTarget = targetInput.value.trim();
            scopeEl.querySelectorAll(".iface-multiselect").forEach(ms => {
                const hidden = ms.parentElement ? ms.parentElement.querySelector("input[type='hidden']") : null;
                const curVal = (hidden && hidden.value) || "";
                const menu = ms.querySelector(".iface-dropdown-menu");
                const isIngress = ms.dataset.autoMode === "ingress";
                if (menu) menu.innerHTML = buildTunnelIfaceMenuHtml(curVal, isIngress, newTarget);
            });
        });
    }

    document.addEventListener("click", (ev) => {
        if (!ev.target.closest(".iface-multiselect") && !ev.target.closest(".ip-combo-wrap")) {
            document.querySelectorAll(".iface-multiselect.open, .ip-combo-wrap.open").forEach(el => el.classList.remove("open"));
        }
    });

    if (exclTagBox && exclTagText) {
        exclTagBox.addEventListener("click", () => exclTagText.focus());
        exclTagText.addEventListener("keydown", (ev) => {
            if (ev.key === " " || ev.key === "," || ev.key === "Enter") {
                ev.preventDefault();
                const val = exclTagText.value.trim();
                if (val && addExcludedTokens(val, true)) {
                    exclTagText.value = "";
                }
            } else if (ev.key === "Backspace" && !exclTagText.value && currentExcludedTags.length > 0) {
                currentExcludedTags.pop();
                renderExcludedTagChips();
                refreshRangeConstraintUI();
            }
        });
        exclTagText.addEventListener("input", () => {
            if (/[\s,]/.test(exclTagText.value)) {
                const raw = exclTagText.value;
                const endsWithDelim = /[\s,]$/.test(raw);
                const parts = raw.split(/[\s,]+/);
                const tail = endsWithDelim ? "" : (parts.pop() || "");
                const toCommit = parts.filter(Boolean).join(" ");
                if (toCommit && addExcludedTokens(toCommit, true)) {
                    exclTagText.value = tail;
                }
            }
        });
        exclTagText.addEventListener("blur", () => {
            const val = exclTagText.value.trim();
            if (val && addExcludedTokens(val, true)) {
                exclTagText.value = "";
            }
        });
    }
    if (exclTagChips) {
        exclTagChips.addEventListener("click", (ev) => {
            const rmBtn = ev.target.closest(".xfwd-tag-remove");
            if (!rmBtn) return;
            const pRem = parseInt(rmBtn.dataset.removePort || "0", 10);
            currentExcludedTags = currentExcludedTags.filter(p => p !== pRem);
            renderExcludedTagChips();
            refreshRangeConstraintUI();
        });
    }

    if (destContainer) {
        destContainer.addEventListener("input", (ev) => {
            const comboWrap = ev.target && ev.target.closest ? ev.target.closest(".ip-combo-wrap.open") : null;
            if (comboWrap && ev.target.parentElement === comboWrap) {
                filterIpComboMenu(comboWrap, ev.target.value);
            }
            const box = ev.target && ev.target.closest ? ev.target.closest(".priority-box") : null;
            if (box && (ev.target.classList?.contains("dest-target") || ev.target.classList?.contains("dest-port") || ev.target.classList?.contains("dest-spoof-ip") || ev.target.classList?.contains("dest-exit-target") || ev.target.classList?.contains("dest-exit-port"))) {
                refreshDsrFlowPreview(box);
            }
            if (!ev.target || !ev.target.classList || (!ev.target.classList.contains("dest-port") && !ev.target.classList.contains("dest-exit-port"))) return;
            const curVal = ev.target.value.trim();
            const parsedIn = parsePortSpec(formPortInput ? formPortInput.value : "");
            const inVal = parsedIn ? String(parsedIn.rangeStr || parsedIn.start) : (formPortInput ? formPortInput.value.trim() : "");
            ev.target.dataset.autoSynced = (curVal === "" || curVal === inVal) ? "true" : "false";
        });
    }

    if (formPortInput) {
        formPortInput.addEventListener("input", () => {
            const rawVal = formPortInput.value.trim();
            const parsed = parsePortSpec(rawVal);
            if (parsed && parsed.excludedPorts) {
                setExcludedTags(parsed.excludedPorts);
            }
            refreshRangeConstraintUI();
            const fillVal = parsed ? String(parsed.rangeStr || parsed.start) : rawVal;
            const singleFillVal = (parsed && !parsed.rangeStr) ? String(parsed.start) : (!parsed ? rawVal : "");
            const portInputs = document.querySelectorAll("#destinationsContainer .dest-port");
            portInputs.forEach(input => {
                const cur = input.value.trim();
                const wasAuto = input.dataset.autoSynced !== "false";
                if (wasAuto && (cur === "" || cur === lastAutoInboundPort)) {
                    input.value = fillVal;
                    input.dataset.autoSynced = "true";
                }
            });
            document.querySelectorAll("#destinationsContainer .dest-exit-port").forEach(input => {
                input.placeholder = singleFillVal || "Default";
                const cur = input.value.trim();
                const wasAuto = input.dataset.autoSynced !== "false";
                if (wasAuto && (cur === "" || cur === lastAutoInboundPort)) {
                    input.value = singleFillVal;
                    input.dataset.autoSynced = "true";
                }
            });
            lastAutoInboundPort = fillVal;
            const formNameInput = document.getElementById("formName");
            if (formNameInput && fillVal && lastAutoRuleName && formNameInput.value.trim() === lastAutoRuleName) {
                const nextAutoName = `Port ${fillVal}`;
                formNameInput.value = nextAutoName;
                lastAutoRuleName = nextAutoName;
            }
            document.querySelectorAll("#destinationsContainer .priority-box").forEach(b => refreshDsrFlowPreview(b));
        });
    }

    const formProtoEl = document.getElementById("formProto");
    if (formProtoEl) {
        formProtoEl.addEventListener("change", () => {
            refreshProtocolConstraintUI(true);
            document.querySelectorAll("#destinationsContainer .priority-box").forEach(b => refreshDsrFlowPreview(b));
        });
    }

    if (!advisorLangHookRegistered && typeof onLanguageChanged === "function") {
        advisorLangHookRegistered = true;
        onLanguageChanged(() => {
            if (activeAdvisorScenario) {
                selectRuleAdvisorScenario(activeAdvisorScenario, true);
            }
            refreshProtocolConstraintUI(false);
        });
    }

    const advisorBox = document.getElementById("ruleAdvisorBox");
    if (advisorBox) {
        advisorBox.addEventListener("click", (ev) => {
            const chip = ev.target.closest(".advisor-chip");
            if (chip && chip.dataset.scenario) {
                selectRuleAdvisorScenario(chip.dataset.scenario);
                return;
            }
            const applyBtn = ev.target.closest(".btn-advisor-apply");
            if (applyBtn && applyBtn.dataset.applyScenario) {
                applyRuleAdvisorPreset(applyBtn.dataset.applyScenario);
            }
        });
    }

    const catInput = document.getElementById("formCategory");
    if (catInput) {
        const triggerPicker = () => {
            if (catInput.hasAttribute("list") && !catInput.value && typeof catInput.showPicker === "function") {
                try { catInput.showPicker(); } catch (_) {}
            }
        };
        catInput.addEventListener("focus", triggerPicker);
        catInput.addEventListener("click", triggerPicker);
    }

    const rulePolicySel = document.getElementById("formFailoverPolicy");
    if (rulePolicySel) {
        populatePolicySelect(rulePolicySel, { includeInherit: true, includeKeep: false });
        rulePolicySel.addEventListener("change", () => {
            const val = rulePolicySel.value || "inherit";
            const descBox = document.getElementById("rulePolicyDescBox");
            const paramsBox = document.getElementById("rulePolicyParamsBox");
            const existingRule = currentEditingRuleId
                ? (currentRules || []).find(r => getRuleId(r) === String(currentEditingRuleId))
                : null;
            renderPolicyDescriptionBox(descBox, val);
            renderPolicyParamsFields(
                paramsBox,
                val,
                existingRule && existingRule.failover_params ? existingRule.failover_params : {},
                "rfp",
                { maxPrimaryLatencyMs: existingRule ? existingRule.max_primary_latency_ms : null }
            );
        });
    }

    if (ruleForm) {
        ruleForm.addEventListener("submit", async (e) => {
            e.preventDefault();
            if (exclTagText && exclTagText.value.trim()) {
                if (!addExcludedTokens(exclTagText.value.trim(), true)) return;
                exclTagText.value = "";
            }
            syncDestinationsFromDom();

            const rawPortVal = (document.getElementById("formPort")?.value || "").trim();
            const rawExclVal = (document.getElementById("formExcludedPorts")?.value || "").trim();
            let inbound = parsePortSpec(rawPortVal);
            let excludedPorts = inbound && inbound.excludedPorts ? inbound.excludedPorts : [];

            if (rawExclVal) {
                const parsedExcl = parseExcludedPortsInput(rawExclVal);
                if (parsedExcl === null) {
                    showToast("Invalid excluded ports list. Use comma-separated ports like 22, 443, 1001", "error");
                    return;
                }
                excludedPorts = parsedExcl;
                if (!inbound && !rawPortVal) {
                    inbound = { start: 1, end: 65535, rangeStr: "1-65535" };
                }
            }

            if (!inbound) {
                showToast("Please enter a valid port (1 - 65535), range (10000-20000), or != excluded ports", "error");
                return;
            }
            if (excludedPorts.length > 0 && !inbound.rangeStr) {
                showToast("Excluded ports (!=) require an inbound port range such as 1-65535", "error");
                return;
            }
            const inboundLabel = excludedPorts.length > 0
                ? `!=${excludedPorts.slice(0, 4).join(",")}`
                : (inbound.rangeStr || String(inbound.start));

            const conflictingRule = findAnyInboundConflict(inbound, excludedPorts, currentRules, currentEditingRuleId, currentModalDestinations);
            if (conflictingRule) {
                refreshInboundPortConflictAlert();
                showToast(formatInboundConflictMessage(inbound, excludedPorts, conflictingRule), "error");
                const portEl = document.getElementById("formPort");
                if (portEl) {
                    portEl.focus();
                    if (typeof portEl.select === "function") portEl.select();
                }
                return;
            }

            if (currentModalDestinations.length === 0) {
                showToast("At least one forwarding destination path is required", "error");
                return;
            }

            const sanitizedDests = [];
            for (let i = 0; i < currentModalDestinations.length; i++) {
                const d = currentModalDestinations[i];
                if (d.lb_enabled) {
                    if (!isLbSupportedType(d.type)) {
                        showToast(`Priority #${i + 1}: Load balancing is only supported for NFTables and Nginx`, "error");
                        return;
                    }
                    const members = Array.isArray(d.lb_targets) ? d.lb_targets : [];
                    if (members.length < 2) {
                        showToast(`Priority #${i + 1}: Load-balanced pool requires at least 2 backend IPs`, "error");
                        return;
                    }
                    const seenEps = new Set();
                    const ipVers = new Set();
                    const rangeModes = new Set();
                    let enabledCount = 0;
                    const cleanMembers = [];
                    for (let mIdx = 0; mIdx < members.length; mIdx++) {
                        const m = members[mIdx];
                        if (!m.target || !m.target.trim()) {
                            showToast(`Priority #${i + 1}: Please enter IP/host for backend #${mIdx + 1}`, "error");
                            return;
                        }
                        if (m._invalidPortInput) {
                            showToast(`Priority #${i + 1}: Backend #${mIdx + 1} has invalid port '${m._invalidPortInput}'`, "error");
                            return;
                        }
                        if (d.type === "nftables") {
                            const ver = detectIpVersion(m.target);
                            if (!ver) {
                                showToast(`Priority #${i + 1}: NFTables backend #${mIdx + 1} must be a valid IPv4 or IPv6 address`, "error");
                                return;
                            }
                            ipVers.add(ver);
                            if (ipVers.size > 1) {
                                showToast(t("rules.lb_ip_family_warn", {}, "NFTables LB pool cannot mix IPv4 and IPv6 addresses"), "error");
                                return;
                            }
                        }
                        if (inbound.rangeStr) {
                            if (m.port_range && m.port_range !== inbound.rangeStr) {
                                showToast(`Priority #${i + 1}: Backend #${mIdx + 1} port range must match ${inbound.rangeStr} or be a single port`, "error");
                                return;
                            }
                            rangeModes.add((m.port_range || m.port === null) ? "range" : "fixed");
                            if (rangeModes.size > 1) {
                                showToast(`Priority #${i + 1}: Range pool members must all use 1:1 range or all target a single port`, "error");
                                return;
                            }
                        } else if (m.port_range) {
                            showToast(`Priority #${i + 1}: Backend #${mIdx + 1} port range requires an inbound range`, "error");
                            return;
                        }
                        const effPortKey = m.port_range || m.port || (inbound.rangeStr || inbound.start);
                        const epKey = `${m.target.trim().toLowerCase()}:${effPortKey}`;
                        if (seenEps.has(epKey)) {
                            showToast(`Priority #${i + 1}: Duplicate backend '${epKey}' in pool`, "error");
                            return;
                        }
                        seenEps.add(epKey);
                        if (m.enabled !== false) enabledCount += 1;
                        const cleanM = { ...m };
                        delete cleanM._invalidPortInput;
                        cleanMembers.push(cleanM);
                    }
                    if (enabledCount < 1) {
                        showToast(`Priority #${i + 1}: At least 1 backend in the LB pool must be enabled`, "error");
                        return;
                    }
                    const cleanDest = { ...d, lb_targets: cleanMembers };
                    delete cleanDest._invalidPortInput;
                    sanitizedDests.push(cleanDest);
                    continue;
                }
                if (!d.target || !d.target.trim()) {
                    showToast(`Please enter target IP for Priority #${i + 1}`, "error");
                    return;
                }
                if (d._invalidPortInput) {
                    showToast(`Priority #${i + 1} has an invalid target port '${d._invalidPortInput}'`, "error");
                    return;
                }
                if (d.type === "nftables_dsr") {
                    const portMismatch = inbound.rangeStr
                        ? (d.port !== null && !d.port_range)
                        : (d.port !== null && d.port !== inbound.start);
                    if (portMismatch) {
                        showToast(`Priority #${i + 1} (DSR Classic · Iran) requires destination port to match inbound port (${inbound.rangeStr || inbound.start})`, "error");
                        return;
                    }
                }
                if (d.type === "nftables_dsr_synack" || d.type === "nftables_dsr_direct") {
                    const protoVal = (document.getElementById("formProto")?.value || "both").toLowerCase();
                    if (inbound.rangeStr || excludedPorts.length > 0) {
                        showToast(`Priority #${i + 1} (${d.type}) supports a single port only (no port ranges)`, "error");
                        return;
                    }
                    if (protoVal !== "tcp" && protoVal !== "both") {
                        showToast(`Priority #${i + 1} (${d.type}) requires Protocol = TCP or TCP + UDP`, "error");
                        return;
                    }
                    const tgtVer = detectIpVersion(d.target);
                    if (tgtVer !== 4) {
                        showToast(`Priority #${i + 1} (${d.type}) requires a valid IPv4 address`, "error");
                        return;
                    }
                }
                if (d.type === "nftables_dsr_relay" && (!d.spoof_ip || !d.spoof_ip.trim())) {
                    showToast(`Priority #${i + 1} (DSR Classic · Outside) requires Iran / Spoof IP`, "error");
                    return;
                }
                if (d.type === "nftables_dsr_direct") {
                    if (!d.spoof_ip || !d.spoof_ip.trim()) {
                        showToast(`Priority #${i + 1} (DSR Hybrid · Outside) requires Iran / Spoof IP`, "error");
                        return;
                    }
                    if (!d.ingress_iface || !d.ingress_iface.trim()) {
                        showToast(`Priority #${i + 1} (DSR Hybrid · Outside) requires Inbound Tunnel Interface`, "error");
                        return;
                    }
                    if (d._invalidExitPortInput) {
                        showToast(`Priority #${i + 1} has an invalid 3rd-hop Exit Port '${d._invalidExitPortInput}'`, "error");
                        return;
                    }
                    if (d.exit_target && detectIpVersion(d.exit_target) === null) {
                        showToast(`Priority #${i + 1} requires a valid IPv4 or IPv6 address for Exit Server IP`, "error");
                        return;
                    }
                    if (d.exit_target && d.exit_target.trim() === d.target.trim() && (d.exit_port || inbound.start) === (d.port || inbound.start)) {
                        showToast(`Priority #${i + 1} Exit Server cannot point to the same Local Tunnel IP and Port`, "error");
                        return;
                    }
                }
                if (d.enabled !== false && DSR_STATELESS_TYPES.has(d.type)) {
                    const effDsrPort = d.port || inbound.start;
                    const conflict = findConflictingDsrRule(d.type, d.target, effDsrPort);
                    if (conflict && conflict.conflictRule) {
                        const cr = conflict.conflictRule;
                        const ruleLbl = cr.port_range || cr.port || getRuleId(cr) || cr.id || "";
                        showToast(t("modal.dsr_conflict_msg", {
                            port: effDsrPort,
                            target: d.target,
                            rule: ruleLbl
                        }, `Priority #${i + 1}: Port ${effDsrPort} on ${d.target} is already used by rule :${ruleLbl} (try ${conflict.suggestedPort})`), "error");
                        return;
                    }
                }
                if (inbound.rangeStr) {
                    if (!isNftablesType(d.type)) {
                        showToast(`Port range ${inbound.rangeStr} is supported only on NFTables (Priority #${i + 1})`, "error");
                        return;
                    }
                    if (d.port_range && d.port_range !== inbound.rangeStr) {
                        showToast(`NFTables outbound range on Priority #${i + 1} must match ${inbound.rangeStr} or be a single port`, "error");
                        return;
                    }
                } else if (d.port_range) {
                    showToast(`Destination port range '${d.port_range}' requires a matching inbound NFTables range`, "error");
                    return;
                }
                const cleanDest = { ...d };
                delete cleanDest._invalidPortInput;
                delete cleanDest._invalidExitPortInput;
                sanitizedDests.push(cleanDest);
            }

            const ruleIdInput = document.getElementById("editRuleId") || document.getElementById("ruleId");
            const nameInput = document.getElementById("formName");
            const protoInput = document.getElementById("formProto");
            const catInput = document.getElementById("formCategory");
            const activePriorityInput = document.getElementById("activePriority");
            const forceOverrideInput = document.getElementById("forceOverride");
            const ruleCreatedAtInput = document.getElementById("ruleCreatedAt");

            const isEditing = Boolean(currentEditingRuleId);
            const fallbackNewId = excludedPorts.length > 0
                ? `rule-excl-${excludedPorts.slice(0, 5).join("-")}`
                : `rule-${inboundLabel}`;
            const resolvedRuleId = isEditing
                ? ((ruleIdInput && ruleIdInput.value) ? ruleIdInput.value : currentEditingRuleId)
                : fallbackNewId;

            const rulePayload = {
                id: resolvedRuleId,
                name: (nameInput && nameInput.value ? nameInput.value.trim() : "") || `Port ${inboundLabel}`,
                port: inbound.start,
                protocol: (protoInput && protoInput.value) ? protoInput.value : "both",
                category: (catInput && catInput.value ? catInput.value.trim() : ""),
                active_priority: parseInt((activePriorityInput && activePriorityInput.value) || "1", 10),
                force_override: parseInt((forceOverrideInput && forceOverrideInput.value) || "0", 10),
                destinations: sanitizedDests
            };

            const rulePolicySel = document.getElementById("formFailoverPolicy");
            const rulePolicyParamsBox = document.getElementById("rulePolicyParamsBox");
            if (rulePolicySel) {
                const chosenPol = rulePolicySel.value || "inherit";
                rulePayload.failover_policy = chosenPol;
                const { params, maxPrimaryLatency } = readPolicyParamsFromContainer(rulePolicyParamsBox, chosenPol, "rfp");
                if (Object.keys(params).length > 0) {
                    rulePayload.failover_params = params;
                }
                if (maxPrimaryLatency !== undefined && maxPrimaryLatency !== null && !isNaN(maxPrimaryLatency)) {
                    rulePayload.max_primary_latency_ms = maxPrimaryLatency;
                } else if (chosenPol === "inherit" && isEditing) {
                    const existingRule = (currentRules || []).find(r => getRuleId(r) === String(currentEditingRuleId));
                    if (existingRule && existingRule.max_primary_latency_ms !== undefined && existingRule.max_primary_latency_ms !== null) {
                        rulePayload.max_primary_latency_ms = existingRule.max_primary_latency_ms;
                    }
                }
            }
            if (inbound.rangeStr) {
                rulePayload.port_range = inbound.rangeStr;
            }
            if (excludedPorts.length > 0) {
                rulePayload.excluded_ports = excludedPorts;
                if (!rulePayload.name || rulePayload.name === `Port ${inboundLabel}`) {
                    rulePayload.name = `All != ${excludedPorts.join(", ")}`;
                }
            }

            const createdAtStr = ruleCreatedAtInput ? ruleCreatedAtInput.value : "";
            if (isEditing && createdAtStr && !isNaN(parseFloat(createdAtStr))) {
                rulePayload.created_at = parseFloat(createdAtStr);
            }

            const btnSave = document.getElementById("btnSaveRule");
            if (btnSave) {
                btnSave.disabled = true;
                btnSave.innerHTML = '<span class="btn-spinner"></span> <span>Saving...</span>';
            }

            try {
                const targetUrl = isEditing
                    ? `${API_BASE}/rules/${encodeURIComponent(currentEditingRuleId)}`
                    : `${API_BASE}/rules`;
                const targetMethod = isEditing ? "PUT" : "POST";
                const res = await fetch(targetUrl, {
                    method: targetMethod,
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(rulePayload)
                });
                const data = await res.json().catch(() => ({}));

                if (res.ok && data.ok) {
                    if (data.sync_ok === false && Array.isArray(data.sync_errors) && data.sync_errors.length > 0) {
                        showToast(`Rule saved, but firewall/proxy sync reported: ${data.sync_errors[0]}`, "warning");
                    } else {
                        showToast(`Port :${inboundLabel} rule saved successfully!`, "success");
                    }
                    closeRuleModal();
                    if (typeof fetchStatusCallback === "function") fetchStatusCallback();
                } else {
                    showToast(data.error || "Failed to save rule", "error");
                }
            } catch (err) {
                showToast("Network error saving rule: " + err.message, "error");
            } finally {
                if (btnSave) {
                    btnSave.disabled = false;
                    btnSave.innerHTML = '<span>Save Port Rule</span>';
                }
            }
        });
    }
}
