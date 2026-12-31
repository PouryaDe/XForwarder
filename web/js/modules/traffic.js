// ============================================================================
// XForwarder Web UI - Traffic & Bandwidth Subsystem (Native ES Module)
// ============================================================================

import { API_BASE } from "./api.js";
import { formatBytes, showToast, escapeHtml, askConfirm, compareNatural, formatPanelTime, formatPanelDate, formatPanelDateTime } from "./utils.js";
import { currentRules, lastRuntime, lastTrafficData } from "./state.js";
import { t, onLanguageChanged } from "./i18n.js";

let currentTrafficEntity = "all:all";
let currentTrafficPeriod = "24h";
let trafficModalLoading = false;

/** Formats SQLite traffic bucket timestamps into Tehran-localized chart and table labels. */
function formatTrafficBucket(row, period) {
    const rawLabel = (row && (row.period || row.label)) ? String(row.period || row.label) : "";
    const ts = row && row.timestamp ? Number(row.timestamp) : 0;
    if ((period === "7d" || period === "30d") && /^\d{4}-\d{2}-\d{2}$/.test(rawLabel)) {
        const parts = rawLabel.split("-");
        return { shortLabel: `${parts[1]}/${parts[2]}`, fullLabel: rawLabel };
    }
    if (ts > 0) {
        if (period === "24h") {
            const hm = formatPanelTime(ts, { hour: "2-digit", minute: "2-digit", second: undefined });
            const full = formatPanelDateTime(ts, { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
            return { shortLabel: hm, fullLabel: full };
        }
        if (period === "7d" || period === "30d") {
            const md = formatPanelDate(ts, { month: "2-digit", day: "2-digit" }).replace(/-/g, "/");
            const full = formatPanelDate(ts, { year: "numeric", month: "2-digit", day: "2-digit" });
            return { shortLabel: md, fullLabel: full };
        }
        const ym = formatPanelDate(ts, { year: "numeric", month: "2-digit" });
        return { shortLabel: ym, fullLabel: ym };
    }
    let shortLabel = rawLabel;
    if (period === "24h" && shortLabel.includes(" ")) {
        shortLabel = shortLabel.split(" ")[1] || shortLabel;
    } else if (shortLabel.includes("-")) {
        const parts = shortLabel.split("-");
        if (parts.length === 3) shortLabel = `${parts[1]}/${parts[2]}`;
    }
    return { shortLabel, fullLabel: rawLabel };
}

export function populateTrafficEntitySelect(selectedType, selectedId) {
    const portOptgroup = document.getElementById("trafficPortOptgroup");
    const typeOptgroup = document.getElementById("trafficTypeOptgroup");
    const tunnelOptgroup = document.getElementById("trafficTunnelOptgroup");
    const entitySelect = document.getElementById("trafficEntitySelect");
    if (!entitySelect) return;

    if (portOptgroup) {
        if (currentRules && currentRules.length > 0) {
            portOptgroup.innerHTML = currentRules
                .slice()
                .sort((a, b) => (Number(a.port) || 0) - (Number(b.port) || 0))
                .map(r => {
                    const cat = r.category ? ` [${r.category}]` : "";
                    const exclList = Array.isArray(r.excluded_ports) ? r.excluded_ports : [];
                    const pLabel = exclList.length > 0 ? `!={${exclList.join(", ")}}` : (r.port_range || r.port);
                    return `<option value="port:${r.port}">Port :${escapeHtml(pLabel)}${escapeHtml(cat)}</option>`;
                })
                .join("");
        } else {
            portOptgroup.innerHTML = `<option disabled>No forwarded ports</option>`;
        }
    }

    if (typeOptgroup) {
        typeOptgroup.innerHTML = `
            <option value="server:total">Total Server (Physical NICs)</option>
            <option value="method:haproxy">Direct IPv6 Relay (HAProxy)</option>
            <option value="method:nftables">Kernel Tunnel DNAT (NFTables)</option>
            <option value="method:nftables_dsr">DSR Classic · Iran (All-Packet)</option>
            <option value="method:nftables_dsr_relay">DSR Classic · Outside (3-Hop SNAT)</option>
            <option value="method:nftables_dsr_synack">DSR Hybrid · Iran (SYN-ACK Bypass)</option>
            <option value="method:nftables_dsr_direct">DSR Hybrid · Outside (Direct Return)</option>
            <option value="tunnel_type:gre">GRE Tunnels (gre*)</option>
            <option value="tunnel_type:ipip">IPIP Tunnels (ipip*)</option>
            <option value="tunnel_type:wireguard">WireGuard / AWG (awg*)</option>
            <option value="tunnel_type:ipsec_esp">IPsec ESP / XFRM (esp*)</option>
            <option value="tunnel_type:backhaul">Backhaul Tunnels (bh*)</option>
            <option value="tunnel_type:none_tun">NONE-TUN Raw IPX (nonet*)</option>
            <option value="tunnel_type:dagger_dcpi">DaggerCore DCPI (dcvip*)</option>
            <option value="tunnel_type:xhttp_split">XHTTP Split-Upload (xhttp*)</option>
        `;
    }

    if (tunnelOptgroup) {
        const netTunnels = (lastRuntime && lastRuntime.tunnel_interfaces) || [];
        const xhttpRelays = (lastRuntime && lastRuntime.xhttp_relays) || [];
        const dbTunnels = (lastTrafficData && lastTrafficData.tunnels) ? Object.keys(lastTrafficData.tunnels) : [];
        const tunnelNames = Array.from(new Set([
            ...netTunnels.map(t => (typeof t === 'string' ? t : t.name)),
            ...xhttpRelays.map(r => r && r.ifname),
            ...dbTunnels,
        ].filter(Boolean)));
        if (tunnelNames.length > 0) {
            tunnelOptgroup.innerHTML = tunnelNames
                .sort(compareNatural)
                .map(name => `<option value="tunnel:${escapeHtml(name)}">${String(name).startsWith("xhttp") ? "XHTTP Split Relay" : "Tunnel Interface"}: ${escapeHtml(name)}</option>`)
                .join("");
        } else {
            tunnelOptgroup.innerHTML = `<option disabled>No active tunnel devices</option>`;
        }
    }

    const targetVal = `${selectedType}:${selectedId}`;
    if (Array.from(entitySelect.options).some(o => o.value === targetVal)) {
        entitySelect.value = targetVal;
    } else {
        entitySelect.value = "all:all";
    }
}

export function openTrafficModal(entityType = "all", entityId = "all") {
    const modal = document.getElementById("trafficModal");
    if (!modal) return;

    currentTrafficEntity = `${entityType}:${entityId}`;
    populateTrafficEntitySelect(entityType, entityId);

    const pills = document.querySelectorAll("#trafficPeriodPills .period-pill");
    pills.forEach(p => {
        if (p.getAttribute("data-period") === currentTrafficPeriod) {
            p.classList.add("active");
        } else {
            p.classList.remove("active");
        }
    });

    modal.classList.add("show");
    loadTrafficModalData();
}

export function closeTrafficModal() {
    const modal = document.getElementById("trafficModal");
    if (modal) modal.classList.remove("show");
}

export function handleTrafficEntityChange() {
    const entitySelect = document.getElementById("trafficEntitySelect");
    if (!entitySelect) return;
    currentTrafficEntity = entitySelect.value || "all:all";
    loadTrafficModalData();
}

export function handleTrafficPeriodChange(period) {
    currentTrafficPeriod = period;
    const pills = document.querySelectorAll("#trafficPeriodPills .period-pill");
    pills.forEach(p => {
        if (p.getAttribute("data-period") === period) {
            p.classList.add("active");
        } else {
            p.classList.remove("active");
        }
    });
    loadTrafficModalData();
}

/**
 * Computes CSS segment heights (summing to 100% of wire volume) and payload
 * directional share percentages (summing to 100% of RX + TX) for stacked bars.
 */
function computeStackedBarSegments(tx, rx, ovh) {
    const safeTx = Math.max(0, Number(tx) || 0);
    const safeRx = Math.max(0, Number(rx) || 0);
    const safeOvh = Math.max(0, Number(ovh) || 0);
    const payload = safeTx + safeRx;
    const wire = payload + safeOvh;
    if (wire <= 0) {
        return { wire: 0, barTxPct: 0, barRxPct: 0, barOvhPct: 0, txSharePct: 0, rxSharePct: 0, ovhRatio: "0.0" };
    }
    const txSharePct = payload > 0 ? Math.round((safeTx / payload) * 100) : 0;
    const rxSharePct = payload > 0 ? (100 - txSharePct) : 0;
    const rawOvhPct = safeOvh > 0 ? Math.max(2, Math.round((safeOvh / wire) * 100)) : 0;
    const barOvhPct = payload > 0 ? Math.min(96, rawOvhPct) : rawOvhPct;
    const payloadPct = Math.max(0, 100 - barOvhPct);
    const barTxPct = payload > 0 ? Math.round((safeTx / payload) * payloadPct) : 0;
    const barRxPct = Math.max(0, payloadPct - barTxPct);
    const ovhRatio = payload > 0 ? ((safeOvh / payload) * 100).toFixed(1) : "0.0";
    return { wire, barTxPct, barRxPct, barOvhPct, txSharePct, rxSharePct, ovhRatio };
}


export function renderTrafficBreakdown(summary, entityType, entityId) {
    const section = document.getElementById("trafficBreakdownSection");
    const grid = document.getElementById("trafficBreakdownGrid");
    const titleEl = document.getElementById("trafficBreakdownTitle");
    const subEl = document.getElementById("trafficBreakdownSubtitle");
    if (!section || !grid) return;

    let items = [];
    if (entityType === "port" && summary.path_breakdown && summary.path_breakdown.length > 0) {
        if (titleEl) titleEl.textContent = `Port :${entityId} Relay Paths Breakdown`;
        if (subEl) subEl.textContent = "Traffic divided by active forwarding path";
        items = summary.path_breakdown;
    } else if (summary.type_breakdown && summary.type_breakdown.length > 0) {
        if (titleEl) titleEl.textContent = "Forwarding Methods & Tunnel Types Breakdown";
        if (subEl) subEl.textContent = "Distribution across Direct IPv6 and tunnel protocols";
        items = summary.type_breakdown;
    }

    if (!items || items.length === 0) {
        section.style.display = "none";
        return;
    }

    section.style.display = "flex";

    const colors = [
        "var(--accent-mint)",
        "var(--accent-cyan)",
        "var(--accent-violet)",
        "var(--accent-amber)",
        "var(--accent-rose)",
        "var(--accent-blue)"
    ];

    grid.innerHTML = items.map((it, idx) => {
        const color = colors[idx % colors.length];
        const pct = Math.min(100, Math.max(0, it.percentage || 0));
        const total = it.total_bytes || 0;
        const tx = it.tx_bytes || 0;
        const rx = it.rx_bytes || 0;
        const ovh = it.overhead_bytes || 0;
        const ovhPct = it.overhead_pct || 0;
        const ovhTip = t("overview.overhead_tooltip", {
            ovh: formatBytes(ovh),
            pct: ovhPct,
            wire: formatBytes(total + ovh)
        }, `Tunnel encapsulation overhead: +${formatBytes(ovh)} (+${ovhPct}%) · Wire total: ${formatBytes(total + ovh)}`);

        return `
            <div class="breakdown-card">
                <div class="breakdown-card-top">
                    <span class="breakdown-name" title="${escapeHtml(it.label)}">${escapeHtml(it.label)}</span>
                    <span class="breakdown-pct-chip" style="color:${color}; background:${color}1f;">${pct}%</span>
                </div>
                <div class="breakdown-bar-track">
                    <div class="breakdown-bar-fill" style="width:${pct}%; background:${color};"></div>
                </div>
                <div class="breakdown-meta-row">
                    <span style="font-weight:700; color:var(--text-primary);">${formatBytes(total)}</span>
                    <span>↑ ${formatBytes(rx)} · ↓ ${formatBytes(tx)}</span>
                </div>
                ${ovh > 0 ? `<div class="breakdown-overhead-row"><span class="breakdown-overhead-chip ltr-mono" title="${escapeHtml(ovhTip)}">⚡ +${formatBytes(ovh)} (+${ovhPct}%)</span></div>` : ""}
            </div>
        `;
    }).join("");
}

export function renderTrafficBarsChart(rows) {
    const container = document.getElementById("trafficBarsContainer");
    if (!container) return;

    if (!rows || rows.length === 0) {
        container.innerHTML = `
            <div style="display:flex;align-items:center;justify-content:center;width:100%;height:100%;color:var(--text-muted);font-size:0.8rem;">
                No traffic recorded during this period yet.
            </div>
        `;
        return;
    }

    const maxVal = Math.max(...rows.map(r => r.wire_total_bytes || ((r.total_bytes || 0) + (r.overhead_bytes || 0))), 1);
    const totalBars = rows.length;
    const labelStep = totalBars > 12 ? Math.ceil(totalBars / 8) : 1;
    const hasAnyOverhead = rows.some(r => (r.overhead_bytes || 0) > 0);
    const legendOvh = document.getElementById("trafficModalOverheadLegend");
    if (legendOvh) legendOvh.style.display = hasAnyOverhead ? "inline-flex" : "none";

    container.innerHTML = rows.map((r, idx) => {
        const total = r.total_bytes || 0;
        const tx = r.tx_bytes || 0;
        const rx = r.rx_bytes || 0;
        const ovh = r.overhead_bytes || 0;
        const { wire, barTxPct, barRxPct, barOvhPct, txSharePct, rxSharePct, ovhRatio } = computeStackedBarSegments(tx, rx, ovh);

        const stackHeightPct = wire > 0 ? Math.min(100, Math.max(4, Math.round((wire / maxVal) * 100))) : 2;

        const { shortLabel: label, fullLabel: fullTime } = formatTrafficBucket(r, currentTrafficPeriod);
        const isPeak = wire === maxVal && wire > 0;
        const showLabel = (idx === 0) || (idx === totalBars - 1) || (idx % labelStep === 0 && (totalBars - 1 - idx) >= Math.ceil(labelStep / 2));

        let posClass = "pos-center";
        if (idx < 3) posClass = "pos-left";
        else if (idx >= totalBars - 3) posClass = "pos-right";

        return `
            <div class="traffic-bar-col ${posClass}">
                <div class="traffic-tooltip">
                    <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; border-bottom:1px solid var(--line); padding-bottom:3px; margin-bottom:2px;">
                        <strong style="color:var(--text-primary); font-size:0.75rem;">${escapeHtml(fullTime)}</strong>
                        ${isPeak ? `<span style="font-size:0.6rem; font-weight:800; background:rgba(251,191,36,0.18); color:var(--accent-amber); border:1px solid rgba(251,191,36,0.4); padding:1px 4px; border-radius:4px;">PEAK</span>` : ""}
                    </div>
                    <div style="font-weight:700; color:var(--text-primary);">Total: <span style="color:var(--accent-cyan); font-weight:800;">${formatBytes(total)}</span></div>
                    <div style="display:flex; flex-direction:column; gap:2px; font-size:0.68rem; margin-top:2px;">
                        <span style="color:var(--accent-cyan); display:inline-flex; align-items:center; gap:4px;"><span style="width:6px;height:6px;border-radius:1px;background:var(--accent-cyan);display:inline-block;"></span>↑ RX: <b>${formatBytes(rx)}</b> (${rxSharePct}%)</span>
                        <span style="color:var(--accent-mint); display:inline-flex; align-items:center; gap:4px;"><span style="width:6px;height:6px;border-radius:1px;background:var(--accent-mint);display:inline-block;"></span>↓ TX: <b>${formatBytes(tx)}</b> (${txSharePct}%)</span>
                        ${ovh > 0 ? `<span style="color:var(--accent-amber); display:inline-flex; align-items:center; gap:4px;"><span style="width:6px;height:6px;border-radius:1px;background:var(--accent-amber);display:inline-block;"></span>⚡ ${escapeHtml(t("traffic_modal.overhead_short", {}, "Overhead"))}: <b>+${formatBytes(ovh)}</b> (+${ovhRatio}%)</span>` : ""}
                        ${ovh > 0 ? `<span style="color:var(--text-secondary); font-size:0.65rem; border-top:1px dashed var(--line); padding-top:2px; margin-top:1px;">${escapeHtml(t("traffic_modal.wire_total", { wire: formatBytes(wire) }, `Wire Total: ${formatBytes(wire)}`))}</span>` : ""}
                    </div>
                </div>
                <div class="traffic-bar-stack" style="height:${stackHeightPct}%;">
                    <div class="traffic-bar-segment segment-tx" style="height:${barTxPct}%;"></div>
                    <div class="traffic-bar-segment segment-rx" style="height:${barRxPct}%;"></div>
                    ${ovh > 0 ? `<div class="traffic-bar-segment segment-overhead" style="height:${barOvhPct}%;"></div>` : ""}
                </div>
                ${showLabel ? `<span class="traffic-bar-label">${escapeHtml(label)}</span>` : ""}
            </div>
        `;
    }).join("");
}

export function renderTrafficTable(rows) {
    const tableBody = document.getElementById("trafficTableBody");
    if (!tableBody) return;

    if (!rows || rows.length === 0) {
        tableBody.innerHTML = `<tr><td colspan="5" class="text-center py-4 text-muted">No records found for this period.</td></tr>`;
        return;
    }

    const totalSum = rows.reduce((acc, r) => acc + (r.total_bytes || 0), 0) || 1;
    const reversed = rows.slice().reverse();

    tableBody.innerHTML = reversed.map(r => {
        const total = r.total_bytes || 0;
        const tx = r.tx_bytes || 0;
        const rx = r.rx_bytes || 0;
        const ovh = r.overhead_bytes || 0;
        const ovhPct = total > 0 ? ((ovh / total) * 100).toFixed(1) : "0.0";
        const wire = r.wire_total_bytes || (total + ovh);
        const sharePct = Math.min(100, Math.round((total / totalSum) * 100));
        const { fullLabel: timeLabel } = formatTrafficBucket(r, currentTrafficPeriod);
        const ovhTip = t("overview.overhead_tooltip", {
            ovh: formatBytes(ovh),
            pct: ovhPct,
            wire: formatBytes(wire)
        }, `Tunnel encapsulation overhead: +${formatBytes(ovh)} (+${ovhPct}%) · Wire total: ${formatBytes(wire)}`);

        return `
            <tr>
                <td style="color:var(--text-primary); font-weight:600;">${escapeHtml(timeLabel)}</td>
                <td><span class="text-cyan font-mono">↑ ${formatBytes(rx)}</span></td>
                <td><span class="text-mint font-mono">↓ ${formatBytes(tx)}</span></td>
                <td>
                    <span class="text-violet font-mono" style="font-weight:700;">${formatBytes(total)}</span>
                    ${ovh > 0 ? `<span class="table-overhead-pill ltr-mono" title="${escapeHtml(ovhTip)}">⚡ +${formatBytes(ovh)} (+${ovhPct}%)</span>` : ""}
                </td>
                <td>
                    <div style="display:flex; align-items:center; gap:8px;">
                        <div style="flex:1; height:6px; background:rgba(255,255,255,0.08); border-radius:3px; overflow:hidden;">
                            <div style="width:${sharePct}%; height:100%; background:var(--accent-mint);"></div>
                        </div>
                        <span style="font-size:0.7rem; color:var(--text-muted);">${sharePct}%</span>
                    </div>
                </td>
            </tr>
        `;
    }).join("");
}

export async function loadTrafficModalData() {
    if (trafficModalLoading) return;
    trafficModalLoading = true;

    const [entityType, entityId] = currentTrafficEntity.split(":");
    const titleEl = document.getElementById("trafficModalTitle");
    const subEl = document.getElementById("trafficModalSubtitle");
    const tableBody = document.getElementById("trafficTableBody");
    const recordsCountEl = document.getElementById("trafficRecordsCount");
    const barsContainer = document.getElementById("trafficBarsContainer");

    // Immediate loading feedback for user
    if (tableBody) {
        tableBody.innerHTML = `<tr><td colspan="5" class="text-center py-4 text-muted"><span class="btn-spinner" style="width:14px;height:14px;display:inline-block;vertical-align:middle;margin-right:8px;"></span> Loading traffic records...</td></tr>`;
    }
    if (barsContainer) {
        barsContainer.innerHTML = `<div style="display:flex;align-items:center;justify-content:center;height:100%;width:100%;color:var(--text-muted);font-size:0.85rem;"><span class="btn-spinner" style="width:14px;height:14px;display:inline-block;vertical-align:middle;margin-right:8px;"></span> Loading timeline chart...</div>`;
    }
    if (recordsCountEl) {
        recordsCountEl.textContent = "Loading...";
    }

    const isXhttpView = (entityType === "tunnel" && String(entityId || "").startsWith("xhttp"))
        || (entityType === "tunnel_type" && entityId === "xhttp_split");
    const txMetaEl = document.getElementById("kpiTxMeta");
    const rxMetaEl = document.getElementById("kpiRxMeta");
    if (txMetaEl) {
        txMetaEl.textContent = t("traffic_modal.outbound_meta", {}, "Sent to clients / targets");
    }
    if (rxMetaEl) {
        rxMetaEl.textContent = t("traffic_modal.inbound_meta", {}, "Received from clients");
    }

    if (titleEl) {
        if (entityType === "all") {
            titleEl.textContent = "Global Traffic & Bandwidth Analytics";
            if (subEl) subEl.textContent = "Aggregated usage across all forwarded ports and kernel tunnels";
        } else if (entityType === "server") {
            titleEl.textContent = "Total Server (Physical NICs) Analytics";
            if (subEl) subEl.textContent = "Raw host bandwidth measured on physical NICs (excludes virtual tunnel double-counting)";
        } else if (entityType === "port") {
            const matchedRule = currentRules && currentRules.find(r => String(r.port) === String(entityId) || String(r.id) === `rule-${entityId}`);
            const exclList = matchedRule && Array.isArray(matchedRule.excluded_ports) ? matchedRule.excluded_ports : [];
            const displayPortLabel = exclList.length > 0 ? `!={${exclList.join(", ")}}` : (matchedRule && matchedRule.port_range ? matchedRule.port_range : entityId);
            titleEl.textContent = `Port :${displayPortLabel} Bandwidth Analytics`;
            if (subEl) subEl.textContent = `Traffic accounting for forwarded port ${displayPortLabel} (HAProxy / NFTables / Nginx)`;
        } else if (entityType === "method") {
            const methodLabelMap = {
                haproxy: "Direct IPv6 (HAProxy Relay)",
                nftables: "Kernel Tunnel DNAT (NFTables)",
                nftables_dsr: "DSR Classic · Iran (All-Packet)",
                nftables_dsr_relay: "DSR Classic · Outside (3-Hop SNAT)",
                nftables_dsr_synack: "DSR Hybrid · Iran (SYN-ACK Bypass)",
                nftables_dsr_direct: "DSR Hybrid · Outside (Direct Return)"
            };
            const methodLabel = methodLabelMap[entityId] || entityId;
            titleEl.textContent = `${methodLabel} Analytics`;
            if (subEl) subEl.textContent = `Aggregated bandwidth forwarded via ${methodLabel}`;
        } else if (entityType === "tunnel_type") {
            const tLabel = entityId.toUpperCase();
            titleEl.textContent = `${tLabel} Tunnels Bandwidth Analytics`;
            if (subEl) {
                subEl.textContent = isXhttpView
                    ? t("traffic_modal.xhttp_sub", {}, "Split-path telemetry: Upload via Iran, Download directly from Kharej")
                    : `Aggregated bandwidth for all ${tLabel} virtual interfaces`;
            }
        } else if (entityType === "tunnel") {
            titleEl.textContent = isXhttpView ? `XHTTP Split Relay ${entityId} Analytics` : `Tunnel Interface ${entityId} Analytics`;
            if (subEl) {
                subEl.textContent = isXhttpView
                    ? t("traffic_modal.xhttp_sub", {}, "Split-path telemetry: Upload via Iran, Download directly from Kharej")
                    : `Kernel device accounting for virtual interface ${entityId}`;
            }
        }
    }

    try {
        const [sumRes, tsRes] = await Promise.all([
            fetch(`${API_BASE}/traffic/summary?entity_type=${encodeURIComponent(entityType)}&entity_id=${encodeURIComponent(entityId)}&period=${encodeURIComponent(currentTrafficPeriod)}`),
            fetch(`${API_BASE}/traffic/timeseries?entity_type=${encodeURIComponent(entityType)}&entity_id=${encodeURIComponent(entityId)}&period=${encodeURIComponent(currentTrafficPeriod)}`)
        ]);

        const sumJson = sumRes.ok ? await sumRes.json().catch(() => ({})) : {};
        const tsJson = tsRes.ok ? await tsRes.json().catch(() => ({})) : {};

        const summary = (sumJson && sumJson.data) ? sumJson.data : (sumJson || {});
        const rows = (tsJson && Array.isArray(tsJson.data)) ? tsJson.data : (Array.isArray(tsJson) ? tsJson : []);

        const rxEl = document.getElementById("kpiTotalRx") || document.getElementById("trafficStatRx");
        const txEl = document.getElementById("kpiTotalTx") || document.getElementById("trafficStatTx");
        const totalEl = document.getElementById("kpiTotalBytes") || document.getElementById("trafficStatTotal");
        const peakEl = document.getElementById("trafficStatPeak");
        const cycleTotalEl = document.getElementById("kpiCycleTotal");
        const cycleMetaEl = document.getElementById("kpiCycleMeta");

        const totalRx = summary.total_rx_bytes !== undefined ? summary.total_rx_bytes : (summary.total_rx !== undefined ? summary.total_rx : (summary.rx_bytes || 0));
        const totalTx = summary.total_tx_bytes !== undefined ? summary.total_tx_bytes : (summary.total_tx !== undefined ? summary.total_tx : (summary.tx_bytes || 0));
        const totalBytes = summary.total_bytes || 0;

        if (rxEl) rxEl.textContent = formatBytes(totalRx);
        if (txEl) txEl.textContent = formatBytes(totalTx);
        if (totalEl) totalEl.textContent = formatBytes(totalBytes);
        if (peakEl) peakEl.textContent = formatBytes(summary.peak_hour_bytes || 0);

        const kpiGrid = document.getElementById("trafficKpiGrid");
        const ovhCard = document.getElementById("kpiOverheadCard");
        const ovhBytesEl = document.getElementById("kpiOverheadBytes");
        const ovhBadgeEl = document.getElementById("kpiOverheadBadge");
        const ovhMetaEl = document.getElementById("kpiOverheadMeta");
        const overheadBytes = summary.total_overhead_bytes || 0;
        const wireTotal = summary.wire_total_bytes || (totalBytes + overheadBytes);
        const overheadPct = summary.overhead_pct || 0;
        if (ovhCard) {
            if (overheadBytes > 0) {
                ovhCard.style.display = "flex";
                if (kpiGrid) kpiGrid.classList.add("has-overhead");
                if (ovhBytesEl) ovhBytesEl.textContent = `+${formatBytes(overheadBytes)}`;
                if (ovhBadgeEl) ovhBadgeEl.textContent = `+${overheadPct}%`;
                if (ovhMetaEl) {
                    ovhMetaEl.textContent = t("traffic_modal.wire_total", { wire: formatBytes(wireTotal) }, `Wire Total: ${formatBytes(wireTotal)}`);
                }
            } else {
                ovhCard.style.display = "none";
                if (kpiGrid) kpiGrid.classList.remove("has-overhead");
            }
        }

        const cycleBytes = summary.cycle_bytes !== undefined ? summary.cycle_bytes : (summary.cycle_total !== undefined ? summary.cycle_total : 0);
        if (cycleTotalEl) cycleTotalEl.textContent = formatBytes(cycleBytes);
        if (cycleMetaEl) {
            if (summary.reset_timestamp) {
                cycleMetaEl.textContent = `Reset: ${formatPanelDateTime(summary.reset_timestamp, { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" })}`;
            } else {
                cycleMetaEl.textContent = "Active since service install";
            }
        }

        renderTrafficBarsChart(rows);
        renderTrafficTable(rows);
        renderTrafficBreakdown(summary, entityType, entityId);

        if (recordsCountEl) {
            recordsCountEl.textContent = `${rows.length} time slice(s)`;
        }
    } catch (err) {
        showToast("Error loading traffic data: " + err.message, "error");
        if (tableBody) {
            tableBody.innerHTML = `<tr><td colspan="5" class="text-center py-4 text-rose">Failed to load analytics: ${escapeHtml(err.message)}</td></tr>`;
        }
        if (barsContainer) {
            barsContainer.innerHTML = `<div style="display:flex;align-items:center;justify-content:center;height:100%;width:100%;color:var(--text-rose);font-size:0.82rem;">Failed to load timeline: ${escapeHtml(err.message)}</div>`;
        }
    } finally {
        trafficModalLoading = false;
    }
}

export async function triggerTrafficResetFromModal(fetchStatusCallback) {
    const [entityType, entityId] = currentTrafficEntity.split(":");
    const targetLabel = entityType === "all" ? "ALL ports and tunnels" : (entityType === "server" ? "Total Server (Physical NICs)" : (entityType === "port" ? `Port :${entityId}` : `Tunnel ${entityId}`));

    const confirmed = await askConfirm(
        `Reset Billing Cycle?`,
        `Reset current billing cycle counter for ${targetLabel}? Current usage will reset to 0, and historical hourly records will remain intact.`,
        { confirmText: t("confirm.reset_btn", {}, "Reset Counter"), variant: "primary" }
    );
    if (!confirmed) return;

    try {
        const res = await fetch(`${API_BASE}/traffic/reset`, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "Accept": "application/json"
            },
            body: JSON.stringify({
                entity_type: entityType,
                entity_id: entityId,
                wipe_history: false
            })
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.ok) {
            showToast(`Billing cycle reset successfully for ${targetLabel}!`, "success");
            loadTrafficModalData();
            if (typeof fetchStatusCallback === "function") fetchStatusCallback();
        } else {
            showToast(data.error || "Failed to reset traffic cycle", "error");
        }
    } catch (err) {
        showToast("Error resetting traffic: " + err.message, "error");
    }
}

export async function triggerWipeHistoryFromModal(fetchStatusCallback) {
    const [entityType, entityId] = currentTrafficEntity.split(":");
    const targetLabel = entityType === "all" ? "ALL ports and tunnels" : (entityType === "server" ? "Total Server (Physical NICs)" : (entityType === "port" ? `Port :${entityId}` : `Tunnel ${entityId}`));

    const confirmed = await askConfirm(
        `Wipe All Traffic History?`,
        `DANGER: Permanently wipe ALL recorded historical traffic data for ${targetLabel}? This cannot be undone.`,
        { confirmText: t("confirm.wipe_btn", {}, "Wipe History"), variant: "danger" }
    );
    if (!confirmed) return;

    try {
        const res = await fetch(`${API_BASE}/traffic/reset`, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "Accept": "application/json"
            },
            body: JSON.stringify({
                entity_type: entityType,
                entity_id: entityId,
                wipe_history: true
            })
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.ok) {
            showToast(`Traffic history permanently wiped for ${targetLabel}!`, "info");
            loadTrafficModalData();
            if (typeof fetchStatusCallback === "function") fetchStatusCallback();
        } else {
            showToast(data.error || "Failed to wipe traffic history", "error");
        }
    } catch (err) {
        showToast("Error wiping traffic: " + err.message, "error");
    }
}

