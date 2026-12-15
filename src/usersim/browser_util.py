"""Shared Playwright browser launcher with Chrome channel fallback."""

from __future__ import annotations

import os
from typing import Any

from playwright.sync_api import Error as PlaywrightError


def launch_chromium(playwright: Any, *, headless: bool = True) -> Any:
    channel = os.environ.get("PLAYWRIGHT_CHANNEL", "").strip()
    if channel:
        return playwright.chromium.launch(channel=channel, headless=headless)
    try:
        return playwright.chromium.launch(headless=headless)
    except PlaywrightError:
        return playwright.chromium.launch(channel="chrome", headless=headless)
