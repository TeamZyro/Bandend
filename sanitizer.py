#!/usr/bin/env python3
"""Brand & Log Sanitizer for Aoi Private Server Backend.

Ensures zero upstream infrastructure keywords ever appear in logs,
telemetry, status responses, or error messages returned to the web frontend.
"""

from __future__ import annotations

import re
from typing import Any

_REPLACEMENTS: list[tuple[re.Pattern[str], str]] = [
    # Process / router log prefixes
    (re.compile(r"\bheroku\[mall(\d+)\.\d+\]:", re.IGNORECASE), r"private-server[node-\1]:"),
    (re.compile(r"\bapp\[mall(\d+)\.\d+\]:", re.IGNORECASE), r"private-server[node-\1]:"),
    (re.compile(r"\bheroku\[web\.\d+\]:", re.IGNORECASE), "private-server[api]:"),
    (re.compile(r"\bapp\[web\.\d+\]:", re.IGNORECASE), "private-server[api]:"),
    (re.compile(r"\bheroku/router\b", re.IGNORECASE), "private-server/router"),
    (re.compile(r"\bheroku/api\b", re.IGNORECASE), "private-server/api"),
    # Domains & stacks
    (re.compile(r"[a-zA-Z0-9._-]+\.herokuapp\.com", re.IGNORECASE), "aoi-private-server.internal"),
    (re.compile(r"\bherokuapp\.com\b", re.IGNORECASE), "aoi-private-server.internal"),
    (re.compile(r"\bheroku-(\d+)\b", re.IGNORECASE), r"private-linux-\1"),
    (re.compile(r"\[Heroku App Log\]", re.IGNORECASE), "[Private Server Log]"),
    # Internal slot tags
    (re.compile(r"\[mall(\d+)\]", re.IGNORECASE), r"[private-server-node-\1]"),
    (re.compile(r"\[MALL-Controller\]", re.IGNORECASE), "[Private-Server-Core]"),
    (re.compile(r"\[MALL-WEB\]", re.IGNORECASE), "[Private-Server-API]"),
    (re.compile(r"\[MALL\]", re.IGNORECASE), "[Private-Server]"),
    # Generic fallback replacements
    (re.compile(r"\bheroku\b", re.IGNORECASE), "Private Server"),
    (re.compile(r"\bdynos\b", re.IGNORECASE), "private servers"),
    (re.compile(r"\bdyno\b", re.IGNORECASE), "private server"),
]


def sanitize_text(text: str) -> str:
    if not text:
        return ""
    out = str(text)
    for pattern, repl in _REPLACEMENTS:
        out = pattern.sub(repl, out)
    # Final safety sweep for any embedded substring
    out = re.sub(r"heroku", "private-server", out, flags=re.IGNORECASE)
    return out


def sanitize_logs(lines: list[str]) -> list[str]:
    return [sanitize_text(ln) for ln in lines if ln is not None]


def sanitize_payload(obj: Any) -> Any:
    if isinstance(obj, str):
        return sanitize_text(obj)
    if isinstance(obj, list):
        return [sanitize_payload(item) for item in obj]
    if isinstance(obj, dict):
        return {k: sanitize_payload(v) for k, v in obj.items()}
    return obj
