from __future__ import annotations

from collections import defaultdict

from usersim.models import Finding, ReportSummary

SEVERITY_ORDER = {"P0": 0, "P1": 1, "P2": 2, "INFO": 3}

CATEGORY_REMEDIES: dict[str, str] = {
    "HIDDEN_PRICING": "State transparent dollar pricing or a clear plan table above the fold before asking users to click checkout.",
    "JARGON_HEAVY": "Rewrite hero and value proposition in plain everyday English explaining the concrete buyer outcome in one sentence.",
    "UNCLEAR_VALUE_PROP": "Clarify who the product is for, what concrete problem it solves, and show a real sample/preview upfront.",
    "MISSING_TRUST_PROOF": "Add concrete live data samples, methodology proof, or verifiable metrics near the primary CTA.",
    "NAVIGATION_CONFUSION": "Expose primary destinations (Pricing, Docs/MCP, Live Preview) directly in top navigation and hero CTAs.",
    "DEAD_CTA": "Verify click handler and destination URL on the primary call-to-action button.",
}


def merge_and_filter_findings(
    deterministic_findings: list[Finding],
    subjective_findings: list[Finding],
    min_consensus: int = 2,
) -> tuple[list[Finding], int]:
    """
    Lever cross-model-review consensus gate:
    - All deterministic (`verification == 'verified'`) findings pass directly.
    - Subjective findings are grouped by `(engine, category, route)`.
      Only groups independently flagged by `>= min_consensus` blind personas survive;
      single-persona subjective complaints are dropped as noise and counted.
    """
    final: list[Finding] = list(deterministic_findings)
    dropped = 0

    buckets: dict[tuple[str, str, str], list[Finding]] = defaultdict(list)
    for item in subjective_findings:
        if item.verification == "verified":
            final.append(item)
            continue
        buckets[(item.engine, item.category, item.route)].append(item)

    idx = len(final) + 1
    for (engine, category, route), items in buckets.items():
        if len(items) < min_consensus:
            dropped += len(items)
            continue

        # Lower severity when personas disagree (Lever rule)
        best_sev = max(items, key=lambda f: SEVERITY_ORDER[f.severity]).severity
        if best_sev == "INFO":
            best_sev = "P2"
        evidence_lines = [f.evidence for f in items[:3]]
        remedy = CATEGORY_REMEDIES.get(category, items[0].remedy)
        final.append(
            Finding(
                id=f"C-{idx:03d}",
                engine=engine,  # type: ignore[arg-type]
                category=category,  # type: ignore[arg-type]
                severity=best_sev,
                verification="consensus",
                agreed_personas=len(items),
                title=f"{items[0].title} ({len(items)} blind personas agreed)",
                evidence=" | ".join(evidence_lines),
                remedy=remedy,
                route=route,
                screenshot_path=items[0].screenshot_path,
            )
        )
        idx += 1

    final.sort(key=lambda f: (SEVERITY_ORDER[f.severity], f.verification != "verified", f.id))
    return final, dropped


def score_report(findings: list[Finding], dropped_noise: int) -> tuple[int, str, ReportSummary]:
    p0 = sum(1 for f in findings if f.severity == "P0")
    p1 = sum(1 for f in findings if f.severity == "P1")
    p2 = sum(1 for f in findings if f.severity == "P2")
    verified = sum(1 for f in findings if f.verification == "verified")
    consensus = sum(1 for f in findings if f.verification == "consensus")

    score = max(0, 100 - (p0 * 28) - (p1 * 12) - (p2 * 4))
    if p0 > 0:
        verdict = "BLOCK_RELEASE"
    elif p1 > 0:
        verdict = "FIX_P1_BEFORE_ADS"
    else:
        verdict = "SHIP_READY"

    summary = ReportSummary(
        p0_count=p0,
        p1_count=p1,
        p2_count=p2,
        verified_count=verified,
        consensus_count=consensus,
        dropped_noise_count=dropped_noise,
    )
    return score, verdict, summary
