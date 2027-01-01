// ============================================================================
// XForwarder Web UI - Host Telemetry & Topology Renderer (Native ES Module)
// ============================================================================

import { API_BASE } from "./api.js";
import { formatBytes, formatTrafficMB, formatEngineVersion, formatLoss50Badge, formatTunnelLossBadge, escapeHtml, showToast, getRuleId, copyText, compareNatural } from "./utils.js";
import { lastTrafficData, lastLatestLoss, setLastLatestLoss, lastRuntime, currentRules, lastNetwork, setLastNetwork } from "./state.js";
import { t } from "./i18n.js";
import { addLogEntry } from "./logs.js";
import { switchSection } from "./navigation.js";
import { setRulesSearch } from "./rules.js";

const _pendingTunnelTests = new Set();
const _recentTunnelTestResults = new Map();
const _RECENT_TEST_TTL_MS = 25000;

export let _trafficModeRate = true;
export let _socketsModeDsrSync = false;
if (typeof window !== "undefined") {
    window._trafficModeRate = true;
    window._socketsModeDsrSync = false;
}
export let lastSystemStats = null;

export function renderSystemStats(sys) {
    if (!sys) return;
    lastSystemStats = sys;

    const cpuText = document.getElementById("cpuText");
    const ramText = document.getElementById("ramText");
    const ramPill = document.getElementById("ramPill");
    const loadText = document.getElementById("loadText");
    const loadPill = document.getElementById("loadPill");
    const trafficText = document.getElementById("trafficText");
    const trafficPill = document.getElementById("trafficPill");
    const connsText = document.getElementById("connsText");
    const connsPill = document.getElementById("connsPill");
    const ovTrafficText = document.getElementById("ovTrafficText");

    // 1. CPU Usage & Hardware Specs Tooltip
    if (sys.cpu_percent !== undefined) {
        const cpuPct = Number(sys.cpu_percent) || 0;
        const cores = Number(sys.cpu_count) || 0;
        const mhz = Number(sys.cpu_mhz) || 0;
        const ghzStr = mhz > 0 ? `${(mhz / 1000).toFixed(2)} GHz` : "";
        const coreStr = cores > 0 ? `${cores} ${cores === 1 ? "Core" : "Cores"}` : "";
        const specSummary = [coreStr, ghzStr].filter(Boolean).join(" · ");
        const cpuModelStr = sys.cpu_model ? String(sys.cpu_model) : "";
        const fullCpuTip = [
            cores > 0 ? `CPU Cores: ${cores} vCPU` : "",
            ghzStr ? `Clock: ${ghzStr} (${mhz} MHz)` : "",
            cpuModelStr ? `Model: ${cpuModelStr}` : ""
        ].filter(Boolean).join(" | ") || "Server CPU Load & System Load Average";

        if (cpuText) cpuText.textContent = `CPU: ${cpuPct}%`;
        const ovCpuText = document.getElementById("ovCpuText");
        const ovCpuBar = document.getElementById("ovCpuBar");
        const ovCpuInfoTip = document.getElementById("ovCpuInfoTip");
        const cpuPill = document.getElementById("cpuPill");
        if (ovCpuText) ovCpuText.innerText = specSummary || "Processor Load";
        if (ovCpuInfoTip) {
            ovCpuInfoTip.setAttribute("data-tip", fullCpuTip);
            ovCpuInfoTip.title = fullCpuTip;
        }
        if (cpuPill) cpuPill.title = fullCpuTip;
        if (ovCpuBar) ovCpuBar.style.width = `${Math.min(100, Math.max(0, cpuPct))}%`;

        // Graphical Circular SVG Ring & Badge
        const ovCpuRing = document.getElementById("ovCpuRing");
        if (ovCpuRing) {
            // Circumference of r=18 is ~113.1
            const offset = 113.1 * (1 - Math.min(100, Math.max(0, cpuPct)) / 100);
            ovCpuRing.style.strokeDashoffset = offset;
            if (cpuPct > 80) {
                ovCpuRing.style.stroke = "var(--accent-rose)";
            } else if (cpuPct > 55) {
                ovCpuRing.style.stroke = "var(--accent-amber)";
            } else {
                ovCpuRing.style.stroke = "var(--accent-cyan)";
            }
        }
        const ovCpuVal = document.getElementById("ovCpuVal");
        if (ovCpuVal) ovCpuVal.innerText = `${cpuPct}%`;

        const ovCpuBadge = document.getElementById("ovCpuBadge");
        if (ovCpuBadge) {
            if (cpuPct > 80) {
                ovCpuBadge.innerText = "Heavy";
                ovCpuBadge.className = "telemetry-badge text-rose";
            } else if (cpuPct > 55) {
                ovCpuBadge.innerText = "Elevated";
                ovCpuBadge.className = "telemetry-badge text-amber";
            } else {
                ovCpuBadge.innerText = "Normal";
                ovCpuBadge.className = "telemetry-badge text-cyan";
            }
        }
    }

    // 2. RAM Usage
    if (sys.ram_total_mb > 0) {
        const used = Number(sys.ram_used_mb) || 0;
        const total = Number(sys.ram_total_mb) || 0;
        const usedGb = used < 1024 ? (used / 1024).toFixed(2) : (used / 1024).toFixed(1);
        const totalGb = (total / 1024).toFixed(1);
        const pct = Number(sys.ram_percent) || 0;
        if (ramText) ramText.innerHTML = `<span class="ram-full">RAM: ${pct}%</span><span class="ram-short">${pct}%</span>`;
        if (ramPill) ramPill.title = `Memory Usage: ${usedGb} GB / ${totalGb} GB (${pct}%)`;

        const ovRamText = document.getElementById("ovRamText");
        const ovRamBar = document.getElementById("ovRamBar");
        if (ovRamText) ovRamText.innerText = `${usedGb} / ${totalGb} GB (${pct}%)`;
        if (ovRamBar) {
            ovRamBar.style.width = `${Math.min(100, Math.max(0, pct))}%`;
            if (pct > 85) {
                ovRamBar.style.background = "var(--accent-rose)";
            } else if (pct > 70) {
                ovRamBar.style.background = "var(--accent-amber)";
            } else {
                ovRamBar.style.background = "var(--accent-emerald)";
            }
        }

        const ovRamPctChip = document.getElementById("ovRamPctChip");
        if (ovRamPctChip) ovRamPctChip.innerText = `${pct}%`;

        const ovRamBadge = document.getElementById("ovRamBadge");
        if (ovRamBadge) {
            if (pct > 85) {
                ovRamBadge.innerText = "Critical";
                ovRamBadge.className = "telemetry-badge text-rose";
            } else if (pct > 70) {
                ovRamBadge.innerText = "Elevated";
                ovRamBadge.className = "telemetry-badge text-amber";
            } else {
                ovRamBadge.innerText = "Optimal";
                ovRamBadge.className = "telemetry-badge text-emerald";
            }
        }
    }

    // 2b. Disk Usage (inside Memory card)
    const ovDiskLabel = document.getElementById("ovDiskLabel");
    const ovDiskText = document.getElementById("ovDiskText");
    const ovDiskBar = document.getElementById("ovDiskBar");
    if (sys.disk_total_gb > 0) {
        const dUsed = Number(sys.disk_used_gb) || 0;
        const dTotal = Number(sys.disk_total_gb) || 0;
        const dPct = Number(sys.disk_percent) || 0;
        if (ovDiskLabel) ovDiskLabel.textContent = `Disk: ${dPct}%`;
        if (ovDiskText) ovDiskText.textContent = `${dUsed} / ${dTotal} GB`;
        if (ovDiskBar) {
            ovDiskBar.style.width = `${Math.min(100, Math.max(0, dPct))}%`;
            if (dPct > 90) {
                ovDiskBar.style.background = "var(--accent-rose)";
            } else if (dPct > 75) {
                ovDiskBar.style.background = "var(--accent-amber)";
            } else {
                ovDiskBar.style.background = "var(--accent-2)";
            }
        }
    }

    // 3. System Load Average
    if (loadText) {
        const l1 = sys.load_str || (sys.load_1 !== undefined ? Number(sys.load_1).toFixed(2) : "--");
        loadText.textContent = `Load: ${l1}`;
        if (loadPill) {
            const l5 = sys.load_5 !== undefined ? Number(sys.load_5).toFixed(2) : "--";
            const l15 = sys.load_15 !== undefined ? Number(sys.load_15).toFixed(2) : "--";
            loadPill.title = `System Load Average: ${l1} (1m), ${l5} (5m), ${l15} (15m)`;
        }
        const ovLoadText = document.getElementById("ovLoadText");
        if (ovLoadText) {
            const l5 = sys.load_5 !== undefined ? Number(sys.load_5).toFixed(2) : "--";
            const l15 = sys.load_15 !== undefined ? Number(sys.load_15).toFixed(2) : "--";
            ovLoadText.textContent = `1m: ${l1} · 5m: ${l5} · 15m: ${l15}`;
        }

        // Graphical 3-tier visual load bars & Load chip severity (neutral unless load > cores)
        const val1 = Number(sys.load_1) || 0;
        const val5 = Number(sys.load_5) || 0;
        const val15 = Number(sys.load_15) || 0;
        const coreCount = Math.max(1, Number(sys.cpu_count) || 1);
        if (loadPill) {
            if (val1 > coreCount * 1.5) {
                loadPill.className = "telemetry-load-chip is-critical";
            } else if (val1 > coreCount) {
                loadPill.className = "telemetry-load-chip is-warn";
            } else {
                loadPill.className = "telemetry-load-chip";
            }
        }
        const ovUptimeText = document.getElementById("ovUptimeText");
        if (ovUptimeText) {
            const upSec = Number(sys.uptime_seconds);
            if (Number.isFinite(upSec) && upSec > 0) {
                const days = Math.floor(upSec / 86400);
                const hours = Math.floor((upSec % 86400) / 3600);
                const mins = Math.floor((upSec % 3600) / 60);
                let upLabel = `${mins}m`;
                if (days > 0) {
                    upLabel = `${days}d ${hours}h`;
                } else if (hours > 0) {
                    upLabel = `${hours}h ${mins}m`;
                }
                ovUptimeText.textContent = `Up: ${upLabel}`;
                ovUptimeText.title = `Server Uptime: ${days}d ${hours}h ${mins}m`;
            } else {
                ovUptimeText.textContent = "Up: --";
            }
        }
        const b1 = document.getElementById("ovLoadBar1m");
        const b5 = document.getElementById("ovLoadBar5m");
        const b15 = document.getElementById("ovLoadBar15m");
        if (b1) b1.style.height = `${Math.min(100, Math.max(8, Math.round(val1 * 35)))}%`;
        if (b5) b5.style.height = `${Math.min(100, Math.max(8, Math.round(val5 * 35)))}%`;
        if (b15) b15.style.height = `${Math.min(100, Math.max(8, Math.round(val15 * 35)))}%`;

        const ovLoadBadge = document.getElementById("ovLoadBadge");
        if (ovLoadBadge) {
            if (val1 > 3.0) {
                ovLoadBadge.innerText = "Heavy";
                ovLoadBadge.className = "telemetry-badge text-rose";
            } else if (val1 > 1.5) {
                ovLoadBadge.innerText = "Elevated";
                ovLoadBadge.className = "telemetry-badge text-amber";
            } else {
                ovLoadBadge.innerText = "Balanced";
                ovLoadBadge.className = "telemetry-badge text-emerald";
            }
        }
    }

    // 4. Live Network Bandwidth (strictly download/upload speed per second in MB/s by default)
    if (trafficText) {
        function formatTrafficMB(rawMb) {
            if (rawMb === undefined || rawMb === null || isNaN(rawMb)) return "0.00";
            const num = Number(rawMb);
            if (num < 10) return num.toFixed(2);
            if (num < 100) return num.toFixed(1);
            return Math.round(num).toLocaleString();
        }

        const rawRateRx = sys.net_rx_rate_mb !== undefined ? sys.net_rx_rate_mb : (sys.net_rx_rate_kb ? sys.net_rx_rate_kb / 1024 : 0);
        const rawRateTx = sys.net_tx_rate_mb !== undefined ? sys.net_tx_rate_mb : (sys.net_tx_rate_kb ? sys.net_tx_rate_kb / 1024 : 0);
        const rRx = formatTrafficMB(rawRateRx);
        const rTx = formatTrafficMB(rawRateTx);
        const rxMb = formatTrafficMB(sys.net_rx_mb);
        const txMb = formatTrafficMB(sys.net_tx_mb);
        const rxCompact = formatBytes((Number(sys.net_rx_mb) || 0) * 1048576);
        const txCompact = formatBytes((Number(sys.net_tx_mb) || 0) * 1048576);

        if (_trafficModeRate) {
            trafficText.textContent = `↓ ${rRx} MB/s · ↑ ${rTx} MB/s`;
        } else {
            trafficText.textContent = `↓ ${rxCompact} · ↑ ${txCompact}`;
        }

        if (ovTrafficText) {
            ovTrafficText.textContent = _trafficModeRate
                ? `↓ ${rRx} MB/s · ↑ ${rTx} MB/s`
                : `↓ ${rxCompact} · ↑ ${txCompact}`;
        }

        // Graphical Network Speed Visual Bars
        const netRxFill = document.getElementById("ovNetRxFill");
        const netTxFill = document.getElementById("ovNetTxFill");
        const netRxSpeed = document.getElementById("ovNetRxSpeed");
        const netTxSpeed = document.getElementById("ovNetTxSpeed");
        if (netRxFill) netRxFill.style.width = `${Math.min(100, Math.max(4, Math.round((Number(rawRateRx) / 25) * 100)))}%`;
        if (netTxFill) netTxFill.style.width = `${Math.min(100, Math.max(4, Math.round((Number(rawRateTx) / 25) * 100)))}%`;
        if (netRxSpeed) netRxSpeed.textContent = _trafficModeRate ? `${rRx} MB/s` : rxCompact;
        if (netTxSpeed) netTxSpeed.textContent = _trafficModeRate ? `${rTx} MB/s` : txCompact;

        const ovTrafficRateBadge = document.getElementById("ovTrafficRateBadge");
        if (ovTrafficRateBadge) {
            ovTrafficRateBadge.textContent = _trafficModeRate ? "Live MB/s" : "Total Data";
        }

        // Secondary live / total tunnel aggregate readout inside Server Bandwidth card
        const rawTunRateRx = Number(sys.tunnel_rx_rate_mb) || 0;
        const rawTunRateTx = Number(sys.tunnel_tx_rate_mb) || 0;
        const rawTunRxMb = Number(sys.tunnel_rx_mb) || 0;
        const rawTunTxMb = Number(sys.tunnel_tx_mb) || 0;
        const hasTunnelTraffic = rawTunRxMb > 0 || rawTunTxMb > 0 || rawTunRateRx > 0 || rawTunRateTx > 0;
        const ovTunnelLiveSub = document.getElementById("ovTunnelLiveSub");
        const ovTunnelLiveVal = document.getElementById("ovTunnelLiveVal");
        if (ovTunnelLiveSub && ovTunnelLiveVal) {
            if (hasTunnelTraffic) {
                ovTunnelLiveSub.style.display = "inline-flex";
                ovTunnelLiveVal.textContent = _trafficModeRate
                    ? `↓ ${formatTrafficMB(rawTunRateRx)} · ↑ ${formatTrafficMB(rawTunRateTx)} MB/s`
                    : `↓ ${formatBytes(rawTunRxMb * 1048576)} · ↑ ${formatBytes(rawTunTxMb * 1048576)}`;
            } else {
                ovTunnelLiveSub.style.display = "none";
            }
        }

        // Mirror live total server NIC rate inside Network Topology header
        const ovServerLivePill = document.getElementById("ovServerLivePill");
        if (ovServerLivePill) {
            ovServerLivePill.style.display = "inline-flex";
            const srvLabel = t("overview.server_live_prefix", {}, "Server");
            ovServerLivePill.textContent = `${srvLabel}: ↓ ${rRx} · ↑ ${rTx} MB/s`;
            ovServerLivePill.title = `${t("overview.live_server_total", {}, "Server Bandwidth")} — ↓ ${rRx} MB/s · ↑ ${rTx} MB/s | ${t("overview.tunnels_live_prefix", {}, "Tunnels:")} ↓ ${formatTrafficMB(rawTunRateRx)} · ↑ ${formatTrafficMB(rawTunRateTx)} MB/s`;
        }

        if (trafficPill) {
            const scopeNote = sys.net_traffic_scope === "virtual_fallback" ? " [virtual fallback]" : " [physical NIC]";
            const modeTip = _trafficModeRate ? "Mode: Live Speed (Click to view Total MB)" : "Mode: Total MB (Click to view Live MB/s)";
            const tunTip = hasTunnelTraffic
                ? ` | Tunnels: ↓ ${formatTrafficMB(rawTunRateRx)} MB/s, ↑ ${formatTrafficMB(rawTunRateTx)} MB/s`
                : "";
            trafficPill.title = `Total Server${scopeNote}: ↓ ${rRx} MB/s, ↑ ${rTx} MB/s | Cumulative: ↓ ${rxMb} MB, ↑ ${txMb} MB${tunTip} (${modeTip})`;
            if (!trafficPill._hasToggle) {
                trafficPill._hasToggle = true;
                trafficPill.style.cursor = "pointer";
                trafficPill.addEventListener("click", () => {
                    _trafficModeRate = !_trafficModeRate;
                    if (typeof window !== "undefined") window._trafficModeRate = _trafficModeRate;
                    if (lastSystemStats) renderSystemStats(lastSystemStats);
                });
            }
        }
    }

    // 5. Active Sockets (TCP & UDP) + Click Toggle for DSR Conntrack Sync
    if (connsText) {
        const tcpVal = sys.tcp_connections !== undefined ? sys.tcp_connections : (sys.established_conns_tcp !== undefined ? sys.established_conns_tcp : "--");
        const udpVal = sys.udp_connections !== undefined ? sys.udp_connections : (sys.active_conns_udp !== undefined ? sys.active_conns_udp : "--");
        const tcp = typeof tcpVal === "number" ? tcpVal.toLocaleString() : tcpVal;
        const udp = typeof udpVal === "number" ? udpVal.toLocaleString() : udpVal;
        const dsrSync = (sys.dsr_ct_sync && typeof sys.dsr_ct_sync === "object") ? sys.dsr_ct_sync : {};
        const dsrActive = Boolean(dsrSync.active);
        const trackedNum = Number(dsrSync.tracked_synack) || 0;
        const rstNum = Number(dsrSync.synced_on_rst) || 0;
        const finNum = Number(dsrSync.synced_on_fin) || 0;
        const idleNum = Number(dsrSync.synced_on_idle) || 0;
        const activeSlotsNum = Number(dsrSync.active_slots) || 0;
        const droppedFullNum = Number(dsrSync.dropped_full) || 0;
        const rxDropsNum = Number(dsrSync.rx_drops) || 0;
        const txErrNum = Number(dsrSync.tx_err) || 0;
        const idleSecNum = Number(dsrSync.idle_sec) || 180;

        const defaultView = document.getElementById("ovSocketsDefaultView");
        const dsrView = document.getElementById("ovSocketsDsrView");
        const ovConnsBadge = document.getElementById("ovConnsBadge");
        const ovConnsText = document.getElementById("ovConnsText");
        if (ovConnsText) {
            ovConnsText.textContent = `${tcp} TCP · ${udp} UDP`;
        }

        // Graphical Socket Ratio Split
        const tcpNum = Number(tcpVal) || 0;
        const udpNum = Number(udpVal) || 0;
        const totalConns = tcpNum + udpNum;
        const tcpSeg = document.getElementById("ovSocketTcpSeg");
        const udpSeg = document.getElementById("ovSocketUdpSeg");
        const ovTcpCount = document.getElementById("ovTcpCount");
        const ovUdpCount = document.getElementById("ovUdpCount");
        if (tcpSeg && udpSeg) {
            const tcpPct = totalConns > 0 ? Math.round((tcpNum / totalConns) * 100) : 50;
            const udpPct = 100 - tcpPct;
            tcpSeg.style.width = `${tcpPct}%`;
            udpSeg.style.width = `${udpPct}%`;
        }
        if (ovTcpCount) ovTcpCount.innerText = tcp;
        if (ovUdpCount) ovUdpCount.innerText = udp;

        if (_socketsModeDsrSync) {
            if (defaultView) defaultView.style.display = "none";
            if (dsrView) dsrView.style.display = "";
            connsText.textContent = `${activeSlotsNum.toLocaleString()} slots · tx_err: ${txErrNum.toLocaleString()}`;
            if (ovConnsBadge) {
                ovConnsBadge.textContent = dsrActive
                    ? t("overview.dsr_sync_badge_on", {}, "DSR Active")
                    : t("overview.dsr_sync_badge_off", {}, "DSR Off");
                ovConnsBadge.className = `telemetry-badge ${dsrActive ? "text-emerald" : "text-muted"}`;
            }
            const setNumEl = (id, val) => {
                const el = document.getElementById(id);
                if (el) el.textContent = val.toLocaleString();
            };
            setNumEl("ovDsrTracked", trackedNum);
            setNumEl("ovDsrRst", rstNum);
            setNumEl("ovDsrFin", finNum);
            setNumEl("ovDsrIdle", idleNum);
            const setTip = (id, msg) => {
                const el = document.getElementById(id);
                if (el) el.title = msg;
            };
            setTip("ovDsrTrackedItem", t("overview.dsr_tip_tracked", {}, "tracked_synack: New DSR sessions registered"));
            setTip("ovDsrRstItem", t("overview.dsr_tip_rst", {}, "synced_on_rst: Closed immediately on client RST"));
            setTip("ovDsrFinItem", t("overview.dsr_tip_fin", {}, "synced_on_fin: Closed after client FIN"));
            setTip("ovDsrIdleItem", t("overview.dsr_tip_idle", { idle: idleSecNum }, `synced_on_idle: Swept after ${idleSecNum}s silence`));

            const ovDsrSubText = document.getElementById("ovDsrSubText");
            if (ovDsrSubText) {
                ovDsrSubText.textContent = dsrActive
                    ? t("overview.dsr_sub_active", { idle: idleSecNum }, `Idle sweep ${idleSecNum}s · Click for sockets`)
                    : t("overview.dsr_sub_inactive", {}, "DSR Conntrack Sync off · Enable in Security");
            }
        } else {
            if (defaultView) defaultView.style.display = "";
            if (dsrView) dsrView.style.display = "none";
            connsText.textContent = `${tcp} TCP · ${udp} UDP`;
            if (ovConnsBadge) {
                ovConnsBadge.textContent = dsrActive ? "Online · DSR" : "Online";
                ovConnsBadge.className = "telemetry-badge text-violet";
            }
        }

        if (connsPill) {
            connsPill.title = _socketsModeDsrSync
                ? `tracked_synack=${trackedNum} | synced_on_rst=${rstNum} | synced_on_fin=${finNum} | synced_on_idle=${idleNum} | active_slots=${activeSlotsNum} | dropped_full=${droppedFullNum} | rx_drops=${rxDropsNum} | tx_err=${txErrNum} (idle=${idleSecNum}s)`
                : `Active Sockets: ${tcp} TCP connections, ${udp} UDP connections (Click card to view DSR Conntrack Sync stats)`;
            if (!connsPill._hasToggle) {
                connsPill._hasToggle = true;
                connsPill.style.cursor = "pointer";
                connsPill.addEventListener("click", () => {
                    _socketsModeDsrSync = !_socketsModeDsrSync;
                    if (typeof window !== "undefined") window._socketsModeDsrSync = _socketsModeDsrSync;
                    if (lastSystemStats) renderSystemStats(lastSystemStats);
                });
            }
        }
    }
}

