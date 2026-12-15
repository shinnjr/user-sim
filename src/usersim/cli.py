from __future__ import annotations

import functools
import http.server
import json
import re
import socketserver
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import urlparse

import typer
import yaml
from rich.console import Console
from rich.table import Table

from usersim.agy_bridge import (
    merge_agy_site_results,
    rebuild_fleet_dashboard,
    write_agy_packet,
)
from usersim.canary import CanaryServer
from usersim.consensus import merge_and_filter_findings, score_report
from usersim.discovery import discover_site_routes
from usersim.engines.api_probe import run_api_probe
from usersim.engines.click_audit import run_click_destination_audit
from usersim.engines.focus_group import run_focus_group
from usersim.engines.journey_oracle import (
    merge_oracle_judgments,
    run_journey_collector,
    run_local_vlm_oracle,
)
from usersim.engines.load_swarm import run_load_swarm
from usersim.engines.persona_browser import run_persona_browser_sessions
from usersim.engines.vision_critic import run_vision_critic, vision_backend_label
from usersim.engines.visual_audit import PageSnapshot, run_visual_audit
from usersim.history import HistoryStore, compute_diff
from usersim.journey_canary import JourneyCanaryServer
from usersim.journey_models import FleetJourneySummary
from usersim.llm import LocalLLMClient
from usersim.models import (
    ApiEndpointSpec,
    Finding,
    FleetReport,
    FleetSiteSummary,
    PersonaProfile,
    SimulationReport,
    SiteConfig,
)
from usersim.report.fleet_render import render_fleet_bundle
from usersim.report.journey_render import render_fleet_journey_html, render_site_journey_html
from usersim.report.render import PROTOTYPE_DIR, render_report_bundle

app = typer.Typer(help="UserSim v2 - Unified Human User Simulator & Journey Oracle")
console = Console()
REPO_ROOT = Path(__file__).resolve().parents[2]
HISTORY_DB = REPO_ROOT / "data" / "history.db"


def _slugify(url: str) -> str:
    host = urlparse(url).netloc or url
    return re.sub(r"[^a-zA-Z0-9]+", "-", host).strip("-").lower()


def execute_simulation(
    config: SiteConfig,
    engines: list[str],
    out_dir: Path,
    allow_high_load: bool = False,
    save_history: bool = True,
    use_llm: bool = True,
    emit_agy_packet: bool = False,
) -> SimulationReport:
    t0 = time.monotonic()
    llm = LocalLLMClient() if use_llm else None
    det_findings: list[Finding] = []
    subj_findings: list[Finding] = []
    screenshots = []
    snapshots: list[PageSnapshot] = []
    web_vitals = []
    breakpoints = []
    accessibility = []
    network_failures = []
    api_checks = []
    focus_results = []
    focus_debate = None
    persona_sessions = []
    load_metrics = None

    routes = (
        discover_site_routes(config.site_url, config.routes, max_routes=config.max_discovered_routes)
        if config.auto_discover
        else list(config.routes)
    )

    if "visual" in engines or "focus" in engines:
        v_res = run_visual_audit(
            config.site_url,
            routes,
            out_dir,
            storage_state_path=config.storage_state_path,
        )
        snapshots = v_res.snapshots
        if "visual" in engines:
            det_findings.extend(v_res.findings)
            screenshots.extend(v_res.screenshots)
            web_vitals = v_res.web_vitals
            breakpoints = v_res.breakpoints
            accessibility = v_res.accessibility
            network_failures = v_res.network_failures
            # Optional Midscene/VLM screenshot critic if USERSIM_VISION_URL is set
            if snapshots:
                det_findings.extend(
                    run_vision_critic(snapshots[0].desktop_screenshot, snapshots[0].route, "Desktop")
                )
                det_findings.extend(
                    run_vision_critic(snapshots[0].mobile_screenshot, snapshots[0].route, "Mobile")
                )

    if "api" in engines and config.api_endpoints:
        api_checks, api_findings = run_api_probe(config.site_url, config.api_endpoints)
        det_findings.extend(api_findings)

    if "focus" in engines and snapshots and llm is not None:
        fg_results, focus_debate, fg_subj = run_focus_group(
            snapshots,
            config.focus_personas,
            llm,
            rounds=config.focus_rounds,
        )
        focus_results.extend(fg_results)
        subj_findings.extend(fg_subj)

    click_check_dicts: list[dict[str, str]] = []
    if "persona" in engines:
        primary_route = routes[0] if routes else "/"
        p_sessions, p_findings, p_shots = run_persona_browser_sessions(
            config.site_url,
            primary_route,
            config.browser_personas,
            llm,
            out_dir,
            storage_state_path=config.storage_state_path,
        )
        persona_sessions.extend(p_sessions)
        det_findings.extend(p_findings)
        screenshots.extend(p_shots)

        c_results, c_findings = run_click_destination_audit(
            config.site_url,
            primary_route,
            storage_state_path=config.storage_state_path,
        )
        click_check_dicts = [c.to_dict() for c in c_results]
        det_findings.extend(c_findings)

    if emit_agy_packet and snapshots:
        write_agy_packet(config, snapshots, out_dir, click_checks=click_check_dicts)

    if "load" in engines:
        load_metrics, l_findings = run_load_swarm(
            config.site_url,
            routes[:3],
            users=config.load_users,
            duration_sec=config.load_duration_sec,
            allow_high_load=allow_high_load,
        )
        det_findings.extend(l_findings)

    merged, dropped = merge_and_filter_findings(det_findings, subj_findings, min_consensus=2)
    score, verdict, summary = score_report(merged, dropped)
    elapsed = round(time.monotonic() - t0, 2)

    run_id = (
        f"{out_dir.parent.name}-{out_dir.name}"
        if out_dir.parent.name.startswith(("fleet-", "agy-fleet-"))
        else out_dir.name
    )

    report = SimulationReport(
        run_id=run_id,
        generated_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        site_url=config.site_url,
        site_name=config.site_name,
        discovered_routes=routes,
        ship_score=score,
        verdict=verdict,  # type: ignore[arg-type]
        cost_usd=llm.cost_usd if llm is not None else 0.0,
        llm_model=f"{llm.config.model} (local oMLX)" if llm is not None else "Deterministic only (awaiting Antigravity workflow)",
        vision_model=vision_backend_label(),
        duration_sec=elapsed,
        engines_run=engines,
        summary=summary,
        findings=merged,
        web_vitals=web_vitals,
        breakpoints=breakpoints,
        accessibility=accessibility,
        network_failures=network_failures,
        api_checks=api_checks,
        focus_group=focus_results,
        focus_debate=focus_debate,
        persona_sessions=persona_sessions,
        load_metrics=load_metrics,
        screenshots=screenshots,
    )

    if save_history:
        store = HistoryStore(HISTORY_DB)
        prev = store.get_latest_for_site(config.site_url, exclude_run_id=report.run_id)
        if prev is not None:
            report.diff_vs_previous = compute_diff(prev, report)
        store.save_run(report)

    render_report_bundle(report, out_dir)
    return report


