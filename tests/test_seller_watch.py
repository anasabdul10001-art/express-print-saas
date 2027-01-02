import json
import threading
import time
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

from app.database import SessionLocal
from app.models.seller_watch import SellerDay, SellerListing, SellerListingDay, WatchedSeller
from app.services import seller_watch_service as svc


class _Resp:
    def __init__(self, data, status_code=200):
        self._d = data
        self.status_code = status_code
        self.text = str(data)

    def json(self, **kwargs):
        return json.loads(json.dumps(self._d), **kwargs)


def _summary(item_id, title, price="9.99", seller="shop1", created="2025-01-01T10:00:00.000Z", group=False):
    s = {
        "itemId": item_id, "legacyItemId": item_id.split("|")[1], "title": title,
        "price": {"value": price, "currency": "EUR"}, "image": {"imageUrl": f"https://img/{title}"},
        "itemWebUrl": f"https://ebay.de/itm/{title}", "seller": {"username": seller}, "itemCreationDate": created,
    }
    if group:
        s["itemGroupType"] = "SELLER_DEFINED_VARIATIONS"
    return s


def _av(sold, avail=10):
    return {"estimatedAvailabilities": [{"estimatedSoldQuantity": sold, "estimatedAvailableQuantity": avail}]}


class FakeEbay:
    """Answers the Browse API calls the seller watch makes."""

    def __init__(self, listings, sold, groups=None, categories=("111",), category_only=()):
        self.listings = listings  # summaries found by the keyword pass
        self.category_only = list(category_only)  # found only through the category pass
        self.sold = sold  # itemId -> sold total
        self.groups = groups or {}  # legacy id -> list of variation sold numbers
        self.categories = categories
        self.calls = []

    def get(self, url, headers=None, params=None, timeout=None, verify=None):
        self.calls.append((url, dict(params or {})))
        if "item_summary/search" in url:
            if params.get("category_ids"):
                return _Resp({"itemSummaries": self.listings + self.category_only, "total": 2})
            data = {"itemSummaries": self.listings, "total": len(self.listings)}
            if params.get("fieldgroups"):
                data["refinement"] = {"categoryDistributions": [{"categoryId": c} for c in self.categories]}
            return _Resp(data)
        if url.endswith("/item/"):
            ids = params["item_ids"].split(",")
            return _Resp({"items": [{"itemId": i, **_av(self.sold[i])} for i in ids if i in self.sold]})
        if "get_items_by_item_group" in url:
            values = self.groups[params["item_group_id"]]
            return _Resp({"items": [{"itemId": f"v1|x|{n}", **_av(v, 1)} for n, v in enumerate(values)]})
        item_id = url.rsplit("/", 1)[1]
        if item_id in self.sold:
            return _Resp(_av(self.sold[item_id]))
        return _Resp({}, 404)


def _patched(fake):
    return (
        patch.object(svc.browse, "_get_app_token", return_value="t"),
        patch.object(svc.httpx, "get", fake.get),
    )


def _run(fake, day, now=None):
    p1, p2 = _patched(fake)
    with p1, p2, SessionLocal() as db:
        return svc.take_snapshot(db, "Shop1", day, now)


def test_label_day_is_the_day_that_just_ended():
    assert svc.label_day(datetime(2026, 12, 10, 0, 5, tzinfo=svc.BERLIN)) == date(2026, 12, 9)
    assert svc.label_day(datetime(2026, 12, 10, 15, 0, tzinfo=svc.BERLIN)) == date(2026, 12, 9)


def test_listings_from_keyword_and_category_passes_other_sellers_dropped():
    fake = FakeEbay(
        [_summary("v1|1|0", "a"), _summary("v1|9|0", "other", seller="someone")],
        {}, category_only=[_summary("v1|2|0", "no common word")],
    )
    p1, p2 = _patched(fake)
    with p1, p2:
        found = svc.fetch_seller_listings("Shop1")
    assert set(found) == {"v1|1|0", "v1|2|0"}
    search_calls = [p for u, p in fake.calls if "item_summary/search" in u]
    assert search_calls[0]["filter"] == "sellers:{shop1}" and search_calls[0]["fieldgroups"]
    assert search_calls[1]["category_ids"] == "111" and "q" not in search_calls[1]


