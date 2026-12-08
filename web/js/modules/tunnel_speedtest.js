// ============================================================================
// XForwarder Web UI - Unified Tunnel & Server Speed Test Modal (Native ES Module)
// ============================================================================

import { API_BASE } from "./api.js";
import { showToast, escapeHtml, copyJsonToClipboard, formatBytes } from "./utils.js";
import { t, onLanguageChanged } from "./i18n.js";
import { runOoklaSpeedtestJob, renderOoklaResults } from "./ookla_speedtest.js";

let stateTunnels = [];
let stateNodes = [];
let activeJobTimer = null;
let activePollToken = "";
let activeSuiteTab = "path"; // "path" | "ookla" | "both"
let lastSpeedTestResult = null;
let lastOoklaResult = null;
let initialized = false;

function isTransientPollError(err, res = null, data = null) {
    if (res && [401, 403, 404].includes(res.status)) return false;
    if (data && data.ok === false && res && res.status < 500) return false;
    if (res && res.status >= 500) return true;
    const msg = String(err?.message || "").toLowerCase();
    return err?.name === "TypeError" || err?.name === "TimeoutError" || msg.includes("network") || msg.includes("failed to fetch") || msg.includes("timed out");
}

function stopActivePoll() {
    if (activeJobTimer) {
        clearTimeout(activeJobTimer);
        activeJobTimer = null;
    }
    activePollToken = "";
}

function getSelectedTunnel() {
    const sel = document.getElementById("spdTargetSelect");
    const val = sel?.value ?? "";
    if (!val || val === "__custom__") return null;
    const idx = parseInt(val, 10);
    return Number.isInteger(idx) && stateTunnels[idx] ? { tun: stateTunnels[idx], idx } : null;
}

function getNodeLabel(nodeId) {
    const n = stateNodes.find(item => item.id === nodeId);
    return n ? (n.label || n.host || n.id) : (nodeId || "--");
}

function hasValidL3TunnelIps(tun) {
    if (!tun || tun.protocol === "xhttp_split") return false;
    const irIp = String(tun.iran?.local_tun || tun.kharej?.remote_tun || "").split("/")[0].trim();
    const khIp = String(tun.kharej?.local_tun || tun.iran?.remote_tun || "").split("/")[0].trim();
    return Boolean(irIp && khIp);
}

function setSuiteTab(nextTab) {
    activeSuiteTab = ["path", "ookla", "both"].includes(nextTab) ? nextTab : "path";
    document.querySelectorAll("[data-spd-tab]").forEach(btn => {
        const isAct = btn.getAttribute("data-spd-tab") === activeSuiteTab;
        btn.classList.toggle("is-active", isAct);
        btn.setAttribute("aria-selected", isAct ? "true" : "false");
    });

    const pathWrap = document.getElementById("spdPathOptionsWrap");
    const ooklaWrap = document.getElementById("spdOoklaOptionsWrap");
    if (pathWrap) pathWrap.style.display = activeSuiteTab === "ookla" ? "none" : "block";
    if (ooklaWrap) ooklaWrap.style.display = activeSuiteTab === "path" ? "none" : "block";

    syncSpeedTestControls();
}

