"""Incoming buyer price offers. eBay is always faked: no offer is ever really answered."""
import xml.etree.ElementTree as ET

import pytest

from app.database import SessionLocal
from app.models.ebay_account import EbayAccount
from app.services import ebay_best_offer_service as bo
from app.services import ebay_extras_service, ebay_oauth_service

NS = 'xmlns="urn:ebay:apis:eBLBaseComponents"'
ITEM = "920317219721"

LIST_XML = f"""<GetBestOffersResponse {NS}><Ack>Success</Ack>
<ItemBestOffersArray>
 <ItemBestOffers><Role>Seller</Role>
  <Item><ItemID>{ITEM}</ItemID><BuyItNowPrice currencyID="EUR">3.79</BuyItNowPrice></Item>
  <BestOfferArray>
   <BestOffer><BestOfferCodeType>BuyerBestOffer</BestOfferCodeType><BestOfferID>111</BestOfferID>
    <Buyer><UserID>kaeufer1</UserID><FeedbackScore>42</FeedbackScore></Buyer>
    <BuyerMessage>Geht das günstiger?</BuyerMessage>
    <ExpirationTime>2027-01-03T11:00:00.000Z</ExpirationTime>
    <Price currencyID="EUR">3.00</Price><Quantity>1</Quantity><Status>Active</Status></BestOffer>
   <BestOffer><BestOfferCodeType>SellerCounterOffer</BestOfferCodeType><BestOfferID>112</BestOfferID>
    <Buyer><UserID>kaeufer2</UserID><FeedbackScore>7</FeedbackScore></Buyer>
    <ExpirationTime>2027-01-03T12:00:00.000Z</ExpirationTime>
    <Price currencyID="EUR">3.50</Price><Quantity>2</Quantity><Status>Active</Status></BestOffer>
  </BestOfferArray>
 </ItemBestOffers>
 <ItemBestOffers><Role>Buyer</Role>
  <Item><ItemID>920000000001</ItemID></Item>
  <BestOfferArray><BestOffer><BestOfferCodeType>BuyerBestOffer</BestOfferCodeType>
   <BestOfferID>999</BestOfferID><Status>Active</Status></BestOffer></BestOfferArray>
 </ItemBestOffers>
</ItemBestOffersArray></GetBestOffersResponse>"""

ITEM_XML = f"""<GetItemResponse {NS}><Ack>Success</Ack><Item><ItemID>{ITEM}</ItemID>
<Title>Adapter 3 Stück</Title><Quantity>10</Quantity>
<PictureDetails><GalleryURL>https://i.ebayimg.com/x.jpg</GalleryURL></PictureDetails>
<SellingStatus><CurrentPrice currencyID="EUR">3.79</CurrentPrice></SellingStatus>
<ShippingDetails><ShippingServiceOptions>
<ShippingServiceCost currencyID="EUR">0.0</ShippingServiceCost>
</ShippingServiceOptions></ShippingServiceOptions></Item></GetItemResponse>"""


class Trading:
    def __init__(self):
        self.calls = []
        self.respond_xml = f'<RespondToBestOfferResponse {NS}><Ack>Success</Ack></RespondToBestOfferResponse>'

    def __call__(self, account, token, call, body):
        self.calls.append((call, body))
        if call == "GetBestOffers":
            return ET.fromstring(LIST_XML)
        if call == "GetItem":
            return ET.fromstring(ITEM_XML)
        return ET.fromstring(self.respond_xml)


@pytest.fixture
def trading(monkeypatch):
    fake = Trading()
    monkeypatch.setattr(ebay_oauth_service, "get_valid_access_token", lambda account, db: "token")
    monkeypatch.setattr(ebay_extras_service, "_trading", fake)
    return fake


