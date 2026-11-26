"""Deterministic state machines, startup reconciliation, and placeholder guards."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from app import db
from app.agents.schemas import ActionType, EmailState, FormState, JobStatus, SkipReason

PLACEHOLDER_MARKER = "<<PLACEHOLDER:"


class IllegalTransitionError(ValueError):
    """Raised when an invalid state transition is attempted."""


class PlaceholderResumeError(RuntimeError):
    """Raised when form submission is attempted while master_resume.json still has placeholders."""


JOB_STATUS_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.RAW: frozenset({JobStatus.PARSED, JobStatus.SKIPPED, JobStatus.FAILED}),
    JobStatus.PARSED: frozenset(
        {JobStatus.NEEDS_ROLE, JobStatus.MATCHED, JobStatus.SKIPPED, JobStatus.FAILED}
    ),
    JobStatus.NEEDS_ROLE: frozenset({JobStatus.MATCHED, JobStatus.SKIPPED, JobStatus.FAILED}),
    JobStatus.MATCHED: frozenset({JobStatus.READY, JobStatus.SKIPPED, JobStatus.FAILED}),
    JobStatus.READY: frozenset({JobStatus.APPLIED, JobStatus.SKIPPED, JobStatus.FAILED}),
    JobStatus.APPLIED: frozenset(),
    JobStatus.SKIPPED: frozenset(),
    JobStatus.FAILED: frozenset({JobStatus.PARSED, JobStatus.MATCHED, JobStatus.READY, JobStatus.SKIPPED}),
}

FORM_STATE_TRANSITIONS: dict[FormState, frozenset[FormState]] = {
    FormState.NA: frozenset(),
    FormState.PENDING: frozenset(
        {
            FormState.SUBMITTING,
            FormState.HUMAN_GATE,
            FormState.FAILED,
            FormState.PARKED_DOMAIN_PAUSED,
        }
    ),
    FormState.SUBMITTING: frozenset(
        {
            FormState.SUBMITTED,
            FormState.CONFIRMED,
            FormState.UNCONFIRMED,
            FormState.HUMAN_GATE,
            FormState.FAILED,
        }
    ),
    FormState.SUBMITTED: frozenset({FormState.CONFIRMED, FormState.UNCONFIRMED}),
    FormState.CONFIRMED: frozenset(),
    FormState.UNCONFIRMED: frozenset(),
    FormState.HUMAN_GATE: frozenset({FormState.PENDING, FormState.FAILED}),
    FormState.FAILED: frozenset({FormState.PENDING}),
    FormState.PARKED_DOMAIN_PAUSED: frozenset({FormState.PENDING, FormState.FAILED}),
}

EMAIL_STATE_TRANSITIONS: dict[EmailState, frozenset[EmailState]] = {
    EmailState.AWAITING_APPROVAL: frozenset(
        {EmailState.APPROVED, EmailState.REJECTED_BY_USER}
    ),
    EmailState.APPROVED: frozenset({EmailState.SENDING, EmailState.REJECTED_BY_USER}),
    EmailState.SENDING: frozenset({EmailState.SENT, EmailState.SEND_FAILED}),
    EmailState.SEND_FAILED: frozenset({EmailState.APPROVED, EmailState.REJECTED_BY_USER}),
    EmailState.SENT: frozenset(),
    EmailState.REJECTED_BY_USER: frozenset(),
}

TERMINAL_FORM_STATES = frozenset(
    {FormState.SUBMITTED.value, FormState.CONFIRMED.value, FormState.UNCONFIRMED.value}
)


def has_placeholder_markers(master_resume_path: Path) -> bool:
    """Return True if master_resume.json still contains <<PLACEHOLDER: markers."""
    if not master_resume_path.exists():
        return True
    text = master_resume_path.read_text(encoding="utf-8")
    if PLACEHOLDER_MARKER in text:
        return True
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return True
    return PLACEHOLDER_MARKER in json.dumps(data)


def ensure_resume_ready_for_submission(master_resume_path: Path) -> None:
    """Refuse form submission while placeholder markers remain in master_resume.json."""
    if has_placeholder_markers(master_resume_path):
        raise PlaceholderResumeError(
            "master_resume.json still contains placeholder markers; replace them before submitting."
        )


def transition_job_status(
    conn: sqlite3.Connection,
    job_id: int,
    target: JobStatus,
    *,
    skip_reason: SkipReason | None = None,
    payload: dict[str, Any] | None = None,
) -> JobStatus:
    """Transition jobs.status with idempotency and audit logging."""
    row = db.get_job(conn, job_id)
    if row is None:
        raise IllegalTransitionError(f"Job {job_id} not found.")
    current = JobStatus(row["status"])
    if current == target:
        return current
    allowed = JOB_STATUS_TRANSITIONS[current]
    if target not in allowed:
        raise IllegalTransitionError(
            f"Illegal job status transition for job {job_id}: {current.value} -> {target.value}"
        )
    fields: dict[str, Any] = {"status": target.value}
    if skip_reason is not None:
        fields["skip_reason"] = skip_reason.value
    db.update_job_fields(conn, job_id, fields, commit=False)
    db.log_event(
        conn,
        job_id,
        "JOB_STATUS_TRANSITION",
        {"from": current.value, "to": target.value, **(payload or {})},
        commit=False,
    )
    conn.commit()
    return target


def transition_form_state(
    conn: sqlite3.Connection,
    job_id: int,
    target: FormState,
    *,
    manual_action: bool = False,
    allow_unconfirmed_retry: bool = False,
    gate_reason: str | None = None,
    gate_screenshot_path: str | None = None,
    payload: dict[str, Any] | None = None,
) -> FormState:
    """Transition jobs.form_state with HUMAN_GATE and UNCONFIRMED safety guards."""
    row = db.get_job(conn, job_id)
    if row is None:
        raise IllegalTransitionError(f"Job {job_id} not found.")
    current = FormState(row["form_state"])
    if current == target:
        return current

    if current == FormState.HUMAN_GATE and target == FormState.PENDING and not manual_action:
        raise IllegalTransitionError(
            f"Job {job_id}: HUMAN_GATE -> PENDING requires explicit manual action."
        )

    if current == FormState.UNCONFIRMED and not allow_unconfirmed_retry:
        raise IllegalTransitionError(
            f"Job {job_id}: UNCONFIRMED is never auto-retried."
        )

    allowed = FORM_STATE_TRANSITIONS[current]
    if target not in allowed and not (
        current == FormState.UNCONFIRMED and target == FormState.PENDING and allow_unconfirmed_retry
    ):
        raise IllegalTransitionError(
            f"Illegal form_state transition for job {job_id}: {current.value} -> {target.value}"
        )

    fields: dict[str, Any] = {"form_state": target.value}
    if target == FormState.HUMAN_GATE:
        fields["gate_reason"] = gate_reason
        fields["gate_screenshot_path"] = gate_screenshot_path
    elif target == FormState.PENDING:
        fields["gate_reason"] = None

    db.update_job_fields(conn, job_id, fields, commit=False)
    db.log_event(
        conn,
        job_id,
        "FORM_STATE_TRANSITION",
        {"from": current.value, "to": target.value, **(payload or {})},
        commit=False,
    )
    conn.commit()

    check_job_completion(conn, job_id)
    return target


def transition_email_state(
    conn: sqlite3.Connection,
    draft_id: int,
    target: EmailState,
    *,
    error: str | None = None,
    sent_at: str | None = None,
    payload: dict[str, Any] | None = None,
) -> EmailState:
    """Transition email_drafts.state; never SENT without APPROVED -> SENDING."""
    row = db.get_email_draft(conn, draft_id)
    if row is None:
        raise IllegalTransitionError(f"Email draft {draft_id} not found.")
    current = EmailState(row["state"])
    if current == target:
        return current
    allowed = EMAIL_STATE_TRANSITIONS[current]
    if target not in allowed:
        raise IllegalTransitionError(
            f"Illegal email transition for draft {draft_id}: {current.value} -> {target.value}"
        )

    now = db.utc_now_iso()
    if target == EmailState.SENT:
        conn.execute(
            "UPDATE email_drafts SET state = ?, sent_at = ?, error = NULL WHERE id = ?",
            (target.value, sent_at or now, draft_id),
        )
    elif target == EmailState.SEND_FAILED:
        conn.execute(
            "UPDATE email_drafts SET state = ?, error = ? WHERE id = ?",
            (target.value, error or "Send failed", draft_id),
        )
    else:
        conn.execute(
            "UPDATE email_drafts SET state = ? WHERE id = ?",
            (target.value, draft_id),
        )

    db.log_event(
        conn,
        int(row["job_id"]),
        "EMAIL_STATE_TRANSITION",
        {"draft_id": draft_id, "from": current.value, "to": target.value, **(payload or {})},
        commit=False,
    )
    conn.commit()

    if target in (EmailState.SENT, EmailState.REJECTED_BY_USER):
        check_job_completion(conn, int(row["job_id"]))
    return target


def check_job_completion(conn: sqlite3.Connection, job_id: int) -> JobStatus:
    """Promote READY job to APPLIED when its active channel(s) are terminal."""
    job = db.get_job(conn, job_id)
    if job is None:
        raise IllegalTransitionError(f"Job {job_id} not found.")
    current_status = JobStatus(job["status"])
    if current_status != JobStatus.READY:
        return current_status

    action = ActionType(job["action_type"])
    form_done = job["form_state"] in TERMINAL_FORM_STATES

    cold_draft = conn.execute(
        "SELECT state FROM email_drafts WHERE job_id = ? AND kind = 'COLD' ORDER BY id DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    email_sent = cold_draft is not None and cold_draft["state"] == EmailState.SENT.value
    email_rejected = (
        cold_draft is not None and cold_draft["state"] == EmailState.REJECTED_BY_USER.value
    )

    if action in (ActionType.FORM, ActionType.PORTAL_APPLY):
        if form_done:
            return transition_job_status(conn, job_id, JobStatus.APPLIED)
    elif action == ActionType.EMAIL:
        if email_sent:
            return transition_job_status(conn, job_id, JobStatus.APPLIED)
        if email_rejected:
            return transition_job_status(
                conn, job_id, JobStatus.SKIPPED, skip_reason=SkipReason.USER_SKIPPED
            )
    elif action == ActionType.BOTH and form_done and (email_sent or email_rejected):
        return transition_job_status(conn, job_id, JobStatus.APPLIED)
    return current_status


def reconcile_on_startup(conn: sqlite3.Connection) -> list[int]:
    """On daemon/Chrome restart, convert any job stuck in SUBMITTING to UNCONFIRMED."""
    rows = conn.execute(
        "SELECT id FROM jobs WHERE form_state = ?", (FormState.SUBMITTING.value,)
    ).fetchall()
    reconciled_ids: list[int] = []
    for row in rows:
        job_id = int(row["id"])
        transition_form_state(
            conn,
            job_id,
            FormState.UNCONFIRMED,
            payload={"reason": "startup_reconcile_submitting"},
        )
        reconciled_ids.append(job_id)
    return reconciled_ids