def test_sold_numbers_batch_single_and_variations():
    summaries = {
        "v1|1|0": _summary("v1|1|0", "a"),
        "v1|2|0": _summary("v1|2|0", "b"),
        "v1|3|0": _summary("v1|3|0", "group", group=True),
    }
    fake = FakeEbay([], {"v1|1|0": 5, "v1|2|0": 7}, groups={"3": [2, 4]})
    p1, p2 = _patched(fake)
    with p1, p2:
        out = svc.fetch_sold_numbers(summaries)
    assert out["v1|1|0"][0] == 5 and out["v1|2|0"][0] == 7
    assert out["v1|3|0"] == (6, 2)  # variations added up
    assert sum(1 for u, _ in fake.calls if u.endswith("/item/")) == 1  # one batch for both plain listings


def test_combine_variations_same_number_counts_once():
    assert svc.combine_variations([(12, 1), (12, 3)]) == (12, 4)
    assert svc.combine_variations([(1, 1), (5, 1), (None, None)]) == (6, 2)
    assert svc.combine_variations([(None, None)]) == (None, None)


def test_baseline_then_daily_difference():
    d1, d2 = date(2026, 12, 9), date(2026, 12, 10)
    t1 = datetime(2026, 12, 10, 0, 5, tzinfo=svc.BERLIN)
    fake = FakeEbay(
        [_summary("v1|1|0", "a", price="10.00"), _summary("v1|2|0", "b"), _summary("v1|3|0", "c")],
        {"v1|1|0": 100, "v1|2|0": 50, "v1|3|0": 8},
    )
    first = _run(fake, d1, t1)
    assert first["status"] == "baseline" and first["sold"] is None

    # Next night: a sold 3 more, b dropped by 2 (estimate went down -> 0),
    # c ended, d is a brand-new listing (sold 2), e is old but seen for the first time.
    fake.listings = [
        _summary("v1|1|0", "a", price="10.00"), _summary("v1|2|0", "b"),
        _summary("v1|4|0", "d", price="5.00", created="2026-12-10T12:00:00.000Z"),
        _summary("v1|5|0", "e"),
    ]
    fake.sold = {"v1|1|0": 103, "v1|2|0": 48, "v1|4|0": 2, "v1|5|0": 40}
    second = _run(fake, d2, t1 + timedelta(days=1))
    assert second["status"] == "done" and second["sold"] == 5

    with SessionLocal() as db:
        day = db.query(SellerDay).filter(SellerDay.day == d2).one()
        assert day.seller == "shop1"
        assert day.sold == 5 and float(day.revenue) == 40.0  # 3 x 10 + 2 x 5
        assert day.is_partial and day.days_covered == 1
        assert day.new_listings == 2 and day.ended_listings == 1 and day.listings_count == 4
        deltas = {r.item_id: r.sold_delta for r in db.query(SellerListingDay).filter(SellerListingDay.day == d2)}
        assert deltas == {"v1|1|0": 3, "v1|2|0": 0, "v1|4|0": 2, "v1|5|0": None}
        assert db.query(SellerListing).filter(SellerListing.item_id == "v1|2|0").one().last_sold_total == 48

    # The same night again does nothing.
    assert _run(fake, d2)["status"] == "skipped"


def test_api_add_list_listings_and_delete(client, register):
    headers, _ = register()
    other_headers, _ = register()

    with patch("app.routers.seller_watch._seller_exists", return_value=True), \
            patch.object(svc, "start_baseline") as baseline:
        r = client.post("/market-research/sellers", json={"seller": " Shop1 "}, headers=headers)
        assert r.status_code == 201, r.text
        assert r.json()["seller"] == "shop1" and r.json()["status"] == "waiting"
        baseline.assert_called_once_with("shop1")
        # Adding again returns the same watch.
        assert client.post("/market-research/sellers", json={"seller": "shop1"}, headers=headers).json()["id"] == r.json()["id"]
    watch_id = r.json()["id"]

    # Two nights of data.
    today = svc.berlin_now()
    d1, d2 = svc.label_day(today), svc.label_day(today) + timedelta(days=1)
    fake = FakeEbay([_summary("v1|1|0", "a", price="2.50")], {"v1|1|0": 10})
    _run(fake, d1, today)
    fake.sold = {"v1|1|0": 14}
    _run(fake, d2, today + timedelta(days=1))

    listed = client.get("/market-research/sellers", headers=headers).json()
    assert listed[0]["sold_last_day"] == 4 and listed[0]["status"] == "ok" and listed[0]["revenue_last_day"] == 10.0

    items = client.get(f"/market-research/sellers/{watch_id}/listings?period=7", headers=headers).json()
    assert items["items"][0]["sold_period"] == 4 and items["items"][0]["sold_total"] == 14 and items["items"][0]["active"]

    days = client.get(f"/market-research/sellers/{watch_id}/days", headers=headers).json()
    assert [d["sold"] for d in days] == [4, None]

    listing_id = items["items"][0]["id"]
    hist = client.get(f"/market-research/sellers/{watch_id}/listings/{listing_id}/days", headers=headers).json()
    assert [h["sold"] for h in hist] == [4, None]

    # Another account cannot see it.
    assert client.get(f"/market-research/sellers/{watch_id}/days", headers=other_headers).status_code == 404
    assert client.get("/market-research/sellers", headers=other_headers).json() == []

    assert client.delete(f"/market-research/sellers/{watch_id}", headers=headers).status_code == 204
    with SessionLocal() as db:
        assert db.query(WatchedSeller).count() == 0
        assert db.query(SellerDay).count() == 0 and db.query(SellerListing).count() == 0


