/**
 * XForwarder - Ovira Ambient Lighting, Cursor Dot-Matrix, Card Spotlight & Spring Nav Indicator
 * Pure Vanilla ES6+ Module (zero external dependencies)
 */

const SPOTLIGHT_SELECTOR = [
    ".rule-card",
    ".rule-list-row",
    ".stat-card",
    ".telemetry-card",
    ".overview-card",
    ".network-card",
    ".engines-card",
    ".main-panel",
    ".login-card",
    ".tunnel-card",
    ".metrics-kpi-card",
    ".switch-log-card"
].join(", ");

let effectsInitialized = false;
let tunnelCanvasInitialized = false;
let navResizeObserver = null;

/**
 * Computes and writes CSS custom properties for the active navigation pill.
 * Hides the indicator cleanly when the sidebar is collapsed/hidden (offsetHeight === 0).
 * @param {HTMLElement} nav - The `.sidebar-nav` container element.
 */
function syncNavIndicatorMetrics(nav) {
    if (!nav) return;
    const active = nav.querySelector(".nav-item.active");
    if (active && active.offsetHeight > 0) {
        nav.style.setProperty("--ind-x", `${active.offsetLeft}px`);
        nav.style.setProperty("--ind-y", `${active.offsetTop}px`);
        nav.style.setProperty("--ind-w", `${active.offsetWidth}px`);
        nav.style.setProperty("--ind-h", `${active.offsetHeight}px`);
        nav.style.setProperty("--ind-o", "1");
    } else {
        nav.style.setProperty("--ind-o", "0");
    }
}

/**
 * Tracks fine pointer coordinates via requestAnimationFrame for the cursor-lit
 * ambient dot matrix and per-card radial spotlight hover effect.
 */
export function initAmbientEffects() {
    if (effectsInitialized || typeof window === "undefined") return;
    effectsInitialized = true;

    const reducedMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const finePointer = window.matchMedia && window.matchMedia("(pointer: fine)").matches;
    if (reducedMotion || !finePointer) return;

    const root = document.documentElement;
    const dotsLit = document.querySelector(".ambient .dots.lit");
    let rafId = 0;
    let lastEvent = null;
    let lastCard = null;
    let lastMx = "";
    let lastMy = "";

    const flush = () => {
        rafId = 0;
        if (!lastEvent) return;
        if (dotsLit) {
            dotsLit.style.setProperty("--cx", `${lastEvent.clientX}px`);
            dotsLit.style.setProperty("--cy", `${lastEvent.clientY}px`);
        }

        const target = lastEvent.target;
        const card = target && typeof target.closest === "function" ? target.closest(SPOTLIGHT_SELECTOR) : null;
        if (card) {
            const rect = card.getBoundingClientRect();
            const mx = `${Math.round(lastEvent.clientX - rect.left)}px`;
            const my = `${Math.round(lastEvent.clientY - rect.top)}px`;
            if (card !== lastCard || mx !== lastMx || my !== lastMy) {
                card.style.setProperty("--mx", mx);
                card.style.setProperty("--my", my);
                lastCard = card;
                lastMx = mx;
                lastMy = my;
            }
        }
    };

    const clearPointer = () => {
        lastEvent = null;
        if (rafId && typeof cancelAnimationFrame === "function") {
            cancelAnimationFrame(rafId);
            rafId = 0;
        }
        if (root.dataset.pointer) delete root.dataset.pointer;
    };

    window.addEventListener(
        "pointermove",
        (e) => {
            lastEvent = e;
            const inWorkflowCanvas = e.target && typeof e.target.closest === "function" && e.target.closest(".n8n-canvas-shell");
            if (inWorkflowCanvas) {
                if (root.dataset.pointer) delete root.dataset.pointer;
                return;
            }
            if (!root.dataset.pointer) root.dataset.pointer = "on";
            if (!rafId) {
                rafId = requestAnimationFrame(flush);
            }
        },
        { passive: true }
    );

    // Clear ambient cursor glow when leaving the viewport or switching windows
    root.addEventListener("mouseleave", clearPointer, { passive: true });
    window.addEventListener("pointercancel", clearPointer, { passive: true });
    window.addEventListener("blur", clearPointer);
}

