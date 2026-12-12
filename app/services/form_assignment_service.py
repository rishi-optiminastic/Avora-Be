"""Who has to fill in which form, and filling it in.

Forms reach people two ways:

- HR sends a published form by hand (`assign`).
- The daily job (`run_due`) sends the two onboarding forms on their own: the
  new-joiner form to each joiner N days after their start date, and the buddy
  form to that joiner's buddy M days after it. It looks at every active
  employee rather than hooking the three places an employee is created, so
  nobody is missed whichever way they arrived, and a buddy who arrives later
  from Circle still gets their form. One assignment per (trigger, joiner) ever:
  re-running is harmless and a rejoiner is never asked twice.

A joiner with no buddy when the buddy form is due never blocks anything: the
form waits as NEEDS_BUDDY, HR is told once, and it goes out as soon as a buddy
is on file.

The same job sends the three probation review forms (see `probation_forms`):
to the probationer, to their manager (or NEEDS_MANAGER, mirroring the buddy
path), and to the HR pool, where any HR or admin may claim it by submitting.
"Today" is the org's day (its timezone), never the server's.

Telling people (email + in-app) happens after the assignments are saved and
each send is caught on its own, so a mail failure can never undo an
assignment or, by rolling back, cause the same mail to go out twice.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from app.core.config import Settings
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.models.employee import Employee, Role
from app.models.form import (
    AssignmentStatus,
    Form,
    FormAssignment,
    FormFieldType,
    FormStage,
    FormStatus,
    FormTrigger,
)
from app.models.notification import NotificationKind
from app.repositories.audit import AuditRepository
from app.repositories.employee import EmployeeRepository
from app.repositories.form import FormAssignmentRepository, FormRepository, FormResponseRepository
from app.schemas.auth import CurrentUser
from app.schemas.form import (
    PROBATION_TRIGGER_ORDER,
    PROBATION_TRIGGERS,
    AssignmentCreate,
    AssignmentDetail,
    AssignmentRead,
    ProbationRestartResult,
    SubmissionWrite,
)
from app.services.audience import AudienceResolver
from app.services.email_service import EmailService
from app.services.form_answers import check_answers
from app.services.form_emails import (
    form_assigned_email,
    hr_pool_form_email,
    missing_buddy_email,
    missing_manager_email,
)
from app.services.form_scoring import field_weights, score_answers
from app.services.form_settlement import Settle, Situation, is_unsent, settle, usable_buddy
from app.services.form_stages import fields_for_stage, first_stage, next_stage
from app.services.form_views import can_manage_forms, to_answer, to_assignment, to_read, to_summary
from app.services.notification_service import NotificationService
from app.services.probation_forms import (
    OVERSEEABLE_PROBATION,
    ProbationFormLink,
    is_pool,
    is_probation_form,
    is_review_due,
    probation_values,
)

logger = get_logger("app.forms")

SYSTEM_ACTOR = "system:forms"
_DEFAULT_DUE = 7
_MAX_DUE_AHEAD = 365
_FORMS_PATH = "/dashboard/forms"


# --- pure rules (unit-tested directly) ------------------------------------ #
def opens_on(start: date, days: int | None) -> date:
    return start + timedelta(days=days or 0)


def is_due(employee: Employee, form: Form, today: date) -> bool:
    """Send this triggered form for this joiner today?

    Only people with a joining date on record (from Circle, or set by HR), who
    started on or after the form went live, once the set number of days has
    passed. Without a joining date there is no telling a new joiner from
    existing staff added to Avora later, so nobody is guessed at: HR can send
    the form by hand."""
    start = employee.hire_date
    if start is None or form.auto_assign_since is None or not employee.is_active:
        return False
    return start >= form.auto_assign_since and opens_on(start, form.trigger_days) <= today


@dataclass
class RunResult:
    created: int = 0
    activated: int = 0
    cancelled: int = 0


class FormAssignmentService:
    def __init__(
        self,
        forms: FormRepository,
        assignments: FormAssignmentRepository,
        responses: FormResponseRepository,
        employees: EmployeeRepository,
        notifications: NotificationService,
        email: EmailService,
        audit: AuditRepository,
        settings: Settings,
        probation: ProbationFormLink,
    ) -> None:
        self._forms = forms
        self._assignments = assignments
        self._responses = responses
        self._employees = employees
        self._notifications = notifications
        self._email = email
        self._audit = audit
        self._settings = settings
        self._probation = probation
        # One definition of "who does this reach", shared with events.
        self._audience = AudienceResolver(employees)

    # --- the person filling it in ---------------------------------------- #
    async def mine(self, caller: CurrentUser) -> list[AssignmentRead]:
        """Their own forms, plus, for HR and admins, the unclaimed HR probation
        forms they could fill in."""
        today = await self._today()
        rows = list(await self._assignments.for_assignee(caller.employee_id, today=today))
        if can_manage_forms(caller):
            rows = list(await self._assignments.pool_for(caller.employee_id, today=today)) + rows
        return [to_assignment(r) for r in rows]

    async def detail(self, caller: CurrentUser, assignment_id: uuid.UUID) -> AssignmentDetail:
        row = await self._assignments.get_named(assignment_id)
        if row is None:
            raise NotFoundError()
        assignment = row[0]
        # Someone who wrote an earlier half is no longer the assignee, but the
        # form is still partly theirs: they see what they wrote, and nothing
        # the next person has written since.
        wrote_some = caller.employee_id in await self._responses.contributor_ids(assignment.id)
        may_open = self._may_open(caller, assignment, await self._today())
        # A probation review is also readable by whoever runs the review: the
        # reporting manager holds the form itself after the handover, but the
        # people above them only ever see it through the checklist, and a
        # status line they cannot open is not a review they can run.
        oversees = not may_open and await self._oversees_probation(caller, assignment)
        if not may_open and not oversees and not wrote_some:
            raise NotFoundError()
        # Someone reading it through oversight gets the whole form, not a half:
        # `own_half_only` is the employee-after-handover case alone.
        own_half_only = wrote_some and not may_open and not oversees
        form = await self._forms.get(assignment.form_id)
        if form is None:  # pragma: no cover - cascades with the form
            raise NotFoundError()
        fields = await self._forms.fields_of(form.id)
        response = await self._responses.for_assignment(assignment.id)
        answers = (
            (await self._responses.answers_for([response.id])).get(response.id, [])
            if response
            else []
        )
        if own_half_only:
            # An appraisal's second half is the manager's assessment of them;
            # it is not the employee's to read just because they started the
            # form. They keep their own words and nothing else.
            answers = [a for a in answers if a.answered_by_id == caller.employee_id]
        if assignment.assignee_id != caller.employee_id and not is_pool(assignment):
            # HR/admin reading someone else's answers is a sensitive read (5.7).
            await self._audit.append(
                actor=str(caller.employee_id),
                action="form.answers.view",
                target=f"assignment:{assignment.id}",
            )
        summary = to_summary(
            form, question_count=sum(f.type is not FormFieldType.SECTION for f in fields)
        )
        scored, total = score_answers(field_weights(fields), [to_answer(a) for a in answers])
        details = None
        if is_probation_form(assignment.trigger) and assignment.subject_id is not None:
            found = await self._probation.subject_details([assignment.subject_id])
            details = found.get(assignment.subject_id)
        # The half THIS caller is being asked for. The page shows the rest
        # read-only rather than offering fields the submit would reject.
        mine = (
            [f.id for f in fields_for_stage(fields, assignment.stage)]
            if (assignment.assignee_id == caller.employee_id or is_pool(assignment))
            and not own_half_only
            else []
        )
        return AssignmentDetail(
            **to_assignment(row).model_dump(),
            form=to_read(form, fields, summary),
            answers=scored,
            weighted_total=total if response else None,
            subject_details=details,
            stage=assignment.stage,
            my_field_ids=mine,
            next_stage=next_stage(fields, assignment.stage),
            own_half_only=own_half_only,
        )

    async def submit(
        self, caller: CurrentUser, assignment_id: uuid.UUID, payload: SubmissionWrite
    ) -> AssignmentDetail:
        # Locked: a double-click submits once, the second gets a 409. Two people
        # in HR submitting the shared HR form at once queue here too: the
        # first claims it, the second finds it submitted.
        assignment = await self._assignments.get_for_update(assignment_id)
        # Only the assignee submits; HR can read it but never answer for
        # someone. The one exception is the shared HR probation form.
        if assignment is None or not (
            assignment.assignee_id == caller.employee_id or _may_claim(caller, assignment)
        ):
            raise NotFoundError()
        if not self._may_open(caller, assignment, await self._today()):
            raise NotFoundError()
        if assignment.status is not AssignmentStatus.PENDING:
            raise ConflictError("This form has already been submitted.")
        fields = await self._forms.fields_of(assignment.form_id)
        # Only this stage's questions are validated and stored. On an ordinary
        # form that is all of them; on a two-stage one it is the half this
        # person owns, which is also why the manager cannot overwrite what the
        # employee wrote - those fields are not theirs to submit.
        mine = fields_for_stage(fields, assignment.stage)
        rows = check_answers(mine, payload.answers)
        now = datetime.now(UTC)
        assignment.assignee_id = caller.employee_id  # claims the HR pool form
        await self._responses.append(
            assignment=assignment, respondent_id=caller.employee_id, submitted_at=now, answers=rows
        )

        following = next_stage(fields, assignment.stage)
        if following is None:
            assignment.status = AssignmentStatus.SUBMITTED
            assignment.submitted_at = now
        else:
            await self._hand_over(assignment, following, now)
        await self._assignments.flush()
        if assignment.status is AssignmentStatus.SUBMITTED:
            # The checklist and the probation panel care about a FINISHED form.
            # Ticking the MANAGER's steps at the handover would claim their half
            # was done before anyone had written it.
            await self._probation.on_submitted(assignment)
        else:
            # The employee HAS finished their half, though, and the form has
            # moved on. Saying so is the difference between a checklist that
            # tracks the review and one that sits still for a week.
            await self._probation.on_handed_over(assignment)
        await self._audit.append(
            actor=str(caller.employee_id),
            action="form.submit" if following is None else "form.stage_submit",
            target=f"assignment:{assignment.id}",
        )
        return await self.detail(caller, assignment.id)

    async def _hand_over(
        self, assignment: FormAssignment, following: FormStage, now: datetime
    ) -> None:
        """Pass a part-filled form to whoever owes the next half.

        Only the MANAGER stage exists after the employee's, so the next holder
        is the submitter's reporting manager. With nobody on file the form waits
        as NEEDS_MANAGER - the same state the probation manager form uses - and
        goes out when HR sets one, rather than being lost or landing on an
        arbitrary person.
        """
        assignment.stage = following
        assignment.handed_over_at = now
        submitter = (
            await self._employees.get(assignment.assignee_id)
            if assignment.assignee_id is not None
            else None
        )
        # An appraisal IS about the person who wrote the first half, and
        # recording that is what lets the nightly sweep find their current
        # manager (and cancel the form properly if they leave).
        if assignment.subject_id is None and submitter is not None:
            assignment.subject_id = submitter.id
        manager = (
            await self._employees.get(submitter.manager_id)
            if submitter is not None and submitter.manager_id is not None
            else None
        )
        if manager is not None and manager.is_active:
            assignment.assignee_id = manager.id
            assignment.status = AssignmentStatus.PENDING
            # Cleared so the forms scheduler tells the NEW holder it is theirs.
            assignment.notified_at = None
        else:
            assignment.assignee_id = None
            assignment.status = AssignmentStatus.NEEDS_MANAGER

    # --- HR --------------------------------------------------------------- #
    async def assign(
        self, caller: CurrentUser, form_id: uuid.UUID, payload: AssignmentCreate
    ) -> list[AssignmentRead]:
        form = await self._forms.get(form_id)
        if form is None or not can_manage_forms(caller):
            raise NotFoundError()
        if form.status is not FormStatus.PUBLISHED:
            raise ConflictError("Publish the form before sending it.")
        # Resolved here, never taken from the client: "everyone" has to mean
        # everyone active right now, and a named list has to be checked.
        recipients = await self._audience.resolve(payload.audience)
        if payload.subject_id is not None:
            about = await self._employees.get(payload.subject_id)
            if about is None or not about.is_active:
                raise ValidationError("The person this form is about must be a current employee.")
        today = await self._today()
        if payload.due_on is not None and payload.due_on < today:
            raise ValidationError("The due date can't be in the past.")
        if payload.due_on is not None and payload.due_on > today + timedelta(days=_MAX_DUE_AHEAD):
            raise ValidationError("Pick a due date within the next year.")
        due_on = payload.due_on or today + timedelta(days=form.due_days)
        # Anyone who already holds this form is skipped rather than given a
        # second copy. Sending to "everyone" twice is a normal thing to do -
        # a late joiner, a nudge - and it must top up, not duplicate.
        already = await self._assignments.assignee_ids_for_form(form.id)
        # A two-stage form starts with whoever owes the first half; the second
        # holder is worked out at handover, from the first one's manager.
        opening = first_stage(await self._forms.fields_of(form.id))
        created: list[FormAssignment] = []
        for person in recipients:
            if person.id in already:
                continue
            created.append(
                await self._assignments.add(
                    form_id=form.id,
                    assignee_id=person.id,
                    subject_id=payload.subject_id,
                    trigger=FormTrigger.MANUAL,
                    status=AssignmentStatus.PENDING,
                    available_on=today,
                    due_on=due_on,
                    assigned_by=caller.employee_id,
                    stage=opening,
                )
            )
        await self._audit.append(
            actor=str(caller.employee_id),
            action="form.assign",
            target=f"form:{form.id}:{payload.audience.kind.value}:{len(created)}",
        )
        # Nobody is mailed from inside this request: if it rolled back after
        # sending, people would get links to forms that don't exist, and a
        # retry would mail them twice. The forms scheduler tells them on its
        # next run, after this has been committed. The form already shows in
        # their list.
        return [await self._read(a.id) for a in created]

    async def for_form(self, caller: CurrentUser, form_id: uuid.UUID) -> list[AssignmentRead]:
        form = await self._forms.get(form_id)
        if form is None or not can_manage_forms(caller):
            raise NotFoundError()
        return [to_assignment(r) for r in await self._assignments.for_form(form.id)]

    async def needs_buddy(self, caller: CurrentUser) -> list[AssignmentRead]:
        if not can_manage_forms(caller):
            raise NotFoundError()
        rows = await self._assignments.with_status(AssignmentStatus.NEEDS_BUDDY)
        return [to_assignment(r) for r in rows]

    async def needs_manager(self, caller: CurrentUser) -> list[AssignmentRead]:
        if not can_manage_forms(caller):
            raise NotFoundError()
        rows = await self._assignments.with_status(AssignmentStatus.NEEDS_MANAGER)
        return [to_assignment(r) for r in rows]

    async def send_probation_form(
        self, caller: CurrentUser, employee_id: uuid.UUID, trigger: FormTrigger
    ) -> AssignmentRead:
        """Send one probation review form for one person, now.

        The scheduler already does this when the review window opens
        (`_create_probation_due`). This is the same act, on demand, for the
        cases the clock does not cover: a probation that was extended, a form
        published after someone's window opened, a manager who was only put on
        file today.

        Deliberately the SAME assignment values (`probation_values`) and the
        same `on_opened` checklist tick as the automatic path. A hand-rolled
        "manual" send would carry FormTrigger.MANUAL, which would leave the
        checklist step untouched and the answers outside the probation panel -
        a form that looks sent but moves nothing.
        """
        if not can_manage_forms(caller):
            raise NotFoundError()
        if trigger not in PROBATION_TRIGGERS:
            raise ValidationError("That is not a probation review form.")

        subject = await self._employees.get(employee_id)
        if subject is None or not subject.is_active:
            raise NotFoundError()

        live = await self._forms.published_for_trigger(trigger)
        if not live:
            raise ConflictError(
                "No published form for this step yet. Build and publish one in Forms first."
            )
        form = live[0]

        # One assignment per (trigger, subject), ever - the same rule the
        # database enforces. Re-sending would hand somebody a second copy of a
        # form they may already have answered.
        if employee_id in await self._assignments.subjects_with(trigger):
            raise ConflictError("That form has already gone out for this person.")

        today = await self._today()
        ends = await self._probation.end_dates([subject])
        ends_on = ends.get(subject.id)
        if ends_on is None:
            raise ConflictError(
                "This person has no probation end date, so there is no review to send."
            )
        assignment = await self._issue_probation_form(form, subject, ends_on, today)
        # Ticks the checklist step this form owns, as Avora rather than as the
        # person who pressed the button - it was the form going out that
        # settled the step, not a human judgement.
        await self._probation.on_opened(assignment)
        await self._audit.append(
            actor=str(caller.employee_id),
            action="form.probation_send",
            target=f"employee:{employee_id}:{trigger.value}",
        )
        # Nobody is mailed from inside this request: a rollback after sending
        # would leave links to an assignment that does not exist. The forms
        # scheduler tells them on its next run; it is already in their list.
        return await self._read(assignment.id)

    async def resend_probation_form(
        self, caller: CurrentUser, employee_id: uuid.UUID, trigger: FormTrigger
    ) -> AssignmentRead:
        """Email a probation form that is already out to whoever owes it, now.

        The other half of sending. `send_probation_form` CREATES the
        assignment and refuses a second copy - correctly, since
        `uq_form_assignments_trigger_subject` allows only one. But a form that
        exists and has not been answered had no way to be chased: the
        scheduler mails an assignment exactly ONCE (`notified_at`), so a form
        issued before someone could act on it was never mentioned again.

        Goes through the scheduler's own path - same template, same in-app
        notification, same `notified_at` stamp - so a chase and an automatic
        send are the same email, and the HR mailbox holds a copy of both.
        """
        if not can_manage_forms(caller):
            raise NotFoundError()
        if trigger not in PROBATION_TRIGGERS:
            raise ValidationError("That is not a probation review form.")
        subject = await self._employees.get(employee_id)
        if subject is None or not subject.is_active:
            raise NotFoundError()

        assignment = await self._resend_target(employee_id, trigger)
        if assignment.status is AssignmentStatus.SUBMITTED:
            raise ConflictError("That form is already in - there is nothing to send again.")
        form = await self._forms.get(assignment.form_id)
        if form is None:  # pragma: no cover - the FK makes this unreachable
            raise ConflictError("The form behind this assignment no longer exists.")
        if assignment.assignee_id is None and not is_pool(assignment):
            raise ConflictError("Nobody holds this form yet, so there is nobody to send it to.")

        told = (
            await self._tell_pool(assignment, form)
            if is_pool(assignment)
            else await self._tell(assignment, form)
        )
        if not told:
            raise ConflictError(
                "That email could not be sent. Check the recipient is still active "
                "and has a work email on file."
            )
        await self._audit.append(
            actor=str(caller.employee_id),
            action="form.probation_resend",
            target=f"employee:{employee_id}:{trigger.value}",
        )
        return await self._read(assignment.id)

    async def _resend_target(self, employee_id: uuid.UUID, trigger: FormTrigger) -> FormAssignment:
        """The assignment a resend for `trigger` should chase.

        The manager's review is the second stage of the employee's own form,
        not a form of its own, so "email the manager again" has to find the
        SELF assignment once it has been handed over. Asking for MANAGER alone
        found nothing and answered "not gone out yet" for a review the manager
        was sitting on. Likewise the employee's half, once handed over, is done:
        chasing it would email the manager about the employee's part.
        """
        lookup = (
            (FormTrigger.PROBATION_SELF, FormTrigger.PROBATION_MANAGER)
            if trigger is FormTrigger.PROBATION_MANAGER
            else (trigger,)
        )
        rows = [
            row
            for row in await self._assignments.probation_for_subject(employee_id, lookup)
            if row.status is not AssignmentStatus.CANCELLED
        ]
        if trigger is FormTrigger.PROBATION_MANAGER:
            rows = [
                r
                for r in rows
                if r.trigger is FormTrigger.PROBATION_MANAGER or r.stage is FormStage.MANAGER
            ]
            if not rows:
                raise ConflictError(
                    "The manager's part opens once the employee submits theirs. "
                    "Chase the employee instead."
                )
        elif trigger is FormTrigger.PROBATION_SELF and rows and rows[0].stage is FormStage.MANAGER:
            raise ConflictError(
                "The employee has already submitted their part. It is with the manager now."
            )
        if not rows:
            raise ConflictError("That form has not gone out yet. Send it first.")
        return rows[0]

    async def _issue_probation_form(
        self, form: Form, subject: Employee, ends_on: date, today: date
    ) -> FormAssignment:
        """Create one probation assignment. The caller ticks the checklist.

        `stage` is NOT optional, and this is the one place that could forget
        it. On a two-stage form a null stage does not mean "start at the first
        stage" - it means "this form has no stages", so `fields_for_stage`
        hands the assignee BOTH halves and `next_stage` returns None, finishing
        the whole review on their submit with no handover to the reporting
        manager at all. The review merged into one two-stage form, so every
        probation assignment now needs one.
        """
        manager = (
            await self._employees.get(subject.manager_id)
            if subject.manager_id is not None
            else None
        )
        values = probation_values(form, subject, manager, ends_on, today)
        opening = first_stage(await self._forms.fields_of(form.id))
        return await self._assignments.add(**values, stage=opening)

    async def restart_probation_review(
        self, caller: CurrentUser, employee_id: uuid.UUID
    ) -> ProbationRestartResult:
        """Run this person's probation review again, from the top.

        For a review stuck in a state nobody can finish: forms that went out
        before the review was restructured, a reporting manager only put on
        file afterwards, a form that reached the wrong person. Sending another
        copy is refused by design - `uq_form_assignments_trigger_subject` is
        unique on (trigger, subject) for every non-manual form - so before
        this the only way out was editing the database by hand.

        Each existing probation form is REUSED rather than withdrawn and
        replaced, because that index does not exclude cancelled rows: a
        restart puts the row itself back to the start, which is also the
        honest shape, since it is the same review being run again. `stage`
        comes back as the form's first stage and `notified_at` is cleared, so
        the scheduler tells the assignee about it again on its next run.

        Triggers with nothing published are skipped rather than issued empty -
        after the manager evaluation merged into the self-assessment there is
        no separate manager form to send, and a restart that claimed to send
        one would put a tick on the checklist for something that never
        happened.

        Refused when any part of the review has been answered, or a decision
        is recorded: both are real work. A restart must not discard somebody's
        written answers, nor quietly un-decide an outcome they may already
        hold a letter for.
        """
        if not can_manage_forms(caller):
            raise NotFoundError()
        subject = await self._employees.get(employee_id)
        if subject is None or not subject.is_active:
            raise NotFoundError()
        if await self._probation.has_decision(employee_id):
            raise ConflictError(
                "This review already has a decision recorded. Change the decision "
                "instead of restarting the review."
            )

        # Everything that could refuse is checked BEFORE anything is written,
        # so a refusal never leaves a half-restarted review behind.
        today = await self._today()
        ends_on = (await self._probation.end_dates([subject])).get(subject.id)
        if ends_on is None:
            raise ConflictError(
                "This person has no probation end date, so there is no review to restart."
            )
        existing = {
            row.trigger: row
            for row in await self._assignments.probation_for_subject(
                employee_id, PROBATION_TRIGGER_ORDER
            )
        }
        for row in existing.values():
            if await self._responses.for_assignment(row.id) is not None:
                raise ConflictError(
                    "Part of this review has already been answered. Restarting it "
                    "would discard those answers."
                )

        # The checklist is cleared FIRST: `on_opened` below re-ticks what is
        # true of the forms that actually go out, and clearing afterwards
        # would wipe the ticks it had just written.
        steps_cleared = await self._probation.reset_checklist(employee_id)

        reset = 0
        issued: list[FormAssignment] = []
        for trigger in PROBATION_TRIGGER_ORDER:
            live = await self._forms.published_for_trigger(trigger)
            if not live:
                continue
            form = live[0]
            current = existing.get(trigger)
            if current is None:
                issued.append(await self._issue_probation_form(form, subject, ends_on, today))
                continue
            manager = (
                await self._employees.get(subject.manager_id)
                if subject.manager_id is not None
                else None
            )
            _back_to_the_start(
                current,
                probation_values(form, subject, manager, ends_on, today),
                first_stage(await self._forms.fields_of(form.id)),
            )
            issued.append(current)
            reset += 1
        for row in issued:
            await self._probation.on_opened(row)

        await self._audit.append(
            actor=str(caller.employee_id),
            action="form.probation_restart",
            target=(
                f"employee:{employee_id}:reset:{reset}"
                f":issued:{len(issued) - reset}:steps:{steps_cleared}"
            ),
        )
        return ProbationRestartResult(
            reset=reset,
            issued=len(issued) - reset,
            steps_cleared=steps_cleared,
            forms=[await self._read(row.id) for row in issued],
        )

    # --- the daily job ---------------------------------------------------- #
    async def run_due(self, today: date) -> RunResult:
        """Create today's automatic assignments. The caller commits, then calls
        `notify_due` and `alert_missing_buddies`."""
        result = RunResult()
        for trigger in (FormTrigger.NEW_JOINER, FormTrigger.BUDDY):
            live = await self._forms.published_for_trigger(trigger)
            if live:
                result.created += await self._create_due(live[0], today)
        for trigger in sorted(PROBATION_TRIGGERS):
            live = await self._forms.published_for_trigger(trigger)
            if live:
                result.created += await self._create_probation_due(live[0], today)
        await self._settle_unsent(today, result)
        return result

    async def org_today(self) -> date:
        return await self._probation.org_today()

    async def unnotified_ids(self, today: date) -> list[uuid.UUID]:
        return [a.id for a in await self._assignments.unnotified(today=today)]

    async def notify_one(self, assignment_id: uuid.UUID) -> bool:
        """Tell one assignee. The scheduler commits after EACH call, so a crash
        part-way through never forgets who was already mailed (and mails them
        again). Never raises for a mail failure; `notified_at` marks success."""
        # Skip-locked: if another scheduler is mailing this person right now,
        # leave it to them rather than mailing twice.
        assignment = await self._assignments.get_for_update(assignment_id, skip_locked=True)
        if assignment is None or not is_unsent(assignment):
            return False
        result = RunResult()
        # Re-checked here: things change between the sweep and the email.
        await self._apply_settlements([assignment], await self._today(), result)
        form = await self._forms.get(assignment.form_id)
        if form is None or assignment.status is not AssignmentStatus.PENDING:
            return False
        if is_pool(assignment):
            return await self._tell_pool(assignment, form)
        return await self._tell(assignment, form)

    async def notify_due(self, today: date) -> int:
        """Tell every untold assignee, in one transaction. For tests and
        one-off use; the scheduler uses `notify_one` per assignment."""
        told = 0
        for assignment_id in await self.unnotified_ids(today):
            told += int(await self.notify_one(assignment_id))
        return told

    async def alert_missing_managers(self) -> int:
        """Tell HR, once, about probationers whose manager form can't go out."""
        waiting = list(await self._assignments.claim_unalerted(AssignmentStatus.NEEDS_MANAGER))
        if not waiting:
            return 0
        people = await self._employees.get_many([a.subject_id for a in waiting if a.subject_id])
        names = sorted(people[a.subject_id].full_name for a in waiting if a.subject_id in people)
        subject, html = missing_manager_email(names=names, forms_url=self._url(_FORMS_PATH))
        if not await self._mail_hr(subject, html):
            return 0
        now = datetime.now(UTC)
        for assignment in waiting:
            assignment.hr_alerted_at = now
        await self._assignments.flush()
        return len(waiting)

    async def alert_missing_buddies(self) -> int:
        waiting = list(await self._assignments.claim_unalerted(AssignmentStatus.NEEDS_BUDDY))
        if not waiting:
            return 0
        joiners = await self._employees.get_many([a.subject_id for a in waiting if a.subject_id])
        names = sorted(joiners[a.subject_id].full_name for a in waiting if a.subject_id in joiners)
        subject, html = missing_buddy_email(joiner_names=names, forms_url=self._url(_FORMS_PATH))
        if not await self._mail_hr(subject, html):
            return 0
        now = datetime.now(UTC)
        for assignment in waiting:
            assignment.hr_alerted_at = now
        await self._assignments.flush()
        return len(waiting)

    async def _create_due(self, form: Form, today: date) -> int:
        done = await self._assignments.subjects_with(form.trigger)
        due = [
            joiner
            for joiner in await self._employees.list_all_active()
            if joiner.id not in done and is_due(joiner, form, today)
        ]
        buddies = await self._employees.get_many(
            [j.buddy_id for j in due if j.buddy_id is not None]
        )
        await self._assignments.add_many(
            [
                self._auto_values(
                    form, joiner, buddies.get(joiner.buddy_id) if joiner.buddy_id else None, today
                )
                for joiner in due
            ]
        )
        created = len(due)
        if created:
            await self._audit.append(
                actor=SYSTEM_ACTOR, action="form.auto_assign", target=f"form:{form.id}:{created}"
            )
        return created

    async def _create_probation_due(self, form: Form, today: date) -> int:
        done = await self._assignments.subjects_with(form.trigger)
        candidates = [e for e in await self._employees.list_all_active() if e.id not in done]
        ends = await self._probation.end_dates(candidates)
        due = [e for e in candidates if is_review_due(e, ends.get(e.id), form, today)]
        managers = await self._employees.get_many(
            [e.manager_id for e in due if e.manager_id is not None]
        )
        created: list[FormAssignment] = []
        opening = first_stage(await self._forms.fields_of(form.id))
        for person in due:
            manager = managers.get(person.manager_id) if person.manager_id else None
            values = probation_values(form, person, manager, ends[person.id], today)
            created.append(await self._assignments.add(**values, stage=opening))
        for assignment in created:
            await self._probation.on_opened(assignment)
        if created:
            await self._audit.append(
                actor=SYSTEM_ACTOR,
                action="form.auto_assign",
                target=f"form:{form.id}:{len(created)}",
            )
        return len(created)

    def _auto_values(
        self, form: Form, joiner: Employee, buddy: Employee | None, today: date
    ) -> dict[str, object]:
        values: dict[str, object] = {
            "form_id": form.id,
            "subject_id": joiner.id,
            "trigger": form.trigger,
            "available_on": opens_on(joiner.hire_date or today, form.trigger_days),
            "due_on": today + timedelta(days=form.due_days),
            "status": AssignmentStatus.PENDING,
        }
        if form.trigger is FormTrigger.NEW_JOINER:
            values["assignee_id"] = joiner.id
        elif usable_buddy(joiner, buddy):
            values["assignee_id"] = joiner.buddy_id
        else:
            # No buddy, or one who has since left: wait for a real one.
            values["status"] = AssignmentStatus.NEEDS_BUDDY
        return values

    async def _settle_unsent(self, today: date, result: RunResult) -> None:
        """Re-check everything not yet sent (see `form_settlement`)."""
        await self._apply_settlements(list(await self._assignments.unsent()), today, result)

    async def _apply_settlements(
        self, assignments: list[FormAssignment], today: date, result: RunResult
    ) -> None:
        if not assignments:
            return
        forms = await self._forms.get_many([a.form_id for a in assignments])
        live = await self._forms.live_triggers([f.family_id for f in forms.values()])
        people = await self._employees.get_many(
            [i for a in assignments for i in (a.subject_id, a.assignee_id) if i is not None]
        )
        related = await self._employees.get_many(
            [i for p in people.values() for i in (p.buddy_id, p.manager_id) if i is not None]
        )
        activated: list[FormAssignment] = []
        for assignment in assignments:
            form = forms.get(assignment.form_id)
            joiner = people.get(assignment.subject_id) if assignment.subject_id else None
            now = Situation(
                live_trigger=live.get(form.family_id) if form else None,
                joiner=joiner,
                assignee=people.get(assignment.assignee_id) if assignment.assignee_id else None,
                buddy=related.get(joiner.buddy_id) if joiner and joiner.buddy_id else None,
                manager=related.get(joiner.manager_id) if joiner and joiner.manager_id else None,
            )
            verdict = settle(assignment, now)
            self._apply(assignment, verdict, now, form, today, result)
            if verdict is Settle.TO_MANAGER:
                activated.append(assignment)
        await self._assignments.flush()
        for assignment in activated:
            await self._probation.on_opened(assignment)

    @staticmethod
    def _apply(
        assignment: FormAssignment,
        verdict: Settle,
        now: Situation,
        form: Form | None,
        today: date,
        result: RunResult,
    ) -> None:
        if verdict is Settle.CANCEL:
            assignment.status = AssignmentStatus.CANCELLED
            result.cancelled += 1
        elif verdict is Settle.TO_BUDDY and now.buddy is not None:
            assignment.assignee_id = now.buddy.id
            assignment.status = AssignmentStatus.PENDING
            assignment.due_on = today + timedelta(days=form.due_days if form else _DEFAULT_DUE)
            result.activated += 1
        elif verdict is Settle.WAIT_FOR_BUDDY:
            assignment.assignee_id = None
            assignment.status = AssignmentStatus.NEEDS_BUDDY
            assignment.hr_alerted_at = None  # HR needs to hear about this one
        elif verdict is Settle.TO_MANAGER and now.manager is not None:
            assignment.assignee_id = now.manager.id
            assignment.status = AssignmentStatus.PENDING
            assignment.due_on = today + timedelta(days=form.due_days if form else _DEFAULT_DUE)
            result.activated += 1
        elif verdict is Settle.WAIT_FOR_MANAGER:
            assignment.assignee_id = None
            assignment.status = AssignmentStatus.NEEDS_MANAGER
            assignment.hr_alerted_at = None

    # --- helpers ---------------------------------------------------------- #
    async def _oversees_probation(self, caller: CurrentUser, assignment: FormAssignment) -> bool:
        """Read-only oversight of a probation review, for the line above it.

        Deliberately NOT part of `_may_open`: that one also guards submitting,
        and a department head is not meant to fill in a review on a manager's
        behalf. It is also narrower than "probation" - see
        `OVERSEEABLE_PROBATION`. The first cut of this said "any probation
        form" and handed the reporting line HR's confidential feedback with
        it, which `test_hr_pool_first_submit_claims_it` caught.

        The scope is the one that already decides who may see the probation
        checklist, so this adds no reader who could not already see that the
        review exists - and never the subject reading their own.
        """
        if assignment.trigger not in OVERSEEABLE_PROBATION or assignment.subject_id is None:
            return False
        if assignment.subject_id == caller.employee_id:
            return False
        if assignment.status not in (AssignmentStatus.PENDING, AssignmentStatus.SUBMITTED):
            return False
        return await self._employees.can_read(caller, assignment.subject_id)

    @staticmethod
    def _may_open(caller: CurrentUser, assignment: FormAssignment, today: date) -> bool:
        """The assignee, once it has opened (HR and admins too, for their own
        forms: an HR joiner waits for day 15 like anyone). HR/admin may read
        anyone else's, except the probation reviews about themselves; the
        unclaimed HR pool form opens for them like their own."""
        if assignment.assignee_id == caller.employee_id:
            return assignment.available_on <= today and assignment.status in (
                AssignmentStatus.PENDING,
                AssignmentStatus.SUBMITTED,
            )
        if not can_manage_forms(caller):
            return False
        if is_probation_form(assignment.trigger) and assignment.subject_id == caller.employee_id:
            return False  # nobody reads their own probation evaluations
        if is_pool(assignment):
            return assignment.available_on <= today
        return True

    async def _read(self, assignment_id: uuid.UUID) -> AssignmentRead:
        row = await self._assignments.get_named(assignment_id)
        if row is None:  # pragma: no cover - just created
            raise NotFoundError()
        return to_assignment(row)

    async def _tell(self, assignment: FormAssignment, form: Form) -> bool:
        """Email + in-app note to the assignee. Never raises."""
        if assignment.assignee_id is None:
            return False
        people = await self._employees.get_many(
            [i for i in (assignment.assignee_id, assignment.subject_id) if i is not None]
        )
        person = people.get(assignment.assignee_id)
        if person is None or not person.is_active:
            return False
        about = people.get(assignment.subject_id) if assignment.subject_id else None
        subject_name = about.full_name if about and about.id != person.id else None
        link = f"{_FORMS_PATH}/fill/{assignment.id}"
        subject, html = form_assigned_email(
            recipient_name=person.full_name.split(" ")[0] or person.full_name,
            form_title=form.title,
            subject_name=subject_name,
            due_label=assignment.due_on.strftime("%d %b %Y") if assignment.due_on else None,
            form_url=self._url(link),
        )
        try:
            # The shared HR mailbox holds a copy of what was sent out. The two
            # HR loops below deliberately do NOT: they already mail every HR
            # person individually, so a copy per recipient would arrive N times.
            await self._email.send(to=person.work_email, subject=subject, html=html, copy_hr=True)
        except Exception as exc:
            logger.warning(
                "form_email_failed",
                extra={"assignment": str(assignment.id), "cause": type(exc).__name__},
            )
            return False
        await self._notifications.notify(
            recipient_id=person.id,
            kind=NotificationKind.SYSTEM,
            title=f"Your feedback: {form.title}",
            link=link,
            entity_type="form_assignment",
            entity_id=assignment.id,
        )
        assignment.notified_at = datetime.now(UTC)
        await self._assignments.flush()
        return True

    async def _tell_pool(self, assignment: FormAssignment, form: Form) -> bool:
        """Email + in-app note to every HR and admin, once, about a shared HR
        probation form. Never the person it is about. Never raises."""
        about = await self._employees.get(assignment.subject_id) if assignment.subject_id else None
        link = f"{_FORMS_PATH}/fill/{assignment.id}"
        subject, html = hr_pool_form_email(
            form_title=form.title,
            subject_name=about.full_name if about else None,
            due_label=assignment.due_on.strftime("%d %b %Y") if assignment.due_on else None,
            form_url=self._url(link),
        )
        told = False
        for person in await self._hr_people(exclude=assignment.subject_id):
            try:
                await self._email.send(to=person.work_email, subject=subject, html=html)
            except Exception:
                logger.warning("form_pool_email_failed", extra={"recipient": str(person.id)})
                continue
            told = True
            await self._notifications.notify(
                recipient_id=person.id,
                kind=NotificationKind.SYSTEM,
                title=f"HR review: {form.title}",
                link=link,
                entity_type="form_assignment",
                entity_id=assignment.id,
            )
        if told:
            assignment.notified_at = datetime.now(UTC)
            await self._assignments.flush()
        return told

    async def _hr_people(self, exclude: uuid.UUID | None = None) -> list[Employee]:
        people = {e.id: e for e in await self._employees.list_admins()}
        people.update({e.id: e for e in await self._employees.list_by_role(Role.HR)})
        return [p for p in people.values() if p.id != exclude]

    async def _mail_hr(self, subject: str, html: str) -> bool:
        sent = False
        for person in await self._hr_people():
            try:
                await self._email.send(to=person.work_email, subject=subject, html=html)
                sent = True
            except Exception:
                logger.warning("form_hr_email_failed", extra={"recipient": str(person.id)})
        return sent

    def _url(self, path: str) -> str:
        return f"{self._settings.app_base_url.rstrip('/')}{path}"

    async def _today(self) -> date:
        return await self._probation.org_today()


