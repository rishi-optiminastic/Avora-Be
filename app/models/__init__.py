"""SQLAlchemy ORM models.

Importing this package registers every model on `Base.metadata` so Alembic
autogenerate can see them.
"""

from app.models.access import (
    AccessGrant,
    AccessLevel,
    AccessRequest,
    AccessRequestStatus,
    AssetPriority,
    AssetStatus,
    Brand,
    TechAsset,
    TechAssetKind,
)
from app.models.activity import ActivitySample
from app.models.agent_device import AgentDevice
from app.models.agent_memory import AgentMemory, AgentMemoryProposal, MemoryScope, ProposalStatus
from app.models.agent_routine import AgentRoutine, AgentRoutineScript, RoutineStatus, ScriptStatus
from app.models.agent_run import AgentApproval, AgentRun, AgentSettings, AgentStep, RunStatus
from app.models.agent_thread import AgentMessage, AgentThread
from app.models.agent_usage import AgentUsage, AgentUserLimit
from app.models.announcement import Announcement, AnnouncementLevel
from app.models.assessment import (
    Assessment,
    AssessmentAnswer,
    AssessmentAttempt,
    AssessmentQuestion,
    AssessmentStatus,
    AttemptStatus,
    QuestionKind,
)
from app.models.assignment_grant import AssignmentGrant
from app.models.attendance_override import AttendanceOverride, AttendanceOverrideStatus
from app.models.attendance_policy import AttendancePolicy
from app.models.attribution_correction import AttributionCorrection, CorrectionStatus
from app.models.audit import AuditLog
from app.models.base import Base
from app.models.browsing_hidden_domain import BrowsingHiddenDomain
from app.models.category_rule import CategoryRule
from app.models.celebration_settings import CelebrationSettings
from app.models.changelog import ChangelogEntry
from app.models.circle_document_import import CircleDocumentImport
from app.models.circle_record import EmployeeAppraisal, EmployeeAsset, EmployeeCircleProfile
from app.models.compensation import Compensation, PayPeriod
from app.models.device import Device
from app.models.document import DocumentCategory, EmployeeDocument
from app.models.employee import Employee, EmployeeStatus, Gender, Role, TrackingMode
from app.models.env_access_token import EnvAccessToken
from app.models.env_project import EnvMemberRole, EnvProject, EnvProjectMember, EnvVersion
from app.models.eod_report import EodReport, EodStatus
from app.models.eod_settings import EodSettings
from app.models.event import Event, EventStatus
from app.models.festival import Festival
from app.models.form import (
    AssignmentStatus,
    Form,
    FormAnswer,
    FormAssignment,
    FormField,
    FormFieldType,
    FormResponse,
    FormStage,
    FormStatus,
    FormTrigger,
)
from app.models.holiday import Holiday, HolidayType
from app.models.idempotency_key import IdempotencyKey, IdempotencyStatus
from app.models.invitation import Invitation, InvitationStatus
from app.models.leave import Leave, LeaveStatus, LeaveType
from app.models.leave_comment import LeaveComment
from app.models.leave_policy import LeavePolicy
from app.models.leave_tier_quota import LeaveTierQuota
from app.models.meeting_approval import (
    ApprovalDecision,
    ApprovalStage,
    MeetingActivityLog,
    MeetingApproval,
)
from app.models.meeting_event import EventSyncStatus, MeetingCalendarSync, MeetingEvent
from app.models.meeting_request import (
    MeetingAttachment,
    MeetingCategory,
    MeetingParticipant,
    MeetingPriority,
    MeetingRequest,
    MeetingSlot,
    MeetingStatus,
    SlotOrigin,
    SlotStatus,
)
from app.models.meeting_settings import MeetingSettings
from app.models.notification import Notification, NotificationKind, NotificationLevel
from app.models.onboarding_config import OnboardingConfig
from app.models.org_settings import OrgSettings
from app.models.out_of_office import OutOfOffice, OutOfOfficePortion, OutOfOfficeStatus
from app.models.payout_verification import (
    PayoutMismatch,
    PayoutMismatchKind,
    PayoutRow,
    PayoutRowStatus,
    PayoutRunKind,
    PayoutUpload,
)
from app.models.payroll_adjustment import (
    PayrollAdjustment,
    PayrollAdjustmentKind,
    PayrollAdjustmentTarget,
)
from app.models.payroll_receipt import PayrollReceipt, PayrollReceiptKind
from app.models.payroll_run import PayrollRun, PayrollRunSource
from app.models.payroll_settings import PayCycle, PayrollSettings
from app.models.payslip import Payslip, PayslipStatus
from app.models.personal_access_token import PersonalAccessToken
from app.models.ping import Ping
from app.models.playbook import (
    AssigneeRule,
    Playbook,
    PlaybookRun,
    PlaybookRunStatus,
    PlaybookStatus,
    PlaybookStep,
    PlaybookTrigger,
)
from app.models.probation_checklist import ProbationChecklistItem, ProbationStepStatus
from app.models.probation_decision import ProbationDecision, ProbationOutcome
from app.models.quick_meet_default import QuickMeetDefault
from app.models.recognition import (
    Recognition,
    RecognitionBadge,
    RecognitionCadence,
    RecognitionComment,
    RecognitionSource,
)
from app.models.regularization import Regularization, RegularizationStatus
from app.models.reimbursement import (
    Reimbursement,
    ReimbursementCategory,
    ReimbursementStatus,
)
from app.models.resignation import Resignation, ResignationStatus
from app.models.reward import (
    RedemptionStatus,
    RewardItem,
    RewardRedemption,
)
from app.models.room import EventRsvp, RoomMessage, RoomTopicKind
from app.models.screenshot import OcrStatus, Screenshot
from app.models.target import Target, TargetPeriod, TargetStatus
from app.models.task import Task, TaskCadence, TaskPriority, TaskStatus
from app.models.task_collaborator import TaskCollaborator
from app.models.task_comment import TaskComment
from app.models.work_entity import WorkEntity
from app.models.work_session import WorkSession
from app.models.workbook import Workbook, WorkbookAccess, WorkbookMember, WorkbookSharing
from app.models.worker_heartbeat import WorkerHeartbeat
from app.models.workspace import Workspace, WorkspaceMember, WorkspaceStatus
from app.models.workspace_file import (
    WorkspaceFile,
    WorkspaceFileCategory,
    WorkspaceVisibility,
)

