"""eBay extras (policies, traffic, cases, messages) and AI reply suggestions."""

import re
import uuid
import xml.etree.ElementTree as ET

from app.database import SessionLocal
from app.models.ebay_account import EbayAccount
from app.services import ai_reply_service, ebay_extras_service


class _Resp:
    def __init__(self, data=None, status=200, text=""):
        self._d, self.status_code, self.text = data, status, text or ""

    def json(self):
        return self._d

    def raise_for_status(self):
        if self.status_code != 200:
            import httpx
            raise httpx.HTTPError("boom")


def _connect(register, client, monkeypatch):
    headers, _ = register()
    tid = client.get("/auth/me", headers=headers).json()["tenant_id"]
    with SessionLocal() as db:
        db.add(EbayAccount(id=uuid.uuid4(), tenant_id=tid, environment="PRODUCTION", status="CONNECTED", ebay_user_id="shop"))
        db.commit()
    monkeypatch.setattr(ebay_extras_service.ebay_oauth_service, "get_valid_access_token", lambda a, d: "t")
    return headers


def test_shipping_policies_and_traffic(register, client, monkeypatch):
    headers = _connect(register, client, monkeypatch)

    def fake_get(url, **k):
        if "fulfillment_policy" in url:
            return _Resp({"fulfillmentPolicies": [{"name": "Standard", "handlingTime": {"value": 1},
                          "shippingOptions": [{"shippingServices": [{"shippingServiceCode": "DE_DHLPaket", "shippingCost": {"value": "3.99"}}]}]}]})
        return _Resp({"header": {"metrics": [{"metric": "LISTING_VIEWS_TOTAL"}, {"metric": "TRANSACTION"}]},
                      "records": [{"dimensionValues": [{"value": "111"}], "metricValues": [{"value": 50}, {"value": 2}]}]})

    monkeypatch.setattr(ebay_extras_service.httpx, "get", fake_get)
    pol = client.get("/ebay/shipping-policies", headers=headers).json()
    assert pol["accounts"][0]["policies"][0]["services"][0]["service"] == "DE_DHLPaket"
    tr = client.get("/ebay/traffic", headers=headers).json()
    assert tr["accounts"][0]["listings"][0] == {"item_id": "111", "views": 50, "sales": 2, "conversion": None}


def test_an_account_without_shipping_templates_is_not_an_error(register, client, monkeypatch):
    headers = _connect(register, client, monkeypatch)
    answer = {"text": '{"errors":[{"errorId":20403,"domain":"API_ACCOUNT","longMessage":"User is not eligible for Business Policy."}]}'}
    monkeypatch.setattr(ebay_extras_service.httpx, "get", lambda url, **k: _Resp(status=400, text=answer["text"]))
    response = client.get("/ebay/shipping-policies", headers=headers)
    assert response.status_code == 200
    assert response.json() == {"accounts": [{"account": "shop", "policies": [], "uses_policies": False}], "errors": []}
    answer["text"] = '{"errors":[{"errorId":20404}]}'  # anything else is still reported
    assert client.get("/ebay/shipping-policies", headers=headers).status_code == 502


def test_cases_collects_all_types_and_tolerates_failures(register, client, monkeypatch):
    headers = _connect(register, client, monkeypatch)

    def fake_get(url, **k):
        if "cancellation/search" in url:
            return _Resp({"cancellations": [{"cancelId": "C1", "cancelState": "OPEN", "buyerLoginName": "b1"}]})
        if "payment_dispute" in url:
            return _Resp({"paymentDisputeSummaries": [{"paymentDisputeId": "D1", "paymentDisputeStatus": "OPEN"}]})
        return _Resp(status=403, text="no scope")

    monkeypatch.setattr(ebay_extras_service.httpx, "get", fake_get)
    out = client.get("/ebay/cases", headers=headers).json()
    assert sorted(i["type"] for i in out["items"]) == ["cancellation", "dispute"]
    assert len(out["errors"]) == 1


