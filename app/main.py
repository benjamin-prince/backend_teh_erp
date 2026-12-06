"""
TEHTEK ERP — FastAPI Entry Point
URL: https://api2.tehtek.com/api/v1/...

Startup order:
  1. Create all DB tables (create_all)
  2. seed_sequences (MUST be first — everything else calls next_sequence)
  3. seed_parent_company
  4. seed_superadmin

Public whitelist (ACC-008):
  POST /api/v1/auth/login
  POST /api/v1/auth/refresh
  POST /api/v1/auth/password-reset/request
  POST /api/v1/auth/password-reset/confirm
  GET  /api/v1/health
  GET  /api/v1/tracking/{tracking_number}
  GET  /api/v1/whatsapp/webhook   ← Meta verification handshake
  POST /api/v1/whatsapp/webhook   ← Meta message delivery (HMAC-verified)
  POST /api/v1/cargo/web-enquiry  ← teh-cargo.com contact form (honeypot + rate limit)
  POST /api/v1/cargo/pickup       ← teh-cargo.com pickup booking (honeypot + rate limit)
  POST /api/v1/cargo/pickup-photo ← photo of the goods, straight to Cloudinary
  GET  /api/v1/currencies/public  ← exchange rates for the public shop
"""
import logging
from contextlib import asynccontextmanager
from app.modules.service_projects.models import (  # noqa: F401
    ServiceType, ServiceProject, ServiceMilestone
)
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import Base, SessionLocal, engine

from app.modules.companies.models import (  # noqa: F401
    SequenceRegistry, Company, Branch, Department, Team,
    PermissionFlag, ApprovalWorkflow
)
from app.modules.users.models import (  # noqa: F401
    Permission, Role, RolePermission, User, UserRole,
    PermissionFlagUser, RefreshToken, UserAuditLog
)
from app.modules.customers.models import (  # noqa: F401
    Customer, CustomerKYC, CustomerContact, CustomerNote, Supplier, SupplierContact
)
from app.modules.cargo.models import (  # noqa: F401
    Shipment, TrackingEvent, Bag, CarrierAssignment, PickupRequest
)
from app.modules.cargo.route_models import CargoRoute, CargoRouteStop  # noqa: F401
from app.modules.stock.models import (  # noqa: F401
    Product, Warehouse, StockItem, StockMovement, Reservation
)
from app.modules.stock.shop_order_models import ShopOrder  # noqa: F401
from app.modules.orders.models import (  # noqa: F401
    Order, OrderItem, Exception_
)
from app.modules.infrastructure_services.models import (  # noqa: F401
    ServiceTicket, ServiceContract, ClientAsset, WarrantyRecord,
    SolarProject, MaintenanceSchedule
)
from app.modules.commissions.models import (  # noqa: F401
    CommissionPartner, Commission, CommissionPayout, CommissionDispute
)
from app.modules.finance.models import (  # noqa: F401
    Invoice, Payment, CashSession, Expense, Debt, DebtPayment,
    InvoiceNumberLocked
)
from app.modules.insurance.models import (  # noqa: F401
    InsurancePlan, InsurancePolicy, InsuranceClaim
)
from app.modules.finance.extended_models import Location, MoneyAccount, IncomeRecord, FinanceExpense, Receivable, BudgetLine, MoneyTransfer
from app.modules.store.models import StockTransferRequest  # noqa: F401  (create_all)
from app.modules.autopark.models import (  # noqa: F401
    Vehicle, FuelLog, VehicleMaintenance, VehicleDocument, VehicleAssignment
)
from app.modules.rentals.models import (  # noqa: F401
    RentalAsset, RentalContract, RentalPayment
)
from app.modules.whatsapp.models import (  # noqa: F401
    WhatsAppConversation, WhatsAppMessage, WhatsAppLead
)
from app.modules.dawn.models import (  # noqa: F401  (create_all)
    DawnDay, DawnSet, DawnCandidate, DawnResearch,
    DawnProfile, DawnPlanItem, DawnMeal, DawnWeight, DawnTask,
    DawnDayPlan, DawnTracker, DawnLog, DawnAccount, DawnBalance
)
from app.modules.dreams.models import (  # noqa: F401
    DreamState, Dream, DreamStep, DreamHabit, DreamJournal
)

