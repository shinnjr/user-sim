from __future__ import annotations

from pathlib import Path
from urllib.parse import urljoin, urlparse

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright

from usersim.browser_util import launch_chromium
from usersim.llm import LocalLLMClient
from usersim.models import (
    Finding,
    PersonaProfile,
    PersonaSessionResult,
    PersonaStep,
    ScreenshotRef,
)

DEFAULT_BROWSER_PERSONAS = [
    PersonaProfile(
        name="Impatient Clicker",
        role="First-time visitor trying to buy or launch immediately",
        traits="Scans for primary CTA, pricing, or checkout; fills required inputs if asked; frustration spikes fast on dead clicks or confusing detours.",
        goal="Navigate to the primary action/pricing/checkout flow, interact with the page, and verify it actually works.",
        patience_steps=5,
        viewport="desktop",
        sample_inputs={"email": "buyer@example.com", "search": "Texas", "query": "Texas"},
    ),
    PersonaProfile(
        name="Mobile On-The-Go Visitor",
        role="Busy founder browsing on a 390px iPhone screen",
        traits="Scrolls fast on mobile, taps navigation and main product routes, abandons if mobile layout or taps break.",
        goal="Scroll the landing page on mobile and navigate into a key product/store/underwrite page.",
        patience_steps=4,
        viewport="mobile",
    ),
]

PAYMENT_DOMAINS = ("checkout.stripe.com", "buy.stripe.com", "billing.stripe.com")


def _snapshot_interactive(page: Page) -> list[dict[str, str]]:
    """Assign temporary integer indices to visible interactive controls (links, buttons, inputs)."""
    return page.evaluate(
        """() => {
            document.querySelectorAll('[data-usersim-idx]').forEach(el => el.removeAttribute('data-usersim-idx'));
            const items = [];
            let idx = 1;
            const els = document.querySelectorAll(
                'a[href], button, [role="button"], input:not([type="hidden"]), select, textarea'
            );
            for (const el of els) {
                const r = el.getBoundingClientRect();
                const style = window.getComputedStyle(el);
                if (r.width < 4 || r.height < 4 || style.visibility === 'hidden' || style.display === 'none') continue;
                const tag = el.tagName.toLowerCase();
                const label = (
                    el.innerText
                    || el.getAttribute('aria-label')
                    || el.getAttribute('placeholder')
                    || el.getAttribute('name')
                    || el.getAttribute('value')
                    || el.getAttribute('id')
                    || ''
                ).trim().replace(/\\s+/g, ' ').slice(0, 60);
                if (!label) continue;
                el.setAttribute('data-usersim-idx', String(idx));
                items.push({
                    id: String(idx),
                    tag,
                    input_type: el.getAttribute('type') || '',
                    label,
                    href: el.getAttribute('href') || '',
                    val: (el.value || '').slice(0, 30),
                });
                idx += 1;
                if (idx > 28) break;
            }
            return items;
        }"""
    )


def _is_self_nav_link(el: dict[str, str], current_path: str) -> bool:
    if el["tag"] != "a":
        return False
    href = (el.get("href") or "").strip()
    if not href or href == "#":
        return True
    norm_cur = current_path.rstrip("/") or "/"
    norm_href = urlparse(href).path.rstrip("/") or "/" if "://" in href else (href.split("?")[0].split("#")[0].rstrip("/") or "/")
    return norm_href == norm_cur and "?" not in href and "#" not in href


def _choose_deterministic_action(
    elements: list[dict[str, str]],
    persona: PersonaProfile,
    filled_ids: set[str],
    clicked_labels: set[str],
    current_path: str = "/",
) -> tuple[str, int | None, str, str]:
    """Deterministic multi-step fallback: fill unfilled inputs first, then click highest-intent CTA."""
    for el in elements:
        if el["tag"] in ("input", "textarea") and el["id"] not in filled_ids and not el["val"]:
            t = el["input_type"].lower()
            val = persona.sample_inputs.get("email", "buyer@example.com") if t == "email" else (
                persona.sample_inputs.get("search", "demo")
            )
            return "fill", int(el["id"]), val, "Filling required input field before submitting CTA."

    keywords = (
        ("buy", "step 2", "checkout", "start", "subscribe", "pricing", "pass", "underwrite", "get")
        if "clicker" in persona.name.lower() or "buy" in persona.goal.lower()
        else (
            "stores", "live", "underwrite", "house", "mcp", "pricing", "docs", "services",
            "govcon", "goose", "markets", "sure-bets", "workshop", "kits", "workspaces", "feed",
        )
    )
    for kw in keywords:
        for el in elements:
            if el["tag"] in ("input", "textarea", "select") or _is_self_nav_link(el, current_path):
                continue
            hay = f"{el['label']} {el['href']}".lower()
            if kw in hay and el["label"] not in clicked_labels:
                return "click", int(el["id"]), "", f"Clicking '{el['label']}' toward goal."
    for el in elements:
        if (
            el["tag"] not in ("input", "textarea", "select")
            and not _is_self_nav_link(el, current_path)
            and el["label"] not in clicked_labels
        ):
            return "click", int(el["id"]), "", f"Trying '{el['label']}'."
    return "scroll", None, "", "Scrolling down to discover more controls."


