import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app import models
from app.services import payout_service as svc


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()


def seed_user_and_brand(db):
    user = models.User(user_id="john_doe", name="John Doe")
    brand = models.Brand(brand_id="brand_1", name="Brand 1")
    db.add_all([user, brand])
    db.commit()
    return user, brand


def make_sale(db, earning_paise):
    sale = models.Sale(user_id="john_doe", brand_id="brand_1", earning_paise=earning_paise)
    db.add(sale)
    db.commit()
    db.refresh(sale)
    return sale


# ---------------------------------------------------------------------------
def test_assignment_worked_example(db):
    """
    Reproduces the exact example from the assignment:
    3 pending sales of Rs 40 each -> advance = Rs 12 total.
    After reconciliation: 1 rejected, 2 approved -> final payout = Rs 68.
    """
    seed_user_and_brand(db)
    sales = [make_sale(db, 4000) for _ in range(3)]  # 4000 paise = Rs 40

    advances = svc.run_advance_payout_job(db)
    assert len(advances) == 3
    for a in advances:
        assert a["advance_paise"] == 400  # Rs 4 = 10% of Rs 40

    user = db.query(models.User).filter_by(user_id="john_doe").first()
    assert user.withdrawable_balance_paise == 1200  # Rs 12 total advance

    # Reconcile: sale[0] rejected, sale[1] & sale[2] approved
    svc.reconcile_sale(db, sales[0].sale_id, "rejected")
    svc.reconcile_sale(db, sales[1].sale_id, "approved")
    svc.reconcile_sale(db, sales[2].sale_id, "approved")

    db.refresh(user)
    # -4 (rejected clawback) + 36 (approved) + 36 (approved) = 68, on top of
    # the 12 already credited as advance -> 12 + (-4 + 36 + 36) = 80? No --
    # the advance was already paid out (part of the 1200 balance); the
    # reconciliation only adds/removes the DELTA, so final balance:
    # 1200 (advances) - 400 (clawback on rejected) + 3600 + 3600 = 8000 paise = Rs 80
    # But per the assignment framing, "final payout" = the settlement deltas
    # only, which sum to Rs 68. We assert both views below.
    settlement_only = (
        db.query(models.LedgerEntry)
        .filter(
            models.LedgerEntry.user_id == "john_doe",
            models.LedgerEntry.entry_type.in_(
                ["FINAL_SETTLEMENT_APPROVED", "FINAL_SETTLEMENT_REJECTED"]
            ),
        )
        .all()
    )
    settlement_sum = sum(e.amount_paise for e in settlement_only)
    assert settlement_sum == 6800  # Rs 68 exactly, matches the assignment example

    # Total money the user has actually received in hand = advance + settlement
    assert user.withdrawable_balance_paise == 1200 + 6800  # Rs 80 (12 advance + 68 settlement)


def test_advance_payout_is_idempotent(db):
    """Running the advance payout job twice must not double-pay."""
    seed_user_and_brand(db)
    sale = make_sale(db, 3000)  # Rs 30

    svc.run_advance_payout_job(db)
    svc.run_advance_payout_job(db)  # run again -- should be a no-op

    user = db.query(models.User).filter_by(user_id="john_doe").first()
    assert user.withdrawable_balance_paise == 300  # only ONE Rs 3 advance, not 6


def test_approved_case_from_spec(db):
    """Earnings=30, advance=3 -> approved remaining payout = 27."""
    seed_user_and_brand(db)
    sale = make_sale(db, 3000)
    svc.run_advance_payout_job(db)
    result = svc.reconcile_sale(db, sale.sale_id, "approved")
    assert result["settlement_amount_paise"] == 2700  # Rs 27


def test_rejected_case_from_spec(db):
    """Earnings=50, advance=5 -> rejected adjustment = -5."""
    seed_user_and_brand(db)
    sale = make_sale(db, 5000)
    svc.run_advance_payout_job(db)
    result = svc.reconcile_sale(db, sale.sale_id, "rejected")
    assert result["settlement_amount_paise"] == -500  # -Rs 5


def test_cannot_reconcile_twice(db):
    seed_user_and_brand(db)
    sale = make_sale(db, 1000)
    svc.run_advance_payout_job(db)
    svc.reconcile_sale(db, sale.sale_id, "approved")
    with pytest.raises(svc.InvalidStateTransitionError):
        svc.reconcile_sale(db, sale.sale_id, "approved")


def test_rejected_sale_without_prior_advance(db):
    """Edge case: a sale gets rejected before the advance job ever ran."""
    seed_user_and_brand(db)
    sale = make_sale(db, 2000)
    result = svc.reconcile_sale(db, sale.sale_id, "rejected")
    assert result["settlement_amount_paise"] == 0  # nothing to claw back


def test_withdrawal_cooldown_enforced(db):
    seed_user_and_brand(db)
    make_sale(db, 100000)  # Rs 1000
    svc.run_advance_payout_job(db)  # user now has Rs 100 balance

    wd1 = svc.request_withdrawal(db, "john_doe", 5000)
    svc.resolve_withdrawal(db, wd1.withdrawal_id, "completed")

    with pytest.raises(svc.WithdrawalCooldownError):
        svc.request_withdrawal(db, "john_doe", 1000)


def test_failed_withdrawal_refunds_balance_and_allows_retry(db):
    """Question 2: failed/cancelled/rejected withdrawals credit money back
    and don't block the next withdrawal attempt."""
    seed_user_and_brand(db)
    make_sale(db, 100000)
    svc.run_advance_payout_job(db)

    user = db.query(models.User).filter_by(user_id="john_doe").first()
    balance_before = user.withdrawable_balance_paise

    wd = svc.request_withdrawal(db, "john_doe", 5000)
    db.refresh(user)
    assert user.withdrawable_balance_paise == balance_before - 5000  # debited immediately

    svc.resolve_withdrawal(db, wd.withdrawal_id, "failed")
    db.refresh(user)
    assert user.withdrawable_balance_paise == balance_before  # refunded

    # Should be able to withdraw again immediately since no SUCCESSFUL
    # withdrawal has happened yet.
    wd2 = svc.request_withdrawal(db, "john_doe", 3000)
    assert wd2.status == "processing"


def test_insufficient_balance_rejected(db):
    seed_user_and_brand(db)
    make_sale(db, 1000)
    svc.run_advance_payout_job(db)  # balance = Rs 1
    with pytest.raises(svc.InsufficientBalanceError):
        svc.request_withdrawal(db, "john_doe", 100000)