export async function promptResetTraffic(entityType, entityId, fetchStatusCallback) {
    const targetLabel = entityType === "port" ? `Port :${entityId}` : `Tunnel ${entityId}`;
    const confirmed = await askConfirm(
        `Reset Traffic for ${targetLabel}?`,
        `Reset the current billing cycle counter for ${targetLabel} to 0? Historical hourly analytics will be preserved.`,
        { confirmText: t("confirm.reset_btn", {}, "Reset Counter"), variant: "primary" }
    );
    if (!confirmed) return;

    try {
        const res = await fetch(`${API_BASE}/traffic/reset`, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "Accept": "application/json"
            },
            body: JSON.stringify({
                entity_type: entityType,
                entity_id: entityId,
                wipe_history: false
            })
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.ok) {
            showToast(`Billing cycle reset for ${targetLabel}!`, "success");
            if (typeof fetchStatusCallback === "function") fetchStatusCallback();
        } else {
            showToast(data.error || "Failed to reset traffic", "error");
        }
    } catch (err) {
        showToast("Error resetting traffic: " + err.message, "error");
    }
}

export function initTrafficAnalytics() {
    const btnOpen = document.getElementById("btnOpenTrafficModal");
    if (btnOpen) {
        btnOpen.addEventListener("click", () => openTrafficModal("all", "all"));
    }

    const btnClose = document.getElementById("btnCloseTrafficModal");
    if (btnClose) {
        btnClose.addEventListener("click", closeTrafficModal);
    }

    const btnCloseFooter = document.getElementById("btnCloseTrafficModalFooter");
    if (btnCloseFooter) {
        btnCloseFooter.addEventListener("click", closeTrafficModal);
    }

    const modal = document.getElementById("trafficModal");
    if (modal) {
        modal.addEventListener("click", (e) => {
            if (e.target === modal) {
                closeTrafficModal();
            }
        });
    }

    document.addEventListener("keydown", (e) => {
        if (e.key === "Escape" && modal && modal.classList.contains("show")) {
            closeTrafficModal();
        }
    });

    const entitySelect = document.getElementById("trafficEntitySelect");
    if (entitySelect) {
        entitySelect.addEventListener("change", handleTrafficEntityChange);
    }

    const pills = document.querySelectorAll("#trafficPeriodPills .period-pill");
    pills.forEach(p => {
        p.addEventListener("click", () => {
            const period = p.getAttribute("data-period");
            if (period) handleTrafficPeriodChange(period);
        });
    });

    const btnResetCycle = document.getElementById("btnTrafficResetCycle");
    if (btnResetCycle) {
        btnResetCycle.addEventListener("click", () => triggerTrafficResetFromModal());
    }

    const btnWipeHistory = document.getElementById("btnTrafficWipeHistory");
    if (btnWipeHistory) {
        btnWipeHistory.addEventListener("click", () => triggerWipeHistoryFromModal());
    }

    // Overview 24h / 7d / 30d Daily Traffic Range Tabs, Daily Breakdown Toggle & Refresh
    const btnOv24h = document.getElementById("btnOvTraffic24h");
    if (btnOv24h && !btnOv24h._xfwdBound) {
        btnOv24h._xfwdBound = true;
        btnOv24h.addEventListener("click", () => loadOverviewTrafficChart("24h"));
    }
    const btnOv7d = document.getElementById("btnOvTraffic7d");
    if (btnOv7d && !btnOv7d._xfwdBound) {
        btnOv7d._xfwdBound = true;
        btnOv7d.addEventListener("click", () => loadOverviewTrafficChart("7d"));
    }
    const btnOv30d = document.getElementById("btnOvTraffic30d");
    if (btnOv30d && !btnOv30d._xfwdBound) {
        btnOv30d._xfwdBound = true;
        btnOv30d.addEventListener("click", () => loadOverviewTrafficChart("30d"));
    }
    const btnOvScopeTunnels = document.getElementById("btnOvScopeTunnels");
    if (btnOvScopeTunnels && !btnOvScopeTunnels._xfwdBound) {
        btnOvScopeTunnels._xfwdBound = true;
        btnOvScopeTunnels.addEventListener("click", () => loadOverviewTrafficChart(currentOverviewPeriod, "all"));
    }
    const btnOvScopeServer = document.getElementById("btnOvScopeServer");
    if (btnOvScopeServer && !btnOvScopeServer._xfwdBound) {
        btnOvScopeServer._xfwdBound = true;
        btnOvScopeServer.addEventListener("click", () => loadOverviewTrafficChart(currentOverviewPeriod, "server"));
    }
    const btnToggleDaily = document.getElementById("btnToggleOvDailyTable");
    if (btnToggleDaily && !btnToggleDaily._xfwdBound) {
        btnToggleDaily._xfwdBound = true;
        btnToggleDaily.addEventListener("click", toggleOverviewDailyTable);
    }
    const btnRefreshOv = document.getElementById("btnRefreshOvTraffic");
    if (btnRefreshOv && !btnRefreshOv._xfwdBound) {
        btnRefreshOv._xfwdBound = true;
        btnRefreshOv.addEventListener("click", async () => {
            btnRefreshOv.classList.add("spinning");
            await loadOverviewTrafficChart();
            setTimeout(() => btnRefreshOv.classList.remove("spinning"), 400);
        });
    }
    if (!initTrafficAnalytics._xfwdLangBound) {
        initTrafficAnalytics._xfwdLangBound = true;
        onLanguageChanged(() => {
            updateOverviewTrafficChrome(currentOverviewPeriod, lastOverviewSummary, lastOverviewRows);
            if (lastOverviewRows && (currentOverviewPeriod === "7d" || currentOverviewPeriod === "30d")) {
                renderOverviewDailyTable(lastOverviewRows, currentOverviewPeriod);
            }
        });
    }
}

