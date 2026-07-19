# User Payout Management System — Low-Level Design

A backend system that manages affiliate-sale payouts: 10% advance on pending
sales, final settlement on reconciliation, and controlled withdrawals with
failure recovery.

**Stack:** Python 3.11+, FastAPI, SQLAlchemy (SQLite for local/demo — swap
the connection string for Postgres in production), pytest.

---

## 1. Problem Recap

1. Sale enters as `pending` → user gets a 10% **advance payout** (once, ever).
2. Admin reconciles → sale becomes `approved` or `rejected` → **final
   settlement**, netting out the advance already paid.
3. Withdrawals are capped at one per 24 hours.
4. If a withdrawal later fails/is cancelled/rejected, the money is credited
   back and the user can withdraw again.

---

## 2. Core Design Decision: Ledger Pattern

Instead of just mutating a `balance` column, every money movement is written
as an immutable row in `ledger_entries` (append-only, signed amounts). The
`users.withdrawable_balance_paise` column is a **cached, denormalized sum**
of the ledger, updated in the same DB transaction as the ledger insert.

**Why:** payout systems get audited. "Why does this user have ₹4,532?" needs
to be answerable by replaying entries, not by trusting a single mutable
number. It also makes idempotency and debugging tractable — if a bug ever
causes balance drift, `SUM(amount_paise) GROUP BY user_id` tells you the
truth and you diff it against the cached column.

All money is stored as **integer paise** (1 INR = 100 paise), never floats,
to avoid rounding-error bugs compounding across thousands of transactions.

---

## 3. Schema (see `schema.sql` for full DDL)

```
users (user_id PK, name, withdrawable_balance_paise, last_successful_withdrawal_at)
brands (brand_id PK, name)
sales (sale_id PK, user_id FK, brand_id FK, earning_paise, status,
       advance_paid, advance_amount_paise, reconciled, reconciled_at)
ledger_entries (entry_id PK, user_id FK, sale_id FK NULL, withdrawal_id NULL,
                entry_type, amount_paise, created_at)
withdrawal_requests (withdrawal_id PK, user_id FK, amount_paise, status,
                      created_at, resolved_at)
```

**Relationships:** `User 1—N Sale`, `User 1—N LedgerEntry`,
`User 1—N WithdrawalRequest`, `Sale 1—N LedgerEntry` (a sale can produce at
most 2: one `ADVANCE_PAYOUT`, one `FINAL_SETTLEMENT_*`).

**Indexes:** `sales(user_id, status)` for per-user queries;
`sales(status, advance_paid)` (partial, `WHERE status='pending'`) so the
advance-payout batch job scans only eligible rows, not the whole table.

---

## 4. Class Design

- **`User`, `Brand`, `Sale`, `LedgerEntry`, `WithdrawalRequest`** — SQLAlchemy
  ORM models (`app/models.py`), i.e. the persistence layer.
- **`payout_service.py`** — all business logic lives here, not in the API
  routes. Functions: `run_advance_payout_job`, `reconcile_sale`,
  `request_withdrawal`, `resolve_withdrawal`. Keeping this separate from
  FastAPI means the same logic is reusable from a CLI, a cron job, or a
  message-queue consumer without dragging in HTTP concerns.
- **Custom exceptions** (`PayoutError` and subclasses) let the API layer
  translate business-rule violations into the right HTTP status codes
  (400/404/409/429) without the service layer knowing about HTTP at all.

---

## 5. API Endpoints

| Method | Path | Purpose |
|---|---|---|
| POST | `/users` | Create a user |
| POST | `/brands` | Create a brand |
| POST | `/sales` | Log a new pending sale |
| GET | `/sales/{sale_id}` | Fetch a sale |
| GET | `/users/{user_id}/sales` | List a user's sales |
| POST | `/jobs/advance-payout` | Run the advance-payout batch job (idempotent — call from a cron) |
| POST | `/sales/{sale_id}/reconcile` | Admin marks a sale `approved`/`rejected`, triggers final settlement |
| POST | `/withdrawals` | User requests a withdrawal (enforces 24h cooldown + balance check) |
| POST | `/withdrawals/{id}/resolve` | Mark a withdrawal `completed`/`failed`/`cancelled`/`rejected` (handles refund) |
| GET | `/users/{user_id}/balance` | Current withdrawable balance |
| GET | `/users/{user_id}/ledger` | Full audit trail for a user |

