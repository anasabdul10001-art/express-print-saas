import uuid
from datetime import datetime

from pydantic import BaseModel


class PrintAgentCreate(BaseModel):
    name: str


class PrintAgentCreatedResponse(BaseModel):
    id: uuid.UUID
    name: str
    api_key: str  # shown once - the raw, unhashed key. Save it immediately.


class PrintAgentOut(BaseModel):
    id: uuid.UUID
    name: str
    status: str
    last_seen_at: datetime | None
    agent_version: str | None = None

    class Config:
        from_attributes = True


class PrintAgentDisabledUpdate(BaseModel):
    disabled: bool
