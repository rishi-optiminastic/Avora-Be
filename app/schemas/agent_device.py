"""Enrolling and revoking browser extensions."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class AgentDeviceEnrol(BaseModel):
    #: The extension's own install id, so re-enrolling the same browser
    #: replaces its row instead of accumulating one per sign-in.
    install_id: str = Field(min_length=8, max_length=128)
    label: str = Field(default="Chrome", max_length=120)


class AgentDeviceRead(BaseModel):
    id: uuid.UUID
    label: str
    last_seen_at: datetime | None
    created_at: datetime
    #: Whether a socket for this device is open on THIS instance right now.
    #: Per-process by nature; the UI should read it as "connected here".
    connected: bool = False

    model_config = ConfigDict(from_attributes=True)


class AgentDeviceEnrolled(AgentDeviceRead):
    """The one and only time the raw token exists outside the extension.

    It is never stored, never logged, and cannot be shown again - a second
    look would mean we had kept it.
    """

    token: str
