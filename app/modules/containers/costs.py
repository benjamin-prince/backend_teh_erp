# app/modules/containers/costs.py
"""Container costs.

A container cost is a finance expense (``finance_expenses``) linked to the
container (``ref_model="container"``, ``ref_id=<container id>``), so every cost
also appears in Finance → Dépenses and in the finance summaries.

``Container.total_spent`` is the sum of those costs (base amount, XAF), plus any
costs recorded in the legacy ``expenses`` table before this module existed.
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.modules.finance.extended_models import FinanceExpense
from app.modules.finance.models import Expense


# Category key → label. The keys are stored in finance_expenses.category.
CONTAINER_COST_CATEGORIES: dict[str, str] = {
    "container_freight":   "Freight (shipping line)",
    "customs_car":         "Customs duties & taxes — Car",
    "customs_bike":        "Customs duties & taxes — Bike / Motorcycle",
    "customs_effects":     "Customs duties & taxes — Personal effects",
    "port_handling":       "Port & handling charges",
    "broker_fees":         "Broker / clearing fees",
    "container_transport": "Inland transport",
    "operations":          "Other operations",
}

CUSTOMS_CATEGORIES: frozenset[str] = frozenset(
    {"customs_car", "customs_bike", "customs_effects"}
)


def recalc_container_spent(db: Session, container_id: int, company_id: int) -> float:
    """Recompute and store ``total_spent`` for a container. Returns the new total.

    Cancelled and deleted expenses are excluded. Caller commits.
    """
    # Imported here to avoid a circular import (containers.models ← router ← here).
    from app.modules.containers.models import Container

    container = db.execute(
        select(Container).where(
            Container.id == container_id,
            Container.company_id == company_id,
        )
    ).scalar_one_or_none()
    if container is None:
        return 0.0

    db.flush()

    finance_total = db.execute(
        select(func.coalesce(func.sum(FinanceExpense.amount_base), 0)).where(
            FinanceExpense.company_id == company_id,
            FinanceExpense.ref_model == "container",
            FinanceExpense.ref_id == container_id,
            FinanceExpense.deleted_at.is_(None),
            FinanceExpense.status != "cancelled",
        )
    ).scalar_one()

    legacy_total = db.execute(
        select(func.coalesce(func.sum(Expense.amount), 0)).where(
            Expense.company_id == company_id,
            Expense.ref_model == "container",
            Expense.ref_id == container_id,
            Expense.deleted_at.is_(None),
        )
    ).scalar_one()

    total = float(finance_total or 0) + float(legacy_total or 0)
    container.total_spent = total
    return total
