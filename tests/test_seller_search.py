from datetime import datetime, timezone
from unittest.mock import patch

from app.services import ebay_browse_service as svc


class _Resp:
    status_code = 200

    def __init__(self, data):
        self._d = data

    def json(self):
        return self._d


def test_seller_and_date_filters_are_sent_and_old_items_dropped():
    calls = []

    def fake_get(url, headers=None, params=None, timeout=None, verify=None):
        if "item_summary/search" in url:
            calls.append(dict(params))
            return _Resp({"itemSummaries": [
                {"itemId": "2", "title": "old", "itemCreationDate": "2026-01-01T10:00:00.000Z", "seller": {"username": "abc"}},
                {"itemId": "1", "title": "new", "itemCreationDate": "2026-12-05T10:00:00.000Z", "seller": {"username": "abc"}},
            ]})
        return _Resp({"estimatedAvailabilities": [{"estimatedSoldQuantity": 7}]})

    after = datetime(2026, 12, 1, tzinfo=timezone.utc)
    with patch.object(svc, "_get_app_token", return_value="t"), patch.object(svc.httpx, "get", fake_get):
        out = svc.search_active_listings("", 10, seller="abc", created_after=after)

    main = [c for c in calls if "sort" not in c]
    assert len(main) == 1
    assert "sellers:{abc}" in main[0]["filter"] and "itemStartDate" not in main[0]["filter"]
    assert main[0]["limit"] == svc.DATE_WINDOW
    # One extra newest-first pass; its listings are merged without duplicates.
    assert [c.get("sort") for c in calls if "sort" in c] == ["newlyListed"]
    assert [i["title"] for i in out] == ["new"]
    assert out[0]["estimated_sold_quantity"] == 7
    assert out[0]["item_creation_date"].startswith("2026-12-05")


def _page(offset, n, created="2025-01-01T10:00:00.000Z"):
    return [
        {"itemId": f"{offset + k}", "title": f"t{offset + k}", "itemCreationDate": created, "seller": {"username": "big"}}
        for k in range(n)
    ]


def test_date_filter_reads_more_windows_for_a_big_seller():
    """Recent listings beyond the first 200 must not be lost (results vanished)."""
    calls = []

    def fake_get(url, headers=None, params=None, timeout=None, verify=None):
        if "item_summary/search" not in url:
            return _Resp({})
        calls.append(dict(params))
        if params.get("sort"):
            return _Resp({"itemSummaries": []})
        off = params.get("offset", 0)
        if off == 400:
            items = _page(off, 150) + [{"itemId": "recent", "title": "recent", "itemCreationDate": "2026-12-08T10:00:00.000Z", "seller": {"username": "big"}}]
            return _Resp({"itemSummaries": items})
        if off >= 600:
            return _Resp({"itemSummaries": []})
        return _Resp({"itemSummaries": _page(off, 200)})

    stats = {}
    after = datetime(2026, 12, 1, tzinfo=timezone.utc)
    with patch.object(svc, "_get_app_token", return_value="t"), patch.object(svc.httpx, "get", fake_get):
        out = svc.search_active_listings("", 50, seller="big", created_after=after, stats=stats)

    assert [i["title"] for i in out] == ["recent"]
    assert sorted(c.get("offset", 0) for c in calls if not c.get("sort")) == [0, 200, 400, 600, 800]
    # Third window was short: nothing more to page.
    assert stats == {"raw_count": 551, "window": 600}


def test_newest_pass_adds_listings_and_never_breaks_the_search():
    def fake_get(url, headers=None, params=None, timeout=None, verify=None):
        if "item_summary/search" not in url:
            return _Resp({})
        if params.get("sort"):
            return _Resp({"itemSummaries": [
                {"itemId": "n", "title": "newest", "itemCreationDate": "2026-12-08T10:00:00.000Z", "seller": {"username": "big"}},
                {"itemId": "1", "title": "dup", "itemCreationDate": "2026-12-07T10:00:00.000Z", "seller": {"username": "big"}},
            ]})
        return _Resp({"itemSummaries": [
            {"itemId": "1", "title": "dup", "itemCreationDate": "2026-12-07T10:00:00.000Z", "seller": {"username": "big"}},
        ]})

    after = datetime(2026, 12, 1, tzinfo=timezone.utc)
    with patch.object(svc, "_get_app_token", return_value="t"), patch.object(svc.httpx, "get", fake_get):
        out = svc.search_active_listings("", 50, seller="big", created_after=after)
    assert [i["title"] for i in out] == ["newest", "dup"]

    class _Bad(_Resp):
        status_code = 400
        text = "bad sort"

    def failing_sort(url, headers=None, params=None, timeout=None, verify=None):
        if params and params.get("sort"):
            return _Bad({})
        return fake_get(url, headers, params, timeout)

    with patch.object(svc, "_get_app_token", return_value="t"), patch.object(svc.httpx, "get", failing_sort):
        out = svc.search_active_listings("", 50, seller="big", created_after=after)
    assert [i["title"] for i in out] == ["dup"]


def test_seller_only_search_uses_keyword_list_not_wildcard():
    seen = {}

    def fake_get(url, headers=None, params=None, timeout=None, verify=None):
        seen.update(params or {})
        return _Resp({"itemSummaries": []})

    with patch.object(svc, "_get_app_token", return_value="t"), patch.object(svc.httpx, "get", fake_get):
        svc.search_active_listings("", 10, seller="abc")
    assert seen["q"] != "*" and seen["q"].startswith("(")


def test_offset_is_passed_to_ebay():
    seen = {}

    def fake_get(url, headers=None, params=None, timeout=None, verify=None):
        seen.update(params or {})
        return _Resp({"itemSummaries": []})

    with patch.object(svc, "_get_app_token", return_value="t"), patch.object(svc.httpx, "get", fake_get):
        svc.search_active_listings("", 50, seller="abc", offset=50)
    assert seen["offset"] == 50


def test_enrich_all_fetches_sales_for_every_result():
    calls = []

    def fake_get(url, headers=None, params=None, timeout=None, verify=None):
        if "item_summary/search" in url:
            return _Resp({"itemSummaries": [{"itemId": str(i), "title": "t", "seller": {}} for i in range(30)]})
        calls.append(url)
        return _Resp({"estimatedAvailabilities": [{"estimatedSoldQuantity": 1}]})

    with patch.object(svc, "_get_app_token", return_value="t"), patch.object(svc.httpx, "get", fake_get):
        svc.search_active_listings("x", 50)
        default_calls = len(calls)
        calls.clear()
        svc.search_active_listings("x", 50, enrich_all=True)
    assert default_calls == 15 and len(calls) == 30


def test_other_sellers_are_dropped_when_ebay_ignores_the_filter():
    def fake_get(url, headers=None, params=None, timeout=None, verify=None):
        if "item_summary/search" in url:
            return _Resp({"itemSummaries": [
                {"itemId": "1", "title": "a", "seller": {"username": "Rebuy"}},
                {"itemId": "2", "title": "b", "seller": {"username": "buildmebricks"}},
            ]})
        return _Resp({})

    stats = {}
    with patch.object(svc, "_get_app_token", return_value="t"), patch.object(svc.httpx, "get", fake_get):
        out = svc.search_active_listings("", 50, seller="rebuy", stats=stats)
    assert [i["title"] for i in out] == ["a"]
    assert stats == {"raw_count": 2, "window": 50}
