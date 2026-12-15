from __future__ import annotations

import json
from pathlib import Path

from usersim.engines.journey_oracle import run_journey_collector
from usersim.journey_canary import JourneyCanaryServer
from usersim.models import SiteConfig


def test_journey_oracle_canary_deterministic_traps_and_pass_a_isolation(tmp_path: Path) -> None:
    srv = JourneyCanaryServer()
    base_url = srv.start()
    try:
        trap_cfg = SiteConfig(
            site_name="Canary Traps",
            site_url=base_url,
            routes=["/", "/regions", "/triggers", "/sandbox", "/pricing"],
            auto_discover=False,
        )
        trap_dir = tmp_path / "traps"
        trap_rep = run_journey_collector(
            trap_cfg, trap_dir, max_depth=4, max_hops=28, include_mobile=False, delay_ms=50
        )

        # Verify physical isolation of Pass-A blind inputs (ZERO destination leakage)
        pa = json.loads((trap_dir / "pass_a_blind_inputs.json").read_text(encoding="utf-8"))
        assert len(pa["hops"]) >= 6
        forbidden_keys = {
            "to_url",
            "after_screenshot",
            "after_title",
            "after_h1",
            "after_body_excerpt",
            "after_frames",
            "deterministic_flags",
            "hop_network_failures",
        }
        for h in pa["hops"]:
            assert not (set(h.keys()) & forbidden_keys)

        all_hops = [h for j in trap_rep.journeys for h in j.hops]
        all_flag_codes = {f.code for h in all_hops for f in h.deterministic_flags}
        all_probe_codes = {f.code for p in trap_rep.interactive_probes for f in p.flags}

        # Deterministic traps 2..8 must all fire cleanly
        assert any(
            "/api/evidence/bexar-raw.pdf" in h.to_url and h.depth >= 2 and h.deterministic_flags
            for h in all_hops
        ), "Missed 3-hop dead-end raw PDF"
        assert any(
            "/parcel/4821" in h.to_url and any(f.code == "SOFT_ERROR_OR_STUB" for f in h.deterministic_flags)
            for h in all_hops
        ), "Missed generic coming-soon stub"
        assert all_probe_codes & {"SANDBOX_API_ERROR", "SANDBOX_RUNTIME_ERROR"}, "Missed broken SQL sandbox"
        assert "IFRAME_OR_SANDBOX_FAILURE" in all_flag_codes, "Missed blocked sandbox='' iframe"
        assert all_flag_codes & {"SILENT_EMPTY_FILTER", "CLAIM_COUNT_CONTRADICTION"}, "Missed silent empty filter"
        assert "SANDBOX_TEST_MODE_LEAK" in all_flag_codes, "Missed cs_test_ Stripe sandbox leak"
        assert "BACK_CONTINUITY_BREAK" in all_flag_codes, "Missed broken Back continuity"

        # Clean control must produce 0 Blocker/Confusing false positives
        clean_cfg = SiteConfig(
            site_name="Clean Control",
            site_url=f"{base_url}/clean-platform",
            routes=["/clean-platform", "/clean-platform/catalog", "/clean-platform/calculator"],
            auto_discover=False,
        )
        clean_rep = run_journey_collector(
            clean_cfg, tmp_path / "clean", max_depth=3, max_hops=14, include_mobile=False, delay_ms=50
        )
        assert clean_rep.total_hops >= 3, f"Expected real clean hops, got {clean_rep.total_hops}"
        assert clean_rep.blockers_count == 0
        assert clean_rep.confusing_count == 0
    finally:
        srv.stop()