export function renderServicesStatus(services) {
    if (!services) return;

    const nft = services.nftables || {};
    const ha = services.haproxy || {};
    const ngx = services.nginx || {};

    // 1. Relay Engines status pills
    const dotNft = document.getElementById("svcDotNft");
    const valNft = document.getElementById("svcValNft");
    if (dotNft && valNft) {
        if (!nft.installed) {
            dotNft.className = "svc-pill-dot dot-rose";
            valNft.textContent = t("status.not_installed", {}, "Not Installed");
            valNft.className = "svc-pill-val text-rose";
            valNft.title = "";
        } else if (nft.active) {
            dotNft.className = "svc-pill-dot dot-emerald";
            const nftVerShort = formatEngineVersion(nft.version);
            const verStr = nftVerShort ? ` (${nftVerShort})` : "";
            valNft.textContent = nft.table_active ? `${t("status.active_synced", {}, "Active & Synced")}${verStr}` : `${t("status.active", {}, "Active")}${verStr}`;
            valNft.className = "svc-pill-val";
            valNft.title = nft.version || "";
        } else {
            dotNft.className = "svc-pill-dot dot-amber";
            valNft.textContent = t("status.inactive", {}, "Inactive");
            valNft.className = "svc-pill-val text-muted";
            valNft.title = "";
        }
    }

    const dotHa = document.getElementById("svcDotHaproxy");
    const valHa = document.getElementById("svcValHaproxy");
    if (dotHa && valHa) {
        const haVerShort = formatEngineVersion(ha.version);
        if (!ha.installed) {
            dotHa.className = "svc-pill-dot dot-rose";
            valHa.textContent = t("status.not_installed", {}, "Not Installed");
            valHa.className = "svc-pill-val text-rose";
            valHa.title = "";
        } else if (ha.active) {
            dotHa.className = "svc-pill-dot dot-emerald";
            valHa.textContent = haVerShort ? `${t("status.running", {}, "Running")} (${haVerShort})` : t("status.running", {}, "Running");
            valHa.className = "svc-pill-val";
            valHa.title = ha.version || "";
        } else {
            dotHa.className = "svc-pill-dot dot-amber";
            valHa.textContent = haVerShort ? `${t("status.standby", {}, "Standby")} (${haVerShort})` : t("status.standby", {}, "Standby");
            valHa.className = "svc-pill-val text-muted";
            valHa.title = ha.version || "";
        }
    }

    const dotNgx = document.getElementById("svcDotNginx");
    const valNgx = document.getElementById("svcValNginx");
    if (dotNgx && valNgx) {
        const ngxVerShort = formatEngineVersion(ngx.version);
        if (!ngx.installed) {
            dotNgx.className = "svc-pill-dot dot-rose";
            valNgx.textContent = t("status.not_installed", {}, "Not Installed");
            valNgx.className = "svc-pill-val text-rose";
            valNgx.title = "";
        } else if (ngx.active) {
            dotNgx.className = "svc-pill-dot dot-emerald";
            valNgx.textContent = ngxVerShort ? `${t("status.running", {}, "Running")} (${ngxVerShort})` : t("status.running", {}, "Running");
            valNgx.className = "svc-pill-val";
            valNgx.title = ngx.version || "";
        } else {
            dotNgx.className = "svc-pill-dot dot-amber";
            valNgx.textContent = ngxVerShort ? `${t("status.standby", {}, "Standby")} (${ngxVerShort})` : t("status.standby", {}, "Standby");
            valNgx.className = "svc-pill-val text-muted";
            valNgx.title = ngx.version || "";
        }
    }

    // 2. Missing Services Warning Banner
    const warningBanner = document.getElementById("servicesWarningBanner");
    const warningText = document.getElementById("servicesWarningText");
    const missing = [];
    if (!nft.installed) missing.push("NFTables");
    if (!ha.installed) missing.push("HAProxy");
    if (!ngx.installed) missing.push("Nginx");

    if (warningBanner && warningText) {
        if (missing.length > 0 && !sessionStorage.getItem("xfwd_dismiss_services_warning")) {
            warningText.innerText = `The following core packages are missing on this server: ${missing.join(", ")}. Run 'xfwd' in your server terminal or reinstall to auto-configure them.`;
            warningBanner.style.display = "flex";
        } else {
            warningBanner.style.display = "none";
        }

        const btnDismissServicesWarning = document.getElementById("btnDismissServicesWarning");
        if (btnDismissServicesWarning && !btnDismissServicesWarning._xfwdBound) {
            btnDismissServicesWarning._xfwdBound = true;
            btnDismissServicesWarning.addEventListener("click", () => {
                sessionStorage.setItem("xfwd_dismiss_services_warning", "1");
                warningBanner.style.display = "none";
            });
        }
    }

    // 3. Top Relay Active Badge in 2-column header
    const topRelayBadge = document.getElementById("topRelayActiveBadge");
    if (topRelayBadge) {
        if (missing.length > 0) {
            topRelayBadge.className = "stat-badge badge-warn";
            topRelayBadge.textContent = `${3 - missing.length}/3 ${t("status.active", {}, "ACTIVE")}`;
        } else {
            topRelayBadge.className = "stat-badge badge-active";
            topRelayBadge.textContent = t("overview.all_active", {}, "ALL ACTIVE");
        }
    }

    // 4. Detailed Relay Services Page Cards (sectionServices)
    // HAProxy Service Card
    const badgeHa = document.getElementById("badgeHaproxyStatus");
    const svcHaproxyInstalled = document.getElementById("svcHaproxyInstalled");
    const svcHaproxyState = document.getElementById("svcHaproxyState");
    const svcHaproxyVersion = document.getElementById("svcHaproxyVersion");

    if (badgeHa) {
        if (!ha.installed) {
            badgeHa.className = "stat-badge badge-fail";
            badgeHa.textContent = t("status.not_installed_caps", {}, "NOT INSTALLED");
        } else if (ha.active) {
            badgeHa.className = "stat-badge badge-active";
            badgeHa.textContent = t("status.running", {}, "RUNNING");
        } else {
            badgeHa.className = "stat-badge badge-warn";
            badgeHa.textContent = t("status.standby", {}, "STANDBY");
        }
    }
    if (svcHaproxyInstalled) {
        svcHaproxyInstalled.textContent = ha.installed ? t("status.installed", {}, "Installed") : t("status.not_installed", {}, "Not Installed");
        svcHaproxyInstalled.className = ha.installed ? "info-value text-emerald" : "info-value text-rose";
    }
    if (svcHaproxyState) {
        if (!ha.installed) {
            svcHaproxyState.textContent = t("status.not_installed", {}, "Not Installed");
            svcHaproxyState.className = "info-value text-muted";
        } else if (ha.active) {
            svcHaproxyState.textContent = t("status.active_running", {}, "Active & Running");
            svcHaproxyState.className = "info-value text-emerald";
        } else {
            svcHaproxyState.textContent = t("status.standby_stopped", {}, "Standby (Stopped)");
            svcHaproxyState.className = "info-value text-amber";
        }
    }
    if (svcHaproxyVersion) {
        svcHaproxyVersion.textContent = ha.version || "--";
    }

    // NFTables DNAT Service Card
    const badgeNft = document.getElementById("badgeNftablesStatus");
    const svcNftablesInstalled = document.getElementById("svcNftablesInstalled");
    const svcNftablesKernel = document.getElementById("svcNftablesKernel");
    const svcNftablesVersion = document.getElementById("svcNftablesVersion");

    if (badgeNft) {
        if (!nft.installed) {
            badgeNft.className = "stat-badge badge-fail";
            badgeNft.textContent = t("status.not_installed_caps", {}, "NOT INSTALLED");
        } else if (nft.active) {
            badgeNft.className = "stat-badge badge-active";
            badgeNft.textContent = nft.table_active ? t("status.active_synced", {}, "ACTIVE & SYNCED") : t("status.active", {}, "ACTIVE");
        } else {
            badgeNft.className = "stat-badge badge-warn";
            badgeNft.textContent = t("status.inactive", {}, "INACTIVE");
        }
    }
    if (svcNftablesInstalled) {
        svcNftablesInstalled.textContent = nft.installed ? t("status.installed", {}, "Installed") : t("status.not_installed", {}, "Not Installed");
        svcNftablesInstalled.className = nft.installed ? "info-value text-emerald" : "info-value text-rose";
    }
    if (svcNftablesKernel) {
        if (!nft.installed) {
            svcNftablesKernel.textContent = t("status.not_installed", {}, "Not Installed");
            svcNftablesKernel.className = "info-value text-muted";
        } else if (nft.table_active) {
            svcNftablesKernel.textContent = t("status.table_loaded", {}, "Active & Orchestrator Loaded");
            svcNftablesKernel.className = "info-value text-emerald";
        } else if (nft.active) {
            svcNftablesKernel.textContent = t("status.table_idle", {}, "Active (Table Idle)");
            svcNftablesKernel.className = "info-value text-emerald";
        } else {
            svcNftablesKernel.textContent = t("status.inactive", {}, "Inactive");
            svcNftablesKernel.className = "info-value text-amber";
        }
    }
    if (svcNftablesVersion) {
        svcNftablesVersion.textContent = nft.version || "--";
    }

    // Nginx Stream Service Card
    const badgeNgx = document.getElementById("badgeNginxStatus");
    const svcNginxInstalled = document.getElementById("svcNginxInstalled");
    const svcNginxState = document.getElementById("svcNginxState");
    const svcNginxVersion = document.getElementById("svcNginxVersion");

    if (badgeNgx) {
        if (!ngx.installed) {
            badgeNgx.className = "stat-badge badge-fail";
            badgeNgx.textContent = t("status.not_installed_caps", {}, "NOT INSTALLED");
        } else if (ngx.active) {
            badgeNgx.className = "stat-badge badge-active";
            badgeNgx.textContent = t("status.running", {}, "RUNNING");
        } else {
            badgeNgx.className = "stat-badge badge-warn";
            badgeNgx.textContent = t("status.standby", {}, "STANDBY");
        }
    }
    if (svcNginxInstalled) {
        svcNginxInstalled.textContent = ngx.installed ? t("status.installed", {}, "Installed") : t("status.not_installed", {}, "Not Installed");
        svcNginxInstalled.className = ngx.installed ? "info-value text-emerald" : "info-value text-rose";
    }
    if (svcNginxState) {
        if (!ngx.installed) {
            svcNginxState.textContent = t("status.not_installed", {}, "Not Installed");
            svcNginxState.className = "info-value text-muted";
        } else if (ngx.active) {
            svcNginxState.textContent = t("status.active_running", {}, "Active & Running");
            svcNginxState.className = "info-value text-emerald";
        } else {
            svcNginxState.textContent = t("status.standby_stopped", {}, "Standby (Stopped)");
            svcNginxState.className = "info-value text-amber";
        }
    }
    if (svcNginxVersion) {
        svcNginxVersion.textContent = ngx.version || "--";
    }

    // 5. Fallback items (if present in DOM)
    const ovNftStatus = document.getElementById("ovNftStatus");
    if (ovNftStatus) {
        const nftVerShort = formatEngineVersion(nft.version);
        if (!nft.installed) {
            ovNftStatus.innerHTML = `<span class="text-rose">Not Installed</span>`;
            ovNftStatus.title = "";
        } else if (nft.active) {
            ovNftStatus.innerHTML = `<span class="text-emerald">Active (${nftVerShort || "Installed"})</span>`;
            ovNftStatus.title = nft.version || "";
        } else {
            ovNftStatus.innerHTML = `<span class="text-amber">Inactive</span>`;
            ovNftStatus.title = "";
        }
    }

    const ovHaproxyStatus = document.getElementById("ovHaproxyStatus");
    if (ovHaproxyStatus) {
        const haVerShort = formatEngineVersion(ha.version);
        if (!ha.installed) {
            ovHaproxyStatus.innerHTML = `<span class="text-rose">Not Installed</span>`;
            ovHaproxyStatus.title = "";
        } else if (ha.active) {
            ovHaproxyStatus.innerHTML = `<span class="text-emerald">Running (${haVerShort || "v?"})</span>`;
            ovHaproxyStatus.title = ha.version || "";
        } else {
            ovHaproxyStatus.innerHTML = `<span class="text-amber">Standby (${haVerShort || "v?"})</span>`;
            ovHaproxyStatus.title = ha.version || "";
        }
    }

    const ovNginxStatus = document.getElementById("ovNginxStatus");
    if (ovNginxStatus) {
        const ngxVerShort = formatEngineVersion(ngx.version);
        if (!ngx.installed) {
            ovNginxStatus.innerHTML = `<span class="text-rose">Not Installed</span>`;
            ovNginxStatus.title = "";
        } else if (ngx.active) {
            ovNginxStatus.innerHTML = `<span class="text-emerald">Running (${ngxVerShort || "v?"})</span>`;
            ovNginxStatus.title = ngx.version || "";
        } else {
            ovNginxStatus.innerHTML = `<span class="text-amber">Standby (${ngxVerShort || "v?"})</span>`;
            ovNginxStatus.title = ngx.version || "";
        }
    }

    const ovEnginesSummaryBadge = document.getElementById("ovEnginesSummaryBadge");
    if (ovEnginesSummaryBadge) {
        if (missing.length === 0) {
            ovEnginesSummaryBadge.className = "stat-badge badge-active";
            ovEnginesSummaryBadge.textContent = t("status.ready_caps", {}, "READY");
        } else {
            ovEnginesSummaryBadge.className = "stat-badge badge-warn";
            ovEnginesSummaryBadge.textContent = `${3 - missing.length}/3 ${t("status.ready_caps", {}, "READY")}`;
        }
    }
}

