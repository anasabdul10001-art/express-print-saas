"""eBay messages as conversations (buyer_chat_service.py) and the AI help for them."""

import json
import re
import uuid
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

import httpx

from app.database import SessionLocal
from app.models.auto_ack import EbayAutoAck
from app.models.ebay_account import EbayAccount
from app.models.product import Product
from app.services import ai_reply_service, auto_ack_service, buyer_chat_service, ebay_extras_service

XMLNS = 'xmlns="urn:ebay:apis:eBLBaseComponents"'


def _connect(register, client, monkeypatch):
    headers, _ = register()
    tid = client.get("/auth/me", headers=headers).json()["tenant_id"]
    account_id = uuid.uuid4()
    with SessionLocal() as db:
        db.add(EbayAccount(id=account_id, tenant_id=tid, environment="PRODUCTION", status="CONNECTED", ebay_user_id="myshop"))
        db.commit()
    monkeypatch.setattr(ebay_extras_service.ebay_oauth_service, "get_valid_access_token", lambda a, d: "t")
    return headers, tid, account_id


def _msg(i, sender, day, text=None, to="myshop", subject="Frage", ext=True, replied=False, read=True):
    return {"id": str(i), "sender": sender, "to": to, "date": f"2026-12-{day:02d}T08:00:00.000Z", "text": text,
            "subject": subject, "ext": ext, "replied": replied, "read": read}


class FakeEbay:
    def __init__(self, inbox, sent=(), sent_fails=False, rtq=None):
        self.inbox, self.sent, self.sent_fails, self.rtq, self.out = list(inbox), list(sent), sent_fails, rtq, []

    def __call__(self, account, token, call, body):
        if call == "AddMemberMessageRTQ":
            if self.rtq:
                raise self.rtq
            self.out.append(body)
            return ET.fromstring(f"<R {XMLNS}/>")
        if "ReturnHeaders" in body:
            is_sent = "<FolderID>1</FolderID>" in body
            if is_sent and self.sent_fails:
                raise ValueError("no folder")
            rows = self.sent if is_sent else self.inbox
        else:
            ids = re.findall(r"<MessageID>(\w+)</MessageID>", body)
            assert len(ids) <= 10
            rows = [m for m in self.inbox + self.sent if m["id"] in ids]
        return ET.fromstring(f"<R {XMLNS}><Messages>" + "".join(
            # in the sent folder eBay gives the seller's own name as RecipientUserID
            f"<Message><MessageID>{m['id']}</MessageID><Sender>{m['sender']}</Sender><RecipientUserID>myshop</RecipientUserID>"
            + (f"<SendToName>{m['to']}</SendToName>" if m["to"] else "") +
            f"<Subject>{escape(m['subject'])}</Subject><ReceiveDate>{m['date']}</ReceiveDate><ItemID>111</ItemID>"
            f"<Replied>{str(m['replied']).lower()}</Replied><Read>{str(m['read']).lower()}</Read>"
            + (f"<Text>{escape(m['text'])}</Text>" if m["text"] else "")
            + (f"<ExternalMessageID>e{m['id']}</ExternalMessageID>" if m["ext"] else "") + "</Message>"
            for m in rows) + "</Messages></R>")


def _chats(client, headers):
    return client.get("/ebay/chats", headers=headers).json()


