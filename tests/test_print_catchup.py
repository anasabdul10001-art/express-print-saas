"""A waiting order must never stay silent: the periodic sweep and the print
program coming back both buy and print it by themselves, exactly once, and
the reason for any failure is visible on the order. The agent badge tells
the truth about the last poll instead of a stored status that never ages."""

import time
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.database import SessionLocal, engine
from app.routers import internetmarke as stamps
from app.services import agent_idle_cache
from tests.test_internetmarke import _order_of, _rows, _setup, _tiers
from tests.test_internetmarke_balance import _auto_orders, _run, _waiting
from tests.test_print_jobs import _make_product


def _as_ebay_order(tenant_id, order_id):
    from app.models.ebay_account import EbayAccount
    with SessionLocal() as db:
        account = EbayAccount(id=uuid.uuid4(), tenant_id=tenant_id,
                              environment="PRODUCTION", status="CONNECTED")
        db.add(account)
        db.commit()
        db.execute(text("UPDATE orders SET ebay_account_id = :a WHERE id = :o"),
                   {"a": account.id, "o": order_id})
        db.commit()


def test_waiting_order_is_bought_when_the_program_comes_back(client, register, monkeypatch):
    post, headers, tenant_id, (order_id,) = _auto_orders(client, register, monkeypatch)
    assert _waiting(order_id) is True and post.checkouts == []
    post.wallet = 10_000  # topped up while the program was off
    agent_idle_cache._polled[post.agent["id"]] = time.monotonic() - 600  # laptop was off
    job = client.get(f"/print-agents/{post.agent['id']}/next-job",
                     headers={"Authorization": f"Bearer {post.agent['api_key']}"})
    assert job.status_code == 200
    assert len(post.checkouts) == 1 and _waiting(order_id) is False
    # Polling again never buys a second stamp for the same order.
    client.get(f"/print-agents/{post.agent['id']}/next-job",
               headers={"Authorization": f"Bearer {post.agent['api_key']}"})
    assert len(post.checkouts) == 1


def test_sweep_picks_up_an_order_that_was_never_marked(client, register, monkeypatch):
    """Arrived while automatic buying could not run at all: no waiting mark,
    no stored postage code - the sweep still buys and prints it."""
    post, headers = _setup(client, register, monkeypatch)
    product = _make_product(client, headers)
    _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 999}])
    assert client.put("/internetmarke/print-mode", headers=headers,
                      json={"mode": "auto"}).status_code == 200
    order_id = _order_of(client, headers, [(product, 1)])
    tenant_id = _rows("SELECT tenant_id FROM orders WHERE id = '%s'" % order_id)[0][0]
    _as_ebay_order(tenant_id, order_id)
    assert _rows("SELECT postage_code FROM orders WHERE id = '%s'" % order_id)[0][0] is None

    result = _run()
    assert result["bought"] == 1 and len(post.checkouts) == 1
    assert [str(row[0]) for row in _rows("SELECT order_id FROM print_jobs")] == [order_id]
    assert _run()["bought"] == 0 and len(post.checkouts) == 1  # never twice


def test_default_stamp_is_bought_automatically_too(client, register, monkeypatch):
    """The seller chose automatic mode and a usual stamp: that is the
    decision, no per-order click and no silent skip."""
    post, headers = _setup(client, register, monkeypatch)
    product = _make_product(client, headers)  # no tiers, no weight
    assert client.put("/internetmarke/default-postage", headers=headers,
                      json={"product_code": 999}).status_code == 200
    assert client.put("/internetmarke/print-mode", headers=headers,
                      json={"mode": "auto"}).status_code == 200
    order_id = _order_of(client, headers, [(product, 1)])
    tenant_id = _rows("SELECT tenant_id FROM orders WHERE id = '%s'" % order_id)[0][0]
    with SessionLocal() as db:
        stamps.auto_print_orders(db, tenant_id, [uuid.UUID(order_id)])
    assert len(post.checkouts) == 1


def test_failure_reason_is_visible_on_the_order_and_retried(client, register, monkeypatch):
    post, headers, tenant_id, (order_id,) = _auto_orders(client, register, monkeypatch)
    plan = client.get("/internetmarke/orders-plan", headers=headers).json()[order_id]
    assert plan["waiting_for_balance"] is True
    assert "Guthaben reicht nicht" in plan["auto_error"]

    post.wallet = 10_000
    assert _run()["bought"] == 1
    plan = client.get("/internetmarke/orders-plan", headers=headers).json()[order_id]
    assert plan["auto_error"] is None  # cleared once bought


def test_order_needing_a_choice_shows_why_instead_of_silence(client, register, monkeypatch):
    post, headers = _setup(client, register, monkeypatch)
    product = _make_product(client, headers)  # no tiers, no weight, no default
    assert client.put("/internetmarke/print-mode", headers=headers,
                      json={"mode": "auto"}).status_code == 200
    order_id = _order_of(client, headers, [(product, 1)])
    tenant_id = _rows("SELECT tenant_id FROM orders WHERE id = '%s'" % order_id)[0][0]
    _as_ebay_order(tenant_id, order_id)
    assert _run()["bought"] == 0 and post.checkouts == []
    plan = client.get("/internetmarke/orders-plan", headers=headers).json()[order_id]
    assert plan["ok"] is False and "kein Porto" in plan["auto_error"]


def test_agent_badge_is_honest_about_the_last_poll(client, register, monkeypatch):
    post, headers = _setup(client, register, monkeypatch)
    agent_id = post.agent["id"]
    # Stored status says online, but nothing was heard for two hours.
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    with engine.begin() as conn:
        conn.execute(text("UPDATE print_agents SET status = 'online', last_seen_at = :t "
                          "WHERE id = :a"), {"t": old, "a": agent_id})
    agent_idle_cache._polled.pop(agent_id, None)
    agent_idle_cache._polled_at.pop(agent_id, None)
    listed = client.get("/print-agents", headers=headers).json()
    mine = next(a for a in listed if a["id"] == agent_id)
    assert mine["status"] == "offline"

    # Polling right now: online, and last seen is now - not the stored hours.
    agent_idle_cache.touch(agent_id)
    listed = client.get("/print-agents", headers=headers).json()
    mine = next(a for a in listed if a["id"] == agent_id)
    assert mine["status"] == "online"
    seen = datetime.fromisoformat(mine["last_seen_at"])
    assert datetime.now(timezone.utc) - seen < timedelta(minutes=1)
