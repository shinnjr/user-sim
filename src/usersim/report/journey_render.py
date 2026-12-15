from __future__ import annotations

import html
import os
from pathlib import Path

from usersim.journey_models import FleetJourneySummary, SiteJourneyReport


def _esc(s: object) -> str:
    return html.escape(str(s or ""))


def _rel_img(img_path: str | None, base_dir: Path) -> str:
    if not img_path:
        return ""
    p = Path(img_path)
    if not p.exists():
        return ""
    try:
        return os.path.relpath(p, base_dir)
    except ValueError:
        return str(p)


def _badge_color(sev: str) -> str:
    return {
        "BLOCKER": "#dc2626",
        "CONFUSING": "#d97706",
        "POLISH": "#2563eb",
        "OK": "#16a34a",
        "MEETS_EXPECTATION": "#16a34a",
    }.get(sev.upper(), "#475569")


def render_site_journey_html(report: SiteJourneyReport, out_dir: Path) -> Path:
    out_path = out_dir / "journey_report.html"
    score_col = "#16a34a" if report.coherence_score >= 90 else ("#d97706" if report.coherence_score >= 70 else "#dc2626")

    issue_cards: list[str] = []
    for idx, iss in enumerate(report.top_issues, 1):
        sev = str(iss.get("severity", "CONFUSING"))
        trail = " → ".join(iss.get("trail", []))
        b_img = _rel_img(iss.get("before_screenshot"), out_dir)
        a_img = _rel_img(iss.get("after_screenshot"), out_dir)
        imgs_html = ""
        if b_img or a_img:
            imgs_html = '<div class="shots">'
            if b_img:
                imgs_html += f'<figure><figcaption>Before Click (Highlighted Target)</figcaption><img src="{_esc(b_img)}" loading="lazy"></figure>'
            if a_img:
                imgs_html += f'<figure><figcaption>What Actually Opened</figcaption><img src="{_esc(a_img)}" loading="lazy"></figure>'
            imgs_html += "</div>"

        exp_html = (
            f'<p class="meta"><strong>Sealed Pre-Click Expectation:</strong> {_esc(iss["expected"])}</p>'
            if iss.get("expected")
            else ""
        )
        act_html = (
            f'<p class="meta"><strong>Actual Outcome:</strong> {_esc(iss["actual"])}</p>'
            if iss.get("actual")
            else ""
        )
        issue_cards.append(
            f"""
            <article class="card issue-card" data-sev="{_esc(sev)}">
              <div class="row-head">
                <span class="badge" style="background:{_badge_color(sev)}">{_esc(sev)}</span>
                <span class="chip">{_esc(iss.get('bucket', ''))}</span>
                <span class="trail">#{idx} · {_esc(trail)}</span>
              </div>
              <h3>{_esc(iss.get('title', ''))}</h3>
              {exp_html}
              {act_html}
              <p>{_esc(iss.get('detail', ''))}</p>
              {imgs_html}
            </article>
            """
        )

    probe_rows: list[str] = []
    for pr in report.interactive_probes:
        status_badge = '<span class="badge" style="background:#16a34a">PASS</span>' if pr.passed else '<span class="badge" style="background:#dc2626">ISSUE</span>'
        probe_rows.append(
            f"<tr><td>{_esc(pr.route)}</td><td>{_esc(pr.widget_type)}</td><td>{_esc(pr.label)}</td><td>{_esc(pr.action_taken)}</td><td>{status_badge}</td><td>{_esc(pr.detail)}</td></tr>"
        )

    journey_blocks: list[str] = []
    for j in report.journeys:
        hop_items: list[str] = []
        for h in j.hops:
            v = h.judge_verdict
            sev = v.severity if v else ("BLOCKER" if any(f.severity == "BLOCKER" for f in h.deterministic_flags) else ("CONFUSING" if h.deterministic_flags else "OK"))
            verdict_txt = v.verdict if v else ("FLAGGED" if h.deterministic_flags else "COLLECTED")
            b_rel = _rel_img(h.before_screenshot, out_dir)
            a_rel = _rel_img(h.after_screenshot, out_dir)
            exp_block = (
                f'<div class="oracle-box"><strong>Sealed Expectation (Blind):</strong> {_esc(h.sealed_expectation.expected_specific_info)}</div>'
                if h.sealed_expectation
                else ""
            )
            verdict_block = (
                f'<div class="verdict-box"><strong>Cold Judge:</strong> {_esc(v.plain_english_issue or v.actual_summary)}</div>'
                if v
                else ""
            )
            flags_block = ""
            if h.deterministic_flags:
                fl_li = "".join(f"<li><strong>{_esc(f.code)}:</strong> {_esc(f.title)} - {_esc(f.detail)}</li>" for f in h.deterministic_flags)
                flags_block = f'<ul class="flag-list">{fl_li}</ul>'
            back_block = (
                f'<p class="meta"><strong>Back/Close Check:</strong> {"PASS" if h.back_check.passed else "FAIL"} - {_esc(h.back_check.detail)}</p>'
                if h.back_check
                else ""
            )
            hop_items.append(
                f"""
                <div class="hop">
                  <div class="row-head">
                    <span class="badge" style="background:{_badge_color(sev)}">{_esc(verdict_txt)}</span>
                    <span class="chip">Depth {h.depth} · {_esc(h.viewport)}</span>
                    <span class="trail">{_esc(' → '.join(h.trail))}</span>
                    <span class="lat">{round(h.latency_ms)}ms</span>
                  </div>
                  <p class="meta"><strong>From:</strong> {_esc(h.from_url)} → <strong>To:</strong> {_esc(h.to_url)} (HTTP {_esc(h.http_status or 'SPA/UI')})</p>
                  {exp_block}
                  {verdict_block}
                  {flags_block}
                  {back_block}
                  <div class="shots">
                    {f'<figure><figcaption>Before ({_esc(h.control.label)})</figcaption><img src="{_esc(b_rel)}" loading="lazy"></figure>' if b_rel else ''}
                    {f'<figure><figcaption>After</figcaption><img src="{_esc(a_rel)}" loading="lazy"></figure>' if a_rel else ''}
                  </div>
                </div>
                """
            )
        journey_blocks.append(
            f"""
            <details class="journey-group" {'open' if j.chain_coherence_score < 90 else ''}>
              <summary><strong>{_esc(j.title)}</strong> · {len(j.hops)} hops · Max depth {j.max_depth_reached} · Chain Coherence {j.chain_coherence_score}/100</summary>
              {''.join(hop_items)}
            </details>
            """
        )

    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Journey Oracle - {_esc(report.site_name)}</title>
