"""
Brings an existing database up to the current models when the app starts.

create_all() only creates missing tables, it never adds a column to one that already
exists, and there is no Alembic here (see init_db.py). So a new column on an existing
table goes into COLUMNS below.

During a deploy the old version keeps serving requests while this runs. ALTER TABLE locks
the whole table even if there is nothing to add, and holding such locks on many tables
at once ended in a deadlock with a running request (failed deploy on 16.12.2026). So:
  - the catalog is read first and only what is missing is changed - normally nothing;
  - every table is changed in a transaction of its own;
  - a step that meets a lock gives up quickly, lets the other side go on and tries again.
"""

import logging
import time

from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app import models  # noqa: F401 - import registers all models with Base for create_all()
from app.database import Base, engine

logger = logging.getLogger(__name__)

LOCK_TIMEOUT_SECONDS = 5
ATTEMPTS = 20
PAUSE_SECONDS = 2
_LOCK_ERRORS = ("40P01", "55P03")  # deadlock_detected, lock_not_available

# table -> columns added after the table was first created ("name TYPE ...")
COLUMNS = {
    "orders": [
        "ebay_account_id UUID REFERENCES ebay_accounts(id) ON DELETE SET NULL",
        "ebay_fees DECIMAL(10,2)",
        "postage_code INTEGER",
        "postage_price_cents INTEGER",
        "postage_reason VARCHAR(255)",
        "postage_waiting_since TIMESTAMPTZ",
        "postage_auto_error VARCHAR(500)",
        "ebay_report_error VARCHAR(500)",
        "amazon_account_id UUID REFERENCES amazon_accounts(id) ON DELETE SET NULL",
        "shopify_account_id UUID REFERENCES shopify_accounts(id) ON DELETE SET NULL",
        "ordered_at TIMESTAMPTZ",
        "shipping_label_cost DECIMAL(10,2)",
        "own_label_cost DECIMAL(10,2)",
        "label_price_open BOOLEAN NOT NULL DEFAULT FALSE",
        "ebay_fee_credit DECIMAL(10,2)",
        "ebay_buyer_total DECIMAL(10,2)",
        "ebay_discount DECIMAL(10,2)",
        "ebay_delivery_cost DECIMAL(10,2)",
        "ebay_payout DECIMAL(10,2)",
        "ebay_payment_status VARCHAR(30)",
        "refund_amount DECIMAL(10,2)",
        "item_returned_to_stock BOOLEAN NOT NULL DEFAULT FALSE",
        "return_shipping_cost DECIMAL(10,2)",
        "refund_date DATE",
        "recipient_name VARCHAR(255)",
        "recipient_street1 VARCHAR(255)",
        "recipient_street2 VARCHAR(255)",
        "recipient_city VARCHAR(100)",
        "recipient_state VARCHAR(100)",
        "recipient_zip VARCHAR(20)",
        "recipient_country_code VARCHAR(2)",
        "recipient_phone VARCHAR(50)",
        "tracking_number VARCHAR(50)",
        "buyer_username VARCHAR(255)",
        "buyer_email VARCHAR(255)",
        "shipping_service VARCHAR(100)",
        "delivery_amount DECIMAL(10,2)",
    ],
    "seller_profiles": [
        "phone VARCHAR(50)",
    ],
    "products": [
        "supplier_shipping_cost DECIMAL(10,2)",
        "packaging_cost DECIMAL(10,2)",
        "ebay_fee_percent DECIMAL(5,2)",
        "postage_packaging_g INTEGER",
        "postage_tracked BOOLEAN NOT NULL DEFAULT false",
        "weight_kg DECIMAL(6,3)",
        "length_cm INTEGER",
        "width_cm INTEGER",
        "height_cm INTEGER",
        "unlisted BOOLEAN NOT NULL DEFAULT false",
        "acquired_on DATE",
        "merged_into UUID",
        "ebay_item_id VARCHAR(32)",
        "ebay_ended_at TIMESTAMPTZ",
        "ebay_listing_end_at TIMESTAMPTZ",
        "listing_snapshot TEXT",
        "listing_snapshot_at TIMESTAMPTZ",
    ],
    "order_items": [
        "image_url VARCHAR(1000)",
        "sku VARCHAR(100)",
    ],
    "expenses": [
        "external_ref VARCHAR(100)",
        "category VARCHAR(50)",
        "supplier VARCHAR(255)",
        "invoice_number VARCHAR(100)",
        "tax_treatment VARCHAR(20)",
        "vat_amount DECIMAL(10,2)",
    ],
    "purchases": [
        "tax_treatment VARCHAR(20)",
        "vat_amount DECIMAL(10,2)",
        "original_currency VARCHAR(3)",
        "original_total DECIMAL(12,2)",
        "exchange_rate DECIMAL(12,6)",
        "rate_source VARCHAR(10)",
        "rate_date DATE",
        "in_transit BOOLEAN NOT NULL DEFAULT false",
        "arrived_on DATE",
        "arrival_costs DECIMAL(10,2)",
    ],
    "purchase_lines": [
        "ordered_quantity INTEGER",
    ],
    "ebay_accounts": [
        "signing_key_id VARCHAR(255)",
        "signing_jwe TEXT",
        "signing_private_key_encrypted TEXT",
        "ebay_immutable_id VARCHAR(255)",
    ],
    "shopify_accounts": [
        "access_token_expires_at TIMESTAMPTZ",
        "refresh_token_encrypted TEXT",
        "refresh_token_expires_at TIMESTAMPTZ",
    ],
    "plans": [
        "trial_days INTEGER",
        "seller_watch_limit INTEGER",
        "item_watch_limit INTEGER",
        "tracked_search_limit INTEGER",
        "accounting_enabled BOOLEAN NOT NULL DEFAULT true",
    ],
    "tenants": [
        "plan_id UUID REFERENCES plans(id)",
        "trial_ends_at TIMESTAMPTZ",
        "current_period_end TIMESTAMPTZ",
        "vat_mode VARCHAR(20) NOT NULL DEFAULT 'kleinunternehmer'",
        "porto_report_mode VARCHAR(20) NOT NULL DEFAULT 'gewerbe'",
        "default_package_weight_kg DECIMAL(6,3) NOT NULL DEFAULT 1.0",
        "default_package_length_cm INTEGER NOT NULL DEFAULT 20",
        "default_package_width_cm INTEGER NOT NULL DEFAULT 15",
        "default_package_height_cm INTEGER NOT NULL DEFAULT 10",
        "label_paper VARCHAR(10) NOT NULL DEFAULT '100x150'",
        "buyer_data_retention_months INTEGER NOT NULL DEFAULT 36",
        "stripe_customer_id VARCHAR(255)",
        "stripe_subscription_id VARCHAR(255)",
        "subscription_status VARCHAR(30)",
        "billing_name VARCHAR(255)",
        "billing_street VARCHAR(255)",
        "billing_zip VARCHAR(20)",
        "billing_city VARCHAR(100)",
        "billing_country VARCHAR(2)",
        "billing_vat_id VARCHAR(30)",
        "welcome_email_sent_at TIMESTAMPTZ",
        "auto_feedback_enabled BOOLEAN NOT NULL DEFAULT false",
        "auto_feedback_text VARCHAR(80)",
        "auto_feedback_reply_enabled BOOLEAN NOT NULL DEFAULT false",
        "auto_feedback_reply_text VARCHAR(2000)",
        "auto_ack_enabled BOOLEAN NOT NULL DEFAULT false",
        "auto_ack_text VARCHAR(1000)",
        "auto_ack_since TIMESTAMPTZ",
        "ai_chat_enabled BOOLEAN NOT NULL DEFAULT false",
        "return_messages JSONB",
        "label_prices JSONB",
        "alert_email_enabled BOOLEAN NOT NULL DEFAULT true",
        "alert_email_sent_on DATE",
        "print_problem_notified_at TIMESTAMPTZ",
        "stock_sync_enabled BOOLEAN NOT NULL DEFAULT false",
        "stock_sync_at TIMESTAMPTZ",
        "stock_sync_error VARCHAR(500)",
        "custom_price_monthly DECIMAL(10,2)",
        "plan_overrides JSONB",
        "admin_note VARCHAR(2000)",
        "auto_invoice_enabled BOOLEAN NOT NULL DEFAULT false",
        "auto_invoice_since TIMESTAMPTZ",
    ],
    "site_settings": [
        "pricing_model_applied BOOLEAN NOT NULL DEFAULT FALSE",
        "logo_height INTEGER",
        "company_legal_name VARCHAR(255)",
        "company_address VARCHAR(1000)",
        "company_tax_id VARCHAR(100)",
        "company_email VARCHAR(255)",
        "last_invoice_number INTEGER NOT NULL DEFAULT 0",
    ],
    "users": [
        "avatar_url TEXT",
        "early_service_consent_at TIMESTAMPTZ",
        "business_confirmed_at TIMESTAMPTZ",
        "terms_accepted_at TIMESTAMPTZ",
        "terms_version VARCHAR(20)",
    ],
    "print_jobs": [
        "label_pdf_data BYTEA",
        "taken_at TIMESTAMPTZ",
        "label_fetched_at TIMESTAMPTZ",
    ],
    "affiliates": [
        "password_hash VARCHAR",
    ],
    "invoices": [
        "customer_street VARCHAR(255)",
        "customer_zip_city VARCHAR(255)",
        "customer_country VARCHAR(2)",
        "customer_vat_id VARCHAR(30)",
        "service_start DATE",
        "service_end DATE",
        "paid_on DATE",
        "payment_method VARCHAR(20)",
        "stripe_invoice_id VARCHAR(255)",
        "cancels_id UUID REFERENCES invoices(id)",
        "pdf BYTEA",
        "email_sent_at TIMESTAMPTZ",
    ],
    "internetmarke_accounts": [
        "print_width_mm INTEGER",
        "print_height_mm INTEGER",
        "print_zoom_percent INTEGER",
        "print_turn BOOLEAN NOT NULL DEFAULT false",
        "print_mode VARCHAR(10) NOT NULL DEFAULT 'manual'",
        "send_stamp_number BOOLEAN NOT NULL DEFAULT true",
        "default_product_code INTEGER",
        "default_intl_product_code INTEGER",
        "own_address BOOLEAN NOT NULL DEFAULT false",
        "wallet_cents INTEGER",
        "wallet_checked_at TIMESTAMPTZ",
        "balance_retry_after TIMESTAMPTZ",
    ],
    "internetmarke_purchases": [
        "replacement_id UUID REFERENCES replacement_shipments(id) ON DELETE SET NULL",
        "awaiting_print_since TIMESTAMPTZ",
        "layout VARCHAR(15)",
        "spare_since TIMESTAMPTZ",
        "previous_order_id UUID REFERENCES orders(id) ON DELETE SET NULL",
        "reassigned_at TIMESTAMPTZ",
    ],
    "print_agents": [
        "agent_version VARCHAR(20)",
    ],
}

