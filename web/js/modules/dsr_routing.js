// ============================================================================
// XForwarder Web UI - DSR Return Routing & Detour Manager (Native ES Module)
// ============================================================================

import { fetchApi } from "./api.js";
import { showToast, escapeHtml, askConfirm, formatBytes, formatPanelDateTime } from "./utils.js";
import { t, onLanguageChanged } from "./i18n.js";
import { switchSection } from "./navigation.js";

let fleetData = null;
let lastTestResult = null;
let lastScanResult = null;
let activeTab = "rules";
let rulesSearch = "";
let rulesFilter = "all";
let rulesViewMode = "prefix";
let selectedScanCidrs = new Set();
let isLoadingFleet = false;
let isTesting = false;
let isScanning = false;

function _hasReadyNodes() {
    return Boolean(fleetData && Array.isArray(fleetData.nodes) && fleetData.nodes.some(n => n.is_ready));
}

function _getReadyNodes() {
    return (fleetData?.nodes || []).filter(n => n.is_ready);
}

function _getExitHubGroup() {
    return (fleetData?.exit_groups || []).find(g => g.kind === "hub") || null;
}

function _fmtRetrans(val) {
    const num = Number(val || 0);
    return `${num.toFixed(2)}%`;
}

function _retChipClass(val) {
    const num = Number(val || 0);
    if (num >= 5) return "is-red";
    if (num >= 2.5) return "is-amber";
    return "is-green";
}

function _fmtTimestamp(ts) {
    if (!ts) return "—";
    try {
        return formatPanelDateTime(Number(ts) * 1000);
    } catch (_) {
        return "—";
    }
}

export function resetDsrRoutingState() {
    fleetData = null;
    lastTestResult = null;
    lastScanResult = null;
    selectedScanCidrs.clear();
    isLoadingFleet = false;
    isTesting = false;
    isScanning = false;
    closeDsrRouteModal();
}

export async function loadDsrRoutingWorkspace(forceRefresh = false) {
    if (isLoadingFleet && !forceRefresh) return;
    isLoadingFleet = true;
    const btnRefresh = document.getElementById("btnDsrRefreshFleet");
    if (btnRefresh) btnRefresh.disabled = true;

    try {
        const qs = forceRefresh ? "?refresh=1" : "";
        const res = await fetchApi(`/dsr-routing/fleet${qs}`);
        const data = res.data || {};
        if (!res.ok || !data.ok) {
            showToast(data.error || res.error || t("dsr_routing.toast_fleet_fail"), "error");
            return;
        }
        fleetData = data;
        renderDsrWorkspace();
    } finally {
        isLoadingFleet = false;
        if (btnRefresh) btnRefresh.disabled = false;
    }
}

function renderKpis() {
    const sum = fleetData?.summary || {};
    const readyEl = document.getElementById("dsrKpiReadyNodes");
    const pfxEl = document.getElementById("dsrKpiPrefixes");
    const pfxSubEl = document.getElementById("dsrKpiPrefixesSub");
    const loopEl = document.getElementById("dsrKpiLoops");
    const dropEl = document.getElementById("dsrKpiDrops");
    const snapSubEl = document.getElementById("dsrKpiSnapshotSub");
    const navBadge = document.getElementById("navRoutingCount");

    if (readyEl) readyEl.textContent = `${sum.ready_nodes || 0}/${sum.total_nodes || 0}`;
    if (pfxEl) pfxEl.textContent = String(sum.unique_prefixes || 0);
    if (pfxSubEl) pfxSubEl.textContent = t("dsr_routing.kpi_routes_total", { count: sum.total_routes || 0 });
    if (loopEl) {
        const lc = Number(sum.loop_count || 0);
        loopEl.textContent = String(lc);
        loopEl.classList.toggle("text-emerald", lc === 0);
        loopEl.classList.toggle("text-rose", lc > 0);
    }
    if (dropEl) dropEl.textContent = String(sum.total_tx_drops || 0);
    if (snapSubEl) {
        snapSubEl.textContent = sum.snapshot_saved_at
            ? t("dsr_routing.kpi_snapshot_saved", { count: sum.snapshot_prefix_count || 0 })
            : t("dsr_routing.kpi_snapshot_none");
    }
    if (navBadge) navBadge.textContent = String(sum.unique_prefixes || 0);

    const btnReapply = document.getElementById("btnDsrApplySnapshot");
    if (btnReapply) {
        btnReapply.style.display = sum.snapshot_saved_at ? "" : "none";
    }
}

