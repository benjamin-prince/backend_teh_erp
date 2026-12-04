"""Every movement of money lands in Finance: money in is an IncomeRecord, money out a FinanceExpense.

A session hook watches the places the ERP records money moving (invoice payments for shipments,
orders and projects, rental payments, online shop orders, debt repayments, container expenses,
commission payouts, insurance claims) and writes or removes the
matching Finance entry, so no screen has to remember to. Each entry carries `source` ("payment:12")
so it is written once and removed with what it came from.
"""
from datetime import date, datetime

from sqlalchemy import event, func, select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import get_history

from app.modules.finance.extended_models import FinanceExpense, IncomeRecord, MoneyAccount

DEFAULT_USD_XAF = 600.0

# Invoice source -> income category
_INCOME_CATEGORY = {"shipment": "cargo_shipping", "order": "sales", "service_project": "projects"}


def _when(v) -> datetime:
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day, 12)
    return datetime.utcnow()


def _rate(db: Session, currency: str) -> float:
    cur = (currency or "XAF").upper()
    if cur == "XAF":
        return 1.0
    from app.modules.currencies.models import Currency
    row = db.query(Currency).filter_by(code=cur).first()
    if row and row.rate_to_xaf:
        return float(row.rate_to_xaf)
    return DEFAULT_USD_XAF if cur == "USD" else 1.0


def _user(db: Session, company_id: int, *ids) -> int | None:
    for i in ids:
        if i:
            return i
    from app.modules.users.models import User
    u = db.query(User.id).filter(User.company_id == company_id).order_by(User.id).first()
    return u[0] if u else None


class _Numbers:
    """INC-2026-12-0001 style numbers, counting entries not flushed yet."""

    def __init__(self):
        self.taken: dict[tuple, int] = {}

    def next(self, db: Session, model, prefix: str, company_id: int) -> str:
        now = datetime.utcnow()
        key = (prefix, company_id)
        if key not in self.taken:
            self.taken[key] = db.query(func.count(model.id)).filter(
                model.company_id == company_id,
                func.extract("year", model.created_at) == now.year,
                func.extract("month", model.created_at) == now.month,
            ).scalar() or 0
        self.taken[key] += 1
        n = self.taken[key]
        col = IncomeRecord.income_number if model is IncomeRecord else FinanceExpense.expense_number
        while db.query(model.id).filter(col == f"{prefix}-{now.year}-{now.month:02d}-{n:04d}").first():
            n += 1
        self.taken[key] = n
        return f"{prefix}-{now.year}-{now.month:02d}-{n:04d}"


def _exists(db: Session, model, source: str) -> bool:
    return db.query(model.id).filter(model.source == source, model.deleted_at.is_(None)).first() is not None


# ── Money accounts: no business money outside an account or a location safebox ──

def default_account(db: Session, company_id: int, method: str | None):
    """The account a payment made by `method` goes into, as set in Finance > Accounts ("default for")."""
    method = (method or "cash").lower()
    rows = db.execute(select(MoneyAccount.id, MoneyAccount.default_for).where(
        MoneyAccount.company_id == company_id, MoneyAccount.is_active.is_(True),
        MoneyAccount.default_for.isnot(None))).all()
    for any_ok in (False, True):
        for aid, dflt in rows:
            methods = {m.strip().lower() for m in (dflt or "").split(",") if m.strip()}
            if method in methods or (any_ok and "*" in methods):
                return aid
    return None


def account_amount(db: Session, account_id: int, amount, currency, amount_base) -> float:
    """What an entry is worth in its account's currency."""
    cur = db.execute(select(MoneyAccount.currency).where(MoneyAccount.id == account_id)).scalar() or "XAF"
    cur, ecur = cur.upper(), (currency or "XAF").upper()
    if cur == ecur:
        return float(amount or 0)
    base = float(amount_base or 0)
    return base if cur == "XAF" else base / (_rate(db, cur) or 1)


def move_balance(db: Session, account_id: int | None, delta: float):
    """Add delta to an account balance (a plain UPDATE: safe inside a flush hook)."""
    if account_id and delta:
        db.connection().execute(update(MoneyAccount).where(MoneyAccount.id == account_id)
                                .values(current_balance=MoneyAccount.current_balance + delta))


