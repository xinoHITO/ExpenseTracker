"""Receipt extraction with local models served by Ollama.

Two steps by default, because small models do each job better on its own:
  1. a vision model transcribes the receipt to plain text;
  2. a text model turns that text into structured JSON.
The date is copied as printed and parsed in code (dates.py). Step 2 can use the
same model as step 1 (no extra memory) or a separate small text model.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import logging
from dataclasses import dataclass, field

import httpx
from pydantic import ValidationError

from .dates import parse_receipt_date
from .schema import Category, ModelOutput, PaymentMethod, ReceiptExtraction, sanity_issues

log = logging.getLogger(__name__)

RULES = """Rules:
- Use only what is on the receipt. Use null for anything you cannot find.
- "merchant" is the business name.
- "date_text" is the purchase date copied EXACTLY as printed (for example "20/10/2026" or "20 oct 2026"). Do not reformat or convert it. Look for it near the texts "Fecha" or "Fecha y hora". Yape and Plin receipts print it like "23 Oct 2026" or "23 oct 2026". Ignore due dates and print times.
- "total" is the final amount paid (after tax and discounts), as a number.
- "currency" is an ISO 4217 code. "S/" means PEN. If none is shown, use {default_currency}.
- "tax" is the total tax line (IGV, VAT, IVA) if printed.
- "payment_method" is one of: {payment_methods}.
- "category" must be one of: {categories}.
{items_rule}
- "confidence" is how sure you are, from 0 to 1, that merchant, date and total are correct.
{hint}"""

VISION_PROMPT = """Transcribe all the text on this receipt, exactly as printed, line by line from top to bottom.
Keep numbers, dates, prices and currency symbols exactly as they appear. Do not summarize, translate or add anything.
Output only the transcribed text."""

TEXT_PROMPT = """Below is the transcribed text of a purchase receipt. Extract its data as JSON.

""" + RULES + """

Receipt text:
\"\"\"
{text}
\"\"\""""

SINGLE_PROMPT = """You read photos of purchase receipts and return their data as JSON.

""" + RULES + """
- "raw_text" is all the legible text, top to bottom."""


class ExtractionError(Exception):
    pass


@dataclass
class CallUsage:
    """Token counts Ollama reports for one model call."""

    step: str  # "transcribe", "structure" or "single"
    model: str
    prompt_tokens: int | None  # includes the image tokens
    output_tokens: int | None
    done_reason: str | None  # "stop" is normal; "length" means the context or limit ran out

    def __str__(self) -> str:
        return (
            f"{self.step} ({self.model}): prompt {self.prompt_tokens} tokens, "
            f"output {self.output_tokens} tokens, finished: {self.done_reason}"
        )


