"""Receipt extraction with a local vision-language model served by Ollama."""

from __future__ import annotations

import base64
import datetime as dt
import json
import logging
from dataclasses import dataclass, field

import httpx
from pydantic import ValidationError

from .schema import Category,PaymentMethod, ReceiptExtraction, sanity_issues

log = logging.getLogger(__name__)

PROMPT = """You read photos of purchase receipts and return their data as JSON.

Rules:
- Use only what is printed on the receipt. Use null for anything you cannot read.
- "total" is the final amount paid (after tax and discounts), as a number.
- "purchase_date" uses YYYY-MM-DD. Look for the date near the texts "Fecha" or "Fecha y hora". Yape and plin receipts use this date format "23 Oct 2026" or "23 oct 2026". If you don't find it at all try to read it from raw_text after you extract text for it.
- "currency" is an ISO 4217 code. "S/" means PEN. If no currency is shown, use {default_currency}.
- "tax" is the total tax line (IGV, VAT, IVA) if printed.
- "payment_method" is one of: {payment_methods}
- "category" must be one of: {categories}.
- "line_items" lists each purchased item with its line amount.
- "raw_text" is all the legible text, top to bottom.
- "confidence" is how sure you are, from 0 to 1, that merchant, date and total are correct.
{hint}"""


class ExtractionError(Exception):
    pass


@dataclass
class ExtractionResult:
    receipt: ReceiptExtraction
    issues: list[str] = field(default_factory=list)
    model: str = ""

    @property
    def needs_review(self) -> bool:
        return bool(self.issues)


class OllamaExtractor:
    def __init__(
        self,
        base_url: str,
        model: str,
        keep_alive: str = "10m",
        timeout: float = 240.0,
        default_currency: str = "PEN",
        review_threshold: float = 0.6,
        client: httpx.Client | None = None,
    ):
        self.model = model
        self.keep_alive = keep_alive
        self.default_currency = default_currency
        self.review_threshold = review_threshold
        self._http = client or httpx.Client(base_url=base_url, timeout=timeout)

    def _prompt(self, caption: str | None) -> str:
        hint = f'\nThe sender added this note, which may name the category: "{caption}"' if caption else ""
        return PROMPT.format(
            default_currency=self.default_currency,
            categories=", ".join(c.value for c in Category),
            payment_methods= ", ".join(c.value for c in PaymentMethod),
            hint=hint,
        )

    def _ask(self, image_b64: str, prompt: str) -> str:
        resp = self._http.post(
            "/api/chat",
            json={
                "model": self.model,
                "messages": [{"role": "user", "content": prompt, "images": [image_b64]}],
                # Structured outputs: Ollama constrains decoding to this schema.
                "format": ReceiptExtraction.model_json_schema(),
                "stream": False,
                "keep_alive": self.keep_alive,
                "options": {"temperature": 0},
            },
        )
        resp.raise_for_status()
        return resp.json()["message"]["content"]

    def extract(self, image: bytes, caption: str | None = None, today: dt.date | None = None) -> ExtractionResult:
        image_b64 = base64.b64encode(image).decode()
        prompt = self._prompt(caption)
        last_error: Exception | None = None

        # One retry on invalid output; constrained decoding makes this rare.
        for attempt in range(2):
            content = self._ask(image_b64, prompt)
            try:
                receipt = ReceiptExtraction.model_validate(json.loads(content))
                break
            except (json.JSONDecodeError, ValidationError) as exc:
                log.warning("invalid model output (attempt %d): %s", attempt + 1, exc)
                last_error = exc
        else:
            raise ExtractionError(f"model returned invalid JSON twice: {last_error}")

        if not receipt.currency:
            receipt.currency = self.default_currency
        receipt.currency = receipt.currency.upper()

        issues = sanity_issues(receipt, today=today)
        if receipt.confidence < self.review_threshold:
            issues.append(f"low model confidence ({receipt.confidence:.2f})")
        return ExtractionResult(receipt=receipt, issues=issues, model=self.model)
