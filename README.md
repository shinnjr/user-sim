# user-sim

Two-Pass Sealed Expectation Playwright QA engine with an 8-trap adversarial blind canary, focus group debate, visual audit, and Locust load swarm.

## Why naive AI website QA fails

When an LLM clicks a button on a web app, sees HTTP 200 and some rendered content, and evaluates what happened *after* the click, it routinely rationalizes bugs: accepting a generic homepage redirect instead of a filtered detail view, ignoring a silent download trap, or missing broken mobile drawers.

`user-sim` separates **prediction** from **verification** inside `Journey Oracle`:

```mermaid
flowchart LR
  DOM["Read Viewport DOM & BEFORE Screenshot"] --> SEAL["Pass A: Seal Pre-Click Expectation<br/>(exact route, state, or answer expected)"]
  SEAL --> CLICK["Click Real Control / Form / Drawer"]
  CLICK --> AFTER["Capture AFTER Screenshot, URL, Downloads, Frames & Back State"]
  AFTER --> JUDGE{"Pass B: Strict Blind Judge<br/>(Sealed Expectation vs Reality)"}
  JUDGE -- Match --> PASS["MEETS_EXPECTATION"]
  JUDGE -- Mismatch / Trap --> FAIL["BLOCKER / CONFUSING Defect"]
```

## Key capabilities

- **Journey Oracle (`engines/journey_oracle.py`):** Deep multi-hop desktop and mobile crawler with Pass A sealed expectations, Pass B strict judging, interactive form/filter/modal probing, iframe failure detection, surprise-download detection, Back-button state continuity verification, and configurable `private_domains` firewall checks.
- **8-Trap Adversarial Blind Canary (`journey_canary.py`):** Self-contained HTTP canary containing wrong-destination links, fake empty buttons, silent downloads, broken Back state, broken iframes, dead modals, and slow hangs used to verify that the oracle catches real multi-hop traps.
- **Persona Browser & Focus Group (`engines/persona_browser.py`, `engines/focus_group.py`):** Simulated buyers running multi-round clarity, trust, and pricing debates.
- **Visual, API & Load Audits (`engines/visual_audit.py`, `api_probe.py`, `load_swarm.py`):** Core Web Vitals, 390px mobile overflow checks, JSON endpoint contracts, and Locust load testing.

## Quickstart

```bash
git clone https://github.com/shinnjr/user-sim.git
cd user-sim
pip install -e ".[dev]"
playwright install chromium

# Point at any OpenAI-compatible local or hosted model (defaults to local GPU Gate on :8010)
export USERSIM_LLM_BASE_URL="http://127.0.0.1:8010/p1/v1"
export USERSIM_LLM_MODEL="your-local-model"

# Run the 8-trap adversarial canary benchmark
python3 -m unittest tests.test_journey_oracle
```

See `examples/acme.yaml` and `examples/fleet.example.yaml` to configure targets and optional `private_domains` boundary rules.

## Verification

```bash
PYTHONPATH=src pytest -v
```

## License

All Rights Reserved (Source-Available, View-Only). See [LICENSE](LICENSE).
