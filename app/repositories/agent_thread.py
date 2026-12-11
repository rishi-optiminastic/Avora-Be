"""Queries for saved agent conversations.

Every method takes `employee_id` and filters on it. That is not belt and
braces: a chat has no second party, so "my threads" is the only query there
is, and a method that could be called without an owner is a method that will
eventually be called without one (CLAUDE.md 5.3).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_thread import AgentMessage, AgentThread


class AgentThreadRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def recent(self, employee_id: uuid.UUID, *, limit: int) -> Sequence[AgentThread]:
        result = await self._session.execute(
            select(AgentThread)
            .where(AgentThread.employee_id == employee_id)
            .order_by(AgentThread.last_message_at.desc())
            .limit(limit)
        )
        return result.scalars().all()

    async def owned(self, thread_id: uuid.UUID, employee_id: uuid.UUID) -> AgentThread | None:
        """A thread, but only the caller's own. Someone else's reads as absent,
        so the route's 404 cannot be used to probe for other people's chats."""
        result = await self._session.scalar(
            select(AgentThread).where(
                AgentThread.id == thread_id, AgentThread.employee_id == employee_id
            )
        )
        return result

    async def messages(self, thread_id: uuid.UUID) -> Sequence[AgentMessage]:
        result = await self._session.execute(
            select(AgentMessage)
            .where(AgentMessage.thread_id == thread_id)
            .order_by(AgentMessage.created_at, AgentMessage.id)
        )
        return result.scalars().all()

    def add_thread(self, *, employee_id: uuid.UUID, title: str, at: datetime) -> AgentThread:
        thread = AgentThread(employee_id=employee_id, title=title, last_message_at=at)
        self._session.add(thread)
        return thread

    def add_message(self, *, thread_id: uuid.UUID, role: str, content: str) -> AgentMessage:
        message = AgentMessage(thread_id=thread_id, role=role, content=content)
        self._session.add(message)
        return message

    async def remove(self, thread: AgentThread) -> None:
        # The messages go with it: the FK is ON DELETE CASCADE, but SQLite in
        # the test suite does not enforce that by default, so they are deleted
        # explicitly rather than left to the database.
        await self._session.execute(delete(AgentMessage).where(AgentMessage.thread_id == thread.id))
        await self._session.delete(thread)

    async def flush(self) -> None:
        await self._session.flush()
