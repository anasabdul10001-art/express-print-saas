import uuid

from sqlalchemy import Boolean, Column, Date, String, DateTime, DECIMAL, Integer, CheckConstraint, ForeignKey
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.sql import func

from app.database import Base


class Tenant(Base):
    __tablename__ = "tenants"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_name = Column(String(255), nullable=False)
    country_code = Column(String(2), nullable=False, default="DE")
    status = Column(String(20), nullable=False, default="active")

    plan_id = Column(UUID(as_uuid=True), ForeignKey("plans.id"), nullable=True)
    # Null = no trial deadline (no plan matched at signup, or the plan has
    # no trial_days set). Once past, get_current_user blocks non-superadmin
    # requests until a real subscription exists - see deps.py.
    trial_ends_at = Column(DateTime(timezone=True), nullable=True)

    # Agreed with this customer by the Super Admin (services/customer_deal.py).
    custom_price_monthly = Column(DECIMAL(10, 2), nullable=True)
    plan_overrides = Column(JSONB(none_as_null=True), nullable=True)
    admin_note = Column(String(2000), nullable=True)  # only the Super Admin sees it

    # Set once this tenant has checked out via Stripe at least once (see
    # app/routers/billing.py) - null for a tenant still on trial or paying
    # by a manual method (bank transfer, PayPal, ...).
    stripe_customer_id = Column(String(255), nullable=True)
    stripe_subscription_id = Column(String(255), nullable=True)
    # Mirrors Stripe's own subscription status strings (active, past_due,
    # canceled, unpaid, ...) - set from webhook events, not enforced
    # anywhere yet (same "not wired to real limits" spirit as Plan's own
    # order/printer/user limits).
    subscription_status = Column(String(30), nullable=True)
    # End of the billing period that has been paid for, as reported by Stripe's
    # webhooks. Null without a Stripe subscription.
    current_period_end = Column(DateTime(timezone=True), nullable=True)

    @property
    def has_stripe_subscription(self) -> bool:
        """Only a Stripe subscription can be managed in Stripe's portal (PayPal is paid month by month)."""
        return bool(self.stripe_subscription_id)

    # Controls how shipping labels get printed for this tenant's orders:
    #   INSTANT           - auto-print the moment an order arrives
    #   DASHBOARD_MANUAL   - order sits in a list; user clicks "Print" per order
    #   INTEGRATED          - removed (was: label + packing slip); kept in the
    #                          DB constraint only so old rows stay valid
    print_mode = Column(String(20), nullable=False, default="DASHBOARD_MANUAL")

    # Paper in the seller's label printer; DHL labels are fitted to it (see label_paper_service).
    label_paper = Column(String(10), nullable=False, default="100x150", server_default="100x150")

    # Fallback package size/weight used to create a DHL shipment when an
    # order's product(s) don't have their own weight_kg/length_cm/etc. set
    # (see Product model) - keeps label creation from ever being blocked on
    # missing package data. A small padded-envelope-ish default.
    default_package_weight_kg = Column(DECIMAL(6, 3), nullable=False, default=1.0)
    default_package_length_cm = Column(Integer, nullable=False, default=20)
    default_package_width_cm = Column(Integer, nullable=False, default=15)
    default_package_height_cm = Column(Integer, nullable=False, default=10)

    # Accounting VAT mode: 'kleinunternehmer' (no VAT, par. 19 UStG) or 'regular' (19%).
    vat_mode = Column(String(20), nullable=False, default="kleinunternehmer", server_default="kleinunternehmer")

    # How the Portokasse journal is shown and exported: 'gewerbe' (Portokosten for the EÜR,
    # top-ups kept apart as money transfer) or 'privat' (plain balance and spending overview).
    porto_report_mode = Column(String(20), nullable=False, default="gewerbe", server_default="gewerbe")

    # After how many months buyer names and addresses are removed from finished orders.
    buyer_data_retention_months = Column(Integer, nullable=False, default=36, server_default="36")

    # Recipient on the subscription invoices: full name and address.
    billing_name = Column(String(255), nullable=True)
    billing_street = Column(String(255), nullable=True)
    billing_zip = Column(String(20), nullable=True)
    billing_city = Column(String(100), nullable=True)
    billing_country = Column(String(2), nullable=True)
    billing_vat_id = Column(String(30), nullable=True)
    # Set once the welcome email for the first paid subscription has gone out.
    welcome_email_sent_at = Column(DateTime(timezone=True), nullable=True)

    # Positive feedback left automatically for eBay buyers once their order shipped (feedback_service.py).
    auto_feedback_enabled = Column(Boolean, nullable=False, default=False, server_default="false")
    auto_feedback_text = Column(String(80), nullable=True)
    # Public replies to positive feedback from buyers (feedback_reply_service.py); one text per line.
    auto_feedback_reply_enabled = Column(Boolean, nullable=False, default=False, server_default="false")
    auto_feedback_reply_text = Column(String(2000), nullable=True)
    # Automatic acknowledgement of new buyer messages on eBay (auto_ack_service.py). Only messages
    # received after auto_ack_since (the moment it was switched on) are answered.
    auto_ack_enabled = Column(Boolean, nullable=False, default=False, server_default="false")
    auto_ack_text = Column(String(1000), nullable=True)
    auto_ack_since = Column(DateTime(timezone=True), nullable=True)
    # eBay messages: translate an opened conversation and draft the answer without a click (ai_reply_service.assist).
    ai_chat_enabled = Column(Boolean, nullable=False, default=False, server_default="false")
    # The seller's own fixed messages about returns (return_message_service.py); null = the default texts.
    return_messages = Column(JSONB(none_as_null=True), nullable=True)
    # What labels cost that are not bought through eBay or NettoDesk (see label_price_service).
    label_prices = Column(JSONB(none_as_null=True), nullable=True)
    # The morning e-mail with the open alerts (alert_email_service.py); sent_on = the last day it went out.
    alert_email_enabled = Column(Boolean, nullable=False, default=True, server_default="true")
    alert_email_sent_on = Column(Date, nullable=True)
    # When the seller was last pushed about the current automatic-printing
    # problem (print_problems_service.py); null = no open problem told yet.
    print_problem_notified_at = Column(DateTime(timezone=True), nullable=True)

    # One stock for all sales channels, NettoDesk's number counts (services/channel_stock_service.py)
    stock_sync_enabled = Column(Boolean, nullable=False, default=False, server_default="false")
    stock_sync_at = Column(DateTime(timezone=True), nullable=True)
    stock_sync_error = Column(String(500), nullable=True)

    # Automatic buyer invoice by e-mail (auto_invoice_service.py). Only orders that
    # arrive after auto_invoice_since are invoiced automatically.
    auto_invoice_enabled = Column(Boolean, nullable=False, default=False, server_default="false")
    auto_invoice_since = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "print_mode IN ('INSTANT','DASHBOARD_MANUAL','INTEGRATED')",
            name="ck_tenants_print_mode",
        ),
    )

