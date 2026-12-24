# SPDX-License-Identifier: AGPL-3.0-only
"""Dates (stage plan 4b.3): a date is a day number, the spreadsheet serial day (days since
30 Dec 1899), so 1 Jan 2025 is 45658 and values match spreadsheets. Text names a date in ISO form
("2025-11-13") or as day, month in words and year ("13 Nov 2025", "13 November 2025"). All-number
forms other than ISO ("11/12/2025") are not dates: day and month order differ by country.

Date attributes hold their dates as ISO text; a rule reads them as day numbers. The Rust engine
has the same parser (engine/src/dates.rs)."""

from __future__ import annotations

import datetime
import re
from typing import Optional

EPOCH = datetime.date(1899, 12, 30)
MONTHS = {m: i + 1 for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july",
                                          "august", "september", "october", "november", "december"])}
_ISO = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
_WORDS = re.compile(r"(\d{1,2})\s+([A-Za-z]+)\.?\s+(\d{4})")
_NUMERIC = re.compile(r"\d{1,4}[/.\-]\d{1,2}[/.\-]\d{1,4}")


def _month(word: str) -> Optional[int]:
    w = word.lower()
    if w in MONTHS:
        return MONTHS[w]
    if len(w) == 3:
        return next((n for m, n in MONTHS.items() if m.startswith(w)), None)
    if w == "sept":
        return 9
    return None


def parse(text: str) -> Optional[datetime.date]:
    """The date the text names, or None."""
    t = " ".join(str(text).split())
    m = _ISO.fullmatch(t)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = _WORDS.fullmatch(t)
        if not m:
            return None
        mo = _month(m.group(2))
        if mo is None:
            return None
        d, y = int(m.group(1)), int(m.group(3))
    try:
        return datetime.date(y, mo, d)
    except ValueError:
        return None


def serial(text: str) -> Optional[int]:
    """The day number of the date the text names, or None."""
    d = parse(text)
    return None if d is None else (d - EPOCH).days


def iso(text: str) -> Optional[str]:
    d = parse(text)
    return None if d is None else d.isoformat()


def ambiguous(text: str) -> bool:
    """An all-number date other than ISO (11/12/2025): refused, as its day and month order is unclear."""
    t = " ".join(str(text).split())
    return bool(_NUMERIC.fullmatch(t)) and not _ISO.fullmatch(t)


SUGGESTION = 'Write dates as "2025-11-13" or "13 Nov 2025"; all-number forms such as 11/12/2025 are refused, as day and month order differ by country.'
