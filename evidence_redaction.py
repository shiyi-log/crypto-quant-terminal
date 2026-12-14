"""Shared credential redaction for stored evidence text."""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

_URL = re.compile(r"https?://[^\s<>\"']+", re.I)


def scrub_text(value: str) -> str:
    """Remove credential carriers and sensitive URL components from evidence text."""
    def url(match):
        parts = urlsplit(match.group())
        # Never retain signed query strings, userinfo or URL fragments.
        return urlunsplit((parts.scheme, parts.hostname or "", parts.path, "", ""))
    value = _URL.sub(url, value)
    value = re.sub(r"(?i)\b(bearer|basic)\s+\S+", r"\1 [redacted]", value)
    value = re.sub(r'''(?i)(["']?(?:api.?key|secret|signature|token|password|authorization)["']?\s*[=:]\s*)(?:["'][^"']*["']|[^\s&,;}]+)''',
                   r"\1[redacted]", value)
    return value
