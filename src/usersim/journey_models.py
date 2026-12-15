from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

OracleVerdictKind = Literal[
    "MEETS_EXPECTATION",
    "QUESTION_MARK",
    "ILLOGICAL_DESTINATION",
    "MISSING_EXPECTED_INFO",
    "SANDBOX_OR_INTERACTIVE_BROKEN",
    "DEAD_END_OR_BROKEN",
]

OracleSeverity = Literal["BLOCKER", "CONFUSING", "POLISH", "OK"]

RootCauseBucket = Literal[
    "WRONG_DESTINATION",
    "MISSING_INFO",
    "SHALLOW_DRILLDOWN",
    "SANDBOX_ISSUE",
    "EMBED_OR_FRAME",
    "BROKEN_INTERACTION",
    "ILLOGICAL_FLOW",
    "COPY_OR_JARGON",
    "BACK_NAVIGATION",
    "INFRA_OR_LATENCY",
    "NONE",
]


class ControlCandidate(BaseModel):
    control_id: str
    label: str
    tag: str
    role: str = ""
    href: str = ""
    region: str = "main"
    card_context: str = ""
    pattern_key: str = ""
    selector_hint: str = ""
    dom_index: int = 0
    in_modal: bool = False
    bbox: dict[str, float] = Field(default_factory=dict)
    safety: Literal["safe", "checkout_probe", "skip_destructive"] = "safe"
    is_external: bool = False


class FrameSnapshot(BaseModel):
    frame_url: str = ""
    src_attr: str = ""
    sandbox_attr: str | None = None
    width: float = 0.0
    height: float = 0.0
    http_status: int | None = None
    body_chars: int = 0
    text_excerpt: str = ""
    has_media_or_pdf: bool = False
    is_blank: bool = False
    has_error: bool = False
    error_reason: str = ""


class DeterministicFlag(BaseModel):
    code: str
    severity: Literal["BLOCKER", "CONFUSING", "POLISH"]
    title: str
    detail: str
    evidence: str = ""


class InteractiveProbeResult(BaseModel):
    probe_id: str
    route: str
    url: str
    widget_type: Literal["sandbox_query", "search_input", "select_filter", "tool_action", "map_canvas", "iframe_embed"]
    label: str
    action_taken: str
    api_statuses: list[dict[str, Any]] = Field(default_factory=list)
    latency_ms: float = 0.0
    before_excerpt: str = ""
    after_excerpt: str = ""
    screenshot_before: str | None = None
    screenshot_after: str | None = None
    console_errors: list[str] = Field(default_factory=list)
    passed: bool = True
    flags: list[DeterministicFlag] = Field(default_factory=list)
    detail: str = ""


class SealedExpectation(BaseModel):
    hop_id: str
    expected_destination: str
    expected_specific_info: str
    expected_next_drilldowns: str = ""
    would_raise_question_mark: str


class JudgeVerdict(BaseModel):
    hop_id: str
    verdict: OracleVerdictKind = "MEETS_EXPECTATION"
    coherence_score: int = Field(default=100, ge=0, le=100)
    severity: OracleSeverity = "OK"
    root_cause_bucket: RootCauseBucket = "NONE"
    expected_summary: str = ""
    actual_summary: str = ""
    plain_english_issue: str = ""
    why_question_mark: str = ""


class BackCheckResult(BaseModel):
    method: Literal["close_modal", "browser_back", "not_applicable"] = "not_applicable"
    returned_to_url: str = ""
    expected_parent_url: str = ""
    http_status: int | None = None
    passed: bool = True
    detail: str = ""
    screenshot_after_back: str | None = None


class JourneyHop(BaseModel):
    hop_id: str
    journey_id: str
    depth: int
    viewport: Literal["desktop", "mobile"] = "desktop"
    trail: list[str] = Field(default_factory=list)
    from_url: str
    from_title: str = ""
    from_h1: str = ""
    from_context_excerpt: str = ""
    control: ControlCandidate
    action_type: Literal["click", "checkout_probe", "back"] = "click"
    to_url: str = ""
    http_status: int | None = None
    latency_ms: float = 0.0
    url_changed: bool = False
    opened_new_tab: bool = False
    dom_delta_chars: int = 0
    modal_opened: bool = False
    modal_text_excerpt: str = ""
    download_info: dict[str, Any] | None = None
    checkout_intercept: dict[str, Any] | None = None
    before_screenshot: str | None = None
    after_screenshot: str | None = None
    after_title: str = ""
    after_h1: str = ""
    after_headings: list[str] = Field(default_factory=list)
    after_body_excerpt: str = ""
    after_item_counts: dict[str, int] = Field(default_factory=dict)
    after_frames: list[FrameSnapshot] = Field(default_factory=list)
    hop_console_errors: list[str] = Field(default_factory=list)
    hop_network_failures: list[dict[str, Any]] = Field(default_factory=list)
    deterministic_flags: list[DeterministicFlag] = Field(default_factory=list)
    back_check: BackCheckResult | None = None
    sealed_expectation: SealedExpectation | None = None
    judge_verdict: JudgeVerdict | None = None


class JourneyChain(BaseModel):
    journey_id: str
    title: str
    viewport: Literal["desktop", "mobile"] = "desktop"
    entry_url: str
    max_depth_reached: int = 0
    hops: list[JourneyHop] = Field(default_factory=list)
    chain_coherence_score: int = 100
    chain_summary: str = ""
    chain_question_marks: list[str] = Field(default_factory=list)


class CrossSiteCheck(BaseModel):
    source_url: str
    link_label: str
    target_url: str
    http_status: int | None = None
    final_url: str = ""
    passed: bool = True
    detail: str = ""


class SiteJourneyReport(BaseModel):
    schema_version: str = "journey_oracle.v1"
    site_name: str
    site_url: str
    slug: str
    generated_at: str
    auth_mode: str = "public"
    duration_sec: float = 0.0
    routes_visited: list[str] = Field(default_factory=list)
    total_hops: int = 0
    max_depth_reached: int = 0
    coherence_score: int = 100
    blockers_count: int = 0
    confusing_count: int = 0
    polish_count: int = 0
    deterministic_flags_count: int = 0
    oracle_judged_count: int = 0
    entry_screenshots: list[dict[str, str]] = Field(default_factory=list)
    journeys: list[JourneyChain] = Field(default_factory=list)
    interactive_probes: list[InteractiveProbeResult] = Field(default_factory=list)
    cross_site_checks: list[CrossSiteCheck] = Field(default_factory=list)
    brand_firewall_flags: list[DeterministicFlag] = Field(default_factory=list)
    executive_summary: str = ""
    top_issues: list[dict[str, Any]] = Field(default_factory=list)


class FleetJourneySummary(BaseModel):
    schema_version: str = "fleet_journey.v1"
    run_id: str
    generated_at: str
    total_sites: int
    total_hops: int
    avg_coherence_score: float
    total_blockers: int
    total_confusing: int
    total_polish: int
    total_duration_sec: float
    sites: list[dict[str, Any]] = Field(default_factory=list)