function syncSpeedTestControls() {
    const picked = getSelectedTunnel();
    const customRow = document.getElementById("spdCustomNodesRow");
    const routeHint = document.getElementById("spdRouteHint");
    const errBox = document.getElementById("spdErrorBox");
    const modeTunRadio = document.getElementById("spdModeTunnel");
    const modeWanRadio = document.getElementById("spdModeWan");
    const runBtn = document.getElementById("btnRunSpeedTest");
    const dstSel = document.getElementById("spdTargetNode");

    if (errBox) errBox.style.display = "none";

    // Allow single-server testing in Ookla-only tab by exposing an optional "None" target option
    if (dstSel) {
        const noneOpt = dstSel.querySelector('option[value=""]');
        if (activeSuiteTab === "ookla") {
            if (!noneOpt) {
                const opt = document.createElement("option");
                opt.value = "";
                opt.textContent = t("tunnels.ookla_single_none", {}, "— Single Server Only —");
                dstSel.insertBefore(opt, dstSel.firstChild);
            }
        } else if (noneOpt) {
            if (dstSel.value === "") {
                const srcVal = document.getElementById("spdSourceNode")?.value || "";
                const alt = stateNodes.find(n => n.id !== srcVal) || stateNodes[0];
                if (alt) dstSel.value = alt.id;
            }
            noneOpt.remove();
        }
    }

    if (!picked) {
        if (customRow) customRow.style.display = "grid";
        if (modeTunRadio) modeTunRadio.disabled = true;
        if (modeWanRadio) modeWanRadio.checked = true;
        if (routeHint) {
            routeHint.textContent = activeSuiteTab === "ookla"
                ? t("tunnels.ookla_custom_hint", {}, "Tests real internet Download, Upload, Ping, Jitter & result URL via official Ookla CLI.")
                : t("tunnels.speed_custom_hint", {}, "Benchmarks direct WAN throughput, RTT, and UDP loss between any two registered SSH servers.");
        }
        const minNodes = activeSuiteTab === "ookla" ? 1 : 2;
        if (runBtn) runBtn.disabled = stateNodes.length < minNodes;
        return;
    }

    if (customRow) customRow.style.display = "none";
    const { tun } = picked;
    const bothRegistered = Boolean(tun.iran?.node_id && tun.kharej?.node_id);
    const anyRegistered = Boolean(tun.iran?.node_id || tun.kharej?.node_id);
    const canTunnel = bothRegistered && hasValidL3TunnelIps(tun);

    if (modeTunRadio) {
        modeTunRadio.disabled = !canTunnel;
        if (!canTunnel && modeWanRadio) modeWanRadio.checked = true;
    }

    if (routeHint) {
        if (activeSuiteTab === "ookla" && anyRegistered) {
            const irLabel = tun.iran?.node_id ? getNodeLabel(tun.iran.node_id) : "--";
            const khLabel = tun.kharej?.node_id ? getNodeLabel(tun.kharej.node_id) : "--";
            routeHint.textContent = `${irLabel} & ${khLabel} · Ookla Speedtest`;
        } else if (!bothRegistered) {
            routeHint.textContent = t("tunnels.speed_need_both_nodes", {}, "Both endpoints must be registered via SSH before running a remote speed test.");
        } else if (tun.protocol === "xhttp_split") {
            routeHint.textContent = t("tunnels.speed_xhttp_wan_note", {}, "XHTTP-Split is an L7 HTTP/2 tunnel without an L3 interface — running Direct WAN benchmark between both servers.");
        } else {
            const irLabel = getNodeLabel(tun.iran.node_id);
            const khLabel = getNodeLabel(tun.kharej.node_id);
            const irIp = String(tun.iran.local_tun || "").split("/")[0];
            const khIp = String(tun.kharej.local_tun || "").split("/")[0];
            routeHint.textContent = `${irLabel} (${irIp || tun.iran.local_real || "--"}) ↔ ${khLabel} (${khIp || tun.kharej.local_real || "--"})`;
        }
    }
    if (runBtn) runBtn.disabled = activeSuiteTab === "ookla" ? !anyRegistered : !bothRegistered;
}

