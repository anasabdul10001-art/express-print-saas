"""Deleting a conversation (buyer_chat_service.delete_messages): DeleteMyMessages
in batches of 10, and eBay's refusal is surfaced instead of hidden."""

import xml.etree.ElementTree as ET

import pytest

from app.services import buyer_chat_service, ebay_extras_service

NS = 'xmlns="urn:ebay:apis:eBLBaseComponents"'


def _root(ack, message=None):
    errors = f"<Errors><LongMessage>{message}</LongMessage></Errors>" if message else ""
    return ET.fromstring(f"<DeleteMyMessagesResponse {NS}><Ack>{ack}</Ack>{errors}</DeleteMyMessagesResponse>")


def test_delete_batches_of_ten_and_dedupes(monkeypatch):
    calls = []
    monkeypatch.setattr(buyer_chat_service.ebay_oauth_service, "get_valid_access_token",
                        lambda account, db: "token")
    monkeypatch.setattr(ebay_extras_service, "_trading",
                        lambda account, token, call, body: calls.append((call, body)) or _root("Success"))
    ids = [str(i) for i in range(23)] + ["0", " 1 ", ""]
    assert buyer_chat_service.delete_messages(object(), None, ids) == 23
    assert [call for call, _ in calls] == ["DeleteMyMessages"] * 3
    assert [body.count("<MessageID>") for _, body in calls] == [10, 10, 3]


def test_delete_partial_failure_raises_ebays_reason(monkeypatch):
    monkeypatch.setattr(buyer_chat_service.ebay_oauth_service, "get_valid_access_token",
                        lambda account, db: "token")
    monkeypatch.setattr(ebay_extras_service, "_trading",
                        lambda account, token, call, body: _root("PartialFailure", "Message not found"))
    with pytest.raises(ValueError, match="Message not found"):
        buyer_chat_service.delete_messages(object(), None, ["1"])


def test_delete_without_ids_raises():
    with pytest.raises(ValueError):
        buyer_chat_service.delete_messages(object(), None, ["", "  "])
