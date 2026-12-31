"""CORS must allow the nettodesk.de frontend to call the API.

The frontend pages hard-code the API origin to the onrender URL (see
API_URL in frontend/login.html and frontend/admin-login.html), so opening
the site on the nettodesk.de custom domain makes every API call
cross-origin. When nettodesk.de was missing from ALLOWED_ORIGINS the
browser blocked the sign-in responses and both login pages only showed
"Server nicht erreichbar", while the onrender URL kept working.
"""

import pytest

ALLOWED = [
    "https://nettodesk.de",
    "https://www.nettodesk.de",
    "https://express-print-saas.onrender.com",
]


@pytest.mark.parametrize("origin", ALLOWED)
@pytest.mark.parametrize("path", ["/auth/login", "/auth/admin-login"])
def test_login_preflight_allows_known_frontend_origins(client, origin, path):
    response = client.options(path, headers={
        "Origin": origin,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type",
    })
    assert response.status_code == 200, response.text
    assert response.headers.get("access-control-allow-origin") == origin


def test_login_preflight_rejects_unknown_origin(client):
    response = client.options("/auth/login", headers={
        "Origin": "https://evil.example.com",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type",
    })
    assert response.headers.get("access-control-allow-origin") is None
