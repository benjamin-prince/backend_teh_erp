"""Store: direct sales at the counter, and the orders placed on the online store (tehtek.com).

A direct sale is one step: an order (already delivered), stock out for each product, and the money
received as income into the account or safebox it went into. Online orders are read and moved along
here; the ledger records their income when they are paid (or delivered, for cash on delivery).
"""
import json
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import require_permission
from app.modules.customers.models import Customer
from app.modules.finance.extended_models import IncomeRecord, Location as LocationEntry, MoneyAccount
from app.modules.finance.extended_router import _account_for, _move, _next_number, _require_cheque_photo
from app.modules.finance.ledger import _rate
from app.modules.orders.models import Order, OrderItem
from app.modules.stock.models import Product, StockItem, StockMovement
from app.modules.stock.service import get_or_create_stock_item, update_stock_status
from app.modules.stock.shop_order_models import ShopOrder
from app.modules.store.models import StockTransferRequest

router = APIRouter(prefix="/api/v1/store", tags=["Store"])

DIRECT = "direct_sale"
WALK_IN = "Client comptoir"


class SaleItem(BaseModel):
    product_id: Optional[int] = None
    description: str
    quantity: int
    unit_price: float
    serials: Optional[str] = None
    location_id: Optional[int] = None          # location the product is taken from (None: not placed)


class SaleIn(BaseModel):
    customer_id: Optional[int] = None          # None: walk-in customer
    items: List[SaleItem]
    discount: float = 0
    currency: str = "XAF"
    payment_method: str = "cash"
    money_account_id: Optional[int] = None     # else the method's default account; refused if none
    receipt_url: Optional[str] = None
    reference: Optional[str] = None
    notes: Optional[str] = None


def _walk_in(db: Session, company_id: int, user_id: int) -> Customer:
    c = db.query(Customer).filter(Customer.company_id == company_id, Customer.first_name == WALK_IN,
                                  Customer.deleted_at.is_(None)).first()
    if c:
        return c
    from app.modules.customers.controller import create_customer
    return create_customer(db, {"company_id": company_id, "first_name": WALK_IN, "last_name": "",
                                "entity_type": "individual", "customer_type": "retail", "country": "Cameroon"}, user_id)


def _loc_name(db: Session, location_id: Optional[int]) -> str:
    if not location_id:
        return "not placed"
    loc = db.get(LocationEntry, location_id)
    return loc.name if loc else f"location #{location_id}"


def _where(db: Session, company_id: int, product_id: int) -> str:
    rows = db.query(StockItem).filter(StockItem.product_id == product_id, StockItem.quantity > 0).all()
    return ", ".join(f"{r.quantity} at {_loc_name(db, r.location_id)}" for r in rows)


@router.get("/stock")
def stock_by_location(db: Session = Depends(get_db), current_user=Depends(require_permission("stock:read"))):
    """Every active product with how many are at each business location."""
    cid = current_user.company_id
    names = {l.id: l.name for l in db.query(LocationEntry).filter(LocationEntry.company_id == cid).all()}
    products = (db.query(Product).filter(Product.company_id == cid, Product.deleted_at.is_(None))
                .order_by(Product.name).all())
    items = (db.query(StockItem).join(Product, StockItem.product_id == Product.id)
             .filter(Product.company_id == cid).all())
    by_product: dict[int, list] = {}
    for it in items:
        by_product.setdefault(it.product_id, []).append(it)
    out = []
    for p in products:
        if getattr(p, "is_active", True) is False:
            continue
        rows = by_product.get(p.id, [])
        out.append({
            "id": p.id, "name": p.name, "sku": p.sku, "unit": p.unit,
            "selling_price": float(p.sell_price) if p.sell_price is not None else None,
            "total": sum(int(r.quantity or 0) for r in rows),
            "locations": [{"location_id": r.location_id, "name": names.get(r.location_id, "Not placed") if r.location_id else "Not placed",
                           "quantity": int(r.quantity or 0)} for r in rows if (r.quantity or 0) > 0],
        })
    return out


class MoveIn(BaseModel):
    product_id: int
    quantity: int
    from_location_id: Optional[int] = None     # None: stock not placed yet
    to_location_id: int
    note: Optional[str] = None


