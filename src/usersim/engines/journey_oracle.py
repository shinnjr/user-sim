from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from playwright.sync_api import BrowserContext, Page, sync_playwright
from playwright.sync_api import Error as PlaywrightError

from usersim.auth_bootstrap import EphemeralAuthSession, bootstrap_site_auth
from usersim.browser_util import launch_chromium
from usersim.journey_models import (
    BackCheckResult,
    ControlCandidate,
    CrossSiteCheck,
    DeterministicFlag,
    FrameSnapshot,
    InteractiveProbeResult,
    JourneyChain,
    JourneyHop,
    JudgeVerdict,
    SealedExpectation,
    SiteJourneyReport,
)
from usersim.models import SiteConfig

logger = logging.getLogger(__name__)

SISTER_HOSTS: frozenset[str] = frozenset()

DESTRUCTIVE_RE = re.compile(
    r"\b("
    r"delete|remove|destroy|drop|purge|kill|approve|reject|deny|publish|unpublish|"
    r"log\s*out|logout|sign\s*out|signout|revoke|reset\s+db|wipe|"
    r"send\s+foia|send\s+request|send\s+email|send\s+message|submit\s+inquiry|submit\s+request|"
    r"book\s+call|schedule\s+call|execute\s+trade|place\s+bet|place\s+order|"
    r"confirm\s+payment|pay\s+\$|charge\s+card|cancel\s+subscription"
    r")\b",
    re.IGNORECASE,
)

CHECKOUT_PROBE_RE = re.compile(
    r"\b("
    r"subscribe|checkout|start\s+pro|start\s+plan|upgrade|buy\s+now|buy\s+plan|"
    r"buy\s+access|get\s+started|purchase|unlock\s+full|choose\s+plan|select\s+plan"
    r")\b",
    re.IGNORECASE,
)

SANDBOX_ACTION_RE = re.compile(
    r"\b(run|execute|query|try\s+it|test|scrub|calculate|analyze|evaluate|compute|preview\s+query|send\s+request)\b",
    re.IGNORECASE,
)

PRESET_ACTION_RE = re.compile(
    r"\b(sample|example|preset|demo\s+query|load\s+sample|try\s+example)\b",
    re.IGNORECASE,
)

SOFT_ERROR_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\bsomething\s+went\s+wrong\b", "Error boundary text ('something went wrong')"),
    (r"\bapplication\s+error\b", "Application error banner"),
    (r"\binternal\s+server\s+error\b", "Internal Server Error text"),
    (r"\braw\s+.*not\s+mounted\b|\bnot\s+mounted\b", "Unmounted archive/resource error"),
    (r"\bfailed\s+to\s+load\b|\bfailed\s+to\s+fetch\b|\bunable\s+to\s+load\b", "Failed-to-load UI error"),
    (r"\bpage\s+not\s+found\b|\b404\s+not\s+found\b|\broute\s+not\s+found\b", "Soft 404 page text"),
    (r"\bcoming\s+soon\b|\bunder\s+construction\b|\bplaceholder\b|\blorem\s+ipsum\b", "Unfinished stub/placeholder copy"),
    (r"\bsandbox\s+execution\s+blocked\b|\bsandbox\s+error\b|\bcors\s+error\b", "Sandbox execution failure"),
    (r"\{\{\s*[a-zA-Z0-9_.-]+\s*\}\}", "Unrendered template token ({{...}})"),
    (r"(?<![a-zA-Z0-9])(NaN|undefined)(?![a-zA-Z0-9])", "Raw JS NaN/undefined leaked into UI"),
)

TEST_LEAK_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\bcs_test_[a-zA-Z0-9]+", "Stripe test Checkout Session ID (cs_test_...) on live site"),
    (r"\bpk_test_[a-zA-Z0-9]+", "Stripe test Publishable Key (pk_test_...) on live site"),
    (r"\bstripe\s+test\s+mode\b", "Stripe Test Mode banner on live site"),
    (r"http://(?:localhost|127\.0\.0\.1)(?::\d+)?", "Localhost URL leaked on live site"),
    (r"\x2fUsers\x2f[a-zA-Z0-9._-]+\x2f", "Local filesystem home path leaked on live site"),
)

FRAME_ERROR_RE = re.compile(
    r"\b(404|not\s+found|not\s+mounted|refused\s+to\s+connect|blocked|500|internal\s+server\s+error|"
    r"unauthorized|forbidden|sandbox|cannot\s+display|failed\s+to\s+load|error)\b",
    re.IGNORECASE,
)

CONSOLE_SANDBOX_RE = re.compile(
    r"(sandbox|content\s+security\s+policy|csp|frame-ancestors|refused\s+to\s+frame|"
    r"refused\s+to\s+execute|blocked\s+by\s+cors|mixed\s+content|x-frame-options)",
    re.IGNORECASE,
)


def _slugify(url: str) -> str:
    host = urlparse(url).netloc or url
    return re.sub(r"[^a-zA-Z0-9]+", "-", host).strip("-").lower()


def _is_live_public_host(site_url: str) -> bool:
    host = (urlparse(site_url).hostname or "").lower()
    return host not in ("127.0.0.1", "localhost", "::1", "")


def _normalize_route_template(url: str) -> str:
    parsed = urlparse(url)
    path = parsed.path or "/"
    parts = [p for p in path.split("/") if p]
    norm: list[str] = []
    for idx, seg in enumerate(parts):
        if re.fullmatch(r"\d+", seg):
            norm.append(":id")
        elif re.fullmatch(r"[0-9a-fA-F]{12,}", seg) or re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{27}", seg
        ):
            norm.append(":hash")
        elif idx >= 1 and parts[idx - 1].lower() in (
            "s",
            "store",
            "stores",
            "datasets",
            "dataset",
            "d",
            "dossier",
            "evidence",
            "parcel",
            "parcels",
            "demos",
            "trigger",
            "triggers",
            "item",
            "items",
            "county",
            "city",
            "guides",
        ):
            norm.append(":slug")
        else:
            norm.append(seg.lower())
    return "/" + "/".join(norm)


def _same_site(url_a: str, url_b: str) -> bool:
    ha = (urlparse(url_a).hostname or "").lower().removeprefix("www.")
    hb = (urlparse(url_b).hostname or "").lower().removeprefix("www.")
    return bool(ha and hb and ha == hb)


def _strip_host_prefix(url: str) -> str:
    p = urlparse(url)
    q = f"?{p.query}" if p.query else ""
    return (p.path or "/") + q


def _extract_controls(page: Page, site_url: str) -> list[ControlCandidate]:
    base_host = (urlparse(site_url).hostname or "").lower().removeprefix("www.")
    try:
        raw_items = page.evaluate(
            """(baseHost) => {
                // Clean previous markers
                document.querySelectorAll('[data-jo-id]').forEach(el => el.removeAttribute('data-jo-id'));

                const isVis = (el) => {
                    if (!el || !el.isConnected) return false;
                    const st = getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') < 0.05) return false;
                    const r = el.getBoundingClientRect();
                    return r.width >= 10 && r.height >= 10;
                };

                const isDisabled = (el) =>
                    el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true';

                const clean = (s, maxLen = 140) =>
                    (s || '').replace(/\\s+/g, ' ').trim().slice(0, maxLen);

                const findModal = (el) => {
                    let cur = el;
                    while (cur && cur !== document.body) {
                        const role = (cur.getAttribute('role') || '').toLowerCase();
                        const cls = (typeof cur.className === 'string' ? cur.className : '').toLowerCase();
                        const id = (cur.id || '').toLowerCase();
                        if (
                            role === 'dialog' ||
                            cur.getAttribute('aria-modal') === 'true' ||
                            cur.tagName === 'DIALOG' ||
                            /(modal|drawer|slide-?over|sheet|backdrop|evidence-panel)/.test(cls + ' ' + id)
                        ) {
                            const st = getComputedStyle(cur);
                            const r = cur.getBoundingClientRect();
                            if (st.display !== 'none' && st.visibility !== 'hidden' && r.width > 120 && r.height > 80) {
                                return cur;
                            }
                        }
                        cur = cur.parentElement;
                    }
                    return null;
                };

                // Detect if a blocking modal/drawer is currently open on screen
                let activeModal = null;
                const modalCands = document.querySelectorAll(
                    '[role="dialog"], [aria-modal="true"], dialog[open], .modal.open, .modal.active, .drawer.open, .drawer.active, #evidenceBackdrop.open, #evidenceBackdrop.active, [class*="drawer"][class*="open"], [class*="modal"][class*="open"]'
                );
                for (const m of modalCands) {
                    if (isVis(m)) {
                        const r = m.getBoundingClientRect();
                        if (r.width > 180 && r.height > 120) {
                            activeModal = m;
                            break;
                        }
                    }
                }

                const candidates = [];
                const seenNodes = new Set();

                const primarySelectors = [
                    'a[href]',
                    'button',
                    '[role="button"]',
                    '[role="tab"]',
                    '[role="menuitem"]',
                    'summary',
                    '[onclick]',
                    '[data-href]',
                    '[data-url]',
                    '[data-tab]',
                    '[data-evidence]',
                    '[data-sha]',
                    'tr[data-href]',
                    'tr[onclick]',
                    '.proof-drawer-row',
                ];

                const addEl = (el) => {
                    if (!el || seenNodes.has(el) || !isVis(el) || isDisabled(el)) return;
                    seenNodes.add(el);
                    candidates.push(el);
                };

                document.querySelectorAll(primarySelectors.join(',')).forEach(addEl);

                // Also discover clickable cards/rows with cursor:pointer that don't wrap another link/button
                document.querySelectorAll('tbody tr, article, [class*="card"], [class*="row"], li[tabindex]').forEach((el) => {
                    if (seenNodes.has(el) || !isVis(el) || isDisabled(el)) return;
                    const st = getComputedStyle(el);
                    if (st.cursor === 'pointer') {
                        const hasInner = el.querySelector('a[href], button, [role="button"]');
                        if (!hasInner) addEl(el);
                    }
                });

                const out = [];
                let counter = 0;

                for (const el of candidates) {
                    const tag = el.tagName.toLowerCase();
                    const role = (el.getAttribute('role') || '').toLowerCase();
                    const hrefAttr = el.getAttribute('href') || el.getAttribute('data-href') || el.getAttribute('data-url') || '';
                    if (hrefAttr && /^(mailto:|tel:|javascript:)/i.test(hrefAttr.trim())) continue;

                    let absHref = '';
                    if (hrefAttr) {
                        try {
                            absHref = new URL(hrefAttr, window.location.href).href;
                        } catch {
                            absHref = hrefAttr;
                        }
                    }

                    const label = clean(
                        el.innerText ||
                        el.getAttribute('aria-label') ||
                        el.getAttribute('title') ||
                        el.getAttribute('value') ||
                        (el.querySelector('img') ? el.querySelector('img').getAttribute('alt') : '') ||
                        '',
                        110
                    );
                    if (!label || label.length < 2) continue;

                    const modalAnc = findModal(el);
                    const inModal = Boolean(modalAnc) || Boolean(activeModal && activeModal.contains(el));
                    const r = el.getBoundingClientRect();

                    // Skip visually offscreen sr-only/skip-links and self-URL header/nav logo links
                    if (r.top + r.height <= 0 || r.left + r.width <= 0) continue;
                    if (/^skip\\s+to\\s+(main\\s+)?content$/i.test(label)) continue;
                    const curNormUrl = window.location.href.split('#')[0].replace(/\\/+$/, '');
                    const targetNormUrl = absHref ? absHref.split('#')[0].replace(/\\/+$/, '') : '';
                    if (tag === 'a' && targetNormUrl && targetNormUrl === curNormUrl && !hrefAttr.includes('#') && el.closest('header, nav')) {
                        continue;
                    }
                    const clsLower = (typeof el.className === 'string' ? el.className : '').toLowerCase();
                    const isAlreadyActive =
                        el.getAttribute('aria-selected') === 'true' ||
                        el.getAttribute('aria-current') === 'page' ||
                        (role === 'tab' && /(^|\\s)(active|selected|is-active)(\\s|$)/.test(clsLower));
                    if (isAlreadyActive) continue;

                    let region = 'main';
                    if (inModal) {
                        region = 'modal_drawer';
                    } else if (el.closest('header, nav')) {
                        region = 'header_nav';
                    } else if (el.closest('footer')) {
                        region = 'footer';
                    } else if (role === 'tab' || el.hasAttribute('data-tab') || el.closest('[role="tablist"], [class*="tab"], [class*="filter"]')) {
                        region = 'tab_filter';
                    } else if (el.closest('form, [class*="sandbox"], [class*="playground"], [class*="tool"], [id*="sandbox"], [id*="playground"]')) {
                        region = 'sandbox_tool';
                    } else if (el.closest('tbody, table')) {
                        region = 'table_row';
                    } else if (el.closest('article, [class*="card"], [class*="store"], [class*="feed"], [class*="item"]')) {
                        region = 'card';
                    } else if (r.top + window.scrollY < 760) {
                        region = 'hero';
                    }

                    // Extract meaningful surrounding card/row/section context
                    const ctxContainer =
                        el.closest('tr, article, [class*="card"], [class*="panel"], [class*="drawer"], [role="dialog"], form, section') ||
                        el.parentElement;
                    let cardContext = '';
                    if (ctxContainer) {
                        const heading = ctxContainer.querySelector('h1, h2, h3, h4, .title, [class*="title"], [class*="name"]');
                        const hText = heading ? clean(heading.innerText, 90) : '';
                        const bodySnippet = clean(ctxContainer.innerText, 260);
                        cardContext = hText && !bodySnippet.startsWith(hText) ? `${hText} - ${bodySnippet}` : bodySnippet;
                    }

                    const isFormSubmit =
                        (tag === 'button' && ((el.getAttribute('type') || 'submit').toLowerCase() === 'submit') && Boolean(el.closest('form'))) ||
                        (tag === 'input' && (el.getAttribute('type') || '').toLowerCase() === 'submit');
                    const formText = el.closest('form') ? clean(el.closest('form').innerText, 180).toLowerCase() : '';
                    const isContactOrAuthForm =
                        isFormSubmit &&
                        /(contact|inquiry|email\\s+us|foia|magic\\s+link|sign\\s+in|log\\s+in|password|newsletter|waitlist)/.test(formText) &&
                        !/(search|filter|query|sandbox|sql|calculate|scrub|estimate|underwrite)/.test(formText);

                    let isExternal = false;
                    if (absHref) {
                        try {
                            const h = new URL(absHref).hostname.toLowerCase().replace(/^www\\./, '');
                            isExternal = Boolean(h && baseHost && h !== baseHost);
                        } catch {}
                    }

                    // Structural class fingerprint (keep first 2 non-state class tokens)
                    const clsTokens = (typeof el.className === 'string' ? el.className : '')
                        .split(/\\s+/)
                        .filter(c => c && !/^(active|selected|open|hover|focus|current)$/.test(c))
                        .slice(0, 2)
                        .join('.');

                    counter += 1;
                    const cid = `jo-${counter}`;
                    el.setAttribute('data-jo-id', cid);

                    out.push({
                        control_id: cid,
                        label,
                        tag,
                        role,
                        href: absHref,
                        region,
                        card_context: cardContext,
                        cls_sig: clsTokens,
                        in_modal: inModal,
                        is_contact_submit: isContactOrAuthForm,
                        is_external: isExternal,
                        dom_index: counter,
                        bbox: {
                            x: Math.round(r.x),
                            y: Math.round(r.y),
                            width: Math.round(r.width),
                            height: Math.round(r.height),
                        },
                    });
                }
                return out;
            }""",
            base_host,
        )
    except (PlaywrightError, OSError, ValueError, RuntimeError):
        return []

    controls: list[ControlCandidate] = []
    for item in raw_items:
        label = item["label"]
        href = item["href"]
        region = item["region"]
        safety = "safe"
        if item.get("is_contact_submit") or DESTRUCTIVE_RE.search(label) or DESTRUCTIVE_RE.search(href):
            safety = "skip_destructive"
        elif CHECKOUT_PROBE_RE.search(label) or "checkout" in href.lower() or "stripe.com" in href.lower():
            safety = "checkout_probe"

        # Pattern key collapses repeated directory items/cards/table rows into equivalence classes
        href_tpl = _normalize_route_template(href) if href and not item["is_external"] else ("external" if item["is_external"] else "")
        if region in ("header_nav", "tab_filter", "hero", "modal_drawer", "sandbox_tool"):
            # Keep distinct nav/tabs/hero/modal/sandbox buttons individually addressable
            pattern_key = f"{region}|{item['tag']}|{label.lower()[:40]}|{href_tpl}"
        else:
            pattern_key = f"{region}|{item['tag']}|{item['role']}|{href_tpl}|{item.get('cls_sig', '')}"

        controls.append(
            ControlCandidate(
                control_id=item["control_id"],
                label=label,
                tag=item["tag"],
                role=item["role"],
                href=href,
                region=region,
                card_context=item["card_context"],
                pattern_key=pattern_key,
                selector_hint=f"[data-jo-id='{item['control_id']}']",
                dom_index=item["dom_index"],
                in_modal=bool(item["in_modal"]),
                bbox=item["bbox"],
                safety=safety,
                is_external=bool(item["is_external"]),
            )
        )
    return controls


