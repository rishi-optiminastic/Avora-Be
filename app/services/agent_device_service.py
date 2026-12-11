"""Enrolling a browser, listing them, and taking one away.

Enrolment happens from the signed-in Avora web app: the extension asks the
page for a token, and the page gets one through this service with the
employee's own session. That is the whole trust chain - the extension never
holds a password, and a token is bound to one person and one browser.

The raw token exists once, in the response. It is stored only as a peppered
hash, so the database cannot be read back into a working credential
(CLAUDE.md 5.6).
"""

from __future__ import annotations

import uuid

from app.core.config import Settings
from app.core.exceptions import NotFoundError
from app.core.security import generate_device_token, hash_device_token
from app.models.agent_device import AgentDevice
from app.repositories.agent_device import AgentDeviceRepository
from app.schemas.agent_device import AgentDeviceEnrol, AgentDeviceEnrolled, AgentDeviceRead
from app.schemas.auth import CurrentUser
from app.services.agent_gateway import BrowserRegistry


class AgentDeviceService:
    def __init__(
        self,
        devices: AgentDeviceRepository,
        registry: BrowserRegistry,
        settings: Settings,
    ) -> None:
        self._devices = devices
        self._registry = registry
        self._settings = settings

    async def enrol(self, caller: CurrentUser, payload: AgentDeviceEnrol) -> AgentDeviceEnrolled:
        """Issue a token for one browser.

        Re-enrolling the same install REPLACES its token rather than adding a
        row: a person who reinstalls the extension should end up with one
        working browser, not two entries of which one is a dead credential
        nobody will think to revoke.
        """
        token = generate_device_token()
        device = await self._devices.by_install(caller.employee_id, payload.install_id)
        if device is None:
            device = self._devices.add(
                AgentDevice(
                    employee_id=caller.employee_id,
                    install_id=payload.install_id,
                    label=payload.label.strip() or "Chrome",
                    token_hash=hash_device_token(self._settings, token),
                )
            )
        else:
            device.token_hash = hash_device_token(self._settings, token)
            device.label = payload.label.strip() or device.label
            device.is_revoked = False
            device.revoked_at = None
            # The sequence restarts with the credential. Keeping the old high
            # water mark would lock out the fresh extension, which starts
            # counting from one.
            device.last_sequence = 0
            # Any socket on the old token is now worthless; close it rather
            # than leave it answering.
            self._registry.revoke(caller.employee_id)
        await self._devices.flush()
        return AgentDeviceEnrolled(
            **AgentDeviceRead.model_validate(device).model_dump(), token=token
        )

    async def mine(self, caller: CurrentUser) -> list[AgentDeviceRead]:
        live = self._registry.for_employee(caller.employee_id)
        rows = await self._devices.mine(caller.employee_id)
        out: list[AgentDeviceRead] = []
        for row in rows:
            read = AgentDeviceRead.model_validate(row)
            read.connected = bool(live and live.device_id == row.id)
            out.append(read)
        return out

    async def revoke(self, caller: CurrentUser, device_id: uuid.UUID) -> None:
        """Take a browser away, now.

        The socket is closed in the same breath as the row is marked. A
        revocation that only takes effect at the next connection is not a
        revocation - the dangerous window is exactly the one where somebody
        is reaching for this button.
        """
        device = await self._devices.owned(device_id, caller.employee_id)
        if device is None:
            raise NotFoundError()
        await self._devices.revoke(device)
        live = self._registry.for_employee(caller.employee_id)
        if live is not None and live.device_id == device.id:
            self._registry.revoke(caller.employee_id)
