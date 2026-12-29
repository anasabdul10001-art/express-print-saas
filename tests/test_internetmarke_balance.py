"""Portokasse balance ran dry: the stamp waits, and after the seller tops up
NettoDesk buys and prints it by itself. Nothing is ever bought twice, and an
unclear purchase is never retried."""

import time
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.database import SessionLocal, engine
from app.routers import internetmarke as stamps
from app.services import agent_idle_cache, internetmarke_service
from tests.test_internetmarke import _order_of, _rows, _setup, _tiers
from tests.test_print_jobs import _make_product


def _realistic_wallet(post, monkeypatch):
    """The fake Deutsche Post balance really goes down with every checkout."""
    def checkout(*args):
        result = post.checkout(*args)
        post.wallet -= args[3]
        return internetmarke_service.Checkout(result.label_link, result.voucher_id,
                                              result.track_id, post.wallet)
    monkeypatch.setattr(internetmarke_service, "checkout", checkout)


def _auto_orders(client, register, monkeypatch, orders=1, wallet=50):
    """Automatic mode, orders whose stamp plan is set up, balance too small."""
    post, headers = _setup(client, register, monkeypatch)
    _realistic_wallet(post, monkeypatch)
    product = _make_product(client, headers)
    _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 999}])
    assert client.put("/internetmarke/print-mode", headers=headers, json={"mode": "auto"}).status_code == 200
    order_ids = [_order_of(client, headers, [(product, 1)]) for _ in range(orders)]
    tenant_id = _rows("SELECT tenant_id FROM orders WHERE id = '%s'" % order_ids[0])[0][0]
    post.wallet = wallet
    with SessionLocal() as db:
        stamps.auto_print_orders(db, tenant_id, [uuid.UUID(o) for o in order_ids])
    return post, headers, tenant_id, order_ids


def _waiting(order_id):
    return _rows("SELECT postage_waiting_since IS NOT NULL FROM orders WHERE id = '%s'" % order_id)[0][0]


def _run(tenant_id=None, **kwargs):
    with SessionLocal() as db:
        return stamps.run_balance_retries(db, tenant_id=tenant_id, **kwargs)


def _alert_types(client, headers):
    return [a["type"] for a in client.get("/alerts", headers=headers).json()]


def test_insufficient_balance_waits_and_buys_by_itself_after_the_top_up(client, register, monkeypatch):
    post, headers, tenant_id, (order_id,) = _auto_orders(client, register, monkeypatch)
    assert post.checkouts == [] and _waiting(order_id) is True
    plan = client.get("/internetmarke/orders-plan", headers=headers).json()[order_id]
    assert plan["waiting_for_balance"] is True
    assert "print_problem" in _alert_types(client, headers)  # bell names it, no duplicate waiting alert
    assert "portokasse_waiting" not in _alert_types(client, headers)
    assert client.get("/internetmarke/status", headers=headers).json()["waiting_for_balance"] == 1

    still_dry = _run()
    assert still_dry["bought"] == 0 and still_dry["waiting"] == 1 and post.checkouts == []

    post.wallet = 10_000  # the seller topped up outside NettoDesk
    result = _run()
    assert result["bought"] == 1 and result["waiting"] == 0
    assert len(post.checkouts) == 1 and _waiting(order_id) is False
    assert [str(row[0]) for row in _rows("SELECT order_id FROM print_jobs")] == [order_id]
    assert "portokasse_waiting" not in _alert_types(client, headers)
    assert _run()["bought"] == 0 and len(post.checkouts) == 1  # never twice


def test_waiting_stamp_prints_when_the_program_comes_back(client, register, monkeypatch):
    post, headers, tenant_id, (order_id,) = _auto_orders(client, register, monkeypatch)
    agent_idle_cache._polled[post.agent["id"]] = time.monotonic() - 600  # laptop off
    post.wallet = 10_000
    assert _run()["bought"] == 1
    assert _rows("SELECT awaiting_print_since IS NOT NULL FROM internetmarke_purchases")[0][0] is True
    job = client.get(f"/print-agents/{post.agent['id']}/next-job",
                     headers={"Authorization": f"Bearer {post.agent['api_key']}"})
    assert job.status_code == 200 and len(post.checkouts) == 1