def test_messages_become_conversations(register, client, monkeypatch):
    headers, tid, account_id = _connect(register, client, monkeypatch)
    fake = FakeEbay(
        [_msg(1, "anna", 1, "Passt das?", subject="anna hat eine Nachricht gesendet zu Kabel #3 weiß #920154196490"),
         _msg(2, "eBay", 2, subject="Ihre Auszahlung"),
         _msg(3, "Anna", 5, "Und wann kommt es?", replied=True),
         _msg(4, "bert", 4, "Danke", replied=True),
         _msg(5, "shop2", 3, "Abholung gewählt", subject="Betreff: myshop hat eine Nachricht gesendet zu Spray #18522905"),
         _msg(6, "carl", 6, "Storno bitte", replied=True, read=False)],
        [_msg(7, "myshop", 2, "Ja, passt.", to="anna"),
         _msg(8, "myshop", 6, auto_ack_service.DEFAULT_TEXT.replace("\n\n", "\n"), to="carl")])
    monkeypatch.setattr(ebay_extras_service, "_trading", fake)
    with SessionLocal() as db:
        db.add(EbayAutoAck(tenant_id=tid, ebay_account_id=account_id, message_id="6", buyer="carl", status="sent"))
        db.commit()
    data = _chats(client, headers)
    chats = {c["partner"].lower(): c for c in data["chats"]}
    assert [c["partner"].lower() for c in data["chats"]] == ["carl", "anna", "bert", "shop2"]  # newest first
    assert [n["subject"] for n in data["notices"]] == ["Ihre Auszahlung"] and data["errors"] == []
    anna = chats["anna"]
    assert [(m["mine"], m["text"]) for m in anna["messages"]] == [
        (False, "Passt das?"), (True, "Ja, passt."), (False, "Und wann kommt es?")]
    assert anna["title"] == "Kabel #3 weiß" and anna["item_id"] == "920154196490" and anna["reply_to"] == "3"
    assert anna["open"] is False and chats["bert"]["open"] is False  # answered at eBay
    # only the automatic confirmation went out: still waiting for an answer
    assert chats["carl"]["open"] is True and chats["carl"]["messages"][-1]["auto"] is True
    assert chats["shop2"]["open"] is True and chats["shop2"]["own_purchase"] is True and anna["own_purchase"] is False
    # eBay's read flag: only carl's incoming message is unread
    assert chats["carl"]["unread"] is True and chats["carl"]["unread_count"] == 1
    assert anna["unread"] is False and anna["unread_count"] == 0 and chats["bert"]["unread"] is False
    assert data["ai_auto"] is False
    client.patch("/tenants/me/notifications", headers=headers, json={"ai_chat_enabled": True})
    assert _chats(client, headers)["ai_auto"] is True


def test_the_inbox_is_shown_without_the_sent_folder(register, client, monkeypatch):
    headers, _, _ = _connect(register, client, monkeypatch)
    monkeypatch.setattr(ebay_extras_service, "_trading", FakeEbay([_msg(i, f"b{i}", i, "Hallo") for i in range(1, 25)], sent_fails=True))
    data = _chats(client, headers)
    assert len(data["chats"]) == 24 and "Gesendete Nachrichten" in data["errors"][0]


def test_sent_messages_never_open_a_conversation_with_oneself(register, client, monkeypatch):
    headers, _, _ = _connect(register, client, monkeypatch)
    monkeypatch.setattr(ebay_extras_service, "_trading", FakeEbay(
        [_msg(1, "anna", 1, "Passt das?"), _msg(2, "umfrage@go.ebay.com", 2, subject="Wie war es?")],
        [_msg(3, "myshop", 3, "Ja", to=None, subject="Betreff: Anna hat eine Nachricht gesendet zu Kabel #920154196490"),
         _msg(4, "myshop", 4, "Hallo", to="myshop", subject="Rechnung")]))
    data = _chats(client, headers)
    assert [(c["partner"], len(c["messages"]), c["open"]) for c in data["chats"]] == [("anna", 2, False)]
    assert [n["subject"] for n in data["notices"]] == ["Wie war es?"]
    assert data["errors"] == ["1 gesendete Nachrichten ohne Empfängerangabe von eBay werden nicht angezeigt."]


