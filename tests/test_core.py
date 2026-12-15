from __future__ import annotations

import json
from pathlib import Path

from usersim.consensus import merge_and_filter_findings, score_report
from usersim.engines.load_swarm import _safe_float
from usersim.llm import extract_json_object, strip_thinking
from usersim.models import Finding, SimulationReport

PROTO_DIR = Path(__file__).resolve().parents[1] / "prototype"


def test_strip_thinking_and_extract_json() -> None:
    raw = """<think>Let me carefully analyze this page... {"fake": true</think>
    Here is my JSON:
    ```json
    {"clarity_score": 8, "trust_score": 7, "would_buy": "yes", "issues": [],}
    ```
    """
    assert "<think>" not in strip_thinking(raw)
    parsed = extract_json_object(raw)
    assert parsed["clarity_score"] == 8
    assert parsed["would_buy"] == "yes"


def test_consensus_drops_single_persona_noise_and_promotes_agreed() -> None:
    det = [
        Finding(
            id="V-001",
            engine="visual",
            category="JS_RUNTIME_ERROR",
            severity="P0",
            verification="verified",
            title="Uncaught TypeError",
            evidence="TypeError",
            remedy="Fix null guard",
            route="/",
        )
    ]
    subj = [
        Finding(
            id="FG-001",
            engine="focus",
            category="HIDDEN_PRICING",
            severity="P1",
            verification="single",
            agreed_personas=1,
            title="Pricing hidden",
            evidence="[Persona A] No price shown",
            remedy="Show price",
            route="/",
        ),
        Finding(
            id="FG-002",
            engine="focus",
            category="HIDDEN_PRICING",
            severity="P2",
            verification="single",
            agreed_personas=1,
            title="Cannot find dollar amount",
            evidence="[Persona B] Missing pricing table",
            remedy="Show price",
            route="/",
        ),
        Finding(
            id="FG-003",
            engine="focus",
            category="OTHER",
            severity="P2",
            verification="single",
            agreed_personas=1,
            title="Random one-off nit",
            evidence="[Persona C] Dislikes blue",
            remedy="Ignore",
            route="/",
        ),
    ]
    merged, dropped = merge_and_filter_findings(det, subj, min_consensus=2)
    assert dropped == 1
    assert len(merged) == 2
    assert merged[0].verification == "verified"
    assert merged[1].verification == "consensus"
    assert merged[1].agreed_personas == 2
    # Lower severity kept on disagreement (P1 vs P2 -> P2)
    assert merged[1].severity == "P2"

    score, verdict, summary = score_report(merged, dropped)
    assert verdict == "BLOCK_RELEASE"
    assert summary.p0_count == 1
    assert summary.dropped_noise_count == 1
    assert score < 100


def test_replica_prototype_seed_and_controls_contract() -> None:
    seed = json.loads((PROTO_DIR / "seed-data.json").read_text(encoding="utf-8"))
    controls = json.loads((PROTO_DIR / "public/controls.replica.json").read_text(encoding="utf-8"))
    assert controls["version"] == 1
    scenario_ctrl = next(c for c in controls["controls"] if c["id"] == "scenario")
    for opt in scenario_ctrl["options"]:
        assert opt in seed["scenarios"]
        # Validate every seed scenario against the live report.v1.json Pydantic contract!
        SimulationReport.model_validate(seed["scenarios"][opt])


def test_load_swarm_safe_float_handles_na() -> None:
    assert _safe_float("N/A") == 0.0
    assert _safe_float("") == 0.0
    assert _safe_float(None) == 0.0
    assert _safe_float("42.5") == 42.5