def test_api_rejects_bad_name_unknown_seller_and_too_many(client, register):
    headers, _ = register()
    assert client.post("/market-research/sellers", json={"seller": "two words"}, headers=headers).status_code == 422

    with patch("app.routers.seller_watch._seller_exists", return_value=False):
        r = client.post("/market-research/sellers", json={"seller": "nobody"}, headers=headers)
    assert r.status_code == 404

    with patch("app.routers.seller_watch._seller_exists", return_value=True), \
            patch.object(svc, "start_baseline"), \
            patch.object(svc.settings, "seller_watch_max_per_tenant", 2):
        assert client.post("/market-research/sellers", json={"seller": "s1"}, headers=headers).status_code == 201
        assert client.post("/market-research/sellers", json={"seller": "s2"}, headers=headers).status_code == 201
        assert client.post("/market-research/sellers", json={"seller": "s3"}, headers=headers).status_code == 409


def test_nightly_run_reads_each_watched_seller_once(client, register):
    headers, _ = register()
    with patch("app.routers.seller_watch._seller_exists", return_value=True), patch.object(svc, "start_baseline"):
        client.post("/market-research/sellers", json={"seller": "shop1"}, headers=headers)
    other, _ = register()
    with patch("app.routers.seller_watch._seller_exists", return_value=True), patch.object(svc, "start_baseline"):
        client.post("/market-research/sellers", json={"seller": "shop1"}, headers=other)

    fake = FakeEbay([_summary("v1|1|0", "a")], {"v1|1|0": 3})
    night = datetime(2026, 12, 10, 0, 10, tzinfo=svc.BERLIN)
    p1, p2 = _patched(fake)
    with p1, p2:
        assert svc.run_due(datetime(2026, 12, 10, 0, 1, tzinfo=svc.BERLIN)) == []  # before 00:05
        first = svc.run_due(night)
        again = svc.run_due(night + timedelta(minutes=5))
    assert [r["status"] for r in first] == ["baseline"]  # shared by both accounts
    assert first[0]["day"] == "2026-12-09"
    assert again == []


def test_variations_of_one_listing_are_counted_once():
    """eBay search returns one summary per variation; sales must not be doubled."""
    v1 = {**_summary("v1|7|71", "group", price="5.49", group=True), "legacyItemId": "7"}
    v2 = {**_summary("v1|7|72", "group", price="4.49", group=True), "legacyItemId": "7"}
    fake = FakeEbay([v1, v2, _summary("v1|8|0", "plain")], {"v1|8|0": 4}, groups={"7": [3090, 3090]}, categories=())
    p1, p2 = _patched(fake)
    with p1, p2:
        found = svc.fetch_seller_listings("shop1")
        numbers = svc.fetch_sold_numbers(found)
    assert set(found) == {"v1|7|0", "v1|8|0"}
    assert found["v1|7|0"]["price"]["value"] == "4.49"
    assert numbers["v1|7|0"][0] == 3090  # same number on every variation = the listing's total
    assert sum(1 for u, _ in fake.calls if "get_items_by_item_group" in u) == 1


# ---------------------------------------------------------------- single products

from app.models.seller_watch import TrackedItem, TrackedItemDay, WatchedItem  # noqa: E402