@router.post("/stock/move", status_code=201)
def move_stock(body: MoveIn, db: Session = Depends(get_db), current_user=Depends(require_permission("stock:receive"))):
    """Stock carried from one location to another (or placed at a location for the first time)."""
    cid = current_user.company_id
    if body.quantity <= 0:
        raise HTTPException(422, "Quantity must be more than 0.")
    if body.from_location_id == body.to_location_id:
        raise HTTPException(422, "Choose two different places.")
    if not db.query(LocationEntry).filter_by(id=body.to_location_id, company_id=cid).first():
        raise HTTPException(404, "Location not found")
    p = db.query(Product).filter(Product.id == body.product_id, Product.company_id == cid,
                                 Product.deleted_at.is_(None)).first()
    if not p:
        raise HTTPException(404, "Product not found")
    a, b = _do_move(db, cid, p, body.quantity, body.from_location_id, body.to_location_id, body.note, current_user.id)
    db.commit()
    return {"from": a, "to": b, "quantity": body.quantity, "product": p.name}


def _do_move(db, cid, p, qty, from_id, to_id, note, user_id):
    src = get_or_create_stock_item(db, p, cid, from_id)
    if (src.quantity or 0) < qty:
        raise HTTPException(422, f"Only {src.quantity or 0} {p.name} at {_loc_name(db, from_id)}.")
    dst = get_or_create_stock_item(db, p, cid, to_id)
    a, b = _loc_name(db, from_id), _loc_name(db, to_id)
    why = f"Transfert {a} → {b}" + (f" — {note.strip()}" if note and note.strip() else "")
    src.quantity -= qty
    dst.quantity = (dst.quantity or 0) + qty
    for it in (src, dst):
        it.min_quantity = p.reorder_level or 5
        update_stock_status(it)
    db.add(StockMovement(stock_item_id=src.id, movement_type="out", quantity=qty, reason=why, created_by=user_id))
    db.add(StockMovement(stock_item_id=dst.id, movement_type="in", quantity=qty, reason=why, created_by=user_id))
    return a, b


# ── Transfer requests: a location asks another for stock ─────────────────────

class TransferAsk(BaseModel):
    product_id: int
    quantity: int
    from_location_id: Optional[int] = None
    to_location_id: int
    note: Optional[str] = None


def _user_name(db, uid):
    from app.modules.users.models import User
    u = db.get(User, uid) if uid else None
    return f"{u.first_name or ''} {u.last_name or ''}".strip() if u else None


def _req_out(db, r: StockTransferRequest) -> dict:
    p = db.get(Product, r.product_id)
    return {
        "id": r.id, "product_id": r.product_id, "product": p.name if p else f"#{r.product_id}", "quantity": r.quantity,
        "from_location_id": r.from_location_id, "from": _loc_name(db, r.from_location_id),
        "to_location_id": r.to_location_id, "to": _loc_name(db, r.to_location_id),
        "status": r.status, "note": r.note, "answer": r.answer,
        "requested_by": _user_name(db, r.requested_by), "answered_by": _user_name(db, r.answered_by),
        "created_at": r.created_at, "answered_at": r.answered_at,
    }


@router.post("/transfer-requests", status_code=201)
def ask_transfer(body: TransferAsk, db: Session = Depends(get_db), current_user=Depends(require_permission("stock:read"))):
    cid = current_user.company_id
    if body.quantity <= 0:
        raise HTTPException(422, "Quantity must be more than 0.")
    if body.from_location_id == body.to_location_id:
        raise HTTPException(422, "Choose two different places.")
    p = db.query(Product).filter(Product.id == body.product_id, Product.company_id == cid, Product.deleted_at.is_(None)).first()
    if not p:
        raise HTTPException(404, "Product not found")
    r = StockTransferRequest(company_id=cid, product_id=p.id, quantity=body.quantity, from_location_id=body.from_location_id,
                             to_location_id=body.to_location_id, note=(body.note or "").strip() or None,
                             requested_by=current_user.id, status="pending")
    db.add(r)
    db.commit()
    db.refresh(r)
    return _req_out(db, r)


@router.get("/transfer-requests")
def list_transfer_requests(status: Optional[str] = None, limit: int = 50, db: Session = Depends(get_db),
                           current_user=Depends(require_permission("stock:read"))):
    q = db.query(StockTransferRequest).filter(StockTransferRequest.company_id == current_user.company_id)
    if status:
        q = q.filter(StockTransferRequest.status == status)
    return [_req_out(db, r) for r in q.order_by(StockTransferRequest.id.desc()).limit(min(limit, 200)).all()]


def _pending(db, cid, rid) -> StockTransferRequest:
    r = db.query(StockTransferRequest).filter_by(id=rid, company_id=cid).first()
    if not r:
        raise HTTPException(404, "Request not found")
    if r.status != "pending":
        raise HTTPException(422, f"This request is already {r.status}.")
    return r


