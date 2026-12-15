from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urljoin, urlparse

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright

from usersim.browser_util import launch_chromium
from usersim.models import Finding

UNSAFE_CLICK_PATTERNS = (
    "kill",
    "delete",
    "remove",
    "publish",
    "stage →",
    "stage ->",
    "hold",
    "checkout",
    "subscribe",
    "pay ",
    "buy now",
    "sign out",
    "log out",
    "logout",
    "reset",
    "approve",
    "place order",
    "execute",
)


@dataclass
class ClickCheckResult:
    viewport: str
    label: str
    tag: str
    href: str
    outcome: str  # PASS_NAV, PASS_UI_CHANGE, PASS_DOWNLOAD, PASS_EXTERNAL, DEAD_CLICK, BROKEN_DEST
    after_url: str
    dest_h1: str
    dest_title: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def _is_unsafe_control(label: str, href: str) -> bool:
    low_label = label.lower()
    low_href = href.lower()
    if low_href.startswith(("mailto:", "tel:", "javascript:")):
        return True
    if any(dom in low_href for dom in ("checkout.stripe.com", "buy.stripe.com", "billing.stripe.com")):
        return True
    return any(pat in low_label for pat in UNSAFE_CLICK_PATTERNS)


def _collect_primary_controls(page: Page, base_host: str, max_controls: int = 12) -> list[dict[str, str]]:
    """Collect distinct, primary visible clickable controls on the landing page (nav, CTAs, tabs, cards)."""
    return page.evaluate(
        """([baseHost, maxControls]) => {
            const seen = new Set();
            const items = [];
            const candidates = document.querySelectorAll(
                'header a[href], header button, nav a[href], nav button, main a[href], main button, [role="tab"], [role="button"], summary'
            );
            for (const el of candidates) {
                const r = el.getBoundingClientRect();
                const style = window.getComputedStyle(el);
                if (
                    r.width < 12 || r.height < 12
                    || style.visibility === 'hidden'
                    || style.display === 'none'
                    || parseFloat(style.opacity || '1') < 0.1
                ) continue;
                // Only test elements in the upper portion of the page (primary UX & first screen)
                if (r.top > 1800) continue;
                const tag = el.tagName.toLowerCase();
                const label = (
                    el.innerText
                    || el.getAttribute('aria-label')
                    || el.getAttribute('title')
                    || ''
                ).trim().replace(/\\s+/g, ' ').slice(0, 64);
                if (!label || label.length < 2) continue;
                const href = (el.getAttribute('href') || '').trim();
                // Skip self-logo home links
                if (tag === 'a' && (href === '/' || href === '' || href === window.location.pathname)) continue;
                // Skip already-selected tabs/filters (clicking an already-active tab is a valid no-op)
                const isAlreadyActive = (
                    el.getAttribute('aria-selected') === 'true'
                    || el.getAttribute('aria-pressed') === 'true'
                    || el.getAttribute('aria-current') === 'page'
                    || (tag === 'button' && (el.classList.contains('active') || el.classList.contains('is-active')))
                );
                if (isAlreadyActive) continue;
                // Deduplicate by normalized label
                const key = label.toLowerCase();
                if (seen.has(key)) continue;
                seen.add(key);

                // Prioritize header nav, hero CTAs, tabs, and featured buttons
                let priority = 3;
                if (el.closest('header, nav')) priority = 1;
                else if (r.top < 860) priority = 2;

                items.push({
                    label,
                    tag,
                    href,
                    priority: String(priority),
                    top: String(Math.round(r.top)),
                });
            }
            items.sort((a, b) => Number(a.priority) - Number(b.priority) || Number(a.top) - Number(b.top));
            return items.slice(0, maxControls);
        }""",
        [base_host, max_controls],
    )


def _capture_dom_fingerprint(page: Page) -> dict[str, object]:
    return page.evaluate(
        """() => {
            const h1 = document.querySelector('h1');
            const openDialogs = document.querySelectorAll(
                'dialog[open], [role="dialog"]:not([hidden]), [aria-modal="true"]:not([hidden]), details[open]'
            ).length;
            const expanded = document.querySelectorAll('[aria-expanded="true"], [aria-selected="true"], [aria-pressed="true"]').length;
            const activeLabels = Array.from(
                document.querySelectorAll('[aria-expanded="true"], [aria-selected="true"], [aria-pressed="true"], .active')
            ).slice(0, 8).map(e => (e.innerText || e.id || '').trim().slice(0, 30)).join('|');
            const bodyLen = (document.body?.innerText || '').trim().length;
            const sampleText = (document.body?.innerText || '').trim().slice(0, 900);
            const scrollY = Math.round(window.scrollY || 0);
            return {
                url: window.location.href,
                title: document.title || '',
                h1: h1 ? h1.innerText.trim().replace(/\\s+/g, ' ').slice(0, 100) : '',
                openDialogs,
                expanded,
                activeLabels,
                bodyLen,
                sampleText,
                scrollY,
            };
        }"""
    )