from app.modules.companies.router import router as companies_router
from app.modules.users.router import auth_router, protected_auth_router, users_router, roles_router
from app.modules.customers.router import router as customers_router
from app.modules.cargo.router import router as cargo_router
from app.modules.cargo.web_enquiry import (  # noqa: F401  (model → create_all)
    router as cargo_web_enquiry_router, CargoWebEnquiry
)
from app.modules.cargo.pickup import (  # noqa: F401  (model → create_all)
    router as cargo_pickup_router, admin_router as cargo_pickup_admin_router,
    CargoPickupBooking
)
from app.modules.stock.router import router as stock_router
from app.modules.orders.router import router as orders_router
from app.modules.store.router import router as store_router
from app.modules.store.cash import router as cash_router
from app.modules.infrastructure_services.router import router as infra_router
from app.modules.commissions.router import router as commissions_router
from app.modules.finance.router import router as finance_router
from app.modules.insurance.router import router as insurance_router
from app.modules.containers.router import router as containers_router  # ← NEW
from app.modules.containers.parties_router import router as container_parties_router
from app.modules.service_projects.router import router as service_projects_router
from app.modules.service_projects.service_types_router import router as service_types_router
from app.modules.finance.extended_router import router as finance_extended_router
from app.modules.personal.router import router as personal_router  # ← NEW
from app.modules.cargo.route_router import router as cargo_routes_router
from app.modules.cargo.packing_router import router as packing_router, PackingType
from app.modules.currencies.router import router as currencies_router
from app.modules.currencies.router import public_router as currencies_public_router
from app.modules.currencies.models import Currency  # noqa: F401
from app.modules.stock.shop_router import router as shop_router
from app.modules.stock.serial_router import router as serial_router
from app.modules.stock.category_router import router as category_router
from app.modules.stock.shop_payment_router import router as shop_payment_router
from app.modules.stock.shop_auth_router import router as shop_auth_router
from app.modules.autopark.router import router as autopark_router
from app.modules.rentals.router import router as rentals_router
from app.modules.whatsapp.router import webhook_router as whatsapp_webhook_router
from app.modules.whatsapp.router import admin_router as whatsapp_admin_router
from app.modules.dreams.router import router as dreams_router
from app.modules.dawn.router import router as dawn_router
from app.modules.reminders.models import Reminder  # noqa: F401  (create_all)
from app.modules.reminders.router import router as reminders_router
from app.modules.ads.models import AdCampaign  # noqa: F401  (create_all)
from app.modules.ads.router import router as ads_router
from app.modules.search.router import router as search_router

