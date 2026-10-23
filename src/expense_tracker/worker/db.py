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
    func,
    select,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

from expense_tracker.messages import ReceiptJob

from .extractor import ExtractionResult


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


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

    items: Mapped[list["ExpenseItem"]] = relationship(
        back_populates="expense", cascade="all, delete-orphan", order_by="ExpenseItem.position"
    )


class ExpenseItem(Base):
    __tablename__ = "expense_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    expense_id: Mapped[int] = mapped_column(ForeignKey("expenses.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer)
    description: Mapped[str] = mapped_column(Text)
    quantity: Mapped[float | None] = mapped_column(Float)
    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))

    expense: Mapped[Expense] = relationship(back_populates="items")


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

    def save(self, job: ReceiptJob, sha256: str, result: ExtractionResult) -> Expense:
        """Store the expense and its items in one transaction."""
        r = result.receipt
        issues = list(result.issues)
        duplicate = self.find_duplicate_image(sha256)
        if duplicate is not None:
            issues.append(f"same image as expense #{duplicate.id}")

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
            items=[
                ExpenseItem(
                    position=i,
                    description=item.description,
                    quantity=item.quantity,
                    unit_price=_money(item.unit_price),
                    amount=_money(item.amount),
                )
                for i, item in enumerate(r.line_items)
            ],
        )
        with self._sessions.begin() as s:
            s.add(expense)
        return expense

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
        start = dt.date(year, month, 1)
        end = dt.date(year + (month == 12), month % 12 + 1, 1)
        with self._sessions() as s:
            rows = s.execute(
                select(Expense.category, Expense.currency, func.sum(Expense.total), func.count())
                .where(Expense.purchase_date >= start, Expense.purchase_date < end)
                .group_by(Expense.category, Expense.currency)
                .order_by(func.sum(Expense.total).desc())
            )
            return [(c, cur, t or Decimal(0), n) for c, cur, t, n in rows]

    def recent(self, limit: int = 20) -> list[Expense]:
        with self._sessions() as s:
            return list(s.scalars(select(Expense).order_by(Expense.id.desc()).limit(limit)))
