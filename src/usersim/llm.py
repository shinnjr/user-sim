from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx


@dataclass
class LLMConfig:
    base_url: str = os.environ.get(
        "USERSIM_LLM_BASE_URL",
        f"{os.environ.get('GPU_GATE_URL', 'http://127.0.0.1:8010').rstrip('/')}/p1/v1",
    )
    model: str = os.environ.get("USERSIM_LLM_MODEL", "Inkling-2-Mini-Unbound")
    api_key: str = os.environ.get("USERSIM_LLM_API_KEY", "local-omlx")
    timeout_sec: float = 65.0


def strip_thinking(text: str) -> str:
    """Remove reasoning <think>...</think> blocks and markdown code fences."""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    # Handle truncated unclosed <think> if model ran out of tokens mid-thought
    if "<think>" in cleaned.lower() and "{" not in cleaned.split("<think>")[-1]:
        cleaned = cleaned.split("<think>")[0]
    cleaned = cleaned.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()
    return cleaned


def extract_json_object(text: str) -> dict[str, Any]:
    """Robustly extract the first valid JSON object from LLM output."""
    cleaned = strip_thinking(text)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # Scan for balanced {...} blocks
    start = cleaned.find("{")
    while start != -1:
        depth = 0
        in_str = False
        esc = False
        for idx in range(start, len(cleaned)):
            ch = cleaned[idx]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    candidate = cleaned[start : idx + 1]
                    try:
                        parsed = json.loads(candidate)
                        if isinstance(parsed, dict):
                            return parsed
                    except json.JSONDecodeError:
                        # Minor trailing-comma repair
                        repaired = re.sub(r",\s*([}\]])", r"\1", candidate)
                        try:
                            parsed = json.loads(repaired)
                            if isinstance(parsed, dict):
                                return parsed
                        except json.JSONDecodeError:
                            break
        start = cleaned.find("{", start + 1)

    raise ValueError(f"No valid JSON object found in LLM response: {cleaned[:240]!r}")


class LocalLLMClient:
    """OpenAI-compatible local oMLX client ($0 cloud cost)."""

    def __init__(self, config: LLMConfig | None = None) -> None:
        self.config = config or LLMConfig()
        self.total_calls = 0
        self.total_tokens = 0
        self.cost_usd = 0.0

    def is_available(self) -> bool:
        try:
            resp = httpx.get(f"{self.config.base_url.rstrip('/')}/models", timeout=3.0)
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 2048,
        temperature: float = 0.1,
    ) -> dict[str, Any]:
        url = f"{self.config.base_url.rstrip('/')}/chat/completions"
        payload = {
            "model": self.config.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": max(int(max_tokens), 2048),
            "reasoning_effort": "low",
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
            "X-GPU-Priority": "1",
            "X-GPU-Caller": "hq-user-sim",
        }
        last_err: Exception | None = None
        for attempt in range(2):
            try:
                resp = httpx.post(
                    url,
                    json=payload,
                    headers=headers,
                    timeout=self.config.timeout_sec,
                )
                resp.raise_for_status()
                data = resp.json()
                self.total_calls += 1
                usage = data.get("usage") or {}
                self.total_tokens += int(usage.get("total_tokens", 0))
                content = data["choices"][0]["message"]["content"]
                return extract_json_object(content)
            except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError) as exc:
                last_err = exc
                if attempt == 0:
                    payload["messages"].append(
                        {
                            "role": "user",
                            "content": "Return ONLY a single valid minified JSON object. No markdown, no prose.",
                        }
                    )
        raise RuntimeError(f"Local oMLX JSON call failed after retries: {last_err}")
