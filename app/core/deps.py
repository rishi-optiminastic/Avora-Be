"""Shared FastAPI dependencies — wiring + auth + scoping.

This is the only place FastAPI's `Depends`/`Request` meet the service layer.
Auth dependencies re-derive identity, role and scope from the DB; they NEVER
trust a client-supplied role, team, or id (Golden rules #1, #2).
"""

from __future__ import annotations

import ipaddress
from collections.abc import AsyncIterator, Callable
from functools import lru_cache
from typing import Annotated

import jwt
from fastapi import Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import AuthenticationError, AuthorizationError, RateLimitError
from app.core.ratelimit import FixedWindowRateLimiter
from app.core.security import (
    TokenError,
    decode_better_auth_jwt,
    hash_device_token,
    verify_hmac_sha256,
)
from app.core.tenancy import (
    SHARED_SCHEMA,
    InvalidWorkspaceSlug,
    use_schema,
    use_shared_only,
    validate_schema_name,
    validate_slug,
)
from app.db.session import get_session
from app.models.employee import Role
from app.repositories.access import AccessRepository
from app.repositories.activity import ActivityRepository
from app.repositories.agent_device import AgentDeviceRepository
from app.repositories.agent_memory import AgentMemoryRepository
from app.repositories.agent_routine import AgentRoutineRepository
from app.repositories.agent_run import AgentRunRepository
from app.repositories.agent_thread import AgentThreadRepository
from app.repositories.agent_usage import AgentUsageRepository
from app.repositories.announcement import AnnouncementRepository
from app.repositories.assessment import AssessmentRepository
from app.repositories.assignment_grant import AssignmentGrantRepository
from app.repositories.attendance_override import AttendanceOverrideRepository
from app.repositories.attendance_policy import AttendancePolicyRepository
from app.repositories.attribution_correction import AttributionCorrectionRepository
from app.repositories.audit import AuditRepository
from app.repositories.auth_identity import AuthIdentityRepository
from app.repositories.browsing_hidden_domain import BrowsingHiddenDomainRepository
from app.repositories.category_rule import CategoryRuleRepository
from app.repositories.celebration_settings import CelebrationSettingsRepository
from app.repositories.changelog import ChangelogRepository
from app.repositories.circle_record import CircleRecordRepository
from app.repositories.compensation import CompensationRepository
from app.repositories.device import DeviceRepository
from app.repositories.document import DocumentRepository
from app.repositories.employee import EmployeeRepository
from app.repositories.envsync import EnvSyncRepository
from app.repositories.eod_report import EodReportRepository
from app.repositories.eod_settings import EodSettingsRepository
from app.repositories.event import EventRepository
from app.repositories.festival import FestivalRepository
from app.repositories.form import (
    FormAssignmentRepository,
    FormRepository,
    FormResponseRepository,
)
from app.repositories.holiday import HolidayRepository
from app.repositories.idempotency import IdempotencyRepository
from app.repositories.invitation import InvitationRepository
from app.repositories.leave import LeaveRepository
from app.repositories.leave_allocation import LeaveAllocationRepository
from app.repositories.leave_comment import LeaveCommentRepository
from app.repositories.leave_policy import LeavePolicyRepository
from app.repositories.leave_tier_quota import LeaveTierQuotaRepository
from app.repositories.meeting_request import MeetingRequestRepository
from app.repositories.meeting_settings import MeetingSettingsRepository
from app.repositories.note import NoteRepository
from app.repositories.notification import NotificationRepository
from app.repositories.office_location import OfficeLocationRepository
from app.repositories.onboarding_config import OnboardingConfigRepository
from app.repositories.org_settings import OrgSettingsRepository
from app.repositories.out_of_office import OutOfOfficeRepository
from app.repositories.payout_verification import PayoutVerificationRepository
from app.repositories.payroll_adjustment import PayrollAdjustmentRepository
from app.repositories.payroll_receipt import PayrollReceiptRepository
from app.repositories.payroll_run import PayrollRunRepository
from app.repositories.payroll_settings import PayrollSettingsRepository
from app.repositories.payslip import PayslipRepository
from app.repositories.personal_access_token import PersonalAccessTokenRepository
from app.repositories.ping import PingRepository
from app.repositories.playbook import PlaybookRepository, PlaybookRunRepository
from app.repositories.probation_checklist import ProbationChecklistRepository
from app.repositories.probation_decision import ProbationDecisionRepository
from app.repositories.quick_meet import QuickMeetRepository
from app.repositories.recognition import RecognitionRepository
from app.repositories.regularization import RegularizationRepository
from app.repositories.reimbursement import ReimbursementRepository
from app.repositories.resignation import ResignationRepository
from app.repositories.reward import RewardRepository
from app.repositories.room import RoomRepository
from app.repositories.screenshot import ScreenshotRepository
from app.repositories.target import TargetRepository
from app.repositories.task import TaskRepository
from app.repositories.task_comment import TaskCommentRepository
from app.repositories.work_entity import WorkEntityRepository
from app.repositories.work_session import WorkSessionRepository
from app.repositories.workbook import WorkbookRepository
from app.repositories.worker_heartbeat import WorkerHeartbeatRepository
from app.repositories.workspace import WorkspaceRepository
from app.repositories.workspace_file import WorkspaceFileRepository
from app.schemas.auth import AuthIdentity, CurrentDevice, CurrentUser, EnvPrincipal
from app.services.access_people_service import AccessPeopleService
from app.services.access_request_service import AccessRequestService
from app.services.access_service import AccessService
from app.services.access_spend_service import AccessSpendService
from app.services.activity_service import ActivityService
from app.services.agent_admin_service import AgentAdminService
from app.services.agent_browser import AgentBrowser
from app.services.agent_budget import AgentBudget
from app.services.agent_chat_service import AgentChatService
from app.services.agent_device_service import AgentDeviceService
from app.services.agent_gateway import registry as browser_registry
from app.services.agent_integrations import AgentIntegrationService, provider_from
from app.services.agent_loop_service import AgentLoopService
from app.services.agent_memory_service import AgentMemoryService
from app.services.agent_model import OpenRouterClient
from app.services.agent_nudge_service import AgentNudgeService
from app.services.agent_people_reads import build_people_reads
from app.services.agent_routine_service import AgentRoutineService
from app.services.agent_run_service import AgentRunService
from app.services.agent_thread_service import AgentThreadService
from app.services.agent_tool_runtime import AgentToolRuntime
from app.services.announcement_service import AnnouncementService
from app.services.assessment_service import AssessmentService
from app.services.attendance_override_service import AttendanceOverrideService
from app.services.attendance_policy_service import AttendancePolicyService
from app.services.attendance_service import AttendanceService
from app.services.attribution_correction_service import AttributionCorrectionService
from app.services.attribution_service import AttributionService
from app.services.biometric_service import BiometricService
from app.services.browsing_privacy_service import BrowsingPrivacyService
from app.services.category_rule_service import CategoryRuleService
from app.services.celebration_service import CelebrationService
from app.services.changelog_service import ChangelogService
from app.services.circle_client import CircleClient
from app.services.circle_import_service import CircleImportService
from app.services.circle_record_service import CircleRecordService
from app.services.compensation_service import CompensationService
from app.services.dashboard_service import DashboardService
from app.services.device_health_service import DeviceHealthService
from app.services.device_service import DeviceService
from app.services.document_service import DocumentService
from app.services.email_service import EmailService
from app.services.employee_service import EmployeeService
from app.services.envsync_service import EnvSyncService
from app.services.eod_service import EodService
from app.services.eod_settings_service import EodSettingsService
from app.services.event_service import EventService
from app.services.form_assignment_service import FormAssignmentService
from app.services.form_service import FormService
from app.services.holiday_service import HolidayService
from app.services.hr_service import HRService
from app.services.idempotency import IdempotencyService
from app.services.invitation_service import InvitationService
from app.services.leave_allocation_service import LeaveAllocationService
from app.services.leave_policy_service import LeavePolicyService
from app.services.leave_service import LeaveService
from app.services.llm_credit_service import LlmCreditService
from app.services.llm_service import LlmService
from app.services.meeting_booking_service import MeetingBookingService
from app.services.meeting_request_service import MeetingRequestService
from app.services.meeting_service import MeetingService
from app.services.monitoring_gate import MonitoringGateService
from app.services.monitoring_service import MonitoringService
from app.services.note_service import NoteService
from app.services.notification_service import NotificationService
from app.services.office_location_service import OfficeLocationService
from app.services.onboarding_service import OnboardingService
from app.services.org_settings_service import OrgSettingsService
from app.services.out_of_office_service import OutOfOfficeService
from app.services.pat_service import PatService
from app.services.payout_verification_service import PayoutVerificationService
from app.services.payroll_adjustment_service import PayrollAdjustmentService
from app.services.payroll_receipt_service import PayrollReceiptService
from app.services.payroll_service import PayrollService
from app.services.ping_service import PingService
from app.services.playbook_service import PlaybookService
from app.services.probation_form_panel import ProbationFormPanelService
from app.services.probation_forms import ProbationFormLink
from app.services.probation_service import ProbationService
from app.services.recognition_service import RecognitionService
from app.services.reconciliation_service import ReconciliationService
from app.services.regularization_service import RegularizationService
from app.services.reimbursement_service import ReimbursementService
from app.services.resignation_service import ResignationService
from app.services.reward_service import RewardService
from app.services.room_service import RoomService
from app.services.screenshot_service import ScreenshotService
from app.services.target_service import TargetService
from app.services.task_service import TaskService
from app.services.untracked_work_service import UntrackedWorkService
from app.services.work_entity_service import WorkEntityService
from app.services.work_session_service import WorkSessionService
from app.services.workbook_service import WorkbookService
from app.services.worker_health_service import WorkerHealthService
from app.services.workspace_file_service import WorkspaceFileService
from app.services.workspace_service import WorkspaceService