<style>
  :root {{ --bg:#f8fafc; --ink:#0f172a; --muted:#475569; --card:#ffffff; --line:#e2e8f0; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:32px; font-family:-apple-system,BlinkMacSystemFont,'Inter',sans-serif; background:var(--bg); color:var(--ink); line-height:1.5; }}
  .wrap {{ max-width:1180px; margin:0 auto; }}
  header {{ display:flex; justify-content:space-between; align-items:flex-end; border-bottom:2px solid var(--line); padding-bottom:18px; margin-bottom:24px; gap:16px; flex-wrap:wrap; }}
  h1 {{ margin:0; font-size:28px; letter-spacing:-0.02em; }}
  .sub {{ color:var(--muted); margin:4px 0 0; }}
  .score {{ font-size:40px; font-weight:800; color:{score_col}; line-height:1; }}
  .kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); gap:12px; margin-bottom:28px; }}
  .kpi {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }}
  .kpi .lbl {{ font-size:12px; color:var(--muted); text-transform:uppercase; letter-spacing:.04em; }}
  .kpi .val {{ font-size:22px; font-weight:700; margin-top:4px; }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:18px 20px; margin-bottom:16px; }}
  .row-head {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:8px; }}
  .badge {{ color:#fff; font-size:11px; font-weight:700; padding:3px 8px; border-radius:999px; letter-spacing:.03em; }}
  .chip {{ background:#f1f5f9; color:#334155; font-size:12px; padding:2px 8px; border-radius:6px; font-weight:600; }}
  .trail {{ font-size:13px; color:#334155; font-weight:600; }}
  .lat {{ margin-left:auto; font-size:12px; color:var(--muted); }}
  .meta {{ font-size:13px; color:var(--muted); margin:6px 0; }}
  .oracle-box {{ background:#eff6ff; border-left:3px solid #2563eb; padding:8px 12px; margin:8px 0; font-size:13px; }}
  .verdict-box {{ background:#fef3c7; border-left:3px solid #d97706; padding:8px 12px; margin:8px 0; font-size:13px; }}
  .flag-list {{ margin:8px 0; padding-left:20px; color:#991b1b; font-size:13px; }}
  .shots {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(320px,1fr)); gap:12px; margin-top:12px; }}
  figure {{ margin:0; border:1px solid var(--line); border-radius:8px; overflow:hidden; background:#0f172a; }}
  figcaption {{ background:#f1f5f9; color:#334155; font-size:12px; font-weight:600; padding:6px 10px; border-bottom:1px solid var(--line); }}
  figure img {{ width:100%; display:block; }}
  table {{ width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--line); border-radius:10px; overflow:hidden; margin-bottom:24px; font-size:13px; }}
  th, td {{ padding:10px 12px; border-bottom:1px solid var(--line); text-align:left; }}
  th {{ background:#f1f5f9; font-weight:700; }}
  details.journey-group {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:14px 18px; margin-bottom:14px; }}
  details summary {{ cursor:pointer; font-size:15px; }}
  .hop {{ border-top:1px solid var(--line); padding-top:14px; margin-top:14px; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Journey Oracle - {_esc(report.site_name)}</h1>
      <p class="sub">{_esc(report.site_url)} · Auth: {_esc(report.auth_mode)} · Generated {_esc(report.generated_at)}</p>
    </div>
    <div style="text-align:right">
      <div class="score">{report.coherence_score}/100</div>
      <div class="sub">Coherence Score</div>
    </div>
  </header>

  {f'<div class="card"><strong>Executive Readout:</strong> {_esc(report.executive_summary)}</div>' if report.executive_summary else ''}

  <section class="kpis">
    <div class="kpi"><div class="lbl">Blockers</div><div class="val" style="color:#dc2626">{report.blockers_count}</div></div>
    <div class="kpi"><div class="lbl">Question Marks</div><div class="val" style="color:#d97706">{report.confusing_count}</div></div>
    <div class="kpi"><div class="lbl">Polish</div><div class="val" style="color:#2563eb">{report.polish_count}</div></div>
    <div class="kpi"><div class="lbl">Total Hops Walked</div><div class="val">{report.total_hops}</div></div>
    <div class="kpi"><div class="lbl">Max Click Depth</div><div class="val">{report.max_depth_reached}</div></div>
    <div class="kpi"><div class="lbl">Routes Visited</div><div class="val">{len(report.routes_visited)}</div></div>
  </section>

  <h2>Question Marks &amp; Issues Found ({len(report.top_issues)})</h2>
  {''.join(issue_cards) if issue_cards else '<div class="card">Zero blockers or question marks detected across all walked journeys.</div>'}

  <h2>Interactive Sandbox, Search &amp; Map Probes ({len(report.interactive_probes)})</h2>
  {f'<table><thead><tr><th>Route</th><th>Type</th><th>Control</th><th>Action</th><th>Status</th><th>Detail</th></tr></thead><tbody>{"".join(probe_rows)}</tbody></table>' if probe_rows else '<p class="sub">No interactive query/search widgets detected on visited routes.</p>'}

  <h2>Full Multi-Hop Journeys ({len(report.journeys)})</h2>
  {''.join(journey_blocks)}
</div>
</body>
</html>"""
    out_path.write_text(doc, encoding="utf-8")
    return out_path


def render_fleet_journey_html(fleet: FleetJourneySummary, fleet_dir: Path) -> Path:
    out_path = fleet_dir / "fleet_journey_report.html"
    rows: list[str] = []
    for s in fleet.sites:
        sc = int(s.get("coherence_score", 0))
        col = "#16a34a" if sc >= 90 else ("#d97706" if sc >= 70 else "#dc2626")
        rows.append(
            f"""
            <tr>
              <td><strong><a href="{_esc(s.get('report_rel_path', ''))}">{_esc(s.get('site_name', ''))}</a></strong><br><span style="color:#64748b;font-size:12px">{_esc(s.get('site_url', ''))}</span></td>
              <td style="font-weight:800;color:{col};font-size:18px">{sc}/100</td>
              <td style="color:#dc2626;font-weight:700">{s.get('blockers_count', 0)}</td>
              <td style="color:#d97706;font-weight:700">{s.get('confusing_count', 0)}</td>
              <td>{s.get('total_hops', 0)} hops (depth {s.get('max_depth_reached', 0)})</td>
              <td>{_esc(s.get('auth_mode', 'public'))}</td>
              <td>{_esc(s.get('headline_issue', 'Clean'))}</td>
            </tr>
            """
        )

    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Journey Oracle - 6-Site Fleet Dashboard</title>
<style>
  body {{ margin:0; padding:32px; font-family:-apple-system,BlinkMacSystemFont,'Inter',sans-serif; background:#f8fafc; color:#0f172a; }}
  .wrap {{ max-width:1180px; margin:0 auto; }}
  h1 {{ margin:0 0 6px; font-size:30px; }}
  .sub {{ color:#475569; margin:0 0 24px; }}
  .kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:12px; margin-bottom:24px; }}
  .kpi {{ background:#fff; border:1px solid #e2e8f0; border-radius:10px; padding:14px 16px; }}
  .kpi .lbl {{ font-size:12px; color:#64748b; text-transform:uppercase; }}
  .kpi .val {{ font-size:24px; font-weight:800; margin-top:4px; }}
  table {{ width:100%; border-collapse:collapse; background:#fff; border:1px solid #e2e8f0; border-radius:12px; overflow:hidden; font-size:14px; }}
  th, td {{ padding:12px 14px; border-bottom:1px solid #e2e8f0; text-align:left; vertical-align:top; }}
  th {{ background:#f1f5f9; font-weight:700; }}
  a {{ color:#1d4ed8; text-decoration:none; }}
  a:hover {{ text-decoration:underline; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>Journey Oracle - 6-Site Deep Click-Through &amp; Expectation Report</h1>
  <p class="sub">Run {_esc(fleet.run_id)} · Generated {_esc(fleet.generated_at)} · Total runtime {fleet.total_duration_sec}s</p>
  <section class="kpis">
    <div class="kpi"><div class="lbl">Sites Audited</div><div class="val">{fleet.total_sites}</div></div>
    <div class="kpi"><div class="lbl">Avg Coherence</div><div class="val">{fleet.avg_coherence_score}/100</div></div>
    <div class="kpi"><div class="lbl">Total Blockers</div><div class="val" style="color:#dc2626">{fleet.total_blockers}</div></div>
    <div class="kpi"><div class="lbl">Question Marks</div><div class="val" style="color:#d97706">{fleet.total_confusing}</div></div>
    <div class="kpi"><div class="lbl">Total Click Hops</div><div class="val">{fleet.total_hops}</div></div>
  </section>
  <table>
    <thead><tr><th>Site</th><th>Coherence</th><th>Blockers</th><th>Question Marks</th><th>Depth Covered</th><th>Access</th><th>Top Finding</th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table>
</div>
</body>
</html>"""
    out_path.write_text(doc, encoding="utf-8")
    return out_path