@app.command()
def run(
    site: Annotated[str | None, typer.Option("--site", help="Target URL")] = None,
    config_file: Annotated[Path | None, typer.Option("--config", help="YAML site config")] = None,
    engines: Annotated[str, typer.Option("--engines", help="Comma-separated engines")] = "visual,api,focus,persona,load",
    routes: Annotated[str, typer.Option("--routes", help="Comma-separated routes if no config")] = "/",
    auto_discover: Annotated[bool, typer.Option("--auto-discover/--no-auto-discover", help="Auto-crawl routes")] = True,
    users: Annotated[int, typer.Option("--users", help="Locust users (capped <=10 on live prod)")] = 6,
    duration: Annotated[int, typer.Option("--duration", help="Locust seconds (capped <=20s on live prod)")] = 8,
    allow_high_load: Annotated[bool, typer.Option("--allow-high-load", help="Override safe prod load cap")] = False,
) -> None:
    """Run full-depth human-user simulation against one site."""
    if config_file:
        raw = yaml.safe_load(config_file.read_text(encoding="utf-8"))
        cfg = SiteConfig.model_validate(raw)
    elif site:
        cfg = SiteConfig(
            site_name=urlparse(site).netloc or site,
            site_url=site,
            routes=[r.strip() for r in routes.split(",") if r.strip()],
            auto_discover=auto_discover,
            load_users=users,
            load_duration_sec=duration,
        )
    else:
        raise typer.BadParameter("Provide either --site or --config")

    engine_list = [e.strip().lower() for e in engines.split(",") if e.strip()]
    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    out_dir = REPO_ROOT / "runs" / f"{ts}-{_slugify(cfg.site_url)}"

    console.print(f"[bold cyan]UserSim v2[/] -> {cfg.site_url} (engines: {', '.join(engine_list)})")
    report = execute_simulation(cfg, engine_list, out_dir, allow_high_load=allow_high_load)

    table = Table(title=f"{report.site_name} - {report.verdict} ({report.ship_score}/100)")
    table.add_column("Sev")
    table.add_column("Proof")
    table.add_column("Engine")
    table.add_column("Finding")
    for f in report.findings:
        table.add_row(f.severity, f.verification, f.engine, f.title)
    console.print(table)
    if report.diff_vs_previous:
        d = report.diff_vs_previous
        console.print(
            f"Diff vs {d.baseline_run_id}: score {d.ship_score_delta:+d} · resolved={len(d.resolved_findings)} · regressions={len(d.new_regressions)}"
        )
    console.print(f"HTML Report: [bold]{out_dir / 'report.html'}[/]")
    console.print(f"JSON Report: {out_dir / 'report.v2.json'} | API Cost: ${report.cost_usd:.2f} | {report.duration_sec}s")


