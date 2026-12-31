// ============================================================================
// XForwarder Web UI - n8n-Inspired Workflow Canvas & Topology Inspector
// ============================================================================

import { escapeHtml, compareNatural, formatBytes } from "./utils.js";
import { t, onLanguageChanged } from "./i18n.js";

let isCanvasLoading = false;
let selectedItem = null; // { kind: "tunnel" | "node" | "unreg", id: string }
let hoveredItem = null;
let lastState = { nodes: [], tunnels: [], nodeErrors: {}, protoMeta: {} };
let lastLayout = null;
let actionHandlers = {};
let resizeObserver = null;
let redrawRaf = 0;
let wireAnimRaf = 0;
let wireAnimEndTs = 0;
let recentEnteringTunnelKeys = new Set();
const SVG_NS = "http://www.w3.org/2000/svg";

/** Cancels any active 60fps wire tracking animation loop. */
export function cancelWireAnimation() {
    if (wireAnimRaf) {
        cancelAnimationFrame(wireAnimRaf);
        wireAnimRaf = 0;
    }
    wireAnimEndTs = 0;
}

/** Continuously redraws SVG Bezier wires at 60fps during layout enter/exit transitions. */
export function animateWiresForDuration(durationMs = 260) {
    const now = typeof performance !== "undefined" ? performance.now() : Date.now();
    wireAnimEndTs = Math.max(wireAnimEndTs, now + Math.max(60, Number(durationMs) || 260));
    if (wireAnimRaf) return;
    const step = ts => {
        drawCanvasWires();
        const curr = typeof ts === "number" ? ts : (typeof performance !== "undefined" ? performance.now() : Date.now());
        if (curr < wireAnimEndTs) {
            wireAnimRaf = requestAnimationFrame(step);
        } else {
            wireAnimRaf = 0;
            drawCanvasWires();
        }
    };
    wireAnimRaf = requestAnimationFrame(step);
}

/** Triggers a non-layout-shifting completion or warning halo pulse on a canvas card. */
export function flashCanvasEntity(kind, id, tone = "ok") {
    if (!kind || !id) return;
    const stage = document.getElementById("n8nFlowStage");
    if (!stage) return;
    const escKind = CSS.escape(String(kind));
    const escId = CSS.escape(String(id));
    const flashCls = tone === "warn" ? "xfwd-flash-warn" : "xfwd-flash-ok";
    stage.querySelectorAll(`.n8n-node[data-entity-kind="${escKind}"][data-entity-id="${escId}"]`).forEach(el => {
        el.classList.remove("xfwd-flash-ok", "xfwd-flash-warn");
        void el.offsetWidth;
        el.classList.add(flashCls);
        const clearFlash = () => el.classList.remove("xfwd-flash-ok", "xfwd-flash-warn");
        el.addEventListener("animationend", clearFlash, { once: true });
        setTimeout(clearFlash, 750);
    });
}

const PROTO_ICONS = {
    ipip_fou: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>`,
    gre_fou: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2L2 7l10 5 10-5-10-5z"/><path d="M2 17l10 5 10-5"/><path d="M2 12l10 5 10-5"/></svg>`,
    esp_direct: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>`,
    tcp_tun: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg>`,
    udp_rotate: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/></svg>`,
    bpf_tun: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/><line x1="9" y1="1" x2="9" y2="4"/><line x1="15" y1="1" x2="15" y2="4"/><line x1="9" y1="20" x2="9" y2="23"/><line x1="15" y1="20" x2="15" y2="23"/></svg>`,
    backhaul: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 17l6-6-6-6"/><path d="M12 19h8"/></svg>`,
    none_tun: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 7h16M4 17h16"/><circle cx="8" cy="7" r="2"/><circle cx="16" cy="17" r="2"/><path d="M8 9v6a2 2 0 0 0 2 2h4"/></svg>`,
    dagger_dcpi: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2L4 6v6c0 5.5 3.4 10 8 10s8-4.5 8-10V6l-8-4z"/><path d="M9 12l2 2 4-4"/></svg>`,
    xhttp_split: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 19V5"/><polyline points="5 12 12 5 19 12"/><path d="M4 21h16"/></svg>`,
};

