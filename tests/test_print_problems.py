"""Automatic printing must never fail silently, for any merchant.

Every failure is classified: the merchant's to fix with one clear step
(balance, print program off, printer, stamp choice), or ours/unknown -
then the merchant is told honestly it is on our side, the technical
detail escalates to the platform owner's admin list, and the sweep keeps
retrying. The bell shows it, the phone is pushed once per problem, and
the problem closes by itself once printing works again.
"""

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.database import SessionLocal
from app.models.ebay_account import EbayAccount
from app.services import agent_idle_cache, print_problems_service as problems
from tests.test_internetmarke import _order_of, _rows, _setup, _tiers
from tests.test_internetmarke_balance import _auto_orders, _run
from tests.test_print_jobs import _make_product
from tests.test_site_pages import _make_superadmin


def _stuck_order(client, register, monkeypatch, minutes_old=20, auto_error=None):
    """Automatic mode, an imported order that should have printed by now."""
    post, headers = _setup(client, register, monkeypatch)
    product = _make_product(client, headers)
    _tiers(client, headers, product, [{"min_quantity": 1, "product_code": 999}])
    assert client.put("/internetmarke/print-mode", headers=headers,
                      json={"mode": "auto"}).status_code == 200
    order_id = _order_of(client, headers, [(product, 1)])
    tenant_id = _rows("SELECT tenant_id FROM orders WHERE id = '%s'" % order_id)[0][0]
    with SessionLocal() as db:
        account = EbayAccount(id=uuid.uuid4(), tenant_id=tenant_id,
                              environment="PRODUCTION", status="CONNECTED")
        db.add(account)
        db.commit()
        db.execute(text("UPDATE orders SET ebay_account_id = :a, "
                        "created_at = :t, postage_auto_error = :e WHERE id = :o"),
                   {"a": account.id, "o": order_id, "e": auto_error,
                    "t": datetime.now(timezone.utc) - timedelta(minutes=minutes_old)})
        db.commit()
    return post, headers, tenant_id, order_id


def _problem(tenant_id):
    with SessionLocal() as db:
        return problems.problem_for_tenant(db, tenant_id)


def _alerts(client, headers):
    return {a["type"]: a for a in client.get("/alerts", headers=headers).json()}


def test_classification_merchant_vs_platform():
    category, reason, hint = problems.classify(
        "Portokasse-Guthaben reicht nicht – wird nach dem Aufladen automatisch gekauft.")
    assert category == "merchant" and "Guthaben" in reason and "aufladen" in hint

    category, reason, hint = problems.classify("Für 900 g gibt es kein passendes Porto - bitte das Porto selbst wählen.")
    assert category == "merchant" and "Porto wählen" in hint

    for unknown in ("Automatischer Kauf fehlgeschlagen – NettoDesk versucht es von selbst erneut.",
                    "Deutsche Post login refused: 401", "", None):
        category, reason, hint = problems.classify(unknown)
        assert category == "platform"
        assert "unserer Seite" in reason and "nichts tun" in hint


def test_balance_problem_is_the_merchants_with_one_clear_step(client, register, monkeypatch):
    post, headers, tenant_id, (order_id,) = _auto_orders(client, register, monkeypatch)
    problem = _problem(tenant_id)
    assert problem["category"] == "merchant"
    assert "Guthaben reicht nicht" in problem["reason"]
    assert "aufladen" in problem["hint"]
    assert problem["waiting_count"] == 1

    bell = _alerts(client, headers)["print_problem"]
    assert bell["severity"] == "critical"
    assert "aufladen" in bell["items"][0]
    assert bell["links"][0] == f"orders.html?order={order_id}"


def test_silent_program_is_the_merchants_to_start(client, register, monkeypatch):
    post, headers, tenant_id, order_id = _stuck_order(client, register, monkeypatch)
    agent_id = post.agent["id"]
    agent_idle_cache._polled.pop(agent_id, None)
    agent_idle_cache._polled_at.pop(agent_id, None)
    with SessionLocal() as db:
        db.execute(text("UPDATE print_agents SET last_seen_at = :t WHERE id = :a"),
                   {"t": datetime.now(timezone.utc) - timedelta(hours=2), "a": agent_id})
        db.commit()
    problem = _problem(tenant_id)
    assert problem["category"] == "merchant" and problem["agent_silent"] is True
    assert "Druckprogramm" in problem["reason"] and "starten" in problem["hint"]


def test_unknown_waiting_is_ours_and_escalates_with_detail(client, register, monkeypatch):
    post, headers, tenant_id, order_id = _stuck_order(
        client, register, monkeypatch,
        auto_error="Deutsche Post login refused: 401 (technical detail)")
    problem = _problem(tenant_id)  # agent was touched in setup: connected
    assert problem["category"] == "platform"
    assert "unserer Seite" in problem["reason"]
    assert "technical detail" in problem["technical_reason"]
    # The merchant never sees the raw technical error, in bell or orders plan.
    bell = _alerts(client, headers)["print_problem"]
    assert "technical detail" not in bell["items"][0]
    plan = client.get("/internetmarke/orders-plan", headers=headers).json()[order_id]
    assert "technical detail" not in plan["auto_error"]
    assert "unserer Seite" in plan["auto_error"]


def test_fresh_order_is_not_a_problem_yet(client, register, monkeypatch):
    post, headers, tenant_id, order_id = _stuck_order(client, register, monkeypatch,
                                                      minutes_old=5)
    assert _problem(tenant_id) is None
    assert "print_problem" not in _alerts(client, headers)


def test_push_once_per_problem_and_closes_by_itself(client, register, monkeypatch):
    post, headers, tenant_id, (order_id,) = _auto_orders(client, register, monkeypatch)
    sent = []
    monkeypatch.setattr(problems.push_service, "notify_tenant",
                        lambda db, tid, title, body, url, tag: sent.append((tid, title, body)) or 1)
    with SessionLocal() as db:
        assert problems.notify_due(db) and len(sent) == 1
        assert "aufladen" in sent[0][2]
        problems.notify_due(db)  # next tick: no second buzz for the same problem
        assert len(sent) == 1

    post.wallet = 10_000  # topped up: sweep buys and prints, problem closes
    assert _run()["bought"] == 1
    assert _problem(tenant_id) is None
    assert "print_problem" not in _alerts(client, headers)
    with SessionLocal() as db:
        problems.notify_due(db)  # clears the told-mark for the next problem
        assert _rows("SELECT print_problem_notified_at FROM tenants WHERE id = '%s'"
                     % tenant_id)[0][0] is None
    assert len(sent) == 1


def test_admin_sees_problems_merchants_do_not_see_each_others(client, register, monkeypatch):
    post, headers, tenant_id, (order_id,) = _auto_orders(client, register, monkeypatch)
    other_headers, _ = register()
    # A merchant gets no admin list, and no print problem of someone else's.
    assert client.get("/admin/print-problems", headers=other_headers).status_code in (401, 403)
    assert "print_problem" not in _alerts(client, other_headers)

    _make_superadmin(other_headers, client)
    listed = client.get("/admin/print-problems", headers=other_headers)
    assert listed.status_code == 200, listed.text
    mine = [p for p in listed.json() if p["tenant_id"] == str(tenant_id)]
    assert len(mine) == 1
    entry = mine[0]
    assert entry["category"] == "merchant" and entry["waiting_count"] == 1
    assert entry["company_name"] and entry["owner_email"]
    assert entry["technical_reason"] and entry["agent_last_seen_at"]
    # No buyer data in the admin list.
    assert "buyer" not in str(entry).lower() and "recipient" not in str(entry).lower()