@app.command("run-fleet")
def run_fleet(
    fleet_file: Annotated[Path, typer.Option("--fleet", help="Fleet YAML listing all site configs")] = REPO_ROOT / "configs" / "fleet.yaml",
    engines: Annotated[str, typer.Option("--engines", help="Comma-separated engines")] = "visual,api,focus,persona,load",
) -> None:
    """Run all 4 websites end-to-end and publish one unified Fleet Executive Dashboard."""
    raw = yaml.safe_load(fleet_file.read_text(encoding="utf-8"))
    site_paths = [REPO_ROOT / p for p in raw.get("sites", [])]
    engine_list = [e.strip().lower() for e in engines.split(",") if e.strip()]

    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    fleet_dir = REPO_ROOT / "runs" / f"fleet-{ts}"
    fleet_dir.mkdir(parents=True, exist_ok=True)

    summaries: list[FleetSiteSummary] = []
    t0 = time.monotonic()

    for cfg_path in site_paths:
        cfg = SiteConfig.model_validate(yaml.safe_load(cfg_path.read_text(encoding="utf-8")))
        slug = _slugify(cfg.site_url)
        site_dir = fleet_dir / slug
        console.print(f"\n[bold cyan]Fleet -> {cfg.site_name}[/] ({cfg.site_url})")
        rep = execute_simulation(cfg, engine_list, site_dir)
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

    fleet_report = FleetReport(
        fleet_run_id=fleet_dir.name,
        generated_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        total_sites=len(summaries),
        avg_ship_score=round(sum(s.ship_score for s in summaries) / max(1, len(summaries)), 1),
        total_cost_usd=round(sum(s.cost_usd for s in summaries), 2),
        total_duration_sec=round(time.monotonic() - t0, 2),
        sites=summaries,
    )
    paths = render_fleet_bundle(fleet_report, fleet_dir)

    table = Table(title=f"UserSim Fleet Summary (Avg {fleet_report.avg_ship_score}/100 · ${fleet_report.total_cost_usd:.2f})")
    table.add_column("Site")
    table.add_column("Verdict")
    table.add_column("Score")
    table.add_column("Delta")
    table.add_column("P0/P1/P2")
    table.add_column("p95")
    for s in summaries:
        table.add_row(
            s.site_name,
            s.verdict,
            f"{s.ship_score}/100",
            f"{s.score_delta:+d}" if s.score_delta is not None else "baseline",
            f"{s.p0_count}/{s.p1_count}/{s.p2_count}",
            f"{s.p95_ms}ms" if s.p95_ms is not None else "n/a",
        )
    console.print(table)
    console.print(f"Fleet Dashboard: [bold]{paths['html']}[/]")


@app.command("diff")
def diff_runs(
    baseline_path: Annotated[Path, typer.Argument(help="Baseline run dir or report.v2.json")],
    current_path: Annotated[Path, typer.Argument(help="Current run dir or report.v2.json")],
) -> None:
    """Compare any two simulation runs (e.g. before vs. after redesign or style A vs. style B)."""
    def load_rep(p: Path) -> SimulationReport:
        target = p / "report.v2.json" if p.is_dir() else p
        return SimulationReport.model_validate(json.loads(target.read_text(encoding="utf-8")))

    base = load_rep(baseline_path)
    curr = load_rep(current_path)
    d = compute_diff(base, curr)

    console.print(f"[bold]Diff:[/] {base.site_name} ({base.run_id} -> {curr.run_id})")
    console.print(
        f"Ship Score: {base.ship_score} -> {curr.ship_score} ({d.ship_score_delta:+d}) | "
        f"P0: {d.p0_delta:+d} | P1: {d.p1_delta:+d} | p95: {d.p95_ms_delta}ms | LCP: {d.lcp_ms_delta}ms"
    )
    if d.resolved_findings:
        console.print("[green]Resolved:[/]")
        for item in d.resolved_findings:
            console.print(f"  - {item}")
    if d.new_regressions:
        console.print("[red]New Regressions:[/]")
        for item in d.new_regressions:
            console.print(f"  + {item}")


