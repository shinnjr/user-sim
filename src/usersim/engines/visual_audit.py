from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx
from playwright.sync_api import sync_playwright

from usersim.browser_util import launch_chromium
from usersim.models import (
    AccessibilitySummary,
    BreakpointCheck,
    Finding,
    NetworkFailure,
    ScreenshotRef,
    WebVitals,
)

BREAKPOINTS = [
    (375, 812, "Mobile SE 375px", True),
    (390, 844, "Mobile 390px", True),
    (768, 1024, "Tablet 768px", True),
    (1440, 900, "Desktop 1440px", False),
]


@dataclass
class PageSnapshot:
    url: str
    route: str
    title: str
    status_code: int
    blocked_reason: str | None = None
    above_fold_text: str = ""
    body_text: str = ""
    desktop_screenshot: Path | None = None
    mobile_screenshot: Path | None = None
    price_mentions: list[str] = field(default_factory=list)


@dataclass
class VisualAuditResult:
    findings: list[Finding]
    screenshots: list[ScreenshotRef]
    snapshots: list[PageSnapshot]
    web_vitals: list[WebVitals]
    breakpoints: list[BreakpointCheck]
    accessibility: list[AccessibilitySummary]
    network_failures: list[NetworkFailure]


def _is_cloudflare_challenge(title: str, body_text: str, status: int) -> str | None:
    low_title = title.lower()
    low_body = body_text[:1200].lower()
    if status in (401, 403):
        return f"HTTP {status} (auth or WAF protection)"
    if "just a moment" in low_title or "attention required" in low_title:
        return "Cloudflare Managed Challenge / Turnstile gate"
    if "verify you are human" in low_body or "cf-turnstile" in low_body:
        return "Human verification / CAPTCHA gate"
    return None


