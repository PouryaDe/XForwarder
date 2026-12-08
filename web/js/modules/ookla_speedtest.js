// ============================================================================
// XForwarder Web UI - Official Ookla Server Speedtest UI & Job Runner
// ============================================================================

import { API_BASE } from "./api.js";
import { escapeHtml, copyJsonToClipboard, copyText } from "./utils.js";
import { t } from "./i18n.js";

function isSafeOoklaUrl(url) {
    return typeof url === "string" && /^https?:\/\/([a-z0-9-]+\.)*speedtest\.net\/[^\s"'<>]*$/i.test(url.trim());
}

function calcSpeedBarPct(mbps) {
    const v = Number(mbps || 0);
    if (!Number.isFinite(v) || v <= 0) return 4;
    // Log scale maps 10 Mbps..2500 Mbps smoothly to 18%..100% bar width
    return Math.min(100, Math.max(8, Math.round((Math.log10(v + 1) / Math.log10(2501)) * 100)));
}

function isRetryableOoklaErr(err, res = null, data = null) {
    if (res && [400, 401, 403, 404].includes(res.status)) return false;
    if (data && data.ok === false && res && res.status < 500) return false;
    if (res && res.status >= 500) return true;
    const msg = String(err?.message || "").toLowerCase();
    return err?.name === "TypeError" || err?.name === "TimeoutError" || msg.includes("network") || msg.includes("failed to fetch") || msg.includes("timed out");
}

/**
 * Starts an async /api/tunnels/ookla job and polls until completion or cancellation.
 */
export async function runOoklaSpeedtestJob(payload, { onProgress, isCancelled } = {}) {
    const startRes = await fetch(`${API_BASE}/tunnels/ookla`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
    });
    const startData = await startRes.json().catch(() => ({}));
    if (!startRes.ok || !startData.ok || !startData.job_id) {
        throw new Error(startData.error || "Failed to start Ookla Speedtest");
    }

    const jobId = startData.job_id;
    let retries = 0;
    const deadline = Date.now() + 190000;

    while (Date.now() < deadline) {
        await new Promise(r => setTimeout(r, 850));
        if (!document.documentElement.classList.contains("pre-auth")) {
            return { authExpired: true };
        }
        if (typeof isCancelled === "function" && isCancelled()) {
            return { cancelled: true };
        }
        try {
            const res = await fetch(`${API_BASE}/tunnels/jobs/${encodeURIComponent(jobId)}`);
            if (res.status === 401 || !document.documentElement.classList.contains("pre-auth")) {
                return { authExpired: true };
            }
            const data = await res.json().catch(() => ({}));
            if (!res.ok || !data.ok || !data.job) {
                const err = new Error(data.error || `Ookla job status failed (HTTP ${res.status})`);
                err.retryable = isRetryableOoklaErr(err, res, data);
                throw err;
            }
            retries = 0;
            const job = data.job;
            if (typeof onProgress === "function") onProgress(job);
            if (job.status === "succeeded") return { ok: true, result: job.result, job };
            if (job.status === "failed") {
                const failErr = new Error(job.error || "Ookla Speedtest failed");
                failErr.retryable = false;
                throw failErr;
            }
        } catch (err) {
            if (isRetryableOoklaErr(err) && retries < 12) {
                retries += 1;
                await new Promise(r => setTimeout(r, Math.min(3000, 900 + retries * 250)));
                continue;
            }
            throw err;
        }
    }
    throw new Error("Ookla Speedtest timed out");
}