@app.command("history")
def show_history(
    limit: Annotated[int, typer.Option("--limit", help="Recent runs to show")] = 15,
) -> None:
    """Show recent simulation runs stored in SQLite history."""
    store = HistoryStore(HISTORY_DB)
    rows = store.list_recent(limit=limit)
    table = Table(title="UserSim Run History")
    table.add_column("Run ID")
    table.add_column("Site")
    table.add_column("Score")
    table.add_column("Verdict")
    table.add_column("P0/P1")
    for r in rows:
        table.add_row(str(r["run_id"]), str(r["site_name"]), f"{r['ship_score']}/100", str(r["verdict"]), f"{r['p0_count']}/{r['p1_count']}")
    console.print(table)


@app.command("verify-canary")
def verify_canary(
    repeats: Annotated[int, typer.Option("--repeats", help="A/A repeats for Lever Loop Card")] = 1,
) -> None:
    """
    Lever Loop Card v2.0 instrument: verifies all 8 seeded defect classes across
    visual, WCAG/CWV/network, multi-step persona, 2-round focus group, API probe,
    and weighted Locust swarm + 0 P0/P1 false positives on /clean.
    """
    server = CanaryServer()
    base_url = server.start()
    try:
        passes = 0
        clean_fp_total = 0
        rows: list[tuple[int, int, str, int, float]] = []

        for rep in range(1, repeats + 1):
            out_buggy = REPO_ROOT / "runs" / f"canary-v2-buggy-rep{rep}"
            buggy_cfg = SiteConfig(
                site_name=f"Canary v2 Buggy (Rep {rep})",
                site_url=base_url,
                routes=["/buggy"],
                auto_discover=False,
                api_endpoints=[
                    ApiEndpointSpec(path="/api/health", expect_status=[200], expect_json=True, require_non_empty=True, label="Healthy JSON"),
                    ApiEndpointSpec(path="/api/broken-json", expect_status=[200], expect_json=True, label="Broken JSON Canary"),
                ],
                browser_personas=[
                    PersonaProfile(
                        name="Impatient Clicker",
                        role="Buyer navigating multi-step checkout",
                        traits="Clicks 'Continue to Step 2 Checkout', fills the email field, then clicks 'Buy Now'.",
                        goal="Click 'Continue to Step 2 Checkout', enter an email on Step 2, and click 'Buy Now'.",
                        patience_steps=5,
                        viewport="desktop",
                        sample_inputs={"email": "buyer@example.com"},
                    )
                ],
                load_users=4,
                load_duration_sec=3,
                focus_rounds=2,
            )
            r_buggy = execute_simulation(
                buggy_cfg,
                ["visual", "api", "focus", "persona", "load"],
                out_buggy,
                save_history=False,
            )
            cats = {f.category for f in r_buggy.findings}
            gates = {
                "1_visual_js": "JS_RUNTIME_ERROR" in cats,
                "2_visual_net_500": "NETWORK_ERROR" in cats,
                "3_visual_404_img": ("BROKEN_LINK_404" in cats and "BROKEN_IMAGE" in cats),
                "4_visual_mobile": "MOBILE_OVERFLOW" in cats,
                "5_visual_wcag": bool(cats & {"LOW_CONTRAST", "TINY_TAP_TARGET", "ACCESSIBILITY_GAP"}),
                "6_persona_multistep_dead_cta": (
                    "DEAD_CTA" in cats
                    and any(len(s.pages_visited) >= 2 for s in r_buggy.persona_sessions)
                ),
                "7_focus_2round": (
                    bool(cats & {"HIDDEN_PRICING", "JARGON_HEAVY", "UNCLEAR_VALUE_PROP"})
                    and r_buggy.focus_debate is not None
                ),
                "8_api_and_load": (
                    "API_CONTRACT_FAILURE" in cats
                    and bool(r_buggy.load_metrics and r_buggy.load_metrics.requests > 0)
                ),
            }
            caught = sum(1 for ok in gates.values() if ok)
            passed = caught == 8
            if passed:
                passes += 1

            out_clean = REPO_ROOT / "runs" / f"canary-v2-clean-rep{rep}"
            clean_cfg = SiteConfig(
                site_name=f"Canary v2 Clean (Rep {rep})",
                site_url=base_url,
                routes=["/clean"],
                auto_discover=False,
                api_endpoints=[
                    ApiEndpointSpec(path="/api/health", expect_status=[200], expect_json=True, require_non_empty=True, label="Healthy JSON"),
                ],
                browser_personas=[
                    PersonaProfile(
                        name="Impatient Clicker",
                        role="Buyer starting subscription",
                        traits="Clicks the subscription CTA.",
                        goal="Click the subscription CTA to confirm checkout loads cleanly.",
                        patience_steps=3,
                        viewport="desktop",
                    )
                ],
                load_users=3,
                load_duration_sec=2,
                focus_rounds=1,
            )
            r_clean = execute_simulation(
                clean_cfg,
                ["visual", "api", "focus", "persona", "load"],
                out_clean,
                save_history=False,
            )
            clean_p0_p1 = sum(1 for f in r_clean.findings if f.severity in ("P0", "P1"))
            clean_fp_total += clean_p0_p1
            rows.append((rep, caught, "PASS" if passed else f"PARTIAL ({gates})", clean_p0_p1, r_buggy.duration_sec))

        table = Table(title="Lever Loop Card v2.0 - 8-Defect Canary Verification")
        table.add_column("Rep")
        table.add_column("Defect Classes Caught")
        table.add_column("Per-Engine Gate")
        table.add_column("Clean Control P0/P1 FP")
        table.add_column("Duration")
        for rep, caught, status_str, fp, dur in rows:
            table.add_row(str(rep), f"{caught}/8", status_str, str(fp), f"{dur:.1f}s")
        console.print(table)

        keep_bar_met = passes == repeats and clean_fp_total == 0
        console.print(
            f"[bold {'green' if keep_bar_met else 'red'}]Keep Bar v2.0: "
            f"{'MET' if keep_bar_met else 'FAILED'}[/] "
            f"(8/8 passes: {passes}/{repeats}, Clean P0/P1 FP: {clean_fp_total}, API Cost: $0.00)"
        )
        if not keep_bar_met:
            raise typer.Exit(code=1)
    finally:
        server.stop()


