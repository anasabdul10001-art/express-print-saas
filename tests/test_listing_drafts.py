"""Saved listing drafts ("Entwürfe"): kept in NettoDesk, never sent to eBay."""
import uuid

from tests.test_ebay_create_listing import _body, _seller, ebay  # noqa: F401  (fixture)

FORM = {"title": "OTG Adapter", "description": "", "price": "", "picture_urls": "https://i.ebayimg.com/a.jpg\nhttps://x/b.jpg",
        "when": "plan", "schedule_date": "2026-12-20", "schedule_time": "17:00", "categories": [{"value": "1", "text": "1 – A"}]}


def test_save_list_open_update_delete(client, register, ebay):  # noqa: F811
    headers, _ = _seller(client, register)
    d = client.post("/ebay/new-listing/drafts", headers=headers, json={"data": FORM}).json()
    assert d["title"] == "OTG Adapter" and d["picture_url"] == "https://i.ebayimg.com/a.jpg"
    assert [x["id"] for x in client.get("/ebay/new-listing/drafts", headers=headers).json()] == [d["id"]]
    assert client.get(f"/ebay/new-listing/drafts/{d['id']}", headers=headers).json()["data"] == FORM
    r = client.put(f"/ebay/new-listing/drafts/{d['id']}", headers=headers, json={"data": {**FORM, "title": ""}})
    assert r.json()["title"] == ""  # an unfinished draft is fine
    assert client.delete(f"/ebay/new-listing/drafts/{d['id']}", headers=headers).status_code == 200
    assert client.get("/ebay/new-listing/drafts", headers=headers).json() == []
    assert ebay.calls == []


def test_other_sellers_never_see_or_change_a_draft(client, register, ebay):  # noqa: F811
    headers, _ = _seller(client, register)
    d = client.post("/ebay/new-listing/drafts", headers=headers, json={"data": FORM}).json()
    other, _ = register()
    assert client.get("/ebay/new-listing/drafts", headers=other).json() == []
    assert client.get(f"/ebay/new-listing/drafts/{d['id']}", headers=other).status_code == 404
    assert client.put(f"/ebay/new-listing/drafts/{d['id']}", headers=other, json={"data": {}}).status_code == 404
    assert client.delete(f"/ebay/new-listing/drafts/{d['id']}", headers=other).status_code == 404
    assert len(client.get("/ebay/new-listing/drafts", headers=headers).json()) == 1


def test_too_big_draft_is_refused(client, register, ebay):  # noqa: F811
    headers, _ = _seller(client, register)
    r = client.post("/ebay/new-listing/drafts", headers=headers, json={"data": {"description": "x" * 200_001}})
    assert r.status_code == 422


def test_publishing_removes_the_draft_only_when_ebay_took_it(client, register, ebay):  # noqa: F811
    headers, account_id = _seller(client, register)
    d = client.post("/ebay/new-listing/drafts", headers=headers, json={"data": FORM}).json()
    ebay.response = ebay.response.__class__(200, text='<R xmlns="urn:ebay:apis:eBLBaseComponents"><Ack>Failure</Ack>'
                                                      '<Errors><LongMessage>x</LongMessage><SeverityCode>Error</SeverityCode></Errors></R>')
    client.post("/ebay/new-listing/publish", headers=headers, json=_body(account_id, confirm=True, listing_draft_id=d["id"]))
    assert len(client.get("/ebay/new-listing/drafts", headers=headers).json()) == 1
    from tests.test_ebay_create_listing import _reply
    ebay.response = _reply()
    r = client.post("/ebay/new-listing/publish", headers=headers, json=_body(account_id, confirm=True, listing_draft_id=d["id"]))
    assert r.json()["ok"] and client.get("/ebay/new-listing/drafts", headers=headers).json() == []


def test_publishing_with_someone_elses_draft_id_deletes_nothing(client, register, ebay):  # noqa: F811
    owner, _ = _seller(client, register)
    d = client.post("/ebay/new-listing/drafts", headers=owner, json={"data": FORM}).json()
    other, account_id = _seller(client, register)
    client.post("/ebay/new-listing/publish", headers=other, json=_body(account_id, confirm=True, listing_draft_id=d["id"]))
    assert len(client.get("/ebay/new-listing/drafts", headers=owner).json()) == 1
    assert client.get(f"/ebay/new-listing/drafts/{uuid.uuid4()}", headers=owner).status_code == 404