def _seller(client, register):
    headers, _ = register()
    tenant_id = client.get("/auth/me", headers=headers).json()["tenant_id"]
    with SessionLocal() as db:
        account = EbayAccount(tenant_id=tenant_id, ebay_user_id="shop", status="CONNECTED",
                              environment="SANDBOX")
        db.add(account)
        db.commit()
        return headers, str(account.id)


def test_list_shows_seller_offers_with_ebay_options(client, register, trading):
    headers, account_id = _seller(client, register)
    data = client.get("/ebay/best-offers", headers=headers).json()
    assert [o["best_offer_id"] for o in data["items"]] == ["111", "112"]  # own buyer offers excluded
    first, second = data["items"]
    assert first["account_id"] == account_id and first["account"] == "shop"
    assert first["title"] == "Adapter 3 Stück" and first["image_url"].endswith("x.jpg")
    assert first["price"] == "3.00" and first["listing_price"] == "3.79"
    assert first["buyer"] == "kaeufer1" and first["buyer_feedback"] == "42"
    assert first["buyer_message"] == "Geht das günstiger?"
    assert first["expires_at"].startswith("2027-01-03") and first["answerable"] is True
    assert second["answerable"] is False  # own counter waits on the buyer


def _respond(client, headers, account_id, **extra):
    body = {"account_id": account_id, "item_id": ITEM, "best_offer_ids": ["111"],
            "action": "accept", "confirm": True, **extra}
    return client.post("/ebay/best-offers/respond", headers=headers, json=body)


def test_respond_needs_explicit_confirm(client, register, trading):
    headers, account_id = _seller(client, register)
    assert _respond(client, headers, account_id, confirm=False).status_code == 400
    assert trading.calls == []


def test_accept_counter_decline_xml(client, register, trading):
    headers, account_id = _seller(client, register)
    assert _respond(client, headers, account_id).status_code == 200
    assert _respond(client, headers, account_id, action="counter", counter_price="3.40",
                    counter_quantity=2, message="Letzter Preis").status_code == 200
    assert _respond(client, headers, account_id, action="decline",
                    best_offer_ids=["111", "113"], message="Zu niedrig").status_code == 200
    bodies = [b for call, b in trading.calls if call == "RespondToBestOffer"]
    assert "<Action>Accept</Action>" in bodies[0] and "<BestOfferID>111</BestOfferID>" in bodies[0]
    assert "<Action>Counter</Action>" in bodies[1]
    assert '<CounterOfferPrice currencyID="EUR">3.40</CounterOfferPrice>' in bodies[1]
    assert "<CounterOfferQuantity>2</CounterOfferQuantity>" in bodies[1]
    assert "<SellerResponse>Letzter Preis</SellerResponse>" in bodies[1]
    assert bodies[2].count("<BestOfferID>") == 2 and "<Action>Decline</Action>" in bodies[2]


def test_counter_validation_and_single_offer_rule(client, register, trading):
    headers, account_id = _seller(client, register)
    assert _respond(client, headers, account_id, action="counter").status_code == 502
    assert _respond(client, headers, account_id, action="counter", counter_price="0",
                    counter_quantity=1).status_code == 502
    assert _respond(client, headers, account_id, best_offer_ids=["111", "113"]).status_code == 502
    assert trading.calls == []


def test_ebay_refusal_is_surfaced_not_fake_success(client, register, trading):
    headers, account_id = _seller(client, register)
    trading.respond_xml = f"""<RespondToBestOfferResponse {NS}><Ack>PartialFailure</Ack>
    <Errors><LongMessage>Best offer has expired.</LongMessage></Errors>
    <BestOfferArray><BestOffer><BestOfferID>111</BestOfferID><Status>Failure</Status></BestOffer>
    </BestOfferArray></RespondToBestOfferResponse>"""
    r = _respond(client, headers, account_id)
    assert r.status_code == 502 and "expired" in r.json()["detail"]


def test_other_tenants_account_is_not_reachable(client, register, trading):
    _, account_id = _seller(client, register)
    other_headers, _ = register()
    assert _respond(client, other_headers, account_id).status_code == 404
    assert trading.calls == []


