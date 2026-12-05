"""
Public shop API — no authentication required.
Used by tehtek.com to display products.

Endpoints:
  GET  /api/v1/shop/products          — paginated list of published products
  GET  /api/v1/shop/products/{id}     — single product detail
  GET  /api/v1/shop/categories        — list categories that have published products
  GET  /api/v1/shop/featured          — featured products (is_featured=True)
"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.modules.finance.extended_models import Location
from app.modules.stock.models import Product, ProductCategory, StockItem

router = APIRouter(prefix="/api/v1/shop", tags=["shop-public"])


def _to_shop_out(product: Product, db: Session) -> dict:
    """Serialize a product for public consumption (no cost_price)."""
    # Sum available qty across all warehouses
    stock_row = (
        db.query(func.sum(StockItem.quantity - StockItem.reserved_qty))
        .filter(StockItem.product_id == product.id)
        .scalar()
    )
    available = max(int(stock_row or 0), 0)

    # Where it is: quantity ready at each shop (Best Buy style "available at …")
    rows = (
        db.query(Location.name, Location.city, func.sum(StockItem.quantity - StockItem.reserved_qty))
        .join(Location, Location.id == StockItem.location_id)
        .filter(StockItem.product_id == product.id)
        .group_by(Location.id, Location.name, Location.city)
        .all()
    )
    locations = [{"name": n, "city": c, "qty": int(q)} for n, c, q in rows if q and int(q) > 0]

    return {
        "id": product.id,
        "sku": product.sku or "",
        "name": product.name,
        "name_fr": product.name_fr,
        "description": product.description,
        "brand": product.brand,
        "category": product.category,
        "subcategory": product.subcategory,
        "model_number": product.model_number,
        "condition": product.condition or "new",
        "tags": product.tags,
        "weight_kg": float(product.weight_kg) if product.weight_kg is not None else None,
        "sell_price": float(product.sell_price) if product.sell_price is not None else None,
        "compare_price": float(product.compare_price) if product.compare_price is not None else None,
        "warranty_months": product.warranty_months,
        "image_url": product.image_url,
        "image_urls": product.image_urls or [],
        "is_featured": bool(product.is_featured),
        "stock_available": available,
        "locations": locations,
        "unit": product.unit,
    }


@router.get("/products")
def list_shop_products(
    category: Optional[str] = Query(None),
    cat:      Optional[str] = Query(None, description="Same as category (the shop's homepage rows send it)"),
    sub:      Optional[str] = Query(None, description="Subcategory, or several separated by commas (e.g. desktop,all_in_one)"),
    search:   Optional[str] = Query(None),
    brand:    Optional[str] = Query(None),
    condition: Optional[str] = Query(None, description="new, used (grades A/B/C), refurbished, or an exact grade"),
    featured: Optional[bool] = Query(None),
    in_stock: Optional[bool] = Query(None, description="Only products with stock"),
    sort:     Optional[str] = Query(None, description="new | price_asc | price_desc | deals | priced (default: featured, then priced first)"),
    exclude:  Optional[int] = Query(None, description="Leave this product out (related products)"),
    page:     int = Query(1, ge=1),
    per_page: int = Query(24, ge=1, le=100),
    db: Session = Depends(get_db),
):
    """List published products — no auth required."""
    category = category or cat
    q = (
        db.query(Product)
        .filter(
            Product.is_published == True,  # noqa: E712
            Product.is_active == True,
            Product.deleted_at.is_(None),
        )
    )
    if category:
        q = q.filter(Product.category == category)
    if sub:
        q = q.filter(Product.subcategory.in_([x.strip() for x in sub.split(",") if x.strip()]))
    if featured is True:
        q = q.filter(Product.is_featured == True)  # noqa: E712
    if brand:
        q = q.filter(func.lower(Product.brand) == brand.strip().lower())
    if exclude:
        q = q.filter(Product.id != exclude)
    if in_stock:
        have = (
            db.query(StockItem.product_id)
            .group_by(StockItem.product_id)
            .having(func.sum(StockItem.quantity - StockItem.reserved_qty) > 0)
        )
        q = q.filter(Product.id.in_(have))
    if condition == "used":
        q = q.filter(Product.condition.in_(["used_a", "used_b", "used_c"]))
    elif condition == "new":
        q = q.filter(or_(Product.condition == "new", Product.condition.is_(None)))
    elif condition:
        q = q.filter(Product.condition == condition)
    if search:
        words = [w.strip() for w in search.split() if w.strip()]
        if words:
            def _word_match(word: str):
                """Match a single word against all searchable text fields."""
                t = f"%{word}%"
                return (
                    Product.name.ilike(t)
                    | Product.name_fr.ilike(t)
                    | Product.brand.ilike(t)
                    | Product.model_number.ilike(t)
                    | Product.description.ilike(t)
                    | Product.sku.ilike(t)
                )

            # Strict: every word must appear somewhere (any order, any field)
            q_strict = q.filter(*[_word_match(w) for w in words])
            if q_strict.count() > 0:
                q = q_strict
            else:
                # Fallback: at least one word matches — show something rather than nothing
                q = q.filter(or_(*[_word_match(w) for w in words]))

    if sort == "deals":
        q = q.filter(Product.compare_price.isnot(None), Product.sell_price.isnot(None),
                     Product.compare_price > Product.sell_price)
    total = q.count()
    # Products with a price come before "price on request" ones, except when sorting by price
    priced_first = Product.sell_price.is_(None).asc()
    order = {
        "deals":      [(Product.sell_price / Product.compare_price).asc(), Product.id.desc()],
        "price_asc":  [Product.sell_price.asc().nullslast(), Product.id.desc()],
        "price_desc": [Product.sell_price.desc().nullslast(), Product.id.desc()],
        "new":        [Product.id.desc()],
    }.get(sort or "", [Product.is_featured.desc(), priced_first, Product.id.desc()])  # default, also sort=priced
    products = (
        q.order_by(*order)
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    return {
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": max(1, (total + per_page - 1) // per_page),
        "items": [_to_shop_out(p, db) for p in products],
    }


@router.get("/products/{product_id}")
def get_shop_product(product_id: int, db: Session = Depends(get_db)):
    """Single product detail — no auth required."""
    product = (
        db.query(Product)
        .filter(
            Product.id == product_id,
            Product.is_published == True,  # noqa: E712
            Product.is_active == True,
            Product.deleted_at.is_(None),
        )
        .first()
    )
    if not product:
        raise HTTPException(404, "Product not found")
    return _to_shop_out(product, db)


@router.get("/stores")
def list_shop_stores(db: Session = Depends(get_db)):
    """Our shops in Cameroon where a customer can collect an order (pay at the counter)."""
    rows = (
        db.query(Location)
        .filter(Location.status == "active", func.lower(Location.country) == "cameroon")
        .order_by(Location.id)
        .all()
    )
    return [{"name": l.name, "city": (l.city or "").strip(), "address": (l.address or "").strip()} for l in rows]


@router.get("/brands")
def list_shop_brands(db: Session = Depends(get_db)):
    """Brands that have published products, with a count."""
    rows = (
        db.query(Product.brand, func.count(Product.id))
        .filter(
            Product.is_published == True,  # noqa: E712
            Product.is_active == True,
            Product.deleted_at.is_(None),
            Product.brand.isnot(None),
            Product.brand != "",
        )
        .group_by(Product.brand)
        .order_by(func.count(Product.id).desc())
        .all()
    )
    return [{"brand": b, "count": n} for b, n in rows]


@router.get("/categories")
def list_shop_categories(db: Session = Depends(get_db)):
    """All active shop categories from DB, with product count."""
    # count published products per category
    counts: dict[str, int] = dict(
        db.query(Product.category, func.count(Product.id))
        .filter(
            Product.is_published == True,  # noqa: E712
            Product.is_active == True,
            Product.deleted_at.is_(None),
        )
        .group_by(Product.category)
        .all()
    )

    cats = (
        db.query(ProductCategory)
        .filter(
            ProductCategory.is_active == True,  # noqa: E712
            ProductCategory.show_in_shop == True,
            ProductCategory.deleted_at.is_(None),
        )
        .order_by(ProductCategory.sort_order, ProductCategory.key)
        .all()
    )

    return [
        {
            "key":            c.key,
            "label_fr":       c.label_fr,
            "label_en":       c.label_en,
            "icon":           c.icon,
            "description_fr": c.description_fr,
            "description_en": c.description_en,
            "count":          counts.get(c.key, 0),
        }
        for c in cats
    ]


@router.get("/featured")
def list_featured_products(db: Session = Depends(get_db)):
    """Up to 8 featured + published products for the homepage."""
    products = (
        db.query(Product)
        .filter(
            Product.is_published == True,  # noqa: E712
            Product.is_featured == True,
            Product.is_active == True,
            Product.deleted_at.is_(None),
        )
        .order_by(Product.id.desc())
        .limit(8)
        .all()
    )
    return [_to_shop_out(p, db) for p in products]