@router.post("/transfer-requests/{rid}/send")
def send_transfer(rid: int, db: Session = Depends(get_db), current_user=Depends(require_permission("stock:receive"))):
    """The location that has the stock sends it: the stock moves now."""
    cid = current_user.company_id
    r = _pending(db, cid, rid)
    p = db.get(Product, r.product_id)
    _do_move(db, cid, p, r.quantity, r.from_location_id, r.to_location_id, f"demande #{r.id}", current_user.id)
    r.status, r.answered_by, r.answered_at = "sent", current_user.id, datetime.utcnow()
    db.commit()
    return _req_out(db, r)


class Refusal(BaseModel):
    reason: Optional[str] = None


@router.post("/transfer-requests/{rid}/refuse")
def refuse_transfer(rid: int, body: Refusal, db: Session = Depends(get_db), current_user=Depends(require_permission("stock:read"))):
    r = _pending(db, current_user.company_id, rid)
    r.status = "cancelled" if r.requested_by == current_user.id and not (body.reason or "").strip() else "refused"
    r.answer, r.answered_by, r.answered_at = (body.reason or "").strip() or None, current_user.id, datetime.utcnow()
    db.commit()
    return _req_out(db, r)


@router.post("/sales", status_code=201)
def create_sale(body: SaleIn, db: Session = Depends(get_db),
                current_user=Depends(require_permission("orders:create"))):
    cid = current_user.company_id
    items = [i for i in body.items if i.quantity > 0 and (i.description or "").strip()]
    if not items:
        raise HTTPException(422, "Add at least one item.")
    if any(i.unit_price < 0 for i in items):
        raise HTTPException(422, "A price cannot be negative.")
    subtotal = round(sum(i.quantity * i.unit_price for i in items), 2)
    discount = max(0.0, float(body.discount or 0))
    total = round(subtotal - discount, 2)
    if total <= 0:
        raise HTTPException(422, "The total must be more than 0.")
    _require_cheque_photo(body.payment_method, body.receipt_url)
    acc = _account_for(db, cid, body.money_account_id, body.payment_method)
    if acc.type in ("safebox", "cash"):
        from app.modules.store.cash import open_session
        if not open_session(db, acc.id):
            raise HTTPException(422, f"Open the day for {acc.name} first (Store > Cash drawer): count the cash in it.")

    if body.customer_id:
        customer = db.query(Customer).filter_by(id=body.customer_id, company_id=cid).first()
        if not customer:
            raise HTTPException(404, "Customer not found")
    else:
        customer = _walk_in(db, cid, current_user.id)

    # Stock first: refuse the sale rather than sell what is not on the shelf.
    stock = []
    for i in items:
        if not i.product_id:
            continue
        p = db.query(Product).filter(Product.id == i.product_id, Product.company_id == cid,
                                     Product.deleted_at.is_(None)).first()
        if not p:
            raise HTTPException(404, f"Product not found: {i.description}")
        si = get_or_create_stock_item(db, p, cid, i.location_id)
        if (si.quantity or 0) < i.quantity:
            where = _where(db, cid, p.id)
            raise HTTPException(422, f"Only {si.quantity or 0} {p.name} at {_loc_name(db, i.location_id)}."
                                     + (f" In stock: {where}." if where else " Receive stock first."))
        stock.append((p, si, i))

    from app.modules.companies.controller import next_sequence
    from app.core.enums import SequenceType
    now = datetime.utcnow()
    order = Order(
        company_id=cid, order_number=next_sequence(db, SequenceType.order_number), customer_id=customer.id,
        order_type=DIRECT, status="delivered", currency=body.currency, subtotal=subtotal, tax_amount=0,
        retenue_amount=0, discount_amount=discount, total=total, tax_type="none", tax_rate=0,
        price_mode="per_item", delivered=True, delivered_at=now,
        notes=("Vente directe (magasin)" + (f" — {body.notes.strip()}" if body.notes and body.notes.strip() else "")),
        created_by=current_user.id,
    )
    db.add(order)
    db.flush()
    for i in items:
        db.add(OrderItem(order_id=order.id, product_id=i.product_id, description=i.description.strip(),
                         quantity=i.quantity, unit_price=i.unit_price, line_total=i.quantity * i.unit_price,
                         serials=i.serials))
    for p, si, i in stock:
        si.quantity -= i.quantity
        si.min_quantity = p.reorder_level or 5
        update_stock_status(si)
        db.add(StockMovement(stock_item_id=si.id, movement_type="out", quantity=i.quantity,
                             reason=f"Vente directe {order.order_number} — {_loc_name(db, i.location_id)}",
                             reference_id=order.id, created_by=current_user.id))

    rate = _rate(db, body.currency)
    inc = IncomeRecord(
        company_id=cid, branch_id=current_user.branch_id,
        income_number=_next_number(db, IncomeRecord, IncomeRecord.company_id, "INC", cid),
        date=now, description=f"Vente magasin {order.order_number} — {customer.full_name}",
        category="sales", ref_model="order", ref_id=order.id, ref_label=order.order_number,
        customer_id=customer.id, amount=total, currency=body.currency, exchange_rate=rate,
        amount_base=total * rate, payment_method=body.payment_method,
        notes=(f"Réf : {body.reference.strip()}" if body.reference and body.reference.strip() else None),
        receipt_url=body.receipt_url, money_account_id=acc.id, status="received",
        created_by=current_user.id, source=f"store_sale:{order.id}",
    )
    db.add(inc)
    _move(db, acc, total, body.currency, total * rate, +1)
    db.commit()
    return {"order_id": order.id, "order_number": order.order_number, "income_number": inc.income_number,
            "total": total, "currency": body.currency, "account": acc.name, "customer": customer.full_name}