logger = logging.getLogger("tehtek")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("TEHTEK ERP startup...")
    from app.modules.finance.ledger import install as install_ledger
    install_ledger()
    Base.metadata.create_all(bind=engine)
    # Idempotent column patches (create_all only creates missing tables, not columns).
    from sqlalchemy import text as _sql_text
    with engine.begin() as _conn:
        for _stmt in (
            # Finance entries posted automatically from a payment carry where they came from.
            "ALTER TABLE debts ADD COLUMN IF NOT EXISTS stress VARCHAR(10)",
            "ALTER TABLE money_accounts ADD COLUMN IF NOT EXISTS default_for VARCHAR(200)",
            "ALTER TABLE money_accounts ADD COLUMN IF NOT EXISTS provider VARCHAR(100)",
            "ALTER TABLE money_accounts ADD COLUMN IF NOT EXISTS account_number VARCHAR(100)",
            "ALTER TABLE money_accounts ADD COLUMN IF NOT EXISTS linked_account_id INTEGER",
            "ALTER TABLE money_transfers ADD COLUMN IF NOT EXISTS proof_url VARCHAR(500)",
            "ALTER TABLE stock_items ADD COLUMN IF NOT EXISTS location_id INTEGER",
            "ALTER TABLE cash_sessions ADD COLUMN IF NOT EXISTS money_account_id INTEGER",
            "ALTER TABLE cash_sessions ADD COLUMN IF NOT EXISTS opening_expected NUMERIC(14,2)",
            "ALTER TABLE cash_sessions ADD COLUMN IF NOT EXISTS opening_note TEXT",
            "ALTER TABLE cash_sessions ADD COLUMN IF NOT EXISTS closing_note TEXT",
            "ALTER TABLE cash_sessions ADD COLUMN IF NOT EXISTS closed_by INTEGER",
            "ALTER TABLE cash_sessions ADD COLUMN IF NOT EXISTS approved_at TIMESTAMP",
            "CREATE INDEX IF NOT EXISTS ix_stock_items_location ON stock_items (location_id)",
            # Some debts have no fixed date to be paid.
            "ALTER TABLE debts ALTER COLUMN deadline_date DROP NOT NULL",
            "ALTER TABLE finance_expenses ADD COLUMN IF NOT EXISTS stress VARCHAR(10)",
            "ALTER TABLE debts ADD COLUMN IF NOT EXISTS worst_case TEXT",
            "ALTER TABLE finance_expenses ADD COLUMN IF NOT EXISTS worst_case TEXT",
            "ALTER TABLE income ADD COLUMN IF NOT EXISTS source VARCHAR(60)",
            "ALTER TABLE finance_expenses ADD COLUMN IF NOT EXISTS source VARCHAR(60)",
            "CREATE INDEX IF NOT EXISTS ix_income_source ON income (source)",
            "CREATE INDEX IF NOT EXISTS ix_finance_expenses_source ON finance_expenses (source)",
            "ALTER TABLE reminders ADD COLUMN IF NOT EXISTS contact_name VARCHAR(200)",
            "ALTER TABLE reminders ADD COLUMN IF NOT EXISTS contact_phone VARCHAR(40)",
            "ALTER TABLE reminders ADD COLUMN IF NOT EXISTS address TEXT",
            "ALTER TABLE reminders ADD COLUMN IF NOT EXISTS fee_amount NUMERIC(14,2)",
            "ALTER TABLE reminders ADD COLUMN IF NOT EXISTS fee_currency VARCHAR(10)",
            "ALTER TABLE reminders ADD COLUMN IF NOT EXISTS created_shipment_id INTEGER",
            "ALTER TABLE reminders ADD COLUMN IF NOT EXISTS created_income_id INTEGER",
            "ALTER TABLE reminders ADD COLUMN IF NOT EXISTS created_payment_id INTEGER",
            # dawn_days gained these after the table existed; create_all never
            # adds columns to a table it already found.
            "ALTER TABLE dawn_days ADD COLUMN IF NOT EXISTS wake_time VARCHAR(5)",
            "ALTER TABLE dawn_days ADD COLUMN IF NOT EXISTS drink VARCHAR(20)",
            "ALTER TABLE dawn_days ADD COLUMN IF NOT EXISTS read_note TEXT",
            # A logged entry is weight x reps OR a duration, so neither is required.
            "ALTER TABLE dawn_sets ADD COLUMN IF NOT EXISTS minutes INTEGER",
            "ALTER TABLE dawn_sets ALTER COLUMN weight DROP NOT NULL",
            "ALTER TABLE dawn_sets ALTER COLUMN reps DROP NOT NULL",
            # The day became a 03:30–21:00 timetable, and tasks a plan made the
            # night before rather than a list grown during the day.
            "ALTER TABLE dawn_tasks ADD COLUMN IF NOT EXISTS unplanned INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE dawn_tasks ADD COLUMN IF NOT EXISTS slot VARCHAR(5)",
            "ALTER TABLE dawn_tasks ADD COLUMN IF NOT EXISTS slots INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE dawn_profile ADD COLUMN IF NOT EXISTS day_start VARCHAR(5) NOT NULL DEFAULT '03:30'",
            "ALTER TABLE dawn_profile ADD COLUMN IF NOT EXISTS day_end VARCHAR(5) NOT NULL DEFAULT '21:00'",
            "ALTER TABLE dawn_profile ADD COLUMN IF NOT EXISTS slot_minutes INTEGER NOT NULL DEFAULT 30",
            "ALTER TABLE dawn_logs ADD COLUMN IF NOT EXISTS planned NUMERIC(12,2)",
            # A company customer has no first or last name; the form used to
            # store the company name in first_name and an empty last_name.
            "ALTER TABLE customers ALTER COLUMN first_name DROP NOT NULL",
            "ALTER TABLE customers ALTER COLUMN last_name DROP NOT NULL",
            "UPDATE customers SET entity_type = 'individual' WHERE entity_type = 'person'",
            # A lot quoted at one agreed price, rather than line by line.
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS price_mode VARCHAR(20) NOT NULL DEFAULT 'per_item'",
            "ALTER TABLE orders ADD COLUMN IF NOT EXISTS fixed_total NUMERIC(14,2)",
            # "working_day" does not fit in the 10 characters a unit label was
            # given; the unit is a word, not a code.
            "ALTER TABLE orders ALTER COLUMN delivery_delay_unit TYPE VARCHAR(20)",
            "ALTER TABLE invoices ALTER COLUMN delivery_delay_unit TYPE VARCHAR(20)",
        ):
            _conn.execute(_sql_text(_stmt))
    # One SKU names one product. Created only once the data allows it (a bulk import once gave
    # many products the same code); until then startup goes on and says why.
    try:
        with engine.begin() as _conn:
            _conn.execute(_sql_text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_products_company_sku ON products (company_id, sku) WHERE deleted_at IS NULL"))
    except Exception as e:  # duplicate SKUs still present
        logger.warning(f"Unique SKU index not created yet: {str(e).splitlines()[0]}")
    db: Session = SessionLocal()
    try:
        from app.modules.companies.seeds import run_all_seeds
        run_all_seeds(db)
        from app.modules.users.controller import seed_superadmin
        company = db.query(Company).filter_by(code="TEHTEK").first()
        if company:
            created = seed_superadmin(db, company.id)
            if created:
                logger.info(f"FIRST LAUNCH: superadmin created — email={settings.SUPERADMIN_EMAIL}")
            else:
                logger.info("Superadmin already exists — skipped.")
        from app.modules.insurance.seeds import seed_insurance_plans
        if company:
            seed_insurance_plans(db, company.id)
        logger.info("Seeds complete.")
        # Money in = income, money out = expense: post any payment recorded before the hook existed.
        from app.modules.finance.ledger import backfill
        posted = backfill(db)
        if posted:
            logger.info(f"Finance ledger: posted {posted} earlier payment(s).")
    except Exception as e:
        logger.error(f"Seed error: {e}")
        raise
    finally:
        db.close()
    from app.core.scheduler import start as start_scheduler
    start_scheduler()
    logger.info("TEHTEK ERP ready at /api/v1/")
    yield
    logger.info("TEHTEK ERP shutting down.")


app = FastAPI(
    title="TEHTEK ERP API",
    description="TEHTEK — Cargo, Retail, Infrastructure",
    version="1.3.0",
    docs_url="/api/docs", # if settings.DEBUG else None,
    redoc_url="/api/redoc" if settings.DEBUG else None,
    openapi_url="/api/openapi.json" if settings.DEBUG else None,
    lifespan=lifespan,
)


@app.exception_handler(InvoiceNumberLocked)
def invoice_number_locked_handler(request, exc: InvoiceNumberLocked):
    """SEQ-002: refuse the write instead of silently renumbering an invoice."""
    logger.error("SEQ-002 blocked: %s → %s", exc.old, exc.new)
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.get("/api/v1/health", tags=["system"])
def health():
    return {"status": "ok", "service": "TEHTEK ERP API"}


@app.get("/api/v1/tracking/{tracking_number}", tags=["tracking"])
def public_tracking(tracking_number: str):
    """Customer-facing tracking. No auth required. Returns public events only."""
    db = SessionLocal()
    try:
        shipment = db.query(Shipment).filter_by(tracking_number=tracking_number).first()
        if not shipment:
            raise HTTPException(404, "Tracking number not found")
        public_events = (
            db.query(TrackingEvent)
            .filter_by(shipment_id=shipment.id, is_public=True)
            .order_by(TrackingEvent.created_at.asc())
            .all()
        )
        return {
            "tracking_number": shipment.tracking_number,
            "status": shipment.status,
            "route": shipment.route_legacy,
            "shipment_type": shipment.shipment_type,
            "priority": shipment.priority,
            "sender_name": shipment.sender_name,
            "sender_country": shipment.sender_country,
            "receiver_name": shipment.receiver_name,
            "receiver_phone": shipment.receiver_phone,
            "receiver_country": shipment.receiver_country,
            "receiver_address": shipment.receiver_address,
            "weight_kg": float(shipment.weight_kg) if shipment.weight_kg is not None else None,
            "content_description": shipment.content_description,
            "delivery_type": shipment.delivery_type,
            "created_at": shipment.created_at.isoformat(),
            "events": [
                {
                    "event_type": e.event_type,
                    "description": e.description,
                    "location": e.location,
                    "timestamp": e.created_at.isoformat(),
                    "photos": e.photos or [],
                }
                for e in public_events
            ],
        }
    finally:
        db.close()


app.include_router(auth_router)
app.include_router(protected_auth_router)
app.include_router(users_router)
app.include_router(roles_router)
app.include_router(companies_router)
app.include_router(customers_router)
app.include_router(cargo_router)
app.include_router(cargo_web_enquiry_router)  # public — teh-cargo.com contact form (ACC-008)
app.include_router(cargo_pickup_router)       # public — teh-cargo.com pickup booking (ACC-008)
app.include_router(cargo_pickup_admin_router) # authed — ERP screen for pickups & enquiries
app.include_router(cargo_routes_router)
app.include_router(packing_router)
app.include_router(stock_router)
app.include_router(orders_router)
app.include_router(store_router)
app.include_router(cash_router)               # cash drawer: count each safebox at open and close              # direct sales + online store orders
app.include_router(infra_router)
app.include_router(commissions_router)
app.include_router(finance_extended_router)
app.include_router(finance_router)
app.include_router(insurance_router)
app.include_router(containers_router)  # ← ADD THIS
app.include_router(container_parties_router)
app.include_router(service_projects_router)
app.include_router(service_types_router)
app.include_router(personal_router)
app.include_router(currencies_public_router)  # public — exchange rates for the shop (ACC-008)
app.include_router(currencies_router)
app.include_router(shop_router)         # public — no auth
app.include_router(shop_payment_router) # public — checkout & payment webhooks
app.include_router(shop_auth_router)    # public — customer portal auth
app.include_router(serial_router)       # traceability — auth via router dependency
app.include_router(autopark_router)     # fleet management — auth via router dependency
app.include_router(rentals_router)      # rentals — auth via router dependency
app.include_router(category_router)     # category taxonomy — authenticated
app.include_router(whatsapp_webhook_router)  # public — Meta WhatsApp webhook (ACC-008)
app.include_router(whatsapp_admin_router)    # whatsapp conversations & leads — authenticated
app.include_router(dreams_router)
app.include_router(dawn_router)              # authed — Dawn Block Android app
app.include_router(reminders_router)         # payment/pickup/custom reminders — authenticated
app.include_router(search_router)            # ⌘K global search — authenticated
app.include_router(ads_router)               # ad campaigns: spend + lead attribution — authenticated
