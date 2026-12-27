"""
Sends transactional email via Resend's HTTP API (https://resend.com).
Plain httpx call rather than a dedicated SDK - already a dependency, and
Resend's API is a single simple POST, not worth adding another package for.
"""

import base64
import html

import httpx

from app.config import settings

RESEND_API_URL = "https://api.resend.com/emails"


def send_password_reset_email(to_email: str, reset_link: str) -> None:
    """
    Raises RuntimeError on failure. Caller decides how to handle that -
    see the note in routers/auth.py about never revealing to the caller
    whether the email address exists, only whether sending itself worked.
    """
    if not settings.resend_api_key:
        raise RuntimeError("RESEND_API_KEY ist nicht konfiguriert.")

    response = httpx.post(
        RESEND_API_URL,
        headers={
            "Authorization": f"Bearer {settings.resend_api_key}",
            "Content-Type": "application/json",
        },
        json={
            "from": settings.resend_from_email,
            "to": [to_email],
            "subject": "Passwort zurücksetzen — NettoDesk",
            "html": (
                f"<p>Klicke auf den folgenden Link, um dein Passwort zurückzusetzen:</p>"
                f'<p><a href="{reset_link}">{reset_link}</a></p>'
                f"<p>Dieser Link ist 1 Stunde gültig. Falls du das nicht angefordert hast, "
                f"kannst du diese E-Mail ignorieren.</p>"
            ),
        },
        timeout=15.0,
    )

    if response.status_code not in (200, 201):
        raise RuntimeError(f"resend_send_failed: {response.text}")


def send_affiliate_password_email(to_email: str, set_password_link: str, is_initial_setup: bool) -> None:
    """
    Sent both when an admin first creates an affiliate with an email (initial
    setup) and for the affiliate portal's own "forgot password" flow - both
    land on the same set-password page/token, only the wording differs.
    Raises RuntimeError on failure; see send_password_reset_email for why
    callers treat that as non-fatal.
    """
    if not settings.resend_api_key:
        raise RuntimeError("RESEND_API_KEY ist nicht konfiguriert.")

    intro = (
        "du wurdest als NettoDesk-Partner (Affiliate) angelegt. Klicke auf den folgenden Link, "
        "um dein Passwort für das Partner-Portal festzulegen:"
        if is_initial_setup
        else "klicke auf den folgenden Link, um dein Passwort für das Partner-Portal zurückzusetzen:"
    )

    response = httpx.post(
        RESEND_API_URL,
        headers={
            "Authorization": f"Bearer {settings.resend_api_key}",
            "Content-Type": "application/json",
        },
        json={
            "from": settings.resend_from_email,
            "to": [to_email],
            "subject": "Partner-Portal — NettoDesk",
            "html": (
                f"<p>{intro}</p>"
                f'<p><a href="{set_password_link}">{set_password_link}</a></p>'
                f"<p>Dieser Link ist 24 Stunden gültig. Falls du das nicht erwartet hast, "
                f"kannst du diese E-Mail ignorieren.</p>"
            ),
        },
        timeout=15.0,
    )

    if response.status_code not in (200, 201):
        raise RuntimeError(f"resend_send_failed: {response.text}")


def send_welcome_email(to_email: str, customer_name: str, plan_name: str | None,
                       company_name: str | None, app_url: str) -> None:
    """Sent once, with the first paid subscription. Raises RuntimeError on failure."""
    if not settings.resend_api_key:
        raise RuntimeError("RESEND_API_KEY ist nicht konfiguriert.")

    sender_name = company_name or "NettoDesk"
    base = app_url.rstrip("/")
    plan = f" im Tarif <strong>{html.escape(plan_name)}</strong>" if plan_name else ""

    response = httpx.post(
        RESEND_API_URL,
        headers={
            "Authorization": f"Bearer {settings.resend_api_key}",
            "Content-Type": "application/json",
        },
        json={
            "from": settings.resend_from_email,
            "to": [to_email],
            "subject": "Willkommen bei NettoDesk",
            "html": (
                f"<p>Hallo {html.escape(customer_name)},</p>"
                f"<p>willkommen bei NettoDesk! Dein Abonnement{plan} ist aktiv.</p>"
                f'<p><a href="{base}/login.html">Hier anmelden</a></p>'
                f"<p>Die Rechnung zu deiner Zahlung bekommst du in einer eigenen E-Mail als PDF. "
                f"Alle Rechnungen findest du außerdem in deinem Konto unter "
                f'<a href="{base}/app/billing.html#rechnungen">Rechnungen</a>.</p>'
                f"<p>Viele Grüße<br>{html.escape(sender_name)}</p>"
            ),
        },
        timeout=15.0,
    )

    if response.status_code not in (200, 201):
        raise RuntimeError(f"resend_send_failed: {response.text}")


