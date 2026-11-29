// ============================================================================
// XForwarder Web UI - n8n-Inspired Workflow Canvas & Topology Inspector
// ============================================================================

import { escapeHtml } from "./utils.js";
import { t, onLanguageChanged } from "./i18n.js";

const VIEW_STORAGE_KEY = "xfwd_tunnels_view";

let currentView = "canvas";
let selectedItem = null; // { kind: "tunnel" | "node" | "external", id: string }
let hoveredItem = null;
let lastState = { nodes: [], tunnels: [], nodeErrors: {}, protoMeta: {} };
let actionHandlers = {};
let resizeObserver = null;
let redrawRaf = 0;

const PROTO_ICONS = {
    ipip_fou: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>`,
    gre_fou: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2L2 7l10 5 10-5-10-5z"/><path d="M2 17l10 5 10-5"/><path d="M2 12l10 5 10-5"/></svg>`,
    esp_direct: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>`,
    tcp_tun: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg>`,
};

const SERVER_ICON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="3" width="20" height="7" rx="2"/><rect x="2" y="14" width="20" height="7" rx="2"/><line x1="6" y1="6.5" x2="6.01" y2="6.5"/><line x1="6" y1="17.5" x2="6.01" y2="17.5"/></svg>`;

function getStoredView() {
    try {
        const v = localStorage.getItem(VIEW_STORAGE_KEY);
        return v === "cards" ? "cards" : "canvas";
    } catch (_) {
        return "canvas";
    }
}

export function getCanvasViewMode() {
    return currentView;
}

export function setCanvasViewMode(mode) {
    currentView = mode === "cards" ? "cards" : "canvas";
    try {
        localStorage.setItem(VIEW_STORAGE_KEY, currentView);
    } catch (_) { }

    const canvasPane = document.getElementById("tunnelsCanvasPane");
    const cardsPane = document.getElementById("tunnelsCardsPane");
    const btnCanvas = document.getElementById("btnTunnelsViewCanvas");
    const btnCards = document.getElementById("btnTunnelsViewCards");

    if (canvasPane) canvasPane.style.display = currentView === "canvas" ? "block" : "none";
    if (cardsPane) cardsPane.style.display = currentView === "cards" ? "block" : "none";
    if (btnCanvas) btnCanvas.classList.toggle("is-active", currentView === "canvas");
    if (btnCards) btnCards.classList.toggle("is-active", currentView === "cards");

    if (currentView === "canvas") {
        scheduleRedrawCanvasWires();
    }
}

function getTunnelKey(tun, idx) {
    return String(tun.pair_id || `${tun.protocol || "tun"}:${idx}`);
}

function buildCanvasTopology(nodes, tunnels) {
    const nodeMap = new Map(nodes.map(n => [n.id, n]));
    const sourceIds = new Set();
    const exitIds = new Set();

    nodes.forEach(n => {
        if (n.is_primary || n.role_hint === "iran") {
            sourceIds.add(n.id);
        }
    });

    const pairedTunnels = [];
    const edgeSpecs = [];

    tunnels.forEach((tun, idx) => {
        const ir = tun?.iran;
        const kh = tun?.kharej;
        if (!ir?.node_id || !kh?.node_id || ir.node_id === kh.node_id) return;
        if (!nodeMap.has(ir.node_id) || !nodeMap.has(kh.node_id)) return;

        sourceIds.add(ir.node_id);
        if (!nodeMap.get(kh.node_id).is_primary) {
            exitIds.add(kh.node_id);
        }

        const tunKey = getTunnelKey(tun, idx);
        pairedTunnels.push({ tun, idx, key: tunKey });
        edgeSpecs.push({
            tunKey,
            idx,
            status: tun.status || "down",
            srcDomId: `node:${ir.node_id}`,
            tunDomId: `tun:${tunKey}`,
            dstDomId: `node:${kh.node_id}`,
        });
    });

    nodes.forEach(n => {
        if (!sourceIds.has(n.id)) exitIds.add(n.id);
    });

    return {
        sources: nodes.filter(n => sourceIds.has(n.id)),
        exits: nodes.filter(n => exitIds.has(n.id)),
        pairedTunnels,
        edges: edgeSpecs,
    };
}

function ensureValidSelection(layout) {
    if (selectedItem) {
        if (selectedItem.kind === "tunnel" && layout.pairedTunnels.some(p => p.key === selectedItem.id)) return;
        if (selectedItem.kind === "node" && lastState.nodes.some(n => n.id === selectedItem.id)) return;
    }
    if (layout.pairedTunnels.length > 0) {
        selectedItem = { kind: "tunnel", id: layout.pairedTunnels[0].key };
    } else if (layout.sources.length > 0) {
        selectedItem = { kind: "node", id: layout.sources[0].id };
    } else if (lastState.nodes.length > 0) {
        selectedItem = { kind: "node", id: lastState.nodes[0].id };
    } else {
        selectedItem = null;
    }
}

function renderServerCanvasNode(node, columnKind) {
    const prof = node.profile || {};
    const isOnline = node.status === "online";
    const isSel = selectedItem?.kind === "node" && selectedItem.id === node.id;
    const ramShort = prof.ram_mb ? (prof.ram_mb >= 1024 ? `${(prof.ram_mb / 1024).toFixed(0)}G` : `${prof.ram_mb}M`) : "--";
    const hwSummary = `${prof.cpu_cores || "--"} vCPU · ${ramShort} · MTU ${prof.wan_mtu || "--"}`;
    const roleTag = node.is_primary
        ? t("nodes.badge_local", {}, "LOCAL HOST")
        : (node.key_enrolled ? t("nodes.badge_key", {}, "SSH Key") : t("nodes.badge_pwd", {}, "Password"));

    return `
    <div class="n8n-node n8n-node-server ${node.is_primary ? "is-trigger" : "is-exit"} ${isSel ? "is-selected" : ""} ${isOnline ? "is-online" : "is-offline"}"
         data-entity-kind="node" data-entity-id="${escapeHtml(node.id)}" data-wire-node="node:${escapeHtml(node.id)}" tabindex="0">
        ${columnKind === "exit" ? `<span class="n8n-port n8n-port-in" data-port-in="node:${escapeHtml(node.id)}" aria-hidden="true"></span>` : ""}
        <div class="n8n-node-icon ${node.is_primary ? "tone-emerald" : "tone-cyan"}">
            ${SERVER_ICON}
            <span class="n8n-node-dot ${isOnline ? "dot-up" : "dot-down"}"></span>
        </div>
        <div class="n8n-node-body">
            <div class="n8n-node-top">
                <span class="n8n-node-title" title="${escapeHtml(node.label || node.host)}">${escapeHtml(node.label || node.host)}</span>
                <span class="n8n-node-badge">${escapeHtml(roleTag)}</span>
            </div>
            <div class="n8n-node-sub font-mono ltr-mono">${escapeHtml(node.username || "root")}@${escapeHtml(node.host)}:${node.port || 22}</div>
            <div class="n8n-node-meta font-mono ltr-mono">${escapeHtml(hwSummary)}</div>
        </div>
        ${columnKind === "source" ? `
        <span class="n8n-port n8n-port-out" data-port-out="node:${escapeHtml(node.id)}">
            <button type="button" class="n8n-port-add-btn" data-add-from-node="${escapeHtml(node.id)}" title="${escapeHtml(t("tunnels.connect_from_btn", {}, "+ Connect Tunnel"))}" aria-label="${escapeHtml(t("tunnels.connect_from_btn", {}, "+ Connect Tunnel"))}">+</button>
        </span>` : ""}
    </div>`;
}

function renderTunnelCanvasNode(tun, idx) {
    const key = getTunnelKey(tun, idx);
    const meta = lastState.protoMeta[tun.protocol] || { nameKey: tun.protocol };
    const protoTitle = t(meta.nameKey, {}, tun.protocol).replace(/\s*\(.*?\)\s*/g, "").trim() || tun.protocol;
    const labelText = tun.label || protoTitle;
    const isSel = selectedItem?.kind === "tunnel" && selectedItem.id === key;
    const st = tun.status || "down";
    const statusCls = st === "up" ? "badge-up" : (st === "degraded" ? "badge-warn" : "badge-down");
    const ir = tun.iran;
    const ifaceText = ir?.ifname || tun.kharej?.ifname || "--";
    const subnetText = tun.subnet_prefix ? `${tun.subnet_prefix}.0/30` : "--";
    const toneMap = { ipip_fou: "tone-emerald", gre_fou: "tone-cyan", esp_direct: "tone-indigo", tcp_tun: "tone-amber" };

    return `
    <div class="n8n-node n8n-node-tunnel ${isSel ? "is-selected" : ""}"
         data-entity-kind="tunnel" data-entity-id="${escapeHtml(key)}" data-wire-node="tun:${escapeHtml(key)}" tabindex="0">
        <span class="n8n-port n8n-port-in" data-port-in="tun:${escapeHtml(key)}" aria-hidden="true"></span>
        <div class="n8n-node-icon ${toneMap[tun.protocol] || "tone-emerald"}">
            ${PROTO_ICONS[tun.protocol] || PROTO_ICONS.ipip_fou}
        </div>
        <div class="n8n-node-body">
            <div class="n8n-node-top">
                <span class="n8n-node-title" title="${escapeHtml(labelText)}">${escapeHtml(labelText)}</span>
                <span class="tunnel-state-pill ${statusCls}">${escapeHtml(st.toUpperCase())}</span>
            </div>
            <div class="n8n-node-sub font-mono ltr-mono">${escapeHtml(ifaceText)} &middot; ${escapeHtml(subnetText)}</div>
            <div class="n8n-node-meta font-mono ltr-mono">MTU ${escapeHtml(String(tun.mtu || "--"))}${tun.source === "discovered" ? " · CLI" : ""}</div>
        </div>
        <span class="n8n-port n8n-port-out" data-port-out="tun:${escapeHtml(key)}" aria-hidden="true"></span>
    </div>`;
}

function renderInspector() {
    const bar = document.getElementById("n8nInspectorBar");
    if (!bar) return;

    if (!selectedItem) {
        bar.innerHTML = `<div class="n8n-inspector-empty">${escapeHtml(t("tunnels.inspector_idle", {}, "Select any server or tunnel node on the canvas to inspect metrics and run actions."))}</div>`;
        return;
    }

    if (selectedItem.kind === "tunnel") {
        const idx = lastState.tunnels.findIndex((x, i) => getTunnelKey(x, i) === selectedItem.id);
        const tun = lastState.tunnels[idx];
        if (!tun) {
            bar.innerHTML = `<div class="n8n-inspector-empty">${escapeHtml(t("tunnels.inspector_idle", {}, "Select any server or tunnel node on the canvas to inspect metrics and run actions."))}</div>`;
            return;
        }
        const ir = tun.iran;
        const kh = tun.kharej;
        const st = tun.status || "down";
        const statusCls = st === "up" ? "badge-up" : (st === "degraded" ? "badge-warn" : "badge-down");
        const irLabel = ir ? (ir.node_label || "Relay") : "Unpaired";
        const khLabel = kh ? (kh.node_label || "Exit") : (ir?.remote_real || t("tunnels.unpaired_title", {}, "Unpaired Target"));

        bar.innerHTML = `
        <div class="n8n-insp-info">
            <div class="n8n-insp-head">
                <span class="tunnel-proto-tag">${escapeHtml(lastState.protoMeta[tun.protocol]?.id?.toUpperCase() || tun.protocol)}</span>
                <strong class="n8n-insp-title">${escapeHtml(tun.label || tun.protocol)}</strong>
                <span class="tunnel-state-pill ${statusCls}">${escapeHtml(st.toUpperCase())}</span>
                <span class="tunnel-source-tag ${tun.source === "discovered" ? "src-discovered" : "src-managed"}">${escapeHtml(tun.source === "discovered" ? t("tunnels.src_discovered", {}, "Discovered") : t("tunnels.src_panel", {}, "Panel"))}</span>
            </div>
            <div class="n8n-insp-route font-mono ltr-mono">
                <span>${escapeHtml(irLabel)} (${escapeHtml(ir?.ifname || "--")} · ${escapeHtml(ir?.local_tun || "--")})</span>
                <span class="n8n-insp-sep">&rarr;</span>
                <span>${escapeHtml(khLabel)} (${escapeHtml(kh?.ifname || "--")} · ${escapeHtml(kh?.local_tun || ir?.remote_tun || "--")})</span>
                <span class="n8n-insp-pill">MTU ${escapeHtml(String(tun.mtu || "--"))}</span>
                ${tun.port ? `<span class="n8n-insp-pill">Port ${escapeHtml(String(tun.port))}</span>` : ""}
            </div>
        </div>
        <div class="n8n-insp-actions">
            <button type="button" class="btn btn-primary btn-xs" data-act="test-tunnel" data-idx="${idx}">${escapeHtml(t("tunnels.btn_test", {}, "Test Tunnel"))}</button>
            ${ir ? `<button type="button" class="btn btn-secondary btn-xs" data-act="use-rule" data-idx="${idx}">${escapeHtml(t("tunnels.btn_use_rule", {}, "Use in Port Rule"))}</button>` : ""}
            <button type="button" class="btn btn-ghost-subtle btn-xs" data-act="tunnel-op" data-op="restart" data-idx="${idx}">${escapeHtml(t("tunnels.btn_restart", {}, "Restart"))}</button>
            <button type="button" class="btn btn-ghost-subtle btn-xs" data-act="tunnel-op" data-op="optimize" data-idx="${idx}">${escapeHtml(t("tunnels.btn_optimize", {}, "Optimize"))}</button>
            <button type="button" class="btn btn-danger-soft btn-xs" data-act="tunnel-op" data-op="delete" data-idx="${idx}">${escapeHtml(t("tunnels.btn_delete", {}, "Delete"))}</button>
        </div>`;
        return;
    }

    if (selectedItem.kind === "node") {
        const node = lastState.nodes.find(n => n.id === selectedItem.id);
        if (!node) return;
        const prof = node.profile || {};
        const caps = prof.capabilities || {};
        const ramText = prof.ram_mb ? (prof.ram_mb >= 1024 ? `${(prof.ram_mb / 1024).toFixed(1)} GB` : `${prof.ram_mb} MB`) : "--";
        const errMsg = lastState.nodeErrors[node.id] || node.last_error || "";

        bar.innerHTML = `
        <div class="n8n-insp-info">
            <div class="n8n-insp-head">
                <span class="node-status-dot ${node.status === "online" ? "dot-up" : "dot-down"}"></span>
                <strong class="n8n-insp-title">${escapeHtml(node.label || node.host)}</strong>
                <span class="n8n-insp-host font-mono ltr-mono">${escapeHtml(node.username || "root")}@${escapeHtml(node.host)}:${node.port || 22}</span>
            </div>
            <div class="n8n-insp-route">
                <span class="n8n-insp-pill font-mono ltr-mono">${escapeHtml(String(prof.cpu_cores || "--"))} vCPU</span>
                <span class="n8n-insp-pill font-mono ltr-mono">${escapeHtml(ramText)} RAM</span>
                <span class="n8n-insp-pill font-mono ltr-mono">MTU ${escapeHtml(String(prof.wan_mtu || "--"))}</span>
                <span class="n8n-insp-pill">${escapeHtml(prof.os_pretty || "Linux")}</span>
                <span class="node-cap-chip ${caps.ipip_fou?.supported ? "cap-ready" : "cap-pkg"}">IPIP-FOU</span>
                <span class="node-cap-chip ${caps.gre_fou?.supported ? "cap-ready" : "cap-pkg"}">GRE-FOU</span>
                <span class="node-cap-chip ${caps.esp_direct?.supported ? "cap-ready" : "cap-pkg"}">ESP</span>
                <span class="node-cap-chip cap-ready">TCP-TUN</span>
            </div>
            ${errMsg ? `<div class="node-err-banner">${escapeHtml(errMsg)}</div>` : ""}
        </div>
        <div class="n8n-insp-actions">
            <button type="button" class="btn btn-primary btn-xs" data-act="connect-node" data-node-id="${escapeHtml(node.id)}" data-is-primary="${node.is_primary ? "1" : "0"}">${escapeHtml(t("tunnels.connect_from_btn", {}, "+ Connect Tunnel"))}</button>
            <button type="button" class="btn btn-secondary btn-xs" data-act="refresh-node" data-node-id="${escapeHtml(node.id)}">${escapeHtml(t("nodes.refresh", {}, "Refresh"))}</button>
            ${!node.is_primary ? `<button type="button" class="btn btn-ghost-subtle btn-xs" data-act="edit-node" data-node-id="${escapeHtml(node.id)}">${escapeHtml(t("nodes.edit", {}, "Edit"))}</button>` : ""}
            ${!node.is_primary ? `<button type="button" class="btn btn-danger-soft btn-xs" data-act="delete-node" data-node-id="${escapeHtml(node.id)}">${escapeHtml(t("nodes.remove", {}, "Remove"))}</button>` : ""}
        </div>`;
    }
}

export function drawCanvasWires() {
    const stage = document.getElementById("n8nFlowStage");
    const svg = document.getElementById("n8nWiresSvg");
    if (!stage || !svg || currentView !== "canvas") return;

    const stageRect = stage.getBoundingClientRect();
    if (stageRect.width < 10 || stageRect.height < 10) return;

    svg.setAttribute("viewBox", `0 0 ${stageRect.width} ${stageRect.height}`);
    svg.setAttribute("width", String(stageRect.width));
    svg.setAttribute("height", String(stageRect.height));

    const layout = buildCanvasTopology(lastState.nodes, lastState.tunnels);
    const activeTunKey = selectedItem?.kind === "tunnel"
        ? selectedItem.id
        : (hoveredItem?.kind === "tunnel" ? hoveredItem.id : null);

    const paths = [];
    layout.edges.forEach(edge => {
        const isHighlighted = activeTunKey === edge.tunKey
            || (selectedItem?.kind === "node" && (edge.srcDomId === `node:${selectedItem.id}` || edge.dstDomId === `node:${selectedItem.id}`));

        const stCls = edge.status === "up" ? "is-up" : (edge.status === "degraded" ? "is-warn" : "is-down");
        const pairs = [
            [stage.querySelector(`[data-port-out="${CSS.escape(edge.srcDomId)}"]`), stage.querySelector(`[data-port-in="${CSS.escape(edge.tunDomId)}"]`)],
            [stage.querySelector(`[data-port-out="${CSS.escape(edge.tunDomId)}"]`), stage.querySelector(`[data-port-in="${CSS.escape(edge.dstDomId)}"]`)],
        ];

        pairs.forEach(([fromEl, toEl]) => {
            if (!fromEl || !toEl) return;
            const r1 = fromEl.getBoundingClientRect();
            const r2 = toEl.getBoundingClientRect();
            const x1 = r1.left + r1.width / 2 - stageRect.left;
            const y1 = r1.top + r1.height / 2 - stageRect.top;
            const x2 = r2.left + r2.width / 2 - stageRect.left;
            const y2 = r2.top + r2.height / 2 - stageRect.top;
            const dx = Math.max(40, Math.abs(x2 - x1) * 0.48);
            const dir = x2 >= x1 ? 1 : -1;
            const d = `M ${x1.toFixed(1)} ${y1.toFixed(1)} C ${(x1 + dx * dir).toFixed(1)} ${y1.toFixed(1)}, ${(x2 - dx * dir).toFixed(1)} ${y2.toFixed(1)}, ${x2.toFixed(1)} ${y2.toFixed(1)}`;
            paths.push(`<path class="n8n-wire-hit" data-wire-tun="${escapeHtml(edge.tunKey)}" d="${d}"/>`);
            paths.push(`<path class="n8n-wire ${stCls} ${isHighlighted ? "is-active" : ""}" d="${d}"/>`);
            if (edge.status === "up") {
                paths.push(`<path class="n8n-wire-flow ${isHighlighted ? "is-active" : ""}" d="${d}"/>`);
            }
        });
    });

    svg.innerHTML = paths.join("");
}

export function scheduleRedrawCanvasWires() {
    if (redrawRaf) cancelAnimationFrame(redrawRaf);
    redrawRaf = requestAnimationFrame(() => {
        redrawRaf = 0;
        drawCanvasWires();
    });
}

export function renderTunnelsCanvas(nodes, tunnels, nodeErrors, protoMeta) {
    lastState = {
        nodes: Array.isArray(nodes) ? nodes : [],
        tunnels: Array.isArray(tunnels) ? tunnels : [],
        nodeErrors: nodeErrors || {},
        protoMeta: protoMeta || {},
    };

    const colSources = document.getElementById("n8nColSources");
    const colTunnels = document.getElementById("n8nColTunnels");
    const colExits = document.getElementById("n8nColExits");
    if (!colSources || !colTunnels || !colExits) return;

    const layout = buildCanvasTopology(lastState.nodes, lastState.tunnels);
    ensureValidSelection(layout);

    colSources.innerHTML = layout.sources.length > 0
        ? layout.sources.map(n => renderServerCanvasNode(n, "source")).join("")
        : `<button type="button" class="n8n-ghost-node" data-ghost-action="add-node">+ ${escapeHtml(t("nodes.add_btn", {}, "+ Add Server Node"))}</button>`;

    colTunnels.innerHTML = layout.pairedTunnels.length > 0
        ? layout.pairedTunnels.map(({ tun, idx }) => renderTunnelCanvasNode(tun, idx)).join("")
        : `<button type="button" class="n8n-ghost-node" data-ghost-action="create-tunnel">+ ${escapeHtml(t("tunnels.ghost_add_tunnel", {}, "Deploy First Tunnel"))}</button>`;

    const exitsHtml = layout.exits.map(n => renderServerCanvasNode(n, "exit")).join("");
    colExits.innerHTML = `
        ${exitsHtml}
        <button type="button" class="n8n-ghost-node" data-ghost-action="add-node">${escapeHtml(t("tunnels.ghost_add_exit", {}, "+ Add Exit Server"))}</button>
    `;

    renderInspector();
    scheduleRedrawCanvasWires();
}

export function initTunnelsCanvas(handlers) {
    actionHandlers = handlers || {};
    setCanvasViewMode(getStoredView());

    document.getElementById("btnTunnelsViewCanvas")?.addEventListener("click", () => setCanvasViewMode("canvas"));
    document.getElementById("btnTunnelsViewCards")?.addEventListener("click", () => setCanvasViewMode("cards"));

    const stage = document.getElementById("n8nFlowStage");
    if (stage) {
        if (typeof ResizeObserver === "function" && !resizeObserver) {
            resizeObserver = new ResizeObserver(() => scheduleRedrawCanvasWires());
            resizeObserver.observe(stage);
        }

        stage.addEventListener("click", e => {
            const addFromBtn = e.target.closest("[data-add-from-node]");
            if (addFromBtn) {
                e.stopPropagation();
                actionHandlers.onCreateTunnel?.({ iranNodeId: addFromBtn.getAttribute("data-add-from-node") });
                return;
            }
            const ghostBtn = e.target.closest("[data-ghost-action]");
            if (ghostBtn) {
                const act = ghostBtn.getAttribute("data-ghost-action");
                if (act === "add-node") actionHandlers.onAddNode?.();
                if (act === "create-tunnel") actionHandlers.onCreateTunnel?.();
                return;
            }
            const wireHit = e.target.closest("[data-wire-tun]");
            if (wireHit) {
                selectedItem = { kind: "tunnel", id: wireHit.getAttribute("data-wire-tun") };
                renderTunnelsCanvas(lastState.nodes, lastState.tunnels, lastState.nodeErrors, lastState.protoMeta);
                return;
            }
            const nodeCard = e.target.closest("[data-entity-kind]");
            if (nodeCard) {
                selectedItem = {
                    kind: nodeCard.getAttribute("data-entity-kind"),
                    id: nodeCard.getAttribute("data-entity-id"),
                };
                renderTunnelsCanvas(lastState.nodes, lastState.tunnels, lastState.nodeErrors, lastState.protoMeta);
            }
        });

        stage.addEventListener("mouseover", e => {
            const nodeCard = e.target.closest("[data-entity-kind='tunnel']");
            const nextHover = nodeCard ? { kind: "tunnel", id: nodeCard.getAttribute("data-entity-id") } : null;
            if ((hoveredItem?.id || null) !== (nextHover?.id || null)) {
                hoveredItem = nextHover;
                drawCanvasWires();
            }
        });

        stage.addEventListener("mouseleave", () => {
            if (hoveredItem) {
                hoveredItem = null;
                drawCanvasWires();
            }
        });
    }

    document.getElementById("n8nInspectorBar")?.addEventListener("click", e => {
        const btn = e.target.closest("[data-act]");
        if (!btn) return;
        const act = btn.getAttribute("data-act");
        const idx = parseInt(btn.getAttribute("data-idx") || "-1", 10);
        const nodeId = btn.getAttribute("data-node-id") || "";
        if (act === "test-tunnel" && idx >= 0) actionHandlers.onTestTunnel?.(idx);
        if (act === "use-rule" && idx >= 0) actionHandlers.onUseTunnelRule?.(idx);
        if (act === "tunnel-op" && idx >= 0) actionHandlers.onTunnelAction?.(idx, btn.getAttribute("data-op"));
        if (act === "refresh-node" && nodeId) actionHandlers.onRefreshNode?.(nodeId);
        if (act === "edit-node" && nodeId) actionHandlers.onEditNode?.(nodeId);
        if (act === "delete-node" && nodeId) actionHandlers.onDeleteNode?.(nodeId);
        if (act === "connect-node" && nodeId) {
            const isPrim = btn.getAttribute("data-is-primary") === "1";
            actionHandlers.onCreateTunnel?.(isPrim ? { iranNodeId: nodeId } : { kharejNodeId: nodeId });
        }
    });

    window.addEventListener("resize", scheduleRedrawCanvasWires);
    onLanguageChanged(() => {
        renderTunnelsCanvas(lastState.nodes, lastState.tunnels, lastState.nodeErrors, lastState.protoMeta);
    });
}