def test_oldest_first_while_the_balance_lasts(client, register, monkeypatch):
    post, headers, tenant_id, order_ids = _auto_orders(client, register, monkeypatch, orders=3)
    assert all(_waiting(o) for o in order_ids)
    post.wallet = 250  # two stamps at 100, the third keeps waiting
    result = _run()
    assert result["bought"] == 2 and result["waiting"] == 1
    bought = [str(row[0]) for row in _rows(
        "SELECT order_id FROM internetmarke_purchases WHERE status = 'BOUGHT' ORDER BY created_at")]
    assert bought == order_ids[:2] and _waiting(order_ids[2]) is True


def test_try_now_button_buys_the_waiting_stamps_at_once(client, register, monkeypatch):
    post, headers, tenant_id, (order_id,) = _auto_orders(client, register, monkeypatch)
    dry = client.post("/internetmarke/balance-retry", headers=headers).json()
    assert dry["bought"] == 0 and dry["waiting"] == 1 and "reicht noch nicht" in dry["message"]
    post.wallet = 10_000
    result = client.post("/internetmarke/balance-retry", headers=headers).json()
    assert result["bought"] == 1 and result["waiting"] == 0 and len(post.checkouts) == 1
    again = client.post("/internetmarke/balance-retry", headers=headers).json()
    assert again["bought"] == 0 and "Keine Bestellung wartet" in again["message"]


def test_unknown_and_bought_are_never_retried(client, register, monkeypatch):
    post, headers, tenant_id, (unclear, bought) = _auto_orders(client, register, monkeypatch, orders=2,
                                                               wallet=10_000)
    assert len(post.checkouts) == 2  # both bought at arrival in this setup
    # Make one of them unclear, as an interrupted checkout would leave it, and
    # mark both waiting by hand: the retry must clear the marks, not spend.
    with engine.begin() as conn:
        conn.execute(text("UPDATE internetmarke_purchases SET status = 'UNKNOWN' WHERE order_id = :o"),
                     {"o": unclear})
        conn.execute(text("UPDATE orders SET postage_waiting_since = now()"))
    result = _run()
    assert result["bought"] == 0 and result["waiting"] == 0 and len(post.checkouts) == 2


def test_cancelled_shipped_and_refunded_waiting_orders_are_dropped(client, register, monkeypatch):
    post, headers, tenant_id, order_ids = _auto_orders(client, register, monkeypatch, orders=3)
    with engine.begin() as conn:
        conn.execute(text("UPDATE orders SET status = 'canceled' WHERE id = :o"), {"o": order_ids[0]})
        conn.execute(text("UPDATE orders SET status = 'shipped' WHERE id = :o"), {"o": order_ids[1]})
        conn.execute(text("UPDATE orders SET ebay_payment_status = 'FULLY_REFUNDED' WHERE id = :o"),
                     {"o": order_ids[2]})
    post.wallet = 10_000
    result = _run()
    assert result["bought"] == 0 and result["waiting"] == 0 and post.checkouts == []
    assert not any(_waiting(o) for o in order_ids)


def test_recent_order_without_a_waiting_mark_is_picked_up(client, register, monkeypatch):
    """Petar's case before this feature: imported today, automatic purchase failed
    for lack of balance, no mark, no purchase, no print job. Older orders that
    were handled by hand meanwhile are left alone."""
    from app.models.ebay_account import EbayAccount
    post, headers = _setup(client, register, monkeypatch)
    _realistic_wallet(post, monkeypatch)
    product = _make_product(client, headers)
    _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 999}])
    assert client.put("/internetmarke/print-mode", headers=headers, json={"mode": "auto"}).status_code == 200
    recent = _order_of(client, headers, [(product, 1)])
    old = _order_of(client, headers, [(product, 1)])
    tenant_id = _rows("SELECT tenant_id FROM orders WHERE id = '%s'" % recent)[0][0]
    with SessionLocal() as db:
        account = EbayAccount(id=uuid.uuid4(), tenant_id=tenant_id, environment="PRODUCTION",
                              status="CONNECTED")
        db.add(account)
        db.commit()
        db.execute(text("UPDATE orders SET ebay_account_id = :a"), {"a": account.id})
        db.execute(text("UPDATE orders SET created_at = now() - interval '72 hours' WHERE id = :o"),
                   {"o": old})
        db.commit()
        stamps.remember_plans(db, tenant_id, [uuid.UUID(recent), uuid.UUID(old)])

    post.wallet = 50  # still dry: the recent one is marked waiting, nothing bought
    result = _run()
    assert result["bought"] == 0 and _waiting(recent) is True and _waiting(old) is False
    assert "print_problem" in _alert_types(client, headers)  # bell names it, no duplicate waiting alert
    assert "portokasse_waiting" not in _alert_types(client, headers)

    post.wallet = 10_000  # topped up: only the recent one is bought
    result = _run()
    assert result["bought"] == 1 and len(post.checkouts) == 1
    assert [str(row[0]) for row in _rows("SELECT order_id FROM internetmarke_purchases")] == [recent]


