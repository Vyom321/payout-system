-- =========================================================
-- User Payout Management System — Database Schema
-- All money columns are stored as INTEGER PAISE (1 INR = 100 paise)
-- to avoid floating point rounding errors in financial calculations.
-- =========================================================

CREATE TABLE users (
    user_id             VARCHAR(64) PRIMARY KEY,
    name                VARCHAR(128) NOT NULL,
    withdrawable_balance_paise BIGINT NOT NULL DEFAULT 0,   -- can go negative (clawback scenario)
    last_successful_withdrawal_at TIMESTAMP NULL,
    created_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE brands (
    brand_id            VARCHAR(64) PRIMARY KEY,
    name                VARCHAR(128) NOT NULL
);

CREATE TABLE sales (
    sale_id             VARCHAR(64) PRIMARY KEY,           -- UUID
    user_id             VARCHAR(64) NOT NULL REFERENCES users(user_id),
    brand_id            VARCHAR(64) NOT NULL REFERENCES brands(brand_id),
    earning_paise       BIGINT NOT NULL CHECK (earning_paise >= 0),
    status              VARCHAR(16) NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending','approved','rejected')),
    advance_paid        BOOLEAN NOT NULL DEFAULT FALSE,     -- idempotency guard
    advance_amount_paise BIGINT NOT NULL DEFAULT 0,
    reconciled          BOOLEAN NOT NULL DEFAULT FALSE,     -- idempotency guard
    reconciled_at       TIMESTAMP NULL,
    created_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX idx_sales_user_status ON sales(user_id, status);
CREATE INDEX idx_sales_advance_pending ON sales(status, advance_paid) WHERE status = 'pending';

-- Every money movement is recorded here — this is the single source of truth
-- (ledger pattern). user.withdrawable_balance_paise is a derived/cached value
-- kept in sync transactionally with this table.
CREATE TABLE ledger_entries (
    entry_id            VARCHAR(64) PRIMARY KEY,            -- UUID
    user_id             VARCHAR(64) NOT NULL REFERENCES users(user_id),
    sale_id             VARCHAR(64) NULL REFERENCES sales(sale_id),
    withdrawal_id       VARCHAR(64) NULL,                    -- set for withdrawal-related entries
    entry_type          VARCHAR(32) NOT NULL
                        CHECK (entry_type IN (
                            'ADVANCE_PAYOUT',            -- +10% credit on pending sale
                            'FINAL_SETTLEMENT_APPROVED',  -- + (earning - advance) on approval
                            'FINAL_SETTLEMENT_REJECTED',  -- - advance on rejection
                            'WITHDRAWAL_DEBIT',           -- - amount when withdrawal initiated
                            'WITHDRAWAL_REFUND'           -- + amount when withdrawal fails/cancelled/rejected
                        )),
    amount_paise         BIGINT NOT NULL,                    -- signed: +credit / -debit
    created_at           TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX idx_ledger_user ON ledger_entries(user_id);
CREATE INDEX idx_ledger_sale ON ledger_entries(sale_id);

-- Idempotency: a sale can have at most ONE advance payout entry
-- and at most ONE final-settlement entry. Enforced at the app layer
-- via sales.advance_paid / sales.reconciled flags updated in the SAME
-- transaction as the ledger insert (see payout_service.py).

CREATE TABLE withdrawal_requests (
    withdrawal_id        VARCHAR(64) PRIMARY KEY,            -- UUID
    user_id              VARCHAR(64) NOT NULL REFERENCES users(user_id),
    amount_paise         BIGINT NOT NULL CHECK (amount_paise > 0),
    status               VARCHAR(16) NOT NULL DEFAULT 'processing'
                        CHECK (status IN ('processing','completed','failed','cancelled','rejected')),
    created_at           TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    resolved_at          TIMESTAMP NULL
);

CREATE INDEX idx_withdrawal_user ON withdrawal_requests(user_id, created_at);
