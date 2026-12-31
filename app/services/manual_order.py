"""Validation/normalisation for a full manual order (POST /orders).

Pure stdlib on purpose: the router hands the decoded payload in as a dict
and gets back the exact Order column values plus per-item prices, so the
rules (required address parts, money bounds, totals) can be unit-tested
without FastAPI/SQLAlchemy and stay identical for every client (website,
Flutter app).

A manual order may now carry the customer and shipping address, the price
actually charged per item and the shipping amount charged to the buyer.
Everything is optional at the API level so older clients (reference +
items only) keep working unchanged; when a recipient address IS sent it
must be complete enough to ship to and to print on an invoice.
"""

import re
from decimal import Decimal, InvalidOperation

CENT = Decimal("0.01")
MAX_MONEY = Decimal("999999.99")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_COUNTRY = re.compile(r"^[A-Za-z]{2}$")


class ManualOrderError(ValueError):
    """German, user-facing validation error (router maps it to HTTP 400)."""


def _text(value, field: str, max_length: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ManualOrderError(f"{field} ist ungültig.")
    value = value.strip()
    if len(value) > max_length:
        raise ManualOrderError(f"{field} ist zu lang (max. {max_length} Zeichen).")
    return value or None


def _money(value, field: str) -> Decimal | None:
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ManualOrderError(f"{field} ist kein gültiger Betrag.") from None
    if amount.is_nan() or amount.is_infinite():
        raise ManualOrderError(f"{field} ist kein gültiger Betrag.")
    if amount < 0:
        raise ManualOrderError(f"{field} darf nicht negativ sein.")
    if amount > MAX_MONEY:
        raise ManualOrderError(f"{field} ist zu hoch.")
    if amount != amount.quantize(CENT):
        raise ManualOrderError(f"{field} darf höchstens zwei Nachkommastellen haben.")
    return amount.quantize(CENT)


def manual_order_fields(payload: dict) -> dict:
    """Order-column values for a manual order payload.

    Returns a dict with recipient_*/buyer_email/shipping_service/
    delivery_amount keys (None when not sent) plus ``items``: a list of
    {"product_id", "quantity", "unit_price"} where unit_price None means
    "use the product's current selling price" (the old behaviour).
    """
    if not isinstance(payload, dict):
        raise ManualOrderError("Ungültige Bestellung.")

    address = payload.get("recipient_address")
    fields = {
        "recipient_name": None,
        "recipient_street1": None,
        "recipient_street2": None,
        "recipient_city": None,
        "recipient_state": None,
        "recipient_zip": None,
        "recipient_country_code": None,
        "recipient_phone": None,
    }
    if address is not None:
        if not isinstance(address, dict):
            raise ManualOrderError("Die Versandadresse ist ungültig.")
        fields["recipient_name"] = _text(address.get("name"), "Kundenname", 255)
        fields["recipient_street1"] = _text(address.get("street1"), "Straße", 255)
        fields["recipient_street2"] = _text(address.get("street2"), "Adresszusatz", 255)
        fields["recipient_city"] = _text(address.get("city"), "Ort", 100)
        fields["recipient_state"] = _text(address.get("state"), "Bundesland", 100)
        fields["recipient_zip"] = _text(address.get("zip"), "PLZ", 20)
        fields["recipient_phone"] = _text(address.get("phone"), "Telefon", 50)
        country = _text(address.get("country_code"), "Land", 2) or "DE"
        if not _COUNTRY.match(country):
            raise ManualOrderError("Das Land muss ein Länderkürzel sein, z. B. DE.")
        fields["recipient_country_code"] = country.upper()
        # A half address ships nowhere and prints wrong on the invoice:
        # once an address is sent, its core parts are mandatory.
        missing = [
            label
            for key, label in (
                ("recipient_name", "Kundenname"),
                ("recipient_street1", "Straße und Hausnummer"),
                ("recipient_zip", "PLZ"),
                ("recipient_city", "Ort"),
            )
            if not fields[key]
        ]
        if missing:
            raise ManualOrderError(
                "Bitte die Versandadresse vollständig ausfüllen – fehlt: "
                + ", ".join(missing)
                + "."
            )

    buyer_email = _text(payload.get("buyer_email"), "E-Mail des Kunden", 255)
    if buyer_email is not None and not _EMAIL.match(buyer_email):
        raise ManualOrderError("Die E-Mail des Kunden ist ungültig.")
    fields["buyer_email"] = buyer_email
    fields["shipping_service"] = _text(
        payload.get("shipping_service"), "Versandart", 100
    )
    fields["delivery_amount"] = _money(
        payload.get("delivery_amount"), "Versandkosten"
    )

    raw_items = payload.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise ManualOrderError("Bitte mindestens einen Artikel auswählen.")
    if len(raw_items) > 100:
        raise ManualOrderError("Zu viele Artikel in einer Bestellung (max. 100).")
    items = []
    for raw in raw_items:
        if not isinstance(raw, dict) or not raw.get("product_id"):
            raise ManualOrderError("Ein Artikel ohne Produkt ist ungültig.")
        quantity = raw.get("quantity", 1)
        if isinstance(quantity, bool) or not isinstance(quantity, int):
            raise ManualOrderError("Die Menge ist ungültig.")
        if quantity < 1 or quantity > 100000:
            raise ManualOrderError("Die Menge ist ungültig.")
        items.append(
            {
                "product_id": str(raw["product_id"]),
                "quantity": quantity,
                "unit_price": _money(raw.get("unit_price"), "Artikelpreis"),
            }
        )
    fields["items"] = items
    return fields


def manual_order_total(fields: dict, fallback_prices: dict) -> Decimal:
    """What the buyer pays: item prices (sent price wins over the product's
    selling price in ``fallback_prices``) plus the shipping charged."""
    total = fields.get("delivery_amount") or Decimal("0")
    for item in fields["items"]:
        price = item["unit_price"]
        if price is None:
            price = fallback_prices.get(item["product_id"]) or Decimal("0")
        total += price * item["quantity"]
    return total.quantize(CENT)
