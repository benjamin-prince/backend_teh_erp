"""TEHTEK — Finance Extended Router.
Covers: income, finance_expenses, locations, money_accounts,
        debts, receivables, summary.

Register in main.py BEFORE finance_router so /finance/expenses
is served by this router (finance_expenses table) not the old one.
"""
from datetime import date, datetime
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user, require_permission
from app.modules.finance.models import Debt, DebtPayment
from app.modules.finance.extended_models import (
    IncomeRecord, FinanceExpense, Location, MoneyAccount, MoneyTransfer,
    Receivable, BudgetLine,
)

router = APIRouter(
    prefix="/api/v1/finance",
    tags=["finance-extended"],
    dependencies=[Depends(get_current_user)],
)

# ── Number generators ─────────────────────────────────────────────────────────


def _in_period(q, col, period: Optional[str], date_from: Optional[date] = None, date_to: Optional[date] = None):
    """Filter q on col: a custom range (date_from..date_to, both included) wins over period
    ("today" | "month" | "year"; anything else = all time)."""
    if date_from or date_to:
        if date_from:
            q = q.filter(func.date(col) >= date_from)
        if date_to:
            q = q.filter(func.date(col) <= date_to)
        return q
    now = datetime.utcnow()
    if period == "today":
        return q.filter(func.date(col) == now.date())
    if period == "month":
        return q.filter(func.extract("year", col) == now.year, func.extract("month", col) == now.month)
    if period == "year":
        return q.filter(func.extract("year", col) == now.year)
    return q


NO_ACCOUNT = ("Choose the account or safebox the money went into or came out of "
              "(or set a default account for this payment method in Finance > Accounts).")

def _require_cheque_photo(method: Optional[str], receipt_url: Optional[str]):
    if (method or "").lower() == "cheque" and not (receipt_url or "").strip():
        raise HTTPException(422, "Attach a photo of the cheque.")


def _account_for(db: Session, company_id: int, account_id: Optional[int], method: Optional[str]) -> MoneyAccount:
    """No business money outside an account or a location safebox: the account given, else the
    default account for the payment method; refused when there is neither."""
    from app.modules.finance.ledger import default_account
    aid = account_id or default_account(db, company_id, method)
    if not aid:
        raise HTTPException(422, NO_ACCOUNT)
    acc = db.query(MoneyAccount).filter_by(id=aid, company_id=company_id, is_active=True).first()
    if not acc:
        raise HTTPException(404, "Money account not found")
    return acc


def _move(db: Session, acc: Optional[MoneyAccount], amount, currency, amount_base, sign: int):
    """Money in (+1) or out (-1) of an account, in the account's currency."""
    if not acc:
        return
    from app.modules.finance.ledger import account_amount
    acc.current_balance = float(acc.current_balance or 0) + sign * account_amount(db, acc.id, amount, currency, amount_base)


def _next_number(db: Session, model, col, prefix: str, company_id: int) -> str:
    """Generate INC-2026-05-0001 style numbers per company per month."""
    now = datetime.utcnow()
    ym = f"{now.year}-{now.month:02d}"
    count = (
        db.query(func.count(model.id))
        .filter(
            col == company_id,
            func.extract("year",  model.created_at) == now.year,
            func.extract("month", model.created_at) == now.month,
        )
        .scalar()
    ) or 0
    return f"{prefix}-{ym}-{(count + 1):04d}"


# ── Pydantic schemas ──────────────────────────────────────────────────────────

class IncomeCreate(BaseModel):
    date:             str
    description:      str
    category:         str
    ref_model:        Optional[str] = None
    ref_id:           Optional[int] = None
    ref_label:        Optional[str] = None
    amount:           float
    currency:         str = "XAF"
    exchange_rate:    float = 1.0
    payment_method:   str = "cash"
    money_account_id: Optional[int] = None
    status:           str = "received"
    notes:            Optional[str] = None
    receipt_url:      Optional[str] = None


class ExpenseCreate(BaseModel):
    date:             str
    description:      str
    category:         str
    ref_model:        Optional[str] = None
    ref_id:           Optional[int] = None
    ref_label:        Optional[str] = None
    amount:           float
    currency:         str = "XAF"
    exchange_rate:    float = 1.0
    payment_method:   Optional[str] = None
    money_account_id: Optional[int] = None
    status:           str = "pending"
    notes:            Optional[str] = None
    receipt_url:      Optional[str] = None


class LocationCreate(BaseModel):
    name:                    str
    type:                    str
    address:                 Optional[str] = None
    city:                    str
    country:                 str = "Cameroon"
    currency:                str = "XAF"
    rent_monthly:            float = 0
    electricity_monthly:     float = 0
    water_monthly:           float = 0
    internet_monthly:        float = 0
    other_utilities_monthly: float = 0
    lease_start:             Optional[str] = None
    lease_end:               Optional[str] = None
    next_payment_due:        Optional[str] = None
    landlord_name:           Optional[str] = None
    landlord_contact:        Optional[str] = None
    notes:                   Optional[str] = None


class DebtCreate(BaseModel):
    creditor_name:    str
    creditor_type:    str
    purpose:          str
    ref_model:        Optional[str] = None
    ref_id:           Optional[int] = None
    ref_label:        Optional[str] = None
    principal:        float
    outstanding:      Optional[float] = None
    monthly_payment:  Optional[float] = None
    interest_rate:    Optional[float] = None
    start_date:       str
    end_date:         Optional[str] = None
    next_due_date:    Optional[str] = None
    currency:         str = "XAF"
    exchange_rate:    float = 1.0
    notes:            Optional[str] = None


class DebtPaymentCreate(BaseModel):
    amount:           float
    payment_date:     Optional[str] = None
    money_account_id: Optional[int] = None
    payment_method:   str = "bank_transfer"
    note:             Optional[str] = None


class DebtUpdate(BaseModel):
    status:         Optional[str] = None
    outstanding:    Optional[float] = None
    next_due_date:  Optional[str] = None
    notes:          Optional[str] = None


class ReceivableCreate(BaseModel):
    client_name:    str
    client_id:      Optional[int] = None
    invoice_number: Optional[str] = None
    ref_model:      str
    ref_id:         Optional[int] = None
    ref_label:      str
    amount:         float
    currency:       str = "XAF"
    exchange_rate:  float = 1.0
    issue_date:     str
    due_date:       str
    notes:          Optional[str] = None


class CollectPayment(BaseModel):
    amount:           float
    money_account_id: Optional[int] = None
    payment_method:   str = "cash"
    note:             Optional[str] = None


