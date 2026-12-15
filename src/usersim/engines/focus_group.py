from __future__ import annotations

from usersim.engines.visual_audit import PageSnapshot
from usersim.llm import LocalLLMClient
from usersim.models import (
    Finding,
    FocusDebateSummary,
    FocusGroupPersonaResult,
    IssueCategory,
    PersonaProfile,
    PriceSensitivity,
)

ALLOWED_CATEGORIES: set[str] = {
    "HIDDEN_PRICING",
    "JARGON_HEAVY",
    "UNCLEAR_VALUE_PROP",
    "MISSING_TRUST_PROOF",
    "NAVIGATION_CONFUSION",
    "OTHER",
}

DEFAULT_FOCUS_PERSONAS = [
    PersonaProfile(
        name="Impatient Quant Buyer",
        role="Data buyer evaluating paid feeds or tools in 30 seconds",
        traits="Hates fluff and enterprise jargon; immediately looks for clear dollar pricing, live data samples, and API/MCP clarity.",
    ),
    PersonaProfile(
        name="Skeptical First-Time Investor",
        role="Practical solo operator deciding whether to trust a new site",
        traits="Skeptical of vague claims; wants plain-English value, transparent pricing, and proof the product is real before clicking buy.",
    ),
    PersonaProfile(
        name="Non-Technical SMB Owner",
        role="Busy small-business founder with zero patience for buzzwords",
        traits="Bounces immediately if the hero headline doesn't explain what the product does and what it costs in plain English.",
    ),
]


