"""What a run is doing right now, for the person watching it.

A run drives inside one request and one transaction, so nothing it writes is
visible to another request until it ends - the panel showed "Working..." and
then the whole answer at once. Committing after every step would fix that and
break something worse: a commit hands the pooled connection back, and the next
checkout may carry another workspace's `search_path`.

So progress lives here instead, in memory, and never in the database. It is a
view for the owner's own screen and nothing else: keyed by the employee the
run belongs to, capped, and gone the moment the run pauses or ends. The step
trail in the database remains the record. If a poll lands on a different
process it finds nothing and the panel simply shows that it is working.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

#: Plenty for a screen; the full trail is in the database.
_MAX_STEPS = 80
_SUMMARY_CHARS = 600


@dataclass(frozen=True)
class LiveStep:
    number: int
    tool: str
    verdict: str
    intent: str | None
    result_summary: str | None


@dataclass
class LiveRun:
    prompt: str
    steps: list[LiveStep] = field(default_factory=list)


class ProgressBoard:
    def __init__(self) -> None:
        self._by_employee: dict[uuid.UUID, LiveRun] = {}

    def begin(self, employee_id: uuid.UUID, prompt: str) -> None:
        self._by_employee[employee_id] = LiveRun(prompt=prompt)

    def note(self, employee_id: uuid.UUID, step: LiveStep) -> None:
        live = self._by_employee.get(employee_id)
        if live is None or len(live.steps) >= _MAX_STEPS:
            return
        live.steps.append(
            LiveStep(
                number=step.number,
                tool=step.tool,
                verdict=step.verdict,
                intent=(step.intent or "")[:_SUMMARY_CHARS] or None,
                result_summary=(step.result_summary or "")[:_SUMMARY_CHARS] or None,
            )
        )

    def end(self, employee_id: uuid.UUID) -> None:
        self._by_employee.pop(employee_id, None)

    def of(self, employee_id: uuid.UUID) -> LiveRun | None:
        """Only ever the caller's own run: the key is their verified id."""
        return self._by_employee.get(employee_id)


board = ProgressBoard()