# --------------------------------------------------------------------------- #
# Primitives
# --------------------------------------------------------------------------- #
SettingsDep = Annotated[Settings, Depends(get_settings)]


# The header the dashboard sends to say which workspace it is showing. It is a
# CLAIM: `_resolve_workspace` checks the caller is actually a member before the
# session is pointed anywhere, so naming someone else's workspace gets a 403
# rather than their data.
WORKSPACE_HEADER = "X-Avora-Workspace"


async def _resolve_workspace(
    session: AsyncSession,
    settings: Settings,
    jwks_client: jwt.PyJWKClient,
    authorization: str | None,
    requested: str | None,
) -> str:
    """The Postgres schema this request reads and writes.

    Order matters. The membership lookup runs against `public` BEFORE the
    session is pointed at any workspace, because "which workspaces may this
    email enter" is exactly the question that cannot be answered from inside
    one.

    A request that names no workspace gets the first workspace, which still
    lives in `public`. That is what keeps every agent, HR webhook and biometric
    push working untouched: they were written when Avora had one workspace and
    they still behave as if it does, down to the schema their queries land in.
    """
    if requested is None:
        return SHARED_SCHEMA

    slug = validate_slug(requested)
    if slug == validate_slug(settings.primary_workspace_slug):
        # The original workspace is what every pre-existing credential already
        # means, so naming it is never an escalation - and gating it on a
        # membership row would lock out all 28 people the moment one was missed.
        return SHARED_SCHEMA

    # Any OTHER workspace has to be earned. Machine callers (no Bearer token)
    # cannot reach one at all: their credentials predate workspaces and say
    # nothing about which company they belong to.
    identity = _verify_identity(settings, jwks_client, authorization)
    await use_shared_only(session)
    workspaces = WorkspaceRepository(session)
    workspace = await workspaces.get_by_slug(slug)
    if workspace is None or workspace.provisioned_at is None:
        raise AuthorizationError("That workspace is not available.")
    if not await workspaces.is_member(workspace.id, identity.email):
        # 403, not 404: the person asked for a named workspace, and pretending
        # it does not exist would make a revoked grant look like a bug.
        raise AuthorizationError("You do not have access to that workspace.")
    return validate_schema_name(workspace.schema_name)


async def get_db(
    settings: SettingsDep,
    jwks_client: JwksClientDep,
    authorization: Annotated[str | None, Header()] = None,
    x_avora_workspace: Annotated[str | None, Header()] = None,
) -> AsyncIterator[AsyncSession]:
    """A session already pointed at one workspace's schema.

    Every repository depends on this, so the `search_path` is set before any
    query in the request can run. That is what makes the workspace boundary
    something the connection enforces rather than something 57 repositories
    have to remember.
    """
    async for session in get_session():
        try:
            schema = await _resolve_workspace(
                session, settings, jwks_client, authorization, x_avora_workspace
            )
        except InvalidWorkspaceSlug as exc:
            raise AuthorizationError("That workspace key is not valid.") from exc
        await use_schema(session, schema)
        yield session


DbDep = Annotated[AsyncSession, Depends(get_db)]


# --------------------------------------------------------------------------- #
# Repository providers
# --------------------------------------------------------------------------- #
def get_employee_repo(db: DbDep) -> EmployeeRepository:
    return EmployeeRepository(db)


def get_assignment_grant_repo(db: DbDep) -> AssignmentGrantRepository:
    return AssignmentGrantRepository(db)


def get_device_repo(db: DbDep) -> DeviceRepository:
    return DeviceRepository(db)


def get_activity_repo(db: DbDep) -> ActivityRepository:
    return ActivityRepository(db)


def get_screenshot_repo(db: DbDep) -> ScreenshotRepository:
    return ScreenshotRepository(db)


def get_ping_repo(db: DbDep) -> PingRepository:
    return PingRepository(db)


def get_work_entity_repo(db: DbDep) -> WorkEntityRepository:
    return WorkEntityRepository(db)


def get_audit_repo(db: DbDep) -> AuditRepository:
    return AuditRepository(db)


def get_invitation_repo(db: DbDep) -> InvitationRepository:
    return InvitationRepository(db)


def get_idempotency_repo(db: DbDep) -> IdempotencyRepository:
    return IdempotencyRepository(db)


def get_idempotency_service(
    repo: Annotated[IdempotencyRepository, Depends(get_idempotency_repo)],
) -> IdempotencyService:
    return IdempotencyService(repo)


IdempotencyServiceDep = Annotated[IdempotencyService, Depends(get_idempotency_service)]

# Opt-in replay protection. A route reads this header and hands it to
# IdempotencyService.run(...); absent (None) means no protection (back-compat).
# The param name maps to the `Idempotency-Key` request header.
IdempotencyKeyHeader = Annotated[str | None, Header(max_length=64)]


def get_task_repo(db: DbDep) -> TaskRepository:
    return TaskRepository(db)


def get_task_comment_repo(db: DbDep) -> TaskCommentRepository:
    return TaskCommentRepository(db)


def get_target_repo(db: DbDep) -> TargetRepository:
    return TargetRepository(db)


def get_leave_repo(db: DbDep) -> LeaveRepository:
    return LeaveRepository(db)


def get_resignation_repo(db: DbDep) -> ResignationRepository:
    return ResignationRepository(db)


def get_reimbursement_repo(db: DbDep) -> ReimbursementRepository:
    return ReimbursementRepository(db)


def get_payroll_adjustment_repo(db: DbDep) -> PayrollAdjustmentRepository:
    return PayrollAdjustmentRepository(db)


def get_festival_repo(db: DbDep) -> FestivalRepository:
    return FestivalRepository(db)


def get_celebration_settings_repo(db: DbDep) -> CelebrationSettingsRepository:
    return CelebrationSettingsRepository(db)


def get_leave_policy_repo(db: DbDep) -> LeavePolicyRepository:
    return LeavePolicyRepository(db)


def get_leave_allocation_repo(db: DbDep) -> LeaveAllocationRepository:
    return LeaveAllocationRepository(db)


def get_leave_tier_quota_repo(db: DbDep) -> LeaveTierQuotaRepository:
    return LeaveTierQuotaRepository(db)


def get_note_repo(db: DbDep) -> NoteRepository:
    return NoteRepository(db)


def get_workbook_repo(db: DbDep) -> WorkbookRepository:
    return WorkbookRepository(db)


def get_notification_repo(db: DbDep) -> NotificationRepository:
    return NotificationRepository(db)


def get_leave_comment_repo(db: DbDep) -> LeaveCommentRepository:
    return LeaveCommentRepository(db)


def get_holiday_repo(db: DbDep) -> HolidayRepository:
    return HolidayRepository(db)


def get_announcement_repo(db: DbDep) -> AnnouncementRepository:
    return AnnouncementRepository(db)


def get_changelog_repo(db: DbDep) -> ChangelogRepository:
    return ChangelogRepository(db)


def get_work_session_repo(db: DbDep) -> WorkSessionRepository:
    return WorkSessionRepository(db)


def get_category_rule_repo(db: DbDep) -> CategoryRuleRepository:
    return CategoryRuleRepository(db)


def get_browsing_hidden_domain_repo(db: DbDep) -> BrowsingHiddenDomainRepository:
    return BrowsingHiddenDomainRepository(db)


def get_attribution_correction_repo(db: DbDep) -> AttributionCorrectionRepository:
    return AttributionCorrectionRepository(db)


def get_attendance_policy_repo(db: DbDep) -> AttendancePolicyRepository:
    return AttendancePolicyRepository(db)


def get_regularization_repo(db: DbDep) -> RegularizationRepository:
    return RegularizationRepository(db)


def get_compensation_repo(db: DbDep) -> CompensationRepository:
    return CompensationRepository(db)


def get_onboarding_config_repo(db: DbDep) -> OnboardingConfigRepository:
    return OnboardingConfigRepository(db)


def get_payroll_settings_repo(db: DbDep) -> PayrollSettingsRepository:
    return PayrollSettingsRepository(db)


