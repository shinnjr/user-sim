from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Severity = Literal["P0", "P1", "P2", "INFO"]
Verification = Literal["verified", "consensus", "single"]
EngineName = Literal["visual", "focus", "persona", "load", "api", "vision"]
IssueCategory = Literal[
    "JS_RUNTIME_ERROR",
    "NETWORK_ERROR",
    "BROKEN_LINK_404",
    "BROKEN_IMAGE",
    "MOBILE_OVERFLOW",
    "ACCESSIBILITY_GAP",
    "LOW_CONTRAST",
    "TINY_TAP_TARGET",
    "CORE_WEB_VITALS",
    "DEAD_CTA",
    "HIDDEN_PRICING",
    "JARGON_HEAVY",
    "UNCLEAR_VALUE_PROP",
    "MISSING_TRUST_PROOF",
    "NAVIGATION_CONFUSION",
    "API_CONTRACT_FAILURE",
    "LOAD_LATENCY_OR_ERRORS",
    "VISUAL_DESIGN_CRITIQUE",
    "BLOCKED_ACCESS",
    "OTHER",
]


class Finding(BaseModel):
    id: str
    engine: EngineName
    category: IssueCategory = "OTHER"
    severity: Severity
    verification: Verification
    agreed_personas: int = 0
    title: str
    evidence: str
    remedy: str
    route: str = "/"
    screenshot_path: str | None = None


class WebVitals(BaseModel):
    route: str
    ttfb_ms: float = 0.0
    fcp_ms: float = 0.0
    lcp_ms: float = 0.0
    cls: float = 0.0
    dom_loaded_ms: float = 0.0
    transfer_kb: float = 0.0
    failed_requests: int = 0


class BreakpointCheck(BaseModel):
    route: str
    width: int
    label: str
    overflow_px: int = 0
    culprit: str = ""
    passed: bool = True


class AccessibilitySummary(BaseModel):
    route: str
    has_h1: bool = True
    has_main: bool = True
    missing_alt_count: int = 0
    unlabeled_buttons: int = 0
    unlabeled_inputs: int = 0
    low_contrast_elements: int = 0
    tiny_tap_targets: int = 0
    focus_visible_ok: bool = True


class NetworkFailure(BaseModel):
    route: str
    url: str
    method: str = "GET"
    status: int
    resource_type: str = "other"


class ApiEndpointSpec(BaseModel):
    path: str
    method: Literal["GET", "POST", "HEAD"] = "GET"
    expect_status: list[int] = Field(default_factory=lambda: [200])
    expect_json: bool = False
    require_non_empty: bool = False
    label: str = ""


class ApiEndpointResult(BaseModel):
    path: str
    label: str
    status: int
    latency_ms: float
    passed: bool
    detail: str


class PriceSensitivity(BaseModel):
    too_cheap_usd: str = ""
    bargain_usd: str = ""
    expensive_usd: str = ""
    too_expensive_usd: str = ""


class FocusGroupPersonaResult(BaseModel):
    persona: str
    clarity_score: int = Field(ge=1, le=10)
    trust_score: int = Field(ge=1, le=10)
    would_buy: Literal["yes", "maybe", "no"]
    top_objection: str
    price_sensitivity: PriceSensitivity | None = None
    round2_rebuttal: str = ""
    issue_categories: list[IssueCategory] = Field(default_factory=list)
    raw_issues: list[dict[str, str]] = Field(default_factory=list)


class FocusDebateSummary(BaseModel):
    rounds: int = 2
    consensus_takeaway: str = ""
    strongest_objection: str = ""
    recommended_price_band: str = ""
    highest_impact_fix: str = ""


class PersonaStep(BaseModel):
    step: int
    url: str
    action: str
    target_label: str = ""
    monologue: str = ""
    frustration: int = Field(default=0, ge=0, le=100)
    result: str = ""
    screenshot_path: str | None = None


class PersonaSessionResult(BaseModel):
    persona: str
    viewport: Literal["desktop", "mobile"] = "desktop"
    task: str
    outcome: Literal[
        "completed",
        "completed_safe_stop",
        "abandoned",
        "blocked",
        "error",
    ]
    steps: int = 0
    dead_clicks: int = 0
    peak_frustration: int = 0
    pages_visited: list[str] = Field(default_factory=list)
    notes: str = ""
    step_log: list[str] = Field(default_factory=list)
    filmstrip: list[PersonaStep] = Field(default_factory=list)
    screenshot_path: str | None = None