@dataclass
class ExtractionResult:
    receipt: ReceiptExtraction
    issues: list[str] = field(default_factory=list)
    model: str = ""
    usage: list[CallUsage] = field(default_factory=list)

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
        text_model: str = "",
        mode: str = "two_step",
        num_ctx: int | None = None,
        debug: bool = False,
        extract_line_items: bool = False,
    ):
        if mode not in {"two_step", "single"}:
            raise ValueError(f"mode must be 'two_step' or 'single', got {mode!r}")
        self.model = model
        # Empty text_model: reuse the vision model for step 2 (no second model in memory).
        self.text_model = text_model or model
        self.mode = mode
        self.keep_alive = keep_alive
        self.num_ctx = num_ctx
        self.debug = debug
        self.extract_line_items = extract_line_items
        self._usage: list[CallUsage] = []
        self.default_currency = default_currency
        self.review_threshold = review_threshold
        self._http = client or httpx.Client(base_url=base_url, timeout=timeout)

    def _fill(self, template: str, caption: str | None, **extra: str) -> str:
        hint = f'- The sender added this note, which may name the category: "{caption}"' if caption else ""
        return template.format(
            default_currency=self.default_currency,
            categories=", ".join(c.value for c in Category),
            payment_methods=", ".join(p.value for p in PaymentMethod),
            items_rule='- "line_items" lists each purchased item with its line amount.' if self.extract_line_items else "",
            hint=hint,
            **extra,
        )

    def _chat(
        self, model: str, prompt: str, step: str, images: list[str] | None = None, schema: dict | None = None
    ) -> str:
        message: dict = {"role": "user", "content": prompt}
        if images:
            message["images"] = images
        body: dict = {
            "model": model,
            "messages": [message],
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {"temperature": 0},
        }
        if self.num_ctx:
            body["options"]["num_ctx"] = self.num_ctx
        if schema:
            body["format"] = schema  # structured output: decoding is constrained to this schema
        resp = self._http.post("/api/chat", json=body)
        resp.raise_for_status()
        data = resp.json()
        usage = CallUsage(step, model, data.get("prompt_eval_count"), data.get("eval_count"), data.get("done_reason"))
        self._usage.append(usage)
        if self.debug:
            log.info("tokens: %s", usage)
        if usage.done_reason == "length":
            log.warning("%s call stopped because it ran out of room; consider a larger OLLAMA_NUM_CTX or smaller MAX_IMAGE_SIDE", step)
        return data["message"]["content"]

    def _output_schema(self) -> dict:
        """JSON schema the model must follow; without line items the field is not even offered."""
        schema = ModelOutput.model_json_schema()
        if not self.extract_line_items:
            schema["properties"].pop("line_items", None)
            schema.get("$defs", {}).pop("LineItem", None)
        return schema

    def _structured(self, model: str, prompt: str, step: str, images: list[str] | None = None) -> ModelOutput:
        """One retry on invalid output; constrained decoding makes this rare."""
        last_error: Exception | None = None
        for attempt in range(2):
            content = self._chat(model, prompt, step, images, self._output_schema())
            try:
                return ModelOutput.model_validate(json.loads(content))
            except (json.JSONDecodeError, ValidationError) as exc:
                log.warning("invalid model output (attempt %d): %s", attempt + 1, exc)
                last_error = exc
        raise ExtractionError(f"model returned invalid JSON twice: {last_error}")

    def transcribe(self, image: bytes) -> str:
        """Step 1: image -> plain text."""
        text = self._chat(self.model, VISION_PROMPT, "transcribe", [base64.b64encode(image).decode()]).strip()
        if not text:
            last = self._usage[-1]
            raise ExtractionError(
                f"vision model returned no text (prompt {last.prompt_tokens} tokens, finished: {last.done_reason}); "
                "the image may not fit the context: try a larger OLLAMA_NUM_CTX or a smaller MAX_IMAGE_SIDE"
            )
        return text

    def extract(self, image: bytes, caption: str | None = None, today: dt.date | None = None) -> ExtractionResult:
        today = today or dt.date.today()
        raw_text: str | None = None
        self._usage = []

        if self.mode == "two_step":
            raw_text = self.transcribe(image)
            out = self._structured(self.text_model, self._fill(TEXT_PROMPT, caption, text=raw_text), "structure")
            used = self.model if self.text_model == self.model else f"{self.model}+{self.text_model}"
        else:
            out = self._structured(
                self.model, self._fill(SINGLE_PROMPT, caption), "single", [base64.b64encode(image).decode()]
            )
            raw_text = out.raw_text
            used = self.model

        purchase_date = parse_receipt_date(out.date_text, today)
        if purchase_date is None and raw_text:
            # The model missed the date but the transcription may still contain one.
            purchase_date = parse_receipt_date(raw_text, today)

        receipt = ReceiptExtraction(
            merchant=out.merchant,
            purchase_date=purchase_date,
            total=out.total,
            currency=(out.currency or self.default_currency).upper(),
            tax=out.tax,
            category=out.category,
            payment_method=out.payment_method.value if out.payment_method else None,
            line_items=out.line_items if self.extract_line_items else [],
            raw_text=raw_text,
            confidence=out.confidence,
        )

        issues = sanity_issues(receipt, today=today)
        if out.date_text and purchase_date is None:
            issues = [i for i in issues if i != "no date found"]
            issues.append(f'could not read the date "{out.date_text}"')
        if receipt.confidence < self.review_threshold:
            issues.append(f"low model confidence ({receipt.confidence:.2f})")
        return ExtractionResult(receipt=receipt, issues=issues, model=used, usage=list(self._usage))
