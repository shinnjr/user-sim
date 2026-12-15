from __future__ import annotations

import json
import shutil
from pathlib import Path

from usersim.models import SimulationReport

PROTOTYPE_DIR = Path(__file__).resolve().parents[3] / "prototype"


def render_report_bundle(report: SimulationReport, out_dir: Path) -> dict[str, Path]:
    """
    Write report.v2.json, report.md, and self-contained report.html (reusing the exact
    Replica prototype UI + opt-in Quadknob tuning script).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "report.v2.json"
    md_path = out_dir / "report.md"
    html_path = out_dir / "report.html"

    json_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")

    template = (PROTOTYPE_DIR / "index.html").read_text(encoding="utf-8")
    safe_json = json.dumps(report.model_dump()).replace("</script>", "<\\/script>")
    hydrated = template.replace(
        "window.__USERSIM_REPORT__ = window.__USERSIM_REPORT__ || null;",
        f"window.__USERSIM_REPORT__ = {safe_json};",
    )
    html_path.write_text(hydrated, encoding="utf-8")

    for qk_src in (
        PROTOTYPE_DIR / "quadknob.js",
        Path.home() / ".gemini/config/skills/quadknob/quadknob.js",
    ):
        if qk_src.exists():
            shutil.copy2(qk_src, out_dir / "quadknob.js")
            break

    lines = [
        f"# UserSim v2 Report - {report.site_name}",
        "",
        f"- **URL:** {report.site_url}",
        f"- **Routes Tested:** `{', '.join(report.discovered_routes or ['/'])}`",
        f"- **Verdict:** `{report.verdict}` (Ship Score: **{report.ship_score}/100**)",
        f"- **Engines:** `{', '.join(report.engines_run)}` · **Duration:** `{report.duration_sec:.1f}s` · **LLM API Cost:** `${report.cost_usd:.2f}` (`{report.llm_model}`)",
        f"- **Findings:** `{report.summary.p0_count}` P0 · `{report.summary.p1_count}` P1 · `{report.summary.p2_count}` P2 · `{report.summary.dropped_noise_count}` noise dropped",
    ]

    if report.diff_vs_previous:
        d = report.diff_vs_previous
        lines.extend(
            [
                "",
                f"## Diff vs. Baseline (`{d.baseline_run_id}`)",
                f"- Score delta: `{d.ship_score_delta:+d}` · P0 delta: `{d.p0_delta:+d}` · P1 delta: `{d.p1_delta:+d}` · Resolved: `{len(d.resolved_findings)}` · New regressions: `{len(d.new_regressions)}`",
            ]
        )

    lines.extend(["", "## Prioritized Findings", ""])
    if not report.findings:
        lines.append("_No verified or consensus findings - clean pass!_")
    else:
        for f in report.findings:
            consensus_tag = f" ({f.agreed_personas} personas)" if f.agreed_personas > 1 else ""
            lines.append(
                f"- **[{f.severity}] [{f.verification}{consensus_tag}] [{f.engine}]** {f.title} (`{f.route}`)\n"
                f"  - Evidence: `{f.evidence}`\n"
                f"  - Fix: {f.remedy}"
            )

    if report.web_vitals:
        lines.extend(["", "## Core Web Vitals", ""])
        for w in report.web_vitals:
            lines.append(
                f"- `{w.route}`: TTFB=`{w.ttfb_ms:.0f}ms`, LCP=`{w.lcp_ms:.0f}ms`, CLS=`{w.cls}`, Size=`{w.transfer_kb}KB`, Failed Reqs=`{w.failed_requests}`"
            )

    if report.api_checks:
        lines.extend(["", "## API / MCP Contract Probes", ""])
        for a in report.api_checks:
            lines.append(f"- `{a.label}` (`{a.path}`): `{'PASS' if a.passed else 'FAIL'}` - {a.detail}")

    if report.focus_debate and report.focus_debate.consensus_takeaway:
        d = report.focus_debate
        lines.extend(
            [
                "",
                "## 2-Round Focus Group Synthesis",
                f"- **Takeaway:** {d.consensus_takeaway}",
                f"- **#1 Conversion Fix:** {d.highest_impact_fix}",
                f"- **Panel Price Band:** {d.recommended_price_band}",
            ]
        )

    if report.focus_group:
        lines.extend(["", "## Focus Group Panel", ""])
        for p in report.focus_group:
            wtp = (
                f" · WTP `{p.price_sensitivity.bargain_usd}-{p.price_sensitivity.expensive_usd}`"
                if p.price_sensitivity
                else ""
            )
            lines.append(
                f"- **{p.persona}**: clarity={p.clarity_score}/10, trust={p.trust_score}/10, buy=`{p.would_buy}`{wtp} - {p.top_objection}"
            )

    if report.persona_sessions:
        lines.extend(["", "## Multi-Step Cognitive Persona Journeys", ""])
        for s in report.persona_sessions:
            lines.append(
                f"- **{s.persona} ({s.viewport})**: `{s.outcome}` · {s.steps} step(s) · {len(s.pages_visited)} page(s) · dead_clicks={s.dead_clicks} · peak_frustration={s.peak_frustration}/100 - {s.notes}"
            )

    if report.load_metrics:
        lm = report.load_metrics
        lines.extend(
            [
                "",
                "## Weighted Locust Load Swarm",
                "",
                f"- {lm.users} concurrent users for {lm.duration_sec}s -> `{lm.requests}` reqs, `{lm.failures}` failures (`{lm.fail_ratio * 100:.1f}%`), `{lm.rps}` RPS, `p50={lm.p50_ms}ms`, `p95={lm.p95_ms}ms`",
            ]
        )
        for rt in lm.per_route:
            lines.append(f"  - `{rt.route}`: {rt.requests} reqs, {rt.failures} fails, p50={rt.p50_ms}ms, p95={rt.p95_ms}ms")

    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"json": json_path, "md": md_path, "html": html_path}
