"""Task business rules.

Reads are scoped in the repository. Writes are authorized here: you may assign a
task only to yourself, to someone within your visible scope (reuses the employee
scope), or to someone an admin granted you explicitly (`_can_assign_to`); and you
may delete only a task you assigned (or as admin). No FastAPI objects here
(Layering §4); every mutation is audited.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AuthorizationError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.models.employee import Role
from app.models.notification import NotificationKind, NotificationLevel
from app.models.task import Task, TaskCadence, TaskStatus
from app.models.task_comment import TaskComment
from app.repositories.assignment_grant import AssignmentGrantRepository
from app.repositories.audit import AuditRepository
from app.repositories.employee import EmployeeRepository
from app.repositories.target import TargetRepository
from app.repositories.task import TaskRepository
from app.repositories.task_comment import TaskCommentRepository
from app.repositories.work_entity import WorkEntityRepository
from app.schemas.auth import CurrentUser
from app.schemas.task import (
    ParsedTask,
    TaskBulkCreate,
    TaskCommentCreate,
    TaskCreate,
    TaskUpdate,
)
from app.services.email_service import EmailError, EmailService
from app.services.llm_service import LlmError, LlmService
from app.services.notification_service import NotificationService
from app.services.task_paste import parse_paste, resolve_named_tasks

logger = get_logger("app.task")

# An assignee updating their OWN task may report progress (move it on the board,
# update %, note blockers) and link it under a parent task — but not retitle,
# reassign, or write the review. Collaborators get the same write surface.
_ASSIGNEE_EDITABLE = frozenset(
    {"status", "remarks", "completion_pct", "blocked_reason", "attachments", "parent_task_id"}
)

# Window in which an identical comment from the same author is treated as a
# duplicate of the first (idempotent replay protection on the discussion thread).
_COMMENT_DEDUP_WINDOW = timedelta(seconds=30)

# At most one task-assignment EMAIL per recipient per this window — so assigning
# tasks one-by-one doesn't flood an inbox. The in-app notification still fires on
# every task; only the email is throttled (paste-import sends no email at all).
_ASSIGNMENT_EMAIL_WINDOW = timedelta(minutes=15)

# Most overdue tasks `/tasks/mine/overdue` returns. The reminder names the
# oldest and counts the rest; it never needs a whole backlog.
MY_OVERDUE_LIMIT = 50


def _moved_later(current: datetime | None, proposed: datetime | None) -> bool:
    """Whether a due date is being pushed out. A naive stored value (SQLite under
    test) is read as already-UTC rather than shifted by the machine's timezone."""
    if proposed is None or current is None:
        return proposed is not None
    cur = current if current.tzinfo else current.replace(tzinfo=UTC)
    new = proposed if proposed.tzinfo else proposed.replace(tzinfo=UTC)
    return new > cur