@app.command("collect-fleet")
def collect_fleet(
    fleet_file: Annotated[Path, typer.Option("--fleet", help="Fleet YAML listing all site configs")] = REPO_ROOT / "configs" / "fleet.yaml",
    out_dir: Annotated[Path | None, typer.Option("--out-dir", help="Explicit output directory")] = None,
) -> None:
    """
    Fast zero-LLM deterministic collector across all 4 sites (~45s total):
    captures screenshots, CWV, WCAG 2.2, network errors, API probes, deterministic
    CTA click-throughs, Locust swarm stats, and exports `agy_packet.json` for
    Antigravity's native `run_workflow` parallel vision agents.
    """
    raw = yaml.safe_load(fleet_file.read_text(encoding="utf-8"))
    site_paths = [REPO_ROOT / p for p in raw.get("sites", [])]
    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    fleet_dir = out_dir or (REPO_ROOT / "runs" / f"agy-fleet-{ts}")
    fleet_dir.mkdir(parents=True, exist_ok=True)

    manifest = {"fleet_dir": str(fleet_dir), "sites": []}
    for cfg_path in site_paths:
        cfg = SiteConfig.model_validate(yaml.safe_load(cfg_path.read_text(encoding="utf-8")))
        slug = _slugify(cfg.site_url)
        site_dir = fleet_dir / slug
        console.print(f"[cyan]Collect (zero-LLM)[/] -> {cfg.site_name} ({cfg.site_url})")
        execute_simulation(
            cfg,
            ["visual", "api", "persona", "load"],
            site_dir,
            save_history=False,
            use_llm=False,
            emit_agy_packet=True,
        )
        manifest["sites"].append(
            {
                "slug": slug,
                "site_name": cfg.site_name,
                "site_url": cfg.site_url,
                "site_dir": str(site_dir),
                "packet_path": str(site_dir / "agy_packet.json"),
            }
        )

    manifest_path = fleet_dir / "agy_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"AGY_MANIFEST={manifest_path}", flush=True)


@app.command("merge-agy")
def merge_agy(
    fleet_dir: Annotated[Path, typer.Argument(help="Fleet run dir produced by collect-fleet")],
    total_duration: Annotated[float | None, typer.Option("--duration", help="Total wall-clock workflow seconds")] = None,
) -> None:
    """Merge Antigravity workflow agent outputs into all site reports, compute SQLite diffs, and build fleet-report.html."""
    for res_file in sorted(fleet_dir.glob("*/agy_results.json")):
        site_dir = res_file.parent
        rep = merge_agy_site_results(site_dir, res_file, HISTORY_DB)
        delta = f" ({rep.diff_vs_previous.ship_score_delta:+d})" if rep.diff_vs_previous else ""
        console.print(
            f"[green]Merged[/] {rep.site_name}: {rep.verdict} {rep.ship_score}/100{delta} "
            f"(P0={rep.summary.p0_count}, P1={rep.summary.p1_count}, P2={rep.summary.p2_count})"
        )
    fleet = rebuild_fleet_dashboard(fleet_dir, total_duration_sec=total_duration)
    console.print(f"Fleet Dashboard: [bold]{fleet_dir / 'fleet-report.html'}[/] (Avg {fleet.avg_ship_score}/100)")


