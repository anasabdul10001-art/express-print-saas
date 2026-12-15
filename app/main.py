from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy import text

from app.config import settings
from app.core.errors import validation_error_handler
from app.core.rate_limit import limiter
from app.core.sentry import init_sentry
from app.database import Base, SessionLocal, engine
from app.services import site_page_fixes
from app import models  # noqa: F401 - import registers all models with Base, needed for create_all() below
from app.routers import account_data, accounting, admin, affiliate_portal, alerts, amazon, auth, billing, dhl, ebay, ebay_auto_ack, ebay_create_listing, ebay_feedback, ebay_offers, eks, euer, expenses, internetmarke, item_watch, market_research, orders, seller_watch, plans, porto_journal, pricing, print_agents, print_jobs, products, purchases, sales_invoices, shopify, tenants, uploads, ustva

# Before the app is created: a no-op until settings.sentry_dsn is set (see
# app/core/sentry.py) - safe to always call.
init_sentry()

app = FastAPI(title="eBay Seller SaaS API", version="0.1.0")

# There's no Alembic here (see init_db.py) - create_all() only creates
# missing tables, it never adds a column to one that already exists in
# production. Calling it on every startup means a brand-new model (like
# PaymentMethod) gets its table automatically instead of requiring a
# manual `python init_db.py` run against the live database; it's a no-op
# for tables that already exist. Column changes on an existing table still
# need an explicit ALTER below.
Base.metadata.create_all(bind=engine)