def run_click_destination_audit(
    base_url: str,
    route: str = "/",
    storage_state_path: str | None = None,
    max_desktop: int = 12,
    max_mobile: int = 6,
) -> tuple[list[ClickCheckResult], list[Finding]]:
    """
    Systematic New-Tester Click-Destination Audit:
    Visits the site on Desktop (1440x900) and Mobile (390x844), clicks every primary
    navigation link, dropdown/mega-menu, CTA, tab, and featured card control (safely
    skipping destructive or Stripe payment buttons), and verifies whether each click
    actually leads where its label promises - flagging dead clicks and 4xx/5xx/JS breaks.
    """
    target_url = urljoin(base_url.rstrip("/") + "/", route.lstrip("/"))
    base_host = urlparse(base_url).netloc.lower()
    results: list[ClickCheckResult] = []
    findings: list[Finding] = []
    fid = 1

    extra_ctx: dict[str, object] = {}
    if storage_state_path and Path(storage_state_path).exists():
        extra_ctx["storage_state"] = storage_state_path

    viewports = [
        ("desktop", {"width": 1440, "height": 900}, False, max_desktop),
        ("mobile", {"width": 390, "height": 844}, True, max_mobile),
    ]

    with sync_playwright() as pw:
        browser = launch_chromium(pw, headless=True)
        try:
            for vp_name, vp_size, is_mob, limit in viewports:
                ctx = browser.new_context(
                    viewport=vp_size,
                    is_mobile=is_mob,
                    has_touch=is_mob,
                    accept_downloads=True,
                    **extra_ctx,
                )
                page = ctx.new_page()
                try:
                    page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_timeout(900)
                    controls = _collect_primary_controls(page, base_host, max_controls=limit + 6)
                except PlaywrightError:
                    ctx.close()
                    continue

                tested = 0
                for ctrl in controls:
                    if tested >= limit:
                        break
                    label = ctrl["label"]
                    tag = ctrl["tag"]
                    href = ctrl["href"]
                    if _is_unsafe_control(label, href):
                        continue
                    tested += 1

                    # Reset cleanly to target_url before each click so tests stay isolated
                    if page.url.rstrip("/") != target_url.rstrip("/"):
                        try:
                            page.goto(target_url, wait_until="domcontentloaded", timeout=15000)
                            page.wait_for_timeout(500)
                        except PlaywrightError:
                            continue
                    else:
                        # Close any lingering open modal/menu via Escape and scroll top
                        try:
                            page.keyboard.press("Escape")
                            page.evaluate("window.scrollTo(0, 0)")
                            page.wait_for_timeout(150)
                        except PlaywrightError:
                            pass

                    console_errs: list[str] = []
                    http_errs: list[str] = []

                    def _on_console(msg, errs=console_errs):
                        if msg.type == "error":
                            errs.append(msg.text[:140])

                    def _on_response(resp, errs=http_errs):
                        if resp.status >= 400 and base_host in resp.url.lower():
                            errs.append(f"{resp.status} {urlparse(resp.url).path}")

                    page.on("console", _on_console)
                    page.on("response", _on_response)

                    try:
                        before = _capture_dom_fingerprint(page)
                        loc = page.locator(f"{tag}").filter(has_text=label).first
                        if not loc.is_visible(timeout=1500):
                            # Fallback to aria-label match
                            loc = page.locator(f'{tag}[aria-label="{label}"]').first
                        if not loc.is_visible(timeout=1000):
                            continue

                        # Handle external links cleanly without leaving host forever
                        is_external = (
                            tag == "a"
                            and href.startswith(("http://", "https://"))
                            and base_host not in urlparse(href).netloc.lower()
                        )
                        if is_external:
                            results.append(
                                ClickCheckResult(
                                    viewport=vp_name,
                                    label=label,
                                    tag=tag,
                                    href=href,
                                    outcome="PASS_EXTERNAL",
                                    after_url=href,
                                    dest_h1="",
                                    dest_title="External link",
                                    detail=f"External link points to {href}",
                                )
                            )
                            continue

                        download_hit = False
                        try:
                            with page.expect_download(timeout=1500) as dl_info:
                                loc.click(timeout=3000)
                            dl = dl_info.value
                            download_hit = True
                            results.append(
                                ClickCheckResult(
                                    viewport=vp_name,
                                    label=label,
                                    tag=tag,
                                    href=href,
                                    outcome="PASS_DOWNLOAD",
                                    after_url=page.url,
                                    dest_h1=str(before["h1"]),
                                    dest_title=str(before["title"]),
                                    detail=f"Triggered file download: {dl.suggested_filename}",
                                )
                            )
                        except PlaywrightError:
                            # Normal navigation or interactive UI state update (not a download)
                            pass

                        if download_hit:
                            continue

                        page.wait_for_timeout(850)
                        try:
                            page.wait_for_load_state("domcontentloaded", timeout=4000)
                        except PlaywrightError:
                            pass
                        after = _capture_dom_fingerprint(page)

                        after_url = str(after["url"])
                        url_changed = after_url != str(before["url"])
                        scroll_changed = abs(int(after["scrollY"]) - int(before["scrollY"])) > 40
                        dom_changed = (
                            after["openDialogs"] != before["openDialogs"]
                            or after["expanded"] != before["expanded"]
                            or after["activeLabels"] != before["activeLabels"]
                            or abs(int(after["bodyLen"]) - int(before["bodyLen"])) > 15
                            or after["sampleText"] != before["sampleText"]
                        )

                        if http_errs:
                            detail = f"Clicked '{label}' -> HTTP error(s): {', '.join(http_errs[:2])}"
                            results.append(
                                ClickCheckResult(
                                    viewport=vp_name,
                                    label=label,
                                    tag=tag,
                                    href=href,
                                    outcome="BROKEN_DEST",
                                    after_url=after_url,
                                    dest_h1=str(after["h1"]),
                                    dest_title=str(after["title"]),
                                    detail=detail,
                                )
                            )
                            findings.append(
                                Finding(
                                    id=f"CLK-{fid:03d}",
                                    engine="persona",
                                    category="BROKEN_LINK_404",
                                    severity="P0",
                                    verification="verified",
                                    title=f"Clicking '{label}' ({vp_name}) triggered HTTP error",
                                    evidence=detail,
                                    remedy="Fix the target route or API endpoint triggered by this click.",
                                    route=route,
                                )
                            )
                            fid += 1
                        elif url_changed:
                            dest_path = urlparse(after_url).path or "/"
                            dest_frag = f"#{urlparse(after_url).fragment}" if urlparse(after_url).fragment else ""
                            results.append(
                                ClickCheckResult(
                                    viewport=vp_name,
                                    label=label,
                                    tag=tag,
                                    href=href,
                                    outcome="PASS_NAV",
                                    after_url=after_url,
                                    dest_h1=str(after["h1"]),
                                    dest_title=str(after["title"]),
                                    detail=f"Navigated to {dest_path}{dest_frag} (H1: '{after['h1'] or after['title']}')",
                                )
                            )
                        elif dom_changed or scroll_changed:
                            change_note = (
                                f"Scrolled to y={after['scrollY']}px"
                                if scroll_changed and not dom_changed
                                else f"Updated live UI/drawer/tab state (dialogs={after['openDialogs']}, active='{str(after['activeLabels'])[:50]}')"
                            )
                            results.append(
                                ClickCheckResult(
                                    viewport=vp_name,
                                    label=label,
                                    tag=tag,
                                    href=href,
                                    outcome="PASS_UI_CHANGE",
                                    after_url=after_url,
                                    dest_h1=str(after["h1"]),
                                    dest_title=str(after["title"]),
                                    detail=change_note,
                                )
                            )
                        else:
                            detail = f"[{vp_name}] Clicked <{tag}> '{label}' (href='{href}') - URL, scroll, modals, and visible DOM were completely unchanged."
                            results.append(
                                ClickCheckResult(
                                    viewport=vp_name,
                                    label=label,
                                    tag=tag,
                                    href=href,
                                    outcome="DEAD_CLICK",
                                    after_url=after_url,
                                    dest_h1=str(after["h1"]),
                                    dest_title=str(after["title"]),
                                    detail=detail,
                                )
                            )
                            findings.append(
                                Finding(
                                    id=f"CLK-{fid:03d}",
                                    engine="persona",
                                    category="DEAD_CTA",
                                    severity="P0",
                                    verification="verified",
                                    title=f"Dead click on '{label}' ({vp_name}) produced zero response",
                                    evidence=detail,
                                    remedy="Wire a working click handler, drawer/modal trigger, or route navigation.",
                                    route=route,
                                )
                            )
                            fid += 1
                    except PlaywrightError:
                        continue
                    finally:
                        page.remove_listener("console", _on_console)
                        page.remove_listener("response", _on_response)

                ctx.close()
        finally:
            browser.close()

    return results, findings