export function renderStats(rules, runtime, traffic) {
    const statTotalRules = document.getElementById("statTotalRules");
    const statActiveHaproxy = document.getElementById("statActiveHaproxy");
    const statActiveNftables = document.getElementById("statActiveNftables");
    const filterCountAll = document.getElementById("filterCountAll");
    const filterCountP1 = document.getElementById("filterCountP1");
    const filterCountP2 = document.getElementById("filterCountP2");
    const filterCountDown = document.getElementById("filterCountDown");

    if (!rules || !statTotalRules) return;
    statTotalRules.innerText = rules.length;

    let haproxyCount = 0;
    let nginxCount = 0;
    let nftablesCount = 0;

    let p1ActiveCount = 0;
    let p2ActiveCount = 0;
    let downCount = 0;

    const rulesState = (runtime && runtime.rules_state) ? runtime.rules_state : {};

    rules.forEach(r => {
        const activePrio = r.active_priority || 1;
        const dest = (r.destinations || []).find(d => d.priority === activePrio) || (r.destinations || [])[0];
        if (dest) {
            if (dest.type === "haproxy") haproxyCount++;
            if (dest.type === "nginx") nginxCount++;
            if (dest.type === "nftables" || dest.type === "nftables_dsr" || dest.type === "nftables_dsr_relay" || dest.type === "nftables_dsr_synack" || dest.type === "nftables_dsr_direct") nftablesCount++;
        }

        const rId = getRuleId(r);
        const rState = rulesState[rId] || {};
        const destStats = rState.dest_stats || {};
        const activeStat = destStats[`prio_${activePrio}`] || {};
        const isHealthy = (activeStat.status === 'healthy');

        if (activePrio === 1 && isHealthy) {
            p1ActiveCount++;
        } else if (activePrio > 1) {
            p2ActiveCount++;
        } else {
            downCount++;
        }
    });

    const totalProxies = haproxyCount + nginxCount;
    if (statActiveHaproxy) {
        statActiveHaproxy.innerText = totalProxies;
        const proxyDetailEl = document.getElementById("statActiveProxyDetail");
        if (proxyDetailEl) {
            if (nginxCount > 0 && haproxyCount > 0) {
                proxyDetailEl.innerText = `${haproxyCount} HA · ${nginxCount} Nginx`;
                statActiveHaproxy.title = `${haproxyCount} via HAProxy, ${nginxCount} via Nginx`;
            } else if (nginxCount > 0) {
                proxyDetailEl.innerText = `${nginxCount} Active via Nginx`;
                statActiveHaproxy.title = `${nginxCount} via Nginx`;
            } else {
                proxyDetailEl.innerText = "Layer-4 Direct Relay";
                statActiveHaproxy.title = `${haproxyCount} via HAProxy`;
            }
            proxyDetailEl.style.display = "block";
        }
    }

    if (statActiveNftables) statActiveNftables.innerText = nftablesCount;

    if (filterCountAll) filterCountAll.innerText = rules.length;
    if (filterCountP1) filterCountP1.innerText = p1ActiveCount;
    if (filterCountP2) filterCountP2.innerText = p2ActiveCount;
    if (filterCountDown) filterCountDown.innerText = downCount;

    const navRulesCount = document.getElementById("navRulesCount");
    if (navRulesCount) navRulesCount.innerText = rules.length;

    const ovHaproxyCount = document.getElementById("ovHaproxyCount");
    if (ovHaproxyCount) ovHaproxyCount.innerText = `${haproxyCount} rules`;

    const ovNftablesCount = document.getElementById("ovNftablesCount");
    if (ovNftablesCount) ovNftablesCount.innerText = `${nftablesCount} rules`;

    const svcHaproxyBinds = document.getElementById("svcHaproxyBinds");
    if (svcHaproxyBinds) svcHaproxyBinds.innerText = `${haproxyCount} ports`;

    const svcNftablesBinds = document.getElementById("svcNftablesBinds");
    if (svcNftablesBinds) svcNftablesBinds.innerText = `${nftablesCount} ports`;

    const svcNginxBinds = document.getElementById("svcNginxBinds");
    if (svcNginxBinds) svcNginxBinds.innerText = `${nginxCount} ports`;

    // 6. Traffic (24h) Stat Card
    const statTrafficTotal = document.getElementById("statTrafficTotal");
    const statTrafficSubtext = document.getElementById("statTrafficSubtext");
    const tData = traffic || lastTrafficData;
    if (statTrafficTotal) {
        if (tData) {
            const totalBytes = tData.total_bytes !== undefined ? tData.total_bytes : (tData.cycle_bytes || 0);
            const rxBytes = tData.total_rx !== undefined ? tData.total_rx : (tData.rx_bytes || 0);
            const txBytes = tData.total_tx !== undefined ? tData.total_tx : (tData.tx_bytes || 0);
            statTrafficTotal.textContent = formatBytes(totalBytes);
            if (statTrafficSubtext) {
                statTrafficSubtext.innerHTML = `<span class="text-cyan">↓ ${formatBytes(rxBytes)}</span> &middot; <span class="text-mint">↑ ${formatBytes(txBytes)}</span>`;
            }
        } else {
            statTrafficTotal.textContent = "0 B";
            if (statTrafficSubtext) {
                statTrafficSubtext.innerHTML = `<span class="text-cyan">↓ 0 B</span> &middot; <span class="text-mint">↑ 0 B</span>`;
            }
        }
    }
}