function renderTestResult() {
    const box = document.getElementById("dsrTestResultBox");
    if (!box) return;
    if (isTesting) {
        box.innerHTML = `<div class="dsr-verdict-banner"><div class="dsr-verdict-text"><span class="dsr-verdict-title"><span class="btn-spinner"></span> ${escapeHtml(t("dsr_routing.testing"))}</span><span class="dsr-verdict-sub">${escapeHtml(t("dsr_routing.testing_sub"))}</span></div></div>`;
        return;
    }
    if (!lastTestResult) {
        box.innerHTML = "";
        return;
    }

    const r = lastTestResult;
    const verdict = r.verdict || "healthy";
    const verdictClass = verdict === "disrupted" ? "is-disrupted" : (verdict === "warning" ? "is-warning" : "is-healthy");
    const verdictTitle = verdict === "disrupted"
        ? t("dsr_routing.verdict_disrupted")
        : (verdict === "warning" ? t("dsr_routing.verdict_warning") : t("dsr_routing.verdict_healthy"));
    const verdictSub = verdict === "disrupted"
        ? t("dsr_routing.verdict_disrupted_sub", { cidr: r.slash16 })
        : (verdict === "warning"
            ? t("dsr_routing.verdict_warning_sub", { cidr: r.slash16 })
            : t("dsr_routing.verdict_healthy_sub", { cidr: r.slash16 }));

    const hubGroup = _getExitHubGroup();
    let actionsHtml = "";
    if (hubGroup && verdict !== "healthy") {
        actionsHtml += `<button type="button" class="btn btn-primary btn-sm" id="btnDsrQuickApplyHub">${escapeHtml(t("dsr_routing.btn_apply_hub"))}</button>`;
    }
    actionsHtml += `<button type="button" class="btn btn-secondary btn-sm" id="btnDsrCustomizeTested">${escapeHtml(t("dsr_routing.btn_customize_route"))}</button>`;

    const nodeCards = (r.nodes || []).map(nd => {
        if (!nd.ok) {
            return `<div class="dsr-test-node-card is-bad">
                <div class="dsr-test-node-top"><span class="dsr-node-name">${escapeHtml(nd.label)}</span><span class="dsr-chip is-red">${escapeHtml(t("dsr_routing.status_error"))}</span></div>
                <div class="dsr-hops-line">${escapeHtml(nd.error || "")}</div>
            </div>`;
        }
        const tr = nd.transit || {};
        const isBad = nd.path_kind === "direct" && tr.is_decix_delta;
        const pathLabel = nd.path_kind === "hub"
            ? t("dsr_routing.path_hub")
            : (nd.path_kind === "peer" ? t("dsr_routing.path_peer") : t("dsr_routing.path_direct"));
        const pathChipCls = nd.path_kind === "hub" ? "is-violet" : (nd.path_kind === "peer" ? "is-green" : (isBad ? "is-red" : "is-green"));
        const carrierCls = tr.is_decix_delta ? "is-red" : "is-green";
        const hopsText = (tr.hops || []).filter(Boolean).join(" → ") || "*";
        return `<div class="dsr-test-node-card ${isBad ? "is-bad" : "is-ok"}">
            <div class="dsr-test-node-top">
                <span class="dsr-node-name">${escapeHtml(nd.label)}</span>
                <span class="dsr-chip ${pathChipCls}">${escapeHtml(pathLabel)} · <span class="ltr-mono">${escapeHtml(nd.egress_dev || "?")}</span></span>
            </div>
            <div class="dsr-test-metrics">
                <span class="dsr-chip ${carrierCls}">${escapeHtml(tr.primary_carrier || t("dsr_routing.carrier_unknown"))}</span>
                <span class="dsr-chip ltr-mono">est: ${nd.est}</span>
                <span class="dsr-chip ltr-mono">syn: ${nd.syn_recv}</span>
                <span class="dsr-chip ltr-mono ${_retChipClass(nd.retrans_pct)}">ret: ${_fmtRetrans(nd.retrans_pct)}</span>
                ${nd.rtt_med_ms > 0 ? `<span class="dsr-chip ltr-mono">${nd.rtt_med_ms} ms</span>` : ""}
            </div>
            <div class="dsr-hops-line" title="${escapeHtml(hopsText)}">${escapeHtml(hopsText)}</div>
        </div>`;
    }).join("");

    box.innerHTML = `
        <div class="dsr-verdict-banner ${verdictClass}">
            <div class="dsr-verdict-text">
                <span class="dsr-verdict-title">${escapeHtml(verdictTitle)} — <span class="dsr-cidr-pill">${escapeHtml(r.slash16)}</span></span>
                <span class="dsr-verdict-sub">${escapeHtml(verdictSub)}</span>
            </div>
            <div class="dsr-verdict-actions">${actionsHtml}</div>
        </div>
        <div class="dsr-test-node-grid">${nodeCards}</div>
    `;

    const btnQuickHub = document.getElementById("btnDsrQuickApplyHub");
    if (btnQuickHub && hubGroup) {
        btnQuickHub.addEventListener("click", async () => {
            await applyPrefixWithConfirm(r.slash16, hubGroup.mapping, t("dsr_routing.confirm_apply_hub", { cidr: r.slash16 }));
        });
    }
    const btnCustom = document.getElementById("btnDsrCustomizeTested");
    if (btnCustom) {
        btnCustom.addEventListener("click", () => {
            openDsrRouteModal(r.slash16, null);
        });
    }
}

