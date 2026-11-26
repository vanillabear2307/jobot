"""Tests for EmailAgent: double-approval idempotency, daily cap queue, and follow-up drafts."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app import db
from app.agents import emailer
from app.agents.schemas import EmailKind, EmailState, JobSource, JobStatus
from app.config import MASTER_RESUME_PATH
from app.orchestrator import transition_email_state


@pytest.mark.asyncio
async def test_email_double_approve_sends_once_and_cap_defers_rest(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    db.update_settings(conn, {"DAILY_EMAIL_CAP": "5"})
    sent_calls: list[str] = []

    def fake_smtp(**kwargs: object) -> None:
        sent_calls.append(str(kwargs["to_addr"]))

    draft_ids: list[int] = []
    for i in range(10):
        jid = db.insert_job(
            conn,
            source=JobSource.ATS_FEED,
            url=f"https://example.com/jobs/{i}",
            company=f"Company{i}",
            role_title="Backend Engineer",
            recruiter_email=f"hr{i}@example.com",
            status=JobStatus.READY,
        )
        did = await emailer.draft_cold_email(conn, jid, master_resume_path=MASTER_RESUME_PATH)
        draft_ids.append(did)
        transition_email_state(conn, did, EmailState.APPROVED)

    res = await emailer.process_email_queue(
        conn,
        gmail_address="bot@gmail.com",
        gmail_app_password="app-password",
        display_tz=ZoneInfo("Asia/Kolkata"),
        smtp_sender=fake_smtp,
        applied_dir=tmp_path / "applied",
        skip_delay=True,
    )
    assert res["sent"] == 5
    assert res["deferred"] == 5
    assert len(sent_calls) == 5

    # Re-running queue on the same day sends 0 more (cap reached & already SENT drafts never resend)
    res2 = await emailer.process_email_queue(
        conn,
        gmail_address="bot@gmail.com",
        gmail_app_password="app-password",
        display_tz=ZoneInfo("Asia/Kolkata"),
        smtp_sender=fake_smtp,
        applied_dir=tmp_path / "applied",
        skip_delay=True,
    )
    assert res2["sent"] == 0
    assert len(sent_calls) == 5

    # Approving an already SENT draft is illegal
    from app.orchestrator import IllegalTransitionError

    with pytest.raises(IllegalTransitionError):
        transition_email_state(conn, draft_ids[0], EmailState.APPROVED)


@pytest.mark.asyncio
async def test_followup_draft_cannot_be_created_twice_and_increments_count(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    jid = db.insert_job(
        conn,
        source=JobSource.TELEGRAM_BOT,
        url="https://example.com/jobs/fu",
        company="FollowCo",
        role_title="SDE",
        recruiter_email="talent@followco.com",
        status=JobStatus.READY,
    )
    cold_id = await emailer.draft_cold_email(conn, jid, master_resume_path=MASTER_RESUME_PATH)
    transition_email_state(conn, cold_id, EmailState.APPROVED)

    await emailer.process_email_queue(
        conn,
        gmail_address="bot@gmail.com",
        gmail_app_password="pwd",
        display_tz=ZoneInfo("Asia/Kolkata"),
        smtp_sender=lambda **_kw: None,
        applied_dir=tmp_path / "applied",
        skip_delay=True,
    )

    app_row = conn.execute("SELECT id FROM applications WHERE job_id = ?", (jid,)).fetchone()
    assert app_row is not None
    app_id = int(app_row["id"])

    fu_id = emailer.draft_followup_email(conn, app_id, master_resume_path=MASTER_RESUME_PATH)
    fu_row = db.get_email_draft(conn, fu_id)
    assert fu_row is not None
    assert fu_row["kind"] == EmailKind.FOLLOWUP.value
    assert fu_row["subject"].startswith("Re:")

    with pytest.raises(ValueError, match="pending follow-up"):
        emailer.draft_followup_email(conn, app_id, master_resume_path=MASTER_RESUME_PATH)

    transition_email_state(conn, fu_id, EmailState.APPROVED)
    await emailer.process_email_queue(
        conn,
        gmail_address="bot@gmail.com",
        gmail_app_password="pwd",
        display_tz=ZoneInfo("Asia/Kolkata"),
        smtp_sender=lambda **_kw: None,
        applied_dir=tmp_path / "applied",
        skip_delay=True,
    )
    updated_app = conn.execute("SELECT followup_count FROM applications WHERE id = ?", (app_id,)).fetchone()
    assert updated_app is not None and updated_app["followup_count"] == 1