def test_mask_personal_data():
    masked = ai_reply_service.mask_personal_data(
        "Hallo, ich bin Max Mustermann, Hauptstraße 12, 04720 Döbeln, mail max@x.de, Tel +49 170 1234567", ["Max Mustermann"])
    for secret in ("Max", "Mustermann", "Hauptstraße", "04720", "max@x.de", "1234567"):
        assert secret not in masked


def test_suggest_reply_falls_through_providers(register, client, monkeypatch):
    headers = _connect(register, client, monkeypatch)
    no_key = client.post("/ebay/suggest-reply", headers=headers, json={"message": "Wo ist mein Paket?"})
    assert no_key.status_code == 503

    monkeypatch.setattr(ai_reply_service.settings, "groq_api_key", "g")
    monkeypatch.setattr(ai_reply_service.settings, "openrouter_api_key", "o")
    # keys alone are not enough: the drafts are off until switched on
    assert client.post("/ebay/suggest-reply", headers=headers, json={"message": "Hallo"}).status_code == 503
    monkeypatch.setattr(ai_reply_service.settings, "ai_reply_enabled", True)
    seen = []

    def fake_post(url, **k):
        seen.append((url, str(k.get("json"))))
        if "groq" in url:
            return _Resp(status=429)
        return _Resp({"choices": [{"message": {"content": "Guten Tag, ich sehe nach."}}]})

    monkeypatch.setattr(ai_reply_service.httpx, "post", fake_post)
    out = client.post("/ebay/suggest-reply", headers=headers,
                      json={"message": "Schreib an max@x.de", "buyer_name": "Max Muster"}).json()
    assert out == {"reply": "Guten Tag, ich sehe nach.", "provider": "openrouter", "sent_text": "Schreib an [E-MAIL]"}
    assert "'data_collection': 'deny'" in seen[-1][1]
    assert all("max@x.de" not in body for _, body in seen)


def test_subscription_raw_shows_ebays_answer_for_each_case(register, client, monkeypatch):
    headers = _connect(register, client, monkeypatch)
    sub = {"subscriptions": [{"subscriptionType": "BASIC", "status": "ACTIVE", "marketplaceId": "EBAY_DE"}]}
    monkeypatch.setattr(ebay_extras_service.httpx, "get", lambda url, **k: _Resp(sub))
    r = client.get("/ebay/subscription-raw", headers=headers).json()
    assert r[0]["ok"] is True and r[0]["data"]["subscriptions"][0]["status"] == "ACTIVE"
    # an account without a subscription / missing scope: eBay's error text comes back, no crash
    monkeypatch.setattr(ebay_extras_service.httpx, "get", lambda url, **k: _Resp(status=404, text="no subscription"))
    r = client.get("/ebay/subscription-raw", headers=headers).json()
    assert r[0]["ok"] is False and r[0]["http_status"] == 404 and "no subscription" in r[0]["error"]


def test_mask_cuts_signature_and_numbers():
    masked = ai_reply_service.mask_personal_data(
        "Hallo Frau Schulz, ich heiße Erika Beispiel. Wo bleibt Bestellung 05-15486-11749 "
        "(A0064CF4DB0000000161)?\n\nViele Grüße\nErika Beispiel\nBeispieldorf")
    for secret in ("Schulz", "Erika", "Beispiel", "15486", "A0064CF4"):
        assert secret not in masked
    assert "Wo bleibt Bestellung" in masked


def test_mask_keeps_dates_but_no_phone_numbers():
    mask = ai_reply_service.mask_personal_data
    for text in ("Heute ist schon der 19.11.2026", "Am 19. 11. 2026 um 14:30 Uhr", "vom 15.11. - 20.11. im Urlaub",
                 "Heute ist schon der 19.11.2026\n\nAntwort bitte"):
        assert mask(text) == text
    assert mask("am 19.11.2026 0151 2345678") == "am 19.11.2026 [TELEFON]"
    for number in ("0151 23456789", "06.12.20.11.05", "030/12.11.2034", "01.12.-3456789", "+49 170 12.11.2034", "19.05.1985"):
        assert mask(f"Tel {number}") == "Tel [TELEFON]", number


