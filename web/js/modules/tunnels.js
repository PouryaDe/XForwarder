// ============================================================================
// XForwarder Web UI - Multi-Node SSH & Tunnel Orchestration (Native ES Module)
// ============================================================================

import { API_BASE } from "./api.js";
import { showToast, escapeHtml, askConfirm, copyJsonToClipboard, formatBytes } from "./utils.js";
import { currentRules, lastNetwork } from "./state.js";
import { t, onLanguageChanged } from "./i18n.js";
import { switchSection } from "./navigation.js";
import { openAddRuleModal, prefillRuleModalFromTunnel, findConflictingInboundRule } from "./rule_modal.js";
import {
    initTunnelsCanvas,
    renderTunnelsCanvas,
    renderTunnelsCanvasSkeleton,
    renderTunnelsCanvasError,
    scheduleRedrawCanvasWires,
    classifyWorkspaceTunnel,
    buildTunnelSpecModel,
} from "./tunnels_canvas.js";

let cachedNodes = [];
let cachedTunnels = [];
let cachedNodeErrors = {};
let lastTunnelsFetchTs = 0;
let inFlightTunnelsPromise = null;
let hasCompletedTunnelsLoad = false;
let wizardProto = "ipip_fou";
let wizardJobPollTimer = null;
let rebuildJobPollTimer = null;
let rebuildTargetIdx = -1;
let detailsTargetIdx = -1;
let detailsTargetKey = "";
let editingNodeId = null;
let recRequestSeq = 0;
const pendingTunnelActions = new Set();
const pendingNodeOps = new Set();
const recentlyAddedNodeIds = new Set();
const recentlyAddedTunnelKeys = new Set();

function getTunnelPairKey(tun, idx) {
    return String(tun?.pair_id || `${tun?.protocol || "tun"}:${idx}`);
}

function setModalLoading(modalId, busy) {
    const card = document.querySelector(`#${modalId} .modal-card`);
    if (card) card.classList.toggle("is-loading", Boolean(busy));
}

function setNodeVisualState(nodeId, stateCls, active) {
    if (!nodeId) return;
    const escaped = CSS.escape(String(nodeId));
    document.querySelectorAll(`.node-card[data-node-id="${escaped}"], .n8n-node-server[data-entity-id="${escaped}"]`).forEach(el => {
        el.classList.toggle(stateCls, Boolean(active));
    });
}

function setNodeActionButtonBusy(nodeId, actName, busy, busyLabel) {
    if (!nodeId) return;
    const escaped = CSS.escape(String(nodeId));
    const card = document.querySelector(`.node-card[data-node-id="${escaped}"]`);
    if (card) {
        const matchFn = actName === "delete" ? "deleteNodeItem" : "refreshNodeItem";
        card.querySelectorAll("button").forEach(btn => {
            const onclickVal = btn.getAttribute("onclick") || "";
            if (busy && onclickVal.includes(matchFn)) {
                setButtonBusy(btn, true, busyLabel);
            } else if (!busy && btn.dataset.idleHtml !== undefined) {
                setButtonBusy(btn, false);
            } else {
                btn.disabled = busy;
            }
        });
    }
    const inspBar = document.getElementById("n8nInspectorBar");
    if (inspBar) {
        const dataAct = actName === "delete" ? "delete-node" : "refresh-node";
        inspBar.querySelectorAll(`button[data-node-id="${escaped}"]`).forEach(btn => {
            if (busy && btn.getAttribute("data-act") === dataAct) {
                setButtonBusy(btn, true, busyLabel);
            } else if (!busy && btn.dataset.idleHtml !== undefined) {
                setButtonBusy(btn, false);
            } else {
                btn.disabled = busy;
            }
        });
    }
}

function setTunnelVisualState(idx, actionKey, stateCls, active) {
    const els = [];
    const card = document.querySelector(`.tunnel-pair-card[data-tunnel-idx="${idx}"]`);
    if (card) els.push(card);
    if (actionKey) {
        const esc = CSS.escape(String(actionKey));
        const node = document.querySelector(`.n8n-node-tunnel[data-entity-id="${esc}"]`);
        if (node) els.push(node);
    }
    els.forEach(el => el.classList.toggle(stateCls, Boolean(active)));
    return els;
}

function setCanvasLoadingState(active, text = "") {
    const pill = document.getElementById("n8nCanvasLoadingPill");
    const txt = document.getElementById("n8nCanvasLoadingText");
    if (!pill) return;
    if (text && txt) txt.textContent = text;
    pill.style.display = active ? "inline-flex" : "none";
}

async function animateSmoothExit(elements, wireSelector = "") {
    const valid = (elements || []).filter(Boolean);
    if (wireSelector) {
        document.querySelectorAll(wireSelector).forEach(w => w.remove());
    }
    if (valid.length === 0) {
        scheduleRedrawCanvasWires();
        return;
    }
    valid.forEach(el => {
        el.style.maxHeight = `${el.offsetHeight}px`;
        void el.offsetHeight;
        el.classList.remove("is-pending-delete", "is-busy");
        el.classList.add("is-deleting");
    });
    await new Promise(resolve => setTimeout(resolve, 230));
    valid.forEach(el => {
        if (el.isConnected) el.remove();
    });
    scheduleRedrawCanvasWires();
}

/** Safely parses JSON responses without throwing on HTML proxy error pages. */
async function parseJsonSafe(res) {
    const text = await res.text();
    if (!text) return {};
    try {
        return JSON.parse(text);
    } catch (_) {
        return { ok: false, _parseError: true, error: `HTTP ${res.status}: ${text.replace(/<[^>]+>/g, " ").trim().slice(0, 140) || "Invalid server response"}` };
    }
}

/** Returns true when a job-poll error is transient (network/timeout/5xx/429) and safe to retry. */
function isRetryableJobPollError(err, res = null, data = null) {
    if (res) {
        if (res.status === 401 || res.status === 403 || res.status === 404 || res.status === 400) return false;
        if ([429, 500, 502, 503, 504].includes(res.status)) return true;
        if (data?._parseError) return true;
        return false;
    }
    if (err?.retryable === true) return true;
    if (err?.retryable === false) return false;
    if (err?.name === "TypeError" || err?.name === "TimeoutError" || err?.name === "AbortError") return true;
    return /failed to fetch|networkerror|load failed|timed out|err_network/i.test(String(err?.message || ""));
}

/** Initializes active poll token and pending-refresh state for a modal job session. */
function beginModalJobTracking(modalId, jobId, getTimer, clearTimer) {
    const activeTimer = getTimer();
    if (activeTimer) {
        clearTimeout(activeTimer);
        clearTimer();
    }
    const modal = document.getElementById(modalId);
    const pollToken = `${jobId}:${Date.now()}`;
    if (modal) {
        modal.dataset.pollToken = pollToken;
        modal.dataset.jobPendingRefresh = "1";
    }
    return pollToken;
}

/** Closes a job-progress modal cleanly and refreshes tunnels if a started job had not completed UI sync. */
function closeJobProgressModal(modalId, getTimer, clearTimer) {
    const activeTimer = getTimer();
    if (activeTimer) {
        clearTimeout(activeTimer);
        clearTimer();
    }
    const modal = document.getElementById(modalId);
    if (modal) {
        modal.dataset.pollToken = "";
        const needsRefresh = modal.dataset.jobPendingRefresh === "1";
        modal.dataset.jobPendingRefresh = "0";
        modal.classList.remove("show");
        if (needsRefresh && document.documentElement.classList.contains("pre-auth")) {
            loadTunnelsWorkspace(false, { force: true });
        }
    }
}

/** Toggles busy spinner and disabled state on tunnel action buttons across both canvas and card views. */
function setTunnelActionButtonsBusy(idx, action, busy) {
    const busyLabel = action === "delete"
        ? t("tunnels.deleting_btn", {}, "Deleting...")
        : t("tunnels.action_running", { action }, `Running '${action}'...`);

    const inspBar = document.getElementById("n8nInspectorBar");
    if (inspBar) {
        inspBar.querySelectorAll(`button[data-idx="${idx}"]`).forEach(btn => {
            if (busy && btn.getAttribute("data-act") === "tunnel-op" && btn.getAttribute("data-op") === action) {
                setButtonBusy(btn, true, busyLabel);
            } else if (!busy && btn.dataset.idleHtml !== undefined) {
                setButtonBusy(btn, false);
            } else {
                btn.disabled = busy;
            }
        });
    }

    const card = document.querySelector(`.tunnel-pair-card[data-tunnel-idx="${idx}"]`);
    if (card) {
        card.querySelectorAll("button").forEach(btn => {
            const onclickVal = btn.getAttribute("onclick") || "";
            if (busy && onclickVal.includes(`'${action}'`)) {
                setButtonBusy(btn, true, busyLabel);
            } else if (!busy && btn.dataset.idleHtml !== undefined) {
                setButtonBusy(btn, false);
            } else {
                btn.disabled = busy;
            }
        });
    }
}

function setButtonBusy(btn, busy, busyLabel) {
    if (!btn) return;
    if (busy) {
        if (btn.dataset.idleHtml === undefined) {
            btn.dataset.idleHtml = btn.innerHTML;
        }
        btn.disabled = true;
        btn.classList.add("is-loading");
        btn.setAttribute("aria-busy", "true");
        btn.innerHTML = `<span class="btn-spinner"></span> <span>${escapeHtml(busyLabel)}</span>`;
    } else {
        btn.disabled = false;
        btn.classList.remove("is-loading");
        btn.removeAttribute("aria-busy");
        if (btn.dataset.idleHtml !== undefined) {
            btn.innerHTML = btn.dataset.idleHtml;
            delete btn.dataset.idleHtml;
        }
    }
}

function resetNodeModalButtons() {
    const saveBtn = document.getElementById("btnSaveNode");
    const testBtn = document.getElementById("btnTestNodeSsh");
    const cancelBtn = document.getElementById("btnCancelNodeModal");
    setButtonBusy(saveBtn, false);
    setButtonBusy(testBtn, false);
    if (saveBtn) saveBtn.textContent = t("nodes.btn_save", {}, "Connect & Save");
    if (testBtn) testBtn.textContent = t("nodes.btn_test", {}, "Test & Inspect");
    if (cancelBtn) cancelBtn.disabled = false;
}

const PROTOCOL_META = {
    ipip_fou: {
        id: "ipip_fou",
        nameKey: "tunnels.proto_ipip_name",
        descKey: "tunnels.proto_ipip_desc",
        badge: "28B Overhead · Fast",
        transport: "UDP",
    },
    gre_fou: {
        id: "gre_fou",
        nameKey: "tunnels.proto_gre_name",
        descKey: "tunnels.proto_gre_desc",
        badge: "GRE Key · Spoof",
        transport: "UDP",
    },
    esp_direct: {
        id: "esp_direct",
        nameKey: "tunnels.proto_esp_name",
        descKey: "tunnels.proto_esp_desc",
        badge: "IPsec XFRM · DSR",
        transport: "ESP",
    },
    tcp_tun: {
        id: "tcp_tun",
        nameKey: "tunnels.proto_tcptun_name",
        descKey: "tunnels.proto_tcptun_desc",
        badge: "Multi-Stream TCP",
        transport: "TCP",
    },
    udp_rotate: {
        id: "udp_rotate",
        nameKey: "tunnels.proto_udprotate_name",
        descKey: "tunnels.proto_udprotate_desc",
        badge: "Rotating-Port UDP",
        transport: "UDP-ROT",
    },
    backhaul: {
        id: "backhaul",
        nameKey: "tunnels.proto_backhaul_name",
        descKey: "tunnels.proto_backhaul_desc",
        badge: "IPX · TUN · TCP",
        transport: "BH",
    },
    xhttp_split: {
        id: "xhttp_split",
        nameKey: "tunnels.proto_xhttpsplit_name",
        descKey: "tunnels.proto_xhttpsplit_desc",
        badge: "L7 · H2 mTLS",
        transport: "XHTTP",
    },
};

function getNodeById(nodeId) {
    return cachedNodes.find(n => n.id === nodeId) || null;
}

function getTunnelEntriesSorted() {
    const nodeMap = new Map(cachedNodes.map(n => [n.id, n]));
    const entries = [];
    cachedTunnels.forEach((tun, idx) => {
        const cls = classifyWorkspaceTunnel(tun, nodeMap);
        if (cls.visible) {
            entries.push({ tun, idx, isRegisteredPair: cls.isRegisteredPair });
        }
    });
    entries.sort((a, b) => Number(b.isRegisteredPair) - Number(a.isRegisteredPair));
    return entries;
}

function getCapBadgeHtml(capStatus, label) {
    const cls = capStatus === "ready" ? "cap-ready" : (capStatus === "needs_packages" ? "cap-pkg" : "cap-unsupported");
    const title = capStatus === "ready"
        ? t("tunnels.cap_ready", {}, "Ready")
        : (capStatus === "needs_packages" ? t("tunnels.cap_pkg", {}, "Auto-installs packages") : t("tunnels.cap_unsupported", {}, "Unsupported"));
    return `<span class="node-cap-chip ${cls}" title="${escapeHtml(title)}">${escapeHtml(label)}</span>`;
}

function isTunnelsSectionVisible() {
    const sec = document.getElementById("sectionTunnels");
    return Boolean(sec && sec.classList.contains("active"));
}

export function resetTunnelsWorkspaceState() {
    if (wizardJobPollTimer) {
        clearTimeout(wizardJobPollTimer);
        wizardJobPollTimer = null;
    }
    if (rebuildJobPollTimer) {
        clearTimeout(rebuildJobPollTimer);
        rebuildJobPollTimer = null;
    }
    cachedNodes = [];
    cachedTunnels = [];
    cachedNodeErrors = {};
    lastTunnelsFetchTs = 0;
    hasCompletedTunnelsLoad = false;
    inFlightTunnelsPromise = null;
}

if (typeof window !== "undefined") {
    window.addEventListener("xfwd:auth-expired", () => {
        resetTunnelsWorkspaceState();
    });
}

export function syncSidebarTunnelsCount(fallbackCount) {
    const elNavBadge = document.getElementById("navTunnelsCount");
    if (!elNavBadge) return;
    if (hasCompletedTunnelsLoad) {
        elNavBadge.textContent = String(getTunnelEntriesSorted().length);
    } else if (typeof fallbackCount === "number" && Number.isFinite(fallbackCount)) {
        elNavBadge.textContent = String(Math.max(0, Math.floor(fallbackCount)));
    }
}

