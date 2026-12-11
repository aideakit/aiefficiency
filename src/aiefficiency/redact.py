"""Mask common secrets before command text or output is stored.

All patterns use bounded repetition so masking stays linear on long or adversarial output;
callers cut text to what they store before masking.
"""

from __future__ import annotations

import re

from ._lazy import lazy_pattern

_KEYWORDS = r"(?:api[_-]?key|access[_-]?key|secret|token|passw(?:or)?d|passwd|pwd|auth|credential|private[_-]?key|accountkey)"

_NAMED_SECRET = lazy_pattern(
    rf"""(?i)(?P<lead>(?:--?[\w-]{{0,30}}{_KEYWORDS}[\w-]{{0,30}}(?:=|\s+)"""
    rf"""|["']?\b[\w.-]{{0,40}}{_KEYWORDS}[\w.-]{{0,40}}["']?\s{{0,3}}(?:=|(?<!:):(?!:))\s{{0,3}}))"""
    r"""(?P<value>"(?:[^"\\\r\n]|\\.|""){1,500}"|'(?:[^'\r\n]|''){1,500}'|[^\s"',;}{]{1,500})"""
)

_AUTH = lazy_pattern(r"(?i)\b(bearer|basic)\s+([A-Za-z0-9._~+/=-]{8,2000})")

_RULES = [
    (lazy_pattern(r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----[\s\S]{0,8000}?-----END [A-Z ]{0,40}PRIVATE KEY-----"),
     "<redacted private key>"),
    # vendor key shapes
    (lazy_pattern(r"\b(?:sk-ant-|sk-|sk_live_|sk_test_|rk_live_|pk_live_)[A-Za-z0-9_-]{16,200}"), "<redacted>"),
    (lazy_pattern(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,200}"), "<redacted>"),
    (lazy_pattern(r"\bgithub_pat_[A-Za-z0-9_]{20,200}"), "<redacted>"),
    (lazy_pattern(r"\bglpat-[A-Za-z0-9_-]{16,200}"), "<redacted>"),
    (lazy_pattern(r"\bnpm_[A-Za-z0-9]{30,200}"), "<redacted>"),
    (lazy_pattern(r"\bhf_[A-Za-z0-9]{30,200}"), "<redacted>"),
    (lazy_pattern(r"\bAIza[0-9A-Za-z_-]{35}"), "<redacted>"),
    (lazy_pattern(r"\bxox[abprs]-[A-Za-z0-9-]{10,200}"), "<redacted>"),
    (lazy_pattern(r"\bAKIA[0-9A-Z]{16}\b"), "<redacted>"),
    (lazy_pattern(r"\beyJ[A-Za-z0-9_-]{10,2000}\.[A-Za-z0-9_-]{10,2000}\.[A-Za-z0-9_-]{10,2000}"), "<redacted jwt>"),
    # credentials inside URLs: scheme://user:pass@host
    (lazy_pattern(r"(\b[a-zA-Z][a-zA-Z0-9+.-]{1,20}://[^\s:/@]{1,100}:)[^\s@/]{1,200}@"), r"\1<redacted>@"),
    # Authorization headers
    (_AUTH, r"\1 <redacted>"),
    (lazy_pattern(r"(?i)(AccountKey=)[^;\s]{1,500}"), r"\1<redacted>"),
]


def named_values(command: str) -> tuple[str, ...]:
    """Literal values from labeled command arguments, used when a process prints one on its own."""
    values = [match[2] for match in _AUTH.finditer(command)]
    for match in _NAMED_SECRET.finditer(command):
        value = match["value"]
        if value.startswith(("'", '"')):
            quote = value[0]
            value = value[1:-1].replace(quote * 2, quote).replace("\\" + quote, quote)
        if value and value.lower() not in {'basic', 'bearer'}:
            values.append(value)
    return tuple(values)


def _hide_value(match: re.Match) -> str:
    first = match["value"][0]
    quote = first if first in ("'", '"') else ""
    return f"{match['lead']}{quote}<redacted>{quote}"


def redact(text: str) -> str:
    for pat, repl in _RULES:
        text = pat.sub(repl, text)
    return _NAMED_SECRET.sub(_hide_value, text)
