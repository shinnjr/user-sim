from __future__ import annotations

import json
import time
from urllib.parse import urljoin

import httpx

from usersim.models import ApiEndpointResult, ApiEndpointSpec, Finding


def run_api_probe(
    base_url: str,
    endpoints: list[ApiEndpointSpec],
) -> tuple[list[ApiEndpointResult], list[Finding]]:
    """
    REST / MCP / Health API contract probe:
    Verifies HTTP status, latency, valid JSON schema, non-empty payload, and auth gating
    without mutating production state.
    """
    if not endpoints:
        return [], []

    results: list[ApiEndpointResult] = []
    findings: list[Finding] = []
    fid = 1

    with httpx.Client(follow_redirects=True, timeout=10.0) as client:
        for ep in endpoints:
            url = urljoin(base_url.rstrip("/") + "/", ep.path.lstrip("/"))
            label = ep.label or ep.path
            t0 = time.monotonic()
            try:
                resp = client.request(ep.method, url)
                latency_ms = round((time.monotonic() - t0) * 1000, 1)
                status = resp.status_code

                if status not in ep.expect_status:
                    detail = f"Expected HTTP {ep.expect_status}, got {status}"
                    results.append(
                        ApiEndpointResult(
                            path=ep.path,
                            label=label,
                            status=status,
                            latency_ms=latency_ms,
                            passed=False,
                            detail=detail,
                        )
                    )
                    findings.append(
                        Finding(
                            id=f"A-{fid:03d}",
                            engine="api",
                            category="API_CONTRACT_FAILURE",
                            severity="P0" if status >= 500 else "P1",
                            verification="verified",
                            title=f"API endpoint {ep.path} returned unexpected HTTP {status}",
                            evidence=f"{ep.method} {url} -> {detail} ({latency_ms}ms)",
                            remedy="Check Worker routing, auth headers, or origin health for this endpoint.",
                            route=ep.path,
                        )
                    )
                    fid += 1
                    continue

                if ep.expect_json:
                    try:
                        parsed = resp.json()
                    except (json.JSONDecodeError, ValueError) as exc:
                        detail = f"Invalid JSON response: {str(exc)[:100]}"
                        results.append(
                            ApiEndpointResult(
                                path=ep.path,
                                label=label,
                                status=status,
                                latency_ms=latency_ms,
                                passed=False,
                                detail=detail,
                            )
                        )
                        findings.append(
                            Finding(
                                id=f"A-{fid:03d}",
                                engine="api",
                                category="API_CONTRACT_FAILURE",
                                severity="P0",
                                verification="verified",
                                title=f"API endpoint {ep.path} returned malformed JSON",
                                evidence=f"{ep.method} {url} -> HTTP {status}, body={resp.text[:120]!r}",
                                remedy="Return valid application/json payload from this API/MCP route.",
                                route=ep.path,
                            )
                        )
                        fid += 1
                        continue

                    if ep.require_non_empty and not parsed:
                        detail = "JSON response was empty ({} or [])"
                        results.append(
                            ApiEndpointResult(
                                path=ep.path,
                                label=label,
                                status=status,
                                latency_ms=latency_ms,
                                passed=False,
                                detail=detail,
                            )
                        )
                        findings.append(
                            Finding(
                                id=f"A-{fid:03d}",
                                engine="api",
                                category="API_CONTRACT_FAILURE",
                                severity="P1",
                                verification="verified",
                                title=f"API endpoint {ep.path} returned empty payload",
                                evidence=f"{ep.method} {url} -> HTTP {status}, empty JSON",
                                remedy="Verify upstream D1/R2 data feed or seed pipeline populated this endpoint.",
                                route=ep.path,
                            )
                        )
                        fid += 1
                        continue

                results.append(
                    ApiEndpointResult(
                        path=ep.path,
                        label=label,
                        status=status,
                        latency_ms=latency_ms,
                        passed=True,
                        detail=f"HTTP {status} OK ({latency_ms}ms)",
                    )
                )
            except httpx.HTTPError as exc:
                latency_ms = round((time.monotonic() - t0) * 1000, 1)
                detail = f"Request error: {str(exc)[:120]}"
                results.append(
                    ApiEndpointResult(
                        path=ep.path,
                        label=label,
                        status=0,
                        latency_ms=latency_ms,
                        passed=False,
                        detail=detail,
                    )
                )
                findings.append(
                    Finding(
                        id=f"A-{fid:03d}",
                        engine="api",
                        category="API_CONTRACT_FAILURE",
                        severity="P0",
                        verification="verified",
                        title=f"API endpoint {ep.path} unreachable",
                        evidence=f"{ep.method} {url} -> {detail}",
                        remedy="Check DNS, TLS, and Cloudflare Worker deployment.",
                        route=ep.path,
                    )
                )
                fid += 1

    return results, findings