export async function loadTunnelsWorkspace(showFeedback = false, animOpts = {}) {
    const nodesGrid = document.getElementById("nodesGrid");
    const tunnelsGrid = document.getElementById("tunnelsGrid");
    const forceRefresh = Boolean(showFeedback || animOpts?.force);
    const cacheFresh = hasCompletedTunnelsLoad && (Date.now() - lastTunnelsFetchTs < 20000);

    if (!forceRefresh && cacheFresh) {
        const tunnelEntries = getTunnelEntriesSorted();
        renderNodesGrid();
        renderTunnelsGrid(tunnelEntries);
        if (isTunnelsSectionVisible()) {
            renderTunnelsCanvas(cachedNodes, cachedTunnels, cachedNodeErrors, PROTOCOL_META, {
                enteringNodeIds: recentlyAddedNodeIds,
                enteringTunnelKeys: recentlyAddedTunnelKeys,
            });
        }
        updateTunnelsSummaryBadges(tunnelEntries);
        return;
    }

    if (cachedNodes.length === 0 && isTunnelsSectionVisible()) {
        renderTunnelsCanvasSkeleton();
        if (nodesGrid) {
            nodesGrid.innerHTML = `<div class="tunnels-loading-state">${escapeHtml(t("tunnels.loading", {}, "Scanning servers and tunnels..."))}</div>`;
        }
        if (tunnelsGrid) {
            tunnelsGrid.innerHTML = `<div class="tunnels-loading-state">${escapeHtml(t("tunnels.loading", {}, "Scanning servers and tunnels..."))}</div>`;
        }
    }

    if (inFlightTunnelsPromise && !forceRefresh) {
        return inFlightTunnelsPromise;
    }

    let runPromise = null;
    const runLoad = async () => {
        try {
            const url = forceRefresh ? `${API_BASE}/tunnels?refresh=1` : `${API_BASE}/tunnels`;
            const res = await fetch(url, { headers: { "Accept": "application/json" } });
            const data = await res.json();
            if (!res.ok || !data.ok) {
                throw new Error(data.error || "Failed to load nodes and tunnels");
            }
            const nextNodes = Array.isArray(data.nodes) ? data.nodes : [];
            const nextTunnels = Array.isArray(data.tunnels) ? data.tunnels : [];
            if (animOpts?.prevNodeIds instanceof Set) {
                nextNodes.forEach(n => {
                    if (n?.id && !animOpts.prevNodeIds.has(n.id)) recentlyAddedNodeIds.add(n.id);
                });
            }
            if (animOpts?.prevTunnelKeys instanceof Set) {
                nextTunnels.forEach((tun, idx) => {
                    const key = getTunnelPairKey(tun, idx);
                    if (!animOpts.prevTunnelKeys.has(key)) recentlyAddedTunnelKeys.add(key);
                });
            }
            cachedNodes = nextNodes;
            cachedTunnels = nextTunnels;
            cachedNodeErrors = data.node_errors || {};
            lastTunnelsFetchTs = Date.now();
            hasCompletedTunnelsLoad = true;

            const tunnelEntries = getTunnelEntriesSorted();
            renderNodesGrid();
            renderTunnelsGrid(tunnelEntries);
            if (isTunnelsSectionVisible()) {
                renderTunnelsCanvas(cachedNodes, cachedTunnels, cachedNodeErrors, PROTOCOL_META, {
                    enteringNodeIds: recentlyAddedNodeIds,
                    enteringTunnelKeys: recentlyAddedTunnelKeys,
                });
            }
            recentlyAddedNodeIds.clear();
            recentlyAddedTunnelKeys.clear();
            updateTunnelsSummaryBadges(tunnelEntries);
            if (showFeedback) {
                showToast(t("tunnels.refreshed", { count: tunnelEntries.length }, `Synced ${cachedNodes.length} server(s) & ${tunnelEntries.length} tunnel(s)`), "success");
            }
        } catch (e) {
            if (cachedNodes.length === 0 && isTunnelsSectionVisible()) {
                renderTunnelsCanvasError(e.message);
            }
            if (tunnelsGrid && isTunnelsSectionVisible()) {
                tunnelsGrid.innerHTML = `<div class="empty-state"><p>${escapeHtml(e.message)}</p></div>`;
            }
            if (showFeedback) showToast(e.message, "error");
        } finally {
            setCanvasLoadingState(false);
            if (inFlightTunnelsPromise === runPromise) {
                inFlightTunnelsPromise = null;
            }
        }
    };

    runPromise = runLoad();
    inFlightTunnelsPromise = runPromise;
    return runPromise;
}

function updateTunnelsSummaryBadges(tunnelEntries = getTunnelEntriesSorted()) {
    const elNodes = document.getElementById("tunnelsNodesCount");
    const elActive = document.getElementById("tunnelsActiveCount");
    const elNavBadge = document.getElementById("navTunnelsCount");
    const upCount = tunnelEntries.filter(x => x.tun.status === "up").length;
    if (elNodes) elNodes.textContent = String(cachedNodes.length);
    if (elActive) elActive.textContent = `${upCount}/${tunnelEntries.length}`;
    if (elNavBadge) elNavBadge.textContent = String(tunnelEntries.length);
}

function renderNodesGrid() {
    const grid = document.getElementById("nodesGrid");
    if (!grid) return;
    if (cachedNodes.length === 0) {
        grid.innerHTML = `<div class="empty-state">${escapeHtml(t("nodes.empty", {}, "No servers found"))}</div>`;
        return;
    }

    grid.innerHTML = cachedNodes.map(node => {
        const prof = node.profile || {};
        const caps = prof.capabilities || {};
        const ramText = prof.ram_mb ? (prof.ram_mb >= 1024 ? `${(prof.ram_mb / 1024).toFixed(1)} GB` : `${prof.ram_mb} MB`) : "--";
        const cpuText = prof.cpu_cores ? `${prof.cpu_cores} vCPU` : "--";
        const mtuText = prof.wan_mtu ? String(prof.wan_mtu) : "--";
        const osText = prof.os_pretty || (node.status === "online" ? "Linux" : t("nodes.offline_label", {}, "Unreachable"));
        const virtTag = prof.virt && prof.virt !== "none" ? ` (${prof.virt})` : "";
        const isOnline = node.status === "online";
        const errMsg = cachedNodeErrors[node.id] || node.last_error || "";
        const authBadge = node.is_primary
            ? t("nodes.badge_local", {}, "LOCAL HOST")
            : (node.key_enrolled ? t("nodes.badge_key", {}, "SSH Key") : t("nodes.badge_pwd", {}, "Password"));
        const proxyBadgeHtml = (!node.is_primary && node.has_socks5_proxy)
            ? `<span class="node-auth-badge is-proxy" title="${escapeHtml(node.socks5_proxy_masked || t("nodes.badge_proxy", {}, "SOCKS5 Proxy Fallback"))}">${escapeHtml(node.last_via_proxy ? "SOCKS5" : t("nodes.badge_proxy_short", {}, "Proxy"))}</span>`
            : "";

        return `
        <div class="node-card ${node.is_primary ? "is-primary" : ""} ${isOnline ? "is-online" : "is-offline"} ${recentlyAddedNodeIds.has(node.id) ? "xfwd-enter-pop" : ""}" data-node-id="${escapeHtml(node.id)}">
            <div class="node-card-head">
                <div class="node-title-wrap">
                    <span class="node-status-dot ${isOnline ? "dot-up" : "dot-down"}"></span>
                    <div class="node-title-text">
                        <div class="node-name">${escapeHtml(node.label || node.host)}</div>
                        <div class="node-host font-mono ltr-mono">${escapeHtml(node.username || "root")}@${escapeHtml(node.host)}:${node.port || 22}</div>
                    </div>
                </div>
                <div class="node-card-badges">
                    ${proxyBadgeHtml}
                    <span class="node-auth-badge">${escapeHtml(authBadge)}</span>
                </div>
            </div>

            <div class="node-spec-grid">
                <div class="node-spec-cell">
                    <span class="node-spec-label">CPU</span>
                    <strong class="node-spec-val font-mono ltr-mono">${escapeHtml(cpuText)}</strong>
                </div>
                <div class="node-spec-cell">
                    <span class="node-spec-label">RAM</span>
                    <strong class="node-spec-val font-mono ltr-mono">${escapeHtml(ramText)}</strong>
                </div>
                <div class="node-spec-cell">
                    <span class="node-spec-label">WAN MTU</span>
                    <strong class="node-spec-val font-mono ltr-mono">${escapeHtml(mtuText)}</strong>
                </div>
                <div class="node-spec-cell">
                    <span class="node-spec-label">OS</span>
                    <strong class="node-spec-val" title="${escapeHtml(osText + virtTag)}">${escapeHtml(osText)}${escapeHtml(virtTag)}</strong>
                </div>
            </div>

            ${errMsg ? `<div class="node-err-banner">${escapeHtml(errMsg)}</div>` : ""}

            <div class="node-card-footer">
                <div class="node-caps-row">
                    ${getCapBadgeHtml(caps.ipip_fou, "IPIP")}
                    ${getCapBadgeHtml(caps.gre_fou, "GRE")}
                    ${getCapBadgeHtml(caps.esp_direct, "ESP")}
                    ${getCapBadgeHtml(caps.tcp_tun, "TCP-TUN")}
                    ${getCapBadgeHtml(caps.udp_rotate, "UDP-ROTATE")}
                    ${getCapBadgeHtml(caps.backhaul, "BACKHAUL")}
                    ${getCapBadgeHtml(caps.xhttp_split, "XHTTP-SPLIT")}
                </div>
                <div class="node-card-actions">
                    <button type="button" class="btn btn-secondary btn-xs" onclick="window.refreshNodeItem('${escapeHtml(node.id)}')" title="${escapeHtml(t("nodes.refresh", {}, "Refresh"))}">
                        ${escapeHtml(t("nodes.refresh", {}, "Refresh"))}
                    </button>
                    ${!node.is_primary ? `
                        <button type="button" class="btn btn-secondary btn-xs" onclick="window.openEditNodeModal('${escapeHtml(node.id)}')">${escapeHtml(t("nodes.edit", {}, "Edit"))}</button>
                        <button type="button" class="btn btn-danger-soft btn-xs" onclick="window.deleteNodeItem('${escapeHtml(node.id)}')">${escapeHtml(t("nodes.remove", {}, "Remove"))}</button>
                    ` : ""}
                </div>
            </div>
        </div>`;
    }).join("");
}