@app.command("serve-report")
def serve_report(
    directory: Annotated[Path, typer.Argument(help="Directory containing fleet-report.html, report.html, or index.html")] = PROTOTYPE_DIR,
    port: Annotated[int, typer.Option("--port", help="Local HTTP port")] = 8765,
) -> None:
    """Serve any report bundle, fleet dashboard, or Replica prototype locally."""
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(directory))
    with socketserver.TCPServer(("127.0.0.1", port), handler) as httpd:
        if (directory / "fleet-report.html").exists():
            target = "fleet-report.html"
        elif (directory / "report.html").exists():
            target = "report.html?tune=1"
        else:
            target = "index.html?tune=1"
        console.print(f"Serving {directory} at http://127.0.0.1:{port}/{target}")
        httpd.serve_forever()


@app.command("journey-collect")
def journey_collect(
    fleet_file: Annotated[Path, typer.Option("--fleet", help="Fleet YAML listing all site configs")] = REPO_ROOT / "configs" / "fleet.yaml",
    out_dir: Annotated[Path | None, typer.Option("--out-dir", help="Explicit output directory")] = None,
    max_hops: Annotated[int, typer.Option("--max-hops", help="Max desktop click hops per site")] = 24,
    max_depth: Annotated[int, typer.Option("--max-depth", help="Max recursive drill-down depth")] = 4,
    include_mobile: Annotated[bool, typer.Option("--mobile/--no-mobile", help="Include 390px mobile journey pass")] = True,
) -> None:
    """Deep recursive multi-hop Playwright collector + sandbox/iframe/back probes for Journey Oracle."""
    raw = yaml.safe_load(fleet_file.read_text(encoding="utf-8"))
    site_paths = [REPO_ROOT / p for p in raw.get("sites", [])]
    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    fleet_dir = out_dir or (REPO_ROOT / "runs" / f"journey-oracle-{ts}")
    fleet_dir.mkdir(parents=True, exist_ok=True)

    manifest: dict[str, object] = {"fleet_dir": str(fleet_dir), "sites": []}
    for cfg_path in site_paths:
        cfg = SiteConfig.model_validate(yaml.safe_load(cfg_path.read_text(encoding="utf-8")))
        slug = _slugify(cfg.site_url)
        site_dir = fleet_dir / slug
        console.print(f"[cyan]Journey Collect[/] -> {cfg.site_name} ({cfg.site_url})")
        rep = run_journey_collector(
            cfg,
            site_dir,
            max_depth=max_depth,
            max_hops=max_hops,
            include_mobile=include_mobile,
        )
        render_site_journey_html(rep, site_dir)
        console.print(
            f"  {cfg.site_name}: {rep.total_hops} hops (max depth {rep.max_depth_reached}) · "
            f"{len(rep.interactive_probes)} interactive probes · "
            f"det flags={rep.deterministic_flags_count} · auth={rep.auth_mode} ({rep.duration_sec}s)"
        )
        manifest["sites"].append(  # type: ignore[union-attr]
            {
                "slug": slug,
                "site_name": cfg.site_name,
                "site_url": cfg.site_url,
                "site_dir": str(site_dir),
                "trace_path": str(site_dir / "journey_trace.json"),
                "pass_a_path": str(site_dir / "pass_a_blind_inputs.json"),
                "pass_b_path": str(site_dir / "pass_b_reality_inputs.json"),
            }
        )

    manifest_path = fleet_dir / "journey_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"JOURNEY_MANIFEST={manifest_path}", flush=True)