def _remove(db: Session, source: str):
    # A plain UPDATE: changes to loaded objects made inside a flush hook are dropped.
    now = datetime.utcnow()
    for model, sign in ((IncomeRecord, -1), (FinanceExpense, 1)):
        rows = db.connection().execute(select(
            model.money_account_id, model.amount, model.currency, model.amount_base, model.status,
        ).where(model.source == source, model.deleted_at.is_(None))).all()
        for acc, amount, cur, base, status in rows:
            if acc and status in ("received", "paid"):
                move_balance(db, acc, sign * account_amount(db, acc, amount, cur, base))
        db.connection().execute(
            update(model).where(model.source == source, model.deleted_at.is_(None)).values(deleted_at=now))


def _income(db, nums, *, source, company_id, branch_id=None, when, amount, currency, description, category,
            ref_model, ref_id, ref_label, method, user_id, customer_id=None, tracking_number=None,
            account_id=None, balance_done=False):
    if not amount or _exists(db, IncomeRecord, source):
        return
    creator = _user(db, company_id, user_id)
    if not creator:   # never break the payment itself
        return
    rate = _rate(db, currency)
    acc = account_id or default_account(db, company_id, method)   # None: listed in "not in any account"
    db.add(IncomeRecord(
        company_id=company_id, branch_id=branch_id,
        income_number=nums.next(db, IncomeRecord, "INC", company_id),
        date=_when(when), description=description, category=category,
        ref_model=ref_model, ref_id=ref_id, ref_label=ref_label or "",
        customer_id=customer_id, tracking_number=tracking_number,
        amount=float(amount), currency=(currency or "XAF").upper(), exchange_rate=rate,
        amount_base=float(amount) * rate, payment_method=method or "cash", status="received",
        created_by=creator, source=source, money_account_id=acc,
    ))
    if acc and not balance_done:
        move_balance(db, acc, account_amount(db, acc, amount, currency, float(amount) * rate))


def _expense(db, nums, *, source, company_id, branch_id=None, when, amount, currency, description, category,
             ref_model, ref_id, ref_label, method, user_id, customer_id=None,
             account_id=None, balance_done=False):
    if not amount or _exists(db, FinanceExpense, source):
        return
    creator = _user(db, company_id, user_id)
    if not creator:   # never break the payment itself
        return
    rate = _rate(db, currency)
    acc = account_id or default_account(db, company_id, method)   # None: listed in "not in any account"
    db.add(FinanceExpense(
        company_id=company_id, branch_id=branch_id,
        expense_number=nums.next(db, FinanceExpense, "EXP", company_id),
        date=_when(when), description=description, category=category,
        ref_model=ref_model or "other", ref_id=ref_id, ref_label=ref_label or "",
        customer_id=customer_id,
        amount=float(amount), currency=(currency or "XAF").upper(), exchange_rate=rate,
        amount_base=float(amount) * rate, payment_method=method or "cash", status="paid",
        created_by=creator, source=source, money_account_id=acc,
    ))
    if acc and not balance_done:
        move_balance(db, acc, -account_amount(db, acc, amount, currency, float(amount) * rate))


def _val(v) -> str:
    return getattr(v, "value", v) or ""


# ── one handler per kind of money movement ────────────────────────────────────

def _post_invoice_payment(db, nums, p):
    from app.modules.finance.models import Invoice
    if _val(p.status) != "confirmed":
        return
    inv = db.get(Invoice, p.invoice_id)
    src = (inv.ref_model if inv else None) or "invoice"
    label = inv.invoice_number if inv else f"Invoice #{p.invoice_id}"
    tracking = None
    if inv and inv.ref_model == "shipment" and inv.ref_id:
        from app.modules.cargo.models import Shipment
        s = db.get(Shipment, inv.ref_id)
        tracking = s.tracking_number if s else None
    _income(db, nums, source=f"payment:{p.id}", company_id=p.company_id, when=p.confirmed_at or p.created_at,
            amount=p.amount, currency=p.currency, method=p.payment_method, user_id=p.confirmed_by or p.created_by,
            description=f"Paiement {p.receipt_number or ''} — {label}{f' ({tracking})' if tracking else ''}".replace("  ", " "),
            category=_INCOME_CATEGORY.get(src, "invoice"), ref_model="invoice", ref_id=p.invoice_id,
            ref_label=label, customer_id=p.customer_id, tracking_number=tracking)