def test_parse_item_id_from_link_number_and_browse_id():
    assert svc.parse_item_id("https://www.ebay.de/itm/389071504331?var=656352119095&hash=x") == "389071504331"
    assert svc.parse_item_id("https://www.ebay.de/itm/USB-C-Kabel/389071504331") == "389071504331"
    assert svc.parse_item_id(" 389071504331 ") == "389071504331"
    assert svc.parse_item_id("v1|389071504331|0") == "389071504331"
    assert svc.parse_item_id("Kabel") is None


class FakeItem:
    def __init__(self, sold, group=None, status=200, price="7.99"):
        self.sold, self.group, self.status, self.price = sold, group, status, price

    def get(self, url, headers=None, params=None, timeout=None, verify=None):
        if "get_item_by_legacy_id" in url:
            if self.group is not None or self.status != 200:
                return _Resp({"errors": [{"errorId": 11006}]}, 400 if self.status == 200 else self.status)
            return _Resp({"title": "Kabel", "price": {"value": self.price, "currency": "EUR"}, "seller": {"username": "x"},
                          "itemWebUrl": "https://ebay.de/itm/1", **_av(self.sold, 4)})
        if "get_items_by_item_group" in url:
            if self.group is None:
                return _Resp({}, 404 if self.status != 200 else 400)
            return _Resp({"items": [{"title": "Kabel", "price": {"value": p, "currency": "EUR"}, **_av(s, 1)} for s, p in self.group]})
        return _Resp({}, 404)


def _item_run(fake, day):
    with patch.object(svc.browse, "_get_app_token", return_value="t"), patch.object(svc.httpx, "get", fake.get), SessionLocal() as db:
        return svc.take_item_snapshot(db, "123456789", day, datetime(2026, 12, 10, 0, 5, tzinfo=svc.BERLIN))


def test_item_snapshot_baseline_difference_and_end():
    assert _item_run(FakeItem(100), date(2026, 12, 9))["status"] == "baseline"
    assert _item_run(FakeItem(104), date(2026, 12, 10))["sold"] == 4
    assert _item_run(FakeItem(104), date(2026, 12, 10))["status"] == "skipped"
    assert _item_run(FakeItem(None, status=404), date(2026, 12, 11))["status"] == "ended"
    with SessionLocal() as db:
        tracked = db.query(TrackedItem).one()
        assert tracked.ended and tracked.last_sold_total == 104 and float(tracked.price) == 7.99
        assert [d.sold_delta for d in db.query(TrackedItemDay).order_by(TrackedItemDay.day)] == [None, 4]


def test_item_with_variations_uses_listing_total_and_lowest_price():
    _item_run(FakeItem(None, group=[(50, "5.49"), (50, "4.49")]), date(2026, 12, 9))
    with SessionLocal() as db:
        tracked = db.query(TrackedItem).one()
        assert tracked.is_variation_group and tracked.last_sold_total == 50 and float(tracked.price) == 4.49


def test_item_api_add_list_unfollow(client, register):
    headers, _ = register()
    other, _ = register()
    data = {"title": "Kabel", "image_url": None, "item_web_url": "u", "seller": "x", "price": None,
            "currency": "EUR", "sold": 10, "available": 2, "is_group": False}
    with patch.object(svc, "read_item", return_value=data), patch.object(svc, "start_item_baseline") as baseline:
        r = client.post("/market-research/items", json={"item": "https://www.ebay.de/itm/123456789?x=1"}, headers=headers)
        assert r.status_code == 201, r.text
        baseline.assert_called_once_with("123456789")
        assert client.post("/market-research/items", json={"item": "123456789"}, headers=headers).json()["id"] == r.json()["id"]
    assert client.post("/market-research/items", json={"item": "kein link"}, headers=headers).status_code == 422
    with patch.object(svc, "read_item", return_value=None):
        assert client.post("/market-research/items", json={"item": "999999999"}, headers=headers).status_code == 404

    watch_id = r.json()["id"]
    today = svc.label_day()
    for n, sold in ((0, 10), (1, 13)):
        fake = FakeItem(sold)
        with patch.object(svc.browse, "_get_app_token", return_value="t"), patch.object(svc.httpx, "get", fake.get), SessionLocal() as db:
            svc.take_item_snapshot(db, "123456789", today + timedelta(days=n), svc.berlin_now() + timedelta(days=n))

    listed = client.get("/market-research/items", headers=headers).json()
    assert listed[0]["sold_last_day"] == 3 and listed[0]["status"] == "ok" and listed[0]["sold_total"] == 13
    assert [d["sold"] for d in client.get(f"/market-research/items/{watch_id}/days", headers=headers).json()] == [3, None]
    assert client.get(f"/market-research/items/{watch_id}/days", headers=other).status_code == 404

    assert client.delete(f"/market-research/items/{watch_id}", headers=headers).status_code == 204
    with SessionLocal() as db:
        assert db.query(WatchedItem).count() == 0 and db.query(TrackedItem).count() == 0 and db.query(TrackedItemDay).count() == 0


