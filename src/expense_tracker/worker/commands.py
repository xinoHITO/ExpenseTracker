"""Slash commands answered by the worker (/start and /help are answered by the Lambda)."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from expense_tracker.messages import CommandEvent

from .db import ExpenseStore
from .report import format_month_report, parse_month_arg
from .telegram import TelegramClient


class CommandHandler:
    def __init__(self, telegram: TelegramClient, store: ExpenseStore, timezone: str = "America/Lima"):
        self.telegram = telegram
        self.store = store
        self.tz = ZoneInfo(timezone)
        self._commands = {"mes": self._month, "cancelar": self._cancel}

    def handle(self, event: CommandEvent) -> None:
        command = self._commands.get(event.command)
        if command is None:
            self._say(event, "No conozco ese comando. Prueba /mes o /cancelar.")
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

    def _cancel(self, event: CommandEvent) -> None:
        if self.store.get_pending(event.chat_id) is None:
            self._say(event, "No hay nada que cancelar.")
            return
        self.store.clear_pending(event.chat_id)
        self._say(event, "Cancelado.")