def _post_rental_payment(db, nums, p):
    from app.modules.rentals.models import RentalContract
    c = db.get(RentalContract, p.contract_id)
    label = c.contract_number if c else f"Contract #{p.contract_id}"
    _income(db, nums, source=f"rental_payment:{p.id}", company_id=p.company_id, when=p.payment_date,
            amount=p.amount, currency=p.currency, method=p.payment_method, user_id=p.created_by,
            description=f"Location — {label}{f' — {c.renter_name}' if c and c.renter_name else ''}",
            category="rentals", ref_model="rental_contract", ref_id=p.contract_id, ref_label=label,
            customer_id=c.customer_id if c else None)


def _post_debt_payment(db, nums, p):
    from app.modules.finance.models import Debt
    d = db.get(Debt, p.debt_id)
    label = f"{d.debt_number} — {d.creditor_name}" if d else f"Debt #{p.debt_id}"
    _expense(db, nums, source=f"debt_payment:{p.id}", company_id=p.company_id, when=p.payment_date,
             account_id=p.money_account_id, balance_done=bool(p.money_account_id),
             amount=p.amount, currency=getattr(d, "currency", None) or "XAF", method=p.payment_method,
             user_id=p.created_by, description=f"Remboursement dette {label}", category="debt_repayment",
             ref_model="debt", ref_id=p.debt_id, ref_label=label)


def _post_legacy_expense(db, nums, e):
    if e.deleted_at:
        return
    label = f"{e.ref_model} #{e.ref_id}" if e.ref_model else "Expense"
    if e.ref_model == "container" and e.ref_id:
        from app.modules.containers.models import Container
        c = db.get(Container, e.ref_id)
        label = c.container_number if c else label
    _expense(db, nums, source=f"expense:{e.id}", company_id=e.company_id, branch_id=e.branch_id,
             when=e.expense_date, amount=e.amount, currency=e.currency, method=e.payment_method,
             user_id=e.created_by, description=f"{label} — {e.description}", category=e.category,
             ref_model=e.ref_model or "expense", ref_id=e.ref_id, ref_label=label)


def _post_payout(db, nums, p):
    _expense(db, nums, source=f"commission_payout:{p.id}", company_id=p.company_id,
             when=p.processed_at or p.approved_at, amount=p.total_amount, currency="XAF",
             method=p.payment_method, user_id=p.processed_by or p.approved_by or p.requested_by,
             description=f"Commission {p.payout_number}", category="commissions",
             ref_model="commission_payout", ref_id=p.id, ref_label=p.payout_number)


def _post_claim(db, nums, c):
    _expense(db, nums, source=f"insurance_claim:{c.id}", company_id=c.company_id, when=c.paid_at,
             amount=c.approved_amount or c.claimed_amount, currency="XAF", method="cash",
             user_id=c.reviewed_by, description=f"Sinistre {c.claim_number} payé", category="insurance_claims",
             ref_model="insurance_claim", ref_id=c.id, ref_label=c.claim_number, customer_id=c.customer_id)


def _shop_company(db) -> int | None:
    from app.modules.companies.models import Company
    c = db.query(Company.id).filter(Company.code == "TEHTEK").first() or db.query(Company.id).order_by(Company.id).first()
    return c[0] if c else None


def _post_shop_order(db, nums, o):
    """Online shop order: paid by Fapshi/PayPal, or cash collected on delivery (COD)."""
    cid = _shop_company(db)
    if not cid:
        return
    cod = o.payment_method in ("cod", "pickup")
    _income(db, nums, source=f"shop_order:{o.id}", company_id=cid, when=o.updated_at or o.created_at,
            amount=o.subtotal, currency="XAF", method="cash" if cod else o.payment_method, user_id=None,
            description=f"Boutique en ligne {o.order_ref} — {o.customer_name}{' (paiement à la livraison)' if cod else ''}",
            category="shop", ref_model="shop_order", ref_id=o.id, ref_label=o.order_ref)


def _shop_paid(o) -> bool:
    return o.payment_status == "paid" or (o.payment_method in ("cod", "pickup") and o.status == "delivered")


