from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, get_db, get_print_agent_from_api_key
from app.core.security import generate_api_key, hash_api_key
from app.models.print_agent import PrintAgent
from app.models.print_job import PrintJob
from app.models.user import User
from app.schemas.print_agent import (
    PrintAgentCreate,
    PrintAgentCreatedResponse,
    PrintAgentDisabledUpdate,
    PrintAgentOut,
)
from app.services import agent_idle_cache, print_recovery_service
from app.services.agent_release import download_url_for, latest_version, parse_version

router = APIRouter(prefix="/print-agents", tags=["print-agents"])

# agent id -> the version this server process last saved for it. A restarted
# (e.g. just updated) program is still "online" in the idle cache, so without
# this its new version would only be saved after the next print job.
_saved_versions: dict[str, str] = {}


@router.get("", response_model=list[PrintAgentOut])
def list_print_agents(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Feeds the dashboard's Print Agents page: name, status, last seen.
    The badge must not lie in either direction: idle polls are answered from
    memory without touching the database, so the stored last-seen can be
    hours old while the program is running fine - the in-memory poll time
    is shown instead. And a program that has not asked for work for a while
    is offline, however its stored status still reads."""
    agents = (
        db.query(PrintAgent)
        .filter(PrintAgent.tenant_id == current_user.tenant_id)
        .order_by(PrintAgent.created_at.desc())
        .all()
    )
    now = datetime.now(timezone.utc)
    for agent in agents:
        if agent.status == "disabled":
            continue
        polled_at = agent_idle_cache.last_polled_at(agent.id)
        seen = max([t for t in (agent.last_seen_at, polled_at) if t is not None], default=None)
        if seen is not None and seen.tzinfo is None:
            seen = seen.replace(tzinfo=timezone.utc)
        agent.last_seen_at = seen
        agent.status = ("online" if seen is not None and now - seen < timedelta(minutes=10)
                        else "offline")
    return agents


@router.get("/latest-version")
def get_latest_version(current_user: User = Depends(get_current_user)):
    """The newest published print program, for the "please update" hint."""
    version = latest_version()
    return {"version": version, "download_url": download_url_for(version)}


@router.post("", response_model=PrintAgentCreatedResponse, status_code=status.HTTP_201_CREATED)
def create_print_agent(
    payload: PrintAgentCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Registers a new Print Agent for the logged-in user's tenant and returns
    a fresh API key. This key is shown ONCE - only its hash is stored.
    Copy it straight into the Print Agent's config.json (agent_id + api_key).
    """
    raw_key = generate_api_key()

    agent = PrintAgent(
        tenant_id=current_user.tenant_id,
        name=payload.name,
        api_key_hash=hash_api_key(raw_key),
        status="offline",
    )
    db.add(agent)
    db.commit()
    db.refresh(agent)

    return PrintAgentCreatedResponse(id=agent.id, name=agent.name, api_key=raw_key)


@router.patch("/{agent_id}", response_model=PrintAgentOut)
def update_print_agent(
    agent_id: str,
    payload: PrintAgentDisabledUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Disables or re-enables a Print Agent. Disabling immediately blocks the
    agent's API key (see get_print_agent_from_api_key) without deleting the
    row - so past print jobs stay linked to it, and it can be re-enabled
    later without generating a new key.
    """
    agent = (
        db.query(PrintAgent)
        .filter(PrintAgent.id == agent_id, PrintAgent.tenant_id == current_user.tenant_id)
        .first()
    )
    if not agent:
        raise HTTPException(status_code=404, detail="Print agent not found for this account")

    # Re-enabling sets it back to "offline" (not "online") since we don't
    # actually know it's reachable until it next polls for a job.
    agent.status = "disabled" if payload.disabled else "offline"
    db.commit()
    db.refresh(agent)
    return agent


@router.get("/{agent_id}/check")
def check_credentials(agent_id: str, agent: PrintAgent = Depends(get_print_agent_from_api_key)):
    """For the print program's settings window: are the ID and key right? Never hands out a print job."""
    if str(agent.id) != agent_id:
        raise HTTPException(status_code=403, detail="API key does not match this agent_id")
    return {"ok": True}


@router.get("/{agent_id}/next-job")
def get_next_job(
    agent_id: str,
    authorization: str = Header(..., alias="Authorization"),
    agent_version: str | None = Header(None, alias="X-Agent-Version"),
    db: Session = Depends(get_db),
):
    """
    Polled by the local Print Agent script every few seconds. Returns 204
    (no content) when there's nothing to print - this is the normal,
    expected case most of the time, not an error.
    """
    # While there is nothing to do, answer from memory without touching the database
    # (the session above only connects when it is first used). A program that comes back after
    # being off always looks at the database: stamps may have been bought while it was off.
    was_running = agent_idle_cache.is_online(agent_id)
    agent_idle_cache.touch(agent_id)
    key_hash = hash_api_key(authorization.removeprefix("Bearer ").strip())
    if agent_version is not None and parse_version(agent_version) is None:
        agent_version = None  # only plain version numbers are stored
    version_known = agent_version is None or _saved_versions.get(agent_id) == agent_version
    if was_running and version_known and authorization.startswith("Bearer ") and agent_idle_cache.is_idle(agent_id, key_hash):
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    seen = agent_idle_cache.generation()

    agent = get_print_agent_from_api_key(authorization, db)
    if str(agent.id) != agent_id:
        raise HTTPException(status_code=403, detail="API key does not match this agent_id")

    if agent_version and agent.agent_version != agent_version:
        agent.agent_version = agent_version
        db.commit()
    if agent_version:
        _saved_versions[agent_id] = agent_version

    from app.routers import internetmarke  # here: avoids a circular import at start
    if not was_running:
        # The program is back: orders that arrived while it was off (or whose
        # automatic purchase failed meanwhile) are bought and queued now,
        # not left for the next periodic sweep or a manual click.
        internetmarke.run_balance_retries(db, tenant_id=agent.tenant_id)
    internetmarke.queue_waiting_stamps(db, agent)
    undecided = print_recovery_service.return_lost_jobs(db, agent)

    job = (
        db.query(PrintJob)
        .filter(PrintJob.print_agent_id == agent.id, PrintJob.status == "pending")
        .order_by(PrintJob.created_at.asc())
        .first()
    )

    if not job:
        if not undecided:  # otherwise the next poll must look again
            agent_idle_cache.remember(agent_id, key_hash, seen)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    job.status = "processing"
    job.taken_at = datetime.now(timezone.utc)
    db.commit()

    return {
        "id": str(job.id),
        "label_pdf_url": job.label_pdf_url,
        "rotation_degrees": job.rotation_degrees,
        "label_format": job.label_format,
    }
