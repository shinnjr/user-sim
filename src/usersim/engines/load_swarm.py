from __future__ import annotations

import csv
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from usersim.models import Finding, LoadMetrics, RouteLoadStats

LOCUSTFILE_TEMPLATE = """from locust import HttpUser, between, events, task

ROUTES = {routes!r}
STATE = {{"reqs": 0, "fails": 0, "tripped": False}}

class LandingBrowserUser(HttpUser):
    weight = 6
    wait_time = between(0.4, 1.1)

    @task
    def hit_home(self):
        self._hit(ROUTES[0])

    def _hit(self, route):
        with self.client.get(route, name=route, catch_response=True, timeout=10) as resp:
            STATE["reqs"] += 1
            if resp.status_code >= 500 or resp.status_code == 429:
                STATE["fails"] += 1
                resp.failure(f"HTTP {{resp.status_code}}")
        if STATE["reqs"] >= 20 and (STATE["fails"] / STATE["reqs"]) > 0.25 and not STATE["tripped"]:
            STATE["tripped"] = True
            if self.environment and self.environment.runner:
                self.environment.runner.quit()


class DeepResearcherUser(HttpUser):
    weight = 4
    wait_time = between(0.3, 0.9)

    @task
    def browse_all_routes(self):
        for route in ROUTES:
            with self.client.get(route, name=route, catch_response=True, timeout=10) as resp:
                STATE["reqs"] += 1
                if resp.status_code >= 500 or resp.status_code == 429:
                    STATE["fails"] += 1
                    resp.failure(f"HTTP {{resp.status_code}}")
            if STATE["reqs"] >= 20 and (STATE["fails"] / STATE["reqs"]) > 0.25 and not STATE["tripped"]:
                STATE["tripped"] = True
                if self.environment and self.environment.runner:
                    self.environment.runner.quit()
                break
"""


def _safe_float(val: str | None) -> float:
    if not val or val.strip().upper() == "N/A":
        return 0.0
    try:
        return float(val)
    except ValueError:
        return 0.0


def run_load_swarm(
    base_url: str,
    routes: list[str],
    users: int = 6,
    duration_sec: int = 8,
    allow_high_load: bool = False,
) -> tuple[LoadMetrics | None, list[Finding]]:
    """
    Weighted multi-archetype headless Locust swarm with per-route p50/p95 stats
    and a live runtime circuit breaker (auto-quits if 5xx/429 exceeds 25%).
    Constitution II safety guard caps non-localhost targets at <=10 users / <=20s.
    """
    host = urlparse(base_url).hostname or ""
    is_local = host in ("127.0.0.1", "localhost")
    if not is_local and not allow_high_load:
        users = min(users, 10)
        duration_sec = min(duration_sec, 20)

    clean_routes = [r if r.startswith("/") else f"/{r}" for r in (routes or ["/"])]
    findings: list[Finding] = []

    with tempfile.TemporaryDirectory(prefix="usersim-locust-") as tmp:
        tmp_path = Path(tmp)
        locustfile = tmp_path / "locustfile.py"
        locustfile.write_text(LOCUSTFILE_TEMPLATE.format(routes=clean_routes))
        csv_prefix = tmp_path / "swarm"

        cmd = [
            sys.executable,
            "-m",
            "locust",
            "-f",
            str(locustfile),
            "--headless",
            "--host",
            base_url.rstrip("/"),
            "-u",
            str(users),
            "-r",
            str(max(1, min(users, 5))),
            "-t",
            f"{duration_sec}s",
            "--csv",
            str(csv_prefix),
            "--only-summary",
        ]
        proc = subprocess.run(
            cmd,
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=duration_sec + 30,
        )

        stats_csv = Path(f"{csv_prefix}_stats.csv")
        if not stats_csv.exists():
            findings.append(
                Finding(
                    id="L-001",
                    engine="load",
                    category="LOAD_LATENCY_OR_ERRORS",
                    severity="INFO",
                    verification="verified",
                    title="Locust swarm failed to emit stats CSV",
                    evidence=(proc.stderr or proc.stdout)[:240],
                    remedy="Check target reachability and Locust environment.",
                    route="/",
                )
            )
            return None, findings

        agg_row: dict[str, str] | None = None
        per_route: list[RouteLoadStats] = []
        with stats_csv.open(newline="") as fh:
            for row in csv.DictReader(fh):
                name = row.get("Name", "")
                if name == "Aggregated":
                    agg_row = row
                elif name:
                    r_reqs = int(_safe_float(row.get("Request Count")))
                    r_fails = int(_safe_float(row.get("Failure Count")))
                    per_route.append(
                        RouteLoadStats(
                            route=name,
                            requests=r_reqs,
                            failures=r_fails,
                            fail_ratio=round(r_fails / r_reqs, 4) if r_reqs else 0.0,
                            p50_ms=round(_safe_float(row.get("50%")), 1),
                            p95_ms=round(_safe_float(row.get("95%")), 1),
                        )
                    )

        if not agg_row:
            return None, findings

        req_count = int(_safe_float(agg_row.get("Request Count")))
        fail_count = int(_safe_float(agg_row.get("Failure Count")))
        fail_ratio = round(fail_count / req_count, 4) if req_count > 0 else 0.0
        rps = round(_safe_float(agg_row.get("Requests/s")), 2)
        p50 = round(_safe_float(agg_row.get("50%")), 1)
        p95 = round(_safe_float(agg_row.get("95%")), 1)
        p99 = round(_safe_float(agg_row.get("99%")), 1)
        circuit_tripped = req_count >= 20 and fail_ratio > 0.25

        metrics = LoadMetrics(
            users=users,
            duration_sec=duration_sec,
            requests=req_count,
            failures=fail_count,
            fail_ratio=fail_ratio,
            rps=rps,
            p50_ms=p50,
            p95_ms=p95,
            p99_ms=p99,
            circuit_tripped=circuit_tripped,
            per_route=per_route,
        )

        if fail_ratio > 0.05:
            findings.append(
                Finding(
                    id="L-001",
                    engine="load",
                    category="LOAD_LATENCY_OR_ERRORS",
                    severity="P1",
                    verification="verified",
                    title=f"Load swarm hit {fail_ratio * 100:.1f}% error rate ({fail_count}/{req_count})",
                    evidence=f"Locust {users} users x {duration_sec}s -> {fail_count} failures, p95={p95}ms"
                    + (" [circuit breaker tripped]" if circuit_tripped else ""),
                    remedy="Inspect Cloudflare Worker/origin 5xx or 429 rate-limit thresholds.",
                    route="/",
                )
            )
        elif p95 > 1500:
            findings.append(
                Finding(
                    id="L-002",
                    engine="load",
                    category="LOAD_LATENCY_OR_ERRORS",
                    severity="P2",
                    verification="verified",
                    title=f"High tail latency under concurrent visitors (p95={p95}ms)",
                    evidence=f"Locust {users} users x {duration_sec}s -> p50={p50}ms, p95={p95}ms across {req_count} reqs",
                    remedy="Cache hot Worker reads or move heavy D1 queries behind edge caching.",
                    route="/",
                )
            )

        return metrics, findings
