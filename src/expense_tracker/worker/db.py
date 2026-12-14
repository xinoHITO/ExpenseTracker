"""Database models and storage. SQLite by default; Postgres through DATABASE_URL."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    create_engine,
    delete,
    func,
    select,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from expense_tracker.messages import ReceiptJob
from expense_tracker.worker.schema import Category, PaymentMethod

from .extractor import ExtractionResult

PENDING_MAX_AGE = dt.timedelta(minutes=10)  # how long a "send me the new value" prompt stays open


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def month_range(year: int, month: int) -> tuple[dt.date, dt.date]:
    """First day of the month and first day of the next one (end excluded)."""
    return dt.date(year, month, 1), dt.date(year + (month == 12), month % 12 + 1, 1)


def _money(value: float | None) -> Decimal | None:
    return None if value is None else Decimal(str(round(value, 2)))


class Base(DeclarativeBase):
    pass


class Expense(Base):
    __tablename__ = "expenses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # SQS can deliver a message twice; this constraint makes saving idempotent.
    update_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[int] = mapped_column(BigInteger)
    telegram_file_unique_id: Mapped[str] = mapped_column(String(128))
    image_sha256: Mapped[str] = mapped_column(String(64), index=True)
    caption: Mapped[str | None] = mapped_column(Text)

    merchant: Mapped[str | None] = mapped_column(String(255))
    purchase_date: Mapped[dt.date | None] = mapped_column(Date, index=True)
    total: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3))
    tax: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    category: Mapped[str] = mapped_column(String(32), index=True)
    payment_method: Mapped[str | None] = mapped_column(String(64))
    raw_text: Mapped[str | None] = mapped_column(Text)

    confidence: Mapped[float] = mapped_column(Float)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False)
    review_notes: Mapped[str | None] = mapped_column(Text)
    duplicate_of_id: Mapped[int | None] = mapped_column(ForeignKey("expenses.id"))
    model: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class FailedJob(Base):
    """Jobs given up on, kept so nothing disappears silently."""

    __tablename__ = "failed_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    update_id: Mapped[int] = mapped_column(BigInteger, index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    file_id: Mapped[str] = mapped_column(Text)
    error: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer)
    failed_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class PendingEdit(Base):
    """A 'send me the new value' prompt waiting for the user's reply."""

    __tablename__ = "pending_edits"

    prompt_message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    expense_id: Mapped[int | None] = mapped_column(ForeignKey("expenses.id"), nullable=True)
    field: Mapped[str] = mapped_column(String(32))
    summary_message_id: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


def make_engine(url: str) -> Engine:
    return create_engine(url, pool_pre_ping=True)


def init_db(engine: Engine) -> None:
    Base.metadata.create_all(engine)