def test_manual_mode_never_waits_or_spends_later(client, register, monkeypatch):
    post, headers = _setup(client, register, monkeypatch)
    _realistic_wallet(post, monkeypatch)
    product = _make_product(client, headers)
    _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 999}])
    order_id = _order_of(client, headers, [(product, 1)])
    post.wallet = 50
    response = client.post(f"/internetmarke/orders/{order_id}/print-stamp", headers=headers)
    assert response.status_code == 502 and "klicke dann erneut" in response.json()["detail"]
    assert _waiting(order_id) is False
    post.wallet = 10_000
    assert _run()["bought"] == 0 and post.checkouts == []  # no consent, no later spending


def test_manual_click_with_automatic_on_waits(client, register, monkeypatch):
    post, headers, tenant_id, (order_id,) = _auto_orders(client, register, monkeypatch)
    with engine.begin() as conn:  # as if the click came first
        conn.execute(text("UPDATE orders SET postage_waiting_since = NULL"))
    response = client.post(f"/internetmarke/orders/{order_id}/print-stamp", headers=headers)
    assert response.status_code == 502 and "wartet jetzt" in response.json()["detail"]
    assert _waiting(order_id) is True


def test_low_balance_warns_before_it_runs_dry(client, register, monkeypatch):
    post, headers = _setup(client, register, monkeypatch)
    _realistic_wallet(post, monkeypatch)
    post.wallet = 450
    client.post("/internetmarke/balance-retry", headers=headers)  # refreshes the known balance
    status = client.get("/internetmarke/status", headers=headers).json()
    assert status["wallet_cents"] == 450 and status["low_balance_cents"] == 500
    assert "portokasse_low" in _alert_types(client, headers)
    post.wallet = 10_000
    client.post("/internetmarke/balance-retry", headers=headers)
    assert "portokasse_low" not in _alert_types(client, headers)


def test_login_failure_backs_off_but_the_button_still_works(client, register, monkeypatch):
    post, headers, tenant_id, (order_id,) = _auto_orders(client, register, monkeypatch)
    post.wallet = 10_000

    def refuse(username, password):
        raise internetmarke_service.InternetmarkeError("Anmeldung abgelehnt.", 401)

    monkeypatch.setattr(internetmarke_service, "login", refuse)
    result = _run()
    assert result["bought"] == 0 and result["waiting"] == 1 and result["error"]
    monkeypatch.setattr(internetmarke_service, "login",
                        lambda u, p: internetmarke_service.Session("token", post.wallet))
    assert _run()["bought"] == 0 and post.checkouts == []  # backing off, not asking every 5 minutes
    clicked = client.post("/internetmarke/balance-retry", headers=headers).json()
    assert clicked["bought"] == 1 and len(post.checkouts) == 1


def test_waiting_too_long_is_given_up(client, register, monkeypatch):
    post, headers, tenant_id, (order_id,) = _auto_orders(client, register, monkeypatch)
    with engine.begin() as conn:
        conn.execute(text("UPDATE orders SET postage_waiting_since = :t"),
                     {"t": datetime.now(timezone.utc) - timedelta(days=15)})
    post.wallet = 10_000
    result = _run()
    assert result["bought"] == 0 and result["waiting"] == 0 and post.checkouts == []