function _findTunnelFallbackLoss(probeIpKey) {
    if (!probeIpKey || !Array.isArray(currentRules) || !lastRuntime || !lastRuntime.rules_state) {
        return null;
    }
    const rulesState = lastRuntime.rules_state;
    let disabledFallback = null;
    for (const rule of currentRules) {
        if (!rule) continue;
        const rId = getRuleId(rule);
        const rState = rulesState[rId] || rulesState[String(rule.port)] || null;
        const destStats = rState && rState.dest_stats ? rState.dest_stats : null;
        if (!destStats) continue;

        for (const dest of (rule.destinations || [])) {
            if (!dest) continue;
            const dStat = destStats[`prio_${dest.priority}`];
            if (!dStat) continue;

            const destIp = String(dest.target || "").trim().replace(/^\[|\]$/g, "").toLowerCase();
            if (destIp === probeIpKey && dStat.packet_loss !== undefined && dStat.packet_loss !== null) {
                const lossVal = Number(dStat.packet_loss);
                if (!isNaN(lossVal)) {
                    if (dest.enabled !== false) return lossVal;
                    if (disabledFallback === null) disabledFallback = lossVal;
                }
            }

            if (Array.isArray(dStat.lb_members)) {
                for (const m of dStat.lb_members) {
                    if (!m) continue;
                    const mIp = String(m.target || "").trim().replace(/^\[|\]$/g, "").toLowerCase();
                    if (mIp === probeIpKey && m.packet_loss !== undefined && m.packet_loss !== null) {
                        const mLoss = Number(m.packet_loss);
                        if (!isNaN(mLoss)) {
                            if (dest.enabled !== false) return mLoss;
                            if (disabledFallback === null) disabledFallback = mLoss;
                        }
                    }
                }
            }
        }
    }
    return disabledFallback;
}