// ── Overview Page Daily Traffic Chart & KPIs ──
const OV_TRAFFIC_PERIOD_KEY = "xfwd_ov_traffic_period";
const OV_TRAFFIC_SCOPE_KEY = "xfwd_ov_traffic_scope";
const OV_DAILY_TABLE_OPEN_KEY = "xfwd_ov_daily_table_open";
const VALID_OVERVIEW_PERIODS = ["24h", "7d", "30d"];
const VALID_OVERVIEW_SCOPES = ["all", "server"];

function _loadSavedOverviewScope() {
    try {
        const saved = localStorage.getItem(OV_TRAFFIC_SCOPE_KEY);
        return VALID_OVERVIEW_SCOPES.includes(saved) ? saved : "all";
    } catch (_) {
        return "all";
    }
}

function _saveOverviewScope(scope) {
    try {
        localStorage.setItem(OV_TRAFFIC_SCOPE_KEY, scope);
    } catch (_) { }
}

function _loadSavedOverviewPeriod() {
    try {
        const saved = localStorage.getItem(OV_TRAFFIC_PERIOD_KEY);
        return VALID_OVERVIEW_PERIODS.includes(saved) ? saved : "24h";
    } catch (_) {
        return "24h";
    }
}

function _saveOverviewPeriod(period) {
    try {
        localStorage.setItem(OV_TRAFFIC_PERIOD_KEY, period);
    } catch (_) { }
}