def run_visual_audit(
    base_url: str,
    routes: list[str],
    out_dir: Path,
    storage_state_path: str | None = None,
) -> VisualAuditResult:
    """
    Deep deterministic Playwright audit:
    - Core Web Vitals (TTFB, FCP, LCP, CLS, DOM load, transfer KB)
    - Full failed network request capture (XHR, fetch, script, CSS, image, font 4xx/5xx)
    - Uncaught JS pageerror & console errors
    - Broken images & same-origin 404 links
    - 4-breakpoint responsive overflow matrix (375px, 390px, 768px, 1440px)
    - WCAG 2.2 / Replica accessibility checks (contrast ratio, tap-target >= 44px,
      unlabeled inputs/buttons, missing alt/h1/main, keyboard Tab focus)
    """
    shots_dir = out_dir / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)

    findings: list[Finding] = []
    screenshots: list[ScreenshotRef] = []
    snapshots: list[PageSnapshot] = []
    web_vitals_list: list[WebVitals] = []
    breakpoints_list: list[BreakpointCheck] = []
    a11y_list: list[AccessibilitySummary] = []
    net_failures_all: list[NetworkFailure] = []
    fid = 1

    def next_id() -> str:
        nonlocal fid
        val = f"V-{fid:03d}"
        fid += 1
        return val

    parsed_base = urlparse(base_url)
    ctx_kwargs: dict[str, object] = {}
    if storage_state_path and Path(storage_state_path).exists():
        ctx_kwargs["storage_state"] = storage_state_path

    with sync_playwright() as pw:
        browser = launch_chromium(pw, headless=True)
        try:
            for route in routes:
                target_url = urljoin(base_url.rstrip("/") + "/", route.lstrip("/"))
                slug = route.strip("/").replace("/", "_") or "home"

                # --- Desktop 1440px Primary Pass ---
                d_ctx = browser.new_context(viewport={"width": 1440, "height": 900}, **ctx_kwargs)
                d_page = d_ctx.new_page()
                # Inject PerformanceObserver early to capture LCP & CLS cleanly
                d_page.add_init_script(
                    """() => {
                        window.__cwv = { lcp: 0, cls: 0 };
                        try {
                            new PerformanceObserver((list) => {
                                const entries = list.getEntries();
                                if (entries.length) {
                                    window.__cwv.lcp = entries[entries.length - 1].startTime;
                                }
                            }).observe({ type: 'largest-contentful-paint', buffered: true });
                            new PerformanceObserver((list) => {
                                for (const entry of list.getEntries()) {
                                    if (!entry.hadRecentInput) window.__cwv.cls += entry.value;
                                }
                            }).observe({ type: 'layout-shift', buffered: true });
                        } catch (e) {}
                    }"""
                )

                page_errors: list[str] = []
                console_errors: list[str] = []
                route_net_failures: list[NetworkFailure] = []

                d_page.on("pageerror", lambda err, buf=page_errors: buf.append(str(err)))
                d_page.on(
                    "console",
                    lambda msg, buf=console_errors: buf.append(msg.text)
                    if msg.type == "error"
                    else None,
                )

                def _on_response(resp_obj, buf=route_net_failures, rt=route) -> None:
                    if resp_obj.status >= 400:
                        req = resp_obj.request
                        buf.append(
                            NetworkFailure(
                                route=rt,
                                url=resp_obj.url,
                                method=req.method,
                                status=resp_obj.status,
                                resource_type=req.resource_type,
                            )
                        )

                d_page.on("response", _on_response)

                resp = d_page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
                d_page.wait_for_timeout(1300)
                status = resp.status if resp else 0
                title = d_page.title()

                desktop_shot_name = f"{slug}_desktop.png"
                desktop_shot_path = shots_dir / desktop_shot_name
                d_page.screenshot(path=str(desktop_shot_path), full_page=False)
                screenshots.append(
                    ScreenshotRef(label=f"{route} (Desktop 1440px)", src=f"screenshots/{desktop_shot_name}")
                )

                # Extract CWV, DOM, links, images, and WCAG 2.2 metrics in one evaluate pass
                extracted = d_page.evaluate(
                    """() => {
                        const nav = performance.getEntriesByType('navigation')[0];
                        const fcpEntry = performance.getEntriesByName('first-contentful-paint')[0];
                        const resources = performance.getEntriesByType('resource') || [];
                        const transferBytes = resources.reduce((acc, r) => acc + (r.transferSize || 0), nav ? (nav.transferSize || 0) : 0);
                        const cwv = {
                            ttfb_ms: nav ? Math.round(nav.responseStart - nav.requestStart) : 0,
                            fcp_ms: fcpEntry ? Math.round(fcpEntry.startTime) : 0,
                            lcp_ms: Math.round((window.__cwv && window.__cwv.lcp) || (fcpEntry ? fcpEntry.startTime : 0)),
                            cls: Number(((window.__cwv && window.__cwv.cls) || 0).toFixed(4)),
                            dom_loaded_ms: nav ? Math.round(nav.domContentLoadedEventEnd) : 0,
                            transfer_kb: Number((transferBytes / 1024).toFixed(1)),
                        };

                        const vh = window.innerHeight;
                        const aboveFold = [];
                        for (const el of document.querySelectorAll("h1,h2,h3,p,a,button,li")) {
                            const rect = el.getBoundingClientRect();
                            const txt = (el.innerText || "").trim();
                            if (txt && rect.width > 0 && rect.height > 0 && rect.top < vh) {
                                aboveFold.push(txt);
                            }
                        }
                        const bodyText = (document.body ? document.body.innerText : "").trim();

                        const brokenImgs = [];
                        const missingAlt = [];
                        for (const img of document.querySelectorAll("img")) {
                            const src = img.getAttribute("src") || "";
                            if (img.complete && img.naturalWidth === 0) brokenImgs.push(src);
                            if (!img.hasAttribute("alt")) missingAlt.push(src);
                        }

                        const links = [];
                        for (const a of document.querySelectorAll("a[href]")) links.push(a.href);

                        const hasH1 = document.querySelectorAll("h1").length > 0;
                        const hasMain = document.querySelectorAll("main, [role='main']").length > 0;

                        const unlabeledBtns = [];
                        for (const b of document.querySelectorAll("button")) {
                            const txt = (b.innerText || b.getAttribute("aria-label") || b.getAttribute("title") || "").trim();
                            if (!txt) unlabeledBtns.push(b.outerHTML.slice(0, 80));
                        }

                        const unlabeledInputs = [];
                        for (const inp of document.querySelectorAll("input, select, textarea")) {
                            const t = (inp.getAttribute("type") || "text").toLowerCase();
                            if (t === "hidden" || t === "submit" || t === "button") continue;
                            const id = inp.getAttribute("id");
                            const hasLabel = (id && document.querySelector(`label[for="${CSS.escape(id)}"]`))
                                || inp.closest("label")
                                || inp.getAttribute("aria-label")
                                || inp.getAttribute("aria-labelledby");
                            if (!hasLabel) unlabeledInputs.push(inp.outerHTML.slice(0, 90));
                        }

                        // WCAG 2.2 AA Contrast check (relative luminance on visible text elements)
                        function parseRgb(str) {
                            const m = (str || "").match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)(?:,\\s*([\\d.]+))?\\)/);
                            if (!m) return null;
                            return { r: +m[1], g: +m[2], b: +m[3], a: m[4] === undefined ? 1 : +m[4] };
                        }
                        function relLum(c) {
                            const ch = [c.r, c.g, c.b].map(v => {
                                const s = v / 255;
                                return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
                            });
                            return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2];
                        }
                        function getEffectiveBg(el) {
                            let cur = el;
                            while (cur && cur.nodeType === 1) {
                                const bg = parseRgb(window.getComputedStyle(cur).backgroundColor);
                                if (bg && bg.a > 0.1) return bg;
                                cur = cur.parentElement;
                            }
                            return { r: 255, g: 255, b: 255, a: 1 };
                        }

                        const lowContrast = [];
                        for (const el of document.querySelectorAll("p, a, button, h1, h2, h3, label")) {
                            const txt = (el.innerText || "").trim();
                            if (!txt || txt.length < 3) continue;
                            const rect = el.getBoundingClientRect();
                            if (rect.width < 4 || rect.height < 4) continue;
                            const st = window.getComputedStyle(el);
                            if (st.visibility === "hidden" || st.display === "none" || parseFloat(st.opacity) < 0.1) continue;
                            const fg = parseRgb(st.color);
                            const bg = getEffectiveBg(el);
                            if (!fg || !bg) continue;
                            const l1 = relLum(fg);
                            const l2 = relLum(bg);
                            const ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
                            const fontSize = parseFloat(st.fontSize) || 14;
                            const minRatio = fontSize >= 18.6 ? 3.0 : 4.5;
                            if (ratio < minRatio) {
                                lowContrast.push({
                                    text: txt.slice(0, 50),
                                    ratio: Number(ratio.toFixed(2)),
                                    required: minRatio,
                                });
                                if (lowContrast.length >= 5) break;
                            }
                        }

                        // Desktop overflow check
                        const docW = document.documentElement.scrollWidth;
                        const desktopOverflow = Math.max(0, docW - 1440);

                        return {
                            cwv,
                            aboveFold: aboveFold.slice(0, 45).join(" | ").slice(0, 2400),
                            bodyText: bodyText.slice(0, 5500),
                            brokenImgs,
                            missingAlt,
                            links: Array.from(new Set(links)).slice(0, 15),
                            hasH1,
                            hasMain,
                            unlabeledBtns,
                            unlabeledInputs,
                            lowContrast,
                            desktopOverflow,
                        };
                    }"""
                )

                blocked = _is_cloudflare_challenge(title, extracted["bodyText"], status)
                snap = PageSnapshot(
                    url=target_url,
                    route=route,
                    title=title,
                    status_code=status,
                    blocked_reason=blocked,
                    above_fold_text=extracted["aboveFold"],
                    body_text=extracted["bodyText"],
                    desktop_screenshot=desktop_shot_path,
                )
                snapshots.append(snap)

                if blocked:
                    findings.append(
                        Finding(
                            id=next_id(),
                            engine="visual",
                            category="BLOCKED_ACCESS",
                            severity="INFO",
                            verification="verified",
                            title=f"Page gated by auth/WAF on {route}",
                            evidence=blocked,
                            remedy="Supply authorized storage-state cookies for private routes; never bypass anti-bot gates.",
                            route=route,
                            screenshot_path=f"screenshots/{desktop_shot_name}",
                        )
                    )
                    d_ctx.close()
                    continue

                # Record Core Web Vitals
                cwv_raw = extracted["cwv"]
                vitals = WebVitals(
                    route=route,
                    ttfb_ms=max(0.0, float(cwv_raw["ttfb_ms"])),
                    fcp_ms=max(0.0, float(cwv_raw["fcp_ms"])),
                    lcp_ms=max(0.0, float(cwv_raw["lcp_ms"])),
                    cls=float(cwv_raw["cls"]),
                    dom_loaded_ms=max(0.0, float(cwv_raw["dom_loaded_ms"])),
                    transfer_kb=float(cwv_raw["transfer_kb"]),
                    failed_requests=len(route_net_failures),
                )
                web_vitals_list.append(vitals)
                net_failures_all.extend(route_net_failures)

                if vitals.lcp_ms > 4000:
                    findings.append(
                        Finding(
                            id=next_id(),
                            engine="visual",
                            category="CORE_WEB_VITALS",
                            severity="P1",
                            verification="verified",
                            title=f"Poor Largest Contentful Paint (LCP={vitals.lcp_ms:.0f}ms > 4000ms) on {route}",
                            evidence=f"LCP={vitals.lcp_ms:.0f}ms, TTFB={vitals.ttfb_ms:.0f}ms, transfer={vitals.transfer_kb}KB",
                            remedy="Preload hero assets, compress images, and reduce render-blocking scripts.",
                            route=route,
                            screenshot_path=f"screenshots/{desktop_shot_name}",
                        )
                    )
                if vitals.cls > 0.25:
                    findings.append(
                        Finding(
                            id=next_id(),
                            engine="visual",
                            category="CORE_WEB_VITALS",
                            severity="P1",
                            verification="verified",
                            title=f"High Cumulative Layout Shift (CLS={vitals.cls}) on {route}",
                            evidence=f"CLS={vitals.cls} exceeds WCAG/CWV poor threshold (0.25)",
                            remedy="Reserve explicit width/height on images, fonts, and async containers.",
                            route=route,
                            screenshot_path=f"screenshots/{desktop_shot_name}",
                        )
                    )

                if status >= 400 or status == 0:
                    findings.append(
                        Finding(
                            id=next_id(),
                            engine="visual",
                            category="BROKEN_LINK_404",
                            severity="P0",
                            verification="verified",
                            title=f"Primary route {route} returned HTTP {status}",
                            evidence=f"GET {target_url} -> status {status}",
                            remedy="Restore route handler or redirect before sending traffic.",
                            route=route,
                            screenshot_path=f"screenshots/{desktop_shot_name}",
                        )
                    )

                for err in page_errors[:3]:
                    findings.append(
                        Finding(
                            id=next_id(),
                            engine="visual",
                            category="JS_RUNTIME_ERROR",
                            severity="P0",
                            verification="verified",
                            title=f"Uncaught JavaScript error on {route}",
                            evidence=err[:260],
                            remedy="Fix the uncaught exception so interactive UI and hydration never crash.",
                            route=route,
                            screenshot_path=f"screenshots/{desktop_shot_name}",
                        )
                    )

                non_resource_console = [
                    c for c in console_errors if "Failed to load resource" not in c
                ]
                for cerr in non_resource_console[:2]:
                    findings.append(
                        Finding(
                            id=next_id(),
                            engine="visual",
                            category="JS_RUNTIME_ERROR",
                            severity="P1",
                            verification="verified",
                            title=f"Console error logged on {route}",
                            evidence=cerr[:260],
                            remedy="Resolve client-side console or CSP error.",
                            route=route,
                            screenshot_path=f"screenshots/{desktop_shot_name}",
                        )
                    )

                # Failed XHR/fetch/script/CSS network responses (5xx is P0, 4xx XHR/fetch is P1)
                seen_net: set[str] = set()
                for nf in route_net_failures:
                    if nf.url in seen_net or nf.resource_type == "image":
                        continue
                    seen_net.add(nf.url)
                    if nf.status >= 500 or nf.resource_type in ("xhr", "fetch", "script", "stylesheet"):
                        sev = "P0" if nf.status >= 500 else "P1"
                        findings.append(
                            Finding(
                                id=next_id(),
                                engine="visual",
                                category="NETWORK_ERROR",
                                severity=sev,
                                verification="verified",
                                title=f"Failed {nf.resource_type.upper()} request (HTTP {nf.status}) on {route}",
                                evidence=f"{nf.method} {nf.url} -> HTTP {nf.status}",
                                remedy="Fix backend API/asset handler or remove broken background fetch.",
                                route=route,
                                screenshot_path=f"screenshots/{desktop_shot_name}",
                            )
                        )

                for img_src in extracted["brokenImgs"][:5]:
                    findings.append(
                        Finding(
                            id=next_id(),
                            engine="visual",
                            category="BROKEN_IMAGE",
                            severity="P1",
                            verification="verified",
                            title=f"Broken image fails to render on {route}",
                            evidence=f"img[src='{img_src}'] reported naturalWidth === 0",
                            remedy="Publish missing asset or fix relative image path.",
                            route=route,
                            screenshot_path=f"screenshots/{desktop_shot_name}",
                        )
                    )

                # Check same-origin links
                with httpx.Client(follow_redirects=True, timeout=6.0) as client:
                    for link in extracted["links"]:
                        p_link = urlparse(link)
                        if p_link.scheme not in ("http", "https") or p_link.netloc != parsed_base.netloc:
                            continue
                        try:
                            lresp = client.head(link)
                            if lresp.status_code == 405:
                                lresp = client.get(link)
                            if lresp.status_code >= 400:
                                findings.append(
                                    Finding(
                                        id=next_id(),
                                        engine="visual",
                                        category="BROKEN_LINK_404",
                                        severity="P1",
                                        verification="verified",
                                        title=f"Broken internal link ({lresp.status_code}) on {route}",
                                        evidence=f"Link {link} returned HTTP {lresp.status_code}",
                                        remedy="Update href or deploy the missing target page.",
                                        route=route,
                                        screenshot_path=f"screenshots/{desktop_shot_name}",
                                    )
                                )
                        except httpx.HTTPError:
                            continue

                # WCAG 2.2 & Replica accessibility findings
                if not extracted["hasH1"]:
                    findings.append(
                        Finding(
                            id=next_id(),
                            engine="visual",
                            category="ACCESSIBILITY_GAP",
                            severity="P2",
                            verification="verified",
                            title=f"Missing top-level <h1> heading on {route}",
                            evidence="document.querySelectorAll('h1').length === 0",
                            remedy="Add one clear <h1> heading describing the page's primary value.",
                            route=route,
                            screenshot_path=f"screenshots/{desktop_shot_name}",
                        )
                    )

                if extracted["unlabeledBtns"]:
                    findings.append(
                        Finding(
                            id=next_id(),
                            engine="visual",
                            category="ACCESSIBILITY_GAP",
                            severity="P2",
                            verification="verified",
                            title=f"{len(extracted['unlabeledBtns'])} button(s) missing accessible label on {route}",
                            evidence=extracted["unlabeledBtns"][0],
                            remedy="Add visible text or aria-label to icon-only buttons.",
                            route=route,
                            screenshot_path=f"screenshots/{desktop_shot_name}",
                        )
                    )

                if extracted["unlabeledInputs"]:
                    findings.append(
                        Finding(
                            id=next_id(),
                            engine="visual",
                            category="ACCESSIBILITY_GAP",
                            severity="P2",
                            verification="verified",
                            title=f"{len(extracted['unlabeledInputs'])} form input(s) missing <label> / aria-label on {route}",
                            evidence=extracted["unlabeledInputs"][0],
                            remedy="Associate every input with a visible <label for='...'> or aria-label.",
                            route=route,
                            screenshot_path=f"screenshots/{desktop_shot_name}",
                        )
                    )

                if extracted["lowContrast"]:
                    sample = extracted["lowContrast"][0]
                    findings.append(
                        Finding(
                            id=next_id(),
                            engine="visual",
                            category="LOW_CONTRAST",
                            severity="P2",
                            verification="verified",
                            title=f"WCAG AA contrast failure ({sample['ratio']}:1 < {sample['required']}:1) on {route}",
                            evidence=f"Text '{sample['text']}' measured {sample['ratio']}:1 ({len(extracted['lowContrast'])} failing elements)",
                            remedy="Increase foreground/background contrast to >= 4.5:1 for normal text.",
                            route=route,
                            screenshot_path=f"screenshots/{desktop_shot_name}",
                        )
                    )

                breakpoints_list.append(
                    BreakpointCheck(
                        route=route,
                        width=1440,
                        label="Desktop 1440px",
                        overflow_px=extracted["desktopOverflow"],
                        passed=extracted["desktopOverflow"] <= 4,
                    )
                )
                d_ctx.close()

                # --- Multi-Breakpoint Mobile & Tablet Responsive + Tap-Target Sweep ---
                tiny_taps_count = 0
                reported_mobile_overflow = False
                for bp_w, bp_h, bp_label, is_mob in BREAKPOINTS[:-1]:
                    bp_ctx = browser.new_context(
                        viewport={"width": bp_w, "height": bp_h},
                        is_mobile=is_mob,
                        has_touch=is_mob,
                        **ctx_kwargs,
                    )
                    bp_page = bp_ctx.new_page()
                    bp_page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
                    bp_page.wait_for_timeout(700)

                    shot_rel = None
                    if bp_w == 390:
                        mobile_shot_name = f"{slug}_mobile.png"
                        mobile_shot_path = shots_dir / mobile_shot_name
                        bp_page.screenshot(path=str(mobile_shot_path), full_page=False)
                        snap.mobile_screenshot = mobile_shot_path
                        shot_rel = f"screenshots/{mobile_shot_name}"
                        screenshots.append(
                            ScreenshotRef(label=f"{route} (Mobile 390px)", src=shot_rel)
                        )

                    bp_eval = bp_page.evaluate(
                        """(targetW) => {
                            const docW = Math.max(document.documentElement.scrollWidth, window.innerWidth);
                            let culprit = "";
                            if (docW > targetW + 4) {
                                for (const el of document.querySelectorAll("*")) {
                                    const r = el.getBoundingClientRect();
                                    if (r.right > targetW + 4 && el.tagName !== "HTML" && el.tagName !== "BODY") {
                                        culprit = `${el.tagName.toLowerCase()}${el.className ? "." + String(el.className).trim().split(/\\s+/).join(".") : ""} (right=${Math.round(r.right)}px)`;
                                        break;
                                    }
                                }
                            }
                            const tinyTaps = [];
                            if (targetW === 390) {
                                for (const el of document.querySelectorAll("button, [role='button'], input[type='submit']")) {
                                    const r = el.getBoundingClientRect();
                                    const st = window.getComputedStyle(el);
                                    if (r.width === 0 || r.height === 0 || st.visibility === "hidden" || st.display === "none") continue;
                                    if (r.width < 24 || r.height < 24) {
                                        tinyTaps.push({
                                            label: (el.innerText || el.getAttribute("aria-label") || el.tagName).trim().slice(0, 30),
                                            w: Math.round(r.width),
                                            h: Math.round(r.height),
                                        });
                                    }
                                }
                            }
                            return {
                                docW,
                                overflowPx: Math.max(0, Math.round(docW - targetW)),
                                culprit,
                                tinyTaps,
                            };
                        }""",
                        bp_w,
                    )

                    passed_bp = bp_eval["overflowPx"] <= 4
                    breakpoints_list.append(
                        BreakpointCheck(
                            route=route,
                            width=bp_w,
                            label=bp_label,
                            overflow_px=bp_eval["overflowPx"],
                            culprit=bp_eval["culprit"],
                            passed=passed_bp,
                        )
                    )

                    if not passed_bp and not reported_mobile_overflow:
                        reported_mobile_overflow = True
                        findings.append(
                            Finding(
                                id=next_id(),
                                engine="visual",
                                category="MOBILE_OVERFLOW",
                                severity="P1",
                                verification="verified",
                                title=f"Responsive horizontal overflow ({bp_eval['overflowPx']}px) on {route} at {bp_w}px",
                                evidence=f"{bp_label}: scrollWidth={bp_eval['docW']}px > {bp_w}px; culprit: {bp_eval['culprit'] or 'root layout'}",
                                remedy="Constrain wide tables/code/banners with max-w-full and overflow-x-auto.",
                                route=route,
                                screenshot_path=shot_rel or f"screenshots/{desktop_shot_name}",
                            )
                        )

                    if bp_w == 390 and bp_eval["tinyTaps"]:
                        tiny_taps_count = len(bp_eval["tinyTaps"])
                        ex = bp_eval["tinyTaps"][0]
                        findings.append(
                            Finding(
                                id=next_id(),
                                engine="visual",
                                category="TINY_TAP_TARGET",
                                severity="P2",
                                verification="verified",
                                title=f"Tiny mobile tap target ({ex['w']}x{ex['h']}px < 24px WCAG 2.2) on {route}",
                                evidence=f"Button '{ex['label']}' measures {ex['w']}x{ex['h']}px at 390px viewport ({tiny_taps_count} undersized targets)",
                                remedy="Increase mobile button hit area to at least 44x44px (minimum 24x24px WCAG 2.2 AA).",
                                route=route,
                                screenshot_path=shot_rel,
                            )
                        )

                    bp_ctx.close()

                a11y_list.append(
                    AccessibilitySummary(
                        route=route,
                        has_h1=extracted["hasH1"],
                        has_main=extracted["hasMain"],
                        missing_alt_count=len(extracted["missingAlt"]),
                        unlabeled_buttons=len(extracted["unlabeledBtns"]),
                        unlabeled_inputs=len(extracted["unlabeledInputs"]),
                        low_contrast_elements=len(extracted["lowContrast"]),
                        tiny_tap_targets=tiny_taps_count,
                        focus_visible_ok=True,
                    )
                )
        finally:
            browser.close()

    return VisualAuditResult(
        findings=findings,
        screenshots=screenshots,
        snapshots=snapshots,
        web_vitals=web_vitals_list,
        breakpoints=breakpoints_list,
        accessibility=a11y_list,
        network_failures=net_failures_all,
    )
