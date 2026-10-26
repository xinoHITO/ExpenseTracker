"""What the model must return for each receipt, plus the checks run on it."""

from __future__ import annotations

import datetime as dt
from enum import Enum

from pydantic import BaseModel, Field


class Category(str, Enum):
    groceries = "groceries"
    restaurant = "restaurant"
    transport = "transport"
    fuel = "fuel"
    health = "health"
    utilities = "utilities"
    entertainment = "entertainment"
    shopping = "shopping"
    home = "home"
    education = "education"
    travel = "travel"
    services = "services"
    other = "other"


class PaymentMethod(str, Enum):
    yape = "yape"
    plin = "plin"
    cash = "cash"
    card = "card"
    transfer = "transfer"
    other = "other"


class LineItem(BaseModel):
    description: str
    quantity: float | None = None
    unit_price: float | None = None
    amount: float


class ReceiptExtraction(BaseModel):
    """The structured output requested from the vision model."""

    merchant: str | None = Field(None, description="Store or business name")
    purchase_date: dt.date | None = Field(None, description="Date printed on the receipt")
    total: float | None = Field(None, description="Grand total actually paid")
    currency: str | None = Field(None, description="ISO 4217 code, e.g. PEN, USD")
    tax: float | None = Field(None, description="Total tax (IGV/VAT) if shown")
    category: Category = Category.other
    payment_method: str | None = Field(None, description="cash, card, yape, plin, transfer...")
    line_items: list[LineItem] = Field(default_factory=list)
    raw_text: str | None = Field(None, description="All legible text, top to bottom")
    confidence: float = Field(0.5, ge=0, le=1, description="Self-assessed confidence 0-1")


class ModelOutput(BaseModel):
    """What the model is asked to produce. The date stays as printed text and is
    parsed in code (see dates.py); everything else maps onto ReceiptExtraction."""

    merchant: str | None = None
    date_text: str | None = Field(None, description="Purchase date copied exactly as printed, e.g. 20/10/2026")
    total: float | None = Field(None, description="Grand total actually paid")
    currency: str | None = Field(None, description="ISO 4217 code, e.g. PEN, USD")
    tax: float | None = Field(None, description="Total tax (IGV/VAT) if shown")
    category: Category = Category.other
    payment_method: PaymentMethod | None = None
    line_items: list[LineItem] = Field(default_factory=list)
    raw_text: str | None = None
    confidence: float = Field(0.5, ge=0, le=1, description="Confidence 0-1 that merchant, date and total are right")


def sanity_issues(r: ReceiptExtraction, today: dt.date | None = None) -> list[str]:
    """Problems that should lower trust in an extraction. Empty means it looks fine."""
    today = today or dt.date.today()
    issues: list[str] = []

    if r.total is None:
        issues.append("no total found")
    elif r.total <= 0:
        issues.append("total is not positive")

    if r.purchase_date is None:
        issues.append("no date found")
    elif r.purchase_date > today + dt.timedelta(days=1):
        issues.append("date is in the future")
    elif r.purchase_date < today - dt.timedelta(days=365 * 2):
        issues.append("date is more than two years old")

    if not r.merchant:
        issues.append("no merchant found")

    if r.total and r.line_items:
        items_sum = sum(i.amount for i in r.line_items)
        # Allow small rounding gaps, and receipts whose items exclude tax.
        tolerance = max(0.05, 0.02 * r.total)
        candidates = [items_sum, items_sum + (r.tax or 0)]
        if all(abs(c - r.total) > tolerance for c in candidates):
            issues.append(f"line items sum to {items_sum:.2f}, total is {r.total:.2f}")

    return issues