function _loadSavedDailyTableOpen() {
    try {
        return localStorage.getItem(OV_DAILY_TABLE_OPEN_KEY) === "1";
    } catch (_) {
        return false;
    }
}

function _saveDailyTableOpen(isOpen) {
    try {
        localStorage.setItem(OV_DAILY_TABLE_OPEN_KEY, isOpen ? "1" : "0");
    } catch (_) { }
}

let currentOverviewPeriod = _loadSavedOverviewPeriod();
let currentOverviewScope = _loadSavedOverviewScope();
let ovDailyTableOpen = _loadSavedDailyTableOpen();
let overviewTrafficSeq = 0;
let overviewTrafficController = null;
let lastOverviewSummary = null;
let lastOverviewRows = null;

function syncOverviewDailyTableChrome(period) {
    const wrap = document.getElementById("ovTrafficDailyBreakdownWrap");
    const btn = document.getElementById("btnToggleOvDailyTable");
    const panel = document.getElementById("ovTrafficDailyTablePanel");
    const labelEl = document.getElementById("ovDailyBreakdownLabel");
    const countEl = document.getElementById("ovDailyBreakdownCount");
    const isDaily = period === "7d" || period === "30d";

    if (wrap) {
        wrap.style.display = isDaily ? "block" : "none";
        wrap.classList.toggle("is-open", isDaily && ovDailyTableOpen);
    }
    if (btn) btn.setAttribute("aria-expanded", (isDaily && ovDailyTableOpen) ? "true" : "false");
    if (panel) panel.style.display = (isDaily && ovDailyTableOpen) ? "block" : "none";
    if (labelEl) labelEl.textContent = t("overview.daily_breakdown_btn", {}, "Daily Breakdown");
    if (countEl) {
        const days = period === "30d" ? 30 : 7;
        countEl.textContent = t("overview.daily_breakdown_days", { days }, `${days} Days`);
    }
}

