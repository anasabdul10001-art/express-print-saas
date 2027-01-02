import logging

from fastapi import FastAPI
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from app.config import settings
from app.core.errors import validation_error_handler
from app.core.memory import return_large_blocks
from app.core.rate_limit import limiter
from app.core.sentry import init_sentry
from app import schema_updates
from app.database import SessionLocal
from app.services import operator_service, pricing_plans, public_pages, site_page_fixes
from app import models  # noqa: F401 - import registers all models with Base, needed for schema_updates below
from app.routers import account_data, accounting, admin, admin_customers, affiliate_portal, alerts, amazon, amazon_listing, auth, billing, dhl, ebay, ebay_auto_ack, ebay_best_offers, ebay_chat, ebay_create_listing, ebay_feedback, email_print, ebay_offers, ebay_returns, eks, euer, expenses, internetmarke, item_watch, market_research, orders, seller_watch, plans, porto_journal, pricing, print_agents, print_jobs, products, purchases, push, push_device, pwa_icons, sales_invoices, shopify, stock_sync, tenants, uploads, ustva

# Before the app is created: a no-op until settings.sentry_dsn is set (see
# app/core/sentry.py) - safe to always call.
init_sentry()
return_large_blocks()

app = FastAPI(title="eBay Seller SaaS API", version="0.1.0")

# Creates missing tables and columns (a new column on an existing table: see COLUMNS there).
schema_updates.apply()

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)

# Restricted to known frontend origins rather than "*". The frontend pages
# call the API at the onrender origin (see API_URL in the login pages), so
# serving them from the nettodesk.de custom domain is cross-origin and the
# browser blocks the responses unless that origin is listed here - that is
# what broke sign-in from nettodesk.de while the onrender URL kept working.
# No cookies are used for auth (JWT goes in the
# Authorization header - see app/core/deps.py), so allow_credentials stays
# False; there's nothing it would protect anyway.
ALLOWED_ORIGINS = [
    settings.frontend_url,
    "https://nettodesk.de",
    "https://www.nettodesk.de",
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
    pricing_plans.apply(_session)
    _missing = operator_service.missing(operator_service.details(_session))
if _missing:
    logging.getLogger("uvicorn.error").warning(
        "LEGAL IDENTITY INCOMPLETE - do not take customers yet. Missing: %s", ", ".join(_missing))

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
app.include_router(email_print.router)
app.include_router(ebay.router)
app.include_router(ebay_offers.router)
app.include_router(ebay_best_offers.router)
app.include_router(ebay_feedback.router)
app.include_router(ebay_auto_ack.router)
app.include_router(ebay_chat.router)
app.include_router(ebay_create_listing.router)
app.include_router(ebay_returns.router)
app.include_router(shopify.router)
app.include_router(amazon.router)
app.include_router(amazon_listing.router)
app.include_router(stock_sync.router)
app.include_router(uploads.router)
app.include_router(expenses.router)
app.include_router(seller_watch.router)
app.include_router(item_watch.router)
app.include_router(market_research.router)
app.include_router(admin.router)
app.include_router(admin_customers.router)
app.include_router(plans.router)
app.include_router(dhl.router)
app.include_router(internetmarke.router)
app.include_router(porto_journal.router)
app.include_router(affiliate_portal.router)
app.include_router(billing.router)
app.include_router(push.router)
app.include_router(push_device.router)
app.include_router(pwa_icons.router)


@app.get("/health")
def health_check():
    """Used by Render to confirm the service is alive. No DB call on purpose -
    keep this fast and dependency-free so it can't false-negative from a
    slow database, only from the app process itself being down."""
    return {"status": "ok"}


# Serves the frontend (index.html, login.html, app/dashboard.html, app/ebay.html)
# from the same service, at the same domain, so the API and the UI share one
# Render deployment. Mounted last so it never shadows the API routes above.
class _FrontendFiles(StaticFiles):
    """Makes browsers re-check pages and scripts on every visit (a cheap 304 when unchanged).

    Without it a browser may keep an old translations.js after a release while it loads the
    new HTML, and new texts then show as their raw keys.

    The public pages are completed first: footer, operator, stored texts (services/public_pages.py).
    """

    async def get_response(self, path, scope):
        page = "index.html" if path == "." else path
        if scope["method"] in ("GET", "HEAD") and public_pages.is_public_page(page):
            seen = dict(scope["headers"]).get(b"if-none-match", b"").decode("latin-1")
            response = await run_in_threadpool(public_pages.response, page, seen)
        else:
            response = await super().get_response(path, scope)
        response.headers.setdefault("Cache-Control", "no-cache")
        if page == ".well-known/apple-app-site-association":
            # No file extension, so StaticFiles guesses octet-stream;
            # iOS Universal Links require application/json.
            response.headers["Content-Type"] = "application/json"
        return response


app.mount("/", _FrontendFiles(directory="frontend", html=True), name="frontend")

from app.services import auto_sync, background_jobs, channel_stock_service, retention_service, seller_watch_service  # noqa: E402

auto_sync.start()
background_jobs.start()
channel_stock_service.start()
retention_service.start()
seller_watch_service.start()
