"""Turns one queue job into a stored expense and a Telegram reply."""

from __future__ import annotations

import html
import logging

from sqlalchemy.exc import IntegrityError

from expense_tracker.messages import ReceiptJob

from .db import Expense, ExpenseStore
from . import labels
from .extractor import OllamaExtractor
from .preprocess import image_sha256, prepare_image
from .telegram import TelegramClient, TelegramFileGone

log = logging.getLogger(__name__)


class PermanentJobError(Exception):
    """Retrying will not help; the job should be dropped after telling the user."""


def format_summary(e: Expense) -> str:
    total = f"{e.currency} {e.total:.2f}" if e.total is not None else "total desconocido"
    lines = [
        f"🏪 <b>{html.escape(e.merchant or 'Comercio desconocido')}</b>",
        f"💰 {total}",
        f"📅 {e.purchase_date.isoformat() if e.purchase_date else 'sin fecha'}",
        f"🏷 {labels.category(e.category)}",
        f"👛 {labels.payment(e.payment_method)}",
    ]
    if e.needs_review:
        lines.append(f"\n⚠️ Por favor revisa: {html.escape(e.review_notes or '')}")
    return "\n".join(lines)


def edit_button(expense_id: int) -> dict:
    return {"inline_keyboard": [[{"text": "✏️ Editar", "callback_data": f"e:{expense_id}"}]]}


class ReceiptProcessor:
    def __init__(
        self,
        telegram: TelegramClient,
        extractor: OllamaExtractor,
        store: ExpenseStore,
        max_image_side: int = 1024,
    ):
        self.telegram = telegram
        self.extractor = extractor
        self.store = store
        self.max_image_side = max_image_side

    def process(self, job: ReceiptJob) -> Expense:
        existing = self.store.find_by_update(job.update_id)
        if existing is not None:
            # Redelivered message whose earlier run already saved; don't reply twice.
            log.info("update %s already stored as expense #%s", job.update_id, existing.id)
            return existing

        try:
            original = self.telegram.download_file(job.file_id)
        except TelegramFileGone as exc:
            raise PermanentJobError(f"la foto ya no se puede descargar: {exc}") from exc

        sha = image_sha256(original)
        try:
            image = prepare_image(original, self.max_image_side)
        except OSError as exc:  # PIL raises UnidentifiedImageError (an OSError)
            raise PermanentJobError(f"no es una imagen legible: {exc}") from exc

        result = self.extractor.extract(image, caption=job.caption)

        try:
            expense = self.store.save(job, sha, result)
        except IntegrityError:
            existing = self.store.find_by_update(job.update_id)
            if existing is None:
                raise
            return existing

        log.info("stored update %s as expense #%s", job.update_id, expense.id)
        self.telegram.send_message(
            job.chat_id, format_summary(expense), reply_to=job.message_id, reply_markup=edit_button(expense.id)
        )
        return expense

    def notify_failure(self, job: ReceiptJob, reason: str) -> None:
        try:
            self.telegram.send_message(
                job.chat_id,
                f"❌ No pude procesar este recibo: {html.escape(reason)}",
                reply_to=job.message_id,
            )
        except Exception:
            log.exception("could not notify chat %s of failure", job.chat_id)