def send_invoice_email(to_email: str, invoice_number: str, pdf_bytes: bytes, company_name: str | None,
                       cancellation: bool = False) -> None:
    """
    Raises RuntimeError on failure - the caller (routers/admin.py) decides
    how to surface that (the Invoice row itself is already committed by
    then, so a failed send here never loses the invoice number).
    """
    if not settings.resend_api_key:
        raise RuntimeError("RESEND_API_KEY ist nicht konfiguriert.")

    sender_name = company_name or "NettoDesk"

    response = httpx.post(
        RESEND_API_URL,
        headers={
            "Authorization": f"Bearer {settings.resend_api_key}",
            "Content-Type": "application/json",
        },
        json={
            "from": settings.resend_from_email,
            "to": [to_email],
            "subject": f"{'Stornorechnung' if cancellation else 'Deine Rechnung'} {invoice_number} — {sender_name}",
            "html": (
                (f"<p>Im Anhang findest du die Stornorechnung <strong>{invoice_number}</strong>.</p>"
                 if cancellation else
                 f"<p>Vielen Dank für deine Zahlung.</p>"
                 f"<p>Im Anhang findest du deine Rechnung <strong>{invoice_number}</strong> als PDF.</p>")
                + "<p>Bitte bewahre sie für deine Buchhaltung auf.</p>"
            ),
            "attachments": [
                {
                    "filename": f"Rechnung-{invoice_number}.pdf",
                    "content": base64.b64encode(pdf_bytes).decode("ascii"),
                }
            ],
        },
        timeout=20.0,
    )

    if response.status_code not in (200, 201):
        raise RuntimeError(f"resend_send_failed: {response.text}")


def send_alert_email(to_email: str, alerts: list[dict], app_url: str) -> None:
    """The morning summary of the open alerts (alert_email_service.py). Raises RuntimeError on failure."""
    if not settings.resend_api_key:
        raise RuntimeError("RESEND_API_KEY ist nicht konfiguriert.")

    base = app_url.rstrip("/")
    blocks = []
    for alert in alerts:
        more = alert["count"] - len(alert["items"])
        items = "".join(f"<li>{html.escape(item)}</li>" for item in alert["items"])
        if more > 0:
            items += f"<li>… und {more} weitere</li>"
        blocks.append(
            f'<h3 style="margin:18px 0 6px">{html.escape(alert["title"])} ({alert["count"]})</h3>'
            f'<ul style="margin:0;padding-left:20px">{items}</ul>'
            f'<p style="margin:6px 0 0"><a href="{base}/app/{html.escape(alert["link"])}">Öffnen</a></p>'
        )

    response = httpx.post(
        RESEND_API_URL,
        headers={
            "Authorization": f"Bearer {settings.resend_api_key}",
            "Content-Type": "application/json",
        },
        json={
            "from": settings.resend_from_email,
            "to": [to_email],
            "subject": f"NettoDesk: {len(alerts)} {'Hinweis' if len(alerts) == 1 else 'Hinweise'} für heute",
            "html": (
                "<p>Guten Morgen,</p><p>das ist heute in NettoDesk offen:</p>"
                + "".join(blocks)
                + f'<p style="margin-top:24px;color:#64748b;font-size:13px">Diese E-Mail kannst du unter '
                  f'<a href="{base}/app/settings.html#benachrichtigungen">Einstellungen → Benachrichtigungen</a> '
                  f"abschalten.</p>"
            ),
        },
        timeout=15.0,
    )

    if response.status_code not in (200, 201):
        raise RuntimeError(f"resend_send_failed: {response.text}")


