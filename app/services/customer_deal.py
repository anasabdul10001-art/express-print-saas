"""
What the Super Admin agreed with one customer (app/routers/admin_customers.py):

- Tenant.custom_price_monthly: this customer's own monthly price for their current plan. 0 = free,
  null = the plan's normal price. Every payment path asks price_for(), so Stripe, PayPal and the
  manual invoice charge the same amount.
- Tenant.trial_ends_at: until when the account may be used without paying (null = no end). The same
  date a free trial uses, so the existing check in core/deps.py ends the access.
- Tenant.plan_overrides: service limits that differ from the plan, e.g. {"order_limit": 500}. A key that
  is missing follows the plan; null means unlimited.

The agreement belongs to the plan it was made for: when the customer pays for or picks another plan,
start_plan() drops it and that plan's normal price and limits apply.
"""

from decimal import Decimal

from app.core.deps import trial_expired
from app.models.plan import Plan
from app.models.tenant import Tenant

NUMBER_KEYS = ("order_limit", "seller_watch_limit", "item_watch_limit", "tracked_search_limit")
# Without a number these two follow the general maximum, so "unlimited" does not exist for them.
ALWAYS_NUMBER = ("seller_watch_limit", "item_watch_limit")
RUNNING_STRIPE = ("active", "trialing", "past_due", "unpaid", "incomplete")


def special_price(tenant: Tenant, plan: Plan | None) -> Decimal | None:
    """The customer's own price for this plan, or None if the normal price applies."""
    if plan is None or tenant.custom_price_monthly is None or tenant.plan_id != plan.id:
        return None
    if tenant.custom_price_monthly == 0 and trial_expired(tenant):
        return None  # the free time is over: from here on the plan costs its normal price
    return tenant.custom_price_monthly


def price_for(tenant: Tenant, plan: Plan | None) -> Decimal | None:
    special = special_price(tenant, plan)
    return special if special is not None else (plan.price_monthly if plan else None)


def start_plan(tenant: Tenant, plan_id) -> None:
    """The customer paid for, or picked, this plan."""
    if tenant.plan_id != plan_id:
        tenant.plan_id = plan_id
        tenant.custom_price_monthly = None
        tenant.plan_overrides = None
    elif tenant.custom_price_monthly == 0:
        tenant.custom_price_monthly = None  # free time used up and now paid for


def limit(tenant: Tenant | None, plan: Plan | None, key: str):
    """One service limit: the customer's own value if there is one, else the plan's."""
    own = (tenant.plan_overrides or {}) if tenant else {}
    if key in own:
        return own[key]
    return getattr(plan, key) if plan else None


def stripe_running(tenant: Tenant) -> bool:
    return tenant.has_stripe_subscription and tenant.subscription_status in RUNNING_STRIPE