@router.get("/sales")
def list_sales(limit: int = 50, db: Session = Depends(get_db),
               current_user=Depends(require_permission("orders:read"))):
    from app.modules.users.models import User
    rows = (db.query(Order).filter(Order.company_id == current_user.company_id, Order.order_type == DIRECT,
                                   Order.deleted_at.is_(None))
            .order_by(Order.id.desc()).limit(min(limit, 200)).all())
    out = []
    for o in rows:
        inc = db.query(IncomeRecord).filter(IncomeRecord.source == f"store_sale:{o.id}").first()
        acc = db.get(MoneyAccount, inc.money_account_id) if inc and inc.money_account_id else None
        cust = db.get(Customer, o.customer_id)
        who = db.get(User, o.created_by) if o.created_by else None
        items = db.query(OrderItem).filter_by(order_id=o.id).all()
        out.append({
            "id": o.id, "order_number": o.order_number, "date": o.created_at, "total": float(o.total or 0),
            "currency": o.currency, "customer": cust.full_name if cust else None,
            "items": [{"description": i.description, "quantity": i.quantity, "unit_price": float(i.unit_price)} for i in items],
            "payment_method": inc.payment_method if inc else None, "account": acc.name if acc else None,
            "receipt_url": inc.receipt_url if inc else None, "income_number": inc.income_number if inc else None,
            "cancelled": bool(inc and inc.deleted_at) or o.status == "cancelled",
            "sold_by": (f"{who.first_name or ''} {who.last_name or ''}".strip() if who else None),
        })
    return out


def _sale_detail(db: Session, o: Order) -> dict:
    from app.modules.users.models import User
    inc = db.query(IncomeRecord).filter(IncomeRecord.source == f"store_sale:{o.id}").first()
    acc = db.get(MoneyAccount, inc.money_account_id) if inc and inc.money_account_id else None
    cust = db.get(Customer, o.customer_id)
    who = db.get(User, o.created_by) if o.created_by else None
    items = db.query(OrderItem).filter_by(order_id=o.id).order_by(OrderItem.id).all()
    return {
        "id": o.id, "order_number": o.order_number, "date": o.created_at, "currency": o.currency,
        "subtotal": float(o.subtotal or 0), "discount": float(o.discount_amount or 0), "total": float(o.total or 0),
        "customer": None if not cust else {
            "id": cust.id, "full_name": cust.full_name, "phone": cust.phone, "email": cust.email,
            "nui": cust.nui, "bp": cust.bp, "address": cust.address, "city": cust.city,
            "walk_in": cust.first_name == WALK_IN,
        },
        "items": [{"id": i.id, "product_id": i.product_id, "description": i.description, "quantity": i.quantity,
                   "unit_price": float(i.unit_price), "line_total": float(i.line_total), "serials": i.serials} for i in items],
        "payment_method": inc.payment_method if inc else None, "account": acc.name if acc else None,
        "receipt_url": inc.receipt_url if inc else None, "income_number": inc.income_number if inc else None,
        "sold_by": (f"{who.first_name or ''} {who.last_name or ''}".strip() if who else None),
        "notes": o.notes,
    }


def _direct_sale(db: Session, company_id: int, order_id: int) -> Order:
    o = db.query(Order).filter(Order.id == order_id, Order.company_id == company_id,
                               Order.order_type == DIRECT, Order.deleted_at.is_(None)).first()
    if not o:
        raise HTTPException(404, "Sale not found")
    return o