def sender_address() -> str:
    """The From address label e-mails go out with - the seller may have to
    allow-list exactly this address at their printer."""
    return settings.resend_from_email


def send_label_email(to_email: str, subject: str, pdf_bytes: bytes,
                     filename: str = "etikett.pdf") -> None:
    """One label PDF to a printer's e-mail address. Plain body, no buyer
    data in subject or text - the label itself is the attachment.
    Raises RuntimeError on failure; the queue retries with backoff."""
    if not settings.resend_api_key:
        raise RuntimeError("RESEND_API_KEY ist nicht konfiguriert.")

    response = httpx.post(
        RESEND_API_URL,
        headers={
            "Authorization": f"Bearer {settings.resend_api_key}",
            "Content-Type": "application/json",
        },
        json={
            "from": settings.resend_from_email,
            "to": [to_email],
            "subject": subject,
            "text": "Versandetikett im Anhang (PDF). Gesendet von NettoDesk.",
            "attachments": [
                {
                    "filename": filename,
                    "content": base64.b64encode(pdf_bytes).decode("ascii"),
                }
            ],
        },
        timeout=20.0,
    )

    if response.status_code not in (200, 201):
        raise RuntimeError(f"resend_send_failed: {response.text}")


def sender_ready() -> bool:
    """True once a verified sending domain is configured. Resend's sandbox
    address (onboarding@resend.dev) only delivers to the account owner, so
    buyer invoices must wait instead of vanishing into it."""
    address = (settings.resend_from_email or "").lower()
    return bool(settings.resend_api_key) and "resend.dev" not in address and "@" in address


def _from_address(display_name: str) -> str:
    """The configured sending address under the seller's own name - the buyer
    sees the merchant, never the platform."""
    configured = settings.resend_from_email or ""
    address = configured.split("<")[-1].strip(" >") if "<" in configured else configured.strip()
    safe_name = "".join(c for c in (display_name or "") if c not in '<>"\r\n').strip()
    return f"{safe_name} <{address}>" if safe_name else address


def buyer_invoice_payload(to_email: str, seller_name: str, seller_email: str | None,
                          invoice_number: str, order_ref: str | None, pdf_bytes: bytes) -> dict:
    """The Resend payload for a seller's invoice to their buyer. No platform
    name in sender, subject or body."""
    order_part = f" zu Ihrer Bestellung {order_ref}" if order_ref else ""
    payload = {
        "from": _from_address(seller_name),
        "to": [to_email],
        "subject": f"Ihre Rechnung {invoice_number}{order_part}",
        "html": (
            f"<p>Vielen Dank für Ihren Einkauf bei {html.escape(seller_name)}.</p>"
            f"<p>Im Anhang finden Sie Ihre Rechnung <strong>{html.escape(invoice_number)}</strong>"
            f"{html.escape(order_part)} als PDF.</p>"
            f"<p>Bei Fragen zu Ihrer Bestellung antworten Sie einfach auf diese E-Mail.</p>"
            f"<p>Viele Grüße<br>{html.escape(seller_name)}</p>"
        ),
        "attachments": [{
            "filename": f"Rechnung-{invoice_number}.pdf",
            "content": base64.b64encode(pdf_bytes).decode("ascii"),
        }],
    }
    if seller_email:
        payload["reply_to"] = seller_email
    return payload


def send_buyer_invoice_email(to_email: str, seller_name: str, seller_email: str | None,
                             invoice_number: str, order_ref: str | None, pdf_bytes: bytes) -> None:
    """Raises RuntimeError on failure; the caller records it and retries."""
    if not sender_ready():
        raise RuntimeError("Der E-Mail-Versand ist noch nicht eingerichtet (keine verifizierte Absender-Domain).")
    response = httpx.post(
        RESEND_API_URL,
        headers={"Authorization": f"Bearer {settings.resend_api_key}", "Content-Type": "application/json"},
        json=buyer_invoice_payload(to_email, seller_name, seller_email, invoice_number, order_ref, pdf_bytes),
        timeout=20.0,
    )
    if response.status_code not in (200, 201):
        raise RuntimeError(f"resend_send_failed: {response.text}")
