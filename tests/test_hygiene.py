"""Repository hygiene checks for user-sim."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_repo_has_zero_dashes_and_zero_private_strings() -> None:
    banned_dashes = ("\u2014", "\u2013")
    secret_patterns = (
        re.compile(r"\x2fUsers\x2f[A-Za-z0-9._-]+"),
        re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+\b"),
        re.compile(r"\b(?:sk_live|sk_test|gho_|ghp_|xoxb-|AKIA)[A-Za-z0-9_-]{8,}\b"),
    )
    for path in ROOT.rglob("*"):
        if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for ch in banned_dashes:
            assert ch not in text, f"Banned dash {ch!r} found in {path}"
        for pat in secret_patterns:
            m = pat.search(text)
            if m is not None:
                raise AssertionError(f"Disallowed literal {m.group(0)!r} found in {path}")