class ExpenseStore:
    def __init__(self, engine: Engine):
        self._sessions = sessionmaker(engine, expire_on_commit=False)

    def find_by_update(self, update_id: int) -> Expense | None:
        with self._sessions() as s:
            return s.scalar(select(Expense).where(Expense.update_id == update_id))

    def find_duplicate_image(self, sha256: str) -> Expense | None:
        with self._sessions() as s:
            return s.scalar(select(Expense).where(Expense.image_sha256 == sha256).order_by(Expense.id))

    def save_with_cash(self, cash_total: float | Decimal, currency: str, date: dt.date, update_id: int,
                       chat_id: int, message_id: int, merchant: str | None = None) -> Expense:
        """Store a cash payment that has no photo."""
        expense = Expense(
            update_id=update_id,
            chat_id=chat_id,
            message_id=message_id,
            telegram_file_unique_id="manual",
            image_sha256="",
            merchant=merchant,
            purchase_date=date,
            total=_money(cash_total),
            currency=currency,
            category=Category.other.value,
            payment_method=PaymentMethod.cash.value,
            confidence=1,
            needs_review=False,
            model="manual",
        )
        with self._sessions.begin() as s:
            s.add(expense)
        return expense

    def save(self, job: ReceiptJob, sha256: str, result: ExtractionResult) -> Expense:
        """Store the expense."""
        r = result.receipt
        issues = list(result.issues)
        duplicate = self.find_duplicate_image(sha256)
        if duplicate is not None:
            issues.append("misma imagen que un gasto anterior")

        expense = Expense(
            update_id=job.update_id,
            chat_id=job.chat_id,
            message_id=job.message_id,
            telegram_file_unique_id=job.file_unique_id,
            image_sha256=sha256,
            caption=job.caption,
            merchant=r.merchant,
            purchase_date=r.purchase_date,
            total=_money(r.total),
            currency=r.currency or "",
            tax=_money(r.tax),
            category=r.category.value,
            payment_method=r.payment_method,
            raw_text=r.raw_text,
            confidence=r.confidence,
            needs_review=bool(issues),
            review_notes="; ".join(issues) or None,
            duplicate_of_id=duplicate.id if duplicate else None,
            model=result.model,
        )
        with self._sessions.begin() as s:
            s.add(expense)
        return expense

    def get(self, expense_id: int) -> Expense | None:
        with self._sessions() as s:
            return s.get(Expense, expense_id)

    def update_fields(self, expense_id: int, **fields) -> Expense:
        """Apply a manual correction. A human has now checked the record, so the review flag clears."""
        with self._sessions.begin() as s:
            expense = s.get(Expense, expense_id)
            for name, value in fields.items():
                setattr(expense, name, value)
            expense.needs_review = False
            expense.review_notes = None
        return expense

    def add_pending(self, chat_id: int, prompt_message_id: int, expense_id: int, field: str, summary_message_id: int) -> None:
        """Open a 'send me the new value' prompt. A chat has at most one: a new prompt replaces the old."""
        with self._sessions.begin() as s:
            s.execute(delete(PendingEdit).where(PendingEdit.chat_id == chat_id))
            s.merge(
                PendingEdit(
                    chat_id=chat_id,
                    prompt_message_id=prompt_message_id,
                    expense_id=expense_id,
                    field=field,
                    summary_message_id=summary_message_id,
                )
            )

    def get_pending(self, chat_id: int, max_age: dt.timedelta = PENDING_MAX_AGE) -> PendingEdit | None:
        """The open prompt of this chat, unless it is older than max_age (then it is dropped)."""
        with self._sessions() as s:
            row = s.scalar(select(PendingEdit).where(PendingEdit.chat_id == chat_id))
        if row is None:
            return None
        created = row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=dt.timezone.utc)
        if _utcnow() - created > max_age:
            self.clear_pending(chat_id)
            return None
        return row

    def clear_pending(self, chat_id: int) -> None:
        with self._sessions.begin() as s:
            s.execute(delete(PendingEdit).where(PendingEdit.chat_id == chat_id))

    def record_failure(self, job: ReceiptJob, error: str, attempts: int) -> None:
        with self._sessions.begin() as s:
            s.add(
                FailedJob(
                    update_id=job.update_id,
                    chat_id=job.chat_id,
                    file_id=job.file_id,
                    error=error[:2000],
                    attempts=attempts,
                )
            )

    def month_summary(self, year: int, month: int) -> list[tuple[str, str, Decimal, int]]:
        """(category, currency, total, count) for one calendar month."""
        start, end = month_range(year, month)
        with self._sessions() as s:
            rows = s.execute(
                select(Expense.category, Expense.currency, func.sum(Expense.total), func.count())
                .where(Expense.purchase_date >= start, Expense.purchase_date < end)
                .group_by(Expense.category, Expense.currency)
                .order_by(func.sum(Expense.total).desc())
            )
            return [(c, cur, t or Decimal(0), n) for c, cur, t, n in rows]

    # Columns the /gastos and /metodos pickers may group by.
    GROUP_COLUMNS = {"category": Expense.category, "payment_method": Expense.payment_method}

    def month_groups(self, year: int, month: int, field: str) -> list[tuple[str | None, int]]:
        """(value, count) of `field` over the dated expenses of one month, most used first."""
        column = self.GROUP_COLUMNS[field]
        start, end = month_range(year, month)
        with self._sessions() as s:
            rows = s.execute(
                select(column, func.count())
                .where(Expense.purchase_date >= start, Expense.purchase_date < end)
                .group_by(column)
                .order_by(func.count().desc(), column)
            )
            return [(v, n) for v, n in rows]

    def month_expenses(self, year: int, month: int, field: str, value: str | None) -> list[Expense]:
        """The expenses of one month whose `field` equals `value` (None: no value), oldest first."""
        column = self.GROUP_COLUMNS[field]
        start, end = month_range(year, month)
        with self._sessions() as s:
            return list(
                s.scalars(
                    select(Expense)
                    .where(
                        Expense.purchase_date >= start,
                        Expense.purchase_date < end,
                        column.is_(None) if value is None else column == value,
                    )
                    .order_by(Expense.purchase_date, Expense.id)
                )
            )

    def month_flags(self, year: int, month: int) -> tuple[int, int]:
        """(expenses of that month still flagged for review, expenses with no date at all)."""
        start, end = month_range(year, month)
        with self._sessions() as s:
            to_review = s.scalar(
                select(func.count()).where(
                    Expense.purchase_date >= start, Expense.purchase_date < end, Expense.needs_review
                )
            )
            undated = s.scalar(select(func.count()).where(Expense.purchase_date.is_(None)))
        return to_review or 0, undated or 0

    def recent(self, limit: int = 20) -> list[Expense]:
        with self._sessions() as s:
            return list(s.scalars(select(Expense).order_by(Expense.id.desc()).limit(limit)))