function renderSingleServerCard(srv) {
    const roleLabel = srv.role === "source"
        ? t("tunnels.role_iran", {}, "Iran / Relay")
        : (srv.role === "target" ? t("tunnels.role_kharej", {}, "Kharej / Exit") : t("tunnels.ookla_server_role", {}, "Server"));

    if (!srv.ok) {
        return `
        <div class="ookla-server-card is-fail">
            <div class="ookla-card-head">
                <div>
                    <span class="ookla-role-pill">${escapeHtml(roleLabel)}</span>
                    <strong class="ookla-srv-title">${escapeHtml(srv.label || srv.node_id)}</strong>
                </div>
                <span class="tunnel-state-pill badge-down">ERROR</span>
            </div>
            <div class="ookla-err-msg">${escapeHtml(srv.error || "Ookla speedtest failed")}</div>
        </div>`;
    }

    const dlMbps = Number(srv.download_mbps || 0).toFixed(2);
    const ulMbps = Number(srv.upload_mbps || 0).toFixed(2);
    const dlPct = calcSpeedBarPct(srv.download_mbps);
    const ulPct = calcSpeedBarPct(srv.upload_mbps);
    const pingTxt = srv.ping_ms !== null && srv.ping_ms !== undefined ? `${srv.ping_ms} ms` : "--";
    const jitTxt = srv.jitter_ms !== null && srv.jitter_ms !== undefined ? `${srv.jitter_ms} ms` : "--";
    const lossTxt = srv.packet_loss_pct !== null && srv.packet_loss_pct !== undefined ? `${srv.packet_loss_pct}%` : null;
    const testSrv = srv.server || {};
    const testLoc = [testSrv.name, testSrv.location, testSrv.country].filter(Boolean).join(" · ");
    const safeUrl = isSafeOoklaUrl(srv.result_url) ? srv.result_url : "";
    const ispMeta = [srv.isp, srv.external_ip].filter(Boolean).join(" · ");

    return `
    <div class="ookla-server-card is-ok">
        <div class="ookla-card-head">
            <div class="ookla-head-info">
                <div class="ookla-head-top">
                    <span class="ookla-role-pill">${escapeHtml(roleLabel)}</span>
                    <strong class="ookla-srv-title" title="${escapeHtml(srv.label || srv.node_id)}">${escapeHtml(srv.label || srv.node_id)}</strong>
                </div>
                ${ispMeta ? `<div class="ookla-isp-meta font-mono ltr-mono" title="${escapeHtml(ispMeta)}">${escapeHtml(ispMeta)}</div>` : ""}
            </div>
            <span class="tunnel-state-pill badge-up">OOKLA</span>
        </div>

        <div class="ookla-gauges">
            <div class="ookla-gauge is-dl">
                <div class="ookla-gauge-head">
                    <span class="ookla-gauge-label">&darr; ${escapeHtml(t("tunnels.ookla_download", {}, "Download"))}</span>
                    <span class="ookla-gauge-val font-mono ltr-mono">${escapeHtml(dlMbps)} <small>Mbps</small></span>
                </div>
                <div class="ookla-bar-track"><span class="ookla-bar-fill is-dl" style="width:${dlPct}%"></span></div>
            </div>
            <div class="ookla-gauge is-ul">
                <div class="ookla-gauge-head">
                    <span class="ookla-gauge-label">&uarr; ${escapeHtml(t("tunnels.ookla_upload", {}, "Upload"))}</span>
                    <span class="ookla-gauge-val font-mono ltr-mono">${escapeHtml(ulMbps)} <small>Mbps</small></span>
                </div>
                <div class="ookla-bar-track"><span class="ookla-bar-fill is-ul" style="width:${ulPct}%"></span></div>
            </div>
        </div>

        <div class="ookla-metrics-row font-mono ltr-mono">
            <span class="ookla-metric-chip"><strong>Ping</strong> ${escapeHtml(pingTxt)}</span>
            <span class="ookla-metric-chip"><strong>Jitter</strong> ${escapeHtml(jitTxt)}</span>
            ${lossTxt !== null ? `<span class="ookla-metric-chip"><strong>Loss</strong> ${escapeHtml(lossTxt)}</span>` : ""}
        </div>

        <div class="ookla-card-footer">
            <span class="ookla-test-srv" title="${escapeHtml(testLoc)}">${escapeHtml(testLoc || t("tunnels.ookla_auto_srv", {}, "Auto Ookla Server"))}</span>
            ${safeUrl ? `
            <div class="ookla-link-actions">
                <a href="${escapeHtml(safeUrl)}" target="_blank" rel="noopener noreferrer" class="ookla-link-pill">
                    <span>${escapeHtml(t("tunnels.ookla_view_link", {}, "Result Link"))}</span>
                    <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>
                </a>
                <button type="button" class="btn btn-ghost-subtle btn-xs ookla-copy-url-btn" data-ookla-url="${escapeHtml(safeUrl)}" title="${escapeHtml(t("tunnels.ookla_copy_link", {}, "Copy Result Link"))}">
                    <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
                </button>
            </div>` : ""}
        </div>
    </div>`;
}

/**
 * Renders the user-friendly Ookla server speedtest comparison cards inside containerEl.
 */
export function renderOoklaResults(containerEl, data) {
    if (!containerEl || !data || !Array.isArray(data.servers)) return;
    const servers = data.servers;
    const isSingle = servers.length === 1;

    containerEl.innerHTML = `
    <div class="ookla-section-head">
        <div class="ookla-section-title-wrap">
            <span class="ookla-brand-dot"></span>
            <h4 class="ookla-section-title">${escapeHtml(t("tunnels.ookla_results_title", {}, "Server Internet Speed (Speedtest by Ookla)"))}</h4>
        </div>
        <button type="button" class="btn btn-secondary btn-xs" id="btnCopyOoklaJson">${escapeHtml(t("tunnels.details_copy_json", {}, "Copy JSON"))}</button>
    </div>
    <div class="ookla-cards-grid ${isSingle ? "is-single" : ""}">
        ${servers.map(renderSingleServerCard).join("")}
    </div>`;

    containerEl.style.display = "block";
    containerEl.querySelectorAll(".ookla-copy-url-btn").forEach(btn => {
        btn.addEventListener("click", () => {
            const url = btn.getAttribute("data-ookla-url") || "";
            if (url) copyText(url, btn);
        });
    });
    document.getElementById("btnCopyOoklaJson")?.addEventListener("click", () => {
        copyJsonToClipboard(JSON.stringify(data, null, 2), t("tunnels.ookla_copied", {}, "Ookla Speedtest JSON copied!"));
    });
}
