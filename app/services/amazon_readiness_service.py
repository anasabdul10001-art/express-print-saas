"""Honest Amazon SP-API readiness for GET /amazon/status.

Mirrors amazon_oauth_service: configured = LWA id+secret present,
consent_flow = configured + application id. On top of that this names
exactly which env vars are still missing (NAMES only, never values, so
nothing secret can leak through the status endpoint) and checks the
redirect URI / SP-API host / marketplace against the live nettodesk.de
setup -- a redirect that differs from Seller Central makes Amazon reject
the callback. Amazon is never reported ready without production values.
"""

EXPECTED_REDIRECT = "https://nettodesk.de/amazon/callback"
EU_SP_API_HOST = "https://sellingpartnerapi-eu.amazon.com"
DE_MARKETPLACE_ID = "A1PA6795UKMFR9"

REQUIRED_FOR_CONNECT_TOKEN = ("AMAZON_LWA_CLIENT_ID", "AMAZON_LWA_CLIENT_SECRET")
REQUIRED_FOR_CONSENT = REQUIRED_FOR_CONNECT_TOKEN + ("AMAZON_APPLICATION_ID",)


def _present(env, name) -> bool:
    return bool(str(env.get(name) or "").strip())


def readiness(env) -> dict:
    """env: mapping of UPPER_CASE names to values (os.environ or settings)."""
    missing_connect = [n for n in REQUIRED_FOR_CONNECT_TOKEN if not _present(env, n)]
    missing_consent = [n for n in REQUIRED_FOR_CONSENT if not _present(env, n)]
    redirect = str(env.get("AMAZON_REDIRECT_URI") or "").strip()
    warnings = []
    if not redirect:
        warnings.append("AMAZON_REDIRECT_URI ist nicht gesetzt; erwartet wird "
                        f"'{EXPECTED_REDIRECT}'.")
    elif redirect != EXPECTED_REDIRECT:
        # Never echo the configured value back: names only, no values.
        warnings.append("AMAZON_REDIRECT_URI weicht ab, erwartet wird "
                        f"'{EXPECTED_REDIRECT}' (muss exakt wie in Seller Central "
                        "eingetragen sein).")
    host = str(env.get("AMAZON_SP_API_HOST") or EU_SP_API_HOST).strip()
    if host != EU_SP_API_HOST:
        warnings.append("AMAZON_SP_API_HOST weicht ab, für Amazon.de wird "
                        f"'{EU_SP_API_HOST}' erwartet.")
    marketplace = str(env.get("AMAZON_MARKETPLACE_ID") or DE_MARKETPLACE_ID).strip()
    if marketplace != DE_MARKETPLACE_ID:
        warnings.append("AMAZON_MARKETPLACE_ID weicht ab, Amazon.de ist "
                        f"'{DE_MARKETPLACE_ID}'.")
    draft = str(env.get("AMAZON_DRAFT_APP") or "true").strip().lower() in ("1", "true", "yes")
    if draft and not missing_consent:
        warnings.append("AMAZON_DRAFT_APP ist an (version=beta): nur für die eigene "
                        "Draft-App; für fremde Händler muss die App bei Amazon "
                        "freigegeben und der Schalter aus sein.")
    configured = not missing_connect
    consent = not missing_consent
    return {
        # Backward compatible with the old GET /amazon/status payload:
        "configured": configured,
        "consent_flow": consent,
        # Honest detail (env-var names only, never values):
        "ready": consent and redirect == EXPECTED_REDIRECT,
        "missing": missing_consent,
        "missing_for_connect_token": missing_connect,
        "redirect_uri_ok": redirect == EXPECTED_REDIRECT,
        "draft_app": draft,
        "warnings": warnings,
    }


def from_settings() -> dict:
    """Readiness from the live app settings (values stay on the server)."""
    from app.config import settings

    return readiness({
        "AMAZON_LWA_CLIENT_ID": settings.amazon_lwa_client_id,
        "AMAZON_LWA_CLIENT_SECRET": settings.amazon_lwa_client_secret,
        "AMAZON_APPLICATION_ID": settings.amazon_application_id,
        "AMAZON_REDIRECT_URI": settings.amazon_redirect_uri,
        "AMAZON_DRAFT_APP": str(settings.amazon_draft_app),
        "AMAZON_SP_API_HOST": settings.amazon_sp_api_host,
        "AMAZON_MARKETPLACE_ID": settings.amazon_marketplace_id,
    })


# The block that belongs in .env.example (no secret values, by design).
ENV_EXAMPLE = """\
# --- Amazon SP-API (Login with Amazon; kein AWS-Signing nötig) ---
# Aus Seller Central > Apps und Dienste > Entwickler-Apps (eigene App).
# Ohne diese Werte bleibt Amazon ehrlich "In Vorbereitung".
AMAZON_LWA_CLIENT_ID=
AMAZON_LWA_CLIENT_SECRET=
# App-ID aus Seller Central (nur für den Consent-Flow fremder Händler):
AMAZON_APPLICATION_ID=
# Muss EXAKT so in Seller Central als Redirect-URI eingetragen sein:
AMAZON_REDIRECT_URI=https://nettodesk.de/amazon/callback
# true nur solange die App im Draft-Status ist (version=beta):
AMAZON_DRAFT_APP=true
AMAZON_SELLER_CENTRAL_URL=https://sellercentral-europe.amazon.com
AMAZON_SP_API_HOST=https://sellingpartnerapi-eu.amazon.com
AMAZON_MARKETPLACE_ID=A1PA6795UKMFR9
"""
