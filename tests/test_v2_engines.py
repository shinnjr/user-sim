from __future__ import annotations

import json
from pathlib import Path

import yaml

from usersim.agy_bridge import merge_agy_site_results, write_agy_packet
from usersim.canary import CanaryServer
from usersim.discovery import discover_site_routes
from usersim.engines.api_probe import run_api_probe
from usersim.engines.visual_audit import PageSnapshot
from usersim.history import HistoryStore, compute_diff
from usersim.models import (
    ApiEndpointSpec,
    Finding,
    LoadMetrics,
    ReportSummary,
    SimulationReport,
    SiteConfig,
    WebVitals,
)
from usersim.report.render import render_report_bundle

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_example_configs_and_fleet_validate() -> None:
    cfg = SiteConfig.model_validate(yaml.safe_load((REPO_ROOT / "examples/acme.yaml").read_text(encoding="utf-8")))
    assert cfg.site_name == "Acme Data App"
    fleet_raw = yaml.safe_load((REPO_ROOT / "examples/fleet.example.yaml").read_text(encoding="utf-8"))
    sites = fleet_raw["sites"]
    assert len(sites) == 2
    names = {SiteConfig.model_validate(item).site_name for item in sites}
    assert names == {"Acme Data App", "Field Guide"}


def test_history_store_and_diff_engine(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path / "history.db")
    f_old = Finding(
        id="V-1",
        engine="visual",
        category="MOBILE_OVERFLOW",
        severity="P1",
        verification="verified",
        title="Mobile overflow on /pricing",
        evidence="scrollWidth 420 > 390",
        remedy="Wrap container",
        route="/pricing",
    )
    f_same = Finding(
        id="V-2",
        engine="visual",
        category="ACCESSIBILITY_GAP",
        severity="P2",
        verification="verified",
        title="Missing h1 on /",
        evidence="no h1",
        remedy="Add h1",
        route="/",
    )
    f_new = Finding(
        id="P-1",
        engine="persona",
        category="DEAD_CTA",
        severity="P0",
        verification="verified",
        title="Dead CTA on /checkout",
        evidence="no nav",
        remedy="Fix handler",
        route="/checkout",
    )

    r1 = SimulationReport(
        run_id="run-1",
        generated_at="2026-12-01T00:00:00Z",
        site_url="https://acme-data.example",
        site_name="AcmeData.example",
        ship_score=76,
        verdict="FIX_P1_BEFORE_ADS",
        summary=ReportSummary(p0_count=0, p1_count=1, p2_count=1),
        findings=[f_old, f_same],
        web_vitals=[WebVitals(route="/", lcp_ms=1400.0)],
        load_metrics=LoadMetrics(
            users=6, duration_sec=8, requests=80, failures=0, fail_ratio=0.0, rps=10.0, p50_ms=80, p95_ms=220, p99_ms=300
        ),
    )
    r2 = SimulationReport(
        run_id="run-2",
        generated_at="2026-12-02T00:00:00Z",
        site_url="https://acme-data.example",
        site_name="AcmeData.example",
        ship_score=68,
        verdict="BLOCK_RELEASE",
        summary=ReportSummary(p0_count=1, p1_count=0, p2_count=1),
        findings=[f_same, f_new],
        web_vitals=[WebVitals(route="/", lcp_ms=950.0)],
        load_metrics=LoadMetrics(
            users=6, duration_sec=8, requests=90, failures=0, fail_ratio=0.0, rps=11.0, p50_ms=60, p95_ms=160, p99_ms=210
        ),
    )

    store.save_run(r1)
    prev = store.get_latest_for_site("https://acme-data.example", exclude_run_id="run-2")
    assert prev is not None and prev.run_id == "run-1"

    d = compute_diff(prev, r2)
    assert d.ship_score_delta == -8
    assert d.p0_delta == 1
    assert d.p1_delta == -1
    assert d.p95_ms_delta == -60.0
    assert d.lcp_ms_delta == -450.0
    assert len(d.resolved_findings) == 1
    assert len(d.new_regressions) == 1
    assert d.persistent_count == 1