export function toggleOverviewDailyTable() {
    ovDailyTableOpen = !ovDailyTableOpen;
    _saveDailyTableOpen(ovDailyTableOpen);
    syncOverviewDailyTableChrome(currentOverviewPeriod);
}

function _buildOverviewDailyTicksHtml(rows, period) {
    if (period === "24h") {
        return [
            `<span>${escapeHtml(t("overview.ticks_24h", {}, "24h ago"))}</span>`,
            `<span>${escapeHtml(t("overview.ticks_18h", {}, "18h ago"))}</span>`,
            `<span>${escapeHtml(t("overview.ticks_12h", {}, "12h ago"))}</span>`,
            `<span>${escapeHtml(t("overview.ticks_6h", {}, "6h ago"))}</span>`,
            `<span>${escapeHtml(t("overview.ticks_now", {}, "Now"))}</span>`
        ].join("");
    }
    if (Array.isArray(rows) && rows.length >= 2) {
        const n = rows.length;
        const indices = [0, Math.floor((n - 1) * 0.25), Math.floor((n - 1) * 0.5), Math.floor((n - 1) * 0.75), n - 1];
        return indices.map((idx, pos) => {
            if (pos === indices.length - 1) {
                return `<span>${escapeHtml(t("overview.ticks_today", {}, "Today"))}</span>`;
            }
            const { shortLabel } = formatTrafficBucket(rows[idx], period);
            return `<span class="ltr-mono">${escapeHtml(shortLabel)}</span>`;
        }).join("");
    }
    const spanDays = period === "30d" ? 30 : 7;
    return `<span>${spanDays}d ago</span><span>Today</span>`;
}