def test_nightly_run_also_reads_watched_items(client, register):
    headers, _ = register()
    data = {"title": "K", "image_url": None, "item_web_url": None, "seller": None, "price": None,
            "currency": None, "sold": 1, "available": 1, "is_group": False}
    with patch.object(svc, "read_item", return_value=data), patch.object(svc, "start_item_baseline"):
        client.post("/market-research/items", json={"item": "123456789"}, headers=headers)
    fake = FakeItem(5)
    with patch.object(svc.browse, "_get_app_token", return_value="t"), patch.object(svc.httpx, "get", fake.get):
        out = svc.run_due(datetime(2026, 12, 10, 0, 10, tzinfo=svc.BERLIN))
    assert out == [{"item": "123456789", "day": "2026-12-09", "status": "baseline", "sold": None}]


def test_nightly_lock_is_released_even_after_commits(client, register):
    """The lock must not stay on a pooled connection (later nights were skipped)."""
    from sqlalchemy import text as sql_text

    from app.database import engine

    headers, _ = register()
    with patch("app.routers.seller_watch._seller_exists", return_value=True), patch.object(svc, "start_baseline"):
        client.post("/market-research/sellers", json={"seller": "shop1"}, headers=headers)
    fake = FakeEbay([_summary("v1|1|0", "a")], {"v1|1|0": 3})
    p1, p2 = _patched(fake)
    with p1, p2:
        assert svc.run_due(datetime(2026, 12, 10, 0, 10, tzinfo=svc.BERLIN))[0]["status"] == "baseline"
    # Every pooled connection, and a fresh one, can take the lock again.
    conns = [engine.connect() for _ in range(3)]
    try:
        for conn in conns:
            assert conn.execute(sql_text("SELECT pg_try_advisory_lock(:id)"), {"id": svc.LOCK_ID}).scalar()
            conn.execute(sql_text("SELECT pg_advisory_unlock(:id)"), {"id": svc.LOCK_ID})
    finally:
        for conn in conns:
            conn.close()
    with p1, p2:
        assert svc.run_due(datetime(2026, 12, 11, 0, 10, tzinfo=svc.BERLIN))[0]["status"] == "done"


def _add_seller(client, headers, value, item=None):
    """POST the watch form with `value`; `item` is what eBay answers for a listing. Returns (response, names checked)."""
    read = {"side_effect": item} if isinstance(item, Exception) else {"return_value": item}
    with patch("app.routers.seller_watch._seller_exists", return_value=True) as exists, \
            patch.object(svc, "read_item", **read) as read_item, patch.object(svc, "start_baseline"):
        r = client.post("/market-research/sellers", json={"seller": value}, headers=headers)
    return r, [c.args[0] for c in exists.call_args_list], [c.args[0] for c in read_item.call_args_list]


def test_seller_is_found_from_a_listing_link(client, register):
    headers, _ = register()
    link = "https://www.ebay.de/itm/Some-Title/389071504331?var=656352119094&_ssn=wrong&amdata=" + "x" * 300
    r, checked, read = _add_seller(client, headers, link, {"seller": "PCB-Tronic24-de"})
    assert r.status_code == 201, r.text
    assert r.json()["seller"] == "pcb-tronic24-de"
    assert checked == ["pcb-tronic24-de"] and read == ["389071504331"]
    # The name itself gives the same watch, without asking eBay for a listing.
    again, _, read = _add_seller(client, headers, "pcb-tronic24-de")
    assert again.json()["id"] == r.json()["id"] and read == []


def test_seller_is_found_from_a_profile_link(client, register):
    headers, _ = register()
    for link, name in (
        ("https://www.ebay.de/usr/Shop_1?_trksid=p1", "shop_1"),
        ("ebay.de/usr/shop%2D2", "shop-2"),
        ("https://www.ebay.de/sch/i.html?_nkw=usb&_ssn=shop.3&_pgn=2", "shop.3"),
    ):
        r, _, read = _add_seller(client, headers, link)
        assert r.status_code == 201 and r.json()["seller"] == name and read == []


