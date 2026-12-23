"""Dollar amounts in financial findings and source text."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

_MULTIPLIERS = {
    "k": 1_000,
    "thousand": 1_000,
    "m": 1_000_000,
    "mm": 1_000_000,
    "mn": 1_000_000,
    "mln": 1_000_000,
    "mil": 1_000_000,
    "million": 1_000_000,
    "b": 1_000_000_000,
    "bn": 1_000_000_000,
    "bln": 1_000_000_000,
    "billion": 1_000_000_000,
}
_NUMBER = r"\d[\d,]*(?:\.\d+)?"
_SUFFIX = rf"(?ai:{'|'.join(_MULTIPLIERS)})\b"
_DOLLAR_RE = re.compile(rf"\$\s*({_NUMBER})(?:\s*({_SUFFIX}))?")
_COMPOUND = re.compile(r"[A-Za-z][&-]\w")
_RANGE_END = re.compile(rf"-{_NUMBER}\s*{_SUFFIX}")


def iter_dollar_amounts(text: str) -> Iterator[float]:
    """Yield dollar values in source order, including repeated mentions."""
    for match in _DOLLAR_RE.finditer(text):
        amount, suffix = match.groups()
        value = float(amount.replace(",", ""))
        if suffix:
            # A spaced unit may start a compound (M&A, K-12) or a range ($5 M-10 M).
            start = match.start(2)
            if start > match.end(1) and _COMPOUND.match(text, start) and not _RANGE_END.match(text, match.end()):
                suffix = None
        yield value * _MULTIPLIERS[suffix.lower()] if suffix else value