def test_reply_goes_to_the_sender_ebay_names(register, client, monkeypatch):
    headers, _, account_id = _connect(register, client, monkeypatch)
    fake = FakeEbay([_msg(1, "anna", 1, "Passt das?"), _msg(2, "bert", 1, "Hi", ext=False), _msg(3, "eBay", 1)])
    monkeypatch.setattr(ebay_extras_service, "_trading", fake)

    def send(message_id="1", text="Ja <gern> & bald", use=headers, **extra):
        return client.post("/ebay/chats/reply", headers=use, json={"account_id": str(account_id), "message_id": message_id, "text": text, **extra})

    assert send().status_code == 200
    assert "<RecipientID>anna</RecipientID>" in fake.out[0] and "<ParentMessageID>e1</ParentMessageID>" in fake.out[0]
    assert "Ja &lt;gern&gt; &amp; bald" in fake.out[0] and "<DisplayToPublic>false</DisplayToPublic>" in fake.out[0]
    for mark in ("[BITTE ERGÄNZEN: Datum]", "[SENDUNGSNUMMER]", "[PLZ ORT]", "[E-MAIL]", "[Bitte Datum"):
        refused = send(text=f"Kommt am {mark}")
        assert refused.status_code == 422 and mark.split()[0].rstrip("]") in refused.json()["detail"], mark
    assert send(text="   ").status_code == 422 and send(text="x" * 2001).status_code == 422
    assert send("2").status_code == 502 and send("3").status_code == 502 and send("99").status_code == 502
    other, _ = register()
    assert send(use=other).status_code == 404  # another shop's account
    assert len(fake.out) == 1
    fake.rtq = httpx.ReadTimeout("slow")
    answer = send()
    assert answer.status_code == 504 and "prüfen" in answer.json()["detail"]


class _Resp:
    def __init__(self, content):
        self.content = content

    def raise_for_status(self):
        pass

    def json(self):
        return {"choices": [{"message": {"content": self.content}}]}


def test_assist_translates_every_message_and_drafts_the_answer(register, client, monkeypatch):
    headers, _ = register()
    body = {"messages": [{"mine": False, "text": "Ich bin Anna, max@x.de"}, {"mine": True, "text": "Hallo"},
                         {"mine": False, "text": "Wo ist mein Paket?"}], "partner": "Anna", "target": "ar"}
    assert client.post("/ebay/chats/assist", headers=headers, json=body).status_code == 503  # not switched on
    for name, value in (("groq_api_key", "g"), ("openrouter_api_key", "o"), ("ai_reply_enabled", True)):
        monkeypatch.setattr(ai_reply_service.settings, name, value)
    good = {"uebersetzungen": ["أ", "ب", "ج"], "antwort": "Guten Tag, …", "antwort_uebersetzung": "مرحبا"}
    seen, answers = [], {"groq": "```json\n" + json.dumps(good) + "\n```", "openrouter": json.dumps(good)}

    def fake_post(url, **k):
        seen.append((url, k["json"]))
        return _Resp(answers["groq" if "groq" in url else "openrouter"])

    monkeypatch.setattr(ai_reply_service.httpx, "post", fake_post)
    out = client.post("/ebay/chats/assist", headers=headers, json=body).json()
    assert out["translations"] == ["أ", "ب", "ج"] and out["reply"] == "Guten Tag, …" and out["reply_translation"] == "مرحبا"
    sent = seen[0][1]["messages"]
    assert "Anna" not in sent[1]["content"] and "max@x.de" not in sent[1]["content"] and "Arabisch" in sent[0]["content"]
    assert "Käufer und das Gegenüber" not in sent[0]["content"]

    # a missing translation must not shift the others: the next service is asked
    answers["groq"] = json.dumps(dict(good, uebersetzungen=["أ", "ب"]))
    assert client.post("/ebay/chats/assist", headers=headers, json=body).json()["provider"] == "openrouter"
    answers["openrouter"] = "kein JSON"
    assert client.post("/ebay/chats/assist", headers=headers, json=body).status_code == 503

    answers["groq"] = json.dumps({"uebersetzungen": ["أ", "ب", "ج"]})
    only = client.post("/ebay/chats/assist", headers=headers, json=dict(body, draft=False, own_purchase=True)).json()
    assert only["reply"] is None and '"antwort"' not in seen[-1][1]["messages"][0]["content"]
    assert "Verkäufer" in seen[-1][1]["messages"][1]["content"]
    assert client.post("/ebay/chats/assist", headers=headers, json=dict(body, messages=body["messages"] * 3)).status_code == 422


