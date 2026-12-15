from __future__ import annotations

import html
from pathlib import Path

from usersim.models import FleetReport


def render_fleet_bundle(fleet: FleetReport, out_dir: Path) -> dict[str, Path]:
    """Render the unified Executive Fleet Dashboard (HTML + Markdown + JSON)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "fleet.v2.json"
    md_path = out_dir / "fleet-report.md"
    html_path = out_dir / "fleet-report.html"

    json_path.write_text(fleet.model_dump_json(indent=2), encoding="utf-8")

    md_lines = [
        "# UserSim Fleet Simulation Executive Report",
        "",
        f"- **Fleet Run:** `{fleet.fleet_run_id}` · **Generated:** `{fleet.generated_at}`",
        f"- **Sites Tested:** `{fleet.total_sites}` · **Average Ship Score:** **{fleet.avg_ship_score:.1f}/100** · **Total API Cost:** `${fleet.total_cost_usd:.2f}` · **Total Duration:** `{fleet.total_duration_sec:.1f}s`",
        "",
        "| Site | Verdict | Ship Score | Delta | P0 / P1 / P2 | Load p95 | Worst LCP | Report |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]

    html_rows = []
    for s in fleet.sites:
        delta_txt = f"{s.score_delta:+d}" if s.score_delta is not None else "baseline"
        p95_txt = f"{s.p95_ms}ms" if s.p95_ms is not None else "n/a"
        lcp_txt = f"{s.lcp_ms:.0f}ms" if s.lcp_ms is not None else "n/a"
        md_lines.append(
            f"| **{s.site_name}** | `{s.verdict}` | **{s.ship_score}/100** | `{delta_txt}` | `{s.p0_count} / {s.p1_count} / {s.p2_count}` | `{p95_txt}` | `{lcp_txt}` | [{s.run_id}]({s.report_rel_path}) |"
        )
        verdict_cls = (
            "ok"
            if s.verdict == "SHIP_READY"
            else ("err" if s.verdict == "BLOCK_RELEASE" else "warn")
        )
        html_rows.append(
            f"""
            <tr>
              <td><strong>{html.escape(s.site_name)}</strong><div class="muted">{html.escape(s.site_url)}</div></td>
              <td class="{verdict_cls}"><strong>{html.escape(s.verdict.replace('_', ' '))}</strong></td>
              <td class="{verdict_cls}"><strong>{s.ship_score}/100</strong></td>
              <td>{html.escape(delta_txt)}</td>
              <td>{s.p0_count} / {s.p1_count} / {s.p2_count}</td>
              <td>{html.escape(p95_txt)}</td>
              <td>{html.escape(lcp_txt)}</td>
              <td><a href="{html.escape(s.report_rel_path)}">Open Full Report &rarr;</a></td>
            </tr>
            """
        )

    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    html_doc = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>UserSim Fleet Report - {html.escape(fleet.fleet_run_id)}</title>
  <style>
    :root {{ --bg:#0b0f17; --surface:#121826; --border:#25314a; --fg:#edf2ff; --muted:#93a4c3; --accent:#38bdf8; --ok:#22c55e; --warn:#f59e0b; --err:#ef4444; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Inter",sans-serif; background:var(--bg); color:var(--fg); padding:28px 20px; }}
    .wrap {{ max-width:1160px; margin:0 auto; }}
    h1 {{ margin:0 0 6px; font-size:22px; }}
    .muted {{ color:var(--muted); font-size:12px; }}
    .kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:14px; margin:20px 0 24px; }}
    .card {{ background:var(--surface); border:1px solid var(--border); border-radius:12px; padding:16px; }}
    .val {{ font-size:24px; font-weight:700; margin-top:4px; }}
    table {{ width:100%; border-collapse:collapse; font-size:14px; }}
    th, td {{ text-align:left; padding:12px 10px; border-bottom:1px solid var(--border); }}
    th {{ color:var(--muted); font-size:12px; text-transform:uppercase; letter-spacing:0.04em; }}
    a {{ color:var(--accent); text-decoration:none; font-weight:600; }}
    .ok {{ color:var(--ok); }} .warn {{ color:var(--warn); }} .err {{ color:var(--err); }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>UserSim Human Simulation Fleet Dashboard</h1>
    <div class="muted">Run ID: {html.escape(fleet.fleet_run_id)} · Generated: {html.escape(fleet.generated_at)}</div>
    <div class="kpis">
      <div class="card"><div class="muted">Sites Tested</div><div class="val">{fleet.total_sites}</div></div>
      <div class="card"><div class="muted">Avg Ship Score</div><div class="val">{fleet.avg_ship_score:.1f}/100</div></div>
      <div class="card"><div class="muted">Total Duration</div><div class="val">{fleet.total_duration_sec:.1f}s</div></div>
      <div class="card"><div class="muted">Total LLM API Cost</div><div class="val ok">${fleet.total_cost_usd:.2f}</div></div>
    </div>
    <div class="card">
      <table>
        <thead>
          <tr><th>Site</th><th>Verdict</th><th>Score</th><th>Delta</th><th>P0 / P1 / P2</th><th>Load p95</th><th>LCP</th><th>Drilldown</th></tr>
        </thead>
        <tbody>{''.join(html_rows)}</tbody>
      </table>
    </div>
  </div>
</body>
</html>
"""
    html_path.write_text(html_doc, encoding="utf-8")
    return {"json": json_path, "md": md_path, "html": html_path}