__all__ = [
    "AccessGrant",
    "AccessLevel",
    "AccessRequest",
    "AccessRequestStatus",
    "ActivitySample",
    "AgentApproval",
    "AgentDevice",
    "AgentMemory",
    "AgentMemoryProposal",
    "AgentMessage",
    "AgentRoutine",
    "AgentRoutineScript",
    "AgentRun",
    "AgentSettings",
    "AgentStep",
    "AgentThread",
    "AgentUsage",
    "AgentUserLimit",
    "Announcement",
    "AnnouncementLevel",
    "ApprovalDecision",
    "ApprovalStage",
    "Assessment",
    "AssessmentAnswer",
    "AssessmentAttempt",
    "AssessmentQuestion",
    "AssessmentStatus",
    "AssetPriority",
    "AssetStatus",
    "AssigneeRule",
    "AssignmentGrant",
    "AssignmentStatus",
    "AttemptStatus",
    "AttendanceOverride",
    "AttendanceOverrideStatus",
    "AttendancePolicy",
    "AttributionCorrection",
    "AuditLog",
    "Base",
    "Brand",
    "BrowsingHiddenDomain",
    "CategoryRule",
    "CelebrationSettings",
    "ChangelogEntry",
    "CircleDocumentImport",
    "Compensation",
    "CorrectionStatus",
    "Device",
    "DocumentCategory",
    "Employee",
    "EmployeeAppraisal",
    "EmployeeAsset",
    "EmployeeCircleProfile",
    "EmployeeDocument",
    "EmployeeStatus",
    "EnvAccessToken",
    "EnvMemberRole",
    "EnvProject",
    "EnvProjectMember",
    "EnvVersion",
    "EodReport",
    "EodSettings",
    "EodStatus",
    "Event",
    "EventRsvp",
    "EventStatus",
    "EventSyncStatus",
    "Festival",
    "Form",
    "FormAnswer",
    "FormAssignment",
    "FormField",
    "FormFieldType",
    "FormResponse",
    "FormStage",
    "FormStatus",
    "FormTrigger",
    "Gender",
    "Holiday",
    "HolidayType",
    "IdempotencyKey",
    "IdempotencyStatus",
    "Invitation",
    "InvitationStatus",
    "Leave",
    "LeaveComment",
    "LeavePolicy",
    "LeaveStatus",
    "LeaveTierQuota",
    "LeaveType",
    "MeetingActivityLog",
    "MeetingApproval",
    "MeetingAttachment",
    "MeetingCalendarSync",
    "MeetingCategory",
    "MeetingEvent",
    "MeetingParticipant",
    "MeetingPriority",
    "MeetingRequest",
    "MeetingSettings",
    "MeetingSlot",
    "MeetingStatus",
    "MemoryScope",
    "Notification",
    "NotificationKind",
    "NotificationLevel",
    "OcrStatus",
    "OnboardingConfig",
    "OrgSettings",
    "OutOfOffice",
    "OutOfOfficePortion",
    "OutOfOfficeStatus",
    "PayCycle",
    "PayPeriod",
    "PayoutMismatch",
    "PayoutMismatchKind",
    "PayoutRow",
    "PayoutRowStatus",
    "PayoutRunKind",
    "PayoutUpload",
    "PayrollAdjustment",
    "PayrollAdjustmentKind",
    "PayrollAdjustmentTarget",
    "PayrollReceipt",
    "PayrollReceiptKind",
    "PayrollRun",
    "PayrollRunSource",
    "PayrollSettings",
    "Payslip",
    "PayslipStatus",
    "PersonalAccessToken",
    "Ping",
    "Playbook",
    "PlaybookRun",
    "PlaybookRunStatus",
    "PlaybookStatus",
    "PlaybookStep",
    "PlaybookTrigger",
    "ProbationChecklistItem",
    "ProbationDecision",
    "ProbationOutcome",
    "ProbationStepStatus",
    "ProposalStatus",
    "QuestionKind",
    "QuickMeetDefault",
    "Recognition",
    "RecognitionBadge",
    "RecognitionCadence",
    "RecognitionComment",
    "RecognitionSource",
    "RedemptionStatus",
    "Regularization",
    "RegularizationStatus",
    "Reimbursement",
    "ReimbursementCategory",
    "ReimbursementStatus",
    "Resignation",
    "ResignationStatus",
    "RewardItem",
    "RewardRedemption",
    "Role",
    "RoomMessage",
    "RoomTopicKind",
    "RoutineStatus",
    "RunStatus",
    "Screenshot",
    "ScriptStatus",
    "SlotOrigin",
    "SlotStatus",
    "Target",
    "TargetPeriod",
    "TargetStatus",
    "Task",
    "TaskCadence",
    "TaskCollaborator",
    "TaskComment",
    "TaskPriority",
    "TaskStatus",
    "TechAsset",
    "TechAssetKind",
    "TrackingMode",
    "WorkEntity",
    "WorkSession",
    "Workbook",
    "WorkbookAccess",
    "WorkbookMember",
    "WorkbookSharing",
    "WorkerHeartbeat",
    "Workspace",
    "WorkspaceFile",
    "WorkspaceFileCategory",
    "WorkspaceMember",
    "WorkspaceStatus",
    "WorkspaceVisibility",
]
