from fastapi import FastAPI, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database import Base, engine, get_db
from app import models, schemas
from app.services import payout_service as svc

Base.metadata.create_all(bind=engine)

app = FastAPI(title="User Payout Management System")


# ---------------------------------------------------------------------------
# Setup / master data
# ---------------------------------------------------------------------------
@app.post("/users", response_model=schemas.UserBalanceOut)
def create_user(payload: schemas.UserCreate, db: Session = Depends(get_db)):
    if db.query(models.User).filter(models.User.user_id == payload.user_id).first():
        raise HTTPException(409, "User already exists")
    user = models.User(user_id=payload.user_id, name=payload.name)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@app.post("/brands")
def create_brand(payload: schemas.BrandCreate, db: Session = Depends(get_db)):
    if db.query(models.Brand).filter(models.Brand.brand_id == payload.brand_id).first():
        raise HTTPException(409, "Brand already exists")
    brand = models.Brand(brand_id=payload.brand_id, name=payload.name)
    db.add(brand)
    db.commit()
    return {"brand_id": brand.brand_id, "name": brand.name}


# ---------------------------------------------------------------------------
# Sales
# ---------------------------------------------------------------------------
@app.post("/sales", response_model=schemas.SaleOut)
def create_sale(payload: schemas.SaleCreate, db: Session = Depends(get_db)):
    if not db.query(models.User).filter(models.User.user_id == payload.user_id).first():
        raise HTTPException(404, "User not found")
    if not db.query(models.Brand).filter(models.Brand.brand_id == payload.brand_id).first():
        raise HTTPException(404, "Brand not found")

    sale = models.Sale(
        user_id=payload.user_id,
        brand_id=payload.brand_id,
        earning_paise=payload.earning_paise,
    )
    db.add(sale)
    db.commit()
    db.refresh(sale)
    return sale


@app.get("/sales/{sale_id}", response_model=schemas.SaleOut)
def get_sale(sale_id: str, db: Session = Depends(get_db)):
    sale = db.query(models.Sale).filter(models.Sale.sale_id == sale_id).first()
    if not sale:
        raise HTTPException(404, "Sale not found")
    return sale


@app.get("/users/{user_id}/sales", response_model=list[schemas.SaleOut])
def list_user_sales(user_id: str, db: Session = Depends(get_db)):
    return db.query(models.Sale).filter(models.Sale.user_id == user_id).all()


# ---------------------------------------------------------------------------
# Advance payout job (would be triggered by a cron / scheduler in prod)
# ---------------------------------------------------------------------------
@app.post("/jobs/advance-payout")
def trigger_advance_payout_job(db: Session = Depends(get_db)):
    results = svc.run_advance_payout_job(db)
    return {"advances_paid": len(results), "details": results}


# ---------------------------------------------------------------------------
# Reconciliation (admin action)
# ---------------------------------------------------------------------------
@app.post("/sales/{sale_id}/reconcile")
def reconcile(sale_id: str, payload: schemas.ReconcileRequest, db: Session = Depends(get_db)):
    try:
        return svc.reconcile_sale(db, sale_id, payload.new_status)
    except svc.SaleNotFoundError as e:
        raise HTTPException(404, str(e))
    except svc.InvalidStateTransitionError as e:
        raise HTTPException(409, str(e))


# ---------------------------------------------------------------------------
# Withdrawals
# ---------------------------------------------------------------------------
@app.post("/withdrawals")
def create_withdrawal(payload: schemas.WithdrawalCreate, db: Session = Depends(get_db)):
    try:
        wd = svc.request_withdrawal(db, payload.user_id, payload.amount_paise)
        return {
            "withdrawal_id": wd.withdrawal_id,
            "status": wd.status,
            "amount_paise": wd.amount_paise,
        }
    except svc.WithdrawalCooldownError as e:
        raise HTTPException(429, str(e))
    except svc.InsufficientBalanceError as e:
        raise HTTPException(400, str(e))
    except svc.PayoutError as e:
        raise HTTPException(404, str(e))


@app.post("/withdrawals/{withdrawal_id}/resolve")
def resolve_withdrawal(withdrawal_id: str, payload: schemas.WithdrawalResolve, db: Session = Depends(get_db)):
    try:
        return svc.resolve_withdrawal(db, withdrawal_id, payload.outcome)
    except svc.PayoutError as e:
        raise HTTPException(404, str(e))


@app.get("/users/{user_id}/balance", response_model=schemas.UserBalanceOut)
def get_balance(user_id: str, db: Session = Depends(get_db)):
    user = db.query(models.User).filter(models.User.user_id == user_id).first()
    if not user:
        raise HTTPException(404, "User not found")
    return user


@app.get("/users/{user_id}/ledger")
def get_ledger(user_id: str, db: Session = Depends(get_db)):
    entries = db.query(models.LedgerEntry).filter(models.LedgerEntry.user_id == user_id).order_by(
        models.LedgerEntry.created_at
    ).all()
    return [
        {
            "entry_id": e.entry_id,
            "sale_id": e.sale_id,
            "withdrawal_id": e.withdrawal_id,
            "type": e.entry_type,
            "amount_paise": e.amount_paise,
            "created_at": e.created_at,
        }
        for e in entries
    ]