function populateSelectors({ idx = -1, nodeId = "" } = {}) {
    const targetSel = document.getElementById("spdTargetSelect");
    const srcSel = document.getElementById("spdSourceNode");
    const dstSel = document.getElementById("spdTargetNode");
    if (!targetSel || !srcSel || !dstSel) return;

    const tunOpts = stateTunnels.map((tun, i) => {
        const bothReg = Boolean(tun.iran?.node_id && tun.kharej?.node_id);
        const protoTag = tun.protocol_name || tun.protocol || "Tunnel";
        const suffix = bothReg ? "" : ` (${t("tunnels.unreg_badge", {}, "Unregistered")})`;
        return `<option value="${i}">${escapeHtml(`${tun.label || `#${i + 1}`} · ${protoTag}${suffix}`)}</option>`;
    });
    tunOpts.push(`<option value="__custom__">${escapeHtml(t("tunnels.speed_custom_pair", {}, "Custom Server Pair (Direct WAN)"))}</option>`);
    targetSel.innerHTML = tunOpts.join("");

    const nodeOpts = stateNodes.map(n => `<option value="${escapeHtml(n.id)}">${escapeHtml(`${n.label || n.host} (${n.host})`)}</option>`).join("");
    srcSel.innerHTML = nodeOpts;
    dstSel.innerHTML = nodeOpts;

    const pri = stateNodes.find(n => n.is_primary) || stateNodes[0];
    const alt = stateNodes.find(n => n.id !== pri?.id) || stateNodes[1] || pri;
    if (pri) srcSel.value = pri.id;
    if (alt) dstSel.value = alt.id;

    let initialVal = "__custom__";
    if (nodeId) {
        srcSel.value = nodeId;
    } else if (idx >= 0 && stateTunnels[idx]) {
        initialVal = String(idx);
    } else {
        const firstReadyIdx = stateTunnels.findIndex(tun => tun.iran?.node_id && tun.kharej?.node_id);
        if (firstReadyIdx >= 0) initialVal = String(firstReadyIdx);
    }
    targetSel.value = initialVal;

    const picked = getSelectedTunnel();
    const modeTunRadio = document.getElementById("spdModeTunnel");
    const modeWanRadio = document.getElementById("spdModeWan");
    if (picked && hasValidL3TunnelIps(picked.tun) && modeTunRadio) {
        modeTunRadio.checked = true;
    } else if (modeWanRadio) {
        modeWanRadio.checked = true;
    }

    syncSpeedTestControls();
    if (nodeId && activeSuiteTab === "ookla" && dstSel) {
        dstSel.value = "";
    }
}

function getGradeLabel(grade) {
    const map = {
        excellent: t("tunnels.speed_grade_excellent", {}, "EXCELLENT"),
        good: t("tunnels.speed_grade_good", {}, "GOOD"),
        fair: t("tunnels.speed_grade_fair", {}, "FAIR"),
        poor: t("tunnels.speed_grade_poor", {}, "POOR"),
    };
    return map[grade] || String(grade || "UNKNOWN").toUpperCase();
}

function renderTcpCard(title, data) {
    if (!data) {
        return `
        <div class="tun-speed-card is-muted">
            <div class="tun-speed-card-head"><span>${escapeHtml(title)}</span><span class="badge-muted">--</span></div>
            <div class="tun-speed-val font-mono ltr-mono">--</div>
            <div class="tun-speed-meta">${escapeHtml(t("tunnels.speed_not_tested", {}, "Not measured"))}</div>
        </div>`;
    }
    const mbps = Number(data.mbps || 0).toFixed(2);
    const bytesTxt = formatBytes(Number(data.bytes || 0));
    const streams = Number(data.streams || 1);
    return `
    <div class="tun-speed-card is-tcp">
        <div class="tun-speed-card-head">
            <span>${escapeHtml(title)}</span>
            <span class="tunnel-state-pill badge-up font-mono ltr-mono">${streams}x TCP</span>
        </div>
        <div class="tun-speed-val font-mono ltr-mono">${escapeHtml(mbps)} <small>Mbps</small></div>
        <div class="tun-speed-meta font-mono ltr-mono">${escapeHtml(bytesTxt)} · ${escapeHtml(String(data.elapsed_sec || "--"))}s</div>
    </div>`;
}

function renderUdpCard(title, data) {
    if (!data) {
        return `
        <div class="tun-speed-card is-muted">
            <div class="tun-speed-card-head"><span>${escapeHtml(title)}</span><span class="badge-muted">--</span></div>
            <div class="tun-speed-val font-mono ltr-mono">--</div>
            <div class="tun-speed-meta">${escapeHtml(t("tunnels.speed_not_tested", {}, "Not measured"))}</div>
        </div>`;
    }
    const mbps = Number(data.mbps || 0).toFixed(2);
    const loss = Number(data.loss_pct ?? 100);
    const jit = data.jitter_ms !== null && data.jitter_ms !== undefined ? `${data.jitter_ms} ms` : "--";
    const lossCls = loss >= 10 ? "badge-down" : (loss >= 2 ? "badge-warn" : "badge-up");
    return `
    <div class="tun-speed-card is-udp">
        <div class="tun-speed-card-head">
            <span>${escapeHtml(title)}</span>
            <span class="tunnel-state-pill ${lossCls} font-mono ltr-mono">Loss ${escapeHtml(loss.toFixed(1))}%</span>
        </div>
        <div class="tun-speed-val font-mono ltr-mono">${escapeHtml(mbps)} <small>Mbps</small></div>
        <div class="tun-speed-meta font-mono ltr-mono">Jitter ${escapeHtml(jit)} · ${escapeHtml(String(data.rx_pkts ?? 0))}/${escapeHtml(String(data.tx_pkts ?? 0))} pkts</div>
    </div>`;
}

