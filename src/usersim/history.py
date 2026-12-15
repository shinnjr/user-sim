from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from usersim.models import Finding, RunDiff, SimulationReport


def _finding_fingerprint(f: Finding) -> str:
    return f"{f.engine}|{f.category}|{f.route}|{f.title.split(' (')[0].strip().lower()}"


def compute_diff(baseline: SimulationReport, current: SimulationReport) -> RunDiff:
    """Compute exact score, finding, latency, and Core Web Vitals deltas between two runs."""
    base_map = {_finding_fingerprint(f): f for f in baseline.findings}
    curr_map = {_finding_fingerprint(f): f for f in current.findings}

    resolved = [f"[{f.severity}] {f.title} ({f.route})" for k, f in base_map.items() if k not in curr_map]
    new_regs = [f"[{f.severity}] {f.title} ({f.route})" for k, f in curr_map.items() if k not in base_map]
    persistent = sum(1 for k in curr_map if k in base_map)

    p95_delta: float | None = None
    if baseline.load_metrics and current.load_metrics:
        p95_delta = round(current.load_metrics.p95_ms - baseline.load_metrics.p95_ms, 1)

    lcp_delta: float | None = None
    if baseline.web_vitals and current.web_vitals:
        base_lcp = max((w.lcp_ms for w in baseline.web_vitals), default=0.0)
        curr_lcp = max((w.lcp_ms for w in current.web_vitals), default=0.0)
        if base_lcp > 0 or curr_lcp > 0:
            lcp_delta = round(curr_lcp - base_lcp, 1)

    return RunDiff(
        baseline_run_id=baseline.run_id,
        baseline_generated_at=baseline.generated_at,
        ship_score_delta=current.ship_score - baseline.ship_score,
        p0_delta=current.summary.p0_count - baseline.summary.p0_count,
        p1_delta=current.summary.p1_count - baseline.summary.p1_count,
        p95_ms_delta=p95_delta,
        lcp_ms_delta=lcp_delta,
        resolved_findings=resolved,
        new_regressions=new_regs,
        persistent_count=persistent,
    )


class HistoryStore:
    """Persistent SQLite history of simulation runs for before/after regression diffing."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.db_path))

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    site_url TEXT NOT NULL,
                    site_name TEXT NOT NULL,
                    generated_at TEXT NOT NULL,
                    ship_score INTEGER NOT NULL,
                    verdict TEXT NOT NULL,
                    p0_count INTEGER NOT NULL,
                    p1_count INTEGER NOT NULL,
                    p95_ms REAL,
                    lcp_ms REAL,
                    report_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_runs_site_time ON runs(site_url, generated_at DESC)"
            )

    def get_latest_for_site(self, site_url: str, exclude_run_id: str | None = None) -> SimulationReport | None:
        norm = site_url.rstrip("/")
        with self._connect() as conn:
            if exclude_run_id:
                row = conn.execute(
                    "SELECT report_json FROM runs WHERE site_url = ? AND run_id != ? "
                    "ORDER BY generated_at DESC LIMIT 1",
                    (norm, exclude_run_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT report_json FROM runs WHERE site_url = ? "
                    "ORDER BY generated_at DESC LIMIT 1",
                    (norm,),
                ).fetchone()
        if not row:
            return None
        return SimulationReport.model_validate(json.loads(row[0]))

    def save_run(self, report: SimulationReport) -> None:
        norm = report.site_url.rstrip("/")
        p95 = report.load_metrics.p95_ms if report.load_metrics else None
        lcp = max((w.lcp_ms for w in report.web_vitals), default=None) if report.web_vitals else None
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO runs
                (run_id, site_url, site_name, generated_at, ship_score, verdict,
                 p0_count, p1_count, p95_ms, lcp_ms, report_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report.run_id,
                    norm,
                    report.site_name,
                    report.generated_at,
                    report.ship_score,
                    report.verdict,
                    report.summary.p0_count,
                    report.summary.p1_count,
                    p95,
                    lcp,
                    report.model_dump_json(),
                ),
            )

    def list_recent(self, limit: int = 20) -> list[dict[str, object]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT run_id, site_name, site_url, generated_at, ship_score, verdict, p0_count, p1_count "
                "FROM runs ORDER BY generated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "run_id": r[0],
                "site_name": r[1],
                "site_url": r[2],
                "generated_at": r[3],
                "ship_score": r[4],
                "verdict": r[5],
                "p0_count": r[6],
                "p1_count": r[7],
            }
            for r in rows
        ]
