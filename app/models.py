import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Column, String, BigInteger, Boolean, DateTime, ForeignKey, CheckConstraint
)
from sqlalchemy.orm import relationship

from app.database import Base


def now_utc():
    return datetime.now(timezone.utc)


def gen_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class SaleStatus(str, enum.Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class WithdrawalStatus(str, enum.Enum):
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


class LedgerEntryType(str, enum.Enum):
    ADVANCE_PAYOUT = "ADVANCE_PAYOUT"
    FINAL_SETTLEMENT_APPROVED = "FINAL_SETTLEMENT_APPROVED"
    FINAL_SETTLEMENT_REJECTED = "FINAL_SETTLEMENT_REJECTED"
    WITHDRAWAL_DEBIT = "WITHDRAWAL_DEBIT"
    WITHDRAWAL_REFUND = "WITHDRAWAL_REFUND"


class User(Base):
    __tablename__ = "users"

    user_id = Column(String(64), primary_key=True)
    name = Column(String(128), nullable=False)
    # Cached balance -- always updated inside the same DB transaction as the
    # ledger entry that changes it. ledger_entries is the source of truth;
    # this column exists purely so reads don't need to SUM() the ledger.
    withdrawable_balance_paise = Column(BigInteger, nullable=False, default=0)
    last_successful_withdrawal_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=now_utc)

    sales = relationship("Sale", back_populates="user")
    ledger_entries = relationship("LedgerEntry", back_populates="user")
    withdrawals = relationship("WithdrawalRequest", back_populates="user")


class Brand(Base):
    __tablename__ = "brands"

    brand_id = Column(String(64), primary_key=True)
    name = Column(String(128), nullable=False)

    sales = relationship("Sale", back_populates="brand")


class Sale(Base):
    __tablename__ = "sales"

    sale_id = Column(String(64), primary_key=True, default=lambda: gen_id("sale"))
    user_id = Column(String(64), ForeignKey("users.user_id"), nullable=False)
    brand_id = Column(String(64), ForeignKey("brands.brand_id"), nullable=False)
    earning_paise = Column(BigInteger, nullable=False)
    status = Column(String(16), nullable=False, default=SaleStatus.PENDING.value)

    # Idempotency guards -- these two flags are what prevent double advance
    # payouts / double reconciliation even if a batch job runs N times.
    advance_paid = Column(Boolean, nullable=False, default=False)
    advance_amount_paise = Column(BigInteger, nullable=False, default=0)
    reconciled = Column(Boolean, nullable=False, default=False)
    reconciled_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=now_utc)
    updated_at = Column(DateTime, default=now_utc, onupdate=now_utc)

    __table_args__ = (
        CheckConstraint("earning_paise >= 0", name="ck_sale_earning_nonneg"),
    )

    user = relationship("User", back_populates="sales")
    brand = relationship("Brand", back_populates="sales")


class LedgerEntry(Base):
    """
    Append-only ledger. Every rupee that moves is recorded here.
    This is the audit trail -- balances are derivable from SUM(amount_paise)
    per user, which is useful for reconciliation / debugging drift.
    """
    __tablename__ = "ledger_entries"

    entry_id = Column(String(64), primary_key=True, default=lambda: gen_id("led"))
    user_id = Column(String(64), ForeignKey("users.user_id"), nullable=False)
    sale_id = Column(String(64), ForeignKey("sales.sale_id"), nullable=True)
    withdrawal_id = Column(String(64), nullable=True)
    entry_type = Column(String(32), nullable=False)
    amount_paise = Column(BigInteger, nullable=False)  # signed
    created_at = Column(DateTime, default=now_utc)

    user = relationship("User", back_populates="ledger_entries")


class WithdrawalRequest(Base):
    __tablename__ = "withdrawal_requests"

    withdrawal_id = Column(String(64), primary_key=True, default=lambda: gen_id("wd"))
    user_id = Column(String(64), ForeignKey("users.user_id"), nullable=False)
    amount_paise = Column(BigInteger, nullable=False)
    status = Column(String(16), nullable=False, default=WithdrawalStatus.PROCESSING.value)
    created_at = Column(DateTime, default=now_utc)
    resolved_at = Column(DateTime, nullable=True)

    user = relationship("User", back_populates="withdrawals")
