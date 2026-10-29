"""Turn whatever currency text the model returns ("S/.", "US$", "soles"...) into an ISO 4217 code.

Babel knows the ISO code list and each locale's symbol for a currency, so the symbols are
looked up from it instead of being listed by hand. Peruvian Spanish goes first, so "S/" is PEN,
and "$" falls through to US English, where it is the dollar.
"""

from __future__ import annotations

from functools import lru_cache

from babel.numbers import get_currency_symbol, list_currencies

LOCALES = ("es_PE", "es", "en_US")


@lru_cache(maxsize=1)
def _symbols() -> dict[str, str]:
    table: dict[str, str] = {}
    for locale in LOCALES:
        for code in sorted(list_currencies()):
            symbol = get_currency_symbol(code, locale)
            if symbol != code:  # when Babel has no symbol it returns the code itself
                table.setdefault(symbol, code)
    return table


def to_iso_code(text: str | None) -> str | None:
    """The ISO 4217 code for an ISO code or a currency symbol; None when it is neither."""
    cleaned = (text or "").strip().replace(" ", "")
    if not cleaned:
        return None
    if cleaned.upper() in list_currencies():
        return cleaned.upper()
    return _symbols().get(cleaned) or _symbols().get(cleaned.rstrip("."))
