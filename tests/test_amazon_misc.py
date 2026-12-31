"""Amazon readiness + auto-sync, standalone archive CSV, admin print actions.

The pure tests cover the four services directly; the endpoint tests prove
the wiring (status payload, CSV route next to the ZIP, admin retry/notify
next to GET /admin/print-problems).
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.services import (amazon_auto_sync_service as auto_sync,
                          amazon_readiness_service as readiness_svc,
                          archive_csv_service as archive_csv,
                          print_problem_actions_service as print_actions)

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
FULL = {"AMAZON_LWA_CLIENT_ID": "x", "AMAZON_LWA_CLIENT_SECRET": "y-secret-value",
        "AMAZON_APPLICATION_ID": "amzn1.sp.solution.z",
        "AMAZON_REDIRECT_URI": "https://nettodesk.de/amazon/callback",
        "AMAZON_DRAFT_APP": "false"}


# --- Amazon readiness -------------------------------------------------------

def test_empty_env_is_honestly_not_ready():
    r = readiness_svc.readiness({})
    assert not r["configured"] and not r["consent_flow"] and not r["ready"]
    assert r["missing"] == ["AMAZON_LWA_CLIENT_ID", "AMAZON_LWA_CLIENT_SECRET",
                            "AMAZON_APPLICATION_ID"]


def test_full_env_ready_and_no_secret_values_leak():
    r = readiness_svc.readiness(FULL)
    assert r["ready"] and r["missing"] == []
    assert "y-secret-value" not in str(r)


def test_old_onrender_redirect_blocks_ready():
    env = dict(FULL, AMAZON_REDIRECT_URI="https://express-print-saas.onrender.com/amazon/callback")
    r = readiness_svc.readiness(env)
    assert r["consent_flow"] and not r["ready"] and not r["redirect_uri_ok"]


def test_lwa_only_allows_connect_token_not_consent():
    r = readiness_svc.readiness({"AMAZON_LWA_CLIENT_ID": "x",
                                 "AMAZON_LWA_CLIENT_SECRET": "y"})
    assert r["configured"] and not r["consent_flow"]
    assert r["missing_for_connect_token"] == [] and not r["ready"]


def test_env_example_names_all_vars_without_secret_values():
    for name in ("AMAZON_LWA_CLIENT_ID", "AMAZON_LWA_CLIENT_SECRET",
                 "AMAZON_APPLICATION_ID", "AMAZON_REDIRECT_URI", "AMAZON_DRAFT_APP"):
        assert name in readiness_svc.ENV_EXAMPLE
    assert "AMAZON_LWA_CLIENT_SECRET=\n" in readiness_svc.ENV_EXAMPLE


def test_endpoint_amazon_status_names_missing_never_values(client, register, monkeypatch):
    from app.config import settings

    headers, _ = register()
    body = client.get("/amazon/status", headers=headers).json()
    # No production values in the test env: Amazon must not claim to be on,
    # and the (fixed) default redirect already points at nettodesk.de.
    assert body["configured"] is False and body["ready"] is False
    assert "AMAZON_LWA_CLIENT_ID" in body["missing"]
    assert body["redirect_uri_ok"] is True

    monkeypatch.setattr(settings, "amazon_lwa_client_id", "lwa-id")
    monkeypatch.setattr(settings, "amazon_lwa_client_secret", "lwa-secret-value")
    monkeypatch.setattr(settings, "amazon_application_id", "amzn1.sp.solution.z")
    r = client.get("/amazon/status", headers=headers)
    assert r.json()["ready"] is True and r.json()["missing"] == []
    assert "lwa-secret-value" not in r.text


# --- Amazon auto-sync --------------------------------------------------------

def test_due_spacing_and_status():
    a = auto_sync.AccountState("1", "t", last_sync_at=NOW - timedelta(minutes=20))
    b = auto_sync.AccountState("2", "t", last_sync_at=NOW - timedelta(minutes=5))
    c = auto_sync.AccountState("3", "t", status="ERROR")  # never synced
    d = auto_sync.AccountState("4", "t")
    assert [x.account_id for x in auto_sync.due_accounts([a, b, c, d], NOW)] == ["1", "4"]
    # Even a caller asking for a shorter interval gets the 15-minute floor.
    assert auto_sync.due_accounts([b], NOW, interval_minutes=1) == []


def test_rate_limit_exception_backs_off_and_others_continue():
    a, b = auto_sync.AccountState("1", "t"), auto_sync.AccountState("2", "t")

    def sync(acc):
        if acc.account_id == "1":
            raise RuntimeError("429 Anfragelimit")
        return {"created": 2, "notes": []}

    res = auto_sync.run_due_accounts([a, b], sync, NOW)
    assert res[0]["rate_limited"] and res[1]["ok"]
    assert auto_sync.due_accounts([a], NOW + timedelta(minutes=10)) == []
    assert len(auto_sync.due_accounts([a], NOW + timedelta(minutes=31))) == 1


def test_rate_limit_in_notes_backs_off():
    # amazon_service.sync_orders catches the 429 itself and reports it as a
    # note without stamping last_sync_at; the runner must still back off,
    # or the next 5-minute background tick would hammer Amazon again.
    a = auto_sync.AccountState("1", "t")
    res = auto_sync.run_due_accounts(
        [a], lambda acc: {"created": 0, "notes": ["Amazon: Anfragelimit erreicht"]}, NOW)
    assert res[0]["rate_limited"] and not res[0]["ok"]
    assert a.last_sync_at is None
    assert auto_sync.due_accounts([a], NOW + timedelta(minutes=10)) == []


def test_integration_amazon_sync_is_a_background_job():
    import inspect

    from app.services import background_jobs

    assert "amazon_auto_sync_service.run_due" in inspect.getsource(background_jobs.run_once)


# --- Archive CSV -------------------------------------------------------------

def test_csv_bom_header_and_formula_guard():
    data = archive_csv.build_csv(
        [["Einkauf", "31.12.2026", "=cmd", "R-1", "Ware", "Sonstiges",
          "-1,00", "", "KEIN BELEG"]])
    text = data.decode("utf-8")
    assert text.startswith("\ufeffArt;Datum;")
    assert "'=cmd" in text
    assert ";-1,00;" in text  # a negative amount stays a number, not text


def test_csv_filename_kinds_and_bad_row():
    assert archive_csv.filename("sales") == "verkaufsrechnungen.csv"
    with pytest.raises(ValueError):
        archive_csv.filename("bogus")
    with pytest.raises(ValueError):
        archive_csv.build_csv([["only"]])


def test_endpoint_archive_csv_next_to_zip(client, register):
    import io
    import zipfile

    headers, _ = register()
    other_headers, _ = register()
    r = client.post("/expenses", headers=headers, json={
        "description": "Ware", "amount": 12.50, "expense_date": "2026-12-10",
        "category": "Wareneinkauf", "supplier": "=SUM(A1:A9)",
        "invoice_number": "R-1"})
    assert r.status_code in (200, 201), r.text

    r = client.get("/expenses/archive/export.csv", headers=headers,
                   params={"kind": "purchase"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    assert "einkaufsrechnungen.csv" in r.headers["content-disposition"]
    text = r.content.decode("utf-8")
    assert text.startswith("\ufeffArt;Datum;")
    assert "'=SUM(A1:A9)" in text and "12,50" in text and "KEIN BELEG" in text

    # Same filters as the ZIP: sales has no purchase row, other tenants
    # never see this tenant's rows, a bogus kind is rejected.
    sales = client.get("/expenses/archive/export.csv", headers=headers,
                       params={"kind": "sales"}).content.decode("utf-8")
    assert "Einkauf" not in sales
    foreign = client.get("/expenses/archive/export.csv",
                         headers=other_headers).content.decode("utf-8")
    assert "SUM" not in foreign
    assert client.get("/expenses/archive/export.csv", headers=headers,
                      params={"kind": "bogus"}).status_code == 422

    # The ZIP export still works and carries the same CSV inside.
    r = client.get("/expenses/archive/export.zip", headers=headers,
                   params={"kind": "purchase"})
    assert r.status_code == 200, r.text
    with zipfile.ZipFile(io.BytesIO(r.content)) as archive:
        inner = archive.read("rechnungen.csv").decode("utf-8")
    assert inner.startswith("\ufeffArt;Datum;") and "'=SUM(A1:A9)" in inner


# --- Admin print-problem actions ---------------------------------------------

def test_platform_retry_never_buys_second_stamp_or_reprints():
    p = print_actions.plan_action(
        {"tenant_id": "t", "category": "platform", "waiting_count": 2,
         "failed_jobs": 1}, "retry")
    assert p["action"] == "retry"
    assert p["buys_second_stamp"] is False
    assert p["reprints_fetched_label"] is False


def test_merchant_retry_downgrades_to_notify():
    p = print_actions.plan_action({"tenant_id": "t", "category": "merchant"}, "retry")
    assert p["action"] == "notify" and p["downgraded_from"] == "retry"


def test_unknown_action_and_missing_problem():
    with pytest.raises(ValueError):
        print_actions.plan_action({"tenant_id": "t"}, "close")
    with pytest.raises(ValueError):
        print_actions.plan_action(None, "retry")


def test_endpoint_merchant_retry_only_reminds(client, register, monkeypatch):
    from app.services import print_problems_service as problems
    from tests.test_internetmarke_balance import _auto_orders
    from tests.test_site_pages import _make_superadmin

    post, headers, tenant_id, (order_id,) = _auto_orders(client, register, monkeypatch)
    sent = []
    monkeypatch.setattr(problems.push_service, "notify_tenant",
                        lambda db, tid, title, body, url, tag: sent.append(tid) or 1)
    admin_headers, _ = register()
    _make_superadmin(admin_headers, client)

    # Balance problem = merchant category: retry must not buy or print,
    # it only reminds the merchant once more.
    r = client.post(f"/admin/print-problems/{tenant_id}/retry", headers=admin_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["action"] == "notify" and body["downgraded_from"] == "retry"
    assert body["status"] == "notified" and body["sent"] == 1
    assert len(sent) == 1

    # An explicit notify resets the mark and pushes exactly once more.
    r = client.post(f"/admin/print-problems/{tenant_id}/notify", headers=admin_headers)
    assert r.status_code == 200 and r.json()["sent"] == 1
    assert len(sent) == 2


def test_endpoint_platform_retry_only_kicks_catch_up(client, register, monkeypatch):
    from app.routers import internetmarke
    from tests.test_print_problems import _stuck_order
    from tests.test_site_pages import _make_superadmin

    post, headers, tenant_id, order_id = _stuck_order(
        client, register, monkeypatch,
        auto_error="Deutsche Post login refused: 401 (technical detail)")
    calls = []

    def fake_sweep(db, tenant_id=None, manual=False):
        calls.append((str(tenant_id), manual))
        return {"bought": 0, "waiting": 1, "wallet_cents": None, "error": None}

    monkeypatch.setattr(internetmarke, "run_balance_retries", fake_sweep)
    admin_headers, _ = register()
    _make_superadmin(admin_headers, client)

    r = client.post(f"/admin/print-problems/{tenant_id}/retry", headers=admin_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["action"] == "retry" and body["status"] == "retried"
    assert body["buys_second_stamp"] is False
    assert body["reprints_fetched_label"] is False
    # Exactly one catch-up sweep for this tenant, nothing else.
    assert calls == [(str(tenant_id), True)]


def test_endpoint_print_actions_admin_only_and_404(client, register):
    from tests.test_site_pages import _make_superadmin

    merchant_headers, _ = register()
    unknown = uuid.uuid4()
    for action in ("retry", "notify"):
        r = client.post(f"/admin/print-problems/{unknown}/{action}",
                        headers=merchant_headers)
        assert r.status_code in (401, 403)
    _make_superadmin(merchant_headers, client)
    for action in ("retry", "notify"):
        r = client.post(f"/admin/print-problems/{unknown}/{action}",
                        headers=merchant_headers)
        assert r.status_code == 404
