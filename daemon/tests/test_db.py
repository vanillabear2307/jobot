"""Tests for db.py: schema, dedupe, settings bounds, PDF promotion/delete, and follow-up rules."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app import db
from app.agents.schemas import (
    ActionType,
    ApplyMethod,
    EmailKind,
    FormState,
    JobSource,
    JobStatus,
    ReplyStatus,
)
from app.config import SettingsValidationError


def test_schema_has_seven_tables_and_wal_mode(conn: sqlite3.Connection) -> None:
    tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    assert tables == {
        "jobs",
        "email_drafts",
        "answer_cache",
        "portal_credentials",
        "applications",
        "events",
        "settings",
    }
    mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    assert mode.lower() == "wal"


def test_canonical_url_uniqueness_and_utm_stripping(conn: sqlite3.Connection) -> None:
    job_id = db.insert_job(
        conn,
        source=JobSource.TELEGRAM_BOT,
        url="https://example.com/jobs/123?utm_source=tg&ref=abc",
        company="Acme",
        role_title="SDE",
        action_type=ActionType.FORM,
    )
    assert job_id > 0
    canon = db.canonicalize_url("https://example.com/jobs/123/?utm_medium=social")
    key = db.compute_dedupe_key("Acme", "SDE")
    is_dup, reason = db.check_dedupe(conn, canon, key)
    assert is_dup is True
    assert reason == "DUPLICATE_URL"


def test_dedupe_window_59_vs_61_days(conn: sqlite3.Connection) -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    applied_59_days_ago = (now - timedelta(days=59)).strftime("%Y-%m-%dT%H:%M:%SZ")
    applied_61_days_ago = (now - timedelta(days=61)).strftime("%Y-%m-%dT%H:%M:%SZ")

    job_id = db.insert_job(
        conn,
        source=JobSource.ATS_FEED,
        url="https://boards.greenhouse.io/acme/jobs/1",
        company="Acme Corp",
        role_title="Backend Engineer",
        action_type=ActionType.FORM,
        status=JobStatus.APPLIED,
    )
    app_id = db.create_or_update_application(
        conn, job_id=job_id, apply_method=ApplyMethod.ATS_AUTOFILL
    )
    key = db.compute_dedupe_key("Acme Corp", "Backend Engineer")

    conn.execute("UPDATE applications SET applied_at = ? WHERE id = ?", (applied_59_days_ago, app_id))
    conn.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (applied_59_days_ago, job_id))
    conn.commit()
    is_dup_59, _ = db.check_dedupe(conn, "https://boards.greenhouse.io/acme/jobs/2", key, 60, now)
    assert is_dup_59 is True

    conn.execute("UPDATE applications SET applied_at = ? WHERE id = ?", (applied_61_days_ago, app_id))
    conn.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (applied_61_days_ago, job_id))
    conn.commit()
    is_dup_61, _ = db.check_dedupe(conn, "https://boards.greenhouse.io/acme/jobs/2", key, 60, now)
    assert is_dup_61 is False


def test_both_job_creates_single_applied_row_and_pdf_sha256(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    staged = tmp_path / "staging" / "job_1.pdf"
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes(b"%PDF-1.4\n%test\n")
    applied_dir = tmp_path / "applied"

    job_id = db.insert_job(
        conn,
        source=JobSource.TELEGRAM_BOT,
        url="https://acme.com/apply",
        company="Acme / Labs",
        role_title="SDE I",
        action_type=ActionType.BOTH,
    )
    app1 = db.create_or_update_application(
        conn,
        job_id=job_id,
        apply_method=ApplyMethod.GOOGLE_FORM,
        staged_pdf_path=staged,
        applied_dir=applied_dir,
    )
    app2 = db.create_or_update_application(
        conn,
        job_id=job_id,
        apply_method=ApplyMethod.COLD_EMAIL,
        confirmation_evidence="msg-id-123",
    )
    assert app1 == app2
    count = conn.execute("SELECT COUNT(*) FROM applications WHERE job_id = ?", (job_id,)).fetchone()[0]
    assert count == 1

    app_row = conn.execute("SELECT * FROM applications WHERE id = ?", (app1,)).fetchone()
    pdf_path = Path(app_row["resume_pdf_path"])
    assert pdf_path.exists()
    assert not staged.exists()
    assert app_row["resume_sha256"] == db.compute_sha256(pdf_path)

    assert db.delete_application(conn, app1) is True
    assert not pdf_path.exists()
    assert conn.execute("SELECT COUNT(*) FROM applications WHERE id = ?", (app1,)).fetchone()[0] == 0


def test_settings_bounds_and_audit(conn: sqlite3.Connection) -> None:
    with pytest.raises(SettingsValidationError):
        db.update_settings(conn, {"DAILY_FORM_CAP": 51})
    with pytest.raises(SettingsValidationError):
        db.update_settings(conn, {"APPLY_DELAY_MIN": 59})
    with pytest.raises(SettingsValidationError):
        db.update_settings(conn, {"APPLY_DELAY_MIN": 400, "APPLY_DELAY_MAX": 300})
    with pytest.raises(SettingsValidationError):
        db.update_settings(conn, {"LLM_MODEL": "openai:gpt-4o"})

    updated = db.update_settings(conn, {"DAILY_FORM_CAP": 12, "SCOUT_TIMES": "09:00, 18:30"})
    assert updated["DAILY_FORM_CAP"] == "12"
    assert updated["SCOUT_TIMES"] == "09:00,18:30"
    ev = conn.execute(
        "SELECT * FROM events WHERE event_type = 'SETTINGS_UPDATED' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert ev is not None


def test_followup_due_boundaries_and_dst(conn: sqlite3.Connection) -> None:
    tz_ny = ZoneInfo("America/New_York")
    # Across US DST spring-forward (2026-03-08)
    applied = "2026-03-07T04:00:00Z"  # 2026-03-06 23:00 EST
    day_6 = datetime(2026, 3, 13, 3, 0, tzinfo=UTC)  # 2026-03-12 23:00 EDT -> 6 calendar days
    day_7 = datetime(2026, 3, 13, 5, 0, tzinfo=UTC)  # 2026-03-13 01:00 EDT -> 7 calendar days

    assert (
        db.compute_followup_due(
            form_state=FormState.CONFIRMED.value,
            cold_email_sent=False,
            reply_status=ReplyStatus.NONE.value,
            applied_at=applied,
            followup_snooze_until=None,
            followup_count=0,
            last_followup_at=None,
            followup_after_days=7,
            max_followups=2,
            now_utc=day_6,
            display_tz=tz_ny,
        )
        is False
    )
    # ACK does not clear due
    assert (
        db.compute_followup_due(
            form_state=FormState.CONFIRMED.value,
            cold_email_sent=False,
            reply_status=ReplyStatus.ACK.value,
            applied_at=applied,
            followup_snooze_until=None,
            followup_count=0,
            last_followup_at=None,
            followup_after_days=7,
            max_followups=2,
            now_utc=day_7,
            display_tz=tz_ny,
        )
        is True
    )
    # Human REPLY clears due
    assert (
        db.compute_followup_due(
            form_state=FormState.CONFIRMED.value,
            cold_email_sent=False,
            reply_status=ReplyStatus.REPLIED.value,
            applied_at=applied,
            followup_snooze_until=None,
            followup_count=0,
            last_followup_at=None,
            followup_after_days=7,
            max_followups=2,
            now_utc=day_7,
            display_tz=tz_ny,
        )
        is False
    )
    # Snoozed clears due until snooze elapses
    assert (
        db.compute_followup_due(
            form_state=FormState.CONFIRMED.value,
            cold_email_sent=False,
            reply_status=ReplyStatus.NONE.value,
            applied_at=applied,
            followup_snooze_until="2026-03-20T00:00:00Z",
            followup_count=0,
            last_followup_at=None,
            followup_after_days=7,
            max_followups=2,
            now_utc=day_7,
            display_tz=tz_ny,
        )
        is False
    )


def test_one_pending_followup_per_job(conn: sqlite3.Connection) -> None:
    job_id = db.insert_job(
        conn,
        source=JobSource.TELEGRAM_BOT,
        url="https://acme.com/role1",
        company="Acme",
        role_title="SDE",
        action_type=ActionType.EMAIL,
    )
    db.insert_email_draft(
        conn,
        job_id=job_id,
        kind=EmailKind.FOLLOWUP,
        followup_no=1,
        subject="Re: SDE",
        body="Following up on my application.",
        attached_pdf=None,
        message_id="<f1@jobbot.local>",
        send_idempotency_key="job1-f1",
        in_reply_to="<c1@jobbot.local>",
    )
    with pytest.raises(ValueError, match="already has a pending follow-up"):
        db.insert_email_draft(
            conn,
            job_id=job_id,
            kind=EmailKind.FOLLOWUP,
            followup_no=2,
            subject="Re: SDE",
            body="Second follow-up.",
            attached_pdf=None,
            message_id="<f2@jobbot.local>",
            send_idempotency_key="job1-f2",
            in_reply_to="<c1@jobbot.local>",
        )