def get_org_settings_repo(db: DbDep) -> OrgSettingsRepository:
    return OrgSettingsRepository(db)


def get_payroll_run_repo(db: DbDep) -> PayrollRunRepository:
    return PayrollRunRepository(db)


def get_payslip_repo(db: DbDep) -> PayslipRepository:
    return PayslipRepository(db)


def get_payout_verification_repo(db: DbDep) -> PayoutVerificationRepository:
    return PayoutVerificationRepository(db)


def get_document_repo(db: DbDep) -> DocumentRepository:
    return DocumentRepository(db)


def get_workspace_file_repo(db: DbDep) -> WorkspaceFileRepository:
    return WorkspaceFileRepository(db)


def get_envsync_repo(db: DbDep) -> EnvSyncRepository:
    return EnvSyncRepository(db)


def get_pat_repo(db: DbDep) -> PersonalAccessTokenRepository:
    return PersonalAccessTokenRepository(db)


# --------------------------------------------------------------------------- #
# Service providers
# --------------------------------------------------------------------------- #
def get_email_service(settings: SettingsDep) -> EmailService:
    return EmailService(settings)


def get_quick_meet_repo(db: DbDep) -> QuickMeetRepository:
    return QuickMeetRepository(db)


def get_meeting_request_repo(db: DbDep) -> MeetingRequestRepository:
    return MeetingRequestRepository(db)


def get_meeting_settings_repo(db: DbDep) -> MeetingSettingsRepository:
    return MeetingSettingsRepository(db)


def get_meeting_service(
    settings: SettingsDep,
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    quick_meet: Annotated[QuickMeetRepository, Depends(get_quick_meet_repo)],
) -> MeetingService:
    return MeetingService(settings, employees, audit, quick_meet)


def get_auth_identity_repo(db: DbDep) -> AuthIdentityRepository:
    return AuthIdentityRepository(db)


