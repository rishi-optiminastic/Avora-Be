"""Request shape for the agent chat panel.

The chat slice of the browser-agent plan: one employee talking to a model that
knows who they are. No tools, no browser, no run record - those are the agent
service, and they are not built. Everything here is a claim from the browser,
so the caps exist to stop one request posting a novel at the paid key.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.agent_thread import TITLE_MAX

# A chat turn is prose, not a document. Long enough for a pasted error or a
# table, short enough that one request cannot be used as a bulk upload.
MAX_CONTENT_CHARS = 8_000
# The browser resends the whole conversation each turn (the server replays
# nothing), so this bounds what one request can cost. Longer threads keep
# working: only the most recent turns are sent.
MAX_MESSAGES = 40


# An attached image goes to the provider inline, so its base64 is paid for as
# input tokens on every later turn of the thread. Three at ~5 MB of base64
# (roughly a 3.5 MB file) is a generous ceiling for "here is the screen".
MAX_IMAGES = 3
MAX_IMAGE_CHARS = 5_000_000
#: Only still images, and only inline. A `data:` URI cannot make the provider
#: fetch anything, which an `http(s)` one could - including a URL a page talked
#: the employee into attaching.
_IMAGE_PREFIXES = ("data:image/png;base64,", "data:image/jpeg;base64,", "data:image/webp;base64,")


class AgentChatMessage(BaseModel):
    """One turn. `system` is deliberately absent: the system prompt is built
    server-side from the employee's own record, never accepted from the client,
    which is what stops a page telling the agent who it is."""

    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=MAX_CONTENT_CHARS)
    #: Attached images as inline data URIs. Text attachments never arrive here:
    #: the panel folds their contents into `content`, so they cost nothing
    #: extra and work with any model.
    images: list[str] = Field(default_factory=list, max_length=MAX_IMAGES)

    @field_validator("content")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("A message can't be empty.")
        return text

    @field_validator("images")
    @classmethod
    def _inline_images_only(cls, images: list[str]) -> list[str]:
        for image in images:
            if not image.startswith(_IMAGE_PREFIXES):
                raise ValueError("Attach a PNG, JPEG or WebP image.")
            if len(image) > MAX_IMAGE_CHARS:
                raise ValueError("That image is too large to send.")
        return images


class AgentChatRequest(BaseModel):
    messages: list[AgentChatMessage] = Field(min_length=1, max_length=MAX_MESSAGES)
    #: False when the person chose "talk only": the reply must not hand a job
    #: to the agent. A preference, not a permission - what the agent may do is
    #: decided by the policy engine either way.
    act: bool = True

    @field_validator("messages")
    @classmethod
    def _ends_with_user(cls, messages: list[AgentChatMessage]) -> list[AgentChatMessage]:
        """The model is being asked to reply, so the last turn has to be the
        person's. Without this a replayed request would ask it to talk to
        itself, and the provider would bill for it."""
        if messages[-1].role != "user":
            raise ValueError("The last message must be from the employee.")
        return messages


class AgentChatRequestWithThread(AgentChatRequest):
    """A chat turn that belongs to a saved conversation.

    `thread_id` absent means "start one". It is validated as the caller's own
    before anything is written, so a guessed id gets a 404 rather than
    somebody else's conversation.
    """

    thread_id: uuid.UUID | None = None


class AgentThreadRead(BaseModel):
    id: uuid.UUID
    title: str
    last_message_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AgentMessageRead(BaseModel):
    id: uuid.UUID
    role: Literal["user", "assistant"]
    content: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AgentThreadDetail(BaseModel):
    id: uuid.UUID
    title: str
    messages: list[AgentMessageRead]


class AgentThreadRename(BaseModel):
    title: str = Field(min_length=1, max_length=TITLE_MAX)

    @field_validator("title")
    @classmethod
    def _trimmed(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("A title can't be empty.")
        return text