function updateOverviewTrafficChrome(period, summary = null, rows = null) {
    const rangeBadge = document.getElementById("ovTrafficRangeBadge");
    const cardSubtitle = document.getElementById("ovTrafficCardSubtitle");
    const chartTitleRange = document.getElementById("ovTrafficChartRangeTitle");
    const chartTitlePrefix = document.getElementById("ovTrafficChartTitlePrefix");
    const totalLabel = document.getElementById("ovTrafficTotalLabel");
    const totalSub = document.getElementById("ovTrafficCardSub");
    const peakLabel = document.getElementById("ovTrafficPeakLabel");
    const kpiPeak = document.getElementById("ovTrafficCardPeak");
    const kpiPeakTime = document.getElementById("ovTrafficCardPeakTime");
    const ticks = document.getElementById("ovTrafficTimelineTicks");

    const rangeTextMap = {
        "24h": t("overview.past_24h", {}, "Past 24 Hours"),
        "7d": t("overview.past_7d", {}, "Past 7 Days"),
        "30d": t("overview.past_30d", {}, "Past 30 Days"),
    };
    const totalLabelMap = {
        "24h": t("overview.traffic_total", {}, "24h Total Traffic"),
        "7d": t("overview.traffic_total_7d", {}, "7d Total Traffic"),
        "30d": t("overview.traffic_total_30d", {}, "30d Total Traffic"),
    };
    const isDaily = period === "7d" || period === "30d";
    const isServerScope = currentOverviewScope === "server";
    const rangeText = rangeTextMap[period] || rangeTextMap["24h"];

    if (rangeBadge) rangeBadge.textContent = rangeText;
    if (cardSubtitle) {
        if (isServerScope) {
            cardSubtitle.textContent = isDaily
                ? t("overview.server_traffic_sub_daily", {}, "Daily physical NIC traffic across the entire server · SQLite WAL")
                : t("overview.server_traffic_sub", {}, "Hourly physical NIC traffic across the entire server · SQLite WAL");
        } else {
            cardSubtitle.textContent = isDaily
                ? t("overview.daily_traffic_sub_daily", {}, "Daily traffic accounting across all forwarded ports and kernel tunnels · SQLite WAL")
                : t("overview.daily_traffic_sub", {}, "Hourly traffic accounting across all forwarded ports and kernel tunnels · SQLite WAL");
        }
    }
    if (chartTitleRange) chartTitleRange.textContent = rangeText;
    if (chartTitlePrefix) {
        chartTitlePrefix.textContent = isDaily
            ? t("overview.chart_title_daily", {}, "Daily Bandwidth Distribution")
            : t("overview.chart_title_hourly", {}, "Hourly Bandwidth Distribution");
    }
    if (totalLabel) totalLabel.textContent = totalLabelMap[period] || totalLabelMap["24h"];
    if (peakLabel) {
        peakLabel.textContent = isDaily
            ? t("overview.peak_daily", {}, "Peak Daily Usage")
            : t("overview.peak_hourly", {}, "Peak Hourly Usage");
    }

    const totalBytes = summary ? (summary.total_bytes || 0) : 0;
    const scopeSubDefault = isServerScope
        ? t("overview.server_total_sub", {}, "All physical server NICs")
        : t("overview.traffic_total_sub", {}, "All active ports & tunnels");
    if (totalSub) {
        if (isDaily) {
            if (summary) {
                const days = (Array.isArray(rows) && rows.length > 0) ? rows.length : (period === "30d" ? 30 : 7);
                const avgBytes = Math.round(totalBytes / Math.max(1, days));
                totalSub.textContent = isServerScope
                    ? t("overview.daily_avg_server_sub", { avg: formatBytes(avgBytes) }, `Avg ${formatBytes(avgBytes)}/day · All physical server NICs`)
                    : t("overview.daily_avg_sub", { avg: formatBytes(avgBytes) }, `Avg ${formatBytes(avgBytes)}/day · All active ports & tunnels`);
            } else {
                totalSub.textContent = scopeSubDefault;
            }
        } else {
            totalSub.textContent = scopeSubDefault;
        }
    }

    const srvPill = document.getElementById("ovTrafficServerTotalPill");
    if (srvPill) {
        const sTot = (!isServerScope && summary && summary.server_summary)
            ? (Number(summary.server_summary.total_bytes) || 0)
            : 0;
        if (sTot > 0) {
            srvPill.style.display = "inline-flex";
            srvPill.textContent = t("overview.server_total_badge", { total: formatBytes(sTot) }, `Server: ${formatBytes(sTot)}`);
            srvPill.title = t("overview.server_total_sub", {}, "All physical server NICs");
        } else {
            srvPill.style.display = "none";
        }
    }

    if (summary) {
        const totalOverhead = summary.total_overhead_bytes || 0;
        const overheadPct = summary.overhead_pct || 0;
        const wireTotal = summary.wire_total_bytes || (totalBytes + totalOverhead);
        const ovhPill = document.getElementById("ovTrafficOverheadPill");
        if (ovhPill && totalOverhead > 0) {
            ovhPill.title = t("overview.overhead_tooltip", {
                ovh: formatBytes(totalOverhead),
                pct: overheadPct,
                wire: formatBytes(wireTotal)
            }, `Tunnel encapsulation overhead: +${formatBytes(totalOverhead)} (+${overheadPct}%) · Wire total: ${formatBytes(wireTotal)}`);
        }
    }

    if (Array.isArray(rows)) {
        if (rows.length > 0) {
            let maxRow = rows[0];
            rows.forEach(r => {
                if ((r.total_bytes || 0) > (maxRow.total_bytes || 0)) maxRow = r;
            });
            const pVal = maxRow.total_bytes || 0;
            const { shortLabel: pLabel } = formatTrafficBucket(maxRow, period);
            if (kpiPeak) kpiPeak.textContent = pVal > 0 ? `${formatBytes(pVal)}/${period === "24h" ? "h" : "d"}` : "0 B";
            if (kpiPeakTime) {
                kpiPeakTime.textContent = pVal > 0
                    ? t("overview.peak_window_at", { label: pLabel }, `Peak at ${pLabel}`)
                    : t("overview.no_peak_recorded", {}, "No peak usage recorded");
            }
        } else {
            if (kpiPeak) kpiPeak.textContent = "0 B";
            if (kpiPeakTime) kpiPeakTime.textContent = t("overview.no_data_recorded", {}, "No data recorded");
        }
    }

    if (ticks) {
        ticks.innerHTML = _buildOverviewDailyTicksHtml(rows, period);
    }

    syncOverviewDailyTableChrome(period);
}