/** Checks whether a rule destination uses a given tunnel interface or tunnel IP(s). */
function _destMatchesTunnel(dst, tName, tunIps) {
    if (!dst || dst.enabled === false) return false;
    if (tName && (dst.tunnel_iface === tName || dst.ingress_iface === tName)) return true;
    const target = String(dst.target || "").trim();
    if (target && tunIps.has(target)) return true;
    if (dst.lb_enabled && Array.isArray(dst.lb_targets)) {
        return dst.lb_targets.some(lb => lb && lb.enabled !== false && tunIps.has(String(lb.target || "").trim()));
    }
    return false;
}

/** Computes active and total configured forwarding rules/ports bound to a tunnel interface. */
export function getTunnelPortUsage(tun, rules = currentRules) {
    const tName = String((tun && tun.name) || "").trim();
    const tunIps = new Set();
    const localIp = String((tun && tun.ip) || "").split("/")[0].trim();
    const peerIp = String((tun && tun.peer_ip) || "").split("/")[0].trim();
    if (localIp && localIp !== "-") tunIps.add(localIp);
    if (peerIp && peerIp !== "-") tunIps.add(peerIp);

    const activePorts = [];
    const configuredPorts = [];
    for (const rule of (Array.isArray(rules) ? rules : [])) {
        const dests = Array.isArray(rule && rule.destinations) ? rule.destinations : [];
        if (dests.length === 0) continue;
        const activePrio = Number(rule.active_priority || 1);
        const activeMatch = dests.some(d => Number(d && d.priority) === activePrio && _destMatchesTunnel(d, tName, tunIps));
        const anyMatch = activeMatch || dests.some(d => _destMatchesTunnel(d, tName, tunIps));
        if (!anyMatch) continue;
        const portLabel = rule.port_range ? String(rule.port_range) : (rule.excluded_ports && rule.excluded_ports.length ? "*" : String(rule.port || ""));
        if (activeMatch) activePorts.push(portLabel);
        configuredPorts.push(portLabel);
    }
    return { activeCount: activePorts.length, totalCount: configuredPorts.length, activePorts, configuredPorts };
}

function _renderTunnelLossBadge(t, isUp, useRecent = false) {
    if (!isUp) return "";
    const probeIpKey = String(t.target_to_ping || t.peer_ip || "").split("/")[0].trim().replace(/^\[|\]$/g, "").toLowerCase();
    if (!probeIpKey) return "";

    const lossInfo = (lastLatestLoss && lastLatestLoss[probeIpKey]) ? lastLatestLoss[probeIpKey] : null;
    let fallbackLoss = (useRecent || (lossInfo && lossInfo.tested_ago_str === "just now"))
        ? null
        : _findTunnelFallbackLoss(probeIpKey);
    if (!lossInfo && fallbackLoss === null && !t.reachable && t.target_to_ping) {
        fallbackLoss = 100;
    }
    if (!lossInfo && fallbackLoss === null) return "";
    return formatTunnelLossBadge(lossInfo, fallbackLoss);
}

