"""
Market research: searches eBay's public active listings via the Browse API.

Deliberately NOT the Marketplace Insights API (the one Terapeak itself uses)
- that one is Limited Release and has been closed to new applicants since
around 2020 (see the "Marketplace Insights API access" thread on the eBay
developer forum). The Browse API is free and open to every registered
developer, but only covers *active* listings, not a true historical
sold-items index. `estimatedAvailabilities.estimatedSoldQuantity` on each
item is the closest free proxy for "how well is this selling" - it's an
eBay-computed estimate, not an exact count.

Uses the OAuth 2.0 "client credentials" grant - an application-level token
that identifies our app, not any particular tenant's connected eBay
account. This means market research works for every tenant without any of
them needing to connect eBay first, which is the right behavior since this
data isn't seller-specific.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import httpx

from app.config import settings

# getItem (per-item detail lookup, needed for estimatedAvailabilities - see
# ENRICH_LIMIT note below) is a second network round-trip per item. Capped
# to keep search latency reasonable and avoid burning through the app's
# daily Browse API call quota on a single search.
ENRICH_LIMIT = 15

# Listings read per call when filtering by listing date (Browse API maximum).
DATE_WINDOW = 200
# With a date filter, up to this many windows are read at once (5 x 200 = 1000
# listings), so a seller's recent listings are not lost among older ones.
DATE_PAGES = 5
# Browse API: offset + limit must stay within 10,000.
MAX_BROWSE_OFFSET = 10000

SELLER_ONLY_QUERY = "(für,mit,und,set,usb,kabel,the,for,with,and,neu,new,pro,stück,x,1,2,3)"

EBAY_TOKEN_URLS = {
    "SANDBOX": "https://api.sandbox.ebay.com/identity/v1/oauth2/token",
    "PRODUCTION": "https://api.ebay.com/identity/v1/oauth2/token",
}
EBAY_BROWSE_BASE = {
    "SANDBOX": "https://api.sandbox.ebay.com",
    "PRODUCTION": "https://api.ebay.com",
}

# Read-only public browse/search scope - deliberately not the same scopes
# used for the per-tenant seller OAuth flow (sell.fulfillment/sell.inventory).
BROWSE_SCOPE = "https://api.ebay.com/oauth/api_scope"

# Cached in-process; a client-credentials token is app-wide, not per-tenant,
# so one cached token safely serves every tenant's requests.
_cached_token: str | None = None
_cached_token_expires_at: datetime | None = None


# One set of TLS settings for every read. Without it httpx loads all root
# certificates again for each request, and one search makes about 16: some 25
# searches at the same time filled the server's 512 MB (16.12.2026).
_tls = httpx.create_ssl_context()


def ebay_get(url: str, headers: dict, params: dict, timeout: float) -> httpx.Response:
    return httpx.get(url, headers=headers, params=params, timeout=timeout, verify=_tls)


def _get_app_token() -> str:
    global _cached_token, _cached_token_expires_at

    now = datetime.now(timezone.utc)
    if _cached_token and _cached_token_expires_at and _cached_token_expires_at > now + timedelta(minutes=2):
        return _cached_token

    import base64
    raw = f"{settings.ebay_client_id}:{settings.ebay_client_secret}".encode()
    resp = httpx.post(
        EBAY_TOKEN_URLS[settings.ebay_environment],
        headers={
            "Authorization": f"Basic {base64.b64encode(raw).decode()}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={"grant_type": "client_credentials", "scope": BROWSE_SCOPE},
        timeout=15.0,
    )
    if resp.status_code != 200:
        raise ValueError(f"ebay_app_token_failed: {resp.text}")

    payload = resp.json()
    _cached_token = payload["access_token"]
    _cached_token_expires_at = now + timedelta(seconds=payload["expires_in"])
    return _cached_token


def _fetch_availability(item_id: str, token: str, marketplace: str, base_url: str) -> dict:
    """
    estimatedAvailabilities isn't included in the lightweight search
    response - it only comes back from a per-item getItem call. Returns an
    empty dict (never raises) on any failure, since one bad item must never
    break the rest of the search results.
    """
    try:
        resp = ebay_get(
            f"{base_url}/buy/browse/v1/item/{item_id}",
            headers={
                "Authorization": f"Bearer {token}",
                "X-EBAY-C-MARKETPLACE-ID": marketplace,
            },
            params={"fieldgroups": "COMPACT"},
            timeout=10.0,
        )
        if resp.status_code != 200:
            return {}
        availabilities = resp.json().get("estimatedAvailabilities") or []
        return availabilities[0] if availabilities else {}
    except httpx.HTTPError:
        return {}


def _parse_created(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def fetch_variation_image(legacy_item_id: str, legacy_variation_id: str, marketplace: str = "EBAY_DE") -> str | None:
    """
    Photo of one specific variation (e.g. the colour that was ordered) via
    getItemByLegacyId. Returns None (never raises) on any failure - a missing
    photo must never block an order import.
    """
    try:
        token = _get_app_token()
        base_url = EBAY_BROWSE_BASE[settings.ebay_environment]
        resp = ebay_get(
            f"{base_url}/buy/browse/v1/item/get_item_by_legacy_id",
            headers={"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": marketplace},
            params={"legacy_item_id": legacy_item_id, "legacy_variation_id": legacy_variation_id},
            timeout=10.0,
        )
        if resp.status_code != 200:
            return None
        return (resp.json().get("image") or {}).get("imageUrl")
    except (httpx.HTTPError, ValueError, KeyError):
        return None


def search_active_listings(
    query: str,
    limit: int = 30,
    marketplace: str = "EBAY_DE",
    seller: str | None = None,
    created_after: datetime | None = None,
    offset: int = 0,
    enrich_all: bool = False,
    stats: dict | None = None,
) -> list[dict]:
    """
    Returns a list of plain dicts (already picked down to the fields the
    frontend needs) for active listings matching `query`. Raises ValueError
    on any upstream failure - the router turns that into an HTTP error.
    """
    token = _get_app_token()
    base_url = EBAY_BROWSE_BASE[settings.ebay_environment]

    # Browse API needs a keyword. "*" is rejected for big sellers ("response too
    # large"), so a seller-only search uses an OR list of very common words.
    # With a date filter we read a wider window (200, the API maximum) and keep
    # only listings whose creation date is new enough. eBay's own itemStartDate
    # filter does not match itemCreationDate (tested live 06.12.2026: a listing
    # created 24.02.2026 was missing from "last 365 days"), so it is not used.
    params = {"q": query or SELLER_ONLY_QUERY, "limit": DATE_WINDOW if created_after else min(limit, 50)}
    filters = []
    if seller:
        # Browse API: only active listings of exactly this seller username.
        filters.append(f"sellers:{{{seller}}}")
    if filters:
        params["filter"] = ",".join(filters)
    # No eBay-side sort on the main pages: "newlyListed" changes which listings
    # match (tested live 06.12.2026: "Gentronix" 8 results without it, 0 with
    # it). The page sorts. It is only used as an extra pass, see below.

    def fetch_page(page_offset: int, sort: str | None = None) -> list[dict]:
        page_params = dict(params)
        if page_offset:
            page_params["offset"] = page_offset
        if sort:
            page_params["sort"] = sort
        resp = ebay_get(
            f"{base_url}/buy/browse/v1/item_summary/search",
            headers={
                "Authorization": f"Bearer {token}",
                "X-EBAY-C-MARKETPLACE-ID": marketplace,
            },
            params=page_params,
            timeout=20.0,
        )
        if resp.status_code != 200:
            raise ValueError(f"ebay_browse_search_failed: {resp.text}")
        return resp.json().get("itemSummaries", []) or []

    def fetch_newest() -> list[dict]:
        # Extra pass, newest first. Never breaks the search: on any error the
        # normal pages alone are used.
        try:
            return fetch_page(0, sort="newlyListed")
        except (ValueError, httpx.HTTPError):
            return []

    newest: list[dict] = []
    if not created_after:
        items = fetch_page(offset)
        window = params["limit"]
    else:
        # A date filter needs the newest listings, but eBay returns listings in
        # relevance order, so one window of 200 can miss all recent ones of a
        # seller with many listings (date changed -> results vanished). Read up
        # to DATE_PAGES windows plus one newest-first pass, then filter by date.
        with ThreadPoolExecutor(max_workers=2) as pool:
            newest_future = pool.submit(fetch_newest) if offset == 0 else None
            items = fetch_page(offset)
            window = DATE_WINDOW
            if len(items) >= DATE_WINDOW:
                more_offsets = [
                    offset + DATE_WINDOW * n for n in range(1, DATE_PAGES)
                    if offset + DATE_WINDOW * (n + 1) <= MAX_BROWSE_OFFSET
                ]
                with ThreadPoolExecutor(max_workers=max(len(more_offsets), 1)) as pages_pool:
                    pages = list(pages_pool.map(fetch_page, more_offsets))
                for page_items in pages:
                    window += DATE_WINDOW
                    items.extend(page_items)
                    if len(page_items) < DATE_WINDOW:
                        break
            if newest_future is not None:
                newest = newest_future.result()

    if stats is not None:
        # How many listings eBay returned before our own filters, and how many
        # were asked for: the page uses this to page on ("Mehr laden").
        stats["raw_count"] = len(items)
        stats["window"] = window

    if newest:
        seen_ids = {i.get("itemId") for i in items}
        items = items + [i for i in newest if i.get("itemId") not in seen_ids]
    if seller:
        # eBay silently ignores the sellers filter when the name is not an
        # exact username (tested live 06.12.2026: "rebuy" returned 46 other
        # sellers). Keep only listings of exactly this seller.
        wanted = seller.strip().lower()
        items = [i for i in items if (i.get("seller") or {}).get("username", "").lower() == wanted]
    if created_after:
        cutoff = created_after.astimezone(timezone.utc)
        items = [
            i for i in items
            if (_parse_created(i.get("itemCreationDate")) or cutoff) >= cutoff
        ]
        # Newest first, so the sales numbers (first ENRICH_LIMIT) go to them.
        items.sort(key=lambda i: i.get("itemCreationDate") or "", reverse=True)

    # Fetch estimated availability/sold quantity for the first ENRICH_LIMIT
    # items in parallel, so total latency stays close to one round-trip
    # instead of one-per-item.
    availabilities: dict[str, dict] = {}
    to_enrich = [item["itemId"] for item in items[: (50 if enrich_all else ENRICH_LIMIT)] if item.get("itemId")]
    if to_enrich:
        with ThreadPoolExecutor(max_workers=min(len(to_enrich), 10)) as pool:
            futures = {
                pool.submit(_fetch_availability, item_id, token, marketplace, base_url): item_id
                for item_id in to_enrich
            }
            for future in as_completed(futures):
                availabilities[futures[future]] = future.result()

    results = []
    for item in items:
        availability = availabilities.get(item.get("itemId"), {})
        price = item.get("price", {})
        seller_info = item.get("seller", {})
        image = item.get("image", {})

        results.append({
            "title": item.get("title"),
            "price": price.get("value"),
            "currency": price.get("currency"),
            "condition": item.get("condition"),
            "image_url": image.get("imageUrl"),
            "item_web_url": item.get("itemWebUrl"),
            "item_creation_date": item.get("itemCreationDate"),
            "seller_username": seller_info.get("username"),
            "seller_feedback_percentage": seller_info.get("feedbackPercentage"),
            "seller_feedback_score": seller_info.get("feedbackScore"),
            "estimated_available_quantity": availability.get("estimatedAvailableQuantity"),
            "estimated_sold_quantity": availability.get("estimatedSoldQuantity"),
        })
    return results
