"""/gastos: pick a category from buttons, then see each expense of that category in the month.

Flow: /gastos [mes] sends one button per category that has expenses that month. A tap
(callback data "g:<YYYY-MM>:<category>") sends the detailed list as a new message and puts
the buttons back, so other categories can be opened from the same picker.
The month travels in the button, so an old picker still shows the month it was made for.
"""

from __future__ import annotations

import html
import logging
from decimal import Decimal

from expense_tracker.messages import EditEvent

from .db import Expense, ExpenseStore
from .report import MONTHS
from .telegram import TelegramClient

log = logging.getLogger(__name__)

PREFIX = "g"
MAX_MESSAGE_CHARS = 4000  # Telegram allows 4096; leave room for the HTML tags


def _month_name(year: int, month: int) -> str:
    return f"{MONTHS[month - 1]} {year}"


def category_menu(year: int, month: int, categories: list[tuple[str, int]]) -> dict:
    """One button per (category, count), two per row."""
    buttons = [
        {"text": f"{category} ({count})", "callback_data": f"{PREFIX}:{year:04d}-{month:02d}:{category}"}
        for category, count in categories
    ]
    return {"inline_keyboard": [buttons[i : i + 2] for i in range(0, len(buttons), 2)]}


def picker_text(year: int, month: int) -> str:
    return f"🗂 <b>Gastos de {_month_name(year, month)}</b>\nElige una categoría:"


def _line(e: Expense) -> str:
    day = e.purchase_date.strftime("%d/%m")
    total = f"{e.currency or '?'} {e.total:,.2f}" if e.total is not None else "sin total"
    parts = [day, html.escape(e.merchant or "Sin vendedor"), total]
    if e.payment_method:
        parts.append(html.escape(e.payment_method))
    return ("⚠️ " if e.needs_review else "") + " · ".join(parts)


def format_category_list(year: int, month: int, category: str, expenses: list[Expense]) -> list[str]:
    """The detailed list, split into as many messages as Telegram's size limit needs."""
    header = f"{html.escape(category)} · <b>{_month_name(year, month).capitalize()}</b>"
    if not expenses:
        return [f"{header}\n\nSin gastos de esta categoría en {_month_name(year, month)}."]
    totals: dict[str, Decimal] = {}
    for e in expenses:
        if e.total is not None:
            totals[e.currency or "?"] = totals.get(e.currency or "?", Decimal(0)) + e.total
    footer = "\n".join(f"💰 <b>{cur} {amount:,.2f}</b>" for cur, amount in totals.items())
    count = len(expenses)
    footer += f"\n{count} {'gasto' if count == 1 else 'gastos'}"

    messages, current = [], header + "\n"
    for line in [_line(e) for e in expenses] + ["", footer]:
        if len(current) + len(line) + 1 > MAX_MESSAGE_CHARS:
            messages.append(current.rstrip())
            current = ""
        current += "\n" + line
    messages.append(current.rstrip())
    return messages


class ExpenseLister:
    def __init__(self, telegram: TelegramClient, store: ExpenseStore):
        self.telegram = telegram
        self.store = store

    @staticmethod
    def handles(event: EditEvent) -> bool:
        return event.kind == "button" and (event.data or "").startswith(PREFIX + ":")

    def send_picker(self, chat_id: int, reply_to: int, year: int, month: int) -> None:
        categories = self.store.month_categories(year, month)
        if not categories:
            self.telegram.send_message(chat_id, f"Sin gastos en {_month_name(year, month)}.", reply_to=reply_to)
            return
        self.telegram.send_message(
            chat_id, picker_text(year, month), reply_to=reply_to, reply_markup=category_menu(year, month, categories)
        )

    def handle(self, event: EditEvent) -> None:
        """A tap on a category button of a picker."""
        _, _, rest = (event.data or "").partition(":")
        period, _, category = rest.partition(":")
        try:
            year, month = (int(x) for x in period.split("-"))
        except ValueError:
            log.warning("ignoring malformed /gastos button %r", event.data)
            self.telegram.edit_markup(event.chat_id, event.message_id, {"inline_keyboard": []})
            return
        expenses = self.store.month_expenses(year, month, category)
        for text in format_category_list(year, month, category, expenses):
            self.telegram.send_message(event.chat_id, text, reply_to=event.message_id)
        # The webhook swapped the keyboard for "Procesando…"; put the categories back.
        self.telegram.edit_markup(
            event.chat_id, event.message_id, category_menu(year, month, self.store.month_categories(year, month))
        )