def test_seller_input_that_cannot_work_says_what_to_do(client, register):
    headers, _ = register()
    for value in ("PCB-Tronic24 de", "https://www.ebay.de/str/pcbtronic24de", "https://example.com/shop"):
        r, checked, _ = _add_seller(client, headers, value)
        assert r.status_code == 422 and "Link zu einem Produkt" in r.json()["detail"], value
        assert checked == []
    link = "https://www.ebay.de/itm/389071504331"
    assert _add_seller(client, headers, link, None)[0].status_code == 404  # listing ended
    assert _add_seller(client, headers, link, ValueError("down"))[0].status_code == 502
    assert client.get("/market-research/sellers", headers=headers).json() == []


def test_answers_are_reduced_to_the_used_fields():
    big = {"description": "x" * 1000, "localizedAspects": [{"name": "n", "value": "v"}], "shippingOptions": [{}]}
    fake = FakeEbay([{**_summary("v1|1|0", "a"), **big}], {"v1|1|0": 5})
    p1, p2 = _patched(fake)
    with p1, p2:
        found = svc.fetch_seller_listings("shop1")
        assert svc.fetch_sold_numbers(found)["v1|1|0"] == (5, 10)
    assert found == {"v1|1|0": _summary("v1|1|0", "a")}


def test_sellers_are_read_one_at_a_time_without_holding_a_connection():
    from app.database import engine

    running, most, connections = [], [], []
    before = engine.pool.checkedout()

    def slow_read(seller, *args):
        running.append(seller)
        most.append(len(running))
        connections.append(engine.pool.checkedout() - before)
        time.sleep(0.1)
        running.remove(seller)
        return {}

    def read(seller):
        with SessionLocal() as db:
            svc.take_snapshot(db, seller, date(2026, 12, 9))

    with patch.object(svc, "fetch_seller_listings", slow_read):
        threads = [threading.Thread(target=read, args=(f"shop{n}",)) for n in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
    assert most == [1, 1, 1, 1]
    assert connections == [0, 0, 0, 0]
    with SessionLocal() as db:
        assert db.query(SellerDay).count() == 4


def test_the_same_seller_added_twice_is_read_once():
    reads = []

    def slow_read(seller, *args):
        reads.append(seller)
        time.sleep(0.1)
        return {}

    def read():
        with SessionLocal() as db:
            svc.take_snapshot(db, "shop1", date(2026, 12, 9))

    with patch.object(svc, "fetch_seller_listings", slow_read):
        threads = [threading.Thread(target=read) for _ in range(2)]
        [t.start() for t in threads]
        [t.join() for t in threads]
    assert reads == ["shop1"]


def test_a_failing_seller_read_is_capped_per_day(client, register):
    """A shop read that keeps failing must not re-download the whole shop
    every tick all day (the December bandwidth bleed): at most
    MAX_ATTEMPTS_PER_DAY tries per label day, then it waits for tomorrow."""
    headers, _ = register()
    with patch("app.routers.seller_watch._seller_exists", return_value=True), patch.object(svc, "start_baseline"):
        client.post("/market-research/sellers", json={"seller": "shop1"}, headers=headers)

    calls = []

    def boom(seller, *args, **kwargs):
        calls.append(seller)
        raise ValueError("ebay_browse_search_failed: 429")

    svc._last_failure.clear()
    svc._attempts.clear()
    night = datetime(2026, 12, 10, 0, 10, tzinfo=svc.BERLIN)
    with patch.object(svc, "fetch_seller_listings", boom):
        for tick in range(10):
            # Pretend the failure backoff has already passed each tick, so
            # only the per-day attempt cap can stop the retries.
            svc._last_failure.clear()
            svc.run_due(night + timedelta(minutes=5 * tick))
    assert len(calls) == svc.MAX_ATTEMPTS_PER_DAY


def test_sold_numbers_ask_ebay_for_compact_items():
    """Full item details (descriptions, specifics) are never used; asking
    for them downloaded whole shops nightly for two numbers per listing."""
    fake = FakeEbay([_summary("v1|1|0", "a")], {"v1|1|0": 3})
    p1, p2 = _patched(fake)
    with p1, p2:
        svc.fetch_sold_numbers({"v1|1|0": _summary("v1|1|0", "a")})
    batch = [params for url, params in fake.calls if url.endswith("/item/")]
    assert batch and all(p.get("fieldgroups") == "COMPACT" for p in batch)