# name -> statement
INDEXES = {
    "ix_ebay_accounts_tenant_id": "CREATE INDEX IF NOT EXISTS ix_ebay_accounts_tenant_id ON ebay_accounts (tenant_id)",
    "ix_orders_buyer_username": "CREATE INDEX IF NOT EXISTS ix_orders_buyer_username ON orders (buyer_username)",
    "uq_invoices_stripe_invoice_id": "CREATE UNIQUE INDEX IF NOT EXISTS uq_invoices_stripe_invoice_id ON invoices (stripe_invoice_id)",
    "uq_invoices_cancels_id": "CREATE UNIQUE INDEX IF NOT EXISTS uq_invoices_cancels_id ON invoices (cancels_id)",
}


def _retry(step):
    """Runs one step again if another connection held a lock it needs."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return step()
        except OperationalError as error:
            if getattr(error.orig, "pgcode", None) not in _LOCK_ERRORS or attempt == ATTEMPTS:
                raise
            logger.warning("Database update waits for a lock (attempt %s of %s)", attempt, ATTEMPTS)
            time.sleep(PAUSE_SECONDS)


def _run(*statements: str) -> None:
    """The statements together in one transaction, so half of them never stays behind."""
    def step():
        with engine.begin() as connection:
            connection.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT_SECONDS * 1000:.0f}ms'"))
            for statement in statements:
                logger.info("Database update: %s", statement)
                connection.execute(text(statement))
    _retry(step)


def _create_tables() -> None:
    # A new table with a foreign key also locks the table it points to.
    with engine.begin() as connection:
        connection.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT_SECONDS * 1000:.0f}ms'"))
        Base.metadata.create_all(bind=connection)


def _read_catalog():
    """Existing (table, column) pairs, index names and {constraint: what a delete does}."""
    with engine.begin() as connection:
        columns = {tuple(row) for row in connection.execute(text(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = current_schema()"))}
        indexes = dict(connection.execute(text(
            "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = current_schema()")).tuples().all())
        constraints = dict(connection.execute(text(
            "SELECT conname, confdeltype::text FROM pg_constraint "
            "WHERE connamespace = current_schema()::regnamespace")).tuples().all())
    return columns, indexes, constraints


def apply() -> None:
    _retry(_create_tables)
    columns, indexes, constraints = _read_catalog()

    if "ebay_accounts_tenant_id_key" in constraints:  # one account per tenant was the rule once
        _run("ALTER TABLE ebay_accounts DROP CONSTRAINT IF EXISTS ebay_accounts_tenant_id_key")

    for table, definitions in COLUMNS.items():
        missing = [d for d in definitions if (table, d.split()[0]) not in columns]
        if missing:
            _run(f"ALTER TABLE {table} " + ", ".join(f"ADD COLUMN IF NOT EXISTS {d}" for d in missing))

    # Only when the column is new: everything shipped before the "Verpackt" button existed left long ago.
    if ("orders", "packed_at") not in columns:
        _run("ALTER TABLE orders ADD COLUMN packed_at TIMESTAMPTZ",
             "UPDATE orders SET packed_at = now() WHERE status = 'shipped'")

    for name, statement in INDEXES.items():
        if name not in indexes:
            _run(statement)

    # A replacement piece gets its own stamp for the same order: the one-stamp
    # index must let replacement stamps (replacement_id set) through, and each
    # replacement shipment may hold only one stamp. Older databases carry the
    # index without the replacement exception - replace it once.
    one_per_order = indexes.get("uq_internetmarke_one_per_order", "")
    if "replacement_id" not in one_per_order:
        _run("DROP INDEX IF EXISTS uq_internetmarke_one_per_order",
             "CREATE UNIQUE INDEX uq_internetmarke_one_per_order ON internetmarke_purchases (order_id) "
             "WHERE status IN ('PENDING','UNKNOWN','BOUGHT') AND replacement_id IS NULL")
    if "uq_internetmarke_one_per_replacement" not in indexes:
        _run("CREATE UNIQUE INDEX uq_internetmarke_one_per_replacement "
             "ON internetmarke_purchases (replacement_id) "
             "WHERE status IN ('PENDING','UNKNOWN','BOUGHT') AND replacement_id IS NOT NULL")

    # Older databases delete invoices together with their account; they have to be kept.
    if constraints.get("invoices_tenant_id_fkey") == "c":
        _run("ALTER TABLE invoices DROP CONSTRAINT invoices_tenant_id_fkey, "
             "ADD CONSTRAINT invoices_tenant_id_fkey FOREIGN KEY (tenant_id) "
             "REFERENCES tenants(id) ON DELETE RESTRICT")

    # The packing slip (print_mode INTEGRATED) was removed: nobody gets one printed any more.
    _run("UPDATE tenants SET print_mode = 'DASHBOARD_MANUAL' WHERE print_mode = 'INTEGRATED'")