def test_mask_keeps_a_question_that_follows_a_greeting_word():
    text = "Viele Grüße aus dem Urlaub, passt das Kabel an mein Handy?"
    assert ai_reply_service.mask_personal_data(text) == text


def test_suggest_reply_sends_only_the_message_and_rejects_html(register, client, monkeypatch):
    headers = _connect(register, client, monkeypatch)
    monkeypatch.setattr(ai_reply_service.settings, "groq_api_key", "g")
    monkeypatch.setattr(ai_reply_service.settings, "ai_reply_enabled", True)
    bodies = []

    def fake_post(url, **k):
        bodies.append(k["json"]["messages"][1]["content"])
        return _Resp({"choices": [{"message": {"content": "Guten Tag, [BITTE ERGÄNZEN: Status]"}}]})

    monkeypatch.setattr(ai_reply_service.httpx, "post", fake_post)
    client.post("/ebay/suggest-reply", headers=headers, json={"message": "Wo ist mein Paket?"})
    assert bodies == ["Nachricht des Käufers:\nWo ist mein Paket?\n\nSchreibe die Antwort."]
    html = client.post("/ebay/suggest-reply", headers=headers, json={"message": "<html><body>x</body></html>"})
    assert html.status_code == 422 and len(bodies) == 1


def test_messages_are_fetched_in_batches_of_ten_without_html(register, client, monkeypatch):
    headers = _connect(register, client, monkeypatch)
    batches = []

    def fake_trading(account, token, call, body):
        if "ReturnHeaders" in body:
            inner = "".join(f"<Message><MessageID>{i}</MessageID></Message>" for i in range(25))
        else:
            ids = re.findall(r"<MessageID>(\d+)</MessageID>", body)
            batches.append(len(ids))
            inner = "".join(f"<Message><MessageID>{i}</MessageID><Content>&lt;html&gt;</Content></Message>" for i in ids)
        return ET.fromstring(f'<R xmlns="urn:ebay:apis:eBLBaseComponents"><Messages>{inner}</Messages></R>')

    monkeypatch.setattr(ebay_extras_service, "_trading", fake_trading)
    items = client.get("/ebay/messages", headers=headers).json()["items"]
    assert batches == [10, 10]
    assert len(items) == 20 and all(m["text"] is None for m in items)


def test_messages_come_newest_first_across_batches_and_accounts(register, client, monkeypatch):
    headers = _connect(register, client, monkeypatch)
    tid = client.get("/auth/me", headers=headers).json()["tenant_id"]
    with SessionLocal() as db:
        db.add(EbayAccount(id=uuid.uuid4(), tenant_id=tid, environment="PRODUCTION", status="CONNECTED", ebay_user_id="zweiter"))
        db.commit()

    def message(i):
        return f"<Message><MessageID>{i}</MessageID><ReceiveDate>2026-12-{i:02d}T08:00:00.000Z</ReceiveDate></Message>"

    def fake_trading(account, token, call, body):
        if "ReturnHeaders" in body:  # oldest first: the limit of 20 must still keep the newest
            ids = range(2, 28, 2) if account.ebay_user_id == "zweiter" else range(1, 29)
        else:  # eBay's own order inside a batch
            ids = sorted(int(i) for i in re.findall(r"<MessageID>(\d+)</MessageID>", body))
        return ET.fromstring('<R xmlns="urn:ebay:apis:eBLBaseComponents"><Messages>'
                             + "".join(map(message, ids)) + "</Messages></R>")

    monkeypatch.setattr(ebay_extras_service, "_trading", fake_trading)
    items = client.get("/ebay/messages", headers=headers).json()["items"]
    dates = [m["date"] for m in items]
    assert dates == sorted(dates, reverse=True)
    assert [m["id"] for m in items if m["account"] == "shop"] == [str(i) for i in range(28, 8, -1)]


