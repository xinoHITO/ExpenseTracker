"""Turn the date text printed on a receipt into a date, in code.

Small vision models read dates fine but often mangle the *conversion* (day/month
order, two-digit years, month names). So the model only copies the date as
printed, and this module normalizes it. Day-first is assumed (Peru, most of
the world), falling back to month-first when day-first would be in the future.
"""

from __future__ import annotations

import datetime as dt
import re

MONTHS = {
    "jan": 1, "ene": 1, "enero": 1, "january": 1,
    "feb": 2, "febrero": 2, "february": 2,
    "mar": 3, "marzo": 3, "march": 3,
    "apr": 4, "abr": 4, "abril": 4, "april": 4,
    "may": 5, "mayo": 5,
    "jun": 6, "junio": 6, "june": 6,
    "jul": 7, "julio": 7, "july": 7,
    "aug": 8, "ago": 8, "agosto": 8, "august": 8,
    "sep": 9, "set": 9, "sept": 9, "septiembre": 9, "setiembre": 9, "september": 9,
    "oct": 10, "octubre": 10, "october": 10,
    "nov": 11, "noviembre": 11, "november": 11,
    "dec": 12, "dic": 12, "diciembre": 12, "december": 12,
}

_NUMERIC = re.compile(r"(?<!\d)(\d{1,4})\s*[/.\-]\s*(\d{1,2})\s*[/.\-]\s*(\d{1,4})(?!\d)")
_NAMED = re.compile(r"(?<!\d)(\d{1,2})\s*(?:de\s+)?([a-záéíóú]{3,10})\.?,?\s*(?:de\s+)?(\d{2,4})(?!\d)", re.I)
_NAMED_US = re.compile(r"([a-z]{3,10})\.?\s+(\d{1,2}),?\s+(\d{2,4})(?!\d)", re.I)


def _year(y: int, today: dt.date) -> int:
    if y >= 100:
        return y
    # Two-digit year: pick the century that lands closest to today, not in the far future.
    year = 2000 + y
    return year if year <= today.year + 1 else year - 100


def _make(y: int, m: int, d: int, today: dt.date) -> dt.date | None:
    try:
        return dt.date(_year(y, today), m, d)
    except ValueError:
        return None


def parse_receipt_date(text: str | None, today: dt.date | None = None) -> dt.date | None:
    """Best-effort parse. Returns None when nothing plausible is found."""
    if not text:
        return None
    today = today or dt.date.today()
    text = text.strip()

    if m := _NUMERIC.search(text):
        a, b, c = (int(x) for x in m.groups())
        if len(m.group(1)) == 4:  # 2026-10-20 (ISO-like): year first
            return _make(a, b, c, today)
        # a/b/c with year last: day-first, else month-first if day-first is in the future
        first = _make(c, b, a, today)
        if first and first <= today + dt.timedelta(days=1):
            return first
        second = _make(c, a, b, today)
        if second and second <= today + dt.timedelta(days=1):
            return second
        return first or second

    if m := _NAMED.search(text):
        month = MONTHS.get(m.group(2).lower())
        if month:
            return _make(int(m.group(3)), month, int(m.group(1)), today)

    if m := _NAMED_US.search(text):
        month = MONTHS.get(m.group(1).lower())
        if month:
            return _make(int(m.group(3)), month, int(m.group(2)), today)

    return None