function renderTunnelsGrid(tunnelEntries = getTunnelEntriesSorted()) {
    const grid = document.getElementById("tunnelsGrid");
    if (!grid) return;

    if (tunnelEntries.length === 0) {
        grid.innerHTML = `
        <div class="tunnels-empty-card">
            <div class="empty-title">${escapeHtml(t("tunnels.empty_title", {}, "No tunnels active or discovered yet"))}</div>
            <div class="empty-desc">${escapeHtml(t("tunnels.empty_desc", {}, "Add a remote server via SSH and create a tunnel, or click Scan if you already installed one via CLI."))}</div>
            <div style="display:flex;gap:10px;justify-content:center;flex-wrap:wrap;margin-top:16px;">
                <button type="button" class="btn btn-secondary" onclick="window.openAddNodeModal()">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="2" width="20" height="8" rx="2"/><rect x="2" y="14" width="20" height="8" rx="2"/><line x1="12" y1="18" x2="12" y2="18"/></svg>
                    <span>${escapeHtml(t("nodes.add_btn", {}, "Add Server Node"))}</span>
                </button>
                <button type="button" class="btn btn-primary" onclick="window.openCreateTunnelModal()">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>
                    <span>${escapeHtml(t("tunnels.create_btn", {}, "Create Tunnel"))}</span>
                </button>
            </div>
        </div>`;
        return;
    }

    grid.innerHTML = tunnelEntries.map(({ tun, idx, isRegisteredPair }) => {
        const ir = tun.iran;
        const kh = tun.kharej;
        const statusCls = !isRegisteredPair
            ? "badge-muted"
            : (tun.status === "up" ? "badge-up" : (tun.status === "degraded" ? "badge-warn" : "badge-down"));
        const statusLabel = !isRegisteredPair
            ? t("tunnels.unreg_badge", {}, "UNREGISTERED NODE")
            : (tun.status === "up" ? "UP" : (tun.status === "degraded" ? "DEGRADED" : "DOWN"));
        const sourceLabel = tun.source === "managed"
            ? t("tunnels.src_panel", {}, "Panel")
            : t("tunnels.src_discovered", {}, "Discovered");
        const protoName = PROTOCOL_META[tun.protocol]?.transport || "";
        let portBadge = tun.port && tun.protocol !== "esp_direct" ? `${protoName}:${tun.port}` : protoName;
        if (tun.protocol === "esp_direct") {
            const lp = tun.local_port || ir?.local_port;
            const rp = tun.remote_port || ir?.remote_port;
            const dirMode = (tun.direction || ir?.direction || "direct").toLowerCase();
            const baseEsp = tun.encap === "yes"
                ? (lp && rp ? `ESP-UDP ${lp}↔${rp}` : "ESP-UDP")
                : "ESP · Proto 50";
            portBadge = `${baseEsp} · ${dirMode === "reverse" ? "Reverse" : "Direct"}`;
        } else if (tun.protocol === "udp_rotate") {
            const udpTags = [portBadge];
            const dirMode = (tun.direction || ir?.direction || "direct").toLowerCase();
            udpTags.push(dirMode === "reverse" ? "Reverse" : "Direct");
            const obfsMode = tun.obfs || ir?.obfs || "xor";
            const rotMs = parseInt(tun.rotate_ms ?? ir?.rotate_ms ?? "1500", 10);
            if (obfsMode === "xor") udpTags.push("XOR");
            if (rotMs > 0) udpTags.push(`Rot ${rotMs}ms`);
            const ls = tun.local_spoof || ir?.local_spoof || "";
            const rs = tun.remote_spoof || ir?.remote_spoof || "";
            if ((ls && ir?.local_real && ls !== ir.local_real) || (rs && ir?.remote_real && rs !== ir.remote_real)) {
                udpTags.push("Half-Spoof");
            }
            portBadge = udpTags.join(" · ");
        } else if (tun.protocol === "xhttp_split") {
            const pubPort = tun.public_port || ir?.public_port || 443;
            const dlPort = tun.download_port || kh?.download_port || ir?.download_port || 8445;
            const rp = tun.route_path || ir?.route_path || kh?.route_path || "/xhttp";
            const maxAge = Number(tun.max_age ?? ir?.max_age ?? 300);
            const upBytes = Number(tun.upload_bytes ?? ir?.upload_bytes ?? kh?.upload_bytes ?? 0);
            const dlBytes = Number(tun.download_bytes ?? kh?.download_bytes ?? ir?.download_bytes ?? 0);
            const xTags = [`HTTPS:${pubPort}→H2:${tun.port || 9443}`, `DL:${dlPort}`, rp];
            if (maxAge > 0) xTags.push(`Age ${maxAge}s`);
            if (upBytes > 0 || dlBytes > 0) xTags.push(`↓${formatBytes(dlBytes)} ↑${formatBytes(upBytes)}`);
            portBadge = xTags.join(" · ");
        } else if (tun.protocol === "backhaul") {
            const bhTags = [];
            const enc = (tun.encapsulation || ir?.encapsulation || "ipx").toLowerCase();
            const prof = (tun.ipx_profile || ir?.ipx_profile || "udp").toUpperCase();
            const dirMode = (tun.direction || ir?.direction || "direct").toLowerCase();
            bhTags.push(enc === "ipx" ? `IPX-${prof}` : `TCP:${tun.port || 8443}`);
            bhTags.push(dirMode === "reverse" ? "Reverse" : "Direct");
            const ls = tun.local_spoof || ir?.local_spoof || "";
            const rs = tun.remote_spoof || ir?.remote_spoof || "";
            if ((ls && ir?.local_real && ls !== ir.local_real) || (rs && ir?.remote_real && rs !== ir.remote_real)) {
                bhTags.push("Spoof");
            }
            portBadge = bhTags.join(" · ");
        } else if (tun.protocol === "tcp_tun") {
            const pSpan = parseInt(tun.port_span ?? ir?.port_span ?? "1", 10) || 1;
            const tcpPortLabel = (tun.port && pSpan > 1) ? `TCP:${tun.port}-${tun.port + pSpan - 1}` : portBadge;
            const tcpTags = [tcpPortLabel];
            const dirMode = (tun.direction || ir?.direction || "direct").toLowerCase();
            tcpTags.push(dirMode === "reverse" ? "Reverse" : "Direct");
            const obfsMode = tun.obfs || ir?.obfs || "none";
            const ttlSec = parseInt(tun.stream_ttl ?? ir?.stream_ttl ?? "0", 10);
            if (obfsMode === "xor") tcpTags.push("XOR");
            if (ttlSec > 0) tcpTags.push(`TTL ${ttlSec}s`);
            const ls = tun.local_spoof || ir?.local_spoof || "";
            const rs = tun.remote_spoof || ir?.remote_spoof || "";
            if ((ls && ir?.local_real && ls !== ir.local_real) || (rs && ir?.remote_real && rs !== ir.remote_real)) {
                tcpTags.push("Half-Spoof");
            }
            portBadge = tcpTags.join(" · ");
        } else if (tun.protocol === "gre_fou" || tun.protocol === "ipip_fou") {
            const ls = tun.local_spoof || ir?.local_spoof || "";
            const rs = tun.remote_spoof || ir?.remote_spoof || "";
            if ((ls && ir?.local_real && ls !== ir.local_real) || (rs && ir?.remote_real && rs !== ir.remote_real)) {
                portBadge = `${portBadge} · Spoof`;
            }
        }
        const rawLabel = String(tun.label || "").trim();
        let protoDisplay = tun.protocol_name || tun.protocol;
        const dirModeCard = (tun.direction || ir?.direction || kh?.direction || "direct").toLowerCase();
        if (tun.protocol === "esp_direct" && dirModeCard === "reverse") {
            protoDisplay = protoDisplay.replace(/ESP-Direct/i, "ESP-Reverse");
        }
        const shortId = ir?.id || kh?.id || "";
        const displayTitle = (!rawLabel || rawLabel.startsWith(protoDisplay) || (tun.protocol === "esp_direct" && rawLabel.startsWith("ESP-Direct")))
            ? `#${shortId || idx + 1}`
            : rawLabel;

        const irLabel = ir ? (getNodeById(ir.node_id)?.label || ir.node_label || ir.node_id) : (kh?.remote_real || t("tunnels.unpaired_side", {}, "External / Unpaired"));
        const khLabel = kh ? (getNodeById(kh.node_id)?.label || kh.node_label || kh.node_id) : (ir?.remote_real || t("tunnels.unpaired_side", {}, "External / Unpaired"));

        const irIp = ir ? (ir.local_tun || "").split("/")[0] : (kh?.remote_tun || "--");
        const khIp = kh ? (kh.local_tun || "").split("/")[0] : (ir?.remote_tun || "--");

        const tunKey = getTunnelPairKey(tun, idx);
        return `
        <div class="tunnel-pair-card ${isRegisteredPair ? "" : "is-unregistered"} ${recentlyAddedTunnelKeys.has(tunKey) ? "xfwd-enter-pop" : ""}" data-tunnel-idx="${idx}">
            <div class="tunnel-pair-head">
                <div class="tunnel-pair-title-group">
                    <span class="tunnel-proto-tag">${escapeHtml(protoDisplay)}</span>
                    <strong class="tunnel-pair-label">${escapeHtml(displayTitle)}</strong>
                </div>
                <div class="tunnel-pair-badges">
                    <span class="tunnel-source-tag ${tun.source === "managed" ? "src-managed" : "src-discovered"}">${escapeHtml(sourceLabel)}</span>
                    <span class="tunnel-state-pill ${statusCls}">${escapeHtml(statusLabel)}</span>
                </div>
            </div>

            <div class="tunnel-link-visual">
                <div class="tunnel-ep-box">
                    <div class="ep-role">${escapeHtml(t("tunnels.role_iran", {}, "Iran / Relay"))}</div>
                    <div class="ep-node" title="${escapeHtml(irLabel)}">${escapeHtml(irLabel)}</div>
                    <div class="ep-meta-row font-mono ltr-mono">
                        <span class="ep-iface-pill">${escapeHtml(ir ? ir.ifname : "--")}</span>
                        <span class="ep-ip-text">${escapeHtml(irIp)}</span>
                    </div>
                </div>

                <div class="tunnel-link-bridge">
                    <span class="bridge-tag font-mono ltr-mono">${escapeHtml(tun.subnet_prefix ? `${tun.subnet_prefix}.0/30` : "--")}</span>
                    <div class="bridge-arrow" aria-hidden="true">
                        <span class="bridge-line"></span>
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5">
                            <polyline points="9 6 15 12 9 18" />
                        </svg>
                    </div>
                    <span class="bridge-proto-pill font-mono ltr-mono">${escapeHtml(portBadge)} &middot; MTU ${escapeHtml(String(tun.mtu || "--"))}</span>
                </div>

                <div class="tunnel-ep-box">
                    <div class="ep-role">${escapeHtml(t("tunnels.role_kharej", {}, "Kharej / Exit"))}</div>
                    <div class="ep-node" title="${escapeHtml(khLabel)}">${escapeHtml(khLabel)}</div>
                    <div class="ep-meta-row font-mono ltr-mono">
                        <span class="ep-iface-pill">${escapeHtml(kh ? kh.ifname : "--")}</span>
                        <span class="ep-ip-text">${escapeHtml(khIp)}</span>
                    </div>
                </div>
            </div>

            <div class="tunnel-pair-footer">
                <div class="tunnel-actions-primary">
                    <button type="button" class="btn btn-primary btn-xs" onclick="window.runTunnelTest(${idx})">${escapeHtml(t("tunnels.btn_test", {}, "Test Tunnel"))}</button>
                    <button type="button" class="btn btn-secondary btn-xs" onclick="window.openTunnelDetailsModal(${idx})">${escapeHtml(t("tunnels.btn_details", {}, "Specs"))}</button>
                    ${ir && tun.protocol !== "xhttp_split" ? `<button type="button" class="btn btn-secondary btn-xs" onclick="window.useTunnelInPortRule(${idx})">${escapeHtml(t("tunnels.btn_use_rule", {}, "Use in Port Rule"))}</button>` : ""}
                </div>
                <div class="tunnel-actions-secondary">
                    <button type="button" class="btn btn-ghost-subtle btn-xs" onclick="window.triggerTunnelAction(${idx}, 'restart')">${escapeHtml(t("tunnels.btn_restart", {}, "Restart"))}</button>
                    <button type="button" class="btn btn-ghost-subtle btn-xs" onclick="window.openRebuildTunnelModal(${idx})">${escapeHtml(t("tunnels.btn_rebuild", {}, "Rebuild"))}</button>
                    <button type="button" class="btn btn-danger-soft btn-xs" onclick="window.triggerTunnelAction(${idx}, 'delete')">${escapeHtml(t("tunnels.btn_delete", {}, "Delete"))}</button>
                </div>
            </div>
        </div>`;
    }).join("");
}

// ── Node Modal Management ───────────────────────────────────────────────────

export function openAddNodeModal(opts = {}) {
    editingNodeId = null;
    const modal = document.getElementById("nodeModal");
    const form = document.getElementById("nodeForm");
    if (!modal || !form) return;
    form.reset();
    document.getElementById("nodeModalTitle").textContent = t("nodes.modal_add_title", {}, "Add Remote Server (SSH)");
    document.getElementById("nodeHost").value = (opts && typeof opts.host === "string") ? opts.host : "";
    document.getElementById("nodeLabel").value = (opts && typeof opts.label === "string") ? opts.label : "";
    document.getElementById("nodePort").value = "22";
    document.getElementById("nodeUsername").value = "root";
    document.getElementById("nodeAuthMode").value = "password";
    document.getElementById("nodeKeepPassword").checked = false;
    document.getElementById("nodeRoleHint").value = (opts && typeof opts.roleHint === "string") ? opts.roleHint : "auto";
    _syncNodeProxyModalFields(null);
    document.getElementById("nodeTestPreview").style.display = "none";
    document.getElementById("nodeModalError").style.display = "none";
    syncNodeAuthVisibility();
    resetNodeModalButtons();
    modal.classList.add("show");
}

export function openEditNodeModal(nodeId) {
    const node = getNodeById(nodeId);
    if (!node || node.is_primary) return;
    editingNodeId = nodeId;
    const modal = document.getElementById("nodeModal");
    const form = document.getElementById("nodeForm");
    if (!modal || !form) return;
    form.reset();
    document.getElementById("nodeModalTitle").textContent = t("nodes.modal_edit_title", {}, "Edit Remote Server");
    document.getElementById("nodeLabel").value = node.label || "";
    document.getElementById("nodeHost").value = node.host || "";
    document.getElementById("nodePort").value = String(node.port || 22);
    document.getElementById("nodeUsername").value = node.username || "root";
    document.getElementById("nodeKeepPassword").checked = Boolean(node.keep_password);
    document.getElementById("nodeRoleHint").value = node.role_hint || "auto";
    _syncNodeProxyModalFields(node);
    document.getElementById("nodeTestPreview").style.display = "none";
    document.getElementById("nodeModalError").style.display = "none";
    syncNodeAuthVisibility();
    resetNodeModalButtons();
    modal.classList.add("show");
}

export function closeNodeModal() {
    document.getElementById("nodeModal")?.classList.remove("show");
}

function syncNodeAuthVisibility() {
    const mode = document.getElementById("nodeAuthMode")?.value || "password";
    const pwdGroup = document.getElementById("nodePasswordGroup");
    const keyGroup = document.getElementById("nodePrivateKeyGroup");
    if (pwdGroup) pwdGroup.style.display = mode === "password" ? "block" : "none";
    if (keyGroup) keyGroup.style.display = mode === "key" ? "block" : "none";
}

function _syncNodeProxyModalFields(node) {
    const proxyInput = document.getElementById("nodeSocks5Proxy");
    const savedHint = document.getElementById("nodeProxySavedHint");
    const clearRow = document.getElementById("nodeClearProxyRow");
    const clearChk = document.getElementById("nodeClearProxy");
    if (proxyInput) {
        proxyInput.value = "";
        proxyInput.disabled = false;
    }
    if (clearChk) {
        clearChk.checked = false;
        clearChk.onchange = () => {
            if (proxyInput) proxyInput.disabled = Boolean(clearChk.checked);
        };
    }
    if (node && node.has_socks5_proxy && node.socks5_proxy_masked) {
        if (savedHint) {
            savedHint.textContent = `${t("nodes.proxy_saved_label", {}, "Saved:")} ${node.socks5_proxy_masked}`;
            savedHint.style.display = "block";
        }
        if (clearRow) clearRow.style.display = "flex";
    } else {
        if (savedHint) {
            savedHint.textContent = "";
            savedHint.style.display = "none";
        }
        if (clearRow) clearRow.style.display = "none";
    }
}

function collectNodeFormPayload() {
    const authMode = document.getElementById("nodeAuthMode")?.value || "password";
    const payload = {
        label: (document.getElementById("nodeLabel")?.value || "").trim(),
        host: (document.getElementById("nodeHost")?.value || "").trim(),
        port: parseInt(document.getElementById("nodePort")?.value || "22", 10),
        username: (document.getElementById("nodeUsername")?.value || "root").trim(),
        auth_mode: authMode,
        keep_password: Boolean(document.getElementById("nodeKeepPassword")?.checked),
        role_hint: document.getElementById("nodeRoleHint")?.value || "auto",
    };
    const pwd = document.getElementById("nodePassword")?.value || "";
    const pkey = document.getElementById("nodePrivateKey")?.value || "";
    if (authMode === "password" && pwd) payload.password = pwd;
    if (authMode === "key" && pkey) payload.private_key = pkey;
    const clearProxy = Boolean(document.getElementById("nodeClearProxy")?.checked);
    const proxyVal = (document.getElementById("nodeSocks5Proxy")?.value || "").trim();
    if (editingNodeId && clearProxy) {
        payload.clear_socks5_proxy = true;
    } else if (proxyVal) {
        payload.socks5_proxy = proxyVal;
    }
    return payload;
}

function _formatNodeNetworkError(err, fallbackMsg) {
    const msg = String(err?.message || "").trim();
    if (/failed to fetch|networkerror|load failed/i.test(msg)) {
        return t(
            "nodes.err_connection_lost",
            {},
            "Connection to panel lost while connecting via SSH (timeout or service restart). Please verify the panel is online and retry."
        );
    }
    return msg || fallbackMsg;
}