@router.get("/sales/{order_id}")
def get_sale(order_id: int, db: Session = Depends(get_db), current_user=Depends(require_permission("orders:read"))):
    return _sale_detail(db, _direct_sale(db, current_user.company_id, order_id))


class ItemFix(BaseModel):
    id: int
    description: Optional[str] = None
    serials: Optional[str] = None


class SaleFix(BaseModel):
    customer_id: Optional[int] = None
    items: List[ItemFix] = []


@router.patch("/sales/{order_id}")
def correct_sale(order_id: int, body: SaleFix, db: Session = Depends(get_db),
                 current_user=Depends(require_permission("orders:update"))):
    """Fix what was typed (customer, product names, serial numbers). Amounts and quantities stay:
    the money is already in the account and the stock already out."""
    o = _direct_sale(db, current_user.company_id, order_id)
    changes = []
    inc = db.query(IncomeRecord).filter(IncomeRecord.source == f"store_sale:{o.id}").first()
    if body.customer_id and body.customer_id != o.customer_id:
        c = db.query(Customer).filter_by(id=body.customer_id, company_id=current_user.company_id).first()
        if not c:
            raise HTTPException(404, "Customer not found")
        old = db.get(Customer, o.customer_id)
        changes.append(f"client {old.full_name if old else '?'} → {c.full_name}")
        o.customer_id = c.id
        if inc:
            inc.customer_id = c.id
            inc.description = f"Vente magasin {o.order_number} — {c.full_name}"
    for fix in body.items:
        it = db.query(OrderItem).filter_by(id=fix.id, order_id=o.id).first()
        if not it:
            raise HTTPException(404, f"Line {fix.id} not found")
        if fix.description is not None and fix.description.strip() and fix.description.strip() != it.description:
            changes.append(f"« {it.description} » → « {fix.description.strip()} »")
            it.description = fix.description.strip()
        if fix.serials is not None and (fix.serials.strip() or None) != it.serials:
            changes.append(f"N° série {it.description}")
            it.serials = fix.serials.strip() or None
    if changes:
        who = f"{getattr(current_user, 'first_name', '') or ''}".strip() or f"user {current_user.id}"
        o.notes = ((o.notes or "") + f"\nCorrigé le {datetime.utcnow():%d/%m/%Y %H:%M} par {who} : " + "; ".join(changes)).strip()
        o.updated_at = datetime.utcnow()
        db.commit()
    return _sale_detail(db, o)


# ── Online store (tehtek.com) ────────────────────────────────────────────────

ONLINE_STATUSES = ["pending", "confirmed", "processing", "shipped", "delivered", "cancelled"]


def _online_out(o: ShopOrder) -> dict:
    try:
        items = json.loads(o.items_json or "[]")
    except ValueError:
        items = []
    return {
        "id": o.id, "order_ref": o.order_ref, "date": o.created_at, "updated_at": o.updated_at,
        "customer_name": o.customer_name, "customer_phone": o.customer_phone, "customer_email": o.customer_email,
        "customer_city": o.customer_city, "delivery_address": o.delivery_address, "delivery_notes": o.delivery_notes,
        "items": items, "subtotal": float(o.subtotal or 0), "payment_method": o.payment_method,
        "payment_status": o.payment_status, "payment_ref": o.payment_ref, "status": o.status,
    }


@router.get("/online-orders")
def list_online(status: Optional[str] = None, limit: int = 100, db: Session = Depends(get_db),
                _=Depends(require_permission("orders:read"))):
    q = db.query(ShopOrder)
    if status:
        q = q.filter(ShopOrder.status == status)
    return [_online_out(o) for o in q.order_by(ShopOrder.id.desc()).limit(min(limit, 300)).all()]


class OnlineUpdate(BaseModel):
    status: Optional[str] = None


@router.patch("/online-orders/{order_id}")
def update_online(order_id: int, body: OnlineUpdate, db: Session = Depends(get_db),
                  _=Depends(require_permission("orders:update"))):
    o = db.get(ShopOrder, order_id)
    if not o:
        raise HTTPException(404, "Order not found")
    if body.status:
        if body.status not in ONLINE_STATUSES:
            raise HTTPException(422, f"status: {' | '.join(ONLINE_STATUSES)}")
        if o.status in ("delivered", "cancelled") and body.status != o.status:
            raise HTTPException(422, f"This order is already {o.status}.")
        o.status = body.status
        if body.status == "cancelled" and o.payment_status in ("pending", "cod_pending"):
            o.payment_status = "cancelled"
    o.updated_at = datetime.utcnow()
    db.commit()          # the ledger posts the income when it is paid, or delivered for cash on delivery
    db.refresh(o)
    return _online_out(o)