def _inspect_frames(page: Page, frame_statuses: dict[str, int]) -> list[FrameSnapshot]:
    snapshots: list[FrameSnapshot] = []
    try:
        dom_iframes = page.evaluate(
            """() => {
                return Array.from(document.querySelectorAll('iframe')).map((el, idx) => {
                    const st = getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    return {
                        idx,
                        src: el.getAttribute('src') || '',
                        sandbox: el.hasAttribute('sandbox') ? (el.getAttribute('sandbox') || '') : null,
                        visible: st.display !== 'none' && st.visibility !== 'hidden' && r.width > 20 && r.height > 20,
                        width: Math.round(r.width),
                        height: Math.round(r.height),
                    };
                });
            }"""
        )
    except (PlaywrightError, OSError, ValueError, RuntimeError):
        dom_iframes = []

    child_frames = [f for f in page.frames if f != page.main_frame]

    for idx, info in enumerate(dom_iframes):
        if not info.get("visible"):
            continue
        src_attr = info.get("src", "")
        sandbox_attr = info.get("sandbox")
        abs_src = urljoin(page.url, src_attr) if src_attr else ""

        matched_frame = None
        for cf in child_frames:
            if abs_src and cf.url and (cf.url == abs_src or cf.url.startswith(abs_src.split("#")[0])):
                matched_frame = cf
                break
        if matched_frame is None and idx < len(child_frames):
            matched_frame = child_frames[idx]

        frame_url = matched_frame.url if matched_frame else abs_src
        http_status = frame_statuses.get(frame_url) or frame_statuses.get(abs_src)
        body_chars = 0
        text_excerpt = ""
        has_media = False
        eval_err = ""

        if matched_frame is not None:
            try:
                f_data = matched_frame.evaluate(
                    """() => {
                        const txt = (document.body ? document.body.innerText : '') || '';
                        const hasMedia = Boolean(
                            document.querySelector('embed, object, canvas, svg, img, video, pdf-viewer') ||
                            (document.contentType && /pdf|image/i.test(document.contentType))
                        );
                        return { len: txt.trim().length, excerpt: txt.replace(/\\s+/g, ' ').trim().slice(0, 600), hasMedia };
                    }"""
                )
                body_chars = int(f_data.get("len", 0))
                text_excerpt = str(f_data.get("excerpt", ""))
                has_media = bool(f_data.get("hasMedia", False))
            except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
                eval_err = str(exc)[:180]

        is_blank = (
            info["width"] >= 80
            and info["height"] >= 40
            and body_chars < 20
            and not has_media
            and not eval_err
        )
        has_error = False
        error_reason = ""
        if http_status is not None and http_status >= 400:
            has_error = True
            error_reason = f"Embedded iframe returned HTTP {http_status}"
        elif sandbox_attr is not None and sandbox_attr.strip() == "":
            # Completely empty sandbox="" blocks scripts, same-origin, forms, popups, downloads
            if is_blank or eval_err or FRAME_ERROR_RE.search(text_excerpt):
                has_error = True
                error_reason = f"Restrictive empty iframe sandbox='' blocked embedded view ({eval_err or 'blank/errored frame'})"
            else:
                has_error = True
                error_reason = "Restrictive empty iframe sandbox='' blocks scripts, forms, and interactive viewer capabilities"
        elif text_excerpt and FRAME_ERROR_RE.search(text_excerpt) and body_chars < 600:
            has_error = True
            error_reason = f"Embedded iframe shows error content: {text_excerpt[:160]}"
        elif is_blank and src_attr:
            has_error = True
            error_reason = f"Embedded iframe ({src_attr[:80]}) rendered completely blank ({info['width']}x{info['height']}px)"

        snapshots.append(
            FrameSnapshot(
                frame_url=frame_url,
                src_attr=src_attr,
                sandbox_attr=sandbox_attr,
                width=float(info["width"]),
                height=float(info["height"]),
                http_status=http_status,
                body_chars=body_chars,
                text_excerpt=text_excerpt,
                has_media_or_pdf=has_media,
                is_blank=is_blank,
                has_error=has_error,
                error_reason=error_reason,
            )
        )

    return snapshots


def _capture_page_state(page: Page, frame_statuses: dict[str, int]) -> dict[str, Any]:
    try:
        data = page.evaluate(
            """() => {
                const clean = (s, n) => (s || '').replace(/\\s+/g, ' ').trim().slice(0, n);
                const isVis = (el) => {
                    if (!el) return false;
                    const st = getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') < 0.05) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 4 && r.height > 4;
                };
                const h1El = Array.from(document.querySelectorAll('h1')).find(isVis);
                const headings = Array.from(document.querySelectorAll('h1, h2, h3'))
                    .filter(isVis)
                    .map(h => clean(h.innerText, 90))
                    .filter(Boolean)
                    .slice(0, 12);
                const bodyText = document.body ? document.body.innerText : '';

                // Detect visible open modals / drawers
                const modalEls = Array.from(document.querySelectorAll(
                    '[role="dialog"], [aria-modal="true"], dialog[open], .modal.open, .modal.active, .drawer.open, .drawer.active, #evidenceBackdrop.open, #evidenceBackdrop.active, [class*="drawer"][class*="open"], [class*="modal"][class*="open"], [class*="slide-over"]'
                )).filter(el => {
                    if (!isVis(el)) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 180 && r.height > 120;
                });
                const modalText = modalEls.map(m => clean(m.innerText, 900)).join(' | ');

                const visibleRows = Array.from(document.querySelectorAll('tbody tr')).filter(isVis).length;
                const hasTable = Array.from(document.querySelectorAll('table')).some(isVis);
                const visibleCards = Array.from(document.querySelectorAll(
                    'article, [class*="card"], [data-row], [data-card]'
                )).filter(isVis).length;
                const svgShapes = Array.from(document.querySelectorAll('svg path, svg rect, svg circle, svg line')).filter(isVis).length;
                const leafletTiles = Array.from(document.querySelectorAll('img.leaflet-tile')).filter(isVis);
                const tilesLoaded = leafletTiles.filter(img => img.complete && img.naturalWidth > 0).length;
                const tilesBroken = leafletTiles.filter(img => img.complete && img.naturalWidth === 0).length;
                const spinners = Array.from(document.querySelectorAll(
                    '[class*="spinner"], [class*="skeleton"], [aria-busy="true"]'
                )).filter(isVis).length;

                // Collect prominent count claims like "Showing 12 Active Triggers" or "ALL 7 SLEEVES"
                const claimMatches = [];
                for (const h of headings) {
                    const m = h.match(/\\b(?:showing|all|total)?\\s*(\\d{1,3})\\s+(active\\s+)?(triggers?|sleeves?|feeds?|stores?|rows?|items?|results?|records?|parcels?|counties?)\\b/i);
                    if (m) {
                        claimMatches.push({ heading: h, claimed: parseInt(m[1], 10), noun: m[3].toLowerCase() });
                    }
                }

                // Collect visible outbound links
                const links = Array.from(document.querySelectorAll('a[href]'))
                    .filter(isVis)
                    .map(a => ({ label: clean(a.innerText || a.getAttribute('aria-label'), 80), href: a.href }))
                    .filter(l => l.href && l.href.startsWith('http'));

                return {
                    url: window.location.href,
                    title: document.title || '',
                    h1: h1El ? clean(h1El.innerText, 120) : '',
                    headings,
                    body_len: bodyText.length,
                    body_excerpt: clean(bodyText, 3600),
                    modal_count: modalEls.length,
                    modal_text: modalText,
                    item_counts: {
                        table_rows: visibleRows,
                        has_table: hasTable ? 1 : 0,
                        cards: visibleCards,
                        svg_shapes: svgShapes,
                        leaflet_tiles_loaded: tilesLoaded,
                        leaflet_tiles_broken: tilesBroken,
                        spinners,
                    },
                    claim_matches: claimMatches,
                    links,
                };
            }"""
        )
    except (PlaywrightError, OSError, ValueError, RuntimeError):
        data = {
            "url": page.url,
            "title": "",
            "h1": "",
            "headings": [],
            "body_len": 0,
            "body_excerpt": "",
            "modal_count": 0,
            "modal_text": "",
            "item_counts": {},
            "claim_matches": [],
            "links": [],
        }

    data["frames"] = _inspect_frames(page, frame_statuses)
    return data