function renderSpeedTestResults(res) {
    const pane = document.getElementById("spdResultsPane");
    if (!pane || !res) return;
    lastSpeedTestResult = res;

    const verdict = res.verdict || {};
    const grade = String(verdict.grade || "fair").toLowerCase();
    const gradeCls = grade === "excellent" || grade === "good" ? "is-ok" : (grade === "fair" ? "is-warn" : "is-fail");
    const rtt = res.rtt_ms || {};
    const rttText = rtt.avg !== undefined && rtt.avg !== null ? `${rtt.avg} ms (${rtt.min}–${rtt.max})` : "--";
    const modeLabel = res.mode === "tunnel"
        ? t("tunnels.speed_mode_tunnel", {}, "Through Tunnel")
        : t("tunnels.speed_mode_wan", {}, "Direct WAN");
    const pathMeta = `${modeLabel}${res.ifname ? ` · ${res.ifname}` : ""} · ${res.source_bind_ip || res.source_label} → ${res.target_ip}:${res.port}`;

    const insights = Array.isArray(verdict.insights) ? verdict.insights : [];
    const errors = Array.isArray(res.errors) ? res.errors : [];
    const notes = [...errors, ...insights];

    pane.innerHTML = `
    <div class="tun-speed-verdict ${gradeCls}">
        <div class="tun-speed-verdict-top">
            <div>
                <div class="tun-speed-verdict-label">${escapeHtml(t("tunnels.speed_quality_label", {}, "Link Quality Verdict"))}</div>
                <div class="tun-speed-verdict-path font-mono ltr-mono">${escapeHtml(pathMeta)}</div>
            </div>
            <div class="tun-speed-verdict-badges">
                <span class="tun-speed-rtt font-mono ltr-mono">RTT ${escapeHtml(rttText)}</span>
                <span class="tun-speed-grade-badge grade-${escapeHtml(grade)}">${escapeHtml(getGradeLabel(grade))}</span>
            </div>
        </div>
    </div>

    <div class="tun-speed-grid">
        ${renderTcpCard(t("tunnels.speed_tcp_up", {}, "TCP Upload (Iran → Kharej)"), res.tcp_upload)}
        ${renderTcpCard(t("tunnels.speed_tcp_down", {}, "TCP Download (Kharej → Iran)"), res.tcp_download)}
        ${renderUdpCard(t("tunnels.speed_udp_up", {}, "UDP Upload (Iran → Kharej)"), res.udp_upload)}
        ${renderUdpCard(t("tunnels.speed_udp_down", {}, "UDP Download (Kharej → Iran)"), res.udp_download)}
    </div>

    ${notes.length > 0 ? `<div class="tun-speed-insights">${notes.map(n => `<div>&bull; ${escapeHtml(n)}</div>`).join("")}</div>` : ""}

    <div class="tun-speed-result-actions">
        <button type="button" class="btn btn-secondary btn-xs" id="btnCopySpeedTestJson">${escapeHtml(t("tunnels.details_copy_json", {}, "Copy JSON"))}</button>
    </div>`;

    pane.style.display = "block";
    document.getElementById("btnCopySpeedTestJson")?.addEventListener("click", () => {
        copyJsonToClipboard(JSON.stringify(res, null, 2), t("tunnels.speed_copied", {}, "Speed test JSON copied!"));
    });
}

