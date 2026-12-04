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
from app.modules.finance.extended_models import IncomeRecord, MoneyAccount
from app.modules.finance.extended_router import _account_for, _move, _next_number, _require_cheque_photo
from app.modules.finance.ledger import _rate
from app.modules.orders.models import Order, OrderItem
from app.modules.stock.models import Product, StockMovement
from app.modules.stock.service import get_or_create_stock_item, update_stock_status
from app.modules.stock.shop_order_models import ShopOrder

router = APIRouter(prefix="/api/v1/store", tags=["Store"])

DIRECT = "direct_sale"
WALK_IN = "Client comptoir"


class SaleItem(BaseModel):
    product_id: Optional[int] = None
    description: str
    quantity: int
    unit_price: float
    serials: Optional[str] = None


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
        si = get_or_create_stock_item(db, p, cid)
        if (si.quantity or 0) < i.quantity:
            raise HTTPException(422, f"Only {si.quantity or 0} {p.name} in stock. Receive stock first (Stock > Movement in).")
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
                             reason=f"Vente directe {order.order_number}", created_by=current_user.id))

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