def _screenshot_with_highlight(page: Page, control: ControlCandidate, out_path: Path) -> str | None:
    try:
        loc = page.locator(control.selector_hint).first
        if loc.count() == 0:
            page.screenshot(path=str(out_path), full_page=False)
            return str(out_path)
        loc.scroll_into_view_if_needed(timeout=2000)
        page.wait_for_timeout(120)
        page.evaluate(
            """({sel, label}) => {
                const el = document.querySelector(sel);
                if (!el) return;
                const r = el.getBoundingClientRect();
                const box = document.createElement('div');
                box.id = '__jo_highlight_box';
                box.style.cssText = [
                    'position:fixed',
                    `left:${Math.max(2, r.left - 4)}px`,
                    `top:${Math.max(2, r.top - 4)}px`,
                    `width:${Math.max(16, r.width + 8)}px`,
                    `height:${Math.max(16, r.height + 8)}px`,
                    'border:3px solid #ef4444',
                    'background:rgba(239,68,68,0.10)',
                    'border-radius:6px',
                    'pointer-events:none',
                    'z-index:2147483647',
                    'box-shadow:0 0 0 2px #ffffff'
                ].join(';');
                const tag = document.createElement('div');
                tag.textContent = 'CLICK TARGET: ' + (label || '').slice(0, 36);
                tag.style.cssText = [
                    'position:absolute',
                    r.top > 30 ? 'top:-24px' : 'bottom:-24px',
                    'left:0',
                    'background:#ef4444',
                    'color:#ffffff',
                    'font:700 11px/1.2 -apple-system,BlinkMacSystemFont,sans-serif',
                    'padding:3px 7px',
                    'border-radius:4px',
                    'white-space:nowrap'
                ].join(';');
                box.appendChild(tag);
                document.body.appendChild(box);
            }""",
            {"sel": control.selector_hint, "label": control.label},
        )
        page.screenshot(path=str(out_path), full_page=False)
        page.evaluate("() => { const b = document.getElementById('__jo_highlight_box'); if (b) b.remove(); }")
        return str(out_path)
    except (PlaywrightError, OSError, ValueError, RuntimeError):
        try:
            page.evaluate("() => { const b = document.getElementById('__jo_highlight_box'); if (b) b.remove(); }")
            page.screenshot(path=str(out_path), full_page=False)
            return str(out_path)
        except (PlaywrightError, OSError, ValueError, RuntimeError):
            return None


def _wait_for_settle(page: Page, timeout_ms: int = 3800) -> None:
    try:
        page.wait_for_load_state("domcontentloaded", timeout=min(timeout_ms, 2500))
    except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
        logger.debug('ignored: %s', exc)
    try:
        page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 2800))
    except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
        logger.debug('ignored: %s', exc)
    page.wait_for_timeout(450)


def _evaluate_deterministic_flags(
    site_url: str,
    control: ControlCandidate,
    before_state: dict[str, Any],
    after_state: dict[str, Any],
    http_status: int | None,
    latency_ms: float,
    url_changed: bool,
    modal_opened: bool,
    download_info: dict[str, Any] | None,
    checkout_intercept: dict[str, Any] | None,
    console_errors: list[str],
    net_failures: list[dict[str, Any]],
    back_check: BackCheckResult | None = None,
) -> list[DeterministicFlag]:
    flags: list[DeterministicFlag] = []
    is_live = _is_live_public_host(site_url)
    after_text = after_state.get("body_excerpt", "")
    modal_text = after_state.get("modal_text", "")
    combined_text = f"{after_text}\n{modal_text}"

    # 1. HTTP failure on main navigation
    if http_status is not None and http_status >= 400:
        # Respect intentional anonymous 402 paywall only if it renders clean HTML rather than raw JSON
        is_intentional_402 = http_status == 402 and "paywall" in combined_text.lower()
        if not is_intentional_402:
            flags.append(
                DeterministicFlag(
                    code="HTTP_ERROR",
                    severity="BLOCKER",
                    title=f"Clicking '{control.label}' returned HTTP {http_status}",
                    detail=f"Destination {after_state.get('url', '')} failed with HTTP {http_status}.",
                    evidence=combined_text[:240],
                )
            )

    # 2. Console / CSP / Sandbox errors during click
    if console_errors:
        sandbox_errs = [e for e in console_errors if CONSOLE_SANDBOX_RE.search(e)]
        if sandbox_errs:
            flags.append(
                DeterministicFlag(
                    code="SANDBOX_OR_CSP_ERROR",
                    severity="BLOCKER",
                    title=f"Sandbox / CSP security block after clicking '{control.label}'",
                    detail="Browser blocked script, frame, or request due to sandbox/CSP/CORS policy.",
                    evidence=" | ".join(sandbox_errs[:3])[:360],
                )
            )
        else:
            flags.append(
                DeterministicFlag(
                    code="CONSOLE_ERROR",
                    severity="CONFUSING",
                    title=f"Browser runtime error triggered by '{control.label}'",
                    detail=f"{len(console_errors)} console/runtime error(s) fired on click.",
                    evidence=" | ".join(console_errors[:3])[:360],
                )
            )

    # 3. Network XHR / API / subresource failures during click
    real_net_fails = [
        nf
        for nf in net_failures
        if not (nf.get("status") == 402 and "stripe" not in nf.get("url", "").lower())
        and "favicon.ico" not in nf.get("url", "")
    ]
    if real_net_fails:
        top = real_net_fails[0]
        is_raw_or_api = any(
            k in top.get("url", "").lower() for k in ("/api/", "/raw", ".pdf", ".csv", "/sandbox", "/query")
        )
        flags.append(
            DeterministicFlag(
                code="NETWORK_FAILURE",
                severity="BLOCKER" if (top.get("status", 0) >= 500 or is_raw_or_api) else "CONFUSING",
                title=f"Background request failed (HTTP {top.get('status')}) after clicking '{control.label}'",
                detail=f"{top.get('method', 'GET')} {top.get('url', '')} returned {top.get('status')}.",
                evidence=str(top.get("body_excerpt", ""))[:260],
            )
        )

    # 4. Slow hang / latency SLA
    if latency_ms >= 8000:
        flags.append(
            DeterministicFlag(
                code="SLOW_HANG",
                severity="CONFUSING" if latency_ms < 15000 else "BLOCKER",
                title=f"'{control.label}' took {latency_ms/1000:.1f}s to respond",
                detail="Feels hung or sluggish compared to an established platform.",
                evidence=f"latency_ms={round(latency_ms)}",
            )
        )

    # 5. Dead click (no navigation, no modal, no download, no checkout, no meaningful text change)
    dom_delta = abs(after_state.get("body_len", 0) - before_state.get("body_len", 0))
    text_same = after_text[:800] == before_state.get("body_excerpt", "")[:800]
    counts_same = after_state.get("item_counts") == before_state.get("item_counts")
    if (
        not url_changed
        and not modal_opened
        and not download_info
        and not checkout_intercept
        and dom_delta < 15
        and text_same
        and counts_same
        and not net_failures
    ):
        flags.append(
            DeterministicFlag(
                code="DEAD_CLICK",
                severity="BLOCKER",
                title=f"Clicking '{control.label}' did nothing",
                detail="No page change, no drawer/modal, no data update, and no download occurred.",
                evidence=f"from={before_state.get('url')} dom_delta={dom_delta}",
            )
        )

    # 6. Soft-200 error / unfinished stub / unmounted file text
    before_lower = before_state.get("body_excerpt", "").lower()
    for pat, desc in SOFT_ERROR_PATTERNS:
        m = re.search(pat, combined_text, re.IGNORECASE)
        if m:
            # Avoid double-blaming if exact text was already on parent page and URL didn't change
            if not url_changed and not modal_opened and re.search(pat, before_lower, re.IGNORECASE):
                continue
            flags.append(
                DeterministicFlag(
                    code="SOFT_ERROR_OR_STUB",
                    severity="BLOCKER" if "not mounted" in desc.lower() or "error" in desc.lower() or "sandbox" in desc.lower() else "CONFUSING",
                    title=f"{desc} after clicking '{control.label}'",
                    detail=f"Matched '{m.group(0)}' on {after_state.get('url', '')}.",
                    evidence=combined_text[max(0, m.start() - 60) : m.end() + 140],
                )
            )
            break

    # 7. Embedded iframe / sandbox failure
    for fr in after_state.get("frames", []):
        if fr.has_error or fr.is_blank:
            flags.append(
                DeterministicFlag(
                    code="IFRAME_OR_SANDBOX_FAILURE",
                    severity="BLOCKER",
                    title=f"Embedded viewer / iframe problem after clicking '{control.label}'",
                    detail=fr.error_reason or "Embedded iframe failed to render content.",
                    evidence=f"src={fr.src_attr} sandbox={fr.sandbox_attr!r} status={fr.http_status} chars={fr.body_chars}",
                )
            )

    # 8. Empty table after filter/tab click OR claim-vs-rendered count contradiction
    b_rows = before_state.get("item_counts", {}).get("table_rows", 0)
    a_rows = after_state.get("item_counts", {}).get("table_rows", 0)
    a_has_table = bool(after_state.get("item_counts", {}).get("has_table"))
    if control.region == "tab_filter" and b_rows > 0 and a_has_table and a_rows == 0:
        flags.append(
            DeterministicFlag(
                code="SILENT_EMPTY_FILTER",
                severity="CONFUSING",
                title=f"Filter/tab '{control.label}' emptied the table to 0 rows",
                detail=f"Table dropped from {b_rows} visible rows to 0 rows after clicking '{control.label}'.",
                evidence=after_text[:240],
            )
        )

    for claim in after_state.get("claim_matches", []):
        claimed = int(claim.get("claimed", 0))
        if claimed >= 3 and a_has_table and a_rows == 0:
            flags.append(
                DeterministicFlag(
                    code="CLAIM_COUNT_CONTRADICTION",
                    severity="CONFUSING",
                    title=f"Heading claims '{claim['heading']}' but table shows 0 rows",
                    detail="Visible summary count contradicts the actual rendered table below it.",
                    evidence=f"heading={claim['heading']} visible_table_rows={a_rows}",
                )
            )
            break
        if (
            claimed >= 3
            and a_has_table
            and a_rows > 0
            and abs(claimed - a_rows) > 0
            and "all " in claim["heading"].lower()
            and a_rows != claimed
            and a_rows <= 30
        ):
            flags.append(
                DeterministicFlag(
                    code="CLAIM_COUNT_CONTRADICTION",
                    severity="CONFUSING",
                    title=f"Heading says '{claim['heading']}' but table displays {a_rows} rows",
                    detail="Displayed row count does not match the explicit total in the heading.",
                    evidence=f"claimed={claimed} actual_rows={a_rows}",
                )
            )
            break

    # 9. Download / raw binary endpoint mismatch
    if download_info and not download_info.get("ok"):
            flags.append(
                DeterministicFlag(
                    code="BROKEN_DOWNLOAD",
                    severity="BLOCKER",
                    title=f"Download/raw file '{control.label}' failed",
                    detail=str(download_info.get("detail", "Download failed or returned invalid file.")),
                    evidence=json.dumps(download_info)[:240],
                )
            )

    # 10. Checkout / Live Stripe sandbox-mode leak detection
    if checkout_intercept:
        if checkout_intercept.get("is_test_mode"):
            flags.append(
                DeterministicFlag(
                    code="SANDBOX_TEST_MODE_LEAK",
                    severity="BLOCKER",
                    title=f"Checkout button '{control.label}' opened a TEST/SANDBOX Stripe session",
                    detail=f"Detected test-mode Stripe target ({checkout_intercept.get('target_url', '')[:90]}).",
                    evidence=json.dumps(checkout_intercept)[:260],
                )
            )
        elif checkout_intercept.get("error"):
            flags.append(
                DeterministicFlag(
                    code="BROKEN_CHECKOUT",
                    severity="BLOCKER",
                    title=f"Checkout handoff for '{control.label}' failed",
                    detail=str(checkout_intercept.get("error")),
                    evidence=json.dumps(checkout_intercept)[:260],
                )
            )

    # Scan page text & response URLs for live test-mode / localhost leaks (on live sites OR canary test-mode URLs)
    scan_blob = f"{after_state.get('url', '')}\n{combined_text}"
    for pat, desc in TEST_LEAK_PATTERNS:
        if "localhost" in pat and not is_live:
            continue
        m = re.search(pat, scan_blob, re.IGNORECASE)
        if m:
            flags.append(
                DeterministicFlag(
                    code="SANDBOX_TEST_MODE_LEAK",
                    severity="BLOCKER",
                    title=desc,
                    detail=f"Detected '{m.group(0)}' after clicking '{control.label}'.",
                    evidence=scan_blob[max(0, m.start() - 40) : m.end() + 100],
                )
            )
            break

    # 11. Back / Close continuity break
    if back_check is not None and not back_check.passed:
        flags.append(
            DeterministicFlag(
                code="BACK_CONTINUITY_BREAK",
                severity="CONFUSING",
                title=f"Returning back from '{control.label}' broke navigation state",
                detail=back_check.detail,
                evidence=f"method={back_check.method} returned={back_check.returned_to_url}",
            )
        )

    return flags