function renderRulesPane() {
    const container = document.getElementById("dsrRulesContent");
    if (!container) return;

    if (!_hasReadyNodes()) {
        container.innerHTML = `<div class="dsr-empty-state">
            <h3>${escapeHtml(t("dsr_routing.empty_nodes_title"))}</h3>
            <p>${escapeHtml(t("dsr_routing.empty_nodes_desc"))}</p>
            <button type="button" class="btn btn-primary" id="btnDsrGoTunnels">${escapeHtml(t("dsr_routing.btn_go_tunnels"))}</button>
        </div>`;
        const btn = document.getElementById("btnDsrGoTunnels");
        if (btn) btn.addEventListener("click", () => switchSection("tunnels", { pushHistory: true }));
        return;
    }

    const q = rulesSearch.trim().toLowerCase();
    const prefixes = (fleetData?.prefixes || []).filter(p => {
        if (rulesFilter === "hub" && !p.has_hub) return false;
        if (rulesFilter === "peer" && !p.has_peer) return false;
        if (rulesFilter === "loop" && !p.has_loop) return false;
        if (!q) return true;
        if (p.cidr.toLowerCase().includes(q)) return true;
        return p.targets.some(tg =>
            String(tg.node_label || "").toLowerCase().includes(q) ||
            String(tg.dev || "").toLowerCase().includes(q)
        );
    });

    if (rulesViewMode === "node") {
        const cards = _getReadyNodes().map(nd => {
            const rts = (nd.routes || []).filter(rt => !q || rt.cidr.toLowerCase().includes(q) || rt.dev.toLowerCase().includes(q));
            const chips = rts.slice(0, 60).map(rt => {
                const cls = rt.dev.startsWith("detourfra") ? "is-violet" : "";
                return `<span class="dsr-chip ${cls} ltr-mono">${escapeHtml(rt.cidr)} → ${escapeHtml(rt.dev)}</span>`;
            }).join("");
            const extra = rts.length > 60 ? `<span class="dsr-chip">+${rts.length - 60}</span>` : "";
            return `<div class="dsr-node-card">
                <div class="dsr-node-card-head">
                    <div>
                        <div class="dsr-node-name">${escapeHtml(nd.label)}</div>
                        <div class="dsr-hops-line">${escapeHtml(nd.host)}</div>
                    </div>
                    <span class="dsr-chip is-violet ltr-mono">${rts.length}</span>
                </div>
                <div class="dsr-targets-wrap">${chips || `<span class="dsr-hops-line">${escapeHtml(t("dsr_routing.no_routes_match"))}</span>`}${extra}</div>
            </div>`;
        }).join("");
        container.innerHTML = `<div class="dsr-nodes-grid">${cards}</div>`;
        return;
    }

    if (prefixes.length === 0) {
        container.innerHTML = `<div class="dsr-empty-state"><h3>${escapeHtml(t("dsr_routing.no_routes_match"))}</h3><p>${escapeHtml(t("dsr_routing.no_routes_hint"))}</p></div>`;
        return;
    }

    const rowsHtml = prefixes.map(p => {
        const badges = p.targets.map(tg => {
            const cls = tg.group === "hub" ? "is-violet" : "is-green";
            return `<span class="dsr-chip ${cls}" title="${escapeHtml(tg.node_label)} → ${escapeHtml(tg.dev)}">${escapeHtml(tg.node_label)} <span class="ltr-mono">(${escapeHtml(tg.dev)})</span></span>`;
        }).join("");
        const statusChip = p.has_loop
            ? `<span class="dsr-chip is-red">${escapeHtml(t("dsr_routing.badge_loop"))}</span>`
            : `<span class="dsr-chip is-green">${escapeHtml(t("dsr_routing.badge_safe"))}</span>`;
        return `<tr>
            <td><span class="dsr-cidr-pill">${escapeHtml(p.cidr)}</span></td>
            <td><div class="dsr-targets-wrap">${badges}</div></td>
            <td>${statusChip}</td>
            <td>
                <div class="dsr-row-actions">
                    <button type="button" class="btn btn-secondary btn-sm" data-dsr-action="test" data-cidr="${escapeHtml(p.cidr)}">${escapeHtml(t("dsr_routing.btn_test_short"))}</button>
                    <button type="button" class="btn btn-secondary btn-sm" data-dsr-action="edit" data-cidr="${escapeHtml(p.cidr)}">${escapeHtml(t("dsr_routing.btn_edit"))}</button>
                    <button type="button" class="btn btn-secondary btn-sm" data-dsr-action="delete" data-cidr="${escapeHtml(p.cidr)}">${escapeHtml(t("dsr_routing.btn_delete"))}</button>
                </div>
            </td>
        </tr>`;
    }).join("");

    container.innerHTML = `<div class="dsr-table-wrap">
        <table class="dsr-table">
            <thead>
                <tr>
                    <th>${escapeHtml(t("dsr_routing.col_prefix"))}</th>
                    <th>${escapeHtml(t("dsr_routing.col_targets"))}</th>
                    <th>${escapeHtml(t("dsr_routing.col_loop_status"))}</th>
                    <th>${escapeHtml(t("dsr_routing.col_actions"))}</th>
                </tr>
            </thead>
            <tbody>${rowsHtml}</tbody>
        </table>
    </div>`;

    container.querySelectorAll("[data-dsr-action]").forEach(btn => {
        btn.addEventListener("click", async () => {
            const action = btn.getAttribute("data-dsr-action");
            const cidr = btn.getAttribute("data-cidr");
            if (action === "test") {
                const inp = document.getElementById("dsrTesterInput");
                if (inp) inp.value = cidr;
                await runDsrTargetTest(cidr);
                document.querySelector(".dsr-tester-card")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
            } else if (action === "edit") {
                const found = (fleetData?.prefixes || []).find(x => x.cidr === cidr);
                const map = {};
                if (found) found.targets.forEach(tg => { map[tg.node_id] = tg.dev; });
                openDsrRouteModal(cidr, map);
            } else if (action === "delete") {
                const ok = await askConfirm(t("dsr_routing.confirm_delete_title"), t("dsr_routing.confirm_delete_msg", { cidr }), t("dsr_routing.btn_delete"));
                if (!ok) return;
                await deletePrefix(cidr);
            }
        });
    });
}

