"""Registers a cash payment typed in Telegram (no photo)."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError

from .db import ExpenseStore
from .processor import edit_button, format_summary
from .telegram import TelegramClient


def register_cash_payment(
    telegram: TelegramClient,
    store: ExpenseStore,
    tz: ZoneInfo,
    currency: str,
    event,
    total: Decimal,
    merchant: str | None = None,
) -> None:
    """Save the payment and send the usual summary with the Edit button.

    `event` is any queue event with update_id, chat_id and message_id. A redelivered event
    (same update_id) is ignored because the expense already exists.
    """
    today = dt.datetime.now(tz).date()
    try:
        expense = store.save_with_cash(total, currency, today, event.update_id, event.chat_id, event.message_id, merchant)
    except IntegrityError:
        if store.find_by_update(event.update_id) is not None:
            return
        telegram.send_message(event.chat_id, "Ocurrió un problema. No se pudo registrar tu pago.", reply_to=event.message_id)
        return
    telegram.send_message(
        event.chat_id, format_summary(expense), reply_to=event.message_id, reply_markup=edit_button(expense.id)
    )