def _probe_interactive_widgets(
    page: Page,
    site_url: str,
    shots_dir: Path,
    probe_counter: list[int],
    frame_statuses: dict[str, int],
) -> list[InteractiveProbeResult]:
    results: list[InteractiveProbeResult] = []
    route = _strip_host_prefix(page.url)

    # 1. Probe Query / Code / API Sandbox or Interactive Tool Runner
    try:
        sandbox_info = page.evaluate(
            """() => {
                const isVis = (el) => {
                    if (!el) return false;
                    const st = getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden') return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 12 && r.height > 12;
                };
                const btns = Array.from(document.querySelectorAll('button, [role="button"]')).filter(isVis);
                let runBtn = null;
                let presetBtn = null;
                for (const b of btns) {
                    const t = (b.innerText || b.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
                    if (!presetBtn && /(sample|example|preset|demo\\s+query|load\\s+sample)/i.test(t)) {
                        b.setAttribute('data-jo-preset', '1');
                        presetBtn = t;
                    }
                    if (!runBtn && /\\b(run|execute|run\\s+query|try\\s+it|test\\s+endpoint|scrub|calculate|analyze|compute)\\b/i.test(t)) {
                        b.setAttribute('data-jo-run', '1');
                        runBtn = t;
                    }
                }
                const ta = Array.from(document.querySelectorAll('textarea')).find(isVis);
                if (ta) ta.setAttribute('data-jo-ta', '1');
                const hasLeaflet = Boolean(document.querySelector('.leaflet-container'));
                return {
                    runBtn,
                    presetBtn,
                    hasTextarea: Boolean(ta),
                    taValue: ta ? (ta.value || '').slice(0, 120) : '',
                    hasLeaflet,
                };
            }"""
        )
    except (PlaywrightError, OSError, ValueError, RuntimeError):
        sandbox_info = {}

    if sandbox_info.get("runBtn"):
        probe_counter[0] += 1
        pid = f"probe-{probe_counter[0]:02d}"
        run_label = str(sandbox_info["runBtn"])
        before_shot = shots_dir / f"{pid}-before.png"
        after_shot = shots_dir / f"{pid}-after.png"
        try:
            page.screenshot(path=str(before_shot), full_page=False)
        except (PlaywrightError, OSError, ValueError, RuntimeError):
            before_shot = None

        before_state = _capture_page_state(page, frame_statuses)
        api_calls: list[dict[str, Any]] = []
        p_console: list[str] = []

        def _on_c(msg: Any) -> None:
            if msg.type == "error":
                p_console.append(str(msg.text)[:240])

        def _on_pe(exc: Any) -> None:
            p_console.append(f"pageerror: {exc}"[:240])

        def _on_resp(resp: Any) -> None:
            if resp.request.resource_type in ("fetch", "xhr") or "/api/" in resp.url or "/sandbox" in resp.url:
                body_snip = ""
                if resp.status >= 400:
                    try:
                        body_snip = resp.text()[:240]
                    except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
                        logger.debug('ignored: %s', exc)
                api_calls.append({"url": resp.url, "status": resp.status, "body": body_snip})

        page.on("console", _on_c)
        page.on("pageerror", _on_pe)
        page.on("response", _on_resp)
        t0 = time.monotonic()
        action_notes: list[str] = []
        try:
            if sandbox_info.get("presetBtn"):
                loc_p = page.locator("[data-jo-preset='1']").first
                if loc_p.count() > 0:
                    loc_p.click(timeout=2500)
                    page.wait_for_timeout(300)
                    action_notes.append(f"Clicked preset '{sandbox_info['presetBtn']}'")
            elif sandbox_info.get("hasTextarea") and not sandbox_info.get("taValue"):
                loc_ta = page.locator("[data-jo-ta='1']").first
                if loc_ta.count() > 0:
                    loc_ta.fill("SELECT 1 AS test_value")
                    action_notes.append("Entered sample input in textarea")

            loc_r = page.locator("[data-jo-run='1']").first
            loc_r.scroll_into_view_if_needed(timeout=2000)
            loc_r.click(timeout=3000)
            action_notes.append(f"Clicked '{run_label}'")
            _wait_for_settle(page, timeout_ms=5200)
        except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
            p_console.append(f"click_error: {exc}"[:220])
        finally:
            page.remove_listener("console", _on_c)
            page.remove_listener("pageerror", _on_pe)
            page.remove_listener("response", _on_resp)

        latency_ms = round((time.monotonic() - t0) * 1000, 1)
        after_state = _capture_page_state(page, frame_statuses)
        try:
            page.screenshot(path=str(after_shot), full_page=False)
        except (PlaywrightError, OSError, ValueError, RuntimeError):
            after_shot = None

        p_flags: list[DeterministicFlag] = []
        failed_apis = [a for a in api_calls if int(a["status"]) >= 400]
        if failed_apis:
            p_flags.append(
                DeterministicFlag(
                    code="SANDBOX_API_ERROR",
                    severity="BLOCKER",
                    title=f"Interactive tool/sandbox '{run_label}' API returned HTTP {failed_apis[0]['status']}",
                    detail=f"Endpoint {failed_apis[0]['url']} failed during live sandbox execution.",
                    evidence=str(failed_apis[0].get("body", ""))[:260],
                )
            )
        if p_console:
            p_flags.append(
                DeterministicFlag(
                    code="SANDBOX_CONSOLE_ERROR",
                    severity="BLOCKER",
                    title=f"Interactive tool/sandbox '{run_label}' threw browser errors",
                    detail=" | ".join(p_console[:3]),
                    evidence=" | ".join(p_console[:3]),
                )
            )
        after_txt = after_state.get("body_excerpt", "")
        before_txt = before_state.get("body_excerpt", "")
        for pat, desc in SOFT_ERROR_PATTERNS:
            m = re.search(pat, after_txt, re.IGNORECASE)
            if m and not re.search(pat, before_txt, re.IGNORECASE):
                p_flags.append(
                    DeterministicFlag(
                        code="SANDBOX_RUNTIME_ERROR",
                        severity="BLOCKER",
                        title=f"Interactive tool/sandbox '{run_label}' displayed an error",
                        detail=f"{desc}: matched '{m.group(0)}'",
                        evidence=after_txt[max(0, m.start() - 60) : m.end() + 140],
                    )
                )
                break
        if not failed_apis and not p_console and after_txt == before_txt and not api_calls:
            p_flags.append(
                DeterministicFlag(
                    code="SANDBOX_NO_OUTPUT",
                    severity="CONFUSING",
                    title=f"Clicking '{run_label}' produced no visible output or network call",
                    detail="Interactive control appeared unresponsive when executed.",
                    evidence=f"route={route}",
                )
            )

        results.append(
            InteractiveProbeResult(
                probe_id=pid,
                route=route,
                url=page.url,
                widget_type="sandbox_query",
                label=run_label,
                action_taken=" -> ".join(action_notes),
                api_statuses=api_calls,
                latency_ms=latency_ms,
                before_excerpt=before_txt[:700],
                after_excerpt=after_txt[:900],
                screenshot_before=str(before_shot) if before_shot else None,
                screenshot_after=str(after_shot) if after_shot else None,
                console_errors=p_console,
                passed=len(p_flags) == 0,
                flags=p_flags,
                detail="; ".join(f.title for f in p_flags) if p_flags else "Executed cleanly with live output.",
            )
        )

    # 2. Probe Map / Tile Health if Leaflet is present
    if sandbox_info.get("hasLeaflet"):
        probe_counter[0] += 1
        pid = f"probe-{probe_counter[0]:02d}"
        page.wait_for_timeout(1200)
        st = _capture_page_state(page, frame_statuses)
        ic = st.get("item_counts", {})
        loaded = int(ic.get("leaflet_tiles_loaded", 0))
        broken = int(ic.get("leaflet_tiles_broken", 0))
        m_flags: list[DeterministicFlag] = []
        if loaded == 0:
            m_flags.append(
                DeterministicFlag(
                    code="MAP_TILES_MISSING",
                    severity="CONFUSING",
                    title="Interactive map rendered with 0 loaded map tiles",
                    detail=f"Map container on {route} had 0 loaded tiles (broken={broken}).",
                    evidence=f"loaded={loaded} broken={broken}",
                )
            )
        results.append(
            InteractiveProbeResult(
                probe_id=pid,
                route=route,
                url=page.url,
                widget_type="map_canvas",
                label="Interactive Map",
                action_taken="Verified Leaflet map tile hydration",
                passed=len(m_flags) == 0,
                flags=m_flags,
                detail=f"Tiles loaded={loaded}, broken={broken}",
            )
        )

    # 3. Probe Visible Search / Filter Input (safe read-only query then clear)
    try:
        has_search = page.evaluate(
            """() => {
                const isVis = (el) => {
                    const st = getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    return st.display !== 'none' && st.visibility !== 'hidden' && r.width > 60 && r.height > 18;
                };
                const inp = Array.from(document.querySelectorAll('input[type="search"], input[type="text"], input:not([type])')).find(el => {
                    if (!isVis(el) || el.disabled || el.readOnly) return false;
                    const hint = ((el.placeholder || '') + ' ' + (el.getAttribute('aria-label') || '') + ' ' + (el.name || '') + ' ' + (el.id || '')).toLowerCase();
                    if (/(email|pass|token|phone|card|name|first|last|company|zip|message)/.test(hint)) return false;
                    return /(search|filter|find|county|city|query|dataset|store|ticker|parcel|keyword)/.test(hint);
                });
                if (!inp) return null;
                inp.setAttribute('data-jo-search', '1');
                return (inp.placeholder || inp.getAttribute('aria-label') || inp.name || 'Search').slice(0, 60);
            }"""
        )
    except (PlaywrightError, OSError, ValueError, RuntimeError):
        has_search = None

    if has_search:
        probe_counter[0] += 1
        pid = f"probe-{probe_counter[0]:02d}"
        s_console: list[str] = []
        s_apis: list[dict[str, Any]] = []

        def _sc(msg: Any) -> None:
            if msg.type == "error":
                s_console.append(str(msg.text)[:220])

        def _sr(resp: Any) -> None:
            if resp.request.resource_type in ("fetch", "xhr"):
                s_apis.append({"url": resp.url, "status": resp.status})

        page.on("console", _sc)
        page.on("response", _sr)
        t0 = time.monotonic()
        before_st = _capture_page_state(page, frame_statuses)
        try:
            loc_s = page.locator("[data-jo-search='1']").first
            loc_s.fill("data")
            page.wait_for_timeout(900)
            after_st = _capture_page_state(page, frame_statuses)
            # Clear input afterwards so downstream exploration isn't filtered
            loc_s.fill("")
            page.wait_for_timeout(400)
        except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
            s_console.append(str(exc)[:180])
            after_st = before_st
        finally:
            page.remove_listener("console", _sc)
            page.remove_listener("response", _sr)

        s_flags: list[DeterministicFlag] = []
        bad_apis = [a for a in s_apis if int(a["status"]) >= 400]
        if bad_apis:
            s_flags.append(
                DeterministicFlag(
                    code="SEARCH_API_ERROR",
                    severity="BLOCKER",
                    title=f"Search input '{has_search}' triggered HTTP {bad_apis[0]['status']}",
                    detail=f"Endpoint {bad_apis[0]['url']} failed when typing a query.",
                    evidence=json.dumps(bad_apis[0]),
                )
            )
        if s_console:
            s_flags.append(
                DeterministicFlag(
                    code="SEARCH_CONSOLE_ERROR",
                    severity="CONFUSING",
                    title=f"Search input '{has_search}' threw browser error",
                    detail=" | ".join(s_console[:2]),
                    evidence=" | ".join(s_console[:2]),
                )
            )
        results.append(
            InteractiveProbeResult(
                probe_id=pid,
                route=route,
                url=page.url,
                widget_type="search_input",
                label=str(has_search),
                action_taken="Typed 'data' into search/filter box and cleared",
                api_statuses=s_apis,
                latency_ms=round((time.monotonic() - t0) * 1000, 1),
                before_excerpt=before_st.get("body_excerpt", "")[:400],
                after_excerpt=after_st.get("body_excerpt", "")[:400],
                console_errors=s_console,
                passed=len(s_flags) == 0,
                flags=s_flags,
                detail="; ".join(f.title for f in s_flags) if s_flags else "Search responded cleanly.",
            )
        )

    return results


