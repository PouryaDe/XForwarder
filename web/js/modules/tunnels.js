// ============================================================================
// XForwarder Web UI - Multi-Node SSH & Tunnel Orchestration (Native ES Module)
// ============================================================================

import { API_BASE } from "./api.js";
import { showToast, escapeHtml, askConfirm, copyJsonToClipboard } from "./utils.js";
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
    animateWiresForDuration,
    cancelWireAnimation,
    flashCanvasEntity,
    classifyWorkspaceTunnel,
    buildTunnelSpecModel,
} from "./tunnels_canvas.js";
import {
    initTunnelSpeedTestModal,
    openTunnelSpeedTestModal,
} from "./tunnel_speedtest.js";

let cachedNodes = [];
let cachedTunnels = [];
let cachedNodeErrors = {};
let lastTunnelsFetchTs = 0;
let inFlightTunnelsPromise = null;
let hasCompletedTunnelsLoad = false;
let workspaceFetchSeq = 0;
const TUNNELS_SESSION_SNAP_KEY = "xfwd_tunnels_snap_v1";
const TUNNELS_SESSION_SNAP_TTL_MS = 10 * 60 * 1000;
let wizardProto = "ipip_fou";
let wizardJobPollTimer = null;
let rebuildJobPollTimer = null;
let rebuildTargetIdx = -1;
let detailsTargetIdx = -1;
let detailsTargetKey = "";
let editingNodeId = null;
let recRequestSeq = 0;
const pendingTunnelActions = new Set();
const pendingDeleteTunnelKeys = new Set();
const pendingDeleteNodeIds = new Set();
const pendingNodeOps = new Set();
const recentlyAddedNodeIds = new Set();
const recentlyAddedTunnelKeys = new Set();
const activeVisibleSyncTimers = new Map();

function getTunnelPairKey(tun, idx) {
    return String(tun?.pair_id || `${tun?.protocol || "tun"}:${idx}`);
}

/** Strips any pending/deleted node IDs from tunnel endpoints, dropping orphaned empty tunnels. */
function _stripDeletedNodesFromTunnels(tunnelsList, removedNodeIds) {
    if (!Array.isArray(tunnelsList) || !removedNodeIds || removedNodeIds.size === 0) {
        return Array.isArray(tunnelsList) ? tunnelsList : [];
    }
    return tunnelsList.reduce((acc, tun) => {
        if (!tun || typeof tun !== "object") return acc;
        const irMatch = Boolean(tun.iran?.node_id && removedNodeIds.has(String(tun.iran.node_id)));
        const khMatch = Boolean(tun.kharej?.node_id && removedNodeIds.has(String(tun.kharej.node_id)));
        if (!irMatch && !khMatch) {
            acc.push(tun);
            return acc;
        }
        const nextTun = {
            ...tun,
            iran: irMatch ? null : tun.iran,
            kharej: khMatch ? null : tun.kharej,
            paired: false,
        };
        if (nextTun.iran || nextTun.kharej) acc.push(nextTun);
        return acc;
    }, []);
}

/** Finds an existing tunnel index by replace key, pair_id, or endpoint identity (for seamless Rebuild replacement). */
function findMatchingTunnelIndex(list, previewPair, replacePairKey = "") {
    if (!Array.isArray(list) || !previewPair) return -1;
    if (replacePairKey) {
        const byReplace = list.findIndex((item, i) => item && (item.pair_id === replacePairKey || getTunnelPairKey(item, i) === replacePairKey));
        if (byReplace >= 0) return byReplace;
    }
    if (previewPair.pair_id) {
        const byPairId = list.findIndex(item => item && item.pair_id === previewPair.pair_id);
        if (byPairId >= 0) return byPairId;
    }
    const pProto = previewPair.protocol;
    const irNid = previewPair.iran?.node_id;
    const irId = Number(previewPair.iran?.id);
    const khNid = previewPair.kharej?.node_id;
    const khId = Number(previewPair.kharej?.id);
    if (!pProto || !irNid || !khNid || !Number.isFinite(irId) || !Number.isFinite(khId)) return -1;
    return list.findIndex(item => (
        item
        && item.protocol === pProto
        && item.iran?.node_id === irNid
        && Number(item.iran?.id) === irId
        && item.kharej?.node_id === khNid
        && Number(item.kharej?.id) === khId
    ));
}

function setModalLoading(modalId, busy) {
    const card = document.querySelector(`#${modalId} .modal-card`);
    if (card) card.classList.toggle("is-loading", Boolean(busy));
}

function setNodeVisualState(nodeId, stateCls, active) {
    if (!nodeId) return;
    const escaped = CSS.escape(String(nodeId));
    document.querySelectorAll(`.n8n-node-server[data-entity-id="${escaped}"]`).forEach(el => {
        el.classList.toggle(stateCls, Boolean(active));
    });
}

/** Toggles busy/spinner state for a node's canvas card SSH button and inspector action buttons. */
function setNodeActionButtonBusy(nodeId, actName, busy, busyLabel) {
    if (!nodeId) return;
    const escaped = CSS.escape(String(nodeId));
    document.querySelectorAll(`.n8n-node-server[data-entity-id="${escaped}"] .n8n-node-ssh-btn`).forEach(btn => {
        btn.disabled = Boolean(busy);
    });
    const inspBar = document.getElementById("n8nInspectorBar");
    if (inspBar) {
        const dataAct = actName === "delete" ? "delete-node" : (actName === "test-ssh" ? "test-node-ssh" : "refresh-node");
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
    pill.classList.toggle("is-visible", Boolean(active));
    pill.setAttribute("aria-hidden", active ? "false" : "true");
}

/** Shows the floating sync indicator pill for `seq` with an optional auto-hide timeout. */
function showCanvasSyncPill(seq, text = "", autoHideMs = 0) {
    const prevTimer = activeVisibleSyncTimers.get(seq);
    if (prevTimer) clearTimeout(prevTimer);
    let timerId = null;
    if (autoHideMs > 0) {
        timerId = setTimeout(() => {
            clearCanvasSyncPill(seq);
        }, autoHideMs);
    }
    activeVisibleSyncTimers.set(seq, timerId);
    setCanvasLoadingState(true, text);
}

/** Clears one tracked sync pill token (or all tokens when `seq` is null) and hides the pill when idle. */
function clearCanvasSyncPill(seq = null) {
    if (seq === null) {
        activeVisibleSyncTimers.forEach(tid => {
            if (tid) clearTimeout(tid);
        });
        activeVisibleSyncTimers.clear();
    } else if (activeVisibleSyncTimers.has(seq)) {
        const tid = activeVisibleSyncTimers.get(seq);
        if (tid) clearTimeout(tid);
        activeVisibleSyncTimers.delete(seq);
    }
    if (activeVisibleSyncTimers.size === 0) {
        setCanvasLoadingState(false);
    }
}

/**
 * Executes a local canvas state mutation with zero-reflow Web Animations:
 * - Removed nodes (including orphaned unregistered exits) fade/scale out at their exact viewport position
 * - Removed wires fade out via detached SVG clones
 * - Newly entered nodes fade/glide in cleanly via compositor animations
 * - Surviving nodes and ghost actions FLIP-glide via GPU translate(dx, dy) -> translate(0, 0) while wires track at 60fps
 * - Newly revealed ghost actions (e.g. "+ Deploy First Tunnel") fade in smoothly
 */
function animateCanvasTransition(mutateFn, exitingWireSelector = "") {
    const reducedMotion = Boolean(window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches);
    const stageEl = document.getElementById("n8nFlowStage");
    if (reducedMotion || !stageEl || !isTunnelsSectionVisible()) {
        mutateFn();
        return;
    }

    // 1. Batched pre-mutation DOM reads (zero interleaved writes)
    const prevNodes = new Map();
    stageEl.querySelectorAll(".n8n-node[data-recon-key]:not(.is-exiting-ghost)").forEach(el => {
        const key = el.getAttribute("data-recon-key");
        if (key) prevNodes.set(key, { el, rect: el.getBoundingClientRect() });
    });
    const prevGhosts = new Map();
    stageEl.querySelectorAll(".n8n-ghost-node[data-recon-key]").forEach(el => {
        const key = el.getAttribute("data-recon-key");
        if (key) prevGhosts.set(key, { el, rect: el.getBoundingClientRect() });
    });
    const exitingWireClones = exitingWireSelector
        ? Array.from(document.querySelectorAll(exitingWireSelector)).map(w => {
            const clone = w.cloneNode(true);
            clone.removeAttribute("data-wire-group");
            clone.setAttribute("data-wire-exiting-clone", "1");
            clone.classList.remove("is-wire-entering");
            clone.style.pointerEvents = "none";
            return clone;
        })
        : [];

    // 2. Apply state mutation and reconcile DOM in a single pass
    mutateFn();

    // 3. Post-mutation geometry read and GPU compositor animations
    const newStageRect = stageEl.getBoundingClientRect();
    let movedCount = 0;
    let enteredCount = 0;

    prevNodes.forEach(({ el, rect: oldRect }) => {
        if (!el.isConnected) {
            el.classList.remove("is-pending-delete", "is-busy", "is-selected");
            el.classList.add("is-exiting-ghost");
            el.style.position = "absolute";
            el.style.top = `${oldRect.top - newStageRect.top}px`;
            el.style.left = `${oldRect.left - newStageRect.left}px`;
            el.style.width = `${oldRect.width}px`;
            el.style.height = `${oldRect.height}px`;
            el.style.margin = "0";
            el.style.zIndex = "6";
            el.style.pointerEvents = "none";
            stageEl.appendChild(el);
            if (typeof el.animate === "function") {
                const anim = el.animate(
                    [
                        { opacity: 1, transform: "scale(1) translateY(0)" },
                        { opacity: 0, transform: "scale(0.93) translateY(-8px)" },
                    ],
                    { duration: 220, easing: "cubic-bezier(0.22, 1, 0.36, 1)", fill: "forwards" }
                );
                const cleanup = () => { if (el.isConnected) el.remove(); };
                anim.onfinish = cleanup;
                anim.oncancel = cleanup;
                setTimeout(cleanup, 300);
            } else {
                el.remove();
            }
            return;
        }
        const newRect = el.getBoundingClientRect();
        const dx = oldRect.left - newRect.left;
        const dy = oldRect.top - newRect.top;
        if (Math.abs(dx) > 0.5 || Math.abs(dy) > 0.5) {
            movedCount += 1;
            if (typeof el.animate === "function") {
                el.animate(
                    [
                        { transform: `translate(${dx}px, ${dy}px)` },
                        { transform: "translate(0, 0)" },
                    ],
                    { duration: 260, easing: "cubic-bezier(0.22, 1, 0.36, 1)" }
                );
            }
        }
    });

    stageEl.querySelectorAll(".n8n-node[data-recon-key]:not(.is-exiting-ghost)").forEach(el => {
        const key = el.getAttribute("data-recon-key");
        if (!key || prevNodes.has(key)) return;
        enteredCount += 1;
        el.classList.remove("xfwd-enter-pop");
        if (typeof el.animate === "function") {
            el.animate(
                [
                    { opacity: 0, transform: "scale(0.94) translateY(8px)" },
                    { opacity: 1, transform: "scale(1) translateY(0)" },
                ],
                { duration: 260, easing: "cubic-bezier(0.22, 1, 0.36, 1)" }
            );
        }
    });

    const svgEl = document.getElementById("n8nWiresSvg");
    if (svgEl && exitingWireClones.length > 0) {
        exitingWireClones.forEach(clone => {
            svgEl.appendChild(clone);
            if (typeof clone.animate === "function") {
                const anim = clone.animate(
                    [{ opacity: 1 }, { opacity: 0 }],
                    { duration: 180, easing: "ease-out", fill: "forwards" }
                );
                const cleanup = () => { if (clone.isConnected) clone.remove(); };
                anim.onfinish = cleanup;
                anim.oncancel = cleanup;
                setTimeout(cleanup, 250);
            } else {
                clone.remove();
            }
        });
    }

    stageEl.querySelectorAll(".n8n-ghost-node[data-recon-key]").forEach(g => {
        const key = g.getAttribute("data-recon-key");
        if (!key || typeof g.animate !== "function") return;
        const prevGhost = prevGhosts.get(key);
        if (!prevGhost) {
            g.animate(
                [
                    { opacity: 0, transform: "scale(0.96)" },
                    { opacity: 1, transform: "scale(1)" },
                ],
                { duration: 240, delay: 40, easing: "cubic-bezier(0.22, 1, 0.36, 1)", fill: "backwards" }
            );
        } else if (prevGhost.el === g) {
            const newRect = g.getBoundingClientRect();
            const dx = prevGhost.rect.left - newRect.left;
            const dy = prevGhost.rect.top - newRect.top;
            if (Math.abs(dx) > 0.5 || Math.abs(dy) > 0.5) {
                g.animate(
                    [
                        { transform: `translate(${dx}px, ${dy}px)` },
                        { transform: "translate(0, 0)" },
                    ],
                    { duration: 260, easing: "cubic-bezier(0.22, 1, 0.36, 1)" }
                );
            }
        }
    });

    if (movedCount > 0 || enteredCount > 0) {
        animateWiresForDuration(280);
    } else {
        scheduleRedrawCanvasWires();
    }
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
        modal.dataset.completedPairId = "";
        modal.dataset.rebuildPairKey = "";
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
        const completedPairId = modal.dataset.completedPairId || "";
        modal.dataset.completedPairId = "";
        const busyRebuildKey = modal.dataset.rebuildPairKey || "";
        modal.dataset.rebuildPairKey = "";
        modal.classList.remove("show");
        if (busyRebuildKey) {
            setTunnelVisualState(-1, busyRebuildKey, "is-busy", false);
        }
        if (completedPairId) {
            flashCanvasEntity("tunnel", completedPairId, "ok");
        }
        if (needsRefresh && document.documentElement.classList.contains("pre-auth")) {
            loadTunnelsWorkspace(false, { force: true, silent: cachedNodes.length > 0 });
        }
    }
}