def _ai(monkeypatch, answer):
    """The AI service answers with this; returns the instructions it was given."""
    for name, value in (("groq_api_key", "g"), ("openrouter_api_key", ""), ("ai_reply_enabled", True)):
        monkeypatch.setattr(ai_reply_service.settings, name, value)
    seen = []

    def fake_post(url, **k):
        seen.append(k["json"]["messages"][0]["content"])
        return _Resp(json.dumps(answer))

    monkeypatch.setattr(ai_reply_service.httpx, "post", fake_post)
    return seen


def test_nothing_is_translated_unless_a_language_is_chosen(register, client, monkeypatch):
    headers, _ = register()
    seen = _ai(monkeypatch, {"antwort": "Guten Tag, gern."})
    body = {"messages": [{"mine": False, "text": "Wo ist mein Paket?"}]}
    out = client.post("/ebay/chats/assist", headers=headers, json=body).json()
    assert out["reply"] == "Guten Tag, gern." and out["translations"] == [] and out["reply_translation"] is None
    assert out["reply_language"] == "de" and "Deutsch" in seen[0]
    assert "uebersetz" not in seen[0] and "{" not in seen[0] and "None" not in seen[0]
    # neither a language nor a draft: there is nothing to send to the AI service
    assert client.post("/ebay/chats/assist", headers=headers, json=dict(body, draft=False)).status_code == 422
    assert client.post("/ebay/chats/assist", headers=headers, json=dict(body, target="xx")).status_code == 503
    assert len(seen) == 1


def test_the_answer_is_written_in_the_language_of_the_ebay_site(register, client, monkeypatch):
    headers, _, account_id = _connect(register, client, monkeypatch)
    monkeypatch.setattr(buyer_chat_service, "_item_language", {})
    seen, asked = _ai(monkeypatch, {"antwort": "Hello, sure."}), []
    sites = {"1": "US", "2": "France", "3": "Germany", "4": "Sweden", "5": None}

    def trading(account, token, call, body):
        item = re.search(r"<ItemID>(\d+)</ItemID>", body)[1]
        asked.append((call, item))
        if item == "6":
            raise ValueError("item gone")
        site = f"<Site>{sites[item]}</Site>" if sites[item] else ""
        return ET.fromstring(f"<R {XMLNS}><Item>{site}</Item></R>")

    monkeypatch.setattr(ebay_extras_service, "_trading", trading)

    def language(item, use=headers, **extra):
        body = {"messages": [{"mine": False, "text": "Hi"}], "account_id": str(account_id), "item_id": item, **extra}
        return client.post("/ebay/chats/assist", headers=use, json=body).json()["reply_language"]

    assert [language(i) for i in ("1", "2", "3", "4", "5", "6", None)] == ["en", "fr", "de", "de", "de", "de", "de"]
    assert "Englisch" in seen[0] and "Kind regards" in seen[0] and "Viele Grüße" not in seen[0]
    assert language("1") == "en" and asked.count(("GetItem", "1")) == 1  # asked once per item
    other, _ = register()
    assert language("2", use=other) == "de"  # another shop's account is not used
    assert {m["language"] for m in buyer_chat_service.ebay_markets.MARKETS.values()} <= set(ai_reply_service.REPLY_LANGUAGES)