/**
 * Synchronizes the spring-animated sliding indicator behind the active `.nav-item`
 * and attaches a single ResizeObserver for responsive / font-load reflows.
 */
export function updateNavIndicator() {
    if (typeof document === "undefined") return;
    const nav = document.querySelector(".sidebar-nav");
    if (!nav) return;

    syncNavIndicatorMetrics(nav);

    // Defer `data-ready` by one frame so the initial mount snaps without an unwanted slide
    if (!nav.hasAttribute("data-ready")) {
        requestAnimationFrame(() => nav.setAttribute("data-ready", ""));
    }

    if (!navResizeObserver && typeof ResizeObserver !== "undefined") {
        navResizeObserver = new ResizeObserver(() => syncNavIndicatorMetrics(nav));
        navResizeObserver.observe(nav);
    }
}

/**
 * Parses a CSS hex or rgb/rgba color into `{r, g, b}` for canvas rendering.
 * Falls back to XForwarder signature violet (`#8b74ff`) if unparseable.
 */
function parseCssRgb(colorStr, fallback = { r: 139, g: 116, b: 255 }) {
    if (!colorStr) return fallback;
    const raw = colorStr.trim();
    if (raw.startsWith("#")) {
        let hex = raw.slice(1);
        if (hex.length === 3 || hex.length === 4) {
            hex = hex.slice(0, 3).split("").map((ch) => ch + ch).join("");
        }
        if (hex.length >= 6) {
            const r = parseInt(hex.slice(0, 2), 16);
            const g = parseInt(hex.slice(2, 4), 16);
            const b = parseInt(hex.slice(4, 6), 16);
            if (!Number.isNaN(r) && !Number.isNaN(g) && !Number.isNaN(b)) {
                return { r, g, b };
            }
        }
    }
    const m = raw.match(/rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)/i);
    if (m) {
        return {
            r: Math.round(Number(m[1]) || 0),
            g: Math.round(Number(m[2]) || 0),
            b: Math.round(Number(m[3]) || 0)
        };
    }
    return fallback;
}

/**
 * Splits `.login-pitch-title` text into per-word `.w > span` wrappers for
 * staggered editorial reveal without breaking Arabic/Persian word joining.
 */
export function animateLoginPitchWords() {
    if (typeof document === "undefined") return;
    const el = document.querySelector(".login-pitch-title");
    if (!el) return;
    const text = (el.textContent || "").replace(/\s+/g, " ").trim();
    if (!text) return;

    const words = text.split(" ");
    const frag = document.createDocumentFragment();
    words.forEach((word, idx) => {
        const outer = document.createElement("span");
        outer.className = "w";
        const inner = document.createElement("span");
        inner.style.setProperty("--i", String(idx));
        inner.textContent = word;
        outer.appendChild(inner);
        frag.appendChild(outer);
        if (idx < words.length - 1) {
            frag.appendChild(document.createTextNode(" "));
        }
    });
    el.textContent = "";
    el.appendChild(frag);
}

/**
 * Renders the 3D perspective wireframe bore-tunnel and radial speed-sparks
 * inside `#loginTunnelCanvas` using the active XForwarder purple-indigo palette.
 * Pauses automatically when `#loginScreen` is hidden or the tab is backgrounded.
 */