function renderScannerPane() {
    const container = document.getElementById("dsrScannerContent");
    if (!container) return;

    if (isScanning) {
        container.innerHTML = `<div class="dsr-empty-state"><span class="btn-spinner"></span> ${escapeHtml(t("dsr_routing.scanning"))}</div>`;
        return;
    }
    if (!lastScanResult) {
        container.innerHTML = `<div class="dsr-empty-state"><h3>${escapeHtml(t("dsr_routing.scanner_ready_title"))}</h3><p>${escapeHtml(t("dsr_routing.scanner_ready_desc"))}</p></div>`;
        return;
    }
    const items = lastScanResult.items || [];
    if (items.length === 0) {
        container.innerHTML = `<div class="dsr-empty-state"><h3>${escapeHtml(t("dsr_routing.scanner_clean_title"))}</h3><p>${escapeHtml(t("dsr_routing.scanner_clean_desc"))}</p></div>`;
        return;
    }

    const hubGroup = _getExitHubGroup();
    const bulkBar = selectedScanCidrs.size > 0 && hubGroup ? `
        <div class="dsr-bulk-bar">
            <span>${escapeHtml(t("dsr_routing.scanner_selected", { count: selectedScanCidrs.size }))}</span>
            <button type="button" class="btn btn-primary btn-sm" id="btnDsrBulkApplyHub">${escapeHtml(t("dsr_routing.btn_bulk_apply_hub"))}</button>
        </div>` : "";

    const rowsHtml = items.map(it => {
        const checked = selectedScanCidrs.has(it.cidr) ? "checked" : "";
        const tr = it.transit;
        const carrierChip = tr
            ? `<span class="dsr-chip ${tr.is_decix_delta ? "is-red" : "is-green"}">${escapeHtml(tr.primary_carrier)}</span>`
            : `<span class="dsr-chip">—</span>`;
        const stateChip = it.already_detoured
            ? `<span class="dsr-chip is-violet">${escapeHtml(t("dsr_routing.badge_detoured"))}</span>`
            : `<span class="dsr-chip is-amber">${escapeHtml(t("dsr_routing.badge_direct"))}</span>`;
        return `<tr>
            <td><input type="checkbox" data-scan-cidr="${escapeHtml(it.cidr)}" ${checked}></td>
            <td><span class="dsr-cidr-pill">${escapeHtml(it.cidr)}</span></td>
            <td>${carrierChip}</td>
            <td class="ltr-mono">${it.total_est} / ${it.total_syn_recv}</td>
            <td><span class="dsr-chip ltr-mono ${_retChipClass(it.max_retrans_pct)}">${_fmtRetrans(it.max_retrans_pct)}</span></td>
            <td>${stateChip}</td>
            <td>
                <div class="dsr-row-actions">
                    <button type="button" class="btn btn-secondary btn-sm" data-scan-test="${escapeHtml(it.cidr)}">${escapeHtml(t("dsr_routing.btn_test_short"))}</button>
                    <button type="button" class="btn btn-primary btn-sm" data-scan-add="${escapeHtml(it.cidr)}">${escapeHtml(t("dsr_routing.btn_route"))}</button>
                </div>
            </td>
        </tr>`;
    }).join("");

    container.innerHTML = `${bulkBar}<div class="dsr-table-wrap">
        <table class="dsr-table">
            <thead>
                <tr>
                    <th></th>
                    <th>${escapeHtml(t("dsr_routing.col_prefix"))}</th>
                    <th>${escapeHtml(t("dsr_routing.col_carrier"))}</th>
                    <th>${escapeHtml(t("dsr_routing.col_sockets"))}</th>
                    <th>${escapeHtml(t("dsr_routing.col_max_ret"))}</th>
                    <th>${escapeHtml(t("dsr_routing.col_state"))}</th>
                    <th>${escapeHtml(t("dsr_routing.col_actions"))}</th>
                </tr>
            </thead>
            <tbody>${rowsHtml}</tbody>
        </table>
    </div>`;

    container.querySelectorAll("[data-scan-cidr]").forEach(cb => {
        cb.addEventListener("change", () => {
            const c = cb.getAttribute("data-scan-cidr");
            if (cb.checked) selectedScanCidrs.add(c);
            else selectedScanCidrs.delete(c);
            renderScannerPane();
        });
    });
    container.querySelectorAll("[data-scan-test]").forEach(btn => {
        btn.addEventListener("click", async () => {
            const c = btn.getAttribute("data-scan-test");
            const inp = document.getElementById("dsrTesterInput");
            if (inp) inp.value = c;
            await runDsrTargetTest(c);
        });
    });
    container.querySelectorAll("[data-scan-add]").forEach(btn => {
        btn.addEventListener("click", () => {
            openDsrRouteModal(btn.getAttribute("data-scan-add"), null);
        });
    });
    const btnBulk = document.getElementById("btnDsrBulkApplyHub");
    if (btnBulk && hubGroup) {
        btnBulk.addEventListener("click", async () => {
            const list = Array.from(selectedScanCidrs);
            const ok = await askConfirm(
                t("dsr_routing.confirm_bulk_title"),
                t("dsr_routing.confirm_bulk_msg", { count: list.length }),
                t("dsr_routing.btn_apply")
            );
            if (!ok) return;
            btnBulk.disabled = true;
            let okCount = 0;
            const failedSet = new Set();
            try {
                for (const c of list) {
                    const res = await applyPrefixRaw(c, hubGroup.mapping);
                    if (res.ok) okCount += 1;
                    else failedSet.add(c);
                }
            } finally {
                btnBulk.disabled = false;
            }
            selectedScanCidrs = failedSet;
            await loadDsrRoutingWorkspace(true);
            if (failedSet.size === 0) {
                showToast(t("dsr_routing.toast_bulk_done", { count: okCount }), "success");
            } else {
                showToast(t("dsr_routing.toast_bulk_partial", { ok: okCount, fail: failedSet.size }), okCount > 0 ? "warning" : "error");
            }
        });
    }
}