def _prioritize_controls(
    controls: list[ControlCandidate],
    depth: int,
    seen_patterns_global: dict[str, int],
    seen_nav_hrefs: set[str],
    max_pick: int,
    checkout_probed: list[bool],
) -> list[ControlCandidate]:
    """Select diverse high-signal controls with equivalence-class sampling."""
    # If a modal/drawer is open, strongly prioritize controls INSIDE it!
    modal_controls = [c for c in controls if c.in_modal and c.safety != "skip_destructive"]
    if modal_controls and depth >= 1:
        # Exclude plain Close/X from drill-down (Back check handles closing!)
        drill = [
            c
            for c in modal_controls
            if not re.fullmatch(r"(close|×|x|esc|cancel|dismiss)", c.label.strip(), re.IGNORECASE)
        ]
        if drill:
            return drill[: min(max_pick, 3)]

    scored: list[tuple[int, ControlCandidate]] = []
    local_pattern_counts: dict[str, int] = {}

    for c in controls:
        if c.safety == "skip_destructive":
            continue
        if re.fullmatch(r"(close|×|x|esc|cancel|dismiss)", c.label.strip(), re.IGNORECASE):
            continue
        if depth >= 1 and re.search(r"\b(back\s+to\s+home|return\s+home|go\s+home)\b", c.label, re.IGNORECASE):
            continue
        if c.safety == "checkout_probe" and checkout_probed[0]:
            continue
        if c.is_external and depth == 0:
            # Cross-site links are verified separately; keep 1 external drill-down at deeper hops
            continue
        if depth >= 1 and c.region in ("header_nav", "footer"):
            # Don't waste depth 2-5 re-clicking the global navbar!
            continue
        if depth >= 1 and c.href and urlparse(c.href).path.rstrip("/") == "":
            # Don't bounce back to homepage `/` during a deep drill-down
            continue
        if c.href and c.href in seen_nav_hrefs and c.region == "header_nav":
            continue

        # Equivalence-class cap: test up to 2 diverse representatives per repeated pattern
        pat_limit = 1 if c.region in ("header_nav", "footer", "tab_filter", "hero") else 2
        if seen_patterns_global.get(c.pattern_key, 0) >= pat_limit:
            continue
        if local_pattern_counts.get(c.pattern_key, 0) >= pat_limit:
            continue

        score = 50
        if depth == 0:
            if c.region == "hero":
                score = 95
            elif c.region == "header_nav":
                score = 90
            elif c.region in ("card", "table_row"):
                score = 88
            elif c.region == "tab_filter":
                score = 84
            elif c.region == "sandbox_tool":
                score = 86
            elif c.region == "footer":
                score = 35
        else:
            # Deep inside a subpage: prioritize detail drill-downs, raw evidence, tabs, cards, sandboxes!
            if c.in_modal:
                score = 100
            elif re.search(r"\b(raw|pdf|evidence|viewer|document|inspect|detail|open|view|preview|sandbox|playground|explore|run)\b", c.label, re.IGNORECASE):
                score = 96
            elif c.region in ("table_row", "card"):
                score = 92
            elif c.region == "tab_filter":
                score = 88
            elif c.region == "sandbox_tool":
                score = 90
            elif c.safety == "checkout_probe":
                score = 85

        scored.append((score, c))
        local_pattern_counts[c.pattern_key] = local_pattern_counts.get(c.pattern_key, 0) + 1

    scored.sort(key=lambda pair: (-pair[0], pair[1].dom_index))
    return [c for _, c in scored[:max_pick]]


def _run_back_continuity_check(
    page: Page,
    parent_url: str,
    modal_opened: bool,
    shots_dir: Path,
    hop_id: str,
    frame_statuses: dict[str, int],
) -> BackCheckResult:
    b_console: list[str] = []

    def _on_c(msg: Any) -> None:
        if msg.type == "error":
            b_console.append(str(msg.text)[:200])

    page.on("console", _on_c)
    shot_path = shots_dir / f"{hop_id}-after-back.png"
    try:
        if modal_opened:
            # Try close button inside modal, else Escape
            closed = False
            try:
                close_btn = page.locator(
                    "[role='dialog'] button[aria-label*='close' i], "
                    ".modal button[aria-label*='close' i], "
                    ".drawer button[aria-label*='close' i], "
                    "button.close, .modal-close, .drawer-close, #evidenceClose, "
                    "button:has-text('×'), button:has-text('Close')"
                ).first
                if close_btn.count() > 0 and close_btn.is_visible():
                    close_btn.click(timeout=2000)
                    closed = True
            except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
                logger.debug('ignored: %s', exc)
            if not closed:
                page.keyboard.press("Escape")
            page.wait_for_timeout(450)
            after_st = _capture_page_state(page, frame_statuses)
            try:
                page.screenshot(path=str(shot_path), full_page=False)
            except (PlaywrightError, OSError, ValueError, RuntimeError):
                shot_path = None
            still_open = after_st.get("modal_count", 0) > 0
            passed = not still_open and not b_console and after_st.get("body_len", 0) > 40
            detail = (
                "Drawer/modal remained stuck open after clicking Close/Escape."
                if still_open
                else ("Console errors on close: " + "; ".join(b_console[:2]) if b_console else "Modal closed cleanly.")
            )
            return BackCheckResult(
                method="close_modal",
                returned_to_url=page.url,
                expected_parent_url=parent_url,
                passed=passed,
                detail=detail,
                screenshot_after_back=str(shot_path) if shot_path else None,
            )

        # Browser Back check
        resp = page.go_back(wait_until="domcontentloaded", timeout=8000)
        _wait_for_settle(page, timeout_ms=2200)
        status = resp.status if resp else None
        after_st = _capture_page_state(page, frame_statuses)
        try:
            page.screenshot(path=str(shot_path), full_page=False)
        except (PlaywrightError, OSError, ValueError, RuntimeError):
            shot_path = None
        body_text = after_st.get("body_excerpt", "")
        has_err_text = any(
            re.search(pat, body_text, re.IGNORECASE)
            for pat, _ in SOFT_ERROR_PATTERNS[:6]
        )
        passed = (
            (status is None or status < 400)
            and after_st.get("body_len", 0) > 40
            and not has_err_text
            and not b_console
        )
        reasons: list[str] = []
        if status is not None and status >= 400:
            reasons.append(f"HTTP {status}")
        if after_st.get("body_len", 0) <= 40:
            reasons.append("blank screen after Back")
        if has_err_text:
            reasons.append("error message displayed after Back")
        if b_console:
            reasons.append(f"console error: {b_console[0][:120]}")
        return BackCheckResult(
            method="browser_back",
            returned_to_url=page.url,
            expected_parent_url=parent_url,
            http_status=status,
            passed=passed,
            detail="; ".join(reasons) if reasons else "Browser Back returned cleanly.",
            screenshot_after_back=str(shot_path) if shot_path else None,
        )
    except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
        return BackCheckResult(
            method="close_modal" if modal_opened else "browser_back",
            returned_to_url=page.url,
            expected_parent_url=parent_url,
            passed=False,
            detail=f"Back navigation raised exception: {exc}"[:220],
        )
    finally:
        page.remove_listener("console", _on_c)


def _check_cross_site_links(
    site_url: str,
    observed_links: dict[str, tuple[str, str]],
    *,
    ecosystem_domains: list[str] | None = None,
    private_domains: list[str] | None = None,
) -> tuple[list[CrossSiteCheck], list[DeterministicFlag]]:
    checks: list[CrossSiteCheck] = []
    firewall_flags: list[DeterministicFlag] = []
    src_host = (urlparse(site_url).hostname or "").lower().removeprefix("www.")
    private_set = {d.lower().removeprefix("www.") for d in (private_domains or ())}
    sister_set = set(SISTER_HOSTS) | {d.lower().removeprefix("www.") for d in (ecosystem_domains or ())}
    is_public_site = src_host not in private_set

    with httpx.Client(timeout=10.0, follow_redirects=True) as client:
        for target_url, (source_url, label) in list(observed_links.items())[:20]:
            thost = (urlparse(target_url).hostname or "").lower().removeprefix("www.")
            if is_public_site and thost in private_set:
                firewall_flags.append(
                    DeterministicFlag(
                        code="BRAND_FIREWALL_LEAK",
                        severity="BLOCKER",
                        title=f"Public site links directly to private host {thost}",
                        detail=f"Link '{label}' on {source_url} points to {target_url}.",
                        evidence=target_url,
                    )
                )
                continue
            if thost not in sister_set or thost == src_host:
                continue
            try:
                r = client.get(target_url)
                ok = r.status_code < 400
                checks.append(
                    CrossSiteCheck(
                        source_url=source_url,
                        link_label=label,
                        target_url=target_url,
                        http_status=r.status_code,
                        final_url=str(r.url),
                        passed=ok,
                        detail=f"HTTP {r.status_code}" if ok else f"Broken sister-site link (HTTP {r.status_code})",
                    )
                )
            except httpx.HTTPError as exc:
                checks.append(
                    CrossSiteCheck(
                        source_url=source_url,
                        link_label=label,
                        target_url=target_url,
                        passed=False,
                        detail=f"Connection error: {exc}"[:180],
                    )
                )
    return checks, firewall_flags