def _kinds():
    from app.modules.commissions.models import CommissionPayout
    from app.modules.finance.models import DebtPayment, Expense, Payment
    from app.modules.insurance.models import InsuranceClaim
    from app.modules.rentals.models import RentalPayment
    return Payment, RentalPayment, DebtPayment, Expense, CommissionPayout, InsuranceClaim


def _after_flush(session: Session, _ctx):
    Payment, RentalPayment, DebtPayment, Expense, CommissionPayout, InsuranceClaim = _kinds()
    from app.modules.stock.shop_order_models import ShopOrder
    nums = _Numbers()
    with session.no_autoflush:
        for o in list(session.new) + list(session.dirty):
            if isinstance(o, ShopOrder):
                if _shop_paid(o):
                    _post_shop_order(session, nums, o)
                elif o.payment_status in ("cancelled", "failed", "refunded") or o.status == "cancelled":
                    _remove(session, f"shop_order:{o.id}")
        for o in list(session.new):
            if isinstance(o, Payment):
                _post_invoice_payment(session, nums, o)
            elif isinstance(o, RentalPayment):
                _post_rental_payment(session, nums, o)
            elif isinstance(o, DebtPayment):
                _post_debt_payment(session, nums, o)
            elif isinstance(o, Expense):
                _post_legacy_expense(session, nums, o)
            elif isinstance(o, CommissionPayout) and _val(o.status) in ("approved", "processed"):
                _post_payout(session, nums, o)
            elif isinstance(o, InsuranceClaim) and o.status == "paid":
                _post_claim(session, nums, o)
        for o in list(session.dirty):
            if isinstance(o, Payment) and get_history(o, "status").added:
                if _val(o.status) == "confirmed":
                    _post_invoice_payment(session, nums, o)
                else:
                    _remove(session, f"payment:{o.id}")
            elif isinstance(o, Expense) and get_history(o, "deleted_at").added and o.deleted_at:
                _remove(session, f"expense:{o.id}")
            elif isinstance(o, CommissionPayout) and get_history(o, "status").added:
                if _val(o.status) in ("approved", "processed"):
                    _post_payout(session, nums, o)
                else:
                    _remove(session, f"commission_payout:{o.id}")
            elif isinstance(o, InsuranceClaim) and get_history(o, "status").added:
                if o.status == "paid":
                    _post_claim(session, nums, o)
                else:
                    _remove(session, f"insurance_claim:{o.id}")
        for o in list(session.deleted):
            for kind, prefix in ((Payment, "payment"), (RentalPayment, "rental_payment"),
                                 (DebtPayment, "debt_payment"), (Expense, "expense"),
                                 (CommissionPayout, "commission_payout"), (InsuranceClaim, "insurance_claim")):
                if isinstance(o, kind):
                    _remove(session, f"{prefix}:{o.id}")


def install():
    """Hook every session (idempotent)."""
    if not event.contains(Session, "after_flush", _after_flush):
        event.listen(Session, "after_flush", _after_flush)


def backfill(db: Session) -> int:
    """Post what was recorded before the hook existed. Safe to run again: nothing is posted twice."""
    Payment, RentalPayment, DebtPayment, Expense, CommissionPayout, InsuranceClaim = _kinds()
    nums = _Numbers()
    before = len(db.new)
    with db.no_autoflush:
        for p in db.query(Payment).all():
            _post_invoice_payment(db, nums, p)
        for p in db.query(RentalPayment).all():
            _post_rental_payment(db, nums, p)
        for p in db.query(DebtPayment).all():
            _post_debt_payment(db, nums, p)
        for e in db.query(Expense).filter(Expense.deleted_at.is_(None)).all():
            _post_legacy_expense(db, nums, e)
        for p in db.query(CommissionPayout).all():
            if _val(p.status) in ("approved", "processed"):
                _post_payout(db, nums, p)
        for c in db.query(InsuranceClaim).filter(InsuranceClaim.status == "paid").all():
            _post_claim(db, nums, c)
        from app.modules.stock.shop_order_models import ShopOrder
        for o in db.query(ShopOrder).all():
            if _shop_paid(o):
                _post_shop_order(db, nums, o)
    n = len(db.new) - before
    db.commit()
    return n
