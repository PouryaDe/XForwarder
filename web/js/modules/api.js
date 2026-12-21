/**
 * XForwarder - API Client & HTTP Transport Subsystem
 */

import { showToast } from "./utils.js";

// Valid SPA section path segments (hash-free clean URL routing)
export const VALID_SECTIONS = ["rules", "overview", "traffic", "tunnels", "routing", "services", "security", "updates", "logs"];
const SECTION_SUFFIX_RE = /\/(rules|overview|traffic|tunnels|routing|services|security|updates|logs)$/i;

// Dynamically compute base path & API prefix (supports custom security secret paths & section subpaths)
const rawCleanPath = window.location.pathname.replace(/\/index\.html?$/i, "").replace(/\/+$/, "");
export const BASE_PATH = rawCleanPath.replace(SECTION_SUFFIX_RE, "");
export const API_BASE = BASE_PATH ? `${BASE_PATH}/api` : "/api";

// Global fetch interceptor: guarantees credentials: "same-origin", X-Session-Token, and bounded timeout across ALL modules
if (typeof window !== "undefined" && typeof window.fetch === "function") {
    const _nativeFetch = window.fetch;
    // Endpoints allowed extra time (90s) for remote SSH/update/bulk sync or 50-probe sweeps
    const _LONG_API_RE = /\/api\/(?:v1\/)?(?:system\/(?:update|optimize|transport-test|spoof-test)|services\/restart|tunnels|nodes|dsr-routing|test-loss|test-target|metrics\/trigger-round|import|config\/import|rules\/bulk-edit)(?=\/|\?|$)/;
    window.fetch = async function (resource, init = {}) {
        let url = "";
        if (typeof resource === "string") {
            url = resource;
        } else if (resource && typeof resource.url === "string") {
            url = resource.url;
        }

        const isApiCall = url.includes("/api/") || (typeof resource === "string" && resource.startsWith("/api"));
        let timeoutId = null;

        if (isApiCall) {
            init = { ...(init || {}) };
            const headers = new Headers(init.headers || {});

            if (!init.credentials) {
                init.credentials = "same-origin";
            }

            try {
                const token = localStorage.getItem("xfwd_token");
                if (token && !headers.has("X-Session-Token")) {
                    headers.set("X-Session-Token", token);
                }
            } catch (e) {}

            init.headers = headers;

            const hasCallerSignal = Boolean(
                init.signal || (typeof Request !== "undefined" && resource instanceof Request && resource.signal)
            );
            if (!hasCallerSignal && typeof AbortController === "function") {
                const controller = new AbortController();
                init.signal = controller.signal;
                const timeoutMs = _LONG_API_RE.test(url) ? 90000 : 25000;
                timeoutId = setTimeout(() => {
                    try {
                        controller.abort(new DOMException("Request timed out", "TimeoutError"));
                    } catch (_) {
                        controller.abort();
                    }
                }, timeoutMs);
            }
        }

        try {
            return await _nativeFetch.call(this, resource, init);
        } finally {
            if (timeoutId !== null) clearTimeout(timeoutId);
        }
    };
}

export async function fetchApi(endpoint, options = {}) {
    const url = endpoint.startsWith("http") ? endpoint : `${API_BASE}${endpoint.startsWith("/") ? "" : "/"}${endpoint}`;
    const headers = {
        "Accept": "application/json",
        ...(options.headers || {})
    };

    try {
        const token = localStorage.getItem("xfwd_token");
        if (token && !headers["X-Session-Token"]) {
            headers["X-Session-Token"] = token;
        }
    } catch (e) {}

    if (options.body && typeof options.body === "object" && !(options.body instanceof FormData)) {
        headers["Content-Type"] = "application/json";
        options.body = JSON.stringify(options.body);
    }

    try {
        const res = await fetch(url, {
            ...options,
            headers,
            credentials: "same-origin"
        });

        if (res.status === 401) {
            // Unauthorized / session expired
            const isCurrentlyAuthed = localStorage.getItem("xfwd_authenticated") === "1" || !!localStorage.getItem("xfwd_token");
            if (isCurrentlyAuthed && !url.includes("/login") && !url.includes("/me")) {
                try {
                    localStorage.removeItem("xfwd_authenticated");
                    localStorage.removeItem("xfwd_token");
                    localStorage.removeItem("xfwd_username");
                } catch (e) {}
                document.documentElement.classList.remove("pre-auth");
                document.querySelectorAll(".modal-backdrop.show").forEach(el => el.classList.remove("show"));
                try {
                    window.dispatchEvent(new CustomEvent("xfwd:auth-expired"));
                } catch (e) {}
                const loginScreen = document.getElementById("loginScreen");
                const dashboardScreen = document.getElementById("dashboardScreen");
                if (dashboardScreen) dashboardScreen.style.display = "none";
                if (loginScreen) loginScreen.style.display = "grid";
                showToast("Session expired. Please sign in again.", "warning");
            }
        }

        let data = null;
        const contentType = res.headers.get("content-type") || "";
        if (contentType.includes("application/json")) {
            data = await res.json();
        } else {
            const text = await res.text();
            data = { text };
        }

        return {
            ok: res.ok,
            status: res.status,
            data
        };
    } catch (err) {
        return {
            ok: false,
            status: 0,
            error: err.message || "Network error"
        };
    }
}