with engine.begin() as connection:
    connection.execute(text("ALTER TABLE ebay_accounts DROP CONSTRAINT IF EXISTS ebay_accounts_tenant_id_key"))
    connection.execute(text("CREATE INDEX IF NOT EXISTS ix_ebay_accounts_tenant_id ON ebay_accounts (tenant_id)"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS ebay_account_id UUID REFERENCES ebay_accounts(id) ON DELETE SET NULL"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS ebay_fees DECIMAL(10,2)"))
    for column in ("postage_code INTEGER", "postage_price_cents INTEGER", "postage_reason VARCHAR(255)"):
        connection.execute(text(f"ALTER TABLE orders ADD COLUMN IF NOT EXISTS {column}"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS ebay_report_error VARCHAR(500)"))
    # Only when the column is new: everything shipped before the "Verpackt" button existed left long ago.
    if not connection.execute(text("SELECT 1 FROM information_schema.columns "
                                   "WHERE table_name = 'orders' AND column_name = 'packed_at'")).first():
        connection.execute(text("ALTER TABLE orders ADD COLUMN packed_at TIMESTAMPTZ"))
        connection.execute(text("UPDATE orders SET packed_at = now() WHERE status = 'shipped'"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS amazon_account_id UUID REFERENCES amazon_accounts(id) ON DELETE SET NULL"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS shopify_account_id UUID REFERENCES shopify_accounts(id) ON DELETE SET NULL"))
    connection.execute(text("ALTER TABLE products ADD COLUMN IF NOT EXISTS supplier_shipping_cost DECIMAL(10,2)"))
    connection.execute(text("ALTER TABLE products ADD COLUMN IF NOT EXISTS packaging_cost DECIMAL(10,2)"))
    connection.execute(text("ALTER TABLE products ADD COLUMN IF NOT EXISTS ebay_fee_percent DECIMAL(5,2)"))
    connection.execute(text("ALTER TABLE products ADD COLUMN IF NOT EXISTS postage_packaging_g INTEGER"))
    connection.execute(text("ALTER TABLE products ADD COLUMN IF NOT EXISTS postage_tracked BOOLEAN NOT NULL DEFAULT false"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS ordered_at TIMESTAMPTZ"))
    connection.execute(text("ALTER TABLE order_items ADD COLUMN IF NOT EXISTS image_url VARCHAR(1000)"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS shipping_label_cost DECIMAL(10,2)"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS ebay_fee_credit DECIMAL(10,2)"))
    connection.execute(text("ALTER TABLE expenses ADD COLUMN IF NOT EXISTS external_ref VARCHAR(100)"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS ebay_buyer_total DECIMAL(10,2)"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS ebay_payout DECIMAL(10,2)"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS ebay_payment_status VARCHAR(30)"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS refund_amount DECIMAL(10,2)"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS item_returned_to_stock BOOLEAN NOT NULL DEFAULT FALSE"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS return_shipping_cost DECIMAL(10,2)"))
    connection.execute(text("ALTER TABLE expenses ADD COLUMN IF NOT EXISTS category VARCHAR(50)"))
    connection.execute(text("ALTER TABLE expenses ADD COLUMN IF NOT EXISTS supplier VARCHAR(255)"))
    connection.execute(text("ALTER TABLE expenses ADD COLUMN IF NOT EXISTS invoice_number VARCHAR(100)"))
    connection.execute(text("ALTER TABLE expenses ADD COLUMN IF NOT EXISTS tax_treatment VARCHAR(20)"))
    connection.execute(text("ALTER TABLE IF EXISTS purchases ADD COLUMN IF NOT EXISTS tax_treatment VARCHAR(20)"))
    connection.execute(text("ALTER TABLE expenses ADD COLUMN IF NOT EXISTS vat_amount DECIMAL(10,2)"))
    connection.execute(text("ALTER TABLE IF EXISTS purchases ADD COLUMN IF NOT EXISTS vat_amount DECIMAL(10,2)"))
    connection.execute(text("ALTER TABLE IF EXISTS purchases ADD COLUMN IF NOT EXISTS original_currency VARCHAR(3)"))
    connection.execute(text("ALTER TABLE IF EXISTS purchases ADD COLUMN IF NOT EXISTS original_total DECIMAL(12,2)"))
    connection.execute(text("ALTER TABLE IF EXISTS purchases ADD COLUMN IF NOT EXISTS exchange_rate DECIMAL(12,6)"))
    connection.execute(text("ALTER TABLE IF EXISTS purchases ADD COLUMN IF NOT EXISTS rate_source VARCHAR(10)"))
    connection.execute(text("ALTER TABLE IF EXISTS purchases ADD COLUMN IF NOT EXISTS rate_date DATE"))
    connection.execute(text("ALTER TABLE IF EXISTS purchases ADD COLUMN IF NOT EXISTS in_transit BOOLEAN NOT NULL DEFAULT false"))
    connection.execute(text("ALTER TABLE IF EXISTS purchases ADD COLUMN IF NOT EXISTS arrived_on DATE"))
    connection.execute(text("ALTER TABLE IF EXISTS purchases ADD COLUMN IF NOT EXISTS arrival_costs DECIMAL(10,2)"))
    connection.execute(text("ALTER TABLE IF EXISTS purchase_lines ADD COLUMN IF NOT EXISTS ordered_quantity INTEGER"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS refund_date DATE"))
    connection.execute(text("ALTER TABLE ebay_accounts ADD COLUMN IF NOT EXISTS signing_key_id VARCHAR(255)"))
    connection.execute(text("ALTER TABLE ebay_accounts ADD COLUMN IF NOT EXISTS signing_jwe TEXT"))
    connection.execute(text("ALTER TABLE ebay_accounts ADD COLUMN IF NOT EXISTS signing_private_key_encrypted TEXT"))
    connection.execute(text("ALTER TABLE plans ADD COLUMN IF NOT EXISTS trial_days INTEGER"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS plan_id UUID REFERENCES plans(id)"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS trial_ends_at TIMESTAMPTZ"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS current_period_end TIMESTAMPTZ"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS vat_mode VARCHAR(20) NOT NULL DEFAULT 'kleinunternehmer'"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS porto_report_mode VARCHAR(20) NOT NULL DEFAULT 'gewerbe'"))
    connection.execute(text("ALTER TABLE site_settings ADD COLUMN IF NOT EXISTS logo_height INTEGER"))
    connection.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_url TEXT"))
    connection.execute(text("ALTER TABLE site_settings ADD COLUMN IF NOT EXISTS company_legal_name VARCHAR(255)"))
    connection.execute(text("ALTER TABLE site_settings ADD COLUMN IF NOT EXISTS company_address VARCHAR(1000)"))
    connection.execute(text("ALTER TABLE site_settings ADD COLUMN IF NOT EXISTS company_tax_id VARCHAR(100)"))
    connection.execute(text("ALTER TABLE site_settings ADD COLUMN IF NOT EXISTS company_email VARCHAR(255)"))
    connection.execute(text("ALTER TABLE site_settings ADD COLUMN IF NOT EXISTS last_invoice_number INTEGER NOT NULL DEFAULT 0"))
    connection.execute(text("ALTER TABLE products ADD COLUMN IF NOT EXISTS weight_kg DECIMAL(6,3)"))
    connection.execute(text("ALTER TABLE products ADD COLUMN IF NOT EXISTS length_cm INTEGER"))
    connection.execute(text("ALTER TABLE products ADD COLUMN IF NOT EXISTS width_cm INTEGER"))
    connection.execute(text("ALTER TABLE products ADD COLUMN IF NOT EXISTS height_cm INTEGER"))
    connection.execute(text("ALTER TABLE products ADD COLUMN IF NOT EXISTS unlisted BOOLEAN NOT NULL DEFAULT false"))
    connection.execute(text("ALTER TABLE products ADD COLUMN IF NOT EXISTS acquired_on DATE"))
    connection.execute(text("ALTER TABLE products ADD COLUMN IF NOT EXISTS merged_into UUID"))
    connection.execute(text("ALTER TABLE products ADD COLUMN IF NOT EXISTS ebay_item_id VARCHAR(32)"))
    connection.execute(text("ALTER TABLE products ADD COLUMN IF NOT EXISTS ebay_ended_at TIMESTAMPTZ"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS default_package_weight_kg DECIMAL(6,3) NOT NULL DEFAULT 1.0"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS default_package_length_cm INTEGER NOT NULL DEFAULT 20"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS default_package_width_cm INTEGER NOT NULL DEFAULT 15"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS default_package_height_cm INTEGER NOT NULL DEFAULT 10"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS recipient_name VARCHAR(255)"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS recipient_street1 VARCHAR(255)"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS recipient_street2 VARCHAR(255)"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS recipient_city VARCHAR(100)"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS recipient_state VARCHAR(100)"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS recipient_zip VARCHAR(20)"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS recipient_country_code VARCHAR(2)"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS recipient_phone VARCHAR(50)"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS tracking_number VARCHAR(50)"))
    connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS buyer_username VARCHAR(255)"))
    connection.execute(text("CREATE INDEX IF NOT EXISTS ix_orders_buyer_username ON orders (buyer_username)"))
    connection.execute(text("ALTER TABLE ebay_accounts ADD COLUMN IF NOT EXISTS ebay_immutable_id VARCHAR(255)"))
    connection.execute(text("ALTER TABLE print_jobs ADD COLUMN IF NOT EXISTS label_pdf_data BYTEA"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS label_paper VARCHAR(10) NOT NULL DEFAULT '100x150'"))
    connection.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS early_service_consent_at TIMESTAMPTZ"))
    connection.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS business_confirmed_at TIMESTAMPTZ"))
    connection.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS terms_accepted_at TIMESTAMPTZ"))
    connection.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS terms_version VARCHAR(20)"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS buyer_data_retention_months INTEGER NOT NULL DEFAULT 36"))
    connection.execute(text("ALTER TABLE affiliates ADD COLUMN IF NOT EXISTS password_hash VARCHAR"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS stripe_customer_id VARCHAR(255)"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS stripe_subscription_id VARCHAR(255)"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS subscription_status VARCHAR(30)"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS billing_name VARCHAR(255)"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS billing_street VARCHAR(255)"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS billing_zip VARCHAR(20)"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS billing_city VARCHAR(100)"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS billing_country VARCHAR(2)"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS billing_vat_id VARCHAR(30)"))
    connection.execute(text("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS welcome_email_sent_at TIMESTAMPTZ"))
    for column in ("auto_feedback_enabled BOOLEAN NOT NULL DEFAULT false", "auto_feedback_text VARCHAR(80)",
                   "auto_ack_enabled BOOLEAN NOT NULL DEFAULT false", "auto_ack_text VARCHAR(1000)",
                   "auto_ack_since TIMESTAMPTZ",
                   "alert_email_enabled BOOLEAN NOT NULL DEFAULT true", "alert_email_sent_on DATE"):
        connection.execute(text(f"ALTER TABLE tenants ADD COLUMN IF NOT EXISTS {column}"))
    for column in ("seller_watch_limit INTEGER", "item_watch_limit INTEGER", "tracked_search_limit INTEGER",
                   "accounting_enabled BOOLEAN NOT NULL DEFAULT true"):
        connection.execute(text(f"ALTER TABLE plans ADD COLUMN IF NOT EXISTS {column}"))
    connection.execute(text("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS customer_street VARCHAR(255)"))
    connection.execute(text("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS customer_zip_city VARCHAR(255)"))
    connection.execute(text("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS customer_country VARCHAR(2)"))
    connection.execute(text("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS customer_vat_id VARCHAR(30)"))
    connection.execute(text("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS service_start DATE"))
    connection.execute(text("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS service_end DATE"))
    connection.execute(text("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS paid_on DATE"))
    connection.execute(text("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS payment_method VARCHAR(20)"))
    connection.execute(text("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS stripe_invoice_id VARCHAR(255)"))
    connection.execute(text("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS cancels_id UUID REFERENCES invoices(id)"))
    connection.execute(text("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS pdf BYTEA"))
    connection.execute(text("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS email_sent_at TIMESTAMPTZ"))
    for column in ("print_width_mm INTEGER", "print_height_mm INTEGER", "print_zoom_percent INTEGER",
                   "print_turn BOOLEAN NOT NULL DEFAULT false",
                   "print_mode VARCHAR(10) NOT NULL DEFAULT 'manual'",
                   "send_stamp_number BOOLEAN NOT NULL DEFAULT true",
                   "default_product_code INTEGER", "default_intl_product_code INTEGER",
                   "own_address BOOLEAN NOT NULL DEFAULT false"):
        connection.execute(text(f"ALTER TABLE internetmarke_accounts ADD COLUMN IF NOT EXISTS {column}"))
    connection.execute(text("ALTER TABLE internetmarke_purchases ADD COLUMN IF NOT EXISTS awaiting_print_since TIMESTAMPTZ"))
    connection.execute(text("ALTER TABLE print_agents ADD COLUMN IF NOT EXISTS agent_version VARCHAR(20)"))
    for column in ("layout VARCHAR(15)", "spare_since TIMESTAMPTZ",
                   "previous_order_id UUID REFERENCES orders(id) ON DELETE SET NULL", "reassigned_at TIMESTAMPTZ"):
        connection.execute(text(f"ALTER TABLE internetmarke_purchases ADD COLUMN IF NOT EXISTS {column}"))
    connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_invoices_stripe_invoice_id ON invoices (stripe_invoice_id)"))
    connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_invoices_cancels_id ON invoices (cancels_id)"))
    # Older databases delete invoices together with their account; they have to be kept.
    if connection.execute(text("SELECT 1 FROM pg_constraint WHERE conname = 'invoices_tenant_id_fkey' AND confdeltype = 'c'")).first():
        connection.execute(text("ALTER TABLE invoices DROP CONSTRAINT invoices_tenant_id_fkey, "
                                "ADD CONSTRAINT invoices_tenant_id_fkey FOREIGN KEY (tenant_id) "
                                "REFERENCES tenants(id) ON DELETE RESTRICT"))
    # The packing slip (print_mode INTEGRATED) was removed: nobody gets one printed any more.
    connection.execute(text("UPDATE tenants SET print_mode = 'DASHBOARD_MANUAL' WHERE print_mode = 'INTEGRATED'"))

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)

# Restricted to known frontend origins rather than "*". In production the
# frontend is served from this same app (see the StaticFiles mount below),
# so this mainly matters for local development and testing against a
# separately-hosted frontend. No cookies are used for auth (JWT goes in the
# Authorization header - see app/core/deps.py), so allow_credentials stays
# False; there's nothing it would protect anyway.
ALLOWED_ORIGINS = [
    settings.frontend_url,
    "https://express-print-saas.onrender.com",
    "http://localhost:5500",
    "http://localhost:8899",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(dict.fromkeys(ALLOWED_ORIGINS)),  # de-dup, keep order
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Wrong passages in the public pages stored in the database (see the service).
with SessionLocal() as _session:
    site_page_fixes.apply(_session)

app.include_router(auth.router)
app.include_router(tenants.router)
app.include_router(products.router)
app.include_router(accounting.router)
app.include_router(euer.router)
app.include_router(eks.router)
app.include_router(ustva.router)
app.include_router(account_data.router)
app.include_router(pricing.router)
app.include_router(orders.router)
app.include_router(purchases.router)
app.include_router(alerts.router)
app.include_router(sales_invoices.router)
app.include_router(print_agents.router)
app.include_router(print_jobs.router)
app.include_router(ebay.router)
app.include_router(ebay_offers.router)
app.include_router(ebay_feedback.router)
app.include_router(ebay_auto_ack.router)
app.include_router(ebay_create_listing.router)
app.include_router(shopify.router)
app.include_router(amazon.router)
app.include_router(uploads.router)
app.include_router(expenses.router)
app.include_router(seller_watch.router)
app.include_router(item_watch.router)
app.include_router(market_research.router)
app.include_router(admin.router)
app.include_router(plans.router)
app.include_router(dhl.router)
app.include_router(internetmarke.router)
app.include_router(porto_journal.router)
app.include_router(affiliate_portal.router)
app.include_router(billing.router)


@app.get("/health")
def health_check():
    """Used by Render to confirm the service is alive. No DB call on purpose -
    keep this fast and dependency-free so it can't false-negative from a
    slow database, only from the app process itself being down."""
    return {"status": "ok"}


# Serves the frontend (index.html, login.html, app/dashboard.html, app/ebay.html)
# from the same service, at the same domain, so the API and the UI share one
# Render deployment. Mounted last so it never shadows the API routes above.
class _RevalidatingStaticFiles(StaticFiles):
    """Makes browsers re-check pages and scripts on every visit (a cheap 304 when unchanged).

    Without it a browser may keep an old translations.js after a release while it loads the
    new HTML, and new texts then show as their raw keys.
    """

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response


app.mount("/", _RevalidatingStaticFiles(directory="frontend", html=True), name="frontend")

from app.services import auto_sync, background_jobs, retention_service, seller_watch_service  # noqa: E402

auto_sync.start()
background_jobs.start()
retention_service.start()
seller_watch_service.start()