const SERVER_ICON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="3" width="20" height="7" rx="2"/><rect x="2" y="14" width="20" height="7" rx="2"/><line x1="6" y1="6.5" x2="6.01" y2="6.5"/><line x1="6" y1="17.5" x2="6.01" y2="17.5"/></svg>`;
const UNREG_ICON = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/><path d="M3.6 9h16.8"/><path d="M3.6 15h16.8"/><path d="M12 3a14 14 0 0 0 0 18"/><path d="M12 3a14 14 0 0 1 0 18"/></svg>`;
const PLUS_ICON_SM = `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.75" stroke-linecap="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>`;
const PLUS_ICON_MD = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>`;
const SPECS_ICON_SM = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg>`;
const SSH_ICON_SM = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>`;

/** Recursively strips sensitive credentials (PSK, shared secrets, private keys) before UI export. */
function stripSecretFields(value) {
    if (Array.isArray(value)) return value.map(stripSecretFields);
    if (value && typeof value === "object") {
        const clean = {};
        for (const [k, v] of Object.entries(value)) {
            if (/psk|secret|password|private_key/i.test(k)) continue;
            clean[k] = stripSecretFields(v);
        }
        return clean;
    }
    return value;
}

/**
 * Normalizes complete technical configuration and live endpoint specs for any tunnel protocol
 * so the Canvas node, Inspector bar, Grid cards, and Details modal stay consistent without duplication.
 */
export function buildTunnelSpecModel(tun, nodeLookup = null) {
    const ir = tun?.iran || null;
    const kh = tun?.kharej || null;
    const proto = String(tun?.protocol || ir?.protocol || kh?.protocol || "ipip_fou");
    const resolveNode = id => {
        if (!id) return null;
        if (typeof nodeLookup === "function") return nodeLookup(id);
        if (nodeLookup instanceof Map) return nodeLookup.get(id) || null;
        return lastState.nodes.find(n => n.id === id) || null;
    };

    const irNode = ir ? resolveNode(ir.node_id) : null;
    const khNode = kh ? resolveNode(kh.node_id) : null;
    const irLabel = ir ? (irNode?.label || ir.node_label || ir.node_id) : (kh?.remote_real || t("tunnels.unpaired_side", {}, "External / Unpaired"));
    const khLabel = kh ? (khNode?.label || kh.node_label || kh.node_id) : (ir?.remote_real || t("tunnels.unpaired_side", {}, "External / Unpaired"));
    const tunnelId = ir?.id || kh?.id || tun?.tunnel_id || "";
    const ifname = ir?.ifname || kh?.ifname || "--";
    const mtu = tun?.mtu || ir?.mtu || kh?.mtu || "--";
    const subnet = tun?.subnet_prefix ? `${tun.subnet_prefix}.0/30` : "--";
    const port = tun?.port || ir?.port || kh?.port || "";

    const irReal = String(ir?.local_real || kh?.remote_real || "").trim();
    const khReal = String(kh?.local_real || ir?.remote_real || "").trim();
    // Always orient spoof IPs by Iran/Kharej role even on unpaired Kharej-only endpoints
    const irSpoof = String(ir?.local_spoof || kh?.remote_spoof || (ir ? tun?.local_spoof : "") || "").trim();
    const khSpoof = String(kh?.local_spoof || ir?.remote_spoof || tun?.remote_spoof || "").trim();
    const hasCustomIrSpoof = Boolean(irSpoof && irReal && irSpoof !== irReal);
    const hasCustomKhSpoof = Boolean(khSpoof && khReal && khSpoof !== khReal);
    const hasSpoof = hasCustomIrSpoof || hasCustomKhSpoof;
    const isHalfSpoof = hasCustomKhSpoof && !hasCustomIrSpoof;

    const specs = [];
    const chips = [{ text: `MTU ${mtu}`, tone: "neutral" }];

    if (proto === "xhttp_split") {
        const pubPort = tun?.public_port || ir?.public_port || 443;
        const dlPort = Number(tun?.download_port || kh?.download_port || ir?.download_port || 8445);
        const upDom = String(tun?.upload_domain || ir?.upload_domain || "").trim();
        const dlDom = String(tun?.download_domain || ir?.download_domain || kh?.download_domain || "").trim();
        const dlTls = String(tun?.download_tls_name || ir?.download_tls_name || kh?.download_tls_name || "").trim();
        const routePath = String(tun?.route_path || ir?.route_path || kh?.route_path || "/xhttp");
        const target = String(tun?.inbound_target || kh?.inbound_target || "127.0.0.1:19101");
        const maxAge = Number(tun?.max_age ?? ir?.max_age ?? 60);
        const prewarm = (tun?.prewarm ?? ir?.prewarm ?? true) !== false;
        const maxStreams = Number(tun?.max_streams ?? ir?.max_streams ?? 0);
        const frontCidrs = String(tun?.front_cidrs || ir?.front_cidrs || kh?.front_cidrs || "").trim();
        const upBytes = Number(tun?.upload_bytes ?? ir?.upload_bytes ?? kh?.upload_bytes ?? 0);
        const dlBytes = Number(tun?.download_bytes ?? kh?.download_bytes ?? ir?.download_bytes ?? 0);
        const actStreams = Number(tun?.active_streams ?? ((Number(ir?.active_streams || 0) + Number(kh?.active_streams || 0)) || 0));

        chips.push({ text: `HTTPS :${pubPort} → H2 :${port || 9443} / DL :${dlPort}`, tone: "accent" });
        chips.push({ text: routePath, tone: "neutral" });
        if (upBytes > 0 || dlBytes > 0) {
            chips.push({ text: `↓${formatBytes(dlBytes)} ↑${formatBytes(upBytes)}`, tone: "neutral" });
        }
        if (maxAge > 0) chips.push({ text: `MaxAge ${maxAge}s`, tone: "neutral" });
        if (prewarm) chips.push({ text: "Prewarm", tone: "neutral" });

        specs.push(
            { key: "upload_domain", label: t("tunnels.wiz_xhttp_upload_domain", {}, "Iran Upload Domain"), value: upDom || (irReal ? `${irReal}:${pubPort}` : "--"), mono: true },
            { key: "public_port", label: t("tunnels.wiz_xhttp_public_port", {}, "Iran Public HTTPS Port"), value: `TCP ${pubPort}`, mono: true },
            { key: "port", label: t("tunnels.wiz_port", {}, "Backhaul mTLS Port"), value: `TCP ${port || 9443}`, mono: true },
            { key: "download_domain", label: t("tunnels.wiz_xhttp_download_domain", {}, "Kharej Download Domain"), value: dlDom || khReal || "--", mono: true },
            { key: "download_port", label: t("tunnels.wiz_xhttp_download_port", {}, "Kharej Download HTTPS Port"), value: `TCP ${dlPort}`, mono: true },
            { key: "download_tls_name", label: t("tunnels.wiz_xhttp_download_tls", {}, "Download TLS SNI"), value: dlTls || dlDom || "--", mono: true },
            { key: "route_path", label: t("tunnels.wiz_xhttp_route_path", {}, "XHTTP Route Path"), value: routePath, mono: true },
            { key: "inbound_target", label: t("tunnels.wiz_xhttp_inbound_target", {}, "Kharej Local Target"), value: target, mono: true },
            { key: "traffic", label: t("overview.xhttp_traffic", {}, "Traffic (DL / UL)"), value: `↓ ${formatBytes(dlBytes)} · ↑ ${formatBytes(upBytes)} (${actStreams} streams)`, mono: true },
            { key: "max_age", label: t("tunnels.wiz_xhttp_max_age", {}, "Backhaul Max-Age"), value: maxAge > 0 ? `${maxAge}s` : t("tunnels.spec_disabled", {}, "Disabled"), mono: maxAge > 0 },
            { key: "prewarm", label: t("tunnels.wiz_xhttp_prewarm", {}, "H2 Pool Pre-Warm"), value: prewarm ? t("tunnels.spec_enabled", {}, "Enabled") : t("tunnels.spec_disabled", {}, "Disabled"), mono: false },
            { key: "max_streams", label: t("tunnels.wiz_xhttp_max_streams", {}, "Max Streams"), value: maxStreams > 0 ? String(maxStreams) : "Unlimited", mono: true },
        );
        if (frontCidrs) {
            specs.push({ key: "front_cidrs", label: t("tunnels.wiz_xhttp_front_cidrs", {}, "Allowed Front CIDRs"), value: frontCidrs, mono: true });
        }
    } else if (proto === "backhaul") {
        const enc = String(tun?.encapsulation || ir?.encapsulation || kh?.encapsulation || "ipx").toLowerCase();
        const ipxProf = String(tun?.ipx_profile || ir?.ipx_profile || kh?.ipx_profile || "udp").toUpperCase();
        const dirMode = String(tun?.direction || ir?.direction || kh?.direction || "direct").toLowerCase();
        chips.push({ text: enc === "ipx" ? `IPX · ${ipxProf}` : `TCP :${port || 8443}`, tone: "accent" });
        chips.push({ text: dirMode === "reverse" ? "⇄ Reverse" : "→ Direct", tone: dirMode === "reverse" ? "accent" : "neutral" });
        if (hasSpoof) chips.push({ text: isHalfSpoof ? `Half-Spoof ${khSpoof}` : "Spoof", tone: "accent" });
        specs.push(
            { key: "encap", label: "Encapsulation", value: enc === "ipx" ? `IPX (${ipxProf})` : "TCP (BHC4)", mono: true },
            { key: "direction", label: t("tunnels.wiz_direction", {}, "Connection Direction"), value: dirMode === "reverse" ? "Reverse (Kharej → Iran)" : "Direct (Iran → Kharej)", mono: false },
            { key: "port", label: t("tunnels.wiz_port", {}, "Transport Port"), value: enc === "tcp" && port ? `TCP ${port}` : "Raw IPX", mono: true },
        );
    } else if (proto === "dagger_dcpi") {
        const ipxMode = String(tun?.ipx_mode || ir?.ipx_mode || kh?.ipx_mode || "icmp").toLowerCase();
        const dcpiOn = Boolean(tun?.dcpi_mode ?? ir?.dcpi_mode ?? kh?.dcpi_mode ?? true);
        const dirMode = String(tun?.direction || ir?.direction || kh?.direction || "direct").toLowerCase();
        const usesPort = ipxMode === "udp" || ipxMode === "tcp" || ipxMode === "bip";
        const irV6 = tun?.iran_public_ipv6 || ir?.local_v6 || kh?.remote_v6 || "";
        const khV6 = tun?.kharej_public_ipv6 || kh?.local_v6 || ir?.remote_v6 || "";

        chips.push({ text: usesPort && port ? `DX · ${ipxMode.toUpperCase()} :${port}` : `DX · ${ipxMode.toUpperCase()}`, tone: "accent" });
        chips.push({ text: dcpiOn ? "DCPI Mask" : "Plain IPX", tone: "neutral" });
        chips.push({ text: dirMode === "reverse" ? "⇄ Reverse" : "→ Direct", tone: dirMode === "reverse" ? "accent" : "neutral" });
        if (ipxMode !== "proto58" && hasSpoof) chips.push({ text: isHalfSpoof ? `Half-Spoof ${khSpoof}` : "Spoof", tone: "accent" });

        specs.push(
            { key: "ipx_mode", label: t("tunnels.wiz_dcpi_mode", {}, "DCPI Outer Mode"), value: ipxMode.toUpperCase(), mono: true },
            { key: "dcpi_mode", label: t("tunnels.wiz_dcpi_mask", {}, "DCPI Stream Mask"), value: dcpiOn ? t("tunnels.dcpi_mask_on", {}, "Enabled (SHA-256 XOR)") : t("tunnels.dcpi_mask_off", {}, "Disabled (Plain IPX AEAD)"), mono: false },
            { key: "direction", label: t("tunnels.wiz_direction", {}, "Connection Direction"), value: dirMode === "reverse" ? "Reverse (Kharej → Iran)" : "Direct (Iran → Kharej)", mono: false },
        );
        if (usesPort) {
            specs.push({ key: "port", label: t("tunnels.wiz_port", {}, "Transport Port"), value: port ? `${ipxMode.toUpperCase()} ${port}` : "--", mono: true });
        } else if (ipxMode === "proto58") {
            specs.push(
                { key: "iran_public_ipv6", label: t("tunnels.spec_iran_ipv6", {}, "Iran Public IPv6"), value: irV6 || "--", mono: true },
                { key: "kharej_public_ipv6", label: t("tunnels.spec_kharej_ipv6", {}, "Kharej Public IPv6"), value: khV6 || "--", mono: true },
            );
        }
    } else if (proto === "none_tun") {
        const ipxProf = String(tun?.ipx_profile || ir?.ipx_profile || kh?.ipx_profile || "tcp").toUpperCase();
        const dirMode = String(tun?.direction || ir?.direction || kh?.direction || "direct").toLowerCase();
        const encOn = Boolean(tun?.encrypt ?? ir?.encrypt ?? kh?.encrypt ?? false);
        const algName = String(tun?.algorithm || ir?.algorithm || kh?.algorithm || "aes-256-gcm").toUpperCase();
        const hp = Number(tun?.health_port ?? ir?.health_port ?? kh?.health_port ?? 53);
        chips.push({ text: `Raw IPX · ${ipxProf}:${port || 443}`, tone: "accent" });
        chips.push({ text: encOn ? algName : "0B Raw", tone: "neutral" });
        chips.push({ text: dirMode === "reverse" ? "⇄ Reverse" : "→ Direct", tone: dirMode === "reverse" ? "accent" : "neutral" });
        if (hasSpoof) chips.push({ text: isHalfSpoof ? `Half-Spoof ${khSpoof}` : "Spoof", tone: "accent" });
        specs.push(
            { key: "ipx_profile", label: t("tunnels.wiz_nt_profile", {}, "Raw IPX Profile"), value: `${ipxProf} :${port || 443}`, mono: true },
            { key: "encrypt", label: t("tunnels.wiz_nt_encrypt", {}, "Payload Encryption"), value: encOn ? `${algName} (PSK)` : "Raw 0B Overhead (Plaintext)", mono: false },
            { key: "health_port", label: t("tunnels.wiz_nt_health_port", {}, "Health UDP Port"), value: hp > 0 ? `UDP ${hp}` : t("tunnels.spec_disabled", {}, "Disabled"), mono: true },
            { key: "direction", label: t("tunnels.wiz_direction", {}, "Connection Direction"), value: dirMode === "reverse" ? "Reverse (Kharej → Iran)" : "Direct (Iran → Kharej)", mono: false },
        );
    } else if (proto === "bpf_tun") {
        const carrier = String(tun?.carrier || ir?.carrier || kh?.carrier || "esp-slim").toLowerCase();
        const dirMode = String(tun?.direction || ir?.direction || kh?.direction || "direct").toLowerCase();
        const sni = String(tun?.sni || ir?.sni || kh?.sni || "dl.google.com").trim();
        const carrierChips = {
            "esp-slim": "esp-slim · 28B",
            "quic-udp": `quic-udp :${port || 8443} · 33B`,
            "fake-tcp": `fake-tcp :${port || 4433} · 45B`,
        };
        chips.push({ text: carrierChips[carrier] || carrier, tone: "accent" });
        chips.push({ text: dirMode === "reverse" ? "⇄ Reverse" : "→ Direct", tone: dirMode === "reverse" ? "accent" : "neutral" });
        if (hasSpoof) chips.push({ text: isHalfSpoof ? `Half-Spoof ${khSpoof}` : "Spoof", tone: "accent" });
        specs.push(
            { key: "carrier", label: t("tunnels.wiz_bpf_carrier", {}, "BPF-TUN Carrier"), value: carrier, mono: true },
            { key: "direction", label: t("tunnels.wiz_direction", {}, "Connection Direction"), value: dirMode === "reverse" ? "Reverse (Kharej → Iran)" : "Direct (Iran → Kharej)", mono: false },
            { key: "port", label: t("tunnels.wiz_port", {}, "Transport Port"), value: carrier === "esp-slim" ? "Raw IP Proto 50" : `${carrier === "fake-tcp" ? "TCP" : "UDP"} ${port || (carrier === "fake-tcp" ? 4433 : 8443)}`, mono: true },
        );
        if (carrier === "fake-tcp") {
            specs.push({ key: "sni", label: t("tunnels.wiz_bpf_sni", {}, "FakeTCP TLS SNI"), value: sni, mono: true });
        }
    } else if (proto === "udp_rotate") {
        const rotBytes = tun?.rotate_bytes ?? ir?.rotate_bytes ?? kh?.rotate_bytes ?? 16384;
        const rotPkts = tun?.rotate_pkts ?? ir?.rotate_pkts ?? kh?.rotate_pkts ?? 20;
        const rotMs = tun?.rotate_ms ?? ir?.rotate_ms ?? kh?.rotate_ms ?? 1500;
        const raceSmall = tun?.race_small ?? ir?.race_small ?? kh?.race_small ?? 2;
        const obfs = String(tun?.obfs || ir?.obfs || kh?.obfs || "xor").toLowerCase();
        const dirMode = String(tun?.direction || ir?.direction || kh?.direction || "direct").toLowerCase();
        if (port) chips.push({ text: `UDP :${port}`, tone: "accent" });
        chips.push({ text: dirMode === "reverse" ? "⇄ Reverse" : "→ Direct", tone: dirMode === "reverse" ? "accent" : "neutral" });
        chips.push({ text: `Rot ${Math.round(rotBytes / 1024)}KB/${rotPkts}p`, tone: "neutral" });
        if (raceSmall >= 2) chips.push({ text: "Race x2", tone: "neutral" });
        if (obfs === "xor") chips.push({ text: "XOR", tone: "neutral" });
        if (hasSpoof) chips.push({ text: isHalfSpoof ? `Half-Spoof ${khSpoof}` : "Spoof", tone: "accent" });
        specs.push(
            { key: "port", label: t("tunnels.wiz_port", {}, "Transport Port"), value: port ? `UDP ${port}` : "--", mono: true },
            { key: "direction", label: t("tunnels.wiz_direction", {}, "Connection Direction"), value: dirMode === "reverse" ? "Reverse (Kharej → Iran)" : "Direct (Iran → Kharej)", mono: false },
            { key: "rot", label: "Port Rotation", value: `${rotBytes} B / ${rotPkts} pkts / ${rotMs} ms`, mono: true },
            { key: "race_small", label: "Small-Pkt Race", value: `x${raceSmall}`, mono: true },
            { key: "obfs", label: "Obfuscation", value: obfs.toUpperCase(), mono: true },
        );
    } else if (proto === "tcp_tun") {
        const portSpan = parseInt(tun?.port_span ?? ir?.port_span ?? kh?.port_span ?? 1, 10) || 1;
        const streams = tun?.streams ?? ir?.streams ?? kh?.streams ?? 8;
        const race = tun?.race ?? ir?.race ?? kh?.race ?? 1;
        const raceSmall = tun?.race_small ?? ir?.race_small ?? kh?.race_small ?? 2;
        const streamTtl = parseInt(tun?.stream_ttl ?? ir?.stream_ttl ?? kh?.stream_ttl ?? 0, 10) || 0;
        const obfs = String(tun?.obfs || ir?.obfs || kh?.obfs || "none").toLowerCase();
        const ecmpGuard = Number(tun?.ecmp_guard ?? ir?.ecmp_guard ?? kh?.ecmp_guard ?? 1) !== 0;
        const dirMode = String(tun?.direction || ir?.direction || kh?.direction || "direct").toLowerCase();

        if (port) chips.push({ text: portSpan > 1 ? `TCP :${port}-${port + portSpan - 1}` : `TCP :${port}`, tone: "accent" });
        chips.push({ text: dirMode === "reverse" ? "⇄ Reverse" : "→ Direct", tone: dirMode === "reverse" ? "accent" : "neutral" });
        chips.push({ text: `${streams} ${t("tunnels.spec_streams_short", {}, "Streams")} · ${race}/${raceSmall}`, tone: "neutral" });
        if (obfs === "xor") chips.push({ text: "XOR", tone: "neutral" });
        if (streamTtl > 0) chips.push({ text: `TTL ${streamTtl}s`, tone: "neutral" });
        if (ecmpGuard) chips.push({ text: "ECMP Guard", tone: "neutral" });
        if (hasSpoof) chips.push({ text: isHalfSpoof ? `Half-Spoof ${khSpoof}` : "Spoof", tone: "accent" });

        specs.push(
            { key: "port", label: t("tunnels.wiz_port", {}, "Transport Port"), value: port ? (portSpan > 1 ? `TCP ${port}-${port + portSpan - 1} (Span ${portSpan})` : `TCP ${port}`) : "--", mono: true },
            { key: "direction", label: t("tunnels.wiz_direction", {}, "Connection Direction"), value: dirMode === "reverse" ? "Reverse (Kharej → Iran)" : "Direct (Iran → Kharej)", mono: false },
            { key: "streams", label: t("tunnels.wiz_streams", {}, "TCP Streams"), value: String(streams), mono: true },
            { key: "race", label: t("tunnels.spec_race_pair", {}, "Data / Small Race"), value: `${race} / ${raceSmall}`, mono: true },
            {
                key: "stream_ttl",
                label: t("tunnels.wiz_stream_ttl", {}, "Stream Rotation TTL (s)"),
                value: streamTtl > 0 ? `${streamTtl}s` : t("tunnels.spec_disabled", {}, "Disabled"),
                mono: streamTtl > 0,
            },
            {
                key: "obfs",
                label: t("tunnels.wiz_tcp_obfs", {}, "DPI Obfuscation"),
                value: obfs === "xor" ? t("tunnels.tcp_obfs_xor", {}, "PSK Stream Mask (Recommended)") : t("tunnels.tcp_obfs_none", {}, "None (Legacy XMTUN2)"),
                mono: false,
            },
            {
                key: "ecmp_guard",
                label: t("tunnels.wiz_ecmp_guard", {}, "ECMP Slow-RTT Guard"),
                value: ecmpGuard ? t("tunnels.spec_enabled", {}, "Enabled") : t("tunnels.spec_disabled", {}, "Disabled"),
                mono: false,
            },
        );
    } else if (proto === "esp_direct") {
        const encap = String(tun?.encap || ir?.encap || kh?.encap || "no").toLowerCase() === "yes" ? "yes" : "no";
        const localPort = tun?.local_port || ir?.local_port || kh?.remote_port || port;
        const remotePort = tun?.remote_port || ir?.remote_port || kh?.local_port || port;
        const dsrMode = String(tun?.mode || ir?.mode || kh?.mode || "xforwarder");
        const ifId = tun?.if_id || ir?.if_id || kh?.if_id || "";
        const dirMode = String(tun?.direction || ir?.direction || kh?.direction || "direct").toLowerCase();

        if (encap === "yes") {
            chips.push({ text: localPort && remotePort ? `ESP-UDP ${localPort}↔${remotePort}` : "ESP-UDP", tone: "accent" });
        } else {
            chips.push({ text: "Raw ESP · Proto 50", tone: "accent" });
        }
        chips.push({ text: dirMode === "reverse" ? "⇄ Reverse" : "→ Direct", tone: dirMode === "reverse" ? "accent" : "neutral" });
        if (port) chips.push({ text: `IKE :${port}`, tone: "neutral" });
        chips.push({ text: dsrMode === "standalone" ? "Standalone DSR" : "XForwarder DSR", tone: "neutral" });

        specs.push(
            { key: "direction", label: t("tunnels.wiz_direction", {}, "Connection Direction"), value: dirMode === "reverse" ? "Reverse (Kharej → Iran)" : "Direct (Iran → Kharej)", mono: false },
            {
                key: "encap",
                label: t("tunnels.wiz_esp_encap", {}, "ESP Transport Encapsulation"),
                value: encap === "yes"
                    ? t("tunnels.esp_encap_yes", {}, "ESP-in-UDP (Asymmetric ECMP Bypass)")
                    : t("tunnels.esp_encap_no", {}, "Raw ESP (Proto 50 · Default)"),
                mono: false,
            },
            { key: "ike_port", label: t("tunnels.spec_ike_port", {}, "IKEv2 Control Port"), value: port ? `UDP ${port}` : "--", mono: true },
        );
        if (encap === "yes") {
            specs.push(
                { key: "local_port", label: t("tunnels.wiz_esp_local_port", {}, "Iran UDP Port"), value: localPort ? `UDP ${localPort}` : "--", mono: true },
                { key: "remote_port", label: t("tunnels.wiz_esp_remote_port", {}, "Kharej UDP Port"), value: remotePort ? `UDP ${remotePort}` : "--", mono: true },
            );
        }
        specs.push({
            key: "dsr_mode",
            label: t("tunnels.wiz_esp_mode", {}, "ESP Integration Mode"),
            value: dsrMode === "standalone" ? t("tunnels.esp_mode_standalone", {}, "Standalone") : t("tunnels.esp_mode_xfwd", {}, "XForwarder Native"),
            mono: false,
        });
        if (ifId) {
            specs.push({ key: "if_id", label: t("tunnels.spec_xfrm_ifid", {}, "XFRM Interface ID"), value: String(ifId), mono: true });
        }
    } else {
        const carrier = String(tun?.carrier || ir?.carrier || kh?.carrier || "fou").toLowerCase();
        const greKey = proto === "gre_fou" ? (tun?.gre_key || ir?.gre_key || kh?.gre_key || tunnelId) : null;
        const sitIf = tun?.sit_if || ir?.sit_if || kh?.sit_if || "";
        const irV6 = tun?.iran_public_ipv6 || ir?.local_v6 || kh?.remote_v6 || "";
        const khV6 = tun?.kharej_public_ipv6 || kh?.local_v6 || ir?.remote_v6 || "";
        const carrierLabelMap = {
            fou: t("tunnels.carrier_fou", {}, "FOU (UDP Encapsulation)"),
            direct: t("tunnels.carrier_direct", {}, "Direct (Raw IP)"),
            "6to4": t("tunnels.carrier_6to4", {}, "6to4 (Proto 41)"),
            "4in6": t("tunnels.carrier_4in6", {}, "4in6 (Public IPv6)"),
        };

        if (carrier === "fou") {
            if (port) chips.push({ text: `FOU :${port}`, tone: "accent" });
        } else {
            chips.push({ text: carrier.toUpperCase(), tone: "accent" });
        }
        if (greKey) chips.push({ text: `Key ${greKey}`, tone: "neutral" });
        if (carrier !== "4in6" && hasSpoof) chips.push({ text: isHalfSpoof ? `Half-Spoof ${khSpoof}` : "Spoof", tone: "accent" });

        specs.push({
            key: "carrier",
            label: t("tunnels.spec_carrier", {}, "Kernel Carrier"),
            value: carrierLabelMap[carrier] || carrier.toUpperCase(),
            mono: false,
        });
        if (carrier === "fou") {
            specs.push({ key: "port", label: t("tunnels.spec_fou_port", {}, "FOU UDP Port"), value: port ? `UDP ${port}` : "--", mono: true });
        } else if (carrier === "6to4" && sitIf) {
            specs.push({ key: "sit_if", label: t("tunnels.spec_sit_if", {}, "6to4 SIT Underlay"), value: sitIf, mono: true });
        } else if (carrier === "4in6") {
            specs.push(
                { key: "iran_public_ipv6", label: t("tunnels.spec_iran_ipv6", {}, "Iran Public IPv6"), value: irV6 || "--", mono: true },
                { key: "kharej_public_ipv6", label: t("tunnels.spec_kharej_ipv6", {}, "Kharej Public IPv6"), value: khV6 || "--", mono: true },
            );
        }
        if (greKey) {
            specs.push({ key: "gre_key", label: t("tunnels.spec_gre_key", {}, "GRE Key"), value: String(greKey), mono: true });
        }
    }

    const activeCarrier = String(tun?.carrier || ir?.carrier || kh?.carrier || "fou").toLowerCase();
    const activeDcpiMode = String(tun?.ipx_mode || ir?.ipx_mode || kh?.ipx_mode || "icmp").toLowerCase();
    const showSpoofRows = proto === "tcp_tun" || proto === "udp_rotate" || proto === "bpf_tun" || proto === "backhaul" || proto === "none_tun" || (proto === "dagger_dcpi" && activeDcpiMode !== "proto58") || ((proto === "gre_fou" || proto === "ipip_fou") && activeCarrier !== "4in6");
    if (showSpoofRows) {
        let spoofLabel = t("tunnels.spec_spoof_none", {}, "None (Real Server IP)");
        if (isHalfSpoof) {
            spoofLabel = t("tunnels.spec_spoof_half", {}, "Half-Spoof (Kharej White IP)");
        } else if (hasSpoof) {
            spoofLabel = t("tunnels.spec_spoof_custom", {}, "Custom Stateless Spoof");
        }
        specs.push(
            { key: "spoof_mode", label: t("tunnels.spec_spoof_mode", {}, "Spoof / Anti-DPI Mode"), value: spoofLabel, mono: false, highlight: hasSpoof },
            {
                key: "local_spoof",
                label: t("tunnels.spec_iran_spoof", {}, "Iran Spoof IP"),
                value: irSpoof ? (hasCustomIrSpoof ? irSpoof : `${irSpoof} (${t("tunnels.spec_real_tag", {}, "Real")})`) : (irReal || "--"),
                mono: true,
                highlight: hasCustomIrSpoof,
            },
            {
                key: "remote_spoof",
                label: t("tunnels.spec_kharej_spoof", {}, "Kharej Spoof IP"),
                value: khSpoof ? (hasCustomKhSpoof ? khSpoof : `${khSpoof} (${t("tunnels.spec_real_tag", {}, "Real")})`) : (khReal || "--"),
                mono: true,
                highlight: hasCustomKhSpoof,
            },
        );
    }

    const buildEp = (ep, fallbackLabel, realIp, spoofIp, customSpoof) => ({
        present: Boolean(ep),
        nodeLabel: fallbackLabel,
        ifname: ep?.ifname || "--",
        localTun: ep?.local_tun || "--",
        remoteTun: ep?.remote_tun || "--",
        realIp: realIp || ep?.local_real || "--",
        peerRealIp: ep?.remote_real || "--",
        spoofIp: spoofIp || ep?.local_spoof || realIp || "--",
        customSpoof,
        ifWan: ep?.if_wan || "",
        service: ep?.service || "--",
        status: ep?.status || "inactive",
        linkUp: Boolean(ep?.link_up),
    });

    return {
        protocol: proto,
        protocolName: tun?.protocol_name || proto,
        tunnelId,
        ifname,
        mtu,
        subnet,
        port,
        source: tun?.source || "discovered",
        status: tun?.status || "down",
        paired: Boolean(ir && kh),
        hasSpoof,
        isHalfSpoof,
        chips,
        specs,
        endpoints: {
            iran: buildEp(ir, irLabel, irReal, irSpoof, hasCustomIrSpoof),
            kharej: buildEp(kh, khLabel, khReal, khSpoof, hasCustomKhSpoof),
        },
        sanitizedJson: stripSecretFields(tun || {}),
    };
}

function getTunnelKey(tun, idx) {
    return String(tun.pair_id || `${tun.protocol || "tun"}:${idx}`);
}

function stripBtnLeadingPlus(label) {
    return String(label || "").replace(/^\+\s*/, "").trim();
}

export function classifyWorkspaceTunnel(tun, nodeMap) {
    const irId = tun?.iran?.node_id;
    const khId = tun?.kharej?.node_id;
    const irNode = irId ? nodeMap.get(irId) : null;
    const khNode = khId ? nodeMap.get(khId) : null;
    const irReg = Boolean(irNode);
    const khReg = Boolean(khNode);
    const isRegisteredPair = irReg && khReg && irId !== khId;
    const touchesPrimary = Boolean(irNode?.is_primary || khNode?.is_primary);
    const visible = isRegisteredPair || touchesPrimary;
    return { visible, isRegisteredPair, irReg, khReg, irNode, khNode };
}

/**
 * Builds a crossing-minimized 3-column canvas topology (Sources -> Tunnels -> Exits)
 * using natural numeric ordering and a two-pass barycenter alignment heuristic.
 * @param {Array<Object>} nodes - Registered SSH server nodes
 * @param {Array<Object>} tunnels - Discovered and panel-managed tunnel pairs
 * @returns {Object} Ordered column entries, tunnel items, and edge specs
 */
export function buildCanvasTopology(nodes, tunnels) {
    const nodeMap = new Map(nodes.map(n => [n.id, n]));
    const nodeByIp = new Map();
    nodes.forEach(n => {
        if (n?.host) nodeByIp.set(String(n.host).trim(), n);
        const wanIps = n?.profile?.wan_ips;
        if (Array.isArray(wanIps)) {
            wanIps.forEach(ip => {
                const clean = String(ip || "").trim();
                if (clean && !nodeByIp.has(clean)) nodeByIp.set(clean, n);
            });
        }
    });
    const incomingIds = new Set();
    const outgoingIds = new Set();
    const unregSources = new Map();
    const unregExits = new Map();

    const tunnelItems = [];

    tunnels.forEach((tun, idx) => {
        const cls = classifyWorkspaceTunnel(tun, nodeMap);
        if (!cls.visible) return;

        const ir = tun.iran;
        const kh = tun.kharej;
        const tunKey = getTunnelKey(tun, idx);

        let srcDomId = "";
        if (cls.irReg) {
            outgoingIds.add(ir.node_id);
            srcDomId = `node:${ir.node_id}`;
        } else {
            const rawHost = (kh?.remote_real || "").trim();
            const matchedSrc = rawHost ? nodeByIp.get(rawHost) : null;
            if (matchedSrc && matchedSrc.id !== kh?.node_id) {
                outgoingIds.add(matchedSrc.id);
                srcDomId = `node:${matchedSrc.id}`;
            } else {
                const peerIp = (rawHost || kh?.remote_tun || "").trim() || `peer-${idx}`;
                srcDomId = `unreg:src:${peerIp}`;
                if (!unregSources.has(srcDomId)) {
                    unregSources.set(srcDomId, {
                        id: srcDomId,
                        host: rawHost,
                        tunIp: (kh?.remote_tun || "").trim(),
                        roleHint: "iran",
                    });
                }
            }
        }

        let dstDomId = "";
        if (cls.khReg) {
            incomingIds.add(kh.node_id);
            dstDomId = `node:${kh.node_id}`;
        } else {
            const rawHost = (ir?.remote_real || "").trim();
            const matchedDst = rawHost ? nodeByIp.get(rawHost) : null;
            if (matchedDst && matchedDst.id !== ir?.node_id) {
                incomingIds.add(matchedDst.id);
                dstDomId = `node:${matchedDst.id}`;
            } else {
                const peerIp = (rawHost || ir?.remote_tun || "").trim() || `peer-${idx}`;
                dstDomId = `unreg:dst:${peerIp}`;
                if (!unregExits.has(dstDomId)) {
                    unregExits.set(dstDomId, {
                        id: dstDomId,
                        host: rawHost,
                        tunIp: (ir?.remote_tun || "").trim(),
                        roleHint: "kharej",
                    });
                }
            }
        }

        const ifaceOrLabel = tun.label || ir?.ifname || kh?.ifname || tun.protocol || "";
        tunnelItems.push({
            tun,
            idx,
            key: tunKey,
            isRegistered: cls.isRegisteredPair,
            srcDomId,
            tunDomId: `tun:${tunKey}`,
            dstDomId,
            sortLabel: `${ifaceOrLabel} ${ir?.ifname || kh?.ifname || ""} ${tunKey}`,
        });
    });

    const sourceIds = new Set();
    const exitIds = new Set();
    nodes.forEach(n => {
        const hasOut = outgoingIds.has(n.id);
        const hasIn = incomingIds.has(n.id);
        if (hasOut) sourceIds.add(n.id);
        if (hasIn) exitIds.add(n.id);
        if (!hasOut && !hasIn) {
            if (n.role_hint === "iran") {
                sourceIds.add(n.id);
            } else if (n.role_hint === "kharej") {
                exitIds.add(n.id);
            } else if (n.is_primary) {
                sourceIds.add(n.id);
            } else {
                exitIds.add(n.id);
            }
        }
    });

    const getEntryLabel = (kind, data) => kind === "node"
        ? String(data.label || data.host || data.id || "")
        : String(data.host || data.tunIp || data.id || "");

    const sourceEntries = [
        ...nodes.filter(n => sourceIds.has(n.id)).map(data => ({ kind: "node", domId: `node:${data.id}`, data })),
        ...Array.from(unregSources.values()).map(data => ({ kind: "unreg", domId: data.id, data })),
    ];
    const exitEntries = [
        ...nodes.filter(n => exitIds.has(n.id)).map(data => ({ kind: "node", domId: `node:${data.id}`, data })),
        ...Array.from(unregExits.values()).map(data => ({ kind: "unreg", domId: data.id, data })),
    ];

    const connectedSrcIds = new Set(tunnelItems.map(item => item.srcDomId));
    sourceEntries.sort((a, b) => {
        const aConn = connectedSrcIds.has(a.domId) ? 1 : 0;
        const bConn = connectedSrcIds.has(b.domId) ? 1 : 0;
        if (aConn !== bConn) return bConn - aConn;
        const aPri = a.kind === "node" && a.data.is_primary ? 1 : 0;
        const bPri = b.kind === "node" && b.data.is_primary ? 1 : 0;
        if (aPri !== bPri) return bPri - aPri;
        const aReg = a.kind === "node" ? 1 : 0;
        const bReg = b.kind === "node" ? 1 : 0;
        if (aReg !== bReg) return bReg - aReg;
        return compareNatural(getEntryLabel(a.kind, a.data), getEntryLabel(b.kind, b.data));
    });
    const srcRank = new Map(sourceEntries.map((entry, i) => [entry.domId, i]));

    // Initial tunnel order grouped by source so left-column wires do not cross
    tunnelItems.sort((a, b) => {
        const sa = srcRank.get(a.srcDomId) ?? Number.MAX_SAFE_INTEGER;
        const sb = srcRank.get(b.srcDomId) ?? Number.MAX_SAFE_INTEGER;
        if (sa !== sb) return sa - sb;
        if (a.isRegistered !== b.isRegistered) return Number(b.isRegistered) - Number(a.isRegistered);
        return compareNatural(a.sortLabel, b.sortLabel);
    });

    // Two-pass barycenter alignment between tunnels and exits to minimize wire crossings
    const alignExitsToTunnels = () => {
        const idxByDst = new Map();
        tunnelItems.forEach((item, i) => {
            if (!idxByDst.has(item.dstDomId)) idxByDst.set(item.dstDomId, []);
            idxByDst.get(item.dstDomId).push(i);
        });
        exitEntries.sort((a, b) => {
            const listA = idxByDst.get(a.domId) || [];
            const listB = idxByDst.get(b.domId) || [];
            const hasA = listA.length > 0 ? 1 : 0;
            const hasB = listB.length > 0 ? 1 : 0;
            if (hasA !== hasB) return hasB - hasA;
            if (hasA && hasB) {
                const avgA = listA.reduce((s, v) => s + v, 0) / listA.length;
                const avgB = listB.reduce((s, v) => s + v, 0) / listB.length;
                if (Math.abs(avgA - avgB) > 1e-6) return avgA - avgB;
                // listA/listB are pushed in ascending tunnel index order, so endpoints give max/min in O(1)
                const maxA = listA[listA.length - 1];
                const maxB = listB[listB.length - 1];
                if (maxA !== maxB) return maxA - maxB;
                const minA = listA[0];
                const minB = listB[0];
                if (minA !== minB) return minA - minB;
            }
            const aReg = a.kind === "node" ? 1 : 0;
            const bReg = b.kind === "node" ? 1 : 0;
            if (aReg !== bReg) return bReg - aReg;
            return compareNatural(getEntryLabel(a.kind, a.data), getEntryLabel(b.kind, b.data));
        });
    };

    for (let pass = 0; pass < 2; pass++) {
        alignExitsToTunnels();
        const dstRank = new Map(exitEntries.map((entry, i) => [entry.domId, i]));
        tunnelItems.sort((a, b) => {
            const sa = srcRank.get(a.srcDomId) ?? Number.MAX_SAFE_INTEGER;
            const sb = srcRank.get(b.srcDomId) ?? Number.MAX_SAFE_INTEGER;
            if (sa !== sb) return sa - sb;
            const da = dstRank.get(a.dstDomId) ?? Number.MAX_SAFE_INTEGER;
            const db = dstRank.get(b.dstDomId) ?? Number.MAX_SAFE_INTEGER;
            if (da !== db) return da - db;
            if (a.isRegistered !== b.isRegistered) return Number(b.isRegistered) - Number(a.isRegistered);
            return compareNatural(a.sortLabel, b.sortLabel);
        });
    }
    alignExitsToTunnels();

    const edgeSpecs = tunnelItems.map(item => ({
        tunKey: item.key,
        idx: item.idx,
        isRegistered: item.isRegistered,
        status: item.tun.status || "down",
        srcDomId: item.srcDomId,
        tunDomId: item.tunDomId,
        dstDomId: item.dstDomId,
    }));

    const orderedSources = sourceEntries.filter(e => e.kind === "node").map(e => e.data);
    const orderedUnregSources = sourceEntries.filter(e => e.kind === "unreg").map(e => e.data);
    const orderedExits = exitEntries.filter(e => e.kind === "node").map(e => e.data);
    const orderedUnregExits = exitEntries.filter(e => e.kind === "unreg").map(e => e.data);

    return {
        sources: orderedSources,
        exits: orderedExits,
        sourceColumns: sourceEntries,
        exitColumns: exitEntries,
        incomingIds,
        outgoingIds,
        unregSources: orderedUnregSources,
        unregExits: orderedUnregExits,
        unregAll: [...orderedUnregSources, ...orderedUnregExits],
        tunnelItems,
        edges: edgeSpecs,
    };
}

function ensureValidSelection(layout) {
    if (selectedItem) {
        if (selectedItem.kind === "tunnel" && layout.tunnelItems.some(p => p.key === selectedItem.id)) return;
        if (selectedItem.kind === "node" && lastState.nodes.some(n => n.id === selectedItem.id)) return;
        if (selectedItem.kind === "unreg" && layout.unregAll.some(u => u.id === selectedItem.id)) return;
    }
    const firstRegistered = layout.tunnelItems.find(p => p.isRegistered) || layout.tunnelItems[0];
    if (firstRegistered) {
        selectedItem = { kind: "tunnel", id: firstRegistered.key };
    } else if (layout.sources.length > 0) {
        selectedItem = { kind: "node", id: layout.sources[0].id };
    } else if (lastState.nodes.length > 0) {
        selectedItem = { kind: "node", id: lastState.nodes[0].id };
    } else {
        selectedItem = null;
    }
}

/** Renders a server card node in the workflow canvas with hardware summary and quick SSH test trigger. */
function renderServerCanvasNode(node, columnKind, layout, enteringNodeIds = null) {
    const prof = node.profile || {};
    const isOnline = node.status === "online";
    const isSel = selectedItem?.kind === "node" && selectedItem.id === node.id;
    const isEntering = Boolean(enteringNodeIds && enteringNodeIds.has(node.id));
    const ramShort = prof.ram_mb ? (prof.ram_mb >= 1024 ? `${(prof.ram_mb / 1024).toFixed(0)}G` : `${prof.ram_mb}M`) : "--";
    const sshMeta = node._last_ssh_test
        ? (node._last_ssh_test.ok ? ` · SSH ${Math.round(Number(node._last_ssh_test.latency_ms) || 0)}ms` : " · SSH Fail")
        : "";
    const hwSummary = `${prof.cpu_cores || "--"} vCPU · ${ramShort} · MTU ${prof.wan_mtu || "--"}${sshMeta}`;
    const sshBtnCls = node._last_ssh_test ? (node._last_ssh_test.ok ? "is-ssh-ok" : "is-ssh-fail") : "";
    const roleTag = node.is_primary
        ? t("nodes.badge_local", {}, "LOCAL HOST")
        : (node.key_enrolled ? t("nodes.badge_key", {}, "SSH Key") : t("nodes.badge_pwd", {}, "Password"));
    const showInPort = columnKind === "exit";
    const showOutPort = columnKind === "source";

    return `
    <div class="n8n-node n8n-node-server ${node.is_primary ? "is-trigger" : "is-exit"} ${isSel ? "is-selected" : ""} ${isOnline ? "is-online" : "is-offline"} ${isEntering ? "xfwd-enter-pop" : ""}"
         data-entity-kind="node" data-entity-id="${escapeHtml(node.id)}" data-wire-node="node:${escapeHtml(node.id)}" tabindex="0">
        ${showInPort ? `<span class="n8n-port n8n-port-in" data-port-in="node:${escapeHtml(node.id)}" aria-hidden="true"></span>` : ""}
        <div class="n8n-node-icon ${node.is_primary ? "tone-emerald" : "tone-cyan"}">
            ${SERVER_ICON}
            <span class="n8n-node-dot ${isOnline ? "dot-up" : "dot-down"}"></span>
        </div>
        <div class="n8n-node-body">
            <div class="n8n-node-top">
                <span class="n8n-node-title" title="${escapeHtml(node.label || node.host)}">${escapeHtml(node.label || node.host)}</span>
                <div class="n8n-node-top-right">
                    <span class="n8n-node-badge">${escapeHtml(roleTag)}</span>
                    ${!node.is_primary ? `<button type="button" class="n8n-node-spec-btn n8n-node-ssh-btn ${sshBtnCls}" data-act="test-node-ssh" data-node-id="${escapeHtml(node.id)}"
                            title="${escapeHtml(t("nodes.test_ssh_hint", {}, "Test live SSH connection & latency"))}"
                            aria-label="${escapeHtml(t("nodes.test_ssh_btn", {}, "Test SSH"))}">
                        ${SSH_ICON_SM}
                    </button>` : ""}
                </div>
            </div>
            <div class="n8n-node-sub font-mono ltr-mono">${escapeHtml(node.username || "root")}@${escapeHtml(node.host)}:${node.port || 22}</div>
            <div class="n8n-node-meta font-mono ltr-mono">${escapeHtml(hwSummary)}</div>
        </div>
        ${showOutPort ? `
        <span class="n8n-port n8n-port-out" data-port-out="node:${escapeHtml(node.id)}">
            ${columnKind === "source" ? `<button type="button" class="n8n-port-add-btn" data-add-from-node="${escapeHtml(node.id)}" title="${escapeHtml(t("tunnels.connect_from_btn", {}, "Connect Tunnel"))}" aria-label="${escapeHtml(t("tunnels.connect_from_btn", {}, "Connect Tunnel"))}">${PLUS_ICON_SM}</button>` : ""}
        </span>` : ""}
    </div>`;
}

function renderUnregisteredPeerNode(unreg, columnKind) {
    const isSel = selectedItem?.kind === "unreg" && selectedItem.id === unreg.id;
    const ipText = unreg.host || unreg.tunIp || "--";
    return `
    <div class="n8n-node n8n-node-unregistered is-unregistered ${isSel ? "is-selected" : ""}"
         data-entity-kind="unreg" data-entity-id="${escapeHtml(unreg.id)}" data-wire-node="${escapeHtml(unreg.id)}" tabindex="0">
        ${columnKind === "exit" ? `<span class="n8n-port n8n-port-in" data-port-in="${escapeHtml(unreg.id)}" aria-hidden="true"></span>` : ""}
        <div class="n8n-node-icon tone-muted">
            ${UNREG_ICON}
        </div>
        <div class="n8n-node-body">
            <div class="n8n-node-top">
                <span class="n8n-node-title font-mono ltr-mono">${escapeHtml(ipText)}</span>
                <span class="n8n-node-badge badge-muted">${escapeHtml(t("tunnels.unreg_badge", {}, "Unregistered"))}</span>
            </div>
            <div class="n8n-node-sub">${escapeHtml(t("tunnels.unreg_hint", {}, "Remote node not connected via SSH"))}</div>
        </div>
        ${columnKind === "source" ? `<span class="n8n-port n8n-port-out" data-port-out="${escapeHtml(unreg.id)}" aria-hidden="true"></span>` : ""}
    </div>`;
}

function renderTunnelCanvasNode(item, enteringTunnelKeys = null) {
    const { tun, isRegistered, key } = item;
    const meta = lastState.protoMeta[tun.protocol] || { nameKey: tun.protocol };
    const dirMode = String(tun?.direction || tun?.iran?.direction || tun?.kharej?.direction || "direct").toLowerCase();
    let protoTitle = t(meta.nameKey, {}, tun.protocol).replace(/\s*\(.*?\)\s*/g, "").trim() || tun.protocol;
    let labelText = (tun.label || protoTitle).replace(/\s*\(eBPF[^)]*\)|\beBPF\b/gi, "").replace(/\s{2,}/g, " ").trim() || protoTitle;
    if (tun.protocol === "esp_direct" && dirMode === "reverse") {
        protoTitle = protoTitle.replace(/ESP-Direct/i, "ESP-Reverse");
        labelText = labelText.replace(/ESP-Direct/i, "ESP-Reverse");
    } else if (tun.protocol === "bpf_tun") {
        const bpfCarrier = String(tun?.carrier || tun?.iran?.carrier || tun?.kharej?.carrier || "esp-slim").toLowerCase();
        if (!labelText.toLowerCase().includes(bpfCarrier)) {
            labelText = `${labelText} · ${bpfCarrier}`;
        }
    }
    const isSel = selectedItem?.kind === "tunnel" && selectedItem.id === key;
    const isEntering = Boolean(enteringTunnelKeys && enteringTunnelKeys.has(key));
    const st = tun.status || "down";
    const statusCls = !isRegistered
        ? "badge-muted"
        : (st === "up" ? "badge-up" : (st === "degraded" ? "badge-warn" : "badge-down"));
    const statusText = !isRegistered ? t("tunnels.unreg_short", {}, "UNLINKED") : st.toUpperCase();
    const ir = tun.iran;
    const ifaceText = ir?.ifname || tun.kharej?.ifname || "--";
    const subnetText = tun.subnet_prefix ? `${tun.subnet_prefix}.0/30` : "--";
    const specModel = buildTunnelSpecModel(tun);
    const metaParts = [specModel.chips[0]?.text || `MTU ${tun.mtu || "--"}`];
    if (specModel.chips[1]?.text) metaParts.push(specModel.chips[1].text);
    const dirChip = specModel.chips.find(c => c && (c.text === "⇄ Reverse" || c.text === "→ Direct"));
    if (dirChip && !metaParts.includes(dirChip.text)) metaParts.push(dirChip.text);
    if (tun.source === "discovered") metaParts.push("CLI");
    const toneMap = { ipip_fou: "tone-emerald", gre_fou: "tone-cyan", esp_direct: "tone-indigo", tcp_tun: "tone-amber", udp_rotate: "tone-cyan", bpf_tun: "tone-emerald", backhaul: "tone-emerald", xhttp_split: "tone-indigo" };
    const iconTone = isRegistered ? (toneMap[tun.protocol] || "tone-emerald") : "tone-muted";

    return `
    <div class="n8n-node n8n-node-tunnel ${isRegistered ? "" : "is-unregistered"} ${isSel ? "is-selected" : ""} ${isEntering ? "xfwd-enter-pop" : ""}"
         data-entity-kind="tunnel" data-entity-id="${escapeHtml(key)}" data-wire-node="tun:${escapeHtml(key)}" tabindex="0">
        <span class="n8n-port n8n-port-in" data-port-in="tun:${escapeHtml(key)}" aria-hidden="true"></span>
        <div class="n8n-node-icon ${iconTone}">
            ${PROTO_ICONS[tun.protocol] || PROTO_ICONS.ipip_fou}
        </div>
        <div class="n8n-node-body">
            <div class="n8n-node-top">
                <span class="n8n-node-title" title="${escapeHtml(labelText)}">${escapeHtml(labelText)}</span>
                <div class="n8n-node-top-right">
                    <span class="tunnel-state-pill ${statusCls}">${escapeHtml(statusText)}</span>
                    <button type="button" class="n8n-node-spec-btn" data-act="tunnel-details" data-idx="${item.idx}"
                            title="${escapeHtml(t("tunnels.btn_details_hint", {}, "View tunnel settings & specs"))}"
                            aria-label="${escapeHtml(t("tunnels.btn_details", {}, "Specs"))}">
                        ${SPECS_ICON_SM}
                    </button>
                </div>
            </div>
            <div class="n8n-node-sub font-mono ltr-mono">${escapeHtml(ifaceText)} &middot; ${escapeHtml(subnetText)}</div>
            <div class="n8n-node-meta font-mono ltr-mono">${escapeHtml(metaParts.join(" · "))}</div>
        </div>
        <span class="n8n-port n8n-port-out" data-port-out="tun:${escapeHtml(key)}" aria-hidden="true"></span>
    </div>`;
}

function applyInspectorEnterAnimation(bar, keyChanged) {
    if (!bar || !keyChanged) return;
    const targets = [bar.querySelector(".n8n-insp-info"), bar.querySelector(".n8n-insp-actions")].filter(Boolean);
    const els = targets.length > 0 ? targets : (bar.firstElementChild ? [bar.firstElementChild] : []);
    els.forEach(el => {
        el.classList.remove("n8n-insp-enter");
        void el.offsetWidth;
        el.classList.add("n8n-insp-enter");
        el.addEventListener("animationend", () => el.classList.remove("n8n-insp-enter"), { once: true });
    });
}

function renderInspector(layout) {
    const bar = document.getElementById("n8nInspectorBar");
    if (!bar) return;

    const langKey = document.documentElement?.getAttribute("lang") || document.documentElement?.dir || "en";

    if (!selectedItem) {
        const inspKey = "empty";
        const inspSig = `${langKey}|empty`;
        if (bar.dataset.inspKey === inspKey && bar.dataset.inspSig === inspSig) return;
        const keyChanged = Boolean(bar.dataset.inspKey && bar.dataset.inspKey !== inspKey);
        bar.dataset.inspKey = inspKey;
        bar.dataset.inspSig = inspSig;
        bar.innerHTML = `<div class="n8n-inspector-empty">${escapeHtml(t("tunnels.inspector_idle", {}, "Select any server or tunnel node on the canvas to inspect metrics and run actions."))}</div>`;
        applyInspectorEnterAnimation(bar, keyChanged);
        return;
    }

    if (selectedItem.kind === "tunnel") {
        const entry = layout.tunnelItems.find(p => p.key === selectedItem.id);
        if (!entry) {
            const inspKey = "empty";
            const inspSig = `${langKey}|empty`;
            if (bar.dataset.inspKey === inspKey && bar.dataset.inspSig === inspSig) return;
            const keyChanged = Boolean(bar.dataset.inspKey && bar.dataset.inspKey !== inspKey);
            bar.dataset.inspKey = inspKey;
            bar.dataset.inspSig = inspSig;
            bar.innerHTML = `<div class="n8n-inspector-empty">${escapeHtml(t("tunnels.inspector_idle", {}, "Select any server or tunnel node on the canvas to inspect metrics and run actions."))}</div>`;
            applyInspectorEnterAnimation(bar, keyChanged);
            return;
        }
        const { tun, idx, isRegistered } = entry;
        const ir = tun.iran;
        const kh = tun.kharej;
        const st = tun.status || "down";
        const statusCls = !isRegistered
            ? "badge-muted"
            : (st === "up" ? "badge-up" : (st === "degraded" ? "badge-warn" : "badge-down"));
        const irLabel = ir ? (ir.node_label || "Relay") : (kh?.remote_real || t("tunnels.unreg_badge", {}, "Unregistered"));
        const khLabel = kh ? (kh.node_label || "Exit") : (ir?.remote_real || t("tunnels.unreg_badge", {}, "Unregistered"));
        const missingHost = (!kh && ir?.remote_real) ? ir.remote_real : ((!ir && kh?.remote_real) ? kh.remote_real : "");
        const missingRole = (!ir && kh) ? "iran" : "kharej";
        const irEndpointMeta = ir
            ? `${ir.ifname || "--"} · ${ir.local_tun || "--"}`
            : `${kh?.remote_tun || "--"}`;
        const khEndpointMeta = kh
            ? `${kh.ifname || "--"} · ${kh.local_tun || "--"}`
            : `${ir?.remote_tun || "--"}`;
        const specModel = buildTunnelSpecModel(tun);
        const inspChipsHtml = specModel.chips
            .map(ch => `<span class="n8n-insp-pill${ch.tone === "accent" ? " is-accent" : ""}">${escapeHtml(ch.text)}</span>`)
            .join("");
        const bpfCarrier = tun.protocol === "bpf_tun"
            ? String(tun?.carrier || ir?.carrier || kh?.carrier || "esp-slim").toLowerCase()
            : "";
        const protoTagText = tun.protocol === "bpf_tun"
            ? `BPF-TUN / ${bpfCarrier}`
            : (lastState.protoMeta[tun.protocol]?.id?.toUpperCase() || tun.protocol);
        const inspTitle = String(tun.label || tun.protocol).replace(/\s*\(eBPF[^)]*\)|\beBPF\b/gi, "").replace(/\s{2,}/g, " ").trim() || tun.protocol;

        const inspKey = `tunnel:${entry.key}`;
        const inspSig = [
            langKey, idx, protoTagText, inspTitle, statusCls, isRegistered ? "1" : "0",
            tun.source, irLabel, irEndpointMeta, khLabel, khEndpointMeta,
            missingHost, missingRole, specModel.chips.map(c => `${c.tone}:${c.text}`).join(","),
        ].join("|");
        if (bar.dataset.inspKey === inspKey && bar.dataset.inspSig === inspSig) return;
        const keyChanged = Boolean(bar.dataset.inspKey && bar.dataset.inspKey !== inspKey);
        bar.dataset.inspKey = inspKey;
        bar.dataset.inspSig = inspSig;

        bar.innerHTML = `
        <div class="n8n-insp-info">
            <div class="n8n-insp-head">
                <span class="tunnel-proto-tag">${escapeHtml(protoTagText)}</span>
                <strong class="n8n-insp-title">${escapeHtml(inspTitle)}</strong>
                <span class="tunnel-state-pill ${statusCls}">${escapeHtml(isRegistered ? st.toUpperCase() : t("tunnels.unreg_badge", {}, "Unregistered"))}</span>
                <span class="tunnel-source-tag ${tun.source === "discovered" ? "src-discovered" : "src-managed"}">${escapeHtml(tun.source === "discovered" ? t("tunnels.src_discovered", {}, "Discovered") : t("tunnels.src_panel", {}, "Panel"))}</span>
            </div>
            <div class="n8n-insp-route font-mono ltr-mono">
                <span>${escapeHtml(irLabel)} (${escapeHtml(irEndpointMeta)})</span>
                <span class="n8n-insp-sep">&rarr;</span>
                <span>${escapeHtml(khLabel)} (${escapeHtml(khEndpointMeta)})</span>
                ${inspChipsHtml}
            </div>
        </div>
        <div class="n8n-insp-actions">
            ${!isRegistered && missingHost ? `<button type="button" class="btn btn-secondary btn-xs" data-act="enroll-unreg" data-host="${escapeHtml(missingHost)}" data-role="${missingRole}">${PLUS_ICON_SM}<span>${escapeHtml(t("tunnels.enroll_ssh", {}, "Register Server (SSH)"))}</span></button>` : ""}
            <button type="button" class="btn btn-secondary btn-xs" data-act="tunnel-details" data-idx="${idx}">${SPECS_ICON_SM}<span>${escapeHtml(t("tunnels.btn_details", {}, "Specs"))}</span></button>
            <button type="button" class="btn btn-primary btn-xs" data-act="test-tunnel" data-idx="${idx}"><span>${escapeHtml(t("tunnels.btn_test", {}, "Test Tunnel"))}</span></button>
            <button type="button" class="btn btn-secondary btn-xs" data-act="speedtest-tunnel" data-idx="${idx}"><span>${escapeHtml(t("tunnels.speed_btn", {}, "Speed Test"))}</span></button>
            ${ir && tun.protocol !== "xhttp_split" ? `<button type="button" class="btn btn-secondary btn-xs" data-act="use-rule" data-idx="${idx}"><span>${escapeHtml(t("tunnels.btn_use_rule", {}, "Use in Port Rule"))}</span></button>` : ""}
            <button type="button" class="btn btn-ghost-subtle btn-xs" data-act="tunnel-op" data-op="restart" data-idx="${idx}"><span>${escapeHtml(t("tunnels.btn_restart", {}, "Restart"))}</span></button>
            <button type="button" class="btn btn-ghost-subtle btn-xs" data-act="rebuild-tunnel" data-idx="${idx}"><span>${escapeHtml(t("tunnels.btn_rebuild", {}, "Rebuild"))}</span></button>
            <button type="button" class="btn btn-danger-soft btn-xs" data-act="tunnel-op" data-op="delete" data-idx="${idx}"><span>${escapeHtml(t("tunnels.btn_delete", {}, "Delete"))}</span></button>
        </div>`;
        applyInspectorEnterAnimation(bar, keyChanged);
        return;
    }

    if (selectedItem.kind === "node") {
        const node = lastState.nodes.find(n => n.id === selectedItem.id);
        if (!node) return;
        const prof = node.profile || {};
        const caps = prof.capabilities || {};
        const ramText = prof.ram_mb ? (prof.ram_mb >= 1024 ? `${(prof.ram_mb / 1024).toFixed(1)} GB` : `${prof.ram_mb} MB`) : "--";
        const errMsg = lastState.nodeErrors[node.id] || node.last_error || "";
        const isInSources = layout.sources.some(n => n.id === node.id);
        const isInExits = layout.exits.some(n => n.id === node.id);
        const defaultConnectRole = (!isInSources && isInExits) ? "kharej" : (isInSources ? "iran" : (node.is_primary ? "iran" : "kharej"));

        const sshRes = node._last_ssh_test || null;
        const sshPathLabel = sshRes?.via_proxy ? t("nodes.path_socks5", {}, "SOCKS5") : t("nodes.path_direct", {}, "Direct");
        const sshPill = sshRes
            ? (sshRes.ok
                ? `<span class="n8n-insp-pill is-ok font-mono ltr-mono">SSH OK &middot; ${Math.round(Number(sshRes.latency_ms) || 0)} ms &middot; ${escapeHtml(sshPathLabel)}</span>`
                : `<span class="n8n-insp-pill is-err font-mono ltr-mono">SSH Down</span>`)
            : "";

        const inspKey = `node:${node.id}`;
        const inspSig = [
            langKey, node.status, node.label, node.username, node.host, node.port, node.is_primary ? "1" : "0",
            prof.cpu_cores, ramText, prof.wan_mtu, prof.os_pretty, defaultConnectRole,
            caps.ipip_fou?.supported ? "1" : "0", caps.gre_fou?.supported ? "1" : "0",
            caps.esp_direct?.supported ? "1" : "0", caps.bpf_tun?.supported ? "1" : "0",
            errMsg, sshRes ? `${sshRes.ok}:${Math.round(Number(sshRes.latency_ms) || 0)}:${sshRes.via_proxy ? 1 : 0}` : "",
        ].join("|");
        if (bar.dataset.inspKey === inspKey && bar.dataset.inspSig === inspSig) return;
        const keyChanged = Boolean(bar.dataset.inspKey && bar.dataset.inspKey !== inspKey);
        bar.dataset.inspKey = inspKey;
        bar.dataset.inspSig = inspSig;

        bar.innerHTML = `
        <div class="n8n-insp-info">
            <div class="n8n-insp-head">
                <span class="node-status-dot ${node.status === "online" ? "dot-up" : "dot-down"}"></span>
                <strong class="n8n-insp-title">${escapeHtml(node.label || node.host)}</strong>
                <span class="n8n-insp-host font-mono ltr-mono">${escapeHtml(node.username || "root")}@${escapeHtml(node.host)}:${node.port || 22}</span>
            </div>
            <div class="n8n-insp-route">
                ${sshPill}
                <span class="n8n-insp-pill font-mono ltr-mono">${escapeHtml(String(prof.cpu_cores || "--"))} vCPU</span>
                <span class="n8n-insp-pill font-mono ltr-mono">${escapeHtml(ramText)} RAM</span>
                <span class="n8n-insp-pill font-mono ltr-mono">MTU ${escapeHtml(String(prof.wan_mtu || "--"))}</span>
                <span class="n8n-insp-pill">${escapeHtml(prof.os_pretty || "Linux")}</span>
                <span class="node-cap-chip ${caps.ipip_fou?.supported ? "cap-ready" : "cap-pkg"}">IPIP-FOU</span>
                <span class="node-cap-chip ${caps.gre_fou?.supported ? "cap-ready" : "cap-pkg"}">GRE-FOU</span>
                <span class="node-cap-chip ${caps.esp_direct?.supported ? "cap-ready" : "cap-pkg"}">ESP</span>
                <span class="node-cap-chip ${caps.bpf_tun?.supported ? "cap-ready" : "cap-pkg"}">BPF-TUN</span>
                <span class="node-cap-chip cap-ready">TCP-TUN</span>
            </div>
            ${errMsg ? `<div class="node-err-banner">${escapeHtml(errMsg)}</div>` : ""}
        </div>
        <div class="n8n-insp-actions">
            <button type="button" class="btn btn-primary btn-xs" data-act="connect-node" data-node-id="${escapeHtml(node.id)}" data-is-primary="${node.is_primary ? "1" : "0"}" data-default-role="${defaultConnectRole}">${PLUS_ICON_SM}<span>${escapeHtml(t("tunnels.connect_from_btn", {}, "Connect Tunnel"))}</span></button>
            ${!node.is_primary ? `<button type="button" class="btn btn-secondary btn-xs" data-act="test-node-ssh" data-node-id="${escapeHtml(node.id)}"><span>${escapeHtml(t("nodes.test_ssh_btn", {}, "Test SSH"))}</span></button>` : ""}
            <button type="button" class="btn btn-secondary btn-xs" data-act="node-ookla" data-node-id="${escapeHtml(node.id)}"><span>${escapeHtml(t("tunnels.ookla_btn", {}, "Ookla Test"))}</span></button>
            <button type="button" class="btn btn-secondary btn-xs" data-act="refresh-node" data-node-id="${escapeHtml(node.id)}"><span>${escapeHtml(t("nodes.refresh", {}, "Refresh"))}</span></button>
            ${!node.is_primary ? `<button type="button" class="btn btn-ghost-subtle btn-xs" data-act="edit-node" data-node-id="${escapeHtml(node.id)}"><span>${escapeHtml(t("nodes.edit", {}, "Edit"))}</span></button>` : ""}
            ${!node.is_primary ? `<button type="button" class="btn btn-danger-soft btn-xs" data-act="delete-node" data-node-id="${escapeHtml(node.id)}"><span>${escapeHtml(t("nodes.remove", {}, "Remove"))}</span></button>` : ""}
        </div>`;
        applyInspectorEnterAnimation(bar, keyChanged);
        return;
    }

    if (selectedItem.kind === "unreg") {
        const unreg = layout.unregAll.find(u => u.id === selectedItem.id);
        if (!unreg) return;
        const inspKey = `unreg:${unreg.id}`;
        const inspSig = `${langKey}|${unreg.host || ""}|${unreg.tunIp || ""}|${unreg.roleHint || ""}`;
        if (bar.dataset.inspKey === inspKey && bar.dataset.inspSig === inspSig) return;
        const keyChanged = Boolean(bar.dataset.inspKey && bar.dataset.inspKey !== inspKey);
        bar.dataset.inspKey = inspKey;
        bar.dataset.inspSig = inspSig;

        bar.innerHTML = `
        <div class="n8n-insp-info">
            <div class="n8n-insp-head">
                <strong class="n8n-insp-title">${escapeHtml(t("tunnels.unreg_title", {}, "Unregistered Server Node"))}</strong>
                <span class="n8n-insp-host font-mono ltr-mono">${escapeHtml(unreg.host || unreg.tunIp || "--")}</span>
            </div>
            <div class="n8n-insp-route">
                <span>${escapeHtml(t("tunnels.unreg_desc", {}, "This endpoint was detected from an existing tunnel, but has not been added/connected via SSH yet."))}</span>
            </div>
        </div>
        <div class="n8n-insp-actions">
            <button type="button" class="btn btn-primary btn-xs" data-act="enroll-unreg" data-host="${escapeHtml(unreg.host || "")}" data-role="${escapeHtml(unreg.roleHint || "kharej")}">${PLUS_ICON_SM}<span>${escapeHtml(t("tunnels.enroll_ssh", {}, "Register Server (SSH)"))}</span></button>
        </div>`;
        applyInspectorEnterAnimation(bar, keyChanged);
    }
}

function isEdgeHighlighted(edge, activeTunKey) {
    if (!edge) return false;
    return activeTunKey === edge.tunKey
        || (hoveredItem?.kind === "tunnel" && hoveredItem.id === edge.tunKey)
        || (selectedItem?.kind === "node" && (edge.srcDomId === `node:${selectedItem.id}` || edge.dstDomId === `node:${selectedItem.id}`))
        || (selectedItem?.kind === "unreg" && (edge.srcDomId === selectedItem.id || edge.dstDomId === selectedItem.id))
        || (hoveredItem?.kind === "node" && (edge.srcDomId === `node:${hoveredItem.id}` || edge.dstDomId === `node:${hoveredItem.id}`))
        || (hoveredItem?.kind === "unreg" && (edge.srcDomId === hoveredItem.id || edge.dstDomId === hoveredItem.id));
}

function getActiveHighlightTunnelKey() {
    return selectedItem?.kind === "tunnel"
        ? selectedItem.id
        : (hoveredItem?.kind === "tunnel" ? hoveredItem.id : null);
}

/** Toggles `.is-active` classes on existing SVG wires in-place so hover/selection never resets animations. */
export function updateWireHighlights() {
    const svg = document.getElementById("n8nWiresSvg");
    if (!svg || isCanvasLoading) return;
    const activeTunKey = getActiveHighlightTunnelKey();
    svg.querySelectorAll("g[data-wire-group]").forEach(grp => {
        const tunKey = grp.getAttribute("data-wire-tun") || "";
        const srcDom = grp.getAttribute("data-wire-src") || "";
        const dstDom = grp.getAttribute("data-wire-dst") || "";
        const active = isEdgeHighlighted({ tunKey, srcDomId: srcDom, dstDomId: dstDom }, activeTunKey);
        const basePath = grp.querySelector(".n8n-wire");
        const flowPath = grp.querySelector(".n8n-wire-flow");
        if (basePath) basePath.classList.toggle("is-active", active);
        if (flowPath) flowPath.classList.toggle("is-active", active);
    });
}

/** Applies a selection change in-place without rebuilding canvas columns or SVG elements. */
function applySelectionChange(nextItem) {
    if (!nextItem || !nextItem.kind || !nextItem.id) return;
    if (selectedItem?.kind === nextItem.kind && selectedItem?.id === nextItem.id) return;
    selectedItem = { kind: nextItem.kind, id: nextItem.id };

    const stage = document.getElementById("n8nFlowStage");
    if (stage) {
        stage.querySelectorAll(".n8n-node.is-selected").forEach(el => el.classList.remove("is-selected"));
        const target = stage.querySelector(
            `.n8n-node[data-entity-kind="${CSS.escape(nextItem.kind)}"][data-entity-id="${CSS.escape(nextItem.id)}"]`
        );
        if (target) target.classList.add("is-selected");
    }

    const layout = lastLayout || buildCanvasTopology(lastState.nodes, lastState.tunnels);
    lastLayout = layout;
    renderInspector(layout);
    updateWireHighlights();
}

export function drawCanvasWires() {
    const stage = document.getElementById("n8nFlowStage");
    const svg = document.getElementById("n8nWiresSvg");
    if (!stage || !svg) return;

    const stageRect = stage.getBoundingClientRect();
    if (stageRect.width < 10 || stageRect.height < 10) return;

    svg.setAttribute("viewBox", `0 0 ${stageRect.width} ${stageRect.height}`);
    svg.setAttribute("width", String(stageRect.width));
    svg.setAttribute("height", String(stageRect.height));

    const computeBezierD = (fromEl, toEl) => {
        if (!fromEl || !toEl) return "";
        const r1 = fromEl.getBoundingClientRect();
        const r2 = toEl.getBoundingClientRect();
        const x1 = r1.left + r1.width / 2 - stageRect.left;
        const y1 = r1.top + r1.height / 2 - stageRect.top;
        const x2 = r2.left + r2.width / 2 - stageRect.left;
        const y2 = r2.top + r2.height / 2 - stageRect.top;
        const dx = Math.max(40, Math.abs(x2 - x1) * 0.48);
        const dir = x2 >= x1 ? 1 : -1;
        return `M ${x1.toFixed(1)} ${y1.toFixed(1)} C ${(x1 + dx * dir).toFixed(1)} ${y1.toFixed(1)}, ${(x2 - dx * dir).toFixed(1)} ${y2.toFixed(1)}, ${x2.toFixed(1)} ${y2.toFixed(1)}`;
    };

    if (isCanvasLoading) {
        svg.dataset.mode = "skeleton";
        const skelConns = [
            [stage.querySelector('[data-port-out="skel:src"]'), stage.querySelector('[data-port-in="skel:tun1"]')],
            [stage.querySelector('[data-port-out="skel:tun1"]'), stage.querySelector('[data-port-in="skel:dst1"]')],
            [stage.querySelector('[data-port-out="skel:src"]'), stage.querySelector('[data-port-in="skel:tun2"]')],
            [stage.querySelector('[data-port-out="skel:tun2"]'), stage.querySelector('[data-port-in="skel:dst2"]')],
        ];
        svg.innerHTML = skelConns.map(([a, b]) => {
            const d = computeBezierD(a, b);
            return d ? `<path class="n8n-wire is-skeleton" d="${d}"/>` : "";
        }).join("");
        return;
    }

    if (svg.dataset.mode === "skeleton") {
        svg.innerHTML = "";
    }
    svg.dataset.mode = "live";

    const layout = lastLayout || buildCanvasTopology(lastState.nodes, lastState.tunnels);
    lastLayout = layout;
    const activeTunKey = getActiveHighlightTunnelKey();

    const existingGroups = new Map();
    svg.querySelectorAll("g[data-wire-group]").forEach(grp => {
        const gKey = grp.getAttribute("data-wire-group");
        if (gKey) existingGroups.set(gKey, grp);
    });

    const hadExistingWires = existingGroups.size > 0;
    const seenKeys = new Set();
    const syncWireSegment = (wireKey, fromEl, toEl, edge, stCls, isHighlighted, showFlow) => {
        const d = computeBezierD(fromEl, toEl);
        if (!d) return;
        seenKeys.add(wireKey);

        let grp = existingGroups.get(wireKey);
        if (!grp) {
            grp = document.createElementNS(SVG_NS, "g");
            grp.setAttribute("data-wire-group", wireKey);

            const hit = document.createElementNS(SVG_NS, "path");
            hit.setAttribute("class", "n8n-wire-hit");
            hit.setAttribute("data-wire-role", "hit");

            const base = document.createElementNS(SVG_NS, "path");
            base.setAttribute("data-wire-role", "base");

            grp.appendChild(hit);
            grp.appendChild(base);
            svg.appendChild(grp);

            if (hadExistingWires || recentEnteringTunnelKeys.has(edge.tunKey)) {
                grp.classList.add("is-wire-entering");
                const clearWireEnter = () => grp.classList.remove("is-wire-entering");
                grp.addEventListener("animationend", clearWireEnter, { once: true });
                setTimeout(clearWireEnter, 320);
            }
        }

        grp.setAttribute("data-wire-tun", edge.tunKey);
        grp.setAttribute("data-wire-src", edge.srcDomId);
        grp.setAttribute("data-wire-dst", edge.dstDomId);

        const hit = grp.querySelector('[data-wire-role="hit"]');
        const base = grp.querySelector('[data-wire-role="base"]');
        let flow = grp.querySelector('[data-wire-role="flow"]');

        [hit, base].forEach(p => {
            if (!p) return;
            p.setAttribute("d", d);
            p.setAttribute("data-wire-tun", edge.tunKey);
            p.setAttribute("data-wire-src", edge.srcDomId);
            p.setAttribute("data-wire-dst", edge.dstDomId);
        });
        if (base) {
            base.setAttribute("class", `n8n-wire ${stCls}${isHighlighted ? " is-active" : ""}`);
        }

        if (showFlow) {
            if (!flow) {
                flow = document.createElementNS(SVG_NS, "path");
                flow.setAttribute("data-wire-role", "flow");
                grp.appendChild(flow);
            }
            flow.setAttribute("d", d);
            flow.setAttribute("data-wire-tun", edge.tunKey);
            flow.setAttribute("data-wire-src", edge.srcDomId);
            flow.setAttribute("data-wire-dst", edge.dstDomId);
            flow.setAttribute("class", `n8n-wire-flow${isHighlighted ? " is-active" : ""}`);
        } else if (flow) {
            flow.remove();
        }
    };

    layout.edges.forEach(edge => {
        const isHighlighted = isEdgeHighlighted(edge, activeTunKey);
        const stCls = !edge.isRegistered
            ? "is-unregistered"
            : (edge.status === "up" ? "is-up" : (edge.status === "degraded" ? "is-warn" : "is-down"));
        const showFlow = edge.isRegistered && edge.status === "up";

        syncWireSegment(
            `in:${edge.tunKey}:${edge.srcDomId}`,
            stage.querySelector(`[data-port-out="${CSS.escape(edge.srcDomId)}"]`),
            stage.querySelector(`[data-port-in="${CSS.escape(edge.tunDomId)}"]`),
            edge, stCls, isHighlighted, showFlow
        );
        syncWireSegment(
            `out:${edge.tunKey}:${edge.dstDomId}`,
            stage.querySelector(`[data-port-out="${CSS.escape(edge.tunDomId)}"]`),
            stage.querySelector(`[data-port-in="${CSS.escape(edge.dstDomId)}"]`),
            edge, stCls, isHighlighted, showFlow
        );
    });

    existingGroups.forEach((grp, gKey) => {
        if (!seenKeys.has(gKey)) grp.remove();
    });
    recentEnteringTunnelKeys.clear();
}

export function renderTunnelsCanvasSkeleton() {
    cancelWireAnimation();
    isCanvasLoading = true;
    const colSources = document.getElementById("n8nColSources");
    const colTunnels = document.getElementById("n8nColTunnels");
    const colExits = document.getElementById("n8nColExits");
    const bar = document.getElementById("n8nInspectorBar");
    if (!colSources || !colTunnels || !colExits) return;

    const skelCard = (portIn, portOut) => `
    <div class="n8n-node n8n-node-skeleton" aria-hidden="true">
        ${portIn ? `<span class="n8n-port n8n-port-in" data-port-in="${portIn}"></span>` : ""}
        <div class="n8n-skel-icon"></div>
        <div class="n8n-node-body">
            <div class="n8n-skel-line is-w65"></div>
            <div class="n8n-skel-line is-w85 is-sm"></div>
            <div class="n8n-skel-line is-w45 is-xs"></div>
        </div>
        ${portOut ? `<span class="n8n-port n8n-port-out" data-port-out="${portOut}"></span>` : ""}
    </div>`;

    colSources.innerHTML = skelCard(null, "skel:src");
    colTunnels.innerHTML = skelCard("skel:tun1", "skel:tun1") + skelCard("skel:tun2", "skel:tun2");
    colExits.innerHTML = skelCard("skel:dst1", null) + skelCard("skel:dst2", null);

    if (bar) {
        delete bar.dataset.inspKey;
        delete bar.dataset.inspSig;
        bar.innerHTML = `
        <div class="n8n-insp-info is-skel">
            <div class="n8n-insp-head">
                <span class="n8n-skel-pill"></span>
                <span class="n8n-skel-line is-w180"></span>
                <span class="n8n-skel-hint">${escapeHtml(t("tunnels.loading", {}, "Scanning servers and tunnels..."))}</span>
            </div>
            <div class="n8n-insp-route">
                <span class="n8n-skel-line is-w260 is-sm"></span>
            </div>
        </div>
        <div class="n8n-insp-actions">
            <span class="n8n-skel-btn"></span>
            <span class="n8n-skel-btn is-sm"></span>
            <span class="n8n-skel-btn is-sm"></span>
        </div>`;
    }
    scheduleRedrawCanvasWires();
}

export function renderTunnelsCanvasError(msg) {
    cancelWireAnimation();
    isCanvasLoading = false;
    const svg = document.getElementById("n8nWiresSvg");
    const colSources = document.getElementById("n8nColSources");
    const colTunnels = document.getElementById("n8nColTunnels");
    const colExits = document.getElementById("n8nColExits");
    const bar = document.getElementById("n8nInspectorBar");
    if (svg) svg.innerHTML = "";
    if (colSources) colSources.innerHTML = "";
    if (colExits) colExits.innerHTML = "";
    if (colTunnels) {
        colTunnels.innerHTML = `<div class="n8n-canvas-err-box">${escapeHtml(msg || "Failed to load topology")}</div>`;
    }
    if (bar) {
        delete bar.dataset.inspKey;
        delete bar.dataset.inspSig;
        bar.innerHTML = `
        <div class="n8n-inspector-empty">${escapeHtml(msg || "Failed to load topology")}</div>
        <div class="n8n-insp-actions">
            <button type="button" class="btn btn-primary btn-xs" data-act="retry-load"><span>${escapeHtml(t("tunnels.scan_btn", {}, "Scan & Refresh"))}</span></button>
        </div>`;
    }
}

export function scheduleRedrawCanvasWires() {
    if (redrawRaf) cancelAnimationFrame(redrawRaf);
    redrawRaf = requestAnimationFrame(() => {
        redrawRaf = 0;
        drawCanvasWires();
    });
}

/** Incrementally reconciles a canvas column by `data-recon-key`, preserving untouched DOM nodes and transient states. */
function reconcileColumn(colEl, descriptors) {
    if (!colEl) return;
    const existingByKey = new Map();
    Array.from(colEl.children).forEach(child => {
        const rk = child.getAttribute("data-recon-key");
        if (rk) {
            existingByKey.set(rk, child);
        } else {
            child.remove();
        }
    });

    const keepKeys = new Set(descriptors.map(d => d.key));
    existingByKey.forEach((el, rk) => {
        if (!keepKeys.has(rk)) el.remove();
    });

    const transientClasses = ["is-busy", "is-pending-delete", "is-deleting"];
    descriptors.forEach((desc, index) => {
        let nodeEl = existingByKey.get(desc.key);
        if (nodeEl) {
            if (nodeEl.getAttribute("data-render-sig") !== desc.sig) {
                const tpl = document.createElement("template");
                tpl.innerHTML = desc.html.trim();
                const fresh = tpl.content.firstElementChild;
                if (fresh) {
                    const activeTransient = transientClasses.filter(c => nodeEl.classList.contains(c));
                    const nextClass = fresh.getAttribute("class") || "";
                    nodeEl.setAttribute("class", nextClass.replace(/\bxfwd-enter-pop\b/g, "").trim());
                    activeTransient.forEach(c => nodeEl.classList.add(c));
                    for (const attr of Array.from(fresh.attributes)) {
                        if (attr.name !== "class") {
                            nodeEl.setAttribute(attr.name, attr.value);
                        }
                    }
                    nodeEl.innerHTML = fresh.innerHTML;
                    nodeEl.setAttribute("data-recon-key", desc.key);
                    nodeEl.setAttribute("data-render-sig", desc.sig);
                }
            }
            if (typeof desc.isSelected === "boolean" && nodeEl.classList.contains("n8n-node")) {
                nodeEl.classList.toggle("is-selected", desc.isSelected);
            }
        } else {
            const tpl = document.createElement("template");
            tpl.innerHTML = desc.html.trim();
            nodeEl = tpl.content.firstElementChild;
            if (!nodeEl) return;
            nodeEl.setAttribute("data-recon-key", desc.key);
            nodeEl.setAttribute("data-render-sig", desc.sig);
            if (nodeEl.classList.contains("xfwd-enter-pop")) {
                nodeEl.addEventListener("animationend", () => nodeEl.classList.remove("xfwd-enter-pop"), { once: true });
            }
        }

        const refChild = colEl.children[index] || null;
        if (refChild !== nodeEl) {
            colEl.insertBefore(nodeEl, refChild);
        }
    });
}

function buildEntryDescriptor(entry, columnKind, layout, enteringNodeIds, langKey = "en") {
    if (entry.kind === "node") {
        const n = entry.data;
        const prof = n.profile || {};
        const sshTest = n._last_ssh_test;
        const isSel = selectedItem?.kind === "node" && selectedItem.id === n.id;
        const sig = [
            langKey, columnKind, n.label, n.host, n.port, n.username, n.status, n.is_primary,
            n.key_enrolled, prof.cpu_cores, prof.ram_mb, prof.wan_mtu,
            sshTest ? `${sshTest.ok}:${Math.round(Number(sshTest.latency_ms) || 0)}:${sshTest.via_proxy ? 1 : 0}` : "",
        ].join("|");
        return {
            key: `node:${columnKind}:${n.id}`,
            sig,
            isSelected: isSel,
            html: renderServerCanvasNode(n, columnKind, layout, enteringNodeIds),
        };
    }
    const u = entry.data;
    const isSel = selectedItem?.kind === "unreg" && selectedItem.id === u.id;
    return {
        key: `unreg:${columnKind}:${u.id}`,
        sig: `${langKey}|${columnKind}|${u.host}|${u.tunIp}`,
        isSelected: isSel,
        html: renderUnregisteredPeerNode(u, columnKind),
    };
}

function buildTunnelDescriptor(item, enteringTunnelKeys, langKey = "en") {
    const { tun, isRegistered, key, idx } = item;
    const isSel = selectedItem?.kind === "tunnel" && selectedItem.id === key;
    const ir = tun.iran;
    const kh = tun.kharej;
    const sig = [
        langKey, idx, tun.label, tun.protocol, tun.status, isRegistered ? "1" : "0",
        tun.mtu, tun.port, tun.subnet_prefix, tun.carrier, tun.direction, tun.encap,
        tun.ipx_profile, tun.encrypt ? "1" : "0", tun.algorithm, tun.health_port,
        tun.local_spoof, tun.remote_spoof,
        tun.spoof_ip || ir?.spoof_ip || kh?.spoof_ip, tun.remote_port, tun.local_port, tun.transport,
        ir?.ifname, kh?.ifname, ir?.id, kh?.id, tun.source,
    ].join("|");
    return {
        key: `tun:${key}`,
        sig,
        isSelected: isSel,
        html: renderTunnelCanvasNode(item, enteringTunnelKeys),
    };
}

export function renderTunnelsCanvas(nodes, tunnels, nodeErrors, protoMeta, animOpts = {}) {
    const wasSkeleton = isCanvasLoading;
    isCanvasLoading = false;
    lastState = {
        nodes: Array.isArray(nodes) ? nodes : [],
        tunnels: Array.isArray(tunnels) ? tunnels : [],
        nodeErrors: nodeErrors || {},
        protoMeta: protoMeta || {},
    };

    const enteringNodeIds = animOpts?.enteringNodeIds || null;
    const enteringTunnelKeys = animOpts?.enteringTunnelKeys || null;

    const stage = document.getElementById("n8nFlowStage");
    const colSources = document.getElementById("n8nColSources");
    const colTunnels = document.getElementById("n8nColTunnels");
    const colExits = document.getElementById("n8nColExits");
    if (!colSources || !colTunnels || !colExits) return;

    const layout = buildCanvasTopology(lastState.nodes, lastState.tunnels);
    lastLayout = layout;
    ensureValidSelection(layout);

    if (wasSkeleton) {
        colSources.innerHTML = "";
        colTunnels.innerHTML = "";
        colExits.innerHTML = "";
    }

    const langKey = document.documentElement?.getAttribute("lang") || document.documentElement?.dir || "en";
    const sourceDescriptors = layout.sourceColumns.length > 0
        ? layout.sourceColumns.map(entry => buildEntryDescriptor(entry, "source", layout, enteringNodeIds, langKey))
        : [{
            key: "ghost:add-node-src",
            sig: `ghost:add-node-src|${langKey}`,
            html: `<button type="button" class="n8n-ghost-node" data-ghost-action="add-node">${PLUS_ICON_MD}<span>${escapeHtml(stripBtnLeadingPlus(t("nodes.add_btn", {}, "Add Server Node")))}</span></button>`,
        }];
    reconcileColumn(colSources, sourceDescriptors);

    const tunnelDescriptors = layout.tunnelItems.length > 0
        ? layout.tunnelItems.map(item => buildTunnelDescriptor(item, enteringTunnelKeys, langKey))
        : [{
            key: "ghost:create-tunnel",
            sig: `ghost:create-tunnel|${langKey}`,
            html: `<button type="button" class="n8n-ghost-node" data-ghost-action="create-tunnel">${PLUS_ICON_MD}<span>${escapeHtml(stripBtnLeadingPlus(t("tunnels.ghost_add_tunnel", {}, "Deploy First Tunnel")))}</span></button>`,
        }];
    reconcileColumn(colTunnels, tunnelDescriptors);

    const exitDescriptors = layout.exitColumns.map(entry => buildEntryDescriptor(entry, "exit", layout, enteringNodeIds, langKey));
    exitDescriptors.push({
        key: "ghost:add-exit",
        sig: `ghost:add-exit|${langKey}`,
        html: `<button type="button" class="n8n-ghost-node" data-ghost-action="add-node">${PLUS_ICON_MD}<span>${escapeHtml(stripBtnLeadingPlus(t("tunnels.ghost_add_exit", {}, "+ Add Exit Server")))}</span></button>`,
    });
    reconcileColumn(colExits, exitDescriptors);

    recentEnteringTunnelKeys = new Set(enteringTunnelKeys || []);
    const hasEnteringItems = Boolean((enteringNodeIds && enteringNodeIds.size > 0) || recentEnteringTunnelKeys.size > 0);
    renderInspector(layout);
    if (wasSkeleton && stage) {
        stage.classList.remove("is-entering");
        void stage.offsetWidth;
        stage.classList.add("is-entering");
        stage.addEventListener("animationend", () => stage.classList.remove("is-entering"), { once: true });
    }
    if (hasEnteringItems) {
        animateWiresForDuration(280);
    } else {
        scheduleRedrawCanvasWires();
    }
}

export function initTunnelsCanvas(handlers) {
    actionHandlers = handlers || {};
    scheduleRedrawCanvasWires();

    const stage = document.getElementById("n8nFlowStage");
    if (stage) {
        if (typeof ResizeObserver === "function" && !resizeObserver) {
            resizeObserver = new ResizeObserver(() => scheduleRedrawCanvasWires());
            resizeObserver.observe(stage);
        }

        stage.addEventListener("click", e => {
            const sshBtn = e.target.closest("button[data-act='test-node-ssh']");
            if (sshBtn) {
                e.stopPropagation();
                const nodeId = sshBtn.getAttribute("data-node-id") || "";
                if (nodeId && (selectedItem?.kind !== "node" || selectedItem?.id !== nodeId)) {
                    applySelectionChange({ kind: "node", id: nodeId });
                }
                if (nodeId) actionHandlers.onTestNodeSsh?.(nodeId);
                return;
            }
            const specBtn = e.target.closest("button[data-act='tunnel-details']");
            if (specBtn) {
                e.stopPropagation();
                const idx = parseInt(specBtn.getAttribute("data-idx") || "-1", 10);
                const parentCard = specBtn.closest("[data-entity-kind='tunnel']");
                const tunId = parentCard?.getAttribute("data-entity-id");
                if (tunId && (selectedItem?.kind !== "tunnel" || selectedItem?.id !== tunId)) {
                    applySelectionChange({ kind: "tunnel", id: tunId });
                }
                if (idx >= 0) actionHandlers.onInspectTunnel?.(idx);
                return;
            }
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
                const nextId = wireHit.getAttribute("data-wire-tun");
                if (selectedItem?.kind === "tunnel" && selectedItem?.id === nextId) return;
                applySelectionChange({ kind: "tunnel", id: nextId });
                return;
            }
            const nodeCard = e.target.closest("[data-entity-kind]");
            if (nodeCard) {
                const nextKind = nodeCard.getAttribute("data-entity-kind");
                const nextId = nodeCard.getAttribute("data-entity-id");
                if (selectedItem?.kind === nextKind && selectedItem?.id === nextId) return;
                applySelectionChange({ kind: nextKind, id: nextId });
            }
        });

        stage.addEventListener("mouseover", e => {
            const nodeCard = e.target.closest("[data-entity-kind]");
            const wireHit = !nodeCard ? e.target.closest("[data-wire-tun]") : null;
            const nextHover = nodeCard
                ? { kind: nodeCard.getAttribute("data-entity-kind"), id: nodeCard.getAttribute("data-entity-id") }
                : (wireHit ? { kind: "tunnel", id: wireHit.getAttribute("data-wire-tun") } : null);
            if ((hoveredItem?.kind || null) !== (nextHover?.kind || null) || (hoveredItem?.id || null) !== (nextHover?.id || null)) {
                hoveredItem = nextHover;
                updateWireHighlights();
            }
        });

        stage.addEventListener("mouseleave", () => {
            if (hoveredItem) {
                hoveredItem = null;
                updateWireHighlights();
            }
        });
    }

    document.getElementById("n8nInspectorBar")?.addEventListener("click", e => {
        const btn = e.target.closest("[data-act]");
        if (!btn) return;
        const act = btn.getAttribute("data-act");
        const idx = parseInt(btn.getAttribute("data-idx") || "-1", 10);
        const nodeId = btn.getAttribute("data-node-id") || "";
        if (act === "tunnel-details" && idx >= 0) actionHandlers.onInspectTunnel?.(idx);
        if (act === "test-tunnel" && idx >= 0) actionHandlers.onTestTunnel?.(idx);
        if (act === "speedtest-tunnel" && idx >= 0) actionHandlers.onSpeedTestTunnel?.(idx);
        if (act === "use-rule" && idx >= 0) actionHandlers.onUseTunnelRule?.(idx);
        if (act === "rebuild-tunnel" && idx >= 0) actionHandlers.onRebuildTunnel?.(idx);
        if (act === "tunnel-op" && idx >= 0) actionHandlers.onTunnelAction?.(idx, btn.getAttribute("data-op"));
        if (act === "test-node-ssh" && nodeId) actionHandlers.onTestNodeSsh?.(nodeId);
        if (act === "refresh-node" && nodeId) actionHandlers.onRefreshNode?.(nodeId);
        if (act === "node-ookla" && nodeId) actionHandlers.onNodeOokla?.(nodeId);
        if (act === "edit-node" && nodeId) actionHandlers.onEditNode?.(nodeId);
        if (act === "delete-node" && nodeId) actionHandlers.onDeleteNode?.(nodeId);
        if (act === "connect-node" && nodeId) {
            const defRole = btn.getAttribute("data-default-role") || (btn.getAttribute("data-is-primary") === "1" ? "iran" : "kharej");
            actionHandlers.onCreateTunnel?.(defRole === "kharej" ? { kharejNodeId: nodeId } : { iranNodeId: nodeId });
        }
        if (act === "enroll-unreg") {
            actionHandlers.onAddNode?.({
                host: btn.getAttribute("data-host") || "",
                roleHint: btn.getAttribute("data-role") || "kharej",
            });
        }
        if (act === "retry-load") {
            actionHandlers.onRetryLoad?.();
        }
    });

    window.addEventListener("resize", scheduleRedrawCanvasWires);
    onLanguageChanged(() => {
        renderTunnelsCanvas(lastState.nodes, lastState.tunnels, lastState.nodeErrors, lastState.protoMeta);
    });
}
