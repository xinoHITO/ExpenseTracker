"""/gastos and /metodos: pick a group from buttons, then see each expense of that group in the month.

/gastos groups by category and /metodos by payment method; both work the same way.
Flow: the command sends one button per group that has expenses that month. A tap
(callback data "<prefix>:<YYYY-MM>:<value>") sends the detailed list as a new message and
puts the buttons back, so other groups can be opened from the same picker.
The month travels in the button, so an old picker still shows the month it was made for.
Expenses with no payment method get an empty value in the button ("m:2026-10:").
"""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from decimal import Decimal

from expense_tracker.messages import EditEvent

from .db import Expense, ExpenseStore
from .report import MONTHS
from .telegram import TelegramClient

log = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 4000  # Telegram allows 4096; leave room for the HTML tags
NO_PAYMENT_METHOD = "Sin método"


@dataclass(frozen=True)
class Grouping:
    prefix: str  # first part of the button callback data
    field: str  # Expense column the expenses are grouped by
    noun: str  # how the picker names one group
    detail: str  # Expense column shown on each line of a list (the other grouping)
    empty_label: str = ""  # button text for expenses with no value in `field`

    def label(self, value: str | None) -> str:
        return value or self.empty_label


BY_CATEGORY = Grouping(prefix="g", field="category", noun="una categoría", detail="payment_method")
BY_PAYMENT_METHOD = Grouping(prefix="m", field="payment_method", noun="un método de pago", detail="category",
                             empty_label=NO_PAYMENT_METHOD)


def _month_name(year: int, month: int) -> str:
    return f"{MONTHS[month - 1]} {year}"


def group_menu(grouping: Grouping, year: int, month: int, groups: list[tuple[str | None, int]]) -> dict:
    """One button per (value, count), two per row."""
    buttons = [
        {"text": f"{grouping.label(value)} ({count})",
         "callback_data": f"{grouping.prefix}:{year:04d}-{month:02d}:{value or ''}"}
        for value, count in groups
    ]
    return {"inline_keyboard": [buttons[i : i + 2] for i in range(0, len(buttons), 2)]}


def picker_text(grouping: Grouping, year: int, month: int) -> str:
    return f"🗂 <b>Gastos de {_month_name(year, month)}</b>\nElige {grouping.noun}:"


def _line(e: Expense, grouping: Grouping) -> str:
    day = e.purchase_date.strftime("%d/%m")
    total = f"{e.currency or '?'} {e.total:,.2f}" if e.total is not None else "sin total"
    parts = [day, html.escape(e.merchant or "Sin vendedor"), total]
    if detail := getattr(e, grouping.detail):
        parts.append(html.escape(detail))
    return ("⚠️ " if e.needs_review else "") + " · ".join(parts)


def format_group_list(grouping: Grouping, year: int, month: int, value: str | None,
                      expenses: list[Expense]) -> list[str]:
    """The detailed list, split into as many messages as Telegram's size limit needs."""
    label = grouping.label(value)
    header = f"{html.escape(label)} · <b>{_month_name(year, month).capitalize()}</b>"
    if not expenses:
        return [f"{header}\n\nSin gastos de {html.escape(label)} en {_month_name(year, month)}."]
    totals: dict[str, Decimal] = {}
    for e in expenses:
        if e.total is not None:
            totals[e.currency or "?"] = totals.get(e.currency or "?", Decimal(0)) + e.total
    footer = "\n".join(f"💰 <b>{cur} {amount:,.2f}</b>" for cur, amount in totals.items())
    count = len(expenses)
    footer += f"\n{count} {'gasto' if count == 1 else 'gastos'}"

    messages, current = [], header + "\n"
    for line in [_line(e, grouping) for e in expenses] + ["", footer]:
        if len(current) + len(line) + 1 > MAX_MESSAGE_CHARS:
            messages.append(current.rstrip())
            current = ""
        current += "\n" + line
    messages.append(current.rstrip())
    return messages


class ExpenseLister:
    def __init__(self, telegram: TelegramClient, store: ExpenseStore, grouping: Grouping):
        self.telegram = telegram
        self.store = store
        self.grouping = grouping

    def handles(self, event: EditEvent) -> bool:
        return event.kind == "button" and (event.data or "").startswith(self.grouping.prefix + ":")

    def _menu(self, year: int, month: int) -> dict:
        return group_menu(self.grouping, year, month, self.store.month_groups(year, month, self.grouping.field))

    def send_picker(self, chat_id: int, reply_to: int, year: int, month: int) -> None:
        menu = self._menu(year, month)
        if not menu["inline_keyboard"]:
            self.telegram.send_message(chat_id, f"Sin gastos en {_month_name(year, month)}.", reply_to=reply_to)
            return
        self.telegram.send_message(chat_id, picker_text(self.grouping, year, month), reply_to=reply_to,
                                   reply_markup=menu)

    def handle(self, event: EditEvent) -> None:
        """A tap on a group button of a picker."""
        _, _, rest = (event.data or "").partition(":")
        period, _, value = rest.partition(":")
        try:
            year, month = (int(x) for x in period.split("-"))
        except ValueError:
            log.warning("ignoring malformed list button %r", event.data)
            self.telegram.edit_markup(event.chat_id, event.message_id, {"inline_keyboard": []})
            return
        value = value or None
        expenses = self.store.month_expenses(year, month, self.grouping.field, value)
        for text in format_group_list(self.grouping, year, month, value, expenses):
            self.telegram.send_message(event.chat_id, text, reply_to=event.message_id)
        # The webhook swapped the keyboard for "Procesando…"; put the buttons back.
        self.telegram.edit_markup(event.chat_id, event.message_id, self._menu(year, month))