class TaskService:
    def __init__(
        self,
        tasks: TaskRepository,
        employees: EmployeeRepository,
        grants: AssignmentGrantRepository,
        entities: WorkEntityRepository,
        targets: TargetRepository,
        comments: TaskCommentRepository,
        audit: AuditRepository,
        notifications: NotificationService,
        email: EmailService,
        llm: LlmService,
    ) -> None:
        self._tasks = tasks
        self._employees = employees
        self._grants = grants
        self._entities = entities
        self._targets = targets
        self._comments = comments
        self._audit = audit
        self._notifications = notifications
        self._email = email
        self._llm = llm

    async def _can_assign_to(self, caller: CurrentUser, assignee_id: uuid.UUID) -> bool:
        """May this caller put a task on that person's plate?

        Three ways to earn it, in order of cost:
        1. It's your own work — anyone may plan a task for themselves.
        2. You manage them: a manager/senior manager/HR/admin assigning to
           someone inside their visible employee scope (Security rule 5.3).
        3. An admin/HR granted you the edge explicitly, for the authority the
           reporting tree can't express (see `AssignmentGrant`). The grant is
           assign-only — it deliberately does not widen the read scope.
        """
        if assignee_id == caller.employee_id:
            return True
        # Scope alone, NOT scope plus the manager role. `can_read` is already the
        # reporting line (EmployeeRepository._scope_clause): it returns the
        # caller's reports for a lead, their department for a senior manager, the
        # org for HR/admin, and only the caller themselves for everyone else -
        # including VIEWER - which branch 1 has already handled. Requiring the
        # MANAGER role on top meant a lead carrying the `employee`/`executive`
        # role could see their reports but not put a task on one.
        if await self._employees.can_read(caller, assignee_id):
            return True
        if caller.assigns_org_wide and await self._is_staff(assignee_id):
            return True
        return await self._grants.exists(caller.employee_id, assignee_id)

    async def _is_staff(self, employee_id: uuid.UUID) -> bool:
        """An active member of this workspace's own staff (never a visiting
        guest), which is everyone an org-wide assigner may put work on."""
        person = await self._employees.get(employee_id)
        return person is not None and person.is_active and not person.is_guest

    @staticmethod
    def _assigned_it(caller: CurrentUser, task: Task) -> bool:
        """An org-wide assigner fully manages the tasks they handed out, even for
        people they do not manage: without this a Head of Business could create
        a task for anyone but not fix its title or move its deadline."""
        return caller.assigns_org_wide and task.assigned_by_id == caller.employee_id

    async def _validate_project(self, project_id: uuid.UUID | None) -> None:
        if project_id is None:
            return
        entity = await self._entities.get(project_id)
        if entity is None or not entity.is_active:
            raise ValidationError("Unknown or inactive project.")

    async def _validate_target(self, caller: CurrentUser, target_id: uuid.UUID | None) -> None:
        """The goal this task serves, checked against what the caller may see.

        Scoped deliberately, unlike `_validate_project`: projects are an
        admin-curated catalogue everyone can name, while a target is somebody's
        goal with a number on it. Resolving one the caller cannot read would
        let them confirm it exists by id, so an out-of-scope target is reported
        as unknown rather than forbidden.
        """
        if target_id is None:
            return
        target = await self._targets.get_in_scope(caller, target_id)
        if target is None:
            raise ValidationError("Unknown target.")

    async def _validate_parent(
        self, caller: CurrentUser, parent_id: uuid.UUID | None, *, task_id: uuid.UUID | None
    ) -> None:
        """A parent link must point at a task the caller can see, must not be the
        task itself, and must not create a cycle (a task can't be its own ancestor).
        `task_id` is None on create (the task doesn't exist yet)."""
        if parent_id is None:
            return
        if task_id is not None and parent_id == task_id:
            raise ValidationError("A task can't be its own parent.")
        parent = await self._tasks.get_in_scope(caller, parent_id)
        if parent is None:
            raise ValidationError("Parent task not found or not visible to you.")
        # Walk up the parent's ancestry; reaching this task means a cycle. Bounded
        # by a guard so a pre-existing bad chain can never loop forever.
        ancestor: Task | None = parent
        for _ in range(100):
            if ancestor is None or ancestor.parent_task_id is None:
                return
            if ancestor.parent_task_id == task_id:
                raise ValidationError("That link would create a circular task chain.")
            ancestor = await self._tasks.get(ancestor.parent_task_id)

    async def list_for_caller(
        self,
        caller: CurrentUser,
        *,
        offset: int,
        limit: int,
        status: TaskStatus | None = None,
        cadence: TaskCadence | None = None,
        assignee_id: uuid.UUID | None = None,
        target_id: uuid.UUID | None = None,
        assigned_by_me: bool = False,
        involving_me: bool = False,
    ) -> tuple[Sequence[Task], int]:
        return await self._tasks.list_for_scope(
            caller,
            offset=offset,
            limit=limit,
            status=status,
            cadence=cadence,
            assignee_id=assignee_id,
            target_id=target_id,
            assigned_by=caller.employee_id if assigned_by_me else None,
            involving=caller.employee_id if involving_me else None,
        )

    async def my_overdue(self, caller: CurrentUser, now: datetime) -> Sequence[Task]:
        """The caller's own overdue open tasks (the once-a-day reminder), capped
        so a long backlog never turns a background poll into a big payload."""
        return await self._tasks.list_overdue_assigned_to(caller, now, limit=MY_OVERDUE_LIMIT)

    async def get_for_caller(self, caller: CurrentUser, task_id: uuid.UUID) -> Task:
        task = await self._tasks.get_in_scope(caller, task_id)
        if task is None:
            raise NotFoundError()
        return task

    async def create(self, caller: CurrentUser, payload: TaskCreate) -> Task:
        if not await self._can_assign_to(caller, payload.assignee_id):
            raise AuthorizationError()
        await self._validate_project(payload.project_id)
        await self._validate_target(caller, payload.target_id)
        await self._validate_parent(caller, payload.parent_task_id, task_id=None)
        task = await self._tasks.create(payload, assigned_by_id=caller.employee_id)
        await self._audit.append(
            actor=str(caller.employee_id),
            action="task.create",
            target=f"task:{task.id}:assignee:{payload.assignee_id}",
        )
        # Let the assignee know (no-op if a manager assigns a task to themselves).
        notified = await self._notifications.notify(
            recipient_id=payload.assignee_id,
            kind=NotificationKind.TASK_ASSIGNED,
            title=f"New task assigned: {payload.title}",
            link=f"/dashboard/goals/tasks?task={task.id}",
            entity_type="task",
            entity_id=task.id,
            actor_id=caller.employee_id,
        )
        # Mirror to email only when a notification was actually delivered (i.e.
        # not a self-assignment, which notify() drops) AND we haven't already
        # emailed this recipient about another task in the throttle window. The
        # count includes the notification we just created, so >1 means a prior
        # assignment already triggered an email — keeps one-by-one adds quiet.
        if notified is not None:
            recent = await self._notifications.recent_count(
                recipient_id=payload.assignee_id,
                kind=NotificationKind.TASK_ASSIGNED,
                within=_ASSIGNMENT_EMAIL_WINDOW,
            )
            if recent <= 1:
                await self._email_assignment(task, caller)
        return task

    async def _email_assignment(self, task: Task, caller: CurrentUser) -> None:
        """Email the assignee about their new task. Best-effort: a delivery
        failure must never roll back the assignment, so we swallow and log it."""
        recipient = await self._employees.get(task.assignee_id)
        assigner = await self._employees.get(caller.employee_id)
        if recipient is None:
            return
        assigned_by = assigner.full_name if assigner is not None else "Your manager"
        due_label = f"{task.due_date:%d %b %Y}" if task.due_date is not None else None
        try:
            await self._email.send_task_assigned(
                to=recipient.work_email,
                employee_name=recipient.full_name,
                task_title=task.title,
                assigned_by=assigned_by,
                due_label=due_label,
                link_path=f"/dashboard/goals/tasks?task={task.id}",
            )
        except EmailError:
            logger.warning("task_assigned_email_failed", extra={"task_id": str(task.id)})

    async def create_bulk(self, caller: CurrentUser, payload: TaskBulkCreate) -> list[Task]:
        """Create many tasks at once (the paste-import flow).

        Open to everyone, authorized per row by the same rule as a single task
        (`_can_assign_to`): yourself, your reporting tree, or a granted edge. A
        ROLE gate here refused team leads carrying the employee/executive role,
        whom the board offers this flow to. One out-of-scope assignee fails the
        whole batch (atomic; nothing is created)."""
        for item in payload.tasks:
            if not await self._can_assign_to(caller, item.assignee_id):
                raise AuthorizationError()
            await self._validate_project(item.project_id)
            await self._validate_target(caller, item.target_id)

        tasks = await self._tasks.create_many(payload.tasks, assigned_by_id=caller.employee_id)
        await self._audit.append(
            actor=str(caller.employee_id),
            action="task.create_bulk",
            target=f"count:{len(tasks)}",
        )
        # In-app notify each assignee (self-assignments drop). No email — a paste
        # of 30 tasks must not fire 30 emails.
        for task in tasks:
            await self._notifications.notify(
                recipient_id=task.assignee_id,
                kind=NotificationKind.TASK_ASSIGNED,
                title=f"New task assigned: {task.title}",
                link=f"/dashboard/goals/tasks?task={task.id}",
                entity_type="task",
                entity_id=task.id,
                actor_id=caller.employee_id,
            )
        return tasks

    async def parse_tasks(self, caller: CurrentUser, text: str) -> list[ParsedTask]:
        """Turn a pasted blob into structured tasks. Open to everyone; names
        resolve only against the caller's own visible roster, so someone with
        no reports can only ever match themselves.

        The deterministic parser runs first and handles the format people
        actually paste (a name header, then one task per line) with no model call
        at all - so the feature keeps working when the LLM is unconfigured or the
        provider is down, which is how it used to fail outright. The model is the
        fallback for text that carried no structure to read.

        Either way the assignee is resolved HERE, against the caller's visible
        roster, so a name can never resolve to someone outside their scope and
        the model is never trusted with an id.
        """
        roster = [(e.id, e.full_name) for e in await self._employees.all_in_scope(caller)]
        direct = parse_paste(text, roster)
        if direct.structured:
            return direct.tasks

        if not self._llm.task_parse_ready:
            # Nothing structured to read and no model to fall back on. Return
            # whatever the line split found rather than failing the paste - the
            # user reviews and edits every row before anything is created.
            if direct.tasks:
                return direct.tasks
            raise ValidationError(
                "Couldn't find any tasks in that text. Put each task on its own "
                "line, with a name and a dash above each group (e.g. 'Tushar -')."
            )
        try:
            named = await self._llm.parse_tasks(text)
        except LlmError as exc:
            logger.warning("task_parse_failed")
            if direct.tasks:
                return direct.tasks  # degraded but usable, and already reviewable
            raise ValidationError(
                "Couldn't read those tasks. Try again or add them manually."
            ) from exc
        resolved = resolve_named_tasks(named, roster)
        # The model found nothing either - prefer the line split over an empty
        # dialog, since the user can fix rows but cannot fix nothing.
        return resolved or direct.tasks

    async def update(self, caller: CurrentUser, task_id: uuid.UUID, payload: TaskUpdate) -> Task:
        task = await self._tasks.get_in_scope(caller, task_id)
        if task is None:
            raise NotFoundError()

        fields = payload.model_dump(exclude_unset=True)
        # Full edit for whoever runs the assignee: `_can_assign_to` already lets a
        # lead CREATE a task on their report and `delete` lets them remove one, so
        # gating edits on the MANAGER role alone left them able to make and destroy
        # a task but not fix a typo in it - the only repair was delete-and-recreate,
        # losing the id, comments and collaborators.
        #
        # Everyone else can only report progress (status/remarks/…) on a task they
        # own OR collaborate on - never retitle, reassign, or change the project.
        if not (await self._leads(caller, task.assignee_id) or self._assigned_it(caller, task)):
            may_report = (
                task.assignee_id == caller.employee_id
                or await self._tasks.is_collaborator(task_id, caller.employee_id)
            )
            if not may_report or not set(fields).issubset(_ASSIGNEE_EDITABLE):
                raise AuthorizationError()
        else:
            # Reassignment / re-project must stay valid and within scope.
            if payload.assignee_id is not None and not await self._can_assign_to(
                caller, payload.assignee_id
            ):
                raise AuthorizationError()
            if "project_id" in fields:
                await self._validate_project(payload.project_id)
            if "target_id" in fields:
                await self._validate_target(caller, payload.target_id)

        # A parent link (from anyone allowed to edit) must be a visible task and
        # must not create a cycle.
        if "parent_task_id" in fields:
            await self._validate_parent(caller, payload.parent_task_id, task_id=task_id)

        # A moved deadline is a fresh deadline, so escalation starts over. Without
        # this, a task that reached a tier kept `escalation_level` forever: it
        # could never escalate again however far past the new date it ran, and the
        # board went on badging it "Escalated" for a deadline that no longer
        # existed. Only a date moved FORWARD resets - pulling one in is not a
        # re-plan and must not clear a live escalation.
        if "due_date" in fields and _moved_later(task.due_date, payload.due_date):
            task.escalation_level = 0
            task.escalated = False

        # Defense in depth: the FE gates a move to Blocked behind a reason
        # prompt, but any other client could still send status=blocked bare —
        # reject it here too so a blocked task can never end up reason-less.
        effective_status = fields.get("status", task.status)
        if effective_status is TaskStatus.BLOCKED:
            effective_reason = fields.get("blocked_reason", task.blocked_reason)
            if not effective_reason or not effective_reason.strip():
                raise ValidationError("A blocked task needs a reason.")

        for key, value in fields.items():
            setattr(task, key, value)
        if "status" in fields:
            task.completed_at = datetime.now(UTC) if task.status is TaskStatus.DONE else None

        await self._tasks.flush()
        # A re-project must reflect the new project's name in the response — the
        # selectin relation still holds the pre-update link until refreshed.
        if "project_id" in fields:
            await self._tasks.reload_project_link(task)
        # Same for a re-targeted task: the selectin relation still holds the
        # old target until it is refreshed, so the response would name the goal
        # the task used to serve.
        if "target_id" in fields:
            await self._tasks.reload_target_link(task)
        await self._audit.append(
            actor=str(caller.employee_id),
            action="task.update",
            target=f"task:{task.id}",
        )
        return task

    async def _leads(self, caller: CurrentUser, assignee_id: uuid.UUID) -> bool:
        """Whether the caller runs the person this task is assigned to.

        `caller.is_manager` is a ROLE check, and a lead can carry the `employee`
        or `executive` role. OR-ing the reporting edge in gives those leads the
        same authority over their own team without widening anyone else: it is a
        strictly narrower test than scope, so a mere collaborator on someone
        else's task still gets nothing.
        """
        if caller.is_manager:
            # A manager's task scope used to be their employee scope, so the role
            # alone was enough. A task lead sees EVERY task, so a manager-role
            # task lead must still run the assignee, or the grant would hand out
            # edit rights to the whole company. HR/admin already read everyone.
            if not caller.assigns_org_wide or caller.role in (Role.ADMIN, Role.HR):
                return True
            if await self._employees.can_read(caller, assignee_id):
                return True
        assignee = await self._employees.get(assignee_id)
        return assignee is not None and assignee.manager_id == caller.employee_id

    async def escalate(self, caller: CurrentUser, task_id: uuid.UUID) -> Task:
        """Flag a task for attention (overdue/blocked). Manager-only, scoped.

        Two people hear about it: the assignee gets an in-app notification (the
        dashboard raises it as a pop-up), and the assignee's reporting manager
        gets an email so the escalation travels up the line, not just sideways.

        Repeatable by design: a manager can escalate the same task more than
        once to keep drawing attention. There is no "already escalated" guard —
        the flag simply stays set and both the notification and the manager email
        fire again (deliberately no dedupe or throttle), so a second escalation
        still lands.
        """
        task = await self._tasks.get_in_scope(caller, task_id)
        if task is None:
            raise NotFoundError()
        if not (await self._leads(caller, task.assignee_id) or self._assigned_it(caller, task)):
            raise AuthorizationError()
        task.escalated = True
        await self._tasks.flush()
        # Ping the assignee every time so each repeated escalation is felt.
        # notify() drops the self-case if a manager escalates a task assigned to
        # themselves.
        await self._notifications.notify(
            recipient_id=task.assignee_id,
            kind=NotificationKind.ESCALATION,
            title=f"Task escalated: {task.title}",
            level=NotificationLevel.WARNING,
            link=f"/dashboard/goals/tasks?task={task.id}",
            entity_type="task",
            entity_id=task.id,
            actor_id=caller.employee_id,
        )
        await self._email_escalation(task, caller)
        await self._audit.append(
            actor=str(caller.employee_id),
            action="task.escalate",
            target=f"task:{task.id}",
        )
        return task

    async def _email_escalation(self, task: Task, caller: CurrentUser) -> None:
        """Email an escalation to the assignee AND their reporting manager.

        The assignee is the one who has to act, so they get it directly rather
        than relying on being logged in to see the pop-up. The manager is CC'd so
        the escalation visibly travels up the line instead of sideways — and so
        neither of them has to forward it to the other.

        Whoever pressed the button is dropped from both lines: telling someone by
        email about their own action is noise, mirroring the actor==recipient drop
        in `notify()`. Best-effort — a delivery failure must never roll back the
        escalation.
        """
        assignee = await self._employees.get(task.assignee_id)
        if assignee is None or not assignee.work_email:
            logger.info("task_escalation_no_assignee_email", extra={"task_id": str(task.id)})
            return
        actor = await self._employees.get(caller.employee_id)
        manager = (
            await self._employees.get(assignee.manager_id)
            if assignee.manager_id is not None
            else None
        )
        cc = [
            manager.work_email
            for manager in (manager,)
            if manager is not None
            and manager.is_active
            and manager.work_email
            and manager.id != caller.employee_id
        ]
        if assignee.id == caller.employee_id and not cc:
            # A manager escalating their own task with nobody above them: the only
            # possible recipients are the person who pressed the button.
            return
        due_label = f"{task.due_date:%d %b %Y}" if task.due_date is not None else None
        try:
            await self._email.send_task_escalated(
                to=assignee.work_email,
                assignee_name=assignee.full_name,
                task_title=task.title,
                escalated_by=actor.full_name if actor is not None else "A manager",
                due_label=due_label,
                blocked_reason=task.blocked_reason,
                link_path=f"/dashboard/goals/tasks?task={task.id}",
                cc=cc,
            )
        except EmailError:
            logger.warning("task_escalated_email_failed", extra={"task_id": str(task.id)})

    async def appreciate(self, caller: CurrentUser, task_id: uuid.UUID, note: str | None) -> Task:
        """Send the assignee a kudos for completing a task. Manager (or the
        assigner) only, scoped, and only for tasks that are actually done.

        Notification-only by design: it re-uses the notification inbox rather
        than mutating the task, and can be sent more than once (each is a fresh
        thank-you). notify() drops the self-case if the manager both assigned
        and completed the task."""
        task = await self._tasks.get_in_scope(caller, task_id)
        if task is None:
            raise NotFoundError()
        if not (
            await self._leads(caller, task.assignee_id) or task.assigned_by_id == caller.employee_id
        ):
            raise AuthorizationError()
        if task.status != TaskStatus.DONE:
            raise ValidationError("Only a completed task can be appreciated.")
        clean_note = (note or "").strip() or None
        actor = await self._employees.get(caller.employee_id)
        who = actor.full_name if actor else "Your manager"
        await self._notifications.notify(
            recipient_id=task.assignee_id,
            kind=NotificationKind.APPRECIATION,
            title=f"{who} appreciated your work on “{task.title}”",
            body=clean_note,
            link=f"/dashboard/goals/tasks?task={task.id}",
            entity_type="task",
            entity_id=task.id,
            actor_id=caller.employee_id,
        )
        await self._audit.append(
            actor=str(caller.employee_id),
            action="task.appreciate",
            target=f"task:{task.id}",
        )
        return task

    async def delete(self, caller: CurrentUser, task_id: uuid.UUID) -> None:
        task = await self._tasks.get(task_id)
        if task is None:
            raise NotFoundError()
        # Only the assigner (or an admin) may delete.
        if not caller.is_admin and task.assigned_by_id != caller.employee_id:
            raise AuthorizationError()
        await self._tasks.delete(task)
        await self._audit.append(
            actor=str(caller.employee_id),
            action="task.delete",
            target=f"task:{task_id}",
        )

    # -- Collaborators -------------------------------------------------------- #
    async def _task_for_collaborator_change(self, caller: CurrentUser, task_id: uuid.UUID) -> Task:
        """Fetch a task the caller may change the collaborators of. Only the
        assigner, the assignee, or a manager/admin who can see it qualifies."""
        # (Who may be ADDED is a separate question, answered by `_can_assign_to`.)
        task = await self._tasks.get_in_scope(caller, task_id)
        if task is None:
            raise NotFoundError()
        if not (
            await self._leads(caller, task.assignee_id)
            or task.assigned_by_id == caller.employee_id
            or task.assignee_id == caller.employee_id
        ):
            raise AuthorizationError()
        return task

    async def add_collaborator(
        self, caller: CurrentUser, task_id: uuid.UUID, employee_id: uuid.UUID
    ) -> Task:
        task = await self._task_for_collaborator_change(caller, task_id)
        # Anyone the caller could hand the WHOLE task to may also be added to it.
        # A collaborator only reads and comments, so it is strictly the smaller
        # ask, and reusing `_can_assign_to` keeps the two rules from drifting.
        #
        # This used to test `can_read`, which counts the reporting tree but not
        # the explicit assignment grants. The picker is built from
        # `list_assignable`, which DOES count them, so every granted person was
        # offered in the dropdown and then refused by the API - a manager with a
        # grant could put someone on a task as its assignee but not as a
        # collaborator on it.
        if not await self._can_assign_to(caller, employee_id):
            raise AuthorizationError()
        await self._tasks.add_collaborator(task_id, employee_id)
        await self._tasks.reload_collaborators(task)
        await self._audit.append(
            actor=str(caller.employee_id),
            action="task.collaborator.add",
            target=f"task:{task_id}:employee:{employee_id}",
        )
        # Tell the new collaborator (self-add is dropped by notify()).
        await self._notifications.notify(
            recipient_id=employee_id,
            kind=NotificationKind.TASK_ASSIGNED,
            title=f"Added as a collaborator: {task.title}",
            link=f"/dashboard/goals/tasks?task={task.id}",
            entity_type="task",
            entity_id=task.id,
            actor_id=caller.employee_id,
        )
        return task

    async def remove_collaborator(
        self, caller: CurrentUser, task_id: uuid.UUID, employee_id: uuid.UUID
    ) -> Task:
        task = await self._task_for_collaborator_change(caller, task_id)
        await self._tasks.remove_collaborator(task_id, employee_id)
        await self._tasks.reload_collaborators(task)
        await self._audit.append(
            actor=str(caller.employee_id),
            action="task.collaborator.remove",
            target=f"task:{task_id}:employee:{employee_id}",
        )
        # Tell the removed person (self-remove is dropped by notify()).
        await self._notifications.notify(
            recipient_id=employee_id,
            kind=NotificationKind.TASK_ASSIGNED,
            title=f"Removed from a task: {task.title}",
            link=f"/dashboard/goals/tasks?task={task.id}",
            entity_type="task",
            entity_id=task.id,
            actor_id=caller.employee_id,
        )
        return task

    # -- Discussion thread ---------------------------------------------------- #
    async def list_comments(self, caller: CurrentUser, task_id: uuid.UUID) -> Sequence[TaskComment]:
        # Only people who can see the task may read its thread (404 otherwise so
        # we never leak that the task exists — mirrors the leave thread).
        if await self._tasks.get_in_scope(caller, task_id) is None:
            raise NotFoundError()
        return await self._comments.list_for_task(task_id)

    async def add_comment(
        self,
        caller: CurrentUser,
        task_id: uuid.UUID,
        payload: TaskCommentCreate,
        *,
        idempotency_key: str | None = None,
    ) -> TaskComment:
        task = await self._tasks.get_in_scope(caller, task_id)
        if task is None:
            raise NotFoundError()
        author_id = caller.employee_id

        # Idempotency. The client sends a fresh key per logical "send"; a replayed or
        # copied request carries the SAME key, so we return the original comment
        # instead of inserting a duplicate — a looped curl can't fill the thread.
        if idempotency_key is not None:
            prior = await self._comments.find_by_idempotency_key(
                author_id=author_id, idempotency_key=idempotency_key
            )
            if prior is not None:
                return prior
        else:
            # Keyless caller (old client / raw curl): fall back to a short content
            # window so an immediate double-submit still can't duplicate.
            prior = await self._comments.find_recent_duplicate(
                task_id=task_id,
                author_id=author_id,
                body=payload.body,
                since=datetime.now(UTC) - _COMMENT_DEDUP_WINDOW,
            )
            if prior is not None:
                return prior

        comment = await self._comments.insert_unique(
            task_id=task_id,
            author_id=author_id,
            body=payload.body,
            idempotency_key=idempotency_key,
        )
        await self._audit.append(
            actor=str(caller.employee_id),
            action="task.comment",
            target=f"task:{task_id}",
        )
        await self._notify_comment(task, comment, author_id)
        return comment

    async def _notify_comment(self, task: Task, comment: TaskComment, author_id: uuid.UUID) -> None:
        """Ping everyone on the task (assignee, assigner, collaborators) except the
        author when a message is posted. notify() also drops the self-case."""
        recipients = {task.assignee_id, *task.collaborator_ids}
        if task.assigned_by_id is not None:
            recipients.add(task.assigned_by_id)
        preview = comment.body if len(comment.body) <= 140 else f"{comment.body[:139]}…"
        for recipient_id in recipients:
            if recipient_id == author_id:
                continue
            await self._notifications.notify(
                recipient_id=recipient_id,
                kind=NotificationKind.TASK_COMMENT,
                title=f"New message on: {task.title}",
                body=preview,
                link=f"/dashboard/goals/tasks?task={task.id}",
                entity_type="task",
                entity_id=task.id,
                actor_id=author_id,
            )


def build_task_service(session: AsyncSession) -> TaskService:
    """A TaskService wired from a bare session.

    For callers with no FastAPI request behind them - the MCP server and the
    agent worker. The API builds the same object through `deps`; this exists
    so a third caller does not become a third copy of a ten-argument
    constructor that quietly drifts.
    """
    from app.core.config import get_settings
    from app.repositories.assignment_grant import AssignmentGrantRepository
    from app.repositories.audit import AuditRepository
    from app.repositories.employee import EmployeeRepository
    from app.repositories.notification import NotificationRepository
    from app.repositories.target import TargetRepository
    from app.repositories.task import TaskRepository
    from app.repositories.task_comment import TaskCommentRepository
    from app.repositories.work_entity import WorkEntityRepository
    from app.services.email_service import EmailService
    from app.services.llm_service import LlmService
    from app.services.notification_service import NotificationService

    settings = get_settings()
    return TaskService(
        TaskRepository(session),
        EmployeeRepository(session),
        AssignmentGrantRepository(session),
        WorkEntityRepository(session),
        TargetRepository(session),
        TaskCommentRepository(session),
        AuditRepository(session),
        NotificationService(NotificationRepository(session)),
        EmailService(settings),
        LlmService(settings),
    )
