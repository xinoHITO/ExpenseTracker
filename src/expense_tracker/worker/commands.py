"""Slash commands answered by the worker (/start and /help are answered by the Lambda)."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from expense_tracker.messages import CommandEvent, EditEvent

from expense_tracker.worker.editor import InvalidValue, parse_total

from .db import ExpenseStore
from .listing import BY_CATEGORY, BY_PAYMENT_METHOD, ExpenseLister
from .payments import register_cash_payment
from .report import format_month_report, parse_month_arg
from .telegram import TelegramClient


class CommandHandler:
    def __init__(self, telegram: TelegramClient, store: ExpenseStore, timezone: str = "America/Lima",
                 default_currency: str = "PEN"):
        self.telegram = telegram
        self.store = store
        self.tz = ZoneInfo(timezone)
        self.default_currency = default_currency
        # The listers also answer the taps on their picker buttons.
        self.by_category = ExpenseLister(telegram, store, BY_CATEGORY)
        self.by_payment_method = ExpenseLister(telegram, store, BY_PAYMENT_METHOD)
        self._commands = {"mes": self._month,
                          "gastos": self._by_category,
                          "metodos": self._by_payment_method,
                          "pago": self._pay,
                          "cancelar": self._cancel}

    def handle(self, event: CommandEvent) -> None:
        command = self._commands.get(event.command)
        if command is None:
            self._say(event, "No conozco ese comando. Prueba /mes, /gastos, /metodos o /pago.")
            return
        command(event)

    def _say(self, event: CommandEvent, text: str) -> None:
        self.telegram.send_message(event.chat_id, text, reply_to=event.message_id)

    def _month(self, event: CommandEvent) -> None:
        today = dt.datetime.now(self.tz).date()
        asked = parse_month_arg(event.args, today)
        if asked is None:
            self._say(event, "No entendí el mes. Prueba /mes, /mes 9 o /mes septiembre.")
            return
        year, month = asked
        to_review, undated = self.store.month_flags(year, month)
        self._say(event, format_month_report(year, month, self.store.month_summary(year, month), to_review, undated))

    def lister_for(self, event: EditEvent) -> ExpenseLister | None:
        """The lister whose picker the tapped button belongs to, if any."""
        return next((l for l in (self.by_category, self.by_payment_method) if l.handles(event)), None)

    def _by_category(self, event: CommandEvent) -> None:
        self._send_picker(event, self.by_category)

    def _by_payment_method(self, event: CommandEvent) -> None:
        self._send_picker(event, self.by_payment_method)

    def _send_picker(self, event: CommandEvent, lister: ExpenseLister) -> None:
        today = dt.datetime.now(self.tz).date()
        asked = parse_month_arg(event.args, today)
        if asked is None:
            c = event.command
            self._say(event, f"No entendí el mes. Prueba /{c}, /{c} 10 o /{c} octubre.")
            return
        lister.send_picker(event.chat_id, event.message_id, *asked)

    def _pay(self, event: CommandEvent) -> None:
        tokens = event.args.split()
        if not tokens:
            prompt_id = self.telegram.send_message(
                chat_id=event.chat_id,
                text="¿Cuánto fue? Escribe el monto (o /cancelar para salir)",
                reply_to=event.message_id,
                reply_markup={"force_reply": True, "input_field_placeholder": "Monto"},
            )
            self.store.add_pending(event.chat_id, prompt_id, None, "pago", event.message_id)
            return
        try:
            total = parse_total(tokens[0])
        except InvalidValue as exc:
            self._say(event, f"Disculpa, {exc}. Prueba por ejemplo /pago 12.50")
            return
        merchant = " ".join(tokens[1:])[:255] or None
        register_cash_payment(self.telegram, self.store, self.tz, self.default_currency, event, total, merchant)

    def _cancel(self, event: CommandEvent) -> None:
        if self.store.get_pending(event.chat_id) is None:
            self._say(event, "No hay nada que cancelar.")
            return
        self.store.clear_pending(event.chat_id)
        self._say(event, "Cancelado.")