def test_discovery_and_api_probe_against_canary() -> None:
    srv = CanaryServer()
    base = srv.start()
    try:
        routes = discover_site_routes(base, ["/"], max_routes=5)
        assert "/" in routes
        assert "/step2-checkout" in routes

        results, findings = run_api_probe(
            base,
            [
                ApiEndpointSpec(path="/api/health", expect_status=[200], expect_json=True, require_non_empty=True),
                ApiEndpointSpec(path="/api/broken-json", expect_status=[200], expect_json=True),
            ],
        )
        assert len(results) == 2
        assert results[0].passed is True
        assert results[1].passed is False
        assert any(f.category == "API_CONTRACT_FAILURE" for f in findings)
    finally:
        srv.stop()


def test_agy_bridge_packet_and_consensus_merge(tmp_path: Path) -> None:
    site_dir = tmp_path / "acme-data"
    site_dir.mkdir()
    cfg = SiteConfig(site_name="AcmeData.example", site_url="https://acme-data.example")
    base = SimulationReport(
        run_id="agy-test-1",
        generated_at="2026-12-02T09:00:00Z",
        site_url="https://acme-data.example",
        site_name="AcmeData.example",
        ship_score=100,
        verdict="SHIP_READY",
        engines_run=["visual", "api", "load"],
    )
    render_report_bundle(base, site_dir)

    pkt = write_agy_packet(
        cfg,
        [PageSnapshot(url="https://acme-data.example/", route="/", title="AcmeData", status_code=200, body_text="Hello")],
        site_dir,
    )
    assert pkt.exists()

    agy_res = site_dir / "agy_results.json"
    agy_res.write_text(
        json.dumps(
            {
                "model_label": "Antigravity Native (flash)",
                "agy_duration_sec": 12.5,
                "vision_issues": [
                    {
                        "severity": "P2",
                        "viewport": "Desktop",
                        "route": "/",
                        "title": "Badge overload above the fold",
                        "evidence": "12 pills compete with primary CTA",
                        "remedy": "Keep 1 hero CTA and 2 status pills",
                    }
                ],
                "personas": [
                    {
                        "persona": "Buyer A",
                        "clarity_score": 5,
                        "trust_score": 6,
                        "would_buy": "maybe",
                        "top_objection": "No sample rows",
                        "price_sensitivity": {"too_cheap_usd": "$9", "bargain_usd": "$49", "expensive_usd": "$199", "too_expensive_usd": "$499"},
                        "issues": [
                            {"category": "MISSING_TRUST_PROOF", "severity": "P1", "title": "No inline sample", "evidence": "Missing table"},
                            {"category": "OTHER", "severity": "P2", "title": "One-off nit", "evidence": "Font nit"},
                        ],
                    },
                    {
                        "persona": "Buyer B",
                        "clarity_score": 6,
                        "trust_score": 5,
                        "would_buy": "maybe",
                        "top_objection": "Show live sample",
                        "price_sensitivity": {"too_cheap_usd": "$10", "bargain_usd": "$59", "expensive_usd": "$249", "too_expensive_usd": "$599"},
                        "issues": [
                            {"category": "MISSING_TRUST_PROOF", "severity": "P1", "title": "Need sample data", "evidence": "No preview"},
                        ],
                    },
                ],
                "debate": {
                    "consensus_takeaway": "Both buyers want a live 5-row sample above the fold.",
                    "strongest_objection": "No inline sample rows.",
                    "recommended_price_band": "$49-$199/mo",
                    "highest_impact_fix": "Embed a 5-row live sample table above the fold.",
                    "rebuttals": {"Buyer A": "Agreed on live sample."},
                },
            }
        ),
        encoding="utf-8",
    )

    merged = merge_agy_site_results(site_dir, agy_res, tmp_path / "history.db")
    assert merged.summary.dropped_noise_count == 1
    assert any(f.engine == "vision" for f in merged.findings)
    assert any(f.verification == "consensus" and f.agreed_personas == 2 for f in merged.findings)
    assert merged.focus_debate is not None
    assert merged.focus_debate.recommended_price_band == "$49-$199/mo"

