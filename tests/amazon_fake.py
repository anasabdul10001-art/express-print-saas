"""A pretend Amazon for the listing tests and for trying the page locally. Shapes follow
Amazon's published OpenAPI models; the product type schema is made up."""

import re
from urllib.parse import unquote

MARKET = "A1PA6795UKMFR9"
SCHEMA_URL = "https://schema.example/type.json"


def _attribute(title, value, required=("value",), more=None, words=False):
    properties = {"value": value, "marketplace_id": {"$ref": "#/$defs/marketplace_id"}, **(more or {})}
    if words:
        properties["language_tag"] = {"$ref": "#/$defs/language_tag"}
    return {"title": title, "description": f"{title} des Produkts", "type": "array",
            "items": {"type": "object", "required": list(required), "properties": properties}}


TEXT = {"title": "Text", "type": "string", "maxLength": 50}
SCHEMA = {
    "required": ["item_name", "brand", "color", "item_package_weight", "batteries_required", "item_length"],
    "properties": {
        "item_name": _attribute("Artikelname", TEXT, words=True),
        "brand": _attribute("Marke", TEXT, words=True),
        "color": _attribute("Farbe", TEXT, words=True),
        "batteries_required": _attribute("Batterien nötig", {"type": "boolean", "title": "Batterien nötig"}),
        "item_package_weight": _attribute("Paketgewicht", {"title": "Gewicht", "type": "number"}, ("value", "unit"), {
            "unit": {"title": "Einheit", "type": "string", "enum": ["grams", "kilograms"], "enumNames": ["Gramm", "Kilogramm"]}}),
        "item_length": {"title": "Länge", "type": "array", "items": {"type": "object", "required": ["parts"], "properties": {
            "marketplace_id": {"$ref": "#/$defs/marketplace_id"},
            "parts": {"type": "array", "items": {"type": "object", "required": ["value"], "properties": {
                "value": {"title": "Wert", "type": "integer"}}}}}}},
        "connector_type": _attribute("Anschluss", {"title": "Anschluss", "anyOf": [
            {"type": "string"}, {"type": "string", "enum": ["usb_c"], "enumNames": ["USB-C"]}]}),
        "gpsr_manufacturer_reference": _attribute("Hersteller-E-Mail", TEXT),
        "item_shape": _attribute("Form", TEXT),
    },
}


class Resp:
    def __init__(self, payload=None, status=200):
        self._payload, self.status_code = payload, status
        self.text, self.content = str(payload), b"x" if payload is not None else b""

    def json(self):
        return self._payload


class FakeAmazon:
    def __init__(self):
        self.sent, self.listings, self.blocked = [], {}, set()
        self.put_answer = None  # a Resp or an exception instead of the normal answer
        self.needs = []  # attributes the check insists on

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        path = url.split(".com", 1)[1]
        params = params or {}
        self.sent.append((method, path, params, json))
        if path == "/catalog/2022-04-01/items":
            return Resp({"items": [
                {"asin": "B0PARENT01", "summaries": [{"marketplaceId": MARKET, "itemClassification": "VARIATION_PARENT"}]},
                {"asin": "B0CABLE001", "summaries": [{"marketplaceId": MARKET, "itemName": "USB-C Adapter <b>schwarz</b>", "brand": "Markenwelt"}],
                 "productTypes": [{"marketplaceId": MARKET, "productType": "ADAPTER"}]},
                {"asin": "B0BLOCKED1", "summaries": [{"marketplaceId": MARKET, "itemName": "Geschütztes Produkt"}]}]})
        if path == "/listings/2021-08-01/restrictions":
            blocked = params["asin"] in self.blocked
            return Resp({"restrictions": [{"marketplaceId": MARKET, "conditionType": "new_new", "reasons": [{
                "message": "Genehmigung nötig", "reasonCode": "APPROVAL_REQUIRED",
                "links": [{"resource": "https://sellercentral.amazon.de/approval", "verb": "GET"}]}]}] if blocked else []})
        if path == "/definitions/2020-09-01/productTypes":
            return Resp({"productTypes": [{"name": "ADAPTER", "displayName": "Adapter", "marketplaceIds": [MARKET]},
                                          {"name": "CABLE", "displayName": "Kabel", "marketplaceIds": [MARKET]}]})
        if path.startswith("/definitions/"):
            return Resp({"schema": {"link": {"resource": SCHEMA_URL, "verb": "GET"}, "checksum": "x"}})
        item = re.fullmatch(r"/listings/2021-08-01/items/[^/]+/(.+)", path)
        if not item:
            return Resp({"items": [dict(v, sku=k) for k, v in self.listings.items()]})
        sku = unquote(item[1])
        if method == "GET":
            return Resp(dict(self.listings[sku], sku=sku)) if sku in self.listings else Resp({"errors": [{"code": "NOT_FOUND"}]}, 404)
        if method == "PATCH":
            return Resp({"sku": sku, "status": "ACCEPTED", "submissionId": "1", "issues": []})
        if isinstance(self.put_answer, Exception):
            raise self.put_answer
        if self.put_answer:
            return self.put_answer
        missing = [n for n in self.needs if n not in json["attributes"]]
        if missing:
            return Resp({"sku": sku, "status": "INVALID", "submissionId": "1", "issues": [
                {"code": "90220", "message": f"'{n}' ist erforderlich, fehlt jedoch.", "severity": "ERROR", "attributeNames": [n], "categories": []}
                for n in missing]})
        if params.get("mode") == "VALIDATION_PREVIEW":
            return Resp({"sku": sku, "status": "VALID", "submissionId": "1", "issues": []})
        self.listings[sku] = {"summaries": [{"marketplaceId": MARKET, "asin": "B0NEW00001", "productType": json["productType"], "status": []}]}
        return Resp({"sku": sku, "status": "ACCEPTED", "submissionId": "1", "issues": []})

    @staticmethod
    def schema(url, timeout=None, **kwargs):
        assert url == SCHEMA_URL and "headers" not in kwargs
        return Resp(SCHEMA)