async function handleTestNodeConnection() {
    const errBox = document.getElementById("nodeModalError");
    const preview = document.getElementById("nodeTestPreview");
    const btn = document.getElementById("btnTestNodeSsh");
    const saveBtn = document.getElementById("btnSaveNode");
    if (btn?.disabled || saveBtn?.disabled) return;
    if (errBox) errBox.style.display = "none";
    if (preview) preview.style.display = "none";

    const payload = collectNodeFormPayload();
    if (!payload.label) payload.label = payload.host || "Test Node";
    setButtonBusy(btn, true, t("nodes.btn_testing", {}, "Testing..."));
    setModalLoading("nodeModal", true);
    if (saveBtn) saveBtn.disabled = true;

    try {
        const res = await fetch(`${API_BASE}/nodes/test`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        const data = await res.json();
        if (!res.ok || !data.ok) {
            throw new Error(data.error || "SSH test failed");
        }
        const prof = data.profile || {};
        const caps = prof.capabilities || {};
        const ramGb = prof.ram_mb ? `${(prof.ram_mb / 1024).toFixed(1)} GB` : "--";
        if (preview) {
            const viaProxyBadge = data.via_proxy
                ? ` <span class="node-preview-proxy-tag">${escapeHtml(t("nodes.via_proxy_badge", {}, "via SOCKS5 Proxy Fallback"))}</span>`
                : "";
            preview.style.display = "block";
            preview.innerHTML = `
                <div class="node-preview-ok">${escapeHtml(t("nodes.test_success", {}, "SSH Connected & Verified"))}${viaProxyBadge}</div>
                <div class="node-preview-grid font-mono ltr-mono">
                    <span>${escapeHtml(prof.os_pretty || "Linux")}</span>
                    <span>${escapeHtml(String(prof.cpu_cores || 1))} vCPU &middot; ${escapeHtml(ramGb)}</span>
                    <span>WAN: ${escapeHtml(prof.wan_iface || "eth0")} (MTU ${escapeHtml(String(prof.wan_mtu || 1500))})</span>
                    <span>Virt: ${escapeHtml(prof.virt || "none")}</span>
                </div>
                <div class="node-caps-row" style="margin-top:8px;">
                    ${getCapBadgeHtml(caps.ipip_fou, "IPIP-FOU")}
                    ${getCapBadgeHtml(caps.gre_fou, "GRE-FOU")}
                    ${getCapBadgeHtml(caps.esp_direct, "ESP")}
                    ${getCapBadgeHtml(caps.tcp_tun, "TCP-TUN")}
                    ${getCapBadgeHtml(caps.udp_rotate, "UDP-ROTATE")}
                    ${getCapBadgeHtml(caps.backhaul, "BACKHAUL")}
                    ${getCapBadgeHtml(caps.xhttp_split, "XHTTP-SPLIT")}
                </div>
            `;
        }
    } catch (e) {
        if (errBox) {
            errBox.textContent = _formatNodeNetworkError(e, "SSH test failed");
            errBox.style.display = "block";
        }
    } finally {
        setModalLoading("nodeModal", false);
        setButtonBusy(btn, false);
        if (btn) btn.textContent = t("nodes.btn_test", {}, "Test & Inspect");
        if (saveBtn) saveBtn.disabled = false;
    }
}

async function handleSaveNodeForm(e) {
    e.preventDefault();
    const errBox = document.getElementById("nodeModalError");
    const btn = document.getElementById("btnSaveNode");
    const testBtn = document.getElementById("btnTestNodeSsh");
    const cancelBtn = document.getElementById("btnCancelNodeModal");
    if (btn?.disabled || testBtn?.disabled) return;
    if (errBox) errBox.style.display = "none";
    setButtonBusy(btn, true, t("nodes.btn_saving", {}, "Connecting & Saving..."));
    setModalLoading("nodeModal", true);
    if (testBtn) testBtn.disabled = true;
    if (cancelBtn) cancelBtn.disabled = true;

    const prevNodeIds = new Set(cachedNodes.map(n => n.id));
    const payload = collectNodeFormPayload();
    try {
        const url = editingNodeId ? `${API_BASE}/nodes/${encodeURIComponent(editingNodeId)}` : `${API_BASE}/nodes`;
        const method = editingNodeId ? "PATCH" : "POST";
        const res = await fetch(url, {
            method,
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        const data = await res.json();
        if (!res.ok || !data.ok) {
            throw new Error(data.error || "Failed to save node");
        }
        closeNodeModal();
        const savedMsg = data.via_proxy
            ? t("nodes.saved_via_proxy", {}, "Server node connected via SOCKS5 proxy fallback and saved")
            : t("nodes.saved", {}, "Server node connected and saved");
        showToast(savedMsg, "success");
        if (data.warning) showToast(data.warning, "warning");
        setCanvasLoadingState(true, t("tunnels.syncing_canvas", {}, "Syncing server & tunnels..."));
        await loadTunnelsWorkspace(false, { prevNodeIds, force: true });
    } catch (e) {
        if (errBox) {
            errBox.textContent = _formatNodeNetworkError(e, "SSH test failed");
            errBox.style.display = "block";
        }
    } finally {
        setModalLoading("nodeModal", false);
        setButtonBusy(btn, false);
        if (btn) btn.textContent = t("nodes.btn_save", {}, "Connect & Save");
        if (testBtn) testBtn.disabled = false;
        if (cancelBtn) cancelBtn.disabled = false;
    }
}

/** Re-probes a server node's SSH/hardware status and updates UI errors cleanly without looping rescans on failure. */
export async function refreshNodeItem(nodeId) {
    if (!nodeId || pendingNodeOps.has(nodeId)) return;
    pendingNodeOps.add(nodeId);
    setNodeVisualState(nodeId, "is-busy", true);
    setNodeActionButtonBusy(nodeId, "refresh", true, t("nodes.btn_testing", {}, "Testing..."));
    showToast(t("nodes.refreshing", {}, "Checking SSH & hardware specs..."), "info");
    try {
        const res = await fetch(`${API_BASE}/nodes/${encodeURIComponent(nodeId)}/refresh`, { method: "POST" });
        const data = await parseJsonSafe(res);
        if (data.node && typeof data.node === "object") {
            const idx = cachedNodes.findIndex(n => n.id === nodeId);
            if (idx >= 0) cachedNodes[idx] = data.node;
        }
        if (!res.ok || !data.ok) {
            const errMsg = data.error || data.node?.last_error || "Node unreachable";
            cachedNodeErrors[nodeId] = errMsg;
            showToast(errMsg, "warning");
            const entries = getTunnelEntriesSorted();
            renderNodesGrid();
            renderTunnelsGrid(entries);
            renderTunnelsCanvas(cachedNodes, cachedTunnels, cachedNodeErrors, PROTOCOL_META);
            return;
        }
        delete cachedNodeErrors[nodeId];
        showToast(t("nodes.refreshed", {}, "Node status updated"), "success");
        await loadTunnelsWorkspace(false, { force: true });
    } catch (e) {
        const errMsg = _formatNodeNetworkError(e, "Node refresh failed");
        cachedNodeErrors[nodeId] = errMsg;
        showToast(errMsg, "error");
        renderNodesGrid();
        renderTunnelsCanvas(cachedNodes, cachedTunnels, cachedNodeErrors, PROTOCOL_META);
    } finally {
        pendingNodeOps.delete(nodeId);
        setNodeVisualState(nodeId, "is-busy", false);
        setNodeActionButtonBusy(nodeId, "refresh", false);
    }
}

export async function deleteNodeItem(nodeId) {
    if (!nodeId || pendingNodeOps.has(nodeId)) return;
    const node = getNodeById(nodeId);
    const ok = await askConfirm(
        t("nodes.delete_title", {}, "Remove Server Node?"),
        t("nodes.delete_msg", { name: node?.label || nodeId }, `Remove '${node?.label || nodeId}' from XForwarder? Existing tunnels on that server will remain running until uninstalled.`),
        {
            confirmText: t("nodes.remove", {}, "Remove"),
            variant: "danger",
        }
    );
    if (!ok || pendingNodeOps.has(nodeId)) return;

    pendingNodeOps.add(nodeId);
    setNodeVisualState(nodeId, "is-pending-delete", true);
    setNodeActionButtonBusy(nodeId, "delete", true, t("nodes.removing_btn", {}, "Removing..."));
    let deleted = false;
    try {
        const res = await fetch(`${API_BASE}/nodes/${encodeURIComponent(nodeId)}`, { method: "DELETE" });
        const data = await res.json();
        if (!res.ok || !data.ok) throw new Error(data.error || "Delete failed");
        deleted = true;
        const esc = CSS.escape(String(nodeId));
        const els = Array.from(document.querySelectorAll(`.node-card[data-node-id="${esc}"], .n8n-node-server[data-entity-id="${esc}"]`));
        await animateSmoothExit(els, `path[data-wire-src="node:${esc}"], path[data-wire-dst="node:${esc}"]`);
        showToast(t("nodes.deleted", {}, "Server node removed"), "success");
        setCanvasLoadingState(true, t("tunnels.syncing_canvas", {}, "Updating topology..."));
        await loadTunnelsWorkspace(false, { force: true });
    } catch (e) {
        setNodeVisualState(nodeId, "is-pending-delete", false);
        showToast(e.message, "error");
    } finally {
        pendingNodeOps.delete(nodeId);
        if (!deleted) {
            setNodeActionButtonBusy(nodeId, "delete", false);
        }
    }
}

// ── Create Tunnel Wizard Modal ──────────────────────────────────────────────

export function openCreateTunnelModal(opts = {}) {
    if (cachedNodes.length < 2) {
        showToast(t("tunnels.need_remote_node", {}, "Add at least one remote SSH server node first."), "warning");
        openAddNodeModal();
        return;
    }
    const modal = document.getElementById("tunnelWizardModal");
    if (!modal) return;

    const selIr = document.getElementById("wizIranNode");
    const selKh = document.getElementById("wizKharejNode");
    const optsHtml = cachedNodes.map(n =>
        `<option value="${escapeHtml(n.id)}">${escapeHtml(n.label)} (${escapeHtml(n.host)})</option>`
    ).join("");
    const explicitKh = (opts && typeof opts.kharejNodeId === "string" && getNodeById(opts.kharejNodeId)) ? opts.kharejNodeId : "";
    const explicitIr = (opts && typeof opts.iranNodeId === "string" && getNodeById(opts.iranNodeId)) ? opts.iranNodeId : "";
    const preferredIr = explicitIr || (
        explicitKh
            ? (cachedNodes.find(n => n.id !== explicitKh && n.role_hint === "iran")
                || cachedNodes.find(n => n.id !== explicitKh)
                || cachedNodes[0]).id
            : cachedNodes[0].id
    );
    const preferredKh = explicitKh || (
        cachedNodes.find(n => !n.is_primary && n.id !== preferredIr)
        || cachedNodes.find(n => n.id !== preferredIr)
        || cachedNodes[1]
    ).id;
    if (selIr) {
        selIr.innerHTML = optsHtml;
        selIr.value = preferredIr;
    }
    if (selKh) {
        selKh.innerHTML = optsHtml;
        selKh.value = preferredKh;
    }

    document.getElementById("wizFormPane").style.display = "block";
    document.getElementById("wizProgressPane").style.display = "none";
    document.getElementById("wizErrorBox").style.display = "none";
    document.getElementById("wizLabel").value = "";
    const resetVals = {
        wizDirection: "direct",
        wizLocalSpoof: "",
        wizRemoteSpoof: "",
        wizPortSpan: "8",
        wizStreamTtl: "60",
        wizTcpObfs: "xor",
        wizEcmpGuard: "1",
    };
    Object.entries(resetVals).forEach(([elId, val]) => {
        const el = document.getElementById(elId);
        if (el) el.value = val;
    });
    selectWizardProtocol("ipip_fou");
    modal.classList.add("show");
}

export function closeTunnelWizardModal() {
    closeJobProgressModal("tunnelWizardModal", () => wizardJobPollTimer, () => { wizardJobPollTimer = null; });
}

export function syncWizardEspEncapVisibility() {
    const isEsp = wizardProto === "esp_direct";
    const encapVal = document.getElementById("wizEspEncap")?.value || "no";
    const portsGroup = document.getElementById("wizEspPortsGroup");
    if (portsGroup) portsGroup.style.display = (isEsp && encapVal === "yes") ? "grid" : "none";
}

function syncWizardBackhaulVisibility() {
    if (wizardProto !== "backhaul") return;
    const isIpx = (document.getElementById("wizBhEncap")?.value || "ipx") === "ipx";
    const profGroup = document.getElementById("wizBhIpxProfileGroup");
    if (profGroup) profGroup.style.display = isIpx ? "block" : "none";
    const spoofGroup = document.getElementById("wizSpoofGroup");
    if (spoofGroup) spoofGroup.style.display = isIpx ? "block" : "none";
}

export function selectWizardProtocol(proto) {
    if (!PROTOCOL_META[proto]) return;
    wizardProto = proto;
    document.querySelectorAll(".wiz-proto-card").forEach(card => {
        card.classList.toggle("active", card.getAttribute("data-proto") === proto);
    });
    const isGre = proto === "gre_fou";
    const isEsp = proto === "esp_direct";
    const isTcp = proto === "tcp_tun";
    const isUdpRot = proto === "udp_rotate";
    const isBh = proto === "backhaul";
    const isXhttp = proto === "xhttp_split";
    const isSpoofable = proto === "gre_fou" || proto === "ipip_fou" || isTcp || isUdpRot || isBh;

    document.getElementById("wizPortGroup").style.display = isEsp ? "none" : "block";
    document.getElementById("wizGreKeyGroup").style.display = isGre ? "block" : "none";
    const wizDirEl = document.getElementById("wizDirectionGroup");
    if (wizDirEl) wizDirEl.style.display = (isEsp || isTcp || isUdpRot || isBh) ? "block" : "none";
    document.getElementById("wizSpoofGroup").style.display = isSpoofable ? "block" : "none";
    document.getElementById("wizEspEncapGroup").style.display = isEsp ? "block" : "none";
    document.getElementById("wizEspModeGroup").style.display = isEsp ? "block" : "none";
    syncWizardEspEncapVisibility();
    document.getElementById("wizTcpTunGroup").style.display = isTcp ? "grid" : "none";
    const wizBhEl = document.getElementById("wizBackhaulGroup");
    if (wizBhEl) wizBhEl.style.display = isBh ? "grid" : "none";
    syncWizardBackhaulVisibility();
    const wizXhttpEl = document.getElementById("wizXhttpSplitGroup");
    if (wizXhttpEl) wizXhttpEl.style.display = isXhttp ? "block" : "none";
    const wizXhttpAdvEl = document.getElementById("wizXhttpAdvGroup");
    if (wizXhttpAdvEl) wizXhttpAdvEl.style.display = isXhttp ? "block" : "none";
    document.getElementById("wizPskGroup").style.display = (isEsp || isTcp || isUdpRot || isBh) ? "block" : "none";
    refreshTunnelRecommendation();
}

async function refreshTunnelRecommendation() {
    const iranId = document.getElementById("wizIranNode")?.value || "";
    const kharejId = document.getElementById("wizKharejNode")?.value || "";
    const warnBox = document.getElementById("wizAdvisoryBox");
    const btnDeploy = document.getElementById("btnWizDeploy");
    if (!iranId || !kharejId) return;

    const existingEndpoints = [];
    cachedTunnels.forEach(pair => {
        if (pair.iran) existingEndpoints.push(pair.iran);
        if (pair.kharej) existingEndpoints.push(pair.kharej);
    });
    const seq = ++recRequestSeq;

    try {
        const res = await fetch(`${API_BASE}/tunnels/recommend`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                protocol: wizardProto,
                iran_node_id: iranId,
                kharej_node_id: kharejId,
                existing_endpoints: existingEndpoints,
            }),
        });
        const data = await res.json();
        if (seq !== recRequestSeq || !res.ok || !data.ok) return;
        const rec = data.recommendation || {};

        document.getElementById("wizTunnelId").value = String(rec.tunnel_id || 1);
        document.getElementById("wizSubnet").value = rec.subnet_prefix || "";
        document.getElementById("wizMtu").value = String(rec.mtu || 1400);
        document.getElementById("wizIranIp").value = rec.iran_public_ip || "";
        document.getElementById("wizKharejIp").value = rec.kharej_public_ip || "";
        if (rec.port) document.getElementById("wizPort").value = String(rec.port);
        if (rec.gre_key) document.getElementById("wizGreKey").value = String(rec.gre_key);
        if (rec.psk) document.getElementById("wizPsk").value = rec.psk;
        if (rec.mode) document.getElementById("wizEspMode").value = rec.mode;
        if (wizardProto === "esp_direct") {
            const encEl = document.getElementById("wizEspEncap");
            if (encEl) encEl.value = rec.encap === "yes" ? "yes" : "no";
            const lpEl = document.getElementById("wizEspLocalPort");
            const rpEl = document.getElementById("wizEspRemotePort");
            if (lpEl) lpEl.value = "";
            if (rpEl) rpEl.value = "";
            if (lpEl && rec.local_port) lpEl.placeholder = String(rec.local_port);
            syncWizardEspEncapVisibility();
        }
        if (rec.port_span) document.getElementById("wizPortSpan").value = String(rec.port_span);
        if (rec.streams) document.getElementById("wizStreams").value = String(rec.streams);
        if (rec.race) document.getElementById("wizRace").value = String(rec.race);
        if (rec.race_small) document.getElementById("wizRaceSmall").value = String(rec.race_small);
        if (rec.stream_ttl !== undefined) document.getElementById("wizStreamTtl").value = String(rec.stream_ttl);
        if (rec.obfs) document.getElementById("wizTcpObfs").value = rec.obfs;
        if (rec.ecmp_guard !== undefined) document.getElementById("wizEcmpGuard").value = String(rec.ecmp_guard);
        if (wizardProto === "tcp_tun") {
            const dirSel = document.getElementById("wizDirection");
            if (dirSel && rec.direction) dirSel.value = rec.direction;
            const lsEl = document.getElementById("wizLocalSpoof");
            const rsEl = document.getElementById("wizRemoteSpoof");
            if (rec.half_spoof) {
                if (lsEl && rec.local_spoof) lsEl.value = rec.local_spoof;
                if (rsEl && rec.remote_spoof) rsEl.value = rec.remote_spoof;
            }
        } else {
            const lsEl = document.getElementById("wizLocalSpoof");
            const rsEl = document.getElementById("wizRemoteSpoof");
            if (lsEl) lsEl.value = "";
            if (rsEl) rsEl.value = "";
        }
        if (wizardProto === "xhttp_split") {
            const setX = (id, val) => {
                const el = document.getElementById(id);
                if (el && val !== undefined && val !== null) el.value = String(val);
            };
            setX("wizXhttpPublicPort", rec.public_port ?? 443);
            setX("wizXhttpDownloadPort", rec.download_port ?? 8445);
            setX("wizXhttpRoutePath", rec.route_path || "/xhttp");
            setX("wizXhttpInboundTarget", rec.inbound_target || "127.0.0.1:19101");
            setX("wizXhttpMaxAge", rec.max_age ?? 300);
            setX("wizXhttpPrewarm", rec.prewarm === false ? "0" : "1");
            setX("wizXhttpMaxStreams", rec.max_streams ?? 0);
        }
        const wizRsEl = document.getElementById("wizRemoteSpoof");
        if (wizRsEl) {
            const tidNum = Math.min(254, Math.max(1, parseInt(rec.tunnel_id || "1", 10) || 1));
            wizRsEl.placeholder = `e.g. 194.225.152.${tidNum}`;
        }

        const bn = rec.bottleneck || {};
        const hwInfo = document.getElementById("wizHardwareSummary");
        if (hwInfo) {
            hwInfo.textContent = t(
                "tunnels.hw_tuned_note",
                { cores: bn.min_cpu_cores || 1, ram: bn.min_ram_mb || 1024, mtu: rec.mtu || 1400 },
                `Auto-tuned for bottleneck (${bn.min_cpu_cores || 1} vCPU · ${bn.min_ram_mb || 1024} MB RAM · MTU ${rec.mtu || 1400})`
            );
        }

        const blocks = rec.blocking_errors || [];
        const warns = rec.warnings || [];
        if (warnBox) {
            if (blocks.length > 0 || warns.length > 0) {
                warnBox.style.display = "block";
                warnBox.className = `wiz-advisory-box ${blocks.length > 0 ? "is-error" : "is-warn"}`;
                warnBox.innerHTML = [...blocks, ...warns].map(m => `<div>&bull; ${escapeHtml(m)}</div>`).join("");
            } else {
                warnBox.style.display = "none";
            }
        }
        if (btnDeploy) btnDeploy.disabled = blocks.length > 0;
    } catch (_) { }
}