def test_typed_text_takes_only_what_the_member_wrote():
    mail = ('<!DOCTYPE html><html><body><table><tr><td>Hallo Verkäufername</td></tr></table>'
            '<div id="UserInputtedText">Wo ist mein Paket?<br/><div>Passt es für M&#252;ller&nbsp;Handy?</div></div>'
            '<div id="ReferenceId">Referenz 123, Max Beispiel</div></body></html>')
    assert ebay_extras_service.typed_text(mail) == "Wo ist mein Paket?\nPasst es für Müller Handy?"


def test_typed_text_gives_nothing_for_system_empty_or_broken_mails():
    assert ebay_extras_service.typed_text("<html><body><div>Ihre Rechnung, Max Beispiel</div></body></html>") is None
    assert ebay_extras_service.typed_text('<html><div id="UserInputtedText"> </div></html>') is None
    assert ebay_extras_service.typed_text('<html><div id="UserInputtedText">offen<div>Max</html>') is None
    assert ebay_extras_service.typed_text(None) is None
    assert ebay_extras_service.typed_text("Passt das Kabel?") == "Passt das Kabel?"


def test_translate_masks_data_and_asks_for_the_chosen_language(register, client, monkeypatch):
    headers = _connect(register, client, monkeypatch)
    body = {"text": "Guten Abend, falscher Artikel. Bitte an max@x.de schreiben.", "buyer_name": "Max Muster"}
    # off until switched on, like the reply drafts
    assert client.post("/ebay/translate", headers=headers, json=body).status_code == 503
    monkeypatch.setattr(ai_reply_service.settings, "groq_api_key", "g")
    monkeypatch.setattr(ai_reply_service.settings, "ai_reply_enabled", True)
    seen = []

    def fake_post(url, **k):
        seen.append(k["json"])
        return _Resp({"choices": [{"message": {"content": "مساء الخير، المنتج غلط."}}]})

    monkeypatch.setattr(ai_reply_service.httpx, "post", fake_post)
    out = client.post("/ebay/translate", headers=headers, json=body).json()
    assert out["translation"] == "مساء الخير، المنتج غلط." and out["target"] == "ar" and out["provider"] == "groq"
    assert "[E-MAIL]" in out["sent_text"] and "max@x.de" not in str(seen)
    assert "Arabisch" in seen[0]["messages"][0]["content"]

    tr = client.post("/ebay/translate", headers=headers, json=dict(body, target="tr")).json()
    assert tr["target"] == "tr" and "Türkisch" in seen[-1]["messages"][0]["content"]
    assert client.post("/ebay/translate", headers=headers, json=dict(body, target="xx")).status_code == 503
    assert client.post("/ebay/translate", headers=headers, json={"text": "<html><body>x</body></html>"}).status_code == 422


def test_empty_ai_answer_falls_through_to_the_next_provider(register, client, monkeypatch):
    headers = _connect(register, client, monkeypatch)
    monkeypatch.setattr(ai_reply_service.settings, "groq_api_key", "g")
    monkeypatch.setattr(ai_reply_service.settings, "openrouter_api_key", "o")
    monkeypatch.setattr(ai_reply_service.settings, "ai_reply_enabled", True)

    def fake_post(url, **k):
        content = "" if "groq" in url else "Hello"
        return _Resp({"choices": [{"message": {"content": content}}]})

    monkeypatch.setattr(ai_reply_service.httpx, "post", fake_post)
    out = client.post("/ebay/translate", headers=headers, json={"text": "Hallo", "target": "en"}).json()
    assert out["translation"] == "Hello" and out["provider"] == "openrouter"