def run_journey_collector(
    config: SiteConfig,
    out_dir: Path,
    *,
    max_depth: int = 4,
    max_hops: int = 28,
    max_mobile_hops: int = 6,
    include_mobile: bool = True,
    delay_ms: int = 350,
) -> SiteJourneyReport:
    """
    Execute deep recursive multi-hop Playwright exploration across a site,
    capturing annotated BEFORE screenshots, AFTER screenshots, iframe/sandbox/tool probes,
    Back-continuity checks, and deterministic silent-failure flags.
    """
    t0 = time.monotonic()
    out_dir.mkdir(parents=True, exist_ok=True)
    shots_dir = out_dir / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)

    slug = _slugify(config.site_url)
    auth: EphemeralAuthSession = bootstrap_site_auth(config.site_url, config.auth_profile)

    journeys: list[JourneyChain] = []
    all_probes: list[InteractiveProbeResult] = []
    probed_route_templates: set[str] = set()
    probed_widget_actions: set[tuple[str, str]] = set()
    routes_visited: list[str] = []
    observed_external_links: dict[str, tuple[str, str]] = {}
    brand_firewall_flags: list[DeterministicFlag] = []
    entry_screenshots: list[dict[str, str]] = []
    seen_patterns_global: dict[str, int] = {}
    seen_nav_hrefs: set[str] = set()
    checkout_probed = [False]
    hop_counter = [0]
    probe_counter = [0]
    journey_counter = [0]

    def _record_route(url: str) -> None:
        r = _strip_host_prefix(url)
        if r not in routes_visited:
            routes_visited.append(r)

    def _scan_brand_firewall(page_url: str, body_excerpt: str) -> None:
        src_host = (urlparse(config.site_url).hostname or "").lower().removeprefix("www.")
        priv = [d.lower().removeprefix("www.") for d in config.private_domains if d.strip()]
        if not priv or src_host in priv:
            return
        for dom in priv:
            if re.search(re.escape(dom), body_excerpt, re.IGNORECASE):
                brand_firewall_flags.append(
                    DeterministicFlag(
                        code="BRAND_FIREWALL_LEAK",
                        severity="BLOCKER",
                        title=f"Public page mentions private domain {dom}",
                        detail=f"Detected '{dom}' in visible text on {page_url}.",
                        evidence=body_excerpt[:240],
                    )
                )

    def _configure_context(browser: Any, viewport: dict[str, int], is_mobile: bool = False) -> BrowserContext:
        ctx_kwargs: dict[str, Any] = {
            "viewport": viewport,
            "accept_downloads": True,
            "ignore_https_errors": False,
        }
        if is_mobile:
            ctx_kwargs["is_mobile"] = True
            ctx_kwargs["has_touch"] = True
        if config.storage_state_path and Path(config.storage_state_path).exists():
            ctx_kwargs["storage_state"] = config.storage_state_path
        if auth.extra_headers:
            ctx_kwargs["extra_http_headers"] = dict(auth.extra_headers)
        ctx = browser.new_context(**ctx_kwargs)
        if auth.cookies:
            ctx.add_cookies(auth.cookies)
        return ctx

    def _run_hop(
        ctx: BrowserContext,
        page: Page,
        journey: JourneyChain,
        control: ControlCandidate,
        depth: int,
        trail: list[str],
        viewport_label: str,
        frame_statuses: dict[str, int],
    ) -> tuple[JourneyHop, Page, bool]:
        """Execute one real click hop and return (hop, active_page, transitioned)."""
        hop_counter[0] += 1
        hop_id = f"hop-{hop_counter[0]:03d}"
        before_state = _capture_page_state(page, frame_statuses)
        before_url = page.url
        before_shot_path = shots_dir / f"{hop_id}-before.png"
        before_shot = _screenshot_with_highlight(page, control, before_shot_path)

        hop_console: list[str] = []
        hop_net_fails: list[dict[str, Any]] = []
        checkout_intercept: dict[str, Any] | None = None
        download_info: dict[str, Any] | None = None
        main_nav_status: list[int | None] = [None]
        active_page = page
        opened_new_tab = False

        if control.safety == "checkout_probe":
            checkout_probed[0] = True

        # Intercept Stripe checkout navigations safely (capture LIVE vs TEST mode, abort before charging)
        def _stripe_route_handler(route_obj: Any) -> None:
            nonlocal checkout_intercept
            req_url = route_obj.request.url
            if any(h in req_url.lower() for h in ("checkout.stripe.com", "buy.stripe.com", "billing.stripe.com")):
                is_test = bool(re.search(r"cs_test_|pk_test_|/test/", req_url, re.IGNORECASE))
                checkout_intercept = {
                    "target_url": req_url,
                    "is_test_mode": is_test,
                    "mode": "TEST_SANDBOX" if is_test else "LIVE_STRIPE",
                    "aborted_safely": True,
                }
                route_obj.abort("aborted")
                return
            route_obj.continue_()

        def _on_console(msg: Any) -> None:
            if msg.type == "error":
                hop_console.append(str(msg.text)[:260])

        def _on_pageerror(exc: Any) -> None:
            hop_console.append(f"pageerror: {exc}"[:260])

        def _on_response(resp: Any) -> None:
            nonlocal checkout_intercept
            rurl = resp.url
            status = resp.status
            rtype = resp.request.resource_type
            if rtype == "document":
                if resp.frame == active_page.main_frame:
                    main_nav_status[0] = status
                else:
                    frame_statuses[rurl] = status
            if status >= 400:
                body_snip = ""
                try:
                    ct = (resp.headers.get("content-type") or "").lower()
                    if any(t in ct for t in ("json", "text", "html")):
                        body_snip = resp.text()[:260]
                except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
                    logger.debug('ignored: %s', exc)
                hop_net_fails.append(
                    {
                        "url": rurl,
                        "method": resp.request.method,
                        "status": status,
                        "resource_type": rtype,
                        "body_excerpt": body_snip,
                    }
                )
            # Inspect billing checkout API payloads for cs_test_ / errors
            if any(k in rurl.lower() for k in ("/checkout", "/billing", "/stripe")):
                try:
                    txt = resp.text()[:600]
                    if re.search(r"cs_test_|pk_test_", txt):
                        checkout_intercept = {
                            "target_url": rurl,
                            "is_test_mode": True,
                            "mode": "TEST_SANDBOX_API",
                            "status": status,
                            "excerpt": txt[:200],
                        }
                    elif status >= 400:
                        checkout_intercept = {
                            "target_url": rurl,
                            "is_test_mode": False,
                            "error": f"Checkout API returned HTTP {status}: {txt[:180]}",
                        }
                except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
                    logger.debug('ignored: %s', exc)

        def _on_req_failed(req: Any) -> None:
            err_txt = str(req.failure or "")
            if "ERR_ABORTED" in err_txt and (
                "stripe.com" in req.url.lower()
                or req.resource_type == "ping"
                or "/api/t" in req.url.lower()
                or "/telemetry" in req.url.lower()
            ):
                return
            if "favicon.ico" in req.url.lower():
                return
            hop_net_fails.append(
                {
                    "url": req.url,
                    "method": req.method,
                    "status": 0,
                    "resource_type": req.resource_type,
                    "body_excerpt": err_txt[:200],
                }
            )

        def _on_download(dl: Any) -> None:
            nonlocal download_info
            try:
                suggested = dl.suggested_filename
                fail = dl.failure()
                tmp_path = dl.path()
                size = Path(tmp_path).stat().st_size if tmp_path and Path(tmp_path).exists() else 0
                head_bytes = Path(tmp_path).read_bytes()[:240] if tmp_path and Path(tmp_path).exists() else b""
                head_txt = head_bytes.decode("utf-8", errors="ignore")
                bad_payload = (
                    size == 0
                    or bool(fail)
                    or (
                        suggested.lower().endswith(".pdf")
                        and not head_bytes.startswith(b"%PDF")
                    )
                    or bool(re.search(r'"error"\s*:|not\s+mounted|404\s+not\s+found', head_txt, re.IGNORECASE))
                )
                download_info = {
                    "filename": suggested,
                    "size_bytes": size,
                    "ok": not bad_payload,
                    "detail": (
                        f"Download failed ({fail})"
                        if fail
                        else (
                            f"Downloaded '{suggested}' does not contain valid file data ({head_txt[:100]})"
                            if bad_payload
                            else f"Downloaded '{suggested}' ({size} bytes)"
                        )
                    ),
                }
            except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
                download_info = {"ok": False, "detail": f"Download inspection error: {exc}"[:180]}

        ctx.route("**/*stripe.com/**", _stripe_route_handler)
        page.on("console", _on_console)
        page.on("pageerror", _on_pageerror)
        page.on("response", _on_response)
        page.on("requestfailed", _on_req_failed)
        page.on("download", _on_download)

        pages_before = set(ctx.pages)
        t_click = time.monotonic()
        try:
            loc = page.locator(control.selector_hint).first
            if loc.count() > 0:
                loc.scroll_into_view_if_needed(timeout=2000)
                loc.click(timeout=5000)
            elif control.href:
                page.goto(control.href, wait_until="domcontentloaded", timeout=10000)
            _wait_for_settle(page, timeout_ms=4200)
            if delay_ms > 0:
                page.wait_for_timeout(delay_ms)
        except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
            if not checkout_intercept:
                hop_console.append(f"click_exception: {exc}"[:240])
        finally:
            try:
                ctx.unroute("**/*stripe.com/**", _stripe_route_handler)
            except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
                logger.debug('ignored: %s', exc)
            page.remove_listener("console", _on_console)
            page.remove_listener("pageerror", _on_pageerror)
            page.remove_listener("response", _on_response)
            page.remove_listener("requestfailed", _on_req_failed)
            page.remove_listener("download", _on_download)

        # Check if a new tab opened
        new_pages = [p for p in ctx.pages if p not in pages_before]
        if new_pages:
            opened_new_tab = True
            active_page = new_pages[-1]
            try:
                _wait_for_settle(active_page, timeout_ms=3500)
            except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
                logger.debug('ignored: %s', exc)

        latency_ms = round((time.monotonic() - t_click) * 1000, 1)
        after_state = _capture_page_state(active_page, frame_statuses)
        after_url = active_page.url

        # Also check if click directly navigated to a raw/binary URL returning JSON/404 error
        if (
            main_nav_status[0] is not None
            and main_nav_status[0] >= 400
            and re.search(r"(/raw|\.pdf|\.csv|\.ics|/download|/export)", after_url, re.IGNORECASE)
        ):
                download_info = {
                    "ok": False,
                    "status": main_nav_status[0],
                    "url": after_url,
                    "detail": f"Raw/file endpoint returned HTTP {main_nav_status[0]}: {after_state.get('body_excerpt', '')[:160]}",
                }

        after_shot_path = shots_dir / f"{hop_id}-after.png"
        try:
            active_page.screenshot(path=str(after_shot_path), full_page=False)
            after_shot = str(after_shot_path)
        except (PlaywrightError, OSError, ValueError, RuntimeError):
            after_shot = None

        url_changed = after_url.rstrip("/") != before_url.rstrip("/") or opened_new_tab
        modal_opened = (
            after_state.get("modal_count", 0) > before_state.get("modal_count", 0)
            or (
                after_state.get("modal_count", 0) > 0
                and after_state.get("modal_text", "")[:120] != before_state.get("modal_text", "")[:120]
            )
        )
        dom_delta = after_state.get("body_len", 0) - before_state.get("body_len", 0)

        # Record outbound links & firewall checks
        if _same_site(after_url, config.site_url):
            _record_route(after_url)
            _scan_brand_firewall(after_url, after_state.get("body_excerpt", ""))
            for lnk in after_state.get("links", []):
                if not _same_site(lnk["href"], config.site_url):
                    observed_external_links.setdefault(lnk["href"], (after_url, lnk["label"]))

        det_flags = _evaluate_deterministic_flags(
            site_url=config.site_url,
            control=control,
            before_state=before_state,
            after_state=after_state,
            http_status=main_nav_status[0],
            latency_ms=latency_ms,
            url_changed=url_changed,
            modal_opened=modal_opened,
            download_info=download_info,
            checkout_intercept=checkout_intercept,
            console_errors=hop_console,
            net_failures=hop_net_fails,
        )

        hop = JourneyHop(
            hop_id=hop_id,
            journey_id=journey.journey_id,
            depth=depth,
            viewport=viewport_label,  # type: ignore[arg-type]
            trail=list(trail) + [control.label],
            from_url=before_url,
            from_title=before_state.get("title", ""),
            from_h1=before_state.get("h1", ""),
            from_context_excerpt=before_state.get("body_excerpt", "")[:900],
            control=control,
            action_type="checkout_probe" if control.safety == "checkout_probe" else "click",
            to_url=after_url,
            http_status=main_nav_status[0],
            latency_ms=latency_ms,
            url_changed=url_changed,
            opened_new_tab=opened_new_tab,
            dom_delta_chars=dom_delta,
            modal_opened=modal_opened,
            modal_text_excerpt=after_state.get("modal_text", "")[:900],
            download_info=download_info,
            checkout_intercept=checkout_intercept,
            before_screenshot=before_shot,
            after_screenshot=after_shot,
            after_title=after_state.get("title", ""),
            after_h1=after_state.get("h1", ""),
            after_headings=after_state.get("headings", []),
            after_body_excerpt=after_state.get("body_excerpt", "")[:2200],
            after_item_counts=after_state.get("item_counts", {}),
            after_frames=after_state.get("frames", []),
            hop_console_errors=hop_console,
            hop_network_failures=hop_net_fails,
            deterministic_flags=det_flags,
        )

        journey.hops.append(hop)
        journey.max_depth_reached = max(journey.max_depth_reached, depth)

        seen_patterns_global[control.pattern_key] = seen_patterns_global.get(control.pattern_key, 0) + 1
        if control.href and control.region == "header_nav":
            seen_nav_hrefs.add(control.href)

        # Probe interactive widgets once per normalized route template
        if _same_site(after_url, config.site_url) and viewport_label == "desktop":
            rtpl = _normalize_route_template(after_url)
            if rtpl not in probed_route_templates:
                probed_route_templates.add(rtpl)
                new_probes = _probe_interactive_widgets(
                    active_page, config.site_url, shots_dir, probe_counter, frame_statuses
                )
                all_probes.extend(new_probes)
                for np in new_probes:
                    probed_widget_actions.add((rtpl, np.label.strip().lower()))

        transitioned = (
            (url_changed or modal_opened)
            and _same_site(after_url, config.site_url)
            and not checkout_intercept
            and not download_info
            and (main_nav_status[0] is None or main_nav_status[0] < 400)
        )
        return hop, active_page, transitioned

    def _drill_recursive(
        ctx: BrowserContext,
        page: Page,
        journey: JourneyChain,
        depth: int,
        trail: list[str],
        viewport_label: str,
        hop_budget_remaining: list[int],
        frame_statuses: dict[str, int],
        max_branch_depth: int,
    ) -> None:
        if depth > max_branch_depth or hop_budget_remaining[0] <= 0:
            return

        controls = _extract_controls(page, config.site_url)
        cur_rtpl = _normalize_route_template(page.url)
        controls = [
            c for c in controls if (cur_rtpl, c.label.strip().lower()) not in probed_widget_actions
        ]
        # Branching factor narrows as we go deeper so we reach depth 4-5 cleanly within budget
        branch_width = 2 if depth <= 2 else 1
        chosen = _prioritize_controls(
            controls,
            depth=depth,
            seen_patterns_global=seen_patterns_global,
            seen_nav_hrefs=seen_nav_hrefs,
            max_pick=branch_width,
            checkout_probed=checkout_probed,
        )
        if not chosen:
            return

        parent_url = page.url
        for idx, ctrl in enumerate(chosen):
            if hop_budget_remaining[0] <= 0:
                break
            if idx > 0:
                # Return to parent state before exploring sibling branch at same depth
                try:
                    page.goto(parent_url, wait_until="domcontentloaded", timeout=10000)
                    _wait_for_settle(page, timeout_ms=2500)
                    # Re-extract controls to re-tag DOM ids on fresh parent
                    fresh = _extract_controls(page, config.site_url)
                    matched = next(
                        (
                            f
                            for f in fresh
                            if f.label == ctrl.label and f.href == ctrl.href and f.region == ctrl.region
                        ),
                        None,
                    )
                    if matched is None:
                        continue
                    ctrl = matched
                except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
                    logger.debug('skipping after error: %s', exc)
                    continue

            hop_budget_remaining[0] -= 1
            hop, active_page, transitioned = _run_hop(
                ctx, page, journey, ctrl, depth, trail, viewport_label, frame_statuses
            )

            if transitioned and depth < max_branch_depth and hop_budget_remaining[0] > 0:
                _drill_recursive(
                    ctx=ctx,
                    page=active_page,
                    journey=journey,
                    depth=depth + 1,
                    trail=hop.trail,
                    viewport_label=viewport_label,
                    hop_budget_remaining=hop_budget_remaining,
                    frame_statuses=frame_statuses,
                    max_branch_depth=max_branch_depth,
                )

            # Perform Back / Close continuity check on leaf drill-downs or opened modals
            if hop.modal_opened or (hop.url_changed and depth >= 2 and not hop.opened_new_tab and _same_site(hop.to_url, config.site_url)):
                back_res = _run_back_continuity_check(
                    active_page,
                    parent_url=hop.from_url,
                    modal_opened=hop.modal_opened,
                    shots_dir=shots_dir,
                    hop_id=hop.hop_id,
                    frame_statuses=frame_statuses,
                )
                hop.back_check = back_res
                if not back_res.passed:
                    hop.deterministic_flags.append(
                        DeterministicFlag(
                            code="BACK_CONTINUITY_BREAK",
                            severity="CONFUSING",
                            title=f"Returning back from '{hop.control.label}' broke navigation state",
                            detail=back_res.detail,
                            evidence=f"method={back_res.method} returned={back_res.returned_to_url}",
                        )
                    )

            if hop.opened_new_tab and active_page != page:
                try:
                    active_page.close()
                except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
                    logger.debug('ignored: %s', exc)

    with sync_playwright() as p:
        browser = launch_chromium(p, headless=True)
        try:
            # --- DESKTOP DEEP MULTI-HOP EXPLORATION ---
            d_ctx = _configure_context(browser, {"width": 1440, "height": 900}, is_mobile=False)
            d_page = d_ctx.new_page()
            frame_statuses: dict[str, int] = {}

            def _global_frame_listener(resp: Any) -> None:
                if resp.request.resource_type == "document":
                    frame_statuses[resp.url] = resp.status

            d_page.on("response", _global_frame_listener)

            # Build entry URLs: primary route first, plus explicit configured routes (origin-relative)
            seed_routes = list(dict.fromkeys(config.routes or ["/"]))
            parsed_base = urlparse(config.site_url)
            site_origin = f"{parsed_base.scheme}://{parsed_base.netloc}"
            entry_urls = [
                urljoin(site_origin + "/", r.lstrip("/")) if r.startswith("/") else urljoin(config.site_url.rstrip("/") + "/", r)
                for r in seed_routes
            ]
            desktop_budget = [max_hops]

            # Start with primary homepage `/` - fan out across top controls AND recurse deep!
            primary_url = entry_urls[0]
            try:
                resp = d_page.goto(primary_url, wait_until="domcontentloaded", timeout=15000)
                _wait_for_settle(d_page, timeout_ms=3500)
                _record_route(d_page.url)
                home_state = _capture_page_state(d_page, frame_statuses)
                _scan_brand_firewall(d_page.url, home_state.get("body_excerpt", ""))
                for lnk in home_state.get("links", []):
                    if not _same_site(lnk["href"], config.site_url):
                        observed_external_links.setdefault(lnk["href"], (d_page.url, lnk["label"]))

                home_shot = shots_dir / "entry-desktop-home.png"
                d_page.screenshot(path=str(home_shot), full_page=False)
                entry_screenshots.append({"label": "Desktop Entry", "src": str(home_shot)})

                # Probe interactive widgets on homepage
                home_tpl = _normalize_route_template(d_page.url)
                probed_route_templates.add(home_tpl)
                home_probes = _probe_interactive_widgets(
                    d_page, config.site_url, shots_dir, probe_counter, frame_statuses
                )
                all_probes.extend(home_probes)
                for hp in home_probes:
                    probed_widget_actions.add((home_tpl, hp.label.strip().lower()))

                # If blocked by 401/403 (e.g. auth failed), record cleanly and stop
                if resp and resp.status in (401, 403):
                    brand_firewall_flags.append(
                        DeterministicFlag(
                            code="ACCESS_BLOCKED",
                            severity="BLOCKER",
                            title=f"Entry page returned HTTP {resp.status} ({auth.mode})",
                            detail=auth.note or f"Site gated with HTTP {resp.status}.",
                            evidence=home_state.get("body_excerpt", "")[:240],
                        )
                    )
                else:
                    # Pick up to 8 diverse entry controls on homepage and trace EACH one recursively!
                    home_controls = _extract_controls(d_page, config.site_url)
                    top_picks = _prioritize_controls(
                        home_controls,
                        depth=0,
                        seen_patterns_global=seen_patterns_global,
                        seen_nav_hrefs=seen_nav_hrefs,
                        max_pick=8,
                        checkout_probed=checkout_probed,
                    )

                    for pick_idx, pick in enumerate(top_picks):
                        if desktop_budget[0] <= 0:
                            break
                        if pick_idx > 0:
                            try:
                                d_page.goto(primary_url, wait_until="domcontentloaded", timeout=12000)
                                _wait_for_settle(d_page, timeout_ms=2500)
                                fresh = _extract_controls(d_page, config.site_url)
                                matched = next(
                                    (
                                        f
                                        for f in fresh
                                        if f.label == pick.label and f.href == pick.href and f.region == pick.region
                                    ),
                                    None,
                                )
                                if matched is None:
                                    continue
                                pick = matched
                            except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
                                logger.debug('skipping after error: %s', exc)
                                continue

                        journey_counter[0] += 1
                        j = JourneyChain(
                            journey_id=f"j-{journey_counter[0]:02d}",
                            title=f"Home -> {pick.label}",
                            viewport="desktop",
                            entry_url=primary_url,
                        )
                        desktop_budget[0] -= 1
                        hop1, active_p, transitioned = _run_hop(
                            d_ctx, d_page, j, pick, depth=1, trail=["Home"], viewport_label="desktop", frame_statuses=frame_statuses
                        )
                        if transitioned and desktop_budget[0] > 0:
                            _drill_recursive(
                                ctx=d_ctx,
                                page=active_p,
                                journey=j,
                                depth=2,
                                trail=hop1.trail,
                                viewport_label="desktop",
                                hop_budget_remaining=desktop_budget,
                                frame_statuses=frame_statuses,
                                max_branch_depth=max_depth,
                            )
                        if hop1.modal_opened and hop1.back_check is None:
                            hop1.back_check = _run_back_continuity_check(
                                active_p,
                                parent_url=hop1.from_url,
                                modal_opened=True,
                                shots_dir=shots_dir,
                                hop_id=hop1.hop_id,
                                frame_statuses=frame_statuses,
                            )
                        if hop1.opened_new_tab and active_p != d_page:
                            try:
                                active_p.close()
                            except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
                                logger.debug('ignored: %s', exc)
                        journeys.append(j)

                    # Also sweep any configured secondary entry routes not yet visited (e.g. /sandbox, /underwrite, /wire, /tools, /pricing)
                    for sec_url in entry_urls[1:]:
                        if desktop_budget[0] <= 0:
                            break
                        if _strip_host_prefix(sec_url) in routes_visited:
                            continue
                        try:
                            s_resp = d_page.goto(sec_url, wait_until="domcontentloaded", timeout=12000)
                            _wait_for_settle(d_page, timeout_ms=3000)
                            if s_resp and s_resp.status >= 400:
                                continue
                            _record_route(d_page.url)
                            st = _capture_page_state(d_page, frame_statuses)
                            _scan_brand_firewall(d_page.url, st.get("body_excerpt", ""))
                            rtpl = _normalize_route_template(d_page.url)
                            if rtpl not in probed_route_templates:
                                probed_route_templates.add(rtpl)
                                sec_probes = _probe_interactive_widgets(
                                    d_page, config.site_url, shots_dir, probe_counter, frame_statuses
                                )
                                all_probes.extend(sec_probes)
                                for sp in sec_probes:
                                    probed_widget_actions.add((rtpl, sp.label.strip().lower()))
                            journey_counter[0] += 1
                            j = JourneyChain(
                                journey_id=f"j-{journey_counter[0]:02d}",
                                title=f"Direct Route {_strip_host_prefix(sec_url)}",
                                viewport="desktop",
                                entry_url=sec_url,
                            )
                            _drill_recursive(
                                ctx=d_ctx,
                                page=d_page,
                                journey=j,
                                depth=1,
                                trail=[_strip_host_prefix(sec_url)],
                                viewport_label="desktop",
                                hop_budget_remaining=desktop_budget,
                                frame_statuses=frame_statuses,
                                max_branch_depth=min(max_depth, 3),
                            )
                            if j.hops:
                                journeys.append(j)
                        except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
                            logger.debug('skipping after error: %s', exc)
                            continue
            finally:
                d_ctx.close()

            # --- MOBILE (390x844) KEY JOURNEY PASS ---
            if include_mobile and max_mobile_hops > 0:
                m_ctx = _configure_context(browser, {"width": 390, "height": 844}, is_mobile=True)
                m_page = m_ctx.new_page()
                m_frames: dict[str, int] = {}
                m_page.on(
                    "response",
                    lambda r: m_frames.__setitem__(r.url, r.status)
                    if r.request.resource_type == "document"
                    else None,
                )
                try:
                    m_resp = m_page.goto(primary_url, wait_until="domcontentloaded", timeout=12000)
                    _wait_for_settle(m_page, timeout_ms=2800)
                    m_shot = shots_dir / "entry-mobile-home.png"
                    m_page.screenshot(path=str(m_shot), full_page=False)
                    entry_screenshots.append({"label": "Mobile Entry (390px)", "src": str(m_shot)})

                    if not (m_resp and m_resp.status in (401, 403)):
                        m_controls = _extract_controls(m_page, config.site_url)
                        m_seen: dict[str, int] = {}
                        m_picks = _prioritize_controls(
                            m_controls,
                            depth=0,
                            seen_patterns_global=m_seen,
                            seen_nav_hrefs=set(),
                            max_pick=2,
                            checkout_probed=[True],
                        )
                        m_budget = [max_mobile_hops]
                        for m_idx, mp in enumerate(m_picks):
                            if m_budget[0] <= 0:
                                break
                            if m_idx > 0:
                                m_page.goto(primary_url, wait_until="domcontentloaded", timeout=10000)
                                _wait_for_settle(m_page, timeout_ms=2000)
                                m_fresh = _extract_controls(m_page, config.site_url)
                                mp_match = next(
                                    (f for f in m_fresh if f.label == mp.label and f.href == mp.href),
                                    None,
                                )
                                if mp_match is None:
                                    continue
                                mp = mp_match
                            journey_counter[0] += 1
                            mj = JourneyChain(
                                journey_id=f"j-{journey_counter[0]:02d}",
                                title=f"[Mobile] Home -> {mp.label}",
                                viewport="mobile",
                                entry_url=primary_url,
                            )
                            m_budget[0] -= 1
                            m_hop1, m_active, m_trans = _run_hop(
                                m_ctx, m_page, mj, mp, depth=1, trail=["Mobile Home"], viewport_label="mobile", frame_statuses=m_frames
                            )
                            if m_trans and m_budget[0] > 0:
                                _drill_recursive(
                                    ctx=m_ctx,
                                    page=m_active,
                                    journey=mj,
                                    depth=2,
                                    trail=m_hop1.trail,
                                    viewport_label="mobile",
                                    hop_budget_remaining=m_budget,
                                    frame_statuses=m_frames,
                                    max_branch_depth=3,
                                )
                            journeys.append(mj)
                finally:
                    m_ctx.close()
        finally:
            browser.close()

    # Cross-site sister-domain & firewall checks
    cross_checks, extra_fw = _check_cross_site_links(
        config.site_url,
        observed_external_links,
        ecosystem_domains=config.ecosystem_domains,
        private_domains=config.private_domains,
    )
    brand_firewall_flags.extend(extra_fw)

    all_hops = [h for j in journeys for h in j.hops]
    max_depth_seen = max((j.max_depth_reached for j in journeys), default=0)

    report = SiteJourneyReport(
        site_name=config.site_name,
        site_url=config.site_url,
        slug=slug,
        generated_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        auth_mode=auth.mode,
        duration_sec=round(time.monotonic() - t0, 2),
        routes_visited=routes_visited,
        total_hops=len(all_hops),
        max_depth_reached=max_depth_seen,
        entry_screenshots=entry_screenshots,
        journeys=journeys,
        interactive_probes=all_probes,
        cross_site_checks=cross_checks,
        brand_firewall_flags=brand_firewall_flags,
    )
    recompute_journey_scores(report)
    write_journey_packets(report, out_dir)
    return report


