"""Turn the date text printed on a receipt (or typed by the user) into a date.

Small vision models read dates fine but often mangle the *conversion*, so the
model only copies the date as printed and dateparser normalizes it. Day-first
is assumed (Peru, most of the world); dateparser falls back to month-first when
day-first is impossible (e.g. 10/20/2026). Spanish and English are understood.
"""

from __future__ import annotations

import datetime as dt
import re

import dateparser
from dateparser.search import search_dates

LANGUAGES = ["es", "en"]
LONG_TEXT = 40  # longer than this is a whole transcription, not just a date


ISO = re.compile(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)")


def _settings(today: dt.date, order: str) -> dict:
    return {
        "DATE_ORDER": order,
        "PREFER_DAY_OF_MONTH": "first",
        "PREFER_DATES_FROM": "past",
        "RELATIVE_BASE": dt.datetime.combine(today, dt.time(12)),
        "REQUIRE_PARTS": ["day", "month"],
    }


def _parse(text: str, today: dt.date, order: str) -> dt.date | None:
    settings = _settings(today, order)
    if len(text) <= LONG_TEXT:
        if parsed := dateparser.parse(text, languages=LANGUAGES, settings=settings):
            return parsed.date()
    # A label ("Fecha: 03/11/25 12:00") or a whole transcription: take the first date-like piece.
    for found, parsed in search_dates(text, languages=LANGUAGES, settings=settings) or []:
        if any(ch.isdigit() for ch in found):
            return parsed.date()
    return None


def parse_receipt_date(text: str | None, today: dt.date | None = None) -> dt.date | None:
    """Best-effort parse. Returns None when nothing plausible is found."""
    if not text or not text.strip():
        return None
    today = today or dt.date.today()
    text = text.strip()

    if m := ISO.search(text):  # 2026-10-20: dateparser's day-first order would misread it
        try:
            return dt.date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            return None

    latest = today + dt.timedelta(days=1)
    first = _parse(text, today, "DMY")
    if first is not None and first <= latest:
        return first
    # Day-first failed or landed in the future: try month-first (10/20/2026).
    second = _parse(text, today, "MDY")
    if second is not None and second <= latest:
        return second
    return first or second