def run_persona_browser_sessions(
    base_url: str,
    route: str,
    personas: list[PersonaProfile],
    llm: LocalLLMClient | None,
    out_dir: Path,
    storage_state_path: str | None = None,
) -> tuple[list[PersonaSessionResult], list[Finding], list[ScreenshotRef]]:
    """
    True Multi-Step Cognitive UX Persona Engine (UXAgent / Browser-Use / SpecterQA style):
    - Multi-page journeys (does NOT quit after the first link click; continues until goal is achieved,
      Stripe boundary is reached, or patience/frustration exhausts)
    - Supports `click`, `fill`, `scroll`, `back`, `done`, `abandon`
    - Tracks inner monologue, frustration meter (0-100), and per-step filmstrip screenshots
    - Runs on Desktop (1440x900) and Mobile (390x844) viewports
    - Supports authenticated `storage_state.json` for private sites
    """
    shots_dir = out_dir / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)

    active_personas = personas or DEFAULT_BROWSER_PERSONAS
    llm_ok = llm.is_available() if llm is not None else False
    target_url = urljoin(base_url.rstrip("/") + "/", route.lstrip("/"))

    sessions: list[PersonaSessionResult] = []
    findings: list[Finding] = []
    screenshots: list[ScreenshotRef] = []
    fid = 1

    extra_ctx: dict[str, object] = {}
    if storage_state_path and Path(storage_state_path).exists():
        extra_ctx["storage_state"] = storage_state_path

    with sync_playwright() as pw:
        browser = launch_chromium(pw, headless=True)
        try:
            for p_idx, persona in enumerate(active_personas, start=1):
                is_mob = persona.viewport == "mobile"
                vp = {"width": 390, "height": 844} if is_mob else {"width": 1440, "height": 900}
                ctx = browser.new_context(
                    viewport=vp,
                    is_mobile=is_mob,
                    has_touch=is_mob,
                    **extra_ctx,
                )
                page = ctx.new_page()
                step_log: list[str] = []
                filmstrip: list[PersonaStep] = []
                pages_visited: list[str] = []
                filled_ids: set[str] = set()
                clicked_labels: set[str] = set()
                dead_clicks = 0
                frustration = 10
                peak_frustration = 10
                outcome = "abandoned"
                notes = ""
                last_shot_rel: str | None = None

                try:
                    resp = page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_timeout(900)
                    status = resp.status if resp else 0
                    title = page.title()
                    pages_visited.append(page.url)

                    if status in (401, 403) or "just a moment" in title.lower():
                        sessions.append(
                            PersonaSessionResult(
                                persona=persona.name,
                                viewport=persona.viewport,
                                task=persona.goal,
                                outcome="blocked",
                                steps=0,
                                dead_clicks=0,
                                peak_frustration=0,
                                pages_visited=pages_visited,
                                notes=f"Blocked by auth/WAF (HTTP {status}, title={title!r})",
                            )
                        )
                        ctx.close()
                        continue

                    for step in range(1, persona.patience_steps + 1):
                        cur_url = page.url
                        if cur_url not in pages_visited:
                            pages_visited.append(cur_url)

                        if any(dom in cur_url for dom in PAYMENT_DOMAINS):
                            outcome = "completed_safe_stop"
                            notes = f"Reached Stripe payment boundary safely ({cur_url[:70]}) after {len(pages_visited)} page(s)."
                            break

                        elements = _snapshot_interactive(page)
                        page_excerpt = page.evaluate(
                            "() => (document.body ? document.body.innerText : '').trim().slice(0, 700)"
                        )
                        if not elements:
                            outcome = "abandoned"
                            notes = "No visible interactive controls found on page."
                            break

                        action = "click"
                        chosen_id: int | None = None
                        fill_value = ""
                        monologue = ""

                        if llm_ok:
                            elem_lines = "\n".join(
                                f"[{e['id']}] <{e['tag']}{' ' + e['input_type'] if e['input_type'] else ''}> \"{e['label']}\""
                                + (f" -> {e['href']}" if e["href"] else "")
                                + (f" (val={e['val']!r})" if e["val"] else "")
                                for e in elements
                            )
                            sys_p = (
                                "You are a real human testing a website step-by-step. "
                                "Continue across pages until the goal is genuinely complete (e.g., reaching checkout, "
                                "seeing concrete product/pricing info, or confirming a button is broken). "
                                "If a page has an empty input field needed for the flow, use action='fill' first. "
                                "Return ONLY JSON: "
                                '{"action":"click"|"fill"|"scroll"|"back"|"done"|"abandon",'
                                '"element_id":1,"value":"text if fill","monologue":"1-sentence human thought",'
                                '"frustration":0-100}'
                            )
                            usr_p = (
                                f"Persona: {persona.name} ({persona.viewport}) - {persona.traits}\n"
                                f"Goal: {persona.goal}\n"
                                f"Step {step}/{persona.patience_steps} | URL: {cur_url} | Pages visited: {len(pages_visited)}\n"
                                f"Recent history: {step_log[-4:]}\n"
                                f"Page text snippet: {page_excerpt}\n"
                                f"Interactive elements:\n{elem_lines}"
                            )
                            try:
                                dec = llm.complete_json(sys_p, usr_p, max_tokens=1100, temperature=0.1)
                                action = str(dec.get("action", "click")).lower()
                                monologue = str(dec.get("monologue", ""))[:160]
                                fill_value = str(dec.get("value", ""))[:80]
                                if dec.get("frustration") is not None:
                                    frustration = max(0, min(100, int(dec["frustration"])))
                                if dec.get("element_id") is not None:
                                    chosen_id = int(dec["element_id"])
                            except (RuntimeError, ValueError, KeyError, TypeError):
                                action, chosen_id, fill_value, monologue = _choose_deterministic_action(
                                    elements, persona, filled_ids, clicked_labels, urlparse(cur_url).path
                                )
                        else:
                            action, chosen_id, fill_value, monologue = _choose_deterministic_action(
                                elements, persona, filled_ids, clicked_labels, urlparse(cur_url).path
                            )

                        peak_frustration = max(peak_frustration, frustration)

                        # Never mark done on step 1 before interacting unless there's truly nothing to click
                        if action == "done" and step == 1:
                            action, chosen_id, fill_value, monologue = _choose_deterministic_action(
                                elements, persona, filled_ids, clicked_labels, urlparse(cur_url).path
                            )

                        if action == "done":
                            outcome = "completed"
                            notes = monologue or f"Goal achieved across {len(pages_visited)} page(s)."
                            shot_name = f"p{p_idx}_step{step}.png"
                            page.screenshot(path=str(shots_dir / shot_name), full_page=False)
                            last_shot_rel = f"screenshots/{shot_name}"
                            filmstrip.append(
                                PersonaStep(
                                    step=step,
                                    url=cur_url,
                                    action="done",
                                    monologue=monologue,
                                    frustration=frustration,
                                    result="Goal completed",
                                    screenshot_path=last_shot_rel,
                                )
                            )
                            break

                        if action == "abandon":
                            outcome = "abandoned"
                            notes = monologue or "Persona abandoned due to friction."
                            break

                        if action == "scroll":
                            page.evaluate("() => window.scrollBy(0, Math.round(window.innerHeight * 0.75))")
                            page.wait_for_timeout(500)
                            shot_name = f"p{p_idx}_step{step}.png"
                            page.screenshot(path=str(shots_dir / shot_name), full_page=False)
                            last_shot_rel = f"screenshots/{shot_name}"
                            step_log.append(f"Step {step}: scrolled down on {cur_url}")
                            filmstrip.append(
                                PersonaStep(
                                    step=step,
                                    url=cur_url,
                                    action="scroll",
                                    monologue=monologue or "Scrolling to inspect below-the-fold content.",
                                    frustration=frustration,
                                    result="Scrolled 75% viewport",
                                    screenshot_path=last_shot_rel,
                                )
                            )
                            continue

                        if action == "back":
                            try:
                                page.go_back(wait_until="domcontentloaded", timeout=10000)
                                page.wait_for_timeout(600)
                            except PlaywrightError:
                                pass
                            step_log.append(f"Step {step}: navigated back to {page.url}")
                            filmstrip.append(
                                PersonaStep(
                                    step=step,
                                    url=page.url,
                                    action="back",
                                    monologue=monologue,
                                    frustration=frustration,
                                    result=f"Back -> {page.url}",
                                )
                            )
                            continue

                        valid_ids = {int(e["id"]) for e in elements}
                        if chosen_id not in valid_ids:
                            action, chosen_id, fill_value, monologue = _choose_deterministic_action(
                                elements, persona, filled_ids, clicked_labels, urlparse(cur_url).path
                            )
                        if chosen_id is None:
                            outcome = "abandoned"
                            notes = "No actionable target left."
                            break

                        chosen_meta = next(e for e in elements if int(e["id"]) == chosen_id)
                        loc = page.locator(f'[data-usersim-idx="{chosen_id}"]').first

                        if action == "fill" or chosen_meta["tag"] in ("input", "textarea"):
                            val = fill_value or persona.sample_inputs.get("email", "buyer@example.com")
                            try:
                                loc.fill(val, timeout=5000)
                                filled_ids.add(chosen_meta["id"])
                                step_log.append(f"Step {step}: filled '{chosen_meta['label']}' with '{val}'")
                                shot_name = f"p{p_idx}_step{step}.png"
                                page.screenshot(path=str(shots_dir / shot_name), full_page=False)
                                last_shot_rel = f"screenshots/{shot_name}"
                                filmstrip.append(
                                    PersonaStep(
                                        step=step,
                                        url=cur_url,
                                        action="fill",
                                        target_label=chosen_meta["label"],
                                        monologue=monologue,
                                        frustration=frustration,
                                        result=f"Entered '{val}'",
                                        screenshot_path=last_shot_rel,
                                    )
                                )
                            except PlaywrightError as fill_err:
                                frustration = min(100, frustration + 25)
                                peak_frustration = max(peak_frustration, frustration)
                                step_log.append(f"Step {step}: fill failed ({str(fill_err)[:60]})")
                            continue

                        # Execute click and observe both same-tab and new-tab effects
                        before_url = page.url
                        before_dom_sig = page.evaluate(
                            "() => `${document.body ? document.body.innerText.length : 0}:${document.querySelectorAll('[role=dialog],dialog,.modal').length}`"
                        )
                        before_pages = len(ctx.pages)

                        try:
                            loc.click(timeout=6000)
                            clicked_labels.add(chosen_meta["label"])
                        except PlaywrightError as click_err:
                            dead_clicks += 1
                            frustration = min(100, frustration + 30)
                            peak_frustration = max(peak_frustration, frustration)
                            step_log.append(f"Step {step}: click [{chosen_id}] failed ({str(click_err)[:60]})")
                            continue

                        page.wait_for_timeout(1100)

                        # New tab opened?
                        if len(ctx.pages) > before_pages:
                            new_page = ctx.pages[-1]
                            try:
                                new_page.wait_for_load_state("domcontentloaded", timeout=8000)
                            except PlaywrightError:
                                pass
                            page = new_page
                            new_url = page.url
                            if new_url not in pages_visited:
                                pages_visited.append(new_url)
                            shot_name = f"p{p_idx}_step{step}.png"
                            page.screenshot(path=str(shots_dir / shot_name), full_page=False)
                            last_shot_rel = f"screenshots/{shot_name}"
                            step_log.append(f"Step {step}: clicked '{chosen_meta['label']}' -> new tab {new_url[:70]}")
                            filmstrip.append(
                                PersonaStep(
                                    step=step,
                                    url=new_url,
                                    action="click",
                                    target_label=chosen_meta["label"],
                                    monologue=monologue,
                                    frustration=frustration,
                                    result=f"Opened new tab {new_url[:60]}",
                                    screenshot_path=last_shot_rel,
                                )
                            )
                            if any(dom in new_url for dom in PAYMENT_DOMAINS):
                                outcome = "completed_safe_stop"
                                notes = f"Reached Stripe Checkout via new tab after clicking '{chosen_meta['label']}'."
                                break
                            continue

                        after_url = page.url
                        after_dom_sig = page.evaluate(
                            "() => `${document.body ? document.body.innerText.length : 0}:${document.querySelectorAll('[role=dialog],dialog,.modal').length}`"
                        )

                        shot_name = f"p{p_idx}_step{step}.png"
                        page.screenshot(path=str(shots_dir / shot_name), full_page=False)
                        last_shot_rel = f"screenshots/{shot_name}"

                        if any(dom in after_url for dom in PAYMENT_DOMAINS):
                            outcome = "completed_safe_stop"
                            notes = f"Reached Stripe Checkout safely on step {step} after clicking '{chosen_meta['label']}'."
                            filmstrip.append(
                                PersonaStep(
                                    step=step,
                                    url=after_url,
                                    action="click",
                                    target_label=chosen_meta["label"],
                                    monologue=monologue,
                                    frustration=frustration,
                                    result="Safe-stop at Stripe Checkout",
                                    screenshot_path=last_shot_rel,
                                )
                            )
                            break

                        b_len, b_dlg = [int(x) for x in before_dom_sig.split(":")]
                        a_len, a_dlg = [int(x) for x in after_dom_sig.split(":")]

                        if after_url == before_url and abs(a_len - b_len) < 15 and a_dlg == b_dlg:
                            dead_clicks += 1
                            frustration = min(100, frustration + 35)
                            peak_frustration = max(peak_frustration, frustration)
                            step_log.append(
                                f"Step {step}: DEAD CLICK on '{chosen_meta['label']}' (no URL/DOM/modal change)"
                            )
                            filmstrip.append(
                                PersonaStep(
                                    step=step,
                                    url=before_url,
                                    action="click",
                                    target_label=chosen_meta["label"],
                                    monologue=monologue or "Clicked button and nothing happened!",
                                    frustration=frustration,
                                    result="DEAD CLICK (no response)",
                                    screenshot_path=last_shot_rel,
                                )
                            )
                            screenshots.append(
                                ScreenshotRef(
                                    label=f"Dead click by {persona.name}: '{chosen_meta['label']}'",
                                    src=last_shot_rel,
                                )
                            )
                            findings.append(
                                Finding(
                                    id=f"P-{fid:03d}",
                                    engine="persona",
                                    category="DEAD_CTA",
                                    severity="P0",
                                    verification="verified",
                                    agreed_personas=1,
                                    title=f"Dead CTA button '{chosen_meta['label']}' produced zero response",
                                    evidence=f"[{persona.name} ({persona.viewport})] Clicked <{chosen_meta['tag']}> '{chosen_meta['label']}' on {before_url}; URL, DOM, and modals unchanged after 1100ms.",
                                    remedy="Wire a working click handler, drawer/modal trigger, or route navigation.",
                                    route=route,
                                    screenshot_path=last_shot_rel,
                                )
                            )
                            fid += 1
                            if dead_clicks >= 2 or frustration >= 85:
                                outcome = "abandoned"
                                notes = f"Abandoned after {dead_clicks} dead click(s) on '{chosen_meta['label']}' (frustration {frustration}/100)."
                                break
                        else:
                            if after_url not in pages_visited:
                                pages_visited.append(after_url)
                            frustration = max(0, frustration - 5)
                            step_log.append(f"Step {step}: clicked '{chosen_meta['label']}' -> {after_url[:70]}")
                            filmstrip.append(
                                PersonaStep(
                                    step=step,
                                    url=after_url,
                                    action="click",
                                    target_label=chosen_meta["label"],
                                    monologue=monologue,
                                    frustration=frustration,
                                    result=f"Navigated -> {after_url[:60]}" if after_url != before_url else "UI updated",
                                    screenshot_path=last_shot_rel,
                                )
                            )
                    else:
                        if len(pages_visited) >= 2 and dead_clicks == 0:
                            outcome = "completed"
                            notes = f"Explored {len(pages_visited)} pages cleanly with 0 dead clicks."
                        elif not notes:
                            notes = f"Exhausted patience ({persona.patience_steps} steps) across {len(pages_visited)} page(s)."
                except (PlaywrightError, RuntimeError, ValueError) as exc:
                    outcome = "error"
                    notes = str(exc)[:180]
                finally:
                    ctx.close()

                sessions.append(
                    PersonaSessionResult(
                        persona=persona.name,
                        viewport=persona.viewport,
                        task=persona.goal,
                        outcome=outcome,  # type: ignore[arg-type]
                        steps=len(filmstrip) or len(step_log),
                        dead_clicks=dead_clicks,
                        peak_frustration=peak_frustration,
                        pages_visited=pages_visited,
                        notes=notes,
                        step_log=step_log,
                        filmstrip=filmstrip,
                        screenshot_path=last_shot_rel,
                    )
                )
        finally:
            browser.close()

    # Deduplicate identical DEAD_CTA findings by unique persona name
    deduped: dict[str, Finding] = {}
    seen_personas: dict[str, set[str]] = {}
    for f in findings:
        key = f"{f.category}:{f.title}:{f.route}"
        p_name = f.evidence.split("]", 1)[0].lstrip("[") if f.evidence.startswith("[") else f.id
        if key in deduped:
            if p_name not in seen_personas[key]:
                seen_personas[key].add(p_name)
                deduped[key].agreed_personas = len(seen_personas[key])
                deduped[key].evidence += f" | {f.evidence}"
        else:
            seen_personas[key] = {p_name}
            f.agreed_personas = 1
            deduped[key] = f

    return sessions, list(deduped.values()), screenshots