async function handleDeployTunnelSubmit(e) {
    e.preventDefault();
    const errBox = document.getElementById("wizErrorBox");
    if (errBox) errBox.style.display = "none";

    const iranId = document.getElementById("wizIranNode")?.value || "";
    const kharejId = document.getElementById("wizKharejNode")?.value || "";
    if (!iranId || !kharejId || iranId === kharejId) {
        if (errBox) {
            errBox.textContent = "Source (Iran) and Destination (Kharej) servers must be different.";
            errBox.style.display = "block";
        }
        return;
    }

    const payload = {
        label: (document.getElementById("wizLabel")?.value || "").trim(),
        protocol: wizardProto,
        iran_node_id: iranId,
        kharej_node_id: kharejId,
        tunnel_id: parseInt(document.getElementById("wizTunnelId")?.value || "1", 10),
        iran_public_ip: (document.getElementById("wizIranIp")?.value || "").trim(),
        kharej_public_ip: (document.getElementById("wizKharejIp")?.value || "").trim(),
        subnet_prefix: (document.getElementById("wizSubnet")?.value || "").trim(),
        mtu: parseInt(document.getElementById("wizMtu")?.value || "1400", 10),
        port: parseInt(document.getElementById("wizPort")?.value || "1194", 10),
        gre_key: parseInt(document.getElementById("wizGreKey")?.value || "1", 10),
        local_spoof: (document.getElementById("wizLocalSpoof")?.value || "").trim(),
        remote_spoof: (document.getElementById("wizRemoteSpoof")?.value || "").trim(),
        mode: document.getElementById("wizEspMode")?.value || "xforwarder",
        psk: (document.getElementById("wizPsk")?.value || "").trim(),
        port_span: parseInt(document.getElementById("wizPortSpan")?.value || "1", 10),
        streams: parseInt(document.getElementById("wizStreams")?.value || "8", 10),
        race: parseInt(document.getElementById("wizRace")?.value || "1", 10),
        race_small: parseInt(document.getElementById("wizRaceSmall")?.value || "2", 10),
        stream_ttl: parseInt(document.getElementById("wizStreamTtl")?.value || "60", 10),
        obfs: document.getElementById("wizTcpObfs")?.value || "xor",
        ecmp_guard: parseInt(document.getElementById("wizEcmpGuard")?.value || "1", 10),
        direction: document.getElementById("wizDirection")?.value || "direct",
    };
    if (wizardProto === "backhaul") {
        payload.encapsulation = document.getElementById("wizBhEncap")?.value || "ipx";
        payload.ipx_profile = document.getElementById("wizBhIpxProfile")?.value || "udp";
        if (payload.encapsulation === "tcp") {
            payload.local_spoof = "";
            payload.remote_spoof = "";
        }
    }
    if (wizardProto === "xhttp_split") {
        payload.public_port = parseInt(document.getElementById("wizXhttpPublicPort")?.value || "443", 10);
        payload.upload_domain = (document.getElementById("wizXhttpUploadDomain")?.value || "").trim();
        payload.download_domain = (document.getElementById("wizXhttpDownloadDomain")?.value || "").trim();
        payload.download_port = parseInt(document.getElementById("wizXhttpDownloadPort")?.value || "8445", 10);
        payload.download_tls_name = (document.getElementById("wizXhttpDownloadTlsName")?.value || "").trim();
        payload.route_path = (document.getElementById("wizXhttpRoutePath")?.value || "/xhttp").trim();
        payload.inbound_target = (document.getElementById("wizXhttpInboundTarget")?.value || "127.0.0.1:19101").trim();
        payload.max_age = parseInt(document.getElementById("wizXhttpMaxAge")?.value || "300", 10);
        payload.prewarm = (document.getElementById("wizXhttpPrewarm")?.value || "1") === "1";
        payload.max_streams = parseInt(document.getElementById("wizXhttpMaxStreams")?.value || "0", 10);
        payload.cert_file = (document.getElementById("wizXhttpCertFile")?.value || "").trim();
        payload.key_file = (document.getElementById("wizXhttpKeyFile")?.value || "").trim();
        payload.front_cidrs = (document.getElementById("wizXhttpFrontCidrs")?.value || "").trim();

        const xConflict = checkXhttpLocalPortConflictClient(payload, payload.iran_node_id, payload.kharej_node_id, null);
        if (xConflict) {
            if (errBox) {
                errBox.textContent = xConflict;
                errBox.style.display = "block";
            }
            return;
        }
    }
    if (wizardProto === "esp_direct") {
        payload.encap = document.getElementById("wizEspEncap")?.value || "no";
        if (payload.encap === "yes") {
            const lp = parseInt(document.getElementById("wizEspLocalPort")?.value || "0", 10);
            const rp = parseInt(document.getElementById("wizEspRemotePort")?.value || "0", 10);
            if (lp >= 1 && lp <= 65535) payload.local_port = lp;
            if (rp >= 1 && rp <= 65535) payload.remote_port = rp;
        }
    }

    const deployBtn = document.getElementById("btnWizDeploy");
    const cancelBtn = document.getElementById("btnCancelTunnelWizard");
    if (deployBtn?.disabled) return;
    const prevTunnelKeys = new Set(cachedTunnels.map((tun, idx) => getTunnelPairKey(tun, idx)));
    setButtonBusy(deployBtn, true, t("tunnels.wiz_deploying", {}, "Starting Deployment..."));
    setModalLoading("tunnelWizardModal", true);
    if (cancelBtn) cancelBtn.disabled = true;

    try {
        const res = await fetch(`${API_BASE}/tunnels`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        const data = await parseJsonSafe(res);
        if (!res.ok || !data.ok || !data.job_id) {
            throw new Error(data.error || "Failed to start tunnel deployment");
        }
        const pollToken = beginModalJobTracking(
            "tunnelWizardModal",
            data.job_id,
            () => wizardJobPollTimer,
            () => { wizardJobPollTimer = null; }
        );
        document.getElementById("wizFormPane").style.display = "none";
        document.getElementById("wizProgressPane").style.display = "block";
        document.getElementById("btnWizDone").style.display = "none";
        const stepEl = document.getElementById("wizJobStep");
        if (stepEl) {
            stepEl.className = "wiz-job-status is-run";
            stepEl.innerHTML = `<span class="btn-spinner wiz-step-spinner"></span><span>${escapeHtml(t("tunnels.wiz_preparing", {}, "Preparing deployment on both servers..."))}</span>`;
        }
        const logEl = document.getElementById("wizJobLogs");
        if (logEl) logEl.innerHTML = "";
        pollTunnelDeploymentJob(data.job_id, prevTunnelKeys, pollToken);
    } catch (err) {
        if (errBox) {
            errBox.textContent = err.message;
            errBox.style.display = "block";
        }
    } finally {
        setModalLoading("tunnelWizardModal", false);
        setButtonBusy(deployBtn, false);
        if (deployBtn) deployBtn.textContent = t("tunnels.wiz_deploy", {}, "Deploy & Verify Tunnel");
        if (cancelBtn) cancelBtn.disabled = false;
    }
}

/** Polls an async modal deployment/rebuild job with bounded retry backoff on transient network errors. */
async function pollModalJobProgress(opts) {
    const {
        jobId, modalId, stepElId, logElId, doneBtnId, timerSetter,
        prevTunnelKeys = null, runningLabel = null, pollToken = "",
        retryCount = 0, maxRetries = 12,
    } = opts;
    if (!document.documentElement.classList.contains("pre-auth")) return;
    const modal = document.getElementById(modalId);
    if (modal && (!modal.classList.contains("show") || (pollToken && modal.dataset.pollToken !== pollToken))) return;
    const stepEl = document.getElementById(stepElId);
    const logEl = document.getElementById(logElId);
    const doneBtn = document.getElementById(doneBtnId);

    try {
        const res = await fetch(`${API_BASE}/tunnels/jobs/${encodeURIComponent(jobId)}`);
        if (res.status === 401 || !document.documentElement.classList.contains("pre-auth")) return;
        if (modal && (!modal.classList.contains("show") || (pollToken && modal.dataset.pollToken !== pollToken))) return;
        const data = await parseJsonSafe(res);
        if (!res.ok || !data.ok || !data.job) {
            const err = new Error(data.error || `Job lookup failed (HTTP ${res.status})`);
            err.retryable = isRetryableJobPollError(err, res, data);
            throw err;
        }
        const job = data.job;

        if (logEl) {
            logEl.innerHTML = (job.logs || []).map(l => `<div>&rsaquo; ${escapeHtml(l.msg)}</div>`).join("");
            logEl.scrollTop = logEl.scrollHeight;
        }

        if (job.status === "running") {
            if (stepEl) {
                const runTxt = runningLabel || t("tunnels.job_running", {}, "Deploying");
                stepEl.className = "wiz-job-status is-run";
                stepEl.innerHTML = `<span class="btn-spinner wiz-step-spinner"></span><span>${escapeHtml(`${runTxt}: ${job.step}`)}</span>`;
            }
            const tid = setTimeout(() => pollModalJobProgress({ ...opts, retryCount: 0 }), 850);
            if (typeof timerSetter === "function") timerSetter(tid);
        } else {
            if (modal) modal.dataset.jobPendingRefresh = "0";
            if (stepEl) {
                const diag = job.result?.diagnostics;
                if (job.status === "succeeded" && diag && diag.ok && diag.healthy === false) {
                    const firstWarn = Array.isArray(diag.diagnosis) && diag.diagnosis.length ? `: ${diag.diagnosis[0]}` : "";
                    stepEl.className = "wiz-job-status is-warn";
                    stepEl.innerHTML = `<span>${escapeHtml(`${t("tunnels.job_done_warn", {}, "Tunnel Deployed with Verification Warnings")}${firstWarn}`)}</span>`;
                } else if (job.status === "succeeded") {
                    stepEl.className = "wiz-job-status is-ok";
                    stepEl.innerHTML = `<span>${escapeHtml(t("tunnels.job_done", {}, "Tunnel Pair Active & Verified"))}</span>`;
                } else {
                    stepEl.className = "wiz-job-status is-err";
                    stepEl.innerHTML = `<span>${escapeHtml(`${t("tunnels.job_failed", {}, "Deployment Failed")}: ${job.error || "Unknown error"}`)}</span>`;
                }
            }
            if (doneBtn) doneBtn.style.display = "inline-flex";
            setCanvasLoadingState(true, t("tunnels.syncing_canvas", {}, "Syncing tunnels & topology..."));
            await loadTunnelsWorkspace(false, { prevTunnelKeys, force: true });
        }
    } catch (e) {
        if (!document.documentElement.classList.contains("pre-auth")) return;
        if (modal && (!modal.classList.contains("show") || (pollToken && modal.dataset.pollToken !== pollToken))) return;

        if (isRetryableJobPollError(e) && retryCount < maxRetries) {
            const nextRetry = retryCount + 1;
            const delayMs = Math.min(3500, 1000 + retryCount * 250);
            if (stepEl) {
                const retryMsg = t(
                    "tunnels.job_retrying",
                    { attempt: nextRetry, max: maxRetries },
                    `Connection interrupted — retrying (${nextRetry}/${maxRetries})...`
                );
                stepEl.className = "wiz-job-status is-run";
                stepEl.innerHTML = `<span class="btn-spinner wiz-step-spinner"></span><span>${escapeHtml(retryMsg)}</span>`;
            }
            const tid = setTimeout(() => pollModalJobProgress({ ...opts, retryCount: nextRetry }), delayMs);
            if (typeof timerSetter === "function") timerSetter(tid);
            return;
        }

        const msg = isRetryableJobPollError(e)
            ? t("tunnels.job_lost_conn", { err: e.message }, `Lost connection while monitoring job (${e.message}). Click Done to refresh tunnels.`)
            : e.message;
        if (stepEl) {
            stepEl.innerHTML = `<span>${escapeHtml(msg)}</span>`;
            stepEl.className = "wiz-job-status is-err";
        }
        if (doneBtn) doneBtn.style.display = "inline-flex";
        const prevFetchTs = lastTunnelsFetchTs;
        await loadTunnelsWorkspace(false, { prevTunnelKeys, force: true });
        // Only clear pending-refresh flag when the workspace fetch actually succeeded
        if (modal && lastTunnelsFetchTs > prevFetchTs) modal.dataset.jobPendingRefresh = "0";
    }
}

function pollTunnelDeploymentJob(jobId, prevTunnelKeys = null, pollToken = "") {
    return pollModalJobProgress({
        jobId,
        modalId: "tunnelWizardModal",
        stepElId: "wizJobStep",
        logElId: "wizJobLogs",
        doneBtnId: "btnWizDone",
        timerSetter: tid => { wizardJobPollTimer = tid; },
        prevTunnelKeys,
        pollToken,
    });
}

function applyHalfSpoofInputs(lsId, rsId, iranIp, rawTunnelId) {
    const tidRaw = parseInt(rawTunnelId || "1", 10);
    const octet = (Number.isFinite(tidRaw) && tidRaw >= 1 && tidRaw <= 254) ? tidRaw : 1;
    const lsEl = document.getElementById(lsId);
    const rsEl = document.getElementById(rsId);
    if (lsEl && iranIp) lsEl.value = String(iranIp).trim();
    if (rsEl) rsEl.value = `194.225.152.${octet}`;
}

function syncRebuildEspEncapVisibility() {
    const encapGroup = document.getElementById("rebEspEncapGroup");
    const isEsp = encapGroup && encapGroup.style.display !== "none";
    const encapVal = document.getElementById("rebEncap")?.value || "no";
    const portsGroup = document.getElementById("rebEspPortsGroup");
    const portGroup = document.getElementById("rebPortGroup");
    if (portsGroup) portsGroup.style.display = (isEsp && encapVal === "yes") ? "grid" : "none";
    if (portGroup && isEsp) portGroup.style.display = encapVal === "yes" ? "none" : "block";
}

function syncRebuildBackhaulVisibility() {
    const bhGroup = document.getElementById("rebBackhaulGroup");
    if (!bhGroup || bhGroup.style.display === "none") return;
    const isIpx = (document.getElementById("rebBhEncap")?.value || "ipx") === "ipx";
    const profGroup = document.getElementById("rebBhIpxProfileGroup");
    if (profGroup) profGroup.style.display = isIpx ? "block" : "none";
    const spoofGroup = document.getElementById("rebSpoofGroup");
    if (spoofGroup) spoofGroup.style.display = isIpx ? "block" : "none";
}

export function closeRebuildTunnelModal() {
    rebuildTargetIdx = -1;
    closeJobProgressModal("rebuildTunnelModal", () => rebuildJobPollTimer, () => { rebuildJobPollTimer = null; });
}

export function openRebuildTunnelModal(idx) {
    const tun = cachedTunnels[idx];
    const modal = document.getElementById("rebuildTunnelModal");
    if (!tun || !modal) return;
    if (pendingTunnelActions.has(getTunnelPairKey(tun, idx))) return;
    rebuildTargetIdx = idx;

    const ir = tun.iran;
    const kh = tun.kharej;
    const isPaired = Boolean(ir && kh);
    const isEsp = tun.protocol === "esp_direct";
    const isTcp = tun.protocol === "tcp_tun";
    const isUdpRot = tun.protocol === "udp_rotate";
    const isBh = tun.protocol === "backhaul";
    const isXhttp = tun.protocol === "xhttp_split";
    const isSpoofable = tun.protocol === "gre_fou" || tun.protocol === "ipip_fou" || isTcp || isUdpRot || isBh;
    const rebDirEl = document.getElementById("rebDirectionGroup");
    if (rebDirEl) rebDirEl.style.display = (isEsp || isTcp || isUdpRot || isBh) ? "block" : "none";
    const rebDirSel = document.getElementById("rebDirection");
    if (rebDirSel) rebDirSel.value = (tun.direction || ir?.direction || kh?.direction || "direct").toLowerCase();

    document.getElementById("rebFormPane").style.display = "block";
    document.getElementById("rebProgressPane").style.display = "none";
    const errBox = document.getElementById("rebErrorBox");
    if (errBox) {
        errBox.style.display = isPaired ? "none" : "block";
        errBox.textContent = isPaired ? "" : t("tunnels.reb_unpaired_warn", {}, "Rebuild requires both Iran and Kharej servers to be registered and paired.");
    }

    const summaryEl = document.getElementById("rebSummaryBox");
    if (summaryEl) {
        const irName = ir ? (getNodeById(ir.node_id)?.label || ir.node_id) : "--";
        const khName = kh ? (getNodeById(kh.node_id)?.label || kh.node_id) : "--";
        summaryEl.textContent = `${tun.protocol_name || tun.protocol} #${ir?.id || kh?.id || "?"} · ${irName} ↔ ${khName} (${tun.subnet_prefix ? `${tun.subnet_prefix}.0/30` : "--"})`;
    }

    document.getElementById("rebMtu").value = String(tun.mtu || 1400);
    document.getElementById("rebPort").value = String(tun.port || 4501);
    document.getElementById("rebPortGroup").style.display = isEsp ? "none" : (tun.port ? "block" : "none");
    document.getElementById("rebEspEncapGroup").style.display = isEsp ? "block" : "none";
    const rebSpoofGroup = document.getElementById("rebSpoofGroup");
    if (rebSpoofGroup) rebSpoofGroup.style.display = isSpoofable ? "block" : "none";
    const rebTcpGroup = document.getElementById("rebTcpTunGroup");
    if (rebTcpGroup) rebTcpGroup.style.display = isTcp ? "grid" : "none";
    const rebBhGroup = document.getElementById("rebBackhaulGroup");
    if (rebBhGroup) rebBhGroup.style.display = isBh ? "grid" : "none";
    if (isBh) {
        const rebBhEncap = document.getElementById("rebBhEncap");
        if (rebBhEncap) rebBhEncap.value = (tun.encapsulation || ir?.encapsulation || "ipx").toLowerCase();
        const rebBhProf = document.getElementById("rebBhIpxProfile");
        if (rebBhProf) rebBhProf.value = (tun.ipx_profile || ir?.ipx_profile || "udp").toLowerCase();
        syncRebuildBackhaulVisibility();
    }
    const rebXhttpGroup = document.getElementById("rebXhttpSplitGroup");
    if (rebXhttpGroup) rebXhttpGroup.style.display = isXhttp ? "block" : "none";
    if (isXhttp) {
        const setRX = (id, v) => {
            const el = document.getElementById(id);
            if (el) el.value = v !== undefined && v !== null ? String(v) : "";
        };
        setRX("rebXhttpUploadDomain", tun.upload_domain || ir?.upload_domain || "");
        setRX("rebXhttpPublicPort", tun.public_port || ir?.public_port || 443);
        setRX("rebXhttpDownloadDomain", tun.download_domain || ir?.download_domain || kh?.download_domain || "");
        setRX("rebXhttpDownloadPort", tun.download_port || kh?.download_port || ir?.download_port || 8445);
        setRX("rebXhttpDownloadTlsName", tun.download_tls_name || ir?.download_tls_name || kh?.download_tls_name || "");
        setRX("rebXhttpRoutePath", tun.route_path || ir?.route_path || kh?.route_path || "/xhttp");
        setRX("rebXhttpInboundTarget", tun.inbound_target || kh?.inbound_target || "127.0.0.1:19101");
        setRX("rebXhttpMaxAge", tun.max_age ?? ir?.max_age ?? 300);
        setRX("rebXhttpPrewarm", (tun.prewarm ?? ir?.prewarm ?? true) ? "1" : "0");
        setRX("rebXhttpMaxStreams", tun.max_streams ?? ir?.max_streams ?? 0);
        setRX("rebXhttpCertFile", tun.cert_file || ir?.cert_file || "");
        setRX("rebXhttpKeyFile", tun.key_file || ir?.key_file || "");
        setRX("rebXhttpFrontCidrs", tun.front_cidrs || ir?.front_cidrs || kh?.front_cidrs || "");
    }

    if (isEsp) {
        const curEncap = (tun.encap || ir?.encap) === "yes" ? "yes" : "no";
        document.getElementById("rebEncap").value = curEncap;
        document.getElementById("rebLocalPort").value = curEncap === "yes" && (tun.local_port || ir?.local_port) ? String(tun.local_port || ir?.local_port) : "";
        document.getElementById("rebRemotePort").value = "";
        syncRebuildEspEncapVisibility();
    } else {
        document.getElementById("rebEspPortsGroup").style.display = "none";
    }

    if (isSpoofable) {
        const curLs = String(tun.local_spoof || ir?.local_spoof || "").trim();
        const curRs = String(tun.remote_spoof || ir?.remote_spoof || "").trim();
        const irReal = String(ir?.local_real || "").trim();
        const khReal = String(kh?.local_real || ir?.remote_real || "").trim();
        const hasCustomSpoof = Boolean((curLs && irReal && curLs !== irReal) || (curRs && khReal && curRs !== khReal));
        const lsEl = document.getElementById("rebLocalSpoof");
        const rsEl = document.getElementById("rebRemoteSpoof");
        if (lsEl) lsEl.value = hasCustomSpoof ? curLs : "";
        if (rsEl) {
            const tidNum = Math.min(254, Math.max(1, parseInt(ir?.id || "1", 10) || 1));
            rsEl.placeholder = `e.g. 194.225.152.${tidNum}`;
            rsEl.value = hasCustomSpoof ? curRs : "";
        }
    }

    if (isTcp) {
        const setVal = (id, v) => {
            const el = document.getElementById(id);
            if (el) el.value = String(v);
        };
        setVal("rebPortSpan", tun.port_span ?? ir?.port_span ?? 1);
        setVal("rebStreams", tun.streams ?? ir?.streams ?? 8);
        setVal("rebRace", tun.race ?? ir?.race ?? 1);
        setVal("rebRaceSmall", tun.race_small ?? ir?.race_small ?? 2);
        setVal("rebStreamTtl", tun.stream_ttl ?? ir?.stream_ttl ?? 0);
        setVal("rebTcpObfs", tun.obfs || ir?.obfs || "none");
        setVal("rebEcmpGuard", tun.ecmp_guard ?? ir?.ecmp_guard ?? 1);
    }

    const submitBtn = document.getElementById("btnConfirmRebuildTunnel");
    if (submitBtn) submitBtn.disabled = !isPaired;
    modal.classList.add("show");
}

async function handleRebuildTunnelSubmit(e) {
    e.preventDefault();
    const tun = cachedTunnels[rebuildTargetIdx];
    const errBox = document.getElementById("rebErrorBox");
    if (!tun || !tun.iran || !tun.kharej) return;
    if (errBox) errBox.style.display = "none";

    const payload = {
        action: "rebuild",
        async: true,
        pair_id: tun.pair_id,
        protocol: tun.protocol,
        iran: { node_id: tun.iran.node_id, id: tun.iran.id },
        kharej: { node_id: tun.kharej.node_id, id: tun.kharej.id },
    };
    const mtuVal = parseInt(document.getElementById("rebMtu")?.value || "0", 10);
    if (mtuVal >= 1200 && mtuVal <= 1472) payload.mtu = mtuVal;
    const portVal = parseInt(document.getElementById("rebPort")?.value || "0", 10);
    if (portVal >= 1 && portVal <= 65535 && (tun.protocol !== "esp_direct" || document.getElementById("rebEncap")?.value !== "yes")) {
        payload.port = portVal;
    }
    if (tun.protocol === "esp_direct") {
        payload.encap = document.getElementById("rebEncap")?.value || "no";
        if (payload.encap === "yes") {
            const lp = parseInt(document.getElementById("rebLocalPort")?.value || "0", 10);
            const rp = parseInt(document.getElementById("rebRemotePort")?.value || "0", 10);
            if (lp >= 1 && lp <= 65535) payload.local_port = lp;
            if (rp >= 1 && rp <= 65535) payload.remote_port = rp;
        }
    }
    if (tun.protocol === "gre_fou" || tun.protocol === "ipip_fou" || tun.protocol === "tcp_tun" || tun.protocol === "udp_rotate" || tun.protocol === "backhaul") {
        payload.local_spoof = (document.getElementById("rebLocalSpoof")?.value || "").trim();
        payload.remote_spoof = (document.getElementById("rebRemoteSpoof")?.value || "").trim();
    }
    if (tun.protocol === "esp_direct" || tun.protocol === "tcp_tun" || tun.protocol === "udp_rotate" || tun.protocol === "backhaul") {
        payload.direction = document.getElementById("rebDirection")?.value || "direct";
    }
    if (tun.protocol === "backhaul") {
        payload.encapsulation = document.getElementById("rebBhEncap")?.value || "ipx";
        payload.ipx_profile = document.getElementById("rebBhIpxProfile")?.value || "udp";
        if (payload.encapsulation === "tcp") {
            payload.local_spoof = "";
            payload.remote_spoof = "";
        }
    }
    if (tun.protocol === "xhttp_split") {
        const pp = parseInt(document.getElementById("rebXhttpPublicPort")?.value || "443", 10);
        if (pp >= 1 && pp <= 65535) payload.public_port = pp;
        const dp = parseInt(document.getElementById("rebXhttpDownloadPort")?.value || "8445", 10);
        if (dp >= 1 && dp <= 65535) payload.download_port = dp;
        payload.upload_domain = (document.getElementById("rebXhttpUploadDomain")?.value || "").trim();
        payload.download_domain = (document.getElementById("rebXhttpDownloadDomain")?.value || "").trim();
        payload.download_tls_name = (document.getElementById("rebXhttpDownloadTlsName")?.value || "").trim();
        payload.route_path = (document.getElementById("rebXhttpRoutePath")?.value || "/xhttp").trim();
        payload.inbound_target = (document.getElementById("rebXhttpInboundTarget")?.value || "127.0.0.1:19101").trim();
        const ma = parseInt(document.getElementById("rebXhttpMaxAge")?.value || "300", 10);
        if (Number.isFinite(ma)) payload.max_age = ma;
        payload.prewarm = (document.getElementById("rebXhttpPrewarm")?.value || "1") === "1";
        const ms = parseInt(document.getElementById("rebXhttpMaxStreams")?.value || "0", 10);
        if (Number.isFinite(ms)) payload.max_streams = ms;
        payload.cert_file = (document.getElementById("rebXhttpCertFile")?.value || "").trim();
        payload.key_file = (document.getElementById("rebXhttpKeyFile")?.value || "").trim();
        payload.front_cidrs = (document.getElementById("rebXhttpFrontCidrs")?.value || "").trim();

        const xConflict = checkXhttpLocalPortConflictClient(
            { ...tun, ...payload },
            tun.iran?.node_id || "",
            tun.kharej?.node_id || "",
            tun.iran?.id || tun.kharej?.id || null
        );
        if (xConflict) {
            if (errBox) {
                errBox.textContent = xConflict;
                errBox.style.display = "block";
            }
            return;
        }
    }
    if (tun.protocol === "tcp_tun") {
        const spanVal = parseInt(document.getElementById("rebPortSpan")?.value || "1", 10);
        const sVal = parseInt(document.getElementById("rebStreams")?.value || "0", 10);
        const rVal = parseInt(document.getElementById("rebRace")?.value || "0", 10);
        const rsVal = parseInt(document.getElementById("rebRaceSmall")?.value || "0", 10);
        const ttlVal = parseInt(document.getElementById("rebStreamTtl")?.value || "0", 10);
        if (spanVal >= 1 && spanVal <= 32) payload.port_span = spanVal;
        if (sVal >= 1 && sVal <= 16) payload.streams = sVal;
        if (rVal >= 1 && rVal <= 4) payload.race = rVal;
        if (rsVal >= 1 && rsVal <= 6) payload.race_small = rsVal;
        if (Number.isFinite(ttlVal) && ttlVal >= 0 && ttlVal <= 3600) payload.stream_ttl = ttlVal;
        payload.obfs = document.getElementById("rebTcpObfs")?.value || "none";
        payload.ecmp_guard = parseInt(document.getElementById("rebEcmpGuard")?.value || "1", 10);
    }

    const submitBtn = document.getElementById("btnConfirmRebuildTunnel");
    const cancelBtn = document.getElementById("btnCancelRebuildTunnel");
    setButtonBusy(submitBtn, true, t("tunnels.rebuilding_btn", {}, "Rebuilding..."));
    setModalLoading("rebuildTunnelModal", true);
    if (cancelBtn) cancelBtn.disabled = true;

    try {
        const res = await fetch(`${API_BASE}/tunnels/action`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        const data = await parseJsonSafe(res);
        if (!res.ok || !data.ok || !data.job_id) {
            throw new Error(data.error || "Failed to start tunnel rebuild");
        }
        const pollToken = beginModalJobTracking(
            "rebuildTunnelModal",
            data.job_id,
            () => rebuildJobPollTimer,
            () => { rebuildJobPollTimer = null; }
        );
        document.getElementById("rebFormPane").style.display = "none";
        document.getElementById("rebProgressPane").style.display = "block";
        document.getElementById("btnRebDone").style.display = "none";
        const stepEl = document.getElementById("rebJobStep");
        if (stepEl) {
            stepEl.className = "wiz-job-status is-run";
            stepEl.innerHTML = `<span class="btn-spinner wiz-step-spinner"></span><span>${escapeHtml(t("tunnels.rebuilding_btn", {}, "Rebuilding..."))}</span>`;
        }
        const logEl = document.getElementById("rebJobLogs");
        if (logEl) logEl.innerHTML = "";
        pollModalJobProgress({
            jobId: data.job_id,
            modalId: "rebuildTunnelModal",
            stepElId: "rebJobStep",
            logElId: "rebJobLogs",
            doneBtnId: "btnRebDone",
            timerSetter: tid => { rebuildJobPollTimer = tid; },
            runningLabel: t("tunnels.rebuilding_btn", {}, "Rebuilding"),
            pollToken,
        });
    } catch (err) {
        if (errBox) {
            errBox.textContent = err.message;
            errBox.style.display = "block";
        }
    } finally {
        setModalLoading("rebuildTunnelModal", false);
        setButtonBusy(submitBtn, false);
        if (submitBtn) submitBtn.textContent = t("tunnels.reb_btn", {}, "Rebuild Tunnel");
        if (cancelBtn) cancelBtn.disabled = false;
    }
}

// ── Tunnel Actions & End-to-End Testing ─────────────────────────────────────

/** Polls an asynchronous tunnel action job until completion or bounded deadline. */
async function pollTunnelActionJob(jobId) {
    const deadline = Date.now() + 150000;
    let consecutiveErrors = 0;
    const maxTransientErrors = 10;
    while (Date.now() < deadline) {
        await new Promise(resolve => setTimeout(resolve, 650));
        if (!document.documentElement.classList.contains("pre-auth")) {
            return { authExpired: true };
        }
        try {
            const res = await fetch(`${API_BASE}/tunnels/jobs/${encodeURIComponent(jobId)}`);
            if (res.status === 401 || !document.documentElement.classList.contains("pre-auth")) {
                return { authExpired: true };
            }
            const data = await parseJsonSafe(res);
            if (!res.ok || !data.ok || !data.job) {
                const err = new Error(data.error || "Failed to read tunnel action status");
                err.retryable = isRetryableJobPollError(err, res, data);
                throw err;
            }
            consecutiveErrors = 0;
            const job = data.job;
            if (job.status === "succeeded") {
                return job;
            }
            if (job.status === "failed") {
                const failErr = new Error(job.error || "Tunnel action failed");
                failErr.retryable = false;
                throw failErr;
            }
        } catch (err) {
            if (isRetryableJobPollError(err) && consecutiveErrors < maxTransientErrors) {
                consecutiveErrors += 1;
                await new Promise(resolve => setTimeout(resolve, Math.min(2500, 600 * consecutiveErrors)));
                continue;
            }
            throw err;
        }
    }
    throw new Error("Tunnel action timed out while waiting for server response");
}

/** Executes a lifecycle action (restart, optimize, delete) via async job and refreshes the workspace. */
export async function triggerTunnelAction(idx, action) {
    const tun = cachedTunnels[idx];
    if (!tun) return;
    const actionKey = String(tun.pair_id || `${tun.protocol || "tun"}:${idx}`);
    if (pendingTunnelActions.has(actionKey)) return;

    if (action === "delete") {
        const ok = await askConfirm(
            t("tunnels.delete_title", {}, "Delete Tunnel?"),
            t("tunnels.delete_msg", { label: tun.label }, `This will stop and uninstall '${tun.label}' from its endpoint server(s).`),
            {
                confirmText: t("tunnels.btn_delete", {}, "Delete"),
                variant: "danger",
            }
        );
        if (!ok || pendingTunnelActions.has(actionKey)) return;
    }

    pendingTunnelActions.add(actionKey);
    setTunnelActionButtonsBusy(idx, action, true);
    const visualCls = action === "delete" ? "is-pending-delete" : "is-busy";
    const visualEls = setTunnelVisualState(idx, actionKey, visualCls, true);
    showToast(t("tunnels.action_running", { action }, `Running '${action}'...`), "info");

    let succeeded = false;
    try {
        const res = await fetch(`${API_BASE}/tunnels/action`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                action,
                async: true,
                pair_id: tun.pair_id,
                protocol: tun.protocol,
                iran: tun.iran ? { node_id: tun.iran.node_id, id: tun.iran.id } : null,
                kharej: tun.kharej ? { node_id: tun.kharej.node_id, id: tun.kharej.id } : null,
            }),
        });
        const data = await parseJsonSafe(res);
        if (!res.ok || !data.ok) throw new Error(data.error || "Tunnel action failed");
        let actionResult = data;
        if (res.status === 202 && data.job_id) {
            const job = await pollTunnelActionJob(data.job_id);
            if (job?.authExpired) return;
            actionResult = job?.result || {};
        }
        succeeded = true;
        if (action === "delete") {
            const escKey = CSS.escape(String(actionKey));
            await animateSmoothExit(visualEls, `path[data-wire-tun="${escKey}"]`);
            setCanvasLoadingState(true, t("tunnels.syncing_canvas", {}, "Updating topology..."));
        }
        const extraNotes = [actionResult?.auto_port_note, actionResult?.auto_encap_note].filter(Boolean).join(" ");
        const doneMsg = extraNotes || t("tunnels.action_done", { action }, `Tunnel '${action}' completed`);
        showToast(doneMsg, "success");
    } catch (e) {
        setTunnelVisualState(idx, actionKey, visualCls, false);
        showToast(e.message || "Tunnel action failed", "error");
    } finally {
        pendingTunnelActions.delete(actionKey);
        setTunnelActionButtonsBusy(idx, action, false);
        if (succeeded || action === "delete") {
            await loadTunnelsWorkspace(false, { force: true });
        }
    }
}