def test_a_conversation_shows_the_picture_of_the_own_product(register, client, monkeypatch):
    headers, tid, _ = _connect(register, client, monkeypatch)
    other, _ = register()
    monkeypatch.setattr(ebay_extras_service, "_trading", FakeEbay([_msg(1, "anna", 1, "Passt das?")]))
    for who, picture in ((other, "https://example.com/other.jpg"), (headers, "https://example.com/own.jpg")):
        assert _chats(client, headers)["chats"][0]["image"] is None
        product = client.post("/products", headers=who, json={"sku": "K", "title": "Kabel", "selling_price": 5,
                                                              "stock_quantity": 1, "image_url": picture}).json()
        with SessionLocal() as db:
            db.get(Product, uuid.UUID(product["id"])).ebay_item_id = "111"
            db.commit()
    assert _chats(client, headers)["chats"][0]["image"] == "https://example.com/own.jpg"


def test_verlauf_and_message_buyer_use_the_thread(client, register, monkeypatch):
    headers, tid, account_id = _connect(register, client, monkeypatch)
    fake = FakeEbay([_msg(1, "buyer1", 10, "Wo ist mein Paket?")])
    monkeypatch.setattr(ebay_extras_service, "_trading", fake)
    monkeypatch.setattr(buyer_chat_service.ebay_oauth_service, "get_valid_access_token", lambda a, d: "t")
    got = client.get(f"/ebay/returns/{account_id}/verlauf", params={"buyer": "Buyer1"}, headers=headers)
    assert got.status_code == 200, got.text
    assert [m["text"] for m in got.json()["messages"]] == ["Wo ist mein Paket?"]
    assert got.json()["can_reply"] is True
    sent = client.post(f"/ebay/returns/{account_id}/buyer-message", headers=headers,
                       json={"buyer": "buyer1", "text": "Es ist unterwegs."})
    assert sent.status_code == 200, sent.text
    assert any("Es ist unterwegs." in body for body in fake.out)
    missing = client.post(f"/ebay/returns/{account_id}/buyer-message", headers=headers,
                          json={"buyer": "nobody", "text": "Hallo"})
    assert missing.status_code == 502


def test_returns_page_has_replacement_verlauf_and_block():
    page = open("frontend/app/ebay-tools.html", encoding="utf-8").read()
    for text in ("Ersatzartikel verschicken", "Verlauf", "Nachricht senden", "Käufer blockieren",
                 "bmgt/BuyerBlock", "/verlauf?buyer=", "/buyer-message", "/replacements"):
        assert text in page


def test_revise_applies_the_sellers_instruction_to_the_draft(register, client, monkeypatch):
    headers, _ = register()
    body = {"draft": "Guten Tag, Ihr Paket ist unterwegs. Viele Grüße",
            "instruction": "ضيف: يوصل يوم الاثنين، وشيل Anna", "partner": "Anna", "target": "ar"}
    assert client.post("/ebay/chats/revise", headers=headers, json=body).status_code == 503  # not switched on
    for name, value in (("groq_api_key", "g"), ("openrouter_api_key", ""), ("ai_reply_enabled", True)):
        monkeypatch.setattr(ai_reply_service.settings, name, value)
    seen = []

    def fake_post(url, **k):
        seen.append(k["json"])
        return _Resp(json.dumps({"antwort": "Guten Tag, Ihr Paket kommt am Montag. Viele Grüße",
                                 "antwort_uebersetzung": "مرحبا، طردك يوصل الاثنين"}))

    monkeypatch.setattr(ai_reply_service.httpx, "post", fake_post)
    out = client.post("/ebay/chats/revise", headers=headers, json=body).json()
    assert out["reply"].endswith("Viele Grüße") and out["reply_translation"]
    sent = seen[0]["messages"]
    assert "Anna" not in sent[1]["content"] and "الاثنين" in sent[1]["content"]  # name masked, instruction kept
    assert "Erfinde keine Tatsachen" in sent[0]["content"]
    assert client.post("/ebay/chats/revise", headers=headers,
                       json=dict(body, instruction="")).status_code == 422
