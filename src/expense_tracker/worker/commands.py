"""Slash commands answered by the worker (/start and /help are answered by the Lambda)."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from expense_tracker.messages import CommandEvent

from expense_tracker.worker.editor import InvalidValue, parse_total

from .db import ExpenseStore
from .listing import ExpenseLister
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
        self.lister = ExpenseLister(telegram, store)  # also answers the taps on its category buttons
        self._commands = {"mes": self._month,
                          "gastos": self._expenses,
                          "pago": self._pay,
                          "cancelar": self._cancel}

    def handle(self, event: CommandEvent) -> None:
        command = self._commands.get(event.command)
        if command is None:
            self._say(event, "No conozco ese comando. Prueba /mes, /gastos o /pago.")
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

    def _expenses(self, event: CommandEvent) -> None:
        today = dt.datetime.now(self.tz).date()
        asked = parse_month_arg(event.args, today)
        if asked is None:
            self._say(event, "No entendí el mes. Prueba /gastos, /gastos 10 o /gastos octubre.")
            return
        self.lister.send_picker(event.chat_id, event.message_id, *asked)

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
