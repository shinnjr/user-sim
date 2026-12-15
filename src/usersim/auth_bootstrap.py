"""Ephemeral in-memory authentication bootstrap for protected test targets."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx


@dataclass
class EphemeralAuthSession:
    """In-memory Playwright auth material (never written to disk or reports)."""

    mode: str = "public"
    cookies: list[dict[str, Any]] = field(default_factory=list)
    extra_headers: dict[str, str] = field(default_factory=dict)
    host_scope: str = ""
    note: str = ""


def bootstrap_site_auth(site_url: str, auth_profile: str | None = None) -> EphemeralAuthSession:
    """
    Mint ephemeral in-memory authentication cookies for protected private targets
    when `auth_profile` is set and `USERSIM_AUTH_TOKEN` is present in env.
    """
    parsed = urlparse(site_url)
    host = (parsed.hostname or "").lower()
    if not auth_profile:
        return EphemeralAuthSession(mode="public", host_scope=host)

    token = os.environ.get("USERSIM_AUTH_TOKEN", "").strip()
    header_name = os.environ.get("USERSIM_AUTH_HEADER", "x-auth-token").strip() or "x-auth-token"
    if not token:
        return EphemeralAuthSession(
            mode="auth_missing_token",
            host_scope=host,
            note="USERSIM_AUTH_TOKEN not set; sweeping unauthenticated gate only.",
        )

    origin = f"{parsed.scheme}://{parsed.netloc}"
    try:
        with httpx.Client(timeout=12.0, follow_redirects=False) as client:
            resp = client.post(
                f"{origin}/auth/login",
                json={"token": token},
                headers={"Content-Type": "application/json", "Origin": origin},
            )
            if resp.status_code == 200 and resp.cookies:
                pw_cookies: list[dict[str, Any]] = [
                    {
                        "name": name,
                        "value": value,
                        "domain": host,
                        "path": "/",
                        "httpOnly": True,
                        "secure": parsed.scheme == "https",
                        "sameSite": "Lax",
                    }
                    for name, value in resp.cookies.items()
                ]
                if pw_cookies:
                    return EphemeralAuthSession(
                        mode="authenticated_cookie",
                        cookies=pw_cookies,
                        host_scope=host,
                        note="Authenticated via ephemeral in-memory session cookie (read-only).",
                    )
            probe = client.get(f"{origin}/", headers={header_name: token})
            if probe.status_code == 200:
                return EphemeralAuthSession(
                    mode="authenticated_header",
                    extra_headers={header_name: token},
                    host_scope=host,
                    note="Authenticated via ephemeral in-memory request header (read-only).",
                )
            return EphemeralAuthSession(
                mode=f"auth_rejected_http_{resp.status_code}",
                host_scope=host,
                note=f"Token rejected against live {host} (HTTP {resp.status_code}).",
            )
    except httpx.HTTPError as exc:
        return EphemeralAuthSession(
            mode="auth_network_error",
            host_scope=host,
            note=f"Auth handshake error against {host}: {exc}",
        )