export async function runTunnelTest(idx) {
    const tun = cachedTunnels[idx];
    if (!tun) return;
    const modal = document.getElementById("tunnelTestModal");
    const bodyEl = document.getElementById("tunnelTestBody");
    const titleEl = document.getElementById("tunnelTestTitle");
    if (!modal || !bodyEl) return;

    if (titleEl) titleEl.textContent = `${t("tunnels.test_title", {}, "Tunnel Diagnostics")}: ${tun.label}`;
    bodyEl.innerHTML = `<div class="tunnels-loading-state">${escapeHtml(t("tunnels.testing_msg", {}, "Testing systemd units, kernel handshake, ICMP burst & PMTU..."))}</div>`;
    modal.classList.add("show");

    try {
        const res = await fetch(`${API_BASE}/tunnels/test`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                protocol: tun.protocol,
                iran: tun.iran,
                kharej: tun.kharej,
            }),
        });
        const data = await res.json();
        if (!res.ok || !data.ok) throw new Error(data.error || "Test failed");
        setTimeout(() => window.dispatchEvent(new CustomEvent("xfwd:refresh-status")), 350);

        const checksHtml = (data.checks || []).map(c => {
            if (c.error) {
                return `<div class="tun-check-card is-fail"><strong>${escapeHtml(c.side)}</strong>: ${escapeHtml(c.error)}</div>`;
            }
            const lat = c.latency_ms !== null && c.latency_ms !== undefined ? `${c.latency_ms} ms` : "--";
            const jit = c.jitter_ms !== null && c.jitter_ms !== undefined ? `${c.jitter_ms} ms` : "--";
            return `
            <div class="tun-check-card ${c.ok ? "is-ok" : "is-fail"}">
                <div class="tun-check-head">
                    <strong>${escapeHtml(c.side)} (${escapeHtml(c.ifname)})</strong>
                    <span class="tunnel-state-pill ${c.ok ? "badge-up" : "badge-down"}">${c.ok ? "HEALTHY" : "ISSUE"}</span>
                </div>
                <div class="tun-check-metrics font-mono ltr-mono">
                    <span>Service: ${c.service_active ? "OK" : "DOWN"}</span>
                    <span>Link: ${c.link_up ? "UP" : "DOWN"}</span>
                    <span>Handshake: ${c.protocol_ready ? "OK" : "FAIL"}</span>
                    <span>PMTU ${c.mtu}: ${c.pmtu_ok ? "OK" : "DROP"}</span>
                    <span>RTT: ${escapeHtml(lat)}</span>
                    <span>Jitter: ${escapeHtml(jit)}</span>
                    <span>Loss: ${escapeHtml(String(c.loss_pct))}%</span>
                </div>
            </div>`;
        }).join("");

        const diagHtml = (data.diagnosis || []).length > 0
            ? `<div class="tun-diag-box">${data.diagnosis.map(d => `<div>&bull; ${escapeHtml(d)}</div>`).join("")}</div>`
            : `<div class="tun-diag-ok">${escapeHtml(t("tunnels.test_all_good", {}, "All control-plane, tunnel ICMP, and PMTU fragmentation checks passed."))}</div>`;

        bodyEl.innerHTML = checksHtml + diagHtml;
    } catch (e) {
        bodyEl.innerHTML = `<div class="tun-diag-box">${escapeHtml(e.message)}</div>`;
    }
}