def _parse_date(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


# ══════════════════════════════════════════════════════════════════════════════
# INCOME
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/income")
def list_income(
    skip:     int = 0,
    limit:    int = 100,
    period:   Optional[str] = None,   # "today" | "month" | "year"
    category: Optional[str] = None,
    date_from: Optional[date] = None,
    date_to:   Optional[date] = None,
    money_account_id: Optional[int] = None,
    db:       Session = Depends(get_db),
    current_user=Depends(require_permission("finance:income")),
):
    q = db.query(IncomeRecord).filter(
        IncomeRecord.company_id == current_user.company_id,
        IncomeRecord.deleted_at.is_(None),
    )
    if category:
        q = q.filter(IncomeRecord.category == category)
    q = _in_period(q, IncomeRecord.date, period, date_from, date_to)
    if money_account_id:
        q = q.filter(IncomeRecord.money_account_id == money_account_id)
    records = q.order_by(IncomeRecord.date.desc()).offset(skip).limit(limit).all()

    # Resolve the underlying source type for income tied to an invoice
    # (the invoice itself carries order / service_project / shipment / …).
    from app.modules.finance.models import Invoice
    inv_ids = [r.ref_id for r in records if r.ref_model == "invoice" and r.ref_id]
    inv_src = {}
    if inv_ids:
        for inv in db.query(Invoice).filter(Invoice.id.in_(inv_ids)).all():
            src = inv.ref_model or "invoice"
            if src == "service_project":
                src = "project"
            inv_src[inv.id] = src

    for r in records:
        if r.money_account_id:
            acc = db.query(MoneyAccount).filter_by(id=r.money_account_id).first()
            r.__dict__['money_account_name'] = acc.name if acc else None
        else:
            r.__dict__['money_account_name'] = None
        # Normalized source type for filtering (order | project | shipment | …)
        if r.ref_model == "invoice" and r.ref_id in inv_src:
            r.__dict__['source_model'] = inv_src[r.ref_id]
        elif r.ref_model == "service_project":
            r.__dict__['source_model'] = "project"
        else:
            r.__dict__['source_model'] = r.ref_model
    return records


@router.post("/income", status_code=201)
def create_income(
    body: IncomeCreate,
    db:   Session = Depends(get_db),
    current_user=Depends(require_permission("finance:income")),
):
    number     = _next_number(db, IncomeRecord, IncomeRecord.company_id, "INC", current_user.company_id)
    if body.currency.upper() != "XAF" and body.exchange_rate == 1:
        from app.modules.finance.ledger import _rate
        body.exchange_rate = _rate(db, body.currency)
    amount_base = body.amount * body.exchange_rate
    acc = _account_for(db, current_user.company_id, body.money_account_id, body.payment_method) if body.status == "received" else None
    if body.status == "received":
        _require_cheque_photo(body.payment_method, body.receipt_url)
    record = IncomeRecord(
        company_id    = current_user.company_id,
        branch_id     = current_user.branch_id,
        income_number = number,
        date          = _parse_date(body.date) or datetime.utcnow(),
        description   = body.description,
        category      = body.category,
        ref_model     = body.ref_model,
        ref_id        = body.ref_id,
        ref_label     = body.ref_label,
        amount        = body.amount,
        currency      = body.currency,
        exchange_rate = body.exchange_rate,
        amount_base   = amount_base,
        payment_method   = body.payment_method,
        money_account_id = acc.id if acc else (body.money_account_id or None),
        status        = body.status,
        notes         = body.notes,
        receipt_url   = body.receipt_url,
        created_by    = current_user.id,
    )
    db.add(record)
    _move(db, acc, body.amount, body.currency, amount_base, +1)
    db.commit()
    db.refresh(record)
    return record


@router.get("/income/{income_id}")
def get_income(
    income_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:income")),
):
    rec = db.query(IncomeRecord).filter_by(id=income_id, company_id=current_user.company_id).first()
    if not rec:
        raise HTTPException(404, "Income entry not found")
    return rec


@router.delete("/income/{income_id}", status_code=204)
def delete_income(
    income_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:income")),
):
    rec = db.query(IncomeRecord).filter_by(id=income_id, company_id=current_user.company_id).first()
    if not rec:
        raise HTTPException(404, "Income entry not found")
    if rec.deleted_at is None and rec.status == "received" and rec.money_account_id:
        acc = db.query(MoneyAccount).filter_by(id=rec.money_account_id, company_id=current_user.company_id).first()
        _move(db, acc, rec.amount, rec.currency, rec.amount_base, -1)
    rec.deleted_at = datetime.utcnow()
    db.commit()


# ══════════════════════════════════════════════════════════════════════════════
# FINANCE EXPENSES  (replaces old /finance/expenses → old `expenses` table)
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/expenses")
def list_finance_expenses(
    skip:     int = 0,
    limit:    int = 100,
    period:   Optional[str] = None,
    category: Optional[str] = None,
    date_from: Optional[date] = None,
    date_to:   Optional[date] = None,
    money_account_id: Optional[int] = None,
    db:       Session = Depends(get_db),
    current_user=Depends(require_permission("finance:expenses")),
):
    q = db.query(FinanceExpense).filter(
        FinanceExpense.company_id == current_user.company_id,
        FinanceExpense.deleted_at.is_(None),
    )
    if category:
        q = q.filter(FinanceExpense.category == category)
    q = _in_period(q, FinanceExpense.date, period, date_from, date_to)
    if money_account_id:
        q = q.filter(FinanceExpense.money_account_id == money_account_id)
    records = q.order_by(FinanceExpense.date.desc()).offset(skip).limit(limit).all()
    for r in records:
        if r.money_account_id:
            acc = db.query(MoneyAccount).filter_by(id=r.money_account_id).first()
            r.__dict__['money_account_name'] = acc.name if acc else None
        else:
            r.__dict__['money_account_name'] = None
    return records


@router.post("/expenses", status_code=201)
def create_finance_expense(
    body: ExpenseCreate,
    db:   Session = Depends(get_db),
    current_user=Depends(require_permission("finance:expenses")),
):
    number      = _next_number(db, FinanceExpense, FinanceExpense.company_id, "EXP", current_user.company_id)
    if body.currency.upper() != "XAF" and body.exchange_rate == 1:
        from app.modules.finance.ledger import _rate
        body.exchange_rate = _rate(db, body.currency)
    amount_base = body.amount * body.exchange_rate
    acc = _account_for(db, current_user.company_id, body.money_account_id, body.payment_method) if body.status == "paid" else None
    if body.status == "paid":
        _require_cheque_photo(body.payment_method, body.receipt_url)
    record = FinanceExpense(
        company_id    = current_user.company_id,
        branch_id     = current_user.branch_id,
        expense_number = number,
        date          = _parse_date(body.date) or datetime.utcnow(),
        description   = body.description,
        category      = body.category,
        ref_model     = body.ref_model,
        ref_id        = body.ref_id,
        ref_label     = body.ref_label,
        amount        = body.amount,
        currency      = body.currency,
        exchange_rate = body.exchange_rate,
        amount_base   = amount_base,
        payment_method   = body.payment_method,
        money_account_id = acc.id if acc else (body.money_account_id or None),
        status        = body.status,
        notes         = body.notes,
        receipt_url   = body.receipt_url,
        created_by    = current_user.id,
        approved_by   = current_user.id if acc else None,   # who let the money out
    )
    db.add(record)
    _move(db, acc, body.amount, body.currency, amount_base, -1)
    db.commit()
    db.refresh(record)
    return record


MONTHS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
             "septembre", "octobre", "novembre", "décembre"]