export function initLoginTunnelCanvas() {
    if (typeof window === "undefined" || typeof document === "undefined") return;
    animateLoginPitchWords();

    if (tunnelCanvasInitialized) return;
    const canvas = document.getElementById("loginTunnelCanvas");
    const container = canvas ? canvas.closest(".login-art") : null;
    if (!canvas || !container) return;

    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    tunnelCanvasInitialized = true;

    const reducedMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    let width = 0;
    let height = 0;
    let dpr = 1;
    let rafId = 0;
    let lastTs = 0;
    let phase = 0;

    let palette = {
        accent: { r: 139, g: 116, b: 255 },
        accent2: { r: 91, g: 140, b: 255 },
        isLight: false
    };

    const refreshPalette = () => {
        const root = document.documentElement;
        const styles = getComputedStyle(root);
        palette = {
            accent: parseCssRgb(styles.getPropertyValue("--accent"), { r: 139, g: 116, b: 255 }),
            accent2: parseCssRgb(styles.getPropertyValue("--accent-2"), { r: 91, g: 140, b: 255 }),
            isLight: root.getAttribute("data-theme") === "light"
        };
    };

    const sparks = Array.from({ length: 26 }, (_, idx) => ({
        angle: -Math.PI * 0.96 + (idx / 25) * Math.PI * 0.92 + ((idx % 3) - 1) * 0.04,
        depth: (idx * 0.137) % 1,
        speed: 0.28 + ((idx * 19) % 10) * 0.032,
        length: 0.05 + (idx % 4) * 0.025,
        alt: idx % 2 === 1
    }));

    const resize = () => {
        const rect = container.getBoundingClientRect();
        width = Math.max(1, Math.round(rect.width));
        height = Math.max(1, Math.round(rect.height));
        dpr = Math.min(window.devicePixelRatio || 1, 2);
        canvas.width = Math.round(width * dpr);
        canvas.height = Math.round(height * dpr);
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    };

    const isLoginVisible = () => {
        if (document.hidden) return false;
        const root = document.documentElement;
        if (root.classList.contains("pre-auth")) return false;
        const screen = document.getElementById("loginScreen");
        if (!screen || screen.style.display === "none") return false;
        return container.offsetWidth > 0 && container.offsetHeight > 0;
    };

    const rgba = (c, a) => `rgba(${c.r}, ${c.g}, ${c.b}, ${Math.max(0, Math.min(1, a)).toFixed(3)})`;

    const drawFrame = (dt) => {
        if (width <= 1 || height <= 1) return;
        phase = (phase + dt * 0.16) % 1;

        ctx.clearRect(0, 0, width, height);

        const vx = width * 0.5;
        const vy = height * 0.44;
        const maxR = Math.max(width, height) * 0.58;
        const { accent, accent2, isLight } = palette;

        // 1. Vanishing-point purple radial sun glow
        const sunR = Math.min(width, height) * 0.42;
        const sunGrad = ctx.createRadialGradient(vx, vy, 0, vx, vy, sunR);
        sunGrad.addColorStop(0, rgba(accent, isLight ? 0.48 : 0.62));
        sunGrad.addColorStop(0.28, rgba(accent2, isLight ? 0.18 : 0.22));
        sunGrad.addColorStop(0.65, rgba(accent, isLight ? 0.05 : 0.06));
        sunGrad.addColorStop(1, rgba(accent, 0));
        ctx.fillStyle = sunGrad;
        ctx.beginPath();
        ctx.arc(vx, vy, sunR, 0, Math.PI * 2);
        ctx.fill();

        // 2. Perspective floor lanes
        const laneAngles = [-0.62, -0.25, 0.25, 0.62];
        ctx.save();
        ctx.lineWidth = 1.15;
        ctx.setLineDash([5, 14]);
        ctx.lineDashOffset = -phase * 190;
        laneAngles.forEach((tilt, idx) => {
            const x1 = vx + Math.sin(tilt) * (width * 0.03);
            const y1 = vy + 18;
            const x2 = vx + Math.sin(tilt) * (width * 0.85);
            const y2 = height + 40;
            const laneColor = idx === 1 || idx === 2 ? accent : accent2;
            const grad = ctx.createLinearGradient(x1, y1, x2, y2);
            grad.addColorStop(0, rgba(laneColor, 0.02));
            grad.addColorStop(0.45, rgba(laneColor, isLight ? 0.28 : 0.24));
            grad.addColorStop(1, rgba(laneColor, 0.04));
            ctx.strokeStyle = grad;
            ctx.beginPath();
            ctx.moveTo(x1, y1);
            ctx.lineTo(x2, y2);
            ctx.stroke();
        });
        ctx.restore();

        // 3. Advancing arched tunnel ribs with top glowing lamps
        const ribCount = 12;
        for (let i = 0; i < ribCount; i++) {
            const t = (i / ribCount + phase) % 1;
            const depth = Math.pow(t, 2.35);
            const r = 14 + depth * maxR;
            const legBottom = vy + r * 1.18;
            const alpha = Math.sin(Math.min(1, t * 1.15) * Math.PI) * (isLight ? 0.68 : 0.82);
            if (alpha <= 0.015) continue;

            const mix = (i % 3 === 0) ? accent2 : accent;
            ctx.strokeStyle = rgba(mix, alpha * 0.72);
            ctx.lineWidth = 0.8 + depth * 1.25;
            ctx.beginPath();
            ctx.moveTo(vx - r, legBottom);
            ctx.lineTo(vx - r, vy);
            ctx.arc(vx, vy, r, Math.PI, 0, false);
            ctx.lineTo(vx + r, legBottom);
            ctx.stroke();

            // Glowing top-center tunnel lamp
            const lampHalf = Math.max(4, r * 0.12);
            const lampY = vy - r;
            ctx.save();
            ctx.strokeStyle = rgba(accent, Math.min(1, alpha * 1.15));
            ctx.lineWidth = 1.6 + depth * 2.2;
            ctx.lineCap = "round";
            ctx.shadowColor = rgba(accent, 0.9);
            ctx.shadowBlur = 6 + depth * 10;
            ctx.beginPath();
            ctx.moveTo(vx - lampHalf, lampY);
            ctx.lineTo(vx + lampHalf, lampY);
            ctx.stroke();
            ctx.restore();
        }

        // 4. Radial speed-sparks
        sparks.forEach((sp) => {
            sp.depth = (sp.depth + dt * sp.speed) % 1;
            const d1 = Math.pow(sp.depth, 2.1);
            const d2 = Math.pow(Math.min(1, sp.depth + sp.length), 2.1);
            const r1 = 18 + d1 * maxR * 1.05;
            const r2 = 18 + d2 * maxR * 1.05;
            const c = sp.alt ? accent2 : accent;
            const alpha = Math.sin(sp.depth * Math.PI) * (isLight ? 0.55 : 0.75);
            if (alpha <= 0.02) return;

            ctx.strokeStyle = rgba(c, alpha);
            ctx.lineWidth = 1.1 + d1 * 1.1;
            ctx.lineCap = "round";
            ctx.beginPath();
            ctx.moveTo(vx + Math.cos(sp.angle) * r1, vy + Math.sin(sp.angle) * r1);
            ctx.lineTo(vx + Math.cos(sp.angle) * r2, vy + Math.sin(sp.angle) * r2);
            ctx.stroke();
        });
    };

    const tick = (ts) => {
        rafId = 0;
        if (!isLoginVisible()) return;
        const dt = lastTs ? Math.min(0.05, (ts - lastTs) / 1000) : 0.016;
        lastTs = ts;
        try {
            drawFrame(dt);
        } catch (_) {
            return;
        }
        if (!reducedMotion) {
            rafId = requestAnimationFrame(tick);
        }
    };

    const scheduleLoop = () => {
        try {
            refreshPalette();
            resize();
        } catch (_) {
            return;
        }
        if (!isLoginVisible()) return;
        if (reducedMotion) {
            try { drawFrame(0); } catch (_) {}
            return;
        }
        if (!rafId) {
            lastTs = 0;
            rafId = requestAnimationFrame(tick);
        }
    };

    canvas.classList.add("is-ready");
    refreshPalette();
    resize();

    if (typeof ResizeObserver !== "undefined") {
        const ro = new ResizeObserver(() => {
            resize();
            if (reducedMotion && isLoginVisible()) drawFrame(0);
        });
        ro.observe(container);
    }
    window.addEventListener("resize", resize, { passive: true });
    document.addEventListener("visibilitychange", scheduleLoop);
    window.addEventListener("xfwd:auth-expired", scheduleLoop);
    window.addEventListener("xfwd:langchange", animateLoginPitchWords);

    if (typeof MutationObserver !== "undefined") {
        const mo = new MutationObserver(() => {
            refreshPalette();
            if (isLoginVisible() && !rafId) {
                scheduleLoop();
            }
        });
        mo.observe(document.documentElement, {
            attributes: true,
            attributeFilter: ["data-theme", "class"]
        });
        const loginScreen = document.getElementById("loginScreen");
        if (loginScreen) {
            mo.observe(loginScreen, {
                attributes: true,
                attributeFilter: ["style"]
            });
        }
    }

    scheduleLoop();
}