export function closeTunnelTestModal() {
    document.getElementById("tunnelTestModal")?.classList.remove("show");
}

function renderTunnelSpecEndpointCard(roleTitle, ep, protocol) {
    const isSpoofable = protocol === "tcp_tun" || protocol === "udp_rotate" || protocol === "gre_fou" || protocol === "ipip_fou" || protocol === "backhaul";
    const epStatusCls = !ep.present
        ? "badge-muted"
        : ((ep.status === "active" && ep.linkUp) ? "badge-up" : (ep.status === "active" ? "badge-warn" : "badge-down"));
    const epStatusText = !ep.present
        ? t("tunnels.unpaired_side", {}, "External / Unpaired")
        : `${ep.status.toUpperCase()} · ${ep.linkUp ? "LINK UP" : "LINK DOWN"}`;

    return `
    <div class="tun-spec-ep-card ${ep.present ? "" : "is-unpaired"}">
        <div class="tun-spec-ep-head">
            <div>
                <div class="tun-spec-ep-role">${escapeHtml(roleTitle)}</div>
                <div class="tun-spec-ep-node" title="${escapeHtml(ep.nodeLabel)}">${escapeHtml(ep.nodeLabel)}</div>
            </div>
            <span class="tunnel-state-pill ${epStatusCls}">${escapeHtml(epStatusText)}</span>
        </div>
        <div class="tun-spec-ep-rows">
            <div class="tun-spec-ep-row">
                <span class="tun-spec-k">${escapeHtml(t("tunnels.details_iface", {}, "Interface"))}</span>
                <span class="tun-spec-v font-mono ltr-mono">${escapeHtml(ep.ifname)}</span>
            </div>
            <div class="tun-spec-ep-row">
                <span class="tun-spec-k">${escapeHtml(t("tunnels.details_tun_ip", {}, "Tunnel IP"))}</span>
                <span class="tun-spec-v font-mono ltr-mono">${escapeHtml(ep.localTun)}</span>
            </div>
            <div class="tun-spec-ep-row">
                <span class="tun-spec-k">${escapeHtml(t("tunnels.details_real_ip", {}, "Public IP"))}</span>
                <span class="tun-spec-v font-mono ltr-mono">${escapeHtml(ep.realIp)}${ep.ifWan ? ` (${escapeHtml(ep.ifWan)})` : ""}</span>
            </div>
            ${isSpoofable ? `
            <div class="tun-spec-ep-row">
                <span class="tun-spec-k">${escapeHtml(t("tunnels.details_spoof_ip", {}, "Spoof IP"))}</span>
                <span class="tun-spec-v font-mono ltr-mono ${ep.customSpoof ? "is-highlight" : ""}">${escapeHtml(ep.spoofIp)}${ep.customSpoof ? ` · ${escapeHtml(t("tunnels.details_spoof_active", {}, "Spoofed"))}` : ""}</span>
            </div>` : ""}
            <div class="tun-spec-ep-row">
                <span class="tun-spec-k">${escapeHtml(t("tunnels.details_service", {}, "Service"))}</span>
                <span class="tun-spec-v font-mono ltr-mono">${escapeHtml(ep.service)}</span>
            </div>
        </div>
    </div>`;
}

function renderTunnelDetailsModalBody(tun) {
    const bodyEl = document.getElementById("tunnelDetailsBody");
    const titleEl = document.getElementById("tunnelDetailsTitle");
    const subEl = document.getElementById("tunnelDetailsSub");
    const rebuildBtn = document.getElementById("btnDetailsRebuildTunnel");
    if (!bodyEl || !tun) return;

    const model = buildTunnelSpecModel(tun, id => getNodeById(id));
    if (titleEl) {
        titleEl.textContent = `${model.protocolName} · ${model.ifname}${tun.label ? ` (${tun.label})` : ""}`;
    }
    if (subEl) {
        subEl.textContent = t(
            "tunnels.details_sub_named",
            { id: model.tunnelId || "?", subnet: model.subnet, mtu: model.mtu },
            `Tunnel #${model.tunnelId || "?"} · ${model.subnet} · MTU ${model.mtu}`
        );
    }
    if (rebuildBtn) {
        rebuildBtn.disabled = !model.paired;
        rebuildBtn.title = model.paired ? "" : t("tunnels.reb_unpaired_warn", {}, "Rebuild requires both Iran and Kharej servers to be registered and paired.");
    }

    const stCls = !model.paired
        ? "badge-muted"
        : (model.status === "up" ? "badge-up" : (model.status === "degraded" ? "badge-warn" : "badge-down"));
    const stText = !model.paired
        ? t("tunnels.unreg_badge", {}, "UNREGISTERED")
        : String(model.status || "down").toUpperCase();
    const sourceText = model.source === "managed"
        ? t("tunnels.src_panel", {}, "Panel")
        : t("tunnels.src_discovered", {}, "Discovered");

    const specsHtml = model.specs.map(item => `
        <div class="tun-spec-cell ${item.highlight ? "is-highlight" : ""}">
            <div class="tun-spec-cell-label">${escapeHtml(item.label)}</div>
            <div class="tun-spec-cell-val ${item.mono ? "font-mono ltr-mono" : ""}">${escapeHtml(item.value)}</div>
        </div>`).join("");

    bodyEl.innerHTML = `
        <div class="tun-spec-overview">
            <div class="tun-spec-overview-badges">
                <span class="tunnel-proto-tag">${escapeHtml(model.protocolName)}</span>
                <span class="tunnel-state-pill ${stCls}">${escapeHtml(stText)}</span>
                <span class="tunnel-source-tag ${model.source === "managed" ? "src-managed" : "src-discovered"}">${escapeHtml(sourceText)}</span>
                ${model.hasSpoof ? `<span class="tun-spoof-pill">${escapeHtml(model.isHalfSpoof ? "Half-Spoof" : t("tunnels.details_spoof_active", {}, "Spoofed"))}</span>` : ""}
            </div>
            <div class="tun-spec-overview-meta font-mono ltr-mono">
                <span>ID #${escapeHtml(String(model.tunnelId || "--"))}</span>
                <span>&middot;</span>
                <span>${escapeHtml(model.subnet)}</span>
                <span>&middot;</span>
                <span>MTU ${escapeHtml(String(model.mtu))}</span>
            </div>
        </div>

        <div class="tun-spec-section-title">${escapeHtml(t("tunnels.details_cfg_heading", {}, "Selected Protocol & Anti-DPI Settings"))}</div>
        <div class="tun-spec-grid">${specsHtml}</div>

        <div class="tun-spec-section-title">${escapeHtml(t("tunnels.details_endpoints_heading", {}, "Tunnel Endpoints"))}</div>
        <div class="tun-spec-ep-grid">
            ${renderTunnelSpecEndpointCard(t("tunnels.role_iran", {}, "Iran / Relay"), model.endpoints.iran, model.protocol)}
            ${renderTunnelSpecEndpointCard(t("tunnels.role_kharej", {}, "Kharej / Exit"), model.endpoints.kharej, model.protocol)}
        </div>
    `;
    const linkBox = document.getElementById("tunnelDetailsXhttpLinkBox");
    if (linkBox) {
        linkBox.style.display = model.protocol === "xhttp_split" ? "block" : "none";
        const outBox = document.getElementById("xhttpLinkOutput");
        const errBox = document.getElementById("xhttpLinkErr");
        if (outBox) outBox.style.display = "none";
        if (errBox) errBox.style.display = "none";
    }
}