DEFAULT_USD_XAF = 600.0  # used only when Devises has no USD rate


@router.post("/expenses/rent", status_code=201)
def add_month_rent(
    year:  Optional[int] = None,
    month: Optional[int] = None,
    db:    Session = Depends(get_db),
    current_user=Depends(require_permission("finance:expenses")),
):
    """Add one pending rent expense per active location that has a rent, for the month
    (default: this month). A location whose rent is already recorded for that month is skipped."""
    from app.modules.currencies.models import Currency

    now = datetime.utcnow()
    year, month = year or now.year, month or now.month
    if not 1 <= month <= 12:
        raise HTTPException(422, "month must be 1-12")
    locations = (
        db.query(Location)
        .filter(Location.company_id == current_user.company_id, Location.status == "active", Location.rent_monthly > 0)
        .order_by(Location.id)
        .all()
    )
    created, skipped = [], []
    for loc in locations:
        exists = db.query(FinanceExpense.id).filter(
            FinanceExpense.company_id == current_user.company_id,
            FinanceExpense.deleted_at.is_(None),
            FinanceExpense.category == "rent",
            FinanceExpense.location_id == loc.id,
            func.extract("year",  FinanceExpense.date) == year,
            func.extract("month", FinanceExpense.date) == month,
        ).first()
        if exists:
            skipped.append(loc.name)
            continue
        currency = (loc.currency or "XAF").upper()
        rate, note = 1.0, None
        if currency != "XAF":
            cur = db.query(Currency).filter_by(code=currency, is_active=True).first()
            if cur and cur.rate_to_xaf:
                rate = float(cur.rate_to_xaf)
            elif currency == "USD":
                rate = DEFAULT_USD_XAF
                note = f"Taux par défaut {DEFAULT_USD_XAF:.0f} XAF/USD (aucun taux USD dans Devises)."
        amount = float(loc.rent_monthly)
        record = FinanceExpense(
            company_id     = current_user.company_id,
            branch_id      = current_user.branch_id,
            expense_number = _next_number(db, FinanceExpense, FinanceExpense.company_id, "EXP", current_user.company_id),
            date           = datetime(year, month, 1),
            description    = f"Loyer {loc.name} — {MONTHS_FR[month - 1]} {year}",
            category       = "rent",
            ref_model      = "location",
            ref_id         = loc.id,
            ref_label      = loc.name,
            location_id    = loc.id,
            amount         = amount,
            currency       = currency,
            exchange_rate  = rate,
            amount_base    = amount * rate,
            status         = "pending",
            notes          = note,
            created_by     = current_user.id,
        )
        db.add(record)
        db.flush()  # so the next expense number counts this one (autoflush is off)
        created.append({"location": loc.name, "amount": amount, "currency": currency, "expense_number": record.expense_number})
    db.commit()
    return {"year": year, "month": month, "created": created, "skipped": skipped}


class ExpenseUpdate(BaseModel):
    status:           Optional[str] = None   # pending | paid
    money_account_id: Optional[int] = None
    payment_method:   Optional[str] = None


@router.patch("/expenses/{expense_id}")
def update_finance_expense(
    expense_id: int,
    body: ExpenseUpdate,
    db:   Session = Depends(get_db),
    current_user=Depends(require_permission("finance:expenses")),
):
    """Mark an expense paid (or back to pending). Paying from an account takes the amount out of it."""
    rec = db.query(FinanceExpense).filter_by(id=expense_id, company_id=current_user.company_id, deleted_at=None).first()
    if not rec:
        raise HTTPException(404, "Expense not found")
    if body.status and body.status not in ("pending", "paid"):
        raise HTTPException(422, "status must be pending or paid")
    if body.payment_method is not None:
        rec.payment_method = body.payment_method
    becomes_paid = body.status == "paid" and rec.status != "paid"
    if becomes_paid and not rec.money_account_id:
        acc = _account_for(db, current_user.company_id, body.money_account_id, rec.payment_method)
        _move(db, acc, rec.amount, rec.currency, rec.amount_base, -1)
        rec.money_account_id = acc.id
    if body.status:
        rec.status = body.status
    db.commit()
    db.refresh(rec)
    return rec


@router.delete("/expenses/{expense_id}", status_code=204)
def delete_finance_expense(
    expense_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:expenses")),
):
    rec = db.query(FinanceExpense).filter_by(id=expense_id, company_id=current_user.company_id, deleted_at=None).first()
    if not rec:
        raise HTTPException(404, "Expense not found")
    # A paid expense took money from its account: put it back.
    if rec.status == "paid" and rec.money_account_id:
        acc = db.query(MoneyAccount).filter_by(id=rec.money_account_id, company_id=current_user.company_id).first()
        _move(db, acc, rec.amount, rec.currency, rec.amount_base, +1)
    rec.deleted_at = datetime.utcnow()
    db.commit()


# ══════════════════════════════════════════════════════════════════════════════
# LOCATIONS
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/locations")
def list_locations(
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:locations")),
):
    return db.query(Location).filter_by(company_id=current_user.company_id).all()


@router.post("/locations", status_code=201)
def create_location(
    body: LocationCreate,
    db:   Session = Depends(get_db),
    current_user=Depends(require_permission("finance:locations")),
):
    loc = Location(
        company_id              = current_user.company_id,
        name                    = body.name,
        type                    = body.type,
        address                 = body.address,
        city                    = body.city,
        country                 = body.country,
        currency                = body.currency,
        rent_monthly            = body.rent_monthly,
        electricity_monthly     = body.electricity_monthly,
        water_monthly           = body.water_monthly,
        internet_monthly        = body.internet_monthly,
        other_utilities_monthly = body.other_utilities_monthly,
        lease_start             = _parse_date(body.lease_start),
        lease_end               = _parse_date(body.lease_end),
        next_payment_due        = _parse_date(body.next_payment_due),
        landlord_name           = body.landlord_name,
        landlord_contact        = body.landlord_contact,
        notes                   = body.notes,
    )
    db.add(loc)
    db.commit()
    db.refresh(loc)
    return loc