export async function loadOverviewTrafficChart(period = currentOverviewPeriod, scope = currentOverviewScope) {
    if (typeof period !== "string" || (period !== "24h" && period !== "7d" && period !== "30d")) {
        period = VALID_OVERVIEW_PERIODS.includes(currentOverviewPeriod) ? currentOverviewPeriod : "24h";
    }
    if (typeof scope !== "string" || !VALID_OVERVIEW_SCOPES.includes(scope)) {
        scope = VALID_OVERVIEW_SCOPES.includes(currentOverviewScope) ? currentOverviewScope : "all";
    }
    const isSwitch = (period !== currentOverviewPeriod) || (scope !== currentOverviewScope);
    currentOverviewPeriod = period;
    currentOverviewScope = scope;
    _saveOverviewPeriod(period);
    _saveOverviewScope(scope);

    const reqSeq = ++overviewTrafficSeq;
    if (overviewTrafficController) {
        try { overviewTrafficController.abort(); } catch (_) { }
    }
    overviewTrafficController = typeof AbortController !== "undefined" ? new AbortController() : null;
    const fetchOpts = overviewTrafficController ? { signal: overviewTrafficController.signal } : {};

    const barsContainer = document.getElementById("ovTrafficBarsContainer");
    const scrollWrap = document.getElementById("ovTrafficScrollWrap");
    const kpiTotal = document.getElementById("ovTrafficCardTotal");
    const kpiRx = document.getElementById("ovTrafficCardRx");
    const kpiTx = document.getElementById("ovTrafficCardTx");
    const kpiPeak = document.getElementById("ovTrafficCardPeak");
    const kpiPeakTime = document.getElementById("ovTrafficCardPeakTime");
    const ovhPill = document.getElementById("ovTrafficOverheadPill");
    const srvPill = document.getElementById("ovTrafficServerTotalPill");
    const methodSection = document.getElementById("ovTrafficMethodSection");

    // Scope & Range tabs active state
    const btnScopeTunnels = document.getElementById("btnOvScopeTunnels");
    const btnScopeServer = document.getElementById("btnOvScopeServer");
    if (btnScopeTunnels) {
        btnScopeTunnels.classList.toggle("active", scope === "all");
        btnScopeTunnels.setAttribute("aria-selected", scope === "all" ? "true" : "false");
    }
    if (btnScopeServer) {
        btnScopeServer.classList.toggle("active", scope === "server");
        btnScopeServer.setAttribute("aria-selected", scope === "server" ? "true" : "false");
    }
    const btn24h = document.getElementById("btnOvTraffic24h");
    const btn7d = document.getElementById("btnOvTraffic7d");
    const btn30d = document.getElementById("btnOvTraffic30d");
    if (btn24h) btn24h.classList.toggle("active", period === "24h");
    if (btn7d) btn7d.classList.toggle("active", period === "7d");
    if (btn30d) btn30d.classList.toggle("active", period === "30d");
    if (scrollWrap) scrollWrap.classList.toggle("is-30d", period === "30d");

    if (isSwitch) {
        lastOverviewSummary = null;
        lastOverviewRows = null;
        if (kpiTotal) kpiTotal.textContent = "0 B";
        if (kpiRx) kpiRx.textContent = "↑ 0 B";
        if (kpiTx) kpiTx.textContent = "↓ 0 B";
        if (kpiPeak) kpiPeak.textContent = "0 B";
        if (kpiPeakTime) kpiPeakTime.textContent = "-";
        if (ovhPill) ovhPill.style.display = "none";
        if (srvPill) srvPill.style.display = "none";
        if (methodSection && scope === "server") methodSection.style.display = "none";
        renderOverviewDailyTable([], period);
    }

    updateOverviewTrafficChrome(period, isSwitch ? null : lastOverviewSummary, null);

    const trafficCard = document.getElementById("cardDailyTrafficAnalytics");
    if (trafficCard && barsContainer && (!barsContainer.querySelector(".traffic-bar-col") || isSwitch)) {
        trafficCard.classList.add("is-traffic-loading");
        trafficCard.classList.remove("is-traffic-ready");
    }

    try {
        const isDaily = period === "7d" || period === "30d";
        const alignParam = isDaily ? "&align_calendar=1" : "";
        const fillGapsParam = isDaily ? "&fill_gaps=1" : "";
        const eType = scope === "server" ? "server" : "all";
        const eId = scope === "server" ? "total" : "all";
        const [sumRes, tsRes] = await Promise.all([
            fetch(`${API_BASE}/traffic/summary?entity_type=${eType}&entity_id=${eId}&period=${encodeURIComponent(period)}${alignParam}`, fetchOpts),
            fetch(`${API_BASE}/traffic/timeseries?entity_type=${eType}&entity_id=${eId}&period=${encodeURIComponent(period)}${fillGapsParam}`, fetchOpts)
        ]);

        if (reqSeq !== overviewTrafficSeq) return;
        if (!sumRes.ok || !tsRes.ok) {
            throw new Error(`HTTP ${!sumRes.ok ? sumRes.status : tsRes.status}`);
        }

        const sumJson = await sumRes.json().catch(() => ({}));
        const tsJson = await tsRes.json().catch(() => ({}));
        if (reqSeq !== overviewTrafficSeq) return;

        const summary = (sumJson && sumJson.data) ? sumJson.data : (sumJson || {});
        const rows = (tsJson && Array.isArray(tsJson.data)) ? tsJson.data : (Array.isArray(tsJson) ? tsJson : []);
        lastOverviewSummary = summary;
        lastOverviewRows = rows;

        const totalRx = summary.total_rx_bytes !== undefined ? summary.total_rx_bytes : (summary.total_rx !== undefined ? summary.total_rx : (summary.rx_bytes || 0));
        const totalTx = summary.total_tx_bytes !== undefined ? summary.total_tx_bytes : (summary.total_tx !== undefined ? summary.total_tx : (summary.tx_bytes || 0));
        const totalBytes = summary.total_bytes || 0;
        const totalOverhead = summary.total_overhead_bytes || 0;
        const overheadPct = summary.overhead_pct || 0;

        if (kpiTotal) kpiTotal.textContent = formatBytes(totalBytes);
        if (kpiRx) kpiRx.textContent = `↑ ${formatBytes(totalRx)}`;
        if (kpiTx) kpiTx.textContent = `↓ ${formatBytes(totalTx)}`;

        if (ovhPill) {
            if (totalOverhead > 0) {
                ovhPill.style.display = "inline-flex";
                ovhPill.textContent = `⚡ +${formatBytes(totalOverhead)} (+${overheadPct}%)`;
            } else {
                ovhPill.style.display = "none";
            }
        }

        updateOverviewTrafficChrome(period, summary, rows);
        renderOverviewTrafficBars(rows, period);
        renderOverviewDailyTable(rows, period);
        renderOverviewMethods(summary);
    } catch (err) {
        if (err && err.name === "AbortError") return;
        if (reqSeq !== overviewTrafficSeq) return;
        console.warn("Error loading overview traffic:", err);
        lastOverviewSummary = null;
        lastOverviewRows = null;
        if (kpiTotal) kpiTotal.textContent = "0 B";
        if (kpiRx) kpiRx.textContent = "↑ 0 B";
        if (kpiTx) kpiTx.textContent = "↓ 0 B";
        if (ovhPill) ovhPill.style.display = "none";
        if (methodSection && scope === "server") methodSection.style.display = "none";
        updateOverviewTrafficChrome(period, null, []);
        renderOverviewDailyTable([], period);
        if (barsContainer) {
            barsContainer.innerHTML = `<div style="display:flex;align-items:center;justify-content:center;height:100%;width:100%;color:var(--text-muted);font-size:0.8rem;">Traffic data unavailable (${escapeHtml(err.message)})</div>`;
        }
    } finally {
        if (reqSeq === overviewTrafficSeq && trafficCard) {
            trafficCard.classList.remove("is-traffic-loading");
            trafficCard.classList.add("is-traffic-ready");
        }
    }
}

