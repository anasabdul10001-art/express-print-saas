"""
Fixed messages to a buyer about a return: the seller picks one that fits the state of the return,
may change it, and sends it. Nothing is ever sent by itself.

Every seller starts with DEFAULTS and can replace the whole list (Tenant.return_messages; null =
the defaults). eBay delivers the message inside the return (Post-Order API send_message), so the
texts need no order number or buyer name.
"""

from sqlalchemy.orm import Session

from app.models.ebay_account import EbayAccount
from app.models.tenant import Tenant
from app.services import ebay_oauth_service, ebay_return_service
from app.services.ebay_return_service import ReturnError

MAX_TEXT = 1000
MAX_MESSAGES = 30

# the states of a return a message can belong to, in the order they happen
STAGES = {"requested": "Rückgabe angefragt", "accepted": "Angenommen, noch nicht abgeschickt",
          "on_way": "Ware ist auf dem Rückweg", "arrived": "Ware ist zurück", "refunded": "Geld erstattet"}
_BY_STATUS = {
    "RETURN_REQUESTED": "requested", "RETURN_REQUESTED_TIMEOUT": "requested", "WAITING_FOR_RMA": "requested",
    "RETURN_LABEL_REQUESTED": "requested", "WAITING_FOR_RETURN_LABEL": "requested",
    "READY_FOR_SHIPPING": "accepted", "ITEM_SHIPPED": "on_way", "ITEM_DELIVERED": "arrived",
}


def _text(body: str) -> str:
    return f"Guten Tag,\n\n{body}\n\nViele Grüße"


# "ar": what the text says, for sellers who read Arabic; it is never sent
DEFAULTS = [
    {"label": "Anfrage erhalten", "stage": "requested", "text": _text(
        "wir haben Ihre Rückgabeanfrage erhalten und kümmern uns so schnell wie möglich darum."),
     "ar": "وصلنا طلب الإرجاع تبعك، ورح نهتم فيه بأسرع وقت ممكن."},
    {"label": "Defekt: bitte Foto schicken", "stage": "requested", "text": _text(
        "es tut uns leid, dass mit dem Artikel etwas nicht stimmt. Können Sie uns bitte kurz beschreiben, was genau "
        "nicht in Ordnung ist, und wenn möglich ein Foto schicken? Ihr Rückgaberecht bleibt davon unberührt."),
     "ar": "منعتذر إنو في مشكلة بالمنتج. فيك توصفلنا شو المشكلة بالضبط وتبعتلنا صورة إذا ممكن؟ هالشي ما بيأثر على حقك بالإرجاع."},
    {"label": "Artikel behalten, Geld zurück", "stage": "requested", "text": _text(
        "es tut uns leid, dass Sie mit dem Artikel nicht zufrieden sind. Sie müssen ihn nicht zurückschicken und dürfen "
        "ihn behalten. Wir erstatten Ihnen den Betrag über eBay."),
     "ar": "منعتذر إنك مو راضي عن المنتج. ما في داعي ترجّعه، فيك تحتفظ فيه، ورح نرجّعلك المبلغ عن طريق eBay. (انتبه: هاد وعد بإرجاع المصاري بدون ما ترجع القطعة.)"},
    {"label": "Angenommen: so geht es weiter", "stage": "accepted", "text": _text(
        "wir haben Ihre Rückgabe angenommen. Bitte verpacken Sie den Artikel gut und schicken Sie ihn so zurück, wie eBay "
        "es Ihnen in der Rückgabe anzeigt. Sobald er bei uns angekommen ist, kümmern wir uns um Ihre Erstattung."),
     "ar": "قبلنا الإرجاع. غلّف المنتج منيح ورجّعه متل ما eBay بيوضحلك بصفحة الإرجاع. أول ما يوصلنا رح نهتم بإرجاع المبلغ."},
    {"label": "Schon abgeschickt?", "stage": "accepted", "text": _text(
        "wir haben Ihre Rückgabe angenommen, sehen aber noch keine Rücksendung. Haben Sie den Artikel schon abgeschickt? "
        "Wenn ja, nennen Sie uns bitte die Sendungsnummer, falls Sie eine haben."),
     "ar": "قبلنا الإرجاع بس لسا ما شفنا شحنة راجعة. بعتت المنتج؟ إذا إي، ابعتلنا رقم التتبع إذا عندك."},
    {"label": "Rücksendung ist unterwegs", "stage": "on_way", "text": _text(
        "vielen Dank, Ihre Rücksendung ist auf dem Weg zu uns. Sobald sie angekommen ist, prüfen wir den Artikel und "
        "kümmern uns um Ihre Erstattung."),
     "ar": "شكراً، الشحنة الراجعة بالطريق لعنا. أول ما توصل منفحص المنتج ومنهتم بإرجاع المبلغ."},
    {"label": "Rücksendung ist angekommen", "stage": "arrived", "text": _text(
        "Ihre Rücksendung ist bei uns angekommen, vielen Dank. Wir prüfen den Artikel und kümmern uns dann um Ihre "
        "Erstattung."),
     "ar": "وصلتنا الشحنة الراجعة، شكراً. رح نفحص المنتج وبعدها نهتم بإرجاع المبلغ."},
    {"label": "Geld ist erstattet", "stage": "refunded", "text": _text(
        "wir haben Ihre Erstattung veranlasst. Je nach Zahlungsart kann es einige Tage dauern, bis das Geld bei Ihnen "
        "ankommt. Vielen Dank für Ihre Geduld."),
     "ar": "بعتنا إرجاع المبلغ. حسب طريقة الدفع ممكن ياخد كم يوم ليوصلك. شكراً لصبرك."},
]
_MEANING = {m["text"]: m["ar"] for m in DEFAULTS}


def messages_for(tenant: Tenant) -> list[dict]:
    chosen = DEFAULTS if tenant.return_messages is None else tenant.return_messages
    return [{"label": m["label"], "stage": m["stage"], "text": m["text"], "ar": _MEANING.get(m["text"])}
            for m in chosen]


def stage(status: str | None, refunded: bool) -> str | None:
    """None: no message fits by itself (eBay was called in, declined, closed without a refund ...)."""
    return "refunded" if refunded else _BY_STATUS.get(status or "")


def send(account: EbayAccount, return_id: str, text: str, db: Session) -> None:
    token = ebay_oauth_service.get_valid_access_token(account, db)
    member = ebay_return_service._one(account, token, return_id)
    if (member.get("buyerLoginName") or "").lower() == (account.ebay_user_id or "").lower():
        raise ReturnError("Das ist dein eigener Einkauf. Bitte direkt bei eBay antworten.")
    certain, _ = ebay_return_service._post(account, db, token, f"{return_id}/send_message",
                                           {"message": {"content": text}}, signed=False)
    if not certain:  # it may have arrived all the same
        raise ReturnError("eBay hat nicht geantwortet. Bitte bei eBay prüfen, ob die Nachricht angekommen ist, "
                          "bevor du sie noch einmal sendest.")