@router.patch("/locations/{location_id}")
def update_location(
    location_id: int,
    body: LocationCreate,
    db:   Session = Depends(get_db),
    current_user=Depends(require_permission("finance:locations")),
):
    loc = db.query(Location).filter_by(id=location_id, company_id=current_user.company_id).first()
    if not loc:
        raise HTTPException(404, "Location not found")
    for field, value in body.model_dump(exclude_unset=True).items():
        if field in ("lease_start", "lease_end", "next_payment_due"):
            setattr(loc, field, _parse_date(value))
        else:
            setattr(loc, field, value)
    db.commit()
    db.refresh(loc)
    return loc


@router.delete("/locations/{location_id}", status_code=204)
def delete_location(
    location_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:locations")),
):
    loc = db.query(Location).filter_by(id=location_id, company_id=current_user.company_id).first()
    if not loc:
        raise HTTPException(404, "Location not found")
    db.delete(loc)
    db.commit()


# ══════════════════════════════════════════════════════════════════════════════
# MONEY ACCOUNTS / BALANCES
# ══════════════════════════════════════════════════════════════════════════════


# ══════════════════════════════════════════════════════════════════════════════
# DEBT
# ══════════════════════════════════════════════════════════════════════════════

def _next_period(d: datetime, frequency: Optional[str]) -> datetime:
    from datetime import timedelta
    if frequency == "weekly":
        return d + timedelta(days=7)
    months = {"quarterly": 3, "yearly": 12, "annual": 12}.get(frequency or "", 1)
    m = d.month - 1 + months
    y, m = d.year + m // 12, m % 12 + 1
    import calendar
    return d.replace(year=y, month=m, day=min(d.day, calendar.monthrange(y, m)[1]))


@router.post("/debt/{debt_id}/payment", status_code=201)
def record_debt_payment(
    debt_id: int,
    body:    DebtPaymentCreate,
    db:      Session = Depends(get_db),
    current_user=Depends(require_permission("finance:debt")),
):
    d = db.query(Debt).filter_by(id=debt_id, company_id=current_user.company_id).first()
    if not d:
        raise HTTPException(404, "Debt not found")
    acc = _account_for(db, current_user.company_id, body.money_account_id, body.payment_method)
    payment = DebtPayment(
        company_id       = current_user.company_id,
        debt_id          = debt_id,
        amount           = body.amount,
        payment_date     = _parse_date(body.payment_date) or datetime.utcnow(),
        money_account_id = acc.id,
        payment_method   = body.payment_method,
        note             = body.note,
        created_by       = current_user.id,
    )
    db.add(payment)
    # Update outstanding
    new_outstanding = max(0, float(d.outstanding) - body.amount)
    d.outstanding         = new_outstanding
    d.total_paid          = float(d.total_paid or 0) + body.amount
    d.last_payment_date   = datetime.utcnow()
    if new_outstanding <= 0:
        d.status = "paid_off"
    elif d.next_due_date and (d.installment_amount or d.debt_type == "recurring"):
        # An instalment was paid: the next one falls due a period later.
        d.next_due_date = _next_period(d.next_due_date, d.repayment_frequency)
        if d.status == "overdue":
            d.status = "active"
    d.updated_at = datetime.utcnow()
    # Debit account (the ledger's expense for this payment does not move it again)
    cur = d.currency or "XAF"
    from app.modules.finance.ledger import _rate as _ledger_rate
    _move(db, acc, body.amount, cur, body.amount * _ledger_rate(db, cur), -1)
    db.commit()
    db.refresh(d)
    return d


# ══════════════════════════════════════════════════════════════════════════════
# RECEIVABLES
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/receivables")
def list_receivables(
    status: Optional[str] = None,
    skip:   int = 0,
    limit:  int = 100,
    db:     Session = Depends(get_db),
    current_user=Depends(require_permission("finance:receivables")),
):
    q = db.query(Receivable).filter_by(company_id=current_user.company_id)
    if status:
        q = q.filter(Receivable.status == status)
    return q.order_by(Receivable.due_date.asc()).offset(skip).limit(limit).all()


