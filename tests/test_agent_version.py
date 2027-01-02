"""The print program reports its version; the Print-Agents page compares it
with the newest release."""
from unittest.mock import patch

import pytest

from app.routers import print_agents as print_agents_router
from app.services import agent_idle_cache, agent_release


@pytest.fixture(autouse=True)
def _fresh_state():
    agent_idle_cache.forget()
    print_agents_router._saved_versions.clear()
    agent_release._cached = None


def _agent(client, register):
    headers, _ = register()
    data = client.post("/print-agents", headers=headers, json={"name": "Drucker"}).json()
    return headers, data["id"], {"Authorization": f"Bearer {data['api_key']}"}


def _listed_version(client, headers):
    return client.get("/print-agents", headers=headers).json()[0]["agent_version"]


def test_poll_saves_the_reported_version(client, register):
    headers, agent_id, auth = _agent(client, register)
    assert client.get(f"/print-agents/{agent_id}/next-job", headers={**auth, "X-Agent-Version": "1.2.0"}).status_code == 204
    assert _listed_version(client, headers) == "1.2.0"


def test_an_updated_program_is_seen_while_the_old_one_is_still_cached_as_idle(client, register):
    headers, agent_id, auth = _agent(client, register)
    client.get(f"/print-agents/{agent_id}/next-job", headers={**auth, "X-Agent-Version": "1.2.0"})
    client.get(f"/print-agents/{agent_id}/next-job", headers={**auth, "X-Agent-Version": "1.2.0"})  # idle, from memory
    client.get(f"/print-agents/{agent_id}/next-job", headers={**auth, "X-Agent-Version": "1.3.0"})
    assert _listed_version(client, headers) == "1.3.0"


def test_old_program_without_version_and_junk_versions_store_nothing(client, register):
    headers, agent_id, auth = _agent(client, register)
    client.get(f"/print-agents/{agent_id}/next-job", headers=auth)
    assert _listed_version(client, headers) is None
    client.get(f"/print-agents/{agent_id}/next-job", headers={**auth, "X-Agent-Version": "<script>"})
    assert _listed_version(client, headers) is None


def test_latest_version_endpoint(client, register):
    headers, _, _ = _agent(client, register)
    with patch.object(agent_release, "_fetch", return_value="1.2.0") as fetch:
        first = client.get("/print-agents/latest-version", headers=headers).json()
        client.get("/print-agents/latest-version", headers=headers)
    assert first["version"] == "1.2.0"
    assert first["download_url"].endswith("/releases/download/print-agent-v1.2.0/NettoDesk-Print-Agent-Setup.exe")
    assert fetch.call_count == 1  # cached
    assert client.get("/print-agents/latest-version").status_code == 401


def test_latest_version_survives_github_being_down(client, register):
    headers, _, _ = _agent(client, register)
    with patch.object(agent_release, "_fetch", side_effect=RuntimeError("offline")):
        assert client.get("/print-agents/latest-version", headers=headers).json()["version"] is None



def test_latest_version_ignores_non_agent_releases():
    """The repo's newest release may be the Flutter app; the print program
    version must come from the newest print-agent-v* tag in the list."""
    class _Response:
        def raise_for_status(self):
            pass

        def json(self):
            return [{"tag_name": "flutter-v0.4.0"},
                    {"tag_name": "print-agent-v1.3.0"},
                    {"tag_name": "print-agent-v1.4.0"}]

    with patch.object(agent_release.httpx, "get", return_value=_Response()):
        assert agent_release._fetch() == "1.4.0"
    assert "/releases/latest/" not in agent_release.DOWNLOAD_URL