def get_employee_service(
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    grants: Annotated[AssignmentGrantRepository, Depends(get_assignment_grant_repo)],
    pings: Annotated[PingRepository, Depends(get_ping_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    settings: SettingsDep,
    auth_identities: Annotated[AuthIdentityRepository, Depends(get_auth_identity_repo)],
) -> EmployeeService:
    return EmployeeService(employees, grants, pings, audit, settings, auth_identities)


def get_hr_service(
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> HRService:
    return HRService(employees, audit)


def get_device_service(
    settings: SettingsDep,
    devices: Annotated[DeviceRepository, Depends(get_device_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    screenshots: Annotated[ScreenshotRepository, Depends(get_screenshot_repo)],
    activity: Annotated[ActivityRepository, Depends(get_activity_repo)],
    gate: Annotated[MonitoringGateService, Depends(get_monitoring_gate)],
) -> DeviceService:
    return DeviceService(settings, devices, employees, audit, screenshots, activity, gate)


def get_monitoring_service(
    activity: Annotated[ActivityRepository, Depends(get_activity_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    rules: Annotated[CategoryRuleRepository, Depends(get_category_rule_repo)],
    hidden: Annotated[BrowsingHiddenDomainRepository, Depends(get_browsing_hidden_domain_repo)],
) -> MonitoringService:
    return MonitoringService(activity, employees, rules, hidden)


def get_browsing_privacy_service(
    hidden: Annotated[BrowsingHiddenDomainRepository, Depends(get_browsing_hidden_domain_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    settings: SettingsDep,
) -> BrowsingPrivacyService:
    return BrowsingPrivacyService(hidden, employees, audit, settings)


def get_org_settings_service(
    orgs: Annotated[OrgSettingsRepository, Depends(get_org_settings_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    settings: SettingsDep,
) -> OrgSettingsService:
    return OrgSettingsService(orgs, audit, settings)


def get_attendance_policy_service(
    policies: Annotated[AttendancePolicyRepository, Depends(get_attendance_policy_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> AttendancePolicyService:
    return AttendancePolicyService(policies, audit)


def get_onboarding_service(
    config_repo: Annotated[OnboardingConfigRepository, Depends(get_onboarding_config_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> OnboardingService:
    return OnboardingService(config_repo, audit)


OnboardingServiceDep = Annotated[OnboardingService, Depends(get_onboarding_service)]


def get_attendance_override_repo(db: DbDep) -> AttendanceOverrideRepository:
    return AttendanceOverrideRepository(db)


def get_attendance_service(
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    activity: Annotated[ActivityRepository, Depends(get_activity_repo)],
    sessions: Annotated[WorkSessionRepository, Depends(get_work_session_repo)],
    policy: Annotated[AttendancePolicyService, Depends(get_attendance_policy_service)],
    regularizations: Annotated[RegularizationRepository, Depends(get_regularization_repo)],
    overrides: Annotated[AttendanceOverrideRepository, Depends(get_attendance_override_repo)],
    holidays: Annotated[HolidayRepository, Depends(get_holiday_repo)],
    leaves: Annotated[LeaveRepository, Depends(get_leave_repo)],
    out_of_office: Annotated[OutOfOfficeRepository, Depends(get_out_of_office_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> AttendanceService:
    return AttendanceService(
        employees,
        activity,
        sessions,
        policy,
        regularizations,
        overrides,
        holidays,
        leaves,
        out_of_office,
        audit,
    )


def get_out_of_office_repo(db: Annotated[AsyncSession, Depends(get_db)]) -> OutOfOfficeRepository:
    return OutOfOfficeRepository(db)


def get_attendance_override_service(
    overrides: Annotated[AttendanceOverrideRepository, Depends(get_attendance_override_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> AttendanceOverrideService:
    return AttendanceOverrideService(overrides, employees, audit)


def get_biometric_service(
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    sessions: Annotated[WorkSessionRepository, Depends(get_work_session_repo)],
    policy: Annotated[AttendancePolicyService, Depends(get_attendance_policy_service)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> BiometricService:
    return BiometricService(employees, sessions, policy, audit)


def get_eod_report_repo(db: DbDep) -> EodReportRepository:
    return EodReportRepository(db)


def get_eod_settings_repo(db: DbDep) -> EodSettingsRepository:
    return EodSettingsRepository(db)


def get_eod_settings_service(
    repo: Annotated[EodSettingsRepository, Depends(get_eod_settings_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    settings: SettingsDep,
) -> EodSettingsService:
    return EodSettingsService(repo, audit, settings)


EodSettingsServiceDep = Annotated[EodSettingsService, Depends(get_eod_settings_service)]


def get_llm_service(settings: SettingsDep) -> LlmService:
    return LlmService(settings)


def get_agent_thread_repo(db: DbDep) -> AgentThreadRepository:
    return AgentThreadRepository(db)


def get_agent_chat_service(
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    threads: Annotated[AgentThreadRepository, Depends(get_agent_thread_repo)],
    tasks: Annotated[TaskService, Depends(get_task_service)],
    settings: SettingsDep,
    db: DbDep,
) -> AgentChatService:
    return AgentChatService(
        employees,
        threads,
        settings,
        tasks=tasks,
        people=build_people_reads(db),
        usage=AgentUsageRepository(db),
        runs=AgentRunRepository(db),
    )


AgentChatServiceDep = Annotated[AgentChatService, Depends(get_agent_chat_service)]


def get_agent_thread_service(
    threads: Annotated[AgentThreadRepository, Depends(get_agent_thread_repo)],
) -> AgentThreadService:
    return AgentThreadService(threads)


AgentThreadServiceDep = Annotated[AgentThreadService, Depends(get_agent_thread_service)]


def get_agent_routine_repo(db: DbDep) -> AgentRoutineRepository:
    return AgentRoutineRepository(db)


def get_agent_memory_repo(db: DbDep) -> AgentMemoryRepository:
    return AgentMemoryRepository(db)


def get_agent_run_repo(db: DbDep) -> AgentRunRepository:
    return AgentRunRepository(db)


def get_agent_run_service(
    caller: CurrentUserDep,
    runs: Annotated[AgentRunRepository, Depends(get_agent_run_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    tasks: Annotated[TaskService, Depends(get_task_service)],
    memories: Annotated[AgentMemoryRepository, Depends(get_agent_memory_repo)],
    routines: Annotated[AgentRoutineRepository, Depends(get_agent_routine_repo)],
    settings: SettingsDep,
    db: DbDep,
) -> AgentRunService:
    """The agent run API, wired for ONE caller.

    The tool runtime is built with the caller's own `CurrentUser`, so every
    read and write the agent makes carries the employee's scope rather than
    a service account's. That is what makes "the agent never sees more than
    the employee could" true at the bottom of the stack and not only at the
    top (CLAUDE.md 5.3).
    """
    # The employee's own browser, if one is connected to THIS process. None
    # is the ordinary case and not an error: a run without a browser simply
    # has no page tools, and the policy engine denies every page action -
    # correct, since there is no page.
    connection = browser_registry.for_employee(caller.employee_id)
    browser = (
        AgentBrowser(connection, allowed_domains=frozenset()) if connection is not None else None
    )
    runtime = AgentToolRuntime(
        caller,
        tasks,
        employees,
        memories=memories,
        browser=browser,
        integrations=provider_from(settings.composio_api_key),
        people=build_people_reads(db),
    )
    budget = AgentBudget(AgentUsageRepository(db))
    loop = AgentLoopService(runs, runtime, OpenRouterClient(settings), settings, budget=budget)
    return AgentRunService(
        runs, employees, runtime, loop, memories, routines, tasks, settings, budget=budget
    )


AgentRunServiceDep = Annotated[AgentRunService, Depends(get_agent_run_service)]


def get_agent_admin_service(
    runs: Annotated[AgentRunRepository, Depends(get_agent_run_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    db: DbDep,
) -> AgentAdminService:
    return AgentAdminService(runs, AgentUsageRepository(db), employees, audit)


AgentAdminServiceDep = Annotated[AgentAdminService, Depends(get_agent_admin_service)]


def get_agent_integration_service(settings: SettingsDep) -> AgentIntegrationService:
    return AgentIntegrationService(
        provider_from(settings.composio_api_key), settings.agent_integrations_return_url
    )


AgentIntegrationServiceDep = Annotated[
    AgentIntegrationService, Depends(get_agent_integration_service)
]


def get_agent_memory_service(
    memories: Annotated[AgentMemoryRepository, Depends(get_agent_memory_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
) -> AgentMemoryService:
    return AgentMemoryService(memories, employees)


AgentMemoryServiceDep = Annotated[AgentMemoryService, Depends(get_agent_memory_service)]


def get_agent_device_repo(db: DbDep) -> AgentDeviceRepository:
    return AgentDeviceRepository(db)


def get_agent_device_service(
    devices: Annotated[AgentDeviceRepository, Depends(get_agent_device_repo)],
    settings: SettingsDep,
) -> AgentDeviceService:
    # The registry is per-PROCESS state, not a dependency with a lifetime:
    # it holds live sockets, and a second one would answer for connections
    # it does not have.
    return AgentDeviceService(devices, browser_registry, settings)


AgentDeviceServiceDep = Annotated[AgentDeviceService, Depends(get_agent_device_service)]


def get_agent_routine_service(
    routines: Annotated[AgentRoutineRepository, Depends(get_agent_routine_repo)],
) -> AgentRoutineService:
    return AgentRoutineService(routines)


AgentRoutineServiceDep = Annotated[AgentRoutineService, Depends(get_agent_routine_service)]


def get_eod_service(
    reports: Annotated[EodReportRepository, Depends(get_eod_report_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    tasks: Annotated[TaskRepository, Depends(get_task_repo)],
    activity: Annotated[ActivityRepository, Depends(get_activity_repo)],
    screenshots: Annotated[ScreenshotRepository, Depends(get_screenshot_repo)],
    attendance: Annotated[AttendanceService, Depends(get_attendance_service)],
    policy: Annotated[AttendancePolicyService, Depends(get_attendance_policy_service)],
    llm: Annotated[LlmService, Depends(get_llm_service)],
    email: Annotated[EmailService, Depends(get_email_service)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    eod_settings: Annotated[EodSettingsService, Depends(get_eod_settings_service)],
    settings: SettingsDep,
) -> EodService:
    return EodService(
        reports,
        employees,
        tasks,
        activity,
        screenshots,
        attendance,
        policy,
        llm,
        email,
        notifications,
        audit,
        eod_settings,
        settings,
    )


EodServiceDep = Annotated[EodService, Depends(get_eod_service)]


def get_reconciliation_service(
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    sessions: Annotated[WorkSessionRepository, Depends(get_work_session_repo)],
    activity: Annotated[ActivityRepository, Depends(get_activity_repo)],
    policy: Annotated[AttendancePolicyService, Depends(get_attendance_policy_service)],
) -> ReconciliationService:
    return ReconciliationService(employees, sessions, activity, policy)


def get_regularization_service(
    regularizations: Annotated[RegularizationRepository, Depends(get_regularization_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    policy: Annotated[AttendancePolicyService, Depends(get_attendance_policy_service)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
    sessions: Annotated[WorkSessionRepository, Depends(get_work_session_repo)],
) -> RegularizationService:
    return RegularizationService(regularizations, employees, policy, audit, notifications, sessions)


def get_worker_heartbeat_repo(
    db: Annotated[AsyncSession, Depends(get_db)],
) -> WorkerHeartbeatRepository:
    return WorkerHeartbeatRepository(db)


def get_worker_health_service(
    heartbeats: Annotated[WorkerHeartbeatRepository, Depends(get_worker_heartbeat_repo)],
) -> WorkerHealthService:
    return WorkerHealthService(heartbeats)


def get_room_repo(db: Annotated[AsyncSession, Depends(get_db)]) -> RoomRepository:
    return RoomRepository(db)


def get_room_service(
    room: Annotated[RoomRepository, Depends(get_room_repo)],
    events: Annotated[EventRepository, Depends(get_event_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    celebrations: Annotated[CelebrationService, Depends(get_celebration_service)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> RoomService:
    return RoomService(room, events, employees, celebrations, audit)


def get_recognition_repo(db: Annotated[AsyncSession, Depends(get_db)]) -> RecognitionRepository:
    return RecognitionRepository(db)


def get_assessment_repo(db: DbDep) -> AssessmentRepository:
    return AssessmentRepository(db)


def get_assessment_service(
    assessments: Annotated[AssessmentRepository, Depends(get_assessment_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> AssessmentService:
    return AssessmentService(assessments, employees, notifications, audit)


def get_playbook_repo(db: DbDep) -> PlaybookRepository:
    return PlaybookRepository(db)


def get_playbook_run_repo(db: DbDep) -> PlaybookRunRepository:
    return PlaybookRunRepository(db)


def get_playbook_service(
    playbooks: Annotated[PlaybookRepository, Depends(get_playbook_repo)],
    runs: Annotated[PlaybookRunRepository, Depends(get_playbook_run_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> PlaybookService:
    return PlaybookService(playbooks, runs, employees, audit)


def get_untracked_work_service(
    activity: Annotated[ActivityRepository, Depends(get_activity_repo)],
    screenshots: Annotated[ScreenshotRepository, Depends(get_screenshot_repo)],
    entities: Annotated[WorkEntityRepository, Depends(get_work_entity_repo)],
    tasks: Annotated[TaskRepository, Depends(get_task_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> UntrackedWorkService:
    return UntrackedWorkService(activity, screenshots, entities, tasks, employees, audit)


def get_reward_repo(db: DbDep) -> RewardRepository:
    return RewardRepository(db)


def get_recognition_service(
    recognitions: Annotated[RecognitionRepository, Depends(get_recognition_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
    email: Annotated[EmailService, Depends(get_email_service)],
    rewards: Annotated[RewardRepository, Depends(get_reward_repo)],
) -> RecognitionService:
    return RecognitionService(recognitions, employees, audit, notifications, email, rewards)


def get_reward_service(
    rewards: Annotated[RewardRepository, Depends(get_reward_repo)],
    recognitions: Annotated[RecognitionRepository, Depends(get_recognition_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> RewardService:
    return RewardService(rewards, recognitions, employees, audit)


def get_out_of_office_service(
    entries: Annotated[OutOfOfficeRepository, Depends(get_out_of_office_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    leaves: Annotated[LeaveRepository, Depends(get_leave_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
    email: Annotated[EmailService, Depends(get_email_service)],
) -> OutOfOfficeService:
    return OutOfOfficeService(entries, employees, leaves, audit, notifications, email)


def get_category_rule_service(
    rules: Annotated[CategoryRuleRepository, Depends(get_category_rule_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> CategoryRuleService:
    return CategoryRuleService(rules, employees, audit)


def get_dashboard_service(
    tasks: Annotated[TaskRepository, Depends(get_task_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    activity: Annotated[ActivityRepository, Depends(get_activity_repo)],
    entities: Annotated[WorkEntityRepository, Depends(get_work_entity_repo)],
    leaves: Annotated[LeaveRepository, Depends(get_leave_repo)],
    attendance: Annotated[AttendanceService, Depends(get_attendance_service)],
    monitoring: Annotated[MonitoringService, Depends(get_monitoring_service)],
) -> DashboardService:
    return DashboardService(tasks, employees, activity, entities, leaves, attendance, monitoring)


def get_attribution_correction_service(
    corrections: Annotated[
        AttributionCorrectionRepository, Depends(get_attribution_correction_repo)
    ],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    entities: Annotated[WorkEntityRepository, Depends(get_work_entity_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> AttributionCorrectionService:
    return AttributionCorrectionService(corrections, employees, entities, audit)


def get_office_location_repo(db: DbDep) -> OfficeLocationRepository:
    return OfficeLocationRepository(db)


def get_work_session_service(
    sessions: Annotated[WorkSessionRepository, Depends(get_work_session_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    offices: Annotated[OfficeLocationRepository, Depends(get_office_location_repo)],
    policy: Annotated[AttendancePolicyService, Depends(get_attendance_policy_service)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
) -> WorkSessionService:
    return WorkSessionService(sessions, audit, offices, policy, employees)


def get_office_location_service(
    offices: Annotated[OfficeLocationRepository, Depends(get_office_location_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> OfficeLocationService:
    return OfficeLocationService(offices, audit)


OfficeLocationServiceDep = Annotated[OfficeLocationService, Depends(get_office_location_service)]


def get_monitoring_gate(
    work_sessions: Annotated[WorkSessionRepository, Depends(get_work_session_repo)],
    policy: Annotated[AttendancePolicyService, Depends(get_attendance_policy_service)],
) -> MonitoringGateService:
    return MonitoringGateService(work_sessions, policy)


def get_screenshot_service(
    screenshots: Annotated[ScreenshotRepository, Depends(get_screenshot_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    settings: SettingsDep,
    gate: Annotated[MonitoringGateService, Depends(get_monitoring_gate)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    policy: Annotated[AttendancePolicyService, Depends(get_attendance_policy_service)],
) -> ScreenshotService:
    return ScreenshotService(screenshots, employees, settings, gate, audit, policy)


def get_ping_service(
    pings: Annotated[PingRepository, Depends(get_ping_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> PingService:
    return PingService(pings, employees, audit)


def get_work_entity_service(
    entities: Annotated[WorkEntityRepository, Depends(get_work_entity_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> WorkEntityService:
    return WorkEntityService(entities, audit)


def get_attribution_service(
    activity: Annotated[ActivityRepository, Depends(get_activity_repo)],
    screenshots: Annotated[ScreenshotRepository, Depends(get_screenshot_repo)],
    entities: Annotated[WorkEntityRepository, Depends(get_work_entity_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
) -> AttributionService:
    return AttributionService(activity, screenshots, entities, employees)


def get_invitation_service(
    settings: SettingsDep,
    invitations: Annotated[InvitationRepository, Depends(get_invitation_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    email: Annotated[EmailService, Depends(get_email_service)],
) -> InvitationService:
    return InvitationService(settings, invitations, employees, audit, email)


def get_notification_service(
    notifications: Annotated[NotificationRepository, Depends(get_notification_repo)],
) -> NotificationService:
    return NotificationService(notifications)


def get_meeting_booking_service(
    settings: SettingsDep,
    requests: Annotated[MeetingRequestRepository, Depends(get_meeting_request_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    meeting_settings: Annotated[MeetingSettingsRepository, Depends(get_meeting_settings_repo)],
) -> MeetingBookingService:
    return MeetingBookingService(settings, requests, employees, meeting_settings)


def get_meeting_request_service(
    settings: SettingsDep,
    requests: Annotated[MeetingRequestRepository, Depends(get_meeting_request_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    meeting_settings: Annotated[MeetingSettingsRepository, Depends(get_meeting_settings_repo)],
    booking: Annotated[MeetingBookingService, Depends(get_meeting_booking_service)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> MeetingRequestService:
    return MeetingRequestService(
        settings, requests, employees, meeting_settings, booking, notifications, audit
    )


def get_device_health_service(
    devices: Annotated[DeviceRepository, Depends(get_device_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
) -> DeviceHealthService:
    return DeviceHealthService(devices, employees, notifications)


def get_activity_service(
    settings: SettingsDep,
    devices: Annotated[DeviceRepository, Depends(get_device_repo)],
    activity: Annotated[ActivityRepository, Depends(get_activity_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    gate: Annotated[MonitoringGateService, Depends(get_monitoring_gate)],
    health: Annotated[DeviceHealthService, Depends(get_device_health_service)],
) -> ActivityService:
    return ActivityService(settings, devices, activity, employees, audit, gate, health)


def get_llm_credit_service(
    settings: SettingsDep,
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
) -> LlmCreditService:
    return LlmCreditService(settings, employees, notifications)


LlmCreditServiceDep = Annotated[LlmCreditService, Depends(get_llm_credit_service)]


def get_note_service(
    notes: Annotated[NoteRepository, Depends(get_note_repo)],
) -> NoteService:
    return NoteService(notes)


def get_workbook_service(
    workbooks: Annotated[WorkbookRepository, Depends(get_workbook_repo)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> WorkbookService:
    return WorkbookService(workbooks, notifications, audit)


def get_agent_nudge_service(
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    devices: Annotated[DeviceRepository, Depends(get_device_repo)],
    pings: Annotated[PingRepository, Depends(get_ping_repo)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
    email: Annotated[EmailService, Depends(get_email_service)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> AgentNudgeService:
    return AgentNudgeService(employees, devices, pings, notifications, email, audit)


def get_task_service(
    tasks: Annotated[TaskRepository, Depends(get_task_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    grants: Annotated[AssignmentGrantRepository, Depends(get_assignment_grant_repo)],
    entities: Annotated[WorkEntityRepository, Depends(get_work_entity_repo)],
    targets: Annotated[TargetRepository, Depends(get_target_repo)],
    comments: Annotated[TaskCommentRepository, Depends(get_task_comment_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
    email: Annotated[EmailService, Depends(get_email_service)],
    llm: Annotated[LlmService, Depends(get_llm_service)],
) -> TaskService:
    return TaskService(
        tasks, employees, grants, entities, targets, comments, audit, notifications, email, llm
    )


def get_target_service(
    targets: Annotated[TargetRepository, Depends(get_target_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> TargetService:
    return TargetService(targets, employees, audit)


def get_envsync_service(
    repo: Annotated[EnvSyncRepository, Depends(get_envsync_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    settings: SettingsDep,
) -> EnvSyncService:
    return EnvSyncService(repo, employees, audit, settings)


EnvSyncServiceDep = Annotated[EnvSyncService, Depends(get_envsync_service)]


def get_pat_service(
    repo: Annotated[PersonalAccessTokenRepository, Depends(get_pat_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    settings: SettingsDep,
) -> PatService:
    return PatService(repo, audit, settings)


PatServiceDep = Annotated[PatService, Depends(get_pat_service)]


def get_leave_policy_service(
    policies: Annotated[LeavePolicyRepository, Depends(get_leave_policy_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> LeavePolicyService:
    return LeavePolicyService(policies, audit)


def get_leave_service(
    leaves: Annotated[LeaveRepository, Depends(get_leave_repo)],
    comments: Annotated[LeaveCommentRepository, Depends(get_leave_comment_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
    email: Annotated[EmailService, Depends(get_email_service)],
    policy: Annotated[LeavePolicyService, Depends(get_leave_policy_service)],
    holidays: Annotated[HolidayRepository, Depends(get_holiday_repo)],
    allocations: Annotated[LeaveAllocationRepository, Depends(get_leave_allocation_repo)],
    attendance_policy: Annotated[AttendancePolicyService, Depends(get_attendance_policy_service)],
    tiers: Annotated[LeaveTierQuotaRepository, Depends(get_leave_tier_quota_repo)],
) -> LeaveService:
    return LeaveService(
        leaves,
        comments,
        employees,
        audit,
        notifications,
        email,
        policy,
        holidays,
        allocations,
        attendance_policy,
        tiers,
    )


def get_probation_repo(db: DbDep) -> ProbationChecklistRepository:
    return ProbationChecklistRepository(db)


def get_probation_decision_repo(db: DbDep) -> ProbationDecisionRepository:
    return ProbationDecisionRepository(db)


def get_probation_service(
    items: Annotated[ProbationChecklistRepository, Depends(get_probation_repo)],
    decisions: Annotated[ProbationDecisionRepository, Depends(get_probation_decision_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    leave_policy: Annotated[LeavePolicyService, Depends(get_leave_policy_service)],
    attendance_policy: Annotated[AttendancePolicyService, Depends(get_attendance_policy_service)],
    email: Annotated[EmailService, Depends(get_email_service)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> ProbationService:
    return ProbationService(
        items, decisions, employees, (leave_policy, attendance_policy), email, audit
    )


def get_resignation_service(
    resignations: Annotated[ResignationRepository, Depends(get_resignation_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
    email: Annotated[EmailService, Depends(get_email_service)],
    leave_policy: Annotated[LeavePolicyService, Depends(get_leave_policy_service)],
) -> ResignationService:
    return ResignationService(resignations, employees, audit, notifications, email, leave_policy)


def get_reimbursement_service(
    reimbursements: Annotated[ReimbursementRepository, Depends(get_reimbursement_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
    settings: SettingsDep,
    payslips: Annotated[PayslipRepository, Depends(get_payslip_repo)],
) -> ReimbursementService:
    return ReimbursementService(reimbursements, employees, audit, notifications, settings, payslips)


def get_payroll_adjustment_service(
    adjustments: Annotated[PayrollAdjustmentRepository, Depends(get_payroll_adjustment_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> PayrollAdjustmentService:
    return PayrollAdjustmentService(adjustments, employees, audit)


def get_celebration_service(
    settings: Annotated[CelebrationSettingsRepository, Depends(get_celebration_settings_repo)],
    festivals: Annotated[FestivalRepository, Depends(get_festival_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    email: Annotated[EmailService, Depends(get_email_service)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    holidays: Annotated[HolidayRepository, Depends(get_holiday_repo)],
) -> CelebrationService:
    return CelebrationService(settings, festivals, employees, email, audit, holidays)


def get_leave_allocation_service(
    allocations: Annotated[LeaveAllocationRepository, Depends(get_leave_allocation_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    attendance_policy: Annotated[AttendancePolicyRepository, Depends(get_attendance_policy_repo)],
) -> LeaveAllocationService:
    return LeaveAllocationService(allocations, employees, audit, attendance_policy)


def get_holiday_service(
    holidays: Annotated[HolidayRepository, Depends(get_holiday_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> HolidayService:
    return HolidayService(holidays, audit)


def get_announcement_service(
    announcements: Annotated[AnnouncementRepository, Depends(get_announcement_repo)],
    holidays: Annotated[HolidayRepository, Depends(get_holiday_repo)],
    policy: Annotated[AttendancePolicyService, Depends(get_attendance_policy_service)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    email: Annotated[EmailService, Depends(get_email_service)],
) -> AnnouncementService:
    return AnnouncementService(announcements, holidays, policy, audit, employees, email)


def get_changelog_service(
    entries: Annotated[ChangelogRepository, Depends(get_changelog_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> ChangelogService:
    return ChangelogService(entries, audit)


def get_compensation_service(
    compensation: Annotated[CompensationRepository, Depends(get_compensation_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    settings: SettingsDep,
) -> CompensationService:
    return CompensationService(compensation, employees, audit, settings)


def get_workspace_repo(db: DbDep) -> WorkspaceRepository:
    return WorkspaceRepository(db)


def get_workspace_service(
    db: DbDep,
    workspaces: Annotated[WorkspaceRepository, Depends(get_workspace_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    settings: SettingsDep,
) -> WorkspaceService:
    return WorkspaceService(db, workspaces, employees, audit, settings)


WorkspaceServiceDep = Annotated[WorkspaceService, Depends(get_workspace_service)]


def get_event_repo(db: DbDep) -> EventRepository:
    return EventRepository(db)


def get_payroll_receipt_repo(db: DbDep) -> PayrollReceiptRepository:
    return PayrollReceiptRepository(db)


def get_payroll_receipt_service(
    receipts: Annotated[PayrollReceiptRepository, Depends(get_payroll_receipt_repo)],
    payroll_settings: Annotated[PayrollSettingsRepository, Depends(get_payroll_settings_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    settings: SettingsDep,
) -> PayrollReceiptService:
    return PayrollReceiptService(settings, receipts, payroll_settings, employees, audit)


def get_payroll_service(
    settings_repo: Annotated[PayrollSettingsRepository, Depends(get_payroll_settings_repo)],
    runs: Annotated[PayrollRunRepository, Depends(get_payroll_run_repo)],
    payslips: Annotated[PayslipRepository, Depends(get_payslip_repo)],
    compensation: Annotated[CompensationRepository, Depends(get_compensation_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    attendance: Annotated[AttendanceService, Depends(get_attendance_service)],
    policy: Annotated[AttendancePolicyService, Depends(get_attendance_policy_service)],
    leaves: Annotated[LeaveRepository, Depends(get_leave_repo)],
    holidays: Annotated[HolidayRepository, Depends(get_holiday_repo)],
    orgs: Annotated[OrgSettingsRepository, Depends(get_org_settings_repo)],
    reimbursements: Annotated[ReimbursementRepository, Depends(get_reimbursement_repo)],
    adjustments: Annotated[PayrollAdjustmentRepository, Depends(get_payroll_adjustment_repo)],
    email: Annotated[EmailService, Depends(get_email_service)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    settings: SettingsDep,
) -> PayrollService:
    return PayrollService(
        settings_repo,
        runs,
        payslips,
        compensation,
        employees,
        attendance,
        policy,
        leaves,
        holidays,
        orgs,
        reimbursements,
        adjustments,
        email,
        audit,
        settings,
    )


def get_payout_verification_service(
    payouts: Annotated[PayoutVerificationRepository, Depends(get_payout_verification_repo)],
    payslips: Annotated[PayslipRepository, Depends(get_payslip_repo)],
    reimbursements: Annotated[ReimbursementRepository, Depends(get_reimbursement_repo)],
    compensation: Annotated[CompensationRepository, Depends(get_compensation_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    payroll_settings: Annotated[PayrollSettingsRepository, Depends(get_payroll_settings_repo)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
    email: Annotated[EmailService, Depends(get_email_service)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    settings: SettingsDep,
) -> PayoutVerificationService:
    return PayoutVerificationService(
        payouts,
        payslips,
        reimbursements,
        compensation,
        employees,
        payroll_settings,
        notifications,
        email,
        audit,
        settings,
    )


def get_circle_client(settings: SettingsDep) -> CircleClient:
    return CircleClient(settings)


def get_circle_import_service(
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    settings: SettingsDep,
    client: Annotated[CircleClient, Depends(get_circle_client)],
) -> CircleImportService:
    return CircleImportService(employees, audit, settings, client)


def get_circle_record_service(
    db: DbDep,
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    settings: SettingsDep,
) -> CircleRecordService:
    return CircleRecordService(CircleRecordRepository(db), employees, audit, settings)


def get_document_service(
    documents: Annotated[DocumentRepository, Depends(get_document_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    settings: SettingsDep,
) -> DocumentService:
    return DocumentService(documents, employees, audit, settings)


def get_workspace_file_service(
    files: Annotated[WorkspaceFileRepository, Depends(get_workspace_file_repo)],
    entities: Annotated[WorkEntityRepository, Depends(get_work_entity_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    settings: SettingsDep,
) -> WorkspaceFileService:
    return WorkspaceFileService(files, entities, employees, audit, settings)


EmployeeServiceDep = Annotated[EmployeeService, Depends(get_employee_service)]
HRServiceDep = Annotated[HRService, Depends(get_hr_service)]
CircleImportServiceDep = Annotated[CircleImportService, Depends(get_circle_import_service)]
CircleRecordServiceDep = Annotated[CircleRecordService, Depends(get_circle_record_service)]
ActivityServiceDep = Annotated[ActivityService, Depends(get_activity_service)]
DeviceServiceDep = Annotated[DeviceService, Depends(get_device_service)]
DeviceHealthServiceDep = Annotated[DeviceHealthService, Depends(get_device_health_service)]
AgentNudgeServiceDep = Annotated[AgentNudgeService, Depends(get_agent_nudge_service)]
MonitoringServiceDep = Annotated[MonitoringService, Depends(get_monitoring_service)]
BrowsingPrivacyServiceDep = Annotated[BrowsingPrivacyService, Depends(get_browsing_privacy_service)]
AttendancePolicyServiceDep = Annotated[
    AttendancePolicyService, Depends(get_attendance_policy_service)
]
OrgSettingsServiceDep = Annotated[OrgSettingsService, Depends(get_org_settings_service)]
AttendanceServiceDep = Annotated[AttendanceService, Depends(get_attendance_service)]
BiometricServiceDep = Annotated[BiometricService, Depends(get_biometric_service)]
ReconciliationServiceDep = Annotated[ReconciliationService, Depends(get_reconciliation_service)]
RegularizationServiceDep = Annotated[RegularizationService, Depends(get_regularization_service)]
OutOfOfficeServiceDep = Annotated[OutOfOfficeService, Depends(get_out_of_office_service)]
RecognitionServiceDep = Annotated[RecognitionService, Depends(get_recognition_service)]
RewardServiceDep = Annotated[RewardService, Depends(get_reward_service)]
AssessmentServiceDep = Annotated[AssessmentService, Depends(get_assessment_service)]
PlaybookServiceDep = Annotated[PlaybookService, Depends(get_playbook_service)]
UntrackedWorkServiceDep = Annotated[UntrackedWorkService, Depends(get_untracked_work_service)]
RoomServiceDep = Annotated[RoomService, Depends(get_room_service)]
WorkerHealthServiceDep = Annotated[WorkerHealthService, Depends(get_worker_health_service)]
ScreenshotServiceDep = Annotated[ScreenshotService, Depends(get_screenshot_service)]
PingServiceDep = Annotated[PingService, Depends(get_ping_service)]
WorkEntityServiceDep = Annotated[WorkEntityService, Depends(get_work_entity_service)]
AttributionServiceDep = Annotated[AttributionService, Depends(get_attribution_service)]
InvitationServiceDep = Annotated[InvitationService, Depends(get_invitation_service)]
TaskServiceDep = Annotated[TaskService, Depends(get_task_service)]
TargetServiceDep = Annotated[TargetService, Depends(get_target_service)]
LeaveServiceDep = Annotated[LeaveService, Depends(get_leave_service)]
ProbationServiceDep = Annotated[ProbationService, Depends(get_probation_service)]
ResignationServiceDep = Annotated[ResignationService, Depends(get_resignation_service)]
ReimbursementServiceDep = Annotated[ReimbursementService, Depends(get_reimbursement_service)]
PayrollAdjustmentServiceDep = Annotated[
    PayrollAdjustmentService, Depends(get_payroll_adjustment_service)
]
AttendanceOverrideServiceDep = Annotated[
    AttendanceOverrideService, Depends(get_attendance_override_service)
]
CelebrationServiceDep = Annotated[CelebrationService, Depends(get_celebration_service)]
LeavePolicyServiceDep = Annotated[LeavePolicyService, Depends(get_leave_policy_service)]
LeaveAllocationServiceDep = Annotated[LeaveAllocationService, Depends(get_leave_allocation_service)]
MeetingServiceDep = Annotated[MeetingService, Depends(get_meeting_service)]
MeetingRequestServiceDep = Annotated[MeetingRequestService, Depends(get_meeting_request_service)]
NoteServiceDep = Annotated[NoteService, Depends(get_note_service)]
WorkbookServiceDep = Annotated[WorkbookService, Depends(get_workbook_service)]
NotificationServiceDep = Annotated[NotificationService, Depends(get_notification_service)]
HolidayServiceDep = Annotated[HolidayService, Depends(get_holiday_service)]
AnnouncementServiceDep = Annotated[AnnouncementService, Depends(get_announcement_service)]
ChangelogServiceDep = Annotated[ChangelogService, Depends(get_changelog_service)]
CompensationServiceDep = Annotated[CompensationService, Depends(get_compensation_service)]
PayrollServiceDep = Annotated[PayrollService, Depends(get_payroll_service)]
PayrollReceiptServiceDep = Annotated[PayrollReceiptService, Depends(get_payroll_receipt_service)]
PayoutVerificationServiceDep = Annotated[
    PayoutVerificationService, Depends(get_payout_verification_service)
]
DocumentServiceDep = Annotated[DocumentService, Depends(get_document_service)]
WorkspaceFileServiceDep = Annotated[WorkspaceFileService, Depends(get_workspace_file_service)]
WorkSessionServiceDep = Annotated[WorkSessionService, Depends(get_work_session_service)]
CategoryRuleServiceDep = Annotated[CategoryRuleService, Depends(get_category_rule_service)]
DashboardServiceDep = Annotated[DashboardService, Depends(get_dashboard_service)]
AttributionCorrectionServiceDep = Annotated[
    AttributionCorrectionService, Depends(get_attribution_correction_service)
]


# --------------------------------------------------------------------------- #
# Human authentication — Better Auth JWT (Bearer) verified via JWKS.
#
# Better Auth (the Next.js app) authenticates the human and issues a short-lived
# asymmetric JWT. We verify its signature against the published JWKS, then
# re-derive role/scope from OUR employee record (HR is the source of truth) —
# authentication there, authorization here. The token is identity only; we
# never trust a client-supplied role/team/id (Golden rules #1, #2; rule 5.2).
# --------------------------------------------------------------------------- #
@lru_cache
def _jwks_client(jwks_url: str) -> jwt.PyJWKClient:
    """Cached JWKS client (keeps the fetched keys warm across requests)."""
    return jwt.PyJWKClient(jwks_url)


def get_jwks_client(settings: SettingsDep) -> jwt.PyJWKClient:
    return _jwks_client(settings.better_auth_jwks_url)


JwksClientDep = Annotated[jwt.PyJWKClient, Depends(get_jwks_client)]


def _bearer_token(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise AuthenticationError()
    token = authorization[7:].strip()
    if not token:
        raise AuthenticationError()
    return token


def _verify_identity(
    settings: Settings, jwks_client: jwt.PyJWKClient, authorization: str | None
) -> AuthIdentity:
    """Verify a Better Auth Bearer JWT and return the identity it asserts.

    Authentication only — no DB, no employee lookup. Both the full user
    dependency and the invite-accept flow build on this.
    """
    token = _bearer_token(authorization)
    try:
        signing_key = jwks_client.get_signing_key_from_jwt(token).key
        claims = decode_better_auth_jwt(settings, token, key=signing_key)
    except (TokenError, jwt.PyJWKClientError, jwt.InvalidTokenError) as exc:
        raise AuthenticationError() from exc

    subject = claims.get("sub")
    email = claims.get("email")
    if not isinstance(subject, str) or not isinstance(email, str) or not email:
        raise AuthenticationError()
    name = claims.get("name")
    return AuthIdentity(subject=subject, email=email, name=name if isinstance(name, str) else None)


async def get_auth_identity(
    settings: SettingsDep,
    jwks_client: JwksClientDep,
    authorization: Annotated[str | None, Header()] = None,
) -> AuthIdentity:
    """Verified identity that need NOT correspond to an employee yet."""
    return _verify_identity(settings, jwks_client, authorization)


AuthIdentityDep = Annotated[AuthIdentity, Depends(get_auth_identity)]


async def get_current_user(
    settings: SettingsDep,
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    jwks_client: JwksClientDep,
    authorization: Annotated[str | None, Header()] = None,
) -> CurrentUser:
    identity = _verify_identity(settings, jwks_client, authorization)

    # Map the verified identity to OUR employee by work email, then re-derive
    # role/scope from the DB. A Better Auth user with no employee record (e.g. a
    # fresh self-signup) is authenticated but NOT authorized — employees are
    # provisioned by HR or by accepting an admin invite, never by self-signup.
    employee = await employees.get_by_work_email(identity.email)
    # `can_sign_in`, not `is_active`: a former employee given outside access
    # signs in with an inactive row, so their old history stays where it is.
    if employee is None or not employee.can_sign_in:
        raise AuthenticationError()

    # Backfill a real display name from the provider on login. Guarded inside the
    # repo to only replace an email-derived placeholder, so it runs at most once
    # and never clobbers a curated or HR-synced name.
    await employees.refresh_display_name(employee, identity.name)

    return CurrentUser(
        employee_id=employee.id,
        role=employee.role,
        manager_id=employee.manager_id,
        payroll_manager=employee.payroll_manager,
        assigns_org_wide=employee.assigns_org_wide,
        founders_office=employee.founders_office,
    )


CurrentUserDep = Annotated[CurrentUser, Depends(get_current_user)]


async def get_envsync_principal(
    settings: SettingsDep,
    service: EnvSyncServiceDep,
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    jwks_client: JwksClientDep,
    authorization: Annotated[str | None, Header()] = None,
) -> EnvPrincipal:
    """An Env Sync caller — a Personal Access Token (VSCode extension) OR a Better
    Auth JWT (web dashboard). PAT is tried first (a single indexed DB lookup, no
    network); only if it misses do we verify the bearer as a JWT. Either way the
    employee is re-derived and must be active (Golden rules #1, #2)."""
    if not settings.envsync_enabled:
        raise AuthenticationError()
    token = _bearer_token(authorization)

    employee_id = await service.resolve_token(token)
    if employee_id is not None:
        employee = await employees.get(employee_id)
        if employee is None or not employee.is_active:
            raise AuthenticationError()
        return EnvPrincipal(employee_id=employee.id)

    identity = _verify_identity(settings, jwks_client, authorization)
    employee = await employees.get_by_work_email(identity.email)
    if employee is None or not employee.is_active:
        raise AuthenticationError()
    return EnvPrincipal(employee_id=employee.id)


EnvPrincipalDep = Annotated[EnvPrincipal, Depends(get_envsync_principal)]


def require_admin(user: CurrentUserDep) -> CurrentUser:
    if not user.is_admin:
        raise AuthorizationError()
    return user


AdminDep = Annotated[CurrentUser, Depends(require_admin)]


def require_admin_or_hr(user: CurrentUserDep) -> CurrentUser:
    """User-management actions (profile/status/tracking/invites) are admin OR HR.
    NOTE: privilege (role) changes stay admin-only — see EmployeeService.set_role."""
    if user.role not in (Role.ADMIN, Role.HR):
        raise AuthorizationError()
    return user


AdminOrHrDep = Annotated[CurrentUser, Depends(require_admin_or_hr)]


# Per-user write/expensive-call throttles so a copied request can't be replayed
# in a tight loop to spam or to exhaust storage/bandwidth. In-process; back with
# Redis for multi-instance (see ratelimit module).
def _make_user_rate_limit(
    prefix: str, *, max_requests: int, message: str
) -> Callable[[CurrentUser], CurrentUser]:
    """Build a per-user rate-limit dependency keyed `{prefix}:{employee_id}`."""
    limiter = FixedWindowRateLimiter(max_requests=max_requests, window_seconds=60)

    def verify(user: CurrentUserDep) -> CurrentUser:
        if not limiter.allow(f"{prefix}:{user.employee_id}"):
            raise RateLimitError(message)
        return user

    return verify


verify_comment_rate_limit = _make_user_rate_limit(
    "comment", max_requests=15, message="Too many messages — please slow down."
)
CommentRateLimitDep = Annotated[CurrentUser, Depends(verify_comment_rate_limit)]

# Workspace files: cap uploads (S3 cost + DB bloat) and downloads (bandwidth +
# audit-log write amplification) per user.
verify_upload_rate_limit = _make_user_rate_limit(
    "workspace-upload", max_requests=20, message="Too many uploads — please slow down."
)
UploadRateLimitDep = Annotated[CurrentUser, Depends(verify_upload_rate_limit)]

verify_download_rate_limit = _make_user_rate_limit(
    "workspace-download", max_requests=120, message="Too many downloads — please slow down."
)
DownloadRateLimitDep = Annotated[CurrentUser, Depends(verify_download_rate_limit)]


# --------------------------------------------------------------------------- #
# Agent authentication — per-device bearer token + HMAC body signature.
# --------------------------------------------------------------------------- #
_ingest_limiter = FixedWindowRateLimiter(max_requests=10_000)  # reconfigured at startup


def configure_rate_limiter(settings: Settings) -> None:
    global _ingest_limiter
    _ingest_limiter = FixedWindowRateLimiter(max_requests=settings.agent_ingest_rate_per_minute)


async def get_current_device(
    request: Request,
    settings: SettingsDep,
    devices: Annotated[DeviceRepository, Depends(get_device_repo)],
    authorization: Annotated[str | None, Header()] = None,
    x_signature: Annotated[str | None, Header()] = None,
) -> CurrentDevice:
    """Authenticate an agent: bearer device token + HMAC over the raw body.

    Order matters: cheap auth checks first, then the HMAC over the exact bytes
    we will parse. Rate limiting is per device, after we know which device.
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise AuthenticationError()
    raw_token = authorization[7:].strip()
    if not raw_token:
        raise AuthenticationError()

    device = await devices.get_active_by_token_hash(hash_device_token(settings, raw_token))
    if device is None:
        raise AuthenticationError()

    # HMAC over the exact request body the route will validate (rule 5.4).
    body = await request.body()
    if not x_signature or not verify_hmac_sha256(raw_token, body, x_signature):
        raise AuthenticationError()

    # Per-device rate limit.
    if not _ingest_limiter.allow(str(device.id)):
        raise AuthorizationError("Rate limit exceeded.")

    return CurrentDevice(
        device_id=device.id,
        employee_id=device.employee_id,
        last_sequence=device.last_sequence,
    )


CurrentDeviceDep = Annotated[CurrentDevice, Depends(get_current_device)]


# --------------------------------------------------------------------------- #
# HR webhook authentication — HMAC shared secret + optional IP allowlist.
# --------------------------------------------------------------------------- #
def _ip_allowed(allowlist: list[str], client_ip: str | None) -> bool:
    if not allowlist:  # empty = allow all (dev only; warn in prod config check)
        return True
    if client_ip is None:
        return False
    try:
        addr = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    for entry in allowlist:
        try:
            if "/" in entry:
                if addr in ipaddress.ip_network(entry, strict=False):
                    return True
            elif addr == ipaddress.ip_address(entry):
                return True
        except ValueError:
            continue
    return False


async def verify_hr_webhook(
    request: Request,
    settings: SettingsDep,
    x_hr_signature: Annotated[str | None, Header()] = None,
) -> bytes:
    """Verify the HR webhook HMAC + IP allowlist; return the raw body bytes."""
    client_ip = request.client.host if request.client else None
    if not _ip_allowed(settings.hr_ip_allowlist, client_ip):
        raise AuthorizationError("Source not allowed.")

    body = await request.body()
    if not x_hr_signature or not verify_hmac_sha256(
        settings.hr_webhook_secret, body, x_hr_signature
    ):
        raise AuthenticationError()
    return body


async def verify_biometric_webhook(
    request: Request,
    settings: SettingsDep,
    x_biometric_signature: Annotated[str | None, Header()] = None,
) -> bytes:
    """Verify the biometric connector's HMAC + IP allowlist; return raw body.

    Mirrors the HR webhook: the on-prem connector signs the exact body with the
    shared `biometric_webhook_secret`. We never trust the punches' employee ids
    as privilege — they only resolve to an employee for attendance (rule 5.1).
    """
    client_ip = request.client.host if request.client else None
    if not _ip_allowed(settings.biometric_ip_list, client_ip):
        raise AuthorizationError("Source not allowed.")

    body = await request.body()
    if not x_biometric_signature or not verify_hmac_sha256(
        settings.biometric_webhook_secret, body, x_biometric_signature
    ):
        raise AuthenticationError()
    return body


# --------------------------------------------------------------------------- #
# Forms
# --------------------------------------------------------------------------- #
def get_form_repo(db: DbDep) -> FormRepository:
    return FormRepository(db)


def get_form_assignment_repo(db: DbDep) -> FormAssignmentRepository:
    return FormAssignmentRepository(db)


def get_form_response_repo(db: DbDep) -> FormResponseRepository:
    return FormResponseRepository(db)


def get_probation_form_link(
    checklist: Annotated[ProbationChecklistRepository, Depends(get_probation_repo)],
    leave_policy: Annotated[LeavePolicyRepository, Depends(get_leave_policy_repo)],
    attendance_policy: Annotated[AttendancePolicyRepository, Depends(get_attendance_policy_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    decisions: Annotated[ProbationDecisionRepository, Depends(get_probation_decision_repo)],
) -> ProbationFormLink:
    return ProbationFormLink(checklist, leave_policy, attendance_policy, employees, decisions)


def get_form_service(
    forms: Annotated[FormRepository, Depends(get_form_repo)],
    responses: Annotated[FormResponseRepository, Depends(get_form_response_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    probation: Annotated[ProbationFormLink, Depends(get_probation_form_link)],
) -> FormService:
    return FormService(forms, responses, employees, audit, probation)


def get_probation_form_panel_service(
    forms: Annotated[FormRepository, Depends(get_form_repo)],
    assignments: Annotated[FormAssignmentRepository, Depends(get_form_assignment_repo)],
    responses: Annotated[FormResponseRepository, Depends(get_form_response_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> ProbationFormPanelService:
    return ProbationFormPanelService(forms, assignments, responses, employees, audit)


def get_form_assignment_service(
    forms: Annotated[FormRepository, Depends(get_form_repo)],
    assignments: Annotated[FormAssignmentRepository, Depends(get_form_assignment_repo)],
    responses: Annotated[FormResponseRepository, Depends(get_form_response_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    notifications: NotificationServiceDep,
    email: Annotated[EmailService, Depends(get_email_service)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    settings: SettingsDep,
    probation: Annotated[ProbationFormLink, Depends(get_probation_form_link)],
) -> FormAssignmentService:
    return FormAssignmentService(
        forms, assignments, responses, employees, notifications, email, audit, settings, probation
    )


FormServiceDep = Annotated[FormService, Depends(get_form_service)]


def get_event_service(
    events: Annotated[EventRepository, Depends(get_event_repo)],
    forms: Annotated[FormRepository, Depends(get_form_repo)],
    assignments: Annotated[FormAssignmentRepository, Depends(get_form_assignment_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    form_assignments: Annotated[FormAssignmentService, Depends(get_form_assignment_service)],
) -> EventService:
    return EventService(
        events, forms, assignments, employees, notifications, audit, form_assignments
    )


FormAssignmentServiceDep = Annotated[FormAssignmentService, Depends(get_form_assignment_service)]
EventServiceDep = Annotated[EventService, Depends(get_event_service)]
ProbationFormPanelServiceDep = Annotated[
    ProbationFormPanelService, Depends(get_probation_form_panel_service)
]


# ---- Access (tech assets, grants, requests) -------------------------------- #
def get_access_repo(db: DbDep) -> AccessRepository:
    return AccessRepository(db)


def get_access_service(
    access: Annotated[AccessRepository, Depends(get_access_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
    settings: SettingsDep,
) -> AccessService:
    return AccessService(access, employees, audit, notifications, settings)


def get_access_request_service(
    access: Annotated[AccessRepository, Depends(get_access_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
) -> AccessRequestService:
    return AccessRequestService(access, employees, audit, notifications)


AccessServiceDep = Annotated[AccessService, Depends(get_access_service)]
AccessRequestServiceDep = Annotated[AccessRequestService, Depends(get_access_request_service)]


def get_access_spend_service(
    access: Annotated[AccessRepository, Depends(get_access_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> AccessSpendService:
    return AccessSpendService(access, employees, audit)


AccessSpendServiceDep = Annotated[AccessSpendService, Depends(get_access_spend_service)]


def get_access_people_service(
    access: Annotated[AccessRepository, Depends(get_access_repo)],
    employees: Annotated[EmployeeRepository, Depends(get_employee_repo)],
    audit: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> AccessPeopleService:
    return AccessPeopleService(access, employees, audit)


AccessPeopleServiceDep = Annotated[AccessPeopleService, Depends(get_access_people_service)]
