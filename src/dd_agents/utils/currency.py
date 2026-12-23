"""Dollar amounts in financial findings and source text."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

# A separate word must not start a compound like M&A or K-12. Attached units can precede ranges.
_DOLLAR_RE = re.compile(
    r"\$\s*(\d[\d,]*(?:\.\d+)?)"
    r"(?:(?:\s+(?![A-Za-z][&-]\w))?(?ai:(thousand|million|billion|mil|mm|mn|bn|k|m|b))\b)?"
)
_MULTIPLIERS = {
    "k": 1_000,
    "thousand": 1_000,
    "m": 1_000_000,
    "mm": 1_000_000,
    "mn": 1_000_000,
    "mil": 1_000_000,
    "million": 1_000_000,
    "b": 1_000_000_000,
    "bn": 1_000_000_000,
    "billion": 1_000_000_000,
}


def iter_dollar_amounts(text: str) -> Iterator[float]:
    """Yield dollar values in source order, including repeated mentions."""
    for match in _DOLLAR_RE.finditer(text):
        amount, suffix = match.groups()
        value = float(amount.replace(",", ""))
        yield value * _MULTIPLIERS[suffix.lower()] if suffix else value
