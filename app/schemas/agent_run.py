"""What the agent run API returns.

A run is the employee's own; nothing here is shaped for anyone else to read.
The plan gives admins counts and cost, never content, so there is no "whose
run is this" field and no way to ask for somebody else's.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.agent_advice import brief_for

MAX_PROMPT_CHARS = 4_000


class AgentRunCreate(BaseModel):
    prompt: str = Field(min_length=1, max_length=MAX_PROMPT_CHARS)
    #: The task this run is for, when it was started from one.
    task_id: uuid.UUID | None = None
    #: Two clicks on "Run with agent" are one run, not two attempts at the
    #: same irreversible work.
    idempotency_key: str | None = Field(default=None, max_length=128)
    #: The routine to follow. Without one the run has no allowlist, so it can
    #: talk and read Avora but cannot touch a page.
    routine_id: uuid.UUID | None = None


class AgentStepRead(BaseModel):
    number: int
    tool: str
    arguments_redacted: str
    verdict: str
    policy_class: str
    policy_reason: str
    intent: str | None
    result_summary: str | None
    result_tokens: int
    truncated: bool
    verified: bool | None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AgentApprovalRead(BaseModel):
    """What the employee is being asked to allow, and nothing they have to
    decode: the summary is a sentence, the arguments are already redacted."""

    id: uuid.UUID
    run_id: uuid.UUID
    step_number: int
    tool: str
    arguments_redacted: str
    summary: str
    expires_at: datetime
    decision: str
    created_at: datetime
    #: The action in plain words, a risk level, what to check, and the
    #: arguments as a readable list - built by rules, the same way every time.
    title: str = ""
    risk: str = "medium"
    advice: str = ""
    details: list[tuple[str, str]] = Field(default_factory=list)
    app: str = ""

    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="after")
    def _brief(self) -> AgentApprovalRead:
        brief = brief_for(self.tool, self.arguments_redacted)
        self.title = brief.title
        self.risk = brief.risk.value
        self.advice = brief.advice
        self.details = list(brief.details)
        self.app = brief.app
        return self


class AgentRunRead(BaseModel):
    id: uuid.UUID
    task_id: uuid.UUID | None
    prompt: str
    status: str
    step_count: int
    input_tokens: int
    output_tokens: int
    cost_usd: float
    report: str | None
    failure_reason: str | None
    started_at: datetime | None
    ended_at: datetime | None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AgentRunDetail(AgentRunRead):
    steps: list[AgentStepRead] = []
    pending_approval: AgentApprovalRead | None = None


class AgentApprovalDecide(BaseModel):
    granted: bool
    #: Why it was declined, handed to the model so it can choose differently
    #: rather than guess at what the person objected to.
    note: str | None = Field(default=None, max_length=500)


class AgentRunReply(BaseModel):
    """What the employee says back when the agent asked something."""

    answer: str = Field(min_length=1, max_length=4_000)


class AgentLiveStep(BaseModel):
    number: int
    tool: str
    verdict: str
    intent: str | None
    result_summary: str | None

    model_config = ConfigDict(from_attributes=True)


class AgentLiveRun(BaseModel):
    """A run in flight, for its owner's screen. Never the record."""

    prompt: str
    steps: list[AgentLiveStep]

    model_config = ConfigDict(from_attributes=True)


class AgentHomeTask(BaseModel):
    id: uuid.UUID
    title: str
    due_on: date | None
    priority: str
    status: str
    overdue: bool


class AgentHome(BaseModel):
    """What the assistant's empty screen opens with: the caller's own plate.

    Titles and dates only, the same narrow slice the agent itself is given.
    """

    open_count: int
    overdue_count: int
    tasks: list[AgentHomeTask]
    #: Things this person asks the agent for again and again, most used first.
    frequent: list[str]


class AgentIntegrationRead(BaseModel):
    slug: str
    name: str
    connected: bool
    status: str | None
    logo_url: str = ""

    model_config = ConfigDict(from_attributes=True)


class AgentIntegrationsRead(BaseModel):
    #: False when no provider key is configured; the screen says so.
    available: bool
    items: list[AgentIntegrationRead]


class AgentIntegrationLink(BaseModel):
    """Where to send the browser so the person can sign in to the product."""

    redirect_url: str