def _may_claim(caller: CurrentUser, assignment: FormAssignment) -> bool:
    """Any HR or admin may fill in the shared HR probation form, except the
    one about themselves."""
    return (
        is_pool(assignment)
        and can_manage_forms(caller)
        and assignment.subject_id != caller.employee_id
    )


def _back_to_the_start(
    row: FormAssignment, values: dict[str, object], opening: FormStage | None
) -> None:
    """Put one probation assignment back to the state a fresh send would give it.

    Every field a run through the review can move has to be named here. An
    unreset `submitted_at` or `handed_over_at` would leave the panel showing a
    form as finished while the questions sat open again, and an unreset
    `notified_at` would mean nobody is ever told the form is back - a review
    that looks restarted and moves nothing.
    """
    row.form_id = values["form_id"]  # type: ignore[assignment]
    row.trigger = values["trigger"]  # type: ignore[assignment]
    row.status = values["status"]  # type: ignore[assignment]
    row.available_on = values["available_on"]  # type: ignore[assignment]
    row.due_on = values["due_on"]  # type: ignore[assignment]
    # Absent for the HR pool, which nobody holds until someone submits it, so
    # a stale assignee from the last run has to be cleared rather than kept.
    row.assignee_id = values.get("assignee_id")  # type: ignore[assignment]
    row.stage = opening
    row.handed_over_at = None
    row.submitted_at = None
    row.notified_at = None
    row.hr_alerted_at = None
