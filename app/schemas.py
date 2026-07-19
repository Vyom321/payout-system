from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime


class UserCreate(BaseModel):
    user_id: str
    name: str


class BrandCreate(BaseModel):
    brand_id: str
    name: str


class SaleCreate(BaseModel):
    user_id: str
    brand_id: str
    earning_paise: int = Field(gt=-1)


class SaleOut(BaseModel):
    sale_id: str
    user_id: str
    brand_id: str
    earning_paise: int
    status: str
    advance_paid: bool
    advance_amount_paise: int
    reconciled: bool

    class Config:
        from_attributes = True


class ReconcileRequest(BaseModel):
    new_status: str  # 'approved' | 'rejected'


class WithdrawalCreate(BaseModel):
    user_id: str
    amount_paise: int = Field(gt=0)


class WithdrawalResolve(BaseModel):
    outcome: str  # 'completed' | 'failed' | 'cancelled' | 'rejected'


class UserBalanceOut(BaseModel):
    user_id: str
    withdrawable_balance_paise: int
    last_successful_withdrawal_at: Optional[datetime]

    class Config:
        from_attributes = True