function renderNodesPane() {
    const container = document.getElementById("dsrNodesContent");
    if (!container) return;
    const nodes = fleetData?.nodes || [];
    if (nodes.length === 0) {
        container.innerHTML = `<div class="dsr-empty-state"><h3>${escapeHtml(t("dsr_routing.empty_nodes_title"))}</h3><p>${escapeHtml(t("dsr_routing.empty_nodes_desc"))}</p></div>`;
        return;
    }

    container.innerHTML = `<div class="dsr-nodes-grid">${nodes.map(nd => {
        const nftChip = nd.nft_active
            ? `<span class="dsr-chip is-green">NFT: ${escapeHtml(formatBytes(nd.nft_bytes || 0))}</span>`
            : `<span class="dsr-chip is-amber">${escapeHtml(t("dsr_routing.nft_missing"))}</span>`;
        const ifacesHtml = (nd.detour_ifaces || []).map(ifc => {
            const stCls = ifc.state === "UP" || ifc.state === "UNKNOWN" ? "is-green" : "is-red";
            return `<div class="dsr-iface-row">
                <div>
                    <strong class="ltr-mono">${escapeHtml(ifc.name)}</strong>
                    ${ifc.peer_label ? `<div class="dsr-hops-line">→ ${escapeHtml(ifc.peer_label)}</div>` : ""}
                </div>
                <div class="dsr-targets-wrap">
                    <span class="dsr-chip ${stCls} ltr-mono">${escapeHtml(ifc.state)}</span>
                    <span class="dsr-chip is-violet ltr-mono">${ifc.route_count} rt</span>
                    <span class="dsr-chip ${ifc.tx_dropped > 0 ? "is-amber" : ""} ltr-mono">drop:${ifc.tx_dropped}</span>
                </div>
            </div>`;
        }).join("") || `<div class="dsr-hops-line">${escapeHtml(nd.error || t("dsr_routing.no_detour_ifaces"))}</div>`;

        return `<div class="dsr-node-card">
            <div class="dsr-node-card-head">
                <div>
                    <div class="dsr-node-name">${escapeHtml(nd.label)}</div>
                    <div class="dsr-hops-line">${escapeHtml(nd.host)}</div>
                </div>
                ${nftChip}
            </div>
            <div class="dsr-iface-list">${ifacesHtml}</div>
            ${nd.is_ready ? `<button type="button" class="btn btn-secondary btn-sm" data-rollback-node="${escapeHtml(nd.id)}">${escapeHtml(t("dsr_routing.btn_rollback_node"))}</button>` : ""}
        </div>`;
    }).join("")}</div>`;

    container.querySelectorAll("[data-rollback-node]").forEach(btn => {
        btn.addEventListener("click", async () => {
            const nid = btn.getAttribute("data-rollback-node");
            const nd = (fleetData?.nodes || []).find(x => x.id === nid);
            const ok = await askConfirm(
                t("dsr_routing.confirm_rollback_title"),
                t("dsr_routing.confirm_rollback_node_msg", { label: nd?.label || nid }),
                t("dsr_routing.btn_rollback_confirm")
            );
            if (!ok) return;
            await rollbackDetours([nid]);
        });
    });
}

