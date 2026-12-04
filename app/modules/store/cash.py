"""Cash drawer: each safebox is counted when the day opens and when it closes.

The books say how much should be in the safebox (its balance moves with every sale, expense and
transfer). The count says how much is really there. Any gap is kept, with who counted and why,
until the owner accepts it (the balance is then set to the count, traced).
"""
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import require_permission
from app.core.enums import CashSessionStatus as St
from app.modules.finance.extended_models import FinanceExpense, IncomeRecord, Location, MoneyAccount, MoneyTransfer
from app.modules.finance.models import CashSession

router = APIRouter(prefix="/api/v1/store/cash", tags=["Store"])
DRAWERS = ("safebox", "cash")


def _name(db, uid):
    from app.modules.users.models import User
    u = db.get(User, uid) if uid else None
    return f"{u.first_name or ''} {u.last_name or ''}".strip() if u else None


def _flows(db: Session, acc: MoneyAccount, since: datetime, until: Optional[datetime] = None) -> dict:
    """Money in and out of the safebox since the drawer opened (in the safebox's currency)."""
    from app.modules.finance.ledger import account_amount
    until = until or datetime.utcnow()
    rows = []
    for model, sign, label in ((IncomeRecord, 1, "in"), (FinanceExpense, -1, "out")):
        q = db.query(model).filter(model.money_account_id == acc.id, model.deleted_at.is_(None),
                                   model.created_at >= since, model.created_at <= until)
        if model is FinanceExpense:
            q = q.filter(model.status == "paid")
        for r in q.all():
            amt = account_amount(db, acc.id, r.amount, r.currency, r.amount_base)
            rows.append({"kind": label, "at": r.created_at, "amount": sign * amt, "what": r.description,
                         "method": r.payment_method})
    for t in db.query(MoneyTransfer).filter(MoneyTransfer.deleted_at.is_(None), MoneyTransfer.created_at >= since,
                                            MoneyTransfer.created_at <= until,
                                            (MoneyTransfer.from_account_id == acc.id) | (MoneyTransfer.to_account_id == acc.id)).all():
        out = t.from_account_id == acc.id
        other = db.get(MoneyAccount, t.to_account_id if out else t.from_account_id)
        rows.append({"kind": "transfer", "at": t.created_at,
                     "amount": -float(t.amount) if out else float(t.amount_to),
                     "what": f"{'Vers' if out else 'De'} {other.name if other else '?'}", "method": "transfer"})
    rows.sort(key=lambda r: r["at"])
    return {"money_in": sum(r["amount"] for r in rows if r["amount"] > 0),
            "money_out": -sum(r["amount"] for r in rows if r["amount"] < 0), "lines": rows}


def _out(db: Session, s: CashSession, acc: MoneyAccount, live=False) -> dict:
    d = {
        "id": s.id, "status": s.status, "money_account_id": s.money_account_id,
        "opened_at": s.opened_at, "opened_by": _name(db, s.staff_id),
        "opening_counted": float(s.opening_balance or 0), "opening_expected": float(s.opening_expected or 0),
        "opening_gap": float(s.opening_balance or 0) - float(s.opening_expected or 0), "opening_note": s.opening_note,
        "closed_at": s.closed_at, "closed_by": _name(db, s.closed_by),
        "expected_close": float(s.expected_close) if s.expected_close is not None else None,
        "counted_close": float(s.actual_close) if s.actual_close is not None else None,
        "gap": float(s.discrepancy) if s.discrepancy is not None else None, "closing_note": s.closing_note,
        "approved_by": _name(db, s.approved_by), "approved_at": s.approved_at,
    }
    if live:
        f = _flows(db, acc, s.opened_at, s.closed_at)
        d.update(money_in=f["money_in"], money_out=f["money_out"], lines=f["lines"],
                 expected_now=float(acc.current_balance or 0))
    return d


def _drawer(db: Session, company_id: int, account_id: int) -> MoneyAccount:
    acc = db.query(MoneyAccount).filter_by(id=account_id, company_id=company_id, is_active=True).first()
    if not acc or acc.type not in DRAWERS:
        raise HTTPException(404, "Safebox not found")
    return acc


def open_session(db: Session, account_id: int) -> Optional[CashSession]:
    return db.query(CashSession).filter_by(money_account_id=account_id, status=St.open).first()