@router.post("/receivables", status_code=201)
def create_receivable(
    body: ReceivableCreate,
    db:   Session = Depends(get_db),
    current_user=Depends(require_permission("finance:receivables")),
):
    number = _next_number(db, Receivable, Receivable.company_id, "RCV", current_user.company_id)
    record = Receivable(
        company_id        = current_user.company_id,
        receivable_number = number,
        client_name       = body.client_name,
        client_id         = body.client_id,
        invoice_number    = body.invoice_number,
        ref_model         = body.ref_model,
        ref_id            = body.ref_id,
        ref_label         = body.ref_label,
        amount            = body.amount,
        paid_amount       = 0,
        balance_due       = body.amount,
        currency          = body.currency,
        exchange_rate     = body.exchange_rate,
        amount_base       = body.amount * body.exchange_rate,
        issue_date        = _parse_date(body.issue_date) or datetime.utcnow(),
        due_date          = _parse_date(body.due_date)   or datetime.utcnow(),
        status            = "draft",
        notes             = body.notes,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return record


@router.patch("/receivables/{receivable_id}")
def update_receivable(
    receivable_id: int,
    body:          dict,
    db:            Session = Depends(get_db),
    current_user=Depends(require_permission("finance:receivables")),
):
    rec = db.query(Receivable).filter_by(id=receivable_id, company_id=current_user.company_id).first()
    if not rec:
        raise HTTPException(404, "Receivable not found")
    for k, v in body.items():
        if hasattr(rec, k):
            setattr(rec, k, v)
    rec.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(rec)
    return rec


@router.post("/receivables/{receivable_id}/collect")
def collect_receivable(
    receivable_id: int,
    body:          CollectPayment,
    db:            Session = Depends(get_db),
    current_user=Depends(require_permission("finance:receivables")),
):
    rec = db.query(Receivable).filter_by(id=receivable_id, company_id=current_user.company_id).first()
    if not rec:
        raise HTTPException(404, "Receivable not found")
    acc = _account_for(db, current_user.company_id, body.money_account_id, body.payment_method)
    rec.paid_amount  = float(rec.paid_amount or 0) + body.amount
    rec.balance_due  = max(0, float(rec.amount) - float(rec.paid_amount))
    rec.status       = "collected" if rec.balance_due <= 0 else "partial"
    rec.updated_at   = datetime.utcnow()
    # Money in is income.
    rate = float(rec.exchange_rate or 1)
    db.add(IncomeRecord(
        company_id=current_user.company_id, branch_id=current_user.branch_id,
        income_number=_next_number(db, IncomeRecord, IncomeRecord.company_id, "INC", current_user.company_id),
        date=datetime.utcnow(), description=f"Encaissement {rec.receivable_number} — {rec.client_name}",
        category="receivables", ref_model="receivable", ref_id=rec.id, ref_label=rec.ref_label or rec.receivable_number,
        customer_id=rec.client_id, amount=body.amount, currency=rec.currency or "XAF", exchange_rate=rate,
        amount_base=body.amount * rate, payment_method=body.payment_method,
        money_account_id=acc.id, status="received", notes=body.note,
        created_by=current_user.id, source=f"receivable:{rec.id}",
    ))
    _move(db, acc, body.amount, rec.currency or "XAF", body.amount * rate, +1)
    db.commit()
    db.refresh(rec)
    return rec


@router.delete("/receivables/{receivable_id}", status_code=204)
def delete_receivable(
    receivable_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:receivables")),
):
    rec = db.query(Receivable).filter_by(id=receivable_id, company_id=current_user.company_id).first()
    if not rec:
        raise HTTPException(404, "Receivable not found")
    db.delete(rec)
    db.commit()


# ══════════════════════════════════════════════════════════════════════════════
# SUMMARY
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/summary")
def finance_summary(
    period: str = "month",
    date_from: Optional[date] = None,
    date_to:   Optional[date] = None,
    db:     Session = Depends(get_db),
    current_user=Depends(require_permission("finance:summary")),
):
    def _filter_period(q, date_col):
        return _in_period(q, date_col, period, date_from, date_to)

    cid = current_user.company_id

    income_q = db.query(func.coalesce(func.sum(IncomeRecord.amount_base), 0)).filter(
        IncomeRecord.company_id == cid,
        IncomeRecord.deleted_at.is_(None),
        IncomeRecord.status == "received",
    )
    total_income = float(_filter_period(income_q, IncomeRecord.date).scalar() or 0)

    expense_q = db.query(func.coalesce(func.sum(FinanceExpense.amount_base), 0)).filter(
        FinanceExpense.company_id == cid,
        FinanceExpense.deleted_at.is_(None),
        FinanceExpense.status == "paid",
    )
    total_expenses = float(_filter_period(expense_q, FinanceExpense.date).scalar() or 0)

    def _by_category(model, amount_col, status):
        q = db.query(model.category, func.coalesce(func.sum(amount_col), 0)).filter(
            model.company_id == cid, model.deleted_at.is_(None), model.status == status,
        )
        rows = _filter_period(q, model.date).group_by(model.category).all()
        return sorted(({"label": c or "other", "amount": float(a or 0)} for c, a in rows), key=lambda r: -r["amount"])

    income_by_category   = _by_category(IncomeRecord, IncomeRecord.amount_base, "received")
    expenses_by_category = _by_category(FinanceExpense, FinanceExpense.amount_base, "paid")

    total_debt = float(
        db.query(func.coalesce(func.sum(Debt.outstanding), 0))
        .filter(Debt.company_id == cid, Debt.status != "paid_off")
        .scalar() or 0
    )
    overdue_debt = float(
        db.query(func.coalesce(func.sum(Debt.outstanding), 0))
        .filter(Debt.company_id == cid, Debt.status == "overdue")
        .scalar() or 0
    )

    total_receivable = float(
        db.query(func.coalesce(func.sum(Receivable.balance_due), 0))
        .filter(Receivable.company_id == cid, Receivable.status.notin_(["collected", "written_off"]))
        .scalar() or 0
    )
    overdue_receivable = float(
        db.query(func.coalesce(func.sum(Receivable.balance_due), 0))
        .filter(Receivable.company_id == cid, Receivable.status == "overdue")
        .scalar() or 0
    )

    return {
        "period":                period,
        "date_from":             date_from.isoformat() if date_from else None,
        "date_to":               date_to.isoformat() if date_to else None,
        "income_by_category":    income_by_category,
        "expenses_by_category":  expenses_by_category,
        "total_income":          total_income,
        "total_expenses":        total_expenses,
        "net_cash":              total_income - total_expenses,
        "total_debt_outstanding": total_debt,
        "total_receivable":      total_receivable,
        "overdue_debt":          overdue_debt,
        "overdue_receivable":    overdue_receivable,
        "currency":              "XAF",
    }


# ══════════════════════════════════════════════════════════════════════════════
# BUDGET
# ══════════════════════════════════════════════════════════════════════════════

class BudgetCreate(BaseModel):
    period_year:   int
    period_month:  Optional[int] = None
    category:      str
    label:         str
    budget_amount: float
    currency:      str = "XAF"
    notes:         Optional[str] = None


@router.get("/budget")
def list_budget(
    year:  Optional[int] = None,
    month: Optional[int] = None,
    db:    Session = Depends(get_db),
    current_user=Depends(require_permission("finance:budget")),
):
    q = db.query(BudgetLine).filter_by(company_id=current_user.company_id)
    if year:
        q = q.filter(BudgetLine.period_year == year)
    if month:
        q = q.filter(BudgetLine.period_month == month)
    return q.order_by(BudgetLine.period_year.desc(), BudgetLine.period_month.desc()).all()


@router.post("/budget", status_code=201)
def create_budget(
    body: BudgetCreate,
    db:   Session = Depends(get_db),
    current_user=Depends(require_permission("finance:budget")),
):
    line = BudgetLine(
        company_id    = current_user.company_id,
        period_year   = body.period_year,
        period_month  = body.period_month,
        category      = body.category,
        label         = body.label,
        budget_amount = body.budget_amount,
        spent_amount  = 0,
        currency      = body.currency,
        notes         = body.notes,
    )
    db.add(line)
    db.commit()
    db.refresh(line)
    return line


@router.patch("/budget/{budget_id}")
def update_budget(
    budget_id: int,
    body:      BudgetCreate,
    db:        Session = Depends(get_db),
    current_user=Depends(require_permission("finance:budget")),
):
    line = db.query(BudgetLine).filter_by(id=budget_id, company_id=current_user.company_id).first()
    if not line:
        raise HTTPException(404, "Budget line not found")
    for k, v in body.model_dump(exclude_unset=True).items():
        setattr(line, k, v)
    line.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(line)
    return line


@router.delete("/budget/{budget_id}", status_code=204)
def delete_budget(
    budget_id: int,
    db:        Session = Depends(get_db),
    current_user=Depends(require_permission("finance:budget")),
):
    line = db.query(BudgetLine).filter_by(id=budget_id, company_id=current_user.company_id).first()
    if not line:
        raise HTTPException(404, "Budget line not found")
    db.delete(line)
    db.commit()


# ── Append to app/modules/finance/extended_router.py ─────────────────────────
# Also add MoneyAccount to the import at the top of this file, e.g.:
#   from app.modules.finance.extended_models import Debt, DebtPayment, MoneyAccount

from app.modules.finance.extended_models import MoneyAccount


# ── Pydantic schemas ──────────────────────────────────────────────────────────

class MoneyAccountCreate(BaseModel):
    name:            str
    account_type:    str   = "cash"   # cash | safebox | bank | mobile_money | zelle | other
    currency:        str   = "XAF"
    opening_balance: float = 0.0
    location_id:     Optional[int] = None   # a business location's safebox
    default_for:     Optional[str] = None   # "cash,mobile_money": payments by these methods land here
    provider:        Optional[str] = None   # bank name, Orange Money / MTN MoMo, Zelle
    account_number:  Optional[str] = None   # account no., phone number, Zelle email/phone
    linked_account_id: Optional[int] = None # Zelle: the bank account behind it
    notes:           Optional[str] = None


class MoneyAccountUpdate(BaseModel):
    name:         Optional[str]   = None
    type:         Optional[str]   = None
    currency:     Optional[str]   = None
    location_id:  Optional[int]   = None
    default_for:  Optional[str]   = None
    provider:     Optional[str]   = None
    account_number: Optional[str] = None
    linked_account_id: Optional[int] = None
    notes:        Optional[str]   = None


class MoneyAccountAdjust(BaseModel):
    new_balance: float
    notes:       str


# ── Helper ────────────────────────────────────────────────────────────────────

def _get_account_or_404(account_id: int, company_id: int, db: Session) -> MoneyAccount:
    acct = db.query(MoneyAccount).filter_by(
        id=account_id, company_id=company_id, is_active=True
    ).first()
    if not acct:
        raise HTTPException(404, "Money account not found")
    return acct


def _set_defaults(db: Session, company_id: int, acct: MoneyAccount, default_for: Optional[str]):
    """A payment method lands in one account only: taking it here removes it from the others."""
    methods = [m.strip().lower() for m in (default_for or "").split(",") if m.strip()]
    acct.default_for = ",".join(methods) or None
    if not methods:
        return
    for other in db.query(MoneyAccount).filter(MoneyAccount.company_id == company_id, MoneyAccount.id != acct.id,
                                              MoneyAccount.default_for.isnot(None)).all():
        left = [m for m in other.default_for.split(",") if m and m not in methods]
        other.default_for = ",".join(left) or None


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.post("/accounts/safeboxes", status_code=201)
def create_location_safeboxes(
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:accounts")),
):
    """One safebox (cash account) per active business location that has none."""
    have = {a.location_id for a in db.query(MoneyAccount).filter(
        MoneyAccount.company_id == current_user.company_id, MoneyAccount.is_active.is_(True),
        MoneyAccount.location_id.isnot(None)).all()}
    made = []
    for loc in db.query(Location).filter(Location.company_id == current_user.company_id, Location.status == "active").all():
        if loc.id in have:
            continue
        name = f"Coffre — {loc.name}"
        if db.query(MoneyAccount).filter_by(company_id=current_user.company_id, name=name, is_active=True).first():
            continue
        acct = MoneyAccount(company_id=current_user.company_id, name=name, type="safebox",
                            currency=(getattr(loc, "currency", None) or "XAF"), opening_balance=0, current_balance=0,
                            location_id=loc.id)
        db.add(acct)
        made.append(name)
    db.commit()
    return {"created": made}


@router.get("/unassigned")
def list_unassigned(
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:accounts")),
):
    """Money received or paid that is in no account or safebox: to be put in one."""
    cid = current_user.company_id
    out = []
    for kind, model, status in (("income", IncomeRecord, "received"), ("expense", FinanceExpense, "paid")):
        for r in db.query(model).filter(model.company_id == cid, model.deleted_at.is_(None),
                                        model.status == status, model.money_account_id.is_(None)).order_by(model.date.desc()).all():
            out.append({"kind": kind, "id": r.id, "date": r.date.date().isoformat() if r.date else None,
                        "description": r.description, "amount": float(r.amount), "currency": r.currency,
                        "amount_base": float(r.amount_base or 0), "payment_method": r.payment_method})
    return {"items": out, "count": len(out),
            "total_in": sum(i["amount_base"] for i in out if i["kind"] == "income"),
            "total_out": sum(i["amount_base"] for i in out if i["kind"] == "expense")}


class TransferIn(BaseModel):
    from_account_id: int
    to_account_id:   int
    amount:          float           # in the "from" account's currency
    amount_to:       Optional[float] = None   # what arrived, if another currency (default: converted)
    date:            Optional[str]   = None
    reference:       Optional[str]   = None
    proof_url:       Optional[str]   = None   # required: photo of the deposit slip / cheque / receipt
    note:            Optional[str]   = None


def _who(db: Session, user_id: Optional[int]) -> Optional[str]:
    from app.modules.users.models import User
    u = db.get(User, user_id) if user_id else None
    return f"{u.first_name or ''} {u.last_name or ''}".strip() if u else None


def _transfer_out(t, accounts, db=None):
    a = {x.id: x for x in accounts}
    f, to = a.get(t.from_account_id), a.get(t.to_account_id)
    return {"id": t.id, "date": t.date.date().isoformat(), "amount": float(t.amount), "amount_to": float(t.amount_to),
            "from": f.name if f else None, "from_currency": f.currency if f else None,
            "to": to.name if to else None, "to_currency": to.currency if to else None,
            "from_account_id": t.from_account_id, "to_account_id": t.to_account_id,
            "reference": t.reference, "note": t.note, "proof_url": t.proof_url,
            "created_by": _who(db, t.created_by) if db else None,
            "created_at": t.created_at.isoformat() if t.created_at else None}


@router.get("/transfers")
def list_transfers(
    account_id: Optional[int] = None,
    limit: int = 200,
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:accounts")),
):
    from sqlalchemy import or_
    q = db.query(MoneyTransfer).filter(MoneyTransfer.company_id == current_user.company_id, MoneyTransfer.deleted_at.is_(None))
    if account_id:
        q = q.filter(or_(MoneyTransfer.from_account_id == account_id, MoneyTransfer.to_account_id == account_id))
    rows = q.order_by(MoneyTransfer.date.desc(), MoneyTransfer.id.desc()).limit(limit).all()
    accounts = db.query(MoneyAccount).filter_by(company_id=current_user.company_id).all()
    return [_transfer_out(t, accounts, db) for t in rows]


@router.post("/transfers", status_code=201)
def create_transfer(
    body: TransferIn,
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:accounts")),
):
    """Move money between two business accounts, e.g. a location safebox to the bank."""
    if body.from_account_id == body.to_account_id:
        raise HTTPException(422, "Choose two different accounts")
    if body.amount <= 0:
        raise HTTPException(422, "Enter the amount")
    if not (body.proof_url or "").strip():
        raise HTTPException(422, "Attach a photo of the proof (deposit slip, cheque or transfer receipt).")
    f = _get_account_or_404(body.from_account_id, current_user.company_id, db)
    to = _get_account_or_404(body.to_account_id, current_user.company_id, db)
    if body.amount_to and body.amount_to > 0:
        arrived = body.amount_to
    elif f.currency == to.currency:
        arrived = body.amount
    else:
        from app.modules.finance.ledger import _rate
        arrived = body.amount * _rate(db, f.currency) / (_rate(db, to.currency) or 1)
    t = MoneyTransfer(company_id=current_user.company_id, date=_parse_date(body.date) or datetime.utcnow(),
                      from_account_id=f.id, to_account_id=to.id, amount=body.amount, amount_to=round(arrived, 2),
                      reference=body.reference, proof_url=body.proof_url.strip(), note=body.note,
                      created_by=current_user.id)
    f.current_balance = float(f.current_balance or 0) - body.amount
    to.current_balance = float(to.current_balance or 0) + float(t.amount_to)
    db.add(t)
    db.commit()
    db.refresh(t)
    return _transfer_out(t, [f, to], db)


@router.delete("/transfers/{transfer_id}", status_code=204)
def delete_transfer(
    transfer_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:accounts")),
):
    t = db.query(MoneyTransfer).filter_by(id=transfer_id, company_id=current_user.company_id, deleted_at=None).first()
    if not t:
        raise HTTPException(404, "Transfer not found")
    f = db.get(MoneyAccount, t.from_account_id)
    to = db.get(MoneyAccount, t.to_account_id)
    if f:
        f.current_balance = float(f.current_balance or 0) + float(t.amount)
    if to:
        to.current_balance = float(to.current_balance or 0) - float(t.amount_to)
    t.deleted_at = datetime.utcnow()
    db.commit()


class AssignIn(BaseModel):
    kind: str          # income | expense
    id:   int
    money_account_id: int


@router.post("/assign")
def assign_to_account(
    body: AssignIn,
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:accounts")),
):
    """Put money that is in no account into one: its balance moves."""
    model = IncomeRecord if body.kind == "income" else FinanceExpense if body.kind == "expense" else None
    if not model:
        raise HTTPException(422, "kind must be income or expense")
    rec = db.query(model).filter_by(id=body.id, company_id=current_user.company_id, deleted_at=None).first()
    if not rec:
        raise HTTPException(404, "Entry not found")
    if rec.money_account_id:
        raise HTTPException(400, "Already in an account")
    acc = _get_account_or_404(body.money_account_id, current_user.company_id, db)
    rec.money_account_id = acc.id
    _move(db, acc, rec.amount, rec.currency, rec.amount_base, +1 if body.kind == "income" else -1)
    db.commit()
    return {"ok": True, "account": acc.name, "balance": float(acc.current_balance)}


@router.get("/accounts")
def list_money_accounts(
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:accounts")),
):
    accounts = (
        db.query(MoneyAccount)
        .filter_by(company_id=current_user.company_id, is_active=True)
        .order_by(MoneyAccount.type, MoneyAccount.name)
        .all()
    )

    summary: dict[str, float] = {
        "cash": 0.0, "safebox": 0.0, "bank": 0.0, "mobile_money": 0.0, "zelle": 0.0, "other": 0.0
    }
    for a in accounts:
        key = a.type if a.type in summary else "other"
        summary[key] += float(a.current_balance)

    return {
        "accounts": accounts,
        "summary": {
            "total_liquid": sum(summary.values()),
            **summary,
        },
    }


@router.post("/accounts", status_code=201)
def create_money_account(
    body: MoneyAccountCreate,
    db:   Session = Depends(get_db),
    current_user=Depends(require_permission("finance:accounts")),
):
    existing = db.query(MoneyAccount).filter_by(
        company_id=current_user.company_id,
        name=body.name,
        is_active=True,
    ).first()
    if existing:
        raise HTTPException(400, f"An account named '{body.name}' already exists")

    acct = MoneyAccount(
        company_id=current_user.company_id,
        name=body.name,
        type=body.account_type,
        currency=body.currency,
        opening_balance=body.opening_balance,
        current_balance=body.opening_balance,
        location_id=body.location_id,
        provider=body.provider,
        account_number=body.account_number,
        linked_account_id=body.linked_account_id,
        notes=body.notes,
    )
    db.add(acct)
    db.flush()
    _set_defaults(db, current_user.company_id, acct, body.default_for)
    db.commit()
    db.refresh(acct)
    return acct


@router.get("/accounts/{account_id}")
def get_money_account(
    account_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:accounts")),
):
    return _get_account_or_404(account_id, current_user.company_id, db)


@router.patch("/accounts/{account_id}")
def update_money_account(
    account_id: int,
    body: MoneyAccountUpdate,
    db:   Session = Depends(get_db),
    current_user=Depends(require_permission("finance:accounts")),
):
    acct = _get_account_or_404(account_id, current_user.company_id, db)
    patch = body.model_dump(exclude_unset=True)
    if "default_for" in patch:
        _set_defaults(db, current_user.company_id, acct, patch.pop("default_for"))
    for k, v in patch.items():
        setattr(acct, k, v)
    acct.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(acct)
    return acct


@router.post("/accounts/{account_id}/adjust")
def adjust_account_balance(
    account_id: int,
    body: MoneyAccountAdjust,
    db:   Session = Depends(get_db),
    current_user=Depends(require_permission("finance:accounts")),
):
    """Manual balance correction after physical cash count."""
    acct = _get_account_or_404(account_id, current_user.company_id, db)
    old = acct.current_balance
    acct.current_balance = body.new_balance
    acct.notes = (
        f"[Adjusted {datetime.utcnow().date()} by user {current_user.id}] "
        f"{old} → {body.new_balance}. {body.notes}\n"
        + (acct.notes or "")
    )
    acct.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(acct)
    return acct


@router.delete("/accounts/{account_id}", status_code=204)
def delete_money_account(
    account_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:accounts")),
):
    acct = _get_account_or_404(account_id, current_user.company_id, db)
    if acct.current_balance != 0:
        raise HTTPException(
            400,
            f"Cannot delete account with a non-zero balance "
            f"({acct.current_balance} {acct.currency}). Adjust to 0 first."
        )
    acct.is_active = False
    db.commit()


# ══════════════════════════════════════════════════════════════════════════════
# TO PAY — every obligation in one list: loans, money received to pay on, unpaid bills
# ══════════════════════════════════════════════════════════════════════════════

DEBT_KIND = {"loan": "loan", "recurring": "recurring", "advance": "advance", "bill": "bill"}


def _to_xaf(db: Session, amount: float, currency: Optional[str]) -> float:
    from app.modules.finance.ledger import _rate
    return float(amount or 0) * _rate(db, currency or "XAF")


@router.get("/obligations")
def list_obligations(
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:summary")),
):
    """Everything still to pay, soonest first: open debts (loans, recurring, money received to pay
    on someone's behalf, bills owed) and unpaid expenses (rent…). Amounts in XAF."""
    cid = current_user.company_id
    today = datetime.utcnow().date()
    items = []
    debts = db.query(Debt).filter(
        Debt.company_id == cid, Debt.deleted_at.is_(None),
        Debt.status.notin_(["paid_off", "cancelled", "written_off"]), Debt.outstanding > 0,
    ).all()
    for d in debts:
        due = d.next_due_date or d.deadline_date
        items.append({
            "kind": DEBT_KIND.get(d.debt_type, "loan"), "source": "debt", "id": d.id,
            "label": d.purpose, "who": d.creditor_name, "number": d.debt_number,
            "amount": round(_to_xaf(db, d.outstanding, d.currency), 2),
            "amount_original": float(d.outstanding), "currency": d.currency or "XAF",
            "installment": float(d.installment_amount or 0) or None,
            "due": due.date().isoformat() if due else None,
            "stress": d.stress or "worry",
            "worst_case": d.worst_case,
        })
        # What falls due on that date: the instalment, or all of it.
        inst = _to_xaf(db, d.installment_amount, d.currency) if d.installment_amount else 0
        items[-1]["due_amount"] = round(min(inst, items[-1]["amount"]) if inst else items[-1]["amount"], 2)
    bills = db.query(FinanceExpense).filter(
        FinanceExpense.company_id == cid, FinanceExpense.deleted_at.is_(None),
        FinanceExpense.status.in_(["pending", "approved", "overdue"]),
    ).all()
    for e in bills:
        items.append({
            "kind": "rent" if e.category == "rent" else "bill", "source": "expense", "id": e.id,
            "label": e.description, "who": e.ref_label, "number": e.expense_number,
            "amount": float(e.amount_base or 0), "amount_original": float(e.amount or 0),
            "currency": e.currency or "XAF", "installment": None,
            "due": e.date.date().isoformat() if e.date else None,
            "due_amount": float(e.amount_base or 0),
            "stress": e.stress or "worry",
            "worst_case": e.worst_case,
        })
    for it in items:
        if not it["due"]:
            it["urgency"], it["days"] = "later", None
            continue
        days = (date.fromisoformat(it["due"]) - today).days
        it["days"] = days
        it["urgency"] = "overdue" if days < 0 else "soon" if days <= 7 else "later"
    # Most stressful first, then the most urgent.
    order = {"overdue": 0, "soon": 1, "later": 2}
    weight = {"high": 0, "worry": 1, "calm": 2}
    items.sort(key=lambda i: (weight.get(i["stress"], 1), order[i["urgency"]], i["due"] or "9999"))
    def tot(u):
        key = "amount" if u is None else "due_amount"
        return round(sum(i[key] for i in items if u is None or i["urgency"] == u), 2)
    return {
        "items": items,
        "total": tot(None), "overdue": tot("overdue"), "due_soon": tot("soon"),
        "count_overdue": sum(1 for i in items if i["urgency"] == "overdue"),
        "stressful": round(sum(i["amount"] for i in items if i["stress"] == "high"), 2),
        "count_stressful": sum(1 for i in items if i["stress"] == "high"),
        "currency": "XAF",
    }


class StressIn(BaseModel):
    stress:     Optional[str] = None
    worst_case: Optional[str] = None


@router.patch("/expenses/{expense_id}/stress")
def set_expense_stress(
    expense_id: int,
    body: StressIn,
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:expenses")),
):
    """How much an unpaid bill weighs on me (only the user decides: calm | worry | high), and
    the worst case if it is not paid on time."""
    if body.stress is not None and body.stress not in ("calm", "worry", "high"):
        raise HTTPException(422, "stress must be calm, worry or high")
    e = db.query(FinanceExpense).filter_by(id=expense_id, company_id=current_user.company_id, deleted_at=None).first()
    if not e:
        raise HTTPException(404, "Expense not found")
    fields = body.model_dump(exclude_unset=True)
    if "stress" in fields and body.stress:
        e.stress = body.stress
    if "worst_case" in fields:
        e.worst_case = (body.worst_case or "").strip() or None
    db.commit()
    return {"id": e.id, "stress": e.stress, "worst_case": e.worst_case}


@router.post("/expenses/{expense_id}/pay")
def pay_expense(
    expense_id: int,
    payment_method: str = "cash",
    money_account_id: Optional[int] = None,
    paid_on: Optional[date] = None,
    receipt_url: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("finance:expenses")),
):
    """Mark an unpaid expense (rent, bill) as paid; it then counts in the period of the payment date."""
    e = db.query(FinanceExpense).filter_by(id=expense_id, company_id=current_user.company_id, deleted_at=None).first()
    if not e:
        raise HTTPException(404, "Expense not found")
    if e.status == "paid":
        return e
    e.payment_method = payment_method
    e.status = "paid"
    if paid_on:
        e.date = datetime(paid_on.year, paid_on.month, paid_on.day, 12)
    _require_cheque_photo(payment_method, receipt_url or e.receipt_url)
    acc = _account_for(db, current_user.company_id, money_account_id, payment_method)
    if receipt_url:
        e.receipt_url = receipt_url
    e.approved_by = current_user.id
    e.money_account_id = acc.id
    _move(db, acc, e.amount, e.currency, e.amount_base, -1)
    db.commit()
    db.refresh(e)
    return e
