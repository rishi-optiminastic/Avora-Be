"""Who may edit a memory file, and who decides the agent's suggestions.

Memory is the one place where something the agent read can become something
it believes - but only with a person in between. This service is that person's
side of it, so the question it answers most carefully is *which* person.

=========  ============================================================
Scope      Who may edit it
=========  ============================================================
org        Admins. It is the whole company's standing instruction.
team       Admins, HR, or someone who actually leads that department -
           derived from the reporting line, not from a role title
           (CLAUDE.md 5.3), so a lead carrying an `executive` role can
           still write their own team's file.
person     Only that person. Nobody edits somebody else's note to self,
           including their manager.
=========  ============================================================

A proposal is decided by whoever may edit the file it targets. Accepting one
appends it; rejecting leaves no trace in the file at all.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from app.core.exceptions import NotFoundError, ValidationError
from app.models.agent_memory import (
    SCOPE_CHAR_CAP,
    AgentMemory,
    AgentMemoryProposal,
    MemoryScope,
    ProposalStatus,
)
from app.models.employee import Role
from app.repositories.agent_memory import AgentMemoryRepository
from app.repositories.employee import EmployeeRepository
from app.schemas.agent_memory import AgentMemoryRead, AgentProposalRead
from app.schemas.auth import CurrentUser


class AgentMemoryService:
    def __init__(self, memories: AgentMemoryRepository, employees: EmployeeRepository) -> None:
        self._memories = memories
        self._employees = employees

    async def mine(self, caller: CurrentUser) -> list[AgentMemoryRead]:
        """The files that shape this person's runs, with whether they may
        edit each - so the UI can show the org file read-only rather than
        offering an edit the API will refuse."""
        department = await self._department(caller)
        rows = await self._memories.for_employee(
            department=department, employee_id=caller.employee_id
        )
        existing = {(r.scope, r.scope_id): r for r in rows}
        out: list[AgentMemoryRead] = []
        for scope, scope_id in self._scopes_for(caller, department):
            row = existing.get((scope, scope_id))
            out.append(
                AgentMemoryRead(
                    scope=scope.value,
                    scope_id=scope_id,
                    content=row.content if row else "",
                    version=row.version if row else 0,
                    cap=SCOPE_CHAR_CAP[scope],
                    can_edit=await self._may_edit(caller, scope, scope_id),
                )
            )
        return out

    async def write(self, caller: CurrentUser, scope_name: str, content: str) -> AgentMemoryRead:
        scope = self._scope(scope_name)
        department = await self._department(caller)
        scope_id = self._scope_id(caller, scope, department)
        if not await self._may_edit(caller, scope, scope_id):
            raise NotFoundError()
        if len(content) > SCOPE_CHAR_CAP[scope]:
            # Refused rather than truncated: memory is resent on every turn of
            # every run, so an oversized file is a bill that grows quietly,
            # and silently cutting it would change behaviour with no sign why.
            raise ValidationError(
                f"That file is over its size limit ({SCOPE_CHAR_CAP[scope]} characters). "
                "Trim it rather than letting it grow - it is sent on every turn of every run."
            )
        row = await self._memories.upsert(
            scope, scope_id, content=content.strip(), by=caller.employee_id
        )
        return await self._read_of(caller, row)

    # --- proposals -------------------------------------------------------- #
    async def proposals(self, caller: CurrentUser) -> list[AgentProposalRead]:
        department = await self._department(caller)
        rows = await self._memories.open_proposals(
            department=department, employee_id=caller.employee_id
        )
        return [
            AgentProposalRead(
                id=r.id,
                scope=r.scope.value,
                text=r.text,
                run_id=r.run_id,
                created_at=r.created_at,
            )
            for r in rows
            if await self._may_edit(caller, r.scope, r.scope_id)
        ]

    async def decide(
        self, caller: CurrentUser, proposal_id: uuid.UUID, *, accept: bool
    ) -> AgentMemoryRead | None:
        """Accept a suggestion into the file, or reject it.

        Accepting APPENDS rather than replaces: the agent is suggesting one
        more thing worth knowing, not rewriting what the owner wrote.
        """
        proposal = await self._memories.proposal(proposal_id)
        if proposal is None or proposal.status is not ProposalStatus.PENDING:
            raise NotFoundError()
        if not await self._may_edit(caller, proposal.scope, proposal.scope_id):
            raise NotFoundError()

        proposal.decided_at = datetime.now(UTC)
        proposal.decided_by_id = caller.employee_id
        if not accept:
            proposal.status = ProposalStatus.REJECTED
            await self._memories.flush()
            return None

        existing = await self._memories.get(proposal.scope, proposal.scope_id)
        current = (existing.content if existing else "").rstrip()
        merged = f"{current}\n{proposal.text.strip()}".strip()
        if len(merged) > SCOPE_CHAR_CAP[proposal.scope]:
            raise ValidationError(
                "That file is already at its size limit. Trim it before accepting more."
            )
        proposal.status = ProposalStatus.ACCEPTED
        row = await self._memories.upsert(
            proposal.scope, proposal.scope_id, content=merged, by=caller.employee_id
        )
        return await self._read_of(caller, row)

    # --- who may do what ----------------------------------------------------- #
    async def _may_edit(
        self, caller: CurrentUser, scope: MemoryScope, scope_id: str | None
    ) -> bool:
        if scope is MemoryScope.PERSON:
            # Nobody edits somebody else's note to self, manager included.
            return scope_id == str(caller.employee_id)
        if scope is MemoryScope.ORG:
            return caller.is_admin
        if scope is MemoryScope.TEAM:
            if caller.is_admin or caller.role is Role.HR:
                return True
            # Leadership comes from the reporting line, not the role title, so
            # a lead carrying `executive` can still write their team's file.
            department = await self._department(caller)
            return bool(scope_id) and scope_id == department and await self._leads_anyone(caller)
        return False

    async def _leads_anyone(self, caller: CurrentUser) -> bool:
        people = await self._employees.all_in_scope(caller)
        return any(p.manager_id == caller.employee_id for p in people)

    async def _department(self, caller: CurrentUser) -> str | None:
        employee = await self._employees.get(caller.employee_id)
        return employee.department if employee else None

    @staticmethod
    def _scopes_for(
        caller: CurrentUser, department: str | None
    ) -> list[tuple[MemoryScope, str | None]]:
        scopes: list[tuple[MemoryScope, str | None]] = [(MemoryScope.ORG, None)]
        if department:
            scopes.append((MemoryScope.TEAM, department))
        scopes.append((MemoryScope.PERSON, str(caller.employee_id)))
        return scopes

    @staticmethod
    def _scope_id(caller: CurrentUser, scope: MemoryScope, department: str | None) -> str | None:
        """Never taken from the client.

        A `scope_id` the caller could choose would let anybody write any
        team's file by naming it, which the edit check could not catch
        because it would be checking the name they supplied.
        """
        if scope is MemoryScope.PERSON:
            return str(caller.employee_id)
        if scope is MemoryScope.TEAM:
            return department
        return None

    @staticmethod
    def _scope(name: str) -> MemoryScope:
        try:
            scope = MemoryScope(name.strip().lower())
        except ValueError as exc:
            raise ValidationError("Scope must be org, team or person.") from exc
        if scope is MemoryScope.ROUTINE:
            raise ValidationError("A routine note is edited with its routine.")
        return scope

    async def _read_of(self, caller: CurrentUser, row: AgentMemory) -> AgentMemoryRead:
        return AgentMemoryRead(
            scope=row.scope.value,
            scope_id=row.scope_id,
            content=row.content,
            version=row.version,
            cap=SCOPE_CHAR_CAP[row.scope],
            can_edit=await self._may_edit(caller, row.scope, row.scope_id),
        )


def proposal_of(row: AgentMemoryProposal) -> AgentProposalRead:
    return AgentProposalRead(
        id=row.id,
        scope=row.scope.value,
        text=row.text,
        run_id=row.run_id,
        created_at=row.created_at,
    )