function _formatTunnelRate(bps) {
    const mb = (Number(bps) || 0) / 1048576;
    if (mb <= 0) return "0.00 MB/s";
    return mb >= 10 ? `${mb.toFixed(1)} MB/s` : `${mb.toFixed(2)} MB/s`;
}

export function renderNetworkTopology(network) {
    if (!network) return;

    const wanTag = document.getElementById("wanIfaceTag");
    if (wanTag) {
        wanTag.innerText = network.primary_interface || "eth0";
    }

    const serverIpsList = document.getElementById("serverIpsList");
    if (serverIpsList) {
        const ips = network.server_ips || [];
        if (ips.length === 0) {
            serverIpsList.innerHTML = `<span class="ip-pill-empty">No public WAN IP detected</span>`;
        } else {
            serverIpsList.innerHTML = ips.map(s => `
                <div class="server-ip-pill" title="Click to copy IP">
                    <span class="ip-address-text">${escapeHtml(s.ip)}</span>
                    <button type="button" class="btn-copy-ip" onclick="copyIpToClipboard('${escapeHtml(s.ip)}', this)" title="Copy ${escapeHtml(s.ip)}">
                        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
                    </button>
                </div>
            `).join("");
        }
    }

    const tunnelGrid = document.getElementById("tunnelGrid");
    const rawTunnels = network.tunnel_interfaces || [];

    const ignoredIfaces = new Set([
        "lo", "gre0", "gretap0", "erspan0", "tunl0", "sit0",
        "ip6tnl0", "ip6gre0", "ip6erspan0", "dummy0", "teql0"
    ]);
    const tunnels = rawTunnels.filter(tun => {
        if (!tun || !tun.name) return false;
        const name = String(tun.name).toLowerCase().trim();
        if (ignoredIfaces.has(name)) return false;
        if (name.startsWith("veth") || name.startsWith("docker") || name.startsWith("br-") || name.startsWith("virbr")) return false;
        return true;
    }).sort((a, b) => compareNatural(a.name, b.name));

    if (tunnelGrid) {
        tunnelGrid.classList.toggle("is-single", tunnels.length === 1);
        if (tunnels.length === 0) {
            const emptyHtml = `
                <div class="tunnel-empty-box">
                    <div class="tunnel-empty-icon">
                        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="2" width="20" height="8" rx="2" ry="2"/><rect x="2" y="14" width="20" height="8" rx="2" ry="2"/><line x1="6" y1="6" x2="6.01" y2="6"/><line x1="6" y1="18" x2="6.01" y2="18"/></svg>
                    </div>
                    <div>
                        <span class="empty-title">No secondary tunnel interfaces detected</span>
                        <span class="empty-sub">Tunnel interfaces (e.g. <code>ipip1</code>, <code>gre1</code>, <code>awg0</code>) will appear here automatically with real-time ping probes.</span>
                    </div>
                </div>
            `;
            if (tunnelGrid._lastRenderHtml !== emptyHtml) {
                tunnelGrid.innerHTML = emptyHtml;
                tunnelGrid._lastRenderHtml = emptyHtml;
            }
        } else {
            const nextHtml = tunnels.map(tun => {
                const tName = String(tun.name || "");
                const recentProbe = _recentTunnelTestResults.get(tName);
                const netUpdatedMs = network.updated_at ? Number(network.updated_at) * 1000 : 0;
                const useRecent = Boolean(
                    recentProbe
                    && (Date.now() - recentProbe.tested_at) < _RECENT_TEST_TTL_MS
                    && recentProbe.tested_at >= netUpdatedMs
                );
                if (recentProbe && (Date.now() - recentProbe.tested_at) >= _RECENT_TEST_TTL_MS) {
                    _recentTunnelTestResults.delete(tName);
                }

                const effReachable = useRecent ? recentProbe.reachable : tun.reachable;
                const effLatency = useRecent ? recentProbe.latency_ms : tun.latency_ms;
                const effTun = useRecent ? { ...tun, reachable: effReachable, latency_ms: effLatency } : tun;

                const isUp = effTun.state === "UP";
                let pingClass = "lat-down";
                let pingText = "Down";
                let pingTitle = "Interface Down";
                if (isUp) {
                    if (effTun.reachable && effTun.latency_ms !== null && effTun.latency_ms !== undefined && effTun.latency_ms > 0) {
                        pingClass = effTun.latency_ms < 120 ? "lat-good" : (effTun.latency_ms <= 200 ? "lat-mid" : "lat-high");
                        pingText = `${effTun.latency_ms} ms`;
                        pingTitle = "Real-time roundtrip latency probe";
                    } else if (effTun.target_to_ping) {
                        pingClass = "lat-unreachable";
                        pingText = "Timeout";
                        pingTitle = "Unreachable (Ping Timeout)";
                    } else {
                        pingClass = "lat-down";
                        pingText = "N/A";
                        pingTitle = "No Peer Target";
                    }
                }

                const encodedTName = encodeURIComponent(tName).replace(/'/g, "%27");
                const pingTargetClean = String(effTun.target_to_ping || effTun.peer_ip || "").split("/")[0].trim().replace(/^\[|\]$/g, "");
                const encodedTarget = encodeURIComponent(pingTargetClean).replace(/'/g, "%27");
                const isTesting = _pendingTunnelTests.has(tName);
                const canTest = Boolean(isUp && pingTargetClean);

                const localIpClean = String(effTun.ip || "").split("/")[0].trim();
                const peerIpClean = String(effTun.peer_ip || "").split("/")[0].trim();
                const remoteIpClean = String(effTun.remote_ip || "").trim();
                const remoteLabelClean = String(effTun.remote_label || "").trim();
                const tunnelLossBadge = _renderTunnelLossBadge(effTun, isUp, useRecent);
                const copySvg = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>`;
                const testBtnTitle = canTest
                    ? t("overview.tunnel_test_title", { iface: tName, target: pingTargetClean }, `Test Ping & Packet Loss (${tName} -> ${pingTargetClean})`)
                    : (!isUp ? "Interface is DOWN" : "No tunnel peer IP available");
                const testingTitle = t("overview.tunnel_testing", {}, "Testing...");
                const testBtnHtml = isTesting
                    ? `<button type="button" class="btn-tunnel-traffic btn-tunnel-test is-testing" disabled title="${escapeHtml(testingTitle)}" aria-label="${escapeHtml(testingTitle)}"><span class="btn-spinner" style="width:12px;height:12px;display:inline-block;"></span></button>`
                    : `<button type="button" class="btn-tunnel-traffic btn-tunnel-test" ${canTest ? `onclick="testTopologyTunnel(decodeURIComponent('${encodedTName}'), decodeURIComponent('${encodedTarget}'), this)"` : "disabled"} title="${escapeHtml(testBtnTitle)}" aria-label="${escapeHtml(testBtnTitle)}"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg></button>`;

                const statsTitle = `${t("overview.tunnel_stats", {}, "Stats")} — View Tunnel Bandwidth Analytics (${tName})`;
                const statsBtnHtml = `<button type="button" class="btn-tunnel-traffic" onclick="openTrafficModal('tunnel', decodeURIComponent('${encodedTName}'))" title="${escapeHtml(statsTitle)}" aria-label="${escapeHtml(statsTitle)}"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg></button>`;

                const portUsage = getTunnelPortUsage(effTun, currentRules);
                const portCls = portUsage.activeCount > 0 ? "has-active" : (portUsage.totalCount > 0 ? "has-standby" : "");
                const portText = portUsage.activeCount === portUsage.totalCount
                    ? t("overview.tunnel_ports", { count: portUsage.activeCount }, `${portUsage.activeCount} ports`)
                    : t("overview.tunnel_ports_split", { active: portUsage.activeCount, total: portUsage.totalCount }, `${portUsage.activeCount}/${portUsage.totalCount} ports`);
                const tipList = (portUsage.activeCount > 0 ? portUsage.activePorts : portUsage.configuredPorts).slice(0, 12).join(", ");
                const tipMore = (portUsage.activeCount > 0 ? portUsage.activePorts.length : portUsage.configuredPorts.length) > 12 ? ", ..." : "";
                const portTitle = portUsage.totalCount === 0
                    ? t("overview.tunnel_ports_none", {}, "No rules using this tunnel")
                    : `${portText} · ${portUsage.activeCount > 0 ? "Active" : "Standby"}: ${tipList}${tipMore} (${portUsage.activeCount}/${portUsage.totalCount})`;
                const portsSvg = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 3 4 7l4 4"/><path d="M4 7h16"/><path d="m16 21 4-4-4-4"/><path d="M20 17H4"/></svg>`;
                const portsBadgeHtml = `<button type="button" class="tunnel-ports-tag ${portCls} is-clickable" onclick="openTunnelPorts(decodeURIComponent('${encodedTName}'))" title="${escapeHtml(portTitle)}" aria-label="${escapeHtml(portTitle)}">${portsSvg}</button>`;

                const cleanType = String(effTun.type || "").replace(/\s+Tunnel\b/gi, "").replace(/\/\s*$/, "").trim();
                const isReverse = effTun.direction === "reverse";
                const dirSvg = isReverse
                    ? `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="17 1 21 5 17 9"/><path d="M3 11V9a4 4 0 0 1 4-4h14"/><polyline points="7 23 3 19 7 15"/><path d="M21 13v2a4 4 0 0 1-4 4H3"/></svg>`
                    : `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><line x1="5" y1="12" x2="19" y2="12"/><polyline points="12 5 19 12 12 19"/></svg>`;
                const dirPart = effTun.direction
                    ? `<span class="tunnel-dir-tag ${isReverse ? 'dir-reverse' : 'dir-direct'}" title="${isReverse ? 'Reverse Tunnel' : 'Direct Tunnel'}">${dirSvg}</span>`
                    : "";
                const protoBadgeCls = effTun.direction ? (isReverse ? "is-reverse" : "is-direct") : "";
                const conduitDirCls = !isUp ? "is-down" : (isReverse ? "is-reverse" : "is-direct");
                const conduitHtml = !isUp
                    ? `
                        <div class="tunnel-conduit is-down" aria-hidden="true">
                            <span class="tunnel-conduit-node is-origin"></span>
                            <span class="tunnel-conduit-track"></span>
                            <span class="tunnel-conduit-node is-dest"></span>
                        </div>`
                    : `
                        <div class="tunnel-conduit ${conduitDirCls}" aria-hidden="true" title="${isReverse ? 'Reverse Flow (Peer -> Local)' : 'Direct Flow (Local -> Peer)'}">
                            <span class="tunnel-conduit-node is-origin"></span>
                            <span class="tunnel-conduit-track">
                                <span class="tunnel-conduit-dot dot-primary"></span>
                                <span class="tunnel-conduit-dot dot-trail"></span>
                            </span>
                            <span class="tunnel-conduit-node is-dest"></span>
                        </div>`;
                const serverSvg = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="20" height="7" rx="2"/><rect x="2" y="14" width="20" height="7" rx="2"/><line x1="6" y1="6.5" x2="6.01" y2="6.5"/><line x1="6" y1="17.5" x2="6.01" y2="17.5"/></svg>`;

                const rxBps = Number(effTun.rx_rate_bps) || 0;
                const txBps = Number(effTun.tx_rate_bps) || 0;
                const showLiveRate = (rxBps * 8 >= 1000000) || (txBps * 8 >= 1000000);
                const liveRateRowHtml = showLiveRate ? `
                                <div class="tunnel-route-divider" aria-hidden="true"></div>
                                <div class="tunnel-live-rate-row" title="Live interface throughput (Download / Upload)">
                                    <span class="tunnel-label">${escapeHtml(t("overview.tunnel_live_rate", {}, "Live Traffic"))}</span>
                                    <div class="tunnel-live-rate font-mono ltr-mono">
                                        <span class="rate-rx">↓ ${_formatTunnelRate(rxBps)}</span>
                                        <span class="rate-sep">&middot;</span>
                                        <span class="rate-tx">↑ ${_formatTunnelRate(txBps)}</span>
                                    </div>
                                </div>` : "";

                return `
                    <div class="tunnel-card ${isUp ? 'is-up' : 'is-down'}">
                        <div class="tunnel-card-top">
                            <div class="tunnel-title-row">
                                <span class="tunnel-state-dot ${isUp ? 'is-up' : 'is-down'}" title="${escapeHtml(effTun.state || (isUp ? 'UP' : 'DOWN'))}"></span>
                                <span class="tunnel-name">${escapeHtml(effTun.name)}</span>
                                <span class="tunnel-proto-badge ${protoBadgeCls}">${escapeHtml(cleanType)}${dirPart}</span>
                            </div>
                            <span class="tunnel-mtu-tag">MTU ${effTun.mtu || 1500}</span>
                        </div>
                        <div class="tunnel-body">
                            <div class="tunnel-route-panel">
                                <div class="tunnel-route-flow ${effTun.peer_ip ? '' : 'is-single-ep'}">
                                    <span class="tunnel-label is-local-lbl">${escapeHtml(t("overview.tunnel_local", {}, "Local"))}</span>
                                    ${effTun.peer_ip ? `<span class="tunnel-label is-peer-lbl">${escapeHtml(t("overview.tunnel_peer", {}, "Peer"))}</span>` : ""}
                                    <div class="tunnel-ep-val is-local">
                                        <span class="tunnel-val-wrap">
                                            <span class="tunnel-val">${escapeHtml(effTun.ip)}</span>
                                            ${localIpClean && localIpClean !== "-" ? `<button type="button" class="btn-copy-ip" onclick="copyIpToClipboard(decodeURIComponent('${encodeURIComponent(localIpClean)}'), this)" title="Copy ${escapeHtml(localIpClean)}">${copySvg}</button>` : ""}
                                        </span>
                                    </div>
                                    ${effTun.peer_ip ? `
                                    ${conduitHtml}
                                    <div class="tunnel-ep-val is-peer">
                                        <span class="tunnel-val-wrap">
                                            <span class="tunnel-val text-cyan">${escapeHtml(effTun.peer_ip)}</span>
                                            ${peerIpClean && peerIpClean !== "-" ? `<button type="button" class="btn-copy-ip" onclick="copyIpToClipboard(decodeURIComponent('${encodeURIComponent(peerIpClean)}'), this)" title="Copy ${escapeHtml(peerIpClean)}">${copySvg}</button>` : ""}
                                        </span>
                                    </div>` : ""}
                                </div>
                                ${remoteIpClean ? `
                                <div class="tunnel-route-divider" aria-hidden="true"></div>
                                <div class="tunnel-server-row">
                                    <span class="tunnel-server-left">
                                        <span class="tunnel-server-icon" aria-hidden="true">${serverSvg}</span>
                                        <span class="tunnel-label">${escapeHtml(t("overview.tunnel_remote", {}, "Server"))}</span>
                                        ${remoteLabelClean ? `<span class="tunnel-remote-name" title="${escapeHtml(remoteLabelClean)}">${escapeHtml(remoteLabelClean)}</span>` : ""}
                                    </span>
                                    <span class="tunnel-val-wrap">
                                        <span class="tunnel-val">${escapeHtml(remoteIpClean)}</span>
                                        <button type="button" class="btn-copy-ip" onclick="copyIpToClipboard(decodeURIComponent('${encodeURIComponent(remoteIpClean)}'), this)" title="Copy ${escapeHtml(remoteIpClean)}">${copySvg}</button>
                                    </span>
                                </div>` : ""}
                                ${liveRateRowHtml}
                            </div>
                        </div>
                        <div class="tunnel-card-footer">
                            <div class="tunnel-telemetry-pills">
                                <div class="tunnel-ping-pill ${pingClass}" title="${escapeHtml(pingTitle)}">
                                    <span class="tunnel-ping-dot" aria-hidden="true"></span>
                                    <span>${pingText}</span>
                                </div>
                                ${tunnelLossBadge ? `<span class="tunnel-footer-sep" aria-hidden="true">/</span>${tunnelLossBadge}` : ""}
                            </div>
                            <div class="tunnel-footer-actions">
                                ${portsBadgeHtml}
                                ${statsBtnHtml}
                                ${testBtnHtml}
                            </div>
                        </div>
                    </div>
                `;
            }).join("");
            if (tunnelGrid._lastRenderHtml !== nextHtml) {
                tunnelGrid.innerHTML = nextHtml;
                tunnelGrid._lastRenderHtml = nextHtml;
            }
        }
    }

    // Render L7 XHTTP-SPLIT relays card grid when present on host
    const xhttpSection = document.getElementById("overviewXhttpSection");
    const xhttpGrid = document.getElementById("overviewXhttpGrid");
    const xhttpCountEl = document.getElementById("overviewXhttpCount");
    const xhttpRelays = Array.isArray(network.xhttp_relays) ? network.xhttp_relays : [];
    if (xhttpSection && xhttpGrid) {
        if (xhttpRelays.length === 0) {
            xhttpSection.style.display = "none";
            if (xhttpGrid._lastRenderHtml !== "") {
                xhttpGrid.innerHTML = "";
                xhttpGrid._lastRenderHtml = "";
            }
        } else {
            xhttpSection.style.display = "block";
            xhttpGrid.classList.toggle("is-single", xhttpRelays.length === 1);
            if (xhttpCountEl) xhttpCountEl.textContent = `${xhttpRelays.length}`;
            const nextXhttpHtml = xhttpRelays.map(rel => {
                const tid = Number(rel.id) || 1;
                const isUp = rel.state === "UP" || rel.status === "active";
                const roleLabel = rel.role === "kharej" ? "Kharej Exit" : "Iran Upload";
                const pubPort = Number(rel.public_port) || 443;
                const bhPort = Number(rel.port) || 9443;
                const dlPort = Number(rel.download_port) || 8445;
                const upBytes = Number(rel.local_upload_bytes ?? rel.upload_bytes) || 0;
                const dlBytes = Number(rel.local_download_bytes ?? rel.download_bytes) || 0;
                const rxBps = Number(rel.rx_rate_bps) || 0;
                const txBps = Number(rel.tx_rate_bps) || 0;
                const dlLabel = rel.role === "iran"
                    ? t("overview.xhttp_ir_dl", {}, "Iran Download")
                    : t("overview.xhttp_dl", {}, "Direct DL");
                const ulLabel = rel.role === "iran"
                    ? t("overview.xhttp_ir_ul", {}, "Iran Upload")
                    : t("overview.xhttp_ul", {}, "Upload In");
                const dlRateSuffix = rxBps > 0 ? ` (${_formatTunnelRate(rxBps)})` : "";
                const ulRateSuffix = txBps > 0 ? ` (${_formatTunnelRate(txBps)})` : "";
                const portSummary = rel.role === "kharej"
                    ? `H2 :${bhPort} · DL :${dlPort}`
                    : `Pub :${pubPort} · H2 :${bhPort} · DL :${dlPort}`;
                const targetEndpoint = rel.role === "kharej"
                    ? (rel.inbound_target || "127.0.0.1:19101")
                    : (rel.remote_real ? `${rel.remote_real}:${bhPort}` : "--");

                return `
                    <div class="tunnel-card ${isUp ? "is-up" : "is-down"}">
                        <div class="tunnel-card-top">
                            <div class="tunnel-title-row">
                                <span class="tunnel-state-dot ${isUp ? "is-up" : "is-down"}"></span>
                                <span class="tunnel-name">${escapeHtml(rel.ifname || `xhttp${tid}`)}</span>
                                <span class="tunnel-proto-badge badge-tcp">${escapeHtml(roleLabel)}</span>
                            </div>
                            <span class="tunnel-mtu-tag font-mono ltr-mono">${escapeHtml(rel.route_path || "/xhttp")}</span>
                        </div>
                        <div class="tunnel-body">
                            <div class="tunnel-route-panel">
                                <div class="tunnel-server-row">
                                    <span class="tunnel-server-left">
                                        <span class="tunnel-label">${escapeHtml(t("tunnels.wiz_port", {}, "Ports"))}</span>
                                    </span>
                                    <span class="tunnel-val font-mono ltr-mono">${escapeHtml(portSummary)}</span>
                                </div>
                                <div class="tunnel-route-divider" aria-hidden="true"></div>
                                <div class="tunnel-server-row">
                                    <span class="tunnel-server-left">
                                        <span class="tunnel-label">${escapeHtml(t("overview.tunnel_remote", {}, "Target"))}</span>
                                    </span>
                                    <span class="tunnel-val font-mono ltr-mono">${escapeHtml(targetEndpoint)}</span>
                                </div>
                                <div class="tunnel-route-divider" aria-hidden="true"></div>
                                <div class="tunnel-server-row" title="${escapeHtml(`${dlLabel}: ${formatBytes(dlBytes)}`)}">
                                    <span class="tunnel-server-left">
                                        <span class="tunnel-label">${escapeHtml(dlLabel)}</span>
                                    </span>
                                    <span class="tunnel-val font-mono ltr-mono rate-rx">↓ ${escapeHtml(formatBytes(dlBytes))}${escapeHtml(dlRateSuffix)}</span>
                                </div>
                                <div class="tunnel-server-row" title="${escapeHtml(`${ulLabel}: ${formatBytes(upBytes)}`)}">
                                    <span class="tunnel-server-left">
                                        <span class="tunnel-label">${escapeHtml(ulLabel)}</span>
                                    </span>
                                    <span class="tunnel-val font-mono ltr-mono rate-tx">↑ ${escapeHtml(formatBytes(upBytes))}${escapeHtml(ulRateSuffix)}</span>
                                </div>
                            </div>
                        </div>
                        <div class="tunnel-card-footer">
                            <div class="tunnel-telemetry-pills">
                                <span class="tunnel-ping-pill ${isUp ? "lat-good" : "lat-down"}">
                                    <span class="tunnel-ping-dot" aria-hidden="true"></span>
                                    <span>${escapeHtml(t("overview.xhttp_streams", {}, "Streams"))}: ${Number(rel.active_streams) || 0}</span>
                                </span>
                            </div>
                            <div class="tunnel-footer-actions">
                                <button type="button" class="btn-tunnel-traffic" onclick="openTrafficModal('tunnel', decodeURIComponent('${encodeURIComponent(rel.ifname || `xhttp${tid}`).replace(/'/g, "%27")}'))" title="${escapeHtml(t("overview.tunnel_stats", {}, "Stats"))}">
                                    <span>${escapeHtml(t("overview.tunnel_stats", {}, "Stats"))}</span>
                                </button>
                                <button type="button" class="btn-tunnel-traffic" onclick="window.openXhttpDetailsById && window.openXhttpDetailsById(${tid})" title="${escapeHtml(t("overview.xhttp_specs", {}, "Specs / Link"))}">
                                    <span>${escapeHtml(t("overview.xhttp_specs", {}, "Specs / Link"))}</span>
                                </button>
                                <button type="button" class="btn-tunnel-traffic btn-tunnel-test" onclick="window.editXhttpTunnelById && window.editXhttpTunnelById(${tid})" title="${escapeHtml(t("overview.xhttp_edit_ports", {}, "Edit Ports"))}">
                                    <span>${escapeHtml(t("overview.xhttp_edit_ports", {}, "Edit Ports"))}</span>
                                </button>
                            </div>
                        </div>
                    </div>
                `;
            }).join("");
            if (xhttpGrid._lastRenderHtml !== nextXhttpHtml) {
                xhttpGrid.innerHTML = nextXhttpHtml;
                xhttpGrid._lastRenderHtml = nextXhttpHtml;
            }
        }
    }
}

/** Navigates to the Ports (Rules) section and filters rules by the clicked tunnel interface. */
export function openTunnelPorts(ifaceName) {
    const cleanIface = String(ifaceName || "").trim();
    if (!cleanIface) return;
    switchSection("rules");
    setRulesSearch(cleanIface);
    if (typeof window !== "undefined" && typeof window.scrollTo === "function") {
        window.scrollTo({ top: 0, behavior: "smooth" });
    }
}

/** Runs an interface-bound 50-probe Ping + Packet Loss test for a topology tunnel card and updates UI badges cleanly. */
export async function testTopologyTunnel(ifaceName, rawTarget, _btnEl) {
    const cleanIface = String(ifaceName || "").trim();
    const cleanTarget = String(rawTarget || "").trim().replace(/^\[|\]$/g, "");
    if (!cleanIface || !cleanTarget) {
        showToast("No tunnel peer IP available to test", "warn");
        return;
    }
    if (_pendingTunnelTests.has(cleanIface)) return;

    _pendingTunnelTests.add(cleanIface);
    if (lastNetwork) renderNetworkTopology(lastNetwork);

    try {
        const res = await fetch(`${API_BASE}/test-loss`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                target: cleanTarget,
                iface: cleanIface,
            }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) {
            const errMsg = data.error || "Tunnel ping & loss test failed";
            showToast(`[${cleanIface}] ${errMsg}`, "error");
            addLogEntry("fail", `[Tunnel Test] [${cleanIface} -> ${cleanTarget}] Failed: ${errMsg}`);
            return;
        }

        const loss = data.packet_loss !== undefined ? Number(data.packet_loss) : (data.healthy ? 0 : 100);
        const latVal = data.latency_ms !== null && data.latency_ms !== undefined ? Number(data.latency_ms) : null;
        const latStr = latVal !== null ? `${latVal} ms` : "Unreachable";
        const sent = data.packets_sent || 50;
        const recv = data.packets_received !== undefined ? data.packets_received : 0;
        const pkts = `${recv}/${sent} pkts`;

        _recentTunnelTestResults.set(cleanIface, {
            reachable: Boolean(data.healthy),
            latency_ms: latVal,
            packet_loss: loss,
            tested_at: Date.now(),
        });

        const probeKey = cleanTarget.toLowerCase();
        setLastLatestLoss({
            ...(lastLatestLoss || {}),
            [probeKey]: {
                target: cleanTarget,
                latency_ms: latVal,
                min_lat: data.min_lat ?? null,
                max_lat: data.max_lat ?? null,
                packet_loss: loss,
                packets_sent: sent,
                packets_received: recv,
                tested_ago_str: "just now",
            },
        });

        if (lastNetwork && Array.isArray(lastNetwork.tunnel_interfaces)) {
            const updatedTuns = lastNetwork.tunnel_interfaces.map(item =>
                item && item.name === cleanIface
                    ? { ...item, reachable: Boolean(data.healthy), latency_ms: latVal }
                    : item
            );
            setLastNetwork({ ...lastNetwork, tunnel_interfaces: updatedTuns });
        }

        if (data.healthy && loss === 0) {
            showToast(`[${cleanIface}] Ping: ${latStr} · 0% loss (${pkts})`, "success");
            addLogEntry("probe", `[Tunnel Test] [${cleanIface} -> ${cleanTarget}] Latency: ${latStr}, 0% loss (${pkts})`);
        } else if (data.healthy && loss > 0) {
            showToast(`[${cleanIface}] Ping: ${latStr} · ${loss}% loss (${pkts})`, "warn");
            addLogEntry("warn", `[Tunnel Test] [${cleanIface} -> ${cleanTarget}] Degraded -> Latency: ${latStr}, ${loss}% loss (${pkts})`);
        } else {
            const reason = data.error ? ` (${data.error})` : "";
            showToast(`[${cleanIface}] Unreachable · ${loss}% loss${reason}`, "error");
            addLogEntry("fail", `[Tunnel Test] [${cleanIface} -> ${cleanTarget}] Unreachable -> ${loss}% loss${reason}`);
        }
    } catch (e) {
        const msg = e?.message || "Connection error during tunnel test";
        showToast(`[${cleanIface}] ${msg}`, "error");
        addLogEntry("fail", `[Tunnel Test] [${cleanIface} -> ${cleanTarget}] Error: ${msg}`);
    } finally {
        _pendingTunnelTests.delete(cleanIface);
        if (lastNetwork) renderNetworkTopology(lastNetwork);
    }
}

export function copyIpToClipboard(ipText, btnEl) {
    if (!ipText) return;
    copyText(ipText, btnEl);
}