/** Resolves the live tunnel entry for an open Details modal cleanly across workspace refreshes. */
function resolveDetailsTarget() {
    if (detailsTargetKey) {
        const foundIdx = cachedTunnels.findIndex((item, i) => getTunnelPairKey(item, i) === detailsTargetKey);
        if (foundIdx >= 0) {
            detailsTargetIdx = foundIdx;
            return { idx: foundIdx, tun: cachedTunnels[foundIdx] };
        }
    }
    if (Number.isInteger(detailsTargetIdx) && detailsTargetIdx >= 0 && cachedTunnels[detailsTargetIdx]) {
        return { idx: detailsTargetIdx, tun: cachedTunnels[detailsTargetIdx] };
    }
    return { idx: -1, tun: null };
}

/** Opens the detailed configuration & live specs modal for any selected tunnel pair or CLI tunnel. */
export function openTunnelDetailsModal(idx) {
    if (!Number.isInteger(idx) || idx < 0) return;
    const tun = cachedTunnels[idx];
    const modal = document.getElementById("tunnelDetailsModal");
    if (!tun || !modal) return;
    detailsTargetIdx = idx;
    detailsTargetKey = getTunnelPairKey(tun, idx);
    renderTunnelDetailsModalBody(tun);
    modal.classList.add("show");
}

/** Closes the Tunnel Configuration & Specs modal and resets its active selection key. */
export function closeTunnelDetailsModal() {
    detailsTargetIdx = -1;
    detailsTargetKey = "";
    document.getElementById("tunnelDetailsModal")?.classList.remove("show");
}

export function useTunnelInPortRule(idx) {
    const tun = cachedTunnels[idx];
    if (!tun || !tun.iran) return;
    const ir = tun.iran;
    const targetIp = (ir.remote_tun || "").trim();
    const isEsp = tun.protocol === "esp_direct";

    switchSection("rules", { pushHistory: true });
    openAddRuleModal();
    prefillRuleModalFromTunnel({
        type: isEsp ? "nftables_dsr_synack" : "nftables",
        target: targetIp,
        tunnel_iface: ir.ifname,
        spoof_ip: isEsp ? (ir.local_real || "") : "",
        comment: tun.label || `${tun.protocol} (${ir.ifname})`,
    });
}

function checkXhttpLocalPortConflictClient(cfg, iranNodeId, kharejNodeId, excludeTunnelId = null) {
    const localChecks = [];
    if (iranNodeId === "primary") {
        const pp = Number(cfg.public_port) || 443;
        localChecks.push(["Iran Public HTTPS Port", pp]);
    }
    if (kharejNodeId === "primary") {
        const bp = Number(cfg.port) || 9443;
        const dp = Number(cfg.download_port) || 0;
        localChecks.push(["Backhaul mTLS Port", bp]);
        if (dp > 0) localChecks.push(["Kharej Download HTTPS Port", dp]);
    }
    if (localChecks.length === 0) return null;

    const panelPort = (typeof window !== "undefined" && window.location && window.location.port)
        ? (parseInt(window.location.port, 10) || 0)
        : 0;
    const relays = Array.isArray(lastNetwork?.xhttp_relays) ? lastNetwork.xhttp_relays : [];

    for (const [label, port] of localChecks) {
        if (!Number.isInteger(port) || port < 1 || port > 65535) continue;
        if (port === 22) return `${label} (${port}) conflicts with SSH (port 22).`;
        if (panelPort > 0 && port === panelPort) return `${label} (${port}) conflicts with the XForwarder Web Dashboard port (${panelPort}).`;
        const ruleOverlap = findConflictingInboundRule({ start: port, end: port }, [], currentRules, null);
        if (ruleOverlap) {
            const rl = ruleOverlap.port_range || ruleOverlap.port || ruleOverlap.id;
            return `${label} (${port}) overlaps with existing Port Rule :${rl}. Exclude or remove that rule first.`;
        }
        for (const rel of relays) {
            if (excludeTunnelId !== null && Number(rel.id) === Number(excludeTunnelId)) continue;
            const relPorts = rel.role === "kharej"
                ? [Number(rel.port) || 0, Number(rel.download_port) || 0]
                : [Number(rel.public_port) || 0];
            if (relPorts.includes(port)) {
                return `${label} (${port}) is already used by XHTTP-SPLIT relay #${rel.id}.`;
            }
        }
    }
    return null;
}

async function openXhttpRelayModalById(tid, modalMode) {
    switchSection("tunnels", { pushHistory: true });
    if (!hasCompletedTunnelsLoad || cachedTunnels.length === 0) {
        await loadTunnelsWorkspace(false);
    }
    const targetId = Number(tid);
    const idx = cachedTunnels.findIndex(tun =>
        tun && tun.protocol === "xhttp_split"
        && (Number(tun.iran?.id) === targetId || Number(tun.kharej?.id) === targetId)
    );
    if (idx < 0) {
        showToast("XHTTP-SPLIT tunnel pair not found yet — click Scan Servers to refresh.", "error");
        return;
    }
    if (modalMode === "edit") {
        openRebuildTunnelModal(idx);
    } else {
        openTunnelDetailsModal(idx);
    }
}

export function editXhttpTunnelById(tid) {
    return openXhttpRelayModalById(tid, "edit");
}

export function openXhttpDetailsById(tid) {
    return openXhttpRelayModalById(tid, "details");
}

if (typeof window !== "undefined") {
    window.editXhttpTunnelById = editXhttpTunnelById;
    window.openXhttpDetailsById = openXhttpDetailsById;
}

export function initTunnelsSection() {
    document.getElementById("btnScanTunnels")?.addEventListener("click", async () => {
        const scanBtn = document.getElementById("btnScanTunnels");
        if (scanBtn?.disabled) return;
        setButtonBusy(scanBtn, true, t("tunnels.scanning_btn", {}, "Scanning..."));
        try {
            await loadTunnelsWorkspace(true);
        } finally {
            setButtonBusy(scanBtn, false);
        }
    });
    document.getElementById("btnAddNode")?.addEventListener("click", () => openAddNodeModal());
    document.getElementById("btnCreateTunnel")?.addEventListener("click", () => openCreateTunnelModal());

    initTunnelsCanvas({
        onAddNode: opts => openAddNodeModal(opts),
        onCreateTunnel: opts => openCreateTunnelModal(opts),
        onEditNode: nodeId => openEditNodeModal(nodeId),
        onRefreshNode: nodeId => refreshNodeItem(nodeId),
        onDeleteNode: nodeId => deleteNodeItem(nodeId),
        onTestTunnel: idx => runTunnelTest(idx),
        onInspectTunnel: idx => openTunnelDetailsModal(idx),
        onUseTunnelRule: idx => useTunnelInPortRule(idx),
        onRebuildTunnel: idx => openRebuildTunnelModal(idx),
        onTunnelAction: (idx, op) => triggerTunnelAction(idx, op),
        onRetryLoad: () => loadTunnelsWorkspace(true),
    });

    document.getElementById("btnCloseNodeModal")?.addEventListener("click", closeNodeModal);
    document.getElementById("btnCancelNodeModal")?.addEventListener("click", closeNodeModal);
    document.getElementById("nodeAuthMode")?.addEventListener("change", syncNodeAuthVisibility);
    document.getElementById("btnTestNodeSsh")?.addEventListener("click", handleTestNodeConnection);
    document.getElementById("nodeForm")?.addEventListener("submit", handleSaveNodeForm);

    document.getElementById("btnCloseTunnelWizard")?.addEventListener("click", closeTunnelWizardModal);
    document.getElementById("btnCancelTunnelWizard")?.addEventListener("click", closeTunnelWizardModal);
    document.getElementById("btnWizDone")?.addEventListener("click", closeTunnelWizardModal);
    document.getElementById("tunnelWizardForm")?.addEventListener("submit", handleDeployTunnelSubmit);
    document.getElementById("wizEspEncap")?.addEventListener("change", syncWizardEspEncapVisibility);
    document.getElementById("wizBhEncap")?.addEventListener("change", syncWizardBackhaulVisibility);
    document.getElementById("wizDirection")?.addEventListener("change", e => {
        if (wizardProto === "tcp_tun" && e.target.value === "reverse") {
            const lsEl = document.getElementById("wizLocalSpoof");
            const rsEl = document.getElementById("wizRemoteSpoof");
            if (lsEl && rsEl && !lsEl.value.trim() && !rsEl.value.trim()) {
                applyHalfSpoofInputs(
                    "wizLocalSpoof",
                    "wizRemoteSpoof",
                    document.getElementById("wizIranIp")?.value,
                    document.getElementById("wizTunnelId")?.value
                );
            }
        }
    });
    document.getElementById("btnWizHalfSpoof")?.addEventListener("click", () => {
        applyHalfSpoofInputs(
            "wizLocalSpoof",
            "wizRemoteSpoof",
            document.getElementById("wizIranIp")?.value,
            document.getElementById("wizTunnelId")?.value
        );
    });
    document.getElementById("wizTunnelId")?.addEventListener("input", () => {
        const rsEl = document.getElementById("wizRemoteSpoof");
        if (rsEl) {
            const tidNum = Math.min(254, Math.max(1, parseInt(document.getElementById("wizTunnelId")?.value || "1", 10) || 1));
            rsEl.placeholder = `e.g. 194.225.152.${tidNum}`;
        }
    });
    document.getElementById("wizIranNode")?.addEventListener("change", refreshTunnelRecommendation);
    document.getElementById("wizKharejNode")?.addEventListener("change", refreshTunnelRecommendation);

    document.getElementById("btnCloseRebuildTunnel")?.addEventListener("click", closeRebuildTunnelModal);
    document.getElementById("btnCancelRebuildTunnel")?.addEventListener("click", closeRebuildTunnelModal);
    document.getElementById("btnRebDone")?.addEventListener("click", closeRebuildTunnelModal);
    document.getElementById("rebEncap")?.addEventListener("change", syncRebuildEspEncapVisibility);
    document.getElementById("rebBhEncap")?.addEventListener("change", syncRebuildBackhaulVisibility);
    document.getElementById("btnRebHalfSpoof")?.addEventListener("click", () => {
        const tun = cachedTunnels[rebuildTargetIdx];
        if (!tun || !tun.iran) return;
        const iranIp = tun.iran.local_real || getNodeById(tun.iran.node_id)?.host || "";
        applyHalfSpoofInputs("rebLocalSpoof", "rebRemoteSpoof", iranIp, tun.iran.id);
    });
    document.getElementById("btnRebClearSpoof")?.addEventListener("click", () => {
        const lsEl = document.getElementById("rebLocalSpoof");
        const rsEl = document.getElementById("rebRemoteSpoof");
        if (lsEl) lsEl.value = "";
        if (rsEl) rsEl.value = "";
    });
    document.getElementById("rebuildTunnelForm")?.addEventListener("submit", handleRebuildTunnelSubmit);

    document.querySelectorAll(".wiz-proto-card").forEach(card => {
        card.addEventListener("click", () => selectWizardProtocol(card.getAttribute("data-proto")));
    });

    document.getElementById("btnCloseTunnelTest")?.addEventListener("click", closeTunnelTestModal);
    document.getElementById("btnDoneTunnelTest")?.addEventListener("click", closeTunnelTestModal);

    document.getElementById("btnCloseTunnelDetails")?.addEventListener("click", closeTunnelDetailsModal);
    document.getElementById("btnDoneTunnelDetails")?.addEventListener("click", closeTunnelDetailsModal);
    document.getElementById("btnCopyTunnelSpecs")?.addEventListener("click", () => {
        const { tun } = resolveDetailsTarget();
        if (!tun) return;
        const model = buildTunnelSpecModel(tun, id => getNodeById(id));
        copyJsonToClipboard(
            JSON.stringify(model.sanitizedJson, null, 2),
            t("tunnels.details_copied", {}, "Tunnel specs JSON copied (secrets omitted)!")
        );
    });
    document.getElementById("btnDetailsRebuildTunnel")?.addEventListener("click", () => {
        const { idx, tun } = resolveDetailsTarget();
        if (idx < 0 || !tun) return;
        closeTunnelDetailsModal();
        openRebuildTunnelModal(idx);
    });
    document.getElementById("btnGenXhttpLink")?.addEventListener("click", async () => {
        const { tun } = resolveDetailsTarget();
        const errBox = document.getElementById("xhttpLinkErr");
        const outBox = document.getElementById("xhttpLinkOutput");
        if (!tun || tun.protocol !== "xhttp_split") return;
        if (errBox) errBox.style.display = "none";
        const uuidVal = (document.getElementById("xhttpLinkUuid")?.value || "").trim();
        const remarkVal = (document.getElementById("xhttpLinkRemark")?.value || "XForwarder-XHTTP").trim();
        try {
            const res = await fetch(`${API_BASE}/tunnels/xhttp-link`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    uuid: uuidVal,
                    remark: remarkVal,
                    upload_domain: tun.upload_domain || tun.iran?.upload_domain || "",
                    iran_public_ip: tun.iran?.local_real || "",
                    public_port: tun.public_port || tun.iran?.public_port || 443,
                    download_domain: tun.download_domain || tun.iran?.download_domain || tun.kharej?.download_domain || "",
                    download_port: tun.download_port || tun.kharej?.download_port || tun.iran?.download_port || 8445,
                    kharej_public_ip: tun.kharej?.local_real || tun.iran?.remote_real || "",
                    download_tls_name: tun.download_tls_name || tun.iran?.download_tls_name || tun.kharej?.download_tls_name || "",
                    route_path: tun.route_path || tun.iran?.route_path || tun.kharej?.route_path || "/xhttp",
                }),
            });
            const data = await res.json();
            if (!res.ok || !data.ok) throw new Error(data.error || "Failed to generate link");
            const uriEl = document.getElementById("xhttpLinkUri");
            const jsonEl = document.getElementById("xhttpLinkJson");
            if (uriEl) uriEl.value = data.uri || "";
            if (jsonEl) jsonEl.value = JSON.stringify(data.json_profile || {}, null, 2);
            if (outBox) outBox.style.display = "block";
        } catch (err) {
            if (errBox) {
                errBox.textContent = err.message || "Failed to generate link";
                errBox.style.display = "block";
            }
        }
    });
    document.getElementById("btnCopyXhttpUri")?.addEventListener("click", () => {
        const val = document.getElementById("xhttpLinkUri")?.value || "";
        if (val) copyJsonToClipboard(val, t("tunnels.xhttp_uri_copied", {}, "VLESS URI copied!"));
    });
    document.getElementById("btnCopyXhttpJson")?.addEventListener("click", () => {
        const val = document.getElementById("xhttpLinkJson")?.value || "";
        if (val) copyJsonToClipboard(val, t("tunnels.xhttp_json_copied", {}, "Xray JSON profile copied!"));
    });

    onLanguageChanged(() => {
        if (document.getElementById("tunnelDetailsModal")?.classList.contains("show")) {
            const { tun } = resolveDetailsTarget();
            if (tun) renderTunnelDetailsModalBody(tun);
        }
    });
}
