"""Automatic public replies to positive feedback from eBay buyers (feedback_reply_service.py)."""

import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import UUID

import pytest

from app.database import SessionLocal
from app.models.ebay_account import EbayAccount
from app.services import feedback_reply_service as svc


@pytest.fixture(autouse=True)
def _forget():
    for store in (svc._last_run, svc._failed, svc._answered):
        store.clear()


def _entry(number, buyer, kind="Positive", comment="Alles gut", answer=None, days_ago=3):
    written = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    response = f"<FeedbackResponse>{answer}</FeedbackResponse>" if answer else ""
    return (f"<FeedbackDetail><CommentingUser>{buyer}</CommentingUser><CommentText>{comment}</CommentText>"
            f"<CommentTime>{written}</CommentTime><CommentType>{kind}</CommentType><FeedbackID>{number}</FeedbackID>"
            f"<ItemTitle>Kabel</ItemTitle>{response}</FeedbackDetail>")


def _trading(calls, entries, refuse=()):
    def trading(account, token, call, body):
        calls.append((call, body))
        if call == "GetFeedback":
            return ET.fromstring(
                '<GetFeedbackResponse xmlns="urn:ebay:apis:eBLBaseComponents"><Ack>Success</Ack><FeedbackDetailArray>'
                + "".join(entries) + "</FeedbackDetailArray><PaginationResult><TotalNumberOfPages>1</TotalNumberOfPages>"
                "</PaginationResult></GetFeedbackResponse>")
        if any(f"<FeedbackID>{number}</FeedbackID>" in body for number in refuse):
            raise ValueError("refused")
        return ET.fromstring('<RespondToFeedbackResponse xmlns="urn:ebay:apis:eBLBaseComponents"><Ack>Success</Ack>'
                             "</RespondToFeedbackResponse>")
    return trading


ENTRIES = [_entry(1, "happy"), _entry(2, "answered", answer="Danke!"), _entry(3, "so_so", "Neutral", "Ton schlecht"),
           _entry(4, "angry", "Negative", "Kaputt"), _entry(5, "long_ago", days_ago=120)]


def _seller(client, register):
    headers, _ = register()
    tenant_id = UUID(client.get("/tenants/me", headers=headers).json()["id"])
    with SessionLocal() as db:
        db.add(EbayAccount(tenant_id=tenant_id, ebay_user_id="myshop", status="CONNECTED", environment="PRODUCTION"))
        db.commit()
    return headers


def _run(calls, entries=ENTRIES, refuse=()):
    with patch("app.services.ebay_oauth_service.get_valid_access_token", return_value="tok"), \
            patch("app.services.ebay_extras_service._trading", side_effect=_trading(calls, entries, refuse)), \
            SessionLocal() as db:
        return svc.run_due(db)


def _sent(calls):
    return [body for call, body in calls if call == "RespondToFeedback"]


def test_off_by_default(client, register):
    headers = _seller(client, register)
    assert client.get("/tenants/me", headers=headers).json()["auto_feedback_reply_enabled"] is False
    calls = []
    assert _run(calls) == [] and calls == []


def test_only_recent_positive_unanswered_feedback_gets_one_reply(client, register):
    headers = _seller(client, register)
    client.patch("/tenants/me/notifications", headers=headers,
                 json={"auto_feedback_reply_enabled": True, "auto_feedback_reply_text": "Danke & bis bald!"})
    calls = []
    assert _run(calls)[0]["sent"] == 1
    sent = _sent(calls)
    assert len(sent) == 1 and "<FeedbackID>1</FeedbackID>" in sent[0] and "<TargetUserID>happy</TargetUserID>" in sent[0]
    assert "<ResponseType>Reply</ResponseType>" in sent[0]
    assert "<ResponseText>Danke &amp; bis bald!</ResponseText>" in sent[0]

    svc._last_run.clear()  # an hour later, eBay's list still without the reply
    calls.clear()
    assert _run(calls)[0]["sent"] == 0
    assert _sent(calls) == []


def test_refused_reply_does_not_stop_the_others_and_waits_a_day(client, register):
    headers = _seller(client, register)
    client.patch("/tenants/me/notifications", headers=headers, json={"auto_feedback_reply_enabled": True})
    calls, entries = [], [_entry(1, "a"), _entry(2, "b")]
    result = _run(calls, entries, refuse=(1,))[0]
    assert (result["sent"], result["failed"]) == (1, 1)
    svc._last_run.clear()
    calls.clear()
    _run(calls, entries)
    assert _sent(calls) == []


def test_preview_only_reads_and_shows_the_text_that_would_be_sent(client, register):
    headers = _seller(client, register)
    calls = []
    with patch("app.services.ebay_oauth_service.get_valid_access_token", return_value="tok"), \
            patch("app.services.ebay_extras_service._trading", side_effect=_trading(calls, ENTRIES)):
        data = client.post("/ebay/feedback/replies/preview", headers=headers, json={"text": "A\n\nB"}).json()
    assert _sent(calls) == []
    account = data["accounts"][0]
    assert [d["buyer"] for d in account["due"]] == ["happy"]
    assert account["due"][0]["reply"] == svc.text_for("1", "A\nB") and account["due"][0]["reply"] in ("A", "B")
    assert [d["buyer"] for d in account["personal"]] == ["so_so", "angry"]
    assert client.post("/ebay/feedback/replies/preview", json={}).status_code in (401, 403)


def test_texts_rotate_and_fall_back_to_the_defaults(client, register):
    assert svc.texts(" \n ") == list(svc.DEFAULT_TEXTS)
    assert {svc.text_for(str(n), None) for n in range(50)} == set(svc.DEFAULT_TEXTS)
    assert all(len(t) <= svc.MAX_TEXT for t in svc.DEFAULT_TEXTS)
    html = open("frontend/app/settings.html", encoding="utf-8").read()
    assert all(t in html for t in svc.DEFAULT_TEXTS)  # the form shows the same texts


def test_a_line_longer_than_ebay_allows_is_refused(client, register):
    headers = _seller(client, register)
    for text, status in (("x" * 501, 422), ("x" * 500 + "\n" + "y" * 500, 200)):
        assert client.patch("/tenants/me/notifications", headers=headers,
                            json={"auto_feedback_reply_text": text}).status_code == status