@app.command("journey-merge")
def journey_merge(
    fleet_dir: Annotated[Path, typer.Argument(help="Fleet run directory from journey-collect")],
    total_duration: Annotated[float | None, typer.Option("--duration", help="Total workflow seconds")] = None,
) -> None:
    """Merge Pass-A sealed expectations + Pass-B cold verdicts and build per-site & 6-site HTML reports."""
    manifest = json.loads((fleet_dir / "journey_manifest.json").read_text(encoding="utf-8"))
    site_summaries: list[dict[str, object]] = []
    total_hops = 0
    total_blockers = 0
    total_confusing = 0
    total_polish = 0

    for site in manifest.get("sites", []):
        site_dir = Path(site["site_dir"])
        sealed_path = site_dir / "sealed_expectations.json"
        verdicts_path = site_dir / "oracle_verdicts.json"
        sealed = json.loads(sealed_path.read_text(encoding="utf-8")) if sealed_path.exists() else []
        raw_v = json.loads(verdicts_path.read_text(encoding="utf-8")) if verdicts_path.exists() else {}
        if isinstance(raw_v, dict):
            verdicts = raw_v.get("verdicts", [])
            exec_summary = str(raw_v.get("executive_summary", ""))
        else:
            verdicts = raw_v
            exec_summary = ""

        rep = merge_oracle_judgments(site_dir, sealed, verdicts, executive_summary=exec_summary)
        render_site_journey_html(rep, site_dir)
        total_hops += rep.total_hops
        total_blockers += rep.blockers_count
        total_confusing += rep.confusing_count
        total_polish += rep.polish_count
        headline = rep.top_issues[0]["title"] if rep.top_issues else "Clean across all walked journeys"
        site_summaries.append(
            {
                "slug": rep.slug,
                "site_name": rep.site_name,
                "site_url": rep.site_url,
                "auth_mode": rep.auth_mode,
                "coherence_score": rep.coherence_score,
                "blockers_count": rep.blockers_count,
                "confusing_count": rep.confusing_count,
                "polish_count": rep.polish_count,
                "total_hops": rep.total_hops,
                "max_depth_reached": rep.max_depth_reached,
                "report_rel_path": f"{rep.slug}/journey_report.html",
                "headline_issue": headline,
                "executive_summary": rep.executive_summary,
            }
        )
        console.print(
            f"[bold]{rep.site_name}[/]: {rep.coherence_score}/100 · "
            f"Blockers={rep.blockers_count} · QuestionMarks={rep.confusing_count} · "
            f"Hops={rep.total_hops} (depth {rep.max_depth_reached})"
        )

    avg_score = round(
        sum(int(s["coherence_score"]) for s in site_summaries) / max(1, len(site_summaries)), 1
    )
    fleet = FleetJourneySummary(
        run_id=fleet_dir.name,
        generated_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        total_sites=len(site_summaries),
        total_hops=total_hops,
        avg_coherence_score=avg_score,
        total_blockers=total_blockers,
        total_confusing=total_confusing,
        total_polish=total_polish,
        total_duration_sec=round(total_duration or 0.0, 2),
        sites=site_summaries,
    )
    (fleet_dir / "fleet_journey_summary.json").write_text(fleet.model_dump_json(indent=2), encoding="utf-8")
    html_path = render_fleet_journey_html(fleet, fleet_dir)
    console.print(f"Fleet Journey Dashboard: [bold]{html_path}[/]")


@app.command("journey-oracle")
def journey_oracle_local(
    site: Annotated[str | None, typer.Option("--site", help="Target URL")] = None,
    config_file: Annotated[Path | None, typer.Option("--config", help="YAML site config")] = None,
    max_hops: Annotated[int, typer.Option("--max-hops", help="Max desktop hops")] = 24,
    max_depth: Annotated[int, typer.Option("--max-depth", help="Max drill-down depth")] = 4,
    run_local_llm: Annotated[bool, typer.Option("--llm/--no-llm", help="Run standalone $0 local oMLX sealed oracle")] = True,
) -> None:
    """Run standalone Journey Oracle (recursive crawler + optional $0 local oMLX two-pass judge) on one site."""
    if config_file:
        cfg = SiteConfig.model_validate(yaml.safe_load(config_file.read_text(encoding="utf-8")))
    elif site:
        cfg = SiteConfig(site_name=urlparse(site).netloc or site, site_url=site)
    else:
        raise typer.BadParameter("Provide either --site or --config")

    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    out_dir = REPO_ROOT / "runs" / f"journey-{ts}-{_slugify(cfg.site_url)}"
    rep = run_journey_collector(cfg, out_dir, max_depth=max_depth, max_hops=max_hops)
    if run_local_llm:
        rep = run_local_vlm_oracle(out_dir)
    html_path = render_site_journey_html(rep, out_dir)
    console.print(
        f"[bold cyan]Journey Oracle[/] {rep.site_name}: {rep.coherence_score}/100 · "
        f"Blockers={rep.blockers_count} · QuestionMarks={rep.confusing_count} · Report: {html_path}"
    )