@router.get("")
def drawers(db: Session = Depends(get_db), current_user=Depends(require_permission("finance:accounts"))):
    cid = current_user.company_id
    out = []
    for acc in db.query(MoneyAccount).filter(MoneyAccount.company_id == cid, MoneyAccount.is_active.is_(True),
                                             MoneyAccount.type.in_(DRAWERS)).order_by(MoneyAccount.name).all():
        s = open_session(db, acc.id)
        last = (db.query(CashSession).filter(CashSession.money_account_id == acc.id, CashSession.status != St.open)
                .order_by(CashSession.id.desc()).first())
        loc = db.get(Location, acc.location_id) if acc.location_id else None
        out.append({"account_id": acc.id, "name": acc.name, "currency": acc.currency, "location_id": acc.location_id,
                    "location": loc.name if loc else None, "balance": float(acc.current_balance or 0),
                    "open": _out(db, s, acc, live=True) if s else None,
                    "last": _out(db, last, acc) if last else None})
    gaps = (db.query(CashSession).filter(CashSession.company_id == cid, CashSession.status == St.discrepancy_flagged)
            .order_by(CashSession.id.desc()).all())
    return {"drawers": out, "gaps": [dict(_out(db, g, db.get(MoneyAccount, g.money_account_id)),
                                          account=db.get(MoneyAccount, g.money_account_id).name) for g in gaps]}


class OpenIn(BaseModel):
    money_account_id: int
    counted: float
    note: Optional[str] = None


@router.post("/open", status_code=201)
def open_drawer(body: OpenIn, db: Session = Depends(get_db), current_user=Depends(require_permission("finance:accounts"))):
    acc = _drawer(db, current_user.company_id, body.money_account_id)
    if open_session(db, acc.id):
        raise HTTPException(422, f"{acc.name} is already open.")
    if body.counted < 0:
        raise HTTPException(422, "The count cannot be negative.")
    expected = float(acc.current_balance or 0)
    if abs(body.counted - expected) > 0.5 and not (body.note or "").strip():
        raise HTTPException(422, f"The count ({body.counted:,.0f}) is not what the books say ({expected:,.0f}). Say why.")
    s = CashSession(company_id=current_user.company_id, branch_id=current_user.branch_id, staff_id=current_user.id,
                    status=St.open, money_account_id=acc.id, opening_balance=body.counted, opening_expected=expected,
                    opening_note=(body.note or "").strip() or None, opened_at=datetime.utcnow())
    db.add(s)
    db.commit()
    db.refresh(s)
    return _out(db, s, acc, live=True)


class CloseIn(BaseModel):
    counted: float
    note: Optional[str] = None


@router.post("/{session_id}/close")
def close_drawer(session_id: int, body: CloseIn, db: Session = Depends(get_db),
                 current_user=Depends(require_permission("finance:accounts"))):
    s = db.query(CashSession).filter_by(id=session_id, company_id=current_user.company_id).first()
    if not s or s.status != St.open:
        raise HTTPException(404, "No open drawer with this number.")
    acc = _drawer(db, current_user.company_id, s.money_account_id)
    if body.counted < 0:
        raise HTTPException(422, "The count cannot be negative.")
    expected = float(acc.current_balance or 0)
    gap = round(body.counted - expected, 2)
    if abs(gap) > 0.5 and not (body.note or "").strip():
        raise HTTPException(422, f"{'Missing' if gap < 0 else 'Extra'} {abs(gap):,.0f}: say why before closing.")
    s.expected_close, s.actual_close, s.discrepancy = expected, body.counted, gap
    s.closing_note = (body.note or "").strip() or None
    s.closed_at, s.closed_by = datetime.utcnow(), current_user.id
    s.status = St.discrepancy_flagged if abs(gap) > 0.5 else St.closed
    db.commit()
    return _out(db, s, acc, live=True)


@router.post("/{session_id}/accept")
def accept_gap(session_id: int, db: Session = Depends(get_db), current_user=Depends(require_permission("finance:accounts"))):
    """The owner accepts a counted gap: the safebox balance becomes what was counted."""
    if not getattr(current_user, "is_superadmin", False):
        raise HTTPException(403, "Only the owner can accept a cash gap.")
    s = db.query(CashSession).filter_by(id=session_id, company_id=current_user.company_id).first()
    if not s or s.status != St.discrepancy_flagged:
        raise HTTPException(404, "No gap to accept.")
    acc = _drawer(db, current_user.company_id, s.money_account_id)
    acc.current_balance = float(acc.current_balance or 0) + float(s.discrepancy or 0)
    when = datetime.utcnow()
    acc.notes = ((acc.notes or "") + f"\nÉcart de caisse accepté le {when:%d/%m/%Y} : {float(s.discrepancy):+,.0f} "
                 f"(caisse #{s.id}{' — ' + s.closing_note if s.closing_note else ''})").strip()
    s.status, s.approved_by, s.approved_at = St.approved, current_user.id, when
    db.commit()
    return _out(db, s, acc)


@router.get("/history")
def history(money_account_id: Optional[int] = None, limit: int = 30, db: Session = Depends(get_db),
            current_user=Depends(require_permission("finance:accounts"))):
    q = db.query(CashSession).filter(CashSession.company_id == current_user.company_id,
                                     CashSession.money_account_id.isnot(None))
    if money_account_id:
        q = q.filter(CashSession.money_account_id == money_account_id)
    out = []
    for s in q.order_by(CashSession.id.desc()).limit(min(limit, 100)).all():
        acc = db.get(MoneyAccount, s.money_account_id)
        out.append(dict(_out(db, s, acc), account=acc.name if acc else None))
    return out