function pollPathJobAsync(jobId, pollToken) {
    return new Promise((resolve, reject) => {
        const stepEl = document.getElementById("spdJobStep");
        const logEl = document.getElementById("spdJobLogs");
        const modal = document.getElementById("tunnelSpeedTestModal");

        const tick = async (retryCount = 0) => {
            if (!document.documentElement.classList.contains("pre-auth")) return resolve({ authExpired: true });
            if (!modal || !modal.classList.contains("show") || activePollToken !== pollToken) return resolve({ cancelled: true });
            try {
                const res = await fetch(`${API_BASE}/tunnels/jobs/${encodeURIComponent(jobId)}`);
                if (res.status === 401 || !document.documentElement.classList.contains("pre-auth")) return resolve({ authExpired: true });
                if (!modal.classList.contains("show") || activePollToken !== pollToken) return resolve({ cancelled: true });
                const data = await res.json().catch(() => ({}));
                if (!res.ok || !data.ok || !data.job) {
                    const err = new Error(data.error || `Job lookup failed (HTTP ${res.status})`);
                    err.retryable = isTransientPollError(err, res, data);
                    throw err;
                }
                const job = data.job;
                if (logEl) {
                    logEl.innerHTML = (job.logs || []).map(l => `<div>&rsaquo; ${escapeHtml(l.msg)}</div>`).join("");
                    logEl.scrollTop = logEl.scrollHeight;
                }
                if (job.status === "running") {
                    if (stepEl) {
                        stepEl.className = "wiz-job-status is-run";
                        stepEl.innerHTML = `<span class="btn-spinner wiz-step-spinner"></span><span>${escapeHtml(`${t("tunnels.speed_running", {}, "Running benchmark")}: ${job.step}`)}</span>`;
                    }
                    activeJobTimer = setTimeout(() => tick(0), 750);
                    return;
                }
                if (job.status === "succeeded" && job.result) {
                    return resolve({ ok: true, result: job.result });
                }
                return reject(new Error(job.error || "Speed test failed"));
            } catch (err) {
                if (!document.documentElement.classList.contains("pre-auth")) return resolve({ authExpired: true });
                if (!modal.classList.contains("show") || activePollToken !== pollToken) return resolve({ cancelled: true });
                if (isTransientPollError(err) && retryCount < 12) {
                    activeJobTimer = setTimeout(() => tick(retryCount + 1), Math.min(3000, 900 + retryCount * 250));
                    return;
                }
                return reject(err);
            }
        };
        tick(0);
    });
}

function buildOoklaPayload(picked) {
    const rawSrv = String(document.getElementById("spdOoklaServerId")?.value || "").trim();
    const serverId = rawSrv ? (parseInt(rawSrv, 10) || 0) : 0;
    if (picked) {
        const { tun } = picked;
        return {
            iran: tun.iran,
            kharej: tun.kharej,
            server_id: serverId,
        };
    }
    const srcId = document.getElementById("spdSourceNode")?.value || "";
    const dstId = document.getElementById("spdTargetNode")?.value || "";
    const nodeIds = dstId && dstId !== srcId ? [srcId, dstId] : [srcId];
    return { node_ids: nodeIds, server_id: serverId };
}

