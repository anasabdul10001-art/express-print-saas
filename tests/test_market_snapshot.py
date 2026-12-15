"""The daily data point of tracked search terms (market_snapshot_service.py)."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.services import background_jobs, market_snapshot_service as svc
from app.database import SessionLocal

MORNING = datetime(2026, 12, 16, 6, 5, tzinfo=svc.BERLIN)
ITEMS = [{"price": "3.00", "estimated_sold_quantity": 10}, {"price": 4.0, "estimated_sold_quantity": None},
         {"price": None, "estimated_sold_quantity": 5}]


@pytest.fixture(autouse=True)
def _no_old_failures():
    svc._last_failure.clear()


def _track(client, headers, query):
    response = client.post("/market-research/tracked", headers=headers, json={"query": query})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _history(client, headers, tracked_id):
    return client.get(f"/market-research/tracked/{tracked_id}/history", headers=headers).json()


def _run(now=MORNING):
    with SessionLocal() as db:
        return svc.run_due(db, now)


def test_one_point_per_term_and_day(client, register, monkeypatch):
    searched = []
    monkeypatch.setattr(svc, "search_active_listings", lambda q, limit: searched.append(q) or ITEMS)
    first, _ = register()
    second, _ = register()
    a, b = _track(client, first, "aux kabel"), _track(client, second, "usb-c kabel")

    assert _run(MORNING - timedelta(hours=1)) == [] and searched == []  # too early
    assert [r["status"] for r in _run()] == ["saved", "saved"]
    assert _run(MORNING + timedelta(hours=5)) == []  # already done today
    assert sorted(searched) == ["aux kabel", "usb-c kabel"]
    _run(MORNING + timedelta(days=1))

    points = _history(client, first, a)
    assert [p["snapshot_date"] for p in points] == ["2026-12-16", "2026-12-17"]
    assert points[0]["item_count"] == 3 and points[0]["total_estimated_sold"] == 15
    assert Decimal(str(points[0]["average_price"])) == Decimal("3.50")
    assert len(_history(client, second, b)) == 2


def test_no_results_is_still_a_point(client, register, monkeypatch):
    monkeypatch.setattr(svc, "search_active_listings", lambda q, limit: [])
    headers, _ = register()
    tracked = _track(client, headers, "gibt es nicht")
    _run()
    point, = _history(client, headers, tracked)
    assert (point["item_count"], point["total_estimated_sold"], point["average_price"]) == (0, None, None)


def test_a_failed_term_does_not_stop_the_others_and_waits_an_hour(client, register, monkeypatch):
    calls, broken = [], {"aux kabel"}

    def search(query, limit):
        calls.append(query)
        if query in broken:
            raise ValueError("ebay_browse_search_failed")
        return ITEMS

    monkeypatch.setattr(svc, "search_active_listings", search)
    headers, _ = register()
    # two tenants: a new account may only track a few terms
    other, _ = register()
    bad, good = _track(client, headers, "aux kabel"), _track(client, other, "usb-c kabel")

    assert sorted(r["status"] for r in _run()) == ["failed", "saved"]
    assert len(_history(client, other, good)) == 1
    _run()
    assert calls.count("aux kabel") == 1  # not again within the hour

    broken.clear()
    for key in svc._last_failure:
        svc._last_failure[key] -= svc.RETRY_AFTER_FAIL_SECONDS
    assert _run() == [{"query": "aux kabel", "status": "saved"}]
    assert len(_history(client, headers, bad)) == 1


def test_background_loop_runs_it(client, register, monkeypatch):
    ran = []
    monkeypatch.setattr(svc, "run_due", lambda db: ran.append(True))
    for job in (background_jobs.alert_email_service, background_jobs.feedback_service, background_jobs.auto_ack_service):
        monkeypatch.setattr(job, "run_due", lambda db: None)
    background_jobs.run_once()
    assert ran == [True]


def test_old_public_endpoint_is_gone(client):
    assert client.post("/market-research/tracked/run-snapshots").status_code in (404, 405)
