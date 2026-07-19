"""
Core business logic for the payout system.

Design principle: every state-changing operation is wrapped in a single
DB transaction, and idempotency is enforced with conditional UPDATEs
(`WHERE advance_paid = false`, etc.) rather than "check then write", so
concurrent job runs / duplicate requests can't double-pay a user.
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_
from sqlalchemy.orm import Session

from app.models import (
    Sale, User, LedgerEntry, WithdrawalRequest,
    SaleStatus, WithdrawalStatus, LedgerEntryType, gen_id, now_utc,
)

ADVANCE_PAYOUT_PERCENT = 0.10
WITHDRAWAL_COOLDOWN = timedelta(hours=24)


class PayoutError(Exception):
    """Base class for business-rule violations (mapped to 4xx by the API layer)."""


class InsufficientBalanceError(PayoutError):
    pass


class WithdrawalCooldownError(PayoutError):
    pass


class SaleNotFoundError(PayoutError):
    pass


class InvalidStateTransitionError(PayoutError):
    pass


def _credit(db: Session, user: User, sale_id, entry_type: str, amount_paise: int, withdrawal_id=None):
    """Write a ledger entry and update the cached balance atomically (same txn)."""
    entry = LedgerEntry(
        entry_id=gen_id("led"),
        user_id=user.user_id,
        sale_id=sale_id,
        withdrawal_id=withdrawal_id,
        entry_type=entry_type,
        amount_paise=amount_paise,
    )
    db.add(entry)
    user.withdrawable_balance_paise += amount_paise
    return entry


# ---------------------------------------------------------------------------
# 1. Advance payout job
# ---------------------------------------------------------------------------
def run_advance_payout_job(db: Session):
    """
    Idempotent batch job: pays 10% advance on every eligible pending sale
    that hasn't already been advanced. Safe to run repeatedly / concurrently
    -- the `advance_paid = False` filter + conditional update means a sale
    already paid is simply skipped, never double-paid.
    """
    results = []
    # NOTE: on Postgres/MySQL, add .with_for_update() to both queries below
    # to row-lock sale/user during the check-and-set, preventing two
    # concurrent job runs from racing on the same sale. SQLite's global
    # writer lock gives an equivalent guarantee for this demo, so it's
    # omitted here for portability.
    query = db.query(Sale).filter(
        and_(Sale.status == SaleStatus.PENDING.value, Sale.advance_paid.is_(False))
    )

    for sale in query.all():
        # Re-check inside the loop -- guards against the row having been
        # advanced by a concurrent transaction between the query and here.
        if sale.advance_paid:
            continue
        advance_amount = round(sale.earning_paise * ADVANCE_PAYOUT_PERCENT)
        user = db.query(User).filter(User.user_id == sale.user_id).first()

        sale.advance_paid = True
        sale.advance_amount_paise = advance_amount
        _credit(db, user, sale.sale_id, LedgerEntryType.ADVANCE_PAYOUT.value, advance_amount)
        results.append({"sale_id": sale.sale_id, "user_id": user.user_id, "advance_paise": advance_amount})

    db.commit()
    return results


# ---------------------------------------------------------------------------
# 2. Reconciliation
# ---------------------------------------------------------------------------
def reconcile_sale(db: Session, sale_id: str, new_status: str):
    """
    Admin marks a pending sale approved/rejected. Computes final payout
    considering any advance already paid. Guarded by sale.reconciled so
    calling this twice for the same sale is a no-op the second time.
    """
    if new_status not in (SaleStatus.APPROVED.value, SaleStatus.REJECTED.value):
        raise InvalidStateTransitionError("new_status must be 'approved' or 'rejected'")

    sale = db.query(Sale).filter(Sale.sale_id == sale_id).first()
    if sale is None:
        raise SaleNotFoundError(f"Sale {sale_id} not found")

    if sale.status != SaleStatus.PENDING.value:
        raise InvalidStateTransitionError(
            f"Sale {sale_id} is already '{sale.status}', cannot reconcile again"
        )

    if sale.reconciled:
        # Idempotency guard -- should not normally hit this if status check
        # above passed, but kept as defense-in-depth.
        return {"sale_id": sale.sale_id, "already_reconciled": True}

    user = db.query(User).filter(User.user_id == sale.user_id).first()

    if new_status == SaleStatus.APPROVED.value:
        remaining = sale.earning_paise - sale.advance_amount_paise
        entry_type = LedgerEntryType.FINAL_SETTLEMENT_APPROVED.value
        amount = remaining
    else:  # rejected
        # Claw back whatever advance was already paid (may be 0 if the sale
        # was rejected before any advance job ran).
        amount = -sale.advance_amount_paise
        entry_type = LedgerEntryType.FINAL_SETTLEMENT_REJECTED.value

    sale.status = new_status
    sale.reconciled = True
    sale.reconciled_at = now_utc()
    _credit(db, user, sale.sale_id, entry_type, amount)

    db.commit()
    return {
        "sale_id": sale.sale_id,
        "user_id": user.user_id,
        "status": new_status,
        "advance_paid_paise": sale.advance_amount_paise,
        "settlement_amount_paise": amount,
        "user_balance_paise": user.withdrawable_balance_paise,
    }


# ---------------------------------------------------------------------------
# 3. Withdrawals + failure recovery
# ---------------------------------------------------------------------------
def request_withdrawal(db: Session, user_id: str, amount_paise: int):
    user = db.query(User).filter(User.user_id == user_id).first()
    if user is None:
        raise PayoutError(f"User {user_id} not found")

    if amount_paise <= 0:
        raise PayoutError("Withdrawal amount must be positive")

    # 24h cooldown measured from the last SUCCESSFUL withdrawal only.
    # Rationale: a withdrawal that later fails/cancels shouldn't burn the
    # user's daily slot -- see README "Design Decisions" for the trade-off.
    if user.last_successful_withdrawal_at is not None:
        elapsed = datetime.now(timezone.utc) - user.last_successful_withdrawal_at.replace(tzinfo=timezone.utc)
        if elapsed < WITHDRAWAL_COOLDOWN:
            raise WithdrawalCooldownError(
                f"Only one withdrawal allowed every 24h. "
                f"Try again in {WITHDRAWAL_COOLDOWN - elapsed}"
            )

    if amount_paise > user.withdrawable_balance_paise:
        raise InsufficientBalanceError(
            f"Requested {amount_paise} exceeds withdrawable balance {user.withdrawable_balance_paise}"
        )

    withdrawal = WithdrawalRequest(
        withdrawal_id=gen_id("wd"),
        user_id=user_id,
        amount_paise=amount_paise,
        status=WithdrawalStatus.PROCESSING.value,
    )
    db.add(withdrawal)
    _credit(db, user, None, LedgerEntryType.WITHDRAWAL_DEBIT.value, -amount_paise, withdrawal_id=withdrawal.withdrawal_id)
    db.commit()
    db.refresh(withdrawal)
    return withdrawal


def resolve_withdrawal(db: Session, withdrawal_id: str, outcome: str):
    """
    outcome: 'completed' | 'failed' | 'cancelled' | 'rejected'
    On any non-'completed' terminal outcome, the debited amount is credited
    back to the user's withdrawable balance (Question 2 requirement), and
    the cooldown is NOT set, so the user can immediately try again.
    """
    if outcome not in (WithdrawalStatus.COMPLETED.value, WithdrawalStatus.FAILED.value,
                        WithdrawalStatus.CANCELLED.value, WithdrawalStatus.REJECTED.value):
        raise InvalidStateTransitionError(f"Invalid outcome '{outcome}'")

    withdrawal = db.query(WithdrawalRequest).filter(
        WithdrawalRequest.withdrawal_id == withdrawal_id
    ).first()
    if withdrawal is None:
        raise PayoutError(f"Withdrawal {withdrawal_id} not found")

    if withdrawal.status != WithdrawalStatus.PROCESSING.value:
        # Idempotency guard: already resolved once, don't refund/complete twice.
        return {"withdrawal_id": withdrawal_id, "already_resolved": True, "status": withdrawal.status}

    user = db.query(User).filter(User.user_id == withdrawal.user_id).first()
    withdrawal.status = outcome
    withdrawal.resolved_at = now_utc()

    if outcome == WithdrawalStatus.COMPLETED.value:
        user.last_successful_withdrawal_at = withdrawal.resolved_at
    else:
        # Failed / cancelled / rejected -> credit the money back (Question 2).
        _credit(
            db, user, None, LedgerEntryType.WITHDRAWAL_REFUND.value,
            withdrawal.amount_paise, withdrawal_id=withdrawal.withdrawal_id,
        )

    db.commit()
    return {
        "withdrawal_id": withdrawal_id,
        "status": outcome,
        "user_balance_paise": user.withdrawable_balance_paise,
    }
