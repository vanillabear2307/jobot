"""Tests for orchestrator.py: state machines, illegal transitions, startup reconcile, and placeholders."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from app import db, orchestrator
from app.agents.schemas import (
    ActionType,
    EmailKind,
    EmailState,
    FormState,
    JobSource,
    JobStatus,
)


def test_job_status_valid_and_illegal_transitions(conn: sqlite3.Connection) -> None:
    job_id = db.insert_job(
        conn,
        source=JobSource.THEIRSTACK,
        url="https://jobs.example.com/1",
        company="Beta",
        role_title="Backend",
        action_type=ActionType.FORM,
        status=JobStatus.RAW,
    )
    assert orchestrator.transition_job_status(conn, job_id, JobStatus.PARSED) == JobStatus.PARSED
    assert orchestrator.transition_job_status(conn, job_id, JobStatus.PARSED) == JobStatus.PARSED
    with pytest.raises(orchestrator.IllegalTransitionError):
        orchestrator.transition_job_status(conn, job_id, JobStatus.APPLIED)

    orchestrator.transition_job_status(conn, job_id, JobStatus.NEEDS_ROLE)
    orchestrator.transition_job_status(conn, job_id, JobStatus.MATCHED)
    orchestrator.transition_job_status(conn, job_id, JobStatus.READY)
    orchestrator.transition_job_status(conn, job_id, JobStatus.APPLIED)


def test_form_state_guards_and_startup_reconcile(conn: sqlite3.Connection) -> None:
    job_id = db.insert_job(
        conn,
        source=JobSource.TELEGRAM_BOT,
        url="https://forms.gle/abc",
        company="Gamma",
        role_title="SDE",
        action_type=ActionType.FORM,
        status=JobStatus.READY,
    )
    orchestrator.transition_form_state(conn, job_id, FormState.SUBMITTING)
    # Simulate crash/restart while SUBMITTING
    reconciled = orchestrator.reconcile_on_startup(conn)
    assert reconciled == [job_id]
    row = db.get_job(conn, job_id)
    assert row["form_state"] == FormState.UNCONFIRMED.value
    assert row["status"] == JobStatus.APPLIED.value

    # UNCONFIRMED cannot be retried automatically
    with pytest.raises(orchestrator.IllegalTransitionError):
        orchestrator.transition_form_state(conn, job_id, FormState.PENDING)

    # HUMAN_GATE -> PENDING requires manual_action=True
    job_id_2 = db.insert_job(
        conn,
        source=JobSource.TELEGRAM_BOT,
        url="https://forms.gle/def",
        company="Delta",
        role_title="PM",
        action_type=ActionType.FORM,
        status=JobStatus.READY,
    )
    orchestrator.transition_form_state(
        conn, job_id_2, FormState.HUMAN_GATE, gate_reason="CAPTCHA"
    )
    with pytest.raises(orchestrator.IllegalTransitionError):
        orchestrator.transition_form_state(conn, job_id_2, FormState.PENDING)
    assert (
        orchestrator.transition_form_state(
            conn, job_id_2, FormState.PENDING, manual_action=True
        )
        == FormState.PENDING
    )


def test_email_never_sent_without_approved_and_both_completion(conn: sqlite3.Connection) -> None:
    job_id = db.insert_job(
        conn,
        source=JobSource.TELEGRAM_BOT,
        url="https://both.example.com/apply",
        company="Epsilon",
        role_title="SDE",
        action_type=ActionType.BOTH,
        status=JobStatus.READY,
    )
    draft_id = db.insert_email_draft(
        conn,
        job_id=job_id,
        kind=EmailKind.COLD,
        followup_no=0,
        subject="Application for SDE",
        body="Hello, please find my resume attached.",
        attached_pdf=None,
        message_id="<c1@jobbot.local>",
        send_idempotency_key="both-c1",
    )

    with pytest.raises(orchestrator.IllegalTransitionError):
        orchestrator.transition_email_state(conn, draft_id, EmailState.SENT)
    with pytest.raises(orchestrator.IllegalTransitionError):
        orchestrator.transition_email_state(conn, draft_id, EmailState.SENDING)

    # Form finishes first -> job stays READY until email also finishes
    orchestrator.transition_form_state(conn, job_id, FormState.SUBMITTING)
    orchestrator.transition_form_state(conn, job_id, FormState.CONFIRMED)
    assert db.get_job(conn, job_id)["status"] == JobStatus.READY.value

    # Email approved -> sending -> sent -> job becomes APPLIED
    orchestrator.transition_email_state(conn, draft_id, EmailState.APPROVED)
    orchestrator.transition_email_state(conn, draft_id, EmailState.SENDING)
    orchestrator.transition_email_state(conn, draft_id, EmailState.SENT)
    assert db.get_job(conn, job_id)["status"] == JobStatus.APPLIED.value


def test_placeholder_resume_guard(tmp_path: Path) -> None:
    resume_file = tmp_path / "master_resume.json"
    resume_file.write_text(
        json.dumps({"contact": {"name": "<<PLACEHOLDER: Name>>"}}), encoding="utf-8"
    )
    assert orchestrator.has_placeholder_markers(resume_file) is True
    with pytest.raises(orchestrator.PlaceholderResumeError):
        orchestrator.ensure_resume_ready_for_submission(resume_file)

    resume_file.write_text(json.dumps({"contact": {"name": "Aarav Rao"}}), encoding="utf-8")
    assert orchestrator.has_placeholder_markers(resume_file) is False
    orchestrator.ensure_resume_ready_for_submission(resume_file)
