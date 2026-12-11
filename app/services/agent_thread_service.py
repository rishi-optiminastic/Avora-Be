"""Saved agent conversations: list one person's, read one, rename, delete.

Separate from `AgentChatService` because these are ordinary CRUD reads against
Avora's own database and that one is a streaming call to a paid third party.
Keeping them apart means the list screen does not depend on the provider being
configured, and a chat request does not drag thread CRUD into its transaction.

Everything is scoped to the caller. There is no "see someone else's chats"
path at any role, not even admin: a conversation has no second party whose
work depends on reading it, and the plan is explicit that admins see counts
and cost, never content.
"""

from __future__ import annotations

import uuid

from app.core.exceptions import NotFoundError
from app.models.agent_thread import TITLE_MAX, AgentThread
from app.repositories.agent_thread import AgentThreadRepository
from app.schemas.agent_chat import (
    AgentMessageRead,
    AgentThreadDetail,
    AgentThreadRead,
)
from app.schemas.auth import CurrentUser

#: Enough to scroll a year of chats without turning the list into a report.
MAX_THREADS = 100


def title_from(first_message: str) -> str:
    """A thread's name, taken from the first thing the person said.

    Deliberately not a model call: titling every conversation would bill a
    request per thread to produce something the first line already says.
    """
    text = " ".join(first_message.split())
    if len(text) <= TITLE_MAX:
        return text or "New chat"
    # Cut at a word boundary when there is one close to the limit, so a title
    # does not end mid-word.
    clipped = text[: TITLE_MAX - 1]
    spaced = clipped.rsplit(" ", 1)[0]
    return f"{spaced if len(spaced) > TITLE_MAX - 20 else clipped}…"


class AgentThreadService:
    def __init__(self, threads: AgentThreadRepository) -> None:
        self._threads = threads

    async def mine(self, caller: CurrentUser) -> list[AgentThreadRead]:
        rows = await self._threads.recent(caller.employee_id, limit=MAX_THREADS)
        return [AgentThreadRead.model_validate(row) for row in rows]

    async def detail(self, caller: CurrentUser, thread_id: uuid.UUID) -> AgentThreadDetail:
        thread = await self._owned(caller, thread_id)
        messages = await self._threads.messages(thread.id)
        return AgentThreadDetail(
            id=thread.id,
            title=thread.title,
            messages=[AgentMessageRead.model_validate(m) for m in messages],
        )

    async def rename(
        self, caller: CurrentUser, thread_id: uuid.UUID, title: str
    ) -> AgentThreadRead:
        thread = await self._owned(caller, thread_id)
        thread.title = title
        await self._threads.flush()
        return AgentThreadRead.model_validate(thread)

    async def delete(self, caller: CurrentUser, thread_id: uuid.UUID) -> None:
        await self._threads.remove(await self._owned(caller, thread_id))
        await self._threads.flush()

    async def _owned(self, caller: CurrentUser, thread_id: uuid.UUID) -> AgentThread:
        """404 rather than 403 for someone else's thread: refusing by a
        different code would confirm that the id exists (CLAUDE.md 7)."""
        thread = await self._threads.owned(thread_id, caller.employee_id)
        if thread is None:
            raise NotFoundError()
        return thread
