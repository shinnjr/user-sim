from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path

from usersim.consensus import merge_and_filter_findings, score_report
from usersim.engines.focus_group import ALLOWED_CATEGORIES, DEFAULT_FOCUS_PERSONAS
from usersim.engines.visual_audit import PageSnapshot
from usersim.history import HistoryStore, compute_diff
from usersim.models import (
    Finding,
    FleetReport,
    FleetSiteSummary,
    FocusDebateSummary,
    FocusGroupPersonaResult,
    IssueCategory,
    PriceSensitivity,
    SimulationReport,
    SiteConfig,
)
from usersim.report.fleet_render import render_fleet_bundle
from usersim.report.render import render_report_bundle


def write_agy_packet(
    config: SiteConfig,
    snapshots: list[PageSnapshot],
    out_dir: Path,
    click_checks: list[dict[str, str]] | None = None,
) -> Path:
    """
    Export compact page text + absolute PNG screenshot paths + live click-destination checks
    + persona definitions so Antigravity's native `run_workflow` agents can inspect every site
    with pixel vision and verify where clicks actually lead.
    """
    usable = [s for s in snapshots if not s.blocked_reason]
    pages_payload = []
    for s in usable[:2]:
        pages_payload.append(
            {
                "route": s.route,
                "url": s.url,
                "title": s.title,
                "above_fold_text": s.above_fold_text[:1800],
                "body_text": s.body_text[:2800],
                "desktop_screenshot": str(s.desktop_screenshot) if s.desktop_screenshot else None,
                "mobile_screenshot": str(s.mobile_screenshot) if s.mobile_screenshot else None,
            }
        )

    personas = config.focus_personas or DEFAULT_FOCUS_PERSONAS
    packet = {
        "site_name": config.site_name,
        "site_url": config.site_url,
        "out_dir": str(out_dir),
        "blocked": len(usable) == 0,
        "blocked_reason": snapshots[0].blocked_reason if snapshots and not usable else None,
        "pages": pages_payload,
        "click_checks": click_checks or [],
        "personas": [
            {"name": p.name, "role": p.role, "traits": p.traits}
            for p in personas
        ],
    }
    packet_path = out_dir / "agy_packet.json"
    packet_path.write_text(json.dumps(packet, indent=2), encoding="utf-8")
    return packet_path


