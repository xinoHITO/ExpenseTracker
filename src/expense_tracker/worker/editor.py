"""Lets the user correct a stored expense from Telegram.

Flow: the summary message carries an Edit button. Tapping it shows one button per
field. Category and payment method are picked from buttons; merchant, total and
date are typed after a prompt the bot sends (open for 10 minutes). The prompt asks for a reply
(force_reply) so the answer shows as a reply to it; plain text sent while it is open also works.

Callback data (Telegram allows 64 bytes):
    e:<id>               open the field menu
    x:<id>               close it again
    f:<id>:<field>       choose a field to change
    v:<id>:<field>:<v>   choose a value for category / payment
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from decimal import Decimal, InvalidOperation

from sqlalchemy.exc import IntegrityError
from zoneinfo import ZoneInfo

from expense_tracker.messages import EditEvent

from .dates import parse_receipt_date
from .db import Expense, ExpenseStore
from .processor import edit_button, format_summary
from .schema import Category, PaymentMethod
from .telegram import TelegramClient
from .config import get_settings

log = logging.getLogger(__name__)

TEXT_FIELDS = {"merchant": "el nuevo vendedor", "total": "el nuevo total", "date": "la nueva fecha en formato 30/12/2026"}
CHOICES = {"category": [c.value for c in Category], "payment": [p.value for p in PaymentMethod]}
LABELS = {"merchant": "Vendedor", "total": "Total", "date": "Fecha", "category": "Categoría", "payment": "Método de pago"}


class InvalidValue(ValueError):
    pass


def parse_total(text: str) -> Decimal:
    """'23.60', '23,60', 'S/ 1,234.50' and '1.234,50' all work."""
    cleaned = re.sub(r"[^\d.,]", "", text).strip(".,")
    if not cleaned:
        raise InvalidValue("eso no parece un monto válido")
    if "," in cleaned and "." in cleaned:
        decimal_sep = "," if cleaned.rfind(",") > cleaned.rfind(".") else "."
    else:
        sep = "," if "," in cleaned else "."
        # One separator followed by exactly three digits ("1,234", "1.234") is a thousands separator.
        is_decimal = cleaned.count(sep) == 1 and len(cleaned.rsplit(sep, 1)[1]) != 3
        decimal_sep = sep if is_decimal else None
    if decimal_sep:
        whole, _, frac = cleaned.rpartition(decimal_sep)
        cleaned = whole.replace(",", "").replace(".", "") + "." + frac
    else:
        cleaned = cleaned.replace(",", "").replace(".", "")
    try:
        value = Decimal(cleaned).quantize(Decimal("0.01"))
    except InvalidOperation:
        raise InvalidValue("eso no parece un monto válido") from None
    if value <= 0:
        raise InvalidValue("el total debe ser mayor que cero")
    return value


def _rows(buttons: list[dict], per_row: int) -> list[list[dict]]:
    return [buttons[i : i + per_row] for i in range(0, len(buttons), per_row)]


def field_menu(expense_id: int) -> dict:
    btn = lambda field: {"text": LABELS[field], "callback_data": f"f:{expense_id}:{field}"}  # noqa: E731
    return {
        "inline_keyboard": [
            [btn("merchant"), btn("total"), btn("date")],
            [btn("category"), btn("payment")],
            [{"text": "✖ Cerrar", "callback_data": f"x:{expense_id}"}],
        ]
    }


def choice_menu(expense_id: int, field: str) -> dict:
    buttons = [
        {"text": value, "callback_data": f"v:{expense_id}:{field}:{value}"} for value in CHOICES[field]
    ]
    rows = _rows(buttons, 3)
    rows.append([{"text": "← Volver", "callback_data": f"e:{expense_id}"}])
    return {"inline_keyboard": rows}


class ExpenseEditor:
    def __init__(self, telegram: TelegramClient, store: ExpenseStore, timezone: str = "America/Lima"):
        self.telegram = telegram
        self.store = store
        self.tz = ZoneInfo(timezone)

    def handle(self, event: EditEvent) -> None:
        if event.kind == "button":
            self._button(event)
        else:
            self._reply(event)

    # -- buttons -----------------------------------------------------------

    def _owned(self, event: EditEvent, expense_id: int) -> Expense | None:
        expense = self.store.get(expense_id)
        if expense is None or expense.chat_id != event.chat_id:
            log.warning("ignoring edit of expense %s from chat %s", expense_id, event.chat_id)
            return None
        return expense

    def _button(self, event: EditEvent) -> None:
        action, _, rest = (event.data or "").partition(":")
        expense_id_text, _, rest = rest.partition(":")
        chat, msg = event.chat_id, event.message_id
        if not expense_id_text.isdigit():
            return
        if self.store.get(int(expense_id_text)) is None:
            # E.g. a receipt saved by another worker/database: nothing to edit, so don't leave
            # the "Procesando…" label on the message.
            log.warning("expense %s not found; removing the keyboard of message %s", expense_id_text, msg)
            self.telegram.edit_markup(chat, msg, {"inline_keyboard": []})
            return
        expense = self._owned(event, int(expense_id_text))
        if expense is None:
            return
        # The webhook replaced the button with "Procesando…"; every path below puts a keyboard back.

        if action == "e":
            self.telegram.edit_markup(chat, msg, field_menu(expense.id))
        elif action == "x":
            self.telegram.edit_markup(chat, msg, edit_button(expense.id))
        elif action == "f" and rest in TEXT_FIELDS:
            prompt = self.telegram.send_message(
                chat,
                f"Escríbeme {TEXT_FIELDS[rest]} (o /cancelar para salir)",
                reply_to=msg,
                # Opens the reply box aimed at this prompt, so the answer is visibly a reply to it.
                reply_markup={"force_reply": True, "input_field_placeholder": LABELS[rest]},
            )
            self.store.add_pending(chat, prompt, expense.id, rest, msg)
            self.telegram.edit_markup(chat, msg, field_menu(expense.id))
        elif action == "f" and rest in CHOICES:
            self.telegram.edit_markup(chat, msg, choice_menu(expense.id, rest))
        elif action == "v":
            field, _, value = rest.partition(":")
            if field in CHOICES and value in CHOICES[field]:
                column = "category" if field == "category" else "payment_method"
                self._apply(expense.id, chat, msg, **{column: value})
                return
            self.telegram.edit_markup(chat, msg, edit_button(expense.id))
        else:
            self.telegram.edit_markup(chat, msg, edit_button(expense.id))

    # -- typed replies -----------------------------------------------------

    def _reply(self, event: EditEvent) -> None:
        pending = self.store.get_pending(event.chat_id)
        text = (event.text or "").strip()
       
        stale_reply = (
            pending is not None
            and event.reply_to_message_id is not None
            and event.reply_to_message_id != pending.prompt_message_id
        )
        if stale_reply:
            # A reply to an older prompt: its edit is no longer open.
            self.telegram.send_message(
                event.chat_id, "Esa solicitud ya no está activa. Toca ✏️ Editar para empezar de nuevo.", reply_to=event.message_id
            )
            return
        if pending is None:
            self.telegram.send_message(
                event.chat_id, "Por favor, envíame una foto de un recibo.", reply_to=event.message_id
            )
            return

        #for the /pago command when the user input just "/pago" without any amount
        if pending.field == "pago":
            try:
                total = parse_total(text)
            except InvalidValue as exc:
                self.telegram.send_message(event.chat_id, f"Disculpa, {exc}. Escríbelo de nuevo, o /cancelar.", reply_to=event.message_id)
                return
            self.store.clear_pending(event.chat_id)
            date = dt.datetime.now(self.tz).date() 
            try:                   
                
                currency = get_settings().default_currency
                expense = self.store.save_with_cash(total,currency, date, event.update_id, event.chat_id, event.message_id)
                self.telegram.send_message(event.chat_id, format_summary(expense), reply_to=event.message_id, reply_markup=edit_button(expense.id))
            except IntegrityError:
                existing = self.store.find_by_update(event.update_id)
                if existing is None:
                    return
            
            return
        
        try:
            fields = self._parse(pending.field, text)
        except InvalidValue as exc:
            self.telegram.send_message(
                event.chat_id, f"Disculpa, {exc}. Escríbelo de nuevo, o /cancelar.", reply_to=event.message_id
            )
            return
        self.store.clear_pending(event.chat_id)
        self._apply(pending.expense_id, event.chat_id, pending.summary_message_id, **fields)
        self.telegram.send_message(event.chat_id, "✅ Actualizado.", reply_to=event.message_id)

    @staticmethod
    def _parse(field: str, text: str) -> dict:
        if field == "merchant":
            if not text:
                raise InvalidValue("el nombre está vacío")
            return {"merchant": text[:255]}
        if field == "total":
            return {"total": parse_total(text)}
        if field == "date":
            parsed = parse_receipt_date(text, dt.date.today())
            if parsed is None:
                raise InvalidValue("no pude leer esa fecha (prueba con 20/10/2026)")
            return {"purchase_date": parsed}
        raise InvalidValue("campo desconocido")

    def _apply(self, expense_id: int, chat_id: int, summary_message_id: int, **fields) -> None:
        expense = self.store.update_fields(expense_id, **fields)
        self.telegram.edit_message(chat_id, summary_message_id, format_summary(expense), edit_button(expense.id))