def recompute_journey_scores(report: SiteJourneyReport) -> None:
    """Recompute deterministic + Oracle severity counts and coherence scores."""
    blockers = 0
    confusing = 0
    polish = 0
    det_total = 0
    judged = 0
    top_issues: list[dict[str, Any]] = []

    for fw in report.brand_firewall_flags:
        det_total += 1
        if fw.severity == "BLOCKER":
            blockers += 1
        elif fw.severity == "CONFUSING":
            confusing += 1
        else:
            polish += 1
        top_issues.append(
            {
                "severity": fw.severity,
                "source": "deterministic",
                "bucket": "INFRA_OR_LATENCY" if fw.code == "ACCESS_BLOCKED" else "WRONG_DESTINATION",
                "trail": [report.site_name],
                "title": fw.title,
                "detail": fw.detail,
                "evidence": fw.evidence,
            }
        )

    for probe in report.interactive_probes:
        for fl in probe.flags:
            det_total += 1
            if fl.severity == "BLOCKER":
                blockers += 1
            elif fl.severity == "CONFUSING":
                confusing += 1
            else:
                polish += 1
            top_issues.append(
                {
                    "severity": fl.severity,
                    "source": "interactive_probe",
                    "bucket": "SANDBOX_ISSUE",
                    "trail": [probe.route, probe.label],
                    "title": fl.title,
                    "detail": fl.detail,
                    "evidence": fl.evidence,
                    "before_screenshot": probe.screenshot_before,
                    "after_screenshot": probe.screenshot_after,
                }
            )

    for cs in report.cross_site_checks:
        if not cs.passed:
            det_total += 1
            blockers += 1
            top_issues.append(
                {
                    "severity": "BLOCKER",
                    "source": "cross_site",
                    "bucket": "WRONG_DESTINATION",
                    "trail": [_strip_host_prefix(cs.source_url), cs.link_label],
                    "title": f"Broken link to sister site ({cs.target_url})",
                    "detail": cs.detail,
                    "evidence": cs.target_url,
                }
            )

    for j in report.journeys:
        chain_penalties = 0
        q_marks: list[str] = []
        for h in j.hops:
            hop_flagged_by_oracle = False
            if h.judge_verdict is not None:
                judged += 1
                v = h.judge_verdict
                if v.verdict != "MEETS_EXPECTATION" and v.severity != "OK":
                    hop_flagged_by_oracle = True
                    if v.severity == "BLOCKER":
                        blockers += 1
                        chain_penalties += 25
                    elif v.severity == "CONFUSING":
                        confusing += 1
                        chain_penalties += 12
                    else:
                        polish += 1
                        chain_penalties += 5
                    q_marks.append(f"{' -> '.join(h.trail)}: {v.plain_english_issue}")
                    top_issues.append(
                        {
                            "hop_id": h.hop_id,
                            "severity": v.severity,
                            "source": "sealed_oracle",
                            "verdict": v.verdict,
                            "bucket": v.root_cause_bucket,
                            "trail": h.trail,
                            "from_url": h.from_url,
                            "to_url": h.to_url,
                            "expected": h.sealed_expectation.expected_specific_info if h.sealed_expectation else v.expected_summary,
                            "actual": v.actual_summary,
                            "title": v.plain_english_issue,
                            "detail": v.why_question_mark,
                            "before_screenshot": h.before_screenshot,
                            "after_screenshot": h.after_screenshot,
                        }
                    )

            for fl in h.deterministic_flags:
                det_total += 1
                if not hop_flagged_by_oracle:
                    if fl.severity == "BLOCKER":
                        blockers += 1
                        chain_penalties += 22
                    elif fl.severity == "CONFUSING":
                        confusing += 1
                        chain_penalties += 10
                    else:
                        polish += 1
                        chain_penalties += 4
                top_issues.append(
                    {
                        "hop_id": h.hop_id,
                        "severity": fl.severity,
                        "source": "deterministic",
                        "bucket": (
                            "EMBED_OR_FRAME"
                            if "IFRAME" in fl.code
                            else (
                                "SANDBOX_ISSUE"
                                if "SANDBOX" in fl.code
                                else ("BACK_NAVIGATION" if "BACK" in fl.code else "BROKEN_INTERACTION")
                            )
                        ),
                        "trail": h.trail,
                        "from_url": h.from_url,
                        "to_url": h.to_url,
                        "title": fl.title,
                        "detail": fl.detail,
                        "evidence": fl.evidence,
                        "before_screenshot": h.before_screenshot,
                        "after_screenshot": h.after_screenshot,
                    }
                )
        j.chain_coherence_score = max(0, 100 - chain_penalties)
        j.chain_question_marks = q_marks

    sev_rank = {"BLOCKER": 0, "CONFUSING": 1, "POLISH": 2}
    top_issues.sort(key=lambda x: (sev_rank.get(x.get("severity", "POLISH"), 3), 0 if x.get("source") == "sealed_oracle" else 1))

    report.blockers_count = blockers
    report.confusing_count = confusing
    report.polish_count = polish
    report.deterministic_flags_count = det_total
    report.oracle_judged_count = judged
    report.coherence_score = max(0, 100 - blockers * 16 - confusing * 7 - polish * 2)
    report.top_issues = top_issues


