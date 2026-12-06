"""
Global search — the ⌘K box in the app's header.

GET /api/v1/search?q=…  →  {"groups": [{"type", "label", "items": [{id, title, subtitle, href}]}]}

One call looks through customers, products, orders, shipments, invoices, containers and
suppliers of the user's company. Each group appears only when the user may read that module,
so search never shows what the list page would refuse.
"""
from sqlalchemy import String, case, cast, func, or_
from urllib.parse import quote

from sqlalchemy.orm import Session
from fastapi import APIRouter, Depends, Query

from app.core.database import get_db
from app.core.dependencies import get_current_user

router = APIRouter(prefix="/api/v1", tags=["search"], dependencies=[Depends(get_current_user)])


def _granted(user) -> set[str] | None:
    """The user's permission keys; None means everything (superadmin). Same rules as require_permission."""
    if user.is_superadmin:
        return None
    keys: set[str] = set()
    for ur in user.roles:
        for rp in ur.role.permissions:
            keys.add(rp.permission.key)
    for flag in user.permission_flags:
        if flag.granted:
            keys.add(flag.permission_key)
        else:
            keys.discard(flag.permission_key)
    return keys


def _like(cols, words):
    """Every word must appear in at least one of the columns."""
    return [or_(*[c.ilike(f"%{w}%") for c in cols]) for w in words]


def _join(*parts) -> str:
    return " · ".join(str(p) for p in parts if p not in (None, ""))


@router.get("/search")
def global_search(
    q: str = Query(..., min_length=1, max_length=100),
    limit: int = Query(5, ge=1, le=20),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    from app.modules.customers.models import Customer, Supplier
    from app.modules.stock.models import Product
    from app.modules.orders.models import Order
    from app.modules.cargo.models import Shipment
    from app.modules.finance.models import Invoice
    from app.modules.containers.models import Container

    words = [w for w in q.replace(",", " ").split() if w][:6]
    if not words:
        return {"groups": []}
    perms = _granted(user)
    can = lambda key: perms is None or key in perms  # noqa: E731
    cid = user.company_id
    groups = []

    if can("customers:read"):
        rows = (db.query(Customer)
                .filter(Customer.company_id == cid, Customer.deleted_at.is_(None),
                        *_like([Customer.first_name, Customer.last_name, Customer.company_name, Customer.phone,
                                Customer.whatsapp, Customer.email, Customer.customer_code, Customer.city], words))
                .order_by(Customer.id.desc()).limit(limit).all())
        items = []
        for c in rows:
            name = c.company_name if c.entity_type == "company" and c.company_name else \
                " ".join(x for x in (c.first_name, c.last_name) if x) or c.company_name or c.customer_code
            items.append({"id": c.id, "title": name, "subtitle": _join(c.customer_code, c.phone, c.city),
                          "href": f"/customers/{c.id}"})
        groups.append({"type": "customer", "label": "Customers", "items": items})

    if can("stock:read"):
        rows = (db.query(Product)
                .filter(Product.company_id == cid, Product.deleted_at.is_(None),
                        *_like([Product.name, Product.sku, Product.brand, Product.model_number], words))
                # "hp" lists HP products before a Lenovo whose model code holds "HP9"
                .order_by(case((func.lower(Product.brand).in_([w.lower() for w in words]), 0), else_=1),
                          Product.is_active.desc(), Product.id.desc()).limit(limit).all())
        groups.append({"type": "product", "label": "Products", "items": [
            {"id": p.id, "title": p.name,
             "subtitle": _join(p.sku, p.brand, f"{int(p.sell_price):,} XAF".replace(",", " ")
                               if p.sell_price is not None else None),
             "href": f"/stock?q={quote(p.name)}"} for p in rows]})

    if can("orders:read"):
        rows = (db.query(Order, Customer)
                .outerjoin(Customer, Customer.id == Order.customer_id)
                .filter(Order.company_id == cid, Order.deleted_at.is_(None),
                        *_like([Order.order_number, Order.supplier_ref_number, Customer.first_name,
                                Customer.last_name, Customer.company_name, Customer.phone], words))
                .order_by(Order.id.desc()).limit(limit).all())
        groups.append({"type": "order", "label": "Orders", "items": [
            {"id": o.id, "title": o.order_number,
             "subtitle": _join(c and (c.company_name or " ".join(x for x in (c.first_name, c.last_name) if x)),
                               o.status, f"{int(o.total or 0):,} {o.currency}".replace(",", " ")),
             "href": f"/orders?q={quote(o.order_number)}"} for o, c in rows]})

    if can("cargo:read"):
        rows = (db.query(Shipment)
                .filter(Shipment.company_id == cid, Shipment.deleted_at.is_(None),
                        *_like([Shipment.tracking_number, Shipment.sender_name, Shipment.sender_phone,
                                Shipment.receiver_name, Shipment.receiver_phone, Shipment.receiver_city,
                                cast(Shipment.id, String)], words))
                .order_by(Shipment.id.desc()).limit(limit).all())
        groups.append({"type": "shipment", "label": "Shipments", "items": [
            {"id": s.id, "title": s.tracking_number or f"Draft #{s.id}",
             "subtitle": _join(s.sender_name and s.receiver_name and f"{s.sender_name} → {s.receiver_name}"
                               or s.receiver_name or s.sender_name, s.receiver_city, s.status),
             "href": f"/shipments/{s.id}"} for s in rows]})

        rows = (db.query(Container)
                .filter(Container.company_id == cid,
                        *_like([Container.container_number, Container.tracking_number, Container.invoice_number], words))
                .order_by(Container.id.desc()).limit(limit).all())
        groups.append({"type": "container", "label": "Containers", "items": [
            {"id": k.id, "title": k.container_number, "subtitle": _join(k.tracking_number, getattr(k.status, "value", k.status)),
             "href": f"/containers/{k.id}"} for k in rows]})

    if can("finance:invoices"):
        rows = (db.query(Invoice, Customer)
                .outerjoin(Customer, Customer.id == Invoice.customer_id)
                .filter(Invoice.company_id == cid, Invoice.deleted_at.is_(None),
                        *_like([Invoice.invoice_number, Customer.first_name, Customer.last_name,
                                Customer.company_name], words))
                .order_by(Invoice.id.desc()).limit(limit).all())
        groups.append({"type": "invoice", "label": "Invoices", "items": [
            {"id": i.id, "title": i.invoice_number,
             "subtitle": _join(c and (c.company_name or " ".join(x for x in (c.first_name, c.last_name) if x)),
                               i.status, f"{int(i.total or 0):,} {i.currency or 'XAF'}".replace(",", " ")),
             "href": f"/invoices/{i.id}"} for i, c in rows]})

    if can("procurement:read"):
        rows = (db.query(Supplier)
                .filter(Supplier.company_id == cid, Supplier.deleted_at.is_(None),
                        *_like([Supplier.name, Supplier.code, Supplier.phone, Supplier.email], words))
                .order_by(Supplier.name).limit(limit).all())
        groups.append({"type": "supplier", "label": "Suppliers", "items": [
            {"id": s.id, "title": s.name, "subtitle": _join(s.code, s.phone, s.city),
             "href": f"/suppliers?q={quote(s.name)}"} for s in rows]})

    return {"groups": [g for g in groups if g["items"]]}