Interactive docs at `/docs` once the server is running (FastAPI auto-generates
Swagger UI).

---

## 6. Business Rules → Implementation

### Advance payout, exactly once
`sales.advance_paid` is a boolean guard. The batch job filters
`WHERE status='pending' AND advance_paid=false`, and sets the flag to `true`
in the **same transaction** as the ledger credit. Running the job twice, or
running it concurrently from two workers, cannot double-pay a sale — the
second run's filter simply excludes already-paid rows. (In Postgres/MySQL,
add `SELECT ... FOR UPDATE` for airtight row-locking under concurrency;
noted inline in the code. SQLite's single-writer model gives the same
guarantee for this demo.)

### Final settlement
- **Approved:** `remaining = earning - advance_already_paid` → credited.
- **Rejected:** `adjustment = -advance_already_paid` → debited (clawback).
  If a sale is rejected *before* any advance job ran, `advance_amount_paise`
  is `0`, so the adjustment is correctly `0` — no advance to claw back.
- `sales.reconciled` is the idempotency guard here, mirroring
  `advance_paid`. Re-reconciling an already-`approved`/`rejected` sale is
  rejected with `409 Conflict`.

### One withdrawal per 24 hours
Tracked via `users.last_successful_withdrawal_at`, updated **only when a
withdrawal resolves as `completed`**. This is a deliberate interpretation
choice — see Trade-offs below.

### Failed payout recovery
`resolve_withdrawal` credits the debited amount back via a
`WITHDRAWAL_REFUND` ledger entry for any outcome other than `completed`, and
crucially does **not** touch `last_successful_withdrawal_at` — so a failed
withdrawal never costs the user their daily attempt.

---

## 7. Edge Cases Handled

| Edge case | Handling |
|---|---|
| Advance-payout job runs twice / concurrently | `advance_paid` flag + filtered query — no double pay |
| Sale rejected before it was ever advanced | `advance_amount_paise` defaults to 0, adjustment is 0 |
| Reconciling an already-reconciled sale | `409` via `InvalidStateTransitionError` |
| Withdrawal exceeds balance | `400` via `InsufficientBalanceError` |
| Withdrawal inside 24h of last **successful** withdrawal | `429` via `WithdrawalCooldownError` |
| Withdrawal fails/cancels/rejects | Amount refunded immediately; cooldown untouched |
| Negative balance (rejected clawback exceeds current balance) | Allowed — `withdrawable_balance_paise` has no non-negative constraint, so a user who over-withdrew against since-rejected sales carries a negative balance until future settlements cover it. Withdrawal requests still can't push it further negative (checked against current balance). |
| Money precision | Integer paise throughout — no floats in any monetary column |
| Duplicate resolve of same withdrawal | Guarded — first call wins, second is a no-op returning `already_resolved: true` |

---

## 8. Trade-offs & Things I'd Revisit With More Time

- **24h window semantics:** I anchored the cooldown to the last
  *successful* withdrawal rather than the last *attempted* one. The
  assignment's Question 2 ("allow the user to initiate another withdrawal")
  reads most naturally as: a failed attempt shouldn't burn the daily slot.
  An alternative, stricter reading (rate-limit *attempts*, not successes)
  is a one-line change if that's actually the intended behavior.
- **SQLite vs Postgres:** SQLite is used for zero-setup local running. In
  production I'd move to Postgres and add explicit `SELECT FOR UPDATE` on
  the sale/user rows during the advance job and withdrawal flow to guard
  against races under real concurrency (noted as comments in the code).
  I did not build a distributed lock / outbox pattern since a single DB
  transaction is sufficient at this scale.
- **Batch vs event-driven advance payout:** modeled as a job you trigger
  (`POST /jobs/advance-payout`) rather than firing automatically the instant
  a sale is created, since "the job runs multiple times" language in the
  spec implies a scheduled/cron model.
- **No auth/authz layer:** admin-only endpoints (`/sales/{id}/reconcile`,
  job trigger) have no role check. In production these would sit behind an
  internal-admin auth middleware — left out to keep the demo's surface area
  focused on the payout logic itself.

---

## 9. Running It

```bash
pip install -r requirements.txt

# run the API
uvicorn app.main:app --reload
# → Swagger UI at http://127.0.0.1:8000/docs

# run tests (includes the assignment's exact worked example: ₹68 final payout)
pytest tests/ -v
```