def merge_agy_site_results(
    site_dir: Path,
    agy_results_path: Path,
    history_db: Path,
) -> SimulationReport:
    """
    Merge Antigravity native workflow outputs (blind persona focus-group evaluations,
    Round 2 moderator synthesis, and pixel-vision design critiques) back into the
    deterministic report.v2.json, run the Lever consensus filter, compute SQLite diff
    vs previous baseline, and re-render report.html + report.md.
    """
    base_report = SimulationReport.model_validate(
        json.loads((site_dir / "report.v2.json").read_text(encoding="utf-8"))
    )
    agy_data = json.loads(agy_results_path.read_text(encoding="utf-8"))

    det_findings = [
        f for f in base_report.findings if f.verification == "verified" and f.engine != "vision"
    ]
    subj_findings: list[Finding] = []
    focus_results: list[FocusGroupPersonaResult] = []
    fid = 1

    # 1. Process pixel-vision design critique findings (verified visually by Antigravity vision agent)
    v_idx = 1
    for item in agy_data.get("vision_issues") or []:
        if not isinstance(item, dict):
            continue
        sev = str(item.get("severity", "P2")).upper()
        if sev not in ("P1", "P2"):
            sev = "P2"
        route = str(item.get("route", "/"))
        vp = str(item.get("viewport", "Desktop/Mobile"))
        det_findings.append(
            Finding(
                id=f"VIS-{v_idx:03d}",
                engine="vision",
                category="VISUAL_DESIGN_CRITIQUE",
                severity=sev,  # type: ignore[arg-type]
                verification="verified",
                title=f"[Antigravity Vision · {vp}] {str(item.get('title', 'Visual polish issue'))[:110]}",
                evidence=str(item.get("evidence", ""))[:260],
                remedy=str(item.get("remedy", "Refine layout hierarchy, spacing, or contrast."))[:240],
                route=route,
                screenshot_path=item.get("screenshot_path"),
            )
        )
        v_idx += 1

    # 2. Process blind Antigravity buyer persona evaluations
    for raw in agy_data.get("personas") or []:
        if not isinstance(raw, dict):
            continue
        p_name = str(raw.get("persona", "Buyer"))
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

        cats: list[IssueCategory] = []
        clean_raw: list[dict[str, str]] = []
        seen_cats: set[str] = set()
        for issue in (raw.get("issues") or [])[:4]:
            if not isinstance(issue, dict):
                continue
            cat = str(issue.get("category", "OTHER")).upper()
            if cat not in ALLOWED_CATEGORIES:
                cat = "OTHER"
            if cat in seen_cats:
                continue
            seen_cats.add(cat)
            sev = str(issue.get("severity", "P2")).upper()
            if sev not in ("P1", "P2"):
                sev = "P2"
            title = str(issue.get("title", cat.replace("_", " ").title()))[:120]
            evidence = str(issue.get("evidence", top_obj))[:220]
            cats.append(cat)  # type: ignore[arg-type]
            clean_raw.append({"category": cat, "title": title, "evidence": evidence})
            subj_findings.append(
                Finding(
                    id=f"FG-{fid:03d}",
                    engine="focus",
                    category=cat,  # type: ignore[arg-type]
                    severity=sev,  # type: ignore[arg-type]
                    verification="single",
                    agreed_personas=1,
                    title=title,
                    evidence=f"[{p_name}] {evidence}",
                    remedy="Clarify copy, pricing, or proof directly above the fold.",
                    route="/",
                )
            )
            fid += 1

        focus_results.append(
            FocusGroupPersonaResult(
                persona=p_name,
                clarity_score=clarity,
                trust_score=trust,
                would_buy=would_buy,  # type: ignore[arg-type]
                top_objection=top_obj,
                price_sensitivity=price_sens,
                round2_rebuttal=str(raw.get("round2_rebuttal", ""))[:220],
                issue_categories=cats,
                raw_issues=clean_raw,
            )
        )

    # 3. Round 2 moderator synthesis
    deb_raw = agy_data.get("debate") if isinstance(agy_data.get("debate"), dict) else None
    debate = (
        FocusDebateSummary(
            rounds=2,
            consensus_takeaway=str(deb_raw.get("consensus_takeaway", ""))[:320],
            strongest_objection=str(deb_raw.get("strongest_objection", ""))[:240],
            recommended_price_band=str(deb_raw.get("recommended_price_band", ""))[:120],
            highest_impact_fix=str(deb_raw.get("highest_impact_fix", ""))[:260],
        )
        if deb_raw
        else None
    )
    if deb_raw and isinstance(deb_raw.get("rebuttals"), dict):
        for res in focus_results:
            if res.persona in deb_raw["rebuttals"]:
                res.round2_rebuttal = str(deb_raw["rebuttals"][res.persona])[:220]

    merged, dropped = merge_and_filter_findings(det_findings, subj_findings, min_consensus=2)
    score, verdict, summary = score_report(merged, dropped)

    run_id = (
        f"{site_dir.parent.name}-{site_dir.name}"
        if site_dir.parent.name.startswith(("fleet-", "agy-fleet-"))
        else base_report.run_id
    )
    engines = list(dict.fromkeys([*base_report.engines_run, "focus", "vision"]))
    updated = base_report.model_copy(
        update={
            "run_id": run_id,
            "ship_score": score,
            "verdict": verdict,
            "summary": summary,
            "findings": merged,
            "focus_group": focus_results,
            "focus_debate": debate,
            "engines_run": engines,
            "llm_model": agy_data.get("model_label", "Antigravity Native (Flash · Parallel Vision)"),
            "vision_model": "Antigravity Native Pixel Vision (read_file on PNG screenshots)",
            "cost_usd": 0.0,
            "duration_sec": round(
                base_report.duration_sec + float(agy_data.get("agy_duration_sec", 0.0)), 2
            ),
        }
    )

    store = HistoryStore(history_db)
    prev = store.get_latest_for_site(updated.site_url, exclude_run_id=updated.run_id)
    if prev is not None:
        updated.diff_vs_previous = compute_diff(prev, updated)
    store.save_run(updated)

    render_report_bundle(updated, site_dir)
    return updated


def rebuild_fleet_dashboard(fleet_dir: Path, total_duration_sec: float | None = None) -> FleetReport:
    """Rebuild fleet-report.html, fleet-report.md, and fleet.v2.json from all site subdirs."""
    t0 = time.monotonic()
    summaries: list[FleetSiteSummary] = []
    for site_json in sorted(fleet_dir.glob("*/report.v2.json")):
        rep = SimulationReport.model_validate(json.loads(site_json.read_text(encoding="utf-8")))
        slug = site_json.parent.name
        worst_lcp = max((w.lcp_ms for w in rep.web_vitals), default=None) if rep.web_vitals else None
        summaries.append(
            FleetSiteSummary(
                site_name=rep.site_name,
                site_url=rep.site_url,
                run_id=rep.run_id,
                ship_score=rep.ship_score,
                verdict=rep.verdict,
                p0_count=rep.summary.p0_count,
                p1_count=rep.summary.p1_count,
                p2_count=rep.summary.p2_count,
                p95_ms=rep.load_metrics.p95_ms if rep.load_metrics else None,
                lcp_ms=worst_lcp,
                score_delta=rep.diff_vs_previous.ship_score_delta if rep.diff_vs_previous else None,
                new_regressions=len(rep.diff_vs_previous.new_regressions) if rep.diff_vs_previous else 0,
                resolved_count=len(rep.diff_vs_previous.resolved_findings) if rep.diff_vs_previous else 0,
                report_rel_path=f"{slug}/report.html",
                duration_sec=rep.duration_sec,
                cost_usd=rep.cost_usd,
            )
        )

    fleet = FleetReport(
        fleet_run_id=fleet_dir.name,
        generated_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        total_sites=len(summaries),
        avg_ship_score=round(sum(s.ship_score for s in summaries) / max(1, len(summaries)), 1),
        total_cost_usd=round(sum(s.cost_usd for s in summaries), 2),
        total_duration_sec=round(
            total_duration_sec
            if total_duration_sec is not None
            else (sum(s.duration_sec for s in summaries) or (time.monotonic() - t0)),
            2,
        ),
        sites=summaries,
    )
    render_fleet_bundle(fleet, fleet_dir)
    return fleet