def run_focus_group(
    snapshots: list[PageSnapshot],
    personas: list[PersonaProfile],
    llm: LocalLLMClient,
    rounds: int = 2,
) -> tuple[list[FocusGroupPersonaResult], FocusDebateSummary | None, list[Finding]]:
    """
    2-Round TinyTroupe-Inspired Multi-Page Focus Group (local oMLX, $0):
    - Round 1: Blind independent evaluation across multi-page context (homepage + pricing/product)
      using a fixed issue taxonomy + Van Westendorp price sensitivity estimate.
    - Round 2: Cross-persona debate & moderator synthesis - surfaces the single highest-impact
      conversion fix and realistic buyer price band.
    """
    usable = [s for s in snapshots if not s.blocked_reason]
    if not usable:
        return [], None, []

    primary_route = usable[0].route

    if not llm.is_available():
        return [], None, [
            Finding(
                id="FG-BLOCKED",
                engine="focus",
                category="BLOCKED_ACCESS",
                severity="INFO",
                verification="verified",
                title="Focus group engine skipped (local oMLX unavailable)",
                evidence=f"Could not reach {llm.config.base_url}/models",
                remedy="Start local oMLX (`ag-local status`) and re-run.",
                route=primary_route,
            )
        ]

    active_personas = personas or DEFAULT_FOCUS_PERSONAS
    results: list[FocusGroupPersonaResult] = []
    subjective_findings: list[Finding] = []
    fid = 1

    # Combine up to 2 key pages (e.g. / and /pricing or /underwrite) for richer buyer context
    page_blocks = []
    for snap in usable[:2]:
        page_blocks.append(
            f"=== PAGE {snap.route} ({snap.url}) ===\n"
            f"TITLE: {snap.title}\n"
            f"ABOVE-THE-FOLD:\n{snap.above_fold_text[:1300]}\n"
            f"BODY EXCERPT:\n{snap.body_text[:1700]}"
        )
    site_context = "\n\n".join(page_blocks)

    r1_system = (
        "You are simulating a real human buyer evaluating a website across its key pages. "
        "Be honest and concrete: if the site clearly explains its plain-English value, shows transparent "
        "dollar pricing, and provides real sample data/proof, give high scores (8-10) and return an EMPTY "
        "issues list. Only report genuine conversion blockers. "
        "Return ONLY a single valid JSON object:\n"
        '{"clarity_score":1-10,"trust_score":1-10,"would_buy":"yes"|"maybe"|"no",'
        '"top_objection":"short sentence or None",'
        '"price_sensitivity":{"too_cheap_usd":"$X/mo","bargain_usd":"$Y/mo","expensive_usd":"$Z/mo","too_expensive_usd":"$W/mo"},'
        '"issues":[{"category":"HIDDEN_PRICING"|"JARGON_HEAVY"|"UNCLEAR_VALUE_PROP"|'
        '"MISSING_TRUST_PROOF"|"NAVIGATION_CONFUSION"|"OTHER",'
        '"severity":"P1"|"P2","title":"short title","evidence":"exact quote or fact from page"}]}'
    )

    for persona in active_personas:
        r1_user = (
            f"YOUR PERSONA: {persona.name}\n"
            f"ROLE: {persona.role}\n"
            f"TRAITS: {persona.traits}\n\n"
            f"Evaluate this site blindly. Return ONLY JSON.\n\n{site_context}"
        )
        try:
            raw = llm.complete_json(r1_system, r1_user, max_tokens=1600, temperature=0.1)
        except (RuntimeError, ValueError, KeyError, TypeError) as exc:
            results.append(
                FocusGroupPersonaResult(
                    persona=persona.name,
                    clarity_score=5,
                    trust_score=5,
                    would_buy="maybe",
                    top_objection=f"LLM parse error: {str(exc)[:100]}",
                )
            )
            continue

        clarity = max(1, min(10, int(raw.get("clarity_score", 6))))
        trust = max(1, min(10, int(raw.get("trust_score", 6))))
        would_buy = str(raw.get("would_buy", "maybe")).lower()
        if would_buy not in ("yes", "maybe", "no"):
            would_buy = "maybe"
        top_obj = str(raw.get("top_objection", "None"))[:240]

        ps_raw = raw.get("price_sensitivity") if isinstance(raw.get("price_sensitivity"), dict) else None
        price_sens = (
            PriceSensitivity(
                too_cheap_usd=str(ps_raw.get("too_cheap_usd", ""))[:24],
                bargain_usd=str(ps_raw.get("bargain_usd", ""))[:24],
                expensive_usd=str(ps_raw.get("expensive_usd", ""))[:24],
                too_expensive_usd=str(ps_raw.get("too_expensive_usd", ""))[:24],
            )
            if ps_raw
            else None
        )

        raw_issues = raw.get("issues") if isinstance(raw.get("issues"), list) else []
        cats: list[IssueCategory] = []
        clean_raw_issues: list[dict[str, str]] = []
        seen_cats: set[str] = set()
        for item in raw_issues[:4]:
            if not isinstance(item, dict):
                continue
            cat = str(item.get("category", "OTHER")).upper()
            if cat not in ALLOWED_CATEGORIES:
                cat = "OTHER"
            if cat in seen_cats:
                continue
            seen_cats.add(cat)
            sev = str(item.get("severity", "P2")).upper()
            if sev not in ("P1", "P2"):
                sev = "P2"
            title = str(item.get("title", cat.replace("_", " ").title()))[:120]
            evidence = str(item.get("evidence", top_obj))[:220]
            cats.append(cat)  # type: ignore[arg-type]
            clean_raw_issues.append({"category": cat, "title": title, "evidence": evidence})
            subjective_findings.append(
                Finding(
                    id=f"FG-{fid:03d}",
                    engine="focus",
                    category=cat,  # type: ignore[arg-type]
                    severity=sev,  # type: ignore[arg-type]
                    verification="single",
                    agreed_personas=1,
                    title=title,
                    evidence=f"[{persona.name}] {evidence}",
                    remedy="Clarify copy, pricing, or proof directly above the fold.",
                    route=primary_route,
                )
            )
            fid += 1

        results.append(
            FocusGroupPersonaResult(
                persona=persona.name,
                clarity_score=clarity,
                trust_score=trust,
                would_buy=would_buy,  # type: ignore[arg-type]
                top_objection=top_obj,
                price_sensitivity=price_sens,
                issue_categories=cats,
                raw_issues=clean_raw_issues,
            )
        )

    # Round 2: TinyTroupe-style cross-persona debate & moderator synthesis
    debate_summary: FocusDebateSummary | None = None
    if rounds >= 2 and len(results) >= 2:
        transcript_lines = []
        for r in results:
            wtp = (
                f" | WTP bargain={r.price_sensitivity.bargain_usd}, expensive={r.price_sensitivity.expensive_usd}"
                if r.price_sensitivity
                else ""
            )
            transcript_lines.append(
                f"- {r.persona}: clarity={r.clarity_score}/10, trust={r.trust_score}/10, buy={r.would_buy}{wtp} | objection: {r.top_objection}"
            )
        r2_system = (
            "You are moderating Round 2 of a buyer focus group. Synthesize the personas' debate into "
            "concrete, plain-English founder action items. Return ONLY JSON: "
            '{"consensus_takeaway":"1-2 sentences","strongest_objection":"1 sentence",'
            '"recommended_price_band":"e.g. $49-$149/mo based on panel",'
            '"highest_impact_fix":"single #1 change that lifts conversion most",'
            '"rebuttals":{"Persona Name":"1-sentence Round 2 reaction to the other buyers"}}'
        )
        r2_user = "Round 1 blind buyer feedback:\n" + "\n".join(transcript_lines)
        try:
            r2 = llm.complete_json(r2_system, r2_user, max_tokens=1400, temperature=0.15)
            debate_summary = FocusDebateSummary(
                rounds=2,
                consensus_takeaway=str(r2.get("consensus_takeaway", ""))[:300],
                strongest_objection=str(r2.get("strongest_objection", ""))[:240],
                recommended_price_band=str(r2.get("recommended_price_band", ""))[:100],
                highest_impact_fix=str(r2.get("highest_impact_fix", ""))[:260],
            )
            rebuttals = r2.get("rebuttals") if isinstance(r2.get("rebuttals"), dict) else {}
            for res in results:
                if res.persona in rebuttals:
                    res.round2_rebuttal = str(rebuttals[res.persona])[:220]
        except (RuntimeError, ValueError, KeyError, TypeError):
            debate_summary = FocusDebateSummary(
                rounds=1,
                consensus_takeaway="Round 2 synthesis skipped due to local LLM parse timeout.",
            )

    return results, debate_summary, subjective_findings
