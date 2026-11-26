"""Pydantic schemas and enums shared across the daemon, agents, and API."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, Field

OptionalStr = Annotated[str, BeforeValidator(lambda v: "" if v is None else v)]


class JobSource(StrEnum):
    TELEGRAM_BOT = "TELEGRAM_BOT"
    THEIRSTACK = "THEIRSTACK"
    ATS_FEED = "ATS_FEED"
    LINKEDIN = "LINKEDIN"
    NAUKRI = "NAUKRI"


class ActionType(StrEnum):
    FORM = "FORM"
    EMAIL = "EMAIL"
    BOTH = "BOTH"
    PORTAL_APPLY = "PORTAL_APPLY"


class JobStatus(StrEnum):
    RAW = "RAW"
    PARSED = "PARSED"
    NEEDS_ROLE = "NEEDS_ROLE"
    MATCHED = "MATCHED"
    READY = "READY"
    APPLIED = "APPLIED"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"


class SkipReason(StrEnum):
    LOW_SCORE = "LOW_SCORE"
    DUPLICATE = "DUPLICATE"
    USER_SKIPPED = "USER_SKIPPED"
    ABORTED = "ABORTED"
    NO_CONTACT = "NO_CONTACT"


class FormState(StrEnum):
    NA = "NA"
    PENDING = "PENDING"
    SUBMITTING = "SUBMITTING"
    SUBMITTED = "SUBMITTED"
    CONFIRMED = "CONFIRMED"
    UNCONFIRMED = "UNCONFIRMED"
    HUMAN_GATE = "HUMAN_GATE"
    FAILED = "FAILED"
    PARKED_DOMAIN_PAUSED = "PARKED_DOMAIN_PAUSED"


class EmailKind(StrEnum):
    COLD = "COLD"
    FOLLOWUP = "FOLLOWUP"


class EmailState(StrEnum):
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    APPROVED = "APPROVED"
    SENDING = "SENDING"
    SENT = "SENT"
    SEND_FAILED = "SEND_FAILED"
    REJECTED_BY_USER = "REJECTED_BY_USER"


class ApplyMethod(StrEnum):
    GOOGLE_FORM = "GOOGLE_FORM"
    ATS_AUTOFILL = "ATS_AUTOFILL"
    COLD_EMAIL = "COLD_EMAIL"
    PORTAL_APPLY = "PORTAL_APPLY"
    MANUAL = "MANUAL"


class ReplyStatus(StrEnum):
    NONE = "NONE"
    ACK = "ACK"
    REPLIED = "REPLIED"
    INTERVIEW = "INTERVIEW"
    OFFER = "OFFER"
    REJECTED = "REJECTED"
    GHOSTED = "GHOSTED"


class ReplySource(StrEnum):
    AUTO = "AUTO"
    MANUAL = "MANUAL"


class AnswerScope(StrEnum):
    GLOBAL = "GLOBAL"


# ---------------------------------------------------------------------------
# Master Resume Models
# ---------------------------------------------------------------------------


class ContactInfo(BaseModel):
    name: str
    email: str
    phone: str
    location: OptionalStr = ""
    linkedin: OptionalStr = ""
    github: OptionalStr = ""
    portfolio: OptionalStr = ""


class EducationEntry(BaseModel):
    institution: str
    degree: str
    location: OptionalStr = ""
    dates: OptionalStr = ""
    gpa: OptionalStr = ""
    coursework: list[str] = Field(default_factory=list)


class ExperienceEntry(BaseModel):
    company: str
    role: str
    location: OptionalStr = ""
    dates: OptionalStr = ""
    bullets: list[str] = Field(default_factory=list)


class ProjectEntry(BaseModel):
    id: str
    name: str
    tech_stack: str
    dates: OptionalStr = ""
    url: OptionalStr = ""
    tags: list[str] = Field(default_factory=list)
    bullets: list[str] = Field(default_factory=list)


class MasterResume(BaseModel):
    contact: ContactInfo
    education: list[EducationEntry] = Field(default_factory=list)
    experience: list[ExperienceEntry] = Field(default_factory=list)
    projects: list[ProjectEntry] = Field(default_factory=list)
    default_project_ids: list[str] = Field(default_factory=list, min_length=1, max_length=2)
    skills: dict[str, list[str]] = Field(default_factory=dict)
    standing_answers: dict[str, str] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Agent Output Schemas
# ---------------------------------------------------------------------------


class ParsedJobOutput(BaseModel):
    company: str
    role_title: str
    recruiter_email: str | None = None
    action_type: ActionType
    jd_summary: str = ""
    required_skills: list[str] = Field(default_factory=list)


class TailorSelection(BaseModel):
    selected_project_ids: list[str] = Field(min_length=1, max_length=2)
    skill_group_order: list[str] = Field(default_factory=list)


class EmailDraftOutput(BaseModel):
    subject: str = Field(min_length=3, max_length=160)
    body: str = Field(min_length=40, max_length=3000)


class FormAnswerItem(BaseModel):
    field_key: str
    answer: str
    confidence: float = Field(ge=0.0, le=1.0)
    is_sensitive: bool = False
    reusable: bool = False


class FormSolverOutput(BaseModel):
    answers: list[FormAnswerItem] = Field(default_factory=list)


class ReplyClass(StrEnum):
    ACK_AUTOMATED = "ACK_AUTOMATED"
    REPLY = "REPLY"
    INTERVIEW = "INTERVIEW"
    REJECTION = "REJECTION"
    OFFER = "OFFER"
    UNKNOWN = "UNKNOWN"


class ReplyClassificationOutput(BaseModel):
    classification: ReplyClass
    summary: str = Field(max_length=200)


# ---------------------------------------------------------------------------
# API Request / Response Contracts
# ---------------------------------------------------------------------------


class ExtFieldDescriptor(BaseModel):
    key: str
    label: str
    field_type: str = "text"
    required: bool = False
    options: list[str] = Field(default_factory=list)


class ExtAutofillResolveRequest(BaseModel):
    url: str
    role_hint: str | None = None
    job_id: int | None = None
    fields: list[ExtFieldDescriptor] = Field(default_factory=list)


class ExtAutofillResolveResponse(BaseModel):
    job_id: int
    answers: dict[str, str]
    confidences: dict[str, float]
    resume_b64: str | None = None
    resume_name: str | None = None
    gates: list[str] = Field(default_factory=list)


class ExtAuthResolveRequest(BaseModel):
    host: str
    mode: str = "LOGIN_OR_SIGNUP"
    company_slug: str | None = None


class ExtAuthResolveResponse(BaseModel):
    email: str
    password: str
    created: bool = False


class ExtAuthOtpRequest(BaseModel):
    host: str
    email: str
    since_ts: float


class ExtAuthOtpResponse(BaseModel):
    found: bool
    otp_code: str | None = None
    magic_link: str | None = None


class ExtJobStateUpdateRequest(BaseModel):
    form_state: FormState
    gate_reason: str | None = None
    gate_screenshot_path: str | None = None
    answers_snapshot: dict[str, Any] | None = None
    confirmation_evidence: str | None = None


class ExtConfirmApplicationRequest(BaseModel):
    job_id: int
    apply_method: ApplyMethod
    confirmation_evidence: str = ""
    evidence_screenshot_path: str | None = None
    answers_snapshot: dict[str, Any] = Field(default_factory=dict)


class ExtMarkAppliedRequest(BaseModel):
    url: str
    company: str = ""
    role_title: str = ""
    apply_method: ApplyMethod = ApplyMethod.MANUAL
    notes: str = ""


class ApproveEmailsRequest(BaseModel):
    draft_ids: list[int] = Field(min_length=1)


class RejectEmailsRequest(BaseModel):
    draft_ids: list[int] = Field(min_length=1)


class UpdateEmailDraftRequest(BaseModel):
    subject: str | None = None
    body: str | None = None


class UpdateAppliedNotesRequest(BaseModel):
    notes: str


class UpdateAppliedReplyRequest(BaseModel):
    reply_status: ReplyStatus
    reply_snippet: str | None = None


class SnoozeFollowupRequest(BaseModel):
    days: int = Field(ge=1, le=60)