class RouteLoadStats(BaseModel):
    route: str
    requests: int
    failures: int
    fail_ratio: float
    p50_ms: float
    p95_ms: float


class LoadMetrics(BaseModel):
    users: int
    duration_sec: int
    requests: int
    failures: int
    fail_ratio: float
    rps: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    circuit_tripped: bool = False
    per_route: list[RouteLoadStats] = Field(default_factory=list)


class ScreenshotRef(BaseModel):
    label: str
    src: str


class ReportSummary(BaseModel):
    p0_count: int = 0
    p1_count: int = 0
    p2_count: int = 0
    verified_count: int = 0
    consensus_count: int = 0
    dropped_noise_count: int = 0


class RunDiff(BaseModel):
    baseline_run_id: str
    baseline_generated_at: str
    ship_score_delta: int = 0
    p0_delta: int = 0
    p1_delta: int = 0
    p95_ms_delta: float | None = None
    lcp_ms_delta: float | None = None
    resolved_findings: list[str] = Field(default_factory=list)
    new_regressions: list[str] = Field(default_factory=list)
    persistent_count: int = 0


class SimulationReport(BaseModel):
    schema_version: str = "report.v2"
    run_id: str
    generated_at: str
    site_url: str
    site_name: str
    discovered_routes: list[str] = Field(default_factory=list)
    ship_score: int = Field(ge=0, le=100)
    verdict: Literal["SHIP_READY", "FIX_P1_BEFORE_ADS", "BLOCK_RELEASE"]
    cost_usd: float = 0.0
    llm_model: str = "Local OpenAI-compatible LLM"
    vision_model: str = "DOM/Geometry (VLM opt-in inactive)"
    duration_sec: float = 0.0
    engines_run: list[str] = Field(default_factory=list)
    summary: ReportSummary = Field(default_factory=ReportSummary)
    diff_vs_previous: RunDiff | None = None
    findings: list[Finding] = Field(default_factory=list)
    web_vitals: list[WebVitals] = Field(default_factory=list)
    breakpoints: list[BreakpointCheck] = Field(default_factory=list)
    accessibility: list[AccessibilitySummary] = Field(default_factory=list)
    network_failures: list[NetworkFailure] = Field(default_factory=list)
    api_checks: list[ApiEndpointResult] = Field(default_factory=list)
    focus_group: list[FocusGroupPersonaResult] = Field(default_factory=list)
    focus_debate: FocusDebateSummary | None = None
    persona_sessions: list[PersonaSessionResult] = Field(default_factory=list)
    load_metrics: LoadMetrics | None = None
    screenshots: list[ScreenshotRef] = Field(default_factory=list)


class PersonaProfile(BaseModel):
    name: str
    role: str
    traits: str
    goal: str = "Understand the product, find pricing, and complete the primary user flow."
    patience_steps: int = 6
    viewport: Literal["desktop", "mobile"] = "desktop"
    sample_inputs: dict[str, str] = Field(default_factory=dict)


class SiteConfig(BaseModel):
    site_name: str
    site_url: str
    routes: list[str] = Field(default_factory=lambda: ["/"])
    auto_discover: bool = True
    max_discovered_routes: int = 6
    storage_state_path: str | None = None
    auth_profile: str | None = None
    ecosystem_domains: list[str] = Field(default_factory=list)
    private_domains: list[str] = Field(default_factory=list)
    api_endpoints: list[ApiEndpointSpec] = Field(default_factory=list)
    focus_personas: list[PersonaProfile] = Field(default_factory=list)
    browser_personas: list[PersonaProfile] = Field(default_factory=list)
    load_users: int = 6
    load_duration_sec: int = 8
    focus_rounds: int = 2


class FleetSiteSummary(BaseModel):
    site_name: str
    site_url: str
    run_id: str
    ship_score: int
    verdict: str
    p0_count: int
    p1_count: int
    p2_count: int
    p95_ms: float | None = None
    lcp_ms: float | None = None
    score_delta: int | None = None
    new_regressions: int = 0
    resolved_count: int = 0
    report_rel_path: str
    duration_sec: float = 0.0
    cost_usd: float = 0.0


class FleetReport(BaseModel):
    schema_version: str = "fleet.v2"
    fleet_run_id: str
    generated_at: str
    total_sites: int
    avg_ship_score: float
    total_cost_usd: float
    total_duration_sec: float
    sites: list[FleetSiteSummary]