function renderDsrWorkspace() {
    renderKpis();
    renderTestResult();
    renderRulesPane();
    renderScannerPane();
    renderNodesPane();
    ["rules", "scanner", "nodes"].forEach(tab => {
        const cap = tab.charAt(0).toUpperCase() + tab.slice(1);
        const btn = document.getElementById(`dsrTab${cap}`);
        const pane = document.getElementById(`dsrPane${cap}`);
        if (btn) btn.classList.toggle("active", activeTab === tab);
        if (pane) pane.style.display = activeTab === tab ? "block" : "none";
    });
}

async function runDsrTargetTest(target) {
    const clean = String(target || "").trim();
    if (!clean) {
        showToast(t("dsr_routing.toast_enter_ip"), "error");
        return;
    }
    isTesting = true;
    renderTestResult();
    try {
        const res = await fetchApi("/dsr-routing/test", {
            method: "POST",
            body: { target: clean },
        });
        const data = res.data || {};
        if (!res.ok || !data.ok) {
            showToast(data.error || res.error || t("dsr_routing.toast_test_fail"), "error");
            lastTestResult = null;
        } else {
            lastTestResult = data;
        }
    } finally {
        isTesting = false;
        renderTestResult();
    }
}

async function runBrokenScanner() {
    const minRet = Number(document.getElementById("dsrScanMinRet")?.value || 5);
    const minSock = Number(document.getElementById("dsrScanMinSock")?.value || 5);
    const checkHops = Boolean(document.getElementById("dsrScanCheckHops")?.checked);
    isScanning = true;
    selectedScanCidrs.clear();
    renderScannerPane();
    try {
        const res = await fetchApi("/dsr-routing/scan", {
            method: "POST",
            body: { min_retrans_pct: minRet, min_sockets: minSock, check_hops: checkHops },
        });
        const data = res.data || {};
        if (!res.ok || !data.ok) {
            showToast(data.error || res.error || t("dsr_routing.toast_scan_fail"), "error");
            lastScanResult = null;
        } else {
            lastScanResult = data;
            showToast(t("dsr_routing.toast_scan_done", { count: (data.items || []).length }), "success");
        }
    } finally {
        isScanning = false;
        renderScannerPane();
    }
}

async function applyPrefixRaw(cidr, assignmentsMap, dryRun = false) {
    const res = await fetchApi("/dsr-routing/routes", {
        method: "POST",
        body: { cidr, assignments: assignmentsMap, replace_conflicts: true, dry_run: dryRun },
    });
    const data = res.data || {};
    if (!data.error && res.error) data.error = res.error;
    return { ok: res.ok && Boolean(data.ok), status: res.status, data };
}

async function applyPrefixWithConfirm(cidr, assignmentsMap, msg) {
    const ok = await askConfirm(t("dsr_routing.confirm_apply_title"), msg, t("dsr_routing.btn_apply"));
    if (!ok) return;
    const res = await applyPrefixRaw(cidr, assignmentsMap, false);
    if (res.ok) {
        showToast(t("dsr_routing.toast_applied", { cidr: res.data.cidr || cidr }), "success");
        await loadDsrRoutingWorkspace(true);
    } else {
        showToast(res.data.error || t("dsr_routing.toast_apply_fail"), "error");
    }
}

