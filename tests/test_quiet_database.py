"""The print agent's idle polling must not keep the database busy."""
import time
import uuid

import pytest
from sqlalchemy import event, text

from app.database import SessionLocal, engine
from app.models.print_agent import PrintAgent
from app.models.print_job import PrintJob
from app.services import agent_idle_cache


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    agent_idle_cache.forget()
    monkeypatch.setattr(agent_idle_cache, "OVERLAP_SECONDS", 0)  # the server has been running for long


@pytest.fixture
def statements():
    seen = []

    def record(conn, cursor, statement, *args):
        seen.append(statement.lstrip().split()[0].upper())

    event.listen(engine, "before_cursor_execute", record)
    yield seen
    event.remove(engine, "before_cursor_execute", record)


def _agent(client, register):
    headers, _ = register()
    created = client.post("/print-agents", headers=headers, json={"name": "Drucker"})
    assert created.status_code in (200, 201), created.text
    data = created.json()
    return headers, data["id"], {"Authorization": f"Bearer {data['api_key']}"}


def _poll(client, agent_id, auth):
    return client.get(f"/print-agents/{agent_id}/next-job", headers=auth)


def test_idle_polls_after_the_first_do_not_touch_the_database(client, register, statements):
    _, agent_id, auth = _agent(client, register)
    assert _poll(client, agent_id, auth).status_code == 204
    statements.clear()
    for _ in range(20):
        assert _poll(client, agent_id, auth).status_code == 204
    assert statements == []


def test_a_new_job_is_delivered_at_once(client, register):
    headers, agent_id, auth = _agent(client, register)
    assert _poll(client, agent_id, auth).status_code == 204
    r = client.post("/print-jobs/test", headers=headers,
                    json={"print_agent_id": agent_id, "label_pdf_url": "https://example.com/l.pdf"})
    assert r.status_code == 201, r.text
    response = _poll(client, agent_id, auth)
    assert response.status_code == 200 and response.json()["id"] == r.json()["id"]


def test_a_wrong_key_never_benefits_from_the_cache(client, register):
    _, agent_id, auth = _agent(client, register)
    assert _poll(client, agent_id, auth).status_code == 204
    assert _poll(client, agent_id, {"Authorization": "Bearer wrong"}).status_code == 401
    assert _poll(client, agent_id, {"Authorization": "nonsense"}).status_code == 401


def test_disabling_the_agent_takes_effect_at_once(client, register):
    _, agent_id, auth = _agent(client, register)
    assert _poll(client, agent_id, auth).status_code == 204
    with SessionLocal() as db:
        db.get(PrintAgent, agent_id).status = "disabled"
        db.commit()
    assert _poll(client, agent_id, auth).status_code == 403


def test_the_database_is_asked_again_after_the_time_limit(client, register, statements, monkeypatch):
    _, agent_id, auth = _agent(client, register)
    monkeypatch.setattr(agent_idle_cache, "IDLE_SECONDS", -1)
    assert _poll(client, agent_id, auth).status_code == 204
    statements.clear()
    assert _poll(client, agent_id, auth).status_code == 204
    assert "SELECT" in statements
    assert "UPDATE" not in statements  # the last-seen time was written moments ago


def test_a_change_during_the_lookup_is_not_cached_over():
    before = agent_idle_cache.generation()
    agent_idle_cache.forget()
    agent_idle_cache.remember("a", "k", before)
    assert not agent_idle_cache.is_idle("a", "k")


def _job_from_another_process(agent_id) -> str:
    """Written past the ORM events, so this process does not notice - like the old server during a deploy."""
    job_id = str(uuid.uuid4())
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO print_jobs (id, tenant_id, print_agent_id, label_pdf_url, rotation_degrees, label_format, status) "
            "SELECT :job, tenant_id, id, 'https://example.com/l.pdf', 0, '4x6', 'pending' FROM print_agents WHERE id = :agent"),
            {"job": job_id, "agent": agent_id})
    return job_id


def test_a_job_the_old_process_creates_during_a_deploy_is_printed(client, register, monkeypatch):
    monkeypatch.setattr(agent_idle_cache, "OVERLAP_SECONDS", 15 * 60)
    monkeypatch.setattr(agent_idle_cache, "_started", time.monotonic())  # this process has just started
    _, agent_id, auth = _agent(client, register)
    assert _poll(client, agent_id, auth).status_code == 204
    job_id = _job_from_another_process(agent_id)
    response = _poll(client, agent_id, auth)
    assert response.status_code == 200 and response.json()["id"] == job_id


def test_after_the_overlap_the_database_is_left_alone_again(client, register, statements, monkeypatch):
    monkeypatch.setattr(agent_idle_cache, "OVERLAP_SECONDS", 15 * 60)
    monkeypatch.setattr(agent_idle_cache, "_started", time.monotonic() - 15 * 60 - 1)
    _, agent_id, auth = _agent(client, register)
    assert _poll(client, agent_id, auth).status_code == 204
    assert _poll(client, agent_id, auth).status_code == 204
    statements.clear()
    assert _poll(client, agent_id, auth).status_code == 204
    assert statements == []
