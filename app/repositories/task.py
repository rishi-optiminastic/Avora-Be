"""Task data access — the only place task queries are built.

Row-level scope mirrors the employee rules (Security rule 5.3), applied to the
task's assignee: you see your own tasks, your reports'/department's tasks, or
everything (admin/HR) — plus anything you assigned. Scope is derived from the
caller's server-side record, never a client field.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.models.employee import Employee, Role
from app.models.target import Target
from app.models.task import Task, TaskCadence, TaskStatus
from app.models.task_collaborator import TaskCollaborator
from app.models.work_entity import WorkEntity
from app.repositories.employee import reporting_tree_ids
from app.schemas.auth import CurrentUser
from app.schemas.task import TaskCreate


@dataclass(frozen=True)
class TaskLoad:
    """What is still on someone's plate: open tasks, and how many are late."""

    open_tasks: int = 0
    overdue: int = 0


@dataclass(frozen=True)
class ProjectManpowerRow:
    project_id: uuid.UUID
    people: int
    open_tasks: int
    total_tasks: int


class TaskRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def _scope_clause(self, caller: CurrentUser) -> ColumnElement[bool] | None:
        """What tasks may THIS caller read? Returns None for unrestricted.

        Everyone additionally sees any task they collaborate on (view +
        comment-level access) — that membership is OR-ed into every role's clause.
        """
        # A task lead (Head of Business, Founder's Office) follows the whole
        # workspace's work: every task, read access, whoever it belongs to.
        if caller.role in (Role.ADMIN, Role.HR) or caller.assigns_org_wide:
            return None

        assigned_by_me = Task.assigned_by_id == caller.employee_id
        # Tasks the caller is a collaborator on — read access regardless of role.
        i_collaborate = Task.id.in_(
            select(TaskCollaborator.task_id).where(
                TaskCollaborator.employee_id == caller.employee_id
            )
        )

        if caller.role is Role.SENIOR_MANAGER:
            caller_dept = (
                select(Employee.department)
                .where(Employee.id == caller.employee_id)
                .scalar_subquery()
            )
            assignee_dept = (
                select(Employee.department).where(Employee.id == Task.assignee_id).scalar_subquery()
            )
            return (assignee_dept == caller_dept) | assigned_by_me | i_collaborate

        # VIEWER is read-only within an EXPLICITLY granted scope, so it never
        # picks people up from the org chart (see EmployeeRepository._scope_clause).
        if caller.role is Role.VIEWER:
            return (Task.assignee_id == caller.employee_id) | assigned_by_me | i_collaborate

        # Everyone else: their own tasks plus their team's. This was
        # gated on `role is MANAGER`, so a lead carrying the `employee`/
        # `executive` role saw none of their team's work - the team overview
        # listed every one of their reports with zero tasks, and they could not
        # open a task to act on it. The reporting edge is what grants this, not
        # the title beside their name.
        #
        # The whole reporting tree, not just direct reports: a manager whose lead
        # runs a team of their own sees that team's work too, matching
        # `EmployeeRepository._scope_clause`.
        return (
            (Task.assignee_id == caller.employee_id)
            | Task.assignee_id.in_(reporting_tree_ids(caller.employee_id))
            | assigned_by_me
            | i_collaborate
        )

    async def create(self, payload: TaskCreate, *, assigned_by_id: uuid.UUID) -> Task:
        task = Task(
            title=payload.title,
            description=payload.description,
            assignee_id=payload.assignee_id,
            assigned_by_id=assigned_by_id,
            project=payload.project,
            project_id=payload.project_id,
            target_id=payload.target_id,
            priority=payload.priority,
            status=payload.status,
            cadence=payload.cadence,
            start_date=payload.start_date,
            due_date=payload.due_date,
            remarks=payload.remarks,
            expected_output=payload.expected_output,
            attachments=[a.model_dump() for a in payload.attachments],
            parent_task_id=payload.parent_task_id,
            depends_on_id=payload.depends_on_id,
        )
        self._session.add(task)
        await self._session.flush()
        # A new task has no collaborators yet — seed the (selectin) collection so
        # serializing `collaborator_ids` never triggers a lazy load outside async.
        set_committed_value(task, "collaborators", [])
        await self._seed_project_link(task)
        await self._seed_target_link(task)
        return task

    async def create_many(
        self, payloads: Sequence[TaskCreate], *, assigned_by_id: uuid.UUID
    ) -> list[Task]:
        """Insert a batch of tasks (paste-import). Authorization of each assignee
        happens in the service before this is called."""
        tasks = [
            Task(
                title=payload.title,
                description=payload.description,
                assignee_id=payload.assignee_id,
                assigned_by_id=assigned_by_id,
                project=payload.project,
                project_id=payload.project_id,
                target_id=payload.target_id,
                priority=payload.priority,
                status=payload.status,
                cadence=payload.cadence,
                start_date=payload.start_date,
                due_date=payload.due_date,
                remarks=payload.remarks,
                expected_output=payload.expected_output,
                attachments=[a.model_dump() for a in payload.attachments],
                parent_task_id=payload.parent_task_id,
                depends_on_id=payload.depends_on_id,
            )
            for payload in payloads
        ]
        self._session.add_all(tasks)
        await self._session.flush()
        for task in tasks:
            set_committed_value(task, "collaborators", [])
            await self._seed_project_link(task)
            await self._seed_target_link(task)
        return tasks

    async def _seed_project_link(self, task: Task) -> None:
        """Seed the (selectin) `project_link` on a freshly-created task so reading
        `project_name` never triggers a lazy load outside async. Fetches the linked
        Project only when one is set; otherwise commits the relation as empty."""
        entity = (
            await self._session.get(WorkEntity, task.project_id)
            if task.project_id is not None
            else None
        )
        set_committed_value(task, "project_link", entity)

    async def _seed_target_link(self, task: Task) -> None:
        """Seed the (selectin) `target_link` on a freshly-created task, for the
        same reason as `_seed_project_link`: reading `target_title` must never
        trigger a lazy load outside async."""
        target = (
            await self._session.get(Target, task.target_id) if task.target_id is not None else None
        )
        set_committed_value(task, "target_link", target)

    async def get(self, task_id: uuid.UUID) -> Task | None:
        return await self._session.get(Task, task_id)

    async def is_collaborator(self, task_id: uuid.UUID, employee_id: uuid.UUID) -> bool:
        row = await self._session.get(TaskCollaborator, (task_id, employee_id))
        return row is not None

    async def add_collaborator(self, task_id: uuid.UUID, employee_id: uuid.UUID) -> None:
        """Idempotent — adding an existing collaborator is a no-op."""
        if await self.is_collaborator(task_id, employee_id):
            return
        self._session.add(TaskCollaborator(task_id=task_id, employee_id=employee_id))
        await self._session.flush()

    async def remove_collaborator(self, task_id: uuid.UUID, employee_id: uuid.UUID) -> None:
        row = await self._session.get(TaskCollaborator, (task_id, employee_id))
        if row is not None:
            await self._session.delete(row)
            await self._session.flush()

    async def reload_collaborators(self, task: Task) -> None:
        """Re-read a task's collaborators after a membership change (the relation
        is read-only/secondary, so it doesn't auto-sync with add/remove)."""
        await self._session.refresh(task, attribute_names=["collaborators"])

    async def reload_project_link(self, task: Task) -> None:
        """Re-read a task's linked Project after project_id changed, so the read
        model shows the new project's name (the relation doesn't auto-sync)."""
        await self._session.refresh(task, attribute_names=["project_link"])

    async def reload_target_link(self, task: Task) -> None:
        """Re-read a task's linked Target after target_id changed, so the read
        model shows the new target's title (the relation doesn't auto-sync)."""
        await self._session.refresh(task, attribute_names=["target_link"])

    async def get_in_scope(self, caller: CurrentUser, task_id: uuid.UUID) -> Task | None:
        clause = self._scope_clause(caller)
        stmt = select(Task).where(Task.id == task_id)
        if clause is not None:
            stmt = stmt.where(clause)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_for_scope(
        self,
        caller: CurrentUser,
        *,
        offset: int,
        limit: int,
        status: TaskStatus | None = None,
        cadence: TaskCadence | None = None,
        assignee_id: uuid.UUID | None = None,
        target_id: uuid.UUID | None = None,
        assigned_by: uuid.UUID | None = None,
        involving: uuid.UUID | None = None,
    ) -> tuple[Sequence[Task], int]:
        stmt = select(Task)
        clause = self._scope_clause(caller)
        if clause is not None:
            stmt = stmt.where(clause)
        if status is not None:
            stmt = stmt.where(Task.status == status)
        # Narrows within the caller's scope, never past it: the scope clause
        # above has already been applied.
        if target_id is not None:
            stmt = stmt.where(Task.target_id == target_id)
        if cadence is not None:
            stmt = stmt.where(Task.cadence == cadence)
        if assignee_id is not None:
            stmt = stmt.where(Task.assignee_id == assignee_id)
        if assigned_by is not None:
            stmt = stmt.where(Task.assigned_by_id == assigned_by)
        if involving is not None:
            # Work this person is personally part of - theirs to do, handed out
            # by them, or shared with them - not everything their role can see.
            # Narrows the scope clause above; never widens it.
            stmt = stmt.where(
                (Task.assignee_id == involving)
                | (Task.assigned_by_id == involving)
                | Task.id.in_(
                    select(TaskCollaborator.task_id).where(
                        TaskCollaborator.employee_id == involving
                    )
                )
            )

        total = await self._session.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = await self._session.execute(
            stmt.order_by(Task.due_date.is_(None), Task.due_date.asc(), Task.created_at.desc())
            .offset(offset)
            .limit(limit)
        )
        return rows.scalars().all(), int(total or 0)

    async def list_overdue(self, caller: CurrentUser, now: datetime) -> Sequence[Task]:
        """In-scope tasks past their due date and not yet done (delayed rollup)."""
        stmt = select(Task).where(
            Task.due_date.is_not(None),
            Task.due_date < now,
            Task.status != TaskStatus.DONE,
        )
        clause = self._scope_clause(caller)
        if clause is not None:
            stmt = stmt.where(clause)
        rows = await self._session.execute(stmt.order_by(Task.due_date.asc()))
        return rows.scalars().all()

    async def list_overdue_assigned_to(
        self, caller: CurrentUser, now: datetime, *, limit: int
    ) -> Sequence[Task]:
        """The caller's OWN open tasks past their due date, oldest due first, at
        most `limit`. Assignee is the caller, still AND-ed with the caller's scope
        clause so this can never read further than `list_for_scope` would."""
        stmt = select(Task).where(
            Task.assignee_id == caller.employee_id,
            Task.due_date.is_not(None),
            Task.due_date < now,
            Task.status != TaskStatus.DONE,
        )
        clause = self._scope_clause(caller)
        if clause is not None:
            stmt = stmt.where(clause)
        rows = await self._session.execute(
            stmt.order_by(Task.due_date.asc(), Task.id.asc()).limit(limit)
        )
        return rows.scalars().all()

    async def list_overdue_for_escalation(
        self, cutoff: datetime, *, below_level: int, limit: int = 200
    ) -> Sequence[Task]:
        """Org-wide overdue tasks that have not yet reached `below_level`.

        NOT scope-clamped: the only caller is the escalation sweep, which runs as
        a background process with no authenticated user. It never returns data to
        anyone - it adds collaborators and sends notifications, each of which is
        separately scoped - so there is no caller to filter by. Mirrors
        `ReimbursementRepository.approved_for_month`, which is org-wide for the
        same reason.
        """
        rows = await self._session.execute(
            select(Task)
            .where(
                Task.due_date.is_not(None),
                Task.due_date < cutoff,
                Task.status != TaskStatus.DONE,
                Task.escalation_level < below_level,
            )
            .order_by(Task.due_date.asc())
            # Bounded: the first sweep over a historical backlog would otherwise
            # escalate every stale task at once. Oldest first, so the most overdue
            # are always handled before the rest; the next tick takes the remainder.
            .limit(limit)
        )
        return rows.scalars().all()

    async def open_collaboration_counts(
        self, employee_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, int]:
        """How many open (not DONE) tasks each employee collaborates on, in ONE
        grouped query.

        Feeds the escalation sweep's least-loaded admin pick. NOT scope-clamped
        for the same reason as `list_overdue_for_escalation`: no caller, counts
        only. Employees with no open collaborations are absent - default to 0.
        """
        if not employee_ids:
            return {}
        rows = await self._session.execute(
            select(TaskCollaborator.employee_id, func.count())
            .join(Task, Task.id == TaskCollaborator.task_id)
            .where(
                TaskCollaborator.employee_id.in_(employee_ids),
                Task.status != TaskStatus.DONE,
            )
            .group_by(TaskCollaborator.employee_id)
        )
        return {employee_id: int(n or 0) for employee_id, n in rows.all()}

    async def count_done_total(self, caller: CurrentUser) -> tuple[int, int]:
        """(#done, #total) tasks in the caller's scope — the Overview KPI."""
        stmt = select(
            func.count().filter(Task.status == TaskStatus.DONE),
            func.count(),
        )
        clause = self._scope_clause(caller)
        if clause is not None:
            stmt = stmt.where(clause)
        row = (await self._session.execute(stmt)).one()
        return int(row[0] or 0), int(row[1] or 0)

    async def manpower_by_project(self, caller: CurrentUser) -> list[ProjectManpowerRow]:
        """Per-project headcount + open-task count, scoped to the caller."""
        stmt = select(
            Task.project_id,
            func.count(func.distinct(Task.assignee_id)),
            func.count().filter(Task.status != TaskStatus.DONE),
            func.count(),
        ).where(Task.project_id.is_not(None))
        clause = self._scope_clause(caller)
        if clause is not None:
            stmt = stmt.where(clause)
        rows = await self._session.execute(stmt.group_by(Task.project_id))
        return [
            ProjectManpowerRow(
                project_id=pid, people=people, open_tasks=open_tasks, total_tasks=total
            )
            for pid, people, open_tasks, total in rows.all()
            if pid is not None
        ]

    async def load_for_employees(
        self, employee_ids: Sequence[uuid.UUID], now: datetime
    ) -> dict[uuid.UUID, TaskLoad]:
        """Open and overdue task counts per assignee, in ONE grouped query.

        Deliberately unscoped by caller: this feeds the per-department rollup,
        whose own authorization decides which employees may be asked about, and
        it returns counts only - never a title, an id, or anything that would let
        a caller read a task they cannot otherwise see.

        "Open" is anything not DONE; a task with no due date can never be
        overdue. Employees with nothing open are simply absent from the result,
        so callers should default to an empty `TaskLoad`.
        """
        if not employee_ids:
            return {}
        rows = await self._session.execute(
            select(
                Task.assignee_id,
                func.count(),
                func.count().filter(Task.due_date.is_not(None), Task.due_date < now),
            )
            .where(Task.assignee_id.in_(employee_ids), Task.status != TaskStatus.DONE)
            .group_by(Task.assignee_id)
        )
        return {
            assignee: TaskLoad(open_tasks=int(open_n or 0), overdue=int(late or 0))
            for assignee, open_n, late in rows.all()
            if assignee is not None
        }

    def add(self, task: Task) -> None:
        """Persist an already-built Task.

        `create` builds one from a `TaskCreate`; a recurring instance is
        built from the task before it instead, so it needs this door rather
        than a schema round-trip that would drop the series id.
        """
        self._session.add(task)

    # --- recurrence --------------------------------------------------------- #
    async def recurring_due(self, cadences: Sequence[TaskCadence]) -> Sequence[Task]:
        """Live recurring tasks that might owe a next instance.

        The newest instance of each series only - an older one is history and
        must never seed a second copy. `series_id` is null on the 509 tasks
        that predate this, so those group by their own id and become the first
        instance of their own series the first time one is generated.
        """
        newest = (
            select(
                func.coalesce(Task.series_id, Task.id).label("series"),
                func.max(Task.due_date).label("latest"),
            )
            .where(
                Task.cadence.in_(cadences),
                Task.recurrence_active.is_(True),
                Task.due_date.is_not(None),
            )
            .group_by(func.coalesce(Task.series_id, Task.id))
            .subquery()
        )
        rows = await self._session.scalars(
            select(Task)
            .join(
                newest,
                and_(
                    func.coalesce(Task.series_id, Task.id) == newest.c.series,
                    Task.due_date == newest.c.latest,
                ),
            )
            .where(
                Task.cadence.in_(cadences),
                Task.recurrence_active.is_(True),
            )
        )
        return list(rows)

    async def entities_with_recent_task(
        self, assignee_id: uuid.UUID, since: date
    ) -> frozenset[uuid.UUID]:
        """Work entities this person already has a task against.

        THE dedupe for the untracked-work detector, and it needs no table of
        its own: a task the detector raised is open and points at the entity,
        so the next sweep sees that entity as tracked and says nothing.

        Open tasks OR anything created since `since`, which is what extends
        the silence past completion. Without the second half, finishing
        today's detected task would earn another one tomorrow, forever.
        """
        rows = await self._session.scalars(
            select(Task.project_id).where(
                Task.assignee_id == assignee_id,
                Task.project_id.is_not(None),
                or_(Task.status != TaskStatus.DONE, Task.created_at >= since),
            )
        )
        return frozenset(entity_id for entity_id in rows.all() if entity_id is not None)

    async def recurring_without_a_due_date(self, cadences: Sequence[TaskCadence]) -> Sequence[Task]:
        """Recurring tasks that can never generate, because nothing says when.

        391 of the 509 live recurring tasks are in this state. The sweep has
        to skip them - there is no date to step from, and inventing one would
        create 391 tasks out of a guess - but skipping SILENTLY is how
        `cadence` became a label nothing read in the first place.
        """
        rows = await self._session.scalars(
            select(Task).where(
                Task.cadence.in_(cadences),
                Task.recurrence_active.is_(True),
                Task.due_date.is_(None),
            )
        )
        return list(rows)

    async def series_has_due_on_or_after(self, series: uuid.UUID, on_or_after: date) -> bool:
        """Whether this series already has an instance due at or after a date.

        THE idempotency check. Without it a sweep that runs hourly creates a
        task an hour; with it, running ten times a day or re-running after an
        outage produces exactly one.
        """
        found = await self._session.scalar(
            select(Task.id)
            .where(
                func.coalesce(Task.series_id, Task.id) == series,
                Task.due_date >= on_or_after,
            )
            .limit(1)
        )
        return found is not None

    async def flush(self) -> None:
        """Persist in-place mutations the service made on a fetched Task."""
        await self._session.flush()

    async def delete(self, task: Task) -> None:
        await self._session.delete(task)
        await self._session.flush()
