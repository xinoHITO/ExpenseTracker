"""The /mes report: which month was asked for, and the text that answers it."""

from __future__ import annotations

import datetime as dt
import html
from decimal import Decimal

import dateparser

MONTHS = [
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
]  # fmt: skip


def _month_number(token: str) -> int | None:
    if token.isdigit():
        return int(token) if 1 <= int(token) <= 12 else None
    # dateparser knows month names (Spanish and English, full or abbreviated) but not a bare
    # month, so ask it for a whole date and keep only the month. Words like "ayer" fail this.
    parsed = dateparser.parse(f"1 {token} 2000", languages=["es", "en"], settings={"DATE_ORDER": "DMY"})
    if parsed is not None and (parsed.year, parsed.day) == (2000, 1):
        return parsed.month
    return None


def parse_month_arg(args: str, today: dt.date) -> tuple[int, int] | None:
    """(year, month) for "", "9", "septiembre", "sep 2025" or "9 2025"; None if unreadable.

    A month with no year means the most recent such month that is not in the future.
    """
    tokens = args.split()
    if not tokens:
        return today.year, today.month
    year = None
    if len(tokens) > 1 and tokens[-1].isdigit() and len(tokens[-1]) == 4:
        year = int(tokens.pop())
    if len(tokens) != 1:
        return None
    month = _month_number(tokens[0].lower().rstrip("."))
    if month is None:
        return None
    if year is None:
        year = today.year if month <= today.month else today.year - 1
    return (year, month) if 2000 <= year <= 2100 else None


def format_month_report(
    year: int,
    month: int,
    rows: list[tuple[str, str, Decimal, int]],
    to_review: int = 0,
    undated: int = 0,
) -> str:
    """rows are (category, currency, total, count), as ExpenseStore.month_summary returns them."""
    title = f"📊 <b>{MONTHS[month - 1].capitalize()} {year}</b>"
    lines = [title]
    if not rows:
        lines.append(f"\nSin gastos en {MONTHS[month - 1]} {year}.")
    by_currency: dict[str, list[tuple[str, Decimal, int]]] = {}
    for category, currency, total, count in rows:
        by_currency.setdefault(currency or "?", []).append((category, total, count))
    for currency, items in by_currency.items():  # rows come sorted by amount, so the biggest currency block is first
        grand = sum((t for _, t, _ in items), Decimal(0))
        count = sum(n for _, _, n in items)
        lines.append(f"\n💰 <b>{currency} {grand:,.2f}</b> · {count} {'gasto' if count == 1 else 'gastos'}")
        for category, total, n in items:
            share = round(total / grand * 100) if grand else 0
            lines.append(f"{html.escape(category)}      {currency} {total:,.2f} ({share}%) · {n}")
    if to_review:
        lines.append(f"\n⚠️ {to_review} por revisar")
    if undated:
        lines.append(f"ℹ️ {undated} sin fecha, no incluidos")
    return "\n".join(lines)