async function deletePrefix(cidr) {
    const res = await fetchApi("/dsr-routing/routes/delete", {
        method: "POST",
        body: { cidr },
    });
    const data = res.data || {};
    if (res.ok && data.ok) {
        showToast(t("dsr_routing.toast_deleted", { cidr }), "success");
        await loadDsrRoutingWorkspace(true);
    } else {
        showToast(data.error || res.error || t("dsr_routing.toast_delete_fail"), "error");
    }
}

async function rollbackDetours(nodeIds = null) {
    const res = await fetchApi("/dsr-routing/rollback", {
        method: "POST",
        body: nodeIds ? { node_ids: nodeIds } : {},
    });
    const data = res.data || {};
    if (res.ok && data.ok) {
        showToast(t("dsr_routing.toast_rollback_done"), "success");
        await loadDsrRoutingWorkspace(true);
    } else {
        showToast(data.error || res.error || t("dsr_routing.toast_rollback_fail"), "error");
    }
}

function collectModalAssignments() {
    const out = {};
    document.querySelectorAll("#dsrModalAssignGrid select[data-node-id]").forEach(sel => {
        const val = sel.value.trim();
        if (val) out[sel.getAttribute("data-node-id")] = val;
    });
    return out;
}

function openDsrRouteModal(prefillCidr = "", prefillMap = null) {
    const modal = document.getElementById("dsrRouteModal");
    if (!modal) return;
    if (!_hasReadyNodes()) {
        showToast(t("dsr_routing.empty_nodes_title"), "error");
        return;
    }
    const cidrInput = document.getElementById("dsrModalCidr");
    const grid = document.getElementById("dsrModalAssignGrid");
    const pfBox = document.getElementById("dsrModalPreflightBox");
    if (cidrInput) cidrInput.value = prefillCidr || "";
    if (pfBox) {
        pfBox.className = "dsr-preflight-box";
        pfBox.textContent = t("dsr_routing.preflight_hint");
    }

    const map = prefillMap || {};
    if (grid) {
        grid.innerHTML = _getReadyNodes().map(nd => {
            const opts = [`<option value="">${escapeHtml(t("dsr_routing.opt_skip_node"))}</option>`]
                .concat((nd.detour_ifaces || []).map(ifc => {
                    const selected = map[nd.id] === ifc.name ? "selected" : "";
                    const lbl = ifc.peer_label ? `${ifc.name} → ${ifc.peer_label}` : ifc.name;
                    return `<option value="${escapeHtml(ifc.name)}" ${selected}>${escapeHtml(lbl)}</option>`;
                })).join("");
            return `<div class="dsr-assign-row">
                <div>
                    <div class="dsr-node-name">${escapeHtml(nd.label)}</div>
                    <div class="dsr-hops-line">${escapeHtml(nd.host)}</div>
                </div>
                <select class="dsr-select ltr-mono" data-node-id="${escapeHtml(nd.id)}">${opts}</select>
            </div>`;
        }).join("");
    }
    modal.classList.add("show");
}

function closeDsrRouteModal() {
    const modal = document.getElementById("dsrRouteModal");
    if (modal) modal.classList.remove("show");
}

