from __future__ import annotations

import base64
import os
from pathlib import Path

import httpx

from usersim.llm import extract_json_object
from usersim.models import Finding


def vision_backend_label() -> str:
    url = os.environ.get("USERSIM_VISION_URL")
    model = os.environ.get("USERSIM_VISION_MODEL")
    if url and model:
        return f"{model} ({url})"
    return "DOM/Geometry (VLM opt-in inactive - set USERSIM_VISION_URL + USERSIM_VISION_MODEL to enable)"


def run_vision_critic(
    screenshot_path: Path | None,
    route: str,
    viewport_label: str,
) -> list[Finding]:
    """
    Optional Midscene/Magnitude-style pixel-level VLM screenshot critic.
    Activates automatically whenever `USERSIM_VISION_URL` and `USERSIM_VISION_MODEL`
    (e.g. a local oMLX Qwen2.5-VL server or opt-in cloud VLM) are configured.
    """
    url = os.environ.get("USERSIM_VISION_URL")
    model = os.environ.get("USERSIM_VISION_MODEL")
    if not url or not model or not screenshot_path or not screenshot_path.exists():
        return []

    api_key = os.environ.get("USERSIM_VISION_API_KEY", "local-vlm")
    img_b64 = base64.b64encode(screenshot_path.read_bytes()).decode("ascii")
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a senior product designer reviewing a website screenshot. "
                    "Report ONLY concrete visual defects (overlapping text, clipped CTAs, broken charts, "
                    "unreadable contrast, cluttered above-the-fold hierarchy). Return ONLY JSON: "
                    '{"issues":[{"severity":"P1"|"P2","title":"short","evidence":"visual detail","remedy":"fix"}]}'
                ),
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"Critique this {viewport_label} screenshot of {route}:"},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img_b64}"}},
                ],
            },
        ],
        "max_tokens": 900,
        "temperature": 0.1,
    }
    try:
        resp = httpx.post(
            f"{url.rstrip('/')}/chat/completions",
            json=payload,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            timeout=60.0,
        )
        resp.raise_for_status()
        raw = extract_json_object(resp.json()["choices"][0]["message"]["content"])
    except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError):
        return []

    findings: list[Finding] = []
    for idx, item in enumerate(raw.get("issues") or [], start=1):
        if not isinstance(item, dict):
            continue
        sev = str(item.get("severity", "P2")).upper()
        if sev not in ("P1", "P2"):
            sev = "P2"
        findings.append(
            Finding(
                id=f"VIS-{idx:03d}",
                engine="vision",
                category="VISUAL_DESIGN_CRITIQUE",
                severity=sev,  # type: ignore[arg-type]
                verification="verified",
                title=f"[VLM {viewport_label}] {str(item.get('title', 'Visual defect'))[:100]}",
                evidence=str(item.get("evidence", ""))[:220],
                remedy=str(item.get("remedy", "Refine layout spacing and contrast."))[:220],
                route=route,
                screenshot_path=f"screenshots/{screenshot_path.name}",
            )
        )
    return findings
