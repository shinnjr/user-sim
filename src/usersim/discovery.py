from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlparse

import httpx

SKIP_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".webp",
    ".ico",
    ".css",
    ".js",
    ".mjs",
    ".json",
    ".xml",
    ".pdf",
    ".zip",
    ".woff",
    ".woff2",
    ".txt",
)


def _normalize_route(base_netloc: str, raw_url: str) -> str | None:
    parsed = urlparse(raw_url)
    if parsed.scheme not in ("http", "https"):
        return None
    if parsed.netloc != base_netloc:
        return None
    path = parsed.path or "/"
    if not path.startswith("/"):
        path = f"/{path}"
    low = path.lower()
    if any(low.endswith(ext) for ext in SKIP_EXTENSIONS):
        return None
    if low.startswith(("/api/", "/_next/", "/cdn-cgi/")):
        return None
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return path


def discover_site_routes(
    base_url: str,
    seed_routes: list[str],
    max_routes: int = 6,
) -> list[str]:
    """
    Automatically discover internal HTML routes via sitemap.xml + homepage anchor links
    so redesigned sites with new pages are tested without manual YAML rewrites.
    """
    ordered: list[str] = []
    seen: set[str] = set()

    def add(route: str | None) -> None:
        if not route:
            return
        clean = route if route.startswith("/") else f"/{route}"
        if len(clean) > 1 and clean.endswith("/"):
            clean = clean.rstrip("/")
        if clean not in seen and len(ordered) < max_routes:
            seen.add(clean)
            ordered.append(clean)

    for r in seed_routes:
        add(r)

    if len(ordered) >= max_routes:
        return ordered

    parsed_base = urlparse(base_url)
    base_netloc = parsed_base.netloc
    base_clean = base_url.rstrip("/")

    with httpx.Client(follow_redirects=True, timeout=8.0) as client:
        # 1. Try sitemap.xml
        try:
            sm = client.get(f"{base_clean}/sitemap.xml")
            if sm.status_code == 200 and "<loc>" in sm.text:
                root = ET.fromstring(sm.text)
                for elem in root.iter():
                    if elem.tag.endswith("loc") and elem.text:
                        add(_normalize_route(base_netloc, elem.text.strip()))
                        if len(ordered) >= max_routes:
                            return ordered
        except (httpx.HTTPError, ET.ParseError, ValueError):
            pass

        # 2. Extract navigation links from homepage HTML
        try:
            home = client.get(f"{base_clean}/")
            if home.status_code == 200 and "text/html" in home.headers.get("content-type", ""):
                hrefs = re.findall(r'href=["\']([^"\'#]+)["\']', home.text, flags=re.IGNORECASE)
                # Prefer top-level clean routes first
                prioritized: list[str] = []
                secondary: list[str] = []
                for h in hrefs:
                    full = urljoin(f"{base_clean}/", h.strip())
                    norm = _normalize_route(base_netloc, full)
                    if not norm or norm in seen:
                        continue
                    if norm.count("/") == 1:
                        prioritized.append(norm)
                    else:
                        secondary.append(norm)
                for candidate in prioritized + secondary:
                    add(candidate)
                    if len(ordered) >= max_routes:
                        break
        except httpx.HTTPError:
            pass

    return ordered or ["/"]