export function initDsrRoutingSection() {
    document.getElementById("btnDsrRefreshFleet")?.addEventListener("click", () => loadDsrRoutingWorkspace(true));
    document.getElementById("btnDsrAddRoute")?.addEventListener("click", () => openDsrRouteModal("", null));

    const btnSaveSnap = document.getElementById("btnDsrSaveSnapshot");
    btnSaveSnap?.addEventListener("click", async () => {
        btnSaveSnap.disabled = true;
        try {
            const res = await fetchApi("/dsr-routing/snapshot", {
                method: "POST",
                body: { action: "save" },
            });
            const data = res.data || {};
            if (res.ok && data.ok) {
                showToast(t("dsr_routing.toast_snapshot_saved", { count: data.prefix_count || 0 }), "success");
                await loadDsrRoutingWorkspace(true);
            } else {
                showToast(data.error || res.error || t("dsr_routing.toast_snapshot_fail"), "error");
            }
        } finally {
            btnSaveSnap.disabled = false;
        }
    });

    const btnApplySnap = document.getElementById("btnDsrApplySnapshot");
    btnApplySnap?.addEventListener("click", async () => {
        const ok = await askConfirm(
            t("dsr_routing.confirm_restore_title"),
            t("dsr_routing.confirm_restore_msg", { ts: _fmtTimestamp(fleetData?.summary?.snapshot_saved_at) }),
            t("dsr_routing.btn_apply")
        );
        if (!ok) return;
        btnApplySnap.disabled = true;
        try {
            const res = await fetchApi("/dsr-routing/snapshot", {
                method: "POST",
                body: { action: "apply" },
            });
            const data = res.data || {};
            if (res.ok && data.ok) {
                showToast(t("dsr_routing.toast_snapshot_applied"), "success");
                await loadDsrRoutingWorkspace(true);
            } else {
                showToast(data.error || res.error || t("dsr_routing.toast_snapshot_fail"), "error");
            }
        } finally {
            btnApplySnap.disabled = false;
        }
    });

    document.getElementById("btnDsrRollbackAll")?.addEventListener("click", async () => {
        const ok = await askConfirm(
            t("dsr_routing.confirm_rollback_title"),
            t("dsr_routing.confirm_rollback_all_msg"),
            t("dsr_routing.btn_rollback_confirm")
        );
        if (!ok) return;
        await rollbackDetours(null);
    });

    document.getElementById("dsrTesterForm")?.addEventListener("submit", async (e) => {
        e.preventDefault();
        await runDsrTargetTest(document.getElementById("dsrTesterInput")?.value || "");
    });

    document.getElementById("btnDsrRunScan")?.addEventListener("click", runBrokenScanner);

    ["rules", "scanner", "nodes"].forEach(tab => {
        const cap = tab.charAt(0).toUpperCase() + tab.slice(1);
        document.getElementById(`dsrTab${cap}`)?.addEventListener("click", () => {
            activeTab = tab;
            renderDsrWorkspace();
        });
    });

    document.getElementById("dsrRulesSearch")?.addEventListener("input", (e) => {
        rulesSearch = e.target.value || "";
        renderRulesPane();
    });
    document.getElementById("dsrRulesFilter")?.addEventListener("change", (e) => {
        rulesFilter = e.target.value || "all";
        renderRulesPane();
    });
    document.getElementById("dsrRulesViewMode")?.addEventListener("change", (e) => {
        rulesViewMode = e.target.value || "prefix";
        renderRulesPane();
    });

    // Modal wiring
    const routeModal = document.getElementById("dsrRouteModal");
    document.getElementById("btnCloseDsrRouteModal")?.addEventListener("click", closeDsrRouteModal);
    document.getElementById("btnCancelDsrRouteModal")?.addEventListener("click", closeDsrRouteModal);
    routeModal?.addEventListener("click", (e) => {
        if (e.target === routeModal) closeDsrRouteModal();
    });
    document.addEventListener("keydown", (e) => {
        if (e.key === "Escape" && routeModal?.classList.contains("show")) {
            closeDsrRouteModal();
        }
    });
    document.getElementById("btnDsrPresetHub")?.addEventListener("click", () => {
        const hub = _getExitHubGroup();
        if (!hub) return;
        document.querySelectorAll("#dsrModalAssignGrid select[data-node-id]").forEach(sel => {
            sel.value = hub.mapping[sel.getAttribute("data-node-id")] || "";
        });
    });
    document.getElementById("btnDsrPresetClear")?.addEventListener("click", () => {
        document.querySelectorAll("#dsrModalAssignGrid select[data-node-id]").forEach(sel => { sel.value = ""; });
    });
    const btnPreflight = document.getElementById("btnDsrModalPreflight");
    btnPreflight?.addEventListener("click", async () => {
        const cidr = document.getElementById("dsrModalCidr")?.value.trim() || "";
        const map = collectModalAssignments();
        const pfBox = document.getElementById("dsrModalPreflightBox");
        btnPreflight.disabled = true;
        try {
            const res = await applyPrefixRaw(cidr, map, true);
            if (pfBox) {
                pfBox.className = `dsr-preflight-box ${res.ok ? "is-ok" : "is-bad"}`;
                pfBox.textContent = res.ok
                    ? t("dsr_routing.preflight_ok", { cidr: res.data.cidr || cidr, clean: (res.data.preflight?.conflicts_to_clean || []).length })
                    : (res.data.error || t("dsr_routing.toast_apply_fail"));
            }
        } finally {
            btnPreflight.disabled = false;
        }
    });
    document.getElementById("btnDsrModalApply")?.addEventListener("click", async () => {
        const cidr = document.getElementById("dsrModalCidr")?.value.trim() || "";
        const map = collectModalAssignments();
        const btn = document.getElementById("btnDsrModalApply");
        if (btn) btn.disabled = true;
        try {
            const res = await applyPrefixRaw(cidr, map, false);
            if (res.ok) {
                showToast(t("dsr_routing.toast_applied", { cidr: res.data.cidr || cidr }), "success");
                closeDsrRouteModal();
                await loadDsrRoutingWorkspace(true);
            } else {
                const pfBox = document.getElementById("dsrModalPreflightBox");
                if (pfBox) {
                    pfBox.className = "dsr-preflight-box is-bad";
                    pfBox.textContent = res.data.error || t("dsr_routing.toast_apply_fail");
                }
                showToast(res.data.error || t("dsr_routing.toast_apply_fail"), "error");
            }
        } finally {
            if (btn) btn.disabled = false;
        }
    });

    onLanguageChanged(() => {
        if (fleetData) renderDsrWorkspace();
    });
}