async function handleSpeedTestSubmit(e) {
    e.preventDefault();
    const errBox = document.getElementById("spdErrorBox");
    const progPane = document.getElementById("spdProgressPane");
    const resPane = document.getElementById("spdResultsPane");
    const ooklaPane = document.getElementById("spdOoklaResultsPane");
    const stepEl = document.getElementById("spdJobStep");
    const logEl = document.getElementById("spdJobLogs");
    const runBtn = document.getElementById("btnRunSpeedTest");

    const showErr = msg => {
        if (errBox) {
            errBox.textContent = msg;
            errBox.style.display = "block";
        }
    };
    if (errBox) errBox.style.display = "none";

    const picked = getSelectedTunnel();
    const needPath = activeSuiteTab === "path" || activeSuiteTab === "both";
    const needOokla = activeSuiteTab === "ookla" || activeSuiteTab === "both";

    let pathPayload = null;
    if (needPath) {
        const runTcp = Boolean(document.getElementById("spdRunTcp")?.checked);
        const runUdp = Boolean(document.getElementById("spdRunUdp")?.checked);
        if (!runTcp && !runUdp) {
            showErr(t("tunnels.speed_err_proto", {}, "Select at least one protocol (TCP or UDP)."));
            return;
        }
        const mode = document.getElementById("spdModeTunnel")?.checked ? "tunnel" : "wan";
        const durationSec = parseInt(document.getElementById("spdDuration")?.value || "4", 10) || 4;
        const tcpStreams = parseInt(document.getElementById("spdTcpStreams")?.value || "4", 10) || 4;
        const udpMbps = parseInt(document.getElementById("spdUdpMbps")?.value || "50", 10) || 50;
        const rawPort = String(document.getElementById("spdPort")?.value || "").trim();
        const port = rawPort ? (parseInt(rawPort, 10) || 0) : 0;

        pathPayload = { mode, run_tcp: runTcp, run_udp: runUdp, duration_sec: durationSec, tcp_streams: tcpStreams, udp_mbps: udpMbps, port };
        if (picked) {
            const { tun } = picked;
            Object.assign(pathPayload, { protocol: tun.protocol, label: tun.label, mtu: tun.mtu, iran: tun.iran, kharej: tun.kharej });
        } else {
            const srcId = document.getElementById("spdSourceNode")?.value || "";
            const dstId = document.getElementById("spdTargetNode")?.value || "";
            if (!srcId || !dstId || srcId === dstId) {
                showErr(t("tunnels.speed_err_nodes", {}, "Choose two different registered servers."));
                return;
            }
            pathPayload.source_node_id = srcId;
            pathPayload.target_node_id = dstId;
        }
    }

    let ooklaPayload = null;
    if (needOokla) {
        ooklaPayload = buildOoklaPayload(picked);
        if (!picked && (!ooklaPayload.node_ids || ooklaPayload.node_ids.length === 0 || !ooklaPayload.node_ids[0])) {
            showErr(t("tunnels.ookla_err_node", {}, "Select at least one registered server."));
            return;
        }
    }

    stopActivePoll();
    lastSpeedTestResult = null;
    lastOoklaResult = null;
    if (resPane) { resPane.innerHTML = ""; resPane.style.display = "none"; }
    if (ooklaPane) { ooklaPane.innerHTML = ""; ooklaPane.style.display = "none"; }
    if (progPane) progPane.style.display = "block";
    if (logEl) logEl.innerHTML = "";
    if (stepEl) {
        stepEl.className = "wiz-job-status is-run";
        stepEl.innerHTML = `<span class="btn-spinner wiz-step-spinner"></span><span>${escapeHtml(t("tunnels.speed_queueing", {}, "Starting benchmark..."))}</span>`;
    }
    if (runBtn) {
        runBtn.disabled = true;
        runBtn.textContent = t("tunnels.speed_running_btn", {}, "Testing...");
    }

    const tok = `spd_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
    activePollToken = tok;
    const isCancelled = () => activePollToken !== tok || !document.getElementById("tunnelSpeedTestModal")?.classList.contains("show");
    const errors = [];

    try {
        // Run Path benchmark before Ookla so WAN saturation does not skew tunnel measurements.
        if (needPath && !isCancelled()) {
            try {
                const res = await fetch(`${API_BASE}/tunnels/speedtest`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(pathPayload),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok || !data.ok || !data.job_id) throw new Error(data.error || "Failed to start speed test");
                const out = await pollPathJobAsync(data.job_id, tok);
                if (out?.authExpired || out?.cancelled) return;
                if (out?.result) renderSpeedTestResults(out.result);
            } catch (err) {
                errors.push(err.message || "Path speed test failed");
            }
        }

        if (needOokla && !isCancelled()) {
            try {
                if (stepEl) {
                    stepEl.className = "wiz-job-status is-run";
                    stepEl.innerHTML = `<span class="btn-spinner wiz-step-spinner"></span><span>${escapeHtml(t("tunnels.ookla_running", {}, "Running official Ookla Speedtest on servers..."))}</span>`;
                }
                const out = await runOoklaSpeedtestJob(ooklaPayload, {
                    isCancelled,
                    onProgress: job => {
                        if (logEl) {
                            const extra = (job.logs || []).map(l => `<div>&rsaquo; ${escapeHtml(l.msg)}</div>`).join("");
                            logEl.innerHTML = extra;
                            logEl.scrollTop = logEl.scrollHeight;
                        }
                    },
                });
                if (out?.authExpired || out?.cancelled) return;
                if (out?.result) {
                    lastOoklaResult = out.result;
                    renderOoklaResults(ooklaPane, out.result);
                }
            } catch (err) {
                errors.push(err.message || "Ookla Speedtest failed");
            }
        }

        if (isCancelled()) return;
        if (errors.length > 0 && !lastSpeedTestResult && !lastOoklaResult) {
            throw new Error(errors.join(" · "));
        }
        if (stepEl) {
            if (errors.length > 0) {
                stepEl.className = "wiz-job-status is-warn";
                stepEl.innerHTML = `<span>${escapeHtml(errors.join(" · "))}</span>`;
            } else {
                stepEl.className = "wiz-job-status is-ok";
                stepEl.innerHTML = `<span>${escapeHtml(t("tunnels.speed_done", {}, "Speed test completed"))}</span>`;
            }
        }
    } catch (err) {
        if (stepEl) {
            stepEl.className = "wiz-job-status is-err";
            stepEl.innerHTML = `<span>${escapeHtml(`${t("tunnels.speed_failed", {}, "Speed test failed")}: ${err.message || "Unknown error"}`)}</span>`;
        }
        showErr(err.message || "Speed test failed");
    } finally {
        if (activePollToken === tok) activePollToken = "";
        if (runBtn) {
            runBtn.disabled = false;
            runBtn.textContent = (lastSpeedTestResult || lastOoklaResult)
                ? t("tunnels.speed_rerun_btn", {}, "Run Again")
                : t("tunnels.speed_run_btn", {}, "Start Speed Test");
        }
    }
}

export function initTunnelSpeedTestModal() {
    if (initialized) return;
    initialized = true;

    document.getElementById("btnCloseTunnelSpeedTest")?.addEventListener("click", closeTunnelSpeedTestModal);
    document.getElementById("btnCancelTunnelSpeedTest")?.addEventListener("click", closeTunnelSpeedTestModal);
    document.getElementById("spdTargetSelect")?.addEventListener("change", syncSpeedTestControls);
    document.getElementById("tunnelSpeedTestForm")?.addEventListener("submit", handleSpeedTestSubmit);
    document.querySelectorAll("[data-spd-tab]").forEach(btn => {
        btn.addEventListener("click", () => setSuiteTab(btn.getAttribute("data-spd-tab")));
    });

    if (typeof window !== "undefined") {
        window.addEventListener("xfwd:auth-expired", stopActivePoll);
    }
    onLanguageChanged(() => {
        if (!document.getElementById("tunnelSpeedTestModal")?.classList.contains("show")) return;
        if (lastSpeedTestResult) renderSpeedTestResults(lastSpeedTestResult);
        if (lastOoklaResult) renderOoklaResults(document.getElementById("spdOoklaResultsPane"), lastOoklaResult);
        syncSpeedTestControls();
    });
}

export function openTunnelSpeedTestModal({ tunnels = [], nodes = [], idx = -1, tab = "", nodeId = "" } = {}) {
    initTunnelSpeedTestModal();
    stateTunnels = Array.isArray(tunnels) ? tunnels : [];
    stateNodes = Array.isArray(nodes) ? nodes : [];

    const initialTab = tab || (nodeId ? "ookla" : "path");
    const minNodes = initialTab === "ookla" ? 1 : 2;
    if (stateNodes.length < minNodes) {
        showToast(t("tunnels.speed_need_two_nodes", {}, "At least 2 registered server nodes are required to run a speed test."), "warning");
        return;
    }

    stopActivePoll();
    lastSpeedTestResult = null;
    lastOoklaResult = null;
    const progPane = document.getElementById("spdProgressPane");
    const resPane = document.getElementById("spdResultsPane");
    const ooklaPane = document.getElementById("spdOoklaResultsPane");
    const errBox = document.getElementById("spdErrorBox");
    const runBtn = document.getElementById("btnRunSpeedTest");
    if (progPane) progPane.style.display = "none";
    if (resPane) { resPane.innerHTML = ""; resPane.style.display = "none"; }
    if (ooklaPane) { ooklaPane.innerHTML = ""; ooklaPane.style.display = "none"; }
    if (errBox) errBox.style.display = "none";
    if (runBtn) runBtn.textContent = t("tunnels.speed_run_btn", {}, "Start Speed Test");

    setSuiteTab(initialTab);
    populateSelectors({ idx, nodeId });
    document.getElementById("tunnelSpeedTestModal")?.classList.add("show");
}

export function closeTunnelSpeedTestModal() {
    stopActivePoll();
    document.getElementById("tunnelSpeedTestModal")?.classList.remove("show");
}
