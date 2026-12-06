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
    seen = {}

    def fake_get(url, headers=None, params=None, timeout=None):
        if "item_summary/search" in url:
            seen.update(params)
            return _Resp({"itemSummaries": [
                {"itemId": "1", "title": "new", "itemCreationDate": "2026-12-05T10:00:00.000Z", "seller": {"username": "abc"}},
                {"itemId": "2", "title": "old", "itemCreationDate": "2026-01-01T10:00:00.000Z", "seller": {"username": "abc"}},
            ]})
        return _Resp({"estimatedAvailabilities": [{"estimatedSoldQuantity": 7}]})

    after = datetime(2026, 12, 1, tzinfo=timezone.utc)
    with patch.object(svc, "_get_app_token", return_value="t"), patch.object(svc.httpx, "get", fake_get):
        out = svc.search_active_listings("", 10, seller="abc", created_after=after)

    assert "sellers:{abc}" in seen["filter"] and "itemStartDate" not in seen["filter"]
    assert seen["limit"] == svc.DATE_WINDOW
    assert "sort" not in seen
    assert [i["title"] for i in out] == ["new"]
    assert out[0]["estimated_sold_quantity"] == 7
    assert out[0]["item_creation_date"].startswith("2026-12-05")


def test_seller_only_search_uses_keyword_list_not_wildcard():
    seen = {}

    def fake_get(url, headers=None, params=None, timeout=None):
        seen.update(params or {})
        return _Resp({"itemSummaries": []})

    with patch.object(svc, "_get_app_token", return_value="t"), patch.object(svc.httpx, "get", fake_get):
        svc.search_active_listings("", 10, seller="abc")
    assert seen["q"] != "*" and seen["q"].startswith("(")


def test_offset_is_passed_to_ebay():
    seen = {}

    def fake_get(url, headers=None, params=None, timeout=None):
        seen.update(params or {})
        return _Resp({"itemSummaries": []})

    with patch.object(svc, "_get_app_token", return_value="t"), patch.object(svc.httpx, "get", fake_get):
        svc.search_active_listings("", 50, seller="abc", offset=50)
    assert seen["offset"] == 50


def test_enrich_all_fetches_sales_for_every_result():
    calls = []

    def fake_get(url, headers=None, params=None, timeout=None):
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
    def fake_get(url, headers=None, params=None, timeout=None):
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
