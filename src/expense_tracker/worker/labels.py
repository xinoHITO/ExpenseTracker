"""Spanish labels for the values stored in English (enum values stay English in the database)."""

CATEGORY = {
    "groceries": "supermercado",
    "restaurant": "restaurante",
    "transport": "transporte",
    "fuel": "combustible",
    "health": "salud",
    "utilities": "servicios básicos",
    "entertainment": "entretenimiento",
    "shopping": "compras",
    "home": "hogar",
    "education": "educación",
    "travel": "viajes",
    "services": "servicios",
    "other": "otros",
}

PAYMENT = {
    "yape": "Yape",
    "plin": "Plin",
    "cash": "efectivo",
    "card": "tarjeta",
    "transfer": "transferencia",
    "other": "otro",
}


def category(value: str | None) -> str:
    return CATEGORY.get(value or "", value or "")


def payment(value: str | None) -> str:
    return PAYMENT.get(value or "", value or "sin dato")