export function renderOverviewTrafficBars(rows, period) {
    const container = document.getElementById("ovTrafficBarsContainer");
    const scrollWrap = document.getElementById("ovTrafficScrollWrap");
    if (!container) return;

    container.classList.toggle("is-30d", period === "30d");
    if (scrollWrap) scrollWrap.classList.toggle("is-30d", period === "30d");

    if (!container._xfwdTouchBound) {
        container._xfwdTouchBound = true;
        container.addEventListener("click", (e) => {
            const col = e.target && e.target.closest ? e.target.closest(".traffic-bar-col") : null;
            if (!col) return;
            const wasActive = col.classList.contains("is-active");
            container.querySelectorAll(".traffic-bar-col.is-active").forEach(el => el.classList.remove("is-active"));
            if (!wasActive) col.classList.add("is-active");
        });
        document.addEventListener("click", (e) => {
            if (!container.contains(e.target)) {
                container.querySelectorAll(".traffic-bar-col.is-active").forEach(el => el.classList.remove("is-active"));
            }
        });
    }

    if (!rows || rows.length === 0) {
        container.innerHTML = `
            <div style="display:flex;align-items:center;justify-content:center;width:100%;height:100%;color:var(--text-muted);font-size:0.8rem;gap:8px;">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>
                <span>No traffic recorded during this period yet. Data automatically aggregates every ~30s.</span>
            </div>
        `;
        return;
    }

    const maxVal = Math.max(...rows.map(r => r.wire_total_bytes || ((r.total_bytes || 0) + (r.overhead_bytes || 0))), 1);
    const midVal = maxVal / 2;
    const hasAnyOverhead = rows.some(r => (r.overhead_bytes || 0) > 0);
    const ovLegendOvh = document.getElementById("ovTrafficOverheadLegend");
    if (ovLegendOvh) ovLegendOvh.style.display = hasAnyOverhead ? "inline-flex" : "none";

    const gridHtml = `
        <div class="ov-traffic-grid" aria-hidden="true">
            <div class="ov-grid-line line-peak"><span class="ov-grid-val">${maxVal > 1 ? formatBytes(maxVal) : "Peak"}</span></div>
            <div class="ov-grid-line line-mid"><span class="ov-grid-val">${maxVal > 1 ? formatBytes(midVal) : ""}</span></div>
            <div class="ov-grid-line line-zero"><span class="ov-grid-val">0 B</span></div>
        </div>
    `;

    const totalBars = rows.length;

    const barsHtml = rows.map((r, idx) => {
        const total = r.total_bytes || 0;
        const tx = r.tx_bytes || 0;
        const rx = r.rx_bytes || 0;
        const ovh = r.overhead_bytes || 0;
        const { wire, barTxPct, barRxPct, barOvhPct, txSharePct, rxSharePct, ovhRatio } = computeStackedBarSegments(tx, rx, ovh);

        const stackHeightPct = wire > 0 ? Math.min(100, Math.max(6, Math.round((wire / maxVal) * 100))) : 2;

        const { shortLabel: label, fullLabel: fullTime } = formatTrafficBucket(r, period);
        const isPeak = wire === maxVal && wire > 0;

        // Smart position alignment to keep tooltip cleanly within viewport bounds
        let posClass = "pos-center";
        if (idx < 3) posClass = "pos-left";
        else if (idx >= totalBars - 3) posClass = "pos-right";

        return `
            <div class="traffic-bar-col ${posClass}">
                <div class="traffic-tooltip">
                    <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; border-bottom:1px solid var(--line); padding-bottom:3px; margin-bottom:2px;">
                        <strong style="color:var(--text-primary); font-size:0.75rem;">${escapeHtml(fullTime)}</strong>
                        ${isPeak ? `<span style="font-size:0.6rem; font-weight:800; background:rgba(251,191,36,0.18); color:var(--accent-amber); border:1px solid rgba(251,191,36,0.4); padding:1px 4px; border-radius:4px;">${escapeHtml(t("overview.peak_badge", {}, "PEAK"))}</span>` : ""}
                    </div>
                    <div style="font-weight:700; color:var(--text-primary);">Total: <span style="color:var(--accent-cyan); font-weight:800;">${formatBytes(total)}</span></div>
                    <div style="display:flex; flex-direction:column; gap:2px; font-size:0.68rem; margin-top:2px;">
                        <span style="color:var(--accent-cyan); display:inline-flex; align-items:center; gap:4px;"><span style="width:6px;height:6px;border-radius:1px;background:var(--accent-cyan);display:inline-block;"></span>↑ RX: <b>${formatBytes(rx)}</b> (${rxSharePct}%)</span>
                        <span style="color:var(--accent-mint); display:inline-flex; align-items:center; gap:4px;"><span style="width:6px;height:6px;border-radius:1px;background:var(--accent-mint);display:inline-block;"></span>↓ TX: <b>${formatBytes(tx)}</b> (${txSharePct}%)</span>
                        ${ovh > 0 ? `<span style="color:var(--accent-amber); display:inline-flex; align-items:center; gap:4px;"><span style="width:6px;height:6px;border-radius:1px;background:var(--accent-amber);display:inline-block;"></span>⚡ ${escapeHtml(t("traffic_modal.overhead_short", {}, "Overhead"))}: <b>+${formatBytes(ovh)}</b> (+${ovhRatio}%)</span>` : ""}
                        ${ovh > 0 ? `<span style="color:var(--text-secondary); font-size:0.65rem; border-top:1px dashed var(--line); padding-top:2px; margin-top:1px;">${escapeHtml(t("traffic_modal.wire_total", { wire: formatBytes(wire) }, `Wire Total: ${formatBytes(wire)}`))}</span>` : ""}
                    </div>
                </div>
                <div class="traffic-bar-stack" style="height:${stackHeightPct}%;">
                    <div class="traffic-bar-segment segment-tx" style="height:${barTxPct}%;"></div>
                    <div class="traffic-bar-segment segment-rx" style="height:${barRxPct}%;"></div>
                    ${ovh > 0 ? `<div class="traffic-bar-segment segment-overhead" style="height:${barOvhPct}%;"></div>` : ""}
                </div>
                <span class="traffic-bar-label">${escapeHtml(label)}</span>
            </div>
        `;
    }).join("");

    container.innerHTML = gridHtml + barsHtml;
}

export function renderOverviewDailyTable(rows, period) {
    const tbody = document.getElementById("ovTrafficDailyTableBody");
    if (!tbody) return;

    if (period !== "7d" && period !== "30d") {
        tbody.innerHTML = "";
        return;
    }

    if (!rows || rows.length === 0) {
        tbody.innerHTML = `<tr><td colspan="5" class="text-center py-4 text-muted">${escapeHtml(t("overview.no_data_recorded", {}, "No data recorded"))}</td></tr>`;
        return;
    }

    const totalSum = rows.reduce((acc, r) => acc + (r.total_bytes || 0), 0) || 1;
    const maxTotal = Math.max(...rows.map(r => r.total_bytes || 0), 0);
    const reversed = rows.slice().reverse();
    const todayDateStr = formatPanelDate(Date.now());
    const todayText = t("overview.today_badge", {}, "Today");
    const peakText = t("overview.peak_badge", {}, "PEAK");

    tbody.innerHTML = reversed.map((r) => {
        const total = r.total_bytes || 0;
        const tx = r.tx_bytes || 0;
        const rx = r.rx_bytes || 0;
        const ovh = r.overhead_bytes || 0;
        const ovhPct = total > 0 ? ((ovh / total) * 100).toFixed(1) : "0.0";
        const wire = r.wire_total_bytes || (total + ovh);
        const sharePct = totalSum > 0 && total > 0 ? Math.min(100, Math.round((total / totalSum) * 100)) : 0;
        const { fullLabel: dateLabel } = formatTrafficBucket(r, period);
        const isToday = dateLabel === todayDateStr;
        const isPeak = maxTotal > 0 && total === maxTotal;
        const isZero = total === 0 && ovh === 0;
        const ovhTip = t("overview.overhead_tooltip", {
            ovh: formatBytes(ovh),
            pct: ovhPct,
            wire: formatBytes(wire)
        }, `Tunnel encapsulation overhead: +${formatBytes(ovh)} (+${ovhPct}%) · Wire total: ${formatBytes(wire)}`);

        return `
            <tr class="${isZero ? "ov-daily-row-zero" : ""}">
                <td>
                    <span class="ov-daily-date-cell">
                        <span class="ltr-mono" style="color:var(--text-primary); font-weight:600;">${escapeHtml(dateLabel)}</span>
                        ${isToday ? `<span class="ov-daily-badge-today">${escapeHtml(todayText)}</span>` : ""}
                        ${isPeak ? `<span class="ov-daily-badge-peak">${escapeHtml(peakText)}</span>` : ""}
                    </span>
                </td>
                <td><span class="text-cyan font-mono ltr-mono">↑ ${formatBytes(rx)}</span></td>
                <td><span class="text-mint font-mono ltr-mono">↓ ${formatBytes(tx)}</span></td>
                <td>
                    <span class="text-violet font-mono ltr-mono" style="font-weight:700;">${formatBytes(total)}</span>
                    ${ovh > 0 ? `<span class="table-overhead-pill ltr-mono" title="${escapeHtml(ovhTip)}">⚡ +${formatBytes(ovh)} (+${ovhPct}%)</span>` : ""}
                </td>
                <td>
                    <div class="ov-daily-share-cell">
                        <div class="ov-daily-share-track">
                            <div class="ov-daily-share-fill" style="width:${sharePct}%;"></div>
                        </div>
                        <span class="ov-daily-share-pct ltr-mono">${sharePct}%</span>
                    </div>
                </td>
            </tr>
        `;
    }).join("");
}

export function renderOverviewMethods(summary) {
    const section = document.getElementById("ovTrafficMethodSection");
    const track = document.getElementById("ovMethodTrack");
    const legend = document.getElementById("ovMethodLegend");
    if (!section || !track || !legend) return;

    const items = summary && summary.type_breakdown ? summary.type_breakdown : [];
    if (!items || items.length === 0) {
        section.style.display = "none";
        return;
    }

    section.style.display = "block";
    const colors = [
        "var(--accent-mint)",
        "var(--accent-cyan)",
        "var(--accent-violet)",
        "var(--accent-amber)"
    ];

    track.innerHTML = items.map((it, idx) => {
        const color = colors[idx % colors.length];
        const pct = Math.min(100, Math.max(0, it.percentage || 0));
        return `<div style="width:${pct}%; height:100%; background:${color};" title="${escapeHtml(it.label)}: ${pct}% (${formatBytes(it.total_bytes || 0)})"></div>`;
    }).join("");

    legend.innerHTML = items.map((it, idx) => {
        const color = colors[idx % colors.length];
        const pct = it.percentage || 0;
        return `
            <span style="display:inline-flex; align-items:center; gap:6px;">
                <span style="width:8px; height:8px; border-radius:2px; background:${color};"></span>
                <span style="color:var(--text-secondary); font-weight:600;">${escapeHtml(it.label)}:</span>
                <span class="font-mono text-cyan" style="font-weight:700;">${formatBytes(it.total_bytes || 0)}</span>
                <span style="color:var(--text-muted); font-size:0.7rem;">(${pct}%)</span>
            </span>
        `;
    }).join("");
}
