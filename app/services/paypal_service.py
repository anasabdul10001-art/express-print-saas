"""
PayPal Orders v2 calls, the same way Dalilacom uses them
(C:/Users/Tom/Desktop/dalilacom/src/services/paypalOrder.service.ts):
create an order, the customer approves it on PayPal, we capture it.
"""

from decimal import Decimal

import httpx

from app.config import settings

TIMEOUT = 20.0


class PaypalError(Exception):
    pass


def paypal_ready() -> bool:
    return bool(settings.paypal_client_id and settings.paypal_client_secret)


def _base() -> str:
    return settings.paypal_api_base.rstrip("/")


def _token() -> str:
    response = httpx.post(f"{_base()}/v1/oauth2/token", data={"grant_type": "client_credentials"},
                          auth=(settings.paypal_client_id, settings.paypal_client_secret), timeout=TIMEOUT)
    token = response.json().get("access_token") if response.status_code == 200 else None
    if not token:
        raise PaypalError("PayPal ist gerade nicht erreichbar.")
    return token


def value(amount: Decimal) -> str:
    return f"{Decimal(amount):.2f}"


def create_order(*, reference: str, amount: Decimal, currency: str, description: str,
                 return_url: str, cancel_url: str) -> tuple[str, str]:
    """Returns (order id, the PayPal page where the customer approves it)."""
    response = httpx.post(
        f"{_base()}/v2/checkout/orders",
        headers={"Authorization": f"Bearer {_token()}", "PayPal-Request-Id": f"nd-{reference}"},
        json={
            "intent": "CAPTURE",
            "purchase_units": [{
                "reference_id": reference, "custom_id": reference, "description": description[:127],
                "amount": {"currency_code": currency.upper(), "value": value(amount)},
            }],
            "payment_source": {"paypal": {"experience_context": {
                "brand_name": "NettoDesk", "locale": "de-DE", "shipping_preference": "NO_SHIPPING",
                "user_action": "PAY_NOW", "return_url": return_url, "cancel_url": cancel_url,
            }}},
        },
        timeout=TIMEOUT,
    )
    order = response.json() if response.content else {}
    approve = next((link.get("href") for link in order.get("links") or []
                    if link.get("rel") in ("payer-action", "approve")), None)
    if response.status_code >= 300 or not order.get("id") or not approve:
        raise PaypalError(order.get("message") or "PayPal-Zahlung konnte nicht gestartet werden.")
    return order["id"], approve


def capture_order(order_id: str, reference: str) -> dict:
    """Captures an approved order if that hasn't happened yet, and returns the order as PayPal has it."""
    headers = {"Authorization": f"Bearer {_token()}"}
    url = f"{_base()}/v2/checkout/orders/{order_id}"
    order = httpx.get(url, headers=headers, timeout=TIMEOUT).json()
    if order.get("status") != "APPROVED":
        return order
    captured = httpx.post(f"{url}/capture", headers={**headers, "Content-Type": "application/json",
                                                     "PayPal-Request-Id": f"nd-cap-{reference}"}, timeout=TIMEOUT)
    # a capture already made (another request) answers 422: read the order again
    return captured.json() if captured.status_code < 300 else httpx.get(url, headers=headers, timeout=TIMEOUT).json()


def completed_capture(order: dict) -> dict | None:
    """The capture of the order's first purchase unit, if any."""
    units = order.get("purchase_units") or [{}]
    captures = ((units[0].get("payments") or {}).get("captures")) or []
    if not captures:
        return None
    capture = dict(captures[0])
    capture.setdefault("custom_id", units[0].get("custom_id"))
    return capture