def test_frontend_tab_and_confirm_dialog():
    html = open("frontend/app/ebay-tools.html", encoding="utf-8").read()
    assert 'data-tab="bestoffers"' in html and "Preisvorschläge" in html
    assert "bestoffers: showBestOffers" in html
    for label in ("Annehmen…", "Ablehnen…", "Gegenvorschlag senden…", "Ausgewählte ablehnen"):
        assert label in html
    assert "askConfirm(question" in html  # every executing button confirms in-page first
    # the five existing tabs stay
    for tab in ("messages", "cases", "traffic", "policies", "offers"):
        assert f'data-tab="{tab}"' in html


def test_pending_buyer_offer_is_answerable_like_ebay():
    """Real case 2027-01-02: fogi03 offered 2,29 € on the 2,49 € adapter
    (item 920131841385). GetBestOffers filtered with "Active" returns it
    with Status "Pending" - eBay's state for "awaiting the seller's
    response" - so accept/decline/counter must show, not "cannot answer"."""
    xml = f"""<GetBestOffersResponse {NS}><Ack>Success</Ack>
    <ItemBestOffersArray><ItemBestOffers><Role>Seller</Role>
     <Item><ItemID>920131841385</ItemID><BuyItNowPrice currencyID="EUR">2.49</BuyItNowPrice></Item>
     <BestOfferArray>
      <BestOffer><BestOfferCodeType>BuyerBestOffer</BestOfferCodeType><BestOfferID>201</BestOfferID>
       <Buyer><UserID>fogi03</UserID><FeedbackScore>140</FeedbackScore></Buyer>
       <ExpirationTime>2027-01-03T08:59:00.000Z</ExpirationTime>
       <Price currencyID="EUR">2.29</Price><Quantity>1</Quantity><Status>Pending</Status></BestOffer>
      <BestOffer><BestOfferCodeType>BuyerCounterOffer</BestOfferCodeType><BestOfferID>202</BestOfferID>
       <Buyer><UserID>kaeufer3</UserID></Buyer>
       <Price currencyID="EUR">2.35</Price><Quantity>1</Quantity><Status>Pending</Status></BestOffer>
      <BestOffer><BestOfferCodeType>BuyerBestOffer</BestOfferCodeType><BestOfferID>203</BestOfferID>
       <Buyer><UserID>kaeufer4</UserID></Buyer>
       <Price currencyID="EUR">2.00</Price><Quantity>1</Quantity><Status>Expired</Status></BestOffer>
      <BestOffer><BestOfferCodeType>BuyerBestOffer</BestOfferCodeType><BestOfferID>204</BestOfferID>
       <Buyer><UserID>kaeufer5</UserID></Buyer>
       <Price currencyID="EUR">2.10</Price><Quantity>1</Quantity><Status>Declined</Status></BestOffer>
      <BestOffer><BestOfferCodeType>SellerCounterOffer</BestOfferCodeType><BestOfferID>205</BestOfferID>
       <Buyer><UserID>fogi03</UserID></Buyer>
       <Price currencyID="EUR">2.39</Price><Quantity>1</Quantity><Status>Pending</Status></BestOffer>
     </BestOfferArray>
    </ItemBestOffers></ItemBestOffersArray></GetBestOffersResponse>"""
    offers = {o["best_offer_id"]: o for o in bo.parse_offers(ET.fromstring(xml))}
    assert offers["201"]["answerable"] is True
    assert offers["201"]["status_label"] == "Ausstehend" and offers["201"]["price"] == "2.29"
    assert offers["202"]["answerable"] is True   # buyer's counter, also Pending
    assert offers["203"]["answerable"] is False  # expired
    assert offers["204"]["answerable"] is False  # already declined
    assert offers["205"]["answerable"] is False  # own counter waits on the buyer