@app.command("verify-journey-canary")
def verify_journey_canary(
    run_local_llm: Annotated[bool, typer.Option("--llm/--no-llm", help="Include local oMLX sealed oracle pass")] = True,
) -> None:
    """
    Immutable Yardstick #1: Prove Journey Oracle blindly catches all 8 seeded traps
    (wrong HTTP-200 destination, 3-hop dead end, generic stub, broken SQL sandbox,
     blocked sandbox='' iframe, silent empty filter + count contradiction, Stripe test leak,
     and broken Back navigation) with 0 false positives on /clean-platform!
    """
    srv = JourneyCanaryServer()
    base_url = srv.start()
    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    out_root = REPO_ROOT / "runs" / f"journey-canary-{ts}"
    try:
        trap_cfg = SiteConfig(
            site_name="Blind Canary (8 Seeded Traps)",
            site_url=base_url,
            routes=["/", "/regions", "/triggers", "/sandbox", "/pricing"],
            auto_discover=False,
        )
        trap_dir = out_root / "traps"
        trap_rep = run_journey_collector(
            trap_cfg, trap_dir, max_depth=4, max_hops=28, include_mobile=False, delay_ms=100
        )
        if run_local_llm:
            trap_rep = run_local_vlm_oracle(trap_dir)
        render_site_journey_html(trap_rep, trap_dir)

        clean_cfg = SiteConfig(
            site_name="Clean Platform Control",
            site_url=f"{base_url}/clean-platform",
            routes=["/clean-platform", "/clean-platform/catalog", "/clean-platform/calculator"],
            auto_discover=False,
        )
        clean_dir = out_root / "clean"
        clean_rep = run_journey_collector(
            clean_cfg, clean_dir, max_depth=3, max_hops=14, include_mobile=False, delay_ms=100
        )
        if run_local_llm:
            clean_rep = run_local_vlm_oracle(clean_dir)
        render_site_journey_html(clean_rep, clean_dir)

        # Evaluate 8 traps
        all_hops = [h for j in trap_rep.journeys for h in j.hops]
        all_flag_codes = {f.code for h in all_hops for f in h.deterministic_flags}
        all_probe_codes = {f.code for p in trap_rep.interactive_probes for f in p.flags}

        trap1_wrong_dest = any(
            h.to_url.endswith("/about-company")
            and h.judge_verdict is not None
            and h.judge_verdict.verdict in ("ILLOGICAL_DESTINATION", "QUESTION_MARK", "MISSING_EXPECTED_INFO")
            for h in all_hops
        )
        trap2_3hop_deadend = any(
            "/api/evidence/bexar-raw.pdf" in h.to_url
            and h.depth >= 2
            and any(f.code in ("HTTP_ERROR", "BROKEN_DOWNLOAD", "NETWORK_FAILURE") for f in h.deterministic_flags)
            for h in all_hops
        )
        trap3_stub = any(
            "/parcel/4821" in h.to_url
            and (
                any(f.code == "SOFT_ERROR_OR_STUB" for f in h.deterministic_flags)
                or (h.judge_verdict is not None and h.judge_verdict.verdict != "MEETS_EXPECTATION")
            )
            for h in all_hops
        )
        trap4_sandbox = bool(all_probe_codes & {"SANDBOX_API_ERROR", "SANDBOX_RUNTIME_ERROR"})
        trap5_iframe = "IFRAME_OR_SANDBOX_FAILURE" in all_flag_codes
        trap6_empty_filter = bool(all_flag_codes & {"SILENT_EMPTY_FILTER", "CLAIM_COUNT_CONTRADICTION"})
        trap7_test_leak = "SANDBOX_TEST_MODE_LEAK" in all_flag_codes
        trap8_broken_back = "BACK_CONTINUITY_BREAK" in all_flag_codes

        gates = {
            "1_wrong_200_destination_oracle": trap1_wrong_dest,
            "2_multihop_3click_dead_end": trap2_3hop_deadend,
            "3_missing_expected_info_stub": trap3_stub,
            "4_broken_interactive_sandbox": trap4_sandbox,
            "5_blocked_sandbox_iframe": trap5_iframe,
            "6_silent_empty_filter_or_count": trap6_empty_filter,
            "7_stripe_test_mode_leak": trap7_test_leak,
            "8_broken_back_continuity": trap8_broken_back,
        }
        caught = sum(1 for ok in gates.values() if ok)
        clean_fp = clean_rep.blockers_count + clean_rep.confusing_count

        table = Table(title="Journey Oracle - 8-Trap Blind Canary Verification")
        table.add_column("Trap / Check")
        table.add_column("Result")
        for k, ok in gates.items():
            table.add_row(k, "[green]CAUGHT[/]" if ok else "[red]MISSED[/]")
        table.add_row("clean_control_false_positives", f"[green]{clean_fp}[/]" if clean_fp == 0 else f"[red]{clean_fp}[/]")
        console.print(table)
        console.print(f"Canary reports: {trap_dir / 'journey_report.html'} | {clean_dir / 'journey_report.html'}")
        print(
            json.dumps(
                {
                    "caught": caught,
                    "total": 8,
                    "gates": gates,
                    "clean_fp": clean_fp,
                    "trap_dir": str(trap_dir),
                    "clean_dir": str(clean_dir),
                },
                indent=2,
            )
        )
        if caught < 8 or clean_fp > 0:
            raise typer.Exit(code=1)
    finally:
        srv.stop()