/** Toggles busy spinner and disabled state on tunnel action buttons in the canvas inspector. */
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
        badge: "FOU · Direct (P47)",
        transport: "UDP / P47",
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
    bpf_tun: {
        id: "bpf_tun",
        nameKey: "tunnels.proto_bpftun_name",
        descKey: "tunnels.proto_bpftun_desc",
        badge: "eBPF · 28–45B",
        transport: "eBPF",
    },
    backhaul: {
        id: "backhaul",
        nameKey: "tunnels.proto_backhaul_name",
        descKey: "tunnels.proto_backhaul_desc",
        badge: "IPX · TUN · TCP",
        transport: "BH",
    },
    none_tun: {
        id: "none_tun",
        nameKey: "tunnels.proto_nonetun_name",
        descKey: "tunnels.proto_nonetun_desc",
        badge: "Raw IPX · TPACKET",
        transport: "NONET",
    },
    dagger_dcpi: {
        id: "dagger_dcpi",
        nameKey: "tunnels.proto_dcpi_name",
        descKey: "tunnels.proto_dcpi_desc",
        badge: "DX · ICMP/GRE",
        transport: "DCPI",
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

function isTunnelsSectionVisible() {
    const sec = document.getElementById("sectionTunnels");
    return Boolean(sec && sec.classList.contains("active"));
}

export function resetTunnelsWorkspaceState() {
    workspaceFetchSeq += 1;
    clearCanvasSyncPill();
    cancelWireAnimation();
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
    pendingDeleteTunnelKeys.clear();
    pendingDeleteNodeIds.clear();
    document.querySelectorAll(".is-exiting-ghost, [data-wire-exiting-clone]").forEach(el => el.remove());
    lastTunnelsFetchTs = 0;
    hasCompletedTunnelsLoad = false;
    inFlightTunnelsPromise = null;
    try {
        sessionStorage.removeItem(TUNNELS_SESSION_SNAP_KEY);
    } catch (_) {}
}

function _stripSnapshotSecrets(obj) {
    if (Array.isArray(obj)) return obj.map(_stripSnapshotSecrets);
    if (!obj || typeof obj !== "object") return obj;
    const secretKeys = new Set([
        "password", "private_key", "passphrase", "socks5_proxy",
        "psk", "token", "cert_pem", "key_pem", "ca_pem",
        "uuid", "secret", "api_key", "auth_token", "proxy_url",
    ]);
    const out = {};
    for (const [k, v] of Object.entries(obj)) {
        if (!secretKeys.has(k)) out[k] = _stripSnapshotSecrets(v);
    }
    return out;
}

function saveTunnelsSessionSnapshot() {
    try {
        const snap = {
            ts: Date.now(),
            nodes: _stripSnapshotSecrets(cachedNodes),
            tunnels: _stripSnapshotSecrets(cachedTunnels),
            node_errors: cachedNodeErrors || {},
        };
        sessionStorage.setItem(TUNNELS_SESSION_SNAP_KEY, JSON.stringify(snap));
    } catch (_) {}
}

function loadTunnelsSessionSnapshot() {
    try {
        const raw = sessionStorage.getItem(TUNNELS_SESSION_SNAP_KEY);
        if (!raw) return false;
        const snap = JSON.parse(raw);
        if (!snap || typeof snap !== "object" || !Array.isArray(snap.nodes) || snap.nodes.length === 0) return false;
        if ((Date.now() - Number(snap.ts || 0)) > TUNNELS_SESSION_SNAP_TTL_MS) {
            sessionStorage.removeItem(TUNNELS_SESSION_SNAP_KEY);
            return false;
        }
        cachedNodes = snap.nodes;
        cachedTunnels = Array.isArray(snap.tunnels) ? snap.tunnels : [];
        cachedNodeErrors = (snap.node_errors && typeof snap.node_errors === "object") ? snap.node_errors : {};
        return true;
    } catch (_) {
        return false;
    }
}

function applyLocalWorkspaceMutation(mutatorFn) {
    workspaceFetchSeq += 1;
    clearCanvasSyncPill();
    if (typeof mutatorFn === "function") mutatorFn();
    saveTunnelsSessionSnapshot();
    const tunnelEntries = getTunnelEntriesSorted();
    if (isTunnelsSectionVisible()) {
        renderTunnelsCanvas(cachedNodes, cachedTunnels, cachedNodeErrors, PROTOCOL_META, {
            enteringNodeIds: recentlyAddedNodeIds,
            enteringTunnelKeys: recentlyAddedTunnelKeys,
        });
    }
    recentlyAddedNodeIds.clear();
    recentlyAddedTunnelKeys.clear();
    updateTunnelsSummaryBadges(tunnelEntries);
    return tunnelEntries;
}

if (typeof window !== "undefined") {
    window.addEventListener("xfwd:auth-expired", () => {
        resetTunnelsWorkspaceState();
    });
}

export function syncSidebarTunnelsCount(fallbackCount) {
    const elNavBadge = document.getElementById("navTunnelsCount");
    if (!elNavBadge) return;
    if (hasCompletedTunnelsLoad || cachedTunnels.length > 0) {
        elNavBadge.textContent = String(getTunnelEntriesSorted().length);
    } else if (typeof fallbackCount === "number" && Number.isFinite(fallbackCount)) {
        elNavBadge.textContent = String(Math.max(0, Math.floor(fallbackCount)));
    }
}

export async function loadTunnelsWorkspace(showFeedback = false, animOpts = {}) {
    const forceRefresh = Boolean(showFeedback || animOpts?.force);
    const targetedNodeIds = Array.isArray(animOpts?.nodeIds)
        ? animOpts.nodeIds.map(x => String(x || "").trim()).filter(Boolean)
        : [];
    const silent = Boolean(animOpts?.silent);
    const cacheFresh = hasCompletedTunnelsLoad && (Date.now() - lastTunnelsFetchTs < 45000);

    if (!forceRefresh && targetedNodeIds.length === 0 && cacheFresh) {
        const tunnelEntries = getTunnelEntriesSorted();
        if (isTunnelsSectionVisible()) {
            renderTunnelsCanvas(cachedNodes, cachedTunnels, cachedNodeErrors, PROTOCOL_META, {
                enteringNodeIds: recentlyAddedNodeIds,
                enteringTunnelKeys: recentlyAddedTunnelKeys,
            });
        }
        updateTunnelsSummaryBadges(tunnelEntries);
        return;
    }

    if (cachedNodes.length === 0 && !forceRefresh && targetedNodeIds.length === 0) {
        if (loadTunnelsSessionSnapshot() && isTunnelsSectionVisible()) {
            renderTunnelsCanvas(cachedNodes, cachedTunnels, cachedNodeErrors, PROTOCOL_META);
            updateTunnelsSummaryBadges(getTunnelEntriesSorted());
        }
    }

    if (inFlightTunnelsPromise && !forceRefresh && targetedNodeIds.length === 0) {
        return inFlightTunnelsPromise;
    }

    const mySeq = ++workspaceFetchSeq;
    if (cachedNodes.length === 0 && isTunnelsSectionVisible()) {
        renderTunnelsCanvasSkeleton();
    } else if (isTunnelsSectionVisible() && !silent) {
        showCanvasSyncPill(mySeq, t("tunnels.syncing_canvas", {}, "Syncing servers & tunnels..."), forceRefresh ? 0 : 8000);
    }

    const applyWorkspaceData = data => {
        if (mySeq !== workspaceFetchSeq) {
            return getTunnelEntriesSorted();
        }
        const rawNodes = Array.isArray(data.nodes) ? data.nodes : [];
        const nextNodes = pendingDeleteNodeIds.size > 0
            ? rawNodes.filter(n => n?.id && !pendingDeleteNodeIds.has(String(n.id)))
            : rawNodes;
        let nextTunnels = _stripDeletedNodesFromTunnels(
            Array.isArray(data.tunnels) ? data.tunnels : [],
            pendingDeleteNodeIds
        );
        if (pendingDeleteTunnelKeys.size > 0) {
            nextTunnels = nextTunnels.filter((tun, idx) => {
                if (!tun) return false;
                if (tun.pair_id && pendingDeleteTunnelKeys.has(String(tun.pair_id))) return false;
                return !pendingDeleteTunnelKeys.has(getTunnelPairKey(tun, idx));
            });
        }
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
        saveTunnelsSessionSnapshot();
        if (!data.syncing) {
            lastTunnelsFetchTs = Date.now();
            hasCompletedTunnelsLoad = true;
        }
        const tunnelEntries = getTunnelEntriesSorted();
        if (isTunnelsSectionVisible()) {
            const hasRenderedNodes = Boolean(document.querySelector("#n8nFlowStage .n8n-node:not(.n8n-node-skeleton)"));
            const doRender = () => renderTunnelsCanvas(cachedNodes, cachedTunnels, cachedNodeErrors, PROTOCOL_META, {
                enteringNodeIds: recentlyAddedNodeIds,
                enteringTunnelKeys: recentlyAddedTunnelKeys,
            });
            if (hasRenderedNodes) {
                animateCanvasTransition(doRender);
            } else {
                doRender();
            }
        }
        recentlyAddedNodeIds.clear();
        recentlyAddedTunnelKeys.clear();
        updateTunnelsSummaryBadges(tunnelEntries);
        return tunnelEntries;
    };

    let runPromise = null;
    const runLoad = async () => {
        try {
            const useFast = !forceRefresh && targetedNodeIds.length === 0;
            const url = forceRefresh
                ? `${API_BASE}/tunnels?refresh=1`
                : (targetedNodeIds.length > 0
                    ? `${API_BASE}/tunnels?node_ids=${encodeURIComponent(targetedNodeIds.join(","))}`
                    : `${API_BASE}/tunnels?fast=1`);
            const res = await fetch(url, { headers: { "Accept": "application/json" } });
            const data = await res.json();
            if (!res.ok || !data.ok) {
                throw new Error(data.error || "Failed to load nodes and tunnels");
            }
            if (mySeq !== workspaceFetchSeq) return;
            const tunnelEntries = applyWorkspaceData(data);

            if (useFast && data.syncing) {
                if (isTunnelsSectionVisible() && !silent) {
                    showCanvasSyncPill(mySeq, t("tunnels.syncing_canvas", {}, "Syncing servers & tunnels..."), 8000);
                }
                const liveRes = await fetch(`${API_BASE}/tunnels`, { headers: { "Accept": "application/json" } });
                const liveData = await liveRes.json();
                if (liveRes.ok && liveData.ok && mySeq === workspaceFetchSeq) {
                    applyWorkspaceData(liveData);
                }
            } else if (showFeedback) {
                showToast(t("tunnels.refreshed", { count: tunnelEntries.length }, `Synced ${cachedNodes.length} server(s) & ${tunnelEntries.length} tunnel(s)`), "success");
            }
        } catch (e) {
            if (mySeq === workspaceFetchSeq && cachedNodes.length === 0 && isTunnelsSectionVisible()) {
                renderTunnelsCanvasError(e.message);
            }
            if (showFeedback) showToast(e.message, "error");
        } finally {
            clearCanvasSyncPill(mySeq);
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
                    ${getCapBadgeHtml(caps.bpf_tun, "BPF-TUN")}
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
        const isEdit = Boolean(editingNodeId);
        closeNodeModal();
        const savedMsg = data.via_proxy
            ? t("nodes.saved_via_proxy", {}, "Server node connected via SOCKS5 proxy fallback and saved")
            : t("nodes.saved", {}, "Server node connected and saved");
        showToast(savedMsg, "success");
        if (data.warning) showToast(data.warning, "warning");
        if (data.node && data.node.id) {
            const savedNode = data.node;
            animateCanvasTransition(() => {
                applyLocalWorkspaceMutation(() => {
                    const idx = cachedNodes.findIndex(n => n.id === savedNode.id);
                    if (idx >= 0) {
                        cachedNodes[idx] = savedNode;
                    } else {
                        cachedNodes.push(savedNode);
                    }
                    delete cachedNodeErrors[savedNode.id];
                    if (!isEdit && !prevNodeIds.has(savedNode.id)) {
                        recentlyAddedNodeIds.add(savedNode.id);
                    }
                });
            });
            if (isEdit) {
                flashCanvasEntity("node", savedNode.id, "ok");
            }
            // Silently discover any pre-existing CLI tunnels on the added/updated server in background
            loadTunnelsWorkspace(false, { nodeIds: [savedNode.id], silent: true });
        } else {
            await loadTunnelsWorkspace(false, { prevNodeIds, force: true });
        }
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

/** Shared helper for live SSH probe (`test-ssh`) and full node refresh (`refresh`). */
async function _probeExistingNode(nodeId, mode = "refresh") {
    if (!nodeId || pendingNodeOps.has(nodeId)) return;
    const isSshTest = mode === "test-ssh";
    pendingNodeOps.add(nodeId);
    setNodeVisualState(nodeId, "is-busy", true);
    setNodeActionButtonBusy(
        nodeId,
        isSshTest ? "test-ssh" : "refresh",
        true,
        isSshTest ? t("nodes.test_ssh_testing", {}, "Testing SSH...") : t("nodes.btn_testing", {}, "Testing...")
    );
    showToast(
        isSshTest ? t("nodes.test_ssh_testing", {}, "Testing SSH...") : t("nodes.refreshing", {}, "Checking SSH & hardware specs..."),
        "info"
    );
    try {
        const endpoint = isSshTest
            ? `${API_BASE}/nodes/${encodeURIComponent(nodeId)}/test-ssh`
            : `${API_BASE}/nodes/${encodeURIComponent(nodeId)}/refresh`;
        const res = await fetch(endpoint, { method: "POST" });
        const data = await parseJsonSafe(res);
        // Guard against empty placeholder objects (e.g., `{}` on HTTP 404) overwriting valid cached node metadata.
        if (data.node && typeof data.node === "object" && data.node.id) {
            const idx = cachedNodes.findIndex(n => n.id === nodeId);
            const mergedNode = data.ssh_test ? { ...data.node, _last_ssh_test: data.ssh_test } : data.node;
            if (idx >= 0) cachedNodes[idx] = mergedNode;
        }
        const label = data.node?.label || getNodeById(nodeId)?.label || nodeId;
        if (!res.ok || !data.ok) {
            const errMsg = data.error || data.node?.last_error || "Node unreachable";
            cachedNodeErrors[nodeId] = errMsg;
            showToast(
                isSshTest ? t("nodes.test_ssh_fail", { name: label, error: errMsg }, `SSH Failed (${label}): ${errMsg}`) : errMsg,
                "warning"
            );
            renderTunnelsCanvas(cachedNodes, cachedTunnels, cachedNodeErrors, PROTOCOL_META);
            flashCanvasEntity("node", nodeId, "warn");
            return;
        }
        delete cachedNodeErrors[nodeId];
        if (isSshTest) {
            const diag = data.ssh_test || {};
            const viaLabel = diag.via_proxy ? t("nodes.path_socks5", {}, "SOCKS5") : t("nodes.path_direct", {}, "Direct");
            const msVal = Math.round(Number(diag.latency_ms) || 0);
            showToast(
                t("nodes.test_ssh_ok", { name: label, ms: msVal, via: viaLabel }, `SSH OK (${label}): ${msVal} ms · ${viaLabel}`),
                "success"
            );
            renderTunnelsCanvas(cachedNodes, cachedTunnels, cachedNodeErrors, PROTOCOL_META);
            flashCanvasEntity("node", nodeId, "ok");
            return;
        }
        showToast(t("nodes.refreshed", {}, "Node status updated"), "success");
        applyLocalWorkspaceMutation(() => {});
        flashCanvasEntity("node", nodeId, "ok");
        loadTunnelsWorkspace(false, { nodeIds: [nodeId], silent: true });
    } catch (e) {
        const errMsg = _formatNodeNetworkError(e, isSshTest ? "SSH test failed" : "Node refresh failed");
        cachedNodeErrors[nodeId] = errMsg;
        showToast(errMsg, "error");
        renderTunnelsCanvas(cachedNodes, cachedTunnels, cachedNodeErrors, PROTOCOL_META);
        flashCanvasEntity("node", nodeId, "warn");
    } finally {
        pendingNodeOps.delete(nodeId);
        setNodeVisualState(nodeId, "is-busy", false);
        setNodeActionButtonBusy(nodeId, isSshTest ? "test-ssh" : "refresh", false);
    }
}

/** Re-probes a server node's SSH/hardware status and updates UI errors cleanly without looping rescans on failure. */
export function refreshNodeItem(nodeId) {
    return _probeExistingNode(nodeId, "refresh");
}

/** Runs an instant live SSH connectivity & RTT test against a saved server node. */
export function testNodeSsh(nodeId) {
    return _probeExistingNode(nodeId, "test-ssh");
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

    const nidStr = String(nodeId);
    const esc = CSS.escape(nidStr);
    const deletedNodeIdx = cachedNodes.findIndex(n => n?.id === nodeId);
    const deletedNode = deletedNodeIdx >= 0 ? cachedNodes[deletedNodeIdx] : null;
    const hasDeletedNodeErr = Object.prototype.hasOwnProperty.call(cachedNodeErrors, nodeId);
    const deletedNodeErr = hasDeletedNodeErr ? cachedNodeErrors[nodeId] : undefined;
    const delNodeSet = new Set([nidStr]);

    // Snapshot only tunnels referencing this node and collect exiting wires so concurrent edits stay intact on rollback
    const affectedTunnels = [];
    const wireSelectors = [
        `g[data-wire-group][data-wire-src="node:${esc}"]`,
        `g[data-wire-group][data-wire-dst="node:${esc}"]`,
    ];
    cachedTunnels.forEach((tun, idx) => {
        if (!tun || typeof tun !== "object") return;
        const irMatch = Boolean(tun.iran?.node_id && delNodeSet.has(String(tun.iran.node_id)));
        const khMatch = Boolean(tun.kharej?.node_id && delNodeSet.has(String(tun.kharej.node_id)));
        if (!irMatch && !khMatch) return;
        affectedTunnels.push({ idx, tun, pairKey: getTunnelPairKey(tun, idx) });
        const hasOtherEnd = (!irMatch && Boolean(tun.iran)) || (!khMatch && Boolean(tun.kharej));
        if (!hasOtherEnd) {
            wireSelectors.push(`g[data-wire-group][data-wire-tun="${CSS.escape(getTunnelPairKey(tun, idx))}"]`);
        }
    });

    pendingNodeOps.add(nodeId);
    pendingDeleteNodeIds.add(nidStr);

    animateCanvasTransition(() => {
        applyLocalWorkspaceMutation(() => {
            cachedNodes = cachedNodes.filter(n => n.id !== nodeId);
            delete cachedNodeErrors[nodeId];
            cachedTunnels = _stripDeletedNodesFromTunnels(cachedTunnels, delNodeSet);
        });
    }, wireSelectors.join(", "));

    try {
        const res = await fetch(`${API_BASE}/nodes/${encodeURIComponent(nodeId)}`, { method: "DELETE" });
        const data = await parseJsonSafe(res);
        if (!res.ok || !data.ok) throw new Error(data.error || "Delete failed");
        pendingDeleteNodeIds.delete(nidStr);
        showToast(t("nodes.deleted", {}, "Server node removed"), "success");
    } catch (e) {
        pendingDeleteNodeIds.delete(nidStr);
        animateCanvasTransition(() => {
            applyLocalWorkspaceMutation(() => {
                if (deletedNode && !cachedNodes.some(n => n?.id === nodeId)) {
                    const insertAt = Math.max(0, Math.min(deletedNodeIdx, cachedNodes.length));
                    cachedNodes.splice(insertAt, 0, deletedNode);
                }
                if (hasDeletedNodeErr) cachedNodeErrors[nodeId] = deletedNodeErr;
                affectedTunnels.forEach(({ idx: origIdx, tun: origTun, pairKey }) => {
                    if (pendingDeleteTunnelKeys.has(pairKey) || (origTun.pair_id && pendingDeleteTunnelKeys.has(String(origTun.pair_id)))) {
                        return;
                    }
                    const existingIdx = origTun.pair_id
                        ? cachedTunnels.findIndex(item => item?.pair_id === origTun.pair_id)
                        : cachedTunnels.findIndex((item, i) => getTunnelPairKey(item, i) === pairKey);
                    if (existingIdx >= 0) {
                        cachedTunnels[existingIdx] = origTun;
                    } else {
                        const insertAt = Math.max(0, Math.min(origIdx, cachedTunnels.length));
                        cachedTunnels.splice(insertAt, 0, origTun);
                    }
                });
            });
        });
        flashCanvasEntity("node", nodeId, "err");
        showToast(e.message || "Delete failed", "error");
    } finally {
        pendingNodeOps.delete(nodeId);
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
        wizCarrier: "fou",
        wizBpfCarrier: "esp-slim",
        wizBpfSni: "dl.google.com",
        wizDcpiMode: "icmp",
        wizDcpiMask: "1",
        wizDcpiBinaryUrl: "",
        wizIranIpv6: "",
        wizKharejIpv6: "",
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

function getCarrierDescription(carrier) {
    const c = String(carrier || "fou").toLowerCase();
    const defaults = {
        fou: "Encapsulates GRE/IPIP inside UDP packets with kernel FOU + encap-csum. Best default when raw IP is blocked or behind NAT.",
        direct: "Raw kernel IP Protocol 47 (GRE) or 4 (IPIP) with zero UDP header overhead. Fastest if unfiltered by ISP/datacenter.",
        "6to4": "Encapsulates IPv6 ULA inside IPv4 Protocol 41 (SIT) on IPv4-only VPS hosts, then runs ip6gre/ipip6 inside.",
        "4in6": "Runs kernel ip6gre/ipip6 directly over public IPv6 addresses, bypassing IPv4 DPI entirely. Requires IPv6 on both servers.",
    };
    return t(`tunnels.carrier_desc_${c}`, {}, defaults[c] || defaults.fou);
}

function getDefaultMtuForProtoCarrier(proto, carrier) {
    const c = String(carrier || "fou").toLowerCase();
    if (proto === "gre_fou") {
        return { fou: 1392, direct: 1400, "6to4": 1380, "4in6": 1380 }[c] || 1392;
    }
    if (proto === "ipip_fou") {
        return { fou: 1400, direct: 1420, "6to4": 1380, "4in6": 1388 }[c] || 1400;
    }
    return 1400;
}

function getBpfCarrierDescription(carrier) {
    const c = String(carrier || "esp-slim").toLowerCase();
    const map = {
        "esp-slim": ["tunnels.bpf_carrier_desc_esp", "Stateless IP Protocol 50 (ESP) with 28B overhead and zero double-encryption CPU. Ideal replacement for ESP-Direct."],
        "quic-udp": ["tunnels.bpf_carrier_desc_quic", "RFC 9000 QUIC 1-RTT UDP framing (33B overhead) with symmetric per-flow source port rotation across ECMP & RSS cores."],
        "fake-tcp": ["tunnels.bpf_carrier_desc_tcp", "Kernel stateless TCP + TLS 1.3 AppData framing (45B overhead) with real startup handshake to bypass UDP/ESP blocking."],
    };
    const [k, def] = map[c] || map["esp-slim"];
    return t(k, {}, def);
}

function syncWizardBpftunVisibility(updateMtu = false) {
    const isBpf = wizardProto === "bpf_tun";
    const bpfGroup = document.getElementById("wizBpftunGroup");
    if (bpfGroup) bpfGroup.style.display = isBpf ? "block" : "none";
    if (!isBpf) return;
    const carrier = (document.getElementById("wizBpfCarrier")?.value || "esp-slim").toLowerCase();
    const hintEl = document.getElementById("wizBpfCarrierHint");
    if (hintEl) hintEl.textContent = getBpfCarrierDescription(carrier);
    const sniGroup = document.getElementById("wizBpfSniGroup");
    if (sniGroup) sniGroup.style.display = carrier === "fake-tcp" ? "block" : "none";
    const portGroup = document.getElementById("wizPortGroup");
    if (portGroup) portGroup.style.display = carrier === "esp-slim" ? "none" : "block";
    if (updateMtu) {
        const mtuEl = document.getElementById("wizMtu");
        if (mtuEl) mtuEl.value = carrier === "fake-tcp" ? "1400" : "1420";
        const portEl = document.getElementById("wizPort");
        if (portEl && carrier !== "esp-slim") {
            portEl.value = carrier === "fake-tcp" ? "4433" : "8443";
        }
    }
}

export function syncWizardCarrierVisibility(updateMtu = false) {
    const isKernel = wizardProto === "gre_fou" || wizardProto === "ipip_fou";
    const carrierGroup = document.getElementById("wizCarrierGroup");
    const ipv6Group = document.getElementById("wizIpv6Group");
    const hintEl = document.getElementById("wizCarrierHint");
    if (carrierGroup) carrierGroup.style.display = isKernel ? "block" : "none";
    if (!isKernel) {
        if (ipv6Group) ipv6Group.style.display = "none";
        return;
    }
    const carrier = (document.getElementById("wizCarrier")?.value || "fou").toLowerCase();
    if (hintEl) hintEl.textContent = getCarrierDescription(carrier);
    const portGroup = document.getElementById("wizPortGroup");
    if (portGroup) portGroup.style.display = carrier === "fou" ? "block" : "none";
    if (ipv6Group) ipv6Group.style.display = carrier === "4in6" ? "grid" : "none";
    const spoofGroup = document.getElementById("wizSpoofGroup");
    if (spoofGroup) spoofGroup.style.display = carrier === "4in6" ? "none" : "block";
    if (updateMtu) {
        const mtuEl = document.getElementById("wizMtu");
        if (mtuEl) mtuEl.value = String(getDefaultMtuForProtoCarrier(wizardProto, carrier));
    }
}

export function syncWizardDcpiVisibility(updateMtu = false) {
    const dcpiEl = document.getElementById("wizDcpiGroup");
    const isDcpi = wizardProto === "dagger_dcpi";
    if (dcpiEl) dcpiEl.style.display = isDcpi ? "block" : "none";
    if (!isDcpi) return;
    const mode = (document.getElementById("wizDcpiMode")?.value || "icmp").toLowerCase();
    const usesPort = mode === "udp" || mode === "tcp" || mode === "bip";
    const portGroup = document.getElementById("wizPortGroup");
    if (portGroup) portGroup.style.display = usesPort ? "block" : "none";
    const ipv6Group = document.getElementById("wizIpv6Group");
    if (ipv6Group) ipv6Group.style.display = mode === "proto58" ? "grid" : "none";
    const spoofGroup = document.getElementById("wizSpoofGroup");
    if (spoofGroup) spoofGroup.style.display = mode === "proto58" ? "none" : "block";
    if (updateMtu) {
        const mtuEl = document.getElementById("wizMtu");
        if (mtuEl) mtuEl.value = "1280";
    }
}

export function selectWizardProtocol(proto, presetCarrier = null) {
    if (!PROTOCOL_META[proto]) return;
    wizardProto = proto;
    document.querySelectorAll(".wiz-proto-card").forEach(card => {
        const cardProto = card.getAttribute("data-proto");
        const cardCarrier = card.getAttribute("data-preset-carrier");
        let isActive = cardProto === proto;
        if (proto === "gre_fou" && cardCarrier) {
            const effCarrier = presetCarrier || (document.getElementById("wizCarrier")?.value || "fou").toLowerCase();
            isActive = cardCarrier === (effCarrier === "direct" ? "direct" : "fou");
        }
        card.classList.toggle("active", isActive);
    });
    if (proto === "gre_fou" && presetCarrier) {
        const carrierSel = document.getElementById("wizCarrier");
        if (carrierSel) carrierSel.value = presetCarrier;
    }
    const isGre = proto === "gre_fou";
    const isKernel = proto === "gre_fou" || proto === "ipip_fou";
    const isEsp = proto === "esp_direct";
    const isTcp = proto === "tcp_tun";
    const isUdpRot = proto === "udp_rotate";
    const isBpf = proto === "bpf_tun";
    const isBh = proto === "backhaul";
    const isNt = proto === "none_tun";
    const isDcpi = proto === "dagger_dcpi";
    const isXhttp = proto === "xhttp_split";
    const isSpoofable = isKernel || isTcp || isUdpRot || isBpf || isBh || isNt || isDcpi;

    document.getElementById("wizPortGroup").style.display = isEsp ? "none" : "block";
    document.getElementById("wizGreKeyGroup").style.display = isGre ? "block" : "none";
    const wizDirEl = document.getElementById("wizDirectionGroup");
    if (wizDirEl) wizDirEl.style.display = (isEsp || isTcp || isUdpRot || isBpf || isBh || isNt || isDcpi) ? "block" : "none";
    document.getElementById("wizSpoofGroup").style.display = isSpoofable ? "block" : "none";
    syncWizardCarrierVisibility(Boolean(proto === "gre_fou" && presetCarrier));
    syncWizardBpftunVisibility(false);
    syncWizardDcpiVisibility(isDcpi);
    document.getElementById("wizEspEncapGroup").style.display = isEsp ? "block" : "none";
    document.getElementById("wizEspModeGroup").style.display = isEsp ? "block" : "none";
    syncWizardEspEncapVisibility();
    document.getElementById("wizTcpTunGroup").style.display = isTcp ? "grid" : "none";
    const wizBhEl = document.getElementById("wizBackhaulGroup");
    if (wizBhEl) wizBhEl.style.display = isBh ? "grid" : "none";
    syncWizardBackhaulVisibility();
    const wizNtEl = document.getElementById("wizNonetunGroup");
    if (wizNtEl) wizNtEl.style.display = isNt ? "grid" : "none";
    const wizXhttpEl = document.getElementById("wizXhttpSplitGroup");
    if (wizXhttpEl) wizXhttpEl.style.display = isXhttp ? "block" : "none";
    const wizXhttpAdvEl = document.getElementById("wizXhttpAdvGroup");
    if (wizXhttpAdvEl) wizXhttpAdvEl.style.display = isXhttp ? "block" : "none";
    document.getElementById("wizPskGroup").style.display = (isEsp || isTcp || isUdpRot || isBpf || isBh || isNt || isDcpi) ? "block" : "none";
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
            wizRsEl.placeholder = `e.g. ${pickFreeHalfSpoofIp(tidNum)}`;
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
    if (wizardProto === "gre_fou" || wizardProto === "ipip_fou") {
        payload.carrier = (document.getElementById("wizCarrier")?.value || "fou").toLowerCase();
        if (payload.carrier === "4in6") {
            payload.iran_public_ipv6 = (document.getElementById("wizIranIpv6")?.value || "").trim();
            payload.kharej_public_ipv6 = (document.getElementById("wizKharejIpv6")?.value || "").trim();
            payload.local_spoof = "";
            payload.remote_spoof = "";
            delete payload.port;
        } else if (payload.carrier !== "fou") {
            delete payload.port;
        }
    }
    if (wizardProto === "bpf_tun") {
        payload.carrier = (document.getElementById("wizBpfCarrier")?.value || "esp-slim").toLowerCase();
        payload.sni = (document.getElementById("wizBpfSni")?.value || "dl.google.com").trim();
        if (payload.carrier === "esp-slim") {
            delete payload.port;
        }
    }
    if (wizardProto === "backhaul") {
        payload.encapsulation = document.getElementById("wizBhEncap")?.value || "ipx";
        payload.ipx_profile = document.getElementById("wizBhIpxProfile")?.value || "udp";
        if (payload.encapsulation === "tcp") {
            payload.local_spoof = "";
            payload.remote_spoof = "";
        }
    }
    if (wizardProto === "none_tun") {
        payload.ipx_profile = document.getElementById("wizNtProfile")?.value || "tcp";
        const ntEnc = document.getElementById("wizNtEncrypt")?.value || "0";
        payload.encrypt = ntEnc !== "0";
        if (ntEnc === "aes-128-gcm" || ntEnc === "chacha20-poly1305") {
            payload.algorithm = ntEnc;
        } else {
            payload.algorithm = "aes-256-gcm";
        }
        payload.health_port = parseInt(document.getElementById("wizNtHealthPort")?.value || "53", 10);
    }
    if (wizardProto === "dagger_dcpi") {
        payload.ipx_mode = (document.getElementById("wizDcpiMode")?.value || "icmp").toLowerCase();
        payload.dcpi_mode = (document.getElementById("wizDcpiMask")?.value || "1") === "1";
        payload.direction = document.getElementById("wizDirection")?.value || "direct";
        const binUrl = (document.getElementById("wizDcpiBinaryUrl")?.value || "").trim();
        if (binUrl) payload.binary_url = binUrl;
        if (!["udp", "tcp", "bip"].includes(payload.ipx_mode)) {
            delete payload.port;
        }
        if (payload.ipx_mode === "proto58") {
            payload.iran_public_ipv6 = (document.getElementById("wizIranIpv6")?.value || "").trim();
            payload.kharej_public_ipv6 = (document.getElementById("wizKharejIpv6")?.value || "").trim();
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
        replacePairKey = "", retryCount = 0, maxRetries = 12,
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
            if (replacePairKey) {
                setTunnelVisualState(-1, replacePairKey, "is-busy", false);
                if (modal) modal.dataset.rebuildPairKey = "";
            }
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
            const previewPair = job.result?.tunnel_pair;
            const rawPair = job.result?.pair;
            const affectedNodeIds = Array.from(new Set([
                previewPair?.iran?.node_id,
                previewPair?.kharej?.node_id,
                rawPair?.iran_node_id,
                rawPair?.kharej_node_id,
            ].filter(Boolean)));
            if (previewPair && previewPair.pair_id) {
                const existingIdx = findMatchingTunnelIndex(cachedTunnels, previewPair, replacePairKey);
                const wasExistingPair = existingIdx >= 0;
                const oldWireKey = wasExistingPair ? getTunnelPairKey(cachedTunnels[existingIdx], existingIdx) : "";
                const wireSel = (wasExistingPair && oldWireKey && oldWireKey !== previewPair.pair_id)
                    ? `g[data-wire-group][data-wire-tun="${CSS.escape(oldWireKey)}"]`
                    : "";
                animateCanvasTransition(() => {
                    applyLocalWorkspaceMutation(() => {
                        if (existingIdx >= 0) {
                            cachedTunnels[existingIdx] = previewPair;
                        } else {
                            cachedTunnels.push(previewPair);
                        }
                        if (!(prevTunnelKeys instanceof Set) || !prevTunnelKeys.has(previewPair.pair_id)) {
                            recentlyAddedTunnelKeys.add(previewPair.pair_id);
                        }
                    });
                }, wireSel);
                if (modal) modal.dataset.completedPairId = String(previewPair.pair_id);
                if (wasExistingPair) {
                    flashCanvasEntity("tunnel", previewPair.pair_id, "ok");
                }
            }
            if (affectedNodeIds.length > 0) {
                loadTunnelsWorkspace(false, { prevTunnelKeys, nodeIds: affectedNodeIds, silent: true });
            } else {
                loadTunnelsWorkspace(false, { prevTunnelKeys, force: true, silent: Boolean(previewPair) });
            }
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

        if (replacePairKey) {
            setTunnelVisualState(-1, replacePairKey, "is-busy", false);
            if (modal) modal.dataset.rebuildPairKey = "";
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
        await loadTunnelsWorkspace(false, { prevTunnelKeys, force: true, silent: cachedNodes.length > 0 });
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

function pickFreeHalfSpoofIp(preferredOctet, excludeIdx = -1) {
    const pref = (Number.isFinite(preferredOctet) && preferredOctet >= 1 && preferredOctet <= 254) ? preferredOctet : 1;
    const used = new Set();
    const re = /194\.225\.152\.(\d{1,3})\b/;
    const recordIp = val => {
        const m = re.exec(String(val || ""));
        if (m) {
            const o = parseInt(m[1], 10);
            if (o >= 1 && o <= 254) used.add(o);
        }
    };
    (cachedTunnels || []).forEach((tun, idx) => {
        if (idx === excludeIdx || !tun) return;
        recordIp(tun.local_spoof);
        recordIp(tun.remote_spoof);
        recordIp(tun.iran?.local_spoof);
        recordIp(tun.iran?.remote_spoof);
        recordIp(tun.kharej?.local_spoof);
        recordIp(tun.kharej?.remote_spoof);
    });
    if (!used.has(pref)) return `194.225.152.${pref}`;
    for (let cand = 1; cand <= 254; cand++) {
        if (!used.has(cand)) return `194.225.152.${cand}`;
    }
    return `194.225.152.${pref}`;
}

function applyHalfSpoofInputs(lsId, rsId, iranIp, rawTunnelId, excludeIdx = -1) {
    const tidRaw = parseInt(rawTunnelId || "1", 10);
    const octet = (Number.isFinite(tidRaw) && tidRaw >= 1 && tidRaw <= 254) ? tidRaw : 1;
    const lsEl = document.getElementById(lsId);
    const rsEl = document.getElementById(rsId);
    if (lsEl && iranIp) lsEl.value = String(iranIp).trim();
    if (rsEl) rsEl.value = pickFreeHalfSpoofIp(octet, excludeIdx);
}

function syncRebuildCarrierVisibility() {
    const carrierGroup = document.getElementById("rebCarrierGroup");
    const isKernel = carrierGroup && carrierGroup.style.display !== "none";
    const ipv6Group = document.getElementById("rebIpv6Group");
    if (!isKernel) {
        if (ipv6Group) ipv6Group.style.display = "none";
        return;
    }
    const carrier = (document.getElementById("rebCarrier")?.value || "fou").toLowerCase();
    const hintEl = document.getElementById("rebCarrierHint");
    if (hintEl) hintEl.textContent = getCarrierDescription(carrier);
    const portGroup = document.getElementById("rebPortGroup");
    if (portGroup) portGroup.style.display = carrier === "fou" ? "block" : "none";
    if (ipv6Group) ipv6Group.style.display = carrier === "4in6" ? "grid" : "none";
    const spoofGroup = document.getElementById("rebSpoofGroup");
    if (spoofGroup) spoofGroup.style.display = carrier === "4in6" ? "none" : "block";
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

function syncRebuildBpftunVisibility(updateDefaults = false) {
    const rebBpfGroup = document.getElementById("rebBpftunGroup");
    if (!rebBpfGroup || rebBpfGroup.style.display === "none") return;
    const carrier = (document.getElementById("rebBpfCarrier")?.value || "esp-slim").toLowerCase();
    const hintEl = document.getElementById("rebBpfCarrierHint");
    if (hintEl) hintEl.textContent = getBpfCarrierDescription(carrier);
    const sniGroup = document.getElementById("rebBpfSniGroup");
    if (sniGroup) sniGroup.style.display = carrier === "fake-tcp" ? "block" : "none";
    const portGroup = document.getElementById("rebPortGroup");
    if (portGroup) portGroup.style.display = carrier === "esp-slim" ? "none" : "block";
    if (updateDefaults) {
        const mtuEl = document.getElementById("rebMtu");
        if (mtuEl) mtuEl.value = carrier === "fake-tcp" ? "1400" : "1420";
        const portEl = document.getElementById("rebPort");
        if (portEl && carrier !== "esp-slim" && (!portEl.value || Number(portEl.value) === 0 || Number(portEl.value) === 4501)) {
            portEl.value = carrier === "fake-tcp" ? "4433" : "8443";
        }
    }
}

function syncRebuildDcpiVisibility() {
    const dcpiGroup = document.getElementById("rebDcpiGroup");
    if (!dcpiGroup || dcpiGroup.style.display === "none") return;
    const mode = (document.getElementById("rebDcpiMode")?.value || "icmp").toLowerCase();
    const usesPort = mode === "udp" || mode === "tcp" || mode === "bip";
    const portGroup = document.getElementById("rebPortGroup");
    if (portGroup) portGroup.style.display = usesPort ? "block" : "none";
    const ipv6Group = document.getElementById("rebIpv6Group");
    if (ipv6Group) ipv6Group.style.display = mode === "proto58" ? "grid" : "none";
    const spoofGroup = document.getElementById("rebSpoofGroup");
    if (spoofGroup) spoofGroup.style.display = mode === "proto58" ? "none" : "block";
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
    const isBpf = tun.protocol === "bpf_tun";
    const isBh = tun.protocol === "backhaul";
    const isNt = tun.protocol === "none_tun";
    const isDcpi = tun.protocol === "dagger_dcpi";
    const isXhttp = tun.protocol === "xhttp_split";
    const isSpoofable = tun.protocol === "gre_fou" || tun.protocol === "ipip_fou" || isTcp || isUdpRot || isBpf || isBh || isNt || isDcpi;
    const rebDirEl = document.getElementById("rebDirectionGroup");
    if (rebDirEl) rebDirEl.style.display = (isEsp || isTcp || isUdpRot || isBpf || isBh || isNt || isDcpi) ? "block" : "none";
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

    const isKernel = tun.protocol === "gre_fou" || tun.protocol === "ipip_fou";
    const rebCarrierGroup = document.getElementById("rebCarrierGroup");
    if (rebCarrierGroup) rebCarrierGroup.style.display = isKernel ? "block" : "none";
    if (isKernel) {
        const curCarrier = String(tun.carrier || ir?.carrier || kh?.carrier || "fou").toLowerCase();
        const rebCarrierSel = document.getElementById("rebCarrier");
        if (rebCarrierSel) rebCarrierSel.value = ["fou", "direct", "6to4", "4in6"].includes(curCarrier) ? curCarrier : "fou";
        const irV6El = document.getElementById("rebIranIpv6");
        const khV6El = document.getElementById("rebKharejIpv6");
        if (irV6El) irV6El.value = String(tun.iran_public_ipv6 || ir?.local_v6 || kh?.remote_v6 || "").trim();
        if (khV6El) khV6El.value = String(tun.kharej_public_ipv6 || kh?.local_v6 || ir?.remote_v6 || "").trim();
    } else {
        const rebIpv6Group = document.getElementById("rebIpv6Group");
        if (rebIpv6Group) rebIpv6Group.style.display = "none";
    }

    const rebMtuEl = document.getElementById("rebMtu");
    if (rebMtuEl) {
        rebMtuEl.min = (isDcpi || isNt) ? "576" : "1200";
        rebMtuEl.max = isDcpi ? "1400" : (isNt ? "1500" : "1472");
        rebMtuEl.value = String(tun.mtu || (isDcpi ? 1280 : 1400));
    }
    document.getElementById("rebPort").value = String(tun.port || (isDcpi ? 8443 : (isKernel ? 4500 : 4501)));
    document.getElementById("rebPortGroup").style.display = isEsp ? "none" : (isKernel ? ((document.getElementById("rebCarrier")?.value || "fou") === "fou" ? "block" : "none") : (tun.port ? "block" : "none"));
    document.getElementById("rebEspEncapGroup").style.display = isEsp ? "block" : "none";
    const rebSpoofGroup = document.getElementById("rebSpoofGroup");
    if (rebSpoofGroup) rebSpoofGroup.style.display = isSpoofable ? "block" : "none";
    // Apply carrier visibility after port & spoof groups are set so 4in6 cleanly hides both
    if (isKernel) syncRebuildCarrierVisibility();
    const rebTcpGroup = document.getElementById("rebTcpTunGroup");
    if (rebTcpGroup) rebTcpGroup.style.display = isTcp ? "grid" : "none";
    const rebBhGroup = document.getElementById("rebBackhaulGroup");
    if (rebBhGroup) rebBhGroup.style.display = isBh ? "grid" : "none";
    const rebNtGroup = document.getElementById("rebNonetunGroup");
    if (rebNtGroup) rebNtGroup.style.display = isNt ? "grid" : "none";
    const rebBpfGroup = document.getElementById("rebBpftunGroup");
    if (rebBpfGroup) rebBpfGroup.style.display = isBpf ? "block" : "none";
    if (isBpf) {
        const curBpfCarrier = String(tun.carrier || ir?.carrier || kh?.carrier || "esp-slim").toLowerCase();
        const rebBpfSel = document.getElementById("rebBpfCarrier");
        if (rebBpfSel) rebBpfSel.value = ["esp-slim", "quic-udp", "fake-tcp"].includes(curBpfCarrier) ? curBpfCarrier : "esp-slim";
        const rebBpfSni = document.getElementById("rebBpfSni");
        if (rebBpfSni) rebBpfSni.value = String(tun.sni || ir?.sni || kh?.sni || "dl.google.com");
        syncRebuildBpftunVisibility(false);
    }
    if (isBh) {
        const rebBhEncap = document.getElementById("rebBhEncap");
        if (rebBhEncap) rebBhEncap.value = (tun.encapsulation || ir?.encapsulation || "ipx").toLowerCase();
        const rebBhProf = document.getElementById("rebBhIpxProfile");
        if (rebBhProf) rebBhProf.value = (tun.ipx_profile || ir?.ipx_profile || "udp").toLowerCase();
        syncRebuildBackhaulVisibility();
    }
    if (isNt) {
        const rebNtProf = document.getElementById("rebNtProfile");
        if (rebNtProf) rebNtProf.value = (tun.ipx_profile || ir?.ipx_profile || "tcp").toLowerCase();
        const rebNtEnc = document.getElementById("rebNtEncrypt");
        if (rebNtEnc) {
            const encEnabled = Boolean(tun.encrypt ?? ir?.encrypt ?? false);
            const alg = String(tun.algorithm || ir?.algorithm || "aes-256-gcm").toLowerCase();
            rebNtEnc.value = !encEnabled ? "0" : (alg === "aes-128-gcm" || alg === "chacha20-poly1305" ? alg : "1");
        }
        const rebNtHp = document.getElementById("rebNtHealthPort");
        if (rebNtHp) rebNtHp.value = String(tun.health_port ?? ir?.health_port ?? 53);
    }
    const rebDcpiGroup = document.getElementById("rebDcpiGroup");
    if (rebDcpiGroup) rebDcpiGroup.style.display = isDcpi ? "block" : "none";
    if (isDcpi) {
        const curMode = String(tun.ipx_mode || ir?.ipx_mode || kh?.ipx_mode || "icmp").toLowerCase();
        const modeSel = document.getElementById("rebDcpiMode");
        if (modeSel) modeSel.value = ["icmp", "gre", "proto58", "ipip", "udp", "tcp", "bip"].includes(curMode) ? curMode : "icmp";
        const maskSel = document.getElementById("rebDcpiMask");
        if (maskSel) maskSel.value = (tun.dcpi_mode ?? ir?.dcpi_mode ?? kh?.dcpi_mode ?? true) ? "1" : "0";
        const binEl = document.getElementById("rebDcpiBinaryUrl");
        if (binEl) binEl.value = "";
        const irV6El = document.getElementById("rebIranIpv6");
        const khV6El = document.getElementById("rebKharejIpv6");
        if (irV6El) irV6El.value = String(tun.iran_public_ipv6 || ir?.local_v6 || kh?.remote_v6 || "").trim();
        if (khV6El) khV6El.value = String(tun.kharej_public_ipv6 || kh?.local_v6 || ir?.remote_v6 || "").trim();
        syncRebuildDcpiVisibility();
    }
    const rebXhttpGroup = document.getElementById("rebXhttpSplitGroup");
    if (rebXhttpGroup) rebXhttpGroup.style.display = isXhttp ? "block" : "none";
    if (isXhttp) {
        const setRX = (id, v) => {
            const el = document.getElementById(id);
            if (el) el.value = v !== undefined && v !== null ? String(v) : "";
        };
        const pickXhttpPort = (fallback, ...vals) => {
            for (const v of vals) {
                if (v !== undefined && v !== null && v !== "" && !Number.isNaN(Number(v))) return Number(v);
            }
            return fallback;
        };
        setRX("rebXhttpUploadDomain", tun.upload_domain || ir?.upload_domain || "");
        setRX("rebXhttpPublicPort", pickXhttpPort(443, tun.public_port, ir?.public_port));
        setRX("rebXhttpDownloadDomain", tun.download_domain || ir?.download_domain || kh?.download_domain || "");
        setRX("rebXhttpDownloadPort", pickXhttpPort(8445, tun.download_port, kh?.download_port, ir?.download_port));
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
            rsEl.placeholder = `e.g. ${pickFreeHalfSpoofIp(tidNum, rebuildTargetIdx)}`;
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
    const minMtu = (tun.protocol === "dagger_dcpi" || tun.protocol === "none_tun") ? 576 : 1200;
    const maxMtu = tun.protocol === "dagger_dcpi" ? 1400 : (tun.protocol === "none_tun" ? 1500 : 1472);
    if (mtuVal >= minMtu && mtuVal <= maxMtu) payload.mtu = mtuVal;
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
    if (tun.protocol === "gre_fou" || tun.protocol === "ipip_fou") {
        payload.carrier = (document.getElementById("rebCarrier")?.value || "fou").toLowerCase();
        if (payload.carrier === "4in6") {
            payload.iran_public_ipv6 = (document.getElementById("rebIranIpv6")?.value || "").trim();
            payload.kharej_public_ipv6 = (document.getElementById("rebKharejIpv6")?.value || "").trim();
            payload.local_spoof = "";
            payload.remote_spoof = "";
            delete payload.port;
        } else if (payload.carrier !== "fou") {
            delete payload.port;
        }
    }
    if (tun.protocol === "gre_fou" || tun.protocol === "ipip_fou" || tun.protocol === "tcp_tun" || tun.protocol === "udp_rotate" || tun.protocol === "backhaul" || tun.protocol === "none_tun" || tun.protocol === "dagger_dcpi") {
        if (payload.carrier !== "4in6") {
            payload.local_spoof = (document.getElementById("rebLocalSpoof")?.value || "").trim();
            payload.remote_spoof = (document.getElementById("rebRemoteSpoof")?.value || "").trim();
        }
    }
    if (tun.protocol === "esp_direct" || tun.protocol === "tcp_tun" || tun.protocol === "udp_rotate" || tun.protocol === "bpf_tun" || tun.protocol === "backhaul" || tun.protocol === "none_tun" || tun.protocol === "dagger_dcpi") {
        payload.direction = document.getElementById("rebDirection")?.value || "direct";
    }
    if (tun.protocol === "bpf_tun") {
        payload.carrier = (document.getElementById("rebBpfCarrier")?.value || "esp-slim").toLowerCase();
        payload.sni = (document.getElementById("rebBpfSni")?.value || "dl.google.com").trim();
        if (payload.carrier === "esp-slim") {
            delete payload.port;
        }
    }
    if (tun.protocol === "backhaul") {
        payload.encapsulation = document.getElementById("rebBhEncap")?.value || "ipx";
        payload.ipx_profile = document.getElementById("rebBhIpxProfile")?.value || "udp";
        if (payload.encapsulation === "tcp") {
            payload.local_spoof = "";
            payload.remote_spoof = "";
        }
    }
    if (tun.protocol === "dagger_dcpi") {
        payload.ipx_mode = (document.getElementById("rebDcpiMode")?.value || "icmp").toLowerCase();
        payload.dcpi_mode = (document.getElementById("rebDcpiMask")?.value || "1") === "1";
        const binUrl = (document.getElementById("rebDcpiBinaryUrl")?.value || "").trim();
        if (binUrl) payload.binary_url = binUrl;
        if (!["udp", "tcp", "bip"].includes(payload.ipx_mode)) {
            delete payload.port;
        }
        if (payload.ipx_mode === "proto58") {
            payload.iran_public_ipv6 = (document.getElementById("rebIranIpv6")?.value || "").trim();
            payload.kharej_public_ipv6 = (document.getElementById("rebKharejIpv6")?.value || "").trim();
            payload.local_spoof = "";
            payload.remote_spoof = "";
        }
    }
    if (tun.protocol === "none_tun") {
        payload.ipx_profile = document.getElementById("rebNtProfile")?.value || "tcp";
        const rebEnc = document.getElementById("rebNtEncrypt")?.value || "0";
        payload.encrypt = rebEnc !== "0";
        payload.algorithm = (rebEnc === "aes-128-gcm" || rebEnc === "chacha20-poly1305") ? rebEnc : "aes-256-gcm";
        payload.health_port = parseInt(document.getElementById("rebNtHealthPort")?.value || "53", 10);
    }
    if (tun.protocol === "xhttp_split") {
        const pp = parseInt(document.getElementById("rebXhttpPublicPort")?.value || "443", 10);
        if (pp >= 1 && pp <= 65535) payload.public_port = pp;
        const rawDp = (document.getElementById("rebXhttpDownloadPort")?.value || "").trim();
        if (rawDp !== "") {
            const dp = parseInt(rawDp, 10);
            if (Number.isFinite(dp) && dp >= 0 && dp <= 65535) payload.download_port = dp;
        }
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
        const replacePairKey = getTunnelPairKey(tun, rebuildTargetIdx);
        const pollToken = beginModalJobTracking(
            "rebuildTunnelModal",
            data.job_id,
            () => rebuildJobPollTimer,
            () => { rebuildJobPollTimer = null; }
        );
        const rebModal = document.getElementById("rebuildTunnelModal");
        if (rebModal) rebModal.dataset.rebuildPairKey = replacePairKey;
        setTunnelVisualState(rebuildTargetIdx, replacePairKey, "is-busy", true);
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
            replacePairKey,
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
    const affectedNodeIds = Array.from(new Set([tun.iran?.node_id, tun.kharej?.node_id].filter(Boolean)));
    const isDelete = action === "delete";
    const visualCls = isDelete ? "is-pending-delete" : "is-busy";
    if (!isDelete) {
        setTunnelActionButtonsBusy(idx, action, true);
        setTunnelVisualState(idx, actionKey, visualCls, true);
    }
    showToast(t("tunnels.action_running", { action }, `Running '${action}'...`), "info");

    const deleteMatchKeys = isDelete
        ? [actionKey, tun.pair_id ? String(tun.pair_id) : ""].filter(Boolean)
        : [];
    const rollbackIdx = idx;

    if (isDelete) {
        deleteMatchKeys.forEach(k => pendingDeleteTunnelKeys.add(k));
        const escKey = CSS.escape(String(actionKey));
        animateCanvasTransition(() => {
            applyLocalWorkspaceMutation(() => {
                cachedTunnels = cachedTunnels.filter((item, itemIdx) => {
                    if (!item) return false;
                    if (tun.pair_id && item.pair_id === tun.pair_id) return false;
                    return getTunnelPairKey(item, itemIdx) !== actionKey;
                });
            });
        }, `g[data-wire-group][data-wire-tun="${escKey}"]`);
    }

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
            if (job?.authExpired) {
                deleteMatchKeys.forEach(k => pendingDeleteTunnelKeys.delete(k));
                return;
            }
            actionResult = job?.result || {};
        }
        succeeded = true;
        const extraNotes = [actionResult?.auto_port_note, actionResult?.auto_encap_note].filter(Boolean).join(" ");
        const doneMsg = extraNotes || t("tunnels.action_done", { action }, `Tunnel '${action}' completed`);
        showToast(doneMsg, "success");
    } catch (e) {
        if (isDelete) {
            deleteMatchKeys.forEach(k => pendingDeleteTunnelKeys.delete(k));
            animateCanvasTransition(() => {
                applyLocalWorkspaceMutation(() => {
                    const alreadyPresent = cachedTunnels.some((item, itemIdx) => {
                        if (!item) return false;
                        if (tun.pair_id && item.pair_id === tun.pair_id) return true;
                        return getTunnelPairKey(item, itemIdx) === actionKey;
                    });
                    if (!alreadyPresent) {
                        const insertAt = Math.max(0, Math.min(rollbackIdx, cachedTunnels.length));
                        cachedTunnels.splice(insertAt, 0, tun);
                    }
                });
            });
            flashCanvasEntity("tunnel", actionKey, "err");
        } else {
            setTunnelVisualState(idx, actionKey, visualCls, false);
        }
        showToast(e.message || "Tunnel action failed", "error");
    } finally {
        pendingTunnelActions.delete(actionKey);
        if (!isDelete) {
            setTunnelVisualState(idx, actionKey, visualCls, false);
            setTunnelActionButtonsBusy(idx, action, false);
        }
        if (succeeded && !isDelete) {
            flashCanvasEntity("tunnel", actionKey, "ok");
        }
        if (succeeded) {
            const refreshPromise = affectedNodeIds.length > 0
                ? loadTunnelsWorkspace(false, { nodeIds: affectedNodeIds, silent: true })
                : (!isDelete ? loadTunnelsWorkspace(false, { force: true, silent: true }) : Promise.resolve());
            Promise.resolve(refreshPromise).finally(() => {
                deleteMatchKeys.forEach(k => pendingDeleteTunnelKeys.delete(k));
            });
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
    const isSpoofable = protocol === "tcp_tun" || protocol === "udp_rotate" || protocol === "bpf_tun" || protocol === "gre_fou" || protocol === "ipip_fou" || protocol === "backhaul" || protocol === "none_tun" || protocol === "dagger_dcpi";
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
        const realityBox = document.getElementById("xhttpLinkRealityFields");
        const dlPortInp = document.getElementById("xhttpLinkDownloadPortOverride");
        const secMode = String(tun?.security_mode || tun?.iran?.security_mode || tun?.kharej?.security_mode || "tls").toLowerCase();
        if (realityBox) {
            realityBox.style.display = (model.protocol === "xhttp_split" && secMode === "reality") ? "grid" : "none";
        }
        if (dlPortInp) {
            const rawDp = tun?.download_port ?? tun?.kharej?.download_port ?? tun?.iran?.download_port;
            dlPortInp.value = (rawDp !== undefined && rawDp !== null && rawDp !== "") ? String(rawDp) : (secMode === "reality" ? "0" : "8445");
        }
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
    window.openTunnelSpeedTest = idx => openTunnelSpeedTestModal({ tunnels: cachedTunnels, nodes: cachedNodes, idx });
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
    document.getElementById("btnSpeedTestTunnels")?.addEventListener("click", () => {
        openTunnelSpeedTestModal({ tunnels: cachedTunnels, nodes: cachedNodes, idx: -1 });
    });
    document.getElementById("btnAddNode")?.addEventListener("click", () => openAddNodeModal());
    document.getElementById("btnCreateTunnel")?.addEventListener("click", () => openCreateTunnelModal());
    initTunnelSpeedTestModal();

    initTunnelsCanvas({
        onAddNode: opts => openAddNodeModal(opts),
        onCreateTunnel: opts => openCreateTunnelModal(opts),
        onEditNode: nodeId => openEditNodeModal(nodeId),
        onTestNodeSsh: nodeId => testNodeSsh(nodeId),
        onRefreshNode: nodeId => refreshNodeItem(nodeId),
        onNodeOokla: nodeId => openTunnelSpeedTestModal({ tunnels: cachedTunnels, nodes: cachedNodes, tab: "ookla", nodeId }),
        onDeleteNode: nodeId => deleteNodeItem(nodeId),
        onTestTunnel: idx => runTunnelTest(idx),
        onSpeedTestTunnel: idx => openTunnelSpeedTestModal({ tunnels: cachedTunnels, nodes: cachedNodes, idx }),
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
    document.getElementById("wizCarrier")?.addEventListener("change", () => syncWizardCarrierVisibility(true));
    document.getElementById("wizBpfCarrier")?.addEventListener("change", () => syncWizardBpftunVisibility(true));
    document.getElementById("wizDcpiMode")?.addEventListener("change", () => syncWizardDcpiVisibility(false));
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
            rsEl.placeholder = `e.g. ${pickFreeHalfSpoofIp(tidNum)}`;
        }
    });
    document.getElementById("wizIranNode")?.addEventListener("change", refreshTunnelRecommendation);
    document.getElementById("wizKharejNode")?.addEventListener("change", refreshTunnelRecommendation);

    document.getElementById("btnCloseRebuildTunnel")?.addEventListener("click", closeRebuildTunnelModal);
    document.getElementById("btnCancelRebuildTunnel")?.addEventListener("click", closeRebuildTunnelModal);
    document.getElementById("btnRebDone")?.addEventListener("click", closeRebuildTunnelModal);
    document.getElementById("rebCarrier")?.addEventListener("change", syncRebuildCarrierVisibility);
    document.getElementById("rebBpfCarrier")?.addEventListener("change", () => syncRebuildBpftunVisibility(true));
    document.getElementById("rebEncap")?.addEventListener("change", syncRebuildEspEncapVisibility);
    document.getElementById("rebBhEncap")?.addEventListener("change", syncRebuildBackhaulVisibility);
    document.getElementById("rebDcpiMode")?.addEventListener("change", syncRebuildDcpiVisibility);
    document.getElementById("btnRebHalfSpoof")?.addEventListener("click", () => {
        const tun = cachedTunnels[rebuildTargetIdx];
        if (!tun || !tun.iran) return;
        const iranIp = tun.iran.local_real || getNodeById(tun.iran.node_id)?.host || "";
        applyHalfSpoofInputs("rebLocalSpoof", "rebRemoteSpoof", iranIp, tun.iran.id, rebuildTargetIdx);
    });
    document.getElementById("btnRebClearSpoof")?.addEventListener("click", () => {
        const lsEl = document.getElementById("rebLocalSpoof");
        const rsEl = document.getElementById("rebRemoteSpoof");
        if (lsEl) lsEl.value = "";
        if (rsEl) rsEl.value = "";
    });
    document.getElementById("rebuildTunnelForm")?.addEventListener("submit", handleRebuildTunnelSubmit);

    document.querySelectorAll(".wiz-proto-card").forEach(card => {
        card.addEventListener("click", () => selectWizardProtocol(card.getAttribute("data-proto"), card.getAttribute("data-preset-carrier") || null));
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
        const secMode = String(tun.security_mode || tun.iran?.security_mode || tun.kharej?.security_mode || "tls").toLowerCase();
        const pickPort = (fallback, ...vals) => {
            for (const v of vals) {
                if (v !== undefined && v !== null && v !== "" && !Number.isNaN(Number(v))) return Number(v);
            }
            return fallback;
        };
        const rawDlOverride = (document.getElementById("xhttpLinkDownloadPortOverride")?.value || "").trim();
        const dlPort = rawDlOverride !== "" && !Number.isNaN(Number(rawDlOverride))
            ? Number(rawDlOverride)
            : pickPort(secMode === "reality" ? 0 : 8445, tun.download_port, tun.kharej?.download_port, tun.iran?.download_port);
        const linkReq = {
            uuid: uuidVal,
            remark: remarkVal,
            security_mode: secMode,
            upload_domain: tun.upload_domain || tun.iran?.upload_domain || "",
            iran_public_ip: tun.iran?.local_real || "",
            public_port: pickPort(443, tun.public_port, tun.iran?.public_port),
            download_domain: tun.download_domain || tun.iran?.download_domain || tun.kharej?.download_domain || "",
            download_port: dlPort,
            kharej_public_ip: tun.kharej?.local_real || tun.iran?.remote_real || "",
            download_tls_name: tun.download_tls_name || tun.iran?.download_tls_name || tun.kharej?.download_tls_name || "",
            route_path: tun.route_path || tun.iran?.route_path || tun.kharej?.route_path || "/xhttp",
        };
        if (secMode === "reality") {
            linkReq.reality_public_key = (document.getElementById("xhttpLinkRealityPbk")?.value || "").trim();
            linkReq.reality_short_id = (document.getElementById("xhttpLinkRealitySid")?.value || "").trim();
            linkReq.reality_server_name = (document.getElementById("xhttpLinkRealitySni")?.value || "").trim() || "www.speedtest.net";
        }
        try {
            const res = await fetch(`${API_BASE}/tunnels/xhttp-link`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(linkReq),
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
