"""Slash commands answered by the worker (/start and /help are answered by the Lambda)."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from expense_tracker.messages import CommandEvent
from sqlalchemy.exc import IntegrityError

from expense_tracker.worker.editor import InvalidValue, parse_total
from expense_tracker.worker.processor import edit_button, format_summary

from .db import ExpenseStore
from .report import format_month_report, parse_month_arg
from .telegram import TelegramClient


class CommandHandler:
    def __init__(self, telegram: TelegramClient, store: ExpenseStore, timezone: str = "America/Lima"):
        self.telegram = telegram
        self.store = store
        self.tz = ZoneInfo(timezone)
        self._commands = {"mes": self._month,
                          "pago": self._pay,
                          "cancelar": self._cancel}

    def handle(self, event: CommandEvent) -> None:
        command = self._commands.get(event.command)
        if command is None:
            self._say(event, "No conozco ese comando. Prueba /mes o /pago.")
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

    def _pay(self, event: CommandEvent) -> None:
        try:
            tokens = event.args.split()
            if len(tokens) > 0 and tokens[0].isdigit():
                try:
                    total = parse_total(tokens[0])
                except InvalidValue as exc:
                    self.telegram.send_message(event.chat_id, f"Disculpa, {exc}. Escríbelo de nuevo, o /cancelar.", reply_to=event.message_id)
                    return
                total = parse_total(tokens[0])
                date = dt.datetime.now(self.tz).date()                    
                if total is not None:
                    saved_expense = self.store.save_with_cash(total,date,event.update_id,event.chat_id,event.message_id)
                    self.telegram.send_message(
                        event.chat_id, format_summary(saved_expense), reply_to=event.message_id, reply_markup=edit_button(saved_expense.id)
                    )
            else:
                #here we should reply asking the user to input the amount for the payment
                reply_message_id = self.telegram.send_message(
                    chat_id=event.chat_id,
                    text="¿Cuánto fue? Escribe el monto (o /cancelar para salir)",
                    reply_to=event.message_id,
                    reply_markup={"force_reply": True, "input_field_placeholder": "Monto"}
                )
                self.store.add_pending(event.chat_id,reply_message_id,None,"pago",event.message_id)
        except IntegrityError:
            existing = self.store.find_by_update(event.update_id)
            if existing is None:
                self.telegram.send_message(chat_id=event.chat_id,
                                                       text="Ocurrió un problema. No se pudo registrar tu pago",
                                                       reply_to=event.message_id
                                                       )            

    def _cancel(self, event: CommandEvent) -> None:
        if self.store.get_pending(event.chat_id) is None:
            self._say(event, "No hay nada que cancelar.")
            return
        self.store.clear_pending(event.chat_id)
        self._say(event, "Cancelado.")