def write_journey_packets(report: SiteJourneyReport, out_dir: Path) -> dict[str, Path]:
    """
    Persist full trace PLUS physically isolated Pass-A (Blind Predictor) and Pass-B (Reality) packets.
    Pass A literally contains ZERO destination URLs, ZERO after screenshots, and ZERO after text!
    """
    trace_path = out_dir / "journey_trace.json"
    trace_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")

    # PASS A: Strictly blind pre-click inputs (physically stripped of all destination data!)
    pass_a_hops: list[dict[str, Any]] = []
    pass_b_hops: list[dict[str, Any]] = []
    for j in report.journeys:
        for h in j.hops:
            pass_a_hops.append(
                {
                    "hop_id": h.hop_id,
                    "journey_id": j.journey_id,
                    "depth": h.depth,
                    "viewport": h.viewport,
                    "trail_before_click": h.trail[:-1],
                    "from_url": h.from_url,
                    "from_title": h.from_title,
                    "from_h1": h.from_h1,
                    "from_context_excerpt": h.from_context_excerpt[:650],
                    "before_screenshot": h.before_screenshot,
                    "clicked_control": {
                        "label": h.control.label,
                        "tag": h.control.tag,
                        "role": h.control.role,
                        "region": h.control.region,
                        "card_context": h.control.card_context,
                        "in_modal": h.control.in_modal,
                        "action_type": h.action_type,
                    },
                }
            )
            pass_b_hops.append(
                {
                    "hop_id": h.hop_id,
                    "journey_id": j.journey_id,
                    "depth": h.depth,
                    "viewport": h.viewport,
                    "trail": h.trail,
                    "from_url": h.from_url,
                    "clicked_label": h.control.label,
                    "clicked_card_context": h.control.card_context,
                    "to_url": h.to_url,
                    "http_status": h.http_status,
                    "latency_ms": h.latency_ms,
                    "url_changed": h.url_changed,
                    "opened_new_tab": h.opened_new_tab,
                    "modal_opened": h.modal_opened,
                    "modal_text_excerpt": h.modal_text_excerpt[:600],
                    "download_info": h.download_info,
                    "checkout_intercept": h.checkout_intercept,
                    "before_screenshot": h.before_screenshot,
                    "after_screenshot": h.after_screenshot,
                    "after_title": h.after_title,
                    "after_h1": h.after_h1,
                    "after_headings": h.after_headings[:8],
                    "after_body_excerpt": h.after_body_excerpt[:1600],
                    "after_item_counts": h.after_item_counts,
                    "after_frames": [f.model_dump() for f in h.after_frames],
                    "hop_console_errors": h.hop_console_errors[:4],
                    "hop_network_failures": h.hop_network_failures[:4],
                    "deterministic_flags": [f.model_dump() for f in h.deterministic_flags],
                    "back_check": h.back_check.model_dump() if h.back_check else None,
                }
            )

    pass_a_path = out_dir / "pass_a_blind_inputs.json"
    pass_b_path = out_dir / "pass_b_reality_inputs.json"
    pass_a_path.write_text(
        json.dumps(
            {
                "site_name": report.site_name,
                "site_url": report.site_url,
                "hops": pass_a_hops,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    pass_b_path.write_text(
        json.dumps(
            {
                "site_name": report.site_name,
                "site_url": report.site_url,
                "interactive_probes": [p.model_dump() for p in report.interactive_probes],
                "cross_site_checks": [c.model_dump() for c in report.cross_site_checks],
                "brand_firewall_flags": [f.model_dump() for f in report.brand_firewall_flags],
                "hops": pass_b_hops,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return {"trace": trace_path, "pass_a": pass_a_path, "pass_b": pass_b_path}


def merge_oracle_judgments(
    site_dir: Path,
    sealed_expectations: list[dict[str, Any]],
    verdicts: list[dict[str, Any]],
    executive_summary: str = "",
) -> SiteJourneyReport:
    """Attach sealed expectations & cold judge verdicts back onto journey_trace.json and rescore."""
    trace_path = site_dir / "journey_trace.json"
    report = SiteJourneyReport.model_validate_json(trace_path.read_text(encoding="utf-8"))

    exp_map = {str(e["hop_id"]): SealedExpectation.model_validate(e) for e in sealed_expectations if e.get("hop_id")}
    ver_map = {str(v["hop_id"]): JudgeVerdict.model_validate(v) for v in verdicts if v.get("hop_id")}

    for j in report.journeys:
        for h in j.hops:
            if h.hop_id in exp_map:
                h.sealed_expectation = exp_map[h.hop_id]
            if h.hop_id in ver_map:
                h.judge_verdict = ver_map[h.hop_id]

    if executive_summary:
        report.executive_summary = executive_summary

    recompute_journey_scores(report)
    trace_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    return report


def run_local_vlm_oracle(site_dir: Path) -> SiteJourneyReport:
    """
    Standalone $0 Local oMLX Two-Pass Sealed Expectation Oracle (runs via GPU Gatekeeper :8010
    so `uv run user-sim journey-oracle` works completely offline outside Antigravity workflows too!).
    """
    from usersim.llm import LocalLLMClient

    llm = LocalLLMClient()
    pass_a = json.loads((site_dir / "pass_a_blind_inputs.json").read_text(encoding="utf-8"))
    pass_b = json.loads((site_dir / "pass_b_reality_inputs.json").read_text(encoding="utf-8"))

    sealed_list: list[dict[str, Any]] = []
    verdict_list: list[dict[str, Any]] = []

    if not llm.is_available():
        return SiteJourneyReport.model_validate_json((site_dir / "journey_trace.json").read_text(encoding="utf-8"))

    # PASS A: Strictly Blind Predictor (ZERO destination visibility)
    for hop_a in pass_a.get("hops", []):
        sys_a = (
            "You are a sharp first-time user accustomed to established platforms (Stripe, Linear, Bloomberg, Zillow). "
            "You have NOT clicked yet and CANNOT see where this click leads. "
            "Seal a concrete pre-click expectation as JSON with keys: "
            "expected_destination, expected_specific_info, expected_next_drilldowns, would_raise_question_mark."
        )
        usr_a = json.dumps(
            {
                "site": pass_a["site_name"],
                "current_page_title": hop_a["from_title"],
                "current_h1": hop_a["from_h1"],
                "trail_so_far": hop_a["trail_before_click"],
                "clicked_control": hop_a["clicked_control"],
            },
            indent=2,
        )
        try:
            res_a = llm.complete_json(sys_a, usr_a)
            res_a["hop_id"] = hop_a["hop_id"]
            sealed_list.append(
                {
                    "hop_id": hop_a["hop_id"],
                    "expected_destination": str(res_a.get("expected_destination", ""))[:300],
                    "expected_specific_info": str(res_a.get("expected_specific_info", ""))[:360],
                    "expected_next_drilldowns": str(res_a.get("expected_next_drilldowns", ""))[:260],
                    "would_raise_question_mark": str(res_a.get("would_raise_question_mark", ""))[:300],
                }
            )
        except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
            logger.debug('skipping after error: %s', exc)
            continue

    sealed_by_id = {e["hop_id"]: e for e in sealed_list}

    # PASS B: Cold Post-Click Judge comparing sealed expectation vs reality
    for hop_b in pass_b.get("hops", []):
        exp = sealed_by_id.get(hop_b["hop_id"])
        if not exp:
            continue
        sys_b = (
            "You are a cold UX Expectation Judge comparing a SEALED pre-click expectation (written blind before clicking) "
            "against what ACTUALLY opened. NEVER rationalize away a wrong page, generic stub, missing specific data, "
            "broken sandbox/iframe, or illogical jump! "
            "Return JSON with keys: verdict (one of MEETS_EXPECTATION, QUESTION_MARK, ILLOGICAL_DESTINATION, "
            "MISSING_EXPECTED_INFO, SANDBOX_OR_INTERACTIVE_BROKEN, DEAD_END_OR_BROKEN), coherence_score (0-100), "
            "severity (OK, POLISH, CONFUSING, BLOCKER), root_cause_bucket (NONE, WRONG_DESTINATION, MISSING_INFO, "
            "SHALLOW_DRILLDOWN, SANDBOX_ISSUE, EMBED_OR_FRAME, BROKEN_INTERACTION, ILLOGICAL_FLOW, COPY_OR_JARGON, "
            "BACK_NAVIGATION, INFRA_OR_LATENCY), expected_summary, actual_summary, plain_english_issue, why_question_mark."
        )
        usr_b = json.dumps(
            {
                "sealed_pre_click_expectation": exp,
                "actual_post_click_reality": {
                    "trail": hop_b["trail"],
                    "from_url": hop_b["from_url"],
                    "to_url": hop_b["to_url"],
                    "http_status": hop_b["http_status"],
                    "modal_opened": hop_b["modal_opened"],
                    "modal_text_excerpt": hop_b["modal_text_excerpt"],
                    "after_title": hop_b["after_title"],
                    "after_h1": hop_b["after_h1"],
                    "after_headings": hop_b["after_headings"],
                    "after_body_excerpt": hop_b["after_body_excerpt"][:1100],
                    "after_item_counts": hop_b["after_item_counts"],
                    "after_frames": hop_b["after_frames"],
                    "download_info": hop_b["download_info"],
                    "checkout_intercept": hop_b["checkout_intercept"],
                    "deterministic_flags": hop_b["deterministic_flags"],
                    "back_check": hop_b["back_check"],
                },
            },
            indent=2,
        )
        try:
            res_b = llm.complete_json(sys_b, usr_b)
            res_b["hop_id"] = hop_b["hop_id"]
            verdict_list.append(res_b)
        except (PlaywrightError, OSError, ValueError, RuntimeError) as exc:
            logger.debug('skipping after error: %s', exc)
            continue

    (site_dir / "sealed_expectations.json").write_text(json.dumps(sealed_list, indent=2), encoding="utf-8")
    (site_dir / "oracle_verdicts.json").write_text(json.dumps(verdict_list, indent=2), encoding="utf-8")
    return merge_oracle_judgments(site_dir, sealed_list, verdict_list)


def content_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", errors="ignore")).hexdigest()[:12]
